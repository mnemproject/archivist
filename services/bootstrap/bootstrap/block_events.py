"""The block-by-block event plane — ONE listener per custodian, a generic dispatcher over it.

The chain is digested block by block: each finalized block's EVENTS are the complete record of what
changed in it, so one finalized-head subscription + a per-block event read is sufficient to follow the
whole deployment — O(events per block), never O(channels). Everything that reacts to the chain hooks in
as a HANDLER on the dispatcher (`ops/watch-channels.py` wires the live loop); adding a reaction is a
registration, never a new subscription or daemon.

The DIGEST is chain-wide (that is how the events are seen at all); each RECEIVER is scoped to its own
concern — the index-refresh hook acts only on the custodian's channels (`Channels[cid].custodian`,
chain-resolved, never a hand-maintained list), and the index is only TODAY's receiver: a future service
(a notifier, a mirror, an operator agent) registers its own handler on the same digest.

WHO POLLS WHAT — the load-placement rule this plane encodes: the CHAIN RPC node is the live-watch
surface, the INDEX is the folder-state resolver. An operator waiting on a channel (new messages, a
request's status) watches the chain directly — `subscribe_channel_roots` / their own watch-channels
daemon — and only then asks the index to resolve the paths the new root implies. Polling the index for
liveness is wrong twice: it burdens the broker whose job is authorize+resolve, and it is a derived view
that can only ever lag the chain it is derived from. Chain for WHEN, index for WHAT.

Current subscribers (the watcher's two index duties, content-plane-simplification §5):
  - the path→kuri refresh (#184) — fires per `ChannelCustodianMetadataUpdated`;
  - the channel-ACL projection — a block carrying any membership-relevant event triggers the projector's
    wholesale snapshot apply (set-idempotent, fail-stop, all guards unchanged); a quiet block only
    advances its cursor. The event is the TRIGGER, never the data: the apply still reads storage
    wholesale at the finalized hash, so a miswrapped/duplicated event can cost a redundant apply but
    never a wrong table.

The metarium pallet's full event surface (pallets/metarium/src/lib.rs, analyzed 2026-07-09), classified
for the ACL duty — `ACL_IRRELEVANT_EVENTS` below is this table's "no" column, and an event NOT listed
there (including any FUTURE event the pallet grows) is treated as relevant, so staleness can't be
introduced by forgetting to classify a new membership call:

  changes Channels.{actants,listeners} / BookUuidToChannel (ACL-relevant):
    ChannelCreated · NodeAdded/RemovedFromChannelActantSet · NodeAdded/RemovedFromChannelListenerSet ·
    ChannelBookUuidSet · ChannelMaker/ConfiguratorUpdated · ChannelTransferAccepted/Rejected/Transferred ·
    ChannelPaused/Unpaused · ChannelArchived/Unarchived   (the governance/state ones are conservative —
    they may not touch the two maps today, but an apply is cheap and they're rare)
  content plane / other maps (ACL-irrelevant):
    ChannelCustodianMetadataUpdated (the anchor — the REFRESH duty's event) · ChannelMetadataUpdated ·
    ChannelFunctionalMetadataUpdated · ChannelCustodianMetadataCommitThreadLockRequested/Released ·
    ArikuriCreated/Deleted/UpdatedByRoot/TransferAccepted · ArikurisTransferred
  global sets / principal map (projected nowhere in the ACL table):
    NodeUpdated · NodeAdded/RemovedFromScribeSet · ScribeAdminUpdated · NodeAdded/RemovedFromCustodianSet ·
    CustodianAdminUpdated · PrincipalChannelSet   (a future principal-map projection would hook
    PrincipalChannelSet as its own handler — that is what the dispatcher is for)

VERIFIED against the pallet source (exhaustive, 2026-07-09): every write to `Channels` storage and to
`BookUuidToChannel` sits in an extrinsic that emits a relevant-classified event; the scribe/custodian
set removals write ONLY their own set maps (no eventless cascade into channel actant/listener sets —
site-wide revoke is a separate per-channel reconcile that emits normally); `set_principal_channel`
writes only `PrincipalChannelOf`. The remaining eventless-write paths — a runtime migration and a sudo
storage act — are covered by the `System.CodeUpdated` / `Sudo.*` triggers in `acl_relevant`. Re-verify
this table whenever the pallet's storage writes change.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Optional, Union

METARIUM_MODULE = "Metarium"

# the anchor event — `update_custodian_metadata`'s emission: (channel_id, from_kuri, to_kuri)
ANCHOR_EVENT = "ChannelCustodianMetadataUpdated"

# Events that CANNOT change the ACL table (channel→{actants,listeners} + book→channel) — the explicit
# "no" column of the classification above. Everything else from the metarium pallet — including an event
# id this code has never seen — counts as relevant (conservative default: a spurious wholesale apply is
# cheap + idempotent; a missed membership change would be silent staleness).
ACL_IRRELEVANT_EVENTS = frozenset({
    ANCHOR_EVENT, "ChannelMetadataUpdated", "ChannelFunctionalMetadataUpdated",
    "ChannelCustodianMetadataCommitThreadLockRequested",
    "ChannelCustodianMetadataCommitThreadLockReleased",
    "ArikuriCreated", "ArikuriDeleted", "ArikuriUpdatedByRoot",
    "ArikuriTransferAccepted", "ArikurisTransferred",
    "NodeUpdated", "PrincipalChannelSet",
    "NodeAddedToScribeSet", "NodeRemovedFromScribeSet", "ScribeAdminUpdated",
    "NodeAddedToCustodianSet", "NodeRemovedFromCustodianSet", "CustodianAdminUpdated",
})


@dataclass(frozen=True)
class BlockEvent:
    """One decoded pallet event in one block. `attributes` is whatever the chain client decoded
    (tuple-variant events arrive as a list) — handlers own their attribute decode, tolerantly."""

    module_id: str
    event_id: str
    attributes: Any
    block_number: int


def acl_relevant(event: BlockEvent) -> bool:
    """Does this event potentially change the channel-ACL table? (See the classification table above.)

    Beyond the pallet's own events, TWO paths can rewrite its storage with NO metarium event at all —
    which is exactly the decode-drift hole the projection's state-watching invariant exists to close —
    so both trigger conservatively: a runtime upgrade's migration (`System.CodeUpdated` — an
    `on_runtime_upgrade` hook may transform storage directly) and a sudo act (`Sudo.*` — root can
    `set_storage` anything). Both are rare; a triggered apply is a wholesale idempotent snapshot."""
    if event.module_id == METARIUM_MODULE:
        return event.event_id not in ACL_IRRELEVANT_EVENTS
    if event.module_id == "System" and event.event_id == "CodeUpdated":
        return True
    return event.module_id == "Sudo"


Matcher = Union[str, Callable[[BlockEvent], bool]]


class BlockEventDispatcher:
    """Match each block's events against the registered handlers and deliver, isolated: one handler's
    raise is logged and never reaches another handler or the listener's subscription (each duty owns its
    OWN error discipline — the refresh swallows-and-heals, the ACL projector halts its own cursor —
    which is exactly why the dispatcher must not impose one).

      dispatcher.on("ChannelCustodianMetadataUpdated", fn)   # by event id
      dispatcher.on(acl_relevant, fn)                        # by predicate
      dispatcher.on_range_end(fn)                            # once per digested range, with its meta

    `fn(block_number, [BlockEvent])` gets a block's matches in one call (so a handler can coalesce
    within a block); range-end hooks get the listener's `meta` dict (finalized number/hash, chain head)
    — that is where a handler that accumulates across blocks (the ACL trigger) flushes."""

    def __init__(self, *, log: Optional[Callable[[str], Any]] = None):
        self._handlers: list[tuple[Matcher, Callable, str]] = []
        self._range_end: list[tuple[Callable, str]] = []
        self._log = log or (lambda _m: None)

    def on(self, matcher: Matcher, fn: Callable[[int, list], Any], *, label: str = "") -> None:
        self._handlers.append((matcher, fn, label or getattr(fn, "__name__", "handler")))

    def on_range_end(self, fn: Callable[[dict], Any], *, label: str = "") -> None:
        self._range_end.append((fn, label or getattr(fn, "__name__", "handler")))

    @staticmethod
    def _matches(matcher: Matcher, event: BlockEvent) -> bool:
        if callable(matcher):
            return bool(matcher(event))
        return event.event_id == matcher

    def dispatch_block(self, block_number: int, events: list) -> None:
        for matcher, fn, label in self._handlers:
            matched = [e for e in events if self._matches(matcher, e)]
            if not matched:
                continue
            try:
                fn(block_number, matched)
            except Exception as e:  # noqa: BLE001 — isolate: one duty's failure never starves another
                self._log(f"handler {label} failed at block {block_number}: {e}")

    def end_range(self, meta: dict) -> None:
        for fn, label in self._range_end:
            try:
                fn(meta)
            except Exception as e:  # noqa: BLE001 — same isolation as dispatch_block
                self._log(f"range-end handler {label} failed: {e}")


_CURSOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS block_digest_cursor (
    id INTEGER PRIMARY KEY CHECK (id = 1), block_number INTEGER NOT NULL
);
"""


class SqliteBlockCursor:
    """The listener's durable "digested through block N" watermark — a sibling table in the watcher's
    state db (NOT the index db: the digest cursor belongs to the listener, the ACL cursor to the
    projection it feeds; they heal independently on the (re)connect catch-up)."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")   # shares a file with SqliteWatchState
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_CURSOR_SCHEMA)

    def get(self) -> Optional[int]:
        row = self._conn.execute("SELECT block_number FROM block_digest_cursor WHERE id=1").fetchone()
        return int(row[0]) if row else None

    def advance(self, block_number: int) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO block_digest_cursor (id, block_number) VALUES (1, ?)"
                " ON CONFLICT(id) DO UPDATE SET block_number=excluded.block_number",
                (int(block_number),))
