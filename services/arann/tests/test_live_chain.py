"""LIVE (A2): the local chain made from the person's keys produces and finalizes blocks.

Runs only when a chain answers at MNEM_RPC (`arann up` + `eval "$(arann env …)"`). With ARANN_CHAIN_PUBLIC
pointing at the deployment's chain/keys.public.json, it also checks that sudo is the person's key.
"""
import json
import os
import time

import pytest

from arann import chain, keys

RPC = os.environ.get("MNEM_RPC", "").replace("ws://", "http://").replace("wss://", "https://")


def _answers():
    # only ever a chain on THIS machine: never run these against a remote testnet someone exported
    if not RPC.startswith(("http://127.0.0.1:", "http://localhost:")):
        return False
    try:
        chain.rpc(RPC, "system_health", timeout=2)
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _answers(), reason="no chain answering at MNEM_RPC — run `arann up`")


def test_blocks_are_produced_and_finalized():
    first = chain.info(RPC)
    deadline = time.monotonic() + 40
    now = first
    while time.monotonic() < deadline and not (now.best >= first.best + 2 and now.finalized > first.finalized):
        time.sleep(2)
        now = chain.info(RPC)
    assert now.best >= first.best + 2, f"no new blocks: {first.best} -> {now.best}"
    assert now.finalized > first.finalized, f"finality stalled: {first.finalized} -> {now.finalized}"
    assert now.genesis == first.genesis


def test_sudo_is_the_persons_key_not_a_dev_account():
    got = chain.info(RPC)
    assert got.sudo and got.sudo not in keys.dev_accounts()
    public = os.environ.get("ARANN_CHAIN_PUBLIC")
    if public:
        rec = json.loads(open(public).read())
        assert got.sudo == rec["sudo"] and got.name == rec["name"]


def test_the_node_has_no_peers():
    assert chain.info(RPC).peers == 0


def test_unsafe_rpc_methods_are_refused():
    with pytest.raises(chain.ChainError):
        chain.rpc(RPC, "author_rotateKeys")
