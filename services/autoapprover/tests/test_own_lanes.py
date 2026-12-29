"""The live loop's list of request books (docs/design/request-books-post-quantum.md, RB2d): read again each cycle, with the
key of a book made since the start. One book's trouble is that book's; a rotated operator's asks go to a person."""
import pytest
from content.keyring import KeyRing

from autoapprover.request_lanes import OwnLanes
from test_processor import CUSTODIAN
from test_request_lanes import ALICE, U1, U2, Book, _ask, _loop, _verify


class World:
    """A loop whose `more_lanes` is the real `OwnLanes`, over fake books and a real keyring file."""

    def __init__(self, tmp_path, *books, shared=None, **loop):
        self.path, self.books, self.opened, self.listed = str(tmp_path / "loop-keyring.json"), {}, [], []
        self.fails = None
        self.may_write = lambda _channel: True
        KeyRing({"SHARED": b"s" * 32}).save(self.path)
        self.stack = type("S", (), {"keyring": KeyRing.load(self.path)})()
        self.shared = shared or Book("SHARED", 4)
        self.proc, self.state, self.ex = _loop(self.shared, tmp_path=tmp_path, **loop)
        for b in books:
            self.make(b)

        def row_of(book, path):
            kuri = self.books[book].leaf_map()[path]
            return {"kuri": kuri, "created_commit": f"commit-{book}-{kuri.removeprefix('leaf-')}"}
        self.lanes = self.proc._more_lanes = OwnLanes(
            books=self.list, open_book=self.open, stack=self.stack, shared=self.ex, row_of=row_of, verify=_verify,
            custodian=CUSTODIAN, cursor_db_path=str(tmp_path / "c.sqlite"), keyring_path=self.path,
            may_write=lambda ch: self.may_write(ch))

    def make(self, book, *, key=True, state="active"):
        """Another hand makes a book: it is listed, and its key saved to the file, not to this process."""
        self.books[book.book_uuid] = book
        self.listed.append({"uuid": book.book_uuid, "channel": book.channel_id, "operator_address": ALICE, "state": state})
        if key:
            self.save_key(book.book_uuid)

    def save_key(self, uuid):
        KeyRing({uuid: b"k" * 32}).save(self.path, merge=True)

    def list(self):
        if self.fails:
            raise self.fails
        return [dict(b) for b in self.listed]

    def open(self, uuid, channel):
        self.stack.keyring.key_for(uuid)                          # as the live opener does: no key, no book
        self.opened.append((uuid, channel))
        return self.books[uuid]


def test_a_book_made_while_the_loop_runs_is_read_with_the_key_saved_since(tmp_path):
    w = World(tmp_path)
    assert w.proc.run_cycle().auto_done == 0 and w.opened == []
    w.make(Book("OWN-A", 5, [_ask(U1)]))
    report = w.proc.run_cycle()
    assert report.auto_done == 1 and report.errors == [] and w.ex._submitter.transfers == [(ALICE, 10)]
    w.proc.run_cycle()
    assert w.opened == [("OWN-A", 5)] and w.proc.book_cursors().keys() == {"OWN-A"}       # one lane, kept


def test_a_book_without_its_key_is_named_and_the_others_run(tmp_path):
    w = World(tmp_path)
    w.make(Book("OWN-A", 5, [_ask(U1)]), key=False)
    w.make(Book("OWN-B", 6, [_ask(U2)]))
    report = w.proc.run_cycle()
    assert report.auto_done == 1 and w.books["OWN-B"]._by_uuid[U2]["status"] == "done"
    (error,) = [e["error"] for e in report.errors]
    assert "OWN-A" in error and "its asks wait" in error and "KeyError" in error             # the real reason: no key
    assert "OWN-A" in w.proc._request_books                    # still a request book: no top_up rule is read from it
    w.save_key("OWN-A")
    assert w.proc.run_cycle().auto_done == 1 and w.books["OWN-A"]._by_uuid[U1]["status"] == "done"


def test_a_book_it_may_not_write_to_is_left_to_a_person(tmp_path):
    """It would pay and never be able to say so: nothing is read or carried out, and it takes the book up once it may."""
    w = World(tmp_path, Book("OWN-A", 5, [_ask(U1)]), Book("OWN-B", 6, [_ask(U2)]))
    w.may_write = lambda ch: ch == 6
    for _cycle in range(2):
        report = w.proc.run_cycle()
        assert report.errors == [] and w.opened == [("OWN-B", 6)]
        assert report.as_dict()["left_to_a_person"] == ["OWN-A"]                        # said, every cycle
    assert w.books["OWN-A"]._by_uuid[U1]["status"] == "pending" and w.books["OWN-B"]._by_uuid[U2]["status"] == "done"
    assert w.ex._submitter.transfers == [(ALICE, 10)] and w.state.routed == []
    assert "OWN-A" in w.proc._request_books
    w.may_write = lambda _ch: True
    report = w.proc.run_cycle()
    assert report.auto_done == 1 and w.books["OWN-A"]._by_uuid[U1]["status"] == "done"
    assert "left_to_a_person" not in report.as_dict()
    w.may_write = lambda _ch: False                              # and lets go of it when it no longer may
    more = Book("OWN-A", 5, [_ask(U2)])
    w.books["OWN-A"]._by_uuid.update(more._by_uuid)
    w.books["OWN-A"].objects.update(more.objects)
    assert w.proc.run_cycle().auto_done == 0 and w.books["OWN-A"]._by_uuid[U2]["status"] == "pending"
    w.may_write = lambda _ch: True
    assert w.proc.run_cycle().auto_done == 1


def test_a_book_whose_writers_cannot_be_read_waits_and_the_others_run(tmp_path):
    w = World(tmp_path, Book("OWN-A", 5, [_ask(U1)]), Book("OWN-B", 6, [_ask(U2)]))
    w.may_write = lambda ch: ch == 6 or (_ for _ in ()).throw(OSError("gone"))
    report = w.proc.run_cycle()
    assert report.auto_done == 1 and "OWN-A" in report.errors[0]["error"]
    assert w.books["OWN-A"]._by_uuid[U1]["status"] == "pending"


def test_a_list_that_cannot_be_read_leaves_the_shared_book_running(tmp_path):
    w = World(tmp_path, Book("OWN-A", 5, [_ask(U1)]), shared=Book("SHARED", 4, [_ask(U2)]))
    w.fails = LookupError("no anchored root")
    report = w.proc.run_cycle()
    assert report.auto_done == 1 and w.shared._by_uuid[U2]["status"] == "done"
    assert w.books["OWN-A"]._by_uuid[U1]["status"] == "pending" and "could not be read" in report.errors[0]["error"]
    w.fails = None
    assert w.proc.run_cycle().auto_done == 1


@pytest.mark.parametrize("before", [False, True])
def test_a_rotated_operators_asks_go_to_a_person(tmp_path, before):
    """`before`: the seat was active when the book was first read, so its kept lane must not outlive the change."""
    w = World(tmp_path)
    w.make(Book("OWN-A", 5), state="active" if before else "rotated")
    w.proc.run_cycle()
    w.listed[0]["state"] = "rotated"
    w.books["OWN-A"] = Book("OWN-A", 5, [_ask(U1)])
    if not before:
        w.lanes._kept.clear()
    report = w.proc.run_cycle()
    assert report.auto_done == 0 and report.routed == 1 and w.ex._submitter.transfers == []
    assert "rotated" in w.state.routed[0]["route_reason"] and w.state.routed[0]["request_book"] == "OWN-A"


def test_a_book_no_longer_listed_is_let_go(tmp_path):
    w = World(tmp_path, Book("OWN-A", 5, [_ask(U1)]))
    w.proc.run_cycle()
    w.listed.clear()
    assert w.proc.run_cycle().errors == [] and w.lanes._kept == {} and w.proc.book_cursors() == {}


def test_a_key_already_held_is_never_replaced_from_the_file(tmp_path):
    from autoapprover.execute import learn_key
    w = World(tmp_path)
    other = str(tmp_path / "other-keyring.json")
    KeyRing({"SHARED": b"x" * 32}).save(other)
    learn_key(w.stack, "SHARED", other)
    assert w.stack.keyring.key_for("SHARED") == b"s" * 32
