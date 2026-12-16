#!/usr/bin/env python3
"""Backfill `/ytypes/list/` 2.1.0 `leaf_count` into a book's folders — YIP-0028, one full re-cascade.

A folder written before 2.1.0 carries no leaf accounting, and ABSENT MEANS UNKNOWN: the fold refuses to
read a missing count as zero, because that yields an undercount indistinguishable from a correct answer.
So an un-backfilled book reads unknown everywhere rather than wrong anywhere. This makes every count
known at once.

NOTHING FORCES THIS. A book's folders re-stamp on its next ordinary write, which was going to move that
root anyway, and the counts fill in from the leaves upward as writes touch them. Backfill is the
OPTIONAL shortcut that accounts a whole book in one pass — and it is cheapest run early, because it is
O(tree) whenever it happens.

DRY BY DEFAULT. Without `--anchor` this computes the post-backfill root and writes NOTHING: no folder
bytes, no projection, no chain. `--anchor` performs the re-cascade for real and anchors it, which is a
CHAIN WRITE and a new root for the book.

THE CHAIN DOOR IS EITHER ONE. Set MNEM_RELAY_URL for the keyless chain-relay (a tenant whose node RPC is
VPC-internal — the usual case), or MNEM_RPC to dial a node directly. When both are set the relay wins.
This goes through `bootstrap.kilai.build_stacks`, the same builder `ops/kilai.py` pushes with.

  # over the relay (no node reachable):
  MNEM_RELAY_URL=… [MNEM_RELAY_TOKEN=…] MNEM_KEYRING_PATH=… MNEM_OPERATOR_MNEMONIC=… \
      MNEM_INDEX_URL=… MNEM_CLOUD_STORE_REF=… \
      ops/backfill-leaf-count.py --book <uuid> --channel <n> [--book … --channel …] [--anchor]

  # or dialing a node directly:
  MNEM_RPC=… MNEM_KEYRING_PATH=… MNEM_OPERATOR_MNEMONIC=… [MNEM_CLOUD_STORE_REF=…|MNEM_STORE_DIR=…] \
      ops/backfill-leaf-count.py --book <uuid> --channel <n> [--anchor]
  # run with the custodian venv, e.g. ~/.mnem-archivist/mnem-archives/.venv/bin/python
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys
import tempfile

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))


def _load_seed_whoami():
    """Import `ops/seed-whoami.py` — it owns `build_stack_from_env`, so the env contract lives once."""
    spec = importlib.util.spec_from_file_location(
        "ops_seed_whoami", os.path.join(_REPO, "ops", "seed-whoami.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DryStore:
    """A store that READS for real and DISCARDS writes, returning the kuri the write would have produced.

    A dry run must derive the EXACT root the real backfill would anchor, or its report is decoration. It
    can, because a folder kuri is a pure function of the folder's bytes: `blake3://` of the canonical JSON
    is what `ContentStore.put` returns and what `tree.yobj_kuri` computes, so hashing without storing is
    the same answer by construction. Only folder yObjs are put by a cascade — plaintext, no sealing — so
    there is nothing else a real put would have done."""

    def __init__(self, real):
        self._real = real
        self.staged: dict[str, bytes] = {}     # what a real put would have stored, kept so the report can
        #                                        read the cascade's OWN numbers back instead of re-deriving

    def get(self, kuri):
        staged = self.staged.get(kuri)
        return staged if staged is not None else self._real.get(kuri)

    def put(self, data: bytes, shared: bool = False) -> str:
        import blake3
        kuri = f"blake3://{blake3.blake3(bytes(data)).hexdigest()}"
        self.staged[kuri] = bytes(data)
        return kuri


def plan_book(book) -> dict:
    """What the backfill would do to one loaded book: the new root, its leaf total, and why not.

    Runs the same full `cascade` `TreeBook._recascade` runs, over the same leaf set and the same mounts,
    against a `DryStore` — so the root reported here is the root `--anchor` would produce, not an estimate.
    """
    from content import navigate
    from content.cascade import cascade

    if book.root_kuri is None:
        return {"skip": "empty book — nothing filed yet"}
    dry = DryStore(book.store)
    res = cascade(book._leaves.values(), dry, prev=None, mounts=book._mounts.values(),
                  shared=book.shared)
    # Report the number the CASCADE computed, read back out of the staged bytes — never a second,
    # parallel derivation of "how many leaves". Two derivations that must agree are two chances to
    # disagree, and the one that would be printed is the one nothing checked.
    total = navigate.read_folder(dry, res.root_kuri).get("leaf_count")
    unaccounted = sorted(p for p, m in book._mounts.items() if m.leaf_count is None)
    if total is None and not unaccounted:
        # unknown with every graft accounted means an owned folder went unaccounted, which the builder
        # cannot produce — so say so rather than printing "unknown" as though it were expected.
        return {"anomaly": "the root is unaccounted but no graft is — a folder was built without a count"}
    return {"before": book.root_kuri, "after": res.root_kuri, "moved": book.root_kuri != res.root_kuri,
            "leaves": total, "unaccounted_mounts": unaccounted, "folders": len(res.folder_kuris)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Backfill leaf_count into a book's folders (YIP-0028).")
    ap.add_argument("--book", action="append", default=[], metavar="UUID", required=True)
    ap.add_argument("--channel", action="append", default=[], type=int, metavar="N", required=True)
    ap.add_argument("--anchor", action="store_true",
                    help="re-cascade for real and ANCHOR the new root (a chain write); omit for a dry run")
    args = ap.parse_args(argv)
    if len(args.book) != len(args.channel):
        raise SystemExit(f"--book given {len(args.book)} times but --channel {len(args.channel)}; "
                         f"pair them positionally")

    from substrateinterface import Keypair
    seed = os.environ.get("MNEM_OPERATOR_MNEMONIC")
    if not seed:
        raise SystemExit("set MNEM_OPERATOR_MNEMONIC — anchoring signs as the book's writer")
    signer = Keypair.create_from_mnemonic(seed)

    # THE RELAY PATH, because a tenant's chain RPC is usually not dialable from where this is run.
    #
    # This used `seed-whoami.build_stack_from_env`, which does `os.environ["MNEM_RPC"]` — so on the
    # deployment that most needs backfilling it died before reading a single folder. mnembyte's node
    # listens on `ws://10.0.0.3:9944`: VPC-internal, no public RPC, only the keyless chain-relay. Every
    # other ops/ script that touches a tenant already goes through `build_stacks`, which prefers
    # MNEM_RELAY_URL when it is set and falls back to dialing MNEM_RPC when it is not — the same builder
    # `ops/kilai.py` uses to push. Backfill was the one that reached past it.
    #
    # `shallow=True` matters here rather than being a default worth copying: it wires the local store as a
    # caching proxy over origin's, so the walk pulls only the folders it actually reads instead of
    # replicating the book to compute a number.
    from bootstrap.kilai import build_stacks

    dep_dir = os.environ.get("MNEM_BACKFILL_DEP_DIR") or tempfile.mkdtemp(prefix="backfill-leaf-count-")
    first_book, first_channel = args.book[0], args.channel[0]
    stack, _local, _key, _signer = build_stacks(dep_dir, first_book, int(first_channel),
                                                shallow=True, signer=signer)

    rc = 0
    for book_uuid, channel_id in zip(args.book, args.channel):
        print(f"\n=== {book_uuid} (channel {channel_id}) ===")
        book = stack._book(book_uuid, channel_id)
        plan = plan_book(book)
        if "skip" in plan:
            print(f"  skipped: {plan['skip']}")
            continue
        if "anomaly" in plan:
            print(f"  REFUSING: {plan['anomaly']}")
            rc = 1
            continue
        print(f"  leaves        {plan['leaves'] if plan['leaves'] is not None else 'UNKNOWN'}")
        print(f"  folders       {plan['folders']}")
        print(f"  root          {plan['before']}")
        print(f"             -> {plan['after']}" if plan["moved"] else "             (unchanged)")
        if plan["unaccounted_mounts"]:
            # the actionable diagnostic: the root stays UNKNOWN until these grafts are re-mounted from a
            # store that can read them, because a mount's count is only obtainable where its bytes are.
            print(f"  UNCOUNTED GRAFTS — the root will read unknown until these are re-mounted from a "
                  f"store that can reach them:")
            for p in plan["unaccounted_mounts"]:
                print(f"    {p}")
        if not args.anchor:
            print("  DRY RUN — nothing written. Re-run with --anchor to perform it.")
            continue
        if not plan["moved"]:
            print("  already backfilled — no anchor needed")
            continue
        from datetime import datetime, timezone
        book._recascade()
        res = stack.anchor_book(book_uuid, channel_id, signer=signer,
                               committed_at=datetime.now(timezone.utc).isoformat(),
                               summary={"title": "backfill leaf_count (YIP-0028)",
                                        "body": "one full re-cascade so every folder states its subtree "
                                                "leaf total; no leaf content changed."})
        landed = getattr(res, "landed", None)
        print(f"  anchored: landed={landed} root={book.root_kuri}")
        if landed is False:
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
