"""arann upgrade (S6 U3): the plan, converge (local, App Engine, Cloud Run) with its checks and put-back, and the
two-process orchestration of code then services. gcloud, the network and the backend are fakes."""
import json
import types
from importlib import resources
from pathlib import Path

import pytest
import yaml

from arann import controller, gcpbuild, installed as ins, upgrade as up
from arann.manifest import parse

OLD, NEW = "a" * 40, "b" * 40
HERE = {"version": "0.4.0", "commit": NEW, "dirty": False, "tag": "v0.4.0",
        "pin": {"version": "0.4.0", "sources": {"archivist": {"commit": NEW}, "console": {"commit": "c" * 40}}}}


def manifest(tmp_path):
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    return parse(raw, deployment="dep", data=tmp_path / "data", tools_dir=tmp_path / "tools")


def placed(m):
    import json
    (m.data).mkdir(parents=True, exist_ok=True)
    from arann import gcpplace
    gcpplace.path(m.data).parent.mkdir(parents=True, exist_ok=True)
    gcpplace.path(m.data).write_text(json.dumps({
        "format": gcpplace.FORMAT, "deployment": "dep", "project": "proj-12345", "region": "asia-southeast1",
        "zone": "asia-southeast1-b", "to_gcp": ["object-store", "datastore", "index", "media"],
        "content_bucket": "proj-12345-dep-content", "node": "n", "index_url": "https://index-dot-proj-12345.appspot.com",
        "gcloud": "gcloud", "account": None}))


class Gcloud:
    """Answers gcloud by the words in its argv; records every call."""
    def __init__(self, **over):
        self.calls, self.over = [], over

    def __call__(self, argv):
        self.calls.append(argv)
        j = " ".join(argv)
        for k, v in self.over.items():
            if k in j:
                return v
        if "app versions describe" in j and "versionUrl" in j:
            return 0, "https://v-dot-index-dot-proj-12345.appspot.com\n"
        if "app versions describe" in j:
            return 1, "not found"
        if "artifacts docker images describe" in j:
            return 1, "not found"
        if "app versions list" in j and "traffic_split>0" in j:
            return 0, "aold\n"
        if "json(status.traffic)" in j:
            return 0, ('{"status": {"traffic": [{"revisionName": "media-00000-tagged", "percent": 0, "tag": "x"},'
                       ' {"revisionName": "media-00001-old", "percent": 100}]}}')
        if "latestCreatedRevisionName" in j:
            return 0, "media-00002-new\n"
        if "conditions[0].status" in j:
            return 0, "True\n"
        return 0, ""

    def did(self, words):
        return [c for c in self.calls if words in " ".join(c)]


class Backend:
    name = "session"

    def __init__(self):
        self.stopped = []

    def stop(self, label):
        self.stopped.append(label)


@pytest.fixture
def world(tmp_path, monkeypatch):
    m = manifest(tmp_path)
    placed(m)
    ins.record(m.data, "dep", {
        "index": {"where": "appengine", "source": "archivist", "version": "0.3.0", "commit": OLD,
                  "detail": {"project": "proj-12345", "service": "index", "version": "aold"}},
        "media": {"where": "cloudrun", "source": "archivist", "version": "0.3.0", "commit": OLD,
                  "detail": {"project": "proj-12345", "region": "asia-southeast1", "service": "media", "tree": "t-old"}},
        "processor": {"where": "local", "source": "archivist", "version": "0.3.0", "commit": OLD},
        "chain": {"where": "local", "source": "binary:metarium-node", "version": "0.3.0", "commit": OLD,
                  "digest": "1" * 64},
        "console": {"where": "appengine", "source": "console", "version": "0.3.0", "commit": "d" * 40}}, by="t")

    def fake_assemble(dest, *, deployment, settings, pusher=None):
        (Path(dest) / "index").mkdir(parents=True, exist_ok=True)
        (Path(dest) / "index" / "app.yaml").write_text("service: index\n")
        return Path(dest)
    monkeypatch.setattr(gcpbuild, "assemble", fake_assemble)
    monkeypatch.setattr(up, "tree", lambda repo, rel, commit="HEAD": "t-new-tree-id")
    monkeypatch.setattr(ins, "record_local", lambda mm, names=None: ins.record(
        mm.data, mm.deployment, {n: {"where": "local", "source": "archivist", "version": "0.4.0", "commit": NEW}
                                 for n in names}, by="arann up"))
    ups = []

    def fake_up(mm, b, **kw):
        ups.append(kw)
        return controller.UpResult(waiting=dict(getattr(fake_up, "waiting", {})))
    monkeypatch.setattr(controller, "up", fake_up)
    return m, fake_up


def conv(m, g, **kw):
    return up.Converge(m=m, here=HERE, run=g, fetch=kw.pop("fetch", lambda url: 200), backend=kw.pop("b", Backend()),
                       say=lambda s: None, sleep=lambda s: None, **kw)


def test_the_plan_lists_every_service_and_moves_nothing(world):
    m, _ = world
    latest = {**HERE["pin"], "version": "0.5.0", "_signed": False, "_signature": "unsigned", "breaking": True,
              "chain_write": False, "migrations": ["v0.5.0/01"]}
    plan = up.make_plan(m, latest=latest, here={**HERE, "pin": HERE["pin"]})
    rows = {r["name"]: r for r in plan.services}
    assert plan.code == {"from": "0.4.0", "to": "0.5.0", "moves": True, "at_release": True}
    assert rows["index"]["action"].startswith("new version --no-promote")
    assert rows["media"]["action"].startswith("new revision with no traffic")
    assert rows["processor"]["action"] == "stop, start, health-check"
    assert rows["chain"]["action"].startswith("unchanged") and rows["chain"]["to"] == "0.3.0"
    assert rows["console"]["action"].startswith("redeploy from mnem-cloud cccc")
    text = plan.render()
    assert "BREAKING" in text and "NOT verified" in text and "--apply --yes" in text
    assert ins.read(m.data)["services"]["index"]["version"] == "0.3.0"


def test_converge_moves_each_service_after_its_check(world):
    m, fake_up = world
    g = Gcloud()
    b = Backend()
    res = conv(m, g, b=b).all()
    assert set(res["converged"]) == {"processor", "index", "media"}
    assert b.stopped == ["com.mnem.arann.dep.svc.processor"] or b.stopped[0].endswith("processor")
    # App Engine: deploy without promotion, check the version's own URL, then traffic — in that order
    order = [i for i, c in enumerate(g.calls) if c[:3] == ["gcloud", "app", "deploy"]] + \
        [i for i, c in enumerate(g.calls) if "set-traffic" in c]
    assert order == sorted(order) and len(order) == 2 and "--no-promote" in g.calls[order[0]]
    # Cloud Run: an image named by the tree, a revision with no traffic, Ready, then traffic
    [deploy] = g.did("run deploy media")
    assert "--no-traffic" in deploy and deploy[deploy.index("--image") + 1].endswith(":t-new-tree-i")
    # who may call it stays as it is: with this flag gcloud takes `allUsers` off the whole service at once
    assert "--no-allow-unauthenticated" not in deploy and "--allow-unauthenticated" not in deploy
    assert g.did("--to-revisions=media-00002-new=100")
    s = ins.read(m.data)["services"]
    assert s["index"]["version"] == "0.4.0" and s["index"]["previous"]["detail"]["version"] == "aold"
    assert s["media"]["detail"]["revision"] == "media-00002-new" and s["processor"]["commit"] == NEW
    assert s["chain"]["version"] == "0.3.0"                                  # never moved here
    assert s["console"]["commit"] == "d" * 40                                # U4 moves it


def test_a_version_that_does_not_answer_gets_no_traffic_and_what_moved_goes_back(world):
    m, _ = world
    g = Gcloud()
    with pytest.raises(up.UpgradeError) as e:
        conv(m, g, fetch=lambda url: 503).all()
    assert "NO traffic" in str(e.value)
    assert not g.did("set-traffic")                                          # the index never got traffic
    assert ins.read(m.data)["services"]["index"]["detail"]["version"] == "aold"


def test_a_failed_media_revision_puts_the_index_back(world):
    m, _ = world
    g = Gcloud(**{"conditions[0].status": (0, "False\n")})
    with pytest.raises(up.UpgradeError) as e:
        conv(m, g).all()
    assert "index → aold" in str(e.value)
    assert g.did("--splits") or any("aold" in " ".join(c) for c in g.did("set-traffic"))
    assert not g.did("update-traffic media")                                 # media never got traffic
    assert ins.read(m.data)["services"]["index"]["detail"]["version"] == "aold"


def test_a_local_service_that_does_not_come_back_fails_the_converge(world):
    m, fake_up = world
    fake_up.waiting = {"processor": "health check failed"}
    with pytest.raises(up.UpgradeError) as e:
        conv(m, Gcloud()).all()
    assert "processor" in str(e.value) and "roll the code back" in str(e.value)


def test_converge_twice_moves_nothing_the_second_time(world):
    m, _ = world
    conv(m, Gcloud()).all()
    g = Gcloud(**{"app versions describe a": (0, "x")})
    import arann.upgrade as U
    # the same build: same version id, now recorded; the media tree unchanged
    res = conv(m, g).all()
    assert res["converged"] == [] and not g.did("app deploy") and not g.did("run deploy")


def test_orchestrate_code_then_converge_and_rollback_on_failure():
    calls = []

    def call(argv, results={}):
        calls.append(" ".join(argv[1:]))
        return call.rc.pop(0) if call.rc else 0
    call.rc = [0, 0]
    assert up.orchestrate("dep", code_moves=True, call=call, say=lambda s: None) == {"applied": True}
    assert "update.py --apply --yes" in calls[0] and "upgrade dep --converge --yes" in calls[1]
    calls.clear()
    call.rc = [0, 1, 0, 0]                                   # converge fails: code back, converge again
    with pytest.raises(up.UpgradeError) as e:
        up.orchestrate("dep", code_moves=True, call=call, say=lambda s: None)
    assert "back on the previous release" in str(e.value)
    assert "--rollback --yes" in calls[2] and "--converge" in calls[3]
    calls.clear()
    call.rc = [1]                                            # the code update failed: no service touched
    with pytest.raises(up.UpgradeError):
        up.orchestrate("dep", code_moves=True, call=call, say=lambda s: None)
    assert len(calls) == 1
    calls.clear()
    call.rc = [0, 0]
    assert up.orchestrate("dep", code_moves=False, rollback=True, call=call, say=lambda s: None)["rolled_back"]
    assert "--rollback" in calls[0] and "--converge" in calls[1]
    calls.clear()
    call.rc = [1]                                            # the code did not move back: no service is touched
    with pytest.raises(up.UpgradeError) as e:
        up.orchestrate("dep", code_moves=False, rollback=True, call=call, say=lambda s: None)
    assert len(calls) == 1 and "no service was touched" in str(e.value)
    calls.clear()
    call.rc = [0, 0]                                         # the code goes to exactly the planned tag
    up.orchestrate("dep", code_moves=True, to="v0.4.0", call=call, say=lambda s: None)
    assert calls[0].endswith("--apply --yes --to v0.4.0 --exit-code")


def test_a_failed_converge_never_takes_back_code_it_did_not_move():
    """Two archives, one install: the other one's update moved the code first, and that archive runs on it."""
    from arann import zipinstall as zi
    calls, rc = [], [zi.NOTHING_APPLIED, 1]

    def call(argv):
        calls.append(" ".join(argv[1:]))
        return rc.pop(0)
    with pytest.raises(up.UpgradeError, match="moved were put back. Another update had already moved the code, so the code stays"):
        up.orchestrate("dep", code_moves=True, call=call, say=lambda s: None)
    assert len(calls) == 2 and not any("--rollback" in c for c in calls)
    rc[:] = [zi.NOTHING_APPLIED, 0]
    assert up.orchestrate("dep", code_moves=True, call=call, say=lambda s: None) == {"applied": True}


def test_converge_refuses_without_yes(tmp_path, monkeypatch, capsys):
    from arann import cli
    monkeypatch.setattr(cli, "open_manifest", lambda d: manifest(tmp_path))
    monkeypatch.setattr(up, "checkout", lambda repo=None: HERE)
    assert cli.main(["upgrade", "dep", "--converge"]) == 1
    assert "--yes" in capsys.readouterr().err


def test_converge_moves_the_console_to_the_pinned_commit_and_puts_it_back_on_a_later_failure(world, monkeypatch):
    m, fake_up = world
    seen = []

    def console(entries, pin, force=False):
        seen.append((pin["sources"]["console"]["commit"], force))
        return sorted(entries)
    res = conv(m, Gcloud(), console=console).all()
    assert "console" in res["converged"] and seen == [("c" * 40, False)]
    # a failure after the console moved (here: a later step) puts the console back on its old commit
    seen.clear()

    class Boom(up.Converge):
        def all(self):
            self.moved.append({"kind": "console", "entries": {"console": {"commit": "d" * 40}}})
            return self.put_back()
    back = Boom(m=m, here=HERE, run=Gcloud(), fetch=lambda u: 200, backend=Backend(), say=lambda s: None,
                sleep=lambda s: None, console=console).all()
    assert seen == [("d" * 40, True)] and back == ["console → dddddddddddd"]


def local_media(m):
    """The media server on this machine, a binary the release may rebuild."""
    ins.record(m.data, "dep", {"media": {"where": "local", "source": "binary:mnem-media-server", "version": "0.3.0",
                                         "commit": OLD, "digest": "1" * 64}}, by="t")


def _named(source, sha="2" * 64):
    """A pin that names a build of `source` for this machine."""
    from arann.manifest import host_platform
    return {**HERE["pin"], "repo": "o/r", "sources": {**HERE["pin"]["sources"], source: {
        "platforms": {host_platform(): {"asset": "x", "sha256": sha}}}}}


@pytest.mark.parametrize("install", [None, "zip"])
def test_an_update_never_swaps_the_chains_node_by_any_route(world, install):
    """The node is the chain's own step, with its own yes: not in the plan, not in converge, not automatically."""
    from arann import feed
    m, _ = world
    pin = {**_named("binary:metarium-node"), "version": "0.5.0", "_signed": True, "_signature": "s", "_tag": "v0.5.0"}
    here = {**HERE, "pin": pin, **({"install": install} if install else {})}
    for plan in (up.make_plan(m, latest=pin, here=here), up.make_plan(m, latest=None, here=here)):
        row = {r["name"]: r for r in plan.services}["chain"]
        assert "never moves the chain's node" in row["action"] and row["to"] == row["from"] and "chain" not in plan.behind()
        up.refuse_zip(plan, here)                                     # nothing to refuse either
    c = conv(m, Gcloud(), download=lambda *a: pytest.fail("the node is never downloaded"))
    c.here = here
    assert c.binaries(ins.read(m.data)["services"]) == [] and c.moved == [] and c.backend.stopped == []
    assert not {r["name"]: r for r in feed.service_rows(ins.read(m.data), pin)}["chain"]["behind"]


def _new_media(**source):
    pin = {**_named("binary:mnem-media-server"), "version": "0.5.0", "_signed": True, "_signature": "s", "_tag": "v0.5.0"}
    pin["sources"]["binary:mnem-media-server"].update(source)
    return pin


def _auto(plan):
    return up.auto_allowed({"available": True, "code_moves": True, "install": "zip", "latest": "0.5.0", "services": plan.services,
                            "needs_program": plan.needs, "release": {"signed": True, "tag": "v0.5.0"}})


def test_a_program_a_download_cannot_fetch_is_kept_and_named_and_the_rest_is_updated(world):
    from arann import feed
    m, _ = world
    local_media(m)
    pin, here = _new_media(), {**HERE, "install": "zip"}
    plan = up.make_plan(m, latest=pin, here=here)
    row = {r["name"]: r for r in plan.services}["media"]
    assert row["action"] == "unchanged (kept on the program it runs)" and row["to"] == row["from"] == "0.3.0"
    assert plan.kept() == ["media"] == plan.as_json()["kept_programs"] and "media" not in plan.behind() and "index" in plan.behind()
    assert "media is kept on the program it runs" in plan.render()
    up.refuse_zip(plan, here)
    assert _auto(plan)[0]
    c = conv(m, Gcloud(), download=lambda *a: pytest.fail("a download fetches nothing"))
    c.here = {**here, "pin": pin}
    res = c.all()
    assert res["kept_programs"] == ["media"] and "media" not in res["converged"] and "index" in res["converged"]
    after = up.make_plan(m, latest=None, here={**here, "pin": pin})                # nor is it behind once the rest is there
    assert after.kept() == ["media"] and "media" not in after.behind()
    assert feed.service_rows(ins.read(m.data), pin)                                # (feed.check: test_feed.py)
    # a clone fetches it, as before
    assert "media" in up.make_plan(m, latest=pin, here=HERE).behind()


def test_a_release_that_requires_its_new_program_is_refused_in_a_download_and_only_there(world):
    m, _ = world
    local_media(m)
    pin, here = _new_media(required=True), {**HERE, "install": "zip"}
    plan = up.make_plan(m, latest=pin, here=here)
    assert "0.5.0 runs only with the new program that comes with it (mnem-media-server)" in plan.needs and "--apply refuses" in \
        plan.render()
    with pytest.raises(up.UpgradeError, match="cannot fetch a program. Nothing was changed.*git checkout"):
        up.refuse_zip(plan, here)
    up.refuse_zip(plan, here, rollback=True)                          # going back never needs one
    up.refuse_zip(up.make_plan(m, latest=pin, here=HERE), HERE)       # a clone can fetch it
    ok, why = _auto(plan)
    assert not ok and "cannot fetch a program" in why
    # the chain's node, marked by mistake: still the chain's own step, and never a reason to stop
    node = {**_named("binary:metarium-node"), "version": "0.5.0", "_signed": True, "_signature": "s", "_tag": "v0.5.0"}
    node["sources"]["binary:metarium-node"]["required"] = True
    plan = up.make_plan(m, latest=node, here=here)
    assert plan.needs is None and plan.kept() == [] and "chain" not in plan.behind()


def test_a_required_program_stops_the_services_too_when_the_code_is_here_already(world):
    """A copy of the release unzipped by hand: the services may not move to code that cannot run with the program here."""
    m, _ = world
    local_media(m)
    pin = {**_new_media(required=True), "version": HERE["version"]}
    here = {**HERE, "install": "zip", "pin": pin}
    plan = up.make_plan(m, latest=None, here=here)
    assert not plan.code["moves"] and plan.needs
    ins.record(m.data, "dep", {"media": {"where": "local", "source": "binary:mnem-media-server", "version": "0.3.0",
                                         "commit": OLD, "digest": "2" * 64}}, by="t")          # it runs that build
    assert up.make_plan(m, latest=None, here=here).needs is None


def test_a_required_program_this_archive_does_not_run_stops_nothing_when_the_code_is_here(world):
    m, _ = world
    local_media(m)
    pin = {**_new_media(), "version": HERE["version"]}
    pin["sources"]["binary:another-program"] = {**pin["sources"]["binary:mnem-media-server"], "required": True}
    plan = up.make_plan(m, latest=None, here={**HERE, "install": "zip", "pin": pin})
    assert plan.kept() == ["media"] and plan.needs is None


def test_the_plan_and_the_checks_count_what_is_built_from_the_archivist(world):
    """The same console commit in both releases: the session still moves, the console does not."""
    from arann import feed
    m, _ = world
    want = HERE["pin"]["sources"]["console"]["commit"]
    e = {"where": "cloudrun", "source": "console", "version": "0.3.0", "commit": want}
    ins.record(m.data, "dep", {"custodian-session": e, "console": e}, by="t")
    pin = {**HERE["pin"], "version": "0.5.0", "commit": "f" * 40, "_signed": True, "_signature": "s", "_tag": "v0.5.0"}
    pin["sources"] = {**pin["sources"], "archivist": {"commit": "f" * 40}}

    def moved(plan):
        return [n for n in ("console", "custodian-session") if n in plan.behind()]
    plan = up.make_plan(m, latest=None, here=HERE)
    assert moved(plan) == ["custodian-session"]
    row = {r["name"]: r for r in plan.services}["custodian-session"]
    assert row["action"].endswith("built with the new Archivist's services") and row["to"] == "0.4.0"
    ins.record(m.data, "dep", {"custodian-session": {**e, "version": "0.4.0", "detail": {"archivist_commit": NEW}}}, by="t")
    assert moved(up.make_plan(m, latest=None, here=HERE)) == []
    assert moved(up.make_plan(m, latest=pin, here=HERE)) == ["custodian-session"]
    for rows in (feed.service_rows(ins.read(m.data), pin), ins.compare(ins.read(m.data), pin)):
        behind = {r["name"]: r["behind"] for r in rows}
        assert behind["custodian-session"] and not behind["console"]
    for rows in (feed.service_rows(ins.read(m.data), HERE["pin"]), ins.compare(ins.read(m.data), HERE["pin"])):
        assert not {r["name"]: r["behind"] for r in rows}["custodian-session"]


def test_putting_the_console_back_asks_once_for_each_commit_its_parts_ran(world):
    m, _ = world
    asked = []
    c = conv(m, Gcloud(), console=lambda es, pin, force=False: asked.append((sorted(es), pin["sources"]["console"]["commit"], force)))
    c.moved = [{"kind": "console", "entries": {"console": {"commit": "d" * 40}, "selfhost-relay": {"commit": "e" * 40}}}]
    assert c.put_back() == ["console → " + "d" * 12, "console → " + "e" * 12]
    assert asked == [(["console"], "d" * 40, True), (["selfhost-relay"], "e" * 40, True)]


@pytest.fixture
def downloaded(world, monkeypatch):
    """`arann upgrade dep …` in a downloaded copy at this version, with services behind; what it started is in the list."""
    from arann import cli, gcppause
    from arann import zipinstall as zi
    m, _ = world
    local_media(m)
    here, started = {**HERE, "install": "zip", "pin": {**_new_media(), "version": HERE["version"]}}, []
    monkeypatch.setattr(cli, "open_manifest", lambda d: m)
    monkeypatch.setattr(gcppause, "state", lambda data: None)
    monkeypatch.setattr(up, "checkout", lambda repo=None: here)
    monkeypatch.setattr(up, "feed_check", lambda *a, **k: {})
    monkeypatch.setattr(up, "system_view", lambda *a, **k: None)
    monkeypatch.setattr(up, "zip_latest", lambda *a: {**here["pin"], "_signed": True, "_signature": "s", "_tag": HERE["tag"]})
    monkeypatch.setattr(up, "refresh", lambda m: None)
    monkeypatch.setattr(up, "orchestrate", lambda d, **k: started.append(k) or {"applied": True, "rolled_back": True})
    monkeypatch.setattr(zi, "edited", lambda *a: [])
    return m, here, started


def test_edited_files_are_never_deployed_as_the_release(downloaded, monkeypatch, capsys):
    from arann import cli
    from arann import zipinstall as zi
    m, here, started = downloaded
    monkeypatch.setattr(zi, "edited", lambda *a: ["services/index/index/app.py"])
    assert "they are in no release, so --apply refuses" in " ".join(up.plan_for(m, here).notes)
    assert cli.main(["upgrade", "dep", "--apply", "--yes", "--allow-unverified"]) == 1 and started == []
    assert "(services/index/index/app.py), so the services would run code that is in no release. Nothing moved" in \
        capsys.readouterr().err
    assert cli.main(["upgrade", "dep", "--rollback", "--yes"]) == 0 and len(started) == 1       # going back must still work
    # an update to a newer version leaves this one, with the edits, beside it: nothing of them is deployed
    newer = {**here["pin"], "version": "0.9.0", "_signed": True, "_signature": "s", "_tag": "v0.9.0"}
    monkeypatch.setattr(up, "zip_latest", lambda *a: newer)
    assert "This one is kept beside it, with them" in " ".join(up.plan_for(m, here).notes)
    assert cli.main(["upgrade", "dep", "--apply", "--yes", "--allow-unverified"]) == 0 and len(started) == 2


def test_the_final_result_names_the_program_that_was_kept(downloaded, capsys):
    from arann import cli
    _m, _here, started = downloaded
    assert cli.main(["upgrade", "dep", "--apply", "--yes", "--allow-unverified"]) == 0 and len(started) == 1
    assert "upgraded; media kept on the program it runs" in capsys.readouterr().out
    assert cli.main(["upgrade", "dep", "--apply", "--yes", "--allow-unverified", "--json"]) == 0
    assert '"kept_programs": ["media"]' in capsys.readouterr().out


def test_a_copy_whose_files_cannot_be_compared_says_so(downloaded, monkeypatch):
    from arann import zipinstall as zi
    m, here, _started = downloaded
    monkeypatch.setattr(zi, "edited", lambda *a: None)
    plan = up.plan_for(m, here)
    assert "this copy was unzipped by hand, so changes to its files cannot be seen" in plan.notes and plan.edited == []


def test_a_download_does_not_file_a_release_into_a_code_book(world):
    plan = up.Plan("dep", {"from": "0.4.0", "to": "0.5.0", "moves": True}, None, services=[
        {"name": "index", "action": "file the release", "files_into": "/system/services/index/code"}])
    with pytest.raises(up.UpgradeError, match="index is kept in its own code book"):
        up.refuse_zip(plan, {**HERE, "install": "zip"})
    up.refuse_zip(plan, HERE)


def test_a_local_binary_the_release_rebuilt_is_downloaded_checked_swapped_and_put_back(world, monkeypatch, tmp_path):
    import hashlib
    from arann.manifest import host_platform, tool_bin
    m, fake_up = world
    local_media(m)
    tool = m.toolchain["mnem-media-server"]
    cur = tool_bin(m.tools_dir, tool, host_platform())
    cur.parent.mkdir(parents=True, exist_ok=True)
    cur.write_bytes(b"old-media")
    new = b"new-media"
    sha = hashlib.sha256(new).hexdigest()
    pin = {**HERE["pin"], "repo": "o/r", "sources": {**HERE["pin"]["sources"], "binary:mnem-media-server": {
        "platforms": {host_platform(): {"asset": "mnem-media-server-0.4.0-x", "sha256": sha}}}}}
    here = {**HERE, "pin": pin}
    got = []

    def dl(repo, tag, asset, d):
        got.append((repo, tag, asset))
        (d / asset).write_bytes(new)
        return d / asset
    plan = up.make_plan(m, latest=None, here=here)
    assert {r["name"]: r for r in plan.services}["media"]["action"].startswith("swap the binary")
    c = up.Converge(m=m, here=here, run=Gcloud(), fetch=lambda u: 200, backend=Backend(), say=lambda s: None,
                    sleep=lambda s: None, download=dl)
    monkeypatch.setattr(ins, "record_local", lambda mm, names=None: None)
    assert c.binaries(ins.read(m.data)["services"]) == ["media"]
    assert got == [("o/r", "v0.4.0", "mnem-media-server-0.4.0-x")] and cur.read_bytes() == new
    assert c.put_back() == ["media → its previous binary"] and cur.read_bytes() == b"old-media"


def test_a_download_with_the_wrong_digest_swaps_nothing(world):
    from arann.manifest import host_platform, tool_bin
    m, _ = world
    local_media(m)
    cur = tool_bin(m.tools_dir, m.toolchain["mnem-media-server"], host_platform())
    cur.parent.mkdir(parents=True, exist_ok=True)
    cur.write_bytes(b"old-media")
    pin = {**HERE["pin"], "repo": "o/r", "sources": {"binary:mnem-media-server": {
        "platforms": {host_platform(): {"asset": "a", "sha256": "0" * 64}}}}}
    def evil(repo, tag, asset, d):
        (d / asset).write_bytes(b"evil")
        return d / asset
    c = up.Converge(m=m, here={**HERE, "pin": pin}, run=Gcloud(), fetch=lambda u: 200, backend=Backend(),
                    say=lambda s: None, download=evil)
    with pytest.raises(up.UpgradeError) as e:
        c.binaries(ins.read(m.data)["services"])
    assert "nothing was swapped" in str(e.value) and cur.read_bytes() == b"old-media"


def test_a_tar_gz_asset_is_unpacked_and_its_binary_checked(world, monkeypatch):
    import hashlib
    import io
    import tarfile
    from arann.manifest import host_platform, tool_bin
    m, _ = world
    local_media(m)
    cur = tool_bin(m.tools_dir, m.toolchain["mnem-media-server"], host_platform())
    cur.parent.mkdir(parents=True, exist_ok=True)
    cur.write_bytes(b"old-media")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        info = tarfile.TarInfo("dir/mnem-media-server")
        info.size = 9
        t.addfile(info, io.BytesIO(b"new-media"))
    tgz = buf.getvalue()

    def dl(repo, tag, asset, d):
        (d / asset).write_bytes(tgz)
        return d / asset
    monkeypatch.setattr(ins, "record_local", lambda mm, names=None: None)

    def converge(bin_sha):
        pin = {**HERE["pin"], "repo": "o/r", "sources": {"binary:mnem-media-server": {"platforms": {host_platform(): {
            "asset": "mnem-media-server-0.4.0-x.tar.gz", "sha256": hashlib.sha256(tgz).hexdigest(),
            "bin_sha256": bin_sha}}}}}
        return up.Converge(m=m, here={**HERE, "pin": pin}, run=Gcloud(), fetch=lambda u: 200, backend=Backend(),
                           say=lambda s: None, sleep=lambda s: None, download=dl)
    with pytest.raises(up.UpgradeError) as e:                 # the asset is right but the binary inside is not
        converge("0" * 64).binaries(ins.read(m.data)["services"])
    assert "nothing was swapped" in str(e.value) and cur.read_bytes() == b"old-media"
    assert converge(hashlib.sha256(b"new-media").hexdigest()).binaries(ins.read(m.data)["services"]) == ["media"]
    assert cur.read_bytes() == b"new-media"

def test_a_local_service_is_recorded_unknown_before_it_stops(world):
    """A converge that dies between stop and start leaves the service marked as on no code, so the next converge
    (the rollback's) starts it again rather than taking it as already there."""
    m, fake_up = world
    fake_up.waiting = {"processor": "health check failed"}
    with pytest.raises(up.UpgradeError):
        conv(m, Gcloud()).all()
    e = ins.read(m.data)["services"]["processor"]
    assert e["version"] == "unknown" and "commit" not in e
    fake_up.waiting = {}
    res = conv(m, Gcloud()).all()
    assert "processor" in res["converged"]


def test_the_way_back_is_the_version_app_engine_serves_not_the_record(world):
    m, _ = world
    g = Gcloud(**{"traffic_split>0": (0, "alive\n"), "conditions[0].status": (0, "False\n")})
    with pytest.raises(up.UpgradeError) as e:
        conv(m, g).all()
    assert "index → alive" in str(e.value)


def test_the_media_way_back_is_the_revision_with_the_most_traffic():
    assert up.serving_revision('{"status": {"traffic": [{"revisionName": "a", "percent": 10}, '
                               '{"revisionName": "b", "percent": 90}]}}') == "b"
    assert up.serving_revision("not json") is None and up.serving_revision('{"status": {}}') is None


def test_datastore_indexes_are_created_before_a_new_index_version(world, tmp_path):
    m, _ = world
    repo = tmp_path / "repo"
    (repo / "services/index/deploy").mkdir(parents=True)
    (repo / "services/index/deploy/index.yaml").write_text("indexes: []\n")
    g = Gcloud()
    conv(m, g, repo=repo).all()
    idx = [i for i, c in enumerate(g.calls) if c[:4] == ["gcloud", "datastore", "indexes", "create"]]
    dep = [i for i, c in enumerate(g.calls) if c[:3] == ["gcloud", "app", "deploy"]]
    assert idx and dep and idx[0] < dep[0]


def test_an_index_the_placement_does_not_place_is_refused_before_any_traffic(world, monkeypatch):
    m, _ = world
    monkeypatch.setattr(ins, "gcp_entries", lambda placement, **kw: {})
    g = Gcloud()
    with pytest.raises(up.UpgradeError) as e:
        conv(m, g).all()
    assert "placement record" in str(e.value) and not g.did("set-traffic") and not g.did("update-traffic")


def test_the_plan_flags_every_release_in_between():
    latest = {"version": "0.5.0", "_signed": True, "_tag": "v0.5.0", "breaking": False, "chain_write": False}
    between = [
        {"tag": "v0.4.0", "version": "0.4.0", "signed": True, "signature": "ok",
         "pin": {"breaking": True, "migrations": ["01-a"]}},
        {"tag": "v0.5.0", "version": "0.5.0", "signed": False, "signature": "no suite pin in this tag", "pin": None}]
    r = up.release_flags(latest, between)
    assert r["breaking"] and r["migrations"] == ["01-a"] and not r["signed"] and "0.5.0: no suite pin" in r["signature"]
    assert r["tag"] == "v0.5.0" and r["releases"] == ["0.4.0", "0.5.0"]


def test_converge_refuses_when_not_started_by_apply(tmp_path, monkeypatch, capsys):
    from arann import cli
    monkeypatch.setattr(cli, "open_manifest", lambda d: manifest(tmp_path))
    monkeypatch.setattr(up, "checkout", lambda repo=None: HERE)
    monkeypatch.delenv(up.CONVERGE_MARK, raising=False)
    assert cli.main(["upgrade", "dep", "--converge", "--yes"]) == 1
    monkeypatch.setenv(up.CONVERGE_MARK, "1")
    monkeypatch.setattr(up, "checkout", lambda repo=None: {**HERE, "dirty": True})
    assert cli.main(["upgrade", "dep", "--converge", "--yes"]) == 1
    assert "uncommitted" in capsys.readouterr().err


def test_apply_refuses_an_unverified_release_without_the_flag(tmp_path, monkeypatch, capsys):
    from arann import cli
    monkeypatch.setattr(cli, "open_manifest", lambda d: manifest(tmp_path))
    monkeypatch.setattr(up, "checkout", lambda repo=None: {**HERE, "version": "0.3.0"})
    monkeypatch.setattr(ins, "latest_pin", lambda repo=None: {"version": "0.4.0", "_signed": False,
                                                              "_signature": "no pinned key", "_tag": "v0.4.0"})
    monkeypatch.setattr(up, "releases_since", lambda v, repo=None: [])
    ran = []
    monkeypatch.setattr(up, "orchestrate", lambda *a, **k: ran.append(k) or {"applied": True})
    assert cli.main(["upgrade", "dep", "--apply", "--yes"]) == 1
    assert "not verified" in capsys.readouterr().err and not ran
    assert cli.main(["upgrade", "dep", "--apply", "--yes", "--allow-unverified"]) == 0
    assert ran[0]["to"] == "v0.4.0"


def test_a_failed_traffic_call_puts_back_the_record_as_it_was(world):
    m, _ = world
    before = ins.read(m.data)["services"]["index"]
    g = Gcloud(**{"set-traffic": (1, "boom")})
    with pytest.raises(up.UpgradeError):
        conv(m, g).all()
    after = ins.read(m.data)["services"]["index"]
    assert after["version"] == before["version"] and after["detail"]["version"] == "aold"


def test_no_way_back_means_nothing_is_deployed(world):
    m, _ = world
    g = Gcloud(**{"traffic_split>0": (0, "")})
    with pytest.raises(up.UpgradeError) as e:
        conv(m, g).all()
    assert "no way back" in str(e.value) and not g.did("app deploy") and not g.did("set-traffic")
    g = Gcloud(**{"json(status.traffic)": (0, "{}")})
    with pytest.raises(up.UpgradeError) as e:
        conv(m, g).all()
    assert "no way back" in str(e.value) and not g.did("run deploy") and not g.did("update-traffic media")


def test_putting_a_binary_back_stops_the_service_before_touching_the_file(world, monkeypatch, tmp_path):
    from arann.manifest import host_platform, tool_bin
    m, _ = world
    cur = tool_bin(m.tools_dir, m.toolchain["metarium-node"], host_platform())
    cur.parent.mkdir(parents=True, exist_ok=True)
    cur.write_bytes(b"new-node")
    keep = cur.with_name(cur.name + ".previous")
    keep.write_bytes(b"old-node")
    seen = []

    class B(Backend):
        def stop(self, label):
            seen.append(cur.read_bytes())                   # what was on disk when the service stopped
    monkeypatch.setattr(ins, "record_local", lambda mm, names=None: None)
    c = up.Converge(m=m, here=HERE, run=Gcloud(), fetch=lambda u: 200, backend=B(), say=lambda s: None,
                    sleep=lambda s: None)
    c.moved.append({"kind": "binary", "service": "chain", "bin": str(cur), "keep": str(keep),
                    "tool_dir": str(cur.parent)})
    assert c.put_back() == ["chain → its previous binary"]
    assert seen == [b"new-node"] and cur.read_bytes() == b"old-node"

def test_a_console_run_on_this_machine_is_never_sent_to_deploy_py(world, monkeypatch):
    m, _ = world
    monkeypatch.setattr(up, "local_console", lambda: None)   # as before arann.console existed (S4b)
    ins.record(m.data, "dep", {"console": {"where": "local", "source": "console", "version": "0.3.0",
                                           "commit": "d" * 40}}, by="t")
    called = []

    def console(entries, pin, force=False):
        called.append(entries)
        return []
    console.preflight = lambda entries, pin: called.append(("preflight", entries))
    conv(m, Gcloud(), console=console).all()
    assert called == []
    row = {r["name"]: r for r in up.make_plan(m, latest=None, here=HERE).services}["console"]
    assert row["action"].startswith("not moved by upgrade yet") and row["to"] == "0.3.0"


class LocalConsole:
    """Stands in for arann.console (S4b): records each converge; `why` makes the preflight refuse."""
    def __init__(self, why=None, fail=False):
        self.why, self.fail, self.calls = why, fail, []

    def source_checkout(self, m):
        return Path("/src/mnem-cloud")

    def can_converge(self, m, commit, checkout):
        self.calls.append(("can", commit))
        return self.why

    def converge(self, m, commit, *, checkout=None, say=print, backend=None, by="arann console"):
        self.calls.append(("converge", commit, str(checkout)))
        assert by == "arann upgrade"
        if self.fail:
            raise RuntimeError(self.fail if isinstance(self.fail, str) else "console did not come back")
        return {}


def _local_console_world(m):
    ins.record(m.data, "dep", {"console": {"where": "local", "source": "console", "version": "0.3.0",
                                           "commit": "d" * 40}}, by="arann console")


def test_a_local_console_moves_to_the_pinned_commit_after_its_preflight(world):
    m, _ = world
    _local_console_world(m)
    lc = LocalConsole()
    res = conv(m, Gcloud(), local_console=lc).all()
    assert lc.calls == [("can", "c" * 40), ("converge", "c" * 40, "/src/mnem-cloud")]
    assert "console" in res["converged"]


def test_a_local_console_that_cannot_move_stops_everything_before_it_starts(world):
    m, _ = world
    _local_console_world(m)
    g = Gcloud()
    lc = LocalConsole(why="mnem-cloud cccc is older than the local console")
    with pytest.raises(up.UpgradeError) as e:
        conv(m, g, local_console=lc).all()
    assert "nothing had moved" in str(e.value) and g.calls == [] and lc.calls == [("can", "c" * 40)]


def test_a_failed_local_console_puts_back_the_rest_and_is_not_converged_twice(world):
    """arann.console's converge puts its own build back (or moved nothing): arann never calls it again to put back."""
    m, _ = world
    _local_console_world(m)
    lc = LocalConsole(fail=True)
    with pytest.raises(up.UpgradeError) as e:
        conv(m, Gcloud(), local_console=lc).all()
    assert [c[0] for c in lc.calls] == ["can", "converge"] and "index → aold" in str(e.value)


def test_a_console_left_in_installed_json_after_an_uninstall_blocks_nothing(world):
    m, _ = world
    _local_console_world(m)
    lc = LocalConsole(why="the custodian console is not installed here")
    lc.installed = lambda data: None
    res = conv(m, Gcloud(), local_console=lc).all()
    assert lc.calls == [] and "console" not in res["converged"] and "index" in res["converged"]


def test_the_flags_ignore_services_an_upgrade_never_re_records(world, monkeypatch):
    """A binary or a console stays recorded at the release it was first seen under: it must not drag every later
    plan's flags back to that release."""
    m, _ = world
    ins.record(m.data, "dep", {"chain": {"where": "local", "source": "binary:metarium-node", "version": "0.1.0",
                                         "commit": OLD, "digest": "1" * 64}}, by="t")
    assert up.oldest_installed(m, "0.4.0") == "0.3.0"                 # the archivist services' 0.3.0, not 0.1.0


def test_a_console_whose_put_back_failed_too_is_said_plainly(world):
    m, _ = world
    _local_console_world(m)
    lc = LocalConsole(fail="restart failed; putting the previous console build back failed too")
    with pytest.raises(up.UpgradeError) as e:
        conv(m, Gcloud(), local_console=lc).all()
    assert "CONSOLE STATE UNKNOWN" in str(e.value)


def test_no_source_checkout_moves_the_rest_and_leaves_the_console_as_the_plan_says(world):
    m, _ = world
    _local_console_world(m)
    lc = LocalConsole()
    lc.source_checkout = lambda mm: None
    res = conv(m, Gcloud(), local_console=lc).all()
    assert lc.calls == [] and "index" in res["converged"] and "console" not in res["converged"]


def test_with_arann_console_here_but_not_installed_the_console_is_left_alone(world):
    m, _ = world
    ins.record(m.data, "dep", {"console": {"where": "local", "source": "console", "version": "0.3.0",
                                           "commit": "d" * 40}}, by="t")
    row = {r["name"]: r for r in up.make_plan(m, latest=None, here=HERE).services}["console"]
    assert row["action"] == "unchanged (the console is not installed here)"


def test_the_plan_says_a_console_of_the_same_commit_is_rebuilt_when_the_code_moves(world, monkeypatch):
    """The plan runs on the old checkout (the old archivist's fingerprint); the converge rebuilds on the new one."""
    m, _ = world
    calls = []
    lc = types.SimpleNamespace(installed=lambda data: {"commit": "c" * 40}, source_checkout=lambda m: Path("/src"),
                               archivist_fingerprint=lambda: calls.append(1) or "f" * 16)
    monkeypatch.setattr(up, "local_console", lambda: lc)
    entry = {"where": "local", "source": "console", "version": "0.4.0", "commit": "c" * 40,
             "detail": {"archivist": "f" * 16}}
    ins.record(m.data, "dep", {n: entry for n in ("console", "console-auth", "console-hand", "console-session")},
               by="t")
    latest = {**HERE["pin"], "version": "0.5.0", "_signed": False, "_signature": "unsigned", "breaking": False,
              "chain_write": False, "migrations": []}
    rows = {r["name"]: r for r in up.make_plan(m, latest=latest, here=HERE).services}
    assert rows["console"]["action"].startswith("rebuild mnem-cloud cccccccccccc") and up.moves(rows["console"]["action"])
    assert calls == [1]                                                     # one fingerprint for the four rows
    rows = {r["name"]: r for r in up.make_plan(m, latest=None, here=HERE).services}   # the code stays: nothing to do
    assert rows["console"]["action"] == "unchanged"


class LockingConsole(LocalConsole):
    """A console with arann.console's lock: upgrade holds it for the whole converge and tells converge so."""
    def __init__(self, busy=None, **kw):
        super().__init__(**kw)
        self.busy, self.held = busy, False

    def console_lock(self, data, *, wait=False, say=None):
        import contextlib
        if self.busy is not None:
            raise self.busy

        @contextlib.contextmanager
        def cm():
            self.held = True
            self.calls.append(("lock", wait))
            try:
                yield
            finally:                                 # as the real lock: released on every way out
                self.held = False
                self.calls.append(("unlock",))
        return cm()

    def converge(self, m, commit, *, lock_held=False, **kw):
        assert lock_held and self.held
        return super().converge(m, commit, **kw)


def test_upgrade_holds_the_console_lock_for_the_whole_converge(world):
    m, _ = world
    _local_console_world(m)
    lc = LockingConsole()
    conv(m, Gcloud(), local_console=lc).all()
    assert [c[0] for c in lc.calls] == ["can", "lock", "converge", "unlock"] and lc.calls[1][1] == 300.0


def test_a_busy_console_refuses_before_anything_moves(world):
    from arann.console import ConsoleError
    m, _ = world
    _local_console_world(m)
    g = Gcloud()
    lc = LockingConsole(busy=ConsoleError("another console change … (waited 300s)"))
    with pytest.raises(up.UpgradeError, match="busy.*nothing had moved"):
        conv(m, g, local_console=lc).all()
    assert g.calls == [] and json.loads(up._journal(m.data).read_text())["state"] == "refused"


def test_the_console_lock_is_released_when_the_converge_fails_and_puts_back(world):
    m, _ = world
    _local_console_world(m)
    lc = LockingConsole(fail=True)
    with pytest.raises(up.UpgradeError):
        conv(m, Gcloud(), local_console=lc).all()
    assert lc.calls[-1] == ("unlock",) and not lc.held
    assert json.loads(up._journal(m.data).read_text())["state"] == "failed"


def test_ctrl_c_while_the_upgrade_waits_for_the_console_is_refused_and_re_raised(world):
    m, _ = world
    _local_console_world(m)
    g = Gcloud()
    with pytest.raises(KeyboardInterrupt):
        conv(m, g, local_console=LockingConsole(busy=KeyboardInterrupt())).all()
    assert g.calls == [] and json.loads(up._journal(m.data).read_text())["state"] == "refused"
