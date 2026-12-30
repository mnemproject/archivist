"""The projection cascade — watcher → index → Cloud Task → adopt.

The watcher is a thin detector: on a finalized
`custodian_metadata` change it POSTs `/projection-event {changes:[{book,channel,to_root}]}` and returns.
The index enqueues ONE `adopt` Cloud Task per changed book; each adopt computes the path→kuri delta from
the CONTENT STORE (keyless — the folder tree is unsealed) and applies it, then stamps the root LAST.

Root-last is the correctness backbone (review Finding 3): `refresh_paths(root_kuri=None)` applies the
paths WITHOUT touching the book root; `set_root` stamps `to_root` only after every path has landed. So a
mid-adopt crash leaves the OLD root standing → the Cloud-Tasks retry re-applies + advances (self-healing),
and a reader never sees `to_root` with missing paths. Adopt is one task per book (idempotent, fail-closed:
a raise → retry). True multi-task FAN-OUT for a huge delta is DEFERRED — it needs a completion protocol
(a transactional batch counter, the last batch stamping root) so a lost batch can't strand paths under an
already-advanced root; a single task keeps it atomic-enough within the App-Engine task deadline meanwhile.

`ACL` projection is separate (`/acl/projection`): the ACL is a CHAIN read, so the node computes the
membership snapshot and pushes it. The token binds to a DIGEST of the whole body (`acl_snapshot_kuri`,
Finding 1) — not just the signer — so a captured trusted-pusher token can't be replayed with an
attacker-authored table; the cursor is monotonic (no stale-snapshot replay). The index writes Datastore
synchronously (small).
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional, Protocol

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, StrictBool

from content.store import ContentError

from .app import DelegationModel, TokenModel
from .repository import ADOPT_WAITING, projection_status

logger = logging.getLogger(__name__)

EVENT_ROUTE = "/projection-event"
PROJECTION_STATUS_ROUTE = "/projection/status"   # are the reported changes filed? (always 200; `ok` is the answer)
ADOPT_ROUTE = "/_tasks/adopt"
REPROJECT_ROUTE = "/_tasks/reproject"
ACL_ROUTE = "/acl/projection"
KEEPER_PAUSE_ROUTE = "/acl/keeper-pause"   # the same mark, from the service that puts the chain node to sleep
HEARTBEAT_ROUTE = "/acl/heartbeat"   # cheap liveness (no table rewrite) — keeps the gate warm while up
PAUSE_ROUTE = "/acl/pause"           # dynamic-chain: mark paused so a frozen chain's ACL keeps serving


# ---- request models ----------------------------------------------------------------------------
class Change(BaseModel):
    channel_id: int
    book_uuid: str
    to_root: str
    # IX1b: the channel's commit HEAD beside the root, so the adopt stamps each changed row with the
    # commit that changed it. Optional (an older watcher sends none → rows unstamped). NOT covered by the
    # token (which binds book + root). The adopt resolves it from the book's STORE, not from the chain:
    # it walks back from the named commit to one whose `root_kuri` is `to_root`. That check is on the
    # commit's own bytes, so it rejects a stale or unrelated head, but a crafted commit yObj placed in the
    # store with `root_kuri == to_root` (and any history it names) would be accepted, and its stamps with
    # it. The bound on that is WHO can post: only trusted pushers (`INDEX_TRUSTED_PUSHERS`, the node's own
    # watcher key) reach this route, and the stamps are projection aids that the backfill can restate
    # from the chain-anchored commits.
    commit_kuri: Optional[str] = None


class ProjectionEventRequest(BaseModel):
    token: TokenModel
    delegation: DelegationModel
    changes: List[Change]


class AdoptRequest(BaseModel):
    book_uuid: str
    to_root: str
    commit_kuri: Optional[str] = None


class ReprojectRequest(BaseModel):
    book_uuid: str
    root_kuri: str


class AclProjectionRequest(BaseModel):
    token: TokenModel
    delegation: DelegationModel
    channels: Dict[str, Dict[str, Any]]   # {channel_id(str): {actants, listeners, ...}}
    books: Dict[str, int]                 # {book_uuid: channel_id}
    cursor: Dict[str, Any]                # {block_number, block_hash, finalized_head, chain_head, updated_at}


class HeartbeatRequest(BaseModel):
    token: TokenModel
    delegation: DelegationModel
    finalized_head: int
    chain_head: int
    # The block the projector CONFIRMED membership unchanged through — the cursor advances to it (the
    # `advance_acl_cursor` / unchanged-snapshot fast path). None = heads-only (the cursor is already
    # current, or the projector HALTED): refresh liveness but DO NOT advance the block, so a halt still
    # lets `finalized_head − block_number` grow and the gate fails closed. This split is the whole
    # correctness of the heartbeat — see `acl_heartbeat` below.
    block_number: Optional[int] = None


class KeeperPauseRequest(BaseModel):
    paused: StrictBool


class PauseRequest(BaseModel):
    token: TokenModel
    delegation: DelegationModel
    paused: bool = True


# ---- task enqueuer ------------------------------------------------------------------------------
class TaskEnqueuer(Protocol):
    def enqueue(self, route: str, payload: dict) -> None: ...


class InProcessEnqueuer:
    """Test/dev enqueuer: record the call and (optionally) run the handler inline via a TestClient, so
    the whole cascade is exercised in one process without Cloud Tasks."""

    def __init__(self, client: Any = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._client = client

    def enqueue(self, route: str, payload: dict) -> None:
        self.calls.append((route, payload))
        if self._client is not None:
            resp = self._client.post(route, json=payload, headers={_TASK_HEADER: "inproc"})
            if resp.status_code >= 400:
                raise RuntimeError(f"inline task {route} failed: {resp.status_code} {resp.text}")


class CloudTasksEnqueuer:
    """Real: an APP-ENGINE-target Cloud Tasks push. Cloud Tasks routes the task INTERNALLY to the queue's
    App-Engine app (same project), which sets the `X-AppEngine-QueueName`/`-TaskName` headers — and App
    Engine STRIPS those headers from any EXTERNAL request, so checking `X-AppEngine-QueueName` (see
    `_require_task`) is a spoof-proof gate with no OIDC/invoker-SA needed. The index app + the queue must
    live in the same App-Engine project (the tenant's `<tenant-project>`).

    The task names the App Engine SERVICE that queues it (`GAE_SERVICE`, which App Engine sets). Without it the task goes to
    the project's `default` service: the index itself on a hosted tenant, but a placeholder that answers 200 to anything on a
    self-hosted one, where every report was then taken and none was read."""

    def __init__(self, *, project: str, location: str, queue: str, client: Any = None) -> None:
        from google.cloud import tasks_v2  # lazy: keep the dep optional
        self._tasks = tasks_v2
        self._client = client or tasks_v2.CloudTasksClient()
        self._parent = self._client.queue_path(project, location, queue)
        service = (os.environ.get("GAE_SERVICE") or "").strip()
        self._routing = {"app_engine_routing": {"service": service}} if service else {}

    def enqueue(self, route: str, payload: dict) -> None:
        task = {"app_engine_http_request": {
            **self._routing,
            "http_method": self._tasks.HttpMethod.POST,
            "relative_uri": route,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(payload).encode("utf-8"),
        }}
        self._client.create_task(parent=self._parent, task=task)


# ---- helpers ------------------------------------------------------------------------------------
_TASK_HEADER = "X-AppEngine-QueueName"  # App Engine sets this on a Cloud-Tasks dispatch and STRIPS it from
#                                        any external request → checking it is a spoof-proof "tasks only" gate.


def _require_task(request: Request) -> None:
    """Gate the `/_tasks/*` routes to Cloud Tasks. On App Engine the `X-AppEngine-QueueName` header is set
    by the platform on an internal task dispatch and STRIPPED from external traffic, so its presence proves
    the request came from Cloud Tasks — a public POST to an adopt route (which could otherwise poison the
    projection) is refused. The in-process test enqueuer sets the same header to exercise the handlers."""
    if _TASK_HEADER not in request.headers:
        raise HTTPException(status_code=403, detail="tasks only")


# ---- wiring -------------------------------------------------------------------------------------
def add_cascade_routes(
    app: FastAPI,
    *,
    repository: Any,
    store_factory: Callable[[str], Any],
    enqueuer: TaskEnqueuer,
    authorize_event: Callable[[Any, Any, str, str], bool],
    project_delta: Callable[[Any, str, str], tuple[dict, list]],
    full_projection: Callable[[Any, str], dict],
    alarm: Optional[Callable[[str], Any]] = None,
    derive_public_posts: Optional[Callable[..., tuple]] = None,
    write_public_posts: Optional[Callable[..., int]] = None,
    delta_rows: Optional[Callable[..., dict]] = None,
    full_rows: Optional[Callable[..., dict]] = None,
    landed_steps: Optional[Callable[..., list]] = None,
    is_keeper: Optional[Callable[[str], bool]] = None,
) -> None:
    """Mount the cascade routes.

    - `is_keeper(bearer) -> bool`: is this the Google identity token of the archive's own keeper? None: no such route.

    - `repository`: the index Repository (`refresh_paths`, `put_book`, `remove_book`, `root_kuri`,
      `apply_acl_snapshot`).
    - `store_factory(book_uuid) -> ContentStore`: the keyless content store for a book (GCS-backed).
    - `enqueuer`: a `TaskEnqueuer`.
    - `authorize_event(token, delegation, book_uuid, kuri) -> bool`: the R3 actant verdict, bound to the
      book + the kuri being adopted (the same wall `/ingest` + `/books/{book}/projection` use).
    - `project_delta` / `full_projection`: injected `content.index_refresh` primitives (keyless).
    - `derive_public_posts` / `write_public_posts`: the injected `content.public_feed` halves, kept apart
      so the reading half runs before the repository is written. None (the default) leaves the cascade
      exactly as it was — the feed projection is opt-in wiring, never a new failure mode for the path
      projection.
    - `delta_rows` / `full_rows` / `landed_steps`: the injected `content.index_refresh` FACTS primitives
      (IX1b). With both row functions wired the adopt carries every fact the keyless walk holds — `ytype`,
      `size`, the type ancestry — and, given the event's `commit_kuri`, stamps each changed row with the
      commit that changed it (one delta per landed commit, `landed_steps`). Its unreadable-base rebuild
      then PRUNES rather than `remove_book`s, so an unchanged path keeps its commits. Without them the
      lane is the paths-only one it was (which still blanks `ytype`/`size` — the erasure class
      `content.index_refresh`'s docstring names).
    """
    from content.index_refresh import supports_delta
    from content.reqauth import Delegation, RequestToken

    def _emit_alarm(msg: str) -> None:
        if alarm is not None:
            try:
                alarm(msg)
            except Exception:  # noqa: BLE001 — an alarm sink failure must not mask the work
                pass

    def _filed(book_uuid: str, root: str) -> None:
        """The change to `root` is dealt with, and so is every one reported before it: a later root holds what they brought. One
        reported after it still waits. Each row is cleared by its own kind, so overlapping tasks undo nothing of each other."""
        rows = [r for r in repository.integrity_alarms(book_uuid) if r["kind"].startswith(ADOPT_WAITING)]
        mine = next((r for r in rows if r["root_kuri"] == root), None)
        for r in rows:
            if mine and r["last_retry"] <= mine["last_retry"]:
                repository.clear_integrity_alarms(book_uuid, r["kind"])

    @app.get(PROJECTION_STATUS_ROUTE)
    def projection_status_route() -> dict:
        return projection_status(repository, time.time())

    @app.post(EVENT_ROUTE)
    def projection_event(req: ProjectionEventRequest) -> dict:
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        enqueued = 0
        for change in req.changes:
            # bind the signed push to THIS book + THIS root; actant verdict — uniform 403, no leak.
            if not (token.book == change.book_uuid
                    and token.kuri == change.to_root
                    and authorize_event(token, delegation, change.book_uuid, change.to_root)):
                raise HTTPException(status_code=403, detail="not authorized")
            task = {"book_uuid": change.book_uuid, "to_root": change.to_root}
            if change.commit_kuri:
                task["commit_kuri"] = change.commit_kuri
            repository.raise_integrity_alarm(book_uuid=change.book_uuid, channel_id=change.channel_id,
                                             root_kuri=change.to_root, missing_kuri="",
                                             kind=ADOPT_WAITING + change.to_root, at=time.time())
            enqueuer.enqueue(ADOPT_ROUTE, task)
            enqueued += 1
        return {"status": "accepted", "enqueued": enqueued}

    def _derive_feed(store, book_uuid, upserts, removals):
        """The feed verdict for a delta, or None when the feed is not wired. Raises (out of the adopt
        task, into its alarm + 500 + Cloud-Tasks retry) when the store could not be read."""
        if derive_public_posts is None:
            return None
        return derive_public_posts(store, book_uuid, upserts, removals)

    def _write_feed(book_uuid, feed):
        if feed is not None:
            write_public_posts(repository, book_uuid, *feed)

    facts_lane = delta_rows is not None and full_rows is not None

    def _adopt_paths(store, book_uuid, base, to_root, stamp=None):
        """Compute + apply the path delta WITHOUT stamping the root (root-last, Finding 3). Warm → delta;
        an unreadable base (pruned blobs) → a full rebuild at to_root (Finding 2, the escalation
        refresh_tree makes); cold → clear + full. Returns the change count.

        The public-feed projection is derived from the SAME delta (the seam `content.index_refresh` uses
        on the resident-watcher lane), so the Cloud-Tasks lane feeds one feed, not a second one that
        drifts. It rides INSIDE the adopt task, before the root is stamped, so the retry-on-raise +
        root-last self-healing covers the feed too.

        The feed derivation reads leaf bytes and can fail, and TWO independent choices here decide what
        that failure costs. Being exact about which does what, because a previous version of this comment
        was wrong in both directions:

        * ON THE WARM PATH, deriving before the write is UNIFORMITY, not protection. On the `refresh_tree`
          lane that same ordering IS correctness (it stamps the root in the same call, so deriving after
          would advance the root and make every retry an empty delta). Here root-last already provides it:
          a raise leaves the OLD root standing and Cloud Tasks re-runs the whole adopt from the same base.
          Kept so the two lanes read alike; not claimed as a guarantee.
        * TOGETHER, the fallback NOT catching a feed error and the COLD path deriving before `remove_book`
          prevent something considerably worse than cost. With neither — the shape this started as — a
          transient blip on ONE leaf reads as "the base tree is unreadable", the fallback runs
          `remove_book`, destroys the whole book's projection, re-projects it O(book), re-reads the same
          leaf and fails anyway, leaving `to_root`'s paths under the OLD root until a retry succeeds.
          EITHER guard alone closes it, which is exactly why neither can be justified on its own: the
          mutation that proves the pair has to remove both
          (`test_a_feed_read_blip_does_not_demolish_the_books_projection`). A one-leaf socket error must
          not be able to demolish a book's projection on its way to failing."""
        # `supports_delta`, not a bare `if base`: this repository is whatever the index service was
        # constructed with, and a wrapper (a tee over a push mirror) defines `refresh_paths` because it
        # can ROUTE one, which says nothing about whether every backend behind it can take a delta. The
        # same check the write-through and `refresh_tree` make, for the same reason.
        if facts_lane:
            return _adopt_rows(store, book_uuid, base, to_root, stamp)
        if base and supports_delta(repository):
            try:
                delta = project_delta(store, base, to_root)
            except Exception:  # noqa: BLE001 — base tree unreadable → full rebuild at to_root
                delta = None
            if delta is not None:
                upserts, removals = delta
                feed = _derive_feed(store, book_uuid, upserts, removals)
                repository.refresh_paths(book_uuid, root_kuri=None, upserts=upserts, removals=removals)
                _write_feed(book_uuid, feed)
                return len(upserts) + len(removals)
        paths = full_projection(store, to_root)
        feed = _derive_feed(store, book_uuid, paths, [])
        repository.remove_book(book_uuid)                     # clear any stale, then the full projection
        repository.refresh_paths(book_uuid, root_kuri=None, upserts=paths, removals=[])
        _write_feed(book_uuid, feed)   # `remove_book` cleared this book's rows; this rebuilds them
        return len(paths)

    def _facts_kwargs(rows, stamp, *, full: bool) -> dict:
        from content.index_refresh import row_fact_kwargs
        # a FULL upsert set (a rebuild) is not a delta: `fill_absent=False`, so it never stamps an old,
        # never-stamped row with this commit (`index.repository.row_facts`)
        return {"ytypes": rows["ytypes"], "sizes": rows["sizes"],
                **row_fact_kwargs(repository, rows["ancestry"], stamp,
                                  **({"fill_absent": False} if full else {}))}

    def _rebuild_rows(store, book_uuid, to_root):
        """The whole book at `to_root` as an upsert set PLUS the stale rows to remove — the rebuild both the
        adopt fallback and `reproject` use, instead of `remove_book`: `remove_book` would drop every row's
        commits and ancestry with it, while an upsert over a row at the same kuri keeps them."""
        rows = full_rows(store, to_root)
        held = set(repository.paths(book_uuid))
        return {**rows, "removals": sorted(held - set(rows["upserts"]))}

    def _adopt_rows(store, book_uuid, base, to_root, stamp):
        """`_adopt_paths` with every carried fact and the commit stamp (the IX1b lane). Same shape — delta
        when warm, a full rebuild on an unreadable base or a cold book, the feed derived before any write,
        root-last left to the caller — with ONE difference in the rebuild: it upserts the full set and
        REMOVES only the stale rows instead of `remove_book`-ing first. `remove_book` would drop every
        row's commits with it; an upsert over a row at the same kuri keeps them (`row_facts`). (It also
        closes the demolition window the feed ordering guards: nothing is ever deleted that the new tree
        still holds.)"""
        rows, full = None, False
        if base and supports_delta(repository):
            try:
                rows = delta_rows(store, base, to_root)
            except Exception:  # noqa: BLE001 — base tree unreadable → full rebuild at to_root
                rows = None
        if rows is None:
            rows, full = _rebuild_rows(store, book_uuid, to_root), True
        feed = _derive_feed(store, book_uuid, rows["upserts"], rows["removals"])
        repository.refresh_paths(book_uuid, root_kuri=None, upserts=rows["upserts"],
                                 removals=rows["removals"], **_facts_kwargs(rows, stamp, full=full))
        _write_feed(book_uuid, feed)
        return len(rows["upserts"]) + len(rows["removals"])


    @app.post(ADOPT_ROUTE)
    def adopt(req: AdoptRequest, request: Request) -> dict:
        _require_task(request)
        store = store_factory(req.book_uuid)
        base = repository.root_kuri(req.book_uuid)
        if base == req.to_root:
            _filed(req.book_uuid, req.to_root)
            return {"status": "current", "book_uuid": req.book_uuid}
        try:
            # One step per landed commit between the base and `to_root` when the event named the commit
            # head (IX1b) — each stamped with its own commit, all under the OLD root until `set_root`
            # below, so a crash mid-way re-runs every step from the same base and converges.
            steps = (landed_steps(store, base, req.to_root, req.commit_kuri)
                     if facts_lane and landed_steps is not None and req.commit_kuri
                     else [(base, req.to_root, None)])
            n, i = 0, 0
            while i < len(steps):
                frm, to, stamp = steps[i]
                try:
                    n += _adopt_paths(store, req.book_uuid, frm, to, stamp)
                except ContentError:
                    if i == len(steps) - 1:
                        raise
                    # an INTERMEDIATE tree is unreadable: collapse the rest into one step to `to_root`
                    # (stamped with the head) rather than 500 the task forever over a root nobody serves
                    steps = steps[:i] + [(frm, req.to_root, steps[-1][2])]
                    continue
                i += 1
        except ContentError as e:
            # The target tree could not be read. Discriminate by HEAD-checking the ROOT object (metadata
            # only, and only on this error path — a healthy adopt pays nothing):
            #   root ABSENT  → this content plane does not hold this book — the watcher pushed an event for
            #                  a book this index does not serve (or the root bytes never arrived). No retry
            #                  can fix that, so ACK the task (2xx, NON-retryable) and log; a 500 here just
            #                  storms `index-projection` for days .
            #   root PRESENT → entry point is there but a byte below it is missing/corrupt: a book we DO
            #                  serve, momentarily unreadable — stay FAIL-CLOSED (500 → retry, self-heals).
            if not store.has(req.to_root):
                logger.warning("adopt %s→%s: root absent from store — unserved, acking task (no retry)",
                               req.book_uuid, req.to_root)
                _emit_alarm(f"adopt {req.book_uuid}→{req.to_root}: root absent from store; unserved")
                _filed(req.book_uuid, req.to_root)
                return {"status": "unserved", "book_uuid": req.book_uuid}
            logger.warning("adopt %s→%s: target tree unreadable, left at %s",
                           req.book_uuid, req.to_root, base, exc_info=True)
            _emit_alarm(f"adopt {req.book_uuid}→{req.to_root}: target tree unreadable ({e}); left at {base}")
            raise HTTPException(status_code=500, detail="adopt failed") from e
        except Exception as e:  # noqa: BLE001 — any other failure is fail-closed, not a crash
            logger.warning("adopt %s→%s: failed, left at %s",
                           req.book_uuid, req.to_root, base, exc_info=True)
            _emit_alarm(f"adopt {req.book_uuid}→{req.to_root}: failed ({e}); left at {base}")
            raise HTTPException(status_code=500, detail="adopt failed") from e
        # Finding 3 — stamp the root LAST, only after every path has landed. A mid-adopt crash leaves the
        # OLD root standing, so the Cloud-Tasks retry re-applies + advances (self-healing) and a reader never
        # sees `to_root` with missing paths. Single-task by design: true multi-task fan-out needs a
        # completion protocol (a transactional batch counter, the last batch stamping root) — DEFERRED.
        # Assumes one writer per book per window (the resident
        # push-watcher is serial); Cloud Tasks' at-least-once + this idempotence make interleaving benign.
        repository.set_root(req.book_uuid, req.to_root)
        _filed(req.book_uuid, req.to_root)
        return {"status": "adopted", "book_uuid": req.book_uuid, "changes": n}

    @app.post(REPROJECT_ROUTE)
    def reproject(req: ReprojectRequest, request: Request) -> dict:
        _require_task(request)
        store = store_factory(req.book_uuid)
        if facts_lane:
            # The IX1b lane: the whole book with every carried fact, stale rows pruned rather than the book
            # removed — so a reproject KEEPS each unchanged row's commits and ancestry (and its ytype/size,
            # which the paths-only rebuild below blanks). No commit is named here, so a row whose kuri the
            # rebuild moves has its `changed_*` left unknown for the backfill, never guessed.
            try:
                rows = _rebuild_rows(store, req.book_uuid, req.root_kuri)
            except Exception as e:  # noqa: BLE001
                _emit_alarm(f"reproject {req.book_uuid}@{req.root_kuri}: full walk failed ({e})")
                raise HTTPException(status_code=500, detail="reproject walk failed") from e
            feed = _derive_feed(store, req.book_uuid, rows["upserts"], rows["removals"])  # before writes
            repository.refresh_paths(req.book_uuid, root_kuri=None, upserts=rows["upserts"],
                                     removals=rows["removals"], **_facts_kwargs(rows, None, full=True))
            _write_feed(req.book_uuid, feed)
            repository.set_root(req.book_uuid, req.root_kuri)     # root LAST
            _filed(req.book_uuid, req.root_kuri)
            return {"status": "reprojected", "book_uuid": req.book_uuid, "paths": len(rows["upserts"])}
        try:
            paths = full_projection(store, req.root_kuri)
        except Exception as e:  # noqa: BLE001
            _emit_alarm(f"reproject {req.book_uuid}@{req.root_kuri}: full walk failed ({e})")
            raise HTTPException(status_code=500, detail="reproject walk failed") from e
        feed = _derive_feed(store, req.book_uuid, paths, [])  # reads bytes: before any write
        repository.remove_book(req.book_uuid)                 # clear ALL existing paths
        repository.refresh_paths(req.book_uuid, root_kuri=None, upserts=paths, removals=[])  # root held
        _write_feed(req.book_uuid, feed)                      # the feed is re-derived too
        repository.set_root(req.book_uuid, req.root_kuri)     # root LAST
        _filed(req.book_uuid, req.root_kuri)
        return {"status": "reprojected", "book_uuid": req.book_uuid, "paths": len(paths)}

    @app.post(ACL_ROUTE)
    def acl_projection(req: AclProjectionRequest) -> dict:
        from content.index_sync import acl_snapshot_kuri
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        # Finding 1 — the token must bind to the ACL BODY, not just the signer. The R3 token signs only
        # (book, kuri, ts, nonce), so recompute the body digest and require token.kuri == it: a captured
        # trusted-pusher token then CANNOT be replayed with an attacker-authored ACL table (this Datastore
        # table is the chain-free index's ONLY authoritative ACL source). Uniform 403, no leak.
        if token.kuri != acl_snapshot_kuri(req.channels, req.books, req.cursor):
            raise HTTPException(status_code=403, detail="not authorized")
        if not authorize_event(token, delegation, token.book, token.kuri):
            raise HTTPException(status_code=403, detail="not authorized")
        # Monotonic cursor — never apply a snapshot older than the applied one (stale-replay guard).
        cur = repository.acl_cursor()
        if cur and int(req.cursor.get("block_number", -1)) < int(cur.get("block_number", -1)):
            raise HTTPException(status_code=409, detail="stale acl cursor")
        channels = {int(cid): v for cid, v in req.channels.items()}
        repository.apply_acl_snapshot(channels=channels, books=req.books, cursor=req.cursor)
        return {"status": "acl_applied", "channels": len(channels), "books": len(req.books)}

    @app.post(HEARTBEAT_ROUTE)
    def acl_heartbeat(req: HeartbeatRequest) -> dict:
        # The cheap keep-warm for a membership-quiet chain — NO table rewrite, so an idle chain costs one
        # tiny POST per cycle instead of re-applying the whole snapshot. It carries the projector's TWO
        # opposite quiet signals, and the split is the correctness of the whole scheme:
        #
        #  - `block_number` SET  → the projector fetched the membership at `finalized_head` and CONFIRMED it
        #    equals the applied snapshot (the unchanged-snapshot fast path). The cursor may safely advance to
        #    that block, so `finalized_head − block_number` stays 0 on a live-but-quiet chain and the gate
        #    stays OPEN. Without this the cursor froze at the last membership CHANGE and lag grew unbounded
        #    until the gate fail-closed (the bug this fixes).
        #  - `block_number` NONE → heads-only: the cursor is already current, OR the projector HALTED on
        #    undecodable state. Refresh the heads + heartbeat (so a genuinely dead watcher is still caught by
        #    the age gauge) but DO NOT advance the block — a halt MUST let the lag gauge grow and fail closed.
        #
        # Trusted-pusher authed AND body-bound (token.kuri == the heartbeat digest), and the advance is
        # MONOTONIC (never regresses block or heads), so a captured heartbeat can't be replayed to advance
        # the cursor past what its signer legitimately asserted. A heartbeat never fabricates a cursor: with
        # no applied snapshot it is a no-op (the gate stays fail-closed until a real /acl/projection lands).
        import time as _t

        from content.index_sync import acl_heartbeat_kuri
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        if token.kuri != acl_heartbeat_kuri(req.finalized_head, req.chain_head, req.block_number):
            raise HTTPException(status_code=403, detail="not authorized")
        if not authorize_event(token, delegation, token.book, token.kuri):
            raise HTTPException(status_code=403, detail="not authorized")
        cur = repository.acl_cursor()
        if cur is None or int(cur.get("block_number", -1)) < 0:
            # never open the gate from nothing — a heartbeat only refreshes an already-applied projection.
            return {"status": "no_base", "advanced": False}
        now = _t.time()
        fin = max(int(cur.get("finalized_head", 0)), int(req.finalized_head))   # monotonic heads
        chain = max(int(cur.get("chain_head", 0)), int(req.chain_head))
        if req.block_number is not None:
            target = max(int(cur["block_number"]), int(req.block_number))       # monotonic block
            repository.advance_acl_cursor(cursor={
                "block_number": target, "block_hash": cur.get("block_hash", ""),
                "finalized_head": fin, "chain_head": chain, "updated_at": now})
            return {"status": "advanced", "block_number": target, "finalized_head": fin}
        repository.record_acl_heads(finalized_head=fin, chain_head=chain, updated_at=now)
        return {"status": "heads", "block_number": int(cur["block_number"]), "finalized_head": fin}

    @app.post(PAUSE_ROUTE)
    def acl_pause(req: PauseRequest) -> dict:
        # Dynamic chain: the pauser marks the ACL paused BEFORE stopping the node, so the fail-closed gate
        # serves the last-good ACL despite no heartbeat (a frozen chain's membership can't change). The next
        # heartbeat/apply on wake clears it. Trusted-pusher authed.
        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        if not authorize_event(token, delegation, token.book, token.kuri):
            raise HTTPException(status_code=403, detail="not authorized")
        repository.set_acl_paused(req.paused)
        return {"status": "paused" if req.paused else "resumed"}

    if is_keeper is not None:
        @app.post(KEEPER_PAUSE_ROUTE)
        def acl_keeper_pause(req: KeeperPauseRequest, authorization: str = Header(default="")) -> dict:
            # The keeper holds no chain key, so it cannot sign like the watcher. Google says who it is instead. It can set
            # this mark and nothing else: the access list itself still comes only from the watcher.
            kind, _, token = authorization.partition(" ")
            if kind.lower() != "bearer" or not token or not is_keeper(token):
                raise HTTPException(status_code=403, detail="not authorized")
            repository.set_acl_paused(req.paused)
            return {"status": "paused" if req.paused else "resumed"}
