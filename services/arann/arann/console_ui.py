"""What the Archivist UI asks of the local console, as a program of its own (S4c part 2).

The UI's server (`physical.console`) never links arann. It runs this module with the interpreter it runs under (the
arann venv, the one that has the sign-in verifier too), as `python -I -m arann.console_ui <verb> <deployment> ...`:

    owners <dep>                  prints one JSON line: {"owners": [emails]}
    set-password <dep> <email>    reads the NEW password, one line, on standard input; changes that login's password;
                                  prints nothing but the outcome. The authenticator is not touched.

The password is never an argument, never printed and never kept here. The UI makes it, shows it once on a page
behind the wallet sign-in, and forgets it. Exit 0 is done; anything else prints one line on standard error.
"""
from __future__ import annotations

import json
import sys
from typing import Optional, Sequence

from . import console as _console


def main(argv: Optional[Sequence[str]] = None, *, stdin=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    verb, rest = (args[0], args[1:]) if args else ("", [])
    try:
        if verb == "owners" and len(rest) == 1:
            m = _open(rest[0])
            print(json.dumps({"owners": _console.owners(m.data)}))
            return 0
        if verb == "set-password" and len(rest) == 2:
            m = _open(rest[0])
            password = (stdin or sys.stdin).readline().rstrip("\n")
            _console.set_password(m, rest[1], password)
            print("password set")
            return 0
    except _console.ConsoleError as e:
        print(f"console: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 — one line, never a traceback (it could carry paths)
        print(f"console: failed ({type(e).__name__}); the password may or may not have changed: make another",
              file=sys.stderr)
        return 1
    except SystemExit as e:                       # open_manifest's own refusal
        print(f"console: {e}", file=sys.stderr)
        return 1
    print("usage: python -m arann.console_ui owners <dep> | set-password <dep> <email> (password on stdin)",
          file=sys.stderr)
    return 2


def _open(deployment: str):
    from .cli import open_manifest
    from .manifest import valid_deployment
    if not valid_deployment(deployment):
        raise _console.ConsoleError(f"{deployment!r} is not a deployment name")
    return open_manifest(deployment)


if __name__ == "__main__":
    raise SystemExit(main())
