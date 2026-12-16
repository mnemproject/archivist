"""A commit head the watcher cannot READ never costs a book its stamps, and is never a divergence.

The index refresh (`ops/watch-channels.py`, `_IndexRefresher._refresh_book`) reads the channel's commit
head beside the anchored root and hands it to `content.checkpoint.reconcile_anchor`, which stamps each
projected row with the commit that changed it. When that read FAILED (an RPC/socket blip) the head was
taken as None, and:

  * on a book with no serving head, the rows projected UNSTAMPED and nothing ever revisited them (the
    next refresh diffs from the new root). mnembyte request 614fc34f (2026-12-02) landed exactly so: no
    `created_commit`, so the custodian console could not tell who filed it and refused to decide it;
  * on a book WITH a serving head, `classify_anchor` could not place the unnamed commit and called it
    `diverged`: the history was quarantined as an orphaned tail, the projection rebuilt wholesale with
    no stamp (every `changed_*` blanked), both heads reset to "", and an operator-only divergence
    alarm raised.

Now an unreadable head makes the book's refresh WAIT (retried on a backoff by the refresh worker, always
with its head), and `reconcile_anchor` given no commit looks the root up on the serving history instead
of declaring a divergence. Driven over a real local store, real commits and the daemon's own sqlite repo.
"""
import importlib.util
import os
import sys
import threading
import time

_REPO = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(_REPO, "ops"))            # _content_plane_gcs — ops/ is the daemon's cwd

from _content_plane_gcs import store_for_book  # noqa: E402
from content.cascade import Leaf, cascade  # noqa: E402
from content.checkpoint import reconcile_anchor  # noqa: E402
from content.commit import build_commit  # noqa: E402
from content.tree import canonical_json  # noqa: E402
from index.repository import SqliteRepository  # noqa: E402


def _load_watch_channels():
    spec = importlib.util.spec_from_file_location(
        "ops_watch_channels_head", os.path.join(_REPO, "ops", "watch-channels.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wc = _load_watch_channels()

BOOK = "bk-head-unreadable"
CID = 9
LEAF = "/requests/2026-12/02/ask.yobj"


class _ChainBook:
    """The chain as the refresher reads it: the book binding and a commit head that can FAIL to read."""

    def __init__(self):
        self.head = None
        self.fail = False

    def book_uuid_of(self, cid):
        return BOOK

    def channel_custodian_of(self, cid):
        return None

    def channel_commit_head(self, cid):
        if self.fail:
            raise TimeoutError("read timed out")
        return self.head


def _root(store, files: dict) -> str:
    leaves = [Leaf(path=p, kuri=store.put(data), size=len(data)) for p, data in sorted(files.items())]
    return cascade(leaves, store).root_kuri


def _commit(store, *, seq, from_root, to_root, prev, at):
    c = build_commit(seq=seq, from_root=from_root, to_root=to_root, previous_commit_kuri=prev,
                     documents=[], changed=[], committed_at=at, book=BOOK)
    return store.put(canonical_json(c).encode("utf-8"))


def _refresher(tmp_path):
    store_ref = str(tmp_path / "store")
    chain = _ChainBook()
    r = wc._IndexRefresher(chain, str(tmp_path / "index.db"), store_ref, wc._ChannelScope(chain, []))
    return r, chain, store_for_book(store_ref, BOOK)


def _seed(store, chain, refresher):
    """Checkpoint 1, refreshed with its head: the book's base."""
    r1 = _root(store, {"/seed.txt": b"seed"})
    c1 = _commit(store, seq=1, from_root=None, to_root=r1, prev=None, at="2026-12-02T15:00:00Z")
    chain.head = c1
    assert refresher._refresh_checked(CID, BOOK, r1)["case"] == "catch_up"
    return r1, c1


def _file_the_ask(store, r1, c1):
    r2 = _root(store, {"/seed.txt": b"seed", LEAF: b"an ask"})
    c2 = _commit(store, seq=2, from_root=r1, to_root=r2, prev=c1, at="2026-12-02T15:51:02Z")
    return r2, c2


def test_an_unreadable_head_waits_and_the_retry_stamps_the_filing(tmp_path):
    refresher, chain, store = _refresher(tmp_path)
    r1, c1 = _seed(store, chain, refresher)
    r2, c2 = _file_the_ask(store, r1, c1)

    chain.fail = True                                     # the anchor event arrives; the head read fails
    assert refresher._refresh_checked(CID, BOOK, r2) is None
    assert refresher._repo.root_kuri(BOOK) == r1, "nothing is projected without its commit"
    assert refresher._repo.path_facts(BOOK, LEAF) is None
    assert 0 < refresher.next_due() <= refresher._DEFER_SECONDS[0]
    assert refresher._repo.integrity_alarms() == []       # a blip, not an alarm

    chain.fail, chain.head = False, c2                    # the chain answers again
    refresher._deferred[BOOK]["due"] = 0                  # (the worker's clock: the retry is due)
    refresher.flush_pending(refresher.take_due())

    assert refresher._repo.root_kuri(BOOK) == r2
    f = refresher._repo.path_facts(BOOK, LEAF)
    assert f["created_commit"] == c2 and f["changed_commit"] == c2, f
    assert refresher.next_due() is None


def test_the_backoff_grows_and_a_newer_anchor_supersedes_the_wait(tmp_path):
    refresher, chain, store = _refresher(tmp_path)
    r1, c1 = _seed(store, chain, refresher)
    r2, c2 = _file_the_ask(store, r1, c1)
    chain.fail = True
    waits = []
    for _ in range(len(refresher._DEFER_SECONDS) + 1):
        refresher._refresh_checked(CID, BOOK, r2)
        waits.append(round(refresher._deferred[BOOK]["due"] - time.monotonic()))
    assert waits == [*refresher._DEFER_SECONDS, refresher._DEFER_SECONDS[-1]]

    chain.fail, chain.head = False, c2                    # a new anchor arrives through the digest
    refresher.flush_pending({BOOK: {"cid": CID, "root": r2, "block": 30, "anchors": 1}})
    assert refresher._deferred == {} and refresher._defer_tries == {}
    assert refresher._repo.path_facts(BOOK, LEAF)["created_commit"] == c2


def test_a_channel_with_no_commit_yet_still_refreshes(tmp_path):
    """None is an ANSWER (no commit thread yet), not a failed read: the refresh runs, as before."""
    refresher, chain, store = _refresher(tmp_path)
    r1 = _root(store, {"/seed.txt": b"seed"})
    chain.head = None
    assert refresher._refresh_checked(CID, BOOK, r1)["case"] == "catch_up"
    assert refresher._deferred == {}


def test_the_refresh_worker_runs_a_due_wait_without_a_new_anchor():
    """No anchor and no sweep is coming: the worker wakes for the waiting refresh on its own."""
    ran = threading.Event()

    class _Refresher:
        liveness = None

        def __init__(self):
            self.waiting = {BOOK: {"cid": CID, "root": "r2", "block": 1, "anchors": 1}}

        def next_due(self):
            return 0.05 if self.waiting else None

        def take_due(self):
            out, self.waiting = self.waiting, {}
            return out

        def flush_pending(self, pending, finalized_block=None):
            if BOOK in pending:
                ran.set()

    worker = wc._RefreshWorker(_Refresher).start()
    worker.submit({"other": {"cid": 1, "root": "x", "block": 1, "anchors": 1}})   # builds the refresher
    assert ran.wait(5), "the due wait never ran"


def test_reconcile_without_a_commit_is_not_a_divergence(tmp_path):
    """A book with a serving head, reconciled with NO anchored commit at a root on its serving history:
    the commit is found on that history — no quarantine, no rebuild, no alarm, stamps intact."""
    store = store_for_book(str(tmp_path / "store"), BOOK)
    repo = SqliteRepository(str(tmp_path / "index.db"))
    r1 = _root(store, {"/seed.txt": b"seed"})
    c1 = _commit(store, seq=1, from_root=None, to_root=r1, prev=None, at="2026-12-02T15:00:00Z")
    reconcile_anchor(store, repo, BOOK, CID, anchored_root=r1, anchored_commit=c1, at=1.0)
    r2, c2 = _file_the_ask(store, r1, c1)
    reconcile_anchor(store, repo, BOOK, CID, anchored_root=r2, anchored_commit=c2, at=2.0)
    assert repo.book_heads(BOOK)["serving_commit_kuri"] == c2

    out = reconcile_anchor(store, repo, BOOK, CID, anchored_root=r2, anchored_commit=None, at=3.0)
    assert out["case"] == "finality_flip", out
    assert repo.integrity_alarms() == []
    heads = repo.book_heads(BOOK)
    assert heads["serving_commit_kuri"] == c2 and heads["anchored_commit_kuri"] == c2
    f = repo.path_facts(BOOK, LEAF)
    assert f["created_commit"] == c2 and f["changed_commit"] == c2, f

    # a root that is NOT on the serving history, with no commit to place it: wait, write nothing
    r3 = _root(store, {"/seed.txt": b"seed", LEAF: b"an ask", "/later.txt": b"later"})
    assert reconcile_anchor(store, repo, BOOK, CID, anchored_root=r3, anchored_commit=None,
                            at=4.0) == {"case": "head_unknown"}
    assert repo.root_kuri(BOOK) == r2 and repo.integrity_alarms() == []
    assert repo.book_heads(BOOK)["serving_commit_kuri"] == c2
