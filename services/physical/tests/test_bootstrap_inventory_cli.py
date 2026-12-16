"""C4 CLI: the declarative JSON spec → content-builder yObjs → filed in order. Exercises the pure path of
ops/bootstrap_inventory.py (build_assets + run) against a real PrincipalBook; the live-chain Stack wiring
(_build_stack_from_env) is out of this path by design."""
import importlib.util
import os

from _invkit import make_book

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_CLI = os.path.join(_REPO, "ops", "bootstrap_inventory.py")
_spec = importlib.util.spec_from_file_location("bootstrap_inventory_cli", _CLI)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

OP = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"

SPEC = {
    "principal": {"principal_id": "op", "principal_kind": "person", "signatures": {OP: "dead"},
                  "algo": "sr25519", "profile": {"full_name": "Operator", "role": "archivist"}},
    "address": {"address": OP, "key_class": "control", "name": "operator-key"},
    "locations": [{"id": "site-a", "place_kind": "site", "name": "site-a"}],
    "devices": [{"id": "host-1", "device_kind": "compute_host", "name": "host-1", "within": "site-a"}],
    "source_media": [{"id": "src-disk", "storage_kind": "harddisk", "serial_number": "SRC-1",
                      "within": "site-a"}],
    "services": [{"id": "validator", "service_kind": "validator", "name": "validator", "runs_on": "host-1"}],
    "credentials": [{"id": "gw-tls", "credential_kind": "tls_key", "name": "gw-tls",
                     "fingerprint": "sha256:dd"}],
    "inventory_disk": {"id": "inv-disk", "storage_kind": "harddisk", "serial_number": "INV-1",
                       "stores": "INV", "within": "site-a"},
}


def test_build_assets_maps_spec_to_yobjs():
    a = cli.build_assets(SPEC)
    assert a["principal"][1]["ytype"] == "/ytypes/principal/"
    assert a["principal"][1]["profile"]["role"] == "archivist"
    assert a["devices"][0] == ("host-1", a["devices"][0][1])
    assert a["source_media"][0][1]["storage_kind"] == "harddisk"
    assert a["inventory_disk"][0] == "inv-disk"


def test_run_files_the_whole_spec_in_order(tmp_path):
    inv = make_book(tmp_path / "c")
    summary = cli.run(inv, signer="op", spec=SPEC)
    assert summary["order"][-1] == "inv-disk"                       # inventory disk last
    assert summary["order"].index("src-disk") < summary["order"].index("op")  # source before identity
    assert summary["inventory_storage"]["fixity_anchor"].startswith("blake3://")
    assert inv.get_asset("src-disk")["serial_number"] == "SRC-1"    # round-trips through the sealed tree
