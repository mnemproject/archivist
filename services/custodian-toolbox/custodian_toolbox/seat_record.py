"""The custodian's SEATING RECORD — what a key hand-out trusts instead of the chain's `PrincipalChannelOf`
(docs/intake-restore-lane-plan.md, D6).

`PrincipalChannelOf(address)` is set by the address itself (pallet `set_principal_channel`), so anyone holding
only its sr25519 key can aim it at any channel — the request book, say, where they can file a principal they
signed with the stolen key, carrying their own enc key. Nothing that seals a book key may trust that pointer,
or any principal found by walking whatever book it names. What is trusted instead:

  1. THE RECORD. The `operator_seat` `join_accept` files in the custodian's own ch1 principal book
     (`members/active/<aa>/<bb>/<seat uuid>.yobj`, read with the custodian's key at ch1's anchored root). Only
     the custodian writes ch1. It names the operator's principal channel and — since operator_seat 1.2.0 — the
     enc key of the VERIFIED principal the operator joined with.
  2. THE CHAIN AGREES. `PrincipalChannelOf(address)` equals the recorded channel.
  3. THE BOOK IS PRIVATE. The recorded channel is plainly the address's own principal book
     (`physical.app_role.principal_book_refusal`: configured by the custodian, writers ⊆ {custodian, address},
     the address seated on it).
  4. THE KEY AGREES. The principal at its FIXED path in that book (`/principals/<uuid5(address)>.yobj`, the leaf
     `join_accept` filed — never "the first principal found") verifies for the address and carries the
     RECORDED enc key. A different key there (a rolled-back root, an extra principal) is a mismatch, never a
     substitute.

`seat_verdict` runs the four and says, in one fixed word, why not. Reads that fail RAISE (the caller retries);
only an absent record or leaf is an answer. Nothing here logs, and no key material leaves it.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Optional

#: hold reason → what the custodian is told. A held hand-out is never sealed automatically.
HOLD_REASONS = {
    "no_seat_registry": "this archive's seating record (the custodian's ch1 principal book) is not configured, "
                        "or its book does not match its channel",
    "no_seat_on_record": "the custodian's seating record holds no active seat for this address",
    "principal_mismatch": "the chain's principal channel for this address is not the one the custodian "
                          "recorded at seating",
    "principal_book_not_private": "the recorded principal channel is not plainly this address's own principal "
                                  "book (other writers, another configurator, or no seat on it)",
    "no_enc_key_on_record": "the custodian's seating record holds no encryption key for this address (a seat "
                            "recorded before keys were recorded, or by a backfill) — re-seat it from the "
                            "operator's verified join packet",
    "enc_key_mismatch": "the principal in the recorded principal book carries a different encryption key from "
                        "the one the custodian recorded at seating",
}


class NoSeatRegistry(Exception):
    """No usable ch1 coordinates: missing, or the book uuid is not the canonical book of its channel."""


def _raw(stack: Any) -> Any:
    raw = getattr(stack, "raw", None)
    raw = raw() if callable(raw) else raw
    return raw or stack


def _client(chain: Any) -> Any:
    return getattr(chain, "client", None) or chain


def ch1_coords(deployment: dict, genesis: str) -> tuple:
    """`(book_uuid, channel)` of the custodian's ch1 principal book, or `NoSeatRegistry` when the deployment
    names none or names a book that is not `book_uuid(genesis, channel)` — a misconfigured pair would read a
    seat registry that is not this custodian's."""
    from content.book_id import book_uuid as canonical  # noqa: PLC0415

    book, channel = deployment.get("custodian_principal_book"), deployment.get("custodian_principal_channel")
    try:
        channel = int(channel)
    except (TypeError, ValueError):
        raise NoSeatRegistry("no ch1 principal channel is configured") from None
    if not book or channel <= 0:
        raise NoSeatRegistry("no ch1 principal book is configured")
    if str(book) != canonical(str(genesis), channel):
        raise NoSeatRegistry(f"the configured ch1 book is not the book of channel {channel} on this chain")
    return str(book), channel


def read_seat_on_record(*, chain: Any, stack: Any, address: str, deployment: dict) -> Optional[dict]:
    """The ACTIVE `operator_seat` the custodian filed for `address` in its ch1 principal book, or None. Only the
    sharded leaf is read: `members/` has been sharded since the seat registry shipped, and a flat leaf beside a
    rotated seat must never stand in for it. A leaf that is not this address's well-formed seat is not a
    record. `NoSeatRegistry` when ch1 is not (correctly) configured; any other read failure raises."""
    from physical.app_role import MEMBERS_FOLDER, OPERATOR_SEAT_YTYPE, operator_seat_uuid  # noqa: PLC0415
    from physical.inventory import _uuid_shard  # noqa: PLC0415 — the seat's own path rule

    raw = _raw(stack)
    mnembook = getattr(raw, "mnembook", None) or _client(chain)
    book_uuid, channel = ch1_coords(deployment, mnembook.genesis_hash())
    root = mnembook.channel_custodian_metadata(channel)
    if not root:
        return None
    book = raw.conversation_book(book_uuid, channel, key=raw.key_for(book_uuid))
    book.load(root)
    path = _uuid_shard(f"{MEMBERS_FOLDER}/active", operator_seat_uuid(address))
    has_path = getattr(book, "has_path", None)
    if has_path is not None and not has_path(path):
        return None
    try:
        rec = json.loads(book.retrieve(path))
    except (KeyError, FileNotFoundError):
        return None
    if not (isinstance(rec, dict) and rec.get("ytype") == OPERATOR_SEAT_YTYPE
            and rec.get("operator_address") == address):
        return None
    try:
        return rec if int(rec.get("principal_channel")) > 0 else None
    except (TypeError, ValueError):
        return None


def recorded_principal_path(address: str) -> str:
    """The leaf `join_accept` files the operator's verified principal at (its uuid is uuid5 of the address)."""
    from uuid import uuid5  # noqa: PLC0415

    from content.principal import _PRINCIPAL_UUID_NAMESPACE  # noqa: PLC0415
    return f"/principals/{uuid5(_PRINCIPAL_UUID_NAMESPACE, address)}.yobj"


def read_recorded_principal(*, chain: Any, stack: Any, address: str, principal_channel: int) -> Optional[dict]:
    """The principal at its FIXED path in `principal_channel`'s book (custodian's key, anchored root), or None
    when the book has no root or no leaf there. Any other failure RAISES — never read as "no key on record"."""
    from content.book_id import book_uuid as canonical  # noqa: PLC0415

    raw = _raw(stack)
    mnembook = getattr(raw, "mnembook", None) or _client(chain)
    their_uuid = canonical(mnembook.genesis_hash(), int(principal_channel))
    root = mnembook.channel_custodian_metadata(int(principal_channel))
    if not root:
        return None
    book = raw.conversation_book(their_uuid, int(principal_channel), key=raw.key_for(their_uuid))
    book.load(root)
    path = recorded_principal_path(address)
    has_path = getattr(book, "has_path", None)
    if has_path is not None and not has_path(path):
        return None
    try:
        return json.loads(book.retrieve(path))
    except (KeyError, FileNotFoundError):
        return None


def seat_verdict(*, chain: Any, stack: Any, address: str, principal_channel: int, deployment: dict,
                 verify: Callable[[str, bytes, str], bool],
                 seat_on_record: Optional[Callable[..., Optional[dict]]] = None,
                 require_recorded_key: bool = True) -> dict:
    """Run the four checks for `address`, whose chain `PrincipalChannelOf` is `principal_channel`. Returns
    `{"hold": <HOLD_REASONS key> | None, "no_key": bool, "enc_key": hex | None, "principal": dict | None}`:
    `hold` — do not seal, a human decides; `no_key` — the recorded book holds no principal that verifies for
    the address (the caller's "no key on record"); otherwise `enc_key` (the RECORDED key, which the verified
    principal agrees with) and that `principal`. Read failures raise.

    `require_recorded_key=False` (the grant lane's `KeyDeliverer`, which must keep working for seats recorded
    before keys were) accepts a seat WITHOUT a recorded key and then uses the verified principal at the fixed
    path of the (checked, private) recorded book. A seat that DOES record a key must still match. The restore
    never passes it."""
    from content.keydelivery import deliverable_enc_key  # noqa: PLC0415
    from physical.app_role import principal_book_refusal  # noqa: PLC0415

    def _out(hold=None, no_key=False, enc_key=None, principal=None):
        return {"hold": hold, "no_key": no_key, "enc_key": enc_key, "principal": principal}

    mnembook = getattr(_raw(stack), "mnembook", None) or _client(chain)
    reader = seat_on_record or read_seat_on_record
    try:
        _book, ch1 = ch1_coords(deployment, mnembook.genesis_hash())
        seat = reader(chain=chain, stack=stack, address=address, deployment=deployment)
    except NoSeatRegistry:
        return _out("no_seat_registry")
    if not seat:
        return _out("no_seat_on_record")
    if int(seat["principal_channel"]) != int(principal_channel):
        return _out("principal_mismatch")
    custodian = mnembook.channel_configurator_of(ch1)
    if principal_book_refusal(mnembook, channel=int(principal_channel), address=address, custodian=custodian):
        return _out("principal_book_not_private")
    recorded = str(seat.get("enc_key") or "").lower()
    if not recorded and require_recorded_key:
        return _out("no_enc_key_on_record")
    principal = read_recorded_principal(chain=chain, stack=stack, address=address,
                                        principal_channel=int(principal_channel))
    found = deliverable_enc_key(principal, address, verify=verify)
    if not found:
        return _out(no_key=True)
    if recorded and str(found).lower() != recorded:
        return _out("enc_key_mismatch")
    return _out(enc_key=recorded or str(found).lower(), principal=principal)


__all__ = ["HOLD_REASONS", "NoSeatRegistry", "ch1_coords", "read_recorded_principal", "read_seat_on_record",
           "recorded_principal_path", "seat_verdict"]
