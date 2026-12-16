"""L2 (docs/local-custodian-plan.md): the archive's own custodian toolbox. Tools run with WalletSigners: every
signature is a job the console takes and the person's wallet answers, checked here before a tool sees it."""
import hashlib
import threading
import time

import pytest
from substrateinterface import Keypair

from arann import toolbox as tb

PHRASE = "legal winner thank year wave sausage worth useful legal winner thank yellow"
CUST = Keypair.create_from_mnemonic(PHRASE, ss58_format=42)
OTHER = Keypair.create_from_uri("//Bob", ss58_format=42)


def answering(queue, signer_kp, *, wrap=False, tamper=False, refuse=""):
    """A console page with a wallet: take one job, sign it as a wallet would, answer."""
    out = {}

    def go():
        job = queue.take(wait=5)
        out["job"] = job
        if refuse:
            out["answer"] = queue.answer(job["id"], refused=refuse)
            return
        raw = bytes.fromhex((job["data"] or out.get("pb", "0x"))[2:]) if job["kind"] == "raw" else out["pb"]
        msg = (b"<Bytes>" + raw + b"</Bytes>") if wrap else raw
        if job["kind"] == "payload" and len(raw) > 256:
            msg = hashlib.blake2b(raw, digest_size=32).digest()
        if tamper:
            msg = msg + b"x"
        sig = signer_kp.sign(msg)
        prefix = "0x01" if job["kind"] == "payload" else "0x"
        out["answer"] = queue.answer(job["id"], signature=prefix + sig.hex())
    t = threading.Thread(target=go, daemon=True)
    return t, out


def open_page(queue):
    queue.take(wait=0)                          # a console page polled: the queue knows one is open


def test_a_raw_signature_comes_from_the_wallet_and_is_checked():
    q = tb.SigningQueue()
    open_page(q)
    s = tb.WalletSigner(q, address=CUST.ss58_address, role="custodian", run="r1")
    t, out = answering(q, CUST)
    t.start()
    sig = s.sign(b"a commit record")
    t.join()
    assert CUST.verify(b"a commit record", sig) and out["job"]["role"] == "custodian"


def test_a_wallets_wrapped_raw_signature_is_accepted():
    q = tb.SigningQueue()
    open_page(q)
    t, out = answering(q, CUST, wrap=True)
    t.start()
    tb.WalletSigner(q, address=CUST.ss58_address, role="custodian").sign(b"delegation")
    t.join()
    assert out["answer"] == {"ok": True}


@pytest.mark.parametrize("size", (40, 400))
def test_a_payload_signature_is_checked_as_the_chain_checks_it(size):
    q = tb.SigningQueue()
    open_page(q)
    pb = bytes(range(256)) * 2
    pb = pb[:size]
    t, out = answering(q, CUST)
    out["pb"] = pb
    t.start()
    sig = tb.WalletSigner(q, address=CUST.ss58_address, role="custodian").sign_payload(pb, {"method": "0x00"})
    t.join()
    assert len(sig) == 64 and out["job"]["kind"] == "payload" and out["job"]["data"] == "0x" + pb.hex()


def test_a_signature_by_another_key_or_over_other_bytes_is_refused():
    for kp, tamper in ((OTHER, False), (CUST, True)):
        q = tb.SigningQueue()
        open_page(q)
        t, out = answering(q, kp, tamper=tamper)
        t.start()
        with pytest.raises(tb.SigningError, match="not .*over what was asked"):
            tb.WalletSigner(q, address=CUST.ss58_address, role="custodian").sign(b"x")
        t.join()


def test_no_in_the_wallet_stops_the_tool():
    q = tb.SigningQueue()
    open_page(q)
    t, _ = answering(q, CUST, refuse="Cancelled in Talisman")
    t.start()
    with pytest.raises(tb.SigningError, match="Cancelled in Talisman"):
        tb.WalletSigner(q, address=CUST.ss58_address, role="custodian").sign(b"x")
    t.join()


def test_with_no_console_open_a_signature_fails_at_once_and_says_where():
    q = tb.SigningQueue()
    start = time.monotonic()
    with pytest.raises(tb.SigningError, match="archivist.local"):
        tb.WalletSigner(q, address=CUST.ss58_address, role="custodian").sign(b"x")
    assert time.monotonic() - start < 1


def test_a_job_no_one_answers_expires():
    q = tb.SigningQueue()
    open_page(q)
    with pytest.raises(tb.SigningError, match="in time"):
        q.ask(run="r", address=CUST.ss58_address, role="custodian", kind="raw", data=b"x", deadline=0.2)


# ---- runs ------------------------------------------------------------------------------------------

def wait_done(box, run):
    for _ in range(200):
        if run.state != "running":
            return run
        time.sleep(0.01)
    raise AssertionError("never finished")


def test_a_run_gets_wallet_signers_and_reports_its_result():
    seen = {}

    def make_ctx(run_id, queue):
        seen["ctx"] = (run_id, queue)
        return {"signer": tb.WalletSigner(queue, address=CUST.ss58_address, role="custodian", run=run_id)}

    def dispatch(tool, ctx, params):
        return {"tool": tool, "params": params, "addr": ctx["signer"].ss58_address, "raw": b"\x01"}
    box = tb.Toolbox(make_ctx=make_ctx, dispatch=dispatch)
    run = wait_done(box, box.start("list_books", {"x": 1}))
    assert run.state == "done" and run.result == {"tool": "list_books", "params": {"x": 1},
                                                  "addr": CUST.ss58_address, "raw": "0x01"}
    assert seen["ctx"][0] == run.id


def test_only_local_tools_run_here():
    box = tb.Toolbox(make_ctx=lambda *_a: None, dispatch=lambda *_a: None)
    for tool in ("deploy_service", "attach_apex", "issue_email_address", "nonesuch"):
        with pytest.raises(ValueError, match="not a tool this archive runs here"):
            box.start(tool, {})


def test_a_failing_tool_is_reported_not_raised():
    def dispatch(*_a):
        raise RuntimeError("the chain said no")
    box = tb.Toolbox(make_ctx=lambda *_a: None, dispatch=dispatch)
    run = wait_done(box, box.start("create_book", {}))
    assert run.state == "failed" and "the chain said no" in run.error


# ---- the HTTP face ---------------------------------------------------------------------------------

def test_every_route_but_health_needs_the_token():
    from fastapi.testclient import TestClient
    box = tb.Toolbox(make_ctx=lambda *_a: None, dispatch=lambda *_a: {"ok": 1})
    c = TestClient(tb.create_app(box, token="t0k"))
    assert c.get("/healthz").status_code == 200
    assert c.post("/runs", json={"tool": "list_books"}).status_code == 401
    assert c.post("/runs", json={"tool": "list_books"}, headers={"Authorization": "Bearer nope"}).status_code == 401
    r = c.post("/runs", json={"tool": "list_books", "params": {}}, headers={"Authorization": "Bearer t0k"})
    assert r.status_code == 200
    run_id = r.json()["id"]
    for _ in range(100):
        st = c.get(f"/runs/{run_id}", headers={"Authorization": "Bearer t0k"}).json()
        if st["state"] != "running":
            break
        time.sleep(0.01)
    assert st["result"] == {"ok": 1}
    assert c.post("/runs", json={"tool": "deploy_service"}, headers={"Authorization": "Bearer t0k"}).status_code == 400
    assert c.post("/signing/abc", json={"signature": "0x"}, headers={"Authorization": "Bearer t0k"}).status_code == 409


# ---- review fixes ----------------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_a_job_taken_by_a_page_that_went_away_is_handed_out_again():
    clock = Clock()
    q = tb.SigningQueue(clock=clock)
    q.take(wait=0)
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("err", _try(lambda: q.ask(
        run="r", address=CUST.ss58_address, role="custodian", kind="raw", data=b"x", deadline=5))), daemon=True)
    t.start()
    first = None
    for _ in range(100):
        first = q.take(wait=0)
        if first:
            break
        time.sleep(0.01)
    assert first is not None and q.take(wait=0) is None          # taken: not handed out twice at once
    clock.t += tb.LEASE + 1                                        # its page reloaded mid-poll and never held it
    again = q.take(wait=0)
    assert again and again["id"] == first["id"]
    q.answer(again["id"], signature="0x" + CUST.sign(b"x").hex())
    t.join()
    assert box["err"] is None


def _try(fn):
    try:
        fn()
        return None
    except Exception as e:  # noqa: BLE001
        return e


def test_a_page_holding_its_job_keeps_it():
    clock = Clock()
    q = tb.SigningQueue(clock=clock)
    q.take(wait=0)
    threading.Thread(target=lambda: _try(lambda: q.ask(run="r", address=CUST.ss58_address, role="custodian",
                                                         kind="raw", data=b"x", deadline=2)), daemon=True).start()
    for _ in range(100):
        job = q.take(wait=0)
        if job:
            break
        time.sleep(0.01)
    clock.t += tb.LEASE - 5
    assert q.hold(job["id"])
    clock.t += 10
    assert q.take(wait=0) is None                                  # held: still that page's


def test_a_browser_without_the_key_releases_and_only_the_jobs_address_can_say_no():
    q = tb.SigningQueue()
    q.take(wait=0)
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("sig", _try(lambda: box.setdefault("v", q.ask(
        run="r", address=CUST.ss58_address, role="custodian", kind="raw", data=b"x", deadline=5)))), daemon=True)
    t.start()
    for _ in range(100):
        job = q.take(wait=0)
        if job:
            break
        time.sleep(0.01)
    assert q.answer(job["id"], release=True)["released"]
    job = q.take(wait=0)
    assert q.answer(job["id"], refused="no", by=OTHER.ss58_address)["released"]   # someone else's no
    job = q.take(wait=0)
    q.answer(job["id"], signature="0x" + CUST.sign(b"x").hex())
    t.join()
    assert box["sig"] is None and CUST.verify(b"x", box["v"])


def test_a_read_does_not_wait_behind_a_write_waiting_for_the_wallet():
    gate = threading.Event()

    def dispatch(tool, ctx, params):
        if tool == "create_book":
            gate.wait(5)
        return {"tool": tool}
    box = tb.Toolbox(make_ctx=lambda *_a: None, dispatch=dispatch)
    write = box.start("create_book", {})
    read = wait_done(box, box.start("list_books", {"scope": "all"}))
    assert read.state == "done" and write.state == "running"
    gate.set()
    wait_done(box, write)


def test_the_same_read_running_is_shared():
    gate = threading.Event()
    box = tb.Toolbox(make_ctx=lambda *_a: None, dispatch=lambda *_a: gate.wait(5) or {"ok": 1})
    a = box.start("list_books", {"scope": "all"})
    b = box.start("list_books", {"scope": "all"})
    c = box.start("list_books", {"scope": "project", "project_id": "x"})
    assert a.id == b.id and c.id != a.id
    gate.set()


def test_every_tool_the_console_runs_is_one_the_toolbox_registers():
    """The console names toolbox tools by string; a tool it runs that the local toolbox does not register fails
    only live ("'preview' is not a tool this archive runs here", found by the A12 end-to-end run, 2026-12-05)."""
    import ast
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    console = "\n".join(f.read_text() for f in sorted((root / "services/physical/physical/console").glob("*.py")))
    called = set(re.findall(r'run_tool\(\s*dep,\s*"([a-z_]+)"', console))
    called |= set(re.findall(r'_start_[a-z_]*tool\(\s*dep,\s*"([a-z_]+)"', console))
    called |= set(re.findall(r'arann\.tool\(dep, "run", "([a-z_]+)"', console))
    for tup in re.findall(r"for \w*tool in \(([^)]*)\)", console):       # e.g. the pending count's ("requests", "joining")
        called |= set(re.findall(r'"([a-z_]+)"', tup))
    assert called, "the console's tool calls were not found; update this test's patterns"
    src = (root / "services/arann/arann/toolbox.py").read_text()
    registered = set(re.findall(r'"([a-z_]+)": self\.[a-z_]+', src))
    m = re.search(r"LOCAL_TOOLS = frozenset\(\{([^}]*)\}", src)
    registered |= set(re.findall(r'"([a-z_]+)"', m.group(1))) if m else set()
    assert not called - registered, f"the console runs tools the toolbox does not register: {sorted(called - registered)}"
    ast.parse(src)


# ---- service copies (namespaces-and-services §8): DeploymentDeliverer is wired on the hand's context ----------

def test_the_hands_context_carries_the_service_copies_and_the_key_hook_runs_the_catch_up(monkeypatch):
    from types import SimpleNamespace

    import bootstrap.correspondence_delivery as cd
    import custodian_toolbox.tools.deploy as deploy

    ctx = SimpleNamespace(stack=SimpleNamespace(raw="the-stack"), signer="the-signer")
    out = tb.with_service_copies(ctx, "5Custodian", verify=lambda *a: True)
    assert out is ctx and isinstance(ctx.service_copies, cd.DeploymentDeliverer)
    assert ctx.deliver_deployment == ctx.service_copies.try_deliver           # what a deploy / stop / resume calls
    assert ctx.service_copies._custodian == "5Custodian"                      # its own inventory needs no copy

    seen = []
    monkeypatch.setattr(deploy, "catch_up_services", lambda c, who, **kw: seen.append((c, who, kw)) or {})
    tb._catch_up_after_key(ctx)("book-1", "5Dave")
    assert seen == [(ctx, "5Dave", {"book_uuid": "book-1"})]


def test_the_runs_context_is_built_with_the_service_copies_wired(tmp_path):
    from types import SimpleNamespace

    ctx = tb.hand_context("chain", "signer", "root", SimpleNamespace(raw="stack"), "5Custodian", state_dir=str(tmp_path))
    assert ctx.sudo_parked is True and ctx.signer == "signer" and ctx.deliver_deployment is not None
    assert ctx.service_copies._memory_path == str(tmp_path / "service-copies.json")


def test_a_deliverer_that_cannot_be_built_leaves_the_hand_working_with_delivery_off(monkeypatch, capsys):
    import bootstrap.correspondence_delivery as cd
    from types import SimpleNamespace

    def broken(*a, **k):
        raise ImportError("no deliverer here")
    monkeypatch.setattr(cd, "DeploymentDeliverer", broken)
    ctx = SimpleNamespace(stack=SimpleNamespace(raw="s"), signer="x", service_copies=None, deliver_deployment=None)
    assert tb.with_service_copies(ctx, "5Custodian", verify=lambda *a: True) is ctx
    assert ctx.service_copies is None and ctx.deliver_deployment is None
    assert "service copies are OFF" in capsys.readouterr().err
