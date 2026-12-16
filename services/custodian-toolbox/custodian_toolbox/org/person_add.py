"""N3: adding a person is ONE reviewable plan: the person, their folder, their seat and their invite
(docs/design/archive-setup-and-local-custodian.md §3A.2, build row N3).

THE FOUR PARTS, in the order the person reads them:
  1. `person`   the directory entry: a pending person with a name and an email, granted nothing (`directory_add_person`);
  2. `folder`   their own namespace `/parann/<archive>/<slug>` (`create_namespace`, parent `/parann/<archive>`, made by N1);
  3. `seat`     actant on THAT namespace only: not the parent, not a sibling (the D13 placement rule). It is the grant
                on their invite and is made when they join, so this part is shown, never a call of its own;
  4. `invite`   their link, carrying the handle and the grant (`create_invite`).

The slug is `physical.person_slug`'s (N2): derived from the name or the email, unique under the parent, never reserved.
A collision is PROPOSED a suffix (`ana` then `ana-2`), never overwritten; the person confirms the folder's exact path
(`confirmation_text`) because a slug is permanent. The path, and so the slug, is in the fingerprint.

THE FINGERPRINT is `<intent>.<chain>` as everywhere (`plan.make_token`): the intent hashes the deployment, the person
(name, email) and the folder; the chain is one letter for the parent and one for the folder (`e` there, `-` not there). A
changed plan is refused (`PersonAddRefused`), as is a chain that moved in a way the apply does not itself cause.

TWO WAYS TO RUN IT, and only one of them creates the folder:
  * `mode="prepare"` (the command: `arann org people-apply`): FILES the folder's `create_namespace` for the person's console
    click and makes nothing else. The person and the invite wait for it (their state is `waiting`). After the click, the same
    command again adds the person and files the invite (the folder is then there). Never signs a namespace.
  * `mode="approve"` (after the person's ONE click in the console): needs the console's signed `approval`. It makes every
    part in order, handing the approval (and who the folder is for) to the toolbox's `create_namespace`, which VERIFIES it
    there (A4b: signature under the console-hand key, this plan, 15 minutes, once; see approval.py and folder_gate.py).
    An approval from a standing rule, a chat or any other source is refused with nothing made; `create_namespace` stays
    non-delegable (§7). Guarded: only a DIRECT `create_namespace` call for the folder. Not yet (A4c): the by-hand request route
    (`prepare_namespace` + `approve_request`) and the `invite` seat are reachable with the bearer token alone. This module checks only what needs no key (the approval's form, and that it names this plan), so a
    wrong approval fails early with a plain message; the toolbox is the check.

WHOSE FOLDER IT IS: the folder's request is bound to the PERSON (`owner_key`: archive, name, email), not only to the path.
The request uuid the setup files and the namespace is made under is a function of the path AND that owner, so a folder made
for Ana Lee is never Ana Park's: for her it is a TAKEN slug and the next free one is proposed. A folder counts as the
person's own only when `namespace_request` (called with the owner) says `done`; where the toolbox has no such read, or it
fails, the plan is REFUSED with that said, never guessed (the local arann toolbox has it; the cloud one does not yet).

THE APPROVAL (`mode="approve"`) is the console's SIGNED approval, VERIFIED BY THE TOOLBOX (A4b, `approval.py`,
`folder_gate.py`): HMAC-signed under the console-hand key (shared only by the console and the hand, not the bearer token),
bound to the plan's fingerprint (the toolbox recomputes the plan's intent from the person and the folder) and the four
parts, good for 15 minutes, and spent once the folder is made. A missing, unsigned, altered, stale, replayed or other-plan
approval is refused by the toolbox's direct `create_namespace` with nothing made, whoever calls it. The by-hand request route
and the invite's seat are NOT yet verified (A4c).

RESUMABLE AND IDEMPOTENT: the apply plans afresh and the tools are idempotent (the person's id is a function of the
archive and the slug), so a part that failed is retried from there and what landed is skipped; a second run of a finished
plan makes nothing (the person has an open invite, the folder is there).
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any, Callable, Optional

from . import approval as appr
from . import blueprint
from . import people as ppl
from . import plan as pl

#: who may carry a person-add out with the namespace made (after the console's one click)
APPROVER = "console"
#: the read that says whether the folder's request (the setup's own, by its deterministic uuid) has been carried out
REQUEST_STATUS = "namespace_request"
#: the statuses of a request still open (the same three as arann's `OPEN_REQUEST_STATUSES`)
OPEN_STATUSES = ("pending", "in_progress", "routed")
PARTS = ("person", "folder", "seat", "invite")


class PersonAddRefused(ValueError):
    """The plan or the apply was not made; the message is what the chat tells the person."""


def owner_key(archive: str, name: str, email: Optional[str]) -> str:
    """Who a folder is made for: the same person (archive, name, email, case folded) always has the same key, another never."""
    # the email is folded as the directory folds it (`normalize_email`: strip, lower-case); the name only by whitespace, since
    # the directory keeps a name's case: two names that differ in case are two people, so one never takes the other's folder
    body = json.dumps([archive, " ".join(unicodedata.normalize("NFKC", name).split()), (email or "").strip().lower()])
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def legacy_owner_key(archive: str, name: str, email: Optional[str]) -> str:
    """The key N3 first shipped (#1533): the name lower-cased and no NFKC. A folder filed or made under it still belongs to
    the person, so `propose` looks under it too (new key first) and adopts it."""
    body = json.dumps([archive, " ".join(name.split()).lower(), (email or "").strip().lower()])
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _owned(call: Callable, owner: str) -> Callable:
    """`call` with the owner added to the three calls that name a folder's request, so the request uuid is the person's."""
    def wrapped(tool: str, params: dict) -> dict:
        if tool in (pl.FILE_NAMESPACE, REQUEST_STATUS, "create_namespace"):
            params = {**params, "owner": owner}
        return call(tool, params)
    return wrapped


def _slug_mod():
    from physical import person_slug  # noqa: PLC0415 — pure
    return person_slug


def _taken(call: Callable, parent: str) -> list:
    """The slugs already under `parent`, read from the chain (archived ones too: they still hold their path)."""
    rows = call("list_namespace_seats", {}).get("namespaces", [])
    return sorted(n["path"][len(parent) + 1:] for n in rows
                  if n["path"].startswith(parent + "/") and "/" not in n["path"][len(parent) + 1:])


def _pending(call: Callable, parent: str) -> list:
    """The slugs under `parent` whose folder is FILED for a click and not made yet (an open `create_namespace` request in the
    book), as `[(slug, request_uuid)]`. FAILS CLOSED: a toolbox that cannot list its requests (the request processor is
    down, say) means a duplicate slug cannot be ruled out, so the plan is refused with a message to try again."""
    try:
        rows = call("open_namespace_requests", {}).get("requests")
        if not isinstance(rows, list):
            raise ValueError("no list of requests came back")
    except Exception as exc:  # noqa: BLE001 — any failure of the read refuses the plan; nothing is guessed
        raise PersonAddRefused("cannot check the folder requests already filed, so a name taken by another person cannot be ruled "
                               f"out ({type(exc).__name__}: {str(exc)[:120]}). Nothing was planned: try again in a moment, once the "
                               "request processor answers") from None
    out = []
    for r in rows:
        path = str(r.get("target") or "")
        if (r.get("kind") == "create_namespace" and r.get("status") in OPEN_STATUSES and path.startswith(parent + "/")
                and "/" not in path[len(parent) + 1:]):
            out.append((path[len(parent) + 1:], str(r.get("uuid") or "")))
    return sorted(out)


def _slug_for(archive: str, name: str, email: Optional[str], slug: Optional[str], taken: list,
              mine: Callable[[str], bool]) -> tuple:
    """`(slug, taken_without_it)`. A slug already under the parent is the person's OWN folder only when `mine(slug)` says
    its request was this setup's and has been carried out (a RESUME after the click: the person is not given a new
    folder, and never someone else's). Any other taken slug is a collision."""
    sp = _slug_mod()
    try:
        want = slug or sp.derive_slug(email or name)
        if want in taken and mine(want):
            return want, [t for t in taken if t != want]
        if slug:                                            # the person typed or confirmed one: every rule, no quiet fix
            sp.check_slug(slug, taken)
            return slug, taken
        return sp.propose_slug(email or name, taken), taken  # derived, with the next free suffix on a collision
    except sp.SlugRefused as exc:
        hint = ""
        if slug:
            try:
                hint = f" It could be {sp.propose_slug(slug, taken)!r}."
            except sp.SlugRefused:
                pass
        raise PersonAddRefused(f"{exc}.{hint}".replace("..", ".")) from None


def _blueprint(archive: str, path: str, name: str, email: Optional[str], key: str) -> dict:
    parts = path.strip("/").split("/")                      # parann / <archive> / <slug>
    return blueprint.normalize({
        "blueprint": 2, "name": "person-add", "org": {"root": "/" + parts[0], "display": "Parann"},
        "namespaces": [{"name": parts[1], "children": [{"name": parts[2], "display": name}]}],
        "people": [{"key": key, "name": name, **({"email": email} if email else {}),
                    "seats": [{"on": {"namespace": path}, "tier": "actant"}]}]})


def intent(archive: str, name: str, email: Optional[str], path: str, scope: Optional[str],
           expires_at: Optional[str] = None) -> str:
    """The plan's intent (the fingerprint's prefix), a CONTRACT the console recomputes from the plan JSON alone:
    `sha256(json.dumps(body, sort_keys=True))` with the DEFAULT separators (`", "` between items, `": "` after a key; NOT
    compact) and `ensure_ascii=True` (every non-ASCII character is `\\uXXXX`), UTF-8 bytes, first 16 hex characters. `body` is
    `{scope, archive, name, email, folder, expires_at}`: `scope` is the deployment, `email` is `str.lower()` (NOT `casefold()`:
    `ß` stays `ß`) of the email or "", `folder` has its leading slash, `expires_at` is a `...Z` UTC string or null."""
    body = {"scope": scope, "archive": archive, "name": name, "email": (email or "").lower(), "folder": path,
            "expires_at": expires_at}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def propose(archive: Any, person: dict, call: Callable[[str, dict], dict], ctx: Optional[dict] = None) -> dict:
    """The dry-run plan of the four parts and its fingerprint. Writes nothing. `person`: `{name, email?, slug?}`.
    `blocked` says why it cannot be made yet (the parent folder is not there: set the archive up first, N1)."""
    sp = _slug_mod()
    try:
        archive = sp.check_archive(archive)
        parent = sp.parent_path(archive)
    except sp.SlugRefused as exc:
        raise PersonAddRefused(str(exc)) from None
    if not isinstance(person, dict) or set(person) - {"name", "email", "slug"}:
        raise PersonAddRefused("a person is {name, email?, slug?}")
    name = " ".join(str(person.get("name") or "").split())
    if not name:
        raise PersonAddRefused("a person needs a name")
    email = person.get("email")
    if email is not None and not (isinstance(email, str) and email.strip()):
        raise PersonAddRefused("the email is text")
    email = email.strip() if email else None
    owner = owner_key(archive, name, email)
    old = legacy_owner_key(archive, name, email)
    raw = call
    call = _owned(raw, owner)
    taken = _taken(call, parent)
    adopted: dict = {}                                      # slug -> the owner key its folder's request was filed under

    def status(slug_: str, who: str) -> dict:
        try:
            return _owned(raw, who)(REQUEST_STATUS, {"path": f"{parent}/{slug_}"})
        except Exception as exc:  # noqa: BLE001
            return {"status": "failed", "reason": f"{type(exc).__name__}: {str(exc)[:120]}"}

    def mine(slug_: str) -> bool:                           # the folder was made FOR THIS PERSON (their request, carried out)
        out = status(slug_, owner)
        st = out.get("status") if isinstance(out, dict) else None
        if st in ("failed", "refused", "routed", "error", None):
            raise PersonAddRefused(f"{parent}/{slug_} is already taken and this toolbox cannot say whom it was made for "
                                   f"({REQUEST_STATUS} is missing or failed: {(out or {}).get('reason') if isinstance(out, dict) else out}); "
                                   "nothing is guessed: pick another folder name, or use the local toolbox")
        if st != "done" and old != owner:                   # made under the key #1533 used: still theirs
            if (status(slug_, old) or {}).get("status") == "done":
                adopted[slug_] = old
                return True
        return st == "done"
    slug, taken = _slug_for(archive, name, email, person.get("slug"), taken, mine)
    path = sp.person_namespace_path(archive, slug, taken)
    if slug in adopted:
        owner = adopted[slug]
    elif old != owner and path not in {f"{parent}/{t}" for t in taken}:
        # not made yet: a request already FILED under the old key (not yet clicked) is still theirs; filing another would orphan it
        if (status(slug, owner) or {}).get("status") not in OPEN_STATUSES and (status(slug, old) or {}).get("status") in OPEN_STATUSES:
            owner = old
    for held, _rid in _pending(raw, parent):                # two people planned before either folder exists: one slug, one person
        if held == slug and status(held, owner).get("status") not in OPEN_STATUSES:      # not their own filed request
            raise PersonAddRefused(f"{parent}/{slug} is already filed for another person and is waiting for its click, so it "
                                   f"cannot be planned for {name} as well. Pick another folder name (--slug, for example "
                                   f"{sp.propose_slug(slug, [t for t in taken] + [slug])!r}) or wait for that click")
    call = _owned(raw, owner)
    ctx = dict(ctx or {})
    scope = ctx.get("scope")
    ctx.setdefault("person_id_for", lambda k: ppl.person_id_for(scope, k))
    ctx.setdefault("dedupe_invites", True)
    bp = _blueprint(archive, path, name, email, slug)
    full = pl.plan(bp, raw, ctx)
    by_id = {s["id"]: s for s in full["steps"]}
    folder, person_step, invite = by_id["ns:" + path], by_id["person:" + slug], by_id.get("invite:" + slug)
    blocked = []
    if by_id.get("ns:" + parent, {}).get("state") != pl.EXISTS:
        blocked.append(f"{parent} is not there yet: set the archive up first (arann first-user plan <archive> --name <name>)")
    if folder["state"] == pl.EXISTS and folder.get("archived"):
        blocked.append(f"{path} is archived and is not made again: pick another folder name")
    if invite is not None and invite["state"] == pl.EXISTS and person_step["state"] != pl.EXISTS:
        person_step.update(state=pl.EXISTS, why="already in the directory")
    for s in (person_step, invite):                         # they wait for the folder: made with it, never before it
        if s is not None:
            s["depends"] = sorted(set(s.get("depends") or []) | {folder["id"]})
    steps = [folder, person_step] + ([invite] if invite is not None else [])
    plan = {**full, "steps": steps, "digest": pl._digest(steps), "summary": pl._summary(steps), "notes": []}
    letters = pl.chain_letters(full["steps"], [parent, path])
    expires_at = ctx.get("expires_at")                      # exactly what `intent` hashes: a string or null
    if expires_at is not None and not (isinstance(expires_at, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", expires_at)):
        raise PersonAddRefused("the invite expiry is a UTC time like 2026-12-21T10:00:00Z, or none")
    want = intent(archive, name, email, path, scope, expires_at)
    return {"archive": archive, "owner": owner, "person": {"name": name, "email": email, "slug": slug, "key": slug}, "path": path,
            "parent": parent, "taken": taken, "fingerprint": pl.make_token(want, letters), "intent": want, "expires_at": expires_at,
            "chain": letters, "paths": [parent, path], "plan": plan, "blocked": blocked, "blueprint": bp,
            "confirmation": sp.confirmation_text(archive, slug, taken), "parts": parts(plan, path, slug)}


def parts(plan: dict, path: str, slug: str, results: Optional[list] = None) -> list:
    """The four parts and where each stands, in the order the person reads them: `[{part, what, state}]`. `state`: `done`
    (made or already there), `filed` (the folder, for the click), `waiting`, `ready` (will be made), `failed`."""
    got = {r["id"]: r for r in (results or [])}
    by = {s["id"]: s for s in plan["steps"]}

    def state(sid: str) -> str:
        r = got.get(sid)
        if r is not None:
            return {"done": "done", pl.EXISTS: "done", "already": "done", "filed": "filed", pl.WAITING: "waiting",
                    pl.REFUSED: "failed", "not_run": "waiting"}.get(r["state"], r["state"])
        s = by.get(sid)
        return "done" if s and s["state"] == pl.EXISTS else ("ready" if s else "waiting")

    inv = state("invite:" + slug)
    return [{"part": "person", "what": f"add {by['person:' + slug]['params'].get('first_name', slug)} to the directory "
             "(pending, granted nothing)", "state": state("person:" + slug)},
            {"part": "folder", "what": f"make their folder {path}/", "state": state("ns:" + path)},
            {"part": "seat", "what": f"actant of {path} only (not the parent, not a sibling), given when they join",
             "state": "done" if inv == "done" else ("failed" if inv == "failed" else "waiting")},
            {"part": "invite", "what": "make their invite, carrying their handle and that seat", "state": inv}]


def _check(p: dict, expect: Optional[str], error=PersonAddRefused) -> None:
    seen_intent, seen = pl.split_token(expect)
    if seen_intent != p["intent"]:
        raise error(f"the plan is not the one the yes was given to (it is now {p['fingerprint']}, the yes was for "
                    f"{expect or 'nothing'}); plan again, show it, and ask again")
    moved = pl.chain_drift(p["paths"], seen, p["chain"])
    if moved:
        raise error("the chain changed since the plan, nothing was done (" + "; ".join(moved) + "); plan again, show it, "
                    "and ask again")
    if p["blocked"]:
        raise error("not ready: " + "; ".join(p["blocked"]))
    plan = p["plan"]
    if not plan["validation"]["ok"]:
        raise error("the person breaks the seat rules: " + "; ".join(
            v["message"] for v in plan["validation"]["violations"] if v["severity"] == "error")[:400])
    refused = [s for s in plan["steps"] if s["state"] == pl.REFUSED]
    if refused:
        raise error("the toolbox refuses part of this plan, so nothing is made: " + "; ".join(
            f"{s['what']} ({pl._why(s.get('dry_run'))})" for s in refused)[:400])


def _approved(call: Callable, approval: dict, person: dict) -> Callable:
    """`call` with the console's approval and who the folder is for added to every `create_namespace`: the toolbox verifies
    them there (a dry run ignores them; it writes nothing)."""
    def wrapped(tool: str, params: dict) -> dict:
        if tool == "create_namespace":
            params = {**params, "approval": approval, "person": person}
        return call(tool, params)
    return wrapped


def apply(archive: Any, person: dict, call: Callable[[str, dict], dict], *, yes: bool, expect: Optional[str],
          mode: str = "prepare", approval: Optional[dict] = None, ctx: Optional[dict] = None) -> dict:
    """Make what the plan shows, on the person's yes and only if `expect` is its fingerprint (see the module text for the
    two modes). Plans afresh, so what is done is skipped. Returns the planner's result plus `fingerprint`, `parts` (each
    part's state), `path`, `invites` (what the hand-over gives) and `warnings` (a part was made but needs a look: the
    invite link is still in `invites`)."""
    if yes is not True:
        raise PersonAddRefused("nobody is added without the person's yes (--yes)")
    if mode not in ("prepare", "approve"):
        raise PersonAddRefused(f"mode is prepare or approve, not {mode!r}")
    if mode == "approve":                                   # early, with no key: a form or archive the toolbox would refuse
        appr.check_form(approval, deployment=str(archive))
    p = propose(archive, person, call, ctx)
    _check(p, expect)
    if mode == "approve":                                   # and that it names THIS plan; the toolbox verifies the rest
        appr.bind_plan(approval, fingerprint=p["fingerprint"])
        call = _approved(call, approval, {"name": p["person"]["name"], "email": p["person"]["email"],
                                                                 "expires_at": (ctx or {}).get("expires_at")})
    call = _owned(call, p["owner"])
    try:
        out = pl.apply(p["plan"], call, yes=True, digest=p["plan"]["digest"], prepare=(mode == "prepare"))
    except (ValueError, PermissionError) as exc:
        raise PersonAddRefused(str(exc)) from None
    slug = p["person"]["slug"]
    invites = [{"person": p["person"]["name"], "invite": r["invite"], **({"recovered": True} if r.get("recovered") else {})}
               for r in out["results"] if r["id"].startswith("invite:") and r.get("invite")]
    warnings = [f"{r['id']}: {r['warning']}" for r in out["results"] if r.get("warning")]
    return {**out, "fingerprint": p["fingerprint"], "intent": p["intent"], "path": p["path"], "invites": invites,
            "warnings": warnings, "parts": parts(p["plan"], p["path"], slug, out["results"])}


def render(proposal: dict) -> str:
    """The sheet the person reads once: the four parts, the folder's confirmation, and what is not done by this command."""
    lines = [f"add {proposal['person']['name']}  (fingerprint {proposal['fingerprint']})", f"  {proposal['confirmation']}"]
    mark = {"done": "done", "ready": "will make", "filed": "filed", "waiting": "after your click", "failed": "REFUSED"}
    for x in proposal["parts"]:
        lines.append(f"  {x['part']:<8} {mark.get(x['state'], x['state']):<16} {x['what']}")
    for b in proposal["blocked"]:
        lines.append(f"  BLOCKED  {b}")
    lines.append("  the folder is made only by your click in the custodian console (a fresh authenticator code); "
                 "this command files it and makes nothing else until then")
    return "\n".join(lines)


__all__ = ["APPROVER", "PARTS", "PersonAddRefused", "apply", "intent", "owner_key", "parts", "propose", "render"]
