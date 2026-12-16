"""Mutation check for P6a (the config validator, arann/archconfig.py). Run by hand; not collected by pytest:

    cd services/arann && .venv/bin/python tests/mutants_p6a.py       # any python that can run the arann tests

Each mutant edits ONE rule in place (restored in `finally`), runs tests/test_p6a_config.py and must be KILLED (at
least one failure). Exit 0 only when the unmutated source passes and every mutant is killed; an equivalent mutant is
listed in EQUIVALENT with the reason and reported, never silently skipped. `old` must occur exactly once.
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
TESTS = ["tests/test_p6a_config.py"]

MUTANTS = [
    # ---- refusals, one per rule ----
    ("content-plane-split: the split is not refused", SRC, "    if bad or BOTH in plane:", "    if False:"),
    ("content-plane-split: both-sides content plane allowed", SRC, "    if bad or BOTH in plane:", "    if bad:"),
    ("approvals-over-open-internet: not refused", SRC, "            and not dec[\"secure_channel\"]:", "            and False:"),
    ("approvals-over-open-internet: a declared channel does not allow it", SRC, "            and not dec[\"secure_channel\"]:", "            and True:"),
    ("approvals-over-open-internet: only the console is checked, not the session", SRC,
     "(console in (LOCAL, BOTH) or at(\"custodian-session\") in (LOCAL, BOTH))", "(console in (LOCAL, BOTH))"),
    ("processor-without-key: not refused", SRC, "    if hand == LOCAL and any(at(n) in (CLOUD, BOTH) for n in PIPELINE):", "    if False:"),
    ("processor-without-key: only the processor is looked at", SRC, "any(at(n) in (CLOUD, BOTH) for n in PIPELINE)", "at(\"processor\") in (CLOUD, BOTH)"),
    ("open-console: no auth check", SRC, "        if at(\"auth\") != console:", "        if False:"),
    ("open-console: no authenticator check", SRC, "        if not dec[\"authenticator\"]:", "        if False:"),
    ("open-console: a local console declared internet is not 'internet'", SRC,
     "    internet = console in (CLOUD, BOTH) or dec[\"console_exposure\"] == \"internet\"", "    internet = console in (CLOUD, BOTH)"),
    ("key-without-backup: not refused", SRC, "    if hand in (CLOUD, BOTH) and not dec[\"key_backup\"]:", "    if False:"),
    ("two-actors-one-key: a doubled service is allowed", SRC, "        elif v == BOTH and s.never_both:", "        elif False:"),
    ("two-actors-one-key: the hand is not never-both", SRC,
     "    _s(\"hand\", \"custodian toolbox: holds and uses the custodian key\", holds=\"custodian key and book keyring\",\n       needs_chain=True, never_both=True),",
     "    _s(\"hand\", \"custodian toolbox: holds and uses the custodian key\", holds=\"custodian key and book keyring\",\n       needs_chain=True),"),
    ("two-signers-one-key: a cloud signer with a local hand allowed", SRC, "    if signer == CLOUD and hand != CLOUD:", "    if False:"),
    ("wrong-side: a service on a side it cannot run", SRC, "        elif v in (LOCAL, CLOUD) and v not in s.sides:", "        elif False:"),
    ("hosted-only: allowed", SRC, "        if s.hosted_only and v != OFF:", "        if False:"),
    ("cloud-cannot-reach-chain: not refused", SRC, "    if at(\"chain\") == LOCAL:", "    if False:"),
    ("cloud-cannot-reach-chain: a cloud relay is not checked", SRC,
     "    _s(\"chain-relay\", \"submits extrinsics for sessions without a node\", sides=(CLOUD,), optional=True,\n       needs_chain=True),",
     "    _s(\"chain-relay\", \"submits extrinsics for sessions without a node\", sides=(CLOUD,), optional=True),"),
    ("cloud-cannot-reach-chain: the intake is not checked", SRC,
     "    _s(\"intake\", \"public join and restore door\", optional=True, needs_chain=True),",
     "    _s(\"intake\", \"public join and restore door\", optional=True),"),
    ("pipeline-split: allowed", SRC, "    if len({at(n) for n in PIPELINE}) > 1:", "    if False:"),
    ("console-stack-split: allowed", SRC, "        if at(n) != at(\"console\"):\n            ref.append(_row(\"console-stack-split\"", "        if False:\n            ref.append(_row(\"console-stack-split\""),
    ("service-missing: a required service may be off", SRC, "        elif not s.hosted_only and v == OFF and not s.optional:", "        elif False:"),
    ("sudo-not-a-service: sudo is just an unknown name", SRC, "        if name == \"sudo\":", "        if False:"),
    ("unknown-service: accepted", SRC, "        elif name not in BY_NAME:", "        elif False:"),
    ("both-on-one-sided: a one-sided service may run in both places", SRC, "        elif v == BOTH and len(s.sides) < 2:", "        elif False:"),
    ("both-on-one-sided: checked before never-both (the signer loses its rule)", SRC,
     "        elif v == BOTH and s.never_both:", "        elif v == BOTH and len(s.sides) < 2:\n            ref.append(_row(\"wrong-side\", \"x\", s.name))\n        elif v == BOTH and s.never_both:"),
    ("beyond-the-table: the closing rule never runs", SRC, "    if not ref:                                       # Q19b", "    if False:                                       # Q19b"),
    ("beyond-the-table: a preset core is dropped", SRC, "        for p in \"123\":\n            c = PRESETS[p]", "        for p in \"12\":\n            c = PRESETS[p]"),
    ("beyond-the-table: the hybrid chain variant is dropped", SRC, "            allowed.add((BOTH,) + base[1:])", "            pass"),
    ("beyond-the-table: a declared channel does not open the local console stack", SRC, "        if dec[\"secure_channel\"]:                               # a cloud hand", "        if False:                               # a cloud hand"),
    ("beyond-the-table: the hand is not tied to the chain (a cloud hand reaches a local chain)", SRC,
     "       needs_chain=True, never_both=True),\n    _s(\"custodian-signer\"", "       never_both=True),\n    _s(\"custodian-signer\""),
    ("strict record: unknown top-level fields accepted", SRC, "    if extra:\n        raise ConfigError(f\"the config has unknown fields", "    if False:\n        raise ConfigError(f\"the config has unknown fields"),
    ("strict record: a missing or bad preset accepted", SRC, "    if not isinstance(cfg.get(\"preset\"), str) or cfg[\"preset\"] not in PRESET_NAMES:", "    if False:"),
    ("strict record: declared may hold other keys", SRC, "    if not isinstance(d, dict) or set(d) - set(blank_declared()):", "    if not isinstance(d, dict):"),
    ("strict record: a flag may be a string", SRC, "        if k in d and not isinstance(d[k], bool):", "        if False:"),
    ("strict record: an unknown exposure accepted", SRC, "    if \"console_exposure\" in d and (not isinstance(d[\"console_exposure\"], str)", "    if False and (not isinstance(d[\"console_exposure\"], str)"),
    ("strict record: a service value outside the four accepted", SRC, "        if not isinstance(n, str) or not isinstance(v, str) or v not in VALUES:", "        if False:"),
    ("strict record: declared may be a list", SRC, "    if not isinstance(d, dict) or set(d) - set(blank_declared()):", "    if set(d) - set(blank_declared()):"),
    ("read: a link or other odd file is read as the record", SRC, "    if not plain:                                     # outside the try", "    if False:                                     # outside the try"),
    ("read: a dangling link is 'no record'", SRC, "    if not os.path.lexists(p):", "    if not os.path.exists(p):"),
    ("--set: a repeated service keeps the last", SRC, "        if name in out:", "        if False:"),
    ("--set: names and values are folded", SRC, "        name, eq, val = item.partition(\"=\")\n        if not eq:", "        name, eq, val = item.strip().lower().partition(\"=\")\n        if not eq:"),
    ("--set: both is rewritten to cloud", SRC, "        out[name] = val\n", "        out[name] = \"cloud\" if val == \"both\" else val\n"),
    ("apply_request lets unknown names reach the validator", SRC, "        if n not in BY_NAME and n != \"sudo\":", "        if False:"),
    ("the console on the LAN is called localhost", SRC, "        if name == \"console\" and dec[\"console_exposure\"] == \"lan\":", "        if False:"),
    ("preset 1 declares console exposure lan", SRC, "PRESET_DECLARED = {\"1\": {\"console_exposure\": \"localhost\"}", "PRESET_DECLARED = {\"1\": {\"console_exposure\": \"lan\"}"),
    ("preset 1 drops the intake", SRC, "_all(LOCAL, (\"chain\", \"object-store\", \"datastore\", \"index\", \"media\", \"intake\", \"processor\",", "_all(LOCAL, (\"chain\", \"object-store\", \"datastore\", \"index\", \"media\", \"processor\","),
    ("preset 3 drops the custodian signer", SRC, "\"processor\", \"watcher\", \"ticker\", \"hand\", \"custodian-signer\", \"custodian-session\",", "\"processor\", \"watcher\", \"ticker\", \"hand\", \"custodian-session\","),
    ("preset 3 drops the chain relay", SRC, "\"intake\", \"chain-relay\",\n                                \"processor\"", "\"intake\",\n                                \"processor\""),
    # ---- warnings, one per rule ----
    ("intake-waits-for-laptop: no warning", SRC, "    if at(\"intake\") == CLOUD and at(\"processor\") == LOCAL:", "    if False:"),
    ("intake-waits-for-laptop: raised as a refusal", SRC,
     "        warn.append(_row(\"intake-waits-for-laptop\"", "        ref.append(_row(\"intake-waits-for-laptop\""),
    ("local-key-without-backup: no warning", SRC, "    if hand == LOCAL and not dec[\"key_backup\"]:", "    if False:"),
    ("lan-door-open: no warning", SRC, "    if at(\"door\") in (LOCAL, BOTH):", "    if False:"),
    ("lan-door-open: the warning ignores `both`", SRC, "    if at(\"door\") in (LOCAL, BOTH):", "    if at(\"door\") == LOCAL:"),
    ("secure-channel-declared: no warning", SRC, "    if dec[\"secure_channel\"] and hand == CLOUD and console in (LOCAL, BOTH):", "    if False:"),
    # ---- data and plan ----
    ("preset 2 puts the processor in the cloud", SRC,
     "**_all(LOCAL, (\"processor\", \"watcher\", \"ticker\", \"hand\", \"custodian-session\", \"auth\", \"console\"))),",
     "**_all(LOCAL, (\"watcher\", \"ticker\", \"hand\", \"custodian-session\", \"auth\", \"console\"))),"),
    ("preset 3 declares no authenticator", SRC, "\"3\": {\"console_exposure\": \"internet\", \"authenticator\": True}", "\"3\": {\"console_exposure\": \"internet\"}"),
    ("the content plane loses a member", SRC, "CONTENT_PLANE = gcpplace.CONTENT_PLANE", "CONTENT_PLANE = gcpplace.CONTENT_PLANE[:3]"),
    ("the key is reported local when it is in the cloud", SRC, "{LOCAL: \"this machine\", CLOUD: \"Secret Manager (the cloud)\"", "{LOCAL: \"this machine\", CLOUD: \"this machine\""),
    ("the plan forgets the moves", SRC, "        if cur is None or a != b:", "        if False:"),
    ("the plan drops the key-move note", SRC, "    notes = [t for n, t in CONSEQUENCES if n in moved and cur is not None]", "    notes = []"),
    ("a changed preset is not marked custom", SRC, "        cfg[\"preset\"] = \"custom\"\n    cfg[\"declared\"]", "        pass\n    cfg[\"declared\"]"),
    ("an explicit custom is not honoured", SRC, "        if preset == \"custom\":", "        if False:"),
    ("`config plan` writes the record", CLI, "        pl = ac.plan(cur, req)\n", "        pl = ac.plan(cur, req); ac.path(m.data).write_text(json.dumps(req))\n"),
    ("`config plan` exits 0 on a refusal", CLI, "        return 1 if pl[\"validator\"][\"refusals\"] else 0", "        return 0"),
    ("`config show` exits 0 on a refused record", CLI, "            return 1 if cur and ac.validate(cur)[\"refusals\"] else 0", "            return 0"),
]

#: mutants that cannot be killed, with the reason
EQUIVALENT: dict = {
    "lan-door-open: the warning ignores `both`": "unreachable by design: a door set to both is refused as wrong-side "
    "before warnings are computed; the `in (LOCAL, BOTH)` is a belt for a later change that lets warnings run beside refusals",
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
