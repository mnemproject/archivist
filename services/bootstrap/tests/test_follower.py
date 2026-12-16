"""F1: the follower loop — on a root change, sync the content delta from a source + refresh the lookup-path
index, skip-if-current (watermark). Composes with push (source = local store → sync is a no-op, the index
still refreshes)."""
from bootstrap.follower import Follower
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook
from index.repository import InMemoryRepository


class FakeMnembook:
    def add_arikuri(self, *a, **k):
        return type("R", (), {"is_success": True, "error_message": None})()


def _writer(tmp_path, key):
    """A writer node that files two docs → leaves a populated store + an anchored root."""
    store = ContentStore(LocalDirBackend(tmp_path / "w"))
    book = TreeBook(Archiver(store, FakeMnembook()), channel_id=1, book_uuid="BK")
    book.file("docs/a.txt", b"hello", key=key, signer="A")
    book.file("docs/b.txt", b"world", key=key, signer="A")
    return store, book.root_kuri


def _follower(store, repo):
    make_book = lambda b, cid: TreeBook(Archiver(store, FakeMnembook()), channel_id=cid,
                                        book_uuid=b, repository=repo)
    return make_book


def test_follower_syncs_then_refreshes_index_then_skips(tmp_path):
    key = generate_key()
    wstore, wroot = _writer(tmp_path, key)
    fstore = ContentStore(LocalDirBackend(tmp_path / "f"))     # the follower's SEPARATE store
    repo = InMemoryRepository()
    f = Follower(current_root_for=lambda cid: wroot, source_for=lambda b: wstore,
                 store_for=lambda b: fstore, repository=repo, make_book=_follower(fstore, repo))

    out = f.sync_once("BK", 1)
    assert not out.skipped and out.root == wroot and out.synced > 0
    assert fstore.has(wroot)                                   # content pulled
    assert repo.root_kuri("BK") == wroot                       # watermark advanced
    paths = repo.paths("BK")
    assert paths and all(repo.kuri_for("BK", p) for p in paths)  # index refreshed → every path resolves

    out2 = f.sync_once("BK", 1)                                # nothing changed → skip-if-current
    assert out2.skipped and out2.synced == 0


def test_follower_with_already_present_content_only_refreshes_index(tmp_path):
    """Composes with W2: the delta was pushed, so the content is already local — sync_tree copies 0, but
    the index still refreshes from the new root ('confirm + index', not 'fetch + index')."""
    key = generate_key()
    wstore, wroot = _writer(tmp_path, key)
    repo = InMemoryRepository()
    f = Follower(current_root_for=lambda cid: wroot, source_for=lambda b: wstore,
                 store_for=lambda b: wstore, repository=repo, make_book=_follower(wstore, repo))
    out = f.sync_once("BK", 1)
    assert not out.skipped and out.synced == 0                 # already present → nothing copied
    assert repo.root_kuri("BK") == wroot                       # but the projection refreshed


def _sync_spy(monkeypatch):
    """What the follower ASKS `sync_tree` for — an omitted argument records `"<omitted>"` and fails."""
    from bootstrap import follower as F
    seen = []
    real = F.sync_tree

    def _wrapped(*a, **kw):
        seen.append(kw["concurrency"] if "concurrency" in kw else "<omitted>")
        return real(*a, **kw)
    monkeypatch.setattr(F, "sync_tree", _wrapped)
    return seen


def test_a_first_follow_takes_the_parallel_default_and_a_delta_takes_the_serial_prune(tmp_path, monkeypatch):
    """The follower is delta-driven, so it decides per sync: nothing held yet → the full copy wants the
    worker pool; a book we already hold an earlier root of → the serial walk, whose subtree short-circuit
    prunes an unchanged subtree with ONE `has()` instead of re-planning the whole tree off the source."""
    key = generate_key()
    wstore, wroot = _writer(tmp_path, key)
    fstore = ContentStore(LocalDirBackend(tmp_path / "f"))
    repo = InMemoryRepository()
    roots = {"cur": wroot}
    f = Follower(current_root_for=lambda cid: roots["cur"], source_for=lambda b: wstore,
                 store_for=lambda b: fstore, repository=repo, make_book=_follower(fstore, repo))

    seen = _sync_spy(monkeypatch)
    assert f.sync_once("BK", 1).synced > 0                     # first follow: nothing to prune against
    assert seen == [None], f"a first follow must take the parallel default, got {seen}"

    book = TreeBook(Archiver(wstore, FakeMnembook()), channel_id=1, book_uuid="BK")
    book.load(wroot)
    book.file("docs/c.txt", b"a delta", key=key, signer="A")   # the source advances by one leaf
    roots["cur"] = book.root_kuri
    assert f.sync_once("BK", 1).synced > 0
    assert seen == [None, 1], f"an incremental follow must ask for the serial walk, got {seen}"


def test_follower_skips_when_no_root_on_chain(tmp_path):
    repo = InMemoryRepository()
    f = Follower(current_root_for=lambda cid: None, source_for=lambda b: None,
                 store_for=lambda b: None, repository=repo, make_book=lambda b, c: None)
    out = f.sync_once("BK", 1)
    assert out.skipped and out.root is None


def test_sync_all_isolates_a_failing_target(tmp_path):
    key = generate_key()
    wstore, wroot = _writer(tmp_path, key)
    fstore = ContentStore(LocalDirBackend(tmp_path / "f"))
    repo = InMemoryRepository()

    def current_root_for(cid):
        if cid == 99:
            raise RuntimeError("chain read failed")
        return wroot

    f = Follower(current_root_for=current_root_for, source_for=lambda b: wstore,
                 store_for=lambda b: fstore, repository=repo, make_book=_follower(fstore, repo))
    outs = f.sync_all([("BK", 1), ("BAD", 99)])
    assert not outs[0].skipped and outs[0].synced > 0
    assert outs[1].skipped and "error" in outs[1].reason       # the bad channel didn't stop the good one
