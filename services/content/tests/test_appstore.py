"""P0 — the application registry: product cards as validated yObjs in a registry book; the
official catalog seeds + round-trips; closed vocabularies enforced at build AND register time."""
import pytest

from content import appstore, appstore_catalog
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()),
                    channel_id=9, book_uuid="STORE"), generate_key()


def test_build_application_enforces_closed_vocabularies():
    with pytest.raises(ValueError):
        appstore.build_application("SKL-9", "x", kind="gadget", tagline="t", what="w",
                                   for_who="f", status="live")           # unknown kind
    with pytest.raises(ValueError):
        appstore.build_application("SKL-9", "x", kind="skill", tagline="t", what="w",
                                   for_who="f", status="soon")           # unknown status
    with pytest.raises(ValueError):                                       # unknown DEVICE (the new wall)
        appstore.build_application("WGT-9", "x", kind="widget", tagline="t", what="w",
                                   for_who="f", status="planned", platforms=["nintendo"])
    # widget is a first-class kind now, and the device vocab admits the real devices
    card = appstore.build_application("WGT-9", "x", kind="widget", tagline="t", what="w",
                                      for_who="f", status="planned", platforms=["ios", "web"])
    assert card["ytype"] == appstore.APPLICATION_YTYPE and card["uuid"]
    assert card["kind"] == "widget" and card["platforms"] == ["ios", "web"]


def test_official_catalog_is_complete_and_carries_the_four_questions():
    ids = [c["app_id"] for c in appstore_catalog.OFFICIAL_CATALOG]
    assert ids == ["SKL-1", "SKL-2", "SKL-3", "SKL-4", "SKL-5", "SKL-6",
                   "SRV-1", "SRV-2", "SRV-3", "SRV-4", "SRV-5", "SRV-6", "APP-1", "APP-2",
                   "WGT-1", "PLAT-1", "PLAT-2"]
    for c in appstore_catalog.OFFICIAL_CATALOG:      # the standard display method: every card answers all four
        assert c["what"] and c["for_who"] and c["tagline"] and c["official"] is True
        assert c["difficulty"]["setup"] and c["cost"]["model"]             # difficult + costly, honestly
    assert all(c.get("provocations") for c in appstore_catalog.OFFICIAL_CATALOG)   # every page can provoke
    by_id = {c["app_id"]: c for c in appstore_catalog.OFFICIAL_CATALOG}
    assert by_id["SKL-1"]["name"] == "kodi" and by_id["SKL-1"]["kind"] == "skill"   # v2: the store sells SKILLS
    assert by_id["SKL-4"]["name"] == "kilai" and "member" in by_id["SKL-4"]["what"]
    assert by_id["SRV-1"]["kind"] == "service" and by_id["APP-1"]["name"] == "mnem.com"
    assert by_id["PLAT-1"]["name"] == "thirai" and by_id["PLAT-1"]["kind"] == "platform"
    assert by_id["WGT-1"]["kind"] == "widget" and by_id["WGT-1"]["platforms"] == ["ios", "macos"]
    assert by_id["SRV-5"]["name"] == "platform-foundry" and by_id["SRV-5"]["kind"] == "service"


def test_seed_register_list_get_round_trip(tmp_path):
    book, key = _book(tmp_path)
    ids = appstore_catalog.seed_official(book, key=key, signer="s")
    assert ids == [c["app_id"] for c in appstore_catalog.OFFICIAL_CATALOG]
    cards = appstore.list_apps(book, key=key)
    # taxonomy order: skills (the store) first, then services, applications, platforms
    assert [c["app_id"] for c in cards][:7] == ["SKL-1", "SKL-2", "SKL-3", "SKL-4", "SKL-5", "SKL-6", "SRV-1"]
    kodi = appstore.get_app(book, "SKL-1", key=key)
    assert kodi["name"] == "kodi" and kodi["filers"] == ["timeline"]

    # re-registering an id REPLACES its card (upgrade path), never duplicates
    v2 = appstore.build_application("SKL-1", "kodi", kind="skill", status="live",
                                    tagline="now live", what="w", for_who="f", official=True)
    appstore.register_app(book, v2, key=key, signer="s")
    cards = appstore.list_apps(book, key=key)
    assert len(cards) == len(appstore_catalog.OFFICIAL_CATALOG)
    assert appstore.get_app(book, "SKL-1", key=key)["status"] == "live"


def test_register_rejects_a_tampered_card(tmp_path):
    book, key = _book(tmp_path)
    card = appstore.build_application("SKL-8", "rogue", kind="skill", tagline="t",
                                      what="w", for_who="f", status="planned")
    card["status"] = "totally-real"          # tampered after build — the register-time wall catches it
    with pytest.raises(ValueError):
        appstore.register_app(book, card, key=key, signer="s")
    card2 = dict(card, status="planned")
    del card2["what"]                         # schema gate: required field missing
    from content.schema import YObjValidationError
    with pytest.raises(YObjValidationError):
        appstore.register_app(book, card2, key=key, signer="s")


# ---- the LISTING (the store card, split; docs/naming-and-taxonomy.md §3/§7) --------------------------

def test_build_listing_shape_and_closed_vocabularies():
    ls = appstore.build_listing("SKL-1", "kodi", mode="install", tagline="t", what="w", for_who="f",
                                status="beta", referent={"kind": "release", "ref": "kuri:abc"},
                                publisher="5Op", product_ref="SKL-1", terms={"license": "MIT"},
                                venues=["app-store"], platforms=["ios"])
    assert ls["ytype"] == appstore.LISTING_YTYPE and ls["listing_id"] == "SKL-1"
    assert ls["mode"] == "install" and ls["referent"]["kind"] == "release"
    assert ls["product_ref"] == "SKL-1" and ls["terms"] == {"license": "MIT"} and ls["venues"] == ["app-store"]
    # the offer's uuid is deterministic on listing_id and DISTINCT from the legacy card's uuid
    legacy = appstore.build_application("SKL-1", "kodi", kind="skill", tagline="t", what="w",
                                        for_who="f", status="beta")
    assert ls["uuid"] != legacy["uuid"]


def test_build_listing_rejects_bad_mode_referent_and_venues():
    with pytest.raises(ValueError, match="mode"):
        appstore.build_listing("X-1", "x", mode="sell", tagline="t", what="w", for_who="f", status="live")
    with pytest.raises(ValueError, match="referent.kind"):
        appstore.build_listing("X-1", "x", mode="acquire", tagline="t", what="w", for_who="f",
                               status="live", referent={"kind": "sculpture"})
    with pytest.raises(ValueError, match="venues"):
        appstore.build_listing("X-1", "x", mode="fork", tagline="t", what="w", for_who="f",
                               status="live", venues=[{"not": "a string"}])


def test_listing_register_list_get_round_trip_and_wall(tmp_path):
    book, key = _book(tmp_path)
    ls = appstore.build_listing("PLAT-2", "loops", mode="deploy", tagline="live streaming", what="w",
                                for_who="f", status="alpha", venues=["mnemstream"], official=True)
    appstore.register_listing(book, ls, key=key, signer="s")
    (got,) = appstore.list_listings(book, key=key)
    assert got["listing_id"] == "PLAT-2" and got["mode"] == "deploy" and got["venues"] == ["mnemstream"]
    assert appstore.get_listing(book, "PLAT-2", key=key)["mode"] == "deploy"
    # tamper the mode after build — the register-time wall catches it
    ls["mode"] = "totally-real"
    with pytest.raises(ValueError):
        appstore.register_listing(book, ls, key=key, signer="s")


def test_listing_and_legacy_card_coexist_in_one_book(tmp_path):
    # the double-claim is resolved: /listings/ and /apps/ are distinct folders + distinct ytypes, so a
    # listing and a legacy card for the same id live side by side without collision.
    book, key = _book(tmp_path)
    appstore.register_app(book, appstore.build_application("SKL-1", "kodi", kind="skill", tagline="t",
                          what="w", for_who="f", status="beta"), key=key, signer="s")
    appstore.register_listing(book, appstore.build_listing("SKL-1", "kodi", mode="install", tagline="t",
                              what="w", for_who="f", status="beta"), key=key, signer="s")
    assert appstore.get_app(book, "SKL-1", key=key)["ytype"] == appstore.APPLICATION_YTYPE
    assert appstore.get_listing(book, "SKL-1", key=key)["ytype"] == appstore.LISTING_YTYPE
