"""content.capdelivery — seal a MINTED media-server capability token to a verified principal.

The self-serve stream-capability delivery half (docs/self-serve-stream-capability.md). Proves:
  - deliver_capability files a cleartext `stream_capability_grant` whose SEALED token `unwrap_capability`s
    back to the SAME token — and that token PARSES as `v1.<payload>.<sig>` AND its HMAC checks out with the
    minting key (index.capability.CapabilityMinter.verify accepts it; a wrong key rejects it);
  - the raw token NEVER appears in the grant cleartext (only sealed);
  - the verification gate DEFERS (raises) when the principal has no enc_key / the requester isn't verified;
  - a wrong recipient private key can't unwrap (context/AEAD binding); a grant for book A can't be
    unwrapped as book B (the book-bound context).
"""
import json
import os
import sys

import pytest

# index.capability is a sibling service; make it importable in content's own venv (mirrors how the ops
# scripts add sibling services to sys.path). The token FORMAT we deliver must be exactly what the media
# server (and index's minter) verify, so we assert against the real minter, not a reimplementation.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "index"))

from content.capdelivery import (CapabilityDeliveryError, STREAM_CAPABILITY_GRANT_YTYPE,  # noqa: E402
                                 capability_context, deliver_capability, grant_path, unwrap_capability)
from content.keywrap import KeyUnwrapError, generate_recipient_keypair  # noqa: E402
from index.capability import CapabilityMinter  # noqa: E402

KEY = b"k" * 32
BOOK = "book-uuid-tv"
STREAMER = "5Streamer"


def _principal(enc_pub_hex, *, address=STREAMER):
    """A minimal principal yObj that verify_principal accepts: one proof entry, co-signed."""
    return {"ytype": "/ytypes/principal/", "principal_id": "pid-tv", "enc_key": enc_pub_hex,
            "proof": [{"signed_by": address, "signature": f"sig-{address}"}]}


def _verify(addr, msg, sig):
    """A verify stub: the proof entry co-signs iff its signature is the expected `sig-<addr>` token."""
    return sig == f"sig-{addr}"


def _minted_token(ttl=3600):
    minter = CapabilityMinter(KEY)
    tok = minter.mint(BOOK, f"mnem://{BOOK}/stream", ttl_seconds=ttl)
    return tok, minter.verify(tok).exp


def test_deliver_then_unwrap_round_trips_to_a_verifiable_token():
    tok, exp = _minted_token()
    enc_priv, enc_pub = generate_recipient_keypair()
    grant = deliver_capability(tok, BOOK, _principal(enc_pub.hex()), STREAMER, exp=exp, verify=_verify)

    assert grant["ytype"] == STREAM_CAPABILITY_GRANT_YTYPE
    assert grant["book_uuid"] == BOOK and grant["recipient_public"] == enc_pub.hex()
    assert grant["exp"] == exp

    # the sealed token unwraps back to the SAME token with the recipient's private key
    recovered = unwrap_capability(grant, enc_priv)
    assert recovered == tok

    # and it parses as v1.<payload>.<sig> AND the HMAC checks out with the minting key
    assert recovered.startswith("v1.") and recovered.count(".") == 2
    cap = CapabilityMinter(KEY).verify(recovered)
    assert cap is not None and cap.book_uuid == BOOK

    # a DIFFERENT key rejects it (the HMAC is key-bound — a leaked grant is useless without the key)
    assert CapabilityMinter(b"x" * 32).verify(recovered) is None


def test_raw_token_never_appears_in_grant_cleartext():
    tok, exp = _minted_token()
    _, enc_pub = generate_recipient_keypair()
    grant = deliver_capability(tok, BOOK, _principal(enc_pub.hex()), STREAMER, exp=exp, verify=_verify)
    # the ONLY place the token lives is sealed inside sealed_token_hex — the yObj is safe to serve openly
    assert tok not in json.dumps(grant)


def test_wrong_recipient_private_key_cannot_unwrap():
    tok, exp = _minted_token()
    _, enc_pub = generate_recipient_keypair()
    other_priv, _ = generate_recipient_keypair()
    grant = deliver_capability(tok, BOOK, _principal(enc_pub.hex()), STREAMER, exp=exp, verify=_verify)
    with pytest.raises(KeyUnwrapError):
        unwrap_capability(grant, other_priv)


def test_grant_bound_to_book_cannot_be_unwrapped_as_another_book():
    tok, exp = _minted_token()
    enc_priv, enc_pub = generate_recipient_keypair()
    grant = deliver_capability(tok, BOOK, _principal(enc_pub.hex()), STREAMER, exp=exp, verify=_verify)
    # forge the grant to claim a different book_uuid → the context (mnem-stream-capability:<book>) changes,
    # so the AEAD check fails (a grant can't be replayed across books)
    tampered = dict(grant, book_uuid="book-uuid-other")
    with pytest.raises(KeyUnwrapError):
        unwrap_capability(tampered, enc_priv)


def test_deliver_defers_when_no_enc_key():
    tok, exp = _minted_token()
    principal = _principal("deadbeef")  # replaced below with a no-enc_key principal
    principal.pop("enc_key")
    with pytest.raises(CapabilityDeliveryError):
        deliver_capability(tok, BOOK, principal, STREAMER, exp=exp, verify=_verify)


def test_deliver_defers_when_requester_not_a_verified_member():
    tok, exp = _minted_token()
    _, enc_pub = generate_recipient_keypair()
    # the principal co-signs for STREAMER, but we ask to deliver to a DIFFERENT address → not verified
    with pytest.raises(CapabilityDeliveryError):
        deliver_capability(tok, BOOK, _principal(enc_pub.hex()), "5SomeoneElse", exp=exp, verify=_verify)


def test_deliver_defers_when_principal_does_not_verify():
    tok, exp = _minted_token()
    _, enc_pub = generate_recipient_keypair()
    principal = _principal(enc_pub.hex())
    principal["proof"] = []  # no proof entries → verify_principal is False
    with pytest.raises(CapabilityDeliveryError):
        deliver_capability(tok, BOOK, principal, STREAMER, exp=exp, verify=_verify)


def test_helpers():
    assert grant_path(BOOK) == f"/capabilities/{BOOK}.yobj"
    assert capability_context(BOOK) == f"mnem-stream-capability:{BOOK}".encode()


# ---- N3b: sealed to the requester's RECORD (v2 to a PQ-native requester, never v1) -------------------------------

def _pq_principal():
    from _pq_recipients import pq_recipient
    record, bundle = pq_recipient()
    p = _principal(record["enc_key"])
    p["enc_keys"] = record["enc_keys"]
    return p, bundle


def test_a_pq_native_requester_gets_a_v2_grant_that_opens_from_its_pq_seed():
    from content.keywrap import WRAP_SCHEME_V2
    tok, exp = _minted_token()
    principal, bundle = _pq_principal()
    grant = deliver_capability(tok, BOOK, principal, STREAMER, exp=exp, verify=_verify)
    assert grant["scheme"] == WRAP_SCHEME_V2 and grant["recipient_public"] == principal["enc_key"]
    assert unwrap_capability(grant, bundle) == tok


def test_a_v1_requester_keeps_the_v1_shape():
    tok, exp = _minted_token()
    enc_priv, enc_pub = generate_recipient_keypair()
    grant = deliver_capability(tok, BOOK, _principal(enc_pub.hex()), STREAMER, exp=exp, verify=_verify)
    assert "scheme" not in grant and unwrap_capability(grant, enc_priv) == tok


def test_a_pq_native_requester_is_never_sealed_v1_it_defers(monkeypatch):
    from _pq_recipients import no_mlkem
    tok, exp = _minted_token()
    principal, _ = _pq_principal()
    no_mlkem(monkeypatch)
    with pytest.raises(CapabilityDeliveryError, match="never sealed v1|not sealed v1"):
        deliver_capability(tok, BOOK, principal, STREAMER, exp=exp, verify=_verify)


def test_a_book_holding_the_1_0_0_grant_type_is_upgraded_before_a_v2_grant(tmp_path):
    """A principal book registered at 1.0.0 must learn `scheme` (else strict validation refuses the v2 grant)."""
    import copy

    from content.archiver import Archiver
    from content.book_local_types import define_local_type
    from content.capdelivery import CAPABILITY_GRANT_TYPE_DOC, validate_capability_grant
    from content.store import ContentStore, LocalDirBackend
    from content.treebook import TreeBook

    class _Mb:
        def add_arikuri(self, kuri, channel_id, *, signer):
            pass

    book = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _Mb()), channel_id=9)
    old = copy.deepcopy(CAPABILITY_GRANT_TYPE_DOC)
    old["$version"] = "1.0.0"
    old["schema"]["properties"].pop("scheme")
    define_local_type(book, old, key=KEY, signer="s")
    tok, exp = _minted_token()
    principal, _ = _pq_principal()
    grant = deliver_capability(tok, BOOK, principal, STREAMER, exp=exp, verify=_verify)
    typedef = validate_capability_grant(book, grant, key=KEY, signer="s")
    assert typedef and typedef["change"] == "modified"
