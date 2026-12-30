"""ops/_service_prints.py: a release offers an update only for the services it changed."""
import ast
import hashlib
import json
import re

import pytest

from arann import checklist as cl, checklistrun as cr, console_bridge, feed, gcpapply as ga, gcptenant, installed as ins, nodewatcher, upgrade as up
from arann.manifest import REPO_ROOT
from checklist_world import DEP
from test_checklistrun import running, w  # noqa: F401  (fixtures)

P = ins.prints_tool()


def files_of(*extra):
    """A made-up release: one file for each part every service is made from."""
    out = {}
    for of in P.MADE_FROM.values():
        for f in of:
            out[f + "code.py" if f.endswith("/") else f] = "1"
    return {**out, **dict(extra)}


@pytest.mark.parametrize("path,changed", [
    ("services/index/code.py", {"index", "processor", "watcher", "selfhost-relay", "selfhost-toolbox", "custodian-session"}),
    ("services/intake/new.py", {"intake", "selfhost-relay", "selfhost-toolbox", "custodian-session"}),
    ("services/_wheels/code.py", set(P.MADE_FROM) - {"media", "auth", "console", "selfhost-keeper"}),
    ("vendor/mnem-media-server/code.py", {"media"}),
    ("services/_cloudkit/code.py", {"selfhost-relay", "selfhost-toolbox", "custodian-session", "auth", "console", "selfhost-keeper"}),
    ("services/arann/arann/tenantrun.py", {"intake", "processor", "watcher"}),
    ("services/arann/arann/custody.py", set(P.MADE_FROM) - {"index", "media"}),
    ("services/arann/arann/gcprender.py", set(P.MADE_FROM)),
    ("services/physical/physical/console/front.py", set()),            # the Archivist's own page
    ("services/arann/arann/checklist.py", set()), ("services/index/tests/test_a.py", set()),
    ("services/index/README.md", set()), ("services/_cloudkit/KIT.json", set())])
def test_a_changed_file_changes_only_the_services_made_from_it(path, changed):
    was, now = P.of_files(files_of()), P.of_files(files_of((path, "2")))
    assert set(was) == set(P.MADE_FROM)
    assert {s for s in now if now[s] != was[s]} == changed


def test_a_service_with_a_part_missing_has_no_fingerprint_and_unknown_is_never_the_same():
    files = {k: v for k, v in files_of().items() if not k.startswith("vendor/")}
    assert "media" not in P.of_files(files)
    assert not P.same({"detail": {}}, {"index": "x"}, "index") and not P.same({"detail": {"print": "x"}}, {}, "index")
    assert not P.same({"detail": {"print": "x"}}, None, "index") and not P.same(None, {"index": None}, "index")
    assert P.same({"detail": {"print": "x"}}, {"index": "x"}, "index")


def test_the_folder_has_the_fingerprints_of_its_list_until_a_file_is_edited(tmp_path):
    listed = {}
    for path in files_of():
        f = tmp_path / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(path)
        listed[path] = {"sha256": hashlib.sha256(path.encode()).hexdigest(), "size": len(path)}
    (tmp_path / "FILES.json").write_text(json.dumps({"schema": "x", "files": listed}))
    want = P.of_files({p: f["sha256"] for p, f in listed.items()})
    assert P.of_folder(tmp_path) == want and set(want) == set(P.MADE_FROM)
    (tmp_path / "services/intake/code.py").write_text("edited")
    assert P.of_folder(tmp_path)["intake"] != want["intake"]
    assert P.of_folder(tmp_path / "nowhere") == {}


# ---- MADE_FROM says all that a service is really made from ------------------------------------------------------------

def test_every_package_a_service_is_built_from_is_in_its_fingerprint():
    folders = {s: {f.split("/")[1] for f in of if f.startswith("services/") and f.endswith("/")} for s, of in P.MADE_FROM.items()}
    for service, packages in gcptenant.CONTEXTS.items():
        if service in folders:
            assert {*packages, "_wheels"} <= folders[service], service
    assert {w.split("/")[0] for w in nodewatcher.PACKAGES.values()} | {"index", "_wheels"} <= folders["watcher"]
    for service in ins.ARCHIVIST_BUILT:
        assert {c.split("/")[1] for c in console_bridge.COPIED} | {"_cloudkit"} <= folders[service], service
    for of in P.MADE_FROM.values():                          # a name that is gone would never count
        for f in of:
            assert (REPO_ROOT / f).exists() or f == "services/_cloudkit/", f


def test_every_cloud_service_on_the_list_has_a_fingerprint():
    parts = {p for row in cl.ROWS for p in row.parts}
    assert parts - {"chain"} == set(P.MADE_FROM)


def test_no_cloud_service_uses_the_archivists_own_page():
    """The page is left out of the fingerprints, so nothing that is sent to the cloud may import it."""
    page = REPO_ROOT / P.PAGE
    packages = {f for of in P.MADE_FROM.values() for f in of if f.startswith("services/") and f.endswith("/")}
    bad = []
    for f in packages:
        for py in (REPO_ROOT / f).rglob("*.py"):
            rel = py.relative_to(REPO_ROOT).as_posix()
            if page in py.parents or "tests" in rel.split("/") or "/.venv/" in rel:
                continue
            for node in ast.walk(ast.parse(py.read_text(encoding="utf-8"))):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [f"{node.module or ''}.{a.name}" for a in node.names] if isinstance(node, ast.ImportFrom) else []
                if any(re.match(r"physical\.console\b", n) or (isinstance(node, ast.ImportFrom) and node.level and
                       "services/physical/physical/" in rel and re.match(r"\.?console\b", n)) for n in names):
                    bad.append(rel)
    assert not bad, f"these use the page's code, so its changes must count for them: {bad}"


# ---- the page, the terminal and the daily check go by it --------------------------------------------------------------

def stamped(w, monkeypatch, now, *, new=None):
    """Every service runs release 1.0.0 with the prints `now`; the release that is here has `new` (the same by default)."""
    w.release["version"] = "1.0.0"
    monkeypatch.setattr(P, "of_folder", lambda root: dict(now))
    body = ins.read(w.data)["services"]
    ins.record(w.data, DEP, {n: {k: v for k, v in e.items() if k in ins.FIELDS} for n, e in body.items()}, by="test")
    monkeypatch.setattr(P, "of_folder", lambda root: dict(new or now))


SAME = {s: "same" for s in P.MADE_FROM}


def test_the_record_keeps_the_fingerprint_and_an_older_release_keeps_its_own(running, monkeypatch):  # noqa: F811
    w = running
    stamped(w, monkeypatch, SAME)
    e = ins.read(w.data)["services"]
    assert e["index"]["detail"]["print"] == "same" and "print" not in (e["chain"].get("detail") or {})
    assert "previous" not in e["index"]                      # a fingerprint alone is no new install
    w.release.update(version="1.1.0", commit="b" * 40)
    monkeypatch.setattr(P, "of_folder", lambda root: {s: "new" for s in SAME})
    ins.record(w.data, DEP, {"index": {k: e["index"][k] for k in ins.FIELDS if k in e["index"]}}, by="put back")
    assert ins.read(w.data)["services"]["index"]["detail"]["print"] == "same"


def test_only_the_service_that_changed_is_offered(running, monkeypatch):  # noqa: F811
    w = running
    stamped(w, monkeypatch, SAME, new={**SAME, "media": "other"})
    w.release.update(version="1.1.0", commit="b" * 40)
    st = w.statuses()
    assert st["media"] == "update_ready" and st["store-index"] == st["intake"] == "running"
    s = w.row("store-index")
    assert (s["version"], s["latest"]) == ("1.0.0", "1.0.0") and "update" not in s["actions"]
    assert w.checklist()["archivist"] is None                   # the Archivist is there already


def test_without_a_fingerprint_the_version_decides_as_before(running, monkeypatch):  # noqa: F811
    w = running
    stamped(w, monkeypatch, {}, new=SAME)
    w.release.update(version="1.1.0", commit="b" * 40)
    assert w.statuses()["store-index"] == "update_ready"


def test_a_release_that_changes_the_archivist_alone_is_offered_as_that(running, monkeypatch):  # noqa: F811
    w = running
    stamped(w, monkeypatch, SAME)
    w.release_found("1.1.0")
    monkeypatch.setattr(feed, "kept_release", lambda data, *a, **k: {"version": "1.1.0", "prints": SAME})
    body = w.checklist()
    assert body["archivist"]["archivist"] == {"from": "1.0.0", "to": "1.1.0"}
    assert "update_ready" not in {s["status"] for s in body["services"]}
    monkeypatch.setattr(feed, "kept_release", lambda data, *a, **k: {"version": "1.1.0", "prints": {**SAME, "index": "other"}})
    body = w.checklist()
    assert body["archivist"] is None and next(s for s in body["services"] if s["id"] == "store-index")["status"] == "update_ready"
    # the record of another release says nothing about this one
    monkeypatch.setattr(feed, "kept_release", lambda data, *a, **k: {"version": "1.0.5", "prints": SAME})
    assert w.statuses()["media"] == "update_ready"


def test_the_plan_and_the_daily_check_leave_an_unchanged_service_alone(running, monkeypatch):  # noqa: F811
    w = running
    stamped(w, monkeypatch, SAME)
    monkeypatch.setattr(up, "on_google", lambda m: True)
    m = w.archive().manifest
    pin = {"version": "1.1.0", "commit": "b" * 40, "prints": {**SAME, "media": "other"}, "_signed": True, "_signature": "t",
           "_tag": "v1.1.0", "sources": {"archivist": {"commit": "b" * 40}, "console": {"commit": "c" * 40}}}
    here = {"version": "1.0.0", "commit": w.release["commit"], "dirty": False, "tag": "v1.0.0"}
    plan = up.make_plan(m, latest=pin, here=here, between=[])
    assert plan.behind() == ["media"]
    rows = feed.service_rows(ins.read(w.data), pin, None, pin["prints"])
    assert [r["name"] for r in rows if r["behind"]] == ["media"]
    assert len([r for r in feed.service_rows(ins.read(w.data), pin) if r["behind"]]) > 1        # as before without them


def test_an_old_service_that_is_the_same_does_not_hold_later_releases_back(running, monkeypatch):  # noqa: F811
    """A breaking release that was already taken would otherwise count again at every later update."""
    w = running
    stamped(w, monkeypatch, SAME)
    m = w.archive().manifest
    monkeypatch.setattr(up, "on_google", lambda _m: True)
    assert up.oldest_installed(m, "2.0.0") == "2.0.0"
    monkeypatch.setattr(P, "of_folder", lambda root: {**SAME, "index": "other"})
    assert up.oldest_installed(m, "2.0.0") == "1.0.0"


# ---- what the review of this found --------------------------------------------------------------------------------------

def test_a_part_deployed_by_an_earlier_release_is_recorded_as_that_one(w, monkeypatch):  # noqa: F811
    """The index is deployed, the media server fails, the Archivist moves on, and the media server is tried again."""
    monkeypatch.setattr(P, "of_folder", lambda root: {s: f"{s}@{w.release['version']}" for s in SAME})
    real = w.to_media

    def cut(*a, **k):
        w.google.fail_on = "run deploy media"
        return real(*a, **k)
    try:
        cut(monkeypatch)
    except AssertionError:
        pass
    assert "media" not in ins.read(w.data)["services"]
    w.release.update(version="1.1.0", commit="b" * 40)
    assert w.install("media") == cr.DONE
    e = ins.read(w.data)["services"]
    assert (e["index"]["version"], e["index"]["detail"]["print"]) == ("1.0.0", "index@1.0.0")
    assert (e["media"]["version"], e["media"]["detail"]["print"]) == ("1.0.0", "media@1.0.0")      # its image was built then
    assert w.statuses()["store-index"] == "update_ready"


def by_version(w, monkeypatch):
    monkeypatch.setattr(P, "of_folder", lambda root: {s: f"{s}@{w.release['version']}" for s in SAME})


def moved(w):
    w.release.update(version="1.1.0", commit="b" * 40)


def noted(w, part):
    e = ins.read(w.data)["services"][part]
    return e["version"], e["detail"].get("print")


@pytest.fixture
def before_processor(w, monkeypatch):  # noqa: F811
    by_version(w, monkeypatch)
    w.to_media(monkeypatch)
    w.found()
    w.back_up()
    w.all_seams()
    for sid in ("intake", "relay"):
        assert w.install(sid) == cr.DONE
    w.google.calls.clear()
    return w


def test_a_retry_that_only_finishes_what_is_left_keeps_the_release_that_was_deployed(before_processor):
    w = before_processor
    w.google.fail_on = "scheduler jobs create"
    assert w.install("processor-watcher") != cr.DONE
    moved(w)
    w.google.calls.clear()
    assert w.install("processor-watcher") == cr.DONE
    assert not any(c[1:4] == ["run", "deploy", "processor"] for c in w.google.calls)
    assert noted(w, "processor") == ("1.0.0", "processor@1.0.0") and noted(w, "watcher") == ("1.1.0", "watcher@1.1.0")
    assert w.statuses()["processor-watcher"] == "update_ready"


@pytest.mark.parametrize("move, builds", [(False, 0), (True, 1)])
def test_a_deploy_that_failed_builds_its_image_again_when_the_code_moved_on(before_processor, move, builds):
    w = before_processor
    w.google.fail_on = "run deploy processor"
    assert w.install("processor-watcher") != cr.DONE
    if move:
        moved(w)
    w.google.calls.clear()
    assert w.install("processor-watcher") == cr.DONE
    lines = [" ".join(c) for c in w.google.calls]
    at = next(i for i, x in enumerate(lines) if "run deploy processor" in x)
    assert sum("builds submit" in x for x in lines[:at]) == builds
    v = "1.1.0" if move else "1.0.0"
    assert noted(w, "processor") == (v, f"processor@{v}")


def test_an_image_nobody_noted_is_built_again_before_the_deploy(before_processor, monkeypatch):
    """Built by an Archivist from before the notes."""
    w, real = before_processor, ga.jr.Journal.evidence
    w.google.fail_on = "run deploy processor"
    assert w.install("processor-watcher") != cr.DONE
    monkeypatch.setattr(ga.jr.Journal, "evidence", lambda j, s: {k: v for k, v in real(j, s).items() if k != "made"})
    w.google.calls.clear()
    w.install("processor-watcher")
    lines = [" ".join(c) for c in w.google.calls]
    assert any("builds submit" in x for x in lines[:next(i for i, x in enumerate(lines) if "run deploy processor" in x)])


def test_a_carried_item_never_writes_over_what_an_update_recorded():
    old, new = {"version": "1.0.0"}, {"version": "1.2.0"}
    evidence = {"media": {"carried": "done by an earlier apply", "made": old}, "index": {"made": new}, "bucket": {"made": new}}
    assert ga._made_by(evidence, {"media": {"version": "1.2.0"}, "index": {"version": "1.0.0"}}) == {"index": new}
    assert ga._made_by(evidence, {}) == {"media": old, "index": new}


def test_the_settings_a_rollback_goes_back_to_are_the_ones_it_ran_with(running, monkeypatch):  # noqa: F811
    w = running
    rec = w.archive().records
    rec.put("settings", "intake", {"given": "0" * 16})
    assert w.update("intake") == cr.DONE
    assert rec.of("settings", "intake")["given"] == w.archive().given(cl.BY_ID["intake"])
    assert not rec.of("made", "intake")                          # the first install says nothing about what runs now
    assert w.rollback("intake") == cr.DONE
    assert rec.of("settings", "intake")["given"] == "0" * 16


def test_what_was_not_noted_gets_no_fingerprint_and_a_record_that_is_there_stays():
    e = {"where": "cloudrun", "source": "archivist", "version": "2", "commit": "b", "detail": {"region": "r"}}
    assert "print" not in ins.as_made({"media": e}, {}, {})["media"]["detail"]
    old = {"where": "cloudrun", "version": "1", "commit": "a", "detail": {"print": "p"}}
    kept = ins.as_made({"media": e}, {}, {"media": old})["media"]
    assert (kept["version"], kept["commit"], kept["detail"]) == ("1", "a", {"region": "r", "print": "p"})


def test_an_automatic_update_never_brings_back_the_build_you_left(tmp_path):
    up.went_back(tmp_path, "store-index", "Storage and index", "1.1.0", build={"index": "bad"})
    said = up._read_went_back(tmp_path)["store-index"]
    assert up._same_build(said["build"], {"index": "bad"}) and not up._same_build(said["build"], {"index": "fixed"})
    assert not up._same_build({"index": None}, {"index": None}) and not up._same_build({}, {})
    assert up._same_build({"processor": "bad", "watcher": "x"}, {"processor": "bad", "watcher": "new"})
    entry = lambda v: {"detail": {"print": v}}  # noqa: E731
    assert cr._left({"processor": entry("bad"), "watcher": entry("same")}, {"processor": entry("good"), "watcher": entry("same")},
                    ("processor", "watcher")) == {"processor": "bad"}        # the watcher was not the trouble
    body = {"available": True, "code_moves": False, "verified_here": True, "latest": "1.3.0",
            "release": {"signed": True, "tag": "v1.3.0"}, "went_back": [{"name": "Storage and index", "from": "1.1.0", "same_build": True}]}
    ok, why = up.auto_allowed(body)
    assert not ok and "took Storage and index back" in why
    body["went_back"][0]["same_build"] = False
    assert "took" not in up.auto_allowed(body)[1]


def test_try_again_names_the_release_that_is_out_even_when_the_service_is_the_same(running, monkeypatch):  # noqa: F811
    w = running
    stamped(w, monkeypatch, SAME)
    w.release_found("1.2.0")
    monkeypatch.setattr(feed, "kept_release", lambda data, *a, **k: {"version": "1.2.0", "prints": SAME})
    assert w.row("media")["latest"] == "1.0.0"
    w.archive().records.put("problems", "media", {**cl.problem("It stopped.", "Nothing is lost.", "Try again."), "verb": "update"})
    s = w.row("media")
    assert (s["status"], s["retry"], s["latest"]) == ("needs_attention", "update", "1.2.0")


def test_facts_that_changed_since_are_brought_by_the_next_release(running, monkeypatch):  # noqa: F811
    w = running
    stamped(w, monkeypatch, SAME)
    w.release.update(version="1.1.0", commit="b" * 40)
    assert w.row("relay")["status"] == w.row("intake")["status"] == "running"
    w.archive().records.put("settings", "relay", {"given": "0" * 16})
    assert w.row("relay")["status"] == "update_ready" and w.row("intake")["status"] == "running"


def test_a_paused_archive_offers_no_update_of_the_archivist(running, monkeypatch):  # noqa: F811
    w = running
    stamped(w, monkeypatch, SAME)
    w.release_found("1.1.0")
    monkeypatch.setattr(feed, "kept_release", lambda data, *a, **k: {"version": "1.1.0", "prints": SAME})
    a = w.archive()
    rows = w.checklist()["services"]
    assert cl._archivist_alone(a, rows, None) and cl._archivist_alone(a, rows, {"state": "running"})
    assert cl._archivist_alone(a, rows, {"state": "paused"}) is None


# ---- the step it is on --------------------------------------------------------------------------------------------------

def test_a_tool_that_numbers_its_steps_is_counted_by_them(running):  # noqa: F811
    w = running
    r = cr.Runner(DEP, seams=w.seams)
    seen = []
    r.step = lambda row, verb, doing, n, of, started: seen.append((doing, n, of))
    say = r._saying(cl.BY_ID["toolbox-session"], "install", "2026-12-28T00:00:00+00:00", done=4)
    for line in ("getting ready", "[1/18] Build the toolbox", "    $ gcloud builds submit", "[2/18] Deploy it"):
        say(line)
    assert seen == [("Build the toolbox", 5, 22), ("Deploy it", 6, 22)]
    say = r._saying(cl.BY_ID["media"], "update", "2026-12-28T00:00:00+00:00")
    seen.clear()
    say("building the new media server")
    assert seen == [("building the new media server", 1, 1)]
