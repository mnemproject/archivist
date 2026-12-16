"""`_IndexRefresher` failure CLASSIFICATION (ops/watch-channels.py): a deterministic
`RefreshIntegrityError` (anchored tree referencing content absent from the store) PERSISTS an integrity
alarm in the index db — the `GET /integrity/status` surface the infra loop files a custodian `message`
on — a later healthy refresh of the book CLEARS it, and a transient failure stays a log line (no alarm).
Driven through `_refresh_checked` (the shared per-book path both the anchor handler and the sweep use)
over a real local store + sqlite repo — the same wiring the content node runs, minus the chain."""
import importlib.util
import os
import sys

_REPO = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(_REPO, "ops"))            # _content_plane_gcs — ops/ is the daemon's cwd

from _content_plane_gcs import store_for_book  # noqa: E402
from bootstrap.block_events import BlockEvent  # noqa: E402
from content.cascade import Leaf, cascade  # noqa: E402


def _load_watch_channels():
    spec = importlib.util.spec_from_file_location(
        "ops_watch_channels", os.path.join(_REPO, "ops", "watch-channels.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wc = _load_watch_channels()

BOOK = "bk-integrity"
CID = 7


class _FakeBook:
    def book_uuid_of(self, cid):
        return BOOK

    def channel_custodian_of(self, cid):
        return None


def _refresher(tmp_path):
    store_ref = str(tmp_path / "store")
    scope = wc._ChannelScope(_FakeBook(), [])             # unscoped — everything is in purview
    return (wc._IndexRefresher(_FakeBook(), str(tmp_path / "index.db"), store_ref, scope),
            store_for_book(store_ref, BOOK))


def _root(store, files: dict) -> str:
    leaves = [Leaf(path=p, kuri=store.put(data), size=len(data)) for p, data in sorted(files.items())]
    return cascade(leaves, store).root_kuri


def test_missing_leaf_alarms_retries_then_clears(tmp_path):
    refresher, store = _refresher(tmp_path)
    base = _root(store, {"/a.txt": b"one"})
    assert refresher._refresh_checked(CID, BOOK, base)["case"] == "catch_up"

    lost = store.put(b"two")
    to_root = _root(store, {"/a.txt": b"one", "/b.txt": b"two"})
    store.delete(lost)                                    # stranded: the anchor lands, the bytes don't

    assert refresher._refresh_checked(CID, BOOK, to_root) is None
    alarms = refresher._repo.integrity_alarms()
    assert [(a["missing_kuri"], a["kind"], a["channel_id"]) for a in alarms] == \
        [(lost, "missing_leaf", CID)]
    assert alarms[0]["root_kuri"] == to_root and alarms[0]["retries"] == 0
    assert refresher._repo.root_kuri(BOOK) == base        # projection held at the last good root

    assert refresher._refresh_checked(CID, BOOK, to_root) is None   # the retry (next anchor/sweep)
    alarms = refresher._repo.integrity_alarms()
    assert len(alarms) == 1 and alarms[0]["retries"] == 1           # bumped, never duplicated

    store.put(b"two")                                     # bytes restored → the refresh lands…
    out = refresher._refresh_checked(CID, BOOK, to_root)
    assert out is not None and out.get("paths")
    assert refresher._repo.integrity_alarms() == []       # …and the book's alarms clear
    assert refresher._repo.root_kuri(BOOK) == to_root


def test_transient_failure_stays_a_log_line(tmp_path, monkeypatch):
    refresher, store = _refresher(tmp_path)
    root = _root(store, {"/a.txt": b"one"})

    def _blip(cid, book_uuid, r, block_number=None):
        raise RuntimeError("rpc blip")

    monkeypatch.setattr(refresher, "_refresh_book", _blip)
    assert refresher._refresh_checked(CID, BOOK, root) is None
    assert refresher._repo.integrity_alarms() == []       # transient — the sweep heals, no alarm


def test_anchor_lag_alarm_thresholds_on_the_chain_policy(tmp_path):
    """The re-thresholded alarm (step 4): a pending tail is healthy until the anchored head runs
    more than the channel's on-chain max_anchor_lag blocks behind finality; the alarm is
    kind-scoped and clears when the anchor catches up."""
    refresher, store = _refresher(tmp_path)
    refresher._book.channel_commit_policy = lambda cid: {
        "granularity": "Content", "authorized_committer": "op", "max_anchor_lag": 100}
    c_anchor, c_pending = "blake3://" + "a1" * 32, "blake3://" + "a2" * 32
    refresher._repo.record_serving_head(BOOK, commit_kuri=c_pending, root_kuri="r2", at=1.0)
    refresher._repo.record_anchored_head(BOOK, commit_kuri=c_anchor, root_kuri="r1",
                                         block_number=10, at=1.0)

    refresher.check_lag(CID, BOOK, finalized_block=100)   # lag 90 ≤ 100 — healthy pending
    assert refresher._repo.integrity_alarms() == []
    refresher.check_lag(CID, BOOK, finalized_block=200)   # lag 190 > 100 — alarm
    assert [a["kind"] for a in refresher._repo.integrity_alarms()] == ["anchor_lag"]

    refresher._repo.record_anchored_head(BOOK, commit_kuri=c_pending, root_kuri="r2",
                                         block_number=199, at=2.0)   # the committer anchored
    refresher.check_lag(CID, BOOK, finalized_block=200)
    assert refresher._repo.integrity_alarms() == []       # cleared, kind-scoped


# ---- the policy-aware verification (rollout step 5): a refresh that LANDS still alarms when the
#      channel's ChannelCommitPolicy invariants do not hold — the false-all-clear fix. ----

class _PolicyChainBook(_FakeBook):
    """_FakeBook + the verify_book read surface (policy struct, root, head, arikuris)."""

    def __init__(self, granularity="Content"):
        self.policy = {"granularity": granularity, "authorized_committer": None,
                       "max_anchor_lag": None}
        self.root = None
        self.head = None
        self.arikuris: set = set()

    def channel_commit_policy(self, cid):
        return dict(self.policy)

    def channel_custodian_metadata(self, cid):
        return self.root

    def channel_commit_head(self, cid):
        return self.head

    def has_arikuri(self, kuri, cid):
        return kuri in self.arikuris

    def list_arikuris(self, cid):
        return sorted(self.arikuris)


def test_content_channel_broken_promise_alarms_then_clears(tmp_path):
    """A Content channel's anchored commit promises a leaf arikuri the chain never got: the tree
    refresh LANDS (bytes are all present) yet the book must NOT read verified — a `policy-*` alarm
    persists on GET /integrity/status until the promise holds, then clears."""
    from content.commit import build_commit
    from content.tree import canonical_json

    chain = _PolicyChainBook(granularity="Content")
    store_ref = str(tmp_path / "store")
    scope = wc._ChannelScope(chain, [])
    refresher = wc._IndexRefresher(chain, str(tmp_path / "index.db"), store_ref, scope)
    store = store_for_book(store_ref, BOOK)

    leaf_bytes = b"promised"
    leaf_kuri = store.put(leaf_bytes)
    root = _root(store, {"/p.txt": leaf_bytes})
    commit = build_commit(seq=0, from_root=None, to_root=root, previous_commit_kuri=None,
                          documents=[{"path": "/p.txt", "kuri": leaf_kuri, "change": "added"}],
                          changed=[], committed_at="t", book=BOOK)
    head = store.put(canonical_json(commit).encode("utf-8"))
    chain.root, chain.head = root, head
    chain.arikuris = {root, head}                          # the LEAF arikuri never landed

    assert refresher._refresh_checked(CID, BOOK, root) is not None   # the refresh itself lands…
    alarms = refresher._repo.integrity_alarms()
    assert [(a["missing_kuri"], a["kind"]) for a in alarms] == \
        [(leaf_kuri, "policy-manifest_attested")]            # …but the broken promise alarms
    assert refresher._repo.root_kuri(BOOK) == root           # the projection is still current

    chain.arikuris.add(leaf_kuri)                            # the promise lands on-chain
    assert refresher._refresh_checked(CID, BOOK, root) is not None   # landed (0 path changes)
    assert refresher._repo.integrity_alarms() == []          # verified clean → alarms clear


def test_minimal_channel_off_chain_leaves_do_not_alarm(tmp_path):
    """The same off-chain leaves on a MINIMAL channel are the thin trust model working as designed —
    no alarm (the inverse false alarm the per-shape dispatch prevents)."""
    from content.commit import build_commit
    from content.tree import canonical_json

    chain = _PolicyChainBook(granularity="Minimal")
    store_ref = str(tmp_path / "store")
    refresher = wc._IndexRefresher(chain, str(tmp_path / "index.db"), store_ref,
                                   wc._ChannelScope(chain, []))
    store = store_for_book(store_ref, BOOK)

    leaf_bytes = b"thin"
    leaf_kuri = store.put(leaf_bytes)
    root = _root(store, {"/p.txt": leaf_bytes})
    commit = build_commit(seq=0, from_root=None, to_root=root, previous_commit_kuri=None,
                          documents=[{"path": "/p.txt", "kuri": leaf_kuri, "change": "added"}],
                          changed=[], committed_at="t", book=BOOK)
    head = store.put(canonical_json(commit).encode("utf-8"))
    chain.root, chain.head = root, head
    chain.arikuris = {root, head}

    assert refresher._refresh_checked(CID, BOOK, root) is not None
    assert refresher._repo.integrity_alarms() == []


# ---- burst coalescing: many same-book anchors in a range → ONE refresh to the latest root ----------

def _anchor_ev(cid: int, to_root: str, block: int) -> BlockEvent:
    """A `ChannelCustodianMetadataUpdated` event as the dispatcher hands it to the refresher:
    attributes = [channel_id, from_kuri (ignored), to_kuri]."""
    return BlockEvent(module_id="Metarium", event_id="ChannelCustodianMetadataUpdated",
                      attributes=[cid, "0x" + "00" * 32, to_root], block_number=block)


def test_burst_anchors_same_book_coalesce_to_one_refresh(tmp_path):
    refresher, store = _refresher(tmp_path)
    base = _root(store, {"/a.txt": b"0"})
    assert refresher._refresh_checked(CID, BOOK, base)["case"] == "catch_up"   # seed the projection

    # three rapid anchors of the SAME book across a digested range (blocks 10, 11, 12)
    r1 = _root(store, {"/a.txt": b"0", "/c/1.txt": b"1"})
    r2 = _root(store, {"/a.txt": b"0", "/c/1.txt": b"1", "/c/2.txt": b"2"})
    r3 = _root(store, {"/a.txt": b"0", "/c/1.txt": b"1", "/c/2.txt": b"2", "/c/3.txt": b"3"})
    for blk, root in [(10, r1), (11, r2), (12, r3)]:
        refresher.on_anchor_events(blk, [_anchor_ev(CID, root, blk)])

    # nothing refreshed yet — the handler only ACCUMULATES; the projection is still at base
    assert refresher._repo.root_kuri(BOOK) == base
    assert refresher._pending[BOOK]["root"] == r3 and refresher._pending[BOOK]["anchors"] == 3

    # range-end flush → ONE refresh straight to the LATEST root, skipping the r1/r2 intermediates
    refresher.flush_range({"fin_number": 12})
    assert refresher._repo.root_kuri(BOOK) == r3
    assert refresher._pending == {}                        # accumulator cleared for the next range


def test_flush_isolates_a_book_whose_step_raises(tmp_path, monkeypatch):
    """Per-book isolation: `flush_range` clears `_pending` up front, so an uncaught raise on an early book
    (e.g. a transient `book_heads`/lag read in `check_lag`) must NOT skip every later-sorted book — the
    cursor advances regardless (range-end handlers are swallowed), stranding them until a sweep. The loop
    must reach `bk-z` even when `bk-a`'s `check_lag` blows up."""
    refresher, _store = _refresher(tmp_path)
    refresher._pending = {"bk-a": {"cid": 1, "root": "r", "block": 10, "anchors": 1},
                          "bk-z": {"cid": 2, "root": "r", "block": 10, "anchors": 1}}
    refreshed = []
    monkeypatch.setattr(refresher, "_refresh_checked",
                        lambda cid, book, root, block_number=None: (refreshed.append(book), None)[1])

    def _boom(cid, book_uuid, finalized_block):
        if book_uuid == "bk-a":
            raise RuntimeError("database is locked")     # a transient sqlite read under burst contention
    monkeypatch.setattr(refresher, "check_lag", _boom)

    refresher.flush_range({"fin_number": 12})
    assert refreshed == ["bk-a", "bk-z"]                 # reached bk-z despite bk-a's check_lag raise
    assert refresher._pending == {}


def test_coalesced_flush_still_verifies_every_leaf_in_the_skipped_window(tmp_path):
    """Coalescing must NOT weaken the integrity guarantee: skipping the intermediate refresh does not
    skip any leaf check, because the coalesced delta (index root → latest) collects EVERY leaf the
    window added. A leaf stranded anywhere in the window still alarms + holds the projection."""
    refresher, store = _refresher(tmp_path)
    base = _root(store, {"/a.txt": b"0"})
    refresher._refresh_checked(CID, BOOK, base)

    r1 = _root(store, {"/a.txt": b"0", "/c/1.txt": b"1"})
    lost = store.put(b"2")
    r2 = _root(store, {"/a.txt": b"0", "/c/1.txt": b"1", "/c/2.txt": b"2"})
    store.delete(lost)                                     # the window's SECOND leaf is stranded

    refresher.on_anchor_events(10, [_anchor_ev(CID, r1, 10)])
    refresher.on_anchor_events(11, [_anchor_ev(CID, r2, 11)])
    refresher.flush_range({"fin_number": 11})

    alarms = refresher._repo.integrity_alarms()
    assert [(a["missing_kuri"], a["kind"]) for a in alarms] == [(lost, "missing_leaf")]
    assert refresher._repo.root_kuri(BOOK) == base         # held at the last good root, as uncoalesced
