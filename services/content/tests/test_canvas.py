"""Canvas core — a site lives in a book: manifest + pages + nav bookkeeping + deterministic render."""
import pytest

from content import canvas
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
                    channel_id=11, book_uuid="SITE"), generate_key()


def test_start_site_and_pages_maintain_the_nav(tmp_path):
    book, key = _book(tmp_path)
    m = canvas.start_site(book, title="Studio Notes", footer="© studio", key=key, signer="s")
    assert m["title"] == "Studio Notes" and m["nav"] == []
    with pytest.raises(ValueError):
        canvas.start_site(book, title="again", key=key, signer="s")   # one site per book

    canvas.put_page(book, "about", "<p>who we are</p>", key=key, signer="s")
    canvas.put_page(book, "work", "<p>the work</p>", title="Our Work", key=key, signer="s")
    canvas.put_page(book, "hello", "<p>hi</p>", position=0, key=key, signer="s")
    nav = canvas.read_manifest(book, key=key)["nav"]
    assert [e["slug"] for e in nav] == ["hello", "about", "work"]     # insert + append order
    canvas.put_page(book, "about", "<p>who we REALLY are</p>", key=key, signer="s")
    nav2 = canvas.read_manifest(book, key=key)["nav"]
    assert [e["slug"] for e in nav2] == ["hello", "about", "work"]    # update ≠ duplicate
    assert "REALLY" in canvas.read_page(book, "about", key=key)

    with pytest.raises(ValueError):
        canvas.put_page(book, "Bad Slug!", "<p>x</p>", key=key, signer="s")


def test_render_is_deterministic_and_escapes_chrome(tmp_path):
    book, key = _book(tmp_path)
    canvas.start_site(book, title="A <weird> & title", key=key, signer="s")
    canvas.put_page(book, "one", "<p>body <b>html</b> is the author's own</p>",
                    title="One & Only", key=key, signer="s")
    page = canvas.render_page(book, "one", key=key)
    assert "A &lt;weird&gt; &amp; title" in page                     # chrome escaped
    assert "<b>html</b>" in page                                      # body trusted verbatim
    assert 'class="active"' in page and 'href="/pages/one"' in page
    assert page == canvas.render_page(book, "one", key=key)          # deterministic
    idx = canvas.render_index(book, key=key)
    assert "One &amp; Only" in idx and 'href="/pages/one"' in idx


def test_site_survives_the_processes_death(tmp_path):
    # THE canvas property: the server is disposable — a fresh process loads the anchored root and
    # renders the identical site (the media-server shape).
    book, key = _book(tmp_path)
    canvas.start_site(book, title="Persistent", key=key, signer="s")
    canvas.put_page(book, "p1", "<p>alive</p>", key=key, signer="s")
    root = book.root_kuri
    rendered = canvas.render_page(book, "p1", key=key)

    fresh = TreeBook(book.archiver, channel_id=11, book_uuid="SITE")   # a "cold start"
    fresh.load(root)
    assert canvas.render_page(fresh, "p1", key=key) == rendered


def test_malicious_nav_slug_cannot_break_out_of_the_href(tmp_path):
    # A manifest filed OUTSIDE put_page (the generic ingress) is not _SLUG_RE-checked, so render
    # must defend: a hostile nav slug is URL-encoded, never an attribute breakout (the review find).
    book, key = _book(tmp_path)
    canvas.start_site(book, title="t", key=key, signer="s")
    from content.canvas import MANIFEST_PATH, _manifest_yobj, _file_yobj
    evil_slug = 'x"></a><script>alert(document.cookie)</script>'
    m = _manifest_yobj(book, title="t", nav=[{"slug": evil_slug, "title": "Home"}], footer=None)
    _file_yobj(book, MANIFEST_PATH, m, key=key, signer="s")
    # add a real home page body so render_index takes neither branch dangerously
    out = canvas.render_layout(canvas.read_manifest(book, key=key), active=None, body_html="<p>ok</p>")
    assert "<script>alert(document.cookie)</script>" not in out   # no live script injected
    assert "%3Cscript%3E" in out or "%3C/a%3E" in out             # the slug was URL-encoded
