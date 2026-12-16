#!/usr/bin/env python3
"""Which identity mnem operator acts as on a deployment — show it, list the choices, or switch it.

    ops/identity.py show [<deployment>]                  # the active identity, its address, who set it, the file
    ops/identity.py list [<deployment>]                  # every identity there, the active one marked
    ops/identity.py use <deployment> <identity|address>  # make it the machine's active identity
    ops/identity.py local                                # regenerate <vault>/LOCAL.md (every deployment)
    ops/identity.py add-custodian <deployment> --address <ss58> --seed-secret <name> --secret-project <p> \
        --inventory-book <uuid> --inventory-channel <n> [--sudo-seed-secret <name> --sudo-address <ss58>] \
        [--store-ref <gs://…|https://…>] [--label custodian]   # record the deployment's CUSTODIAN (names only)

CUSTODIAN MODE. The deployment's custodian is one of the identities too (`kind: custodian`), holding NAMES only:
the Secret Manager secret its seed is in, the sudo seed's secret and address where sudo is a separate key, the
GCP project, and the inventory book. `use <deployment> <custodian>` turns custodian mode on: every operator
script then refuses (it needs an operator), and `ops/as-custodian.py -- <ops script>` runs custodian acts with
the seed read in process. `use <deployment> <operator>` turns it off.

THE FILE IS THE CHOICE. `<vault>/deployments/<deployment>/active-identity.json` holds
`{address, identity, set_by, set_at}`. Every vault-bound ops script binds to it when no `--identity` is passed
(`_vault_cli.bind`), and the Reading Room's identity switcher reads and writes the same file — so a switch made
in either place is the switch for both. `use` writes it (0600, `set_by: "mnem-operator"`); overwriting it by
hand is just as good, as long as `address` is the seat's full ss58. `--identity` on any one command still wins
for that command.

LOCAL.md (C11) is the machine's map for mnem operator: per deployment, each identity → its address and emails →
its projects (its cached actant record) and books. `use` regenerates it, and so does `local`; the Reading Room
regenerates it too, so a machine without the room has one. It is secret-free, 0600, and keeps its notes section.

NOTHING SECRET IS PRINTED. Names, addresses, who set the choice and when, and paths — never a key, a mnemonic
or a token. Exit 2 when the choice names no seat this vault can act as (the same refusal every bound script
would give), so a script can check `show` before it acts.
"""
from __future__ import annotations

import argparse
import os
import sys

_OPS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _OPS)

import _vault_cli as vcli  # noqa: E402 — the ONE door into the operator vault (and its sys.path wiring)
from content import operator_vault as ov  # noqa: E402

SET_BY = "mnem-operator"


def _deployment(root: str, named) -> str:
    """The named deployment, or the vault's only one; refuses (exit 2) rather than pick between several."""
    deps = ov.list_deployments(root)
    if named:
        if named not in deps:
            vcli.refuse(f"no deployment {named!r} in the vault at {root} (have: {', '.join(deps) or 'none'})")
        return named
    if len(deps) == 1:
        return deps[0]
    vcli.refuse(f"the vault at {root} holds {len(deps)} deployments"
                + (f": {', '.join(deps)} — name one" if deps else " — join one first"))


def _address(root: str, deployment: str, name: str) -> str:
    return str((ov.read_identity_safe(root, deployment, name) or {}).get("ss58") or "")


def cmd_show(root: str, deployment: str) -> int:
    path = ov.active_identity_path(root, deployment)
    try:
        rec = ov.read_active_identity(root, deployment)
    except ov.CorruptArtifact as e:
        vcli.refuse(f"the active-identity file is unreadable: {e}")
    if rec is None:
        idents = ov.list_identities(root, deployment, include_retired=False, kind=ov.OPERATOR)
        print(f"deployment: {deployment}")
        print(f"active identity: none chosen ({path} does not exist)")
        if len(idents) == 1:
            print(f"mnem operator acts as the only active identity here: {idents[0]} "
                  f"({_address(root, deployment, idents[0])})")
        elif idents:
            print(f"{len(idents)} identities here, so a command without --identity refuses — choose one with "
                  f"`ops/identity.py use {deployment} <identity>`")
        return 0
    try:
        ctx = ov.choose(root, deployment, None, follow_active=True)
        kind = ov.identity_kind(ctx.identity_json)     # a record no seat can be refuses here, never shown as one
    except ov.ActiveIdentityRefused as e:
        print(f"deployment: {deployment}")
        print(f"active address: {rec.get('address')}  (set by {rec.get('set_by') or 'unknown'}"
              f"{', ' + str(rec['set_at']) if rec.get('set_at') else ''})")
        print(f"file: {path}")
        vcli.refuse(str(e))
    except ov.VaultError as e:                       # unreadable JSON, or a record no seat can be
        vcli.refuse(f"the vault is unreadable: {e}")
    print(f"deployment: {deployment}")
    print(f"active identity: {ctx.identity}")
    print(f"address: {ctx.ss58}")
    if kind == ov.CUSTODIAN:
        print("custodian mode: ON — operator scripts refuse; run custodian acts with ops/as-custodian.py")
    named = rec.get("identity")
    if named and named != ctx.identity:
        print(f"  (the file calls it {named!r}; the address is what decides)")
    print(f"set by: {rec.get('set_by') or 'unknown'}" + (f" at {rec['set_at']}" if rec.get("set_at") else ""))
    print(f"file: {path}")
    return 0


def cmd_list(root: str, deployment: str) -> int:
    try:
        rec = ov.read_active_identity(root, deployment)
    except ov.CorruptArtifact as e:
        vcli.refuse(f"the active-identity file is unreadable: {e}")
    active = str((rec or {}).get("address") or "")
    names = ov.list_identities(root, deployment)
    if not names:
        print(f"{deployment}: no identities")
        return 0
    for n in names:
        ident = ov.read_identity_safe(root, deployment, n) or {}
        ss58 = str(ident.get("ss58") or "")
        mark = "*" if active and ss58 == active else " "
        status = "" if ov.is_active(ident) else f"  [{ident.get('status')}]"
        kind = "  [custodian]" if ov._kind_safe(ident) == ov.CUSTODIAN else ""
        print(f"{mark} {n}  {ss58 or '(no address recorded)'}{kind}{status}")
    if active and not any(_address(root, deployment, n) == active for n in names):
        print(f"! the active-identity file names {active}, which no identity here records — "
              f"{ov.active_identity_path(root, deployment)}")
    return 0


def cmd_use(root: str, deployment: str, who: str) -> int:
    try:
        rec = ov.write_active_identity(root, deployment, who, set_by=SET_BY)
    except ov.AmbiguousChoice as e:
        vcli.refuse(f"{e}\n  — name it more exactly (its full dir name or ss58)")
    except ov.VaultError as e:
        vcli.refuse(str(e))
    print(f"{deployment}: mnem operator now acts as {rec['identity']} ({rec['address']})")
    if ov._kind_safe(ov.read_identity_safe(root, deployment, rec["identity"])) == ov.CUSTODIAN:
        print("custodian mode: ON — operator scripts now refuse; run custodian acts with ops/as-custodian.py, "
              f"and switch back with `ops/identity.py use {deployment} <operator identity>`")
    print(f"file: {ov.active_identity_path(root, deployment)}")
    local = ov.refresh_local_md(root)
    if local:
        print(f"map: {local}")
    else:
        print(f"warning: {ov.LOCAL_MD} could not be regenerated — it may still name the previous identity; run "
              f"`ops/identity.py local` to see why", file=sys.stderr)
    return 0


def cmd_local(root: str) -> int:
    if not os.path.isdir(os.path.join(root, "deployments")):
        vcli.refuse(f"no operator vault at {root} (no deployments/ folder) — nothing to map")
    try:
        path = ov.write_local_md(root)
    except Exception as e:  # noqa: BLE001 — said in one sentence, never a traceback
        vcli.refuse(f"{ov.LOCAL_MD} was not written: {type(e).__name__}: {e}")
    print(f"map: {path}")
    return 0


def cmd_add_custodian(root: str, deployment: str, args) -> int:
    """Record (or update) the deployment's custodian identity. Writes NAMES and coordinates only."""
    try:
        block = ov.build_custodian_block(
            seed_secret=args.seed_secret, secret_project=args.secret_project, inventory_book=args.inventory_book,
            inventory_channel=args.inventory_channel, sudo_seed_secret=args.sudo_seed_secret,
            sudo_address=args.sudo_address, store_ref=args.store_ref, shared_index_url=args.shared_index_url)
        name = ov.init_custodian_identity(root, deployment, label=args.label, ss58=args.address, block=block)
    except ov.VaultError as e:
        vcli.refuse(str(e))
    print(f"{deployment}: the custodian is recorded as {name} ({args.address})")
    print(f"  seed: secret {block['seed_secret']} in {block['secret_project']} (read at run time, never stored)")
    if block.get("sudo_seed_secret"):
        print(f"  sudo: secret {block['sudo_seed_secret']} ({block['sudo_address']}), only with as-custodian --sudo")
    print(f"  inventory: {block['inventory']['book_uuid']} ch {block['inventory']['channel']}")
    keyring = ov.keyring_path(root, deployment, name)
    if not os.path.exists(keyring):
        print(f"  keyring: none yet — place the custodian's keyring at {keyring} (0600) before custodian acts")
    print(f"switch to it with `ops/identity.py use {deployment} {name}`")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Show or switch the identity mnem operator acts as on a deployment.")
    vault_help = f"the operator vault root (default ${ov.VAULT_ENV} or {ov.DEFAULT_VAULT})"
    ap.add_argument("--vault", default=None, metavar="PATH", help=vault_help)
    # also accepted after the subcommand; SUPPRESS so a subcommand without it keeps the top-level value
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--vault", default=argparse.SUPPRESS, metavar="PATH", help=vault_help)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show", parents=[common], help="the active identity, its address, who set it, and the file")
    s.add_argument("deployment", nargs="?")
    s = sub.add_parser("list", parents=[common], help="every identity on the deployment, the active one marked *")
    s.add_argument("deployment", nargs="?")
    s = sub.add_parser("use", parents=[common], help="make an identity the machine's active identity on a deployment")
    s.add_argument("deployment")
    s.add_argument("identity", help="dir name, label, full ss58 or address prefix")
    sub.add_parser("local", parents=[common], help="regenerate LOCAL.md: identities → addresses, emails, projects, "
                                                   "books (no secret)")
    c = sub.add_parser("add-custodian", parents=[common], help="record the deployment's custodian identity (names only)")
    c.add_argument("deployment")
    c.add_argument("--address", required=True, help="the custodian's ss58 address")
    c.add_argument("--label", default="custodian")
    c.add_argument("--seed-secret", required=True, help="the Secret Manager NAME of the custodian's seed")
    c.add_argument("--secret-project", required=True, help="the GCP project holding the secrets")
    c.add_argument("--inventory-book", required=True, help="the inventory book's uuid")
    c.add_argument("--inventory-channel", required=True, type=int)
    c.add_argument("--sudo-seed-secret", default=None, help="the Secret Manager NAME of the chain's sudo seed")
    c.add_argument("--sudo-address", default=None, help="the sudo key's ss58 (required with --sudo-seed-secret)")
    c.add_argument("--store-ref", default=None, help="gs:// bucket or https:// media gateway (default: deployment media)")
    c.add_argument("--shared-index-url", default=None,
                   help="the shared index for the write-through push (default: none, no push)")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    root = vcli.resolve_root(args)
    if args.cmd == "local":
        return cmd_local(root)
    if args.cmd == "add-custodian":
        return cmd_add_custodian(root, args.deployment, args)
    deployment = _deployment(root, args.deployment)
    if args.cmd == "show":
        return cmd_show(root, deployment)
    if args.cmd == "list":
        return cmd_list(root, deployment)
    return cmd_use(root, deployment, args.identity)


if __name__ == "__main__":
    raise SystemExit(main())
