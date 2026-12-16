"""Stage 3 — watcher refresh instrumentation (ops/watch-channels.py): `_IndexRefresher._refresh_checked`
records a per-channel stat row whose OUTCOME maps onto its existing branches (ok / alarmed on
`RefreshIntegrityError` / transient on a generic Exception / diverged), and `sweep` records the one
sweep-pass row. The stat write is BEST-EFFORT — a failing `record_refresh_stat` never breaks the refresh
discipline. Driven through the same real-store + sqlite wiring the integrity suite uses (minus the chain),
loading the hyphenated ops script via importlib as in `test_watch_channels_integrity.py`."""
import importlib.util
import os
import sys

_REPO = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(_REPO, "ops"))            # _content_plane_gcs — ops/ is the daemon's cwd

from _content_plane_gcs import store_for_book  # noqa: E402
from content.cascade import Leaf, cascade  # noqa: E402


def _load_watch_channels():
    spec = importlib.util.spec_from_file_location(
        "ops_watch_channels_metrics", os.path.join(_REPO, "ops", "watch-channels.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wc = _load_watch_channels()

BOOK = "bk-metrics"
CID = 7


class _FakeBook:
    def book_uuid_of(self, cid):
        return BOOK

    def channel_custodian_of(self, cid):
        return None

    # sweep reads these; one in-scope book anchored at a moved root
    def channel_roots_snapshot(self):
        return {CID: {"root": self._root, "custodian": None}}

    def books_snapshot(self):
        return {BOOK: CID}


def _refresher(tmp_path):
    store_ref = str(tmp_path / "store")
    book = _FakeBook()
    scope = wc._ChannelScope(book, [])                    # unscoped — everything is in purview
    return (wc._IndexRefresher(book, str(tmp_path / "index.db"), store_ref, scope),
            store_for_book(store_ref, BOOK), book)


def _root(store, files: dict) -> str:
    leaves = [Leaf(path=p, kuri=store.put(data), size=len(data)) for p, data in sorted(files.items())]
    return cascade(leaves, store).root_kuri


def test_refresh_stat_ok_outcome(tmp_path):
    refresher, store, _book = _refresher(tmp_path)
    root = _root(store, {"/a.txt": b"one"})
    assert refresher._refresh_checked(CID, BOOK, root) is not None
    stats = refresher._repo.refresh_stats()
    assert len(stats) == 1
    s = stats[0]
    assert s["channel_id"] == CID and s["book_uuid"] == BOOK
    assert s["last_outcome"] == "ok"
    assert s["refresh_count"] == 1
    assert s["last_refresh_duration_s"] >= 0.0
    assert s["last_paths_changed"] is not None            # a landed reconcile carries a paths count


def test_refresh_stat_alarmed_outcome(tmp_path):
    refresher, store, _book = _refresher(tmp_path)
    base = _root(store, {"/a.txt": b"one"})
    refresher._refresh_checked(CID, BOOK, base)           # land the base first

    lost = store.put(b"two")
    to_root = _root(store, {"/a.txt": b"one", "/b.txt": b"two"})
    store.delete(lost)                                    # the anchor lands, the bytes don't
    assert refresher._refresh_checked(CID, BOOK, to_root) is None
    assert refresher._repo.refresh_stats()[0]["last_outcome"] == "alarmed"


def test_refresh_stat_transient_outcome(tmp_path, monkeypatch):
    refresher, store, _book = _refresher(tmp_path)
    root = _root(store, {"/a.txt": b"one"})

    def _blip(cid, book_uuid, r, block_number=None):
        raise RuntimeError("rpc blip")

    monkeypatch.setattr(refresher, "_refresh_book", _blip)
    assert refresher._refresh_checked(CID, BOOK, root) is None
    assert refresher._repo.refresh_stats()[0]["last_outcome"] == "transient"


def test_refresh_stat_diverged_outcome(tmp_path, monkeypatch):
    refresher, store, _book = _refresher(tmp_path)
    root = _root(store, {"/a.txt": b"one"})
    # short-circuit the reconcile to the divergence case (chain-wins rebuild + quarantined tail)
    monkeypatch.setattr(refresher, "_refresh_book",
                        lambda cid, b, r, block_number=None: {"case": "diverged", "quarantined": 2})
    out = refresher._refresh_checked(CID, BOOK, root)
    assert out is not None and out["case"] == "diverged"
    assert refresher._repo.refresh_stats()[0]["last_outcome"] == "diverged"


def test_stat_write_failure_does_not_break_refresh(tmp_path, monkeypatch):
    refresher, store, _book = _refresher(tmp_path)
    root = _root(store, {"/a.txt": b"one"})

    def _boom(*a, **k):
        raise RuntimeError("stat db exploded")

    monkeypatch.setattr(refresher._repo, "record_refresh_stat", _boom)
    out = refresher._refresh_checked(CID, BOOK, root)     # instrumentation blows up…
    assert out is not None and out.get("paths") is not None   # …but the refresh still lands
    assert refresher._repo.root_kuri(BOOK) == root


def test_sweep_records_the_sweep_row(tmp_path):
    refresher, store, book = _refresher(tmp_path)
    book._root = _root(store, {"/a.txt": b"one"})         # one in-scope book at a moved root
    moved = refresher.sweep(finalized_block=None)
    assert moved == 1
    s = refresher._repo.sweep_stat()
    assert s is not None
    assert s["books_refreshed"] == 1
    assert s["channels_scanned"] == 1
    assert s["last_sweep_duration_s"] >= 0.0


def test_sweep_stat_write_failure_does_not_break_sweep(tmp_path, monkeypatch):
    refresher, store, book = _refresher(tmp_path)
    book._root = _root(store, {"/a.txt": b"one"})
    monkeypatch.setattr(refresher._repo, "record_sweep_stat",
                        lambda **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert refresher.sweep(finalized_block=None) == 1     # the sweep still reconciles the mover
