"""`file_shelf_records` — file a chain's tap SHELF RECORDS into the custodian's ch1 inventory book.

The governed half of `physical.shelf_filing` (read its docstring first). An operator who tapped the chain
sealed one bundle (series + volumes + taps) in their OWN principal book and filed a pointer-only request; the
custodian approved it in the console; this tool files the records at their keyed paths and anchors once.

WHAT IS TRUSTED, AND WHERE IT COMES FROM:
- the request is RE-READ live from the request book (`read_live_leaf`), and must still say exactly what the
  custodian approved (target and params equal the approved copy): a leaf rewritten after the click is refused;
- the requester's principal book is resolved FROM THE CHAIN (`PrincipalChannelOf` → the channel's book), never
  from the request, so a requester cannot point the custodian at a book of their choosing;
- the bundle must hash to the approved `bundle_sha256` and hold exactly the approved paths, each record being
  the one its path names, of THIS chain (its series' `chain_genesis` is the chain's own);
- the inventory book's coordinates come from the console session's own configuration
  (`principal_book` / `principal_channel`, the same ch1 coords `attach_apex` writes into).

NOTHING ABOUT THE DISKS REACHES THE PUBLIC LEAF. Every record is filed (pending, not anchored) and so
validated against ch1's types BEFORE the leaf is touched; a record that does not validate routes with its path
and the error's type only — a schema message quotes the offending value (a serial, a size), so it never goes on
the leaf. The settled result carries paths and counts; any detail goes to `chain_detail`, which only the
private ChainAction keeps.

ONE ANCHOR, PINNED. Type definitions, the shelf's location record and every shelf record are filed into one
batch and anchored against the root read when the book was opened (`_pinned_anchor`), so a writer that lands in
between makes this fail cleanly instead of being overwritten. A tap record never changes; a series or volume
record may be replaced only by a newer version of itself (`shelf_filing.IDENTITY_FIELDS`).

NOT A RETRYABLE WRITE. A re-run after a lost response finds the leaf settled and routes; the console's
performer therefore never retries it (it is not in the toolbox client's superseding-write set).
"""
from __future__ import annotations

import json
from typing import Any, Optional

from ..registry import tool
from .onboarding import ConcurrentChange, _anchored_root, _now_iso, _open_loaded, _pinned_anchor, anchor_failure

KIND = "file_shelf_records"


class _Unreadable(Exception):
    """A filed path whose record cannot be read back (it cannot be compared, so it is never overwritten)."""


def file_shelf_records(ctx: Any, *, request: dict, request_book: str, request_channel: Any,
                       principal_book: str, principal_channel: Any,
                       committed_at: Optional[str] = None) -> dict:
    """Fulfil ONE APPROVED `file_shelf_records`. Returns `{tool, status, uuid, …}`; `status` is `done`,
    `failed` (the leaf is settled failed, nothing landed) or `routed` (refused before anything was written, the
    leaf untouched)."""
    from content import tapping   # noqa: PLC0415 — lazy, as every archivist import here
    from physical import shelf_filing as sf  # noqa: PLC0415

    from .governance import GRANT_APPROVED_STATUS, _settle_leaf, read_live_leaf  # noqa: PLC0415

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": KIND, "status": "routed", "reason": reason, **extra}

    stack, book, live, gate_error = read_live_leaf(
        ctx, tool=KIND, request=request, request_book=request_book, request_channel=request_channel,
        kind=KIND, needs_book_because="shelf records filed by a request nobody can settle are records nobody "
                                      "can audit",
        wrong_kind_because="this tool files a chain's disk records into the custodian's inventory, and nothing "
                           "else")
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]
    now = committed_at or _now_iso()
    params = dict(live.get("params") or {})
    requester = live.get("requester")
    if params != dict(request.get("params") or {}) or live.get("target") != request.get("target"):
        return routed("the request in the book no longer says what was approved — nothing was written; approve "
                      "it again if it is still wanted", uuid=uuid)
    try:
        sf.validate_params(params, live.get("target"))
    except ValueError as exc:
        return routed(f"the live leaf is not a well-formed {KIND}: {exc}", uuid=uuid)
    try:
        ch1 = int(principal_channel)
    except (TypeError, ValueError):
        ch1 = 0
    if not principal_book or ch1 <= 0:
        return routed("this console has no ch1 inventory book configured — nothing was written", uuid=uuid)
    if str(principal_book) == str(request_book):
        return routed("the inventory book and the request book are configured as the same book — nothing was "
                      "written", uuid=uuid)
    sid = params["series_id"]

    # The inventory book first: its chain client resolves the requester's principal book.
    try:
        inv = _open_loaded(stack, principal_book, ch1)
        inv_root = _anchored_root(inv)
        mb = inv.archiver.mnembook
        genesis = mb.genesis_hash()
        pb_channel = mb.principal_channel_of(requester) if requester else None
        pb_book = mb.book_uuid_of(pb_channel) if pb_channel else None
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not open the inventory book ({type(exc).__name__}) — nothing was written", uuid=uuid)
    if not pb_book:
        return routed(f"{requester} has no principal book on chain to read the bundle from — nothing was "
                      f"written", uuid=uuid)
    if str(pb_book) in (str(principal_book), str(request_book)):
        return routed("the requester's principal book is the inventory or the request book; a bundle is read "
                      "only from an operator's own principal book — nothing was written", uuid=uuid)
    try:
        pb = _open_loaded(stack, pb_book, int(pb_channel))
        path = sf.bundle_path(sid)
        raw = pb.retrieve(path) if pb.has_path(path) else None
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read the bundle from the requester's principal book ({type(exc).__name__}) — "
                      f"nothing was written", uuid=uuid)
    if raw is None:
        return routed(f"no bundle at {sf.bundle_path(sid)} in the requester's principal book — nothing was "
                      f"written", uuid=uuid)
    try:
        records = sf.read_bundle(raw, params)["records"]
    except ValueError as exc:
        return routed(f"{exc} — nothing was written", uuid=uuid)

    # The series: from the bundle when it rides along, else the one already filed. It must be THIS chain's.
    series_path = tapping.series_path(sid)
    try:
        series = records.get(series_path) or _read(inv, series_path)
    except _Unreadable:
        return routed(f"{series_path} is filed but cannot be read back — nothing was written", uuid=uuid)
    if series is None:
        return routed(f"series {sid} is neither in this request nor already filed — file its series record "
                      f"first; nothing was written", uuid=uuid)
    if not isinstance(series.get("site"), str) or series.get("chain_genesis") != genesis:
        return routed(f"series {sid} is not a series of this chain (its chain_genesis is not this chain's), or "
                      f"names no site — nothing was written", uuid=uuid)
    wanted = dict(records)
    shelf_path = tapping.shelf_path(sid)
    if not inv.has_path(shelf_path):
        wanted[shelf_path] = sf.shelf_location(sid, site=series["site"], chain_genesis=genesis)

    try:
        existing = {p: _read(inv, p) for p in wanted if inv.has_path(p)}
    except _Unreadable as exc:
        return routed(f"{exc} is filed but cannot be read back, so it cannot be compared — nothing was written",
                      uuid=uuid)
    to_file, unchanged, replaced, refused = sf.plan_filing(wanted, existing, sid)
    if refused:
        return routed("refused: " + "; ".join(f"{p}: {why}" for p, why in sorted(refused.items()))
                      + " — nothing was written", uuid=uuid)

    base = {"tool": KIND, "uuid": uuid, "series_id": sid}
    if not to_file:
        result = {"series_id": sid, "outcome": "already filed", "filed": [], "unchanged": unchanged}
        settled = _settle_leaf(book, uuid, created_at, "done", ctx.signer, now, result, expect_status=live.get("status"))
        out = {**base, "status": "done", "result": result, "reason": "every record was already filed"}
        if settled is not None:
            out["leaf_unsettled"] = settled
        return out

    # File every record (pending, NOT anchored) before the leaf is touched: this is where each record meets
    # ch1's types, and a record that does not validate routes with nothing landed.
    for doc in tapping.TYPE_DOCS:
        try:
            inv.define_type(doc, signer=ctx.signer)          # register-or-upgrade; a no-op when current
        except Exception as exc:  # noqa: BLE001
            return routed(f"could not define the {doc.get('name')} type in the inventory book "
                          f"({type(exc).__name__}) — nothing was written", uuid=uuid)
    for p in to_file:
        try:
            inv.file_record(json.loads(json.dumps(wanted[p])), p, signer=ctx.signer)
        except Exception as exc:  # noqa: BLE001 — the message may quote a value; only its type is reported
            return routed(f"{p} does not file into the inventory book ({type(exc).__name__}) — nothing was "
                          f"written", uuid=uuid, chain_detail=str(exc)[:500])

    try:
        book.update_request_status(uuid, GRANT_APPROVED_STATUS, created_at=created_at, signer=ctx.signer,
                                   committed_at=now, result=None, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not record the approval on request {uuid!r} ({type(exc).__name__}) — nothing was "
                      f"written", uuid=uuid)
    try:
        _pinned_anchor(inv, inv_root, signer=ctx.signer, now=now)
    except ConcurrentChange:
        return _failed(book, base, uuid, created_at, ctx.signer, now, sid,
                       "the inventory book changed while this was being filed; nothing of it landed — re-drive")
    except Exception as exc:  # noqa: BLE001
        return _failed(book, base, uuid, created_at, ctx.signer, now, sid,
                       anchor_failure(exc, f"the inventory anchor failed ({type(exc).__name__})"),
                       detail=str(exc)[:500])

    # The PUBLIC leaf's result: paths and counts only — never a serial, a site or a book.
    result = {"series_id": sid, "outcome": "filed", "filed": to_file, "replaced": replaced,
              "unchanged": unchanged}
    settled = _settle_leaf(book, uuid, created_at, "done", ctx.signer, now, result, expect_status="in_progress")
    out = {**base, "status": "done", "result": result, "root": _anchored_root(inv),
           "reason": f"filed {len(to_file)} record(s) of {sid} into the inventory book"
                     + (f" ({len(replaced)} replacing an earlier version)" if replaced else "")}
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out


def _read(db: Any, path: str) -> Optional[dict]:
    """The record at `path`, or None when nothing is filed there. A path that is filed but cannot be read back
    raises `_Unreadable`: it can never be taken for absent and overwritten."""
    if not db.has_path(path):
        return None
    try:
        doc = json.loads(db.retrieve(path))
    except Exception:  # noqa: BLE001
        raise _Unreadable(path) from None
    if not isinstance(doc, dict):
        raise _Unreadable(path)
    return doc


def _failed(book: Any, base: dict, uuid: str, created_at: str, signer: Any, now: str, sid: str,
            reason: str, detail: Optional[str] = None) -> dict:
    from .governance import _settle_leaf  # noqa: PLC0415
    result = {"series_id": sid, "outcome": "failed", "reason": reason}
    settled = _settle_leaf(book, uuid, created_at, "failed", signer, now, result, expect_status="in_progress")
    out = {**base, "status": "failed", "result": result, "reason": reason}
    if detail:
        out["chain_detail"] = detail
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out


@tool(KIND)
def _file_shelf_records_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `dispatch("file_shelf_records", ctx, body)` routes here."""
    return file_shelf_records(ctx, **params)
