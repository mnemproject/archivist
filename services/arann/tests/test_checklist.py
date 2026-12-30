"""The one list of services, what each one's state is read from, and the JSON the local page gets."""
import json
import os
import re
import socket
import subprocess
import sys

import pytest

from arann import checklist as cl, checklistformat as cf, gcprender as gr, gcptenant, journal as jr, keyscan
from arann.cli import main
from checklist_world import DEP, FACTS, FakeChain, IP, PROJECT, World, snapshot


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def ok(body):
    assert cf.problems_of(json.loads(json.dumps(body))) == []
    return body


# ---- the table ---------------------------------------------------------------------------------------------------------

def test_the_ids_are_the_contracts_in_install_order_and_each_waits_only_on_an_earlier_one():
    ids = [r.id for r in cl.ROWS]
    assert tuple(i for i in ids if i != cf.AUTO_PAUSE) == cf.SERVICE_IDS and set(cl.BASE) == set(ids[:5])
    for i, r in enumerate(cl.ROWS):
        assert all(x in ids[:i] for x in r.after) and r.name and r.what.endswith(".") and r.updated


def test_every_item_of_both_plans_belongs_to_exactly_one_service(w):
    w.make_chain()                                                        # one key: its index has a queue
    base = [i.id for i in w.archive().base.items]
    after = [i.id for i in gcptenant.render_services(DEP, w.archive().settings, gcptenant.Facts(**FACTS)).items]
    covered = [i for r in cl.ROWS for i in r.items]
    assert len(covered) == len(set(covered)), "an item is in two services"
    assert set(base + after) <= set(covered), f"no service covers {set(base + after) - set(covered)}"
    assert set(covered) <= set(base + after)
    assert {r.id for r in cl.ROWS if set(r.items) & set(base)} <= set(cl.BASE)


def test_an_item_no_service_covers_stops_the_plan(w):
    base = w.archive().base
    base.items.append(gr.Item("brand-new", "x", (("gcloud", "x"),), "x"))
    with pytest.raises(cl.ChecklistError, match="brand-new"):
        cl.row_plan(base, "media")


def test_run_service_by_service_every_item_still_comes_after_what_it_needs(w):
    a = w.archive()
    for plan in (a.base, gcptenant.render_services(DEP, a.settings, gcptenant.Facts(**FACTS))):
        ran = set()
        for r in cl.ROWS:
            for i in [i for x in r.items for i in plan.items if i.id == x]:
                assert set(i.after) <= ran, i.id
                ran.add(i.id)


def test_costs_and_undo_come_from_the_plan(w):
    c, a = ok(w.checklist()), w.archive()
    rows = {s["id"]: s for s in c["services"]}
    node = next(i for i in a.base.items if i.id == "node")
    assert rows["chain-node"]["monthly_usd"] >= round(node.monthly_usd, 2) > 0
    assert rows["store-index"]["reversible"] is False and rows["media"]["reversible"] is True
    assert rows["console"]["monthly_usd"] is None                        # not known is said, never guessed
    assert c["monthly_usd"] == pytest.approx(sum(s["monthly_usd"] or 0 for s in c["services"]))


# ---- each status, from the records -----------------------------------------------------------------------------------------

def test_a_new_archive_asks_for_a_sign_in_first(w):
    c = ok(w.checklist())
    first = c["services"][0]
    assert first["status"] == "your_turn" and first["your_turn"]["command"] == cl.SIGN_IN and first["actions"] == []
    assert [s["status"] for s in c["services"][1:]] == ["waiting"] * 13
    assert c["services"][2]["waits_on"] == ["Google project", "Keys and backup"]
    w.sign_in()
    c = ok(w.checklist())
    assert c["account"] == "you@example.org" and c["services"][0]["actions"] == ["install"]
    assert c["services"][0]["status"] == "not_installed"


def test_the_keys_need_the_words_then_a_backup_then_the_persons_word(w):
    w.sign_in()
    a = w.archive()
    assert "chain init demo --one-key" in a.turn(cl.BY_ID["keys-backup"], set())["command"]
    w.make_chain()
    turn = a.turn(cl.BY_ID["keys-backup"], set())
    assert turn["command"] == "arann install demo keys-backup"
    w.back_up()
    assert a.turn(cl.BY_ID["keys-backup"], set())["command"] == "arann install demo keys-backup"
    w.keep_keys()
    assert a.turn(cl.BY_ID["keys-backup"], set()) is None and a.installed(cl.BY_ID["keys-backup"], set(), {})
    w.make_chain(authority="split")                                       # a sudo key of its own is not a cloud archive's
    assert not a.installed(cl.BY_ID["keys-backup"], set(), {})


def test_the_nodes_program_is_built_before_the_keys_when_this_arann_can(w):
    w.seams.node_build = lambda a: "arann chain build demo"
    assert w.archive().turn(cl.BY_ID["keys-backup"], set())["command"] == "arann chain build demo"
    w.seams.node_build = lambda a: None                                   # it has been
    assert "chain init" in w.archive().turn(cl.BY_ID["keys-backup"], set())["command"]


def test_founding_asks_for_the_words_then_the_seat_then_a_backup_of_the_keys_it_made(w):
    f = cl.BY_ID["founding"]
    w.make_chain()
    w.back_up()                                                           # of the keys there were before founding
    assert "arann found demo" in w.archive().turn(f, set())["command"]
    assert w.archive().turn(f, set())["command"].startswith("gcloud auth application-default login && ")
    w.found()
    (w.data / "watchlist.json").unlink()
    assert w.archive().turn(f, set())["command"] == "arann begin demo --existing"
    w.found(runtime_seated=False)                                         # the runtime key may not write yet
    turn = w.archive().turn(f, set())
    assert turn["command"] == "arann begin demo --existing" and "not allowed to write" in turn["why"]
    assert not w.archive().installed(f, set(), {})
    w.found(directory=None)                                               # its people directory is still to be made
    turn = w.archive().turn(f, set())
    assert turn["command"] == "arann begin demo --existing" and "people directory" in turn["why"]
    assert not w.archive().installed(f, set(), {})
    w.found()                                                             # founded before there was one: nothing to do
    turn = w.archive().turn(f, set())
    assert turn["command"] == "arann install demo keys-backup" and "does not hold this archive's keys" in turn["why"]
    w.back_up()
    assert w.archive().turn(f, set()) is None and w.archive().installed(f, set(), {})
    (w.data / "keys" / "ring.json").write_text("{\"changed\": 1}")         # newer than the copy: the same rule as sending one
    assert w.archive().turn(f, set())["command"] == "arann install demo keys-backup" and not w.archive().installed(f, set(), {})


def test_what_an_arann_without_the_parts_after_founding_cannot_do_is_said_and_offers_nothing(w, monkeypatch):
    w.seams = cl.Seams()
    w.to_media(monkeypatch)
    w.found()
    w.back_up()
    s = next(s for s in ok(w.checklist())["services"] if s["id"] == "intake")
    assert s["status"] == "not_installed" and s["actions"] == [] and "cannot install Intake yet" in s["details"][0]


def test_a_chain_node_with_no_program_to_run_says_so(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, binary=False)
    w.sign_in()
    w.keep_keys()
    w.install("google-project")
    s = w.row("chain-node")
    assert s["status"] == "not_installed" and s["actions"] == [] and "spec.gcp.node.binary" in s["details"][0]


def test_an_apply_running_in_the_persons_terminal_is_shown(w):
    import fcntl
    w.sign_in()
    a = w.archive()
    from arann import gcpapply as ga
    j = ga.Apply(cl.row_plan(a.base, "google-project"), data=w.data, chain_root=w.data / "chain",
                 ask=lambda t: True).journal()
    j.start(ga.step(1))
    with open(j.path.parent / ".run.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        c = ok(w.checklist())
        assert c["now"]["service"] == "google-project" and (c["now"]["step"], c["now"]["of"]) == (1, 6)
        assert c["services"][0]["status"] == "installing" and c["services"][0]["actions"] == []
    c = ok(w.checklist())                                                  # that terminal was closed
    assert c["now"] is None and c["services"][0]["status"] == "needs_attention"
    assert "cut off" in c["services"][0]["problem"]["what"] and c["services"][0]["actions"] == ["retry"]


def test_a_chain_upgrade_has_its_own_row_only_when_there_is_one_and_a_way_to_run_it(w, monkeypatch):
    w.to_media(monkeypatch)
    w.release_found("1.0.0", chain_upgrade={"from": "b" * 40, "to": "c" * 40, "note": "on your word"})
    assert "chain-upgrade" not in w.statuses()
    w.seams.chain = up = FakeChain()
    c = ok(w.checklist())
    assert [s["id"] for s in c["services"]][3] == "chain-upgrade"
    s = w.row("chain-upgrade")
    assert (s["stage"], s["status"], s["actions"], s["plan"]) == ("prepare", "update_ready", ["update"], up.plan)
    assert s["reversible"] and s["monthly_usd"] is None and {x["stage"] for x in c["services"]} == {None, "prepare"}
    up.stage = "upgrade"
    s = w.row("chain-upgrade")
    assert ok(w.checklist()) and s["stage"] == "upgrade" and not s["reversible"] and not s["update"]["reversible"]
    up.mine = False                                            # its owner's own sudo key: a command, and no button
    s = w.row("chain-upgrade")
    assert ok(w.checklist()) and (s["stage"], s["status"], s["actions"], s["plan"]) == ("words", "your_turn", [], None)
    up.mine, up.stage = True, None
    assert "chain-upgrade" not in w.statuses()
    up.broken = True                                           # one bad note never takes the page away
    s = w.row("chain-upgrade")
    assert ok(w.checklist()) and s["status"] == "needs_attention" and s["actions"] == []


# ---- reading writes nothing and calls nobody -------------------------------------------------------------------------------

def test_home_and_checklist_write_nothing_and_reach_no_one(w, monkeypatch, capsys):
    w.to_media(monkeypatch)
    before = snapshot(w.home), snapshot(w.gcloud)

    def refuse(*a, **k):
        raise AssertionError(f"a read-only command reached out: {a!r}")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr("builtins.input", refuse)
    capsys.readouterr()
    assert main(["home", "--json"]) == 0
    ok(json.loads(capsys.readouterr().out))
    assert main(["checklist", DEP, "--json"]) == 0
    c = ok(json.loads(capsys.readouterr().out))
    assert main(["checklist", DEP]) == 0 and main(["home"]) == 0
    assert (snapshot(w.home), snapshot(w.gcloud)) == before
    assert c["services"][5]["status"] == "your_turn"


def test_reading_the_release_never_refreshes_gits_index(monkeypatch):
    seen = []
    monkeypatch.setattr(cl.ins, "archivist_release", lambda *a: seen.append(os.environ.get("GIT_OPTIONAL_LOCKS")) or {})
    monkeypatch.delenv("GIT_OPTIONAL_LOCKS", raising=False)
    cl.running_release()
    assert seen == ["0"] and "GIT_OPTIONAL_LOCKS" not in os.environ


# ---- home --------------------------------------------------------------------------------------------------------------------

def test_home_lists_a_cloud_archive_a_local_one_and_a_broken_one(w, monkeypatch):
    w.sign_in()
    assert main(["init", "here"]) == 0
    (w.home / "broken" / "arann").mkdir(parents=True)
    (w.home / "broken" / "arann" / "arann.yaml").write_text("not: [a manifest")
    (w.home / "Bad Name" / "arann").mkdir(parents=True)
    (w.home / "Bad Name" / "arann" / "arann.yaml").write_text("x")
    w.release_found("1.2.0")
    h = ok(cl.home(w.seams))
    d = {x["name"]: x for x in h["deployments"]}
    assert set(d) == {"broken", "demo", "here"}
    assert (d["demo"]["where"], d["demo"]["project"], d["demo"]["state"]) == ("gcp", PROJECT, "setting_up")
    assert (d["demo"]["services_well"], d["demo"]["services_total"]) == (0, 14)
    assert (d["here"]["where"], d["here"]["state"], d["here"]["project"]) == ("local", "setting_up", None)
    assert d["broken"]["state"] == "needs_attention"
    assert h["google"] == {"account": "you@example.org", "signed_in": True, "problem": None}
    assert h["archivist"] == {"version": "1.0.0", "latest": "1.2.0", "checked_at": "2026-03-01T00:00:00+00:00"}


def test_home_names_only_a_release_whose_signature_was_verified_by_a_check_that_worked(w):
    said = lambda: tuple(ok(cl.home(w.seams))["archivist"][k] for k in ("version", "latest", "checked_at"))  # noqa: E731
    at = "2026-03-01T00:00:00+00:00"
    assert said() == ("1.0.0", None, None)
    w.release_found("1.2.0", signed=False)
    assert said() == ("1.0.0", None, at)
    w.release_found("1.2.0")
    assert said() == ("1.0.0", "1.2.0", at)
    w.release_found("0.9.0")                                              # found before this Archivist moved past it
    assert said() == ("1.0.0", "1.0.0", at)
    for why in ("fetch_error", "error"):                                  # offline: it found nothing out
        w.release_found("1.0.0", **{why: "no network"})
        assert said() == ("1.0.0", None, None)


def test_a_local_archive_is_well_only_while_its_processes_are_there(w, monkeypatch):
    assert main(["init", "here"]) == 0
    data = w.home / "here" / "arann"
    (data / "founding.json").write_text("{\"deployment\": \"here\"}")
    (data / "arann-state.json").write_text("{\"backend\": \"session\", \"up\": true}")
    line = lambda: next(x for x in cl.home(w.seams)["deployments"] if x["name"] == "here")  # noqa: E731
    cl.ins.write_build(data, "index", {"schema": cl.ins.BUILD_SCHEMA}, pid=os.getpid())
    assert line()["state"] == "well" and (line()["services_well"], line()["services_total"]) == (1, 1)
    gone = subprocess.Popen(["true"])
    gone.wait()
    cl.ins.write_build(data, "media", {"schema": cl.ins.BUILD_SCHEMA}, pid=gone.pid)
    ctl, rows = sys.modules["arann.controller"], [("index", True), ("media", False)]
    monkeypatch.setattr(ctl, "status", lambda m, b: [ctl.Row(n, "local", up, up) for n, up in rows]
                        + [ctl.Row("door", "local", False, False, off=True)])
    assert line()["state"] == "needs_attention" and (line()["services_well"], line()["services_total"]) == (1, 2)
    rows[:] = [("index", True), ("media", True)]                          # started again by the computer, with a new pid
    assert line()["state"] == "well" and (line()["services_well"], line()["services_total"]) == (2, 2)


def test_an_empty_computer_has_an_empty_home(tmp_path, monkeypatch):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "none"))
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "gcloud"))
    h = ok(cl.home(cl.Seams()))
    assert h["deployments"] == [] and h["google"]["signed_in"] is False and not (tmp_path / "none").exists()


# ---- the answers' own check ---------------------------------------------------------------------------------------------------

def test_the_check_finds_what_breaks_the_contract(w):
    good = w.checklist()
    assert cf.problems_of(good) == []
    for edit in (lambda c: c.pop("now"), lambda c: c.update(extra=1), lambda c: c["services"].reverse(),
                 lambda c: c["services"][0].update(status="fine"), lambda c: c["services"][0].update(your_turn=None),
                 lambda c: c["services"][1].update(waits_on=[]), lambda c: c["services"][1].update(actions=["install"]),
                 lambda c: c["services"][0]["your_turn"].update(command="a\nb"),
                 lambda c: c["services"][3].update(monthly_usd="12"), lambda c: c["services"][3].update(actions=["open"]),
                 lambda c: c.update(console_url="javascript:x"), lambda c: c.update(format="arann-checklist/2"),
                 lambda c: c["activity"].extend([{"at": "2026-01-01T00:00:00Z", "text": "a", "ok": True}] * 51)):
        bad = json.loads(json.dumps(good))
        edit(bad)
        assert cf.problems_of(bad), edit
    assert cf.problems_of(None) and cf.problems_of([]) and cf.problems_of({"format": cf.HOME})


# ---- the activity ----------------------------------------------------------------------------------------------------------------

def test_the_activity_is_kept_bounded_plain_and_without_keys(w):
    r = cl.Records(w.data)
    phrase = " ".join(["abandon"] * 11 + ["about"])
    r.say(f"the words are {phrase}")
    r.say("line one\nline two \u202e\x1b[31m" + "x" * 900, ok=False)
    text = r.log.read_text()
    assert "abandon" not in text and not keyscan.has_phrase(text)
    newest = r.activity()[0]
    assert newest["ok"] is False and newest["text"].startswith("line one line two") and len(newest["text"]) <= 300
    assert not re.search("[\u0000-\u001f\u202e]", newest["text"])
    for i in range(300):
        r.say(f"thing {i}")
    kept = r.log.read_text().splitlines()
    assert len(kept) <= cl.KEEP_ACTIVITY + 50 and len(r.activity()) == 50 and r.activity()[0]["text"] == "thing 299"
    with open(r.log, "a") as fh:
        fh.write("not json\n{\"at\": 5}\n")                                   # a damaged line hides nothing else
    assert r.activity()[0]["text"] == "thing 299"
    ok(w.checklist())


def test_a_record_that_would_hold_a_key_is_never_written(w):
    r = cl.Records(w.data)
    with pytest.raises(cl.ChecklistError, match="key material"):
        r.put("logs", "media", {"lines": [" ".join(["abandon"] * 11 + ["about"])]})
    assert not r.file.exists()


def test_a_damaged_record_is_read_as_empty_not_as_a_failure(w):
    r = cl.Records(w.data)
    r.dir.mkdir(exist_ok=True)
    for text in ("{", "[]", '{"format": "arann-checklist-record/1", "now": 3, "problems": [1, {"x": 2}]}'):
        r.file.write_text(text)
        assert r.read()["problems"] == [] and r.read()["now"] is None
        ok(w.checklist())


# ---- failures in words ------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("error, what, command", [
    ("apis: failed: There was a problem refreshing your current auth tokens", "sign in again", cl.SIGN_IN),
    ("bucket: failed: ERROR: HTTPError 403: you@example.org does not have permission", "may not do this", cl.SIGN_IN),
    ("node: failed: ZONE_RESOURCE_POOL_EXHAUSTED", "no room", None),
    ("TimeoutExpired: Command timed out", "did not answer in time", None),
    ("apply x was agreed for a different plan (…)", "has changed since it was started", "arann apply demo --abandon"),
    ("something odd", "was not installed: something odd", None),
])
def test_a_failure_says_what_happened_that_nothing_is_lost_and_what_to_do(error, what, command):
    p = cl.explain(cl.BY_ID["media"], "install", error, dep=DEP)
    assert what in p["what"] and p["lost"].startswith("Nothing is lost") and p["next"] and p["command"] == command


def test_a_failed_safety_check_names_the_thing_to_fix():
    err = "the GCP doctor found problems (above); nothing was run."
    p = cl.explain(cl.BY_ID["media"], "install", err, dep=DEP, log=["  FAIL  billing                        no billing account"])
    assert "no billing account" in p["what"] and p["command"] == "arann doctor demo --target gcp"
    # the first live install, 28 December: the wifi changed, and the page said that billing was missing
    p = cl.explain(cl.BY_ID["media"], "install", err, dep=DEP, log=[
        "  FAIL  billing                        This may be due to network connectivity issues. Please check your network settings, "
        "and the status of the service you are trying to reach. — link it: gcloud billing projects link x",
        "  FAIL  budget                         needs billing first"])
    assert p["code"] == "net" and "billing" not in str(p) and "internet connection" in p["next"]
    p = cl.explain(cl.BY_ID["media"], "install", err, dep=DEP, log=["  FAIL  something else   odd"])
    assert "something else odd" in p["what"]


def test_a_failure_that_could_not_be_put_back_never_says_the_old_version_serves():
    p = cl.explain(cl.BY_ID["media"], "update", "x; put back: media: COULD NOT PUT BACK (no)", dep=DEP)
    assert "could not be put back" in p["what"] and "still serving" not in p["lost"]


def test_no_command_the_page_shows_starts_with_words_or_holds_an_address(w):
    for s in w.checklist()["services"]:
        if s["your_turn"]:
            assert re.match(r"(arann|gcloud) ", s["your_turn"]["command"]) and IP not in s["your_turn"]["command"]


def test_a_journal_that_cannot_be_read_is_one_plain_line(w, capsys):
    d = w.data / "moves" / jr.new_move_id("gcp-apply")
    d.mkdir(parents=True)
    (d / "journal.json").write_text("{")
    assert main(["checklist", DEP, "--json"]) == 1
    out = capsys.readouterr()
    assert out.out == "" and out.err.count("\n") == 1 and "cannot be read" in out.err


# ---- what the page needs to say before a person agrees -------------------------------------------------------------

def test_the_format_asks_what_an_update_moves_and_what_a_retry_repeats():
    from arann import checklistformat as cf
    s = {"id": "media", "name": "M", "what": "w", "status": "update_ready", "version": "1", "latest": "2", "waits_on": [],
         "monthly_usd": 1, "reversible": True, "makes": [], "url": None, "your_turn": None, "problem": None,
         "actions": ["update"], "details": [], "plan": "a" * 16, "retry": None, "stage": None,
         "update": {"archivist": {"from": "1", "to": "2"}, "breaking": False, "chain_write": False, "migrations": False,
                    "reversible": True}}
    assert cf._service_problems(s, 0) == []
    assert "does not say what that moves" in cf._service_problems({**s, "update": None}, 0)[0]
    assert cf._service_problems({**s, "update": {**s["update"], "archivist": {"from": "1"}}}, 0)
    trouble = {"what": "a", "lost": "b", "next": "c", "command": None}
    bad = {**s, "status": "needs_attention", "problem": trouble, "actions": ["retry"]}
    assert "what is tried again" in cf._service_problems(bad, 0)[0]
    assert cf._service_problems({**bad, "retry": "rollback"}, 0) == []


@pytest.mark.parametrize("why", ["it does not answer (TimeoutError)", "Connection refused", "PERMISSION_DENIED",
                                 "Reauthentication required"])
def test_a_chain_that_may_be_stopped_is_always_said_in_full(why):
    text = f"the new program did not start: {why}. {'x' * 400} YOUR CHAIN MAY BE STOPPED. Its disk is the snapshot snap-1-99."
    got = cl.explain(cl.UPGRADE_ROW, "update", RuntimeError(text), dep="demo")
    assert "YOUR CHAIN MAY BE STOPPED" in got["what"] and "snap-1-99" in got["what"] and "nobody can add" in got["lost"]
    assert "did not answer in time" not in got["what"]


def test_the_doctor_asks_again_when_this_computer_was_offline_and_only_then(monkeypatch):
    from arann import gcpdoctor
    monkeypatch.setattr(gcpdoctor.time, "sleep", lambda s: None)

    def answers(*said):
        left = list(said)
        return left, lambda argv: left.pop(0)
    lost = (1, "ERROR: x\nThis may be due to network connectivity issues.")
    left, run = answers(lost, lost, (0, '{"billingEnabled": true}'), "never asked")
    assert gcpdoctor._json(run, ["x"]) == ({"billingEnabled": True}, "") and len(left) == 1
    left, run = answers(lost, lost, lost, "never asked")
    assert gcpdoctor._json(run, ["x"])[0] is None and len(left) == 1
    left, run = answers((1, "ERROR: PERMISSION_DENIED"), "never asked")
    assert gcpdoctor._json(run, ["x"]) == (None, "ERROR: PERMISSION_DENIED") and len(left) == 1
