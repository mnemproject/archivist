"""L6a (docs/local-custodian-plan.md): the custodian's own acts on its books — projects, books, access for an
address (the chain seat, then the key sealed), and revoking an address everywhere."""
from types import SimpleNamespace

import pytest

from arann import toolbox as tb
from test_local_admissions import DEP, Intake


ADDR = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
READY = {"held": True, "member": "asha", "revoked": False, "receivable": True, "reason": None}


def books(tmp_path, results=None, delivered=True, refusal=None, monkeypatch=None, check=None):
    calls = []

    def dispatch(name, ctx, params):
        calls.append((name, params))
        return (results or {}).get(name, {"status": "done"})
    adm = tb.Admissions(intake=Intake([]), deployment="home", dep=DEP, custodian="5C",
                        state_dir=str(tmp_path / "toolbox"), verify=lambda *x: True)
    b = tb.Books(admissions=adm, keyring_path="/k/home-keyring.json", dispatch=dispatch,
                 deliverer=lambda ctx: SimpleNamespace(try_deliver=lambda book, addr: delivered),
                 checker=lambda ctx, book, addr: dict(check or READY))
    if monkeypatch is not None:
        import custodian_toolbox.tools.invites as iv
        monkeypatch.setattr(iv, "book_refusal", lambda *a: refusal)
    return b, calls


def test_a_book_is_made_in_a_project_named_by_the_act(tmp_path):
    b, calls = books(tmp_path)
    b.create_book(None, {"owning_project": "family", "purpose": "photos", "request_uuid": "r-1"})
    name, p = calls[0]
    assert name == "create_book" and p["requester"] == p["configurator"] == "5C" and p["request_uuid"] == "r-1"
    assert p["custody_book_uuid"] == "inv-book" and p["keyring_path"] == "/k/home-keyring.json"
    with pytest.raises(ValueError, match="names itself"):
        b.create_book(None, {"owning_project": "family"})
    assert "sealed_namespace_ok" not in p                   # no namespace, so nothing to approve there
    b.create_book(None, {"namespace": "/press", "purpose": "photos", "request_uuid": "r-2"})
    assert calls[1][1]["namespace"] == "/press" and calls[1][1]["sealed_namespace_ok"] is True   # the person's own act


def test_giving_write_access_seats_writer_and_reader_then_seals_the_key(tmp_path, monkeypatch):
    b, calls = books(tmp_path, monkeypatch=monkeypatch)
    out = b.give_access(SimpleNamespace(stack=None), {"book_uuid": "b1", "channel_id": 12, "address": ADDR,
                                                      "access": "write"})
    assert [(n, p["tier"]) for n, p in calls] == [("grant", "actant"), ("grant", "listener")]
    assert out["key_delivered"] and out["note"] is None


def test_a_seat_the_tool_refuses_never_gets_the_key(tmp_path, monkeypatch):
    sealed = []
    b, _ = books(tmp_path, monkeypatch=monkeypatch)
    b._run = lambda name, ctx, p: {"status": "routed", "reason": "that is somebody's own request book"}
    b._deliverer = lambda ctx: SimpleNamespace(try_deliver=lambda *a: sealed.append(a))
    with pytest.raises(ValueError, match="own request book; the key was not sealed"):
        b.give_access(SimpleNamespace(stack=None), {"book_uuid": "b1", "channel_id": 12, "address": ADDR, "access": "write"})
    assert sealed == []


def test_a_write_seat_that_landed_before_the_refusal_is_named(tmp_path, monkeypatch):
    b, _ = books(tmp_path, monkeypatch=monkeypatch)
    b._run = lambda name, ctx, p: {"status": "routed", "reason": "no node"} if p["tier"] == "listener" else {}
    with pytest.raises(ValueError, match="no node; they CAN already write to the book"):
        b.give_access(SimpleNamespace(stack=None), {"book_uuid": "b1", "channel_id": 12, "address": ADDR, "access": "write"})


def test_a_book_whose_key_must_never_leave_is_refused_before_anything_is_signed(tmp_path, monkeypatch):
    b, calls = books(tmp_path, refusal="that is the keyring escrow home", monkeypatch=monkeypatch)
    with pytest.raises(ValueError, match="escrow home"):
        b.give_access(SimpleNamespace(stack=None), {"book_uuid": "inv-book", "channel_id": 3, "address": ADDR,
                                                    "access": "read"})
    assert calls == []


def test_a_seat_without_a_delivered_key_says_why(tmp_path, monkeypatch):
    b, _ = books(tmp_path, delivered=False, monkeypatch=monkeypatch)
    out = b.give_access(SimpleNamespace(stack=None), {"book_uuid": "b1", "channel_id": 12, "address": ADDR,
                                                      "access": "read"})
    assert out["key_delivered"] is False and "again once they have joined" in out["note"]


def test_a_sealing_failure_after_the_seats_is_a_note_not_a_failed_run(tmp_path, monkeypatch):
    b, _ = books(tmp_path, monkeypatch=monkeypatch)

    def boom(book, addr):
        raise KeyError(book)
    b._deliverer = lambda ctx: SimpleNamespace(try_deliver=boom)
    out = b.give_access(SimpleNamespace(stack=None), {"book_uuid": "b1", "channel_id": 12, "address": ADDR,
                                                      "access": "read"})
    assert out["seated"] == ["listener"] and not out["key_delivered"] and "sealing the key failed" in out["note"]


@pytest.mark.parametrize("check,match", [
    ({**READY, "held": False}, "does not hold"),
    ({**READY, "revoked": True}, "marked revoked"),
    ({**READY, "receivable": False, "reason": "they have no principal book on this chain yet"}, "no principal book"),
])
def test_nothing_is_signed_for_a_key_not_held_a_revoked_address_or_no_principal(tmp_path, monkeypatch, check, match):
    b, calls = books(tmp_path, monkeypatch=monkeypatch, check=check)
    with pytest.raises(ValueError, match=match):
        b.give_access(SimpleNamespace(stack=None), {"book_uuid": "b1", "channel_id": 12, "address": ADDR,
                                                    "access": "read"})
    assert calls == []


def test_seat_only_seats_without_the_key_when_asked(tmp_path, monkeypatch):
    b, calls = books(tmp_path, monkeypatch=monkeypatch,
                     check={**READY, "receivable": False, "reason": "no principal"})
    out = b.give_access(SimpleNamespace(stack=None), {"book_uuid": "b1", "channel_id": 12, "address": ADDR,
                                                      "access": "read", "seat_only": True})
    assert [n for n, _ in calls] == ["grant"] and not out["key_delivered"] and "no principal" in out["note"]


def test_a_mistyped_address_is_refused_by_its_checksum(tmp_path, monkeypatch):
    b, calls = books(tmp_path, monkeypatch=monkeypatch)
    with pytest.raises(ValueError, match="checksum"):
        b.access_check(None, {"book_uuid": "b1", "address": ADDR[:-1] + ("x" if ADDR[-1] != "x" else "y")})


def test_a_project_made_for_the_custodian_is_done_not_waiting_on_a_seal(tmp_path):
    made = {"status": "in_progress", "project_id": "family", "seals": [{"book_uuid": "c"}, {"book_uuid": "d"}],
            "reason": "created project family with its code + data books; key delivery deferred — seal needed"}
    b, calls = books(tmp_path, results={"create_project": made})
    out = b.create_project(None, {"project_id": "family"})
    assert "seals" not in out and "made the project family" in out["note"]
    p = calls[0][1]
    assert p["keyring_path"] == "/k/home-keyring.json" and p["custody_book_uuid"] == "inv-book"
    b, _ = books(tmp_path, results={"create_project": {"status": "routed", "reason": "not yours"}})
    with pytest.raises(ValueError, match="not yours"):
        b.create_project(None, {"project_id": "family"})


def test_a_project_is_recorded_in_another_namespace_or_in_none(tmp_path):
    b, calls = books(tmp_path)
    assert "set_project_namespace" in b.tools()             # what a refused folder removal tells the custodian to run
    b.set_project_namespace(None, {"project_id": "family", "namespace_path": "/press"})
    b.set_project_namespace(None, {"project_id": "family", "namespace_path": None})
    assert [(n, p["project_id"], p["namespace_path"], p["inventory_book_uuid"]) for n, p in calls] == [
        ("set_project_namespace", "family", "/press", "inv-book"), ("set_project_namespace", "family", None, "inv-book")]
    assert all("details_from" not in p for _n, p in calls)
    b.set_project_namespace(None, {"project_id": "family", "namespace_path": "/press", "details_from": 7})
    assert calls[-1][1]["details_from"] == 7
    with pytest.raises(ValueError, match="where it goes"):
        b.set_project_namespace(None, {"project_id": "family"})
    with pytest.raises(ValueError, match="where it goes"):
        b.set_project_namespace(None, {"project_id": "family", "namespace_path": ""})
    b, _ = books(tmp_path, results={"set_project_namespace": {"status": "failed", "reason": "not in the ledger"}})
    with pytest.raises(ValueError, match="not in the ledger"):
        b.set_project_namespace(None, {"project_id": "family", "namespace_path": "/x"})


def test_a_failed_read_is_said_never_shown_as_empty(tmp_path):
    b, _ = books(tmp_path, results={"list_projects": {"status": "routed", "reason": "no ledger"},
                                    "list_book_access": {"status": "routed", "reason": "no chain"}})
    with pytest.raises(ValueError, match="no ledger"):
        b.projects(None, {})
    with pytest.raises(ValueError, match="no chain"):
        b.book_access(None, {"channel_id": 12})
    b, _ = books(tmp_path, results={"list_projects": {"projects": [{"project_id": "a", "status": "active"},
                                                                    {"project_id": "b", "status": "retired"}]}})
    assert [p["project_id"] for p in b.projects(None, {})["projects"]] == ["a"]


def test_revoke_runs_dry_first_and_then_for_real_with_the_directory(tmp_path):
    b, calls = books(tmp_path)
    b.revoke_preview(None, {"address": ADDR})
    b.revoke(None, {"address": ADDR, "reason": "left"})
    assert [c[1]["dry_run"] for c in calls] == [True, False] and calls[1][1]["reason"] == "left"


def test_B1d_the_consoles_grant_book_carries_this_archives_deployment(tmp_path):
    b, calls = books(tmp_path)
    b.tools()["grant_book"](None, {"request": {"uuid": "u"}, "deployment": {"directory_model": "none"}})
    name, p = calls[0]
    assert name == "grant_book" and p["deployment"] == b.adm.dep            # a caller cannot pass "none" past it


def test_B1d_a_directory_file_that_names_no_book_refuses_the_grant(tmp_path):
    b, calls = books(tmp_path)
    import os
    os.makedirs(tmp_path / "toolbox", exist_ok=True)
    (tmp_path / "toolbox" / "directory.json").write_text("{}")
    out = b.tools()["grant_book"](None, {"request": {"uuid": "u"}})
    assert out["status"] == "routed" and "names no directory book" in out["reason"] and calls == []
