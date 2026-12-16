"""The request loop's FINALITY GATE: the processor acts only on requests the chain has FINALIZED, so it
never grants/executes against a best-head ask a reorg could still revoke. It processes the contiguous
finalized PREFIX and stops at the first not-yet-finalized request, holding the cursor so the deferred
tail is retried next cycle. No finalized surface → the gate is skipped (unchanged best-head behavior)."""
from _binding_fakes import BOUND_TO_REQUESTER  # noqa: E402
from autoapprover.execute import Executor
from autoapprover.intelligence import IntelligenceRouter
from autoapprover.processor import RequestProcessor
from autoapprover.state import InMemoryCursorStore, InMemoryStateBook
from physical.policy import build_policy
from physical.requests import build_request
from test_processor import (CUSTODIAN, FakeBookGranter, FakeChainSubmitter, FakePolicyBook,
                            FakePoster, FakeRequestBook)

TODAY = "2026-07-13"
ALICE = "5Alice"


class GatedRequestBook(FakeRequestBook):
    """FakeRequestBook + a two-head finality surface: `finalized` is the set of uuids the chain has
    finalized. `finalized_root=None` models a client with NO finalized surface (gate disabled)."""

    def __init__(self, requests, *, finalized, root="R_final"):
        super().__init__(requests)
        self._finalized = set(finalized) if finalized is not None else None
        self._root = None if finalized is None else root

    def finalized_root(self):
        return self._root

    def request_finalized(self, request, finalized_root):
        assert finalized_root == self._root
        return request["uuid"] in self._finalized


def _proc(request_book, policies):
    state = InMemoryStateBook()
    executor = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=FakeChainSubmitter(), granter=FakeBookGranter(), state=state,
                        configurator_addr=CUSTODIAN)
    router = IntelligenceRouter(state=state, http=FakePoster(),
                               endpoint="https://intelligence.example/route")
    cursor = InMemoryCursorStore()
    proc = RequestProcessor(request_book=request_book, policy_book=FakePolicyBook(policies),
                            executor=executor, router=router, cursor_store=cursor, state=state,
                            signer=CUSTODIAN, now=lambda: TODAY)
    return proc, cursor


def _reqs():
    return [build_request("grant_balance", ALICE, ALICE, created_at=d, amount=10, uuid=u)
            for d, u in (("2026-07-01", "r1"), ("2026-07-02", "r2"), ("2026-07-03", "r3"))]


def _allow():
    return [build_policy("grant_balance", ALICE, effect="allow", created_at=TODAY, uuid="p")]


def test_finalized_prefix_is_processed_and_the_unfinalized_tail_is_deferred():
    book = GatedRequestBook(_reqs(), finalized={"r1", "r2"})   # r3 not yet finalized
    proc, cursor = _proc(book, _allow())
    report = proc.run_cycle()

    assert report.auto_done == 2 and report.deferred == 1        # r1,r2 done; r3 held back
    assert [u for u, _ in book.status_updates] == ["r1", "r2"]   # r3 never touched
    assert cursor.load().uuid == "r2"                            # cursor held BEFORE the unfinalized tail


def test_deferred_tail_is_picked_up_once_it_finalizes():
    book = GatedRequestBook(_reqs(), finalized={"r1", "r2"})
    proc, cursor = _proc(book, _allow())
    proc.run_cycle()                                             # r1,r2 done; r3 deferred
    book._finalized.add("r3")                                    # r3 now finalizes
    report = proc.run_cycle()                                    # resumes at the held cursor
    assert report.auto_done == 1 and report.deferred == 0
    assert book._by_uuid["r3"]["status"] == "done"


def test_first_request_unfinalized_holds_the_cursor_entirely():
    book = GatedRequestBook(_reqs(), finalized=set())            # nothing finalized yet
    proc, cursor = _proc(book, _allow())
    report = proc.run_cycle()
    assert report.auto_done == 0 and report.deferred == 3
    assert book.status_updates == []
    assert cursor.load().uuid is None                            # cursor never advanced — full retry next tick


def test_no_finalized_surface_disables_the_gate():
    book = GatedRequestBook(_reqs(), finalized=None)             # finalized_root() -> None
    proc, cursor = _proc(book, _allow())
    report = proc.run_cycle()
    assert report.auto_done == 3 and report.deferred == 0        # unchanged best-head behavior
    assert cursor.load().uuid == "r3"
