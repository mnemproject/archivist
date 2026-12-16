"""Eval-2 (cross-service): a NEW PRINCIPAL joins, downloads another user's content, files their own,
and the first downloads it — composing principal-registry (identity) + the content pipeline +
the keywrap read-boundary handoff.

"B joins" = registered in the principal-registry AND admitted to the channel's LISTENER set (the
on-chain read ACL, via the mnembook client). Read is then double-gated: listener-set membership
(authorization) + the keywrap content-key grant (crypto). The principal's X25519 enc key is held in
the registry; the private key stays the principal's.
"""
import pytest

from content.archiver import Archiver
from content.crypto import generate_key, unseal
from content.treebook import TreeBook, TreeIndex
from content.keywrap import KeyUnwrapError, generate_recipient_keypair, seal_key_to, unwrap_key
from content.serving import ContentServer
from content.store import ContentStore, LocalDirBackend
from principal_registry.registry import KeyRole, PrincipalRegistry

CHANNEL = 7
CTX = f"mnembook:{CHANNEL}".encode()


class FakeMnembook:
    """Mirrors the MnembookClient surface this flow uses (the real client is unit-tested separately)."""

    def __init__(self):
        self.filed = []
        self.listeners = {}  # channel_id -> set(addresses)

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)

    def add_listener(self, channel_id, listener, *, signer):
        self.listeners.setdefault(channel_id, set()).add(listener)

    def is_listener(self, channel_id, address):
        return address in self.listeners.get(channel_id, set())


def test_eval2_new_principal_bidirectional_exchange(tmp_path):
    registry = PrincipalRegistry()
    store = ContentStore(LocalDirBackend(tmp_path))
    mnembook = FakeMnembook()
    archiver = Archiver(store, mnembook)
    book = TreeBook(archiver, channel_id=CHANNEL)        # one book "BK" = one tree on the channel
    server = ContentServer(store, TreeIndex({"BK": book}))  # serving resolves via the tree, not a flat map

    enc = {}  # principal_id -> (x25519 priv, pub) — the principal's advertised encryption key

    def join(pid, addr):
        registry.register(pid, [(addr, KeyRole.CONTROL)])
        priv, pub = generate_recipient_keypair()
        registry.set_encryption_key(pid, pub)   # the registry holds the listener's enc pubkey
        enc[pid] = (priv, pub)                    # only the principal keeps the private key

    join("alice", "5Alice")
    join("bob", "5Bob")      # the NEW principal joining the system
    join("carol", "5Carol")  # a registered principal who is NOT granted read
    assert registry.principal_of("5Bob") == "bob"   # the newcomer is now a known principal

    # --- B (and A) are admitted to the channel's LISTENER set — the on-chain read ACL; Carol is not ---
    configurator = "5Configurator"
    mnembook.add_listener(CHANNEL, "5Alice", signer=configurator)
    mnembook.add_listener(CHANNEL, "5Bob", signer=configurator)
    assert mnembook.is_listener(CHANNEL, "5Bob") and mnembook.is_listener(CHANNEL, "5Alice")
    assert not mnembook.is_listener(CHANNEL, "5Carol")   # never admitted

    # --- Alice files content, then grants Bob (a listener) read by sealing her content key to his enc key ---
    key_a = generate_key()
    book.file("a/report.txt", b"alice's report", key=key_a, signer="alice")
    assert mnembook.is_listener(CHANNEL, "5Bob")   # only listeners get the content key sealed to them
    grant_b = seal_key_to(key_a, registry.encryption_key("bob"), context=CTX)  # enc key from the registry

    # --- Bob downloads Alice's content: unwrap the content key, serve the sealed blob, decrypt ---
    key_a_for_bob = unwrap_key(grant_b, enc["bob"][0], context=CTX)
    assert unseal(server.serve("BK", "a/report.txt"), key_a_for_bob, context=CTX) == b"alice's report"

    # --- Bob files his own content, grants Alice; Alice downloads ---
    key_b = generate_key()
    book.file("b/notes.txt", b"bob's notes", key=key_b, signer="bob")
    assert mnembook.is_listener(CHANNEL, "5Alice")   # Alice is a listener, so she's granted
    grant_a = seal_key_to(key_b, registry.encryption_key("alice"), context=CTX)  # enc key from the registry
    key_b_for_alice = unwrap_key(grant_a, enc["alice"][0], context=CTX)
    assert unseal(server.serve("BK", "b/notes.txt"), key_b_for_alice, context=CTX) == b"bob's notes"

    # --- read boundary, double-gated: Carol is NOT a listener (no ACL) AND cannot unwrap (no key) ---
    assert not mnembook.is_listener(CHANNEL, "5Carol")
    with pytest.raises(KeyUnwrapError):
        unwrap_key(grant_b, enc["carol"][0], context=CTX)
    with pytest.raises(KeyUnwrapError):
        unwrap_key(grant_a, enc["carol"][0], context=CTX)


def test_eval2_grant_is_bound_to_its_channel(tmp_path):
    """A read grant sealed for one mnembook can't be unwrapped under another channel's context."""
    bob_priv, bob_pub = generate_recipient_keypair()
    key_a = generate_key()
    grant = seal_key_to(key_a, bob_pub, context=b"mnembook:7")
    assert unwrap_key(grant, bob_priv, context=b"mnembook:7") == key_a
    with pytest.raises(KeyUnwrapError):
        unwrap_key(grant, bob_priv, context=b"mnembook:9")
