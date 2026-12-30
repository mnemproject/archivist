"""PT2 and MC2: the custodian's directory edit of a machine's description and an agent's commission text, and the
description carried through `register_machine` from the bundle.

Doubles for the chain and the directory (nothing runs against a tenant). The directory double here knows the pinned
anchor (`anchor(from_root=)` and the live root), so "one batch, one pinned anchor" and "a concurrent writer fails the
edit" are checked, not assumed."""
import hashlib

import pytest
from content import directory_machine as dm
from custodian_toolbox import ToolContext
from custodian_toolbox.registry import TOOLS, dispatch
from custodian_toolbox.tools import governance, machine_agent_edit, machines, revocation
from custodian_toolbox.tools.seat_records import digest_of
from physical.requests import build_request
from test_machines import (AT, ALICE, BOB, CUST, DEP, FP, LAPTOP, LOW, NEWBOX, NOW, SIG, STUDIO, SUP, Chain,
                           DirBook, RequestBook, Signer, Stack, _a, _bundle, agent, machine)

HANDLE = "abcdefgh"
GOOD = "good for testing and front end work; always on"
COMMISSION = dict(role="machine_agent", purpose="works the docs codebook", scope={"namespaces": [], "books": []},
                  capabilities=["work_codebook", "open_pr"], commissioned_by=HANDLE)


class Tree:
    """The root of what the book holds: this write's own once something is staged, else the root it was loaded at."""

    def __init__(self, book):
        self.book = book

    @property
    def root_kuri(self):
        return "ours" if self.book.pending else (self.book.loaded_at or self.book.live_root)


class Archiver:
    def __init__(self, book):
        self.mnembook = self
        self.book = book

    def channel_custodian_metadata(self, _ch):
        return self.book.live_root


class PinnedDir(DirBook):
    """DirBook plus the pinned anchor `_pinned_anchor` needs: `from_root` must equal the live root."""

    def __init__(self):
        super().__init__()
        self.live_root, self.channel_id, self.anchors, self._tree = "r0", 9, [], Tree(self)
        self.loaded_at = None                         # None: at the live root
        self.archiver = Archiver(self)

    def anchor(self, *, signer, committed_at, from_root=None):
        if from_root is not None and from_root != self.live_root:
            raise RuntimeError("cas refused")
        if not self.pending:
            return None
        self.anchors.append((from_root, list(self.pending)))
        self.pending = []
        self.live_root = "ours"
        return "kuri:pinned"


class World:
    def __init__(self, *records):
        self.directory = PinnedDir()
        self.chain = Chain()
        for r in (machine(), machine(name="laptop", address=LAPTOP), *records):
            self.directory.put(r)

    def call(self, monkeypatch, kind, **kw):
        monkeypatch.setattr(machines, "directory_book", lambda *_a, **_k: self.directory)
        monkeypatch.setattr(machine_agent_edit, "directory_book", lambda *_a, **_k: self.directory)
        # this fake stack opens no databook; the mark itself is tested in test_revocation.py and test_settled_writers.py
        monkeypatch.setattr(revocation, "_record_revoked", lambda *_a, **_k: "handle")
        monkeypatch.setattr(revocation, "_close_invites", lambda *_a, **_k: [])       # tests/test_address_lane_end_to_end.py's
        ctx = ToolContext(stack=Stack(self.chain), signer=Signer())
        return dispatch(kind, ctx, {"deployment": DEP, **kw})

    def edit_machine(self, mp, changes, *, by=ALICE, digest=None, name="studio"):
        return self.call(mp, "directory_edit_machine", person=ALICE, machine=name, changes=changes,
                         requested_by=by, preview_digest=digest, now=NOW)

    def edit_agent(self, mp, changes, *, by=ALICE, digest=None, name="docs", on="studio"):
        return self.call(mp, "directory_edit_agent", person=ALICE, machine=on, agent=name, changes=changes,
                         requested_by=by, preview_digest=digest, now=NOW)

    def preview_then_apply(self, fn, changes, **kw):
        pre = fn(changes, **kw)
        assert pre["status"] == "preview", pre
        return pre, fn(changes, digest=pre["digest"], **kw)


def commissioned(name="docs", address=SUP, **over):
    return agent(name, address, **{**COMMISSION, **over})


def test_the_tools_are_registered():
    assert {"directory_edit_machine", "directory_edit_agent"} <= set(TOOLS)


# ---- machine description: accept / refuse table -----------------------------------------------------------------

@pytest.mark.parametrize("text", [
    GOOD, "a fast graphics card; good for rendering", "quiet and always on, handy for long jobs", "ok", "é plain words"])
def test_a_plain_description_is_accepted(monkeypatch, text):
    w = World()
    pre, done = w.preview_then_apply(lambda c, **k: w.edit_machine(monkeypatch, c, **k), {"good_at": text})
    assert pre["before"] == {"good_at": None} and pre["after"] == {"good_at": text}
    assert done["status"] == "done", done
    assert w.directory.read_record(dm.machine_path(ALICE, "studio"))["good_at"] == text


@pytest.mark.parametrize("text, why", [
    ("16 GB of memory", "spec"),
    ("runs at 3.2 GHz", "spec"),
    ("reachable at 10.0.0.5", "spec"),
    ("my studio.local box", "spec"),
    ("an M4 Mac", "spec"),
    ("12345", "spec"),
    ("x" * 281, "at most"),
    (" leading space", "space"),
    ("two\nlines", "line"),
])
def test_a_spec_looking_description_is_refused_and_writes_nothing(monkeypatch, text, why):
    w = World()
    out = w.edit_machine(monkeypatch, {"good_at": text})
    assert out["status"] == "refused" and "not accepted" in out["reason"], out
    assert w.directory.log == [] and w.directory.anchors == []
    assert "good_at" not in w.directory.read_record(dm.machine_path(ALICE, "studio"))


def test_an_empty_description_removes_it(monkeypatch):
    w = World()
    w.directory.put(machine(good_at=GOOD))
    _pre, done = w.preview_then_apply(lambda c, **k: w.edit_machine(monkeypatch, c, **k), {"good_at": ""})
    assert done["status"] == "done"
    assert "good_at" not in w.directory.read_record(dm.machine_path(ALICE, "studio"))


@pytest.mark.parametrize("field", ["spec", "fingerprint", "status", "addresses", "kind", "description", "person",
                                   "holds_root", "owner", "bogus"])
def test_unknown_and_closed_machine_fields_are_refused(monkeypatch, field):
    w = World()
    out = w.edit_machine(monkeypatch, {"good_at": GOOD, field: "x"})
    assert out["status"] == "refused" and field in out["reason"] and "cannot be changed here" in out["reason"], out
    assert w.directory.log == []


def test_a_machine_with_no_description_still_reads_and_retires(monkeypatch):
    w = World()
    rec = w.directory.read_record(dm.machine_path(ALICE, "studio"))
    assert "good_at" not in rec
    pre = w.edit_machine(monkeypatch, {"good_at": GOOD})
    assert pre["status"] == "preview" and pre["before"] == {"good_at": None}
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio", committed_at=NOW)
    assert out["status"] == "done", out


# ---- preview then confirm, one pinned batch ---------------------------------------------------------------------

def test_a_directory_that_moved_while_it_was_read_is_routed_and_nothing_is_written(monkeypatch):
    w = World()
    digest = w.edit_machine(monkeypatch, {"good_at": GOOD})["digest"]
    w.directory.loaded_at = "an-older-root"
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, digest=digest)
    assert out["status"] == "routed" and "try again" in out["reason"] and w.directory.anchors == [], out


def test_the_preview_writes_nothing_and_the_write_is_one_pinned_anchor(monkeypatch):
    w = World()
    pre = w.edit_machine(monkeypatch, {"good_at": GOOD})
    assert pre["status"] == "preview" and w.directory.log == [] and w.directory.anchors == []
    done = w.edit_machine(monkeypatch, {"good_at": GOOD}, digest=pre["digest"])
    assert done["status"] == "done" and done["anchor"] == "kuri:pinned"
    assert len(w.directory.anchors) == 1 and w.directory.anchors[0][0] == "r0"          # pinned to the root read first
    assert w.directory.anchors[0][1] == [dm.machine_path(ALICE, "studio")]


def test_a_digest_of_another_edit_or_a_stale_record_is_refused(monkeypatch):
    w = World()
    pre = w.edit_machine(monkeypatch, {"good_at": GOOD})
    other = w.edit_machine(monkeypatch, {"good_at": "different words"}, digest=pre["digest"])
    assert other["status"] == "refused" and "preview it again" in other["reason"]
    w.directory.put(machine(good_at="someone else got there first"))              # the record moved after the preview
    stale = w.edit_machine(monkeypatch, {"good_at": GOOD}, digest=pre["digest"])
    assert stale["status"] == "refused" and w.directory.anchors == []
    again = w.edit_machine(monkeypatch, {"good_at": GOOD}, digest="sha256:" + "0" * 64)
    assert again["status"] == "refused"


def test_a_writer_that_lands_between_load_and_anchor_fails_the_edit(monkeypatch):
    """The pinned anchor: the book moved after we read its root, so ours is refused and nothing of ours is live."""
    w = World()
    pre = w.edit_machine(monkeypatch, {"good_at": GOOD})
    real = dm.file_machine

    def racing(db, *a, **k):
        out = real(db, *a, **k)
        db.live_root = "theirs"                                                     # another writer anchors now
        return out
    monkeypatch.setattr(dm, "file_machine", racing)
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, digest=pre["digest"])
    assert out["status"] == "failed" and "changed while" in out["reason"], out
    assert w.directory.anchors == []


def test_a_record_a_wall_refuses_stages_nothing_that_anchors(monkeypatch):
    w = World()
    pre = w.edit_machine(monkeypatch, {"good_at": GOOD})

    def boom(*_a, **_k):
        raise ValueError("a wall said no")
    monkeypatch.setattr(dm, "file_machine", boom)
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, digest=pre["digest"])
    assert out["status"] == "failed" and "nothing was written" in out["reason"]
    assert w.directory.anchors == [] and w.directory.pending == []


def test_a_handle_owned_machine_is_refiled_at_both_paths_in_one_anchor(monkeypatch):
    w = World()
    old = machine(name="hbox", address=NEWBOX, owner={"handle": HANDLE}, kind="unclassified")
    w.directory.put(old)                                                      # the old path, where person_records reads
    both = sorted(dm.machine_paths_of(old))
    assert len(both) == 2
    pre = w.edit_machine(monkeypatch, {"good_at": GOOD}, name="hbox")
    assert pre["status"] == "preview", pre
    done = w.edit_machine(monkeypatch, {"good_at": GOOD}, name="hbox", digest=pre["digest"])
    assert done["status"] == "done", done
    assert len(w.directory.anchors) == 1 and sorted(w.directory.anchors[0][1]) == both


# ---- agent commission text --------------------------------------------------------------------------------------

def test_an_agents_purpose_and_capabilities_are_edited_in_one_batch(monkeypatch):
    w = World(commissioned())
    changes = {"purpose": "reviews pull requests", "role": "machine_agent", "capabilities": ["review_pr", "land_pr"]}
    pre, done = w.preview_then_apply(lambda c, **k: w.edit_agent(monkeypatch, c, **k), changes)
    assert pre["before"]["purpose"] == "works the docs codebook" and pre["after"]["capabilities"] == ["review_pr",
                                                                                                       "land_pr"]
    assert done["status"] == "done", done
    rec = w.directory.read_record(dm.agent_path(ALICE, "studio", "docs"))
    assert rec["purpose"] == "reviews pull requests" and rec["capabilities"] == ["review_pr", "land_pr"]
    assert rec["commissioned_by"] == HANDLE and rec["address"] == SUP
    assert len(w.directory.anchors) == 1 and w.directory.anchors[0][0] == "r0"


@pytest.mark.parametrize("changes, why", [
    ({"capabilities": ["deploy"]}, "closed list"),                                  # a capability outside the list
    ({"capabilities": ["work_codebook", "review_pr"]}, "never also reviews"),       # author and approver on one agent
    ({"capabilities": ["read_inbox"]}, "not one a 'machine_agent' may hold"),       # a duet capability on a machine agent
    ({"capabilities": []}, "non-empty"),
    ({"capabilities": ["open_pr", "open_pr"]}, "without repeats"),
    ({"role": "owner"}, "role must be one of"),
    ({"role": "duet"}, "not one a 'duet' may hold"),                                 # the old capabilities no longer fit
    ({"purpose": "x" * 281}, "at most 280"),
    ({"purpose": ""}, "valid"),                                                      # purpose cannot be removed
    ({"scope": {"namespaces": ["not a path"], "books": []}}, "valid"),
])
def test_an_agent_edit_outside_the_closed_lists_is_refused_and_writes_nothing(monkeypatch, changes, why):
    w = World(commissioned())
    out = w.edit_agent(monkeypatch, changes)
    assert out["status"] == "refused" and why in out["reason"], out
    assert w.directory.log == [] and w.directory.anchors == []


@pytest.mark.parametrize("field", ["commissioned_by", "address", "reports_to", "environment", "status", "agent",
                                   "machine", "responsible", "bogus"])
def test_unknown_and_closed_agent_fields_are_refused(monkeypatch, field):
    w = World(commissioned())
    out = w.edit_agent(monkeypatch, {"purpose": "fine", field: SUP})
    assert out["status"] == "refused" and field in out["reason"] and "cannot be changed here" in out["reason"], out
    assert w.directory.log == []


def test_an_agent_with_no_commission_is_refused_until_it_is_commissioned(monkeypatch):
    w = World(agent("plain", SUP))
    out = w.edit_agent(monkeypatch, {"purpose": "x"}, name="plain")
    assert out["status"] == "refused" and "no commission yet" in out["reason"] and w.directory.log == []


def test_an_agent_that_does_not_exist_or_is_retired_is_not_edited(monkeypatch):
    w = World(commissioned())
    assert w.edit_agent(monkeypatch, {"purpose": "x"}, name="ghost")["status"] == "routed"
    w.directory.put(commissioned(status="retired", retired_at="2026-12-05T00:00:00Z"))
    out = w.edit_agent(monkeypatch, {"purpose": "x"})
    assert out["status"] == "refused" and "retired" in out["reason"]


# ---- WHO may ask: never the target itself, never an agent ------------------------------------------------------

def test_an_agent_cannot_edit_itself(monkeypatch):
    w = World(commissioned())
    out = w.edit_agent(monkeypatch, {"purpose": "I may do anything"}, by=SUP)
    assert out["status"] == "refused" and "never edited by the agent" in out["reason"], out
    assert w.directory.log == [] and w.directory.anchors == []
    # the same refusal at confirm time, with a digest from a legitimate preview
    pre = w.edit_agent(monkeypatch, {"purpose": "I may do anything"})
    out = w.edit_agent(monkeypatch, {"purpose": "I may do anything"}, by=SUP, digest=pre["digest"])
    assert out["status"] == "refused" and "never edited by the agent" in out["reason"] and w.directory.anchors == []


def test_another_agent_and_the_agents_own_machine_cannot_edit_it_either(monkeypatch):
    w = World(commissioned(), agent("other", LOW, on="laptop"))
    for by in (LOW, STUDIO):                       # another agent; the machine the agent runs on
        out = w.edit_agent(monkeypatch, {"purpose": "x"}, by=by)
        assert out["status"] == "refused", (by, out)
    assert w.directory.log == []


def test_a_machine_cannot_edit_its_own_description(monkeypatch):
    w = World()
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, by=STUDIO)
    assert out["status"] == "refused" and "never edited by the machine itself" in out["reason"], out
    assert w.directory.log == [] and w.directory.anchors == []
    pre = w.edit_machine(monkeypatch, {"good_at": GOOD})
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, by=STUDIO, digest=pre["digest"])
    assert out["status"] == "refused" and "never edited by the machine itself" in out["reason"], out


def test_an_agent_on_the_machine_cannot_edit_the_machine_description(monkeypatch):
    w = World(commissioned())
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, by=SUP)
    assert out["status"] == "refused" and w.directory.log == []


def test_a_stranger_cannot_ask_but_the_root_and_another_machine_can(monkeypatch):
    w = World()
    stranger = w.edit_machine(monkeypatch, {"good_at": GOOD}, by=BOB)
    assert stranger["status"] == "refused" and "may not edit" in stranger["reason"]
    for by in (ALICE, LAPTOP):                     # the person's root, or an active address of another machine of theirs
        pre = w.edit_machine(monkeypatch, {"good_at": GOOD}, by=by)
        assert w.edit_machine(monkeypatch, {"good_at": GOOD}, by=by, digest=pre["digest"])["status"] == "done"
        w.directory.put(machine())                 # reset for the next requester


def test_a_retired_machines_address_cannot_ask(monkeypatch):
    w = World()
    w.directory.put(machine(name="laptop", address=LAPTOP, status="retired", retired_at="2026-12-02T00:00:00Z"))
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, by=LAPTOP)
    assert out["status"] == "refused" and w.directory.log == []


def test_a_malformed_request_is_refused_before_the_directory_is_read(monkeypatch):
    w = World()
    for kw in ({"person": "nobody"}, {"machine": "Bad Name!"}, {"requested_by": "not-an-address"},
               {"changes": {}}, {"changes": "good_at"}):
        args = dict(person=ALICE, machine="studio", changes={"good_at": GOOD}, requested_by=ALICE) | kw
        out = w.call(monkeypatch, "directory_edit_machine", **args)
        assert out["status"] == "refused", (kw, out)
    assert w.directory.log == []


# ---- MC2: the description travels in the registration bundle ---------------------------------------------------

def _bundle_with(good_at, machine_name="newbox"):
    b = dm.build_machine_bundle(ALICE, machine=machine_name, addresses=[{"address": NEWBOX, "signature": SIG}],
                                spec={"os": "macOS"}, fingerprint=FP, nonce="0123456789abcdef" * 2, main=False,
                                agents=[], holds_root=False, good_at=good_at)
    return dm.bundle_bytes(b)


def _register(w, monkeypatch, raw, *, requester=ALICE):
    w.reqbook = RequestBook()
    monkeypatch.setattr(machines, "_principal_bundle", lambda *a: raw)
    monkeypatch.setattr(machines, "_verifier", lambda: (lambda addr_, msg, sig: True))
    monkeypatch.setattr(governance, "_live_request_book", lambda *a: w.reqbook)
    leaf = build_request("register_machine", ALICE, requester, created_at=AT,
                         params={"machine": "newbox", "bundle_path": dm.bundle_path("newbox"),
                                 "bundle_sha256": hashlib.sha256(raw).hexdigest()})
    w.reqbook.put(leaf)
    return w.call(monkeypatch, "register_machine", request=dict(leaf),
                  request_book="reqbook", request_channel=4, committed_at=NOW)


def test_register_machine_records_the_bundles_description(monkeypatch):
    w = World()
    out = _register(w, monkeypatch, _bundle_with(GOOD))
    assert out["status"] == "done", out
    assert w.directory.read_record(dm.machine_path(ALICE, "newbox"))["good_at"] == GOOD


def test_register_machine_without_a_description_is_exactly_as_before(monkeypatch):
    w = World()
    out = _register(w, monkeypatch, _bundle_with(None))
    assert out["status"] == "done", out
    assert "good_at" not in w.directory.read_record(dm.machine_path(ALICE, "newbox"))


@pytest.mark.parametrize("text", ["16 GB of memory", "host studio.local", "10.0.0.5", "x" * 281, "an RTX card"])
def test_register_machine_refuses_a_bundle_whose_description_looks_like_a_spec(monkeypatch, text):
    """A hand-made bundle (the builder would refuse it) carrying a spec-looking `good_at`: nothing is written."""
    doc = dm.build_machine_bundle(ALICE, machine="newbox", addresses=[{"address": NEWBOX, "signature": SIG}],
                                  spec={"os": "macOS"}, fingerprint=FP, nonce="0123456789abcdef" * 2, main=False,
                                  agents=[], holds_root=False)
    raw = dm.bundle_bytes({**doc, "good_at": text})
    w = World()
    out = _register(w, monkeypatch, raw)
    assert out["status"] == "routed" and "well-formed" in out["reason"], out
    assert w.directory.log == [] and w.reqbook.log[next(iter(w.reqbook.log))] == []


def test_the_description_set_at_registration_is_the_one_the_edit_tool_changes(monkeypatch):
    w = World()
    assert _register(w, monkeypatch, _bundle_with(GOOD))["status"] == "done"
    pre = w.call(monkeypatch, "directory_edit_machine", person=ALICE, machine="newbox",
                 changes={"good_at": "better at long running jobs"}, requested_by=ALICE)
    assert pre["before"] == {"good_at": GOOD}
    done = w.call(monkeypatch, "directory_edit_machine", person=ALICE, machine="newbox",
                  changes={"good_at": "better at long running jobs"}, requested_by=ALICE,
                  preview_digest=pre["digest"])
    assert done["status"] == "done"
    assert w.directory.read_record(dm.machine_path(ALICE, "newbox"))["good_at"] == "better at long running jobs"


# ---- review fixes: who counts as the root, headless boxes, bounded reasons, key types, digest binding -------------

def _handle_world(*extra):
    """P (ALICE) is a handle-owned person: their key is the FIRST machine's own address. `hold` (address == P) is
    retired; `hnew` is active. P is no longer a root, only a retired machine's address."""
    w = World()
    w.directory.records.clear()
    for r in extra:
        w.directory.put(r)
    w.directory.put(machine(name="hold", address=ALICE, owner={"handle": HANDLE}, kind="workstation",
                            status="retired", retired_at="2026-12-02T00:00:00Z"))
    w.directory.put(machine(name="hnew", address=NEWBOX, owner={"handle": HANDLE}, kind="workstation"))
    return w


def test_a_retired_first_machines_key_cannot_edit_an_agent(monkeypatch):
    w = _handle_world(commissioned(on="hnew"))
    caps = {"capabilities": ["review_pr", "land_pr"]}
    out = w.edit_agent(monkeypatch, caps, on="hnew", by=ALICE, digest="sha256:" + "0" * 64)
    assert out["status"] == "refused" and "retired, headless or unticked" in out["reason"], out
    assert w.edit_agent(monkeypatch, caps, on="hnew", by=ALICE)["status"] == "refused"      # and no preview either
    assert w.directory.anchors == [] and w.directory.log == []
    assert w.directory.read_record(dm.agent_path(ALICE, "hnew", "docs"))["capabilities"] == ["work_codebook", "open_pr"]


def test_a_retired_first_machines_key_cannot_edit_a_machine_description(monkeypatch):
    w = _handle_world()
    assert w.edit_machine(monkeypatch, {"good_at": GOOD}, name="hnew", by=ALICE)["status"] == "refused"
    assert w.directory.log == [] and w.directory.anchors == []
    # the ACTIVE interactive machine of the same person may ask (here: itself is refused, so use a second machine)
    w.directory.put(machine(name="hother", address=LAPTOP, owner={"handle": HANDLE}, kind="workstation"))
    pre = w.edit_machine(monkeypatch, {"good_at": GOOD}, name="hnew", by=LAPTOP)
    assert w.edit_machine(monkeypatch, {"good_at": GOOD}, name="hnew", by=LAPTOP,
                          digest=pre["digest"])["status"] == "done"


@pytest.mark.parametrize("kind", ["cloud_run", "cloud_vm", "unclassified"])
def test_a_headless_machine_cannot_edit_but_a_workstation_can(monkeypatch, kind):
    w = World(commissioned())
    w.directory.put(machine(name="box", address=NEWBOX, kind=kind))
    assert w.edit_agent(monkeypatch, {"purpose": "x"}, by=NEWBOX)["status"] == "refused"
    assert w.edit_machine(monkeypatch, {"good_at": GOOD}, by=NEWBOX)["status"] == "refused"
    assert w.directory.log == []
    pre = w.edit_agent(monkeypatch, {"purpose": "from a workstation"}, by=LAPTOP)          # laptop is interactive
    assert w.edit_agent(monkeypatch, {"purpose": "from a workstation"}, by=LAPTOP,
                        digest=pre["digest"])["status"] == "done"


BIG = "x" * 100_000


@pytest.mark.parametrize("kw", [
    {"person": BIG}, {"machine": BIG}, {"requested_by": BIG}, {"changes": {BIG: 1}},
    {"changes": {"role": BIG}}, {"changes": {"capabilities": [BIG]}}, {"changes": {"purpose": BIG}},
    {"changes": {"scope": {"namespaces": [BIG]}}}, {"changes": {BIG: 1, "good_at": BIG}}])
def test_every_refusal_reason_stays_small_for_huge_input(monkeypatch, kw):
    import json
    w = World(commissioned())
    for call in (lambda a: w.call(monkeypatch, "directory_edit_agent", agent="docs", **a),
                 lambda a: w.call(monkeypatch, "directory_edit_machine", **a)):
        args = dict(person=ALICE, machine="studio", changes={"purpose": "fine"}, requested_by=ALICE) | kw
        out = call(args)
        assert out["status"] in ("refused", "routed", "preview"), out
        assert len(json.dumps(out)) < 4000, (list(kw), len(json.dumps(out)))
    huge_agent = w.call(monkeypatch, "directory_edit_agent", person=ALICE, machine="studio", agent=BIG,
                        changes={"purpose": "x"}, requested_by=ALICE)
    assert len(str(huge_agent)) < 4000


def test_non_text_field_names_are_refused_not_a_crash(monkeypatch):
    w = World(commissioned())
    for changes in ({1: "x", "purpose": "y"}, {None: "x"}, {("a",): 1, "role": "machine_agent"}):
        assert w.edit_agent(monkeypatch, changes)["status"] == "refused"
        assert w.edit_machine(monkeypatch, changes)["status"] == "refused"
    assert w.directory.log == []


def test_a_confirm_by_another_requester_is_refused(monkeypatch):
    """The digest covers `requested_by`: a preview made as the root cannot be confirmed as another machine."""
    w = World(commissioned())
    pre = w.edit_agent(monkeypatch, {"purpose": "x"}, by=ALICE)
    assert w.edit_agent(monkeypatch, {"purpose": "x"}, by=LAPTOP, digest=pre["digest"])["status"] == "refused"
    mpre = w.edit_machine(monkeypatch, {"good_at": GOOD}, by=ALICE)
    assert w.edit_machine(monkeypatch, {"good_at": GOOD}, by=LAPTOP, digest=mpre["digest"])["status"] == "refused"
    assert w.directory.anchors == []


def test_a_digest_replayed_on_another_target_is_refused(monkeypatch):
    """The digest covers person, machine and agent: a preview of one target cannot confirm an edit of another."""
    w = World(commissioned(), commissioned("docs2", LOW))
    pre = w.edit_agent(monkeypatch, {"purpose": "same words"}, name="docs")
    assert w.edit_agent(monkeypatch, {"purpose": "same words"}, name="docs2", digest=pre["digest"])["status"] == "refused"
    mpre = w.edit_machine(monkeypatch, {"good_at": GOOD}, name="studio")
    assert w.edit_machine(monkeypatch, {"good_at": GOOD}, name="laptop", digest=mpre["digest"])["status"] == "refused"
    # a machine preview is not an agent edit's confirmation either (the digest names the tool)
    assert w.edit_agent(monkeypatch, {"purpose": "same words"}, digest=mpre["digest"])["status"] == "refused"
    assert w.directory.anchors == []


@pytest.mark.parametrize("spelling", [dm.address_key(ALICE), "0x" + dm.address_key(ALICE), ALICE.lower(), ALICE + " ",
                                      ""])
def test_another_spelling_of_the_root_address_is_refused(monkeypatch, spelling):
    w = World(commissioned())
    for out in (w.edit_agent(monkeypatch, {"purpose": "x"}, by=spelling),
                w.edit_machine(monkeypatch, {"good_at": GOOD}, by=spelling)):
        assert out["status"] == "refused", out
    assert w.directory.log == []


# ---- follow-up: other-prefix spelling, merged copies (retired wins), the machine of a lookup, a bad agent name -----

def _respell(address: str, prefix: int = 0) -> str:
    """The same public key as an ss58 address of another network prefix, with a valid checksum."""
    from test_machines import _B58
    key = bytes.fromhex(dm.address_key(address))
    body = bytes([prefix]) + key
    import hashlib as _h
    raw = body + _h.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    v, out = int.from_bytes(raw, "big"), ""
    while v:
        v, r = divmod(v, 58)
        out = _B58[r] + out
    return out


@pytest.mark.parametrize("prefix", [0, 2, 7])
def test_the_roots_key_in_another_ss58_prefix_is_refused(monkeypatch, prefix):
    other = _respell(ALICE, prefix)
    assert other != ALICE
    w = World(commissioned())
    assert w.edit_agent(monkeypatch, {"purpose": "x"}, by=other)["status"] == "refused"
    assert w.edit_machine(monkeypatch, {"good_at": GOOD}, by=other)["status"] == "refused"
    assert w.directory.log == []


def test_a_copy_retired_under_people_beats_an_active_legacy_copy(monkeypatch):
    """The requester's machine is active at the legacy path and RETIRED at /people/: the merged reading is retired,
    so its address cannot ask (retired wins), as for the invites and seats."""
    w = World(commissioned())
    legacy = machine(name="hx", address=NEWBOX, owner={"handle": HANDLE}, kind="workstation")
    w.directory.put(legacy)
    assert w.edit_agent(monkeypatch, {"purpose": "from hx"}, by=NEWBOX)["status"] == "preview"    # both active: may ask
    retired = machine(name="hx", address=NEWBOX, owner={"handle": HANDLE}, kind="workstation", status="retired",
                      retired_at="2026-12-05T00:00:00Z")
    w.directory.records[dm.people_machine_path(HANDLE, "hx")] = retired
    for out in (w.edit_agent(monkeypatch, {"purpose": "from hx"}, by=NEWBOX),
                w.edit_machine(monkeypatch, {"good_at": GOOD}, by=NEWBOX)):
        assert out["status"] == "refused" and "retired, headless or unticked" in out["reason"], out
    assert w.directory.log == [] and w.directory.anchors == []


def test_the_same_agent_name_on_two_machines_is_looked_up_on_the_one_named(monkeypatch):
    w = World(commissioned("docs", SUP, purpose="on studio"), commissioned("docs", LOW, on="laptop",
                                                                         purpose="on laptop"))
    pre = w.edit_agent(monkeypatch, {"purpose": "changed"}, on="laptop", by=ALICE)
    assert pre["status"] == "preview" and pre["before"]["purpose"] == "on laptop", pre
    assert w.edit_agent(monkeypatch, {"purpose": "changed"}, on="laptop", digest=pre["digest"])["status"] == "done"
    assert w.directory.read_record(dm.agent_path(ALICE, "laptop", "docs"))["purpose"] == "changed"
    assert w.directory.read_record(dm.agent_path(ALICE, "studio", "docs"))["purpose"] == "on studio"
    studio = w.edit_agent(monkeypatch, {"purpose": "x"}, on="studio")
    assert studio["before"]["purpose"] == "on studio"
    assert w.edit_agent(monkeypatch, {"purpose": "x"}, on="newbox")["status"] == "routed"      # no such agent there


@pytest.mark.parametrize("name", ["Bad Name!", "", "x" * 41, "UPPER", None, 5])
def test_a_bad_agent_name_is_refused_not_routed(monkeypatch, name):
    w = World(commissioned())
    out = w.call(monkeypatch, "directory_edit_agent", person=ALICE, machine="studio", agent=name,
                 changes={"purpose": "x"}, requested_by=ALICE)
    assert out["status"] == "refused", out
    assert w.directory.log == []


# ---- gaps the hand-mutation run (tests/mutants_machine_agent_edit.py) found --------------------------------------

def test_an_empty_string_digest_is_a_preview_not_a_confirm(monkeypatch):
    w = World()
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, digest="")
    assert out["status"] == "preview" and "digest" in out and w.directory.log == []


def test_an_unchanged_edit_confirms_without_writing(monkeypatch):
    w = World()
    w.directory.put(machine(good_at=GOOD))
    pre = w.edit_machine(monkeypatch, {"good_at": GOOD})
    assert pre["status"] == "preview" and pre["unchanged"] is True
    done = w.edit_machine(monkeypatch, {"good_at": GOOD}, digest=pre["digest"])
    assert done["status"] == "done" and done["unchanged"] is True and done["anchor"] is None
    assert "nothing was written" in done["reason"] and w.directory.anchors == [] and w.directory.pending == []


def test_any_directory_read_error_is_routed_not_raised(monkeypatch):
    w = World()

    def boom(*_a, **_k):
        raise RuntimeError("the book is unreachable")
    monkeypatch.setattr(dm, "person_records", boom)
    for out in (w.edit_machine(monkeypatch, {"good_at": GOOD}), w.edit_agent(monkeypatch, {"purpose": "x"})):
        assert out["status"] == "routed" and "could not be read" in out["reason"], out


def test_the_anchor_is_pinned_to_the_root_read_before_the_records(monkeypatch):
    """A writer that lands while the records are being read moves the root: the pin is the root read FIRST, so
    our anchor is refused rather than silently built over theirs."""
    w = World()
    pre = w.edit_machine(monkeypatch, {"good_at": GOOD})
    real = dm.person_records

    def racing(db, *a, **k):
        out = real(db, *a, **k)
        db.live_root = "theirs"
        return out
    monkeypatch.setattr(dm, "person_records", racing)
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, digest=pre["digest"])
    assert out["status"] == "failed" and w.directory.anchors == [], out


def test_a_1_0_0_machine_is_upgraded_then_edited(monkeypatch):
    w = World()
    old = machine()
    old.pop("addresses")
    old["machine_address"] = STUDIO
    assert dm.is_legacy_machine(old)
    w.directory.put(old)
    pre, done = w.preview_then_apply(lambda c, **k: w.edit_machine(monkeypatch, c, **k), {"good_at": GOOD})
    assert done["status"] == "done", done
    rec = w.directory.read_record(dm.machine_path(ALICE, "studio"))
    assert rec["good_at"] == GOOD and not dm.is_legacy_machine(rec) and "addresses" in rec


def test_a_root_listed_only_by_the_people_copy_cannot_ask(monkeypatch):
    w = World()
    legacy = machine(name="hx", address=NEWBOX, owner={"handle": HANDLE}, kind="workstation")
    w.directory.put(legacy)
    people = dict(legacy, addresses=legacy["addresses"] + [{"address": ALICE, "status": "active",
                                                          "added_at": "2026-12-01T00:00:00Z"}])
    w.directory.records[dm.people_machine_path(HANDLE, "hx")] = people
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, by=ALICE)
    assert out["status"] == "refused" and "retired, headless or unticked" in out["reason"], out


def test_a_machine_cannot_confirm_its_own_edit_with_a_digest_it_computed(monkeypatch):
    """The digest is a plain hash of a public view, so anyone can compute one: the self-check must run at confirm."""
    w = World()
    d = digest_of({"tool": "directory_edit_machine", "person": ALICE, "machine": "studio", "requested_by": STUDIO,
                   "before": {"good_at": None}, "after": {"good_at": GOOD}})
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, by=STUDIO, digest=d)
    assert out["status"] == "refused" and "never edited by the machine itself" in out["reason"], out
    assert w.directory.anchors == []


def test_an_agent_cannot_confirm_its_own_edit_with_a_digest_it_computed(monkeypatch):
    w = World(commissioned())
    pre = w.edit_agent(monkeypatch, {"purpose": "I may do anything"})
    d = digest_of({"tool": "directory_edit_agent", "person": ALICE, "machine": "studio", "agent": "docs",
                   "requested_by": SUP, "before": pre["before"], "after": pre["after"]})
    out = w.edit_agent(monkeypatch, {"purpose": "I may do anything"}, by=SUP, digest=d)
    assert out["status"] == "refused" and "never edited by the agent" in out["reason"], out
    assert w.directory.anchors == []


def test_an_unchanged_edit_confirmed_with_a_wrong_digest_is_refused(monkeypatch):
    w = World()
    w.directory.put(machine(good_at=GOOD))
    out = w.edit_machine(monkeypatch, {"good_at": GOOD}, digest="sha256:" + "0" * 64)
    assert out["status"] == "refused" and "preview it again" in out["reason"], out
