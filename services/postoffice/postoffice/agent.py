"""Agent messages through the post office (organization build plan D3; O13, Q5).

An AGENT (any chain identity) sends a message to a person's inbox with `POST /send/{deployment}`. The sender is
the chain address that SIGNED the send (Q5: agents are identified by chain address only), never a field the
client merely states. The body is END-TO-END sealed by the sender before it leaves them, exactly as the existing
`mail` lane does (`content.mail.seal_mail`: a fresh per-message key, wrapped to the recipient's X25519 enc_key,
AAD = the mail uuid), so the post office spools and files ciphertext it cannot read.

THE WIRE (one JSON object, closed — any other key is refused):

    {"sender": <ss58>, "recipient": <ss58 | /namespace/path>, "sent_at": "YYYY-MM-DDTHH:MM:SSZ",
     "nonce": <32-64 lowercase hex>, "message": {"sealed_body", "wrapped_keys", "subject"?, "schemes"?},
     "signature": <hex sr25519 signature by `sender` over `send_signing_bytes(...)`>}

THE SIGNED BYTES (`send_signing_bytes`) are the canonical JSON of
`{v, deployment, sender, recipient, body_sha256, nonce, sent_at}` — `body_sha256` is the sha256 of the canonical
JSON of `message` (`message_digest`). So the signature covers who sent it, to whom, on which deployment, exactly
which sealed bytes, and when. `deployment` is in the signed bytes so a send cannot be replayed onto another
post office.

REFUSED BEFORE ANYTHING IS SPOOLED (`verify_send`, then the endpoint's `seen` check), each with a reason:
a malformed or unsigned envelope; a sender that is not an ss58; a recipient that is neither an ss58 nor a
namespace path; `wrapped_keys` naming anyone but the recipient (WRONG RECIPIENT); a `sent_at` outside the
±`SEND_WINDOW_SECONDS` window (EXPIRED / from the future); a signature that does not verify under `sender`;
and (at the endpoint) a REPLAY — the spool key is `uuid5(sender, nonce)`, so a second send of the same nonce
by the same sender, identical or not, is refused for as long as the spool keeps any packet under that key.

The drain re-verifies the signature from the stored packet (`verified_sender`) before it applies the inbox
policy, and again at release: a packet edited on disk is never delivered under a sender it was not signed by.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from uuid import UUID, uuid5

SEND_VERSION = "mnem-send/1"
# How far `sent_at` may be from the post office's clock, either way. The replay key is (sender, nonce) for the
# spool's lifetime, so the window only bounds how long a captured, never-delivered send stays usable.
SEND_WINDOW_SECONDS = 300
# The sealed body is opaque ciphertext; bound it at the door like the email endpoint bounds raw MIME.
MAX_SEALED_BODY = 15 * 1024 * 1024
# A wrapped key is one sealed box around a 32-byte key (base64: ~100 characters); 1 KiB is generous.
MAX_WRAPPED_KEY = 4096      # a v2 (X25519 + ML-KEM-1024) wrap is 1,664 bytes, 2,220 base64 characters
MAX_SUBJECT = 998
# The whole `POST /send` body, refused BEFORE it is parsed (Content-Length, then a streamed cap): the sealed
# body's cap plus room for the other, individually bounded, fields.
MAX_SEND_BYTES = MAX_SEALED_BODY + 64 * 1024
AGENT_LANE = "agent"

_AGENT_UUID_NAMESPACE = UUID("3e0f7a52-9c1d-4b6e-8a2f-5d4c3b2a1908")
_WIRE_KEYS = frozenset({"sender", "recipient", "sent_at", "nonce", "message", "signature"})
_MESSAGE_KEYS = frozenset({"sealed_body", "wrapped_keys", "subject", "schemes"})
_NONCE = re.compile(r"^[0-9a-f]{32,64}\Z")
# ASCII digits only ([0-9], never \d: `２０２６` is a Unicode digit) — gate L1
_SENT_AT = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
_NAMESPACE_SEGMENT = re.compile(r"^[a-z0-9][a-z0-9-]*\Z")
_NAMESPACE_MAX_DEPTH = 8          # physical.app_registry.NAMESPACE_MAX_DEPTH (kept import-free: the image has no physical)
_HEX_SIG = re.compile(r"^(0x)?[0-9a-fA-F]{2,1024}\Z")


class SendRefused(ValueError):
    """A send refused at the door. `status` is the HTTP status the endpoint answers with; `str()` the reason."""

    def __init__(self, reason: str, *, status: int = 400) -> None:
        super().__init__(reason)
        self.status = status


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def is_chain_address(value: Any) -> bool:
    """A chain address in its ONE canonical spelling — prefix 42, valid checksum (`content.directory_machine.
    is_canonical_address`, pure Python). One key has an ss58 spelling per prefix; admitting only this one means
    a key is ONE sender to every inbox policy (gate B1)."""
    from content.directory_machine import is_canonical_address
    return isinstance(value, str) and is_canonical_address(value)


def is_namespace(value: Any) -> bool:
    """A well-formed namespace path — the rules of `physical.app_registry.validate_namespace_path`, restated here
    so the door never depends on an optional import (a malformed recipient is a 400, never a 500)."""
    if not isinstance(value, str) or not value.startswith("/") or value == "/" or len(value) > 512:
        return False
    segments = value[1:].split("/")
    if len(segments) > _NAMESPACE_MAX_DEPTH:
        return False
    return all(_NAMESPACE_SEGMENT.match(seg) and not seg.isdigit() for seg in segments)


def message_digest(message: dict) -> str:
    """sha256 (hex) of the canonical JSON of the sealed `message` object — the `body_sha256` the sender signs."""
    return hashlib.sha256(_canonical(message)).hexdigest()


def send_signing_bytes(*, deployment: str, sender: str, recipient: str, body_sha256: str, nonce: str,
                       sent_at: str) -> bytes:
    """The exact bytes an agent signs (and the post office verifies) for one send."""
    return _canonical({"v": SEND_VERSION, "deployment": deployment, "sender": sender, "recipient": recipient,
                       "body_sha256": body_sha256, "nonce": nonce, "sent_at": sent_at})


def spool_uuid(sender: str, nonce: str) -> str:
    """The spool key of a send — one per (signing KEY, nonce), so a nonce is single-use per key under any ss58
    spelling (the replay wall; gate B1)."""
    from content.directory_machine import address_key
    return str(uuid5(_AGENT_UUID_NAMESPACE, f"agent-send:{address_key(sender)}:{nonce}"))


def _parse_sent_at(sent_at: str) -> datetime:
    return datetime.strptime(sent_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _check_message(message: Any, recipient: str) -> None:
    if not isinstance(message, dict):
        raise SendRefused("message must be an object {sealed_body, wrapped_keys, subject?}")
    extra = set(message) - _MESSAGE_KEYS
    if extra:
        raise SendRefused(f"message has unknown field(s) {sorted(extra)}")
    body = message.get("sealed_body")
    if not isinstance(body, str) or not body:
        raise SendRefused("message.sealed_body is required (the body sealed with content.mail.seal_mail)")
    if len(body) > MAX_SEALED_BODY:
        raise SendRefused(f"message.sealed_body exceeds {MAX_SEALED_BODY} bytes", status=413)
    wrapped = message.get("wrapped_keys")
    if not isinstance(wrapped, dict) or len(wrapped) != 1 \
            or not all(isinstance(v, str) and v for v in wrapped.values()):
        raise SendRefused("message.wrapped_keys must map the one recipient to its wrapped key")
    if any(len(v) > MAX_WRAPPED_KEY for v in wrapped.values()):
        raise SendRefused(f"a wrapped key exceeds {MAX_WRAPPED_KEY} characters", status=413)
    if set(wrapped) != {recipient}:
        # the message must be sealed to exactly the recipient it is addressed (and signed) to
        raise SendRefused("wrong recipient: message.wrapped_keys must name exactly the signed recipient",
                          status=403)
    subject = message.get("subject")
    if subject is not None and (not isinstance(subject, str) or len(subject) > MAX_SUBJECT):
        raise SendRefused(f"message.subject must be a string of at most {MAX_SUBJECT} characters")
    schemes = message.get("schemes")
    if schemes is not None:    # mail 1.2.0 (build plan N3b): names a v2 wrap; signed with the rest of `message`
        from content.keywrap import WRAP_SCHEME_V1, WRAP_SCHEME_V2
        if not isinstance(schemes, dict) or not schemes or set(schemes) != {recipient} \
                or any(v not in (WRAP_SCHEME_V1, WRAP_SCHEME_V2) for v in schemes.values()):
            raise SendRefused("message.schemes must map the one recipient to a known wrap scheme")


def verify_send(wire: Any, *, deployment: str, verify: Optional[Callable[[str, bytes, str], bool]],
                now: datetime) -> dict:
    """Check one `POST /send` body and return the spool packet, or raise `SendRefused`. PURE (no I/O): every
    check runs before the caller writes anything. `verify(address, message_bytes, signature_hex) -> bool` is the
    injected sr25519 verifier (`content.reqauth.sr25519_verifier()` live); None refuses every send."""
    if not isinstance(wire, dict):
        raise SendRefused("the body must be a JSON object")
    extra = set(wire) - _WIRE_KEYS
    if extra:
        raise SendRefused(f"unknown field(s) {sorted(extra)}")
    signature = wire.get("signature")
    if not isinstance(signature, str) or not signature:
        raise SendRefused("unsigned: a send must be signed by the sending chain address", status=401)
    if not _HEX_SIG.match(signature):
        raise SendRefused("signature must be hex", status=401)
    sender, recipient = wire.get("sender"), wire.get("recipient")
    if not is_chain_address(sender):
        raise SendRefused("sender must be the sending chain address (ss58)")
    if not (is_chain_address(recipient) or is_namespace(recipient)):
        raise SendRefused("recipient must be a person's chain address (ss58) or a namespace path")
    nonce = wire.get("nonce")
    if not isinstance(nonce, str) or not _NONCE.match(nonce):
        raise SendRefused("nonce must be 32 to 64 lowercase hex characters (fresh per send)")
    sent_at = wire.get("sent_at")
    if not isinstance(sent_at, str) or not _SENT_AT.match(sent_at):
        raise SendRefused("sent_at must be YYYY-MM-DDTHH:MM:SSZ (UTC)")
    try:
        at = _parse_sent_at(sent_at)
    except ValueError:
        raise SendRefused("sent_at is not a real time") from None
    skew = abs((now - at).total_seconds())
    if skew > SEND_WINDOW_SECONDS:
        raise SendRefused(f"sent_at is {int(skew)} s from the post office's clock (the window is "
                          f"{SEND_WINDOW_SECONDS} s): sign the send again", status=403)
    message = wire.get("message")
    _check_message(message, recipient)
    body_sha256 = message_digest(message)
    if verify is None:
        raise SendRefused("agent sends are not enabled on this post office (no signature verifier)", status=503)
    signed = send_signing_bytes(deployment=deployment, sender=sender, recipient=recipient,
                                body_sha256=body_sha256, nonce=nonce, sent_at=sent_at)
    try:
        ok = verify(sender, signed, signature) is True
    except Exception:  # noqa: BLE001 — a verifier that errors proves nothing
        ok = False
    if not ok:
        raise SendRefused("signature does not verify under the sender's chain address", status=403)
    from content.mail import mail_uuid
    return {
        "lane": AGENT_LANE,
        "uuid": spool_uuid(sender, nonce),
        "deployment": deployment,
        "sender": sender,
        "recipient": recipient,
        "sent_at": sent_at,
        "nonce": nonce,
        "message": dict(message),
        "body_sha256": body_sha256,
        "signature": signature,
        "mail_uuid": mail_uuid(sender, [recipient], sent_at, message.get("subject"), nonce),
        "received_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "auto_submitted": "no",
    }


def build_send(*, deployment: str, sender: str, recipient: str, recipient_enc_key: Any, body: bytes,
               sign: Callable[[bytes], str], sent_at: str, nonce: str, subject: Optional[str] = None) -> dict:
    """The SENDER's side (`ops/send-mail.py --post-office`, tests): seal `body` to the recipient with
    `content.mail.seal_mail` (AAD = the mail uuid), then sign the send with `sign(bytes) -> hex` — the sender's
    chain key, held by the caller and never passed here. Returns the `POST /send` wire body.

    `recipient_enc_key` is the recipient's verified principal RECORD (build plan N3b): wrapped v2 to its PQ-seed
    hybrid key and never v1 when it carries a PQ-seed entry (`KeyDeliveryError`), and the message then carries
    `schemes`, covered by the signature. Raw 32-byte X25519 bytes are wrapped v1 [transition]; the drain defers such a
    message to a recipient that is post-quantum native."""
    from content.mail import mail_context, mail_uuid, seal_mail
    uuid = mail_uuid(sender, [recipient], sent_at, subject, nonce)
    message = seal_mail(body, {recipient: recipient_enc_key}, context=mail_context(uuid))
    if subject is not None:
        message["subject"] = subject
    signed = send_signing_bytes(deployment=deployment, sender=sender, recipient=recipient,
                                body_sha256=message_digest(message), nonce=nonce, sent_at=sent_at)
    return {"sender": sender, "recipient": recipient, "sent_at": sent_at, "nonce": nonce, "message": message,
            "signature": sign(signed)}


def verified_sender(packet: dict, *, verify: Optional[Callable[[str, bytes, str], bool]]) -> Optional[str]:
    """The sender of a spooled agent packet, RE-VERIFIED from what is stored — or None. Recomputes the body digest
    and the signed bytes from the packet itself (never trusts a stored `body_sha256`), and checks the spool key and
    the mail uuid are the ones those fields derive. No time window here: that was the door's check."""
    try:
        sender, recipient = packet.get("sender"), packet.get("recipient")
        message, nonce, sent_at = packet.get("message"), packet.get("nonce"), packet.get("sent_at")
        if verify is None or not is_chain_address(sender):
            return None
        if not (is_chain_address(recipient) or is_namespace(recipient)):
            return None
        if not isinstance(nonce, str) or not _NONCE.match(nonce) or not isinstance(sent_at, str) \
                or not _SENT_AT.match(sent_at):
            return None
        _check_message(message, recipient)
        if packet.get("uuid") != spool_uuid(sender, nonce):
            return None
        from content.mail import mail_uuid
        if packet.get("mail_uuid") != mail_uuid(sender, [recipient], sent_at, message.get("subject"), nonce):
            return None
        signed = send_signing_bytes(deployment=str(packet.get("deployment") or ""), sender=sender,
                                    recipient=recipient, body_sha256=message_digest(message), nonce=nonce,
                                    sent_at=sent_at)
        return sender if verify(sender, signed, str(packet.get("signature") or "")) is True else None
    except Exception:  # noqa: BLE001 — anything malformed is not a verified sender
        return None


def agent_mail_path(sent_at: str, uuid: str) -> str:
    """Where a delivered agent message lands in the recipient's principal book: `/inbox/<YYYY-MM>/<DD>/<uuid>.yobj`
    (organization plan D2's inbox shard; `/inbox/policy.yobj` is read by its fixed path, never by listing)."""
    if not _SENT_AT.match(sent_at or ""):
        raise ValueError(f"sent_at {sent_at!r} is not YYYY-MM-DDTHH:MM:SSZ — refusing to derive a shard path")
    at = _parse_sent_at(sent_at)                      # the folders come from a PARSED date, never raw text (L1)
    return f"/inbox/{at:%Y-%m}/{at:%d}/{uuid}.yobj"


def build_agent_mail(packet: dict) -> dict:
    """The `mail` yObj a delivered agent packet becomes — `content.mail.build_mail` over the packet's sealed fields
    (the builder checks the recipient has a wrapped key; its uuid is the mail uuid the sender sealed with)."""
    from content.mail import build_mail
    message = packet["message"]
    yobj = build_mail(packet["sender"], [packet["recipient"]], created_at=packet["sent_at"],
                      sealed_body=message["sealed_body"], wrapped_keys=message["wrapped_keys"],
                      subject=message.get("subject"), nonce=packet["nonce"], status="sent",
                      send_proof=send_proof(packet), schemes=message.get("schemes"))
    if yobj["uuid"] != packet.get("mail_uuid"):
        raise ValueError("the packet's mail uuid is not the one its fields derive")
    return yobj


def send_proof(packet: dict) -> dict:
    """What lets the RECIPIENT verify who sent a delivered agent message without trusting the custodian (gate L5):
    the signed fields and the signature. `send_signing_bytes(**{k: proof[k] for k in the signed fields})` with
    `body_sha256 = message_digest({sealed_body, wrapped_keys[, subject]})` of the mail yObj verifies under
    `sender` (`proof_verifies`)."""
    return {"v": SEND_VERSION, "deployment": str(packet.get("deployment") or ""), "sender": packet["sender"],
            "recipient": packet["recipient"], "nonce": packet["nonce"], "sent_at": packet["sent_at"],
            "body_sha256": message_digest(packet["message"]), "signature": packet["signature"]}


def proof_verifies(mail: dict, verify: Callable[[str, bytes, str], bool]) -> bool:
    """The recipient's check of a delivered agent `mail` yObj's `send_proof`: the body digest is the mail's own
    sealed fields, and the signature verifies under the proof's sender, which is the mail's sender."""
    proof = mail.get("send_proof")
    if not isinstance(proof, dict) or proof.get("sender") != mail.get("sender"):
        return False
    message = {"sealed_body": mail.get("sealed_body"), "wrapped_keys": mail.get("wrapped_keys")}
    if mail.get("subject") is not None:
        message["subject"] = mail["subject"]
    if mail.get("schemes") is not None:
        message["schemes"] = mail["schemes"]
    if proof.get("body_sha256") != message_digest(message):
        return False
    try:
        signed = send_signing_bytes(deployment=proof["deployment"], sender=proof["sender"],
                                    recipient=proof["recipient"], body_sha256=proof["body_sha256"],
                                    nonce=proof["nonce"], sent_at=proof["sent_at"])
        return verify(proof["sender"], signed, proof["signature"]) is True
    except Exception:  # noqa: BLE001
        return False


__all__ = ["SEND_VERSION", "SEND_WINDOW_SECONDS", "AGENT_LANE", "SendRefused", "message_digest", "build_send",
           "send_signing_bytes", "spool_uuid", "verify_send", "verified_sender", "agent_mail_path",
           "build_agent_mail", "is_chain_address", "is_namespace", "send_proof", "proof_verifies",
           "MAX_SEND_BYTES", "MAX_WRAPPED_KEY"]
