"""The `api_participant` yType — a book-level, deposit-only identity managed OFF-CHAIN.

The substrate lane (actants / listeners) is the source of truth for access, gated on-chain by the
scribe set. But a post office also wants a lighter, PUBLIC lane: a newsletter bot, a form, a partner
service that should be able to DROP a message into a mailbox without being enrolled on the chain. This
is that lane — an API key pair the book OWNER mints and revokes by filing/tombstoning a yObj in their
OWN book. No chain extrinsic, no scribe-set enrollment: participants are "managed on the book level,
not the chain level".

It is deliberately NARROW — WRITE-ONLY, deposit-only. An API participant may deposit mail
(`filer="mail"`) and nothing else; it can never READ (decryption still needs the on-chain listener set
plus the recipient's private key) and never touch any other filer. The ingest edge enforces both walls
(see `index.uploads`). So the chain stays the sole source of truth for who can READ.

Secret handling follows the no-secrets-in-yObj rule of `content.credential`: the record stores only a
`key_hash` (sha256 of a high-entropy random secret), never the secret. `mint_api_participant` returns
the secret ONCE (shown to the participant, stored nowhere); `verify_api_key` constant-time-compares a
presented secret's hash against the stored one (the `hmac.compare_digest` discipline `intake` uses).
Records are filed at the deterministic path `/participants/<key_id>.yobj`, so verification is an O(1)
read by key_id — no folder scan.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets as _secrets

from typing import Optional
from uuid import UUID, uuid5

API_PARTICIPANT_YTYPE = "/ytypes/api_participant/"
_API_PARTICIPANT_UUID_NAMESPACE = UUID("d1e2f3a4-5b6c-4d7e-8f90-1a2b3c4d5e6f")

PARTICIPANTS_PREFIX = "/participants/"
API_PARTICIPANT_STATUSES = ("active", "revoked")
# The closed scope vocabulary. The API lane is WRITE-ONLY by design — a read scope would need the chain
# listener set, which is exactly what this lane deliberately avoids. `deposit` = drop mail into a mailbox
# (the post office lane); `stream` = the Live app's streamer WRITE lane (file stream_session yObjs on the
# streamer's own book without a chain seat). Each scope maps to exactly ONE write filer below.
API_PARTICIPANT_SCOPES = ("deposit", "stream")
# The closed filer↔scope binding for the API lane — the ONLY filers an api_participant may write, and the
# scope each requires. A key with `deposit` may write ONLY `mail`; a key with `stream` may write ONLY
# `stream`. NEVER a read (reads are chain-listener-gated GET routes that don't accept an api_key). The
# ingest edge (`index.uploads._authorize_api`) enforces this map — the write-only wall.
API_FILER_SCOPES = {"mail": "deposit", "stream": "stream"}


def participant_path(key_id: str) -> str:
    """The participant leaf's deterministic path — `/participants/<key_id>.yobj`. `key_id` is a public
    handle (not the secret), so verification reads the record directly by the presented key_id."""
    if not key_id or "/" in key_id:
        raise ValueError("key_id must be a non-empty handle without '/'")
    return f"{PARTICIPANTS_PREFIX}{key_id}.yobj"


def hash_secret(secret: str) -> str:
    """The stored non-secret fingerprint of an API secret — sha256 hex. The secret is high-entropy
    (256 bits, `token_urlsafe`), so a plain fast hash is right (no password KDF needed): an attacker
    with the hash still can't feasibly reverse or brute-force a full-entropy random token."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


# The book-local api_participant type. `define_local_type` files this into the mailbox book's
# /.ytypes/; a participant yObj then validates against (base ⊕ api_participant) via the book resolver.
API_PARTICIPANT_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "api_participant",
    "label": "API Participant",
    "description": (
        "A book-level, deposit-only API identity — the public lane into a mailbox, managed off-chain "
        "by the book owner. `participant_id` is the sender identity a deposit is stamped as "
        "(`api:<participant_id>`); `key_id` is the public lookup handle; `key_hash` is the sha256 of "
        "the secret (NEVER the secret). `scopes` ⊆ {deposit} (write-only by design); status "
        "active→revoked (revoke = re-file with status=revoked). Permanent messaging infrastructure, "
        "book-local (no global schema, no YIP)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "participant_id": {"type": "string",
                               "description": "The identity a deposit by this key is attributed to — "
                                              "the mail `sender` becomes `api:<participant_id>`."},
            "key_id": {"type": "string",
                       "description": "Public lookup handle for the key (not the secret). The "
                                      "participant presents it alongside the secret; the record lives "
                                      "at /participants/<key_id>.yobj."},
            "key_hash": {"type": "string",
                         "description": "sha256 hex of the API secret — the non-secret fingerprint. "
                                        "The secret itself is shown once at mint and stored nowhere."},
            "scopes": {"type": "array", "items": {"type": "string", "x:enum": list(API_PARTICIPANT_SCOPES)},
                       "description": "What the key may do — a closed vocabulary ⊆ {deposit}. "
                                      "Deposit-only by design; there is no read scope."},
            "status": {"type": "string", "x:enum": list(API_PARTICIPANT_STATUSES),
                       "description": "active → revoked. Revoke by re-filing the SAME leaf with "
                                      "status=revoked (a tombstone in the version trail)."},
            "rate_limit": {"type": "integer",
                           "description": "Optional deposits-per-window ceiling the relay MAY enforce."},
        },
        "required": ["participant_id", "key_id", "key_hash", "scopes", "status"],
    },
}


def build_api_participant(participant_id: str, key_id: str, key_hash: str, *,
                          scopes: tuple = ("deposit",), status: str = "active",
                          rate_limit: Optional[int] = None, name: Optional[str] = None,
                          label: Optional[str] = None, description: Optional[str] = None,
                          uuid: Optional[str] = None) -> dict:
    """Build an `/ytypes/api_participant/` yObj (book-local). Enforces the closed `status` + `scopes`
    vocabularies (jsonschema can't — x:enum hints) and the NEVER-a-secret rule (`key_hash` only). The
    uuid is deterministic in `key_id` so re-filing (e.g. to revoke) supersedes the same leaf."""
    if status not in API_PARTICIPANT_STATUSES:
        raise ValueError(f"status={status!r} not in {API_PARTICIPANT_STATUSES}")
    if not participant_id:
        raise ValueError("participant_id is required (the identity deposits are attributed to)")
    if ":" in participant_id:
        # deposits are stamped `api:<participant_id>`; a ':' would let a handle nest/spoof that
        # namespace (e.g. `api:5Ff…` reading like a bare ss58). Keep the handle colon-free.
        raise ValueError("participant_id must not contain ':' (it namespaces the api:<id> sender stamp)")
    if not key_id:
        raise ValueError("key_id is required (the public lookup handle)")
    if not key_hash:
        raise ValueError("key_hash is required (sha256 of the secret — never the secret itself)")
    bad = [s for s in scopes if s not in API_PARTICIPANT_SCOPES]
    if bad:
        raise ValueError(f"scope(s) {bad} not in {API_PARTICIPANT_SCOPES}")

    yobj: dict = {
        "ytype": API_PARTICIPANT_YTYPE,
        "ytype_label": "API Participant",
        "name": name or f"api-{participant_id}",
        "label": label or f"{participant_id} ({status})",
        "description": description or f"deposit-only API participant {participant_id} [{status}]",
        "uuid": uuid or str(uuid5(_API_PARTICIPANT_UUID_NAMESPACE, key_id)),
        "participant_id": participant_id,
        "key_id": key_id,
        "key_hash": key_hash,
        "scopes": list(scopes),
        "status": status,
        "graph": [],
    }
    if rate_limit is not None:
        yobj["rate_limit"] = int(rate_limit)
    return yobj


def mint_api_participant(participant_id: str, *, scopes: tuple = ("deposit",),
                         rate_limit: Optional[int] = None) -> tuple:
    """Mint a fresh API key for `participant_id`. Returns `(secret, key_id, yobj)` — the SECRET is
    returned once (hand it to the participant; it is stored nowhere) and only its hash lives in the
    yObj. The book owner files the returned yObj into the mailbox book (`file_api_participant`)."""
    secret = _secrets.token_urlsafe(32)          # ~256 bits of entropy
    key_id = _secrets.token_hex(8)               # public, non-guessable lookup handle
    yobj = build_api_participant(participant_id, key_id, hash_secret(secret),
                                 scopes=scopes, rate_limit=rate_limit)
    return secret, key_id, yobj


def file_api_participant(book, yobj: dict, *, key: bytes, signer, file_arikuri: bool = True) -> str:
    """File (or re-file, e.g. to revoke) a participant yObj at `/participants/<key_id>.yobj`. Validates
    against the book-local resolver first, then writes the sealed leaf. Returns the leaf kuri."""
    from content.book_local_types import book_local_resolver
    from content.schema import validate_yobj
    validate_yobj(yobj, strict=True, require_schema=True, load=book_local_resolver(book, key=key))
    path = participant_path(yobj["key_id"])
    return book.file(path, json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode(),
                     key=key, signer=signer, ytype=API_PARTICIPANT_YTYPE, file_arikuri=file_arikuri)


def revoke_api_participant(book, key_id: str, *, key: bytes, signer, file_arikuri: bool = True) -> Optional[str]:
    """Revoke a key: read the participant, re-file the SAME leaf with status=revoked (a tombstone in
    the version trail). Returns the new leaf kuri, or None if the key_id was never filed."""
    from content.inspect import read_record
    from content.navigate import NotInTree
    try:
        rec = read_record(book, participant_path(key_id), key=key)
    except NotInTree:
        return None
    rec["status"] = "revoked"
    rec["label"] = f"{rec.get('participant_id')} (revoked)"
    return file_api_participant(book, rec, key=key, signer=signer, file_arikuri=file_arikuri)


def check_api_key(record: Optional[dict], presented_secret: str, *,
                  require_scope: str = "deposit") -> Optional[dict]:
    """The pure API-lane gate over a participant record (a dict) and a presented secret — the ONE place
    the accept/deny logic lives, so the book-backed path (`verify_api_key`) and the index-projection path
    (`index.runtime`) can never diverge. Returns the record iff it exists, is `active`, carries
    `require_scope` (the scope the requested write filer needs — `deposit` for mail, `stream` for the Live
    write lane; see `API_FILER_SCOPES`), and the secret's hash matches (constant-time). Returns None on ANY
    failure — absent, revoked, wrong scope, wrong secret are indistinguishable (no oracle). NEVER admits a
    read: the caller ALSO gates the filer against `API_FILER_SCOPES` (the write-only wall)."""
    if not record:
        return None
    if record.get("status") != "active":
        return None
    if require_scope not in (record.get("scopes") or []):
        return None
    if not hmac.compare_digest(record.get("key_hash", ""), hash_secret(presented_secret)):
        return None
    return record


def verify_api_key(book, key_id: str, presented_secret: str, *, key: bytes,
                   require_scope: str = "deposit") -> Optional[dict]:
    """The book-backed API-lane gate: resolve `key_id` in THIS book (unsealing its `/participants/` leaf —
    needs the content key) and check the presented secret via `check_api_key` for `require_scope` (the
    scope the requested write filer needs — see `API_FILER_SCOPES`). Used where the content key is held
    (the operator/drain side). The keyless index edge instead verifies against a PROJECTION of the same
    record (see `index.runtime`), running the identical `check_api_key`."""
    from content.inspect import read_record
    from content.navigate import NotInTree
    try:
        rec = read_record(book, participant_path(key_id), key=key)
    except NotInTree:
        return None
    return check_api_key(rec, presented_secret, require_scope=require_scope)
