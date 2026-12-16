"""The tenant INSTALL RECORD: what a hosted tenant's Cloud Run service was last upgraded to, by which deploy (UP9, the
Cloud Run half of auto-update plan S3).

`arann tenant upgrade` writes one entry per service after a successful shift; `arann tenant check` reads it back and
says whether the live revision is the one the record names (a hand deploy or a rollback since shows as "differs").
One JSON file per tenant project under the arann home (`<ARANN_HOME>/_arann/tenant-installs/<project>.json`), written
atomically (0600 in a 0700 folder, one writer at a time). It is written from what the upgrade SAW (the traffic
shift it made), not from a `/version` probe of the service. It is a LOCAL record of what this person's arann did; the live service's own `/version` stays the proof of
what runs.

It holds names, revisions, image refs, commits and times only: FIELDS is the whole allow-list, so an env value, a key
or a token can never be written here even by a caller that passes one.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional

SCHEMA = 1
#: the only keys an entry keeps
FIELDS = ("revision", "previous_revision", "image", "archivist_commit", "cloud_commit", "deploy", "at")
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def path(home: Path, project: str) -> Path:
    if not _NAME.fullmatch(project or ""):
        raise ValueError(f"project {project!r}: lower-case letters, digits and '-'")
    return Path(home) / "_arann" / "tenant-installs" / f"{project}.json"


def _load(p: Path) -> dict:
    """The entries in file `p`. A missing file is {}; a file that cannot be read as a record raises ValueError."""
    try:
        text = p.read_text()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise ValueError(f"{p} cannot be read ({type(e).__name__})") from e
    try:
        body = json.loads(text)
    except ValueError as e:
        raise ValueError(f"{p} is not valid JSON") from e
    svcs = body.get("services") if isinstance(body, dict) else None
    if not isinstance(svcs, dict):
        raise ValueError(f"{p} is not an install record")
    return {k: {f: v[f] for f in FIELDS if f in v} for k, v in svcs.items() if isinstance(k, str) and isinstance(v, dict)}


def read(home: Path, project: str) -> dict:
    """{service: entry} for the project; {} when there is no record or it cannot be read (never raises)."""
    try:
        return _load(path(home, project))
    except ValueError:
        return {}


@contextmanager
def _locked(p: Path):
    """One writer at a time per project file (a sibling .lock), so parallel `record()` calls keep every service."""
    fd = os.open(str(p) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)                       # closing releases the flock


def record(home: Path, project: str, service: str, *, revision: str, image: str, deploy: str,
           previous_revision: Optional[str] = None, archivist_commit: Optional[str] = None,
           cloud_commit: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    """Set the entry for `service` (others kept) and return it. Refuses an entry that names no revision or image."""
    if not _NAME.fullmatch(service or ""):
        raise ValueError(f"service {service!r}: lower-case letters, digits and '-'")
    if not revision or not image:
        raise ValueError("an install record needs the revision and the image it names")
    entry = {"revision": revision, "previous_revision": previous_revision, "image": image,
             "archivist_commit": archivist_commit, "cloud_commit": cloud_commit, "deploy": deploy,
             "at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")}
    entry = {k: entry[k] for k in FIELDS if entry.get(k)}
    p = path(home, project)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(p.parent, 0o700)
    with _locked(p):
        try:
            svcs = _load(p)
        except ValueError as e:            # never replace a record we could not read: that would drop every other service
            raise ValueError(f"{e}; refusing to overwrite it. Move it aside (it is only a local record) and run the "
                             f"upgrade's record step again") from None
        svcs[service] = entry
        tmp = p.with_suffix(f".json.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps({"schema": SCHEMA, "project": project, "services": svcs}, indent=2, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    return entry


def compare(entry: Optional[Mapping], live_revision: Optional[str]) -> dict:
    """How one service's record stands against the live revision: {"state": none|current|differs, ...}."""
    if not entry:
        return {"state": "none"}
    if entry.get("revision") == live_revision:
        return {**entry, "state": "current"}
    if live_revision and entry.get("previous_revision") == live_revision:
        return {**entry, "state": "differs", "rolled_back": True}      # traffic is back on what the upgrade replaced
    return {**entry, "state": "differs"}
