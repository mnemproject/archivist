#!/usr/bin/env python3
"""One-time seed of the member registry from the chain — the CUSTODIAN backfill (YIP-0021, Eval 3).

The custodian's exhaustive, durable member registry (`members/active/`, `physical.app_role.operator_seat`)
is the "who do I govern" list the chain's `PrincipalChannelOf` ACL never enumerated. A pre-existing
deployment has operators on-chain but no seat records yet; this seeds one active seat per chain address
(tier "custodian" for the custodian's own address, "writer" otherwise), skipping anyone already seated and
respecting NEVER-REINSTATE (a rotated address is never re-seated — its chain residue is inert).

This is a THIN WRAPPER: the logic lives ONCE in `ops/propagate-custodian-config.py` (`backfill_seats`), also
reachable as `propagate-custodian-config.py --backfill-seats`. Two entrypoints, one implementation.

  MNEM_RPC=… MNEM_KEYRING_PATH=… MNEM_OPERATOR_MNEMONIC=… [MNEM_CLOUD_STORE_REF=…|MNEM_STORE_DIR=…] \
      MNEM_INDEX_DB=… MNEM_INVENTORY_CHANNEL=… MNEM_INVENTORY_BOOK=… \
      ops/backfill-operator-seats.py [--dry-run]
  # run with the custodian venv, e.g. ~/.mnem-archivist/mnem-archives/.venv/bin/python
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))


def _load_propagate():
    """Import the sibling `ops/propagate-custodian-config.py` — it owns `backfill_seats` +
    `build_stack_from_env` (via its own seed-whoami import)."""
    spec = importlib.util.spec_from_file_location(
        "ops_propagate_custodian_config", os.path.join(_REPO, "ops", "propagate-custodian-config.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Seed the member registry from the chain snapshot (custodian side).")
    ap.add_argument("--dry-run", action="store_true", help="report what would be seated, write nothing")
    args = ap.parse_args(argv)

    from substrateinterface import Keypair
    prop = _load_propagate()
    signer = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    stack = prop._load_seed_whoami().build_stack_from_env(signer)

    print("# backfilling the member registry from the chain snapshot:", file=sys.stderr)
    bf = prop.backfill_seats(stack, signer, dry_run=args.dry_run)
    print(f"# backfill: created={bf['created']} already-seated={bf['already']} skipped={bf['skipped']} "
          f"flagged-for-a-human={bf['flagged']}"
          f"{' (dry-run)' if args.dry_run else ''}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
