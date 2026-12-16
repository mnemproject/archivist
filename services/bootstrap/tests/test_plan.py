"""Slice C6 (step 1): clean-slate bootstrap config (local/cloud) + inventory-first preflight."""
import pytest

from bootstrap.plan import (
    BOOTSTRAP_STEPS, CLOUD_CHAIN, LOCAL_CHAIN,
    default_config, is_ready, missing, preflight,
)


class FakeProbes:
    def __init__(self, chain=False, storage=False, serving=False, inventory=False):
        self._c, self._s, self._sv, self._i = chain, storage, serving, inventory

    def chain_reachable(self): return self._c
    def storage_present(self): return self._s
    def serving_up(self): return self._sv
    def inventory_exists(self): return self._i


def test_local_defaults():
    c = default_config("local")
    assert c.mode == "local" and c.chain_url == LOCAL_CHAIN
    assert c.storage_dir and c.cloud_store_ref is None
    assert c.inventory_channel_id is None  # not created yet


def test_cloud_defaults():
    c = default_config("cloud")
    assert c.mode == "cloud" and c.chain_url == CLOUD_CHAIN
    assert c.cloud_store_ref and c.storage_dir is None


def test_overrides_apply():
    c = default_config("local", chain_url="ws://node:9944", inventory_channel_id=7)
    assert c.chain_url == "ws://node:9944" and c.inventory_channel_id == 7


def test_unknown_override_rejected():
    with pytest.raises(ValueError):
        default_config("local", nope=1)


def test_bad_mode_rejected():
    with pytest.raises(ValueError):
        default_config("hybrid")


def test_preflight_clean_slate_all_missing():
    st = preflight(default_config("local"), FakeProbes())
    assert [s.name for s in st] == list(BOOTSTRAP_STEPS)  # dependency order preserved
    assert missing(st) == list(BOOTSTRAP_STEPS)
    assert not is_ready(st)


def test_preflight_partial():
    st = preflight(default_config("local"), FakeProbes(chain=True, storage=True))
    assert missing(st) == ["serving", "inventory_mnembook"]


def test_preflight_all_ready():
    st = preflight(default_config("cloud", inventory_channel_id=3),
                   FakeProbes(chain=True, storage=True, serving=True, inventory=True))
    assert is_ready(st) and missing(st) == []


def test_preflight_detail_references_config():
    st = {s.name: s for s in preflight(default_config("local", storage_dir="/data/store"), FakeProbes())}
    assert st["chain"].detail == LOCAL_CHAIN
    assert st["storage"].detail == "/data/store"
    assert "inventory" in st["inventory_mnembook"].detail
