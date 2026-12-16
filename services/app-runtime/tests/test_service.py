"""The deployable runtime service (§4/§6) as an HTTP surface: the public /intent route drives the REAL gate,
then writes via an injected actant write, then — only on the anchor's success — enqueues effects. Proves the
route enforces the whole wall (uniform 403), the effect-after-anchor ordering (no enqueue on a write failure),
and the discovery/health surface. Uses a FastAPI TestClient over the same fakes the gate test uses."""
import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient   # noqa: E402

from app_runtime.effects import InMemoryEffectOutbox   # noqa: E402
from app_runtime.gate import Authn, Rejected, RuntimeGate   # noqa: E402
from app_runtime.nonce import InMemoryNonceStore   # noqa: E402
from app_runtime.params import Field, ParamsRegistry, ParamsSpec   # noqa: E402
from app_runtime.service import build_app_runtime_service   # noqa: E402
from physical.app_runtime import build_app_runtime   # noqa: E402

OWNER = "5Owner00000000000000000000000000000000000000000000"
RUNTIME = "5Runtime000000000000000000000000000000000000000000"
CODE = {"book_uuid": "code-uuid", "channel_id": 11, "branch": "main"}
DATA = [{"book_uuid": "data-uuid", "channel_id": 12, "purpose": "posts"}]


def _cfg():
    return build_app_runtime(
        "loops", RUNTIME, CODE, owner=OWNER, trusted_publishers=["5Pub"],
        environments={"testnet": {"data_books": DATA, "status": "running", "ingress": "public",
                                  "host": "loops-testnet.example.net"},
                      "mainnet": {"data_books": [{"book_uuid": "mainnet-data", "channel_id": 22}],
                                  "status": "planned"}})


def _registry():
    r = ParamsRegistry()
    r.register(ParamsSpec("post", {"title": Field("string", required=True),
                                   "visibility": Field("string", enum=("public", "unlisted"))}))
    return r


# the api-lane-shaped fake: a sentinel dict credential the fake authenticator accepts, nonce from the intent
def _fake_auth(cred, intent):
    return Authn("5Caller", intent.nonce) if cred == {"ok": True} else None


def _build(*, env="testnet", write=None, effect_outbox=None, effects_for=None, now=1000):
    gate = RuntimeGate(
        _cfg(), _registry(), InMemoryNonceStore(ttl_seconds=300), env=env,
        kind_targets={"post": {"data-uuid"}}, authenticate=_fake_auth,
        is_actant=lambda b, a: b == "data-uuid" and a == RUNTIME)
    return build_app_runtime_service(
        _cfg(), env, gate=gate,
        write=write or (lambda authz: {"root_kuri": "blake3://root", "path": "posts/1"}),
        build_credential=lambda d: d,     # the wire dict IS the fake credential
        effect_outbox=effect_outbox, effects_for=effects_for, now_fn=lambda: now)


def _body(*, nonce="n1", cred=None, **intent_over):
    intent = {"kind": "post", "target_book": "data-uuid",
              "params": {"title": "hi", "visibility": "public"}, "nonce": nonce}
    intent.update(intent_over)
    return {"intent": intent, "credential": cred if cred is not None else {"ok": True}}


# ---- discovery + health -----------------------------------------------------------------------------

def test_healthz_and_discovery():
    c = TestClient(_build())
    h = c.get("/healthz").json()
    assert h["status"] == "ok" and h["app_id"] == "loops" and h["env"] == "testnet"
    d = c.get("/").json()
    assert d["service"] == "mnem-app-runtime" and d["host"] == "loops-testnet.example.net"


# ---- the happy write path ---------------------------------------------------------------------------

def test_intent_authorized_writes_and_returns_202():
    writes = []
    c = TestClient(_build(write=lambda authz: writes.append(authz) or {"root_kuri": "blake3://r"}))
    r = c.post("/intent", json=_body())
    assert r.status_code == 202
    j = r.json()
    assert j["ok"] and j["caller"] == "5Caller" and j["kind"] == "post"
    assert j["result"] == {"root_kuri": "blake3://r"}
    assert len(writes) == 1 and writes[0].target_book == "data-uuid"    # the actant write ran once


# ---- the gate is the wall: every failure is a UNIFORM 403 -------------------------------------------

def test_unauthenticated_is_403_and_never_writes():
    writes = []
    c = TestClient(_build(write=lambda a: writes.append(a) or {}))
    r = c.post("/intent", json=_body(cred={"ok": False}))     # fake auth rejects
    assert r.status_code == 403 and r.json()["detail"] == "not authorized"
    assert writes == []                                        # never reached the write


def test_disallowed_kind_is_403():
    c = TestClient(_build())
    assert c.post("/intent", json=_body(kind="delete_all")).status_code == 403


def test_bad_params_is_403():
    c = TestClient(_build())
    assert c.post("/intent", json=_body(params={"visibility": "public"})).status_code == 403   # no title


def test_replay_is_403():
    c = TestClient(_build())
    assert c.post("/intent", json=_body(nonce="dup")).status_code == 202
    assert c.post("/intent", json=_body(nonce="dup")).status_code == 403     # same nonce → replay


def test_malformed_body_is_403_not_500():
    c = TestClient(_build())
    assert c.post("/intent", json={"garbage": True}).status_code == 403      # no oracle, no crash


# ---- effect-AFTER-anchor (§6): effects enqueue only on a successful write ---------------------------

def test_effects_enqueued_only_after_successful_write():
    from app_runtime.effects import EffectTask
    outbox = InMemoryEffectOutbox()
    effects_for = lambda authz, result: [   # noqa: E731
        EffectTask(effect_id="e1", kind="webhook", idempotency_key="ik-1",
                   payload={"caller": authz.caller_id}, after_root_kuri=result["root_kuri"])]
    c = TestClient(_build(effect_outbox=outbox, effects_for=effects_for))
    r = c.post("/intent", json=_body())
    assert r.status_code == 202 and r.json()["effects_enqueued"] == 1
    t = outbox.get("e1")
    assert t is not None and t.after_root_kuri == "blake3://root"    # trails the anchor


def test_write_failure_enqueues_no_effect_and_is_502():
    from app_runtime.effects import EffectTask
    outbox = InMemoryEffectOutbox()
    effects_for = lambda authz, result: [EffectTask("e1", "webhook", "ik-1")]   # noqa: E731

    def boom(authz):
        raise RuntimeError("anchor did not land")

    c = TestClient(_build(write=boom, effect_outbox=outbox, effects_for=effects_for))
    r = c.post("/intent", json=_body())
    assert r.status_code == 502                       # write failed after auth → server error
    assert outbox.pending() == []                     # effect-after-anchor: NO effect on a failed anchor
