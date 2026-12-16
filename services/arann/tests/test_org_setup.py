"""Setup founds the organization: `arann org plan|apply` and the offer `arann begin` ends with. The namespaces are made by
the toolbox's own tool; here a small stand-in keeps the tree, and the logic under test is arann's (the HTTP hand, the
fingerprint and the yes, the offer that never makes anything without one)."""
from __future__ import annotations

import argparse
from types import SimpleNamespace

import pytest

from arann import cli, orgsetup
from arann import toolbox as tb
from test_local_admissions import DEP, Intake


class Tree:
    """A stand-in for the toolbox's namespace tools: `call(tool, params)` as the planner calls it."""

    def __init__(self):
        self.made: list = []            # paths, in the order made (by a click: the command never makes one)
        self.filed: dict = {}           # path -> params: filed for the person's console click
        self.calls: list = []

    def click_all(self):
        """The person approves every filed request in the console (parents first): the namespaces now exist."""
        for p in sorted(self.filed, key=lambda q: q.count("/")):
            self.made.append(p)
        self.filed.clear()

    def have(self):
        return [{"path": p, "channel_id": 10 + i} for i, p in enumerate(self.made)]

    def __call__(self, tool, params):
        self.calls.append((tool, dict(params)))
        if tool == "list_namespace_seats":
            return {"namespaces": self.have()}
        if tool == "file_namespace_request":
            if params["path"] in self.made:
                return {"status": "exists"}
            again = params["path"] in self.filed
            self.filed[params["path"]] = dict(params)
            return {"status": "already_filed" if again else "filed", "request_uuid": "req-" + params["path"]}
        assert tool == "create_namespace"
        path = params["path"]
        parent = path.rsplit("/", 1)[0]
        if parent and parent not in self.made:
            return {"status": "refused", "reason": f"the parent {parent} is not there"}
        if params.get("dry_run"):
            return {"status": "planned", "path": path}
        if path in self.made:
            return {"status": "refused", "reason": "exists"}
        self.made.append(path)
        return {"status": "done", "path": path, "channel_id": 10 + len(self.made)}


@pytest.fixture(autouse=True)
def _arann_home(tmp_path, monkeypatch):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "arann-home"))      # the apply lock lives here, never in the real home


@pytest.fixture
def archive(monkeypatch):
    tree = Tree()
    m = SimpleNamespace(deployment="home")
    monkeypatch.setattr(cli, "open_manifest", lambda dep: m)
    monkeypatch.setattr(cli, "_org_call", lambda mm, timeout=900.0: tree)
    return tree


def org(action, **kw):
    a = argparse.Namespace(action=action, deployment="home", template="art-foundation", root=None, json=False,
                           yes=False, expect=None, people=None, console_port=8000)
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def fingerprint(capsys):
    cli.cmd_org(org("plan", json=True))
    import json
    return json.loads(capsys.readouterr().out)["fingerprint"]


# ---- arann org plan / apply ---------------------------------------------------------------------------------------

def test_plan_shows_what_it_would_make_the_command_and_makes_nothing(archive, capsys):
    assert cli.cmd_org(org("plan")) == 0
    out = capsys.readouterr().out
    assert "organization plan: art-foundation at /home" in out and "nothing was made" in out
    assert "arann org apply home --template art-foundation --yes --expect " in out
    assert archive.made == [] and not any(t == "create_namespace" and not p.get("dry_run") for t, p in archive.calls)


def test_apply_needs_the_yes_and_the_fingerprint_it_was_given_to(archive, capsys):
    fp = fingerprint(capsys)
    for kw in ({"expect": fp}, {"yes": True}, {"yes": True, "expect": "0123456789abcdef"},
               {"yes": True, "expect": fp, "root": "Other"}, {"yes": True, "expect": fp, "template": "blank"}):
        assert cli.cmd_org(org("apply", **kw)) == 1
        assert "org:" in capsys.readouterr().err
    assert archive.made == []


def test_apply_files_the_planned_namespaces_for_the_click_and_makes_none(archive, capsys):
    """N1: `arann org apply` never makes a namespace; it files each for the person's console click."""
    fp = fingerprint(capsys)
    assert cli.cmd_org(org("apply", yes=True, expect=fp)) == 0
    out = capsys.readouterr().out
    assert "made nothing" in out and "filed for your click in the custodian console: /home, " in out
    assert archive.made == [] and len(archive.filed) == 5 and all(p.startswith("/home") for p in archive.filed)
    assert not any(t == "create_namespace" and not p.get("dry_run") for t, p in archive.calls)
    before = dict(archive.filed)
    assert cli.cmd_org(org("apply", yes=True, expect=fp)) == 0                       # the same yes, the same plan
    assert archive.filed == before and archive.made == []                            # the same five requests, none new
    archive.click_all()
    assert cli.cmd_org(org("apply", yes=True, expect=fp)) == 0                       # after the clicks: nothing to file
    assert "made nothing" in capsys.readouterr().out.splitlines()[-1] and archive.filed == {} and len(archive.made) == 5


def test_the_blank_plan_also_plans_the_default_namespaces_under_one_fingerprint(archive, capsys):
    """N1 through the command: `arann org plan --template blank` lists the root and the four defaults with their
    reserved parents; `apply` files all of them; after the clicks the parents exist and a second apply files nothing."""
    archive.made = ["/system"]                                                       # the founding made it
    assert cli.cmd_org(org("plan", template="blank", json=True)) == 0
    import json
    shown = json.loads(capsys.readouterr().out)
    ids = [s["id"][3:] for s in shown["plan"]["steps"] if s["id"].startswith("ns:")]
    assert ids == ["/home", "/kilai", "/kilai/home", "/parann", "/parann/home", "/apps", "/system/services"]
    assert cli.cmd_org(org("apply", template="blank", yes=True, expect=shown["fingerprint"])) == 0
    assert sorted(archive.filed) == sorted(ids) and archive.made == ["/system"]
    archive.click_all()
    assert {"/kilai/home", "/parann/home", "/apps", "/system/services"} <= set(archive.made)
    assert cli.cmd_org(org("apply", template="blank", yes=True, expect=shown["fingerprint"])) == 0
    assert archive.filed == {}


def test_a_template_or_root_that_cannot_be_is_a_usage_error(archive, capsys):
    assert cli.cmd_org(org("plan", template="nonesuch")) == 2
    assert cli.cmd_org(org("plan", root="system")) == 2
    assert cli.cmd_org(org("plan", deployment=None)) == 2
    assert archive.made == []


def test_templates_are_listed_without_a_deployment(capsys):
    assert cli.cmd_org(org("templates", deployment=None)) == 0
    assert {"art-foundation", "technology-company", "blank"} <= {w.split()[0] for w in capsys.readouterr().out.splitlines()}


# ---- what `arann begin` ends with: no organization root is offered (decision 2026-12-15) --------------------------------------

def test_begin_ends_by_pointing_at_the_first_user_plan_and_offers_no_organization_root(archive, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_yes", lambda prompt: pytest.fail("asked about a root"))
    monkeypatch.setattr(cli, "_org_call", lambda *a, **k: pytest.fail("read the toolbox for a root"))
    for interactive in (False, True):
        cli._org_offer(SimpleNamespace(deployment="home"), interactive=interactive, ask=lambda p: pytest.fail("asked"))
    out = capsys.readouterr().out
    assert out.count("arann first-user plan home --name") == 2 and "no organization root" in out
    assert "org plan" not in out and "--template blank" not in out and "/home" not in out
    assert archive.made == [] and archive.filed == {}


# ---- the hand: arann's `call` over the toolbox's /runs ---------------------------------------------------------------

class Runs:
    """A fake /runs: a tool's answer is looked up by name; `still` runs forever."""

    def __init__(self, answers):
        self.answers, self.posted, self.n = answers, [], 0

    def __call__(self, method, path, body=None, timeout=30.0):
        if method == "POST":
            self.posted.append((body["tool"], body["params"]))
            self.n += 1
            return 200, {"id": f"r{self.n}", "tool": body["tool"], "state": "running"}
        tool, params = self.posted[int(path.rsplit("r", 1)[1]) - 1]
        ans = self.answers[tool]
        ans = ans(params) if callable(ans) else ans
        return 200, ({"id": "x", "tool": tool, "state": "running"} if ans == "still" else {"id": "x", "tool": tool, **ans})


def test_the_namespace_tree_is_walked_level_by_level():
    rows = {None: [{"path": "/system", "channel_id": 3}, {"path": "/acme", "channel_id": 5}],
            5: [{"path": "/acme/eng", "channel_id": 6}], 3: [], 6: []}
    runs = Runs({"list_namespaces": lambda p: {"state": "done", "result": {"namespaces": rows[p.get("parent_channel")]}}})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    assert sorted(n["path"] for n in call("list_namespace_seats", {})["namespaces"]) == ["/acme", "/acme/eng", "/system"]


def test_a_namespace_act_names_itself_so_a_rerun_adopts_what_it_made():
    runs = Runs({"create_namespace": lambda p: {"state": "done", "result": {"status": "planned" if p.get("dry_run") else "done"}}})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    call("create_namespace", {"path": "/acme", "display": "Acme", "sealed": False})
    call("create_namespace", {"path": "/acme", "display": "Acme", "sealed": False, "dry_run": True})
    (_, p1), (_, p2) = runs.posted
    assert p1["request_uuid"] == p2["request_uuid"] == orgsetup.request_uuid("home", "/acme")
    assert orgsetup.request_uuid("home", "/acme") != orgsetup.request_uuid("home", "/acme/eng")
    assert orgsetup.request_uuid("home", "/acme") != orgsetup.request_uuid("other", "/acme")


def test_a_failed_or_parked_run_is_a_refusal_a_stuck_one_an_error_and_other_tools_are_not_run():
    runs = Runs({"create_namespace": {"state": "failed", "error": "nobody there to sign"}})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    assert call("create_namespace", {"path": "/a"}) == {"status": "failed", "reason": "nobody there to sign"}
    runs = Runs({"create_namespace": "still"})
    t = iter(range(0, 10000, 100))
    call = orgsetup.make_call(runs, "home", timeout=250, sleep=lambda s: None, clock=lambda: next(t))
    with pytest.raises(orgsetup.OrgError, match="still waiting"):
        call("create_namespace", {"path": "/a"})
    with pytest.raises(orgsetup.OrgError, match="does not run"):
        call("create_book", {})


# ---- the toolbox's local tool takes a dry run ------------------------------------------------------------------------

def books(tmp_path):
    calls = []

    def dispatch(name, ctx, params):
        calls.append((name, params))
        return {"status": "planned" if params.get("dry_run") else "done", "path": params["path"]}
    adm = tb.Admissions(intake=Intake([]), deployment="home", dep=DEP, custodian="5C",
                        state_dir=str(tmp_path / "toolbox"), verify=lambda *x: True)
    return tb.Books(admissions=adm, keyring_path="/k/home-keyring.json", dispatch=dispatch), calls


def test_the_local_create_namespace_passes_dry_run_through_and_defaults_to_a_real_act(tmp_path):
    b, calls = books(tmp_path)
    out = b.create_namespace(None, {"path": "/acme", "request_uuid": "r-1", "dry_run": True})
    assert out["status"] == "planned" and calls[0][1]["dry_run"] is True
    b.create_namespace(None, {"path": "/acme", "request_uuid": "r-1"})
    assert calls[1][1]["dry_run"] is False
    with pytest.raises(ValueError, match="dry_run"):
        b.create_namespace(None, {"path": "/acme", "request_uuid": "r-1", "dry_run": "yes"})
    assert len(calls) == 2


def test_a_toolbox_that_ran_a_dry_run_as_a_real_act_is_stopped_loudly():
    runs = Runs({"create_namespace": {"state": "done", "result": {"status": "done"}}})
    call = orgsetup.make_call(runs, "home", sleep=lambda s: None)
    with pytest.raises(orgsetup.OrgError, match="older than this arann"):
        call("create_namespace", {"path": "/acme", "dry_run": True})


def test_the_walk_asks_for_archived_namespaces_too_and_the_command_is_shell_safe():
    runs = Runs({"list_namespaces": {"state": "done", "result": {"namespaces": []}}})
    orgsetup.make_call(runs, "home", sleep=lambda s: None)("list_namespace_seats", {})
    assert runs.posted[0][1]["include_archived"] is True
    assert "'Acme $Co'" in orgsetup.command("home", {"template": "blank", "fingerprint": "f"}, "Acme $Co")
