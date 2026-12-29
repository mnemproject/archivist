"""Install, update and go back, one service at a time, against a Google that remembers (checklist_world.py)."""
import dataclasses
import json
import multiprocessing
import os
import re
import signal
import sys
import time
import types
from pathlib import Path

import pytest

from arann import archconfig as ac, checklist as cl, checklistformat as cf, checklistrun as cr, gcpapply as ga
from arann import gcpplace, installed as ins, journal as jr, upgrade as up
from arann.cli import main
from checklist_world import DEP, FakeChain, Google, IP, PROJECT, World


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


@pytest.fixture
def ready(w):
    w.sign_in()
    w.keep_keys()
    return w


def ok(body):
    assert cf.problems_of(json.loads(json.dumps(body))) == []
    return body


def creates(w):
    return [c for c in w.google.calls if "create" in c[1:6]]


# ---- a whole install ------------------------------------------------------------------------------------------------------

def test_from_nothing_to_a_running_archive_stopping_at_each_step_of_the_persons(w, monkeypatch):
    assert w.install() == cr.YOUR_TURN and w.google.calls == []            # sign in
    w.sign_in()
    assert w.install() == cr.YOUR_TURN                                     # the words, then a backup
    assert w.statuses()["google-project"] == "running" and w.statuses()["keys-backup"] == "your_turn"
    w.keep_keys()
    assert w.install() == cr.YOUR_TURN                                     # the node's keys
    s = w.row("chain-node")
    assert s["status"] == "your_turn" and s["your_turn"]["command"] == "arann apply demo --only chain-node"
    assert not any("keystore" in " ".join(c) for c in w.google.calls)      # nothing of it ran without them
    w.type_words(monkeypatch)
    assert w.install() == cr.YOUR_TURN                                     # founding
    assert w.statuses()["media"] == "running" and w.statuses()["founding"] == "your_turn"
    placed = gcpplace.read(w.data)
    assert placed["project"] == PROJECT and {"chain", "index", "media"} <= set(placed["to_gcp"])
    assert set(ins.read(w.data)["services"]) == {"chain", "index", "media"}
    w.found()
    w.back_up()
    w.all_seams()
    assert w.install() == cr.DONE
    c = ok(w.checklist())
    assert {s["status"] for s in c["services"]} == {"running"}
    assert c["console_url"] == f"https://console-dot-{PROJECT}.appspot.com/" and w.row("console")["actions"] == ["open"]
    assert [s["id"] for s in c["services"][-3:]] == ["chain-records", "save-test", "reading-room"]
    assert w.filing.did == w.saves.did == w.room.did == 1
    assert w.row("reading-room")["url"] == "http://127.0.0.1:8377" and w.row("reading-room")["actions"] == ["open"]
    assert w.kit.did == [("install", "relay"), ("install", "toolbox-session"), ("install", "console")]
    assert cl.home(w.seams)["deployments"][0]["state"] == "well"
    assert ac.read(w.data)["declared"]["key_backup"] is True               # what the person said, for the custody keys
    assert jr.open_move(w.data) is None and gcpplace.read(w.data) == placed
    names = [ga.resource_key(x) for x in creates(w)]
    assert len(names) == len(set(names)), "something was made twice"
    text = " ".join(a["text"] for a in c["activity"])
    assert "Console installed, took" in text and "waits for you" in text


def test_a_service_installs_only_its_own_items(ready):
    assert ready.install("google-project") == cr.DONE
    j = jr.journals(ready.data)[0]
    assert [s["item"] for s in j.steps] == list(cl.BY_ID["google-project"].items) and j.status == "verified"
    assert not any(x in " ".join(c) for c in ready.google.calls for x in ("buckets create", "instances create"))
    assert gcpplace.read(ready.data) is None


def test_done_twice_is_done_once_and_only_looks_again(ready):
    ready.install("google-project")
    n = len(creates(ready))
    assert ready.install("google-project") == cr.DONE and len(creates(ready)) == n


def test_a_service_whose_turn_has_not_come_is_refused_and_leaves_no_trace(ready):
    with pytest.raises(cl.ChecklistError, match="needs Storage and index first"):
        ready.install("media")
    c = ready.checklist()
    assert ready.google.calls == [] and c["services"][4]["status"] == "waiting" and c["services"][4]["problem"] is None
    assert len(c["activity"]) == 1                                         # only that the archive was set up


# ---- failing, cut off, carried on -------------------------------------------------------------------------------------------

def test_a_failure_is_shown_kept_and_carried_on_from(ready):
    ready.google.fail_on = "service-accounts create arann-index"
    assert ready.install("google-project") == cr.FAILED
    c = ok(ready.checklist())
    s = c["services"][0]
    assert s["status"] == "needs_attention" and s["actions"] == ["retry"] and s["problem"]["lost"].startswith("Nothing is lost")
    assert c["activity"][0]["ok"] is False and cl.home(ready.seams)["deployments"][0]["state"] == "needs_attention"
    made = [ga.resource_key(x) for x in creates(ready)]
    assert ready.install("google-project") == cr.DONE
    assert ready.row("google-project")["status"] == "running" and ready.row("google-project")["problem"] is None
    after = [ga.resource_key(x) for x in creates(ready)][len(made):]
    assert not set(after) & set(made[:-1])                                 # only the one that failed ran again


def test_all_stops_at_the_first_failure(ready):
    ready.google.fail_on = "service-accounts create arann-index"
    assert ready.install() == cr.FAILED and ready.statuses()["keys-backup"] == "running"
    assert jr.open_move(ready.data) is not None and ready.statuses()["chain-node"] == "waiting"


def test_what_the_person_finished_in_their_terminal_ends_the_problem(ready, monkeypatch):
    ready.install()
    r = ready.runner()
    r._finish(cl.BY_ID["chain-node"], "install", cl.explain(cl.BY_ID["chain-node"], "install", "x", dep=DEP))
    assert ready.row("chain-node")["status"] == "needs_attention"
    ready.type_words(monkeypatch)
    assert ready.row("chain-node")["status"] == "running" and ready.row("chain-node")["problem"] is None


def test_a_failure_that_quotes_words_is_not_kept(ready):
    phrase = " ".join(["abandon"] * 11 + ["about"])
    ready.google.fail_on, ready.google.failure = "services enable", f"ERROR: {phrase}"
    assert ready.install("google-project") == cr.FAILED
    text = "".join(f.read_text() for f in (ready.data / "checklist").iterdir())
    assert "abandon abandon" not in text
    ok(ready.checklist())


def test_an_expired_sign_in_is_said_everywhere_and_goes_away_by_signing_in(ready):
    ready.google.fail_on, ready.google.failure = "services enable", "ERROR: Reauthentication failed. cannot prompt"
    assert ready.install("google-project") == cr.FAILED
    s, g = ready.row("google-project"), ok(cl.home(ready.seams))["google"]
    assert s["problem"]["command"] == cl.SIGN_IN and g["signed_in"] is False and g["problem"]["command"] == cl.SIGN_IN
    os.utime(ready.gcloud / "credentials.db", (time.time() + 60,) * 2)       # they signed in again
    s = ready.row("google-project")
    assert cl.home(ready.seams)["google"]["signed_in"] is True and "sign in" not in str(s["problem"])


def test_one_that_does_not_answer_is_in_place_but_needs_attention(ready, monkeypatch):
    ready.install()
    ready.type_words(monkeypatch)
    ready.status = 503
    real = ga.Apply._verify_version
    monkeypatch.setattr(ga.Apply, "_verify_version", lambda *a, **k: {"how": "verified"})
    assert ready.install("store-index") == cr.FAILED
    s = ready.row("store-index")
    assert s["status"] == "needs_attention" and "in place, but it did not answer" in s["problem"]["what"]
    monkeypatch.setattr(ga.Apply, "_verify_version", real)
    ready.status = 200
    n = len(creates(ready))
    assert ready.install("store-index") == cr.DONE and len(creates(ready)) == n
    assert ready.row("store-index")["status"] == "running"


def _child(home, gcloud, line, after):
    """An install in a process of its own, frozen (or killed) at one gcloud command."""
    os.environ.update(ARANN_HOME=home, CLOUDSDK_CONFIG=gcloud)
    ins.archivist_release = lambda *a, **k: {"version": "1.0.0", "commit": "a" * 40}
    g = Google()

    def hook(cmd):
        if line in cmd:
            open(os.path.join(home, "there"), "w").close()
            if after == "die":
                os.kill(os.getpid(), signal.SIGKILL)
            time.sleep(60)
    g.hook = hook
    r = cr.Runner(DEP, seams=cl.Seams(), run=g.run, doctor=lambda removing=frozenset(): [], say=lambda s: None)
    sys.exit(cr.install(r, "google-project"))


def _start(w, line, after):
    p = multiprocessing.get_context("spawn").Process(target=_child, args=(str(w.home), str(w.gcloud), line, after))
    p.start()
    end = time.time() + 60
    while not (w.home / "there").exists():
        assert time.time() < end and (p.is_alive() or (w.home / "there").exists()), "the child never got there"
        time.sleep(0.05)
    return p


def test_two_starts_at_once_run_one_and_the_page_sees_it(ready, monkeypatch):
    p = _start(ready, "service-accounts create arann-index", "wait")
    try:
        c = ok(ready.checklist())
        assert c["now"]["service"] == "google-project" and c["now"]["step"] == 4 and c["now"]["of"] == 7
        assert c["services"][0]["status"] == "installing" and c["services"][0]["actions"] == []
        monkeypatch.setattr(cr, "LOCK_WAIT", 0.001)
        with pytest.raises(cr.Busy):
            ready.install("google-project")
        assert ok(ready.checklist())["now"] == c["now"] and ready.google.calls == []     # it changed nothing
    finally:
        p.kill()
        p.join()


def test_a_killed_install_is_seen_as_cut_off_and_carries_on(ready):
    p = _start(ready, "service-accounts create arann-index", "die")
    p.join()
    c = ok(ready.checklist())
    assert c["now"] is None and c["services"][0]["status"] == "needs_attention"
    assert "cut off" in c["services"][0]["problem"]["what"] and c["services"][0]["actions"] == ["retry"]
    # Google did make it before the machine went: adopted, because arann's own record says it was making it
    a = ready.archive()
    item = next(i for i in a.base.items if i.id == "sa-index")
    ready.google.made.add(ga.resource_key(list(item.argvs[0])))
    assert ready.install("google-project") == cr.DONE
    assert not any("sa-node" in x or "create arann-node" in x for x in (" ".join(c) for c in creates(ready)))


# ---- the yes is for what was shown ---------------------------------------------------------------------------------------------

def _shown(w, sid):
    return re.fullmatch("plan ([0-9a-f]{16})", w.row(sid)["details"][0]).group(1)


def test_the_plan_that_was_shown_runs_and_another_does_not(ready):
    fp = _shown(ready, "google-project")
    f = ready.data / "arann.yaml"
    was = f.read_text()
    f.write_text(was.replace(f"project: {PROJECT}", "project: another-project-1"))
    assert ready.install("google-project", expect=fp) == cr.FAILED
    s = ready.row("google-project")
    assert ready.google.calls == [] and jr.open_move(ready.data) is None and "since you confirmed" in s["problem"]["what"]
    f.write_text(was)
    assert ready.install("google-project", expect=fp) == cr.DONE


def test_a_plan_that_changes_while_all_runs_stops_there(ready, monkeypatch):
    ready.install()
    ready.type_words(monkeypatch)
    f = ready.data / "arann.yaml"

    def hook(line):
        if "app deploy" in line and "index" in line:                       # while the index goes out, media's place changes
            f.write_text(f.read_text().replace("    node:\n", "    zone: asia-southeast1-b\n    node:\n"))
            plan_media["changed"] = True
    plan_media = {}
    real = cl.fingerprint
    monkeypatch.setattr(cl, "fingerprint", lambda p: real(p) + ("x" if p.row == "media" and plan_media else ""))
    ready.google.hook = hook
    assert ready.install() == cr.FAILED
    assert ready.statuses()["store-index"] == "running" and "since you confirmed" in ready.row("media")["problem"]["what"]
    assert not any("artifacts repositories create" in " ".join(c) for c in ready.google.calls)


def test_the_services_after_founding_are_held_to_what_was_shown_before_their_addresses_were_known(ready, monkeypatch):
    ready.to_media(monkeypatch)
    ready.found()
    ready.back_up()
    ready.all_seams()
    real = ready.seams.services

    def dearer(a, run):
        plan = real(a, run)
        plan.items = [cl.dataclasses.replace(i, monthly_usd=i.monthly_usd + 5) for i in plan.items]
        return plan
    ready.seams.services = dearer
    assert ready.install("intake") == cr.FAILED and "since you confirmed" in ready.row("intake")["problem"]["what"]


def test_an_unfinished_plain_apply_is_named_with_the_way_out(ready):
    a = ready.archive()
    ga.Apply(a.base, data=ready.data, chain_root=ready.data / "chain", ask=lambda t: True).journal()
    assert ready.install("google-project") == cr.FAILED
    assert ready.row("google-project")["problem"]["command"] == "arann apply demo --abandon"
    assert main(["apply", DEP, "--abandon"]) == 0
    assert ready.install("google-project") == cr.DONE


def test_what_a_plain_apply_finished_counts(ready, monkeypatch):
    """An archive installed with `arann apply` shows its services; nothing asks for them again."""
    monkeypatch.setattr(ga.gcpkeys, "deliver", lambda *a, **k: {"secret": "s", "version": "1", "fingerprint": "f"})
    monkeypatch.setattr(ga.gcpkeys, "keystore_payload", lambda *a, **k: b"x")
    a = ready.archive()
    ga.Apply(a.base, data=ready.data, chain_root=ready.data / "chain", ask=lambda t: True, run=ready.google.run,
             say=lambda s: None, doctor=ready.doctor, fetch=lambda u: 200, chain_where="gcp", phrase=lambda: "").run_all()
    st = ready.statuses()
    assert [st[r] for r in cl.BASE] == ["running"] * 5 and st["founding"] == "your_turn"


# ---- the person's words --------------------------------------------------------------------------------------------------------------

def test_no_action_asks_anything_or_takes_words(ready, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a page-started command asked something")
    for name in ("builtins.input", "getpass.getpass"):
        monkeypatch.setattr(name, refuse)
    seen = []
    real = ga.Apply.__init__
    monkeypatch.setattr(ga.Apply, "__init__", lambda self, *a, **k: (seen.append(k.get("phrase")), real(self, *a, **k))[1])
    assert ready.install() == cr.YOUR_TURN and seen and set(seen) == {None}
    src = "".join(open(m.__file__).read() for m in (cl, cr, cf))
    assert "getpass" not in src and "phrase(" not in src.replace("has_phrase(", "") and "mnemonic" not in src.lower()


def test_a_failure_with_the_words_is_told_in_the_step(ready, monkeypatch):
    ready.install()
    monkeypatch.setattr(ga.gcpkeys, "keystore_payload", lambda *a, **k: b"x")

    def wrong(*a, **k):
        raise ga.gcpkeys.KeyError_("these are not this chain's words")
    monkeypatch.setattr(ga.gcpkeys, "deliver", wrong)
    plan = cl.row_plan(ready.archive().base, "chain-node")
    with pytest.raises(ga.ApplyError):
        ga.Apply(plan, data=ready.data, chain_root=ready.data / "chain", ask=lambda t: True, run=ready.google.run,
                 say=lambda s: None, doctor=ready.doctor, chain_where="gcp", phrase=lambda: "").run_all()
    s = ready.row("chain-node")
    assert s["status"] == "your_turn" and "not this chain's words" in s["your_turn"]["why"]


def test_the_backup_conversation_asks_for_a_folder_and_a_yes_never_for_words(w):
    w.sign_in()
    r = w.runner()
    assert cr.guide_backup(r, ask=lambda q: pytest.fail(q), arann=lambda a: pytest.fail(str(a))) == cr.YOUR_TURN
    w.make_chain()
    asked, ran = [], []

    def arann(argv):
        ran.append(argv)
        if argv[2] == "target":
            (w.data / "backup").mkdir(exist_ok=True)
            (w.data / "backup" / "target.json").write_text(json.dumps({"path": argv[3]}))
        else:
            w.back_up()
        return 0
    answers = iter(["/Volumes/Keys", "no", "yes"])
    ask = lambda q: asked.append(q) or next(answers)  # noqa: E731
    assert cr.guide_backup(w.runner(), ask=ask, arann=arann) == cr.YOUR_TURN
    assert w.statuses()["google-project"] == "not_installed" and not cl._keys_kept(w.archive())
    assert cr.guide_backup(w.runner(), ask=ask, arann=arann) == cr.DONE
    assert ran == [["backup", DEP, "target", "/Volumes/Keys"], ["backup", DEP, "now"], ["backup", DEP, "now"]]
    assert cl._keys_kept(w.archive()) and not any("type" in q.lower() for q in asked)


class Disk:
    """A plain USB disk, and macOS's hdiutil: what it was asked for, and which box is open where."""

    def __init__(self, tmp_path, monkeypatch, fails=()):
        self.usb, self.vols, self.data = (tmp_path / x for x in ("NO NAME", "Volumes", "data"))
        for d in (self.usb, self.vols, self.data):
            d.mkdir(exist_ok=True)
        self.image, self.volume = (self.usb / "home-keys.sparseimage").resolve(), self.vols / "home-keys"
        self.fails, self.ran, self.said, self.asked, self.open = fails, [], [], [], None

    def run(self, argv):
        self.ran.append(argv[1])
        assert argv[0] == "hdiutil" and not any("pass" in str(x).lower() for x in argv)      # never on a command line
        if argv[1] in self.fails:
            return types.SimpleNamespace(returncode=1)
        if argv[1] == "create":
            assert "AES-256" in argv
            Path(argv[-1] + ".sparseimage").write_text("")
        elif argv[1] == "attach":
            self.volume.mkdir()
            self.open = Path(argv[2])
        return types.SimpleNamespace(returncode=0)

    def eject(self):
        self.volume.rmdir()
        self.open = None

    def ask(self, *answers):
        left = iter(answers)
        return lambda q: self.asked.append(q) or next(left)

    def seam(self, *answers):
        return dict(ask=self.ask(*answers), say=self.said.append, run=self.run,
                    is_open=lambda image, volume: self.open == image and volume == self.volume)

    def box(self, *answers, folder=None, **over):
        return cr.locked_box("home", str(folder or self.usb), data=self.data,
                             **{**self.seam(*answers), "volumes": self.vols, "mac": True, "encrypted": lambda p: (False, ""),
                                "apart": lambda *a, **k: 1, **over})

    def target(self):
        (self.data / "backup" / "target.json").write_text(json.dumps({"path": str(self.volume)}))


@pytest.fixture
def usb(tmp_path, monkeypatch):
    return Disk(tmp_path, monkeypatch)


def test_a_plain_disk_is_offered_a_locked_box_and_later_only_opened(usb):
    assert usb.box("yes") == str(usb.volume) and usb.ran == ["create", "attach"] and "password" in usb.asked[0]
    usb.target()
    assert cl.bk.read_box(usb.data) == {"image": str(usb.image), "volume": str(usb.volume)}
    assert usb.box() == str(usb.volume) and usb.ran == ["create", "attach"]          # open already: nothing to ask or do
    usb.eject()
    assert usb.box() == str(usb.volume) and usb.ran == ["create", "attach", "attach"]


@pytest.mark.parametrize("over", [{"mac": False}, {"encrypted": lambda p: (True, "")}])
def test_no_box_is_offered_where_none_is_needed(usb, over):
    assert usb.box(**over) == str(usb.usb) and not usb.ran and not usb.said


def test_no_box_is_put_in_icloud_also_through_a_link(usb, tmp_path):
    cloud = tmp_path / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
    cloud.mkdir(parents=True)
    (tmp_path / "link").symlink_to(cloud)
    for folder in (cloud, tmp_path / "link"):
        assert usb.box(folder=folder) == str(folder)
    assert not usb.ran and not list(cloud.iterdir())


def test_a_disk_that_may_not_be_the_target_is_refused_before_a_password_is_chosen(usb):
    def same(*a, **k):
        raise cl.bk.BackupError("on the same physical disk")
    assert usb.box(apart=same) is None and not usb.ran and usb.said == ["on the same physical disk"]


@pytest.mark.parametrize("answer,fails,ran", [("no", (), []), ("yes", ("create",), ["create"]),
                                              ("yes", ("attach",), ["create", "attach"])])
def test_a_box_refused_not_made_or_not_opened_is_no_folder(usb, answer, fails, ran):
    usb.fails = fails
    assert usb.box(answer) is None and usb.ran == ran and usb.said


def test_another_disk_with_the_boxs_name_is_never_taken_for_it(usb):
    usb.volume.mkdir()
    usb.image.write_text("")
    assert usb.box() is None and not usb.ran and "Eject it" in usb.said[0]


def test_a_closed_box_is_opened_again_for_the_next_copy(usb, tmp_path):
    usb.box("yes")
    usb.target()
    usb.eject()
    with pytest.raises(cl.bk.BackupError, match="home-keys.sparseimage\\) is closed.*arann install home keys-backup"):
        cl.bk.preflight(data=usb.data, deployment="home")
    assert cr.reopen_box(usb.data, **usb.seam()) and usb.volume.is_dir()
    usb.eject()
    moved = tmp_path / "other name"                                                 # the disk came back under another name
    usb.usb.rename(moved)
    assert not cr.reopen_box(usb.data, **usb.seam("")) and "was not found" in usb.said[-1]
    assert cr.reopen_box(usb.data, **usb.seam(str(moved).replace(" ", "\\ ")))
    assert cl.bk.read_box(usb.data)["image"] == str(moved / "home-keys.sparseimage")


def test_a_box_nobody_can_open_and_a_renamed_one_each_say_the_way_on(usb):
    usb.box("yes")
    usb.target()
    usb.eject()
    usb.fails = ("attach",)
    assert not cr.reopen_box(usb.data, **usb.seam()) and "rename home-keys.sparseimage" in usb.said[-1]
    usb.fails = ()
    assert not cr.reopen_box(usb.data, **{**usb.seam(), "is_open": lambda i, v: False}) and "under another name" in usb.said[-1]


def test_a_target_in_no_box_opens_nothing(usb):
    assert cr.reopen_box(usb.data, **usb.seam()) and not usb.ran


@pytest.mark.parametrize("typed", ["/Volumes/NO NAME", "/Volumes/NO\\ NAME", "'/Volumes/NO NAME'", " /Volumes/NO\\ NAME "])
def test_a_folder_is_read_as_typed_quoted_or_dragged(typed):
    assert cr.as_typed(typed) == "/Volumes/NO NAME"


def test_an_image_kept_in_icloud_is_never_the_target(tmp_path, monkeypatch):
    monkeypatch.setattr(cl.bk.sys, "platform", "darwin")
    monkeypatch.setattr(cl.bk, "_dev_node", lambda p: "/dev/disk9s1")
    monkeypatch.setattr(cl.bk, "_image_for", lambda dev: {"image-path": f"{tmp_path}/Mobile Documents/x.sparseimage"})
    with pytest.raises(cl.bk.BackupError, match="iCloud"):
        cl.bk.check_target(tmp_path, data=tmp_path, probe=lambda p: (True, ""))


def test_the_conversation_uses_the_box_closes_a_refused_one_and_opens_it_for_the_next_copy(w):
    w.sign_in()
    w.make_chain()
    ran, did = [], []
    run = lambda argv: did.append(argv) or types.SimpleNamespace(returncode=0)  # noqa: E731
    box = lambda name, folder, **kw: f"/Volumes/{name}-keys"  # noqa: E731
    assert cr.guide_backup(w.runner(), ask=lambda q: "/Volumes/NO NAME", arann=lambda a: ran.append(a) or 1, box=box, run=run) \
        == cr.FAILED
    assert ran == [["backup", DEP, "target", f"/Volumes/{DEP}-keys"]] and did == [["hdiutil", "detach", f"/Volumes/{DEP}-keys"]]
    (w.data / "backup").mkdir(exist_ok=True)
    (w.data / "backup" / "target.json").write_text(json.dumps({"path": f"/Volumes/{DEP}-keys"}))
    no = lambda q: pytest.fail(q)  # noqa: E731
    shut = lambda data, **kw: False  # noqa: E731
    assert cr.guide_backup(w.runner(), ask=lambda q: "no", arann=no, reopen=shut) == cr.FAILED
    ran.clear()                                             # the disk or its password is gone: another one is taken
    say = iter(["yes", "/Volumes/NEW"])
    cr.guide_backup(w.runner(), ask=lambda q: next(say), arann=lambda a: ran.append(a) or 1, box=box, run=run, reopen=shut)
    assert ran == [["backup", DEP, "target", f"/Volumes/{DEP}-keys"]]
    ran.clear()
    copy = lambda a: ran.append(a) or w.back_up() or 0  # noqa: E731
    assert cr.guide_backup(w.runner(), ask=lambda q: "yes", arann=copy, reopen=lambda data, **kw: True) == cr.DONE
    assert cr.guide_backup(w.runner(), ask=no, arann=copy, reopen=lambda data, **kw: True) == cr.DONE    # asked once only
    assert ran == [["backup", DEP, "now"]] * 2


def test_a_chain_with_a_sudo_key_of_its_own_is_told_so(w):
    w.make_chain(authority="split")
    with pytest.raises(cl.ChecklistError, match="one key for both"):
        cr.guide_backup(w.runner(), ask=lambda q: "", arann=lambda a: 0)


# ---- update and back -------------------------------------------------------------------------------------------------------------------

@pytest.fixture
def running(w, monkeypatch):
    w.to_media(monkeypatch)
    w.found()
    w.back_up()
    w.all_seams()
    assert w.install() == cr.DONE
    w.release["version"] = "1.1.0"
    return w


def test_a_new_release_offers_an_update_where_there_is_a_way_to_make_it(running):
    c = ok(running.checklist())
    st = {s["id"]: s["status"] for s in c["services"]}
    assert st["store-index"] == st["media"] == st["console"] == "update_ready" and st["chain-node"] == "running"
    s = next(s for s in c["services"] if s["id"] == "console")
    assert (s["version"], s["latest"], s["actions"]) == ("1.0.0", "1.1.0", ["update", "open"])
    assert cl.home(running.seams)["deployments"][0]["updates"] == 7


def test_update_then_back_then_update_again(running):
    assert running.update("console") == cr.DONE
    s = running.row("console")
    assert s["status"] == "running" and s["version"] == "1.1.0" and s["actions"] == ["open", "rollback"]
    assert running.rollback("console") == cr.DONE and ("rollback", "console", "the one before") in running.kit.did
    assert "rollback" not in running.row("console")["actions"]
    with pytest.raises(cl.ChecklistError, match="no rollback"):
        running.rollback("console")


def test_update_all_takes_every_ready_service_and_never_the_chain(running):
    running.seams.chain = FakeChain()
    running.release_found("1.1.0", chain_upgrade={"from": "b" * 40, "to": "c" * 40})
    running.kit.did.clear()
    assert running.update() == cr.DONE
    assert {x[1] for x in running.kit.did} == {"relay", "toolbox-session", "console"}
    st = running.statuses()
    assert st.pop("chain-upgrade") == "update_ready" and set(st.values()) == {"running"}


def test_the_chain_upgrade_runs_only_as_it_was_shown_one_step_a_click(running):
    running.seams.chain = up_ = FakeChain()
    running.release_found("1.1.0", chain_upgrade={"from": "b" * 40, "to": "c" * 40})
    go = lambda expect: cr.update(running.runner(), "chain-upgrade", [], expect=expect)  # noqa: E731
    for wrong in (None, "6" * 16):
        with pytest.raises(cl.ChecklistError, match="as it was shown"):
            go(wrong)
    assert up_.did == [] and running.row("chain-upgrade")["status"] == "update_ready"
    up_.fail = "it broke, and your chain runs its old rules"
    assert go(up_.plan) == cr.FAILED
    s = running.row("chain-upgrade")
    assert (s["status"], s["retry"], s["stage"]) == ("needs_attention", "update", "prepare")
    assert "old rules" in s["problem"]["what"] and "still serving" not in s["problem"]["lost"]
    up_.fail = None
    assert go(up_.plan) == cr.DONE and up_.did == ["prepare"]      # one click, one step
    assert up_.during["interrupts"] == "Your chain keeps running." and running.row("chain-upgrade")["stage"] == "upgrade"
    assert "It did prepare" in json.dumps(running.checklist())
    assert go(up_.plan) == cr.DONE and "chain-upgrade" not in running.statuses()
    with pytest.raises(cl.ChecklistError):
        cr.update(running.runner(), "media", [], expect=up_.plan)


def test_a_failed_update_says_the_old_version_serves_and_can_be_tried_again(running, monkeypatch):
    def broken(a, row, say):
        raise RuntimeError("media revision r2 is not Ready (False); it got NO traffic")
    mover = running.seams.movers["media"]
    monkeypatch.setattr(mover, "update", broken, raising=False)
    assert running.update("media") == cr.FAILED
    s = running.row("media")
    assert s["status"] == "needs_attention" and "still serving" in s["problem"]["lost"] and s["actions"][0] == "retry"
    monkeypatch.undo()
    assert ins.read(running.data)["services"]["media"]["version"] == "1.0.0"


def test_a_newer_signed_release_moves_the_archivist_first_and_an_unsigned_one_never(running):
    running.release_found("1.2.0", signed=False)
    assert running.row("media")["latest"] == "1.1.0"
    running.release_found("1.2.0")
    running.kit.did.clear()
    assert running.update("media") == cr.DONE
    assert running.moves == ["1.2.0", ["update", DEP, "media", "--yes"]] and running.kit.did == []


def test_nothing_to_update_is_said(running):
    running.update()
    with pytest.raises(cl.ChecklistError, match="no update to do"):
        running.update("media")
    assert running.update() == cr.DONE


# ---- the engine's own mover -----------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("sid,how", [("store-index", "appengine_index"), ("media", "cloudrun_media")])
def test_the_engines_way_back_is_what_served_before_the_first_try_and_is_never_empty(running, monkeypatch, sid, how):
    serving, answers, tries = ["one"], [False], []

    class Fake:
        here = {"version": "1.1.0", "commit": "c"}

        def __init__(self, **kw):
            self.moved = []

        def run(self, argv):
            if not answers[0]:
                return 1, "ERROR: later"
            return (0, serving[0]) if argv[1] == "app" else (
                0, json.dumps({"status": {"traffic": [{"revisionName": serving[0], "percent": 100}]}}))

        def put_back(self):
            return []

    def move(self, entry):
        tries.append(1)
        if len(tries) == 1:                                    # cut off after the traffic moved
            serving[0] = "two"
            raise KeyboardInterrupt
        return False
    setattr(Fake, how, move)
    monkeypatch.setattr(up, "Converge", Fake)
    mover, row = cr.EngineMover(checkout=lambda: {"version": "1.1.0", "commit": "c", "dirty": False}), cl.BY_ID[sid]
    with pytest.raises(cl.ChecklistError, match="no way back"):
        mover.update(running.archive(), row, lambda s: None)
    assert not tries and not cl.Records(running.data).of("moving", sid)
    answers[0] = True
    with pytest.raises(KeyboardInterrupt):
        mover.update(running.archive(), row, lambda s: None)
    back = mover.update(running.archive(), row, lambda s: None)
    assert (back["back"], back["to"]) == ("one", "two")


def test_the_index_moves_and_goes_back_through_the_upgrade_code(running, monkeypatch):
    calls = []

    class Fake:
        here = {"version": "1.1.0", "commit": "c"}

        def __init__(self, **kw):
            self.moved = []

        def run(self, argv):
            return (0, "a\n") if argv[1] == "app" else (0, '{"status": {"traffic": [{"revisionName": "a", "percent": 100}]}}')

        def appengine_index(self, entry):
            calls.append(("index", entry["version"]))
            self.moved.append({"kind": "appengine", "service": "index", "to": "b", "back": "a", "project": PROJECT,
                               "entry": {}})
            return True

        def cloudrun_media(self, entry):
            self.moved.append({"kind": "cloudrun", "service": "media", "to": "b", "back": "a"})
            raise up.UpgradeError("media broke")

        def put_back(self):
            calls.append(("back", self.moved[-1]["back"]))
            return [f"{self.moved[-1]['service']} → a"]
    monkeypatch.setattr(up, "Converge", Fake)
    mover = cr.EngineMover(checkout=lambda: {"version": "1.1.0", "commit": "c", "dirty": False})
    a = running.archive()
    back = mover.update(a, cl.BY_ID["store-index"], lambda s: None)
    assert back["back"] == "a" and calls == [("index", "1.0.0")]
    cl.Records(running.data).put("back", "store-index", {"how": back})      # it can be kept
    mover.rollback(a, cl.BY_ID["store-index"], back, lambda s: None)
    assert calls[-1] == ("back", "a")
    with pytest.raises(cl.ChecklistError, match="media broke; put back: media → a"):
        mover.update(a, cl.BY_ID["media"], lambda s: None)
    dirty = cr.EngineMover(checkout=lambda: {"version": "1.1.0", "commit": "c", "dirty": True})
    with pytest.raises(cl.ChecklistError, match="in no release"):
        dirty.update(a, cl.BY_ID["media"], lambda s: None)


# ---- a new archive ----------------------------------------------------------------------------------------------------------------------------

def test_new_writes_settings_and_nothing_else(w, monkeypatch):
    a = w.archive()
    assert {s.where for s in a.manifest.services} == {"gcp"} and a.settings.project == PROJECT
    assert cl._names(w.home) == [DEP] and w.google.calls == []
    assert ok(w.checklist())["activity"] == [] or "was set up" in w.checklist()["activity"][-1]["text"]


@pytest.mark.parametrize("name, project, region, why", [
    ("../up", "good-project-1", "asia-southeast1", "small letters"), ("demo\n", "good-project-1", "asia-southeast1", "small"),
    ("-x", "good-project-1", "asia-southeast1", "small"), ("a;rm -rf", "good-project-1", "asia-southeast1", "small"),
    ("a" * 42, "good-project-1", "asia-southeast1", "at most 41"), ("", "good-project-1", "asia-southeast1", "small"),
    ("fine", "Bad Project", "asia-southeast1", "project ID"), ("fine", "good-project-1\n", "asia-southeast1", "project ID"),
    ("fine", "good-project-1", "mars; ls", "region"), ("fine", "good-project-1", "asia-southeast1\n", "region"),
    ("a" * 40, "p" * 30, "asia-southeast1", "63"), (DEP, "good-project-1", "asia-southeast1", "already"),
    ("fine", PROJECT, "asia-southeast1", "project of its own"), ("_arann", "good-project-1", "asia-southeast1", "small"),
])
def test_a_name_project_or_region_that_is_not_right_makes_nothing(w, name, project, region, why):
    before = sorted(p.name for p in w.home.iterdir())
    with pytest.raises(cl.ChecklistError, match=why):
        cr.new(name, project, region, root=w.home)
    assert sorted(p.name for p in w.home.iterdir()) == before


# ---- the commands and their exit codes ------------------------------------------------------------------------------------------------------------

def test_exit_codes_from_the_command_line(w, monkeypatch, capsys):
    made = cr.Runner
    monkeypatch.setattr(cr, "Runner", lambda dep: made(dep, seams=w.seams, run=w.google.run, doctor=w.doctor,
                                                       sleep=lambda s: None, fetch=lambda u: 200))
    assert main(["install", DEP, "--all", "--yes"]) == 3
    w.sign_in()
    assert main(["install", DEP, "google-project"]) == 2 and w.google.calls == []            # no yes, nothing run
    assert main(["install", DEP, "--yes"]) == 2 and main(["install", DEP, "media", "--all", "--yes"]) == 2
    assert main(["install", DEP, "google-project", "--yes"]) == 0
    assert main(["install", DEP, "keys-backup", "--yes"]) == 3
    assert main(["install", DEP, "media", "--yes"]) == 1
    assert main(["install", DEP, "no-such; ls", "--yes"]) == 1 and main(["update", DEP, "media", "--yes"]) == 1
    assert main(["rollback", DEP, "media", "--yes"]) == 1 and main(["update", DEP, "--all", "--yes"]) == 0
    assert main(["install", "nobody", "--all", "--yes"]) == 1 and main(["checklist", "nobody", "--json"]) == 1
    w.google.fail_on = "projects describe"                    # one lost answer: asked again, and well
    assert main(["install", DEP, "google-project", "--yes"]) == 0
    google = w.google.run
    monkeypatch.setattr(w.google, "run", lambda argv: (1, "ERROR: down") if "describe" in argv else google(argv))
    assert main(["install", DEP, "google-project", "--yes"]) == 1
    monkeypatch.setattr(w.google, "run", google)
    assert main(["new", "second", "--project", "second-project", "--region", "europe-west1"]) == 2
    assert main(["new", "second", "--project", "second-project", "--region", "europe-west1", "--yes"]) == 0
    for argv in (["install", "../x", "--all", "--yes"], ["checklist", "a b"], ["new", "UP", "--project", "p", "--region", "r"]):
        with pytest.raises(SystemExit):
            main(argv)
    assert main(["init", "here"]) == 0 and main(["checklist", "here"]) == 1
    assert "runs on this computer" in capsys.readouterr().err


def test_apply_only_runs_one_service_in_the_persons_terminal(ready, monkeypatch, capsys):
    ready.install()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda q="": "no")
    monkeypatch.setattr(ga.gcpdoctor, "checks", lambda *a, **k: [])
    assert main(["apply", DEP, "--only", "chain-node"]) == 1
    out = capsys.readouterr()
    assert "[5/7]" in out.out and "you said no" in out.err                   # the same apply, at the item that waited
    assert main(["apply", DEP, "--only", "nothing"]) == 1


def test_a_live_look_is_recorded_when_asked_for(ready):
    ready.install("google-project")
    run = ready.google.run
    ready.google.run = lambda argv: (0, "DELETE_REQUESTED") if "lifecycleState" in " ".join(argv) else run(argv)
    cr.look_all(ready.runner())
    assert ready.row("google-project")["status"] == "needs_attention"
    ready.google.run = run
    cr.look_all(ready.runner())
    s = ready.row("google-project")
    assert s["status"] == "running" and any("ACTIVE" in x for x in s["details"])


def test_one_silence_is_asked_about_twice(ready):
    ready.install("google-project")
    ready.google.fail_on = "projects describe"
    cr.look_all(ready.runner())
    assert ready.row("google-project")["status"] == "running"


def checks(w):
    return {r["service"]: r for r in w.archive().records.read()["checks"]}


def test_the_time_of_the_last_check_is_the_oldest_one(running):
    assert "chain-node" not in checks(running) and running.checklist()["checked_at"] is None      # placed, and never asked
    cr.look_all(running.runner())
    c = ok(running.checklist())
    assert c["checked_at"] == min(r["at"] for r in checks(running).values())
    old = "2026-01-01T00:00:00+00:00"
    running.archive().records.put("checks", "relay", {"ok": True, "said": "x", "at": old})
    assert running.checklist()["checked_at"] == old and cl.home(running.seams)["deployments"][0]["checked_at"] == old
    cr.look_all(running.runner())
    assert ok(running.checklist())["checked_at"] > old
    running.archive().records.put("checks", "relay", None)                 # one was never asked: nothing can be said
    assert running.checklist()["checked_at"] is None


def test_a_service_that_stopped_is_found_by_the_check(running):
    running.status, running.google.watcher = 503, "failed"
    assert set(running.statuses().values()) == {"running", "update_ready"}
    cr.look_all(running.runner())
    got = running.statuses()
    assert (got["store-index"], got["processor-watcher"]) == ("needs_attention", "needs_attention")
    assert cl.home(running.seams)["deployments"][0]["state"] == "needs_attention"


def test_a_check_while_offline_blames_no_service(running):
    before = running.archive().records.read()

    def off(url):
        raise OSError("nodename nor servname provided")
    with pytest.raises(cl.ChecklistError, match="online"):
        cr.look_all(running.runner(fetch=off, run=lambda argv: (1, "ERROR: gcloud crashed (ConnectionError)")))
    assert running.archive().records.read() == before


def test_an_expired_sign_in_is_said_once_and_ends_with_the_next_one(running):
    gone = ("ERROR: (gcloud.x) There was a problem refreshing your current auth tokens: invalid_grant\nPlease run:\n"
            "  $ gcloud auth login\nto select an already authenticated account to use.")
    os.utime(running.gcloud / "credentials.db", (1, 1))
    with pytest.raises(cl.ChecklistError, match="sign in again"):
        cr.look_all(running.runner(run=lambda argv: (1, gone)))
    got = running.statuses()
    assert [k for k, v in got.items() if v == "needs_attention"] == ["google-project"]
    assert "sign in again" in running.row("google-project")["problem"]["what"]
    assert cl.home(running.seams)["google"]["signed_in"] is False
    cr.look_all(running.runner())
    assert running.archive().records.read()["problems"] == [] and "needs_attention" not in running.statuses().values()


def test_a_check_never_stands_in_the_way_and_stops_when_something_else_happens(running):
    r = running.runner()
    seen = []

    def ask(row):
        with cr.one_action(r.rec):                                         # an install could start at this moment
            seen.append(row.id)
            if len(seen) == 3:
                r.rec.say("something else")
                r.rec.change(lambda b: b.update(now={"service": "media", "verb": "update"}))
        return False, "in the middle of it"
    r.ask = ask
    with pytest.raises(cr.Busy):
        cr.look_all(r)
    # the first two were silent by themselves; the one asked while something else ran is not blamed
    assert {p["service"] for p in r.rec.read()["problems"]} == {seen[0]} and len(seen) == 4


def test_a_check_does_not_start_while_an_action_runs(running):
    r = running.runner(run=lambda argv: pytest.fail("asked"))
    with cr.one_action(r.rec), pytest.raises(cr.Busy):
        cr.look_all(r)


@pytest.mark.parametrize("sid", ["google-project", "media", "intake", "processor-watcher", "relay"])
def test_no_install_runs_beside_an_upgrade_and_none_locks_itself_out(w, monkeypatch, sid):
    w.sign_in()
    w.keep_keys()
    w.all_seams()
    if sid != "google-project":
        w.to_media(monkeypatch)
        w.found()
        w.back_up()
        if sid == "media":
            gcpplace.path(w.data).unlink()                                 # only its last step is left: where things run
        for before in {"relay": ["intake"], "processor-watcher": ["intake", "relay"]}.get(sid, []):
            assert w.install(before) == cr.DONE
    calls = len(w.google.calls), list(w.kit.did)
    with up.upgrade_lock(w.data):
        assert w.install(sid) == cr.FAILED
    assert (len(w.google.calls), w.kit.did) == calls
    assert "another upgrade of this deployment is running" in w.row(sid)["problem"]["what"]
    assert w.install(sid) == cr.DONE


def test_new_keys_after_the_last_backup_do_not_put_a_running_archive_back_in_setup(running):
    (running.data / "keys" / "ring.json").write_text('{"new": 1}')
    line = ok(cl.home(running.seams))["deployments"][0]
    assert (line["state"], line["services_well"], line["to_do"]) == ("well", 14, 1)
    row = running.row("founding")
    assert row["status"] == "your_turn" and row["your_turn"]["command"] == f"arann install {DEP} keys-backup"
    running.back_up()
    assert cl.home(running.seams)["deployments"][0]["to_do"] == 0
    # but an archive that is not finished is still being set up
    (running.data / "keys" / "ring.json").write_text('{"new": 2}')
    (running.data / "founding.json").write_text("{}")
    line = cl.home(running.seams)["deployments"][0]
    assert (line["state"], line["to_do"]) == ("setting_up", 0)


def test_an_update_of_the_archivist_itself_says_so(running):
    running.release_found("1.2.0")
    assert running.update("store-index") == 0 and running.moves[0] == "1.2.0"
    said = running.checklist()["activity"][0]["text"]
    assert said.startswith("The Archivist moved to 1.2.0, took") and "index" not in said


def test_nothing_kept_holds_the_nodes_address_as_a_command_or_a_key(running):
    for f in (running.data / "checklist").iterdir():
        assert not cl.keyscan.has_phrase(f.read_text())
    assert IP not in " ".join(a["text"] for a in running.checklist()["activity"])


# ---- what a yes covers ---------------------------------------------------------------------------------------------

def test_an_update_says_whether_the_archivist_itself_moves_first(running):
    assert running.row("media")["update"]["archivist"] is None            # this Archivist is that release already
    running.release_found("1.2.0", release={"signed": True, "breaking": True, "migrations": ["x"]})
    got = running.row("media")["update"]
    assert got == {"archivist": {"from": "1.1.0", "to": "1.2.0"}, "breaking": True, "migrations": True,
                   "chain_write": False, "reversible": True}


def test_all_is_refused_when_any_plan_changed_since_it_was_shown(ready):
    before = creates(ready)
    with pytest.raises(cl.ChecklistError, match="changed since it was shown"):
        cr.install(ready.runner(), None, expect="0" * 16)
    assert creates(ready) == before
    shown = ready.checklist()["plan"]
    assert cr.install(ready.runner(), None, expect=shown) in (cr.DONE, cr.YOUR_TURN)


def test_an_update_to_another_release_than_the_one_shown_is_refused(running):
    running.release_found("1.1.0")
    with pytest.raises(cl.ChecklistError, match="1.1.0 now, not 1.0.9"):
        cr.update(running.runner(), "media", ["update"], to="1.0.9")


def test_a_go_back_that_failed_is_what_try_again_repeats(running, monkeypatch):
    running.release_found("1.1.0")
    running.archive().records.put("back", "media", {"how": {"x": "y"}})
    running.archive().records.put("problems", "media", {**cl.problem("a", "b", "c"), "verb": "rollback", "at": cl._iso_now()})
    row = running.row("media")
    assert (row["retry"], row["actions"][0]) == ("rollback", "retry") and "update" in row["actions"] and row["update"]
    assert cr._one([row], "media", "rollback") is row
    running.archive().records.put("back", "media", None)            # it went back, and then did not answer: only a look
    assert running.row("media")["retry"] == "install"


def test_a_yes_to_a_kit_row_is_a_yes_to_what_the_kit_says_it_makes(ready, monkeypatch):
    ready.type_words(monkeypatch)
    assert ready.install() == cr.YOUR_TURN
    ready.found()
    ready.back_up()
    ready.all_seams()
    plan = ready.row("console")["plan"]
    assert plan
    ready.kit.describe = lambda a, row: {"makes": ["something else"], "monthly_usd": 1.0}
    assert ready.row("console")["plan"] != plan
    for sid in ("intake", "relay", "processor-watcher", "toolbox-session"):
        assert ready.install(sid) == cr.DONE
    assert ready.install("console", expect=plan) == cr.FAILED and ("install", "console") not in ready.kit.did
    assert ready.install("console", expect=ready.row("console")["plan"]) == cr.DONE


def test_a_yes_is_refused_where_there_is_nothing_to_compare_it_with(ready):
    with pytest.raises(cl.ChecklistError, match="no plan to compare"):
        ready.install("keys-backup", expect="0" * 16)


def test_nothing_installs_while_the_archive_is_paused(ready, monkeypatch):
    from arann import gcppause
    before = creates(ready)
    monkeypatch.setattr(gcppause, "state", lambda data: {"state": "paused"})
    assert ready.install("google-project") == cr.FAILED
    assert creates(ready) == before and "is paused" in "".join(ready.said)


def test_an_install_by_the_kit_and_an_update_wait_for_an_upgrade_in_the_terminal(running):
    seen = []

    def held(*_a, **_k):
        with pytest.raises(Exception):
            with up.upgrade_lock(running.data):
                pass
        seen.append(1)
    real = running.kit.update
    running.kit.update = lambda a, row, say: (held(), real(a, row, say))[1]
    assert running.update("relay") == cr.DONE and seen == [1]
    real_in = running.kit.install
    running.kit.install = lambda a, row, say: (held(), real_in(a, row, say))[1]
    body = json.loads((running.data / "installed.json").read_text())
    del body["services"]["selfhost-relay"]
    (running.data / "installed.json").write_text(json.dumps(body))
    assert running.install("relay") == cr.DONE and seen == [1, 1]


def test_a_service_kept_in_a_code_book_is_not_moved_from_here(running, monkeypatch):
    monkeypatch.setattr(cr, "system_view", lambda a: {"ledger": {"media"}, "local": set()})
    with pytest.raises(cl.ChecklistError, match="code book"):
        cr.EngineMover()._ours(running.archive(), cl.BY_ID["media"])


def test_the_intake_is_well_only_while_the_media_server_is_open_and_the_pair_while_the_watcher_runs(running):
    r = running.runner()
    assert r.look(cl.BY_ID["intake"])[0] and r.look(cl.BY_ID["processor-watcher"])[0]
    running.google.invokers["media"].discard("allUsers")
    ok, said = r.look(cl.BY_ID["intake"])
    assert not ok and "cannot reach your files" in said
    running.google.watcher = "failed"
    ok, said = r.look(cl.BY_ID["processor-watcher"])
    assert not ok and "watcher on the chain node is failed" in said


# ---- `arann upgrade` on an archive whose services all run on Google Cloud ------------------------------------------------

def _in_process(w, monkeypatch, calls):
    made = cr.Runner
    monkeypatch.setattr(cr, "Runner", lambda dep: made(dep, seams=w.seams, run=w.google.run, doctor=w.doctor,
                                                       sleep=lambda s: None, fetch=lambda u: 200))

    def call(argv):
        calls.append(argv[3:])
        return main(argv[3:])
    return call


def test_a_whole_update_moves_every_service_the_way_the_page_does(running, monkeypatch):
    m, calls = cl.Archive.open(DEP, running.seams).manifest, []
    assert cr.up.on_google(m) and cr.up.system_view(m)["ledger"] == set()     # and no toolbox on this computer is asked
    call = _in_process(running, monkeypatch, calls)
    ours = {n: e for n, e in ins.read(running.data)["services"].items() if e["source"] == "archivist"}
    assert set(ours) >= {"index", "media", "intake", "processor", "watcher"} and {e["version"] for e in ours.values()} == {"1.0.0"}
    assert cr.up.through_the_list(m, to="1.1.0", call=call) == {"applied": True}
    assert calls == [["update", DEP, "--all", "--yes", "--to", "1.1.0"]] and set(running.statuses().values()) == {"running"}
    after = ins.read(running.data)["services"]
    assert {after[n]["version"] for n in ours} == {"1.1.0"}
    with pytest.raises(cr.up.UpgradeError, match="not every service was updated"):
        cr.up.through_the_list(m, to="1.1.0", call=lambda argv: 1)
    with pytest.raises(cr.up.UpgradeError, match="still run"):                    # it says it is done, and nothing moved
        cr.up.through_the_list(m, to="1.2.0", call=lambda argv: 0)
    with cr.one_action(cl.Records(running.data)), pytest.raises(cr.up.Locked):        # another job runs: it waited, not failed
        cr.up.through_the_list(m, to="1.1.0", call=call)


def test_update_all_tries_a_failed_one_again_and_never_ends_well_without_it(running, monkeypatch):
    mover = running.seams.movers["index"] if "index" in running.seams.movers else running.seams.movers["store-index"]

    def broken(a, row, say):
        raise RuntimeError("no")
    with monkeypatch.context() as p:
        p.setattr(mover, "update", broken, raising=False)
        assert running.update() == cr.FAILED and running.update() == cr.FAILED          # not skipped the second time
    assert running.row("store-index")["status"] == "needs_attention"
    assert running.update() == cr.DONE and set(running.statuses().values()) == {"running"}
    assert ins.read(running.data)["services"]["index"]["version"] == "1.1.0"


def test_update_all_takes_a_service_that_was_found_silent(running):
    running.runner().rec.put("problems", "media", {**cl.explain(cl.BY_ID["media"], "install", f"{cl.NOT_ANSWERING} (x)", dep=DEP),
                                                   "verb": "install", "at": cl._iso_now()})
    assert running.row("media")["status"] == "needs_attention"
    assert running.update() == cr.DONE and ins.read(running.data)["services"]["media"]["version"] == "1.1.0"


def test_update_all_on_a_paused_archive_is_refused(running, monkeypatch):
    from arann import gcppause
    monkeypatch.setattr(gcppause, "state", lambda data: {"state": "paused"})
    with pytest.raises(cl.ChecklistError, match="arann resume"):
        running.update()


def test_only_the_archivist_behind_is_moved_too(running):
    assert running.update() == cr.DONE
    running.release["version"] = "1.0.5"
    running.release_found("1.1.0")
    running.moves.clear()
    assert running.update() == cr.DONE and running.moves[0] == "1.1.0"


def test_the_pages_own_check_neither_puts_an_automatic_update_off_nor_forgets_that_the_last_failed(running, monkeypatch):
    m = cl.Archive.open(DEP, running.seams).manifest
    monkeypatch.setattr(cr.up, "feed_check", lambda *a, **k: {})
    monkeypatch.setattr(cr.up, "fetch_tags", lambda run: None)
    running.release_found("1.1.0", last_auto={"outcome": "failed"})
    assert main(["upgrade", DEP, "--check", "--unattended", "--json"]) == 0
    assert cr.up.read_check(running.data)["last_auto"] == {"outcome": "failed"} and cr.up.due(running.data)
    assert cr.up.daily(m) and not cr.up.due(running.data) and cr.up.daily(m) is None
    assert main(["upgrade", DEP, "--check", "--json"]) == 0 and "last_auto" not in cr.up.read_check(running.data)


def test_a_service_taken_back_is_not_put_forward_again_by_itself(running):
    """The page can take one service back; the timer must not undo that the next day."""
    m = cl.Archive.open(DEP, running.seams).manifest
    body = {"available": True, "latest": "1.1.0", "code_moves": True, "services": [], "release": {"signed": True, "tag": "v1.1.0"}}

    def allowed(latest="1.1.0"):
        said = sorted(cr.up._read_went_back(running.data).items())
        return cr.up.auto_allowed({**body, "latest": latest, "went_back": [v for _, v in said]})
    assert running.update() == cr.DONE and allowed()[0]
    assert running.rollback("media") == cr.DONE
    ok, why = allowed()
    assert not ok and "you took Media server back, and the newest release holds the same version" in why and allowed("1.2.0")[0]
    assert cr.up.check(m, fetch=False)["went_back"] == [{"name": "Media server", "from": "1.1.0", "same_build": False}]
    assert running.runner().update(cl.BY_ID["media"]) == cr.DONE and allowed()[0]      # the person's own update settles it


def test_a_chain_that_answers_again_is_no_longer_said_to_be_stopped(running):
    rec = running.runner().rec
    rec.change(lambda b: b.update(copies={"problem": cl.problem("YOUR CHAIN MAY BE STOPPED.", "", "", None, "chain-down")}))
    cr.look_all(running.runner())
    assert rec.read()["copies"]["problem"] is None


def test_going_back_whole_is_refused_with_the_way_to_do_it(running, capsys):
    before = ins.read(running.data)
    assert main(["upgrade", DEP, "--rollback", "--yes"]) == 1
    assert f"arann rollback {DEP} <service> --yes" in capsys.readouterr().err and ins.read(running.data) == before


def test_updating_by_itself_needs_no_service_on_this_computer(running, monkeypatch, capsys):
    from arann import cli
    did = []

    class Keep:
        label, log, state = "k", running.data / "keep.log", False

        def on(self, backend, *, resident=True):
            did.append(("on", backend, resident))
            self.state = True

        def off(self):
            did.append("off")
            self.state = False

        def is_on(self):
            return self.state
    keep = Keep()
    monkeypatch.setattr(cli, "keeper_for", lambda m: keep)
    assert main(["upgrade", DEP, "--auto", "nightly", "--yes"]) == 0
    assert did == [("on", None, False)] and cr.up.auto_mode(running.data) == "nightly"
    monkeypatch.setattr(cli, "cmd_up", lambda a: pytest.fail("nothing of this archive is started on this computer"))
    monkeypatch.setattr(cr.up, "daily", lambda m: did.append("daily"))
    assert main(["keep", DEP, "tick"]) == 0 and did[-1] == "daily"
    assert main(["upgrade", DEP, "--auto", "off"]) == 0 and did[-1] == "off"


def test_the_daily_update_goes_through_the_list_and_waits_for_another_job(running, monkeypatch):
    m, asked = cl.Archive.open(DEP, running.seams).manifest, []
    cr.up.set_auto(running.data, "nightly")
    body = {"available": True, "current": "1.0.0", "latest": "1.1.0", "behind": ["watcher"], "auto": "nightly",
            "checked_at": "2026-12-28T00:00:00+00:00", "code_moves": True, "services": [],
            "release": {"signed": True, "tag": "v1.1.0"}}
    monkeypatch.setattr(cr.up, "due", lambda *a: True)
    monkeypatch.setattr(cr.up, "check", lambda *a, **k: dict(body))
    monkeypatch.setattr(cr.up, "_file_pending", lambda m: "")
    monkeypatch.setattr(cr.up, "orchestrate", lambda *a, **k: pytest.fail("that is for services on this computer"))
    monkeypatch.setattr(cr.up, "through_the_list", lambda m, *, to: asked.append(to))
    assert "auto-update applied" in cr.up.daily(m) and asked == ["1.1.0"]

    def busy(m, *, to):
        raise cr.up.Locked("another job runs")
    monkeypatch.setattr(cr.up, "through_the_list", busy)
    assert "auto-update waited" in cr.up.daily(m)
    assert ((cr.up.read_check(running.data) or {}).get("last_auto") or {}).get("outcome") != "failed"


@pytest.fixture
def timer(monkeypatch):
    """keep-healthy's timer, without launchd or systemd."""
    from arann import cli

    class Timer:
        label, state, broken = "k", False, False

        def on(self, backend, *, resident=True):
            self.state = True

        def off(self):
            self.state = False

        def is_on(self):
            if self.broken:
                raise FileNotFoundError("launchctl")
            return self.state
    t = Timer()
    monkeypatch.setattr(cli, "keeper_for", lambda m: t)
    return t


def _failed_by_itself(w):
    cr.up._write(cr.up.check_file(w.data), {**(cr.up.read_check(w.data) or {"schema": cr.up.CHECK_SCHEMA}), "last_auto": {
        "at": "2026-12-28T00:00:00+00:00", "to": "1.1.0", "outcome": "failed", "error": "token /x: raw words"}})


def test_the_checklist_says_whether_updates_install_by_themselves(running, timer):
    said = lambda: ok(running.checklist())["updates"]  # noqa: E731
    assert said() == {"automatic": False, "timer": False, "problem": None}
    assert main(["upgrade", DEP, "--auto", "nightly", "--yes"]) == 0
    assert said() == {"automatic": True, "timer": True, "problem": None}
    assert running.checklist()["activity"][0]["text"] == "Updates install by themselves from now on"
    timer.state = False                                        # taken away behind arann's back
    assert said() == {"automatic": True, "timer": False, "problem": None}
    assert "their timer is not running on this computer" in cl.render(running.checklist())
    timer.broken = True
    assert said()["timer"] is False
    timer.broken = False
    assert main(["upgrade", DEP, "--auto", "off", "--yes"]) == 0 and said()["automatic"] is False
    assert running.checklist()["activity"][0]["text"] == "Updates wait for you from now on"


def test_a_failed_update_by_itself_is_a_problem_until_the_person_finished_it(running, timer):
    cr.up.set_auto(running.data, "nightly")
    _failed_by_itself(running)
    p = ok(running.checklist())["updates"]["problem"]
    assert p["what"] == "The automatic update to 1.1.0 did not finish." and "Choose Update all" in p["next"]
    assert "do not install by themselves" in p["next"] and "raw words" not in json.dumps(p)
    assert running.update("console") == cr.DONE and running.checklist()["updates"]["problem"]          # others still wait
    assert running.update() == cr.DONE
    assert running.checklist()["updates"]["problem"] is None and not cl.auto_failed(cr.up.read_check(running.data))


@pytest.mark.parametrize("stop", [KeyboardInterrupt, EOFError])
def test_stopping_at_the_backups_question_shows_no_traceback(w, monkeypatch, capsys, stop):
    w.sign_in()
    w.make_chain()

    def ask(question):
        raise stop
    monkeypatch.setattr("builtins.input", ask)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    assert main(["install", DEP, "keys-backup"]) == cr.YOUR_TURN
    assert "Stopped. Nothing is lost" in capsys.readouterr().out
