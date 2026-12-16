"""N1: the default namespaces an archive is set up with, prepared as part of the one setup plan
(docs/design/archive-setup-and-local-custodian.md §3A.1, build row N1).

THE SET (§3A.1, "the default parents"), for an archive named `<archive>`:

    /kilai                    the top level for operators' work (code, repos, codebooks)     [reserved parent]
    /kilai/<archive>          this archive's own
    /parann                   the top level for everyday users' archived material            [reserved parent]
    /parann/<archive>         the parent every person's folder `/parann/<archive>/<slug>` goes under
    /apps                     the top level for deployed code                                [reserved parent]
                              ALONE: sites live under reverse-domain paths (`apps/net/<name>`, the AD8 mapper), decided
                              by the person, so there is no `/apps/<archive>`
    /system/services          the system's own service records (under the founding `/system`)

Why the top-level parents are listed too: `create_namespace` refuses a namespace whose parent is not in the ledger, so
`/kilai/<archive>` cannot be made before `/kilai`. They are the "reserved parents": a person's slug may never be
`kilai`, `parann`, `apps` or `system` (`physical.person_slug.RESERVED_SLUGS`), and the archive's own name is refused when
it is one of those words (`archive_name`: an archive called `kilai` would make `/kilai/kilai`, and the org root `/kilai`
the same node as the reserved parent) or fails `person_slug.check_archive` (one namespace segment, not a path).
`/system` is made by the founding and is never listed here.

Nothing here writes. The set is appended to the organization's blueprint (`extend`), so the ONE fingerprint of
`arann org plan` covers it; `plan.apply(prepare=True)` then FILES each `create_namespace` for the person's console click
and never makes one itself.
"""
from __future__ import annotations

import copy
from typing import Any

#: the top-level parents, in the order the plan lists them (each before its child)
TOP_LEVELS = ("kilai", "parann", "apps")
#: the founding namespace the system services sit under (made at founding, never by this plan)
SYSTEM_PARENT = "/system"
SYSTEM_SERVICES = "/system/services"


def archive_name(archive: Any) -> str:
    """The archive as a path segment, checked by the slug rules' own archive check (a ValueError names the problem)."""
    from physical import person_slug  # noqa: PLC0415 — pure
    name = person_slug.check_archive(archive)
    if name in person_slug.RESERVED_SLUGS:
        raise person_slug.SlugRefused(f"{name!r} is a reserved word and cannot name an archive (it would be the same "
                                      f"node as the reserved top-level namespace /{name})")
    return name


def default_namespaces(archive: Any) -> list:
    """`[{path, parent, display, sealed, meta, note, assumption}]` in plan order (parent first): the namespace
    dicts the planner reads (`blueprint.normalize`'s shape)."""
    a = archive_name(archive)

    def row(path: str, parent: Any, display: str, note: str) -> dict:
        return {"path": path, "parent": parent, "display": display, "sealed": False, "meta": {}, "note": note,
                "assumption": None}

    out: list = []
    for top, what in (("kilai", "operators' work: code, repos and codebooks"),
                      ("parann", "everyday users' archived material")):
        out.append(row(f"/{top}", None, top.title(), f"default parent: {what}"))
        out.append(row(f"/{top}/{a}", f"/{top}", a, f"default: this archive's {what}"))
    out.append(row("/apps", None, "Apps", "default parent: deployed code, under reverse-domain paths (apps/net/<name>)"))
    out.append(row(SYSTEM_SERVICES, SYSTEM_PARENT, "Services", "default: the system's own service records"))
    return out


def paths(archive: Any) -> list:
    return [n["path"] for n in default_namespaces(archive)]


def extend(bp: dict, archive: Any) -> dict:
    """A copy of the blueprint `bp` with the default namespaces appended (a path the blueprint already has is not
    listed twice). The blueprint's own root stays first."""
    reserved = {f"/{t}" for t in TOP_LEVELS}
    clash = [n["path"] for n in bp.get("namespaces", [])[:1] if n["path"] in reserved]      # the root is the first
    if clash:                                       # an org root that IS a reserved parent would be the same node twice
        raise ValueError(f"the organization's root cannot be {clash[0]}: it is the reserved top-level namespace the "
                         f"defaults are made under; pick another root name")
    out = copy.deepcopy(bp)
    have = {n["path"] for n in out["namespaces"]}
    out["namespaces"] = out["namespaces"] + [n for n in default_namespaces(archive) if n["path"] not in have]
    return out


__all__ = ["TOP_LEVELS", "SYSTEM_SERVICES", "archive_name", "default_namespaces", "paths", "extend"]
