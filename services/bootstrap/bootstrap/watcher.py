"""The chain watcher — ONE daemon replaces the per-agent polling loops (sudo + custodian request loops).

Instead of N agents each waking every `loop_interval` mostly to find nothing, one process watches the
deployment's channels-of-concern and fires an agent's hook only when a watched channel's anchored root
(`custodian_metadata`) actually CHANGES — which it does on every `file_request` (filing ends in `anchor()`),
so root-change is a sufficient new-request signal. Latency drops from the poll interval (up to 15m) to a
block; idle cost drops to one open websocket.

The design is compare-roots all the way down — the subscription is ONLY a latency optimization:

  - **Durable watermark** (`WatchState`): the last root each hook was fired for, persisted (sqlite, the
    outbox precedent) so a restart knows what it already handled.
  - **Catch-up = heartbeat = subscription, one code path**: `check_once()` polls each target and fires on a
    watermark mismatch; `on_update()` does the same compare when the subscription delivers. So a dropped
    websocket, a crash, or a missed push can DELAY a hook but never lose one — the next catch-up finds the
    root still ≠ watermark.
  - **At-least-once, fire THEN advance**: a crash between the two re-fires on restart rather than silently
    skipping. Hooks must be duplicate-safe — the request loop is (its cursor makes a no-new-requests run a
    cheap no-op).
  - **Coalescing** (`CoalescingRunner`): at most one hook in flight per channel; roots that land mid-run
    collapse into ONE re-fire with the latest root when the run exits (the hook processes the whole book
    state, so intermediate roots need no runs of their own).

The chain read and the hook exec are injected (the follower's seams pattern), so the core is unit-tested
with fakes; `ops/watch-channels.py` wires the live pieces (mnembook.connect + subprocess/webhook hooks) and
holds the daemon's subscribe/heartbeat orchestration. The watchlist itself is materialized from the
principal book's records — agent records (`physical.agents.watchlist_from_agents`) ∪ watch subscriptions
(`physical.subscriptions.watchlist_from_subscriptions`) — the book stays the source of truth.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol, runtime_checkable


@dataclass(frozen=True)
class WatchTarget:
    """One channel to react to, with ONE delivery: `hook` is the argv to run on a root change
    (`{channel_id}`, `{root}` and `{label}` in any element are substituted at fire time), or `webhook`
    is the URL the ops layer POSTs the signed payload to (`hmac_key_env` NAMES the daemon-side env var
    holding the signing key — a custody pointer, never key bytes)."""

    channel_id: int
    label: str = ""
    hook: tuple[str, ...] = ()
    webhook: str = ""
    hmac_key_env: str = ""


@dataclass
class WatchOutcome:
    channel_id: int
    root: Optional[str]   # the on-chain root at this check (None if the channel has none yet)
    fired: bool
    reason: str = ""


@runtime_checkable
class WatchState(Protocol):
    """The durable per-channel watermark: the last root a hook was fired for."""

    def last_seen(self, channel_id: int) -> Optional[str]: ...
    def advance(self, channel_id: int, root: str) -> None: ...


class InMemoryWatchState:
    """Volatile watermarks — tests and one-shot (`--once`) runs."""

    def __init__(self) -> None:
        self._roots: dict[int, str] = {}

    def last_seen(self, channel_id: int) -> Optional[str]:
        return self._roots.get(channel_id)

    def advance(self, channel_id: int, root: str) -> None:
        self._roots[channel_id] = root


_SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_state (
    channel_id INTEGER PRIMARY KEY, last_seen_root TEXT NOT NULL
);
"""


class SqliteWatchState:
    """Persistent watermarks (a file beside the node, like the outbox) — a restarted daemon resumes from
    what it already fired for, and the startup `check_once()` covers everything that changed while down."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        # the block-digest listener's cursor (bootstrap.block_events.SqliteBlockCursor) shares this
        # file from its own thread/connection — WAL + busy_timeout so neither's brief writes ever
        # stall (or raise on) the other's reads
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)

    def last_seen(self, channel_id: int) -> Optional[str]:
        r = self._conn.execute("SELECT last_seen_root FROM watch_state WHERE channel_id=?",
                               (channel_id,)).fetchone()
        return r[0] if r else None

    def advance(self, channel_id: int, root: str) -> None:
        with self._conn:
            self._conn.execute("INSERT INTO watch_state (channel_id, last_seen_root) VALUES (?,?)"
                               " ON CONFLICT(channel_id) DO UPDATE SET last_seen_root=excluded.last_seen_root",
                               (channel_id, root))


class Watcher:
    """Compares each target's on-chain root against its durable watermark and fires the hook on mismatch.

    Injected seams:
      - `current_root_for(channel_id) -> root_kuri|None` — e.g. `mnembook.channel_custodian_metadata`.
      - `state` — a `WatchState` (the watermarks).
      - `fire(target, root)` — run the hook (the ops layer passes `CoalescingRunner.fire`).

    Both entry points funnel through the same compare: `check_once()` for startup catch-up + the fallback
    heartbeat, `on_update()` for subscription deliveries — so correctness never depends on the push arriving.
    Fire-then-advance: a hook that raises leaves the watermark untouched (the next check retries)."""

    def __init__(self, targets: list, *, current_root_for: Callable[[int], Any],
                 state: WatchState, fire: Callable[[WatchTarget, str], Any],
                 on_refresh: Optional[Callable[[int, str], Any]] = None):
        self.targets = {int(t.channel_id): t for t in targets}
        self.current_root_for = current_root_for
        self.state = state
        self.fire = fire
        # SERVER-SIDE INDEX REFRESH: called on a genuine root change, BEFORE the hook wakes a service, so a
        # woken reader sees a fresh master index. Best-effort + self-healing: `refresh_tree` always diffs
        # from the index's ACTUAL current root, so a missed refresh is made good by the next change's refresh
        # — a failure here must NEVER block the hook wake or the at-least-once watermark. See
        # `make_index_refresher`. None → no in-process refresh (a purely request-loop watcher).
        self.on_refresh = on_refresh

    def _refresh(self, channel_id: int, root: str) -> None:
        if self.on_refresh is None:
            return
        try:
            self.on_refresh(channel_id, root)
        except Exception:  # noqa: BLE001 — index refresh is best-effort + self-healing; never wedge a wake
            pass

    def _compare(self, target: WatchTarget, root: Optional[str]) -> WatchOutcome:
        cid = target.channel_id
        if not root:
            return WatchOutcome(cid, root=None, fired=False, reason="no root on chain")
        if self.state.last_seen(cid) == root:
            return WatchOutcome(cid, root=root, fired=False, reason="already seen")
        self._refresh(cid, root)                   # keep the master index fresh before waking any service
        self.fire(target, root)                    # at-least-once: fire BEFORE the watermark advances
        self.state.advance(cid, root)
        return WatchOutcome(cid, root=root, fired=True)

    def on_update(self, channel_id: int, root: Optional[str]) -> Optional[WatchOutcome]:
        """The subscription callback (`subscribe_channel_roots`). An unknown channel is ignored — the
        subscription is keyed off the same watchlist, so this only happens across a watchlist reload."""
        target = self.targets.get(int(channel_id))
        return self._compare(target, root) if target else None

    def check_once(self) -> list[WatchOutcome]:
        """Poll every target once and fire the changed ones — startup catch-up and the fallback heartbeat.
        A failing target doesn't stop the others (the follower's tolerance)."""
        out = []
        for cid, target in sorted(self.targets.items()):
            try:
                out.append(self._compare(target, self.current_root_for(cid)))
            except Exception as e:  # noqa: BLE001 — one bad channel shouldn't wedge the watcher
                out.append(WatchOutcome(cid, root=None, fired=False, reason=f"error: {e}"))
        return out


class CoalescingRunner:
    """At most ONE hook in flight per channel; roots that arrive mid-run coalesce into a single re-fire
    with the LATEST root once the running hook exits. A hook processes the whole book state as of its
    root, so intermediate roots need no runs of their own — N rapid anchors cost 2 runs, not N.

    `spawn(target, root) -> handle` is injected (subprocess.Popen live; a fake in tests); the handle's
    `poll()` returns None while running. The daemon calls `reap()` on its tick to collect exits and
    launch the coalesced re-fires."""

    def __init__(self, spawn: Callable[[WatchTarget, str], Any]):
        self._spawn = spawn
        self._running: dict[int, Any] = {}
        self._pending: dict[int, tuple[WatchTarget, str]] = {}

    def fire(self, target: WatchTarget, root: str) -> None:
        cid = target.channel_id
        if cid in self._running:
            self._pending[cid] = (target, root)    # coalesce: only the latest root survives
            return
        self._running[cid] = self._spawn(target, root)

    def reap(self) -> None:
        """Collect finished hooks; re-fire the coalesced pending root for each freed channel."""
        for cid, handle in list(self._running.items()):
            if handle.poll() is None:
                continue
            del self._running[cid]
            if cid in self._pending:
                target, root = self._pending.pop(cid)
                self._running[cid] = self._spawn(target, root)

    @property
    def busy(self) -> bool:
        return bool(self._running or self._pending)


def render_hook(target: WatchTarget, root: str) -> list[str]:
    """The hook argv with `{channel_id}` / `{root}` / `{label}` substituted — what `spawn` executes."""
    subs = {"channel_id": str(target.channel_id), "root": root, "label": target.label}
    return [arg.format(**subs) for arg in target.hook]


def webhook_payload(target: WatchTarget, root: str) -> bytes:
    """The canonical webhook body — `{"channel_id", "label", "root"}` as sorted-key compact JSON, so the
    same (target, root) always serializes to byte-identical payloads (the signature is over exactly these
    bytes; a receiver re-serializes and compares). Transport-free — the ops layer owns the POST."""
    return json.dumps({"channel_id": target.channel_id, "label": target.label, "root": root},
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_payload(payload: bytes, key: bytes) -> str:
    """HMAC-SHA256 over the payload bytes, hex — the `X-Mnem-Signature: sha256=<hex>` header value. The
    key bytes come from the env var the subscription's `hmac_key_env` NAMES (custody-pointer style — key
    bytes never ride the book or the watchlist file). A wake is only a wake — the woken service re-reads
    the book/chain for truth, so a forged POST is a no-op cycle at worst; the signature just spares the
    receiver from cycling for strangers."""
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def make_index_refresher(stack: Any) -> Callable[[int, str], Any]:
    """A `Watcher(on_refresh=…)` callback that keeps the MASTER lookup-path index current, server-side.

    On a channel's `root_kuri` advance it resolves the channel's bound book (`book_uuid_of`, the on-chain
    ChannelBookUuid map), then runs `content.index_refresh.refresh_tree` against the stack's OWN store +
    index repo — an O(delta) incremental refresh from the index's current root to the new one (wholesale
    only on a cold/unreadable base). This is the 'after a chain write, refresh the index' rule made
    automatic and chain-triggered: wire it where the master's store + index live (the content node / the
    custodian's server), NOT on a laptop whose index is a cache. Returns the change count, or None when the
    channel carries no bound book (e.g. a pure request book with nothing to project). Raising is fine — the
    Watcher's `_refresh` swallows it (best-effort); nothing is lost because the next change re-diffs.

    THE LANDED COMMIT RIDES WITH THE ROOT (IX1b): the channel's commit HEAD is read beside it (one chain
    read) and handed to `refresh_tree`, which reads the cleartext commit yObj(s) from the same store and
    stamps each changed row with the commit that changed it (`created_*` / `changed_*`) — replaying one
    delta per commit when several landed while the watcher was busy. A head that cannot be read is not a
    reason to skip the refresh: the rows are then projected without a stamp."""
    def _refresh(channel_id: int, root: str) -> Any:
        book_uuid = stack.mnembook.book_uuid_of(int(channel_id))
        if not book_uuid:
            return None
        from content.index_refresh import refresh_tree
        try:
            head = stack.mnembook.channel_commit_head(int(channel_id))
        except Exception:  # noqa: BLE001 — a stamp is a projection aid; the refresh itself must run
            head = None
        return refresh_tree(stack.book_store(book_uuid), stack.repository, book_uuid, root,
                            commit=head or None)
    return _refresh


def load_watchlist(path: str) -> list[WatchTarget]:
    """Read the watchlist file — a JSON list of rows, each `{"channel_id", "label"}` plus ONE delivery:
    `"hook": [argv...]` (a spawned command) or `"webhook": <url>` (+ optional `"hmac_key_env"`). The file
    is a PROJECTION of the principal book's records (`physical.agents.watchlist_from_agents` ∪
    `physical.subscriptions.watchlist_from_subscriptions` — `ops/regen-watchlist.py`) — regenerate it when
    they change; adding a channel is a filed record, never a new daemon. A row with NEITHER delivery is
    SKIPPED, not an error: the projection legitimately emits hookless agent rows (no ops hook template
    yet), and a target with nothing to fire would only churn watermarks."""
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    return [WatchTarget(channel_id=int(r["channel_id"]), label=str(r.get("label", "")),
                        hook=tuple(r.get("hook") or ()), webhook=str(r.get("webhook") or ""),
                        hmac_key_env=str(r.get("hmac_key_env") or ""))
            for r in rows if r.get("hook") or r.get("webhook")]
