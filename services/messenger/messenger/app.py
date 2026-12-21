"""The messenger service (SRV-6) — a mediating message exchange (see docs/messenger-design.md).

The messages book has ONE actant: this service's operator. Members hold no seat; they authenticate to the
service by signing each request (messenger.auth), and the operator is the sole writer. So a member can
neither read another's threads nor delete a message — there is no book access to abuse — while bodies stay
end-to-end sealed to recipients' X25519 keys, unreadable even by the operator.

Endpoints (all but /healthz require a signed request → the proven `from`/caller):
  GET  /enc-key/{address}   a member looks up an address's X25519 enc_key + membership (to seal a message to it)
  POST /send                file a message into a thread + update every participant's receipt, then anchor
  GET  /thread/{thread_id}  the thread's sealed messages (participant-only; the client decrypts)
  POST /mark-read           advance the caller's own read cursor
  POST /hooks               (optional) register a webhook for new-message notices; poll is the baseline

Authz model (the one non-obvious rule): a thread's participant set is PINNED to its ROOT message
(seq 1) — `{root.sender} ∪ root.recipients`. A reply's sender must already be a participant and may not add
new recipients, and only participants may read the thread. Otherwise anyone who guessed a thread_id could
post into it and thereby gain read access to the whole conversation.

The write path is synchronous and idempotent: file the message (a retry re-derives the same deterministic
uuid → same leaf, so seq is reused, never duplicated) + the receipts, then anchor the book root ONCE and
require it to have landed on the live chain (`done ⟺ landed`, PR #77); a failed anchor returns 503 and the
client retries (harmless — re-filing supersedes).
"""
from __future__ import annotations

import json
import time as _time
import uuid as _uuid

from typing import Any, Callable, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from content import message as msg

from .auth import AuthError, verify_request
from .roster import Roster


def create_app(book: Any, *, key: bytes, signer: Any, roster: Roster,
               verify: Callable[[str, str, str], bool],
               resolve_enc_key: Callable[[str], "Optional[bytes]"],
               anchor: Callable[[str], bool],
               notify: Optional[Callable[[str, Optional[str], dict], None]] = None,
               now: Callable[[], float] = _time.time,
               replay_window: int = 300,
               resolve_recipient: Optional[Callable[[str], "Optional[dict]"]] = None) -> FastAPI:
    """The messenger app over an injected messages `book` (the service holds its `key`; the operator
    `signer` files every yObj). `roster` gates membership (§3); `verify(address, message, sig_hex)`
    checks sr25519 signatures; `resolve_enc_key(address)->bytes|None` resolves an address's X25519 public
    key (via the principal book); `anchor(committed_at)->bool` files-then-anchors the book root and
    returns whether it landed on the live chain. `notify` (optional) delivers webhook notices — poll is
    the durable baseline, and when it is unset `POST /hooks` is NOT MOUNTED at all (see below). All
    time/verify/anchor are injected so the app is testable with fakes.

    `resolve_recipient(address) -> {enc_key, enc_keys[]} | None` (optional, build plan N3b) resolves the address's
    VERIFIED principal keys; `/enc-key` then always answers `enc_keys` (`[]` for a classical member), so a member seals
    v2 to a post-quantum recipient (and never v1), and `/send` REFUSES a message whose wrap for a member carrying a
    PQ-seed entry is not v2 (label, blob and length, as the post office drain checks): nothing is filed. Without it
    `/enc-key` answers the X25519 `enc_key` only, as before, and leaves `enc_keys` out (a client cannot tell)."""
    app = FastAPI(title="mnem messenger", version="1")
    _hooks: dict = {}   # address -> (url, secret)  — in-process, best-effort (lost on restart; poll is durable)

    def _is_uuid(v) -> bool:
        """A canonical UUID string. A thread id is used as a PATH segment (`/threads/<shard>/<id>/…`) and a thread is
        every file under its prefix, so an id with a `/` or `..` could file a message INTO another thread."""
        if not isinstance(v, str):
            return False
        try:
            return str(_uuid.UUID(v)) == v
        except ValueError:
            return False

    def _iso(t: float) -> str:
        return _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(t))

    async def _auth(request: Request) -> "tuple[str, bytes]":
        body = await request.body()
        address = verify_request(dict(request.headers), request.method, request.url.path, body,
                                 verify=verify, now=now, window=replay_window)
        return address, body

    def _established_participants(messages: list, *, fallback: set) -> set:
        """The thread's pinned participant set — from the ROOT (lowest-seq) message; `fallback` (from ∪ to)
        when the thread does not exist yet (this send establishes it)."""
        if not messages:
            return set(fallback)
        root = min(messages, key=lambda r: int(r.get("seq", 0)))
        return {root.get("sender"), *root.get("recipients", [])} - {None}

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "service": "messenger", "roster": roster.name}

    @app.get("/enc-key/{address}")
    async def enc_key(address: str, request: Request):
        caller, _ = await _auth(request)
        if not roster.allows(caller):
            return JSONResponse(status_code=403, content={"detail": "not a member of this messenger"})
        if resolve_recipient is not None:
            rec = resolve_recipient(address) or {}
            keys = rec.get("enc_keys") if rec.get("enc_key") and isinstance(rec.get("enc_keys"), list) else []
            return {"address": address, "member": roster.allows(address), "enc_key": rec.get("enc_key"),
                    "enc_keys": keys}
        pub = resolve_enc_key(address)
        return {"address": address, "member": roster.allows(address),
                "enc_key": pub.hex() if pub else None}

    @app.post("/send", status_code=201)
    async def send(request: Request):
        sender, body = await _auth(request)
        try:
            p = json.loads(body or b"{}")
        except ValueError:
            return JSONResponse(status_code=400, content={"detail": "body must be JSON"})
        if not isinstance(p, dict):
            return JSONResponse(status_code=400, content={"detail": "body must be a JSON object"})
        to = p.get("to") or []
        thread_id = p.get("thread_id")
        created_at = p.get("created_at")
        if not to or not thread_id or not created_at or not p.get("sealed_body") or not p.get("wrapped_keys"):
            return JSONResponse(status_code=400, content={"detail": "to, thread_id, created_at, sealed_body, wrapped_keys required"})
        # shape first: a malformed body is a client error (400), never an unhandled 500 further down
        if (not isinstance(to, list) or not all(isinstance(r, str) for r in to)
                or not isinstance(p["wrapped_keys"], dict)
                or not all(isinstance(v, str) for v in p["wrapped_keys"].values())
                or (p.get("schemes") is not None and not isinstance(p.get("schemes"), dict))):
            return JSONResponse(status_code=400, content={
                "detail": "to must be a list of addresses, wrapped_keys an object of strings and schemes (if given) an object"})
        addresses = [sender, *to, *p["wrapped_keys"], *(p.get("schemes") or {})]
        try:
            for a in addresses:
                msg.safe_segment(a, "an address")
        except ValueError:
            return JSONResponse(status_code=400, content={
                "detail": "an address in to, wrapped_keys or schemes is not valid (no empty, '/', '..', control "
                          "characters; at most 128 characters)"})
        if (not _is_uuid(thread_id) or not isinstance(created_at, str) or not isinstance(p["sealed_body"], str)
                or any(p.get(k) is not None and not isinstance(p.get(k), str) for k in ("subject", "nonce"))
                or (p.get("in_reply_to") is not None and not _is_uuid(p.get("in_reply_to")))):
            return JSONResponse(status_code=400, content={
                "detail": "thread_id (and in_reply_to, if given) must be a UUID; created_at and sealed_body strings"})
        if not roster.allows(sender):
            return JSONResponse(status_code=403, content={"detail": "sender is not a member of this messenger"})
        denied = [r for r in to if not roster.allows(r)]
        if denied:
            return JSONResponse(status_code=403, content={"detail": f"recipient(s) not members: {denied}"})

        # a wrap for an address the message is not FOR is refused: every wrap opens the one per-message key, so a weak
        # (v1) wrap for anyone at all weakens the message, and the check below looks only at the sender and `to`
        stray = sorted(set(p["wrapped_keys"]) - {sender, *to})
        if stray:
            return JSONResponse(status_code=400, content={
                "detail": f"wrapped_keys has wraps for addresses the message is not for: {stray} (nothing was filed)"})

        # FAIL CLOSED (build plan N3b, as the post office drain): a member carrying a PQ-seed entry is never filed a
        # v1 wrap. Every wrap shares the one per-message key, so one weak wrap exposes the whole message.
        if resolve_recipient is not None:
            from content.keydelivery import carries_pq_seed_entry
            # resolve ONLY the sender and the `to` addresses the message is for: not every key of a caller-supplied
            # map (that would let a member make the server look up, and by its refusal reveal the keys of, any address)
            weak = [a for a in sorted({sender, *to}) if a in p["wrapped_keys"]
                    and carries_pq_seed_entry(resolve_recipient(a))
                    and not msg.wrap_is_v2(p["wrapped_keys"], p.get("schemes"), a)]
            if weak:
                return JSONResponse(status_code=400, content={
                    "detail": f"refused: {weak} carry a post-quantum key and are never sealed v1; re-seal to their "
                              f"enc_keys (nothing was filed)"})

        existing = msg.thread_messages(book, thread_id, key=key)
        pinned = _established_participants(existing, fallback={sender, *to})
        # authz: a reply's sender must already be a participant, and may not add new recipients
        if existing:
            if sender not in pinned:
                return JSONResponse(status_code=403, content={"detail": "not a participant of this thread"})
            outside = [r for r in to if r not in pinned]
            if outside:
                return JSONResponse(status_code=400, content={"detail": f"cannot add new recipients to an existing thread: {outside}"})

        # idempotent seq: a retry re-derives the same uuid → reuse its seq; else next after the head
        uid = msg.message_uuid(sender, to, created_at, p.get("subject"), p.get("nonce", ""))
        prior = next((r for r in existing if r.get("uuid") == uid), None)
        seq = int(prior["seq"]) if prior else max((int(r.get("seq", 0)) for r in existing), default=0) + 1

        try:
            yobj = msg.build_message(sender, to, created_at=created_at, sealed_body=p["sealed_body"],
                                     wrapped_keys=p["wrapped_keys"], thread_id=thread_id, seq=seq,
                                     subject=p.get("subject"), in_reply_to=p.get("in_reply_to"),
                                     nonce=p.get("nonce", ""), uuid=uid, schemes=p.get("schemes"))
        except ValueError as e:                      # e.g. a `schemes` map naming an address with no wrap
            return JSONResponse(status_code=400, content={"detail": f"{e} (nothing was filed)"})
        out = msg.file_message(book, yobj, key=key, signer=signer)

        # update every participant's receipt: head bumped to seq; the sender has "seen" their own message
        ts = _iso(now())
        for who in sorted(pinned):
            prev = msg.read_receipt(book, who, thread_id, key=key)
            seen = seq if who == sender else int((prev or {}).get("last_seq_seen", 0))
            msg.file_receipt(book, msg.build_receipt(who, thread_id, participants=sorted(pinned),
                             head_seq=seq, last_seq_seen=seen, updated_at=ts,
                             subject=p.get("subject") or (prev or {}).get("subject")),
                             key=key, signer=signer)

        if not anchor(ts):
            return JSONResponse(status_code=503, content={"detail": "write did not land on chain; retry"})
        _fire_hooks(pinned - {sender}, thread_id, seq)
        return {"uuid": out["uuid"], "thread_id": thread_id, "seq": seq, "path": out["path"]}

    @app.get("/thread/{thread_id}")
    async def thread(thread_id: str, request: Request):
        caller, _ = await _auth(request)
        if not _is_uuid(thread_id):
            return JSONResponse(status_code=400, content={"detail": "thread_id must be a UUID"})
        messages = msg.thread_messages(book, thread_id, key=key)
        if not messages:
            return JSONResponse(status_code=404, content={"detail": "no such thread"})
        if caller not in _established_participants(messages, fallback=set()):
            return JSONResponse(status_code=403, content={"detail": "not a participant of this thread"})
        # sealed messages — the client decrypts with its X25519 private key
        return {"thread_id": thread_id, "messages": messages}

    @app.get("/inbox")
    async def inbox(request: Request):
        caller, _ = await _auth(request)
        rows = msg.inbox_receipts(book, caller, key=key)
        return {"address": caller,
                "threads": [{"thread_id": r["thread_id"], "subject": r.get("subject"),
                             "head_seq": r["head_seq"], "unread": msg.unread(r),
                             "updated_at": r["updated_at"]} for r in rows]}

    @app.post("/mark-read")
    async def mark_read(request: Request):
        caller, body = await _auth(request)
        try:
            p = json.loads(body or b"{}")
        except ValueError:
            return JSONResponse(status_code=400, content={"detail": "body must be JSON"})
        if not isinstance(p, dict) or (p.get("thread_id") is not None and not _is_uuid(p.get("thread_id"))) \
                or (p.get("seq") is not None and (not isinstance(p.get("seq"), int) or isinstance(p.get("seq"), bool))):
            return JSONResponse(status_code=400, content={"detail": "thread_id must be a UUID and seq an integer"})
        thread_id = p.get("thread_id")
        rec = msg.read_receipt(book, caller, thread_id, key=key) if thread_id else None
        if not rec:
            return JSONResponse(status_code=404, content={"detail": "no receipt — you are not a participant of this thread"})
        head = int(rec["head_seq"])
        seq = p.get("seq")
        if seq is not None and seq < 0:
            return JSONResponse(status_code=400, content={"detail": "seq must be 0 or more"})
        upto = head if seq is None else min(seq, head)
        rec = msg.build_receipt(caller, thread_id, participants=rec["participants"], head_seq=head,
                                last_seq_seen=upto, updated_at=_iso(now()), subject=rec.get("subject"))
        msg.file_receipt(book, rec, key=key, signer=signer)
        if not anchor(_iso(now())):
            return JSONResponse(status_code=503, content={"detail": "write did not land on chain; retry"})
        return {"thread_id": thread_id, "last_seq_seen": upto, "unread": msg.unread(rec)}

    if notify is not None:
        # Mounted ONLY with a deliverer behind it. The route used to mount unconditionally and
        # `deploy.build_app` — the assembly every real deployment runs — never passed `notify` and had no
        # parameter to pass it through, so there was no configuration of this service in which a hook
        # could fire. A member POSTed a url, got `201 {"registered": …}`, and waited forever for notices
        # the process had no way to send. An unmounted route says "not offered here", which is true; a
        # 201 says "you will be notified", which was not. Same house rule as the index's `/head` and
        # `/whoami`: a route whose dependency is absent does not exist.
        @app.post("/hooks", status_code=201)
        async def register_hook(request: Request):
            caller, body = await _auth(request)
            try:
                p = json.loads(body or b"{}")
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "body must be JSON"})
            url = (p.get("url") or "").strip()
            if not url:
                return JSONResponse(status_code=400, content={"detail": "url is required"})
            _hooks[caller] = (url, p.get("secret"))
            return {"registered": caller, "url": url}

    def _fire_hooks(recipients: set, thread_id: str, seq: int) -> None:
        if not notify:
            return
        for who in recipients:
            hook = _hooks.get(who)
            if hook:
                try:
                    notify(hook[0], hook[1], {"thread_id": thread_id, "seq": seq})
                except Exception:  # noqa: BLE001 — a webhook failure must never fail a send
                    pass

    @app.exception_handler(AuthError)
    async def _auth_error(_request: Request, exc: AuthError):
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail})

    return app
