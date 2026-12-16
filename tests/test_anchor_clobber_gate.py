"""The constructive-transition gate on Stack.anchor_book — the "don't format the disk" wall.

The on-chain CAS (`from_kuri == current`) only guards against a MOVED base; it happily accepts a
`to_root` that fails to build ON the base and thereby SILENTLY drops content — a book reset. This gate
refuses such a transition (`NonConstructiveTransition`) unless the caller passes `allow_reset=True`
(the double-confirm, reachable only via a custodian-authorized reset in the request book).

  - additive delta (adds only)            → passes;
  - a DECLARED removal (in `documents`)   → passes (the removal is intentional + recorded);
  - a SILENT drop (removal not declared)  → REFUSED, chain root unchanged (the clobber never happens);
  - allow_reset=True                      → the authorized reset goes through.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import NonConstructiveTransition, build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.navigate import walk_leaves  # noqa: E402

KEY = generate_key()
NOW = "2026-07-07T10:00:00Z"


def _stack(chain, tmp_path):
    cfg = default_config("local", storage_dir=str(tmp_path / "store"),
                         index_db_path=str(tmp_path / "i.db"), inventory_channel_id=1)
    return build_stack(cfg, chain_client=chain, content_key=KEY)


def _base_book(tmp_path):
    """A channel anchored with two files — the non-empty base every gate test starts from."""
    chain = MetariumFake()
    s = _stack(chain, tmp_path)
    cid = s.create_channel("A", signer="A")
    s.mnembook.add_actant(cid, "A", signer="A")
    s.commit("BK", "/a.txt", b"alpha", cid, key=KEY, signer="A", committed_at=NOW)
    s.commit("BK", "/b.txt", b"beta", cid, key=KEY, signer="A", committed_at=NOW)
    base = chain.custodian_metadata[cid]
    book = s._book("BK", cid)
    assert {p for p, _ in walk_leaves(book.store, base)} == {"/a.txt", "/b.txt"}
    return s, chain, cid, book, base


def test_additive_transition_passes(tmp_path):
    s, chain, cid, book, base = _base_book(tmp_path)
    book.file("/c.txt", b"gamma", key=KEY, signer="A")            # add only, no drops
    res = s.anchor_book("BK", cid, signer="A", committed_at=NOW,
                        documents=[{"path": "/c.txt", "kuri": book.resolve("/c.txt"), "change": "added"}])
    assert res.landed
    assert {p for p, _ in walk_leaves(book.store, chain.custodian_metadata[cid])} == \
        {"/a.txt", "/b.txt", "/c.txt"}                            # base content preserved + the add


def test_declared_removal_passes(tmp_path):
    s, chain, cid, book, base = _base_book(tmp_path)
    book.unfile("/b.txt")                                         # intentional removal…
    res = s.anchor_book("BK", cid, signer="A", committed_at=NOW,
                        documents=[{"path": "/b.txt", "change": "removed"}])   # …DECLARED
    assert res.landed
    assert {p for p, _ in walk_leaves(book.store, chain.custodian_metadata[cid])} == {"/a.txt"}


def test_silent_drop_is_refused_and_the_root_never_moves(tmp_path):
    s, chain, cid, book, base = _base_book(tmp_path)
    book.unfile("/b.txt")                                         # dropped WITHOUT declaring it
    with pytest.raises(NonConstructiveTransition, match="SILENTLY dropped"):
        s.anchor_book("BK", cid, signer="A", committed_at=NOW, documents=[])
    assert chain.custodian_metadata[cid] == base                 # the clobber never happened
    assert chain.locked_by[cid] is None                          # gate fired BEFORE the lock — none held


def test_wholesale_reset_is_refused_without_authorization(tmp_path):
    s, chain, cid, book, base = _base_book(tmp_path)
    book.unfile("/a.txt"); book.unfile("/b.txt")                 # empty the book — a format
    with pytest.raises(NonConstructiveTransition):
        s.anchor_book("BK", cid, signer="A", committed_at=NOW, documents=[])
    assert chain.custodian_metadata[cid] == base                 # nothing cleared


def test_allow_reset_lets_an_authorized_reset_through(tmp_path):
    s, chain, cid, book, base = _base_book(tmp_path)
    book.unfile("/b.txt")                                         # a silent drop…
    res = s.anchor_book("BK", cid, signer="A", committed_at=NOW, documents=[],
                        allow_reset=True)                         # …explicitly authorized (the double-confirm)
    assert res.landed
    assert {p for p, _ in walk_leaves(book.store, chain.custodian_metadata[cid])} == {"/a.txt"}
    assert chain.custodian_metadata[cid] != base                 # the reset transition landed


def test_first_anchor_of_an_empty_base_is_not_gated(tmp_path):
    """Genesis (base == "") is not a reset — the gate only fires when the base held content."""
    chain = MetariumFake()
    s = _stack(chain, tmp_path)
    cid = s.create_channel("A", signer="A")
    s.mnembook.add_actant(cid, "A", signer="A")
    _, root, _ = s.commit("BK", "/first.txt", b"genesis", cid, key=KEY, signer="A", committed_at=NOW)
    assert chain.custodian_metadata[cid] == root                 # the first anchor lands, ungated
