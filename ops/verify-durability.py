#!/usr/bin/env python3
"""Durability audit (+ repair) — the safety net for the recurring ORPHAN: a channel whose root is
anchored on the shared chain while its content lives only in a LOCAL store, never mirrored to the
durable store-of-record (GCS). Run it as a scheduled audit (the content-durability twin of the
footprint reconcile) so an orphan is CAUGHT early — not at a re-provision (the ch9 incident).

  # AUDIT every channel in the registry against the durable (GCS) store:
  ops/verify-durability.py audit
  # AUDIT one channel:
  ops/verify-durability.py audit --channel 9 --book e4104f18-…
  # REPAIR an orphan — run ON THE NODE THAT HOLDS THE BLOBS (e.g. archive-1), pointing --source at its
  # local store; mirrors the missing blobs into the durable store:
  ops/verify-durability.py repair --channel 9 --book e4104f18-… --source /opt/mnem-content/store

Env (durable store = GCS): MNEM_RPC, MNEM_CLOUD_STORE_REF, GOOGLE_CLOUD_PROJECT. Read-only for `audit`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "physical", "mnembook", "bootstrap", "index"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))


def _durable_store_for(cloud_ref: str):
    """A factory book_uuid -> the DURABLE ContentStore (GCS, namespaced per book), mirroring build_stack."""
    from content.cloud_store import CloudObjectStoreBackend, GcsObjectStoreClient
    from content.store import ContentStore
    # cloud_ref = gs://bucket[/prefix]
    rest = cloud_ref[len("gs://"):]
    bucket, _, prefix = rest.partition("/")
    prefix = (prefix + "/") if prefix and not prefix.endswith("/") else prefix
    client = GcsObjectStoreClient(bucket)
    return lambda book_uuid: ContentStore(CloudObjectStoreBackend(client, prefix=f"{prefix}{book_uuid}/"))


def _local_store_for(source_dir: str):
    from content.store import ContentStore, LocalDirBackend
    return lambda book_uuid: ContentStore(LocalDirBackend(os.path.join(source_dir, book_uuid)))


def _channels(args):
    """(channel_id, book_uuid) pairs — from --channel/--book, else every book in AUTOAPPROVER_REGISTRY /
    the deployment registry.json."""
    if args.channel is not None:
        return [(args.channel, args.book)]
    reg_path = os.environ.get("MNEM_REGISTRY") or os.path.join(os.path.expanduser(
        os.environ.get("DEP", ".")), "registry.json")
    with open(reg_path, encoding="utf-8") as f:
        reg = json.load(f)
    return [(b["channel"], b["uuid"]) for b in reg.get("books", {}).values()
            if isinstance(b, dict) and "channel" in b and "uuid" in b]


def main(argv=None) -> int:  # pragma: no cover — live wiring (the physical fns are unit-tested)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("audit", "repair"):
        sp = sub.add_parser(name)
        sp.add_argument("--channel", type=int)
        sp.add_argument("--book")
        if name == "repair":
            sp.add_argument("--source", required=True, help="the node-local store dir holding the blobs")
    a = ap.parse_args(argv)

    from substrateinterface import SubstrateInterface
    from mnembook.client import MnembookClient
    from physical.durability import audit_book_durability, audit_deployment, repair_book_durability

    mn = MnembookClient(SubstrateInterface(url=os.environ["MNEM_RPC"]))
    durable_for = _durable_store_for(os.environ["MNEM_CLOUD_STORE_REF"])

    if a.cmd == "audit":
        rows = audit_deployment(mn, durable_for, _channels(a))
        orphans = [r for r in rows if not r["complete"]]
        for r in rows:
            flag = "OK   " if r["complete"] else "ORPHAN"
            print(f"  [{flag}] ch{r['channel_id']} {r['book_uuid']} — root {str(r['root'])[:20]}… "
                  f"total={r['total']} missing={len(r['missing'])}")
        print(f"\n{len(orphans)} orphan(s) of {len(rows)} channel(s). "
              f"{'Run repair on the node holding the blobs.' if orphans else 'All durable.'}")
        return 1 if orphans else 0

    # repair — mirror the missing closure from the local source store into the durable store
    (cid, book), = _channels(a)
    root = mn.channel_custodian_metadata(cid)
    src = _local_store_for(a.source)(book)
    copied = repair_book_durability(src, durable_for(book), root, home_book_uuid=book)
    after = audit_book_durability(src, durable_for(book), root, home_book_uuid=book)
    print(f"repaired ch{cid} {book}: copied {len(copied)} blob(s); "
          f"now {'DURABLE' if after['complete'] else 'STILL MISSING ' + str(len(after['missing']))}")
    return 0 if after["complete"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
