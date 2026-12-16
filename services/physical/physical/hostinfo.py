"""Auto-fill a device record from the running host — so the operator panel can answer "what is where"
without the operator typing machine details by hand.

`host_facts()` returns a dict of `build_device` kwargs (device_kind + hostname/os/make/model) gathered from
this machine. It's best-effort + cross-platform: anything it can't determine is simply omitted (the
operator can fill or correct it later). Only fields the `device`/`hardware` schema declares are returned,
so `build_device(**host_facts(), name=…, within=…)` stays schema-valid.
"""
from __future__ import annotations

import platform
import socket
import subprocess


def _run(cmd: list[str]) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=4)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001 — best-effort host probe
        return ""


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def host_facts() -> dict:
    """Best-effort `build_device` kwargs for THIS host (device_kind=compute_host + hostname/os/make/model).
    Omits anything unknown."""
    sysname = platform.system()
    if sysname == "Darwin":
        os_str = f"macOS {platform.mac_ver()[0]}".strip()
        make, model = "Apple", _run(["sysctl", "-n", "hw.model"])
    elif sysname == "Linux":
        os_str = " ".join(x for x in (platform.system(), platform.release()) if x)
        make, model = _read("/sys/devices/virtual/dmi/id/sys_vendor"), _read("/sys/devices/virtual/dmi/id/product_name")
    else:
        os_str = " ".join(x for x in (sysname, platform.release()) if x)
        make = model = ""

    facts = {
        "device_kind": "compute_host",
        "hostname": socket.gethostname() or platform.node(),
        "os": os_str,
        "make": make,
        "model": model,
    }
    return {k: v for k, v in facts.items() if v}
