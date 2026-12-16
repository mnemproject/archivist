"""Many seats in one drive: a seat PER SPACE (mnembyte.net, plan row A2).

A tenant drive has ONE seat (`MNEM_OPERATOR_MNEMONIC`): every book it serves is one that seat writes. A hosted
drive gives each space — a person's, an organisation's — its OWN seat, so a seat that leaks reaches one space,
and a space that leaves takes its seat's words with it.

- `SealedSeats` keeps each seat's secrets (its mnemonic and its X25519 pair, the one the key walk opens grants
  with) SEALED in a store (`state.KV`: objects in a bucket), under `seats/<address>`, with an index document
  listing the addresses. Sealing is a `Sealer`: `KmsSealer` (Cloud KMS, the live one — the drive never holds the
  key that opens a seat, only the right to ask KMS) or `AesSealer` (a local key; tests). The seat's ADDRESS is
  bound into the seal (associated data), so one seat's sealed words cannot be filed under another address, and
  opening checks the words make that address.
- `SeatMap` answers "which seat writes this book": the book must be bound to that channel on chain, and the
  channel's write ACL must name one of the drive's seats — ONE chain read per book, cached like a verdict.
  Each seat then has its own `GrantedBooks` (its verdicts, its principal, its collected keys).

Opened seats are held in memory; their words are never written anywhere unsealed, never logged.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from .state import KEEP, KV, Conflict, _cas

log = logging.getLogger("mnembyte.seats")

INDEX = "seats/index"


class SeatError(RuntimeError):
    """A seat that cannot be opened: missing, unsealable, or sealed under another address."""


class ChainUnreadable(RuntimeError):
    """The chain could not be read to say which seat writes a book, and nothing recent enough is remembered."""


# ---- sealing -----------------------------------------------------------------------------------------------

class Sealer(Protocol):
    def seal(self, plaintext: bytes, *, aad: bytes) -> bytes: ...
    def open(self, sealed: bytes, *, aad: bytes) -> bytes: ...


class AesSealer:
    """AES-256-GCM under a local key, the address as associated data. For tests, and for a drive whose operator
    keeps the sealing key in Secret Manager instead of KMS."""

    def __init__(self, key: bytes):
        if len(key) != 32:
            raise ValueError("the sealing key is 32 bytes")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self._aead = AESGCM(bytes(key))

    def seal(self, plaintext: bytes, *, aad: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._aead.encrypt(nonce, plaintext, aad)

    def open(self, sealed: bytes, *, aad: bytes) -> bytes:
        from cryptography.exceptions import InvalidTag
        try:
            return self._aead.decrypt(sealed[:12], sealed[12:], aad)
        except InvalidTag:
            raise SeatError("the seal does not open (wrong key, or sealed under another address)")


class KmsSealer:  # pragma: no cover — live wiring; the seam is exercised through AesSealer
    """Cloud KMS symmetric encrypt/decrypt over its REST API (google-auth only; no KMS client library), the
    address as additional authenticated data. `key_name` is the full CryptoKey resource name."""

    def __init__(self, key_name: str, *, session: Any = None):
        self.key_name = key_name
        if session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession
            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloudkms"])
            session = AuthorizedSession(creds)
        self.session = session

    def _call(self, verb: str, body: dict) -> dict:
        r = self.session.post(f"https://cloudkms.googleapis.com/v1/{self.key_name}:{verb}", json=body, timeout=20)
        if r.status_code != 200:
            raise SeatError(f"KMS {verb} answered {r.status_code}")
        return r.json()

    def seal(self, plaintext: bytes, *, aad: bytes) -> bytes:
        got = self._call("encrypt", {"plaintext": base64.b64encode(plaintext).decode(),
                                     "additionalAuthenticatedData": base64.b64encode(aad).decode()})
        return base64.b64decode(got["ciphertext"])

    def open(self, sealed: bytes, *, aad: bytes) -> bytes:
        got = self._call("decrypt", {"ciphertext": base64.b64encode(sealed).decode(),
                                     "additionalAuthenticatedData": base64.b64encode(aad).decode()})
        return base64.b64decode(got["plaintext"])


# ---- seats -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Seat:
    address: str
    signer: Any                 # the chain key (a substrate Keypair live): signs commits, delegations, the walk
    enc_private: bytes          # the X25519 pair grants are sealed to
    enc_public: bytes

    def __repr__(self) -> str:  # never the secrets, wherever a seat is printed
        return f"Seat({self.address})"


def _keypair(mnemonic: str) -> Any:
    from substrateinterface import Keypair
    return Keypair.create_from_mnemonic(mnemonic, ss58_format=42)


class SealedSeats:
    """The drive's seats, sealed in `kv`. `make_signer(mnemonic)` builds the chain key (a substrate Keypair)."""

    def __init__(self, kv: KV, sealer: Sealer, *, make_signer: Callable[[str], Any] = _keypair):
        self.kv, self.sealer, self.make_signer = kv, sealer, make_signer
        self._open: dict = {}
        self._lock = threading.Lock()

    def addresses(self) -> frozenset:
        got = self.kv.get(INDEX)
        return frozenset((got[0] if got else {}).get("addresses") or ())

    def add(self, mnemonic: str, *, enc_private: bytes, enc_public: bytes) -> str:
        """Seal a seat and list it. The address is the one the words make — never one a caller names."""
        address = self.make_signer(mnemonic).ss58_address
        secret = json.dumps({"mnemonic": mnemonic, "enc_private_hex": bytes(enc_private).hex(),
                             "enc_public_hex": bytes(enc_public).hex()}).encode()
        sealed = self.sealer.seal(secret, aad=address.encode())
        try:
            self.kv.create(f"seats/{address}", {"address": address,
                                                "sealed": base64.b64encode(sealed).decode()})
        except Conflict:
            self._list(address)            # sealed before, perhaps never listed (an index write gave up): list it
            raise SeatError(f"a seat {address} is already sealed here")
        self._list(address)
        return address

    def _list(self, address: str) -> None:
        def listed(doc: Optional[dict]) -> Any:
            have = set((doc or {}).get("addresses") or ())
            if address in have:
                return KEEP
            return {"addresses": sorted(have | {address})}
        _cas(self.kv, INDEX, listed)

    def open(self, address: str) -> Seat:
        with self._lock:
            if address in self._open:
                return self._open[address]
        got = self.kv.get(f"seats/{address}")
        if got is None or got[0].get("address") != address:
            raise SeatError(f"no seat {address} is sealed here")
        secret = json.loads(self.sealer.open(base64.b64decode(got[0]["sealed"]), aad=address.encode()))
        signer = self.make_signer(secret["mnemonic"])
        if signer.ss58_address != address:
            raise SeatError(f"the words sealed for {address} make {signer.ss58_address}")
        enc_private = bytes.fromhex(secret["enc_private_hex"])
        try:   # the 96-byte hybrid private key when the words derive it (opens v1 and v2 grants), else the v1 key
            from content.recipient_keys import bundle_from_mnemonic
            enc_private = bundle_from_mnemonic(secret["mnemonic"], enc_private) or enc_private
        except ImportError:
            pass
        seat = Seat(address=address, signer=signer, enc_private=enc_private,
                    enc_public=bytes.fromhex(secret["enc_public_hex"]))
        with self._lock:
            return self._open.setdefault(address, seat)


# ---- which seat writes a book ----------------------------------------------------------------------------

class SeatMap:
    """`seat_for(uuid, channel)`: the address of the drive's seat that writes this book, or None. One chain read
    per book (the binding, and the channel's write ACL), cached for `recheck_seconds` (a miss for
    `miss_seconds`). Several of the drive's seats on one book (never made so by provisioning) resolve to the
    first by address, said once in the log.

    AN UNREAD CHAIN, the same way `deploy.GrantedBooks` treats one: a blip must not take a link down, and a flood
    must not re-ask. A book's last good seat is answered for up to `stale_after` after it was last read (the
    seat's own `GrantedBooks` then applies its own limits); a failed read is remembered for `error_seconds`, in
    which nothing asks the chain again; past both, `ChainUnreadable` (the caller answers "later")."""

    def __init__(self, seats: SealedSeats, *, chain: Callable[[], Any], clock: Callable[[], float] = time.monotonic,
                 recheck_seconds: float = 300.0, miss_seconds: float = 60.0, stale_after: Optional[float] = None,
                 error_seconds: float = 10.0):
        self.seats, self.chain, self.clock = seats, chain, clock
        self.recheck, self.miss = float(recheck_seconds), float(miss_seconds)
        self.stale_after = float(stale_after if stale_after is not None else 3 * recheck_seconds)
        self.error_seconds = float(error_seconds)
        self._cache: dict = {}
        self._good: dict = {}              # key → (seat, when the chain last SAID so)
        self._down_until = 0.0
        self._said: set = set()
        self._lock = threading.Lock()

    def _stale(self, key: tuple, now: float, cause: Optional[BaseException]) -> str:
        with self._lock:
            good = self._good.get(key)
        if good is not None and now - good[1] < self.stale_after:
            return good[0]
        raise ChainUnreadable("the chain could not be read to say which seat writes this book") from cause

    def seat_for(self, uuid: str, channel: int) -> Optional[str]:
        key = (str(uuid), int(channel))
        now = self.clock()
        with self._lock:
            had = self._cache.get(key)
        if had is not None and now - had[1] < (self.recheck if had[0] else self.miss):
            return had[0]
        if now < self._down_until:                       # the chain failed just now: ask it nothing
            return self._stale(key, now, None)
        try:
            c = self.chain()
            bound = c.channel_for_book(key[0])
            actants = set(c.channel_actants(key[1])) if bound not in (None, 0) and int(bound) == key[1] else None
        except Exception as e:  # noqa: BLE001 — an unread chain is never a NEW yes
            after = self.clock()
            with self._lock:
                opened = after >= self._down_until
                self._down_until = after + self.error_seconds
            if opened:
                log.warning("mnembyte: the chain could not be read (which seat writes %s ch%s)", *key, exc_info=True)
            return self._stale(key, after, e)
        got = None
        if actants is not None:
            mine = sorted(actants & set(self.seats.addresses()))
            if mine:
                got = mine[0]
                if len(mine) > 1 and key not in self._said:
                    self._said.add(key)
                    log.warning("mnembyte: book %s ch%s is written by %d of the drive's seats; serving as %s",
                                key[0], key[1], len(mine), got)
        with self._lock:
            if len(self._cache) >= 10_000:
                self._cache.clear()
            self._cache[key] = (got, self.clock())
            if got:
                self._good[key] = (got, self.clock())
            else:
                self._good.pop(key, None)            # the chain SAID no seat: nothing stale to serve
        return got


def make_seat_opener(seat_map: SeatMap, opener_for: Callable[[str], Any]) -> Any:
    """`(uuid, channel) -> DriveBook` across seats: the book's seat (`SeatMap`), then THAT seat's own opener
    (`deploy.make_granted_opener` over its own `GrantedBooks`), made once per seat. A book none of the drive's
    seats writes is a KeyError (404) — a hosted drive names no seat to grant to."""
    from .book import BookNotReady
    openers: dict = {}
    lock = threading.Lock()

    def seat_opener(address: str) -> Any:
        with lock:
            if address not in openers:
                openers[address] = opener_for(address)
            return openers[address]

    def opener(uuid: str, channel: int):
        try:
            address = seat_map.seat_for(uuid, channel)
        except Exception:  # noqa: BLE001 — an unread chain is "later", never a yes
            log.warning("mnembyte: could not read which seat writes %s ch%s", uuid, channel, exc_info=True)
            raise BookNotReady("the chain could not be read — try again", status=503, code="chain_unreadable")
        if address is None:
            raise KeyError((uuid, channel))
        return seat_opener(address)(uuid, channel)

    def known():
        out: set = set()
        with lock:
            held = list(openers.values())
        for o in held:
            out |= set(getattr(o, "allowed", ()) or ())
        return frozenset(out)

    class _Known:
        def __iter__(self):
            return iter(known())

        def __bool__(self):
            return True
    opener.allowed = _Known()
    opener.seat_map = seat_map
    opener.seat_opener = seat_opener
    return opener
