"""O17 R3: a BOOK's or a NAMESPACE's lifecycle (`physical.archive_lifecycle`), the `archive` / `activate` request
kinds, and the registration types that carry it (book_registration 1.6.0, namespace_registration 1.2.0).

Archiving changes ONLY the registration's `lifecycle` and adds a `history` entry: never its `status` (the
registration's own state), never a seat, never anything deleted."""
import copy

import pytest

from _invkit import ChainedMnembook, make_book

from physical import archive_lifecycle as al
from physical.app_registry import (BOOK_REGISTRATION_LOCAL_TYPE, NAMESPACE_REGISTRATION_LOCAL_TYPE,
                                   build_book_registration, build_namespace_registration)
from physical.policy import NON_DELEGABLE_KINDS, is_non_delegable
from physical.requests import REQUEST_KINDS, REQUEST_LOCAL_TYPE, build_request

NOW = "2026-12-07T10:00:00Z"
ALICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"     # a real ss58 (compares by public key)
BOB = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
ALICE_HEX = "0xd43593c715fdd31c61141abd04a99fd6822c8558854ccde39a5684e7a56da27d"


def _book(**kw):
    return build_book_registration("bk-films", 21, None, purpose="data", namespace_channel=7, role="volume", **kw)


# ---- the pure transition ---------------------------------------------------------------------------------------

def test_absent_is_active():
    assert al.lifecycle_of(_book()) == "active" and not al.is_archived(_book())
    assert al.lifecycle_of({}) == "active" and al.lifecycle_of(None) == "active"


def test_archive_then_activate_changes_only_the_lifecycle_and_history():
    reg = {**_book(), "ytype_version": "1.5.0"}
    before = copy.deepcopy(reg)
    out = al.transition(reg, "archived", at=NOW, by=ALICE, reason="season over", request="req-1")
    assert reg == before                                              # never mutates its input
    assert out["lifecycle"] == "archived" and out["status"] == "active"   # the registration stays active
    assert out["history"] == [{"status": "archived", "at": NOW, "by": ALICE, "reason": "season over",
                               "request": "req-1"}]
    assert "ytype_version" not in out                                 # the ledger stamps it again on filing
    assert {k: v for k, v in out.items() if k not in ("lifecycle", "history")} == \
        {k: v for k, v in reg.items() if k != "ytype_version"}
    back = al.transition(out, "active", at=NOW, by=BOB, reason="back")
    assert back["lifecycle"] == "active" and [h["status"] for h in back["history"]] == ["archived", "active"]
    assert "request" not in back["history"][-1]


@pytest.mark.parametrize("to,kw,match", [
    ("active", {}, "already active"),                                 # a no-op
    ("deleted", {}, "not one of"),
    ("archived", {"reason": ""}, "reason"),
    ("archived", {"reason": "x" * 501}, "500"),
    ("archived", {"by": ""}, "`by`"),
])
def test_a_transition_refuses(to, kw, match):
    args = dict(at=NOW, by=ALICE, reason="r")
    args.update(kw)
    with pytest.raises(ValueError, match=match):
        al.transition(_book(), to, **args)


def test_the_builders_carry_a_lifecycle_through_a_refile():
    hist = [{"status": "archived", "at": NOW, "by": ALICE, "reason": "r"}]
    reg = build_book_registration("bk", 3, "p", lifecycle="archived", history=hist)
    assert reg["lifecycle"] == "archived" and reg["history"] == hist
    ns = build_namespace_registration(7, "bk-ns", "/team", lifecycle="archived", history=hist)
    assert ns["lifecycle"] == "archived" and ns["history"] == hist
    with pytest.raises(ValueError, match="lifecycle"):
        build_book_registration("bk", 3, "p", lifecycle="gone")
    assert "lifecycle" not in build_book_registration("bk", 3, "p")   # nothing given, nothing filed


# ---- who may file: the pure rule ---------------------------------------------------------------------------------

def test_the_authority_channels():
    assert al.authority_channels("book", _book()) == [7]
    assert al.authority_channels("book", build_book_registration("bk", 3, "p")) == []     # in no namespace
    assert al.authority_channels("namespace", build_namespace_registration(8, "b", "/t/x", parent_channel=7)) == [8, 7]
    assert al.authority_channels("namespace", build_namespace_registration(7, "b", "/t")) == [7]


def test_an_actant_person_of_any_channel_may():
    assert al.authority_refusal(ALICE, [8, 7], holder_kind="person", actants={8: [], 7: [ALICE]}) is None
    # one key spelled as hex is the same actant
    assert al.authority_refusal(ALICE, [7], holder_kind="person", actants={7: [ALICE_HEX]}) is None


@pytest.mark.parametrize("requester,kind,actants,match", [
    (BOB, "person", {7: [ALICE]}, "not an actant"),                   # a listener / a non-member
    (ALICE, "agent", {7: [ALICE]}, "agent"),                          # an agent, even seated
    (ALICE, "person", {7: RuntimeError("rpc down")}, "could not be read"),
    (ALICE, "person", {7: None}, "could not be read"),
    (ALICE, "person", {}, "could not be read"),
])
def test_the_authority_rule_refuses(requester, kind, actants, match):
    assert match in al.authority_refusal(requester, [7], holder_kind=kind, actants=actants)


def test_a_failed_read_on_one_channel_refuses_even_when_another_would_allow():
    why = al.authority_refusal(ALICE, [8, 7], holder_kind="person", actants={8: RuntimeError("x"), 7: [ALICE]})
    assert "ch8 could not be read" in why


def test_a_book_in_no_namespace_is_the_custodians_alone():
    assert "only the custodian" in al.authority_refusal(ALICE, [], holder_kind="person", actants={})


# ---- the request kinds -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["archive", "activate"])
@pytest.mark.parametrize("target,params", [
    ("bk-films", {"scope": "book", "book_uuid": "bk-films", "reason": "season over"}),
    ("/team/films", {"scope": "namespace", "path": "/team/films", "reason": "x" * 500}),
])
def test_the_kinds_are_requests_in_the_type_doc_and_non_delegable(kind, target, params):
    assert kind in REQUEST_KINDS and kind in NON_DELEGABLE_KINDS
    assert kind in REQUEST_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]
    r = build_request(kind, target, ALICE, created_at=NOW, params=params)
    assert r["params"] == params and is_non_delegable(r)


@pytest.mark.parametrize("kind", ["archive", "activate"])
@pytest.mark.parametrize("target,params,match", [
    ("bk", None, "params"),
    ("bk", {"book_uuid": "bk", "reason": "r"}, "scope"),
    ("bk", {"scope": "project", "book_uuid": "bk", "reason": "r"}, "scope"),
    ("bk", {"scope": "book", "book_uuid": "bk"}, "reason"),
    ("bk", {"scope": "book", "book_uuid": "bk", "reason": " "}, "reason"),
    ("bk", {"scope": "book", "book_uuid": "bk", "reason": "x" * 501}, "500"),
    ("bk", {"scope": "book", "reason": "r"}, "book_uuid"),
    ("bk", {"scope": "book", "book_uuid": " bk", "reason": "r"}, "book_uuid"),
    ("bk", {"scope": "book", "book_uuid": "bk", "path": "/t", "reason": "r"}, "unknown"),
    ("other", {"scope": "book", "book_uuid": "bk", "reason": "r"}, "target"),
    ("/t", {"scope": "namespace", "book_uuid": "bk", "reason": "r"}, "unknown"),
    ("/T", {"scope": "namespace", "path": "/T", "reason": "r"}, "must match"),
    ("/", {"scope": "namespace", "path": "/", "reason": "r"}, "root"),
    ("/t", {"scope": "namespace", "path": "/t", "reason": "r", "owner": ALICE}, "unknown"),
])
def test_the_params_are_closed(kind, target, params, match):
    with pytest.raises(ValueError, match=match):
        build_request(kind, target, ALICE, created_at=NOW, params=params)


# ---- the registration types: bumped MINOR, upgraded in place on an older ledger ----------------------------------

def test_the_types_are_bumped_minor_and_require_only_what_they_did():
    assert BOOK_REGISTRATION_LOCAL_TYPE["$version"] == "1.6.0"
    assert NAMESPACE_REGISTRATION_LOCAL_TYPE["$version"] == "1.2.0"
    assert BOOK_REGISTRATION_LOCAL_TYPE["schema"]["required"] == ["book_uuid", "channel_id", "status"]
    assert NAMESPACE_REGISTRATION_LOCAL_TYPE["schema"]["required"] == ["channel_id", "book_uuid", "path", "status"]
    for doc in (BOOK_REGISTRATION_LOCAL_TYPE, NAMESPACE_REGISTRATION_LOCAL_TYPE):
        assert doc["schema"]["properties"]["lifecycle"]["x:enum"] == ["active", "archived"]


def _older(doc, version):
    old = copy.deepcopy(doc)
    old["$version"] = version
    for k in ("lifecycle", "history"):
        old["schema"]["properties"].pop(k)
    return old


def test_a_ledger_holding_the_older_types_is_upgraded_in_place_and_takes_an_archived_record(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.define_type(_older(BOOK_REGISTRATION_LOCAL_TYPE, "1.5.0"), signer="cust", if_absent=False)
    inv.define_type(_older(NAMESPACE_REGISTRATION_LOCAL_TYPE, "1.1.0"), signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)
    reg = _book()
    ns = build_namespace_registration(7, "bk-ns", "/team")
    inv.file_book_registration(copy.deepcopy(reg), signer="cust", committed_at=NOW)
    inv.file_namespace_registration(copy.deepcopy(ns), signer="cust", committed_at=NOW)
    archived = al.transition(reg, "archived", at=NOW, by=ALICE, reason="r")
    with pytest.raises(Exception, match="Additional properties"):      # the old copy refuses `lifecycle`…
        inv.file_book_registration(copy.deepcopy(archived), signer="cust", committed_at=NOW)
    assert inv.ensure_book_registration_type(signer="cust", committed_at=NOW)      # …the ensure upgrades it
    assert inv.ensure_namespace_registration_type(signer="cust", committed_at=NOW)
    inv.file_book_registration(archived, signer="cust", committed_at=NOW)
    inv.file_namespace_registration(al.transition(ns, "archived", at=NOW, by=ALICE, reason="r"),
                                    signer="cust", committed_at=NOW)
    [back] = inv.list_book_registrations()
    assert back["lifecycle"] == "archived" and back["status"] == "active"
    [nsback] = inv.list_namespace_registrations()                     # still an ACTIVE registration
    assert nsback["lifecycle"] == "archived" and nsback["history"][0]["by"] == ALICE


# ---- R3b: the copy a namespace book's children entry carries ----------------------------------------------------

def test_child_state_is_the_lifecycle_and_the_latest_change_without_by_or_request():
    from physical.app_registry import build_namespace_child
    assert al.child_state(_book()) == {}                                   # never archived: nothing to say
    once = al.transition(_book(), "archived", at=NOW, by=ALICE, reason="done", request="req-1")
    assert al.child_state(once) == {"lifecycle": "archived",
                                    "lifecycle_change": {"status": "archived", "at": NOW, "reason": "done"}}
    twice = al.transition(once, "active", at="2026-12-08T00:00:00Z", by=BOB, reason="back")
    assert al.child_state(twice)["lifecycle_change"] == {"status": "active", "at": "2026-12-08T00:00:00Z",
                                                         "reason": "back"}
    kid = build_namespace_child(21, "bk-films", "volume", namespace_channel=7)
    assert al.child_agrees(kid, _book()) and not al.child_agrees(kid, once)
    synced = al.with_child_state(kid, once)
    assert al.child_agrees(synced, once) and not al.child_agrees(synced, twice)
    assert "by" not in str(synced["lifecycle_change"]) and ALICE not in str(synced)
    cleared = al.with_child_state(synced, _book())                         # a ledger with no state: explicit active
    assert cleared["lifecycle"] == "active" and "lifecycle_change" not in cleared and al.child_agrees(cleared, _book())
    assert "lifecycle" not in kid                                          # never mutated


def test_namespace_child_refuses_a_bad_state():
    from physical.app_registry import build_namespace_child
    with pytest.raises(ValueError, match="lifecycle"):
        build_namespace_child(21, "bk", "volume", namespace_channel=7, lifecycle="gone")
    with pytest.raises(ValueError, match="lifecycle_change"):
        build_namespace_child(21, "bk", "volume", namespace_channel=7, lifecycle="archived",
                              lifecycle_change={"status": "archived", "at": NOW, "by": ALICE})
    with pytest.raises(ValueError, match="lifecycle_change"):
        build_namespace_child(21, "bk", "volume", namespace_channel=7, lifecycle_change={"status": "x", "at": NOW})


def test_a_re_filed_child_keeps_the_filed_state_unless_it_names_one(tmp_path):
    from physical.app_registry import build_namespace_child
    from physical.namespace_book import carry_child_state, list_children, write_records
    book = make_book(tmp_path / "ns", channel_id=7, book_uuid="bk-ns", mnembook=ChainedMnembook())
    archived = build_namespace_child(21, "bk-films", "volume", namespace_channel=7, lifecycle="archived",
                                     lifecycle_change={"status": "archived", "at": NOW, "reason": "done"})
    write_records(book, children=[archived], signer="cust", committed_at=NOW)
    fresh = build_namespace_child(21, "bk-films", "volume", namespace_channel=7)
    assert carry_child_state(fresh, archived)["lifecycle"] == "archived"
    assert write_records(book, children=[fresh], signer="cust", committed_at=NOW)["anchor"] is None
    assert list_children(book)[0]["lifecycle"] == "archived"
    activated = {**fresh, "lifecycle": "active"}                           # one that names a state is filed as is
    write_records(book, children=[activated], signer="cust", committed_at=NOW)
    got = list_children(book)[0]
    assert got["lifecycle"] == "active" and "lifecycle_change" not in got


def test_a_namespaces_own_lifecycle_record_files_and_is_unchanged_on_a_re_write(tmp_path):
    from physical.app_registry import build_namespace_lifecycle
    from physical.namespace_book import read_own_state, write_own_state
    book = make_book(tmp_path / "ns", channel_id=7, book_uuid="bk-ns", mnembook=ChainedMnembook())
    assert read_own_state(book) is None
    rec = build_namespace_lifecycle(7, "/team", lifecycle="archived",
                                    lifecycle_change={"status": "archived", "at": NOW, "reason": "done"})
    assert "parent_channel" not in rec
    first = write_own_state(book, rec, signer="cust", committed_at=NOW)
    assert first["path"] == "/lifecycle.yobj" and first["unchanged"] is False and first["anchor"]
    again = write_own_state(book, rec, signer="cust", committed_at=NOW)
    assert again["unchanged"] is True and again["anchor"] is None
    assert read_own_state(book)["lifecycle"] == "archived"
    with pytest.raises(ValueError):
        build_namespace_lifecycle(7, "/team", lifecycle=None)
    with pytest.raises(ValueError):
        build_namespace_lifecycle(7, "not-a-path", lifecycle="active")


def test_the_carry_is_only_for_the_same_placement():
    from physical.app_registry import build_namespace_child
    from physical.namespace_book import carry_child_state
    filed = build_namespace_child(21, "bk", "volume", namespace_channel=7, project_id="p", origin_request="r1",
                                  lifecycle="archived",
                                  lifecycle_change={"status": "archived", "at": NOW, "reason": "private"})
    redrive = build_namespace_child(21, "bk", "volume", namespace_channel=7, project_id="p", origin_request="r1")
    assert carry_child_state(redrive, filed)["lifecycle"] == "archived"           # same act re-driven: kept
    for other in (dict(redrive, origin_request="r2"), dict(redrive, project_id="q"), dict(redrive, book_uuid="b2")):
        got = carry_child_state(other, filed)                                     # another placement: active
        assert got["lifecycle"] == "active" and "lifecycle_change" not in got
    never = build_namespace_child(21, "bk", "volume", namespace_channel=7)
    assert "lifecycle" not in carry_child_state(dict(never, origin_request="r2"), never)   # nothing to override
