"""Make the sibling `content` + `index` packages importable for the persisted-inventory tests.

The `physical` package itself is on the path via pyproject's `pythonpath=["."]`. Phase 3 backs the
inventory book with a real `content.TreeBook` over an `index.Repository`, so its restart-survival test
builds the genuine content stack — these two siblings provide it (their third-party deps, blake3 +
cryptography, ride physical's test extras). Mirrors `services/bootstrap/tests/conftest.py`.
"""
import os
import sys

_SERVICES = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # .../services
for _svc in ("content", "index"):
    sys.path.insert(0, os.path.join(_SERVICES, _svc))
