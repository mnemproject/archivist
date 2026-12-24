"""`index_page_ever_filed` over real books: does a namespace's own book hold an index page, or did any version of it?"""
import pathlib
import sys

import pytest

from custodian_toolbox.tools.kilai_index import index_page_ever_filed

_BOOTSTRAP_TESTS = str(pathlib.Path(__file__).resolve().parents[2] / "bootstrap" / "tests")
sys.path.insert(0, _BOOTSTRAP_TESTS)                      # its world of real books (as test_invites.py borrows it)
try:
    from test_home_successor import KP, _native
finally:
    sys.path.remove(_BOOTSTRAP_TESTS)

PAGE = b"<html>the tree</html>"


@pytest.fixture
def dep(tmp_path):
    d = _native(tmp_path)
    d.ask = lambda: index_page_ever_filed(d.s, d.old[1], d.old[0])

    def save(act):
        """One save of the book, filed as `render_kilai_index` files its page."""
        book = d.s.open_book(d.old[1], d.old[0], key=d.s.key_for(d.old[1]))
        book.load(d.chain.custodian_metadata[d.old[0]])
        act(book)
        book.anchor(signer=KP, committed_at="t")
    d.page = lambda path="/index.html": save(lambda b: b.file_leaf(path, PAGE, signer=KP, anchor=False, committed_at="t"))
    d.unpage = lambda: save(lambda b: b.unfile_records(["/index.html"]))
    return d


def test_a_book_with_a_whole_history_and_no_page_has_none(dep):
    assert dep.ask() is None


def test_a_page_there_now_and_one_taken_away_since_both_count(dep):
    dep.page()
    assert "index page" in dep.ask()
    dep.unpage()
    assert not dep.s.open_book(dep.old[1], dep.old[0]).has_path("/index.html") and "once held" in dep.ask()


def test_a_history_that_does_not_reach_its_beginning_counts(dep, monkeypatch):
    import content.commit as cc
    build = cc.build_commit
    with monkeypatch.context() as m:
        m.setattr(cc, "build_commit", lambda **kw: build(**{**kw, "previous_commit_kuri": None}))
        dep.page("/other.html")
    assert "could not be read" in dep.ask()


def test_a_chain_that_does_not_answer_counts_and_a_book_never_written_to_does_not(dep, monkeypatch):
    chain = dep.s.mnembook
    monkeypatch.setattr(chain, "channel_custodian_metadata", lambda c: None)
    monkeypatch.setattr(chain, "channel_commit_head", lambda c: None)
    assert dep.ask() is None

    def down(c):
        raise ConnectionError("rpc")
    monkeypatch.setattr(chain, "channel_custodian_metadata", down)
    assert "could not be read" in dep.ask()


def test_a_commit_with_no_root_beside_it_is_a_history_to_read(dep, monkeypatch):
    monkeypatch.setattr(dep.s.mnembook, "channel_custodian_metadata", lambda c: None)
    monkeypatch.setattr(dep.s.mnembook, "channel_commit_head", lambda c: "k:not-there")
    assert dep.ask() is not None
