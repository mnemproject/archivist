"""Capability minting + verification (I-API): a short-TTL signed token granting read of ONE
`(book_uuid, kuri)`. The index MINTS a capability on an authorized resolve; the media server VERIFIES
it offline with the same key before serving the sealed bytes — so the byte path needs no per-request
index call, and the media server never re-derives the ACL. This is the gate-②→serving handoff in the
three-gate model.

Token format (deliberately portable, so the Rust media server can verify it):

    v1.<b64url(payload)>.<b64url(hmac_sha256(key, "v1." + b64url(payload)))>
    payload = compact, sorted-key JSON {"b": book_uuid, "exp": <unix seconds>, "k": kuri}
              (+ "v": "w" on a book WRITE capability — see `WRITE`; a read token has no `v`)

A capability proves "the index authorized this read until `exp`"; it is NOT a decryption grant — the
content key (keywrap) is the separate, real read boundary (gate ③).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Callable, Optional

_VERSION = "v1"
_MIN_KEY_LEN = 16

# The BOOK-SCOPE sentinel: a capability whose `k` is this authorizes every kuri in its book, not one.
#
# Why a book is the right (and only meaningful) scope. The chain ACL is BOOK-GRANULAR — a principal is a
# reader of a book or is not — so a token covering one book confers exactly the authority its holder
# already had, and `authorize_batch` already hands out that authority N objects at a time in a single
# call. And nothing finer would work anyway: objects are stored HASH-ADDRESSED under the book prefix
# (`<book>/blake3/<aa>/<bb>/<hex>`), so there is no sub-prefix corresponding to a logical folder to scope
# to. What it must NOT confer is LIST: an object grant is inert without knowing the kuri, so a
# book-scoped grant plus enumeration would newly disclose a book's shape. Readers learn their kuris from
# the tree, so no list is needed and none is granted.
#
# `*` is unforgeable as a kuri — a real one is `blake3://<hex>` — and `mint` REFUSES it as a per-object
# kuri, so the wildcard is reachable only through `mint_book`, behind the book ACL.
BOOK_SCOPE = "*"

# THE VERB. A capability without one is a READ grant — every token minted before verbs existed, and every
# read token since, byte-for-byte. `WRITE` is carried as `"v": "w"` and is minted only by `mint_book`
# behind the ACTANT gate (`Authorizer.authorize_write_prefix`): the media server's accept routes require it,
# which is what stops a listener's read token pushing bytes. An unknown verb fails verification outright
# rather than degrading to read, so a future verb can never be mistaken for a weaker one by an old reader.
READ = "r"
WRITE = "w"
_VERBS = (READ, WRITE)


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@dataclass(frozen=True)
class Capability:
    """A verified grant: read of `kuri` in `book_uuid`, valid until `exp` (unix seconds)."""

    book_uuid: str
    kuri: str
    exp: int
    verb: str = READ

    @property
    def book_scoped(self) -> bool:
        """True for a whole-book grant (`kuri` is the `BOOK_SCOPE` sentinel)."""
        return self.kuri == BOOK_SCOPE

    def covers(self, kuri: str) -> bool:
        """Does this capability authorize reading `kuri`? THE one place that question is answered, so a
        book-scoped token and a per-object token cannot drift into two different checks."""
        return self.book_scoped or self.kuri == kuri

    @property
    def allows_write(self) -> bool:
        """A WRITE grant — the one thing an accept route may take. A read token never is."""
        return self.verb == WRITE


class CapabilityError(Exception):
    """Invalid minting input (bad key or ttl)."""


class CapabilityMinter:
    """Mints + verifies capability tokens with a shared HMAC-SHA256 key (the media server holds the
    same key to verify offline). `clock` is injectable for testing."""

    def __init__(self, secret_key: bytes, *, clock: Callable[[], float] = time.time):
        if not isinstance(secret_key, (bytes, bytearray)) or len(secret_key) < _MIN_KEY_LEN:
            raise CapabilityError(f"secret_key must be >= {_MIN_KEY_LEN} bytes")
        self._key = bytes(secret_key)
        self._clock = clock

    def _sign(self, signing_input: str) -> str:
        return _b64u_encode(hmac.new(self._key, signing_input.encode("ascii"), hashlib.sha256).digest())

    def mint(self, book_uuid: str, kuri: str, *, ttl_seconds: int) -> str:
        if ttl_seconds <= 0:
            raise CapabilityError("ttl_seconds must be > 0")
        if kuri == BOOK_SCOPE:
            # The forgery guard. Without it the per-object route mints a WHOLE-BOOK grant for anyone who
            # asks for kuri `*`, and every caller of this method becomes a way around `mint_book`'s gate.
            raise CapabilityError(f"{BOOK_SCOPE!r} is the book-scope sentinel, not a kuri — use mint_book")
        exp = int(self._clock()) + int(ttl_seconds)
        payload = _b64u_encode(
            json.dumps({"b": book_uuid, "exp": exp, "k": kuri}, separators=(",", ":"), sort_keys=True)
            .encode("utf-8")
        )
        signing_input = f"{_VERSION}.{payload}"
        return f"{signing_input}.{self._sign(signing_input)}"

    def mint_book(self, book_uuid: str, *, ttl_seconds: int, verb: str = READ) -> str:
        """A BOOK-SCOPED capability: read of any kuri in `book_uuid` until `exp`.

        The caller has already made the book-level ACL decision — this only signs it. It exists because a
        per-object token costs a negotiation PER OBJECT, and a clone of a large book therefore paid one
        authorization round trip per object: on a live ledger almost every object
        fetched to open one book was individually authorized. A batch mint helped and then went stale
        mid-transfer; one book-scoped token makes the negotiation count independent of the object count and
        a renewal ONE call instead of N.

        No list — see `BOOK_SCOPE`. `verb=WRITE` makes it a book WRITE grant (`"v": "w"`): the caller has
        made the ACTANT decision. A READ grant carries no `v`, so it is byte-identical to one minted before
        verbs existed."""
        if ttl_seconds <= 0:
            raise CapabilityError("ttl_seconds must be > 0")
        if verb not in _VERBS:
            raise CapabilityError(f"unknown capability verb {verb!r}")
        exp = int(self._clock()) + int(ttl_seconds)
        body = {"b": book_uuid, "exp": exp, "k": BOOK_SCOPE}
        if verb == WRITE:
            body["v"] = WRITE
        payload = _b64u_encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        signing_input = f"{_VERSION}.{payload}"
        return f"{signing_input}.{self._sign(signing_input)}"

    def verify(self, token: str, *, now: Optional[float] = None) -> Optional[Capability]:
        """The `Capability` iff the token is well-formed, signed by THIS key, and unexpired; else None.
        Never raises on a bad token (a verifier handles untrusted input)."""
        try:
            version, payload, sig = token.split(".")
        except (ValueError, AttributeError):
            return None
        if version != _VERSION or not hmac.compare_digest(sig, self._sign(f"{version}.{payload}")):
            return None
        try:
            data = json.loads(_b64u_decode(payload).decode("utf-8"))
            book_uuid, kuri, exp = str(data["b"]), str(data["k"]), int(data["exp"])
            verb = str(data.get("v", READ))
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        if verb not in _VERBS:
            return None                          # an unknown verb is never read as a weaker one
        clock_now = self._clock() if now is None else now
        if clock_now >= exp:
            return None
        return Capability(book_uuid=book_uuid, kuri=kuri, exp=exp, verb=verb)
