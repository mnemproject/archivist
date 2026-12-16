"""Stack.fork_book — the app-creation-by-forking primitive: re-file a source book's whole content tree into
a NEW, independent book that is ALWAYS RE-KEYED (its own freshly-minted content key), re-sealed under the new
key + the new channel's context, and anchored on its own channel. The fork is immediately readable under its
OWN key (never the source's), so its root DIFFERS from the source's. The source is untouched.

Over the faithful chain double (MetariumFake — real commit-lock + custodian CAS + arikuri set), so the
anchor path (add_arikuri → verify-before-CAS → custodian_metadata) is exercised for real.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402

KEY = generate_key()


def _stack(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "dep"),
                         index_db_path=str(tmp_path / "dep-i.db"), inventory_channel_id=1)
    # per-book-key mode (a keyring path) so fork's mint_book_key persists a DISTINCT key per book
    return build_stack(cfg, chain_client=chain, content_key=KEY,
                       keyring_paths=[str(tmp_path / "dep-keyring.json")], escrow=False), chain


def _source(s, *, files):
    """Create a writable source book (create_book seats it as configurator; add the actant seat) + commit
    `files`. Returns (channel_id, book_uuid, root_kuri)."""
    ch, book = s.create_book("op", signer="op")
    s.mnembook.add_actant(ch, "op", signer="op")
    root = None
    for i, (path, data) in enumerate(files):
        _, root, _ = s.commit(book, path, data, ch, key=s.key_for(book), signer="op", committed_at=f"t{i}")
    return ch, book, root


def test_fork_rekeys_and_anchors_an_independent_readable_book(tmp_path):
    s, chain = _stack(tmp_path)
    src_ch, src_book, src_root = _source(s, files=[("docs/a.txt", b"alpha"), ("docs/b.txt", b"beta")])

    new_ch, new_book, new_root = s.fork_book(src_book, src_ch, configurator="op", signer="op",
                                             committed_at="tf", project_path=str(tmp_path / "fork.json"))

    assert new_ch != src_ch and new_book != src_book
    # RE-KEYED: the fork has its OWN, distinct content key — never the source's
    assert s.key_for(new_book) != s.key_for(src_book)
    # RE-SEALED: re-sealed under the new key + new channel context → a DIFFERENT root
    assert new_root != src_root
    # and it is IMMEDIATELY READABLE under its own key (the whole point — no reset dance, no orphan)
    assert s.retrieve(new_book, "docs/a.txt", new_ch, key=s.key_for(new_book)) == b"alpha"
    assert s.retrieve(new_book, "docs/b.txt", new_ch, key=s.key_for(new_book)) == b"beta"
    assert s.mnembook.channel_custodian_metadata(new_ch) == new_root   # anchored on the new channel
    assert s.mnembook.channel_custodian_metadata(src_ch) == src_root   # the SOURCE is untouched


def test_fork_is_independent_the_new_owner_advances_its_own_main(tmp_path):
    s, chain = _stack(tmp_path)
    src_ch, src_book, src_root = _source(s, files=[("readme.md", b"v1")])
    new_ch, new_book, new_root = s.fork_book(src_book, src_ch, configurator="op", signer="op",
                                             committed_at="tf", project_path=str(tmp_path / "fork.json"))
    fk = s.key_for(new_book)
    assert s.retrieve(new_book, "readme.md", new_ch, key=fk) == b"v1"   # forked content readable under its key
    # the fork advances its OWN main (under its OWN key) without touching the source
    _, forked_root2, _ = s.commit(new_book, "readme.md", b"v2-in-the-fork", new_ch, key=fk, signer="op",
                                  committed_at="tf2")
    assert forked_root2 != new_root
    assert s.mnembook.channel_custodian_metadata(new_ch) == forked_root2   # fork moved
    assert s.mnembook.channel_custodian_metadata(src_ch) == src_root       # source did NOT


def test_fork_of_an_empty_source_is_refused(tmp_path):
    s, _ = _stack(tmp_path)
    ch, book = s.create_book("op", signer="op")          # created but nothing committed → no root
    s.mnembook.add_actant(ch, "op", signer="op")
    with pytest.raises(ValueError, match="no anchored root"):
        s.fork_book(book, ch, configurator="op", signer="op", committed_at="t1",
                    project_path=str(tmp_path / "fork.json"))


def test_two_forks_are_distinct_rekeyed_books_at_the_same_content(tmp_path):
    s, _ = _stack(tmp_path)
    src_ch, src_book, src_root = _source(s, files=[("a", b"x")])
    ch1, b1, r1 = s.fork_book(src_book, src_ch, configurator="op", signer="op", committed_at="t2",
                              project_path=str(tmp_path / "f1.json"))
    ch2, b2, r2 = s.fork_book(src_book, src_ch, configurator="op", signer="op", committed_at="t3",
                              project_path=str(tmp_path / "f2.json"))
    assert b1 != b2 and ch1 != ch2                                  # distinct identities
    assert s.key_for(b1) != s.key_for(b2) != s.key_for(src_book)    # each its OWN key
    assert r1 != r2                                                 # distinct seals (distinct keys/channels)
    # but the same PLAINTEXT content survives the round-trip in each
    assert s.retrieve(b1, "a", ch1, key=s.key_for(b1)) == b"x"
    assert s.retrieve(b2, "a", ch2, key=s.key_for(b2)) == b"x"


def test_provision_book_is_the_one_primitive_for_every_book_kind(tmp_path):
    """One call = channel + uuid + OWN minted key + creator seat + writers/readers + optional fork seed —
    the same steps whether the book is a fresh data book, a granted book, or a forked code book."""
    s, chain = _stack(tmp_path)

    # a fresh (empty) data-book-shaped provision: runtime as writer, owner as reader
    ch_d, book_d, key_d = s.provision_book("cust", signer="cust", committed_at="t1",
                                           writers=["runtime"], readers=["owner"])
    assert key_d == s.key_for(book_d)                       # its OWN key, minted + resolvable
    assert {"cust", "runtime"} <= chain.actants[ch_d]       # creator + writer seated
    assert "owner" in chain.listeners[ch_d]                 # reader seated

    # a forked code-book-shaped provision from a seeded source: owner as writer, content re-sealed + readable
    src_ch, src_book, _ = _source(s, files=[("server.py", b"print('app')")])
    ch_c, book_c, key_c = s.provision_book("cust", signer="cust", committed_at="t2",
                                           writers=["owner"],
                                           source_book_uuid=src_book, source_channel_id=src_ch)
    assert key_c not in (key_d, s.key_for(src_book))        # every book its OWN distinct key
    assert s.retrieve(book_c, "server.py", ch_c, key=key_c) == b"print('app')"   # fork readable, own key
    assert s.mnembook.channel_custodian_metadata(ch_c)      # fork seed anchored


def test_fork_seed_re_files_the_whole_tree_in_one_cascade(tmp_path, monkeypatch):
    """The fork-seed path obeys the ONE-cascade rule: provision_book re-files the source's WHOLE
    content tree with a single `file_many` cascade (parallel re-seal), not a `file()` loop that
    re-cascaded once per leaf. The fork is still complete + readable under its own key and anchored."""
    import content.treebook as tb
    s, chain = _stack(tmp_path)
    src_ch, src_book, _root = _source(
        s, files=[(f"docs/dir{i % 5}/f{i}.txt", f"body{i}".encode()) for i in range(40)])

    calls = {"n": 0}
    real = tb.cascade

    def counting(*args, **kw):
        calls["n"] += 1
        return real(*args, **kw)

    monkeypatch.setattr(tb, "cascade", counting)
    new_ch, new_book, new_root = s.fork_book(src_book, src_ch, configurator="op", signer="op",
                                             committed_at="tf", project_path=str(tmp_path / "fork.json"))
    assert calls["n"] == 1                                    # the 40-file seed re-files in ONE cascade

    fk = s.key_for(new_book)
    for i in range(40):
        assert s.retrieve(new_book, f"docs/dir{i % 5}/f{i}.txt", new_ch, key=fk) == f"body{i}".encode()
    assert s.mnembook.channel_custodian_metadata(new_ch) == new_root   # one anchor landed the whole tree
