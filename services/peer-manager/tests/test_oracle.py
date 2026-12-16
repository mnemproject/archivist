from peer_manager.oracle import ChainScribeOracle


class FakeResult:
    def __init__(self, value):
        self.value = value


class FakeClient:
    """Mimics substrate-interface .query for a bool ValueQuery map (absent -> False)."""

    def __init__(self, scribes):
        self._scribes = set(scribes)
        self.calls = []

    def query(self, module, storage, params):
        self.calls.append((module, storage, tuple(params)))
        return FakeResult(params[0] in self._scribes)


def test_is_scribe_true_for_member():
    o = ChainScribeOracle(FakeClient({"5Scribe"}))
    assert o.is_scribe("5Scribe") is True


def test_is_scribe_false_for_non_member():
    o = ChainScribeOracle(FakeClient({"5Scribe"}))
    assert o.is_scribe("5Other") is False


def test_query_targets_metarium_scribe_set_map():
    client = FakeClient({"5Scribe"})
    ChainScribeOracle(client).is_scribe("5Addr")
    assert client.calls == [("Metarium", "ScribeSetMap", ("5Addr",))]


def test_none_value_defaults_to_false():
    class NoneClient:
        def query(self, *a):
            return FakeResult(None)

    assert ChainScribeOracle(NoneClient()).is_scribe("5Addr") is False


def test_oracle_satisfies_admission_protocol():
    # The manager only needs .is_scribe(address) -> bool; ChainScribeOracle provides it.
    from peer_manager.admission import AdmissionRequest, Decision, decide

    o = ChainScribeOracle(FakeClient({"5Scribe"}))
    assert decide(AdmissionRequest("12D3A", "5Scribe"), o).decision is Decision.AUTO_APPROVE
    assert decide(AdmissionRequest("12D3B", "5New"), o).decision is Decision.QUEUE_FOR_HUMAN


def test_connect_dials_the_chain_through_the_reconnect_armor(monkeypatch):
    """THE WEDGE REGRESSION (mnembyte join_project, 2026-08-07). `connect()` built a bare
    `SubstrateInterface(url=url)`, and `peer_manager.api:live_app` holds the resulting oracle for the whole
    process — substrate-interface keeps a long-lived websocket with no auto-reconnect, so one idle-dropped
    socket turns every later scribe read into an uncaught BrokenPipeError, permanently.

    Asserted STRUCTURALLY — on the IDENTITY of the client the oracle holds — never on source text (a text
    pin is satisfied by a comment mentioning `dial_substrate`, and pinning one spelling of the old dial
    lets `SubstrateInterface(url)` restore the bug untouched). The import in `connect()` is call-time
    lazy, so `mnembook.client` is faked here; it is not on this suite's path."""
    import sys
    import types

    from peer_manager import oracle as oracle_mod

    # NOT a bare object(): a reintroduction that keeps the dial and strips the armor
    # (`getattr(dialed, '_inner', dialed)`) would fall back to a bare sentinel and pass. Giving
    # the double an `_inner` makes that unwrap visible to the identity assertion.
    sentinel = type('_Dialed', (), {'_inner': object()})()
    monkeypatch.setitem(sys.modules, "mnembook.client",
                        types.SimpleNamespace(dial_substrate=lambda url: sentinel))

    built = oracle_mod.connect("ws://node:9944")
    assert built._client is sentinel, \
        "peer_manager.oracle.connect no longer dials through the reconnect armor"
