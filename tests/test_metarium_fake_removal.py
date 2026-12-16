"""The chain double takes a node out of a channel's sets as the pallet does: only the channel's configurator may,
and only a node that is there."""
from __future__ import annotations

from _metarium_fake import MetariumFake


def _ext(fn, by, **params):
    return {"call": {"fn": fn, "params": params}, "by": by}


def test_ONLY_THE_CONFIGURATOR_TAKES_A_NODE_OUT_AND_ONLY_A_NODE_THAT_IS_IN():
    f = MetariumFake()
    f.submit_extrinsic(_ext("channel_added", "cust", configurator="cfg"))
    cid = f._cid
    f.submit_extrinsic(_ext("node_added_to_channel_actant_set", "cfg", channel_id=cid, actant_node="drive"))
    f.submit_extrinsic(_ext("node_added_to_channel_listener_set", "cfg", channel_id=cid, listener="drive"))
    r = f.submit_extrinsic(_ext("node_removed_from_channel_actant_set", "someone", channel_id=cid, actant_node="drive"))
    assert not r.is_success and "drive" in f.actants[cid]
    assert f.submit_extrinsic(_ext("node_removed_from_channel_actant_set", "cfg", channel_id=cid,
                                   actant_node="drive")).is_success
    assert f.submit_extrinsic(_ext("node_removed_from_channel_listener_set", "cfg", channel_id=cid,
                                   listener="drive")).is_success
    assert "drive" not in f.actants[cid] and "drive" not in f.listeners[cid]
    again = f.submit_extrinsic(_ext("node_removed_from_channel_actant_set", "cfg", channel_id=cid, actant_node="drive"))
    assert not again.is_success
