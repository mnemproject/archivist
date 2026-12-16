"""Device-ingest endpoints (the phone/desktop upload surface) — publish-first over HTTP, for ANY book.

The GENERIC surface (the timeline is one book type, not a mandatory
write surface):

    POST /books/{book}/ingest            a SIGNED envelope (items base64-inline, a `filer` naming the
                                         drain-time write strategy) → 202 + ticket; the deployment's
                                         drain worker files it asynchronously (`content.inbox`).
    GET  /books/{book}/ingest/{ticket}   the device's poll (pending → done + path / failed + error).

    POST /timeline/{book}/posts          the original timeline-shaped wrapper (kept verbatim for the
    GET  /timeline/{book}/posts/{ticket} iOS client) — same spool, `filer="timeline"`.

Auth is the R3 device-key model, WRITE-side: the request carries a `RequestToken` + `Delegation`
(same wire shapes as `/authorize-request`), verified by an injected `authorize_upload(token,
delegation) -> bool` (the runtime binds `content.reqauth.authorize_write` to the channel's on-chain
ACTANT set — writes gate on actants; the gateway's byte push gates only on a listener capability,
which is why THIS is the blessed remote write ingress). The token's `kuri` field MUST be the blake3
kuri of the canonical JSON of the payload — generic: `{"filer": …, "params": …, "items": …}`;
timeline wrapper: `{"post": …, "photos": …}` — so the signature is bound to the exact content being
submitted and a token can't be replayed onto different bytes. The spool only ever holds what an
actant signed. The `filer` vocabulary is checked here at the edge (fast 400) AND re-checked at
drain (the x:enum lesson — the wall is at the decision).
"""
from __future__ import annotations

import base64
import binascii
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .app import DelegationModel, TokenModel


class PhotoModel(BaseModel):
    b64: str                       # the photo bytes, base64 (stills are small; streaming can come later)
    mime_type: str
    label: Optional[str] = None
    alt: Optional[str] = None


class PostModel(BaseModel):
    posted_at: Optional[str] = None   # the USER'S chosen time (defaults server-side to capture time)
    caption: Optional[str] = None
    policy: Optional[str] = None      # per-post MP override; None = the timeline manifest's default


class TimelinePostRequest(BaseModel):
    token: TokenModel
    delegation: DelegationModel
    post: PostModel
    photos: List[PhotoModel]


class ItemModel(BaseModel):
    b64: str                       # the item bytes, base64
    mime_type: str
    path: Optional[str] = None     # destination path (REQUIRED by the default filer, per item)
    label: Optional[str] = None
    alt: Optional[str] = None


class ApiKeyModel(BaseModel):
    key_id: str                       # the participant's public lookup handle
    secret: str                       # the API secret (verified against the book's key_hash)


class IngestRequest(BaseModel):
    # Two auth lanes. Substrate (default): a signed R3 `token` + `delegation` (bound to the channel's
    # ACTANT set) — any filer. Book-level API (opt-in): an `api_key` instead — DEPOSIT-ONLY, mail-only
    # (the write-only wall in submit_ingest). Exactly one lane must be present.
    token: Optional[TokenModel] = None
    delegation: Optional[DelegationModel] = None
    api_key: Optional[ApiKeyModel] = None
    filer: str = "default"            # drain-time write strategy (content.inbox.FILERS)
    params: Dict[str, Any] = {}       # filer-specific envelope fields
    items: List[ItemModel]


def payload_kuri(post: dict, photos: list) -> str:
    """The content-binding digest for the TIMELINE wrapper: blake3 over the canonical JSON of exactly
    what is being posted. Recomputed server-side; a mismatch is a 403."""
    return _kuri({"post": post, "photos": photos})


def ingest_payload_kuri(filer: str, params: dict, items: list) -> str:
    """The content-binding digest for the GENERIC surface — over `{"filer", "params", "items"}`."""
    return _kuri({"filer": filer, "params": params, "items": items})


def _kuri(payload: dict) -> str:
    from content.store import blake3_kuri
    from content.tree import canonical_json
    return blake3_kuri(canonical_json(payload).encode("utf-8"))


def _decode_items(wire_items: list) -> list:
    """base64 → bytes for every item, 400 on bad encoding; refs (mime/path/label/alt) ride along."""
    items = []
    for w in wire_items:
        try:
            data = base64.b64decode(w["b64"], validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=400, detail="invalid item encoding") from None
        items.append({"data": data, **{k: v for k, v in w.items() if k != "b64" and v is not None}})
    return items


def add_upload_routes(app: FastAPI, spool: Any, authorize_upload: Any,
                      authorize_api_deposit: Any = None,
                      routing_check: Any = None, metrics: Any = None) -> None:
    """Mount the ingest surface. `spool` is a `content.inbox.Spool`; `authorize_upload(token,
    delegation) -> bool` is the injected substrate write-auth verdict (bound to the channel's ACTANT
    set). `authorize_api_deposit(book_uuid, key_id, secret) -> participant_id | None` (optional) is the
    book-level API lane's verdict — when None, the API lane is unavailable and only substrate writes
    are accepted. `routing_check(book_uuid)` (optional) is the app's routing pre-gate — gates NEW
    submissions only (a misdirected ingest would spool on a node whose drain doesn't own the channel);
    ticket polls stay ungated (a ticket lives with the node that accepted its envelope). `metrics`
    (optional, Stage 3) counts each ingest as a `write` verdict (202 ok / 403 deny) — the 421 pre-gate
    raises before any count, exactly as in app.py."""

    def _record_write(book_uuid: str, ok: bool) -> None:
        if metrics is not None:
            metrics.record(book_uuid, "write", ok)

    def _authorize(token_model: Any, delegation_model: Any, book_uuid: str, expected_kuri: str) -> str:
        """The shared gate: the signature must be over THIS book and THIS content (checked before
        any crypto), then the R3 write verdict. Uniform 403, no leak of why. Returns the PROVEN
        chain address (the delegation's) — stamped on the spooled envelope as `by`, so a filer that
        binds content to its author (e.g. `request`) enforces against what the edge verified."""
        from content.reqauth import Delegation, RequestToken  # lazy: content is a sibling service
        token = RequestToken(**token_model.model_dump())
        delegation = Delegation(**delegation_model.model_dump())
        if token.book != book_uuid or token.kuri != expected_kuri:
            raise HTTPException(status_code=403, detail="not authorized")
        if not authorize_upload(token, delegation):
            raise HTTPException(status_code=403, detail="not authorized")
        return delegation.address

    # --- the generic surface (any book, any registered filer) -----------------------------------

    def _authorize_api(book_uuid: str, api_key: Any, filer: str) -> str:
        """The book-level API lane: WRITE-ONLY, restricted to the closed `API_FILER_SCOPES` map — a key may
        write ONLY the filer its scope authorizes (`deposit`→`mail`, `stream`→`stream`) and NOTHING else
        (never a read, which lives on separate GET routes that never accept an api_key) — so the chain stays
        the sole source of truth for read access. The key must carry the scope THIS filer requires, so a
        mail key can't write a stream and vice-versa. Returns `api:<participant_id>` for the envelope `by`
        stamp. Uniform 403."""
        from content.api_participant import API_FILER_SCOPES  # lazy: content is a sibling service
        if authorize_api_deposit is None:                 # lane not wired for this deployment
            raise HTTPException(status_code=403, detail="not authorized")
        require_scope = API_FILER_SCOPES.get(filer)       # the write-only wall: only mapped write filers,
        if require_scope is None:                         # and each needs its own scope (re-affirmed by the filer)
            raise HTTPException(status_code=403, detail="not authorized")
        participant_id = authorize_api_deposit(book_uuid, api_key.key_id, api_key.secret, require_scope)
        if not participant_id:
            raise HTTPException(status_code=403, detail="not authorized")
        return f"api:{participant_id}"

    @app.post("/books/{book_uuid}/ingest", status_code=202)
    def submit_ingest(book_uuid: str, req: IngestRequest) -> dict:
        if routing_check is not None:
            routing_check(book_uuid)                  # 421 raises here → uncounted (not this index's)
        from content.inbox import FILERS  # lazy: content is a sibling service
        items_wire = [i.model_dump(exclude_none=True) for i in req.items]
        try:
            if req.api_key is not None:       # book-level API lane (deposit-only, mail-only)
                proven = _authorize_api(book_uuid, req.api_key, req.filer)
            elif req.token is not None and req.delegation is not None:   # substrate R3 lane (any filer)
                proven = _authorize(req.token, req.delegation, book_uuid,
                                    ingest_payload_kuri(req.filer, req.params, items_wire))
            else:
                raise HTTPException(status_code=403, detail="not authorized")   # no auth lane presented
        except HTTPException as exc:
            if exc.status_code == 403:                # the write verdict is the ok/deny axis we count
                _record_write(book_uuid, False)
            raise
        if req.filer not in FILERS:       # edge check (fast 400); the drain re-checks (the wall)
            raise HTTPException(status_code=400, detail="unknown filer")
        if not items_wire:
            raise HTTPException(status_code=400, detail="an envelope needs at least one item")
        ticket = spool.submit(_decode_items(items_wire), filer=req.filer, params=req.params,
                              book_uuid=book_uuid, authenticated=proven)
        _record_write(book_uuid, True)    # ok = 202 spooled (an authed-but-malformed 400 is not a write)
        return {"ticket": ticket, "status": "spooled"}

    @app.get("/books/{book_uuid}/ingest/{ticket}")
    def ingest_status(book_uuid: str, ticket: str) -> dict:
        return spool.status(ticket)

    # --- the timeline wrapper (the original iOS wire shape, verbatim) ---------------------------

    @app.post("/timeline/{book_uuid}/posts", status_code=202)
    def submit_post(book_uuid: str, req: TimelinePostRequest) -> dict:
        if routing_check is not None:
            routing_check(book_uuid)
        post = req.post.model_dump(exclude_none=True)
        photos_wire = [p.model_dump(exclude_none=True) for p in req.photos]
        proven = _authorize(req.token, req.delegation, book_uuid, payload_kuri(post, photos_wire))
        photos = _decode_items(photos_wire)
        if not photos:
            raise HTTPException(status_code=400, detail="a post needs at least one photo")
        ticket = spool.submit(photos, filer="timeline", params=post, book_uuid=book_uuid,
                              authenticated=proven)
        return {"ticket": ticket, "status": "spooled"}

    @app.get("/timeline/{book_uuid}/posts/{ticket}")
    def post_status(book_uuid: str, ticket: str) -> dict:
        return spool.status(ticket)
