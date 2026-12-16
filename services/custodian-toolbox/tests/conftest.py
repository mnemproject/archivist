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


@pytest.fixture(autouse=True)
def _no_ambient_inventory_coords(monkeypatch):
    for var in ("MNEM_INVENTORY_BOOK_UUID", "MNEM_INVENTORY_CHANNEL"):
        monkeypatch.delenv(var, raising=False)
