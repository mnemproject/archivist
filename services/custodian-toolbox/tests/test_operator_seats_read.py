"""`list_operator_seats` over a REAL ledger: it reads the seats alone, sees a changed ledger at once whatever this process
has read before, and says so when a part cannot be read."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "physical" / "tests"))

from _invkit import ChainedMnembook, make_book, sqlite_repo  # noqa: E402
from custodian_toolbox import ToolContext, dispatch  # noqa: E402
from custodian_toolbox.design import readcache  # noqa: E402
from physical.app_role import build_app_role, build_operator_seat  # noqa: E402

NOW, CH1, BOOK = "2026-12-26T00:00:00Z", 4, "bk-ledger"
COORDS = {"inventory_book_uuid": BOOK, "inventory_channel": CH1}


class _Hand:
    """A deployed hand: one process, which opens the ledger anew for each call and keeps its own projection."""

    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setattr(readcache, "BLOBS", readcache.Blobs())
        monkeypatch.setattr(readcache.remember, "__defaults__", (readcache.BLOBS,))
        self.content, self.chain, self.inventory, self.mnembook = tmp_path / "c", ChainedMnembook(), None, None
        self.repo, self.reads, self.broken = sqlite_repo(tmp_path / "hand.db"), [], {}
        self.writer = make_book(self.content, repository=sqlite_repo(tmp_path / "writer.db"), mnembook=self.chain,
                                book_uuid=BOOK, channel_id=CH1)               # another machine, writing the same ledger

    def conversation_book(self, uuid, channel):
        book = make_book(self.content, repository=self.repo, mnembook=self.chain, book_uuid=uuid, channel_id=channel)
        backend = book.archiver.store.backend
        real = backend.read

        def read(kuri):
            self.reads.append(kuri)
            if kuri in self.broken:
                return self.broken[kuri]()
            return real(kuri)
        backend.read = read
        return book

    def seat(self, who, channel, tier="writer", anchor=True, **more):
        return self.writer.file_operator_seat(build_operator_seat(who, tier, channel, seated_at=NOW, **more),
                                              signer="custodian", committed_at=NOW, anchor=anchor)

    def ask(self, **params):
        self.reads.clear()
        return dispatch("list_operator_seats", ToolContext(stack=self, signer=None), {**COORDS, **params})

    def who(self, **params):
        return [s["operator_address"] for s in self.ask(**params)["seats"]]


@pytest.fixture
def hand(tmp_path, monkeypatch):
    h = _Hand(tmp_path, monkeypatch)
    h.writer.define_operator_seat_type(signer="custodian", committed_at=NOW)
    h.writer.define_app_role_type(signer="custodian", committed_at=NOW)
    for n in range(6):
        h.seat(f"5Op{n}", 10 + n, tier="custodian" if n == 0 else "writer", anchor=False)
    h.writer.file_app_role(build_app_role("proj", "5Op0", ["owner"], granted_at=NOW), signer="custodian", committed_at=NOW)
    return h


def _gone():
    raise OSError("the store did not answer")


def test_it_gives_the_whole_ledgers_answer_and_reads_the_seats_alone(hand):
    hand.writer.rotate_operator_seat("5Op5", rotated_to="5New", reason="lost", signer="custodian", committed_at=NOW)
    leaves, folders = hand.writer.leaf_map(), hand.writer._tree._folder_kuris
    for subtree, count in (("active", 5), ("rotated", 1)):
        out = hand.ask(subtree=subtree)
        assert [s["operator_address"] for s in out["seats"]] == [
            s["operator_address"] for s in hand.writer.list_operator_seats(subtree=subtree)]        # same rows, same order
        assert len(out["seats"]) == count and out["ledger"] == {"book_uuid": BOOK, "channel": CH1, "source": "coords"}
        under = {k for p, k in {**leaves, **folders}.items() if p.startswith(f"/members/{subtree}")}
        top = {k for p, k in folders.items() if p.strip("/") in ("", "members")}
        assert hand.reads and set(hand.reads) <= under | top
        assert len(hand.reads) == len(set(hand.reads))                                  # and nothing twice
    assert set(leaves.values()) - under                                                 # there is more in the ledger


def test_a_second_listing_reads_nothing_and_a_changed_ledger_is_never_answered_from_the_first(hand):
    first = hand.ask()
    assert hand.ask() == first and hand.reads == []
    hand.seat("5Late", 30)                                                              # another writer, another machine
    assert set(hand.who()) == {f"5Op{n}" for n in range(6)} | {"5Late"}
    assert hand.reads                                                                   # the new root, and what it changed
    hand.writer.rotate_operator_seat("5Op1", rotated_to="5New", reason="lost", signer="custodian", committed_at=NOW)
    assert "5Op1" not in hand.who() and hand.who(subtree="rotated") == ["5Op1"]
    hand.seat("5Op2", 12, console_user_id="auth0|two")                                  # the same path, another record
    assert hand.ask(console_user_id="auth0|two")["operator_address"] == "5Op2"


def test_a_chain_that_does_not_answer_is_an_error_and_not_the_last_listing(hand, monkeypatch):
    hand.ask()
    monkeypatch.setattr(hand.chain, "channel_custodian_metadata", lambda _ch: _gone())
    with pytest.raises(LookupError, match=r"could not be read from the ledger \(channel 4\): OSError"):
        hand.ask()


@pytest.mark.parametrize("damage", [_gone, lambda: b"not what was stored"], ids=["missing", "damaged"])
def test_one_seat_or_folder_that_cannot_be_read_fails_the_listing(hand, damage):
    """Never five of six. A LookupError, because the hand's wrapper takes a ValueError for the caller's bad params."""
    leaves, folders = hand.writer.leaf_map(), hand.writer._tree._folder_kuris
    seat = next(k for p, k in leaves.items() if p.startswith("/members/active/"))
    shard = next(k for p, k in folders.items() if p.startswith("/members/active/"))
    for kuri in (seat, shard, folders["/members"] if "/members" in folders else folders["/members/"], hand.chain.root):
        readcache.BLOBS._held.clear()
        hand.broken = {kuri: damage}
        for _ in range(2):                                                              # nor is the failure, or a part, kept
            with pytest.raises(LookupError, match="operator seats could not be read"):
                hand.ask()
    hand.broken = {}
    assert len(hand.who()) == 6


def test_a_record_that_is_not_json_is_the_ledgers_fault_and_not_the_callers(hand, monkeypatch):
    from physical.inventory import PrincipalBook
    monkeypatch.setattr(PrincipalBook, "retrieve_leaf", lambda self, kuri: b"{")
    with pytest.raises(LookupError, match="JSONDecodeError"):
        hand.ask()


@pytest.mark.parametrize("lost", ["/members", "/members/active", "a shard", "a seat"])
def test_an_entry_without_its_address_is_never_skipped(hand, monkeypatch, lost):
    from dataclasses import replace

    from content import navigate
    children = navigate.children
    under = sorted(p for p in hand.writer.leaf_map() if p.startswith("/members/active/"))[0]
    label = {"a shard": under.rsplit("/", 2)[0], "a seat": under}.get(lost, lost).strip("/")
    monkeypatch.setattr(navigate, "children", lambda store, kuri: [
        replace(c, kuri=None) if c.label.strip("/") == label else c for c in children(store, kuri)])
    with pytest.raises(LookupError, match="listed without its address"):
        hand.ask()


def test_a_book_held_open_sees_another_writers_seat(hand):
    held = hand.conversation_book(BOOK, CH1)
    held.list_operator_seats()                                                          # it has a root of its own now
    hand.seat("5Late", 30)
    assert "5Late" in [s["operator_address"] for s in held.anchored_operator_seats()]


def test_without_a_root_from_the_chain_the_books_own_seats_are_listed_and_a_fault_is_the_ledgers(tmp_path, monkeypatch):
    h = _Hand(tmp_path, monkeypatch)
    h.writer._learn_operator_seat_type(signer="custodian")
    h.writer.file_operator_seat(build_operator_seat("5Mine", "writer", 9, seated_at=NOW), signer="custodian",
                                committed_at=NOW, anchor=False)
    assert [s["operator_address"] for s in h.writer.anchored_operator_seats()] == ["5Mine"]
    monkeypatch.setattr(type(h.writer), "list_operator_seats", lambda self, **_k: json.loads("{"))
    with pytest.raises(LookupError, match="JSONDecodeError"):
        h.writer.anchored_operator_seats()


def test_a_gateway_is_asked_for_leave_once_a_level(hand):
    from physical.request_books import seats_at
    book, asked = hand.conversation_book(BOOK, CH1), []
    book.archiver.store.backend.prefetch = lambda kuris: asked.append(len(list(kuris))) or 0
    hand.reads.clear()
    assert len(seats_at(book, hand.chain.root)) == 6
    assert sum(asked) == len(set(hand.reads)) and len(asked) == 6                            # root, members, state, two shards, seats


def test_the_tier_filter_and_the_one_match_rule_share_one_read(hand):
    hand.seat("5Op1", 11, console_user_id="auth0|x")
    out = hand.ask(tier="custodian", console_user_id="auth0|x")
    assert [s["operator_address"] for s in out["seats"]] == ["5Op0"] and out["operator_address"] == "5Op1"
    assert len(hand.reads) == len(set(hand.reads))
    hand.seat("5Op0", 10, tier="custodian", console_user_id="auth0|x")                  # now two of them claim it
    assert hand.ask(tier="writer", console_user_id="auth0|x")["operator_address"] is None


def test_a_ledger_the_chain_holds_nothing_of_has_no_seats(tmp_path, monkeypatch):
    assert _Hand(tmp_path, monkeypatch).ask()["seats"] == []


def test_what_is_kept_is_sealed(hand):
    hand.ask()
    kept = [bytes(b) for b in readcache.BLOBS._held.values()]
    plain = [b for b in kept if b.startswith(b'{"')]                  # a sealed one starts at random: now and then with "{"
    seats = [b for b in kept if b not in plain]
    assert len(seats) == 6 and not any(b"5Op" in b for b in kept)
    assert json.loads(plain[0])["ytype"] == "/ytypes/list/"
