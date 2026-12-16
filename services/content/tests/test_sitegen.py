"""mnem.com sitegen — the catalog becomes a canvas site: a page per card (the four questions +
provocations), a section page per tier, idempotent regeneration, everything escaped."""
from content import appstore, appstore_catalog, canvas, sitegen
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass

    def list_arikuris(self, channel_id):
        return []


def _book(tmp_path):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()),
                    channel_id=12, book_uuid="MNEMCOM"), generate_key()


def test_generate_renders_every_card_and_section(tmp_path):
    book, key = _book(tmp_path)
    m = sitegen.generate_store_site(book, appstore_catalog.OFFICIAL_CATALOG, key=key, signer="s")
    slugs = [e["slug"] for e in m["nav"]]
    # the top nav is home, the five sections (skills/services/applications/widgets/platforms),
    # how-it-works; card pages exist + render but stay OUT of the nav (reachable from their section)
    assert slugs == ["home", "skills", "services", "applications", "widgets", "platforms",
                     "how-it-works"]

    # the index renders the HOME page (not the bare nav list) once populated
    index = canvas.render_index(book, key=key)
    assert "Your books. Your apps. Your chain." in index and "/pages/skl-1-kodi" in index

    kodi = canvas.render_page(book, "skl-1-kodi", key=key)
    for must in ("What", "For who", "How difficult", "How costly", "Provoke it",
                 "your timelines", "kodi.mnem.com"):
        assert must in kodi
    skills = canvas.render_page(book, "skills", key=key)
    assert "kodi" in skills and "publisher" in skills and "/pages/skl-1-kodi" in skills
    plats = canvas.render_page(book, "platforms", key=key)
    assert "thirai" in plats
    # widgets get their own section, faceted by DEVICE — the badge names where the widget runs
    widgets = canvas.render_page(book, "widgets", key=key)
    assert "timeline glance" in widgets and "[ios · macos]" in widgets
    how = canvas.render_page(book, "how-it-works", key=key)
    assert "The book is the truth" in how


def test_regeneration_is_idempotent_and_follows_the_registry(tmp_path):
    book, key = _book(tmp_path)
    sitegen.generate_store_site(book, appstore_catalog.OFFICIAL_CATALOG, key=key, signer="s")
    n1 = len(canvas.read_manifest(book, key=key)["nav"])
    root1 = book.root_kuri
    sitegen.generate_store_site(book, appstore_catalog.OFFICIAL_CATALOG, key=key, signer="s")
    assert len(canvas.read_manifest(book, key=key)["nav"]) == n1               # no duplicates
    # a registry change (a card goes live) flows through on regeneration
    cards = [dict(c, status="live") if c["app_id"] == "SKL-5" else c for c in appstore_catalog.OFFICIAL_CATALOG]
    sitegen.generate_store_site(book, cards, key=key, signer="s")
    assert "[live]" in canvas.render_page(book, "skills", key=key)
    assert root1 != book.root_kuri                                             # content moved, root moved


def test_footer_is_domain_driven_not_hardcoded(tmp_path):
    # a DIFFERENT archive's catalog must not inherit "mnem.com" — the footer follows the rendering domain
    book, key = _book(tmp_path)
    sitegen.generate_store_site(book, appstore_catalog.OFFICIAL_CATALOG, key=key, signer="s", domain="acme.example")
    m = canvas.read_manifest(book, key=key)
    assert m["footer"] == "acme.example — generated from the registry"
    assert "mnem.com" not in m["footer"]


def test_footer_neutral_when_no_domain(tmp_path):
    book, key = _book(tmp_path)
    sitegen.generate_store_site(book, appstore_catalog.OFFICIAL_CATALOG, key=key, signer="s")
    assert canvas.read_manifest(book, key=key)["footer"] == "generated from the registry"


def test_explicit_footer_still_wins(tmp_path):
    book, key = _book(tmp_path)
    sitegen.generate_store_site(book, appstore_catalog.OFFICIAL_CATALOG, key=key, signer="s",
                                domain="acme.example", footer="custom footer")
    assert canvas.read_manifest(book, key=key)["footer"] == "custom footer"


def test_card_html_is_escaped(tmp_path):
    evil = appstore.build_application("SKL-9", "evil", kind="skill", status="planned",
                                      tagline="<script>alert(1)</script>", what="w<b>",
                                      for_who="f", provocations=["<img src=x>"])
    html = sitegen.card_page_html(evil)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<img" not in html
