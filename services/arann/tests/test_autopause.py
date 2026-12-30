"""The owner's side of auto-pause, against a Google that has a real bucket (files) and a real machine (on or off)."""
import json
import re
import threading
import time

import pytest
from checklist_world import DEP, PROJECT, World

from arann import autopause as ap, checklist as cl, checklistformat as cf, checklistrun as cr, gcppause, installed as ins
from arann.cli import main

ASKERS = [*ap.ASKERS]


class Cloud:
    """The keeper's bucket, the machine and the list of services; every other command goes to the World's own Google."""

    def __init__(self, google):
        self.google, self.files, self.vm, self.calls = google, {}, "RUNNING", []
        self.gone = False
        self.know, self.starts_after, self.refuse_start, self.on = set(ASKERS), 0, None, None

    def __call__(self, argv):
        self.calls.append(list(argv))
        if self.gone and argv[1] == "storage" and any(f"gs://{PROJECT}-keeper/" in x for x in argv):
            return 1, "ERROR: (gcloud.storage) HTTPError 404: The specified bucket does not exist."
        if self.on:
            self.on(argv)
        if argv[1] == "storage" and any(f"gs://{PROJECT}-keeper/" in x for x in argv):
            name = next(x for x in reversed(argv) if x.startswith("gs://")).split("-keeper/", 1)[1]
            if argv[2] == "cat":
                return (0, json.dumps(self.files[name])) if name in self.files else (1, "ERROR: The following URLs matched no objects")
            if argv[2] == "cp":
                self.files[name] = json.load(open(argv[3]))
                return 0, ""
            return (0, "") if self.files.pop(name, None) is not None else (1, "ERROR: matched no objects or files")
        if argv[1:3] == ["compute", "instances"] and argv[3] in ("describe", "start", "stop") and "--format=value(status)" in argv or \
                argv[1:4] == ["compute", "instances", "start"]:
            if argv[3] == "start":
                if self.refuse_start:
                    return 1, self.refuse_start
                self.vm = "RUNNING"
            return 0, self.vm + "\n"
        if argv[1:4] == ["run", "services", "describe"] and "--format=json" in argv:      # a newer one is there, without traffic
            return 0, "Updates are available.\n" + json.dumps({"status": {"latestCreatedRevisionName": f"{argv[4]}-2", "traffic": [
                {"revisionName": f"{argv[4]}-1", "percent": 100}, {"revisionName": f"{argv[4]}-2", "tag": "new"}]}})
        if argv[1:4] == ["run", "revisions", "describe"]:
            knows = argv[4].endswith("-2") or argv[4][:-2] in self.know
            return 0, json.dumps({"spec": {"containers": [{"env": [{"name": "MNEM_KEEPER_URL", "value": "https://k"}] if knows else []}]}})
        return self.google.run(argv)

    def did(self, verb):
        return [c for c in self.calls if c[1:4] == ["compute", "instances", verb]]


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


@pytest.fixture
def w(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.sign_in()
    w.keep_keys()
    w.found()
    w.all_seams()
    w.kit.keeper = True
    w.cloud = Cloud(w.google)
    w.clock = Clock()
    w.heard = {"ok": True, "paused": False}
    return w


def there(w, *more):
    ins.record(w.data, DEP, {n: {"where": "cloudrun", "source": "console", "version": "1.0.0", "commit": "a" * 40}
                             for n in (ap.KEEPER, *more)}, by="t")


def node(w, **over):
    return ap.node_of(w.archive(), run=w.cloud, say=w.said.append, **{"sleep": w.clock.sleep, "clock": w.clock, **over})


def runner(w):
    return w.runner(run=w.cloud, sleep=w.clock.sleep)


# ---- keep awake ----------------------------------------------------------------------------------------------------------

def test_an_archive_without_a_keeper_is_asked_nothing(w):
    with ap.keep_awake(w.archive(), "x", run=w.cloud):
        pass
    ap.owner_paused(w.data, PROJECT, w.cloud)
    ap.owner_resumed(w.data, PROJECT, w.cloud)
    assert w.cloud.calls == [] and not ap.there(w.data)


def test_work_holds_the_node_up_and_lets_go_after(w):
    there(w)
    with node(w).awake("an update"):
        (name, note), = w.cloud.files.items()
        assert name.startswith("holds/arann-") and note == {"until": w.clock.t + ap.HOLD_FOR, "why": "an update"}
    assert w.cloud.files == {} and not w.cloud.did("start")


def test_a_hold_goes_when_the_work_fails_and_is_renewed_while_it_runs(w):
    there(w)
    seen, more = [], threading.Event()

    def on(argv):
        if argv[2] == "cp":
            seen.append(1)
            if len(seen) > 2:
                more.set()
    w.cloud.on = on
    with pytest.raises(ValueError):
        with node(w).awake("a copy", renew=0.01):
            assert more.wait(10)
            raise ValueError("it broke")
    assert w.cloud.files == {}


def test_a_sleeping_node_is_started_and_the_chain_waited_for(w):
    there(w)
    w.cloud.vm, w.cloud.files["state.json"] = "TERMINATED", {"phase": "asleep"}
    heard = iter([{"ok": False}, {"ok": True, "paused": True}, {"ok": True, "paused": False}])
    n = node(w)
    n.reports = lambda url: next(heard)
    assert n.bring_up() is True
    assert len(w.cloud.did("start")) == 1 and next(heard, None) is None


def test_a_node_somebody_else_is_waking_is_waited_for_not_started_again(w):
    there(w)
    w.cloud.files["state.json"] = {"phase": "waking"}
    heard = iter([{"ok": False}, {"ok": True}])
    n = node(w)
    n.reports = lambda url: next(heard)
    n.bring_up()
    assert not w.cloud.did("start") and next(heard, None) is None


def test_a_node_that_is_just_falling_asleep_is_waited_for_and_then_started(w):
    """The hold came too late for the keeper's last look: it stops the machine, and only then is it started again."""
    there(w)
    w.cloud.files["state.json"] = {"phase": "closing"}
    steps = iter([("stopping", "STOPPING"), ("asleep", "TERMINATED")])

    def sleep(s):
        w.clock.sleep(s)
        got = next(steps, None)
        if got:
            w.cloud.files["state.json"], w.cloud.vm = {"phase": got[0]}, got[1]
    assert node(w, sleep=sleep).bring_up() is True
    assert len(w.cloud.did("start")) == 1 and w.cloud.vm == "RUNNING"


def test_a_start_that_google_refuses_ends_in_plain_words(w):
    there(w)
    w.cloud.vm, w.cloud.refuse_start = "TERMINATED", "ERROR: ZONE_RESOURCE_POOL_EXHAUSTED"
    with pytest.raises(ap.AutoPauseError, match="did not start.*EXHAUSTED.*Nothing is lost. Try again"):
        with node(w).awake("an update"):
            raise AssertionError("the work must not begin")
    assert w.cloud.files == {} and len(w.cloud.did("start")) > 5


def test_what_the_owner_paused_is_never_started_by_work(w):
    there(w)
    (w.data / "gcp").mkdir(exist_ok=True)
    gcppause.path(w.data).write_text(json.dumps({"format": gcppause.FORMAT, "state": "paused", "since": "x", "parts": []}))
    w.cloud.vm = "TERMINATED"
    with ap.keep_awake(w.archive(), "x", run=w.cloud):
        pass
    assert w.cloud.calls == []


# ---- the switch --------------------------------------------------------------------------------------------------------------

def test_a_new_archive_has_it_on_and_one_from_before_gets_it_only_on_its_owners_word(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.kit.keeper, w.cloud, w.heard = True, Cloud(w.google), {"ok": True, "paused": False}
    w.to_media(monkeypatch)
    w.found()
    w.back_up()
    w.all_seams()
    run = lambda: w.runner(run=w.cloud)  # noqa: E731
    assert cr.install(run(), None) == cr.DONE, w.said
    assert [x[1] for x in w.kit.did] == ["relay", "toolbox-session", "auto-pause", "console"]
    c = w.checklist()
    assert cf.problems_of(json.loads(json.dumps(c))) == [] and {s["status"] for s in c["services"]} == {"running"}
    assert w.cloud.files["settings.json"] == {"on": True, "idle_hours": 2} and c["auto_pause"]["on"]
    deployed = [x for x in w.google.calls if x[1:3] == ["run", "deploy"] and x[3] in ("intake", "processor")]
    assert len(deployed) == 2 and all("MNEM_KEEPER_URL=" in " ".join(x) for x in deployed)

    # the same archive as if it had been installed before there was a keeper: complete as it is, and nothing is offered but a switch
    body = ins.read(w.data)
    body["services"].pop(ap.KEEPER)
    ins.path(w.data).write_text(json.dumps(body))
    w.cloud.files.clear()
    c = w.checklist()
    assert cf.problems_of(json.loads(json.dumps(c))) == [] and "auto-pause" not in [s["id"] for s in c["services"]]
    assert c["auto_pause"] == {"on": False, "installed": False, "hours": 2, "state": "off", "since": None, "saved_usd": None,
                               "looked_at": None, "why_awake": [], "problem": None, "actions": ["on"]}
    w.kit.did.clear()
    assert cr.install(run(), None) == cr.DONE and w.kit.did == [] and w.cloud.files == {}
    assert cr.auto_pause(run(), "on", 5) == cr.DONE, w.said
    assert w.kit.did == [("install", "auto-pause")] and w.cloud.files["settings.json"] == {"on": True, "idle_hours": 5}
    c = w.checklist()
    assert cf.problems_of(json.loads(json.dumps(c))) == [] and "auto-pause" in [s["id"] for s in c["services"]]
    assert c["auto_pause"]["hours"] == 5 and c["auto_pause"]["actions"] == ["hours", "off"]
    w.kit.keeper = False                                                   # an Archivist that cannot make one
    ins.path(w.data).write_text(json.dumps(body))
    assert w.checklist()["auto_pause"] is None
    with pytest.raises(cl.ChecklistError, match="does not carry auto-pause"):
        cr.auto_pause(run(), "on", 5)


@pytest.mark.parametrize("behind", ASKERS)
def test_on_is_refused_while_one_service_does_not_know_the_keeper(w, behind):
    there(w)
    w.cloud.know.discard(behind)
    with pytest.raises(cl.ChecklistError, match=re.escape(ap.ASKERS[behind])):
        cr.auto_pause(runner(w), "on", 2)
    assert "settings.json" not in w.cloud.files


def test_on_is_refused_while_the_index_does_not_say_whether_it_is_paused(w):
    there(w)
    w.heard = {"ok": True}
    with pytest.raises(cl.ChecklistError, match="Storage and index"):
        cr.auto_pause(runner(w), "on", 2)


def test_off_wakes_the_node_because_nothing_else_would(w):
    there(w)
    w.cloud.files.update({"settings.json": {"on": True, "idle_hours": 7}, "state.json": {"phase": "asleep", "since": 1}})
    w.cloud.vm = "TERMINATED"
    assert cr.auto_pause(runner(w), "off") == cr.DONE
    assert w.cloud.files["settings.json"] == {"on": False, "idle_hours": 7} and w.cloud.vm == "RUNNING"


def test_wake_keeps_it_up_as_long_as_a_use_would(w):
    there(w)
    w.cloud.files.update({"settings.json": {"on": True, "idle_hours": 3}, "state.json": {"phase": "asleep", "since": 1}})
    w.cloud.vm = "TERMINATED"
    assert cr.auto_pause(runner(w), "wake") == cr.DONE
    left = w.cloud.files["holds/owner"]["until"] - time.time()
    assert 3 * 3600 - 60 < left <= 3 * 3600 and w.cloud.vm == "RUNNING"


def test_the_command_asks_for_a_yes_and_for_1_to_24_hours(w, capsys):
    there(w)
    assert main(["autopause", DEP, "on"]) == 2 and "Say yes" in capsys.readouterr().err
    for bad in (["on", "--hours", "0", "--yes"], ["on", "--hours", "25", "--yes"], ["off", "--hours", "3", "--yes"]):
        assert main(["autopause", DEP, *bad]) == 2


# ---- what is said --------------------------------------------------------------------------------------------------------------

def looks_at_the_node(monkeypatch):
    """A runner that asks the chain node (and nothing else), which does not answer. The rows it asked."""
    asked = []
    monkeypatch.setattr(cl.Archive, "can_look", lambda self, row: row.id == "chain-node")
    monkeypatch.setattr(cl.Archive, "installed", lambda self, row, done, entries: row.id == "chain-node")
    monkeypatch.setattr(cr.Runner, "ask", lambda self, row: asked.append(row.id) or (False, "it is off"))
    monkeypatch.setattr(cr, "_reaches_google", lambda r: True)
    return asked


def test_a_look_never_takes_a_sleeping_node_for_a_broken_one(w, monkeypatch):
    there(w, "selfhost-relay", "selfhost-toolbox")
    r = runner(w)
    w.cloud.files.update({"settings.json": {"on": True, "idle_hours": 2}, "state.json": {"phase": "asleep", "since": time.time() - 60}})
    seen = r.note_auto_pause()
    assert seen["phase"] == "asleep" and "asleep since" in ap.words(seen)
    with monkeypatch.context() as m:
        asked = looks_at_the_node(m)
        cr.look_all(runner(w))
    assert asked == [] and r.rec.of("checks", "chain-node")["ok"] and not r.rec.of("problems", "chain-node")
    z = w.checklist()["auto_pause"]
    assert z["state"] == "asleep" and "wake" in z["actions"] and not w.cloud.did("start")


def test_what_was_saved_counts_this_month_and_the_sleep_that_goes_on():
    march = 1_772_323_200.0 + 10 * 86400                                   # 11 March 2026
    s = {"phase": "asleep", "since": march - 3600, "slept": {"month": "2026-03", "seconds": 7200}}
    assert ap.slept_seconds(s, march) == 10800
    assert ap.slept_seconds({**s, "slept": {"month": "2026-02", "seconds": 7200}}, march) == 3600
    first = 1_772_323_200.0
    assert ap.slept_seconds({"phase": "asleep", "since": first - 9999}, first + 60) == 60
    assert ap.slept_seconds({"phase": "awake", "since": first, "slept": "x"}, march) == 0


def test_a_failed_wake_is_said_with_what_to_do(w):
    there(w, "selfhost-relay", "selfhost-toolbox")
    w.cloud.files.update({"settings.json": {"on": True}, "state.json": {"phase": "failed", "wake_error": "no machine is free"}})
    runner(w).note_auto_pause()
    z = w.checklist()["auto_pause"]
    assert z["state"] == "failed" and "no machine is free" in z["problem"]["what"] and "Wake now" in z["problem"]["next"]
    assert "wake" in z["actions"]


# ---- what a review found ----------------------------------------------------------------------------------------------------

def test_a_node_that_is_down_while_the_switch_is_off_is_a_problem_and_can_be_started(w, monkeypatch):
    there(w, "selfhost-relay", "selfhost-toolbox")
    w.cloud.vm = "TERMINATED"
    w.cloud.files.update({"settings.json": {"on": False, "idle_hours": 2}, "state.json": {"phase": "asleep", "since": 1}})
    r = runner(w)
    with monkeypatch.context() as m:
        asked = looks_at_the_node(m)
        cr.look_all(r)
    assert "chain-node" in asked and r.rec.of("problems", "chain-node")    # looked at, and not taken for one that sleeps
    c = w.checklist()
    z = c["auto_pause"]
    assert cf.problems_of(json.loads(json.dumps(c))) == []
    assert z["state"] == "off" and "nothing starts it" in z["problem"]["what"] and z["actions"] == ["on", "wake"]
    assert "nothing starts it" in ap.words(ap.look(w.archive(), w.cloud))
    assert cr.auto_pause(runner(w), "wake") == cr.DONE and w.cloud.vm == "RUNNING"


@pytest.mark.parametrize("verb", ["wake", "off"])
def test_a_chain_that_never_answers_is_never_called_woken(w, verb, monkeypatch):
    made = ap.node_of
    monkeypatch.setattr(ap, "node_of", lambda a, **k: made(a, clock=w.clock, **k))      # so the wait is not a real one
    there(w)
    w.cloud.files.update({"settings.json": {"on": True}, "state.json": {"phase": "failed", "wake_error": "it does not answer"}})
    w.heard = {"ok": False}
    with pytest.raises(cl.ChecklistError, match="its chain does not answer.*Chain node"):
        cr.auto_pause(runner(w), verb)
    assert not any("was woken" in x["text"] or "is off:" in x["text"] for x in w.checklist()["activity"])


def test_without_the_keepers_bucket_work_goes_on_and_the_node_is_still_started(w):
    there(w)
    w.cloud.gone, w.cloud.vm = True, "TERMINATED"
    did = []
    with node(w).awake("an update"):
        did.append(w.cloud.vm)
    assert did == ["RUNNING"]
    ap.owner_paused(w.data, PROJECT, w.cloud)
    ap.owner_resumed(w.data, PROJECT, w.cloud)


def test_a_notice_from_gcloud_is_not_taken_for_a_broken_file(w):
    there(w)
    run = lambda argv: (0, 'WARNING: a new version {is} there\n{"phase": "asleep",\n "since": 5}\nUpdates are available.\n')  # noqa: E731
    assert ap.Files(PROJECT, run).read("state.json") == {"phase": "asleep", "since": 5}
    n = node(w)
    n.run = lambda argv: (0, "WARNING: a notice\nRUNNING\nUpdates are available.\n")
    assert n.machine() == "RUNNING"


def test_a_step_back_to_a_version_from_before_it_turns_auto_pause_off(w):
    there(w)
    w.cloud.files["settings.json"] = {"on": True, "idle_hours": 5}
    r = runner(w)
    r._sleeps_no_more_if_nobody_can_wake_it()
    assert w.cloud.files["settings.json"]["on"] is True
    w.cloud.know.discard("selfhost-relay")
    r._sleeps_no_more_if_nobody_can_wake_it()
    assert w.cloud.files["settings.json"] == {"on": False, "idle_hours": 5}
    assert any("turned off" in x["text"] and "Relay" in x["text"] for x in w.checklist()["activity"])


def test_the_way_to_the_node_is_not_changed_on_an_archive_that_is_there(w):
    from types import SimpleNamespace as NS

    def a(direct, ran):
        j = NS(steps=[{"item": "connector", "name": "s1"}], state=lambda n: "done",
               _step=lambda n: {"evidence": {"commands": [{"command": ran}]}})
        return NS(journals=lambda: [j], settings=NS(direct_vpc=direct))
    old, new = ["gcloud", "x", "selfhost-connector"], ["gcloud", "x", "selfhost-subnet-rpc"]
    assert cr.way_changed(a(False, old)) is None and cr.way_changed(a(True, new)) is None
    assert "false" in cr.way_changed(a(True, old)) and "true" in cr.way_changed(a(False, new))


@pytest.mark.parametrize("verb", ["wake", "off"])
def test_without_the_keepers_bucket_the_owner_can_still_start_the_node(w, verb):
    there(w)
    w.cloud.gone, w.cloud.vm = True, "TERMINATED"
    if verb == "off":
        ap.switch_off(node(w))
    else:
        node(w).stay("its owner woke it", 2)
        node(w).bring_up(sure=True)
    assert w.cloud.vm == "RUNNING"


def test_a_check_says_that_the_keepers_bucket_is_gone():
    from types import SimpleNamespace as NS

    from arann import consolekit as ck
    kit, gone = ck.ConsoleKit.__new__(ck.ConsoleKit), []

    def gcloud(argv):
        if argv[1:3] == ["storage", "buckets"]:
            assert f"gs://{PROJECT}-keeper" in argv
            return (1, "ERROR: (gcloud.storage) gs://x not found: 404.") if gone else (0, "x")
        return 0, "ENABLED" if "jobs" in argv else "True"
    kit._gcloud = gcloud
    a, row = NS(settings=NS(region="r", project=PROJECT)), cl.BY_ID[cl.AUTO_PAUSE]
    assert kit.check(a, row)[0] is True
    gone.append(1)
    ok, said = kit.check(a, row)
    assert not ok and "bucket is gone" in said and cl.TRY_MAKES in said


def test_the_keeper_is_not_put_on_another_way_to_the_node(w, monkeypatch):
    monkeypatch.setattr(cr, "way_changed", lambda a: "the way was changed")
    did = []
    assert runner(w)._act(cl.BY_ID[cl.AUTO_PAUSE], "install", did.append) == cr.FAILED and did == []


def test_a_step_back_that_does_not_answer_still_turns_auto_pause_off(w, monkeypatch):
    from types import SimpleNamespace as NS
    there(w)
    w.cloud.files["settings.json"] = {"on": True, "idle_hours": 5}
    w.cloud.know.discard("selfhost-relay")
    r, row = runner(w), cl.BY_ID["toolbox-session"]
    r.rec.put("back", row.id, {"how": {"to": "x"}})
    monkeypatch.setattr(r, "_movable", lambda _row: NS(rollback=lambda *a: None))

    def silent(_row):
        raise cl.ChecklistError("it does not answer")
    monkeypatch.setattr(r, "_must_answer", silent)
    assert r.rollback(row) == cr.FAILED and w.cloud.files["settings.json"]["on"] is False


def test_a_release_without_the_keeper_never_leaves_an_archive_that_can_not_get_it_later(tmp_path, monkeypatch):
    """Its services were deployed without the keeper's address. The next release changes only the kit, and still they are offered an
    update: without it the switch could never be turned on."""
    w = World(tmp_path, monkeypatch)
    w.cloud, w.heard = Cloud(w.google), {"ok": True, "paused": False}
    w.to_media(monkeypatch)
    w.found()
    w.back_up()
    w.all_seams()
    assert cr.install(w.runner(run=w.cloud), None) == cr.DONE, w.said
    same = lambda *_: True  # noqa: E731
    monkeypatch.setattr(ins.prints_tool(), "same", same)
    told = ("intake", "relay", "processor-watcher", "toolbox-session")

    def new():
        a, entries = w.archive(), ins.read(w.data)["services"]
        return [r for r in (*told, "console") if not a.unchanged(cl.BY_ID[r], entries)]
    assert new() == []
    w.kit.keeper = True
    assert new() == list(told)
    body = w.archive().records.read()                        # and the same when what they were told was not written down then
    w.archive().records.change(lambda b: b.update(settings={}))
    assert body["settings"] and new() == list(told)


def test_an_archivist_without_the_keeper_deploys_nothing_that_would_forget_it(w):
    there(w, "intake")
    w.kit.keeper = False
    for row in ("intake", "relay", "processor-watcher", "toolbox-session"):
        with pytest.raises(cl.ChecklistError, match="does not carry auto-pause"):
            runner(w)._movable(cl.BY_ID[row])
    assert w.archive().would_strand(cl.BY_ID["console"]) is None
    assert "does not carry auto-pause" in w.archive().cannot(cl.BY_ID["auto-pause"])


def test_the_page_knows_the_switch_even_when_the_look_after_it_fails(w, monkeypatch):
    there(w, "selfhost-relay", "selfhost-toolbox", "console")

    def gone(*_a, **_k):
        raise ap.AutoPauseError("no answer")
    monkeypatch.setattr(ap, "look", gone)
    assert cr.auto_pause(runner(w), "on", 7) == cr.DONE
    z = w.checklist()["auto_pause"]
    assert z["on"] and z["hours"] == 7 and z["actions"] == ["hours", "off"]
    assert cr.auto_pause(runner(w), "off") == cr.DONE
    z = w.checklist()["auto_pause"]
    assert not z["on"] and z["hours"] == 7


def test_what_keeps_it_awake_is_said(w):
    there(w, "selfhost-relay", "selfhost-toolbox", "console")
    w.cloud.files.update({"settings.json": {"on": True, "idle_hours": 2},
                          "state.json": {"phase": "awake", "since": 1, "why_awake": ["there is a second validator"]}})
    runner(w).note_auto_pause()
    c = w.checklist()
    assert c["auto_pause"]["why_awake"] == ["there is a second validator"] and cf.problems_of(json.loads(json.dumps(c))) == []
