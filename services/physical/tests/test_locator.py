import pytest

from physical.locator import CustodyError, CustodyGraph


def fleet():
    g = CustodyGraph()
    g.add_asset("dc-singapore", "place")
    g.add_asset("mnem-build", "machine")
    g.add_asset("operator-safe", "place")
    g.add_asset("hw1", "device")
    g.add_asset("5SudoShare", "key")
    g.add_asset("node-alice", "node")
    # node-alice runs on mnem-build, which is within dc-singapore
    g.add_edge("node-alice", "runs_on", "mnem-build")
    g.add_edge("mnem-build", "within", "dc-singapore")
    # the sudo-share key is sealed on hw1, which is within the operator's safe
    g.add_edge("5SudoShare", "sealed_on", "hw1")
    g.add_edge("hw1", "within", "operator-safe")
    return g


def test_node_locates_to_place_via_machine():
    g = fleet()
    assert g.locate("node-alice") == ["node-alice", "mnem-build", "dc-singapore"]
    assert g.where_is("node-alice") == "dc-singapore"
    assert g.is_located_at_place("node-alice") is True


def test_sealed_key_locates_to_place_via_device():
    g = fleet()
    assert g.locate("5SudoShare") == ["5SudoShare", "hw1", "operator-safe"]
    assert g.is_located_at_place("5SudoShare") is True


def test_stored_content_chain():
    g = CustodyGraph()
    g.add_asset("vault-a", "place")
    g.add_asset("gcs-bucket", "storage")
    g.add_asset("blob123", "content")
    g.add_edge("blob123", "stored_on", "gcs-bucket")
    g.add_edge("gcs-bucket", "within", "vault-a")
    assert g.where_is("blob123") == "vault-a"


def test_asset_with_no_location_returns_none():
    g = CustodyGraph()
    g.add_asset("orphan", "machine")
    assert g.where_is("orphan") is None
    assert g.is_located_at_place("orphan") is False


def test_incomplete_custody_not_at_place():
    # node runs_on machine, but the machine has no `within` -> terminal is a machine, not a place.
    g = CustodyGraph()
    g.add_asset("m", "machine")
    g.add_asset("n", "node")
    g.add_edge("n", "runs_on", "m")
    assert g.where_is("n") == "m"
    assert g.is_located_at_place("n") is False  # custody gap to flag


def test_cycle_raises():
    g = CustodyGraph()
    g.add_asset("a", "place")
    g.add_asset("b", "place")
    g.add_edge("a", "within", "b")
    g.add_edge("b", "within", "a")
    with pytest.raises(CustodyError):
        g.locate("a")


def test_double_location_edge_rejected():
    g = fleet()
    with pytest.raises(CustodyError):
        g.add_edge("mnem-build", "within", "operator-safe")  # already located


def test_unknown_predicate_rejected():
    g = fleet()
    with pytest.raises(CustodyError):
        g.add_edge("node-alice", "teleports_to", "dc-singapore")


def test_edge_to_unknown_asset_rejected():
    g = CustodyGraph()
    g.add_asset("n", "node")
    with pytest.raises(CustodyError):
        g.add_edge("n", "runs_on", "ghost-machine")


def test_locate_unknown_asset_raises():
    with pytest.raises(CustodyError):
        CustodyGraph().locate("nope")
