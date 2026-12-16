"""`arann system <dep> plan|apply`: populate `/system/` after the first install, or adopt an existing archive's running
system services (actants-and-invites design §9, Q23; PR I1).

    arann system <dep> plan [--json]                         the dry run; changes nothing
    arann system <dep> apply --yes --expect <plan_digest>    on the person's word: what the dry run showed

The logic is the toolbox's (`custodian_toolbox.system_services`: the catalog, the release read from the RECORDED commit,
the plan and its digest); this is arann's half: what only arann can read. The install record (`installed.json`: which
system services run, from which commit), the git checkout (refused when dirty; the release is read from git objects at
the recorded commit, never the working tree), and what RUNS on GCP:

  media   Cloud Run's serving image (`gcloud run services describe media`), whose tag is its folder's tree (12);
  index   App Engine's serving version id, against `a<digest>` of the folder `gcpbuild.assemble` builds, which can be
          computed only when the recorded commit is the clean checkout's HEAD; otherwise "cannot tell".

The writes go to the archive's local toolbox (`populate_system_service`, signed by the custodian in the wallet), one
service at a time, after the plan is made AGAIN and its digest still equals the one the person said yes to. A service
whose running build DIFFERS is left unless `--include-differs` says the person decided to file it anyway. Nothing is
redeployed. Each service that lands records its code book, channel and root in installed.json.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Optional

from custodian_toolbox import system_services as ss

from . import installed as ins
from .manifest import REPO_ROOT, Manifest

Call = Callable[[str, dict], dict]
Gcloud = Callable[[list], tuple]


class SystemError_(RuntimeError):
    """The step could not run; the message says why and what was already done."""


def make_call(http: Callable, *, timeout: float = 900.0, poll: float = 0.5, sleep: Callable = time.sleep,
              clock: Callable = time.monotonic) -> Call:
    """`call(tool, params)` over the archive's local toolbox (`POST /runs`, then wait for the run)."""
    def call(tool: str, params: dict) -> dict:
        code, out = http("POST", "/runs", {"tool": tool, "params": params})
        if code != 200 or not isinstance(out, dict) or "id" not in out:
            raise SystemError_(f"the toolbox would not start {tool} ({code}: {out})")
        deadline = clock() + timeout
        while True:
            code, st = http("GET", f"/runs/{out['id']}")
            if code != 200 or not isinstance(st, dict):
                raise SystemError_(f"the toolbox lost track of {tool} ({code})")
            if st.get("state") == "done":
                return st.get("result") if isinstance(st.get("result"), dict) else {}
            if st.get("state") in ("failed", "parked"):
                return {"status": "failed", "reason": str(st.get("error") or st.get("state"))}
            if clock() >= deadline:
                raise SystemError_(f"{tool} is still waiting after {int(timeout)} s (is the wallet answering?)")
            sleep(poll)
    return call


# ---- IS A SYSTEM SERVICE POPULATED? The LEDGER says; installed.json only has to agree (PR I2 review) ---------------

#: the system services with a code book that arann deploys (to GCP)
GCP_SYSTEM = ("index", "media")
#: installed.json's code book fields: `arann apply` carries them forward (gcpapply._record_installed_parts)
CODE_KEYS = ("code_book", "code_channel", "code_root", "code_head", "head_deployed")


def marker_path(data: Path) -> Path:
    """`arann system apply`'s own record of what it populated: nothing else writes it, so a rewritten installed.json
    cannot make a populated service look unpopulated while the toolbox cannot be asked."""
    return Path(data) / "system" / "populated.json"


def _booked(data: Path) -> set:
    return {n for n, e in ins.read(data)["services"].items()
            if n in GCP_SYSTEM and (e.get("detail") or {}).get("code_book")}


def _marked(data: Path) -> set:
    try:
        return set(json.loads(marker_path(data).read_text()).get("services") or []) & set(GCP_SYSTEM)
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def local_populated(m: Manifest) -> set:
    """What THIS machine recorded as populated: an installed.json entry with a code book, or the marker."""
    return (_booked(m.data) | _marked(m.data)) & set(GCP_SYSTEM)


def sync_marker(m: Manifest) -> None:
    """Every installed.json entry with a code book is in the marker too (one written before the marker existed, by
    I1's `arann system apply`, included). The marker only ever grows: it adds refusals, never removes one."""
    if _booked(m.data) - _marked(m.data):
        mark_populated_at(m.data, _booked(m.data))


def mark_populated(m: Manifest, names) -> None:
    mark_populated_at(m.data, names)


def mark_populated_at(data: Path, names) -> None:
    """Add `names` to the marker. EVERY write of a code book record calls this: populate, the record restore, the
    upgrade's own records, and `arann apply` carrying a code book forward."""
    p = marker_path(data)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"services": sorted((_booked(data) | _marked(data) | set(names)) & set(GCP_SYSTEM))},
                            indent=1) + "\n")


def placement_of(entry: dict) -> Optional[dict]:
    """Where an installed GCP system service runs (`{project, service, region?}` from its installed.json detail), filed
    with each release so the toolbox's `deploy_service` can refuse any other deploy THERE. None when not recorded."""
    d = (entry or {}).get("detail") or {}
    if not d.get("project") or not d.get("service"):
        return None
    return {"project": d["project"], "service": d["service"], **({"region": d["region"]} if d.get("region") else {})}


def toolbox_call_for(m: Manifest, *, timeout: float = 120.0) -> Optional[Call]:
    """The archive's local toolbox as a `call(tool, params)`; None when this deployment runs no toolbox."""
    try:
        m.service("toolbox")
    except (KeyError, AttributeError):
        return None
    from .cli import _toolbox_call  # noqa: PLC0415 — cli imports this module

    return make_call(lambda method, path, body=None, timeout=30.0: _toolbox_call(m, method, path, body, timeout),
                     timeout=timeout)


def ledger_state(call: Optional[Call]) -> Optional[dict]:
    """`/system` as the ledger holds it, through the toolbox. None: this deployment runs no toolbox, so nothing can
    have been populated (populating needs it). Raises SystemError_ when the toolbox is there but cannot answer."""
    if call is None:
        return None
    st = call("system_services_state", {})
    if not isinstance(st, dict) or st.get("status") in ("failed", "refused", "routed"):
        raise SystemError_(f"the toolbox could not read /system: {(st or {}).get('reason') or (st or {}).get('status')}")
    return st


def ledger_populated(state: Optional[dict]) -> set:
    return {n for n in GCP_SYSTEM if state is not None and ss.populated(state, n)}


def never_founded(m: Manifest) -> bool:
    """No founding was ever begun here (neither `founding.json` nor `founding-started.json`). Then the custodian's
    inventory, where /system is registered, does not exist yet, so NOTHING can have been populated: the first
    `arann apply` of a GCP install runs before `arann up` and `arann found` (the toolbox has no chain and no inventory
    coordinates yet), and must deploy index and media from the checkout as before."""
    from .found import Places  # noqa: PLC0415
    p = Places(m.data)
    return not p.founding.exists() and not p.started.exists()


def disagreement(name: str, *, ledger: Optional[set], local: set, unreadable: Optional[str] = None) -> Optional[str]:
    """Why `name` cannot be deployed until the person settles it, or None. `ledger` None: the ledger could not be read
    (`unreadable` says why). Fails closed: a service this machine recorded as populated is never deployed while the
    ledger cannot be asked, and the ledger and installed.json must agree.

    A deployment that runs NO toolbox reads as an empty ledger (`ledger_state(None)`), never as unreadable:
    populating needs the toolbox, so nothing there can be populated. A toolbox that is there but cannot be read
    refuses EVERY GCP system service, whatever this machine recorded (the local record can be lost, and a
    service populated before the marker existed has none: S3 of the I2 re-review)."""
    if ledger is None:
        return (f"the archive's toolbox is configured but /system cannot be read ({unreadable or 'no answer'}), so "
                f"whether {name} is populated (and may deploy only its code book's head) cannot be told: start the "
                f"toolbox (`arann up`), check it has the archive's inventory coordinates (set by `arann found`), and "
                f"try again; nothing moved"
                + (" (this machine also records it as populated)" if name in local else ""))
    if (name in ledger) and name not in local:
        return (f"the ledger shows {ss.system_path(name)} populated, but installed.json does not record its code book (an "
                f"`arann apply` from before this fix rewrote it): run `arann system plan`, then `arann system apply` "
                f"to record it again; {name} is not deployed from the checkout")
    if name in local and name not in ledger:
        return (f"installed.json records a code book for {name}, but the ledger has no {ss.system_path(name)} head: resolve "
                f"that first (another chain? a removed book?); {name} is not deployed")
    return None


def git_runner(repo: Path = REPO_ROOT) -> ss.Git:  # pragma: no cover — the real git; tests use a repo in tmp_path
    def run(argv: list) -> tuple:
        p = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True, timeout=120)
        if argv[:2] == ["cat-file", "blob"]:
            return p.returncode, p.stdout
        return p.returncode, p.stdout.decode("utf-8", "replace")
    return run


def release_tag(git: ss.Git, commit: str) -> Optional[str]:
    rc, out = git(["tag", "--points-at", commit, "--list", "v*"])
    tags = [t for t in str(out).split() if t] if rc == 0 else []
    return max(tags, key=_tag_order) if tags else None


def _tag_order(tag: str) -> tuple:
    """VERSION order (v0.10.0 after v0.9.0), not the alphabet's; a tag that is not a version sorts first."""
    import re
    m = re.match(r"^v(\d+)\.(\d+)\.(\d+)(.*)$", tag)
    if not m:
        return (0, (), tag)
    return (1, tuple(int(x) for x in m.groups()[:3]), m.group(4) == "", m.group(4))


def _head(git: ss.Git) -> Optional[str]:
    rc, out = git(["rev-parse", "HEAD"])
    return str(out).strip() if rc == 0 else None


def running_of(name: str, entry: dict, placement: Optional[dict], gcloud: Gcloud) -> Optional[str]:
    """What runs now, read from GCP (never the install record): media's serving image, the index's serving version.
    None when it cannot be read."""
    project = (entry.get("detail") or {}).get("project") or (placement or {}).get("project")
    if not project:
        return None
    if name == "media":
        region = (entry.get("detail") or {}).get("region") or (placement or {}).get("region")
        if not region:
            return None
        rc, out = gcloud(["gcloud", "run", "services", "describe", "media", "--region", region, "--project", project,
                          "--format=value(spec.template.spec.containers[0].image)"])
    elif name == "index":
        rc, out = gcloud(["gcloud", "app", "versions", "list", "--service=index", "--project", project,
                          "--filter=traffic_split>0", "--sort-by=~traffic_split", "--format=value(id)"])
    else:
        return None
    got = str(out or "").split()
    return got[0] if rc == 0 and got else None


def gather(m: Manifest, *, git: ss.Git, gcloud: Gcloud, call: Call,
           index_version: Callable[[], Optional[str]] = lambda: None,
           placement: Optional[dict] = None) -> dict:
    """The dry run (`plan_populate`'s answer). Refuses a dirty checkout. Writes nothing anywhere."""
    ss.refuse_dirty(git)
    entries = ins.read(m.data)["services"]
    head = _head(git)
    manifests, running = {}, {}
    for name, e in sorted(entries.items()):
        if name not in ss.CATALOG or e.get("source") != "archivist" or e.get("where") not in ("appengine", "cloudrun"):
            continue
        commit = e.get("commit")
        tag = release_tag(git, commit) if commit else None
        manifests[name] = ss.release_from_commit(git, name, commit=commit, tag=tag, version=e.get("version"))
        iv = index_version() if name == "index" and manifests[name]["commit"] == head else None
        expected = ss.expected_running(name, manifests[name], index_version=iv)
        seen = running_of(name, e, placement, gcloud)
        running[name] = {"status": ss.compare_running(name, seen, expected), "running": seen, "expected": expected}
    state = call("system_services_state", {})
    if state.get("status") in ("failed", "refused", "routed"):
        raise SystemError_(f"the toolbox could not read /system: {state.get('reason') or state.get('status')}")
    # WHERE each runs, from installed.json: shown in the plan and under its digest, and filed with the release
    placements = {name: placement_of(entries[name]) for name in manifests}
    planned = ss.plan_populate(entries=entries, manifests=manifests, running=running, state=state,
                               placements=placements)
    planned["manifests"] = manifests
    planned["state"] = state
    # populated on the ledger, but installed.json lost the code book: apply records it again (a local write only)
    planned["restore"] = sorted(n for n in manifests if ss.populated(state, n)
                                and not (entries[n].get("detail") or {}).get("code_book"))
    return planned


def apply(m: Manifest, *, expect: str, git: ss.Git, gcloud: Gcloud, call: Call,
          index_version: Callable[[], Optional[str]] = lambda: None, placement: Optional[dict] = None,
          include_differs: bool = False, say: Callable[[str], None] = print) -> dict:
    """Plan AGAIN, refuse unless its digest is `expect`, then populate each service still to populate (one toolbox
    run each) and record its code book in installed.json. Stops at the first failure and says what landed."""
    planned = gather(m, git=git, gcloud=gcloud, call=call, index_version=index_version, placement=placement)
    if planned["plan_digest"] != expect:
        return {"status": "refused", "plan_digest": planned["plan_digest"],
                "reason": "the plan moved since the dry run the yes was given to (or that is not its digest): plan "
                          "again. Nothing was written"}
    done, left = [], []
    for row in planned["plan"]["services"]:
        if row["status"] == "to populate" and row["running"].get("status") == ss.DIFFERS and not include_differs:
            left.append({"service": row["service"], "why": "what runs differs from the recorded commit; file it "
                                                           "anyway with --include-differs, or redeploy first"})
    restored = _restore_records(m, planned, say)
    for row in ss.to_apply(planned, include_differs=include_differs):
        name = row["service"]
        say(f"  {name}: {ss.system_path(name)} and its code book, release {row['release']['release_tag'] or row['release']['commit'][:12]}")
        out = call("populate_system_service", {"service": name, "manifest": planned["manifests"][name],
                                               "placement": row.get("placement")})   # the one the digest covers
        if out.get("status") != "done":
            return {"status": "stopped", "plan_digest": expect, "done": done, "left": left,
                    "failed": {"service": name, "reason": out.get("reason") or out.get("status"),
                               "made": out.get("made") or []}}
        e = ins.read(m.data)["services"][name]
        detail = {**(e.get("detail") or {}), "code_book": out["code_book"], "code_channel": out["code_channel"],
                  "code_root": out["code_root"], "head_deployed": row["running"].get("status") == ss.MATCHES}
        ins.record(m.data, m.deployment, {name: {**{k: e.get(k) for k in ins.FIELDS}, "detail": detail}},
                   by="arann system")
        mark_populated(m, [name])
        done.append({"service": name, "code_book": out["code_book"], "code_root": out["code_root"],
                     "already": bool(out.get("already"))})
    return {"status": "done", "plan_digest": expect, "done": done, "left": left, "redeployed": [],
            "restored": restored}


def _restore_records(m: Manifest, planned: dict, say: Callable[[str], None]) -> list:
    """A service the ledger shows POPULATED whose installed.json entry lost its code book: record it again from the
    ledger (no chain write). Its head is the release it runs ("already populated") or another one, which is then
    marked "head not deployed" so the next `arann upgrade` deploys that head, never the checkout."""
    out = []
    state = planned.get("state") or {}
    for row in planned["plan"]["services"]:
        name = row["service"]
        led = ss.populated(state, name)
        e = ins.read(m.data)["services"].get(name)
        if led is None or e is None or (e.get("detail") or {}).get("code_book"):
            continue
        same = row["status"] == "already populated" and row["running"].get("status") == ss.MATCHES
        detail = {**(e.get("detail") or {}), "code_book": led["code_book"], "code_channel": led["code_channel"],
                  "code_head": led["head"]["root_kuri"], "head_deployed": same,
                  **({"code_root": led["head"]["root_kuri"]} if same else {})}
        ins.record(m.data, m.deployment, {name: {**{k: e.get(k) for k in ins.FIELDS}, "detail": detail}},
                   by="arann system")
        mark_populated(m, [name])
        say(f"  {name}: recorded its code book again from the ledger"
            + ("" if same else " (its head is not what runs: marked head not deployed)"))
        out.append(name)
    return out


def _placement_text(pl: Optional[dict]) -> str:
    if not pl:
        return "(none recorded: the deploy check keys on the code book only)"
    return f"project {pl['project']} service {pl['service']}" + (f" region {pl['region']}" if pl.get("region") else "")


def render(planned: dict, deployment: str) -> str:
    p = planned["plan"]
    lines = [f"/system for {deployment}: dry run (nothing was written)"]
    for r in p["services"]:
        rel = r["release"]
        lines.append(f"  {r['service']:<8} {r['where']:<10} {r['status']}")
        lines.append(f"           release {rel['release_tag'] or '(no tag)'} commit {rel['commit']} tree {rel['tree']} "
                     f"({rel['files']} files)")
        lines.append(f"           placement: {_placement_text(r.get('placement'))}")
        lines.append(f"           running: {r['running']['status']} ({r['running'].get('running') or '?'} vs "
                     f"{r['running'].get('expected') or '?'})")
        for s in r["steps"]:
            lines.append(f"           - {s['step']}: " + ", ".join(f"{k}={v}" for k, v in s.items() if k != "step"))
    for name in planned.get("restore") or []:
        lines.append(f"  {name:<8} populated on the ledger, but installed.json lost its code book: apply records it "
                     f"again (no chain write)")
    for s in p["not_code_booked"]:
        lines.append(f"  {s['service']:<8} {str(s.get('where')):<10} not code-booked: {s['why']}")
    lines.append(f"  plan_digest {planned['plan_digest']}")
    lines.append(f"Each create and file is a chain write signed by the custodian. On the person's yes:\n"
                 f"  arann system {deployment} apply --yes --expect {planned['plan_digest']}")
    return "\n".join(lines)


def as_json(planned: dict) -> str:
    return json.dumps({"plan": planned["plan"], "plan_digest": planned["plan_digest"],
                       "restore": planned.get("restore") or []}, indent=2, default=str)
