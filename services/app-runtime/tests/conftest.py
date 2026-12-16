"""Put the sibling `content` + `physical` packages on the path so the gate's lazy imports (reqauth /
api_participant / app_runtime descriptor) resolve offline (mirrors the intake/physical test convention)."""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _sib in ("content", "physical"):
    _p = os.path.normpath(os.path.join(_HERE, "..", "..", _sib))
    if _p not in sys.path:
        sys.path.insert(0, _p)
