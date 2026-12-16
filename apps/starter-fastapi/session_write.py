"""starter-fastapi — the fast-ACK WINDOWED SESSION-WRITE reference (the shape a new app COPIES).

Every user-facing databook write in a mnem app must be a fast-ACK windowed session-write, NEVER a
synchronous "inline anchor" (a 30 s+ chain round-trip on the request path — the loops signup bug,
gh#143). This module is the minimal-but-real DEMONSTRATION of the pattern documented in
`skills/mnem-app-data-modeling/SKILL.md` §5, so an author who forks this starter starts from a working
example instead of a blank server (and reaches for whatever — which is how loops ended up with 37 s
inline-anchor signups). It is deliberately tiny: a guestbook of short notes over ONE data book.

The three moves (docs/app-session-write-pattern.md), demonstrated by `GuestbookService`:
  1. WRITE (`post_note`)  — seal the leaf → append an append-only action to the CURRENT time window →
     schedule the window's ONE commit task → ACK in ms. NO chain anchor on the request path.
  2. COMMIT               — a background Cloud Task fires `POST /commit-window` →
     `bootstrap.session_commit.commit_window` anchors the whole window's batch in ONE commit
     (the committer lives in `server.py`, off this request path).
  3. READ  (`list_notes`) — ONE index yType query for the anchored page (`/books/{uuid}/list?ytype=…`,
     newest-first, spanning every shard folder — NEVER a per-folder descent, which is a walk that reads
     the TREE while looking like the same kind of read), UNIONed with the open window's pending actions
     (`content.app_session.overlay`), so a just-posted note is visible from second 0 (a "pending
     overlay").

And the uniqueness gate WITHOUT an inline anchor (`claim_handle`): an atomic create-only claim on the
shared session scratch (`store.put_new` → GCS `if_generation_match=0`) — a compare-and-set at storage
speed, first-writer-wins, no chain round-trip. This is the classic temptation to reach for an inline
anchor; don't.

Pure logic only — no chain wiring, no GCP (that is `server.py`), so the whole flow unit-tests with a
real `TreeBook` + the in-memory `SessionStore`/`TaskClient` fakes (see `test_server.py`). The `content.*`
imports resolve only where the mnem service wheels are installed (the Dockerfile's bundled-wheels block);
the starter itself stays chain-free until an author wires it, so `server.py` imports this module LAZILY.
"""
from __future__ import annotations

import json
import secrets
import time
from typing import Any, Callable, Optional

from content.action_log import ActionLog, action_row
from content.app_session import (collect_actions, overlay, record_and_schedule,
                                  window_id)
from content.cloud_store import PreoccupiedName, UnverifiableName

# A book-local demo yType. A real app REUSES a yettagam.net standard first (message/document/…) and
# declares a custom type only for a genuinely-new shape — see mnem-app-data-modeling §2.
NOTE_YTYPE = "/ytypes/guestbook_note/"
NOTES_ROOT = "/notes"


class HandleTaken(Exception):
    """The @handle a guest asked to claim is already owned by someone else — the uniqueness gate
    refused it (create-only claim precondition failed). A non-retryable 409, decided at STORAGE speed;
    NOT a chain round-trip."""


class HandleUnconfirmed(Exception):
    """The uniqueness gate could not be READ, so nothing is known about who holds this @handle.

    **NOT `HandleTaken`, and the difference is the whole reason this class exists.** A strict
    create-only put refuses a collision it cannot verify — the object store's metadata HEAD failed,
    or there was no checksum to compare with — because on a uniqueness guard, falling through to
    "treat it as a benign re-push" would hand this owner a name somebody else may already hold.
    Refusing is correct. Reporting it as taken is not: it tells a person to pick a different name,
    permanently, over a transient that clears on its own. A 503 with "try again", never a 409.

    **TWO OF THE THREE CAUSES DO NOT CLEAR, and "try again" is the wrong sentence for those.** The
    store builds three of these: the metadata HEAD failed (transient — the sentence is right), no
    local crc32c to compare with, and the stored object carries none. The second is a property of
    the DEPLOYMENT: `google-crc32c` not importable, and there every claim against an occupied key —
    including a genuinely taken handle — answers 503 forever, so the guest can never learn the name
    is taken. Measured rather than assumed: `google-cloud-storage` declares `google-crc32c>=1.6.0`
    as a hard dependency in every venv in this repo, and without it the GCS client cannot be
    constructed at all, so reaching this needs a deliberately broken install. The third is a
    property of one object and GCS always sets crc32c. Recorded because the whole point of this
    class is that the sentence matches the fact.

    An app copying this file is copying the shape as much as the code: whenever a guard refuses
    because it could not establish a fact, the refusal owes the person a different sentence from the
    one it gives when the fact is established and against them."""


def note_path(created_iso: str, nonce: str) -> str:
    """Append-only, DATE-SHARDED (YFF-3) so no folder ever holds > ~1000 entries and concurrent posts
    never contend — the unique leaf name (`HHMMSS-<nonce>`) means NO counter, so there is no
    cross-writer coordination to serialize (mnem-app-data-modeling §3). `created_iso` is
    `2026-07-14T03:44:10Z`."""
    day = created_iso[:10].replace("-", "/")            # 2026/07/14
    hms = created_iso[11:19].replace(":", "")           # 034410
    return f"{NOTES_ROOT}/{day}/{hms}-{nonce}.yobj"


def handle_claim_key(handle: str) -> str:
    """The create-only claim key on the shared session scratch — a DETERMINISTIC path (not a chain
    write), so `store.put_new` at this key is an atomic compare-and-set that the first writer wins."""
    return f"claims/handle/{handle.strip().lstrip('@').lower()}"


class GuestbookService:
    """Post + read short guestbook notes over ONE data book, the SESSION-WRITE way (the loops-fix
    default). The request path seals the note leaf, appends an append-only action to the current 18 s
    window, schedules the window's ONE commit task, and ACKs in ms — NO chain anchor on the request
    path. A background committer anchors the batch. Reads union the anchored tree with the open
    window's pending actions so a fresh note is visible immediately.

    `book`     — the data book to WRITE (stage leaves onto).
    `reader`   — the BY-KURI fetch surface (the book itself in tests; a media gateway in prod). Reads
                 never touch the shared writer state → lock-free. It is NOT how the page is FOUND —
                 see `index_query`.
    `index_query` — THE READ PATH: a callable
                 `index_query(book=<uuid>, ytype=<str>, limit=<int>, order="desc"|"asc")` returning
                 `[{"path": …, "kuri": …}, …]`, one round trip, newest-first. In prod this is a GET of
                 the index's `/books/{book_uuid}/list?ytype=…` (`server.py._make_index_query`); in tests it
                 is any callable over a repository double. This is a SEAM, not a hard dependency, so
                 the pure logic still unit-tests with a book double and no index service.
    `require_index` — set it on a SERVING deployment (`server.py` does). With no `index_query` wired,
                 `_anchored_notes` then RAISES instead of quietly falling back to the offline folder
                 descent — a serving read must never silently become a walk.
    `key`      — the book's content key.
    `session_store` — the create-only session scratch (`content.app_session.SessionStore`).
    `tasks`    — the Cloud Tasks client (`content.app_session.TaskClient`).
    `commit_url`    — the committer endpoint the window task POSTs to.
    `now_fn`   — epoch-seconds source (a test seam).
    `nonce_fn` — short-nonce source (a test seam)."""

    def __init__(self, *, book: Any, key: bytes, session_store: Any, tasks: Any, commit_url: str,
                 reader: Any = None, index_query: Optional[Callable[..., Any]] = None,
                 require_index: bool = False, now_fn: Callable[[], float] = time.time,
                 nonce_fn: Optional[Callable[[], str]] = None):
        self.book = book
        self.reader = reader if reader is not None else book
        self.index_query = index_query
        self.require_index = require_index
        self.key = key
        self.store = session_store
        self.tasks = tasks
        self.commit_url = commit_url
        self.now_fn = now_fn
        self._nonce_fn = nonce_fn or (lambda: secrets.token_hex(4))

    # --- WRITE: fast-ACK windowed session-write (NO anchor on the request path) -------------------

    def post_note(self, handle: str, text: str) -> dict:
        """Validate → SEAL the note leaf (chain-free) → stage an append-only add action + schedule the
        window's commit (`record_and_schedule`) → ACK. Returns in ms; durability lands a window later.
        Raises ValueError on a blank handle/text — validate BEFORE ack (a raise is never acked; the
        replay must never be the first place a write can fail)."""
        handle = (handle or "").strip()
        text = (text or "").strip()
        if not handle:
            raise ValueError("a note needs an author @handle")
        if not text:
            raise ValueError("a note needs text")

        now_epoch = self.now_fn()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_epoch))
        nonce = self._nonce_fn()
        path = note_path(now_iso, nonce)
        data = json.dumps({"handle": handle, "text": text, "created_at": now_iso},
                          sort_keys=True).encode("utf-8")

        # SEAL + store the note as a sealed file() leaf (leaf_kuri == content_kuri == the sealed bytes'
        # kuri) — the yettagam file, chain-free (`archive` = seal + store, no `add_arikuri`). The tree
        # placement is DEFERRED to the window committer's replay; nothing here touches the chain. This is
        # an append at a fresh unique path, so no OCC `base_kuri` is needed (no in-place update to race).
        kuri = self.book.archiver.archive(data, self.book.channel_id, key=self.key)
        action = ActionLog().record_add(path, leaf_kuri=kuri, ytype=NOTE_YTYPE, size=len(data),
                                        content_kuri=kuri, recorded_at=now_iso)

        # THE ACK RULE: `record_and_schedule` makes the action durable (create-only PUT, its own object)
        # AND ensures the window's named commit task exists; it RAISES if the task can't be created
        # (then we must NOT ack). Only after it returns do we ack the request.
        sched = record_and_schedule(self.store, self.tasks, book_uuid=self.book.book_uuid,
                                    window=window_id(now_epoch), action_id=f"note-{nonce}",
                                    record={"author": handle, "action": action_row(action)},
                                    commit_url=self.commit_url)
        return {"ok": True, "path": path, "created_at": now_iso, **sched}

    # --- READ: anchored ∪ pending (the pending overlay) -------------------------------------------

    def list_notes(self, *, limit: int = 50) -> list:
        """Read anchored ∪ pending: the committed note leaves UNIONed with the OPEN window's not-yet-
        committed adds (`content.app_session.overlay`), newest path first — so a guest's own just-posted
        note (still only in the open window) is visible from second 0, and batching is invisible. Every
        reader a fresh write must be visible to is modelled overlay-aware like this."""
        anchored = self._anchored_notes(limit=limit)      # newest `limit`, ONE index query
        pending = collect_actions(self.store, window_id(self.now_fn())).actions
        view = overlay(anchored, pending)                                  # anchored ∪ pending (net intent)
        notes = []
        for path in sorted((p for p in view if p.startswith(NOTES_ROOT + "/")), reverse=True)[:limit]:
            body = self._read_leaf(view[path])
            if body is not None:
                notes.append(body)
        return notes

    def _anchored_notes(self, *, limit: int) -> dict:
        """The newest committed note leaves as `path -> kuri`, in **ONE index query**.

        THE READ DISCIPLINE, as load-bearing as the write one this module is named for, and the lesson
        this file used to teach WRONG.

        The first version called `reader.walk()` and filtered by prefix — O(the archive) for a question
        that is O(a page). The obvious-looking fix was to descend the shard folders instead
        (`/notes/<YYYY>/<MM>/<DD>/`), newest branch first, one `reader.list(folder)` per folder. That
        version is the one this docstring argued FOR, at length, and it was still the same defect
        wearing different clothes:

        **A PER-FOLDER DESCENT IS A WALK — AND WHAT IT COSTS DEPENDS ON WHO YOUR `reader` IS.** Both
        answers are bad; they are bad differently, and an earlier version of this docstring gave the
        wrong one, which matters in a file whose job is to be copied.

        - With an INDEX-BACKED reader, `list(folder)` is an index query. The descent is then a walk
          built out of index queries, and every individual call passes a review asking "does this read
          use the index" — it hides inside a hundred answers that are each correct. Measured on a live
          feed of this exact shape: ~273 round trips a day, 2516 ms of a 5.9 s cold load.
        - With the reader this app actually DEFAULTS to — the book itself (`server._boot` passes none,
          so `reader` is the `TreeBook`) — `list(folder)` is not an index query at all.
          `TreeBook.list` is `navigate.list_folder(store, root, path)`: a CONTENT-STORE descent from
          the root, one `get` per path segment plus one per folder. The 34 listings below are **163
          store reads**.

        Either way the count is the cost, and a count is invisible to a test that only checks the
        notes come back. The estate keeps rediscovering this; it reached the OAR dashboard by being
        copied out of THIS file.

        **THE READ PATH IS THE yTYPE QUERY.** `GET /books/{book_uuid}/list?ytype=<type>` switches the
        page from "this folder's children" to "this BOOK's entries of that yType, spanning every
        folder", newest-first (`order=asc` for the other direction, `cursor`/`after` to page). It rides
        the composite `(ancestor, ytype, sort_key DESC)`, so it is O(page) — ONE round trip whatever
        the shard depth, whatever the book's age. `post_note` ALREADY writes `ytype=NOTE_YTYPE`, so the
        projection this reads has existed since the first commit; it was simply never read.

        **IT DOES NOT ESCAPE THE LAYOUT; IT DEPENDS ON IT DIFFERENTLY, AND YOU MUST SHARD FOR IT.**
        An earlier version of this said the query "is generic over ytype, so it does not assume a
        layout the way a descent does". The first half is true and the second is not.
        `entries_by_ytype` orders by **the PATH and nothing else** — `order=desc` is newest-first
        only because `note_path` emits fixed-width `/notes/YYYY/MM/DD/HHMMSS-<nonce>`, so lexical
        order IS time order. Shard instead on `/notes/<author>/<seq>` and the same query returns a
        valid page of the wrong thing, silently. **Shard so that path order carries the meaning you
        want to read by** — that is the design decision this query costs you, and it is cheap before
        anything is written and impossible afterwards.

        **THE COST, precisely:** 1 index query + 1 fetch per returned leaf, constant in the number of
        shard folders.

        Measured on this module's own 30-day test fixture, and these numbers are reproducible from it
        — an earlier version of this paragraph claimed 55 listings at `limit=50`, which that fixture
        cannot produce (it holds 30 notes):

        | to find the page | descent | query |
        |---|---|---|
        | `limit=5`  | 8 listings  | **1** |
        | `limit=50` | 34 listings (returning 30 leaves) | **1** |

        A number stated as measured has to be reproducible from the thing it names, or the next
        person re-derives it, finds something else, and stops trusting the paragraph around it.

        The folder descent survives as `_descend_notes_OFFLINE` — the repair/offline path for a caller
        holding a book and no index. A SERVING deployment sets `require_index=True` (`server.py` does)
        so a missing `index_query` RAISES here rather than silently degrading a page read into a walk."""
        if self.index_query is not None:
            entries = self.index_query(book=self.book.book_uuid, ytype=NOTE_YTYPE,
                                       limit=limit, order="desc") or []
            return {e["path"]: e["kuri"] for e in entries
                    if e.get("kuri") and not e.get("is_folder")}
        if self.require_index:
            raise RuntimeError(
                "no index_query wired on a serving GuestbookService: the anchored read would fall back "
                "to a folder descent, which is a walk. Wire server.py's _make_index_query (the index's "
                "/books/{book_uuid}/list?ytype=… surface) or clear require_index for offline use.")
        return self._descend_notes_OFFLINE(limit=limit)

    def _descend_notes_OFFLINE(self, *, limit: int) -> dict:
        """**THE OFFLINE / REPAIR PATH — NOT WHAT A SERVING READ TAKES.** Do not copy this into an app.

        It reconstructs the newest page by descending the shard folders from the tree itself, for the
        one caller that legitimately has no index: a local repair tool, an offline `kilai` worktree, a
        test of the tree. It is a WALK — O(shard folders traversed + leaves in the folders touched), so
        its cost is set by the SHARD SHAPE and the page size, not by the page. **It is NOT built out of
        index queries**, and saying so was the wrong mechanism behind a right answer: the default
        `reader` is the `TreeBook`, so every `list` here reads the TREE. That is precisely why a review
        counting index queries passed it. Measured on this module's 30-day fixture and pinned by
        `test_THE_PAGE_COSTS_ONE_QUERY_PLUS_ONE_FETCH_PER_LEAF`: `limit=50` costs 34 listings against
        the query's 1, and fetches nothing by kuri (the listings hand it the leaves); on the finer
        (per-minute) shards a busy feed uses, the listing count was measured at ~273 a day. That is
        exactly the cost `_anchored_notes` exists to avoid, so on a serving path `require_index=True`
        makes reaching this an error rather than a slow success.

        The descent is at least GENERIC over shard depth (newest-first, depth-first, stopping as soon
        as `limit` leaves are in hand): an earlier version hard-coded ONE level below `/notes` while
        `note_path` writes three, so it listed YEAR folders, found no leaves, and returned `{}` for
        every anchored note — visible for its ~18 s window, then gone permanently, with the suite
        green because the pending overlay answered every read."""
        out: dict[str, str] = {}
        pending_folders = [NOTES_ROOT]
        while pending_folders and len(out) < limit:
            folder = pending_folders.pop()          # LIFO + ascending pushes ⇒ newest branch first
            try:
                children = list(self.reader.list(folder))
            except Exception:  # noqa: BLE001 — a folder that will not list is skipped, not fatal
                continue
            leaves = sorted((c for c in children if not c.is_folder),
                            key=lambda c: c.label, reverse=True)
            for child in leaves:
                if child.kuri:
                    out[child.label] = child.kuri
                    if len(out) >= limit:
                        break
            pending_folders.extend(sorted(c.label for c in children if c.is_folder))
        return out

    def _read_leaf(self, kuri: str) -> Optional[dict]:
        """Fetch a sealed note leaf BY KURI + unseal — the same fetch-by-kuri an index-backed read does
        (our file() leaf's kuri IS the sealed content, anchored and pending alike). Fail-soft: a
        pending leaf whose bytes aren't fetchable yet is skipped, never a crash."""
        try:
            raw = self.reader.archiver.retrieve(kuri, self.reader.channel_id, key=self.key)
            return json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None

    # --- UNIQUENESS without an inline anchor: the atomic create-only claim ------------------------

    def claim_handle(self, handle: str, owner: str) -> None:
        """UNIQUENESS WITHOUT AN INLINE ANCHOR (mnem-app-data-modeling §5). A unique @handle is the
        classic temptation to block on a chain anchor — DON'T. `store.put_new` is CREATE-ONLY (GCS
        `if_generation_match=0`): the FIRST writer to the deterministic claim key wins at STORAGE speed
        (ms), a concurrent second gets `PreoccupiedName` → we raise `HandleTaken` (and a store that
        could not answer gets `UnverifiableName` → `HandleUnconfirmed`, which is a retry, not a 409).
        NO chain round-trip, NO collision even inside the window.

        The claim PAYLOAD carries the owner id, so the SAME owner's idempotent retry (identical bytes)
        is a no-op (`put_new` returns quietly on identical bytes), not a false "taken". The durable
        @handle record then rides the normal windowed write (`post_note`-style) and anchors in the
        background; the scratch TTL need only outlive that anchor, after which the anchored pointer is
        the permanent guard — so the full uniqueness check is `anchored-pointer ∪ scratch-claim`. This
        gives EXACTLY the atomicity an inline chain anchor would, at storage speed."""
        h = (handle or "").strip().lstrip("@")
        if not h:
            raise ValueError("a handle claim needs a non-empty @handle")
        try:
            self.store.put_new(handle_claim_key(h),
                               json.dumps({"owner": owner}, sort_keys=True).encode("utf-8"))
        except UnverifiableName as exc:
            # **THE STORE FAILING TO ANSWER IS NOT A TAKEN HANDLE, and the two send the person
            # somewhere different.** `put_new` is a STRICT create on a session key, so it refuses a
            # collision it cannot verify — a metadata HEAD that 503'd, no crc32c to compare with —
            # rather than falling through to "benign re-push", which on a uniqueness guard would
            # hand this owner a handle somebody else may hold. Refusing is right. Calling it taken
            # is not: "@pat is taken" tells someone to pick another name, permanently, over a blip
            # that will clear on its own.
            raise HandleUnconfirmed(h) from exc
        except PreoccupiedName as exc:
            raise HandleTaken(h) from exc
