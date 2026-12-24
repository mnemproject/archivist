"""`seat_custodian_on_books` — which EXISTING book channels lack the custodian as an actant, and (with `apply=true`)
seating the custodian on the ones the owner read.

Why it exists. The node's push-watcher served a channel to the index only when the deployment's custodian was an
ACTANT on it (every watcher), and — only on a watcher at or after #1460 — also when it was the channel's data
custodian. `create_book` seated only the requester until #1607, so a book made into a namespace was anchored on
chain and then never reached the index (seen on a live tenant, 2026-12-21). #1607 seats the custodian on every
book made from then on. THIS tool answers the other half: which books made before that are still unseated.

The DRY RUN (the default) writes NOTHING and signs NOTHING. It reads the ledger's active book registrations and the chain's actants and
reports, per channel, one of:
  * `already_seated`  — the custodian is an actant (counted, not listed);
  * a CANDIDATE       — the custodian is not an actant, and this hand holds the key of the channel's configurator
                        (the one address the pallet lets add an actant), so a seat could be signed;
  * `skipped`         — with the reason: a namespace channel (runtime 108 refuses a standing custodian seat there
                        on purpose — by the ledger's namespace registrations, by a book record whose role is
                        `namespace`, or by the CHAIN's own `is_namespace`), a POOLED registration (a pooled channel
                        must stay seat-free until claimed), a retired registration, a channel with more than one
                        ACTIVE registration (an ambiguous ledger, skipped whole), a configurator this hand does not hold (a PARKED sudo key counts as
                        not held: it cannot sign), or one that could not be read;
  * `no_writer`       — the channel has NO actant at all: possibly a `release_channel` that stopped half way, which a
                        seat would wrongly mark as claimed. Never a candidate;
  * `unreadable`      — the chain's actants for the channel could not be read. Named, never silently empty.
A DOUBT IS NEVER A CANDIDATE: an unreadable configurator, or a namespace question the chain cannot answer, is
skipped, not planned. Each candidate also says whether the custodian is ALREADY the channel's data custodian (a
watcher at or after #1460 then serves it without any seat) and whether it is a LISTENER there (read-only on
purpose?), so the owner weighs the added write authority per channel.

The answer carries a `plan_digest` over the candidate list (each with its configurator) and the ledger it was read from.

APPLY (`apply=true`) seats the custodian on candidate channels, and ONLY on the plan the owner read:
  * it needs the `plan_digest` of that list and re-reads the plan itself; a digest that no longer matches is a
    refusal that writes nothing (the ledger or the chain moved since the list was read);
  * `channels` (optional) narrows the apply to some of the candidates; a channel that is not a candidate is a
    refusal, never a guess, and an empty list is a refusal;
  * every signing key is checked BEFORE the first write: the key must be the channel's own configurator (the one
    address the pallet lets add an actant) and must be able to sign (a parking signer cannot) — one that fails
    refuses the whole apply with nothing written;
  * the seats are written one channel at a time, each read back from the chain. The FIRST failure (a refused add, an
    add that does not show on read-back) stops the run: that channel is named, the rest are `not_attempted`, and what
    was seated stays seated. A channel the custodian already holds by the time its turn comes is left as found.
It never touches a namespace, a pooled or retired channel, a SEALED subtree (the chain does not refuse a seat there —
the seal is honoured off chain — so the tool does: seating inside a seal is a human decision) or any channel the plan
skipped. The chain's word on namespace and sealed is asked AGAIN right before each write, and a change stops the run.
The run also stops starting seats after a time budget, so a slow chain reports what it did rather than timing out
silent. `seated_after_error` means an error was raised but the seat IS on chain; `unknown` means it could not be
re-read: run the dry run to see."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any, Optional

from ..registry import tool
from .reads import _ledger, _ns_channel, _raw, _routed


log = logging.getLogger(__name__)
KIND = "seat_custodian_on_books"
_clock = time.monotonic
_BUDGET_S = 400.0          # stop STARTING seats after this long: a request that outruns Cloud Run's timeout reports nothing


def _digest(custodian: str, stamp: Any, candidates: list) -> str:
    body = json.dumps({"custodian": custodian, "ledger": stamp,
                       "seats": sorted([c["channel_id"], c["book_uuid"], c["configurator"], c.get("data_custodian"),
                                        c.get("custodian_is_listener")] for c in candidates)},
                      sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _why(exc: Exception) -> str:
    return f"{type(exc).__name__}: {str(exc)[:120]}"


def _channel_id(value: Any) -> Optional[int]:
    """A channel id the owner NAMED: an int (never a bool) or plain ASCII digits. `" 12\\n"`, `"1_2"`, `12.0` and
    non-ASCII digits are refused, not normalised — the owner picks from the list they read, exactly."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _sealed_reason(mb: Any, cid: int) -> Optional[str]:
    """Why this channel's subtree is sealed — or cannot be shown not to be — else None. Runtime 108 does NOT refuse a
    seat on a sealed subtree (the seal is honoured off chain, by seating), so the refusal is ours: seating a writer
    there is a human decision (governance.py's namespace seat says the same). A doubt is a skip."""
    try:
        if mb.is_sealed(cid):
            return "the channel is sealed (seating on a sealed subtree is a human decision)"
        sealed_up = [a for a in mb.namespace_ancestors(cid) if mb.is_sealed(a)]
    except Exception as exc:  # noqa: BLE001 — includes a client with no such read: unverifiable, not planned
        return f"whether the channel sits under a sealed namespace could not be read ({_why(exc)})"
    if sealed_up:
        return f"the channel sits under sealed namespace ch{sealed_up[0]} (seating there is a human decision)"
    return None


def _gate(mb: Any, cid: int) -> Optional[str]:
    """The chain's CURRENT word, asked again right before a write: not a namespace, not sealed. None = clear."""
    try:
        if mb.is_namespace(cid):
            return "the channel is now a namespace on chain (a standing custodian seat is refused there)"
    except Exception as exc:  # noqa: BLE001
        return f"whether the channel is a namespace could not be read ({_why(exc)})"
    return _sealed_reason(mb, cid)


def _plan(ctx: Any, *, inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None) -> dict:
    """The dry-run report (shared by the dry run and the apply): the active book channels the custodian is not yet an
    actant on, and which of them this hand could seat.

    Emits `{"tool", "mode": "dry_run", "ledger", "custodian", "candidates": [{"book_uuid", "channel_id", "purpose",
    "project_id", "namespace_channel", "configurator", "data_custodian", "custodian_is_listener"}], "already_seated": n,
    "no_writer": [...], "skipped": [{"book_uuid",
    "channel_id", "reason"}], "unreadable": [{"book_uuid", "channel_id", "reason"}], "plan_digest"}`, candidates
    by channel. A ledger or chain that cannot be read is a routed refusal, never an empty answer."""
    from .governance import _channel_configurator, _namespace_channels, _signer_address  # noqa: PLC0415 — lazy

    kind = KIND
    stack, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                        inventory_channel=inventory_channel)
    if routed:
        return routed
    custodian = _signer_address(ctx.signer)
    if not isinstance(custodian, str) or not custodian:
        return _routed(kind, "this hand's signer has no address, so the custodian to seat cannot be named")
    mb = getattr(_raw(ctx), "mnembook", None)
    if mb is None:
        return _routed(kind, "no chain client — the chain's seats cannot be read")
    try:
        namespaces = {c for c in (_ns_channel(x) for x in _namespace_channels(inv)) if c is not None}
    except Exception as exc:  # noqa: BLE001 — a failed read must not let a namespace be planned
        return _routed(kind, f"the ledger's namespace registrations could not be read ({type(exc).__name__}: {exc})")
    try:
        registrations = list(inv.list_book_registrations())
    except Exception as exc:  # noqa: BLE001
        return _routed(kind, f"the ledger's book registrations could not be read ({type(exc).__name__}: {exc})")

    candidates, skipped, unreadable, no_writer, already = [], [], [], [], 0
    # Group the ACTIVE registrations by channel BEFORE judging any: a channel registered twice is an ambiguous
    # ledger (`create_namespace`'s own book record beside an ordinary one, or a stray) — it is skipped whole, and any
    # channel that carries a `role=namespace` record is a namespace whatever its other records say.
    live = [(r, _ns_channel(r.get("channel_id"))) for r in registrations if r.get("status", "active") == "active"]
    per_channel: dict = {}
    for r, c in live:
        if c is not None and c > 0:
            per_channel.setdefault(c, []).append(r.get("book_uuid"))
    namespaces |= {c for r, c in live if c is not None and r.get("role") == "namespace"}
    for reg in sorted(registrations, key=lambda r: (_ns_channel(r.get("channel_id")) or 0, str(r.get("book_uuid")))):
        book, cid = reg.get("book_uuid"), _ns_channel(reg.get("channel_id"))
        row = {"book_uuid": book, "channel_id": cid}
        status = reg.get("status", "active")
        if status != "active":
            skipped.append({**row, "reason": f"the registration is {status}"})
            continue
        if cid is None or cid <= 0:
            skipped.append({**row, "reason": f"the registration names no channel ({reg.get('channel_id')!r})"})
            continue
        if cid in namespaces:
            skipped.append({**row, "reason": "a namespace channel (a standing custodian seat is refused there)"})
            continue
        if len(per_channel.get(cid, ())) > 1:
            skipped.append({**row, "reason": f"the channel has {len(per_channel[cid])} active registrations "
                                             f"({', '.join(map(str, per_channel[cid]))}) — ambiguous, reconcile the ledger first"})
            continue
        try:                                 # the CHAIN's word on whether this is a namespace; a doubt is a skip
            is_ns = mb.is_namespace(cid)
        except Exception as exc:  # noqa: BLE001 — includes a client with no such read: unverifiable, not planned
            skipped.append({**row, "reason": f"whether the channel is a namespace could not be read ({_why(exc)})"})
            continue
        if is_ns:
            skipped.append({**row, "reason": "a namespace channel on chain (a standing custodian seat is refused there)"})
            continue
        sealed = _sealed_reason(mb, cid)
        if sealed:
            skipped.append({**row, "reason": sealed})
            continue
        try:
            actants = list(mb.channel_actants(cid))
        except Exception as exc:  # noqa: BLE001 — one channel unreadable never empties the report
            unreadable.append({**row, "reason": f"the channel's actants could not be read ({_why(exc)})"})
            continue
        if custodian in actants:
            already += 1
            continue
        if not actants:
            no_writer.append({**row, "reason": "no actant at all — a release_channel that stopped half way, writers removed on purpose, "
                                                 "or a channel the chain has no row for; none of them is planned"})
            continue
        conf = _channel_configurator(mb, cid)
        if not conf:
            skipped.append({**row, "reason": "the channel's configurator could not be read (a doubt is never planned)"})
            continue
        if conf != custodian:
            held = ctx.signer_for(conf) if hasattr(ctx, "signer_for") else None
            if held is None:
                skipped.append({**row, "reason": f"configured by {conf}, a key this hand does not hold"})
                continue
            if callable(getattr(held, "park", None)):        # a parking signer carries the address, cannot sign
                skipped.append({**row, "reason": f"configured by {conf}, whose key this hand holds only as a parked "
                                                 f"sudo key (it cannot sign a seat)"})
                continue
        info = {}
        for name, probe in (("data_custodian", lambda: mb.channel_custodian_of(cid) == custodian),
                            ("custodian_is_listener", lambda: custodian in mb.channel_listeners(cid))):
            try:
                info[name] = bool(probe())
            except Exception:  # noqa: BLE001 — extra context only; unknown is None, never a reason to hide the row
                info[name] = None
        candidates.append({**row, "purpose": reg.get("purpose"), "project_id": reg.get("project_id"),
                           "namespace_channel": _ns_channel(reg.get("namespace_channel")), "configurator": conf, **info})
    return {"tool": kind, "mode": "dry_run", "ledger": stamp, "custodian": custodian, "candidates": candidates,
            "already_seated": already, "no_writer": no_writer, "skipped": skipped, "unreadable": unreadable,
            "plan_digest": _digest(custodian, stamp, candidates)}


def _refuse(reason: str) -> dict:
    return _routed(KIND, reason)


@tool(KIND)
def seat_custodian_on_books(ctx: Any, *, inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                            apply: bool = False, plan_digest: Any = None, channels: Any = None) -> dict:
    """The active book channels the custodian is not yet an actant on (a DRY RUN), or — with `apply=true` and the
    `plan_digest` of a list the owner read — seat the custodian on them.

    Dry run: see `_plan`. Apply: `{"tool", "mode": "apply", "ledger", "custodian", "plan_digest", "results": [{"channel_id",
    "book_uuid", "status": "seated"|"seated_after_error"|"already_seated"|"refused"|"failed"|"unverified"|"unknown"|"not_attempted",
    "reason"?}], "seated": n,
    "stopped": bool}`. Any refusal (digest moved, a channel that is not a candidate, a key that cannot sign) is a routed
    answer with nothing written."""
    if apply is not True and apply is not False:
        raise ValueError("apply must be true or false")
    if not apply:
        if plan_digest is not None or channels is not None:
            raise ValueError("plan_digest and channels are only for apply=true; a dry run takes neither")
        return _plan(ctx, inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel)

    from .governance import _configurator_signer, _signer_address  # noqa: PLC0415 — lazy

    start = _clock()                         # the budget covers the plan's own reads too (a slow chain slows both)
    if not isinstance(plan_digest, str) or not plan_digest.strip():
        return _refuse("apply needs the plan_digest of the dry-run list you read — run the dry run first")
    plan = _plan(ctx, inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel)
    if plan.get("status") == "routed":
        return plan
    if plan_digest.strip() != plan["plan_digest"]:
        return _refuse(f"the plan moved since you read it (digest {plan['plan_digest']} now, you gave "
                       f"{plan_digest.strip()}) — run the dry run again and read the new list")
    candidates = {c["channel_id"]: c for c in plan["candidates"]}
    if channels is None:
        chosen = sorted(candidates)
    else:
        if not isinstance(channels, (list, tuple)) or not channels:
            return _refuse("channels must be a non-empty list of candidate channel ids (omit it to seat them all)")
        norm = [_channel_id(c) for c in channels]
        bad = sorted({str(c) for c, n in zip(channels, norm) if n is None or n not in candidates})
        if bad:
            return _refuse(f"not candidates in this plan, so never seated: {', '.join(bad)}")
        chosen = sorted(set(norm))
    if not chosen:
        return _refuse("the plan has no candidates — there is nothing to seat")

    mb = getattr(_raw(ctx), "mnembook", None)
    custodian = plan["custodian"]
    signers: dict = {}
    for cid in chosen:                       # EVERY key checked before the first write
        signer = _configurator_signer(ctx, mb, cid)
        if signer is None:
            return _refuse(f"channel {cid}: this hand holds no key for its configurator, so nothing is seated")
        if callable(getattr(signer, "park", None)):
            return _refuse(f"channel {cid}: this hand parks its signatures instead of signing, so nothing is seated")
        if _signer_address(signer) != candidates[cid]["configurator"]:
            return _refuse(f"channel {cid}: the key held is not the channel's configurator "
                           f"{candidates[cid]['configurator']}, so nothing is seated")
        signers[cid] = signer

    results, seated, stopped = [], 0, False
    log.info("seat_custodian_on_books apply start: digest=%s channels=%s", plan["plan_digest"], chosen)
    for cid in chosen:
        row = {"channel_id": cid, "book_uuid": candidates[cid]["book_uuid"]}
        if stopped:
            results.append({**row, "status": "not_attempted",
                            "reason": "the run stopped (an earlier channel did not seat cleanly, or the time budget ran out)"})
            continue
        if _clock() - start > _BUDGET_S:
            results.append({**row, "status": "not_attempted", "reason": "the time budget ran out before this channel"})
            stopped = True
            continue
        written = False
        try:
            blocked = _gate(mb, cid)
            if blocked:
                results.append({**row, "status": "refused", "reason": blocked})
                stopped = True
                continue
            if custodian in list(mb.channel_actants(cid)):       # seated since the plan was read: left as found
                results.append({**row, "status": "already_seated"})
                continue
            written = True
            mb.add_actant(cid, custodian, signer=signers[cid])
            if custodian not in list(mb.channel_actants(cid)):
                results.append({**row, "status": "unverified",
                                "reason": "the add returned but the custodian is not an actant on read-back"})
                stopped = True
                continue
        except Exception as exc:  # noqa: BLE001 — a refused or failed add is the stop signal, named verbatim
            stopped = True
            if not written:                    # nothing was sent: the failure is a read before the write
                results.append({**row, "status": "failed", "reason": _why(exc)})
                continue
            try:                               # the add may have LANDED before the error: look, never assume
                landed = custodian in list(mb.channel_actants(cid))
            except Exception:  # noqa: BLE001
                results.append({**row, "status": "unknown", "reason": f"{_why(exc)}; the seat could not be re-read — "
                                                                      f"run the dry run to see where it stands"})
                continue
            if landed:
                seated += 1
                results.append({**row, "status": "seated_after_error", "reason": _why(exc)})
            else:
                results.append({**row, "status": "failed", "reason": _why(exc)})
            continue
        seated += 1
        results.append({**row, "status": "seated"})
    log.info("seat_custodian_on_books apply end: digest=%s seated=%d stopped=%s results=%s", plan["plan_digest"], seated,
             stopped, [(r["channel_id"], r["status"]) for r in results])
    return {"tool": KIND, "mode": "apply", "ledger": plan["ledger"], "custodian": custodian,
            "plan_digest": plan["plan_digest"], "results": results, "seated": seated, "stopped": stopped}
