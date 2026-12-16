"""P6c: changing where services run, later. PLAN and RUN are separate (docs/design/archive-setup-and-local-custodian.md §6A.5).

  - `build_sheet` READS the current record and the live state and returns the sheet: the exact steps in order, what moves,
    expected downtime, what data and keys move, the cost line, the rollback of each step, the open invites an intake move
    would break, the processor's "last seen" (Q20), and two fingerprints: the DIGEST (the steps and the request) and the CARD
    (the archive and the sides involved, as they are now). It writes nothing.
  - `run` needs the digest, the card and the person's yes naming the archive. It re-reads the live state; a moved target or a
    stale digest is refused and does nothing. It keeps a journal (`journal.py`, direction `config-run`): one step at a time, a
    step already true is skipped, an interrupted run is finished by the next, and `abandon` undoes what the run made. After the
    last service step it writes the new record (`archconfig.write_record`) and reads the services back.
  - What a step DOES is an `Executor`'s business. The only executor arann has today is `PlannedOnly`: it can do nothing, so a
    change that moves a service is PLANNED and printed here and refused by `run` before anything starts. Nothing in this module
    touches a cloud project, DNS, a tenant or a chain; the cloud steps stay printed text until the rows that place them (P6d, P6e).
  - `tenant_record` describes a hosted tenant as it is (Q22), from `arann tenant check`'s answer; it writes nothing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import archconfig as ac
from . import journal as jn

DIRECTION = "config-run"
NOT_BUILT = ("nothing here moves a service yet: it is planned and printed only (placing the console, hand, session, auth and "
             "processor in the cloud is P6d; the key move is P6e)")
COST = {"cloud": "a Google Cloud project, billed to you by Google; arann does not price a cloud step here, so check the cost of each before you say yes",
        "local": "no cloud cost"}


class RunRefused(RuntimeError):
    """The run will not start or go on; the message says why and nothing was signed or moved by this refusal."""


# ---- what a step does: the executor's side --------------------------------------------------------------------------------

class Executor:
    """What really moves a service. `can` says whether it may; `already` whether the step is true now; `do` and `undo` return
    evidence (names and counts, never a key); `verify` reads a service back."""

    def can(self, step: dict) -> Optional[str]:
        """None if it can do this step, else a sentence saying why not."""
        raise NotImplementedError

    def already(self, step: dict) -> bool:
        return False

    def do(self, step: dict) -> dict:
        raise NotImplementedError

    def undo(self, step: dict) -> dict:
        raise NotImplementedError

    def verify(self, service: str, runs: str) -> bool:
        return True


class PlannedOnly(Executor):
    """The executor arann has: it can move nothing. Every service step is planned text."""

    def can(self, step):
        return NOT_BUILT


@dataclass
class Env:
    """The live state, as the run and the plan read it. Each reader answers None for "could not read"."""
    inflight: Callable[[], Optional[list]] = lambda: None            # requests in progress, queues not empty
    invites: Callable[[], Optional[list]] = lambda: None             # open invites: [{"attach_handle": ...}]
    last_seen: Callable[[], Optional[str]] = lambda: None            # when the processor was last seen (ISO), or None
    live: Callable[[], dict] = lambda: {}                            # the placement and what runs, for the card
    executor: Executor = field(default_factory=PlannedOnly)


# ---- the steps ------------------------------------------------------------------------------------------------------------

#: the data each service keeps, which moves with it (names only)
DATA = {"chain": "the chain's database", "object-store": "the content bytes in the object store",
        "datastore": "the index's database", "index": "the index's lookup data",
        "intake": "the intake's deposits", "processor": "the processor's state", "watcher": "the watcher's state"}


def moves_of(changes) -> list:
    """What data and which keys move, derived from the services that change (`DATA` and each service's `holds`)."""
    out = []
    for c in changes:
        s = c["service"]
        if s in DATA:
            out.append(f"data: {DATA[s]} ({s}: {c['from']} -> {c['to']})")
        held = ac.BY_NAME[s].holds if s in ac.BY_NAME else ""
        if held:
            how = ("only with the chain's own handover, never copied" if s == "chain" else
                   "only as the encrypted backup, the passphrase typed by you (see the key-move step)" if s == "hand" else
                   "sealed for the new side by arann, never printed or written to this plan")
            out.append(f"key: {held} ({s}) moves {how}")
    return out or ["no key and no data move"]


def _is_cloud(v) -> bool:
    return v in (ac.CLOUD, ac.BOTH)


def steps_for(cur: dict, req: dict) -> list:
    """The steps, in order. A pure function of the two records."""
    changes = ac.plan(cur, req)["changes"]
    out = []
    moved = list(changes)
    if moved:
        if cur["services"].get("processor", ac.OFF) != ac.OFF:        # the processor runs now: pause it before anything moves
            out.append({"name": "pause-processor", "kind": "local", "service": "processor",
                        "title": "pause the processor, let what it is doing drain; a request filed meanwhile waits in the Inbox",
                        "rollback": "resume the processor", "downtime": "requests wait until the processor resumes"})
        for c in moved:
            s, a, b = c["service"], c["from"], c["to"]
            cloud = _is_cloud(a) or _is_cloud(b)
            if s == "hand":
                out.append({"name": "key-move", "kind": "key", "service": "hand",
                            "title": "move the custodian key between this machine and the cloud: only as the encrypted backup, "
                                     "the passphrase typed by you on your own screen, never in a chat; the new side is proved "
                                     "by a test sign of a harmless message before the old copy is retired",
                            "rollback": "the old copy is kept until the new side is proved; the old Secret Manager version is "
                                        "destroyed only on your separate word, never by this run",
                            "downtime": "no signing while the key is between sides"})
            out.append({"name": f"move-{s}", "kind": "cloud" if cloud else "local", "service": s,
                        "title": f"{s}: {a} -> {b}" + (" (a cloud step: planned here, never run by this command)" if cloud else ""),
                        "rollback": f"put {s} back to {a}, by its label", "downtime": f"{s} is unavailable while it moves"})
        if any(n["name"] == "pause-processor" for n in out):
            out.append({"name": "resume-processor", "kind": "local", "service": "processor",
                        "title": "resume the processor and let the Inbox drain", "rollback": "pause it again",
                        "downtime": "none"})
    out.append({"name": "write-record", "kind": "record", "service": "",
                "title": f"write {ac.RECORD} (the new record)", "rollback": "before this step: nothing was written; after it, "
                "the switch-over is past and a change back is planned like any other", "downtime": "none"})
    out.append({"name": "read-back", "kind": "record", "service": "",
                "title": "read each moved service back and compare with the record",
                "rollback": "none: a read", "downtime": "none"})
    return out


def card_of(deployment: str, cur: Optional[dict], req: dict, live: dict) -> str:
    """The target card: the archive and the sides involved, as they are NOW."""
    sides = {s: (cur["services"].get(s, ac.OFF) if cur else None) for s in
             sorted({c["service"] for c in ac.plan(cur, req)["changes"]})}
    return jn.fingerprint({"deployment": deployment, "record": cur, "sides": sides, "live": live})


def _label(i: dict) -> str:
    """An open invite as the sheet names it: its id and kind, and for a machine invite whose person it adds to. Never a name or
    an email: anything with an `@` in it is not printed."""
    def safe(v):
        v = str(v or "")
        return v if v and "@" not in v and len(v) <= 80 and v.isprintable() else ""
    iid = safe(i.get("invite_id")) or "?"
    kind = safe(i.get("kind")) or "person"
    of = safe(i.get("machine_of")) if kind == "machine" else ""
    return f"{iid} ({kind}" + (f" of {of}" if of else "") + ")"


def _handles(invites) -> list:
    """Only the OPEN invites: a used, revoked or expired one has no link left to break."""
    return sorted(_label(i) for i in invites if isinstance(i, dict) and i.get("status") == "open")


def build_sheet(deployment: str, cur: Optional[dict], req: dict, env: Env) -> dict:
    """The plan's sheet. Reads only. `runnable` is False while any step has no executor that can do it."""
    pl = ac.plan(cur, req)
    sheet = {"deployment": deployment, "writes": "nothing", "plan": pl, "blockers": [], "notes": [], "invites": None,
             "last_seen": None}
    if cur is None:
        sheet.update(steps=[], digest=None, card=None, runnable=False,
                     blockers=["there is no record yet: the first one is written by `arann config apply` (setup), not run"])
        return sheet
    steps = steps_for(cur, req)
    moving = bool(pl["changes"])
    if moving:
        inflight = env.inflight()
        if inflight is None:
            sheet["blockers"].append("requests in flight could not be read: a change starts only when none is in progress and "
                                     "no queue has work")
        elif inflight:
            sheet["blockers"].append(f"{len(inflight)} request(s) in progress or queued: {', '.join(map(str, inflight[:5]))}; "
                                     "a change starts when the Inbox is empty")
    intake = next((c for c in pl["changes"] if c["service"] == "intake"), None)
    handles = None
    if intake:
        invites = env.invites()
        if invites is None:
            sheet["blockers"].append("the open invites could not be read: moving the intake changes its address, and no "
                                     "invite may be broken without being listed")
        else:
            handles = _handles(invites)
            sheet["invites"] = handles
            sheet["notes"].append(f"the intake's address changes: {len(handles)} open invite(s) stop working (forwarding the "
                                  "old address is not built); make new ones after the move" + (f": {', '.join(handles)}" if handles else ""))
    if _is_cloud(req["services"].get("intake")) and req["services"].get("processor") == ac.LOCAL:
        sheet["last_seen"] = env.last_seen()
        sheet["notes"].append("the processor runs on this machine and the intake in the cloud: joins wait while this machine "
                              "sleeps. Processor last seen: " + (sheet["last_seen"] or "not known"))
    if any(c["service"] == "console" for c in pl["changes"]):
        sheet["notes"].append("a domain or address change is a separate act of yours; DNS is never edited here")
    if any(c["service"] == "chain" for c in pl["changes"]):
        sheet["notes"].append("validator seeds move only with the chain's own handover, never copied")
    for v in pl["validator"]["refusals"]:
        sheet["blockers"].append(f"[{v['rule']}] {v['message']}")
    try:
        ac.enforce_setup(req)
    except ac.ConfigError as e:
        sheet["blockers"].append(str(e))
    why = {s["name"]: env.executor.can(s) for s in steps if s["kind"] != "record"}
    sheet["unrunnable"] = sorted(n for n, w in why.items() if w)
    cloud = any(s["kind"] in ("cloud", "key") for s in steps)
    live = env.live()
    body = {"steps": [(s["name"], s["kind"]) for s in steps], "request": ac.digest(cur, req), "invites": handles}
    sheet.update(steps=steps, why_not=[w for w in why.values() if w][:1], cost=COST["cloud" if cloud else "local"],
                 downtime=[s["downtime"] for s in steps if s["downtime"] != "none"] or ["none"],
                 data_and_keys=moves_of(pl["changes"]),
                 digest=jn.fingerprint(body), card=card_of(deployment, cur, req, live),
                 runnable=not sheet["blockers"] and not sheet["unrunnable"])
    return sheet


def render_sheet(sh: dict) -> str:
    if sh["digest"] is None:
        return "sheet: " + "; ".join(sh["blockers"])
    lines = ["steps, in order (a plan: nothing has run):"]
    for n, s in enumerate(sh["steps"], 1):
        lines += [f"  {n}. [{s['kind']}] {s['title']}", f"       rollback: {s['rollback']}"]
    lines += ["expected downtime: " + "; ".join(sh["downtime"]), "data and keys that move: " + "; ".join(sh["data_and_keys"]),
              "cost: " + sh["cost"]]
    lines += [f"note: {n}" for n in sh["notes"]]
    lines += [f"BLOCKED: {b}" for b in sh["blockers"]]
    if sh["unrunnable"]:
        lines.append("cannot be run yet: " + ", ".join(sh["unrunnable"]) + " — " + (sh["why_not"][0] if sh["why_not"] else ""))
    lines += [f"digest: {sh['digest']}", f"card:   {sh['card']}"]
    return "\n".join(lines)


def run_command(deployment: str, flags: str, sh: dict) -> str:
    return f"arann config run {deployment} {flags} --digest {sh['digest']} --expect {sh['card']} --yes --confirm {deployment}".replace("  ", " ")


# ---- the run --------------------------------------------------------------------------------------------------------------

def _open(data: Path):
    j = jn.open_move(data)
    if j is not None and j.body.get("direction") != DIRECTION:
        raise RunRefused(f"{j.body.get('direction')} {j.move_id} is open; finish or abandon it before a change of configuration")
    return j


def run(data: Path, deployment: str, req: dict, *, digest: Optional[str], card: Optional[str], yes: bool,
        confirm: Optional[str], env: Env) -> dict:
    """Execute the change the person was shown. Every refusal here happens before the first step and does nothing."""
    if not yes:
        raise RunRefused("running a change needs your yes: --yes, with the plan's digest and card, naming the archive")
    if confirm != deployment:
        raise RunRefused(f"your yes must name the archive: --confirm {deployment}")
    cur = ac.read(data)
    req = ac._norm(req)
    try:
        j = _open(data)
    except jn.JournalError as e:
        raise RunRefused(str(e)) from None
    if j is not None:                                              # an interrupted run: finished with the same yes
        agreed = j.body["agreement"]
        if agreed.get("digest") != digest or agreed.get("card") != card or agreed.get("deployment") != deployment:
            raise RunRefused(f"run {j.move_id} was agreed to a different digest or card: continue it with the digest and "
                             f"card it was agreed with, or undo it with --abandon")
        if agreed.get("target") != jn.fingerprint(req):
            raise RunRefused("this is not the change the open run was agreed for: ask for the same change, or --abandon")
    else:
        sh = build_sheet(deployment, cur, req, env)
        if sh["digest"] is None or sh["blockers"]:
            raise RunRefused("this change cannot start: " + "; ".join(sh["blockers"] or ["no plan"]))
        if sh["digest"] != digest or sh["card"] != card:
            raise RunRefused("the digest or the card is not what the archive shows now (the plan is stale, or the archive "
                             "moved): plan again and say yes to the new one; nothing was signed")
        if sh["unrunnable"]:
            raise RunRefused("this change cannot be run: " + (sh["why_not"][0] if sh["why_not"] else "") + " Steps: "
                             + ", ".join(sh["unrunnable"]) + ". Nothing was started.")
        agreement = {"deployment": deployment, "digest": digest, "card": card, "target": jn.fingerprint(req),
                     "before": jn.fingerprint(cur)}
        try:
            j = jn.create(data, direction=DIRECTION, agreement=agreement,
                          plan={"steps": [{"name": s["name"], "kind": s["kind"], "service": s["service"]} for s in sh["steps"]]})
        except jn.JournalError:
            raise RunRefused("another change or move was opened since you planned (or two runs started together); "
                             "nothing was started. See `arann config run <archive> --abandon` for a change of configuration, "
                             "or finish the move; then plan again") from None
    kinds = {s["name"]: s for s in j.body["plan"]["steps"]}
    try:
        for name in j.step_names():
            if j.state(name) == "done":
                continue
            step = kinds[name]
            if j.abandoning:
                raise RunRefused(f"run {j.move_id} is being undone: finish with --abandon")
            j.start(name)
            try:
                ev = _do(data, req, step, env, j)
            except Exception as e:  # noqa: BLE001 — a step's own failure: the journal keeps it, the next run resumes here
                j.fail(name, f"{type(e).__name__}: {e}")
                return {"status": "stopped", "at": name, "why": f"{type(e).__name__}: {e}", "run": j.move_id}
            j.finish(name, ev)
    except jn.JournalError as e:                      # a second run changed the journal under this one
        raise RunRefused(f"another arann is changing this run ({e}); run the same command again") from None
    return {"status": "done", "run": j.move_id, "steps": j.step_names()}


def _do(data: Path, req: dict, step: dict, env: Env, j) -> dict:
    name, kind = step["name"], step["kind"]
    if kind == "record":
        if name == "write-record":
            ac.write_record(data, req)
            return {"wrote": str(ac.path(data))}
        got = ac.read(data)
        if got != req:
            raise RunRefused("the record read back is not the record that was written")
        bad = [s for s in _moved(j) if not env.executor.verify(s, req["services"].get(s, ac.OFF))]
        if bad:
            raise RunRefused("could not read back: " + ", ".join(bad))
        return {"read_back": sorted(_moved(j))}
    if env.executor.already(step):
        return {"skipped": "already true"}
    why = env.executor.can(step)
    if why:
        raise RunRefused(why)
    return env.executor.do(step) or {}


def _moved(j) -> list:
    return [s["service"] for s in j.body["plan"]["steps"] if s["name"].startswith("move-")]


def abandon(data: Path, deployment: str, *, confirm: Optional[str], env: Env) -> dict:
    """Undo what an unfinished run made, newest first, by the executor's own labels; then close the run. Refused once the
    record is written (the switch-over is past: plan a change back)."""
    if confirm != deployment:
        raise RunRefused(f"your yes must name the archive: --confirm {deployment}")
    try:
        j = _open(data)
    except jn.JournalError as e:
        raise RunRefused(str(e)) from None
    if j is None:
        raise RunRefused(f"{deployment} has no open change to undo")
    st = j.state("write-record")
    untouched = jn.fingerprint(ac.read(data)) == j.body["agreement"].get("before")
    if st == "done" or (st in ("running", "failed", "waiting-for-word") and not untouched):
        raise RunRefused("the new record is already written (or may be): the switch-over is past, so this cannot be "
                         "undone as an abandon. Plan a change back like any other")
    j.mark_abandoning()
    undone = []
    for name in reversed(j.step_names()):
        step = next(s for s in j.body["plan"]["steps"] if s["name"] == name)
        if j.state(name) == "pending" or step["kind"] == "record":
            continue
        env.executor.undo(step)
        undone.append(name)
    j.abandon()
    return {"status": "abandoned", "run": j.move_id, "undone": undone}


# ---- Q22: a hosted tenant, described as it is -----------------------------------------------------------------------------

#: the names a tenant's cloud services go by (docs/tenant-management.md), and the inventory service each is
TENANT_NAMES = {"custodian-session": "custodian-session", "mnem-toolbox": "hand", "autoapprover": "processor",
                "intake": "intake", "custodian-signer": "custodian-signer", "chain-relay": "chain-relay",
                "mnem-media-server": "media", "auth": "auth", "console": "console"}


def tenant_record(check: dict, deployment: str) -> dict:
    """What `arann tenant check` sees of a hosted tenant, as a config record that describes it. READ-ONLY: it moves and writes
    nothing. A service the check does not look at (the chain's nodes, the buckets, Datastore, the index, the watcher and
    ticker) is NOT observed: it is taken from preset 3 (§6A.6 says the tenants are preset 3 today) and listed as assumed, so
    the person never reads a guess as a fact. A service the check sees that this table does not know (the live site's
    `default` and `portkey-sg` too) is listed, not dropped. The declarations are not observed either (the check cannot see an
    authenticator, a key backup or the console's exposure): the preset's are carried and listed in `assumed_declarations`.
    `check` runs read-only gcloud `list` commands and local git (docs/tenant-management.md); this adds nothing to that."""
    seen = {}
    unknown = []
    for s in check.get("services") or []:
        inv = TENANT_NAMES.get(s.get("name"))
        if inv:
            seen[inv] = ac.CLOUD
        else:
            unknown.append(s.get("name"))
    cfg = ac.from_preset("3", deployment, key_backup=False)
    observed = sorted(seen)
    assumed = sorted(n for n, v in cfg["services"].items() if v != ac.OFF and n not in seen)
    for n in ("custodian-signer", "chain-relay"):
        if n not in seen:
            cfg["services"][n] = ac.OFF                       # optional services the check did not see are not claimed
            assumed = [a for a in assumed if a != n]
    return {"record": cfg, "observed": observed, "assumed": assumed, "unknown": sorted(map(str, unknown)),
            "assumed_declarations": sorted(k for k, v in cfg["declared"].items() if v not in (False, "")),
            "project": check.get("project"), "writes": "nothing"}


def render_tenant(t: dict) -> str:
    return "\n".join([f"tenant {t['project']}: as it is (read-only; nothing is written or moved)",
                      "  observed in the cloud: " + (", ".join(t["observed"]) or "none"),
                      "  assumed from preset 3, not seen by the check: " + (", ".join(t["assumed"]) or "none"),
                      *([f"  seen but not in the inventory: {', '.join(t['unknown'])}"] if t["unknown"] else []),
                      "  declarations carried from preset 3, NOT observed: " + (", ".join(t["assumed_declarations"]) or "none"),
                      *ac.render_show(t["record"], t["record"]["deployment"] or "tenant").splitlines()])
