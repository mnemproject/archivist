"""The toolchain: prebuilt binaries arann runs, fetched once and checked against a pinned SHA-256.

Nothing is compiled and nothing is trusted on its name alone: a download whose digest differs from the
manifest's pin is deleted and refused. Archives are unpacked only with Python's `data` extraction filter
(3.11.4+/3.12+), which refuses absolute paths, `..`, links that lead outside and device files even when
earlier members are symlinks; a quick pre-check before it gives a clearer message for the common cases.
On a Python without the filter, arann refuses to unpack rather than fall back to an unchecked extract.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from .manifest import Manifest, ManifestError, Tool, host_platform, tool_bin

Opener = Callable[[str], "object"]   # url -> a readable binary stream (urllib.request.urlopen by default)
MARKER = ".arann-sha256"
DOWNLOAD_TIMEOUT = 60.0     # seconds without progress before a download is abandoned


class ToolchainError(RuntimeError):
    pass


def is_installed(tools_dir: Path, tool: Tool, plat: str) -> bool:
    folder = tools_dir / tool.name / tool.version
    marker = folder / MARKER
    if not (tool_bin(tools_dir, tool, plat).is_file() and marker.is_file()):
        return False
    want = tool.download_for(plat).sha256
    return want is None or marker.read_text().strip() == want     # None: an unpinned local build


_MAGIC = {b"\x7fELF": "ELF", b"\xcf\xfa\xed\xfe": "Mach-O", b"\xce\xfa\xed\xfe": "Mach-O",
          b"\xca\xfe\xba\xbe": "Mach-O universal", b"\xfe\xed\xfa\xcf": "Mach-O", b"\xfe\xed\xfa\xce": "Mach-O"}


def executable_kind(path: Path) -> Optional[str]:
    """'ELF' / 'Mach-O' / 'Mach-O universal' from the file's header, or None. Never runs the file (running
    an unknown binary with --version can start its whole program).

    `cafebabe` is both a universal Mach-O and a Java class file. A universal binary's next word is its
    count of architectures (a handful); a class file's is its version, 45 or more. So the two are told
    apart by that word."""
    with open(path, "rb") as f:
        head = f.read(8)
    kind = _MAGIC.get(head[:4])
    if kind == "Mach-O universal" and (len(head) < 8 or int.from_bytes(head[4:8], "big") >= 45):
        return None
    return kind


#: Which executable kinds run on which host system.
RUNS_ON = {"Darwin": ("Mach-O", "Mach-O universal"), "Linux": ("ELF",)}


def runs_here(kind: Optional[str], system: Optional[str] = None) -> bool:
    import platform
    return kind in RUNS_ON.get(system or platform.system(), ())


def adopt(tools_dir: Path, tool: Tool, plat: str, source: Path, *, say: Callable[[str], None] = print) -> str:
    """Install a locally built binary as this tool (until a published download exists). Returns its
    SHA-256; a pinned digest in the manifest must match."""
    if not tool.local_build:
        raise ToolchainError(f"{tool.name} has a published download; use `arann fetch`")
    data = Path(source).read_bytes()
    got = hashlib.sha256(data).hexdigest()
    want = tool.download_for(plat).sha256
    if want and want != got:
        raise ToolchainError(f"{tool.name}: {source} has SHA-256 {got}, the manifest pins {want}")
    folder = tools_dir / tool.name / tool.version
    dest = folder / tool.bin_for(plat)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".adopting")
    tmp.write_bytes(data)
    tmp.chmod(0o755)
    os.replace(tmp, dest)
    (folder / MARKER).write_text(got + "\n")
    say(f"  {tool.name} {tool.version}: adopted {source} (sha256 {got})")
    return got


def fetch_all(manifest: Manifest, *, plat: Optional[str] = None, opener: Optional[Opener] = None,
              say: Callable[[str], None] = print, without: frozenset = frozenset()) -> list[Path]:
    """Fetch every downloadable tool this machine needs (a part placed on GCP needs none here); then name every
    locally built tool that has not been adopted yet, except those in `without` (built elsewhere)."""
    plat = plat or host_platform()
    got, missing = [], []
    for tool in manifest.needed_toolchain().values():
        if tool.local_build:
            if is_installed(manifest.tools_dir, tool, plat):
                say(f"  {tool.name} {tool.version}: adopted")
                got.append(tool_bin(manifest.tools_dir, tool, plat))
            elif tool.name not in without:
                missing.append(tool)
            continue
        got.append(fetch(manifest.tools_dir, tool, plat=plat, opener=opener, say=say))
    if missing:
        lines = "\n".join(f"  {t.name}: {t.local_build}\n    then: arann adopt {manifest.deployment} {t.name} <path>"
                          for t in missing)
        raise ToolchainError(f"built locally, not adopted yet:\n{lines}")
    return got


def fetch(tools_dir: Path, tool: Tool, *, plat: str, opener: Optional[Opener] = None,
          say: Callable[[str], None] = print) -> Path:
    binary = tool_bin(tools_dir, tool, plat)
    if is_installed(tools_dir, tool, plat):
        say(f"  {tool.name} {tool.version}: already fetched")
        return binary
    try:
        dl = tool.download_for(plat)
    except ManifestError as e:
        raise ToolchainError(str(e)) from None
    folder = tools_dir / tool.name / tool.version
    folder.parent.mkdir(parents=True, exist_ok=True)
    say(f"  {tool.name} {tool.version}: downloading")
    opener = opener or (lambda url: urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT))
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        tmp = Path(tmp)
        payload = tmp / "download"
        digest = hashlib.sha256()
        try:
            with opener(dl.url) as src, open(payload, "wb") as out:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    digest.update(chunk)
                    out.write(chunk)
        except (urllib.error.URLError, OSError) as e:
            raise ToolchainError(f"{tool.name} {tool.version}: download failed: {e}") from None
        got = digest.hexdigest()
        if got != dl.sha256:
            raise ToolchainError(f"{tool.name} {tool.version}: checksum mismatch — expected {dl.sha256}, "
                                 f"got {got}. The download was discarded.")
        staged = tmp / "unpacked"
        staged.mkdir()
        if tool.archive == "tar.gz":
            _safe_extract(payload, staged)
        else:
            dest = staged / tool.bin_for(plat)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(payload), dest)
        inner = staged / tool.bin_for(plat)
        if not inner.is_file():
            raise ToolchainError(f"{tool.name} {tool.version}: the archive has no {tool.bin_for(plat)}")
        inner.chmod(inner.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        (staged / MARKER).write_text(dl.sha256 + "\n")
        if folder.exists():
            shutil.rmtree(folder)
        os.replace(staged, folder)
    say(f"  {tool.name} {tool.version}: verified and installed")
    return binary


def _safe_extract(archive: Path, dest: Path) -> None:
    if not hasattr(tarfile, "data_filter"):
        raise ToolchainError("this Python has no safe tar extraction filter; use Python 3.11.4+ or 3.12+")
    root = dest.resolve()
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for m in members:
            target = (root / m.name).resolve()
            if not str(target).startswith(str(root) + os.sep) and target != root:
                raise ToolchainError(f"archive member {m.name!r} would land outside the tool folder")
            if m.issym() or m.islnk():
                link = (target.parent / m.linkname).resolve() if m.issym() else (root / m.linkname).resolve()
                if not str(link).startswith(str(root) + os.sep):
                    raise ToolchainError(f"archive link {m.name!r} points outside the tool folder")
            if m.isdev():
                raise ToolchainError(f"archive member {m.name!r} is a device file")
        try:
            tar.extractall(dest, members=members, filter="data")
        except tarfile.TarError as e:     # FilterError (an unsafe member the pre-check missed) is a TarError
            raise ToolchainError(f"archive refused: {e}") from None
