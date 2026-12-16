"""Equivalence: `content.delta_anchor.replay_delta` (O(commit), tree-read) vs `content.action_log.replay`
(O(book), in-memory leaf map). For the same base tree + same action log, both must produce the IDENTICAL
commit `documents`, the IDENTICAL resulting root_kuri, the IDENTICAL OCC `rejected` set, and raise the
SAME `MergeConflict` — the correctness contract the session-commit delta wiring rides on (audit §6.1).

replay is the oracle. A directed battery pins every branch (adds / deletes / type-conflict a & b / OCC
match+stale / converged / coalesce / delete-last-leaf-then-add-at-freed-path / deep-sibling); a randomized
fuzzer then hammers well-formed trees. Run: cd services/content && .venv/bin/python -m pytest tests/test_replay_delta.py
"""
from __future__ import annotations

import random

import pytest

from content import navigate
from content.action_log import ActionLog, MergeConflict, replay
from content.archiver import Archiver
from content.delta_anchor import DeltaAnchorView, replay_delta
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

YT = "/ytypes/document/"


class _FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer=None, idempotent=False):
        return None

    def list_arikuris(self, channel_id):
        return []


def _store(tmp):
    return ContentStore(LocalDirBackend(str(tmp)))


def _kuri(tag: str) -> str:
    # a synthetic content address — cascade/classify embed + read it but never fetch the leaf blob
    return "blake3://" + (tag * 64)[:64]


def _base_book(store, leaves):
    """A TreeBook cascaded to the base `leaves` (list of (path, kuri, size)); returns (book, root)."""
    book = TreeBook(Archiver(store, _FakeMnembook()), channel_id=7, book_uuid="BK")
    if leaves:
        book.apply_leaves(add=[(p, k, YT, s) for (p, k, s) in leaves])
    return book, book.root_kuri


def _oracle(store, base_root, log, *, rejected=None):
    """Run replay onto a fresh full TreeBook loaded at base_root. Returns (documents, root, raised)."""
    book = TreeBook(Archiver(store, _FakeMnembook()), channel_id=7, book_uuid="BK")
    if base_root is not None:
        book.load(base_root)
    try:
        docs = replay(log, book, rejected=rejected)
    except MergeConflict as e:
        return None, None, str(e)
    return docs, book.root_kuri, None


def _delta(store, base_root, log, *, rejected=None):
    """Run replay_delta + apply_delta on a DeltaAnchorView at base_root. Returns (documents, root, raised)."""
    view = DeltaAnchorView(store, base_root, channel_id=7, book_uuid="BK")
    try:
        plan = replay_delta(log, view, rejected=rejected)
    except MergeConflict as e:
        return None, None, str(e)
    if plan["add"] or plan["remove"]:
        view.apply_delta(plan["add"], plan["remove"])
    return plan["documents"], view.root_kuri, None


def _assert_equiv(tmp, base_leaves, build_log, *, occ=False):
    """Build the base, then compare replay vs replay_delta over the same log."""
    store = _store(tmp)
    _bb, base_root = _base_book(store, base_leaves)
    log = build_log()
    o_rej, d_rej = ([], []) if occ else (None, None)
    odocs, oroot, oerr = _oracle(store, base_root, log, rejected=o_rej)
    ddocs, droot, derr = _delta(store, base_root, log, rejected=d_rej)
    # same outcome kind
    assert (oerr is None) == (derr is None), f"raise mismatch: oracle={oerr!r} delta={derr!r}"
    if oerr is not None:
        # both raised — same conflict shape (FOLDER / LEAF / stale-base / delete-vs-modify)
        for token in ("FOLDER", "LEAF", "stale-base", "delete-vs-modify"):
            assert (token in oerr) == (token in derr), f"conflict token {token}: {oerr!r} vs {derr!r}"
        return
    assert odocs == ddocs, f"documents differ:\n oracle={odocs}\n delta ={ddocs}"
    assert oroot == droot, f"root differs: oracle={oroot} delta={droot}"
    if occ:
        assert {a.path for a in o_rej} == {a.path for a in d_rej}, "OCC rejected sets differ"


# ---------------------------------------------------------------- directed battery

def _add(log, path, tag, *, size=10, base_kuri=""):
    log.record_add(path, leaf_kuri=_kuri(tag), ytype=YT, size=size,
                   content_kuri=_kuri(tag + "c"), recorded_at="t", base_kuri=base_kuri)


def _del(log, path, *, expected=""):
    log.record_delete(path, recorded_at="t", expected_leaf_kuri=expected)


def test_add_new_leaf(tmp_path):
    _assert_equiv(tmp_path, [("/docs/a.txt", _kuri("a"), 5)],
                  lambda: _mk(lambda l: _add(l, "/docs/b.txt", "b")))


def test_modify_existing_leaf(tmp_path):
    _assert_equiv(tmp_path, [("/docs/a.txt", _kuri("a"), 5)],
                  lambda: _mk(lambda l: _add(l, "/docs/a.txt", "a2", size=9)))


def test_converged_identical_leaf_is_noop(tmp_path):
    _assert_equiv(tmp_path, [("/x.txt", _kuri("a"), 5)],
                  lambda: _mk(lambda l: l.record_add("/x.txt", leaf_kuri=_kuri("a"), ytype=YT, size=5,
                                                     content_kuri=_kuri("ac"), recorded_at="t")))


def test_delete_converges_and_removes(tmp_path):
    _assert_equiv(tmp_path, [("/gone.txt", _kuri("g"), 3), ("/keep.txt", _kuri("k"), 3)],
                  lambda: _mk(lambda l: _del(l, "/gone.txt", expected=_kuri("g"))))


def test_delete_of_absent_is_noop(tmp_path):
    _assert_equiv(tmp_path, [("/keep.txt", _kuri("k"), 3)],
                  lambda: _mk(lambda l: _del(l, "/ghost.txt")))


def test_delete_vs_modify_conflict(tmp_path):
    # the base leaf kuri differs from the pinned one → both must raise delete-vs-modify
    _assert_equiv(tmp_path, [("/x.txt", _kuri("now"), 3)],
                  lambda: _mk(lambda l: _del(l, "/x.txt", expected=_kuri("old"))))


def test_type_conflict_path_became_folder(tmp_path):
    _assert_equiv(tmp_path, [("/docs/inner.txt", _kuri("i"), 3)],
                  lambda: _mk(lambda l: _add(l, "/docs", "d")))


def test_type_conflict_ancestor_became_leaf(tmp_path):
    _assert_equiv(tmp_path, [("/docs", _kuri("d"), 3)],
                  lambda: _mk(lambda l: _add(l, "/docs/inner.txt", "i")))


def test_delete_last_leaf_then_add_at_freed_folder_path(tmp_path):
    # emptying /photos frees the path → adding a leaf AT /photos is legal (NOT a folder conflict)
    _assert_equiv(tmp_path, [("/photos/only.jpg", _kuri("o"), 3), ("/keep.txt", _kuri("k"), 3)],
                  lambda: _mk(lambda l: (_del(l, "/photos/only.jpg", expected=_kuri("o")),
                                         _add(l, "/photos", "p"))))


def test_folder_partially_emptied_still_conflicts(tmp_path):
    # /photos keeps b.jpg → still a folder → adding a leaf AT /photos must conflict
    _assert_equiv(tmp_path, [("/photos/a.jpg", _kuri("a"), 3), ("/photos/b.jpg", _kuri("b"), 3)],
                  lambda: _mk(lambda l: (_del(l, "/photos/a.jpg", expected=_kuri("a")),
                                         _add(l, "/photos", "p"))))


def test_occ_stale_base_dropped(tmp_path):
    # the leaf moved on the base → the base_kuri-conditioned update is stale → rejected
    _assert_equiv(tmp_path, [("/e.txt", _kuri("now"), 3)],
                  lambda: _mk(lambda l: _add(l, "/e.txt", "upd", base_kuri=_kuri("old"))), occ=True)


def test_occ_base_matches_applies(tmp_path):
    _assert_equiv(tmp_path, [("/e.txt", _kuri("cur"), 3)],
                  lambda: _mk(lambda l: _add(l, "/e.txt", "upd", base_kuri=_kuri("cur"))), occ=True)


def test_add_then_delete_coalesces(tmp_path):
    _assert_equiv(tmp_path, [("/keep.txt", _kuri("k"), 3)],
                  lambda: _mk(lambda l: (_add(l, "/tmp.txt", "t"), _del(l, "/tmp.txt"))))


def test_deep_sibling_preserved(tmp_path):
    _assert_equiv(tmp_path,
                  [("/a/b/c/d.txt", _kuri("d"), 3), ("/a/b/e.txt", _kuri("e"), 3), ("/other.txt", _kuri("o"), 3)],
                  lambda: _mk(lambda l: _add(l, "/a/b/c/d.txt", "d2", size=7)))


def _mk(fn):
    log = ActionLog()
    fn(log)
    return log


# ---------------------------------------------------------------- randomized fuzzer

_SHARDS = ["/photos", "/docs", "/a/b", "/a/c", "/notes", "/events/e/checkins/f2", "/events/e/checkins/a3"]


def _random_base(rng):
    """A well-formed base: distinct leaf paths, none a strict prefix-folder of another leaf."""
    n = rng.randint(2, 12)
    leaves = {}
    for _ in range(n):
        folder = rng.choice(_SHARDS)
        name = f"{rng.choice('xyzpq')}{rng.randint(0, 40)}.dat"
        path = f"{folder}/{name}"
        leaves[path] = (path, _kuri(f"L{rng.randint(0, 999)}"), rng.choice([0, rng.randint(1, 5000)]))
    return list(leaves.values())


def _random_log(rng, base):
    """A random well-formed action log against `base` (adds/replaces/removes/new-shard, incl. some OCC)."""
    log = ActionLog()
    base_paths = [p for (p, _k, _s) in base]
    ops = rng.randint(1, 6)
    for _ in range(ops):
        r = rng.random()
        if r < 0.45 and base_paths:                       # replace an existing leaf
            p = rng.choice(base_paths)
            bk = ""
            if rng.random() < 0.3:                        # some OCC-conditioned updates
                cur = next(k for (pp, k, _s) in base if pp == p)
                bk = cur if rng.random() < 0.5 else _kuri("stale")   # half match, half stale
            _add(log, p, f"r{rng.randint(0, 999)}", size=rng.randint(0, 5000), base_kuri=bk)
        elif r < 0.7:                                     # add into a (maybe new) shard
            folder = rng.choice(_SHARDS)
            p = f"{folder}/n{rng.randint(0, 999)}.dat"
            _add(log, p, f"n{rng.randint(0, 999)}", size=rng.randint(0, 5000))
        elif base_paths:                                  # remove an existing leaf (pinned)
            p = rng.choice(base_paths)
            cur = next(k for (pp, k, _s) in base if pp == p)
            _del(log, p, expected=cur if rng.random() < 0.8 else "")
    return log


@pytest.mark.parametrize("seed", range(200))
def test_replay_delta_matches_replay_fuzz(tmp_path, seed):
    rng = random.Random(seed)
    base = _random_base(rng)
    _assert_equiv(tmp_path, base, lambda: _random_log(rng, base), occ=True)


# --- the delta's writes are authorized as one batch, and durable before `apply_delta` returns -------

class _RecordingBackend(LocalDirBackend):
    """A gateway-shaped backend: `prefetch_write` authorizes a batch, and each `write` records whether its
    kuri had been authorized BEFORE the PUT — the only order in which a batch saves a round trip."""

    def __init__(self, root):
        super().__init__(root)
        self.prefetch_calls: list = []
        self.authorized: set = set()
        self.unauthorized_writes: list = []
        self.writes: list = []

    def prefetch_write(self, kuris):
        batch = list(kuris)
        self.prefetch_calls.append(batch)
        self.authorized.update(batch)
        return len(batch)

    def write(self, kuri, data):
        self.writes.append(kuri)
        if kuri not in self.authorized:
            self.unauthorized_writes.append(kuri)
        super().write(kuri, data)


def test_apply_delta_AUTHORIZES_ITS_WRITES_AS_ONE_BATCH_AND_LANDS_THEM_BEFORE_RETURNING(tmp_path):
    """**MEASURED: 11 single `/authorize-write` calls and 11 sequential PUTs for one two-action commit**,
    because `cascade_delta` put each rebuilt folder the moment it computed it. Now the delta buffers them
    (`DeferredWrites`), authorizes every kuri in ONE `prefetch_write`, and writes them together.

    Three things, each of which a broken version fails on its own: exactly ONE batch; every PUT was
    authorized BEFORE it was made (a batch sent after the writes saves nothing); and every folder the new
    root references is in the REAL store when `apply_delta` returns — push-before-anchor, since the
    caller anchors next. The root must also match the same delta run over a plain store."""
    base_leaves = [("/a/b/c/one.txt", _kuri("1"), 3), ("/x/y/two.txt", _kuri("2"), 4)]
    plain_store = _store(tmp_path / "plain")
    _book, plain_root = _base_book(plain_store, base_leaves)
    rec = _RecordingBackend(str(tmp_path / "rec"))
    rec_store = ContentStore(rec)
    _book2, rec_root = _base_book(rec_store, base_leaves)
    assert rec_root == plain_root

    add = [("/a/b/c/three.txt", _kuri("3"), YT, 5), ("/x/y/z/four.txt", _kuri("4"), YT, 6)]
    rec.prefetch_calls.clear(); rec.writes.clear(); rec.unauthorized_writes.clear(); rec.authorized.clear()
    view = DeltaAnchorView(rec_store, rec_root, channel_id=7, book_uuid="BK")
    result = view.apply_delta(add, [])

    assert len(rec.prefetch_calls) == 1, f"{len(rec.prefetch_calls)} write authorizations for one delta"
    assert rec.writes, "the delta wrote nothing — the fixture is void"
    assert rec.unauthorized_writes == [], (
        f"{len(rec.unauthorized_writes)} PUT(s) were made before their authorization — the batch saved nothing")
    for path, kuri in result.folder_kuris.items():
        assert rec.exists(kuri), f"{path} ({kuri}) is referenced by the new root but not durable yet"

    plain = DeltaAnchorView(plain_store, plain_root, channel_id=7, book_uuid="BK")
    assert plain.apply_delta(add, []).root_kuri == result.root_kuri, "batching changed the root"


def test_a_FAILED_deep_write_leaves_NO_ANCESTOR_stored(tmp_path):
    """**THE #724 GATE'S FINDING.** A folder present in the store is read as proof its subtree is present
    — `replicate.sync_tree` skips it and everything below, the replicator treats a present root as a
    complete tree. `cascade_delta` wrote deepest-first, so a failure never left a parent without its
    child; a first version of the batched flush wrote from a thread pool in no order and could.

    So: fail the write of the DEEPEST rebuilt folder, and require that none of its ancestors was stored.
    Written root-first (the mutant that survived the first round of tests), the ancestors land before
    the failure and this fails."""
    base_leaves = [("/a/b/c/one.txt", _kuri("1"), 3), ("/x/y/two.txt", _kuri("2"), 4)]
    add = [("/a/b/c/three.txt", _kuri("3"), YT, 5), ("/x/y/z/four.txt", _kuri("4"), YT, 6)]

    plain_store = _store(tmp_path / "plain")
    _b, plain_root = _base_book(plain_store, base_leaves)
    planned = DeltaAnchorView(plain_store, plain_root, channel_id=7, book_uuid="BK").apply_delta(add, [])
    deepest = planned.folder_kuris["/a/b/c"]
    ancestors = {p: planned.folder_kuris[p] for p in ("/a/b", "/a", "/")}

    class FailsDeepest(_RecordingBackend):
        def write(self, kuri, data):
            if kuri == deepest:
                raise OSError("the bucket refused this PUT")
            super().write(kuri, data)

    rec = FailsDeepest(str(tmp_path / "rec"))
    rec_store = ContentStore(rec)
    _b2, root = _base_book(rec_store, base_leaves)
    assert root == plain_root
    with pytest.raises(OSError):
        DeltaAnchorView(rec_store, root, channel_id=7, book_uuid="BK").apply_delta(add, [])
    stored = {p for p, k in ancestors.items() if rec.exists(k)}
    assert not stored, f"{sorted(stored)} stored without their child /a/b/c — a sync would skip it forever"


def test_a_FAILED_write_MID_LEVEL_over_the_ORDERED_route_leaves_NO_ANCESTOR_stored(tmp_path):
    """**#724 OVER `put-levels` (part 11).** The whole flush is one ordered request now, so the order is the
    media server's to keep within it and the client's across what comes back. Fail the deepest rebuilt
    folder (`/a/b/c`) on every route — ordered, bulk and per object — while its level-mate `/x/y/z` lands:
    the flush must raise, `/x/y/z` is stored, and not one ancestor of `/a/b/c` is. A client that sent every
    level to the UNORDERED `put`, or resumed past the failed level, stores ancestors and fails this."""
    from content.gateway_backend import HttpGatewayBackend
    from content.store import blake3_kuri
    from test_gateway_backend import BOOK, MEDIA, PutGateway, _write_mint, const_mint

    base_leaves = [("/a/b/c/one.txt", _kuri("1"), 3), ("/x/y/two.txt", _kuri("2"), 4)]
    add = [("/a/b/c/three.txt", _kuri("3"), YT, 5), ("/x/y/z/four.txt", _kuri("4"), YT, 6)]
    plain_store = _store(tmp_path / "plain")
    _b, plain_root = _base_book(plain_store, base_leaves)
    planned = DeltaAnchorView(plain_store, plain_root, channel_id=7, book_uuid="BK").apply_delta(add, [])
    deepest, sibling = planned.folder_kuris["/a/b/c"], planned.folder_kuris["/x/y/z"]
    ancestors = {p: planned.folder_kuris[p] for p in ("/a/b", "/a", "/")}

    class FailsDeepest(PutGateway):
        def post(self, url, data, headers):
            if url.endswith("/objects") and blake3_kuri(bytes(data)) == deepest:
                raise OSError("the bucket refused this PUT")
            return super().post(url, data, headers)

    gw = FailsDeepest()
    store = ContentStore(HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post,
                                            book_write_mint=_write_mint()))
    _b2, root = _base_book(store, base_leaves)
    assert root == plain_root
    gw.fail = {deepest}
    with pytest.raises(OSError):
        DeltaAnchorView(store, root, channel_id=7, book_uuid="BK").apply_delta(add, [])
    assert gw.levels_requests, "the flush never used the ordered route — the fixture is void"
    first = gw.levels_requests[0]
    assert deepest in first[0] and sibling in first[0] and len(first) > 1, first
    assert sibling in gw.blobs, "the failed folder's level-mate did not land"
    stored = {p for p, k in ancestors.items() if k in gw.blobs}
    assert not stored, f"{sorted(stored)} stored without their child /a/b/c — a sync would skip it forever"


# --- prefetch_touched: one read authorization per LEVEL, and the delta then reads nothing ------------

class _ReadRecording(LocalDirBackend):
    """A gateway-shaped reader: `prefetch` authorizes a batch; each `read` records whether its kuri was
    authorized first — the only order in which a batch saves a round trip."""

    def __init__(self, root):
        super().__init__(root)
        self.prefetch_calls: list = []
        self.authorized: set = set()
        self.reads: list = []
        self.unauthorized_reads: list = []

    def prefetch(self, kuris):
        batch = list(kuris)
        self.prefetch_calls.append(batch)
        self.authorized.update(batch)
        return len(batch)

    def read(self, kuri):
        self.reads.append(kuri)
        if kuri not in self.authorized:
            self.unauthorized_reads.append(kuri)
        return super().read(kuri)

    def reset(self):
        self.prefetch_calls, self.reads, self.unauthorized_reads = [], [], []
        self.authorized = set()


def _two_deep_paths(tmp_path):
    base_leaves = [("/a/b/c/one.txt", _kuri("1"), 3), ("/x/y/z/two.txt", _kuri("2"), 4)]
    log = ActionLog()
    _add(log, "/a/b/c/three.txt", "3")
    _add(log, "/x/y/z/four.txt", "4")
    rec = _ReadRecording(str(tmp_path / "rec"))
    store = ContentStore(rec)
    _b, root = _base_book(store, base_leaves)
    return rec, store, root, log


def test_prefetch_touched_AUTHORIZES_A_LEVEL_AT_A_TIME_and_the_delta_then_reads_nothing(tmp_path):
    """**MEASURED: 23 single `/authorize-request` calls in one two-action commit**, each paired with its
    GET, because `classify` reads one folder at a time and so can never name the next in advance.

    Each assertion alone passes a broken version: one prefetch PER LEVEL (4 here: `/`, then `/a`+`/x`,
    then `/a/b`+`/x/y`, then `/a/b/c`+`/x/y/z`) and so fewer than the reads; every read authorized
    BEFORE it was made; and replay + cascade then read NOTHING, because the walk filled the cache they
    share. The root must match the same delta with no prefetch at all."""
    rec, store, root, log = _two_deep_paths(tmp_path)
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    n = view.prefetch_touched([a.path for a in log.actions])

    assert n == 7, f"read {n} folders; the two chains touch exactly 7 (/, /a, /a/b, /a/b/c, /x, /x/y, /x/y/z)"
    assert len(rec.prefetch_calls) == 4, f"{len(rec.prefetch_calls)} authorizations for 4 levels"
    assert rec.unauthorized_reads == [], f"{len(rec.unauthorized_reads)} read(s) made before authorization"

    reads_before = len(rec.reads)
    plan = replay_delta(log, view)
    result = view.apply_delta(plan["add"], plan["remove"])
    assert len(rec.reads) == reads_before, (
        f"replay + cascade read {len(rec.reads) - reads_before} more object(s) — the walk did not fill the cache")

    rec2, store2, root2, log2 = _two_deep_paths(tmp_path / "plain")
    plain = DeltaAnchorView(store2, root2, channel_id=7, book_uuid="BK")
    plan2 = replay_delta(log2, plain)
    assert plain.apply_delta(plan2["add"], plan2["remove"]).root_kuri == result.root_kuri


class _BatchRecording(_ReadRecording):
    """A gateway that can serve a whole LEVEL in one request (a book grant over a media server holding the
    bytes). `serve` decides which kuris a batch returns, so a partial or refused batch can be driven."""

    def __init__(self, root, serve=lambda kuris: kuris, fail=False):
        super().__init__(root)
        self.batch_calls: list = []
        self._serve, self._fail = serve, fail

    def read_batch(self, kuris):
        asked = list(kuris)
        self.batch_calls.append(asked)
        if self._fail:
            raise ConnectionError("the batch route is down")
        return {k: LocalDirBackend.read(self, k) for k in self._serve(asked)}

    def reset(self):
        super().reset()
        self.batch_calls = []


def _two_deep_batch(tmp_path, **kw):
    base_leaves = [("/a/b/c/one.txt", _kuri("1"), 3), ("/x/y/z/two.txt", _kuri("2"), 4)]
    log = ActionLog()
    _add(log, "/a/b/c/three.txt", "3")
    _add(log, "/x/y/z/four.txt", "4")
    rec = _BatchRecording(str(tmp_path / "rec"), **kw)
    store = ContentStore(rec)
    _b, root = _base_book(store, base_leaves)
    return rec, store, root, log


def test_prefetch_touched_reads_each_LEVEL_IN_ONE_BATCH_and_authorizes_nothing(tmp_path):
    """**THE MEASURED WASTE.** On the OAR lane a two-person mixed window paid 14 `/authorize-batch` calls
    (19.4 s) minting per-object grants that no read used — a read takes the book grant first. Where the
    store can serve a level in one request, the walk must ask for exactly that and authorize NOTHING,
    and replay + cascade must still read nothing more."""
    rec, store, root, log = _two_deep_batch(tmp_path)
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    assert view.prefetch_touched([a.path for a in log.actions]) == 7

    assert len(rec.batch_calls) == 4, f"{len(rec.batch_calls)} batch requests for 4 levels"
    assert rec.prefetch_calls == [], f"authorized {rec.prefetch_calls} although the batch served every folder"
    assert rec.reads == [], f"{len(rec.reads)} single read(s) of folders the batch already returned"

    plan = replay_delta(log, view)
    result = view.apply_delta(plan["add"], plan["remove"])
    assert rec.reads == [], "replay + cascade read again what the walk had"

    rec2, store2, root2, log2 = _two_deep_paths(tmp_path / "plain")
    plain = DeltaAnchorView(store2, root2, channel_id=7, book_uuid="BK")
    plan2 = replay_delta(log2, plain)
    assert plain.apply_delta(plan2["add"], plan2["remove"]).root_kuri == result.root_kuri


def test_a_PARTIAL_batch_authorizes_and_reads_ONLY_what_it_did_not_serve(tmp_path):
    """A media server that holds some objects and not others: the rest take the per-object path, and only
    the rest — authorized first, then read."""
    rec, store, root, log = _two_deep_batch(tmp_path, serve=lambda ks: ks[:1])
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    view.prefetch_touched([a.path for a in log.actions])
    served = {ks[0] for ks in rec.batch_calls}
    unserved = {k for ks in rec.batch_calls for k in ks[1:]}
    assert {k for ks in rec.prefetch_calls for k in ks} == unserved, "authorized the wrong set"
    assert set(rec.reads) == unserved and not (set(rec.reads) & served)
    assert rec.unauthorized_reads == []


def test_a_FAILING_batch_falls_back_to_the_per_level_authorization(tmp_path):
    """No book grant, a media server without the bytes, a route that is down: exactly the #725 path."""
    rec, store, root, log = _two_deep_batch(tmp_path, fail=True)
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    assert view.prefetch_touched([a.path for a in log.actions]) == 7
    assert len(rec.prefetch_calls) == 4 and rec.unauthorized_reads == []


def test_prefetch_touched_stops_where_replay_would_and_reads_nothing_off_the_paths(tmp_path):
    """It reads exactly the folders `classify` would: a missing segment ends that chain (a new shard is
    replay's business), and a folder that is not on any touched path is never read."""
    base_leaves = [("/a/b/one.txt", _kuri("1"), 3), ("/elsewhere/deep/x.txt", _kuri("2"), 4)]
    rec = _ReadRecording(str(tmp_path / "rec"))
    store = ContentStore(rec)
    _b, root = _base_book(store, base_leaves)
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    assert view.prefetch_touched(["/a/b/new/shard/leaf.txt"]) == 3, "expected /, /a, /a/b — then absent"
    elsewhere = navigate.resolve(store, root, "/elsewhere")
    assert elsewhere not in rec.reads, "a folder on no touched path was read"


def test_prefetch_touched_never_reads_a_folder_AT_an_action_path(tmp_path):
    """"Reads exactly what `classify` would" (the #725 gate: walking the full path survived the tests). An
    action's path names a LEAF; the walk reads that leaf's PARENT chain. If a folder happens to sit at the
    action path itself — a collision replay will refuse — `classify` never reads it, and neither may this."""
    base_leaves = [("/a/b/under/x.txt", _kuri("1"), 3)]
    rec = _ReadRecording(str(tmp_path / "rec"))
    store = ContentStore(rec)
    _b, root = _base_book(store, base_leaves)
    folder_at_path = navigate.resolve(store, root, "/a/b/under")
    rec.reset()
    view = DeltaAnchorView(store, root, channel_id=7, book_uuid="BK")
    view.prefetch_touched(["/a/b/under"])                 # an action AT a path that holds a folder
    assert folder_at_path not in rec.reads, "the walk read the folder at the action path itself"
    assert len(rec.reads) == 3, f"expected /, /a, /a/b — read {len(rec.reads)}"
