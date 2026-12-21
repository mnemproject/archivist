"""src.deny: the private deny-word file is present and holds at least one word.

`ops/ship.py check --release` refuses without it (a public release is never cut unscanned), so a release machine
needs the owner's file: `$MNEM_SHIP_DENY_FILE`, else `~/.config/mnem/ship-deny-words.txt` under the check's HOME.
The file is read by ship.py's OWN loader (`load_deny_words`: BOM stripped, a malformed `|` line refused), so this
check and the scan never disagree about what the file holds. Evidence: counts only (words, and how many are tagged
`| credit`), never a word, never the file's text."""
import functools
import importlib.util
import os
import sys

from release_checks.core import error, fail, ok

DEFAULT_REL = os.path.join(".config", "mnem", "ship-deny-words.txt")
_OPS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NO_SHIP = ("ops/ship.py is not here: the release scanner is a dev file, run from the release machine's checkout, "
           "and a shipped copy does not carry it")


def deny_path(env):
    explicit = (env or {}).get("MNEM_SHIP_DENY_FILE")
    if explicit:
        return os.path.expanduser(explicit)
    return os.path.join((env or {}).get("HOME") or os.path.expanduser("~"), DEFAULT_REL)


def ship_path():
    """The path of ops/ship.py next to this package, or None when it is absent (a shipped copy: ship.py is dev)."""
    try:
        path = os.path.join(_OPS, "ship.py")  # ship-closure: optional (ship.py is dev, run on the release machine's checkout; absent in a shipped copy, where this returns None and the check is an error)
        with open(path, "rb"):  # ship-closure: optional (ship.py is dev, run on the release machine's checkout; absent in a shipped copy, where this returns None and the check is an error)
            pass
    except OSError:
        return None
    return path


@functools.lru_cache(maxsize=1)
def ship_module():
    """ops/ship.py loaded as a module (its deny-file loader is the one truth), or None when it is absent."""
    path = ship_path()
    if path is None:
        return None
    name = "release_checks._ship"
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    except OSError:
        sys.modules.pop(name, None)
        return None
    return mod


def run(ctx):
    ship = ship_module()
    if ship is None:
        return error(NO_SHIP)
    try:
        words = ship.load_deny_words(ctx.env, deny_file=deny_path(ctx.env))
    except ship.ManifestError:
        return fail("the private deny-word file has a `|` line that is not `word | credit`, which ops/ship.py refuses")
    except UnicodeDecodeError:
        return fail("the private deny-word file is not valid UTF-8")
    if words is None:
        return fail("no private deny-word file at the expected place (MNEM_SHIP_DENY_FILE, else "
                    "~/.config/mnem/ship-deny-words.txt): a release is never cut unscanned")
    if not [w for w in words if w]:
        return fail("the private deny-word file holds no word (only comments or blank lines)")
    return ok("deny list present: %d word(s), %d tagged credit" % (len(words), len(words.creditable)))
