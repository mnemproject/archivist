"""N5: a deeper path under a person's folder, `parann/<archive>/<slug>/<more>/`: propose, check, approve, THEN the request
(docs/design/archive-setup-and-local-custodian.md §3A.4, build row N5).

THE ORDER (§3A.4), each a refusal here when skipped:
  1. the person says what they want to keep there and the chat PROPOSES a path (`sub`, the part after their folder);
  2. the PATH-AUTHORITY check (mnem-reading-room `.claude/skills/path-authority`) is run BY THE CHAT, because it is judgement and
     not code, and its answer is passed in as `authority`: `{path, holds, growth, scheme, widest, verdict}` (the skill's
     approval block; `verdict` is APPROVED, CHANGED or ASK; CHANGED also carries `was`, the path first proposed). This
     module does not make the judgement; it refuses to go on WITHOUT it, and checks the answer is whole and is about the
     path being filed;
  3. ONLY THEN the `create_namespace` request is FILED for the person's console click (`mode` is always "prepare": the
     same planner as N1 and N3, `plan.apply(prepare=True)`). This module never makes a namespace, and no standing rule ever
     holds it (non-delegable, §7).
     A path the check CHANGED is shown changed and nothing is filed until the person has agreed to the changed path
     (`agreed`, the path they said yes to).

WHAT IS REFUSED (`DeeperPathRefused`, a ValueError; the message is what the chat tells the person). Nothing is filed for any:
  * the person's folder is not there yet (or is archived): there is nothing to go deeper under;
  * the path is not strictly UNDER that folder: the folder itself, a sibling, the parent, another archive, an absolute path
    that leaves the folder, `..` or an empty segment;
  * a segment the namespace rules refuse (`validate_namespace_path`, `standing_rules.namespace_segments`), a segment that is
    not lowercase ASCII letters, digits and hyphens, or an all-digit one (it reads as a channel in a `metarium://` link);
  * deeper than `MAX_DEPTH` segments under the folder (this row's own choice: the plan names no limit; change the constant and its
    test together);
  * NO authority answer, an incomplete one, one for ANOTHER path, a verdict that is not APPROVED, CHANGED or ASK, or ASK
    (a question only the person can answer: it is put to them, never filed over);
  * CHANGED and the person has not agreed to the changed path (or agreed to a different one);
  * no yes, or a fingerprint other than the one the yes was given to, or a chain that moved since.

THE FINGERPRINT is `<intent>.<chain>` as everywhere (`plan.make_token`): the intent hashes the scope, the archive, the
person's folder, the path AND the authority's answer, so a yes given to one path or one verdict is no good for another.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Optional

from . import blueprint
from . import plan as pl

#: deepest a path may go under the person's folder (this row's own choice, see the module text)
MAX_DEPTH = 3
MAX_SEGMENT = 40
#: the answers the path-authority skill gives (its "The approval" section)
VERDICTS = ("APPROVED", "CHANGED", "ASK")
#: the fields of its approval block, all text, all required; `was` besides for CHANGED
AUTHORITY_FIELDS = ("path", "holds", "growth", "scheme", "widest", "verdict")
_SEG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)


class DeeperPathRefused(ValueError):
    """The plan or the apply was not made; the message is what the chat tells the person."""


def _sp():
    from physical import person_slug  # noqa: PLC0415 — pure
    return person_slug


def folder_path(archive: Any, slug: Any) -> str:
    """`/parann/<archive>/<slug>`: the person's own folder, made by N3, that a deeper path goes under. The slug rules
    are not re-run (the folder exists already, and may predate them); the namespace validators are."""
    from physical.app_registry import validate_namespace_path  # noqa: PLC0415
    from physical.standing_rules import namespace_segments  # noqa: PLC0415
    sp = _sp()
    try:
        parent = sp.parent_path(archive)
    except sp.SlugRefused as exc:
        raise DeeperPathRefused(str(exc)) from None
    if not isinstance(slug, str) or not slug or "/" in slug:
        raise DeeperPathRefused(f"the person's folder name is one word, not a path ({str(slug)[:30]!r})")
    path = f"{parent}/{slug}"
    try:
        validate_namespace_path(path)
        namespace_segments(path, "person namespace")
    except ValueError as exc:
        raise DeeperPathRefused(str(exc)) from None
    return path


def segments(sub: Any) -> list:
    """The segments of `sub`, the path AFTER the person's folder (`research/music`). Refuses anything that is not a plain
    relative path of at least one and at most `MAX_DEPTH` lowercase segments."""
    if not isinstance(sub, str) or not sub.strip():
        raise DeeperPathRefused("a deeper path is the part after your folder, for example research/music; none was given")
    if sub.startswith("/") or sub.startswith("parann/"):
        raise DeeperPathRefused(f"{sub[:60]!r} is not relative to the person's folder: give only the part after "
                                "parann/<archive>/<slug>/, so a path cannot leave it")
    segs = sub.strip("/").split("/")
    for s in segs:
        if s in ("", ".", ".."):
            raise DeeperPathRefused(f"{sub[:60]!r} has an empty or dotted part: a path under the folder is plain names")
        if len(s) > MAX_SEGMENT:
            raise DeeperPathRefused(f"{s[:12]!r}... is {len(s)} characters; a folder name is at most {MAX_SEGMENT}")
        if not _SEG.fullmatch(s):
            raise DeeperPathRefused(f"{s!r}: a folder name is lowercase ASCII letters, digits and hyphens only")
        if s.isdigit():
            raise DeeperPathRefused(f"{s!r} is all digits, which reads as a channel in a metarium:// link")
    if len(segs) > MAX_DEPTH:
        raise DeeperPathRefused(f"{sub[:60]!r} is {len(segs)} levels deep; at most {MAX_DEPTH} under a person's folder "
                                "(a growing set goes in a date or ID shard inside a book, not in more namespaces)")
    return segs


def _norm(p: Any) -> str:
    return str(p or "").strip().strip("/")


def check_authority(authority: Any, path: str) -> dict:
    """The path-authority's answer, whole and about `path`. Returns the cleaned block. ASK is refused (the person is
    asked; nothing is filed over an open question)."""
    if not isinstance(authority, dict) or not authority:
        raise DeeperPathRefused("the path has not been through the path-authority check: run it (the path-authority skill) "
                                "and show the person its approval before anything is filed")
    missing = [f for f in AUTHORITY_FIELDS if not (isinstance(authority.get(f), str) and authority[f].strip())]
    if missing:
        raise DeeperPathRefused("the path-authority answer is incomplete (it lacks " + ", ".join(missing) + "): "
                                "it is path, holds, growth, scheme, widest and verdict, each in words")
    extra = sorted(set(authority) - set(AUTHORITY_FIELDS) - {"was"})
    if extra:
        raise DeeperPathRefused("the path-authority answer has fields it does not define: " + ", ".join(extra))
    verdict = authority["verdict"].strip().upper()
    if verdict not in VERDICTS:
        raise DeeperPathRefused(f"the verdict is APPROVED, CHANGED or ASK, not {authority['verdict'][:20]!r}")
    if _norm(authority["path"]) != _norm(path):
        raise DeeperPathRefused(f"the path-authority answered for {authority['path'][:80]!r}, not for {path[1:]!r}: an approval "
                                "is for one path; file the path it approved, or run the check again")
    if verdict == "ASK":
        raise DeeperPathRefused("the path-authority has a question only the person can answer (" + authority["growth"][:120]
                                + "): put it to them; nothing is filed until it is answered and the check approves")
    if verdict == "CHANGED" and not (isinstance(authority.get("was"), str) and authority["was"].strip()):
        raise DeeperPathRefused("a CHANGED verdict must say which path was proposed (`was`), so the person sees it changed")
    return {**{f: authority[f].strip() for f in AUTHORITY_FIELDS}, "verdict": verdict,
            **({"was": authority["was"].strip()} if verdict == "CHANGED" else {})}


def _blueprint(path: str) -> dict:
    parts = path.strip("/").split("/")
    node: Optional[dict] = None
    for name in reversed(parts[1:]):
        node = {"name": name, "children": [node] if node else []}
    return blueprint.normalize({"blueprint": 2, "name": "deeper-path", "org": {"root": "/" + parts[0], "display": "Parann"},
                                "namespaces": [node]})


def intent(archive: str, folder: str, path: str, authority: dict, scope: Optional[str]) -> str:
    body = {"scope": scope, "archive": archive, "folder": folder, "path": path, "authority": authority}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def propose(archive: Any, slug: Any, sub: Any, authority: Any, call: Callable[[str, dict], dict],
            ctx: Optional[dict] = None, agreed: Optional[str] = None) -> dict:
    """The dry-run plan of the namespaces the deeper path needs (each a request for the person's click, parents first) and its
    fingerprint. Writes nothing. Raises `DeeperPathRefused` for every refusal in the module text, so a refused path has no
    plan and no fingerprint to apply."""
    sp = _sp()
    archive = (sp.check_archive(archive) if isinstance(archive, str) else archive)
    folder = folder_path(archive, slug)
    segs = segments(sub)
    path = folder + "/" + "/".join(segs)
    from physical.app_registry import validate_namespace_path  # noqa: PLC0415
    from physical.standing_rules import namespace_segments  # noqa: PLC0415
    try:
        validate_namespace_path(path)
        namespace_segments(path, "deeper path")
    except ValueError as exc:
        raise DeeperPathRefused(str(exc)) from None
    auth = check_authority(authority, path)
    if auth["verdict"] == "CHANGED" and _norm(agreed) != _norm(path):
        raise DeeperPathRefused(f"the path-authority CHANGED the path (it was {auth['was'][:80]!r}): show the person {path[1:]!r} "
                                "and file it only when they have agreed to that one (agreed=)")
    ctx = dict(ctx or {})
    rows = call("list_namespace_seats", {}).get("namespaces", [])
    base = next((n for n in rows if n["path"] == folder), None)
    blocked = []
    if base is None:
        blocked.append(f"{folder} is not there yet: add the person first (arann org people-plan --add-person)")
    elif base.get("lifecycle") == "archived":
        blocked.append(f"{folder} is archived: a path is not made under it")
    full = pl.plan(_blueprint(path), call, ctx)
    below = [s for s in full["steps"] if s["id"].startswith("ns:") and s["id"][3:].startswith(folder + "/")]
    target = next(s for s in below if s["id"] == "ns:" + path)
    for s in below:                                          # EVERY archived folder on the way: one in the middle hides what is made under it
        if s["state"] == pl.EXISTS and s.get("archived"):
            blocked.append(f"{s['id'][3:]} is archived: a path is not made under it")
    for s in below:                                          # L3: there, but made by whose request? Said, not claimed
        if s["state"] == pl.EXISTS and not s.get("archived"):
            s["made_by"] = _made_by(call, s["id"][3:], rows)
    steps = below
    plan = {**full, "steps": steps, "digest": pl._digest(steps), "summary": pl._summary(steps), "notes": []}
    watched = [folder] + [s["id"][3:] for s in below]       # the folder and every step under it: any of them archived later is drift
    letters = pl.chain_letters(full["steps"], watched)
    want = intent(archive, folder, path, auth, ctx.get("scope"))
    return {"archive": archive, "folder": folder, "path": path, "authority": auth, "fingerprint": pl.make_token(want, letters),
            "intent": want, "chain": letters, "paths": watched, "plan": plan, "blocked": blocked,
            "new": [s["id"][3:] for s in steps if s["state"] != pl.EXISTS],
            "approval": approval_text(path, auth)}


def _made_by(call, path: str, rows: list) -> str:
    """`ours` / `other` / `unknown`: does the existing folder carry the stamp of the request this setup files for it? Read
    through `namespace_request` (the local toolbox has it); where it is missing or fails the answer is `unknown`, never `ours`."""
    try:
        out = call("namespace_request", {"path": path})
    except Exception:  # noqa: BLE001
        return "unknown"
    st = out.get("status") if isinstance(out, dict) else None
    return "ours" if st == "done" else ("other" if st in ("none", "pending") else "unknown")


def approval_text(path: str, authority: dict) -> str:
    """The path-authority's approval, in the skill's own shape, that the person reads before anything is filed."""
    lines = [f"path:     {path[1:]}/"] + [f"{k + ':':<9} {authority[k]}" for k in ("holds", "growth", "scheme", "widest")]
    if authority["verdict"] == "CHANGED":
        lines.insert(1, f"changed:  you asked for {authority['was']}")
    lines.append(f"verdict:  {authority['verdict']}")
    return "\n".join(lines)


def render(proposal: dict) -> str:
    out = [f"a deeper path  (fingerprint {proposal['fingerprint']})", *("  " + ln for ln in proposal["approval"].splitlines())]
    mark = {pl.EXISTS: "exists", pl.READY: "will be filed", pl.DEFERRED: "will be filed", pl.REFUSED: "REFUSED"}
    for s in proposal["plan"]["steps"]:
        word = "ARCHIVED" if s.get("archived") else mark.get(s["state"], s["state"])
        if s["state"] == pl.EXISTS and s.get("made_by") == "other":
            word = "exists (not made by this request)"
        out.append(f"  {s['id'][3:]:<48} {word}")
    out += [f"  BLOCKED  {b}" for b in proposal["blocked"]]
    out.append("  each new folder is made only by your click in the custodian console (a fresh authenticator code); "
               "this command files the request and makes nothing")
    return "\n".join(out)


def _check(p: dict, expect: Optional[str]) -> None:
    seen_intent, seen = pl.split_token(expect)
    if seen_intent != p["intent"]:
        raise DeeperPathRefused(f"the plan is not the one the yes was given to (it is now {p['fingerprint']}, the yes was for "
                                f"{expect or 'nothing'}); plan again, show it, and ask again")
    moved = pl.chain_drift(p["paths"], seen, p["chain"])
    if moved:
        raise DeeperPathRefused("the chain changed since the plan, nothing was filed (" + "; ".join(moved) + "); plan again")
    if p["blocked"]:
        raise DeeperPathRefused("not ready: " + "; ".join(p["blocked"]))
    refused = [s for s in p["plan"]["steps"] if s["state"] == pl.REFUSED]
    if refused:
        raise DeeperPathRefused("the toolbox refuses part of this plan, so nothing is filed: " + "; ".join(
            f"{s['what']} ({pl._why(s.get('dry_run'))})" for s in refused)[:400])


def apply(archive: Any, slug: Any, sub: Any, authority: Any, call: Callable[[str, dict], dict], *, yes: bool,
          expect: Optional[str], agreed: Optional[str] = None, ctx: Optional[dict] = None) -> dict:
    """FILE the deeper path's `create_namespace` request(s) for the person's console click, on their yes and only for the
    fingerprint they were shown. Never makes a namespace. Returns the planner's result plus `fingerprint` and `path`."""
    if yes is not True:
        raise DeeperPathRefused("nothing is filed without the person's yes (--yes)")
    p = propose(archive, slug, sub, authority, call, ctx, agreed)
    _check(p, expect)
    try:
        out = pl.apply(p["plan"], call, yes=True, digest=p["plan"]["digest"], prepare=True)
    except (ValueError, PermissionError) as exc:
        raise DeeperPathRefused(str(exc)) from None
    other = [s["id"][3:] for s in p["plan"]["steps"] if s["state"] == pl.EXISTS and s.get("made_by") == "other"]
    return {**out, "fingerprint": p["fingerprint"], "path": p["path"], "approval": p["approval"], "not_made_by_this_request": other}


__all__ = ["AUTHORITY_FIELDS", "MAX_DEPTH", "VERDICTS", "DeeperPathRefused", "apply", "approval_text", "check_authority",
           "folder_path", "intent", "propose", "render", "segments"]
