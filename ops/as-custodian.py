#!/usr/bin/env python3
"""Run a custodian ops script AS the deployment's custodian identity — custodian mode
(docs/one-identity-tree-build-plan.md C1).

    ops/as-custodian.py [--deployment D] [--identity I] [--sudo] -- <ops script> [args…]

    ops/as-custodian.py --deployment mummai -- ops/propagate-custodian-config.py --dry-run
    ops/as-custodian.py --deployment mummai -- ops/seed-whoami.py --operator <ss58>

It binds the CUSTODIAN identity — the one named, or the deployment's active identity when custodian mode is on
(`ops/identity.py use <deployment> <custodian>`) — and runs the script with the environment it expects
(`_vault_cli.custodian_env`): the custodian seed read from Secret Manager IN PROCESS (the identity records only
the secret's name), the RPC, the identity's own keyring, the inventory book, a per-identity index db. Before the
script starts, the seed must derive to the custodian's address, so a secret name that points at the wrong key is
refused, not signed with.

`--sudo` resolves the chain's SUDO seed instead, where the deployment keeps sudo apart (scribe adds, balance
grants); it is never chosen by default.

ONLY CUSTODIAN SCRIPTS RUN HERE (`CUSTODIAN_SCRIPTS`). An operator script launched with the custodian's env would
sign with the custodian's seed while naming an operator, so the list is closed. Every child also carries the
`MNEM_CUSTODIAN_RUN` marker, which every operator bind refuses.

The seed exists only in this process and the child's environment: never on a command line, in a file, or in
any output. This wrapper re-runs itself under this checkout's `services/index/.venv` (which carries
substrate-interface) BEFORE any secret is read, and the child runs under that same interpreter, from this
checkout. An operator identity refuses: operator acts go through the operator tools.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

_OPS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_OPS)
sys.path.insert(0, _OPS)

_VENV = os.path.join(_REPO, "services", "index", ".venv")


def ensure_venv() -> None:
    """Be the venv interpreter before anything else happens: the seed check needs substrate-interface, and a
    bare python3 would only find that out after the secret was read."""
    try:
        import substrateinterface  # noqa: F401,PLC0415
        return
    except ImportError:
        pass
    py = os.path.join(_VENV, "bin", "python")
    if (os.path.exists(py) and os.path.realpath(sys.prefix) != os.path.realpath(_VENV)
            and not os.environ.get("MNEM_AS_CUSTODIAN_REEXEC")):
        os.environ["MNEM_AS_CUSTODIAN_REEXEC"] = "1"
        os.execv(py, [py, os.path.abspath(__file__), *sys.argv[1:]])
    # refused HERE, without the vault door: `_vault_cli` aliases mnem_core, which a bare interpreter lacks too,
    # so importing it first ended in a traceback instead of this refusal
    print(f"as-custodian needs substrate-interface: run it with {py} (ops/setup.sh builds it)", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    ensure_venv()           # before the vault imports below: they need this venv's packages too

import _vault_cli as vcli  # noqa: E402 — the ONE door into the operator vault
from content import operator_vault as ov  # noqa: E402

#: The custodian-side ops scripts — each one's own docstring says it is the CUSTODIAN side. Closed on purpose.
CUSTODIAN_SCRIPTS = ("seed-whoami.py", "propagate-custodian-config.py", "file-principal.py", "file-whoami.py",
                     "assign-app-role.py", "rotate-operator.py", "backfill-operator-seats.py",
                     "service-spec.py", "refile-orphans.py")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sudo", action="store_true", help="resolve the chain's SUDO seed instead of the custodian's")
    vcli.add_vault_args(ap)
    ap.add_argument("command", nargs=argparse.REMAINDER, help="-- <ops script> [args…]")
    return ap


def main(argv=None, *, run=subprocess.call, secret_reader=None) -> int:
    args = build_parser().parse_args(argv)
    cmd = list(args.command)
    if cmd[:1] == ["--"]:
        cmd = cmd[1:]
    if not cmd:
        vcli.refuse("nothing to run: ops/as-custodian.py [--deployment D] -- <ops script> [args…]")
    script = os.path.realpath(os.path.join(_REPO, cmd[0]) if not os.path.isabs(cmd[0]) else cmd[0])  # ship-closure: optional (the script the operator names, refused unless it is in CUSTODIAN_SCRIPTS)
    allowed = {os.path.realpath(os.path.join(_OPS, n)) for n in CUSTODIAN_SCRIPTS}
    if script not in allowed or not os.path.isfile(script):
        vcli.refuse(f"{cmd[0]} is not a custodian script. as-custodian runs only: {', '.join(CUSTODIAN_SCRIPTS)} "
                    f"(an operator script with the custodian's env would sign as the custodian)")
    ctx = vcli.bind(args, kind=ov.CUSTODIAN)
    env = vcli.custodian_env(ctx, dict(os.environ), sudo=args.sudo, secret_reader=secret_reader)
    block = ov.custodian_block(ctx.identity_json)
    print(f"{vcli.describe(ctx)} — as the {'SUDO key' if args.sudo else 'custodian'} "
          f"(seed from {block['sudo_seed_secret' if args.sudo else 'seed_secret']}, verified against the address)",
          file=sys.stderr)
    return run([sys.executable, script, *cmd[1:]], env=env, cwd=_REPO)


if __name__ == "__main__":
    raise SystemExit(main())
