"""The index watcher on the chain node (A4): packed once, installed by exact sha256, and put back when it fails."""
import base64
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import types
import urllib.error

import pytest

from arann import gcpapply as ga
from arann import gcptenant as gt
from arann import nodewatcher as nw
from arann import nodewatcher_install as ni
from arann.doctor import Check
from arann.gcprender import GcpPlan, GcpSettings
from arann.manifest import REPO_ROOT
from test_gcptenant import FACTS

OPS = REPO_ROOT / "services" / "index" / "ops"
UNIT = (OPS / ni.UNIT_FILE).read_text()
S = GcpSettings(project="demo-proj")
SOURCE = "gs://demo-proj-demo-artifacts/watcher"
ENV = gt.watcher_env(gt.Facts(**FACTS), "demo-proj")
WORDS = "bottom drive obey lake curtain smoke basket hold race lonely fit walk"      # the public dev phrase
TOKEN = "ya29" + ".a-token-of-the-machine"


def make_bundle(mark="one", *, unit=UNIT, manifest=None, extra=()):
    out = io.BytesIO()
    files = {"MANIFEST.json": json.dumps(manifest or {"format": ni.FORMAT, "python": "3.11", "machine": "x86_64"}),
             "watcher-launch.py": f"# {mark}", ni.UNIT_FILE: unit, "lib/pkg/a.py": "x = 1"}
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            tar.addfile(info, io.BytesIO(text.encode()))
        for info in extra:
            tar.addfile(info)
    return hashlib.sha256(out.getvalue()).hexdigest(), out.getvalue()


class Machine:
    """The node: its bucket, systemd and journal. A start works unless the version (or `down`) is named broken."""

    def __init__(self, tmp):
        self.tmp, self.objects, self.broken, self.down = tmp, {}, set(), False
        self.calls, self.fetched, self.running, self.starts, self.enabled = [], [], None, 0, False
        self.now, self.journal, self.break_on = 0.0, [], None
        for d in ("units", "proc"):
            (tmp / d).mkdir()

    def node(self):
        n = ni.Node(root=str(self.tmp / "opt"), units=str(self.tmp / "units"), proc=str(self.tmp / "proc"),
                    run=self.run, open_url=self.open, sleep=self.sleep, clock=lambda: self.now,
                    machine=("3.11", "x86_64"))
        n.ensure_user = lambda: self.calls.append(["user"])
        return n

    def sleep(self, s):
        self.now += s

    def open(self, url, headers):
        if url == ni.METADATA:
            return io.BytesIO(json.dumps({"access_token": TOKEN}).encode())
        self.fetched.append(url)
        for sha, data in self.objects.items():
            if f"watcher%2F{sha}.tar.gz" in url:
                return io.BytesIO(data)
        raise urllib.error.HTTPError(url, 404, "no", {}, None)

    def run(self, argv):
        self.calls.append(argv)
        if self.break_on and self.break_on in argv:
            return 1, "Failed to do it"
        if argv[0] == "systemctl" and argv[1] == "enable":
            self.enabled = True
        if argv[0] == "systemctl" and argv[1] == "disable":
            self.running, self.enabled = None, False
        if argv[:2] == ["systemctl", "restart"]:
            self.starts += 1
            env = (self.tmp / "opt/current/env").read_text()
            app = os.path.basename(os.path.realpath(self.tmp / "opt/current/app"))
            ok = app not in self.broken and not self.down
            self.running = f"{self.starts:032x}"
            pid = self.tmp / "proc" / str(self.starts)
            pid.mkdir()
            (pid / "environ").write_bytes(env.replace("\n", "\0").encode())
            self.journal = ["mnem-watcher: starting", "cycle ok: acl=unchanged" if ok else
                            f"cycle error: RuntimeError heartbeat 403 {WORDS} {TOKEN}"]
        if argv[:2] == ["systemctl", "show"]:
            if not self.running:
                return 0, "ActiveState=inactive\nSubState=dead\nMainPID=0\nInvocationID=\nUnitFileState=\n"
            return 0, (f"ActiveState=active\nSubState=running\nMainPID={self.starts}\nInvocationID={self.running}\n"
                       f"UnitFileState={'enabled' if self.enabled else 'disabled'}\n")
        if argv[0] == "journalctl":
            if argv[1].startswith("_SYSTEMD") and argv[1] != f"_SYSTEMD_INVOCATION_ID={self.running}":
                return 0, ""
            return 0, "\n".join(self.journal) + "\n"
        return 0, ""

    def add(self, mark, broken=False, **kw):
        sha, data = make_bundle(mark, **kw)
        self.objects[sha] = data
        if broken:
            self.broken.add(sha)
        return sha

    def apply(self, sha, **env):
        return self.node().apply({"bundle": sha, "source": SOURCE, "env": {**ENV, **env}})

    def serving(self):
        return os.path.basename(os.path.realpath(self.tmp / "opt/current/app"))

    def changes(self):
        return [c for c in self.calls if c[0] == "user" or c[1] in ("restart", "enable", "disable", "daemon-reload")]

    def everything(self):
        return {str(p.relative_to(self.tmp)): (os.readlink(p) if p.is_symlink() else p.read_bytes())
                for p in self.tmp.rglob("*") if p.is_symlink() or p.is_file()}


@pytest.fixture
def m(tmp_path):
    return Machine(tmp_path)


# ---- on the node -------------------------------------------------------------------------------------------

def test_a_first_install_runs_the_exact_bundle_with_its_settings(m):
    sha = m.add("one")
    out = m.apply(sha)
    assert out["result"] == "running" and m.serving() == sha and m.enabled
    env = (m.tmp / "opt/current/env").read_text()
    assert env == "".join(f"{k}={ENV[k]}\n" for k in sorted(ENV)) + f"MNEM_WATCHER_RELEASE={out['release']}\n"
    assert (m.tmp / "units" / ni.UNIT).read_text() == UNIT


def test_running_it_again_changes_nothing(m):
    sha = m.add("one")
    m.apply(sha)
    before, fetched = m.everything(), list(m.fetched)
    m.calls.clear()
    assert m.apply(sha)["result"] == "unchanged"
    assert m.everything() == before and m.fetched == fetched and m.changes() == [] and m.starts == 1


def test_a_different_file_under_the_name_is_refused_and_the_running_one_stays(m):
    one, two = m.add("one"), m.add("two")
    m.apply(one)
    m.objects[two] = make_bundle("someone else's")[1]
    before = m.everything()
    with pytest.raises(ni.Refused, match="sha256"):
        m.apply(two)
    assert m.everything() == before and m.serving() == one and m.starts == 1


def test_a_bundle_that_is_not_there_is_refused(m):
    with pytest.raises(ni.Refused, match="HTTP 404"):
        m.apply("ab" * 32)
    assert m.changes() == []


def test_a_version_that_finishes_no_cycle_goes_back_and_says_so(m):
    one, two = m.add("one"), m.add("two", broken=True)
    good = m.apply(one)["release"]
    out = m.apply(two)
    assert (out["result"], out["back_to"], out["back_works"]) == ("went-back", good, True)
    assert m.serving() == one and [p.name for p in (m.tmp / "opt/versions").iterdir()] == [one]
    assert m.apply(one)["result"] == "unchanged"


def test_a_start_that_systemd_refuses_also_goes_back(m):
    one, two = m.add("one"), m.add("two")
    m.apply(one)
    n, real = m.node(), ni.Node.start
    n.start = lambda rid, seen=[]: (seen.append(1), real(n, rid), len(seen) == 1 and (_ for _ in ()).throw(
        RuntimeError("`systemctl restart` failed")))
    out = n.apply({"bundle": two, "source": SOURCE, "env": ENV})
    assert out["result"] == "went-back" and "restart" in out["error"] and m.serving() == one


def test_a_bad_setting_goes_back_with_its_version(m):
    one = m.add("one")
    m.apply(one)
    before = (m.tmp / "opt/current/env").read_text()
    n, real = m.node(), m.run
    n.run = lambda argv: (0, "cycle error: nope") if argv[0] == "journalctl" and "PUSH_INTERVAL=31" in (
        m.tmp / "opt/current/env").read_text() else real(argv)
    out = n.apply({"bundle": one, "source": SOURCE, "env": {**ENV, "PUSH_INTERVAL": "31"}})
    assert out["result"] == "went-back" and (m.tmp / "opt/current/env").read_text() == before


def test_a_first_install_that_fails_leaves_no_watcher(m):
    out = m.apply(m.add("one", broken=True))
    assert out["result"] == "stopped" and m.running is None and not m.enabled
    assert not (m.tmp / "units" / ni.UNIT).exists() and not (m.tmp / "opt/current").is_symlink()


def test_going_back_that_does_not_work_either_is_said(m):
    one, two = m.add("one"), m.add("two")
    m.apply(one)
    m.down = True
    out = m.apply(two)
    assert out["result"] == "went-back" and out["back_works"] is False and m.serving() == one


def test_the_same_step_updates_and_rolls_back(m):
    one, two = m.add("one"), m.add("two")
    for sha in (one, two):
        assert m.apply(sha)["result"] == "running"
    m.objects.clear()                                    # the earlier version is still on the disk
    assert m.apply(one)["result"] == "running" and m.serving() == one
    three = m.add("three")
    m.apply(three)
    assert {p.name for p in (m.tmp / "opt/versions").iterdir()} == {one, three}      # no more than two are kept


def test_a_run_cut_off_after_the_switch_still_goes_back_to_the_good_one(m):
    one, two = m.add("one"), m.add("two", broken=True)
    good = m.apply(one)["release"]
    n = m.node()
    n.wait_healthy = lambda rid: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        n.apply({"bundle": two, "source": SOURCE, "env": ENV})
    assert m.serving() == two
    out = m.apply(two)
    assert out["result"] == "went-back" and out["back_to"] == good and m.serving() == one


def test_a_stopped_watcher_is_started_again_and_a_broken_index_does_not_remove_it(m):
    one = m.add("one")
    m.apply(one)
    m.running = None
    assert m.apply(one)["result"] == "running"
    m.down, m.journal = True, ["cycle ok: x", "cycle error: y"]
    assert m.apply(one)["result"] == "not-working" and m.serving() == one and m.enabled


def test_a_watcher_arann_did_not_install_is_never_replaced(m):
    theirs = (OPS / "mnem-index-push.service").read_text()             # the Docker form of hosted tenants
    (m.tmp / "units" / ni.UNIT).write_text(theirs)
    with pytest.raises(ni.Refused, match="Two watchers"):
        m.apply(m.add("one"))
    assert (m.tmp / "units" / ni.UNIT).read_text() == theirs and m.changes() == []


def _member(name, kind=tarfile.REGTYPE, link=""):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, link
    return info


@pytest.mark.parametrize("extra", [_member("../out"), _member("/etc/x"), _member("a/../../b"),
                                   _member("l", tarfile.SYMTYPE, "/etc"),
                                   _member("h", tarfile.LNKTYPE, "MANIFEST.json"), _member("d", tarfile.CHRTYPE)])
def test_a_bundle_that_reaches_outside_itself_is_refused(m, extra):
    with pytest.raises(ni.Refused):
        m.apply(m.add("one", extra=[extra]))
    assert m.changes() == [] and list((m.tmp / "opt/versions").iterdir()) == []


@pytest.mark.parametrize("kw", [{"manifest": {"format": ni.FORMAT, "python": "3.13", "machine": "x86_64"}},
                                {"manifest": {"format": "other"}}, {"unit": "[Unit]\n"}])
def test_a_bundle_for_another_machine_or_with_another_unit_is_refused(m, kw):
    with pytest.raises(ni.Refused):
        m.apply(m.add("one", **kw))
    assert m.changes() == []


def test_nothing_the_node_says_or_writes_holds_a_key_or_a_token(m):
    m.apply(m.add("one"))
    out = m.apply(m.add("two", broken=True))
    said = json.dumps(out)
    assert "heartbeat 403" in said and "[removed]" in said
    kept = b"".join(v if isinstance(v, bytes) else v.encode() for v in m.everything().values())
    for secret in (WORDS, TOKEN):
        assert secret not in said and secret.encode() not in kept
        assert not any(secret in " ".join(c) for c in m.calls)


# ---- values ------------------------------------------------------------------------------------------------

EVIL = ["$(touch /tmp/x)", "`id`", "a;id", "a'b", 'a"b', "a b", "a\nLD_PRELOAD=/tmp/x.so", "a|b", "-oProxyCommand=id",
        "%n", "../x", "", "a\\"]


def _cmd(**kw):
    env = "^|^" + "|".join(f"{k}={v}" for k, v in {**ENV, **kw.pop("env", {})}.items())
    w = {"bundle": "ab" * 32, "source": SOURCE, "node": "arann-demo-node-1", "zone": "asia-southeast1-b",
         "project": "demo-proj", **kw}
    return ["arann", "node-watcher", w["bundle"], w["source"], w["node"], w["zone"], "--project", w["project"],
            "--env", env]


@pytest.mark.parametrize("evil", EVIL)
def test_no_value_can_carry_a_command(evil):
    ran = []
    good = {"bundle": "ab" * 32, "source": SOURCE, "node": "arann-demo-node-1", "zone": "asia-southeast1-b",
            "project": "demo-proj"}
    for name in good:
        for value in (evil, good[name] + evil if evil else ""):
            with pytest.raises(nw.NodeWatcherError):
                nw.step(_cmd(**{name: value}), run=ran.append)
    for name in ENV:
        for value in (evil, ENV[name] + evil if evil else ""):
            with pytest.raises(nw.NodeWatcherError):
                nw.step(_cmd(env={name: value}), run=ran.append)
            with pytest.raises(ni.Refused):                         # and the node does not take our word for it
                ni.check({"bundle": "ab" * 32, "source": SOURCE, "env": {**ENV, name: value}})
    assert ran == []


def test_a_setting_that_is_not_in_the_list_or_names_another_secret_is_refused():
    for env in ({"LD_PRELOAD": "x"}, {"RUNTIME_KEY_SECRET": "custodian-key"}, {"PROJECT": "other-proj"},
                {"MNEM_PUSH_MNEMONIC": "x"}):
        with pytest.raises(nw.NodeWatcherError):
            nw.parse(_cmd(env=env))
    with pytest.raises(nw.NodeWatcherError, match="twice"):
        nw.parse([*_cmd()[:-1], _cmd()[-1] + "|PUSH_INTERVAL=5"])


def test_the_command_reaches_the_node_whole_through_a_real_shell(tmp_path):
    """The words sent, read by a shell as ssh's far side does: the install script runs, and (not root here) refuses."""
    (tmp_path / "sudo").write_text('#!/bin/sh\n[ "$1" = -n ] || exit 9\nshift\nexec "$@"\n')
    (tmp_path / "sudo").chmod(0o755)
    text = nw.remote_command({"bundle": "ab" * 32, "source": SOURCE, "env": ENV})
    assert re.fullmatch(r"[A-Za-z0-9+/=]+ [A-Za-z0-9+/=]+", text.rsplit("' ", 1)[1])
    assert len(text) < 60_000 and json.loads(base64.b64decode(shlex.split(text)[-1]))["env"] == ENV
    p = subprocess.run(["bash", "-c", text.replace("/usr/bin/python3", shlex.quote(sys.executable))],
                       capture_output=True, text=True, env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    if os.geteuid() != 0:
        assert p.returncode == 1 and nw._result(p.stdout) == {"result": "refused",
                                                              "error": "this must run as root on the node"}, p.stderr


# ---- arann's side --------------------------------------------------------------------------------------------

def test_the_step_goes_through_iap_and_reports_what_runs():
    calls = []

    def run(argv):
        calls.append(argv)
        return 0, ni.RESULT + json.dumps({"result": "running", "release": "r", "bundle": "ab" * 32})
    out = nw.step(_cmd(), run=run, say=lambda s: None)
    assert "is running" in out["how"] and calls[0][:4] == ["gcloud", "compute", "ssh", "arann-demo-node-1"]
    assert "--tunnel-through-iap" in calls[0] and calls[0][calls[0].index("--project") + 1] == "demo-proj"


@pytest.mark.parametrize("answer,says", [
    ({"result": "went-back", "back_to_bundle": "cd" * 32, "back_works": True, "log": "cycle error: 403"},
     "went back to the previous version .cdcdcdcdcdcd., which is running. Why: cycle error: 403"),
    ({"result": "went-back", "back_to_bundle": "cd" * 32, "back_works": False}, "not being kept up to date"),
    ({"result": "stopped"}, "no watcher runs"), ({"result": "refused", "error": "sha256"}, "was not changed"),
    (None, "run this again"), ("not json", "run this again")])
def test_a_failure_says_what_runs_now(answer, says):
    text = ni.RESULT + (json.dumps(answer) if isinstance(answer, dict) else str(answer))
    with pytest.raises(nw.NodeWatcherError, match=says):
        nw.step(_cmd(), run=lambda argv: (1, text if answer else f"ssh: lost {WORDS}"), say=lambda s: None)


def test_an_answer_about_another_bundle_is_not_a_success():
    text = ni.RESULT + json.dumps({"result": "running", "bundle": "cd" * 32})
    with pytest.raises(nw.NodeWatcherError):
        nw.step(_cmd(), run=lambda argv: (0, text), say=lambda s: None)


def _build(tag, sha, **kw):
    return {"tags": [tag], "status": "SUCCESS",
            "serviceAccount": "projects/demo-proj/serviceAccounts/arann-build@demo-proj.iam.gserviceaccount.com",
            "results": {"buildStepOutputs": [base64.b64encode(sha.encode()).decode()]}, **kw}


def _find(builds):
    return nw.bundle("t", project="demo-proj", region="r", account="arann-build@demo-proj.iam.gserviceaccount.com",
                     run=lambda argv: (0, json.dumps(builds)))


def test_the_bundle_is_the_one_aranns_own_build_reported():
    ours = _build("t", "ab" * 32)
    others = [_build("t", "cd" * 32, serviceAccount="projects/x/serviceAccounts/someone@x"), _build("u", "ef" * 32),
              _build("t", "ef" * 32, status="FAILURE"), _build("t", "not a sha")]
    assert _find([*others, ours]) == "ab" * 32
    with pytest.raises(nw.NodeWatcherError, match="not packed yet"):
        _find(others)
    with pytest.raises(nw.NodeWatcherError, match="cannot read"):
        _find([{"tags": ["t"]}])


def test_the_staged_source_is_this_checkouts_and_its_tag_follows_the_code(tmp_path):
    a, tag = nw.stage(tmp_path / "a", SOURCE)
    assert nw.stage(tmp_path / "b", SOURCE)[1] == tag
    assert nw.stage(tmp_path / "b", "gs://demo-bucket/watcher")[1] != tag
    assert {p.name for p in a.iterdir()} == {"content", "mnembook", "index", "_wheels", "cloudbuild.json", *nw.OPS}
    assert (a / "index" / "acl_projection.py").is_file() and not list(a.rglob("__pycache__"))
    cfg = json.loads((a / "cloudbuild.json").read_text())
    assert cfg["tags"] == [tag] and "$" not in json.dumps(cfg["steps"]) and re.fullmatch(r"\w[\w.-]{0,127}", tag)
    (a / "push-watcher.py").write_text("changed")
    assert nw._digest(a) != nw._digest(tmp_path / "b")


def test_the_plan_lets_the_build_create_and_read_only_the_watchers_folder():
    it = next(i for i in gt.render_services("demo", S, gt.Facts(**FACTS)).items if i.id == "image-watcher")
    grants = [a for a in it.argvs if "add-iam-policy-binding" in a]
    assert {a[a.index("--role") + 1] for a in grants} == {"roles/storage.objectCreator", "roles/storage.objectViewer"}
    for a in grants:
        assert a[4] == "gs://demo-proj-demo-artifacts" and "/objects/watcher/" in a[a.index("--condition") + 1]
        assert "arann-build@" in a[a.index("--member") + 1]


def test_apply_packs_installs_and_asks_the_node_again_next_time(tmp_path):
    """The two items through arann's own apply. A second apply runs the node's step again: going back is that step."""
    full = gt.render_services("demo", S, gt.Facts(**FACTS))
    plan = GcpPlan(deployment="demo", settings=S, to_gcp=["services"], stays={}, part="services")
    plan.items.extend(types.SimpleNamespace(**{**vars(i), "after": (), "price": i.price}) for i in full.items
                      if i.id in ("image-watcher", "watcher"))
    data, calls = tmp_path / "arann", []
    data.mkdir()

    def run(argv):
        calls.append(argv)
        if argv[1:3] == ["builds", "list"]:
            tag = re.search(r"tags=(\S+)", argv[argv.index("--filter") + 1]).group(1)
            return 0, json.dumps([_build(tag, "ab" * 32)])
        if argv[1:3] == ["compute", "ssh"]:
            sent = json.loads(base64.b64decode(argv[-1].rsplit(" ", 1)[1]))
            assert sent == {"bundle": "ab" * 32, "source": SOURCE, "env": ENV}
            return 0, ni.RESULT + json.dumps({"result": "running", "release": "r", "bundle": "ab" * 32})
        return 0, ""

    def go():
        calls.clear()
        out = ga.Apply(plan, data=data, chain_root=data / "chain", ask=lambda t: True, run=run, say=lambda s: None,
                       doctor=lambda removing=frozenset(): [Check("x", True, "")]).run_all()
        return out["ran"], [c[1:3] for c in calls]
    ran, did = go()
    assert ran == ["image-watcher", "watcher"] and ["builds", "submit"] in did and ["compute", "ssh"] in did
    ran, did = go()
    assert ran == ["watcher"] and ["builds", "submit"] not in did and ["compute", "ssh"] in did
