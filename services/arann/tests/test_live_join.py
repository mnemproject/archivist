"""LIVE (A8.2): a second node joins a running chain on this machine and syncs to it.

Runs only when ARANN_NODE_BIN names a metarium-node binary (until releases exist, a local build:
`cargo build --release -p solochain-template-node` in a MetariumProject/Metarium checkout). It makes a
throwaway chain from fresh words in a tempdir (node 1, validator), starts it on ports 29944 / 40333, then
prepares node 2 from the SAME raw spec bytes with node 1 as its bootnode, starts it on 29945 / 40334 as a
non-validator, and waits for `joinnode.sync_check` to pass. Both nodes listen on 127.0.0.1 only.
"""
import os
import subprocess
import time
from pathlib import Path

import pytest

from arann import chain, joinnode, keys

BIN = os.environ.get("ARANN_NODE_BIN", "")
pytestmark = pytest.mark.skipif(not (BIN and Path(BIN).is_file()),
                                reason="set ARANN_NODE_BIN to a metarium-node binary to run the live join")


def _start(argv, log: Path) -> subprocess.Popen:
    return subprocess.Popen(argv, stdout=open(log, "wb"), stderr=subprocess.STDOUT)


def _common(base: Path, spec: Path, name: str, rpc: int, p2p: int) -> list[str]:
    return [BIN, "--chain", str(spec), "--base-path", str(base), "--name", name, "--rpc-port", str(rpc),
            "--listen-addr", f"/ip4/127.0.0.1/tcp/{p2p}", "--no-mdns", "--no-prometheus", "--no-telemetry",
            "--state-pruning", "archive", "--blocks-pruning", "archive", "--rpc-methods", "safe"]


def _wait(fn, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            got = fn()
            if got:
                return got
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(2)
    pytest.fail(f"timed out waiting for {what} ({last})")


def test_a_second_node_joins_and_syncs(tmp_path):
    from substrateinterface import Keypair
    phrase = Keypair.generate_mnemonic()
    a_root = tmp_path / "a" / "chain"
    paths = chain.init(node=Path(BIN), root=a_root, deployment="livea", seeds=keys.validator_seeds(phrase),
                       keys=keys.derive(phrase))
    procs = []
    try:
        procs.append(_start(_common(a_root, paths.raw, "a", 29944, 40333) + ["--validator", "--force-authoring"],
                            tmp_path / "a.log"))
        a_rpc = "http://127.0.0.1:29944"
        _wait(lambda: chain.info(a_rpc).finalized >= 3, 120, "node 1 to finalize block 3")
        info = chain.info(a_rpc)
        peer = joinnode.peer_address("/ip4/127.0.0.1/tcp/40333", a_rpc, chain.rpc)

        b_root = tmp_path / "b" / "chain"
        joinnode.prepare(node_bin=Path(BIN), root=b_root, spec_bytes=paths.raw.read_bytes(), genesis=info.genesis,
                         sudo=info.sudo)
        joinnode.set_bootnodes(b_root, [peer])
        argv = joinnode.node_args(_common(b_root, b_root / "spec.raw.json", "b", 29945, 40334)
                                  + ["--validator", "--force-authoring"], b_root)
        assert "--validator" not in argv and "--force-authoring" not in argv
        procs.append(_start(argv, tmp_path / "b.log"))
        b_rpc = "http://127.0.0.1:29945"
        ev = _wait(lambda: _synced(b_rpc, a_rpc), 180, "node 2 to sync")
        assert ev["genesis"] == info.genesis and ev["height"] >= 3
        assert chain.info(b_rpc).peers >= 1
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()


def _synced(b_rpc: str, a_rpc: str):
    try:
        return joinnode.sync_check(b_rpc, a_rpc, chain.rpc)
    except joinnode.NotSynced:
        return None
