"""`seat_answer_rebuild` (SR3 of docs/design/seat-answer-resend.md): make Packet 2 again for a seat that LANDED
but whose answer was lost, from what is already true. It never provisions, scribe-adds, funds, grants, files or
anchors: it reads (through `seat_status`), then seals the custodian's book keys to the joiner's verified Packet-1
`enc_key`, then builds the packet. It writes nothing and posts nothing; the caller delivers the packet (SR4).

REFUSES, naming why, when: Packet 1 does not verify; the seat is not `landed` (`seat_status` says which step
is missing, or that the chain could not be read); more than one book could be the joiner's (a person picks:
sealing the wrong book to a person cannot be undone); or the seat used an invite (its grants are not recorded
anywhere a rebuild can read, so a rebuilt packet would silently leave the person without those keys; that is
a known limit of this step, not a decision).

EQUIVALENT, NOT IDENTICAL: ids, endpoints, `first_acts` and (deployment TTL 0) the relay token come out the
same; each sealed key is a fresh seal, so the ciphertext differs and opens to the same key. `created_at` is the
rebuild's time. The result carries `rebuilt: True` OUTSIDE the packet (the join_response schema is not changed
here). Holds the custodian's book keys: the armed hand's, never the lock-free read lane.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from ..registry import tool
from .onboarding import _live_sr25519_verify, seal_book_key_entry
from .seat_records import SeatRefused
from .seat_status import seat_status_in
from .reads import _raw


def _mint_relay_token(joiner: str, dep: dict) -> str:
    """The token the seat minted: keyed by the toolbox's OWN env secret (never params), deterministic in
    (secret, operator) when the TTL is 0. Mirrors `join_accept`'s block; empty when either piece is absent."""
    secret = os.environ.get("MNEM_RELAY_TOKEN", "").strip()
    if not (secret and dep.get("relay_url")):
        return ""
    from content.relay_tokens import mint_operator_relay_token  # noqa: PLC0415 — pure, lazy
    ttl_days = int(os.environ.get("MNEM_RELAY_TOKEN_TTL_DAYS") or 0)
    return mint_operator_relay_token(secret, joiner, ttl_seconds=(ttl_days * 86400) or None)


def seat_answer_rebuild_in(ctx: Any, *, packet: dict, custodian: str, deployment: dict, invite_id: Optional[str],
                           verify: Optional[Callable[[str, bytes, str], bool]] = None,
                           index_url: Optional[str] = None, now: Optional[str] = None) -> dict:
    from content.joinpackets import build_join_response, principal_from_join_request  # noqa: PLC0415

    joiner, enc_key, request_uuid = packet["address"], packet["enc_key"], packet["uuid"]
    principal = principal_from_join_request(packet, verify=verify or _live_sr25519_verify)
    if principal is None:
        raise SeatRefused(f"seat_answer_rebuild refuses {joiner}: Packet 1 failed signature verification "
                          "(a book key is never sealed to a key that is not the verified joiner's); nothing was written")
    if invite_id:
        raise SeatRefused("seat_answer_rebuild refuses: this seat used an invite, and its grants are not recorded "
                          "where a rebuild can read them, so the rebuilt answer would leave the person without those "
                          "keys. Nothing was written. (A known limit of this step.)")
    from ..own_request_book import refuse_rotated  # noqa: PLC0415
    refuse_rotated(ctx.stack, deployment, joiner, custodian)      # its book is still there, and the packet may be a thief's
    st = seat_status_in(ctx, request_uuid=request_uuid, joiner=joiner, deployment=deployment,
                        packet_available=True, index_url=index_url or deployment.get("index_url"))
    if st["state"] != "landed" or st.get("errors"):
        if st["state"] == "landed":                      # landed, but a read that could name a second book failed
            raise SeatRefused(f"seat_answer_rebuild refuses {joiner}: the seat looks landed but some reads failed "
                              f"({', '.join(st['errors'])}), so a second book cannot be ruled out. Nothing was written.")
        gaps = [f"{s['step']}: {s['evidence']}" for s in st["steps"] if s["done"] is not True and s["step"] in
                ("request_seat", "book", "whoami", "principal", "anchored")]
        raise SeatRefused(f"seat_answer_rebuild refuses {joiner}: the seat is {st['state']}, not landed. {st['words']} "
                          + ("; ".join(gaps) + ". " if gaps else "") + "Nothing was written (a rebuild never fills a gap; "
                          "finishing a seat is join_accept with `existing`).")
    stack = _raw(ctx)
    book = st["book"]
    rb_book, rb_channel = st["request_book"]["uuid"], int(st["request_book"]["channel"])      # their own one, or the shared one
    if not rb_book:
        raise SeatRefused(f"seat_answer_rebuild refuses {joiner}: the deployment names no request book. Nothing was written.")
    if rb_book != deployment.get("custodian_request_book"):
        # A seal cannot be taken back, so their own book must also stand in the list every guard reads: one recorded for two
        # operators reads as whole on this seat alone.
        from physical.request_books import own_request_books  # noqa: PLC0415
        try:
            listed = any((b["uuid"], b["channel"], b["operator_address"]) == (rb_book, rb_channel, joiner) for b in
                         own_request_books(stack, deployment.get("custodian_principal_channel"), custodian))
        except Exception as exc:  # noqa: BLE001
            raise SeatRefused(f"seat_answer_rebuild refuses {joiner}: the operators' own request books could not be read "
                              f"({exc}). Nothing was written.") from None
        if not listed:
            raise SeatRefused(f"seat_answer_rebuild refuses {joiner}: request book {rb_book} is not listed as theirs. "
                              "Nothing was written.")
    try:
        rb_key = stack.key_for(rb_book)
    except Exception as exc:  # noqa: BLE001 — absent from the custodian's keyring
        raise SeatRefused(f"seat_answer_rebuild refuses {joiner}: the custodian holds no key for their request book "
                          f"{rb_book} ({type(exc).__name__}). Nothing was written.") from None
    # sealed by the joiner's VERIFIED record, as the seat sealed them (v2 to a PQ-native joiner, never v1; N3b)
    keyring = [seal_book_key_entry(book["book_uuid"], book["channel_id"], enc_key, stack.key_for(book["book_uuid"]),
                                   book_label=f"principal book for {joiner[:8]}", recipient=principal),
               seal_book_key_entry(rb_book, rb_channel, enc_key, rb_key,
                                   book_label="request book (mailbox up)", recipient=principal)]
    created = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    token = _mint_relay_token(joiner, deployment)
    join_response = build_join_response(
        request_uuid, packet.get("deployment") or deployment["deployment_name"], status="accepted",
        created_at=created, rpc=deployment["rpc"], genesis=deployment["genesis"], media=deployment["media"],
        channels=[book["channel_id"]], principal_channel=book["channel_id"], keyring=keyring,
        first_acts=[{"act": "set_principal_channel", "channel": book["channel_id"]}],
        relay_url=deployment.get("relay_url", ""), content_index=deployment["index_url"],
        relay_token=token or None, grants=None)
    return {"tool": "seat_answer_rebuild", "rebuilt": True, "join_response": join_response, "book": book,
            "keyring": keyring, "status": st}


@tool("seat_answer_rebuild")
def _seat_answer_rebuild_tool(ctx: Any, *, packet: dict, custodian: str, deployment: dict,
                              invite_id: Optional[str], now: Optional[str] = None) -> dict:
    """Dispatch adapter. `{packet (the joiner's Packet 1), custodian, deployment: {...as join_accept's...},
    invite_id}`. `invite_id` is REQUIRED (null when the seat used no invite): a rebuild cannot rebuild an invite's
    grants, so the caller must say, and a misspelled or missing parameter is an error, never a silent "no invite".
    Reads and seals only; the caller posts the packet to the intake."""
    return seat_answer_rebuild_in(ctx, packet=packet, custodian=custodian, deployment=deployment, invite_id=invite_id, now=now)
