"""Shared test kit: build a REAL persisted PrincipalBook over a temp content stack.

Phase 3 backs the inventory book with a `content.TreeBook` (path→kuri → cascade → root_kuri) persisted
through an `index.Repository`. So the tests build the genuine stack — a disk-backed `ContentStore`, a
real sealing `Archiver`, and (optionally) a `SqliteRepository` — and exercise restart by constructing a
SECOND book over the SAME content dir + db. A `FakeMnembook` stands in for the chain placement (the
arikuri filing): it records calls, no signing.
"""
from __future__ import annotations

from typing import Any

from content.archiver import Archiver
from content.store import ContentStore, LocalDirBackend
from index.repository import SqliteRepository

from physical.inventory import PrincipalBook

KEY = b"k" * 32


class FakeMnembook:
    """Duck-types the chain-placement surface the Archiver needs (add_arikuri / list_arikuris)."""

    def __init__(self) -> None:
        self.arikuris: dict[int, list[str]] = {}
        self.calls: list[tuple[str, int, Any]] = []

    def add_arikuri(self, kuri: str, channel_id: int, *, signer: Any, idempotent: bool = False) -> None:
        # `idempotent` mirrors MnembookClient.add_arikuri (the shared commit tail passes it on the
        # legacy path); a content-addressed re-file is a no-op, so just dedupe.
        if idempotent and kuri in self.arikuris.get(channel_id, []):
            return
        self.arikuris.setdefault(channel_id, []).append(kuri)
        self.calls.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id: int) -> list[str]:
        return list(self.arikuris.get(channel_id, []))

    def has_arikuri(self, kuri: str, channel_id: int) -> bool:
        return kuri in self.arikuris.get(channel_id, [])


class ChainedMnembook(FakeMnembook):
    """FakeMnembook + the anchor-capable chain surface `PrincipalBook.anchor` needs — lock + CAS +
    commit head, faithfully minimal (the full concurrency proofs live in the repo-level Phase-0
    suites over MetariumFake). Use when a test exercises define_*_type / file_* methods (they anchor)."""

    def __init__(self) -> None:
        super().__init__()
        self.root = None
        self.head = None
        self.size = 0
        self.locked = None
        self.functional_metadata: dict = {}   # channel id -> the published config pointer (kuri)

    def set_functional_metadata(self, channel_id, kuri, *, signer):
        if kuri not in self.list_arikuris(channel_id):   # content-first: must already be an arikuri
            raise ValueError("ArikuriNotFound")
        self.functional_metadata[channel_id] = kuri

    def channel_functional_metadata(self, channel_id):
        return self.functional_metadata.get(channel_id)

    def channel_custodian_metadata(self, channel_id):
        return self.root

    def channel_commit_head(self, channel_id):
        return self.head

    def channel_commit_size(self, channel_id):
        return self.size

    def request_commit_lock(self, channel_id, *, signer):
        assert self.locked is None, "commit thread already locked"
        self.locked = signer

    def release_commit_lock(self, channel_id, *, signer):
        self.locked = None

    def update_custodian_metadata(self, channel_id, *, from_kuri, to_kuri, commit_kuri,
                                  commit_receipt=None, commit_size=0, release_lock=False,
                                  signer=None):
        assert from_kuri == (self.root or ""), "stale CAS base"
        self.root, self.head, self.size = to_kuri, commit_kuri, commit_size
        if release_lock:
            self.locked = None


def make_book(content_dir, *, channel_id: int = 1, book_uuid: str = "INV",
              repository: Any = None, mnembook: Any = None, key: bytes = KEY,
              chain_name: Any = None) -> PrincipalBook:
    """A persisted PrincipalBook rooted at `content_dir` (str/Path). Pass the SAME `content_dir` +
    `repository` to a second `make_book` to simulate a restart."""
    archiver = Archiver(ContentStore(LocalDirBackend(str(content_dir))), mnembook or FakeMnembook())
    return PrincipalBook(archiver, channel_id=channel_id, book_uuid=book_uuid, key=key,
                         repository=repository, chain_name=chain_name)


def sqlite_repo(db_path) -> SqliteRepository:
    return SqliteRepository(str(db_path))


def book_store(content_dir, leaves=None):
    """A REAL content-addressed `ContentStore` holding a small book tree — the durable medium the
    preservation ops (verify/replicate/migrate) operate on. Cascades `leaves` (a list of (path, bytes),
    default one file) into the store and returns `(store, root_kuri)`. The root is the book's whole-tree
    address — exactly what a storage record's `fixity_anchor` pins."""
    from content.cascade import Leaf, cascade

    store = ContentStore(LocalDirBackend(str(content_dir)))
    leaves = leaves or [("/a.txt", b"aaa"), ("/docs/b.txt", b"bbb")]
    entries = [Leaf(path=p, kuri=store.put(d), ytype="/ytypes/document/", size=len(d)) for p, d in leaves]
    return store, cascade(entries, store).root_kuri


def sharded(folder: str, uuid: str) -> str:
    """The expected uuid-sharded leaf path for a record folder — derived from the TAXONOMY
    (`content.taxonomy.Taxonomy.shard_path`, the `id` strategy) rather than hand-written, so a test and
    the production filer cannot drift apart on the shard geometry. `addr_keyed=False` is explicit because
    the record folders are the sanctioned NON-taxonomy residents, so the taxonomy holds no shard strategy
    to look up for them (see `physical.inventory._uuid_shard`)."""
    from content.taxonomy import load_taxonomy
    return load_taxonomy("inventoryBook").shard_path(folder, uuid, addr_keyed=False)


class FakeZoneApi:
    """An HONEST Cloudflare transport for `physical.publish.CloudflareZone` — a tiny zone that LISTS,
    DELETES and REFUSES A DUPLICATE CNAME the way the real API does (error 81053/81058).

    Shared because the publish path's CNAME write is a `replace` — GET, then DELETE, then POST — and a
    transport that answered a GET with a single record object (what every fake here used to do, since the
    only call that ever happened was a POST) makes the listing unreadable. A fake that cannot answer the
    read half of a write it is standing in for reports a fault that is entirely its own.

    `calls` is `[(method, path, payload)]`. `names` is the convenience view most tests want: the record
    NAME each POST wrote, i.e. "what did this publish actually create?"."""

    class Duplicate(RuntimeError):
        """The zone already holds an A/AAAA/CNAME at that name — what a non-replacing create gets."""

    def __init__(self, rows: Any = (), zone_name: str = "") -> None:
        self.calls: list = []
        self.rows: list = [dict(r) for r in rows]
        self.zone_name = zone_name
        self._n = 0

    @property
    def names(self) -> list:
        return [(p or {}).get("name") for m, _pth, p in self.calls if m == "POST"]

    def _fqdn(self, name: str) -> str:
        if not self.zone_name or name.endswith(self.zone_name):
            return name
        return f"{name}.{self.zone_name}"

    def __call__(self, method: str, path: str, payload: Any) -> dict:
        self.calls.append((method, path, payload))
        if method == "GET":
            return {"result": [dict(r) for r in self.rows], "result_info": {"total_pages": 1}}
        if method == "DELETE":
            rid = path.rsplit("/", 1)[-1]
            self.rows = [r for r in self.rows if r.get("id") != rid]
            return {"result": {"id": rid}}
        rtype, name = payload["type"], self._fqdn(payload["name"])
        if rtype in ("A", "AAAA", "CNAME") and any(r.get("name") == name for r in self.rows):
            raise self.Duplicate(f"81053: a {rtype} record already exists at {name}")
        self._n += 1
        rid = f"rec-{self._n}"
        self.rows.append({"id": rid, "type": rtype, "name": name, "zone_name": self.zone_name,
                          "content": payload.get("content")})
        return {"result": {"id": rid}}
