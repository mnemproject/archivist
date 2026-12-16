"""The routing guard (I-ROUTE): the LOUD wrong-index 421 that makes multi-index scale-out safe.

`RoutingGuard.check(book)` reads the LIVE chain binding (`channel_for_book`) → the channel's published
PUBLIC `channel_config` (`read_channel_config` off `functional_metadata`) → compares its `index_endpoint`
to this index's own advertised endpoint. Same endpoint (or no binding / no config / no override) → serve
(the ACL gate still decides). A DIFFERENT endpoint → raise `MisdirectedBook` (→ HTTP 421). Fail-open FOR
ROUTING ONLY: any classify failure serves (never a 421 storm, never an authz bypass). Verdicts are
TTL-cached (`ttl_seconds` clean, shorter `failure_ttl_seconds` on a failed classify).

`physical.channel_config` is importable in the index venv (verified), so these tests publish REAL public
config bytes via `build_channel_config` + the `_public_bytes` canonical-JSON form the guard's lazy
`read_channel_config` parses — no `sys.modules` stub needed.
"""
import json

import pytest

from index.routing import (DEFAULT_FAILURE_TTL_SECONDS, DEFAULT_TTL_SECONDS, MisdirectedBook,
                           RoutingGuard, normalize_endpoint)
from physical.channel_config import build_channel_config

BOOK = "BK-uuid"
CHANNEL = 7
SELF = "https://index-a.example"


# ---- fakes: the LIVE chain surface + a dict-backed content store (get/put) ---------------------------

class FakeMnembook:
    """The two chain reads the guard makes: `channel_for_book` (the on-chain BookUuidToChannel reverse)
    and `channel_functional_metadata` (the published-config pointer). Either can be told to RAISE, to
    prove the fail-open contract."""

    def __init__(self, *, channel_of=None, functional_metadata=None,
                 raise_channel_for_book=False):
        self._channel_of = channel_of or {}          # {book_uuid: channel}
        self._fm = functional_metadata or {}         # {channel: config_kuri}
        self._raise_channel_for_book = raise_channel_for_book

    def channel_for_book(self, book_uuid):
        if self._raise_channel_for_book:
            raise RuntimeError("chain blip")
        return self._channel_of.get(book_uuid)

    def channel_functional_metadata(self, channel_id):
        return self._fm.get(channel_id)


class FakeStore:
    """The book's content store — the guard resolves the public config bytes through `get(kuri)`. `put`
    mirrors `publish_channel_config`'s content-addressed write; a store can be told to RAISE on get."""

    def __init__(self, *, raise_on_get=False):
        self._data: dict[str, bytes] = {}
        self._raise_on_get = raise_on_get

    def put(self, data: bytes) -> str:
        kuri = f"blake3://{len(self._data)}-{len(data)}"
        self._data[kuri] = bytes(data)
        return kuri

    def get(self, kuri: str) -> bytes:
        if self._raise_on_get:
            raise RuntimeError("store miss")
        return self._data[kuri]


def _public_bytes(cfg: dict) -> bytes:
    """The exact wire form `publish_channel_config` writes (canonical JSON, plaintext/public)."""
    return json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _publish(store: FakeStore, mnembook: FakeMnembook, channel: int, cfg: dict) -> str:
    """Publish a config the way `publish_channel_config` does: content into the store, pointer on the
    channel's functional_metadata. Returns the config kuri."""
    kuri = store.put(_public_bytes(cfg))
    mnembook._fm[channel] = kuri
    return kuri


def _guard(store, mnembook, *, self_endpoint=SELF, clock=None, **kw):
    """A guard over ONE book's store (the factory always returns this store — these tests classify a
    single book at a time)."""
    kw.setdefault("ttl_seconds", DEFAULT_TTL_SECONDS)
    kw.setdefault("failure_ttl_seconds", DEFAULT_FAILURE_TTL_SECONDS)
    if clock is not None:
        kw["clock"] = clock
    return RoutingGuard(self_endpoint=self_endpoint, mnembook=mnembook,
                        store_factory=lambda book: store, **kw)


# ---- normalize_endpoint (the equality canonicalization) ----------------------------------------------

def test_normalize_endpoint_canonicalizes_url_shaped():
    # lowercase scheme+host, strip the default port, strip a trailing slash — all one endpoint
    canon = normalize_endpoint("https://index-a.example")
    assert normalize_endpoint("https://Index-A.example:443/") == canon
    assert normalize_endpoint("HTTPS://INDEX-A.EXAMPLE/") == canon
    assert normalize_endpoint("https://index-a.example:443") == canon
    # http default port 80 strips too
    assert normalize_endpoint("http://h.example:80") == normalize_endpoint("http://H.example/")
    # a differing path prefix is NOT the same endpoint
    assert normalize_endpoint("https://index-a.example/idx") != canon
    # a non-default port is preserved
    assert normalize_endpoint("https://index-a.example:8443") != canon


def test_normalize_endpoint_bare_host_port_strings():
    # not URL-shaped (no scheme) — case-folded + trailing-slash-stripped, compared as-is
    assert normalize_endpoint("Index-A.example:8067/") == "index-a.example:8067"
    assert normalize_endpoint("HOST") == "host"


# ---- misdirected: the published endpoint is provably someone else's ----------------------------------

def test_misdirected_raises_with_all_routing_facts():
    store = FakeStore()
    mnembook = FakeMnembook(channel_of={BOOK: CHANNEL})
    cfg = build_channel_config(BOOK, CHANNEL, index_endpoint="https://index-b.example",
                               media_endpoint="https://media-b.example")
    _publish(store, mnembook, CHANNEL, cfg)
    guard = _guard(store, mnembook, self_endpoint="https://index-a.example")

    with pytest.raises(MisdirectedBook) as ei:
        guard.check(BOOK)
    exc = ei.value
    assert exc.book_uuid == BOOK
    assert exc.channel_id == CHANNEL
    assert exc.index_endpoint == "https://index-b.example"
    assert exc.media_endpoint == "https://media-b.example"


def test_misdirected_media_endpoint_is_none_when_config_omits_it():
    store = FakeStore()
    mnembook = FakeMnembook(channel_of={BOOK: CHANNEL})
    _publish(store, mnembook, CHANNEL,
             build_channel_config(BOOK, CHANNEL, index_endpoint="https://index-b.example"))
    with pytest.raises(MisdirectedBook) as ei:
        _guard(store, mnembook).check(BOOK)
    assert ei.value.media_endpoint is None


# ---- served: every no-misdirect classification path -------------------------------------------------

def test_served_when_book_has_no_on_chain_channel():
    # unbound / pre-upgrade book: channel_for_book returns None → serve (today's behavior, short ttl)
    store = FakeStore()
    mnembook = FakeMnembook(channel_of={})            # BOOK not bound
    _guard(store, mnembook).check(BOOK)               # no raise


def test_served_when_no_published_functional_metadata():
    # bound, but no config published (read_channel_config → None) → every index serves it
    store = FakeStore()
    mnembook = FakeMnembook(channel_of={BOOK: CHANNEL}, functional_metadata={})
    _guard(store, mnembook).check(BOOK)               # no raise


def test_served_when_config_has_no_index_endpoint():
    # a published config with NO index_endpoint override → no data gate → serve
    store = FakeStore()
    mnembook = FakeMnembook(channel_of={BOOK: CHANNEL})
    _publish(store, mnembook, CHANNEL, build_channel_config(BOOK, CHANNEL))   # no index_endpoint
    _guard(store, mnembook).check(BOOK)               # no raise


@pytest.mark.parametrize("published, self_endpoint", [
    ("https://index-a.example/", "https://index-a.example"),       # trailing slash
    ("https://Index-A.Example", "https://index-a.example"),        # case
    ("https://index-a.example:443", "https://index-a.example"),    # :443-on-https default port
])
def test_served_when_published_endpoint_equals_self_modulo_normalization(published, self_endpoint):
    # the override IS me (up to canonicalization) → serve, no 421
    store = FakeStore()
    mnembook = FakeMnembook(channel_of={BOOK: CHANNEL})
    _publish(store, mnembook, CHANNEL,
             build_channel_config(BOOK, CHANNEL, index_endpoint=published))
    _guard(store, mnembook, self_endpoint=self_endpoint).check(BOOK)   # no raise


# ---- fail-open FOR ROUTING ONLY: any classify failure serves ----------------------------------------

def test_fail_open_when_store_get_raises():
    # the config pointer resolves but the store read blows up → serve (the ACL gate still decides)
    store = FakeStore(raise_on_get=True)
    mnembook = FakeMnembook(channel_of={BOOK: CHANNEL})
    _publish(store, mnembook, CHANNEL,
             build_channel_config(BOOK, CHANNEL, index_endpoint="https://index-b.example"))
    _guard(store, mnembook).check(BOOK)               # no raise despite a would-be misdirect


def test_fail_open_when_channel_for_book_raises():
    # a chain blip on the binding read → serve, never a 500 / 421
    store = FakeStore()
    mnembook = FakeMnembook(raise_channel_for_book=True)
    _guard(store, mnembook).check(BOOK)               # no raise


def test_fail_open_when_config_bytes_are_not_a_channel_config():
    # functional_metadata points at bytes that aren't a valid channel_config yObj
    # (read_channel_config raises ChannelConfigError) → serve, don't hand back untyped policy as a 421
    store = FakeStore()
    mnembook = FakeMnembook(channel_of={BOOK: CHANNEL})
    bogus_kuri = store.put(b'{"not":"a channel_config"}')
    mnembook._fm[CHANNEL] = bogus_kuri
    _guard(store, mnembook).check(BOOK)               # no raise


# ---- TTL caching: a verdict is replayed from cache until it expires ----------------------------------

class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_misdirect_verdict_is_cached_until_ttl_then_re_reads():
    clock = _Clock(1000.0)
    store = FakeStore()
    mnembook = FakeMnembook(channel_of={BOOK: CHANNEL})
    # published pointing at index-b → misdirected
    _publish(store, mnembook, CHANNEL,
             build_channel_config(BOOK, CHANNEL, index_endpoint="https://index-b.example"))
    guard = _guard(store, mnembook, self_endpoint=SELF, clock=clock, ttl_seconds=60.0)

    with pytest.raises(MisdirectedBook):
        guard.check(BOOK)

    # re-route to US on chain, but WITHIN the ttl the cached 421 verdict is replayed (no re-read)
    _publish(store, mnembook, CHANNEL,
             build_channel_config(BOOK, CHANNEL, index_endpoint=SELF))
    clock.t = 1000.0 + 59.0
    with pytest.raises(MisdirectedBook):
        guard.check(BOOK)

    # past the ttl the new config is read — the verdict flips to served
    clock.t = 1000.0 + 61.0
    guard.check(BOOK)                                 # no raise


def test_failure_verdict_uses_the_shorter_failure_ttl():
    clock = _Clock(1000.0)
    store = FakeStore()
    # start UNBOUND (channel_for_book None) — a failure-class verdict cached on the SHORT ttl
    mnembook = FakeMnembook(channel_of={})
    guard = _guard(store, mnembook, self_endpoint=SELF, clock=clock,
                   ttl_seconds=60.0, failure_ttl_seconds=15.0)
    guard.check(BOOK)                                 # served (failure-class), cached 15s

    # now the book gets bound + a misdirecting config published
    mnembook._channel_of[BOOK] = CHANNEL
    _publish(store, mnembook, CHANNEL,
             build_channel_config(BOOK, CHANNEL, index_endpoint="https://index-b.example"))

    # still within the SHORT failure ttl → cached "served" replayed (proves it was the 15s ttl, not 60s)
    clock.t = 1000.0 + 14.0
    guard.check(BOOK)                                 # no raise

    # past the failure ttl → re-classify against the new config → now misdirected
    clock.t = 1000.0 + 16.0
    with pytest.raises(MisdirectedBook):
        guard.check(BOOK)


def test_clean_served_verdict_survives_a_config_mutation_within_ttl():
    # a CLEAN (served) verdict is cached on the LONG ttl too — mutating the config mid-ttl doesn't flip it
    clock = _Clock(1000.0)
    store = FakeStore()
    mnembook = FakeMnembook(channel_of={BOOK: CHANNEL})
    _publish(store, mnembook, CHANNEL,
             build_channel_config(BOOK, CHANNEL, index_endpoint=SELF))    # served
    guard = _guard(store, mnembook, self_endpoint=SELF, clock=clock, ttl_seconds=60.0)
    guard.check(BOOK)                                 # served, cached 60s

    _publish(store, mnembook, CHANNEL,
             build_channel_config(BOOK, CHANNEL, index_endpoint="https://index-b.example"))
    clock.t = 1000.0 + 59.0
    guard.check(BOOK)                                 # cached served replayed, no raise
    clock.t = 1000.0 + 61.0
    with pytest.raises(MisdirectedBook):              # ttl expired → re-read → misdirected
        guard.check(BOOK)


# ---- the concurrency contract (reviewer F1/F2): never-500 under threadpool load ----------------------

def test_concurrent_checks_at_cache_cap_never_error(monkeypatch):
    """uvicorn serves sync handlers on a threadpool, so `check` races against itself. At the cache cap
    the insert path prunes while other threads insert — unlocked, that is a RuntimeError (dict changed
    size during iteration) escaping as a 500. The guard's lock makes it a non-event; this hammers the
    prune+insert window with a tiny cap so the race is hit constantly."""
    import concurrent.futures

    from index import routing as routing_mod
    monkeypatch.setattr(routing_mod, "_CACHE_CAP", 8)

    store = FakeStore()
    books = {f"BK-{i}": CHANNEL for i in range(400)}
    mnembook = FakeMnembook(channel_of=books)
    _publish(store, mnembook, CHANNEL, build_channel_config("BK-0", CHANNEL, index_endpoint=SELF))
    guard = _guard(store, mnembook, self_endpoint=SELF)

    def hammer(book):
        guard.check(book)          # every book is served (endpoint == self); must NEVER raise
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(hammer, list(books) * 4))
    assert all(results)


def test_cache_hit_raises_a_fresh_exception_instance():
    """The cache stores misdirect FACTS, not the exception — re-raising one cached instance chains a
    traceback frame per raise (unbounded retention on a hot foreign book). Two hits must yield two
    distinct instances carrying the same facts."""
    store = FakeStore()
    mnembook = FakeMnembook(channel_of={BOOK: CHANNEL})
    _publish(store, mnembook, CHANNEL,
             build_channel_config(BOOK, CHANNEL, index_endpoint="https://index-b.example"))
    guard = _guard(store, mnembook, self_endpoint=SELF)

    with pytest.raises(MisdirectedBook) as first:
        guard.check(BOOK)
    with pytest.raises(MisdirectedBook) as second:       # cache hit — replayed facts, fresh instance
        guard.check(BOOK)
    assert first.value is not second.value
    assert (second.value.book_uuid, second.value.channel_id, second.value.index_endpoint) == \
           (first.value.book_uuid, first.value.channel_id, first.value.index_endpoint)
