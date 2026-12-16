"""Phase 6 (6a): sensitivity tiering — an operator's inventory split across two channels by sensitivity
(identity-and-inventory §7). A PUBLIC channel carries identity (principals / addresses / services) — the
one registered in `PrincipalChannelOf` so anyone can `find_principal` — and a PRIVATE channel carries
location/infra (devices / locations / storage / credentials) behind a restricted read-ACL. Routing is by
the asset's folder tier; a single-channel operator (N=1, no second channel) is just the degenerate case
where one book serves both tiers."""
import pytest

from _invkit import make_book
from content.location import build_location
from content.principal import build_principal
from content.storage import build_storage
from physical.tiers import PRIVATE, PUBLIC, FOLDER_TIER, tier_for_folder, tier_for_yobj
from physical.tiered import TieredInventory

ROOT = "blake3://" + "ee" * 32


def test_every_folder_has_a_tier_and_identity_is_public_location_is_private():
    from physical.inventory import FOLDERS
    assert set(FOLDER_TIER) == set(FOLDERS)                       # the policy covers all seven folders
    assert tier_for_folder("principals") == PUBLIC and tier_for_folder("addresses") == PUBLIC
    assert tier_for_folder("services") == PUBLIC
    assert tier_for_folder("locations") == PRIVATE and tier_for_folder("storage") == PRIVATE
    assert tier_for_folder("credentials") == PRIVATE and tier_for_folder("devices") == PRIVATE


def test_tier_for_yobj_routes_by_function():
    assert tier_for_yobj(build_principal("p1", "person", {})) == PUBLIC
    assert tier_for_yobj(build_location("rack", label="rack 73")) == PRIVATE
    assert tier_for_yobj(build_storage("harddisk", fixity_anchor=ROOT, serial_number="WD-1")) == PRIVATE


def test_router_files_identity_public_and_location_private(tmp_path):
    pub = make_book(tmp_path / "pub", channel_id=10, book_uuid="PUB")
    priv = make_book(tmp_path / "priv", channel_id=11, book_uuid="PRIV")
    inv = TieredInventory(public=pub, private=priv)
    assert inv.inventory_channel == 10                            # the PUBLIC identity channel is the map entry

    p = build_principal("op", "person", {})
    loc = build_location("rack", label="rack 73")
    pid, lid = p["principal_id"], loc["uuid"]
    inv.put_asset(pid, p, signer="op")
    inv.put_asset(lid, loc, signer="op")

    # the principal landed in PUBLIC only; the location in PRIVATE only — the read-ACL split holds
    assert pub.get_asset(pid)["ytype"] == "/ytypes/principal/"
    assert priv.get_asset(lid)["ytype"] == "/ytypes/location/"
    with pytest.raises(KeyError):
        pub.get_asset(lid)                                        # a location is NOT on the public channel
    with pytest.raises(KeyError):
        priv.get_asset(pid)                                       # identity is NOT on the private channel
    # the tiered surface resolves either, regardless of tier
    assert inv.get_asset(pid)["principal_id"] == pid
    assert inv.get_asset(lid)["uuid"] == lid


def test_single_channel_operator_is_the_degenerate_case(tmp_path):
    # no private channel => one book serves both tiers (the N=1 / no-tiering default)
    only = make_book(tmp_path / "only", channel_id=5, book_uuid="ONLY")
    inv = TieredInventory(public=only)
    p = build_principal("op", "person", {})
    loc = build_location("rack", label="rack 73")
    inv.put_asset(p["principal_id"], p, signer="op")
    inv.put_asset(loc["uuid"], loc, signer="op")
    assert only.get_asset(p["principal_id"]) and only.get_asset(loc["uuid"])   # both in the single channel
    assert inv.book_for_tier(PRIVATE) is inv.book_for_tier(PUBLIC) is only
