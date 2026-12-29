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
       - a local binary the release rebuilt (U5: the media server), in a git checkout only;
       - the chain's node and a chain RUNTIME: NEVER, by any route. The node is the chain's own step and its own yes,
         the runtime a sudo act; the plan only says when the release has a newer one (`chain_upgrade`).
     Each service is recorded in installed.json as it lands. If one fails, every service this converge moved is put
     back (traffic to the version or revision it replaced; a local service restarted) before it reports.

Because converge always means "match the code checked out here", a rollback is the same two halves backwards:
`ops/update.py --rollback --yes` puts the code back, then converge brings the services back to it. The App Engine
version and Cloud Run image of the earlier code still exist, so going back deploys nothing new: it moves traffic.

Nothing here writes to a chain. A release marked breaking or with a chain write is shown in the plan; applying it is
still the person's yes (the opt-in auto-update, U6, never applies one). The plan's flags cover EVERY release between
this checkout and the target, not only the newest. A release whose pin is not verified is applied only with
`--allow-unverified`.

A DOWNLOADED COPY (no git; `arann.zipinstall`) goes through the same two halves: its code half installs the release the
signed feed names beside this one and switches to it, and converge then runs as the new version. What a clone reads
from its tags, it reads from the release's signed pin: its own zip's sha256, and what every release in between says. It
cannot fetch a program (U5): that service is kept on the one it runs, and the plan and the result name it.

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
from typing import Any, Callable, Mapping, Optional

from . import installed as ins
from . import zipinstall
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
    if zipinstall.is_zip(repo):
        env = zipinstall.saved_pin(cur["version"], cur["commit"], repo)
        return {"version": cur["version"], "commit": cur["commit"], "dirty": False, "tag": cur["base_tag"],
                "pin": env["pin"] if env else None, "install": "zip"}
    if cur["base_tag"]:
        env = SP.from_tag(repo, cur["base_tag"])
        pin = env["pin"] if env else None
    return {"version": cur["version"], "commit": cur["commit"], "dirty": cur["dirty"], "tag": cur["base_tag"],
            "pin": pin}


def pin_verified(here: dict, repo: Path = REPO_ROOT) -> bool:
    """Does this checkout sit exactly on a release tag whose SIGNED suite pin verifies against that tag's commit? The
    one condition, besides a clean tree, under which a release may be filed into a code book (§9)."""
    if here.get("install") == "zip":               # filing reads git objects, which a downloaded copy does not have
        return False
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
    """The git tree id of a folder at a commit: an image built from it is named by it. In a downloaded copy, a digest of
    the folder's files (build output left out)."""
    if zipinstall.is_zip(repo):
        h, root = hashlib.sha256(), Path(repo) / rel
        for p in sorted(root.rglob("*")):
            parts = p.relative_to(root).parts
            if p.is_file() and not {"target", "__pycache__", ".git", ".venv"} & set(parts) and p.name != ".DS_Store":
                h.update(f"{'/'.join(parts)}\0{int(bool(p.stat().st_mode & 0o100))}\0".encode())
                h.update(hashlib.sha256(p.read_bytes()).digest())
        return h.hexdigest()[:40]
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
    chain_upgrade: Optional[dict] = None         # its own item: reported here, never done by an upgrade
    edited: list = field(default_factory=list)   # a downloaded copy's own files that are not as its release has them
    needs: Optional[str] = None                  # why a downloaded copy cannot take this release (`zipinstall.needs_program`)

    prints: dict = field(default_factory=dict)   # the release's fingerprints, for an archive that goes by them

    def kept(self) -> list:
        """The services that stay on the program they run, because a downloaded copy cannot fetch the release's."""
        return [s["name"] for s in self.services if s.get("kept_program")]

    def behind(self) -> list:
        """The services this plan would move."""
        return [s["name"] for s in self.services if moves(s["action"])]

    def as_json(self) -> dict:
        return {"deployment": self.deployment, "code": self.code, "release": self.release,
                "services": self.services, "notes": self.notes, "chain_upgrade": self.chain_upgrade,
                "kept_programs": self.kept(), "needs_program": self.needs}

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
        cu = self.chain_upgrade
        if cu:
            lines.append(f"  {cu['title']}: this chain runs Metarium {cu['from'][:12]}, release {cu['release']} has "
                         f"{cu['to'][:12]} ({cu['note']})")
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
    out = {"version": latest["version"], "tag": latest.get("_tag") or (rows[-1]["tag"] if rows else None),
            "breaking": any(bool(p.get("breaking")) for p in pins),
            "chain_write": any(bool(p.get("chain_write")) for p in pins),
            "migrations": migrations, "signed": signed, "signature": why,
            "releases": [r["version"] for r in rows]}
    if latest.get("download"):                 # a downloaded copy installs exactly the description that was shown
        out["pin_sha256"] = zipinstall.pin_id(latest)
    return out


# ---- a downloaded copy: what its tags would say, from the signed pin ------------------------------------------------

def with_pin(m: Manifest, here: dict) -> dict:
    """`here` with the pin of the release it IS, in a downloaded copy whose zip was unpacked by hand (nothing was saved
    for it): the signed feed's own pin when the feed still names it, else the entry a newer signed pin's history has."""
    if here.get("install") != "zip" or here.get("pin"):
        return here
    from . import feed
    for pin in (feed.kept_release(m.data), *_saved_pins()):
        if not pin:
            continue
        for r in [pin, *_history(pin)]:
            if (r.get("version"), r.get("commit")) == (here["version"], here["commit"]):
                return {**here, "pin": {k: v for k, v in r.items() if not k.startswith("_")}}
    return here


def _saved_pins() -> list:
    """The signed pins of the versions installed here, newest first, each checked again."""
    i = zipinstall.Install(REPO_ROOT)
    try:
        ms = (i.read() or {}).get("members", {})
    except zipinstall.ZipInstallError:
        return []
    envs = [zipinstall.saved_pin(v, str(e.get("commit")), REPO_ROOT) for v, e in ms.items()]
    V = ins.version_tool()
    return sorted((e["pin"] for e in envs if e), key=lambda p: V.parse(p["version"]), reverse=True)


def _history(pin: dict) -> list:
    h = pin.get("history")
    rows = h.get("releases") if isinstance(h, dict) else None
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("version"), str)] if isinstance(rows, list) else []


def releases_in(latest: Optional[dict], version: str) -> tuple:
    """(rows as `releases_since` gives them, all described?): the releases after `version` up to `latest`, from the
    history inside `latest`'s signed pin. When it has no row for `version` or an older one, what lies between is unknown,
    whatever its `complete` says, and unknown counts as breaking and chain-writing: the person decides, an automatic
    update never does."""
    if not latest:
        return [], True
    V = ins.version_tool()
    hist = _history(latest)
    covered = any(r["version"] == version or _newer(version, r["version"]) for r in hist)
    if not _newer(latest["version"], version):
        covered = True
    rows = [{"tag": f"v{r['version']}", "version": r["version"], "pin": r, "signed": True,
             "signature": latest["_signature"]} for r in hist if _newer(r["version"], version)]
    own = latest if covered else {**latest, "breaking": True, "chain_write": True}
    rows.append({"tag": latest["_tag"], "version": latest["version"], "pin": own, "signed": latest["_signed"],
                 "signature": latest["_signature"]})
    return sorted((r for r in rows if _newer(r["version"], version)), key=lambda r: V.parse(r["version"])), covered


def zip_latest(m: Manifest, here: dict) -> Optional[dict]:
    """The newest release a downloaded copy knows of, signed: the last check's, or the one it was installed from."""
    from . import feed
    kept = feed.kept_release(m.data)
    if kept and not _newer(here["version"], kept["version"]):
        return kept
    env = zipinstall.saved_pin(here["version"], here["commit"])
    if not env:
        return None
    return {**env["pin"], "_signed": True, "_signature": "checked when it was installed", "_tag": here["tag"]}


def chain_upgrade(m: Manifest, latest: Optional[dict], here: dict) -> Optional[dict]:
    """The item "chain upgrade available": the release builds its chain node from another Metarium commit than this
    chain's own. REPORTED ONLY, with both commits: the node and the runtime move by the chain's own step, on the
    person's word, and an upgrade (or the automatic one) never does. None when they match, when the release does not
    say, when its signature does not check, when what the node runs cannot be told, or when the chain is not this
    archive's (a joined node). `known_older`: the node runs a commit that a release before this one pinned, by the signed
    history. Only then is `to` known to be the newer one, and only then may the upgrade be offered."""
    if not any(s.name == "chain" for s in m.services):
        return None
    try:
        from . import joinnode
        if joinnode.is_joined(m.data / "chain"):
            return None
    except Exception:  # noqa: BLE001 — cannot tell: fall through and report
        pass
    have = running_metarium(m)
    from importlib import resources
    SP = ins.suite_pin()
    own = SP.metarium_in(resources.files("arann").joinpath("local.yaml").read_text(encoding="utf-8"))
    newer = bool(latest) and _newer(latest["version"], here["version"])
    if newer and not latest.get("_signed"):
        newer = False
    if newer:
        want = (latest.get("metarium") or {}).get("commit") if isinstance(latest.get("metarium"), dict) else None
        if want is None and here.get("install") != "zip" and latest.get("_tag"):
            want = SP.metarium_at(REPO_ROOT, latest["_tag"])
    else:
        want = own
    if not (_is_commit(have) and _is_commit(want)) or have == want:
        return None
    # the releases before the one `want` is from; an unsigned description proves nothing
    target = latest["version"] if newer else here["version"]
    signed = [latest, *_history(latest)] if latest and latest.get("_signed") else []
    before = {r["metarium"].get("commit") for r in signed
              if isinstance(r.get("metarium"), dict) and _newer(target, r["version"])} | ({own} if newer else set())
    known = have in before
    return {"title": "chain upgrade available", "from": have, "to": want,
            "release": latest["version"] if newer else here["version"], "known_older": known,
            "note": "it is a separate step, on your word; updating the services does not do it" if known else
            "this chain's Metarium is not one an earlier release used, so check which is newer; updating the services "
            "does not change it"}


def running_metarium(m: Manifest) -> Optional[str]:
    """The Metarium commit this archive's node runs, or None when it cannot be told. `chain/running.json` is what the last
    chain upgrade left running; without one the node was never moved, and runs what its genesis was made from
    (`chain/build.json`, never rewritten), else what the deployment pins. A running.json that cannot be read is NOT "never
    moved": the older records are then wrong, so nothing is said."""
    chain = m.data / "chain"
    if os.path.lexists(chain / "running.json"):
        try:
            commit = json.loads((chain / "running.json").read_text(encoding="utf-8")).get("commit")
        except (OSError, ValueError, AttributeError):
            return None
        return commit if _is_commit(commit) else None
    try:
        commit = json.loads((chain / "build.json").read_text(encoding="utf-8")).get("commit")
    except (OSError, ValueError, AttributeError):
        commit = None
    return commit if _is_commit(commit) else getattr(m.toolchain.get("metarium-node"), "version", None)


def _is_commit(v) -> bool:
    return isinstance(v, str) and len(v) == 40 and all(c in "0123456789abcdef" for c in v)


def refuse_zip(plan: "Plan", here: dict, *, rollback: bool = False) -> None:
    """What a downloaded copy cannot do, said before anything moves."""
    if here.get("install") != "zip":
        return
    if plan.needs and not rollback:                  # going back never needs one: a download never swapped it
        raise UpgradeError(f"{plan.needs}. Nothing was changed, and everything keeps running as it is. Update this archive from "
                           f"a git checkout of the Archivist")
    names = [s["name"] for s in plan.services if s.get("files_into") and moves(s["action"])]
    if names:
        raise UpgradeError(f"{', '.join(names)} is kept in its own code book in this archive, and a new release is filed "
                           f"there from a git checkout, which a downloaded copy is not. Nothing was changed. Update this "
                           f"archive from a git checkout of the Archivist")


def kept_words(names: list) -> str:
    return (f"{', '.join(names)} kept on the program {'it runs' if len(names) == 1 else 'they run'}: the release has a newer "
            f"one, and a downloaded copy cannot fetch it")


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


def on_google(m: Manifest) -> bool:
    """Was this archive set up from the list, with everything on Google Cloud, its toolbox too? Then its services move
    through the list (arann/checklistrun.py), which knows how to move each of them, and never through `Converge`, which
    knows only the index and the media server there."""
    t = next((s for s in getattr(m, "services", None) or [] if getattr(s, "name", None) == "toolbox"), None)
    return t is not None and getattr(t, "where", "local") != "local"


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
            # on Google the toolbox is not on this computer: a service is filed into a code book from here only
            # (`arann system`), and this computer's own marker says which were
            call = None if on_google(m) else sv.toolbox_call_for(m)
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
    # what each service of that release is made from: only an archive whose services move through the list goes by it
    prints = {} if not on_google(m) else ins.prints_tool().of_folder(ins.REPO_ROOT) if not plan.code["moves"] else \
        (target or {}).get("prints") or {} if (target or {}).get("_signed") else {}
    plan.prints = prints
    lc_fp = _UNSET                                       # the archivist fingerprint, computed once if a console asks
    for name, e in sorted(body["services"].items()):
        where, src = e.get("where"), e.get("source", "")
        row = {"name": name, "where": where, "from": e.get("version"), "to": to}
        if src == ins.CHAIN_NODE or name == "chain":
            # never swapped, whatever the release carries (see the module's text)
            row["action"] = ("not moved by upgrade (a node on a VM: by hand for now; a runtime: never)" if where == "gce"
                             else "unchanged (an update never moves the chain's node; that is the chain's own step)")
            row["to"] = e.get("version")
        elif src.startswith("binary:"):
            from .manifest import host_platform
            want = (((target or {}).get("sources") or {}).get(src) or {}).get("platforms") or {}
            want = want.get(host_platform()) if isinstance(want, dict) else None
            if where == "local" and ins.binary_sha(want) and ins.binary_sha(want) != e.get("digest") \
                    and here.get("install") == "zip":
                row["action"] = "unchanged (kept on the program it runs)"
                row["kept_program"], row["to"] = True, e.get("version")
                plan.notes.append(f"{name} is kept on the program it runs: the release has a newer one, and a downloaded copy "
                                  f"cannot fetch it. The rest is updated")
            elif where == "local" and ins.binary_sha(want) and ins.binary_sha(want) != e.get("digest"):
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
        elif where != "local" and ins.prints_tool().same(e, prints, name) and not pop(name) and not refused(name):
            row["action"], row["to"] = "unchanged (nothing it is made from has changed)", e.get("version")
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
            # the Archivist it will be built from: the release the code moves to, else the one that is here
            to_commit = (((target or {}).get("sources") or {}).get("archivist") or {}).get("commit") if plan.code["moves"] \
                else here["commit"]
            row["action"] = ("no console commit in the release: unchanged" if not want
                             else f"redeploy from mnem-cloud {want[:12]}" if want != e.get("commit")
                             else f"redeploy from mnem-cloud {want[:12]}, built with the new Archivist's services"
                             if ins.other_archivist(name, e, to, to_commit) else "unchanged")
            if not moves(row["action"]):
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
    if here.get("install") == "zip" and plan.code["moves"]:
        plan.needs = zipinstall.needs_program(latest, here["version"])
    elif plan.kept():                                    # the code is here already: only a program this archive runs matters
        plan.needs = zipinstall.needs_program(target, oldest_installed(m, here["version"]), only={
            body["services"][n]["source"] for n in plan.kept()})
    if plan.needs:
        plan.notes.append(f"{plan.needs}, so --apply refuses. Update this archive from a git checkout of the Archivist")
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
    here = ins.prints_tool().of_folder(ins.REPO_ROOT) if on_google(m) else {}
    for name, e in ins.read(m.data)["services"].items():
        if ins.prints_tool().same(e, here, name):            # an old release, and exactly what this one has: it crosses nothing
            continue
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
    here = with_pin(m, here or checkout())
    since, covered = oldest_installed(m, here["version"]), True
    if here.get("install") == "zip":
        latest = zip_latest(m, here)
        between, covered = releases_in(latest, since)
    else:
        latest, between = ins.latest_pin(), releases_since(since)
    plan = make_plan(m, latest=latest, here=here, between=between, system=system_view(m))
    if here.get("install") == "zip" and latest is None:
        plan.notes.append(f"no release has been checked yet: arann upgrade {m.deployment} --check looks for one")
    if not covered:
        plan.notes.append(f"release {latest['version']} does not describe every release after {since}, so it is treated "
                          f"as breaking: read its notes before you say yes. It is never applied automatically")
    if here.get("install") == "zip":
        odd = zipinstall.edited()
        plan.edited = odd or []
        if odd is None:
            plan.notes.append("this copy was unzipped by hand, so changes to its files cannot be seen")
        elif odd:
            plan.notes.append(f"files of this version were changed since it was installed ({zipinstall.first_few(odd)}): "
                              + ("a new version does not have those changes. This one is kept beside it, with them"
                                 if plan.code["moves"] else "they are in no release, so --apply refuses until they are put "
                                 "back as they were"))
    plan.chain_upgrade = chain_upgrade(m, latest, here)
    return plan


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
    kept: list = field(default_factory=list)                   # services left on the program they run (a downloaded copy)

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
                        self.moved.append({"kind": "console", "entries": {n: console[n] for n in moved}})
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
            return {"converged": done, "version": self.here["version"], "kept_programs": list(self.kept)}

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
            if src == ins.CHAIN_NODE or name == "chain":     # NEVER, by any route: the chain's own step, its own yes
                continue
            want = (((pin.get("sources") or {}).get(src) or {}).get("platforms") or {}).get(plat)
            tool = self.m.toolchain.get(src.split(":", 1)[1])
            if not ins.binary_sha(want) or tool is None or ins.binary_sha(want) == e.get("digest"):
                continue
            if self.here.get("install") == "zip":            # the plan and the result name it
                self.kept.append(name)
                self.say(f"  {name}: kept on the program it runs; a downloaded copy cannot fetch another")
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
        self._index_stores(s)                # first: also when this build is already the one that serves
        pusher = gcpbuild.index_pusher(self.m.data)
        if source is None:
            root = gcpbuild.assemble(self.m.data / "gcp" / "rendered" / s.project, deployment=self.m.deployment,
                                     settings=s, pusher=pusher)
        else:                               # never `arann apply`'s rendered folder: that one is the checkout's
            root = gcpbuild.assemble(self.m.data / "gcp" / "rendered-code" / s.project, deployment=self.m.deployment,
                                     settings=s, services=Path(source) / "services", code_root=code,
                                     pusher=pusher)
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
            if pusher:
                self._index_queue(s)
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

    def _index_queue(self, s) -> None:
        """The index's work queue, for an index installed before arann made one: the plan's own item, by the apply that
        would have made it, so its record and its doctor check are the same. Nothing when an apply already did."""
        import dataclasses

        from . import gcpapply, gcprender as gr, journal as jr
        done = any(st.get("item") == gr.INDEX_QUEUE_ITEM and j.state(st["name"]) == "done"
                   for j in jr.journals(self.m.data) if not j.retired for st in j.steps)
        if done:
            return
        plan = gr.render(self.m, s, all_to_gcp=True)
        plan = dataclasses.replace(plan, items=[i for i in plan.items if i.id == gr.INDEX_QUEUE_ITEM], row="store-index",
                                   notes=[])
        self.say("  index: making the queue it works through (no standing cost)")
        try:
            gcpapply.Apply(plan, data=self.m.data, chain_root=self.m.data / "chain", ask=lambda _t: True, run=self.run,
                           say=self.say, sleep=self.sleep, chain_where="gcp").run_all()
        except (gcpapply.ApplyError, jr.JournalError) as e:
            raise UpgradeError(f"the index's queue could not be made, so the index was not moved: {e}") from None

    def _index_stores(self, s) -> None:
        """The right to store files, for an archive from before arann gave it: without it every upload is refused. Google is
        asked, and only this one grant is made, so nothing else about the project can hold the update up."""
        from . import gcpdoctor, gcprender as gr
        may = gcpdoctor.index_may_store(self.m.deployment, s, self.run)
        if may is None:
            return self.say("  index: Google did not say whether people can add files; the checklist asks again")
        if may:
            return
        it = next(i for i in gr.render(self.m, s, all_to_gcp=True).items if i.id == gr.INDEX_STORES_ITEM)
        self.say(f"  index: first, {it.title} (no standing cost)")
        for argv in it.argvs:
            self._gcloud(list(argv), "the index's right to store files")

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
        # the same program, and (as far as its fingerprint can tell) the same settings
        had, here = (e.get("detail") or {}).get("print"), ins.prints_tool().of_folder(ins.REPO_ROOT)
        if code is None and (e.get("detail") or {}).get("tree") == t and had == here.get("media"):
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
        # who may call the service is not this command's to change: with the first install's `--no-allow-unauthenticated`
        # gcloud takes `allUsers` off the SERVICE at once, before any traffic moves, and no way back puts it on again
        deploy = [x for x in deploy if x not in ("--no-allow-unauthenticated", "--allow-unauthenticated")]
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
                    for old in sorted({e.get("commit") or "" for e in mv["entries"].values()}):
                        was = {n: e for n, e in mv["entries"].items() if (e.get("commit") or "") == old}
                        if not old:
                            back.append(f"{', '.join(sorted(was))}: COULD NOT PUT BACK (no earlier commit was recorded)")
                            continue
                        self.console(was, {"sources": {"console": {"commit": old}}}, force=True)
                        back.append(f"console → {old[:12]}")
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


def code_cmd(act: str, *, to: Optional[str] = None, url: Optional[str] = None, line: Optional[str] = None,
             pin: Optional[str] = None) -> list:
    """The code half: ops/update.py in a clone; in a downloaded copy, `arann.zipinstall` with this deployment's feed. An
    apply says by its exit code whether it installed anything (`zipinstall.NOTHING_APPLIED`)."""
    more = (["--to", to] if to else []) + (["--exit-code"] if act == "apply" else [])
    if not zipinstall.is_zip():
        return update_cmd(f"--{act}", "--yes", *more)
    more += ["--pin", pin] if pin else []
    return zipinstall.command(act, "--yes", *more, *(["--feed", url] if url else []), *(["--line", line] if line else []))


def converge_cmd(deployment: str, *extra: str) -> list:
    new = zipinstall.current_arann()          # a downloaded copy: whichever version the code half switched to
    if new is not None:
        return [str(new), "upgrade", deployment, "--converge", "--yes", *extra]
    used = zipinstall.current_root()
    if used != REPO_ROOT:                     # never this older version in its place: it would take the services back
        raise UpgradeError(zipinstall.cannot_start(used, zipinstall._of(used)) + ". No service was touched")
    return [sys.executable, "-m", "arann", "upgrade", deployment, "--converge", "--yes", *extra]


def _call(argv: list) -> int:
    env = {**os.environ, CONVERGE_MARK: "1"}
    if zipinstall.is_zip():                   # another version's code is about to run: never this one's modules
        for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
            env.pop(k, None)
    return subprocess.run(argv, env=env).returncode


def orchestrate(deployment: str, *, code_moves: bool, rollback: bool = False, to: Optional[str] = None,
                call: Callable[[list], int] = _call, say: Say = print, may_file: bool = False,
                url: Optional[str] = None, line: Optional[str] = None, pin: Optional[str] = None) -> dict:
    """`--apply`: the code (update.py, to exactly the planned tag `to`), then converge in a fresh process; a failed
    converge rolls the code back and converges again, so every service is back on the code it ran. `--rollback`:
    the code back, then converge; if the code does not move back, nothing else is touched.
    Several archives share one install. When another's update had already moved the code, this one's code half installs
    nothing, and a failed converge leaves the code where it is: the other archive runs on it.
    `may_file` (the person's own --apply/--rollback only, never the auto-update): converge may file a populated system
    service's release into its code book. Without it, converge refuses before anything moves when one would."""
    extra = ("--may-file",) if may_file else ()
    was = zipinstall.current_root()          # a downloaded copy: which version runs says what was done, not an exit code

    def code_back() -> bool:
        return call(code_cmd("rollback")) == 0 or zipinstall.current_root() != now
    if rollback:
        now = was
        if not code_back():
            raise UpgradeError("rollback: the code did not move back (see above); no service was touched")
        if call(converge_cmd(deployment, *extra)) != 0:
            raise UpgradeError("rollback: the services did not all converge on the code here; see above")
        if zipinstall.is_zip() and zipinstall.current_root() == was:
            return {"rolled_back": False, "reason": "the last update was already undone, and there is nothing further to go "
                    "back to. No version was changed; the services were checked against the one you are on"}
        odd = zipinstall.not_as_released(zipinstall.current_root()) if zipinstall.is_zip() else None
        return {"rolled_back": True, **({"warning": odd} if odd else {})}
    rc = call(code_cmd("apply", to=to, url=url, line=line, pin=pin)) if code_moves else zipinstall.NOTHING_APPLIED
    now = zipinstall.current_root()
    if rc not in (0, zipinstall.NOTHING_APPLIED) and now != was:
        say(f"{zipinstall._of(now)} is installed and in use, though its installer did not finish saying so; going on with it")
        rc = zipinstall.NOTHING_APPLIED if rc == 2 else 0     # 2: ours was refused, and another update moved it meanwhile
    if rc not in (0, zipinstall.NOTHING_APPLIED):
        raise UpgradeError("the new version was not installed (the reason is above). You are still on the version you "
                           "had, and no service was touched" if zipinstall.is_zip() else
                           "the code update failed and rolled itself back; no service was touched")
    if call(converge_cmd(deployment, *extra)) == 0:
        return {"applied": True}
    if rc == zipinstall.NOTHING_APPLIED:
        raise UpgradeError("the services did not all converge; the ones that moved were put back"
                           + (". Another update had already moved the code, so the code stays where it is" if code_moves else ""))
    say("converge failed: moving the code back and converging the services on it again")
    back = code_back() and call(converge_cmd(deployment, *extra)) == 0
    raise UpgradeError("the upgrade failed; " + ("everything is back on the previous release" if back else
                                                 "ROLLING BACK DID NOT FINISH: run `arann upgrade "
                                                 f"{deployment} --rollback --yes` and read its output"))


BY_ONE = ("on Google Cloud each service goes back by itself, to the version it ran before. Choose Roll back beside it on the "
          "page, or run: arann rollback {dep} <service> --yes. Nothing was changed")


def _movable(m: Manifest) -> list:
    """[(name, its parts)] of the installed services the list can move."""
    from . import checklist as cl, checklistrun as cr
    a = cr.Runner(m.deployment).a
    entries, done = ins.read(a.data)["services"], a.done()
    return [(row.name, [p for p in row.parts if p in entries]) for row in cl.ROWS
            if a.seams.mover(row) is not None and a.installed(row, done, entries)]


def through_the_list(m: Manifest, *, to: Optional[str], call: Callable[[list], int] = _call) -> dict:
    """`orchestrate` for an archive on Google Cloud (:func:`on_google`): the Archivist first, then every service with an
    update, one after another, as Update all on the page does it. Each keeps the old version serving until the new one
    answers; the first that fails stops the rest. Never the chain upgrade. The list takes the locks itself."""
    from . import checklistrun as cr
    rows = _movable(m)                            # before the move: after it, this process would load the new code into the old
    rc = call([sys.executable, "-m", "arann", "update", m.deployment, "--all", "--yes", *(["--to", to] if to else [])])
    if rc == cr.BUSY:
        raise Locked("another action is running for this archive; nothing was started. Try again when it has finished")
    if rc != 0:
        raise UpgradeError("not every service was updated (the reason is above, and beside the service on the page). The one "
                           "that failed still runs its old version; run the same command again to carry on")
    now, tool = ins.read(m.data)["services"], ins.prints_tool()
    from . import feed
    pin = feed.kept_release(m.data) or {}
    here = ins.archivist_release()["version"] == to
    prints = tool.of_folder(ins.REPO_ROOT) if here else pin.get("prints") if pin.get("version") == to else None
    left = [name for name, parts in rows if to and any(_newer(to, str((now.get(p) or {}).get("version")))
                                                       and not tool.same(now.get(p), prints, p) for p in parts)]
    if left:                                      # said by the record of what runs, not by an exit code
        raise UpgradeError(f"not every service was updated: {', '.join(left)} still {'runs' if len(left) == 1 else 'run'} an "
                           "older version. Look at the archive's page, then run the same command again")
    return {"applied": True}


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
    """Fetch the release tags (`ops/update.py --json` checks with a fetch). The error, or None. A downloaded copy has
    none: the feed is what it reads (`feed_check`)."""
    if zipinstall.is_zip():
        return None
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
    only for a check nobody asked for (`keep_last_auto`: the daily tick, the open page): the person's own Check or Apply
    clears it. The release feed (S4) is
    read AFTER the fetch, so a release it names can be checked against its tag here."""
    fetch_error = fetch_tags(run) if fetch else None
    here = checkout()
    feed_out = feed_check(m, call=feed_call, read=feed_read)       # before the plan: a downloaded copy plans from it
    if fetch and here.get("install") == "zip" and not feed_out.get("ok"):
        fetch_error = str(feed_out.get("error") or "the release feed could not be read")
    plan = plan_for(m, here)
    plan.notes[:0] = feed_out.get("warnings") or []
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
            "feed": feed_out, "chain_upgrade": plan.chain_upgrade, "install": here.get("install") or "git",
            "edited": bool(plan.edited), "kept_programs": plan.kept(), "needs_program": plan.needs,
            "rolled_back_from": zipinstall.rolled_back_from(),
            "went_back": [{**{k: v[k] for k in ("name", "from")}, "same_build": _same_build(v.get("build"), plan.prints)}
                          for _, v in sorted(_read_went_back(m.data).items())]}
    prior = read_check(m.data) or {}
    if keep_last_auto and prior.get("last_auto"):
        body["last_auto"] = prior["last_auto"]
    _write(check_file(m.data), body)
    return body


def refresh(m: Manifest) -> None:
    """After an apply or a rollback: the check file says what is true now (no fetch). Never raises."""
    try:
        _check_as_current(m, lambda: check(m, fetch=False))
    except Exception:  # noqa: BLE001
        pass


def _check_as_current(m: Manifest, here_check: Callable[[], dict], call: Optional[Callable] = None) -> dict:
    """The check after a move. In a downloaded copy that just switched, this process is still the version before: the
    current one checks instead, and its record is what is read back."""
    if zipinstall.current_root() == REPO_ROOT:
        return here_check()
    new = zipinstall.current_arann()
    rc = (call or _call)([str(new), "upgrade", m.deployment, "--check", "--json"]) if new else 1
    body = read_check(m.data)
    if rc != 0 or body is None:
        raise UpgradeError("the check after the update did not run")
    return body


def _went_back_file(data: Path) -> Path:
    return Path(data) / "upgrade" / "went-back.json"


def went_back(data: Path, sid: str, name: str, left: Optional[str], *, build: Optional[dict] = None) -> None:
    """The person took one service back from release `left` (None: it has moved forward since). `build`: {service:
    fingerprint} of what it ran there, as later releases may hold the very same one."""
    said = {k: v for k, v in _read_went_back(data).items() if k != sid}
    _write(_went_back_file(data), {**said, sid: {"name": name, "from": left, "build": build or {}}} if left else said)


def _same_build(left: Any, prints: Mapping) -> bool:
    """Does the release with `prints` still hold a build the person left?"""
    return isinstance(left, dict) and any(p and prints.get(n) == p for n, p in left.items())


def _read_went_back(data: Path) -> dict:
    try:
        body = json.loads(_went_back_file(data).read_text())
        return {k: v for k, v in body.items() if isinstance(v, dict) and v.get("name") and v.get("from")}
    except (OSError, ValueError, AttributeError):
        return {}


def tick_file(data: Path) -> Path:
    return Path(data) / "upgrade" / "last-tick.json"


def due(data: Path, now: Optional[datetime] = None) -> bool:
    """Has the timer not looked for a day? By its own stamp: the page looks too, and applies nothing, so its check must not
    put the automatic update off."""
    try:
        at = datetime.fromisoformat(json.loads(tick_file(data).read_text())["at"])
    except (OSError, KeyError, ValueError, TypeError):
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
    if body.get("edited"):
        return False, "files of this version were changed since it was installed: it waits for the person"
    if body.get("needs_program"):
        return False, f"{body['needs_program']}: it waits for the person"
    if (body.get("feed") or {}).get("went_back"):
        return False, "the release feed names an older release than one already seen here: it waits for the person"
    if not body.get("code_moves") and not body.get("verified_here"):
        return False, "this checkout is not exactly a verified release: services would move to code in no release"
    if body.get("rolled_back_from") and body.get("latest") == body["rolled_back_from"]:
        return False, f"you went back from {body['latest']}: it waits for you, or for the release after it"
    back = [v["name"] for v in body.get("went_back") or [] if v.get("same_build")
            or _same(str(v["from"]), str(body.get("latest")))]
    if back:
        return False, (f"you took {', '.join(back)} back, and the newest release holds the same version of it: it waits for "
                       f"you, or for a release that changes it")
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
        what = "feed could not be read" if body.get("install") == "zip" else "tags could not be fetched"
        return False, f"the release {what} ({body['fetch_error']})"
    return True, "signed, not breaking, no chain write"


def feed_args(m: Manifest, release: Optional[dict] = None) -> dict:
    """What a downloaded copy's code half needs from the deployment: its feed's address and line, and which signed
    description of the release (`release`, the plan's) was shown. {} in a clone."""
    if not zipinstall.is_zip():
        return {}
    from . import feed
    return {"url": feed.feed_url(m.data), "line": feed.follows(m.data), "pin": (release or {}).get("pin_sha256")}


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
    _write(tick_file(m.data), {"at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")})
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
        if on_google(m):
            (apply or through_the_list)(m, to=body["latest"])
        else:
            with upgrade_lock(m.data):
                (apply or orchestrate)(m.deployment, code_moves=body["code_moves"],
                                       to=rel.get("tag") if body["code_moves"] else None, say=say, **feed_args(m, rel))
        outcome = {"at": body["checked_at"], "to": body["latest"], "outcome": "applied",
                   **({"kept_programs": body["kept_programs"]} if body.get("kept_programs") else {})}
    except Locked as e:
        return head + f"; auto-update waited: {e}"
    except Exception as e:  # noqa: BLE001 — the tick goes on; the person reads it on the Updates page
        outcome = {"at": body["checked_at"], "to": body["latest"], "outcome": "failed", "error": str(e)[:500]}
    try:
        after = _check_as_current(m, lambda: check(m, fetch=False, run=run, now=now))
    except Exception:  # noqa: BLE001 — the outcome is recorded whatever the re-check does
        after = body
    after["last_auto"] = outcome
    _write(check_file(m.data), after)
    return (head + f"; auto-update {outcome['outcome']}" + (f": {outcome['error']}" if outcome.get("error") else "")
            + (f"; {kept_words(outcome['kept_programs'])}" if outcome.get("kept_programs") else ""))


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
    if zipinstall.is_zip(repo):
        raise UpgradeError("a downloaded copy holds one version's code, so its services move together: use "
                           f"arann upgrade {m.deployment} --apply (or --rollback). Nothing moved")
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
        v = feed.verify(rec, line=feed.follows(m.data), **kw)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:300] or type(e).__name__, "pin": {}}
    return {**v, "error": v["why"] or None, "version": rec["version"]}
