"""`ops/chain-set-code.py` around its one question: the connection that waited there is not the one it signs on.

The real script runs in a subprocess against a stand-in `substrateinterface` and `gcloud`, so nothing here
touches a chain or a key. Every connection made before the answer is dead after it, as on 2026-12-26.
"""
import hashlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

STUB = '''
import builtins, json, os, signal, time
_sleep = time.sleep; time.sleep = lambda n: _sleep(n if n <= 1 else 0.05)   # the tunnel's 1 s tries stay real
C = json.loads(os.environ["CASE"]); LOG = open(os.environ["LOG"], "a", buffering=1)
W = dict(answered=False, dials=0, sent=0, live=False)
def ask(prompt=""):
    print(prompt); W["answered"] = True
    if C.get("tunnel_dies"):
        os.killpg(int(open(os.environ["LOG"]).read().split("group:")[1].split()[0]), signal.SIGKILL); _sleep(0.5)
    if C.get("again"):                     # a second hangup lands in the clean-up of the first
        killpg = os.killpg
        os.killpg = lambda *k: (signal.raise_signal(signal.SIGHUP), killpg(*k))
    if C.get("signal"): os.kill(os.getpid(), getattr(signal, C["signal"])); _sleep(5)
    if C.get("crash"): raise RuntimeError("crash at the question")
    return C.get("answer", "y")
builtins.input = ask
class V:
    def __init__(self, value): self.value = value
class Keypair:
    ss58_address = "5Sudo"
    @classmethod
    def create_from_mnemonic(cls, *a, **k): return cls()
class Receipt:
    block_hash = "0xb10c"; error_message = "BadOrigin"
    is_success = None if C.get("unknown") else not C.get("fails")
    @property
    def triggered_events(self):
        if C.get("drop_at_events"): raise ConnectionResetError("gone")
        return []
class SubstrateInterface:
    def __init__(self, **k):
        W["dials"] += 1; self.n = W["dials"]; self.after = W["answered"]; self.lost = False
        LOG.write("dial\\n" if k["url"] == "ws://stub" else "dial:" + k["url"].rsplit(":", 1)[1] + "\\n")
        if W["sent"] and C.get("unreadable"): raise ConnectionRefusedError("refused")
        if self.after and C.get("no_redial"): raise ConnectionRefusedError("refused")
    def up(self):
        if self.lost or (W["answered"] and not self.after): raise json.JSONDecodeError("Expecting value", "", 0)
    def get_chain_head(self): self.up(); return "0xhead"
    def get_block_runtime_version(self, h):
        self.up(); return dict(specName="acme", specVersion=110 if W["live"] or (self.after and C.get("moved")) else 109)
    def get_block_hash(self, n): self.up(); return C.get("genesis_after", "0xgen") if self.after else "0xgen"
    def query(self, *a): self.up(); return V(C.get("sudo_after", "5Sudo") if self.after else "5Sudo")
    def compose_call(self, *a): self.up(); return a
    def create_signed_extrinsic(self, call, keypair): self.up(); LOG.write("sign\\n"); return "xt"
    def submit_extrinsic(self, xt, **k):
        self.up(); LOG.write("send\\n"); W["sent"] = 1; W["live"] = not C.get("fails") and not C.get("never_lands")
        if C.get("hangs"):                 # a node that pings for ever and never says what became of it
            signal.raise_signal(signal.SIGALRM) if signal.getitimer(signal.ITIMER_REAL)[0] else _sleep(99)
        if C.get("ctrl_c"): raise KeyboardInterrupt
        if C.get("drop_after_send") or C.get("unreadable"): self.lost = True; self.up()
        return Receipt()
    def rpc_request(self, *a):
        self.up()
        if C.get("no_code"): raise ConnectionResetError("gone")
        return dict(result="0x" + open(os.environ["WASM"], "rb").read().hex())
'''


# `gcloud compute ssh` as the real one behaves: a parent that starts ssh (here: a listener) as its child.
GCLOUD = '''#!PYTHON
import os, signal, subprocess, sys
signal.alarm(90)
if sys.argv[1] != "compute":
    print("not a real key"); sys.exit()
port = sys.argv[-1].split(":")[0]
child = subprocess.Popen([sys.executable, "-c", "import signal,socket,sys; signal.alarm(90); s=socket.create_server(('127.0.0.1',int(sys.argv[1])))\\nwhile 1: s.accept()", port])
open(os.environ["LOG"], "a").write(f"group:{os.getpid()} tunnel:{child.pid} port:{port}\\n"); child.wait()
'''


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def wasm():
    """A minimal Wasm whose `runtime_version` section says acme / 110."""
    body = bytes([4 << 2]) + b"acme" + bytes([4 << 2]) + b"acme" + (1).to_bytes(4, "little") + (110).to_bytes(4, "little")
    sec = bytes([15]) + b"runtime_version" + body
    return b"\x00asm\x01\x00\x00\x00" + bytes([0, len(sec)]) + sec


@pytest.fixture
def run(tmp_path):
    (tmp_path / "substrateinterface.py").write_text(STUB)
    (tmp_path / "gcloud").write_text(GCLOUD.replace("PYTHON", sys.executable))
    (tmp_path / "gcloud").chmod(0o755)
    (tmp_path / "w.wasm").write_bytes(wasm())
    log = tmp_path / "log"

    def go(where=("--rpc", "ws://stub", "--project", "p"), **case):
        log.write_text("")
        env = dict(os.environ, PYTHONPATH=str(tmp_path), PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
                   CASE=json.dumps(case), LOG=str(log), WASM=str(tmp_path / "w.wasm"))
        r = subprocess.run([sys.executable, str(ROOT / "ops" / "chain-set-code.py"), "--chain", "acme",
                            *where, "--no-data-book-check", str(tmp_path / "w.wasm"),
                            "110", "0x" + hashlib.blake2b(wasm(), digest_size=32).hexdigest()],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout + r.stderr, log.read_text().split()
    yield go
    for x in log.read_text().split():          # only what the fake gcloud logged as its own
        if x.startswith("tunnel:") and alive(int(x[7:])):
            os.kill(int(x[7:]), signal.SIGKILL)


def test_a_connection_that_died_at_the_question_is_replaced_before_signing(run):
    code, out, log = run()
    assert code == 0, out
    assert "LIVE: acme spec 110" in out and "== the Wasm you sent" in out
    assert log == ["dial", "dial", "sign", "send"]


def test_declining_signs_nothing_and_does_not_dial_again(run):
    code, out, log = run(answer="n")
    assert code == 1 and "declined - nothing signed" in out
    assert log == ["dial"]


@pytest.mark.parametrize("case,why", [
    ({"genesis_after": "0xother"}, "genesis is not the one checked"),
    ({"moved": True}, "already at or above that spec"),
    ({"sudo_after": "5Else"}, "the chain's sudo key is 5Else"),
    ({"no_redial": True}, "before anything was sent"),
])
def test_what_answers_after_the_question_is_checked_again(run, case, why):
    code, out, log = run(**case)
    assert code == 1 and why in out
    assert "sign" not in log and "send" not in log


def test_a_drop_after_sending_looks_at_the_chain_and_never_sends_twice(run):
    code, out, log = run(drop_after_send=True)
    assert code == 0, out
    assert "Nothing is sent again" in out and "LIVE: acme spec 110" in out
    assert log.count("send") == 1


def test_a_sent_transaction_that_never_lands_says_check_before_running_again(run):
    code, out, log = run(drop_after_send=True, never_lands=True)
    assert code == 1 and "BEFORE running this again" in out
    assert log.count("send") == 1


@pytest.mark.parametrize("drop", [False, True])
def test_a_failed_extrinsic_is_reported(run, drop):
    code, out, log = run(fails=True, drop_at_events=drop)
    assert code == 1 and "the extrinsic failed: BadOrigin" in out


@pytest.mark.parametrize("case", [{}, {"tunnel_dies": True}, {"answer": "n"}, {"crash": True},
                                  {"signal": "SIGHUP"}, {"signal": "SIGTERM"}, {"signal": "SIGHUP", "again": True}, {"ctrl_c": True}])
def test_no_tunnel_is_left_open_however_it_ends(run, case):
    code, out, log = run(where=("--tunnel", "p"), **case)
    pids = [int(x.split(":")[1]) for x in log if x.startswith("tunnel:")]
    signed = not case or "tunnel_dies" in case or "ctrl_c" in case
    assert len(pids) == (2 if signed else 1), out
    assert ("LIVE: acme spec 110" in out) == (signed and "ctrl_c" not in case), out
    # each dial goes through the tunnel opened for it, not the one before
    assert [x[5:] for x in log if x.startswith("dial:")] == [x[5:] for x in log if x.startswith("port:")]
    deadline = time.monotonic() + 10
    while any(map(alive, pids)) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not any(map(alive, pids))


def test_a_node_that_never_answers_after_sending_does_not_hold_it_for_ever(run):
    code, out, log = run(hangs=True)
    assert code == 0 and "(Late: " in out and "LIVE: acme spec 110" in out, out
    assert log.count("send") == 1


def test_ctrl_c_after_sending_says_it_may_have_gone_in(run):
    code, out, log = run(ctrl_c=True)
    assert code != 0 and "may have gone in" in out.splitlines()[-1], out


def test_stopping_at_the_question_does_not_claim_anything_was_sent(run):
    code, out, log = run(crash=True)
    assert code != 0 and "may have gone in" not in out and "send" not in log


def test_an_unreadable_chain_after_sending_is_not_called_not_live(run):
    code, out, log = run(unreadable=True)
    assert code == 1 and "may be LIVE" in out and "not live" not in out, out


def test_an_outcome_the_library_cannot_tell_is_read_from_the_chain(run):
    code, out, log = run(unknown=True)
    assert code == 0 and "LIVE: acme spec 110" in out and "failed" not in out, out


def test_a_live_spec_whose_code_cannot_be_read_is_called_live(run):
    code, out, log = run(no_code=True)
    assert code == 1 and "spec 110 is LIVE" in out and "not live" not in out, out
    assert log.count("send") == 1
