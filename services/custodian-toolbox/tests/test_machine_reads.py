"""list_actant_machines (organization plan O16, F1): a person's machines, the primary, each machine's addresses."""
from __future__ import annotations

import pytest
from content import directory_machine as dm
from custodian_toolbox import ToolContext
from custodian_toolbox.registry import TOOLS, dispatch
from custodian_toolbox.tools import machine_reads, machines
from test_machines import Signer, ALICE, BOB, BOBS, LAPTOP, LOW, STUDIO, SUP, addr, agent, directory, machine


DEP = {"directory_databook": {"uuid": "bk-dir", "channel": 9}, "genesis": "0xg", "deployment_name": "d"}


def run(monkeypatch, book, **kw):
    monkeypatch.setattr(machines, "directory_book", lambda *_a, **_k: book)
    monkeypatch.setattr(machine_reads, "directory_book", lambda *_a, **_k: book)
    monkeypatch.setattr(machine_reads, "_handle_display",
                        lambda stack, dep, person: ({ALICE: ("k3m9q2xt", "Alice Example")}.get(person, (None, None))))
    return dispatch("list_actant_machines", ToolContext(stack=object(), signer=Signer()), {"deployment": DEP, **kw})


def put_availability(book, person, main):
    book.records[dm.availability_path(person)] = dm.build_availability(person, main=main, updated_at="2026-12-02T00:00:00Z")


def by_person(out):
    return {a["person"]: a for a in out["actants"]}


def test_it_is_registered_and_reads_only():
    assert "list_actant_machines" in TOOLS


def test_a_person_with_machines_agents_and_a_filed_primary(monkeypatch):
    book = directory(machine(joined_at="2026-12-01T00:00:00Z"),
                     machine(name="laptop", address=LAPTOP, joined_at="2026-12-03T00:00:00Z"),
                     agent("sup", SUP), agent("low", LOW, on="laptop", reports_to=SUP))
    put_availability(book, ALICE, "laptop")
    out = run(monkeypatch, book)
    assert out["status"] == "ok"
    a = by_person(out)[ALICE]
    assert (a["handle"], a["display"]) == ("k3m9q2xt", "Alice Example")
    assert (a["primary"], a["primary_source"]) == ("laptop", "availability")
    studio, laptop = a["machines"]
    assert (studio["machine"], studio["primary"], laptop["machine"], laptop["primary"]) == \
        ("studio", False, "laptop", True)
    assert studio["addresses"] == [
        {"address": STUDIO, "kind": "machine", "status": "active", "added_at": "2026-12-01T00:00:00Z"},
        {"address": SUP, "kind": "agent", "status": "active", "agent": "sup", "environment": "claude-code",
         "responsible": ALICE}]
    assert [x["address"] for x in laptop["addresses"]] == [LAPTOP, LOW]
    assert laptop["addresses"][1]["reports_to"] == SUP
    assert studio["holds_root"] is False and laptop["holds_root"] is False
    assert all(x["kind"] in ("machine", "agent") for m in a["machines"] for x in m["addresses"])
    assert "notes" not in a and "unreadable" not in a


def test_no_availability_means_the_first_machine_by_joined_at(monkeypatch):
    book = directory(machine(name="laptop", address=LAPTOP, joined_at="2026-12-05T00:00:00Z"),
                     machine(joined_at="2026-12-01T00:00:00Z"))
    a = by_person(run(monkeypatch, book))[ALICE]
    assert (a["primary"], a["primary_source"]) == ("studio", "first_machine")
    assert [m["machine"] for m in a["machines"] if m["primary"]] == ["studio"]


def test_an_availability_naming_no_machine_of_theirs_names_no_primary(monkeypatch):
    book = directory(machine())
    put_availability(book, ALICE, "gone")
    a = by_person(run(monkeypatch, book))[ALICE]
    assert (a["primary"], a["primary_source"]) == (None, None)
    assert not any(m["primary"] for m in a["machines"])
    assert "'gone'" in a["notes"][0]


def test_the_root_machine_of_the_b1_first_machine_wall_is_marked_holds_root(monkeypatch):
    """A 1.0.0 record whose `machine_address` is the root reads as holds_root with no address: the root is never a
    machine's (O16)."""
    old = {k: v for k, v in machine().items() if k != "addresses"}
    old["machine_address"] = ALICE
    book = directory(old)
    m = by_person(run(monkeypatch, book))[ALICE]["machines"][0]
    assert m["holds_root"] is True and m["addresses"] == []


def test_a_1_0_0_record_lists_its_single_address(monkeypatch):
    old = {k: v for k, v in machine().items() if k != "addresses"}
    old["machine_address"] = STUDIO
    m = by_person(run(monkeypatch, directory(old)))[ALICE]["machines"][0]
    assert m["holds_root"] is False
    assert m["addresses"] == [{"address": STUDIO, "kind": "machine", "status": "active",
                               "added_at": "2026-12-01T00:00:00Z"}]


def test_a_multi_address_machine_lists_every_address_then_its_agents(monkeypatch):
    two = machine(addresses=[STUDIO, {"address": BOBS, "status": "retired", "added_at": "2026-12-04T00:00:00Z"}],
                  holds_root=True)
    a = by_person(run(monkeypatch, directory(two, agent("sup", SUP))))[ALICE]
    m = a["machines"][0]
    assert m["holds_root"] is True and m["primary"] is True and a["primary_source"] == "first_machine"
    assert [(x["address"], x["kind"], x["status"]) for x in m["addresses"]] == [
        (STUDIO, "machine", "active"), (BOBS, "machine", "retired"), (SUP, "agent", "active")]


def test_people_are_kept_apart_and_persons_narrows(monkeypatch):
    book = directory(machine(), machine(person=BOB, name="box", address=BOBS))
    assert set(by_person(run(monkeypatch, book))) == {ALICE, BOB}
    out = run(monkeypatch, book, persons=[BOB])
    assert [a["person"] for a in out["actants"]] == [BOB]
    assert [m["machine"] for m in out["actants"][0]["machines"]] == ["box"]
    assert "handle" not in out["actants"][0]


def test_a_named_person_with_no_records_is_listed_with_no_machines(monkeypatch):
    nobody = addr(99)
    a = run(monkeypatch, directory(machine()), persons=[nobody])["actants"][0]
    assert a == {"person": nobody, "primary": None, "primary_source": None, "machines": []}


def test_a_retired_machine_is_listed_with_its_status_and_is_never_the_default_primary_by_accident(monkeypatch):
    book = directory(machine(status="retired", retired_at="2026-12-04T00:00:00Z"),
                     machine(name="laptop", address=LAPTOP, joined_at="2026-12-03T00:00:00Z"))
    a = by_person(run(monkeypatch, book))[ALICE]
    assert {m["machine"]: m["status"] for m in a["machines"]} == {"studio": "retired", "laptop": "active"}
    assert (a["primary"], a["primary_source"]) == ("laptop", "first_machine")


def test_an_agent_on_a_machine_with_no_record_is_noted(monkeypatch):
    book = directory(machine(), agent("lost", SUP, on="ghost"))
    a = by_person(run(monkeypatch, book))[ALICE]
    assert any("no record of" in n for n in a["notes"])
    assert [x["address"] for m in a["machines"] for x in m["addresses"]] == [STUDIO]


def test_an_unreadable_directory_is_routed_never_an_empty_list(monkeypatch):
    def gone(*_a, **_k):
        raise machines.DirectoryUnavailable("the deployment names no directory book (deployment.directory_databook)")
    monkeypatch.setattr(machine_reads, "directory_book", gone)
    out = dispatch("list_actant_machines", ToolContext(stack=object(), signer=Signer()), {"deployment": {}})
    assert out["status"] == "routed" and "no directory book" in out["reason"] and "actants" not in out


def test_an_unreadable_availability_shows_no_primary_and_says_why(monkeypatch):
    book = directory(machine(), machine(name="laptop", address=LAPTOP))
    real = book.read_record

    def flaky(path):
        if path == dm.availability_path(ALICE):
            raise OSError("blob missing")
        return real(path)
    put_availability(book, ALICE, "laptop")
    monkeypatch.setattr(book, "read_record", flaky)
    a = by_person(run(monkeypatch, book))[ALICE]
    assert (a["primary"], a["primary_source"]) == (None, None) and "blob missing" in a["unreadable"]
    assert not any(m["primary"] for m in a["machines"]) and len(a["machines"]) == 2


@pytest.mark.parametrize("bad", ["5abc", [1], {"x": 1}])
def test_persons_must_be_a_list_of_strings(monkeypatch, bad):
    out = run(monkeypatch, directory(machine()), persons=bad)
    assert out["status"] == "routed"


def test_nothing_is_written(monkeypatch):
    book = directory(machine(), agent("sup", SUP))
    run(monkeypatch, book)
    assert book.log == [] and book.pending == []


def test_an_availability_naming_a_retired_machine_names_no_primary(monkeypatch):
    book = directory(machine(), machine(name="laptop", address=LAPTOP, status="retired",
                                        retired_at="2026-12-04T00:00:00Z"))
    put_availability(book, ALICE, "laptop")
    a = by_person(run(monkeypatch, book))[ALICE]
    assert (a["primary"], a["primary_source"]) == (None, None)
    assert "'retired'" in a["notes"][0] and not any(m["primary"] for m in a["machines"])


def test_a_wrong_record_at_the_availability_path_is_unreadable_not_a_guess(monkeypatch):
    book = directory(machine(), machine(name="laptop", address=LAPTOP))
    book.records[dm.availability_path(ALICE)] = {"ytype": "/ytypes/something_else/", "main": "laptop"}
    a = by_person(run(monkeypatch, book))[ALICE]
    assert (a["primary"], a["primary_source"]) == (None, None) and "not an availability record" in a["unreadable"]


def test_a_person_asked_for_under_another_prefix_is_the_records_person_once(monkeypatch):
    from content.directory_machine import _ss58_parts  # noqa: PLC0415
    import hashlib  # noqa: PLC0415
    prefix, pub = _ss58_parts(ALICE)
    body = bytes([0]) + pub          # the same key under ss58 prefix 0
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    v, other = int.from_bytes(raw, "big"), ""
    while v:
        v, r = divmod(v, 58)
        other = alphabet[r] + other
    other = "1" * (len(raw) - len(raw.lstrip(b"\0"))) + other     # base58 keeps each leading zero byte as "1"
    assert other != ALICE
    book = directory(machine(), machine(name="laptop", address=LAPTOP))
    put_availability(book, ALICE, "laptop")
    out = run(monkeypatch, book, persons=[other, ALICE])
    assert [a["person"] for a in out["actants"]] == [ALICE]
    assert out["actants"][0]["primary_source"] == "availability"


@pytest.mark.parametrize("bobs_own", [None, "phone"])
def test_the_record_of_one_root_is_not_read_for_another_with_the_same_handle(monkeypatch, bobs_own):
    """A merge leaves one handle with two roots, and `/people/<handle>/availability` is filed by one of them. An
    address of theirs that is no root (LAPTOP) is asked for as well."""
    book = directory(machine(), machine(person=BOB, name="phone", address=BOBS))
    book.records[dm.people_availability_path("k3m9q2xt")] = dm.build_availability(
        ALICE, main="studio", updated_at="2026-12-02T00:00:00Z")
    if bobs_own:
        put_availability(book, BOB, bobs_own)
    monkeypatch.setattr(machines, "directory_book", lambda *_a, **_k: book)
    monkeypatch.setattr(machine_reads, "directory_book", lambda *_a, **_k: book)
    monkeypatch.setattr(machine_reads, "_handle_display", lambda *_a: ("k3m9q2xt", "Alice Example"))
    got = by_person(dispatch("list_actant_machines", ToolContext(stack=object(), signer=Signer()),
                             {"deployment": DEP, "persons": [ALICE, BOB, LAPTOP]}))
    assert (got[ALICE]["primary"], got[ALICE]["primary_source"]) == ("studio", "availability")
    assert (got[BOB]["primary"], got[BOB]["primary_source"]) == \
        ("phone", "availability" if bobs_own else "first_machine")
    assert got[LAPTOP]["machines"] == []
    assert not any("notes" in a or "unreadable" in a for a in got.values()), got
