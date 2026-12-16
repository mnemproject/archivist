#!/usr/bin/env python3
"""Re-file an actant's COPY of its directory record (`/actant.yobj`, SEALED) into its own principal book, via kilai.

The seat files the copy at step 6d (`custodian_toolbox.tools.onboarding.file_actant_copy`). After that, the
directory's record changes by `ops/directory.py register` (a confirmed email, a project's environment, a role,
a retirement), and the copy in the principal book falls behind. The directory's agent seat cannot fix that:
it holds the directory key and NO key to anyone's principal book. So the CUSTODIAN re-files the copy, through
the same node-less lane `ops/refile-whoami.py` uses for the whoami beside it:

  shallow-clone the record's principal book over the (relay + gateway) origin -> stage `/actant.yobj` SEALED
  -> push_shallow (the O(commit) delta anchor). The signer and the book key come from env, as for
  refile-whoami: the custodian's mnemonic and a keyring holding that principal book's key.

THE TARGET IS THE RECORD'S OWN `principal_book`, never a flag (`content.directory_actant.principal_copy`), so
one actant's record cannot be filed into another's book. `--expect-address` cross-checks whose it is.
`--dry-run` stages and reports without pushing. A push is a chain write signed by the custodian: run it on the
custodian's word.

    ops/directory.py --deployment <d> --identity <agent seat> actant --address <ss58> > actant.json
    MNEM_RELAY_URL=… MNEM_CLOUD_STORE_REF=https://media.<domain> MNEM_INDEX_URL=https://index.<domain> \\
    MNEM_OPERATOR_MNEMONIC=<custodian signer> MNEM_KEYRING_PATH=<custodian keyring> \\
        ops/refile-actant.py --record actant.json --expect-address <ss58> [--dry-run] [--as <worktree dir>]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

_OPS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))
sys.path.insert(0, _OPS)   # so `import kilai` resolves ops/kilai.py (the shared stack wiring)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_record(source: str, *, expect_address=None) -> tuple:
    """`(record, principal_book_uuid, channel)` from a JSON file (`-` = stdin): checked as an actant copy
    (`principal_copy`) and strict-validated against the bundled `actant` type, the gate every yObj passes
    before it is sealed. `ops/directory.py … actant` prints exactly this shape."""
    from content import directory_actant as da
    from content.schema import validate_yobj

    raw = sys.stdin.read() if source == "-" else open(source, encoding="utf-8").read()
    try:
        record = json.loads(raw)
    except ValueError as e:
        raise ValueError(f"the record is not JSON ({e})") from None
    record, book_uuid, channel = da.principal_copy(record, expect_address=expect_address)
    validate_yobj(record, strict=True, require_schema=True, load=actant_1x_resolver())
    return record, book_uuid, channel


def actant_1x_resolver():
    """The copy is the directory's actant 1.x record; the global `/ytypes/actant/` is 2.0.0 since YIP-0034 (a
    pointer, a different shape). Resolve `actant` to the directory's own 1.x type (`ACTANT_LOCAL_TYPE`, the
    doc filed beside the copy at `/.ytypes/actant.ytype`), everything else from the bundle."""
    from content import directory_actant as da
    from content.schema import _load, ytype_name

    def load(name: str) -> dict:
        n = ytype_name(name)
        return da.ACTANT_LOCAL_TYPE if n == "actant" else _load(n)
    return load


def refile_via_kilai(*, book_uuid: str, channel: int, record: dict, origin_stack, local_stack, key: bytes,
                     signer, dep_dir: str, now: str, push: bool = True, project_path: str = None):
    """SHALLOW-clone the principal book, stage `/actant.yobj` SEALED (with its 1.x type at `/.ytypes/actant.ytype`), and (unless `push=False`) push_shallow.
    Returns (KilaiLocal, PushResult or None). The stored bytes are `canonical_json(record)` sealed with the book
    key, which is what `Databook.file_record` writes at the seat, so the seat reads the same record either way."""
    from content import directory_actant as da
    from content.kilai import KilaiLocal
    from content.tree import canonical_json

    kl = KilaiLocal.clone(origin_book_uuid=book_uuid, origin_channel_id=channel,
                          origin_stack=origin_stack, local_stack=local_stack, key=key,
                          project_path=project_path or os.path.join(dep_dir, "clone-project.json"),
                          signer=signer, shallow=True)
    from content.book_local_types import local_type_path

    # the 1.x actant type rides with the copy, as at the seat (`file_actant_copy`), so the book resolves it
    kl.stage(local_type_path("actant"), json.dumps(da.ACTANT_LOCAL_TYPE).encode("utf-8"), recorded_at=now,
             ytype=da.YTYPE_LEAF_YTYPE)
    kl.stage(da.PRINCIPAL_COPY_PATH, canonical_json(record).encode(), recorded_at=now, ytype=da.ACTANT_YTYPE,
             load=actant_1x_resolver())
    if not push:
        return kl, None
    return kl, kl.push_shallow(signer=signer, committed_at=now,
                               message=f"actant: the directory's record for {record['address'][:8]}…")


def build_stacks_from_env(dep_dir: str, book_uuid: str, channel: int):
    """(origin, local, key, signer) for the shallow remote-actant worktree — `bootstrap.kilai.build_stacks`,
    shared with refile-whoami and the kilai CLI, never re-implemented."""
    import kilai
    return kilai.build_stacks(dep_dir, book_uuid, channel, shallow=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Re-file an actant's /actant.yobj copy into its own principal book "
                                             "via kilai (node-less: relay anchor + gateway content).")
    ap.add_argument("--record", required=True, help="the actant record JSON (ops/directory.py … actant), or - for stdin")
    ap.add_argument("--expect-address", required=True,
                    help="the ss58 whose record this must be — refused otherwise (a check against filing the "
                         "wrong person's record, so it is not optional)")
    ap.add_argument("--dry-run", action="store_true", help="clone and stage, push nothing")
    ap.add_argument("--as", dest="dep_dir", default="",
                    help="the throwaway worktree dir (default: a fresh temp dir; nothing here is authoritative)")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        record, book_uuid, channel = load_record(args.record, expect_address=args.expect_address)
    except (OSError, ValueError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2

    dep_dir = args.dep_dir or tempfile.mkdtemp(prefix="refile-actant-")
    os.makedirs(dep_dir, exist_ok=True)
    origin_stack, local_stack, key, signer = build_stacks_from_env(dep_dir, book_uuid, channel)
    _kl, res = refile_via_kilai(book_uuid=book_uuid, channel=channel, record=record, origin_stack=origin_stack,
                                local_stack=local_stack, key=key, signer=signer, dep_dir=dep_dir, now=_now(),
                                push=not args.dry_run)
    where = f"/actant.yobj (SEALED) for {record['address']} in principal book {book_uuid} (channel {channel})"
    if res is None:
        print(f"dry run: staged {where}; nothing pushed")
        return 0
    ok = res.kind in ("fast_forward", "up_to_date")
    print(f"re-filed {where} via kilai: {res.kind}; origin root now {res.origin_root}")
    if not ok:
        print(f"push did not land cleanly ({res.kind}); conflicts={getattr(res, 'conflicts', None)}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
