"""Phase 3c — the closed-predicate validator is wired into the inventory write-path.

`put_asset` rejects a yObj whose `graph[]` carries an unknown edge predicate BEFORE sealing it, so a
typo'd or free-text predicate can never enter an immutable, content-addressed inventory entry. The
rejection is total: nothing is filed on the channel and the book's root_kuri does not move.
"""
import pytest

from content.factory import make_yobj
from content.predicates import UnknownPredicate

from _invkit import FakeMnembook, make_book


def _device_with(predicate):
    """A schema-valid device record whose single edge carries `predicate` — so the ONLY thing under test
    is the predicate gate (the rest of the yObj passes the validation gate)."""
    d = make_yobj("device", device_kind="compute_host", name="node")
    d["graph"] = [{"predicate": predicate, "ytype": "/ytypes/location/", "ytype_label": "Location",
                   "yobj": "/locations/rack.yobj", "yobj_label": "rack"}]
    return d


def test_known_predicate_is_accepted(tmp_path):
    b = make_book(tmp_path / "c")
    b.put_asset("dev-1", _device_with("spatial:within"), signer="c")   # valid edge
    assert b.get_asset("dev-1")["graph"][0]["predicate"] == "spatial:within"


def test_unknown_predicate_is_rejected_before_sealing(tmp_path):
    mb = FakeMnembook()
    b = make_book(tmp_path / "c", channel_id=5, mnembook=mb)
    with pytest.raises(UnknownPredicate):
        b.put_asset("dev-1", _device_with("custody:withinn"), signer="c")   # typo
    # rejected BEFORE sealing: nothing filed on the channel, no root_kuri, asset absent
    assert mb.arikuris == {}
    assert b.root_kuri is None
    with pytest.raises(KeyError):
        b.get_asset("dev-1")


def test_freetext_predicate_is_rejected(tmp_path):
    b = make_book(tmp_path / "c")
    with pytest.raises(UnknownPredicate):
        b.put_asset("dev-1", _device_with("within"), signer="c")   # the old free-text form
