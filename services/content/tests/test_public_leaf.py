"""The public-leaf primitive + the guest key-collect crypto path (docs/app-runtime-gaps.md "guests lack their
principal-book key"). A leaf filed public=True is stored PLAINTEXT (readable without the book key), while the
folder tree is already cleartext — so a guest walks to it and reads it raw. End-to-end: seal a content key to
a recipient's enc_key, file the grants leaf PUBLIC, read it raw (no book key), unwrap with enc_private."""
import json

from cryptography.hazmat.primitives import serialization as _ser
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from content import keygrants
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer): pass
    def list_arikuris(self, channel_id): return []


def _book(tmp_path, uuid="B"):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(str(tmp_path))), FakeMnembook()),
                    channel_id=12, book_uuid=uuid), generate_key()


def _enc_keypair():
    priv = X25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(_ser.Encoding.Raw, _ser.PublicFormat.Raw)
    prv = priv.private_bytes(_ser.Encoding.Raw, _ser.PrivateFormat.Raw, _ser.NoEncryption())
    return prv, pub


# ---- the public-leaf primitive ----------------------------------------------------------------------

def test_public_leaf_is_stored_plaintext_readable_without_the_book_key(tmp_path):
    book, key = _book(tmp_path)
    payload = b'{"hello":"world"}'
    book.file("/keyring/x.yobj", payload, key=key, signer="s", public=True)
    # read RAW from the store (no key) — the leaf bytes are plaintext
    raw = bytes(book.store.get(book.resolve("/keyring/x.yobj")))
    assert raw == payload


def test_sealed_leaf_is_ciphertext_at_rest(tmp_path):
    book, key = _book(tmp_path)
    payload = b'{"secret":"data"}'
    book.file("/private/y.yobj", payload, key=key, signer="s")     # default: sealed
    raw = bytes(book.store.get(book.resolve("/private/y.yobj")))
    assert raw != payload                                          # ciphertext at rest
    assert book.retrieve("/private/y.yobj", key=key) == payload    # unseals with the key


def test_folder_tree_is_walkable_without_the_key(tmp_path):
    # the guest can navigate to the public leaf using only the tree (cleartext folders), no book key
    book, key = _book(tmp_path)
    book.file("/keyring/a.yobj", b"AAA", key=key, signer="s", public=True)
    paths = [p for p, _ in book.walk()]
    assert "/keyring/a.yobj" in paths


# ---- the full deliver → (public leaf) → collect → unwrap path ---------------------------------------

def test_guest_collects_and_unwraps_a_delivered_key(tmp_path):
    # custodian side: seal the GRANTED book's content key to the guest's enc_key, file it PUBLIC into the
    # guest's principal book (here just `book`, standing in for the principal book).
    granted_book_uuid = "granted-book-uuid"
    content_key = generate_key()
    guest_priv, guest_pub = _enc_keypair()
    grants = keygrants.add_grant(keygrants.empty_grants(granted_book_uuid), content_key, guest_pub)

    book, pbook_key = _book(tmp_path, uuid="principal-book")
    path = f"/keyring/{granted_book_uuid}.yobj"
    book.file(path, json.dumps(grants).encode(), key=pbook_key, signer="s", public=True)

    # guest side: read the leaf RAW (NO principal-book key) + unwrap with enc_private
    raw = bytes(book.store.get(book.resolve(path)))
    got = keygrants.unwrap_content_key(json.loads(raw), guest_priv, guest_pub)
    assert got == content_key                                     # the delivered key, recovered self-serve


def test_a_stranger_cannot_unwrap_even_reading_the_public_bytes(tmp_path):
    # the public leaf leaks nothing: a different keypair can read the bytes but not unwrap (inner seal holds)
    granted, content_key = "gb", generate_key()
    _gp, guest_pub = _enc_keypair()
    stranger_priv, stranger_pub = _enc_keypair()
    grants = keygrants.add_grant(keygrants.empty_grants(granted), content_key, guest_pub)
    book, k = _book(tmp_path)
    book.file(f"/keyring/{granted}.yobj", json.dumps(grants).encode(), key=k, signer="s", public=True)
    raw = bytes(book.store.get(book.resolve(f"/keyring/{granted}.yobj")))
    from content.keygrants import KeyUnwrapError
    import pytest
    with pytest.raises(KeyUnwrapError):
        keygrants.unwrap_content_key(json.loads(raw), stranger_priv, stranger_pub)
