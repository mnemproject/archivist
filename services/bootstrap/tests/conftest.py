"""Make the sibling service packages importable for the cross-service Stack assembly test.
(The `bootstrap` package itself is on the path via pyproject's pythonpath=["."]).)"""
import os
import sys

_SERVICES = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # .../services
for _svc in ("content", "mnembook", "physical", "index"):
    sys.path.insert(0, os.path.join(_SERVICES, _svc))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_leaked_lease_keepers():
    """A head a test prepares and never commits or releases (a crashed claimant, modelled) keeps its lease
    keeper renewing on a daemon thread; stop them all when the test ends (SL5 gate: ~10 leaked per run)."""
    yield
    try:
        from bootstrap.session_commit import stop_all_keepers
    except ImportError:
        return
    stop_all_keepers()
