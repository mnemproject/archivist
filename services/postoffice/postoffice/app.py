"""The postoffice inbound endpoint — the bearer-authenticated front door the Email Worker POSTs to.

The Cloudflare Email Worker (`workers/postoffice-inbound/`) receives each inbound message and POSTs the
fixed wire packet to `POST /inbound/{deployment}` with `Authorization: Bearer <capability>`:

  {"envelope_to", "envelope_from", "verdicts": {"spf","dkim","dmarc"}, "raw_mime": "<base64>", "received_at"}

REBUILD-DON'T-TRUST (mirroring `intake.app`): the endpoint decodes the raw MIME and parses it server-side
with the stdlib `email` package — it never trusts a client-shaped record. It derives an IDEMPOTENT uuid
(`uuid5` of the Message-ID), extracts the subject / From / To / text / html / Auto-Submitted, and SPOOLS a
packet JSON to durable storage. It writes NO book and does NO route lookup — the drain owns routing, so a
scale-to-zero instance never contends with the single principal-book writer.

Why the uuid is `uuid5(Message-ID)`: the provider retries on a 5xx, so the SAME message can arrive twice.
A deterministic uuid makes a re-POST land on the SAME spool key (idempotent) instead of duplicating.

The one privileged credential is the bearer capability token (the SAME mechanism as intake's custodian
endpoints — `hmac.compare_digest`). A compromise leaks spooled inbound mail; it holds no signing keys.

`POST /send/{deployment}` (organization build plan D3) is the AGENT lane into the SAME spool: no bearer token —
the send is authenticated by the sender's own chain signature (`postoffice.agent.verify_send`). Every refusal
(unsigned, wrong signature, outside the time window, wrong recipient, a replayed nonce) is answered BEFORE
anything is spooled. With no verifier wired (`send_verify=None`) every send is refused (503): fail closed.
"""
from __future__ import annotations

import base64
import email
import hashlib
import hmac
import os
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from typing import Optional
from uuid import UUID, uuid5

from fastapi import Body, FastAPI, Header, HTTPException, Request

from .store import Store

# Decoded-MIME size cap — reject an oversize message at the door (413) rather than spool it. 15 MiB matches
# the plan; attachments beyond this belong in a follow-on (attachment→media-store delivery).
_MAX_MIME = 15 * 1024 * 1024
# A fresh namespace for inbound-email uuids (distinct from mail's) — the uuid seed is the Message-ID.
_EMAIL_UUID_NAMESPACE = UUID("b7f3c2a1-9d4e-4f6a-8b2c-1e5d7a9c3f04")
# The header subset carried through to the sealed body (cheap human context, no infra leak).
_HEADERS_SUBSET = ("Date", "Subject", "From", "To", "Reply-To", "Message-ID")


def _first_part(msg: EmailMessage, subtype: str) -> Optional[str]:
    """The first `text/<subtype>` part's decoded string, or None. Walks multipart bodies; a non-multipart
    message of the matching type is its own body."""
    try:
        part = msg.get_body(preferencelist=(subtype,))
    except Exception:  # noqa: BLE001 — malformed structure → fall back to a manual walk
        part = None
    if part is not None:
        try:
            return part.get_content()
        except Exception:  # noqa: BLE001
            return None
    for p in msg.walk():
        if p.get_content_type() == f"text/{subtype}" and not p.is_multipart():
            try:
                return p.get_content()
            except Exception:  # noqa: BLE001
                continue
    return None


def _canonical_received_at(received_at: str) -> str:
    """The SERVER's canonical form of the Worker-supplied timestamp — `received_at` becomes the email
    leaf's date-shard path segments (`email_path` slices it), so a wire value must never reach the tree
    unparsed (a slash inside the slice would inject a path segment). Parse as ISO-8601 and re-emit
    canonically; anything unparsable gets the server's OWN clock — the timestamp is metadata, the shard
    key just has to be stable and well-formed."""
    try:
        return datetime.fromisoformat(received_at.strip().replace("Z", "+00:00")).isoformat()
    except (ValueError, AttributeError):
        return datetime.now(timezone.utc).isoformat()


def _rebuild_packet(deployment: str, envelope_to: str, envelope_from: str, verdicts: dict,
                    raw_bytes: bytes, received_at: str, *, authserv_id: Optional[str] = None) -> dict:
    """Parse the raw MIME server-side and rebuild the spool packet — the closed, trusted shape the drain
    consumes. Never trusts a client-shaped record: every field is derived here from the raw message.

    D2: the sender an inbox policy sees is authenticated from what is derived HERE, never from the Worker's
    `verdicts` (which join every A-R field, so a sender can forge `dmarc=pass`): `auth_results` is the
    provider's FIRST `Authentication-Results` field parsed per RFC 8601 (`postoffice.authres`), and
    `from_raw` is every `From` field exactly as written. `verdicts` is kept only for the `quarantined` flag."""
    from .authres import header_block_unsafe, header_fields, provider_auth_results

    received_at = _canonical_received_at(received_at)
    fields = header_fields(raw_bytes)
    unsafe = header_block_unsafe(raw_bytes)
    # an unsafe block (bare CR / NUL) is read leniently so every From it may hide is counted and deny-checked
    from_raw = [v for n, v in (header_fields(raw_bytes, lenient=True) if unsafe else fields)
                if n.lower() == "from"]
    msg = email.message_from_bytes(raw_bytes, policy=policy.default)
    message_id = (msg.get("Message-ID") or "").strip()
    if not message_id:
        # No Message-ID → derive a stable id from the raw bytes so retries still dedupe.
        message_id = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    uuid = str(uuid5(_EMAIL_UUID_NAMESPACE, f"inbound_email:{message_id}"))
    auto_submitted = (msg.get("Auto-Submitted") or "no").strip().lower() or "no"
    headers_subset = {h: str(msg.get(h)) for h in _HEADERS_SUBSET if msg.get(h) is not None}
    return {
        "deployment": deployment,
        "uuid": uuid,
        "envelope_to": envelope_to,
        "envelope_from": envelope_from,
        "received_at": received_at,
        "verdicts": {"spf": (verdicts or {}).get("spf"), "dkim": (verdicts or {}).get("dkim"),
                     "dmarc": (verdicts or {}).get("dmarc")},
        "message_id": message_id,
        "message_id_hash": hashlib.sha256(message_id.encode("utf-8")).hexdigest(),
        "subject": (str(msg.get("Subject")) if msg.get("Subject") is not None else None),
        "from": (str(msg.get("From")) if msg.get("From") is not None else None),
        # D2: `msg.get` returns only the FIRST From header (and MIME-decodes it); the drain authenticates a
        # sender only from the RAW fields, and only when there was exactly one (postoffice.sender).
        "from_header_count": len(from_raw),
        "from_raw": from_raw,
        "header_block_unsafe": unsafe,
        "auth_results": provider_auth_results(fields, authserv_id=authserv_id),
        "to": (str(msg.get("To")) if msg.get("To") is not None else None),
        "text": _first_part(msg, "plain"),
        "html": _first_part(msg, "html"),
        "auto_submitted": auto_submitted,
        "headers_subset": headers_subset,
    }


def create_app(store: Store, *, custodian_token: str, authserv_id: Optional[str] = None,
               send_verify=None, now=None, deployment: Optional[str] = None, known_sender=None) -> FastAPI:
    """The postoffice app over an injected `store`. `custodian_token` (bearer) gates `POST /inbound/*` —
    the SAME capability mechanism as intake's custodian endpoints (`hmac.compare_digest`). `authserv_id`
    overrides the provider authserv-id whose `Authentication-Results` is trusted (default
    `postoffice.authres.AUTHSERV_ID`, or `POSTOFFICE_AUTHSERV_ID`). `send_verify(address, bytes, sig_hex)`
    is the sr25519 verifier for `POST /send` (D3; None refuses every send) and `now()` its clock (UTC).
    `deployment` is THIS post office's own deployment: required when `/send` is enabled; a send whose URL or
    signed deployment is any other is refused (gate M1). `known_sender(address) -> bool` resolves whether a
    signer is KNOWN on this chain (an active directory actant, an active machine or agent address, a registered
    seat — `postoffice.senders`): None or an error → 503, False → 403, both before anything is spooled (gate B2,
    the abuse limiter the plan's "signed by the sending ACTANT" implies)."""
    if send_verify is not None and not deployment:
        raise ValueError("POST /send needs this post office's own deployment name (POSTOFFICE_DEPLOYMENT)")
    app = FastAPI(title="mnem postoffice inbound")
    clock = now or (lambda: datetime.now(timezone.utc))

    def _require_custodian(authorization: Optional[str], x_custodian_token: Optional[str]) -> None:
        supplied = x_custodian_token or ((authorization or "").removeprefix("Bearer ").strip())
        if not supplied or not hmac.compare_digest(supplied, custodian_token):
            raise HTTPException(status_code=401, detail="custodian capability token required")

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "service": "postoffice"}

    @app.post("/inbound/{deployment}")
    def inbound(deployment: str, packet: dict = Body(...),
                authorization: Optional[str] = Header(None),
                x_custodian_token: Optional[str] = Header(None)):
        """Accept ONE inbound message from the Email Worker, rebuild it server-side, and spool it. Bearer
        auth; NO book write, NO route lookup (stateless — the drain owns delivery). Idempotent: a re-POST of
        the same message (same derived uuid, still in the inbound spool) is a no-op 200."""
        _require_custodian(authorization, x_custodian_token)
        for field in ("envelope_to", "envelope_from", "raw_mime", "received_at"):
            if not packet.get(field):
                raise HTTPException(status_code=400, detail=f"{field} is required")
        try:
            raw_bytes = base64.b64decode(packet["raw_mime"], validate=True)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"raw_mime is not valid base64: {e}") from e
        if len(raw_bytes) > _MAX_MIME:
            raise HTTPException(status_code=413, detail=f"message exceeds {_MAX_MIME} bytes decoded")

        rebuilt = _rebuild_packet(deployment, packet["envelope_to"], packet["envelope_from"],
                                  packet.get("verdicts") or {}, raw_bytes, packet["received_at"],
                                  authserv_id=authserv_id)
        uuid = rebuilt["uuid"]
        # Idempotent under Worker retries — spool once, EVER: `seen` consults every lifecycle prefix, so
        # a retry that lands after the drain already disposed the packet is a true no-op (checking only
        # inbound/ would re-spool and re-deliver, duplicating the leaf across a UTC-midnight retry).
        if not store.seen(uuid):
            store.put_inbound(uuid, rebuilt)
        return {"uuid": uuid, "status": "spooled"}

    @app.post("/send/{url_deployment}", status_code=202)
    async def send(url_deployment: str, request: Request):
        """Accept ONE signed agent message (D3) and spool it for the drain, which applies the recipient's inbox
        policy. Every check — size, deployment, shape, signature, window, recipient, known signer, replay — runs
        before the one spool write."""
        import json as _json

        from .agent import MAX_SEND_BYTES, SendRefused, verify_send
        from .store import FAILED
        if send_verify is None:
            raise HTTPException(status_code=503, detail="agent sends are not enabled on this post office")
        if url_deployment != deployment:
            raise HTTPException(status_code=404, detail="this post office serves another deployment")
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            raise HTTPException(status_code=400, detail="bad Content-Length") from None
        if declared > MAX_SEND_BYTES:
            raise HTTPException(status_code=413, detail=f"a send is at most {MAX_SEND_BYTES} bytes")
        body = bytearray()
        async for chunk in request.stream():          # a streamed cap too: Content-Length can lie or be absent
            body.extend(chunk)
            if len(body) > MAX_SEND_BYTES:
                raise HTTPException(status_code=413, detail=f"a send is at most {MAX_SEND_BYTES} bytes")
        try:
            wire = _json.loads(bytes(body))
        except ValueError:
            raise HTTPException(status_code=400, detail="the body is not JSON") from None
        try:
            packet = verify_send(wire, deployment=deployment, verify=send_verify, now=clock())
        except SendRefused as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        if known_sender is None:
            raise HTTPException(status_code=503, detail="no sender directory is wired: agent sends are refused")
        try:
            known = known_sender(packet["sender"]) is True
        except Exception:  # noqa: BLE001 — a resolver that fails proves nothing: fail closed
            raise HTTPException(status_code=503, detail="the sender directory cannot be read now") from None
        if not known:
            raise HTTPException(status_code=403, detail="the signer is not known on this chain (an active actant, "
                                                        "machine, agent or seat)")
        if store.seen(packet["uuid"]) or store.get(FAILED, packet["uuid"]) is not None:
            # the nonce was used before by this key (in any bucket): a replay, or a nonce reused — never spooled
            raise HTTPException(status_code=409, detail="replayed: this sender already used this nonce")
        store.put_inbound(packet["uuid"], packet)
        return {"uuid": packet["uuid"], "status": "spooled"}

    return app


def live_app() -> FastAPI:  # pragma: no cover — wires GCS from env
    """Production wiring: a GCS-backed spool + the bearer capability from env.
      POSTOFFICE_BUCKET (gs bucket name)   POSTOFFICE_PREFIX (default 'postoffice')
      POSTOFFICE_CUSTODIAN_TOKEN (bearer)  — the ONLY privileged credential this service holds
      POSTOFFICE_AUTHSERV_ID (optional)    — the provider authserv-id whose A-R is trusted (postoffice.authres)
    """
    from .store import GcsStore
    bucket = os.environ["POSTOFFICE_BUCKET"]
    token = os.environ["POSTOFFICE_CUSTODIAN_TOKEN"]
    store = GcsStore(bucket, prefix=os.environ.get("POSTOFFICE_PREFIX", "postoffice"))
    # D3: agent sends are checked with the chain key's scheme, for THIS deployment only. The known-sender resolver
    # (`postoffice.senders`) needs the directory, which this keyless image cannot read yet: until one is wired,
    # every send is refused 503 (fail closed). Unset POSTOFFICE_DEPLOYMENT → `/send` is disabled (503).
    from content.reqauth import sr25519_verifier
    own = os.environ.get("POSTOFFICE_DEPLOYMENT") or None
    return create_app(store, custodian_token=token, send_verify=sr25519_verifier() if own else None,
                      deployment=own, known_sender=None)
