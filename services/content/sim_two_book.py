"""SIMULATION / integration demo (not a test) — drives the REAL shipped modules end-to-end.

Run: cd services/content && ../../tests/.venv/bin/python sim_two_book.py

Shows the converged preservation model using the actual code (content.treebook.TreeBook.ingest,
content.index_channel.build_index, content.serving.ContentServer, content.fixity.heal):
  1. CONTENT channel = ingest singleton: a virtual folder (objects/) over sealed files/blake3 bytes; each
     leaf is a real `document` yObj whose source.ypath = /<book>/files/blake3/...ydata (self-contained).
  2. INDEX channel = shortcuts (copies of the content yObjs); detected by ypath.book != home.
  3. Serving: objects/<path> returns the leaf yObj; the client follows source.ypath; files/<...> returns
     bytes (cross-book via the per-book store). Shelve the content channel -> SourceOffline; catalog browses.
  4. Fixity self-heal: corrupt a blob, repair it from a replica.
"""
from __future__ import annotations

import json

from content import navigate
from content.archiver import Archiver
from content.crypto import generate_key
from content.files import files_path, parse_ypath
from content.fixity import book_manifest, heal, scan
from content.index_channel import build_index
from content.leaf import is_shortcut
from content.replicate import copy_missing
from content.serving import ContentServer, SourceOffline
from content.store import ContentStore, LocalDirBackend, kuri_parts
from content.treebook import TreeBook, TreeIndex

import tempfile

ROOT = tempfile.mkdtemp(prefix="sim_two_book_")


def hr(t): print("\n" + "=" * 96 + f"\n{t}\n" + "=" * 96)
def show(label, obj): print(f"\n--- {label} ---\n" + json.dumps(obj, indent=2))


class FakeMnembook:
    def __init__(self): self.filed = []
    def add_arikuri(self, kuri, channel_id, *, signer): self.filed.append((kuri, channel_id, signer))
    def list_arikuris(self, channel_id): return sorted(k for k, c, _ in self.filed if c == channel_id)


def book(name, book_uuid, channel_id):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(f"{ROOT}/{name}")), FakeMnembook()),
                    channel_id=channel_id, book_uuid=book_uuid)


# ================================================================================================
hr("1. CONTENT CHANNEL — ingest singleton (TreeBook.ingest -> document leaves over sealed files/blake3)")
content = book("content", "vault-disk01-uuid", 1)
key = generate_key()
MEDIA = {
    "/2019/wedding/ceremony.mp4":  (b"MP4..ceremony.." * 4000, "video/mp4"),
    "/2019/wedding/reception.mp4": (b"MP4..reception.." * 6000, "video/mp4"),
    "/photos/img001.jpg":          (b"JPEG..img001.." * 800,    "image/jpeg"),
}
for path, (data, mime) in MEDIA.items():
    content.ingest(path, data, key=key, signer="actant", mime_type=mime)
print(f"\ncontent_root_kuri: {content.root_kuri}")
show("a leaf `document` yObj (self-contained source.ypath; the bookUUID is in the path)",
     json.loads(content.store.get(content.resolve("/2019/wedding/ceremony.mp4"))))
print(f"\nretrieve by path round-trips + unseals: "
      f"{content.retrieve('/2019/wedding/ceremony.mp4', key=key)[:20]!r}...")


# ================================================================================================
hr("2. INDEX CHANNEL — build_index mirrors the content channel as SHORTCUTS")
index = book("index", "catalog-2019-uuid", 2)
build_index(content, index)
sample = json.loads(index.store.get(index.resolve("/2019/wedding/ceremony.mp4")))
print(f"\nindex_root_kuri: {index.root_kuri}   (== content root for a 1:1 mirror: "
      f"{index.root_kuri == content.root_kuri})")
print(f"index leaf ypath: {sample['source']['ypath']}")
print(f"is_shortcut(leaf, home='catalog-2019-uuid') -> {is_shortcut(sample, 'catalog-2019-uuid')}  "
      f"(points at book {parse_ypath(sample['source']['ypath'])[0]!r})")


# ================================================================================================
hr("3. SERVING — objects/ returns the leaf yObj; client follows source.ypath; files/ returns bytes")
stores = {"vault-disk01-uuid": content.store, "catalog-2019-uuid": index.store}
server = ContentServer(lambda b: stores[b], TreeIndex({"vault-disk01-uuid": content,
                                                       "catalog-2019-uuid": index}))
print("  GET /catalog-2019-uuid/objects/2019/wedding/ceremony.mp4")
leaf = json.loads(server.serve("catalog-2019-uuid", "2019/wedding/ceremony.mp4"))
tgt_book, content_kuri = parse_ypath(leaf["source"]["ypath"])
print(f"    -> leaf yObj; source.ypath names content book {tgt_book!r}")
served = server.serve(tgt_book, files_path(content_kuri))
print(f"  GET /{tgt_book}/{files_path(content_kuri)}\n    -> {len(served)} sealed bytes")

hr("3b. CONTENT CHANNEL SHELVED — catalog still browses; bytes -> SourceOffline")
shelved = {"vault-disk01-uuid": ContentStore(LocalDirBackend(f"{ROOT}/shelved")),
           "catalog-2019-uuid": index.store}
offline_server = ContentServer(lambda b: shelved[b], TreeIndex({"vault-disk01-uuid": content,
                                                                "catalog-2019-uuid": index}))
print("  list /2019/wedding via the index (always-online catalog):")
for c in navigate.list_folder(index.store, index.root_kuri, "/2019/wedding"):
    print(f"    {c.label}  ({c.size} bytes)")
try:
    offline_server.serve("vault-disk01-uuid", files_path(content_kuri))
except SourceOffline as e:
    print(f"  byte read -> SourceOffline: {e}")


# ================================================================================================
hr("4. FIXITY SELF-HEAL — corrupt a sealed blob, repair it from a replica (content-aware)")
HOME = "vault-disk01-uuid"
# content-aware manifest = structure + the ypath-linked sealed bytes (which are OUTSIDE the tree closure)
expected = book_manifest(content.store, root_kuri=content.root_kuri, home_book_uuid=HOME)
replica = ContentStore(LocalDirBackend(f"{ROOT}/replica"))
copy_missing(content.store, replica, expected)                  # a COMPLETE replica (incl. the media bytes)
print(f"  manifest: {len(expected)} kuris (structure + sealed media); "
      f"structure-only would be {len(book_manifest(content.store, root_kuri=content.root_kuri))}")

schema, digest = kuri_parts(content_kuri)                        # corrupt the ceremony.mp4 sealed bytes
(content.store.backend.root / schema / digest[:2] / digest[2:4] / digest).write_bytes(b"rot")
print(f"  corrupted 1 sealed blob; scan finds: {len(scan(content.store, expected))} bad")
report = heal(content.store, [replica], root_kuri=content.root_kuri, home_book_uuid=HOME)
print(f"  heal -> healthy={report.healthy}, repaired={len(report.repaired)}, "
      f"unrepairable={len(report.unrepairable)}")
print(f"  scan after heal: {len(scan(content.store, expected))} bad; "
      f"retrieve works again: {content.retrieve('/2019/wedding/ceremony.mp4', key=key)[:12]!r}...")


# ================================================================================================
hr("SIZES — the catalog is tiny; the content channel holds the bulk (offline-able)")
def nbytes(p):
    from pathlib import Path
    return sum(f.stat().st_size for f in Path(p).rglob("*") if f.is_file())
print(f"  INDEX channel (always synced):  {nbytes(f'{ROOT}/index'):>9d} bytes")
print(f"  CONTENT channel (offline-able): {nbytes(f'{ROOT}/content'):>9d} bytes")
print(f"\n(temp dir: {ROOT})")
