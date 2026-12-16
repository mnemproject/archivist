"""World-readable bytes go to ONE deployment-wide namespace, not to each book's own.

Sealed bytes stay per-book — that isolation is real. Public bytes should not be isolated at all: the path
IS the hash, so two books publishing identical bytes write the same key with the same content. Write-once,
no collision, free dedup, and ONE address to serve instead of a per-book one that has to be kept in step
with the book — the drift that made a mirrored reel 404 at every layer, twice.

These tests pin the properties that make that safe to rely on:

  * `shared` and `public` are TWO flags, and the leaf that only says `public` still stays per-book;
  * a store with no shared namespace REFUSES a shared put rather than quietly writing it per-book;
  * reads follow the bytes without the reader knowing which namespace they landed in;
  * the fallback is armed by absence and by nothing else, so a 403 never re-surfaces as someone else's miss;
  * `delete` never reaches into the shared namespace, because retraction is un-linking, never erasure.
"""
from __future__ import annotations

import pytest

from content.archiver import Archiver
from content.cloud_store import CloudObjectStoreBackend, InMemoryObjectStore, object_key
from content.store import PUBLIC_NAMESPACE, ContentError, ContentStore
from content.treebook import TreeBook

KEY = b"k" * 32
CHANNEL = 7


class MemBackend:
    def __init__(self):
        self.blobs: dict[str, bytes] = {}

    def write(self, key: str, data: bytes) -> None:
        self.blobs[key] = bytes(data)

    def read(self, key: str) -> bytes:
        return self.blobs[key]

    def exists(self, key: str) -> bool:
        return key in self.blobs

    def delete(self, key: str) -> None:
        self.blobs.pop(key, None)


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer): pass

    def list_arikuris(self, channel_id): return []


@pytest.fixture
def own():
    return MemBackend()


@pytest.fixture
def shared():
    return MemBackend()


@pytest.fixture
def store(own, shared):
    return ContentStore(own, shared=shared)


def _book(store) -> TreeBook:
    return TreeBook(Archiver(store, FakeMnembook()), channel_id=CHANNEL, book_uuid="b" * 32)


# ---- the two flags are two flags ------------------------------------------------------------------

def test_a_shared_public_leaf_lands_in_the_SHARED_namespace_and_reads_back_with_NO_key(store, own, shared):
    """The whole point: a reader who holds no content key gets the bytes."""
    book = _book(store)
    kuri = book.file("/reel/frame.html", b"<html>the stick</html>", key=KEY, signer=None,
                     file_arikuri=False, public=True, shared=True)

    assert kuri in shared.blobs and kuri not in own.blobs
    assert shared.blobs[kuri] == b"<html>the stick</html>"       # plaintext — no unseal, no key


def test_public_WITHOUT_shared_stays_PER_BOOK(store, own, shared):
    """THE HALF A REFACTOR WILL DROP, so it is asserted directly rather than implied by the one above.

    `public=True` has callers that predate any notion of publishing — correspondence responses, email
    envelope records, keygrants leaves. Their bytes are plaintext because they are ALREADY sealed to a
    specific recipient, not because anyone may read them, and they belong in the book's own namespace where
    the per-book signed-URL minters, the presence prober and the replication walkers all look.

    Collapsing the two flags into one would relocate every one of those into a namespace whose entire
    purpose is to be served to the world. That is a silent change to a security property, and it would pass
    every test that only checks the public+shared path."""
    book = _book(store)
    kuri = book.file("/grants/alice.yobj", b"sealed-to-alice", key=KEY, signer=None,
                     file_arikuri=False, public=True)

    assert kuri in own.blobs and kuri not in shared.blobs
    assert own.blobs[kuri] == b"sealed-to-alice"                 # still plaintext: `public` is unchanged


def test_the_DEFAULT_leaf_is_sealed_AND_per_book(store, own, shared):
    """Neither flag given — the private default, unchanged. A push that omits `publish` gets this."""
    book = _book(store)
    kuri = book.file("/notes/private.txt", b"a private draft", key=KEY, signer=None, file_arikuri=False)

    assert kuri in own.blobs and kuri not in shared.blobs
    assert own.blobs[kuri] != b"a private draft"                 # sealed
    assert book.retrieve("/notes/private.txt", key=KEY) == b"a private draft"


def test_shared_without_public_is_REFUSED(store):
    """A blob sealed to this book's content key is unreadable to anyone else, so putting it in the shared
    namespace publishes nothing and only widens what is reachable. Refuse loudly instead."""
    book = _book(store)
    with pytest.raises(ValueError, match="requires public=True"):
        book.file("/x", b"data", key=KEY, signer=None, file_arikuri=False, shared=True)

    with pytest.raises(ValueError, match="requires public=True"):
        book.file_many([{"path": "/y", "data": b"data", "shared": True}], key=KEY)


def test_a_store_with_NO_shared_namespace_REFUSES_rather_than_falling_back(own):
    """The remote-actant stack builds its store from an injected gateway backend and has no shared
    namespace. A silent fallback to the per-book namespace would be the worse failure by far: the write
    succeeds, the caller believes it published, and the bytes sit where no public reader looks — a URL that
    resolves at every layer and 404s at the last."""
    store = ContentStore(own)                                    # no shared=
    with pytest.raises(ContentError, match="no shared namespace"):
        store.put(b"bytes", shared=True)
    assert own.blobs == {}


# ---- one address, however many books ---------------------------------------------------------------

def test_TWO_BOOKS_publishing_the_same_bytes_write_ONE_object(shared):
    """Free dedup, and the reason the namespace is shared at all. The path is the hash, so there is no
    collision to resolve — both writers name the same key and store identical content."""
    a, b = ContentStore(MemBackend(), shared=shared), ContentStore(MemBackend(), shared=shared)
    ka = a.put(b"<html>the stick</html>", shared=True)
    kb = b.put(b"<html>the stick</html>", shared=True)

    assert ka == kb
    assert len(shared.blobs) == 1


def test_the_cloud_key_is_public_slash_the_same_layout_every_other_object_uses():
    """The CDN's public route has to resolve the string the writer used. Pinned here because the two
    drifting apart is the failure the shared namespace exists to end."""
    client = InMemoryObjectStore()
    backend = CloudObjectStoreBackend(client, prefix=f"{PUBLIC_NAMESPACE}/")
    store = ContentStore(MemBackend(), shared=backend)

    kuri = store.put(b"<html>the stick</html>", shared=True)
    schema, digest = kuri.split("://", 1)

    assert object_key(kuri, prefix="public/") == f"public/{schema}/{digest[:2]}/{digest[2:4]}/{digest}"
    assert client.object_exists(f"public/{schema}/{digest[:2]}/{digest[2:4]}/{digest}")


# ---- reads follow the bytes -------------------------------------------------------------------------

def test_get_and_has_FALL_BACK_to_shared_so_no_caller_needs_to_know(store, shared):
    """`shared` is a property of ONE write; every reader downstream just holds a kuri."""
    kuri = store.put(b"published bytes", shared=True)

    assert store.get(kuri) == b"published bytes"
    assert store.has(kuri) is True


def test_verify_stored_sees_a_shared_blob_so_the_ANCHOR_GATE_does_not_fail_closed(store):
    """A public leaf's kuri is filed as an arikuri like any other, and the anchor paths refuse to attest a
    kuri whose blob they cannot see. Probing only the book's own namespace would make every anchor of a
    published leaf refuse bytes that are durably stored — a gate failing closed on correct state."""
    kuri = store.put(b"published bytes", shared=True)
    assert store.verify_stored(kuri, rehash=True) is True


def test_the_fallback_fires_for_a_REAL_CLOUD_BACKEND_not_only_the_in_memory_double():
    """The test double and the production client disagreed about how absence is spelled, and the feature
    was keyed off the double's answer.

    `InMemoryObjectStore.get_object` raises `KeyError`. The real `GcsObjectStoreClient` surfaces a missing
    object as `google.api_core.exceptions.NotFound`, which is neither a `KeyError` nor a `FileNotFoundError`
    — so the fallback could never fire against a real bucket while passing every test here. The client now
    translates absence to `FileNotFoundError` at its boundary, and this test builds a `CloudObjectStoreBackend`
    as the BOOK's backend (not just as the shared target) so the miss it takes is the cloud one."""
    client = InMemoryObjectStore()
    book = CloudObjectStoreBackend(client, prefix="b0/")
    shared_backend = CloudObjectStoreBackend(client, prefix=f"{PUBLIC_NAMESPACE}/")
    store = ContentStore(book, shared=shared_backend)

    kuri = store.put(b"published bytes", shared=True)             # lands ONLY under public/

    assert store.get(kuri) == b"published bytes"                  # ...and the book's miss falls through
    assert store.has(kuri) is True


class ForbiddenError(Exception):
    """Stands in for `google.api_core.exceptions.Forbidden` — a 403 from a caller without
    `storage.objects.get`. Declared locally because `google` is not a dependency of this service and is
    installed in no venv in the repo, which is itself worth knowing: the real GCS client's code paths are
    covered by nothing here (see `test_the_absence_contract_...` below)."""


def test_a_NON_ABSENCE_failure_still_propagates_verbatim(shared):
    """`get` translates only genuine absence and lets everything else propagate VERBATIM — a 403 from a
    caller without object-read, a TLS failure, a timeout. That property is load-bearing (flattening those
    into "unknown kuri" is how a permissions problem gets diagnosed for hours as a missing blob), so the
    shared fallback must not become a second way to lose it."""
    class Forbidden(MemBackend):
        def read(self, key: str) -> bytes:
            raise ForbiddenError("caller lacks storage.objects.get")

    store = ContentStore(Forbidden(), shared=shared)
    kuri = store.put(b"published bytes", shared=True)

    with pytest.raises(ForbiddenError):                           # NOT ContentError("unknown kuri")
        store.get(kuri)


def test_the_absence_contract_is_what_every_ObjectStoreClient_owes_ContentStore():
    """`ContentStore` keys BOTH its "unknown kuri" translation and its shared fallback off one signal:
    absence is `FileNotFoundError` or `KeyError`. A client that speaks a different dialect silently
    disables both. This pins the DOUBLE to the contract; the test below pins the REAL client."""
    client = InMemoryObjectStore()
    with pytest.raises((FileNotFoundError, KeyError)):
        client.get_object("public/blake3/ab/cd/nope")


def test_the_REAL_gcs_client_translates_its_own_absence_dialect(monkeypatch):
    """The one line that was the whole defect, asserted by RUNNING it rather than by reading it.

    `GcsObjectStoreClient.get_object` used to let `google.api_core.exceptions.NotFound` escape. Nothing
    caught it: `ContentStore.get` translates only `FileNotFoundError`/`KeyError`, so the documented
    "unknown kuri" was dead in cloud mode and the shared fallback could never fire against a real bucket —
    while every test passed against `InMemoryObjectStore`, which raises `KeyError`.

    `google` is a dependency of no service here and is installed in no venv, so the module is stubbed. That
    is a real gap worth naming: without this, the fix would be pinned by nothing, which is the same shape
    as the bug."""
    import sys
    import types

    class NotFound(Exception):
        pass

    gexc = types.ModuleType("google.api_core.exceptions")
    gexc.NotFound = NotFound
    api_core = types.ModuleType("google.api_core")
    api_core.exceptions = gexc
    google = types.ModuleType("google")
    google.api_core = api_core
    for name, mod in (("google", google), ("google.api_core", api_core),
                      ("google.api_core.exceptions", gexc)):
        monkeypatch.setitem(sys.modules, name, mod)

    class MissingBlob:
        def download_as_bytes(self, timeout=None):
            raise NotFound("404 no such object")

    from content.cloud_store import GcsObjectStoreClient
    client = object.__new__(GcsObjectStoreClient)          # no bucket, no creds, no network
    client._bucket = types.SimpleNamespace(blob=lambda key: MissingBlob())
    client._timeout = 5

    with pytest.raises(FileNotFoundError):                 # NOT NotFound
        client.get_object("public/blake3/ab/cd/nope")


def test_a_kuri_in_NEITHER_namespace_is_still_an_unknown_kuri(store):
    absent = "blake3://" + "0" * 64
    with pytest.raises(ContentError, match="unknown kuri"):
        store.get(absent)


# ---- retraction is un-linking ------------------------------------------------------------------------

def test_delete_NEVER_reaches_into_the_shared_namespace(store, shared):
    """Objects there are shared and deduped, so no single book can know whether deleting one is safe — and
    the reference count that would answer it does not exist. Removing a published work therefore means
    dropping the entry that reaches it, and the terms promise exactly that: removal of reachability and
    effort, never erasure. A `delete` that quietly worked here would make the terms a lie in the one
    direction that cannot be walked back."""
    kuri = store.put(b"published bytes", shared=True)

    store.delete(kuri)                                            # idempotent no-op against the book's own

    assert kuri in shared.blobs
    assert store.get(kuri) == b"published bytes"


# ---- the CONSUMERS, which is where the reachability breaks would have shown up ------------------------

def test_the_LEAF_PRESENCE_CHECK_that_gates_a_refresh_sees_a_published_leaf(store, shared):
    """`index_refresh._verify_leaves_present` probes every anchored leaf with `store.has()` and raises
    `RefreshIntegrityError(kind='missing_leaf')` when one is absent — which files an integrity alarm and
    halts that book's projection refresh. A store built without the shared namespace answers False for
    every published leaf, so ONE published reel would report data loss and stop the refresh, on entirely
    correct state. This is the assertion that ties `has()` to the caller that acts on it."""
    from content import index_refresh

    kuri = store.put(b"published bytes", shared=True)
    sealed = store.put(b"an ordinary sealed leaf")

    root = "blake3://" + "a" * 64
    assert index_refresh._verify_leaves_present(store, root, [kuri, sealed]) is None   # no raise

    blind = ContentStore(MemBackend())                            # the same store WITHOUT the namespace
    with pytest.raises(index_refresh.RefreshIntegrityError) as caught:
        index_refresh._verify_leaves_present(blind, root, [kuri])
    assert caught.value.kind == "missing_leaf"


def test_copy_missing_to_a_master_does_NOT_re_home_a_published_blob(shared):
    """The master write-gate mirrors an anchor's closure to the store of record before attesting. The
    shared namespace is ONE bucket for the whole deployment, so a published blob is already at its final
    address — a master that could not see it would re-put it into its own per-book namespace, quietly
    un-publishing exactly the bytes the gate was asked to make durable."""
    from content.replicate import copy_missing

    src_own, dst_own = MemBackend(), MemBackend()
    src = ContentStore(src_own, shared=shared)
    dst = ContentStore(dst_own, shared=shared)                     # master, SAME shared namespace

    kuri = src.put(b"published bytes", shared=True)
    copied = copy_missing(src, dst, [kuri])

    assert copied == []                                           # already present where it belongs
    assert kuri not in dst_own.blobs                              # and NOT re-homed per-book
    assert dst.get(kuri) == b"published bytes"
