"""The block-by-block event plane (bootstrap.block_events): the generic dispatcher the watcher's index
duties hook into, its durable digest cursor, and the pallet-event classification for the ACL trigger.

The invariants under test:
- dispatch matches by event id OR predicate; a block's matches arrive in ONE handler call;
- handler ISOLATION: one duty's raise is logged and never reaches another handler (each duty owns its
  own error discipline — that is the dispatcher's contract);
- classification is conservative: an event id the code has never seen (a future pallet event) counts
  as ACL-relevant; only the explicit content-plane/global-set list is irrelevant;
- the digest cursor is durable (a restarted listener resumes from what it already digested).
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "bootstrap"))

from bootstrap.block_events import (ACL_IRRELEVANT_EVENTS, ANCHOR_EVENT, BlockEvent,  # noqa: E402
                                    BlockEventDispatcher, SqliteBlockCursor, acl_relevant)


def _ev(event_id, attributes=None, module="Metarium", block=7):
    return BlockEvent(module_id=module, event_id=event_id, attributes=attributes, block_number=block)


# ---------------------------------------------------------------- dispatcher

def test_dispatch_matches_by_event_id_with_one_call_per_block():
    got = []
    d = BlockEventDispatcher()
    d.on(ANCHOR_EVENT, lambda bn, evs: got.append((bn, [e.attributes for e in evs])))
    d.dispatch_block(7, [_ev(ANCHOR_EVENT, attributes=[4, "a", "b"]),
                         _ev("ArikuriCreated"),
                         _ev(ANCHOR_EVENT, attributes=[5, "c", "d"])])
    assert got == [(7, [[4, "a", "b"], [5, "c", "d"]])]   # both anchors, ONE call, arikuri filtered


def test_dispatch_matches_by_predicate():
    got = []
    d = BlockEventDispatcher()
    d.on(acl_relevant, lambda bn, evs: got.extend(e.event_id for e in evs))
    d.dispatch_block(7, [_ev("NodeAddedToChannelActantSet"), _ev(ANCHOR_EVENT), _ev("ChannelCreated")])
    assert got == ["NodeAddedToChannelActantSet", "ChannelCreated"]


def test_unmatched_block_does_not_call_the_handler():
    got = []
    d = BlockEventDispatcher()
    d.on(ANCHOR_EVENT, lambda bn, evs: got.append(bn))
    d.dispatch_block(7, [_ev("ArikuriCreated")])
    assert got == []


def test_handler_isolation_a_raise_is_logged_and_never_starves_the_next_handler():
    logs, got = [], []
    d = BlockEventDispatcher(log=logs.append)

    def _boom(bn, evs):
        raise RuntimeError("duty exploded")

    d.on(ANCHOR_EVENT, _boom, label="refresher")
    d.on(ANCHOR_EVENT, lambda bn, evs: got.append(bn))
    d.dispatch_block(7, [_ev(ANCHOR_EVENT)])
    assert got == [7]                                   # the second handler still ran
    assert any("refresher" in m and "block 7" in m for m in logs)


def test_range_end_delivers_meta_and_isolates_errors():
    logs, got = [], []
    d = BlockEventDispatcher(log=logs.append)
    d.on_range_end(lambda meta: (_ for _ in ()).throw(RuntimeError("flush failed")), label="flaky")
    d.on_range_end(got.append)
    d.end_range({"fin_number": 42})
    assert got == [{"fin_number": 42}]
    assert any("flaky" in m for m in logs)


# ------------------------------------------------------------ classification

def test_membership_events_are_acl_relevant():
    for eid in ("ChannelCreated", "NodeAddedToChannelActantSet", "NodeRemovedFromChannelActantSet",
                "NodeAddedToChannelListenerSet", "NodeRemovedFromChannelListenerSet",
                "ChannelBookUuidSet", "ChannelTransferred"):
        assert acl_relevant(_ev(eid)), eid


def test_content_plane_and_global_set_events_are_not():
    for eid in sorted(ACL_IRRELEVANT_EVENTS):
        assert not acl_relevant(_ev(eid)), eid
    assert ANCHOR_EVENT in ACL_IRRELEVANT_EVENTS          # the anchor is the REFRESH duty's event


def test_unknown_future_metarium_event_is_conservatively_relevant():
    assert acl_relevant(_ev("SomeFutureMembershipEvent"))


def test_other_pallets_never_trigger():
    assert not acl_relevant(_ev("ExtrinsicSuccess", module="System"))
    assert not acl_relevant(_ev("Transfer", module="Balances"))


def test_eventless_storage_rewrite_paths_trigger_conservatively():
    """A runtime upgrade's migration and a sudo storage act can rewrite the pallet's storage with NO
    metarium event — the decode-drift hole. Both must trigger a wholesale apply."""
    assert acl_relevant(_ev("CodeUpdated", module="System"))
    assert acl_relevant(_ev("Sudid", module="Sudo"))


# ------------------------------------------------------------------- cursor

def test_block_cursor_is_durable(tmp_path):
    db = str(tmp_path / "watch-state.sqlite")
    c = SqliteBlockCursor(db)
    assert c.get() is None                                # cold: no digested watermark
    c.advance(100)
    c.advance(107)
    assert c.get() == 107
    assert SqliteBlockCursor(db).get() == 107             # a restarted listener resumes


def test_block_cursor_memory_mode():
    c = SqliteBlockCursor(":memory:")
    assert c.get() is None
    c.advance(3)
    assert c.get() == 3


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
