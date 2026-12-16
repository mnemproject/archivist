"""Custodian scoping of the block-digest hook receivers (ops/watch-channels.py `_ChannelScope`):
the digest is chain-wide, the receivers act only on the custodian set's channels — resolved on-chain
(`Channels[cid].custodian`), cached, re-opened by governance events through the dispatcher."""
import importlib.util
import os
import sys

import pytest

_REPO = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(_REPO, "services", "bootstrap"))

from bootstrap.block_events import BlockEvent, BlockEventDispatcher  # noqa: E402


def _load_watch_channels():
    spec = importlib.util.spec_from_file_location(
        "ops_watch_channels", os.path.join(_REPO, "ops", "watch-channels.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wc = _load_watch_channels()


class FakeBook:
    def __init__(self, custodians_by_channel):
        self.custodians = dict(custodians_by_channel)
        self.reads = 0

    def channel_custodian_of(self, cid):
        self.reads += 1
        return self.custodians.get(int(cid))


def test_unscoped_allows_everything_with_no_chain_reads():
    book = FakeBook({7: "5Other"})
    scope = wc._ChannelScope(book, [])
    assert scope.allows(7) and scope(999)
    assert book.reads == 0                               # empty set = yours; never even looks


def test_scoped_resolves_on_chain_and_caches():
    book = FakeBook({4: "5Cust", 9: "5Other"})
    scope = wc._ChannelScope(book, ["5Cust"])
    assert scope.allows(4) and not scope.allows(9)
    assert book.reads == 2
    assert scope.allows(4) and not scope.allows(9)       # cached — no re-reads
    assert book.reads == 2


def test_sweep_form_seeds_the_cache_from_the_in_hand_custodian():
    book = FakeBook({})                                  # chain reads would return None
    scope = wc._ChannelScope(book, ["5Cust"])
    assert scope.allows(4, custodian="5Cust")            # the sweep already holds the field
    assert not scope.allows(9, custodian="5Other")
    assert book.reads == 0
    assert scope.allows(4)                               # seeded — later event-path checks are free
    assert book.reads == 0


def test_governance_event_reopens_the_classification_via_the_dispatcher():
    book = FakeBook({4: "5Cust"})
    scope = wc._ChannelScope(book, ["5Cust"])
    assert scope.allows(4) and book.reads == 1
    d = BlockEventDispatcher()
    d.on(lambda e: e.event_id in wc._SCOPE_INVALIDATING_EVENTS, scope.invalidate, label="scope")
    book.custodians[4] = "5NewOwner"                     # the channel is transferred away...
    d.dispatch_block(50, [BlockEvent(module_id="Metarium", event_id="ChannelTransferred",
                                     attributes=[4, "5NewOwner"], block_number=50)])
    assert not scope.allows(4)                           # ...and the next check re-reads the chain
    assert book.reads == 2


def test_undecodable_governance_attrs_drop_the_whole_cache():
    book = FakeBook({4: "5Cust", 5: "5Cust"})
    scope = wc._ChannelScope(book, ["5Cust"])
    scope.allows(4), scope.allows(5)
    scope.invalidate(51, [BlockEvent(module_id="Metarium", event_id="ChannelTransferred",
                                     attributes=None, block_number=51)])
    assert scope._cache == {}                            # can't tell which — re-resolve all


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
