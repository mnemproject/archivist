"""restore_keyring — re-issue an operator's keyring to the enc key ON RECORD (docs/intake-restore-lane-plan.md).

An operator who kept only their words deposits a signed restore request at the intake. This is the custodian's
fulfilment of it: a pure composition over injected seams (`chain`, `stack`, `verify`), like `join_accept`, so it
calls no network and its tests run offline. The CALLER (the autoapprover's executor) decides whether to run it
(a `decision_policy` rule), posts the answer to the intake, and records the request.

In order:

  0. `deployment["deployment_name"]` is REQUIRED (a missing one raises before anything is read: the request's
     own deployment is never compared with itself). The request's own signature, re-verified here (the intake's
     word is never load-bearing), and its chain is this chain. Else: refused `bad_request`.
  1. `PrincipalChannelOf(address)` must be set. Else: refused `not_seated`.
  2. THE DIRECTORY, when the deployment names one (`directory_databook`, identity model): the address, and the
     person it belongs to, must be `active` there. Revoked (or pending, rotated, suspended): refused
     `not_active`. Not in the directory at all: HELD for the custodian (`not_in_directory`).
  3. THE CUSTODIAN'S SEATING RECORD (`custodian_toolbox.seat_record.seat_verdict`). The chain's
     `PrincipalChannelOf` is NOT trusted on its own: the address itself can repoint it at any channel (pallet
     `set_principal_channel`), so a thief holding only the sr25519 key could aim it at a book holding a
     principal they wrote, with their own enc key. So: the `operator_seat` `join_accept` filed in the
     custodian's own ch1 principal book names the principal channel AND the enc key of the verified principal
     the operator joined with; the chain must agree with the channel; that channel must be plainly the
     address's own principal book (custodian-configured, writers ⊆ {custodian, address}); and the principal
     at its FIXED path there must carry the recorded key. Anything else is HELD for the custodian
     (`seat_record.HOLD_REASONS`), never sealed automatically — in particular a seat recorded without an enc
     key is never filled in from the book.
  4. The enc key ON RECORD is the RECORDED one, confirmed by the verified principal. The request names no enc
     key and nothing it says is used to choose one. No principal that verifies for the address at its fixed
     path: refused `no_key_on_record` (rekey is a separate, custodian-approved flow).
  5. The books: every channel the chain says the address is an actant or listener of
     (`books_for_address`), as `book_uuid(genesis, channel)`. Nothing outside the address's current ACL is
     ever looked up. The keyring escrow home is never handed out. A book whose key the custodian does not
     hold is listed in `not_held`.
  6. Each key sealed to the enc key on record (`seal_book_key_entry`, bound to its book).
  7. The relay token re-minted for the address (the join's rule: deterministic with no TTL, so it is the
     same token the join issued).
  8. Packet 2: `build_join_response(<restore uuid>, …, status="accepted")` with the keyring and the public
     endpoints. A refusal is `status="rejected"` with one of the fixed reasons below — never an error's text.

A HELD restore (`outcome == "held"`) has NO answer (`join_response` is None): the caller routes it to a human and
posts nothing. The custodian resolves it by declining it, or by making the record and the chain agree (re-seat
the address at the book it really owns, or have the address point its principal channel back), and then
approving it; nothing seals to a book or a key the seating record does not name. Never re-seat from the chain
pointer alone (that launders a repointed pointer into the record): re-seat from the operator's verified packet.

NOTHING SECRET LEAVES except inside the sealed Packet 2: `outcome`, `books` and `not_held` are uuids and
words; there is no logging here; exceptions carry book uuids, never key material. A transient chain or book
read failure RAISES (the caller retries) rather than being answered as a refusal.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Optional

from ..registry import tool
from ..seat_record import HOLD_REASONS, NoSeatRegistry, read_seat_on_record, seat_verdict
from .onboarding import _live_sr25519_verify, escrow_homes, refuse_escrow_home, seal_book_key_entry

#: outcome → the fixed reason the operator sees on a refusal
REFUSALS = {
    "bad_request": "the restore request did not verify for this archive",
    "not_seated": "this address has no seat on this archive",
    "no_key_on_record": "this archive holds no encryption key on record for this address — ask the custodian "
                        "to rekey",
    "nothing_held": "the custodian holds none of this address's book keys",
    "declined": "the custodian declined this restore",
    "not_active": "this address is not active on this archive — ask the custodian",
}

#: held reason → what the custodian is told. A held restore is never answered or sealed automatically.
HELD = {
    **HOLD_REASONS,
    "not_in_directory": "this address is not in the archive's directory",
}

_MEMBER_ROLES = ("actant", "listener")
# On chain, `ChannelMembership` is a u8 BITMASK (pallet metarium: ROLE_CUSTODIAN=1, CONFIGURATOR=2, MAKER=4,
# ACTANT=8, LISTENER=16, OR'd together) and `MnembookClient.books_for_address` returns it stringified ("8",
# "24", …). Only the actant and listener bits make a reading seat; custodian/configurator/maker alone do not.
_ROLE_ACTANT, _ROLE_LISTENER = 0b0000_1000, 0b0001_0000


def _is_reading_seat(role: Any) -> bool:
    """True for a membership that holds the actant or listener bit — the chain's bitmask (int or its decimal
    string), or a role NAME (the shape some readers and fakes hand back)."""
    text = str(getattr(role, "value", role)).strip().lower()
    if text.isdigit():
        return bool(int(text) & (_ROLE_ACTANT | _ROLE_LISTENER))
    return text in _MEMBER_ROLES


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _client(chain: Any) -> Any:
    return getattr(chain, "client", None) or chain


def _own_request_channel(stack: Any, address: str, deployment: dict) -> Optional[int]:
    """The channel of `address`'s own request book, or None when they have none or the list cannot be read: it only names
    the book in the answer, so it never holds a restore up."""
    from physical.request_books import own_request_books  # noqa: PLC0415
    try:
        return next((b["channel"] for b in own_request_books(_raw(stack), deployment.get("custodian_principal_channel"))
                     if b["operator_address"] == address), None)
    except Exception:  # noqa: BLE001
        return None


def _label(book_uuid: str, channel: int, principal_channel: int, deployment: dict, own_channel: Optional[int] = None) -> str:
    if channel == principal_channel:
        return "principal book"
    if book_uuid == deployment.get("custodian_request_book") or channel == own_channel:
        return "request book (mailbox up)"
    return f"book on channel {channel}"


def _raw(stack: Any) -> Any:
    raw = getattr(stack, "raw", None)
    raw = raw() if callable(raw) else raw
    return raw or stack


def read_directory_status(*, stack: Any, address: str, deployment: dict, genesis: str) -> Optional[str]:
    """The address's standing in the deployment's identity directory: None when the deployment names no
    directory (or one without per-address status: `directory_model` "none" or the legacy "actant-1"),
    "absent" when the address is not in it, else "active" only when BOTH the address row and the person are
    active — otherwise the first status that is not (e.g. "revoked", "suspended"). A read failure raises."""
    directory = deployment.get("directory_databook")
    if not (isinstance(directory, dict) and directory.get("uuid")
            and directory.get("channel") not in (None, "", 0, "0")):
        return None
    if (deployment.get("directory_model") or "identity").strip() != "identity":
        return None
    from content import directory_identity as di  # noqa: PLC0415

    from .onboarding import _open_loaded  # noqa: PLC0415

    db = _open_loaded(_raw(stack), str(directory["uuid"]), int(directory["channel"]))
    people = di.IdentityDirectory(di.databook_transport(db, signer=None), key=db.key, genesis=genesis,
                                  deployment=deployment["deployment_name"])
    found = people.resolve(address)
    if found is None:
        return "absent"
    if found.get("status") != "active":
        return str(found.get("status"))
    person = (found.get("identity") or {}).get("status")
    return "active" if person == "active" else str(person)


def restore_keyring(*, chain: Any, stack: Any, request: dict, deployment: dict,
                    verify: Callable[[str, bytes, str], bool], relay_secret: str = "",
                    relay_ttl_days: int = 0, now: Optional[str] = None,
                    seat_on_record: Optional[Callable[..., Optional[dict]]] = None,
                    directory_status: Optional[Callable[..., Optional[str]]] = None) -> dict:
    """Fulfil one restore. `request` is the intake's restore request (`content.restorepackets`); `deployment`
    carries the public endpoints (`deployment_name, rpc, media, index_url, relay_url,
    custodian_request_book`). Returns `{outcome, join_response, books, not_held, principal_channel}`:
    `outcome` is "reissued", "held" (with `held`, a key of `HELD`, and NO `join_response`: route it to a human,
    post nothing) or a key of `REFUSALS`; `join_response` is the Packet 2 to post; `books` the re-issued book
    uuids; `not_held` those the custodian holds no key for. `deployment` must also name the custodian's ch1
    principal book (`custodian_principal_book`, `custodian_principal_channel`), or every restore is held, and
    may name its directory (`directory_databook`, `directory_model`).

    Seams for callers, never fed from the request: `seat_on_record(chain=, stack=, address=, deployment=)`
    defaults to `seat_record.read_seat_on_record`; `directory_status(stack=, address=, deployment=, genesis=)`
    to `read_directory_status`."""
    from content.book_id import book_uuid as _book_uuid  # noqa: PLC0415 — kept lazy, like join_accept
    from content.joinpackets import build_join_response  # noqa: PLC0415
    from content.restorepackets import (parse_ts, restore_uuid,  # noqa: PLC0415
                                        restore_window_refusal, verify_restore_request)

    dep_name = deployment.get("deployment_name")
    if not dep_name:
        # Never fall back to the request's own deployment: that compares the request with itself, so a restore
        # signed for archive A could be fulfilled by B's console on a shared chain.
        raise ValueError("restore_keyring needs deployment['deployment_name'] (the archive this custodian "
                         "serves); nothing was read")
    seat_on_record = seat_on_record or read_seat_on_record
    directory_status = directory_status or read_directory_status
    now = now or _now_iso()
    client = _client(chain)
    genesis = client.genesis_hash()

    def _answer(outcome: str, *, books=(), not_held=(), principal_channel=None, **packet) -> dict:
        status = "accepted" if outcome == "reissued" else "rejected"
        resp = build_join_response(
            request["uuid"], dep_name, status=status, created_at=now,
            reason=None if status == "accepted" else REFUSALS[outcome],
            label=f"restore ({status})", description=f"restore answer for {request['uuid']} [{status}]",
            principal_channel=principal_channel, **packet)
        return {"outcome": outcome, "join_response": resp, "books": list(books), "not_held": list(not_held),
                "principal_channel": principal_channel}

    def _held(reason: str, principal_channel=None) -> dict:
        return {"outcome": "held", "held": reason, "join_response": None, "books": [], "not_held": [],
                "principal_channel": principal_channel}

    # 0 · the request is the address's own, for this archive, and the answer goes to ITS intake request: the
    #     uuid must be the one the signed nonce makes (a record pointing a reused signature at another poll
    #     slot is refused), and it was signed within the window of when the intake received it.
    try:
        bound = (request["uuid"] == restore_uuid(dep_name, request["address"], request["nonce"])
                 and parse_ts(request.get("received_at", "")) is not None
                 and restore_window_refusal(request["created_at"],
                                            now=parse_ts(request["received_at"])) is None)
    except (KeyError, TypeError):
        bound = False
    if (not bound or request.get("deployment") != dep_name
            or str(request.get("genesis", "")).lower() != str(genesis).lower()
            or not verify_restore_request(request, verify=verify)):
        return _answer("bad_request")
    address = request["address"]

    # 1 · seated
    principal_channel = client.principal_channel_of(address)
    if not principal_channel:
        return _answer("not_seated")
    principal_channel = int(principal_channel)

    # 2 · the directory, when there is one: a revoked address (or person) never restores
    standing = directory_status(stack=stack, address=address, deployment=deployment, genesis=str(genesis))
    if standing == "absent":
        return _held("not_in_directory", principal_channel)
    if standing is not None and standing != "active":
        return _answer("not_active", principal_channel=principal_channel)

    # 3 · the custodian's own seating record names the principal book AND the enc key; the chain, the book's
    #     writers and the principal at its fixed path must all agree with it (seat_record, D6)
    verdict = seat_verdict(chain=chain, stack=stack, address=address, principal_channel=principal_channel,
                           deployment=deployment, verify=verify, seat_on_record=seat_on_record)
    if verdict["hold"]:
        return _held(verdict["hold"], principal_channel)
    # 4 · the enc key ON RECORD — the recorded one, confirmed by the verified principal; never from the request
    if verdict["no_key"]:
        return _answer("no_key_on_record", principal_channel=principal_channel)
    enc_key = verdict["enc_key"]

    # 5 · the books the chain says this address is on, and only those
    channels = sorted({int(ch) for ch, role in (client.books_for_address(address) or [])
                       if _is_reading_seat(role)})
    keyring: list = []
    books: list = []
    not_held: list = []
    sealed_channels: list = []
    own_channel = _own_request_channel(stack, address, deployment)
    escrow_homes(stack)          # raises when the home cannot be told: to retry, never "the custodian holds none"
    for ch in channels:
        uuid = _book_uuid(genesis, ch)
        try:
            refuse_escrow_home(stack, uuid, where="restore")
            key = stack.key_for(uuid)
        except Exception:  # noqa: BLE001 — no key held, or the escrow home: not re-issued, said so
            not_held.append(uuid)
            continue
        if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
            not_held.append(uuid)
            continue
        # 6 · sealed to the enc key on record, bound to its own book
        # sealed by the verified principal on record (N3b): v2 to a PQ-native identity, never v1
        keyring.append(seal_book_key_entry(uuid, ch, enc_key, bytes(key), recipient=verdict.get("principal"),
                                           book_label=_label(uuid, ch, principal_channel, deployment, own_channel)))
        books.append(uuid)
        sealed_channels.append(ch)
    if not keyring:
        return _answer("nothing_held", not_held=not_held, principal_channel=principal_channel)

    # 7 · the relay token for this seat (join_accept's rule)
    relay_token = None
    if relay_secret and deployment.get("relay_url"):
        from content.relay_tokens import mint_operator_relay_token  # noqa: PLC0415
        relay_token = mint_operator_relay_token(relay_secret, address,
                                                ttl_seconds=(int(relay_ttl_days) * 86400) or None)

    # 8 · Packet 2, re-issued
    return _answer("reissued", books=books, not_held=not_held, principal_channel=principal_channel,
                   rpc=deployment.get("rpc"), genesis=genesis, media=deployment.get("media"),
                   channels=sealed_channels, keyring=keyring, first_acts=[],
                   relay_url=deployment.get("relay_url") or None,
                   content_index=deployment.get("index_url") or None, relay_token=relay_token)


def public_result(fulfilment: dict) -> dict:
    """What the request-book record carries (plan D2): the outcome and book uuids. Never a key, a sealed blob or
    the relay token."""
    return {"outcome": fulfilment["outcome"], "books": list(fulfilment["books"]),
            "not_held": list(fulfilment["not_held"])}


@tool("restore_keyring")
def _restore_keyring_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter — the console's path for a restore a human approves (one routed without a standing
    rule). `params`: `request` (the intake restore request) and `deployment` (the public endpoints). The relay
    master secret is read from the TOOLBOX's own env (`MNEM_RELAY_TOKEN`, TTL `MNEM_RELAY_TOKEN_TTL_DAYS`),
    exactly as `join_accept` reads it, so it never transits the call. Returns the fulfilment; the CALLER posts
    `join_response` to the intake and records `public_result` — this tool writes nothing. A human's approval
    does not override the seating-record check: a `held` result (no `join_response`) is posted nowhere, and is
    resolved by declining it or by making the seating record and the chain agree first."""
    return restore_keyring(chain=ctx.chain, stack=ctx.stack, request=params["request"],
                           deployment=params["deployment"], verify=_live_sr25519_verify,
                           relay_secret=os.environ.get("MNEM_RELAY_TOKEN", "").strip(),
                           relay_ttl_days=int(os.environ.get("MNEM_RELAY_TOKEN_TTL_DAYS") or 0))


__all__ = ["HELD", "NoSeatRegistry", "REFUSALS", "public_result", "read_directory_status", "read_seat_on_record",
           "restore_keyring"]
