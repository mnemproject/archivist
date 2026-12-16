"""Finalized block ranges, as hosted chains and tap disks keep them (A8.2, docs/arann-move-build-plan.md §3.3).

The format is `mnem-blocks-range/1`, written by `skills/metarium-chain-deployment/assets/backup-blocks.sh`:

    <from>-<to>.bin      9-digit zero-padded heights, `export-blocks --binary`
    <from>-<to>.sha256   "<hex>  <from>-<to>.bin"
    <from>-<to>.json     {format, genesis, from, to, to_hash, sha256, bytes, exported_at}; written LAST,
                         so a range without its .json is unfinished and is ignored

`ops/chain-book.py` checks the same files the same way before it pushes them into a book; a test holds
the two to the same verdicts. This copy exists so that arann (a service with its own small dependency set)
does not import an ops script that opens the operator vault at import time.

Before any range is imported, EVERY range is checked: its .bin against its .sha256 and its .json, the
.json's from/to against its name, one genesis across all of them, and a run from block 1 with no gap and
no overlap. Any problem refuses them all, before the node sees one.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

FORMAT = "mnem-blocks-range/1"
_NAME = re.compile(r"^(\d{9})-(\d{9})\.(bin|sha256|json)$")


class RangeError(ValueError):
    """The ranges cannot be used; `problems` lists every reason."""

    def __init__(self, problems):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class Range:
    name: str            # "<from>-<to>"
    frm: int
    to: int
    meta: dict
    files: dict          # ext -> Path

    @property
    def to_hash(self) -> Optional[str]:
        return self.meta.get("to_hash")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def scan(folder: Path) -> tuple[list[Range], list[str]]:
    """The FINISHED ranges in a folder (those with a .json), and the names of unfinished ones."""
    groups: dict = {}
    for fn in sorted(os.listdir(folder)):
        m = _NAME.match(fn)
        if m:
            groups.setdefault(f"{m.group(1)}-{m.group(2)}", {})[m.group(3)] = Path(folder) / fn
    found, unfinished, problems = [], [], []
    for name, files in sorted(groups.items()):
        if "json" not in files:
            unfinished.append(name)
            continue
        missing = [e for e in ("bin", "sha256") if e not in files]
        if missing:
            problems.append(f"range {name} has its .json but no {' or '.join('.' + e for e in missing)}")
            continue
        try:
            meta = json.loads(files["json"].read_text())
        except (OSError, ValueError) as e:
            problems.append(f"range {name}: its .json is unreadable ({e})")
            continue
        frm, to = (int(x) for x in name.split("-"))
        found.append(Range(name, frm, to, meta if isinstance(meta, dict) else {}, files))
    if problems:
        raise RangeError(problems)
    return found, unfinished


def verify(ranges: list[Range], *, genesis: Optional[str] = None) -> dict:
    """Check every range; return {genesis, to, to_hash} of the whole run. `genesis`, when given, is the
    chain's own (read from the old node): ranges from any other chain are refused."""
    problems = []
    if not ranges:
        raise RangeError("there are no finished ranges")
    for r in ranges:
        m = r.meta
        if m.get("format") != FORMAT:
            problems.append(f"range {r.name}: format {m.get('format')!r}, expected {FORMAT!r}")
        if m.get("from") != r.frm or m.get("to") != r.to:
            problems.append(f"range {r.name}: its .json says from={m.get('from')!r} to={m.get('to')!r}, "
                            f"which is not its name")
        if r.frm > r.to or r.frm < 1:
            problems.append(f"range {r.name}: not a range of block heights")
        if not isinstance(m.get("genesis"), str) or not m.get("genesis"):
            problems.append(f"range {r.name}: its .json names no genesis")
        digest = _sha256(r.files["bin"])
        try:
            parts = r.files["sha256"].read_text().split()
        except OSError as e:
            parts = None
            problems.append(f"range {r.name}: its .sha256 is unreadable ({e})")
        if parts is not None:
            if not parts:
                problems.append(f"range {r.name}: its .sha256 is empty")
            elif parts[0] != digest or (len(parts) > 1 and parts[1].lstrip("*") != f"{r.name}.bin"):
                problems.append(f"range {r.name}: the .bin does not match its .sha256")
        if m.get("sha256") != digest:
            problems.append(f"range {r.name}: the .bin does not match its .json's sha256")
        if "bytes" in m and m["bytes"] != os.path.getsize(r.files["bin"]):
            problems.append(f"range {r.name}: the .bin's size is not its .json's bytes")
    gens = sorted({r.meta.get("genesis") for r in ranges if r.meta.get("genesis")})
    if len(gens) > 1:
        problems.append(f"the ranges are from more than one chain: genesis {', '.join(gens)}")
    elif genesis and gens and gens[0] != genesis:
        problems.append(f"the ranges are from chain {gens[0]}, not this chain ({genesis})")
    expect, prev = 1, None
    for r in sorted(ranges, key=lambda r: (r.frm, r.to)):
        if r.frm < expect:
            problems.append(f"range {r.name} overlaps {prev}")
        elif r.frm > expect:
            problems.append(f"gap {'after ' + prev if prev else 'at the start'}: expected a range starting at "
                            f"block {expect}, the next is {r.name}")
        expect, prev = max(expect, r.to + 1), r.name
    if problems:
        raise RangeError(problems)
    last = max(ranges, key=lambda r: r.to)
    return {"genesis": gens[0] if gens else None, "to": last.to, "to_hash": last.to_hash}
