"""Replication of the blobs a SEALED record holds by address — the gap the #779 gate found.

A preservation-model upload files ONE record leaf; its `source.ypath` / `thumbnail.ypath` name blobs put
by content address (`KilaiLocal.put_blob`, and `put_stream`'s chunks + manifest). The record is sealed, so
those names sit inside ciphertext and a tree walk sees an opaque terminal: a replica got the record and
not its media. They ARE attested (`stage_record`'s `derivative_kuris` ride the anchor), so the chain's
arikuri set lists every one — and `sync_tree(arikuris=...)` copies what the replica lacks, before the
root, so the root-present watermark still means "everything attested is here".
"""
import io
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from test_kilai_window import CID, KEY, _origin, _shallow  # noqa: E402

from bootstrap.follower import Follower  # noqa: E402
from bootstrap.replicator import Replicator, SyncTarget  # noqa: E402
from content.leaf import build_document_leaf  # noqa: E402
from content.replicate import sync_tree  # noqa: E402
from content.store import ContentError, ContentStore, LocalDirBackend  # noqa: E402

T = "2026-10-01T10:00:00Z"
CHUNK = 4096


@pytest.fixture(scope="module")
def book(tmp_path_factory):
    """An origin book holding one `put_blob` record and one chunked (`put_stream`) record, pushed."""
    tmp = tmp_path_factory.mktemp("attested")
    origin_s, chain = _origin(tmp)
    kl = _shallow(tmp, origin_s, chain)
    single = kl.put_blob(b"single media blob" * 10)
    out = kl.put_stream(io.BytesIO(os.urandom(5 * CHUNK)), chunk_size=CHUNK)
    for p, k, d in (("/v/a.yobj", out["kuri"], out["derivative_kuris"]), ("/v/b.yobj", single, [single])):
        rec = build_document_leaf("BK", k, mime_type="video/mp4", label="v", description="d")
        kl.stage_record(p, json.dumps(rec).encode(), recorded_at=T, derivative_kuris=d)
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    root = chain.custodian_metadata[CID]
    media = [single, *out["derivative_kuris"]]           # the single blob, every chunk, the manifest
    assert len(media) == 7
    return {"tmp": tmp, "src": origin_s.book_store("BK"), "mnembook": origin_s.mnembook, "root": root,
            "media": media, "chunks": out["derivative_kuris"][:-1], "stack": origin_s, "chain": chain}


def _dest(book, name):
    return ContentStore(LocalDirBackend(str(book["tmp"] / name)))


def _arikuris(book):
    return book["mnembook"].list_arikuris(CID)


def test_the_media_kuris_are_attested(book):
    """The premise of the fix: every blob the sealed records name is on the chain."""
    assert set(book["media"]) <= set(_arikuris(book))


def test_a_tree_walk_alone_cannot_reach_a_sealed_records_media(book):
    """THE GAP, pinned as the control: without the attested set, the replica holds the root (and the
    sealed records) but none of the media, the chunks or the manifest."""
    dest = _dest(book, "control")
    sync_tree(book["src"], dest, book["root"], home_book_uuid="BK", concurrency=1)
    assert dest.has(book["root"])
    assert not any(dest.has(k) for k in book["media"])


@pytest.mark.parametrize("concurrency", [1, 4])
def test_sync_tree_copies_every_attested_blob(book, concurrency):
    dest = _dest(book, f"replica-{concurrency}")
    rep = sync_tree(book["src"], dest, book["root"], home_book_uuid="BK", concurrency=concurrency,
                    arikuris=_arikuris(book))
    assert dest.has(book["root"])
    assert [k for k in book["media"] if not dest.has(k)] == []
    assert rep.unavailable == ()
    for k in book["media"]:                               # byte-identical copies (integrity-checked read)
        assert dest.get(k) == book["src"].get(k)


def test_a_second_sync_copies_nothing(book):
    dest = _dest(book, "idem")
    first = sync_tree(book["src"], dest, book["root"], concurrency=1, arikuris=_arikuris(book))
    assert first.copied > 0
    again = sync_tree(book["src"], dest, book["root"], concurrency=1, arikuris=_arikuris(book))
    assert again.copied == 0 and again.bytes == 0


class _CountingStore(ContentStore):
    def __init__(self, backend):
        super().__init__(backend)
        self.puts = []

    def put(self, data):
        k = super().put(data)
        self.puts.append(k)
        return k


def test_a_replica_holding_some_blobs_gets_only_the_missing_ones(book):
    dest = _CountingStore(LocalDirBackend(str(book["tmp"] / "partial")))
    held = book["media"][:3]
    for k in held:
        dest.put(book["src"].get(k))
    sync_tree(book["src"], dest, book["root"], concurrency=1, arikuris=_arikuris(book))
    put_media = [k for k in dest.puts[len(held):] if k in book["media"]]
    assert sorted(put_media) == sorted(book["media"][3:])  # each missing one exactly once, none re-put
    assert all(dest.has(k) for k in book["media"])


def test_an_attested_kuri_the_source_lacks_is_reported_not_raised(book):
    dest = _dest(book, "unavail")
    ghost = book["src"].hasher(b"attested on the chain, never stored at the source")
    assert not book["src"].has(ghost)
    rep = sync_tree(book["src"], dest, book["root"], concurrency=1,
                    arikuris=[ghost, *_arikuris(book)])
    assert rep.unavailable == (ghost,)
    assert dest.has(book["root"]) and all(dest.has(k) for k in book["media"])


class _FailOn(ContentStore):
    def __init__(self, backend, bad):
        super().__init__(backend)
        self.bad = bad

    def put(self, data):
        k = super().put(data)
        if k == self.bad:
            raise ContentError("disk full")
        return k


def test_the_root_lands_only_after_every_attested_blob(book):
    """The watermark `Replicator` skips on: a sync that fails part-way through the attested pass must not
    leave the root at the destination, or the next cycle would skip a replica missing media."""
    dest = _FailOn(LocalDirBackend(str(book["tmp"] / "fail")), book["chunks"][2])
    with pytest.raises(ContentError):
        sync_tree(book["src"], dest, book["root"], concurrency=1, arikuris=_arikuris(book))
    assert not dest.has(book["root"])


def test_the_replicator_copies_attested_blobs(book):
    dest = _dest(book, "replicator")
    [out] = Replicator(book["mnembook"], [SyncTarget("BK", CID, book["src"], dest)]).sync_once()
    assert not out.skipped and out.root == book["root"]
    assert dest.has(book["root"]) and all(dest.has(k) for k in book["media"])
    [again] = Replicator(book["mnembook"], [SyncTarget("BK", CID, book["src"], dest)]).sync_once()
    assert again.skipped                                  # the watermark: root present => converged


def test_the_follower_copies_attested_blobs(book):
    from index.repository import InMemoryRepository

    dest = _dest(book, "follower")
    repo = InMemoryRepository()

    class _Book:
        def load(self, root):
            repo.set_root("BK", root) if hasattr(repo, "set_root") else None

    f = Follower(current_root_for=lambda cid: book["root"], source_for=lambda b: book["src"],
                 store_for=lambda b: dest, repository=repo, make_book=lambda b, cid: _Book(),
                 arikuris_for=book["mnembook"].list_arikuris)
    out = f.sync_once("BK", CID)
    assert not out.skipped and out.synced > 0
    assert dest.has(book["root"]) and all(dest.has(k) for k in book["media"])


# ---- round 2 (the #781 gate) -------------------------------------------------------------------------

import logging  # noqa: E402
import urllib.error  # noqa: E402

from content.cascade import Leaf, cascade  # noqa: E402


def _relay_like(book):
    """A REAL `RelayMnembook` — it inherits `list_arikuris`, which raises `ChainError` (it holds no node)
    — with only the root read stubbed, which the relay exposes over HTTP."""
    from mnembook.relay_client import RelayMnembook
    relay = RelayMnembook("http://relay.invalid", http_get=lambda u: {}, http_post=lambda u, b: {})
    relay.channel_custodian_metadata = lambda cid: book["root"]
    return relay


def test_a_relay_client_whose_listing_raises_still_replicates_the_tree(book, caplog):
    """Finding 1: a raising listing must degrade to the tree-only sync main ran — never skip the book."""
    from mnembook.client import ChainError
    relay = _relay_like(book)
    with pytest.raises(ChainError):
        relay.list_arikuris(CID)                          # the premise: the inherited read raises
    dest = _dest(book, "relay")
    with caplog.at_level(logging.WARNING):
        [out] = Replicator(relay, [SyncTarget("BK", CID, book["src"], dest)]).sync_once()
    assert not out.skipped and out.error is None
    assert dest.has(book["root"])                         # the tree replicated, as on main
    assert out.attested_error and "ChainError" in out.attested_error
    assert any("attested pass NOT run" in r.getMessage() and "BK" in r.getMessage() for r in caplog.records)


class _GatewayMiss(LocalDirBackend):
    """Misses the way `HttpGatewayBackend.read` does: urllib's HTTPError(404), which `ContentStore.get`
    deliberately propagates verbatim (it translates only FileNotFoundError/KeyError)."""

    def __init__(self, root, status=404):
        super().__init__(root)
        self.status = status

    def read(self, kuri):
        try:
            return super().read(kuri)
        except FileNotFoundError:
            raise urllib.error.HTTPError(f"https://media/{kuri}", self.status, "miss", {}, None) from None


def _gateway_src(book, status=404):
    return ContentStore(_GatewayMiss(str(book["src"].backend.root), status))


def _ghost(book, tag=b"ghost"):
    k = book["src"].hasher(b"attested on the chain, never stored at the source: " + tag)
    assert not book["src"].has(k)
    return k


def test_a_gateway_404_for_an_attested_kuri_is_unavailable_not_a_wedge(book, caplog):
    src = _gateway_src(book)
    ghost = _ghost(book)
    dest = _dest(book, "gw404")
    with caplog.at_level(logging.WARNING):
        rep = sync_tree(src, dest, book["root"], concurrency=1, arikuris=[ghost, *_arikuris(book)], book="BK")
    assert rep.unavailable == (ghost,)
    assert dest.has(book["root"]) and all(dest.has(k) for k in book["media"])
    assert any(ghost in r.getMessage() and "BK" in r.getMessage() and r.levelno == logging.WARNING
               for r in caplog.records)


def test_a_gateway_403_is_not_absence_and_still_raises(book):
    """Only 404/410 mean "no such object" — a permissions failure must stay loud."""
    src = _gateway_src(book, status=403)
    with pytest.raises(urllib.error.HTTPError):
        sync_tree(src, _dest(book, "gw403"), book["root"], concurrency=1, arikuris=[_ghost(book, b"403")])


class _CountingBackend(LocalDirBackend):
    def __init__(self, root):
        super().__init__(root)
        self.exists_calls: list = []
        self.presence_calls: list = []

    def exists(self, kuri):
        self.exists_calls.append(kuri)
        return super().exists(kuri)

    def prefetch_presence(self, kuris):
        kuris = list(kuris)
        self.presence_calls.append(kuris)
        return frozenset(k for k in kuris if LocalDirBackend.exists(self, k))


def test_malformed_and_path_traversal_arikuris_are_skipped_unread(book, caplog):
    """Findings 2 and 8: the arikuri set is untrusted chain input. A malformed entry used to make
    `dest.has()` raise (aborting the book); a path-shaped one reached `LocalDirBackend._path` and read
    as PRESENT via `/etc/hosts`. Both are skipped before any `has()`/`get()`."""
    bad = ["not-a-kuri", "x://../../../../../../etc/hosts", "blake3://NOTHEX", ""]
    backend = _CountingBackend(str(book["tmp"] / "malformed"))
    dest = ContentStore(backend)
    with caplog.at_level(logging.WARNING):
        rep = sync_tree(book["src"], dest, book["root"], concurrency=1, arikuris=[*bad, *_arikuris(book)])
    assert set(rep.invalid) == {"not-a-kuri", "x://../../../../../../etc/hosts", "blake3://NOTHEX"}
    assert not any(k in backend.exists_calls for k in bad)
    assert not any(k in c for c in backend.presence_calls for k in bad)
    assert dest.has(book["root"]) and all(dest.has(k) for k in book["media"])
    assert any("etc/hosts" in r.getMessage() for r in caplog.records)


def test_the_attested_presence_check_is_one_batched_negotiation(book):
    """Finding 7: pins `_negotiate(dest, attested)` — one `prefetch_presence` naming every attested kuri."""
    backend = _CountingBackend(str(book["tmp"] / "negotiate"))
    dest = ContentStore(backend)
    sync_tree(book["src"], dest, book["root"], concurrency=1, arikuris=_arikuris(book))
    assert len(backend.presence_calls) == 1
    assert set(book["media"]) <= set(backend.presence_calls[0])
    assert book["root"] not in backend.presence_calls[0]          # the root is walked last, not attested


def test_a_missing_child_of_an_attested_folder_is_named(tmp_path, caplog):
    """Finding 3: the report names the node actually missing, not the attested folder above it."""
    src = ContentStore(LocalDirBackend(str(tmp_path / "src")))
    elsewhere = ContentStore(LocalDirBackend(str(tmp_path / "elsewhere")))
    present = src.put(b"present leaf")
    gone = elsewhere.put(b"leaf the source never held")
    old_root = cascade([Leaf(path="/a/1.txt", kuri=present, ytype="/ytypes/document/", size=1),
                        Leaf(path="/b/2.txt", kuri=gone, ytype="/ytypes/document/", size=1)], src).root_kuri
    cur = cascade([Leaf(path="/a/1.txt", kuri=present, ytype="/ytypes/document/", size=1)], src).root_kuri
    dest = ContentStore(LocalDirBackend(str(tmp_path / "dest")))
    with caplog.at_level(logging.WARNING):
        rep = sync_tree(src, dest, cur, concurrency=1, arikuris=[old_root], book="BK")
    assert rep.unavailable == (gone,)
    assert not dest.has(old_root)                                 # never landed without its closure
    assert dest.has(cur)
    assert any(gone in r.getMessage() and old_root in r.getMessage() for r in caplog.records)


class _Loaded:
    def load(self, root):
        return None


def test_the_follower_and_replicator_carry_unavailable(book):
    from index.repository import InMemoryRepository
    ghost = _ghost(book, b"carry")
    dest = _dest(book, "carry-f")
    f = Follower(current_root_for=lambda cid: book["root"], source_for=lambda b: book["src"],
                 store_for=lambda b: dest, repository=InMemoryRepository(),
                 make_book=lambda b, c: _Loaded(), arikuris_for=lambda cid: [ghost, *_arikuris(book)])
    out = f.sync_once("BK", CID)
    assert out.unavailable == (ghost,) and out.attested_error == ""

    class _Chain:
        def channel_custodian_metadata(self, cid):
            return book["root"]

        def list_arikuris(self, cid):
            return [ghost, *_arikuris(book)]

    [rout] = Replicator(_Chain(), [SyncTarget("BK", CID, book["src"], _dest(book, "carry-r"))]).sync_once()
    assert rout.report.unavailable == (ghost,)


def test_a_follower_whose_listing_raises_still_follows_the_tree(book):
    from index.repository import InMemoryRepository

    def _raise(cid):
        raise RuntimeError("no node")

    dest = _dest(book, "follow-raise")
    f = Follower(current_root_for=lambda cid: book["root"], source_for=lambda b: book["src"],
                 store_for=lambda b: dest, repository=InMemoryRepository(),
                 make_book=lambda b, c: _Loaded(), arikuris_for=_raise)
    out = f.sync_once("BK", CID)
    assert not out.skipped and dest.has(book["root"]) and "no node" in out.attested_error


def test_backfill_heals_a_replica_whose_root_is_already_present(book):
    """Finding 5: a replica synced tree-only holds the root, so the watermark skips it forever."""
    dest = _dest(book, "backfill")
    sync_tree(book["src"], dest, book["root"], concurrency=1)                 # the pre-fix replica
    assert dest.has(book["root"]) and not any(dest.has(k) for k in book["media"])
    [plain] = Replicator(book["mnembook"], [SyncTarget("BK", CID, book["src"], dest)]).sync_once()
    assert plain.skipped and not any(dest.has(k) for k in book["media"])      # the watermark skip
    rep = Replicator(book["mnembook"], [SyncTarget("BK", CID, book["src"], dest, backfill_attested=True)])
    [healed] = rep.sync_once()
    assert not healed.skipped and all(dest.has(k) for k in book["media"])
    assert healed.report.copied >= len(book["media"])
    [again] = rep.sync_once()
    assert again.skipped                                                    # one-shot


def test_sync_attested_alone_is_idempotent(book):
    from content.replicate import sync_attested
    dest = _dest(book, "attested-alone")
    first = sync_attested(book["src"], dest, _arikuris(book), exclude=(book["root"],))
    assert all(dest.has(k) for k in book["media"]) and first.copied > 0
    assert sync_attested(book["src"], dest, _arikuris(book), exclude=(book["root"],)).copied == 0


# ---- the archive / clone paths (finding 4) -------------------------------------------------------------

def _inventory(book, name):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                    "physical", "tests"))
    from _invkit import make_book
    from content.storage import build_storage
    inv = make_book(book["tmp"] / name)
    rec = build_storage("harddisk", status="online", fixity_anchor=book["root"], stores="mnem://BK/",
                        serial_number="SRC-1", accessioned_at="2026-10-01", media_lifetime="P5Y")
    inv.put_asset(rec["uuid"], rec, signer="op")
    return inv, rec["uuid"]


def _preserve(book, name, **kw):
    from physical.preservation import replicate_book
    inv, acc = _inventory(book, name + "-inv")
    dest = _dest(book, name)
    kw.setdefault("key", KEY)                       # the custodian's copy holds the book key (flat-fee phase 3)
    kw.setdefault("channel_id", CID)                # …and opens the records under the book's channel
    res = replicate_book(inv, source_accession=acc, src_store=book["src"], dest_store=dest,
                         dest_storage_kind="harddisk", signer="op", root_kuri=book["root"],
                         home_book_uuid="BK", dest_serial_number="DST-1", **kw)
    return res, dest


def test_the_preservation_copy_carries_a_sealed_records_media(book):
    res, dest = _preserve(book, "preserve", chain=book["mnembook"], channel_id=CID)
    assert res.complete and res.media_verified is True
    assert all(dest.has(k) for k in book["media"])


def test_the_preservation_copy_is_not_complete_without_the_attested_list(book):
    """The P1: archive-then-decommission trusted `complete=True` while the media was missing."""
    res, _ = _preserve(book, "preserve-nochain")
    assert not res.complete and res.media_verified is False and "attested" in res.media_note
    res, _ = _preserve(book, "preserve-relay", chain=_relay_like(book), channel_id=CID)
    assert not res.complete and res.media_verified is False and "ChainError" in res.media_note


def test_the_preservation_copy_is_not_complete_when_an_attested_kuri_is_missing(book):
    ghost = _ghost(book, b"preserve")
    res, dest = _preserve(book, "preserve-ghost", arikuris=[ghost, *_arikuris(book)])
    assert not res.complete and res.media_verified is False and ghost in res.media_note
    assert all(dest.has(k) for k in book["media"])


def test_stack_replicate_book_carries_the_media(book):
    dest = _dest(book, "stack-rep")
    rep = book["stack"].replicate_book("BK", CID, dest, signer="op",
                                       project_path=str(book["tmp"] / "stack-rep.json"))
    assert dest.has(book["root"]) and all(dest.has(k) for k in book["media"])
    assert rep.unavailable == ()


def test_a_full_kilai_clone_and_fetch_carry_the_media(tmp_path):
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.kilai import KilaiLocal
    from test_kilai_window import KEY

    origin_s, chain = _origin(tmp_path)
    writer = _shallow(tmp_path, origin_s, chain)

    def _record(path, payload):
        k = writer.put_blob(payload)
        rec = build_document_leaf("BK", k, mime_type="image/png", label="p", description="d")
        writer.stage_record(path, json.dumps(rec).encode(), recorded_at=T, derivative_kuris=[k])
        assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
        return k

    first = _record("/p/1.yobj", b"first picture bytes")
    cfg = default_config("local", storage_dir=str(tmp_path / "full"),
                         index_db_path=str(tmp_path / "full-i.db"), inventory_channel_id=CID)
    full_s = build_stack(cfg, chain_client=chain, content_key=KEY)
    full = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                            local_stack=full_s, key=KEY, project_path=str(tmp_path / "full.json"),
                            signer="op", shallow=False)
    local = full_s.book_store("BK")
    assert local.has(first)                                   # the clone carried the record's media

    second = _record("/p/2.yobj", b"second picture bytes")
    out = full.fetch()
    assert not out.skipped and local.has(second)              # and so does the fetch


# ---- the migration path: preservation.migrate_book -> content.migrate.safe_migrate ----------------------

class _WatchedSource(ContentStore):
    """A source copy that records every delete, and checks — at the moment of each delete — that the
    destination already holds every media kuri ("copied BEFORE anything is deleted")."""

    def __init__(self, backend, dest, media):
        super().__init__(backend)
        self.dest, self.media, self.deletes = dest, media, []

    def delete(self, kuri):
        assert all(self.dest.has(k) for k in self.media), "a delete ran before the media reached dest"
        self.deletes.append(kuri)
        return super().delete(kuri)


def _migrate(book, name, *, dest_cls=ContentStore, dest_kw=None, **kw):
    import shutil

    from physical.preservation import migrate_book
    root_dir = book["tmp"] / (name + "-src")
    shutil.copytree(str(book["src"].backend.root), str(root_dir))   # never migrate the shared fixture
    dest = dest_cls(LocalDirBackend(str(book["tmp"] / (name + "-dest"))), **(dest_kw or {}))
    src = _WatchedSource(LocalDirBackend(str(root_dir)), dest, book["media"])
    inv, acc = _inventory(book, name + "-inv")
    kw.setdefault("key", KEY)
    kw.setdefault("channel_id", CID)
    res = migrate_book(inv, source_accession=acc, src_store=src, dest_store=dest,
                       dest_storage_kind="harddisk", signer="op", root_kuri=book["root"],
                       home_book_uuid="BK", dest_serial_number="DST-1", **kw)
    return res, src, dest, inv, acc


def test_migrate_moves_a_sealed_records_media_before_any_delete(book):
    """Both the plain `put_blob` media and every chunk + the manifest reach the new medium, verified, before
    the first source delete; only then is the source released and demoted."""
    res, src, dest, inv, acc = _migrate(book, "mig-ok", chain=book["mnembook"], channel_id=CID)
    assert res.done and not res.refused, res
    assert all(dest.get(k) for k in book["media"])                     # read back, integrity-checked
    assert src.deletes and set(book["media"]) <= set(src.deletes)      # the media MOVED
    assert not any(src.has(k) for k in book["media"])
    assert inv.get_asset(acc)["status"] == "decommissioned"
    assert res.report.attested_verified >= len(book["media"])


class _DropsOne(ContentStore):
    """A destination that silently drops one write (computes the kuri, never persists it)."""

    def __init__(self, backend, drop):
        super().__init__(backend)
        self.drop = drop

    def put(self, data, **kw):
        k = self.hasher(bytes(data))
        return k if k == self.drop else super().put(data, **kw)


def test_an_attested_kuri_missing_at_the_destination_blocks_every_delete(book):
    chunk = book["chunks"][2]
    res, src, dest, inv, acc = _migrate(book, "mig-drop", dest_cls=_DropsOne, dest_kw={"drop": chunk},
                                        chain=book["mnembook"], channel_id=CID)
    assert not res.done and chunk in res.blocked
    assert src.deletes == [] and res.report.deleted == []              # NOTHING released
    assert all(src.has(k) for k in book["media"]) and src.has(book["root"])
    assert inv.get_asset(acc)["status"] == "online" and res.dest_accession is None


def test_an_attested_kuri_the_source_lacks_blocks_every_delete(book):
    ghost = _ghost(book, b"migrate")
    res, src, dest, inv, acc = _migrate(book, "mig-ghost", arikuris=[ghost, *_arikuris(book)])
    assert not res.done and ghost in res.blocked and ghost in res.report.attested_unavailable
    assert src.deletes == [] and inv.get_asset(acc)["status"] == "online"


def test_a_content_book_with_no_attested_listing_refuses_to_migrate(book):
    for name, kw, why in (("mig-relay", {"chain": _relay_like(book), "channel_id": CID}, "ChainError"),
                          ("mig-nochain", {}, "cannot be listed")):
        res, src, dest, inv, acc = _migrate(book, name, **kw)
        assert not res.done and why in res.refused and "BK" in res.refused
        assert src.deletes == [] and not dest.has(book["root"])         # refused BEFORE copying
        assert inv.get_asset(acc)["status"] == "online" and res.dest_accession is None


def test_malformed_attested_entries_do_not_block_a_migration(book):
    res, src, dest, inv, acc = _migrate(book, "mig-bad",
                                        arikuris=["x://../../../../etc/hosts", "nope", *_arikuris(book)])
    assert res.done and set(res.report.attested_invalid) == {"x://../../../../etc/hosts", "nope"}
    assert "x://../../../../etc/hosts" not in src.deletes


# ---- round 3 (the #781 gate, round 2) --------------------------------------------------------------------

class _Lister:
    """A chain client whose listing SUCCEEDS with whatever it is given — `[]` is the stub shape in
    `ops/book.py` / `ops/canvas-site-entrypoint.py` / `ops/serve-mnem-site.py`."""

    def __init__(self, book, listing):
        self.book, self.listing = book, listing

    def channel_custodian_metadata(self, cid):
        return self.book["root"]

    def list_arikuris(self, cid):
        return list(self.listing)


def _other_channels_set(book):
    """A plausible WRONG channel's set: well-formed kuris, none of them this book's root."""
    return [book["src"].hasher(b"another channel's arikuri %d" % i) for i in range(5)]


@pytest.mark.parametrize("which", ["empty", "wrong-channel"])
def test_a_listing_that_does_not_cover_the_book_refuses_the_migration(book, which):
    listing = [] if which == "empty" else _other_channels_set(book)
    res, src, dest, inv, acc = _migrate(book, f"mig-cover-{which}", chain=_Lister(book, listing), channel_id=CID)
    assert not res.done and "anchored root" in res.refused and book["root"] in res.refused
    assert src.deletes == [] and all(src.has(k) for k in book["media"])
    assert inv.get_asset(acc)["status"] == "online"                  # NOTHING decommissioned
    # the same refusal for an explicitly passed set
    res2, src2, *_ = _migrate(book, f"mig-cover-{which}-explicit", arikuris=listing)
    assert not res2.done and "anchored root" in res2.refused and src2.deletes == []


@pytest.mark.parametrize("which", ["empty", "wrong-channel"])
def test_a_listing_that_does_not_cover_the_book_is_not_a_complete_preservation_copy(book, which):
    listing = [] if which == "empty" else _other_channels_set(book)
    res, dest = _preserve(book, f"pres-cover-{which}", chain=_Lister(book, listing), channel_id=CID)
    assert not res.complete and res.media_verified is False and "anchored root" in res.media_note
    res2, _ = _preserve(book, f"pres-cover-{which}-explicit", arikuris=listing)
    assert not res2.complete and res2.media_verified is False


def test_an_incomplete_preservation_copy_is_not_filed_as_an_online_replica(book):
    from physical.preservation import replicate_book
    inv, acc = _inventory(book, "pres-status-inv")
    bad = replicate_book(inv, source_accession=acc, src_store=book["src"], dest_store=_dest(book, "pres-st-bad"),
                         dest_storage_kind="harddisk", signer="op", root_kuri=book["root"],
                         home_book_uuid="BK", dest_serial_number="DST-BAD")
    rec = inv.get_asset(bad.accession_number)
    assert not bad.complete and rec["status"] == "offline" and rec["description"].startswith("INCOMPLETE")
    good = replicate_book(inv, source_accession=acc, src_store=book["src"],
                          dest_store=_dest(book, "pres-st-good"), dest_storage_kind="harddisk", signer="op",
                          root_kuri=book["root"], home_book_uuid="BK", dest_serial_number="DST-GOOD",
                          chain=book["mnembook"], channel_id=CID, key=KEY)
    assert good.complete and inv.get_asset(good.accession_number)["status"] == "online"


class _Flaky:
    """A listing that fails on the first call and then works — a relay hiccup, a node restart."""

    def __init__(self, book):
        self.book, self.calls = book, 0

    def channel_custodian_metadata(self, cid):
        return self.book["root"]

    def list_arikuris(self, cid):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("node unavailable")
        return self.book["mnembook"].list_arikuris(cid)


def test_a_degraded_replicator_sync_is_retried_on_the_next_cycle(book):
    dest = _dest(book, "degraded-r")
    rep = Replicator(_Flaky(book), [SyncTarget("BK", CID, book["src"], dest)])
    [first] = rep.sync_once()
    assert not first.skipped and first.attested_error and dest.has(book["root"])
    assert not any(dest.has(k) for k in book["media"])               # the tree landed, the media did not
    [second] = rep.sync_once()                                        # root present: the owed pass runs
    assert not second.skipped and all(dest.has(k) for k in book["media"])
    [third] = rep.sync_once()
    assert third.skipped                                              # paid; back to the O(1) watermark


def test_a_degraded_follow_is_retried_on_the_next_poll(book):
    from index.repository import InMemoryRepository
    flaky = _Flaky(book)
    dest = _dest(book, "degraded-f")
    repo = InMemoryRepository()

    class _Load:
        def load(self, root):
            repo.set_root_kuri("BK", root) if hasattr(repo, "set_root_kuri") else None

    f = Follower(current_root_for=lambda cid: book["root"], source_for=lambda b: book["src"],
                 store_for=lambda b: dest, repository=repo, make_book=lambda b, c: _Load(),
                 arikuris_for=flaky.list_arikuris)
    first = f.sync_once("BK", CID)
    assert not first.skipped and "node unavailable" in first.attested_error
    assert not any(dest.has(k) for k in book["media"])
    f.repository = type("R", (), {"root_kuri": staticmethod(lambda b: book["root"])})()   # now current
    second = f.sync_once("BK", CID)
    assert not second.skipped and second.reason == "attested retry"
    assert all(dest.has(k) for k in book["media"])
    third = f.sync_once("BK", CID)
    assert third.skipped and third.reason == "already current"


def test_stack_replicate_book_surfaces_why_the_media_was_not_copied(book, monkeypatch):
    def _raise(cid, **kw):
        raise RuntimeError("no node behind this client")
    monkeypatch.setattr(book["stack"].mnembook, "list_arikuris", _raise)
    dest = _dest(book, "stack-rep-err")
    rep = book["stack"].replicate_book("BK", CID, dest, signer="op",
                                       project_path=str(book["tmp"] / "stack-rep-err.json"))
    assert "no node behind this client" in rep.attested_error
    assert dest.has(book["root"])                                     # the tree still copied


def test_a_full_clone_reads_the_tree_plus_media_not_the_anchored_history(tmp_path, monkeypatch):
    """The round-1 clone walked every superseded root (each one an arikuri): 211 -> 1108 reads on a
    200-file / 300-commit book. A clone now reads the current tree plus the media its records name."""
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content import kilai as K
    from content.kilai import KilaiLocal
    from content.replicate import tree_closure
    from test_kilai_window import KEY

    origin_s, chain = _origin(tmp_path)
    writer = _shallow(tmp_path, origin_s, chain)
    for i in range(40):                                              # a long history of small edits
        writer.stage(f"/docs/f{i % 8}.txt", b"edit %d" % i, recorded_at=T)
        assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    single = writer.put_blob(b"picture bytes")
    out = writer.put_stream(io.BytesIO(os.urandom(3 * CHUNK)), chunk_size=CHUNK)
    for p, k, d in (("/v/a.yobj", out["kuri"], out["derivative_kuris"]), ("/v/b.yobj", single, [single])):
        rec = build_document_leaf("BK", k, mime_type="video/mp4", label="v", description="d")
        writer.stage_record(p, json.dumps(rec).encode(), recorded_at=T, derivative_kuris=d)
    assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    media = [single, *out["derivative_kuris"]]
    root = chain.custodian_metadata[CID]
    origin_dir = str(tmp_path / "origin")
    reads: list = []
    real_read = LocalDirBackend.read

    def counting(self, kuri):
        if str(self.root).startswith(origin_dir):
            reads.append(kuri)
        return real_read(self, kuri)
    monkeypatch.setattr(LocalDirBackend, "read", counting)

    def _clone(name):
        cfg = default_config("local", storage_dir=str(tmp_path / name),
                             index_db_path=str(tmp_path / f"{name}-i.db"), inventory_channel_id=CID)
        s = build_stack(cfg, chain_client=chain, content_key=KEY)
        KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s, local_stack=s,
                         key=KEY, project_path=str(tmp_path / f"{name}.json"), signer="op", shallow=False)
        return s.book_store("BK")

    with monkeypatch.context() as m:                                 # the tree-only baseline
        m.setattr(K, "copy_record_media", lambda *a, **kw: K.SyncReport(0, 0, 0, 0, 0))
        reads.clear()
        _clone("baseline")
        baseline = len(reads)
    reads.clear()
    local = _clone("full")
    assert all(local.has(k) for k in media)
    assert len(reads) <= baseline + len(media) + 2, (len(reads), baseline, len(media))
    history = len(set(chain.arikuris[CID]))
    assert history > len(tree_closure(origin_s.book_store("BK"), root)) + len(media)   # what it used to pull


def test_a_relay_clone_does_not_warn_about_an_arikuri_listing(tmp_path, caplog):
    """Clone/fetch no longer list arikuris at all, so a node-less operator's clone is not noise."""
    from content import kilai as K
    assert not hasattr(K, "list_attested")


# ---- round 4 (the #781 gate, round 3) --------------------------------------------------------------------

def _full_clone(tmp_path, origin_s, chain, name, **kw):
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.kilai import KilaiLocal
    from test_kilai_window import KEY
    cfg = default_config("local", storage_dir=str(tmp_path / name),
                         index_db_path=str(tmp_path / f"{name}-i.db"), inventory_channel_id=CID)
    s = build_stack(cfg, chain_client=chain, content_key=KEY)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s, local_stack=s,
                          key=KEY, project_path=str(tmp_path / f"{name}.json"), signer="op", shallow=False, **kw)
    return kl, s.book_store("BK")


def _good_record(writer, path, payload, *, book="BK"):
    k = writer.put_blob(payload)
    rec = build_document_leaf(book, k, mime_type="image/png", label="p", description="d")
    writer.stage_record(path, json.dumps(rec).encode(), recorded_at=T, derivative_kuris=[k])
    return k


def _bad_ypath_record(writer, path, ypath):
    rec = build_document_leaf("BK", "blake3://" + "a" * 64, mime_type="image/png", label="p", description="d")
    rec["source"]["ypath"] = ypath
    writer.stage_record(path, json.dumps(rec).encode(), recorded_at=T)


def _raw_yobj(writer, path, data):
    """Stage `data` as a sealed `.yobj` leaf WITHOUT the schema gate — what any writer that bypasses the
    gate (an older client, another implementation) can land. The gate refuses these shapes; the media
    pass must still survive them."""
    from content.book_write import seal_add_action
    with writer.staged_writes() as b:
        _kuri, action = seal_add_action(b.archiver, b.channel_id, path, data, key=writer.key,
                                        ytype="/ytypes/document/", recorded_at=T)
    writer._log.actions.append(action)


def test_odd_records_are_skipped_and_reported_and_never_fail_a_clone_or_fetch(tmp_path):
    """Blocker 1: a `.yobj` that is a JSON array, a JSON string, a path-traversal ypath (`..://..`, which
    resolved three levels outside the store root) or a non-content-address ypath used to raise out of
    the media pass and fail every full clone and fetch of the book."""
    origin_s, chain = _origin(tmp_path)
    writer = _shallow(tmp_path, origin_s, chain)
    _raw_yobj(writer, "/odd/array.yobj", b'["a","b"]')
    _raw_yobj(writer, "/odd/string.yobj", b'"just a string"')
    _bad_ypath_record(writer, "/odd/traversal.yobj", "/BK/files/../x/y/..")
    _bad_ypath_record(writer, "/odd/notakuri.yobj", "/BK/files/not-a-kuri")
    good = _good_record(writer, "/ok/1.yobj", b"good picture")
    assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"

    kl, local = _full_clone(tmp_path, origin_s, chain, "odd-clone")              # must not raise
    assert local.has(good)
    skipped = "\n".join(kl.media_report.skipped)
    for p in ("/odd/array.yobj", "/odd/string.yobj", "/odd/traversal.yobj", "/odd/notakuri.yobj"):
        assert p in skipped, (p, skipped)

    _bad_ypath_record(writer, "/odd/traversal2.yobj", "/BK/files/../../..")
    good2 = _good_record(writer, "/ok/2.yobj", b"second good picture")
    assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    out = kl.fetch()                                                             # must not raise
    assert not out.skipped and local.has(good2)
    assert any("/odd/traversal2.yobj" in line for line in out.media.skipped)


def test_an_odd_record_on_origin_never_fails_a_push(tmp_path):
    """`push` fetches when origin has moved, so the odd records arrive through that fetch's media pass —
    which used to raise, failing the push."""
    from content.kilai import KilaiLocal
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from test_kilai_local import AUTHOR, KEY as KEY_L, T2, T3, _clone
    kl, origin_s, state = _clone(tmp_path)
    kl.file("main", "docs/b.txt", b"local write")
    kl.commit("main", "local c2", author=AUTHOR, committed_at=T2)
    # Another writer lands odd records on origin (the race), through a shallow worktree of its own.
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.store import CachingProxyBackend
    chain = state._chain
    factory = lambda bu: CachingProxyBackend(                                  # noqa: E731
        LocalDirBackend(str(tmp_path / "other-cache" / bu)), origin_s.book_store(bu).backend)
    cfg = default_config("local", storage_dir=str(tmp_path / "other"),
                         index_db_path=str(tmp_path / "other-i.db"), inventory_channel_id=CID)
    other_s = build_stack(cfg, chain_client=chain, content_key=KEY_L, content_backend_factory=factory)
    other = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                             local_stack=other_s, key=KEY_L,           # the SAME key: kl can open these
                             project_path=str(tmp_path / "other.json"), signer="op", shallow=True)
    _raw_yobj(other, "/worktrees/main/odd.yobj", b'["a","b"]')
    _bad_ypath_record(other, "/worktrees/main/odd2.yobj", "/BK/files/../x/y/..")
    assert other.push_shallow(signer="op", committed_at=T2).kind == "fast_forward"
    res = kl.push("main", signer="op", author=AUTHOR, committed_at=T3)
    assert res.kind in ("fast_forward", "merged"), res


def test_a_record_naming_its_book_by_name_carries_its_media(tmp_path, caplog):
    """Blocker 2: OAR addresses its book by NAME in every ypath while KilaiLocal holds the uuid. The
    worktree accepts its book's aliases; a ypath naming ANOTHER book is refused and REPORTED."""
    origin_s, chain = _origin(tmp_path)
    writer = _shallow(tmp_path, origin_s, chain)
    named = _good_record(writer, "/r/named.yobj", b"named picture", book="oar-2026-residency")
    other = _good_record(writer, "/r/other.yobj", b"another book's picture", book="SOMEONE-ELSE")
    assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"

    kl, local = _full_clone(tmp_path, origin_s, chain, "alias", book_aliases=("oar-2026-residency",))
    assert local.has(named)                                                   # the alias is this book
    assert not local.has(other)
    assert any("/r/other.yobj" in s and "cross-book" in s and "SOMEONE-ELSE" in s
               for s in kl.media_report.skipped)

    with caplog.at_level(logging.WARNING):
        kl2, local2 = _full_clone(tmp_path, origin_s, chain, "no-alias")
    assert not local2.has(named)
    assert any("/r/named.yobj" in s and "oar-2026-residency" in s for s in kl2.media_report.skipped)
    assert any("oar-2026-residency" in r.getMessage() for r in caplog.records)  # reported, not silent


class _ReadCounter(LocalDirBackend):
    def __init__(self, root):
        super().__init__(root)
        self.reads: list = []

    def read(self, kuri):
        self.reads.append(kuri)
        return super().read(kuri)


def test_a_second_media_pass_over_a_populated_destination_reads_no_media(book):
    """Follow-up 3: a present blob is not read to test whether it is a manifest — a present manifest
    implies its chunks (they land first)."""
    from content import navigate
    from content.kilai import copy_record_media
    from test_kilai_window import KEY
    src_b = _ReadCounter(str(book["src"].backend.root))
    dest_b = _ReadCounter(str(book["tmp"] / "media-twice"))
    src, dest = ContentStore(src_b), ContentStore(dest_b)
    sync_tree(src, dest, book["root"], concurrency=1)
    leaves = list(navigate.walk_leaves(dest, book["root"]))
    first = copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert all(dest.has(k) for k in book["media"]) and first.copied == len(book["media"])
    src_b.reads.clear()
    dest_b.reads.clear()
    again = copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert again.copied == 0
    media = set(book["media"])
    assert not media & set(src_b.reads) and not media & set(dest_b.reads)


def test_a_shallow_fetch_downloads_no_media(tmp_path, monkeypatch):
    origin_s, chain = _origin(tmp_path)
    writer = _shallow(tmp_path, origin_s, chain)
    (tmp_path / "r").mkdir()
    reader = _shallow(tmp_path / "r", origin_s, chain)
    single = _good_record(writer, "/s/1.yobj", b"shallow picture")
    assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    origin_dir = str(tmp_path / "origin")
    reads: list = []
    real = LocalDirBackend.read

    def counting(self, kuri):
        if str(self.root).startswith(origin_dir):
            reads.append(kuri)
        return real(self, kuri)
    monkeypatch.setattr(LocalDirBackend, "read", counting)
    out = reader.fetch()
    assert out.media is None and single not in reads


class _AlwaysFails:
    def __init__(self, book):
        self.book, self.calls = book, 0

    def channel_custodian_metadata(self, cid):
        return self.book["root"]

    def list_arikuris(self, cid):
        self.calls += 1
        raise RuntimeError("relay holds no node")


def test_a_listing_that_keeps_failing_backs_off_and_warns_once(book, caplog):
    """Follow-up 4: a persistent failure used to re-list the channel every cycle, with a WARNING each."""
    chain = _AlwaysFails(book)
    rep = Replicator(chain, [SyncTarget("BK", CID, book["src"], _dest(book, "backoff"))])
    with caplog.at_level(logging.WARNING):
        for _ in range(16):
            rep.sync_once()
    assert chain.calls == 5                       # cycles 1, 2, 4, 8, 16: skip 0, 1, 3, 7 between tries
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and "attested pass NOT run" in r.getMessage()]
    assert len(warned) == 1


def test_safe_migrate_require_attested_without_a_root_refuses(tmp_path):
    from content.migrate import safe_migrate
    src = ContentStore(LocalDirBackend(str(tmp_path / "s")))
    dest = ContentStore(LocalDirBackend(str(tmp_path / "d")))
    k = src.put(b"held")
    rep = safe_migrate(src, dest, arikuris=[k], attested=[k], require_attested=True)
    assert not rep.done and "root_kuri" in rep.refused and src.has(k) and not dest.has(k)


class _MinimalChain(_Lister):
    def channel_commit_policy(self, cid):
        return {"granularity": "Minimal"}


def test_a_content_book_on_a_minimal_channel_is_refused(book):
    """A Minimal channel attests only commits and roots: its root passes coverage while no media is listed."""
    chain = _MinimalChain(book, _arikuris(book))
    res, dest = _preserve(book, "pres-minimal", chain=chain, channel_id=CID)
    assert not res.complete and res.media_verified is False and "Minimal" in res.media_note
    mres, src, mdest, inv, acc = _migrate(book, "mig-minimal", chain=chain, channel_id=CID)
    assert not mres.done and "Minimal" in mres.refused and src.deletes == []
    assert inv.get_asset(acc)["status"] == "online"


# ---- round 5 (the #781 gate, round 4) --------------------------------------------------------------------

import errno  # noqa: E402


class _Forbidden(LocalDirBackend):
    """An origin that answers HTTP 403 for every MEDIA read (the tree still reads)."""

    def __init__(self, root, media):
        super().__init__(root)
        self.media = set(media)

    def read(self, kuri):
        if kuri in self.media:
            raise urllib.error.HTTPError(f"https://media/{kuri}", 403, "forbidden", {}, None)
        return super().read(kuri)


class _DiskFull(LocalDirBackend):
    """A destination that refuses every write once `full` is set."""
    full = False

    def write(self, kuri, data):
        if self.full:
            raise OSError(errno.ENOSPC, "No space left on device")
        return super().write(kuri, data)


def _synced_leaves(book, dest):
    from content import navigate
    sync_tree(book["src"], dest, book["root"], concurrency=1)
    return list(navigate.walk_leaves(dest, book["root"]))


def test_copy_record_media_raises_on_an_origin_403_never_reports_it_skipped(book):
    """Blocker (round 4): a 403 on every media read returned `blobs=0, skipped=3` — a clone that
    "succeeded" holding no media. A permissions failure is not absence and is not an odd record."""
    from content.kilai import copy_record_media
    from test_kilai_window import KEY
    dest = _dest(book, "media-403")
    leaves = _synced_leaves(book, dest)
    src = ContentStore(_Forbidden(str(book["src"].backend.root), book["media"]))
    with pytest.raises(urllib.error.HTTPError) as e:
        copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert e.value.code == 403


def test_copy_record_media_raises_when_the_destination_refuses_writes(book):
    from content.kilai import copy_record_media
    from test_kilai_window import KEY
    backend = _DiskFull(str(book["tmp"] / "media-enospc"))
    dest = ContentStore(backend)
    leaves = _synced_leaves(book, dest)
    backend.full = True
    with pytest.raises(OSError) as e:
        copy_record_media(book["src"], dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert e.value.errno == errno.ENOSPC


def test_a_404_for_record_media_is_still_reported_unavailable(book):
    """Absence keeps its report: only the store-level failures now raise."""
    from content.kilai import copy_record_media
    from test_kilai_window import KEY
    dest = _dest(book, "media-404")
    leaves = _synced_leaves(book, dest)
    root = str(book["tmp"] / "media-404-src")
    import shutil
    shutil.copytree(str(book["src"].backend.root), root)
    gone = [k for k in book["media"] if k not in book["chunks"]]       # the single blob and the manifest
    for k in gone:
        LocalDirBackend(root).delete(k)
    rep = copy_record_media(ContentStore(_GatewayMiss(root, 404)), dest, leaves, key=KEY, channel_id=CID,
                            book_uuid="BK")
    assert set(rep.unavailable) == set(gone) and not rep.skipped


def test_a_synced_leaf_missing_locally_raises(book):
    """`record_media` reads leaves the tree sync just landed: one that is not there means the sync was
    incomplete, which is never an "odd record"."""
    from content.kilai import record_media
    from test_kilai_window import KEY
    dest = _dest(book, "leaf-missing")
    ghost = _ghost(book, b"leaf")
    with pytest.raises(ContentError, match="tree sync was incomplete"):
        record_media(dest, [("/v/ghost.yobj", ghost)], key=KEY, channel_id=CID, book_uuid="BK")


def _forbid_origin_media(monkeypatch, origin_dir, kuris):
    real = LocalDirBackend.read

    def forbidden(self, kuri):
        if str(self.root).startswith(origin_dir) and kuri in kuris:
            raise urllib.error.HTTPError(f"https://media/{kuri}", 403, "forbidden", {}, None)
        return real(self, kuri)
    monkeypatch.setattr(LocalDirBackend, "read", forbidden)


def test_a_full_clone_and_fetch_raise_on_an_origin_403(tmp_path, monkeypatch):
    origin_s, chain = _origin(tmp_path)
    writer = _shallow(tmp_path, origin_s, chain)
    first = _good_record(writer, "/p/1.yobj", b"first forbidden picture")
    assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    origin_dir = str(tmp_path / "origin")
    with monkeypatch.context() as m:
        _forbid_origin_media(m, origin_dir, {first})
        with pytest.raises(urllib.error.HTTPError):
            _full_clone(tmp_path, origin_s, chain, "clone-403")

    kl, local = _full_clone(tmp_path, origin_s, chain, "fetch-403")
    assert local.has(first)
    second = _good_record(writer, "/p/2.yobj", b"second forbidden picture")
    assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    before = kl.origin.known_root
    with monkeypatch.context() as m:
        _forbid_origin_media(m, origin_dir, {second})
        with pytest.raises(urllib.error.HTTPError):
            kl.fetch()
    assert kl.origin.known_root == before and not local.has(second)   # nothing recorded: the retry heals
    out = kl.fetch()
    assert not out.skipped and local.has(second)


def test_no_channel_never_accepts_a_cross_book_edge():
    """`channel_for_book(x) == channel_id` was `None == None` (True) with no channel: every edge accepted."""
    from content.kilai import _alias_check

    class _Chain:
        calls: list = []

        def channel_for_book(self, name):
            self.calls.append(name)
            return None

    class _Stack:
        mnembook = _Chain()

    check = _alias_check(_Stack(), None, ("alias",))
    assert check("alias") and not check("SOMEONE-ELSE") and _Stack.mnembook.calls == []
    bound = _alias_check(_Stack(), CID, ())
    assert not bound("SOMEONE-ELSE")                                  # an unbound book is not this one


def test_cross_book_edges_log_at_debug_with_one_summary(tmp_path, caplog):
    origin_s, chain = _origin(tmp_path)
    writer = _shallow(tmp_path, origin_s, chain)
    for i in range(3):
        _good_record(writer, f"/r/x{i}.yobj", b"shortcut %d" % i, book="SOMEONE-ELSE")
    assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    with caplog.at_level(logging.DEBUG, logger="mnem_core.kilai"):
        kl, _local = _full_clone(tmp_path, origin_s, chain, "xbook")
    per_record = [r for r in caplog.records if "cross-book edge)" in r.getMessage()]
    assert len(per_record) == 3 and all(r.levelno == logging.DEBUG for r in per_record)
    summary = [r for r in caplog.records if r.levelno >= logging.WARNING and "cross-book" in r.getMessage()]
    assert len(summary) == 1 and "3 cross-book edge(s)" in summary[0].getMessage()
    assert len(kl.media_report.skipped) == 3


class _PolicyReadFails(_Lister):
    def channel_commit_policy(self, cid):
        raise RuntimeError("rpc timed out")


def test_a_commit_policy_read_that_raises_fails_closed(book):
    """A transient policy-read failure used to answer None, and on a Minimal channel the coverage check
    then passed vacuously: `complete=True` with no media."""
    from content.replicate import unattested_media_reason
    chain = _PolicyReadFails(book, _arikuris(book))
    assert "could not be read" in unattested_media_reason(chain, CID)
    res, _dest_store = _preserve(book, "pres-policy-fails", chain=chain, channel_id=CID)
    assert not res.complete and res.media_verified is False and "could not be read" in res.media_note
    mres, src, _mdest, inv, acc = _migrate(book, "mig-policy-fails", chain=chain, channel_id=CID)
    assert not mres.done and "could not be read" in mres.refused and src.deletes == []
    assert inv.get_asset(acc)["status"] == "online"


def test_a_client_without_a_commit_policy_says_so(book):
    res, _dest_store = _preserve(book, "pres-no-policy", chain=_Lister(book, _arikuris(book)), channel_id=CID)
    assert res.complete and "channel_commit_policy" in res.media_note


# ---- round 6 (the #781 gate, round 5) --------------------------------------------------------------------

class _FlakyOnce(LocalDirBackend):
    """Raises `exc` on the FIRST read of `kuri`, then serves it — a timeout, a retried 5xx."""

    def __init__(self, root, kuri, exc):
        super().__init__(root)
        self.kuri, self.exc, self.tripped = kuri, exc, False

    def read(self, kuri):
        if kuri == self.kuri and not self.tripped:
            self.tripped = True
            raise self.exc
        return super().read(kuri)


def _manifest(book):
    m = book["media"][-1]
    assert m not in book["chunks"]
    return m


def test_a_flaky_first_manifest_read_never_lands_the_manifest_alone(book):
    """Round-5 blocker: the failed first read went to the plain attested walk, whose retry succeeded and
    stored the manifest as an opaque blob WITHOUT its chunks — and every later pass skipped it as present."""
    from content.kilai import copy_record_media
    from test_kilai_window import KEY
    dest = _dest(book, "flaky-manifest")
    leaves = _synced_leaves(book, dest)
    manifest = _manifest(book)
    src = ContentStore(_FlakyOnce(str(book["src"].backend.root), manifest, TimeoutError("read timed out")))
    with pytest.raises(TimeoutError):
        copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert not dest.has(manifest)                         # never the manifest without its chunks
    again = copy_record_media(book["src"], dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert all(dest.has(k) for k in book["media"]), again   # the next healthy pass completes the replica


def test_a_flaky_first_read_classified_absent_copies_nothing(book):
    """A first read that says ABSENT is reported, not retried into a copy (even if a retry would serve)."""
    from content.kilai import copy_record_media
    from test_kilai_window import KEY
    dest = _dest(book, "flaky-absent")
    leaves = _synced_leaves(book, dest)
    manifest = _manifest(book)
    miss = urllib.error.HTTPError(f"https://media/{manifest}", 404, "miss", {}, None)
    src = ContentStore(_FlakyOnce(str(book["src"].backend.root), manifest, miss))
    rep = copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert rep.unavailable == (manifest,) and not dest.has(manifest)
    assert not any(dest.has(c) for c in book["chunks"])


def test_a_replica_holding_a_manifest_without_its_chunks_heals(book):
    """A replica an earlier build damaged (manifest present, chunks absent) heals on a `heal=True` pass."""
    from content.kilai import copy_record_media
    from test_kilai_window import KEY
    dest = _dest(book, "damaged-manifest")
    leaves = _synced_leaves(book, dest)
    manifest = _manifest(book)
    assert dest.put(book["src"].get(manifest)) == manifest            # the damage: the manifest alone
    plain = copy_record_media(book["src"], dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert not any(dest.has(c) for c in book["chunks"]), plain        # the default trusts presence
    healed = copy_record_media(book["src"], dest, leaves, key=KEY, channel_id=CID, book_uuid="BK", heal=True)
    assert all(dest.has(k) for k in book["media"]), healed
    assert healed.blobs + healed.leaves >= len(book["chunks"])


# ---- round 7 (the #781 gate, round 6) --------------------------------------------------------------------

def _authorize_refused(kuri):
    """EXACTLY what `gateway_backend`'s mint raises on a non-200 from the index (403, a double 421, 5xx)."""
    return ContentError("authorize-request failed (403): not an actant or listener of this book")


class _AuthorizeRefused(LocalDirBackend):
    def __init__(self, root, kuris):
        super().__init__(root)
        self.kuris = set(kuris)

    def read(self, kuri):
        if kuri in self.kuris:
            raise _authorize_refused(kuri)
        return super().read(kuri)


def test_content_store_get_names_absence_and_integrity_apart(tmp_path):
    from content.store import ContentIntegrityError, ContentMissing
    backend = LocalDirBackend(str(tmp_path / "s"))
    store = ContentStore(backend)
    k = store.put(b"held")
    with pytest.raises(ContentMissing):
        store.get(store.hasher(b"never stored"))
    import pathlib
    pathlib.Path(backend._path(k)).write_bytes(b"substituted")   # bytes that no longer hash to their name
    with pytest.raises(ContentIntegrityError):
        store.get(k)


def test_an_authorize_refusal_is_not_absence(book):
    """Round-6 blocker: the gateway's `ContentError("authorize-request failed …")` was read as "the source
    does not have it", so clone/fetch reported the media unavailable and the Replicator wrote the root."""
    from content.kilai import copy_record_media
    from content.replicate import sync_attested
    from content.store import ContentMissing
    from test_kilai_window import KEY
    dest = _dest(book, "authz-refused")
    leaves = _synced_leaves(book, dest)
    src = ContentStore(_AuthorizeRefused(str(book["src"].backend.root), book["media"]))
    with pytest.raises(ContentError, match="authorize-request failed") as e:
        copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert not isinstance(e.value, ContentMissing)
    with pytest.raises(ContentError, match="authorize-request failed"):
        sync_attested(src, _dest(book, "authz-refused-2"), list(book["media"]), book="BK")
    with pytest.raises(ContentError, match="authorize-request failed"):
        sync_tree(src, _dest(book, "authz-refused-3"), book["root"], concurrency=1,
                  arikuris=_arikuris(book), book="BK")


def test_a_full_clone_and_fetch_raise_on_an_authorize_refusal(tmp_path, monkeypatch):
    origin_s, chain = _origin(tmp_path)
    writer = _shallow(tmp_path, origin_s, chain)
    first = _good_record(writer, "/p/1.yobj", b"first refused picture")
    assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    origin_dir = str(tmp_path / "origin")
    real = LocalDirBackend.read

    def refusing(kuris):
        def read(self, kuri):
            if str(self.root).startswith(origin_dir) and kuri in kuris:
                raise _authorize_refused(kuri)
            return real(self, kuri)
        return read

    with monkeypatch.context() as m:
        m.setattr(LocalDirBackend, "read", refusing({first}))
        with pytest.raises(ContentError, match="authorize-request failed"):
            _full_clone(tmp_path, origin_s, chain, "clone-authz")
    kl, local = _full_clone(tmp_path, origin_s, chain, "fetch-authz")
    second = _good_record(writer, "/p/2.yobj", b"second refused picture")
    assert writer.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    before = kl.origin.known_root
    with monkeypatch.context() as m:
        m.setattr(LocalDirBackend, "read", refusing({second}))
        with pytest.raises(ContentError, match="authorize-request failed"):
            kl.fetch()
    assert kl.origin.known_root == before and not local.has(second)
    assert not kl.fetch().skipped and local.has(second)


class _FakeGcsBlob:
    def __init__(self, root, key):
        self.path = os.path.join(root, key)

    def download_as_bytes(self, timeout=None):
        from google.api_core import exceptions as gexc
        try:
            with open(self.path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            raise gexc.NotFound(f"no such object {self.path}") from None


class _FakeGcsClient:
    """A bucket served from a `LocalDirBackend` root — `object_key` IS that backend's layout."""

    def __init__(self, root):
        self.root = root

    def bucket(self, name):
        root = self.root

        class _Bucket:
            def blob(self, key):
                return _FakeGcsBlob(root, key)
        return _Bucket()


def test_a_gcs_not_found_and_a_local_miss_are_still_unavailable(book):
    """The GCS `NotFound` → `FileNotFoundError` → `ContentMissing` path, and the local missing file, both
    still report unavailable (never raise) — through `copy_record_media` and through `sync_attested`."""
    pytest.importorskip("google.api_core")
    import shutil
    from content.cloud_store import CloudObjectStoreBackend, GcsObjectStoreClient
    from content.kilai import copy_record_media
    from content.replicate import sync_attested
    from test_kilai_window import KEY
    root = str(book["tmp"] / "gcs-miss-src")
    shutil.copytree(str(book["src"].backend.root), root)
    gone = [k for k in book["media"] if k not in book["chunks"]]       # the single blob and the manifest
    for k in gone:
        LocalDirBackend(root).delete(k)
    gcs = ContentStore(CloudObjectStoreBackend(GcsObjectStoreClient("b", client=_FakeGcsClient(root))))
    local = ContentStore(LocalDirBackend(root))
    for name, src in (("gcs", gcs), ("local", local)):
        dest = _dest(book, f"miss-{name}")
        leaves = _synced_leaves(book, dest)
        rep = copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
        assert set(rep.unavailable) == set(gone), (name, rep)
        att = sync_attested(src, _dest(book, f"miss-{name}-att"), gone, book="BK")
        assert set(att.unavailable) == set(gone), (name, att)


# ---- flat-commit-fee phase 3: copying without the book key never claims a content book complete -----------

def test_a_keyless_preservation_copy_is_not_called_media_verified(book):
    res, _dest = _preserve(book, "pres-keyless", chain=book["mnembook"], channel_id=CID, key=None)
    assert res.media_verified is False and not res.complete and "no book key" in res.media_note


def test_a_keyless_migration_refuses_and_deletes_nothing(book):
    res, src, dest, inv, acc = _migrate(book, "mig-keyless", chain=book["mnembook"], channel_id=CID, key=None)
    assert not res.done and res.refused and "no book key" in res.refused
    assert all(src.has(k) for k in book["media"])
