"""Suite-wide isolation from the ESTATE's inventory configuration.

`MNEM_INVENTORY_BOOK_UUID` / `MNEM_INVENTORY_CHANNEL` name the custodian ledger a deployed hand reads, and
since the #405-family fix they are consulted by the governance gates too (`reads._ledger` →
`audit._audit_cfg`), not only by the deploy / audit arms. That makes them an INPUT to a great many tests
that never mention them — and an operator running this suite in a shell that exports them (the same shell
they drive a live tenant from, which is the normal case) would be testing a different resolution path than
CI does, silently. So they are cleared for every test; the tests that care set them explicitly.
"""
from __future__ import annotations

import pytest

from physical.request_books import own_request_books as REAL_OWN_REQUEST_BOOKS


@pytest.fixture(autouse=True)
def _no_ambient_inventory_coords(monkeypatch):
    for var in ("MNEM_INVENTORY_BOOK_UUID", "MNEM_INVENTORY_CHANNEL"):
        monkeypatch.delenv(var, raising=False)

@pytest.fixture(autouse=True)
def _stand_in_archives_have_no_own_request_books(monkeypatch):
    """A stand-in stack has no ch1 to read, which `own_request_books` rightly refuses. For those alone the list is empty;
    a real `bootstrap` Stack is ALWAYS read, so its test world founds ch1, and so is NO stack: a tool that forgot to hand
    one over must fail here as it would live. A test of the refusal itself sets the real
    function back (`REAL_OWN_REQUEST_BOOKS`)."""
    from physical import request_books
    monkeypatch.setattr(request_books, "own_request_books", lambda stack, *a, **k: (
        REAL_OWN_REQUEST_BOOKS(stack, *a, **k) if stack is None or type(stack).__module__.startswith("bootstrap.") else []))
