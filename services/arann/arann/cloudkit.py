"""The cloud console's kit inside a downloaded release (`services/_cloudkit/`), checked before it is used.

A person who runs the download has no mnem-cloud checkout, so the release carries what `arann upgrade` needs to move
the console half: mnem cloud's `ops/selfhost/deploy.py` and the services it deploys, built by mnem cloud's
`ops/selfhost/kit.py`, with a KIT.json at its top:

    {"format": 1, "source_commit": "<the mnem-cloud commit>", "files": {"<path>": {"size": n, "sha256": "…"}, …}, …}

The zip that carried it was checked against the signed pin when it was unpacked; this check is for what happened to the
folder since: a file missing, changed or added would deploy something nobody built. Python's `__pycache__` is not
compared, so the kit is run in a way that never reads it (`console_bridge`). Stdlib only, and nothing from
arann, so ops/release-zip.py loads it by path.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Optional

MANIFEST = "KIT.json"
FORMAT = 1
DEPLOY = "ops/selfhost/deploy.py"


class KitError(ValueError):
    pass


def verify(root: Path, *, commit: Optional[str] = None) -> dict:
    """KIT.json, once every file it lists is here with its size and sha256, nothing else is, nothing is a link, the
    deploy tool in it can upgrade, and (with `commit`) it was built from that commit. Raises KitError otherwise."""
    root = Path(root)
    again = "Get the release again (arann upgrade, or the download from get.mnem.com)"
    try:
        body = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
        files, source = body["files"], body["source_commit"]
        if body["format"] != FORMAT:
            raise KitError(f"the console kit has format {body['format']!r}; this arann reads {FORMAT}. Nothing was changed")
        if not re.fullmatch(r"[0-9a-f]{40}", source) or not isinstance(files, dict) or not files:
            raise ValueError
        want = {rel: (e["size"], e["sha256"]) for rel, e in files.items()}
    except KitError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise KitError(f"the console kit's {MANIFEST} cannot be read, so the kit is not used. {again}") from None
    if commit is not None and source != commit:
        raise KitError(f"the console kit in this release was built from mnem-cloud {source[:12]}, but the release names "
                       f"{str(commit)[:12]}, so the kit is not used. {again}")
    have = set()
    for d, dirs, names in os.walk(root):
        for n in list(dirs):
            if (Path(d) / n).is_symlink():
                raise KitError(f"the console kit holds a link ({(Path(d) / n).relative_to(root)}), so it is not used. {again}")
            if n == "__pycache__":
                dirs.remove(n)
        for n in names:
            rel = (Path(d) / n).relative_to(root).as_posix()
            if n == ".DS_Store" and rel not in want:                 # Finder leaves one in any folder it shows
                continue
            have.add(rel)
    have.discard(MANIFEST)
    extra, gone = sorted(have - set(want)), sorted(set(want) - have)
    if extra or gone:
        what = f"{extra[0]} was added" if extra else f"{gone[0]} is missing"
        raise KitError(f"the console kit is not as it was built ({what}), so it is not used. {again}")
    for rel, (size, sha) in sorted(want.items()):
        p = root / rel
        if p.is_symlink() or not p.is_file():
            raise KitError(f"the console kit's {rel} is not a plain file, so the kit is not used. {again}")
        data = p.read_bytes()
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
            raise KitError(f"the console kit's {rel} was changed since it was built, so the kit is not used. {again}")
    if DEPLOY not in want or "def upgrade(" not in (root / DEPLOY).read_text(encoding="utf-8", errors="replace"):
        raise KitError(f"the console kit has no {DEPLOY} that can upgrade, so arann cannot move the console with it. "
                       f"{again}")
    return body


def find(repo: Path) -> Optional[Path]:
    """The kit folder of the release at `repo`, or None when it carries none. A `_cloudkit` with no KIT.json is a
    damaged kit, not an absent one: it is returned, and `verify` refuses it."""
    d = Path(repo) / "services" / "_cloudkit"
    return d if d.is_dir() else None


def carries(repo: Path, service: str) -> bool:
    """Is this service in the kit of the release at `repo`? A kit from before it does not know its flags either."""
    kit = find(repo)
    return kit is not None and (kit / "services" / service).is_dir()
