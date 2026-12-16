"""The automated top-up lane through a whole cycle: a `seated` allow rule, a machine's `top_up`, the shortfall sent
from the custodian's balance, every payment reserved in the custodian's own ledger BEFORE it is sent, and every
guard that hands it to a human. The limits are counted from that ledger, never from the request book, whose
leaves the requester can rewrite: the attacks the review named are tested here."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from _binding_fakes import BOUND_TO_REQUESTER
from autoapprover.execute import ExecStatus, Executor
from autoapprover.intelligence import IntelligenceRouter
from autoapprover.processor import RequestProcessor
from autoapprover.requester_binding import RequesterUnbound
from autoapprover.state import InMemoryCursorStore, InMemoryStateBook
from autoapprover.top_up_ledger import TopUpLedger
from physical.policy import SEATED_PRINCIPAL, build_policy
from physical.requests import build_request, shard_path
from test_processor import (CUSTODIAN, FakeBookGranter, FakeChainSubmitter, FakePolicyBook, FakePoster,
                            FakeRequestBook)

M = 10**12
TODAY = "2026-12-07"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
MACHINE = "5Machine"
OTHER = "5Other"
_DIRECTORY = {"AUTOAPPROVER_PLACEMENT_DEPLOYMENT": json.dumps({"directory_databook": {"uuid": "dir", "channel": 9}})}


@pytest.fixture(autouse=True)
def directory(monkeypatch):
    """By default the directory lists every requester as a person's active machine; a test narrows it."""
    import custodian_toolbox.placement as placement
    listed = {MACHINE: "machine", OTHER: "machine"}

    def read(stack, requester, dep):
        kind = listed.get(requester)
        if kind == "machine":
            return "active", [{"ytype": "/ytypes/machine/", "machine_address": requester, "person": "5P",
                               "status": "active"}]
        if kind == "agent":
            return "active", [{"ytype": "/ytypes/agent_identity/", "address": requester, "person": "5P",
                               "status": "active"}]
        return None, []
    monkeypatch.setattr(placement, "read_requester_directory", read)
    return listed


def _ask(requester=MACHINE, amount=5 * M, seen=M, uuid=None, day=TODAY):
    return build_request("top_up", requester, requester, created_at=day, amount=amount,
                         params={"balance_seen": seen}, uuid=uuid or f"t-{requester}-{amount}")


def _rule(**leash):
    leash.setdefault("max_cumulative_amount", 100 * M)
    if "cooldown_hours" not in leash and "max_period_amount" not in leash:
        leash["max_period_amount"] = 100 * M
    return build_policy("top_up", SEATED_PRINCIPAL, effect="allow", created_at="2026-12-01",
                        scope={"max_amount": 5 * M}, leash={k: v for k, v in leash.items() if v is not None},
                        uuid="r-top")


class _Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def _executor(*, balances, ledger, bind=BOUND_TO_REQUESTER, env=None, floor=0, submitter=None, clock=None,
              balance_of="default"):
    ex = Executor(bind_requester=bind, submitter=submitter or FakeChainSubmitter(), granter=FakeBookGranter(),
                  state=InMemoryStateBook(), configurator_addr=CUSTODIAN,
                  placement_env=_DIRECTORY if env is None else env,
                  balance_of=(lambda a: balances[a]) if balance_of == "default" else balance_of,
                  clock=clock or (lambda: NOW), top_up_ledger=ledger, top_up_floor=floor)
    ex._toolbox_ctx = type("Ctx", (), {"stack": object()})()
    return ex


def _mk(requests, policies, *, balances=None, ledger="new", **kw):
    balances = {MACHINE: M, OTHER: 0, CUSTODIAN: 1000 * M, **(balances or {})}
    ledger = TopUpLedger(":memory:") if ledger == "new" else ledger
    book, state = FakeRequestBook(requests), InMemoryStateBook()
    executor = _executor(balances=balances, ledger=ledger, **kw)
    router = IntelligenceRouter(state=state, http=FakePoster(), endpoint="https://intelligence.example/route")
    proc = RequestProcessor(request_book=book, policy_book=FakePolicyBook(policies), executor=executor,
                            router=router, cursor_store=InMemoryCursorStore(), state=state,
                            signer=CUSTODIAN, now=lambda: TODAY)
    return proc, book, executor._submitter, ledger


# ---- the lane ---------------------------------------------------------------------------------------------------

def test_a_seated_machine_is_topped_up_and_the_payment_is_in_the_ledger():
    proc, book, submitter, ledger = _mk([_ask()], [_rule()])
    assert proc.run_cycle().auto_done == 1
    assert submitter.transfers == [(MACHINE, 4 * M)]
    uuid = f"t-{MACHINE}-{5 * M}"
    assert book._by_uuid[uuid]["result"] == {"sent": 4 * M, "balance_before": M, "funded_to": 5 * M, "rule": "r-top",
                                              "paid_at": NOW.isoformat()}
    row = ledger.entry(shard_path(TODAY, uuid))
    assert row["status"] == "paid" and row["sent"] == 4 * M and row["block"] == "0xtransfer"


def test_already_funded_is_done_with_nothing_sent_and_nothing_reserved():
    proc, book, submitter, ledger = _mk([_ask()], [_rule()], balances={MACHINE: 6 * M})
    assert proc.run_cycle().auto_done == 1
    assert submitter.transfers == [] and ledger.counted() == []


def test_two_asks_in_one_tick_pay_once_under_a_cooldown():
    proc, book, submitter, _ = _mk([_ask(uuid="a1"), _ask(amount=4 * M, uuid="a2")], [_rule(cooldown_hours=24)])
    report = proc.run_cycle()
    assert submitter.transfers == [(MACHINE, 4 * M)]
    assert report.auto_done == 1 and report.routed == 1


def test_no_rule_means_the_custodian_decides():
    proc, book, submitter, _ = _mk([_ask()], [])
    assert proc.run_cycle().routed == 1 and submitter.transfers == []


def test_a_rule_for_one_machine_does_not_cover_another():
    rule = build_policy("top_up", MACHINE, effect="allow", created_at="2026-12-01", scope={"max_amount": 5 * M},
                        leash={"max_cumulative_amount": 100 * M, "cooldown_hours": 1})
    proc, book, submitter, _ = _mk([_ask(requester=OTHER, uuid="o")], [rule])
    proc.run_cycle()
    assert submitter.transfers == []


# ---- the review's attacks: a requester rewriting its own record -------------------------------------------------

def test_restaging_a_paid_leaf_as_failed_or_unpaid_never_pays_it_again():
    """The machine re-stages its own paid leaf (same path) as pending with `sent: 0`: the ledger is keyed by the
    leaf PATH, so it is recognised as paid and nothing is sent twice."""
    ledger = TopUpLedger(":memory:")
    balances = {MACHINE: M, CUSTODIAN: 1000 * M}
    ex = _executor(balances=balances, ledger=ledger)
    ask = _ask()
    assert ex.execute(ask, at=TODAY, top_up={"rule": _rule()}).status is ExecStatus.DONE
    forged = dict(ask, status="pending", result={"sent": 0})
    res = ex.execute(forged, at=TODAY, top_up={"rule": _rule()})
    assert res.status is ExecStatus.DONE and res.result["ledger"] == "paid before"
    assert ex._submitter.transfers == [(MACHINE, 4 * M)]


def test_refiling_under_an_old_or_new_uuid_is_held_by_the_ledgers_cooldown():
    ledger, clock = TopUpLedger(":memory:"), _Clock()
    balances = {MACHINE: M, CUSTODIAN: 1000 * M}
    ex = _executor(balances=balances, ledger=ledger, clock=clock)
    rule = _rule(cooldown_hours=24)
    assert ex.execute(_ask(uuid="first"), at=TODAY, top_up={"rule": rule}).status is ExecStatus.DONE
    clock.now = NOW + timedelta(hours=2)
    # the same uuid on a later day is another leaf path but the same request: paid before, nothing sent
    old = ex.execute(_ask(uuid="first", day="2026-12-08"), at=TODAY, top_up={"rule": rule})
    assert old.status is ExecStatus.DONE and old.result["ledger"] == "paid before"
    # a fresh uuid is a new request: held by the cool-down
    assert ex.execute(_ask(uuid="second"), at=TODAY, top_up={"rule": rule}).status is ExecStatus.ROUTE
    assert ex._submitter.transfers == [(MACHINE, 4 * M)]
    clock.now = NOW + timedelta(hours=25)
    assert ex.execute(_ask(uuid="third"), at=TODAY, top_up={"rule": rule}).status is ExecStatus.DONE


def test_the_budget_holds_across_two_processes_sharing_the_ledger(tmp_path):
    path = str(tmp_path / "ledger.sqlite")
    balances = {MACHINE: 0, OTHER: 0, CUSTODIAN: 1000 * M}
    a = _executor(balances=balances, ledger=TopUpLedger(path))
    b = _executor(balances=balances, ledger=TopUpLedger(path))
    rule = _rule(max_cumulative_amount=8 * M)
    assert a.execute(_ask(uuid="m"), at=TODAY, top_up={"rule": rule}).status is ExecStatus.DONE        # 5
    assert b.execute(_ask(requester=OTHER, uuid="o"), at=TODAY, top_up={"rule": rule}).status is ExecStatus.ROUTE
    assert b._submitter.transfers == []


def test_a_transfer_that_raises_stays_counted_and_is_not_paid_again():
    class Boom(FakeChainSubmitter):
        def transfer_keep_alive(self, target, amount):
            raise TimeoutError("no answer from the node")
    ledger = TopUpLedger(":memory:")
    balances = {MACHINE: M, CUSTODIAN: 1000 * M}
    ex = _executor(balances=balances, ledger=ledger, submitter=Boom())
    ask = _ask()
    assert ex.execute(ask, at=TODAY, top_up={"rule": _rule()}).status is ExecStatus.ROUTE
    row = ledger.entry(shard_path(TODAY, ask["uuid"]))
    assert row["status"] == "unknown" and [r["sent"] for r in ledger.counted()] == [4 * M]
    ex2 = _executor(balances=balances, ledger=ledger)
    res = ex2.execute(ask, at=TODAY, top_up={"rule": _rule()})
    assert res.status is ExecStatus.ROUTE and "unknown" in res.reason and ex2._submitter.transfers == []


# ---- the custodian's guards -------------------------------------------------------------------------------------

def test_the_floor_keeps_the_custodians_own_balance():
    proc, book, submitter, _ = _mk([_ask()], [_rule()], balances={CUSTODIAN: 13 * M}, floor=10 * M)
    assert proc.run_cycle().routed == 1 and submitter.transfers == []          # 13 - 4 < 10
    proc, book, submitter, _ = _mk([_ask()], [_rule()], balances={CUSTODIAN: 14 * M}, floor=10 * M)
    assert proc.run_cycle().auto_done == 1                                     # 14 - 4 = 10


@pytest.mark.parametrize("what", ["no floor", "no ledger", "no budget", "no directory"])
def test_the_lane_fails_closed(what):
    kw = {"floor": None} if what == "no floor" else {"ledger": None} if what == "no ledger" else \
        {"env": {}} if what == "no directory" else {}
    rule = _rule(max_cumulative_amount=None) if what == "no budget" else _rule()
    proc, book, submitter, _ = _mk([_ask()], [rule], **kw)
    assert proc.run_cycle().routed == 1 and submitter.transfers == []


def test_an_unbound_filing_sends_nothing():
    def unbound(request):
        raise RequesterUnbound("another actant staged it")
    proc, book, submitter, _ = _mk([_ask()], [_rule()], bind=unbound)
    assert proc.run_cycle().routed == 1 and submitter.transfers == []


def test_an_unread_balance_sends_nothing():
    def broken(address):
        raise TimeoutError
    for balance_of in (None, broken):
        proc, book, submitter, _ = _mk([_ask()], [_rule()], balance_of=balance_of)
        assert proc.run_cycle().routed == 1 and submitter.transfers == []


@pytest.mark.parametrize("listed, sends", [("machine", True), ("agent", False), (None, False)])
def test_the_directory_gate(directory, listed, sends):
    directory[MACHINE] = listed
    proc, book, submitter, _ = _mk([_ask()], [_rule()])
    proc.run_cycle()
    assert bool(submitter.transfers) is sends


def test_a_rule_read_from_the_request_book_itself_sends_nothing():
    """Every seated actant can write any path of the request book, so a top_up rule read from there could be one a
    machine filed for itself: the processor honours a money rule only from a separate policy book."""
    proc, book, submitter, _ = _mk([_ask()], [_rule()])
    book.book_uuid = proc._policies.book_uuid = "req-book"
    assert proc.run_cycle().routed == 1 and submitter.transfers == []
    proc2, book2, submitter2, _ = _mk([_ask()], [_rule()])
    book2.book_uuid, proc2._policies.book_uuid = "req-book", "principal-book"
    assert proc2.run_cycle().auto_done == 1 and submitter2.transfers == [(MACHINE, 4 * M)]


# ---- by hand ----------------------------------------------------------------------------------------------------

def test_by_hand_funds_to_the_lower_of_the_ask_and_the_custodians_figure_and_is_counted():
    ledger = TopUpLedger(":memory:")
    ex = _executor(balances={MACHINE: M, CUSTODIAN: 0}, ledger=ledger, env={}, floor=None)
    res = ex.execute(_ask(amount=80 * M), at=TODAY, top_up={"by_hand": True, "fund_to": 8 * M})
    assert res.status is ExecStatus.DONE and ex._submitter.transfers == [(MACHINE, 7 * M)]
    assert res.result["rule"] == "by-hand" and res.result["funded_to"] == 8 * M
    # what was paid by hand holds the next automated ask back under the cool-down
    ex2 = _executor(balances={MACHINE: 0, CUSTODIAN: 1000 * M}, ledger=ledger)
    assert ex2.execute(_ask(uuid="next"), at=TODAY, top_up={"rule": _rule(cooldown_hours=24)}).status \
        is ExecStatus.ROUTE


@pytest.mark.parametrize("context", [{"by_hand": True}, {"by_hand": True, "fund_to": 0},
                                     {"by_hand": True, "fund_to": True}])
def test_by_hand_needs_a_figure(context):
    ex = _executor(balances={MACHINE: 0}, ledger=TopUpLedger(":memory:"))
    assert ex.execute(_ask(), at=TODAY, top_up=context).status is ExecStatus.ROUTE
    assert ex._submitter.transfers == []


def test_by_hand_still_needs_the_binding_and_the_ledger():
    def unbound(request):
        raise RequesterUnbound("staged by another actant")
    ex = _executor(balances={MACHINE: 0}, ledger=TopUpLedger(":memory:"), bind=unbound)
    assert ex.execute(_ask(), at=TODAY, top_up={"by_hand": True, "fund_to": M}).status is ExecStatus.ROUTE
    ex = _executor(balances={MACHINE: 0}, ledger=None)
    assert ex.execute(_ask(), at=TODAY, top_up={"by_hand": True, "fund_to": M}).status is ExecStatus.ROUTE


def test_execute_without_the_rule_routes():
    ex = _executor(balances={MACHINE: 0, CUSTODIAN: 1000 * M}, ledger=TopUpLedger(":memory:"))
    assert ex.execute(_ask(), at=TODAY).status is ExecStatus.ROUTE


def test_rewriting_a_paid_leafs_dates_is_still_the_same_request():
    """The leaf path is built from the leaf's own created_at, so a requester who rewrites it gets a new path; the
    uuid is still in the ledger, and nothing is paid twice."""
    ledger = TopUpLedger(":memory:")
    ex = _executor(balances={MACHINE: M, CUSTODIAN: 1000 * M}, ledger=ledger)
    ask = _ask(uuid="u1")
    assert ex.execute(ask, at=TODAY, top_up={"rule": _rule()}).status is ExecStatus.DONE
    moved = dict(ask, created_at="2026-11-02", status="pending")
    assert ex.execute(moved, at=TODAY, top_up={"rule": _rule()}).result["ledger"] == "paid before"
    assert ex._submitter.transfers == [(MACHINE, 4 * M)]


def test_a_payment_settled_after_the_balances_were_read_counts_against_the_floor():
    """The balances are read before the ledger's lock (a chain read can block for minutes). A payment another payer
    settled at or after that read is not in it yet, so it is counted as out of the purse."""
    from physical.top_up import TopUpPlan
    ledger = TopUpLedger(":memory:")
    key = "/requests/2026-12/07/b.yobj"
    _, _, token = ledger.reserve(key, uuid="b", requester=OTHER, rule="by-hand", now=NOW,
                                 plan=lambda counted: TopUpPlan(send=2 * M, level=2 * M))
    reads = []

    def balance_of(a):
        reads.append(a)
        if a == CUSTODIAN:
            ledger.settle(key, token, paid_at=NOW, block="0xb", settled_at=NOW)  # lands after the read
            return 14 * M
        return M
    ex = _executor(balances={}, ledger=ledger, balance_of=balance_of, floor=10 * M)
    res = ex.execute(_ask(), at=TODAY, top_up={"rule": _rule()})
    assert res.status is ExecStatus.ROUTE and "floor" in res.reason          # 14 - 2 - 4 < 10
    assert ex._submitter.transfers == []


def tok(ledger, key):
    """The token of the reservation a person read in `unsettled()` (None once it is no longer unsettled)."""
    return next((r["token"] for r in ledger.unsettled() if r["key"] == key), None)


def test_a_stuck_payment_is_cleared_by_a_person_and_the_request_can_be_paid_again():
    class Boom(FakeChainSubmitter):
        def transfer_keep_alive(self, target, amount):
            raise TimeoutError
    ledger = TopUpLedger(":memory:")
    ask = _ask()
    key = shard_path(TODAY, ask["uuid"])
    _executor(balances={MACHINE: M, CUSTODIAN: 1000 * M}, ledger=ledger, submitter=Boom()).execute(
        ask, at=TODAY, top_up={"rule": _rule()})
    assert [r["key"] for r in ledger.unsettled()] == [key]
    with pytest.raises(ValueError):
        ledger.clear(key, tok(ledger, key), "", now=NOW + timedelta(hours=1))
    with pytest.raises(ValueError, match="may still be"):
        ledger.clear(key, tok(ledger, key), "too soon", now=NOW + timedelta(minutes=5))
    later = NOW + timedelta(hours=1)
    assert ledger.clear(key, tok(ledger, key), "no transfer from the custodian in blocks 100-140", now=later) is True
    assert ledger.counted() == [] and ledger.unsettled() == []
    ex = _executor(balances={MACHINE: M, CUSTODIAN: 1000 * M}, ledger=ledger)
    assert ex.execute(ask, at=TODAY, top_up={"by_hand": True, "fund_to": 5 * M}).status is ExecStatus.DONE
    assert ledger.clear(key, tok(ledger, key), "x", now=later) is False            # a paid one is never cleared


def test_open_ledger_reuses_one_connection(tmp_path):
    from autoapprover.top_up_ledger import open_ledger
    p = str(tmp_path / "l.sqlite")
    assert open_ledger(p) is open_ledger(p) and open_ledger(None) is None


def test_a_copied_uuid_never_reads_as_another_machines_payment():
    """Machine B files with A's uuid and is paid; A's own ask must not then read as "paid before"."""
    ledger = TopUpLedger(":memory:")
    ex = _executor(balances={MACHINE: M, OTHER: 0, CUSTODIAN: 1000 * M}, ledger=ledger)
    assert ex.execute(_ask(requester=OTHER, uuid="shared", day="2026-12-06"), at=TODAY,
                      top_up={"rule": _rule()}).status is ExecStatus.DONE
    res = ex.execute(_ask(uuid="shared"), at=TODAY, top_up={"rule": _rule()})
    assert res.status is ExecStatus.ROUTE and "already in the custodian's ledger" in res.reason
    assert ex._submitter.transfers == [(OTHER, 5 * M)]


def test_a_payment_in_flight_to_the_requester_holds_its_next_ask():
    """A reservation not yet settled (another replica's transfer on its way) is not in the balance just read: a
    second ask from the same machine would send the whole shortfall again."""
    from physical.top_up import TopUpPlan
    ledger = TopUpLedger(":memory:")
    ledger.reserve("/requests/2026-12/07/other.yobj", uuid="other", requester=MACHINE, rule="r-top", now=NOW,
                   plan=lambda counted: TopUpPlan(send=4 * M, level=5 * M))
    ex = _executor(balances={MACHINE: M, CUSTODIAN: 1000 * M}, ledger=ledger)
    res = ex.execute(_ask(uuid="mine"), at=TODAY, top_up={"rule": _rule()})
    assert res.status is ExecStatus.ROUTE and "in flight" in res.reason and ex._submitter.transfers == []


def test_a_settle_names_its_own_reservation():
    from physical.top_up import TopUpPlan
    ledger = TopUpLedger(":memory:")
    key = "/requests/2026-12/07/k.yobj"
    _, _, token = ledger.reserve(key, uuid="k", requester=MACHINE, rule="r", now=NOW - timedelta(hours=1),
                                 plan=lambda counted: TopUpPlan(send=M, level=M))
    ledger.clear(key, token, "not on chain", now=NOW)
    _, _, token2 = ledger.reserve(key, uuid="k", requester=MACHINE, rule="r", now=NOW,
                                  plan=lambda counted: TopUpPlan(send=M, level=M))
    ledger.settle(key, token, paid_at=NOW, block="0xold")       # the FIRST transfer returning late
    assert ledger.entry(key)["status"] == "reserved"
    ledger.settle(key, token2, paid_at=NOW, block="0xnew")
    assert ledger.entry(key)["status"] == "paid" and ledger.entry(key)["block"] == "0xnew"


def test_a_ledger_from_before_settled_at_is_migrated_and_blocks_no_one(tmp_path):
    """A paid row written before `settled_at` existed is backfilled from paid_at: it neither holds its machine
    "in flight" nor counts as out of the purse."""
    import sqlite3
    path = str(tmp_path / "old.sqlite")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE payments (key TEXT PRIMARY KEY, uuid TEXT, requester TEXT NOT NULL, rule TEXT, sent "
                "INTEGER NOT NULL, level INTEGER, status TEXT NOT NULL, reserved_at TEXT NOT NULL, paid_at TEXT, "
                "block TEXT, note TEXT)")
    con.execute("INSERT INTO payments VALUES ('/requests/2026-10/01/old.yobj', 'old', ?, 'r-top', ?, ?, 'paid', "
                "'2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00', '0xold', NULL)", (MACHINE, M, 5 * M))
    con.commit()
    con.close()
    ledger = TopUpLedger(path)
    assert ledger.entry("/requests/2026-10/01/old.yobj")["settled_at"] == "2026-10-01T00:00:00+00:00"
    ex = _executor(balances={MACHINE: M, CUSTODIAN: 14 * M}, ledger=ledger, floor=10 * M)
    assert ex.execute(_ask(), at=TODAY, top_up={"rule": _rule()}).status is ExecStatus.DONE


def test_an_unknown_payment_that_landed_is_confirmed_by_a_person_and_keeps_counting():
    class Boom(FakeChainSubmitter):
        def transfer_keep_alive(self, target, amount):
            raise TimeoutError
    ledger = TopUpLedger(":memory:")
    ask = _ask()
    key = shard_path(TODAY, ask["uuid"])
    _executor(balances={MACHINE: M, CUSTODIAN: 1000 * M}, ledger=ledger, submitter=Boom()).execute(
        ask, at=TODAY, top_up={"rule": _rule()})
    with pytest.raises(ValueError, match="may still be"):
        ledger.confirm(key, tok(ledger, key), "seen", now=NOW + timedelta(minutes=1))
    assert ledger.confirm(key, tok(ledger, key), "transfer in block 0xabc", block="0xabc", now=NOW + timedelta(hours=1)) is True
    row = ledger.entry(key)
    assert row["status"] == "paid" and row["block"] == "0xabc" and [r["sent"] for r in ledger.counted()] == [4 * M]
    assert ledger.clear(key, tok(ledger, key), "x", now=NOW + timedelta(hours=1)) is False        # paid now: never cleared


def test_a_person_acts_only_on_the_reservation_they_read():
    """Someone reads row T1; it is cleared and the request re-reserved as T2. Their later confirm, naming T1's token,
    touches nothing."""
    from physical.top_up import TopUpPlan
    ledger = TopUpLedger(":memory:")
    key = "/requests/2026-12/07/k.yobj"
    _, _, t1 = ledger.reserve(key, uuid="k", requester=MACHINE, rule="r", now=NOW - timedelta(hours=2),
                              plan=lambda counted: TopUpPlan(send=M, level=M))
    assert ledger.clear(key, t1, "not on chain", now=NOW)
    ledger.reserve(key, uuid="k", requester=MACHINE, rule="r", now=NOW - timedelta(hours=1),
                   plan=lambda counted: TopUpPlan(send=M, level=M))
    assert ledger.confirm(key, t1, "block 0xA", block="0xA", now=NOW) is False
    assert ledger.entry(key)["status"] == "reserved"
