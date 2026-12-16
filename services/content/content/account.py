"""The `stream_account` yType — a book-level, PASSWORD-authenticated streamer identity, off-chain.

The loops app (PLAT-2, home loops.mnem.com) lets a streamer SIGN IN with email + password and a public
username, then go live. That identity is modeled — like everything in mnem — as sealed yObjs in a mnembook
on a channel (never a side user DB): the `content.book_local_types` precedent, exactly as `api_participant`
does. A streamer NEVER gets a chain seat; one operator sr25519 key does all chain writes on their behalf,
and public WATCHING needs no account at all (the media server's stream GET is public — EP-3).

Two book-local yTypes live here:
  - `stream_account` (/accounts/<account_id>.yobj) — the login record: email + username + a password
    VERIFIER (never the password) + status.
  - `account_pointer` — the O(1) index leaves: /accounts/by-email/<blake3(email)>.yobj (login-by-email
    without leaking the plaintext email as a path segment) and /accounts/by-username/<username>.yobj
    (the username-uniqueness gate) — each a bare {account_id} redirect. Plus the owned-streams index at
    /accounts/<account_id>/streams/<stream_book_uuid>.yobj, so disabling an account can fan a revoke over
    every stream book it owns (a lone `owner_account_id` on each scattered stream card can't be enumerated
    from the accounts book).

PASSWORD VERIFIER — the one place `api_participant.hash_secret` (unsalted sha256) MUST NOT be reused: that
is safe only for the 256-bit machine api secrets, NOT a human-chosen password. Passwords get a real KDF:
scrypt (via `cryptography`, already a dep — no argon2 in the tree), a per-account 16-byte random salt, and
a server-side PEPPER mixed into the KDF input so a verifier-book dump alone is useless. The verifier is a
self-describing string `scrypt$n=..,r=..,p=..$k=<pepper_id>$<salt_b64>$<dk_b64>` — the cost AND the pepper
can be rotated without a schema change (`k=` names which pepper derived it, so a rotation can dual-verify).

UNIQUENESS IS A SERVICE-TIER INVARIANT, NOT A BOOK GUARANTEE. `book.file` is an unconditional write — there
is no compare-and-set / file-if-absent primitive in the content layer. The `by-username` pointer only makes
uniqueness *checkable*; it does not make concurrent signups safe. Because every account write goes through
the single login service (the one holder of the accounts-book key), that service MUST serialize signup
(per-username lock, read-then-file atomically) — this module gives the helpers, the service owns the lock.
"""
from __future__ import annotations

import hmac
import json
import secrets as _secrets
from base64 import b64decode, b64encode
from typing import Optional
from uuid import UUID, uuid4, uuid5

import blake3

from .inspect import read_record
from .navigate import NotInTree

STREAM_ACCOUNT_YTYPE = "/ytypes/stream_account/"
ACCOUNT_POINTER_YTYPE = "/ytypes/account_pointer/"
_STREAM_ACCOUNT_UUID_NAMESPACE = UUID("a7c1e5d2-3b4f-4a6c-9d8e-0f1a2b3c4d5e")

ACCOUNTS_PREFIX = "/accounts/"
STREAM_ACCOUNT_STATUSES = ("active", "disabled")
ACCOUNT_POINTER_KINDS = ("email", "username")

# scrypt cost — n=2^15 is ~tens of ms; tunable via the self-describing verifier string without a schema change.
_SCRYPT_N = 1 << 15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SALT_LEN = 16


# ---- identity helpers -----------------------------------------------------------------------------

def normalize_email(email: str) -> str:
    """The canonical login handle — lowercased + trimmed. Used for both account_id derivation and the
    by-email pointer key, so 'A@example.org ' and 'a@example.org' are the same account."""
    if not email or "@" not in email:
        raise ValueError("email must be a non-empty address")
    return email.strip().lower()


def new_account_id() -> str:
    """Mint a RANDOM surrogate account id (uuid4). Identity is deliberately INDEPENDENT of email/username
    (both mutable — an account can change either without moving its id, which is the primary key every
    reference hangs off: session bearers, the `api:<account_id>` write stamp, authored records, pointers).
    Random (not email-derived) also means a public account id — it rides in /avatar/<aid>, /verify?aid= —
    is UNGUESSABLE: there is no `uuid5(known_ns, email)` to recompute, so it is not an email-existence
    oracle. Colon/slash-free (uuid4 str is hex+dashes). Mint ONCE per signup, OUTSIDE any rebase-retried
    refile closure."""
    return str(uuid4())


def _shard2(account_id: str) -> str:
    """Two-level 2-hex shard prefix `<aa>/<bb>` from a uniform id/digest → ≤65536 leaf buckets, so no
    accounts folder ever exceeds the ~1000-entries design limit (the mnem ≤1000/folder rule). Short
    synthetic ids are padded so the shard is always two full segments (never an empty path part)."""
    h = (account_id.replace("-", "").lower() + "0000")[:4]
    return f"{h[0:2]}/{h[2:4]}"


def account_dir(account_id: str) -> str:
    """The sharded folder that holds an account and ALL its per-account records (the account leaf,
    verification, pins, sessions, owned-streams). Co-locating under one hash-sharded dir keeps every
    accounts folder bounded AND groups an account's state in one place."""
    if not account_id or "/" in account_id or ":" in account_id:
        raise ValueError("account_id must be a handle without '/' or ':'")
    return f"{ACCOUNTS_PREFIX}{_shard2(account_id)}/{account_id}"


def account_path(account_id: str) -> str:
    return f"{account_dir(account_id)}/account.yobj"


def by_email_path(email: str) -> str:
    """The login-by-email index leaf → account_id. Keyed by blake3(normalized_email) so the plaintext
    email is NEVER a path segment (no leakage), and hash-sharded so the by-email folder stays bounded.
    A mutable pointer: changing an email re-points here, leaving the account id fixed."""
    h = blake3.blake3(normalize_email(email).encode("utf-8")).hexdigest()
    return f"{ACCOUNTS_PREFIX}by-email/{_shard2(h)}/{h}.yobj"


def by_username_path(username: str) -> str:
    """The username-uniqueness index leaf → account_id. Sharded on blake3(username) (usernames are not
    uniform, so shard on their hash), leaf named by the raw username (public + constrained) for legibility.
    Presence == taken (checked by the single-writer login service). A mutable pointer: a rename re-points."""
    if not username or "/" in username:
        raise ValueError("username must be a non-empty handle without '/'")
    h = blake3.blake3(username.encode("utf-8")).hexdigest()
    return f"{ACCOUNTS_PREFIX}by-username/{_shard2(h)}/{username}.yobj"


def owned_stream_path(account_id: str, stream_book_uuid: str) -> str:
    """The owned-streams index leaf — one per stream book an account owns, so disable can enumerate + fan
    a revoke over every stream book. Lives under the account's sharded dir."""
    if not stream_book_uuid or "/" in stream_book_uuid:
        raise ValueError("stream_book_uuid must be a handle without '/'")
    return f"{account_dir(account_id)}/streams/{stream_book_uuid}.yobj"


# ---- password verifier (scrypt + rotatable pepper) ------------------------------------------------

def derive_verifier(password: str, *, pepper: bytes, pepper_id: str,
                    n: int = _SCRYPT_N, r: int = _SCRYPT_R, p: int = _SCRYPT_P) -> str:
    """Derive the self-describing scrypt verifier for a password. The PEPPER (a server secret, custodied in
    Secret Manager, NOT in the book) is mixed into the KDF input, so a verifier-book dump alone is useless.
    `pepper_id` names which pepper derived it, so peppers can rotate with dual-verify. Returns
    `scrypt$n=..,r=..,p=..$k=<pepper_id>$<salt_b64>$<dk_b64>`. NEVER stores the password."""
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    if not password:
        raise ValueError("password must be non-empty")
    if ":" in pepper_id or "$" in pepper_id:
        raise ValueError("pepper_id must not contain ':' or '$' (it is a field in the verifier string)")
    salt = _secrets.token_bytes(_SALT_LEN)
    dk = Scrypt(salt=salt, length=_SCRYPT_DKLEN, n=n, r=r, p=p).derive(password.encode("utf-8") + pepper)
    return (f"scrypt$n={n},r={r},p={p}$k={pepper_id}"
            f"${b64encode(salt).decode()}${b64encode(dk).decode()}")


def _parse_verifier(verifier: str) -> dict:
    """Parse the self-describing verifier string → {n,r,p,pepper_id,salt,dk}. Raises on a malformed string."""
    parts = verifier.split("$")
    if len(parts) != 5 or parts[0] != "scrypt":
        raise ValueError("verifier must be 'scrypt$n=..,r=..,p=..$k=<id>$<salt_b64>$<dk_b64>'")
    params = dict(kv.split("=", 1) for kv in parts[1].split(","))
    if not parts[2].startswith("k="):
        raise ValueError("verifier missing the pepper-id field 'k=<id>'")
    return {"n": int(params["n"]), "r": int(params["r"]), "p": int(params["p"]),
            "pepper_id": parts[2][2:], "salt": b64decode(parts[3]), "dk": b64decode(parts[4])}


def verify_password(password: str, verifier: str, *, pepper_for: "callable") -> bool:
    """Constant-time check of `password` against a stored `verifier`. `pepper_for(pepper_id) -> bytes|None`
    supplies the pepper the verifier names (supports rotation: the caller can map several ids). Returns
    False on ANY failure (bad string, unknown pepper, mismatch) — never raises to the auth path, never a
    timing oracle on the digest compare."""
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    try:
        v = _parse_verifier(verifier)
    except Exception:
        return False
    pepper = pepper_for(v["pepper_id"])
    if pepper is None:
        return False
    try:
        cand = Scrypt(salt=v["salt"], length=len(v["dk"]), n=v["n"], r=v["r"], p=v["p"]).derive(
            password.encode("utf-8") + pepper)
    except Exception:
        return False
    return hmac.compare_digest(cand, v["dk"])


def check_password(record: Optional[dict], presented_password: str, *, pepper_for: "callable") -> Optional[dict]:
    """The pure account gate — the ONE place accept/deny lives. Returns the record iff it exists, is
    `active`, and the password matches (constant-time). Returns None on ANY failure — absent, disabled, and
    wrong-password are indistinguishable (no enumeration oracle), mirroring `api_participant.check_api_key`."""
    if not record or record.get("status") != "active":
        return None
    if not verify_password(presented_password, record.get("verifier", ""), pepper_for=pepper_for):
        return None
    return record


# ---- the book-local yTypes ------------------------------------------------------------------------

STREAM_ACCOUNT_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "stream_account",
    "label": "Stream Account",
    "description": (
        "A book-level, password-authenticated streamer identity for the loops app (loops.mnem.com), managed "
        "OFF-CHAIN like api_participant — no chain seat. `account_id` = a RANDOM uuid4 surrogate (colon-free; "
        "reused as the api:<account_id> write stamp) — independent of email/username so both stay mutable; "
        "`email` is the unverified login handle; `username` is the public "
        "display handle (uniqueness via the by-username pointer, not schema); `verifier` is a self-describing "
        "scrypt string (NEVER the password); status active→disabled (disable = re-file + fan a revoke over "
        "the owned-streams index). Book-local (no YIP)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "account_id": {"type": "string",
                           "description": "Stable off-chain handle = a RANDOM uuid4 surrogate (independent of "
                                          "email/username). Reused as the api:<account_id> deposit stamp + "
                                          "per-stream participant_id; colon-free by construction."},
            "email": {"type": "string",
                      "description": "Normalized (lowercased/trimmed) login handle. UNVERIFIED — no "
                                     "email-ownership flow exists; never proof of ownership, v1 recovery is "
                                     "operator-run."},
            "username": {"type": "string",
                         "description": "Public display handle on loops.mnem.com. Uniqueness enforced by the "
                                        "by-username pointer leaf (single-writer service), NOT this schema."},
            "verifier": {"type": "string",
                         "description": "Self-describing scrypt verifier 'scrypt$n=..,r=..,p=..$k=<pepper_id>"
                                        "$<salt_b64>$<dk_b64>'. NEVER the password. Per-account salt + a "
                                        "server pepper mixed into the KDF input; cost + pepper are rotatable."},
            "status": {"type": "string", "x:enum": list(STREAM_ACCOUNT_STATUSES),
                       "description": "active → disabled. Disable = re-file this leaf AND fan revoke over the "
                                      "account's owned-streams index."},
            "created_at": {"type": "string", "description": "ISO-8601 …Z, the caller's clock at signup."},
            "profile": {"type": "object",
                        "description": "Optional self-declared display data (bio/timezone/avatar_kuri) — the "
                                       "principal PROFILE_FIELDS vocabulary; avatar is a kuri, never a URL."},
        },
        "required": ["account_id", "email", "username", "verifier", "status", "created_at"],
    },
}

ACCOUNT_POINTER_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "account_pointer",
    "label": "Account Pointer",
    "description": (
        "A bare redirect leaf that indexes a stream_account by a public handle. `kind=email` "
        "(/accounts/by-email/<blake3(email)>.yobj — O(1) login without leaking the email as a path) or "
        "`kind=username` (/accounts/by-username/<username>.yobj — the uniqueness gate) or `kind=stream` "
        "(/accounts/<account_id>/streams/<book_uuid>.yobj — the owned-streams index for disable/revoke "
        "fan-out). Payload is just the account_id it resolves to. Book-local (no YIP)."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "account_id": {"type": "string", "description": "The account this handle resolves to."},
            "handle": {"type": "string",
                       "description": "The literal indexed handle: blake3(email) hex, the username, or the "
                                      "stream book_uuid — lets a reader confirm the leaf without re-hashing."},
            "kind": {"type": "string", "x:enum": list(ACCOUNT_POINTER_KINDS) + ["stream"],
                     "description": "email | username | stream — which index this leaf belongs to."},
        },
        "required": ["account_id", "handle", "kind"],
    },
}


# ---- builders -------------------------------------------------------------------------------------

def build_stream_account(account_id: str, email: str, username: str, verifier: str, *,
                         status: str = "active", created_at: str, profile: Optional[dict] = None,
                         name: Optional[str] = None, label: Optional[str] = None,
                         description: Optional[str] = None, uuid: Optional[str] = None) -> dict:
    """Build a `/ytypes/stream_account/` yObj (book-local). Enforces the closed `status` vocab, the
    colon-free `account_id` rule (it stamps the api:<id> sender namespace), and the NEVER-the-password rule
    (`verifier` only). uuid is deterministic in account_id so a re-file (disable, profile edit) supersedes
    the same leaf."""
    if status not in STREAM_ACCOUNT_STATUSES:
        raise ValueError(f"status={status!r} not in {STREAM_ACCOUNT_STATUSES}")
    if ":" in account_id:
        raise ValueError("account_id must not contain ':' (it namespaces the api:<id> write stamp)")
    for f, v in (("account_id", account_id), ("email", email), ("username", username), ("verifier", verifier),
                 ("created_at", created_at)):
        if not v:
            raise ValueError(f"{f} is required")
    if not verifier.startswith("scrypt$"):
        raise ValueError("verifier must be a scrypt verifier string — never the plaintext password")
    yobj: dict = {
        "ytype": STREAM_ACCOUNT_YTYPE, "ytype_label": "Stream Account",
        "name": name or f"account-{username}",
        "label": label or f"{username} ({status})",
        "description": description or f"stream account {username} <{email}> [{status}]",
        "uuid": uuid or str(uuid5(_STREAM_ACCOUNT_UUID_NAMESPACE, account_id)),
        "account_id": account_id, "email": email, "username": username,
        "verifier": verifier, "status": status, "created_at": created_at,
        "graph": [],
    }
    if profile:
        yobj["profile"] = profile
    return yobj


def build_account_pointer(account_id: str, handle: str, kind: str, *, uuid: Optional[str] = None) -> dict:
    """Build a redirect pointer leaf (by-email / by-username / owned-stream). uuid is deterministic in
    (kind, handle) so re-filing supersedes in place."""
    if kind not in tuple(ACCOUNT_POINTER_KINDS) + ("stream",):
        raise ValueError(f"kind={kind!r} not in {tuple(ACCOUNT_POINTER_KINDS) + ('stream',)}")
    if not account_id or not handle:
        raise ValueError("account_id and handle are required")
    return {
        "ytype": ACCOUNT_POINTER_YTYPE, "ytype_label": "Account Pointer",
        "name": f"{kind}-pointer",
        "label": f"{kind}:{handle} -> {account_id}",
        "description": f"{kind} index leaf resolving {handle} to account {account_id}",
        "uuid": uuid or str(uuid5(_STREAM_ACCOUNT_UUID_NAMESPACE, f"{kind}:{handle}")),
        "account_id": account_id, "handle": handle, "kind": kind,
        "graph": [],
    }


# ---- define the types + file helpers (mirror api_participant) -------------------------------------

def define_account_types(book, *, key: bytes, signer, file_arikuri: bool = True) -> None:
    """File both book-local type definitions into the accounts book's /.ytypes/ (once, at book setup)."""
    from content.book_local_types import define_local_type
    define_local_type(book, STREAM_ACCOUNT_LOCAL_TYPE, key=key, signer=signer, file_arikuri=file_arikuri)
    define_local_type(book, ACCOUNT_POINTER_LOCAL_TYPE, key=key, signer=signer, file_arikuri=file_arikuri)


def _file(book, path: str, yobj: dict, ytype: str, *, key: bytes, signer, file_arikuri: bool) -> str:
    from content.book_local_types import book_local_resolver
    from content.schema import validate_yobj
    validate_yobj(yobj, strict=True, require_schema=True, load=book_local_resolver(book, key=key))
    return book.file(path, json.dumps(yobj, sort_keys=True, separators=(",", ":")).encode(),
                     key=key, signer=signer, ytype=ytype, file_arikuri=file_arikuri)


def file_stream_account(book, yobj: dict, *, key: bytes, signer, file_arikuri: bool = True) -> str:
    """File (or re-file — disable/edit) a stream_account at /accounts/<account_id>.yobj."""
    return _file(book, account_path(yobj["account_id"]), yobj, STREAM_ACCOUNT_YTYPE,
                 key=key, signer=signer, file_arikuri=file_arikuri)


def file_account_pointer(book, path: str, yobj: dict, *, key: bytes, signer, file_arikuri: bool = True) -> str:
    """File a redirect pointer leaf at the given index path (by_email_path / by_username_path /
    owned_stream_path)."""
    return _file(book, path, yobj, ACCOUNT_POINTER_YTYPE, key=key, signer=signer, file_arikuri=file_arikuri)


# ---- orchestration: signup / login (the login service wraps these) --------------------------------

class UsernameTaken(ValueError):
    """Signup rejected — the username already has a by-username pointer."""


class EmailRegistered(ValueError):
    """Signup rejected — an account already exists for this email."""


def _pointer_present(book, path: str, *, key: bytes) -> bool:
    try:
        read_record(book, path, key=key)
        return True
    except NotInTree:
        return False


def signup(book, email: str, username: str, password: str, *, pepper: bytes, pepper_id: str,
           key: bytes, signer, created_at: str, account_id: Optional[str] = None,
           file_arikuri: bool = True) -> dict:
    """Register a streamer account: mint (or accept a caller-minted) RANDOM account_id, DERIVE the scrypt
    verifier, and file the stream_account + the by-email and by-username pointer leaves. Returns the filed
    stream_account yObj.

    Pass `account_id` when the caller anchors inside a rebase-retried refile: the id must be minted ONCE
    (outside the closure) so a retry files the SAME account, never a duplicate. When omitted, one is minted
    here (fine for a single-shot caller).

    ⚠️ UNIQUENESS IS A SERVICE-TIER INVARIANT. This does a read-then-file uniqueness check, but `book.file`
    has no compare-and-set, so two concurrent signups could both pass the check. The caller (the single
    login service, the only holder of the accounts-book key) MUST serialize signup per-username so this
    runs atomically — the pointers make uniqueness CHECKABLE, the single writer makes it SAFE."""
    email = normalize_email(email)
    if _pointer_present(book, by_username_path(username), key=key):
        raise UsernameTaken(f"username {username!r} is taken")
    if _pointer_present(book, by_email_path(email), key=key):
        raise EmailRegistered("an account already exists for this email")
    account_id = account_id or new_account_id()
    verifier = derive_verifier(password, pepper=pepper, pepper_id=pepper_id)
    account = build_stream_account(account_id, email, username, verifier, created_at=created_at)
    file_stream_account(book, account, key=key, signer=signer, file_arikuri=file_arikuri)
    file_account_pointer(book, by_email_path(email),
                         build_account_pointer(account_id, blake3.blake3(email.encode()).hexdigest(), "email"),
                         key=key, signer=signer, file_arikuri=file_arikuri)
    file_account_pointer(book, by_username_path(username),
                         build_account_pointer(account_id, username, "username"),
                         key=key, signer=signer, file_arikuri=file_arikuri)
    return account


def login(book, email: str, password: str, *, pepper_for, key: bytes) -> "Optional[dict]":
    """Authenticate email+password against the accounts book: by-email pointer → stream_account →
    `check_password` (constant-time, active-only, no oracle). Returns the account record on success, else
    None (the service maps None to a uniform 401 and rate-limits). NEVER raises on a bad login."""
    try:
        ptr = read_record(book, by_email_path(email), key=key)
        account = read_record(book, account_path(ptr["account_id"]), key=key)
    except (NotInTree, KeyError):
        return None
    return check_password(account, password, pepper_for=pepper_for)


# ---- account recovery + pepper rotation -----------------------------------------------------------

def verifier_pepper_id(verifier: str) -> Optional[str]:
    """The pepper-id a stored verifier was derived under (its `k=<id>` field), or None if unparseable —
    so a caller can tell whether a verifier predates the ACTIVE pepper and needs lazy re-derivation."""
    try:
        return _parse_verifier(verifier)["pepper_id"]
    except Exception:
        return None


def reset_password(book, account_id: str, new_password: str, *, pepper: bytes, pepper_id: str,
                   key: bytes, signer, file_arikuri: bool = True) -> dict:
    """Set a NEW password for an existing account — re-derives the verifier under `pepper_id` and re-files
    the SAME account leaf (email / username / status / created_at / profile preserved). TWO uses:
    (1) OPERATOR RECOVERY — email is unverified, so v1 recovery is operator-run (an operator resets the
        password out-of-band; there is no email-link reset yet);
    (2) LAZY PEPPER ROTATION — on a successful login, re-run with the just-verified password under the
        ACTIVE pepper to migrate a verifier that was derived under a retired pepper (dual-verify rotation).
    Raises `NotInTree` if the account doesn't exist. The single-writer service serializes this like signup."""
    rec = read_record(book, account_path(account_id), key=key)
    verifier = derive_verifier(new_password, pepper=pepper, pepper_id=pepper_id)
    updated = build_stream_account(rec["account_id"], rec["email"], rec["username"], verifier,
                                   status=rec.get("status", "active"), created_at=rec["created_at"],
                                   profile=rec.get("profile"))
    file_stream_account(book, updated, key=key, signer=signer, file_arikuri=file_arikuri)
    return updated
