"""The panel's honest RPC-topology label (P4): a LOCAL node the operator runs vs a REMOTE hosted RPC they
only connect to (a joiner runs no node). Pure URL derivation — no chain read — and surfaced on the chain
panel via collect_status even when the RPC is unreachable."""
import importlib.util
import os

_OPS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops", "operator-status.py")
_spec = importlib.util.spec_from_file_location("operator_status", _OPS)
opstat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(opstat)


def test_local_rpc_is_labelled_a_node_you_run():
    for local in ("ws://127.0.0.1:9944", "ws://localhost:9944", "http://127.0.0.1:9933", "wss://[::1]:9944"):
        assert opstat._rpc_topology(local) == "local node (you run it)"


def test_remote_rpc_is_labelled_hosted_you_connect_to():
    for remote in ("wss://rpc.acme-archive.net", "https://gw.acme-archive.net:9944"):
        label = opstat._rpc_topology(remote)
        assert "hosted RPC" in label and "run none" in label


def test_collect_status_sets_the_topology_even_when_rpc_is_unreachable():
    # rpc_topology is URL-derived (computed before the probe), so a joiner pointed at a down/remote RPC still
    # gets the honest label rather than a misleading blank.
    s = opstat.collect_status(name="acme", mode="cloud", rpc_url="wss://rpc.acme-archive.net", inventory={})
    assert "hosted RPC" in s["chain"]["rpc_topology"]
    assert s["chain"]["rpc_up"] is False                         # unreachable in a unit test — still labelled
