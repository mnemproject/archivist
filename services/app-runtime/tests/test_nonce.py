"""Replay defense — record_if_new is atomic (fresh→True+record; replay→False), retention expires."""
import pytest

from app_runtime.nonce import InMemoryNonceStore, SqliteNonceStore

STORES = [lambda: InMemoryNonceStore(ttl_seconds=300),
          lambda: SqliteNonceStore(":memory:", ttl_seconds=300)]


@pytest.mark.parametrize("make", STORES)
def test_fresh_then_replay(make):
    s = make()
    assert s.record_if_new("n1", now=1000) is True     # fresh → accepted + recorded
    assert s.record_if_new("n1", now=1000) is False     # same nonce → replay
    assert s.record_if_new("n1", now=1200) is False     # still within retention (ttl 300)
    assert s.record_if_new("n2", now=1000) is True      # a different nonce is independent


@pytest.mark.parametrize("make", STORES)
def test_expiry_frees_the_nonce(make):
    s = make()
    assert s.record_if_new("n1", now=1000) is True
    # once the nonce can no longer be fresh (retention passed), it is forgotten — but a request bearing it
    # would fail the freshness window anyway, so this cannot reopen a replay
    assert s.record_if_new("n1", now=1000 + 301) is True


@pytest.mark.parametrize("make", STORES)
def test_purge_drops_expired_only(make):
    s = make()
    s.record_if_new("old", now=1000)
    s.record_if_new("new", now=1000 + 250)
    assert s.purge(now=1000 + 301) == 1                 # only "old" expired
    assert s.record_if_new("old", now=1000 + 301) is True   # gone → fresh again
    assert s.record_if_new("new", now=1000 + 301) is False  # still live → replay


def _size(store) -> int:
    """Live row/entry count — the thing that must stay bounded on a long-lived instance."""
    if isinstance(store, InMemoryNonceStore):
        return len(store._seen)
    return store._db.execute("SELECT COUNT(*) FROM nonces").fetchone()[0]


@pytest.mark.parametrize("make", STORES)
def test_record_if_new_bounds_growth_without_explicit_purge(make):
    # The documented long-lived (multi-instance Cloud Run) target never calls purge() — record_if_new must
    # sweep expired entries itself, or the store grows without bound until restart. Fill one TTL window, then
    # let a record_if_new in a LATER window evict them all opportunistically.
    s = make()
    for i in range(50):
        assert s.record_if_new(f"n{i}", now=1000) is True
    assert _size(s) == 50
    # cross into a new TTL window (ttl=300) so every prior nonce is expired — the next record_if_new sweeps
    assert s.record_if_new("later", now=1000 + 301) is True
    assert _size(s) == 1                                # 50 expired swept, only "later" remains


@pytest.mark.parametrize("make", STORES)
def test_opportunistic_purge_preserves_exactly_once(make):
    # The sweep must NEVER evict a still-live nonce — exactly-once per live nonce is the security invariant.
    s = make()
    assert s.record_if_new("live", now=1000) is True    # expires at 1300
    # advance far enough to cross a window boundary but NOT past "live"'s expiry (1000//300=3, 1250//300=4)
    assert s.record_if_new("other", now=1250) is True   # triggers the opportunistic sweep
    assert s.record_if_new("live", now=1250) is False   # still live → replay still caught (not evicted)


@pytest.mark.parametrize("make", STORES)
def test_empty_nonce_rejected(make):
    with pytest.raises(ValueError):
        make().record_if_new("", now=1000)


def test_ttl_must_be_positive():
    with pytest.raises(ValueError):
        InMemoryNonceStore(ttl_seconds=0)
    with pytest.raises(ValueError):
        SqliteNonceStore(":memory:", ttl_seconds=-1)
