#!/usr/bin/env python3
"""Re-project every operator's whoami so a custodian-config change reaches them — the CUSTODIAN broadcast
(YIP-0021). Also the home of the one-time member-registry backfill (shared with
`ops/backfill-operator-seats.py`).

A custodian-field change (index cutover, request-book move, RPC rotation, a new deployment name) is NOT DONE
until every operator's `/whoami.yobj` reflects it — a whoami is the operator's ONLY self-serve source for
how to reach their custodian, so a stale one re-strands them. This script enumerates operators, re-projects
each whoami fresh from live sources (`project_whoami` re-resolves custodian + deployment + applications from
the chain/inventory every run), diffs against the currently-filed leaf (ignoring `updated_at`), and re-files
+ anchors only the ones that changed.

ENUMERATION uses BOTH the durable member registry (`list_operator_seats(subtree="active")` — the source of
truth a custodian owns, no chain walk) AND the chain (`principal_channels_snapshot()` — the exhaustiveness
proof), and REPORTS both-way diffs (in chain but not registry = "unseated in registry"; in registry but not
chain = "stale registry row"). `--backfill-seats` seeds the registry from the chain snapshot before the
sweep, so a fresh deployment's registry is completed from the ACL that predates it (the custodian's own
address is seated at tier "custodian"; a NEVER-REINSTATE clash is reported + skipped, never overridden).

  MNEM_RPC=… MNEM_KEYRING_PATH=… MNEM_OPERATOR_MNEMONIC=… [MNEM_CLOUD_STORE_REF=…|MNEM_STORE_DIR=…] \
      MNEM_INDEX_DB=… MNEM_INVENTORY_CHANNEL=… MNEM_INVENTORY_BOOK=… \
      ops/propagate-custodian-config.py [--dry-run] [--only <ss58> …] [--backfill-seats]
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
    """Import the sibling `ops/seed-whoami.py` as a module (see assign-app-role.py for the rationale)."""
    spec = importlib.util.spec_from_file_location(
        "ops_seed_whoami", os.path.join(_REPO, "ops", "seed-whoami.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _read_current_whoami(book, key, channel) -> "dict | None":
    """Read the CURRENTLY-FILED `/whoami.yobj` from an operator's principal book. The whoami is now SEALED, so
    unseal the stored bytes with the operator's book `key` under the channel context (the `book` is opened with
    that key). None if absent / unreadable (→ treat as no current whoami)."""
    from content.archiver import _context
    from content.crypto import unseal
    from content.whoami import WHOAMI_PATH
    try:
        if not (book._tree.has_path(WHOAMI_PATH) if hasattr(book._tree, "has_path") else False):
            return None
        kuri = book._tree.resolve(WHOAMI_PATH)
        raw = bytes(book._tree.store.get(kuri))
        return json.loads(unseal(raw, key, context=_context(int(channel))))
    except Exception:  # noqa: BLE001 — an unreadable/absent leaf → treat as "no current whoami"
        return None


def _differs(old: "dict | None", new: dict) -> bool:
    """Do two whoami yObjs differ in anything BUT `updated_at`? (a re-projection always bumps updated_at, so
    ignoring it avoids a pointless re-file every run)."""
    if old is None:
        return True
    a = {k: v for k, v in old.items() if k != "updated_at"}
    b = {k: v for k, v in new.items() if k != "updated_at"}
    return a != b


def backfill_seats(stack, signer, *, dry_run: bool) -> dict:
    """Seed the member registry (`members/active/`) from the chain's `PrincipalChannelOf` snapshot — the
    one-time completeness seed (also the body of `ops/backfill-operator-seats.py`). For each chain address
    missing an active seat, file an operator_seat: tier "custodian" for the signing custodian's own address,
    "writer" for everyone else. Skips (reports) an address already seated, and any NEVER-REINSTATE clash (a
    rotated address the chain still lists — its residue is inert). Returns a counts dict.

    THE POINTER IS NOT TRUSTED. `PrincipalChannelOf` is set by the address itself, so anyone holding only its
    signing key can aim it at a book they write (the request book) — and a seat seeded from it would launder
    that pointer into the custodian's own record, which restores and key deliveries trust. So a pointer is
    seeded ONLY when its channel is plainly the address's own principal book
    (`physical.app_role.principal_book_refusal`: configured by this custodian, writers ⊆ {custodian, address},
    the address seated on it). Any other pointer is FLAGGED for a human (`counts["flagged"]`) and never filed.
    A backfilled seat carries NO enc key (it never saw the operator's verified join packet), so a restore for
    it is held until the operator is re-seated from that packet."""
    from physical.app_role import build_operator_seat, operator_seat_uuid, principal_book_refusal

    counts = {"created": 0, "already": 0, "skipped": 0, "flagged": 0}
    now = _now()
    if not dry_run:
        stack.inventory.define_operator_seat_type(signer=signer, committed_at=now)

    active = {s["operator_address"] for s in stack.inventory.list_operator_seats(subtree="active")}
    rotated_uuids = {s["uuid"] for s in stack.inventory.list_operator_seats(subtree="rotated")}
    chain = stack.mnembook.principal_channels_snapshot()

    for addr, ch in sorted(chain.items()):
        if addr in active:
            counts["already"] += 1
            continue
        if operator_seat_uuid(addr) in rotated_uuids:
            print(f"  backfill SKIP {addr}: rotated (NEVER-REINSTATE) — chain residue is inert", file=sys.stderr)
            counts["skipped"] += 1
            continue
        refusal = principal_book_refusal(stack.mnembook, channel=int(ch), address=addr,
                                         custodian=signer.ss58_address)
        if refusal:
            print(f"  backfill FLAG {addr}: its chain pointer (channel {ch}) is not its own principal book — "
                  f"{refusal}; NOT seated, a human decides", file=sys.stderr)
            counts["flagged"] += 1
            continue
        tier = "custodian" if addr == signer.ss58_address else "writer"
        if dry_run:
            print(f"  backfill DRY-RUN would seat {addr} (channel {ch}, tier {tier})", file=sys.stderr)
            counts["created"] += 1
            continue
        seat = build_operator_seat(addr, tier, ch, seated_at=now)
        try:
            stack.inventory.file_operator_seat(seat, signer=signer, committed_at=now)
            print(f"  backfill seated {addr} (channel {ch}, tier {tier})", file=sys.stderr)
            counts["created"] += 1
        except ValueError as e:  # NEVER-REINSTATE (rotated address) → report + skip
            print(f"  backfill SKIP {addr}: {e}", file=sys.stderr)
            counts["skipped"] += 1
    return counts


def _report_enumeration_diff(stack) -> "tuple[list[str], dict[str, int]]":
    """The registry∪chain enumeration + the both-way diff report (to stderr). Returns
    `(targets, chain_snapshot)` — `targets` is the union (registry active ∪ chain), sorted."""
    registry = {s["operator_address"] for s in stack.inventory.list_operator_seats(subtree="active")}
    chain = stack.mnembook.principal_channels_snapshot()
    chain_addrs = set(chain)

    for addr in sorted(chain_addrs - registry):
        print(f"  DIFF: {addr} is on-chain (PrincipalChannelOf) but NOT in the member registry "
              f"— unseated in registry (backfill it)", file=sys.stderr)
    for addr in sorted(registry - chain_addrs):
        print(f"  DIFF: {addr} is in the member registry but has NO chain PrincipalChannelOf "
              f"— stale registry row (rotated on-chain, or never set the pointer)", file=sys.stderr)
    return sorted(registry | chain_addrs), chain


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Re-project every operator's whoami on a custodian-config change.")
    ap.add_argument("--dry-run", action="store_true", help="report + diff, write nothing")
    ap.add_argument("--only", action="append", default=[], metavar="SS58",
                    help="restrict to these operator address(es) — repeatable")
    ap.add_argument("--backfill-seats", action="store_true",
                    help="seed the member registry from the chain snapshot before sweeping")
    args = ap.parse_args(argv)

    from substrateinterface import Keypair
    seed = _load_seed_whoami()
    signer = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    stack = seed.build_stack_from_env(signer)

    if args.backfill_seats:
        print("# backfilling the member registry from the chain snapshot:", file=sys.stderr)
        bf = backfill_seats(stack, signer, dry_run=args.dry_run)
        print(f"# backfill: created={bf['created']} already-seated={bf['already']} skipped={bf['skipped']} "
              f"flagged-for-a-human={bf['flagged']}", file=sys.stderr)

    print("# enumerating operators (member registry ∪ chain) + diffing:", file=sys.stderr)
    targets, _chain = _report_enumeration_diff(stack)
    if args.only:
        only = set(args.only)
        targets = [t for t in targets if t in only]

    counts = {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0}
    for operator in targets:
        try:
            projected = seed.project_whoami(stack, signer, operator)
        except SystemExit as e:  # missing principal / enc_key / config → skip + report, never a partial leaf
            print(f"  {operator}: skipped — {e}", file=sys.stderr)
            counts["skipped"] += 1
            continue
        whoami, book, key = projected["whoami"], projected["book"], projected["key"]

        old = _read_current_whoami(book, key, whoami["principal_book"]["channel"])
        # carry over seated_at from the existing leaf when we didn't derive one (roles/config are re-resolved
        # fresh; seated_at is a historical fact only the old leaf remembers).
        if old and old.get("seated_at") and "seated_at" not in whoami:
            whoami["seated_at"] = old["seated_at"]

        if not _differs(old, whoami):
            counts["unchanged"] += 1
            print(f"  {operator}: unchanged, skipped", file=sys.stderr)
            continue
        was_absent = old is None
        if args.dry_run:
            print(f"  {operator}: DRY-RUN would {'create' if was_absent else 'update'} /whoami.yobj",
                  file=sys.stderr)
        else:
            try:
                seed.file_whoami(stack, signer, whoami, book, key)
            except SystemExit as e:  # another writer got there first: said, and the others are still done
                print(f"  {operator}: skipped — {e}", file=sys.stderr)
                counts["skipped"] += 1
                continue
            print(f"  {operator}: {'created' if was_absent else 'updated'} /whoami.yobj", file=sys.stderr)
        counts["created" if was_absent else "updated"] += 1

    print(f"# summary: created={counts['created']} updated={counts['updated']} "
          f"unchanged={counts['unchanged']} skipped={counts['skipped']}"
          f"{' (dry-run)' if args.dry_run else ''}", file=sys.stderr)
    if targets and counts["skipped"] == len(targets):
        return 1                    # nobody was done: one unreadable record stops them all, and must not look like success
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
