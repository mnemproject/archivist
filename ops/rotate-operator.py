#!/usr/bin/env python3
"""Rotate an operator address — the DISPENSABLE-ADDRESS ceremony (YIP-0021, Eval 2), CUSTODIAN side.

Operator addresses are DISPENSABLE by doctrine: identity continuity lives in the PRINCIPAL (the person/org)
and the custodian-held records, NEVER in the address. Losing operator keys is not an incident, it is a
ROTATION — re-bind the same principal to a fresh address; nothing anywhere depends on the old one. This
script orchestrates that ceremony, running the BOOK-RECORD steps and PRINTING (never executing) the CHAIN +
KEY steps (sudo + key sealing stay human-gated):

  EXECUTED (book records):
    - rotate the old operator_seat active→rotated (records rotated_at/rotated_to/reason — one-way, the
      NEVER-REINSTATE wall makes it permanent);
    - re-key every active app_role old→new (revoke old, file new with the SAME roles);
    - re-project the NEW address's whoami IF its PrincipalChannelOf is already set.
  PRINTED (chain + key + principal ceremony):
    - the principal proof swap (the successor co-signs the SAME principal_id; the old address's proof is
      DROPPED) — human/ceremony via ops/seed-principal.py + ops/file-principal.py;
    - FIRST: take the old address off every channel (the console's Machines page: the address, "Retire this machine"; or
      the `revoke_access` tool). Best done before this script runs. Until then its key still opens what it could open:
      this script changes records, and the seats are on the chain;
    - revoke_address for the old via the ch2 sudo lane (force_remove_scribe: it can write to no channel any more. That
      alone leaves its seats, and a seat is all that reading takes);
    - whitelist + set_principal_channel for the new;
    - the per-app seats from the assign-app-role checklist;
    - re-seal every granted book key to the new enc_public_hex.

WALLS: the old address must have an ACTIVE operator_seat (else nothing to rotate); the NEW address must NOT
be a rotated address (NEVER-REINSTATE — a dispensed address can never be a successor).

  MNEM_RPC=… MNEM_KEYRING_PATH=… MNEM_OPERATOR_MNEMONIC=… [MNEM_CLOUD_STORE_REF=…|MNEM_STORE_DIR=…] \
      MNEM_INDEX_DB=… MNEM_INVENTORY_CHANNEL=… MNEM_INVENTORY_BOOK=… \
      ops/rotate-operator.py --old <ss58> --new-packet <successor-join-packet.json> [--reason …] [--dry-run]
  # --new-packet is ops/join-request.py's output JSON: {sr25519_address, enc_public_hex[, profile]}
  # run with the custodian venv, e.g. ~/.mnem-archivist/mnem-archives/.venv/bin/python
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_seed_whoami():
    spec = importlib.util.spec_from_file_location(
        "ops_seed_whoami", os.path.join(_REPO, "ops", "seed-whoami.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CUT_OFF = "the console's Machines page: the address, \"Retire this machine\"; or the revoke_access tool"
#: The chain's `ChannelMembership` bits. Only a writer's and a reader's seat are what `revoke_access` takes away.
SEATS, ROLES = {8: "writer", 16: "reader"}, {1: "custodian", 2: "configurator", 4: "maker"}


def _still_seated(stack, address: str) -> str:
    """What the chain still lets `address` into, for a person to read. Never raises: the rotation itself is done by then."""
    def named(names: dict) -> str:
        return ", ".join(f"ch{ch} ({' and '.join(n for bit, n in names.items() if bits & bit)})" for ch, bits in rows
                         if any(bits & bit for bit in names))
    try:
        rows = sorted((int(ch), int(bits)) for ch, bits in stack.mnembook.books_for_address(address) or [])
    except Exception as exc:  # noqa: BLE001
        return (f"!! COULD NOT READ which channels {address} is on ({type(exc).__name__}). Treat it as still having all its "
                "access until revoke_access says otherwise.")
    seats, roles = named(SEATS), named(ROLES)
    out = [f"!! {address} STILL HAS ACCESS: {seats}. Recording the rotation does not take it away: cut it off now ({CUT_OFF})."
           if seats else f"The chain lists no writer's or reader's seat for {address}."]
    if roles:
        out.append(
            f"!! {address} is also on record as running channels itself: {roles} (a custodian or maker who has handed on "
            f"since is still listed). revoke_access does not take that away. The sudo step above stops it being used: if "
            f"the key may be stolen, do that first. If not, hand the channels on BEFORE the sudo step: only {address} itself "
            f"can hand on a custodian's or maker's place, and afterwards it cannot sign. A configurator's place is changed "
            f"by the channel's custodian, or by an admin of a namespace above it.")
    return "\n".join(out)


def _chain_checklist(old: str, new: str, new_enc: str, rekeyed, registrations, *,
                     new_channel_set: bool) -> list[str]:
    """The chain + key + principal steps a human must run — PRINTED, never executed. `rekeyed` is the list of
    (app_id, roles) re-keyed old→new; `registrations` the full `list_book_registrations()` (to name the books
    to re-seal). `new_channel_set` = whether the successor's PrincipalChannelOf is already pointed."""
    lines = [f"# ROTATION CHECKLIST {old} → {new} — CHAIN + KEY + PRINCIPAL steps (human-gated, NOT run here):"]
    lines.append(f"#  FIRST — CUT OFF THE OLD ADDRESS: revoke access for {old} ({CUT_OFF}). It takes it "
                 f"off every channel and reads that back; it is done only when it says done.")
    lines.append("#  PRINCIPAL (the proof swap — the successor co-signs the SAME principal_id; the old "
                 "address's proof is DROPPED):")
    lines.append(f"#    ops/seed-principal.py --keyfile <successor join-keys.json> "
                 f"--principal-id <the SAME principal_id> --name <same name>")
    lines.append(f"#    ops/file-principal.py --principal-file <that JSON> --channel <successor inv chan> "
                 f"--expect-address {new}   # drops {old} from verified_addresses; deliverers stop sealing to it")
    lines.append("#  SUDO (ch2 lane — another act than revoke_access: the old address can write to no channel any more):")
    lines.append(f"#    revoke_address request for {old} (force_remove_scribe fulfils it) — it does NOT "
                 f"take the seats off, and a seat is all that reading takes: revoke access as well.")
    lines.append("#  WHITELIST + POINTER (the new address's re-entry):")
    lines.append(f"#    force_add_node_to_scribe_set({new})  ;  set_principal_channel(<successor chan>) "
                 f"(self-keyed by {new})")
    if rekeyed:
        lines.append("#  SEATS (per re-keyed app — from the assign-app-role checklist; run "
                     "ops/assign-app-role.py --dry-run per app for the exact add_actant/add_listener lines):")
        for app_id, roles in rekeyed:
            books = [r for r in (registrations or []) if r.get("app_id") == app_id
                     and r.get("purpose") in ("code", "data")]
            for r in books:
                ch, b = r.get("channel_id"), r.get("book_uuid")
                lines.append(f"#    add_actant/add_listener({ch}, {new})   # app {app_id} {roles} "
                             f"book {b} ({r.get('purpose')})")
    lines.append("#  RE-SEAL (every granted book's key to the new enc pubkey — the HUMAN step, never in-process):")
    seen = set()
    for app_id, _roles in rekeyed:
        for r in (registrations or []):
            if r.get("app_id") == app_id and r.get("purpose") in ("code", "data"):
                b, ch = r.get("book_uuid"), r.get("channel_id")
                if b in seen:
                    continue
                seen.add(b)
                lines.append(f"#    ops/seal-content-key.py --book-uuid {b} --channel {ch} "
                             f"--enc-key {new_enc} --principal-of {new} --seat-channel <your ch1 channel> "
                             f"--key-file <that book's key>   # the principal your seating record vouches for")
    if not new_channel_set:
        lines.append(f"#  NOTE: {new} has NO PrincipalChannelOf yet — after set_principal_channel + filing "
                     f"its principal, run ops/seed-whoami.py --operator {new} to project its whoami.")
    lines.append("#  NOTE: sudo + key sealing stay HUMAN-gated — this script executed only the book records.")
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Rotate an operator address (dispensable-address ceremony).")
    ap.add_argument("--old", required=True, help="the outgoing operator ss58 address")
    ap.add_argument("--new-packet", required=True,
                    help="the successor's join packet JSON ({sr25519_address, enc_public_hex[, profile]})")
    ap.add_argument("--reason", default=None, help="free-text note recorded on the rotated seat")
    ap.add_argument("--dry-run", action="store_true", help="print everything, write nothing")
    args = ap.parse_args(argv)

    with open(os.path.expanduser(args.new_packet), encoding="utf-8") as f:
        packet = json.load(f)
    new = packet.get("sr25519_address")
    new_enc = packet.get("enc_public_hex")
    if not new or not new_enc:
        ap.error("--new-packet must have sr25519_address + enc_public_hex (ops/join-request.py output)")

    from substrateinterface import Keypair
    from physical.app_role import build_app_role, operator_seat_uuid

    seed = _load_seed_whoami()
    signer = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    stack = seed.build_stack_from_env(signer)
    now = _now()

    # --- WALL 1: the old must have an active operator_seat — OR this is a RESUME of a crashed run ---
    # A rotation spans several anchors (the seat move, then per-app re-keys); a crash in between leaves
    # the seat already under members/rotated/ (one-way — NEVER-REINSTATE) with some of the old address's
    # app_roles still active. That state must be RESUMABLE, not a dead end: if the old seat was already
    # rotated TO THE SAME successor, skip the seat step and continue the re-key + re-projection
    # idempotently (revoke tolerates already-gone; file supersedes).
    resume = False
    active = {s["operator_address"] for s in stack.inventory.list_operator_seats(subtree="active")}
    if args.old not in active:
        prior = next((s for s in stack.inventory.list_operator_seats(subtree="rotated")
                      if s.get("operator_address") == args.old), None)
        if prior and prior.get("rotated_to") == new:
            resume = True
            print(f"RESUME: {args.old} already rotated → {new} on {prior.get('rotated_at')}; "
                  f"continuing the re-key + re-projection (idempotent)", file=sys.stderr)
        elif prior:
            raise SystemExit(f"{args.old} was already rotated → {prior.get('rotated_to')} (NOT {new}) "
                             f"— a seat rotates to exactly ONE successor")
        else:
            raise SystemExit(f"{args.old} has no active operator_seat — nothing to rotate (never seated)")
    # --- WALL 2: the new must NOT be a rotated address (NEVER-REINSTATE) ---
    rotated_uuids = {s["uuid"] for s in stack.inventory.list_operator_seats(subtree="rotated")}
    if operator_seat_uuid(new) in rotated_uuids:
        raise SystemExit(f"{new} is a ROTATED address (NEVER-REINSTATE) — it can never be a successor")

    # the old operator's active app_roles (to re-key) — capture BEFORE we mutate anything.
    old_roles = stack.inventory.list_app_roles(operator=args.old, subtree="active")
    rekeyed = [(rec["app_id"], list(rec.get("roles") or [])) for rec in old_roles if rec.get("app_id")]
    registrations = stack.inventory.list_book_registrations()

    new_pc = stack.mnembook.principal_channel_of(new)
    checklist = _chain_checklist(args.old, new, new_enc, rekeyed, registrations,
                                 new_channel_set=bool(new_pc))

    if args.dry_run:
        print(f"# DRY-RUN — would rotate operator_seat {args.old} → {new} (reason={args.reason!r})",
              file=sys.stderr)
        for app_id, roles in rekeyed:
            print(f"# DRY-RUN — would re-key app_role {app_id} {roles}: revoke {args.old}, file {new}",
                  file=sys.stderr)
        if new_pc:
            print(f"# DRY-RUN — would re-project whoami for {new} (PrincipalChannelOf={new_pc})", file=sys.stderr)
        else:
            print(f"# DRY-RUN — {new} has no PrincipalChannelOf yet; whoami deferred", file=sys.stderr)
        print("\n".join(checklist), file=sys.stderr)
        print(_still_seated(stack, args.old), file=sys.stderr)
        return 0

    # (2) retire the old seat active→rotated (skipped on RESUME — the crashed run already moved it)
    if not resume:
        stack.inventory.rotate_operator_seat(args.old, rotated_to=new, reason=args.reason,
                                             signer=signer, committed_at=now)
        print(f"rotated operator_seat {args.old} → {new} (recorded rotated_to + reason)", file=sys.stderr)

    # (3) re-key every active app_role old→new (revoke old, file new with the same roles)
    for app_id, roles in rekeyed:
        try:
            stack.inventory.revoke_app_role(app_id, args.old, signer=signer, committed_at=now)
        except KeyError:
            pass  # already gone — tolerate (idempotent re-run)
        new_role = build_app_role(app_id, new, roles, granted_at=now)
        stack.inventory.file_app_role(new_role, signer=signer, committed_at=now)
        print(f"re-keyed app_role {app_id} {roles}: {args.old} → {new}", file=sys.stderr)

    # (5) re-project the NEW address's whoami IF its channel is set (else the checklist says to run seed-whoami)
    if new_pc:
        try:
            projected = seed.project_whoami(stack, signer, new)
            seed.file_whoami(stack, signer, projected["whoami"], projected["book"], projected["key"])
            print(f"re-projected + filed /whoami.yobj for {new}", file=sys.stderr)
        except SystemExit as e:
            print(f"# whoami for {new} deferred — {e}", file=sys.stderr)
    else:
        print(f"# {new} has no PrincipalChannelOf yet — whoami deferred to the checklist below", file=sys.stderr)

    # (4/6) the chain + key + principal steps — PRINTED, never executed
    print("\n".join(checklist), file=sys.stderr)
    print(_still_seated(stack, args.old), file=sys.stderr)       # last, so it is what a person sees
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
