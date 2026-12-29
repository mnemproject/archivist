"""The processor's key-delivery seam — book grants auto-deliver to a verified principal (→ DELIVERED),
or fall back to the seal queue when delivery defers / no deliverer is wired.

Offline: the deliverer is a fake returning True (verified principal) or False (defer). Proves the
DELIVERED terminal path (no seal_task) vs the IN_PROGRESS seal fallback, for both create_book and an
existing-book grant.
"""
from _toolbox_fakes import toolbox_ctx
from _binding_fakes import BOUND_TO_REQUESTER  # noqa: E402
from autoapprover.execute import ExecStatus, Executor
from autoapprover.state import InMemoryStateBook
from physical.requests import build_request

CUSTODIAN = "5Custodian"
ALICE = "5Alice"
CA = "2026-07-05T10:00:00Z"

# ALICE owns "loops"; create_book is fulfilled by the shared toolbox against this injected ledger.
_LEDGER = [{"project_id": "loops", "status": "active", "owner": ALICE}]


class _Submitter:
    def transfer_keep_alive(self, target, amount):
        return type("R", (), {"block_hash": "0xt"})()


class _Granter:
    def __init__(self):
        self.created = {}
        self._cid = 200

    def create_book(self, configurator):
        cid = self._cid; self._cid += 1
        bk = f"book-{cid}"; self.created[bk] = cid
        return cid, bk

    def mint_book_key(self, book_uuid):
        return b"\x00" * 32

    def grant_on_book(self, content_channel_id, addr, *, tier):
        return type("G", (), {"block_hash": "0xg"})()

    def register_key_custody(self, book_uuid, *, at):
        return f"credentials/{book_uuid}.yobj"

    def register_book(self, book_uuid, channel_id, app_id, *, purpose="", at):
        return f"book_registrations/{book_uuid}.yobj"

    def configured_by_service(self, book_uuid):
        return book_uuid in self.created

    def _channel_for(self, ref):
        return self.created[ref]

    def home_channels(self):
        return set()

    def own_request_books(self):
        return []

    def governs_protected(self, channel, protected):
        return None

    def index_page(self, channel, book_uuid):
        return None

    def founding_namespace(self, channel):
        return None


class _RequestBook:
    book_uuid, channel_id = "bk-req", 4


class _Deliverer:
    def __init__(self, ok):
        self.ok = ok
        self.calls = []

    def try_deliver(self, book_uuid, requester_address):
        self.calls.append((book_uuid, requester_address))
        return self.ok


def _exec(deliverer=None):
    return Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=_Granter(), state=InMemoryStateBook(),
                    configurator_addr=CUSTODIAN, deliverer=deliverer, request_book=_RequestBook()),


def test_create_book_delivered_when_principal_verified():
    d = _Deliverer(ok=True)
    state = InMemoryStateBook()
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=_Granter(), state=state,
                  configurator_addr=CUSTODIAN, deliverer=d, toolbox_ctx=toolbox_ctx(_LEDGER), by_hand=True)
    req = build_request("create_book", "field-notes", ALICE, created_at=CA,
                        params={"project_id": "loops"})
    r = ex.execute(req, at=CA)
    assert r.status is ExecStatus.DELIVERED
    assert d.calls and d.calls[0][1] == ALICE
    assert state.seal_tasks == []                       # no human seal needed


def test_create_book_falls_back_to_seal_when_delivery_defers():
    d = _Deliverer(ok=False)
    state = InMemoryStateBook()
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=_Granter(), state=state,
                  configurator_addr=CUSTODIAN, deliverer=d, toolbox_ctx=toolbox_ctx(_LEDGER), by_hand=True)
    r = ex.execute(build_request("create_book", "field-notes", ALICE, created_at=CA,
                                 params={"project_id": "loops"}), at=CA)
    assert r.status is ExecStatus.IN_PROGRESS
    assert len(state.seal_tasks) == 1                    # deferred -> human seal queued


def test_no_deliverer_wired_queues_seal():
    state = InMemoryStateBook()
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=_Granter(), state=state, configurator_addr=CUSTODIAN,
                  toolbox_ctx=toolbox_ctx(_LEDGER), by_hand=True)
    r = ex.execute(build_request("create_book", "x", ALICE, created_at=CA,
                                 params={"project_id": "loops"}), at=CA)
    assert r.status is ExecStatus.IN_PROGRESS and len(state.seal_tasks) == 1


def test_grant_existing_delivered():
    d = _Deliverer(ok=True)
    granter = _Granter()
    cid, bk = granter.create_book(CUSTODIAN)             # a book THIS custodian configured
    state = InMemoryStateBook()
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=granter, state=state,
                  configurator_addr=CUSTODIAN, deliverer=d, request_book=_RequestBook())
    r = ex.execute(build_request("grant_read", bk, ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.DELIVERED and state.seal_tasks == []


def test_delivery_error_falls_back_to_seal():
    class _Boom:
        def try_deliver(self, *a):
            raise RuntimeError("chain read failed")
    state = InMemoryStateBook()
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=_Granter(), state=state,
                  configurator_addr=CUSTODIAN, deliverer=_Boom(), toolbox_ctx=toolbox_ctx(_LEDGER), by_hand=True)
    r = ex.execute(build_request("create_book", "x", ALICE, created_at=CA,
                                 params={"project_id": "loops"}), at=CA)
    assert r.status is ExecStatus.IN_PROGRESS and len(state.seal_tasks) == 1   # never blocks the grant


def _reseat_executor(monkeypatch, events, *, dep=True, held=False, close=None, granter_channel=77, chain_channel=77):
    """A grant_existing executor whose seat-term seams record their order against the grant."""
    import json
    from autoapprover import execute as X
    from custodian_toolbox.tools import seat_terms as stt

    class _Chain:
        def channel_for_book(self, book_uuid):
            return chain_channel

    class _G(_Granter):
        def _channel_for(self, ref):
            if granter_channel is None:
                raise AttributeError("no registry")
            return granter_channel

        def grant_on_book(self, content_channel_id, addr, *, tier):
            events.append(("grant", addr, tier))
            return super().grant_on_book(content_channel_id, addr, tier=tier)

    ctx = toolbox_ctx(_LEDGER)
    ctx.stack.mnembook = _Chain()
    monkeypatch.setattr(stt, "seat_held", lambda c, address, channel: events.append(("held?", address, channel)) or held)
    def _close(c, d, address, channel, *, held_before):
        events.append(("close", address, channel, held_before, d["directory_databook"]["uuid"]))
        return close
    monkeypatch.setattr(stt, "close_on_reseat", _close)
    monkeypatch.setattr(X.Executor, "_seat_supervision", lambda self, *a: None)
    env = {X.PLACEMENT_DEPLOYMENT_ENV: json.dumps({"directory_databook": {"uuid": "dir-bk", "channel": 9},
                                                   "directory_model": "identity",
                                                   "deployment_name": "t"})} if dep else {}
    granter = _G()
    cid, bk = granter.create_book(CUSTODIAN)
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=granter,
                  state=InMemoryStateBook(), configurator_addr=CUSTODIAN, deliverer=_Deliverer(ok=True),
                  toolbox_ctx=ctx, placement_env=env, request_book=_RequestBook())
    return ex, bk


def test_a_grant_existing_reads_the_seat_before_and_closes_the_open_term_after(monkeypatch):
    events: list = []
    ex, bk = _reseat_executor(monkeypatch, events, held=False)
    r = ex.execute(build_request("grant_write", bk, ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.DELIVERED
    assert events == [("held?", ALICE, 77), ("grant", ALICE, "writer"), ("close", ALICE, 77, False, "dir-bk")]


def test_a_grant_existing_of_a_seat_already_held_hands_held_true_to_the_close(monkeypatch):
    events: list = []
    ex, bk = _reseat_executor(monkeypatch, events, held=True)
    ex.execute(build_request("grant_read", bk, ALICE, created_at=CA), at=CA)
    assert events[-1] == ("close", ALICE, 77, True, "dir-bk")          # close_on_reseat returns None on held


def test_a_grant_existing_with_no_directory_touches_no_seat_term(monkeypatch):
    events: list = []
    ex, bk = _reseat_executor(monkeypatch, events, dep=False)
    r = ex.execute(build_request("grant_read", bk, ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.DELIVERED and events == [("grant", ALICE, "reader")]


def test_the_close_answer_rides_the_result_and_a_bad_one_is_logged_at_warning(monkeypatch, caplog):
    import logging
    for answer, warns in (({"status": "closed", "term": {"version": 2}}, False),
                          ({"status": "skipped", "reason": "seat read failed: x"}, True),
                          ({"status": "failed", "reason": "boom"}, True),
                          ({"status": "moved", "reason": "moved"}, True)):
        caplog.clear()
        events: list = []
        ex, bk = _reseat_executor(monkeypatch, events, close=answer)
        with caplog.at_level(logging.WARNING, logger="autoapprover.execute"):
            r = ex.execute(build_request("grant_write", bk, ALICE, created_at=CA), at=CA)
        assert r.status is ExecStatus.DELIVERED and r.term_close == answer
        assert bool([m for m in caplog.records if "seat term not closed" in m.getMessage()]) is warns


def test_no_close_answer_leaves_term_close_none(monkeypatch):
    events: list = []
    ex, bk = _reseat_executor(monkeypatch, events, close=None)
    assert ex.execute(build_request("grant_write", bk, ALICE, created_at=CA), at=CA).term_close is None


def test_the_granters_channel_is_used_and_without_one_nothing_is_granted(monkeypatch):
    events: list = []
    ex, bk = _reseat_executor(monkeypatch, events, granter_channel=88, chain_channel=None)   # no chain binding
    ex.execute(build_request("grant_write", bk, ALICE, created_at=CA), at=CA)
    assert events[0] == ("held?", ALICE, 88) and events[-1][:3] == ("close", ALICE, 88)
    events.clear()
    ex, bk = _reseat_executor(monkeypatch, events, granter_channel=None, chain_channel=77)   # granter cannot say
    r = ex.execute(build_request("grant_write", bk, ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and events == []     # its book cannot be told from the custodian's own
    events.clear()
    ex, bk = _reseat_executor(monkeypatch, events, granter_channel=88, chain_channel=77)     # both: the granter's
    ex.execute(build_request("grant_write", bk, ALICE, created_at=CA), at=CA)
    assert events[0] == ("held?", ALICE, 88)
