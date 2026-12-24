"""Make the sibling `physical`/`content` packages importable for the offline unit tests (sys.path, not an
install) — mirrors services/physical/tests/conftest.py and services/bootstrap/tests/conftest.py's approach
for their own siblings. The auto-approver reuses `physical.policy` (match_policy) and `physical.requests`
(build_request), and `autoapprover.live`'s deliverers reuse `content.keydelivery`/`content.capdelivery`/
`content.keygrants`/`content.correspondence` — all of those import only jsonschema/blake3 + stdlib, so the
tests stay substrate-free.

`custodian-toolbox` joins them: create_book is now fulfilled by the SHARED custodian_toolbox registry
(`from custodian_toolbox import dispatch` in execute._create_book), so the tests that drive create_book
build a fake bootstrap Stack and inject it as the tool's ToolContext. The package (its registry + the
create_book tool) imports only stdlib at module load — the heavy archivist deps stay lazy inside the tool
bodies — so importing it here keeps the suite offline. The tests directory itself goes on the path so the
create_book suites share one fake-stack helper (`_toolbox_fakes`)."""
import sys
from pathlib import Path

_SERVICES = Path(__file__).resolve().parents[2]
for pkg in ("physical", "content", "custodian-toolbox"):
    p = _SERVICES / pkg
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))


import pytest  # noqa: E402 — after the sys.path bootstrap above

from physical.request_books import own_request_books as REAL_OWN_REQUEST_BOOKS  # noqa: E402


@pytest.fixture(autouse=True)
def _no_ambient_inventory_coords(monkeypatch):
    """Clear `MNEM_INVENTORY_BOOK_UUID` / `MNEM_INVENTORY_CHANNEL` for every test. Since the #405-family
    fix they are an input to the create_book gate's ledger resolution (`custodian_toolbox.tools.reads`),
    so a developer whose shell exports them — the same shell they drive a live tenant from — would run
    this suite down a different resolution path than CI, with nothing saying so."""
    for var in ("MNEM_INVENTORY_BOOK_UUID", "MNEM_INVENTORY_CHANNEL"):
        monkeypatch.delenv(var, raising=False)

@pytest.fixture(autouse=True)
def _stand_in_archives_have_no_own_request_books(monkeypatch):
    """A stand-in stack has no ch1 to read, which `own_request_books` rightly refuses. For those alone the list is empty;
    a real `bootstrap` Stack is ALWAYS read, so its test world founds ch1. A test of the refusal itself sets the real
    function back (`REAL_OWN_REQUEST_BOOKS`)."""
    from physical import request_books
    monkeypatch.setattr(request_books, "own_request_books", lambda stack, *a, **k: (
        REAL_OWN_REQUEST_BOOKS(stack, *a, **k) if type(stack).__module__.startswith("bootstrap.") else []))
