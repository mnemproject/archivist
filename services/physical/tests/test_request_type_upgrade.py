"""The `request` type's REGISTER-OR-UPGRADE write path (D1 / gate F1 on #422) — over a real persisted book.

WHY THIS FILE EXISTS. #422 bumped `REQUEST_LOCAL_TYPE` to 1.1.0 to pick up #411's upgrade mechanism, but the
bump was INERT: `local_type_state`'s only callers were `ensure_book_registration_type`,
`bootstrap.app_install._ensure_local_type` and `content.keygrants._ensure_type`. `define_request_type` is
version-BLIND (`if_absent=False`) and runs only at book FOUNDING, and `file_request` / `_advance_request` /
`respond_to_request` never registered or upgraded the type at all. So on a request book founded before the doc
drifted, the stored `$version` never moved and strict validation against the book's OWN copy rejected a
current request outright — and not merely the `response`/`responded_at` the correspondence-reply path writes:
`created_at` and `params` were rejected too, so even FILING a `message` or `create_book` was impossible.

`Inventory.ensure_request_type`, called from `file_request`, is what makes the bump do work. These tests drive
the whole exposure end to end on a PRE-DRIFT book: file → advance → respond, plus the hands-off rules
(current, AHEAD, MAJOR) so the ensure cannot regress into an unconditional version-blind write.

SEVERITY, ON THE RECORD: mnembyte's live ch2 request book is almost certainly NOT affected — the 2026-07-27
end-to-end run filed a request, approved it, and `respond_to_request` wrote `response`/`responded_at`
successfully, which is impossible against a pre-drift doc. This is a latent risk for OLDER or
externally-founded books, not an active outage.
"""
import copy

import pytest
from _invkit import ChainedMnembook, make_book

from content.book_local_types import (TYPE_AHEAD, TYPE_CURRENT, TYPE_MAJOR_MISMATCH, TYPE_STALE,
                                      local_type_state, read_local_type)
from content.schema import YObjValidationError
from physical.requests import REQUEST_LOCAL_TYPE, build_request, respond_to_request

NOW = "2026-07-28T00:00:00Z"
# The properties a pre-drift 1.0.0 `request` doc did NOT have. `created_at` and `params` are the ones that
# make the exposure total rather than reply-only: every current request carries both.
DRIFTED_IN = ("created_at", "params", "response", "responded_at", "in_reply_to", "routed_to", "routed_at")


def _pre_drift() -> dict:
    """The `request` doc as a book founded before the drift carries it: $version 1.0.0, without the
    properties the type gained while its version stayed frozen."""
    doc = copy.deepcopy(REQUEST_LOCAL_TYPE)
    doc["$version"] = "1.0.0"
    for prop in DRIFTED_IN:
        doc["schema"]["properties"].pop(prop, None)
    return doc


def _book(tmp_path, sub="content"):
    return make_book(tmp_path / sub, mnembook=ChainedMnembook())


def _stored(book) -> dict:
    return read_local_type(book._tree, "request", key=book.key)


def _message(created_at=NOW, body="is the provisioner done?"):
    return build_request("message", "custodian", "5Requester", created_at=created_at,
                         params={"body": body})


def test_the_shipped_doc_declares_the_drifted_properties_at_a_bumped_version():
    # the bump is load-bearing, not decoration — `local_type_state` is version-driven.
    for prop in DRIFTED_IN:
        assert prop in REQUEST_LOCAL_TYPE["schema"]["properties"], prop
    assert REQUEST_LOCAL_TYPE["$version"] != "1.0.0"


def test_a_pre_drift_book_is_seen_as_stale(tmp_path):
    book = _book(tmp_path)
    book.define_type(_pre_drift(), signer="cust", if_absent=False)
    book.anchor(signer="cust", committed_at=NOW)
    assert local_type_state(book._tree, REQUEST_LOCAL_TYPE, key=book.key) == TYPE_STALE


def test_ensure_request_type_upgrades_a_pre_drift_book(tmp_path):
    book = _book(tmp_path)
    book.define_type(_pre_drift(), signer="cust", if_absent=False)
    book.anchor(signer="cust", committed_at=NOW)
    assert _stored(book)["$version"] == "1.0.0"

    assert book.ensure_request_type(signer="cust", committed_at=NOW) is not None
    assert _stored(book)["$version"] == REQUEST_LOCAL_TYPE["$version"]
    for prop in DRIFTED_IN:
        assert prop in _stored(book)["schema"]["properties"], prop
    assert local_type_state(book._tree, REQUEST_LOCAL_TYPE, key=book.key) == TYPE_CURRENT


def test_filing_into_a_pre_drift_book_now_upgrades_instead_of_being_rejected(tmp_path):
    """THE HEADLINE FIX. Before `file_request` ensured the type, this raised
    `YObjValidationError request: Additional properties are not allowed ('created_at', 'params' were
    unexpected)` and the stored `$version` never moved."""
    book = _book(tmp_path)
    book.define_type(_pre_drift(), signer="cust", if_absent=False)
    book.anchor(signer="cust", committed_at=NOW)

    kuri, path = book.file_request(_message(), signer="cust", committed_at=NOW)
    assert kuri and path
    assert _stored(book)["$version"] == REQUEST_LOCAL_TYPE["$version"]   # the write path upgraded it
    (filed,) = book.list_requests()
    assert filed["kind"] == "message" and filed["params"]["body"]


def test_the_whole_correspondence_exchange_survives_a_pre_drift_book(tmp_path):
    """file → advance → respond, the full shipped reply path (#406/#209), driven from a PRE-DRIFT doc. The
    advance and the answer both re-file through `file_request`, so one ensure covers all three writes."""
    book = _book(tmp_path)
    book.define_type(_pre_drift(), signer="cust", if_absent=False)
    book.anchor(signer="cust", committed_at=NOW)

    req = _message()
    book.file_request(req, signer="cust", committed_at=NOW)
    book.update_request_status(req["uuid"], "in_progress", created_at=NOW, signer="cust", committed_at=NOW)

    (cur,) = book.list_requests()
    answered = respond_to_request(cur, "yes — increment D landed", at="2026-07-28T01:00:00Z")
    book.file_request(answered, signer="cust", committed_at=NOW)

    (final,) = book.list_requests()
    assert final["status"] == "closed"
    assert final["response"] == "yes — increment D landed"
    assert final["responded_at"] == "2026-07-28T01:00:00Z"


def test_ensure_is_a_no_op_on_a_current_book(tmp_path):
    book = _book(tmp_path)
    assert book.ensure_request_type(signer="cust", committed_at=NOW) is not None      # absent → files
    before = book._tree.resolve("/.ytypes/request.ytype")
    assert book.ensure_request_type(signer="cust", committed_at=NOW) is None          # current → nothing
    assert book.pending == ()
    assert book._tree.resolve("/.ytypes/request.ytype") == before


def test_ensure_never_downgrades_a_book_that_is_ahead(tmp_path):
    book = _book(tmp_path)
    ahead = copy.deepcopy(REQUEST_LOCAL_TYPE)
    ahead["$version"] = "1.99.0"
    ahead["schema"]["properties"]["future_field"] = {"type": "string"}
    book.define_type(ahead, signer="cust", if_absent=False)
    book.anchor(signer="cust", committed_at=NOW)

    assert local_type_state(book._tree, REQUEST_LOCAL_TYPE, key=book.key) == TYPE_AHEAD
    assert book.ensure_request_type(signer="cust", committed_at=NOW) is None
    assert _stored(book)["$version"] == "1.99.0"
    assert "future_field" in _stored(book)["schema"]["properties"]
    # and our own records still validate against the newer additive superset
    book.file_request(_message(), signer="cust", committed_at=NOW)
    assert _stored(book)["$version"] == "1.99.0"


def test_a_major_gap_hands_off_and_the_write_fails_loudly(tmp_path):
    """The documented consequence of the MAJOR verdict: no silent strip, and no silent success either. A book
    at a different MAJOR is left untouched, and the record write RAISES against its own older copy."""
    book = _book(tmp_path)
    major = _pre_drift()
    major["$version"] = "0.9.0"          # a different MAJOR from this build's 1.x
    book.define_type(major, signer="cust", if_absent=False)
    book.anchor(signer="cust", committed_at=NOW)

    assert local_type_state(book._tree, REQUEST_LOCAL_TYPE, key=book.key) == TYPE_MAJOR_MISMATCH
    assert book.ensure_request_type(signer="cust", committed_at=NOW) is None
    assert _stored(book)["$version"] == "0.9.0"
    with pytest.raises(YObjValidationError):
        book.file_request(_message(), signer="cust", committed_at=NOW)
