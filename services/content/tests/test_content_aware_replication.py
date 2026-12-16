"""B1: replication/migration must copy the SEALED CONTENT BLOBS, not just the tree — the 530 MB → 23 KB
trap from the cloud run. In the ingest model a leaf's bytes hang off `source.ypath` (a string), not a Merkle
child, so a structure-only walk silently drops the media. Plus the streaming sync's resume frontier + the
replication-project JSON (resumable + status), which must never materialize the whole tree."""
import json

from content.leaf import build_document_leaf
from content.migrate import safe_migrate
from content.replicate import manifest, replicate, sync_tree
from content.replication_project import ReplicationProject
from content.store import ContentStore, LocalDirBackend
from content.tree import Entry, build_list_yobj, canonical_json

BK = "BK"
VIDEO = b"\x00sealed video bytes\x00" * 5000   # the big blob the structure walk used to miss


def _book_with_a_video(tmp_path):
    """A minimal real book: root folder → one leaf yObj → its content blob (the 'video'). Returns
    (store, root_kuri, content_kuri, leaf_kuri)."""
    store = ContentStore(LocalDirBackend(tmp_path))
    content_kuri = store.put(VIDEO)                                  # the sealed media, addressed separately
    leaf = build_document_leaf(BK, content_kuri, mime_type="video/mp4", native_path="/clip.mp4")
    leaf_kuri = store.put(canonical_json(leaf).encode("utf-8"))
    root = build_list_yobj("/", [Entry(name="clip.mp4", ytype="/ytypes/document/", yobj="/clip.mp4",
                                       kuri=leaf_kuri, label="/clip.mp4")])
    root_kuri = store.put(canonical_json(root).encode("utf-8"))
    return store, root_kuri, content_kuri, leaf_kuri


# ---- the core bug: the blob must be copied ----
def test_structure_only_walk_misses_the_blob(tmp_path):
    src, root, content_kuri, _ = _book_with_a_video(tmp_path / "src")
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    sync_tree(src, dest, root)                                       # NO home_book_uuid -> structure only
    assert not dest.has(content_kuri)                                # the 530MB→23KB trap, reproduced


def test_content_aware_walk_copies_the_blob(tmp_path):
    src, root, content_kuri, leaf_kuri = _book_with_a_video(tmp_path / "src")
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    rep = sync_tree(src, dest, root, home_book_uuid=BK)
    assert dest.has(content_kuri) and dest.has(leaf_kuri) and dest.has(root)   # blob + leaf + folder
    assert dest.get(content_kuri) == VIDEO
    assert rep.blobs == 1 and rep.leaves == 1 and rep.folders == 1 and rep.bytes == len(VIDEO)


def test_manifest_fold_is_membership_identical(tmp_path):
    """The single-walk native-blob fold must return the EXACT same kuri set as the old two-pass
    (tree_closure ∪ arikuris ∪ _native_blobs(all)) — for structure-only AND with arikuris, including an
    arikuri the walk never visits (whose native blob must still be found via the residue pass)."""
    from content.replicate import _native_blobs, tree_closure
    src, root, content_kuri, leaf_kuri = _book_with_a_video(tmp_path / "src")
    extra = src.put(b"a sealed blob reachable ONLY as an explicit arikuri, not via the tree")
    arikuris = [leaf_kuri, extra, content_kuri]        # a structural leaf, an un-walked blob, the media

    def reference(*, root_kuri=None, arik=None):       # the old behaviour, computed independently
        allk = set(tree_closure(src, root_kuri)) if root_kuri else set()
        if arik:
            allk |= set(arik)
        return allk | _native_blobs(src, allk, BK)

    assert manifest(src, root_kuri=root, home_book_uuid=BK) == reference(root_kuri=root)
    assert (manifest(src, root_kuri=root, arikuris=arikuris, home_book_uuid=BK)
            == reference(root_kuri=root, arik=arikuris))


def test_replicate_completeness_is_content_aware(tmp_path):
    src, root, content_kuri, _ = _book_with_a_video(tmp_path / "src")
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    # structure-only manifest excludes the blob (a false 'complete'); content-aware includes it
    assert content_kuri not in manifest(src, root_kuri=root)
    assert content_kuri in manifest(src, root_kuri=root, home_book_uuid=BK)
    rep = replicate(src, dest, root_kuri=root, home_book_uuid=BK)
    assert rep.complete and dest.has(content_kuri)                   # missing==[] now means CONTENT complete


def test_safe_migrate_is_content_aware_and_moves_the_blob(tmp_path):
    src, root, content_kuri, _ = _book_with_a_video(tmp_path / "src")
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    report = safe_migrate(src, dest, root_kuri=root, home_book_uuid=BK)
    assert report.done and dest.has(content_kuri) and dest.get(content_kuri) == VIDEO
    assert not src.has(content_kuri)                                 # moved (deleted from source) — not orphaned


# ---- resume frontier: skip recorded tips without reading; never hold the leaf set ----
def test_sync_skips_recorded_subtree_tips(tmp_path):
    src, root, content_kuri, _ = _book_with_a_video(tmp_path / "src")
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    tips = []
    sync_tree(src, dest, root, home_book_uuid=BK, on_subtree_done=tips.append)
    assert root in tips                                              # the root folder completed -> a tip
    dest2 = ContentStore(LocalDirBackend(tmp_path / "dest2"))
    rep = sync_tree(src, dest2, root, home_book_uuid=BK, done_subtrees={root})
    assert rep.pruned == 1 and rep.copied == 0                       # the tip pruned WITHOUT reading -> nothing copied
    assert not dest2.has(content_kuri)                               # (proves it short-circuited at the tip)


# ---- the replication-project JSON: resumable + status ----
def test_project_replicates_and_tracks_status(tmp_path):
    src, root, content_kuri, _ = _book_with_a_video(tmp_path / "src")
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    pj = tmp_path / "proj.json"
    proj = ReplicationProject.open(str(pj), book_uuid=BK, root_kuri=root, home_book_uuid=BK,
                                   dest="gs://test-bucket")
    rep = proj.run(src, dest, path=str(pj))
    assert dest.has(content_kuri) and rep.blobs == 1   # a clean streaming finish == content-complete
    saved = json.loads(pj.read_text())
    assert saved["done"] is True
    assert saved["progress"]["blobs"] == 1 and saved["progress"]["bytes"] == len(VIDEO)
    assert root in saved["done_tips"]                                # the frontier persisted (O(folders))


def test_the_project_copy_runs_the_worker_pool(tmp_path, monkeypatch):
    """THE CLONE PATH. `KilaiLocal.clone` → `Stack.replicate_book` → this project is what copies a codebook
    down from the media gateway (~935 blobs in an hour, one round trip at a time, before this). It must
    take `sync_tree`'s parallel default — and the resume frontier must survive it, since the tips are what
    a re-run prunes against."""
    from content import replicate as R
    from content.replicate import DEFAULT_SYNC_CONCURRENCY
    seen = []
    real = R._sync_tree_parallel
    monkeypatch.setattr(R, "_sync_tree_parallel",
                        lambda *a, concurrency, **k: (seen.append(concurrency),
                                                      real(*a, concurrency=concurrency, **k))[1])
    src, root, content_kuri, _ = _book_with_a_video(tmp_path / "src")
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    pj = tmp_path / "proj.json"

    rep = ReplicationProject.open(str(pj), book_uuid=BK, root_kuri=root, home_book_uuid=BK,
                                  dest="d").run(src, dest, path=str(pj))

    assert seen == [DEFAULT_SYNC_CONCURRENCY] and DEFAULT_SYNC_CONCURRENCY > 1
    assert dest.has(content_kuri) and rep.blobs == 1                 # the sealed bytes still crossed
    assert root in json.loads(pj.read_text())["done_tips"]           # the frontier still persisted


def test_project_resumes_from_the_persisted_frontier(tmp_path):
    src, root, content_kuri, _ = _book_with_a_video(tmp_path / "src")
    dest = ContentStore(LocalDirBackend(tmp_path / "dest"))
    pj = tmp_path / "proj.json"
    ReplicationProject.open(str(pj), book_uuid=BK, root_kuri=root, home_book_uuid=BK,
                            dest="d").run(src, dest, path=str(pj))
    # a fresh process re-opens the SAME project file and re-runs — everything is pruned (idempotent resume)
    resumed = ReplicationProject.open(str(pj), book_uuid=BK, root_kuri=root, home_book_uuid=BK, dest="d")
    assert root in resumed.done_tips                                 # loaded the frontier from disk
    rep = resumed.run(src, dest, path=str(pj))
    assert rep.copied == 0 and rep.pruned >= 1                       # nothing re-copied
