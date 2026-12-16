"""A project's lifecycle: `active` | `archived` (organization build plan O10, PR C1). PURE: no chain, no book.

A project is a MANIFEST in its namespace's book (`/manifests/<project_id>.yobj`, `app_registry.build_manifest`).
Archiving or activating it changes the manifest's `status` and adds one `history` entry (when, by whom, why, which
request); that is ALL. It changes NO seat: DECISION (the operator, 2026-12-07) an archived project's ACL stays as it is,
so archiving removes no writer, adds no reader, refuses no new writer, and activating has nothing to put back.
Archiving changes the project's visibility (the room hides it by its status and reads the history for the
Archived tab), not who may act on its books. Nothing is deleted.

(C1's first build removed a project's writers on archive and recorded them in the history entry for activate to
restore; history entries written that way keep their `writers` / `listeners_added` fields, which the manifest
schema still allows, but nothing writes them now.)
"""
from __future__ import annotations

import copy
from typing import Any, Optional

from .app_registry import PROJECT_STATUSES

ACTIVE, ARCHIVED = "active", "archived"
REASON_MAX = 500


def manifest_status(manifest: dict) -> str:
    """The manifest's status: its `status`, or `active` when it carries none (every manifest before 1.1.0)."""
    return manifest.get("status") or ACTIVE


def check_reason(reason: Any) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("a project archive/activate needs a reason (a non-empty string)")
    if len(reason) > REASON_MAX:
        raise ValueError(f"a reason is at most {REASON_MAX} characters (got {len(reason)})")
    return reason


def transition(manifest: dict, to: str, *, at: str, by: str, reason: str, request: Optional[str] = None) -> dict:
    """A NEW manifest dict at status `to`, its history extended by one entry `{status, at, by, reason, request}`
    (`request` left out when none). Nothing else is recorded: no seat is part of a lifecycle change. Never
    mutates `manifest`.

    Refuses (ValueError) an unknown status, a no-op (`to` is already the status), an empty or over-long reason,
    and an entry with no `at` or `by`."""
    if to not in PROJECT_STATUSES:
        raise ValueError(f"status {to!r} is not one of {PROJECT_STATUSES}")
    current = manifest_status(manifest)
    if to == current:
        raise ValueError(f"project {manifest.get('project_id')!r} is already {current}")
    reason = check_reason(reason)
    if not at or not by:
        raise ValueError("a status change needs `at` (when) and `by` (who)")
    entry: dict = {"status": to, "at": at, "by": by, "reason": reason}
    if request:
        entry["request"] = request
    out = copy.deepcopy(manifest)
    out["status"] = to
    out["history"] = list(out.get("history") or []) + [entry]
    return out
