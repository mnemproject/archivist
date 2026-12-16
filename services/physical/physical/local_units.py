"""`local_units` — which supervised units this machine has loaded, and are they running.

Read-only: `launchctl print` on macOS. Shared by `ops/infra-probe.py` (the custodian probe) and the
chain console (`physical.console`). On a host without launchctl it returns {} and callers fall back or
skip; systemd is read by infra-probe's own `systemctl --user` path.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Callable, Iterable

Run = Callable[..., "subprocess.CompletedProcess"]


def launchctl_units(prefixes: Iterable[str] = ("com.mnem.",), *, run: Run = subprocess.run) -> dict[str, dict]:
    """Loaded launchd units in the user domain whose label starts with one of `prefixes`
    → {label: {loaded, running, last_exit}}.

    Two passes, because the domain listing alone can't tell a RUNNING unit from a loaded-but-crashed one:
    the coarse `launchctl print gui/<uid>` finds the loaded set, then each label gets its own
    `launchctl print gui/<uid>/<label>` for `state = running` and `last exit code = N`. An expected label
    that is NOT loaded needs no resolve: its absence from the result already says "missing"."""
    prefixes = tuple(prefixes)
    uid = os.getuid()
    labels: dict[str, dict] = {}
    try:
        listing = run(["launchctl", "print", f"gui/{uid}"], capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001 — no launchctl (Linux) or it hung: nothing observed
        return {}
    # The domain listing's `services = {` block prints one service per line as `<pid|-> <status|-> <label>`
    # (macOS 14/15/26). The reader this replaced matched only a bare label with no spaces, which that
    # block never prints, so every loaded unit read as "missing". Take the last field of each line in the
    # block; a bare-label line still matches.
    in_services = False
    for line in listing.stdout.splitlines():
        s = line.strip()
        if s.startswith("services = {"):
            in_services = True
            continue
        if in_services and s == "}":
            in_services = False
            continue
        fields = s.split()
        if not fields or "=" in s:
            continue
        label = fields[-1]
        if (in_services or len(fields) == 1) and label.startswith(prefixes):
            labels[label] = {"loaded": True, "running": None, "last_exit": None}
    for label, info in labels.items():
        try:
            detail = run(["launchctl", "print", f"gui/{uid}/{label}"], capture_output=True, text=True, timeout=5)
        except Exception:  # noqa: BLE001 — leave the Nones: unknown beats a wrong verdict
            continue
        seen_state = seen_exit = False
        for line in detail.stdout.splitlines():
            line = line.strip()
            # the service's own fields come first; nested blocks (endpoints, sockets, spawn info) print
            # their own `state = active` / `last exit code` later and must not overwrite them
            if line.startswith("state = ") and not seen_state:
                seen_state = True
                info["running"] = (line == "state = running")
            elif line.startswith("last exit code = ") and not seen_exit:
                seen_exit = True
                # "78: EX_CONFIG" on current macOS, a bare "78" on older; "(never exited)" stays None —
                # no exit is not a crashed exit
                m = re.match(r"(\d+)", line.split("=", 1)[1].strip())
                if m:
                    info["last_exit"] = int(m.group(1))
    return labels
