"""A4b: the hand's side of giving the custodian console its copy of the CONSOLE-HAND KEY.

    python -m arann.handkey provision <deployment> --to <path>

Writes the hand's key (`<data>/hand/console-hand.key`, made by the toolbox at its first start) to `<path>`: 0600, in a 0700
folder, never overwriting a different key, and never printing the key. It is a file copy on THIS machine. How the console
reads it (its own `*_FILE`) and how a key reaches a console on another machine are NOT settled by the design plan, so no
transport is invented here (see custodian_toolbox/org/hand_key.py and the A4b PR text).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence


def main(argv: Optional[Sequence[str]] = None) -> int:
    from custodian_toolbox.org import hand_key  # noqa: PLC0415

    ap = argparse.ArgumentParser(prog="python -m arann.handkey", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="action", required=True)
    sp = sub.add_parser("provision", help="copy the hand's console-hand key to the file the console reads it from")
    sp.add_argument("deployment")
    sp.add_argument("--to", required=True, help="where the console reads its copy (a new file, 0600, in a 0700 folder)")
    sp.add_argument("--key-file", help="the hand's key file (default: <data>/hand/console-hand.key)")
    a = ap.parse_args(argv)
    if a.key_file:
        src = Path(a.key_file)
    else:
        from .cli import data_dir  # noqa: PLC0415
        src = data_dir(a.deployment) / "hand" / "console-hand.key"
    try:
        hand_key.provision_copy(src, Path(a.to))
    except hand_key.HandKeyError as e:
        print(f"handkey: {e}", file=sys.stderr)
        return 1
    print(f"handkey: the console-hand key was copied to {a.to} (never shown)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
