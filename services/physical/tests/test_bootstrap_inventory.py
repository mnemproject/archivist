"""C4: the reusable inventory-book bootstrap. Encodes the dependency-correct filing ORDER once so each run
stops hand-rolling it: locations → devices → source media (registered as real records BEFORE ingest, C8) →
principal/address/services/credentials → the inventory's OWN storage record LAST, anchored to the live book
root (C9 pattern — never `blake3://pending`)."""
from content.address import build_address
from content.credential import build_credential
from content.device import build_device
from content.location import build_location
from content.principal import build_principal
from content.service import build_service
from content.storage import build_storage

from physical.bootstrap import bootstrap_inventory

from _invkit import make_book

OP = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"


def _inputs():
    return dict(
        principal=("op-principal", build_principal("op-principal", "person", {OP: "dead"}, algo="sr25519",
                                                   profile={"full_name": "Operator", "role": "archivist"})),
        address=(OP, build_address(OP, key_class="control", name="operator-key")),
        locations=[("site-a", build_location("site", name="site-a", label="Site A"))],
        devices=[("host-1", build_device("compute_host", name="host-1", within="site-a", hostname="host-1"))],
        source_media=[("src-disk", build_storage("harddisk", serial_number="SRC-1", name="src-disk",
                                                 within="site-a"))],
        services=[("validator", build_service("validator", name="validator", runs_on="host-1"))],
        credentials=[("gateway-tls", build_credential("tls_key", name="gateway-tls", fingerprint="sha256:dd"))],
        inventory_disk=("inv-disk", {"storage_kind": "harddisk", "serial_number": "INV-1", "name": "inv-disk",
                                     "stores": "INV", "within": "site-a"}),
    )


def test_files_in_dependency_correct_order(tmp_path):
    inv = make_book(tmp_path / "c")
    r = bootstrap_inventory(inv, signer="op", **_inputs())
    o = r["order"]
    # places before the things that sit within them; source media before identity; inventory disk dead last
    assert o.index("site-a") < o.index("host-1") < o.index("src-disk")
    assert o.index("src-disk") < o.index("op-principal")
    assert o[-1] == "inv-disk"


def test_source_media_are_real_records_with_resolvable_paths(tmp_path):
    """C8: the source disk is filed as a `storage/` record and its permalink is returned — what an ingest
    passes as `source_medium=` so a media leaf's `axiom:derivedFrom` edge resolves to a record."""
    inv = make_book(tmp_path / "c")
    r = bootstrap_inventory(inv, signer="op", **_inputs())
    assert r["source_media"] == [("src-disk", inv.permalink("src-disk"))]
    assert inv.get_asset("src-disk")["storage_kind"] == "harddisk"   # a real, retrievable record


def test_inventory_disk_is_anchored_to_the_real_book_root(tmp_path):
    """C9 pattern: the inventory's own storage record is filed LAST with fixity_anchor = the live root —
    a real blake3 root, never the `blake3://pending` chicken-and-egg the studio-vault run hit."""
    inv = make_book(tmp_path / "c")
    r = bootstrap_inventory(inv, signer="op", **_inputs())
    anchor = r["inventory_storage"]["fixity_anchor"]
    assert anchor.startswith("blake3://")
    assert inv.get_asset("inv-disk")["fixity_anchor"] == anchor


def test_all_seven_folders_are_accounted(tmp_path):
    inv = make_book(tmp_path / "c")
    r = bootstrap_inventory(inv, signer="op", **_inputs())
    # principal, address, location, device, 2 storage (source + inventory disk), service, credential
    for aid in ("op-principal", OP, "site-a", "host-1", "src-disk", "validator", "gateway-tls", "inv-disk"):
        assert aid in r["filed"]
        assert inv.get_asset(aid)["uuid"]                # each round-trips through the sealed tree
