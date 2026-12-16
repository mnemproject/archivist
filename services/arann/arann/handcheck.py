"""Which tenants have two hands, and the gate an upgrade of one must pass (UP12).

Some tenants hold two signing hands whose secrets are named INVERSELY (the secret called "the custodian key" is the
SUDO hand). Which tenants, and what their public address prefixes are, is private tenant data: it is NOT in this file.
It is read at run time from a layouts file, `docs/tenant-hands.json` (class `private`; `MNEM_TENANT_HANDS_FILE`
overrides the path):

    {"<gcp project>": {"custodian_prefix": "...", "sudo_prefix": "...", "note": "..."}}

THE FILE IS REQUIRED. Absent, unreadable or malformed, an upgrade REFUSES (fail closed): without it nobody can say
which tenants are two-hand.

WHAT THIS CAN AND CANNOT CHECK. `arann tenant upgrade` ships an image only: the new revision inherits the service
account, env and secrets, so an upgrade can never change which hand a service signs with, and nothing reachable from
here (no route, no tool) returns the PUBLIC signer address of a DEPLOYED revision. So the hand cannot be verified at
this step; the assertion belongs in the toolbox's signing path (open row: toolbox signs only after deriving its own
address and comparing it with the expected role). Until then an upgrade of a two-hand tenant proceeds only with the
person's explicit `--hand-unverified-yes`, and says so. No key, seed or key file is read here, ever; only public
addresses (and their prefixes) are handled.

`check_observed` is the comparison for when a public signer-address read exists: addresses in, verdict out.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .manifest import REPO_ROOT

LAYOUT_ENV = "MNEM_TENANT_HANDS_FILE"
DEFAULT_LAYOUTS = REPO_ROOT / "docs" / "tenant-hands.json"
#: a plain ss58 address: base58, 46-48 characters
_SS58 = re.compile(r"[1-9A-HJ-NP-Za-km-z]{46,48}")


class HandError(RuntimeError):
    """Refused. The message names public addresses and prefixes only."""


@dataclass(frozen=True)
class Layout:
    project: str
    custodian_prefix: str
    sudo_prefix: str
    note: str


def valid_address(a: object) -> bool:
    return isinstance(a, str) and _SS58.fullmatch(a) is not None


def layouts_path(path: Optional[Path] = None) -> Path:
    return Path(path) if path else Path(os.environ.get(LAYOUT_ENV) or DEFAULT_LAYOUTS)


def load_layouts(path: Optional[Path] = None) -> dict:
    p = layouts_path(path)
    try:
        raw = json.loads(p.read_text())
        from .tenant import _PROJECT_RE          # a key that could never match a real project would silently ungate it
        out = {}
        for project, v in raw.items():
            if not _PROJECT_RE.fullmatch(project):
                raise ValueError("bad project key")
            out[project] = Layout(project, str(v["custodian_prefix"]), str(v["sudo_prefix"]), str(v.get("note", "")))
            if not out[project].custodian_prefix or not out[project].sudo_prefix:
                raise ValueError("empty prefix")
        return out
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise HandError(f"the tenant hands file {p} is missing or unreadable ({type(e).__name__}): without it no one "
                        f"can say which tenants have two hands, so the upgrade is refused. Restore it (it is a private "
                        f"file, see arann/handcheck.py). Nothing was changed.") from None


def layout_for(project: str, path: Optional[Path] = None) -> Optional[Layout]:
    return load_layouts(path).get(project)


def gate(project: str, *, unverified_yes: bool, say: Callable[[str], None] = print,
         path: Optional[Path] = None) -> Optional[Layout]:
    """Before any upgrade step. A tenant with two hands passes only with the person's explicit acknowledgement that the
    hand is NOT verified by this step; anything else refuses. Returns the layout (None for other tenants)."""
    layout = layout_for(project, path)
    if os.environ.get(LAYOUT_ENV) and path is None:      # a pointed-at file can ungate a tenant: always say which one
        say(f"tenant hands file: {layouts_path(path)} (from {LAYOUT_ENV})")
    if layout is None:
        if unverified_yes:
            say(f"note: {project} has no recorded two-hand layout; --hand-unverified-yes has no effect here")
        return None
    if not unverified_yes:
        raise HandError(f"{project} has two hands with inverted secret names ({layout.note}). This upgrade ships an image "
                        f"only and CANNOT check which hand the service signs with: no read of the deployed signer's "
                        f"public address exists yet. Check the service's mounted secret by address yourself, then "
                        f"re-run with --hand-unverified-yes to acknowledge the hand is unchecked. Nothing was changed.")
    say(f"HAND UNVERIFIED: {project} has two hands ({layout.note}); this upgrade does not check which hand "
        f"the service signs with. Proceeding on your --hand-unverified-yes.")
    return layout


def check_observed(*, expected: Optional[str], observed: Optional[str], layout: Layout) -> str:
    """For when the deployed signer's PUBLIC address can be read: it must be the expected custodian address. Names both."""
    if not valid_address(expected) or not str(expected).startswith(layout.custodian_prefix):
        raise HandError(f"the expected address {expected!r} is not a custodian address of {layout.project} "
                        f"(it starts {layout.custodian_prefix}…). Nothing was changed.")
    if not valid_address(observed):
        raise HandError("the signer address read is missing or not an ss58 address; the hand cannot be checked. "
                        "Nothing was changed.")
    if observed != expected:
        other = f" That is the SUDO hand ({layout.note})." if str(observed).startswith(layout.sudo_prefix) else ""
        raise HandError(f"WRONG HAND: the service signs as {observed}, the expected hand is {expected}.{other} "
                        f"Re-point the service at the secret whose address is {expected}, then re-run. "
                        f"Nothing was changed.")
    return observed
