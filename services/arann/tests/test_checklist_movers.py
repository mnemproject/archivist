"""Moving the intake, and the processor with the watcher, to a new release and back (checklistrun.TenantMover), against a
Cloud Run and a chain node that keep their state."""
import base64
import json
import re

import pytest

from arann import checklist as cl, checklistrun as cr, gcptenant, installed as ins, nodewatcher as nw
from arann import nodewatcher_install as on_node
from checklist_world import COMMIT, DEP, FACTS, World

REAL = gcptenant.render_services
INTAKE, PAIR = cl.BY_ID["intake"], cl.BY_ID["processor-watcher"]


class Cloud:
    """gcloud over two Cloud Run services and one node. `fail(line)` makes a command fail."""

    def __init__(self):
        self.calls, self.images, self.packed = [], set(), {}
        self.revs = {s: {f"{s}-1": "first"} for s in ("intake", "processor")}
        self.serving = {s: f"{s}-1" for s in self.revs}
        self.tags, self.node, self.fail, self.ready = {}, "0" * 64, lambda line: False, "True"

    def run(self, argv):
        self.calls.append(list(argv))
        line = " ".join(argv)
        assert "secrets versions add" not in line and "secrets create" not in line, "a secret was sent again"
        opt = lambda f: argv[argv.index(f) + 1]  # noqa: E731
        if self.fail(line):
            return 1, "ERROR: it broke"
        if argv[1:5] == ["artifacts", "docker", "images", "describe"]:
            return (0, "there") if argv[5] in self.images else (1, "NOT_FOUND")
        if argv[1:3] == ["builds", "submit"]:
            if "--tag" in argv:
                self.images.add(opt("--tag"))
            else:                                              # the watcher's: known by the tag its config carries
                tag = json.loads(open(opt("--config")).read())["tags"][0]
                self.packed[tag] = tag[-40:] + "0" * 24
            return 0, "built"
        if argv[1:3] == ["builds", "list"]:
            tag = re.search(r"tags=(\S+)", line).group(1)
            sha = self.packed.get(tag)
            rows = [{"tags": [tag], "status": "SUCCESS", "serviceAccount": f"p/x/{self.account}", "results": {
                "buildStepOutputs": [base64.b64encode(sha.encode()).decode()]}}] if sha else []
            return 0, json.dumps(rows)
        if argv[1:3] == ["run", "deploy"]:
            assert "--no-traffic" in argv
            rev = f"{argv[3]}-{len(self.revs[argv[3]]) + 1}"
            self.revs[argv[3]][rev] = opt("--image")
            self.tags[argv[3]] = (opt("--tag"), rev)
            return 0, "deployed"
        if argv[1:4] == ["run", "services", "describe"] and "latestCreatedRevisionName" in line:
            return 0, list(self.revs[argv[4]])[-1]
        if argv[1:4] == ["run", "services", "describe"]:
            rows = [{"revisionName": self.serving[argv[4]], "percent": 100}]
            if argv[4] in self.tags:
                tag, rev = self.tags[argv[4]]
                rows.append({"revisionName": rev, "tag": tag, "url": f"https://{tag}---{argv[4]}-abc-as.a.run.app"})
            return 0, json.dumps({"status": {"traffic": rows}})
        if argv[1:4] == ["run", "revisions", "describe"]:
            return 0, next(r[argv[4]] for r in self.revs.values() if argv[4] in r) if "image" in line else self.ready
        if argv[1:4] == ["run", "services", "update-traffic"]:
            self.serving[argv[4]] = next(a for a in argv if a.startswith("--to-revisions="))[15:].removesuffix("=100")
            return 0, "moved"
        if "systemctl is-active" in line:
            return 0, "active"
        if argv[1:4] == ["run", "services", "get-iam-policy"]:
            return 0, json.dumps({"bindings": [{"role": "roles/run.invoker", "members": ["allUsers"]}]})
        if argv[1:3] == ["compute", "ssh"]:
            wanted = json.loads(base64.b64decode(opt("--command").split()[-1]))
            if self.fail("watcher " + wanted["bundle"]):
                return 1, on_node.RESULT + json.dumps({"result": "went-back", "back_to_bundle": self.node,
                                                       "back_works": True, "error": "no cycle"})
            how = "unchanged" if self.node == wanted["bundle"] else "running"
            self.node = wanted["bundle"]
            return 0, on_node.RESULT + json.dumps({"result": how, "bundle": self.node, "release": "a" * 16})
        raise AssertionError(line)

    def did(self, *words):
        return [c for c in self.calls if " ".join(words) in " ".join(c)]


@pytest.fixture
def w(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.to_media(monkeypatch)
    w.found()
    w.back_up()
    w.all_seams()
    assert w.install() == cr.DONE
    # from here on: the plan as it really is, a Cloud Run with state, and a newer release
    w.seams.services = lambda a, run: REAL(a.name, a.settings, gcptenant.Facts(**FACTS))
    w.cloud, w.asked = Cloud(), []
    a = w.archive()
    w.cloud.account = cl.gr.names(DEP, a.settings)["sa"]("build")
    env = "^|^" + "|".join(f"{k}={v}" for k, v in gcptenant.watcher_env(gcptenant.Facts(**FACTS), a.settings.project).items())
    names = cl.gr.names(DEP, a.settings)
    w.first = ["arann", "node-watcher", "0" * 64, f"gs://{names['artifacts']}/watcher", names["node"], a.settings.node_zone,
               "--project", a.settings.project, "--env", env]
    ins.record(w.data, DEP, {"watcher": {**{k: v for k, v in ins.read(w.data)["services"]["watcher"].items()
                                            if k in ins.FIELDS}, "detail": {"command": w.first}}}, by="test")

    def fetch(url):
        w.asked.append(url)
        return w.status
    w.here = {"version": "1.1.0", "commit": "b" * 40, "dirty": False}
    w.mover = cr.TenantMover(run=w.cloud.run, fetch=fetch, sleep=lambda s: None, checkout=lambda: w.here)
    w.seams.movers.update({"intake": w.mover, "processor-watcher": w.mover})
    w.release["version"] = "1.1.0"
    return w


def entry(w, name):
    return ins.read(w.data)["services"][name]


def test_the_intake_gets_traffic_only_after_it_answers_and_goes_back(w):
    assert w.update("intake") == cr.DONE
    c = w.cloud
    assert c.serving["intake"] == "intake-2" and c.serving["processor"] == "processor-1"
    assert re.fullmatch(r"https://ub[0-9a-f]{12}---intake-abc-as\.a\.run\.app/version", w.asked[0])
    order = [" ".join(x[1:4]) for x in c.calls]
    assert order.index("builds submit " + c.did("builds submit")[0][3]) < order.index("run deploy intake") \
        < order.index("run services update-traffic")
    assert (entry(w, "intake")["version"], entry(w, "intake")["detail"]["revision"]) == ("1.1.0", "intake-2")
    assert w.row("intake")["actions"] == ["rollback"]
    assert w.rollback("intake") == cr.DONE
    assert c.serving["intake"] == "intake-1" and entry(w, "intake")["version"] == "1.0.0"


def test_an_intake_that_does_not_answer_or_is_not_ready_gets_no_traffic(w):
    w.status = 500
    assert w.update("intake") == cr.FAILED
    assert w.cloud.serving["intake"] == "intake-1" and not w.cloud.did("update-traffic")
    s = w.row("intake")
    assert s["status"] == "needs_attention" and "still serving" in s["problem"]["lost"] and s["version"] == "1.0.0"
    w.status, w.cloud.ready = 200, "False"
    assert w.update("intake") == cr.FAILED and not w.cloud.did("update-traffic")
    w.cloud.ready = "True"
    assert w.update("intake") == cr.DONE and len(w.cloud.did("builds submit")) == 1       # built once


def test_the_processor_and_the_watcher_move_together_and_go_back_together(w):
    assert w.update("processor-watcher") == cr.DONE
    c = w.cloud
    new = c.node
    assert c.serving["processor"] == "processor-2" and new != "0" * 64
    assert {entry(w, n)["version"] for n in PAIR.parts} == {"1.1.0"}
    assert w.asked == []                                                   # it has no public address to ask
    first_move = next(i for i, x in enumerate(c.calls) if x[1:3] in (["run", "deploy"], ["compute", "ssh"]))
    assert len([x for x in c.calls[:first_move] if x[1:3] == ["builds", "submit"]]) == 2   # all built before any moved
    assert w.rollback("processor-watcher") == cr.DONE
    assert c.serving["processor"] == "processor-1" and c.node == "0" * 64
    assert {entry(w, n)["version"] for n in PAIR.parts} == {"1.0.0"}


def test_a_watcher_that_fails_puts_the_processor_back(w):
    w.cloud.fail = lambda line: line.startswith("watcher ")
    assert w.update("processor-watcher") == cr.FAILED
    assert w.cloud.serving["processor"] == "processor-1" and w.cloud.node == "0" * 64
    assert {entry(w, n)["version"] for n in PAIR.parts} == {"1.0.0"}
    s = w.row("processor-watcher")
    assert s["status"] == "needs_attention" and "went back to the previous version" in s["problem"]["what"]


def test_a_processor_that_cannot_be_put_back_is_never_said_to_serve(w):
    c = w.cloud
    c.fail = lambda line: line.startswith("watcher ") or "--to-revisions=processor-1=100" in line
    assert w.update("processor-watcher") == cr.FAILED
    s = w.row("processor-watcher")
    assert "could not be put back" in s["problem"]["what"] and "still serving" not in s["problem"]["lost"]


def test_an_update_cut_off_between_the_two_carries_on_and_can_still_go_back(w, monkeypatch):
    def cut(*a, **k):
        raise KeyboardInterrupt
    real = nw.step
    monkeypatch.setattr(nw, "step", cut)
    with pytest.raises(KeyboardInterrupt):
        w.update("processor-watcher")
    assert w.cloud.serving["processor"] == "processor-2" and entry(w, "watcher")["version"] == "1.0.0"
    monkeypatch.setattr(nw, "step", real)
    assert w.update("processor-watcher") == cr.DONE
    assert len(w.cloud.did("run deploy")) == 1 and {entry(w, n)["version"] for n in PAIR.parts} == {"1.1.0"}
    assert w.rollback("processor-watcher") == cr.DONE
    assert w.cloud.serving["processor"] == "processor-1" and w.cloud.node == "0" * 64


def test_trying_again_with_nothing_to_move_keeps_the_way_back(w):
    assert w.update("processor-watcher") == cr.DONE
    back = cl.Records(w.data).of("back", "processor-watcher")
    r = w.runner()
    assert r.update(PAIR) == cr.DONE
    assert cl.Records(w.data).of("back", "processor-watcher") == back and len(w.cloud.did("run deploy")) == 1


def test_nothing_moves_from_code_in_no_release_or_with_no_way_back(w):
    w.here["dirty"] = True
    with pytest.raises(cl.ChecklistError, match="in no release"):
        w.mover.update(w.archive(), INTAKE, lambda s: None)
    w.here["dirty"] = False
    w.cloud.serving["intake"] = ""
    with pytest.raises(cl.ChecklistError, match="no way back"):
        w.mover.update(w.archive(), INTAKE, lambda s: None)
    assert not w.cloud.did("run deploy") and COMMIT == entry(w, "intake")["commit"]
    with pytest.raises(cl.ChecklistError, match="not recorded"):
        w.mover.rollback(w.archive(), PAIR, {"processor": {"to": "processor-1"}}, lambda s: None)
    assert w.cloud.serving["processor"] == "processor-1" and not w.cloud.did("compute ssh")


def test_the_first_watcher_is_known_from_the_install_that_put_it_there(w, monkeypatch):
    class J:
        steps = [{"item": "watcher", "name": "s"}]

        def state(self, _):
            return "done"

        def _step(self, _):
            return {"evidence": {"commands": [{"how": "x", "command": w.first}]}}
    a = w.archive()
    monkeypatch.setattr(cl.Archive, "journals", lambda self: [J()])
    assert cr._watcher_command(a) == w.first


def test_this_arann_can_move_every_service_it_deploys_itself():
    assert {r.id for r in cl.ROWS if r.parts and not r.kit and r.id != "chain-node"} <= set(cl.default_seams().movers)


@pytest.mark.parametrize("sid,name", [("intake", "intake"), ("processor-watcher", "processor")])
def test_a_first_update_cut_off_right_after_the_traffic_moved_can_still_go_back(w, sid, name):
    real, hit = w.cloud.run, []

    def run(argv):
        out = real(argv)
        if "update-traffic" in argv and not hit:
            hit.append(1)
            raise KeyboardInterrupt
        return out
    w.mover.run = run
    with pytest.raises(KeyboardInterrupt):
        w.update(sid)
    assert w.cloud.serving[name] == f"{name}-2" and entry(w, name)["version"] == "1.0.0"
    assert w.update(sid) == cr.DONE
    assert w.rollback(sid) == cr.DONE
    assert w.cloud.serving[name] == f"{name}-1" and entry(w, name)["version"] == "1.0.0"


def test_a_note_of_an_earlier_try_is_not_used_after_something_else_moved_the_service(w):
    a = w.archive()
    e = entry(w, "intake")
    a.records.put("moving", "intake", {"parts": {"intake": {"to": "intake-0", "entry": {**cr.up.e_fields(e), "version": "0.1.0"}}}})
    assert w.update("intake") == cr.DONE
    assert a.records.of("back", "intake")["how"]["intake"]["to"] == "intake-1" and a.records.of("moving", "intake") is None


def test_after_a_later_update_was_cut_off_only_trying_again_is_offered_and_the_way_back_is_the_last_one(w):
    assert w.update("intake") == cr.DONE                      # 1.0 to 1.1: the way back on record is intake-1
    w.here = {"version": "1.2.0", "commit": "c" * 40, "dirty": False}
    w.release["version"] = "1.2.0"
    real, hit = w.cloud.run, []

    def run(argv):
        out = real(argv)
        if "update-traffic" in argv and not hit:
            hit.append(1)
            raise KeyboardInterrupt
        return out
    w.mover.run = run
    with pytest.raises(KeyboardInterrupt):
        w.update("intake")
    s = w.row("intake")
    assert (s["status"], s["retry"]) == ("needs_attention", "update") and "rollback" not in s["actions"]
    with pytest.raises(cl.ChecklistError):
        w.rollback("intake")
    assert w.cloud.serving["intake"] == "intake-3"            # refused before anything moved
    assert w.update("intake") == cr.DONE and w.rollback("intake") == cr.DONE
    assert w.cloud.serving["intake"] == "intake-2" and entry(w, "intake")["version"] == "1.1.0"
