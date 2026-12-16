"""Founding the organization at setup: propose a template's plan, and apply it only on the person's yes.

Setup (`arann org plan|apply`, `arann begin`, and Claude during setup) offers an organization shape (`templates.py`),
shows what it would make, and makes it ONLY when the person says yes. This module is the logic they share; it speaks to a
chain only through `call(tool, params)` (the toolbox's own tools, so the chain double serves tests and the local
toolbox's HTTP hand serves arann), and it adds nothing to the planner: `plan.plan` and `plan.apply` do the work.

THE FINGERPRINT is what the person's yes is given to: `<intent>.<chain>`. The intent is a hash of what the template and
root would MAKE (each namespace's path, name and seal, each book it lists); the chain is one letter per namespace of what
the plan found on the chain (`e` there, `a` archived, `-` not there). So the same plan keeps its intent after it has
been applied, and a second apply of it makes nothing (the planner finds each namespace already there); a different
template, root or edit has a different intent, and an apply given the old one is refused. The apply reads the chain
again: a namespace that moved in a way the apply does not itself cause (archived after the plan, say) refuses it with
"the chain changed since the plan, nothing was done"; what the apply itself makes (`-` or `a` becoming `e`) does not.

Founding stays `/system` and `/directory` (`bootstrap.founding.FOUNDING_NAMESPACES`): the org root is made after them,
on the person's yes, and never replaces them.
"""
from __future__ import annotations

import hashlib
import json
from typing import Callable, Optional

from . import plan as pl
from . import templates


class FoundingRefused(ValueError):
    """The apply was not made: no yes, a stale fingerprint, or a blueprint that breaks the seat rules."""


def fingerprint(bp: dict, scope: Optional[str] = None) -> str:
    """`scope` (the deployment) is part of it: a yes for one archive is not a yes for another."""
    body = {"scope": scope, "blueprint": bp["name"],
            "namespaces": [[n["path"], n["display"], n["sealed"]] for n in bp["namespaces"]],
            "books": [[b["name"], b["namespace"], b["kind"]] for b in bp["books"]],
            "people": sorted(d["key"] for d in bp["people"]), "machines": sorted(m["key"] for m in bp["machines"])}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def with_defaults(bp: dict, archive: Optional[str]) -> dict:
    """`bp` plus the archive's default namespaces (N1, `defaults.py`) when `archive` is given; else `bp` as it is."""
    from . import defaults  # noqa: PLC0415
    return defaults.extend(bp, archive) if archive else bp


def propose_blueprint(bp: dict, call: Callable[[str, dict], dict], ctx: Optional[dict] = None) -> dict:
    """The dry-run plan for a blueprint, with its fingerprint. Writes nothing."""
    plan = pl.plan(bp, call, dict(ctx or {}))
    paths = [n["path"] for n in bp["namespaces"]]
    intent = fingerprint(bp, (ctx or {}).get("scope"))
    chain = pl.chain_letters(plan["steps"], paths)
    return {"template": bp["name"], "root": bp["namespaces"][0]["path"] if bp["namespaces"] else None,
            "fingerprint": pl.make_token(intent, chain), "intent": intent, "chain": chain, "paths": paths,
            "plan": plan, "blueprint": bp}


def propose(template: str, call: Callable[[str, dict], dict], *, root: Optional[str] = None,
            ctx: Optional[dict] = None, archive: Optional[str] = None) -> dict:
    """`archive` (N1): also plan the archive's default namespaces, in the same plan and under the same fingerprint."""
    return propose_blueprint(with_defaults(templates.instantiate(template, root=root), archive), call, ctx)


def apply_blueprint(bp: dict, call: Callable[[str, dict], dict], *, yes: bool, expect: Optional[str],
                    ctx: Optional[dict] = None, prepare: bool = False) -> dict:
    """Make what `bp` plans, on the person's yes and only if `expect` is its fingerprint. Plans afresh (so what already
    exists is skipped), then applies that plan. Returns the planner's apply result plus `fingerprint`."""
    if yes is not True:
        raise FoundingRefused("nothing is made without the person's yes (--yes)")
    p = propose_blueprint(bp, call, ctx)
    intent, seen = pl.split_token(expect)
    if intent != p["intent"]:
        raise FoundingRefused(f"the plan is not the one the yes was given to (it is now {p['fingerprint']}, the yes was "
                              f"for {expect or 'nothing'}); plan again, show it, and ask again")
    moved = pl.chain_drift(p["paths"], seen, p["chain"])
    if moved:
        raise FoundingRefused("the chain changed since the plan, nothing was done (" + "; ".join(moved) + "); plan again, "
                              "show it, and ask again")
    plan = p["plan"]
    if not plan["validation"]["ok"]:
        raise FoundingRefused("the blueprint breaks the seat rules: " + "; ".join(
            v["message"] for v in plan["validation"]["violations"] if v["severity"] == "error")[:400])
    refused = [s for s in plan["steps"] if s["kind"] == "tool" and s["state"] == pl.REFUSED]
    if refused:                                  # a half-made organization the person did not picture
        raise FoundingRefused("the plan has steps the toolbox refuses, so nothing is made: " + "; ".join(
            f"{s['what']} ({pl._why(s.get('dry_run'))})" for s in refused)[:400])
    try:
        out = pl.apply(plan, call, yes=True, digest=plan["digest"], prepare=prepare)
    except (ValueError, PermissionError) as exc:
        raise FoundingRefused(str(exc)) from None
    return {**out, "fingerprint": p["fingerprint"], "intent": p["intent"], "root": p["root"]}


def apply(template: str, call: Callable[[str, dict], dict], *, yes: bool, expect: Optional[str],
          root: Optional[str] = None, ctx: Optional[dict] = None, archive: Optional[str] = None,
          prepare: bool = False) -> dict:
    """`prepare=True` FILES each namespace for the person's console click and makes none (the setup commands pass it)."""
    return apply_blueprint(with_defaults(templates.instantiate(template, root=root), archive), call, yes=yes,
                           expect=expect, ctx=ctx, prepare=prepare)


def render(proposal: dict) -> str:
    """The plan as the person reads it: what would be made, what is already there, what someone else does."""
    plan, bp = proposal["plan"], proposal["blueprint"]
    lines = [f"organization plan: {proposal['template']} at {proposal['root']}  (fingerprint {proposal['fingerprint']})"]
    verb = {pl.READY: "make", pl.DEFERRED: "make", pl.EXISTS: "already there", pl.REFUSED: "REFUSED", pl.SKIPPED: "skip"}
    for s in plan["steps"]:
        if s["kind"] == "tool":
            extra = f" — {pl._why(s.get('dry_run'))}" if s["state"] == pl.REFUSED else ""
            if s["tool"] == "activate":                      # there, but archived: offered for activation
                lines.append(f"  {'activate':<14} {s['what']}{extra}")
                continue
            if s["state"] == pl.EXISTS and s.get("archived"):
                continue                                     # its activate line says it
            lines.append(f"  {verb.get(s['state'], s['state']):<14} {s['what']}{extra}")
    books = [s for s in plan["steps"] if s["kind"] == "request"]
    for s in books:
        lines.append(f"  {'later':<14} {s['what']} (a request the custodian approves; not made now)")
    if not plan["validation"]["ok"]:
        lines.append("  the blueprint breaks the seat rules; nothing can be made: " + "; ".join(
            v["message"] for v in plan["validation"]["violations"] if v["severity"] == "error"))
    lines.append("  signs: the custodian key, once per namespace made or activated (arann sign, or the archivist console's wallet)")
    return "\n".join(lines)
