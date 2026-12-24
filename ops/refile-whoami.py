#!/usr/bin/env python3
"""Re-file an operator's `/whoami.yobj` (SEALED) into a principal book VIA KILAI — no node, no GCP.

The node-less twin of `ops/file-whoami.py`. Where `file-whoami.py` is the custodian's at-seat-time,
direct-`SubstrateInterface` path, THIS re-files a `/whoami.yobj` through kilai's remote-actant push:
content crosses over the media GATEWAY, the anchor over the keyless chain RELAY (`RelayMnembook`), and
the operator's chain key never leaves the machine. It retires the old "in-VPC re-file job" — the
custodian (or the operator) no longer needs a node inside the deployment VPC to correct a stale/PUBLIC
whoami.

It serves BOTH callers with the SAME flow (only the signer key + book key differ):
  * an OPERATOR re-filing their OWN principal book (signer = their mnemonic, key = their own book key);
  * a CUSTODIAN re-filing a book it is an ACTANT on — its own stale/PUBLIC whoami, or an operator's
    (e.g. agent-mei) — sealed (signer = the custodian mnemonic, book key from the custodian keyring).

FLOW
  build the whoami yObj (reuse `content.joinpackets.build_whoami`, same fields as file-whoami.py incl.
  relay_url/content_index/projects) -> strict-validate -> KilaiLocal SHALLOW-clone the target principal
  book over the relay+gateway origin (copies nothing) -> stage `/whoami.yobj` SEALED at the book-real
  path -> push_shallow (the O(commit) delta anchor over `RelayMnembook`). The leaf is stored as the same
  canonical-JSON-sealed bytes `file_record` would write, so the operator reads it back with their OWN
  book key exactly as from the direct-node path.

ENV (no MNEM_RPC required)
  MNEM_RELAY_URL          the keyless chain-relay (the node-less anchor path; +MNEM_RELAY_TOKEN if bearer)
  MNEM_CLOUD_STORE_REF    the media GATEWAY (https://media…, not gs://) — remote-actant content path
  MNEM_INDEX_URL          the index that mints per-object write/read authorizations for the gateway
  MNEM_OPERATOR_MNEMONIC  the SIGNER (the operator's OWN, or the custodian's when it re-files another book)
  the BOOK KEY            via MNEM_KEYRING_PATH (key_for(book)) or MNEM_CONTENT_KEY_HEX

  MNEM_RELAY_URL=… MNEM_CLOUD_STORE_REF=https://media.<domain> MNEM_INDEX_URL=https://index.<domain> \
  MNEM_OPERATOR_MNEMONIC=<signer> MNEM_KEYRING_PATH=… ops/refile-whoami.py \
      --book-uuid <principal book> --channel <n> --operator <their ss58> --enc-key <their X25519 hex> \
      --custodian <ss58> --custodian-request-book <uuid> --custodian-request-channel <n> \
      --custodian-principal-book <uuid> --index https://index.<domain> --media https://media.<domain> \
      --relay-url https://relay.<domain> --rpc wss://rpc.<domain> --genesis 0x… --name <deployment> \
      [--project <project_id>:<role,role> ...]  [--as <throwaway worktree dir>]
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from datetime import datetime, timezone

_OPS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))
sys.path.insert(0, _OPS)   # so `import kilai` resolves ops/kilai.py (the shared stack wiring)

WHOAMI_YTYPE = "/ytypes/whoami/"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_projects(specs):
    """--project owner:owner  or  --project loops:owner,editor → [{'project_id':'loops','roles':[...]}]
    (identical to file-whoami.py — the whoami content must be byte-for-byte the same on both re-file paths)."""
    out = []
    for spec in specs or []:
        spec, _, namespace = spec.partition("@")      # loops:owner@/team — the project's namespace (whoami 2.2.0)
        project_id, _, roles = spec.partition(":")
        out.append({"project_id": project_id, "roles": [r for r in roles.split(",") if r] or ["owner"],
                    **({"namespace": namespace} if namespace else {})})
    return out


def build_whoami_leaf(args) -> dict:
    """Build + strict-validate the whoami yObj (the SAME construction file-whoami.py uses). Returns the
    validated dict — `refile_via_kilai` seals its canonical JSON into `/whoami.yobj`."""
    from content.joinpackets import build_whoami
    from content.schema import validate_yobj

    whoami = build_whoami(
        args.operator, principal_book_uuid=args.book_uuid, principal_channel=args.channel,
        enc_public_hex=args.enc_key, custodian_address=args.custodian,
        custodian_index_url=args.index, custodian_principal_book=args.custodian_principal_book,
        custodian_request_book=args.custodian_request_book,
        custodian_request_channel=args.custodian_request_channel,
        deployment_name=args.name, genesis=args.genesis, rpc=args.rpc, media=args.media,
        content_index=args.index, relay_url=args.relay_url,
        projects=_parse_projects(args.project), updated_at=_now())
    # the single write-path gate every yObj passes before sealing (stamps ytype_version/ytype_uri).
    validate_yobj(whoami, strict=True, require_schema=True)
    return whoami


def refile_via_kilai(*, book_uuid: str, channel: int, whoami: dict, origin_stack, local_stack,
                     key: bytes, signer, dep_dir: str, now: str, project_path: str = None,
                     move_request_book: bool = False):
    """SHALLOW-clone the target book over the (relay+gateway) origin, stage `/whoami.yobj` SEALED at the
    book-real path, and push_shallow (the delta anchor over the stack's chain client — a `RelayMnembook`
    in the node-less path). Returns (KilaiLocal, PushResult).

    Stored bytes = `canonical_json(whoami)` SEALED with the book key — byte-identical to what
    `Databook.file_record` writes on the direct-node path, so a reader unseals the SAME whoami content.
    Shared verbatim by the operator-self and custodian re-file callers: only `signer`/`key` differ."""
    from content.kilai import KilaiLocal
    from content.tree import canonical_json

    kl = KilaiLocal.clone(origin_book_uuid=book_uuid, origin_channel_id=channel,
                          origin_stack=origin_stack, local_stack=local_stack, key=key,
                          project_path=project_path or os.path.join(dep_dir, "clone-project.json"),
                          signer=signer, shallow=True)
    if not move_request_book:
        from physical.request_books import whoami_move_refusal
        root = kl.root_kuri
        why = whoami_move_refusal(origin_stack.book_store(book_uuid), root,
                                  lambda: kl.read_shallow("/whoami.yobj", root=root), whoami)
        if why:
            raise SystemExit(f"refused: {why}. Nothing was written (--move-request-book if that is what you mean)")
    kl.stage("/whoami.yobj", canonical_json(whoami).encode(), recorded_at=now, ytype=WHOAMI_YTYPE)
    res = kl.push_shallow(signer=signer, committed_at=now)
    return kl, res


def build_stacks_from_env(dep_dir: str, book_uuid: str, channel: int):
    """The (origin, local, key, signer) tuple for the SHALLOW remote-actant worktree — delegated to
    `bootstrap.kilai.build_stacks` so the relay/gateway/keyring wiring (and the no-node isolation invariant:
    MNEM_RELAY_URL set ⇒ NO `SubstrateInterface`) is shared with the kilai CLI, never re-implemented."""
    import kilai
    return kilai.build_stacks(dep_dir, book_uuid, channel, shallow=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Re-file an operator's whoami into a principal book via kilai "
                                             "(node-less: relay anchor + gateway content).")
    ap.add_argument("--book-uuid", required=True, help="the target principal book uuid")
    ap.add_argument("--channel", required=True, type=int, help="the principal-book channel")
    ap.add_argument("--operator", required=True, help="the operator's ss58 address (whose whoami this is)")
    ap.add_argument("--enc-key", required=True, help="the operator's X25519 enc_key hex")
    ap.add_argument("--custodian", required=True, help="the custodian's ss58 address")
    ap.add_argument("--custodian-request-book", required=True, help="the custodian's request book uuid")
    ap.add_argument("--custodian-request-channel", required=True, type=int)
    ap.add_argument("--custodian-principal-book", default="", help="the custodian's principal/inventory book uuid")
    ap.add_argument("--index", required=True, help="the deployment content index URL (serves the request book)")
    ap.add_argument("--media", required=True)
    ap.add_argument("--relay-url", default="", help="the PUBLIC keyless chain-relay stamped into "
                    "deployment.relay_url (usually == $MNEM_RELAY_URL)")
    ap.add_argument("--rpc", default="", help="the deployment RPC recorded in the whoami (may be private; "
                    "NOT dialed — the anchor rides the relay)")
    ap.add_argument("--genesis", required=True)
    ap.add_argument("--name", required=True, help="the deployment name")
    ap.add_argument("--project", "--app", dest="project", action="append",
                    help="a project the operator works on: <project_id>[:role,role][@/namespace] (repeatable)")
    ap.add_argument("--move-request-book", action="store_true",
                    help="allow this whoami to name another request book than the one on file (else refused)")
    ap.add_argument("--as", dest="dep_dir", default="",
                    help="the throwaway worktree dir (default: a fresh temp dir; nothing here is authoritative)")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    whoami = build_whoami_leaf(args)

    dep_dir = args.dep_dir or tempfile.mkdtemp(prefix="refile-whoami-")
    os.makedirs(dep_dir, exist_ok=True)
    origin_stack, local_stack, key, signer = build_stacks_from_env(dep_dir, args.book_uuid, args.channel)

    now = _now()
    _kl, res = refile_via_kilai(book_uuid=args.book_uuid, channel=args.channel, whoami=whoami,
                                origin_stack=origin_stack, local_stack=local_stack, key=key,
                                signer=signer, dep_dir=dep_dir, now=now, move_request_book=args.move_request_book)

    ok = res.kind in ("fast_forward", "up_to_date")
    print(f"re-filed /whoami.yobj (SEALED) into book {args.book_uuid} (channel {args.channel}) "
          f"via kilai over the relay: {res.kind}; origin root now {res.origin_root}")
    if not ok:
        print(f"push did not land cleanly ({res.kind}); conflicts={getattr(res, 'conflicts', None)}",
              file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
