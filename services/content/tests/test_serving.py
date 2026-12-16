"""Slice S1: serving/relay layer. The stable permalink resolves path → kuri → bytes (store mode)
or a relay URL (relay mode), via an injected index + a real content store."""
import pytest

from content.serving import ContentServer, NotFound, SourceOffline
from content.store import ContentStore, LocalDirBackend, blake3_kuri


class FakeIndex:
    def __init__(self, mapping=None):
        self.mapping = mapping or {}  # (book_uuid, path) -> kuri

    def kuri_for(self, book_uuid, path):
        return self.mapping.get((book_uuid, path))


class FakeRelay:
    def __init__(self, locations=None):
        self.locations = locations or {}  # kuri -> url

    def locate(self, kuri):
        return self.locations.get(kuri)


def server(tmp_path, index=None, relay=None):
    return ContentServer(ContentStore(LocalDirBackend(tmp_path)), index or FakeIndex(), relay=relay)


def test_permalink_is_stable_and_backend_independent(tmp_path):
    s = server(tmp_path)
    assert s.permalink("BK9", "docs/a.txt") == "http://localhost:8066/BK9/objects/docs/a.txt"
    assert s.permalink("BK9", "/docs/a.txt") == "http://localhost:8066/BK9/objects/docs/a.txt"


def test_parse_permalink_round_trips(tmp_path):
    s = server(tmp_path)
    url = s.permalink("BK9", "docs/a.txt")
    assert s.parse_permalink(url) == ("BK9", "docs/a.txt")
    # origin/scheme tolerant
    assert s.parse_permalink("localhost:8066/BK9/objects/x/y") == ("BK9", "x/y")
    assert s.parse_permalink("https://yettagam.example/BK9/objects/z") == ("BK9", "z")


def test_identity_is_the_chain_qualified_portable_form_and_round_trips(tmp_path):
    s = server(tmp_path)
    G = "0x959a27acba89"   # the chain's genesis hash (its permanent, verifiable identity)
    # canonical identity is CHAIN-QUALIFIED → mnem://<genesis>/<bookUUID>/objects/<path|kuri>
    assert s.identity("BK9", "docs/a.txt", chain_id=G) == f"mnem://{G}/BK9/objects/docs/a.txt"
    assert s.identity("BK9", "/docs/a.txt", chain_id=G) == f"mnem://{G}/BK9/objects/docs/a.txt"
    kuri = "blake3://" + "a" * 64
    assert s.identity("BK9", kuri, chain_id=G) == f"mnem://{G}/BK9/objects/{kuri}"
    # parse_identity decodes (chain_id, bookUUID, path)
    assert s.parse_identity(s.identity("BK9", "docs/a.txt", chain_id=G)) == (G, "BK9", "docs/a.txt")


def test_parse_permalink_rejects_non_permalink(tmp_path):
    with pytest.raises(NotFound):
        server(tmp_path).parse_permalink("http://localhost:8066/BK9/no-objects-here")


def test_resolve_and_serve_from_store(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    kuri = store.put(b"sealed-or-plain bytes")
    s = ContentServer(store, FakeIndex({("BK", "a/b.dat"): kuri}))
    assert s.resolve("BK", "a/b.dat") == kuri
    assert s.serve("BK", "a/b.dat") == b"sealed-or-plain bytes"


def test_resolve_unmapped_path_raises(tmp_path):
    with pytest.raises(NotFound):
        server(tmp_path, index=FakeIndex()).resolve("BK", "missing")


def test_serve_by_kuri_bypasses_the_index(tmp_path):
    """R1 (arch §6.1): a literal kuri after /objects/ is served verbatim — no index lookup. This is how
    a fresh node walks the tree (fetch folder yObjs BY KURI) before it has any path projection."""
    store = ContentStore(LocalDirBackend(tmp_path))
    kuri = store.put(b"a folder yObj or leaf, fetched by kuri")
    s = ContentServer(store, FakeIndex())                 # EMPTY index — no path mappings at all
    assert s.resolve("BK", kuri) == kuri                  # kuri passes through, index untouched
    assert s.serve("BK", kuri) == b"a folder yObj or leaf, fetched by kuri"


def test_serve_by_kuri_for_an_unheld_kuri_raises(tmp_path):
    # a kuri the local store doesn't hold → NotFound (R2 then fetches it from a remote host)
    s = server(tmp_path, index=FakeIndex())
    with pytest.raises(NotFound):
        s.serve("BK", "blake3://" + "ab" * 32)


def test_serve_when_kuri_not_held_locally_raises(tmp_path):
    # index points at a kuri the store does not hold (e.g. unsynced / remote-only)
    s = server(tmp_path, index=FakeIndex({("BK", "p"): "blake3://" + "ab" * 32}))
    with pytest.raises(NotFound):
        s.serve("BK", "p")


def test_relay_target_returns_remote_url(tmp_path):
    kuri = "blake3://" + "cd" * 32
    s = server(tmp_path, index=FakeIndex({("BK", "p"): kuri}),
               relay=FakeRelay({kuri: "https://signed.example/gcs/blob?sig=…"}))
    assert s.relay_target("BK", "p") == "https://signed.example/gcs/blob?sig=…"


def test_relay_target_without_relay_or_location_raises(tmp_path):
    s = server(tmp_path, index=FakeIndex({("BK", "p"): "blake3://" + "ef" * 32}))  # no relay configured
    with pytest.raises(NotFound):
        s.relay_target("BK", "p")


def test_indexed_but_offline_is_distinct_from_not_indexed(tmp_path):
    """R6 (arch §7): a resolved kuri with no reachable source → SourceOffline (the deep-archive read
    result), carrying the kuri + the hosts tried. An unindexed path → plain NotFound. The reader can tell
    'exists, source offline' from 'no such thing'."""
    store = ContentStore(LocalDirBackend(tmp_path))
    kuri = blake3_kuri(b"cold bytes that live only on an unplugged disk")
    s = ContentServer(store, FakeIndex({("BK", "archive/big.iso"): kuri}))  # indexed, but the bytes aren't here
    with pytest.raises(SourceOffline) as exc:
        s.serve("BK", "archive/big.iso")
    assert exc.value.kuri == kuri
    # not-indexed is a plain NotFound and NOT a SourceOffline (the two are distinguishable)
    with pytest.raises(NotFound) as miss:
        s.serve("BK", "no/such/path")
    assert not isinstance(miss.value, SourceOffline)


def test_source_offline_carries_the_offline_hosts_it_tried(tmp_path):
    from content.remote import ReadThroughCache
    store = ContentStore(LocalDirBackend(tmp_path))
    kuri = blake3_kuri(b"on drive X, currently offline")

    def all_offline(url):
        raise ConnectionError("host unreachable")

    cache = ReadThroughCache(store, hosts_for=lambda b: ["http://disk-x:8066"], http_get=all_offline)
    s = ContentServer(store, FakeIndex({("BK", "p"): kuri}), fetcher=cache)
    with pytest.raises(SourceOffline) as exc:
        s.serve("BK", "p")
    assert exc.value.kuri == kuri
    assert exc.value.hosts == ["http://disk-x:8066"]   # "exists on this host, currently offline"


def test_files_path_serves_by_kuri_without_the_index(tmp_path):
    """A2: a `files/blake3/<ab>/<cd>/<hash>.ydata` path encodes the kuri — served directly, no index."""
    from content.files import files_path
    store = ContentStore(LocalDirBackend(tmp_path))
    kuri = store.put(b"sealed media bytes")
    s = ContentServer(store, FakeIndex())                 # EMPTY index
    fp = files_path(kuri)
    assert s.resolve("BK", fp) == kuri                    # kuri parsed out of the path
    assert s.serve("BK", fp) == b"sealed media bytes"


def test_files_path_resolves_per_book_store_cross_book(tmp_path):
    """A shortcut's ypath names the CONTENT book; serving /<content_book>/files/... reads that book's
    store via the per-book `store_for(book_uuid)` factory — content lives once, referenced cross-channel."""
    from content.files import files_path
    content_store = ContentStore(LocalDirBackend(tmp_path / "content"))
    index_store = ContentStore(LocalDirBackend(tmp_path / "index"))
    kuri = content_store.put(b"the only copy of the bytes")
    stores = {"CONTENT": content_store, "INDEX": index_store}
    s = ContentServer(lambda b: stores[b], FakeIndex())   # per-book store factory
    fp = files_path(kuri)
    # the bytes live only in CONTENT; serving them at the content book works, at the index book is offline
    assert s.serve("CONTENT", fp) == b"the only copy of the bytes"
    with pytest.raises(SourceOffline):
        s.serve("INDEX", fp)


def test_qr_scan_resolution_end_to_end(tmp_path):
    """A QR encodes the permalink; scanning → parse → serve returns the content."""
    store = ContentStore(LocalDirBackend(tmp_path))
    kuri = store.put(b"the content behind the QR")
    s = ContentServer(store, FakeIndex({("BKQR", "assets/disk-1.yobj"): kuri}))
    url = s.permalink("BKQR", "assets/disk-1.yobj")     # what the QR encodes
    book, path = s.parse_permalink(url)                  # scanner decodes
    assert s.serve(book, path) == b"the content behind the QR"
