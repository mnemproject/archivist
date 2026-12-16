"""Blueprint TEMPLATES for the Archivist's setup: a few organization shapes the person can start from.

Each is a valid blueprint (`templates/<name>.json`, the same format as `docs/orgs/`; the validator passes) with a
placeholder root `/org`. `instantiate(name, root=...)` puts the person's own root in: the archive's name, or what the
person answered. A template has NO people and no machines (setup adds those one at a time, each on the person's
yes) and names only namespaces and the books that are requests; nothing here touches a chain.

`blank` is the org root alone. The root is never `/system` or `/directory` (founding makes those two; the blueprint
reader refuses a root on or below them).
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Optional

from . import blueprint

DIR = Path(__file__).parent / "templates"
PLACEHOLDER_ROOT = "/org"
DEFAULT = "blank"
_SLUG = re.compile(r"[^a-z0-9]+")


class TemplateError(ValueError):
    """An unknown template, or a root name that cannot be a namespace."""


def names() -> list:
    return sorted(p.stem for p in DIR.glob("*.json"))


def describe() -> list:
    """`[{name, title, summary}]` for each template, for a person choosing one."""
    out = []
    for n in names():
        raw = json.loads((DIR / f"{n}.json").read_text(encoding="utf-8"))  # ship-closure: optional (a blueprint in this package's own templates folder, named by the caller)
        out.append({"name": n, "title": raw.get("title") or n, "summary": raw.get("summary") or ""})
    return out


def root_from(answer: str) -> tuple:
    """`(path, display)` from what the person typed: "Acme Studio" -> ("/acme-studio", "Acme Studio"); "/acme"
    -> ("/acme", "Acme"). One path segment: the org root sits directly under the custodian."""
    text = (answer or "").strip()
    if not text:
        raise TemplateError("the organization needs a name")
    slug = _SLUG.sub("-", text.lower().lstrip("/")).strip("-")
    if not slug or not blueprint._KEY.fullmatch(slug):
        raise TemplateError(f"{answer!r} cannot be a namespace name (letters, digits and hyphens, up to 63)")
    typed = text.lstrip("/")
    display = typed.replace("-", " ").title() if typed == slug else typed
    return "/" + slug, display


def _swap(value, root: str):
    if isinstance(value, str):
        if value == PLACEHOLDER_ROOT or value.startswith(PLACEHOLDER_ROOT + "/"):
            return root + value[len(PLACEHOLDER_ROOT):]
        return value
    if isinstance(value, dict):
        return {k: _swap(v, root) for k, v in value.items()}
    if isinstance(value, list):
        return [_swap(v, root) for v in value]
    return value


def raw(name: str, *, root: Optional[str] = None) -> dict:
    """The template as a raw blueprint dict, its root set from `root` (a name or path) or left as the placeholder."""
    if name not in names():
        raise TemplateError(f"no template {name!r}; the templates are: {', '.join(names())}")
    bp = json.loads((DIR / f"{name}.json").read_text(encoding="utf-8"))  # ship-closure: optional (a blueprint in this package's own templates folder, named by the caller)
    if root is not None:
        path, display = root_from(root)
        bp = _swap(copy.deepcopy(bp), path)
        bp["org"]["display"] = display
    return bp


def instantiate(name: str, *, root: Optional[str] = None) -> dict:
    """The template for `root`, read and checked by the blueprint reader (`BlueprintError` if it is malformed)."""
    return blueprint.normalize(raw(name, root=root))
