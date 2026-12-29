"""O18 gaps 1 and 2: WHO IS ACTING for a record a department machine signs (`content.acting`), and the atomic
append of a session entry (a nonce is accepted once, even under concurrent connects)."""
import json
import threading
import time

import pytest

from content import acting
from content import department_machine as dept
from content import directory_machine as dm
from content import message as m
from content.directory_actant import _envelope
from content.keywrap import generate_recipient_keypair

from test_department_machine import (A_LAP, ALICE, AGENT, BOB, FINA, H_ALICE, H_BOB, NONCE, NONCE2, T0, VM1, VM2,
                                     book, person_machine, vm, agent_record)
from test_message import ALICE as MALICE, BOB as MBOB, TS, _book as tree_book


class Stub:
    """A guard: the department machines' addresses, and who is verified (None = nobody)."""

    def __init__(self, machines=(VM1,), who=H_ALICE):
        self.machines, self.who = set(machines), who

    def covers(self, address):
        return address in self.machines

    def acting_for(self, address):
        if address not in self.machines:
            return None
        if not self.who:
            raise ValueError("a department machine's record names the person acting through it")
        return self.who


@pytest.fixture(autouse=True)
def _no_guard():
    acting.clear_guard()
    yield
    acting.clear_guard()


def _typed(book):
    """A book-local type that CARRIES `acting` (no shipped yType does yet)."""
    book.define_type({
        "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0", "$role": "type-definition",
        "name": "note", "label": "Note", "description": "a note", "kind": "concrete", "final": False,
        "singleton": False, "inherits_from": ["/ytypes/base/"], "definition": {"predicateGroups": {}},
        "schema": {"type": "object", "properties": {"body": {"type": "string"}, "acting": {"type": "string"}},
                   "required": []}}, signer="c")


def _note(**kw):
    from uuid import uuid4
    y = _envelope("/ytypes/note/", "Note", f"note-{uuid4().hex[:8]}", "n", "a note", str(uuid4()))
    y.update({"body": "hi", **kw})
    return y


# ---- Databook.file_record -----------------------------------------------------------------------------------------

def test_a_record_a_department_machine_signs_is_stamped_with_the_acting_person(book):
    _typed(book)
    acting.install_guard(Stub())
    y = _note()
    book.file_record(y, "/n/a.yobj", signer=VM1)
    assert book.read_record("/n/a.yobj")["acting"] == H_ALICE


def test_a_person_a_person_machine_and_the_custodian_stamp_nothing(book):
    _typed(book)
    acting.install_guard(Stub())
    for i, s in enumerate((ALICE, A_LAP, "custodian")):
        book.file_record(_note(), f"/n/p{i}.yobj", signer=s)
        assert "acting" not in book.read_record(f"/n/p{i}.yobj")


def test_a_department_machine_with_no_verified_person_is_refused_not_filed_unattributed(book):
    _typed(book)
    acting.install_guard(Stub(who=None))
    with pytest.raises(ValueError, match="acting"):
        book.file_record(_note(), "/n/a.yobj", signer=VM1)
    assert not book.has_path("/n/a.yobj")


def test_many_records_at_once_are_each_stamped_or_all_refused(book):
    _typed(book)
    acting.install_guard(Stub(who=None))
    with pytest.raises(ValueError):
        book.file_records([(_note(), "/n/a.yobj"), (_note(), "/n/b.yobj")], signer=VM1)
    assert not book.has_path("/n/a.yobj") and not book.has_path("/n/b.yobj")
    acting.install_guard(Stub())
    book.file_records([(_note(), "/n/a.yobj"), (_note(), "/n/b.yobj")], signer=VM1)
    assert [book.read_record(f"/n/{x}.yobj")["acting"] for x in "ab"] == [H_ALICE, H_ALICE]


def test_a_record_that_already_names_someone_else_is_refused(book):
    _typed(book)
    acting.install_guard(Stub())
    with pytest.raises(ValueError, match="already names"):
        book.file_record(_note(acting=H_BOB), "/n/a.yobj", signer=VM1)


def test_a_shipped_type_takes_the_stamp_now_that_base_carries_acting(book):
    """base 4.2.0 (YIP-0042) gives every type that inherits base an optional `acting`: a department machine's
    write of a shipped type is stamped with the verified person's handle, not refused."""
    book.define_type(dm.LOCAL_TYPES[0], signer="c", if_absent=True)
    acting.install_guard(Stub())
    rec = person_machine(ALICE, "laptop", A_LAP)
    book.file_record(rec, dm.machine_path(ALICE, "laptop"), signer=VM1)
    assert book.read_record(dm.machine_path(ALICE, "laptop"))["acting"] == H_ALICE
    book.file_record(person_machine(ALICE, "desk", A_LAP), dm.machine_path(ALICE, "desk"), signer=ALICE)
    assert "acting" not in book.read_record(dm.machine_path(ALICE, "desk"))   # the person's own write is unchanged


def test_no_guard_installed_changes_nothing(book):
    _typed(book)
    book.file_record(_note(), "/n/a.yobj", signer=VM1)
    assert "acting" not in book.read_record("/n/a.yobj")


# ---- the leaf-level backstop: a writer nobody wired is closed, not open --------------------------------------------

def test_any_other_leaf_a_department_machine_signs_is_refused(book):
    acting.install_guard(Stub())
    with pytest.raises(ValueError, match="not attributed"):
        book.file_leaf("/blob/x", b"bytes", signer=VM1)
    book.file_leaf("/blob/x", b"bytes", signer=ALICE)                    # everyone else: unchanged


# ---- messages -------------------------------------------------------------------------------------------------------

def _message(sender=MALICE):
    key_pair = generate_recipient_keypair()
    tid = m.new_thread_id(sender, [MBOB], "hi", nonce="n")
    uid = m.message_uuid(sender, [MBOB], TS, "hi", nonce="n")
    env = m.seal_message(b"hello", {MBOB: key_pair[1]}, context=m.message_context(uid))
    return m.build_message(sender, [MBOB], created_at=TS, sealed_body=env["sealed_body"],
                           wrapped_keys=env["wrapped_keys"], thread_id=tid, seq=1, subject="hi", nonce="n")


def test_a_message_and_a_receipt_signed_by_a_department_machine_are_stamped_and_a_persons_unchanged(tmp_path):
    from content.crypto import generate_key
    b, key = tree_book(tmp_path), generate_key()
    m.define_message_types(b, key=key, signer="operator")
    acting.install_guard(Stub(machines=("vm",)))
    msg = _message()
    out = m.file_message(b, msg, key=key, signer="vm")
    assert json.loads(b.retrieve(m.message_shard_path(msg["thread_id"], 1, msg["uuid"]), key=key))["acting"] == H_ALICE
    rcpt = m.build_receipt(MBOB, "t", participants=[MALICE, MBOB], head_seq=1, last_seq_seen=0, updated_at=TS)
    m.file_receipt(b, rcpt, key=key, signer="vm")
    assert rcpt["acting"] == H_ALICE and out["seq"] == 1
    b2 = tree_book(tmp_path / "other")
    m.define_message_types(b2, key=key, signer="operator")
    plain = _message()                       # the stamped one above was changed in place: a fresh message
    assert m.file_message(b2, plain, key=key, signer="operator")["seq"] == 1
    assert "acting" not in b2.retrieve(m.message_shard_path(plain["thread_id"], 1, plain["uuid"]), key=key).decode()


# ---- the guard itself -------------------------------------------------------------------------------------------------

def _guard(records, sessions, who=H_ALICE, ok=True, handle_of=lambda a: None):
    return dept.RecordGuard(lambda: (records, sessions), lambda: (who, ok), handle_of)


def _session(person=H_ALICE, machine="build-box", department=FINA):
    return {"person": person, "machine": machine, "department": department}


def test_the_record_guard_stamps_only_a_verified_connected_person():
    recs = [vm(), person_machine(ALICE, "laptop", A_LAP)]
    g = _guard(recs, [_session()])
    assert g.covers(VM1) and not g.covers(A_LAP) and not g.covers(ALICE)
    assert g.acting_for(VM1) == H_ALICE
    assert g.acting_for(A_LAP) is None and g.acting_for(ALICE) is None       # nothing stamped
    for bad in (_guard(recs, [], ), _guard(recs, [_session()], ok=False), _guard(recs, [_session(H_BOB)]),
                _guard(recs, [_session()], who=None)):
        with pytest.raises(ValueError):
            bad.acting_for(VM1)


def test_an_agent_on_a_department_machine_is_not_stamped_by_the_machine_rule():
    recs = [vm(), person_machine(ALICE, "laptop", A_LAP), agent_record()]
    g = _guard(recs, [_session()])
    assert g.covers(AGENT) is False and g.acting_for(AGENT) is None          # it keeps its own responsible person


def test_a_directory_that_cannot_be_read_refuses_the_write(book):
    def boom():
        raise ConnectionError("down")
    _typed(book)
    acting.install_guard(dept.RecordGuard(boom, lambda: (H_ALICE, True)))
    with pytest.raises(ValueError, match="refusing the write"):
        book.file_record(_note(), "/n/a.yobj", signer=VM1)


def test_a_retired_machine_signs_nothing(book):
    _typed(book)
    retired = {**vm(), "status": "retired"}
    acting.install_guard(_guard([retired], [_session()]))
    with pytest.raises(ValueError, match="active"):
        book.file_record(_note(), "/n/a.yobj", signer=VM1)


# ---- the seat guard (gap 3), pure ---------------------------------------------------------------------------------

def test_the_actant_seat_guard_refuses_a_namespace_seat_and_passes_a_book_seat():
    recs = [vm(), {**vm("old", VM2), "status": "retired"}]
    g = dept.actant_seat_guard(lambda ch: ch == 50, lambda a: recs)
    assert "never an actant of a namespace" in g(50, VM1)
    assert g(7, VM1) is None                                                   # a book seat
    assert "retired" in g(7, VM2) and "retired" in g(50, VM2)                  # a retired machine: nowhere
    assert g(50, ALICE) is None and g(50, A_LAP) is None                       # people are not this rule's
    broken = dept.actant_seat_guard(lambda ch: (_ for _ in ()).throw(ConnectionError("x")), lambda a: recs)
    assert "never an actant of a namespace" in broken(7, VM1)                  # unreadable counts as a namespace
    unread = dept.actant_seat_guard(lambda ch: ch == 50, lambda a: (_ for _ in ()).throw(ConnectionError("x")))
    assert "refusing the namespace seat" in unread(50, ALICE)                  # fail closed where it matters
    assert unread(7, ALICE) is None                                            # a book seat is not held up by it


# ---- the atomic session append (gap 2) ----------------------------------------------------------------------------

def _prepared(book):
    dm.file_machine(book, vm(), signer="c", committed_at=T0)
    return book


def _entry(nonce=NONCE, person=H_ALICE):
    return dm.build_machine_session(FINA, "build-box", person=person, address=A_LAP, at=T0, mode="operate",
                                    nonce=nonce)


def test_concurrent_connects_with_one_nonce_land_exactly_one_entry(book, monkeypatch):
    _prepared(book)
    real = book.file_record

    def slow(*a, **k):                      # widen the check-then-write window the old code had
        time.sleep(0.05)
        return real(*a, **k)
    monkeypatch.setattr(book, "file_record", slow)
    results, barrier = [], threading.Barrier(8)

    def go():
        barrier.wait()
        try:
            results.append(("ok", dm.file_machine_session(book, _entry(), signer="c", committed_at=T0)))
        except ValueError as exc:
            results.append(("refused", str(exc)))
    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(r[0] for r in results) == ["ok"] + ["refused"] * 7, results
    assert all("already used" in r[1] for r in results if r[0] == "refused")
    assert len(dm.list_machine_sessions(book, FINA, "build-box")) == 1


def test_concurrent_connects_with_different_nonces_all_land(book):
    _prepared(book)
    nonces = [f"{i:032x}" for i in range(1, 7)]
    out, ts = [], [threading.Thread(target=lambda n=n: out.append(dm.file_machine_session(
        book, _entry(n), signer="c", committed_at=T0))) for n in nonces]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(out) == 6 and len(dm.list_machine_sessions(book, FINA, "build-box")) == 6


def _second_view(book, tmp_path):
    """Another process's Databook over the SAME store and chain, loaded before either connect (as `_check` opens one)."""
    from content.archiver import Archiver
    from content.databook import Databook
    from content.store import ContentStore, LocalDirBackend
    other = Databook(Archiver(ContentStore(LocalDirBackend(str(tmp_path))), book.chain), channel_id=9,
                     book_uuid="DIR", key=book.key)
    other.refresh()
    return other


def test_a_stale_view_in_another_process_cannot_replay_a_nonce_the_chain_already_holds(book, tmp_path):
    """Two Databook objects over one book, both loaded before either connect: the old code let both pass and the
    second CLOBBERED the first. The append now re-reads the anchored root inside the lock and pins its CAS to it."""
    _prepared(book)
    other = _second_view(book, tmp_path)
    assert dm.file_machine_session(book, _entry(person=H_ALICE), signer="c", committed_at=T0)
    with pytest.raises(ValueError, match="already used"):
        dm.file_machine_session(other, _entry(person=H_BOB), signer="c", committed_at=T0)
    held = dm.list_machine_sessions(book, FINA, "build-box")
    assert [s["person"] for s in held] == [H_ALICE]                      # the first entry stands


def test_a_cas_halt_is_a_refusal_not_a_success(book, monkeypatch):
    _prepared(book)
    monkeypatch.setattr(book, "anchor", lambda **k: (_ for _ in ()).throw(AssertionError("stale CAS base")))
    with pytest.raises(ValueError, match="another writer landed first"):
        dm.file_machine_session(book, _entry(), signer="c", committed_at=T0)


# ---- backstop coverage and the signer-bound flag --------------------------------------------------------------------

def test_the_bulk_leaf_writers_are_closed_to_a_department_machine_too(tmp_path):
    from content.crypto import generate_key
    b, key = tree_book(tmp_path), generate_key()
    acting.install_guard(Stub(machines=("vm",)))
    with pytest.raises(ValueError, match="not attributed"):
        b.file_many([{"path": "/a", "data": b"x"}], key=key, signer="vm")
    with pytest.raises(ValueError, match="not attributed"):
        b.ingest("/doc", b"x", key=key, signer="vm", mime_type="text/plain")
    with pytest.raises(ValueError, match="not attributed"):
        b.ingest_many([{"path": "/d", "data": b"x", "mime_type": "text/plain"}], key=key, signer="vm")
    b.file_many([{"path": "/a", "data": b"x"}], key=key, signer="someone")               # anyone else: unchanged


def test_an_attributed_block_covers_its_own_signer_only_and_a_keyword_record_is_stamped(book):
    _typed(book)
    acting.install_guard(Stub())
    book.file_record(yobj=_note(), path="/n/k.yobj", signer=VM1)       # keyword call: still stamped
    assert book.read_record("/n/k.yobj")["acting"] == H_ALICE
    with acting.attributing({}, VM1):
        stub = acting.current_guard()
        stub.machines.add("other-vm")
        with pytest.raises(ValueError, match="not attributed"):
            acting.require_attributed("other-vm")
        r = acting.restamp({"x": 1}, VM1)
        assert r["acting"] == H_ALICE and "acting" not in acting.restamp({"x": 1}, "other-vm")
