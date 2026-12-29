"""`physical.request_books`: the operators' own request books read from the custodian's ch1, never "none" by mistake."""
import pytest

from _invkit import ChainedMnembook, make_book
from content.book_id import book_uuid
from physical import request_books as rb
from physical.app_role import build_operator_seat

NOW, GENESIS, CH1 = "2026-12-22T00:00:00Z", "0x" + "ab" * 32, 4
CH1_BOOK = book_uuid(GENESIS, CH1)
OWN_A = book_uuid(GENESIS, 40)


class _Stack:
    """A raw stack whose chain names ch1's root, and whose opener gives the real book at that root."""

    def __init__(self, tmp_path):
        self.tmp, self.mnembook, self.opened, self.escrow = tmp_path, self, [], None
        self.chain = ChainedMnembook()
        self.book = make_book(tmp_path / "c", mnembook=self.chain, book_uuid=CH1_BOOK, channel_id=CH1)
        self.book.define_operator_seat_type(signer="custodian", committed_at=NOW)

    def genesis_hash(self):
        return GENESIS

    def channel_custodian_metadata(self, channel):
        return self.chain.root if channel == CH1 else None

    def principal_channel_of(self, who):
        return CH1 if who == "5Custodian" else None

    def key_for(self, uuid):
        return self.book.key

    def conversation_book(self, uuid, channel, *, key=None):
        assert (uuid, channel, key) == (CH1_BOOK, CH1, self.book.key)
        self.opened.append(channel)
        return make_book(self.tmp / "c", mnembook=self.chain, book_uuid=uuid, channel_id=channel)

    def seat(self, who, channel, **own):
        self.book.file_operator_seat(build_operator_seat(who, "writer", channel, seated_at=NOW, **own),
                                     signer="custodian", committed_at=NOW)


@pytest.fixture
def stack(tmp_path):
    rb._READ.clear()
    s = _Stack(tmp_path)
    s.seat("5Bob", 11)
    return s


def test_it_reads_ch1_and_sees_a_new_book_at_once(stack):
    assert rb.own_request_books(stack, CH1) == []
    stack.seat("5Alice", 10, request_book=OWN_A, request_channel=40)
    assert [(b["uuid"], b["channel"]) for b in rb.own_request_books(stack, CH1)] == [(OWN_A, 40)]


def test_one_root_is_read_once_and_the_copy_is_the_callers(stack):
    stack.seat("5Alice", 10, request_book=OWN_A, request_channel=40)
    rb.own_request_books(stack, CH1)[0]["channel"] = 99
    assert rb.own_request_books(stack, CH1)[0]["channel"] == 40 and stack.opened == [CH1]


def test_a_ch1_without_a_root_is_not_nobody_has_one(stack):
    with pytest.raises(LookupError, match="no anchored root"):
        rb.own_request_books(stack, 7)


def test_a_list_that_cannot_be_read_is_raised_and_never_remembered(stack, monkeypatch):
    from physical.inventory import PrincipalBook
    with monkeypatch.context() as m:
        m.setattr(PrincipalBook, "request_books_of", lambda *a: (_ for _ in ()).throw(ValueError("half")))
        for _ in range(2):
            with pytest.raises(ValueError, match="half"):
                rb.own_request_books(stack, CH1)
    assert rb.own_request_books(stack, CH1) == []


def test_it_reads_the_seats_alone_and_gives_the_whole_ledgers_answer(stack, monkeypatch):
    """ch1 is the whole ledger: only its root, `/members` and the seats are read, and the list is the full load's."""
    stack.seat("5Alice", 10, request_book=OWN_A, request_channel=40)
    full = make_book(stack.tmp / "c", mnembook=stack.chain, book_uuid=CH1_BOOK, channel_id=CH1)
    full.load(stack.chain.root)
    want = {k for p, k in full.leaf_map().items() if p.startswith("/members/")}
    assert set(full.leaf_map().values()) - want                       # there is more in ch1 than seats
    folders = {k for p, k in full._tree._folder_kuris.items() if p == "/" or p.startswith("/members")}
    read, get = [], type(full._tree.store).get
    monkeypatch.setattr(type(full._tree.store), "get", lambda self, kuri, *a, **k: read.append(kuri) or get(self, kuri, *a, **k))
    got = rb.own_request_books(stack, CH1)
    assert set(read) <= want | folders and len(want) >= 2
    assert got == full.operator_request_books() and [b["channel"] for b in got] == [40]


def test_a_seat_or_a_folder_that_cannot_be_read_raises(stack, monkeypatch):
    stack.seat("5Alice", 10, request_book=OWN_A, request_channel=40)
    full = make_book(stack.tmp / "c", mnembook=stack.chain, book_uuid=CH1_BOOK, channel_id=CH1)
    full.load(stack.chain.root)
    seat = next(k for p, k in full.leaf_map().items() if p.startswith("/members/active/"))
    members = next(k for p, k in full._tree._folder_kuris.items() if p.strip("/") == "members")
    store = type(full._tree.store)
    for gone in (seat, members, stack.chain.root):
        with monkeypatch.context() as m:
            get = store.get
            m.setattr(store, "get", lambda self, kuri, *a, **k: (_ for _ in ()).throw(OSError("gone")) if kuri == gone
                      else get(self, kuri, *a, **k))
            with pytest.raises(OSError, match="gone"):
                rb.own_request_books(stack, CH1)
    assert [b["channel"] for b in rb.own_request_books(stack, CH1)] == [40]


def test_a_missing_or_different_pointer_never_reads_as_nobody_has_one(stack):
    """The seat is filed in the ch1 the deployment names, whatever the chain's pointer says."""
    stack.seat("5Alice", 10, request_book=OWN_A, request_channel=40)
    for who in ("5Custodian", "5NoPointer", None):
        assert [b["uuid"] for b in rb.own_request_books(stack, str(CH1), who)] == [OWN_A]
    assert [b["uuid"] for b in rb.own_request_books(stack, None, "5Custodian")] == [OWN_A]
    for named, who in ((None, None), (None, "5NoPointer"), (0, "5NoPointer"), (7, "5Custodian")):
        with pytest.raises(LookupError, match="names the custodian|points at"):
            rb.own_request_books(stack, named, who)


def test_the_escrow_custodians_pointer_stands_in_for_a_hand_without_one(stack):
    stack.escrow = type("E", (), {"custodian": "5Custodian"})()
    assert rb.ch1_channel(stack) == rb.ch1_channel(stack, None, "5NoPointer") == CH1


def test_a_uuid_and_a_channel_of_two_books_is_no_answer(stack):
    stack.seat("5Alice", 10, request_book=OWN_A, request_channel=41)
    with pytest.raises(LookupError, match="names channel 41 and a uuid that is not"):
        rb.own_request_books(stack, CH1)


# ---- a seat filed pinned to the ch1 it was decided from -----------------------------------------------------------

def _seat(who, channel, **own):
    return build_operator_seat(who, "writer", channel, seated_at=NOW, **own)


def _on_chain(stack):
    book = make_book(stack.tmp / "c", mnembook=stack.chain, book_uuid=CH1_BOOK, channel_id=CH1)
    book.load(stack.chain.root)
    return {s["operator_address"] for s in book.list_operator_seats()}


@pytest.fixture
def race(stack, monkeypatch):
    """`race(seat, ...)`: before each pinned anchor of our writer, another one lands the next of these seats."""
    ours = make_book(stack.tmp / "c", mnembook=stack.chain, book_uuid=CH1_BOOK, channel_id=CH1)
    left, anchor = [], ours.anchor

    def anchoring(**kw):
        if left:
            other = make_book(stack.tmp / "c", mnembook=stack.chain, book_uuid=CH1_BOOK, channel_id=CH1)
            other.load(stack.chain.root)
            other.file_operator_seat(left.pop(0), signer="custodian", committed_at=NOW)
        stack.chain.locked = None                                 # the double leaves its lock behind a refused swap
        return anchor(**kw)
    monkeypatch.setattr(ours, "anchor", anchoring)

    def file(seat, *others):
        left.extend(others)
        return ours.file_operator_seat_pinned(seat, signer="custodian", committed_at=NOW)
    file.book, file.left = ours, left
    return file


def test_neither_of_two_writers_undoes_the_other(stack, race):
    race(_seat("5Alice", 10), _seat("5Carol", 12), _seat("5Dan", 13))
    assert _on_chain(stack) == {"5Alice", "5Bob", "5Carol", "5Dan"}


def test_what_the_other_writer_left_decides(stack, race):
    """The same operator got a request book meanwhile: ours must not take its place."""
    with pytest.raises(ValueError, match="already has the request book"):
        race(_seat("5Alice", 10, request_book=book_uuid(GENESIS, 41), request_channel=41),
             _seat("5Alice", 10, request_book=OWN_A, request_channel=40))
    assert [b["channel"] for b in rb.own_request_books(stack, CH1)] == [40]


def test_a_writer_that_always_loses_says_so_and_leaves_nothing_behind(stack, race):
    with pytest.raises(AssertionError, match="stale CAS base"):
        race(_seat("5Alice", 10), *(_seat(f"5Racer{n}", 20 + n) for n in range(8)))
    assert len(race.left) == 2 and "5Alice" not in _on_chain(stack)
    race.left.clear()
    race.book.file_operator_seat(_seat("5Zoe", 30), signer="custodian", committed_at=NOW)
    assert "5Alice" not in _on_chain(stack)                      # nor does the next write carry it


def test_a_write_that_fails_with_nobody_in_the_way_is_not_tried_again(stack, race, monkeypatch):
    tries = []
    monkeypatch.setattr(race.book, "anchor", lambda **kw: (tries.append(1), (_ for _ in ()).throw(OSError("no node")))[1])
    with pytest.raises(OSError, match="no node"):
        race(_seat("5Alice", 10))
    assert tries == [1]


def test_a_write_that_landed_before_the_error_counts(stack, race, monkeypatch):
    anchor = race.book.anchor
    monkeypatch.setattr(race.book, "anchor", lambda **kw: (anchor(**kw), (_ for _ in ()).throw(OSError("index down")))[1])
    race(_seat("5Alice", 10))
    assert "5Alice" in _on_chain(stack)
