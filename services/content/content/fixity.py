"""Fixity sweep + self-heal (preservation guarantee #3) — detect rot, repair from a healthy replica.

Content-addressing makes both halves clean:
- **Detect:** `ContentStore.get` re-hashes on read, so a missing OR corrupted blob raises `ContentError`.
  A sweep checks every kuri in a book's completeness manifest against the store.
- **Repair:** fetch the kuri from any replica (the replica's `get` integrity-checks it at the source), then
  write it back. A *corrupt* blob is present, so the write-once store would skip it — we `delete` it first,
  then re-`put`. The repaired bytes provably match the kuri (the store re-hashes on write), so the repair
  can never substitute wrong content.

The **manifest** (the expected kuri set) must come from an *intact* source: walking it requires reading the
folder yObjs, and the store being scanned may itself be the rotted one. So `scan` takes an explicit expected
set, and `heal` derives it from a healthy replica's structure (the corrupt store can't define its own
completeness). This is the self-healing store: detection + redundancy + content-addressed repair — an
explicit O(bytes) scrub on top of the O(delta) continuous `sync_tree`."""
from __future__ import annotations

from dataclasses import dataclass, field

import json

from .navigate import leaf_source
from .replicate import manifest as build_manifest
from .store import ContentError, ContentStore


def _intact(store: ContentStore, kuri: str) -> bool:
    """True iff `store` holds `kuri` AND its bytes re-hash to it (get raises otherwise)."""
    try:
        store.get(kuri)
        return True
    except ContentError:
        return False


def _tolerant_closure(store: ContentStore, root_kuri: str) -> set[str]:
    """Best-effort manifest from a possibly-rotted store: every kuri reachable from `root_kuri`, treating a
    node that fails to read (missing/corrupt) as terminal rather than aborting. A corrupt *leaf* is still
    counted (its kuri is known from its parent folder); a corrupt *folder* is counted but its subtree can't
    be discovered here (then a replica is the only complete source). Follows a kilai `vcs_commit` leaf's
    `tree_kuri` (the vcs_closure rule, spec §10) so historical snapshot trees are swept too. Unlike
    `replicate.tree_closure`, which raises on any unreadable node, this never aborts — exactly what a
    fixity sweep of a damaged store needs."""
    from .replicate import _as_yobj, _vcs_tree_kuri
    from .tree import LIST_YTYPE

    seen: set[str] = set()
    stack = [root_kuri]
    while stack:
        kuri = stack.pop()
        if kuri in seen:
            continue
        seen.add(kuri)
        try:
            obj = _as_yobj(store.get(kuri))
        except ContentError:
            continue   # unreadable (missing/corrupt) node -> terminal, still counted
        if obj is not None and obj.get("ytype") == LIST_YTYPE:
            stack.extend(it["kuri"] for it in obj.get("items", []) if it.get("kuri"))
        else:
            vtree = _vcs_tree_kuri(obj)
            if vtree:
                stack.append(vtree)
    return seen


def _tolerant_history_closure(store: ContentStore, head_commit_kuri: str) -> set[str]:
    """Best-effort HISTORY manifest from a possibly-rotted store: each reachable op-commit yObj + the
    tolerant closure of the root it produced, following `previous_commit_kuri`. An unreadable commit is
    terminal (its older history can't be followed through) rather than aborting — the history analogue of
    `_tolerant_closure`. Not `walk_commit_chain` wrapped in one try/except, which would drop ALL older
    commits on the first rotted one; here everything newer than the rot is still collected."""
    seen: set[str] = set()
    kuris: set[str] = set()
    kuri: str | None = head_commit_kuri
    while kuri and kuri not in seen:
        seen.add(kuri)
        kuris.add(kuri)
        try:
            commit = json.loads(bytes(store.get(kuri)).decode("utf-8"))
        except (ContentError, UnicodeDecodeError, json.JSONDecodeError):
            break   # unreadable commit -> terminal (can't follow previous_commit_kuri through it)
        root = commit.get("root_kuri") if isinstance(commit, dict) else None
        if root:
            kuris |= _tolerant_closure(store, root)
        kuri = commit.get("previous_commit_kuri") if isinstance(commit, dict) else None
    return kuris


def _native_blob_kuris(store: ContentStore, structure: set[str], home_book_uuid: str) -> set[str]:
    """For every leaf yObj in `structure`, the `source.ypath` content kuri **iff** the ypath names
    `home_book_uuid` (a native leaf, bytes owned here). Shortcuts (ypath names another book) are excluded —
    their bytes belong to the content channel they point at. This is the step that pulls the actual sealed
    media into the manifest: in the ingest model the leaf→bytes link is `source.ypath` (a string), NOT a
    Merkle child kuri, so the bytes are *not* in the tree closure and must be added explicitly."""
    blobs: set[str] = set()
    for kuri in structure:
        try:
            src = leaf_source(store.get(kuri))    # the one leaf-to-content parse (navigate)
        except (ContentError, ValueError):
            continue   # unreadable, or a ypath that names nowhere
        if src is not None and src[0] == home_book_uuid:   # native leaf -> its bytes are THIS book's
            blobs.add(src[1])
    return blobs


def book_manifest(store: ContentStore, *, root_kuri: str | None = None,
                  history_head: str | None = None, arikuris=None,
                  home_book_uuid: str | None = None) -> set[str]:
    """The expected kuri set for a book, built from an **intact** `store` (e.g. a healthy replica). The
    structure (folder + leaf yObjs) is the `root_kuri`/history/arikuri manifest; when `home_book_uuid` is
    given the result ALSO includes each native leaf's `source.ypath` sealed bytes (the content-aware
    completeness an ingest content channel needs — without it the actual media is silently omitted). Pass
    `home_book_uuid` for a content channel; omit it (structure-only) for an index channel of shortcuts.
    Raises `ContentError` if `store`'s structure is itself incomplete/corrupt."""
    # Delegate content-awareness to build_manifest (replicate.manifest), which now collects native media
    # in the SAME tree/history walk — no separate second read pass over the whole manifest here.
    return build_manifest(store, root_kuri=root_kuri, history_head=history_head, arikuris=arikuris,
                          home_book_uuid=home_book_uuid)


def scan(store: ContentStore, expected) -> set[str]:
    """The kuris in `expected` that are absent or fail integrity in `store` — the rot found. An EMPTY set
    means complete + intact. `expected` is a manifest from an intact source (`book_manifest`)."""
    return {k for k in expected if not _intact(store, k)}


@dataclass(frozen=True)
class FixityReport:
    """The outcome of a sweep/heal: how many kuris were checked, which were repaired this pass, which are
    STILL bad, and which were found corrupt/absent. `unrepairable == []` is the assurance that the book is
    complete + intact here after the pass."""

    checked: int
    repaired: list[str] = field(default_factory=list)
    unrepairable: list[str] = field(default_factory=list)
    corrupt: list[str] = field(default_factory=list)   # the bad kuris found this pass (repaired or not)

    @property
    def healthy(self) -> bool:
        return not self.unrepairable


def heal(store: ContentStore, replicas, *, root_kuri: str | None = None,
         history_head: str | None = None, arikuris=None,
         home_book_uuid: str | None = None) -> FixityReport:
    """Sweep `store` and repair every absent/corrupt blob from `replicas` (tried in order). The manifest is
    derived from the first source with an intact structure (a replica, else `store` itself) — because the
    store being healed may be the corrupt one. Pass `home_book_uuid` for a content channel so the manifest
    is **content-aware** (includes each native leaf's `source.ypath` sealed bytes, not just the tree
    structure). A corrupt blob is deleted before re-fetch (write-once store); the rewrite re-hashes, so a
    repair can never install wrong bytes. `healthy` (no unrepairable) is the goal.

    Repairs the BYTES (the `files/blake3` blobs + folder/leaf yObjs). The read KEY is a separate durability
    concern — see the design doc §10 (escrow + the unsealed physical master)."""
    expected = None
    for src in replicas:                       # prefer an intact replica's full (content-aware) manifest
        try:
            expected = book_manifest(src, root_kuri=root_kuri, history_head=history_head,
                                     arikuris=arikuris, home_book_uuid=home_book_uuid)
            break
        except ContentError:
            continue                           # this replica's structure is itself incomplete; try the next
    if expected is None:                       # no intact replica -> best-effort from the (rotted) store
        expected = set()
        if root_kuri:
            structure = _tolerant_closure(store, root_kuri)
            expected |= structure
            if home_book_uuid is not None:
                expected |= _native_blob_kuris(store, structure, home_book_uuid)
        if history_head:                           # honor history-scoped heal even with no intact replica
            structure = _tolerant_history_closure(store, history_head)
            expected |= structure
            if home_book_uuid is not None:
                expected |= _native_blob_kuris(store, structure, home_book_uuid)
        if arikuris:
            expected |= set(arikuris)
        if not expected:
            raise ContentError("no intact source to build the fixity manifest from")

    repaired, unrepairable, corrupt = [], [], []
    for kuri in sorted(expected):
        if _intact(store, kuri):
            continue
        corrupt.append(kuri)
        for replica in replicas:
            try:
                data = replica.get(kuri)        # integrity-verified read at the replica
            except ContentError:
                continue                        # this replica can't help; try the next
            store.delete(kuri)                  # drop the corrupt blob (no-op if merely absent)
            store.put(data)                     # rewrite (re-hashes -> provably correct)
            if _intact(store, kuri):
                repaired.append(kuri)
                break
        else:
            unrepairable.append(kuri)
    return FixityReport(checked=len(expected), repaired=repaired,
                        unrepairable=unrepairable, corrupt=corrupt)
