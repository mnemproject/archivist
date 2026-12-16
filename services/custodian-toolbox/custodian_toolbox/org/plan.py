"""The PLANNER and the APPLY of an org blueprint (the directory plan, §3 and §6.1; no departments, actants-and-invites
design §0).

`plan(blueprint, call, ctx)` reads the blueprint and returns a dry-run PLAN: the acts that would found the organization,
each a step. Nothing is written: the toolbox tools' own `dry_run` modes run where they can, and a step that depends on
an earlier one (a namespace whose parent is made in the same plan) says `deferred`, never a guess.

Nothing is granted by placement. A person is added to the directory as a PENDING person (a name and an email, no
address, no seat, no namespace), and the namespaces they get are the custodian's explicit grants on their invite
(`create_invite` with `namespaces` and `attach_handle`), made when they join.

| step kind | tool | what it is |
|---|---|---|
| `tool` | `create_namespace` | the org root, then each namespace below it, parent first (`dry_run`) |
| `tool` | `directory_add_person` | each person, pending: no address, no seat (`dry_run`; the plan pins the `person_id`) |
| `tool` | `create_invite` | one invite per person: the grants `namespaces: [{path, seat}]` and `attach_handle` (`dry_run`) |
| `request` | `create_book` | a named book in a namespace: a REQUEST the requester files and the custodian approves; never run here |
| `manual` | `register_machine` | a machine joins by its own act (a machine invite) and is confirmed by its person; a headless kind goes on the invite and is written as asked, a workstation joins `unclassified` until the custodian ticks it |
| `seat` | `grant` | a machine's book seat (or a person's, after they have joined): channel and address are resolved when the book and the address exist, else the step `waits` |
| `manual` / `request` | `revoke_access` / `archive` | an ended residency (O8): access ends totally, the books stay archived |

`apply(plan, call, ...)` runs the steps on the person's yes and nothing else: it refuses without `yes=True`, refuses a
plan whose `digest` is not the one the person saw, runs `tool` steps in order (a dry run first, then the real call with
the pinned `person_id` and the handle the earlier step returned), stops at the first refusal, and runs a `seat` step only
when its book and address resolve. `request` and `manual` steps are never run: they are reported as the person's or the
requester's to do. A re-apply converges when it is given what the first one returned (`already`, `handles`, and `plan['person_ids']` for a re-plan): the tools are idempotent except `create_invite`, which a joined person has used, so a cold re-apply stops there. It refuses a blueprint with validation errors.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import Any, Callable, Iterable, Optional

from . import check as ck

DEFERRED, READY, EXISTS, REFUSED, WAITING, SKIPPED = "deferred", "ready", "exists", "refused", "waiting", "skipped"

#: tools with no `dry_run` of their own: the plan shows them READY without asking, and apply calls them once (a
#: `dry_run=True` sent to them would be ignored and the act would run, so apply never sends one)
NO_DRY_RUN = frozenset({"activate"})


def toolbox_call(ctx: Any) -> Callable[[str, dict], dict]:
    """`call(tool, params)` over the toolbox registry, bound to a ToolContext."""
    from ..registry import TOOLS  # noqa: PLC0415

    def call(tool: str, params: dict) -> dict:
        return TOOLS[tool](ctx, **params)
    return call


def _digest(steps: list) -> str:
    """Over what a person approves: every step's tool and params, never the dry-run answers."""
    body = [{"id": s["id"], "tool": s.get("tool"), "kind": s["kind"], "state": s.get("state"),
             "depends": s.get("depends"), "params": s.get("params")} for s in steps]
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:16]


# ---- the chain facts a plan depends on ------------------------------------------------------------------------
#
# A plan is read from the chain at one moment and applied at a later one. The person's yes (the fingerprint) is the
# plan's INTENT plus these facts, one letter per namespace the plan rests on: `e` active and there, `a` there but
# archived, `-` not there. An apply reads the chain again and refuses when a fact moved in any way the apply itself does
# not move it (our own writes only ever make a `-` or an `a` into an `e`, so a retry of a half-done apply is still the
# same yes). So a namespace archived (or gone) after the plan is never silently acted on.

def chain_letters(steps: list, paths: Iterable[str]) -> str:
    """One letter per path (in the order given) from the plan's `ns:` steps."""
    by = {s["id"][3:]: s for s in steps if s["id"].startswith("ns:")}
    out = []
    for p in paths:
        s = by.get(p)
        out.append("-" if s is None or s["state"] != EXISTS else ("a" if s.get("archived") else "e"))
    return "".join(out)


def make_token(intent: str, letters: str) -> str:
    return f"{intent}.{letters}"


def split_token(token: Optional[str]) -> tuple:
    """`(intent, letters)` of a yes; `(None, None)` for what is not one (a bare intent hash is a yes from before the
    chain was covered: it is not accepted)."""
    intent, dot, letters = (token or "").partition(".")
    if not dot or not intent or not re.fullmatch(r"[ea-]*", letters):
        return None, None
    return intent, letters


def chain_drift(paths: list, planned: str, now: str) -> list:
    """What moved since the plan, in words: `[]` when the chain is as the plan saw it (or only as far as the apply's own
    acts take it)."""
    if len(planned) != len(now):
        return ["the namespaces it rests on differ"]
    word = {"e": "active", "a": "archived", "-": "not there"}
    return [f"{p} was {word[a]}, now {word[b]}" for p, a, b in zip(paths, planned, now)
            if a != b and not (b == "e" and a in "a-")]


def _key(s: dict) -> str:
    """What identifies a step for `already`: its id AND what it does, so an edited blueprint's changed step is not
    mistaken for the one that was done."""
    return f"{s['id']}#{hashlib.sha256(json.dumps(s.get('params'), sort_keys=True, default=str).encode()).hexdigest()[:8]}"


_PLACEHOLDER = re.compile(r"\$(handle|address|book|namespace):[A-Za-z0-9_./-]+\Z")


def _ok(out: dict) -> bool:
    return isinstance(out, dict) and out.get("status") in ("done", "planned")


def _why(out: Any) -> str:
    return str((out or {}).get("reason") or (out or {}).get("status") or "no answer")


def plan(bp: dict, call: Callable[[str, dict], dict], ctx: dict) -> dict:
    """The dry-run plan for `bp`. `ctx`: `directory`, `deployment` (as the tools take them), `invited_by`,
    `expires_at`, `now`, `keyring_path`, and optionally `inventory_book_uuid` / `inventory_channel`, `invite_id` (a
    function of the person's key), `person_ids` (`{key: id}`), `include_invites` (default True)."""
    ledger = {k: ctx[k] for k in ("inventory_book_uuid", "inventory_channel") if ctx.get(k) is not None}
    rows = call("list_namespace_seats", dict(ledger)).get("namespaces", [])
    existing = {n["path"] for n in rows}
    archived = {n["path"] for n in rows if n.get("lifecycle") == "archived"}   # there, but hidden (O17 R3): offered for activation
    active = existing - archived
    steps: list = []
    made = set(existing)                                   # paths that exist, or are made earlier in this plan
    by_path: dict = {}
    notes: list = []

    def add(step: dict) -> dict:
        step.setdefault("depends", [])
        steps.append(step)
        return step

    # 1. namespaces, parent first -------------------------------------------------------------------------------
    for n in bp["namespaces"]:
        params = {"path": n["path"], "display": n["display"], "sealed": n["sealed"]}
        if ctx.get("keyring_path"):
            params["keyring_path"] = ctx["keyring_path"]
        params.update(ledger)
        s = add({"id": f"ns:{n['path']}", "kind": "tool", "tool": "create_namespace", "params": params,
                 "what": f"create the namespace {n['path']}" + (f" (sealed)" if n["sealed"] else ""),
                 "depends": [by_path[n["parent"]]["id"]] if n["parent"] in by_path else []})
        by_path[n["path"]] = s
        if n["path"] in archived:
            # there, but archived: `create_namespace` would not adopt it, and "already there" would hide that nobody can
            # see it in the listings. The plan offers to ACTIVATE it (only its lifecycle changes: no seat does).
            s["state"], s["dry_run"], s["archived"] = EXISTS, None, True
            aparams = {"scope": "namespace", "path": n["path"],
                       "reason": ctx.get("activate_reason") or "activated at setup, on the person's yes", **ledger}
            if ctx.get("configurator"):
                aparams.update(requester=ctx["configurator"], configurator=ctx["configurator"])
            a = add({"id": f"activate:{n['path']}", "kind": "tool", "tool": "activate", "params": aparams,
                     "state": READY, "dry_run": None, "depends": [s["id"]],
                     "what": f"the archived namespace {n['path']} (no seat changes; it is listed again)",
                     "why": "the act has no dry run: it refuses by itself, with nothing changed, if it cannot be done"})
            by_path[n["path"]] = a                          # what a child waits on
            continue
        if n["path"] in existing:
            s["state"], s["dry_run"] = EXISTS, None
            continue
        if n["parent"] is None or n["parent"] in active:
            out = call("create_namespace", dict(params, dry_run=True))
            s["dry_run"], s["state"] = out, READY if _ok(out) else REFUSED
        else:
            s["dry_run"], s["state"] = None, DEFERRED
            s["why"] = (f"its parent {n['parent']} is activated earlier in this plan" if n["parent"] in archived
                        else f"its parent {n['parent']} is made earlier in this plan")
        made.add(n["path"])
        if n["meta"]:
            notes.append(f"{n['path']}: dates {n['meta'].get('starts')} to {n['meta'].get('ends')} "
                         f"({n['meta'].get('status')}) are kept in the blueprint; `create_namespace` has no field for "
                         f"them yet (O7 puts them in `namespace.yobj`)")

    # 2. books: requests -------------------------------------------------------------------------------------------
    for b in bp["books"]:
        add({"id": f"book:{b['name']}", "kind": "request", "tool": "create_book", "state": WAITING,
             "params": {"name": b["name"], "namespace": b["namespace"], "purpose": b["kind"]},
             "depends": [by_path[b["namespace"]]["id"]], "what": f"a {b['kind']} book {b['name']!r} in {b['namespace']}",
             "why": "a create_book request: its requester files it and the custodian approves it; the planner never "
                    "files a request"})

    # 3. people: add (pending, grants nothing), then invite (the custodian's grants) ---------------------------------
    bad_listing = ""
    open_invites = None                                    # read once, when a person already has a handle
    deployment, directory = ctx.get("deployment"), ctx.get("directory")
    for d in bp["people"]:
        nseats = [s for s in d["seats"] if "namespace" in s["on"]]
        if not nseats:
            add({"id": f"person:{d['key']}", "kind": "tool", "tool": "directory_add_person", "state": SKIPPED,
                 "params": None, "what": f"{d['key']}: granted no namespace seat, so not added",
                 "why": "their invite would grant nothing (an ended residency, or a blueprint that grants them no "
                        "namespace: give them a namespace seat first)"})
            continue
        pid = (ctx.get("person_ids") or {}).get(d["key"])
        if pid is None and ctx.get("person_id_for"):
            pid = ctx["person_id_for"](d["key"])          # the same person is always the same id: a re-plan finds them
        # a person is added with their name and email only: no namespace (nothing is granted by placement) and no
        # ledger params (the tool takes none)
        params = {"directory": directory, "deployment": deployment, "first_name": d["first_name"], "email": d["email"]}
        if d["last_name"]:
            params["last_name"] = d["last_name"]
        if pid is not None:
            params["person_id"] = pid
        params = {k: v for k, v in params.items() if v is not None}
        s = add({"id": f"person:{d['key']}", "kind": "tool", "tool": "directory_add_person", "params": params,
                 "what": f"add {d['name']} to the directory as a pending person (no address, no seat yet)"})
        out = call("directory_add_person", dict(params, dry_run=True))
        s["dry_run"], s["state"] = out, READY if _ok(out) else REFUSED
        pid = pid or (out.get("person_id") if _ok(out) else None)
        s["handle"] = out.get("handle") if _ok(out) else None
        pid = pid or secrets.token_hex(16)
        s["params"]["person_id"] = pid
        if ctx.get("include_invites", True):
            grants = [{"path": x["on"]["namespace"], "seat": x["tier"]} for x in nseats]
            inv_id = (ctx.get("invite_id") or (lambda k: f"inv_{bp['name']}_{k}"))(d["key"])
            iparams = {"deployment": deployment, "invite_id": inv_id, "first_name": d["first_name"],
                       "invited_by": ctx.get("invited_by"), "expires_at": ctx.get("expires_at"),
                       "namespaces": grants, "attach_handle": "$handle:" + d["key"], **ledger}
            if d["last_name"]:
                iparams["last_name"] = d["last_name"]
            if d["email"]:
                iparams["email"] = d["email"]
            if ctx.get("now"):
                iparams["now"] = ctx["now"]
            seats_text = ", ".join(f"{g['seat']} of {g['path']}" for g in grants)
            inv = add({"id": f"invite:{d['key']}", "kind": "tool", "tool": "create_invite", "params": iparams,
                       "state": DEFERRED, "depends": [s["id"]] + [by_path[g["path"]]["id"] for g in grants],
                       "what": f"invite {d['name']}, granting {seats_text} when they join",
                       "why": "its dry run needs the person and the namespaces to exist; it runs when they do"})
            if ctx.get("dedupe_invites") and s.get("handle"):
                if open_invites is None:
                    listed = call("list_invites", {"deployment": deployment}) or {}
                    if listed.get("status") in ("failed", "routed", "refused") or not isinstance(listed.get("invites"), list):
                        open_invites = False             # fail CLOSED: not knowing means a second link might be made
                        bad_listing = _why(listed)
                    else:
                        open_invites = {}
                        for i in listed["invites"]:
                            if i.get("attach_handle"):
                                open_invites.setdefault(i["attach_handle"], set()).add(i.get("status"))
                if open_invites is False:
                    inv["state"], inv["dry_run"] = REFUSED, {"status": "failed", "reason": "the invites could not be listed "
                                                             f"({bad_listing}), so a second link might be made; nothing is invited"}
                elif open_invites.get(s["handle"], set()) & {"open", "used"}:
                    inv["state"] = EXISTS               # a second link would be a second secret (or would be refused: they joined)
                    inv["why"] = ("they have joined with their invite" if "used" in open_invites[s["handle"]] and
                                  "open" not in open_invites[s["handle"]] else
                                  "an open invite for this person exists; its link was shown when it was made. Revoke it "
                                  "(`revoke_invite`) and plan again to mint a new one")

    # 4. machines and seats -------------------------------------------------------------------------------------
    for m in bp["machines"]:
        who = f"{m['kind']} {m['name']}" + (f" (agent {m['agent']})" if m["agent"] else "")
        add({"id": f"machine:{m['key']}", "kind": "manual", "tool": "register_machine", "state": WAITING,
             "params": {"key": m["key"], "name": m["name"], "owner": m["owner"], "machine_kind": m["kind"],
                        "agent": m["agent"]},
             "what": f"{who} of {m['owner']['person']} joins with its own address",
             "why": "a machine joins by its own act (a machine invite) and is confirmed by its person; " + (
                    "a workstation joins `unclassified` and is never read as interactive until the custodian ticks "
                    "it a workstation" if m["kind"] == "workstation" else
                    f"its headless kind (`{m['kind']}`) is asked on the machine invite (`machine_kind`) and written "
                    f"on its `machine` record as asked")})
    for holder, seats in [(d["key"], [s for s in d["seats"] if "book" in s["on"]]) for d in bp["people"]] + \
            [(m["key"], m["seats"]) for m in bp["machines"]]:
        for s in seats:
            tgt = next(iter(s["on"].items()))
            add({"id": f"seat:{holder}:{tgt[0]}:{tgt[1]}", "kind": "seat", "tool": "grant", "state": WAITING,
                 "params": {"channel_id": f"${tgt[0]}:{tgt[1]}", "address": f"$address:{holder}", "tier": s["tier"]},
                 "depends": [f"book:{tgt[1]}" if tgt[0] == "book" else by_path[tgt[1]]["id"]],
                 "what": f"{holder}: {s['tier']} on {tgt[0]} {tgt[1]}",
                 "why": "resolved when the " + tgt[0] + " and " + holder + "'s address exist"})
    for m in bp["machines"]:                                # a machine named as a namespace actant
        for s in m["seats"]:
            if "namespace" in s["on"] and s["tier"] == "actant":
                notes.append(f"{m['key']}: the blueprint seats it as an ACTANT of {s['on']['namespace']}; the "
                             f"validator refuses that (machines and agents are on books only)")

    # 5. ended residencies: access ends totally, the books stay archived (O8) ------------------------------------------
    for r in bp["residencies"]:
        if r["status"] != "ended":
            continue
        for k in r["residents"]:
            other = [s for d in bp["people"] if d["key"] == k for s in d["seats"]]
            add({"id": f"end:{r['cohort']}:{k}", "kind": "manual", "tool": "revoke_access",
                 "state": WAITING, "params": {"address": f"$address:{k}", "deployment": deployment, "dry_run": True},
                 "what": f"end {k}'s access (cohort {r['cohort']} ended {r['ends']})",
                 "why": "access ends totally" if not other else
                        f"{k} has other seats in this blueprint, so `revoke_access` (every channel) would take too "
                        f"much: remove the cohort's seats only"})
        add({"id": f"archive:{r['path']}", "kind": "request", "tool": "archive", "state": WAITING,
             "params": {"scope": "namespace", "path": r["path"], "reason": f"residency {r['cohort']} ended"},
             "what": f"archive {r['path']} and its books (they stay)", "why": "an archive request, approved by the custodian"})

    validation = ck.validate(ck.intended_model(bp))
    person_ids = {s["id"].split(":", 1)[1]: s["params"]["person_id"] for s in steps
                  if s["tool"] == "directory_add_person" and s.get("params")}
    return {"blueprint": bp["name"], "status": "planned", "steps": steps, "digest": _digest(steps), "notes": notes,
            "summary": _summary(steps), "person_ids": person_ids,
            "validation": {"ok": validation["ok"], "errors": validation["errors"],
                           "violations": validation["violations"]}}


def _summary(steps: list) -> dict:
    out: dict = {}
    for s in steps:
        out.setdefault(s["tool"], {}).setdefault(s["state"], 0)
        out[s["tool"]][s["state"]] += 1
    return out


# ---- apply ------------------------------------------------------------------------------------------------------

def _subst(value: Any, env: dict) -> Any:
    if isinstance(value, str) and _PLACEHOLDER.match(value):
        kind, _, key = value[1:].partition(":")
        return env.get((kind, key), value)
    if isinstance(value, dict):
        return {k: _subst(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [_subst(v, env) for v in value]
    return value


def _unresolved(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_PLACEHOLDER.match(value))
    if isinstance(value, dict):
        return any(_unresolved(v) for v in value.values())
    if isinstance(value, list):
        return any(_unresolved(v) for v in value)
    return False


#: what `apply(prepare=True)` calls INSTEAD of `create_namespace`: it files the namespace's request for the person's
#: console click (answers `filed`, `already_filed` or `exists`) and makes nothing on a chain
FILE_NAMESPACE = "file_namespace_request"


def apply(plan_: dict, call: Callable[[str, dict], dict], *, yes: bool, digest: str, already: Iterable[str] = (),
          handles: Optional[dict] = None, prepare: bool = False,
          resolve_address: Optional[Callable[[str], Optional[str]]] = None,
          resolve_book: Optional[Callable[[str], Optional[int]]] = None,
          resolve_namespace: Optional[Callable[[str], Optional[int]]] = None) -> dict:
    """Run `plan_` on the person's yes. `digest` is the one the person was shown (`plan_["digest"]`); a plan that
    changed since is refused. `prepare=True` (decision: every `create_namespace` is a human console click): a namespace step is
    never made here; it is FILED for the click (`call("file_namespace_request", ...)`, state `filed`), and a step that depends
    on a filed namespace waits (state `waiting`) until the click has made it and the plan is applied again. `already`: the `key`s (`id#params`) a previous apply finished (an invite that has been used cannot be
    filed again); `handles` (`{person_key: handle}`) the people it made. Plan again with `plan["person_ids"]` as
    `ctx["person_ids"]` so the same people are meant. Returns `{status: done|stopped|waiting, results: [{id, state, ...}]}`."""
    if yes is not True:
        raise PermissionError("apply runs on the person's yes: pass yes=True only after they said it")
    if digest != plan_["digest"] or digest != _digest(plan_["steps"]):
        raise ValueError("the plan is not the one the person saw (its digest differs); plan again and show it")
    if not plan_.get("validation", {}).get("ok", False):
        raise ValueError("the blueprint has validation errors (plan['validation']); nothing is applied until it is "
                         "valid: " + "; ".join(v["message"] for v in plan_["validation"]["violations"]
                                               if v["severity"] == ck.ERROR)[:400])
    env: dict = {}
    results: list = []
    stopped = False
    already = set(already)
    for k, h in (handles or {}).items():
        env[("handle", k)] = h
    for s in plan_["steps"]:
        res = {"id": s["id"], "tool": s["tool"], "key": _key(s)}
        results.append(res)
        if _key(s) in already and s["kind"] == "tool":
            res["state"] = "already"
            continue
        if stopped:
            res["state"] = "not_run"
            continue
        if s["state"] in (SKIPPED, REFUSED):
            res["state"] = s["state"]
            if s["state"] == REFUSED:
                res["why"] = _why(s.get("dry_run"))
                stopped = True
            continue
        if s["kind"] in ("request", "manual"):
            res["state"] = "for_a_person"
            res["why"] = s.get("why")
            continue
        if s["kind"] == "seat":
            params = dict(s["params"])
            kind_, _, name = params["channel_id"][1:].partition(":")
            resolver = resolve_book if kind_ == "book" else resolve_namespace
            ch = resolver(name) if resolver else None
            who = s["params"]["address"][len("$address:"):]
            addr = resolve_address(who) if resolve_address else None
            if ch is None or addr is None:
                res.update(state=WAITING, why=("the book has no channel yet" if ch is None else
                           f"{who} has no address yet"))
                continue
            try:
                out = call("grant", {"channel_id": ch, "address": addr, "tier": params["tier"]})
            except Exception as exc:  # noqa: BLE001 — a chain error is a refusal, not a lost apply
                out = {"status": "failed", "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}
            if isinstance(out, dict) and out.get("status") in ("routed", "failed", "refused"):
                res.update(state=REFUSED, why=_why(out))
                stopped = True
                continue
            res["state"] = "done"
            res["result"] = out
            continue
        if s["state"] == EXISTS:
            res["state"] = EXISTS
            continue
        params = _subst(s["params"], env)
        if _unresolved(params):
            res.update(state=WAITING, why="a value it needs is not known yet")
            continue
        blocked_by = {r["id"]: r["state"] for r in results if r["id"] in (s.get("depends") or [])}
        if prepare and any(st in ("declined", "gone") for st in blocked_by.values()):
            res.update(state=WAITING, why="it waits for a namespace whose request was declined or whose namespace is gone")
            continue
        if prepare and s["tool"] != "create_namespace" and "filed" in blocked_by.values():
            res.update(state=WAITING, why="it waits for a namespace that is filed for your click and not made yet")
            continue
        if prepare and s["tool"] == "create_namespace":
            filed = {k: params[k] for k in ("path", "display", "sealed") if k in params}
            try:
                out = call(FILE_NAMESPACE, filed)
            except Exception as exc:  # noqa: BLE001
                out = {"status": "failed", "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}
            st = out.get("status") if isinstance(out, dict) else None
            if st == "exists":                              # the click already happened: nothing to file
                res["state"] = EXISTS
            elif st in ("filed", "already_filed"):
                res.update(state="filed", request_uuid=out.get("request_uuid"), already=(st == "already_filed"),
                           why="filed for your click in the custodian console (a namespace is always your decision)")
            elif st in ("declined", "gone"):
                # decided earlier (rejected, closed) or approved but the namespace is not there: NOT filed again behind the
                # person's back, and NOT a stop: the other namespaces still go ahead; only what depends on this one waits
                res.update(state=st, request_uuid=out.get("request_uuid"), why=_why(out))
            else:
                res.update(state=REFUSED, why=_why(out))
                stopped = True
            continue
        try:
            out = {"status": "planned"} if s["tool"] in NO_DRY_RUN else call(s["tool"], dict(params, dry_run=True))
            done = call(s["tool"], dict(params)) if _ok(out) else out
        except Exception as exc:  # noqa: BLE001
            out = done = {"status": "failed", "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}
        if not _ok(out):
            res.update(state=REFUSED, why=_why(out))
            stopped = True
            continue
        if not _ok(done) or done.get("status") != "done":
            res.update(state=REFUSED, why=_why(done))
            stopped = True
            continue
        res["state"] = "done"
        if done.get("warning"):                              # made, but something after it needs a look: shown, never lost
            res["warning"] = str(done["warning"])
        if s["tool"] == "directory_add_person":
            env[("handle", s["id"].split(":", 1)[1])] = done["handle"]
            res["handle"] = done["handle"]
        if s["tool"] == "create_namespace":
            res["channel_id"] = done.get("channel_id")
        if s["tool"] == "activate":
            res["path"] = s["params"]["path"]
        if s["tool"] == "create_invite":                    # the link is shown once, to the person who hands it over
            res["invite"] = {k: done[k] for k in ("path", "url", "invite_id", "expires_at") if done.get(k)} or \
                {k: (done.get("invite") or {}).get(k) for k in ("invite_id", "expires_at") if (done.get("invite") or {}).get(k)}
            if done.get("recovered"):                        # an earlier attempt made it and its answer was lost: found, not remade
                res["recovered"] = True
    states = {r["state"] for r in results}
    status = "stopped" if stopped else ("waiting" if states & {WAITING, "for_a_person", "filed", "declined", "gone"} else "done")
    return {"status": status, "results": results, "handles": {k[1]: v for k, v in env.items() if k[0] == "handle"}}
