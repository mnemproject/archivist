"""Store fault-injection — the GCS/content-store half of orphan prevention. The chain must never
attest a blob the store of record doesn't durably hold, and a reader must never get silent garbage:

  1. a SUBSTITUTED blob is rejected on read (locks the existing `ContentStore.get` re-hash — the
     integrity-on-read guarantee, store.py);
  2. a silently-DROPPED cloud put (a partial write) is caught by the NEW verify-after-write wall
     BEFORE the arikuri/CAS can attest it — the root never advances over a phantom blob;
  3. a cross-node reader of a missing cloud blob fails LOUDLY (`ContentError`), never empty bytes;
  4. a put that FAILS mid-batch propagates — nothing enqueued, nothing on-chain, no partial root.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _fault_injection import FaultyBackend  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.cloud_store import CloudObjectStoreBackend, InMemoryObjectStore  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.store import ContentError, ContentStore, LocalDirBackend  # noqa: E402

KEY = generate_key()


def _stack(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "store"),
                         index_db_path=str(tmp_path / "i.db"), inventory_channel_id=1)
    s = build_stack(cfg, chain_client=chain, content_key=KEY)
    cid = s.create_channel("A", signer="A")
    s.mnembook.add_actant(cid, "A", signer="A")
    return s, chain, cid


def test_content_store_get_rejects_a_substituted_blob(tmp_path):
    """Integrity-on-read (EXISTING behaviour, locked here): a blob whose bytes no longer hash to its
    kuri is rejected — corruption or substitution can't masquerade as content."""
    store = ContentStore(LocalDirBackend(tmp_path / "blobs"))
    kuri = store.put(b"the true bytes")
    # corrupt the stored file in place (the substitution)
    path = store.backend._path(kuri)
    path.write_bytes(b"the wrong bytes")
    with pytest.raises(ContentError, match="integrity check failed"):
        store.get(kuri)


def test_verify_stored_catches_a_dropped_cloud_put(tmp_path):
    """The unit: a put the caller believes succeeded, but the object never landed (FaultyBackend
    drop_nth_write over the cloud backend). `put` returns the kuri; `verify_stored` says NO."""
    backend = FaultyBackend(CloudObjectStoreBackend(InMemoryObjectStore()), drop_nth_write=1)
    store = ContentStore(backend)
    kuri = store.put(b"vanishing bytes")            # "succeeded" from the caller's view
    assert backend.dropped == [kuri]                # …but the object never landed
    assert store.verify_stored(kuri) is False
    with pytest.raises(ContentError, match="unknown kuri"):
        store.get(kuri)
    # and a put that DID land verifies, including with a re-hash
    ok = store.put(b"durable bytes")
    assert store.verify_stored(ok) and store.verify_stored(ok, rehash=True)


def test_dropped_blob_is_caught_before_the_root_advances(tmp_path):
    """The integration wall: a blob the anchor would attest goes missing from the store of record
    (the observable state of a dropped cloud put). The drain's verify-after-write refuses the CAS —
    the chain root NEVER advances over a phantom blob — and once the blob is restored, the same open
    row drains clean."""
    s, chain, cid = _stack(tmp_path)
    leaf, root, ck = s.commit("BK", "/a.txt", b"alpha", cid, key=KEY, signer="A",
                              committed_at="t0", async_chain=True)
    store = s.books["BK"].store
    blob = store.get(leaf)                          # hold the bytes so we can restore them
    store.delete(leaf)                              # the dropped-put end state: kuri known, blob gone

    posted = s.drain_chain_writes(cid, signer="A")
    assert posted == []
    assert chain.custodian_metadata.get(cid) is None        # the root did NOT advance
    assert leaf not in chain.arikuris.get(cid, set())       # the phantom was never attested
    assert chain.locked_by[cid] is None
    row = s.outbox.all(cid)[0]
    assert row.status == "failed" and "verify-after-write" in (row.last_error or "")

    store.put(blob)                                 # the blob lands for real this time
    posted = s.drain_chain_writes(cid, signer="A")  # the open row retries…
    assert posted == [ck] and chain.custodian_metadata[cid] == root     # …and the batch is whole


def test_sync_commit_refuses_to_anchor_a_missing_blob(tmp_path):
    """The same wall on the SYNC path: `Stack.commit` verifies its blobs after `_maybe_push`, before
    filing the commit/root arikuris — a store that lost the leaf mid-commit halts the anchor with the
    lock released and the root unmoved."""
    s, chain, cid = _stack(tmp_path)
    _, r1, _ = s.commit("BK", "/a.txt", b"alpha", cid, key=KEY, signer="A", committed_at="t0")
    book = s.books["BK"]

    real_put = book.store.put
    lost = {}

    def lossy_put(data, **kw):                      # the FIRST put (the sealed leaf) "succeeds" but
        kuri = real_put(data, **kw)                 # its blob vanishes; the rest of the cascade lands
        if not lost:
            book.store.delete(kuri)
            lost[kuri] = True
        return kuri
    # `**kw` FORWARDED, not swallowed: `ContentStore.put` grew a keyword-only `shared=` and `file_many`
    # passes it on every leaf. A fake that accepted the call and dropped the argument would keep this test
    # green while silently un-routing every write it stands in for — which is the failure a stand-in is
    # most able to hide, and the reason this one takes the real signature rather than the convenient one.

    book.store.put = lossy_put
    try:
        with pytest.raises(RuntimeError, match="verify-after-write"):
            s.commit("BK", "/b.txt", b"beta", cid, key=KEY, signer="A", committed_at="t1")
    finally:
        book.store.put = real_put
    assert lost                                     # the injection really fired
    assert chain.custodian_metadata[cid] == r1      # root unmoved
    assert chain.locked_by[cid] is None             # lock released


def test_cross_node_read_of_missing_cloud_blob_fails_loudly_not_silently(tmp_path):
    """The desync scenario end-to-end: the writer's LOCAL store holds the blob, but the cloud mirror
    silently dropped its copy. A reader node backed only by the cloud store gets a LOUD ContentError
    — never silent empty bytes, never someone else's content."""
    local = ContentStore(LocalDirBackend(tmp_path / "local"))
    cloud_backend = FaultyBackend(CloudObjectStoreBackend(InMemoryObjectStore()), drop_nth_write=1)
    cloud = ContentStore(cloud_backend)

    data = b"the writer's bytes"
    kuri = local.put(data)
    assert cloud.put(data) == kuri                  # the mirror put "succeeded"…
    assert local.get(kuri) == data                  # writer's node reads fine
    with pytest.raises(ContentError, match="unknown kuri"):
        cloud.get(kuri)                             # …but the reader node fails LOUDLY


def test_failed_put_mid_batch_leaves_no_partial_root_on_chain(tmp_path):
    """A put that RAISES mid-batch (`fail_nth_write`): `commit_batch` propagates the failure — no
    outbox row is enqueued, nothing reaches the chain, no partial root exists to drain."""
    s, chain, cid = _stack(tmp_path)
    book = s._book("BK", cid)
    book.store.backend = FaultyBackend(book.store.backend, fail_nth_write=3)

    items = [{"path": f"/f{i}.txt", "data": f"content {i}".encode(), "mime_type": "text/plain"}
             for i in range(4)]
    with pytest.raises(IOError, match="injected put failure"):
        s.commit_batch("BK", items, cid, key=KEY, committed_at="t0")

    assert s.outbox.pending(cid) == []              # nothing enqueued
    assert chain.custodian_metadata.get(cid) is None  # nothing on-chain
    assert s.drain_chain_writes(cid, signer="A") == []  # and nothing to drain
