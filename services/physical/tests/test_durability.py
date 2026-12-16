"""Durability audit + repair — catch a channel whose anchored root the DURABLE store can't fully
resolve (the recurring orphan: content local-only while the root is anchored on the shared chain), and
mirror the missing blobs from a node that holds them."""
from _invkit import KEY, FakeMnembook, book_store

from content.archiver import Archiver
from content.replicate import copy_missing, tree_closure
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook
from physical.durability import audit_book_durability, audit_deployment, repair_book_durability


def _real_content_book(path, *, book_uuid="MEDIA", key=KEY):
    """A REAL content book (not the book_store shortcut where leaf.kuri IS the raw bytes): TreeBook
    `ingest()` seals the media as a SEPARATE blob and files a `document` leaf yObj that points at it via
    `source.ypath` (`file()` instead stores the sealed bytes AS the leaf — no indirection). So the media
    blob is NOT a Merkle child of the tree — it's exactly the edge a structure-only closure misses.
    Returns (store, root_kuri, book_uuid)."""
    store = ContentStore(LocalDirBackend(str(path)))
    book = TreeBook(Archiver(store, FakeMnembook()), channel_id=1, book_uuid=book_uuid)
    book.ingest("/docs/a.txt", b"the real media bytes, sealed as a separate blob", key=key,
                signer="s", mime_type="text/plain", file_arikuri=False)
    return store, book.root_kuri, book_uuid


def test_audit_flags_an_orphan_then_repair_fixes_it(tmp_path):
    src, root = book_store(tmp_path / "src", leaves=[("/a.txt", b"aaa"), ("/docs/b.txt", b"bbb")])
    durable = ContentStore(LocalDirBackend(tmp_path / "durable"))     # empty — GCS with nothing mirrored
    audit = audit_book_durability(src, durable, root)
    assert not audit["complete"] and audit["total"] > 0
    assert len(audit["missing"]) == audit["total"]                   # the whole book is orphaned in durable

    copied = repair_book_durability(src, durable, root)              # mirror from the node that holds it
    assert copied                                                    # blobs copied
    fixed = audit_book_durability(src, durable, root)
    assert fixed["complete"] and fixed["missing"] == []              # now fully resolvable in durable


def test_self_check_is_complete_when_the_durable_store_holds_it(tmp_path):
    src, root = book_store(tmp_path / "s")
    assert audit_book_durability(src, src, root)["complete"]         # source IS durable → complete


def test_unreadable_source_when_the_root_itself_is_absent(tmp_path):
    empty = ContentStore(LocalDirBackend(tmp_path / "e"))
    audit = audit_book_durability(empty, empty, "blake3://" + "a" * 64)
    assert not audit["complete"] and audit.get("unreadable_source")  # can't even walk it there


def test_none_root_is_trivially_complete(tmp_path):
    empty = ContentStore(LocalDirBackend(tmp_path / "e"))
    assert audit_book_durability(empty, empty, None)["complete"]     # unborn book → nothing to hold


def test_audit_catches_media_blob_orphan_a_structure_only_walk_would_miss(tmp_path):
    """THE ch9-class regression: the durable store holds every STRUCTURAL yObj (root + folders + leaf
    yObjs) but NOT the sealed `source.ypath` media bytes. A structure-only closure resolves fully →
    'complete', laundering a real orphan into a green report. The FULL closure (media folded in via
    `home_book_uuid`) sees the missing bytes and flags it; repair then mirrors them."""
    src, root, uuid = _real_content_book(tmp_path / "src")
    structure = tree_closure(src, root)                          # structure-only — the OLD audit's view
    durable = ContentStore(LocalDirBackend(tmp_path / "durable"))
    copy_missing(src, durable, structure)                        # mirror ONLY the yObjs, not the media

    assert all(durable.has(k) for k in structure)                # every structural yObj is present...
    audit = audit_book_durability(src, durable, root, home_book_uuid=uuid)
    assert not audit["complete"]                                 # ...yet the book is an ORPHAN
    assert audit["total"] > len(structure)                       # the media blob is IN the closure now
    assert audit["missing"]                                      # and it's what's missing from durable

    repair_book_durability(src, durable, root, home_book_uuid=uuid)
    assert audit_book_durability(src, durable, root, home_book_uuid=uuid)["complete"]


def test_audit_deployment_sweeps_and_flags_only_the_orphan(tmp_path):
    src_a, root_a = book_store(tmp_path / "A")                       # bookA: durable is empty → orphan
    dur_a = ContentStore(LocalDirBackend(tmp_path / "durA"))
    src_b, root_b = book_store(tmp_path / "B")                       # bookB: source IS durable → complete
    stores = {"bookA": (src_a, dur_a), "bookB": (src_b, src_b)}

    class _Mnem:
        def channel_custodian_metadata(self, cid):
            return {1: root_a, 2: root_b}[cid]

    rows = audit_deployment(_Mnem(), lambda b: stores[b][1], [(1, "bookA"), (2, "bookB")],
                            source_store_for=lambda b: stores[b][0])
    by = {r["book_uuid"]: r for r in rows}
    assert by["bookA"]["complete"] is False and by["bookA"]["missing"]
    assert by["bookB"]["complete"] is True
