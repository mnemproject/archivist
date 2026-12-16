"""Run `ops/kilai.py` with the operator env filled FROM THE VAULT — the missing door.

`ops/kilai.py` predates the operator vault and reads raw env only, so acting as an operator meant
exporting a signing seed by hand into a shell. Every other ops script narrows through
`_vault_cli`; kilai is the one that does not, and it is the one that performs the most consequential
act in the system (the on-chain anchor that moves a book's root).

WHAT THIS FIXES, and why it is a security improvement rather than a convenience: the seed goes
VAULT -> memory -> the child's environment. It is never on a command line (where it would land in
shell history and `ps`), never printed, never written to a file, and never passed through an
intermediary that could log it. `describe()` prints WHICH seat was bound and nothing about the key,
so an operator can always see who they acted as — the property `_vault_cli.describe` exists for.

Usage — identical to kilai, plus the vault selectors:
    ops/kilai-as-operator.py [--deployment D] [--identity I] [--vault PATH] -- <kilai args...>

    ops/kilai-as-operator.py -- clone --origin-book <uuid> --origin-channel 17 --as ~/mnem-work/ch17-full
    ops/kilai-as-operator.py -- push --as ~/mnem-work/ch17-full --branch main

The vault's mapping puts an operator on the REMOTE-ACTANT path by construction
(`MNEM_CLOUD_STORE_REF` = the media gateway, `MNEM_RELAY_URL` = the keyless relay), so the anchor
goes through the relay's PREPARE path: the relay composes and reserves the nonce, the operator signs
the returned payload LOCALLY, the relay submits. No node, no bucket credentials.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

# THE TOOLCHAIN TREE IS THE CODE THAT RUNS — resolved BEFORE the imports, because that is what the
# imports come from. `ops/kilai.py` puts `services/*` on `sys.path` relative to its OWN location, so
# kilai ships whatever tree it is invoked from; a dirty tree silently ships unreviewed code into a book
# (see mnem-kilai: an archivist tree carrying concurrency work that had been WITHDRAWN in review was one
# anchor away from someone's book).
#
# The default is THIS checkout — the script lives in the archivist, so its own repo is the natural
# toolchain, and the cleanliness gate below then guards the tree you are actually running from. Point
# `--toolchain` (or $MNEM_TOOLCHAIN) elsewhere to drive a different checkout, which is what you want when
# your working tree is mid-change and you need a pristine one to push from.
_HERE = os.path.dirname(os.path.abspath(__file__))


def _toolchain_from_argv(argv):
    """`--toolchain X` and `--toolchain=X`, scanned before argparse exists.

    Both forms, because a flag that parses to NOTHING and then proceeds with a default is precisely how
    the wrong tree gets shipped — the failure this whole script exists to prevent. A trailing
    `--toolchain` with no value is an ERROR, not an ignored token."""
    for i, a in enumerate(argv):
        if a == "--toolchain":
            if i + 1 >= len(argv):
                raise SystemExit("--toolchain needs a value")
            return argv[i + 1]
        if a.startswith("--toolchain="):
            v = a.split("=", 1)[1]
            if not v:
                raise SystemExit("--toolchain needs a value")
            return v
    return ""


# PRECEDENCE: an explicit flag beats the environment, which beats the default. The reverse (env winning)
# means an exported variable silently overrides what the operator just typed.
_TOOLCHAIN = os.path.abspath(  # ship-closure: optional (the toolchain folder comes from a flag or MNEM_TOOLCHAIN, a checkout the operator names)
    _toolchain_from_argv(sys.argv[1:])
    or os.environ.get("MNEM_TOOLCHAIN")
    or os.path.dirname(_HERE))
for _p in (os.path.join(_TOOLCHAIN, "services", "content"), os.path.join(_TOOLCHAIN, "ops")):  # ship-closure: optional (the toolchain folder comes from a flag or MNEM_TOOLCHAIN, a checkout the operator names)
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

try:
    import _vault_cli as vc                                               # noqa: E402
    from content import operator_vault as ov                              # noqa: E402
except ImportError as _e:
    raise SystemExit(
        f"cannot import the vault layer from the toolchain at {_TOOLCHAIN} ({_e}).\n"
        f"Point --toolchain (or $MNEM_TOOLCHAIN) at a CLEAN checkout of the archivist repo, e.g.\n"
        f"  git worktree add ~/mnem-work/archivist-main origin/main --detach")


def main(argv=None) -> int:
    # `allow_abbrev=False` so argparse and the pre-scan above AGREE. With abbreviation on, `--toolch X`
    # satisfies argparse but not the scan, so the imports come from one tree while `--toolchain` reports
    # another — a disagreement between two parsers of the same argv, which is the shape that makes a
    # guard look like it ran.
    ap = argparse.ArgumentParser(add_help=True, allow_abbrev=False,
                                 description=__doc__.splitlines()[0])
    vc.add_vault_args(ap)
    ap.add_argument("--toolchain", default=_TOOLCHAIN,
                    help="a CLEAN archivist checkout supplying kilai + the vault layer "
                         "($MNEM_TOOLCHAIN, default: this checkout). Read before the imports, "
                         "so it is listed here for --help rather than parsed for effect.")
    ap.add_argument("--allow-dirty-toolchain", action="store_true",
                    help="skip the cleanliness gate on the toolchain checkout. Do not use for a real "
                         "push: kilai ships whatever tree it runs from.")
    ap.add_argument("--kilai", default=None, help="path to ops/kilai.py (default: the toolchain's)")
    ap.add_argument("--no-relay", action="store_true",
                    help="dial the chain over MNEM_RPC instead of the relay: drops MNEM_RELAY_URL "
                         "and MNEM_RELAY_TOKEN from the child env")
    ap.add_argument("rest", nargs=argparse.REMAINDER,
                    help="everything after `--` is passed to kilai verbatim")
    args = ap.parse_args(argv)

    rest = list(args.rest)
    if rest and rest[0] == "--":
        rest = rest[1:]
    if not rest:
        ap.error("nothing to run — put the kilai command after `--`")

    root = vc.vault_root_of(args) if hasattr(vc, "vault_root_of") else (
        os.path.abspath(args.vault) if getattr(args, "vault", None) else ov.vault_root())
    try:
        ctx = ov.choose(root, getattr(args, "deployment", None), getattr(args, "identity", None),
                        follow_active=True,        # no --identity: the machine's active identity decides
                        kind=ov.OPERATOR)          # custodian mode on: refuse, never push as the custodian
    except Exception as e:                                                # noqa: BLE001
        # The vault's own refusals are already written for a human (AmbiguousChoice carries the options).
        print(f"vault: {e}", file=sys.stderr)
        return 2

    print(vc.describe(ctx), file=sys.stderr)          # WHICH seat — never the key
    env = vc.env_from_context(ctx, os.environ)

    # **THE CHAIN DOOR IS THE OPERATOR'S TO CHOOSE, AND UNTIL NOW IT WAS THE VAULT'S.**
    # `build_stacks` decides by presence alone — `use_relay = bool(MNEM_RELAY_URL)` — and
    # `env_from_context` fills that variable from the deployment record every time, so an operator
    # who wanted the public RPC had no way to say so through this script. The only route left was
    # exporting the seed into a shell by hand, which is the exact thing this script exists to stop:
    # a security improvement that quietly pushed people back to the insecure path whenever the
    # relay was the wrong door.
    #
    # It is the wrong door for the OAR code book (operator direction, 2026-09-18 and again
    # 2026-09-20: *"relay is not the way"*; the vault's relay token for that tenant is stale and
    # answers 401), and a source push is the most consequential anchor in the system.
    #
    # DROPPED RATHER THAN BLANKED: `bool("")` is False, so an empty value would also work — and
    # `env_from_context` only fills a key that is falsy, so it would refill the blank and the flag
    # would do nothing. Removing the key is the only spelling that survives that.
    if args.no_relay:
        env.pop("MNEM_RELAY_URL", None)
        env.pop("MNEM_RELAY_TOKEN", None)
        if not env.get("MNEM_RPC"):
            print("--no-relay needs MNEM_RPC set to a node to dial (e.g. wss://rpc.mummai.net); "
                  "without either door `build_stacks` refuses.", file=sys.stderr)
            return 2

    have = [k for k in ("MNEM_OPERATOR_MNEMONIC", "MNEM_KEYRING_PATH", "MNEM_CLOUD_STORE_REF",
                        "MNEM_INDEX_URL", "MNEM_RELAY_URL", "MNEM_RPC") if env.get(k)]
    # names only — a present/absent report is what an operator needs to debug a wiring problem, and it
    # is all they need. Printing a value here would defeat the entire point of this script.
    print(f"# env filled from the vault: {', '.join(have) or '(nothing — the vault had no wiring)'}",
          file=sys.stderr)

    kilai = args.kilai or os.path.join(_TOOLCHAIN, "ops", "kilai.py")  # ship-closure: optional (the toolchain folder comes from a flag or MNEM_TOOLCHAIN, a checkout the operator names)
    if not os.path.exists(kilai):
        print(f"no kilai at {kilai} — is --toolchain pointing at an archivist checkout?", file=sys.stderr)
        return 2

    # THE CLEANLINESS GATE, on the tree that actually runs. Counts untracked too: a stray module in
    # `services/` is on `sys.path` exactly like a modified one.
    if not args.allow_dirty_toolchain:
        try:
            dirty = subprocess.run(["git", "-C", _TOOLCHAIN, "status", "--porcelain"],
                                   capture_output=True, text=True, check=True).stdout.split("\n")
            dirty = [d for d in dirty if d.strip()]
        except Exception as e:                                            # noqa: BLE001
            # FAIL LOUD, NOT OPEN. A guard that cannot run has not passed — it has not run, and the two
            # must not look alike. Silently treating "git failed" as "clean" is the swallowed-exception
            # shape: the operator sees no warning and believes the tree was checked.
            print(f"REFUSED: cannot check whether {_TOOLCHAIN} is clean ({e}). kilai ships whatever "
                  f"tree it runs from, so an unverifiable tree is not a usable one. Point --toolchain "
                  f"at a git checkout, or pass --allow-dirty-toolchain to proceed deliberately.",
                  file=sys.stderr)
            return 3
        if dirty:
            print(f"REFUSED: the toolchain checkout {_TOOLCHAIN} has {len(dirty)} uncommitted "
                  f"change(s). kilai puts services/* on sys.path from its own location, so it would "
                  f"ship that tree into the book. Use a clean detached worktree of origin/main, or "
                  f"--allow-dirty-toolchain if you have a reason.", file=sys.stderr)
            for d in dirty[:10]:
                print(f"    {d}", file=sys.stderr)
            return 3

    print(f"# toolchain: {_TOOLCHAIN}", file=sys.stderr)
    if args.kilai:
        # `--kilai` runs something other than the toolchain's kilai, so the line above would otherwise
        # misreport what actually ran. Name it.
        print(f"# kilai: {kilai}  (overridden — NOT the toolchain's)", file=sys.stderr)
    return subprocess.call([sys.executable, kilai, *rest], env=env)


if __name__ == "__main__":
    raise SystemExit(main())
