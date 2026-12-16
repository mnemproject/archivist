"""C1 (organization build plan O10): a project's lifecycle — the pure helpers (status + history entry, no seat), the
request kinds, the policy wall, and the manifest type's in-place upgrade on a REAL book (strict validation against
the book's own type copy)."""
import copy

import pytest

from _invkit import ChainedMnembook, make_book

from physical import project_lifecycle as pl
from physical.app_registry import MANIFEST_LOCAL_TYPE, build_manifest
from physical.namespace_book import list_manifests, write_records
from physical.policy import NON_DELEGABLE_KINDS, is_non_delegable
from physical.requests import REQUEST_KINDS, REQUEST_LOCAL_TYPE, build_request

NOW = "2026-12-06T00:00:00Z"
OWNER, BOB, CUST = "5Owner", "5Bob", "5Cust"


def _manifest(**kw):
    args = dict(namespace="/team", namespace_channel=7, owner=OWNER, origin_request="req-1",
                books=[{"channel_id": 21, "book_uuid": "bk-code", "role": "repo", "purpose": "code"},
                       {"channel_id": 22, "book_uuid": "bk-data", "role": "volume", "purpose": "data",
                        "mount": "/team/films"}])
    args.update(kw)
    return build_manifest("team-films", "Films", **args)


# ---- status and transitions ---------------------------------------------------------------------------------

def test_an_absent_status_is_active():
    m = _manifest()
    assert "status" not in m and pl.manifest_status(m) == "active"
    assert pl.manifest_status({**m, "status": "archived"}) == "archived"


def test_a_transition_appends_history_and_never_mutates_its_input():
    m = _manifest()
    frozen = copy.deepcopy(m)
    a = pl.transition(m, "archived", at=NOW, by=OWNER, reason="season over", request="req-9")
    assert m == frozen
    assert a["status"] == "archived"
    # the entry is when / by whom / why / which request, and nothing about seats
    assert a["history"] == [{"status": "archived", "at": NOW, "by": OWNER, "reason": "season over",
                             "request": "req-9"}]
    assert a["books"] == m["books"] and a["owner"] == m["owner"]       # nothing else about the manifest moves
    b = pl.transition(a, "active", at="2026-12-07T00:00:00Z", by=CUST, reason="back on")
    assert a["status"] == "archived" and len(a["history"]) == 1
    assert b["status"] == "active" and [h["status"] for h in b["history"]] == ["archived", "active"]
    assert "request" not in b["history"][-1]


def test_a_transition_has_no_seat_arguments_and_the_seat_plan_is_gone():
    """DECISION (the operator, 2026-12-07): an archived project's ACL stays as it is, so the pure plan holds no seat
    logic to call."""
    with pytest.raises(TypeError):
        pl.transition(_manifest(), "archived", at=NOW, by=OWNER, reason="r", writers=[(21, BOB, "actant")])
    for gone in ("writer_seats_to_remove", "listener_seats_to_add", "writer_seats_to_restore", "restore_plan",
                 "recorded_writers", "last_archive", "book_channels"):
        assert not hasattr(pl, gone), gone


@pytest.mark.parametrize("to,kw,match", [
    ("active", {}, "already active"),                       # absent status IS active: a no-op
    ("deleted", {}, "not one of"),
    ("archived", {"reason": ""}, "reason"),
    ("archived", {"reason": "   "}, "reason"),
    ("archived", {"reason": None}, "reason"),
    ("archived", {"reason": "x" * 501}, "at most 500"),
    ("archived", {"at": ""}, "at"),
    ("archived", {"by": ""}, "by"),
])
def test_a_transition_refuses(to, kw, match):
    args = dict(at=NOW, by=OWNER, reason="why")
    args.update(kw)
    with pytest.raises(ValueError, match=match):
        pl.transition(_manifest(), to, **args)


def test_archiving_an_archived_project_is_a_no_op_refused():
    a = pl.transition(_manifest(), "archived", at=NOW, by=OWNER, reason="r")
    with pytest.raises(ValueError, match="already archived"):
        pl.transition(a, "archived", at=NOW, by=OWNER, reason="again")


# ---- the request kinds and the policy wall -----------------------------------------------------------------

KINDS = ("archive_project", "activate_project")


@pytest.mark.parametrize("kind", KINDS)
def test_the_kinds_are_requests_in_the_type_doc_and_non_delegable(kind):
    assert kind in REQUEST_KINDS
    assert kind in REQUEST_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]
    assert kind in NON_DELEGABLE_KINDS
    r = build_request(kind, "team-films", OWNER, created_at=NOW, params={"project_id": "team-films",
                                                                         "reason": "season over"})
    assert is_non_delegable(r)
    # 1.12.0 brought these kinds; later kinds bump past it (test_requests pins the current version exactly)
    assert tuple(int(x) for x in REQUEST_LOCAL_TYPE["$version"].split(".")) >= (1, 12, 0)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("target,params,match", [
    ("team-films", None, "params"),
    ("team-films", {"project_id": "team-films"}, "reason"),
    ("team-films", {"project_id": "team-films", "reason": ""}, "reason"),
    ("team-films", {"project_id": "team-films", "reason": "  "}, "reason"),
    ("team-films", {"project_id": "team-films", "reason": 5}, "reason"),
    ("team-films", {"project_id": "team-films", "reason": "x" * 501}, "500"),
    ("team-films", {"reason": "r"}, "project_id"),
    ("team-films", {"project_id": "", "reason": "r"}, "project_id"),
    ("team-films", {"project_id": " team-films", "reason": "r"}, "project_id"),
    ("other", {"project_id": "team-films", "reason": "r"}, "target"),
    ("team-films", {"project_id": "team-films", "reason": "r", "owner": OWNER}, "unknown"),
])
def test_the_params_are_strict(kind, target, params, match):
    with pytest.raises(ValueError, match=match):
        build_request(kind, target, OWNER, created_at=NOW, params=params)


def test_a_500_character_reason_is_accepted():
    r = build_request("archive_project", "team-films", OWNER, created_at=NOW,
                      params={"project_id": "team-films", "reason": "x" * 500})
    assert r["params"]["reason"] == "x" * 500


# ---- the manifest type: 1.1.0, upgraded in place on a book holding 1.0.0 -----------------------------------

def test_the_manifest_type_is_1_1_0_and_still_requires_only_what_1_0_0_did():
    assert MANIFEST_LOCAL_TYPE["$version"] == "1.1.0"
    assert set(MANIFEST_LOCAL_TYPE["schema"]["required"]) == \
        {"project_id", "project_uuid", "namespace", "namespace_channel", "books"}
    props = MANIFEST_LOCAL_TYPE["schema"]["properties"]
    assert props["status"]["x:enum"] == ["active", "archived"]


def _old_type():
    old = copy.deepcopy(MANIFEST_LOCAL_TYPE)
    old["$version"] = "1.0.0"
    for k in ("status", "history"):
        old["schema"]["properties"].pop(k)
    return old


def test_a_book_holding_the_1_0_0_manifest_type_is_upgraded_in_place_and_takes_an_archived_manifest(tmp_path):
    book = make_book(tmp_path / "ns", mnembook=ChainedMnembook())
    book.define_type(_old_type(), signer="cust", if_absent=False)
    book.anchor(signer="cust", committed_at=NOW)
    # a 1.0.0 manifest filed under the old copy
    m = _manifest()
    book.file_record(copy.deepcopy(m), "/manifests/team-films.yobj", ytype=m["ytype"], signer="cust",
                     anchor=True, committed_at=NOW)
    archived = pl.transition(m, "archived", at=NOW, by=OWNER, reason="season over", request="req-9")
    with pytest.raises(Exception, match="Additional properties"):   # the old copy refuses `status`/`history`…
        book.file_record(copy.deepcopy(archived), "/manifests/team-films.yobj", ytype=m["ytype"],
                         signer="cust", committed_at=NOW)
    out = write_records(book, manifest=archived, signer="cust", committed_at=NOW)   # …write_records upgrades
    assert out["type_registered"] is True and out["anchor"]
    back = list_manifests(book)
    assert len(back) == 1 and back[0]["status"] == "archived"
    assert back[0]["history"][0]["reason"] == "season over"
    # and a manifest with NO status still files under the upgraded copy (absent = active)
    again = write_records(book, manifest=_manifest(), signer="cust", committed_at=NOW)
    assert again["type_registered"] is False and "status" not in list_manifests(book)[0]


# ---- history entries an earlier C1 build wrote still validate ----------------------------------------------------

def test_a_legacy_history_entry_with_recorded_writers_still_validates_in_a_real_book(tmp_path):
    """C1's first build recorded the writers it removed. Nothing writes those fields now, but the schema keeps
    allowing them, so a manifest carrying such an entry still files and reads."""
    legacy = _manifest()
    legacy["status"] = "archived"
    legacy["history"] = [{"status": "archived", "at": NOW, "by": OWNER, "reason": "r",
                          "writers": [{"channel_id": 21, "addresses": [BOB]}],
                          "listeners_added": [{"channel_id": 22, "addresses": [BOB]}],
                          "skipped_channels": [23]}]
    book = make_book(tmp_path / "ns", mnembook=ChainedMnembook())
    write_records(book, manifest=legacy, signer="cust", committed_at=NOW)
    assert list_manifests(book)[0]["history"][0]["writers"] == [{"channel_id": 21, "addresses": [BOB]}]
    back = pl.transition(list_manifests(book)[0], "active", at=NOW, by=OWNER, reason="back")
    write_records(book, manifest=back, signer="cust", committed_at=NOW)
    assert [h["status"] for h in list_manifests(book)[0]["history"]] == ["archived", "active"]
