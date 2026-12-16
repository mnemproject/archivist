"""Mutation check for P6b (the setup's choice and the apply door, arann/archconfig.py and `_config_step` in cli.py). By hand:

    cd services/arann && python tests/mutants_p6b.py       # any python that can run the arann tests

Each mutant edits ONE place (restored in `finally`), runs tests/test_p6b_setup.py and tests/test_p6a_config.py and must be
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
SRC = ROOT / "arann" / "archconfig.py"
CLI = ROOT / "arann" / "cli.py"
TESTS = ["tests/test_p6b_setup.py", "tests/test_p6a_config.py"]

MUTANTS = [
    # ---- the P6a follow-ups ----
    ("read: the plain-file check goes back inside the try (swallowed)", SRC,
     "    if not plain:                                     # outside the try: its own sentence, never \"unreadable (ConfigError)\"\n"
     "        raise ConfigError(f\"{p} is not a plain file (a link, folder or device): remove it\")\n    try:\n        body = json.loads",
     "    try:\n        if not plain:\n            raise ConfigError(f\"{p} is not a plain file (a link, folder or device): remove it\")\n        body = json.loads"),
    ("read: a folder or link is not refused", SRC, "    if not plain:                                     # outside the try", "    if False:                                     # outside the try"),
    ("hybrid chain: `both` dropped from the secure-channel variant", SRC, "for ch in (CLOUD, BOTH) for side in (LOCAL, BOTH)}", "for ch in (CLOUD,) for side in (LOCAL, BOTH)}"),
    ("console stack `both`: dropped from the secure-channel variant", SRC, "for ch in (CLOUD, BOTH) for side in (LOCAL, BOTH)}", "for ch in (CLOUD, BOTH) for side in (LOCAL,)}"),
    # ---- the offer ----
    ("offer: the default is preset 2", SRC, "DEFAULT_PRESET = \"3\"", "DEFAULT_PRESET = \"2\""),
    ("offer: Custom is left out", SRC, "    out.append({\"id\": \"custom\"", "    _ = ({\"id\": \"custom\""),
    ("offer: a preset's table is not its own", SRC, "\"default\": pid == DEFAULT_PRESET, \"table\": summary(cfg)", "\"default\": pid == DEFAULT_PRESET, \"table\": summary(from_preset(\"1\"))"),
    ("offer: the custom table lists hosted-only services", SRC, "for s in SERVICES if not s.hosted_only],", "for s in SERVICES],"),
    ("offer: a preset loses its exposure line", SRC, "**OFFER_NOTES[pid]})", "})"),
    ("offer: the card does not ask", SRC, "\"ask\": \"Which: 1 Localhost", "\"ask\": \"Chosen: 1 Localhost"),
    # ---- the apply door ----
    ("apply: writes without a yes", SRC, "    if not yes:\n        raise SetupRefused(\"writing the record needs your yes", "    if False:\n        raise SetupRefused(\"writing the record needs your yes"),
    ("apply: no digest needed", SRC, "    if not expect or expect != pl[\"digest\"]:", "    if False:"),
    ("apply: an empty expect passes", SRC, "    if not expect or expect != pl[\"digest\"]:", "    if expect and expect != pl[\"digest\"]:"),
    ("apply: the digest ignores the current record", SRC, "    return journal.fingerprint({\"from\": current, \"to\": requested})", "    return journal.fingerprint({\"to\": requested})"),
    ("apply: the digest ignores the request", SRC, "    return journal.fingerprint({\"from\": current, \"to\": requested})", "    return journal.fingerprint({\"from\": current})"),
    ("apply: the validator's refusals do not stop it", SRC, "    if pl[\"validator\"][\"refusals\"]:\n        raise SetupRefused(\"the validator refuses this", "    if False:\n        raise SetupRefused(\"the validator refuses this"),
    ("apply: setup's own enforcement is skipped", SRC, "    enforce_setup(req)                                # first", "    pass                                # first"),
    ("enforce: preset 3 may declare its authenticator away", SRC, "    if p == \"3\" and cfg[\"declared\"][\"authenticator\"] is not True:", "    if False:"),
    ("enforce: a preset label need not match its services", SRC, "    if p in PRESETS and cfg[\"services\"] !=", "    if False and cfg[\"services\"] !="),
    ("enforce: preset 1 or 2 may have an internet console", SRC, "    if p in (\"1\", \"2\") and cfg[\"declared\"][\"console_exposure\"] not in", "    if False and cfg[\"declared\"][\"console_exposure\"] not in"),
    ("apply: moving a service is allowed through this door", SRC, "    if cur is not None and pl[\"changes\"]:", "    if False:"),
    ("apply: an unchanged record is rewritten", SRC, "    if cur is not None and not pl[\"declarations\"] and cur[\"preset\"] == req[\"preset\"]:", "    if False:"),
    ("apply: a preset relabel alone is a no-op", SRC, "and cur[\"preset\"] == req[\"preset\"]:", ":"),
    ("write: the record is world-readable", SRC, "0), 0o600)\n    except OSError as e:", "0), 0o644)\n    except OSError as e:"),
    ("write: a link at the target is written through", SRC, "    if os.path.lexists(target) and not stat.S_ISREG(os.lstat(target).st_mode):", "    if False:"),
    ("write: a refused record is written", SRC, "    v = validate(cfg)\n    if v[\"refusals\"]:", "    v = validate(cfg)\n    if False:"),
    ("write: key material is not looked for", SRC, "    found = keyscan.scan_value(cfg)\n    if found:\n        raise SetupRefused(\"refusing to write the config", "    found = []\n    if found:\n        raise SetupRefused(\"refusing to write the config"),
    ("write: the temp file is left behind after the rename", SRC, "        os.replace(tmp, target)", "        os.replace(tmp, target); open(tmp, 'w').close()"),
    ("write: the result claims it moved something", SRC, "\"moved\": \"nothing\"}", "\"moved\": \"services\"}"),
    ("write: written in place, not by rename", SRC, "    tmp = target.with_name(f\".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp\")", "    tmp = target"),
    ("write: the temp file is not exclusive", SRC, "os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, \"O_NOFOLLOW\", 0), 0o600)\n    except OSError", "os.O_WRONLY | os.O_CREAT | getattr(os, \"O_NOFOLLOW\", 0), 0o600)\n    except OSError"),
    ("write: the temp file may be a link", SRC, "os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, \"O_NOFOLLOW\", 0), 0o600)\n    except OSError", "os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)\n    except OSError"),
    ("apply: the journal lock is dropped", SRC, "    with journal._locked(Path(data)):", "    if True:"),
    ("apply: an open change or move does not stop it", SRC, "    j = journal.open_move(data)\n    if j is not None:\n        raise SetupRefused", "    j = None\n    if j is not None:\n        raise SetupRefused"),
    ("record: a deployment name that is not a name is accepted", SRC, "    if not isinstance(dep, str) or (dep and not valid_deployment(dep)):", "    if not isinstance(dep, str):"),
    ("planned steps: not marked as not run", SRC, "steps = [f\"PLANNED, not run: {n} would run in the cloud\" for n in cloud]", "steps = [f\"{n} runs in the cloud\" for n in cloud]"),
    ("planned steps: the unbuilt gap is not said", SRC, "    if gap:\n        steps.append(\"not built yet (P6d)", "    if False:\n        steps.append(\"not built yet (P6d)"),
    # ---- the commands ----
    ("plan: does not print the digest and the command", CLI, "                print(f\"digest: {pl['digest']}\\nOn your yes:", "                _ = (f\"digest: {pl['digest']}\\nOn your yes:"),
    ("apply: the command ignores the yes", CLI, "            res = ac.apply_setup(m.data, req, yes=bool(a.yes), expect=a.expect)", "            res = ac.apply_setup(m.data, req, yes=True, expect=a.expect)"),
    ("apply: the command takes the digest from the plan, not the person", CLI, "            res = ac.apply_setup(m.data, req, yes=bool(a.yes), expect=a.expect)", "            res = ac.apply_setup(m.data, req, yes=bool(a.yes), expect=pl['digest'])"),
    ("apply: the flags in the printed command are dropped", CLI, "    if a.preset:\n        out.append(f\"--preset {a.preset}\")", "    if False:\n        out.append(f\"--preset {a.preset}\")"),
    ("begin: a cloud preset is written", CLI, "        if preset != \"1\":\n            for line", "        if False:\n            for line"),
    ("begin: a cloud preset's planned steps are not shown", CLI, "            for line in ac.planned_cloud_steps(req, m.deployment):\n                print(f\"  {line}\")\n            print(f\"begin: the first run", "            print(f\"begin: the first run"),
    ("begin: --yes alone (no digest) is enough", CLI, "            if not yes or expect != pl[\"digest\"]:", "            if not yes:"),
    ("begin: a script with no yes writes the record", CLI, "f\"{pl['digest']}\", file=sys.stderr)\n            return 1\n        res = ac.apply_setup", "f\"{pl['digest']}\", file=sys.stderr)\n        res = ac.apply_setup"),
    ("begin: a refused choice goes on", CLI, "            print(\"begin: this choice cannot proceed as it is (see above); nothing was written\", file=sys.stderr)\n            return 1", "            print(\"begin: refused\", file=sys.stderr)"),
    ("begin: a recorded preset can be replaced", CLI, "            if preset and preset != cur[\"preset\"]:", "            if False:"),
    ("begin: a person at a terminal is not asked", CLI, "            print(ac.render_offer(m.deployment))", "            return None"),
    ("begin: the answer is not checked", CLI, "            if preset not in (\"1\", \"2\", \"3\"):", "            if False:"),
]

#: mutants that cannot be killed, with the reason
EQUIVALENT: dict = {
    "write: the temp file may be a link": "O_EXCL already refuses to open anything that exists, a link included; O_NOFOLLOW is a second belt",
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
