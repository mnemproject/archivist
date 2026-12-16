"""The sanitization gate (§4) — the reject matrix, the two real auth lanes, and the three regression tests
for the confirmed defects: R3 replay-under-fresh-intent-nonce, credential↔intent binding, nonce atomicity.

The gate composes authenticate+bind → authority-wall → env-scoped target-wall → params → replay → vocab-recheck
→ entitlement, and raises a UNIFORM Rejected on any failure (no oracle)."""
import pytest

from app_runtime.gate import (ApiCredential, Authn, AuthorizedIntent, Intent, R3Credential, Rejected,
                              RuntimeGate, api_key_authenticator, intent_kuri, r3_authenticator)
from app_runtime.nonce import InMemoryNonceStore, SqliteNonceStore
from app_runtime.params import Field, ParamsRegistry, ParamsSpec
from physical.app_runtime import build_app_runtime

OWNER = "5Owner00000000000000000000000000000000000000000000"
RUNTIME = "5Runtime000000000000000000000000000000000000000000"
CODE = {"book_uuid": "code-uuid", "channel_id": 11, "branch": "main"}
DATA = [{"book_uuid": "data-uuid", "channel_id": 12, "purpose": "posts"}]

GOOD = object()   # a sentinel credential the fake authenticator accepts


def _registry():
    r = ParamsRegistry()
    r.register(ParamsSpec("post", {"title": Field("string", required=True),
                                   "visibility": Field("string", enum=("public", "unlisted"))}))
    return r


def _cfg():
    # testnet writes data-uuid; mainnet writes a DIFFERENT book (mainnet-data) — env isolation
    return build_app_runtime(
        "loops", RUNTIME, CODE, owner=OWNER, trusted_publishers=["5Pub"],
        environments={"testnet": {"data_books": DATA, "status": "running", "ingress": "public"},
                      "mainnet": {"data_books": [{"book_uuid": "mainnet-data", "channel_id": 22}],
                                  "status": "planned"}})


# the default fake authenticator returns Authn(caller, intent.nonce) — mirroring the API lane (caller-nonce)
def _fake_auth(c, i):
    return Authn("5Caller", i.nonce) if c is GOOD else None


def _gate(*, env="testnet", authenticate=None, is_actant=None, kind_targets=None, nonces=None):
    return RuntimeGate(
        _cfg(), _registry(), nonces or InMemoryNonceStore(ttl_seconds=300), env=env,
        kind_targets=kind_targets or {"post": {"data-uuid"}},
        authenticate=authenticate or _fake_auth,
        is_actant=is_actant or (lambda b, a: b == "data-uuid" and a == RUNTIME))


def _intent(nonce="n1", **over):
    kw = dict(kind="post", target_book="data-uuid", params={"title": "hi", "visibility": "public"}, nonce=nonce)
    kw.update(over)
    return Intent(**kw)


# ---- happy path -----------------------------------------------------------------------------------

def test_authorized_intent_returned():
    out = _gate().authorize(_intent(), GOOD, now=1000)
    assert isinstance(out, AuthorizedIntent)
    assert out.caller_id == "5Caller" and out.target_book == "data-uuid"
    assert out.params == {"title": "hi", "visibility": "public"}


# ---- the reject matrix (all raise the UNIFORM Rejected) -------------------------------------------

def test_unauthenticated_rejected():
    with pytest.raises(Rejected):
        _gate().authorize(_intent(), object(), now=1000)      # not the GOOD sentinel → authenticate None


def test_disallowed_kind_rejected():
    with pytest.raises(Rejected):
        _gate().authorize(_intent(kind="delete_all"), GOOD, now=1000)


def test_code_book_target_rejected_even_if_authority_map_is_wrong():
    g = _gate(kind_targets={"post": {"code-uuid"}})
    with pytest.raises(Rejected):
        g.authorize(_intent(target_book="code-uuid"), GOOD, now=1000)


def test_env_isolation_testnet_cannot_write_mainnet_book():
    g = _gate(env="testnet", kind_targets={"post": {"mainnet-data"}}, is_actant=lambda b, a: True)
    with pytest.raises(Rejected):
        g.authorize(_intent(target_book="mainnet-data"), GOOD, now=1000)
    g2 = _gate(env="mainnet", kind_targets={"post": {"mainnet-data"}}, is_actant=lambda b, a: True)
    assert g2.authorize(_intent(target_book="mainnet-data"), GOOD, now=1000).target_book == "mainnet-data"


def test_gate_rejects_unknown_env():
    with pytest.raises(ValueError, match="environment"):
        RuntimeGate(_cfg(), _registry(), InMemoryNonceStore(ttl_seconds=300), env="staging",
                    kind_targets={"post": {"data-uuid"}}, authenticate=_fake_auth,
                    is_actant=lambda b, a: True)


def test_undeclared_target_rejected():
    with pytest.raises(Rejected):
        _gate().authorize(_intent(target_book="some-other-book"), GOOD, now=1000)


def test_bad_params_rejected():
    with pytest.raises(Rejected):
        _gate().authorize(_intent(params={"visibility": "public"}), GOOD, now=1000)   # missing required title
    with pytest.raises(Rejected):
        _gate().authorize(_intent(params={"title": "hi", "visibility": "secret"}), GOOD, now=1000)  # bad vocab


def test_replay_rejected():
    g = _gate()
    assert g.authorize(_intent(nonce="dup"), GOOD, now=1000)          # first use ok
    with pytest.raises(Rejected):
        g.authorize(_intent(nonce="dup"), GOOD, now=1000)             # same nonce → replay
    assert g.authorize(_intent(nonce="fresh"), GOOD, now=1000)        # a new nonce is fine


def test_missing_nonce_rejected():
    with pytest.raises(Rejected):
        _gate().authorize(_intent(nonce=""), GOOD, now=1000)


def test_lost_entitlement_rejected():
    g = _gate(is_actant=lambda b, a: False)
    with pytest.raises(Rejected):
        g.authorize(_intent(), GOOD, now=1000)


def test_unauthenticated_does_not_burn_the_nonce():
    g = _gate()
    with pytest.raises(Rejected):
        g.authorize(_intent(nonce="n9"), object(), now=1000)
    assert g.authorize(_intent(nonce="n9"), GOOD, now=1000)


# ---- the real api-participant auth lane -----------------------------------------------------------

def test_api_key_authenticator_real():
    from content.api_participant import mint_api_participant
    secret, key_id, rec = mint_api_participant("streamer-1", scopes=("deposit",))
    auth = api_key_authenticator(fetch_record=lambda k: rec if k == key_id else None, require_scope="deposit")
    intent = _intent(nonce="api-nonce")
    ok = auth(ApiCredential(key_id, secret), intent)
    assert ok == Authn(f"api:{rec['participant_id']}", "api-nonce")   # caller-supplied nonce for the api lane
    assert auth(ApiCredential(key_id, "wrong-secret"), intent) is None
    assert auth(ApiCredential("unknown", secret), intent) is None
    assert api_key_authenticator(fetch_record=lambda k: rec, require_scope="stream")(
        ApiCredential(key_id, secret), intent) is None                # wrong scope → None


# ---- the real R3 (device-signed) auth lane + the DEFECT regressions --------------------------------

def _r3():
    """A gate wired with the REAL r3_authenticator + a signer that binds a token to an intent."""
    from content.reqauth import device_pub_hex, make_delegation, new_device_key, sign_request
    dev = new_device_key()
    caller = "5CallerR3"
    chain_verify = lambda a, m, s: a == caller and s == "CHAINSIG"           # noqa: E731
    delegation = make_delegation(caller, device_pub_hex(dev), expiry=9999, chain_sign=lambda m: "CHAINSIG")
    auth = r3_authenticator(chain_verify=chain_verify, now_fn=lambda: 1000, max_age_s=300)
    g = _gate(authenticate=auth)
    def sign_for(intent, *, nonce, book=None, ts=1000):
        # a correct client signs book=target_book, kuri=intent_kuri(intent); tests override to attack the binding
        return sign_request(dev, book=book or intent.target_book, kuri=intent_kuri(intent), ts=ts, nonce=nonce)
    return g, delegation, sign_for, caller, sign_request, dev


def test_r3_happy_path_through_the_gate():
    g, delegation, sign_for, caller, _, _ = _r3()
    intent = _intent(nonce="unused-by-r3")
    tok = sign_for(intent, nonce="sig-1")
    out = g.authorize(intent, R3Credential(tok, delegation), now=1000)
    assert out.caller_id == caller


def test_r3_replay_with_a_FRESH_intent_nonce_is_blocked():
    # THE defect: the gate must record the SIGNED token.nonce, not the caller-chosen intent.nonce. A captured
    # signed request replayed with a different intent.nonce (same signed token) must be REJECTED.
    g, delegation, sign_for, _, _, _ = _r3()
    intent = _intent(nonce="intent-nonce-A")
    tok = sign_for(intent, nonce="signed-nonce")
    assert g.authorize(intent, R3Credential(tok, delegation), now=1000)          # first use ok
    replay = _intent(nonce="intent-nonce-B")   # SAME content (binds) → SAME token reused → different intent.nonce
    with pytest.raises(Rejected):
        g.authorize(replay, R3Credential(tok, delegation), now=1000)             # signed nonce already spent


def test_r3_credential_is_bound_to_its_intent():
    # a token signed for one intent cannot authorize a DIFFERENT intent (content or target book)
    g, delegation, sign_for, _, sign_request, dev = _r3()
    intent_a = _intent(nonce="a")
    tok_a = sign_for(intent_a, nonce="n-a")
    # (a) different params → different intent_kuri → binding fails
    evil = Intent(kind="post", target_book="data-uuid",
                  params={"title": "EVIL", "visibility": "public"}, nonce="a")
    with pytest.raises(Rejected):
        g.authorize(evil, R3Credential(tok_a, delegation), now=1000)
    # (b) a token whose signed book != the intent's target_book → binding fails
    tok_wrongbook = sign_request(dev, book="other-book", kuri=intent_kuri(intent_a), ts=1000, nonce="n-b")
    with pytest.raises(Rejected):
        g.authorize(intent_a, R3Credential(tok_wrongbook, delegation), now=1000)
    # a bad chain signature → None → Rejected
    bad = _gate(authenticate=r3_authenticator(chain_verify=lambda a, m, s: False, now_fn=lambda: 1000))
    with pytest.raises(Rejected):
        bad.authorize(intent_a, R3Credential(tok_a, delegation), now=1000)


# ---- nonce store atomicity (defect 3) — the single-statement conditional upsert ---------------------

@pytest.mark.parametrize("make", [lambda: InMemoryNonceStore(ttl_seconds=300),
                                  lambda: SqliteNonceStore(":memory:", ttl_seconds=300)])
def test_record_if_new_is_exactly_once_per_live_nonce(make):
    s = make()
    assert s.record_if_new("x", now=1000) is True     # fresh
    assert s.record_if_new("x", now=1000) is False     # live → replay (never two True for one live nonce)
    assert s.record_if_new("x", now=1301) is True      # expired (ttl 300) → reusable
