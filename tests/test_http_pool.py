"""`content.http_pool` against a REAL local HTTP/1.1 server — connection behaviour is what is under test,
so a fake transport could not see it. The server records every request's client port: one port across
several requests is what PROVES the connection was reused.

Run from the bootstrap venv (which carries urllib3); the content venv does not, and exercises the urllib
fallback instead (services/content/tests/test_http_pool_fallback.py).
"""
from __future__ import annotations

import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("urllib3")

from content import http_pool  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"          # keep-alive is HTTP/1.1's default

    def log_message(self, *a):             # quiet
        pass

    def _reply(self, code, body=b"", extra=None):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _record(self):
        self.server.seen.append({"path": self.path, "port": self.client_address[1],
                                 "method": self.command, "headers": dict(self.headers)})

    def setup(self):
        super().setup()
        self.on_this_conn = 0

    def do_GET(self):
        self._record()
        self.on_this_conn += 1
        if self.path == "/drop-second" and self.on_this_conn == 2:
            self.close_connection = True       # read the request, then hang up WITHOUT answering:
            return                             # the genuine dropped-kept-alive-connection failure
        if self.path.startswith("/hop/"):
            n = int(self.path.rsplit("/", 1)[1])
            self._reply(302, extra={"Location": f"/hop/{n - 1}" if n > 1 else "/ok"})
            return
        if self.path == "/gzip":
            import gzip
            raw = gzip.compress(b"sealed-bytes")
            self._reply(200, raw, {"Content-Encoding": "gzip"})
            return
        if self.path == "/drop-second":
            self._reply(200, b"ok")
            return
        if self.path.startswith("/status/"):
            code = int(self.path.rsplit("/", 1)[1])
            self._reply(code, f"status {code}".encode())
        elif self.path == "/redirect":
            self._reply(302, extra={"Location": "/ok"})
        elif self.path == "/drop-after":
            self._reply(200, b"then gone")
            self.close_connection = True   # close WITHOUT saying so: the client's kept-alive conn goes stale
        else:
            self._reply(200, b"ok")

    def _with_body(self):
        self._record()
        n = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(n)
        if self.path == "/slow":
            import time
            time.sleep(1.5)
            self._reply(200, b"late")
            return
        if self.path == "/moved":
            self._reply(302)                   # a redirect with NO Location — the silent-success trap
            return
        if self.path == "/temp":
            self._reply(307, extra={"Location": "/ok"})
            return
        if self.path == "/json":
            self._reply(200, b'{"ok": true}', {"Content-Type": "application/json"})
        else:
            self._reply(200, b"got:" + data)

    do_POST = _with_body
    do_PUT = _with_body


@pytest.fixture()
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.seen = []
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    http_pool._reset_for_tests()
    yield srv, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    http_pool._reset_for_tests()


def test_sequential_requests_REUSE_ONE_CONNECTION(server):
    """**THE WHOLE POINT, AND THE INSTRUMENT.** urllib opened a new TCP + TLS connection for every call —
    measured 246 ms against 80 ms kept-alive. Five calls must arrive on ONE client port."""
    srv, base = server
    for _ in range(5):
        assert http_pool.request("GET", f"{base}/ok")[1] == b"ok"
    ports = {r["port"] for r in srv.seen}
    assert len(srv.seen) == 5 and len(ports) == 1, f"5 requests used {len(ports)} connection(s)"


@pytest.mark.parametrize("code", [403, 404, 421, 503])
def test_an_error_status_raises_HTTPError_with_code_and_body_and_is_NOT_retried(server, code):
    """What code downstream reads: `.code` (the 421 rebind, the definitive-refusal rule) and the body
    (`_post_json`). And a status is never retried — a 503 must surface at once, as it always did."""
    srv, base = server
    with pytest.raises(urllib.error.HTTPError) as caught:
        http_pool.request("GET", f"{base}/status/{code}")
    assert caught.value.code == code
    assert caught.value.read() == f"status {code}".encode()
    assert len(srv.seen) == 1, f"a {code} was retried {len(srv.seen) - 1} time(s)"


def test_a_redirect_is_followed_keeping_the_request_headers(server):
    """A private-bucket gateway read is a 302 to a signed URL; the capability header rides the redirect
    exactly as urllib's redirect handler carries it."""
    srv, base = server
    assert http_pool.request("GET", f"{base}/redirect", headers={"x-mnem-capability": "cap"})[1] == b"ok"
    assert [r["path"] for r in srv.seen] == ["/redirect", "/ok"]
    assert srv.seen[1]["headers"].get("x-mnem-capability") == "cap"


def test_POST_and_PUT_deliver_their_bodies(server):
    srv, base = server
    assert http_pool.request("POST", f"{base}/p", body=b"abc")[1] == b"got:abc"
    assert http_pool.request("PUT", f"{base}/q", body=b"xyz")[1] == b"got:xyz"
    assert [r["method"] for r in srv.seen] == ["POST", "PUT"]


def test_a_connection_the_server_DROPS_under_a_request_is_retried_once(server):
    """The failure a fresh-connection client never met, produced for real: the server reads the second
    request on a kept-alive connection and hangs up without answering. That request is retried on a new
    connection and the caller sees the answer. (The first version of this test had the server close
    AFTER responding; urllib3 discards such a socket before reuse, so it measured nothing — #726 gate.)"""
    srv, base = server
    assert http_pool.request("GET", f"{base}/drop-second")[1] == b"ok"
    assert http_pool.request("GET", f"{base}/drop-second")[1] == b"ok"
    hits = [r for r in srv.seen if r["path"] == "/drop-second"]
    assert len(hits) == 3, f"expected the dropped request to be re-sent once: {len(hits)} hits"
    assert len({r["port"] for r in hits}) == 2, "the retry did not go out on a fresh connection"


def test_a_TIMEOUT_is_never_retried_and_a_slow_POST_is_sent_ONCE(server):
    """Retrying a timeout tripled the time to fail and sent a slow POST twice (#726 gate)."""
    srv, base = server
    with pytest.raises(urllib.error.URLError):
        http_pool.request("POST", f"{base}/slow", body=b"x", timeout=0.4)
    import time
    time.sleep(1.7)                                     # let the server finish recording
    assert [r["path"] for r in srv.seen].count("/slow") == 1, "a timed-out POST was sent again"


def test_a_redirected_PUT_RAISES_instead_of_succeeding_without_landing(server):
    """**THE #726 GATE'S HIGH FINDING.** Raising only on >= 400 let a PUT answered by a 302 return
    success — the backend marked the object written and the blob never landed. Any non-2xx raises, and a
    write is never redirected."""
    srv, base = server
    with pytest.raises(urllib.error.HTTPError) as caught:
        http_pool.request("PUT", f"{base}/moved", body=b"blob")
    assert caught.value.code == 302
    with pytest.raises(urllib.error.HTTPError) as caught:
        http_pool.request("POST", f"{base}/temp", body=b"blob")
    assert caught.value.code == 307
    assert [r["path"] for r in srv.seen] == ["/moved", "/temp"], "a write was followed to its redirect"


def test_a_GET_that_ends_on_a_non_2xx_raises(server):
    with pytest.raises(urllib.error.HTTPError) as caught:
        http_pool.request("GET", f"{server[1]}/status/304")
    assert caught.value.code == 304


def test_a_GET_follows_a_MULTI_hop_redirect_chain(server):
    """urllib follows up to 10; a retry budget of 2 capped it at 2 (#726 gate)."""
    assert http_pool.request("GET", f"{server[1]}/hop/4")[1] == b"ok"


def test_the_body_comes_back_AS_SENT_never_decoded(server):
    """These are content-addressed bytes: a gzip-encoded response must come back gzipped, as urllib
    returns it, or its hash no longer matches its kuri."""
    import gzip
    assert http_pool.request("GET", f"{server[1]}/gzip")[1] == gzip.compress(b"sealed-bytes")


def test_a_configured_PROXY_is_honoured_by_falling_back_to_urllib(server, monkeypatch):
    import urllib.request
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": "http://proxy.invalid:3128"})
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    used = []
    monkeypatch.setattr(http_pool, "_via_urllib", lambda *a, **k: used.append(a) or (200, b"via-urllib"))
    assert http_pool.request("GET", f"{server[1]}/ok") == (200, b"via-urllib")
    assert used, "a proxied URL went direct through the pool"


def test_each_caller_KEEPS_its_TLS_trust(monkeypatch):
    """The signed PUT and the index posts used urllib's default context (which honours SSL_CERT_FILE);
    the gateway used certifi. Moving the first two to certifi silently breaks a private-CA deployment."""
    import ssl
    seen = []
    real = ssl.create_default_context
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **k: seen.append(k) or real(*a, **k))
    http_pool._ssl_context("default")
    http_pool._ssl_context("certifi")
    assert seen[0] == {}, f"the default trust was built with {seen[0]}"
    assert "cafile" in seen[1], "the certifi trust did not use certifi"


def test_no_server_at_all_raises_URLError_without_a_code():
    """No response is urllib's `URLError` — no `.code`, so it is never mistaken for a refusal."""
    http_pool._reset_for_tests()
    with pytest.raises(urllib.error.URLError) as caught:
        http_pool.request("GET", "http://127.0.0.1:9/nothing", timeout=2)
    assert not isinstance(caught.value, urllib.error.HTTPError)
    assert getattr(caught.value, "code", None) is None


def test_the_gateway_and_index_paths_really_use_the_pool(server, monkeypatch):
    """Registered, not reached, is the class to pin against: the three hot-path callers must go through
    `http_pool.request`, not keep a private `urlopen`."""
    import urllib.request

    srv, base = server
    opened = []
    real = urllib.request.urlopen
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: opened.append(a) or real(*a, **k))

    from bootstrap.kilai import _post_json
    from content.gateway_backend import _default_put
    from content.transport import _default_get, _default_post

    assert _default_get(f"{base}/ok", {}) == b"ok"
    assert _default_post(f"{base}/p", b"a", {}) == b"got:a"
    _default_put(f"{base}/q", b"b")
    status, body = _post_json(f"{base}/json", {"k": 1})
    assert status == 200 and body == {"ok": True}
    assert opened == [], f"{len(opened)} call(s) still went through urllib.urlopen"
    # ONE CONNECTION PER TRUST, not one overall: the gateway (`transport`) keeps its certifi trust and the
    # signed PUT + index posts keep urllib's default, so they are two pools — each reusing its connection.
    by_path = {r["path"]: r["port"] for r in srv.seen}
    assert by_path["/ok"] == by_path["/p"], "the two gateway calls did not share a connection"
    assert by_path["/q"] == by_path["/json"], "the signed PUT and the index post did not share a connection"


def test_a_STALLED_UPLOAD_times_out_ONCE_on_ONE_connection():
    """**THE #726 GATE, ROUND 2.** A server that accepts and never reads makes a large PUT stall in the
    send. urllib3 reports that as `ProtocolError("Connection aborted.", TimeoutError(...))` — the retryable
    outer type wrapping a timeout — and checking only the outer type retried it on a second connection,
    doubling a stalled signed PUT's time to fail. Exactly one connection is the assertion."""
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    accepted = []
    stop = threading.Event()

    def accept_and_ignore():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            accepted.append(conn)           # held open, never read: the send fills the buffers and stalls
    t = threading.Thread(target=accept_and_ignore, daemon=True)
    t.start()
    http_pool._reset_for_tests()
    try:
        with pytest.raises(urllib.error.URLError):
            http_pool.request("PUT", f"http://127.0.0.1:{srv.getsockname()[1]}/blob",
                              body=b"x" * (64 * 1024 * 1024), timeout=1)
    finally:
        stop.set()
        t.join(2)
        for c in accepted:
            c.close()
        srv.close()
        http_pool._reset_for_tests()
    assert len(accepted) == 1, f"a stalled upload was retried: {len(accepted)} connections"


def test_each_hot_path_caller_asks_for_ITS_OWN_trust(server, monkeypatch):
    """The gateway (`transport`) used certifi; the signed PUT and the index posts used urllib's default
    trust. Switching any caller's `trust=` passed every other test (the #726 gate, round 2) — so pin what
    each one ASKS the pool for."""
    srv, base = server
    asked = []
    real = http_pool._pool
    monkeypatch.setattr(http_pool, "_pool", lambda trust="default": asked.append(trust) or real(trust))

    from bootstrap.kilai import _post_json
    from content.gateway_backend import _default_put
    from content.transport import _default_get, _default_post

    _default_get(f"{base}/ok", {})
    _default_post(f"{base}/p", b"a", {})
    _default_put(f"{base}/q", b"b")
    _post_json(f"{base}/json", {"k": 1})
    assert asked == ["certifi", "certifi", "default", "default"]


def test_a_later_SSL_CERT_FILE_gets_a_pool_built_with_it(monkeypatch):
    """urllib read `SSL_CERT_FILE` on every call; the websocket connect sets it at first use. A pool built
    before that must not go on serving the earlier trust."""
    http_pool._reset_for_tests()
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    before = http_pool._pool("default")
    import certifi
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    after = http_pool._pool("default")
    assert after is not before
    assert http_pool._pool("default") is after          # …and it is still ONE pool per setting
    http_pool._reset_for_tests()
