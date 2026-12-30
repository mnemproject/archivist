"""The index READ API (I-3): a `Resolver` over the lookup-path `Repository` — the read surface the
media server (and clients) call. `resolve(book, path)` → kuri (O(1) from the persistent projection,
no tree walk), `root_kuri(book)`, and `list(book, folder)` → the folder's direct children.

This is read-only resolution. Content **authorization** (the chain listener set) and short-TTL
**capability** minting layer on top of this (I-API) — the media server calls `resolve` to learn the
kuri, then (eventually) presents/validates a capability before serving the bytes.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .repository import (DEFAULT_CHILDREN_LIMIT, DEFAULT_FEED_LIMIT, DEFAULT_RECENT_LIMIT,
                         MAX_CHILDREN_LIMIT, Repository, normalize_path)


@dataclass(frozen=True)
class Entry:
    """A projected entry: its logical path, its kuri, whether it's a folder, and the facts the projection
    carries about it — its yType and (leaves only) its plaintext byte size. Both are None for a row
    projected before those were carried, or by a caller that had neither; they default so the unpaginated
    `list()` below, which reads only path→kuri, still constructs one."""

    path: str
    kuri: str
    is_folder: bool
    ytype: Optional[str] = None
    size: Optional[int] = None


def _entry(row: dict) -> Entry:
    """A repository row → an `Entry`. The carried facts are `.get` because a repository impl predating
    the columns (or a row that never carried them) simply has none — an absent label is a missing label,
    not a broken row."""
    return Entry(path=row["path"], kuri=row["kuri"], is_folder=row["is_folder"],
                 ytype=row.get("ytype"), size=row.get("size"))


def _parent(path: str) -> str:
    """The folder containing `path`. ``/a/b`` → ``/a``; ``/x`` → ``/``; ``/`` → ``/``."""
    head = path.rsplit("/", 1)[0]
    return head or "/"


class Resolver:
    """Read-only resolution over a `Repository`."""

    def __init__(self, repository: Repository):
        self._repo = repository

    def resolve(self, book_uuid: str, path: str) -> Optional[str]:
        """The kuri at a logical path (folder or leaf), or None if the book has no such path."""
        return self._repo.kuri_for(book_uuid, path)

    def root_kuri(self, book_uuid: str) -> Optional[str]:
        return self._repo.root_kuri(book_uuid)

    def root_kuris(self, book_uuids) -> dict:
        """`root_kuri` for many books in one read; a book with none is left out."""
        return self._repo.root_kuris(book_uuids)

    def children(self, book_uuid: str, folder: str = "/", *,
                 limit: int = DEFAULT_CHILDREN_LIMIT, after: Optional[str] = None):
        """A BOUNDED page of `folder`'s direct children — `(entries, next_cursor)`. This is the read
        surface `/list` serves: O(page), keyset-paginated, so it is safe on a shared, short-timeout
        (App Engine) index. `next_cursor` is None when the folder is exhausted."""
        rows, next_after = self._repo.children(book_uuid, folder, limit=limit, after=after)
        return [_entry(r) for r in rows], next_after

    def by_ytype(self, book_uuid: str, ytype: str, *, limit: int = DEFAULT_CHILDREN_LIMIT,
                 after: Optional[str] = None, descending: bool = True):
        """A BOUNDED page of the BOOK's entries of one yType — `(entries, next_cursor)` — spanning every
        folder, newest first by default. The read surface `/list?ytype=` serves: same O(page) keyset
        contract as `children`, ordered by path alone (see `Repository.entries_by_ytype` for why there
        is no wall-clock column). Book-scoped only; there is no cross-book form."""
        rows, next_after = self._repo.entries_by_ytype(book_uuid, ytype, limit=limit, after=after,
                                                       descending=descending)
        return [_entry(r) for r in rows], next_after

    def recent(self, book_uuid: str, *, levels: dict, ytype: Optional[str] = None,
               before: Optional[str] = None, since: Optional[str] = None, cursor: Optional[str] = None,
               limit: int = DEFAULT_RECENT_LIMIT):
        """IX2: ONE page of the book's leaves under `levels`, newest CHANGED first — `(rows, next_cursor)`.
        See `Repository.recent`; IX2b — `cursor`/`next_cursor` are the BACKEND'S OWN opaque token, routed
        through unopened (the route parses only the prefix and passes the raw cursor). `before`/`since` are
        the inclusive upper/lower bounds on `changed_at` (a single-property range)."""
        return self._repo.recent(book_uuid, levels=levels, ytype=ytype, before=before, since=since,
                                 cursor=cursor, limit=limit)

    def leaf_row(self, book_uuid: str, path: str) -> Optional[dict]:
        """The `/recent` row of the LEAF at `path`, or None (absent, or a folder). One keyed read."""
        return self._repo.leaf_row(book_uuid, path)

    def folders(self, book_uuid: str, parent: str) -> tuple[list[str], bool]:
        """The CURATED sub-folders of `parent` — `(names, truncated)`: the folder children one bounded
        `children` page holds (the same query `/list` makes), minus every shard bucket
        (`content.shard_audit.is_shard_bucket`: `ab/`, `2026-09/`, `27/` are where a store put something,
        not a folder a person chose) and every dot-folder (`.ytypes/`). What the Resources sub-filter
        offers under `/archive/resources/`. `truncated` when the parent has more children than one page;
        a sharded parent's children are buckets, and a curated parent is small, so neither pages."""
        from content.shard_audit import is_shard_bucket   # lazy: content is a sibling service

        parent = normalize_path(parent)
        rows, more = self._repo.children(book_uuid, parent, limit=MAX_CHILDREN_LIMIT)
        prev = parent.rsplit("/", 1)[-1] or None
        names = sorted({r["path"].rsplit("/", 1)[-1] for r in rows if r["is_folder"]}
                       - {""})
        return [n for n in names if not n.startswith(".") and not is_shard_bucket(n, prev)], more is not None

    def public_feed(self, *, limit: int = DEFAULT_FEED_LIMIT, after: Optional[str] = None,
                    book_uuid: Optional[str] = None):
        """A BOUNDED page of the PUBLIC TIMELINE — `(rows, next_cursor)`, newest first by each record's own
        `posted_at`. The one CROSS-BOOK read surface on this resolver: everything above is book-scoped
        because the path projection is, and the feed exists precisely because that shape cannot answer
        this. `book_uuid` narrows the same page to one book's public posts.

        Unauthenticated by construction, and there is no ACL join to forget: a row is in the projection
        only because the ANCHORED record proved itself public (`content.public_feed`), so serving the page
        discloses nothing the anchored tree does not already publish in the clear."""
        return self._repo.public_feed(limit=limit, after=after, book_uuid=book_uuid)

    def list(self, book_uuid: str, folder: str = "/") -> list[Entry]:
        """DEPRECATED (O(book)): the full unpaginated listing. Retained for callers that need every
        child at once (small books / offline tools); the request path uses `children` (bounded). A child
        is a folder iff it is itself the parent of some stored path (folders-with-content are stored)."""
        folder = normalize_path(folder)
        all_paths = self._repo.paths(book_uuid)
        parents = {_parent(p) for p in all_paths}  # a path that is some other path's parent is a folder
        children = [
            Entry(path=p, kuri=self._repo.kuri_for(book_uuid, p), is_folder=p in parents)
            for p in all_paths
            if p != "/" and _parent(p) == folder
        ]
        return sorted(children, key=lambda e: e.path)
