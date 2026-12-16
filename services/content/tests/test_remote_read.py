"""RemoteReader — the joiner's shared-path read (no node): sign→authorize→fetch-over-media→verify→unseal.
The transports are injected, so the round-trip is exercised without a live server; verification (re-hash) and
the per-book-key gate (unseal) are proven end-to-end."""
import pytest

from content.archiver import _context
from content.crypto import seal
from content.reqauth import new_device_key
from content.remote_read import RemoteReader, RemoteReadError
from content.store import blake3_kuri
from content.transport import CAPABILITY_HEADER

KEY = b"K" * 32
CH = 7
PLAINTEXT = b"the sealed leaf bytes"


def _sealed_and_kuri():
    sealed = seal(PLAINTEXT, KEY, context=_context(CH))   # exactly how a content leaf is sealed (archiver)
    return sealed, blake3_kuri(sealed)                    # kuri = content-address of the CIPHERTEXT


def _reader(http_get, *, key=KEY, captured=None):
    def authorize(token, delegation):
        if captured is not None:
            captured["token"] = token
            captured["delegation"] = delegation
        return "cap-123"
    return RemoteReader(media_base="https://gw.acme-archive.net/", book_uuid="book-7", channel_id=CH,
                        content_key=key, device_key=new_device_key(), delegation="DELEG",
                        authorize=authorize, http_get=http_get, now=lambda: 1000, nonce=lambda: "nnn")


def test_read_authorizes_fetches_verifies_and_unseals():
    sealed, kuri = _sealed_and_kuri()
    captured = {}

    def http_get(url, headers):
        captured["url"] = url
        captured["headers"] = headers
        return sealed

    got = _reader(http_get, captured=captured).read(kuri)
    assert got == PLAINTEXT                                                    # unsealed the real plaintext
    assert captured["url"] == f"https://gw.acme-archive.net/book-7/objects/{kuri}"
    assert captured["headers"][CAPABILITY_HEADER] == "cap-123"                 # capability carried on the fetch
    assert captured["token"].book == "book-7" and captured["token"].kuri == kuri   # the signed request


def test_read_rejects_a_blob_that_does_not_content_address_to_the_kuri():
    _, kuri = _sealed_and_kuri()

    def http_get(url, headers):
        return b"tampered or substituted bytes"                               # hashes to a DIFFERENT kuri
    with pytest.raises(RemoteReadError, match="content-address mismatch"):
        _reader(http_get).read(kuri)                                          # never unseals an unverified blob


def test_read_with_the_wrong_book_key_fails_the_unseal_gate():
    sealed, kuri = _sealed_and_kuri()

    def http_get(url, headers):
        return sealed                                                         # correct bytes, wrong key below
    with pytest.raises(Exception):                                            # unseal (gate ii) rejects it
        _reader(http_get, key=b"X" * 32).read(kuri)
