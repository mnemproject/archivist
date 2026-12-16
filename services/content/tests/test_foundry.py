"""The platform foundry — a propose-only project book whose backlog stays strictly apart from the
live catalog: seed drafts proposals + milestones, approve GRADUATES one into the catalog (and only
then does it surface on the generated site), reject supersedes it. Nothing the loop does reaches the
catalog on its own."""
import pytest

from content import appstore, appstore_catalog, canvas, foundry, project, sitegen
from content.archiver import Archiver
from content.crypto import generate_key
from content.navigate import NotInTree
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path, name, channel_id=11):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / name)), FakeMnembook()),
                    channel_id=channel_id, book_uuid=name), generate_key()


def test_seed_stands_up_a_perpetual_generative_project(tmp_path):
    book, key = _book(tmp_path, "foundry")
    ids = foundry.seed_foundry(book, key=key, signer="s")
    assert ids == [e["plat_id"] for e in foundry.PLAT_ROADMAP]

    state = project.get_project(book, key=key)
    assert state["in_project_mode"] is True
    assert state["mode"] == project.MODE_ACTIVE                 # forming → active on seed
    ns = state["north_star"]
    assert ns["disposition"] == "generative" and ns["kind"] == "perpetual"   # the ever-running agent
    assert len(state["milestones"]) == len(foundry.PLAT_ROADMAP)
    assert all(m["status"] == "pending" for m in state["milestones"])

    props = foundry.list_proposals(book, key=key)
    assert [p["plat_id"] for p in props] == [e["plat_id"] for e in foundry.PLAT_ROADMAP]
    assert all(p["status"] == "proposed" for p in props)       # everything queued, nothing approved


def test_seed_is_idempotent(tmp_path):
    book, key = _book(tmp_path, "foundry")
    foundry.seed_foundry(book, key=key, signer="s")
    n = len(foundry.list_proposals(book, key=key))
    foundry.seed_foundry(book, key=key, signer="s")            # re-seed replaces, never duplicates
    assert len(foundry.list_proposals(book, key=key)) == n
    assert len(project.get_project(book, key=key)["milestones"]) == len(foundry.PLAT_ROADMAP)


def test_propose_writes_only_the_backlog_never_the_catalog(tmp_path):
    foundry_book, fkey = _book(tmp_path, "foundry")
    catalog_book, ckey = _book(tmp_path, "catalog", channel_id=12)
    appstore_catalog.seed_official(catalog_book, key=ckey, signer="s")
    before = {c["app_id"] for c in appstore.list_apps(catalog_book, key=ckey)}

    foundry.propose_platform(foundry_book, foundry.build_platform_proposal(**foundry.PLAT_ROADMAP[1]),
                             key=fkey, signer="s")
    # the draft is in the foundry backlog...
    assert foundry.get_proposal(foundry_book, "PLAT-3", key=fkey)["status"] == "proposed"
    # ...and the catalog is completely untouched
    assert {c["app_id"] for c in appstore.list_apps(catalog_book, key=ckey)} == before
    with pytest.raises(NotInTree):
        appstore.get_app(catalog_book, "PLAT-3", key=ckey)


def test_approve_graduates_into_the_catalog_and_meets_the_milestone(tmp_path):
    foundry_book, fkey = _book(tmp_path, "foundry")
    catalog_book, ckey = _book(tmp_path, "catalog", channel_id=12)
    foundry.seed_foundry(foundry_book, key=fkey, signer="s")

    card = foundry.approve_proposal(foundry_book, "PLAT-3", catalog_book, key=fkey, signer="s",
                                    catalog_key=ckey)
    assert card["app_id"] == "PLAT-3" and card["kind"] == "platform" and card["status"] == "planned"

    # the catalog now holds it (a real, listed platform card)
    registered = appstore.get_app(catalog_book, "PLAT-3", key=ckey)
    assert registered["name"] == "podcasts" and registered["home"] == "podcasts.mnem.com"
    # the proposal is marked approved, and its milestone is met
    assert foundry.get_proposal(foundry_book, "PLAT-3", key=fkey)["status"] == "approved"
    met = [m for m in project.get_project(foundry_book, key=fkey)["milestones"] if m["status"] == "met"]
    assert len(met) == 1 and "PLAT-3" in met[0]["target"]


def test_approved_platform_surfaces_on_the_generated_site(tmp_path):
    # the pay-off: approve → register → the site renders the new PLAT page with ZERO page work
    foundry_book, fkey = _book(tmp_path, "foundry")
    catalog_book, ckey = _book(tmp_path, "catalog", channel_id=12)
    appstore_catalog.seed_official(catalog_book, key=ckey, signer="s")
    foundry.seed_foundry(foundry_book, key=fkey, signer="s")
    foundry.approve_proposal(foundry_book, "PLAT-3", catalog_book, key=fkey, signer="s",
                             catalog_key=ckey)

    site_book, skey = _book(tmp_path, "site", channel_id=13)
    sitegen.generate_store_site(site_book, appstore.list_apps(catalog_book, key=ckey),
                                key=skey, signer="s")
    plats = canvas.render_page(site_book, "platforms", key=skey)
    assert "podcasts" in plats and "thirai" in plats                    # the family grid grew
    page = canvas.render_page(site_book, "plat-3-podcasts", key=skey)
    assert "the feed" in page and "For who" in page


def test_reject_supersedes_and_leaves_the_catalog_clean(tmp_path):
    foundry_book, fkey = _book(tmp_path, "foundry")
    catalog_book, ckey = _book(tmp_path, "catalog", channel_id=12)
    foundry.seed_foundry(foundry_book, key=fkey, signer="s")

    p = foundry.reject_proposal(foundry_book, "PLAT-4", key=fkey, signer="s")
    assert p["status"] == "rejected"
    superseded = [m for m in project.get_project(foundry_book, key=fkey)["milestones"]
                  if m["status"] == "superseded"]
    assert len(superseded) == 1 and "PLAT-4" in superseded[0]["target"]
    with pytest.raises(NotInTree):
        appstore.get_app(catalog_book, "PLAT-4", key=ckey)              # nothing reached the catalog


def test_proposal_status_wall_at_build_and_file(tmp_path):
    with pytest.raises(ValueError):
        foundry.build_platform_proposal("PLAT-9", "x", media="video", distribution="x.mnem.com",
                                        tagline="t", what="w", for_who="f", status="maybe")
    book, key = _book(tmp_path, "foundry")
    good = foundry.build_platform_proposal("PLAT-9", "x", media="video", distribution="x.mnem.com",
                                           tagline="t", what="w", for_who="f")
    good["status"] = "totally-real"                                     # tampered after build
    with pytest.raises(ValueError):
        foundry.propose_platform(book, good, key=key, signer="s")
