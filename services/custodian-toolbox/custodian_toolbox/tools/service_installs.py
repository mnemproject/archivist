"""`file_service_installs` and `list_service_installs`: the `service_install` records in the custodian's inventory
book (auto-update plan S3, `physical.service_install`).

`file_service_installs` (WRITE, the custodian signs; on an arann archive in the person's wallet): files one record per
service, ALL in one anchor, so an update of several services is one signature. arann calls it only after its own probe
confirmed each running service (`arann.installed.confirm`). Each record is rebuilt here from its fields
(`build_service_install` refuses a record with no reported version or commit), so a caller cannot file a free-form
yObj.

`list_service_installs` (READ, signs nothing): every record, or only one deployment's, latest per service.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from ..registry import tool

FILE_TOOL = "file_service_installs"
LIST_TOOL = "list_service_installs"
#: the fields a caller passes per record (anything else is refused, so nothing private slips in)
FIELDS = ("deployment", "service", "where", "source", "version", "commit", "confirmed_by", "confirmed_at", "by",
          "mnem_core", "previous_version")
MAX_RECORDS = 64


def file_service_installs(*, inventory: Any, signer: Any, records: Any,
                          committed_at: Optional[str] = None) -> dict:
    from physical.service_install import build_service_install  # noqa: PLC0415
    if not isinstance(records, list) or not records:
        return {"tool": FILE_TOOL, "status": "refused", "reason": "no records to file"}
    if len(records) > MAX_RECORDS:
        return {"tool": FILE_TOOL, "status": "refused", "reason": f"more than {MAX_RECORDS} records in one call"}
    built = []
    for r in records:
        if not isinstance(r, dict):
            return {"tool": FILE_TOOL, "status": "refused", "reason": "a record is not an object"}
        bad = sorted(set(r) - set(FIELDS))
        if bad:
            return {"tool": FILE_TOOL, "status": "refused", "reason": f"unknown fields {bad}"}
        try:
            built.append(build_service_install(**{k: r.get(k) for k in FIELDS}))
        except (TypeError, ValueError) as e:
            return {"tool": FILE_TOOL, "status": "refused", "reason": str(e)}
    names = [(y["deployment"], y["service"]) for y in built]
    if len(set(names)) != len(names):
        return {"tool": FILE_TOOL, "status": "refused", "reason": "one service named twice"}
    at = committed_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    inventory.ensure_service_install_type(signer=signer, committed_at=at, anchor=False)
    filed = []
    for y in built:
        kuri, path = inventory.file_service_install(y, signer=signer, committed_at=at, anchor=False)
        filed.append({"service": y["service"], "version": y["version"], "path": path, "kuri": kuri})
    inventory.anchor(signer=signer, committed_at=at)              # ONE anchor for every record of this update
    return {"tool": FILE_TOOL, "status": "done", "filed": filed}


def list_service_installs(*, inventory: Any, deployment: Optional[str] = None) -> dict:
    from physical.service_install import latest_by_service  # noqa: PLC0415
    rows = [r for r in inventory.list_service_install() if isinstance(r, dict)]
    if deployment is not None:
        latest = latest_by_service(rows, deployment)
        rows = [latest[k] for k in sorted(latest)]
    return {"tool": LIST_TOOL, "status": "done", "records": rows}


@tool(FILE_TOOL)
def _file_service_installs_tool(ctx: Any, *, records: Any, committed_at: Optional[str] = None) -> dict:
    from .inventory import _inventory_cfg, live_inventory  # noqa: PLC0415
    return file_service_installs(inventory=live_inventory(_inventory_cfg(ctx), ctx), signer=getattr(ctx, "signer", None),
                                 records=records, committed_at=committed_at)


@tool(LIST_TOOL)
def _list_service_installs_tool(ctx: Any, *, deployment: Optional[str] = None) -> dict:
    from .inventory import _inventory_cfg, live_inventory  # noqa: PLC0415
    return list_service_installs(inventory=live_inventory(_inventory_cfg(ctx), ctx), deployment=deployment)
