"""reset_book — the custodian-authorized book RESET ("format"): the ONLY sanctioned path that sets
anchor_book(allow_reset=True), so the constructive-transition gate's silent-drop refusal has exactly
one deliberate, human-gated exception. The old content stays in immutable history; main just stops
referencing it."""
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
NOW = "2026-07-07T13:00:00Z"


def _base(tmp_path):
    """A channel anchored with two files — the content a reset will clear."""
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "store"),
                         index_db_path=str(tmp_path / "i.db"), inventory_channel_id=1)
    s = build_stack(cfg, chain_client=chain, content_key=KEY)
    cid = s.create_channel("cust", signer="cust")
    s.mnembook.add_actant(cid, "cust", signer="cust")
    s.commit("BK", "/a.txt", b"alpha", cid, key=KEY, signer="cust", committed_at=NOW)
    s.commit("BK", "/b.txt", b"beta", cid, key=KEY, signer="cust", committed_at=NOW)
    base = chain.custodian_metadata[cid]
    return s, chain, cid, base


def test_reset_book_clears_content_and_lands(tmp_path):
    s, chain, cid, base = _base(tmp_path)
    res = s.reset_book("BK", cid, key=KEY, signer="cust", committed_at=NOW)
    assert res.landed
    new_root = chain.custodian_metadata[cid]
    assert new_root != base
    store = s.book_store("BK")
    assert {p for p, _ in walk_leaves(store, new_root)} == {"/.reset"}   # content CLEARED to the marker
    # the old content survives in immutable history (the pre-reset root still resolves it)
    assert {p for p, _ in walk_leaves(store, base)} == {"/a.txt", "/b.txt"}


def test_the_identical_drop_without_authorization_is_refused(tmp_path):
    """reset_book's ONLY superpower is allow_reset=True — the same clear-to-marker via a plain anchor
    (allow_reset defaults False) is refused by the constructive-transition gate, root unchanged."""
    s, chain, cid, base = _base(tmp_path)
    book = s._book("BK", cid)
    for path, _k in list(book.walk()):
        book.unfile(path)
    book.file("/.reset", b"book reset", key=KEY, signer="cust")         # same resulting tree as reset_book
    with pytest.raises(NonConstructiveTransition):
        s.anchor_book("BK", cid, signer="cust", committed_at=NOW)       # allow_reset defaults False
    assert chain.custodian_metadata[cid] == base                        # nothing cleared


def test_reset_book_is_always_human_gated(tmp_path):
    """A format is never auto-signed: reset_book is a request kind but NOT on the auto-approver allowlist —
    no decision_policy rule can auto-fulfil it (the executor cannot execute the kind)."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                    "services", "autoapprover"))
    from autoapprover.execute import FULLY_AUTONOMOUS_KINDS, SUPPORTED_KINDS
    from physical.requests import REQUEST_KINDS
    assert "reset_book" in REQUEST_KINDS
    assert "reset_book" not in SUPPORTED_KINDS
    assert "reset_book" not in FULLY_AUTONOMOUS_KINDS
