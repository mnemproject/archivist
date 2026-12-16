"""R2: the reach-tier remote backend / read-through cache. On a local miss, fetch a kuri from a reachable
host (in reach-tier order), re-hash to verify, write-through to the local store. Content-addressing makes
every host's copy interchangeable and self-verifying."""
import pytest

from content.remote import ReadThroughCache
from content.serving import ContentServer, NotFound
from content.store import ContentStore, LocalDirBackend, blake3_kuri


class FakeIndex:
    def __init__(self, mapping=None):
        self.mapping = mapping or {}

    def kuri_for(self, book_uuid, path):
        return self.mapping.get((book_uuid, path))


def http_get_from(pages):
    """A fake transport: url -> bytes; raises (a miss) for anything not present."""
    def _get(url):
        if url not in pages:
            raise LookupError(f"404 {url}")
        return pages[url]
    return _get


def test_cache_hit_serves_locally_without_any_fetch(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    kuri = store.put(b"already here")
    called = []
    cache = ReadThroughCache(store, hosts_for=lambda b: ["http://h"],
                             http_get=lambda u: called.append(u) or b"")
    assert cache.fetch("BK", kuri) == b"already here"
    assert called == []                                   # self tier: never touched the network


def test_miss_fetches_verifies_caches_then_is_a_hit(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    data = b"a folder yObj fetched by kuri"
    kuri = blake3_kuri(data)
    url = f"http://hostB/BK/objects/{kuri}"               # the R1 serve-by-kuri endpoint
    get = http_get_from({url: data})
    calls = []
    cache = ReadThroughCache(store, hosts_for=lambda b: ["http://hostB"],
                             http_get=lambda u: calls.append(u) or get(u))
    assert cache.fetch("BK", kuri) == data                # miss → fetch → verify → cache
    assert store.has(kuri)                                # written through (the offline copy accreted)
    assert cache.fetch("BK", kuri) == data                # now a cache hit
    assert calls == [url]                                 # fetched exactly once


def test_fails_over_to_the_next_reachable_host(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    data = b"served by the second host"
    kuri = blake3_kuri(data)
    # hostB has nothing; hostC has it — reach-tier order is the host list order
    get = http_get_from({f"http://hostC/BK/objects/{kuri}": data})
    cache = ReadThroughCache(store, hosts_for=lambda b: ["http://hostB", "http://hostC"], http_get=get)
    assert cache.fetch("BK", kuri) == data


def test_corrupt_or_substituted_bytes_are_rejected_then_next_host_wins(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    data = b"the real bytes"
    kuri = blake3_kuri(data)
    # hostB returns WRONG bytes under the right URL (substitution); hostC returns the truth
    get = http_get_from({
        f"http://hostB/BK/objects/{kuri}": b"tampered!",
        f"http://hostC/BK/objects/{kuri}": data,
    })
    cache = ReadThroughCache(store, hosts_for=lambda b: ["http://hostB", "http://hostC"], http_get=get)
    assert cache.fetch("BK", kuri) == data                # re-hash mismatch on hostB → rejected → hostC
    assert store.get(kuri) == data                        # only the verified truth was cached


def test_no_host_has_it_raises(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    cache = ReadThroughCache(store, hosts_for=lambda b: ["http://hostB"], http_get=http_get_from({}))
    with pytest.raises(NotFound):
        cache.fetch("BK", blake3_kuri(b"nowhere"))


def test_content_server_falls_through_to_the_cache_on_local_miss(tmp_path):
    """The integration: serve() resolves path→kuri, misses locally, and the wired fetcher pulls it in."""
    store = ContentStore(LocalDirBackend(tmp_path))
    data = b"remote content for a logical path"
    kuri = blake3_kuri(data)
    get = http_get_from({f"http://hostB/BK/objects/{kuri}": data})
    cache = ReadThroughCache(store, hosts_for=lambda b: ["http://hostB"], http_get=get)
    server = ContentServer(store, FakeIndex({("BK", "docs/a.txt"): kuri}), fetcher=cache)
    assert server.serve("BK", "docs/a.txt") == data       # local miss → read-through → bytes
    assert store.has(kuri)                                 # cached for next time
