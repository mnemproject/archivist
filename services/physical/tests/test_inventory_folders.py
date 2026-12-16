"""Phase 3b — the seven folders with hash-sharding.

Every entry lives under a sharded lookup path `<folder>/<aa>/<bb>/<id>.yobj`. The folder is decided by
the yObj's function (its ytype); the shard is by the asset id for the UUID-keyed folders
(principals/devices/services/locations/storage) and by **blake3(address)[:2]/[2:4]** for the
address-keyed folders (addresses/credentials) — never the raw ss58 (every address shares the network
prefix, so raw-prefix sharding is degenerate).
"""
import blake3
import pytest

from physical.inventory import folder_for, shard_path

from content.factory import make_yobj

from _invkit import make_book, sqlite_repo


def _blake3_hex(s: str) -> str:
    return blake3.blake3(s.encode()).hexdigest()


# ---- folder routing (function → folder) --------------------------------------------------------

@pytest.mark.parametrize("ytype,folder", [
    ("/ytypes/principal/", "principals"),
    ("/ytypes/address/", "addresses"),
    ("/ytypes/device/", "devices"),
    ("/ytypes/hardware_wallet/", "devices"),
    ("/ytypes/machine/", "devices"),
    ("/ytypes/service/", "services"),
    ("/ytypes/location/", "locations"),
    ("/ytypes/storage/", "storage"),
    ("/ytypes/harddisk/", "storage"),
    ("/ytypes/credential/", "credentials"),
])
def test_folder_for_routes_by_ytype(ytype, folder):
    assert folder_for({"ytype": ytype}) == folder


def test_folder_for_unmappable_ytype_raises():
    with pytest.raises(ValueError):
        folder_for({"ytype": "/ytypes/painting/"})   # a subject, not infrastructure
    with pytest.raises(ValueError):
        folder_for({})                                 # no ytype


# ---- sharding ----------------------------------------------------------------------------------

def test_uuid_folders_shard_by_uuid():
    p = shard_path("devices", "abcd1234-uuid", addr_keyed=False)
    assert p == "/devices/ab/cd/abcd1234-uuid.yobj"


def test_address_folders_shard_by_blake3_of_address():
    addr = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"   # an ss58
    h = _blake3_hex(addr)
    p = shard_path("addresses", addr, addr_keyed=True)
    assert p == f"/addresses/{h[:2]}/{h[2:4]}/{h}.yobj"
    # NOT sharded by the raw ss58 prefix (would be degenerate — every address starts with the net prefix)
    assert not p.startswith(f"/addresses/{addr[:2]}/")


# ---- end-to-end: each of the seven folders round-trips -----------------------------------------

def test_each_folder_round_trips(tmp_path):
    b = make_book(tmp_path / "c")
    cases = {
        "p-1": make_yobj("principal", principal_id="p-1", principal_kind="person", signatures={}),
        "dev-1": make_yobj("device", device_kind="compute_host", name="node"),
        "svc-1": make_yobj("service", service_kind="validator", name="validator"),
        "loc-1": make_yobj("location", place_kind="rack", name="rack-A"),
        "stg-1": make_yobj("storage", storage_kind="cloud_object_store", name="bucket"),
        "5Grwva...addr": make_yobj("address", address="5Grwva...addr"),
        "node_key_seed": make_yobj("credential", credential_kind="node_key", name="node-key-seed"),
    }
    for key, yobj in cases.items():
        b.put_asset(key, yobj, signer="c")
    for key, yobj in cases.items():
        assert b.get_asset(key) == yobj


def test_address_keyed_get_survives_restart(tmp_path):
    content_dir, db = tmp_path / "content", tmp_path / "index.db"
    addr = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    cred_name = "grandpa-key-1"
    b = make_book(content_dir, repository=sqlite_repo(db))
    b.put_asset(addr, make_yobj("address", address=addr), signer="c")
    b.put_asset(cred_name, make_yobj("credential", credential_kind="grandpa_key", name=cred_name), signer="c")

    b2 = make_book(content_dir, repository=sqlite_repo(db))
    b2.resume()
    assert b2.get_asset(addr)["address"] == addr            # blake3-keyed lookup rebuilt from the tree
    assert b2.get_asset(cred_name)["credential_kind"] == "grandpa_key"


def test_assets_land_in_their_folder_subtree(tmp_path):
    """The tree really has the seven-folder shape — list `/` shows the folders, not flat assets."""
    b = make_book(tmp_path / "c")
    b.put_asset("dev-1", make_yobj("device", device_kind="compute_host", name="n"), signer="c")
    b.put_asset("stg-1", make_yobj("storage", storage_kind="cloud_object_store", name="b"), signer="c")
    top = {c.label.strip("/").split("/")[0] for c in b.list("/")}
    assert {"devices", "storage"} <= top


def test_read_principal_walks_principals_folder(tmp_path):
    from content.principal import build_principal
    b = make_book(tmp_path / "c", channel_id=3)
    principal = build_principal("p-1", "person", {"a": "S"})
    b.put_asset("p-1", principal, signer="c")
    b.put_asset("dev-1", make_yobj("device", device_kind="compute_host", name="n"), signer="c")
    assert b.read_principal(3) == principal
