"""The chain watcher — ONE daemon replaces the per-agent polling loops. Root-change on a watched channel
(custodian_metadata moves on every file_request anchor) fires the agent's hook within a block instead of a
15m poll finding it. The correctness core is compare-roots against a DURABLE watermark: subscription,
startup catch-up, and heartbeat are the same idempotent compare, so a lost push delays a hook but never
loses one. Hooks are at-least-once (fire-then-advance) and coalesced per channel (latest root wins)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.watcher import (CoalescingRunner, InMemoryWatchState, SqliteWatchState,  # noqa: E402
                               Watcher, WatchTarget, load_watchlist, render_hook)
from mnembook.client import ChainError, MnembookClient, _dial_first  # noqa: E402
from physical.agents import build_agent, watchlist_from_agents  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402


def _watcher(roots: dict, fired: list, state=None, targets=None):
    targets = targets or [WatchTarget(2, label="sudo-req"), WatchTarget(4, label="cust-req")]
    return Watcher(targets, current_root_for=roots.get, state=state or InMemoryWatchState(),
                   fire=lambda t, root: fired.append((t.channel_id, root)))


# ---- the compare core: catch-up / heartbeat / subscription are one code path ----

def test_check_once_fires_only_on_changed_roots():
    roots = {2: "blake3://r1"}                       # ch4 has no root yet
    fired: list = []
    w = _watcher(roots, fired)
    out = {o.channel_id: o for o in w.check_once()}
    assert fired == [(2, "blake3://r1")]             # first sighting IS a change (watermark empty)
    assert out[4].reason == "no root on chain" and not out[4].fired

    assert not any(o.fired for o in w.check_once())  # unchanged chain -> heartbeat is a no-op
    roots[2] = "blake3://r2"
    w.check_once()
    assert fired == [(2, "blake3://r1"), (2, "blake3://r2")]


def test_subscription_update_same_compare_and_unknown_channel_ignored():
    fired: list = []
    w = _watcher({}, fired)
    assert w.on_update(2, "blake3://r1").fired
    assert not w.on_update(2, "blake3://r1").fired   # duplicate delivery (initial-value fire) de-dupes
    assert w.on_update(99, "blake3://x") is None     # not on the watchlist -> ignored, not an error
    assert fired == [(2, "blake3://r1")]


def test_fire_then_advance_a_failing_hook_is_retried_next_check():
    # at-least-once: the watermark only advances AFTER the hook ran — a raising hook leaves it behind,
    # so the next catch-up/heartbeat re-fires instead of silently skipping the change.
    roots = {2: "blake3://r1"}
    attempts: list = []

    def flaky_fire(t, root):
        attempts.append(root)
        if len(attempts) == 1:
            raise RuntimeError("hook spawn failed")

    w = Watcher([WatchTarget(2)], current_root_for=roots.get, state=InMemoryWatchState(), fire=flaky_fire)
    assert w.check_once()[0].reason.startswith("error")   # tolerated, not raised (follower-style)
    assert w.check_once()[0].fired                        # retried and fired on the next pass
    assert attempts == ["blake3://r1", "blake3://r1"]


def test_sqlite_watermarks_survive_a_restart(tmp_path):
    db = str(tmp_path / "watch-state.sqlite")
    roots = {2: "blake3://r1"}
    fired: list = []
    _watcher(roots, fired, state=SqliteWatchState(db)).check_once()
    assert fired == [(2, "blake3://r1")]

    # a "restarted daemon": fresh state handle over the same file — the startup catch-up must NOT re-fire
    # the already-handled root, and must fire a root that changed while down.
    roots[2] = "blake3://r2"
    fired2: list = []
    outs = _watcher(roots, fired2, state=SqliteWatchState(db)).check_once()
    assert fired2 == [(2, "blake3://r2")]
    assert not any(o.fired for o in outs if o.channel_id != 2)


# ---- coalescing: one hook in flight per channel, latest root wins ----

class _Handle:
    def __init__(self):
        self.done = False

    def poll(self):
        return 0 if self.done else None


def test_coalescing_runner_collapses_midrun_roots_to_one_refire():
    spawned: list = []

    def spawn(t, root):
        h = _Handle()
        spawned.append((root, h))
        return h

    r = CoalescingRunner(spawn)
    r.fire(WatchTarget(2), "blake3://r1")
    r.fire(WatchTarget(2), "blake3://r2")            # lands mid-run -> pending
    r.fire(WatchTarget(2), "blake3://r3")            # supersedes r2: only the latest survives
    r.reap()
    assert [root for root, _ in spawned] == ["blake3://r1"]   # still running -> nothing new

    spawned[0][1].done = True
    r.reap()
    assert [root for root, _ in spawned] == ["blake3://r1", "blake3://r3"]
    spawned[1][1].done = True
    r.reap()
    assert not r.busy


def test_render_hook_substitutes_placeholders():
    t = WatchTarget(4, label="cust-req", hook=("claude", "-p", "/mnem-request-loop {label}", "--root={root}"))
    assert render_hook(t, "blake3://r9") == ["claude", "-p", "/mnem-request-loop cust-req",
                                             "--root=blake3://r9"]


def test_load_watchlist(tmp_path):
    p = tmp_path / "watchlist.json"
    p.write_text('[{"channel_id": 2, "label": "sudo-req", "hook": ["echo", "{root}"]},'
                 ' {"channel_id": 4},'
                 ' {"channel_id": 7, "label": "svc:7", "webhook": "http://127.0.0.1:8787/wake"}]')
    targets = load_watchlist(str(p))
    assert targets[0] == WatchTarget(2, label="sudo-req", hook=("echo", "{root}"))
    # a row with NEITHER delivery (a projected agent row awaiting its hook) is skipped, not an empty target
    assert targets[1] == WatchTarget(7, label="svc:7", webhook="http://127.0.0.1:8787/wake")
    assert len(targets) == 2


# ---- the client subscription surface ----

class _SubKey:
    def __init__(self, module, storage, params):
        self.params = params


class _SubbingFake(MetariumFake):
    """The shared pallet fake + the live client's subscription surface: `subscribe_storage` synchronously
    replays each key's CURRENT `Channels` entry (the initial-value fire), then the scripted updates."""

    def __init__(self):
        super().__init__()
        self.scripted: list = []                     # (channel_id, custodian_metadata) updates to replay

    def create_storage_key(self, module, storage, params):
        return _SubKey(module, storage, params)

    def subscribe_storage(self, storage_keys, handler):
        class _Val:
            def __init__(self, value):
                self.value = value

        for key in storage_keys:                     # the initial per-key fire with the current value
            cid = key.params[0]
            if handler(key, _Val({"custodian_metadata": self.custodian_metadata.get(cid)}), 0, "sub") is not None:
                return None
        for cid, cm in self.scripted:
            if handler(_SubKey("Metarium", "Channels", [cid]), _Val({"custodian_metadata": cm}), 1, "sub") is not None:
                return None
        return None


def test_subscribe_channel_roots_decodes_updates_and_honors_stop():
    fake = _SubbingFake()
    fake.custodian_metadata[2] = "blake3://r1"
    fake.scripted = [(2, "blake3://r2"), (4, None), (2, "blake3://r3")]
    got: list = []
    book = MnembookClient(fake, auto_sign=True)
    book.subscribe_channel_roots([2, 4], lambda cid, root: got.append((cid, root)),
                                 should_stop=lambda: len(got) >= 4)
    # initial fires for both keys (ch4 has no root -> None), then the scripted changes until stop
    assert got == [(2, "blake3://r1"), (4, None), (2, "blake3://r2"), (4, None)]


def test_subscribe_without_live_surface_raises_chainerror_so_caller_falls_back_to_polling():
    book = MnembookClient(MetariumFake(), auto_sign=True)   # the plain fake has no subscription surface
    with pytest.raises(ChainError):
        book.subscribe_channel_roots([2], lambda cid, root: None)


def test_dial_first_prefers_the_local_endpoint_and_falls_back_in_order():
    calls: list = []

    def make(url):
        calls.append(url)
        if url.startswith("ws://127.0.0.1"):
            raise ConnectionError("local node down")
        return f"client:{url}"

    assert _dial_first(["ws://127.0.0.1:9944", "wss://rpc.example.net"], make) == "client:wss://rpc.example.net"
    assert calls == ["ws://127.0.0.1:9944", "wss://rpc.example.net"]
    assert _dial_first(["ws://127.0.0.1:9944"], lambda u: f"client:{u}") == "client:ws://127.0.0.1:9944"
    with pytest.raises(ConnectionError):
        _dial_first(["ws://127.0.0.1:9944"], make)


# ---- watching the REAL anchor path: file_request moves custodian_metadata -> the watcher fires ----

def test_a_filed_request_changes_the_watched_root(tmp_path):
    from bootstrap.plan import default_config  # noqa: PLC0415
    from bootstrap.stack import build_stack  # noqa: PLC0415
    from physical.requests import build_request  # noqa: PLC0415

    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    inv = stack.inventory
    inv.define_request_type(signer="op", committed_at="t")

    fired: list = []
    w = Watcher([WatchTarget(1, label="req-book")], current_root_for=lambda cid: chain.custodian_metadata.get(cid),
                state=InMemoryWatchState(), fire=lambda t, root: fired.append(root))
    w.check_once()                                   # baseline: nothing anchored yet (or the empty book)
    baseline_fires = len(fired)

    req = build_request("whitelist_address", "5NewAgent", "5Sub", created_at="2026-07-02")
    inv.file_request(req, signer="op", committed_at="t")     # filing ends in anchor() -> root moves
    assert any(o.fired for o in w.check_once())              # ...and the watcher sees it
    assert len(fired) == baseline_fires + 1


# ---- the agent registry drives the watchlist ----

def test_build_agent_trigger_roundtrip_and_closed_vocab():
    a = build_agent("sudo-request-processor", "mnem-request-loop", run_as_loop=True,
                    trigger="chain_watch", reads_channels=[2])
    assert a["trigger"] == "chain_watch"
    assert "trigger" not in build_agent("x", "y")            # absent by default (pre-trigger records)
    with pytest.raises(ValueError):
        build_agent("x", "y", trigger="webhook")             # closed vocabulary at authoring


def test_watchlist_from_agents_recheck_the_wall_at_match_time():
    agents = [
        build_agent("sudo-req", "mnem-request-loop", run_as_loop=True, trigger="chain_watch",
                    reads_channels=[2]),
        build_agent("cust-req", "mnem-request-loop", run_as_loop=True, trigger="chain_watch",
                    reads_channels=[4, 7]),
        build_agent("timer-agent", "mnem-chat-triage", run_as_loop=True, loop_interval="15m",
                    reads_channels=[9]),                     # no trigger -> a timer agent, not watched
        build_agent("paused", "mnem-request-loop", run_as_loop=True, trigger="chain_watch",
                    reads_channels=[8], status="paused"),    # not active -> not watched
    ]
    forged = build_agent("forged", "mnem-request-loop", run_as_loop=True, reads_channels=[6])
    forged["trigger"] = "chain_watch "                       # x:enum is unenforced at validation...
    rows = watchlist_from_agents(agents + [forged])
    # ...so the closed vocab is re-checked at MATCH time: only the exact "chain_watch" rows survive
    assert [(r["channel_id"], r["agent_role"]) for r in rows] == \
        [(2, "sudo-req"), (4, "cust-req"), (7, "cust-req")]
    assert rows[0]["skill"] == "mnem-request-loop" and rows[0]["label"] == "sudo-req:2"


# ---- server-side index refresh: the on_refresh hook fires on a genuine root change ----

def test_on_refresh_called_before_fire_on_a_change():
    order: list = []
    roots = {7: "blake3://r1"}
    w = Watcher([WatchTarget(7, label="book")], current_root_for=roots.get,
                state=InMemoryWatchState(),
                fire=lambda t, r: order.append(("fire", t.channel_id, r)),
                on_refresh=lambda cid, r: order.append(("refresh", cid, r)))
    w.check_once()
    assert order == [("refresh", 7, "blake3://r1"), ("fire", 7, "blake3://r1")]  # refresh BEFORE the wake


def test_on_refresh_not_called_when_nothing_changed():
    calls: list = []
    roots = {7: "blake3://r1"}
    w = Watcher([WatchTarget(7)], current_root_for=roots.get, state=InMemoryWatchState(),
                fire=lambda t, r: None, on_refresh=lambda cid, r: calls.append(r))
    w.check_once(); w.check_once()                  # second pass: unchanged → no refresh
    assert calls == ["blake3://r1"]


def test_a_failing_refresh_never_blocks_the_hook_or_the_watermark():
    fired: list = []
    roots = {7: "blake3://r1"}
    def boom(cid, r):
        raise RuntimeError("index write failed")
    w = Watcher([WatchTarget(7)], current_root_for=roots.get, state=InMemoryWatchState(),
                fire=lambda t, r: fired.append(r), on_refresh=boom)
    out = w.check_once()[0]
    assert out.fired and fired == ["blake3://r1"]  # the wake still happened despite the refresh raising
    assert not w.check_once()[0].fired             # watermark advanced (best-effort refresh, not at-least-once)
