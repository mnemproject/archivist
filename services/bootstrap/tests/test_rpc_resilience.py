"""make_rpc_resilient: a websocket READ TIMEOUT is a dead socket — reconnect + retry the read, never a
submission (2026-09-10: a half-open wss wedged the Reading Room's worktree in SSL_read for minutes)."""
import pytest
from websocket import WebSocketTimeoutException

from bootstrap.kilai import make_rpc_resilient


class FakeSI:
    def __init__(self, fail_times):
        self.fail_times, self.calls, self.reconnects = fail_times, 0, 0

    def rpc_request(self, method, params, result_handler=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise WebSocketTimeoutException("timed out")
        return {"result": ("ok", method, params)}

    def connect_websocket(self):
        self.reconnects += 1


def test_a_read_timeout_reconnects_and_retries_the_read(monkeypatch):
    monkeypatch.setattr("bootstrap.kilai._time.sleep", lambda s: None)
    si = make_rpc_resilient(FakeSI(fail_times=1))
    assert si.rpc_request("state_getStorage", ["0x00"])["result"][0] == "ok"
    assert si.calls == 2 and si.reconnects == 1


def test_a_timed_out_submission_is_never_blindly_retried(monkeypatch):
    monkeypatch.setattr("bootstrap.kilai._time.sleep", lambda s: None)
    si = make_rpc_resilient(FakeSI(fail_times=1))
    with pytest.raises(WebSocketTimeoutException):
        si.rpc_request("author_submitAndWatchExtrinsic", ["0xdead"])
    assert si.calls == 1 and si.reconnects == 0


class OverlapSI:
    """Records whether two requests were ever on the socket at once — the 2026-11-01 drive wedge."""

    def __init__(self):
        import threading
        self.inside, self.overlapped, self.calls = 0, False, 0
        self._count = threading.Lock()

    def rpc_request(self, method, params, result_handler=None):
        import time
        with self._count:
            self.inside += 1
            self.calls += 1
            if self.inside > 1:
                self.overlapped = True
        time.sleep(0.01)                        # a send, then recv()s: long enough for a second thread to barge in
        if result_handler is not None:
            result_handler({"params": params})
        with self._count:
            self.inside -= 1
        return {"result": method}

    def connect_websocket(self):
        pass


def test_two_threads_never_share_the_socket_at_once():
    import threading
    si = make_rpc_resilient(OverlapSI())
    threads = [threading.Thread(target=lambda: [si.rpc_request("chain_getHead", []) for _ in range(5)])
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not any(t.is_alive() for t in threads)
    assert si.calls == 20 and not si.overlapped


def test_a_subscription_handler_may_call_the_same_client():
    # re-entrant: a handler that reads (e.g. the block it was told about) must not deadlock on its own lock
    import threading
    si = make_rpc_resilient(OverlapSI())
    seen = []
    done = threading.Event()

    def run():
        si.rpc_request("author_submitAndWatchExtrinsic", ["0xbeef"],
                       result_handler=lambda m: seen.append(si.rpc_request("chain_getBlock", [])))
        done.set()

    t = threading.Thread(target=run)
    t.start()
    assert done.wait(5), "a nested call on the same client deadlocked"
    assert seen and seen[0]["result"] == "chain_getBlock"
