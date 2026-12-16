"""AG1: `commission_agent` — preview then confirm, the seat plan, the required bounded seat term, the walls.

Uses PT2's directory double (one pinned anchor, a concurrent writer fails the commission). The seat reads and the term
write are seams (`_person_holds`, `_agent_holds`, `_set_term`) replaced here by doubles that record their calls."""
import pytest
from content import directory_machine as dm
from custodian_toolbox import ToolContext
from custodian_toolbox.registry import TOOLS, dispatch
from custodian_toolbox.tools import commission_agent as ca, machine_agent_edit, machines
from test_machine_agent_edit import PinnedDir
from test_machines import ALICE, BOB, CUST, DEP, LAPTOP, LOW, NOW, STUDIO, SUP, Chain, Signer, Stack, agent, machine

HANDLE = "abcdefgh"
NS = "/research/docs"
BOOK = "11111111-2222-4333-8444-555555555555"
END = "2027-01-10T00:00:00Z"                       # 28 days after NOW (2026-12-07T12:00:00Z)
GOOD = dict(machine="studio", agent="docs", address=SUP, environment="claude-code", handle=HANDLE,
            role="machine_agent", purpose="works the docs codebook", capabilities=["work_codebook", "open_pr"],
            listen_on=[NS], work_on=[BOOK], ends_at=END)


class W:
    def __init__(self, *records):
        self.directory = PinnedDir()
        for r in (machine(), machine(name="laptop", address=LAPTOP), *records):
            self.directory.put(r)
        self.holds = {("namespace", NS): True, ("book", BOOK): True}
        self.agent_tier = {NS: ""}
        self.term_calls = []
        self.term_result = None

    def _holds(self, addrs, kind, ref, tier):
        self.asked.append((tuple(addrs), kind, ref, tier))
        return self.holds.get((kind, ref))

    def call(self, mp, *, by=ALICE, digest=None, **over):
        mp.setattr(machine_agent_edit, "directory_book", lambda *_a, **_k: self.directory)
        mp.setattr(ca, "directory_book", lambda *_a, **_k: self.directory)
        mp.setattr(ca, "_host_now", lambda: NOW)
        self.asked = []
        mp.setattr(ca, "_person_holds", lambda ctx, dep, addrs, kind, ref, tier: self._holds(addrs, kind, ref, tier))
        mp.setattr(ca, "_agent_holds", lambda ctx, dep, addr, path: self.agent_tier.get(path))

        def term(ctx, dep, addr, path, ends, **k):
            if self.term_result is not None:
                if isinstance(self.term_result, Exception):
                    raise self.term_result
                return self.term_result
            self.term_calls.append((addr, path, ends, k))
            return {"status": "done"}
        mp.setattr(ca, "_set_term", term)
        ctx = ToolContext(stack=Stack(Chain()), signer=Signer())
        params = {**GOOD, "person": ALICE, "requested_by": by, "deployment": DEP, "preview_digest": digest,
                  "now": NOW, **over}
        return dispatch("commission_agent", ctx, params)

    def go(self, mp, **kw):
        pre = self.call(mp, **kw)
        assert pre["status"] == "preview", pre
        return pre, self.call(mp, digest=pre["digest"], **kw)

    def rec(self):
        return self.directory.read_record(dm.agent_path(ALICE, "studio", "docs"))


def test_registered_but_not_a_request_kind():
    assert "commission_agent" in TOOLS
    from physical.requests import REQUEST_KINDS
    assert "commission_agent" not in REQUEST_KINDS            # inert, as PT2's tools are


def test_preview_writes_nothing_and_confirm_writes_one_pinned_anchor(monkeypatch):
    w = W()
    pre = w.call(monkeypatch)
    assert pre["status"] == "preview" and w.directory.log == [] and w.directory.anchors == []
    assert pre["record"]["scope"] == {"namespaces": [NS], "books": [BOOK]}
    assert [(r["kind"], r["tier"]) for r in pre["plan"]] == [("namespace", "listener"), ("book", "actant")]
    done = w.call(monkeypatch, digest=pre["digest"])
    assert done["status"] == "done" and done["anchor"] == "kuri:pinned", done
    assert len(w.directory.anchors) == 1 and w.directory.anchors[0][0] == "r0"
    rec = w.rec()
    assert rec["commissioned_by"] == HANDLE and rec["address"] == SUP and rec["status"] == "active"
    assert rec["capabilities"] == ["work_codebook", "open_pr"]


def test_confirm_without_the_clock_of_the_preview_still_matches(monkeypatch):
    w = W()
    pre = w.call(monkeypatch)
    done = w.call(monkeypatch, digest=pre["digest"], now="2026-12-07T12:30:00Z")
    assert done["status"] == "done"


def test_the_plan_is_listener_on_the_namespace_and_actant_on_named_books_only(monkeypatch):
    w = W()
    _pre, done = w.go(monkeypatch)
    assert {(r["kind"], r["tier"]) for r in done["plan"]} == {("namespace", "listener"), ("book", "actant")}
    assert all(r["ends_at"] == END for r in done["plan"])


@pytest.mark.parametrize("field", ["tier", "actant_on", "seat", "private_key", "seed", "mnemonic", "channel"])
def test_a_tier_a_seat_or_key_is_never_a_parameter(monkeypatch, field):
    w = W()
    out = w.call(monkeypatch, **{field: "actant"})
    assert out["status"] == "refused" and field in out["reason"] and w.directory.log == [], out


def test_a_namespace_or_book_the_person_does_not_hold_is_refused(monkeypatch):
    for key in (("namespace", NS), ("book", BOOK)):
        w = W()
        w.holds[key] = False
        out = w.call(monkeypatch)
        assert out["status"] == "refused" and "never given more than the person holds" in out["reason"], out
        assert w.directory.log == []
        w.holds[key] = None                                     # unreadable: fail closed
        assert w.call(monkeypatch)["status"] == "refused"


def test_the_default_book_read_fails_closed():
    assert ca._person_holds(None, {}, [ALICE], "book", BOOK, "actant") is None
    assert ca._person_holds(None, {}, [ALICE], "namespace", NS, "listener") is None         # no stack to read: still closed


def test_an_empty_plan_is_refused(monkeypatch):
    w = W()
    out = w.call(monkeypatch, listen_on=[], work_on=[])
    assert out["status"] == "refused" and "empty" in out["reason"]


class _Holds(dict):
    def get(self, key, default=None):          # the person holds everything: only the list walls can refuse
        return True


@pytest.mark.parametrize("over", [{"listen_on": "x"}, {"work_on": [1]}, {"work_on": "x"},
                                  {"listen_on": [f"/a/b{i}" for i in range(33)]},
                                  {"work_on": [f"11111111-2222-4333-8444-{i:012d}" for i in range(33)]}])
def test_malformed_plan_lists_are_refused(monkeypatch, over):
    w = W()
    w.holds = _Holds()
    out = w.call(monkeypatch, **over)
    assert out["status"] == "refused" and "is a list of at most 32 texts" in out["reason"], out


# ---- the seat term ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("ends, why", [
    ("", "required"), (None, "required"), ("tomorrow", "required"), ("2027-01-10T00:00:00", "required"),   # no tz
    ("2026-12-07T12:00:00Z", "not after now"), ("2026-12-01T00:00:00Z", "not after now"),
    ("2027-03-07T12:00:01Z", "too far off"), ("2030-01-01T00:00:00Z", "too far off"),
])
def test_a_missing_past_or_unbounded_term_is_refused(monkeypatch, ends, why):
    w = W()
    out = w.call(monkeypatch, ends_at=ends)
    assert out["status"] == "refused" and why in out["reason"], out
    assert w.directory.log == []


def test_the_term_edges(monkeypatch):
    w = W()
    assert w.call(monkeypatch, ends_at="2026-12-07T12:00:01Z")["status"] == "preview"       # just after now
    assert w.call(monkeypatch, ends_at="2027-03-07T12:00:00Z")["status"] == "preview"       # exactly 90 days


def test_a_seat_the_agent_already_holds_gets_its_term_and_one_not_yet_made_is_pending(monkeypatch):
    w = W()
    w.agent_tier[NS] = "listener"
    _pre, done = w.go(monkeypatch)
    assert w.term_calls and w.term_calls[0][:3] == (SUP, NS, END)
    assert [t["term"] for t in done["terms"]] == ["done", "pending_seat"]                     # the book is pending
    w2 = W()
    _pre, done2 = w2.go(monkeypatch)
    assert w2.term_calls == [] and [t["term"] for t in done2["terms"]] == ["pending_seat", "pending_seat"]


def test_an_agent_already_more_than_a_listener_gets_no_term_and_is_reported(monkeypatch):
    w = W()
    w.agent_tier[NS] = "actant"
    _pre, done = w.go(monkeypatch)
    assert w.term_calls == [] and done["terms"][0]["term"] == "refused"


# ---- who asks, which machine ------------------------------------------------------------------------------------

def test_the_agent_itself_its_machine_another_agent_and_a_stranger_cannot_commission(monkeypatch):
    w = W(agent("other", LOW, on="laptop"))
    for by in (SUP, STUDIO, LOW, BOB):
        out = w.call(monkeypatch, by=by)
        assert out["status"] == "refused", (by, out)
    assert w.directory.log == []
    pre = w.call(monkeypatch)
    assert w.call(monkeypatch, by=SUP, digest=pre["digest"])["status"] == "refused" and w.directory.anchors == []


def test_the_root_and_another_active_workstation_can(monkeypatch):
    for by in (ALICE, LAPTOP):
        w = W()
        _pre, done = w.go(monkeypatch, by=by)
        assert done["status"] == "done", (by, done)


def test_a_retired_or_headless_machines_address_cannot_commission(monkeypatch):
    w = W()
    w.directory.put(machine(name="laptop", address=LAPTOP, status="retired", retired_at="2026-12-02T00:00:00Z"))
    assert w.call(monkeypatch, by=LAPTOP)["status"] == "refused"
    w2 = W()
    w2.directory.put(machine(name="laptop", address=LAPTOP, kind="cloud_vm"))               # headless
    out = w2.call(monkeypatch, by=LAPTOP)
    assert out["status"] == "refused" and w2.directory.log == []


def test_the_machine_must_be_one_of_the_persons_active_machines(monkeypatch):
    w = W()
    assert w.call(monkeypatch, machine="ghost")["status"] == "routed"
    w.directory.put(machine(status="retired", retired_at="2026-12-02T00:00:00Z"))
    out = w.call(monkeypatch)
    assert out["status"] == "refused" and "retired" in out["reason"] and w.directory.log == []


@pytest.mark.parametrize("over", [{"person": "nobody"}, {"machine": "Bad Name!"}, {"agent": "Bad Name!"},
                                  {"address": "not-an-address"}, {"requested_by": "not-an-address"}])
def test_malformed_identity_params_are_refused(monkeypatch, over):
    w = W()
    out = w.call(monkeypatch, **over)
    assert out["status"] == "refused" and w.directory.log == [], out


def test_the_agent_address_is_not_the_persons_or_a_machines(monkeypatch):
    for bad in (ALICE, STUDIO, LAPTOP):
        w = W()
        out = w.call(monkeypatch, address=bad)
        assert out["status"] == "refused" or w.directory.anchors == [], (bad, out)
        if out["status"] == "preview":
            out = w.call(monkeypatch, address=bad, digest=out["digest"])
            assert out["status"] in ("failed", "refused") and w.directory.anchors == []


# ---- record walls (the builder's) and key material --------------------------------------------------------------

@pytest.mark.parametrize("over, why", [
    ({"role": "owner"}, "role must be"),
    ({"role": "duet", "capabilities": ["read_inbox"]}, "set aside"),
    ({"capabilities": ["deploy"]}, "closed list"),
    ({"capabilities": ["work_codebook", "review_pr"]}, "never also reviews"),
    ({"capabilities": []}, "non-empty"),
    ({"environment": "my-laptop"}, "environment must be one of"),
    ({"handle": "NOT A HANDLE"}, "handle"),
    ({"purpose": ""}, "valid"),
    ({"purpose": ("zz " * 100).strip()}, "valid"),
    ({"listen_on": ["not a path"]}, "valid"),
    ({"work_on": ["not-a-uuid"]}, "valid"),
])
def test_a_commission_outside_the_closed_lists_is_refused(monkeypatch, over, why):
    w = W()
    w.holds[("namespace", "not a path")] = True
    w.holds[("book", "not-a-uuid")] = True
    out = w.call(monkeypatch, **over)
    assert out["status"] == "refused" and why in out["reason"], out
    assert w.directory.log == [] and w.directory.anchors == []


@pytest.mark.parametrize("purpose", [
    "uses sk-abcdefghijklmnopqrstuvwx for work", "0x" + "ab" * 32, "key " + "cd" * 32, "my seed phrase is here",
    "the mnemonic words", "Bearer abcdefghijklmnop", "-----" + "BEGIN PRIVATE" + " KEY-----"])
def test_a_purpose_that_carries_key_material_is_refused(monkeypatch, purpose):
    w = W()
    out = w.call(monkeypatch, purpose=purpose)
    assert out["status"] == "refused" and "secret" in out["reason"], out
    assert purpose not in repr(out)                                                     # never echoed back
    assert w.directory.log == []


def test_no_answer_carries_more_of_the_callers_input_than_the_bound(monkeypatch):
    w = W()
    huge = "z" * 5000
    for over in ({"machine": huge}, {"agent": huge}, {"role": huge}, {"capabilities": [huge]}, {huge: 1},
                 {"environment": huge}, {"handle": huge}, {"listen_on": [huge]}):
        out = w.call(monkeypatch, **over)
        assert out["status"] in ("refused", "routed") and len(repr(out)) < 1500, (list(over)[0][:10], len(repr(out)))


# ---- digest binding, idempotence, existing agents ---------------------------------------------------------------

def test_a_digest_of_another_commission_or_a_stale_directory_is_refused(monkeypatch):
    w = W()
    pre = w.call(monkeypatch)
    for over in ({"purpose": "something else"}, {"ends_at": "2027-01-11T00:00:00Z"}, {"listen_on": [NS, "/x/y"]},
                 {"capabilities": ["open_pr"]}, {"work_on": []}, {"address": LOW}, {"agent": "other"}):
        w.holds[("namespace", "/x/y")] = True
        out = w.call(monkeypatch, digest=pre["digest"], **over)
        assert out["status"] == "refused" and w.directory.anchors == [], (over, out)
    assert w.call(monkeypatch, digest="sha256:" + "0" * 64)["status"] == "refused"
    assert w.call(monkeypatch, digest="x")["status"] == "refused"


def test_the_digest_binds_the_requester(monkeypatch):
    w = W()
    pre = w.call(monkeypatch, by=ALICE)
    out = w.call(monkeypatch, by=LAPTOP, digest=pre["digest"])
    assert out["status"] == "refused" and w.directory.anchors == []


def test_a_reconfirm_writes_nothing(monkeypatch):
    w = W()
    pre, first = w.go(monkeypatch)
    n_log, n_anchor = len(w.directory.log), len(w.directory.anchors)
    again = w.call(monkeypatch, digest=pre["digest"])
    assert again["status"] == "done" and again["unchanged"] is True and again["anchor"] is None
    assert len(w.directory.log) == n_log and len(w.directory.anchors) == n_anchor
    fresh = w.call(monkeypatch)                                       # a fresh preview of the same is 'unchanged'
    assert fresh["status"] == "preview" and fresh["unchanged"] is True


def test_a_different_commission_of_an_existing_agent_is_refused(monkeypatch):
    w = W()
    w.go(monkeypatch)
    out = w.call(monkeypatch, purpose="a different job")
    assert out["status"] == "refused" and "directory_edit_agent" in out["reason"], out


def test_an_existing_agent_with_another_address_is_refused(monkeypatch):
    w = W(agent("docs", LOW))
    out = w.call(monkeypatch)
    assert out["status"] == "refused" and "another address" in out["reason"], out
    assert w.directory.anchors == []


def test_an_uncommissioned_agent_of_the_same_address_is_commissioned(monkeypatch):
    w = W(agent("docs", SUP))
    _pre, done = w.go(monkeypatch)
    assert done["status"] == "done" and w.rec()["role"] == "machine_agent"


def test_a_retired_agent_is_never_commissioned_again(monkeypatch):
    w = W(agent("docs", SUP, status="retired", retired_at="2026-12-05T00:00:00Z"))
    out = w.call(monkeypatch)
    assert out["status"] == "refused" and "retired" in out["reason"] and w.directory.log == []


def test_a_writer_between_load_and_anchor_fails_the_commission(monkeypatch):
    w = W()
    pre = w.call(monkeypatch)
    real = dm.file_agent_identity

    def racing(db, *a, **k):
        out = real(db, *a, **k)
        db.live_root = "theirs"
        return out
    monkeypatch.setattr(dm, "file_agent_identity", racing)
    out = w.call(monkeypatch, digest=pre["digest"])
    assert out["status"] == "failed" and w.directory.anchors == []


def test_a_wall_that_refuses_stages_nothing_that_anchors(monkeypatch):
    w = W()
    pre = w.call(monkeypatch)

    def boom(*_a, **_k):
        raise ValueError("a wall said no")
    monkeypatch.setattr(dm, "file_agent_identity", boom)
    out = w.call(monkeypatch, digest=pre["digest"])
    assert out["status"] == "failed" and "nothing was written" in out["reason"]
    assert w.directory.anchors == [] and w.term_calls == []


def test_no_record_or_answer_carries_key_material(monkeypatch):
    w = W()
    _pre, done = w.go(monkeypatch)
    text = repr(done) + repr(w.rec())
    for needle in ("seed", "mnemonic", "private", "secret", "0x" + "a"):
        assert needle not in text.lower(), needle


def test_the_commission_leaves_the_machine_and_the_persons_other_records_alone(monkeypatch):
    w = W()
    before = {p: w.directory.read_record(p) for p in (dm.machine_path(ALICE, "studio"),
                                                       dm.machine_path(ALICE, "laptop"))}
    w.go(monkeypatch)
    assert {p: w.directory.read_record(p) for p in before} == before
    assert w.directory.anchors[0][1] == [dm.agent_path(ALICE, "studio", "docs")]
    assert CUST                                                                  # (the signer's address is only used by the doubles)


# ======================================================================================================================
# Review round 1 (R1-R5, S1-S6): the host clock, the merged directory, an existing agent, the key screen, partial.
# ======================================================================================================================
import pathlib
import types

from test_machine_agent_edit import _respell
from test_machines import BOBS, NEWBOX, SIDE

from custodian_toolbox.tools import seat_terms as stt

COMM = dict(role="machine_agent", purpose=GOOD["purpose"], scope={"namespaces": [NS], "books": [BOOK]},
            capabilities=GOOD["capabilities"], commissioned_by=HANDLE)


# ---- R1: the term is bounded on THIS HOST's clock; a caller's `now` can only move the floor later ------------------

def test_a_forged_future_now_cannot_buy_a_longer_term(monkeypatch):
    w = W()
    out = w.call(monkeypatch, now="2028-01-01T00:00:00Z", ends_at="2028-03-30T00:00:00Z")
    assert out["status"] == "refused" and w.directory.log == [], out        # host clock is 2026-12-07: 90 days from it


def test_a_forged_past_now_cannot_back_date_or_allow_a_past_end(monkeypatch):
    w = W()
    out = w.call(monkeypatch, now="2020-01-01T00:00:00Z", ends_at="2020-02-01T00:00:00Z")
    assert out["status"] == "refused" and "not after now" in out["reason"]
    _pre, done = w.go(monkeypatch, now="2020-01-01T00:00:00Z")                      # a back-dated now stamps nothing
    assert w.rec()["created_at"] == NOW and done["status"] == "done"


def test_a_later_caller_now_raises_the_floor_but_never_the_ceiling(monkeypatch):
    w = W()
    assert w.call(monkeypatch, now="2027-02-01T00:00:00Z", ends_at="2027-01-10T00:00:00Z")["status"] == "refused"
    assert w.call(monkeypatch, now="2027-01-09T00:00:00Z", ends_at="2027-01-10T00:00:00Z")["status"] == "preview"


def test_the_record_is_stamped_by_the_host_clock(monkeypatch):
    w = W()
    _pre, _done = w.go(monkeypatch, now="2026-12-07T12:30:00Z")
    assert w.rec()["created_at"] == NOW


@pytest.mark.parametrize("ends, now", [("9999-12-31T23:00:00-05:00", NOW), (END, "9999-12-31T00:00:00Z"),
                                       ("0001-01-01T00:30:00+05:00", NOW), (END, "0001-01-01T00:30:00+05:00"),
                                       (True, NOW), (1.5, NOW), ([END], NOW), ({"a": END}, NOW), (END, 12345),
                                       (END, "garbage")])
def test_extreme_or_odd_instants_are_refused_or_ignored_never_raised(monkeypatch, ends, now):
    out = W().call(monkeypatch, ends_at=ends, now=now)
    assert out["status"] in ("refused", "preview"), out


# ---- R2: machine and agent status are read over the MERGED directory (retired wins) -------------------------------

def _handle_machine(w, *, retired_in_people):
    legacy = machine(name="hx", address=NEWBOX, owner={"handle": HANDLE}, kind="workstation")
    w.directory.put(legacy)
    people = machine(name="hx", address=NEWBOX, owner={"handle": HANDLE}, kind="workstation",
                     **({"status": "retired", "retired_at": "2026-12-05T00:00:00Z"} if retired_in_people else {}))
    w.directory.records[dm.people_machine_path(HANDLE, "hx")] = people
    return legacy


def test_a_machine_retired_in_the_people_copy_is_retired(monkeypatch):
    w = W()
    _handle_machine(w, retired_in_people=True)
    out = w.call(monkeypatch, machine="hx")
    assert out["status"] == "refused" and "retired" in out["reason"] and w.directory.anchors == [], out


def test_an_agent_retired_in_the_people_copy_is_retired_and_gets_no_term(monkeypatch):
    w = W()
    legacy = _handle_machine(w, retired_in_people=False)
    a = agent("docs", SUP, on="hx", **COMM)
    w.directory.put(a)
    w.directory.records[dm.people_agent_path(HANDLE, "hx", "docs")] = dm._rebuilt(
        dict(a, status="retired", retired_at="2026-12-05T00:00:00Z"))
    w.agent_tier[NS] = "listener"
    out = w.call(monkeypatch, machine="hx")
    assert out["status"] == "refused" and "retired" in out["reason"] and w.term_calls == [], out
    assert legacy


def test_an_uncommissioned_agent_retired_in_the_people_copy_is_refused_at_preview(monkeypatch):
    w = W()
    _handle_machine(w, retired_in_people=False)
    a = agent("docs", SUP, on="hx")
    w.directory.put(a)
    w.directory.records[dm.people_agent_path(HANDLE, "hx", "docs")] = dm._rebuilt(
        dict(a, status="retired", retired_at="2026-12-05T00:00:00Z"))
    out = w.call(monkeypatch, machine="hx")
    assert out["status"] == "refused" and "retired" in out["reason"], out


def test_the_requester_is_judged_on_the_merged_directory_not_one_copy(monkeypatch):
    """LAPTOP is active at the legacy path and retired at /people/: retired wins, it may not ask."""
    w = W()
    legacy = machine(name="lt", address=NEWBOX, owner={"handle": HANDLE}, kind="workstation")
    w.directory.put(legacy)
    w.directory.records[dm.people_machine_path(HANDLE, "lt")] = machine(
        name="lt", address=NEWBOX, owner={"handle": HANDLE}, kind="workstation", status="retired",
        retired_at="2026-12-05T00:00:00Z")
    out = w.call(monkeypatch, by=NEWBOX)
    assert out["status"] == "refused", out


def test_an_agent_of_the_same_name_on_another_machine_is_not_this_agent(monkeypatch):
    w = W(agent("docs", LOW, on="laptop", **{**COMM, "purpose": "something else entirely"}))
    _pre, done = w.go(monkeypatch)
    assert done["status"] == "done" and w.rec()["address"] == SUP


# ---- R3: an existing, uncommissioned agent keeps what the commission does not own ---------------------------------

def _filed(env="claude-app", reports_to=None):
    return dm.build_agent_identity(ALICE, "studio", "docs", address=SUP, environment=env, responsible=ALICE,
                                   created_at="2026-12-01T00:00:00Z", reports_to=reports_to)


def test_commissioning_keeps_reports_to_created_at_and_refuses_another_environment(monkeypatch):
    w = W(agent("boss", LOW), _filed(reports_to=LOW))
    out = w.call(monkeypatch)                                         # GOOD says claude-code; filed as claude-app
    assert out["status"] == "refused" and "environment" in out["reason"] and w.directory.log == [], out
    pre, done = w.go(monkeypatch, environment="claude-app")
    rec = w.rec()
    assert rec["reports_to"] == LOW and rec["environment"] == "claude-app" and rec["created_at"] == "2026-12-01T00:00:00Z"
    assert pre["before"]["role"] is None and pre["after"]["role"] == "machine_agent"       # the change is shown
    assert done["status"] == "done"


def test_an_existing_uncommissioned_agent_keeps_its_created_at(monkeypatch):
    w = W(agent("docs", SUP))
    _pre, done = w.go(monkeypatch)
    assert done["status"] == "done" and w.rec()["created_at"] == "2026-12-01T00:00:00Z"


def test_a_new_agent_has_no_before(monkeypatch):
    assert W().call(monkeypatch)["before"] is None


def test_a_reconfirm_with_a_different_environment_is_a_different_commission(monkeypatch):
    w = W()
    w.go(monkeypatch)
    out = w.call(monkeypatch, environment="claude-app")
    assert out["status"] == "refused", out


# ---- R4: the key-material screen over every free text -------------------------------------------------------------

ABANDON = "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"
LEGAL = "legal winner thank year wave sausage worth useful legal winner thank yellow"
SECRETS = {
    "bip39_12": ABANDON, "bip39_12b": LEGAL, "bip39_24": " ".join(["zoo"] * 23 + ["wrong"]),
    "base58_88": "5Kb8kLf9zgWQnogidDA76MzPL6TsZZY36hWXMssSzNydYXYB9KF4Kb8kLf9zgWQnogidDA76MzPL6TsZZY",
    "private-key": "the private-key is 7f3a", "privkey": "privkey 9a9a9a", "recovery": "my recovery phrase is here",
    "passphrase": "passphrase: hunter2 correct", "secret-phrase": "secret phrase: alpha bravo",
    "hex63": "a" * 63, "hex32": "ab" * 16, "hex_split": " ".join(["abcd1234"] * 8), "hex_dashed": "-".join(["abcd1234"] * 8),
    "uri": "//Alice///password", "uri2": "use //Alice", "hex64_glued": "key" + "ab" * 32, "UPPER": "PRIVATE KEY",
    "seed": "the SEED PHRASE is up", "mixed": "Ab1" * 10, "hex_slash": "/".join(["abcd1234"] * 8),
    "hex_semicolon": ";".join(["abcd1234"] * 8), "hex_colon": ":".join(["ab"] * 32),
}
FIELDS = ("purpose", "environment", "handle", "role", "machine", "agent", "capabilities", "listen_on", "work_on")


@pytest.mark.parametrize("label", list(SECRETS))
def test_every_free_text_field_refuses_key_material_and_never_echoes_it(monkeypatch, label):
    text = SECRETS[label]
    for field in FIELDS:
        w = W()
        w.holds = _Holds()
        val = [text] if field in ("capabilities", "listen_on", "work_on") else text
        out = w.call(monkeypatch, **{field: val})
        assert out["status"] in ("refused", "routed") and w.directory.log == [], (field, label, out)
        if field != "machine":                   # a machine name is judged by `check_name`, not by the screen
            assert "looks like a key" in out["reason"] or field == "agent", (field, label, out)
        assert text not in repr(out), (field, label)


def test_ordinary_prose_and_ids_are_not_key_material(monkeypatch):
    for purpose in ("works the docs codebook", "reviews pull requests and writes short reports for the team",
                    "keeps the research notes tidy; a quiet helper"):
        assert W().call(monkeypatch, purpose=purpose)["status"] == "preview", purpose
    assert not ca._key_material(BOOK) and not ca._key_material(NS)
    assert ca._key_material(None) is True                                           # a non-text is refused


# ---- R5: the module says only what is true ------------------------------------------------------------------------

def test_the_docs_do_not_claim_a_seat_tool_applies_the_end_date():
    src = pathlib.Path(ca.__file__).read_text()  # ship-closure: optional (reads this module's own source)
    assert "applies the same `ends_at`" not in src and "the seat tool applies" not in src
    assert "NO `ends_at` field" in src and "open item for the design" in src


# ---- S1: partial commissions are reported, and a retry finishes them ---------------------------------------------

def test_a_term_that_raises_after_the_record_landed_is_partial_and_the_retry_finishes_it(monkeypatch):
    w = W()
    w.agent_tier[NS] = "listener"
    pre = w.call(monkeypatch)
    w.term_result = RuntimeError("chain hiccup")
    out = w.call(monkeypatch, digest=pre["digest"])
    assert out["status"] == "partial" and "record was written" in out["reason"] and len(w.directory.anchors) == 1, out
    w.term_result = None
    again = w.call(monkeypatch, digest=pre["digest"])
    assert again["status"] == "done" and again["unchanged"] is True and len(w.directory.anchors) == 1
    assert [t["term"] for t in again["terms"]] == ["done", "pending_seat"] and len(w.term_calls) == 1


def test_a_term_that_fails_is_never_reported_as_done(monkeypatch):
    w = W()
    w.agent_tier[NS] = "listener"
    w.term_result = {"status": "failed", "reason": "x"}
    pre = w.call(monkeypatch)
    out = w.call(monkeypatch, digest=pre["digest"])
    assert out["status"] == "partial" and out["terms"][0]["term"] == "failed", out


def test_a_seat_that_cannot_be_read_or_is_wider_than_the_plan_is_partial(monkeypatch):
    for tier in (None, "actant"):
        w = W()
        w.agent_tier[NS] = tier
        pre = w.call(monkeypatch)
        w.agent_tier.pop(NS) if tier is None else None
        out = w.call(monkeypatch, digest=pre["digest"])
        assert out["status"] == "partial", (tier, out)


# ---- S3: what confirm would refuse is refused at preview ----------------------------------------------------------

@pytest.mark.parametrize("bad", [STUDIO, LAPTOP, ALICE, BOB, BOBS, LOW])
def test_an_address_already_claimed_is_refused_at_preview(monkeypatch, bad):
    w = W(agent("other", LOW, on="laptop"), machine(person=BOB, name="bobbox", address=BOBS))
    out = w.call(monkeypatch, address=bad)
    assert out["status"] == "refused" and w.directory.log == [], (bad, out)


# ---- S4: the echo of raw input is bounded --------------------------------------------------------------------------

def test_no_refusal_repeats_more_than_a_short_prefix_of_the_input(monkeypatch):
    sentinel = "SENT" + "q" * 4000
    w = W()
    w.holds = _Holds()
    for field in ("person", "machine", "agent", "address", "requested_by", "environment", "handle", "role",
                  "ends_at", "now", "preview_digest"):
        out = w.call(monkeypatch, **{field: sentinel})
        assert "q" * 60 not in repr(out), field
        if out["status"] != "preview":
            assert len(repr(out)) < 700, (field, len(repr(out)))
    for field in ("capabilities", "listen_on", "work_on"):
        out = w.call(monkeypatch, **{field: [sentinel]})
        assert "q" * 60 not in repr(out), field


# ---- S5: the holdings seam takes a tier, and its default is read as the person's own addresses ---------------------

def _fake_chain(monkeypatch, actants=(), listeners=(), channel=7, why=None):
    mb = types.SimpleNamespace(channel_actants=lambda ch: list(actants), channel_listeners=lambda ch: list(listeners))
    monkeypatch.setattr(stt, "_channel_of", lambda ctx, path, **k: (None, why) if why else (channel, None))
    monkeypatch.setattr(stt, "_raw", lambda ctx: types.SimpleNamespace(mnembook=mb))


def test_the_default_namespace_read_needs_the_tier(monkeypatch):
    dep = {}
    _fake_chain(monkeypatch, listeners=[STUDIO])
    assert ca._person_holds(None, dep, [STUDIO], "namespace", NS, "listener") is True
    assert ca._person_holds(None, dep, [STUDIO], "namespace", NS, "actant") is False      # a listener is no actant
    _fake_chain(monkeypatch, actants=[STUDIO])
    assert ca._person_holds(None, dep, [STUDIO], "namespace", NS, "listener") is True
    assert ca._person_holds(None, dep, [STUDIO], "namespace", NS, "actant") is True
    assert ca._person_holds(None, dep, [BOB], "namespace", NS, "listener") is False       # someone else's seat
    _fake_chain(monkeypatch)
    assert ca._person_holds(None, dep, [STUDIO], "namespace", NS, "listener") is False


def test_a_failed_read_is_never_held(monkeypatch):
    _fake_chain(monkeypatch, why="namespace not registered")
    assert ca._person_holds(None, {}, [STUDIO], "namespace", NS, "listener") is None
    mb = types.SimpleNamespace(channel_actants=lambda ch: 1 / 0, channel_listeners=lambda ch: [])
    monkeypatch.setattr(stt, "_channel_of", lambda ctx, path, **k: (7, None))
    monkeypatch.setattr(stt, "_raw", lambda ctx: types.SimpleNamespace(mnembook=mb))
    assert ca._person_holds(None, {}, [STUDIO], "namespace", NS, "listener") is None
    assert ca._person_holds(None, {}, [STUDIO], "book", BOOK, "actant") is None


def test_the_person_holds_as_the_roots_and_active_machine_addresses_only(monkeypatch):
    w = W(machine(name="old", address=SIDE, status="retired", retired_at="2026-12-02T00:00:00Z"),
          machine(person=BOB, name="bobbox", address=BOBS))
    w.call(monkeypatch)
    addrs, kind, ref, tier = w.asked[0]
    assert set(addrs) == {STUDIO, LAPTOP, ALICE} and (kind, ref, tier) == ("namespace", NS, "listener")
    assert [a[3] for a in w.asked] == ["listener", "actant"]                  # an actant row asks for actant


# ---- S6: inertness ------------------------------------------------------------------------------------------------

def test_the_tool_is_not_in_arann_local_tools():
    src = (pathlib.Path(__file__).resolve().parents[2] / "arann" / "arann" / "toolbox.py").read_text()
    assert "commission_agent" not in src


# ---- the remaining reviewer mutants' witnesses ---------------------------------------------------------------------

def test_a_requester_who_is_the_agent_address_that_is_another_machine_is_refused(monkeypatch):
    out = W().call(monkeypatch, by=LAPTOP, address=LAPTOP)
    assert out["status"] == "refused" and "requester is the agent" in out["reason"], out


def test_another_spelling_of_the_root_is_the_same_key_and_asks_like_the_root(monkeypatch):
    for by in (_respell(ALICE, 0), _respell(ALICE, 2), "0x" + dm.address_key(ALICE)):
        w0 = W()
        out = w0.call(monkeypatch, by=by)
        assert out["status"] == "refused" and w0.directory.log == [], out     # only the prefix-42 spelling is an address
    for by in (_respell(LAPTOP, 2), _respell(STUDIO, 0)):
        pass
    assert W().call(monkeypatch, by=_respell(STUDIO, 0))["status"] == "refused"        # the machine's own, any prefix
    assert W(agent("o", LOW, on="laptop")).call(monkeypatch, by=_respell(LOW, 0))["status"] == "refused"


def test_the_term_is_set_by_the_requester_for_this_agent(monkeypatch):
    w = W()
    w.agent_tier[NS] = "listener"
    w.go(monkeypatch, by=LAPTOP)
    _addr, _path, _ends, k = w.term_calls[0]
    assert k["set_by"] == LAPTOP and k["set_in"] == "commission_agent:docs"


def test_thirty_two_plan_entries_are_the_most(monkeypatch):
    w = W()
    w.holds = _Holds()
    ok = w.call(monkeypatch, listen_on=[f"/a/b{i}" for i in range(32)])
    assert ok["status"] == "preview", ok


def test_the_agent_may_not_report_to_itself_but_keeps_a_supervisor(monkeypatch):
    w = W(agent("boss", LOW), _filed(env="claude-code", reports_to=LOW))
    _pre, done = w.go(monkeypatch)
    assert w.rec()["reports_to"] == LOW and done["status"] == "done"


def test_an_empty_digest_is_a_preview_not_a_confirm(monkeypatch):
    w = W()
    out = w.call(monkeypatch, digest="")
    assert out["status"] == "preview" and w.directory.log == []


def test_commission_agent_is_not_a_request_kind_in_this_tree():
    import physical.requests as pr
    assert "physical" in pr.__file__ and "commission_agent" not in pr.REQUEST_KINDS


# ======================================================================================================================
# Follow-up: the reviewer's SHOULD items after #1515.
# ======================================================================================================================

HEXKEY = "0x" + "cd" * 32


# ---- 1: address fields are refused without their value ---------------------------------------------------------------

@pytest.mark.parametrize("field", ["person", "address", "requested_by"])
@pytest.mark.parametrize("val", [ABANDON, HEXKEY, "5" + "Kb8kLf9zgWQnogidDA76MzPL6TsZZY36hWXMssSzNydYXYB9KF4"])
def test_a_bad_address_is_refused_without_repeating_it(monkeypatch, field, val):
    w = W()
    out = w.call(monkeypatch, **({"by": val} if field == "requested_by" else {field: val}))
    assert out["status"] == "refused" and f"{field} is not a valid address" in out["reason"], out
    text = repr(out)
    for i in range(0, len(val) - 7, 4):
        assert val[i:i + 8] not in text, (field, i)
    assert w.directory.log == []


def test_an_invalid_address_in_the_answer_is_not_shown(monkeypatch):
    out = W().call(monkeypatch, person=HEXKEY)
    assert out["person"] == "[not an address]"
    assert W().call(monkeypatch)["person"] == ALICE


@pytest.mark.parametrize("field", ["machine", "agent"])
def test_an_invalid_name_is_refused_without_repeating_it(monkeypatch, field):
    out = W().call(monkeypatch, **{field: HEXKEY})
    assert out["status"] == "refused" and ("is not a valid name" in out["reason"] or "looks like" in out["reason"])
    assert HEXKEY[:20] not in repr(out) and out[field] == "[not shown]"


def test_a_valid_but_missing_machine_name_that_looks_like_hex_is_not_repeated(monkeypatch):
    out = W().call(monkeypatch, machine="ab" * 16)
    assert out["status"] == "routed" and "ab" * 8 not in repr(out)


# ---- 2: a retry after a partial, for an agent that was filed before it was commissioned ------------------------------

def test_the_retry_of_a_partial_commission_of_an_existing_agent_with_the_same_digest(monkeypatch):
    w = W(agent("docs", SUP))
    w.agent_tier[NS] = "listener"
    pre = w.call(monkeypatch)
    assert pre["before"] == {k: None for k in dm.AGENT_COMMISSION_KEYS}
    w.term_result = RuntimeError("x")
    assert w.call(monkeypatch, digest=pre["digest"])["status"] == "partial"
    w.term_result = None
    again = w.call(monkeypatch, digest=pre["digest"])
    assert again["status"] == "done" and again["unchanged"] is True and len(w.directory.anchors) == 1
    assert [t["term"] for t in again["terms"]] == ["done", "pending_seat"]


# ---- 3: another's term that was kept counts as done only when it ends no later than the commission's -----------------

def _kept(w, ends):
    w.agent_tier[NS] = "listener"
    w.term_result = {"status": "kept", "reason": "a term this invite did not write", "kept_ends_at": ends}


@pytest.mark.parametrize("theirs, status", [(END, "done"), ("2027-01-09T00:00:00Z", "done"),
                                            ("2027-01-10T00:00:01Z", "partial"), ("2027-02-01T00:00:00Z", "partial"),
                                            (None, "partial"), ("junk", "partial")])
def test_a_kept_term_is_done_only_if_it_ends_no_later(monkeypatch, theirs, status):
    w = W()
    _kept(w, theirs)
    pre = w.call(monkeypatch)
    out = w.call(monkeypatch, digest=pre["digest"])
    assert out["status"] == status, out
    if status == "partial":
        assert "ends later" in out["terms"][0]["reason"]


def test_a_refused_term_is_partial(monkeypatch):
    w = W()
    w.agent_tier[NS] = "listener"
    w.term_result = {"status": "refused", "reason": "never expirable"}
    pre = w.call(monkeypatch)
    assert w.call(monkeypatch, digest=pre["digest"])["status"] == "partial"


def test_the_real_set_term_reports_when_a_kept_term_ends(monkeypatch):
    from custodian_toolbox.tools import seat_terms as stt2
    monkeypatch.setattr(stt2, "_channel_of", lambda ctx, path, **k: (7, None))
    monkeypatch.setattr(stt2, "set_term_for_invite_seat", lambda *a, **k: {"status": "kept", "reason": "r"})
    monkeypatch.setattr(stt2, "_directory", lambda ctx, dep: ("db", "root"))
    monkeypatch.setattr(stt2, "_read_leaf", lambda db, a, ch: ("p", {"status": "open", "ends_at": "2027-05-01T00:00:00Z"}, True))
    res = ca._set_term(None, {}, SUP, NS, END, set_by="x", set_in="y", now=NOW)
    assert res["status"] == "kept" and res["kept_ends_at"] == "2027-05-01T00:00:00Z"


# ---- 4: false positives ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["macbookpro2024studio", "seed-box", "buildserver-20241201", "a" * 20, "keyring-2"])
def test_a_machine_with_any_ordinary_name_can_be_commissioned_on(monkeypatch, name):
    w = W(machine(name=name, address=BOBS))
    assert w.call(monkeypatch, machine=name)["status"] == "preview"


@pytest.mark.parametrize("purpose", ["internationalization of the docs", "handles internationalisation and localisation",
                                     "maintains the seed library", "works the keyring docs", "tidies keystore notes",
                                     "drafts the https://example.org pages", "reviews the documentation for accessibility"])
def test_ordinary_purposes_with_long_or_key_like_words_are_accepted(monkeypatch, purpose):
    assert W().call(monkeypatch, purpose=purpose)["status"] == "preview", purpose


def test_only_a_really_mixed_run_counts():
    assert ca._key_material("a" * 25 + "1") and ca._key_material("AbCdEfGhIjKlMnOpQrStUv")
    assert not ca._key_material("internationalization") and not ca._key_material("Internationalizations")
    assert ca._key_material("//Alice") and not ca._key_material("see https://example.org/x")


def test_the_agent_name_is_screened_lightly(monkeypatch):
    assert W().call(monkeypatch, agent="seed-helper")["status"] == "preview"
    out = W().call(monkeypatch, agent="ab" * 16)
    assert out["status"] == "refused" and "ab" * 8 not in repr(out)


# ---- 5: the squash set, and what is by design not caught ---------------------------------------------------------------

@pytest.mark.parametrize("sep", [" ", "-", "_", ":", ",", ".", "/", ";"])
def test_hex_groups_with_any_separator_are_refused(monkeypatch, sep):
    out = W().call(monkeypatch, purpose=sep.join(["abcd1234"] * 8))
    assert out["status"] == "refused" and "looks like a key" in out["reason"], (sep, out)


def test_by_design_an_eleven_word_run_and_four_letter_prefixes_pass():
    assert not ca._key_material(" ".join(["zoo"] * 11))
    assert not ca._key_material("aban aban aban aban aban aban aban aban aban aban aban abou")


# ---- 6: a machine filed only under /people/ is refused at preview -----------------------------------------------------

def test_a_machine_filed_only_under_people_is_refused_at_preview(monkeypatch):
    w = W()
    w.directory.records[dm.people_machine_path(HANDLE, "hz")] = machine(
        name="hz", address=NEWBOX, owner={"handle": HANDLE}, kind="workstation")
    out = w.call(monkeypatch, machine="hz")
    assert out["status"] == "refused" and "only under /people/" in out["reason"], out
    assert w.directory.log == []


# ---- 7: the echo bound ---------------------------------------------------------------------------------------------------

def test_a_long_plan_entry_is_repeated_only_in_a_short_prefix(monkeypatch):
    long_ns = "/ghijklmnop" * 8
    w = W()
    w.holds = {}
    out = w.call(monkeypatch, listen_on=[long_ns])
    assert out["status"] == "refused" and "/ghijklmnop" * 5 not in repr(out) and "/ghijklmnop" * 4 in repr(out), out


# ======================================================================================================================
# Follow-up 2: a cleared term never ends; the name screen; glued and split secrets.
# ======================================================================================================================

_REAL_SET_TERM = ca._set_term                       # taken at import, before any test replaces it


def _real_term_world(monkeypatch, leaf):
    """The REAL `_set_term` and the REAL `set_term_for_invite_seat`, over a stubbed directory leaf."""
    monkeypatch.setattr(stt, "_channel_of", lambda ctx, path, **k: (7, None))
    monkeypatch.setattr(stt, "_directory", lambda ctx, dep: ("db", "root"))
    monkeypatch.setattr(stt, "_read_leaf", lambda db, a, ch: ("leaf", leaf, True))
    return _REAL_SET_TERM(None, {}, SUP, NS, END, set_by="x", set_in="commission_agent:docs", now=NOW)


@pytest.mark.parametrize("status", ["cleared"])
def test_a_cleared_term_has_no_end_and_is_never_reported_as_one(monkeypatch, status):
    leaf = {"status": status, "ends_at": "2026-12-20T00:00:00Z", "version": 2, "history": [], "set_in": "custodian"}
    res = _real_term_world(monkeypatch, leaf)
    assert res["status"] == "kept" and res["kept_ends_at"] is None, res


def test_a_cleared_term_makes_the_commission_partial(monkeypatch):
    w = W()
    w.agent_tier[NS] = "listener"
    w.term_result = None
    pre = w.call(monkeypatch)
    leaf = {"status": "cleared", "ends_at": "2026-12-20T00:00:00Z", "version": 2, "history": [], "set_in": "custodian"}

    def real(ctx, dep, addr, path, ends, **k):
        return _real_term_world(monkeypatch, leaf)
    monkeypatch.setattr(ca, "_host_now", lambda: NOW)
    monkeypatch.setattr(ca, "_set_term", real)
    out = dispatch("commission_agent", ToolContext(stack=Stack(Chain()), signer=Signer()),
                   {**GOOD, "person": ALICE, "requested_by": ALICE, "deployment": DEP, "now": NOW,
                    "preview_digest": pre["digest"]})
    assert out["status"] == "partial" and "no end" in out["terms"][0]["reason"], out


def test_an_open_term_that_ends_sooner_is_reported_with_its_end(monkeypatch):
    leaf = {"status": "open", "ends_at": "2027-01-05T00:00:00Z", "version": 1, "history": [], "set_in": "custodian"}
    res = _real_term_world(monkeypatch, leaf)
    assert res["status"] == "kept" and res["kept_ends_at"] == "2027-01-05T00:00:00Z"


# ---- the agent name screen ---------------------------------------------------------------------------------------------

def test_a_mixed_name_that_is_a_key_is_refused_but_hyphenated_names_pass(monkeypatch):
    out = W().call(monkeypatch, agent="k3j4h5g6f7d8s9a0p1o2i3u4y5t6r7e8w9q0z1x2")
    assert out["status"] == "refused" and "k3j4h5g6" not in repr(out), out
    for ok in ("docs-helper-2024", "build-server-20241201", "seed-helper", "private-key-bot"):
        assert W().call(monkeypatch, agent=ok)["status"] == "preview", ok


def test_a_grouped_hex_name_is_refused(monkeypatch):
    out = W().call(monkeypatch, agent="abcd1234-abcd1234-abcd1234-abcd1234")
    assert out["status"] == "refused" and "abcd1234" not in repr(out), out


# ---- glued mnemonics and split base64 ----------------------------------------------------------------------------------

GLUED = ["legalwinnerthankyearwavesausageworthusefullegalwinnerthankyellow", "zoo" * 12,
         "ABANDON" * 11 + "ABOUT"]


@pytest.mark.parametrize("text", GLUED)
def test_a_glued_recovery_phrase_is_refused_in_every_free_text(monkeypatch, text):
    assert ca._key_material(text) and ca._key_material(text, name=True)
    out = W().call(monkeypatch, purpose=text)
    assert out["status"] == "refused" and text not in repr(out)


def test_a_long_ordinary_word_run_is_not_a_glued_phrase():
    assert not ca._key_material("internationalizationandlocalisationofdocumentationpages")
    assert not ca._key_material("zoo" * 11)            # eleven words: by design, as the spaced eleven


@pytest.mark.parametrize("text", ["wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "AbCdEfGhIj+KlMnOpQrStUv==",
                                  "aBcDeFgHiJ/kLmNoPqRsTuV"])
def test_a_base64_secret_split_by_slashes_is_refused(monkeypatch, text):
    assert ca._key_material(text)
    assert W().call(monkeypatch, purpose=text)["status"] == "refused"


def test_paths_and_lowercase_text_with_slashes_are_not_base64():
    for ok in ("/team2/projects/documentation2026", "see /docs/guide2026/sections", "a/b/c and x+y=z",
               "https://example.org/some/long/path/with/many/parts/2026"):
        assert not ca._key_material(ok), ok


def test_by_design_a_derivation_path_glued_to_a_word_is_not_caught():
    assert not ca._key_material("Alice//hard") and not ca._key_material("example.com//Alice")
    assert ca._key_material("use //Alice here")


# ---- thresholds that were not pinned -----------------------------------------------------------------------------------

def test_exactly_four_case_flips_in_a_long_letter_run_count():
    assert ca._key_material("abcdeFghijklmnopqrstUvwxyz")                       # flips: e>F, F>g, t>U, U>v = 4
    assert not ca._key_material("abcdeFghijklmnopqrstuvwxyz")                   # two flips


def test_seed_words_and_seed_phrase_are_refused_but_a_bare_seed_is_not():
    assert ca._key_material("the seed words are") and ca._key_material("seed phrase") and ca._key_material("Seed-Phrase")
    assert not ca._key_material("the seed library")


def test_a_glued_run_needs_twelve_words_exactly():
    eleven = "legalwinnerthankyearwavesausageworthusefullegalwinnerthank"     # eleven words, glued
    assert ca._key_material(eleven + "yellow") and not ca._key_material(eleven)


def test_capitalised_words_joined_by_slashes_are_not_base64():
    assert not ca._key_material("Internationalization/Documentation")
    assert not ca._key_material("Ab/Cdefghijklmnopqrstuvwx")          # upper and lower, no digit, one flip: not a secret


# ---- follow-up 3 -------------------------------------------------------------------------------------------------------

def test_letters_glued_in_front_of_or_behind_a_glued_phrase_do_not_hide_it():
    phrase = "legalwinnerthankyearwavesausageworthusefullegalwinnerthankyellow"
    for text in (phrase, "my" + phrase, "xq" + phrase + "zz", "notes" + phrase):
        assert ca._key_material(text) and ca._key_material(text, name=True), text
    eleven = "legalwinnerthankyearwavesausageworthusefullegalwinnerthank"
    assert not ca._key_material("my" + eleven)


@pytest.mark.parametrize("text", ["https://github.com/OrgName/RepoName2/blob/main/README", "/Research/Notes2026/Drafts",
                                  "see /Team/Docs2026/README and /Team/Plans/Roadmap"])
def test_urls_and_paths_made_of_words_are_not_base64(text):
    assert not ca._key_material(text), text


@pytest.mark.parametrize("text", ["wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "see wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                                  "/Research/wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"])
def test_a_secret_among_words_is_still_base64(text):
    assert ca._key_material(text), text


def test_a_cleared_term_says_it_has_no_end(monkeypatch):
    w = W()
    w.agent_tier[NS] = "listener"
    w.term_result = {"status": "kept", "reason": "r", "kept_ends_at": None, "kept_status": "cleared"}
    pre = w.call(monkeypatch)
    out = w.call(monkeypatch, digest=pre["digest"])
    assert out["status"] == "partial" and "has no end" in out["terms"][0]["reason"], out
    w2 = W()
    w2.agent_tier[NS] = "listener"
    w2.term_result = {"status": "kept", "reason": "r", "kept_ends_at": "2027-02-01T00:00:00Z", "kept_status": "open"}
    pre = w2.call(monkeypatch)
    assert "ends later" in w2.call(monkeypatch, digest=pre["digest"])["terms"][0]["reason"]


# ---- the exemption's SHAPE (`_WORDLIKE`): each of these is a secret, none is a path of words --------------------------

@pytest.mark.parametrize("text", [
    "GoaduZBjvqIF/axGaiyRecB91",                       # prefix of a segment reads as a word (end anchor)
    "/research/sspdWhAYSKZ5/mhJxHxuWOFxb/docs",       # one-letter-lowercase 'words' (`Wh`)
    "FJGRQYUcxxWe/TlfoZlXMQDYO",
    "XYZabcdefgh/PQRstuvwxyz1",                       # capitals run into lower case: needs the lookahead
    "ghijklAB/mnopqrstAB/uvwxyzAB7",                  # two-letter capital words
    "Research/Notes20261/Drafts",                     # five trailing digits
    "Research/Notes2026123/Drafts",                   # seven trailing digits
    "Research/Notes20Drafts/Reportsabc",              # a digit in the middle of a segment
    "9ghijklmnop/qrstuvwx/YZabcdef2",                 # a leading digit (anchored at the start)
    "ghijklAB+mnopqrstAB+uvwxyzAB7", "ghijklAB=mnopqrstAB=uvwxyzAB7",
])
def test_the_wordlike_exemption_does_not_let_these_secrets_through(text):
    assert ca._key_material(text), text


@pytest.mark.parametrize("text", ["Research+Notes2026+Drafts", "Research/Notes2026/Drafts", "Team/README/Docs12",
                                  "Research=Notes2026=Drafts"])
def test_words_joined_by_any_separator_stay_exempt(text):
    assert not ca._key_material(text), text


def test_the_wordlike_shape_itself():
    ok = ("OrgName", "RepoName2", "Notes2026", "README", "main", "blob", "Drafts", "Docs12", "Notes0")
    bad = ("Wh", "wJalrXUtnFEMI", "K7MDENG", "ABCdef", "Notes20261", "Notes20Drafts", "9ghijkl", "ghijklAB", "a")
    assert all(ca._WORDLIKE.match(x) for x in ok)
    assert not any(ca._WORDLIKE.match(x) for x in bad)
