"""`arann doctor` — can this machine run the local target? Each check says what to do when it fails."""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .health import port_in_use
from .manifest import Manifest, host_platform
from .toolchain import is_installed

SUPPORTED = ("darwin-arm64", "darwin-x86_64", "linux-x86_64", "linux-arm64")
MIN_FREE_GB = 5
#: building a tool from source (the Metarium node until M1 publishes signed binaries) needs much more
BUILD_FREE_GB = 25


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True


def java_major(version_output: str) -> Optional[int]:
    """Parse `java -version` output: `openjdk version "21.0.2"`, `java version "1.8.0_391"`, `"11"`."""
    m = re.search(r'version "(\d+)(?:\.(\d+))?', version_output)
    if not m:
        return None
    major = int(m.group(1))
    return int(m.group(2) or 0) if major == 1 else major


def _java() -> tuple[Optional[int], str]:
    try:
        r = subprocess.run(["java", "-version"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    out = (r.stderr or "") + (r.stdout or "")
    return (java_major(out) if r.returncode == 0 else None), out.strip().splitlines()[0] if out.strip() else ""


def _cxx() -> tuple[bool, str]:
    """Can this machine's C++ compiler find its standard headers? A Rust build of the Metarium node compiles
    C++ (cxx, librocksdb-sys), and a damaged Command Line Tools install on macOS can leave a partial
    `usr/include/c++/v1` that shadows the SDK's full one: the build then fails minutes in with
    "'algorithm' file not found" (seen on a real Mac in A9, 2026-12-03)."""
    cxx = shutil.which("c++")
    if not cxx:
        return False, "no C++ compiler (c++) on PATH"
    try:
        r = subprocess.run([cxx, "-std=c++17", "-fsyntax-only", "-x", "c++", "-"], input="#include <algorithm>\n",
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"c++ could not run ({type(e).__name__})"
    return r.returncode == 0, cxx


def run(manifest: Manifest, *, java: Callable[[], tuple[Optional[int], str]] = _java,
        in_use: Callable[[int], bool] = port_in_use, owned: Callable[[str], bool] = lambda name: False,
        which: Callable[[str], Optional[str]] = shutil.which,
        free_bytes: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
        cxx: Callable[[], tuple[bool, str]] = _cxx, offset: int = 0) -> list[Check]:
    checks: list[Check] = []
    plat = host_platform()
    checks.append(Check("platform", plat in SUPPORTED,
                        plat if plat in SUPPORTED else f"{plat} is not supported yet ({', '.join(SUPPORTED)})"))
    py_ok = sys.version_info[:2] >= (3, 11)
    checks.append(Check("python", py_ok, f"{sys.version.split()[0]}" + ("" if py_ok else " — need 3.11 or newer")))

    if "cloud-datastore-emulator" in manifest.toolchain and "java" not in manifest.toolchain:
        major, line = java()
        ok = major is not None and major >= 11
        checks.append(Check("java", ok, line if ok else
                            "the Datastore emulator needs Java 11 or newer — on macOS: brew install openjdk, "
                            "then follow brew's note to link it"))

    ff = which("ffmpeg")
    checks.append(Check("ffmpeg", bool(ff), ff or "not found — media previews need it (brew install ffmpeg)",
                        required=False))

    to_build = []
    needed = manifest.needed_toolchain()
    for tool in manifest.toolchain.values():
        if tool.name not in needed:
            checks.append(Check(f"tool {tool.name}", True, "not needed here: its part runs on GCP", required=False))
            continue
        try:
            fetched = is_installed(manifest.tools_dir, tool, plat)
        except Exception:  # noqa: BLE001 — no download for this platform shows up as not fetched
            fetched = False
        if not fetched and tool.local_build:
            to_build.append(tool.name)
        checks.append(Check(f"tool {tool.name}", fetched,
                            f"{tool.version} fetched" if fetched else
                            (f"{tool.version} — build it, then: arann adopt {manifest.deployment} {tool.name} <path>"
                             if tool.local_build else f"{tool.version} — run: arann fetch {manifest.deployment}"),
                            required=False))

    for svc in manifest.local_services():
        for port in svc.ports:
            busy = in_use(port)
            mine = busy and owned(svc.name)
            checks.append(Check(f"port {port}", (not busy) or mine,
                                f"free for {svc.name}" if not busy else
                                (f"held by arann's {svc.name}" if mine else
                                 f"in use by another program — {svc.name} needs it")))

    # the console's ports, for a deployment whose manifest does not name them (made before the console): never
    # checked until now, so a program already on one would only show when the console's install failed
    from .ports import clash_advice, console_clashes
    for port in console_clashes(offset, [p for svc in manifest.local_services() for p in svc.ports], in_use=in_use):
        checks.append(Check(f"port {port} (console)", False, clash_advice(port, deployment=manifest.deployment),
                            required=False))

    if to_build:
        good, where = cxx()
        hint = (where if good else
                f"{where if not where.startswith('/') else 'C++ standard headers not found'} — building "
                f"{', '.join(to_build)} compiles C++. On macOS, reinstall the Command Line Tools "
                "(xcode-select --install; if it says they are already installed, remove "
                "/Library/Developer/CommandLineTools first). Until then, build with "
                "CXXFLAGS=\"-isystem $(xcrun --show-sdk-path)/usr/include/c++/v1\"")
        checks.append(Check("c++ headers", good, hint, required=False))

    probe_dir = manifest.data if manifest.data.exists() else Path.home()
    free_gb = free_bytes(probe_dir) / 1e9
    checks.append(Check("disk", free_gb >= MIN_FREE_GB, f"{free_gb:.0f} GB free (want {MIN_FREE_GB}+)"))
    if to_build:
        checks.append(Check("disk to build", free_gb >= BUILD_FREE_GB,
                            f"{free_gb:.0f} GB free; building {', '.join(to_build)} from source needs about "
                            f"{BUILD_FREE_GB} GB", required=False))
    return checks


def ok(checks: list[Check]) -> bool:
    return all(c.ok for c in checks if c.required)
