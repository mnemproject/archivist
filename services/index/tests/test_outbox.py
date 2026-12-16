"""The chain-write outbox: a durable, status-tracked, per-channel-ordered queue. Run against all three
impls (in-memory, sqlite, Datastore) — the durable status table that decouples chain-anchoring from the
wholesale-replace lookup-path projection, so no anchoring is lost as the projection mutates."""
import pytest

from index.outbox import (FAILED, POSTED, ChainWrite, DatastoreOutbox, InMemoryOutbox, Outbox, SqliteOutbox)

K = lambda c: "blake3://" + (c * 64)[:64]


def w(commit, seq, *, chan=7, to=None, frm=None):
    return ChainWrite(commit_kuri=K(commit), channel_id=chan, book_uuid="BK", seq=seq,
                      to_root_kuri=to or K("a"), from_root_kuri=frm, arikuris=(K(commit), K("a")),
                      commit_size=10 * seq)


@pytest.fixture(params=["mem", "sqlite", "datastore"])
def box(request, tmp_path):
    if request.param == "mem":
        return InMemoryOutbox()
    if request.param == "datastore":
        from index.datastore_repository import InMemoryDatastore
        return DatastoreOutbox(InMemoryDatastore())
    return SqliteOutbox(str(tmp_path / "outbox.db"))


def test_satisfies_outbox_protocol(box):
    assert isinstance(box, Outbox)


def test_enqueue_then_get_round_trips_all_fields(box):
    box.enqueue(w("1", 0, frm=None, to=K("b")))
    got = box.get(K("1"))
    assert got.seq == 0 and got.to_root_kuri == K("b") and got.from_root_kuri is None
    assert got.arikuris == (K("1"), K("a")) and got.commit_size == 0 and got.status == "pending"


def test_enqueue_is_idempotent_first_wins(box):
    box.enqueue(w("1", 0, to=K("b")))
    box.enqueue(w("1", 0, to=K("zzz")))  # same commit_kuri -> ignored
    assert box.get(K("1")).to_root_kuri == K("b")


def test_pending_is_open_rows_ordered_by_seq(box):
    for c, s in [("3", 2), ("1", 0), ("2", 1)]:
        box.enqueue(w(c, s))
    assert [p.seq for p in box.pending(7)] == [0, 1, 2]
    box.mark_posted(K("1"))
    assert [p.commit_kuri for p in box.pending(7)] == [K("2"), K("3")]  # posted drops out, order kept


def test_latest_is_highest_seq_any_status(box):
    box.enqueue(w("1", 0)); box.enqueue(w("2", 1))
    box.mark_posted(K("2"))
    assert box.latest(7).seq == 1  # posted still counts as the queued head


def test_mark_posted_sets_tx_and_clears_from_pending(box):
    box.enqueue(w("1", 0))
    box.mark_posted(K("1"), tx_hash="0xabc", block_number=42)
    g = box.get(K("1"))
    assert g.status == POSTED and g.tx_hash == "0xabc" and g.block_number == 42
    assert box.pending(7) == []


def test_mark_failed_bumps_attempts_and_stays_pending_for_retry(box):
    box.enqueue(w("1", 0))
    box.mark_failed(K("1"), "boom")
    g = box.get(K("1"))
    assert g.status == FAILED and g.attempts == 1 and g.last_error == "boom"
    assert [p.commit_kuri for p in box.pending(7)] == [K("1")]  # a failed head is retried first
    box.mark_failed(K("1"), "again")
    assert box.get(K("1")).attempts == 2


def test_channels_are_isolated(box):
    box.enqueue(w("1", 0, chan=7))
    box.enqueue(w("2", 0, chan=9))
    assert [p.commit_kuri for p in box.pending(7)] == [K("1")]
    assert [p.commit_kuri for p in box.pending(9)] == [K("2")]
    assert box.latest(9).commit_kuri == K("2")


def test_sqlite_outbox_survives_a_restart(tmp_path):
    db = str(tmp_path / "outbox.db")
    SqliteOutbox(db).enqueue(w("1", 0, to=K("c")))
    again = SqliteOutbox(db)  # fresh connection, same file
    assert again.get(K("1")).to_root_kuri == K("c")
    assert [p.seq for p in again.pending(7)] == [0]


def test_mark_diverted_closes_the_row_with_the_rescue_note(box):
    """B#3b: a stranded row whose state rode a kilai rescue branch instead — closed (not pending),
    never retried, with the diversion recorded on the row."""
    from index.outbox import DIVERTED
    box.enqueue(w("1", 0)); box.enqueue(w("2", 1))
    box.mark_diverted(K("1"), "diverted to rescue-op-20260704 (stale from_root)")
    got = box.get(K("1"))
    assert got.status == DIVERTED and "rescue-op-20260704" in got.last_error
    assert [p.commit_kuri for p in box.pending(7)] == [K("2")]   # diverted is DONE for the worker
    assert box.latest(7).seq == 1                                # ...but still counts in the history
