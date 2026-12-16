"""LIVE (A8.3): a two-node local chain hands validation from node 1 to node 2, and keeps finalizing after
node 1 stops.

Runs only with ARANN_NODE_BIN (a metarium-node binary) AND ARANN_LIVE_SLOW=1: the runtime's sessions are
100 blocks (about 10 minutes at 6 s), and a validator-set change is active one session after the session
it was handed to, so the whole handover takes up to an hour. Throwaway words, a tempdir, 127.0.0.1 only.
"""
import os
import subprocess
from pathlib import Path

import pytest

from arann import chain, handover, joinnode, keys

from test_live_join import BIN, _common, _start, _wait  # noqa: E402 — the same helpers (tests is not a package)

pytestmark = pytest.mark.skipif(not (BIN and Path(BIN).is_file() and os.environ.get("ARANN_LIVE_SLOW") == "1"),
                                reason="set ARANN_NODE_BIN and ARANN_LIVE_SLOW=1 to run the live handover")


def test_node_two_takes_over_and_node_one_can_stop(tmp_path):
    from substrateinterface import Keypair
    phrase = Keypair.generate_mnemonic()
    a_root = tmp_path / "a" / "chain"
    paths = chain.init(node=Path(BIN), root=a_root, deployment="livea", seeds=keys.validator_seeds(phrase),
                       keys=keys.derive(phrase))
    a_rpc, b_rpc = "http://127.0.0.1:29944", "http://127.0.0.1:29945"
    procs = {}
    try:
        procs["a"] = _start(_common(a_root, paths.raw, "a", 29944, 40333) + ["--validator", "--force-authoring"],
                            tmp_path / "a.log")
        _wait(lambda: chain.info(a_rpc).finalized >= 3, 120, "node 1 to finalize")
        info = chain.info(a_rpc)
        b_root = tmp_path / "b" / "chain"
        joinnode.prepare(node_bin=Path(BIN), root=b_root, spec_bytes=paths.raw.read_bytes(), genesis=info.genesis,
                         sudo=info.sudo)
        joinnode.set_bootnodes(b_root, [joinnode.peer_address("/ip4/127.0.0.1/tcp/40333", a_rpc, chain.rpc)])
        ops = handover.SubstrateChain("ws://127.0.0.1:29944")
        joinnode.write_keystore(b_root, phrase=phrase, node=2, validators=ops.validators())
        argv = joinnode.node_args(_common(b_root, b_root / "spec.raw.json", "b", 29945, 40334)
                                  + ["--validator", "--force-authoring"], b_root)
        procs["b"] = _start(argv, tmp_path / "b.log")
        _wait(lambda: _synced(b_rpc, a_rpc), 180, "node 2 to sync")

        ready = handover.new_node_ready(rpc_url=b_rpc, rpc=chain.rpc, chain_root=b_root, node=2)
        ev = handover.add_validator(ops, phrase=phrase, node=2, ask=lambda t: True, ready=ready)
        since = ops.best()
        handover.wait_for(lambda: handover.authoring(ops, ev, since_block=since), timeout=3600, every=10)

        old = keys.derive(phrase)
        old_keys = {"aura": old.aura_public, "grandpa": old.grandpa_public}

        def gone(acct):
            seen = {}
            handover.wait_for(lambda: handover.removed(ops, acct, old_keys, seen=seen), timeout=3600, every=10)
        handover.remove_validators(ops, phrase=phrase, keep=[ev["account"]], ask=lambda t: True, wait=gone)

        procs.pop("a").terminate()
        ops_b = handover.SubstrateChain("ws://127.0.0.1:29945")
        before = ops_b.finalized()
        _wait(lambda: ops_b.finalized() >= before + 3, 180, "node 2 to finalize alone")
        assert ops_b.validators() == [ev["account"]]
    finally:
        for p in procs.values():
            p.terminate()
        for p in procs.values():
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()


def _synced(b_rpc, a_rpc):
    try:
        return joinnode.sync_check(b_rpc, a_rpc, chain.rpc)
    except joinnode.NotSynced:
        return None
