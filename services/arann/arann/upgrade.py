"""`arann upgrade`: move every service a deployment runs to a release, with a check and a way back (S6 U3,
docs/selfhost-mnem-cloud-plan.md §7).

    arann upgrade <dep> --plan              what would move, from which version to which; changes nothing
    arann upgrade <dep> --apply --yes       on the person's yes: the code, then every service
    arann upgrade <dep> --rollback --yes    back to where the last apply started

THE SHAPE. An upgrade is two halves, each in its own process, because the second must run the NEW code:

  1. the CODE: `ops/update.py --apply --yes` moves this checkout to the release tag, re-runs setup when the
     dependencies changed and runs the release's migrations, once each, in order (it rolls itself back on failure);
  2. CONVERGE: `arann upgrade <dep> --converge --yes`, started fresh from the moved checkout, brings every service the
     deployment runs to THIS CHECKOUT's code:
       - a local service whose recorded commit differs: stopped, started again by `controller.up`, health-checked;
       - the index on App Engine: the version named by its content (`a<digest>`, as `arann apply` names it) is
         deployed `--no-promote` unless it exists, its OWN url must answer /health, and only then gets the traffic;
         the version it replaces is kept;
       - the media server on Cloud Run: an image tagged by the tree of `vendor/mnem-media-server` (built only when
         that tag is new), a revision with NO traffic, checked Ready, then the traffic; the old revision is kept;
       - the console half (auth, console, custodian-session, the hand): mnem cloud's `ops/selfhost/deploy.py
         upgrade` at the console commit the release pins (U4);
       - the chain node's binary (U5) and a chain RUNTIME (never: a sudo act, the person's) are not moved here.
     Each service is recorded in installed.json as it lands. If one fails, every service this converge moved is put
     back (traffic to the version or revision it replaced; a local service restarted) before it reports.

Because converge always means "match the code checked out here", a rollback is the same two halves backwards:
`ops/update.py --rollback --yes` puts the code back, then converge brings the services back to it. The App Engine
version and Cloud Run image of the earlier code still exist, so going back deploys nothing new: it moves traffic.

Nothing here writes to a chain. A release marked breaking or with a chain write is shown in the plan; applying it is
still the person's yes (the opt-in auto-update, U6, never applies one). The plan's flags cover EVERY release between
this checkout and the target, not only the newest. A release whose pin is not verified is applied only with
`--allow-unverified`.

`--converge` runs only from `--apply`/`--rollback` (they set CONVERGE_MARK in its environment) on a clean checkout.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import installed as ins
from .manifest import REPO_ROOT, Manifest

Run = Callable[[list], tuple]            # gcloud argv -> (rc, output)
Say = Callable[[str], None]

#: set by `orchestrate` in the environment of the converge it starts; `--converge` refuses without it
CONVERGE_MARK = "ARANN_UPGRADE_ORCHESTRATED"


class UpgradeError(RuntimeError):
    pass


# ---- what this checkout is --------------------------------------------------------------------------------------

def checkout(repo: Path = REPO_ROOT) -> dict:
    """The code converge brings every service to: version, commit, and the suite pin of the release it is at."""
    V, SP = ins.version_tool(), ins.suite_pin()
    cur = V.current(repo)
    pin = None
    if cur["base_tag"]:
        env = SP.from_tag(repo, cur["base_tag"])
        pin = env["pin"] if env else None
    return {"version": cur["version"], "commit": cur["commit"], "dirty": cur["dirty"], "tag": cur["base_tag"],
            "pin": pin}


def pin_verified(here: dict, repo: Path = REPO_ROOT) -> bool:
    """Does this checkout sit exactly on a release tag whose SIGNED suite pin verifies against that tag's commit? The
    one condition, besides a clean tree, under which a release may be filed into a code book (§9)."""
    if not here.get("tag") or here.get("dirty") or not _same(here["tag"], here.get("version", "")):
        return False
    V, SP = ins.version_tool(), ins.suite_pin()
    try:
        env = SP.from_tag(repo, here["tag"])
        if not env:
            return False
        ok, _why = SP.verify(env, tag_version=V.fmt(V.parse(here["tag"])), tag_commit=here["commit"])
        return bool(ok)
    except Exception:  # noqa: BLE001 — cannot verify: not verified
        return False


def tree(repo: Path, rel: str, commit: str = "HEAD") -> str:
    """The git tree id of a folder at a commit: an image built from it is named by it."""
    p = subprocess.run(["git", "-C", str(repo), "rev-parse", f"{commit}:{rel}"], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else ""


# ---- the plan ----------------------------------------------------------------------------------------------------

@dataclass
class Plan:
    deployment: str
    code: dict                                   # {"from", "to", "moves"}
    release: Optional[dict]                      # the latest release's pin summary (signed, breaking, chain_write)
    services: list = field(default_factory=list)  # one row per service: name, where, from, to, action
    notes: list = field(default_factory=list)

    def behind(self) -> list:
        """The services this plan would move."""
        return [s["name"] for s in self.services if moves(s["action"])]

    def as_json(self) -> dict:
        return {"deployment": self.deployment, "code": self.code, "release": self.release,
                "services": self.services, "notes": self.notes}

    def render(self) -> str:
        c = self.code
        lines = [f"upgrade plan for {self.deployment}",
                 f"  code: {c['from']} → {c['to']}" + ("" if c["moves"] else "  (already here)")]
        r = self.release
        if r:
            lines.append(f"  release {r['version']}: pin {'signed' if r['signed'] else 'NOT verified'} "
                         f"({r['signature']})" + ("  ** BREAKING **" if r.get("breaking") else "")
                         + ("  ** writes to a chain **" if r.get("chain_write") else ""))
            if r.get("migrations"):
                lines.append("  migrations: " + ", ".join(r["migrations"]))
        lines.append("  services:")
        for s in self.services:
            lines.append(f"    {s['name']:<18} {s['where']:<10} {s['from'] or '?':<10} → {s['to'] or '?':<10} "
                         f"{s['action']}")
        lines += [f"  note: {n}" for n in self.notes]
        if self.behind() or c["moves"]:
            lines.append(f"To apply, after the person says yes: arann upgrade {self.deployment} --apply --yes")
        else:
            lines.append("  nothing to move.")
        return "\n".join(lines)


def releases_since(version: str, repo: Path = REPO_ROOT) -> list:
    """Every release tag here newer than `version`, oldest first, each with its pin (or None) checked against its
    own tag: [{"tag", "version", "pin", "signed", "signature"}]. No fetch (update.py fetches)."""
    V, SP = ins.version_tool(), ins.suite_pin()
    try:
        tags = V.release_tags(repo)
        base = V.parse(version)
    except Exception:  # noqa: BLE001 — not a clone, or no version
        return []
    out = []
    for v, tag in tags:
        if not v > base:
            continue
        env, ok, why = SP.from_tag(repo, tag), False, "no suite pin in this tag"
        if env:
            try:
                commit = subprocess.run(["git", "-C", str(repo), "rev-parse", f"{tag}^{{commit}}"],
                                        capture_output=True, text=True).stdout.strip()
                ok, why = SP.verify(env, tag_version=V.fmt(v), tag_commit=commit)
            except Exception as e:  # noqa: BLE001
                ok, why = False, f"not checked: {e}"
        out.append({"tag": tag, "version": V.fmt(v), "pin": (env or {}).get("pin"), "signed": bool(ok),
                    "signature": why})
    return out


def release_flags(latest: dict, between: Optional[list] = None) -> dict:
    """The plan's release line: the target's version, and breaking / chain_write / migrations / signed taken over
    EVERY release from here to the target (one unpinned or unverified release makes the whole move unverified)."""
    rows = [r for r in (between or []) if _newer(latest["version"], r["version"]) or r["version"] == latest["version"]]
    pins = [r["pin"] or {} for r in rows] or [latest]
    signed = all(r["signed"] for r in rows) if rows else bool(latest.get("_signed"))
    migrations: list = []
    for p in pins:
        for mig in p.get("migrations") or []:
            if mig not in migrations:
                migrations.append(mig)
    why = latest.get("_signature", "")
    bad = [r for r in rows if not r["signed"]]
    if bad:
        why = "; ".join(f"{r['version']}: {r['signature']}" for r in bad)
    return {"version": latest["version"], "tag": latest.get("_tag") or (rows[-1]["tag"] if rows else None),
            "breaking": any(bool(p.get("breaking")) for p in pins),
            "chain_write": any(bool(p.get("chain_write")) for p in pins),
            "migrations": migrations, "signed": signed, "signature": why,
            "releases": [r["version"] for r in rows]}


_UNSET = object()


def moves(action: str) -> bool:
    """Does a plan row's action move the service? ("unchanged…", "not moved…", "no console commit…" do not.)"""
    return not str(action).startswith(("unchanged", "not moved", "no console commit"))


GCP_WHERE = ("appengine", "cloudrun")
_UNSET_CALL = object()


def populated_entry(e: dict) -> bool:
    """Is this installed service POPULATED under /system (`arann system` recorded its code book)? Only then does an
    upgrade file into the code book and deploy its head; any other service converges from the checkout as before."""
    return bool((e.get("detail") or {}).get("code_book"))


def head_not_deployed(e: dict) -> bool:
    d = e.get("detail") or {}
    return bool(d.get("code_book")) and (d.get("head_deployed") is False
                                         or bool(d.get("code_head") and d.get("code_head") != d.get("code_root")))


def _book_of(name: str) -> str:
    from custodian_toolbox import system_services as ss  # noqa: PLC0415
    return f"{ss.system_path(name)}/code"


def system_view(m: Manifest, call: Optional[Callable[[str, dict], dict]] = _UNSET_CALL) -> dict:
    """Which system services are POPULATED, as the LEDGER holds `/system` (through the toolbox), beside what this
    machine recorded (`local`): `{ledger: set | None, local: set, error, state}`. `ledger` None: the toolbox is there
    but could not be read. Never raises: the callers fail closed on what it says (systemsvc.disagreement)."""
    from . import systemsvc as sv
    try:
        sv.sync_marker(m)                       # a code book recorded before the marker existed joins it now
    except OSError:
        pass
    local = sv.local_populated(m)
    try:
        if call is _UNSET_CALL:
            call = sv.toolbox_call_for(m)
        state = sv.ledger_state(call)
        return {"ledger": sv.ledger_populated(state), "local": local, "error": None, "state": state}
    except (Exception, SystemExit) as e:  # noqa: BLE001 — ToolboxUnreachable is a SystemExit
        if not local and sv.never_founded(m):
            # the first install: `arann apply` runs before `arann up` / `arann found`, so the toolbox cannot answer
            # yet, and nothing can be populated before the inventory exists. Read as an empty ledger
            return {"ledger": set(), "local": local, "error": None, "state": None,
                    "note": f"not founded yet; nothing can be populated ({str(e) or type(e).__name__})"}
        return {"ledger": None, "local": local, "error": str(e) or type(e).__name__, "state": None}


def make_plan(m: Manifest, *, latest: Optional[dict], here: dict, between: Optional[list] = None,
              system: Optional[dict] = None) -> Plan:
    """What `--apply` would do, from installed.json, the newest release's pin (and every release in between) and
    this checkout. Reads only. `system` (`system_view`): which GCP system services the LEDGER shows populated; None
    (a caller with no toolbox to ask) falls back to installed.json alone."""
    from . import systemsvc as sv
    if system is None:
        system = {"ledger": None, "local": sv.local_populated(m), "error": None, "state": None, "fallback": True}

    def pop(name: str) -> bool:
        led = system.get("ledger")
        return name in system["local"] or (led is not None and name in led)

    def refused(name: str) -> Optional[str]:
        if system.get("fallback"):
            return None
        return sv.disagreement(name, ledger=system.get("ledger"), local=system["local"], unreadable=system.get("error"))
    to = latest["version"] if latest and _newer(latest["version"], here["version"]) else here["version"]
    # the checkout sits exactly on a release tag, clean: what converge would deploy is in a release
    exact = bool(here.get("tag")) and not here.get("dirty") and _same(here["tag"], here["version"])
    plan = Plan(deployment=m.deployment, code={"from": here["version"], "to": to, "moves": to != here["version"],
                                               "at_release": exact},
                release=release_flags(latest, between) if latest else None)
    body = ins.read(m.data)
    target = latest if plan.code["moves"] else (here.get("pin") or {})
    lc_fp = _UNSET                                       # the archivist fingerprint, computed once if a console asks
    for name, e in sorted(body["services"].items()):
        where, src = e.get("where"), e.get("source", "")
        row = {"name": name, "where": where, "from": e.get("version"), "to": to}
        if src.startswith("binary:") or name == "chain":
            from .manifest import host_platform
            want = (((target or {}).get("sources") or {}).get(src) or {}).get("platforms") or {}
            want = want.get(host_platform()) if isinstance(want, dict) else None
            if where == "local" and ins.binary_sha(want) and ins.binary_sha(want) != e.get("digest"):
                row["action"] = f"swap the binary for {ins.binary_sha(want)[:12]}, restart, health-check"
                plan.notes.append(f"{name}'s binary lives in arann's shared tools folder: other deployments on this "
                                  "machine that use it run the new build at their next restart")
            elif where == "local" and not ins.binary_sha(want) and e.get("digest") \
                    and (e.get("previous") or {}).get("digest") not in (None, e.get("digest")):
                row["action"] = "unchanged (the release names no build of it)"
                row["to"] = e.get("version")
                plan.notes.append(f"{name} runs a binary an earlier upgrade swapped in; this release names no build of "
                                  "it, so it stays as it is (the one it replaced is kept beside it as .previous)")
            else:
                row["action"] = ("not moved by upgrade (a node on a VM: by hand for now; a runtime: never)"
                                 if where == "gce" else "unchanged (the release carries no other build of it)")
                row["to"] = e.get("version")
        elif src == "console" and where == "local":
            # the console services run on this machine (S4b: adopted from a pinned mnem-cloud commit under
            # $ARANN_HOME/_arann/tools/console/<commit>/): moved by `arann console` once it can take a commit
            want = ((target or {}).get("sources") or {}).get("console", {}).get("commit")
            lc = local_console()
            if lc_fp is _UNSET:
                lc_fp = console_fingerprint(lc)
            # the plan runs on the OLD checkout: its fingerprint is the old archivist's. When the code moves, the
            # converge (new code) rebuilds a console of the same commit if the new archivist's packages differ
            rebuild = (want and want == e.get("commit") and plan.code["moves"] and lc is not None
                       and local_console_installed(lc, m) and lc.source_checkout(m) is not None)
            if want and console_behind(e, want, lc_fp):
                if lc is None:
                    row["action"] = f"not moved by upgrade yet (adopt mnem-cloud {want[:12]} with `arann console`)"
                elif not local_console_installed(lc, m):
                    row["action"] = "unchanged (the console is not installed here)"
                elif lc.source_checkout(m) is None:
                    row["action"] = (f"not moved: no mnem-cloud checkout is known for it (`arann console "
                                     f"{m.deployment} source <path>`)")
                else:
                    row["action"] = f"build mnem-cloud {want[:12]}, switch to it, restart, health-check"
            elif rebuild:
                row["action"] = (f"rebuild mnem-cloud {want[:12]} with the new Archivist's packages if they changed, "
                                 f"restart, health-check")
            else:
                row["action"] = "unchanged"
            if not moves(row["action"]):
                row["to"] = e.get("version")
        elif src == "console":
            want = ((target or {}).get("sources") or {}).get("console", {}).get("commit")
            row["action"] = ("redeploy from mnem-cloud " + want[:12] if want and want != e.get("commit")
                             else "unchanged" if want else "no console commit in the release: unchanged")
            if row["action"] != f"redeploy from mnem-cloud {(want or '')[:12]}":
                row["to"] = e.get("version")
        elif where in GCP_WHERE and name in sv.GCP_SYSTEM and refused(name) \
                and (plan.code["moves"] or e.get("commit") != here["commit"] or head_not_deployed(e)):
            row["action"] = f"refused: {refused(name)}"
            row["system_refused"] = True
        elif where in GCP_WHERE and pop(name) and head_not_deployed(e) and not plan.code["moves"] \
                and e.get("commit") == here["commit"]:
            row["action"] = (f"head not deployed: deploy {_book_of(name)}'s head again (or roll back, which files the "
                             f"previous release as a new version and deploys that)")
            row["head_not_deployed"] = True
        elif where == "local" and src == "archivist" and held_ahead(m, name, e, to):
            # S5: the person moved this service on its own to a release newer than the plan's target. Update all must
            # never take it back (and auto-update must never read it as something to move)
            row["action"] = f"unchanged (moved on its own to {e.get('version')}, newer than {to})"
            row["to"] = e.get("version")
        elif plan.code["moves"] or e.get("commit") != here["commit"]:
            row["action"] = {"local": "stop, start, health-check",
                             "appengine": "new version --no-promote, check its URL, then traffic",
                             "cloudrun": "new revision with no traffic, check it, then traffic"}.get(where, "converge")
            if where in GCP_WHERE and name in sv.GCP_SYSTEM and pop(name):
                row["action"] = (f"file the release into {_book_of(name)} (a chain write), then deploy that code "
                                 f"book's head: " + row["action"])
                row["files_into"] = _book_of(name)
        else:
            row["action"] = "unchanged"
            row["to"] = e.get("version")
        plan.services.append(row)
    filing = [s["name"] for s in plan.services if s.get("files_into")]
    if filing:
        # a populated system service's code is in its code book (§9, Q23): every update files there first, which
        # is a chain write, so the plan says so and auto-update stops and asks
        if plan.release is not None:
            plan.release = {**plan.release, "chain_write": True}
        plan.notes.append(f"{', '.join(filing)}: populated under /system, so the release is FILED into each code book "
                          f"first (signed by the custodian, on the person's word), only after the signed pin verifies "
                          f"and the checkout is clean, and then deployed from that head. IF THE UPGRADE FAILS after "
                          f"filing, its rollback files the PREVIOUS release into the same code book again, as a new "
                          f"version (a second chain write, signed the same way), and deploys that")
    if any(s.get("head_not_deployed") for s in plan.services):
        plan.notes.append("a code book's head is not deployed (a deploy after its file step failed): the old release "
                          "keeps running until the head is deployed or the previous release is filed again")
    if not body["services"]:
        plan.notes.append("installed.json records no service yet: `arann up` (or apply) records them")
    if here["dirty"]:
        plan.notes.append("this checkout has uncommitted changes: the code update refuses until they are set aside")
    if plan.code["moves"]:
        plan.notes.append("the code moves for this whole checkout: any other deployment run from it moves to the "
                          "new code at its next start (plan it with `arann upgrade <it> --plan`)")
        if plan.release and not plan.release["signed"]:
            plan.notes.append("the release pin is NOT verified: --apply refuses unless --allow-unverified is given")
    return plan


def held_ahead(m: Manifest, name: str, e: dict, to: str) -> bool:
    """S5: does this local service run a per-service pin of a release NEWER than `to`? Then a whole-deployment move
    to `to` leaves it where it is (it comes along once the checkout itself reaches or passes it)."""
    from . import svccode
    pin = svccode.active_pin(m.data, name)
    return bool(pin) and pin.get("commit") == e.get("commit") and _newer(str(pin.get("version")), str(to))


def _same(tag: str, version: str) -> bool:
    V = ins.version_tool()
    try:
        return V.parse(tag) == V.parse(version)
    except Exception:  # noqa: BLE001
        return False


def oldest_installed(m: Manifest, version: str) -> str:
    """The oldest release any of the deployment's services runs (or `version`, if none is older): the release
    flags must cover every release a service crosses, not only those the checkout crosses."""
    V = ins.version_tool()
    best = version
    for e in ins.read(m.data)["services"].values():
        # only the Archivist's own services: every converge re-records them, so an old version here means a service
        # that really runs old code. A binary, a node on a VM or a console stays recorded at the release it was first
        # seen under, and would hold every later plan's flags back for good
        if e.get("source") != "archivist":
            continue
        v = e.get("version")
        try:
            if isinstance(v, str) and V.parse(v) < V.parse(best):
                best = v
        except Exception:  # noqa: BLE001 — "unknown", a malformed version: not a release
            continue
    return best


def plan_for(m: Manifest, here: Optional[dict] = None) -> Plan:
    """The plan `--plan`, `--apply` and `--check` all use: the release flags over every release from the oldest a
    service runs to the newest."""
    here = here or checkout()
    return make_plan(m, latest=ins.latest_pin(), here=here,
                     between=releases_since(oldest_installed(m, here["version"])), system=system_view(m))


def plan_id(plan: Plan) -> str:
    """A fingerprint of what an apply would do (target, flags, each service's move): the Archivist UI's sheet passes
    it, so a plan that changed after the person saw it is refused rather than applied."""
    import hashlib
    body = {"code": plan.code, "release": plan.release,
            "services": [{k: s.get(k) for k in ("name", "where", "from", "to", "action")} for s in plan.services]}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:16]


class Locked(UpgradeError):
    pass


class upgrade_lock:
    """One upgrade of a deployment at a time, across processes (the Archivist UI's job, `arann keep`, a terminal)."""
    def __init__(self, data: Path):
        self.path = Path(data) / "upgrade" / "lock"
        self.fd = None

    def __enter__(self):
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.fd)
            self.fd = None
            raise Locked("another upgrade of this deployment is running; wait for it to finish (nothing moved)") \
                from None
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)                 # closing releases the lock
            self.fd = None
        return False


def local_console_installed(lc, m) -> bool:
    """Is the console installed on this machine? (Entries left behind by an uninstall do not count.)"""
    f = getattr(lc, "installed", None)
    try:
        return f is None or f(m.data) is not None
    except Exception:  # noqa: BLE001
        return False


def console_fingerprint(lc) -> Optional[str]:
    """This checkout's archivist fingerprint as the console builds see it (hashes every package file: call it once
    per plan or converge, not per entry), or None when it cannot be told."""
    fp = getattr(lc, "archivist_fingerprint", None) if lc is not None else None
    try:
        return fp() if fp else None
    except Exception:  # noqa: BLE001 — cannot tell: leave it (the next `up` says when a console is stale)
        return None


def console_behind(e: dict, want: str, fingerprint: Optional[str]) -> bool:
    """Does the local console entry `e` need a move to mnem-cloud `want`? Another commit, or the same commit built
    with another archivist than `fingerprint` (a release that moves only the Archivist must still rebuild the
    console, which carries its own copy of the archivist packages)."""
    if want != e.get("commit"):
        return True
    have = (e.get("detail") or {}).get("archivist")
    return bool(have and fingerprint and fingerprint != have)


def local_console():
    """arann.console (S4b) when this arann has it, else None: an upgrade then leaves a local console as it is."""
    try:
        from . import console as lc
    except Exception:  # noqa: BLE001
        return None
    return lc if all(hasattr(lc, f) for f in ("converge", "can_converge", "source_checkout")) else None


def _newer(a: str, b: str) -> bool:
    V = ins.version_tool()
    try:
        return V.parse(a) > V.parse(b)
    except Exception:  # noqa: BLE001
        return False


# ---- converge ----------------------------------------------------------------------------------------------------

def _journal(data: Path) -> Path:
    d = Path(data) / "upgrade"
    d.mkdir(parents=True, exist_ok=True)
    return d / "converge.json"


@dataclass
class Converge:
    """Bring every service to this checkout's code. `run` is gcloud, `fetch(url) -> status`, `backend` arann's."""
    m: Manifest
    here: dict
    run: Run
    fetch: Callable[[str], int]
    backend: object = None
    say: Say = print
    sleep: Callable[[float], None] = time.sleep
    repo: Path = REPO_ROOT
    console: Optional[Callable[..., list]] = None   # (entries, pin, force=False) -> services moved (U4)
    local_console: object = None    # arann.console (S4b): can_converge / converge / source_checkout, when present
    gcp_spec: Optional[dict] = None                              # spec.gcp of the deployment's arann.yaml
    download: Optional[Callable[[str, str, str, Path], Path]] = None   # (repo, tag, asset, dir) -> file (U5)
    moved: list = field(default_factory=list)
    # PR I2: a POPULATED system service (its code book recorded by `arann system`) is filed, then deployed from the head
    toolbox: Optional[Callable[[str, dict], dict]] = None     # call(tool, params) over the archive's local toolbox
    git: Optional[Callable[[list], tuple]] = None              # git over this checkout (objects only, never the tree)
    may_file: bool = False                                     # the person's --apply/--rollback; never auto-update
    pin_verified: Optional[Callable[[dict], bool]] = None      # does this checkout's release pin verify?
    # S5: after each local restart the service must confirm this checkout's build itself (arann.installed.confirm);
    # `arann upgrade --converge` always wires it. `core`: reinstall mnem-core from services/_wheels by hash when the
    # venv runs another version than this checkout pins (before any local service restarts)
    confirm: Optional[Callable[..., dict]] = None
    core: Optional[Callable[[], Optional[str]]] = None

    def all(self) -> dict:
        body = ins.read(self.m.data)["services"]
        jf = _journal(self.m.data)
        jf.write_text(json.dumps({"to": self.here["version"], "commit": self.here["commit"],
                                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                  "state": "running"}, indent=2) + "\n")
        done = []
        # the console half deployed by mnem cloud's deploy.py (on GCP); a console run on this machine is not its job
        console_entries = {n: e for n, e in body.items() if e.get("source") == "console" and e.get("where") != "local"}
        check = getattr(self.console, "preflight", None)
        if console_entries and check is not None:
            try:                                 # before ANY service moves: a console step that cannot run fails now
                check(console_entries, self.here.get("pin") or {})
            except Exception as e:  # noqa: BLE001
                jf.write_text(json.dumps({"state": "refused", "error": str(e)}, indent=2) + "\n")
                raise UpgradeError(f"{e}; nothing had moved") from None
        # the console run on this machine (S4b): `arann console`'s converge, checked before anything moves
        lc, lc_to, lc_from, lc_src = self.local_console, None, None, None
        lc_entries = {n: e for n, e in body.items() if e.get("source") == "console" and e.get("where") == "local"}
        want = (((self.here.get("pin") or {}).get("sources") or {}).get("console") or {}).get("commit")
        lc_fp = console_fingerprint(lc) if lc is not None and lc_entries and want else None
        if lc is not None and lc_entries and want and any(console_behind(e, want, lc_fp) for e in lc_entries.values()) \
                and local_console_installed(lc, self.m):
            lc_to = want
            try:
                lc_src = lc.source_checkout(self.m)
                why = None if lc_src is None else lc.can_converge(self.m, want, lc_src)
            except Exception as e:  # noqa: BLE001
                why = f"{type(e).__name__}: {e}"
            if lc_src is None and not why:   # as the plan says: the rest moves, the console stays where it is
                self.say(f"  console (this machine): not moved, no mnem-cloud checkout is known "
                         f"(`arann console {self.m.deployment} source <path>`)")
                lc_to = None
            if why:
                jf.write_text(json.dumps({"state": "refused", "error": why}, indent=2) + "\n")
                raise UpgradeError(f"the console on this machine cannot move to mnem-cloud {want[:12]}: {why}; "
                                   "nothing had moved")
        # a POPULATED system service files into its code book first: every condition is checked before anything moves
        book_rows, populated = self._populated_precheck(body)
        # the console lock for the WHOLE converge, taken before anything moves: a keep-healthy tick cannot start
        # midway, and the console's own step (last) never waits on one after everything else has moved
        held, lc_locked = contextlib.ExitStack(), False
        if lc_to and hasattr(lc, "console_lock"):
            try:
                held.enter_context(lc.console_lock(self.m.data, wait=300.0, say=self.say))
                lc_locked = True
            except BaseException as e:  # noqa: BLE001 — refused, timed out, or Ctrl-C while waiting: nothing moved
                why = f"the console on this machine is busy ({e or type(e).__name__})"
                jf.write_text(json.dumps({"state": "refused", "error": why}, indent=2) + "\n")
                if not isinstance(e, Exception):
                    raise
                raise UpgradeError(f"{why}; nothing had moved") from None
        with held:
            try:
                local = [n for n, e in body.items() if e.get("where") == "local" and e.get("source") == "archivist"
                         and e.get("commit") != self.here["commit"]
                         and not held_ahead(self.m, n, e, self.here["version"])]    # S5: never taken back
                if local and self.core is not None:
                    note = self.core()
                    if note:
                        self.say(f"  {note}")
                if local:
                    self.local(local)
                    done += local
                done += self.binaries(body)
                for name, e in sorted(body.items()):
                    if e.get("source") == "console":
                        continue
                    if name in book_rows:
                        if self.file_then_deploy(name, book_rows[name]):
                            done.append(name)
                        continue
                    if name in populated:      # populated and not moving: never touched (never from the checkout)
                        continue
                    if e.get("where") == "appengine" and name == "index":
                        if self.appengine_index(e):
                            done.append(name)
                    elif e.get("where") == "cloudrun" and name == "media":
                        if self.cloudrun_media(e):
                            done.append(name)
                console = console_entries
                if console and self.console is not None:
                    pin = self.here.get("pin") or {}
                    moved = self.console(console, pin)
                    if moved:
                        self.moved.append({"kind": "console", "entries": console})
                        done += sorted(moved)
                if lc_to:
                    # the LAST step, and arann.console's converge puts its own build back if it fails after the switch
                    # (before it, nothing moved): so nothing is recorded to put back here. When the code is rolled back,
                    # the next converge moves the console to the earlier release's commit the standard way
                    self.say(f"  console (this machine): moving to mnem-cloud {lc_to[:12]}")
                    try:
                        lc.converge(self.m, lc_to, checkout=lc_src, say=self.say, backend=self.backend,
                                    by="arann upgrade", **({"lock_held": True} if lc_locked else {}))
                    except Exception as e:  # noqa: BLE001
                        msg = str(e)
                        if "back failed too" in msg:     # arann.console could not put its previous build back
                            raise UpgradeError(f"CONSOLE STATE UNKNOWN on this machine (tell the person; do not retry): "
                                               f"{msg}") from None
                        raise UpgradeError(f"the console on this machine did not move ({msg})") from None
                    done += sorted(lc_entries)
            except Exception as e:  # noqa: BLE001 — put back what moved, then report
                self.say(f"converge failed: {e}")
                back = self.put_back()
                jf.write_text(json.dumps({"state": "failed", "error": str(e), "put_back": back}, indent=2) + "\n")
                raise UpgradeError(f"{e}; " + ("put back: " + ", ".join(back) if back else "nothing had moved")) from None
            jf.write_text(json.dumps({"state": "done", "to": self.here["version"], "moved": done}, indent=2) + "\n")
            return {"converged": done, "version": self.here["version"]}

    # -- populated system services (PR I2, design §9) ------------------------------------------------------------
    def _moves(self, e: dict) -> bool:
        """Would this converge deploy this GCP system service? A new commit, or a filed head not yet deployed."""
        return e.get("commit") != self.here["commit"] or head_not_deployed(e)

    def _populated_precheck(self, body: dict) -> tuple:
        """`({name: its /system row} to file and deploy, {every populated name})`, after every refusal, before anything
        moves. Populated-ness is the LEDGER's (`system_services_state`); installed.json must agree, and a service
        recorded populated here is never deployed while the ledger cannot be read (fail closed). Only the services
        that would MOVE are checked and need the person's word (`may_file`): one that stays as it is is left alone."""
        from . import systemsvc as sv
        from custodian_toolbox import system_services as ss
        names = [n for n in sv.GCP_SYSTEM if n in body and body[n].get("where") in GCP_WHERE]
        if not names:
            return {}, set()
        local = sv.local_populated(self.m)
        try:
            state = sv.ledger_state(self.toolbox)
            ledger, err = sv.ledger_populated(state), None
        except (Exception, SystemExit) as e:  # noqa: BLE001 — ToolboxUnreachable is a SystemExit
            state, ledger, err = None, None, str(e) or type(e).__name__
        # an unreadable ledger: every GCP system service may be populated, so none is touched from the checkout
        populated = set(names) if ledger is None else {n for n in names if n in local or n in ledger}
        moving = [n for n in names if self._moves(body[n])]
        for n in moving:
            why = sv.disagreement(n, ledger=ledger, local=local, unreadable=err)
            if why:
                raise UpgradeError(f"{why}; nothing had moved")
        filing = [n for n in moving if n in populated]
        if not filing:
            return {}, populated
        if not self.may_file:
            raise UpgradeError(f"{', '.join(filing)} would be filed into its code book (a chain write); auto-update "
                               f"never files, so it stops here and asks the person; nothing had moved")
        if self.toolbox is None or self.git is None or state is None:
            raise UpgradeError("the code books of the populated system services cannot be reached (no toolbox); "
                               "nothing had moved")
        if not (self.pin_verified or (lambda _h: False))(self.here):
            raise UpgradeError("this checkout's release pin does not verify, and a release is filed into a code book "
                               "only after its signed pin verifies; nothing had moved")
        try:
            ss.refuse_dirty(self.git)
        except ss.SystemServiceRefused as e:
            raise UpgradeError(f"{e}") from None
        rows = {}
        for n in filing:
            row = ss.populated(state, n)
            if row["code_book"] != (body[n].get("detail") or {}).get("code_book"):
                raise UpgradeError(f"{n}: installed.json names code book {(body[n].get('detail') or {}).get('code_book')}"
                                   f", the ledger {row['code_book']}; resolve that first; nothing had moved")
            rows[n] = row
        return rows, populated

    def _record_code(self, name: str, **fields) -> None:
        from . import systemsvc as sv
        e = ins.read(self.m.data)["services"][name]
        ins.record(self.m.data, self.m.deployment,
                   {name: {**e_fields(e), "detail": {**(e.get("detail") or {}), **fields}}}, by="arann upgrade")
        sv.mark_populated(self.m, [name])           # every code book record write keeps the marker

    def file_then_deploy(self, name: str, row: dict) -> bool:
        """FILE this checkout's release (from its commit's git objects) as a new version of /system/services/<name>/code, then
        deploy that head. The head is CLONED at the root just filed (the toolbox refuses any other root), checked by
        the one shared head check (`ss.refuse_unless_head`: the head IS that root and holds this release) and
        re-derived file by file (`ss.tree_matches`) BEFORE anything is built; the build then reads that clone only,
        never this checkout, and stamps the root on what it deploys. A deploy that fails after the file step leaves
        the old release running and the service marked "head not deployed" (`code_head` ahead of `code_root`);
        nothing is taken out of the book."""
        from custodian_toolbox import system_services as ss
        e = ins.read(self.m.data)["services"][name]
        detail = e.get("detail") or {}
        manifest = ss.release_from_commit(self.git, name, commit=self.here["commit"], tag=self.here.get("tag"),
                                          version=self.here.get("version"))
        head = row["head"]
        if head.get("commit") == manifest["commit"] and head.get("content_id") == manifest["content_id"]:
            root = head["root_kuri"]
            if root == detail.get("code_root") and e.get("commit") == self.here["commit"] \
                    and detail.get("head_deployed") is not False:
                return False                                   # the head runs already
        else:
            self.say(f"  {name}: filing {self.here.get('tag') or self.here['version']} into {_book_of(name)}")
            from .systemsvc import placement_of
            out = self.toolbox("file_system_release", {"service": name, "manifest": manifest,
                                                       "base_root": head.get("root_kuri"),
                                                       "placement": placement_of(e)})
            if out.get("status") != "done":
                raise UpgradeError(f"{name} was not filed into {_book_of(name)} "
                                   f"({out.get('reason') or out.get('status')}); nothing was deployed for it")
            root = out["code_root"]
        self._record_code(name, code_head=root, head_deployed=False)
        # the head, cloned AT THE ROOT JUST FILED (the toolbox refuses any other root), into a tree the build reads
        co = self.toolbox("checkout_system_head", {"service": name, "expected_root": root})
        if co.get("status") != "done" or not co.get("dep_dir"):
            raise UpgradeError(f"{name}: {_book_of(name)}'s head could not be cloned at {root} "
                               f"({co.get('reason') or co.get('status')}); nothing deployed for it (it is marked: head "
                               f"not deployed)")
        src = Path(co["dep_dir"])
        try:
            # THE HEAD CHECK, before anything is built: the one shared function (the toolbox's deploy_service calls it
            # too). The clone's root must be the head, and the head must hold exactly this release ...
            why = ss.refuse_unless_head(self.toolbox("system_services_state", {}), service=name,
                                        code_book=row["code_book"], expected_root=co.get("root_kuri"),
                                        content_id=manifest["content_id"])
            if why is None and co.get("root_kuri") != root:
                why = f"{name}: the clone is at {co.get('root_kuri')}, not the root just filed ({root})"
            # ... and the cloned files must re-derive to that release (the build reads them, not the manifest's word)
            why = why or ss.tree_matches(src, manifest)
            if why:
                raise UpgradeError(f"{why} (it is marked: head not deployed)")
            code = {"code_book": row["code_book"], "root_kuri": root, "commit": manifest["commit"],
                    "content_id": manifest["content_id"], "manifest": manifest}
            self.say(f"  {name}: deploying {_book_of(name)}'s head {root}")
            entry = ins.read(self.m.data)["services"][name]
            if name == "index":
                self.appengine_index(entry, source=src, code=code)
            else:
                self.cloudrun_media(entry, source=src, code=code)
        finally:
            shutil.rmtree(co.get("checkout_dir") or src, ignore_errors=True)    # the clone, once built
        self._record_code(name, code_book=row["code_book"], code_channel=row["code_channel"], code_root=root,
                          code_head=root, head_deployed=True)
        return True

    # -- local ---------------------------------------------------------------------------------------------------
    def local(self, names: list) -> None:
        from . import controller
        from .backends import label_for
        self.say(f"  restarting on {self.here['version']}: {', '.join(names)}")
        # recorded as unknown BEFORE they stop: if this converge dies between stop and start, the next converge
        # (or the rollback's) sees them as not on any code and starts them again
        body = ins.read(self.m.data)["services"]
        ins.record(self.m.data, self.m.deployment,
                   {n: {**e_fields(body[n]), "version": "unknown", "commit": None} for n in names if n in body},
                   by="arann upgrade (stopping)")
        from . import svccode
        since = datetime.now(timezone.utc)
        for n in names:
            self.backend.stop(label_for(self.m.deployment, n))
            svccode.clear_pin(self.m.data, n)    # a service moved on its own (S5) comes back to this checkout's code
        self.moved.append({"kind": "local", "names": names})
        result = controller.up(self.m, self.backend, say=lambda _m: None)
        bad = [n for n in names if n in result.waiting]
        if bad:
            raise UpgradeError(f"{', '.join(bad)} did not come back healthy: "
                               + "; ".join(f"{n}: {result.waiting[n]}" for n in bad))
        confirmed = {}
        if self.confirm is not None:
            # S5: healthy is not enough; each must report THIS checkout's build, or everything that moved is put back
            want = {"version": self.here["version"], "commit": self.here["commit"]}
            from .launch import builds_here
            ours = {s.name for s in self.m.local_services() if builds_here(self.m, s)}
            for n in [n for n in names if n in ours]:
                end = time.monotonic() + CONFIRM_WAIT
                while True:
                    c = self.confirm(self.m, n, want, since=since)
                    if c.get("ok") or time.monotonic() >= end:
                        break
                    self.sleep(1.0)
                if not c.get("ok"):
                    raise UpgradeError(f"{n} came back but does not confirm {self.here['version']}: {c.get('why')}")
                confirmed[n] = c
        ins.record_local(self.m, names)
        if confirmed and self.toolbox is not None:
            recs = [ins.install_record(self.m, n, c, by="arann upgrade") for n, c in sorted(confirmed.items())]
            ins.file_installs(self.m, recs, self.toolbox, say=self.say)

    # -- binaries (U5) --------------------------------------------------------------------------------------------
    def binaries(self, body: dict) -> list:
        """A local service that runs a binary the release pins with another sha256 for this platform: download the
        release asset, check its digest, keep the running binary beside it, swap, restart, health-check."""
        import hashlib
        import shutil
        import tempfile
        from . import controller, toolchain
        from .backends import label_for
        from .manifest import host_platform, tool_bin
        pin = self.here.get("pin") or {}
        plat = host_platform()
        moved = []
        for name, e in sorted(body.items()):
            src = str(e.get("source", ""))
            if e.get("where") != "local" or not src.startswith("binary:"):
                continue
            want = (((pin.get("sources") or {}).get(src) or {}).get("platforms") or {}).get(plat)
            tool = self.m.toolchain.get(src.split(":", 1)[1])
            if not ins.binary_sha(want) or tool is None or ins.binary_sha(want) == e.get("digest"):
                continue
            if not pin.get("repo") or not self.here.get("tag"):
                raise UpgradeError(f"{name}: the release pins a new {src} but not where to download it")
            with tempfile.TemporaryDirectory() as d:
                got = (self.download or gh_download)(pin["repo"], self.here["tag"], want["asset"], Path(d))
                digest = hashlib.sha256(Path(got).read_bytes()).hexdigest()
                if digest != want["sha256"]:
                    raise UpgradeError(f"{name}: the downloaded {want['asset']} has sha256 {digest}, the release "
                                       f"pins {want['sha256']}; nothing was swapped")
                if str(want["asset"]).endswith(".tar.gz"):
                    got = _unpack_one(Path(got), Path(d) / "unpacked")
                    inner = hashlib.sha256(got.read_bytes()).hexdigest()
                    if inner != ins.binary_sha(want):
                        raise UpgradeError(f"{name}: the binary inside {want['asset']} has sha256 {inner}, the "
                                           f"release pins {ins.binary_sha(want)}; nothing was swapped")
                cur = tool_bin(self.m.tools_dir, tool, plat)
                keep = cur.with_name(cur.name + ".previous")
                # the running binary is kept as .previous, unless it already IS the new build (a retry after a
                # put-back that failed): then the .previous on disk is the real old one and stays
                if cur.exists() and not (keep.exists() and
                                         hashlib.sha256(cur.read_bytes()).hexdigest() == ins.binary_sha(want)):
                    shutil.copy2(cur, keep)
                self.say(f"  {name}: swapping {src} for {want['sha256'][:12]} and restarting")
                # recorded BEFORE the swap: a failure inside adopt still gets the old binary put back
                self.moved.append({"kind": "binary", "service": name, "bin": str(cur), "keep": str(keep),
                                   "tool_dir": str(self.m.tools_dir / tool.name / tool.version)})
                toolchain.adopt(self.m.tools_dir, tool, plat, Path(got), say=lambda _m: None)
            self.backend.stop(label_for(self.m.deployment, name))
            result = controller.up(self.m, self.backend, say=lambda _m: None)
            if name in result.waiting:
                raise UpgradeError(f"{name} did not come back healthy on the new binary: {result.waiting[name]}")
            ins.record_local(self.m, [name])
            moved.append(name)
        return moved

    # -- App Engine ----------------------------------------------------------------------------------------------
    def _settings(self):
        from . import gcpplace, gcprender as gr
        placement = gcpplace.read(self.m.data) or {}
        if not placement:
            raise UpgradeError(f"{self.m.deployment} records a service on GCP but has no placement record")
        return placement, gr.GcpSettings.from_spec(self.gcp_spec, project=placement.get("project"),
                                                   region=placement.get("region"), zone=placement.get("zone"))

    def _gcloud(self, argv: list, what: str) -> str:
        rc, out = self.run(list(argv))
        if rc != 0:
            raise UpgradeError(f"{what}: {(out or '').strip().splitlines()[-1:] or ['failed']}")
        return (out or "").strip()

    def appengine_index(self, e: dict, *, source: Optional[Path] = None, code: Optional[dict] = None) -> bool:
        """The index on App Engine: a new version with no traffic, its URL checked, then the traffic. `source`/`code`
        (a POPULATED index, PR I2): build from the cloned code book head at `source`, never this checkout, into a
        folder of its own, and stamp `code` (the root) into the deployed folder (App Engine versions carry no
        labels). Without them: from this checkout, as before."""
        from . import gcpbuild
        from physical.appengine import gcloud_set_traffic_argv
        placement, s = self._settings()
        entries = ins.gcp_entries(placement, release=self.here, index_version="pending")
        if "index" not in entries:          # checked before anything moves: never a KeyError after the traffic
            raise UpgradeError("installed.json records the index on App Engine, but the placement record does not "
                               "place it there; run `arann where` and `arann apply --plan`")
        p = ["--project", s.project, "--quiet"]
        if source is None:
            root = gcpbuild.assemble(self.m.data / "gcp" / "rendered" / s.project, deployment=self.m.deployment,
                                     settings=s)
        else:                               # never `arann apply`'s rendered folder: that one is the checkout's
            root = gcpbuild.assemble(self.m.data / "gcp" / "rendered-code" / s.project, deployment=self.m.deployment,
                                     settings=s, services=Path(source) / "services", code_root=code)
        vid = version_id(root)
        old = (e.get("detail") or {}).get("version")
        if vid == old and e.get("commit") == self.here["commit"]:
            return False
        # the version serving NOW, from App Engine itself (the record may be stale): the way back
        serving = self._gcloud(["gcloud", "app", "versions", "list", "--service=index", "--project", s.project,
                                "--filter=traffic_split>0", "--sort-by=~traffic_split", "--format=value(id)"],
                               "index serving version").split()
        back = serving[0] if serving else None
        if back is None:                    # never move traffic without a way back
            raise UpgradeError("App Engine named no index version serving traffic, so there would be no way back; "
                               "nothing was deployed")
        if back == vid:                     # already serving this build: only the record moves
            ins.record(self.m.data, self.m.deployment, {"index": {
                **ins.gcp_entries(placement, release=self.here, index_version=vid)["index"]}}, by="arann upgrade")
            return False
        exists = self.run(["gcloud", "app", "versions", "describe", vid, "--service=index", "--project",
                           s.project, "--format=value(id)"])[0] == 0
        if not exists:
            idx = (Path(source) if source is not None else self.repo) / "services" / "index" / "deploy" / "index.yaml"
            if idx.exists():                # the queries the new code needs, before it can serve them
                self.say("  index: creating the Datastore indexes it needs")
                self._gcloud(["gcloud", "datastore", "indexes", "create", str(idx), *p], "datastore indexes")
            self.say(f"  index: deploying version {vid} with no traffic")
            self._gcloud(["gcloud", "app", "deploy", str(root / "index" / "app.yaml"), "--no-promote", "--version",
                          vid, *p], "index deploy")
        url = self._gcloud(["gcloud", "app", "versions", "describe", vid, "--service=index", "--project", s.project,
                            "--format=value(versionUrl)"], "index version url").splitlines()[-1].strip()
        self._check(url.rstrip("/") + "/health", f"index version {vid}")
        self.say(f"  index: {vid} answers; moving the traffic to it")
        self.moved.append({"kind": "appengine", "service": "index", "project": s.project, "to": vid, "back": back,
                           "entry": e_fields(e)})
        self._gcloud(gcloud_set_traffic_argv(service="index", version=vid, project=s.project), "index traffic")
        ins.record(self.m.data, self.m.deployment, {"index": {
            **ins.gcp_entries(placement, release=self.here, index_version=vid)["index"]}}, by="arann upgrade")
        return True

    def _check(self, url: str, what: str) -> None:
        last = None
        for _ in range(12):
            try:
                last = self.fetch(url)
            except Exception as ex:  # noqa: BLE001
                last = type(ex).__name__
            if last == 200:
                return
            self.sleep(5)
        raise UpgradeError(f"{what} did not answer {url} with 200 (last: {last}); it got NO traffic")

    # -- Cloud Run -----------------------------------------------------------------------------------------------
    def cloudrun_media(self, e: dict, *, source: Optional[Path] = None, code: Optional[dict] = None) -> bool:
        """The media server on Cloud Run: build, a revision with no traffic, Ready, then the traffic. `source`/`code`
        (a POPULATED media server, PR I2): the build context is the cloned code book head at `source`, never this
        checkout, and the image is stamped with the root (`mnem.release.root`, the toolbox's own label) through a
        generated Cloud Build config. Without them: from this checkout, as before."""
        from . import gcprender as gr
        placement, s = self._settings()
        if "media" not in ins.gcp_entries(placement, release=self.here):
            raise UpgradeError("installed.json records the media server on Cloud Run, but the placement record does "
                               "not place it there; run `arann where` and `arann apply --plan`")
        if code is None:
            t = tree(self.repo, "vendor/mnem-media-server", self.here["commit"])
        else:                               # the folder's tree as the FILED manifest names it (re-derived on clone)
            t = ((code.get("manifest") or {}).get("paths") or {}).get("vendor/mnem-media-server", "")
        if not t:
            raise UpgradeError("this checkout has no vendor/mnem-media-server to build the media server from")
        if code is None and (e.get("detail") or {}).get("tree") == t:
            if e.get("commit") != self.here["commit"]:     # same media code: only the record moves
                ins.record(self.m.data, self.m.deployment, {"media": {**e_fields(e), "version": self.here["version"],
                                                                     "commit": self.here["commit"]}},
                           by="arann upgrade")
            return False
        plan = gr.render(self.m, s, all_to_gcp=True)
        item = next((i for i in plan.items if i.id == "media"), None)
        if item is None:
            raise UpgradeError("the GCP plan has no media item to deploy from")
        build = next(list(a) for a in item.argvs if list(a[:3]) == ["gcloud", "builds", "submit"])
        deploy = next(list(a) for a in item.argvs if list(a[:3]) == ["gcloud", "run", "deploy"])
        image = build[build.index("--tag") + 1]
        tagged = f"{image}:{t[:12]}" if code is None else f"{image}:{t[:12]}-k{_root_tag(code['root_kuri'])}"
        region, P = s.region, ["--project", s.project, "--quiet"]
        current = serving_revision(self._gcloud(["gcloud", "run", "services", "describe", "media", "--region",
                                                 region, *P, "--format=json(status.traffic)"],
                                                "media current revision"))
        if not current:                     # never move traffic without a way back (checked before any build)
            raise UpgradeError("Cloud Run named no media revision serving traffic, so there would be no way back; "
                               "nothing was built or deployed")
        have = self.run(["gcloud", "artifacts", "docker", "images", "describe", tagged, *P])[0] == 0
        if not have and code is None:
            build[build.index("--tag") + 1] = tagged
            self.say(f"  media: building {tagged}")
            self._gcloud(build, "media build")
        elif not have:
            self.say(f"  media: building {tagged} from {_book_of('media')}'s head {code['root_kuri']}")
            with tempfile.TemporaryDirectory(prefix="media-build-") as cfgdir:
                self._gcloud(code_build_argv(build, source=Path(source), tag=tagged, code=code,
                                             version=self.here.get("version"), cfgdir=Path(cfgdir)),
                             "media build")
        deploy[deploy.index("--image") + 1] = tagged
        deploy += ["--no-traffic", "--tag", f"u{t[:12]}"]
        self.say("  media: a new revision with no traffic")
        self._gcloud(deploy, "media deploy")
        rev = self._gcloud(["gcloud", "run", "services", "describe", "media", "--region", region, *P,
                            "--format=value(status.latestCreatedRevisionName)"], "media new revision")
        ready = self._gcloud(["gcloud", "run", "revisions", "describe", rev, "--region", region, *P,
                              "--format=value(status.conditions[0].status)"], "media revision status")
        if ready.splitlines()[-1:] != ["True"]:
            raise UpgradeError(f"media revision {rev} is not Ready ({ready}); it got NO traffic")
        self.moved.append({"kind": "cloudrun", "service": "media", "project": s.project, "region": region,
                           "to": rev, "back": current, "entry": e_fields(e)})
        self._gcloud(["gcloud", "run", "services", "update-traffic", "media", "--region", region,
                      f"--to-revisions={rev}=100", *P], "media traffic")
        entry = ins.gcp_entries(placement, release=self.here)["media"]
        entry["detail"] = {**(e.get("detail") or {}), **entry["detail"], "revision": rev, "tree": t,
                           **({"image": tagged} if code is not None else {})}
        ins.record(self.m.data, self.m.deployment, {"media": entry}, by="arann upgrade")
        return True

    # -- putting back --------------------------------------------------------------------------------------------
    def put_back(self) -> list:
        from physical.appengine import gcloud_set_traffic_argv
        back = []
        for mv in reversed(self.moved):
            try:
                if mv["kind"] in ("appengine", "cloudrun") and not mv.get("back"):
                    back.append(f"{mv['service']}: COULD NOT PUT BACK (no version served before this upgrade was "
                                f"found; {mv['to']} keeps the traffic)")
                elif mv["kind"] == "appengine":
                    self._gcloud(gcloud_set_traffic_argv(service=mv["service"], version=mv["back"],
                                                         project=mv["project"]), "put back traffic")
                    _restore_entry(self.m, mv["service"], mv.get("entry"))
                    back.append(f"{mv['service']} → {mv['back']}")
                elif mv["kind"] == "cloudrun":
                    self._gcloud(["gcloud", "run", "services", "update-traffic", mv["service"], "--region",
                                  mv["region"], f"--to-revisions={mv['back']}=100", "--project", mv["project"],
                                  "--quiet"], "put back traffic")
                    _restore_entry(self.m, mv["service"], mv.get("entry"))
                    back.append(f"{mv['service']} → {mv['back']}")
                elif mv["kind"] == "console" and self.console is not None:
                    old = {e.get("commit") for e in mv["entries"].values()}
                    if len(old) == 1 and next(iter(old)):
                        self.console(mv["entries"], {"sources": {"console": {"commit": next(iter(old))}}},
                                     force=True)
                        back.append(f"console → {next(iter(old))[:12]}")
                elif mv["kind"] == "binary":
                    import hashlib
                    import shutil
                    from . import controller, toolchain
                    from .backends import label_for
                    keep, cur = Path(mv["keep"]), Path(mv["bin"])
                    if keep.exists():
                        # stopped FIRST, then swapped in by rename: a running executable is never written over
                        self.backend.stop(label_for(self.m.deployment, mv["service"]))
                        tmp = cur.with_name(cur.name + ".putback")
                        shutil.copy2(keep, tmp)
                        os.replace(tmp, cur)
                        (Path(mv["tool_dir"]) / toolchain.MARKER).write_text(
                            hashlib.sha256(cur.read_bytes()).hexdigest() + "\n")
                        controller.up(self.m, self.backend, say=lambda _m: None)
                        ins.record_local(self.m, [mv["service"]])
                        back.append(f"{mv['service']} → its previous binary")
                    else:
                        back.append(f"{mv['service']}: no previous binary was kept (it was the first)")
                elif mv["kind"] == "local":
                    # the code is still the new one here: the caller rolls the code back and converges again
                    back.append(f"{', '.join(mv['names'])}: restarted on this code (roll the code back to return)")
            except Exception as e:  # noqa: BLE001 — keep putting the rest back
                back.append(f"{mv.get('service') or mv.get('names')}: COULD NOT PUT BACK ({e})")
        return back


def gh_download(repo: str, tag: str, asset: str, dest: Path) -> Path:  # pragma: no cover - the real thing
    """A release asset, through the person's own `gh` login (the Archivist's repo is private)."""
    p = subprocess.run(["gh", "release", "download", tag, "--repo", repo, "--pattern", asset, "--dir", str(dest)],
                       capture_output=True, text=True, timeout=1800)
    if p.returncode != 0:
        raise UpgradeError(f"could not download {asset} of {tag}: {(p.stderr or p.stdout).strip()[-300:]}")
    return dest / asset


def _unpack_one(tgz: Path, dest: Path) -> Path:
    """The one regular file of a .tar.gz asset, written under `dest` by its base name only (no paths, no links)."""
    import tarfile
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tgz, "r:gz") as t:
        files = [mm for mm in t.getmembers() if mm.isfile()]
        if len(files) != 1:
            raise UpgradeError(f"{tgz.name}: a binary asset must hold exactly one file (it holds {len(files)})")
        base = Path(files[0].name).name
        if base in ("", ".", "..") or files[0].size > (1 << 30):
            raise UpgradeError(f"{tgz.name}: its file is not a plain binary name, or is over 1 GiB")
        out = dest / base
        out.write_bytes(t.extractfile(files[0]).read())
    out.chmod(0o755)
    return out


def e_fields(e: dict) -> dict:
    return {k: e[k] for k in ins.FIELDS if k in e}


def _restore_entry(m: Manifest, name: str, entry: Optional[dict] = None) -> None:
    """Put a service's record back to what it was before this converge moved it: `entry`, saved at the move (so a
    move whose record was never written restores nothing wrong), else the record's own `previous`."""
    if entry is None:
        entry = (ins.read(m.data)["services"].get(name) or {}).get("previous")
    if entry:
        ins.record(m.data, m.deployment, {name: e_fields(entry)}, by="arann upgrade (put back)")


def _root_tag(root_kuri: str) -> str:
    """A docker-tag-safe name for a code book root: the image a root builds is never reused for another root."""
    return hashlib.sha256(str(root_kuri).encode()).hexdigest()[:12]


def code_build_argv(build: list, *, source: Path, tag: str, code: dict, version: Optional[str], cfgdir: Path) -> list:
    """The media build argv for a POPULATED media server: the rendered `gcloud builds submit vendor/mnem-media-server
    --tag ...` turned into a build of the CLONED folder under `source`, through a generated Cloud Build config that
    stamps the image with `mnem.release.root` (and `.version`), the toolbox's own `build_config` (one recipe). The
    config file lives outside the build context. `--gcs-log-dir` is dropped: that config logs to Cloud Logging only."""
    from custodian_toolbox.tools.deploy import build_config
    argv = list(build)
    ctx = Path(source) / "vendor" / "mnem-media-server"
    sa = argv[argv.index("--service-account") + 1] if "--service-account" in argv else None
    cfg = build_config(context=".", dockerfile="Dockerfile", tag=tag, root_kuri=code["root_kuri"], version=version,
                       service_account=sa)
    path = Path(cfgdir) / "cloudbuild.json"
    path.write_text(json.dumps(cfg, sort_keys=True, indent=1))
    argv[argv.index("vendor/mnem-media-server")] = str(ctx)
    k = argv.index("--tag")
    argv[k:k + 2] = ["--config", str(path)]
    if "--gcs-log-dir" in argv:
        k = argv.index("--gcs-log-dir")
        del argv[k:k + 2]
    return argv


def version_id(root: Path) -> str:
    """The App Engine version for an assembled build, named by its content: the same function `arann apply` uses."""
    from .gcpapply import folder_digest
    return "a" + folder_digest(Path(root))[:12]


def serving_revision(traffic_json: str) -> Optional[str]:
    """The Cloud Run revision with the most traffic, from `--format=json(status.traffic)` (None if unreadable)."""
    try:
        body = json.loads(traffic_json or "{}")
    except ValueError:
        return None
    rows = ((body.get("status") or {}).get("traffic") or []) if isinstance(body, dict) else []
    rows = [r for r in rows if isinstance(r, dict) and r.get("revisionName")]
    if not rows:
        return None
    return max(rows, key=lambda r: r.get("percent") or 0)["revisionName"]


# ---- the two halves, each in its own process ------------------------------------------------------------------

def update_cmd(*args: str, repo: Path = REPO_ROOT) -> list:
    return [sys.executable, str(repo / "ops" / "update.py"), *args]


def converge_cmd(deployment: str, *extra: str) -> list:
    return [sys.executable, "-m", "arann", "upgrade", deployment, "--converge", "--yes", *extra]


def _call(argv: list) -> int:
    return subprocess.run(argv, env={**os.environ, CONVERGE_MARK: "1"}).returncode


def orchestrate(deployment: str, *, code_moves: bool, rollback: bool = False, to: Optional[str] = None,
                call: Callable[[list], int] = _call, say: Say = print, may_file: bool = False) -> dict:
    """`--apply`: the code (update.py, to exactly the planned tag `to`), then converge in a fresh process; a failed
    converge rolls the code back and converges again, so every service is back on the code it ran. `--rollback`:
    the code back, then converge; if the code does not move back, nothing else is touched.
    `may_file` (the person's own --apply/--rollback only, never the auto-update): converge may file a populated system
    service's release into its code book. Without it, converge refuses before anything moves when one would."""
    extra = ("--may-file",) if may_file else ()
    if rollback:
        if call(update_cmd("--rollback", "--yes")) != 0:
            raise UpgradeError("rollback: the code did not move back (see above); no service was touched")
        if call(converge_cmd(deployment, *extra)) != 0:
            raise UpgradeError("rollback: the services did not all converge on the code here; see above")
        return {"rolled_back": True}
    if code_moves and call(update_cmd("--apply", "--yes", *(["--to", to] if to else []))) != 0:
        raise UpgradeError("the code update failed and rolled itself back; no service was touched")
    if call(converge_cmd(deployment, *extra)) == 0:
        return {"applied": True}
    if not code_moves:
        raise UpgradeError("the services did not all converge; the ones that moved were put back")
    say("converge failed: moving the code back and converging the services on it again")
    back = call(update_cmd("--rollback", "--yes")) == 0 and call(converge_cmd(deployment, *extra)) == 0
    raise UpgradeError("the upgrade failed; " + ("everything is back on the previous release" if back else
                                                 "ROLLING BACK DID NOT FINISH: run `arann upgrade "
                                                 f"{deployment} --rollback --yes` and read its output"))


# ---- the daily check and the opt-in auto-update (U6) ----------------------------------------------------------
#
# `arann upgrade <dep> --check` fetches the release tags, plans, and writes <data>/upgrade/update-check.json; the
# Archivist UI's banner and Updates page, `arann where` and an agent at session start read that file (none of them
# fetches). `arann keep <dep> tick` runs the check once a day. With `arann upgrade <dep> --auto nightly --yes` (the
# person's opt-in) the tick also applies an update, but ONLY one whose pin is signed and verified, that is not
# breaking and writes to no chain, over every release in between; anything else waits for the person.

CHECK_SCHEMA = "mnem-update-check/v1"
CHECK_EVERY = 24 * 3600
AUTO_MODES = ("nightly", "off")


def check_file(data: Path) -> Path:
    return Path(data) / "upgrade" / "update-check.json"


def auto_file(data: Path) -> Path:
    return Path(data) / "upgrade" / "auto-update.json"


def _write(p: Path, body: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, p)


def read_check(data: Path) -> Optional[dict]:
    try:
        body = json.loads(check_file(data).read_text())
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) and body.get("schema") == CHECK_SCHEMA else None


def auto_mode(data: Path) -> str:
    try:
        mode = json.loads(auto_file(data).read_text()).get("mode")
    except (OSError, ValueError, AttributeError):
        return "off"
    return mode if mode in AUTO_MODES else "off"


def set_auto(data: Path, mode: str) -> None:
    if mode not in AUTO_MODES:
        raise UpgradeError(f"auto-update is one of {AUTO_MODES}")
    _write(auto_file(data), {"mode": mode, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})


def fetch_tags(run: Callable = subprocess.run) -> Optional[str]:
    """Fetch the release tags (`ops/update.py --json` checks with a fetch). The error, or None."""
    try:
        r = run(update_cmd("--json"), capture_output=True, text=True, timeout=180)
    except Exception as e:  # noqa: BLE001
        return f"could not run ops/update.py ({type(e).__name__})"
    if r.returncode != 0:
        return ((r.stderr or r.stdout or "").strip().splitlines() or ["ops/update.py failed"])[-1][:300]
    try:
        info = json.loads(r.stdout or "{}")
    except ValueError:
        return None
    return None if info.get("fetched", True) else str(info.get("fetch_error") or "fetch failed")[:300]


def _toolbox_or_none(m: Manifest):
    """The deployment's toolbox call (reads only here), or None when it runs none."""
    try:
        from . import systemsvc
        return systemsvc.toolbox_call_for(m, timeout=30.0)
    except (Exception, SystemExit):  # noqa: BLE001
        return None


def feed_check(m: Manifest, *, call=_UNSET, read=None) -> dict:
    """S4: the release feed, verified, and each service diffed against what it runs. Never raises."""
    from . import feed
    try:
        kw = {"call": _toolbox_or_none(m) if call is _UNSET else call}
        if read is not None:
            kw["read"] = read
        return feed.check(m, **kw)
    except Exception as e:  # noqa: BLE001
        return {"url": None, "ok": False, "error": f"the feed check failed ({type(e).__name__}: {e})"[:300],
                "services": [], "behind": []}


def check(m: Manifest, *, fetch: bool = True, run: Callable = subprocess.run,
          now: Optional[datetime] = None, keep_last_auto: bool = False, feed_call=_UNSET,
          feed_read=None) -> dict:
    """Fetch, plan, and record what an upgrade would move. Changes no service. A failed auto-update stays recorded
    only for the daily tick (`keep_last_auto`): the person's own Check or Apply clears it. The release feed (S4) is
    read AFTER the fetch, so a release it names can be checked against its tag here."""
    fetch_error = fetch_tags(run) if fetch else None
    here = checkout()
    plan = plan_for(m, here)
    behind = plan.behind()
    body = {"schema": CHECK_SCHEMA, "deployment": m.deployment,
            "checked_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
            "fetch_error": fetch_error, "error": None, "current": here["version"], "latest": plan.code["to"],
            "code_moves": plan.code["moves"], "at_release": plan.code["at_release"], "dirty": bool(here["dirty"]),
            # the same test `--apply` makes when the code does not move: the checkout IS the verified release
            "verified_here": bool(plan.code["at_release"] and (plan.release or {}).get("signed")
                                  and (plan.release or {}).get("version") == here["version"]),
            "behind": behind, "available": bool(plan.code["moves"] or behind), "plan_id": plan_id(plan),
            "release": plan.release, "services": plan.services, "notes": plan.notes, "auto": auto_mode(m.data),
            "feed": feed_check(m, call=feed_call, read=feed_read)}
    prior = read_check(m.data) or {}
    if keep_last_auto and prior.get("last_auto"):
        body["last_auto"] = prior["last_auto"]
    _write(check_file(m.data), body)
    return body


def refresh(m: Manifest) -> None:
    """After an apply or a rollback: the check file says what is true now (no fetch). Never raises."""
    try:
        check(m, fetch=False)
    except Exception:  # noqa: BLE001
        pass


def due(data: Path, now: Optional[datetime] = None) -> bool:
    body = read_check(data)
    if not body:
        return True
    try:
        at = datetime.fromisoformat(body["checked_at"])
    except (KeyError, ValueError, TypeError):
        return True
    return ((now or datetime.now(timezone.utc)) - at).total_seconds() >= CHECK_EVERY


def auto_allowed(body: dict) -> tuple[bool, str]:
    """May the opt-in auto-update apply what this check found? Never a breaking release, one that writes to a
    chain, or one whose pin is not verified (over every release in between)."""
    if not body.get("available"):
        return False, "nothing to move"
    if any(s.get("system_refused") for s in body.get("services") or []):
        return False, ("a populated system service cannot be deployed until the ledger and installed.json agree "
                       "(or the ledger can be read): it waits for the person")
    if any(s.get("files_into") or s.get("head_not_deployed") for s in body.get("services") or []):
        return False, ("a populated system service is filed into its code book first (a chain write): auto-update "
                       "never files; it stops and asks the person")
    if (body.get("last_auto") or {}).get("outcome") == "failed":
        return False, "the last auto-update failed: it waits until the person checks or applies"
    back = [s.get("name") for s in body.get("services") or [] if moves(str(s.get("action", "")))
            and s.get("from") and s.get("to") and _newer(str(s["from"]), str(s["to"]))]
    if back:
        return False, f"it would move {', '.join(back)} back to an older release: it waits for the person"
    if body.get("dirty"):
        return False, "this checkout has uncommitted changes"
    if not body.get("code_moves") and not body.get("verified_here"):
        return False, "this checkout is not exactly a verified release: services would move to code in no release"
    r = body.get("release") or {}
    if not r:
        return False, "no release pin to check it against"
    if not r.get("signed"):
        return False, f"the release pin is not verified ({r.get('signature') or 'no pin'})"
    if r.get("breaking"):
        return False, "a release in between is marked breaking: it waits for the person"
    if r.get("chain_write"):
        return False, "a release in between writes to a chain: it waits for the person"
    if body.get("code_moves") and not r.get("tag"):
        return False, "the release tag is not known"
    if body.get("fetch_error"):
        return False, f"the release tags could not be fetched ({body['fetch_error']})"
    return True, "signed, not breaking, no chain write"


def _file_pending(m: Manifest, call=_UNSET) -> str:
    """S3: `service_install` records that waited for the custodian's signature are filed again (each only while it
    still holds). A note for the keep log, or ""."""
    if not ins.read_pending(m.data):
        return ""
    out = ins.file_installs(m, [], _toolbox_or_none(m) if call is _UNSET else call, say=lambda _s: None)
    return ("; service_install records filed" if out.get("status") == "done"
            else f"; service_install records still wait ({out.get('reason')})")


def daily(m: Manifest, *, now: Optional[datetime] = None, run: Callable = subprocess.run,
          apply: Callable[..., dict] = None, say: Say = print) -> Optional[str]:
    """`arann keep tick`'s update step: the check once a day; with auto-update on, apply what `auto_allowed` lets
    through. Returns a line for the keep log, or None when no check was due."""
    if not due(m.data, now):
        return None
    try:
        body = check(m, run=run, now=now, keep_last_auto=True)
    except Exception as e:  # noqa: BLE001 — stamped, so the next tick does not fetch again within the day
        stamp = {"schema": CHECK_SCHEMA, "deployment": m.deployment, "available": False,
                 "checked_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
                 "error": str(e)[:300], "auto": auto_mode(m.data)}
        if (read_check(m.data) or {}).get("last_auto"):          # a failed auto-update stays blocking
            stamp["last_auto"] = read_check(m.data)["last_auto"]
        _write(check_file(m.data), stamp)
        return f"update check failed: {e}"
    pending = _file_pending(m)
    if not body["available"]:
        return f"update check: {m.deployment} is on {body['current']}, nothing to move" + pending
    head = (f"update available for {m.deployment}: {body['current']} → {body['latest']}"
            + (f" (services: {', '.join(body['behind'])})" if body["behind"] else ""))
    if body["auto"] != "nightly":
        return head + "; waiting for the person (Archivist UI → Updates, or `arann upgrade --plan`)"
    ok, why = auto_allowed(body)
    if not ok:
        return head + f"; auto-update did not apply it: {why}"
    rel = body.get("release") or {}
    try:
        with upgrade_lock(m.data):
            (apply or orchestrate)(m.deployment, code_moves=body["code_moves"],
                                   to=rel.get("tag") if body["code_moves"] else None, say=say)
        outcome = {"at": body["checked_at"], "to": body["latest"], "outcome": "applied"}
    except Locked as e:
        return head + f"; auto-update waited: {e}"
    except Exception as e:  # noqa: BLE001 — the tick goes on; the person reads it on the Updates page
        outcome = {"at": body["checked_at"], "to": body["latest"], "outcome": "failed", "error": str(e)[:500]}
    try:
        after = check(m, fetch=False, run=run, now=now)
    except Exception:  # noqa: BLE001 — the outcome is recorded whatever the re-check does
        after = body
    after["last_auto"] = outcome
    _write(check_file(m.data), after)
    return head + f"; auto-update {outcome['outcome']}" + (f": {outcome['error']}" if outcome.get("error") else "")


# ---- one service at a time (auto-update plan S5) ----------------------------------------------------------------
#
#   arann upgrade <dep> --service <name> --yes              this service to the release the verified feed names
#   arann upgrade <dep> --service <name> --rollback --yes   this service back to the build it ran before
#
# A local Archivist service only (a binary, the console, a service on GCP moves with Update all). The release must be
# the one the last check verified (feed.ok) and still verify now. The service gets its own code tree (arann.svccode),
# is restarted, and must then CONFIRM the target itself (its /version; a worker's start record): only then is
# installed.json written and the service_install record filed. A service that does not confirm is put back on what it
# ran, restarted, and no record is written.

CONFIRM_WAIT = 30.0


def _service_target(m: Manifest, name: str, *, rollback: bool, verified: Optional[dict]) -> dict:
    """{version, commit} the service moves to."""
    e = ins.read(m.data)["services"].get(name)
    if not e:
        raise UpgradeError(f"{name}: installed.json records no such service (arann up records it)")
    if rollback:
        prev = e.get("previous") or {}
        if not prev.get("commit") or not prev.get("version") or prev.get("version") == "unknown":
            raise UpgradeError(f"{name}: no earlier build is recorded to roll back to")
        return {"version": prev["version"], "commit": prev["commit"]}
    if not verified or not verified.get("ok"):
        raise UpgradeError(f"the release feed is not verified ({(verified or {}).get('error') or 'no check yet'}): "
                           f"check again; nothing moved")
    pin = verified["pin"]
    return {"version": pin["version"], "commit": (pin.get("sources", {}).get("archivist") or {}).get("commit")
            or pin["commit"]}


def move_service(m: Manifest, name: str, *, rollback: bool = False, backend=None, verified: Optional[dict] = None,
                 here: Optional[dict] = None, confirm: Optional[Callable[..., dict]] = None, call=_UNSET,
                 up_fn: Optional[Callable] = None, repo: Path = REPO_ROOT, say: Say = print,
                 sleep: Callable[[float], None] = time.sleep, wait: float = CONFIRM_WAIT,
                 clock: Callable[[], float] = time.monotonic) -> dict:
    """Move ONE local service (see above). Returns {service, from, to, record}; raises UpgradeError, after putting
    the service back, when it did not confirm."""
    from . import controller, svccode
    from .backends import label_for
    from .launch import builds_here
    svc = next((s for s in m.local_services() if s.name == name), None)
    if svc is None or not builds_here(m, svc):
        raise UpgradeError(f"{name} is not one of this archive's own local services; it moves with Update all")
    here = here or checkout()
    target = _service_target(m, name, rollback=rollback, verified=verified)
    e = ins.read(m.data)["services"][name]
    if (e.get("version"), e.get("commit")) == (target["version"], target["commit"]):
        raise UpgradeError(f"{name} already runs {target['version']}; nothing moved")
    if not rollback and not _newer(str(target["version"]), str(e.get("version"))):
        raise UpgradeError(f"{name} runs {e.get('version')}; {target['version']} is not newer (a step back is "
                           f"--rollback); nothing moved")
    on_checkout = target["commit"] == here["commit"] and not here.get("dirty")
    if not on_checkout:
        why = svccode.changes_dependencies(repo, here["commit"], target["commit"])
        if why:
            raise UpgradeError(f"{target['version']} changes dependencies ({', '.join(why[:3])}); the shared venv "
                               f"cannot run it beside the rest: use Update all; nothing moved")
        core, have = svccode.core_at(repo, target["commit"]), svccode.venv_core()
        if core.get("version") and core["version"] != have:
            raise UpgradeError(f"{target['version']} needs mnem-core {core['version']}, the venv runs {have}: use "
                               f"Update all (it reinstalls mnem-core); nothing moved")
    prior_pin = svccode.read_pin(m.data, name)
    try:
        root = None if on_checkout else svccode.materialize(m, target["commit"], repo)
    except svccode.CodeError as err:
        raise UpgradeError(f"{name}: the release's code could not be made ({err}); nothing moved") from None
    confirm = confirm or ins.confirm
    up_fn = up_fn or (lambda: controller.up(m, backend, say=lambda _s: None))
    label = label_for(m.deployment, name)

    def restart_on(pin: Optional[dict]) -> datetime:
        if pin:
            svccode.set_pin(m.data, name, version=pin["version"], commit=pin["commit"], root=Path(pin["root"]))
        else:
            svccode.clear_pin(m.data, name)
        t0 = datetime.now(timezone.utc)
        backend.stop(label)
        res = up_fn()
        if name in getattr(res, "waiting", {}):
            raise UpgradeError(f"{name} did not come back: {res.waiting[name]}")
        return t0

    def confirmed(want: dict, since: datetime) -> dict:
        end = clock() + wait
        while True:
            c = confirm(m, name, want, since=since)
            if c.get("ok") or clock() >= end:
                return c
            sleep(1.0)

    say(f"  {name}: {e.get('version')} → {target['version']}" + (" (roll back)" if rollback else ""))
    new_pin = None if on_checkout else {**target, "root": str(root)}
    try:
        since = restart_on(new_pin)
        c = confirmed(target, since)
        if not c.get("ok"):
            raise UpgradeError(f"{name} did not confirm {target['version']}: {c.get('why')}")
    except Exception as err:  # noqa: BLE001 — put it back on what it ran, then report
        back = "put back on " + str(e.get("version"))
        try:
            since = restart_on(prior_pin)
            c = confirmed({"version": e.get("version"), "commit": e.get("commit")}, since)
            if not c.get("ok"):
                back += f", but it does not confirm that either ({c.get('why')}): look at it now"
        except Exception as e2:  # noqa: BLE001
            back = f"putting it back failed too ({e2}): look at it now"
        raise UpgradeError(f"{err}; {back}; no record was written") from None
    ins.record(m.data, m.deployment, {name: {"where": "local", "source": "archivist", "version": target["version"],
                                             "commit": target["commit"]}},
               by="arann upgrade --service" + (" --rollback" if rollback else ""))
    rec = ins.install_record(m, name, c, by="arann upgrade --service" + (" --rollback" if rollback else ""))
    filed = ins.file_installs(m, [rec], _toolbox_or_none(m) if call is _UNSET else call, say=say)
    return {"service": name, "from": e.get("version"), "to": target["version"], "record": filed.get("status"),
            "confirmed_by": c.get("confirmed_by")}


def reinstall_core(*, run: Callable = subprocess.run, repo: Path = REPO_ROOT, python: str = sys.executable) -> Optional[str]:
    """S5: when the venv the local services run in has another mnem-core than this checkout pins, install the pinned
    wheel from services/_wheels BY HASH (no index, no dependencies). A note, or None when nothing had to move."""
    from . import svccode
    want = ins.core_pin(repo)
    have = svccode.venv_core()
    if not want or want.get("version") == have:
        return None
    wheels = Path(repo) / "services" / "_wheels"
    argv = [python, "-m", "pip", "install", "--no-index", "--find-links", str(wheels), "--no-deps",
            "--require-hashes", "--force-reinstall", "-r", str(wheels / "mnem-core.txt")]
    r = run(argv, capture_output=True, text=True)
    if r.returncode != 0:
        raise UpgradeError(f"mnem-core {want['version']} could not be installed from services/_wheels by hash: "
                           f"{(r.stderr or r.stdout or '').strip()[-300:]}")
    return f"mnem-core {have} → {want['version']} (from services/_wheels, by hash)"


def verified_release(m: Manifest, *, read=None, pins=None, tag_commit=None) -> dict:
    """The release feed read and verified NOW (never the last check's word): feed.verify's answer plus `error`."""
    from . import feed
    try:
        rec = feed.load(feed.feed_url(m.data), read or feed.fetch)
        kw = {k: v for k, v in (("pins", pins), ("tag_commit", tag_commit)) if v is not None}
        v = feed.verify(rec, **kw)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:300] or type(e).__name__, "pin": {}}
    return {**v, "error": v["why"] or None, "version": rec["version"]}
