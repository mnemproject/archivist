"""The checklist's kit rows: what the deploy tool is told, what is done with its report, and what it never sees."""
from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

import pytest

from arann import checklist as cl
from arann import consolekit as ck
from arann import custody, gcptenant
from arann import installed as ins

from checklist_world import COMMIT, DEP, FACTS, PROJECT, World  # noqa: F401

HOST = f"{PROJECT}.as.r.appspot.com"


def make_kit(repo: Path) -> Path:
    kit = repo / "services" / "_cloudkit"
    tool = kit / "ops" / "selfhost" / "deploy.py"
    tool.parent.mkdir(parents=True)
    tool.write_text("def upgrade(): pass\n")
    body = tool.read_bytes()
    (kit / "KIT.json").write_text(json.dumps({"format": 1, "source_commit": COMMIT, "files": {
        "ops/selfhost/deploy.py": {"size": len(body), "sha256": hashlib.sha256(body).hexdigest()}}}))
    return kit


class Tool:
    """The deploy tool: remembers how it was called and writes the report it was asked for."""

    def __init__(self):
        self.calls, self.rc, self.says, self.report, self.moved = [], 0, ["[1/2] Deploy the relay", "    $ gcloud run deploy"], True, []

    def __call__(self, argv, env, line):
        self.calls.append((argv, env))
        for x in self.says:
            line(x)
        if self.rc == 0 and self.report:
            part = argv[argv.index("--part") + 1]
            names = {"relay": ["selfhost-relay"], "archive": ["selfhost-toolbox", "custodian-session"], "console": ["auth", "console"]}
            where = "appengine" if part == "console" else "cloudrun"
            Path(argv[argv.index("--report") + 1]).write_text(json.dumps({"format": "selfhost-report/1", "moved": self.moved, "entries": {
                n: {"where": where, "source": "console", "version": argv[argv.index("--release") + 1], "commit": COMMIT,
                    "detail": {"project": PROJECT, "revision": f"{n}-new"}} for n in names[part]}}))
        return self.rc

    def flag(self, name, call=-1):
        argv = self.calls[call][0]
        return argv[argv.index(name) + 1]


class Archive:
    def __init__(self, tmp_path):
        self.name, self.data = DEP, tmp_path / "data"
        self.data.mkdir()
        self.settings = cl.gr.GcpSettings(project=PROJECT)
        self.who = {"account": "Owner@example.org"}
        self.release = {"version": "0.9.0", "commit": COMMIT}
        self._facts = gcptenant.Facts(**FACTS)
        self.records = cl.Records(self.data)

    def facts(self):
        return self._facts


@pytest.fixture
def world(tmp_path):
    a, tool, google = Archive(tmp_path), Tool(), []

    def run(argv):
        google.append(argv)
        text = " ".join(argv)
        if "status.url" in text:
            return 0, f"https://{argv[4]}-abc-as.a.run.app\n"
        if "status.traffic" in text or "traffic_split" in text:
            return 0, serving(argv)
        if "defaultHostname" in text:
            return 0, HOST + "\n"
        return 0, "True\n"
    make_kit(tmp_path / "repo")
    now = {}

    def serving(argv):
        name = next((x[10:] for x in argv if x.startswith("--service=")), argv[4])
        return now.get(name, "") if argv[1] == "app" else json.dumps(
            {"status": {"traffic": [{"revisionName": now[name], "percent": 100}] if name in now else []}})
    kit = ck.ConsoleKit(run=run, fetch=lambda u: 200, stream=tool, repo=tmp_path / "repo")
    kit.google, kit.serving = google, now
    return a, kit, tool


@pytest.mark.parametrize("row,part", [("relay", "relay"), ("toolbox-session", "archive"), ("console", "console")])
def test_each_row_is_one_part_of_the_tool_and_its_report_is_the_record(world, row, part):
    a, kit, tool = world
    said = []
    made = kit.install(a, cl.BY_ID[row], said.append)
    assert tool.calls[0][0][3] == "apply" and tool.flag("--part") == part and "--yes" in tool.calls[0][0]
    assert set(made) == set(cl.BY_ID[row].parts)
    assert any(x.startswith("[1/2] Deploy the r") for x in said)          # with its number: the list counts by it
    ins.record(a.data, DEP, made, by="test")                             # the record takes it as it is
    assert not list((a.data / "cloud-console").glob(".report-*"))


def test_the_tool_is_told_names_and_addresses_and_never_a_key(world, monkeypatch):
    a, kit, tool = world
    monkeypatch.setenv("SELFHOST_KEYRING_FILE", "/somewhere/else.json")
    kit.install(a, cl.BY_ID["toolbox-session"], lambda _t: None)
    argv, env = tool.calls[0]
    assert "--secrets-in-place" in argv and tool.flag("--custodian-key-secret") == custody.CUSTODIAN_KEY
    assert not {"--keyring-file", "--runtime-key-file", "--pq-words-file"} & set(argv)
    assert not [k for k in env if k.startswith("SELFHOST_")]
    assert tool.flag("--media-url") == "https://media-abc-as.a.run.app"
    assert tool.flag("--node-rpc") == f"ws://{FACTS['node_ip']}:9944"
    assert (tool.flag("--request-channel"), tool.flag("--principal-channel")) == ("5", "4")
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"                         # or the kit would not check out next time


def test_the_owner_is_written_down_once_and_another_sign_in_does_not_take_the_console(world):
    a, kit, tool = world
    kit.install(a, cl.BY_ID["relay"], lambda _t: None)
    a.who = {"account": "someone.else@example.org"}
    kit.install(a, cl.BY_ID["console"], lambda _t: None)
    assert tool.flag("--owner-email") == "owner@example.org"
    assert "its owner is owner@example.org" in kit.describe(a, cl.BY_ID["console"])["makes"]
    ck.owners_file(a.data).write_text("{}")
    with pytest.raises(ck.ConsoleKitError, match="cannot be read"):
        kit.install(a, cl.BY_ID["console"], lambda _t: None)


def test_with_nobody_signed_in_nothing_runs(world):
    a, kit, tool = world
    a.who = {"account": None}
    with pytest.raises(ck.ConsoleKitError, match="no Google account"):
        kit.install(a, cl.BY_ID["relay"], lambda _t: None)
    assert tool.calls == [] and not ck.owners_file(a.data).exists()


def test_describing_a_row_writes_nothing_and_asks_nobody(world):
    a, kit, tool = world
    for row in ck.PARTS:
        got = kit.describe(a, cl.BY_ID[row])
        assert got["makes"] and got["monthly_usd"] == 0.0
    assert not ck.owners_file(a.data).exists() and tool.calls == [] and kit.google == []


def test_the_console_is_opened_at_the_address_its_sign_in_accepts(world):
    a, kit, _ = world
    assert cl.console_url(a) == f"https://console-dot-{PROJECT}.appspot.com/"
    ins.record(a.data, DEP, kit.install(a, cl.BY_ID["console"], lambda _t: None), by="test")
    assert cl.console_url(a) == f"https://console-dot-{HOST}/"
    asked = []
    kit.fetch = lambda u: asked.append(u) or 200
    assert kit.check(a, cl.BY_ID["console"]) == (True, "the console and its sign-in answer")
    assert asked == [f"https://console-dot-{HOST}/health", f"https://auth-dot-{HOST}/health"]


@pytest.mark.parametrize("how", ["changed", "missing"])
def test_a_kit_that_is_not_as_it_was_built_deploys_nothing(world, how):
    a, kit, tool = world
    f = kit.repo / "services" / "_cloudkit" / "ops" / "selfhost" / "deploy.py"
    f.write_text("def upgrade(): evil\n") if how == "changed" else f.unlink()
    with pytest.raises(ck.ConsoleKitError, match="not used"):
        kit.install(a, cl.BY_ID["relay"], lambda _t: None)
    assert tool.calls == []


def test_a_failure_says_what_the_tool_and_google_said(world):
    a, kit, tool = world
    tool.rc, tool.says = 1, ["[3/9] Deploy the relay", "ERROR: (gcloud.run.deploy) PERMISSION_DENIED: no", "    FAILED: Deploy the relay failed (exit 1)"]
    with pytest.raises(ck.ConsoleKitError) as e:
        kit.install(a, cl.BY_ID["relay"], lambda _t: None)
    assert "Deploy the relay failed" in str(e.value) and "PERMISSION_DENIED" in str(e.value)
    assert cl.explain(cl.BY_ID["relay"], "install", e.value, dep=DEP)["what"].startswith("Google says your account may not")
    assert not list((a.data / "cloud-console").glob(".report-*"))


def test_without_a_report_nothing_is_claimed(world):
    a, kit, tool = world
    tool.report = False
    with pytest.raises(ck.ConsoleKitError, match="no readable report"):
        kit.install(a, cl.BY_ID["relay"], lambda _t: None)


class Mover:
    """checklistrun.EngineMover, as the kit uses it."""

    def __init__(self, a):
        self.a, self.moved, self.fail = a, None, False

    def _ours(self, a, row):
        return {n: ins.read(a.data)["services"][n] for n in row.parts}

    def _converge(self, a, say):
        return self

    def put_back(self):
        return ["selfhost-toolbox: COULD NOT PUT BACK (no)"] if self.fail else [f"{m['service']} → {m['back']}" for m in self.moved]


def test_an_update_records_the_new_version_and_keeps_the_way_back(world, monkeypatch):
    a, kit, tool = world
    row = cl.BY_ID["toolbox-session"]
    ins.record(a.data, DEP, kit.install(a, row, lambda _t: None), by="test")
    monkeypatch.setattr("arann.gcpdoctor.approve_route", lambda *x: ([], []))       # the queue is there
    monkeypatch.setattr("arann.gcpdoctor.deploy_route", lambda *x: ([], []))
    kit.mover, a.release = Mover(a), {"version": "0.9.1", "commit": COMMIT}
    tool.moved = [{"kind": "cloudrun", "service": n, "back": f"{n}-old", "region": "asia-southeast1"} for n in row.parts]
    back = kit.update(a, row, lambda _t: None)
    assert tool.calls[-1][0][3] == "upgrade"
    assert {n: ins.read(a.data)["services"][n]["version"] for n in row.parts} == dict.fromkeys(row.parts, "0.9.1")
    json.dumps(back)                                                     # it is kept in the checklist's record
    assert [(m["back"], m["to"], m["entry"]["version"]) for m in back["moved"]] == [(f"{n}-old", f"{n}-new", "0.9.0") for n in row.parts]
    kit.rollback(a, row, back, lambda _t: None)
    assert [m["service"] for m in kit.mover.moved] == list(row.parts)
    kit.mover.fail = True
    with pytest.raises(ck.ConsoleKitError, match="COULD NOT PUT BACK"):
        kit.rollback(a, row, back, lambda _t: None)


def test_a_failed_update_leaves_the_record_as_it_was(world):
    a, kit, tool = world
    row = cl.BY_ID["relay"]
    ins.record(a.data, DEP, kit.install(a, row, lambda _t: None), by="test")
    kit.mover, a.release, tool.rc = Mover(a), {"version": "0.9.1", "commit": COMMIT}, 1
    with pytest.raises(ck.ConsoleKitError):
        kit.update(a, row, lambda _t: None)
    assert ins.read(a.data)["services"]["selfhost-relay"]["version"] == "0.9.0"


def test_an_update_that_moved_but_cannot_go_back_says_so(world):
    a, kit, tool = world
    row = cl.BY_ID["relay"]
    ins.record(a.data, DEP, kit.install(a, row, lambda _t: None), by="test")
    kit.mover = Mover(a)
    assert kit.update(a, row, lambda _t: None) is None                   # nothing moved: an earlier way back still holds
    tool.moved = [{"kind": "cloudrun", "service": "selfhost-relay", "back": "", "region": "asia-southeast1"}]
    assert kit.update(a, row, lambda _t: None) == {}


def test_an_update_cut_off_before_it_was_recorded_still_knows_the_way_back(world):
    """The tool moved the traffic and the computer went to sleep. On the second try Google already says the new revision."""
    a, kit, tool = world
    row = cl.BY_ID["relay"]
    ins.record(a.data, DEP, kit.install(a, row, lambda _t: None), by="test")
    kit.mover, a.release = Mover(a), {"version": "0.9.1", "commit": COMMIT}
    kit.serving["selfhost-relay"] = "r1"
    real = kit.stream

    def cut(argv, env, line):
        real(argv, env, line)
        kit.serving["selfhost-relay"] = "selfhost-relay-new"
        raise KeyboardInterrupt
    kit.stream = cut
    with pytest.raises(KeyboardInterrupt):
        kit.update(a, row, lambda _t: None)
    kit.stream, tool.moved = real, []
    back = kit.update(a, row, lambda _t: None)
    assert [(m["back"], m["to"], m["entry"]["version"]) for m in back["moved"]] == [("r1", "selfhost-relay-new", "0.9.0")]


def test_the_session_is_told_where_people_ask_to_join_and_never_the_password(world):
    a, kit, tool = world
    kit.install(a, cl.BY_ID["toolbox-session"], lambda _t: None)
    assert tool.flag("--intake-url") == "https://intake-abc-as.a.run.app"
    assert (tool.flag("--intake-token-secret"), tool.flag("--custodian-address")) == (gcptenant.INTAKE_TOKEN, a._facts.custodian)


@pytest.mark.parametrize("told", [True, False])
def test_the_session_is_told_of_the_people_directory_only_when_the_founding_made_one(world, told):
    a, kit, tool = world
    book = "33333333-3333-4333-8333-333333333333"
    if told:
        a._facts = dataclasses.replace(a._facts, directory_book=book, directory_channel=9)
    kit.install(a, cl.BY_ID["toolbox-session"], lambda _t: None)
    argv = tool.calls[0][0]
    if told:
        assert (tool.flag("--directory-book-uuid"), tool.flag("--directory-channel")) == (book, "9")
    else:
        assert not [x for x in argv if x.startswith("--directory")]
    assert "--arm" in argv and tool.flag("--genesis") == a._facts.genesis


def test_half_a_people_directory_is_refused_before_anything_runs():
    with pytest.raises(gcptenant.RenderError, match="people directory"):
        gcptenant.Facts(**FACTS, directory_channel=9)


def test_an_update_from_before_the_approvals_queue_makes_it_once_and_keeps_the_way_back(world, monkeypatch):
    """The tool's `upgrade` makes no queue and refuses without one; its `apply` makes it, and reports no revision."""
    from arann import gcpdoctor
    a, kit, tool = world
    row = cl.BY_ID["toolbox-session"]
    ins.record(a.data, DEP, kit.install(a, row, lambda _t: None), by="test")
    kit.mover, a.release = Mover(a), {"version": "0.9.1", "commit": COMMIT}
    kit.serving.update({n: f"{n}-old" for n in row.parts})
    lacks = [["the queue chain-actions"], []]
    monkeypatch.setattr(gcpdoctor, "approve_route", lambda *x: (lacks.pop(0), []))
    monkeypatch.setattr("arann.gcpdoctor.deploy_route", lambda *x: ([], []))
    real, said = kit.stream, []

    def apply(argv, env, line):
        rc = real(argv, env, line)
        path = Path(argv[argv.index("--report") + 1])
        body = json.loads(path.read_text())
        for n, e in body["entries"].items():
            e["detail"].pop("revision")
            kit.serving[n] = f"{n}-new"
        path.write_text(json.dumps(body))
        return rc
    kit.stream = apply
    back = kit.update(a, row, said.append)
    assert tool.calls[-1][0][3] == "apply" and any("needs a queue or a job of its own" in x for x in said)
    assert [(m["back"], m["to"]) for m in back["moved"]] == [(f"{n}-old", f"{n}-new") for n in row.parts]
    kit.stream = real
    kit.update(a, row, said.append)
    assert tool.calls[-1][0][3] == "upgrade"


def test_what_goes_to_google_is_this_release_and_the_record_says_which(world, monkeypatch):
    a, kit, tool = world
    seen = []
    monkeypatch.setattr(ck.console_bridge, "check_copied", lambda root, **kw: seen.append((root, kw["refuse"])))
    made = kit.install(a, cl.BY_ID["toolbox-session"], lambda _t: None)
    assert seen == [(kit.repo, True)] and {e["detail"]["archivist_commit"] for e in made.values()} == {COMMIT}
    env = tool.calls[0][1]
    assert env["PYTHONPYCACHEPREFIX"] and not Path(env["PYTHONPYCACHEPREFIX"]).exists()      # empty, and gone after
    assert "archivist_commit" not in kit.install(a, cl.BY_ID["console"], lambda _t: None)["auth"]["detail"]

    def edited(root, **kw):
        raise ck.console_bridge.ConsoleError("files that go to Google Cloud are not as the release has them")
    monkeypatch.setattr(ck.console_bridge, "check_copied", edited)
    n = len(tool.calls)
    with pytest.raises(ck.ConsoleKitError, match="not as the release has them"):
        kit.install(a, cl.BY_ID["relay"], lambda _t: None)
    assert len(tool.calls) == n and not list((a.data / "cloud-console").glob(".report-*"))
