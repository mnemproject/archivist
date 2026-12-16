"""Mutation check for P6c (planning and running a change, arann/configrun.py, and its commands in cli.py). By hand:

    cd services/arann && python tests/mutants_p6b.py       # any python that can run the arann tests

Each mutant edits ONE place (restored in `finally`), runs tests/test_p6c_run.py and must be
KILLED. Exit 0 only when the unmutated source passes and every mutant is killed or explained in EQUIVALENT.
`old` must occur exactly once.
"""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mutlib  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SVC = ROOT.parent
SRC = ROOT / "arann" / "configrun.py"
CLI = ROOT / "arann" / "cli.py"
TESTS = ["tests/test_p6c_run.py"]
BK = ROOT / "arann" / "backup.py"
JRN = ROOT / "arann" / "journal.py"

MUTANTS = [
    # ---- the steps ----
    ("steps: the processor is not paused", SRC, "        if cur[\"services\"].get(\"processor\", ac.OFF) != ac.OFF:", "        if False:"),
    ("steps: the processor is paused when it is off", SRC, "        if cur[\"services\"].get(\"processor\", ac.OFF) != ac.OFF:", "        if True:"),
    ("steps: the processor is not resumed", SRC, "        if any(n[\"name\"] == \"pause-processor\" for n in out):", "        if False:"),
    ("steps: the key move is dropped", SRC, "            if s == \"hand\":", "            if False:"),
    ("steps: a cloud step is called local", SRC, "            cloud = _is_cloud(a) or _is_cloud(b)", "            cloud = False"),
    ("steps: only the target side counts as cloud", SRC, "            cloud = _is_cloud(a) or _is_cloud(b)", "            cloud = _is_cloud(b)"),
    ("steps: the record is not written", SRC, "    out.append({\"name\": \"write-record\"", "    _ = ({\"name\": \"write-record\""),
    ("steps: nothing is read back", SRC, "    out.append({\"name\": \"read-back\"", "    _ = ({\"name\": \"read-back\""),
    ("steps: moves come in reverse order", SRC, "        for c in moved:\n            s, a, b", "        for c in reversed(moved):\n            s, a, b"),
    ("steps: a step has no rollback text", SRC, "\"rollback\": f\"put {s} back to {a}, by its label\"", "\"rollback\": \"\""),
    # ---- the card ----
    ("card: ignores the live state", SRC, "\"sides\": sides, \"live\": live}", "\"sides\": sides}"),
    ("card: ignores the record", SRC, "{\"deployment\": deployment, \"record\": cur,", "{\"deployment\": deployment,"),
    ("card: ignores the sides involved", SRC, "\"record\": cur, \"sides\": sides,", "\"record\": cur,"),
    ("card: ignores the archive's name", SRC, "{\"deployment\": deployment, \"record\": cur,", "{\"record\": cur,"),
    # ---- the sheet ----
    ("sheet: a missing record is planned over", SRC, "    if cur is None:\n        sheet.update(", "    if False:\n        sheet.update("),
    ("sheet: requests in flight do not block", SRC, "        elif inflight:", "        elif False:"),
    ("sheet: unreadable requests in flight do not block", SRC, "        if inflight is None:", "        if False:"),
    ("sheet: requests are only checked when nothing moves", SRC, "    if moving:\n        inflight = env.inflight()", "    if not moving:\n        inflight = env.inflight()"),
    ("sheet: the intake's open invites are not listed", SRC, "            sheet[\"invites\"] = handles", "            sheet[\"invites\"] = None"),
    ("sheet: unreadable invites do not block", SRC, "        if invites is None:", "        if False:"),
    ("sheet: invites are read even when the intake stays", SRC, "    intake = next((c for c in pl[\"changes\"] if c[\"service\"] == \"intake\"), None)", "    intake = {}"),
    ("sheet: the digest ignores the invites", SRC, "\"request\": ac.digest(cur, req), \"invites\": handles}", "\"request\": ac.digest(cur, req)}"),
    ("sheet: the digest ignores the request", SRC, "\"request\": ac.digest(cur, req), \"invites\": handles}", "\"invites\": handles}"),
    ("sheet: the digest ignores the steps", SRC, "    body = {\"steps\": [(s[\"name\"], s[\"kind\"]) for s in steps], ", "    body = {"),
    ("sheet: last seen is not shown", SRC, "        sheet[\"last_seen\"] = env.last_seen()", "        sheet[\"last_seen\"] = None"),
    ("sheet: the laptop warning is dropped", SRC, "    if _is_cloud(req[\"services\"].get(\"intake\")) and req[\"services\"].get(\"processor\") == ac.LOCAL:", "    if False:"),
    ("sheet: the validator's refusals do not block", SRC, "    for v in pl[\"validator\"][\"refusals\"]:", "    for v in []:"),
    ("sheet: setup's enforcement is not applied", SRC, "        ac.enforce_setup(req)\n    except ac.ConfigError as e:", "        pass\n    except ac.ConfigError as e:"),
    ("sheet: a step with no executor is runnable", SRC, "    sheet[\"unrunnable\"] = sorted(n for n, w in why.items() if w)", "    sheet[\"unrunnable\"] = []"),
    ("sheet: a cloud change is costed as local", SRC, "cost=COST[\"cloud\" if cloud else \"local\"]", "cost=COST[\"local\"]"),
    ("sheet: runnable ignores blockers", SRC, "runnable=not sheet[\"blockers\"] and not sheet[\"unrunnable\"])", "runnable=not sheet[\"unrunnable\"])"),
    # ---- the run ----
    ("run: no yes needed", SRC, "    if not yes:\n        raise RunRefused(\"running a change", "    if False:\n        raise RunRefused(\"running a change"),
    ("run: the archive need not be named", SRC, "    if confirm != deployment:\n        raise RunRefused(f\"your yes must name the archive: --confirm {deployment}\")\n    cur", "    if False:\n        raise RunRefused(f\"your yes must name the archive: --confirm {deployment}\")\n    cur"),
    ("run: a stale digest is accepted", SRC, "        if sh[\"digest\"] != digest or sh[\"card\"] != card:", "        if sh[\"card\"] != card:"),
    ("run: a moved target is accepted", SRC, "        if sh[\"digest\"] != digest or sh[\"card\"] != card:", "        if sh[\"digest\"] != digest:"),
    ("run: blockers do not stop it", SRC, "        if sh[\"digest\"] is None or sh[\"blockers\"]:", "        if sh[\"digest\"] is None:"),
    ("run: a step with no executor is started anyway", SRC, "        if sh[\"unrunnable\"]:\n            raise RunRefused(\"this change cannot be run", "        if False:\n            raise RunRefused(\"this change cannot be run"),
    ("run: another open move does not block", SRC, "    if j is not None and j.body.get(\"direction\") != DIRECTION:", "    if False:"),
    ("run: a resume may take another digest or card", SRC, "        if agreed.get(\"digest\") != digest or agreed.get(\"card\") != card or agreed.get(\"deployment\") != deployment:", "        if False:"),
    ("run: a resume may take another change", SRC, "        if agreed.get(\"target\") != jn.fingerprint(req):", "        if False:"),
    ("run: a done step is run again", SRC, "            if j.state(name) == \"done\":\n                continue", "            if False:\n                continue"),
    ("run: a failure is not journaled", SRC, "                j.fail(name, f\"{type(e).__name__}: {e}\")\n", "                pass\n"),
    ("run: a failure goes on to the next step", SRC, "                return {\"status\": \"stopped\", \"at\": name,", "                continue\n                return {\"status\": \"stopped\", \"at\": name,"),
    ("run: an already-true step is run again", SRC, "    if env.executor.already(step):", "    if False:"),
    ("run: the executor's refusal is ignored", SRC, "    why = env.executor.can(step)\n    if why:", "    why = None\n    if why:"),
    ("run: a run being undone goes on", SRC, "            if j.abandoning:\n                raise RunRefused(f\"run {j.move_id} is being undone", "            if False:\n                raise RunRefused(f\"run {j.move_id} is being undone"),
    ("run: the read-back does not compare the record", SRC, "        if got != req:", "        if False:"),
    ("run: the services are not read back", SRC, "        bad = [s for s in _moved(j) if not env.executor.verify(", "        bad = [s for s in [] if not env.executor.verify("),
    ("run: the record is written first", SRC, "    kinds = {s[\"name\"]: s for s in j.body[\"plan\"][\"steps\"]}\n", "    kinds = {s[\"name\"]: s for s in j.body[\"plan\"][\"steps\"]}\n    ac.write_record(data, req)\n"),
    # ---- abandon ----
    ("abandon: the archive need not be named", SRC, "    if confirm != deployment:\n        raise RunRefused(f\"your yes must name the archive: --confirm {deployment}\")\n    try:", "    if False:\n        raise RunRefused(f\"your yes must name the archive: --confirm {deployment}\")\n    try:"),
    ("abandon: allowed once the record is written", SRC, "    if st == \"done\" or (st in (\"running\", \"failed\", \"waiting-for-word\") and not untouched):", "    if False:"),
    ("abandon: undoes oldest first", SRC, "    for name in reversed(j.step_names()):", "    for name in j.step_names():"),
    ("abandon: undoes steps that never started", SRC, "        if j.state(name) == \"pending\" or step[\"kind\"] == \"record\":", "        if step[\"kind\"] == \"record\":"),
    ("abandon: the run is not closed", SRC, "    j.abandon()\n    return {\"status\": \"abandoned\"", "    return {\"status\": \"abandoned\""),
    ("abandon: not marked, so a killed undo is not remembered", SRC, "    j.mark_abandoning()\n", ""),
    # ---- Q22 ----
    ("tenant: a seen service is not observed", SRC, "            seen[inv] = ac.CLOUD", "            pass"),
    ("tenant: a service the check never looks at is called observed", SRC, "    assumed = sorted(n for n, v in cfg[\"services\"].items() if v != ac.OFF and n not in seen)", "    assumed = []"),
    ("tenant: an unseen signer is claimed", SRC, "        if n not in seen:\n            cfg[\"services\"][n] = ac.OFF", "        if False:\n            cfg[\"services\"][n] = ac.OFF"),
    ("tenant: the record is not preset 3", SRC, "    cfg = ac.from_preset(\"3\", deployment, key_backup=False)", "    cfg = ac.from_preset(\"2\", deployment, key_backup=False)"),
    # ---- the commands ----
    ("backup: the config record is not a data part", BK, "    (\"config.json\", \"\", \"config\", \"where each service runs (the config record)\"),", ""),
    ("backup: the config record needs a local service named for it", BK, "        if (local is None or not service or service in local) and os.path.lexists(src):", "        if (local is None or service in local) and os.path.lexists(src):"),
    ("backup: a vanished config record is not reported", BK, "            if f\"data/{name}\" in held and (local is None or not service or service in local)", "            if f\"data/{name}\" in held and (local is None or service in local)"),
    # ---- the sheet's data and keys, and the open invites ----
    ("moves: a service's data is not named", SRC, "        if s in DATA:\n", "        if False:\n"),
    ("moves: a service's key is not named", SRC, "        held = ac.BY_NAME[s].holds if s in ac.BY_NAME else \"\"", "        held = \"\""),
    ("moves: the sheet says nothing moves", SRC, "data_and_keys=moves_of(pl[\"changes\"]),", "data_and_keys=[\"no key and no data move\"],"),
    ("invites: used and revoked ones are listed too", SRC, "if isinstance(i, dict) and i.get(\"status\") == \"open\")", "if isinstance(i, dict))"),
    ("invites: an email may be printed", SRC, "return v if v and \"@\" not in v and len(v) <= 80 and v.isprintable() else \"\"", "return v"),
    ("invites: a machine invite is not labelled", SRC, "    of = safe(i.get(\"machine_of\")) if kind == \"machine\" else \"\"", "    of = \"\""),
    ("invites: the label is a name, not the invite id", SRC, "    iid = safe(i.get(\"invite_id\")) or \"?\"", "    iid = safe(i.get(\"first_name\") or i.get(\"email\") or i.get(\"invite_id\")) or \"?\""),
    ("plan: the toolbox token may be made by a plan", CLI, "            if not (m.data / \"secrets\" / \"toolbox-token.key\").is_file() or not m.service(\"toolbox\").ports:\n                return None\n", ""),
    ("plan: unreadable invites read as none", CLI, "        return out.get(\"invites\") if isinstance(out.get(\"invites\"), list) else None", "        return out.get(\"invites\") if isinstance(out.get(\"invites\"), list) else []"),
    ("plan: a down toolbox reads as none", CLI, "        except (Exception, SystemExit):  # noqa: BLE001 — the toolbox is not up (ToolboxUnreachable is a SystemExit), or answered badly: unreadable, never \"none\"\n            return None", "        except (Exception, SystemExit):  # noqa: BLE001\n            return []"),
    # ---- undoing, and the journal ----
    ("abandon: refused for a failed record write", SRC, "    if st == \"done\" or (st in (\"running\", \"failed\", \"waiting-for-word\") and not untouched):", "    if st != \"pending\":"),
    ("abandon: allowed while the record write ran and the record changed", SRC, "and not untouched):", "and False):"),
    ("abandon: the pre-run record is not remembered", SRC, "\"target\": jn.fingerprint(req),\n                     \"before\": jn.fingerprint(cur)}", "\"target\": jn.fingerprint(req),\n                     \"before\": \"\"}"),
    ("run: a journal conflict mid-run is a traceback", SRC, "    except jn.JournalError as e:                      # a second run changed the journal under this one", "    except KeyError as e:                      # a second run changed the journal under this one"),
    ("run: losing the race to open the journal quotes `arann move`", SRC, "            raise RunRefused(\"another change or move was opened since you planned", "            raise RunRefused(\"use `arann move --abandon`: another change or move was opened since you planned"),
    ("config: a journal conflict escapes as a traceback", CLI, "    except jn.JournalError as e:\n        print(f\"config: {e}\", file=sys.stderr)\n        return 1\n\n\ndef _config_env", "    except KeyError as e:\n        print(f\"config: {e}\", file=sys.stderr)\n        return 1\n\n\ndef _config_env"),
    ("move: a config-run journal does not stop a move", CLI, "        if j is not None and j.body.get(\"direction\") == \"config-run\":", "        if False:"),
    ("retire: a config-run journal counts as a finished move", CLI, "not in (\"gcp-apply\", \"config-run\")]", "not in (\"gcp-apply\",)]"),
    ("journal: the lock is not taken", JRN, "        fcntl.flock(fd, fcntl.LOCK_EX)\n        yield", "        yield"),
    ("cost: promises what nothing does", SRC, "arann does not price a cloud step here, so check the cost of each before you say yes", "arann shows the cost line of each cloud step when it plans it"),
    ("tenant: the live site's services are dropped", SRC, "        else:\n            unknown.append(s.get(\"name\"))", "        elif not s.get(\"protected\"):\n            unknown.append(s.get(\"name\"))"),
    ("tenant: unobserved declarations are not named", SRC, "\"assumed_declarations\": sorted(k for k, v in cfg[\"declared\"].items() if v not in (False, \"\")),", "\"assumed_declarations\": [],"),
    ("`config run` takes the yes for granted", CLI, "            res = cr.run(m.data, a.deployment, req, digest=a.digest, card=a.expect, yes=bool(a.yes), confirm=a.confirm,", "            res = cr.run(m.data, a.deployment, req, digest=a.digest, card=a.expect, yes=True, confirm=a.confirm,"),
    ("`config run` takes its digest from the plan", CLI, "            res = cr.run(m.data, a.deployment, req, digest=a.digest, card=a.expect,", "            res = cr.run(m.data, a.deployment, req, digest=pl['digest'], card=a.expect,"),
    ("`config plan` prints the run command even when it cannot run", CLI, "                if not sh[\"blockers\"] and not sh[\"unrunnable\"]:", "                if True:"),
    ("`config plan` does not print the sheet", CLI, "                print(cr.render_sheet(sh))\n", ""),
    ("`config tenant` writes the record", CLI, "        rec = cr.tenant_record(body, a.name or a.project)\n", "        rec = cr.tenant_record(body, a.name or a.project); ac.write_record(Path('.'), rec['record'])\n"),
]

#: mutants that cannot be killed, with the reason
EQUIVALENT: dict = {
    "steps: the processor is paused when it is off": "the processor is a required service (rule service-missing), so no record the "
    "validator accepts has it off: `!= OFF` and `True` cannot differ for a record that reaches here",
}


def run():
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(str(SVC / d) for d in (
        "arann", "custodian-toolbox", "physical", "content", "autoapprover", "bootstrap", "index", "mnembook")),
        PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "-W", "ignore", *TESTS],
                       cwd=ROOT, env=env, capture_output=True, text=True)
    return r.returncode, r.stdout[-300:]


def main() -> int:
    mutlib.require_clean(ROOT)
    mutlib.install()
    missing = [t for t in TESTS if not (ROOT / t).exists()]
    if missing:
        raise SystemExit(f"listed test files are missing: {missing}")
    rc, out = run()
    if rc != 0:
        print(f"BASELINE FAILS: the unmutated source must pass first\n{out}")
        return 2
    survived = []
    for name, f, old, new in MUTANTS:
        src = f.read_text()
        if src.count(old) != 1:
            print(f"ERROR {name}: `old` occurs {src.count(old)} times in {f.name}")
            return 2
        mutlib.remember(f)
        try:
            f.write_text(src.replace(old, new))
            rc, _ = run()
        finally:
            f.write_text(src)
        status = "killed" if rc != 0 else ("EQUIVALENT: " + EQUIVALENT[name] if name in EQUIVALENT else "SURVIVED")
        print(f"{status:9} {name}")
        if status == "SURVIVED":
            survived.append(name)
    print(f"\n{len(MUTANTS) - len(survived)} of {len(MUTANTS)} killed or explained; {len(survived)} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
