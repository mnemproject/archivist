#!/usr/bin/env python3
"""Find what orphaned content blobs are, so they can be RE-FILED into a channel — the CUSTODIAN side.

An orphan is a content blob in the store under a folder that is no channel's book (e.g. mummai's
`inventory/blake3/…`, written 2026-09-04 before books were keyed by uuid). The tap copies channel roots only,
so an orphan that matters must be re-filed into a channel (the operator, 2026-11-16).

Run it AS the custodian (the seed and keyring stay inside the process; nothing secret is printed):

    ops/as-custodian.py --deployment mummai -- ops/refile-orphans.py --folder inventory

It is READ-ONLY. For each blob under `<store>/<folder>/blake3/…` it checks the hash, then tries every key in the
custodian's keyring against every channel's seal context (`mnembook:<n>`, n = 1..TotalChannels) and reports which
book key and channel open it, and — for a yObj — its type, name and label. Never the contents.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))

from content.crypto import DecryptionError, unseal  # noqa: E402
from content.keyring import KeyRing  # noqa: E402
from content.store import blake3_kuri  # noqa: E402

_BLOB = re.compile(r"blake3/([0-9a-f]{2})/([0-9a-f]{2})/([0-9a-f]{64})$")


def _store_objects(store_ref: str, folder: str):
    """(key, bytes) of every content blob under `<store>/<folder>/` (gs:// or a local dir)."""
    if store_ref.startswith("gs://"):
        from google.cloud import storage  # noqa: PLC0415
        bucket, _, prefix = store_ref[len("gs://"):].partition("/")
        prefix = (prefix.rstrip("/") + "/") if prefix else ""
        for b in storage.Client().list_blobs(bucket, prefix=f"{prefix}{folder}/"):
            if _BLOB.search(b.name):
                yield b.name, b.download_as_bytes()
        return
    base = os.path.join(store_ref, folder)
    for d, _, fs in os.walk(base):
        for f in fs:
            p = os.path.join(d, f)
            if _BLOB.search(p.replace(os.sep, "/")):
                with open(p, "rb") as fh:
                    yield p, fh.read()


def candidate_keys(ring: KeyRing) -> list:
    """(label, key) for every key the custodian holds: each book's, then the default."""
    out = [(b, ring.key_for(b)) for b in ring.book_uuids()]
    if getattr(ring, "_default", None):
        out.append(("default", ring._default))
    seen, uniq = set(), []
    for label, k in out:
        if k not in seen:
            seen.add(k)
            uniq.append((label, k))
    return uniq


def identify(data: bytes, keys: list, channels) -> dict:
    """Which key + channel context opens `data`, and what it is. Plaintext is inspected, never returned."""
    for label, k in keys:
        for ch in [*channels, 0, None]:                    # 0 / None: an early writer's context, or none
            try:
                ctx = b"" if ch is None else f"mnembook:{ch}".encode()
                plain = unseal(data, k, context=ctx)
            except DecryptionError:
                continue
            info = {"opened_by": label, "channel": ch, "bytes": len(plain)}
            try:
                y = json.loads(plain)
            except Exception:  # noqa: BLE001 — not a yObj: media or another blob
                info["kind"] = "binary"
                return info
            info["kind"] = "yobj" if isinstance(y, dict) else "json"
            if isinstance(y, dict):
                info.update({k: y[k] for k in ("ytype", "name", "label", "uuid") if k in y})
            return info
    try:                                                       # public (unsealed) after all?
        y = json.loads(data)
        return {"opened_by": "none (public)", "kind": "yobj" if isinstance(y, dict) else "json",
                **({k: y[k] for k in ("ytype", "name", "label") if isinstance(y, dict) and k in y})}
    except Exception:  # noqa: BLE001
        return {"opened_by": None, "kind": "unknown — no custodian key opens it"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--folder", required=True, help="the store folder that is no channel's book, e.g. inventory")
    ap.add_argument("--channels", type=int, help="highest channel id to try (default: the chain's TotalChannels)")
    a = ap.parse_args(argv)
    store = os.environ.get("MNEM_CLOUD_STORE_REF") or ""
    kpath = os.environ.get("MNEM_KEYRING_PATH") or ""
    if not store or not kpath:
        print("refused: run as the custodian (ops/as-custodian.py), which sets MNEM_CLOUD_STORE_REF and "
              "MNEM_KEYRING_PATH", file=sys.stderr)
        return 2
    n = a.channels
    if n is None:
        from physical import tapper as tp  # noqa: PLC0415
        n = int(tp.rpc_view(os.environ["MNEM_RPC"]).total_channels())
    keys = candidate_keys(KeyRing.load(kpath))
    print(f"trying {len(keys)} custodian key(s) × channels 1..{n} on {store}/{a.folder}/")
    found = 0
    for key, data in _store_objects(store, a.folder):
        found += 1
        h = _BLOB.search(key).group(3)
        ok = blake3_kuri(data) == f"blake3://{h}"
        info = identify(data, keys, range(1, n + 1))
        print(json.dumps({"blob": h[:16] + "…", "hash_ok": ok, **info}, default=str))
    if not found:
        print("no content blobs under that folder")
    return 0


if __name__ == "__main__":
    sys.exit(main())
