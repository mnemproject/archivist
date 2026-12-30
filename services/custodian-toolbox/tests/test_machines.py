"""Machines in the directory, as custodian tools (organization build plan B1, B1c; O17 R1).

`retire_machine` retires the machine and its agents in the directory and then takes EVERY address on that machine
(the machine's own address and each agent's) off every channel, through the toolbox's `revoke_access` path, read
back. `register_machine` files a machine and its agents. No role, ceiling or cascade is involved any more (O17 R1).
M1 (O16): a machine lists its own addresses (never the root); the root alone approves the first machine;
`add_machine_address` adds one address to an existing machine.

The chain double records every seat and every write, so "nothing was written" is checked as no chain call and no
directory write. Addresses are real prefix-42 ss58 (the directory's builders and paths require them)."""
import hashlib
import json

import pytest
from content import directory_machine as dm
from custodian_toolbox import ToolContext
from custodian_toolbox.registry import TOOLS, dispatch
from custodian_toolbox.tools import governance, machines, revocation
from physical.requests import build_request

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
NOW = "2026-12-07T12:00:00Z"
AT = "2026-12-07T10:00:00Z"
FP = "9f" * 32
SIG = "ab" * 64
NONCE = "0123456789abcdef" * 2


def addr(n: int) -> str:
    body = bytes([42]) + hashlib.sha256(f"r1-{n}".encode()).digest()
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    v, out = int.from_bytes(raw, "big"), ""
    while v:
        v, r = divmod(v, 58)
        out = _B58[r] + out
    return out


CUST = addr(0)
ALICE, BOB = addr(1), addr(2)
STUDIO, LAPTOP, NEWBOX = addr(10), addr(11), addr(12)
SUP, LOW, SIDE, BOBS = addr(20), addr(21), addr(22), addr(30)


class Signer:
    ss58_address = CUST


class Chain:
    """The ACL surface `revocation` reads and writes. `log` holds every write."""

    def __init__(self):
        self.actants: dict = {}
        self.listeners: dict = {}
        self.log: list = []
        self.fail_remove: set = set()
        self.total = 20

    def seat(self, ch, address, tier="writer"):
        if tier == "writer":
            self.actants.setdefault(ch, []).append(address)
        self.listeners.setdefault(ch, []).append(address)

    def seats_of(self, address):
        return {(ch, t) for t, table in (("writer", self.actants), ("reader", self.listeners))
                for ch, held in table.items() if address in held}

    def channel_actants(self, ch):
        return list(self.actants.get(ch, []))

    def channel_listeners(self, ch):
        return list(self.listeners.get(ch, []))

    def is_listener(self, ch, address):
        return address in self.listeners.get(ch, [])

    def channels_for_listener(self, address):
        return [ch for ch, held in self.listeners.items() if address in held]

    def principal_channel_of(self, address):
        return None

    def total_channels(self):
        return self.total

    def channel_configurator_of(self, ch):
        return CUST

    def remove_actant(self, ch, address, *, signer):
        self.log.append(("remove_actant", ch, address))
        if (ch, address) in self.fail_remove:
            raise RuntimeError("chain refused")
        self.actants[ch].remove(address)

    def remove_listener(self, ch, address, *, signer):
        self.log.append(("remove_listener", ch, address))
        if (ch, address) in self.fail_remove:
            raise RuntimeError("chain refused")
        self.listeners[ch].remove(address)


class Stack:
    def __init__(self, chain):
        self.mnembook = chain


class DirBook:
    """The deployment's directory book: the Databook surface `content.directory_machine` uses, path-keyed."""

    def __init__(self):
        self.records, self.log, self.types, self.pending = {}, [], {}, []

    def put(self, rec):
        path = (dm.machine_path(rec["person"], rec["machine"]) if rec["ytype"] == dm.MACHINE_YTYPE
                else dm.agent_path(rec["person"], rec["machine"], rec["agent"]))
        self.records[path] = dict(rec)

    def list_records(self, folder, *, where=None):
        pre = f"/{folder.strip('/')}/"
        return [dict(r) for p, r in sorted(self.records.items()) if p.startswith(pre) and (where is None or where(r))]

    def has_path(self, path):
        return path in self.records

    def read_record(self, path):
        return dict(self.records[path])

    def define_type(self, doc, *, signer, if_absent=True):
        self.types[doc["name"]] = doc["$version"]

    def file_record(self, rec, path, *, signer, ytype=None, anchor=False, committed_at=None):
        self.log.append(("dir_file", path))
        self.records[path] = dict(rec)
        self.pending.append(path)
        return "kuri", path

    def anchor(self, *, signer, committed_at):
        if not self.pending:
            return None
        self.pending = []
        self.log.append(("dir_anchor",))
        return "kuri:dir-anchor"


class RequestBook:
    def __init__(self):
        self.leaves, self.log = {}, {}

    def put(self, leaf):
        self.leaves[leaf["uuid"]] = dict(leaf)
        self.log[leaf["uuid"]] = []

    def get_request(self, uuid, *, created_at):
        leaf = self.leaves.get(uuid)
        return dict(leaf) if leaf and leaf["created_at"] == created_at else None

    def update_request_status(self, uuid, status, *, created_at, signer, committed_at, result=None, expect_status=None):
        self.log[uuid].append((status, result))
        merged = {**(self.leaves[uuid].get("result") or {}), **(result or {})}
        self.leaves[uuid] = {**self.leaves[uuid], "status": status, **({"result": merged} if merged else {})}


DEP = {"directory_databook": {"uuid": "bk-dir", "channel": 9}, "genesis": "0xg", "deployment_name": "d",
       "custodian_principal_channel": 1}


def machine(person=ALICE, name="studio", address=STUDIO, **kw):
    at = kw.pop("joined_at", "2026-12-01T00:00:00Z")
    st = "retired" if kw.get("status") == "retired" else "active"
    addrs = kw.pop("addresses", None) or [address]
    addrs = [{"address": a, "status": st, "added_at": at} if isinstance(a, str) else a for a in addrs]
    return dm.build_machine(person, name, addresses=addrs, spec={"os": "macOS"}, fingerprint=FP, joined_at=at,
                            **kw)


def agent(name, address, *, on="studio", person=ALICE, reports_to=None, **kw):
    return dm.build_agent_identity(person, on, name, address=address, environment="claude-code",
                                   responsible=person, created_at="2026-12-01T00:00:00Z", reports_to=reports_to,
                                   **kw)


def directory(*records):
    """A directory book holding `records` at their real paths."""
    d = DirBook()
    for r in records:
        d.put(r)
    return d


class World:
    def __init__(self, *records):
        self.chain = Chain()
        self.stack = Stack(self.chain)
        self.directory = DirBook()
        self.reqbook = RequestBook()
        for r in (machine(), machine(name="laptop", address=LAPTOP), *records):
            self.directory.put(r)

    def call(self, monkeypatch, kind, **kw):
        monkeypatch.setattr(governance, "_live_request_book", lambda *a: self.reqbook)
        monkeypatch.setattr(machines, "directory_book", lambda *_a, **_k: self.directory)
        # this fake stack opens no databook: the mark itself is tests/test_revocation.py's and test_settled_writers.py's
        monkeypatch.setattr(revocation, "_record_revoked", lambda *_a, **_k: "handle")
        monkeypatch.setattr(revocation, "_close_invites", lambda *_a, **_k: [])       # tests/test_address_lane_end_to_end.py's
        ctx = ToolContext(stack=self.stack, signer=Signer())
        return dispatch(kind, ctx, {"committed_at": NOW, "deployment": DEP, **kw})


# ---- the role tools and the cascade are gone ------------------------------------------------------------------------

def test_the_role_tools_and_the_ceiling_reconcile_are_not_registered():
    for gone in ("grant_role", "revoke_role", "reconcile_agent_ceilings"):
        assert gone not in TOOLS
    assert {"retire_machine", "register_machine", "add_machine_address", "revoke_access"} <= set(TOOLS)


# ---- retire_machine: every address on the machine is taken off every channel ---------------------------------------

def test_retire_machine_removes_the_seats_of_every_address_on_that_machine(monkeypatch):
    w = World(agent("sup", SUP), agent("low", LOW, reports_to=SUP), agent("side", SIDE, on="laptop"))
    for a in (STUDIO, SUP, LOW, SIDE, ALICE):
        w.chain.seat(5, a)
    w.chain.seat(6, SUP, "reader")
    w.chain.seat(7, STUDIO)
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert out["status"] == "done", out
    assert out["addresses"][0] == STUDIO and sorted(out["addresses"]) == sorted([STUDIO, SUP, LOW])
    for a in (STUDIO, SUP, LOW):
        assert w.chain.seats_of(a) == set(), a
    assert w.chain.seats_of(SIDE) == {(5, "writer"), (5, "reader")}         # another machine's agent stays
    assert w.chain.seats_of(ALICE) == {(5, "writer"), (5, "reader")}        # the person is not the machine
    assert [r["status"] for r in out["revoked"]] == ["done", "done", "done"]
    assert w.directory.read_record(dm.machine_path(ALICE, "studio"))["status"] == "retired"
    assert w.directory.read_record(dm.agent_path(ALICE, "studio", "sup"))["status"] == "retired"
    assert w.directory.read_record(dm.agent_path(ALICE, "laptop", "side"))["status"] == "active"


@pytest.mark.parametrize("said, status", [("deferred (ConcurrentChange) — re-run to record it", "incomplete"),
                                          ("not known: the anchor raised", "incomplete"), ("marked revoked", "done"),
                                          ("not in the directory", "done")])
def test_retire_machine_is_not_done_while_an_address_may_still_read_active(monkeypatch, said, status):
    w = World()
    monkeypatch.setattr(revocation, "revoke_access",
                        lambda ctx, *, address, **k: {"status": "done", "address": address, "directory": said})
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert out["status"] == status and ("re-run to finish" in out["reason"]) == (status == "incomplete"), out


def test_retire_machine_reports_agents_elsewhere_whose_chain_broke(monkeypatch):
    w = World(agent("sup", SUP), agent("low", LOW, on="laptop", reports_to=SUP))
    w.chain.seat(5, LOW)
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert out["status"] == "done" and [a for a, _why in out["broken_chains"]] == [LOW]
    assert w.chain.seats_of(LOW) == {(5, "writer"), (5, "reader")}          # not on the retired machine
    assert "KEEP the seats they already hold" in out["reason"] and "only new seats are refused" in out["reason"]


def test_retire_machine_takes_every_address_of_a_multi_address_machine_and_never_the_root(monkeypatch):
    """M1: a machine with two addresses loses both; the root (only `holds_root` on it) keeps its seats."""
    w = World()
    w.directory.records.clear()
    w.directory.put(machine(name="studio", addresses=[STUDIO, NEWBOX], holds_root=True))
    w.directory.put(agent("sup", SUP))
    for a in (ALICE, STUDIO, NEWBOX, SUP):
        w.chain.seat(5, a)
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert out["status"] == "done", out
    assert out["addresses"] == [STUDIO, NEWBOX, SUP] and out["kept"] == []
    for a in (STUDIO, NEWBOX, SUP):
        assert w.chain.seats_of(a) == set(), a
    assert w.chain.seats_of(ALICE) == {(5, "writer"), (5, "reader")}         # the root is never a machine's
    rec = w.directory.read_record(dm.machine_path(ALICE, "studio"))
    assert [a["status"] for a in rec["addresses"]] == ["retired", "retired"] and rec["holds_root"] is True


def test_a_1_0_0_first_machine_on_the_root_retires_without_touching_the_root(monkeypatch):
    """A B1 record whose `machine_address` was the root: it is still retired (a retirement is never refused), written
    back as a retired 1.1.0 record with no address and holds_root; its agents lose their seats; the root keeps its
    seats and is listed under `kept`, so the status is `incomplete` (as R1)."""
    w = World()
    w.directory.records.clear()
    old = {k: v for k, v in machine(name="studio").items() if k != "addresses"}
    old["machine_address"] = ALICE
    w.directory.put(old)
    w.directory.put(agent("sup", SUP))
    w.chain.seat(5, ALICE)
    w.chain.seat(5, SUP)
    assert machines.machine_addresses([old, agent("sup", SUP)], ALICE, "studio") == [SUP]
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert out["status"] == "incomplete", out
    rec = w.directory.read_record(dm.machine_path(ALICE, "studio"))
    assert rec["status"] == "retired" and rec["addresses"] == [] and rec["holds_root"] is True
    assert "machine_address" not in rec
    assert w.directory.read_record(dm.agent_path(ALICE, "studio", "sup"))["status"] == "retired"
    assert w.chain.seats_of(SUP) == set() and [r["address"] for r in out["revoked"]] == [SUP]
    assert w.chain.seats_of(ALICE) == {(5, "writer"), (5, "reader")}
    assert [k["address"] for k in out["kept"]] == [ALICE] and "revoke_person" in out["reason"]
    assert "re-keying" in out["note"]


def test_a_re_run_on_a_retired_root_keyed_record_still_keeps_the_root(monkeypatch):
    """The first run writes the 1.0.0 root-keyed record back as retired 1.1.0 (holds_root, no address); a second run
    must still list the root under `kept` and say `incomplete`, never `done`: the root still holds those seats."""
    w = World()
    w.directory.records.clear()
    old = {k: v for k, v in machine(name="studio").items() if k != "addresses"}
    old["machine_address"] = ALICE
    w.directory.put(old)
    w.directory.put(agent("sup", SUP))
    w.chain.seat(5, ALICE)
    w.chain.seat(5, SUP)
    first = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    again = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    for out in (first, again):
        assert out["status"] == "incomplete", out
        assert [k["address"] for k in out["kept"]] == [ALICE] and "revoke_person" in out["reason"]
    assert again["anchor"] is None and "it already was" in again["reason"]
    assert w.chain.seats_of(ALICE) == {(5, "writer"), (5, "reader")}


def test_a_retired_holds_root_machine_with_addresses_is_not_root_keyed(monkeypatch):
    w = World()
    w.directory.put(machine(name="studio", holds_root=True))
    w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    again = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert again["status"] == "done" and again["kept"] == []


def test_retiring_a_holds_root_machine_notes_the_words_may_be_exposed(monkeypatch):
    w = World()
    w.directory.put(machine(name="studio", holds_root=True))
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert out["status"] == "done" and "recovery words" in out["note"] and "re-keying" in out["reason"]
    plain = World().call(monkeypatch, "retire_machine", person=ALICE, machine="laptop")
    assert "note" not in plain


def test_a_removal_the_chain_refuses_leaves_the_machine_retired_and_says_incomplete(monkeypatch):
    w = World(agent("sup", SUP))
    w.chain.seat(5, SUP)
    w.chain.seat(6, STUDIO)
    w.chain.fail_remove.add((5, SUP))
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert out["status"] == "incomplete" and "re-run" in out["reason"] and SUP in out["reason"]
    assert w.directory.read_record(dm.machine_path(ALICE, "studio"))["status"] == "retired"
    assert w.chain.seats_of(STUDIO) == set()
    w.chain.fail_remove.clear()                                              # a re-run finishes it
    again = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert again["status"] == "done" and w.chain.seats_of(SUP) == set() and "it already was" in again["reason"]


def test_the_custodians_own_principal_book_seat_is_never_touched(monkeypatch):
    w = World(agent("sup", SUP))
    w.chain.seat(1, SUP)
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert out["status"] == "incomplete" and w.chain.seats_of(SUP) == {(1, "writer"), (1, "reader")}


def test_a_chain_that_cannot_be_read_is_reported_never_called_done(monkeypatch):
    w = World(agent("sup", SUP))
    w.chain.total_channels = lambda: (_ for _ in ()).throw(RuntimeError("relay down"))
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="studio")
    assert out["status"] == "incomplete" and "could not read the chain" in out["reason"]
    assert w.directory.read_record(dm.machine_path(ALICE, "studio"))["status"] == "retired"


@pytest.mark.parametrize("person, name, why", [
    ("not-an-address", "studio", "person"),
    (ALICE, "Bad Name", "machine name"),
    (ALICE, "nosuch", "no machine named"),
])
def test_retire_machine_refusals_write_nothing(monkeypatch, person, name, why):
    w = World(agent("sup", SUP))
    w.chain.seat(5, SUP)
    out = w.call(monkeypatch, "retire_machine", person=person, machine=name)
    assert out["status"] == "routed" and why in out["reason"] and "nothing was written" in out["reason"]
    assert w.directory.log == [] and w.chain.log == []


def test_machine_addresses_lists_the_machine_then_its_agents_of_any_status():
    recs = [machine(addresses=[STUDIO, NEWBOX]), agent("a", SUP),
            agent("b", LOW, status="retired", retired_at="2026-12-02T00:00:00Z"), agent("c", SIDE, on="laptop")]
    assert machines.machine_addresses(recs, ALICE, "studio") == [STUDIO, NEWBOX, SUP, LOW]
    assert machines.machine_addresses(recs, BOB, "studio") == []


# ---- register_machine: files the machine and its agents, nothing else ---------------------------------------------

def _bundle(machine_name="newbox", address=NEWBOX, agents=(), main=False, person=ALICE, addresses=None,
            holds_root=False):
    addrs = [{"address": a, "signature": SIG} for a in (addresses or [address])]
    b = dm.build_machine_bundle(person, machine=machine_name, addresses=addrs, spec={"os": "macOS"}, fingerprint=FP,
                                nonce=NONCE, main=main, agents=list(agents), holds_root=holds_root)
    return dm.bundle_bytes(b)


def _a(name, address, reports_to=None):
    e = {"agent": name, "address": address, "environment": "claude-code", "signature": SIG}
    if reports_to:
        e["reports_to"] = reports_to
    return e


def _register(w, monkeypatch, raw, *, requester=STUDIO, digest=None, verify=True, machine_name="newbox"):
    monkeypatch.setattr(machines, "_principal_bundle", lambda *a: raw)
    monkeypatch.setattr(machines, "_verifier", lambda: (lambda addr_, msg, sig: verify))
    leaf = build_request("register_machine", ALICE, requester, created_at=AT,
                         params={"machine": machine_name, "bundle_path": dm.bundle_path(machine_name),
                                 "bundle_sha256": digest or hashlib.sha256(raw or b"").hexdigest()})
    w.reqbook.put(leaf)
    w.leaf = leaf["uuid"]
    return w.call(monkeypatch, "register_machine", request=dict(leaf),
                  request_book="reqbook", request_channel=4)


def test_a_machine_and_its_agents_are_filed_supervisors_first(monkeypatch):
    w = World(agent("sup", SUP))
    raw = _bundle(agents=[_a("low", LOW, reports_to=SIDE), _a("side", SIDE, reports_to=SUP)], main=True)
    out = _register(w, monkeypatch, raw)
    assert out["status"] == "done", out
    assert [(f["what"], f["name"]) for f in out["filed"]] == [("machine", "newbox"), ("agent", "side"),
                                                              ("agent", "low"), ("availability", "newbox")]
    assert w.directory.read_record(dm.agent_path(ALICE, "newbox", "low"))["reports_to"] == SIDE
    assert "cascade" not in out and w.reqbook.leaves[w.leaf]["status"] == "done"
    assert w.chain.log == []                                    # registering seats nobody


def test_the_first_machine_is_approved_by_the_root_only(monkeypatch):
    """O16: the first machine has its own address; the ROOT (the person's own address) is its only approver."""
    w = World()
    w.directory.records.clear()
    out = _register(w, monkeypatch, _bundle("studio", STUDIO, holds_root=True), requester=ALICE,
                    machine_name="studio")
    assert out["status"] == "done", out
    rec = w.directory.read_record(dm.machine_path(ALICE, "studio"))
    assert [a["address"] for a in rec["addresses"]] == [STUDIO] and rec["holds_root"] is True
    w2 = World()
    w2.directory.records.clear()
    out = _register(w2, monkeypatch, _bundle("studio", STUDIO), requester=STUDIO, machine_name="studio")
    assert out["status"] == "routed" and "O6" in out["reason"]                 # it cannot approve itself
    assert w2.directory.log == []


def test_after_the_first_the_root_or_an_active_machine_approves(monkeypatch):
    out = _register(World(), monkeypatch, _bundle(), requester=ALICE)
    assert out["status"] == "done", out
    out = _register(World(), monkeypatch, _bundle(), requester=LAPTOP)
    assert out["status"] == "done", out


def test_a_machine_address_equal_to_the_root_is_refused(monkeypatch):
    raw = dm.bundle_bytes({"person": ALICE, "machine": "newbox", "addresses": [{"address": ALICE, "signature": SIG}],
                           "holds_root": False, "spec": {}, "fingerprint": FP, "main": False, "agents": [],
                           "nonce": NONCE})
    w = World()
    out = _register(w, monkeypatch, raw, requester=ALICE)
    assert out["status"] == "routed" and "well-formed" in out["reason"] and w.directory.log == []


def test_a_multi_address_machine_is_registered(monkeypatch):
    w = World()
    out = _register(w, monkeypatch, _bundle(addresses=[NEWBOX, BOBS], agents=[_a("low", LOW)]))
    assert out["status"] == "done" and "2 address(es)" in out["reason"], out
    rec = w.directory.read_record(dm.machine_path(ALICE, "newbox"))
    assert [a["address"] for a in rec["addresses"]] == [NEWBOX, BOBS]
    assert dm.identities_of(dm.person_records(w.directory, ALICE)).count(BOBS) == 1


@pytest.mark.parametrize("case, why", [
    ("digest", "sha256 differs"),
    ("signature", "well-formed, signed bundle"),
    ("requester", "O6"),
    ("stranger", "O6"),
    ("missing", "no bundle"),
    ("dangling", "reports_to chain"),
])
def test_register_machine_refusals_write_nothing(monkeypatch, case, why):
    w = World(agent("sup", SUP))
    raw = _bundle(agents=[_a("low", LOW, reports_to=SUP if case != "dangling" else BOBS)])
    kw = {}
    if case == "digest":
        kw["digest"] = "0" * 64
    elif case == "signature":
        kw["verify"] = False
    elif case == "requester":
        kw["requester"] = SUP                       # an agent never registers a machine
    elif case == "stranger":
        kw["requester"] = BOB
    elif case == "missing":
        raw = None
        kw["digest"] = "0" * 64
    out = _register(w, monkeypatch, raw, **kw)
    assert out["status"] == "routed" and why in out["reason"], out
    assert w.directory.log == [] and w.reqbook.log[w.leaf] == []


def test_a_register_that_fails_midway_settles_failed_naming_what_landed(monkeypatch):
    w = World(agent("sup", SUP))

    def boom(*a, **k):
        raise RuntimeError("anchor failed")
    monkeypatch.setattr(dm, "file_availability", boom)
    out = _register(w, monkeypatch, _bundle(agents=[_a("low", LOW, reports_to=SUP)], main=True))
    assert out["status"] == "failed" and "availability" in out["reason"] and "agent low" in out["reason"]
    assert w.reqbook.leaves[w.leaf]["status"] == "failed"


def test_the_bundle_never_reaches_the_public_leaf(monkeypatch):
    w = World()
    out = _register(w, monkeypatch, _bundle(agents=[_a("low", LOW)]))
    leaf = json.dumps(w.reqbook.leaves[w.leaf])
    assert out["status"] == "done" and NEWBOX not in leaf and FP not in leaf and LOW not in leaf


# ---- add_machine_address: M1's request, fulfilled -----------------------------------------------------------------

def _abundle(address=NEWBOX, machine_name="studio", person=ALICE):
    return dm.bundle_bytes(dm.build_address_bundle(person, machine=machine_name, address=address, signature=SIG,
                                                   nonce=NONCE))


def _add(w, monkeypatch, raw, *, requester=STUDIO, digest=None, verify=True, machine_name="studio"):
    seen = []
    monkeypatch.setattr(machines, "_principal_bundle", lambda *a: (seen.append(a[-1]), raw)[1])
    monkeypatch.setattr(machines, "_verifier", lambda: (lambda addr_, msg, sig: verify(addr_, msg)
                                                        if callable(verify) else verify))
    leaf = build_request("add_machine_address", ALICE, requester, created_at=AT,
                         params={"machine": machine_name, "bundle_path": dm.address_bundle_path(machine_name),
                                 "bundle_sha256": digest or hashlib.sha256(raw or b"").hexdigest()})
    w.reqbook.put(leaf)
    w.leaf = leaf["uuid"]
    out = w.call(monkeypatch, "add_machine_address", request=dict(leaf),
                 request_book="reqbook", request_channel=4)
    assert not seen or seen == [dm.address_bundle_path(machine_name)]
    return out


def test_add_machine_address_round_trip(monkeypatch):
    w = World()
    signed = []
    out = _add(w, monkeypatch, _abundle(), verify=lambda a, m: (signed.append((a, m)), True)[1])
    assert out["status"] == "done", out
    assert signed == [(NEWBOX, dm.address_signing_message(ALICE, NEWBOX, "studio", NONCE))]   # the NEW address signed
    rec = w.directory.read_record(dm.machine_path(ALICE, "studio"))
    assert [a["address"] for a in rec["addresses"]] == [STUDIO, NEWBOX] and rec["addresses"][1]["added_at"] == NOW
    assert w.reqbook.leaves[w.leaf]["status"] == "done" and w.chain.log == []      # seats nobody
    again = _add(w, monkeypatch, _abundle())
    assert again["status"] == "done" and "already was" in again["reason"]
    assert _add(World(), monkeypatch, _abundle(), requester=ALICE)["status"] == "done"   # the root may


@pytest.mark.parametrize("case, why", [
    ("unsigned", "signed by the new address itself"),
    ("digest", "sha256 differs"),
    ("agent", "never an agent"),
    ("stranger", "may not add"),
    ("root", "signed by the new address itself"),
    ("claimed", "signed by the new address itself"),
    ("nosuch", "signed by the new address itself"),
    ("missing", "no address bundle"),
])
def test_add_machine_address_refusals_write_nothing(monkeypatch, case, why):
    w = World(agent("sup", SUP), machine(BOB, "mac", BOBS))
    raw, kw = _abundle(), {}
    if case == "unsigned":
        kw["verify"] = lambda a, m: a != NEWBOX                 # every signature but the new address's
    elif case == "digest":
        kw["digest"] = "0" * 64
    elif case == "agent":
        kw["requester"] = SUP
    elif case == "stranger":
        kw["requester"] = BOB
    elif case == "root":
        raw = dm.bundle_bytes({"person": ALICE, "machine": "studio", "address": ALICE, "signature": SIG,
                               "nonce": NONCE})
    elif case == "claimed":
        raw = _abundle(address=BOBS)
    elif case == "nosuch":
        raw = _abundle(machine_name="nosuch")
        kw["machine_name"] = "nosuch"
    elif case == "missing":
        raw, kw["digest"] = None, "0" * 64
    out = _add(w, monkeypatch, raw, **kw)
    assert out["status"] == "routed" and why in out["reason"], out
    assert w.directory.log == [] and w.reqbook.log[w.leaf] == []


def test_retire_machine_retires_both_copies_of_a_handle_owned_machine(monkeypatch):
    """machine 1.3.0 (actants PR B, review round 1): a handle-owned record lives at its old path AND under /people/;
    retiring it retires both copies, the old one first, in the one anchor."""
    w = World()
    rec = dm.build_machine(ALICE, "newbox", addresses=[NEWBOX], spec={}, fingerprint=None, joined_at=AT,
                           owner={"handle": "k3m9q2xt"}, kind="workstation")
    old, new = dm.machine_paths_of(rec)
    w.directory.records[old] = dict(rec)
    w.directory.records[new] = dict(rec)
    w.chain.seat(5, NEWBOX)
    out = w.call(monkeypatch, "retire_machine", person=ALICE, machine="newbox")
    assert out["status"] == "done", out
    assert w.chain.seats_of(NEWBOX) == set()
    assert [e[1] for e in w.directory.log if e[0] == "dir_file"][-2:] == [old, new]
    for p in (old, new):
        r = w.directory.read_record(p)
        assert r["status"] == "retired" and all(e["status"] == "retired" for e in r["addresses"]), p
