"""mnempass sign-in for the chain console (docs/chain-console-plan.md, F2.1).

The console proves that the person driving it holds one of THIS machine's own addresses (the
`identities_here` records: a vault deployment's active identity, a local arann's custodian). It never sees a
key. The flow:

1. The page asks for a challenge for one address. The console refuses an address that is not here, and
   otherwise issues a one-time text naming the console, this machine, the console's origin, the address,
   a random nonce and an expiry two minutes away.
2. The page asks the mnempass extension to `signRaw` that text (the person approves in its popup).
3. The console checks the sr25519 signature against the address over the bare bytes or the extension's
   `<Bytes>…</Bytes>` wrapping. The nonce is CONSUMED before anything else is checked, so a challenge is
   good for one attempt whatever its outcome.
4. On success it opens a session: an unguessable token held in memory, sent as an HttpOnly, SameSite=Strict
   cookie. A session ends on sign-out, when the console restarts, after 12 hours idle, or 24 hours after
   it began.

The verifier imports `substrateinterface` lazily: arann's venv has it, the physical venv does not. Without
it, `substrate_verifier()` returns None and sign-in says so; every read page still works.
"""
from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional, Protocol

PURPOSE = "mnem archivist console sign-in"
CHALLENGE_TTL = 120.0
IDLE = 12 * 3600.0
LIFETIME = 24 * 3600.0
MAX_CHALLENGES = 64
MAX_SESSIONS = 32


class Verifier(Protocol):
    def __call__(self, address: str, message: bytes, signature: str) -> bool: ...


class SignInError(Exception):
    """A sign-in refused; the message is safe to show on the page."""


def wrapped(message: bytes) -> bytes:
    """What a Polkadot-style extension's signRaw actually signs for `type: 'bytes'`."""
    return b"<Bytes>" + message + b"</Bytes>"


def substrate_verifier() -> Optional[Verifier]:
    """The real sr25519 check, or None when `substrateinterface` is not installed in this venv."""
    try:
        from substrateinterface import Keypair  # noqa: PLC0415 (lazy: the physical venv lacks it)
    except ImportError:
        return None

    def verify(address: str, message: bytes, signature: str) -> bool:
        try:
            kp = Keypair(ss58_address=address)
        except Exception:  # noqa: BLE001 — a malformed address fails closed
            return False
        sig = signature.strip()
        if not sig.startswith("0x"):
            sig = "0x" + sig
        # substrate-interface 1.8's Keypair.verify already retries with the <Bytes> wrapping; this loop
        # keeps the console right on a strict verifier too (the Reading Room's signing.py notes both exist).
        for data in (message, wrapped(message)):
            try:
                if kp.verify(data, sig):
                    return True
            except Exception:  # noqa: BLE001 — a malformed signature fails closed
                return False
        return False

    return verify


@dataclass
class Challenge:
    address: str
    message: bytes
    expires: float


@dataclass
class Session:
    address: str
    started: float
    seen: float


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SignIn:
    """Challenges and sessions, in memory only. Thread-safe: the server is a ThreadingHTTPServer."""

    def __init__(self, *, machine: str, origin: Callable[[], str], verifier: Optional[Verifier],
                 clock: Callable[[], float]):
        self.machine, self.origin, self.verifier, self.clock = machine, origin, verifier, clock
        self._challenges: dict[str, Challenge] = {}
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return self.verifier is not None

    def challenge(self, address: str, allowed: set[str]) -> tuple[str, bytes]:
        if not self.available:
            raise SignInError("sign-in needs substrate-interface: run the console with arann's venv")
        if address not in allowed:
            raise SignInError("that address is not one of this machine's identities")
        now = self.clock()
        nonce = secrets.token_hex(16)
        message = "\n".join((PURPOSE, f"machine: {self.machine}", f"console: {self.origin()}",
                             f"address: {address}", f"nonce: {nonce}",
                             f"expires: {_iso(now + CHALLENGE_TTL)}")).encode()
        with self._lock:
            for k in [k for k, c in self._challenges.items() if c.expires <= now]:
                del self._challenges[k]
            if len(self._challenges) >= MAX_CHALLENGES:
                raise SignInError("too many sign-ins waiting; try again in a couple of minutes")
            self._challenges[nonce] = Challenge(address, message, now + CHALLENGE_TTL)
        return nonce, message

    def verify(self, nonce: str, address: str, signature: str, allowed: set[str]) -> str:
        """A session token, or SignInError. The nonce is spent first, whatever happens next."""
        with self._lock:
            ch = self._challenges.pop(nonce, None)
        if ch is None:
            raise SignInError("that sign-in request is unknown or already used; start again")
        if self.clock() >= ch.expires:
            raise SignInError("that sign-in request expired; start again")
        if ch.address != address:
            raise SignInError("the signature is for a different address than the request")
        if address not in allowed:          # asked again: the records may have changed in two minutes
            raise SignInError("that address is not one of this machine's identities")
        if not self.verifier or not self.verifier(address, ch.message, signature):
            raise SignInError("the signature does not match the address")
        now = self.clock()
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._expire(now)
            while len(self._sessions) >= MAX_SESSIONS:   # drop the oldest; nobody is locked out by a pile-up
                del self._sessions[min(self._sessions, key=lambda k: self._sessions[k].seen)]
            self._sessions[token] = Session(address, now, now)
        return token

    def _expire(self, now: float) -> None:
        for k in [k for k, s in self._sessions.items() if now - s.seen >= IDLE or now - s.started >= LIFETIME]:
            del self._sessions[k]

    def who(self, token: Optional[str], *, touch: bool = True) -> Optional[str]:
        """The signed-in address for this token (touching its idle clock unless `touch` is False); None when
        there is no live one."""
        if not token:
            return None
        now = self.clock()
        with self._lock:
            self._expire(now)
            s = self._sessions.get(token)
            if s is None:
                return None
            if touch:
                s.seen = now
            return s.address

    def sign_out(self, token: Optional[str]) -> None:
        if token:
            with self._lock:
                self._sessions.pop(token, None)
