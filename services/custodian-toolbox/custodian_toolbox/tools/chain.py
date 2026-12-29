"""Chain tools — thin, deterministic, idempotent wrappers over the EXISTING chain drivers.

Every tool here is a hand-written wrapper over a method that already exists on
`mnembook.cloud_chain.CloudChain` (`ensure_scribe`, `ensure_funded`, `create_channel`,
`ensure_actant`, `ensure_listener`) or, for a generic sudo call, the underlying
`MnembookClient._submit_sudo_call`. The idempotence and tx-hash capture belong to those drivers;
the tools only map a named `kind` + params onto the right driver call and return the driver's
audit dict (`{call, tx_hash, block, skipped}`) — nothing more.

TESTABILITY IS THE POINT: each tool takes an injected `ToolContext` (`ctx.chain` + `ctx.signer`),
so it calls NO network and imports NO substrate. Tests inject a fake chain that records calls and
returns canned audits. (Relocated behavior-preserving from the mnem-cloud `mnem-toolbox` service;
the only change is the injected `ToolContext` in place of positional `chain, signer` — see
docs/unified-custodian-toolbox-build-plan.md.)
"""
from __future__ import annotations

from typing import Any, Optional

from ..registry import tool

# The default per-address funding floor for a fresh (0-balance) node — enough to exist on-chain
# before any channel ACL add (a 0-balance address is `InvalidNode`). The caller may override via
# the `fund` tool's explicit `plancks`.
MAI = 10**12


def _audit_from_receipt(call: str, receipt: Any) -> dict:
    """Fold a raw mnembook extrinsic receipt into the same audit shape as
    `CloudChain.TxResult.as_audit()` (`{call, tx_hash, block, skipped}`), so a sudo tool's output
    streams uniformly alongside the CloudChain-backed tools. Extraction is by `getattr` only — no
    `mnembook` import — to keep this module offline-testable. A None receipt means the driver
    treated the call as an idempotent no-op."""
    if receipt is None:
        return {"call": call, "tx_hash": "", "block": None, "skipped": True}
    return {
        "call": call,
        "tx_hash": getattr(receipt, "extrinsic_hash", "") or "",
        "block": getattr(receipt, "block_number", None),
        "skipped": False,
    }


# ---- the tools --------------------------------------------------------------------------


def _sudo_hand(ctx: Any) -> Any:
    """THE SUDO KEY for the two participation-gate acts that are genuinely sudo.

    `ToolContext` has said since it was written that `sudo_signer` exists "for a deployment whose sudo
    key ≠ custodian key (imported/BYO tenant) … used only for the participation-gate acts that are
    genuinely sudo (scribe_add's Root call and fund's balance issuance)". Both tools then passed
    `ctx.signer`, the CUSTODIAN key, so on a split-key tenant the contract was documented and not kept.

    It is not academic. `force_add_scribe` is `_submit_sudo` — a Root-origin call the chain refuses from
    any other key — so `scribe_add` could only ever have worked on a collapsed (founded) tenant. And
    `fund` is a plain `transfer_keep_alive`, so it spends whichever hand signs it: on mummai the
    custodian holds 8.8T and sudo 57.9T, and issuing from the custodian silently drains the wrong purse
    while looking like it worked (mummai's keys ARE separate — sudo 5EZoMi…, custodian 5GVora…).

    None ⇒ the collapsed model, where `signer` is both and this is a no-op — unless the host said sudo is
    PARKED here (`ctx.sudo_parked`, decision 11): then a sudo step without a parking signer is refused, and
    never signed by the custodian."""
    hand = getattr(ctx, "sudo_signer", None)
    if hand is not None:
        return hand
    if getattr(ctx, "sudo_parked", False):
        raise ValueError("sudo is parked on this hand but it has no parking signer: nothing was signed")
    return ctx.signer


def _root_hand(ctx: Any) -> Any:
    """The signer of the generic `sudo` tool: a PARKING sudo signer when the hand has one (decision 11: the act
    is parked for the Archivist, never signed by the custodian), else `ctx.signer` as before (which that tool
    has always required to be the sudo key)."""
    from custodian_toolbox.sudo_acts import parks
    hand = getattr(ctx, "sudo_signer", None)
    if parks(hand):
        return hand
    if getattr(ctx, "sudo_parked", False):
        raise ValueError("sudo is parked on this hand but it has no parking signer: nothing was signed")
    return ctx.signer


@tool("scribe_add")
def scribe_add(ctx: Any, *, address: str) -> dict:
    """Whitelist `address` into the global scribe set (the prerequisite for any channel
    actant/listener add). Idempotent: already-a-scribe → a skipped no-op.

    Signed by the SUDO hand: `force_add_scribe` is a Root-origin call (see `_sudo_hand`)."""
    return ctx.chain.ensure_scribe(address, signer=_sudo_hand(ctx)).as_audit()


@tool("fund")
def fund(ctx: Any, *, address: str, plancks: int = MAI) -> dict:
    """Ensure `address` holds at least `plancks` free balance (a fresh 0-balance address must be
    funded before any channel ACL add). Defaults to `MAI` (the per-address floor); the caller may
    pass an explicit `plancks`. Idempotent: already-funded → skipped; else transfer the shortfall.

    Issued from the SUDO hand — balance issuance is the deployment's, not the custodian's (see
    `_sudo_hand`)."""
    return ctx.chain.ensure_funded(address, int(plancks), signer=_sudo_hand(ctx)).as_audit()


@tool("provision")
def provision(ctx: Any, *, configurator: str, writers: list[str],
              readers: list[str], purpose: str) -> dict:
    """Create a channel (a mnembook) with `configurator` as its configurator, then seat the initial
    ACL: each `writers` address becomes an actant (write) AND a listener (read); each `readers`
    address becomes a listener (read) only — the actant/listener split used across the stack
    (`CloudChain.seat`). Returns the new `channel_id` plus the ordered audit dicts. `purpose` is
    echoed back for the caller's record (not written on-chain here).

    NOTE — deterministic + thin by design: this does NOT scribe-add/fund the writers/readers. A
    fresh address must already be a funded scribe (run the `scribe_add` + `fund` tools first) or the
    ACL add fails `InvalidNode`; ordering across tools is the caller's to sequence. Channel creation
    is NOT idempotent (a re-run makes a SECOND channel), so the caller must record `channel_id` and
    not re-provision — hence provision is separate from `grant`."""
    channel_id, create_tx = ctx.chain.create_channel(configurator, signer=ctx.signer)
    tx_hashes = [create_tx.as_audit()]
    for w in writers or []:
        tx_hashes.append(ctx.chain.ensure_actant(channel_id, w, signer=ctx.signer).as_audit())
        tx_hashes.append(ctx.chain.ensure_listener(channel_id, w, signer=ctx.signer).as_audit())
    for r in readers or []:
        tx_hashes.append(ctx.chain.ensure_listener(channel_id, r, signer=ctx.signer).as_audit())
    return {"channel_id": channel_id, "purpose": purpose, "tx_hashes": tx_hashes}


def _own_request_book_refusal(ctx: Any, channel_id: int, address: str, ch1_channel: Any,
                              tier: str = "actant") -> Optional[str]:
    """None when `address` may be seated on `channel_id`, else why not: an operator's OWN request book seats only that
    operator, at the address they hold now, and the custodian; and, to read it, the service this hand is told reads the
    request books (`request_books.request_book_reader`). HERE, not in the callers: the console's Add seat, the
    organization plan and a direct call all end in this tool. FAILS CLOSED when the list cannot be read."""
    from physical.request_books import own_request_books, request_book_reader  # noqa: PLC0415

    from .reads import _estate_coords  # noqa: PLC0415
    try:
        raw = getattr(ctx.stack, "raw", ctx.stack)
        hand = getattr(ctx.signer, "ss58_address", None)
        mine = _estate_coords(ctx)[1]
        if ch1_channel and mine and int(ch1_channel) != int(mine):     # no pointer would show it: the caller's is not believed
            return (f"the caller names channel {ch1_channel} as the custodian's principal book and this hand's is "
                    f"{mine}: nobody was seated on channel {channel_id}")
        book = next((b for b in own_request_books(raw, ch1_channel or mine, hand)
            if b["channel"] == channel_id), None)
    except Exception as exc:  # noqa: BLE001
        return (f"could not read which channels are operators' own request books ({type(exc).__name__}): nobody was "
                f"seated on channel {channel_id}")
    if book is None:
        return None
    theirs = {hand, getattr(getattr(raw, "escrow", None), "custodian", None)}
    if book["state"] == "active":
        theirs.add(book["operator_address"])
    if tier == "listener":              # a rotated operator's book too: what still waits there must be seen
        theirs.add(request_book_reader()[0])
    if address in theirs:
        return None
    return (f"channel {channel_id} is an operator's own request book, private to them and the custodian (and a console "
            f"that reads it, if this archive names one): {address} was not seated")


@tool("grant")
def grant(ctx: Any, *, channel_id: int, address: str, tier: str, deployment: Optional[dict] = None,
          ch1_channel: Optional[int] = None) -> dict:
    """Grant `address` a seat on `channel_id`: `tier="actant"` → write (actant set),
    `tier="listener"` → read (listener set). Idempotent: already-seated → skipped. With `deployment`, an open seat
    term for that address and channel is closed `reseated` afterwards (`seat_terms.close_on_reseat`), reported as
    `term_close` when there was one.

    An operator's own request book is refused (`status: routed`, nothing signed) to anyone but them and the custodian,
    save for the reading seat of the service that reads the request books.
    Those books are listed in the custodian's ch1: `ch1_channel`, else the deployment's, else the hand's own."""
    if tier not in ("actant", "listener"):
        raise ValueError(f"unknown tier {tier!r} (want 'actant' or 'listener')")
    refusal = _own_request_book_refusal(ctx, int(channel_id), address,
                                        ch1_channel or (deployment or {}).get("custodian_principal_channel"), tier)
    if refusal:
        return {"status": "routed", "reason": refusal}
    from .seat_terms import close_on_reseat, seat_held  # noqa: PLC0415
    held = seat_held(ctx, address, channel_id) if deployment else True
    if tier == "actant":
        tx = ctx.chain.ensure_actant(int(channel_id), address, signer=ctx.signer)
    else:
        tx = ctx.chain.ensure_listener(int(channel_id), address, signer=ctx.signer)
    out = tx.as_audit()
    if deployment:
        closed = close_on_reseat(ctx, deployment, address, int(channel_id), held_before=held)
        if closed is not None:
            out = {**out, "term_close": closed}
    return out


@tool("revoke")
def revoke(ctx: Any, *, channel_id: int, address: str, tier: str) -> dict:
    """Revoke a channel seat — NOT AVAILABLE, deliberately. `MnembookClient` now has
    `remove_actant`/`remove_listener`, but they are used ONLY by `tools.drive.end_drive_access`, for the
    tenant's drive seat, on books the drive tools may touch — never as a general revoke: taking a seat off a
    book does not take back a content key the address already holds (`physical.connect_book`: "deletion is
    not revocation"). Do not wire this tool to those calls; a general per-channel revoke needs its own design.
    (Scribe-set removal is a different, global act — not a per-channel revoke.)"""
    raise NotImplementedError(
        "a bare per-channel revoke is not offered: revoke an ADDRESS with `revoke_access` (every channel it "
        "is on, read back, recorded in the directory) or a person with `revoke_person`")


@tool("sudo")
def sudo(ctx: Any, *, call: str, params: dict) -> dict:
    """Submit a generic Root-origin call wrapped in `Sudo.sudo(...)`, signed by the sudo key.
    `call` is `"<pallet>.<function>"` (bare `"<function>"` defaults to the `Metarium` pallet);
    `params` are the inner call's params. Returns the audit dict. `ctx.signer` MUST be the sudo key
    — the pallet enforces Root origin. Not idempotent in general (sudo can do anything); the caller
    owns re-drive safety for a specific call."""
    module, _, func = call.rpartition(".")
    module = module or "Metarium"
    if not func:
        raise ValueError(f"sudo call {call!r} names no function")
    receipt = ctx.chain.client._submit_sudo_call(module, func, dict(params or {}), _root_hand(ctx))  # noqa: SLF001
    return _audit_from_receipt(f"Sudo.sudo:{call}", receipt)
