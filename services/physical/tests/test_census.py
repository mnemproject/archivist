"""Eval 2's heart: the inventory census — "all infrastructure accounted for".

COMPLETENESS (every live thing has a record) + CONSISTENCY (right folder, closed predicates, every edge
resolves). A clean book over real builders is `accounted`; each defect (missing live key, mis-filed
record, dangling edge, bad predicate) flips it and is named in the report."""
from content.address import build_address
from content.location import build_location
from content.storage import build_storage

from physical.census import census


# natural key per folder: addresses join on the ss58; everything else on uuid/name.
def _key_for(folder, yobj):
    if folder == "addresses":
        return yobj.get("address")
    return yobj.get("name")  # disks/racks/services join on their human name (or serial), not the uuid5


BOOK_REF = "evalbook"  # the archived content book a storage record points at (external to the inventory)


def _clean_book():
    """A tiny but complete deployment census: one signing address, one location, one storage medium that
    lives `within` that location and `storedOn` the archived book."""
    loc = build_location("rack", name="rack-a", label="Rack A")
    sto = build_storage("harddisk", serial_number="SN-1", name="disk-1",
                        stores=BOOK_REF, within="rack-a", fixity_anchor="blake3://abcd")
    addr = build_address("5Address1", key_class="control", name="op-key")
    return [("locations", loc), ("storage", sto), ("addresses", addr)]


def _live():
    return {"addresses": ["5Address1"], "storage": ["disk-1"], "locations": ["rack-a"]}


def test_clean_book_is_accounted():
    rep = census(_clean_book(), _live(), key_for=_key_for, external_refs=[BOOK_REF])
    assert rep.accounted, rep.summary()
    assert not rep.missing and not rep.dangling and not rep.misfiled and not rep.bad_predicate


def test_missing_live_address_is_flagged():
    # the deployment runs a SECOND signing key that was never catalogued -> under-count
    live = {**_live(), "addresses": ["5Address1", "5Uncatalogued"]}
    rep = census(_clean_book(), live, key_for=_key_for, external_refs=[BOOK_REF])
    assert not rep.accounted
    assert rep.missing["addresses"] == ["5Uncatalogued"]


def test_dangling_edge_when_external_ref_not_declared():
    # the storage record's custody:storedOn -> the book; if we don't declare it external, it's dangling
    rep = census(_clean_book(), _live(), key_for=_key_for)  # no external_refs
    assert not rep.accounted
    assert BOOK_REF in rep.dangling


def test_dangling_edge_to_unknown_location():
    loc = build_location("rack", name="rack-a")
    sto = build_storage("harddisk", serial_number="SN-1", name="disk-1",
                        within="rack-ZZZ", fixity_anchor="blake3://abcd")  # points at a non-existent rack
    rep = census([("locations", loc), ("storage", sto)],
                 {"storage": ["disk-1"], "locations": ["rack-a"]}, key_for=_key_for)
    assert not rep.accounted
    assert "rack-ZZZ" in rep.dangling


def test_misfiled_record_is_flagged():
    # an address yObj filed under storage/ — function (folder_for) says addresses/
    addr = build_address("5Address1", name="op-key")
    rep = census([("storage", addr)], {}, key_for=_key_for)
    assert not rep.accounted
    assert rep.misfiled  # named by uuid/name


def test_extra_record_is_informational_not_a_failure():
    # a decommissioned disk still catalogued but no longer live -> reported as extra, still accounted
    book = _clean_book()
    book.append(("storage", build_storage("harddisk", serial_number="OLD", name="disk-old",
                                          stores=BOOK_REF, within="rack-a", status="decommissioned")))
    rep = census(book, _live(), key_for=_key_for, external_refs=[BOOK_REF])
    assert rep.accounted, rep.summary()
    assert rep.extra.get("storage") == ["disk-old"]
