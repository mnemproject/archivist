"""Onboarding tools — the `join_accept` composition (the morning goal, Phase 3).

`join_accept` is a DETERMINISTIC composition, not an intelligence: the operator's approve-click on the
console IS the authorization; this tool only EXECUTES the settled seat flow, in order. It ports the
off-cloud twin `mnem-archivist/ops/join-accept.py` (+ the custodian-session `chain_seat.build_seat_ctx`
detour) into a single, offline-testable tool — and FIXES the bug that detour carried: it SKIPPED the
per-book key seal (step 4), so a joiner got `keyring:[]` and could never read their own book. Here the
seal is mandatory and covered by a test.

The seven steps (each idempotent / rebase-safe; every executed step appends an audit dict
`{step, tx_hash|kuri, skipped}`):

  1. scribe_add(joiner)         — whitelist the joiner into the scribe set          [tools.chain.scribe_add]
  2. fund(joiner, plancks)      — pre-fund the fresh address                        [tools.chain.fund]
  2a. request_seat              — seat the joiner actant+listener on the CUSTODIAN's
                                  request book (their mailbox UP — file requests /
                                  read status); REQUIRED or they are a tier-0 stranger.
                                  Runs BEFORE provision so a failure can't orphan the
                                  freshly-minted principal channel                    [tools.chain.grant]
  3. provision(...)             — the CUSTODIAN creates the joiner's principal book
                                  (custodian configurator; joiner actant+listener)  [stack.provision_book]
  4. seal_content_key           — seal the book's OWN content key to the joiner's
                                  Packet-1 enc_key → the Packet-2 keyring entry      [content.keywrap.seal_key_to]
                                  ← THE PIECE THE OLD DETOUR SKIPPED (the bug we fix)
  4a. seal_request_key          — seal the request book's key too (a request is SEALED
                                  content — the seat alone is not enough)             [content.keywrap.seal_key_to]
  5. file_principal             — build the joiner's principal FROM Packet 1 (verify
                                  BOTH sigs) + file it into the principal book       [content.joinpackets +
                                  (skip → whoami-only if it does not verify)          stack.file_yobj]
  6. file_whoami                — build + file the SEALED whoami, anchor, push index [content.joinpackets +
                                                                                      stack.file_yobj/anchor]
  7. return the Packet-2 join_response payload (channels, principal_channel,
     KEYRING=[the sealed entry from step 4], first_acts=[set_principal_channel]) —
     the CALLER posts it to the intake (kept OUT of the tool so it stays pure).

TESTABILITY IS THE POINT: `join_accept` takes an INJECTED `chain`, `signer`, `stack`, and `verify` seam, so
it calls NO network and imports NO substrate/mnembook/bootstrap. The heavy live wiring lives ONLY in
`custodian_toolbox.livestack` (`build_live_stack` → the `LiveStack` a CALLER puts on `ctx.stack`); the
signer + secret resolution stay in the caller (the mnem-cloud HTTP wrapper), so this module — and the whole
library — never touches `mnem_contracts` / Secret Manager. The one real thing `join_accept` does in-process
is the NaCl/X25519 seal — pure crypto, offline, deterministic — imported lazily so the module stays light.
"""
from __future__ import annotations

import base64
import hashlib
import os
import json
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from ..context import ToolContext
from ..registry import tool
from . import chain as chain_tools
from . import seat_records as sr

# The default funding floor for a fresh (0-balance) joiner — enough to exist on-chain and sign their own
# first act (set_principal_channel). Overridable per-call via params["plancks"]. Defined locally (not read
# off `chain_tools` at import time) so registering both tool modules can't trip a circular-import cycle;
# it mirrors `tools.chain.MAI` / `tools.chain.SS58_FORMAT`.
DEFAULT_FUND_PLANCKS = 10**12
SS58_FORMAT = 42

# PROJECTION — how the joiner's book becomes READABLE through the master index (path→kuri resolution).
# UNDERSTANDING THE SYSTEM (do not "fix" this by hammering the keyed push):
#   • The path→kuri projection is KEYLESS — the folder tree is UNSEALED (index projection_cascade.py), so
#     it needs NO book key to reconcile.
#   • The RACE-FREE guarantee is the projection-event CASCADE: the chain watcher posts /projection-event on
#     the custodian-metadata change (the anchor), the index enqueues a Cloud Task `adopt` that walks the
#     unsealed tree from the content store keylessly and stamps the root LAST (self-healing via Cloud Tasks
#     retry). It does NOT depend on the ACL projection.
#   • The custodian write-through push (`push_projection`) is only an IMMEDIACY optimization, and it is
#     ACL-gated (`is_actant(custodian)`), so on a JUST-CREATED channel it inherently races the ACL
#     projection → a 403 is EXPECTED here and is NOT a failure. Fire it briefly, best-effort; the cascade is
#     what guarantees the landing.
# So the seat does not chase the push — it fires it briefly, then VERIFIES the projection actually landed via
# the keyless, un-gated index read (below). That catches a genuinely-broken cascade while never alarming on
# the normal race.
_PROJECTION_PUSH_DELAYS = (1.0, 2.0)             # brief best-effort push (immediacy only; cascade guarantees)
_PROJECTION_VERIFY_DELAYS = (2.0, 3.0, 5.0, 5.0)  # ~15s to confirm path→kuri landed (push OR cascade)
_PROJECTION_VERIFY_TIMEOUT = 5.0                  # per-read cap so a HUNG index can't stretch the lock hold


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _push_projection_with_retry(push: Callable[[str, int, bytes], None], book_uuid: str, channel_id: int,
                                key: bytes, *, sleep: Callable[[float], None],
                                delays: "tuple[float, ...]" = _PROJECTION_PUSH_DELAYS
                                ) -> tuple[bool, Optional[Exception]]:
    """BEST-EFFORT immediacy push of the book's path→kuri projection to the master index. `push` is ONE
    attempt (raises on a rejected/failed push — the index's ACL gate `is_actant(custodian)` is briefly false
    on a just-created channel → a 403 that is EXPECTED, not a failure). A couple of brief retries only; the
    seat does NOT chase this — the keyless projection-event cascade is the race-free guarantee, and the seat
    VERIFIES the landing separately. Returns `(pushed, last_exc)`; the caller ignores a failure (the verify
    below is the real signal). `sleep` is injected so tests run instantly."""
    last_exc: Optional[Exception] = None
    for i in range(len(delays) + 1):
        try:
            push(book_uuid, channel_id, key)
            return True, None
        except Exception as exc:  # noqa: BLE001 — any push failure is retryable; the seat never dies on it
            last_exc = exc
            if i < len(delays):
                sleep(delays[i])
    return False, last_exc


def _verify_projection_landed(verify: Callable[[str, int, str], bool], book_uuid: str, channel_id: int,
                              index_url: str, *, sleep: Callable[[float], None],
                              delays: "tuple[float, ...]" = _PROJECTION_VERIFY_DELAYS) -> bool:
    """Poll (keyless) until `index_url` actually holds this book's path→kuri projection at the anchored root
    — i.e. the joiner can READ it — regardless of WHICH mechanism landed it (the best-effort push or the
    projection-event cascade). `index_url` is the index the JOINER is told to read (the whoami/Packet-2
    `content_index`), so the check is against the exact surface they use — not necessarily the toolbox's own
    push target. `verify(book_uuid, channel_id, index_url)` returns True iff that index's projected root
    equals the chain's anchored root; it must NEVER raise (a transient error counts as not-yet-landed).
    Returns True on the first success, else False after the bounded window. `sleep` is injected for tests."""
    for i in range(len(delays) + 1):
        try:
            if verify(book_uuid, channel_id, index_url):
                return True
        except Exception:  # noqa: BLE001 — a transient index read is just "not yet"; never fail the seat
            pass
        if i < len(delays):
            sleep(delays[i])
    return False


# ---- step 4: the secret exchange (ported from ops/seal-content-key.py) -------------------


def seal_book_key_entry(book_uuid: str, channel: Any, enc_key_hex: str, content_key: bytes,
                        *, book_label: Optional[str] = None,
                        hybrid_public_hex: Optional[str] = None, recipient: Optional[dict] = None,
                        hybrid: bool = True, classical: bool = False) -> dict:
    """Seal `content_key` to the joiner's X25519 `enc_key_hex` and return the Packet-2 keyring entry
    `{bookUUID, channel, book_label, sealed_key_b64, sha256[, scheme]}`. The raw key never appears in the entry.

    THE SCHEME (build plan N3b). Pass `recipient`, the joiner's VERIFIED record (the principal built from a verified
    Packet 1, `principal_from_join_request`, which carries `enc_keys[]` only when the packet's signature covers the
    hybrid key; or a verified principal read from the book): the entry is sealed by mnem-core's
    `keydelivery.join_keyring_entry`, v2 to the joiner's PQ-seed hybrid key and NEVER v1 when the record carries a
    PQ-seed entry (`KeyDeliveryError`, nothing returned), v2 to an old-label key [transition], else v1. Its
    `enc_key` must be `enc_key_hex`. `hybrid_public_hex` is the mechanical form (v2 to exactly that key). With
    neither, nothing is sealed (`ValueError`) unless `classical=True` says, deliberately, that the recipient publishes
    no hybrid key: only then is the entry v1 (the rule of ops/seal-content-key.py's `--classical`). A missing record
    is therefore never a silent v1 seal.

    BOUND TO THE BOOK: sealed with the SAME per-book AAD/context the canonical grant/read path uses
    (`content.keygrants._context` = `mnem-content-key:<bookUUID>`), so a key sealed for book A cannot be
    unwrapped as book B, and the joiner unwraps it through the canonical read path without a context
    mismatch. Heavy imports are lazy (this module must import without `content` on the path)."""
    from content.keygrants import _context  # noqa: PLC0415 — lazy: keep the module import-light
    from content.keywrap import PUB_V2_LEN, WRAP_SCHEME_V2, seal_key_to, seal_key_to_v2  # noqa: PLC0415

    if len(content_key) != 32:
        raise ValueError(f"content key must be 32 bytes, got {len(content_key)}")
    if classical and (recipient is not None or hybrid_public_hex is not None):
        raise ValueError("classical=True is the v1 path for a recipient with no record and no hybrid key; "
                         "not with recipient or hybrid_public_hex")
    if recipient is not None:
        from content.keydelivery import join_keyring_entry  # noqa: PLC0415
        if hybrid_public_hex is not None:
            raise ValueError("pass recipient (the scheme is chosen by its entry) or hybrid_public_hex, not both")
        if str(recipient.get("enc_key") or "").lower() != str(enc_key_hex).lower():
            raise ValueError("the recipient record's enc_key is not enc_key_hex")
        entry = join_keyring_entry(book_uuid, channel, content_key, recipient, hybrid=hybrid, book_label=book_label)
        entry["channel"] = channel     # the caller's channel as given (core stringifies it), as the v1 path keeps it
        return entry
    scheme = None
    if hybrid_public_hex is not None:     # v2 (post-quantum): the joiner's published hybrid key, X25519 half == enc_key_hex
        hybrid = bytes.fromhex(hybrid_public_hex)
        if len(hybrid) != PUB_V2_LEN or hybrid[:32] != bytes.fromhex(enc_key_hex):
            raise ValueError("hybrid_public_hex must be the 1600-byte hybrid key whose X25519 half is enc_key_hex")
        sealed = seal_key_to_v2(content_key, hybrid, context=_context(book_uuid))
        scheme = WRAP_SCHEME_V2
    elif classical:
        sealed = seal_key_to(content_key, bytes.fromhex(enc_key_hex), context=_context(book_uuid))
    else:
        raise ValueError("seal_book_key_entry needs the recipient's verified record (recipient=) or its hybrid key "
                         "(hybrid_public_hex=); a v1 seal needs classical=True, said on purpose")
    return {"bookUUID": book_uuid, "channel": channel, "book_label": book_label or book_uuid,
            "sealed_key_b64": base64.b64encode(sealed).decode("ascii"),
            "sha256": hashlib.sha256(sealed).hexdigest(),
            **({"scheme": scheme} if scheme else {})}


def _live_sr25519_verify(address: str, msg: bytes, sig: str) -> bool:
    """Verify an sr25519 signature by `address` (ss58) over `msg` — the trusted-side check for a joiner's
    Packet-1 signatures (mirrors ops/join-accept.py). Live-only (needs substrate-interface); False on error."""
    from substrateinterface import Keypair  # noqa: PLC0415 — live-only, intentionally lazy

    try:
        return Keypair(ss58_address=address).verify(msg, bytes.fromhex(sig.removeprefix("0x")))
    except Exception:  # noqa: BLE001
        return False


# ---- the composition --------------------------------------------------------------------


_QUOTED_WITH_AT_RE = __import__("re").compile(r"""(['"])[^'"]*@[^'"]*\1""")
_EMAILISH_RE = __import__("re").compile(r"[^\s'\"<>,;:]*@[^\s'\"<>,;]*")


def _redact_emails(text: str) -> str:
    """`text` with every quoted value containing an `@`, and then every email-shaped run, replaced — for
    messages that may quote what a joiner declared (a malformed one can carry a name before the `@`)."""
    return _EMAILISH_RE.sub("<email>", _QUOTED_WITH_AT_RE.sub("'<email>'", text))


def directory_register(stack: Any, *, directory: dict, dep: dict, principal: dict, joiner: str, custodian: str,
                       principal_book: str, principal_channel: int, signer: Any, now: str) -> dict:
    """Step 6c of the seat: file (or MERGE) the joiner's `actant` record in the deployment's directory
    databook. Returns the audit entry; NEVER raises — a directory failure must not cost the seat, so every
    failure is a `deferred` entry with the reason.

    Two lanes. A stack that can OPEN the directory book (`Stack.open_book`; `LiveStack` exposes the raw
    stack as `.raw`) goes through `DirectoryBook`: the book is LOADED to its anchored root first (a fresh
    `Databook` reads nothing until it is loaded — `has_path` answers from memory, so an unloaded book made a
    repeated seat look like a first seat and wiped the record), the existing record of a resumed or repeated
    seat is MERGED (its confirmed emails, environments, role and status all kept), the email-conflict check
    runs BEFORE anything is filed, and the index stays consistent. A stack that cannot open the book (a bare
    fake) files the record alone and leaves the index to `ops/directory.py reindex`, saying so.

    The joiner's `profile.email` is SELF-DECLARED, so it lands in `emails_pending`, never in `emails` (the
    mailbox lookup key): a joiner cannot squat an address by claiming it at the door; a custodian's
    `register --email` is what confirms it. No processing environments are set here either — those are the
    custodian's later act when a project join is approved.

    A landed entry carries the record AS FILED under `_record` (read back from the book in the first lane),
    for step 6d to copy into the joiner's principal book; `join_accept` pops it before the entry reaches the
    audit."""
    try:
        from content import directory_actant as da  # noqa: PLC0415 — inside the try: an older `content` is a deferral, not a crash

        d_book, d_ch = str(directory["uuid"]), int(directory["channel"])
        if d_ch <= 0:
            raise ValueError(f"directory_databook.channel must be a real channel, got {directory['channel']!r}")
        prof = principal.get("profile") or {}
        declared = [prof["email"]] if prof.get("email") else []
        name = principal.get("display_name") or prof.get("full_name") or joiner
        coords = {"uuid": principal_book, "channel": principal_channel}
        raw_stack = getattr(stack, "raw", None)
        raw_stack = raw_stack() if callable(raw_stack) else (raw_stack or stack)
        open_book = getattr(raw_stack, "open_book", None)
        if open_book is not None:
            db = open_book(d_book, d_ch)
            # LOAD BEFORE THE FIRST READ. `Databook` freshens itself only on its first WRITE; its reads
            # answer from whatever is in memory, which for a fresh instance is nothing. `resume()` takes the
            # local projection (same node), `refresh()` the chain-anchored root (any node).
            for reload in (getattr(db, "resume", None), getattr(db, "refresh", None)):
                if reload is not None:
                    reload()

            def _read(p: str):
                return db.retrieve(p) if db.has_path(p) else None

            def _write(p: str, data: bytes, ytype: str) -> None:
                db.file_leaf(p, data, signer=signer, ytype=ytype)

            book = da.DirectoryBook(_read, _write, genesis=dep["genesis"])
            existing = book.read_actant(joiner) or {}
            record = da.build_actant(
                existing.get("display_name") or name, joiner, genesis=dep["genesis"],
                deployment=dep["deployment_name"],
                processing_environments=existing.get("processing_environments") or [],
                emails=existing.get("emails") or [],
                emails_pending=list(existing.get("emails_pending") or []) + declared,
                registered_at=existing.get("registered_at") or now,
                registered_by=existing.get("registered_by") or custodian,
                source=existing.get("source") or "join", addresses=existing.get("addresses") or (),
                addresses_pending=existing.get("addresses_pending") or (),
                status=existing.get("status") or "active", principal_book=coords, rpc=existing.get("rpc"),
                **{k: existing[k] for k in da.PERSON_FIELDS if k in existing})
            book.ensure_types()
            path = book.register(record, now=now)
            db.anchor(signer=signer, committed_at=now)
            try:                                 # it LANDED: a failed read-back must not report otherwise
                filed = book.read_actant(joiner) or record
            except Exception:  # noqa: BLE001
                filed = record
            return {"step": "directory_register", "skipped": False, "landed": True, "path": path,
                    "index": "updated", "resumed": bool(existing), "_record": filed}
        d_key = stack.key_for(d_book)
        record = da.build_actant(name, joiner, genesis=dep["genesis"], deployment=dep["deployment_name"],
                                 emails_pending=declared, registered_at=now, registered_by=custodian,
                                 source="join", principal_book=coords)
        rec_kuri = stack.file_yobj(d_book, d_ch, d_key, record, da.actant_path(joiner), signer=signer,
                                   ytype=da.ACTANT_YTYPE, public=False)
        stack.anchor(d_book, d_ch, d_key, signer=signer, committed_at=now)
        return {"step": "directory_register", "skipped": False, "landed": True, "kuri": rec_kuri,
                "index": "deferred (run ops/directory.py reindex)", "_record": record}
    except Exception as exc:  # noqa: BLE001 — best-effort: the seat + Packet 2 must complete regardless
        # A declared email can ride the message (`normalize_email` quotes what it refused): redact anything
        # email-shaped before it reaches stderr or the audit (which lands in a ChainAction record).
        safe = _redact_emails(f"{type(exc).__name__}: {exc}")[:200]
        print(f"[join_accept] directory_register deferred: {safe}", file=sys.stderr, flush=True)
        return {"step": "directory_register", "skipped": True, "deferred": True, "detail": safe}


def system_ledger(stack: Any, book: Any, channel: Any) -> Any:
    """The custodian's ledger (its principal book, ch1) to resolve a system namespace against (NS6), or None when
    the coordinates are absent or it cannot be opened. None is NOT "pending": the Stack then resolves through its
    own default ledger (`stack.inventory`) — placed when that ledger holds the namespace, pending (never failed)
    when it does not or cannot be read."""
    if not book or channel in (None, "", 0, "0"):
        return None
    raw_stack = getattr(stack, "raw", None)
    raw_stack = raw_stack() if callable(raw_stack) else (raw_stack or stack)
    opener = getattr(raw_stack, "conversation_book", None)
    if opener is None:
        return None
    try:
        return opener(str(book), int(channel))
    except Exception:  # noqa: BLE001 — an unopenable ledger resolves nothing; the placement is pending
        return None


def _placement_of(stack: Any, book_uuid: Any) -> Any:
    fn = getattr(stack, "placement_of", None)
    try:
        return fn(book_uuid) if fn is not None else None
    except Exception:  # noqa: BLE001 — a report, never a reason to fail the act that already landed
        return None


def _open_loaded(stack: Any, book: str, channel: int, *, key: Any = None) -> Any:
    """A Databook over (book, channel), LOADED before its first read (a fresh one answers reads from memory,
    which is empty until loaded). Needs a stack that can open books (`Stack.open_book`; `LiveStack.raw`)."""
    raw_stack = getattr(stack, "raw", None)
    raw_stack = raw_stack() if callable(raw_stack) else (raw_stack or stack)
    open_book = getattr(raw_stack, "open_book", None)
    if open_book is None:
        raise RuntimeError("this needs a stack that can open books (Stack.open_book)")
    return _loaded(open_book(str(book), int(channel), key=key) if key is not None else open_book(str(book), int(channel)))


def _loaded(db: Any) -> Any:
    """`db`, loaded: the local projection first, then the chain-anchored root."""
    for reload in (getattr(db, "resume", None), getattr(db, "refresh", None)):
        if reload is not None:
            reload()
    return db


def _anchored_root(db: Any) -> str:
    """The chain's anchored root of `db`'s channel, read right after loading — the base every anchor of this
    write is PINNED to, so a writer that lands in between makes our anchor fail: what this write decided,
    it decided from the book as it was (`Databook.anchor` would re-apply it on top of the new one)."""
    return db.archiver.mnembook.channel_custodian_metadata(db.channel_id) or ""


def _settled_root(db: Any) -> str:
    """`_anchored_root`, for a write whose DECISION is read from `db`: raises `ConcurrentChange` when the chain moved on
    from the root `db` was loaded at. Pinning to the newer root would pass the anchor's check and drop what the other
    writer landed in between (a revocation, say)."""
    root = _anchored_root(db)
    tree = getattr(db, "_tree", None)
    if tree is not None and (tree.root_kuri or "") != root:           # an empty load counts: its first anchor may have landed
        raise ConcurrentChange("the book changed while it was being read; try again")
    return root


#: How many times a writer opens a book that moves while it is being read, before it refuses.
SETTLE_TRIES = 3


def _settled(opened: Callable[[], Any]) -> tuple:
    """`(db, root)`: the book `opened()` gives (loaded), and the root to pin this write to, which is the root it was
    loaded at. A book that moves meanwhile is opened again, up to `SETTLE_TRIES` times (nothing has been decided from
    it yet), then `ConcurrentChange`. EVERY writer that pins its anchor starts here, or calls `_settled_root` right
    before its first write when its checks came first; `_anchored_root` alone says where the chain is, not what was read.

    A channel that holds NOTHING while this machine's projection holds a root is a first save that never landed: the two
    would differ for ever, so that leftover is set aside (`Databook.base_on_anchored`) and the write starts from the
    empty book the chain has."""
    never_saved = False
    for left in reversed(range(SETTLE_TRIES)):
        db = opened()
        if never_saved:
            db.base_on_anchored()
        try:
            return db, _settled_root(db)
        except ConcurrentChange:
            if not left:
                raise
            never_saved = not _anchored_root(db)
    raise AssertionError("unreachable")


def _open_settled(stack: Any, book: str, channel: int, *, key: Any = None) -> tuple:
    """`_open_loaded` for a write: `(db, root)`, see `_settled`."""
    return _settled(lambda: _open_loaded(stack, book, channel, **({"key": key} if key is not None else {})))


class ConcurrentChange(RuntimeError):
    """The book moved between our load and our anchor: nothing of ours landed over the other writer's."""


class AddressRefused(RuntimeError):
    """The directory step refused the joiner's address because of its `status` there (revoked, rotated, or a record that
    names nobody)."""

    def __init__(self, status: str, message: Optional[str] = None):
        super().__init__(message or f"this address is {status} in the directory")
        self.status = status


class AnchorRaised(RuntimeError):
    """The anchor call raised, and the live root says this write is NOT simply absent: `landed` is True when the live
    root is the very root this write anchors (it landed, then the call raised: a timeout after submission, say), and
    None when the live root could not be read again (nobody can say whether it landed). The message names exception
    types only. A caller must never report either as "nothing landed"."""

    def __init__(self, message: str, *, landed: Optional[bool]):
        super().__init__(message)
        self.landed = landed


def anchor_failure(exc: BaseException, fallback: str) -> str:
    """The reason a handler gives for `exc`: an `AnchorRaised` says whether the write landed (and never "could
    not" or "nothing landed" when it did); a `ConcurrentChange` says that it did not and to try again; any other
    exception keeps the handler's own `fallback`."""
    if isinstance(exc, ConcurrentChange):
        return "the book changed while this was being made; nothing of this write landed; try again"
    if isinstance(exc, AnchorRaised):
        return f"{exc}; it is in the book: read it back before doing it again" if exc.landed else str(exc)
    return fallback


def copy_deferred(exc: BaseException) -> str:
    """What an identity-copy step records when filing the copy raised: `deferred (<Type>); run refile_identity`, and
    for an `AnchorRaised` whether the copy landed (or may have). It keeps the `deferred` prefix either way: the
    refile is idempotent, so it is the right next step even for a copy that landed."""
    if isinstance(exc, AnchorRaised):
        said = ("it landed, then the anchor call raised" if exc.landed
                else "it may have landed: the anchor raised and the book's root could not be read again")
        return f"deferred ({said}); run refile_identity, which finds it there or files it"
    return f"deferred ({type(exc).__name__}); run refile_identity"


def _pinned_anchor(db: Any, root: str, *, signer: Any, now: str) -> Optional[str]:
    """`db.anchor` pinned to `root`. When the anchor raises, the live root is read again to say what happened:
    still `root` → nothing of this write landed (the original exception is re-raised); this write's own root →
    it LANDED, then the call raised (`AnchorRaised`, landed True); unreadable → unknown (`AnchorRaised`, landed
    None); any other root → another writer's anchor is live (`ConcurrentChange`)."""
    tree = getattr(db, "_tree", None)
    ours = getattr(tree, "root_kuri", None) if tree is not None else None   # the root this write anchors
    try:
        return db.anchor(signer=signer, committed_at=now, from_root=root)
    except Exception as exc:  # noqa: BLE001 — a CAS refusal, or the chain moved under us
        try:
            live = db.archiver.mnembook.channel_custodian_metadata(db.channel_id) or ""
        except Exception as read_exc:  # noqa: BLE001
            raise AnchorRaised(f"the anchor raised ({type(exc).__name__}) and the book's root could not be read "
                               f"again ({type(read_exc).__name__}): whether this write landed is not known; read "
                               "the book before re-driving it", landed=None) from None
        if live == root:
            raise exc
        if isinstance(ours, str) and ours and live == ours:
            raise AnchorRaised(f"this write's anchor landed (the book's root is now this write's), then the call "
                               f"raised ({type(exc).__name__})", landed=True) from None
        raise ConcurrentChange("the book changed while this write was being made; re-drive it") from None


def file_invite_prefill(stack: Any, *, ch1_book: str, ch1_channel: int, invite_id: str, first_name: str,
                        last_name: Optional[str] = None, email: Optional[str] = None, issued_by: str,
                        signer: Any, now: str) -> dict:
    """File the custodian's prefill for one intake link (A3): name + email, SEALED in the custodian's own ch1
    principal book at `/invites/<aa>/<invite id>.json`, then anchor. Raises on a bad value (naming the field,
    never the value) — this is the custodian's own act, so a refusal goes back to them."""
    from content import invite_prefill as ip  # noqa: PLC0415

    if not ch1_book or not ch1_channel or int(ch1_channel) <= 0:
        raise ValueError("the custodian's ch1 principal book is not configured")
    doc = ip.build_prefill(invite_id=invite_id, first_name=first_name, last_name=last_name, email=email,
                           issued_by=issued_by, issued_at=now)
    db, root = _open_settled(stack, ch1_book, int(ch1_channel))
    path = ip.prefill_path(invite_id)
    db.file_leaf(path, ip.prefill_bytes(doc), signer=signer, ytype="/ytypes/invite_prefill/")
    _pinned_anchor(db, root, signer=signer, now=now)
    return {"filed": True, "invite_id": invite_id, "path": path}


def read_invite_prefill(stack: Any, *, ch1_book: str, ch1_channel: int, invite_id: str) -> Optional[dict]:
    """The prefill for `invite_id`, or None when there is none (or it is not well-formed for that invite)."""
    from content import invite_prefill as ip  # noqa: PLC0415

    db = _open_loaded(stack, ch1_book, int(ch1_channel))
    path = ip.prefill_path(invite_id)
    if not db.has_path(path):
        return None
    return ip.read_prefill(db.retrieve(path), invite_id=invite_id)


def consume_invite_prefill(stack: Any, *, ch1_book: str, ch1_channel: int, invite_id: str, signer: Any,
                           now: str) -> None:
    """Unfile the prefill a seat just applied, and anchor: it is used once, by one person, and the name and
    email it holds do not stay in ch1 after it has done its job. (Tree retirement: earlier anchored roots
    still reach the sealed bytes — deleting content is deaccession, a separate act.)"""
    from content import invite_prefill as ip  # noqa: PLC0415

    db, root = _open_settled(stack, ch1_book, int(ch1_channel))
    path = ip.prefill_path(invite_id)
    if db.has_path(path):
        db.unfile_records([path])
        _pinned_anchor(db, root, signer=signer, now=now)


def read_prefill_for(stack: Any, params: dict, *, ch1_book: Any, ch1_channel: Any) -> tuple:
    """`(prefill | None, note | None)` for a join that came through a prefilled invite (A3: `params.invite_id`):
    the custodian's name and email from ch1, or a note saying why the joiner's declared values are used. READS
    only — the seat consumes the prefill later, once it is applied. Never raises."""
    invite_id = params.get("invite_id")
    if not invite_id:
        return None, None
    if not (ch1_book and ch1_channel):
        return None, "no ch1 principal book configured; declared values used"
    try:
        prefill = read_invite_prefill(stack, ch1_book=ch1_book, ch1_channel=int(ch1_channel),
                                      invite_id=str(invite_id))
    except Exception as exc:  # noqa: BLE001 — best-effort: fall back to the declared values
        return None, f"prefill unreadable ({type(exc).__name__}); declared values used"
    return (prefill, None) if prefill else (None, "no prefill for this invite; declared values used")


def read_seat_inputs(stack: Any, params: dict, *, ch1_book: Any, ch1_channel: Any, now: str,
                     joiner: Optional[str] = None) -> dict:
    """What the custodian decided ahead of this join, read ONCE for both `seat_preview` and `join_accept` so
    the approval card and the seat agree: `{prefill, prefill_note, invite, invite_note, invite_unreadable,
    source}`.

    An invite that may be applied (content.invites in the directory book: open, or already used by this same
    joiner on a re-run; see `invites.read_invite_for`) carries the custodian's names and email AND the grants;
    its names are the prefill (`source: "invite"`). Without one, the A3 prefill in ch1 is read as before
    (`source: "ch1"`), and why the invite does not apply is said in `invite_note`. Never raises."""
    from .invites import UNREADABLE, read_invite_for  # noqa: PLC0415 — invites imports this module

    invite, invite_note = read_invite_for(stack, params, now=now, joiner=joiner)
    unreadable = bool(invite_note and invite_note.startswith(UNREADABLE))
    if invite is not None:
        from content.invites import prefill_of  # noqa: PLC0415

        return {"prefill": prefill_of(invite), "prefill_note": None, "invite": invite, "invite_note": None,
                "invite_unreadable": False, "source": "invite"}
    prefill, note = read_prefill_for(stack, params, ch1_book=ch1_book, ch1_channel=ch1_channel)
    return {"prefill": prefill, "prefill_note": note, "invite": None, "invite_note": invite_note,
            "invite_unreadable": unreadable, "source": "ch1" if prefill else None}


def directory_identity_register(stack: Any, *, directory: dict, dep: dict, principal: dict, joiner: str,
                                custodian: str, principal_book: str, principal_channel: int, principal_key: Any,
                                signer: Any, now: str, prefill: Optional[dict] = None,
                                attach: Optional[str] = None, label: Optional[str] = None,
                                via: str = "join", machine: Optional[dict] = None,
                                machine_of: Optional[str] = None, confirmation: Any = None,
                                invite: Optional[dict] = None, verify: Any = None,
                                fingerprint: Optional[str] = None) -> dict:
    """Step 6c under the IDENTITY model (docs/directory-and-team-roles-plan.md §2.4; YIP-0034): put the joiner
    into the deployment's directory as ONE sealed identity document (content.directory_identity), and file the
    person's own sealed copy at `/identity.json` in their principal book, so it is there when they unwrap their
    keys. Runs instead of 6c/6d when the deployment's `directory_model` is "identity" (set by the A6
    migration once the directory book holds actant 2.0.0). Returns the audit entry; NEVER raises.

    The name and email are the joiner's DECLARED values (the principal's `display_name` / `profile.full_name`,
    `profile.email`), so the email is recorded UNCONFIRMED. A3 replaces them with the custodian's prefill from
    the intake link. An email another person already holds is left off (said in the audit), never reassigned.
    A repeated seat finds the person already there and changes nothing.

    Needs a stack that can OPEN books (`Stack.open_book`; `LiveStack` exposes the raw stack as `.raw`): the
    identity lane must read what it writes, which a bare `file_yobj` stack cannot.

    `machine` (`seat_records.seat_machine`: `{kind, headless_actant}`) files the joiner's `machine` record (1.3.0,
    owner `{handle}`, at BOTH path families) in the same pinned batch as the address. `machine_of` (an invite for
    one more machine of that person) binds the address to them only after the confirmation is checked AGAIN here
    against the directory as it stands (`content.machine_confirm`); without it nothing is written."""
    try:
        from content import directory_identity as di  # noqa: PLC0415 — an older `content` is a deferral, not a crash

        d_book, d_ch = str(directory["uuid"]), int(directory["channel"])
        if d_ch <= 0:
            raise ValueError(f"directory_databook.channel must be a real channel, got {directory['channel']!r}")
        raw_stack = getattr(stack, "raw", None)
        raw_stack = raw_stack() if callable(raw_stack) else (raw_stack or stack)
        open_book = getattr(raw_stack, "open_book", None)
        if open_book is None:
            raise RuntimeError("the identity directory needs a stack that can open books (Stack.open_book)")
        # loaded before the first read, and settled: every check below reads THIS snapshot, and the anchor pins it
        db, d_root = _settled(lambda: _loaded(open_book(d_book, d_ch)))
        people = di.IdentityDirectory(di.databook_transport(db, signer=signer), key=db.key,
                                      genesis=dep["genesis"], deployment=dep["deployment_name"])
        entry = {"step": "directory_identity", "skipped": False}
        # THE CUSTODIAN'S WORD (A3) when there is a prefill, else what the joiner declared — the SAME function
        # `seat_preview` used, so the record matches what the custodian approved.
        decl = sr.declared_identity(principal, prefill)
        names, email = decl["names"], decl["email"]      # a malformed email is left off, never echoed
        declared_email = decl.get("email_note")
        known = people.resolve(joiner)
        if known is None and db.has_path(di.address_path(joiner)):
            # damaged, and maybe a revoked one's: `create` would make a new person of it and list it as active
            raise AddressRefused("damaged", "the directory's record of this address cannot be read")
        if known is not None:
            # ANOTHER DEVICE OF SOMEONE ALREADY HERE (the custodian added this address to them), or a re-seat:
            # the person exists; nothing is created.
            if known["status"] not in ("pending", "active"):
                raise AddressRefused(known["status"])
            handle = known["handle"]
            entry["existing"] = True
            # a row added before its seat (or by the backfill) names no principal book yet: it is this one now
            row = next((a for a in known["identity"]["addresses"] if a["address"] == joiner), {})
            if not row.get("principal_book") or (label and not row.get("device")):
                people.set_address_fields(
                    handle, joiner, actor=custodian, now=now, device=(label if not row.get("device") else None),
                    principal_book=(None if row.get("principal_book")
                                    else {"uuid": principal_book, "channel": principal_channel}))
        elif attach and attach not in ("new", "existing"):
            # THE CUSTODIAN CHOSE an existing person (their name and email match, checked by `plan_seat` a moment
            # ago and covered by the approved digest), or the INVITE NAMED them (`attach_handle`, via "invite":
            # someone directory_add_person made before they had an address): this address is theirs. Their
            # names and email are kept.
            if machine_of:
                # ONE MORE MACHINE: the confirmation checked again HERE, right before the write (a retire or a
                # suspension since the plan wins); without a valid one this address is bound to no one
                from content import directory_machine as dmach  # noqa: PLC0415
                from content.machine_confirm import confirmation_refusal  # noqa: PLC0415
                if attach != machine_of:
                    raise RuntimeError(f"the invite adds a machine to {machine_of}, not {attach}")
                conf = confirmation if isinstance(confirmation, dict) else None
                why = confirmation_refusal(
                    confirmation, invite=invite or {}, joiner=joiner, identity=people.identity(machine_of),
                    records=dmach.directory_records(db, addresses=[joiner] + (
                        [conf["confirmer"]] if conf and isinstance(conf.get("confirmer"), str) else [])),
                    verify=verify)
                if why:
                    raise RuntimeError(f"{why.removesuffix('; nothing was written')}; this address was not bound "
                                       "to them")
            elif via == "invite":
                # checked again HERE, right before the write: a second seat through another invite naming the
                # same person may have bound them since this seat's plan was made
                from content.invites import attach_refusal  # noqa: PLC0415
                why = attach_refusal(people.identity(attach), attach, joiner=joiner)
                if why:
                    raise RuntimeError(f"{why}; this address was not bound to them")
            people.add_address(attach, joiner, actor=custodian, now=now, via=via, device=label,
                               principal_book={"uuid": principal_book, "channel": principal_channel})
            handle = attach
            entry["attached"] = True
            if prefill:
                # the prefill decided the match: consume it, so a forwarded link cannot match this person again
                entry["names"] = "prefilled by the custodian"
        else:
            kw = dict(address=joiner, actor=custodian, now=now, **names, email=email,
                      email_confirmed=False, principal_book={"uuid": principal_book, "channel": principal_channel},
                      via="join", source="join", device=label)
            try:
                handle = people.create(**kw)
                if prefill:
                    entry["names"] = "prefilled by the custodian"
            except di.EmailInUse:
                handle = people.create(**{**kw, "email": None})
                entry["email"] = "declared email already belongs to another person; left off"
                if prefill:
                    entry["names"] = "prefilled by the custodian"
            if declared_email:
                entry["email"] = "declared email was not a single address; left off"
        if machine and not entry.get("existing"):
            # the address this seat newly binds (an address already here keeps what it had: a person seated before
            # machine 1.3.0 is not reclassified by a re-seat)
            entry["machine"] = file_seat_machine(db, people, handle=handle, joiner=joiner, kind=machine["kind"],
                                                 fingerprint=fingerprint, signer=signer, now=now)
        _pinned_anchor(db, d_root, signer=signer, now=now)
        entry.update({"landed": True, "handle": handle})
        doc = people.identity(handle)

        # the person's own sealed copy — the directory is the record; this is what THEIR key can read. Reported
        # on its own: a failed copy must not read as a failed directory write.
        try:
            entry["copy"] = sr.file_identity_copy(open_book, principal_book=principal_book,
                                                  principal_channel=principal_channel,
                                                  principal_key=principal_key, doc=doc, signer=signer, now=now)
        except Exception as exc:  # noqa: BLE001
            print(f"[join_accept] identity copy deferred: {type(exc).__name__}", file=sys.stderr, flush=True)
            entry["copy"] = copy_deferred(exc)
        if entry.get("attached") or entry.get("existing"):
            # ONE PERSON, EVERY KEY: their other addresses' books get the document with this address in it
            others = {a: r for a, r in sr.refresh_copies(raw_stack, people, handle, signer=signer, now=now).items()
                      if a != joiner}
            if others:
                entry["other_copies"] = others
        return entry
    except Exception as exc:  # noqa: BLE001 — best-effort: the seat + Packet 2 must complete regardless
        # the TYPE only, and our own messages only: a library or schema error can carry a declared value
        safe = str(exc)[:200] if isinstance(exc, (RuntimeError,)) or type(exc).__name__ in (
            "AlreadyInDirectory", "InvalidRecord", "NotInDirectory") else type(exc).__name__
        print(f"[join_accept] directory_identity deferred: {safe}", file=sys.stderr, flush=True)
        out = {"step": "directory_identity", "skipped": True, "deferred": True, "detail": safe}
        if attach and attach not in ("new", "existing"):
            # the seat was binding this address to a person ALREADY here (an `attach_handle` invite, the custodian's
            # match, or one more machine of theirs): its retry is the seat again, which checks that binding (and
            # the machine confirmation) once more. refile_identity's `create` would make a second person.
            out["binds_to"] = attach
            if machine_of:
                out["machine_of"] = machine_of
        if isinstance(exc, AddressRefused):
            out["refused_status"] = exc.status          # step 6e: no invite of any kind grants to this address
        elif type(exc).__name__ == "AlreadyInDirectory":
            # the address is someone's already, though its record did not lead to them: it may be a revoked one
            out["refused_status"] = "already in the directory"
        if isinstance(exc, AnchorRaised):
            # never "deferred" as if nothing were written: the directory record may be there (landed True) or
            # nobody can tell (None). Still no `landed`, so the invite's grants stay skipped (fail closed); the
            # retry, refile_identity, finds the person when the record is there and files their copy.
            out["directory_landed"] = exc.landed
        return out


def file_seat_machine(db: Any, people: Any, *, handle: str, joiner: str, kind: str, fingerprint: Optional[str],
                      signer: Any, now: str) -> str:
    """File the `machine` record (1.3.0) of the address a seat just bound to `handle`, UNANCHORED (the caller's
    pinned anchor lands it with the address): owner `{handle}`, `kind` as the plan approved, keyed at the old path
    by the person's first address ever bound (fixed for life), filed at both path families (`file_machine`). That
    address is only the KEY their machines are grouped under, so it is used even when it is revoked: another key would
    split the person's machines and stop all of them self-publishing (`governance._root_refusal`). It costs the new
    machine nothing: an address a seat bound is judged by its own row (`seat_keys.identity_refusal`).
    A machine already listing `joiner` is left as it is (a re-run). Returns what happened, for the audit."""
    import re  # noqa: PLC0415

    from content import directory_machine as dmach  # noqa: PLC0415
    if any(r.get("ytype") == dmach.MACHINE_YTYPE and any(dmach.same_address(a, joiner)
                                                         for a in dmach.machine_addresses_of(r))
           for r in dmach.directory_records(db, addresses=[joiner])):
        return "already filed"
    rows = (people.identity(handle) or {}).get("addresses") or []
    key = rows[0]["address"] if rows else joiner
    fp = fingerprint if isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint) else None
    record = dmach.build_machine(key, sr.seat_machine_name(joiner), addresses=[joiner], spec={}, fingerprint=fp,
                                 joined_at=now, owner={"handle": handle}, kind=kind)
    dmach.file_machine(db, record, signer=signer, committed_at=now, anchor=False)
    return f"filed ({kind})"


def file_actant_copy(stack: Any, *, record: dict, joiner: str, principal_book: str, principal_channel: int,
                     key: Any, signer: Any, now: str) -> dict:
    """Step 6d of the seat: file the joiner's `actant` record, as the directory now holds it, SEALED at
    `/actant.yobj` in the joiner's OWN principal book (beside `/whoami.yobj`), with the 1.x actant type it
    validates against at `/.ytypes/actant.ytype`, then anchor. The seat reads
    it with the principal-book key it already holds; it has no key to the directory.

    The directory is the source of truth and this is a projection of it, so the copy is filed only from a
    record 6c actually landed, and only into the book that record names, which must be the book this seat
    just provisioned. Returns the audit entry; NEVER raises (best-effort like 6b/6c: a failed copy never
    costs the seat, and `ops/refile-actant.py` files it later)."""
    try:
        from content import directory_actant as da  # noqa: PLC0415

        rec, pb_uuid, pb_ch = da.principal_copy(record, expect_address=joiner)
        if (pb_uuid, pb_ch) != (str(principal_book), int(principal_channel)):
            raise ValueError(f"the directory's record names principal book {pb_uuid} (channel {pb_ch}), not the "
                             f"one just seated ({principal_book}, channel {principal_channel})")
        # The copy is the directory's actant 1.x record, and the global `/ytypes/actant/` is 2.0.0 since YIP-0034
        # (a pointer, a different shape). So the principal book carries the same book-local type the directory
        # book does (`/.ytypes/actant.ytype`), filed with the copy, and the copy validates against it.
        stack.define_type(pb_uuid, pb_ch, key, da.ACTANT_LOCAL_TYPE, signer=signer)
        kuri = stack.file_yobj(pb_uuid, pb_ch, key, rec, da.PRINCIPAL_COPY_PATH, signer=signer,
                               ytype=da.ACTANT_YTYPE, public=False)
        tx = stack.anchor(pb_uuid, pb_ch, key, signer=signer, committed_at=now)
        return {"step": "file_actant_copy", "skipped": False, "landed": True, "path": da.PRINCIPAL_COPY_PATH,
                "kuri": kuri, "tx_hash": (tx or {}).get("tx_hash", "")}
    except Exception as exc:  # noqa: BLE001 — best-effort: the seat + Packet 2 must complete regardless
        print(f"[join_accept] file_actant_copy deferred: {exc!r}", file=sys.stderr, flush=True)
        return {"step": "file_actant_copy", "skipped": True, "deferred": True, "detail": str(exc)[:200]}


def escrow_homes(stack: Any) -> tuple:
    """`(principal home, successor)`: the book the keyring is escrowed in, and the one the escrow moved to (PQ4). Each
    is a uuid or None. The successor is read from the keyring's own pin, so it is known with escrow off too. `stack`
    may be the `LiveStack` adapter the tools are handed in production (it has no `escrow_home_book`), so this reaches
    the raw Stack via `.raw` first. RAISES when either cannot be told."""
    raw = getattr(stack, "raw", stack)
    pinned = getattr(raw, "pinned_escrow_home", None)
    successor = pinned() if callable(pinned) else None
    return (raw.escrow_home_book() if getattr(raw, "escrow", None) else None), successor


def refuse_escrow_home(stack: Any, book_uuid: str, *, where: str) -> None:
    """K2 D5 — never hand out the keyring ESCROW HOME (the custodian's own principal book): its key opens every
    escrowed book key on chain. Nor the successor the escrow moved to (PQ4): a second writer there stops all escrow.
    FAILS CLOSED: a home that cannot be resolved (`escrow_homes`) refuses."""
    try:
        home, successor = escrow_homes(stack)
    except Exception as exc:  # noqa: BLE001 — cannot tell → refuse rather than risk handing out the home key
        raise ValueError(f"{where}: cannot resolve the keyring escrow home, so {book_uuid}'s key is not "
                         f"handed out") from exc
    if home and book_uuid == home:
        raise ValueError(f"{where}: {book_uuid} is the custodian's own principal book (the keyring escrow "
                         f"home); its key is never handed to another principal")
    if successor and book_uuid == successor:
        raise ValueError(f"{where}: {book_uuid} is the book the keyring escrow moved to; only the custodian may write "
                         f"it, so nobody else is ever seated there")


class SudoRefused(PermissionError):
    """A sudo act was asked of a hand that never signs one (`NoSudoHand`). Nothing was signed."""


class NoSudoHand:
    """The sudo hand of a seat no human makes (`params.listener_only`, `params.auto_seat`): it holds no key and signs
    nothing. Any use of it (an attribute, a call) raises `SudoRefused`, so a sudo step that is not already done on the
    chain (the joiner a scribe, funded) stops there, before it signs, and the custodian seats the joiner by hand."""

    def __getattr__(self, name: str) -> Any:
        raise SudoRefused("an automatic seat never signs a sudo act (scribe_add, fund): the joiner is not yet "
                          "a funded scribe, so the custodian seats it by hand; nothing was signed")

    def __call__(self, *a: Any, **k: Any) -> Any:
        return self.__getattr__("__call__")

    def __repr__(self) -> str:
        return "NoSudoHand()"


NO_SUDO = NoSudoHand()


def _join_accept(*, _trace: Any, chain: Any, signer: Any, stack: Any, params: dict,
                sudo_signer: Any = None,
                verify: Optional[Callable[[str, bytes, str], bool]] = None,
                push_projection: Optional[Callable[[str, int, bytes], None]] = None,
                verify_projection: Optional[Callable[[str, int, str], bool]] = None,
                sleep: Optional[Callable[[float], None]] = None,
                auto_gate: Optional[Callable[[str], Optional[str]]] = None, on_begin: Optional[Callable[[], None]] = None,
                on_provisioned: Optional[Callable[[dict], None]] = None,
                apply_invite: Optional[Callable[..., dict]] = None,
                principal_namespace: Optional[str] = "/directory") -> dict:
    """Execute the approved seat flow for one joiner. `chain` drives the sudo prereqs (scribe/fund) via the
    slice-1a chain tools; `stack` drives the custodian's book ops (provision, file, anchor, index push,
    ch1 operator registry); `verify` is the sr25519 verifier for Packet-1 signatures (defaults to the live
    one). Returns `{audit, join_response, book, keyring}` — the audit trail, the Packet-2 payload the caller
    posts to the intake, the principal-book coords, and the sealed keyring. NEVER posts to the intake itself
    (respond_intake stays outside the tool, so the tool is pure + testable).

    PROJECTION (making the joiner's book READABLE) — see the module-level note. `push_projection(book_uuid,
    channel_id, key)` is a BEST-EFFORT immediacy push (raises on the expected ACL-race 403; not chased).
    `verify_projection(book_uuid, channel_id) -> bool` is the real signal: it checks (keyless, un-gated) that
    the master index now holds the book's path→kuri at the anchored root — True once the projection landed by
    EITHER the push or the keyless projection-event cascade. The seat fires the push briefly, then polls the
    verify: landed → `projection: landed`; not within the window → `projection: pending_cascade` (INFO, not a
    failure — the cascade reconciles keylessly; a persistent miss means the watcher/cascade is broken).
    Either seam None (single-node / no master index) records the projection step skipped. `sleep` is the
    injected backoff (defaults to `time.sleep`; tests pass a no-op).

    `params.listener_only` (true; absent = false) is the seat of the narrow listener rule (§10 row G,
    `machine_listeners.seat_machine_listener`): a self-invited unclassified machine, every namespace at LISTENER
    (`seat_records.listener_only_refusal`, in the digest), and NO SUDO ACT: steps 1-2 sign with `NO_SUDO`.
    `params.auto_seat` (likewise) is the seat of the automatic lane for an address the custodian already approved
    (`address_lane.seat_invited_address`, `seat_records.auto_seat_refusal`): the invite's own seats, and NO SUDO ACT either.

    `params` (the operator-approved onboarding inputs):
      - `packet`      : the joiner's Packet-1 `join_request` yObj (address, enc_key, uuid, signatures, …)  [required]
      - `custodian`   : the custodian ss58 address (book configurator + whoami custodian)                 [required]
      - `deployment`  : `{rpc, genesis, media, index_url, deployment_name, custodian_principal_book,
                          custodian_principal_channel, custodian_request_book, custodian_request_channel}` [required]
      - `tier`        : "reader" (default) | "writer" — Packet-2 wording + the ch1 operator_seat tier
      - `plancks`     : funding amount (default `DEFAULT_FUND_PLANCKS`)
      - `existing`    : `{channel_id, book_uuid}` to ADOPT (idempotent re-run) instead of re-provisioning
      - `stop_after_book` : true = end right after step 3 and answer `{status: "book_made", book, audit, …}` with NO
                        `join_response`: the joiner is not seated yet. The caller records `book` and calls again
                        with it as `existing`, which does the rest in a call (and a time limit) of its own.

    `apply_invite(**kw) -> {applied, keyring}` (optional) applies a PRE-APPROVED invite's grants at step 6e
    (docs/preapproved-invites-plan.md); the tool adapter wires `invites.apply_invite_grants`. Without it a
    join through an open invite is seated and the grants are a follow-up.

    `auto_gate(step)` (optional; the automatic lane's) is asked right before a book is made (`"book"`) and right before the
    grants (`"grants"`): a reason stops the seat there.

    `on_begin()` (optional) is called right before step 3 makes a NEW principal book; when it raises, none is made.

    `on_provisioned({channel_id, book_uuid})` (optional) is called the moment step 3 provisions a NEW principal
    book — before anything later can fail — so a caller can record it and pass it back as `existing` on a re-run
    (provision is not idempotent; without this a failure after it means a second book on every retry).
    """
    from content.joinpackets import (  # noqa: PLC0415 — pure-Python but keeps the module import-light
        build_join_response, build_whoami, principal_from_join_request)

    verify = verify or _live_sr25519_verify
    sleep = sleep or time.sleep
    from .seat_records import seat_tier  # noqa: PLC0415
    tier = seat_tier(params)
    packet = params["packet"]
    joiner = packet["address"]
    enc_key = packet["enc_key"]
    custodian = params["custodian"]
    dep = params["deployment"]
    now = _now_iso()
    # SR6a: where the seconds go. The audit marks the trace on every step; `seat_trace` rides the result.
    from ..seat_trace import TracedAudit  # noqa: PLC0415 — pure, kept lazy
    trace = _trace
    audit: list[dict] = TracedAudit(trace)

    def _record(step: str, tx: Optional[dict] = None, *, kuri: Optional[str] = None,
                skipped: bool = False) -> None:
        entry: dict = {"step": step, "skipped": skipped}
        if kuri is not None:
            entry["kuri"] = kuri
        else:
            entry["tx_hash"] = (tx or {}).get("tx_hash", "") if tx else ""
        audit.append(entry)

    # 0 · VERIFY FIRST (security gate) — build the joiner's principal from Packet 1, verifying BOTH the
    #     self_signature AND the principal_signature. A packet that does not verify is REFUSED here, before
    #     ANY chain write, key seal, or PUBLIC enc_key publish — this closes the enc_key-substitution hole
    #     (an attacker-swapped enc_key must never get a book key sealed to it, nor be advertised as the
    #     operator's key-of-record in a public whoami; the underlying content layer is explicitly designed
    #     against exactly this). The intake door verifies too, but the tool is self-defending. The verified
    #     principal is reused at step 5 — never re-derived, never seated unverified.
    principal = principal_from_join_request(packet, verify=verify)
    if principal is None:
        raise ValueError(
            f"join_accept refuses to seat {joiner}: Packet 1 failed signature verification "
            "(self/principal signature invalid, or enc_key does not match the signed principal)")

    # ── THE REQUEST-BOOK SEAM ────────────────────────────────────────────────────────────────────────────
    # `(rb_book, rb_channel)` is the joiner's mailbox up. The seat (2a), the sealed key (4a) and the advertised whoami (6) all
    # read it, so they can never name two books. It is the custodian's ONE shared request book, or the joiner's OWN
    # (`own_request_book.due`), which is made right after the principal book (3a) and takes the pair's place there.
    # The book is the joiner's mailbox up and is REQUIRED: build_whoami reads these as required keys, and a
    # seated member with no request seat is a tier-0 stranger. Resolve + validate HERE — before any chain
    # write — so a misconfigured deployment is refused cleanly, not with a mid-flow KeyError. A falsy /
    # channel-0 coord is rejected (never seat against channel 0).
    rb_book = dep.get("custodian_request_book")
    rb_channel = dep.get("custodian_request_channel")
    if not (rb_book and rb_channel):
        raise ValueError(
            "join_accept refuses to seat: the deployment is missing custodian_request_book / "
            "custodian_request_channel (a falsy/0 channel is rejected) — the joiner's mailbox up. "
            "A custodian always has a request book; wire these coords before seating.")

    # THE REQUEST BOOK'S KEY, resolved HERE — before any chain write. Step 4a seals it to the joiner, and it is
    # read after step 3's NON-idempotent provision: a missing or malformed key found there would leave a
    # freshly provisioned principal book behind on every retry. A key that is absent or not 32 bytes refuses now.
    try:
        rb_key = stack.key_for(rb_book)
    except Exception as exc:  # noqa: BLE001 — absent from the custodian's keyring
        raise ValueError(f"join_accept refuses to seat: the custodian holds no key for its request book "
                         f"{rb_book} ({type(exc).__name__}); nothing was written") from None
    if not isinstance(rb_key, (bytes, bytearray)) or len(rb_key) != 32:
        raise ValueError(f"join_accept refuses to seat: the custodian's key for its request book {rb_book} is "
                         "not a 32-byte content key; nothing was written")
    # THE SCHEME PREFLIGHT (build plan N3b): the request book's key is sealed to the joiner's verified record HERE,
    # before any chain write (step 1's scribe_add, step 3's non-idempotent provision). A joiner the custodian cannot
    # seal for (a PQ-native record when this build cannot seal v2: `KeyDeliveryError`, never v1) is refused with
    # nothing written. The entry is the one step 4a delivers (pure crypto; nothing in between changes it).
    from .. import own_request_book as orb  # noqa: PLC0415 — it imports this package's chain tools
    octx = ToolContext(chain=chain, signer=signer, stack=stack)
    params, said = orb.heard(octx, dep, joiner, params)
    if said and not params.get("preview_digest"):
        raise sr.SeatRefused("what a person says of these channels counts only in a preview they approved "
                             "(preview_digest); nothing was written")
    own = orb.due(octx, dep, principal, joiner=joiner, custodian=custodian,
                  shared_only=params.get("listener_only") is True or principal_namespace == "unnamed",
                  params=params)
    # (an own book has no key yet: the same seal is tried on throwaway bytes, and 3a makes the real entry)
    try:
        rb_entry = seal_book_key_entry(rb_book, int(rb_channel), enc_key, os.urandom(32) if own else rb_key,
                                       recipient=principal,
                                       book_label="request book (mailbox up)")
    except Exception as exc:  # noqa: BLE001 — KeyDeliveryError / a record that does not match its packet
        raise ValueError(f"join_accept refuses to seat {joiner}: its book keys cannot be sealed to its verified "
                         f"record ({type(exc).__name__}: {exc}); nothing was written") from None

    # MINT the joiner's OWN per-operator relay capability token — HERE, in the up-front validation block,
    # BEFORE any chain write. The relay is bearer-gated ("keyless" = it holds no CHAIN key, not that it is
    # unauthenticated); this token is how the operator authenticates to relay_url. Keyed by the relay MASTER
    # secret read from the TOOLBOX's OWN env (MNEM_RELAY_TOKEN) — never from `params`/`dep`, so the secret
    # never transits the session→toolbox call. TTL 0 (default) ⇒ non-expiring + DETERMINISTIC in
    # (secret, operator): the sealed whoami leaf and Packet 2 carry the SAME token, and an idempotent re-seat
    # never churns it (revocation = relay MNEM_RELAY_DENY + rotation). Empty secret or relay_url ⇒ no token
    # (backward-compat). Computed up here (not at the whoami build) so a MISCONFIGURED TTL raises before the
    # non-idempotent provision (step 3) — a mid-flow raise there would orphan the freshly-minted principal.
    relay_token = ""
    _relay_secret = os.environ.get("MNEM_RELAY_TOKEN", "").strip()
    if _relay_secret and dep.get("relay_url"):
        from content.relay_tokens import mint_operator_relay_token  # noqa: PLC0415 — pure, kept lazy
        _ttl_days = int(os.environ.get("MNEM_RELAY_TOKEN_TTL_DAYS") or 0)   # raises fast on a bad value, pre-write
        relay_token = mint_operator_relay_token(_relay_secret, joiner,
                                                ttl_seconds=(_ttl_days * 86400) or None)

    # WHAT THIS SEAT WILL WRITE — worked out HERE, before any chain write, by the SAME function the console's
    # `seat_preview` calls to show the custodian the whoami and the identity record on the approval card. A
    # deployment with no directory is refused here (unless it says `directory_model: "none"`), and when the
    # custodian approved a preview (`preview_digest`) that no longer matches, nothing is written: they approve
    # again on what is true now. The invite prefill (A3) is READ here too, so the preview and the seat agree.
    ch1_book = dep.get("custodian_principal_book")
    ch1_channel = dep.get("custodian_principal_channel")
    # A PRE-APPROVED INVITE (docs/preapproved-invites-plan.md) is read here too: its names are the prefill, its
    # grants are applied at 6e, and both are in the digest the custodian approved.
    seat_inputs = read_seat_inputs(stack, params, ch1_book=ch1_book, ch1_channel=ch1_channel, now=now,
                                   joiner=joiner)
    prefill, prefill_note, invite = seat_inputs["prefill"], seat_inputs["prefill_note"], seat_inputs["invite"]
    plan = sr.plan_seat(params=params, principal=principal, stack=stack, rb_book=rb_book,
                        rb_channel=int(rb_channel), relay_token_issued=bool(relay_token), now=now,
                        prefill=prefill, prefill_note=prefill_note, invite=invite,
                        invite_note=seat_inputs["invite_note"], verify=verify, own_request_book=own,
                        channel_answers=said)
    approved = params.get("preview_digest")
    if approved and approved != plan["digest"]:
        raise sr.SeatRefused(
            f"join_accept refuses to seat {joiner}: what it would write no longer matches the preview the "
            f"custodian approved ({approved} ≠ {plan['digest']}); preview it again and approve what is true now; "
            "nothing was written")
    directory, model = sr.directory_model(dep)

    # The chain tools now take an injected ToolContext (ctx.chain + ctx.signer); build a lightweight
    # one from this seat's parts. `grant` reads the operators' own request books through the stack.
    # TWO-KEY SPLIT (sudo ≠ custodian, e.g. an imported/BYO tenant): the PARTICIPATION-GATE prereqs are
    # SUDO acts — `scribe_add` is a Root call (no ScribeAdmin) and `fund` issues balance from the sudo
    # account — so they sign with `sudo_signer`. Everything downstream (the channel/book ops: `grant`,
    # `provision`, and the stack's file/anchor/inventory writes) is the CUSTODIAN's act and signs with
    # `signer`. When a deployment collapses the two (the founded default), `sudo_signer` is None and
    # both cctx's are the one key — identical to the previous behaviour.
    # THE NARROW LISTENER RULE (`params.listener_only`, §10 row G) NEVER SIGNS A SUDO ACT (AGENTS.md: sudo is the
    # person's, never a service's): its sudo hand is `NoSudoHand`, which refuses to sign. A joiner who is already a
    # funded scribe passes steps 1-2 as skips (the chain is READ first); anyone else stops at step 1, before any
    # write, and the custodian seats it by hand.
    listener_only = params.get("listener_only") is True
    no_sudo = listener_only or bool(params.get("auto_seat"))
    _sudo_cctx = ToolContext(chain=chain, signer=NO_SUDO if no_sudo else (sudo_signer or signer))
    _cctx = ToolContext(chain=chain, signer=signer, stack=stack)

    # 0a · ASK THE REQUEST-BOOK QUESTION FIRST: a seat that `grant` would refuse at 2a stops here, before anyone is
    #      whitelisted or paid. 2a asks again, since the answer may change in between.
    refusal = None if own else chain_tools._own_request_book_refusal(_cctx, int(rb_channel), joiner, ch1_channel)
    if refusal:
        raise sr.SeatRefused(f"join_accept cannot seat {joiner} on the request book: {refusal}. Nothing was written")

    # 1 · scribe_add — whitelist the joiner (idempotent: already-a-scribe → skipped no-op) [SUDO]
    a = chain_tools.scribe_add(_sudo_cctx, address=joiner)
    _record("scribe_add", a, skipped=a.get("skipped", False))

    # 2 · fund — pre-fund the fresh address from the sudo account (idempotent: already-funded → skipped) [SUDO]
    plancks = int(params.get("plancks", DEFAULT_FUND_PLANCKS))
    a = chain_tools.fund(_sudo_cctx, address=joiner, plancks=plancks)
    _record("fund", a, skipped=a.get("skipped", False))

    # 2a · SEAT THE JOINER IN THE CUSTODIAN'S REQUEST BOOK — the mailbox UP. This is the step this flow was
    #      missing, and every skill is emphatic it is REQUIRED: the request book is "the joiner's ONLY mailbox
    #      up" (operator SKILL) — actant = file requests (grant_balance / create_book / message, R3-signed),
    #      listener = read their status; "without it the operator is a TIER-0 stranger, not a seated member"
    #      (join-accept.py). Idempotent (ensure_* skip an existing seat). The custodian is the request book's
    #      configurator, so it signs the ACL adds, and the joiner was scribe-added at step 1 so the actant
    #      (write) seat is admissible. Deliberately runs BEFORE provision (step 3): it seats on the custodian's
    #      PRE-EXISTING request book and depends only on scribe+fund (steps 1-2), so a transient failure here
    #      leaves only those idempotent prereqs above — it can NEVER orphan the joiner's freshly provisioned
    #      principal channel (provision is NOT idempotent; a re-run would mint a second book). Fail-fast is
    #      therefore clean + resumable here, unlike a failure after provision.
    #      A seat `grant` REFUSES stops the join here too: carrying on would report a member who cannot file.
    #      A joiner with their own request book is seated on that one alone, at 3a.
    for seat_as in () if own else ("actant", "listener"):
        a = chain_tools.grant(_cctx, channel_id=int(rb_channel), address=joiner, tier=seat_as,
                              ch1_channel=ch1_channel)
        if a.get("status") in ("routed", "failed", "refused"):
            raise sr.SeatRefused(
                f"join_accept could not seat {joiner} on the request book (channel {rb_channel}): {a.get('reason')}. "
                + ("They can already write to it, though not read it. " if seat_as == "listener" else "")
                + ("" if params.get("existing") else "No book was made for them. ")
                + "Run it again once that is fixed")
        _record(f"request_seat_{seat_as}", a, skipped=a.get("skipped", False))

    # 3 · provision — the CUSTODIAN creates the joiner's principal book (joiner actant+listener). NOT
    #     idempotent (a re-run makes a SECOND channel), so a resumed seat ADOPTS the recorded book coords
    #     and re-provisions NOTHING; the minted key is recovered from the keyring via `stack.key_for`.
    #     NS6 (Q-A1): a PERSON's principal book goes under `/directory`, beside the people directory book —
    #     resolved through the custodian's ledger (ch1). `principal_namespace` says so; a service seat (a machine,
    #     not a person) passes `unnamed`, so its book is pending with no namespace named. A chain without `/directory` yet (every chain before
    #     NS5) gets the book unparented, exactly as before, recorded PENDING in the result for NS5's sweep: a
    #     join is never failed for a namespace that does not exist.
    existing = params.get("existing")

    def _invite_now(binds_to: Any = None, *, step: str = "grants", heard: Optional[list] = None) -> tuple:
        """The invite as it stands NOW, by the clock now, held to what the custodian approved: `(invite, None)` or
        `(None, why)`. For the automatic lane its own gate is asked too (`step`), last."""
        from . import invites as inv_tools  # noqa: PLC0415 — invites imports this module
        shown = plan.get("invite") or {}
        fresh, why = inv_tools.confirm_invite_at_seat(
            stack, deployment=dep, invite_id=invite["invite_id"], joiner=joiner, approved=shown.get("grants"), now=_now_iso(),
            approved_attach=shown.get("attach_handle"), approved_machine_of=shown.get("machine_of"),
            approved_for_address=shown.get("for_address"), binds_to=binds_to)
        if fresh is not None and params.get("auto_seat"):
            if step == "book" and not existing and fresh.get("state") != "open":    # somebody seated them meanwhile
                return None, "the invite was used while this ran: the custodian admitted them by hand"
            why = auto_gate(step) if auto_gate is not None else "nothing says whether the custodian still wants this"
            if why and heard is not None:
                heard.append(why)
            fresh = None if why else fresh
        return fresh, why

    not_given: list = []                    # why a seat was not given by an invite for one address, when it was asked just before

    def _still_given(binds_to: Any) -> None:
        """Asked before each seat an invite for one address gives. Raises when it may not be given any more."""
        why = _invite_now(binds_to)[1]
        if why:
            not_given.append(why)
            raise PermissionError(why)

    def _take_back(binds_to: Any, given: dict) -> None:
        """After an invite for one address gave its seats: read it all ONCE MORE. A revoke closes the invite before it sweeps
        the channels, so either we see that here, or the sweep sees our seats. Called back → they are taken off again and the
        seat stops with no answer sent; not readable → it stops, and nothing is taken off on a doubt."""
        from . import invites as inv_tools  # noqa: PLC0415
        from .address_lane import DECLINED  # noqa: PLC0415
        from .machine_invites import CANCEL_UNREAD  # noqa: PLC0415
        said: list = []                     # what the lane's own gate answered, when that is what stopped it
        why = _invite_now(binds_to, step="after", heard=said)[1]
        if not why:
            if not_given:                   # one read failed as it was being given: never an "accepted" without the access
                raise RuntimeError(f"the seat of {joiner} stopped: not all of its access was given ({not_given[0]}). No answer was "
                                   "sent; run it again")
            return
        if why.startswith((inv_tools.UNREADABLE, inv_tools.DIRECTORY_UNREAD, CANCEL_UNREAD)) or (said and not why.startswith(DECLINED)):
            raise RuntimeError(f"the seat of {joiner} stopped after its access was given: {why}. No answer was sent")
        left = apply_invite.take_off(joiner, given["grants"].get("namespaces") or [])       # the hand that gave them
        raise RuntimeError(f"the seat of {joiner} stopped: {why}. " + (
            f"IT STILL HAS ACCESS to {', '.join(left)}: run revoke_access for it" if left else
            "The namespaces it had been given were taken off it again") + ". No answer was sent")

    def _stop_address_seat(why: Any, holds: str, book: Any = None) -> None:
        """An invite for one address never leaves an ordinary member behind quietly: its seat stops with no answer sent."""
        raise RuntimeError(f"the seat of {joiner} stopped: {why}. Nothing the invite names was given and no answer was sent. "
                           f"They already hold {holds}. If the cause can be fixed, run this again. If the invite has "
                           "ended, send them an ordinary join link and admit that join" + (
                               f", saying channel {book} is their principal book" if book else "") +
                           ". To end their access for good: `revoke_access`. That address can never join again")

    # AGAIN, before a book is made for them: whitelisting and paying them waited on the chain, and an invite for one address
    # may have been revoked, or its asker gone, meanwhile.
    if (invite or {}).get("for_address"):
        fresh, why = _invite_now(step="book")
        if fresh is None:
            _stop_address_seat(why, "a place on the scribe list, funds" + ("" if own else " and a seat on the request book") + (
                f" and a book of their own (channel {existing['channel_id']})" if existing else ""),
                (existing or {}).get("channel_id"))
    placement = None
    if existing:
        channel_id, book_uuid = existing["channel_id"], existing["book_uuid"]
        refuse_escrow_home(stack, book_uuid, where="join_accept")
        if params.get(orb.PRINCIPAL) is None:
            finish = getattr(stack, "finish_book_key", None)   # the join that made it may have stopped before its key,
            key = finish(book_uuid, int(channel_id)) if finish is not None else stack.key_for(book_uuid)   # or run elsewhere
        else:                                   # named by a person: the join that made it may have stopped anywhere
            if on_provisioned is not None:
                on_provisioned({"channel_id": int(channel_id), "book_uuid": str(book_uuid)})
            key = orb.adopt_principal(_cctx, dep, joiner, book_uuid, int(channel_id), custodian=custodian)
        _record("provision", skipped=True, kuri=book_uuid)
    else:
        from physical.system_namespaces import UNNAMED  # noqa: PLC0415 — pure, lazy
        ledger = system_ledger(stack, ch1_book, ch1_channel)        # before `on_begin`: it may fail, and no book was asked for
        if on_begin is not None:
            on_begin()
        try:
            channel_id, book_uuid, key = stack.provision_book(
                custodian, signer=signer, committed_at=now,
                writers=(joiner,), readers=(joiner,), purpose=f"principal book for {joiner}",
                namespace=principal_namespace or UNNAMED, ledger=ledger)
        except Exception as exc:                # the book is there and its key is not: recorded, so a re-run resumes on it
            known = getattr(exc, "provisioned", None)
            if on_provisioned is not None and known:
                on_provisioned(dict(known))
            if known and params.get("stop_after_book") is True:       # the next call makes its key (`finish_book_key`)
                return {"audit": audit, "status": "book_made", "preview_digest": plan["digest"],
                        "book": {"channel_id": int(known["channel_id"]), "book_uuid": str(known["book_uuid"])},
                        "seat_trace": trace.summary()}
            if isinstance(exc, (ValueError, TypeError)):
                # over HTTP these two mean "refused, nothing was written", and here a channel may exist
                raise RuntimeError(f"making the principal book stopped part way ({type(exc).__name__}: {exc})") from exc
            raise
        placement = _placement_of(stack, book_uuid)
        _record("provision", skipped=False, kuri=book_uuid)
        if on_provisioned is not None:
            on_provisioned({"channel_id": int(channel_id), "book_uuid": str(book_uuid)})

    # A caller over HTTP learns the coordinates only from an answer, and a whole seat can outlast its wait: the book
    # was then made and its number lost, so the next try made a second one. Nothing after this line has run.
    if params.get("stop_after_book") is True:
        made = {"audit": audit, "status": "book_made", "preview_digest": plan["digest"],
                "book": {"channel_id": int(channel_id), "book_uuid": str(book_uuid)}, "seat_trace": trace.summary()}
        return {**made, "namespace": placement} if placement is not None else made

    def _seat() -> dict:
        """The joiner's `operator_seat`, filed at 6b (at 3a for a joiner with their own request book)."""
        from physical.app_role import build_operator_seat  # noqa: PLC0415 — pure, kept lazy (import-light module)
        # `enc_key` is the VERIFIED Packet-1 key (step 0): the custodian's own record of where this
        # operator's book keys may be sealed later (a restore seals only to it).
        # `binds_to` (operator_seat 1.3.0): the existing person this seat binds the address to, written HERE,
        # in ch1, before the directory step, so a deferred directory step leaves it standing and
        # `refile_identity` refuses to create a second person for the address.
        bound = plan["directory"].get("attach")
        bound = bound if isinstance(bound, str) and bound not in ("new", "existing") else None
        return build_operator_seat(joiner, tier, channel_id, seated_at=now, enc_key=enc_key, binds_to=bound,
                                   machine_of=plan["directory"].get("machine_of") if bound else None)

    # 3a · THE JOINER'S OWN REQUEST BOOK (`own_request_book`). Their seat is recorded first and is NOT best effort: a book
    #      that is off the list is neither read nor protected, and the record is how a stopped join is found again.
    if own:
        kuri = orb.file_seat(stack, dep, _seat(), signer=signer, now=now)
        audit.append({"step": "register_operator", "skipped": False, "landed": True, "kuri": kuri})
        rb_book, rb_channel, rb_key, made = orb.make(_cctx, dep, _seat(), custodian=custodian, now=now,
                                                     claim=params.get(orb.CLAIM))
        for step in made:
            audit.append(step)
        rb_entry = seal_book_key_entry(rb_book, int(rb_channel), enc_key, rb_key, recipient=principal,
                                       book_label="request book (mailbox up)")

    # 4 · SECRET EXCHANGE (mandatory — the piece the old detour skipped): seal the book's OWN content key
    #     to the joiner's Packet-1 enc_key, producing the Packet-2 keyring entry. Without this the joiner
    #     gets `keyring:[]` and can NEVER read the book they were just granted.
    #     Sealed BY THE JOINER'S VERIFIED RECORD (build plan N3b): v2 to a PQ-native joiner, never v1 (a refusal
    #     raises here, before the principal is filed; the seat is resumable with `existing`).
    entry = seal_book_key_entry(book_uuid, channel_id, enc_key, key, recipient=principal,
                                book_label=f"principal book for {joiner[:8]}")
    keyring = [entry]
    _record("seal_content_key", kuri=entry["sha256"], skipped=False)

    # 4a · SEAL THE REQUEST BOOK'S KEY TOO. The seat at 3a is write-ACL only; a request is SEALED content,
    #      so the joiner needs the request book's per-book key to file one ("the joiner ALSO needs your
    #      request book's per-book key" — operator SKILL). The custodian holds it in its keyring. Delivered
    #      inline in Packet 2 alongside the principal-book key, sealed to the SAME enc_key with the request
    #      book's own content-key context (so it unwraps through the canonical read path). Pure crypto — the
    #      request-book coords were validated up front, so no guard is needed here.
    #      (sealed at the scheme preflight, before any chain write)
    keyring.append(rb_entry)
    _record("seal_request_key", kuri=rb_entry["sha256"], skipped=False)

    # 5 · file_principal — file the principal VERIFIED at step 0 into the principal book (guaranteed
    #     non-None here; an unverified packet was already refused before any chain write).
    k = stack.file_yobj(book_uuid, channel_id, key, principal,
                        f"/principals/{principal['uuid']}.yobj",
                        signer=signer, ytype="/ytypes/principal/", public=False)
    _record("file_principal", kuri=k, skipped=False)

    # 6 · file_whoami — build + file the SEALED whoami (self-serve identity + custodian correspondence;
    #     read with the operator's own book key, never public — see the public=False filing below),
    #     then anchor. The index projection is tee'd automatically on file_record/anchor (the Stack's
    #     TeeRepository wiring) — no separate push step.
    # The whoami's correspondence pair (`custodian.request_book` / `request_channel`) advertises the SAME
    # request book the joiner was just seated on (2a) + given the key for (4a) — it reads the `rb_book` /
    # `rb_channel` SEAM, never `dep[...]` directly. That single-source rule is what makes per-operator request
    # books a simple switch: change the seam once (below) and the seat, the sealed key, AND the advertised
    # mailbox all move together — an operator's whoami can never point at a book they weren't seated on.
    # `relay_token` was minted up-front (in the validation block, before any chain write).
    whoami = build_whoami(
        joiner, principal_book_uuid=book_uuid, principal_channel=channel_id,
        enc_public_hex=enc_key, custodian_address=custodian,
        custodian_index_url=dep["index_url"], custodian_principal_book=dep["custodian_principal_book"],
        custodian_request_book=rb_book, custodian_request_channel=int(rb_channel),
        deployment_name=dep["deployment_name"], genesis=dep["genesis"], rpc=dep["rpc"],
        media=dep["media"], content_index=dep["index_url"], relay_url=dep.get("relay_url", ""),
        relay_token=relay_token, updated_at=now)
    # SEALED (public=False): the operator reads their whoami with their OWN book key (delivered in Packet 2
    # below); the custodian reads it as an actant. A public whoami would let anyone keylessly enumerate the
    # operator's address/enc_key/endpoints/projects. Endpoints the operator needs pre-key ride Packet 2.
    whoami_kuri = stack.file_yobj(book_uuid, channel_id, key, whoami, "/whoami.yobj",
                                  signer=signer, ytype="/ytypes/whoami/", public=False)
    anchor_tx = stack.anchor(book_uuid, channel_id, key, signer=signer, committed_at=now)
    _record("file_whoami", anchor_tx, kuri=None if anchor_tx else whoami_kuri,
            skipped=bool(anchor_tx and anchor_tx.get("skipped")))

    # 6a · PROJECTION — CONFIRM THE JOINER CAN READ. Anchor advanced the chain root; the joiner reads their
    #      book through the MASTER index, which resolves path→kuri from the book's projection. Do NOT chase
    #      the keyed write-through push against the fresh channel's ACL race (see the module note): fire it
    #      briefly best-effort for immediacy, then VERIFY (keyless, un-gated) that the projection actually
    #      landed at the anchored root — the keyless projection-event cascade is the race-free guarantee, and
    #      the verify confirms readability whichever mechanism won. `pending_cascade` (not "deferred") means
    #      the verify window elapsed before it showed up; the cascade still reconciles it keylessly — a
    #      PERSISTENT miss (surfaced by infra monitoring) is the real "the watcher/cascade is broken" alarm.
    if push_projection is not None:
        _push_projection_with_retry(push_projection, book_uuid, channel_id, key, sleep=sleep)  # best-effort
    # verify against the index the JOINER actually reads (whoami/Packet-2 `content_index` == dep["index_url"]),
    # not the toolbox's own push target — so the "can read" check is of the surface they use.
    join_index_url = dep.get("index_url") or ""
    if verify_projection is None or not join_index_url:
        audit.append({"step": "projection", "skipped": True, "landed": False})
    elif _verify_projection_landed(verify_projection, book_uuid, channel_id, join_index_url, sleep=sleep):
        audit.append({"step": "projection", "skipped": False, "landed": True})
    else:
        audit.append({"step": "projection", "skipped": False, "landed": False, "pending_cascade": True,
                      "detail": "path→kuri not on the master index within the verify window; the keyless "
                                "projection-event cascade reconciles it — investigate the chain watcher + "
                                "/projection-event cascade if this persists"})

    # 6b · REGISTER THE OPERATOR IN ch1 (PART 2). The seat above lives in the joiner's OWN book + the chain
    #      ACL; the console lists operators from the CUSTODIAN's ch1 principal book (`BookOperators`). File
    #      the durable `operator_seat` member record (physical.app_role) into ch1 — keyed by the joiner's
    #      ss58 (deterministic `operator_seat_uuid`), so a re-seat SUPERSEDES the same leaf (idempotent).
    #      The toolbox holds the custodian key, so `stack.file_operator_seat` writes ch1 directly.
    #      BEST-EFFORT (never fail the seat): the on-chain anchor + Packet-2 keyring are ALREADY built above,
    #      but the CALLER only posts Packet 2 (the sealed keyring) AFTER this returns. So a raise here — a
    #      rotated address hitting the canonical NEVER-REINSTATE ValueError, a bad tier, or a transient ch1
    #      anchor error — would seat the joiner on-chain yet leave them with `keyring:[]`, the exact bug this
    #      flow exists to prevent. Mirror the projection step: on failure record `deferred` + warn, NEVER raise.
    if own:
        pass                      # on record since 3a
    elif ch1_book and ch1_channel:  # 0/None → no real ch1 channel; skip cleanly (never target channel 0)
        try:
            seat_kuri = stack.file_operator_seat(ch1_book, int(ch1_channel), _seat(),
                                                 signer=signer, committed_at=now)
            audit.append({"step": "register_operator", "skipped": False, "landed": True, "kuri": seat_kuri})
        except Exception as exc:  # noqa: BLE001 — best-effort: the seat + Packet 2 must complete regardless
            print(f"[join_accept] register_operator deferred (ch1 write failed): {exc!r}",
                  file=sys.stderr, flush=True)
            audit.append({"step": "register_operator", "skipped": True, "deferred": True,
                          "detail": str(exc)[:200]})
    else:
        # ch1 coords not wired (an older caller, or a missing/zero channel) — skip cleanly rather than
        # crash; the joiner is still seated, only the console's operator listing lags until the record is filed.
        audit.append({"step": "register_operator", "skipped": True, "detail": "no ch1 channel"})

    # 6c · THE DIRECTORY (OPTIONAL — off unless the deployment names one). When `dep["directory_databook"]`
    #      is `{uuid, channel}`, file the joiner's `actant` (YIP-0031) there — `source: join`, the
    #      verified principal's name + `profile.email`, and NO processing environments (those are the
    #      custodian's later `ops/directory.py register --environment …`, when a project join is approved) —
    #      so the inbox loop can answer "who is this email?" from the day they are seated.
    #      BEST-EFFORT like 6b: a directory failure never costs the seat. The email INDEX is rewritten only
    #      when the stack can READ the current one (a blind overwrite would drop every other actant's row);
    #      a stack without `open_book` leaves it for `ops/directory.py reindex` and says so in the audit.
    #      The joiner's `profile.email` is SELF-DECLARED, so it lands in `emails_pending`, never in `emails`
    #      (the mailbox lookup key): a joiner cannot squat someone else's address by claiming it at the
    #      door; a custodian's `register --email` is what confirms it.
    #      A stack that can OPEN the directory book (`Stack.open_book` — `LiveStack` exposes it as `.raw`)
    #      goes through `DirectoryBook`: the existing record (a resumed or repeated seat) is MERGED, never
    #      overwritten, the email-conflict check runs BEFORE anything is filed, and the index is kept
    #      consistent. A stack that cannot (a bare fake) files the record alone and leaves the index to
    #      `ops/directory.py reindex`, saying so in the audit.
    #      THE MODEL (since 2026-11-29): a directory book with no model named IS the identity model; actant 1.x
    #      runs only when a caller still names it ("actant-1"); "none" seats without a directory and records a
    #      follow-up. A deployment naming neither a directory nor "none" was refused up front (`plan_seat`).
    invite_id = params.get("invite_id")
    if model == "none":
        audit.append({"step": "directory", "model": "none", "skipped": True,
                      "detail": "this archive has no directory"})
    elif model == "identity":
        # 6c under the IDENTITY model (YIP-0034): one sealed identity per person + the person's own copy.
        # A join that came through a PREFILLED invite (A3: `invite_id`, which the intake records per deposit)
        # takes the custodian's name + email from ch1 instead of the joiner's declared ones (read up front).
        entry = directory_identity_register(
            stack, directory=directory, dep=dep, principal=principal, joiner=joiner, custodian=custodian,
            principal_book=book_uuid, principal_channel=channel_id, principal_key=key, signer=signer, now=now,
            prefill=prefill, attach=plan["directory"].get("attach"), label=plan["directory"].get("label"),
            via=plan["directory"].get("attach_via") or "join", machine=plan["directory"].get("machine"),
            machine_of=plan["directory"].get("machine_of"), confirmation=params.get("machine_confirmation") or (invite or {}).get("confirmation"),
            invite=invite, verify=verify, fingerprint=params.get("machine_fingerprint"))
        if prefill and entry.get("names") and seat_inputs["source"] == "ch1":
            # applied: CONSUME it, so a forwarded link cannot seat a second person under this name (an invite's
            # names are consumed at 6e instead, when the invite is marked used)
            try:
                consume_invite_prefill(stack, ch1_book=ch1_book, ch1_channel=int(ch1_channel),
                                       invite_id=str(invite_id), signer=signer, now=now)
                entry["prefill"] = "applied and consumed"
            except Exception as exc:  # noqa: BLE001
                entry["prefill"] = ("applied and consumed (" + str(exc) + ")" if isinstance(exc, AnchorRaised)
                                    and exc.landed else
                                    f"applied; not consumed ({type(exc).__name__}) — unfile it by hand")
        elif prefill_note:
            entry["prefill"] = prefill_note
        audit.append(entry)
    else:   # "actant-1" — the legacy path, kept only for callers that name it
        entry = directory_register(stack, directory=directory, dep=dep, principal=principal, joiner=joiner,
                                   custodian=custodian, principal_book=book_uuid,
                                   principal_channel=channel_id, signer=signer, now=now)
        filed = entry.pop("_record", None)              # the record never rides the audit, only its path
        audit.append(entry)

        # 6d · THE ACTANT'S OWN COPY. The record 6c just landed is filed SEALED at `/actant.yobj` in the
        #      joiner's principal book, so their seat (the Reading Room's identity switcher) can read who the
        #      directory says they are with the key it already holds. Skipped when 6c did not land: the copy
        #      is a projection of the directory and never runs ahead of it. BEST-EFFORT like 6b/6c.
        if entry.get("landed") and filed:
            audit.append(file_actant_copy(stack, record=filed, joiner=joiner, principal_book=book_uuid,
                                          principal_channel=channel_id, key=key, signer=signer, now=now))

    # 6e · THE PRE-APPROVED INVITE. The custodian decided, when they invited this person, which projects (a role
    #      each) and books (read/write each) they get; approving this seat approved those too (they are in the
    #      digest). Apply them NOW — the principal book exists and the directory knows the person — through the
    #      injected `apply_invite` (the tool adapter wires `invites.apply_invite_grants` over the ToolContext:
    #      join_project for each project, an ACL seat for each book, never a second principal), and put every
    #      book's sealed key into THIS Packet 2's keyring. BEST-EFFORT per grant: a grant that fails is reported
    #      (and is a follow-up), the seat and every other key stand. Then the invite is marked used.
    granted: Optional[list] = None
    if invite is not None:
        from . import invites as inv_tools  # noqa: PLC0415 — invites imports this module

        dir_entry = next((e for e in audit if e.get("step") == "directory_identity"), None)
        handle = (dir_entry or {}).get("handle")
        # READ IT AGAIN: the seat has run for minutes since the preview. A revoke (of the invite, or of the joiner), an
        # edit, an expiry or another arrival's seat in between wins, and nothing is granted (the approval was for
        # what the card showed).
        fresh, why = _invite_now((dir_entry or {}).get("binds_to"))
        if fresh is None:
            refused = {"refused": True} if why.startswith(inv_tools.BARRED) else {}
            audit.append({"step": "invite_grants", "skipped": True, "deferred": True, "detail": why, **refused})
            if dir_entry:
                dir_entry.update(refused)           # its follow-up must not suggest seating them again either
        elif (dir_entry or {}).get("refused_status"):
            # whatever the invite names: this address was revoked (or replaced) while its seat ran
            audit.append({"step": "invite_grants", "skipped": True, "deferred": True, "refused": True,
                          "detail": f"the directory refused this address ({dir_entry['refused_status']}); none of the "
                                    "invite's grants were applied"})
        elif (fresh.get("attach_handle") or fresh.get("machine_of")) and not (dir_entry and dir_entry.get("landed")):
            # the invite names the PERSON, and the directory did not bind this address to them (the re-check at
            # the write refused, or the step was deferred): no seats without the directory record they belong to
            audit.append({"step": "invite_grants", "skipped": True, "deferred": True,
                          "detail": "the invite binds this joiner to "
                                    + (fresh.get("attach_handle") or fresh.get("machine_of")) + ", and the "
                                    "directory did not record it ("
                                    + str((dir_entry or {}).get("detail") or "no directory step")[:200]
                                    + "); none of the invite's grants were applied, and the invite still reads open"})
        elif apply_invite is None:
            audit.append({"step": "invite_grants", "skipped": True, "deferred": True,
                          "detail": "no invite applier wired; the grants were not applied"})
        else:
            try:
                extra: dict = {}            # only what a machine invite needs: an applier for others is unchanged
                if fresh.get("machine_of"):
                    extra.update(confirmation=params.get("machine_confirmation") or fresh.get("confirmation"),
                                 verify=verify)
                if (plan["directory"].get("machine") or {}).get("headless_actant"):
                    extra["headless_actant"] = True
                if listener_only:
                    extra["listener_only"] = True
                if fresh.get("for_address"):
                    extra["before_seat"] = lambda: _still_given((dir_entry or {}).get("binds_to"))
                res = apply_invite(invite=fresh, joiner=joiner, custodian=custodian, enc_key=enc_key,
                                   recipient=principal, principal_book=book_uuid, principal_channel=int(channel_id),
                                   principal_key=key, now=now, **extra)
            except Exception as exc:  # noqa: BLE001 — the applier never raises; if it does, the seat stands
                res = {"applied": [{"kind": "invite", "outcome": "failed", "reason": "the invite was not applied",
                                    "detail": type(exc).__name__}], "keyring": []}
            rows = list(res.get("applied") or [])
            granted = inv_tools.for_the_joiner(rows)
            have = {e.get("bookUUID") for e in keyring}
            keyring.extend(e for e in res.get("keyring") or () if e.get("bookUUID") not in have)
            audit.append({"step": "invite_grants", "skipped": False, "invite_id": fresh["invite_id"],
                          "applied": rows, "failed": sum(1 for g in rows if g.get("outcome") != "granted")})
            audit.append(inv_tools.mark_invite_used(stack, deployment=dep, invite=fresh, joiner=joiner,
                                                    handle=handle, applied=rows, signer=signer, now=now))
            if fresh.get("for_address"):
                _take_back((dir_entry or {}).get("binds_to"), fresh)
        step = next(e for e in reversed(audit) if e["step"] == "invite_grants")
        if invite.get("for_address") and step["skipped"]:
            _stop_address_seat(step["detail"], f"a seat, funds and a book of their own (channel {channel_id})", channel_id)
        # an A3 prefill for the SAME link, if a console filed one too, is spent with the invite: otherwise a
        # second deposit through the link would be seated under the invitee's name
        if ch1_book and ch1_channel:
            try:
                consume_invite_prefill(stack, ch1_book=ch1_book, ch1_channel=int(ch1_channel),
                                       invite_id=str(invite["invite_id"]), signer=signer, now=now)
            except Exception as exc:  # noqa: BLE001
                print(f"[join_accept] ch1 prefill not consumed: {type(exc).__name__}", file=sys.stderr, flush=True)

    if own:             # last, before they are told where to file: ch1 may have been written over since 3a
        orb.confirm(_cctx, dep, _seat(), (rb_book, int(rb_channel)), custodian=custodian, now=now, key=rb_key)

    # 7 · the Packet-2 join_response the CALLER posts to the intake — WITH the sealed keyring (the fix).
    deployment_name = packet.get("deployment") or dep["deployment_name"]
    join_response = build_join_response(
        packet["uuid"], deployment_name, status="accepted", created_at=now,
        rpc=dep["rpc"], genesis=dep["genesis"], media=dep["media"],
        channels=[channel_id], principal_channel=channel_id, keyring=keyring,
        first_acts=[{"act": "set_principal_channel", "channel": channel_id}],
        # Packet 2 is the operator's ENDPOINT BOOTSTRAP — their /whoami.yobj is SEALED, so they learn the
        # write/anchor path (relay_url, bearer-gated) + read path (content_index) from here, on join, plus
        # relay_token: their OWN capability token for the relay (same token as the sealed whoami carries).
        relay_url=dep.get("relay_url", ""), content_index=dep["index_url"],
        relay_token=relay_token or None, grants=granted)

    # THE OUTCOME, said plainly: a seat whose directory record or copy did not land is "seated_with_followups",
    # with each follow-up naming the tool that finishes it — never a deferral buried in the audit.
    todo = sr.followups(audit)
    out = {"audit": audit, "join_response": join_response,
           "book": {"channel_id": channel_id, "book_uuid": book_uuid}, "keyring": keyring,
           "status": "seated_with_followups" if todo else "seated", "followups": todo,
           "preview_digest": plan["digest"], "seat_trace": trace.summary()}
    if placement is not None:
        out["namespace"] = placement        # NS6: placed under /directory, or PENDING (see step 3)
    return out


def join_accept(**kw: Any) -> dict:
    from ..seat_trace import SeatTrace  # noqa: PLC0415 — pure, kept lazy
    trace = SeatTrace()
    try:
        return _join_accept(_trace=trace, **kw)
    finally:
        trace._release()          # a refusal raises out of the seat: the trace must not stay active


join_accept.__doc__ = _join_accept.__doc__


# ---- registry wiring --------------------------------------------------------------------


@tool("file_invite_prefill")
def _file_invite_prefill_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter for the console's "issue link" (C3): `{deployment: {custodian_principal_book,
    custodian_principal_channel}, invite_id, first_name, last_name?, email?, issued_by}`. The caller must not
    log or persist these params: they carry a person's name and email."""
    dep = params.get("deployment") or {}
    return file_invite_prefill(ctx.stack, ch1_book=dep.get("custodian_principal_book"),
                               ch1_channel=int(dep.get("custodian_principal_channel") or 0),
                               invite_id=params["invite_id"], first_name=params.get("first_name"),
                               last_name=params.get("last_name"), email=params.get("email"),
                               issued_by=params.get("issued_by") or "", signer=ctx.signer,
                               now=params.get("now") or _now_iso())


def invite_applier(ctx: Any, *, deployment: Optional[dict], inventory_book_uuid: Any, inventory_channel: Any) -> Callable:
    """The seat's grant applier, the one every caller of `join_accept` passes: `apply_invite_grants`, then the notices of
    an invite someone ASKED for (a machine's peers, or the asker of an invite for one address)."""
    from .invites import apply_invite_grants  # noqa: PLC0415 — invites imports this module

    def _apply_invite(**kw: Any) -> dict:
        res = apply_invite_grants(ctx, deployment=deployment or {},
                                  inventory_book_uuid=inventory_book_uuid,
                                  inventory_channel=inventory_channel, **kw)
        invite = kw.get("invite") or {}
        applied = (res.get("applied") or []) if isinstance(res, dict) else None
        if invite.get("request_uuid") and applied is not None and (
                not applied or invite.get("for_address") or any(a.get("outcome") != "failed" for a in applied)):
            # a REQUESTED machine invite was seated: one notice per peer (§7.1), sealed; never in the request book
            from .machine_invites import seat_notices  # noqa: PLC0415
            if invite.get("for_address"):       # an invite for an address: its asker alone is told
                from .address_invites import joined_notice  # noqa: PLC0415
                return {**res, "notices": joined_notice(ctx, invite=invite, joiner=kw.get("joiner"), applied=applied,
                                                        now=kw.get("now") or _now_iso())}
            res = {**res, "notices": seat_notices(ctx, deployment=deployment or {}, invite=invite,
                                                  joiner=kw.get("joiner"), now=kw.get("now") or _now_iso())}
        return res

    def take_off(joiner: str, namespaces: list) -> list:
        """Take `joiner` off `namespaces` again; the paths where that did not work."""
        from .address_invites import _take_off  # noqa: PLC0415
        from .invites import _raw  # noqa: PLC0415
        return _take_off(ctx, _raw(ctx.stack).mnembook, joiner, namespaces)
    _apply_invite.take_off = take_off
    return _apply_invite


def join_accept_in(ctx: Any, params: dict, *, on_provisioned: Optional[Callable[[dict], None]] = None,
                   auto_gate: Optional[Callable[[str], Optional[str]]] = None, on_begin: Optional[Callable[[], None]] = None,
                   verify: Optional[Callable[[str, bytes, str], bool]] = None) -> dict:
    """`join_accept` over a `ToolContext`, wired as the `join_accept` tool wires it (the invite applier with the
    seat notices of a requested machine invite). `on_provisioned`, `on_begin`, `auto_gate` and `verify` as for `join_accept`."""
    stack = ctx.stack
    _apply_invite = invite_applier(ctx, deployment=params.get("deployment"),
                                   inventory_book_uuid=params.get("inventory_book_uuid"),
                                   inventory_channel=params.get("inventory_channel"))
    return join_accept(chain=ctx.chain, signer=ctx.signer, stack=stack, params=params,
                       sudo_signer=getattr(ctx, "sudo_signer", None),
                       verify=verify,
                       push_projection=getattr(stack, "push_projection", None),
                       verify_projection=getattr(stack, "verify_projection", None),
                       on_provisioned=on_provisioned, on_begin=on_begin, auto_gate=auto_gate, apply_invite=_apply_invite)


@tool("join_accept")
def _join_accept_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `dispatch("join_accept", ctx, body)` routes here. It delegates to the pure
    `join_accept`, unpacking the injected `ToolContext` (chain + signer + the caller-built `stack`).
    The CALLER builds `ctx.stack` — this library never builds it from env/secrets (that would pull
    `mnem_contracts`); the mnem-cloud HTTP wrapper and the autoapprover/loop use
    `custodian_toolbox.build_live_stack` (see `livestack.py`). Unit tests bypass dispatch and call
    `join_accept(...)` directly with fakes."""
    # `push_projection` is the best-effort immediacy pusher (no-op without a master index);
    # `verify_projection` is the keyless, un-gated read confirming the path→kuri actually landed (push
    # OR the projection-event cascade). Both ride the caller's LiveStack; a bare stack lacks them
    # (getattr → None) so a minimal ctx still seats.
    if params.get("listener_only") is not None:
        # the narrow listener rule's seat is `machine_listeners.seat_machine_listener`'s, after its checks; a
        # hand-approved seat (the console, arann) never carries the flag
        raise sr.SeatRefused("listener_only is the narrow listener rule's (seat_machine_listener), never a "
                             "hand-approved seat's; nothing was written")
    if params.get("auto_seat") is not None:
        raise sr.SeatRefused("auto_seat is the automatic lane's (seat_invited_address), never a hand-approved seat's; "
                             "nothing was written")
    return join_accept_in(ctx, params)
