"""The ONE place the request's own shape is reached (`mnem_core.namespace_design`, contract v1).

mnem-core before 0.26.0 has no such module. On a hand that still runs one, `load()` then raises `ContractUnavailable`, every
design tool answers `routed`, and nothing else in the toolbox is affected."""
from __future__ import annotations

import hashlib
from typing import Any

KIND = "design_namespaces"


class ContractUnavailable(RuntimeError):
    """The installed mnem-core does not carry the `design_namespaces` contract."""


def load() -> Any:
    """The contract module: `validate_design`, `canonical_json`, `design_digest`."""
    try:
        from mnem_core import namespace_design  # noqa: PLC0415 — absent before mnem-core 0.26.0
    except ImportError as exc:
        raise ContractUnavailable("this hand's mnem-core does not carry design_namespaces: it needs "
                                  "0.26.0 or later") from exc
    return namespace_design


def digest(value: Any) -> str:
    """sha-256 (lowercase hex) over the contract's canonical JSON."""
    return hashlib.sha256(load().canonical_json(value)).hexdigest()
