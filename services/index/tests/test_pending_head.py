"""The pending-head record (channel-commit-policy step 4): one mutable committer-signed row per
channel, advanced by CAS — the checkpoint pipeline's self-serialization + recovery source. Run
against all three impls; sqlite also proves the CAS holds across a reopen (a restarted committer
sees the head its predecessor left)."""
import pytest

from index.pending_head import (DatastorePendingHeads, InMemoryPendingHeads, PendingHead,
                                PendingHeads, SqlitePendingHeads, with_window_reset)

BOOK = "BK"


def _rec(pending="blake3://" + "aa" * 32, seq=1, **over) -> PendingHead:
    base = dict(book_uuid=BOOK, channel_id=7, pending_commit_kuri=pending,
                pending_root_kuri="blake3://" + "bb" * 32, pending_seq=seq,
                window_commits=1, window_bytes=10, window_leaf_estimate=1,
                window_opened_at=1000.0, signer="5Committer", signature="ff" * 64)
    base.update(over)
    return PendingHead(**base)


@pytest.fixture(params=["mem", "sqlite", "datastore"])
def heads(request, tmp_path):
    if request.param == "mem":
        return InMemoryPendingHeads()
    if request.param == "datastore":
        from index.datastore_repository import InMemoryDatastore
        return DatastorePendingHeads(InMemoryDatastore())
    return SqlitePendingHeads(str(tmp_path / "outbox.db"))


def test_impls_satisfy_the_protocol(heads):
    assert isinstance(heads, PendingHeads)


def test_first_advance_needs_expected_none(heads):
    rec = _rec()
    assert heads.advance(rec, expected_pending=None) is True
    got = heads.get(7)
    assert got.pending_commit_kuri == rec.pending_commit_kuri
    assert got.signer == "5Committer"
    assert heads.get(99) is None


def test_cas_advance_wins_only_off_the_current_head(heads):
    first = _rec()
    assert heads.advance(first, expected_pending=None)
    second = _rec(pending="blake3://" + "cc" * 32, seq=2)
    # a raced/zombie pipeline chained off nothing (or a stale head) loses the CAS
    assert heads.advance(second, expected_pending=None) is False
    assert heads.advance(second, expected_pending="blake3://" + "99" * 32) is False
    assert heads.get(7).pending_commit_kuri == first.pending_commit_kuri
    # the real pipeline, chained off the stored head, wins
    assert heads.advance(second, expected_pending=first.pending_commit_kuri) is True
    assert heads.get(7).pending_commit_kuri == second.pending_commit_kuri
    assert heads.get(7).pending_seq == 2


def test_same_head_update_keeps_the_cas_point(heads):
    """A flush/finality stamp rewrites the row WITHOUT moving the pending head — the CAS expects
    the row's own head."""
    rec = _rec()
    heads.advance(rec, expected_pending=None)
    stamped = _rec(submitted_commit_kuri=rec.pending_commit_kuri,
                   submitted_root_kuri=rec.pending_root_kuri)
    assert heads.advance(stamped, expected_pending=rec.pending_commit_kuri) is True
    assert heads.get(7).submitted_commit_kuri == rec.pending_commit_kuri


def test_clear_forgets_the_channel(heads):
    heads.advance(_rec(), expected_pending=None)
    heads.clear(7)
    assert heads.get(7) is None
    # after a clear the next advance is a first advance again
    assert heads.advance(_rec(seq=5), expected_pending=None) is True


def test_with_window_reset_zeroes_counters_and_keeps_heads():
    rec = _rec(window_commits=9, window_bytes=999, window_leaf_estimate=40)
    out = with_window_reset(rec, opened_at=2000.0)
    assert (out.window_commits, out.window_bytes, out.window_leaf_estimate) == (0, 0, 0)
    assert out.window_opened_at == 2000.0
    assert out.pending_commit_kuri == rec.pending_commit_kuri
    assert out.anchored_root_kuri == rec.anchored_root_kuri


def test_sqlite_pending_head_survives_a_reopen(tmp_path):
    db = str(tmp_path / "outbox.db")
    store = SqlitePendingHeads(db)
    rec = _rec()
    store.advance(rec, expected_pending=None)
    store.close()
    reopened = SqlitePendingHeads(db)
    got = reopened.get(7)
    assert got == rec                       # the whole row round-trips, signature included
    # and the CAS discipline continues off the persisted head
    nxt = _rec(pending="blake3://" + "dd" * 32, seq=2)
    assert reopened.advance(nxt, expected_pending=rec.pending_commit_kuri) is True
