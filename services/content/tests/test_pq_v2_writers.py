"""PQ plan Q1.3 (P4a): writers can seal a grant v2, opt-in, keyed by the recipient's X25519 `enc_key`."""
from __future__ import annotations

import base64

import pytest

from content import keydelivery, keygrants
from content.keywrap import (WRAP_SCHEME_V2, derive_recipient_keypair, derive_recipient_keypair_v2,
                             hybrid_enc_key_entry, seal_key_to)
from content.principal import build_principal

SEED = bytes(range(32))
KEY = b"k" * 32
BOOK = "a" * 32
ALWAYS = lambda addr, msg, sig: True   # noqa: E731


def _ids():
    xpriv, xpub = derive_recipient_keypair(SEED)
    bpriv, bpub = derive_recipient_keypair_v2(SEED)
    return xpub, bpriv, bpub


def test_v2_grant_is_keyed_by_enc_key_labelled_and_opens_with_the_bundle():
    xpub, bpriv, bpub = _ids()
    g = keygrants.add_grant(keygrants.empty_grants(BOOK), KEY, xpub, hybrid_public=bpub)
    assert list(g["grants"]) == [xpub.hex()]                      # still found by the x25519 key
    assert g["schemes"] == {xpub.hex(): WRAP_SCHEME_V2}
    assert keygrants.unwrap_content_key(g, bpriv, xpub) == KEY    # reader looks up by enc_key, opens as v2
    from content.keywrap import KeyUnwrapError
    with pytest.raises(KeyUnwrapError):
        keygrants.unwrap_content_key(g, derive_recipient_keypair(SEED)[0], xpub)   # v1 private cannot open v2


def test_a_v1_regrant_drops_a_stale_v2_label_and_a_mismatched_hybrid_key_is_refused():
    xpub, bpriv, bpub = _ids()
    g2 = keygrants.add_grant(keygrants.empty_grants(BOOK), KEY, xpub, hybrid_public=bpub)
    g1 = keygrants.add_grant(g2, KEY, xpub)
    assert "schemes" not in g1 and keygrants.unwrap_content_key(g1, bpriv[:32], xpub) == KEY
    other_x = derive_recipient_keypair(b"\x01" * 32)[1]
    with pytest.raises(ValueError):
        keygrants.add_grant(keygrants.empty_grants(BOOK), KEY, other_x, hybrid_public=bpub)
    with pytest.raises(ValueError):
        keygrants.add_grant(keygrants.empty_grants(BOOK), KEY, xpub, hybrid_public=bpub[:-1])


def _principal(entry_key=None, with_entry=True):
    xpub, _b, bpub = _ids()
    entry = hybrid_enc_key_entry(SEED, enc_key_hex=xpub.hex())
    if entry_key is not None:
        entry["key"] = entry_key
    return build_principal("addr", "person", {"addr": "ab"}, algo="sr25519", enc_key=xpub.hex(),
                           enc_keys=[entry] if with_entry else None)


def test_deliverable_hybrid_key_needs_the_gate_and_a_matching_x25519_half():
    _x, _b, bpub = _ids()
    assert keydelivery.deliverable_hybrid_key(_principal(), "addr", verify=ALWAYS) == bpub
    assert keydelivery.deliverable_hybrid_key(_principal(with_entry=False), "addr", verify=ALWAYS) is None
    assert keydelivery.deliverable_hybrid_key(_principal(), "addr", verify=lambda *a: False) is None
    assert keydelivery.deliverable_hybrid_key(_principal(), "someone-else", verify=ALWAYS) is None
    wrong = (b"\x09" * 32 + bpub[32:]).hex()                       # X25519 half differs from enc_key
    assert keydelivery.deliverable_hybrid_key(_principal(entry_key=wrong), "addr", verify=ALWAYS) is None
    assert keydelivery.deliverable_hybrid_key(_principal(entry_key="zz"), "addr", verify=ALWAYS) is None


def test_deliver_key_is_v2_by_default_where_a_hybrid_key_is_published_and_v1_otherwise():
    """mnem-core 0.21.0 (PQ plan F4): `hybrid` defaults to True. v2 only for a reader who published a valid hybrid
    `enc_keys[]` entry; no entry (or a bad one) stays v1, and `hybrid=False` still forces v1."""
    xpub, bpriv, _b = _ids()
    p = _principal()
    g_default = keydelivery.deliver_key(BOOK, KEY, p, "addr", verify=ALWAYS)
    assert g_default["schemes"] == {xpub.hex(): WRAP_SCHEME_V2}
    assert keygrants.unwrap_content_key(g_default, bpriv, xpub) == KEY
    g_off = keydelivery.deliver_key(BOOK, KEY, p, "addr", verify=ALWAYS, hybrid=False)
    assert "schemes" not in g_off and keygrants.unwrap_content_key(g_off, bpriv[:32], xpub) == KEY
    no_key = keydelivery.deliver_key(BOOK, KEY, _principal(with_entry=False), "addr", verify=ALWAYS)
    assert "schemes" not in no_key                                 # nothing published: stays v1
    assert keygrants.unwrap_content_key(no_key, bpriv[:32], xpub) == KEY


def test_keyring_entries_seal_v2_and_record_the_scheme():
    from custodian_toolbox.tools.onboarding import seal_book_key_entry
    xpub, bpriv, bpub = _ids()
    e2 = seal_book_key_entry(BOOK, 1, xpub.hex(), KEY, hybrid_public_hex=bpub.hex())
    assert e2["scheme"] == WRAP_SCHEME_V2
    assert keygrants.unwrap_keyring_entry(e2, bpriv) == KEY
    e1 = seal_book_key_entry(BOOK, 1, xpub.hex(), KEY, classical=True)
    assert "scheme" not in e1 and keygrants.unwrap_keyring_entry(e1, bpriv) == KEY
    with pytest.raises(ValueError):
        seal_book_key_entry(BOOK, 1, "00" * 32, KEY, hybrid_public_hex=bpub.hex())


def test_a_malformed_published_hybrid_key_falls_back_to_v1_and_an_empty_recipient_is_refused():
    xpub, bpriv, bpub = _ids()
    bad = (xpub + b"\xff" * 1568).hex()
    g = keydelivery.deliver_key(BOOK, KEY, _principal(entry_key=bad), "addr", verify=ALWAYS, hybrid=True)
    assert "schemes" not in g and keygrants.unwrap_content_key(g, bpriv, xpub) == KEY
    with pytest.raises(ValueError):
        keygrants.add_grant(keygrants.empty_grants(BOOK), KEY, b"", hybrid_public=bpub)


def test_the_escrow_home_grant_extends_a_leaf_without_losing_a_v2_grant_or_its_label():
    """`escrow.home_grant_yobj` (used by the bootstrap stack's plan_escrow) rewrites a keygrants leaf from `existing`.
    A v2 grant already in that leaf must keep its scheme label and still open. Since mnem-core 0.24 (post-quantum
    build plan N1b/N2) a v1 recovery grant is REFUSED beside a v2 one (a missed `from_signer` call site would add a
    harvestable v1 grant of the home key); a second recipient is added v2 with its hybrid key."""
    from content import escrow
    xpub, bpriv, bpub = _ids()
    home_key = b"h" * 32
    existing = keygrants.add_grant(keygrants.empty_grants(BOOK), home_key, xpub, hybrid_public=bpub)
    r_priv, r_pub = derive_recipient_keypair(b"\x05" * 32)
    with pytest.raises(escrow.EscrowError, match="post-quantum"):
        escrow.home_grant_yobj(BOOK, home_key, r_pub, existing)
    r_bpriv, r_bpub = derive_recipient_keypair_v2(b"\x05" * 32)
    out = escrow.home_grant_yobj(BOOK, home_key, r_pub, existing, hybrid_public=r_bpub)
    assert out["schemes"] == {xpub.hex(): WRAP_SCHEME_V2, r_pub.hex(): WRAP_SCHEME_V2}  # the label survives
    assert keygrants.unwrap_content_key(out, bpriv, xpub) == home_key      # the v2 grant still opens as v2
    assert keygrants.unwrap_content_key(out, r_bpriv, r_pub) == home_key   # the new recovery grant, v2 too
