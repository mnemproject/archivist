"""The deposit push's loop half (docs/design/admit-this-address.md §3.6, VA3): once per deposit, retried when a notice
could not be sealed, a fault isolated, off unless switched on. The push itself is the toolbox's (tested there against a
real Stack); here it is a double with the SAME return shape as `push_deposit_notices`."""
from autoapprover.deposit_push import DepositPushLane, MAX_PER_CYCLE, machine_push_enabled

DEP = "berlin-archive"


def _dep(i, invite="inv_X"):
    return {"uuid": f"d{i}", "address": f"5Dep{i}", "invite_id": invite, "deposited_at": "2026-12-12T09:00:00Z"}


class Intake:
    def __init__(self, deposits, fail=False):
        self.deposits, self.fail, self.reads = list(deposits), fail, 0

    def list_deposits(self, dep):
        self.reads += 1
        if self.fail:
            raise RuntimeError("intake down")
        return list(self.deposits)


def told(deposit_uuid, delivered=True):
    return {"invite_id": "inv_X", "deposit_uuid": deposit_uuid, "address": "5Other", "role": "person",
            "delivered": delivered}


def lane(intake, push):
    calls, ln_kw = [], []

    def run(*, deposits, now, skip=None, limit=None):
        calls.append([d["uuid"] for d in deposits])
        ln_kw.append({"skip": set(skip or ()), "limit": limit})
        out = push(deposits)                         # like the real push, a skipped (already told) deposit is left out
        return {**out, "told": [t for t in out["told"] if t["deposit_uuid"] not in (skip or ())]}
    ln = DepositPushLane(intake=intake, push=run, deployment={"deployment_name": DEP}, now=lambda: "2026-12-12T10:00:00Z")
    ln.calls, ln.kw = calls, ln_kw
    return ln


def test_a_deposit_is_told_once_and_an_idle_tick_does_nothing():
    ln = lane(Intake([_dep(1)]), lambda deps: {"told": [told("d1")], "folded": 0, "skipped": []})
    assert ln.drain() == {"told": 1, "errors": []}
    assert ln.drain() == {"told": 0, "errors": []}
    assert ln.kw[1]["skip"] == {"d1"}                 # asked again with d1 skipped: the push picks the cap from ALL


def test_a_notice_that_could_not_be_sealed_is_retried_next_tick_and_reported():
    state = {"ok": False}
    ln = lane(Intake([_dep(1)]), lambda deps: {"told": [told("d1", state["ok"])], "folded": 0, "skipped": []})
    out = ln.drain()
    assert out["told"] == 0 and out["errors"] == [{"uuid": "d1", "error": "machine_push: a notice could not be sealed"}]
    state["ok"] = True
    assert ln.drain()["told"] == 1 and ln.calls == [["d1"], ["d1"]]


def test_a_deposit_the_push_skipped_is_asked_again_because_the_person_may_gain_a_machine():
    ln = lane(Intake([_dep(1)]), lambda deps: {"told": [], "folded": 0, "skipped": [{"reason": "no other machine"}]})
    ln.drain()
    ln.drain()
    assert ln.calls == [["d1"], ["d1"]]


def test_a_fault_in_the_push_or_the_door_is_isolated_and_carries_only_a_type():
    def boom(deps):
        raise ValueError("secret 5Gj9Qn")
    out = lane(Intake([_dep(1)]), boom).drain()
    assert out == {"told": 0, "errors": [{"uuid": None, "error": "machine_push: ValueError"}]}
    out = lane(Intake([_dep(1)], fail=True), boom).drain()
    assert out["errors"] == [{"uuid": None, "error": "machine_push deposits: RuntimeError"}]


def test_the_per_cycle_limit_is_handed_to_the_push_which_counts_notices_sent_not_deposits_read():
    ln = lane(Intake([_dep(i) for i in range(MAX_PER_CYCLE + 10)]), lambda deps: {"told": [], "folded": 0, "skipped": []})
    ln.drain()
    assert len(ln.calls[0]) == MAX_PER_CYCLE + 10 and ln.kw[0]["limit"] == MAX_PER_CYCLE   # every deposit is seen


def _faithful_push(sent_log):
    """A double with the REAL push's selection rules: per invite the first three by receipt time are chosen from ALL the
    deposits, `skip` is applied after that, and `limit` bounds the deposits told in one call."""
    from content import machine_invite as mi

    def push(deposits, skip, limit):
        by: dict = {}
        for d in deposits:
            by.setdefault(d["invite_id"], []).append(d)
        out, n = [], 0
        for rows in by.values():
            tell, _folded = mi.deposits_to_tell(rows)
            for d in tell:
                if d["uuid"] in skip or (limit is not None and n >= limit):
                    continue
                n += 1
                sent_log.append(d["uuid"])
                out.append(told(d["uuid"]))
        return {"told": out, "folded": 0, "skipped": []}
    return push


def test_ten_deposits_on_one_invite_over_five_cycles_tell_three_in_all():
    sent: list = []
    push = _faithful_push(sent)
    deposits = [{**_dep(i), "deposited_at": f"2026-12-12T09:{i:02d}:00Z"} for i in range(10)]
    calls = []

    def run(*, deposits, now, skip=None, limit=None):
        calls.append(sorted(skip or ()))
        return push(deposits, set(skip or ()), limit)
    ln = DepositPushLane(intake=Intake(deposits), push=run, deployment={"deployment_name": DEP},
                         now=lambda: "2026-12-12T10:00:00Z")
    for _ in range(5):
        ln.drain()
    assert sent == ["d0", "d1", "d9"]                 # the first two and the newest, one notice each, never more later
    assert calls[0] == [] and calls[-1] == ["d0", "d1", "d9"]


def test_the_switch_is_off_unless_explicitly_on():
    assert machine_push_enabled({}) is False and machine_push_enabled({"AUTOAPPROVER_MACHINE_PUSH": "0"}) is False
    assert machine_push_enabled({"AUTOAPPROVER_MACHINE_PUSH": "on"}) is True


def test_the_cycle_runs_the_lane_and_a_fault_does_not_stop_the_cycle():
    from autoapprover.execute import Executor
    from autoapprover.intelligence import IntelligenceRouter
    from autoapprover.processor import RequestProcessor
    from autoapprover.state import InMemoryCursorStore, InMemoryStateBook
    from custodian_toolbox import ToolContext
    from test_processor import FakePolicyBook, FakePoster, FakeRequestBook

    def proc(drain):
        state = InMemoryStateBook()
        ex = Executor(bind_requester=None, submitter=None, granter=None, state=state, configurator_addr="5C",
                      toolbox_ctx=ToolContext(stack=object()))
        return RequestProcessor(request_book=FakeRequestBook([]), policy_book=FakePolicyBook([]), executor=ex,
                                router=IntelligenceRouter(state=state, http=FakePoster(), endpoint="https://x.example"),
                                cursor_store=InMemoryCursorStore(), state=state, signer="5C",
                                now=lambda: "2026-12-12T00:00:00Z", deposit_push_drain=drain)
    ln = lane(Intake([_dep(1)]), lambda deps: {"told": [told("d1")], "folded": 0, "skipped": []})
    proc(ln.drain).run_cycle()
    assert ln.calls == [["d1"]]

    def boom():
        raise ConnectionError("down")
    assert {"uuid": None, "error": "machine_push drain: ConnectionError"} in proc(boom).run_cycle().errors
