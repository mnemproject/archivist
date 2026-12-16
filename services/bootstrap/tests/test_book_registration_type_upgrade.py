"""F1 (#411): a book-local type doc must UPGRADE on a `$version` mismatch, not merely be defined if absent.

`book_registration` is book-LOCAL (`available("book_registration") is False` — there is no global bundle
copy), and `Databook.file_record` validates `strict=True` (`additionalProperties: False`) against the
resolved schema, which `book_local_resolver` takes from THE BOOK'S OWN `/.ytypes/book_registration.ytype`.
`stack.register_book` used to register the type if-absent-only, so a ledger that already held v1.0.0 never
learned `origin_request` and the first stamped registration was REJECTED — per console Approve on any
pre-existing tenant: book created on chain, key minted + persisted, writer granted, `register_book` raises,
toolbox 500, `no_retry`, task dropped, terminal `failed`. An orphan book, a live grant, and NO dedup stamp,
so a manual re-Approve provisions another one.

These tests drive the REAL path — a real `Stack.register_book` into a real inventory book over the faithful
MetariumFake, with the book's type doc forced back to the pre-change one that live ledgers actually carry.
No fake that accepts anything.
"""
import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.project_flow import create_project  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.book_local_types import read_local_type  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.schema import YObjValidationError  # noqa: E402
from physical.app_registry import BOOK_REGISTRATION_LOCAL_TYPE  # noqa: E402

KEY = generate_key()
OWNER = "5Owner00000000000000000000000000000000000000000000"


def _pre_411_type_doc() -> dict:
    """The `book_registration` doc as it was filed before `origin_request` existed — v1.0.0, and its schema
    carries no `origin_request` (nor the later `origin_requester`) property. This is what a ledger
    provisioned before #411 holds."""
    doc = copy.deepcopy(BOOK_REGISTRATION_LOCAL_TYPE)
    doc["$version"] = "1.0.0"
    doc["schema"]["properties"].pop("origin_request")
    doc["schema"]["properties"].pop("origin_requester")
    return doc


def _v1_1_type_doc() -> dict:
    """The 1.1.0 doc — `origin_request` present, `origin_requester` not yet: what a ledger provisioned
    between #411 and the membership-gate fix holds."""
    doc = copy.deepcopy(BOOK_REGISTRATION_LOCAL_TYPE)
    doc["$version"] = "1.1.0"
    doc["schema"]["properties"].pop("origin_requester")
    return doc


def _stack(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "dep"),
                         index_db_path=str(tmp_path / "dep-i.db"), inventory_channel_id=1)
    s = build_stack(cfg, chain_client=chain, content_key=KEY)
    s.mnembook.create_channel("cust", signer="cust")     # consume ch1 = custodian inventory
    s.mnembook.add_actant(1, "cust", signer="cust")
    return s


def _project(tmp_path):
    """A real stack with a real project + its two books registered — i.e. an inventory that already holds a
    `book_registration` type doc and real registration leaves, like a live ledger."""
    s = _stack(tmp_path)
    out = create_project(s, project_id="proj-a", owner=OWNER, custodian="cust", signer="cust",
                         committed_at="t1", codebook_source="empty")
    return s, out


def _book_type_doc(s):
    return read_local_type(s.inventory._tree, "book_registration", key=s.inventory.key)


def _rollback_to_pre_411(s):
    """Force the ledger's own copy of the type doc back to the pre-change one — `if_absent=False` supersedes
    in place, which is exactly the state a ledger provisioned by an older build is in."""
    s.inventory.define_type(_pre_411_type_doc(), signer="cust", if_absent=False)
    s.inventory.anchor(signer="cust", committed_at="t2")
    assert "origin_request" not in _book_type_doc(s)["schema"]["properties"]


def test_a_ledger_carrying_the_pre_411_type_doc_accepts_a_stamped_registration(tmp_path):
    s, _ = _project(tmp_path)
    _rollback_to_pre_411(s)
    cid, bk = s.create_book("cust", signer="cust")          # a book with no registration yet

    # THE LIVE BREAK: this used to raise `YObjValidationError: book_registration: Additional properties are
    # not allowed ('origin_request' was unexpected)` — after the chain writes had already landed.
    s.register_book(bk, cid, "proj-a", signer="cust", committed_at="t3", purpose="notes",
                    origin_request="req-1", origin_requester=OWNER)

    # the ledger's OWN doc was upgraded in place, and the record reads back WITH both stamps.
    doc = _book_type_doc(s)
    assert doc["$version"] == BOOK_REGISTRATION_LOCAL_TYPE["$version"] == "1.6.0"
    assert "origin_request" in doc["schema"]["properties"]
    assert "origin_requester" in doc["schema"]["properties"]
    stamped = [r for r in s.inventory.list_book_registrations() if r["book_uuid"] == bk]
    assert [(r["origin_request"], r["origin_requester"]) for r in stamped] == [("req-1", OWNER)]


def test_a_ledger_carrying_the_1_1_0_doc_accepts_an_origin_requester_stamp(tmp_path):
    # the SAME live-break shape, one version later: a ledger provisioned between #411 and the
    # membership-gate fix holds 1.1.0 (origin_request, no origin_requester) and would reject the first
    # registration stamped with WHOM the request was fulfilled for — unless register-or-upgrade bumps it.
    s, _ = _project(tmp_path)
    s.inventory.define_type(_v1_1_type_doc(), signer="cust", if_absent=False)
    s.inventory.anchor(signer="cust", committed_at="t2")
    cid, bk = s.create_book("cust", signer="cust")
    s.register_book(bk, cid, "proj-a", signer="cust", committed_at="t3", purpose="notes",
                    origin_request="req-1", origin_requester=OWNER)
    doc = _book_type_doc(s)
    assert doc["$version"] == "1.6.0" and "origin_requester" in doc["schema"]["properties"]
    stamped = [r for r in s.inventory.list_book_registrations() if r["book_uuid"] == bk]
    assert [r["origin_requester"] for r in stamped] == [OWNER]


def test_the_pre_411_doc_really_would_reject_it(tmp_path):
    # the counterweight: prove the rollback models the live break rather than a no-op fixture. Filing the
    # SAME record through `file_book_registration` (which does not ensure the type) against the old doc
    # raises — so the test above passes because of the UPGRADE, not because the validation is toothless.
    from physical.app_registry import build_book_registration

    s, _ = _project(tmp_path)
    _rollback_to_pre_411(s)
    reg = build_book_registration("bk-x", 9, "proj-a", purpose="notes", origin_request="req-1")
    with pytest.raises(YObjValidationError, match="origin_request"):
        s.inventory.file_book_registration(reg, signer="cust", committed_at="t3")


def test_an_up_to_date_ledger_writes_no_extra_type_leaf(tmp_path):
    # register-or-upgrade must be a genuine no-op once current: no type leaf, no extra anchor per
    # registration (this is the common path — every create_book on a current tenant).
    s, _ = _project(tmp_path)
    assert _book_type_doc(s)["$version"] == "1.6.0"
    assert s.inventory.ensure_book_registration_type(signer="cust", committed_at="t3") is None
    cid, bk = s.create_book("cust", signer="cust")
    s.register_book(bk, cid, "proj-a", signer="cust", committed_at="t4", purpose="notes",
                    origin_request="req-1")
    assert _book_type_doc(s)["$version"] == "1.6.0"


def test_a_ledger_AHEAD_of_this_build_is_never_downgraded(tmp_path):
    # A book whose doc is NEWER than ours is left alone and does NOT raise. Writing our older doc back would
    # strip properties the newer build's already-filed records depend on; refusing outright would hard-break
    # exactly the deployments that are ahead — the same live-break shape this mechanism prevents, pointed the
    # other way. Type-doc evolution is additive, so the newer doc is a superset and our records still
    # validate against it.
    s, _ = _project(tmp_path)
    ahead = copy.deepcopy(BOOK_REGISTRATION_LOCAL_TYPE)
    ahead["$version"] = "1.9.0"
    ahead["schema"]["properties"]["future_field"] = {"type": "string"}
    s.inventory.define_type(ahead, signer="cust", if_absent=False)
    s.inventory.anchor(signer="cust", committed_at="t2")

    cid, bk = s.create_book("cust", signer="cust")
    s.register_book(bk, cid, "proj-a", signer="cust", committed_at="t3", purpose="notes",
                    origin_request="req-1")

    doc = _book_type_doc(s)
    assert doc["$version"] == "1.9.0"                       # NOT downgraded to 1.3.0
    assert "future_field" in doc["schema"]["properties"]    # the newer build's property survived
    stamped = [r for r in s.inventory.list_book_registrations() if r["book_uuid"] == bk]
    assert [r["origin_request"] for r in stamped] == ["req-1"]
