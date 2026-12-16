"""The index two-head model (channel-commit-policy step 4): serving_head (latest ingested commit —
may be pending) vs anchored_head (latest finalized chain anchor), plus the divergence quarantine and
the kind-scoped alarm clear the checkpoint lane uses. Run against all three Repository impls."""
import pytest

from index.repository import InMemoryRepository, SqliteRepository

BOOK = "BK"
C1, C2 = "blake3://" + "c1" * 32, "blake3://" + "c2" * 32
R1, R2 = "blake3://" + "a1" * 32, "blake3://" + "a2" * 32


@pytest.fixture(params=["mem", "sqlite", "datastore"])
def repo(request, tmp_path):
    if request.param == "mem":
        return InMemoryRepository()
    if request.param == "datastore":
        from index.datastore_repository import DatastoreRepository, InMemoryDatastore
        return DatastoreRepository(InMemoryDatastore())
    return SqliteRepository(str(tmp_path / "index.db"))


def test_no_heads_before_any_record(repo):
    assert repo.book_heads(BOOK) is None


def test_serving_and_anchored_advance_independently(repo):
    repo.record_serving_head(BOOK, commit_kuri=C1, root_kuri=R1, at=1.0)
    heads = repo.book_heads(BOOK)
    assert heads["serving_commit_kuri"] == C1 and heads["serving_root_kuri"] == R1
    assert heads["anchored_commit_kuri"] is None          # lane 1 never touches the anchored side

    repo.record_anchored_head(BOOK, commit_kuri=C1, root_kuri=R1, block_number=42, at=2.0)
    heads = repo.book_heads(BOOK)
    assert heads["anchored_commit_kuri"] == C1 and heads["anchored_block"] == 42
    assert heads["serving_commit_kuri"] == C1             # lane 2 never touches the serving side

    repo.record_serving_head(BOOK, commit_kuri=C2, root_kuri=R2, at=3.0)   # pending tail opens
    heads = repo.book_heads(BOOK)
    assert heads["serving_commit_kuri"] == C2
    assert heads["anchored_commit_kuri"] == C1            # healthy: serving ahead of anchored


def test_quarantine_is_idempotent_and_ordered(repo):
    rows = [{"commit_kuri": C2, "root_kuri": R2, "seq": 5},
            {"commit_kuri": C1, "root_kuri": R1, "seq": 4}]
    assert repo.quarantine_pending_tail(BOOK, rows, reason="divergence: chain won", at=9.0) == 2
    assert repo.quarantine_pending_tail(BOOK, rows, reason="divergence: chain won", at=9.5) == 0
    tail = repo.quarantined_tail(BOOK)
    assert [r["seq"] for r in tail] == [4, 5]             # oldest-first for the auditor
    assert tail[0]["reason"].startswith("divergence")
    assert repo.quarantined_tail("other-book") == []


def test_clear_integrity_alarms_scoped_by_kind(repo):
    repo.raise_integrity_alarm(book_uuid=BOOK, channel_id=7, root_kuri=R1, missing_kuri="",
                               kind="anchor_lag", at=1.0)
    repo.raise_integrity_alarm(book_uuid=BOOK, channel_id=7, root_kuri=R1,
                               missing_kuri="blake3://" + "ee" * 32, kind="missing_leaf", at=1.0)
    # the checkpoint lane clears only its own kind; the data-loss alarm stays
    assert repo.clear_integrity_alarms(BOOK, kind="anchor_lag") == 1
    left = repo.integrity_alarms(BOOK)
    assert [a["kind"] for a in left] == ["missing_leaf"]
    # the unscoped clear (the refresh-success path) still drops everything
    assert repo.clear_integrity_alarms(BOOK) == 1
    assert repo.integrity_alarms(BOOK) == []


def test_sqlite_heads_and_quarantine_survive_a_reopen(tmp_path):
    db = str(tmp_path / "index.db")
    repo = SqliteRepository(db)
    repo.record_serving_head(BOOK, commit_kuri=C2, root_kuri=R2, at=1.0)
    repo.record_anchored_head(BOOK, commit_kuri=C1, root_kuri=R1, block_number=7, at=1.0)
    repo.quarantine_pending_tail(BOOK, [{"commit_kuri": C2, "root_kuri": R2, "seq": 2}],
                                 reason="divergence", at=2.0)
    repo.close()
    reopened = SqliteRepository(db)
    heads = reopened.book_heads(BOOK)
    assert (heads["serving_commit_kuri"], heads["anchored_commit_kuri"]) == (C2, C1)
    assert heads["anchored_block"] == 7
    assert len(reopened.quarantined_tail(BOOK)) == 1
