"""Seat a SERVICE identity in-process — the join path, run by the custodian for a key the caller holds.

A person joins in two halves: they mint their identity and file Packet 1 (`ops/join-request.py`), the
custodian accepts it (`join_accept`), and the person performs their one self-keyed first act
(`set_principal_channel`, `ops/register-join.py`). A SERVICE that has its own seat — mnemdrive is the first
— has no person at the keyboard: the provisioner holds the seat's keys (it minted them straight into the
tenant's secret store) and runs both halves itself, in one process. This module is that composition.

WHOSE WORD. mnemdrive is the one service whose seat is minted and seated without a person (the operator,
2026-11-18; mnem-cloud steps/drive_ready.py says why). Any OTHER caller of this function needs the owner's
word first: a service seat is otherwise a person's step.

It is a LIBRARY FUNCTION, not a registered tool. A tool is something the console or the loop dispatches on
a request; this is called in-process by the provisioner (mnem-cloud `DRIVE_READY`), the way
`bootstrap_principal_book` drives archivist code live. Nothing here resolves a secret: the caller passes the
signers and the seat's enc pair, already loaded.

It reuses, never reimplements:
  * Packet 1 — `content.joinpackets.build_join_request` + `sign_join_request` (exactly as
    `ops/join-request.py` does), signed by the seat's own keypair.
  * the seat — `tools.onboarding.join_accept` (scribe, fund, request-book seat, principal book, sealed
    keyring, principal + whoami, ch1 operator record).
  * the first act — `set_principal_channel`, signed by the seat, skipped when already set (as
    `ops/register-join.py` does).
  * the principal read — the key deliverer's own resolution (`PrincipalChannelOf` → canonical book uuid →
    the custodian's key for it → load at the anchored root → `find_principal_in` → `deliverable_enc_key`).

SECRETS. The return value carries public facts and the SEALED keyring (sealed to the seat's enc key; the
caller persists it, e.g. into the drive's `keyring` secret). It never returns or logs a mnemonic, a private
key or an unsealed content key; `enc_private_hex` is used only to check the pair and that the sealed keyring
opens, in memory.

A SEAT BORN POST-QUANTUM NATIVE (design PD1/PD2, build plan N2). A service seat has no person to write words down,
so its separate 24-word PQ seed is minted with it into Secret Manager (`<account>-pq-words`, the name
`operator_vault.pq_words_secret_name` gives; `ops/pq-words.py mint-secret` writes one through gcloud's stdin) and
the caller passes it here as `pq_seed`. Then the seat's enc pair IS the PQ seed's X25519 pair (checked), Packet 1
is a join_request 1.2.0 carrying the PQ-seed hybrid entry under a signature that covers it, the sealed keyring
must be v2 in EVERY entry (a v1 entry to a PQ-seed recipient is refused: the fail-closed rule; the custodian's
accept seals v2 once its toolbox carries build plan N3b), a re-seal is v2 (its scheme comes from the principal on
file, so a caller that omits `pq_seed` gets no keyring, never a v1 one), and the keyring is opened with the
bundle from the PQ seed alone. The backup gate for a seat with no human is NOT a person: it is the recovery drill
`check_seat_pq_seed` (the PQ words read back from Secret Manager open every keyring entry and give the seat's
`enc_key`), and the custodian, who holds every key the seat is granted in its own keyring and escrow and can
re-seal it (`_reseal`), is the second, independent recipient.
"""
from __future__ import annotations

import base64
import json
import logging
from typing import Any, Callable, Optional

from .deliverers import find_principal_in
from .tools.onboarding import _live_sr25519_verify, _now_iso, join_accept, seal_book_key_entry

_log = logging.getLogger(__name__)

_ALREADY_MARKERS = ("already", "AlreadyExists", "AlreadyMember", "AlreadyInSet", "AlreadySet")


class ServiceSeatError(RuntimeError):
    """A service seat could not be completed. The message says, in a sentence, what landed and what to do."""


def _client(chain: Any) -> Any:
    """The raw chain client (`MnembookClient`) behind a `CloudChain`, or the object itself (a test fake)."""
    return getattr(chain, "client", None) or chain


def _raw(stack: Any) -> Any:
    raw = getattr(stack, "raw", None)
    raw = raw() if callable(raw) else raw
    return raw or stack


def _is_already(exc: Exception) -> bool:
    s = str(exc).lower()
    return any(m.lower() in s for m in _ALREADY_MARKERS)


def _check_enc_pair(enc_private_hex: str, enc_public_hex: str) -> None:
    """The X25519 pair must match: a seat advertising a public key whose private half the caller does not
    hold would be handed keys nobody can open."""
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey  # noqa: PLC0415

    try:
        priv = X25519PrivateKey.from_private_bytes(bytes.fromhex(enc_private_hex))
        pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    except Exception:  # noqa: BLE001 — never echo the value
        raise ServiceSeatError("the seat's enc private key is not a 32-byte X25519 key in hex") from None
    if pub.hex() != enc_public_hex.lower():
        raise ServiceSeatError("the seat's enc public key does not belong to its enc private key; nothing "
                               "was written")


def read_principal_enc_key(*, chain: Any, stack: Any, address: str, principal_channel: int,
                           verify: Callable[[str, bytes, str], bool]) -> Optional[str]:
    """The verified enc key on `address`'s principal record in its principal book, or None when the book
    holds no record that verifies for `address`. The same resolution the key deliverer uses
    (`KeyDeliverer.try_deliver`): canonical book uuid from (genesis, channel), the custodian's key for it,
    the book loaded at its anchored root, the principal found and gated by `deliverable_enc_key`."""
    return _read_principal(chain=chain, stack=stack, address=address, principal_channel=principal_channel,
                           verify=verify)[1]


def _read_principal(*, chain: Any, stack: Any, address: str, principal_channel: int,
                    verify: Callable[[str, bytes, str], bool]) -> "tuple[Optional[dict], Optional[str]]":
    """`(principal, enc key)` behind `read_principal_enc_key`: the record itself, which a re-seal needs to choose its
    scheme, or `(None, None)` when no record verifies for `address`. What is verified is the principal's ID against
    `address`'s signature, NOT its `enc_key` or `enc_keys[]`: those are as trustworthy as the book's writers, here
    as for every other sealer that reads them."""
    from content.book_id import book_uuid as _canonical_book_uuid  # noqa: PLC0415
    from content.keydelivery import deliverable_enc_key  # noqa: PLC0415

    raw = _raw(stack)
    mnembook = getattr(raw, "mnembook", None) or _client(chain)
    their_uuid = _canonical_book_uuid(mnembook.genesis_hash(), int(principal_channel))
    key = raw.key_for(their_uuid)
    book = raw.conversation_book(their_uuid, int(principal_channel), key=key)
    root = mnembook.channel_custodian_metadata(int(principal_channel))
    if not root:
        return None, None
    book.load(root)
    principal = find_principal_in(book, key)
    enc_key = deliverable_enc_key(principal, address, verify=verify)
    return (principal, enc_key) if enc_key else (None, None)


def _files_a_pq_principal(*, chain: Any, stack: Any, channel: int) -> bool:
    """Whether the book on `channel` files a principal that carries a PQ-seed `enc_keys[]` entry, verified or not.
    STRICT, unlike `_read_principal` (whose reader skips what it cannot read): a book, a walk or a principal leaf that
    cannot be read raises. False when nothing is anchored there yet."""
    from content.keydelivery import carries_pq_seed_entry  # noqa: PLC0415

    raw = _raw(stack)
    mnembook = getattr(raw, "mnembook", None) or _client(chain)
    root = mnembook.channel_custodian_metadata(int(channel))
    if not root:
        return False
    their_uuid = _principal_book_uuid(chain, stack, channel)
    book = raw.conversation_book(their_uuid, int(channel), key=raw.key_for(their_uuid))
    book.load(root)
    paths = [p for p, _kuri in book.walk() if p.startswith("/principals/")]
    return any([carries_pq_seed_entry(json.loads(book.retrieve(p))) for p in paths])


def _principal_book_uuid(chain: Any, stack: Any, channel: int) -> str:
    from content.book_id import book_uuid as _canonical_book_uuid  # noqa: PLC0415

    mnembook = getattr(_raw(stack), "mnembook", None) or _client(chain)
    return _canonical_book_uuid(mnembook.genesis_hash(), int(channel))


def _pq_identity(pq_seed: Any, enc_public_hex: str, seat_keypair: Any) -> "tuple[bytes, dict]":
    """(the 96-byte bundle, the PQ-seed `enc_keys[]` entry) of a seat born post-quantum native. The seat's enc key
    must be its PQ seed's X25519 key, and the PQ seed must not be its account's own. Raises `ServiceSeatError`
    naming no key."""
    from mnem_core.pq_seed import derive_pq_identity, pq_seed_enc_key_entry  # noqa: PLC0415
    try:
        ident = derive_pq_identity(pq_seed)
        entry = pq_seed_enc_key_entry(pq_seed, account_public=bytes(seat_keypair.public_key),
                                      enc_key_hex=enc_public_hex.lower())
    except Exception:  # noqa: BLE001 — never echo the reason, which may quote the words
        raise ServiceSeatError("the seat's PQ seed does not give its enc key (or is its account's own seed); "
                               "nothing was written") from None
    return ident.private_bundle, entry


def check_seat_pq_seed(keyring: list, *, pq_seed: Any, enc_public_hex: str) -> None:
    """THE BACKUP GATE of a seat born post-quantum native (it has no human): its PQ seed, as read back from Secret
    Manager, gives its `enc_key` and opens EVERY entry of its sealed keyring, and every entry is v2. The caller
    reads the secret (this library resolves nothing) and runs this after the seat and after any re-seal. Raises
    `ServiceSeatError`; in memory only.

    ORDER (for the provisioner, build plan N4d): run it FIRST with `keyring=[]`, BEFORE seating, so the PQ words
    read back from Secret Manager are known to give the seat's `enc_key` before anything is sealed to it; then again
    on the keyring the seat returns. IN N2 a PQ seat's FIRST run refuses its keyring, because the custodian toolbox's
    `join_accept` still seals Packet 2 v1 until build plan N3b; a re-run reuses the seat and re-seals v2. So the room
    and provisioner steps that depend on PQ seats (G3, N4d) must follow N3b."""
    from mnem_core.pq_seed import derive_pq_identity  # noqa: PLC0415
    try:
        ident = derive_pq_identity(pq_seed)
    except Exception:  # noqa: BLE001 — never echo the reason
        raise ServiceSeatError("the PQ words read back from Secret Manager are not a PQ seed") from None
    if ident.x25519_public.hex() != enc_public_hex.lower():
        raise ServiceSeatError("the PQ words read back from Secret Manager do not give the seat's enc key")
    _check_keyring_opens(keyring, ident.x25519_private.hex(), bundle=ident.private_bundle, require_v2=True)


def _check_keyring_opens(keyring: list, enc_private_hex: str, seat_keypair: Any = None, *,
                         bundle: Optional[bytes] = None, require_v2: bool = False) -> None:
    """Every sealed entry must open with the seat's enc private key under its own book's context — the
    keyring the caller persists has to be one the service can actually read. In memory only. A seat born
    post-quantum native passes its PQ-seed `bundle` and `require_v2`: a v1 entry is refused (fail closed)."""
    from content.keygrants import _context  # noqa: PLC0415
    from content.keywrap import WRAP_SCHEME_V2, unwrap_key_scheme  # noqa: PLC0415

    if require_v2:
        v1 = [str(e.get("bookUUID")) for e in keyring if not isinstance(e, dict) or e.get("scheme") != WRAP_SCHEME_V2]
        if v1:
            raise ServiceSeatError(
                f"the keyring seals {len(v1)} book key(s) to this post-quantum seat without the v2 scheme "
                f"({', '.join(v1[:5])}); refused (a PQ-seed recipient is never sealed v1). The custodian's toolbox "
                "must seal v2 (build plan N3b); a re-run reuses the seat and reseals")
    priv = bundle if bundle is not None else bytes.fromhex(enc_private_hex)
    if bundle is None and seat_keypair is not None:     # a v2 (hybrid) entry opens only with the 96-byte bundle, derived from the seat's own seed
        try:
            from content.recipient_keys import bundle_from_seed  # noqa: PLC0415
            priv = bundle_from_seed(bytes(seat_keypair.seed_hex), priv) or priv
        except (ImportError, AttributeError, TypeError):
            pass
    for entry in keyring:
        try:
            unwrap_key_scheme(base64.b64decode(entry["sealed_key_b64"]), priv, scheme=entry.get("scheme"),
                              context=_context(entry["bookUUID"]))
        except Exception:  # noqa: BLE001 — never echo key material
            raise ServiceSeatError(
                f"the keyring entry for book {entry.get('bookUUID')} does not open with the seat's enc key; "
                "the seat's chain writes landed, but this keyring is unusable — a re-run reuses the seat and "
                "reseals its keyring from the custodian's own keys") from None


def _reseal(stack: Any, *, principal_book: str, principal_channel: int, deployment: dict,
            enc_public_hex: str, address: str, recipient: dict, hybrid_public_hex: Optional[str] = None) -> list:
    """The seat's keyring sealed afresh from the custodian's own keys — the principal book's and the request
    book's — to the enc key on file. How a reused seat recovers a keyring its caller lost. Raises on a key
    the custodian does not hold.

    `recipient` is the seat's principal on file (`_read_principal`), and it chooses the scheme, as for every other sealer
    (`seal_book_key_entry`): a record carrying a PQ-seed entry is sealed v2 or refused (`KeyDeliveryError`), never
    v1, whether or not the caller said the seat is post-quantum. `hybrid_public_hex` (the hybrid key of the PQ seed
    the caller holds) counts only when the record carries no PQ-seed entry: then every entry is v2 to that key. The
    entry keeps the toolbox's wire shape (`channel` an int)."""
    from content.keydelivery import carries_pq_seed_entry  # noqa: PLC0415

    to = ({"hybrid_public_hex": hybrid_public_hex} if hybrid_public_hex and not carries_pq_seed_entry(recipient)
          else {"recipient": recipient})
    out = [seal_book_key_entry(principal_book, int(principal_channel), enc_public_hex,
                               stack.key_for(principal_book), book_label=f"principal book for {address[:8]}", **to)]
    rb_book, rb_channel = deployment.get("custodian_request_book"), deployment.get("custodian_request_channel")
    if rb_book and rb_channel:
        out.append(seal_book_key_entry(rb_book, int(rb_channel), enc_public_hex, stack.key_for(rb_book),
                                       book_label="request book (mailbox up)", **to))
    return out


def _actants(client: Any, channel: int) -> list:
    return list(client.channel_actants(int(channel)) or [])


#: What a principal book the custodian provisioned for a seat can hold before the seat's first act: the seat's
#: principal (`/principals/<its principal uuid>.yobj`), its whoami, and the directory's copy of its actant record
#: (join_accept 6d) — nothing else.
_SEAT_BOOK_LEAVES = ("/whoami.yobj", "/actant.yobj")


def _seat_principal_path(address: str) -> str:
    from uuid import uuid5  # noqa: PLC0415

    from content.principal import _PRINCIPAL_UUID_NAMESPACE  # noqa: PLC0415 — the uuid build_principal gives
    return f"/principals/{uuid5(_PRINCIPAL_UUID_NAMESPACE, address)}.yobj"


def _not_a_seat_book(*, chain: Any, stack: Any, client: Any, channel: int, address: str,
                     custodian: str) -> Optional[str]:
    """Why `channel` is NOT a principal book provisioned for this seat, or None when it is: its actants are at
    most {custodian, seat}, and it has no anchored root or holds only the seat's own principal (+ whoami)."""
    extra = sorted(set(_actants(client, channel)) - {custodian, address})
    if extra:
        return f"it has other actants ({', '.join(extra)})"
    raw = _raw(stack)
    mnembook = getattr(raw, "mnembook", None) or client
    root = mnembook.channel_custodian_metadata(int(channel))
    if not root:
        return None
    book_uuid = _principal_book_uuid(chain, stack, channel)
    try:
        book = raw.conversation_book(book_uuid, int(channel), key=raw.key_for(book_uuid))
        book.load(root)
        paths = [p for p, _k in book.walk()]
    except Exception as exc:  # noqa: BLE001 — cannot see what it holds: never adopt it blind
        return f"its contents could not be read ({type(exc).__name__})"
    allowed = {_seat_principal_path(address), *_SEAT_BOOK_LEAVES}
    other = sorted(p for p in paths if p not in allowed)
    if other:
        return f"it holds other content ({', '.join(other[:3])}{'…' if len(other) > 3 else ''})"
    return None


def find_provisioned_book(*, chain: Any, stack: Any, address: str, custodian: str, request_channel: Any,
                          ch1_channel: Any = None) -> Optional[dict]:
    """A principal book the custodian already provisioned for `address` in an earlier run that stopped before
    the seat's first act: a channel the address is a member of, that is not the request book, whose
    configurator is the custodian, where the address is an actant — AND which is plainly that book: its
    actants are at most {custodian, seat}, and it is empty or holds only the seat's own principal (+ whoami).
    Any other custodian-configured channel the seat writes (a data book granted to it) is REFUSED, naming the
    channel — never taken as its principal. Two candidates are refused (ambiguous). None when there is none.
    An operator's own request book (listed in ch1, `ch1_channel`) looks just like one, so none is ever a candidate.
    Raises `ServiceSeatError` when the chain cannot answer (never guesses that there is none)."""
    client = _client(chain)
    try:
        memberships = client.books_for_address(address) or []
        found = []
        for ch, _role in memberships:
            ch = int(ch)
            if request_channel is not None and ch == int(request_channel):
                continue
            if client.channel_configurator_of(ch) != custodian or address not in _actants(client, ch):
                continue
            found.append(ch)
    except Exception as exc:  # noqa: BLE001
        raise ServiceSeatError(
            f"cannot tell whether {address} already has a principal book (the chain did not answer: "
            f"{type(exc).__name__}); nothing was written — retry once the node answers") from None
    found = sorted(set(found))
    if found:
        from physical.request_books import own_request_books  # noqa: PLC0415
        try:
            own = {b["channel"] for b in own_request_books(_raw(stack), ch1_channel, custodian)}
        except Exception as exc:  # noqa: BLE001
            raise ServiceSeatError(
                f"cannot tell whether channel {found[0]} is {address}'s principal book or an operator's own request book "
                f"({type(exc).__name__}); nothing was written") from None
        found = [ch for ch in found if ch not in own]
    for ch in found:
        why = _not_a_seat_book(chain=chain, stack=stack, client=client, channel=ch, address=address,
                               custodian=custodian)
        if why:
            raise ServiceSeatError(
                f"{address} has no principal channel set and is an actant on custodian-configured channel {ch}, "
                f"but channel {ch} is not a principal book provisioned for it: {why}. Nothing was written — "
                "name the seat's own principal book as `existing`, or seat a fresh identity")
    if len(found) > 1:
        raise ServiceSeatError(
            f"{address} is an actant on {len(found)} custodian-configured books ({found}) and has no principal "
            "channel set; nothing was written — name the right one as `existing`")
    if not found:
        return None
    return {"channel_id": found[0], "book_uuid": _principal_book_uuid(chain, stack, found[0])}


def seat_service_identity(*, chain: Any, stack: Any, custodian_signer: Any, sudo_signer: Any,
                          seat_keypair: Any, enc_private_hex: str, enc_public_hex: str, name: str,
                          custodian: str, deployment: dict,
                          verify: Optional[Callable[[str, bytes, str], bool]] = None,
                          push_projection: Optional[Callable[[str, int, bytes], None]] = None,
                          verify_projection: Optional[Callable[[str, int, str], bool]] = None,
                          sleep: Optional[Callable[[float], None]] = None,
                          tier: str = "reader", plancks: Optional[int] = None,
                          existing: Optional[dict] = None,
                          on_provisioned: Optional[Callable[[dict], None]] = None,
                          pq_seed: Any = None) -> dict:
    """Seat a service identity whose keys the caller holds; idempotent.

    `chain` is a `CloudChain` (or fake), `stack` the custodian's stack (a `LiveStack` or a bare `Stack`),
    `custodian_signer` / `sudo_signer` the custodian's and sudo's keypairs (sudo None ⇒ the custodian is
    both), `seat_keypair` the service's own sr25519 keypair, `enc_*_hex` its X25519 pair. `custodian` is the
    custodian ss58 and `deployment` the same dict `join_accept` takes as `params["deployment"]`. `existing`
    (`{channel_id, book_uuid}`) resumes a seat whose principal book was provisioned by an earlier run that
    stopped before the first act (the error from that run names it). `on_provisioned({channel_id, book_uuid})`
    is called the moment the custodian's accept returns the principal book — before the seat's first act — so a
    caller can record the coordinates durably and pass them back as `existing` on a re-run: a half-done seat
    must never get a second principal book.

    `pq_seed` (the seat's 24 PQ words or mini secret, from its `<account>-pq-words` secret): the seat is born
    post-quantum native (module note); its enc pair must be the PQ seed's.

    Returns `{address, principal_channel, principal_book, reused}`, plus the sealed `keyring`. A REUSED seat may
    come back without one: its keys could not be sealed afresh (the log says why), or its principal is
    post-quantum and the caller passed no `pq_seed`. Raises `ServiceSeatError` with a sentence saying what landed."""
    verify = verify or _live_sr25519_verify
    address = seat_keypair.ss58_address
    enc_public_hex = enc_public_hex.lower()
    _check_enc_pair(enc_private_hex, enc_public_hex)
    bundle, entry = (None, None)
    if pq_seed is not None:
        bundle, entry = _pq_identity(pq_seed, enc_public_hex, seat_keypair)
    hybrid_hex = entry["key"] if entry else None
    client = _client(chain)

    # 1 · ALREADY SEATED? Write nothing when the chain and the principal record already say so.
    current = client.principal_channel_of(address)
    if current:
        principal, on_file = _read_principal(chain=chain, stack=stack, address=address,
                                             principal_channel=int(current), verify=verify)
        if on_file is None:
            raise ServiceSeatError(
                f"{name} ({address}) already points at principal channel {current}, but that book holds no "
                "principal record that verifies for it; nothing was written — file the seat's principal "
                "into that book (or clear the principal channel) before seating again")
        if on_file.lower() != enc_public_hex:
            raise ServiceSeatError(
                f"{name} ({address}) is already seated on principal channel {current} with a DIFFERENT enc "
                "key than the one this caller holds; nothing was written — the repair is to restore the "
                "seat's original enc key from where it was kept, or re-file the principal record with the "
                "current key, never to seat it twice")
        _log.info("service seat %s (%s) already seated on channel %s", name, address, current)
        principal_book = _principal_book_uuid(chain, stack, int(current))
        out = {"address": address, "principal_channel": int(current), "principal_book": principal_book,
               "reused": True}
        # the keyring, sealed afresh from the custodian's keys (no chain write): a caller that lost it recovers it
        from content.keydelivery import KeyDeliveryError, carries_pq_seed_entry  # noqa: PLC0415
        try:
            if entry is None and carries_pq_seed_entry(principal):
                raise ServiceSeatError("its principal carries a post-quantum key and the caller passed no pq_seed, so "
                                       "a v2 keyring could not be checked, and it is never sealed v1")
            keyring = _reseal(stack, principal_book=principal_book, principal_channel=int(current),
                              deployment=deployment, enc_public_hex=enc_public_hex, address=address,
                              recipient=principal, hybrid_public_hex=hybrid_hex)
            _check_keyring_opens(keyring, enc_private_hex, seat_keypair, bundle=bundle,
                                 require_v2=entry is not None)
            out["keyring"] = keyring
        except Exception as exc:  # noqa: BLE001 — the seat stands; only the keyring could not be resealed
            # only these two carry a message written to name no key; any other is reported by its type alone
            why = f": {exc}" if isinstance(exc, (ServiceSeatError, KeyDeliveryError)) else ""
            _log.warning("service seat %s (%s) is seated, but its keyring could not be resealed (%s%s)", name,
                         address, type(exc).__name__, why)
        return out

    # 2 · THE JOIN PATH, in-process. Packet 1 exactly as ops/join-request.py builds it, signed by the seat.
    from content.joinpackets import build_join_request, sign_join_request  # noqa: PLC0415

    dep_name = deployment["deployment_name"]
    packet = build_join_request(dep_name, address, enc_public_hex, created_at=_now_iso(),
                                profile={"full_name": name},
                                enc_keys=[{k: entry[k] for k in ("scheme", "key", "derivation")}] if entry else None)
    sign_join_request(packet, lambda m: seat_keypair.sign(m).hex())

    # A principal book from an earlier run that stopped part-way — named by the caller (`existing`, which must be
    # this seat's: an actant on that channel, with the canonical uuid), or found on the chain — is RESUMED.
    # Provisioning is not idempotent: a retry must never mint a second book.
    if existing:
        existing = {"channel_id": int(existing["channel_id"]), "book_uuid": str(existing["book_uuid"])}
        try:
            mine = address in _actants(client, existing["channel_id"])
        except Exception as exc:  # noqa: BLE001
            raise ServiceSeatError(f"cannot read channel {existing['channel_id']}'s actants "
                                   f"({type(exc).__name__}); nothing was written") from None
        canonical = _principal_book_uuid(chain, stack, existing["channel_id"])
        if not mine or canonical != existing["book_uuid"]:
            raise ServiceSeatError(
                f"`existing` names channel {existing['channel_id']} / book {existing['book_uuid']}, which is not "
                f"{name}'s principal book ({address} is {'an' if mine else 'not an'} actant there; the channel's "
                f"book is {canonical}); nothing was written")
    else:
        existing = find_provisioned_book(chain=chain, stack=stack, address=address, custodian=custodian,
                                         request_channel=deployment.get("custodian_request_channel"),
                                         ch1_channel=deployment.get("custodian_principal_channel"))
        if existing:
            _log.info("service seat %s (%s): resuming principal book on channel %s", name, address,
                      existing["channel_id"])
    if existing and entry is None:
        # A half-made seat whose principal already carries a post-quantum key is resumed only with its `pq_seed`: the
        # accept below would file this packet's classical-only principal over it and seal the keyring v1. (A book made
        # but never anchored says nothing about its seat, so a caller that kept the seat's PQ words must pass them.)
        try:
            pq_native = _files_a_pq_principal(chain=chain, stack=stack, channel=int(existing["channel_id"]))
        except Exception as exc:  # noqa: BLE001 — unread is not "classical"
            raise ServiceSeatError(
                f"{name} ({address}) has a principal book on channel {existing['channel_id']} from an earlier run, but "
                f"it could not be read ({type(exc).__name__}) to tell whether the seat is post-quantum; nothing was "
                f"written — retry once it can be read") from None
        if pq_native:
            raise ServiceSeatError(
                f"{name} ({address}) is a half-made seat on channel {existing['channel_id']} whose principal carries a "
                f"post-quantum key, and the caller passed no pq_seed: resuming would drop that key and seal its "
                f"keyring v1. Re-run with the seat's PQ words; nothing was written")
    if existing and on_provisioned is not None:
        on_provisioned(dict(existing))      # the caller records what it resumes on, too

    # A SERVICE SEAT IS A MACHINE, not a person: the directory is the custodian's book of people, so a service
    # seat on a deployment that names no directory says so (`directory_model: "none"`) instead of being refused
    # by join_accept's "no directory, no seat" rule. A deployment that does name one still files it there.
    if not deployment.get("directory_databook") and not deployment.get("directory_model"):
        deployment = {**deployment, "directory_model": "none"}
    params: dict = {"packet": packet, "custodian": custodian, "deployment": deployment, "tier": tier}
    if plancks is not None:
        params["plancks"] = int(plancks)
    if existing:
        params["existing"] = existing
    try:
        accepted = join_accept(chain=chain, signer=custodian_signer, stack=stack, params=params,
                               sudo_signer=sudo_signer, verify=verify, push_projection=push_projection,
                               verify_projection=verify_projection, sleep=sleep,
                               on_provisioned=on_provisioned,
                               # NS6: a machine, not a person — /directory is for people (Q-A1), so pending, unnamed
                               principal_namespace="unnamed")
    except Exception as exc:
        raise ServiceSeatError(
            f"seating {name} ({address}) stopped inside the custodian's accept ({type(exc).__name__}: {exc}); "
            "its writes are idempotent or resumable — a re-run finds a principal book already provisioned for "
            "this seat and resumes on it, never provisioning a second") from exc
    book = accepted["book"]
    channel_id, book_uuid = int(book["channel_id"]), str(book["book_uuid"])

    # The seat's own first act — set_principal_channel, signed by the seat; skipped when already right.
    try:
        now = client.principal_channel_of(address)
        if now != channel_id:
            try:
                client.set_principal_channel(channel_id=channel_id, signer=seat_keypair)
            except Exception as exc:  # noqa: BLE001
                if not _is_already(exc):
                    raise
    except Exception as exc:
        raise ServiceSeatError(
            f"{name} ({address}) was accepted into principal book {book_uuid} (channel {channel_id}), but its "
            f"own first act set_principal_channel did not land ({type(exc).__name__}: {exc}); re-run with "
            f"existing={{'channel_id': {channel_id}, 'book_uuid': '{book_uuid}'}} so no second book is "
            "provisioned") from exc

    # 3 · VERIFY — read both facts back from the chain and the book.
    got = client.principal_channel_of(address)
    if got != channel_id:
        raise ServiceSeatError(
            f"{name} ({address}) was accepted into principal book {book_uuid} (channel {channel_id}), but the "
            f"chain reads its principal channel as {got!r}; re-run with existing={{'channel_id': {channel_id}, "
            f"'book_uuid': '{book_uuid}'}}")
    on_file = read_principal_enc_key(chain=chain, stack=stack, address=address, principal_channel=channel_id,
                                     verify=verify)
    if (on_file or "").lower() != enc_public_hex:
        raise ServiceSeatError(
            f"{name} ({address}) is seated on channel {channel_id}, but its principal record does not read "
            "back with the seat's enc key; the chain writes landed — check the book's projection and re-run, "
            "which reuses the seat")
    keyring = accepted["keyring"]
    _check_keyring_opens(keyring, enc_private_hex, seat_keypair, bundle=bundle, require_v2=entry is not None)
    _log.info("service seat %s (%s) seated on principal channel %s", name, address, channel_id)
    return {"address": address, "principal_channel": channel_id, "principal_book": book_uuid,
            "reused": False, "keyring": keyring}


__all__ = ["ServiceSeatError", "check_seat_pq_seed", "read_principal_enc_key", "seat_service_identity"]
