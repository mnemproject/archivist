"""arann/chainnode.py against a stand-in VM that does what the real start script does: it installs the program its
settings name, only when the sha256 matches, and the chain then goes on, or does not."""
import json
import subprocess

import pytest

from arann import chainnode as cn

NODE = cn.Node("arann-a-node-1", "arann-a-chain", "asia-southeast1-b", "my-project")
OLD, NEW = cn.Program("metarium-node", "a" * 64), cn.Program("builds/x-1/node", "b" * 64)
OTHER = cn.Program("builds/x-2/node", "c" * 64)


class Cut(BaseException):
    """The Mac loses power here."""


class World:
    def __init__(self):
        self.meta, self.installed, self.snaps, self.calls = OLD, OLD.sha256, set(), []
        self.objects = {p.object: p.sha256 for p in (OLD, NEW, OTHER)}
        self.dead, self.stuck, self.active = set(), set(), True
        self.best, self.spec, self.genesis, self.t = 100, 108, "0xg", 0.0
        self.cut, self.ssh_ok, self.status, self.snap_ok = None, True, "RUNNING", True

    def run(self, cmd):
        verb = " ".join(cmd[2:4])
        self.calls.append(verb)
        if self.cut == verb:
            self.cut = None
            raise Cut
        if verb == "instances describe":
            return 0, json.dumps({"status": self.status, "metadata": {"items": [
                {"key": "mnem-binary", "value": self.meta.object},
                {"key": "arann-binary-sha256", "value": self.meta.sha256}, {"key": "x", "value": "y"}]}})
        if verb == "instances add-metadata":
            kv = dict(p.split("=") for p in cmd[cmd.index("--metadata") + 1].split(","))
            self.meta = cn.Program(kv["mnem-binary"], kv["arann-binary-sha256"])
            return 0, ""
        if verb == "snapshots create":
            if not self.snap_ok:
                return 1, "quota"
            if cmd[4] in self.snaps:
                return 1, "already exists"
            self.snaps.add(cmd[4])
            return 0, ""
        if verb == "snapshots describe":
            return 0, "READY\n"
        assert cmd[2] == "ssh"
        if not self.ssh_ok:
            return 255, "connection closed"
        if self.objects[self.meta.object] == self.meta.sha256:
            self.installed, self.active = self.meta.sha256, self.meta.sha256 not in self.dead
        else:
            self.active = False
        return 0, f"motd\narann-node {self.installed} {'active' if self.active else 'failed'}\n"

    def look(self):
        if not self.active:
            raise OSError("refused")
        if self.installed not in self.stuck:
            self.best += 1
        return cn.Live(self.genesis, self.best, self.best - 2, "a", self.spec)

    def sleep(self, s):
        self.t += s

    def move(self, root, to=NEW):
        return cn.move(root, NODE, to, build="x-1", commit="d" * 40, look=self.look, run=self.run,
                       say=lambda s: None, sleep=self.sleep, clock=lambda: self.t)


@pytest.fixture
def w():
    return World()


def test_it_moves_and_records_the_way_back(w, tmp_path):
    got = w.move(tmp_path)
    assert (w.meta, w.installed) == (NEW, NEW.sha256)
    assert cn.running(tmp_path) == got and got["previous"] == {"object": OLD.object, "sha256": OLD.sha256}
    assert w.calls.index("snapshots create") < w.calls.index("instances add-metadata")
    assert not (tmp_path / cn.MOVING).exists()
    assert w.move(tmp_path) is None                      # again: nothing to do
    assert w.move(tmp_path, OLD)["previous"]["object"] == NEW.object   # and back, by the same road


@pytest.mark.parametrize("how", ["dead", "stuck", "refused"])
def test_a_program_that_does_not_work_is_put_back(w, tmp_path, how):
    if how == "refused":
        w.objects[NEW.object] = "f" * 64
    else:
        getattr(w, how).add(NEW.sha256)
    with pytest.raises(cn.ChainNodeError) as e:
        w.move(tmp_path)
    assert e.value.back is True and (w.meta, w.installed, w.active) == (OLD, OLD.sha256, True)
    assert cn.running(tmp_path) is None and not (tmp_path / cn.MOVING).exists()


def test_when_going_back_fails_it_says_the_chain_may_be_stopped_and_a_rerun_goes_on(w, tmp_path):
    w.ssh_ok = False
    with pytest.raises(cn.ChainNodeError, match="MAY BE STOPPED.*snapshot arann-a-chain-bbbbbbbb-") as e:
        w.move(tmp_path)
    assert e.value.back is False and (tmp_path / cn.MOVING).exists()
    w.ssh_ok = True
    assert w.move(tmp_path)["sha256"] == NEW.sha256


@pytest.mark.parametrize("at", ["snapshots create", "instances add-metadata", "ssh arann-a-node-1"])
@pytest.mark.parametrize("then", [NEW, OTHER])
def test_cut_off_anywhere_the_next_run_ends_with_one_working_program(w, tmp_path, at, then):
    w.cut = at
    with pytest.raises(Cut):
        w.move(tmp_path)
    got = w.move(tmp_path, then)
    assert (w.meta, w.installed, got["sha256"]) == (then, then.sha256, then.sha256)
    assert got["previous"]["object"] == OLD.object and not (tmp_path / cn.MOVING).exists()


def test_a_cut_after_the_record_still_ends_clean(w, tmp_path):
    first = w.move(tmp_path)
    (tmp_path / cn.MOVING).write_text(json.dumps({"format": cn.FORMAT, "old": first["previous"], "snapshot": "s",
        "new": {"object": NEW.object, "sha256": NEW.sha256}, "before": vars(w.look())}))
    assert w.move(tmp_path)["previous"] == first["previous"]


def test_nothing_is_touched_without_a_snapshot_an_answer_or_a_running_vm(w, tmp_path):
    w.snap_ok = False
    with pytest.raises(cn.ChainNodeError, match="Nothing was changed"):
        w.move(tmp_path)
    w.snap_ok, w.active = True, False
    with pytest.raises(cn.ChainNodeError, match="does not answer"):
        w.move(tmp_path)
    w.active, w.status = True, "TERMINATED"
    with pytest.raises(cn.ChainNodeError, match="not running"):
        w.move(tmp_path)
    assert "instances add-metadata" not in w.calls and w.meta == OLD


def test_settings_changed_by_someone_else_are_not_overwritten(w, tmp_path):
    w.cut = "ssh arann-a-node-1"
    with pytest.raises(Cut):
        w.move(tmp_path)
    w.meta = OTHER
    with pytest.raises(cn.ChainNodeError, match="something other than arann"):
        w.move(tmp_path)
    assert w.meta == OTHER


@pytest.mark.parametrize("change", [{"genesis": "0xother"}, {"spec": 109}])
def test_another_chain_or_other_rules_after_the_restart_go_back(w, tmp_path, change):
    real = w.look
    def look():
        got = real()
        return got if w.installed != NEW.sha256 else cn.Live(change.get("genesis", got.genesis), got.best,
                                                            got.finalized, "a", change.get("spec", 108))
    w.look = look
    with pytest.raises(cn.ChainNodeError) as e:
        w.move(tmp_path)
    assert e.value.back is True and w.meta == OLD


def test_the_live_spec_decides_the_direction():
    now = cn.Live("0xg", 1, 1, "a", 109)
    assert cn.direction({"spec_name": "a", "spec_version": 110}, now) == "runtime"
    assert cn.direction({"spec_name": "a", "spec_version": 109}, now) == "program"
    for bad in ({"spec_name": "a", "spec_version": 108}, {"spec_name": "b", "spec_version": 110}, {"spec_name": "a"},
                {"spec_name": "a", "spec_version": True}):
        with pytest.raises(cn.ChainNodeError):
            cn.direction(bad, now)


@pytest.mark.parametrize("obj, sha", [("a,b=c", "a" * 64), ("../x", "a" * 64), ("x", "A" * 64), ("x", "unset"),
                                      (None, "a" * 64), ("-x", "a" * 64)])
def test_only_names_and_hashes_arann_writes(obj, sha):
    with pytest.raises(cn.ChainNodeError):
        cn.Program(obj, sha)


def test_a_gcloud_that_hangs_still_goes_back(w, tmp_path):
    real, hung = w.run, []
    def run(cmd):
        if cmd[2] == "ssh" and not hung:
            hung.append(1)
            raise subprocess.TimeoutExpired(cmd, 1800)
        return real(cmd)
    w.run = run
    with pytest.raises(cn.ChainNodeError) as e:
        w.move(tmp_path)
    assert e.value.back is True and w.meta == OLD


def test_every_move_has_its_own_snapshot(w, tmp_path):
    w.move(tmp_path), w.move(tmp_path, OLD), w.move(tmp_path)
    assert len(w.snaps) == 3
