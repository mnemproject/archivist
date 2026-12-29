"""ops/_service_prints.py: one fingerprint per service, of the release files it is made from.

A release comes every night, and most services are the same in it as in the one before. The fingerprint tells which are not:
the page offers an update for those only. It is made twice by this one rule: when a release is signed, from the list of files
inside its zip and the rule there (`of_zip`; the signed pin carries it as `prints`), and when a service is installed, from the files here
(`of_folder`; installed.json keeps it). A service with no fingerprint on either side is judged by its version, as before.

`MADE_FROM` errs one way: a file that could matter to a service is in it. One that is left out would be a change that nobody
is offered. The programs that only MOVE a service (upgrade.py, gcpapply.py) are not: they decide nothing that it keeps. What is never in a service is left out (`_skip`): tests, texts for people, and the Archivist's own page, which
the `physical` package carries but no service in the cloud imports (services/arann/tests/test_service_prints.py proves it).
Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Iterable, Mapping, Optional

FILES = "FILES.json"
RULE = "service-prints.json"
_KIT = "services/_cloudkit/"
#: installed name -> the folders (ending in /) and files it is made from, and the files that decide its settings: names of
#: buckets, accounts and images (gcprender, custody, gcptenant), and what mnem cloud's deploy.py copies out of the Archivist
#: (`console_bridge.COPIED`). Data, not code: a release is signed by the rule inside it, and none of its code runs there.
MADE_FROM = {k: tuple(v) for k, v in json.loads((Path(__file__).resolve().parent / RULE).read_text(encoding="utf-8")).items()}
#: in the `physical` package, and only this computer runs it
PAGE = "services/physical/physical/console/"


def _skip(path: str) -> bool:
    # KIT.json names the commit the kit was packed at: a commit that changed no file of the kit is not a change
    return ("tests" in path.split("/")[:-1] or path.endswith(".md") or path.startswith(PAGE) or path == f"{_KIT}KIT.json")


def paths_of(service: str, paths: Iterable[str], rule: Mapping = MADE_FROM) -> list:
    of = rule[service]
    return sorted(p for p in paths if not _skip(p) and any(p == f or (f.endswith("/") and p.startswith(f)) for f in of))


def of_files(files: Mapping[str, str], rule: Mapping = MADE_FROM) -> dict:
    """{service: fingerprint} from {path: sha256}. A service of which a part is not there at all has none."""
    out = {}
    for service, of in rule.items():
        mine = paths_of(service, files, rule)
        if all(any(p == f or (f.endswith("/") and p.startswith(f)) for p in mine) for f in of):
            out[service] = hashlib.sha256("".join(f"{p}\0{files[p]}\n" for p in mine).encode()).hexdigest()
    return out


def of_zip(path: Path) -> dict:
    """From the list of files inside a release's zip, by the rule inside it; {} when it holds none."""
    with zipfile.ZipFile(path) as z:
        def read(name: str):
            at = next((n for n in z.namelist() if n.partition("/")[2] == name), None)
            return json.loads(z.read(at)) if at else {}
        files, rule = read(FILES).get("files") or {}, read(f"ops/{RULE}")
    if not isinstance(rule, dict) or not all(re.fullmatch(r"[a-z0-9-]{1,40}", s) and isinstance(of, list) and of
                                             and all(isinstance(f, str) and f for f in of) for s, of in rule.items()):
        raise ValueError(f"{RULE} in the release is not in the form this knows")
    return of_files({p: f["sha256"] for p, f in files.items()}, rule)


def of_folder(root: Path) -> dict:
    """From the files as they are at `root` now: its release's list says which, their bytes say what. {} for a checkout, or
    when it cannot be told. Never raises."""
    root = Path(root)
    try:
        listed = json.loads((root / FILES).read_text(encoding="utf-8"))["files"]
        want = {p for s in MADE_FROM for p in paths_of(s, listed)}
        return of_files({p: hashlib.sha256((root / p).read_bytes()).hexdigest() for p in want})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def same(entry: Optional[Mapping], prints: Optional[Mapping], service: str) -> bool:
    """Is what `entry` (installed.json) runs made from exactly what the release with `prints` has? Unknown is no."""
    detail = entry.get("detail") if isinstance(entry, Mapping) else None
    mine = detail.get("print") if isinstance(detail, Mapping) else None
    return bool(mine) and isinstance(prints, Mapping) and prints.get(service) == mine
