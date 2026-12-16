"""P1b: `arann first-user plan|apply <archive> --name NAME`: the first Reading Room user, as ONE fingerprinted plan
(docs/design/archive-setup-and-local-custodian.md §3 steps 3 to 7, build row P1b).

It COMPOSES what is already built and invents no path of its own:

  1. `namespaces`  the archive's default parents (N1: `founding` with the `blank` template, its org root DROPPED, and `archive=`),
                   FILED for the person's console click; this command never makes one. There is NO org root `/<archive>`:
                   the layout starts at `/kilai`, `/parann`, `/apps` and `/system/services`. An archive that already has
                   that root keeps it; the plan neither lists, files, nor checks it
  2. `repo`        the book `kilai/<archive>` (purpose `code`): made by the person's console click once its namespace is
                   there, then initialised by the person's own Reading Room (§3.1). NOT made by this command: a plan row
                   with its own state, never a call
  3. `person`, `folder`, `seat`, `invite`   N3's `person_add`: the person, `parann/<archive>/<slug>/`, their seat on that
                   folder only, their invite (filed or made exactly as `arann org people-apply --add-person` does)
  4. `intake`      the link, shown once at the end of the run that makes the invite (`people.handover`), on the person's OWN
                   terminal only (the command refuses to make the invite when its output is not a terminal); nothing keeps it

THE FINGERPRINT is `<intent>.<chain>`: the intent hashes the deployment, the namespaces' intent, the person-add intent and the
repo's path; the chain is the namespaces' letters and then the person-add's (one per path), so a chain that moved in a way the
apply does not itself cause is refused, and a click in between (a `-` becoming `e`) is not drift. The same yes therefore stays
good across the clicks.

IDEMPOTENT AND RESUMABLE: it plans afresh each run. Run 1 files the namespaces; after the person's clicks, run 2 files the
person's folder; after that click, run 3 adds the person and makes the invite. A run with nothing to do makes nothing and
shows no second link.

NEVER SIGNS A NAMESPACE, SPENDS OR TOUCHES THE CLOUD: the only namespace tool it calls is the FILING one (`prepare`), the
person is added and the invite made only when their folder is already there (a toolbox write the person's yes covers), and no
`create_book` is sent at all.

THE ARCHIVE'S NAME is checked before anything: one lower-case word (letters, digits and `-`, starting with a letter), so no
path separator, dot, space or capital; at least two characters; not only digits; not a reserved word (`kilai`, `parann`,
`apps`, `system`, ...); not the same as another deployment on this machine apart from case (`Home` beside `home`); and no
look-alike: letters of another script, full-width or zero-width characters (`kіlai` with a Cyrillic i), a symbol standing for a letter (`k!lai`), or a spelling whose
SKELETON equals a reserved word's or another deployment's (`ki1ai`, `ki-lai`, `kllai`, `horne`, `hom3`: digits, hyphens and
shapes such as `rn` for `m` are folded; ordinary names with digits such as `k8s` pass).

THE PERSON'S EMAIL is lower-cased once at the door: what the sheet shows, the fingerprint hashes and the directory and invite
receive is the same string, so a yes for one spelling is never applied with another.
"""
from __future__ import annotations

import hashlib
import json
import copy
import re
from pathlib import Path
from typing import Any, Callable, Optional

from custodian_toolbox.org import founding, people, templates
from custodian_toolbox.org import person_add as pa
from custodian_toolbox.org import plan as pl

from .manifest import valid_deployment

TEMPLATE = "blank"
PARTS = ("namespaces", "repo", "person", "folder", "seat", "invite", "intake")


class FirstUserRefused(ValueError):
    """The plan or the apply was not made; the message is what the chat tells the person."""


#: Windows device names: a folder of this name cannot be made on every machine this archive may be moved to
DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))})
#: the whole name, with `fullmatch` (the manifest's own pattern ends in `$`, which lets a trailing newline through)
_WORD = re.compile(r"[a-z][a-z0-9-]*")


#: symbols that stand for a letter (`@` for `a`, `$` for `s`, `!` and `|` for `i` or `l`, `+` for `t`): refused outright
_SYMBOL_FOR = {"@": "a", "$": "s", "!": "il", "|": "il", "+": "t"}
#: what each character is folded to in a name's SKELETON: the digits and letters that look alike become one
_FOLD = str.maketrans({"0": "o", "1": "l", "i": "l", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b"})


def skeleton(name: str) -> str:
    """What a name LOOKS like: hyphens dropped, `1`, `l` and `i` the same letter, `0` and `o` the same, the other stand-in
    digits (`3 4 5 7 8`) as the letters they imitate, then `rn` as `m` and `vv` as `w`. Two different names with one skeleton
    can be mistaken for each other (`ki1ai`, `ki-lai`, `kllai` for `kilai`; `horne` for `home`; `hom3` for `home`)."""
    return name.replace("-", "").translate(_FOLD).replace("rn", "m").replace("vv", "w")


def _check_look_alike(name: str, existing: Any, reserved: Any) -> None:
    """Refuse a NEW name whose skeleton equals that of a reserved word or of an archive already known on this machine, though
    the name is not the same. Ordinary names with digits (`k8s`, `mp3player`, `catalog4u`) pass: they resemble nothing."""
    mine = skeleton(name)
    for word in sorted((set(reserved) | set(existing)) - {name}):
        if skeleton(word) == mine:
            raise FirstUserRefused(f"{name[:30]!r} is a look-alike of {word!r} (it reads the same at a glance): pick another")


def existing_deployments(home: Any) -> list:
    """The deployments already on this machine: folders under `home` that hold an `arann/arann.yaml`."""
    try:
        return sorted(p.name for p in Path(home).iterdir() if (p / "arann" / "arann.yaml").is_file())
    except OSError:
        return []


def check_name(name: Any, existing: Any = ()) -> str:
    """The archive's name, or `FirstUserRefused` saying why not. `existing` is the other deployments on this machine."""
    from custodian_toolbox.org import defaults  # noqa: PLC0415
    if not isinstance(name, str) or not name:
        raise FirstUserRefused("the archive must be named: say its name (one lower-case word)")
    for ch, what in (("/", "a path separator"), ("\\", "a path separator"), (".", "a dot"), (" ", "a space")):
        if ch in name:
            raise FirstUserRefused(f"the archive's name is one word, not a path: {name[:30]!r} has {what}")
    if any(ch in _SYMBOL_FOR for ch in name):
        raise FirstUserRefused(f"{name[:30]!r} has a symbol that stands for a letter (a look-alike): an archive's name is "
                               "lower-case letters, digits and '-'")
    if not name.isascii():
        raise FirstUserRefused(f"{name[:30]!r} has characters outside a to z (letters of another script, full-width or "
                               "zero-width characters can look like Latin ones: a look-alike): an archive's name is "
                               "lower-case letters a to z, digits and '-'")
    if not (_WORD.fullmatch(name) and valid_deployment(name)):
        raise FirstUserRefused(f"{name[:30]!r}: an archive's name is lower-case letters, digits and '-', starting with a letter")
    if len(name) < 2:
        raise FirstUserRefused(f"{name!r} is a single letter: an archive's name is at least two characters")
    if name.endswith("-"):
        raise FirstUserRefused(f"{name[:30]!r} must not end with a hyphen")
    if "--" in name:
        raise FirstUserRefused(f"{name[:30]!r} must not hold a double hyphen")
    if name in DEVICE_NAMES:
        raise FirstUserRefused(f"{name!r} is a device name on some systems and cannot name an archive: pick another")
    try:
        defaults.archive_name(name)                       # reserved words, digits only, the namespace-segment rules
    except ValueError as exc:
        raise FirstUserRefused(str(exc)) from None
    from physical import person_slug  # noqa: PLC0415 — pure
    _check_look_alike(name, existing, person_slug.RESERVED_SLUGS)
    for other in existing:
        if other != name and other.lower() == name.lower():
            raise FirstUserRefused(f"{name!r} differs only in case from the deployment {other!r} on this machine: pick another")
    return name


def _org_blueprint(archive: str) -> dict:
    """The `blank` template with its org root `/<archive>` DROPPED, plus the archive's default namespaces: the layout starts
    at `/kilai`, `/parann`, `/apps` and `/system/services`."""
    bp = copy.deepcopy(templates.instantiate(TEMPLATE, root=archive))
    root = bp["org"]["root"]
    bp["namespaces"] = [n for n in bp["namespaces"] if n["path"] != root and not n["path"].startswith(root + "/")]
    bp["org"] = {**bp["org"], "root": None}
    return founding.with_defaults(bp, archive)


def _person(person: Any) -> Any:
    """The person with the email lower-cased once, so what is shown, hashed and made is one spelling."""
    if isinstance(person, dict) and isinstance(person.get("email"), str):
        return {**person, "email": person["email"].strip().lower() or None}
    return person


def _intent(deployment: str, org: dict, person: dict, repo: str) -> str:
    body = {"scope": deployment, "namespaces": org["intent"], "person": person["intent"], "repo": repo}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def _exists(plan: dict, path: str) -> bool:
    return any(s["id"] == "ns:" + path and s["state"] == pl.EXISTS for s in plan["steps"])


def _parent_there(one: dict) -> bool:
    """The person's parent folder (`parann/<archive>`) is an active namespace: the first letter of person-add's chain."""
    return one["chain"][:1] == "e"


def makes_invite(p: dict) -> bool:
    """This run would make the invite, so print its link: the person's OWN folder is there (made, by the click) and the invite
    is not made yet. A run that only files the namespaces or the folder makes no invite and shows no link."""
    state = {x["part"]: x["state"] for x in p["person_add"]["parts"]}
    return state.get("folder") == "done" and state.get("invite") != "done"


def propose(deployment: Any, person: dict, call: Callable[[str, dict], dict], ctx: Optional[dict] = None, *,
            existing: Any = ()) -> dict:
    """The dry-run plan and its fingerprint. Writes nothing. `person`: `{name, email?, slug?}`."""
    name = check_name(deployment, existing)
    person = _person(person)
    ctx = dict(ctx or {"scope": name})
    try:
        org = founding.propose_blueprint(_org_blueprint(name), call, ctx)
        one = pa.propose(name, person, call, ctx)
    except (pa.PersonAddRefused, founding.FoundingRefused) as exc:
        raise FirstUserRefused(str(exc)) from None
    repo = f"/kilai/{name}"
    missing = [s["id"][3:] for s in org["plan"]["steps"] if s["id"].startswith("ns:") and s["state"] != pl.EXISTS]
    parent_ok = _parent_there(one)
    blocked = [b for b in one["blocked"] if parent_ok or not b.startswith(one["parent"] + " is not there")]
    if not org["plan"]["validation"]["ok"]:
        blocked.append("the default namespaces break the seat rules")
    blocked += [f"{path} is archived and is not made again: activate it in the console first"      # archived reads as made
                for path, letter in zip(org["paths"], org["chain"]) if letter == "a"]
    letters, intent = org["chain"] + one["chain"], _intent(name, org, one, repo)
    paths = list(org["paths"]) + list(one["paths"])
    listed = [{"path": s["id"][3:], "state": ("archived" if s.get("archived") else "done") if s["state"] == pl.EXISTS else "will file"}
              for s in org["plan"]["steps"] if s["id"].startswith("ns:")]
    return {"archive": name, "namespaces_listed": listed, "person": one["person"], "path": one["path"], "repo": repo, "namespaces": org, "person_add": one,
            "missing": missing, "intent": intent, "chain": letters, "paths": paths,
            "fingerprint": pl.make_token(intent, letters), "blocked": blocked,
            "confirmation": one["confirmation"], "parts": parts(org, one, repo)}


def parts(org: dict, one: dict, repo: str, results: Optional[dict] = None) -> list:
    """The seven parts and where each stands: `[{part, what, state}]`; `state` is `done`, `ready` (this command will file or
    make it), `filed` (filed for your click), `console` (made by your click, not by this command) or `waiting`."""
    results = results or {}
    ns_done = not [s for s in org["plan"]["steps"] if s["id"].startswith("ns:") and s["state"] != pl.EXISTS]
    parent_ok = _parent_there(one)
    ns = "done" if ns_done else results.get("namespaces", "ready")
    repo_state = "console" if _exists(org["plan"], repo) else "waiting"
    got = {x["part"]: x["state"] for x in one["parts"]}
    gated = (lambda s: "waiting" if not parent_ok and s in ("ready", "waiting") else s)
    return [{"part": "namespaces", "what": "the namespaces listed below, filed for your click", "state": ns},
            {"part": "repo", "what": f"the repo book {repo.lstrip('/')} (purpose code): made by your console click once its "
             "namespace is there, then initialised by the person's own Reading Room. This command makes no book",
             "state": repo_state},
            *[{"part": x["part"], "what": x["what"], "state": gated(got[x["part"]])} for x in one["parts"]],
            {"part": "intake", "what": "the intake link, shown once when the invite is made", "state": results.get("intake", "waiting")}]


def _check(p: dict, expect: Optional[str]) -> None:
    seen_intent, seen = pl.split_token(expect)
    if seen_intent != p["intent"]:
        raise FirstUserRefused(f"the plan is not the one the yes was given to (it is now {p['fingerprint']}, the yes was for "
                               f"{expect or 'nothing'}); plan again, show it, and ask again")
    moved = pl.chain_drift(p["paths"], seen, p["chain"])
    if moved:
        raise FirstUserRefused("the chain changed since the plan, nothing was done (" + "; ".join(dict.fromkeys(moved)) + "); plan again, "
                               "show it, and ask again")
    if p["blocked"]:
        raise FirstUserRefused("not ready: " + "; ".join(p["blocked"]))


def apply(deployment: Any, person: dict, call: Callable[[str, dict], dict], *, yes: bool, expect: Optional[str],
          ctx: Optional[dict] = None, existing: Any = ()) -> dict:
    """On the person's yes, bound to the fingerprint: FILE the namespaces; and, only when the person's parent folder is there,
    file their folder, then (after that click) add the person and make the invite. Makes no namespace and no book."""
    if yes is not True:
        raise FirstUserRefused("nothing is made without the person's yes (--yes)")
    person = _person(person)
    p = propose(deployment, person, call, ctx, existing=existing)
    _check(p, expect)
    name, ctx = p["archive"], dict(ctx or {"scope": p["archive"]})
    res: dict = {}
    try:
        if p["missing"]:
            org = founding.apply_blueprint(_org_blueprint(name), call, yes=True, expect=p["namespaces"]["fingerprint"], ctx=ctx,
                                           prepare=True)
            res["org"] = org
            res["namespaces"] = "filed"
            if org["status"] == "stopped":
                raise FirstUserRefused("stopped at " + str([r for r in org["results"] if r["state"] == "refused"][0]["id"]))
        one = None
        if _parent_there(p["person_add"]):
            one = pa.apply(name, {**person, "slug": p["person"]["slug"]}, call, yes=True, expect=p["person_add"]["fingerprint"],
                           mode="prepare", ctx=ctx)
    except (founding.FoundingRefused, pa.PersonAddRefused, ValueError, PermissionError) as exc:
        if isinstance(exc, FirstUserRefused):
            raise
        raise FirstUserRefused(str(exc)) from None
    invites = (one or {}).get("invites", [])
    if one is not None:
        invite_done = {x["part"]: x["state"] for x in one["parts"]}.get("invite") == "done"
        res["intake"] = "done" if invites else ("earlier" if invite_done else "waiting")
    after = dict(p["person_add"], parts=(one or {}).get("parts", p["person_add"]["parts"]))
    return {"status": (one or {}).get("status", "waiting"), "fingerprint": p["fingerprint"], "path": p["path"],
            "repo": p["repo"], "invites": invites, "warnings": (one or {}).get("warnings", []), "results": (one or {}).get("results", []),
            "parts": parts(p["namespaces"], after, p["repo"], res), "person_result": one}


def render(p: dict) -> str:
    """The sheet the person reads once."""
    mark = {"done": "done", "ready": "will make", "filed": "filed", "console": "your click", "waiting": "after your click", "earlier": "shown once, earlier"}
    lines = [f"first user {p['person']['name']} in {p['archive']}  (fingerprint {p['fingerprint']})", f"  {p['confirmation']}"]
    for x in p["parts"]:
        word = "will file" if x["state"] == "ready" and x["part"] in ("namespaces", "folder") else mark.get(x["state"], x["state"])
        lines.append(f"  {x['part']:<11} {word:<17} {x['what']}")
        if x["part"] == "namespaces":
            lines += [f"      {n['path']:<20} {'will file' if n['state'] == 'will file' else n['state']}" for n in p["namespaces_listed"]]
    for b in p["blocked"]:
        lines.append(f"  BLOCKED  {b}")
    lines.append("  every namespace and the repo book are made only by your click in the custodian console (a fresh "
                 "authenticator code); this command files them and makes none")
    lines.append("  the intake link is printed once, only in YOUR OWN terminal: run the apply command there yourself; an "
                 "assistant never shows it or asks for it in the chat")
    return "\n".join(lines)


__all__ = ["FirstUserRefused", "PARTS", "apply", "check_name", "existing_deployments", "makes_invite", "propose", "render"]
