"""The routing guard (I-ROUTE): the LOUD wrong-index answer that makes multi-index scale-out safe.

A channel's `channel_config` (published PLAINTEXT to its on-chain `functional_metadata` —
`physical.channel_config`) names the ONE index endpoint its books bind to. Until now nothing consumed
that binding on the serving side: an index asked about a book whose channel moved elsewhere fell through
to the uniform 403 — indistinguishable from an ACL denial, so a mis-routed client could never learn it
was simply asking the wrong index. This module is the index-side half of the fix: before the ACL gate,
classify "do I serve this book's channel?", and when the answer is no, raise `MisdirectedBook` naming
the endpoint that DOES (the app layer turns it into HTTP 421 Misdirected Request).

Disclosure is safe BY CONSTRUCTION: everything in the 421 body (book→channel binding, the channel's
published `index_endpoint`) is chain-public plaintext — no ACL membership, no path existence, nothing
`authz.py`'s uniform-denial invariant protects. The check runs BEFORE `AuthorizingResolver`, so for
every channel this index DOES serve the response surface is byte-identical to before (403, no leak of
why); the guard only ever ADDS a signal for channels that are provably someone else's.

Fail-open FOR ROUTING ONLY: any failure to classify (chain blip, store miss, malformed config, unbound
book) means "serve it here" — the ACL gate still runs and denies as today. A broken guard degrades to
the pre-guard behavior; it can never become a 421 storm and never bypass authorization. Verdicts are
TTL-cached (`ttl_seconds` for a clean read, `failure_ttl_seconds` for a failed one) so the routing check
adds no per-request chain reads.

The guard reads the LIVE chain map (`mnembook.channel_for_book`), deliberately NOT the custodian-scoped
ACL table: the table returns None for exactly the out-of-scope books this guard must classify, and it
can never name the correct endpoint. Wired only when the runtime knows its own advertised endpoint
(`INDEX_PUBLIC_ENDPOINT`) — a single-index deployment that never sets it (or never publishes endpoint
overrides) gets zero behavior change.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

DEFAULT_TTL_SECONDS = 60.0          # a clean verdict: re-read the published config once a minute
DEFAULT_FAILURE_TTL_SECONDS = 15.0  # a failed classify: retry soon (chain blip / not-yet-bound book)
_CACHE_CAP = 10_000                 # defensive bound; book→verdict entries are tiny


class MisdirectedBook(Exception):
    """This index does not serve the book's channel; the channel's published `channel_config` names who
    does. Carries only chain-public routing facts (the app layer serializes them into the 421 body)."""

    def __init__(self, book_uuid: str, channel_id: int, index_endpoint: str,
                 media_endpoint: Optional[str] = None):
        super().__init__(f"book {book_uuid} (channel {channel_id}) is served by {index_endpoint}")
        self.book_uuid = book_uuid
        self.channel_id = channel_id
        self.index_endpoint = index_endpoint
        self.media_endpoint = media_endpoint


def normalize_endpoint(url: str) -> str:
    """Canonical form for endpoint EQUALITY (is the published endpoint me?): lowercase scheme+host,
    strip the scheme's default port (:80 / :443), strip any trailing slash. `https://Index-A.example:443/`
    and `https://index-a.example` are the same endpoint; a differing path prefix is not."""
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.netloc:
        # not URL-shaped (host:port, bare host) — compare case-folded, sans trailing slash
        return url.strip().rstrip("/").lower()
    host = parts.hostname or ""
    port = parts.port
    default = {"http": 80, "https": 443}.get(parts.scheme.lower())
    netloc = host.lower() if port is None or port == default else f"{host.lower()}:{port}"
    return f"{parts.scheme.lower()}://{netloc}{parts.path.rstrip('/')}"


class RoutingGuard:
    """`check(book_uuid)` → return (served here) or raise `MisdirectedBook` (someone else's channel).

    `store_factory(book_uuid)` returns a content store that can resolve the channel's published config
    bytes — they live PLAINTEXT at the book's prefix of the deployment's content bucket (the
    `publish_channel_config` write path), which is why the factory is book-keyed. `mnembook` is the
    LIVE chain client (`channel_for_book` + `channel_functional_metadata`), never the scoped ACL table."""

    def __init__(self, *, self_endpoint: str, mnembook: Any,
                 store_factory: Callable[[str], Any],
                 ttl_seconds: float = DEFAULT_TTL_SECONDS,
                 failure_ttl_seconds: float = DEFAULT_FAILURE_TTL_SECONDS,
                 clock: Callable[[], float] = time.time):
        self._self = normalize_endpoint(self_endpoint)
        self._mnembook = mnembook
        self._store_factory = store_factory
        self._ttl = ttl_seconds
        self._failure_ttl = failure_ttl_seconds
        self._clock = clock
        # book_uuid -> (facts, expires_at, whether it was a clean read of a bound book); facts is None (served here) or the misdirect triple
        # (channel_id, index_endpoint, media_endpoint). FACTS, not an exception instance: a fresh
        # MisdirectedBook is raised per request (re-raising one cached instance chains a traceback
        # frame per raise). The lock covers every cache read/write/prune — uvicorn runs sync handlers
        # on a threadpool, and an unlocked prune-while-insert is a RuntimeError → 500, which would
        # break the guard's never-500 contract. Classify (chain + store I/O) runs OUTSIDE the lock;
        # a raced duplicate classify is harmless (last write wins, same chain-public answer).
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[Optional[tuple[int, str, Optional[str]]], float, bool]] = {}

    def cached(self, book_uuid: str) -> tuple:
        """`(True, facts)` when a verdict stands, without any chain or store read; else `(False, None)`. `facts` is
        None (served here) or `(channel_id, index_endpoint, media_endpoint)`."""
        with self._lock:
            got = self._cache.get(book_uuid)
            return (True, got[0]) if got is not None and self._clock() < got[1] else (False, None)

    def check(self, book_uuid: str) -> None:
        now = self._clock()
        with self._lock:
            cached = self._cache.get(book_uuid)
            hit = cached is not None and now < cached[1]
            facts = cached[0] if hit else None
        if not hit:
            facts, ttl, bound = self._classify(book_uuid)
            with self._lock:
                if len(self._cache) >= _CACHE_CAP:
                    self._prune(now)
                self._cache[book_uuid] = (facts, now + ttl, bound)
        if facts is not None:
            raise MisdirectedBook(book_uuid, *facts)

    def _classify(self, book_uuid: str) -> tuple[Optional[tuple[int, str, Optional[str]]], float, bool]:
        """One routing read: live chain binding → published config → endpoint comparison. Returns the
        misdirect facts (or None = served here) + the ttl to cache them for + whether the book was cleanly read as
        bound to a channel (what `_prune` keeps). ANY failure (including a
        book with no on-chain channel binding yet) is "served here" on the SHORT ttl — fail-open for
        routing, the ACL gate still decides."""
        try:
            channel_id = self._mnembook.channel_for_book(book_uuid)
            if channel_id is None:
                return None, self._failure_ttl, False   # unbound / pre-upgrade book: today's behavior
            # lazy: `physical` is a sibling service (mirrors the runtime's lazy physical imports)
            from physical.channel_config import read_channel_config
            cfg = read_channel_config(self._mnembook, self._store_factory(book_uuid), channel_id)
            if not cfg:
                return None, self._ttl, True            # no published policy: every index serves it
            endpoint = cfg.get("index_endpoint")
            if not endpoint or normalize_endpoint(endpoint) == self._self:
                return None, self._ttl, True            # no override, or the override IS me
            return (channel_id, endpoint, cfg.get("media_endpoint")), self._ttl, True
        except Exception:  # noqa: BLE001 — a routing-classify failure must never deny or 500; serve.
            return None, self._failure_ttl, False

    def _prune(self, now: float) -> None:
        """Drop expired verdicts, then those of books bound to no channel (anyone can ask about any number of made-up
        books, and must not push out the real ones); if everything is live (cap of distinct hot books), reset — a
        re-read of chain-public config beats unbounded growth. Caller holds `self._lock`."""
        live = {b: v for b, v in self._cache.items() if now < v[1]}
        if len(live) >= _CACHE_CAP:
            live = {b: v for b, v in live.items() if v[2]}
        self._cache = live if len(live) < _CACHE_CAP else {}
