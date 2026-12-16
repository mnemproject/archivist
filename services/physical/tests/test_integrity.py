"""Eval 3 — the inventory book is SCHEMA-VALID + REFERENTIALLY CLOSED. Every catalogued yObj validates
against its schema, and every edge to hardware/a location points at a yObj DEFINED IN THE BOOK (not a bare
label or a missing reference). A clean book passes; a stub that fails the schema, or a connection to an
undefined location, fails and is named."""
from content.address import build_address
from content.location import build_location
from content.storage import build_storage

from physical.integrity import book_integrity

BOOK_REF = "evalbook"   # an archived content book a storage record legitimately points at (external)


def _clean_book():
    loc = build_location("rack", name="rack-a", label="Rack A")
    sto = build_storage("harddisk", serial_number="SN-1", name="disk-1",
                        stores=BOOK_REF, within="rack-a", fixity_anchor="blake3://abcd")
    addr = build_address("5Address1", key_class="control", name="op-key")
    return [("locations", loc), ("storage", sto), ("addresses", addr)]


def test_clean_book_is_valid():
    rep = book_integrity(_clean_book(), external_refs=[BOOK_REF])
    assert rep.ok, rep.summary()
    assert not rep.schema_invalid and not rep.consistency.dangling


def test_schema_invalid_yobj_is_flagged():
    # a record that slipped in incomplete (missing the base-required uuid) is NOT a real yObj
    book = _clean_book()
    del book[1][1]["uuid"]                                  # the storage record's uuid
    rep = book_integrity(book, external_refs=[BOOK_REF])
    assert not rep.ok
    assert rep.schema_invalid and "disk-1" in rep.schema_invalid[0][0]


def test_connection_to_undefined_location_is_flagged():
    # the disk says it lives `within` rack-b, but rack-b is NOT a yObj in the book — a label, not a reference
    sto = build_storage("harddisk", serial_number="SN-1", name="disk-1",
                        stores=BOOK_REF, within="rack-b", fixity_anchor="blake3://abcd")
    addr = build_address("5Address1", key_class="control", name="op-key")
    rep = book_integrity([("storage", sto), ("addresses", addr)], external_refs=[BOOK_REF])
    assert not rep.ok
    assert "rack-b" in rep.consistency.dangling             # the missing hardware reference is named


def test_external_book_ref_must_be_declared_or_it_dangles():
    # custody:storedOn -> the archived book is fine ONLY when declared external; otherwise it's a dangling ref
    rep = book_integrity(_clean_book())                     # no external_refs
    assert not rep.ok and BOOK_REF in rep.consistency.dangling
