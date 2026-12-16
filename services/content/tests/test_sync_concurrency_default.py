"""WHICH transfer you get by saying nothing. `sync_tree` used to default to the serial one-blob-at-a-time
walk and leave the worker pool as an opt-in — and the opt-in was missed exactly where it cost most (the
push asked for it, the fetch never did). These tests pin the inverted default: the pool is what a caller
gets for free, `concurrency=1` is the explicit ask, the env knob still tunes it, and
`concurrency_for_delta` is the one place that decides an incremental caller wants the serial short-circuit.
"""
import pytest

from content.cascade import Leaf, cascade
from content.replicate import (DEFAULT_SYNC_CONCURRENCY, LEGACY_SYNC_CONCURRENCY_ENV,
                                SYNC_CONCURRENCY_ENV, concurrency_for_delta, resolve_concurrency,
                                sync_tree, tree_closure, verify_present)
from content.store import ContentStore, LocalDirBackend


def _store(tmp_path, name):
    return ContentStore(LocalDirBackend(tmp_path / name))


def _book(store, n=6):
    entries = []
    for i in range(n):
        data = b"leaf-" + str(i).encode() * 20
        entries.append(Leaf(path=f"/dir{i % 2}/f{i}.txt", kuri=store.put(data),
                            ytype="/ytypes/document/", size=len(data)))
    return cascade(entries, store).root_kuri


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    """Neither knob is set unless a test sets it — otherwise a tuned dev shell silently changes the answer."""
    monkeypatch.delenv(SYNC_CONCURRENCY_ENV, raising=False)
    monkeypatch.delenv(LEGACY_SYNC_CONCURRENCY_ENV, raising=False)


@pytest.fixture
def spy(monkeypatch):
    """Record the concurrency `sync_tree` RESOLVED to, and still run the real transfer."""
    from content import replicate as R
    seen = []
    real = R._sync_tree_parallel

    def _wrapped(*a, concurrency, **k):
        seen.append(concurrency)
        return real(*a, concurrency=concurrency, **k)
    monkeypatch.setattr(R, "_sync_tree_parallel", _wrapped)
    return seen


# ---- the inverted default: a caller that says nothing gets the pool ----
def test_saying_nothing_takes_the_parallel_path(tmp_path, spy):
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    root = _book(src)

    rep = sync_tree(src, dest, root)                       # no `concurrency` — the whole point

    assert spy == [DEFAULT_SYNC_CONCURRENCY] and DEFAULT_SYNC_CONCURRENCY > 1
    assert rep.copied > 0
    assert verify_present(dest, tree_closure(src, root)) == set()   # and it is a COMPLETE closure


def test_concurrency_one_still_runs_the_serial_walk(tmp_path, spy):
    """The serial path is not weakened, only un-defaulted: it is still selected, still correct."""
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    root = _book(src)

    rep = sync_tree(src, dest, root, concurrency=1)

    assert spy == []                                       # the pool was never entered
    assert rep.copied > 0 and verify_present(dest, tree_closure(src, root)) == set()


# ---- precedence: explicit argument > env > the built-in default ----
def test_the_env_knob_overrides_the_built_in_default(tmp_path, spy, monkeypatch):
    monkeypatch.setenv(SYNC_CONCURRENCY_ENV, "3")
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    sync_tree(src, dest, _book(src))
    assert spy == [3]


def test_an_explicit_argument_overrides_the_env_knob(tmp_path, spy, monkeypatch):
    monkeypatch.setenv(SYNC_CONCURRENCY_ENV, "3")
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    sync_tree(src, dest, _book(src), concurrency=2)
    assert spy == [2]


def test_the_legacy_push_knob_is_still_honoured(monkeypatch):
    """A deployment that already tuned `MNEM_PUSH_CONCURRENCY` keeps its setting — the rename must not
    silently reset a tuned gateway push to the built-in default."""
    monkeypatch.setenv(LEGACY_SYNC_CONCURRENCY_ENV, "5")
    assert resolve_concurrency() == 5
    monkeypatch.setenv(SYNC_CONCURRENCY_ENV, "6")           # the direction-neutral name wins
    assert resolve_concurrency() == 6


@pytest.mark.parametrize("junk", ["", "eight", "0", "-2"])
def test_a_junk_env_value_falls_back_to_the_default(monkeypatch, junk):
    """A typo'd knob must never break a transfer that would otherwise land."""
    monkeypatch.setenv(SYNC_CONCURRENCY_ENV, junk)
    assert resolve_concurrency() == DEFAULT_SYNC_CONCURRENCY


@pytest.mark.parametrize("bad", [0, -1])
def test_an_explicit_bad_value_is_NOT_rescued(tmp_path, bad):
    """The env is forgiving; an explicit argument is a caller bug and still raises."""
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    with pytest.raises(ValueError, match="concurrency must be >= 1"):
        sync_tree(src, dest, _book(src), concurrency=bad)


# ---- the one place an incremental caller's decision is written ----
def test_concurrency_for_delta_asks_for_serial_only_with_something_to_prune(tmp_path):
    src, dest = _store(tmp_path, "src"), _store(tmp_path, "dest")
    root = _book(src)
    assert concurrency_for_delta(dest, root) is None        # dest holds nothing -> nothing to prune
    assert concurrency_for_delta(dest, None) is None        # no prior root at all -> a first copy
    sync_tree(src, dest, root)
    assert concurrency_for_delta(dest, root) == 1           # we hold the prior root -> the serial prune
