"""EndpointResolver — the client half of the chain-published endpoint binding + the 421 misdirect follow.

Pure-static mode (no chain client) must behave byte-for-byte like today's hardcoded endpoints; chain-backed
mode reads the published `channel_config` with the fixed precedence (override → deployment core → static)
and fails OPEN to the static merge on any blip. The 421 contract: chain-backed re-reads the chain
(authoritative — a hostile body can't redirect it), static-only follows the body hint once, never a third try.

I/O is injected: a fake `mnembook` (`channel_for_book` / `channel_functional_metadata`) + a dict store whose
`get(kuri)` returns canonical `channel_config` bytes (built with `physical.channel_config`), and an injected
clock so the TTL is exercised deterministically."""
from __future__ import annotations

import json
import threading

import pytest

from content.endpoint_resolver import (
    MISDIRECTED_STATUS, EndpointResolver, make_index_authorize, static_resolver, with_misdirect_retry)
from physical.channel_config import build_channel_config


# ---- fakes ------------------------------------------------------------------------------------------

class FakeMnembook:
    """`channel_for_book(book) -> channel_id|None` and `channel_functional_metadata(channel) -> kuri|None`,
    the only two chain reads the resolver makes (via physical.channel_config.read_channel_config)."""

    def __init__(self, *, channel_for_book=None, functional_metadata=None):
        self._chan = dict(channel_for_book or {})
        self._fm = dict(functional_metadata or {})   # channel_id -> kuri

    def channel_for_book(self, book_uuid):
        return self._chan.get(book_uuid)

    def channel_functional_metadata(self, channel_id):
        return self._fm.get(channel_id)


class DictStore:
    """A kuri->bytes store; `get(kuri)` returns the published config bytes. `raise_on_get` makes it blow up
    (the chain/store-blip fail-open path)."""

    def __init__(self, raise_on_get=False):
        self.blobs: dict[str, bytes] = {}
        self.raise_on_get = raise_on_get

    def put(self, kuri: str, data: bytes) -> None:
        self.blobs[kuri] = bytes(data)

    def get(self, kuri):
        if self.raise_on_get:
            raise RuntimeError("store blip")
        return self.blobs[kuri]


def _config_bytes(book, channel, *, index=None, media=None):
    cfg = build_channel_config(book, channel, index_endpoint=index, media_endpoint=media)
    return json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _chain_backed(book, channel, *, index=None, media=None, kuri="blake3://cfg", store=None,
                  bad_bytes=None, **kw):
    """A chain-backed resolver whose one book resolves via a published config. `bad_bytes` overrides the
    stored config bytes (malformed-config fail-open). `store` lets a caller pass a raising store."""
    store = store or DictStore()
    if bad_bytes is not None:
        store.blobs[kuri] = bad_bytes
    else:
        store.blobs[kuri] = _config_bytes(book, channel, index=index, media=media)
    mnembook = FakeMnembook(channel_for_book={book: channel}, functional_metadata={channel: kuri})
    return EndpointResolver(mnembook=mnembook, store_factory=lambda b: store, **kw)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


# ---- pure-static mode -------------------------------------------------------------------------------

def test_static_merge_returns_the_static_endpoints():
    r = static_resolver(index="https://idx", media="https://med")
    assert r.resolve("BK") == {"index": "https://idx", "media": "https://med"}
    assert not r.chain_backed


def test_static_both_none_yields_none_fields():
    r = static_resolver()
    assert r.resolve("BK") == {"index": None, "media": None}


def test_deployment_core_beats_static():
    r = EndpointResolver(deployment_config={"core_index_endpoint": "https://core-idx",
                                             "core_media_endpoint": "https://core-med"},
                         static_endpoints={"index": "https://static-idx", "media": "https://static-med"})
    assert r.resolve("BK") == {"index": "https://core-idx", "media": "https://core-med"}


def test_deployment_core_gap_falls_to_static():
    r = EndpointResolver(deployment_config={"core_index_endpoint": "https://core-idx"},
                         static_endpoints={"index": "https://static-idx", "media": "https://static-med"})
    # core has no media → static media fills the gap
    assert r.resolve("BK") == {"index": "https://core-idx", "media": "https://static-med"}


# ---- chain-backed mode ------------------------------------------------------------------------------

def test_published_override_wins():
    r = _chain_backed("BK", 7, index="https://ch-idx", media="https://ch-med",
                      static_endpoints={"index": "https://static-idx", "media": "https://static-med"})
    assert r.resolve("BK") == {"index": "https://ch-idx", "media": "https://ch-med"}


def test_config_without_endpoints_falls_to_static():
    # a published config that sets no endpoints → the static floor fills in
    r = _chain_backed("BK", 7, index=None, media=None,
                      static_endpoints={"index": "https://static-idx", "media": "https://static-med"})
    assert r.resolve("BK") == {"index": "https://static-idx", "media": "https://static-med"}


def test_config_partial_override_merges_over_core():
    r = _chain_backed("BK", 7, index="https://ch-idx", media=None,
                      deployment_config={"core_index_endpoint": "https://core-idx",
                                         "core_media_endpoint": "https://core-med"},
                      static_endpoints={"index": "https://s", "media": "https://s-med"})
    # config supplies index; media unset → deployment core media
    assert r.resolve("BK") == {"index": "https://ch-idx", "media": "https://core-med"}


def test_unbound_book_falls_to_static_on_failure_ttl():
    clock = Clock(1000.0)
    mnembook = FakeMnembook(channel_for_book={})     # book bound to NO channel
    r = EndpointResolver(mnembook=mnembook, store_factory=lambda b: DictStore(),
                         static_endpoints={"index": "https://static-idx"},
                         ttl_seconds=300.0, failure_ttl_seconds=30.0, clock=clock)
    assert r.resolve("BK") == {"index": "https://static-idx", "media": None}
    # cached on the SHORT failure ttl: still cached just before it, re-looked-up after
    clock.t = 1000.0 + 29.0
    assert r.resolve("BK") == {"index": "https://static-idx", "media": None}
    clock.t = 1000.0 + 31.0
    # bind the book now; a re-lookup after the failure ttl must pick it up (proves it was the short ttl)
    mnembook._chan["BK"] = 7
    store = DictStore(); store.blobs["blake3://cfg"] = _config_bytes("BK", 7, index="https://ch-idx")
    r._store_factory = lambda b: store
    mnembook._fm[7] = "blake3://cfg"
    assert r.resolve("BK")["index"] == "https://ch-idx"


def test_store_raise_fails_open_to_static():
    r = _chain_backed("BK", 7, index="https://ch-idx",
                      store=DictStore(raise_on_get=True),
                      static_endpoints={"index": "https://static-idx"})
    assert r.resolve("BK") == {"index": "https://static-idx", "media": None}


def test_bad_config_bytes_fail_open_to_static():
    r = _chain_backed("BK", 7, bad_bytes=b"not json at all {",
                      static_endpoints={"index": "https://static-idx"})
    assert r.resolve("BK") == {"index": "https://static-idx", "media": None}


# ---- TTL caching ------------------------------------------------------------------------------------

def test_clean_verdict_is_cached_until_ttl():
    clock = Clock(1000.0)
    store = DictStore()
    store.blobs["blake3://cfg"] = _config_bytes("BK", 7, index="https://v1")
    mnembook = FakeMnembook(channel_for_book={"BK": 7}, functional_metadata={7: "blake3://cfg"})
    r = EndpointResolver(mnembook=mnembook, store_factory=lambda b: store,
                         ttl_seconds=300.0, clock=clock)
    assert r.resolve("BK")["index"] == "https://v1"
    # mutate the published config; the cached clean verdict holds until the ttl expires
    store.blobs["blake3://cfg"] = _config_bytes("BK", 7, index="https://v2")
    clock.t = 1000.0 + 299.0
    assert r.resolve("BK")["index"] == "https://v1"
    clock.t = 1000.0 + 301.0
    assert r.resolve("BK")["index"] == "https://v2"


def test_invalidate_forces_immediate_re_resolve():
    store = DictStore()
    store.blobs["blake3://cfg"] = _config_bytes("BK", 7, index="https://v1")
    mnembook = FakeMnembook(channel_for_book={"BK": 7}, functional_metadata={7: "blake3://cfg"})
    r = EndpointResolver(mnembook=mnembook, store_factory=lambda b: store)
    assert r.resolve("BK")["index"] == "https://v1"
    store.blobs["blake3://cfg"] = _config_bytes("BK", 7, index="https://v2")
    r.invalidate("BK")
    assert r.resolve("BK")["index"] == "https://v2"    # re-read now, not at ttl


# ---- handle_misdirect -------------------------------------------------------------------------------

def test_misdirect_chain_backed_ignores_a_bogus_body():
    # chain-backed: the chain is authoritative — a body naming a bogus endpoint is IGNORED
    r = _chain_backed("BK", 7, index="https://ch-idx")
    out = r.handle_misdirect("BK", {"index_endpoint": "https://attacker", "media_endpoint": "https://evil"})
    assert out == {"index": "https://ch-idx", "media": None}


def test_misdirect_static_follows_the_body_hint():
    r = static_resolver(index="https://static-idx", media="https://static-med")
    out = r.handle_misdirect("BK", {"index_endpoint": "https://hinted-idx",
                                    "media_endpoint": "https://hinted-med"})
    assert out == {"index": "https://hinted-idx", "media": "https://hinted-med"}
    # cached (on the failure ttl) so a subsequent resolve follows the hint too
    assert r.resolve("BK") == {"index": "https://hinted-idx", "media": "https://hinted-med"}


def test_misdirect_static_hint_media_gap_uses_static_media():
    r = static_resolver(index="https://static-idx", media="https://static-med")
    out = r.handle_misdirect("BK", {"index_endpoint": "https://hinted-idx"})   # no media hint
    assert out == {"index": "https://hinted-idx", "media": "https://static-med"}


def test_misdirect_no_body_falls_back_to_resolve():
    r = static_resolver(index="https://static-idx")
    assert r.handle_misdirect("BK", None) == {"index": "https://static-idx", "media": None}


def test_misdirect_body_missing_index_falls_back_to_resolve():
    r = static_resolver(index="https://static-idx")
    assert r.handle_misdirect("BK", {"media_endpoint": "https://only-media"}) == {
        "index": "https://static-idx", "media": None}


# ---- with_misdirect_retry ---------------------------------------------------------------------------

def test_retry_200_first_try_calls_once():
    r = static_resolver(index="https://A")
    calls = []

    def call(base):
        calls.append(base)
        return 200, {"ok": True}

    status, out = with_misdirect_retry(r, "BK", call)
    assert status == 200 and calls == ["https://A"]


def test_retry_421_then_200_at_the_hinted_base():
    r = static_resolver(index="https://A")
    calls = []

    def call(base):
        calls.append(base)
        if base == "https://A":
            return MISDIRECTED_STATUS, {"index_endpoint": "https://B"}
        return 200, {"ok": True}

    status, out = with_misdirect_retry(r, "BK", call)
    assert status == 200
    assert calls == ["https://A", "https://B"]         # exactly two, second at the hint


def test_retry_421_twice_returns_the_second_421():
    r = static_resolver(index="https://A")
    calls = []

    def call(base):
        calls.append(base)
        return MISDIRECTED_STATUS, {"index_endpoint": "https://B"}   # B also misdirects

    status, out = with_misdirect_retry(r, "BK", call)
    assert status == MISDIRECTED_STATUS
    assert calls == ["https://A", "https://B"]          # exactly two, then stop
    assert out == {"index_endpoint": "https://B"}


def test_retry_421_with_no_hint_calls_once_only():
    # static resolver with no static index → nowhere new to go on a 421 → ONE call, return the 421
    r = static_resolver()
    calls = []

    def call(base):
        calls.append(base)
        return MISDIRECTED_STATUS, {}                   # no index_endpoint hint

    status, out = with_misdirect_retry(r, "BK", call)
    assert status == MISDIRECTED_STATUS and len(calls) == 1


# ---- make_index_authorize ---------------------------------------------------------------------------

class _Token:
    book = "BK"; kuri = "blake3://k"; ts = 1000; nonce = "n"; signature = "sig-t"


class _Delegation:
    address = "5Addr"; device_pub = "devpub"; expiry = 2000; signature = "sig-d"


def test_authorize_200_returns_capability():
    r = static_resolver(index="https://A")

    def post_json(url, body):
        assert url == "https://A/authorize-request"
        assert body["token"]["book"] == "BK" and body["delegation"]["address"] == "5Addr"
        return 200, {"capability": "the-cap"}

    authorize = make_index_authorize(r, post_json, "BK")
    assert authorize(_Token(), _Delegation()) == "the-cap"


def test_authorize_421_then_200_returns_capability():
    r = static_resolver(index="https://A")

    def post_json(url, body):
        if url.startswith("https://A"):
            return MISDIRECTED_STATUS, {"index_endpoint": "https://B"}
        assert url == "https://B/authorize-request"
        return 200, {"capability": "the-cap"}

    authorize = make_index_authorize(r, post_json, "BK")
    assert authorize(_Token(), _Delegation()) == "the-cap"


def test_authorize_double_421_raises_naming_the_endpoint():
    r = static_resolver(index="https://A")

    def post_json(url, body):
        return MISDIRECTED_STATUS, {"index_endpoint": "https://B"}

    authorize = make_index_authorize(r, post_json, "BK")
    with pytest.raises(RuntimeError, match="https://B"):
        authorize(_Token(), _Delegation())


def test_authorize_with_no_index_resolved_raises_not_posts_to_none():
    # a resolver with no index anywhere (no published/core/static) → resolve()["index"] is None. authorize
    # must fail LOUD, never stringify None into a "None/authorize-request" POST.
    r = static_resolver()
    posted = []

    def post_json(url, body):
        posted.append(url)
        return 200, {"capability": "x"}

    authorize = make_index_authorize(r, post_json, "BK")
    with pytest.raises(RuntimeError, match="no index endpoint resolved"):
        authorize(_Token(), _Delegation())
    assert posted == []                                    # never posted to a bogus "None/..." URL


def test_authorize_non_200_raises_with_detail():
    r = static_resolver(index="https://A")

    def post_json(url, body):
        return 403, {"detail": "not a listener"}

    authorize = make_index_authorize(r, post_json, "BK")
    with pytest.raises(RuntimeError, match="not a listener"):
        authorize(_Token(), _Delegation())


# ---- concurrency smoke ------------------------------------------------------------------------------

def test_concurrent_resolve_over_many_books_no_exceptions(monkeypatch):
    import content.endpoint_resolver as er
    monkeypatch.setattr(er, "_CACHE_CAP", 8)          # tiny cap → force pruning under contention
    r = static_resolver(index="https://static-idx")
    errors = []

    def hammer():
        try:
            for i in range(200):
                r.resolve(f"book-{i % 50}")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=hammer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
