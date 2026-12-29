"""A chain upgrade from the release check to the finished record (arann/chainupgrade.py): what is offered, in which order it
happens, and that a run cut off anywhere is finished by the next. The VM, the chain, the build and the books are doubles;
the real ones have their own tests."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from arann import chainenact as ce, chainnode as cn, chainrehearsal as cr, chainupgrade as cu, nodebuild as nb
from arann.keys import BOTH, SINGLE
from test_chainnode import NODE as VM, World as Vm

OLD, NEW, NEWER = "a" * 40, "b" * 40, "c" * 40
GEN, NODE = "0x" + "11" * 32, "e" * 64
WASM = b"\0asm the new rules"
HAS = b"\0asm the old rules"
B2, HASH = ("0x" + hashlib.blake2b(b, digest_size=32).hexdigest() for b in (WASM, HAS))
CHECK = {"from": OLD, "to": NEW, "known_older": True}


class Cut(BaseException):
    pass


class World:
    def __init__(self, tmp, monkeypatch, spec=109):
        self.spec, self.build_spec, self.program, self.log, self.cut, self.fail = 108, spec, "old", [], None, None
        self.data = tmp / "arann"
        self.root = self.data / "chain"
        self.root.mkdir(parents=True)
        (self.root / "spec.raw.json").write_text("{}")
        self.a = SimpleNamespace(
            data=self.data, name="demo", settings=SimpleNamespace(project="demo-proj"),
            founding={"authority": SINGLE, "genesis": GEN, "chain_books": {"code": {}, "data": {}}})
        self.genesis, self.state = GEN, {cr.CODE: "0x" + HAS.hex()}
        self.filed, self.ended = {}, 0
        self.job = nb.Job(kind="build", id="bbbbbbbb-1", deployment="demo", project="demo-proj", region="r", zone="z",
                          machine_type="m", commit=NEW, spec_name="demo", state="done")
        at = nb.folder(self.data, self.job.id)
        at.mkdir(parents=True)
        (at / nb.WASM).write_bytes(WASM)
        monkeypatch.setattr(nb, "record", lambda d, j: {"spec_name": "demo", "spec_version": self.build_spec,
                                                        "files": {"node": {"sha256": NODE}}})
        monkeypatch.setattr(nb, "jobs", lambda d, kind="build": [self.job])
        monkeypatch.setattr(nb, "ensure", lambda *a, **k: self.did("ensure"))
        monkeypatch.setattr(cr, "make_copy", lambda live, first, wasm: {"wasm": wasm.hex()})
        monkeypatch.setattr(cr, "judge", lambda rep, before, **kw: {**kw, "blocks": 40})
        monkeypatch.setattr(cn, "move", self.move)
        monkeypatch.setattr(ce, "enact", self.enact)

    def did(self, what):
        """`cut`: (step, "before" | "after"), once."""
        if self.fail and self.fail[0] == what:
            e, self.fail = self.fail[1], None
            raise e
        if self.cut == (what, "before"):
            self.cut = None
            raise Cut
        self.log.append(what)

    def end(self, what):
        if self.cut == (what, "after"):
            self.cut = None
            raise Cut

    def move(self, root, node, to, *, build, commit, **kw):
        self.did("node")
        assert to == cn.Program("builds/bbbbbbbb-1/node", NODE)
        self.program = "new"
        (root / cn.RUNNING).write_text(json.dumps({"format": cn.FORMAT, "commit": commit}))
        self.end("node")

    def enact(self, m, r, *, filed, **kw):
        self.did("rules")
        assert self.program == "new" and r.blake2 == B2
        filed()
        self.spec = r.spec_version
        self.end("rules")
        return {"act": "1", "tx_hash": "0xfeed", "block": 9, "spec_version": r.spec_version, "code": r.blake2}

    # the books
    def prepare(self, st, at, rec, *, signer, say):
        self.did("file")
        assert signer == "the key" and st["rehearsal"]["spec_version"] == self.build_spec
        self.filed = {"commit": st["to"], "blake2": st["runtime"]["blake2"]}
        self.end("file")
        return {"source": "blake3://1", "stem": "demo-spec-109"}

    def check(self, st, *, signer):
        self.did("check")
        if self.filed != {"commit": st["to"], "blake2": st["runtime"]["blake2"]}:
            raise cu.NotAsFiled("it is not filed")

    def done(self, st, *, height, signer, say):
        self.did("end")
        self.ended += 1
        self.end("end")

    def tools(self, a):
        def build(commit, name, say):
            assert (commit, name) == (NEW, "demo")
            self.did("build")
            return self.job

        def attempt(job, spec, say):
            self.did("try")
            self.tried = bytes.fromhex(json.loads(spec)["wasm"])
            return {}
        return cu.Tools(m=SimpleNamespace(deployment="demo", data=self.data),
                        look=self.look, code=lambda: B2 if self.spec == 109 else HASH,
                        state=lambda: (dict(self.state), "0xhead"), build=build, attempt=attempt, node=None,
                        run=None, filing=self, signers=lambda m, words: {"5G": (BOTH, "the key")}, sleep=None, clock=None)

    def look(self):
        return cn.Live(self.genesis, 50, 48, "demo", self.spec)

    def go(self, check=CHECK):
        up = cu.Upgrade(self.tools)
        offer = up.offer(self.a, check)
        return offer["stage"], up.update(self.a, None, lambda s: None, offer=offer)

    def offer(self, check=CHECK):
        return cu.Upgrade(self.tools).offer(self.a, check)


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_prepared_first_with_the_chain_untouched_then_one_click(w):
    assert (w.offer()["stage"], w.offer()["reversible"]) == ("prepare", True)
    stage, said = w.go()
    assert (stage, w.log) == ("prepare", ["build", "try", "file"]) and (w.spec, w.program) == (108, "old")
    assert w.tried == WASM and "ready" in said
    o = w.offer()
    assert (o["stage"], o["version"], o["latest"], o["reversible"]) == ("upgrade", "version 108", "version 109", False)
    w.log.clear()
    stage, said = w.go()
    assert w.log == ["ensure", "check", "node", "check", "ensure", "rules", "check", "end"] and (w.spec, w.program) == (109, "new")
    assert said == "Your chain moved from version 108 to 109" and w.offer() is None and w.ended == 1


@pytest.mark.parametrize("cut", [(s, t) for s in ("build", "try", "file") for t in ("before", "after")
                                 if (s, t) not in (("build", "after"), ("try", "after"))])
def test_a_cut_while_preparing_is_begun_again_and_never_touches_the_chain(w, cut):
    w.cut = cut
    with pytest.raises(Cut):
        w.go()
    assert w.offer()["stage"] == "prepare" and (w.spec, w.program) == (108, "old")
    assert w.go()[0] == "prepare" and w.offer()["stage"] == "upgrade"


@pytest.mark.parametrize("cut", [("ensure", "before"), ("check", "before"), ("node", "before"), ("node", "after"),
                                 ("rules", "before"), ("rules", "after"), ("end", "before"), ("end", "after")])
def test_a_cut_during_the_upgrade_is_finished_by_the_next_run(w, cut):
    w.go()
    w.cut = cut
    with pytest.raises(Cut):
        w.go()
    assert w.offer({**CHECK, "to": NEWER, "from": NEW})["to"] == (NEW if w.program == "new" else NEWER)
    assert w.offer()["stage"] == "upgrade"
    assert w.go()[0] == "upgrade" and (w.spec, w.program) == (109, "new")
    assert w.offer() is None and cu.read(w.root)["step"] == cu.DONE


def test_an_upgrade_that_has_begun_is_finished_whatever_the_release_check_says_since(w):
    w.go()
    w.cut = ("rules", "before")
    with pytest.raises(Cut):
        w.go()
    for since in (None, {**CHECK, "to": NEWER, "from": NEW}, {**CHECK, "known_older": False}):
        o = w.offer(since)
        assert (o["stage"], o["to"]) == ("upgrade", NEW)
    assert w.go(None)[0] == "upgrade" and w.spec == 109


def test_a_newer_release_replaces_one_that_was_only_prepared(w):
    w.go()
    assert w.offer({**CHECK, "to": NEWER})["stage"] == "prepare"


def test_what_is_shown_is_what_the_click_is_held_to(w):
    first = w.offer()["plan"]
    w.go()
    o = w.offer()
    assert o["plan"] != first and o == w.offer()
    st = cu.read(w.root)
    cu._write(w.root, st, runtime={**st["runtime"], "blake2": "0x" + "9" * 64})
    assert w.offer()["plan"] != o["plan"]


def test_nothing_is_touched_when_it_is_not_filed_or_the_chain_moved_since(w):
    w.go()
    w.filed = {}
    with pytest.raises(cu.ChainUpgradeError, match="not filed"):
        w.go()
    assert "node" not in w.log
    assert w.offer()["stage"] == "prepare"                       # another source was filed since: prepared again, not a loop
    w.go()
    w.spec = 110
    with pytest.raises(cu.ChainUpgradeError, match="prepared again"):
        w.go()
    assert "node" not in w.log and w.offer()["stage"] == "prepare"


def test_moved_and_cut_off_before_its_note_is_never_forgotten_whatever_the_books_say(w):
    w.go()
    w.cut = ("node", "after")
    with pytest.raises(Cut):
        w.go()
    assert w.program == "new" and cu.read(w.root)["step"] == cu.PREPARED
    w.filed = {}                                                 # and another source was filed meanwhile
    assert w.offer()["stage"] == "upgrade"
    w.go()
    assert w.log.count("file") == 2                              # filed again, then signed
    assert w.spec == 109 and cu.read(w.root)["step"] == cu.DONE and w.offer() is None


def test_after_the_node_moved_what_was_filed_since_is_filed_again_not_refused_for_ever(w):
    w.go()
    w.fail = ("rules", ce.EnactError("the network went away"))
    with pytest.raises(cu.ChainUpgradeError):
        w.go()
    assert cu.read(w.root)["step"] == cu.MOVED
    w.filed = {"commit": NEWER, "blake2": B2}
    w.fail = ("check", cu.ChainFileError("the books could not be read"))        # not known: nothing is filed over it
    n = w.log.count("file")
    with pytest.raises(cu.ChainUpgradeError, match="could not be read"):
        w.go()
    assert w.log.count("file") == n
    w.go()
    assert w.log.count("file") == n + 1 and w.spec == 109 and w.ended == 1


def test_the_same_rules_number_moves_the_program_only_and_the_copy_keeps_the_chains_rules(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, spec=108)
    w.go()
    assert w.tried == HAS and cu.read(w.root)["runtime"]["blake2"] == "0x" + hashlib.blake2b(HAS, digest_size=32).hexdigest()
    o = w.offer()
    assert o["latest"] == NEW[:12] and len(o["makes"]) == 1
    w.go()
    assert "rules" not in w.log and w.program == "new" and w.offer() is None


@pytest.mark.parametrize("landed, words", [(False, "old rules, on the new program"), (None, "looks at your chain before it does anything"),
                                           (True, "it broke")])
def test_a_failure_says_what_the_chain_runs_now(w, landed, words):
    w.go()
    w.fail = ("rules", ce.EnactError("it broke", landed))
    with pytest.raises(cu.ChainUpgradeError, match=words):
        w.go()


def test_not_offered_without_the_one_key_the_books_or_a_newer_version(w):
    assert w.offer({**CHECK, "known_older": False}) is None and w.offer({"from": OLD, "to": NEW}) is None and w.offer({**CHECK, "to": OLD}) is None
    assert w.offer({**CHECK, "to": "main"}) is None and w.offer(None) is None
    w.a.founding["authority"] = "separate"
    assert w.offer() is None and not cu.can(w.a)
    w.a.founding = {"authority": SINGLE}
    assert w.offer() is None


def test_another_chain_on_the_port_is_refused_and_what_was_prepared_is_kept(w):
    w.genesis = "0x" + "22" * 32
    with pytest.raises(cu.ChainUpgradeError, match="another chain"):
        w.go()
    assert w.log == []
    w.genesis = GEN
    w.go()
    w.genesis = "0x" + "22" * 32
    with pytest.raises(cu.ChainUpgradeError, match="another chain"):
        w.go()
    assert "node" not in w.log and w.offer()["stage"] == "upgrade"


def test_what_is_said_after_a_failure_comes_from_what_was_written_down(w):
    w.fail = ("build", nb.BuildFailed("no room"))
    with pytest.raises(cu.ChainUpgradeError, match="no room. Your chain runs as it did before"):
        w.go()
    w.go()
    w.fail = ("end", ce.EnactError("the archive's key could not be read"))
    with pytest.raises(cu.ChainUpgradeError, match="new version is on your chain") as e:
        w.go()
    assert "old rules" not in str(e.value) and w.spec == 109


def test_a_trial_that_was_cut_off_goes_on_with_its_own_copy_and_one_that_ended_badly_does_not(w, monkeypatch):
    copies = []
    monkeypatch.setattr(cr, "make_copy", lambda live, first, wasm: copies.append(1) or {"wasm": wasm.hex(), "n": len(live)})
    w.cut = ("try", "before")
    with pytest.raises(Cut):
        w.go()
    kept = (w.root / cu.TRIAL).read_text()
    w.state["0xnew"] = "0x01"                                     # the chain is in use: another record since
    w.fail = ("try", cr.RehearsalError("it lost a record"))
    with pytest.raises(cu.ChainUpgradeError, match="lost a record"):
        assert (w.root / cu.TRIAL).read_text() == kept
        w.go()
    assert len(copies) == 1 and not (w.root / cu.TRIAL).exists()
    w.go()
    assert len(copies) == 2 and not (w.root / cu.TRIAL).exists()


class OnVm(World):
    """The real move of the node (arann/chainnode.py), on the stand-in VM of its own tests."""

    def __init__(self, tmp, monkeypatch):
        real = cn.move
        super().__init__(tmp, monkeypatch)
        monkeypatch.setattr(cn, "move", real)
        self.vm = Vm()
        self.vm.objects["builds/bbbbbbbb-1/node"] = NODE

    def look(self):
        now = self.vm.look()
        return cn.Live(GEN, now.best, now.finalized, "demo", self.spec)

    def tools(self, a):
        t = super().tools(a)
        t.node, t.run, t.sleep, t.clock = VM, self.vm.run, self.vm.sleep, lambda: self.vm.t
        return t

    def enact(self, m, r, *, filed, **kw):
        self.program = "new"
        return super().enact(m, r, filed=filed, **kw)


def test_a_chain_left_stopped_by_a_failed_move_is_brought_back_by_try_again(tmp_path, monkeypatch):
    w = OnVm(tmp_path, monkeypatch)
    w.go()
    w.vm.dead.add(NODE)
    real, ssh = w.vm.run, []

    def drops(cmd):                                               # the second ssh, the one that goes back, is lost
        if cmd[2] == "ssh":
            ssh.append(1)
            if len(ssh) == 2:
                return 255, "connection closed"
        return real(cmd)
    w.vm.run = drops
    with pytest.raises(cu.ChainUpgradeError, match="YOUR CHAIN MAY BE STOPPED.*snapshot.*finishes that first"):
        w.go()
    assert not w.vm.active
    for check in (None, {**CHECK, "to": NEWER}, {**CHECK, "known_older": False}):
        assert (w.offer(check)["stage"], w.offer(check)["to"]) == ("upgrade", NEW)     # always there to press
    with pytest.raises(cu.ChainUpgradeError, match="The old one is running again.*runs as it did before"):
        w.go()
    assert w.vm.active and w.vm.meta.object == "metarium-node" and not (w.root / cn.MOVING).exists()
    w.vm.dead.clear()
    assert w.go()[1] == "Your chain moved from version 108 to 109"


def test_a_cut_in_the_restart_is_finished_by_the_next_run(tmp_path, monkeypatch):
    w = OnVm(tmp_path, monkeypatch)
    w.go()
    real, w.vm.run = w.vm.run, None

    def cut(cmd):
        out = real(cmd)
        if cmd[2] == "ssh":
            w.vm.run = real
            w.vm.active = False
            raise Cut
        return out
    w.vm.run = cut
    with pytest.raises(Cut):
        w.go()
    assert w.go(None)[1] == "Your chain moved from version 108 to 109" and w.vm.meta.sha256 == NODE


def test_the_books_are_opened_over_a_connection_that_can_sign(monkeypatch):
    """Over plain HTTP a signed write cannot be waited for, so it is refused before it is sent (found on a live archive)."""
    from types import SimpleNamespace as NS
    from arann import chainfile, gcprender
    got = {}
    monkeypatch.setattr(chainfile, "Books", lambda *a, **k: got.update(k))
    monkeypatch.setattr(gcprender, "names", lambda *a: {"content": "b"})
    cu.Filing(NS(data="/d", name="demo", settings=None, founding={}, manifest=NS(exports={"MNEM_RPC": "ws://127.0.0.1:10144"})))._books(None)
    assert got["rpc"] == "ws://127.0.0.1:10144"
