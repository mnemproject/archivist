#!/usr/bin/env python3
"""The chain-watcher daemon — event-driven agent wake-ups + the block-digest index duties.

ONE process per machine, THREE duties (the latter two ride the BLOCK-DIGEST LISTENER — one
finalized-head subscription; each finalized block's EVENTS are read once and dispatched to registered
handlers, `bootstrap.block_events` — the generic plane future duties hook into. O(events) per block,
never O(channels)):

  - **hooks** (watchlist-driven): a single storage subscription over every channel in the watchlist
    (`subscribe_channel_roots`) runs each channel's hook when its anchored root changes — per-channel
    CUSTOM deliveries (e.g. a code book's rebuild receiver).
  - **custodian wake** (`--wake-webhook` + `--custodian`): the watchlist GENERALIZED — ANY in-scope
    channel's anchor POSTs one tick to the LOCAL DISPATCHER (`ops/wake-dispatch.py`), which knows what
    each channel is and routes the tick to the right processor (request processor, code-redeploy
    processor, …) or ignores it. The watcher stays a dumb chain sensor; the routing policy lives in
    the dispatcher's routes file. Nothing to file per channel — a new custodian channel wakes the
    moment the chain says it's yours.
  - **index duties** (`--index-db`, content node): the channel-ACL projection wholesale-applies only
    when a block carries a membership-relevant event (quiet ranges just advance its cursor — same
    fail-stop contract, no per-head snapshot fetch), and with `--store-ref` the #184 path→kuri
    refresh fires per anchor event (with a roots sweep on every (re)connect), keeping the master
    index current even for writers that don't push the projection themselves.

  wake:    watch-channels.py --custodian <ss58> [--custodian …] \
               --wake-webhook http://127.0.0.1:8071/tick --rpc wss://rpc.example.net   # custodian machine
  index:   watch-channels.py --index-db /opt/mnem-content/index.db --custodian <ss58> \
               --store-ref gs://<bucket> --rpc ws://10.0.0.6:9944   # content node (no hooks)
  daemon:  watch-channels.py --watchlist watchlist.json --state watch-state.sqlite \
               --rpc ws://127.0.0.1:9944 --rpc wss://rpc.example.net           # custom per-channel rows
  once:    watch-channels.py --watchlist watchlist.json --once        # single catch-up pass (cron/testing)
  render:  watch-channels.py --watchlist watchlist.json --dry-run     # print hooks instead of exec'ing

`--rpc` is ordered fallback: a resident authority lists its LOCAL node's loopback first and a remote
gateway last, so the watcher relies on remote RPC only while the local node is down (the skill's
dedicated-machine recommendation). The watchlist is a projection of the principal book's records — agent
records ∪ `watch_subscription` rows (`ops/regen-watchlist.py`); regenerate the file when they change —
the daemon re-reads it on every reconnect and heartbeat, so adding a service never means adding a daemon.
A target's delivery is either a spawned command (`hook`) or an HTTP webhook (`webhook`): the daemon POSTs
the canonical payload, HMAC-signed (`X-Mnem-Signature`) when the row's `hmac_key_env` names a key in this
process's environment, with 3 attempts/doubling backoff in a background thread per delivery.

Robustness is compare-roots / compare-cursors all the way down: durable watermarks (sqlite), a catch-up
pass at startup and after every reconnect, and an hourly heartbeat poll — the subscriptions are only the
latency optimization, so a dropped websocket delays a hook or a projection but never loses one. Hooks are
at-least-once and coalesced (one in flight per channel, latest root wins). The watcher only DETECTS and
WAKES agents; the never-auto-sign rule lives in the agents it wakes, unchanged.

Liveness (mummai, 2026-11-14 — a 134 s reconcile froze the ACL heartbeat and the index failed closed):
the path→kuri refresh runs on its OWN worker thread and connection (`_RefreshWorker`), so no reconcile can
hold up the ACL projection's heads + heartbeat; the listener's socket reads time out at `--head-timeout`
so a dead subscription re-dials inside the heartbeat bound; and the main thread SUPERVISES both threads
(`_Liveness`): a dead or wedged one is a stack dump + exit 75, for systemd's `Restart=` to recover.
`kill -USR1 <pid>` dumps every thread's stack to stderr without stopping anything."""
from __future__ import annotations

import argparse
import faulthandler
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
for _svc in ("mnembook", "bootstrap", "physical", "index", "content"):
    _p = os.path.join(_HERE, "..", "services", _svc)
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from bootstrap.watcher import (CoalescingRunner, InMemoryWatchState, SqliteWatchState,  # noqa: E402
                               Watcher, WatchTarget, load_watchlist, render_hook, sign_payload,
                               webhook_payload)

_RESYNC = ("resync", None)  # the subscription thread's "I reconnected — do a catch-up pass" signal


def _log(msg: str) -> None:
    print(f"[watch-channels] {msg}", flush=True)


def _open_index_repo(index_db, *, backend="sqlite", namespace=None):
    """The projection store the watcher FEEDS — sqlite (a node's own disk) or Datastore (the
    App Engine index's stateless store; the resident watcher on the node VM writes it
    cross-service). Mirrors index.runtime._build_repo so the writer and the index agree on the
    backend. Without a Datastore path here, an App Engine index's ACL projection has NO writer
    and every brokered read fails closed."""
    if backend == "datastore":
        from index.datastore_repository import DatastoreRepository, GoogleDatastoreClient
        return DatastoreRepository(GoogleDatastoreClient(namespace=namespace))
    from index.repository import SqliteRepository
    return SqliteRepository(index_db)


def _metrics_suffix(m) -> str:
    """Render the per-anchor refresh cost profile (`_IndexRefresher._refresh_book`'s `stats`) as a
    compact tail on the reconcile log line — the anchor→projection burst-latency instrument. The tell
    is `path=wholesale` (or `heads` ≫ the book's real delta) on a book that changed by one leaf: a
    transient base-read escalated an O(delta) refresh into an O(book) walk. No new log line — enriches
    the existing one, so it stays one line per anchor even under burst."""
    if not m:
        return ""
    return (f" [{m.get('path', '?')} up={m.get('upserts', 0)} rm={m.get('removals', 0)}"
            f" heads={m.get('leaf_heads', 0)} refresh={m.get('ms', '?')}ms"
            f" verify={m.get('verify_ms', '?')}ms]")


class _WebhookHandle:
    """A Popen-shaped handle over a webhook delivery THREAD, so `CoalescingRunner` reaps webhook targets
    exactly like subprocess hooks: `poll()` is None while the delivery is in flight, 0 on a 2xx, 1 when
    every attempt failed. 3 attempts with doubling backoff run INSIDE the thread — a flaky receiver
    retries without blocking the daemon's tick, and a final failure still resolves the handle (the channel
    frees for the next coalesced root; the missed wake heals on the receiver's own heartbeat/cursor —
    wakes are wakes, the book is the truth). Signed iff the target's `hmac_key_env` names an env var that
    exists here (custody pointer — the key bytes live only in the daemon's environment)."""

    _ATTEMPTS = 3

    def __init__(self, target, root):
        self._returncode = None
        threading.Thread(target=self._deliver, args=(target, root), daemon=True,
                         name=f"webhook-{target.channel_id}").start()

    def poll(self):
        return self._returncode

    def _deliver(self, target, root) -> None:
        payload = webhook_payload(target, root)
        headers = {"Content-Type": "application/json"}
        key = os.environ.get(target.hmac_key_env) if target.hmac_key_env else None
        if key:   # env var absent -> deliver unsigned, header omitted (never a made-up signature)
            headers["X-Mnem-Signature"] = "sha256=" + sign_payload(payload, key.encode("utf-8"))
        label = target.label or target.channel_id
        backoff = 1.0
        for attempt in range(1, self._ATTEMPTS + 1):
            try:
                req = urllib.request.Request(target.webhook, data=payload, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=15) as resp:
                    status = getattr(resp, "status", 200)
                if 200 <= status < 300:
                    _log(f"delivered {label}: {status} from {target.webhook}")
                    self._returncode = 0
                    return
                _log(f"delivery to {label} got {status} (attempt {attempt}/{self._ATTEMPTS})")
            except Exception as e:  # noqa: BLE001 — HTTPError/URLError/timeout: retry, then resolve failed
                _log(f"delivery to {label} failed: {e} (attempt {attempt}/{self._ATTEMPTS})")
            if attempt < self._ATTEMPTS:
                time.sleep(backoff)
                backoff *= 2
        self._returncode = 1


def _spawn_hook(target, root):
    if target.webhook:
        _log(f"deliver {target.label or target.channel_id}: POST {target.webhook}")
        return _WebhookHandle(target, root)
    argv = render_hook(target, root)
    _log(f"fire {target.label or target.channel_id}: {' '.join(argv)}")
    return subprocess.Popen(argv)


class _DryRunHandle:
    def poll(self):
        return 0


def _spawn_dry(target, root):
    if target.webhook:
        _log(f"would POST {target.webhook} channel={target.channel_id} root={root}")
    else:
        _log(f"would fire {target.label or target.channel_id}: {' '.join(render_hook(target, root))}")
    return _DryRunHandle()



# governance events that can move a channel in/out of a custodian's purview — the scope cache drops
# the entry and re-reads on next sight (rare events; one storage read to re-classify)
_SCOPE_INVALIDATING_EVENTS = frozenset({
    "ChannelMakerUpdated", "ChannelConfiguratorUpdated",
    "ChannelTransferAccepted", "ChannelTransferred",
})


class _ChannelScope:
    """`scope(cid) -> bool`: is this channel in the CUSTODIAN SET's purview? The block digest is
    chain-wide (that is how the events are seen at all), but each hook RECEIVER acts only on its
    custodian's channels — resolved ON-CHAIN (`Channels[cid].custodian`), never a hand-maintained
    list, so a newly created channel is in scope the moment the chain says so. Cached per channel;
    a governance event (`_SCOPE_INVALIDATING_EVENTS`) drops the cache entry via the dispatcher.
    An EMPTY custodian set = unscoped (a single-custodian chain — everything is yours)."""

    def __init__(self, book, custodians):
        self._book = book
        self._custodians = frozenset(str(c) for c in (custodians or ()))
        self._cache: dict[int, bool] = {}

    def allows(self, channel_id: int, *, custodian: str = None) -> bool:
        if not self._custodians:
            return True
        cid = int(channel_id)
        if custodian is not None:                     # caller already holds the field (the sweep)
            self._cache[cid] = str(custodian) in self._custodians
        elif cid not in self._cache:                  # lazy: one storage read, then cached
            self._cache[cid] = self._book.channel_custodian_of(cid) in self._custodians
        return self._cache[cid]

    __call__ = allows

    def reset(self) -> None:
        """Forget every classification (the next check re-reads or re-seeds). The refresh worker's sweep
        calls this first: its scope sees no governance events, so it must not carry a lazy read across
        sweeps."""
        self._cache.clear()

    def invalidate(self, _block_number: int, events: list) -> None:
        """Dispatcher hook: a governance event re-opens the channel's classification."""
        for ev in events:
            attrs = ev.attributes if isinstance(ev.attributes, (list, tuple)) else [ev.attributes]
            try:
                self._cache.pop(int(getattr(attrs[0], "value", attrs[0])), None)
            except (TypeError, ValueError, IndexError):
                self._cache.clear()                   # can't tell which channel — drop them all


def _decode_anchor_event(ev, block_number: int):
    """`(channel_id, to_kuri)` from a `ChannelCustodianMetadataUpdated` event, or None. Tolerant of
    attribute shapes (tuple/list live-verified; dict-of-fields on some substrate-interface versions)
    but LOUD on an undecodable one — silence would degrade an event-driven duty to its catch-up
    cadence with nothing in the log to say so."""
    from mnembook.client import decode_kuri
    raw = ev.attributes
    if isinstance(raw, dict):
        attrs = list(raw.values())
    elif isinstance(raw, (list, tuple)):
        attrs = list(raw)
    else:
        attrs = [raw]
    if len(attrs) >= 3:
        try:
            return int(getattr(attrs[0], "value", attrs[0])), decode_kuri(attrs[2])
        except (TypeError, ValueError):
            pass
    _log(f"anchor event attributes undecodable at block {block_number} ({str(raw)[:80]!r}); "
         f"the catch-up compare heals")
    return None


def _accumulate_anchors(pending: dict, book, scope: "_ChannelScope", block_number: int,
                        events: list) -> None:
    """Fold a block's anchor events into `pending` (book_uuid → {cid, root, block, anchors}): each
    in-scope book keeps its LATEST anchored root across a digested range, so the range end refreshes it
    once. Shared by `_IndexRefresher.on_anchor_events` and the digest-side `_AnchorAccumulator`."""
    for ev in events:
        decoded = _decode_anchor_event(ev, block_number)
        if decoded is None:
            continue
        cid, root = decoded
        if not scope.allows(cid):                     # another custodian's channel — not this index's
            continue
        book_uuid = book.book_uuid_of(cid)
        if not (book_uuid and root):
            continue
        prev = pending.get(book_uuid)
        anchors = (prev["anchors"] + 1) if prev else 1
        # last block in the range wins — the anchored root advances monotonically per book
        pending[book_uuid] = {"cid": cid, "root": root, "block": block_number, "anchors": anchors}


class _AnchorAccumulator:
    """The DIGEST-SIDE half of the path→kuri refresh: collect a range's anchors (cheap — event decode plus
    one cached `book_uuid_of` read on the listener's own connection) and hand them to the refresh worker
    at range end (`take`). The refresh itself never runs on the digest thread — see `_RefreshWorker`."""

    def __init__(self, book, scope: "_ChannelScope"):
        self._book = book
        self._scope = scope
        self._pending: dict = {}

    def on_anchor_events(self, block_number: int, events: list) -> None:
        _accumulate_anchors(self._pending, self._book, self._scope, block_number, events)

    def take(self) -> dict:
        pending, self._pending = self._pending, {}
        return pending


class _WakeHook:
    """The custodian WAKE — the watchlist GENERALIZED: fire ONE default delivery (the processor's
    `/tick` webhook) for ANY in-scope channel's anchor. Watching a new custodian channel is nothing
    to configure — a channel wakes the receiver the moment the chain says it is yours (`--custodian`
    scope, `Channels[cid].custodian`). A channel with an explicit watchlist row is SKIPPED — the
    row's delivery owns it (e.g. a code book's rebuild receiver overriding the generic wake).

    Same at-least-once discipline as the hook plane (`bootstrap.watcher`): durable per-channel
    watermarks (fire THEN advance), CoalescingRunner delivery (one in flight per channel, latest
    root wins), and a (re)connect catch-up compare off the roots snapshot. A failed delivery does
    not roll the watermark back — wakes are wakes; the receiver's own cursor/heartbeat is the
    truth, so a missed POST costs latency, never a lost request."""

    def __init__(self, webhook: str, scope: "_ChannelScope", state, runner, skip=()):
        self._webhook = webhook
        self._scope = scope
        self._state = state
        self._runner = runner
        self._skip = frozenset(int(c) for c in skip)

    def _compare(self, channel_id: int, root, custodian=None) -> None:
        cid = int(channel_id)
        if not root or cid in self._skip:
            return
        if not self._scope.allows(cid, custodian=custodian):
            return
        if self._state.last_seen(cid) == root:
            return
        self._runner.fire(WatchTarget(channel_id=cid, label=f"custodian-wake:{cid}",
                                      webhook=self._webhook), root)
        self._state.advance(cid, root)                # fire THEN advance (at-least-once)

    def on_anchor_events(self, block_number: int, events: list) -> None:
        for ev in events:
            decoded = _decode_anchor_event(ev, block_number)
            if decoded is not None:
                self._compare(*decoded)

    def catch_up(self, roots: dict) -> None:
        """(Re)connect compare off the roots snapshot: wake every in-scope channel whose anchored
        root moved past its watermark while the listener was down/disconnected."""
        for cid, entry in sorted(roots.items()):
            self._compare(cid, entry.get("root"), custodian=entry.get("custodian"))


class _ProgressProxy:
    """A transparent stand-in for the store / repo / chain client a reconcile works through: every METHOD
    call first reports progress (`on_call`), then delegates. Attributes pass through untouched.

    This is how the refresh watchdog measures PROGRESS rather than wall time without threading a callback
    through `content.index_refresh`: a reconcile is a long run of individually-bounded calls (GCS reads
    and HEADs — `MNEM_GCS_TIMEOUT`; Datastore RPCs; chain reads — the ws read timeout), so a healthy one
    calls in here continuously however big the book, and a call that hangs stops the calls."""

    __slots__ = ("_inner", "_on_call")

    def __init__(self, inner, on_call):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_on_call", on_call)

    def __getattr__(self, name):
        attr = getattr(self._inner, name)             # AttributeError passes through: hasattr() stays honest
        if not callable(attr) or name.startswith("__"):
            return attr
        on_call = self._on_call

        def _call(*args, **kwargs):
            on_call()
            return attr(*args, **kwargs)
        return _call

    def __setattr__(self, name, value):   # writes land on the real object (tests patch a repo method)
        setattr(self._inner, name, value)

    def __delattr__(self, name):
        delattr(self._inner, name)


def _progress_repo(repo, on_call):
    """The refresher's repo, reporting progress at RPC granularity. One top-level repo call can be a long
    run of RPCs: on Datastore, `put_book` / `refresh_paths` commit one entity per path, so a wholesale of a
    100k-path book is ONE repo call lasting many minutes while it advances steadily. Wrapping only the
    repo would freeze the progress clock for that whole call — the watchdog would kill a healthy refresh,
    and since the root is written last, the restart's sweep would re-plan the same wholesale and die
    again. So the repo's own storage client (`DatastoreRepository.client`) is wrapped first: every RPC is
    progress. (SQLite has no such client: its writes are local, one transaction, no network.)"""
    inner = getattr(repo, "client", None)
    if inner is not None and not callable(inner) and not isinstance(inner, _ProgressProxy):
        try:
            repo.client = _ProgressProxy(inner, on_call)
        except AttributeError:   # a slotted/frozen repo: top-level calls still report progress
            pass
    return _ProgressProxy(repo, on_call)


class _HeadUnreadable(Exception):
    """The channel's commit head could not be READ (an RPC/socket failure), as opposed to a channel that
    has no commit yet (`channel_commit_head` answers None for that). The refresh waits for the head
    rather than run without it — see `_IndexRefresher._refresh_book`."""


class _IndexRefresher:
    """Duty №1b — the #184 path→kuri refresh, CHAIN-WIDE: keep the master index's lookup-path
    projection current for EVERY bound channel, fed by `ChannelCustodianMetadataUpdated` events off
    the block-digest listener (O(anchors), never O(channels)), with a roots SWEEP (one `query_map` of
    every channel's root, diffed against the index's own roots) as the (re)connect catch-up. This is
    the backstop for writers that don't wire the write-through `index_pusher` — tier-1 runtimes,
    one-off custodian tooling — so their anchors reach the master index without a manual
    `sync-index-projection.py push`. Best-effort + self-healing (`refresh_tree` diffs from the
    index's ACTUAL current root, so a missed anchor is made good by the next anchor or sweep) — the
    OPPOSITE discipline from the ACL projector, which is why they share no error path. `store_ref` is
    `gs://bucket[/prefix]` (the master content bucket) or a local directory; `store_for_book` = THE
    one copy of the physical layout (shared with the reaper) — a layout drift between this reader and
    the runtime writer would refresh from an empty-looking tree.

    One class of failure is NOT best-effort: a refresh that fails because the anchored tree references
    content ABSENT from the store (`RefreshIntegrityError` — a missing leaf blob the verify pass HEADed,
    or an unreadable tree). That is DETERMINISTIC data loss, not a blip the next sweep heals, so it is
    PERSISTED as an integrity alarm in the index db (`GET /integrity/status` — the surface the infra
    loop files a custodian `message` on) and cleared only when a later refresh of that book succeeds.
    Everything else (an RPC/GCS blip, a locked db) stays a log line: transient by construction.

    A refresh that LANDS also runs the POLICY-AWARE verifier (`content.verify_book`, rollout step 5 —
    docs/channel-commit-policy.md §verification) over the anchored state: on a Content/Detailed channel
    every manifest kuri of the newest commits must have an on-chain arikuri, on Minimal nothing beyond
    root+commit is expected — the false-all-clear fix. Violations persist as `policy-*` integrity alarms
    on the same surface (deterministic, like data loss: a promise the chain can no longer keep is not
    healed by retry). The walk is BOUNDED per anchor (`_VERIFY_COMMIT_WINDOW` newest commits — the
    incremental check; accession fixity owns the exhaustive full-history pass), and runs KEYLESS: the
    sealed `/policy/commit` residue is unreadable here, so a book using `path_overrides` on a batching
    tier over-reports (pass the book policy wherever the key is available — `Stack.verify_book`)."""

    _VERIFY_COMMIT_WINDOW = 8   # newest commits verified per anchor; self-healing across anchors
    #: Seconds before each retry of a book whose refresh waited for an unreadable commit head (the last
    #: repeats). Retries run on the refresh worker (`next_due` / `take_due`); a newer anchor or a sweep
    #: supersedes a waiting retry.
    _DEFER_SECONDS = (15, 30, 60, 120, 300)

    def __init__(self, book, index_db: str, store_ref: str, scope: "_ChannelScope",
                 *, backend: str = "sqlite", namespace=None):
        from _content_plane_gcs import store_for_book  # ops/ is sys.path[0] when run as a script
        # every store/repo/chain call reports refresh PROGRESS to the watchdog (`_ProgressProxy`) — a
        # no-op until the daemon sets `liveness`
        self._book = _ProgressProxy(book, self._progress)
        self._store_ref = store_ref
        self._store_for_book = lambda ref, book_uuid: _ProgressProxy(store_for_book(ref, book_uuid),
                                                                     self._progress)
        self._repo = _progress_repo(_open_index_repo(index_db, backend=backend, namespace=namespace),
                                    self._progress)
        self._scope = scope   # the index only cares about ITS custodian's channels — nothing else
        self._pending: dict = {}   # book_uuid → {cid, root, block, anchors} accumulated across a
        #                            digested range, flushed ONCE per book at range end (coalescing)
        self.liveness = None       # a `_Liveness` (the daemon's refresh worker): every store/repo/chain
        #                            call is progress, so the stall bound measures a HUNG call, not a big book
        self._deferred: dict = {}  # book_uuid → {cid, root, block, anchors, due}: refreshes waiting for
        #                            a readable commit head (`_defer`); only the worker thread touches it
        self._defer_tries: dict = {}   # book_uuid → consecutive waits, for the backoff

    def _progress(self) -> None:
        if self.liveness is not None:
            self.liveness.refresh_progress()

    def finalized_now(self):
        """The finalized head NOW (for the anchor-lag check), or None. The worker may run a job well after
        it was queued, so the lag is measured against current finality, not the finality at hand-off."""
        try:
            return self._book.finalized_head()[0]
        except Exception:  # noqa: BLE001 — no finality surface / RPC blip: the caller falls back
            return None

    def _refresh_book(self, cid: int, book_uuid: str, root: str, block_number=None):
        """One book's anchor duty — RECONCILE under the two-head model (channel-commit-policy step
        4, `content.checkpoint.reconcile_anchor`): a finality flip when the anchor is on the serving
        history (the projection keeps serving the pending tail), a verified catch-up when it is
        ahead, a chain-wins rebuild + quarantined tail on divergence. The listener dispatches per
        FINALIZED block, so the anchored head recorded here is GRANDPA-gated by construction. A
        repo without the two-head surface degrades to the plain verified refresh inside reconcile."""
        from content.checkpoint import reconcile_anchor
        # THE HEAD IS READ OR THE REFRESH WAITS. Without it the rows project with no commit stamp, and
        # nothing revisits them: the next refresh diffs from the new root (mnembyte request 614fc34f,
        # 2026-12-02, landed unstamped and the custodian console could not decide it). On a book with a
        # serving head it was worse: `reconcile_anchor` read the missing commit as a DIVERGENCE. A
        # client with no commit-thread surface at all (AttributeError) still refreshes without one, as
        # before; a channel with no commit yet answers None, which is not a failure.
        try:
            anchored_commit = self._book.channel_commit_head(cid)
        except AttributeError:
            anchored_commit = None
        except Exception as e:  # noqa: BLE001 — RPC/socket: unreadable now, not absent
            raise _HeadUnreadable(f"commit head of channel {cid} unreadable: {e}") from e
        stats: dict = {}
        t0 = time.time()
        out = reconcile_anchor(self._store_for_book(self._store_ref, book_uuid), self._repo,
                               book_uuid, cid, anchored_root=root,
                               anchored_commit=anchored_commit, block_number=block_number,
                               at=time.time(), stats=stats)
        stats["ms"] = round((time.time() - t0) * 1000)
        if isinstance(out, dict):           # attach the refresh cost profile for the per-anchor log line
            out["metrics"] = stats          # {path, upserts, removals, leaf_heads, ms} — diagnostic only
        return out

    def _refresh_checked(self, cid: int, book_uuid: str, root: str, block_number=None):
        """One book's reconcile with the failure CLASSIFICATION: returns the reconcile outcome dict,
        or None when it did not land (alarmed or transient — the caller skips its success logging).

        Wall-timed for the Stage-3 watcher stats: the outcome maps onto the SAME branches this method
        already computes — `RefreshIntegrityError` → alarmed, generic Exception → transient,
        `case == "diverged"` → diverged, else ok. The stat write is BEST-EFFORT (try/except log-only):
        an instrumentation failure must never touch the refresh discipline."""
        from content.index_refresh import RefreshIntegrityError
        if self.liveness is not None:
            self.liveness.refresh_busy(True, label=f"channel {cid} book {book_uuid}")
        t0 = time.time()
        out = None
        outcome = "ok"
        try:
            try:
                out = self._refresh_book(cid, book_uuid, root, block_number=block_number)
            except _HeadUnreadable as e:
                outcome = "transient"
                self._defer(cid, book_uuid, root, block_number, str(e))
                return None
            except RefreshIntegrityError as e:
                outcome = "alarmed"
                now = time.time()
                for kuri in (e.missing or [""]):   # '' = unreadable_tree (no kuri to name)
                    self._repo.raise_integrity_alarm(book_uuid=book_uuid, channel_id=cid,
                                                     root_kuri=e.root_kuri, missing_kuri=kuri,
                                                     kind=e.kind, at=now)
                _log(f"ALARM: integrity — channel {cid} book {book_uuid}: {e} (deterministic — data-loss "
                     f"risk, NOT healed by retry; persisted to GET /integrity/status, clears when the "
                     f"bytes are restored or a good root anchors)")
                return None
            except Exception as e:  # noqa: BLE001 — transient (RPC/GCS blip, locked db): the next
                # anchor/sweep re-diffs — the original best-effort discipline, log-only on purpose
                outcome = "transient"
                _log(f"index refresh failed for channel {cid} ({e}); healed by the next anchor/sweep")
                return None
            if out.get("case") == "head_unknown":
                # no head and the anchored root is not on the serving history: nothing was written
                outcome = "transient"
                self._defer(cid, book_uuid, root, block_number,
                            "anchored root not on the serving history and no commit head to place it")
                return None
            self._defer_tries.pop(book_uuid, None)        # it ran with its head: the backoff starts over
            if out.get("case") == "diverged":
                # reconcile already rebuilt chain-side + quarantined the tail + raised the divergence
                # alarm (operator-cleared after review, not healed by the next refresh) — say so loudly
                outcome = "diverged"
                _log(f"ALARM: divergence — channel {cid} book {book_uuid}: chain anchored off the "
                     f"serving history; projection rebuilt at the anchored root, "
                     f"{out.get('quarantined', 0)} pending commit(s) quarantined for audit")
                return out
            return self._verify_and_clear(cid, book_uuid, root, out)
        finally:
            # Stage-3 stat: wall-clock + classified outcome, per channel. Best-effort — the refresh's
            # correctness never depends on the gauge landing.
            try:
                self._repo.record_refresh_stat(
                    cid, book_uuid, at=t0, duration_s=time.time() - t0,
                    paths_changed=out.get("paths") if isinstance(out, dict) else None,
                    outcome=outcome)
            except Exception as e:  # noqa: BLE001 — instrumentation must never break the discipline
                _log(f"refresh-stat write failed for channel {cid} ({e}); refresh itself unaffected")

    def _defer(self, cid: int, book_uuid: str, root: str, block_number, why: str) -> None:
        """Queue `book_uuid`'s refresh to `root` for a retry on the backoff (`_DEFER_SECONDS`)."""
        tries = self._defer_tries.get(book_uuid, 0)
        self._defer_tries[book_uuid] = tries + 1
        delay = self._DEFER_SECONDS[min(tries, len(self._DEFER_SECONDS) - 1)]
        self._deferred[book_uuid] = {"cid": cid, "root": root, "block": block_number, "anchors": 1,
                                     "due": time.monotonic() + delay}
        _log(f"index refresh WAITS for channel {cid} book {book_uuid}: {why}; retrying in {delay}s "
             f"(not projecting without its commit: the rows would stay unstamped)")

    def next_due(self):
        """Seconds until the earliest waiting refresh is due (0 when one already is), or None."""
        if not self._deferred:
            return None
        return max(0.0, min(d["due"] for d in self._deferred.values()) - time.monotonic())

    def take_due(self) -> dict:
        """The waiting refreshes that are due, removed and shaped as `flush_pending` input."""
        now = time.monotonic()
        due = {b: d for b, d in self._deferred.items() if d["due"] <= now}
        for b in due:
            del self._deferred[b]
        return {b: {k: v for k, v in d.items() if k != "due"} for b, d in due.items()}

    def _verify_and_clear(self, cid: int, book_uuid: str, root: str, out):
        """The landed-refresh tail (verify + kind-scoped alarm clears), factored out of
        `_refresh_checked` so the timing/stat wrapper owns a single try/finally around the whole body."""
        vt0 = time.time()
        verified = self._verify_policy(cid, book_uuid, root)
        if isinstance(out, dict):
            out.setdefault("metrics", {})["verify_ms"] = round((time.time() - vt0) * 1000)
        if not verified:
            return out   # refresh landed, but the book does NOT verify — alarms raised, nothing cleared
        # KIND-SCOPED clears (step 4 F7 + step 5): a healthy refresh + clean verify clears the
        # deterministic data-loss kinds (missing_leaf/unreadable_tree) AND the policy-* kinds the
        # verify just proved resolved — but NEVER the operator-only `divergence` (returned above) or
        # the lag lane's `anchor_lag` (check_lag's own kind).
        cleared = self._repo.clear_integrity_alarms(book_uuid, kind="missing_leaf") \
            + self._repo.clear_integrity_alarms(book_uuid, kind="unreadable_tree") \
            + sum(self._repo.clear_integrity_alarms(book_uuid, kind=k)
                  for k in {a.get("kind") for a in self._repo.integrity_alarms(book_uuid)
                            if str(a.get("kind") or "").startswith("policy-")})
        if cleared:
            _log(f"integrity alarm(s) cleared for channel {cid} book {book_uuid} "
                 f"({cleared} row(s)) — refresh healthy again")
        return out

    def check_lag(self, cid: int, book_uuid: str, finalized_block) -> None:
        """The re-thresholded staleness alarm (step 4): serving ahead of anchored is HEALTHY on a
        checkpointing channel — alarm only when the anchor runs more than the channel's on-chain
        `max_anchor_lag` blocks behind finality. The chain policy is read only when a pending tail
        actually exists (one storage read per lagging book, not per channel)."""
        heads = self._repo.book_heads(book_uuid) if hasattr(self._repo, "book_heads") else None
        if not heads or finalized_block is None:
            return
        from content.checkpoint import check_anchor_lag
        max_lag = None
        if heads.get("serving_commit_kuri") and \
                heads["serving_commit_kuri"] != heads.get("anchored_commit_kuri"):
            try:
                max_lag = self._book.channel_commit_policy(cid).get("max_anchor_lag")
            except Exception:  # noqa: BLE001 — no policy surface: nothing to threshold against
                return
        lag = check_anchor_lag(self._repo, book_uuid=book_uuid, channel_id=cid,
                               max_anchor_lag=max_lag, finalized_block=finalized_block,
                               at=time.time())
        if lag is not None:
            _log(f"ALARM: anchor lag — channel {cid} book {book_uuid}: anchored head {lag} blocks "
                 f"behind finality (> max_anchor_lag {max_lag}); persisted to GET /integrity/status,"
                 f" clears when the committer anchors")

    def _verify_policy(self, cid: int, book_uuid: str, root: str) -> bool:
        """THE policy-aware verification (rollout step 5): one `verify_book` over the anchored state,
        bounded to the newest commits. Violations → persisted `policy-<kind>` alarms (deterministic —
        same posture as RefreshIntegrityError); True (clean) lets the caller clear the book's alarms.
        A verifier that itself errors is TRANSIENT (log-only, verdict True) — never block the clear
        path on an RPC blip, the next anchor re-verifies."""
        try:
            from content.verify_book import verify_book
            report = verify_book(self._book, self._store_for_book(self._store_ref, book_uuid),
                                 cid, book_uuid=book_uuid,
                                 max_commits=self._VERIFY_COMMIT_WINDOW)
        except Exception as e:  # noqa: BLE001 — transient (RPC/GCS blip): the next anchor re-verifies
            _log(f"policy verify skipped for channel {cid} ({e}); the next anchor re-verifies")
            return True
        if report.ok:
            return True
        now = time.time()
        for v in report.violations:
            for kuri in (v.get("kuris") or [""]):
                self._repo.raise_integrity_alarm(book_uuid=book_uuid, channel_id=cid,
                                                 root_kuri=root, missing_kuri=kuri,
                                                 kind=f"policy-{v['kind']}", at=now)
        kinds = ", ".join(sorted({v["kind"] for v in report.violations}))
        _log(f"ALARM: policy — channel {cid} book {book_uuid} (granularity {report.granularity}): "
             f"{kinds} — the chain-declared commit-policy invariants do not hold (deterministic; "
             f"persisted to GET /integrity/status, clears when the book verifies clean)")
        return False

    def on_anchor_events(self, block_number: int, events: list) -> None:
        """Dispatcher handler for the anchor event — attributes are (channel_id, from_kuri, to_kuri).
        Does NOT refresh here: it ACCUMULATES each in-scope book's LATEST anchored root across the
        digested range (`flush_range` does the one refresh per book at range end). Under a burst that
        anchors the same book every block (loops streaming), this collapses N anchors into ONE O(delta)
        refresh to the latest root — and because `refresh_tree` diffs the index's current root to that
        latest root, every leaf added across the coalesced span is still HEAD-verified (the
        `RefreshIntegrityError` / `/integrity/status` guarantee is untouched; we skip redundant
        INTERMEDIATE refreshes, never a leaf check). Tolerant per event: an undecodable one is skipped
        loudly (`_decode_anchor_event`), never raised past the dispatcher."""
        _accumulate_anchors(self._pending, self._book, self._scope, block_number, events)

    def flush_range(self, meta: dict = None) -> None:
        """Range-end hook: refresh each book accumulated this digested range ONCE, to its latest
        anchored root — the coalesced flush. In steady state (one anchor in the range) this is one
        refresh, identical to the per-anchor path; under burst catch-up it is one refresh instead of
        many. Each book is independent, so one book's failure never blocks another's flush."""
        pending, self._pending = self._pending, {}
        self.flush_pending(pending, (meta or {}).get("fin_number"))

    def flush_pending(self, pending: dict, finalized_block=None) -> None:
        """Refresh each accumulated book once (`flush_range`'s body). The daemon's refresh WORKER calls
        this with the anchors the digest thread handed over, so a reconcile of any length runs off the
        thread that keeps the ACL projection and its heartbeat current."""
        for book_uuid, p in sorted(pending.items()):
            # Per-book isolation: `_pending` is already cleared, so an uncaught raise here (e.g. a
            # transient `book_heads`/lag read in `check_lag`) would skip every not-yet-flushed book in
            # this range while the cursor still advances — leaving them stale until their next anchor /
            # a sweep. Contain each book so one failure never skips the rest (the stated independence).
            try:
                cid, root, block, anchors = p["cid"], p["root"], p["block"], p["anchors"]
                self._deferred.pop(book_uuid, None)       # this root is newer than any waiting retry
                out = self._refresh_checked(cid, book_uuid, root, block_number=block)
                if out:
                    coalesced = f", coalesced {anchors} anchors → 1" if anchors > 1 else ""
                    _log(f"index reconcile: channel {cid} → {out['case']}"
                         f"{' (' + str(out['paths']) + ' path changes)' if out.get('paths') else ''} "
                         f"(block {block}{coalesced}){_metrics_suffix(out.get('metrics'))}")
                self.check_lag(cid, book_uuid, finalized_block)   # an anchor usually CLEARS the lag alarm
            except Exception as e:  # noqa: BLE001 — heals on this book's next anchor / a reconnect sweep
                _log(f"index reconcile: book {book_uuid} (channel {p.get('cid')}) flush failed ({e}); "
                     f"the other books in this range still flushed — retries on its next anchor / a sweep")

    def sweep(self, roots: dict = None, finalized_block=None) -> int:
        """The catch-up pass: every channel's on-chain root (+ custodian, for the scope test — no
        extra reads) in ONE `query_map`, reconcile only the IN-SCOPE movers (chain root ≠ the
        index's ANCHORED view) — under two heads the compare is against the anchored root, not the
        serving projection (which legitimately runs ahead on a checkpointing channel). Every
        in-scope bound book also gets the anchor-lag check when `finalized_block` is known. Run on
        every (re)connect and oversized gap; `roots` lets the listener share one snapshot across
        the duties that catch up together (the refresh + the wake)."""
        sweep_t0 = time.time()
        self._scope.reset()   # re-classify from THIS snapshot; never trust a lazy read from a past sweep
        try:
            if roots is None:
                roots = self._book.channel_roots_snapshot()
            books = self._book.books_snapshot()
        except Exception as e:  # noqa: BLE001 — best-effort: the next (re)connect sweeps again
            _log(f"refresh sweep skipped (snapshot failed: {e})")
            return 0
        by_channel = {int(ch): b for b, ch in books.items()}
        self._deferred.clear()   # this snapshot is newer than every waiting retry; a mover whose head
        #                          still cannot be read waits again (`_refresh_checked`)
        moved = 0
        for cid, entry in sorted(roots.items()):
            root = entry.get("root")
            if not self._scope.allows(cid, custodian=entry.get("custodian")):
                continue                              # another custodian's channel
            book_uuid = by_channel.get(cid)
            if not (book_uuid and root):
                continue
            heads = (self._repo.book_heads(book_uuid)
                     if hasattr(self._repo, "book_heads") else None)
            anchored_view = (heads or {}).get("anchored_root_kuri") or self._repo.root_kuri(book_uuid)
            if anchored_view != root:
                out = self._refresh_checked(cid, book_uuid, root,   # one bad book must not stop
                                            block_number=finalized_block)   # the sweep
                if out is not None:
                    moved += 1
                    _log(f"sweep reconciled channel {cid}: {out['case']}")
            self.check_lag(cid, book_uuid, finalized_block)
        # Stage-3 sweep stat: this catch-up pass's wall-time + counts. Best-effort — the sweep's
        # correctness never depends on the gauge landing.
        try:
            self._repo.record_sweep_stat(at=sweep_t0, duration_s=time.time() - sweep_t0,
                                         books_refreshed=moved, channels_scanned=len(roots))
        except Exception as e:  # noqa: BLE001 — instrumentation must never break the discipline
            _log(f"sweep-stat write failed ({e}); sweep itself unaffected")
        return moved


class _RefreshWorker:
    """Runs the path→kuri refresh (range flushes + catch-up sweeps) on its OWN thread with its OWN chain
    connection and repo — never on the block-digest thread.

    Why (mummai, 2026-11-14): a 1,916-file codebook push made one reconcile take 134 s. It ran inside the
    finalized-head subscription callback — the same thread, and the same websocket, as the ACL projection,
    which is the ONLY writer of the heads + heartbeat the index's fail-closed `AclTableView` reads. For
    those 134 s no heartbeat was written (index bound: 90 s → every signed `/list` 403s), and the
    subscription socket went unread. Here the digest thread only hands work over; the ACL projection keeps
    applying block by block however long a reconcile takes.

    ORDER is preserved, which is what makes the hand-off safe: a sweep's roots snapshot is newer than any
    anchor queued before it, so `request_sweep` DROPS those (the sweep covers every in-scope book) and
    anchors queued after it run after it. One book's queued anchors coalesce to its latest root (summed
    `anchors`), exactly like the old in-range coalescing. `make_refresher()` is called IN the worker thread
    (its connection belongs to that thread); a failed build keeps the queued work and retries."""

    def __init__(self, make_refresher, *, retry_seconds: float = 5.0, max_retry_seconds: float = 60.0):
        self._make = make_refresher
        self._retry = float(retry_seconds)
        self._max_retry = max(float(max_retry_seconds), self._retry)
        self._cv = threading.Condition()
        self._pending: dict = {}
        self._fin = None
        self._sweep = None
        self.thread = threading.Thread(target=self._run, daemon=True, name="index-refresh")

    def start(self) -> "_RefreshWorker":
        self.thread.start()
        return self

    def submit(self, pending: dict, finalized_block=None) -> None:
        if not pending:
            return
        with self._cv:
            self._merge(pending)
            if finalized_block is not None:
                self._fin = finalized_block
            self._cv.notify()

    def request_sweep(self, roots: dict, finalized_block=None) -> None:
        with self._cv:
            self._sweep = (roots, finalized_block)
            self._pending = {}           # superseded: the snapshot is newer than every queued anchor
            if finalized_block is not None:
                self._fin = finalized_block
            self._cv.notify()

    def _merge(self, pending: dict) -> None:
        for book_uuid, p in pending.items():
            prev = self._pending.get(book_uuid)
            self._pending[book_uuid] = dict(p, anchors=p.get("anchors", 1)
                                            + (prev.get("anchors", 1) if prev else 0))

    def _take(self, timeout=None):
        """The next job; with `timeout`, returns an EMPTY job when nothing was queued by then (a waiting
        refresh of the refresher's is due — `_run` collects it)."""
        with self._cv:
            while self._sweep is None and not self._pending:
                if not self._cv.wait(timeout) and timeout is not None:
                    break
            job = (self._sweep, self._pending, self._fin)
            self._sweep, self._pending = None, {}
            return job

    def _requeue(self, sweep, pending, fin) -> None:
        """Put a job that never ran back, UNDER anything queued since (newer wins). A sweep requested
        since supersedes the whole job, exactly as it would have superseded it in the queue."""
        with self._cv:
            if self._sweep is None:
                newer, self._pending = self._pending, dict(pending)
                self._sweep = sweep
                self._merge(newer)
            if self._fin is None:
                self._fin = fin

    def _run(self) -> None:
        refresher = None
        delay = self._retry
        while True:
            due_in = refresher.next_due() if refresher is not None and hasattr(refresher, "next_due") \
                else None
            sweep, pending, fin = self._take(due_in)
            if refresher is not None and hasattr(refresher, "take_due"):
                pending = {**refresher.take_due(), **pending}   # a queued anchor is newer: it wins
            if sweep is None and not pending:
                continue
            if refresher is None:
                try:
                    refresher = self._make()
                    delay = self._retry
                except Exception as e:  # noqa: BLE001 — RPC/repo down: keep the work, retry the dial
                    _log(f"index refresh worker: cannot open its connection ({e}); "
                         f"retrying in {delay:.0f}s")
                    self._requeue(sweep, pending, fin)
                    time.sleep(delay)
                    delay = min(delay * 2, self._max_retry)
                    continue
            liveness = getattr(refresher, "liveness", None)
            now_fin = getattr(refresher, "finalized_now", None)
            try:
                if liveness is not None:
                    liveness.refresh_busy(True, label="a sweep" if sweep else "a range flush")
                if sweep is not None:   # the snapshot's own finality: it stamps the roots it reconciles
                    refresher.sweep(roots=sweep[0], finalized_block=sweep[1])
                if pending:             # finality here only feeds the lag check — measure it NOW, since
                    fresh = now_fin() if callable(now_fin) else None   # the job may have queued a while
                    refresher.flush_pending(pending, fresh if fresh is not None else fin)
            except Exception as e:  # noqa: BLE001 — both are best-effort internally; belt and braces
                _log(f"index refresh worker: job failed ({e}); healed by the next anchor / sweep")
            finally:
                if liveness is not None:
                    liveness.refresh_busy(False)


class _Liveness:
    """The watcher's supervisor state, consulted by the main thread once a second (`check`).

    A pure index node has no watchlist, so its main thread just idles: before this, a block-digest thread
    that died or wedged left a LIVE process that `Restart=on-failure` never restarts, and the index failed
    closed until a human ran `systemctl restart` (mummai, 2026-11-14 — 649 s of stale heartbeat and
    counting). `check()` names the fault so the main loop can dump every thread's stack and exit non-zero:

      - a watched thread (the listener, the refresh worker) is no longer alive;
      - the listener has not BEATEN for `stall_seconds`. It beats on every reconnect attempt, every
        block it walks and every head pass that RECORDED the ACL heads (a pass that fails does not
        beat; failures past `_REDIAL_AFTER` re-dial, which beats). Its socket read times out
        (`--head-timeout`) when the chain goes quiet, so a healthy listener beats roughly every
        head-timeout + backoff; a dial across several stalling endpoints can exceed the bound, which
        costs one restart, not correctness. Silence past the bound means it is stuck inside a call;
      - one refresh unit (a book's reconcile) has run past `refresh_ceiling_seconds` even while
        progressing — a generous wall-clock backstop (6 h) for a call loop that keeps "progressing"
        without ever finishing;
      - the refresh worker, while busy, has made NO PROGRESS for `refresh_stall_seconds`. Progress is
        any store / repo / chain call the refresh makes (`_ProgressProxy`), so a wholesale reconcile of a
        huge book is fine however long it runs; what trips is one call hung past every timeout it should
        have — a wedged worker is restarted rather than silently ending path→kuri refresh (pushes would
        just stop appearing in the index, with the ACL healthy and nothing alarmed).

    A bound of 0 disables that check."""

    def __init__(self, *, stall_seconds: float, refresh_stall_seconds: float,
                 refresh_ceiling_seconds: float = 0.0, clock=time.monotonic):
        self._stall = float(stall_seconds)
        self._refresh_stall = float(refresh_stall_seconds)
        self._refresh_ceiling = float(refresh_ceiling_seconds)
        self._clock = clock
        self._beat_at = clock()
        self._refresh = None             # (last progress, label, started) while the refresh worker is busy
        self._threads: list = []

    def beat(self) -> None:
        self._beat_at = self._clock()

    def refresh_busy(self, busy: bool, label: str = "") -> None:
        now = self._clock()
        self._refresh = (now, label, now) if busy else None

    def refresh_progress(self) -> None:
        busy = self._refresh
        if busy is not None:
            self._refresh = (self._clock(), busy[1], busy[2])

    def watch(self, thread: threading.Thread) -> None:
        self._threads.append(thread)

    def check(self):
        for t in self._threads:
            if not t.is_alive():
                return f"thread {t.name} died"
        now = self._clock()
        idle = now - self._beat_at
        if self._stall > 0 and idle > self._stall:
            return (f"block listener made no progress for {idle:.0f}s (> {self._stall:.0f}s) — "
                    f"wedged inside a call; the ACL heartbeat has stopped")
        busy = self._refresh
        if busy is not None and self._refresh_ceiling > 0 and now - busy[2] > self._refresh_ceiling:
            return (f"index refresh on {busy[1] or 'a job'} has run {now - busy[2]:.0f}s "
                    f"(> the {self._refresh_ceiling:.0f}s ceiling) without finishing")
        if busy is not None and self._refresh_stall > 0 and now - busy[0] > self._refresh_stall:
            return (f"index refresh stuck on {busy[1] or 'a job'}: no progress for "
                    f"{now - busy[0]:.0f}s (> {self._refresh_stall:.0f}s)")
        return None


class _Redial(RuntimeError):
    """Raised out of the head callback to tear the subscription down and rebuild the listener."""


def _die(reason: str, code: int = 75) -> None:
    """Dump every thread's stack (so the wedge names itself in the journal), then hard-exit non-zero for
    systemd's `Restart=` to bring the watcher back. Lock-free on purpose: a raw write + `faulthandler`
    straight to fd 2, never `print` (a thread wedged inside a stdout write to a stalled journal pipe holds
    the stdout lock), and `os._exit`, never `sys.exit` (a wedged thread must not hold the exit up)."""
    try:
        os.write(2, (f"[watch-channels] FATAL: {reason}; dumping thread stacks, then exiting {code} "
                     f"so the supervisor restarts us\n").encode("utf-8", "replace"))
        faulthandler.dump_traceback(all_threads=True)
    finally:
        os._exit(code)


_MAX_DIGEST_GAP = 600   # ~1h of 6s blocks; a larger gap (or pruned state) → wholesale catch-up
_HEAD_TIMEOUT = 45.0    # s — the listener's socket read timeout: a finalized head is due every ~6 s, so a
#                         silent subscription is dead well inside the index's 90 s heartbeat bound
_REDIAL_AFTER = 60.0    # s of consecutive failed head passes before the listener rebuilds everything
_STALL_SECONDS = 300.0  # s — listener silence that means "wedged" (≫ head timeout + 60 s max backoff)
_REFRESH_CEILING_SECONDS = 6 * 3600.0   # s — one book's reconcile running this long, even progressing, is stuck
_REFRESH_STALL_SECONDS = 900.0   # s — a busy refresh worker with no store/repo/chain call for this long is
#                                  wedged (every such call is individually bounded at ≤ ~2 min)


def _block_listener_forever(rpc_urls, index_db, store_ref, state_path: str,
                            custodians, wake_webhook=None, wake_skip=(), dry_run=False,
                            *, backend="sqlite", namespace=None, liveness=None,
                            head_timeout=_HEAD_TIMEOUT) -> None:
    """The block-by-block event listener + dispatcher — ONE process follows the whole deployment
    (content-plane-simplification §5). Per finalized block, read the block's EVENTS and dispatch to the
    registered handlers (`bootstrap.block_events`): the ACL projection wholesale-applies ONLY when a
    block carries a membership-relevant event (a quiet range just advances its cursor — event-gated,
    same fail-stop contract), and the path→kuri refresh fires per anchor event. O(events) per block,
    never O(channels). Runs in its OWN thread with its OWN connection + sqlite connections.

    Catch-up on every (re)connect, cold start, and oversized/unreadable gap: one wholesale ACL apply +
    one roots sweep — so a dropped ws or a pruned-state walk delays the projections but never loses
    them. A block whose events can't be read is treated as ACL-relevant (conservative: a redundant
    apply is cheap+idempotent; its anchors are healed by the next anchor or sweep).

    The path→kuri refresh is NOT run here: anchors are collected per range and handed to the
    `_RefreshWorker` (own thread, own connection), so a reconcile of any length never holds up the ACL
    heads + heartbeat or leaves this subscription's socket unread. This thread's connection reads with a
    short timeout (`head_timeout`) so a dead subscription raises and re-dials inside the heartbeat bound,
    and it beats `liveness` as it goes so a wedge is caught by the main thread's supervisor."""
    from bootstrap.block_events import (ANCHOR_EVENT, BlockEvent, BlockEventDispatcher,
                                        SqliteBlockCursor, acl_relevant)
    from index.acl_projection import AclProjectionHalted, AclProjector
    from mnembook.client import connect  # noqa: PLC0415 — live-only (.[live] extra)

    def _beat() -> None:
        if liveness is not None:
            liveness.beat()

    cursor = SqliteBlockCursor(state_path)
    # "has index duty" = a projection to feed: a local sqlite db, OR the Datastore backend
    # (the App Engine index's store — the watcher writes it without any local --index-db).
    index_duty = bool(index_db) or backend == "datastore"
    worker = None
    if index_duty and store_ref:
        def _make_refresher():
            book = connect(list(rpc_urls))            # the worker's OWN connection (request/response)
            r = _IndexRefresher(book, index_db, store_ref, _ChannelScope(book, custodians),
                                backend=backend, namespace=namespace)
            r.liveness = liveness
            return r
        worker = _RefreshWorker(_make_refresher).start()
        if liveness is not None:
            liveness.watch(worker.thread)
    backoff = 1.0
    while True:
        _beat()
        client = acl_repo = None
        try:
            client = connect(list(rpc_urls), auto_sign=True, read_timeout=head_timeout)
            scope = _ChannelScope(client, custodians)
            projector = None
            if index_duty:
                acl_repo = _open_index_repo(index_db, backend=backend, namespace=namespace)
                projector = AclProjector(client, acl_repo,
                                         alarm=lambda m: _log(f"ALARM: {m}"),
                                         custodians=custodians or None)
            anchors = _AnchorAccumulator(client, scope) if worker is not None else None
            wake = wake_runner = None
            if wake_webhook:
                wake_state = (InMemoryWatchState() if state_path == ":memory:"
                              else SqliteWatchState(state_path))
                wake_runner = CoalescingRunner(spawn=_spawn_dry if dry_run else _spawn_hook)
                wake = _WakeHook(wake_webhook, scope, wake_state, wake_runner, skip=wake_skip)

            pending = {"acl": False}

            def _mark_acl(_block_number: int, _events: list) -> None:
                pending["acl"] = True

            dispatcher = BlockEventDispatcher(log=_log)
            if projector is not None:
                dispatcher.on(acl_relevant, _mark_acl, label="acl-projection-trigger")
            if custodians:   # governance events re-open a channel's scope classification
                dispatcher.on(lambda e: e.event_id in _SCOPE_INVALIDATING_EVENTS,
                              scope.invalidate, label="scope-cache-invalidation")
            if anchors is not None:
                dispatcher.on(ANCHOR_EVENT, anchors.on_anchor_events, label="path-kuri-refresh")
                dispatcher.on_range_end(
                    lambda meta: worker.submit(anchors.take(), (meta or {}).get("fin_number")),
                    label="path-kuri-refresh-handoff")   # the worker reconciles; this thread moves on
            if wake is not None:
                dispatcher.on(ANCHOR_EVENT, wake.on_anchor_events, label="custodian-wake")

            def _apply_acl() -> None:
                if projector is None:
                    return
                try:
                    out = projector.apply_once()
                    if out["applied"]:
                        _log(f"acl projection applied at finalized block {out['block_number']} "
                             f"({out['channels']} channels)")
                except AclProjectionHalted:
                    pass   # alarm already fired; keep digesting so the gauges stay honest

            def _catch_up() -> None:
                _apply_acl()
                roots = None
                if worker is not None or wake is not None:
                    try:   # ONE snapshot shared by every duty that catches up by compare
                        roots = client.channel_roots_snapshot()
                    except Exception as e:  # noqa: BLE001 — the next (re)connect retries
                        _log(f"roots snapshot failed ({e}); catch-up compare skipped this pass")
                fin_number, _fin_hash = client.finalized_head()
                if worker is not None and roots is not None:
                    anchors.take()   # a half-digested range's anchors are older than this snapshot
                    worker.request_sweep(roots, fin_number)   # runs on the worker, not here
                if wake is not None and roots is not None:
                    wake.catch_up(roots)
                cursor.advance(fin_number)
                _beat()

            _catch_up()                                   # cold start / (re)connect
            if wake_runner is not None:
                wake_runner.reap()
            backoff = 1.0
            last_ok = [time.monotonic()]   # the last head pass that recorded the ACL heads

            def _on_head(_num) -> None:
                try:
                    fin_number, fin_hash = client.finalized_head()
                    chain_head = client.chain_head_number()
                    last = cursor.get()
                    if last is None or fin_number - last > _MAX_DIGEST_GAP:
                        _log(f"digest gap too large ({last}→{fin_number}); wholesale catch-up")
                        _catch_up()                  # applies the ACL (heads recorded) and beats
                        last_ok[0] = time.monotonic()
                        return
                    pending["acl"] = False
                    for n in range(last + 1, fin_number + 1):
                        try:
                            raw = client.block_events(client.block_hash_of(n))
                        except Exception as e:  # noqa: BLE001 — unreadable block: conservative
                            _log(f"events unreadable at block {n} ({e}); assuming ACL-relevant")
                            pending["acl"] = True
                            continue
                        finally:
                            _beat()                  # a long gap walk is progress, block by block
                        dispatcher.dispatch_block(n, [
                            BlockEvent(module_id=r["module_id"], event_id=r["event_id"],
                                       attributes=r["attributes"], block_number=n) for r in raw])
                    dispatcher.end_range({"fin_number": fin_number, "fin_hash": fin_hash,
                                          "chain_head": chain_head})
                    if pending["acl"]:
                        _apply_acl()
                    elif projector is not None:
                        out = projector.advance_quiet(fin_number=fin_number, fin_hash=fin_hash,
                                                      chain_head=chain_head)
                        if out.get("needs_apply"):   # a prior halt with no applied base: retry NOW,
                            _apply_acl()             # not on the next membership event / reconnect
                    cursor.advance(max(fin_number, last))   # digest watermark is monotonic
                    if wake_runner is not None:
                        wake_runner.reap()           # collect deliveries; launch coalesced re-fires
                    last_ok[0] = time.monotonic()
                    _beat()                          # a beat means "heads recorded", not "returned"
                except Exception as e:  # noqa: BLE001 — a transient repo/RPC error must not tear
                    # down the ws subscription (a full re-dial per hiccup); heads stop recording while
                    # this persists, so the index's heartbeat gauge fails closed — visible, bounded.
                    failing = time.monotonic() - last_ok[0]
                    if failing > _REDIAL_AFTER:
                        # …but not unbounded: a projector/repo stuck in a bad state fails EVERY pass
                        # and only a rebuild cures it — re-dial (new client, projector, repo). No beat
                        # here: a listener that can never record heads must not look healthy.
                        raise _Redial(f"no head pass has recorded the ACL heads for {failing:.0f}s "
                                      f"(last error: {e}); rebuilding the connection + projector") from e
                    _log(f"block digest pass failed ({e}); retrying on the next finalized head")

            try:
                client.subscribe_finalized_heads(_on_head)   # blocks; raises on a dropped ws
            except TypeError as e:
                # an older substrate-interface without finalized_only= — degrade to a poll loop at
                # block cadence (the subscription is only the latency optimization; the digest walks
                # from its own cursor, so polling loses nothing but ~a block of lag)
                _log(f"finalized-head subscription unavailable ({e}); polling at block cadence")
                while True:
                    time.sleep(6.0)
                    _on_head(None)
        except Exception as e:  # noqa: BLE001 — a dead ws/node: back off and re-dial the endpoint list
            _log(f"block listener dropped ({e}); reconnecting in {backoff:.0f}s")
            # RELEASE what this connection held before re-dialing: the old socket (else it stays open —
            # and subscribed — on the node) and the projector's repo (a Datastore client per re-dial,
            # which during a finality stall is one every ~head-timeout). Best-effort: a half-dead handle
            # may refuse to close, and that must not stop the re-dial.
            _close_quietly(client)
            _close_quietly(acl_repo)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60.0)


def _close_quietly(obj) -> None:
    close = getattr(obj, "close", None) if obj is not None else None
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 — releasing a dead handle is best-effort by definition
            pass


def _subscribe_forever(rpc_urls, watchlist_path, updates: "queue.Queue") -> None:
    """The subscription thread: its OWN connection (the main thread polls on another — one ws is not
    shared across threads), delivering updates into the queue so ALL state mutation stays on the main
    thread. On any failure: back off, reconnect (local-first via the ordered `--rpc` list), signal a
    resync so whatever the dead subscription missed is caught up."""
    from mnembook.client import connect  # noqa: PLC0415 — live-only (.[live] extra)

    backoff = 1.0
    while True:
        try:
            client = connect(list(rpc_urls))
            ids = [t.channel_id for t in load_watchlist(watchlist_path)]  # re-read: pick up watchlist edits
            updates.put(_RESYNC)                       # catch up whatever changed while unsubscribed
            backoff = 1.0
            client.subscribe_channel_roots(ids, lambda cid, root: updates.put((cid, root)))
        except Exception as e:  # noqa: BLE001 — a dead ws/node: back off and re-dial the endpoint list
            _log(f"subscription dropped ({e}); reconnecting in {backoff:.0f}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 60.0)


def main() -> int:
    ap = argparse.ArgumentParser(description="Watch channels' anchored roots; fire hooks on change.")
    ap.add_argument("--watchlist", default=None,
                    help="JSON list of {channel_id, label} + one delivery: hook: [argv...] or "
                         "webhook: <url> (+ optional hmac_key_env). Optional when --index-db is set "
                         "(a pure ACL-projection node has no hooks to fire).")
    ap.add_argument("--state", default="watch-state.sqlite",
                    help="durable watermarks (sqlite; ':memory:' for volatile): the per-channel hook "
                         "roots + the block-digest listener's digested-through cursor")
    ap.add_argument("--rpc", action="append", default=None,
                    help="RPC endpoint, repeatable IN FALLBACK ORDER (local node first); "
                         "default ws://127.0.0.1:9944")
    ap.add_argument("--heartbeat", type=float, default=3600.0,
                    help="fallback poll interval in seconds (catches a silently-dead subscription)")
    ap.add_argument("--once", action="store_true", help="one catch-up pass, then exit (cron/testing)")
    ap.add_argument("--dry-run", action="store_true", help="print hooks instead of executing them")
    ap.add_argument("--backend", choices=("sqlite", "datastore"), default="sqlite",
                    help="the projection store to WRITE: sqlite (a node's own disk, --index-db) or "
                         "datastore (the App Engine index's stateless store — the resident watcher on "
                         "the node VM feeds it cross-service). Must match the index's INDEX_BACKEND.")
    ap.add_argument("--datastore-namespace", default=None,
                    help="Datastore namespace when --backend datastore (default: the default namespace)")
    ap.add_argument("--index-db", default=None,
                    help="the master index's sqlite db. Starts the BLOCK-DIGEST LISTENER (one "
                         "finalized-head subscription; each block's events dispatched to handlers — "
                         "bootstrap.block_events): the channel-ACL projection (event-gated wholesale "
                         "apply, fail-stop — content-plane-simplification §5) for the index's "
                         "fail-closed authorize, and with --store-ref ALSO the #184 path→kuri "
                         "refresh per anchor event. Chain-wide — no watchlist needed.")
    ap.add_argument("--store-ref", default=None,
                    help="the master content store — gs://bucket[/prefix] or a local directory. With "
                         "--index-db, wires the chain-wide O(delta) index refresh (per anchor event, "
                         "with a roots sweep as (re)connect catch-up) so the master index stays "
                         "current even for writers that don't push the projection themselves.")
    ap.add_argument("--custodian", action="append", default=None, metavar="SS58",
                    help="SCOPE the hook receivers (index duties + custodian wake) to channels whose "
                         "on-chain custodian is one of these addresses (repeatable). The block digest "
                         "stays chain-wide — that is how the events are seen — but the receivers act "
                         "only on this custodian set's channels, resolved from "
                         "Channels[cid].custodian (never a hand-maintained list). Omit on a "
                         "single-custodian chain (unscoped).")
    ap.add_argument("--wake-webhook", default=None, metavar="URL",
                    help="the custodian WAKE: POST the canonical {channel_id,label,root} payload to "
                         "this URL for ANY in-scope channel's anchor — the watchlist generalized "
                         "(nothing to file per channel; a new custodian channel wakes the moment the "
                         "chain says it's yours). Point it at the LOCAL TICK DISPATCHER "
                         "(ops/wake-dispatch.py), which knows what each channel is and routes the "
                         "tick to the right processor — or ignores it. Channels with an explicit "
                         "watchlist row are skipped (the row's delivery owns them).")
    ap.add_argument("--head-timeout", type=float, default=_HEAD_TIMEOUT, metavar="SECONDS",
                    help="the block listener's socket read timeout: a finalized head is due every block, "
                         "so a subscription silent this long is dead and is re-dialed (default "
                         f"{_HEAD_TIMEOUT:.0f}s — inside the index's 90 s heartbeat bound)")
    ap.add_argument("--stall-seconds", type=float, default=_STALL_SECONDS, metavar="SECONDS",
                    help="SUPERVISOR: exit non-zero (after dumping every thread's stack) when the block "
                         "listener makes no progress for this long, or a daemon thread dies, so systemd "
                         f"restarts the watcher (default {_STALL_SECONDS:.0f}s; 0 disables)")
    ap.add_argument("--refresh-stall-seconds", type=float, default=_REFRESH_STALL_SECONDS,
                    metavar="SECONDS",
                    help="SUPERVISOR: the same, for the path→kuri refresh worker making NO PROGRESS "
                         "(no store/repo/chain call) for this long while busy — a big reconcile is "
                         "fine however long it runs; a hung call is not (default "
                         f"{_REFRESH_STALL_SECONDS:.0f}s; 0 disables)")
    ap.add_argument("--refresh-ceiling-seconds", type=float, default=_REFRESH_CEILING_SECONDS,
                    metavar="SECONDS",
                    help="SUPERVISOR backstop: ONE book's reconcile running this long, even while "
                         f"progressing, is stuck (default {_REFRESH_CEILING_SECONDS:.0f}s; 0 disables)")
    args = ap.parse_args()
    if args.stall_seconds > 0 and args.stall_seconds < 2 * args.head_timeout + 60:
        # a quiet chain legitimately leaves the listener in one socket read for head-timeout, plus a
        # re-dial and up to 60 s of backoff — a stall bound inside that would kill a healthy watcher
        ap.error(f"--stall-seconds ({args.stall_seconds:.0f}) must be ≥ 2 × --head-timeout + 60 "
                 f"({2 * args.head_timeout + 60:.0f}), or 0 to disable the supervisor")
    if hasattr(signal, "SIGUSR1"):   # `kill -USR1 <pid>` → every thread's stack on stderr (the journal)
        faulthandler.register(signal.SIGUSR1, all_threads=True)

    rpc_urls = args.rpc or ["ws://127.0.0.1:9944"]
    targets = load_watchlist(args.watchlist) if args.watchlist else []
    if not targets and not (args.index_db or args.backend == "datastore") and not args.wake_webhook:
        # nothing to fire AND no block-digest duty (ACL/refresh/wake) — genuinely nothing to do. An
        # --index-db or --wake-webhook node runs off the chain-wide block digest, independent of the
        # watchlist, so an empty/absent watchlist is legitimate there — don't exit.
        _log("watchlist is empty and no --index-db/--wake-webhook — nothing to watch")
        return 1

    from mnembook.client import connect  # noqa: PLC0415 — live-only (.[live] extra)

    book = connect(rpc_urls)
    state = InMemoryWatchState() if args.state == ":memory:" else SqliteWatchState(args.state)
    runner = CoalescingRunner(spawn=_spawn_dry if args.dry_run else _spawn_hook)
    # the index duties (ACL projection + path→kuri refresh) ride the block-digest listener below —
    # chain-wide, so the hook watcher no longer carries an on_refresh of its own (it would be a
    # second, watchlist-scoped writer over the same paths tables).
    watcher = Watcher(targets, current_root_for=book.channel_custodian_metadata,
                      state=state, fire=runner.fire)

    fired = [o for o in watcher.check_once() if o.fired]                  # startup catch-up
    _log(f"catch-up: {len(fired)} of {len(targets)} channels changed while down")
    if args.once:
        if args.index_db or args.backend == "datastore":  # one fail-stop ACL pass (cron/daemon parity)
            from index.acl_projection import AclProjectionHalted, AclProjector
            try:
                AclProjector(book,
                             _open_index_repo(args.index_db, backend=args.backend,
                                              namespace=args.datastore_namespace),
                             custodians=args.custodian or None,
                             alarm=lambda m: _log(f"ALARM: {m}")).apply_once()
            except AclProjectionHalted:
                pass   # same posture as the daemon: alarm logged, cursor frozen, gauges fail closed
            if args.store_ref:   # one refresh sweep too (the daemon's catch-up, as a single pass)
                _IndexRefresher(book, args.index_db, args.store_ref,
                                _ChannelScope(book, args.custodian),
                                backend=args.backend, namespace=args.datastore_namespace).sweep()
        if args.wake_webhook:   # one wake catch-up compare too (daemon parity; shares the runner)
            wake = _WakeHook(args.wake_webhook, _ChannelScope(book, args.custodian), state, runner,
                             skip=[t.channel_id for t in targets])
            try:
                wake.catch_up(book.channel_roots_snapshot())
            except Exception as e:  # noqa: BLE001 — a once-pass failure is the operator's to see
                _log(f"wake catch-up skipped (snapshot failed: {e})")
        while runner.busy and not args.dry_run:
            runner.reap()
            time.sleep(0.5)
        return 0

    updates: "queue.Queue" = queue.Queue()
    liveness = None
    if args.watchlist:   # the hook subscription is watchlist-driven; a pure index node has none
        threading.Thread(target=_subscribe_forever, args=(rpc_urls, args.watchlist, updates),
                         daemon=True, name="chain-subscription").start()
    if args.index_db or args.backend == "datastore" or args.wake_webhook:
        # the block-digest duties (ACL projection / path→kuri refresh / custodian wake) — own
        # thread, own connection(s). Chain-wide (one finalized-head subscription + per-block event
        # reads), with or without a watchlist.
        liveness = _Liveness(stall_seconds=args.stall_seconds,
                             refresh_stall_seconds=args.refresh_stall_seconds,
                             refresh_ceiling_seconds=args.refresh_ceiling_seconds)
        listener = threading.Thread(target=_block_listener_forever,
                                    args=(rpc_urls, args.index_db, args.store_ref, args.state,
                                          args.custodian, args.wake_webhook,
                                          [t.channel_id for t in targets], args.dry_run),
                                    kwargs={"backend": args.backend,
                                            "namespace": args.datastore_namespace,
                                            "liveness": liveness, "head_timeout": args.head_timeout},
                                    daemon=True, name="block-listener")
        listener.start()
        liveness.watch(listener)

    last_heartbeat = time.monotonic()
    while True:                                        # single-threaded state: the queue serializes updates
        if liveness is not None:
            # the SUPERVISOR: a dead or wedged listener/worker must not leave a live process that
            # systemd never restarts (a pure index node's main thread otherwise just idles here)
            fault = liveness.check()
            if fault:
                _die(fault)
        try:
            item = updates.get(timeout=1.0)
        except queue.Empty:
            item = None
        if args.watchlist and (item is _RESYNC or (time.monotonic() - last_heartbeat) >= args.heartbeat):
            watcher.targets = {t.channel_id: t for t in load_watchlist(args.watchlist)}
            watcher.check_once()
            last_heartbeat = time.monotonic()
        elif item is not None:
            cid, root = item
            out = watcher.on_update(cid, root)
            if out and out.fired:
                _log(f"root change on channel {cid}: {out.root}")
        runner.reap()


if __name__ == "__main__":
    sys.exit(main())
