"""Sibling packages on sys.path: the hands are tested over the REAL content stack (shallow `KilaiLocal`
clones of local origin books on a `MetariumFake` chain), never a fake of the books they serve."""
import os
import sys

_SERVICES = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_REPO = os.path.dirname(_SERVICES)
for _p in (os.path.join(_SERVICES, s) for s in ("content", "bootstrap", "mnembook", "index", "physical")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
if os.path.join(_REPO, "tests") not in sys.path:
    sys.path.insert(0, os.path.join(_REPO, "tests"))
