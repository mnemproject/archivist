"""The archive-entry sync lane: sync_archive_entries runs inside the tick on a schedule, never stops the cycle,
and is retried after a refusal or a fault. The tool is faked here; its own behaviour is tested in the toolbox."""
from autoapprover.archive_sync import (MIN_INTERVAL_SECONDS, ArchiveSyncLane, archive_sync_lane_from_env,
                                       interval_from_env)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Tool:
    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def __call__(self, **kw):
        self.calls.append(kw)
        r = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(r, Exception):
            raise r
        return r


OK = {"tool": "sync_archive_entries", "status": "done", "written": [{"namespace_channel": "ns:7", "paths": ["a"]}],
      "failed": []}


def test_runs_for_real_not_a_dry_run_and_counts_what_it_wrote():
    tool = Tool(OK)
    out = ArchiveSyncLane(run=tool, interval_seconds=60, clock=Clock()).drain()
    assert tool.calls == [{"dry_run": False}]
    assert out == {"ran": True, "skipped": 0, "written": 1, "errors": [],
                   "written_channels": [{"namespace_channel": "ns:7", "anchor": None}]}


def test_waits_out_the_interval_then_runs_again():
    clock, tool = Clock(), Tool(OK)
    lane = ArchiveSyncLane(run=tool, interval_seconds=60, clock=clock)
    lane.drain()
    clock.t += 59
    assert lane.drain()["ran"] is False and len(tool.calls) == 1
    clock.t += 60
    assert lane.drain()["ran"] is True and len(tool.calls) == 2


def test_a_fault_is_reported_with_its_message_and_retried_after_a_backoff():
    clock, tool = Clock(), Tool(ConnectionError("chain down"), OK)
    lane = ArchiveSyncLane(run=tool, interval_seconds=3600, clock=clock)
    out = lane.drain()
    assert out["errors"] == [{"uuid": None, "error": "archive sync: ConnectionError: chain down"}]
    assert out["written"] == 0
    clock.t += 59
    assert lane.drain()["ran"] is False           # a down chain is not hit every tick
    clock.t += 1
    assert lane.drain()["written"] == 1


def test_a_permanent_refusal_backs_off_exponentially_up_to_the_interval_and_resets_on_success():
    clock = Clock()
    tool = Tool({"status": "routed", "reason": "no ledger"})
    lane = ArchiveSyncLane(run=tool, interval_seconds=300, clock=clock)
    waits = []
    for _ in range(5):
        assert lane.drain()["ran"] is True
        # step a second at a time until the lane is due again
        n = 0
        while True:
            clock.t += 1
            n += 1
            if lane._due is not None and clock.t >= lane._due:
                break
        waits.append(n)
    assert waits == [60, 120, 240, 300, 300]
    tool.results = [OK]
    assert lane.drain()["written"] == 1 and lane._failures == 0


def test_a_refused_run_is_reported_and_retried():
    clock = Clock()
    tool = Tool({"status": "routed", "reason": "could not read the ledger"}, OK)
    lane = ArchiveSyncLane(run=tool, interval_seconds=3600, clock=clock)
    assert "could not read the ledger" in lane.drain()["errors"][0]["error"]
    clock.t += 60
    assert lane.drain()["ran"] is True and len(tool.calls) == 2


def test_a_namespace_book_that_could_not_be_written_is_an_error_but_the_run_counts():
    clock = Clock()
    res = {"status": "failed", "written": [], "failed": [{"namespace_channel": "ns:9", "reason": "locked"}]}
    lane = ArchiveSyncLane(run=Tool(res), interval_seconds=3600, clock=clock)
    out = lane.drain()
    assert out["errors"] == [{"uuid": None, "error": "archive sync failed on ns:9: locked"}]
    clock.t += 1
    assert lane.drain()["ran"] is False            # the whole run happened; the next one is an interval away


def test_interval_zero_is_off():
    tool = Tool(OK)
    assert ArchiveSyncLane(run=tool, interval_seconds=0).drain()["ran"] is False and tool.calls == []


def test_the_lane_is_off_unless_the_person_opts_in_and_the_kill_switches_all_work():
    assert interval_from_env({})[0] == 0 and "not set" in interval_from_env({})[1]
    for off in ("0", "false", "OFF", "no"):
        assert interval_from_env({"AUTOAPPROVER_ARCHIVE_SYNC_SECONDS": off})[0] == 0
    assert interval_from_env({"AUTOAPPROVER_ARCHIVE_SYNC_SECONDS": "often"})[0] == 0
    assert interval_from_env({"AUTOAPPROVER_ARCHIVE_SYNC_SECONDS": "\u00b2"})[0] == 0      # isdigit() but not int()-able
    assert interval_from_env({"AUTOAPPROVER_ARCHIVE_SYNC_SECONDS": "900"})[0] == 900
    assert interval_from_env({"AUTOAPPROVER_ARCHIVE_SYNC_SECONDS": "5"})[0] == MIN_INTERVAL_SECONDS


SEAT = {"custodian_principal_book": "0xbook", "custodian_principal_channel": 1, "extra": "x"}


def test_factory_off_when_unset_when_zero_and_when_there_is_no_seating_record():
    calls = []

    def disp(*a, **k):
        calls.append(a)
    assert archive_sync_lane_from_env({}, SEAT, disp, "ctx")[0] is None
    assert archive_sync_lane_from_env({"AUTOAPPROVER_ARCHIVE_SYNC_SECONDS": "0"}, SEAT, disp, "ctx")[0] is None
    lane, why = archive_sync_lane_from_env({"AUTOAPPROVER_ARCHIVE_SYNC_SECONDS": "600"}, None, disp, "ctx")
    assert lane is None and "seating record" in why
    assert calls == []


def test_factory_dispatches_only_sync_archive_entries_with_dry_run_and_the_ledger_deployment():
    calls = []

    def disp(kind, ctx, params):
        calls.append((kind, ctx, params))
        return {"status": "done", "written": [], "failed": []}
    lane, why = archive_sync_lane_from_env({"AUTOAPPROVER_ARCHIVE_SYNC_SECONDS": "600"}, SEAT, disp, "ctx",
                                           clock=Clock())
    assert lane is not None and "600" in why
    lane.drain()
    assert calls == [("sync_archive_entries", "ctx", {"dry_run": False, "deployment": {
        "custodian_principal_book": "0xbook", "custodian_principal_channel": 1}})]
    assert all(k != "deliver_seated_keys" for k, _c, _p in calls)


def test_the_run_logs_which_books_it_wrote(caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="autoapprover.archive_sync"):
        ArchiveSyncLane(run=Tool({"status": "done", "written": [{"namespace_channel": "ns:7", "anchor": "0xabc"}],
                                  "failed": []}), interval_seconds=300, clock=Clock()).drain()
    assert "ns:7" in caplog.text and "0xabc" in caplog.text


def _proc(drain):
    from autoapprover.execute import Executor
    from autoapprover.intelligence import IntelligenceRouter
    from autoapprover.processor import RequestProcessor
    from autoapprover.state import InMemoryCursorStore, InMemoryStateBook
    from custodian_toolbox import ToolContext
    from test_processor import FakePolicyBook, FakePoster, FakeRequestBook

    state = InMemoryStateBook()
    ex = Executor(bind_requester=None, submitter=None, granter=None, state=state, configurator_addr="5C",
                  toolbox_ctx=ToolContext(stack=object()))
    return RequestProcessor(request_book=FakeRequestBook([]), policy_book=FakePolicyBook([]), executor=ex,
                            router=IntelligenceRouter(state=state, http=FakePoster(), endpoint="https://x.example"),
                            cursor_store=InMemoryCursorStore(), state=state, signer="5C",
                            now=lambda: "2026-12-08T00:00:00Z", archive_sync_drain=drain)


def test_the_tick_runs_the_lane_and_reports_it():
    report = _proc(ArchiveSyncLane(run=Tool(OK), interval_seconds=60, clock=Clock()).drain).run_cycle()
    assert report.archive_entries_written == 1 and report.as_dict()["archive_entries_written"] == 1
    assert report.as_dict()["archive_entries_books"] == [{"namespace_channel": "ns:7", "anchor": None}]


def test_a_fault_in_the_lane_does_not_stop_the_cycle():
    def boom():
        raise RuntimeError("x")
    report = _proc(boom).run_cycle()
    assert {"uuid": None, "error": "archive sync drain: RuntimeError"} in report.errors


def test_the_sync_runs_after_the_requests_so_a_slow_run_never_holds_them():
    order = []
    from test_processor import FakeRequestBook
    orig = FakeRequestBook.list_requests

    def spy(self, *a, **k):
        order.append("requests")
        return orig(self, *a, **k)
    FakeRequestBook.list_requests = spy
    try:
        def drain():
            order.append("sync")
            return {}
        _proc(drain).run_cycle()
    finally:
        FakeRequestBook.list_requests = orig
    assert order == ["requests", "sync"]


def test_a_run_that_skipped_something_is_run_again_soon_not_after_an_interval():
    clock = Clock()
    skipped = {"status": "done", "written": [], "failed": [],
               "skipped": [{"namespace_channel": "ns:3", "target": "own", "reason": "ledger moved"}]}
    tool = Tool(skipped, skipped, OK)
    lane = ArchiveSyncLane(run=tool, interval_seconds=3600, clock=clock)
    out = lane.drain()
    assert out["ran"] is True and out["skipped"] == 1
    clock.t += 59
    assert lane.drain()["ran"] is False
    clock.t += 1
    assert lane.drain()["ran"] is True                       # after 60 s, not 3600 s
    clock.t += 119
    assert lane.drain()["ran"] is False                      # the backoff doubles while it keeps skipping
    clock.t += 1
    assert lane.drain()["ran"] is True and len(tool.calls) == 3
    clock.t += 3599
    assert lane.drain()["ran"] is False                      # a clean run waits the whole interval again
    clock.t += 1
    assert lane.drain()["ran"] is True


def test_the_scheduled_sync_is_never_a_dry_run():
    """The lane exists to write the repair: `dry_run=False` on every scheduled run (the person's dry run is manual)."""
    tool = Tool(OK)
    ArchiveSyncLane(run=tool, interval_seconds=300, clock=Clock()).drain()
    assert tool.calls and all(c == {"dry_run": False} for c in tool.calls)
