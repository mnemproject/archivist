"""Setup's steps 8 and 9: the first people and agents, as a plan of their own, and the hand-over of their invites.

Step 7 (`founding.py`) makes the organization: the root and its namespaces. A template carries no people. Step 8 is
a SEPARATE plan the person says yes to: each person is added to the directory as a pending person
(`directory_add_person`: a name and an email, no address, places them nowhere and grants nothing), then given an invite
(`create_invite`) that carries the custodian's explicit grants (`namespaces`: each namespace and its seat) and binds the
invite to the person (`attach_handle`), so their machine is bound to them when it joins. There are no departments
(actants-and-invites design §0): the namespaces a person gets are exactly the ones named here. Step 9 gives the person
the intake URL and one link per first person, to hand over themselves.

A person is given as `{name, email?, namespaces: [PATH, ...], seat?}` (`seat` is the tier of every namespace named,
`actant` unless said). A spec that still says `department` or `departments` is REFUSED with what to write instead.

It reuses the planner (`plan.py`): the people are put into a copy of the organization's blueprint and the planner's own
steps for them (`person:` and `invite:`) are the plan. Nothing here is a second implementation of adding a person.

THE ORDER IS ENFORCED: people are invited only after the org exists. A namespace an invite grants that is not on the
chain, or is archived, makes the plan `blocked` (it says to run step 7 first) and an apply refuses; the people plan
never makes a namespace itself (that is step 7's yes).

THE FINGERPRINT is what the person's yes is given to: `<intent>.<chain>`. The intent is a hash of the deployment, the
namespaces granted, and each person (key, name, email, the seats); the chain is one letter per namespace granted (`e`
active, `a` archived, `-` not there) as the plan found it, and the apply reads it again and refuses with "the chain
changed since the plan, nothing was done" if a namespace moved (a people apply never changes one). The same people keep
their intent after they are added, so a second apply of the same plan adds
nobody and mints no second link (a person with an OPEN invite is left alone: its link was shown once, and a second
would be a second secret). A different person, seat or namespace has a different fingerprint, and a yes given to the
old one is refused. Nothing here signs by itself: every write is the custodian's, through the toolbox.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from typing import Any, Callable, Optional

from . import blueprint
from . import plan as pl

SEATS = blueprint.TIERS                                     # actant | listener
_KEY = re.compile(r"[^a-z0-9]+")


class PeopleRefused(ValueError):
    """The apply was not made: no yes, a stale fingerprint, the organization not there yet, or a plan the toolbox refuses."""


def person_id_for(scope: Optional[str], key: str) -> str:
    """The same person in the same archive is always the same 32-hex id, so planning again finds them (a retry of
    `directory_add_person` is then a no-op, and a second plan never meets "that email already belongs to someone")."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"mnem-org-people:{scope}:{key}").hex


def normalize_specs(specs: Any) -> list:
    """`[{name, email?, namespaces: [PATH, ...], seat?}]` -> `[{key, name, email, seats: [{path, tier}]}]`.
    Raises `PeopleRefused` listing every problem."""
    problems: list = []
    if not isinstance(specs, list) or not specs:
        raise PeopleRefused("give at least one person: a list of {name, email?, namespaces, seat?}")
    out, keys, emails = [], set(), set()
    for i, s in enumerate(specs):
        here = f"person {i + 1}"
        if isinstance(s, dict) and {"department", "departments"} & set(s):
            problems.append(f"{here} names a department; departments are gone and nothing is granted by placement: "
                            f"write the namespaces their invite grants as `namespaces`, a list of paths like "
                            f"[\"/acme/research\"]")
            continue
        if not isinstance(s, dict) or set(s) - {"key", "name", "email", "namespaces", "seat"}:
            problems.append(f"{here} is {{name, email?, namespaces, seat?}}")
            continue
        name = s.get("name")
        if not (isinstance(name, str) and name.strip()):
            problems.append(f"{here} needs a name")
            continue
        email = s.get("email")
        if email is not None and not (isinstance(email, str) and email.strip()):
            problems.append(f"{here}: email is text")
            continue
        if email and email.strip().lower() in emails:
            problems.append(f"{here}: {email.strip()} is already given for another person")
            continue
        seat = s.get("seat", "actant")
        if seat not in SEATS:
            problems.append(f"{here}: seat is actant or listener")
            continue
        paths = s.get("namespaces")
        if not isinstance(paths, list) or not paths or not all(isinstance(d, str) and d.startswith("/") for d in paths):
            problems.append(f"{here}: `namespaces` lists the namespaces their invite grants, as paths like "
                            f"/acme/research (at least one)")
            continue
        base = s.get("key") or _KEY.sub("-", (name.lower())).strip("-") or "person"
        key, n = base, 1
        while key in keys:
            n += 1
            key = f"{base}-{n}"
        if not blueprint._KEY.fullmatch(key):
            problems.append(f"{here}: {key!r} cannot be a key")
            continue
        keys.add(key)
        if email:
            emails.add(email.strip().lower())
        out.append({"key": key, "name": " ".join(name.split()), "email": email.strip() if email else None,
                    "seats": [{"path": d, "tier": seat} for d in paths]})
    if problems:
        raise PeopleRefused("; ".join(problems))
    return out


def with_people(org_bp: dict, specs: list) -> dict:
    """A copy of the organization's blueprint with `specs` (normalized) as its people. A namespace that is not in the
    blueprint is refused (say it in step 7: the namespaces are the template's, edited there)."""
    paths = {n["path"] for n in org_bp["namespaces"]}
    unknown = sorted({s["path"] for p in specs for s in p["seats"]} - paths)
    if unknown:
        raise PeopleRefused(f"{', '.join(unknown)} is not one of this organization's namespaces "
                            f"({', '.join(sorted(paths))}); add it to the organization first (step 7)")
    bp = copy.deepcopy(org_bp)
    bp["people"] = [{"key": p["key"], "name": p["name"], "first_name": blueprint._split_name(p["name"])[0],
                     "last_name": blueprint._split_name(p["name"])[1], "email": p["email"],
                     "seats": [{"on": {"namespace": s["path"]}, "tier": s["tier"]} for s in p["seats"]],
                     "note": None, "assumption": None} for p in specs]
    return bp


def intent(specs: list, scope: Optional[str] = None) -> str:
    body = {"scope": scope, "people": sorted([[p["key"], p["name"], p["email"],
                                               sorted([s["path"], s["tier"]] for s in p["seats"])] for p in specs])}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def _people_steps(plan: dict) -> dict:
    """The plan with only the people's steps (`person:` and `invite:`): the namespaces are step 7's, never made here."""
    steps = [s for s in plan["steps"] if s["id"].startswith(("person:", "invite:"))]
    return {**plan, "steps": steps, "digest": pl._digest(steps), "summary": pl._summary(steps), "notes": []}


def propose(org_bp: dict, specs: Any, call: Callable[[str, dict], dict], ctx: Optional[dict] = None) -> dict:
    """The dry-run plan for the first people, with its fingerprint and `blocked` (why it cannot be made yet). Writes
    nothing. `ctx` as the planner's (`directory`, `deployment`, `invited_by`, `expires_at`, `keyring_path`, …) plus `scope`."""
    norm = normalize_specs(specs)
    bp = with_people(org_bp, norm)
    ctx = dict(ctx or {})
    scope = ctx.get("scope")
    ctx.setdefault("person_id_for", lambda k: person_id_for(scope, k))
    ctx.setdefault("dedupe_invites", True)
    full = pl.plan(bp, call, ctx)
    by_id = {s["id"]: s for s in full["steps"]}
    blocked = []
    for p in norm:
        for s in p["seats"]:
            ns = by_id.get(f"ns:{s['path']}")
            if ns is None or ns["state"] != pl.EXISTS or ns.get("archived"):
                why = ("is archived: activate it in step 7" if ns and ns.get("archived") else
                       "is not made yet: found the organization in step 7 first")
                blocked.append(f"{s['path']} {why}")
    blocked = sorted(set(blocked))
    for sid, st in by_id.items():                            # an open invite means the person is in the directory already
        if sid.startswith("invite:") and st["state"] == pl.EXISTS and by_id.get("person:" + sid[7:]):
            by_id["person:" + sid[7:]].update(state=pl.EXISTS, why="already in the directory")
    plan = _people_steps(full)
    paths = sorted({s["path"] for p in norm for s in p["seats"]})
    chain = pl.chain_letters(full["steps"], paths)
    want = intent(norm, scope)
    return {"people": norm, "fingerprint": pl.make_token(want, chain), "intent": want, "chain": chain, "paths": paths,
            "plan": plan, "blocked": blocked, "blueprint": bp,
            "root": org_bp["namespaces"][0]["path"] if org_bp["namespaces"] else None}


def apply(org_bp: dict, specs: Any, call: Callable[[str, dict], dict], *, yes: bool, expect: Optional[str],
          ctx: Optional[dict] = None) -> dict:
    """Add the people and file their invites, on the person's yes and only if `expect` is the plan's fingerprint. Plans
    afresh, so a person already added or invited is not done twice. Returns the planner's apply result plus
    `fingerprint` and `invites` (`[{person, invite}]`: what step 9 hands over)."""
    if yes is not True:
        raise PeopleRefused("nobody is added without the person's yes (--yes)")
    p = propose(org_bp, specs, call, ctx)
    seen_intent, seen = pl.split_token(expect)
    if seen_intent != p["intent"]:
        raise PeopleRefused(f"the plan is not the one the yes was given to (it is now {p['fingerprint']}, the yes was "
                            f"for {expect or 'nothing'}); plan again, show it, and ask again")
    moved = pl.chain_drift(p["paths"], seen, p["chain"])
    if moved:
        raise PeopleRefused("the chain changed since the plan, nothing was done (" + "; ".join(moved) + "); plan again, "
                            "show it, and ask again")
    if p["blocked"]:
        raise PeopleRefused("the organization is not ready for these people: " + "; ".join(p["blocked"]))
    plan = p["plan"]
    if not plan["validation"]["ok"]:
        raise PeopleRefused("the people break the seat rules: " + "; ".join(
            v["message"] for v in plan["validation"]["violations"] if v["severity"] == "error")[:400])
    refused = [s for s in plan["steps"] if s["state"] == pl.REFUSED]
    if refused:
        raise PeopleRefused("the toolbox refuses part of this plan, so nobody is added: " + "; ".join(
            f"{s['what']} ({pl._why(s.get('dry_run'))})" for s in refused)[:400])
    try:
        out = pl.apply(plan, call, yes=True, digest=plan["digest"])
    except (ValueError, PermissionError) as exc:
        raise PeopleRefused(str(exc)) from None
    name_of = {f"invite:{x['key']}": x["name"] for x in p["people"]}
    invites = [{"person": name_of.get(r["id"]), "invite": r["invite"], **({"recovered": True} if r.get("recovered") else {})}
               for r in out["results"]
               if r["id"].startswith("invite:") and r.get("invite")]
    return {**out, "fingerprint": p["fingerprint"], "intent": p["intent"], "invites": invites}


def render(proposal: dict) -> str:
    """The plan as the person reads it: who is added where, what each invite carries, what is already done."""
    plan = proposal["plan"]
    lines = [f"people plan: {len(proposal['people'])} in {proposal['root']}  (fingerprint {proposal['fingerprint']})"]
    verb = {pl.READY: "add", pl.DEFERRED: "then", pl.EXISTS: "already there", pl.REFUSED: "REFUSED", pl.SKIPPED: "skip"}
    for s in plan["steps"]:
        extra = f" — {pl._why(s.get('dry_run'))}" if s["state"] == pl.REFUSED else (
            f" — {s['why']}" if s["state"] == pl.EXISTS and s.get("why") else "")
        lines.append(f"  {verb.get(s['state'], s['state']):<14} {s['what']}{extra}")
    for b in proposal["blocked"]:
        lines.append(f"  BLOCKED        {b}")
    if not plan["validation"]["ok"]:
        lines.append("  the people break the seat rules; nothing can be made: " + "; ".join(
            v["message"] for v in plan["validation"]["violations"] if v["severity"] == "error"))
    lines.append("  gives no seat now: a person's seat is made when they join with their invite")
    lines.append("  signs: the custodian key, for each person and each invite (arann sign, or the archivist console's wallet)")
    return "\n".join(lines)


def handover(result: dict, intake_base: str) -> dict:
    """Step 9: the intake URL and one link per first person, to give them yourself. `intake_base` is the intake as the
    people will reach it (`http://intake.local:8000` on this computer). A link is shown once (it is the only secret):
    this reads it from the apply result and keeps nothing."""
    base = intake_base.rstrip("/")
    links = []
    for x in result.get("invites", []):
        path = (x.get("invite") or {}).get("path")
        links.append({"person": x["person"], "link": f"{base}{path}" if path else None,
                      "expires_at": (x.get("invite") or {}).get("expires_at"), "recovered": bool(x.get("recovered"))})
    return {"intake": base, "links": links}


def render_handover(h: dict) -> str:
    lines = [f"the intake: {h['intake']}"]
    for x in h["links"]:
        lines.append(f"  {x['person']}: " + (x["link"] or "(no link was returned: list the invites)")
                     + (f"  (expires {x['expires_at']})" if x.get("expires_at") else "")
                     + ("  (an earlier attempt timed out and made this one; no second link was made. It may have been used or revoked since: check the invites)" if x.get("recovered") else ""))
    lines.append("Give each link to its person yourself. A link is shown once and is the only secret: nobody else "
                 "should see it. To make another, revoke the invite and plan again.")
    return "\n".join(lines)
