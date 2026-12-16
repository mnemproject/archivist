from peer_manager.admission import AdmissionRequest, Decision, GrantBasis, decide


class FakeOracle:
    def __init__(self, scribes):
        self._scribes = set(scribes)

    def is_scribe(self, address):
        return address in self._scribes


def test_scribe_is_auto_approved():
    out = decide(AdmissionRequest(peer_id="12D3KooPeerA", address="5Scribe"), FakeOracle({"5Scribe"}))
    assert out.decision is Decision.AUTO_APPROVE
    assert out.basis is GrantBasis.SCRIBE


def test_non_scribe_is_queued_for_human():
    out = decide(AdmissionRequest(peer_id="12D3KooPeerB", address="5Newcomer"), FakeOracle({"5Scribe"}))
    assert out.decision is Decision.QUEUE_FOR_HUMAN
    assert out.basis is GrantBasis.NEWCOMER


def test_empty_peer_id_rejected():
    out = decide(AdmissionRequest(peer_id="  ", address="5Scribe"), FakeOracle({"5Scribe"}))
    assert out.decision is Decision.REJECT
    assert out.basis is None


def test_empty_address_rejected():
    out = decide(AdmissionRequest(peer_id="12D3Koo", address=""), FakeOracle(set()))
    assert out.decision is Decision.REJECT


def test_decision_does_not_consult_oracle_for_malformed_request():
    calls = []

    class CountingOracle:
        def is_scribe(self, address):
            calls.append(address)
            return True

    decide(AdmissionRequest(peer_id="", address="5Scribe"), CountingOracle())
    assert calls == []  # short-circuits before the oracle on malformed input
