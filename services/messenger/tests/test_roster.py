"""messenger.roster — the configurable membership policies + the build_roster parser."""
import pytest

from messenger import roster as r


def test_open_and_closed():
    assert r.OpenRoster().allows("5Anyone") is True
    assert r.OpenRoster().members() is None
    assert r.ClosedRoster().allows("5Anyone") is False
    assert r.ClosedRoster().members() == set()


def test_channel_actants_caches_and_refreshes():
    calls = {"n": 0}
    clock = {"t": 1000.0}

    def read_actants(cid):
        calls["n"] += 1
        return ["5A", "5B"] if calls["n"] == 1 else ["5A", "5B", "5C"]  # membership changes on 2nd fetch

    ro = r.ChannelActantsRoster(4, read_actants, ttl=30.0, now=lambda: clock["t"])
    assert ro.allows("5A") and ro.allows("5B") and not ro.allows("5C")
    assert calls["n"] == 1                              # cached within ttl
    ro.allows("5B")
    assert calls["n"] == 1
    clock["t"] += 31                                    # ttl expires → re-fetch
    assert ro.allows("5C")
    assert calls["n"] == 2
    ro.refresh()                                        # explicit refresh drops the cache
    ro.allows("5A")
    assert calls["n"] == 3


def test_channel_members_is_actants_union_listeners():
    ro = r.ChannelMembersRoster(4, lambda c: ["5A"], lambda c: ["5B"], ttl=0.0)
    assert ro.allows("5A") and ro.allows("5B") and not ro.allows("5C")
    assert ro.members() == {"5A", "5B"}


def test_chain_whitelist_per_address_memoized():
    seen = []

    def is_wl(addr):
        seen.append(addr)
        return addr == "5Good"

    ro = r.ChainWhitelistRoster(is_wl, ttl=30.0, now=lambda: 1000.0)
    assert ro.allows("5Good") and not ro.allows("5Bad")
    ro.allows("5Good"); ro.allows("5Bad")
    assert seen == ["5Good", "5Bad"]                    # each queried once, then memoized


def test_build_roster_parses_specs():
    ra, rl, wl = (lambda c: ["5A"]), (lambda c: ["5L"]), (lambda a: True)
    assert r.build_roster("open", read_actants=ra, read_listeners=rl, is_whitelisted=wl).name == "open"
    assert r.build_roster("closed", read_actants=ra, read_listeners=rl, is_whitelisted=wl).name == "closed"
    assert r.build_roster("", read_actants=ra, read_listeners=rl, is_whitelisted=wl).name == "closed"
    assert r.build_roster("chain_whitelist", read_actants=ra, read_listeners=rl,
                          is_whitelisted=wl).name == "chain_whitelist"
    ca = r.build_roster("channel_actants:4", read_actants=ra, read_listeners=rl, is_whitelisted=wl)
    assert ca.name == "channel_actants" and ca.channel_id == 4
    cm = r.build_roster("channel_members:9", read_actants=ra, read_listeners=rl, is_whitelisted=wl)
    assert cm.name == "channel_members" and cm.channel_id == 9
    with pytest.raises(ValueError):
        r.build_roster("bogus", read_actants=ra, read_listeners=rl, is_whitelisted=wl)
