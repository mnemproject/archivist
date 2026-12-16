"""NS2b on a REAL ledger and a REAL book (strict validation against each book's own type copy): a book in a
namespace with NO project (book_registration 1.4.0), a namespace registration with its display and requester
(namespace_registration 1.1.0, upgraded in place on a ledger provisioned at 1.0.0), and a namespace book's own
records — the project manifest and the children entries (plan D1, §A.1 step 4)."""
import copy

import pytest

from _invkit import ChainedMnembook, make_book

from physical.app_registry import (BOOK_REGISTRATION_LOCAL_TYPE, MANIFEST_LOCAL_TYPE,
                                   NAMESPACE_REGISTRATION_LOCAL_TYPE, build_book_registration, build_manifest,
                                   build_namespace_child, build_namespace_registration,
                                   find_registration_by_origin_request, namespace_books_group, project_uuid)
from physical.namespace_book import list_children, list_manifests, write_records

NOW = "2026-12-05T00:00:00Z"


def _ledger(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.ensure_book_registration_type(signer="cust", committed_at=NOW)
    return inv


# ---- a book with no project -------------------------------------------------------------------------------------

def test_a_projectless_book_carries_no_project_and_is_grouped_under_its_namespace(tmp_path):
    inv = _ledger(tmp_path)
    reg = build_book_registration("bk-e", 40, None, purpose="data", namespace_channel=7, role="volume",
                                  origin_request="req-1", origin_requester="5Alice")
    assert not {"project_id", "project_uuid", "app_id", "app_uuid"} & set(reg)
    _kuri, path = inv.file_book_registration(reg, signer="cust", committed_at=NOW)
    g = namespace_books_group(7)
    assert path == f"/book_registrations/{g[:2]}/{g[2:4]}/{g}/bk-e.yobj"
    assert g != project_uuid("ns7")                       # its own seed: never a project's group
    back = [r for r in inv.list_book_registrations() if r["book_uuid"] == "bk-e"]
    assert [(r["namespace_channel"], r["role"], r.get("project_id")) for r in back] == [(7, "volume", None)]
    assert find_registration_by_origin_request(inv, None, "req-1")["book_uuid"] == "bk-e"
    assert find_registration_by_origin_request(inv, None, "req-2") is None


def test_no_project_and_no_namespace_is_still_refused():
    with pytest.raises(ValueError, match="project_id or a namespace_channel"):
        build_book_registration("bk", 4, None, purpose="data")


def test_a_ledger_on_the_1_3_0_type_is_upgraded_before_a_projectless_book_is_filed(tmp_path):
    inv = _ledger(tmp_path)
    old = copy.deepcopy(BOOK_REGISTRATION_LOCAL_TYPE)
    old["$version"] = "1.3.0"
    old["schema"]["required"] = ["book_uuid", "channel_id", "project_id", "project_uuid", "status"]
    inv.define_type(old, signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)
    reg = build_book_registration("bk-e", 40, None, namespace_channel=7, role="volume")
    with pytest.raises(Exception, match="project_id"):            # the old copy really would refuse it…
        inv.file_book_registration(reg, signer="cust", committed_at=NOW)
    assert inv.ensure_book_registration_type(signer="cust", committed_at=NOW) is not None
    inv.file_book_registration(reg, signer="cust", committed_at=NOW)   # …and the upgraded one takes it


# ---- a namespace registration, as a request makes it --------------------------------------------------------

def test_a_namespace_registration_keeps_its_display_and_requester_on_an_upgraded_ledger(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    old = copy.deepcopy(NAMESPACE_REGISTRATION_LOCAL_TYPE)
    old["$version"] = "1.0.0"
    for k in ("display", "origin_requester"):
        old["schema"]["properties"].pop(k)
    inv.define_type(old, signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)
    assert inv.ensure_namespace_registration_type(signer="cust", committed_at=NOW) is not None
    inv.file_namespace_registration(build_namespace_registration(
        50, "bk-ns", "/entities", display="Entities", origin_request="req-9", origin_requester="5Alice",
        sealed=True), signer="cust", committed_at=NOW)
    row = inv.list_namespace_registrations()[0]
    assert (row["display"], row["origin_requester"], row["label"], row["sealed"]) == \
        ("Entities", "5Alice", "Entities", True)


def test_a_blank_display_is_refused():
    with pytest.raises(ValueError, match="display"):
        build_namespace_registration(50, "bk-ns", "/e", display=" ")


# ---- the namespace book's records -------------------------------------------------------------------------------

def _manifest(**kw):
    args = dict(namespace="/team", namespace_channel=7, owner="5Alice", origin_request="req-1",
                books=[{"channel_id": 21, "book_uuid": "bk-code", "role": "repo", "purpose": "code"},
                       {"channel_id": 22, "book_uuid": "bk-data", "role": "volume", "purpose": "data",
                        "mount": "/team/films"}])
    args.update(kw)
    return build_manifest("team-films", "Films", **args)


def test_the_manifest_and_children_validate_strictly_in_a_real_book_and_rewrite_in_place(tmp_path):
    book = make_book(tmp_path / "ns", mnembook=ChainedMnembook())
    kids = [build_namespace_child(21, "bk-code", "repo", namespace_channel=7, project_id="team-films"),
            build_namespace_child(22, "bk-data", "volume", namespace_channel=7, project_id="team-films")]
    out = write_records(book, manifest=_manifest(), children=kids, signer="cust", committed_at=NOW)
    assert out["manifest"] == "/manifests/team-films.yobj" and out["anchor"] and out["type_registered"]
    assert [m["project_id"] for m in list_manifests(book)] == ["team-films"]
    assert sorted(k["channel_id"] for k in list_children(book)) == [21, 22]
    # a re-drive writing the same records changes nothing and does not anchor again
    again = write_records(book, manifest=_manifest(), children=kids, signer="cust", committed_at=NOW)
    assert again["anchor"] is None and len(list_manifests(book)) == 1 and len(list_children(book)) == 2


def test_a_manifest_book_must_be_well_formed():
    with pytest.raises(ValueError, match="role"):
        _manifest(books=[{"channel_id": 21, "book_uuid": "bk", "role": "drawer"}])
    with pytest.raises(ValueError, match="channel_id and a book_uuid"):
        _manifest(books=[{"channel_id": 21, "role": "repo"}])
    with pytest.raises(ValueError, match="namespace"):
        _manifest(namespace="team")


def test_the_manifest_type_requires_what_a_manifest_says():
    req = set(MANIFEST_LOCAL_TYPE["schema"]["required"])
    assert req == {"project_id", "project_uuid", "namespace", "namespace_channel", "books"}
