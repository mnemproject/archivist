from coordinator.decision import GrantTarget
from coordinator.verify import ChainSetOracle, ScribeReferralPolicy


class FakeResult:
    def __init__(self, value):
        self.value = value


class FakeClient:
    """Mimics substrate-interface .query for the two bool ValueQuery maps."""

    def __init__(self, scribes=(), custodians=()):
        self._sets = {"ScribeSetMap": set(scribes), "CustodianSetMap": set(custodians)}
        self.calls = []

    def query(self, module, storage, params):
        self.calls.append((module, storage, tuple(params)))
        return FakeResult(params[0] in self._sets[storage])


def test_scribe_membership_queries_scribe_set_map():
    o = ChainSetOracle(FakeClient(scribes={"5S"}))
    assert o.is_in_set(GrantTarget.SCRIBE, "5S") is True
    assert o.is_in_set(GrantTarget.SCRIBE, "5X") is False


def test_custodian_membership_queries_custodian_set_map():
    c = FakeClient(custodians={"5C"})
    o = ChainSetOracle(c)
    assert o.is_in_set(GrantTarget.CUSTODIAN, "5C") is True
    assert c.calls[-1] == ("Metarium", "CustodianSetMap", ("5C",))


def test_absent_decodes_to_false():
    class NoneClient:
        def query(self, *a):
            return FakeResult(None)

    assert ChainSetOracle(NoneClient()).is_in_set(GrantTarget.SCRIBE, "5X") is False


def test_referral_authorized_only_for_existing_scribe():
    pol = ScribeReferralPolicy(ChainSetOracle(FakeClient(scribes={"5Ref"})))
    assert pol.is_authorized_referrer("5Ref") is True
    assert pol.is_authorized_referrer("5Stranger") is False


def test_empty_referrer_not_authorized():
    pol = ScribeReferralPolicy(ChainSetOracle(FakeClient(scribes={"5Ref"})))
    assert pol.is_authorized_referrer("") is False
    assert pol.is_authorized_referrer("   ") is False


def test_connect_dials_the_chain_through_the_reconnect_armor(monkeypatch):
    """THE WEDGE REGRESSION (mnembyte join_project, 2026-08-07). `connect()` built a bare
    `SubstrateInterface(url=ws_url)`, and `coordinator.api:live_app` holds the resulting oracle for the
    whole process — one idle-dropped websocket then wedges every membership read permanently, because
    substrate-interface does not auto-reconnect.

    Asserted STRUCTURALLY — on the IDENTITY of the client the oracle holds — never on source text (a text
    pin is satisfied by a comment, and pinning one spelling of the old dial lets a kwarg variant restore
    the bug). The import in `connect()` is call-time lazy, so `mnembook.client` is faked here; it is not
    on this suite's path."""
    import sys
    import types

    from coordinator import verify as verify_mod

    # NOT a bare object(): a reintroduction that keeps the dial and strips the armor
    # (`getattr(dialed, '_inner', dialed)`) would fall back to a bare sentinel and pass. Giving
    # the double an `_inner` makes that unwrap visible to the identity assertion.
    sentinel = type('_Dialed', (), {'_inner': object()})()
    monkeypatch.setitem(sys.modules, "mnembook.client",
                        types.SimpleNamespace(dial_substrate=lambda url: sentinel))

    oracle = verify_mod.connect("ws://node:9944")
    assert oracle._client is sentinel, \
        "coordinator.verify.connect no longer dials through the reconnect armor"
