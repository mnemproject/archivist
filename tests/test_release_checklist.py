"""ops/release-checklist.py (release checklist C1): list, run, status, the error rules and the evidence guard.

Checks under test are tiny modules written into a temp dir and put on sys.path, driven through the real runner."""
import importlib.util
import json
import os
import subprocess
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_OPS = os.path.join(_ROOT, "ops")
if _OPS not in sys.path:
    sys.path.insert(0, _OPS)


def _load():
    spec = importlib.util.spec_from_file_location("release_checklist_under_test",
                                                  os.path.join(_OPS, "release-checklist.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rc = _load()
SHA = "a" * 40
SHA2 = "b" * 40

CHECK_BODIES = {
    "t_pass": "from release_checks.core import ok\ndef run(ctx):\n    return ok('3 files, 0 findings')\n",
    "t_fail": "from release_checks.core import fail\ndef run(ctx):\n    return fail('2 findings: a.py:3 rule x')\n",
    "t_err": "from release_checks.core import error\ndef run(ctx):\n    return error('tool missing')\n",
    "t_skip": "from release_checks.core import skipped\ndef run(ctx):\n    return skipped('not applicable')\n",
    "t_boom": "def run(ctx):\n    raise RuntimeError('boom with value hunter2hunter2')\n",
    "t_exit": "import sys\ndef run(ctx):\n    sys.exit(0)\n",
    "t_noreturn": "def run(ctx):\n    return None\n",
    "t_badout": "from release_checks.core import Outcome\ndef run(ctx):\n    return Outcome('green', 'x')\n",
    "t_norun": "x = 1\n",
    "t_exit_import": "import sys\nsys.exit(0)\ndef run(ctx):\n    pass\n",
    "t_badimport": "import a_module_that_does_not_exist_anywhere\ndef run(ctx):\n    pass\n",
    "t_email": "from release_checks.core import ok\ndef run(ctx):\n    return ok('mail to someone@example.org')\n",
    "t_token": "from release_checks.core import ok\ndef run(ctx):\n    return ok('ghp_' + 'A' * 30)\n",
    "t_assign": "from release_checks.core import ok\ndef run(ctx):\n    return ok('password=' + 'x' * 12)\n",
    "t_ctx": ("import os\nfrom release_checks.core import ok, fail\n"
              "def run(ctx):\n    open(os.path.join(ctx.scratch, 'f'), 'w').write('x')\n"
              "    return ok('%s|%s|%s' % (ctx.commit, os.path.isabs(ctx.root), ctx.env.get('T_ENV')))\n"),
}


@pytest.fixture
def world(tmp_path, monkeypatch):
    pkg = tmp_path / "mods"
    pkg.mkdir()
    for name, body in CHECK_BODIES.items():
        (pkg / (name + ".py")).write_text(body)
    monkeypatch.syspath_prepend(str(pkg))
    monkeypatch.setenv("MNEM_CHECKLIST_DIR", str(tmp_path / "results"))
    monkeypatch.setenv("T_ENV", "seen")
    monkeypatch.setattr(rc, "resolve_commit", lambda arg, need_checkout: arg or SHA)  # tested for real below

    def checklist(rows):
        data = {"checks": [{"id": i, "stage": "src", "severity": sev, "module": m, "what": "w " + i}
                           for i, sev, m in rows]}
        p = tmp_path / "list.json"
        p.write_text(json.dumps(data))
        return str(p)
    return checklist


def _run(argv, capsys):
    code = rc.main(argv)
    return code, capsys.readouterr().out


def test_real_checklist_is_valid_and_has_noop():
    checks = rc.load_checks()
    ids = [c["id"] for c in checks]
    assert len(ids) == len(set(ids))
    assert "self.noop" in ids
    # every row of plan section 3: 8 src, 4 build, 6 pub
    assert sum(c["stage"] == "src" for c in checks) == 8
    assert sum(c["stage"] == "build" for c in checks) == 4
    assert sum(c["stage"] == "pub" for c in checks) == 6
    assert {c["severity"] for c in checks} <= {"required", "advisory"}


def test_list_prints_every_check(world, capsys):
    lp = world([("a.one", "required", "t_pass"), ("a.two", "advisory", "t_fail")])
    code, out = _run(["--checklist", lp, "list"], capsys)
    assert code == 0 and "a.one" in out and "a.two" in out
    code, out = _run(["--checklist", lp, "list", "--json"], capsys)
    rows = json.loads(out)
    assert [r["id"] for r in rows] == ["a.one", "a.two"] and all(r["built"] for r in rows)


def test_run_prints_a_record_and_writes_it(world, capsys, tmp_path):
    lp = world([("a.one", "required", "t_pass")])
    code, out = _run(["--checklist", lp, "run", "a.one", "--commit", SHA, "--json"], capsys)
    rec = json.loads(out)
    assert code == 0
    assert set(rec) == {"id", "commit", "started_at", "finished_at", "outcome", "evidence"}  # no machine/signature
    assert rec["outcome"] == "pass" and rec["commit"] == SHA and rec["evidence"] == "3 files, 0 findings"
    lines = (tmp_path / "results" / (SHA + ".jsonl")).read_text().splitlines()
    assert [json.loads(l)["id"] for l in lines] == ["a.one"]


def test_run_no_record_writes_nothing(world, capsys, tmp_path):
    lp = world([("a.one", "required", "t_pass")])
    _run(["--checklist", lp, "run", "a.one", "--commit", SHA, "--no-record"], capsys)
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize("mod,outcome,code", [("t_pass", "pass", 0), ("t_fail", "fail", 1), ("t_err", "error", 2),
                                              ("t_skip", "skipped", 3)])
def test_exit_codes_follow_the_outcome(world, capsys, mod, outcome, code):
    lp = world([("a.one", "required", mod)])
    got, out = _run(["--checklist", lp, "run", "a.one", "--commit", SHA, "--json"], capsys)
    assert json.loads(out)["outcome"] == outcome and got == code


def test_a_check_whose_own_import_fails_is_not_called_missing(world, capsys):
    lp = world([("a.one", "required", "t_badimport")])
    code, out = _run(["--checklist", lp, "run", "a.one", "--commit", SHA, "--json"], capsys)
    ev = json.loads(out)["evidence"]
    assert code == 2 and "failed to import (ModuleNotFoundError)" in ev and "not built here" not in ev


@pytest.mark.parametrize("mod", ["t_boom", "t_exit", "t_noreturn", "t_badout", "t_norun", "does_not_exist"])
def test_a_broken_check_is_error_never_pass(world, capsys, mod):
    lp = world([("a.one", "required", mod)])
    code, out = _run(["--checklist", lp, "run", "a.one", "--commit", SHA, "--json"], capsys)
    rec = json.loads(out)
    assert rec["outcome"] == "error" and code == 2
    assert "hunter2" not in out  # an exception message is never echoed, only its type


@pytest.mark.parametrize("mod,rule", [("t_email", "email"), ("t_token", "github-token"),
                                      ("t_assign", "assigned-secret")])
def test_secret_shaped_evidence_is_blocked_without_echo(world, capsys, mod, rule):
    lp = world([("a.one", "required", mod)])
    code, out = _run(["--checklist", lp, "run", "a.one", "--commit", SHA, "--json"], capsys)
    rec = json.loads(out)
    assert rec["outcome"] == "error" and rule in rec["evidence"] and code == 2
    for leaked in ("someone@example.org", "ghp_AAAA", "xxxxxxxx"):
        assert leaked not in out


def test_guard_lets_plain_counts_and_paths_through():
    assert rc.guard_evidence("12 files, ops/x.py:40 rule src.defaults.token") is None
    assert rc.guard_evidence("sha256 " + "ab" * 32) is None


def test_ctx_carries_commit_root_scratch_and_env(world, capsys):
    lp = world([("a.one", "required", "t_ctx")])
    _, out = _run(["--checklist", lp, "run", "a.one", "--commit", SHA, "--json"], capsys)
    assert json.loads(out)["evidence"] == SHA + "|True|seen"


def test_unknown_id_and_bad_commit(world, capsys):
    lp = world([("a.one", "required", "t_pass")])
    assert rc.main(["--checklist", lp, "run", "nope", "--commit", SHA]) == 64
    with pytest.raises(ValueError):
        rc.main(["--checklist", lp, "run", "a.one", "--commit", "../etc"])


def test_status_missing_required_is_red(world, capsys):
    lp = world([("a.one", "required", "t_pass"), ("a.two", "required", "t_pass")])
    _run(["--checklist", lp, "run", "a.one", "--commit", SHA], capsys)
    code, out = _run(["--checklist", lp, "status", "--commit", SHA, "--json"], capsys)
    data = json.loads(out)
    assert code == 1 and data["green"] is False
    assert {r["id"]: r["state"] for r in data["checks"]} == {"a.one": "pass", "a.two": "missing"}


def test_status_all_required_pass_is_green_and_advisory_never_blocks(world, capsys):
    lp = world([("a.one", "required", "t_pass"), ("a.adv", "advisory", "t_fail")])
    _run(["--checklist", lp, "run", "a.one", "--commit", SHA], capsys)
    _run(["--checklist", lp, "run", "a.adv", "--commit", SHA], capsys)
    code, out = _run(["--checklist", lp, "status", "--commit", SHA, "--json"], capsys)
    data = json.loads(out)
    assert code == 0 and data["green"] is True
    assert {r["id"]: r["state"] for r in data["checks"]}["a.adv"] == "fail"


@pytest.mark.parametrize("mod", ["t_fail", "t_err", "t_skip", "t_boom"])
def test_status_fail_error_skipped_required_are_red(world, capsys, mod):
    lp = world([("a.one", "required", mod)])
    _run(["--checklist", lp, "run", "a.one", "--commit", SHA], capsys)
    code, _ = _run(["--checklist", lp, "status", "--commit", SHA], capsys)
    assert code == 1


def test_status_uses_the_latest_record_per_check(world, capsys, tmp_path):
    lp = world([("a.one", "required", "t_fail")])
    _run(["--checklist", lp, "run", "a.one", "--commit", SHA], capsys)
    # the check is fixed and re-run: the later record wins
    (tmp_path / "mods" / "t_fail.py").write_text(CHECK_BODIES["t_pass"])
    sys.modules.pop("t_fail", None)
    _run(["--checklist", lp, "run", "a.one", "--commit", SHA], capsys)
    code, _ = _run(["--checklist", lp, "status", "--commit", SHA], capsys)
    assert code == 0


def test_a_new_commit_needs_new_results(world, capsys):
    lp = world([("a.one", "required", "t_pass")])
    _run(["--checklist", lp, "run", "a.one", "--commit", SHA], capsys)
    code, _ = _run(["--checklist", lp, "status", "--commit", SHA2], capsys)
    assert code == 1


def test_status_ignores_a_damaged_line_and_a_foreign_commit_record(world, capsys, tmp_path):
    lp = world([("a.one", "required", "t_pass")])
    d = tmp_path / "results"
    d.mkdir()
    forged = {"id": "a.one", "commit": SHA2, "started_at": "x", "finished_at": "y", "outcome": "pass"}
    (d / (SHA + ".jsonl")).write_text("not json\n" + json.dumps(forged) + "\n")
    code, _ = _run(["--checklist", lp, "status", "--commit", SHA], capsys)
    assert code == 1


def test_import_time_exit_is_an_error_not_a_silent_success(world, capsys):
    lp = world([("a.one", "required", "t_exit_import")])
    code, out = _run(["--checklist", lp, "run", "a.one", "--commit", SHA, "--json"], capsys)
    rec = json.loads(out)
    assert code == 2 and rec["outcome"] == "error" and "failed to import (SystemExit)" in rec["evidence"]


def test_a_module_that_does_not_exist_is_said_to_be_not_built(world, capsys):
    lp = world([("a.one", "required", "does_not_exist_anywhere")])
    code, out = _run(["--checklist", lp, "run", "a.one", "--commit", SHA, "--json"], capsys)
    ev = json.loads(out)["evidence"]
    assert code == 2 and "is not built here" in ev and "failed to import" not in ev


@pytest.fixture
def real_repo(tmp_path, monkeypatch):
    r = tmp_path / "gitrepo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    for k, v in (("user.email", "t@example.org"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(r), "config", k, v], check=True)
    (r / "f").write_text("1")
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(r), "commit", "-qm", "one"], check=True)
    first = subprocess.run(["git", "-C", str(r), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (r / "f").write_text("2")
    subprocess.run(["git", "-C", str(r), "commit", "-qam", "two"], check=True)
    monkeypatch.setattr(rc, "ROOT", str(r))
    return r, first


def test_commit_resolution_for_run_and_status(real_repo, monkeypatch, capsys):
    r, first = real_repo
    real = importlib.util.spec_from_file_location("rc_real", os.path.join(_OPS, "release-checklist.py"))
    mod = importlib.util.module_from_spec(real)
    real.loader.exec_module(mod)
    mod.ROOT = str(r)
    head = subprocess.run(["git", "-C", str(r), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert mod.resolve_commit(None, True) == head
    assert mod.resolve_commit("HEAD", True) == head                     # a name is resolved, not a traceback
    assert mod.resolve_commit(head[:10], True) == head                   # a short sha too
    for bad in (first, "no-such-ref"):                                   # not the checked-out commit / unknown
        with pytest.raises(SystemExit) as e:
            mod.resolve_commit(bad, True)
        assert e.value.code == 64
    assert mod.resolve_commit(first, False) == first                    # status only reads records
    (r / "f").write_text("dirty")                                       # tracked file edited
    with pytest.raises(SystemExit) as e:
        mod.resolve_commit("HEAD", True)
    assert e.value.code == 64
    assert mod.resolve_commit("HEAD", False) == head


def test_a_checklist_with_a_bad_row_is_refused(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text(json.dumps({"checks": [{"id": "x", "stage": "nope", "severity": "required", "module": "m",
                                         "what": "w"}]}))
    with pytest.raises(ValueError):
        rc.load_checks(str(p))
    p.write_text(json.dumps({"checks": [{"id": "x", "stage": "src", "severity": "required", "module": "m",
                                         "what": "w"}] * 2}))
    with pytest.raises(ValueError):
        rc.load_checks(str(p))


def test_the_runner_runs_as_a_script_end_to_end(tmp_path):
    env = dict(os.environ, MNEM_CHECKLIST_DIR=str(tmp_path))
    script = os.path.join(_OPS, "release-checklist.py")
    out = subprocess.run([sys.executable, script, "status", "--commit", SHA, "--json"], capture_output=True,
                         text=True, env=env)
    assert out.returncode == 1 and json.loads(out.stdout)["green"] is False  # nothing recorded for that commit
    out = subprocess.run([sys.executable, script, "run", "self.noop", "--commit", SHA], capture_output=True,
                         text=True, env=env)
    assert out.returncode == 64 and "Traceback" not in out.stderr  # not a commit of this checkout: refused
    out = subprocess.run([sys.executable, script, "list"], capture_output=True, text=True, env=env)
    assert out.returncode == 0 and "self.noop" in out.stdout
