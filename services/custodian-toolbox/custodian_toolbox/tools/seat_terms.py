"""Seat terms, custodian side: `set_seat_term`, `expire_seat` and the read `list_seat_terms` (seat-expiry design in mnem-reading-room,
docs/seat-expiry-design.md §2–§5, build row X2). The record and its pure builders are `content.seat_terms` (X1).

`set_seat_term` — the custodian SETS, EXTENDS or CLEARS the end time of one address's seat on one namespace's
channel. A PREVIEW first (`apply` false): what would be written and a `plan_digest` over it. The apply carries that
digest, works the plan out again from a fresh read, and is refused when the digest moved (the term, the seat or the
namespace changed since the preview). Refused, at preview and at apply:

* (set and extend) on the NEVER-EXPIRABLE list (§5): an address this hand signs with
  (`revocation._hand_addresses`), the tenant's drive seat, the custodian's principal channel, a founding namespace
  (`/system`, `/directory`) or anything below one, and any namespace whose subtree holds a book that is never handed
  out (`invites.namespace_refusal`: the ch1 ledger, the request book, the directory, the escrow home, every principal
  book). A clear only takes an end away, so it may tidy a stray term anywhere;
* on an end time that is not after now (a term is never set in the past);
* on an address that is not seated on that channel (set and extend; a clear needs only an open term);
* on a leaf at the term's path that does not read as a term (X1 review (b)): it is never taken for "no term yet",
  which would restart the version at 1 and let a stale `expire_seat` match the new seat.

The version always continues from what is on disk (X1 review (c)): set after a clear or an end is the previous
version + 1 (`build_term(previous=…)`), extend and clear are + 1.

`expire_seat` — the sweep's act for ONE due term, carrying the version it saw (§4, steps 1–5):

1. re-read the term: not `open`, or another version (extended or cleared since) → `renewed`, nothing removed;
2. due only when the clock says `now >= ends_at + SWEEP_GRACE` (E4). A caller's `now` can only make the clock
   EARLIER, never later than this host's (`min`), so a skewed caller never removes a seat early;
3. the never-expirable list, again, at run time;
4. the chain's sets: not seated → the term is closed `already_off`, and no command is sent but one an earlier run
   removed for and could not send (`key_cleanup.send_carried`);
5. seated → `key_cleanup.remove_from_namespace` with `address` (read back, the cleanup command sent as that tool
   sends it), then the term is closed `expired` with the removal's tx, the read-back and the command id.

The term is re-read once more just before the chain write, so an extend that landed after step 1 still leaves the
seat on. The outcome is written under a pinned anchor; a directory that moved meanwhile (the cleanup ledger's own
write, say) is re-read and the close re-made, a few times (`ConcurrentChange` re-runs, as the cleanup ledger does).
A re-driven `expire_seat` lands at the same state: the second run reads the term `ended` and answers `renewed`.

RE-SEATED BY HAND. A removal whose close was lost (a crash between the chain write and the close) leaves the term
open and past due. If the custodian then seats the address again by hand, a re-drive of `expire_seat` with the old
version would find the term open and remove the new seat. So the paths that add a seat by hand read `seat_held`
before the add and call `close_on_reseat` after it (`grant`, `grant_book`, the invite and join seats): when the address
held NO seat on the channel before, it closes the open term as `reseated`, bumping the version, and the stale
`expire_seat` answers `renewed`. A seat that was already on (a re-grant, another invite, the other tier) is not a
re-seat and leaves the term, and so its end date, alone. A re-seat with no open term changes nothing. The seat's own add time is not on the chain, so `expire_seat` has no cheap second
check; the version bump is the guard.

ONE ADDRESS, ANY SPELLING. A term is keyed by the address's KEY (`content.seat_terms.term_key`), so one key spelled
as ss58 under any prefix, or as `0x` + hex, is one term. Every chain read, the hand check and the removal therefore
go by key too: `set_seat_term` stores the spelling the chain's sets hold, and `expire_seat` works from the term's own
`address` (and the chain's spelling of that key), never from the caller's string, so another spelling of the same
key can never close a term while the seat stays on.

CLOCKS. Every instant is normalised to UTC `Z`; a `now` with no timezone is ignored (the host clock is used). For
`expire_seat` the clock is the EARLIER of the caller's and the host's (a seat is never removed early); for
`set_seat_term` it is the LATER (an end is never set in the past by a caller's back-dated clock), and `set_at` and
the history's `at` come from that same clock.

THE LOCK. These tools must not be scheduled without the caller's per-chain lock: X4 (mnem-cloud) runs both under the
session's per-chain ChainAction lock, and X3 (arann's autoapprover lane) under arann's one-writer lock. Inside this
process both tools also hold `_chain_lock(genesis)`, so a set and an expire of the same chain never interleave
here either; the pinned anchor and the version check catch what crosses processes, and a removal they cannot stop
(an extend from another process landing between the last re-read and the chain write) ends `failed` with the term
`moved`, never silently.

`list_seat_terms` — a READ: every term in the directory book at its current anchored root (`content.seat_terms.
read_terms`, which skips a misfiled or unreadable leaf), filtered by status (`open` by default) and optionally by
`due_before`. The hosted sweep (mnem-cloud X4) reads the open terms through it; the console lists them. It signs
nothing and needs no signer.

Nothing here reads key material; every write is signed by `ctx.signer`."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..registry import tool
from .key_cleanup import _still_reached_words, forget_regranted, send_carried as kt_send_carried
from .onboarding import AnchorRaised, ConcurrentChange, _now_iso, _pinned_anchor, anchor_failure

ACTIONS = ("set", "extend", "clear")
CLOSE_TRIES = 3

_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()


def _chain_lock(genesis: str) -> threading.Lock:
    """One lock per chain in this process (the toolbox's equivalent of the session's per-chain lock)."""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(genesis), threading.Lock())


def _clock() -> str:
    """This host's wall clock, UTC. A seam: tests swap it."""
    return _now_iso()


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)


def _instant(value: Any) -> Optional[datetime]:
    """`value` as an aware UTC datetime, or None when it is missing, unparseable or has no timezone (a naive time
    is never guessed at: host-local and UTC differ by hours)."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo is not None else None


def _z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _host() -> datetime:
    host = _instant(_clock())
    if host is None:
        raise RuntimeError("this host's clock did not give a UTC instant")
    return host


def _earlier(given: Optional[str]) -> str:
    """The earlier of the caller's `now` and this host's clock, as UTC `Z`: a caller's clock never makes a removal
    earlier. A `now` with no timezone (or unparseable) is ignored."""
    host, mine = _host(), _instant(given)
    return _z(mine if mine is not None and mine <= host else host)


def _later(given: Optional[str]) -> str:
    """The later of the caller's `now` and this host's clock, as UTC `Z`: a caller's back-dated clock never lets an
    end be set in the past. A `now` with no timezone (or unparseable) is ignored."""
    host, mine = _host(), _instant(given)
    return _z(mine if mine is not None and mine > host else host)


def _key(address: Any) -> Optional[str]:
    """The address's key (hex, as a term path spells it), or None when it decodes to none ("custodian", say)."""
    from content import seat_terms as st  # noqa: PLC0415
    try:
        return st.term_key(address)
    except ValueError:
        return None


def _same(a: Any, b: Any) -> bool:
    """Whether two spellings name the same address: the same key, or (for what is not a key) the same string."""
    ka, kb = _key(a), _key(b)
    return (ka is not None and ka == kb) or (ka is None and kb is None and a == b)


def _raw(ctx: Any) -> Any:
    from .key_cleanup import _raw as raw  # noqa: PLC0415
    return raw(ctx.stack)


def _directory(ctx: Any, deployment: dict) -> tuple:
    """`(db, anchored_root)`: the directory book, freshly loaded."""
    from . import key_cleanup as kt  # noqa: PLC0415
    return kt._directory(_raw(ctx), deployment)


def _read_leaf(db: Any, address: str, channel: int) -> tuple:
    """`(path, term | None, present)`: the term at its path. `present` with no term is a leaf that does not read as
    one (misfiled, tampered, an ended term that does not say how): the caller refuses, never treats it as none."""
    from content import seat_terms as st  # noqa: PLC0415
    path = st.term_path(address, channel)
    if path not in db.leaf_map():
        return path, None, False
    try:
        return path, st.read_term(db.retrieve(path), path=path), True
    except Exception:  # noqa: BLE001 — an unreadable leaf is a present, bad leaf
        return path, None, True


def _never_expirable(ctx: Any, deployment: dict, address: str, path: str, channel: int) -> Optional[str]:
    """Why this seat can never be given an end (or ended), else None (§5). FAILS CLOSED."""
    from .invites import namespace_refusal  # noqa: PLC0415
    from .revocation import _hand_addresses  # noqa: PLC0415
    try:
        hand = _hand_addresses(ctx)
    except Exception as exc:  # noqa: BLE001
        return f"the hand's own addresses could not be read ({type(exc).__name__}); refusing"
    if any(_same(address, h) for h in hand):
        return "an address this hand signs with never has an end time"
    if deployment.get("drive_seat") and _same(address, deployment["drive_seat"]):
        return "the tenant's drive seat never has an end time (end_drive_access stops it)"
    ch1 = deployment.get("custodian_principal_channel")
    if ch1 and int(channel) == int(ch1):
        return "the custodian's own principal channel never has an end time"
    why = namespace_refusal(ctx.stack, deployment, path, int(channel))
    if why:
        return f"never expirable: {why}"
    return None


def _channel_of(ctx: Any, path: str, *, inventory_book_uuid: Any, inventory_channel: Any) -> tuple:
    from . import key_cleanup as kt  # noqa: PLC0415 — through the module, so one seam serves both tools
    return kt._namespace_channel(ctx, path, inventory_book_uuid=inventory_book_uuid,
                                 inventory_channel=inventory_channel)


def _seated_as(mb: Any, address: str, channel: int) -> tuple:
    """`(spelling, tier)`: the spelling the channel's sets hold for `address`'s KEY (any spelling of it), and
    `actant` when it sits in the actant set, else `listener`; `(None, None)` when not seated."""
    actants, listeners = list(mb.channel_actants(channel) or []), list(mb.channel_listeners(channel) or [])
    for members, tier in ((actants, "actant"), (listeners, "listener")):
        hits = [m for m in members if _same(m, address)]
        if hits:
            return (address if address in hits else hits[0]), tier
    return None, None


def _tier(mb: Any, address: str, channel: int) -> Optional[str]:
    """`actant` | `listener` | None for `address`'s key on `channel` (any spelling)."""
    return _seated_as(mb, address, channel)[1]


def _summary(term: Optional[dict]) -> Optional[dict]:
    if term is None:
        return None
    out = {"version": term["version"], "status": term["status"], "ends_at": term["ends_at"]}
    if term.get("ended"):
        out["ended"] = dict(term["ended"])
    return out


# ---- set, extend, clear ----------------------------------------------------------------------------------------

def _plan(ctx: Any, *, path: str, address: str, action: str, deployment: dict, ends_at: Optional[str],
          set_by: Any, set_in: Optional[str], now: str, inventory_book_uuid: Any, inventory_channel: Any) -> dict:
    """The preview: `{refused}` or `{view, plan_digest, db, root, leaf, build}` where `build(set_in)` makes the
    term to write. Reads the directory, the ledger and the chain; writes nothing."""
    from content import seat_terms as st  # noqa: PLC0415
    from .seat_records import digest_of  # noqa: PLC0415

    if action not in ACTIONS:
        return {"refused": f"action must be one of {list(ACTIONS)}"}
    if not isinstance(set_by, str) or not set_by.strip():
        return {"refused": "set_by (the console account that confirms it) is required"}
    try:
        st.term_key(address)
    except ValueError as exc:
        return {"refused": str(exc)}
    try:
        cid, why = _channel_of(ctx, path, inventory_book_uuid=inventory_book_uuid,
                               inventory_channel=inventory_channel)
    except Exception as exc:  # noqa: BLE001
        return {"refused": f"the namespace could not be read ({type(exc).__name__})"}
    if why:
        return {"refused": why}
    cid = int(cid)
    try:
        mb = _raw(ctx).mnembook
        seated_as, tier = _seated_as(mb, address, cid)
        actants = set(mb.channel_actants(cid) or [])
        db, root = _directory(ctx, deployment)
        leaf, prev, present = _read_leaf(db, address, cid)
    except Exception as exc:  # noqa: BLE001
        return {"refused": f"the seat or the directory could not be read ({type(exc).__name__})"}
    if present and prev is None:
        return {"refused": f"a leaf at {leaf} does not read as a seat term; it is never taken for no term (that "
                           f"would restart its version): repair it by hand first"}
    # the spelling every later step uses: an open term's own, else the chain's, else the caller's (refused below)
    who = prev["address"] if prev is not None and prev["status"] == "open" else (seated_as or address)
    why = None if action == "clear" else _never_expirable(ctx, deployment, who, path, cid)
    if why:                                     # a clear only takes an end away, so it may tidy any stray term
        return {"refused": why}
    if action == "set" and prev is not None and prev["status"] == "open":
        return {"refused": f"this seat already has an open term (ends {prev['ends_at']}): extend or clear it"}
    if action in ("extend", "clear") and (prev is None or prev["status"] != "open"):
        if prev is not None and prev["status"] == "ended":
            return {"refused": f"access already ended on {(prev.get('ended') or {}).get('at')}; seat again with "
                               f"Add seat, then set a new term"}
        return {"refused": f"this seat has no open term to {action}"}
    if action in ("set", "extend") and tier is None:
        return {"refused": f"{address} is not seated on {path} (channel {cid}); seat it first"}
    address = who
    if action in ("set", "extend"):
        if not ends_at:
            return {"refused": "ends_at is required"}
        try:
            end, at = st._ceil_second(st._utc(ends_at, "ends_at")), st._utc(now, "now")
        except ValueError as exc:
            return {"refused": str(exc)}
        if end <= at:
            return {"refused": "ends_at is not after now: a seat's end is never set in the past"}
        end_iso = st._iso(end)
    else:
        end_iso = None
    if action == "set":
        tier_of_term = tier
    else:
        tier_of_term = prev["tier"]
    warning = None
    hand = set()
    try:
        from .revocation import _hand_addresses  # noqa: PLC0415
        hand = _hand_addresses(ctx)
    except Exception:  # noqa: BLE001
        pass
    others = [a for a in actants if not _same(a, address) and not any(_same(a, h) for h in hand)]
    if action in ("set", "extend") and tier == "actant" and not others:
        warning = (f"this is the last actant on {path}; after {end_iso} only those above it (and the custodian) "
                   f"govern it")
    view = {"tool": "set_seat_term", "action": action, "namespace": path, "channel": cid, "address": address,
            "tier": tier_of_term, "seated": tier, "ends_at": end_iso, "from": _summary(prev),
            "to_version": (prev["version"] + 1) if prev is not None else 1,
            "set_by": set_by.strip(), "set_in": set_in, "warning": warning,
            "effect": (f"no end: the seat stays until someone takes it off {path}" if action == "clear" else
                       f"at {end_iso} (plus 5 minutes' grace) ends all of this address's access on {path}: its "
                       f"actant and listener seats on channel {cid}, whichever it holds then")}
    digest = digest_of(view)

    def build(act: str) -> dict:
        if action == "set":
            return st.build_term(genesis=deployment["genesis"], address=address, channel=cid, namespace=path,
                                 tier=tier_of_term, ends_at=end_iso, set_by=set_by, set_in=act, set_at=now,
                                 previous=prev)
        if action == "extend":
            return st.extend_term(prev, ends_at=end_iso, by=set_by, in_=act, at=now)
        return st.clear_term(prev, by=set_by, in_=act, at=now)

    try:
        build(set_in or digest)                 # the builders' own refusals, at preview time too
    except ValueError as exc:
        return {"refused": str(exc)}
    return {"view": view, "plan_digest": digest, "db": db, "root": root, "leaf": leaf, "build": build}


@tool("set_seat_term")
def set_seat_term(ctx: Any, *, path: str, address: str, action: str, deployment: dict,
                  ends_at: Optional[str] = None, set_by: Optional[str] = None, set_in: Optional[str] = None,
                  apply: bool = False, plan_digest: Optional[str] = None, now: Optional[str] = None,
                  inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None) -> dict:
    """Set, extend or clear the end time of `address`'s seat on namespace `path` (one `seat_term` leaf in the
    directory book). `apply` false is the PREVIEW: `{status: planned, preview, plan_digest}`, nothing written. The
    apply needs that `plan_digest`; it re-plans from a fresh read and is refused (`plan_moved`) when the digest
    differs. `set_in` names the act that confirmed it (the ChainAction id, the invite id); left out, it is the
    plan's own digest. `set_by` is the console account.

    Emits `{tool, status: planned|done|refused|failed, action, path, address, preview?, plan_digest?, term?,
    read_back?, reason?}`."""
    from content import seat_terms as st  # noqa: PLC0415

    name = "set_seat_term"
    base = {"tool": name, "action": action, "path": path, "address": address}
    now = _later(now)                           # never earlier than this host's clock: no end set in the past
    kw = dict(path=path, address=address, action=action, deployment=deployment, ends_at=ends_at, set_by=set_by,
              set_in=set_in, now=now, inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel)
    if not apply:
        plan = _plan(ctx, **kw)
        if "refused" in plan:
            return {**base, "status": "refused", "reason": plan["refused"]}
        return {**base, "status": "planned", "preview": plan["view"], "plan_digest": plan["plan_digest"]}
    if not plan_digest:
        return {**base, "status": "refused", "reason": "apply needs the preview's plan_digest"}
    with _chain_lock(deployment.get("genesis", "")):
        plan = _plan(ctx, **kw)
        if "refused" in plan:
            return {**base, "status": "refused", "reason": plan["refused"]}
        if plan["plan_digest"] != plan_digest:
            return {**base, "status": "refused", "reason": "plan_moved: the term, the seat or the namespace changed "
                    "since the preview; preview again", "preview": plan["view"], "plan_digest": plan["plan_digest"]}
        term = plan["build"](set_in or plan_digest)
        db, leaf = plan["db"], plan["leaf"]
        try:
            db.define_type(st.SEAT_TERM_LOCAL_TYPE, signer=ctx.signer)
            db.file_record(term, leaf, signer=ctx.signer)
            _pinned_anchor(db, plan["root"], signer=ctx.signer, now=now)
        except ConcurrentChange:
            return {**base, "status": "failed", "plan_digest": plan_digest,
                    "reason": "the directory changed while the term was being written; nothing of it landed: "
                              "preview again"}
        except AnchorRaised as exc:
            return {**base, "status": "failed", "plan_digest": plan_digest, "reason": anchor_failure(exc, "")}
        except Exception as exc:  # noqa: BLE001
            return {**base, "status": "failed", "plan_digest": plan_digest,
                    "reason": f"the term could not be written ({type(exc).__name__}); nothing landed"}
    try:
        db2, _root = _directory(ctx, deployment)
        _p, back, _present = _read_leaf(db2, address, plan["view"]["channel"])
    except Exception:  # noqa: BLE001
        back = None
    ok = back is not None and _summary(back) == _summary(term)
    out = {**base, "status": "done" if ok else "failed", "plan_digest": plan_digest, "term": _summary(term),
           "read_back": ok}
    if not ok:
        out["reason"] = "the term was anchored but does not read back as written; read the directory"
    return out


# ---- the sweep's act ---------------------------------------------------------------------------------------------

def _close(ctx: Any, deployment: dict, address: str, channel: int, version: int, *, how: str, at: str,
           tx: Optional[str] = None, read_back: Optional[bool] = None,
           cleanup_command: Optional[str] = None) -> dict:
    """Close the OPEN term at `version` as `how`, under a pinned anchor, re-reading and re-making it when the
    directory moved (`CLOSE_TRIES`). `{status: closed|moved|failed, term?, reason?}`."""
    from content import seat_terms as st  # noqa: PLC0415
    last = None
    for _ in range(CLOSE_TRIES):
        try:
            db, root = _directory(ctx, deployment)
            leaf, term, _present = _read_leaf(db, address, channel)
            if term is None or term["status"] != "open" or term["version"] != version:
                return {"status": "moved", "term": _summary(term),
                        "reason": "the term changed after the seat was read; it was not closed here"}
            closed = st.end_term(term, how=how, at=at, tx=tx, read_back=read_back, cleanup_command=cleanup_command)
            db.define_type(st.SEAT_TERM_LOCAL_TYPE, signer=ctx.signer)
            db.file_record(closed, leaf, signer=ctx.signer)
            _pinned_anchor(db, root, signer=ctx.signer, now=at)
            return {"status": "closed", "term": _summary(closed)}
        except ConcurrentChange as exc:
            last = exc
            continue
        except AnchorRaised as exc:
            if exc.landed:
                return {"status": "closed", "term": _summary(closed)}
            return {"status": "failed", "reason": anchor_failure(exc, "")}
        except Exception as exc:  # noqa: BLE001
            return {"status": "failed", "reason": f"the term could not be closed ({type(exc).__name__})"}
    return {"status": "failed", "reason": f"the directory kept changing ({type(last).__name__}); re-drive it"}


#: How long after its end a term is kept open to send its cleanup command again: under the hour after which both sweeps
#: raise an open term as a seat STILL ON (`OVERDUE_AFTER`), which it is not, less a sweep or two.
SEND_RETRY = timedelta(minutes=40)


def _cleanup_retry(rows: list, term: dict) -> Optional[str]:
    """Why a cleanup command was not sent, when trying again may send it, or None. Two cases: the send failed with its
    channels kept, or the chain read still shows the seat that is off (it lags). `unsent_channels` is not such a case:
    another try would find nothing to send."""
    return next((str(c.get("reason") or "the chain still shows the seat") for c in rows
                 if (c.get("status") == "failed" and not c.get("unsent_channels"))
                 or term["channel"] in (c.get("still_reached") or ())), None)


def _once_more(ctx: Any, rows: list, address: str, deployment: dict, clock: str) -> list:
    """`rows` after one more try at what still waits, for a sweep that comes too late to leave it to the next one. A
    command the first try did send stays listed."""
    again = kt_send_carried(ctx, [address], deployment=deployment, now=clock)
    return [c for c in rows if c.get("status") == "sent"] + again if again else rows


def _may_wait(term: dict, clock: str) -> bool:
    """Whether the term may stay open for another sweep to send its command: only within `SEND_RETRY` of its end. A
    fault that lasts must not hold it open; what is kept is sent by the custodian's next removal."""
    return _parse(clock) < _parse(term["ends_at"]) + SEND_RETRY


def _cleanup_note(what: str, rows: list, *, late: bool = False) -> dict:
    """`{reason}` for a term that closed with something about its command the custodian must know: not delivered, not
    sent, some books left out, or (`late`) sent now for an earlier sweep. Nothing for a plain command, sent."""
    said = [str(c.get("reason")) for c in rows if c.get("status") in ("undelivered", "failed")]
    if said:
        return {"reason": f"{what}, but its cleanup command did not reach the machine: {said[0]}"}
    held = {c for r in rows for c in r.get("still_reached") or ()}
    sent = any(c.get("status") == "sent" for c in rows)
    if held:
        return {"reason": f"{what}; {'a cleanup command was sent, but ' if sent else ''}"
                          f"{_still_reached_words(held)}"}
    if late and sent:
        return {"reason": f"{what}, and the cleanup command an earlier removal could not send was sent now"}
    return {}


def _sent_command(rows: list, address: str) -> Optional[str]:
    return next((c["command_id"] for c in rows if _same(c.get("address"), address) and c.get("status") == "sent"
                 and c.get("command_id")), None)


@tool("expire_seat")
def expire_seat(ctx: Any, *, address: str, channel: Any, version: Any, deployment: dict,
                now: Optional[str] = None, inventory_book_uuid: Optional[str] = None,
                inventory_channel: Any = None) -> dict:
    """End ONE seat whose term is due: the sweep's act, carrying the term `version` it read (§4 steps 1–5, module
    docstring). Removes nothing unless the term is still open at that version, past `ends_at + 5 minutes` on the
    earlier of the caller's and this host's clocks, and not on the never-expirable list. A cleanup command that failed
    before it was recorded keeps the term open for `SEND_RETRY` after its end (`failed`: the next sweep sends it); after
    that, or when it cannot be delivered, the term closes and `reason` says so.

    Emits `{tool, status: done|not_due|refused|failed, outcome?: expired|already_off|renewed, address, channel,
    version, term?, removal?, cleanup?, reason?}`."""
    from content import seat_terms as st  # noqa: PLC0415
    from . import key_cleanup as kt  # noqa: PLC0415

    name = "expire_seat"
    base = {"tool": name, "address": address, "channel": channel, "version": version}
    if isinstance(channel, bool) or not isinstance(channel, int) or channel <= 0:
        return {**base, "status": "refused", "reason": "channel must be a positive integer"}
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        return {**base, "status": "refused", "reason": "version must be the term's version (a positive integer)"}
    if _key(address) is None:
        return {**base, "status": "refused", "reason": "address is not a chain address (ss58 or 0x + 64 hex)"}
    clock = _earlier(now)

    def renewed(term: Optional[dict]) -> dict:
        return {**base, "status": "done", "outcome": "renewed", "term": _summary(term),
                "reason": "the term is no longer open at this version (extended, cleared or ended since): "
                          "nothing removed"}

    with _chain_lock(deployment.get("genesis", "")):
        # 1. re-read the term and its version
        try:
            db, _root = _directory(ctx, deployment)
            _leaf, term, present = _read_leaf(db, address, channel)
        except Exception as exc:  # noqa: BLE001
            return {**base, "status": "failed", "reason": f"the directory could not be read ({type(exc).__name__})"}
        if term is None:
            if present:
                return {**base, "status": "refused", "reason": "the leaf at this term's path does not read as a "
                                                               "seat term: nothing removed"}
            return {**base, "status": "refused", "reason": "no term for this seat: nothing removed"}
        if not _same(term["address"], address):
            return {**base, "status": "refused", "reason": "the term at this path names another address: nothing "
                                                           "removed"}
        # from here on, the TERM's address (the spelling seated at set time), never the caller's string
        address = term["address"]
        if term["status"] != "open" or term["version"] != version:
            return renewed(term)
        # 2. due only past ends_at + grace
        if _parse(clock) < _parse(term["ends_at"]) + st.SWEEP_GRACE:
            return {**base, "status": "not_due", "term": _summary(term),
                    "reason": f"not due until {term['ends_at']} plus {int(st.SWEEP_GRACE.total_seconds() // 60)} "
                              f"minutes"}
        # 3. never expirable, again
        path = term["namespace"]
        try:
            cid, why = _channel_of(ctx, path, inventory_book_uuid=inventory_book_uuid,
                                   inventory_channel=inventory_channel)
        except Exception as exc:  # noqa: BLE001
            return {**base, "status": "failed", "reason": f"the namespace could not be read ({type(exc).__name__})"}
        if why:
            return {**base, "status": "refused", "reason": why}
        if int(cid) != channel:
            return {**base, "status": "refused", "reason": f"namespace {path} is now on channel {cid}, not the "
                                                           f"term's {channel}: nothing removed"}
        why = _never_expirable(ctx, deployment, address, path, channel)
        if why:
            return {**base, "status": "refused", "reason": why, "term": _summary(term)}
        # 4. read the chain's sets
        try:
            seated_as, seated = _seated_as(_raw(ctx).mnembook, address, channel)
        except Exception as exc:  # noqa: BLE001
            return {**base, "status": "failed", "reason": f"the access lists could not be read ({type(exc).__name__})"}
        if seated is None:
            # what an earlier run could not send goes FIRST: a closed term is never swept again
            cleanup = kt.send_carried(ctx, [address], deployment=deployment, now=clock)
            unsent = _cleanup_retry(cleanup, term)
            if unsent and _may_wait(term, clock):
                return {**base, "status": "failed", "outcome": "already_off", "term": _summary(term),
                        "cleanup": cleanup,
                        "reason": f"the seat is off, but its cleanup command was not sent, so the term stays open and "
                                  f"the next sweep tries again: {unsent}"}
            if unsent:
                cleanup = _once_more(ctx, cleanup, address, deployment, clock)
            closed = _close(ctx, deployment, address, channel, version, how="already_off", at=clock, read_back=True,
                            cleanup_command=_sent_command(cleanup, address))
            if closed["status"] == "moved":
                return renewed(closed.get("term"))
            if closed["status"] != "closed":
                return {**base, "status": "failed", "outcome": "already_off", "cleanup": cleanup,
                        "reason": closed.get("reason")}
            return {**base, "status": "done", "outcome": "already_off", "term": closed["term"], "cleanup": cleanup,
                    **_cleanup_note("the seat was already off; the term is closed", cleanup, late=True)}
        # the term once more, right before the chain write: an extend that landed since step 1 keeps the seat
        try:
            db, _root = _directory(ctx, deployment)
            _leaf, again, _present = _read_leaf(db, address, channel)
        except Exception as exc:  # noqa: BLE001
            return {**base, "status": "failed", "reason": f"the directory could not be read ({type(exc).__name__})"}
        if again is None or again["status"] != "open" or again["version"] != version:
            return renewed(again)
        # 5. remove through remove_from_namespace's core (read back, the cleanup command), then close the term
        removal = kt.remove_from_namespace(ctx, path=path, address=seated_as, deployment=deployment,
                                           inventory_book_uuid=inventory_book_uuid,
                                           inventory_channel=inventory_channel, committed_at=clock)
        if removal.get("status") != "done":
            return {**base, "status": "failed", "removal": removal,
                    "reason": removal.get("reason") or "the seat could not be removed; the term stays open"}
        txs = [t["tx"] for t in removal.get("txs") or () if t.get("tx")]
        cleanup = removal.get("cleanup") or []
        off = {**base, "outcome": "expired", "removal": {k: removal.get(k) for k in ("removed", "still_on", "txs")},
               "cleanup": cleanup}
        unsent = _cleanup_retry(cleanup, term)
        if unsent and not _may_wait(term, clock):         # a sweep that comes late has no next one: once more, now
            cleanup = _once_more(ctx, cleanup, address, deployment, clock)
            off["cleanup"] = cleanup
        elif unsent:
            return {**off, "status": "failed", "term": _summary(term),
                    "reason": f"the seat is off, but its cleanup command was not sent, so the term stays open and the "
                              f"next sweep tries again: {unsent}"}
        closed = _close(ctx, deployment, address, channel, version, how="expired", at=clock,
                        tx=txs[0] if txs else None, read_back=not removal.get("still_on"),
                        cleanup_command=_sent_command(cleanup, address))
        if closed["status"] != "closed":
            return {**off, "status": "failed", "term": closed.get("term"),
                    "reason": f"the seat is off, but the term was not closed: {closed.get('reason')} — re-drive "
                              f"it (it will read the seat off and close the term already_off)"}
        return {**off, "status": "done", "term": closed["term"],
                **_cleanup_note("the seat was removed at its end; the term is closed", cleanup)}


# ---- a hand re-seat closes the term ------------------------------------------------------------------------------

def seat_held(ctx: Any, address: Any, channel: Any) -> Optional[bool]:
    """Whether `address` (matched by KEY, any spelling) holds ANY seat, actant or listener, on `channel` right now.
    Read BEFORE a seat is added, and handed to `close_on_reseat`. None when the read failed: the caller then never
    closes a term on a guess, and `close_on_reseat` reports it (`skipped`) when a term is open."""
    try:
        return _seated_as(_raw(ctx).mnembook, address, int(channel))[1] is not None
    except Exception:  # noqa: BLE001
        return None


def seat_tier(ctx: Any, address: Any, channel: Any) -> Optional[str]:
    """The tier `address` (matched by KEY, any spelling) holds on `channel` right now: `actant`, `listener`, or `""`
    when it holds no seat. None when the read failed: the caller never acts on a guess."""
    try:
        return _seated_as(_raw(ctx).mnembook, address, int(channel))[1] or ""
    except Exception:  # noqa: BLE001
        return None


def close_on_reseat(ctx: Any, deployment: Optional[dict], address: Any, channel: Any, *,
                    held_before: Optional[bool]) -> Optional[dict]:
    """Call this AFTER a seat was added by hand on `address`'s `channel`, with `held_before` = `seat_held(...)` read
    BEFORE the add (None: the read failed). Only an address that held NO seat on the channel (neither the actant nor the listener set) is
    re-seated: that is the lost-close case, a seat taken off whose term stayed open. A grant of a seat already on, a
    second invite, a join for an existing member, or the other tier for a holder is NOT a re-seat and never touches the
    term (it would silently cancel the custodian's end date).

    For a re-seat with an OPEN term, closes it `ended.how = "reseated"` (version + 1), so a stale `expire_seat` finds
    a newer version and answers `renewed` instead of removing the seat that was just given back.

    `held_before` None (the seat read failed): an open term is NOT closed and the answer is `{status: "skipped",
    reason: "seat read failed: …"}`; with no open term there is nothing to report, as for any other re-seat.

    It also takes what was given back out of the address's waiting cleanup command (`key_cleanup.forget_regranted`).

    Returns None when there is nothing to do (`held_before`, no deployment or one with no directory book
    (`directory_model: "none"`), no term, a term already closed, an address that is not a key); otherwise
    `{status: closed|moved|failed|skipped, term?, reason?, waiting_command?}` (the last: why the waiting command still
    names what was given back). NEVER raises and never undoes the seat: a `failed` or `moved`
    answer is for the caller's report, and the custodian can close the term with `set_seat_term` clear. The close runs
    under this chain's lock, so it never interleaves with an `expire_seat` in this process; the pinned anchor and the
    version check catch what crosses processes.

    Paths that call it: `grant`, the autoapprover's `Executor._grant_existing`, `grant_book` (the executor's `grant_read` / `grant_write` on a namespace's book, via
    `Stack.grant_on_book`), and the invite and join namespace seat (`invites.apply`, so `join_accept` and
    `seat_machine_listener`). Paths that do not, and why they cannot carry a term: `chain.provision` and
    `migration` (new channels, seated while created), `bootstrap.*` and `physical.connect_book` (books and their
    principal channels, never a namespace channel a term is set on)."""
    if held_before is True or not isinstance(deployment, dict) or not deployment.get("directory_databook"):
        return None
    forgot, also = None, {}
    try:
        if _key(address) is None or isinstance(channel, bool) or not isinstance(channel, int) or channel <= 0:
            return None
        at = _later(None)
        with _chain_lock(deployment.get("genesis", "")):
            db, _root = _directory(ctx, deployment)
            # given back: no longer owed a cleanup command, whatever becomes of the term
            why = forget_regranted(ctx, address=address, channels=[channel], deployment=deployment, now=at)
            if why:
                forgot = {"status": "failed", "reason": why}
                also = {"waiting_command": why}
            _leaf, term, present = _read_leaf(db, address, channel)
            if term is None:
                return ({"status": "failed", "reason": "the leaf at this seat's term path does not read as a seat "
                                                        "term; check it"} if present else forgot)
            if term["status"] != "open":
                return forgot
            if held_before is None:
                return {**also, "status": "skipped", "term": _summary(term),
                        "reason": "seat read failed: the seat could not be read before the add, so the open term "
                                  "was not closed; close it with set_seat_term clear if this was a re-seat"}
            return {**_close(ctx, deployment, term["address"], channel, term["version"], how="reseated", at=at), **also}
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "reason": f"the open term could not be closed ({type(exc).__name__})"}


# ---- the term an invite's grant carries ------------------------------------------------------------------------

def invite_term_refusal(ctx: Any, deployment: Optional[dict], *, address: Optional[str], path: str, channel: int,
                        ends_at: str, now: Optional[str] = None) -> Optional[str]:
    """Why an invite's namespace grant may not carry `ends_at`, else None. Checked BEFORE the seat is made, so a
    seat that could never end is not made with an end that will not be kept: a past `ends_at` (the invite's own
    check only knows it was after the day the invite was filed) and the never-expirable rules (§5). `address` None
    is the filing of the invite (the joiner is not known yet): the rules that need no address run, the hand's own
    addresses wait for the join."""
    from content import seat_terms as st  # noqa: PLC0415

    try:
        if st._ceil_second(st._utc(ends_at, "ends_at")) <= st._utc(_later(now), "now"):
            return "ends_at is not after now: a seat's end is never set in the past"
    except ValueError as exc:
        return str(exc)
    if not isinstance(deployment, dict) or not deployment.get("directory_databook"):
        return "this deployment keeps no directory book, so a seat here cannot be given an end time"
    if address is None:
        from .invites import namespace_refusal  # noqa: PLC0415
        ch1 = deployment.get("custodian_principal_channel")
        if ch1 and int(channel) == int(ch1):
            return "the custodian's own principal channel never has an end time"
        why = namespace_refusal(ctx.stack, deployment, path, int(channel))
        return f"never expirable: {why}" if why else None
    return _never_expirable(ctx, deployment, address, path, int(channel))


def set_term_for_invite_seat(ctx: Any, *, deployment: dict, address: str, path: str, channel: int, ends_at: str,
                             set_by: str, set_in: str, inventory_book_uuid: Any = None, inventory_channel: Any = None,
                             now: Optional[str] = None) -> dict:
    """Write the `seat_term` for a seat an invite just made: `set_seat_term` (preview, then apply with its own
    digest, so every check of the tool runs). It writes ONLY ITS OWN term and never changes one it did not write:

      * no term at the seat's leaf: `set` (`done`);
      * an open term this same invite set (`set_in` is `set_in`) that nothing has changed since (its last history
        entry is that set) and whose date is the same: `unchanged` (a re-run of the same join);
      * an ENDED term at the leaf (one `close_on_reseat` closed as `reseated` on this same join, or one that ended
        `expired`, `removed` or `retired` earlier): this join is re-making the seat, so the invite's end is the
        current intent: `set` a fresh term (the next version, `set_in` this invite);
      * anything else: LEFT AS IT IS, `{status: kept, reason}`: an OPEN term this invite did not write (a member's
        own, one the custodian extended or moved since), a CLEARED term, or a leaf that does not read as a term. The
        custodian's later word is never undone by a re-run, and a member's own term is never moved by an invite.

    NEVER raises. `{status: done|unchanged|kept|refused|failed, ends_at?, reason?}`."""
    try:
        from content import seat_terms as st  # noqa: PLC0415

        want = st._iso(st._ceil_second(st._utc(ends_at, "ends_at")))
        db, _root = _directory(ctx, deployment)
        _leaf, prev, present = _read_leaf(db, address, int(channel))
        if present and prev is None:
            return {"status": "kept", "reason": "the leaf at this seat's term path does not read as a seat term; "
                                                "left as it is"}
        if prev is not None and prev.get("status") != "ended":
            hist = list(prev.get("history") or ())
            ours = (prev.get("set_in") == set_in and hist and hist[-1].get("action") == "set"
                    and hist[-1].get("in") == set_in and prev.get("status") == "open")
            if ours and prev.get("ends_at") == want:
                return {"status": "unchanged", "ends_at": want}
            return {"status": "kept", "reason": "this seat already has a term this invite did not leave as it is "
                                                f"({prev.get('status')}, version {prev.get('version')}); it was not "
                                                "changed. Set, extend or clear it in the Seats view"}
        kw = dict(path=path, address=address, deployment=deployment, ends_at=ends_at, set_by=set_by,
                  set_in=set_in, now=now, inventory_book_uuid=inventory_book_uuid,
                  inventory_channel=inventory_channel)
        out = set_seat_term(ctx, action="set", apply=False, **kw)
        if out.get("status") != "planned":
            return {"status": "refused", "reason": out.get("reason")}
        out = set_seat_term(ctx, action="set", apply=True, plan_digest=out["plan_digest"], **kw)
        res = {"status": out.get("status"), "ends_at": (out.get("term") or {}).get("ends_at")}
        if out.get("reason"):
            res["reason"] = out["reason"]
        return res
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "reason": f"the term could not be set ({type(exc).__name__})"}


# ---- the read ----------------------------------------------------------------------------------------------------

LIST_STATUSES = ("open", "ended", "cleared", "all")


def _row(term: dict) -> dict:
    """What the sweep and the console need of one term: no `set_by` account, no history entries, nothing secret."""
    ended = term.get("ended")
    return {"address": term["address"], "channel": term["channel"], "path": term["namespace"],
            "namespace": term["namespace"], "tier": term["tier"], "ends_at": term["ends_at"],
            "version": term["version"], "status": term["status"],
            "notified": [str(n) for n in term.get("notified") or ()],
            "history_length": len(term.get("history") or ()),
            "ended": dict(ended) if isinstance(ended, dict) else None}


@tool("list_seat_terms")
def list_seat_terms(ctx: Any, *, deployment: dict, status: str = "open", due_before: Optional[str] = None) -> dict:
    """The seat terms in the directory book, read at its current anchored root. A READ: it signs nothing.

    `status`: `open` (the default), `ended`, `cleared` or `all`. `due_before` (a UTC instant with a timezone): only
    terms whose `ends_at` is at or before it. A leaf that does not read as a term at its own path is skipped.

    Emits `{tool, status: done, filter, terms: [{address, channel, path, namespace, tier, ends_at, version, status,
    notified, history_length, ended}], count, anchored_root}`, in path order, or `{tool, status: refused|failed,
    filter, reason}` with NO `terms` and NO `count`: a read that did not happen never looks like an empty one (a
    caller that checks only for a `terms` list must not take a failed read for a clean sweep)."""
    from content import seat_terms as st  # noqa: PLC0415

    name = "list_seat_terms"
    flt = {"status": status, "due_before": due_before}
    base = {"tool": name, "filter": flt}
    if status not in LIST_STATUSES:
        return {**base, "status": "refused", "reason": f"status must be one of {list(LIST_STATUSES)}"}
    cut = None
    if due_before is not None:
        cut = _instant(due_before)
        if cut is None:
            return {**base, "status": "refused", "reason": "due_before must be an instant with a timezone"}
        flt["due_before"] = _z(cut)
    try:
        db, root = _directory(ctx, deployment)
        terms = st.read_terms(db)
    except Exception as exc:  # noqa: BLE001
        return {**base, "status": "failed", "reason": f"the directory could not be read ({type(exc).__name__})"}
    rows = []
    for term in terms:
        if status != "all" and term["status"] != status:
            continue
        if cut is not None:
            end = _instant(term.get("ends_at"))
            if end is None or end > cut:
                continue
        rows.append(_row(term))
    return {**base, "status": "done", "terms": rows, "count": len(rows), "anchored_root": root or None}


__all__ = ["set_seat_term", "expire_seat", "list_seat_terms", "ACTIONS", "LIST_STATUSES", "invite_term_refusal",
           "set_term_for_invite_seat"]
