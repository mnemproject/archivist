"""The `message` + `receipt` yTypes — party-agnostic threaded messaging (the messenger service, SRV-6).

Where post-office's `mail` makes the recipient's book the mailbox (privacy by encryption + a chain seat
per sender), messenger INVERTS the access model: ONE messages book, whose sole actant is the messenger
operator. Members never hold a seat — they talk to the service, which authenticates them, enforces "you see
only your own threads," and is the only writer. So no member can read another's threads or delete a message
(there is no book access to abuse). The bodies are STILL end-to-end sealed to the recipients' X25519 keys —
even the operator (who holds the book key) cannot read them. See `docs/messenger-design.md`.

This module is the BOOK-TYPE layer (Layer 2). It reuses post-office's proven envelope crypto verbatim
(`content.mail.seal_mail` / `open_mail` — a fresh per-message key sealed to each recipient) under a
message-scoped AAD, and adds threading + a separate per-recipient read-state record:

  message  (immutable)  /ytypes/message/   the sealed content, ordered within a thread by `seq`
  receipt  (mutable)    /ytypes/receipt/   per (recipient, thread): read cursor + inbox index row

Read-state lives on `receipt`, NOT on `message`: a message is immutable (flipping "read" must never rewrite
ciphertext) and multi-recipient (one reader's state must not clobber another's). `receipt` doubles as the
recipient's inbox index — book-native and rebuildable from `threads/`, so a scale-to-zero service needs no
side datastore. Both are book-local types (`content.book_local_types`), defined into the messages book's
`/.ytypes/`, resolved local-first, never touching the global schema.

Sharding (YFF-4 hash-prefix, day one — a busy exchange must not grow a flat folder):
  threads/<aa>/<thread_id>/<NNNN>-<uuid>.yobj    canonical messages, ordered by seq within a thread
  receipts/<recipient>/<aa>/<thread_id>.yobj      per-recipient inbox / read-state
where <aa> = the first two chars of `thread_id`. A GET /thread reads one `threads/<aa>/<thread_id>/`
prefix; a GET /inbox walks `receipts/<recipient>/` (bounded by the threads that recipient is in).

The operator writes both directly and synchronously (NOT through the generic ingress spool): a /send needs
its landed confirmation inline, so the service files message + receipts, then anchors the book root ONCE
and verifies it landed on the live chain before returning (`done ⟺ landed`, PR #77).
"""
from __future__ import annotations

import json

from typing import Optional
from uuid import UUID, uuid5

from . import mail
from .acting import attributed
from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .inspect import read_record
from .navigate import NotInTree
from .schema import validate_yobj

MESSAGE_YTYPE = "/ytypes/message/"
RECEIPT_YTYPE = "/ytypes/receipt/"
_MESSAGE_UUID_NAMESPACE = UUID("d1e2f3a4-5b6c-4d7e-8f90-1a2b3c4d5e6f")
_THREAD_UUID_NAMESPACE = UUID("e2f3a4b5-6c7d-4e8f-9a01-2b3c4d5e6f70")


# --- envelope encryption (reuse post-office's crypto under a message-scoped AAD) ------------------

def message_context(uuid: str) -> bytes:
    """The AAD binding the sealed body + every wrapped key to THIS message — domain-separated from mail
    (`mnem-message:` vs `mnem-mail:`) so a wrapped key can never cross message types, and derived
    identically by sender (before sealing) and recipient (before opening)."""
    return f"mnem-message:{uuid}".encode("utf-8")


def seal_message(plaintext: bytes, recipient_enc_keys: dict, *, context: bytes, hybrid: bool = True) -> dict:
    """Seal a body for delivery — the sender's act, client-side, before it touches the book. Thin wrapper
    over `content.mail.seal_mail` (identical envelope crypto); pass `context=message_context(uuid)`.
    Each value is the party's RECORD (`{enc_key, enc_keys[]}`: v2 to its PQ-seed hybrid key, never v1 when it
    carries one, `KeyDeliveryError` instead; build plan N3b) or its raw X25519 key (v1).
    Returns `{sealed_body, wrapped_keys[, schemes]}` (base64; `schemes` names each v2 wrap) — the opaque fields
    the operator stores."""
    return mail.seal_mail(plaintext, recipient_enc_keys, context=context, hybrid=hybrid)


def open_message(sealed_body: str, wrapped_key: str, recipient_private: bytes, *, context: bytes,
                 scheme: Optional[str] = None) -> bytes:
    """Open a message addressed to you — unwrap the per-message key with your X25519 private key, then
    decrypt. Thin wrapper over `content.mail.open_mail`; `context = message_context(msg["uuid"])`."""
    return mail.open_mail(sealed_body, wrapped_key, recipient_private, context=context, scheme=scheme)


# --- ids (client-derivable, so the sender can seal with the same context the service rebuilds) -----

def message_uuid(sender: str, recipients: list, created_at: str, subject: Optional[str] = None,
                 nonce: str = "") -> str:
    """A message's uuid — derived from wire fields the SENDER knows, so it equals the seal `context`
    and the SERVICE re-derives the SAME id without trusting a client-supplied uuid (mirrors
    `mail.mail_uuid`). Recipients sorted; sealed fields + `seq` (service-assigned) are NOT in the seed —
    a stable id must not depend on them. `nonce` (random per message on the wire) distinguishes two
    messages that otherwise share (sender, recipients, created_at, subject)."""
    seed = f"message:{sender}:{','.join(sorted(recipients))}:{created_at}:{subject or ''}:{nonce}"
    return str(uuid5(_MESSAGE_UUID_NAMESPACE, seed))


def new_thread_id(sender: str, recipients: list, subject: Optional[str] = None, nonce: str = "") -> str:
    """The id for a NEW thread (the first message mints it; replies carry it forward). Client-derivable
    from the same wire fields + a nonce, so a fresh thread gets a stable, collision-free id."""
    seed = f"thread:{sender}:{','.join(sorted(recipients))}:{subject or ''}:{nonce}"
    return str(uuid5(_THREAD_UUID_NAMESPACE, seed))


# --- book-local type definitions -----------------------------------------------------------------

MESSAGE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "message",
    "label": "Message",
    "description": (
        "One message in a messenger thread — filed by the messenger operator (the messages book's sole "
        "actant) on a member's behalf, but END-TO-END sealed to its recipients so even the operator "
        "cannot read the body. Immutable: read-state lives on a separate `receipt`, never here. `sender`/"
        "`recipients` are ss58 addresses (person or agent — party-agnostic); `sealed_body` is the body "
        "sealed with a fresh per-message key, `wrapped_keys` maps each recipient to that key sealed to "
        "their X25519 enc_key. `thread_id` groups a conversation (the root message's uuid); `seq` orders "
        "within it (operator-assigned); `in_reply_to` optionally names the parent message. Book-local, "
        "no global schema."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "sender": {"type": "string",
                       "description": "The ss58 address that sent the message — enforced == the "
                                      "signature-authenticated sender at the service edge."},
            "recipients": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                           "description": "The ss58 addresses addressed. Every recipient MUST have an "
                                          "entry in `wrapped_keys` (deliverable)."},
            "subject": {"type": "string",
                        "description": "Cleartext thread subject — set on the thread root, echoed on "
                                       "replies. Metadata the operator CAN see; the body cannot."},
            "sealed_body": {"type": "string",
                            "description": "The body sealed with a fresh per-message key "
                                           "(ChaCha20-Poly1305, AAD = the message uuid), base64. Opaque "
                                           "to the operator."},
            "wrapped_keys": {"type": "object",
                             "description": "recipient address → the per-message key sealed to that "
                                            "recipient's X25519 enc_key (base64). Each value is a sealed "
                                            "box; only the recipient can unwrap."},
            "schemes": {"type": "object",
                        "description": "1.1.0: recipient address → the wrap scheme of their wrapped key "
                                       "(`x25519+ml-kem-1024/v2` for a post-quantum wrap). Absent when every wrap "
                                       "is v1 (X25519)."},
            "thread_id": {"type": "string",
                          "description": "The conversation this message belongs to — the root message's "
                                         "uuid. Shards at threads/<thread_id[:2]>/<thread_id>/."},
            "seq": {"type": "integer", "minimum": 1,
                    "description": "Position within the thread (1 = root). Assigned by the operator at "
                                   "file time (the single writer), monotonic per thread."},
            "in_reply_to": {"type": "string",
                            "description": "Optional uuid of the parent message (for tree reconstruction)."},
            "created_at": {"type": "string",
                           "description": "ISO date/datetime the message was sent."},
        },
        "required": ["sender", "recipients", "sealed_body", "wrapped_keys", "thread_id", "seq",
                     "created_at"],
    },
}

RECEIPT_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "receipt",
    "label": "Receipt",
    "description": (
        "A recipient's view of one thread — filed + updated by the messenger operator. Doubles as the "
        "recipient's inbox index row: `subject`/`participants` denormalized for a cheap listing, "
        "`head_seq` the thread's latest seq and `last_seq_seen` this recipient's read cursor (unread = "
        "head_seq − last_seq_seen). One per (recipient, thread), re-filed in place on each send + on "
        "mark-read. Rebuildable from threads/ — a cache with authority, never the truth. Book-local."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "recipient": {"type": "string", "description": "Whose view this is (ss58)."},
            "thread_id": {"type": "string", "description": "The thread this receipt indexes."},
            "subject": {"type": "string", "description": "Denormalized thread subject for inbox listing."},
            "participants": {"type": "array", "items": {"type": "string"},
                             "description": "Thread membership (ss58) — the authz set for reading the "
                                            "thread. A reader must be in it."},
            "head_seq": {"type": "integer", "minimum": 0,
                         "description": "The thread's latest seq (bumped on every send)."},
            "last_seq_seen": {"type": "integer", "minimum": 0,
                              "description": "This recipient's read cursor. unread = head_seq − this."},
            "updated_at": {"type": "string", "description": "ISO — for inbox ordering."},
        },
        "required": ["recipient", "thread_id", "participants", "head_seq", "last_seq_seen", "updated_at"],
    },
}


def define_message_types(book, *, key: bytes, signer) -> None:
    """Idempotently define the `message` + `receipt` book-local types into the messages book's
    `/.ytypes/` (define once so yObjs validate local-first). Safe to call on every cold start.
    Register-or-UPGRADE (`local_type_state`): a book holding an OLDER same-major copy (message 1.0.0) is
    superseded, so a v2 message's `schemes` validates; a current, newer or other-major copy is left alone."""
    from .book_local_types import TYPE_ABSENT, TYPE_STALE, local_type_state
    for name, doc in (("message", MESSAGE_LOCAL_TYPE), ("receipt", RECEIPT_LOCAL_TYPE)):
        if local_type_state(book, doc, key=key) in (TYPE_ABSENT, TYPE_STALE):
            define_local_type(book, doc, key=key, signer=signer)


# --- builders (server-side rebuild — a client-shaped yObj is never trusted) -----------------------

#: a v2 wrap of a 32-byte per-message key: 1,664 bytes (as mnem-core's mail and the post office drain check)
V2_MESSAGE_WRAP_LEN = 1664


def wrap_is_v2(wrapped_keys: Optional[dict], schemes: Optional[dict], address: str) -> bool:
    """True only when `address`'s wrap is LABELLED v2 (`schemes`) AND its blob is one (the hybrid magic and the exact
    v2 length of a wrapped 32-byte key): a cleartext label alone is never trusted. What a messenger service checks
    before filing a message to a member that carries a PQ-seed entry."""
    import base64
    import binascii

    from .keywrap import WRAP_SCHEME_V2, wrap_scheme_of
    if (schemes or {}).get(address) != WRAP_SCHEME_V2:
        return False
    try:
        blob = base64.b64decode(str((wrapped_keys or {}).get(address) or ""), validate=True)
    except (binascii.Error, ValueError):
        return False
    return wrap_scheme_of(blob) == WRAP_SCHEME_V2 and len(blob) == V2_MESSAGE_WRAP_LEN


def build_message(sender: str, recipients: list, *, created_at: str, sealed_body: str, wrapped_keys: dict,
                  thread_id: str, seq: int, subject: Optional[str] = None,
                  in_reply_to: Optional[str] = None, nonce: str = "", name: Optional[str] = None,
                  label: Optional[str] = None, description: Optional[str] = None,
                  uuid: Optional[str] = None, schemes: Optional[dict] = None) -> dict:
    """Build a `/ytypes/message/` yObj. `schemes` (message 1.1.0, from `seal_message`) names each v2 wrap: every
    key must be an address with a wrapped key, every value a known scheme; empty or absent is omitted. Enforces DELIVERABILITY (every recipient has a wrapped key — else
    they could never open it) and a valid `seq` (≥1). Sealed fields are carried through VERBATIM (opaque
    ciphertext the builder never inspects). The uuid is deterministic in (sender, recipients, created_at,
    subject, nonce) so it equals the sender's seal `context`; `seq` is NOT in the uuid (it is
    operator-assigned). Validate against the book-local resolver before filing (`file_message` does)."""
    if not sender:
        raise ValueError("sender is required")
    if not recipients:
        raise ValueError("at least one recipient is required")
    if not created_at or len(created_at) < 10:
        raise ValueError("created_at is required — an ISO date (YYYY-MM-DD…)")
    if not sealed_body:
        raise ValueError("sealed_body is required (the E2E-sealed body)")
    if not thread_id:
        raise ValueError("thread_id is required")
    if not isinstance(seq, int) or seq < 1:
        raise ValueError("seq must be an integer ≥ 1 (operator-assigned position in the thread)")
    missing = [r for r in recipients if r not in (wrapped_keys or {})]
    if missing:
        raise ValueError(f"undeliverable: no wrapped key for recipient(s) {missing}")
    if schemes is not None:
        from .keywrap import WRAP_SCHEME_V1, WRAP_SCHEME_V2
        if not isinstance(schemes, dict):
            raise ValueError("schemes must be an object (address -> wrap scheme)")
        stray = [a for a in schemes if a not in (wrapped_keys or {})]
        if stray:
            raise ValueError(f"schemes names {stray}, which have no wrapped key in this message")
        if any(v not in (WRAP_SCHEME_V1, WRAP_SCHEME_V2) for v in schemes.values()):
            raise ValueError("schemes holds an unknown wrap scheme")

    uuid = uuid or message_uuid(sender, recipients, created_at, subject, nonce)
    yobj: dict = {
        "ytype": MESSAGE_YTYPE,
        "ytype_label": "Message",
        "name": name or f"message-{uuid}",
        "label": label or (subject or f"message from {sender}"),
        "description": description or f"message from {sender} to {', '.join(recipients)}",
        "uuid": uuid,
        "sender": sender,
        "recipients": list(recipients),
        "sealed_body": sealed_body,
        "wrapped_keys": dict(wrapped_keys),
        "thread_id": thread_id,
        "seq": seq,
        "created_at": created_at,
        "graph": [],
    }
    if subject is not None:
        yobj["subject"] = subject
    if in_reply_to is not None:
        yobj["in_reply_to"] = in_reply_to
    if schemes:
        yobj["schemes"] = dict(schemes)
    return yobj


def receipt_uuid(recipient: str, thread_id: str) -> str:
    """Deterministic in (recipient, thread) — so re-filing a receipt supersedes the same leaf in place."""
    return str(uuid5(_MESSAGE_UUID_NAMESPACE, f"receipt:{recipient}:{thread_id}"))


def build_receipt(recipient: str, thread_id: str, *, participants: list, head_seq: int,
                  last_seq_seen: int, updated_at: str, subject: Optional[str] = None,
                  name: Optional[str] = None, label: Optional[str] = None,
                  description: Optional[str] = None) -> dict:
    """Build a `/ytypes/receipt/` yObj — one recipient's view of one thread. `last_seq_seen` is clamped to
    `head_seq` (a reader can't have seen past the head). uuid deterministic in (recipient, thread)."""
    if not recipient:
        raise ValueError("recipient is required")
    if not thread_id:
        raise ValueError("thread_id is required")
    if recipient not in (participants or []):
        raise ValueError("recipient must be among the thread participants")
    if head_seq < 0 or last_seq_seen < 0:
        raise ValueError("head_seq and last_seq_seen must be ≥ 0")
    last_seq_seen = min(last_seq_seen, head_seq)
    uuid = receipt_uuid(recipient, thread_id)
    yobj: dict = {
        "ytype": RECEIPT_YTYPE,
        "ytype_label": "Receipt",
        "name": name or f"receipt-{uuid}",
        "label": label or (subject or f"thread {thread_id}"),
        "description": description or f"{recipient}'s view of thread {thread_id}",
        "uuid": uuid,
        "recipient": recipient,
        "thread_id": thread_id,
        "participants": list(participants),
        "head_seq": head_seq,
        "last_seq_seen": last_seq_seen,
        "updated_at": updated_at,
        "graph": [],
    }
    if subject is not None:
        yobj["subject"] = subject
    return yobj


def unread(receipt: dict) -> int:
    """Unread count for a receipt row — head_seq − last_seq_seen, floored at 0."""
    return max(0, int(receipt.get("head_seq", 0)) - int(receipt.get("last_seq_seen", 0)))


# --- shard paths (the one derivation the service files at AND reads from) --------------------------

def safe_segment(value: str, what: str = "value") -> str:
    """`value` as ONE path segment, or ValueError: a non-empty string of at most 128 characters with no `/` or `\\`, no
    control or NUL character, and not `.` or `..`. A client-supplied address or id built into a path unchecked could
    file under (or read from) another recipient's or thread's prefix."""
    if (not isinstance(value, str) or not value or len(value) > 128 or value in (".", "..")
            or any(c in "/\\" or ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError(f"{what} is not a safe path segment")
    return value


def message_shard_path(thread_id: str, seq: int, uuid: str) -> str:
    """`threads/<thread_id[:2]>/<thread_id>/<NNNN>-<uuid>.yobj` — hash-prefixed by thread, ordered by
    zero-padded `seq` within it, so a thread reads as one sorted prefix and top-level `threads/` stays
    sharded."""
    safe_segment(thread_id, "thread_id")
    safe_segment(uuid, "uuid")
    return f"/threads/{thread_id[:2]}/{thread_id}/{seq:04d}-{uuid}.yobj"


def thread_prefix(thread_id: str) -> str:
    """The prefix a GET /thread walks (all messages in the thread, seq-ordered by name)."""
    safe_segment(thread_id, "thread_id")
    return f"/threads/{thread_id[:2]}/{thread_id}/"


def receipt_shard_path(recipient: str, thread_id: str) -> str:
    """`receipts/<recipient>/<thread_id[:2]>/<thread_id>.yobj` — one per (recipient, thread); the
    recipient's inbox is the walk of `receipts/<recipient>/`."""
    safe_segment(recipient, "recipient")
    safe_segment(thread_id, "thread_id")
    return f"/receipts/{recipient}/{thread_id[:2]}/{thread_id}.yobj"


def inbox_prefix(recipient: str) -> str:
    """The prefix a GET /inbox walks — this recipient's receipts (bounded by threads they're in)."""
    safe_segment(recipient, "recipient")
    return f"/receipts/{recipient}/"


# --- file helpers (validate against the book-local resolver, then file at the shard path) ----------

@attributed
def file_message(book, yobj: dict, *, key: bytes, signer, file_arikuri: bool = True) -> dict:
    """Validate a `message` yObj against the book-local resolver and file it at its shard path. Returns
    `{path, kuri, uuid, thread_id, seq, root_kuri}`. The operator's write; the caller anchors the batch."""
    validate_yobj(yobj, strict=True, require_schema=True, load=book_local_resolver(book, key=key))
    path = message_shard_path(yobj["thread_id"], yobj["seq"], yobj["uuid"])
    kuri = book.file(path, json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode(),
                     key=key, signer=signer, ytype=MESSAGE_YTYPE, file_arikuri=file_arikuri)
    return {"path": path, "kuri": kuri, "uuid": yobj["uuid"], "thread_id": yobj["thread_id"],
            "seq": yobj["seq"], "root_kuri": book.root_kuri}


@attributed
def file_receipt(book, yobj: dict, *, key: bytes, signer, file_arikuri: bool = True) -> dict:
    """Validate a `receipt` yObj and file (or re-file) it at its per-(recipient, thread) path. Returns
    `{path, kuri, uuid, root_kuri}`."""
    validate_yobj(yobj, strict=True, require_schema=True, load=book_local_resolver(book, key=key))
    path = receipt_shard_path(yobj["recipient"], yobj["thread_id"])
    kuri = book.file(path, json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode(),
                     key=key, signer=signer, ytype=RECEIPT_YTYPE, file_arikuri=file_arikuri)
    return {"path": path, "kuri": kuri, "uuid": yobj["uuid"], "root_kuri": book.root_kuri}


# --- read helpers (the service mediates every read from these) -------------------------------------

def thread_messages(book, thread_id: str, *, key: bytes) -> list:
    """Every message in a thread, seq-ordered (the leaf names sort by zero-padded seq). The operator
    reads these to serve GET /thread (the client decrypts) and to assign the next `seq`."""
    pfx = thread_prefix(thread_id)
    paths = sorted(p for p, _k in book.walk() if p.startswith(pfx) and p.endswith(".yobj"))
    return [read_record(book, p, key=key) for p in paths]


def thread_head_seq(book, thread_id: str, *, key: bytes) -> int:
    """The thread's current highest `seq` (0 if the thread does not exist yet). The next message is
    `head + 1` — assigned by the operator, the single writer, so no two messages share a seq."""
    return max((int(r.get("seq", 0)) for r in thread_messages(book, thread_id, key=key)), default=0)


def thread_participants(messages: list) -> set:
    """Everyone who has sent or been addressed in a thread — the authz set for reading it."""
    who: set = set()
    for r in messages:
        who.add(r.get("sender"))
        who.update(r.get("recipients", []))
    who.discard(None)
    return who


def inbox_receipts(book, recipient: str, *, key: bytes) -> list:
    """A recipient's inbox — their receipt rows (one per thread they're in), most-recently-updated first."""
    pfx = inbox_prefix(recipient)
    paths = [p for p, _k in book.walk() if p.startswith(pfx) and p.endswith(".yobj")]
    rows = [read_record(book, p, key=key) for p in paths]
    return sorted(rows, key=lambda r: r.get("updated_at", ""), reverse=True)


def read_receipt(book, recipient: str, thread_id: str, *, key: bytes):
    """One recipient's receipt for a thread, or None if they have none (not a participant)."""
    try:
        return read_record(book, receipt_shard_path(recipient, thread_id), key=key)
    except NotInTree:
        return None
