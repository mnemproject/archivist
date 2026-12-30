"""The channel-ACL projection (content-plane-simplification §5): the fail-stop projector (watcher duty
№2) and the fail-closed table view the broker consults instead of a per-request chain query.

The invariants under test are the design's hardened spec verbatim:
- applied at finality, table + cursor in one transaction, set-idempotent;
- FAIL-STOP: an undecodable snapshot halts the cursor (heads still recorded, alarm fired) — never
  skip-and-advance;
- FAIL-CLOSED authorize: past EITHER lag gauge (cursor lag / finality stall), on a silent watcher
  (heartbeat age), before the first apply, and during a force_resync — deny, full stop, no fallback
  chain read;
- force_resync = clear (authoritative-empty) + deterministic re-derivation from finalized head state.
"""
import pytest

from index.acl_projection import AclProjectionHalted, AclProjector, AclTableView
from index.repository import InMemoryRepository


class FakeChain:
    """The projector's chain surface: scripted heads + snapshots. `undecodable=True` models the
    fail-stop trigger (a snapshot read that cannot be strictly decoded raises, like
    `channels_snapshot`'s ChainError)."""

    def __init__(self):
        self.fin_number, self.fin_hash, self.head_number = 100, "0x64", 102
        self.channels = {5: {"actants": ["5Alice"], "listeners": ["5Bob"]}}
        self.books = {"BK": 5}
        self.undecodable = False

    def finalized_head(self):
        return self.fin_number, self.fin_hash

    def chain_head_number(self):
        return self.head_number

    def channels_snapshot(self, *, block_hash=None):
        if self.undecodable:
            raise RuntimeError("undecodable Channels entry")
        assert block_hash == self.fin_hash    # snapshots are pinned to the finalized hash
        return {cid: dict(m) for cid, m in self.channels.items()}

    def books_snapshot(self, *, block_hash=None):
        return dict(self.books)


@pytest.fixture()
def world():
    chain, repo = FakeChain(), InMemoryRepository()
    clock = {"now": 1000.0}
    alarms: list = []
    projector = AclProjector(chain, repo, alarm=alarms.append, clock=lambda: clock["now"])
    view = AclTableView(repo, max_cursor_lag_blocks=30, max_finality_lag_blocks=20,
                        max_heartbeat_age_seconds=90.0, clock=lambda: clock["now"])
    return chain, repo, projector, view, clock, alarms


def test_apply_once_projects_snapshot_and_cursor(world):
    chain, repo, projector, view, _, _ = world
    out = projector.apply_once()
    assert out["applied"] and out["block_number"] == 100 and out["channels"] == 1
    assert repo.channel_acl(5) == {"actants": ["5Alice"], "listeners": ["5Bob"]}
    assert repo.acl_channel_for_book("BK") == 5
    cur = repo.acl_cursor()
    assert cur["block_number"] == 100 and cur["finalized_head"] == 100 and cur["chain_head"] == 102


def test_apply_once_is_heartbeat_only_when_cursor_is_current(world):
    chain, repo, projector, _, clock, _ = world
    projector.apply_once()
    clock["now"] = 1010.0
    chain.head_number = 103                              # best head moves; finality doesn't
    out = projector.apply_once()
    assert not out["applied"] and out["reason"] == "cursor is current"
    cur = repo.acl_cursor()
    assert cur["updated_at"] == 1010.0 and cur["chain_head"] == 103   # gauges refreshed anyway


def test_revoke_disappears_on_the_next_snapshot(world):
    chain, repo, projector, view, _, _ = world
    projector.apply_once()
    assert view.is_listener(5, "5Bob")
    chain.channels[5]["listeners"] = []                  # the on-chain revoke, finalized
    chain.fin_number, chain.fin_hash, chain.head_number = 101, "0x65", 103
    projector.apply_once()
    assert not view.is_listener(5, "5Bob")               # never resurrects


def test_fail_stop_halts_cursor_records_heads_and_alarms(world):
    chain, repo, projector, _, clock, alarms = world
    projector.apply_once()
    chain.fin_number, chain.fin_hash, chain.head_number = 110, "0x6e", 112
    chain.undecodable = True
    clock["now"] = 1060.0
    with pytest.raises(AclProjectionHalted):
        projector.apply_once()
    cur = repo.acl_cursor()
    assert cur["block_number"] == 100                    # NEVER past a block it did not fully apply
    assert cur["finalized_head"] == 110 and cur["updated_at"] == 1060.0   # honesty of the gauges
    assert alarms and "HALTED" in alarms[0]


def test_view_admits_when_fresh(world):
    chain, repo, projector, view, _, _ = world
    projector.apply_once()
    assert view.channel_actants(5) == ["5Alice"]
    assert view.is_listener(5, "5Bob") and not view.is_listener(5, "5Mallory")
    assert view.channel_for_book("BK") == 5
    assert view.status()["ok"] is True
    assert view.status()["paused"] is False


def test_view_fails_closed_before_any_projection(world):
    _, _, _, view, _, _ = world
    assert view.channel_actants(5) == [] and not view.is_listener(5, "5Bob")
    assert view.channel_for_book("BK") is None
    assert view.status()["ok"] is False


def test_view_fails_closed_on_stale_heartbeat(world):
    chain, repo, projector, view, clock, _ = world
    projector.apply_once()
    clock["now"] = 1000.0 + 91.0                         # silence past the age bound = a dead watcher
    assert view.channel_actants(5) == [] and not view.healthy
    assert "heartbeat" in view.status()["reason"]


def test_view_fails_closed_on_cursor_lag(world):
    chain, repo, projector, view, _, _ = world
    projector.apply_once()
    repo.record_acl_heads(finalized_head=131, chain_head=132, updated_at=1001.0)  # 131-100 > 30
    assert view.channel_actants(5) == []
    assert "cursor lag" in view.status()["reason"]


def test_view_fails_closed_on_finality_stall(world):
    chain, repo, projector, view, _, _ = world
    projector.apply_once()
    repo.record_acl_heads(finalized_head=100, chain_head=121, updated_at=1001.0)  # 121-100 > 20
    assert view.channel_actants(5) == []
    assert "finality stall" in view.status()["reason"]


def test_force_resync_denies_during_and_recovers_after(world):
    chain, repo, projector, view, clock, _ = world
    projector.apply_once()
    repo.clear_acl()                                     # what force_resync does first
    assert view.channel_actants(5) == []                 # authoritative-empty → deny
    out = projector.force_resync()
    clock["now"] += 1.5                                  # past the view's 1s health memo (real clocks move)
    assert out["applied"] and view.channel_actants(5) == ["5Alice"]


def test_force_resync_halt_leaves_the_table_empty(world):
    chain, repo, projector, view, _, alarms = world
    projector.apply_once()
    chain.undecodable = True
    chain.fin_number, chain.fin_hash = 110, "0x6e"
    with pytest.raises(AclProjectionHalted):
        projector.force_resync()
    assert repo.channel_acl(5) is None                   # cleared, not half-applied
    assert view.channel_actants(5) == []                 # fail closed until a clean resync


def test_unchanged_snapshot_advances_cursor_without_rewrite(world):
    """Membership rarely changes: an identical snapshot advances ONLY the cursor (else the lag gauge
    would false-trip) and skips the wholesale table rewrite."""
    chain, repo, projector, view, clock, _ = world
    projector.apply_once()
    chain.fin_number, chain.fin_hash, chain.head_number = 101, "0x65", 103
    clock["now"] = 1006.0
    out = projector.apply_once()
    assert not out["applied"] and "unchanged" in out["reason"]
    cur = repo.acl_cursor()
    assert cur["block_number"] == 101 and cur["finalized_head"] == 101   # cursor moved
    clock["now"] = 1007.5                                # past the health memo
    assert view.channel_actants(5) == ["5Alice"]         # table intact, gauges healthy


def test_implausibly_empty_snapshot_halts_never_applies(world):
    """ZERO channels over a populated table = a broken storage view (syncing node, wrong chain), not
    a mass retirement — halt + alarm; applying it would be a silent global deny that reads healthy."""
    chain, repo, projector, view, clock, alarms = world
    projector.apply_once()
    chain.channels = {}                                  # the RPC's storage view goes empty
    chain.fin_number, chain.fin_hash = 101, "0x65"
    with pytest.raises(AclProjectionHalted, match="ZERO channels"):
        projector.apply_once()
    assert repo.channel_acl(5) is not None               # the populated table survives
    assert repo.acl_cursor()["block_number"] == 100      # cursor frozen
    assert any("implausibly-empty" in a for a in alarms)
    # a DELIBERATE wipe goes through force_resync: clear first ⇒ the guard passes on an empty table
    out = projector.force_resync()
    assert out["applied"] and out["channels"] == 0


def test_authorizing_resolver_over_the_table_view(world):
    """The end-to-end §5 shape: AuthorizingResolver's duck-typed ACL surface IS the table view — grants
    flow when the projection is fresh, and the same request denies (uniform None) once the watcher goes
    silent. No chain object anywhere in the request path."""
    from index.authz import AuthorizingResolver
    from index.capability import CapabilityMinter
    from index.resolver import Resolver

    chain, repo, projector, view, clock, _ = world
    projector.apply_once()
    repo.put_book("BK", root_kuri="blake3://" + "ab" * 32, paths={"/a": "blake3://" + "11" * 32})
    az = AuthorizingResolver(Resolver(repo), CapabilityMinter(b"0" * 32, clock=lambda: clock["now"]),
                             view, channel_of=view.channel_for_book, clock=lambda: clock["now"])
    grant = az.authorize_read("BK", "/a", "5Bob")        # a listener reads
    assert grant is not None and grant.kuri == "blake3://" + "11" * 32
    grant = az.authorize_read("BK", "/a", "5Alice")      # an ACTANT reads too (read = actant ∪ listener)
    assert grant is not None
    assert az.authorize_read("BK", "/a", "5Mallory") is None
    clock["now"] += 120.0                                # watcher silent past the age bound
    assert az.authorize_read("BK", "/a", "5Bob") is None  # fail closed, uniform denial


# ---------------------------------------------------- advance_quiet (the block-digest fast path)

def test_advance_quiet_advances_the_cursor_without_a_snapshot_fetch(world):
    """A digested range with no membership-relevant events: the cursor walks forward on the block
    listener's word alone — no channels_snapshot read — and the gauges stay fresh."""
    chain, repo, projector, view, clock, _ = world
    projector.apply_once()
    clock["now"] = 1010.0
    chain.undecodable = True                             # PROVE no fetch happens: a fetch would raise
    out = projector.advance_quiet(fin_number=110, fin_hash="0x6e", chain_head=112)
    assert out["advanced"] and not out["applied"]
    cur = repo.acl_cursor()
    assert cur["block_number"] == 110 and cur["finalized_head"] == 110 and cur["chain_head"] == 112
    assert cur["updated_at"] == 1010.0
    assert view.healthy                                  # authorize keeps flowing over the quiet range


def test_advance_quiet_refuses_before_a_first_apply(world):
    """No applied base in THIS process ⇒ quiet-advance would vouch for state it never saw. Heads are
    still recorded (honest gauges), the cursor stays put, authorize stays fail-closed."""
    chain, repo, projector, view, clock, _ = world
    out = projector.advance_quiet(fin_number=110, fin_hash="0x6e", chain_head=112)
    assert not out["advanced"]
    assert repo.acl_cursor()["block_number"] == -1       # heads recorded, no applied cursor
    assert not view.healthy


def test_advance_quiet_refuses_while_halted_until_an_apply_heals(world):
    """A halt latches: the quiet fast path must never walk the cursor past state a failed apply left
    unapplied. Only a successful apply_once (the catch-up) clears it."""
    chain, repo, projector, view, clock, alarms = world
    projector.apply_once()
    chain.fin_number, chain.fin_hash, chain.undecodable = 105, "0x69", True
    with pytest.raises(AclProjectionHalted):
        projector.apply_once()
    out = projector.advance_quiet(fin_number=106, fin_hash="0x6a", chain_head=108)
    assert not out["advanced"]
    assert repo.acl_cursor()["block_number"] == 100      # frozen at the last applied block
    chain.undecodable = False                            # cause fixed →
    projector.apply_once()                               # the (re)connect catch-up heals the latch
    out = projector.advance_quiet(fin_number=107, fin_hash="0x6b", chain_head=108)
    assert out["advanced"] and repo.acl_cursor()["block_number"] == 107


def test_advance_quiet_is_a_noop_when_the_cursor_is_current(world):
    chain, repo, projector, _, clock, _ = world
    projector.apply_once()
    clock["now"] = 1005.0
    out = projector.advance_quiet(fin_number=100, fin_hash="0x64", chain_head=103)
    assert not out["advanced"] and out["reason"] == "cursor is current"
    cur = repo.acl_cursor()
    assert cur["block_number"] == 100 and cur["updated_at"] == 1005.0   # heartbeat refreshed anyway


def test_advance_quiet_signals_needs_apply_so_a_transient_halt_heals_on_the_next_head(world):
    """S2 (review): a refused quiet-advance must TELL the caller to retry apply_once now — else a
    transient halt on a membership-quiet chain fails closed until the next event or reconnect."""
    chain, repo, projector, view, clock, _ = world
    projector.apply_once()
    chain.fin_number, chain.fin_hash, chain.undecodable = 105, "0x69", True
    with pytest.raises(AclProjectionHalted):
        projector.apply_once()                           # the transient blip
    chain.undecodable = False                            # blip over; chain stays membership-quiet
    out = projector.advance_quiet(fin_number=106, fin_hash="0x6a", chain_head=108)
    assert not out["advanced"] and out["needs_apply"]    # the listener retries apply_once on this
    projector.apply_once()                               # ...which heals immediately
    out = projector.advance_quiet(fin_number=107, fin_hash="0x6b", chain_head=108)
    assert out["advanced"] and not out["needs_apply"]


# --------------------------------------------------- custodian scoping (per-custodian projections)

def test_scoped_projector_filters_foreign_channels_and_books():
    """The index serves ONE custodian's channels; on a shared chain other custodians' membership is
    not its concern — scoped out post-fetch, before the guard and the shape dedup."""
    chain, repo = FakeChain(), InMemoryRepository()
    chain.channels = {5: {"actants": ["5Alice"], "listeners": [], "custodian": "5Cust"},
                      9: {"actants": ["5Eve"], "listeners": [], "custodian": "5Other"}}
    chain.books = {"BK": 5, "FOREIGN": 9}
    projector = AclProjector(chain, repo, custodians={"5Cust"})
    out = projector.apply_once()
    assert out["applied"] and out["channels"] == 1
    assert repo.channel_acl(5) is not None
    assert repo.channel_acl(9) is None                   # foreign channel never lands
    assert repo.acl_channel_for_book("BK") == 5
    assert repo.acl_channel_for_book("FOREIGN") is None  # its book binding neither


def test_scoped_projector_halts_when_custodian_is_undecodable():
    """With scoping on, a channel that can't be classified is a fail-stop, never a guess."""
    chain, repo = FakeChain(), InMemoryRepository()
    chain.channels = {5: {"actants": [], "listeners": []}}   # no custodian field
    projector = AclProjector(chain, repo, custodians={"5Cust"})
    with pytest.raises(AclProjectionHalted, match="no custodian"):
        projector.apply_once()


def test_unscoped_projector_is_unchanged():
    chain, repo = FakeChain(), InMemoryRepository()
    chain.channels = {5: {"actants": ["5Alice"], "listeners": [], "custodian": "5Whoever"}}
    out = AclProjector(chain, repo).apply_once()
    assert out["applied"] and repo.channel_acl(5) is not None


def test_view_serves_when_paused_despite_stale_heartbeat(world):
    """Pause-aware (dynamic chain): a paused node sends no heartbeat, but its frozen chain's ACL is still
    valid — the gate must SERVE. A genuinely-dead watcher on a live chain is not paused, so it still fails."""
    chain, repo, projector, view, clock, _ = world
    projector.apply_once()
    clock["now"] = 1000.0 + 91.0                          # heartbeat now stale
    assert not view.healthy                                # a stale, un-paused cursor fails closed
    repo.set_acl_paused(True)                              # the pauser marks the chain idle
    clock["now"] += 2.0                                    # past the view's 1s health-memo → re-evaluate
    assert view.healthy and "paused" in view.status()["reason"]   # → serves the last-good ACL
    assert view.channel_actants(5) == ["5Alice"]           # resolves membership (not fail-closed empty)
    repo.record_acl_heads(finalized_head=100, chain_head=100, updated_at=clock["now"])  # wake → clears pause
    clock["now"] += 2.0
    assert view.healthy                                    # fresh again (not paused, recent heartbeat)


def test_view_logs_fail_closed_once_per_interval_and_recovery(world, caplog):
    chain, repo, projector, view, clock, _ = world
    projector.apply_once()
    with caplog.at_level("WARNING", logger="index.acl_projection"):
        assert view.healthy                                   # healthy start: nothing logged
        assert not caplog.records
        clock["now"] = 1000.0 + 91.0                          # watcher silent past the bound
        for _ in range(3):
            assert not view.healthy
            clock["now"] += 1.5                               # past the 1 s memo, inside the interval
        fails = [r for r in caplog.records if "ACL fail-closed" in r.getMessage()]
        assert len(fails) == 1 and "stale heartbeat" in fails[0].getMessage()
        clock["now"] += 60.0                                  # still failing a minute later → repeat
        assert not view.healthy
        assert sum("ACL fail-closed" in r.getMessage() for r in caplog.records) == 2
        clock["now"] += 2.0
        projector.apply_once()                                # watcher back → heartbeat fresh
        assert view.healthy
        assert any("ACL recovered" in r.getMessage() for r in caplog.records)
