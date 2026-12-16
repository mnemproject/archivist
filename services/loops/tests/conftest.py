"""Put the sibling `content` package on the path so the suite runs from a clean `pip install -e '.[test]'`.

The `loops` package itself is on the path via pyproject's `pythonpath=["."]`, but `content.account` (the
stream_account yType + scrypt verifier + signup/login this service is a thin HTTP shell over) is a sibling
service with no root pyproject and no uv workspace, so nothing installs it. Without this the suite dies at
collection with ModuleNotFoundError unless the caller exports PYTHONPATH by hand — which made the service
un-runnable in CI. Mirrors services/app-runtime/tests/conftest.py and services/physical/tests/conftest.py.

`content`'s own third-party deps (blake3 + cryptography) ride loops' `test` extras.
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _sib in ("content",):
    _p = os.path.normpath(os.path.join(_HERE, "..", "..", _sib))
    if _p not in sys.path:
        sys.path.insert(0, _p)
