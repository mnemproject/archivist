import pytest

from coordinator.chain import ChainGrantSubmitter, GrantResult
from coordinator.decision import GrantTarget


class FakeReceipt:
    def __init__(self, ok, block_hash="0xabc", error_message=None):
        self.is_success = ok
        self.block_hash = block_hash
        self.error_message = error_message


class FakeClient:
    def __init__(self, ok=True):
        self.composed = []
        self.signed = []
        self._ok = ok

    def compose_call(self, module, call_function, call_params):
        c = {"module": module, "fn": call_function, "params": call_params}
        self.composed.append(c)
        return c

    def create_signed_extrinsic(self, call, keypair):
        e = {"call": call, "keypair": keypair}
        self.signed.append(e)
        return e

    def submit_extrinsic(self, ext, wait_for_inclusion=True):
        return FakeReceipt(self._ok, error_message=None if self._ok else "boom")


def test_scribe_grant_uses_node_param_and_scribe_key():
    c = FakeClient()
    sub = ChainGrantSubmitter(c, scribe_admin_key="SCRIBE_KEY", custodian_admin_key="CUST_KEY")
    res = sub.grant("5Target", GrantTarget.SCRIBE)
    assert isinstance(res, GrantResult) and res.success is True
    assert c.composed[0]["fn"] == "force_add_node_to_scribe_set"
    assert c.composed[0]["params"] == {"node": "5Target"}        # scribe param is `node`
    assert c.signed[0]["keypair"] == "SCRIBE_KEY"                 # signed by ScribeAdmin


def test_custodian_grant_uses_custodian_param_and_custodian_key():
    c = FakeClient()
    sub = ChainGrantSubmitter(c, scribe_admin_key="SCRIBE_KEY", custodian_admin_key="CUST_KEY")
    sub.grant("5Target", GrantTarget.CUSTODIAN)
    assert c.composed[0]["fn"] == "force_add_node_to_custodian_set"
    assert c.composed[0]["params"] == {"custodian": "5Target"}    # custodian param is `custodian`
    assert c.signed[0]["keypair"] == "CUST_KEY"                   # signed by CustodianAdmin


def test_grant_directly_signed_no_sudo_wrapping():
    c = FakeClient()
    sub = ChainGrantSubmitter(c, scribe_admin_key="K")
    sub.grant("5Target", GrantTarget.SCRIBE)
    # Exactly one composed call, and it's the metarium call itself (not wrapped in Sudo).
    assert len(c.composed) == 1
    assert c.composed[0]["module"] == "Metarium"


def test_failed_submit_reports_error():
    sub = ChainGrantSubmitter(FakeClient(ok=False), scribe_admin_key="K")
    res = sub.grant("5Target", GrantTarget.SCRIBE)
    assert res.success is False
    assert res.error == "boom"


def test_missing_admin_key_raises():
    sub = ChainGrantSubmitter(FakeClient(), scribe_admin_key=None)
    with pytest.raises(ValueError):
        sub.grant("5Target", GrantTarget.SCRIBE)


def test_connect_dials_the_chain_through_the_reconnect_armor(monkeypatch):
    """THE WEDGE REGRESSION (mnembyte join_project, 2026-08-07). `connect()` built a bare
    `SubstrateInterface(url=ws_url)`, and `coordinator.api:live_app` holds the resulting submitter for the
    whole process. substrate-interface keeps a long-lived websocket and does NOT auto-reconnect, so one
    idle-dropped socket turns every later chain read into an uncaught BrokenPipeError — permanently.

    Asserted STRUCTURALLY — on the IDENTITY of the client the submitter ends up holding — never on source
    text: a text pin is satisfied by a comment mentioning `dial_substrate`, and pinning one spelling of
    the old dial lets `SubstrateInterface(ws_url)` restore the bug untouched. The imports in `connect()`
    are call-time lazy, so both modules are faked here (the sibling `mnembook` is not on this suite's path
    and `substrateinterface` is a live-only extra)."""
    import sys
    import types

    from coordinator import chain as chain_mod

    # NOT a bare object(): a reintroduction that keeps the dial and strips the armor
    # (`getattr(dialed, '_inner', dialed)`) would fall back to a bare sentinel and pass. Giving
    # the double an `_inner` makes that unwrap visible to the identity assertion.
    sentinel = type('_Dialed', (), {'_inner': object()})()
    monkeypatch.setitem(sys.modules, "mnembook.client",
                        types.SimpleNamespace(dial_substrate=lambda url: sentinel))
    monkeypatch.setitem(sys.modules, "substrateinterface", types.SimpleNamespace(
        Keypair=types.SimpleNamespace(create_from_uri=lambda uri: f"key:{uri}")))

    submitter = chain_mod.connect("ws://node:9944", scribe_admin_suri="//Alice")
    assert submitter._client is sentinel, \
        "coordinator.chain.connect no longer dials through the reconnect armor"


def test_grant_probes_the_connection_before_compose_so_the_armor_is_not_INERT():
    """Dialing through the armor is NOT enough on this path, and the review caught the PR claiming it was.

    `_ReconnectingSubstrate` only reconnects on the calls in `_RETRY_READS`. `grant`'s three —
    `compose_call`, `create_signed_extrinsic`, `submit_extrinsic` — are none of them: they pass straight
    through, and the internal reads they make happen on the INNER object where the wrapper cannot see them.
    So without a probe the armor is inert here and an idle-dropped socket still surfaces as BrokenPipeError
    deep inside `compose_call`, wedging every later grant on a warm process — the exact failure the armor
    was adopted to close. `get_chain_head` IS retried, so probing with it heals first."""
    calls = []

    class _StaleThenLive:
        def __init__(self):
            self.dead = True

        def get_chain_head(self):
            calls.append("probe")
            if self.dead:                      # the wrapper would reconnect here; the fake just heals
                self.dead = False
                raise BrokenPipeError(32, "Broken pipe")
            return "0xhead"

        def compose_call(self, *a, **k):
            calls.append("compose")
            if self.dead:
                raise BrokenPipeError(32, "Broken pipe")
            return "call"

        def create_signed_extrinsic(self, **k):
            calls.append("sign")
            return "ext"

        def submit_extrinsic(self, ext, **k):
            calls.append("submit")
            return type("R", (), {"is_success": True, "block_hash": "0xb"})()

    sub = ChainGrantSubmitter(_StaleThenLive(), scribe_admin_key="k")
    out = sub.grant("5Target", GrantTarget.SCRIBE)

    assert out.success is True
    assert calls[0] == "probe", "compose ran before the connection was probed — the armor is inert"
    assert calls[1:] == ["compose", "sign", "submit"]


def test_the_probe_never_masks_the_real_submit_error():
    """A probe that raises must not become the error the operator sees — the compose/submit below surfaces
    the real one."""
    class _AlwaysDead:
        def get_chain_head(self):
            raise BrokenPipeError(32, "Broken pipe")

        def compose_call(self, *a, **k):
            raise RuntimeError("the REAL failure")

    sub = ChainGrantSubmitter(_AlwaysDead(), scribe_admin_key="k")
    with pytest.raises(RuntimeError, match="the REAL failure"):
        sub.grant("5Target", GrantTarget.SCRIBE)


def test_a_client_without_the_probe_is_a_no_op_not_a_crash():
    """A bare/fake client (no `get_chain_head`) must still grant — the probe is best-effort."""
    class _Plain:
        def compose_call(self, *a, **k):
            return "call"

        def create_signed_extrinsic(self, **k):
            return "ext"

        def submit_extrinsic(self, ext, **k):
            return type("R", (), {"is_success": True, "block_hash": "0xb"})()

    out = ChainGrantSubmitter(_Plain(), scribe_admin_key="k").grant("5T", GrantTarget.SCRIBE)
    assert out.success is True
