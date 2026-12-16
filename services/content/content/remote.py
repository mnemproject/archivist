"""R2 (arch §6.2-6.3) — the reach-tier remote backend / read-through cache.

On a local miss the gateway fetches a kuri **from a reachable host**, in reach-tier order
(self → LAN → public), via that host's R1 serve-by-kuri endpoint (`<host>/<book>/objects/<kuri>`),
**re-hashes to verify** (content-addressing ⇒ any host's copy is interchangeable + a corrupt/substituted
blob is rejected), and **writes it through** to the local store — so the offline copy accretes as reads
happen, and there is never any cache invalidation (the kuri *is* the content).

Decoupling: the reach-tier host list comes from on-chain discovery (`mnembook.candidate_hosts`), but the
content layer must not depend on mnembook — so the host list arrives via an injected `hosts_for(book)`
callable, and the transport via an injected `http_get(url)` callable. The bootstrap wires those to
`candidate_hosts` + a real HTTP client; R3 enriches `http_get` to sign the request (cross-node auth).
"""
from __future__ import annotations

from typing import Callable

from .serving import SourceOffline
from .store import blake3_kuri


class ReadThroughCache:
    """Fetch-by-kuri over reach-tier hosts, verify, cache. `store` is a single ContentStore or a
    `book_uuid -> store` factory (per-book namespacing). `hosts_for(book_uuid)` returns host base URLs in
    reach-tier order. `http_get(url) -> bytes` performs the fetch and **raises** on miss/unreachable/error
    (its exception type is irrelevant — any failure just falls through to the next host)."""

    def __init__(self, store, hosts_for: Callable[[str], list], http_get: Callable[[str], bytes]):
        self._store_for = store if callable(store) else (lambda _b: store)
        self._hosts_for = hosts_for
        self._http_get = http_get

    def fetch(self, book_uuid: str, kuri: str) -> bytes:
        store = self._store_for(book_uuid)
        if store.has(kuri):                       # self tier: a cache hit (or a pinned copy)
            return store.get(kuri)
        hosts = list(self._hosts_for(book_uuid))
        for host in hosts:                        # LAN then public, in the order discovery returns them
            url = f"{str(host).rstrip('/')}/{book_uuid}/objects/{kuri}"
            try:
                data = self._http_get(url)
            except Exception:
                continue                          # unreachable / 404 / denied → try the next host
            if blake3_kuri(data) != kuri:
                continue                          # corrupt or substituted → reject, never cache; next host
            store.put(data)                       # write-through: verified, so the cache only grows truth
            return data
        # the kuri is indexed (the caller resolved it) but no known host served it → indexed-but-offline,
        # carrying the hosts we tried so the reader can say "exists on these, currently offline"
        raise SourceOffline(kuri, hosts)
