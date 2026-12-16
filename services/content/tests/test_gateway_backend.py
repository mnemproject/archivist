"""HttpGatewayBackend + make_gateway_mint — the remote-actant write path over a media gateway, with the
HTTP + minting seams faked (no live server, no chain, no substrate)."""
from __future__ import annotations

import pytest

from content.gateway_backend import (
    CAPABILITY_HEADER, HttpGatewayBackend, make_gateway_mint, make_gateway_put, _is_content_address)
from content.store import ContentError, blake3_kuri

BOOK = "book-1"
MEDIA = "https://media.mnem.com/"


class FakeGateway:
    """An in-memory stand-in for the media server's serve+accept routes: accept derives the kuri from the
    bytes (content-addressing), serve returns them, both require a non-empty capability header."""

    def __init__(self):
        self.blobs: dict[str, bytes] = {}
        self.caps_seen: list[str] = []

    def post(self, url: str, data: bytes, headers: dict) -> bytes:
        assert url == f"https://media.mnem.com/{BOOK}/objects"
        self.caps_seen.append(headers[CAPABILITY_HEADER])
        kuri = blake3_kuri(data)          # the real accept route derives the kuri from the bytes
        self.blobs[kuri] = bytes(data)
        return kuri.encode()

    def get(self, url: str, headers: dict) -> bytes:
        assert headers[CAPABILITY_HEADER]
        self.caps_seen.append(headers[CAPABILITY_HEADER])
        kuri = url.rsplit("/objects/", 1)[1]
        if kuri not in self.blobs:
            raise RuntimeError("404")
        return self.blobs[kuri]


def const_mint(cap="CAP", redirect=None):
    return lambda book, kuri: (cap, redirect)


def test_write_then_read_roundtrips_sealed_bytes():
    gw = FakeGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post)
    data = b"sealed-ciphertext-bytes"
    kuri = blake3_kuri(data)
    be.write(kuri, data)
    assert gw.blobs[kuri] == data
    assert be.read(kuri) == data
    assert gw.caps_seen == ["CAP", "CAP"]           # both the push and the fetch presented a capability


def test_read_rejects_a_substituted_blob():
    gw = FakeGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post)
    kuri = blake3_kuri(b"the-real-bytes")
    gw.blobs[kuri] = b"tampered"                    # gateway hands back bytes that don't hash to the kuri
    with pytest.raises(ContentError, match="content-address mismatch"):
        be.read(kuri)


def test_write_rejects_a_mangled_push():
    # the accept route echoes a DIFFERENT kuri than we asked to store under → corrupt in flight
    def post(url, data, headers):
        return b"blake3://deadbeef"
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), post=post)
    with pytest.raises(ContentError, match="corrupt push"):
        be.write(blake3_kuri(b"x"), b"x")


def test_exists_is_a_probe_get():
    gw = FakeGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post)
    kuri = blake3_kuri(b"present")
    assert be.exists(kuri) is False
    be.write(kuri, b"present")
    assert be.exists(kuri) is True


def test_read_relays_the_private_bucket_redirect():
    seen = {}

    def get(url, headers):
        seen.update(headers)
        return b"payload"

    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(cap="C", redirect="https://signed/url"),
                            get=lambda u, h: (seen.update(h) or b"payload"))
    kuri = blake3_kuri(b"payload")
    assert be.read(kuri) == b"payload"
    assert seen[CAPABILITY_HEADER] == "C"
    assert seen["x-mnem-redirect"] == "https://signed/url"


def test_delete_is_a_noop():
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint())
    assert be.delete("blake3://whatever") is None   # never raises, never calls the gateway


# ---- make_gateway_mint: the R3 authorize-request client -------------------------------------------------

def _ed_chain():
    """A tiny ed25519 stand-in for the chain key (matches how reqauth is unit-tested elsewhere)."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    pub = k.public_key().public_bytes_raw().hex()
    return (lambda msg: k.sign(msg).hex()), pub


def test_make_gateway_mint_posts_a_signed_request_and_returns_the_cap():
    chain_sign, addr = _ed_chain()
    captured = {}

    def post_json(url, body):
        captured["url"] = url
        captured["body"] = body
        return 200, {"capability": "minted-cap", "redirect_url": "https://signed"}

    mint = make_gateway_mint(index_base="https://index.mnem.com/", requester=addr,
                             chain_sign=chain_sign, now=lambda: 1000, nonce=lambda: "nnn",
                             post_json=post_json)
    cap, redirect = mint(BOOK, "blake3://abc")
    assert (cap, redirect) == ("minted-cap", "https://signed")
    assert captured["url"] == "https://index.mnem.com/authorize-request"
    # the body carries a device-signed token over (book, kuri) + a chain-key delegation vouching for it
    assert captured["body"]["token"]["book"] == BOOK
    assert captured["body"]["token"]["kuri"] == "blake3://abc"
    assert captured["body"]["delegation"]["address"] == addr


def test_write_uses_the_durable_put_seam_not_the_local_accept():
    # with a `put` seam (durable bucket write), write() PUTs there and does NOT touch the media accept route
    gw = FakeGateway()
    puts = []
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post,
                            put=lambda book, kuri, data: puts.append((book, kuri, bytes(data))))
    data = b"sealed"
    kuri = blake3_kuri(data)
    be.write(kuri, data)
    assert puts == [(BOOK, kuri, data)]           # went to the durable store...
    assert gw.blobs == {}                          # ...NOT the ephemeral local accept route


def test_write_fails_loud_if_durable_put_fails():
    # a failed durable put must NOT silently fall back to the local disk (that IS the bug being fixed)
    def boom(book, kuri, data):
        raise ContentError("authorize-write failed (403)")
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), put=boom)
    with pytest.raises(ContentError, match="authorize-write"):
        be.write(blake3_kuri(b"x"), b"x")


def test_make_gateway_put_authorizes_then_puts_to_the_signed_url():
    chain_sign, addr = _ed_chain()
    seen = {}
    def post_json(url, body):
        seen["url"] = url
        seen["book"] = body["token"]["book"]
        return 200, {"kuri": body["token"]["kuri"], "put_url": "https://bucket/signed-put?sig=x"}
    def http_put(url, data):
        seen["put_url"] = url
        seen["data"] = bytes(data)
    put = make_gateway_put(index_base="https://index.mnem.com", requester=addr, chain_sign=chain_sign,
                           now=lambda: 1000, nonce=lambda: "n", post_json=post_json, http_put=http_put)
    put(BOOK, "blake3://abc", b"the-sealed-bytes")
    assert seen["url"] == "https://index.mnem.com/authorize-write"   # the WRITE mirror of authorize-request
    assert seen["book"] == BOOK
    assert seen["put_url"] == "https://bucket/signed-put?sig=x" and seen["data"] == b"the-sealed-bytes"


def test_make_gateway_put_raises_when_write_not_authorized():
    chain_sign, addr = _ed_chain()
    put = make_gateway_put(index_base="https://index.mnem.com", requester=addr, chain_sign=chain_sign,
                           now=lambda: 1, nonce=lambda: "n",
                           post_json=lambda url, body: (403, {"detail": "not an actant"}),
                           http_put=lambda url, data: None)
    with pytest.raises(ContentError, match="not an actant"):
        put(BOOK, "blake3://abc", b"x")


def test_make_gateway_mint_raises_on_non_200():
    chain_sign, addr = _ed_chain()
    mint = make_gateway_mint(index_base="https://index.mnem.com", requester=addr, chain_sign=chain_sign,
                             now=lambda: 1, nonce=lambda: "n",
                             post_json=lambda url, body: (403, {"detail": "not a listener"}))
    with pytest.raises(ContentError, match="not a listener"):
        mint(BOOK, "blake3://abc")


def test_make_gateway_mint_421_message_names_the_endpoint():
    # without a resolver, a 421 is just a non-200 — the message still surfaces the advertised endpoint
    chain_sign, addr = _ed_chain()
    mint = make_gateway_mint(index_base="https://index.mnem.com", requester=addr, chain_sign=chain_sign,
                             now=lambda: 1, nonce=lambda: "n",
                             post_json=lambda url, body: (421, {"index_endpoint": "https://elsewhere"}))
    with pytest.raises(ContentError, match="https://elsewhere"):
        mint(BOOK, "blake3://abc")


# ---- make_gateway_mint / make_gateway_put WITH an EndpointResolver (the 421 misdirect follow) --------

from content.endpoint_resolver import static_resolver   # noqa: E402


def test_make_gateway_mint_with_resolver_follows_421_once():
    chain_sign, addr = _ed_chain()
    calls = []

    def post_json(url, body):
        calls.append(url)
        if url.startswith("https://A"):
            return 421, {"index_endpoint": "https://B"}
        return 200, {"capability": "minted-cap", "redirect_url": None}

    mint = make_gateway_mint(index_base="https://A", requester=addr, chain_sign=chain_sign,
                             now=lambda: 1, nonce=lambda: "n", post_json=post_json,
                             resolver=static_resolver(index="https://A"))
    cap, redirect = mint(BOOK, "blake3://abc")
    assert cap == "minted-cap"
    assert len(calls) == 2 and calls[1].startswith("https://B")


def test_make_gateway_mint_with_resolver_double_421_raises_naming_endpoint():
    chain_sign, addr = _ed_chain()
    mint = make_gateway_mint(index_base="https://A", requester=addr, chain_sign=chain_sign,
                             now=lambda: 1, nonce=lambda: "n",
                             post_json=lambda url, body: (421, {"index_endpoint": "https://elsewhere"}),
                             resolver=static_resolver(index="https://A"))
    with pytest.raises(ContentError, match="https://elsewhere"):
        mint(BOOK, "blake3://abc")


def test_make_gateway_put_with_resolver_follows_421_once():
    chain_sign, addr = _ed_chain()
    calls = []
    put_urls = []

    def post_json(url, body):
        calls.append(url)
        if url.startswith("https://A"):
            return 421, {"index_endpoint": "https://B"}
        return 200, {"put_url": "https://bucket/signed"}

    put = make_gateway_put(index_base="https://A", requester=addr, chain_sign=chain_sign,
                           now=lambda: 1, nonce=lambda: "n", post_json=post_json,
                           http_put=lambda url, data: put_urls.append(url),
                           resolver=static_resolver(index="https://A"))
    put(BOOK, "blake3://abc", b"bytes")
    assert len(calls) == 2 and calls[1].startswith("https://B")
    assert put_urls == ["https://bucket/signed"]


def test_make_gateway_put_with_resolver_double_421_raises_naming_endpoint():
    chain_sign, addr = _ed_chain()
    put = make_gateway_put(index_base="https://A", requester=addr, chain_sign=chain_sign,
                           now=lambda: 1, nonce=lambda: "n",
                           post_json=lambda url, body: (421, {"index_endpoint": "https://elsewhere"}),
                           http_put=lambda url, data: None,
                           resolver=static_resolver(index="https://A"))
    with pytest.raises(ContentError, match="https://elsewhere"):
        put(BOOK, "blake3://abc", b"bytes")


# ---- HttpGatewayBackend MEDIA endpoint resolution (the chain-resolved media base + 421 follow) --------

from content.endpoint_resolver import EndpointResolver   # noqa: E402


class _MediaError(RuntimeError):
    """A urllib-shaped error carrying a `.code` (what _misdirect_status inspects)."""
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.code = code


def _media_gateways():
    """Two in-memory media gateways keyed by base URL; each serves/accepts only URLs under its own base and
    raises a 421 for any other base (so a backend pointed at the wrong one is misdirected)."""
    blobs: dict[str, bytes] = {}

    def make(base):
        def post(url, data, headers):
            if not url.startswith(base):
                raise _MediaError(421)
            kuri = blake3_kuri(data)
            blobs[kuri] = bytes(data)
            return kuri.encode()

        def get(url, headers):
            if not url.startswith(base):
                raise _MediaError(421)
            kuri = url.rsplit("/objects/", 1)[1]
            if kuri not in blobs:
                raise _MediaError(404)
            return blobs[kuri]
        return get, post
    return make, blobs


def test_resolver_provided_media_endpoint_wins_over_constructor_base():
    make, blobs = _media_gateways()
    get, post = make("https://new-media")
    resolver = EndpointResolver(static_endpoints={"media": "https://new-media"})
    be = HttpGatewayBackend("https://OLD-media", BOOK, const_mint(), get=get, post=post, resolver=resolver)
    data = b"sealed"
    kuri = blake3_kuri(data)
    be.write(kuri, data)                 # accept route hit at the RESOLVED base, not the constructor's
    assert blobs[kuri] == data
    assert be.read(kuri) == data


def test_falls_back_to_constructor_base_when_resolver_yields_nothing():
    make, blobs = _media_gateways()
    get, post = make("https://ctor-media")
    resolver = EndpointResolver(static_endpoints={"media": None})   # resolver has no media at all
    be = HttpGatewayBackend("https://ctor-media", BOOK, const_mint(), get=get, post=post, resolver=resolver)
    data = b"sealed"
    kuri = blake3_kuri(data)
    be.write(kuri, data)                 # falls back to the constructor base
    assert blobs[kuri] == data


def test_media_421_re_resolves_once_and_retries_the_new_endpoint():
    make, blobs = _media_gateways()
    get, post = make("https://B-media")   # only B serves the book
    # resolver first hands out A (stale), a 421 body advertises B; handle_misdirect follows the hint once
    resolver = EndpointResolver(static_endpoints={"media": "https://A-media"})

    calls = {"posts": []}

    def counting_post(url, data, headers):
        calls["posts"].append(url)
        return post(url, data, headers)

    be = HttpGatewayBackend("https://A-media", BOOK, const_mint(), get=get, post=counting_post,
                            resolver=resolver)
    # monkeypatch handle_misdirect to advertise B (a static resolver follows the body hint via media_endpoint)
    orig = resolver.handle_misdirect
    resolver.handle_misdirect = lambda book, body: {"index": None, "media": "https://B-media"}
    try:
        data = b"sealed"
        kuri = blake3_kuri(data)
        be.write(kuri, data)
    finally:
        resolver.handle_misdirect = orig
    assert len(calls["posts"]) == 2                      # A (421) then B (stored)
    assert calls["posts"][0].startswith("https://A-media")
    assert calls["posts"][1].startswith("https://B-media")
    assert blobs[kuri] == data


def test_no_resolver_path_is_unchanged():
    # the byte-identical guarantee: with no resolver, the constructor base is used verbatim, no retry
    gw = FakeGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post)   # resolver defaults to None
    data = b"sealed-ciphertext-bytes"
    kuri = blake3_kuri(data)
    be.write(kuri, data)
    assert gw.blobs[kuri] == data
    assert be.read(kuri) == data


# ---- batch mint + prefetch: one authorization for a whole read ------------------------------------------
#
# The read twin of what kilai does for writes. Measured against live mnembyte before this existed: ~1.0s of
# authorize per object on top of each fetch, ~3.5-5s per object end to end, ~90 objects to open one book.

def test_batch_mint_posts_ONE_request_for_many_kuris():
    from content.gateway_backend import make_gateway_batch_mint
    chain_sign, addr = _ed_chain()
    calls = []

    def post_json(url, body):
        calls.append((url, body))
        return 200, {"grants": [{"kuri": k, "capability": f"cap-{k[-1]}", "redirect_url": f"u-{k[-1]}"}
                                for k in body["kuris"]]}

    batch = make_gateway_batch_mint(index_base="https://index.mnem.com/", requester=addr,
                                    chain_sign=chain_sign, now=lambda: 1000, nonce=lambda: "nnn",
                                    post_json=post_json)
    got = batch(BOOK, ["blake3://a", "blake3://b", "blake3://c"])

    assert len(calls) == 1, "a batch that still posts per kuri is not a batch"
    assert calls[0][0] == "https://index.mnem.com/authorize-batch"
    assert got == {"blake3://a": ("cap-a", "u-a", None), "blake3://b": ("cap-b", "u-b", None),
                   "blake3://c": ("cap-c", "u-c", None)}
    # the token binds the SET, so the signed scope is the digest — not any one kuri
    from content.reqauth import batch_scope
    assert calls[0][1]["token"]["kuri"] == batch_scope(["blake3://a", "blake3://b", "blake3://c"])


def test_batch_mint_fails_LOUD_on_a_refusal():
    """A partial or empty result must not read as 'these are the only objects you may have'. The per-object
    mint raises on a non-200; so does this."""
    from content.gateway_backend import ContentError, make_gateway_batch_mint
    chain_sign, addr = _ed_chain()
    batch = make_gateway_batch_mint(index_base="https://idx", requester=addr, chain_sign=chain_sign,
                                    now=lambda: 1000, nonce=lambda: "n", post_json=lambda u, b: (403, {}))
    with pytest.raises(ContentError):
        batch(BOOK, ["blake3://a"])


def test_prefetch_means_the_reads_that_follow_mint_NOTHING():
    """The whole point: authorize the set once, then read without touching the index again."""
    mints = []
    blobs = {}
    for name in ("a", "b", "c"):
        data = name.encode() * 8
        blobs[blake3_kuri(data)] = data

    def mint(book, kuri):
        mints.append(kuri)
        return f"cap-{kuri}", None

    def batch_mint(book, kuris):
        return {k: (f"batch-cap-{k}", None, None) for k in kuris}

    seen_caps = []

    def get(url, headers):
        seen_caps.append(headers[CAPABILITY_HEADER])
        # the kuri contains "//", so split on the route segment rather than the last slash
        return blobs[url.split("/objects/", 1)[1]]

    be = HttpGatewayBackend("https://media", BOOK, mint, get=get, batch_mint=batch_mint)
    assert be.prefetch(list(blobs)) == 3
    for k in blobs:
        be.read(k)

    assert mints == [], "a prefetched read still went to the index per object"
    assert all(c.startswith("batch-cap-") for c in seen_caps)


def test_a_read_that_was_NOT_prefetched_still_mints_per_object():
    """The fallback has to stay whole. A caller that never prefetches, or asks for a kuri outside the batch,
    reads exactly as it did before."""
    data = b"z" * 16
    kuri = blake3_kuri(data)
    mints = []

    def mint(book, k):
        mints.append(k)
        return "single-cap", None

    be = HttpGatewayBackend("https://media", BOOK, mint, get=lambda u, h: data,
                            batch_mint=lambda b, ks: {})
    assert be.read(kuri) == data
    assert mints == [kuri]


def test_a_FAILING_prefetch_does_not_fail_the_read():
    """The prefetch is an optimization. If the bulk endpoint is unavailable — an index that predates it —
    the reads must fall back to per-object mints, which enforce exactly the same authorization. A read that
    started failing because an optimization was unavailable would be a worse bug than the slowness."""
    data = b"y" * 16
    kuri = blake3_kuri(data)

    def boom(book, kuris):
        raise RuntimeError("index has no /authorize-batch")

    be = HttpGatewayBackend("https://media", BOOK, lambda b, k: ("single-cap", None),
                            get=lambda u, h: data, batch_mint=boom)
    assert be.prefetch([kuri]) == 0
    assert be.read(kuri) == data


def test_a_backend_with_no_batch_mint_prefetches_nothing_and_still_reads():
    data = b"x" * 16
    kuri = blake3_kuri(data)
    be = HttpGatewayBackend("https://media", BOOK, lambda b, k: ("cap", None), get=lambda u, h: data)
    assert be.prefetch([kuri]) == 0
    assert be.read(kuri) == data


def test_a_prefetched_grant_serves_REPEAT_reads_of_the_same_object():
    """One object is commonly read more than once in a single open — `load` walks the folder tree and a
    later subtree read walks part of it again. An earlier version POPPED the cached grant, so every repeat
    paid a fresh single mint: measured on the live ledger, 56 of the 64 un-batched reads left after the
    level prefetch went in."""
    data = b"q" * 24
    kuri = blake3_kuri(data)
    mints = []
    be = HttpGatewayBackend("https://media", BOOK, lambda b, k: (mints.append(k), ("single", None))[1],
                            get=lambda u, h: data, batch_mint=lambda b, ks: {k: ("batch-cap", None, None) for k in ks})
    be.prefetch([kuri])

    for _ in range(3):
        assert be.read(kuri) == data
    assert mints == [], "a repeat read of a prefetched object went back to the index"


def test_a_STALE_grant_is_re_minted_rather_than_sent():
    import time as _time
    """The reuse window is a self-imposed margin inside the capability's own TTL. A process that outlives
    it — the toolbox holds a backend for the life of the instance — must re-mint, never hand the media
    server a capability that has quietly expired."""
    import content.gateway_backend as gb
    data = b"r" * 24
    kuri = blake3_kuri(data)
    mints = []
    be = HttpGatewayBackend("https://media", BOOK, lambda b, k: (mints.append(k), ("fresh", None))[1],
                            get=lambda u, h: data, batch_mint=lambda b, ks: {k: ("batch-cap", None, None) for k in ks})
    be.prefetch([kuri])
    assert be.read(kuri) == data and mints == []

    # Age it against WALL CLOCK, not against the constant under test. The earlier version subtracted
    # `GRANT_REUSE_SECONDS` from the timestamp, so setting that constant to a day still passed — the test
    # could not fail for the bug it names.
    cap, redirect, _exp = be._grants[kuri]
    be._grants[kuri] = (cap, redirect, _time.time() - 1)          # already expired
    assert be.read(kuri) == data
    assert mints == [kuri], "a stale cached grant was served instead of re-minted"


def test_prefetch_CHUNKS_so_a_big_read_is_more_batches_not_a_fallback():
    """The index refuses a batch over its ceiling, and `prefetch` swallows failures — so an unchunked
    oversized batch loses batching ENTIRELY and does it silently. That is the exact shape this was built
    for: `read_subtree` prefetches every matched leaf, and one BFS level of a two-hex shard is up to 256."""
    from content.gateway_backend import MAX_BATCH_KURIS
    sizes = []

    def batch_mint(book, kuris):
        sizes.append(len(kuris))
        if len(kuris) > MAX_BATCH_KURIS:
            raise ContentError("authorize-batch failed (403)")     # what the index actually does
        return {k: (f"c-{k}", None, None) for k in kuris}

    n = MAX_BATCH_KURIS * 2 + 5
    be = HttpGatewayBackend("https://media", BOOK, lambda b, k: ("single", None),
                            get=lambda u, h: b"", batch_mint=batch_mint)
    got = be.prefetch([f"blake3://{i}" for i in range(n)])

    assert got == n, "chunking lost grants"
    assert max(sizes) <= MAX_BATCH_KURIS, f"sent a batch of {max(sizes)}, over the ceiling"
    assert len(sizes) == 3


def test_prefetch_caches_ONLY_what_it_asked_for():
    """The response populates a cache later reads trust without re-checking. An index returning grants for
    kuris nobody requested must not seed it — that would let a compromised or buggy index put a capability
    of its choosing in front of an object the client never authorized."""
    asked = "blake3://asked"
    be = HttpGatewayBackend("https://media", BOOK, lambda b, k: ("single", None), get=lambda u, h: b"",
                            batch_mint=lambda b, ks: {asked: ("ok", None, None),
                                                      "blake3://never-asked": ("sneaky", None, None)})
    assert be.prefetch([asked]) == 1
    assert set(be._grants) == {asked}, "a grant for an unrequested kuri was cached"


# ---- the BOOK GRANT: one capability instead of one per object ------------------------------------------
#
# `prefetch` already batched the mints, and on a long transfer that was not enough: its per-kuri grants
# EXPIRE before the reads reach them and every read pays its own mint again — measured on this estate as an
# authorization round trip per object. A book grant is renewed with ONE call.

def _counting_mint(cap="CAP"):
    """A per-object mint that COUNTS — so 'no per-object mints' can be measured, not asserted."""
    calls: list = []

    def mint(book, kuri):
        calls.append(kuri)
        return cap, None
    return mint, calls


def _book_mint(cap="BOOKCAP", expires_at=None, fail=None):
    calls: list = []

    def book_mint(book):
        calls.append(book)
        if fail is not None:
            raise fail
        return cap, expires_at
    return book_mint, calls


def _stocked(gw, n=6):
    """n blobs in the fake gateway; returns their kuris."""
    return [gw.post(f"https://media.mnem.com/{BOOK}/objects", f"blob-{i}".encode(),
                    {CAPABILITY_HEADER: "CAP"}).decode() for i in range(n)]


def test_a_book_grant_serves_every_read_with_ZERO_per_object_mints():
    """The measurement that is the whole point. Counted, not claimed."""
    import time
    gw = FakeGateway()
    kuris = _stocked(gw)
    mint, mint_calls = _counting_mint()
    bmint, bmint_calls = _book_mint(expires_at=time.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=bmint)

    assert be.prefetch_book() is True
    for k in kuris:
        assert be.read(k)

    assert mint_calls == [], f"{len(mint_calls)} per-object mints were paid despite a book grant"
    assert bmint_calls == [BOOK], "the book grant must be negotiated exactly once for all of them"


def test_without_a_book_mint_the_per_object_path_is_UNCHANGED():
    """The degrade. An index without the route must behave exactly as before — this is the positive
    control for the test above: the same reads, and now the mints DO happen."""
    gw = FakeGateway()
    kuris = _stocked(gw, 3)
    mint, mint_calls = _counting_mint()
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post)   # no book_mint wired

    assert be.prefetch_book() is False
    for k in kuris:
        assert be.read(k)
    assert mint_calls == kuris, "the per-object path changed when no book grant was available"


def test_an_expired_book_grant_is_renewed_ONCE_not_per_object():
    """The failure this feature exists to fix, in miniature: the previous scheme's grants went stale
    mid-transfer and every subsequent read re-minted. A renewal must cost one call, not one per read."""
    import time
    gw = FakeGateway()
    kuris = _stocked(gw, 5)
    mint, mint_calls = _counting_mint()
    # already expired on arrival, then the renewal returns a fresh one
    fresh = [time.time() - 1, time.time() + 3600]
    calls: list = []

    def bmint(book):
        calls.append(book)
        return "BOOKCAP", fresh[min(len(calls) - 1, 1)]

    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=bmint)
    assert be.prefetch_book() is True                 # holds the STALE one
    for k in kuris:
        assert be.read(k)

    assert len(calls) == 2, f"renewed {len(calls) - 1} times for {len(kuris)} reads — that is per-object"
    assert mint_calls == [], "a renewal fell back to per-object mints"


def test_a_DEFINITIVE_refusal_stops_the_asking_but_a_TRANSIENT_failure_does_not():
    """Asking once per object is the cost this removes, so a permanent 'no' must be remembered. A blip
    must NOT be, or one failure silently keeps a whole deployment on the slow path forever."""
    gw = FakeGateway()
    mint, _ = _counting_mint()

    # definitive: a 200 with no capability
    empty_calls: list = []

    def no_cap(book):
        empty_calls.append(book)
        return "", None

    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=no_cap)
    assert be.prefetch_book() is False
    assert be.prefetch_book() is False
    assert len(empty_calls) == 1, "a definitive refusal was asked again"

    # transient: an exception
    bmint, bcalls = _book_mint(fail=RuntimeError("index blip"))
    be2 = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=bmint)
    assert be2.prefetch_book() is False
    assert be2.prefetch_book() is False
    assert len(bcalls) == 2, "a transient failure was treated as permanent"


def test_read_sends_the_kuri_header_ONLY_when_spending_a_book_grant():
    """The server needs it (a book grant cannot say which object) and must never see it otherwise — for a
    per-object capability the header is meaningless, and sending it would invite it being honoured."""
    import time
    from content.transport import KURI_HEADER
    gw = FakeGateway()
    seen: list = []
    real_get = gw.get

    def watching_get(url, headers):
        seen.append(dict(headers))
        return real_get(url, headers)

    kuris = _stocked(gw, 2)
    mint, _ = _counting_mint()

    # with a book grant: the header names the object
    bmint, _c = _book_mint(expires_at=time.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=watching_get, post=gw.post, book_mint=bmint)
    be.prefetch_book()
    be.read(kuris[0])
    assert seen[-1].get(KURI_HEADER) == kuris[0]

    # without one: the header is absent
    seen.clear()
    be2 = HttpGatewayBackend(MEDIA, BOOK, mint, get=watching_get, post=gw.post)
    be2.read(kuris[0])
    assert KURI_HEADER not in seen[-1], "a per-object read sent the book-grant kuri header"


def test_a_CONCURRENT_RENEWAL_cannot_strip_the_kuri_header_off_an_in_flight_read():
    """The race the returned flag exists to close, and the reason the old comment was not enough.

    `read` used to decide whether to send `x-mnem-kuri` by re-reading `self._book_grant` AFTER `_grant`
    had already chosen a capability. Under `pmap`'s threads another thread crossing the expiry margin
    nulls that attribute in between — so the read spends the book grant but omits the header, the media
    server answers 400, and `exists()` swallows a 400 into "absent". Wrong in the worst direction: a
    present object reported missing.

    Simulated deterministically by nulling the attribute at the exact moment the race would: after
    `_grant` has picked the capability, before `read` builds its headers. The header must still be there,
    because the decision travels WITH the capability instead of being re-derived from mutable state.

    This is the mutation that previously passed all 2445 tests, which is why the comment claiming the
    behaviour was not sufficient on its own."""
    import time
    from content.transport import KURI_HEADER
    gw = FakeGateway()
    kuris = _stocked(gw, 1)
    mint, mint_calls = _counting_mint()
    bmint, _c = _book_mint(expires_at=time.time() + 3600)

    seen: list = []
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=lambda u, h: (seen.append(dict(h)), gw.get(u, h))[1],
                            post=gw.post, book_mint=bmint)
    assert be.prefetch_book() is True

    real_grant = be._grant

    def racing_grant(kuri):
        out = real_grant(kuri)
        be._book_grant = None        # another thread renews/expires it the instant after we chose
        return out

    be._grant = racing_grant
    assert be.read(kuris[0])

    assert seen[-1].get(KURI_HEADER) == kuris[0], (
        "a concurrent renewal stripped the kuri header off a read that spent the book grant")
    assert mint_calls == [], "positive control: the read really did spend the book grant"


def test_a_media_server_that_REJECTS_a_book_grant_falls_back_instead_of_failing_the_read():
    """The deploy window this has to survive, pinned with the status that window actually produces.

    An index that mints book grants can ship BEFORE the media server that understands them — and that
    server answers **500**, not 4xx: `Kuri::parse` rejects the `*` sentinel and `serve` returns
    INTERNAL_SERVER_ERROR. A degrade written as "fall back on a 4xx" fires in every window except the one
    that happens. So ANY failure while spending a book grant is worth one retry on the per-object path.

    Without this the read raises, and `exists()` swallows a raise into "absent" — silently missing objects
    in a clone, which is the worst shape this could take."""
    import time
    gw = FakeGateway()
    kuris = _stocked(gw, 3)
    mint, mint_calls = _counting_mint()
    bmint, _c = _book_mint(expires_at=time.time() + 3600)

    real_get = gw.get

    def old_media_server(url, headers):
        from content.transport import KURI_HEADER
        if KURI_HEADER in headers:                 # the old image cannot parse `*`
            raise RuntimeError("500 capability kuri malformed")
        return real_get(url, headers)

    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=old_media_server, post=gw.post, book_mint=bmint)
    assert be.prefetch_book() is True

    for k in kuris:
        assert be.read(k) , "a read failed against a media server that does not accept book grants"

    assert mint_calls == kuris, "the fallback did not use the per-object path for every read"
    # …and the retirement is ONCE for the backend, not once per read: only the FIRST read pays the extra
    # request, and the refusal is COUNTED so a deployment can tell this apart from a merely slow clone.
    assert be.book_grant_refusals == 1, f"refusals={be.book_grant_refusals} — expected exactly one"
    assert be._book_grant_unavailable is True


def test_a_book_grant_that_WORKS_records_no_refusal():
    """The positive control for the counter: it must distinguish a working deployment from a degraded
    one, which it cannot do if it counts in both."""
    import time
    gw = FakeGateway()
    kuris = _stocked(gw, 2)
    mint, mint_calls = _counting_mint()
    bmint, _c = _book_mint(expires_at=time.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=bmint)
    be.prefetch_book()
    for k in kuris:
        assert be.read(k)
    assert be.book_grant_refusals == 0
    assert mint_calls == []


def test_probing_an_ABSENT_object_does_not_kill_the_book_grant():
    """The optimisation used to switch itself off on first contact with its own use case.

    `exists()` probes with a GET because the gateway has no HEAD route, so an ABSENT object raises — and
    an earlier version of the degrade retired the book grant on ANY failure. Probing objects that are not
    yet there is the NORMAL case in the clone/push workload this whole chain exists to speed up, so the
    first cache miss killed the grant and every later read paid a per-object mint: six mints where the
    feature promises zero. Worse, `book_grant_refusals` then reported a perfectly healthy deployment as
    one with no book-grant support, which is exactly the distinction that counter exists to make.

    A failed retry means the OBJECT is absent and says nothing about the server. Only a retry that
    SUCCEEDS is evidence the book grant specifically was refused."""
    import time
    gw = FakeGateway()
    present = _stocked(gw, 3)
    mint, mint_calls = _counting_mint()
    bmint, _c = _book_mint(expires_at=time.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=bmint)
    assert be.prefetch_book() is True

    assert be.read(present[0]), "positive control: a healthy read works"
    assert be.book_grant_refusals == 0 and mint_calls == []

    # probe something that simply is not there — the push presence path's normal case
    absent = "blake3://" + "de" * 32
    assert be.exists(absent) is False

    assert be.book_grant_refusals == 0, (
        "an absent object was counted as the media server refusing book grants — a healthy deployment "
        "now reports as a degraded one")
    assert be._book_grant_unavailable is False, "an absent object retired the book grant"
    # the probe itself pays ONE per-object retry, which is the cost of discriminating at all…
    assert mint_calls == [absent], mint_calls

    # …and that is where it stops: the grant is still serving every read that follows, with no further
    # mints. If the absent probe had retired it, these three would each add one.
    for k in present:
        assert be.read(k)
    assert mint_calls == [absent], (
        f"{len(mint_calls) - 1} per-object mints after an absent probe — the grant died")


def test_a_refused_grant_is_STILL_distinguished_from_an_absent_object():
    """The other half of the pair: the discrimination must not have been bought by never degrading."""
    import time
    from content.transport import KURI_HEADER
    gw = FakeGateway()
    kuris = _stocked(gw, 2)
    mint, mint_calls = _counting_mint()
    bmint, _c = _book_mint(expires_at=time.time() + 3600)
    real_get = gw.get

    def old_media_server(url, headers):
        if KURI_HEADER in headers:
            raise RuntimeError("500 capability kuri malformed")
        return real_get(url, headers)

    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=old_media_server, post=gw.post, book_mint=bmint)
    be.prefetch_book()
    assert be.read(kuris[0])                       # the object IS there, so the retry succeeds
    assert be.book_grant_refusals == 1, "a genuinely refused book grant went uncounted"
    assert be._book_grant_unavailable is True


# ---- read_batch: a level of the tree in ONE request ---------------------------------------------------

def _frame(kuri: bytes, payload: bytes) -> bytes:
    return kuri + b" " + str(len(payload)).encode() + b"\n" + payload


def _batch_backend(gw, responder, *, book_cap="BOOKCAP"):
    """A backend holding a book grant, with the batch POST answered by `responder(body) -> bytes`."""
    import time
    mint, mint_calls = _counting_mint()
    bmint, _c = _book_mint(cap=book_cap, expires_at=time.time() + 3600)
    posts = []

    def post(url, data, headers):
        posts.append((url, bytes(data), dict(headers)))
        return responder(bytes(data))

    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=post, book_mint=bmint)
    be.prefetch_book()
    return be, posts, mint_calls


def test_read_batch_fetches_a_whole_level_in_ONE_request():
    """The point: N objects, one round trip, every one verified against its own kuri."""
    gw = FakeGateway()
    payloads = {blake3_kuri(f"obj-{i}".encode()): f"obj-{i}".encode() for i in range(5)}

    def responder(body):
        asked = body.decode().split("\n")
        return b"".join(_frame(k.encode(), payloads[k]) for k in asked)

    be, posts, mint_calls = _batch_backend(gw, responder)
    got = be.read_batch(list(payloads))

    assert got == payloads, "not every requested object came back intact"
    assert len(posts) == 1, f"{len(posts)} requests for one level — the whole point is one"
    assert posts[0][0].endswith(f"/{BOOK}/objects/batch")
    assert posts[0][2][CAPABILITY_HEADER] == "BOOKCAP", "the batch must spend the BOOK grant"
    assert mint_calls == [], "a batch must not pay a per-object mint"


def test_read_batch_DROPS_a_frame_whose_bytes_do_not_match_its_kuri():
    """The batch is a transport optimisation and changes NOTHING about trust. A frame whose bytes hash
    elsewhere is dropped rather than returned, so the caller re-fetches it individually and `read` raises
    there — a batch must never be a way to smuggle in bytes that fail their own address."""
    gw = FakeGateway()
    good = blake3_kuri(b"honest")
    liar = blake3_kuri(b"expected")

    def responder(_body):
        return _frame(good.encode(), b"honest") + _frame(liar.encode(), b"SUBSTITUTED")

    be, _posts, _m = _batch_backend(gw, responder)
    got = be.read_batch([good, liar])

    assert good in got and got[good] == b"honest"
    assert liar not in got, "a substituted blob was returned from a batch"


def test_read_batch_RETRIES_deferrals_and_stops_when_a_round_serves_nothing():
    """`-2` means ask again; `-1` means it is not here. The retry is bounded by the server's progress
    guarantee, and by a round that serves NOTHING — otherwise a server that deferred everything forever
    would spin the client."""
    gw = FakeGateway()
    a, b = blake3_kuri(b"a"), blake3_kuri(b"b")
    rounds = []

    def responder(body):
        rounds.append(body.decode().split("\n"))
        if len(rounds) == 1:
            return _frame(a.encode(), b"a") + (b + " -2\n").encode()
        return _frame(b.encode(), b"b")

    be, posts, _m = _batch_backend(gw, responder)
    got = be.read_batch([a, b])
    assert got == {a: b"a", b: b"b"}, got
    assert len(posts) == 2, f"a deferral was not retried (or retried too often): {len(posts)}"
    assert rounds[1] == [b], "the retry must ask for the DEFERRED kuris only"

    # …and a server that never makes progress does not spin the client
    spun = []

    def all_deferred(body):
        spun.append(1)
        return b"".join((k + " -2\n").encode() for k in body.decode().split("\n"))

    be2, posts2, _m2 = _batch_backend(gw, all_deferred)
    assert be2.read_batch([a, b]) == {}
    assert len(posts2) == 1, f"a round that served nothing was retried {len(posts2)} times"


def test_read_batch_is_a_NO_OP_without_a_book_grant():
    """A per-object capability cannot cover a list, so the caller must always be able to fall back."""
    gw = FakeGateway()
    mint, _calls = _counting_mint()
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post)   # no book_mint
    assert be.read_batch([blake3_kuri(b"x")]) == {}


def test_read_batch_degrades_on_a_MALFORMED_stream_instead_of_raising():
    """A parse failure must degrade to per-object fetching, never fail a clone — so whatever whole frames
    were readable are kept and the rest are simply absent."""
    gw = FakeGateway()
    good = blake3_kuri(b"good")

    def truncated(_body):
        return _frame(good.encode(), b"good") + b"blake3://deadbeef 999\nonly-a-few-bytes"

    be, _p, _m = _batch_backend(gw, truncated)
    got = be.read_batch([good, "blake3://deadbeef"])
    assert got == {good: b"good"}, got


# ---- the review-gate findings on read_batch, each pinned -----------------------------------------------

def test_read_batch_RENEWS_a_stale_book_grant_instead_of_spending_it():
    """THE BLOCKER. It read `self._book_grant[0]` raw, so it never applied the expiry margin `_grant`
    exists for. The index mints a 300s capability, so any transfer still running after ~4.5 minutes — i.e.
    every clone this route was built for — POSTed an expired token, took a 403, swallowed it and returned
    `{}`. The level then paid per object, silently, and the grant was never renewed on this path because
    nothing in it looked at the clock. The slow path was the default for exactly the clones worth batching.
    """
    import time
    gw = FakeGateway()
    payload = b"renewed"
    kuri = blake3_kuri(payload)
    caps_seen = []

    minted = []

    def bmint(_book):
        minted.append(1)
        # first call (prefetch_book) hands out a token that is ALREADY inside the expiry margin
        if len(minted) == 1:
            return "STALE", time.time() + 1
        return "FRESH", time.time() + 3600

    def post(_url, data, headers):
        caps_seen.append(headers[CAPABILITY_HEADER])
        # ONE kuri is asked for here, so framing `payload` for each is exact rather than forgiving. Asserted
        # below so a later edit that widens the request cannot quietly turn this into a double that answers
        # every kuri with the same bytes — the shape that made an earlier test pass under its own mutation.
        asked = data.decode().split("\n")
        assert asked == [kuri], f"this responder is only honest for the single kuri: {asked}"
        return _frame(kuri.encode(), payload)

    mint, mint_calls = _counting_mint()
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=post, book_mint=bmint)
    be.prefetch_book()
    assert be._book_grant[0] == "STALE", "fixture did not seat the stale grant — the rest is vacuous"

    got = be.read_batch([kuri])

    assert got == {kuri: payload}, "a renewable grant must not fail the batch"
    assert caps_seen == ["FRESH"], f"the batch spent {caps_seen} — a stale capability reached the server"
    assert mint_calls == [], "renewal must go through the book mint, not per-object mints"


def test_read_batch_OMITS_an_absent_object_and_does_not_re_ask_for_it():
    """The `-1` half of the contract, which had no test at all — the reason a mutation making `-1` retry
    like `-2` left the whole suite green.

    `-1` and `-2` mean different things and the difference is the client's whole retry rule: deferred is
    "ask again and you will get it", absent is "this gateway does not hold it, go fetch it yourself". A
    miss does not become a hit by asking twice.
    """
    gw = FakeGateway()
    served_payload, deferred_payload = b"here", b"later"
    here = blake3_kuri(served_payload)
    gone = blake3_kuri(b"not-on-this-gateway")
    later = blake3_kuri(deferred_payload)
    rounds = []

    def responder(body):
        asked = body.decode().split("\n")
        rounds.append(asked)
        if len(rounds) == 1:
            return (_frame(here.encode(), served_payload)
                    + gone.encode() + b" -1\n"
                    + later.encode() + b" -2\n")
        return _frame(later.encode(), deferred_payload)

    be, posts, _m = _batch_backend(gw, responder)
    got = be.read_batch([here, gone, later])

    assert got == {here: served_payload, later: deferred_payload}
    assert gone not in got, "an absent object was returned as if served"
    assert len(rounds) == 2, f"expected one retry round for the deferral, got {len(rounds)}"
    assert rounds[1] == [later], f"round 2 must ask ONLY the deferred kuri, not {rounds[1]}"
    assert gone not in rounds[1], "an absent object was re-asked — `-1` is not `-2`"


def test_read_batch_IGNORES_kuris_it_never_asked_for():
    """The one rule `prefetch`, `prefetch_write` and `prefetch_presence` each state and enforce, and this
    did not. A server naming kuris nobody requested could seed the result — and a `-2` for an unrequested
    kuri went into `pending`, so the NEXT round went and asked for a kuri the caller never wanted. A
    response is untrusted input even from a server we hold a capability against."""
    gw = FakeGateway()
    asked_for = blake3_kuri(b"mine")
    ghost_payload = b"unsolicited"
    ghost = blake3_kuri(ghost_payload)
    ghost_deferred = blake3_kuri(b"also-not-mine")
    rounds = []

    def responder(body):
        rounds.append(body.decode().split("\n"))
        if len(rounds) == 1:
            return (_frame(asked_for.encode(), b"mine")
                    + _frame(ghost.encode(), ghost_payload)      # correctly framed, correctly hashed…
                    + ghost_deferred.encode() + b" -2\n")        # …and neither was requested
        return b""

    be, _posts, _m = _batch_backend(gw, responder)
    got = be.read_batch([asked_for])

    assert got == {asked_for: b"mine"}, f"an unrequested object was accepted: {sorted(got)}"
    assert len(rounds) == 1, f"an unrequested `-2` triggered another round: {rounds}"


def test_read_batch_CHUNKS_at_the_media_servers_ceiling_rather_than_losing_the_level():
    """Over its ceiling the media server refuses the WHOLE request (400), so an un-chunked wide folder got
    ZERO objects rather than several batches. And the ceiling is the MEDIA server's 4096, not the index's
    128 — borrowing the wrong one works but costs 32x the requests on the layouts this exists for."""
    from content.gateway_backend import _BATCH_MAX_KURIS
    gw = FakeGateway()
    n = _BATCH_MAX_KURIS + 7
    payloads = {blake3_kuri(f"o-{i}".encode()): f"o-{i}".encode() for i in range(n)}
    sizes = []

    def responder(body):
        asked = body.decode().split("\n")
        sizes.append(len(asked))
        if len(asked) > _BATCH_MAX_KURIS:
            raise AssertionError(f"sent {len(asked)} kuris — the server would refuse the whole request")
        return b"".join(_frame(k.encode(), payloads[k]) for k in asked)

    be, _posts, _m = _batch_backend(gw, responder)
    got = be.read_batch(list(payloads))

    assert got == payloads, f"chunking lost objects: {len(got)} of {n}"
    assert len(sizes) == 2 and sizes == [_BATCH_MAX_KURIS, 7], sizes


def test_read_batch_LATCHES_a_media_server_with_no_batch_route():
    """A server that predates the route answers 404 and will not grow one mid-transfer, so re-asking every
    level is a wasted POST per level for the rest of the clone — uncounted, and therefore invisible."""
    import urllib.error
    gw = FakeGateway()
    posts = []

    def post(url, _data, _headers):
        posts.append(url)
        raise urllib.error.HTTPError(url, 404, "no such route", {}, None)

    mint, _mc = _counting_mint()
    import time as _t
    bmint, _c = _book_mint(cap="BOOKCAP", expires_at=_t.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=post, book_mint=bmint)
    be.prefetch_book()

    assert be.read_batch([blake3_kuri(b"a")]) == {}
    assert be.read_batch([blake3_kuri(b"b")]) == {}
    assert be.read_batch([blake3_kuri(b"c")]) == {}
    assert len(posts) == 1, f"{len(posts)} POSTs to a server with no batch route — the latch did not hold"
    assert be.batch_route_refusals == 1, "a deployment stuck on the slow path must be countable"


def test_read_batch_follows_a_media_421_ONCE_like_every_other_route():
    """`read`, `write` and `prefetch_book` all follow a media 421 to the rebound endpoint. This did not, so
    a book whose media binding had moved lost batching entirely — quietly, since the fallback works.

    Shaped like `test_media_421_re_resolves_once_and_retries_the_new_endpoint`: the resolver starts on the
    STALE base and `handle_misdirect` is what advertises the new one. A resolver already pointing elsewhere
    would make `self._media` elsewhere from construction, so no 421 would ever happen and the test would
    pass over the ordinary path — which is what its first writing did.
    """
    import urllib.error
    gw = FakeGateway()
    payload = b"rebound"
    kuri = blake3_kuri(payload)
    urls = []
    resolver = EndpointResolver(static_endpoints={"media": "https://A-media"})

    def post(url, data, _headers):
        urls.append(url)
        if url.startswith("https://A-media"):
            raise urllib.error.HTTPError(url, 421, "not mine", {}, None)
        asked = data.decode().split("\n")
        assert asked == [kuri], f"this responder is only honest for the single kuri: {asked}"
        return _frame(kuri.encode(), payload)

    mint, _mc = _counting_mint()
    import time as _t
    bmint, _c = _book_mint(cap="BOOKCAP", expires_at=_t.time() + 3600)
    be = HttpGatewayBackend("https://A-media", BOOK, mint, get=gw.get, post=post, book_mint=bmint,
                            resolver=resolver)
    be.prefetch_book()
    assert be._media.startswith("https://A-media"), "fixture must start on the stale base"

    orig = resolver.handle_misdirect
    resolver.handle_misdirect = lambda book, body: {"index": None, "media": "https://B-media"}
    try:
        got = be.read_batch([kuri])
    finally:
        resolver.handle_misdirect = orig

    assert got == {kuri: payload}, f"the 421 was not followed: {urls}"
    assert len(urls) == 2, f"expected A (421) then B, got {urls}"
    assert urls[0].startswith("https://A-media") and urls[1].startswith("https://B-media"), urls
    assert not be._batch_unavailable, "a 421 is a reroute, never a missing route"


def test_read_batch_returns_what_it_had_when_the_POST_itself_fails():
    """The `try/except` around the POST, which was inert — nothing exercised a transport failure, so
    deleting it left the suite green. A network error must degrade to the per-object path, not raise out of
    a store read."""
    gw = FakeGateway()

    def post(_url, _data, _headers):
        raise OSError("connection reset")

    mint, _mc = _counting_mint()
    import time as _t
    bmint, _c = _book_mint(cap="BOOKCAP", expires_at=_t.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=post, book_mint=bmint)
    be.prefetch_book()

    assert be.read_batch([blake3_kuri(b"x")]) == {}
    assert not be._batch_unavailable, "a transport error is not proof the route is absent"
    assert be.batch_route_refusals == 0


def test_read_batch_stops_at_a_MALFORMED_frame_header_keeping_what_came_before():
    """The `except ValueError` on the length field, which had no test. A header with no parsable length
    stops the parse, keeping the frames already read — the caller fetches the rest per object."""
    gw = FakeGateway()
    good_payload = b"first"
    good = blake3_kuri(good_payload)
    other = blake3_kuri(b"second")

    def responder(_body):
        return _frame(good.encode(), good_payload) + b"this-line-has-no-length\n" + _frame(
            other.encode(), b"second")

    be, _posts, _m = _batch_backend(gw, responder)
    got = be.read_batch([good, other])

    assert got == {good: good_payload}, f"expected only the frame before the malformed header: {sorted(got)}"


class _RacedGrant(HttpGatewayBackend):
    """A backend whose `_book_grant` goes None on its Nth READ, which is the only way to place a concurrent
    writer between two reads of it deterministically.

    Nulling the attribute BEFORE the reads does not reproduce the bug — the buggy code's own
    `is not None` guard catches that, which is why the first version of this test passed under the
    mutation it was written for. The failure needs the writer landing BETWEEN the guard and the subscript.
    """

    def __init__(self, *a, none_from_read=None, **kw):
        self._slot = None
        self._reads = 0
        self._none_from_read = none_from_read
        super().__init__(*a, **kw)

    @property
    def _book_grant(self):
        self._reads += 1
        if self._none_from_read is not None and self._reads >= self._none_from_read:
            return None
        return self._slot

    @_book_grant.setter
    def _book_grant(self, value):
        self._slot = value


def test_book_cap_does_not_CRASH_when_the_grant_is_retired_between_two_reads():
    """THE RACE the extraction reintroduced. `prefetch_book()` succeeding does not mean `self._book_grant`
    is still set when the NEXT line reads it — `read` retires the grant on a book-grant refusal, this
    method nulls it before renewing, and `_grant` runs under `pmap`'s threads.

    `if self.prefetch_book() and self._book_grant is not None: return self._book_grant[0]` is two reads of
    a value another thread writes between them, and the failure is `TypeError: 'NoneType' object is not
    subscriptable` raised out of a store read — which `exists()` swallows into "absent", the worst shape
    this file has. Binding once to a local, as the code before the extraction did, cannot express it.

    `_book_cap` reads the attribute at the top, then once more after renewing: two reads, so a third read
    returning None is harmless to the correct version and fatal to the two-read one.
    """
    import time
    gw = FakeGateway()
    mint, _mc = _counting_mint()
    bmint, _c = _book_mint(cap="RENEWED", expires_at=time.time() + 3600)
    be = _RacedGrant(MEDIA, BOOK, mint, get=gw.get, post=lambda *a: b"", book_mint=bmint,
                     none_from_read=3)
    be._slot = ("STALE", time.time() + 1)      # inside the expiry margin → the renewal path
    be._reads = 0

    cap = be._book_cap()                        # must not raise
    assert cap == "RENEWED", f"the renewed grant was not returned: {cap!r}"
    assert be._reads == 2, f"expected exactly two reads of the attribute, got {be._reads}"


def test_a_media_server_answering_405_latches_like_a_404():
    """405 is the other definitive "no such route" — a server that has the path but not the method."""
    import urllib.error, time
    gw = FakeGateway()
    posts = []

    def post(url, _data, _headers):
        posts.append(url)
        raise urllib.error.HTTPError(url, 405, "method not allowed", {}, None)

    mint, _mc = _counting_mint()
    bmint, _c = _book_mint(cap="BOOKCAP", expires_at=time.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=post, book_mint=bmint)
    be.prefetch_book()

    assert be.read_batch([blake3_kuri(b"a")]) == {}
    assert be.read_batch([blake3_kuri(b"b")]) == {}
    assert len(posts) == 1 and be.batch_route_refusals == 1


def test_a_REBOUND_endpoint_with_no_batch_route_latches_too():
    """A 421 says "ask them", and if `them` has no batch route then this deployment has none. Without the
    latch on the retry, a rebound book paid a wasted POST on every level for the rest of the clone — which
    is the case the latch exists for."""
    import urllib.error, time
    gw = FakeGateway()
    resolver = EndpointResolver(static_endpoints={"media": "https://A-media"})
    posts = []

    def post(url, _data, _headers):
        posts.append(url)
        code = 421 if url.startswith("https://A-media") else 404
        raise urllib.error.HTTPError(url, code, "no", {}, None)

    mint, _mc = _counting_mint()
    bmint, _c = _book_mint(cap="BOOKCAP", expires_at=time.time() + 3600)
    be = HttpGatewayBackend("https://A-media", BOOK, mint, get=gw.get, post=post, book_mint=bmint,
                            resolver=resolver)
    be.prefetch_book()
    original = resolver.handle_misdirect
    resolver.handle_misdirect = lambda book, body: {"index": None, "media": "https://B-media"}
    try:
        assert be.read_batch([blake3_kuri(b"a")]) == {}
        assert len(posts) == 2, f"expected A (421) then B (404): {posts}"
        assert be._batch_unavailable, "the rebound endpoint's 404 did not latch"
        assert be.read_batch([blake3_kuri(b"b")]) == {}
        assert len(posts) == 2, f"a latched backend asked again: {posts}"
    finally:
        resolver.handle_misdirect = original


def test_one_failing_chunk_does_not_lose_the_chunks_around_it():
    """The property the POST-failure test's NAME claimed and its body did not check: a transport error on
    one chunk must cost that chunk, not the request. With three chunks and the middle one failing, the
    caller should still get the first and the third — and take the per-object path for the rest."""
    from content.gateway_backend import _BATCH_MAX_KURIS
    gw = FakeGateway()
    n = 2 * _BATCH_MAX_KURIS + 5
    payloads = {blake3_kuri(f"c-{i}".encode()): f"c-{i}".encode() for i in range(n)}
    calls = []

    def responder(body):
        asked = body.decode().split("\n")
        calls.append(len(asked))
        if len(calls) == 2:
            raise OSError("chunk 2 died in transit")
        return b"".join(_frame(k.encode(), payloads[k]) for k in asked)

    be, _posts, _m = _batch_backend(gw, responder)
    got = be.read_batch(list(payloads))

    assert len(calls) == 3, f"a failed chunk stopped the request: {calls}"
    assert len(got) == n - _BATCH_MAX_KURIS, f"expected all but the dead chunk, got {len(got)}"
    assert all(got[k] == payloads[k] for k in got)
    assert not be._batch_unavailable, "a transport error is not proof the route is absent"


def test_one_malformed_kuri_does_not_cost_the_whole_batch():
    """The media server parses every line of the body and answers 400 for the WHOLE request if any one is
    not a content address. So a single malformed entry in a level used to cost the entire chunk its batch,
    and a hundred healthy objects were fetched one at a time because of one bad one.

    Dropped before sending instead: it is absent from the result, which already means "fetch it yourself",
    and `read` raises there with a real error in the place that owns it."""
    gw = FakeGateway()
    good_a, good_b = b"first", b"second"
    ka, kb = blake3_kuri(good_a), blake3_kuri(good_b)
    payloads = {ka: good_a, kb: good_b}

    def responder(body):
        asked = body.decode().split("\n")
        assert all(_is_content_address(k) for k in asked), f"a malformed kuri was sent: {asked}"
        return b"".join(_frame(k.encode(), payloads[k]) for k in asked)

    be, posts, _m = _batch_backend(gw, responder)
    got = be.read_batch([ka, "not-a-kuri", kb, "blake3://NOTHEX", "blake3://"])

    assert got == payloads, f"the healthy objects did not survive a malformed sibling: {sorted(got)}"
    assert len(posts) == 1, "the batch was abandoned rather than sent without the bad entries"


def test_the_kuri_filter_matches_what_the_media_server_accepts():
    """Kept in step with `Kuri::parse` in vendor/mnem-media-server/src/lib.rs. Rejecting a kuri the server
    WOULD have accepted silently drops that object out of every batch forever, so this is pinned in both
    directions rather than only on the rejections."""
    accepted = ["blake3://" + "a" * 64, "blake3://0123456789abcdef", "sha256://beef", "b3://0"]
    refused = ["", "blake3://", "://abc", "blake3:/abc", "bare-digest", "blake3://ABCDEF",
               "BLAKE3://abc", "blake3://xyz", "blake3://ab cd", "blake3://../etc/passwd",
               "blake3://abc/def"]
    for k in accepted:
        assert _is_content_address(k), f"refused a kuri the media server accepts: {k!r}"
    for k in refused:
        assert not _is_content_address(k), f"accepted a kuri the media server refuses: {k!r}"


# ---- the grant nothing acquired --------------------------------------------------------------------

def test_a_read_ACQUIRES_the_book_grant_without_anyone_calling_prefetch_book():
    """THE DEFECT EVERY TEST IN THIS FILE HID. `prefetch_book` was called from nowhere in the codebase
    except this class's own renewal path — `git grep prefetch_book` outside tests returned only comments —
    so in production `self._book_grant` was always None, `_grant` skipped its book branch, `read_batch`
    early-returned `{}`, and the whole book-scoped capability (#622-#629) was INERT.

    Every existing test passed because it calls `prefetch_book()` itself, and so did every live probe.
    Verifying a mechanism is not verifying that anything reaches it — so this test is written the way
    production calls it: construct the backend and READ."""
    import time
    gw = FakeGateway()
    data = b"acquired lazily"
    kuri = blake3_kuri(data)
    gw.blobs[kuri] = data
    mint, mint_calls = _counting_mint()
    bmint, book_calls = _book_mint(cap="BOOKCAP", expires_at=time.time() + 3600)

    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, book_mint=bmint)
    assert be._book_grant is None, "the fixture must start with no grant, as production does"

    assert be.read(kuri) == data

    assert be._book_grant is not None, "a read did not acquire the book grant"
    assert len(book_calls) == 1, f"expected exactly one book mint, got {len(book_calls)}"
    assert mint_calls == [], f"a per-object capability was minted despite a book grant: {mint_calls}"


def test_read_batch_works_on_a_backend_nobody_prefetched():
    """The same defect at the batch route: its early return tested `self._book_grant is None`, which was
    true for every backend in production, so the route this whole line of work exists for could not fire."""
    gw = FakeGateway()
    payloads = {blake3_kuri(f"b-{i}".encode()): f"b-{i}".encode() for i in range(4)}

    def responder(body):
        asked = body.decode().split("\n")
        return b"".join(_frame(k.encode(), payloads[k]) for k in asked)

    import time
    posts = []

    def post(url, data, headers):
        posts.append(headers.get(CAPABILITY_HEADER))
        return responder(bytes(data))

    mint, mint_calls = _counting_mint()
    bmint, _bc = _book_mint(cap="BOOKCAP", expires_at=time.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=post, book_mint=bmint)
    assert be._book_grant is None, "the fixture must start with no grant"

    got = be.read_batch(list(payloads))

    assert got == payloads, "the batch did not fire on a backend nobody prefetched"
    assert posts == ["BOOKCAP"], f"the batch spent {posts} — it must spend the acquired book grant"
    assert mint_calls == [], "a batch must not pay a per-object mint"


def test_acquisition_is_attempted_ONCE_when_the_index_cannot_mint_one():
    """A deployment whose index does not offer the route must not pay a failed round trip before every
    read. One attempt per backend, then the documented per-object degrade — a clone is one instance, so
    this is once per clone rather than once per object."""
    gw = FakeGateway()
    data = b"no grant here"
    kuri = blake3_kuri(data)
    gw.blobs[kuri] = data
    attempts = []

    def failing_book_mint(_book):
        attempts.append(1)
        raise RuntimeError("index does not offer /authorize-prefix")

    mint, mint_calls = _counting_mint()
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, book_mint=failing_book_mint)

    for _ in range(5):
        assert be.read(kuri) == data

    assert len(attempts) == 1, f"tried to acquire {len(attempts)} times — once per instance, not per read"
    assert len(mint_calls) == 5, "each read must still be authorized per object when there is no grant"


def test_ONE_transient_renewal_failure_does_not_disable_the_grant_forever(monkeypatch):
    """A boolean latch turned a single 502 into a permanent, SILENT downgrade.

    `_book_cap` re-enters the acquire branch after a failed renewal — it drops the stale grant first — so
    a `_book_grant_attempted` flag set once was never cleared, and every read after that blip paid a
    per-object mint while `book_mint` would have succeeded on any of them. `_book_grant_unavailable`
    stayed False and `book_grant_refusals` stayed 0, so the observability this file exists for reported a
    healthy deployment. Measured before the fix: one blip at 4.6 minutes, then 21 per-object mints over
    the following ten with zero further book mints.

    It also contradicted `prefetch_book`'s own docstring, which refuses to latch a transient failure
    precisely so one blip cannot keep a whole deployment on the slow path."""
    import content.gateway_backend as gb
    gw = FakeGateway()
    data = b"through a blip"
    kuri = blake3_kuri(data)
    gw.blobs[kuri] = data

    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(gb._time, "time", lambda: clock["t"])

    fail_next = {"on": False}
    book_calls = []

    def bmint(_book):
        book_calls.append(clock["t"])
        if fail_next["on"]:
            raise RuntimeError("502 from the index")
        return "BOOKCAP", clock["t"] + 300          # the index's real 300s TTL

    mint, mint_calls = _counting_mint()
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, book_mint=bmint)

    assert be.read(kuri) == data                    # acquires
    assert len(book_calls) == 1 and mint_calls == []

    clock["t"] += 280                               # inside the expiry margin -> renewal is due
    fail_next["on"] = True
    assert be.read(kuri) == data                    # renewal fails; this read degrades, which is correct
    fail_next["on"] = False

    before = len(mint_calls)
    clock["t"] += gb.BOOK_GRANT_RETRY_SECONDS + 1   # the backoff window opens
    for _ in range(5):
        assert be.read(kuri) == data

    assert len(book_calls) >= 3, "the grant was never re-acquired after a transient failure"
    assert len(mint_calls) - before <= 1, (
        f"{len(mint_calls) - before} per-object mints after the blip — the backend never recovered")
    assert not be._book_grant_unavailable, "a transient failure must not latch the definitive flag"


def test_a_failing_index_is_retried_at_most_once_per_backoff_window(monkeypatch):
    """The other side of the same constant. An index that genuinely cannot mint a book grant must cost one
    failed round trip per window, not one per read — that was the boolean's whole purpose, and dropping it
    for a timer must not give that back."""
    import content.gateway_backend as gb
    gw = FakeGateway()
    data = b"no grant"
    kuri = blake3_kuri(data)
    gw.blobs[kuri] = data
    clock = {"t": 2_000_000.0}
    monkeypatch.setattr(gb._time, "time", lambda: clock["t"])
    attempts = []

    def bmint(_book):
        attempts.append(clock["t"])
        raise RuntimeError("this index has no /authorize-prefix")

    mint, mint_calls = _counting_mint()
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, book_mint=bmint)

    for _ in range(10):
        assert be.read(kuri) == data                # no clock movement: one window
    assert len(attempts) == 1, f"{len(attempts)} book mints inside one backoff window"
    assert len(mint_calls) == 10, "each read must still be authorized per object"

    clock["t"] += gb.BOOK_GRANT_RETRY_SECONDS + 1
    assert be.read(kuri) == data
    assert len(attempts) == 2, "the next window must allow exactly one more attempt"


def test_an_unparseable_expiry_does_not_raise_out_of_a_read():
    """`float(expires_at)` sat OUTSIDE `prefetch_book`'s `try`, and the acquire path made `prefetch_book`
    reachable from `read()` — so an index answering with an ISO string raised `ValueError` out of a store
    read, and through `exists()` reported a PRESENT object absent.

    The first fix guarded `_book_cap` instead, where it could never fire: `_book_grant` is only ever
    assigned in `prefetch_book`, already coerced. Deleting that guard left the suite unchanged."""
    gw = FakeGateway()
    data = b"served anyway"
    kuri = blake3_kuri(data)
    gw.blobs[kuri] = data
    mint, mint_calls = _counting_mint()

    def iso_book_mint(_book):
        return "BOOKCAP", "2026-08-24T10:00:00Z"      # an ISO expiry, not epoch seconds

    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, book_mint=iso_book_mint)

    assert be.read(kuri) == data, "a malformed expiry raised out of a store read"
    assert be.exists(kuri) is True, "a present object was reported absent"
    assert be._book_grant is None, "an uninterpretable expiry must not be stored as a live grant"
    assert not be._book_grant_unavailable, "the route answered — this is not a definitive refusal"
    assert mint_calls, "the read must still be authorized per object"


# --- BookGrantMemory: a refusal learned by one backend is known to the next -------------------------

class _HttpFail(Exception):
    """What urllib raises: an error carrying the HTTP status as `.code`."""
    def __init__(self, code, msg=""):
        super().__init__(f"{code} {msg}")
        self.code = code


def _refusing_media(gw, *, code=404, times=None):
    """A media server that fails a book-grant GET with `code` — `times` times, or always.

    404 is what the live tenant answers ("not held by this gateway": its bucket is not mounted)."""
    from content.transport import KURI_HEADER
    real_get = gw.get
    left = {"n": times}

    def get(url, headers):
        if KURI_HEADER in headers and (left["n"] is None or left["n"] > 0):
            if left["n"] is not None:
                left["n"] -= 1
            raise _HttpFail(code, "not held by this gateway" if code == 404 else "try again")
        return real_get(url, headers)
    return get


def test_a_REFUSAL_learned_by_one_backend_is_not_paid_again_by_the_next():
    """**MEASURED: 26 `/authorize-prefix` calls and 26 objects fetched TWICE in one store**, because the
    factory builds a new backend per `book_store()` and the refusal was remembered per instance. Every
    backend of one deployment now shares a `BookGrantMemory`: the first learns the refusal the way it
    always did, and the second never asks for a book grant, never spends one on a doomed GET, and reads
    each object exactly once through the per-object path."""
    import time

    from content.gateway_backend import BookGrantMemory

    gw = FakeGateway()
    kuris = _stocked(gw, 2)
    memory = BookGrantMemory()
    bmint, book_asks = _book_mint(expires_at=time.time() + 3600)
    get = _refusing_media(gw)

    first_mint, _ = _counting_mint()
    first = HttpGatewayBackend(MEDIA, BOOK, first_mint, get=get, post=gw.post, book_mint=bmint,
                               grant_memory=memory)
    assert first.prefetch_book() is True
    assert first.read(kuris[0])
    assert first.book_grant_refusals == 1 and memory.refused(BOOK), "the first backend did not learn it"

    asked_before = len(book_asks)
    gets = []

    def counting(url, headers):
        gets.append(url)
        return get(url, headers)

    second_mint, second_mints = _counting_mint()
    second = HttpGatewayBackend(MEDIA, BOOK, second_mint, get=counting, post=gw.post, book_mint=bmint,
                                grant_memory=memory)
    assert second.prefetch_book() is False, "the second backend asked for a grant already refused"
    assert len(book_asks) == asked_before, "the second backend re-asked the index for a book grant"
    assert second.read(kuris[1])
    assert len(gets) == 1 and second_mints == [kuris[1]], (
        f"the second backend read the object {len(gets)} time(s) — it paid the refusal again")


def test_a_backend_WITHOUT_shared_memory_behaves_exactly_as_before():
    """The control, and the compatibility promise: two backends built without a shared memory each learn
    the refusal for themselves — today's per-instance behaviour, unchanged."""
    import time

    gw = FakeGateway()
    kuris = _stocked(gw, 2)
    bmint, book_asks = _book_mint(expires_at=time.time() + 3600)
    get = _refusing_media(gw)
    for k in kuris:
        mint, _ = _counting_mint()
        be = HttpGatewayBackend(MEDIA, BOOK, mint, get=get, post=gw.post, book_mint=bmint)
        assert be.prefetch_book() is True, "without shared memory each backend must still try"
        assert be.read(k) and be.book_grant_refusals == 1
    assert len(book_asks) == 2


def test_a_remembered_refusal_EXPIRES_so_a_server_that_gains_a_mount_is_asked_again():
    from content.gateway_backend import BookGrantMemory

    clock = {"t": 1000.0}
    memory = BookGrantMemory(ttl=600, now=lambda: clock["t"])
    memory.note_refused(BOOK)
    assert memory.refused(BOOK)
    clock["t"] += 599
    assert memory.refused(BOOK)
    clock["t"] += 2
    assert not memory.refused(BOOK), "a refusal outlived its TTL — a mounted bucket would never be used"
    assert not memory.refused("another-book"), "a refusal leaked to a book it was not learned for"


def test_a_TRANSIENT_book_grant_failure_is_kept_to_the_backend_that_saw_it():
    """**THE #723 GATE'S FINDING.** A cold-start 503 on the book-grant GET, followed by a per-object retry
    that succeeds, looks exactly like a refusal. Shared, it would turn book grants off for the WHOLE
    deployment for ten minutes on a server that accepts them. So it latches this backend, as it always
    did, and the next backend still asks — and gets the grant."""
    import time

    from content.gateway_backend import BookGrantMemory

    gw = FakeGateway()
    kuris = _stocked(gw, 2)
    memory = BookGrantMemory()
    bmint, book_asks = _book_mint(expires_at=time.time() + 3600)
    get = _refusing_media(gw, code=503, times=1)            # one blip, then a server that works

    first_mint, _ = _counting_mint()
    first = HttpGatewayBackend(MEDIA, BOOK, first_mint, get=get, post=gw.post, book_mint=bmint,
                               grant_memory=memory)
    assert first.prefetch_book() is True and first.read(kuris[0])
    assert first.book_grant_refusals == 1, "the blip should still retire the grant on THIS backend"
    assert not memory.refused(BOOK), "a 503 was shared as a refusal — every backend would lose book grants"

    second_mint, second_mints = _counting_mint()
    second = HttpGatewayBackend(MEDIA, BOOK, second_mint, get=get, post=gw.post, book_mint=bmint,
                                grant_memory=memory)
    assert second.prefetch_book() is True, "the next backend did not even ask for a book grant"
    assert second.read(kuris[1]) and second_mints == [], "the next backend did not spend the grant"


def test_a_book_grant_that_WORKS_heals_a_remembered_refusal():
    """The self-heal: whatever recorded a refusal, a book-grant read that succeeds proves it wrong."""
    import time

    from content.gateway_backend import BookGrantMemory

    gw = FakeGateway()
    kuris = _stocked(gw, 1)
    memory = BookGrantMemory()
    bmint, _asks = _book_mint(expires_at=time.time() + 3600)
    mint, _ = _counting_mint()
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=bmint,
                            grant_memory=memory)
    assert be.prefetch_book() is True               # built before anything was remembered
    memory.note_refused(BOOK)                       # …then another backend (wrongly) records a refusal
    assert be.read(kuris[0])
    assert not memory.refused(BOOK), "a book grant that worked did not clear the remembered refusal"


def test_the_INDEX_saying_no_is_shared_too():
    """The other definitive refusal: `/authorize-prefix` answering 200 with no capability. The first
    backend learns it; a second sharing the memory never asks the index again."""
    from content.gateway_backend import BookGrantMemory

    asks = []

    def no_grant(book):
        asks.append(book)
        return None, None

    gw = FakeGateway()
    memory = BookGrantMemory()
    mint, _ = _counting_mint()
    a = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=no_grant,
                           grant_memory=memory)
    assert a.prefetch_book() is False and len(asks) == 1
    b = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=no_grant,
                           grant_memory=memory)
    assert b.prefetch_book() is False
    assert len(asks) == 1, "the second backend asked the index again after it had already said no"


@pytest.mark.parametrize("code", [408, 421, 425, 429, 500, 502])
def test_a_try_again_status_is_NEVER_shared(code):
    """Pins every "not now" status by name (the #723 gate: emptying the 408/425/429 list survived every
    test). A refusal carrying one of these stays on the backend that saw it."""
    import time

    from content.gateway_backend import BookGrantMemory

    gw = FakeGateway()
    kuris = _stocked(gw, 1)
    memory = BookGrantMemory()
    bmint, _asks = _book_mint(expires_at=time.time() + 3600)
    mint, _ = _counting_mint()
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=_refusing_media(gw, code=code, times=1), post=gw.post,
                            book_mint=bmint, grant_memory=memory)
    assert be.prefetch_book() is True and be.read(kuris[0])
    assert be.book_grant_refusals == 1
    assert not memory.refused(BOOK), f"a {code} was shared as a definitive refusal"



def _grant_proving_gateway(*, media_holds=True):
    """A book-grant gateway whose media server either SERVES on the grant or refuses it (no bytes)."""
    import time
    blobs = {}
    for name in ("p", "q", "r"):
        data = name.encode() * 8
        blobs[blake3_kuri(data)] = data
    batch_calls = []

    def batch_mint(book, kuris):
        batch_calls.append(list(kuris))
        return {k: (f"obj-{k}", None, None) for k in kuris}

    def get(url, headers):
        if headers.get(CAPABILITY_HEADER) == "BOOKCAP" and not media_holds:
            raise RuntimeError("404 not held by this gateway")
        return blobs[url.split("/objects/", 1)[1]]

    mint, _calls = _counting_mint()
    bmint, _b = _book_mint(cap="BOOKCAP", expires_at=time.time() + 3600)
    be = HttpGatewayBackend("https://media", BOOK, mint, get=get, batch_mint=batch_mint, book_mint=bmint)
    return be, list(blobs), batch_calls


def test_prefetch_mints_NOTHING_once_a_read_has_PROVEN_the_book_grant():
    """**THE WASTE, MEASURED:** 14 `/authorize-batch` calls, 19.4 s, in one two-person window — per-object
    grants minted for reads that then took the book grant, as `_grant` always prefers it."""
    be, kuris, batch_calls = _grant_proving_gateway()
    be.read(kuris[0])                                  # served on the book grant → proven
    assert be.prefetch(kuris[1:]) == 0
    assert batch_calls == [], f"minted {batch_calls} after the book grant was proven"


def test_prefetch_still_mints_BEFORE_the_grant_is_proven():
    """Held is not proven: until a read comes back on it, the per-object grants are the fallback."""
    be, kuris, batch_calls = _grant_proving_gateway()
    assert be.prefetch(kuris) == 3 and len(batch_calls) == 1


def test_prefetch_keeps_minting_where_the_media_server_REFUSES_the_grant():
    """A deployment whose media server does not hold the bytes: the grant is never proven, so the
    per-object grants are exactly what its reads use."""
    be, kuris, batch_calls = _grant_proving_gateway(media_holds=False)
    try:
        be.read(kuris[0])
    except Exception:  # noqa: BLE001 — whether this read survives is the fallback's business, not this test's
        pass
    assert be.prefetch(kuris[1:]) == 2 and batch_calls, "stopped minting on a grant nothing ever honoured"


def test_a_BATCH_served_on_the_grant_proves_it_too():
    """The level-batched walk proves the grant through `read_batch`, never through `read` — so a batch
    that came back must count, or the prefetch after it (the gate's read-back) still mints."""
    import time
    payloads = {blake3_kuri(f"g-{i}".encode()): f"g-{i}".encode() for i in range(3)}

    def post(url, data, headers):
        asked = bytes(data).decode().split("\n")
        return b"".join(_frame(k.encode(), payloads[k]) for k in asked)

    batch_calls = []

    def batch_mint(book, kuris):
        batch_calls.append(list(kuris))
        return {k: (f"obj-{k}", None, None) for k in kuris}

    mint, _calls = _counting_mint()
    bmint, _b = _book_mint(cap="BOOKCAP", expires_at=time.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=FakeGateway().get, post=post, book_mint=bmint,
                            batch_mint=batch_mint)
    assert be.read_batch(list(payloads)) == payloads
    assert be.prefetch(list(payloads)) == 0 and batch_calls == []


def _lagging_mount_gateway(lagging: set):
    """A media server that SERVES on the book grant — except for `lagging` kuris, which its mount cannot
    see yet (a just-written object on gcsfuse): those 404 on the grant and serve per object."""
    import io
    import time
    import urllib.error
    blobs = {}
    for name in ("s", "t", "u", "v", "w"):
        data = name.encode() * 8
        blobs[blake3_kuri(data)] = data
    batch_calls, mint_calls = [], []

    def get(url, headers):
        kuri = url.split("/objects/", 1)[1]
        if headers.get(CAPABILITY_HEADER) == "BOOKCAP" and kuri in lagging:
            raise urllib.error.HTTPError(url, 404, "not held", {}, io.BytesIO(b"not held by this gateway"))
        return blobs[kuri]

    def mint(book, kuri):
        mint_calls.append(kuri)
        return f"obj-{kuri}", None

    def batch_mint(book, kuris):
        batch_calls.append(list(kuris))
        return {k: (f"obj-{k}", None, None) for k in kuris}

    bmint, _b = _book_mint(cap="BOOKCAP", expires_at=time.time() + 3600)
    be = HttpGatewayBackend("https://media", BOOK, mint, get=get, batch_mint=batch_mint, book_mint=bmint)
    return be, list(blobs), batch_calls, mint_calls


def test_ONE_miss_on_a_PROVEN_grant_does_not_retire_it_or_share_a_refusal():
    """**THE #729 GATE'S FIND.** A just-written folder the mount cannot see yet 404s on the grant and
    serves per object. Retiring on it — and sharing the refusal, since 404 is definitive — switched book
    grants off across the deployment for ten minutes on the first fresh folder the gate read back."""
    lagging: set = set()
    be, ks, _batch, mints = _lagging_mount_gateway(lagging)
    be.read(ks[0])                                    # proven
    lagging.add(ks[1])
    assert be.read(ks[1])                             # the lagging object: served per object
    assert be._book_grant is not None and not be._book_grant_unavailable, "one miss retired the grant"
    assert be.book_grant_refusals == 0 and not be._grant_memory.refused(BOOK), "a refusal was shared"
    mints.clear()
    be.read(ks[2])
    assert mints == [], "the next read did not go back to the book grant"


def test_THREE_misses_in_a_row_on_a_proven_grant_DO_retire_it_and_prefetch_mints_again():
    """A media server that genuinely stopped honouring the grant (rolled back without its mount) must not
    make every read pay a failed grant GET forever."""
    lagging: set = set()
    be, ks, batch_calls, _mints = _lagging_mount_gateway(lagging)
    be.read(ks[0])
    lagging.update(ks[1:4])
    for k in ks[1:4]:
        be.read(k)
    assert be._book_grant_unavailable and not be._book_grant_proven, "three misses did not retire it"
    assert be.prefetch([ks[4]]) == 1 and batch_calls, "prefetch did not mint after the grant was retired"


def test_prefetch_mints_when_a_PROVEN_grant_can_no_longer_be_renewed():
    """Proven, then the grant expires and renewal fails: `_book_cap()` is None, so the reads will mint per
    object — and `prefetch` must mint for them rather than trust the stale proof (the #729 gate)."""
    import time
    be, ks, batch_calls, _mints = _lagging_mount_gateway(set())
    be.read(ks[0])
    assert be._book_grant_proven
    be._book_grant = ("BOOKCAP", time.time() - 10)      # expired
    be._book_mint = lambda book: (_ for _ in ()).throw(RuntimeError("index down"))
    assert be.prefetch(ks[1:3]) == 2 and batch_calls == [ks[1:3]]


def test_a_batch_that_serves_NOTHING_does_not_prove_the_grant():
    """Only a batch that came BACK proves the media server honours the grant; an all-absent answer says
    nothing, and the prefetch after it must still mint."""
    import time
    kuris = [blake3_kuri(f"n-{i}".encode()) for i in range(3)]

    def post(url, data, headers):
        return b"".join(f"{k} -1\n".encode() for k in bytes(data).decode().split("\n"))

    batch_calls = []

    def batch_mint(book, ks):
        batch_calls.append(list(ks))
        return {k: (f"obj-{k}", None, None) for k in ks}

    mint, _calls = _counting_mint()
    bmint, _b = _book_mint(cap="BOOKCAP", expires_at=time.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=FakeGateway().get, post=post, book_mint=bmint,
                            batch_mint=batch_mint)
    assert be.read_batch(kuris) == {}
    assert not be._book_grant_proven
    assert be.prefetch(kuris) == 3 and batch_calls == [kuris]


def test_misses_must_be_IN_A_ROW_a_served_read_between_them_resets_the_count():
    """Three isolated fresh-object misses across a busy session are three lagging objects, not a server
    that stopped honouring the grant — each served read in between says the grant still works."""
    lagging: set = set()
    be, ks, _batch, _mints = _lagging_mount_gateway(lagging)
    be.read(ks[0])
    for miss, hit in ((ks[1], ks[0]), (ks[2], ks[0]), (ks[3], ks[0])):
        lagging.add(miss)
        be.read(miss)
        lagging.discard(miss)
        be.read(hit)
    assert be._book_grant is not None and not be._book_grant_unavailable, "isolated misses retired it"


def test_the_READ_BACK_of_just_written_objects_neither_retires_the_grant_nor_pays_single_mints():
    """**THE #729 GATE, ROUND 2.** The gate reads back every folder the commit just wrote, all at once. If
    the media server does not see them yet, three misses in a row would retire a proven grant — and share
    the refusal — on every commit; and with `prefetch` minting nothing, each would pay a single mint.
    Objects this backend wrote are no evidence, and keep one batched fallback."""
    lagging: set = set()
    be, ks, batch_calls, mints = _lagging_mount_gateway(lagging)
    be._put = lambda book, kuri, data: None             # a signed PUT that lands
    be.read(ks[0])                                       # proven
    fresh = ks[1:5]
    for k in fresh:
        be.write(k, b"")                                 # this backend wrote them…
    lagging.update(fresh)                                # …and the media server cannot see them yet
    batch_calls.clear()
    mints.clear()
    assert be.prefetch(fresh) == len(fresh), "no batched fallback for the fresh objects"
    for k in fresh:
        be.read(k)
    assert be._book_grant is not None and not be._book_grant_unavailable, "the read-back retired the grant"
    assert not be._grant_memory.refused(BOOK), "the read-back shared a refusal deployment-wide"
    assert len(batch_calls) == 1 and mints == [], f"batches {batch_calls}, single mints {mints}"


def test_the_book_WRITE_mint_asks_the_write_prefix_route_with_its_own_scope():
    """The client half of W1: one POST to `/authorize-write-prefix`, its token bound to
    `book_write_scope(book)` — never the read-prefix scope — and a refusal raised, not swallowed."""
    import pytest
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from content import reqauth
    from content.gateway_backend import make_gateway_book_write_mint
    from content.store import ContentError

    key = Ed25519PrivateKey.generate()
    seen = []

    def post_json(url, body):
        seen.append((url, body))
        return (200, {"kuri": "*", "capability": "WCAP", "expires_at": 4600}) if len(seen) == 1 else (403, {})
    mint = make_gateway_book_write_mint(index_base="https://index.example/", requester="5Req",
                                        chain_sign=lambda m: key.sign(m).hex(), now=lambda: 1000,
                                        nonce=lambda: "n1", post_json=post_json)
    assert mint(BOOK) == ("WCAP", 4600)
    url, body = seen[0]
    assert url == "https://index.example/authorize-write-prefix"
    assert body["token"]["kuri"] == reqauth.book_write_scope(BOOK) != reqauth.book_scope(BOOK)
    with pytest.raises(ContentError):
        mint(BOOK)
def test_a_GRANT_obtained_by_one_backend_is_spent_by_the_next_without_asking_again():
    """**MEASURED: 27 `/authorize-prefix` in one OAR store** — the refusal was shared, the grant was not,
    so every `read_shallow` (a new backend each) negotiated the same book grant again. The next backend of
    the same requester now spends the one already held."""
    import time

    from content.gateway_backend import BookGrantMemory

    gw = FakeGateway()
    kuris = _stocked(gw, 3)
    memory = BookGrantMemory()
    bmint, book_asks = _book_mint(expires_at=time.time() + 3600)
    for k in kuris:
        mint, mints = _counting_mint()
        be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=bmint,
                                grant_memory=memory)
        assert be.read(k)
        assert mints == [], "a backend minted per object while a shared book grant was held"
    assert len(book_asks) == 1, f"{len(book_asks)} book-grant asks for three backends of one requester"


def test_a_shared_grant_is_not_spent_past_its_margin_and_a_REFUSED_one_is_forgotten():
    from content.gateway_backend import BookGrantMemory, GRANT_EXPIRY_MARGIN_SECONDS

    clock = {"t": 1000.0}
    memory = BookGrantMemory(now=lambda: clock["t"])
    memory.note_granted(BOOK, "cap-1", 1000.0 + GRANT_EXPIRY_MARGIN_SECONDS + 10)
    assert memory.granted(BOOK) == ("cap-1", 1000.0 + GRANT_EXPIRY_MARGIN_SECONDS + 10)
    assert memory.granted("another-book") is None, "a grant leaked to a book it was not issued for"
    clock["t"] += 11
    assert memory.granted(BOOK) is None, "a grant inside its expiry margin was handed out"
    memory.note_granted(BOOK, "cap-2", clock["t"] + 3600)
    memory.forget_grant(BOOK, "cap-OLD")
    assert memory.granted(BOOK)[0] == "cap-2", "forgetting a stale capability dropped its replacement"
    memory.forget_grant(BOOK, "cap-2")
    assert memory.granted(BOOK) is None
    memory.note_granted(BOOK, "cap-3", clock["t"] + 3600)
    memory.note_refused(BOOK)
    assert memory.granted(BOOK) is None, "a book the server refused still handed out its grant"


def test_a_grant_the_MEDIA_SERVER_refuses_is_not_handed_to_the_next_backend():
    import time

    from content.gateway_backend import BookGrantMemory

    gw = FakeGateway()
    kuris = _stocked(gw, 2)
    memory = BookGrantMemory()
    bmint, _asks = _book_mint(expires_at=time.time() + 3600)
    get = _refusing_media(gw)
    mint, _ = _counting_mint()
    first = HttpGatewayBackend(MEDIA, BOOK, mint, get=get, post=gw.post, book_mint=bmint,
                               grant_memory=memory)
    assert first.read(kuris[0]) and first.book_grant_refusals == 1
    assert memory.granted(BOOK) is None, "the refused grant is still offered to other backends"


def test_a_grant_retired_on_a_TRANSIENT_refusal_is_forgotten_but_the_refusal_is_not_shared():
    """A 503 followed by a successful per-object retry retires the grant on this backend without sharing
    a refusal (#723). The retired capability must not be handed on either: the next backend asks afresh."""
    import time

    from content.gateway_backend import BookGrantMemory

    gw = FakeGateway()
    kuris = _stocked(gw, 1)
    memory = BookGrantMemory()
    bmint, _asks = _book_mint(expires_at=time.time() + 3600)
    mint, _ = _counting_mint()
    first = HttpGatewayBackend(MEDIA, BOOK, mint, get=_refusing_media(gw, code=503, times=1), post=gw.post,
                               book_mint=bmint, grant_memory=memory)
    assert first.read(kuris[0]) and first.book_grant_refusals == 1
    assert not memory.refused(BOOK)
    assert memory.granted(BOOK) is None, "a grant this backend retired was still offered to the next"



def test_a_backend_that_LATCHED_a_refusal_does_not_adopt_a_siblings_grant():
    """The order in `_book_cap` is load-bearing: the refusal check runs BEFORE the shared grant is looked
    at. A backend built while a refusal was shared, or that latched one itself, must not spend a grant a
    sibling minted earlier — that is one refused GET and a retry per adoption (the #734 gate, M9)."""
    import time

    from content.gateway_backend import BookGrantMemory

    gw = FakeGateway()
    kuris = _stocked(gw, 1)
    memory = BookGrantMemory()
    memory.note_granted(BOOK, "SIBLING-CAP", time.time() + 3600)
    bmint, _asks = _book_mint(expires_at=time.time() + 3600)
    mint, mints = _counting_mint()
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=bmint,
                            grant_memory=memory)
    be._book_grant_unavailable = True                 # this backend has latched a refusal
    assert be.read(kuris[0])
    assert mints == kuris, "a latched backend read through a sibling's book grant instead of per object"


def test_a_STALE_grant_is_renewed_from_a_sibling_before_asking_the_index():
    import time

    from content.gateway_backend import BookGrantMemory

    gw = FakeGateway()
    kuris = _stocked(gw, 1)
    memory = BookGrantMemory()
    bmint, asks = _book_mint(expires_at=time.time() + 3600)
    mint, _ = _counting_mint()
    be = HttpGatewayBackend(MEDIA, BOOK, mint, get=gw.get, post=gw.post, book_mint=bmint,
                            grant_memory=memory)
    be._book_grant = ("OLD-CAP", time.time() + 1)     # inside the expiry margin: stale
    memory.note_granted(BOOK, "FRESH-CAP", time.time() + 3600)
    assert be._book_cap() == "FRESH-CAP" and asks == [], "renewed at the index while a sibling held a fresh one"


# ---- W3: the commit's writes on ONE book write grant (docs/book-write-capability-plan.md) ------------

class PutGateway(FakeGateway):
    """`FakeGateway` plus the media server's bulk write routes, answering the way the real ones do: every
    frame re-derived, `ok`/`held`/`mismatch`/`failed` per frame, a book WRITE capability only.

    `put` writes every frame it is sent (the real route writes a request's frames concurrently and carries
    on after a failure). `put-levels` (part 11) splits its body at the `--` barrier lines, writes level k
    only after every frame of level k-1 answered ok/held, and answers every frame after a failed level
    `skipped`, unwritten. `route_missing` 405s `put` (a media server predating W2); `levels_missing` 404s
    `put-levels` only (a server with `put` that predates part 11). A kuri in `fail` answers `failed` on
    either route (a write the store refused)."""

    def __init__(self, *, route_missing=False, levels_missing=False, fail=(), drop_lines=()):
        super().__init__()
        #: kuris whose response LINE put-levels leaves out (a short / truncated 200 body) — the frame itself
        #: is still written, as a server that answered before the body was cut would have.
        self.drop_lines = set(drop_lines)
        self.put_requests: list = []
        self.levels_requests: list = []          # per request: its levels, each a list of kuris
        self.route_missing = route_missing
        self.levels_missing = levels_missing
        self.fail = set(fail)

    def _frames(self, data):
        frames, i = [], 0
        while i < len(data):
            nl = data.index(b"\n", i)
            kuri, n = data[i:nl].decode().rsplit(" ", 1)
            frames.append((kuri, data[nl + 1: nl + 1 + int(n)]))
            i = nl + 1 + int(n)
        return frames

    def _levels(self, data):
        levels, level, i = [], [], 0
        while i < len(data):
            if data.startswith(b"--\n", i):
                assert level, "an empty level or a leading barrier: the real server answers 400"
                levels.append(level)
                level, i = [], i + 3
                continue
            nl = data.index(b"\n", i)
            kuri, n = data[i:nl].decode().rsplit(" ", 1)
            level.append((kuri, data[nl + 1: nl + 1 + int(n)]))
            i = nl + 1 + int(n)
        assert level, "a trailing barrier: the real server answers 400"
        levels.append(level)
        return levels

    def _store_frame(self, kuri, body):
        if blake3_kuri(body) != kuri:
            return f"{kuri} mismatch"
        if kuri in self.fail:
            return f"{kuri} failed"
        if kuri in self.blobs:
            return f"{kuri} held"
        self.blobs[kuri] = body
        return f"{kuri} ok"

    def post(self, url, data, headers):
        data = bytes(data)
        if url.endswith("/objects/put-levels"):
            if self.levels_missing or self.route_missing:
                raise _HttpFail(404, "not found")
            assert headers[CAPABILITY_HEADER] == "WCAP", "the ordered write was sent without the book write grant"
            levels = self._levels(data)
            self.levels_requests.append([[k for k, _b in level] for level in levels])
            lines, failed = [], False
            for level in levels:
                if failed:
                    lines += [f"{k} skipped" for k, _b in level]
                    continue
                answered = [self._store_frame(k, b) for k, b in level]
                failed = any(not (a.endswith(" ok") or a.endswith(" held")) for a in answered)
                lines += answered
            lines = [ln for ln in lines if ln.rsplit(" ", 1)[0] not in self.drop_lines]
            return ("\n".join(lines) + "\n").encode()
        if not url.endswith("/objects/put"):
            return super().post(url, data, headers)
        if self.route_missing:
            raise _HttpFail(405, "method not allowed")
        assert headers[CAPABILITY_HEADER] == "WCAP", "the bulk write was sent without the book write grant"
        frames = self._frames(data)
        self.put_requests.append([k for k, _b in frames])
        return ("\n".join(self._store_frame(k, b) for k, b in frames) + "\n").encode()


def _write_mint(calls=None):
    def mint(book):
        if calls is not None:
            calls.append(book)
        return "WCAP", 10**10
    return mint


def test_write_batch_writes_a_level_in_ONE_request_on_the_book_write_grant():
    gw = PutGateway()
    asks = []
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint(asks))
    items = [(blake3_kuri(b), b) for b in (b"one", b"two", b"three")]
    assert be.write_batch(items) == set()
    assert gw.put_requests == [[k for k, _ in items]] and asks == [BOOK]
    assert be.write_batch(items) == set() and len(asks) == 1, "the write grant was not reused"
    assert all(gw.blobs[k] == d for k, d in items)


def test_write_batch_returns_what_it_did_NOT_write_and_keeps_big_objects_out():
    from content.gateway_backend import PUT_OBJECT_MAX_BYTES
    gw = PutGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    good, big = b"good", b"x" * (PUT_OBJECT_MAX_BYTES + 1)
    lie = blake3_kuri(b"what it claims")
    unwritten = be.write_batch([(blake3_kuri(good), good), (lie, b"other bytes"), (blake3_kuri(big), big)])
    assert unwritten == {lie, blake3_kuri(big)}
    assert gw.put_requests == [[blake3_kuri(good), lie]], "an over-size object rode the bulk request"


def test_write_batch_splits_a_level_by_BYTES():
    import content.gateway_backend as G
    gw = PutGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    old = G.PUT_BATCH_MAX_BYTES
    G.PUT_BATCH_MAX_BYTES = 10
    try:
        items = [(blake3_kuri(b), b) for b in (b"aaaaaa", b"bbbbbb", b"cccccc")]
        assert be.write_batch(items) == set()
    finally:
        G.PUT_BATCH_MAX_BYTES = old
    assert [len(r) for r in gw.put_requests] == [1, 1, 1]


def test_a_media_server_WITHOUT_the_route_is_latched_and_the_caller_writes_per_object():
    gw = PutGateway(route_missing=True)
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    items = [(blake3_kuri(b"x"), b"x")]
    assert be.write_batch(items) is None
    assert be._put_route_unavailable and be.put_route_refusals == 1
    assert be.write_batch(items) is None and be.put_route_refusals == 1, "a latched route was asked again"


def test_no_write_grant_means_no_bulk_write_and_a_raising_mint_backs_off():
    gw = PutGateway()
    items = [(blake3_kuri(b"x"), b"x")]
    assert HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post).write_batch(items) is None
    calls = []

    def failing(book):
        calls.append(book)
        raise ContentError("authorize-write-prefix failed (404)")
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=failing)
    assert be.write_batch(items) is None and be.write_batch(items) is None
    assert calls == [BOOK], "a failing write-grant mint was retried on every write"
    assert not be._put_route_unavailable, "an index blip latched the bulk route off"


def test_the_accept_fallback_sends_the_WRITE_token_where_the_index_offers_one():
    gw = PutGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint("READCAP"), get=gw.get, post=gw.post,
                            book_write_mint=_write_mint())
    be.write(blake3_kuri(b"x"), b"x")
    assert gw.caps_seen == ["WCAP"], "the accept route was sent a read token a W2 media server refuses"


def test_a_backend_that_LATCHED_a_refusal_does_not_renew_from_a_sibling():
    """The #734 gate's L1: the stale-renew branch must respect a latched refusal as the acquire branch does."""
    import time
    from content.gateway_backend import BookGrantMemory
    gw = FakeGateway()
    memory = BookGrantMemory()
    bmint, _ = _book_mint(expires_at=time.time() + 3600)
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_mint=bmint,
                            grant_memory=memory)
    be._book_grant = ("OLD", time.time() + 1)
    be._book_grant_unavailable = True
    memory.note_granted(BOOK, "SIBLING", time.time() + 3600)
    assert be._book_cap() != "SIBLING"


# ---- #737 gate: what a refused route and a failed mint cost, across the backends of one requester ----

def _backends(gw, memory, n, mint=None):
    return [HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post,
                               book_write_mint=mint or _write_mint(), grant_memory=memory) for _ in range(n)]


@pytest.mark.parametrize("code", [405, 503])
def test_a_REFUSED_bulk_route_is_learned_once_for_every_backend_of_the_requester(code):
    """A backend lives for one `book_store()`, and a commit builds a new one per attempt — so a latch kept on
    the backend cost EVERY commit a doomed POST of its first level against a media server without the route
    (405) or without a durable store (503, W2b). One memory: one doomed POST, then per-object writes."""
    from content.gateway_backend import BookGrantMemory

    class Refusing(PutGateway):
        def post(self, url, data, headers):
            if url.endswith("/objects/put"):
                self.put_requests.append("refused")
                raise _HttpFail(code, "no")
            return super().post(url, data, headers)
    gw, memory = Refusing(), BookGrantMemory()
    items = [(blake3_kuri(b"x"), b"x")]
    for be in _backends(gw, memory, 3):
        assert be.write_batch(items) is None
    assert gw.put_requests == ["refused"], f"{len(gw.put_requests)} doomed bulk POSTs for three backends"


def test_a_NETWORK_error_on_the_bulk_route_is_not_remembered_as_a_refusal():
    from content.gateway_backend import BookGrantMemory

    class Flaky(PutGateway):
        def post(self, url, data, headers):
            if url.endswith("/objects/put") and not self.put_requests:
                self.put_requests.append("reset")
                raise ConnectionResetError("reset by peer")
            return super().post(url, data, headers)
    gw, memory = Flaky(), BookGrantMemory()
    first, second = _backends(gw, memory, 2)
    items = [(blake3_kuri(b"x"), b"x")]
    assert first.write_batch(items) is None
    assert not memory.put_route_refused(BOOK), "a dropped connection turned the bulk route off"
    assert second.write_batch(items) == set(), "the next backend did not try the route again"


def test_a_FAILING_write_grant_mint_is_backed_off_across_backends():
    from content.gateway_backend import BookGrantMemory
    calls = []

    def failing(book):
        calls.append(book)
        raise ContentError("authorize-write-prefix failed (404)")
    gw, memory = PutGateway(), BookGrantMemory()
    for be in _backends(gw, memory, 3, mint=failing):
        assert be.write_batch([(blake3_kuri(b"x"), b"x")]) is None
    assert calls == [BOOK], f"{len(calls)} write-grant mints against an index without the route"


def test_the_write_grant_is_SHARED_and_renewed_inside_its_margin():
    import time

    from content.gateway_backend import GRANT_EXPIRY_MARGIN_SECONDS, BookGrantMemory
    asks = []
    gw, memory = PutGateway(), BookGrantMemory()
    for be in _backends(gw, memory, 2, mint=_write_mint(asks)):
        assert be.write_batch([(blake3_kuri(b"x"), b"x")]) == set()
    assert asks == [BOOK], "a second backend of the same requester minted its own write grant"
    memory.note_write_granted(BOOK, "WCAP", time.time() + GRANT_EXPIRY_MARGIN_SECONDS - 1)
    be = _backends(gw, memory, 1, mint=_write_mint(asks))[0]
    assert be.write_batch([(blake3_kuri(b"y"), b"y")]) == set() and len(asks) == 2, \
        "a write grant inside its expiry margin was spent instead of renewed"


def test_a_FAILED_later_chunk_is_returned_unwritten_so_nothing_above_it_is_anchored():
    """A level split into chunks, the second refused mid-flight: its objects must come back as unwritten, so
    the flush writes them per object before any parent — counting them written would put a parent above a
    missing child (the #737 gate's surviving mutation)."""
    import content.gateway_backend as G

    class SecondFails(PutGateway):
        def post(self, url, data, headers):
            if url.endswith("/objects/put") and self.put_requests:
                raise ConnectionResetError("reset by peer")
            return super().post(url, data, headers)
    gw = SecondFails()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    old = G.PUT_BATCH_MAX_BYTES
    G.PUT_BATCH_MAX_BYTES = 10
    try:
        items = [(blake3_kuri(b), b) for b in (b"aaaaaa", b"bbbbbb")]
        assert be.write_batch(items) == {items[1][0]}
    finally:
        G.PUT_BATCH_MAX_BYTES = old


def test_a_level_is_split_under_the_media_servers_FRAME_limit():
    import content.gateway_backend as G
    gw = PutGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    old = G.PUT_BATCH_MAX_FRAMES
    G.PUT_BATCH_MAX_FRAMES = 2
    try:
        items = [(blake3_kuri(bytes([i])), bytes([i])) for i in range(5)]
        assert be.write_batch(items) == set()
    finally:
        G.PUT_BATCH_MAX_FRAMES = old
    assert [len(r) for r in gw.put_requests] == [2, 2, 1]



def test_a_503_is_remembered_BRIEFLY_and_a_missing_route_for_the_refusal_ttl():
    """A 503 is W2b's "no durable store" — and also a Cloud Run cold start. One blip must not keep a whole
    deployment on signed PUTs for ten minutes; a missing route (405) is a fact about the server."""
    from content.gateway_backend import BOOK_GRANT_REFUSAL_TTL_SECONDS, BOOK_GRANT_RETRY_SECONDS, BookGrantMemory
    clock = {"t": 1000.0}
    memory = BookGrantMemory(now=lambda: clock["t"])
    memory.note_put_route_refused("transient", transient=True)
    memory.note_put_route_refused("missing")
    clock["t"] += BOOK_GRANT_RETRY_SECONDS + 1
    assert not memory.put_route_refused("transient"), "a 503 kept the bulk route off past the retry window"
    assert memory.put_route_refused("missing")
    clock["t"] += BOOK_GRANT_REFUSAL_TTL_SECONDS
    assert not memory.put_route_refused("missing")


def test_a_backend_hitting_a_503_remembers_it_only_BRIEFLY():
    from content.gateway_backend import BOOK_GRANT_RETRY_SECONDS, BookGrantMemory
    clock = {"t": 1000.0}

    class Busy(PutGateway):
        def post(self, url, data, headers):
            if url.endswith("/objects/put"):
                raise _HttpFail(503, "overloaded")
            return super().post(url, data, headers)
    memory = BookGrantMemory(now=lambda: clock["t"])
    be = _backends(Busy(), memory, 1)[0]
    assert be.write_batch([(blake3_kuri(b"x"), b"x")]) is None
    assert memory.put_route_refused(BOOK)
    clock["t"] += BOOK_GRANT_RETRY_SECONDS + 1
    assert not memory.put_route_refused(BOOK), "a 503 kept the bulk route off for the full refusal TTL"



def test_a_backend_hitting_a_MISSING_route_remembers_it_for_the_full_refusal_ttl():
    """The other half of the 503 rule: a 405 is a fact about the server, so every backend of the requester
    keeps off the route for the full refusal TTL — not for the 503's minute (the #740 gate)."""
    from content.gateway_backend import BOOK_GRANT_REFUSAL_TTL_SECONDS, BOOK_GRANT_RETRY_SECONDS, BookGrantMemory
    clock = {"t": 1000.0}
    memory = BookGrantMemory(now=lambda: clock["t"])
    be = _backends(PutGateway(route_missing=True), memory, 1)[0]
    assert be.write_batch([(blake3_kuri(b"x"), b"x")]) is None
    clock["t"] += BOOK_GRANT_RETRY_SECONDS + 1
    assert memory.put_route_refused(BOOK), "a missing route was forgotten after a minute"
    clock["t"] += BOOK_GRANT_REFUSAL_TTL_SECONDS
    assert not memory.put_route_refused(BOOK)


# ---- part 11: the flush is ONE ordered request (`POST /:book/objects/put-levels`) --------------------

def _levels_of(*groups):
    return [[(blake3_kuri(b), b) for b in group] for group in groups]


def test_write_levels_sends_every_level_in_ONE_request_in_order():
    gw = PutGateway()
    asks = []
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint(asks))
    levels = _levels_of([b"a", b"b"], [b"c"], [b"d"])
    assert be.write_levels(levels) == set()
    assert gw.levels_requests == [[[k for k, _ in lv] for lv in levels]] and gw.put_requests == []
    assert all(gw.blobs[k] == d for lv in levels for k, d in lv) and asks == [BOOK]


def test_write_levels_returns_what_did_not_land_and_everything_the_server_skipped():
    gw = PutGateway(fail={blake3_kuri(b"b")})
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    levels = _levels_of([b"a", b"b"], [b"c"], [b"d"])
    assert be.write_levels(levels) == {blake3_kuri(x) for x in (b"b", b"c", b"d")}
    assert blake3_kuri(b"a") in gw.blobs and blake3_kuri(b"c") not in gw.blobs


def test_write_levels_stops_BEFORE_the_first_level_holding_a_big_object():
    from content.gateway_backend import PUT_OBJECT_MAX_BYTES
    gw = PutGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    big = b"x" * (PUT_OBJECT_MAX_BYTES + 1)
    levels = _levels_of([b"a"], [b"b", big], [b"c"])
    assert be.write_levels(levels) == {blake3_kuri(x) for x in (b"b", big, b"c")}
    assert gw.levels_requests == [[[blake3_kuri(b"a")]]], "a level at or after the big object rode the request"
    gw2 = PutGateway()
    be2 = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw2.get, post=gw2.post, book_write_mint=_write_mint())
    assert be2.write_levels(_levels_of([big], [b"c"])) == {blake3_kuri(big), blake3_kuri(b"c")}
    assert gw2.levels_requests == [], "a request was sent with nothing it could carry"


def test_write_levels_packs_under_the_FRAME_limit_splitting_a_level_and_sending_in_sequence():
    import content.gateway_backend as G
    gw = PutGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    levels = _levels_of([b"a", b"b", b"c"], [b"d"], [b"e"])
    k = {x: blake3_kuri(x) for x in (b"a", b"b", b"c", b"d", b"e")}
    old = G.PUT_BATCH_MAX_FRAMES
    G.PUT_BATCH_MAX_FRAMES = 2
    try:
        assert be.write_levels(levels) == set()
    finally:
        G.PUT_BATCH_MAX_FRAMES = old
    assert gw.levels_requests == [[[k[b"a"], k[b"b"]]], [[k[b"c"]], [k[b"d"]]], [[k[b"e"]]]]


def test_write_levels_packs_under_the_BYTE_limit_counting_the_whole_body():
    import content.gateway_backend as G
    gw = PutGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    levels = _levels_of([b"a" * 10, b"b" * 10], [b"c" * 10])
    frame = len(levels[0][0][0]) + len(" 10\n") + 10
    old = G.PUT_BATCH_MAX_BYTES
    G.PUT_BATCH_MAX_BYTES = 2 * frame + 2             # two frames fit; a barrier and a third do not
    try:
        assert be.write_levels(levels) == set()
    finally:
        G.PUT_BATCH_MAX_BYTES = old
    assert [[len(lv) for lv in r] for r in gw.levels_requests] == [[2], [1]]


def test_a_request_that_did_not_FULLY_land_stops_the_next_one():
    """The server orders levels WITHIN a request; across requests the client must. A failure in the first
    request must keep the second — the levels above it — unsent."""
    import content.gateway_backend as G
    gw = PutGateway(fail={blake3_kuri(b"b")})
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    levels = _levels_of([b"a", b"b"], [b"c"])
    old = G.PUT_BATCH_MAX_FRAMES
    G.PUT_BATCH_MAX_FRAMES = 2
    try:
        assert be.write_levels(levels) == {blake3_kuri(b"b"), blake3_kuri(b"c")}
    finally:
        G.PUT_BATCH_MAX_FRAMES = old
    assert len(gw.levels_requests) == 1 and blake3_kuri(b"c") not in gw.blobs


def test_a_LATER_request_that_raises_leaves_its_levels_unwritten_not_the_whole_flush():
    import content.gateway_backend as G

    class SecondFails(PutGateway):
        def post(self, url, data, headers):
            if url.endswith("/objects/put-levels") and self.levels_requests:
                raise ConnectionResetError("reset by peer")
            return super().post(url, data, headers)
    gw = SecondFails()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    old = G.PUT_BATCH_MAX_FRAMES
    G.PUT_BATCH_MAX_FRAMES = 1
    try:
        assert be.write_levels(_levels_of([b"a"], [b"b"])) == {blake3_kuri(b"b")}
    finally:
        G.PUT_BATCH_MAX_FRAMES = old
    assert not be._put_levels_unavailable, "a dropped connection latched the ordered route off"


@pytest.mark.parametrize("code", [404, 405])
def test_a_server_WITHOUT_put_levels_is_learned_once_per_requester_and_put_stays_on(code):
    from content.gateway_backend import BookGrantMemory

    class Old(PutGateway):
        def post(self, url, data, headers):
            if url.endswith("/objects/put-levels"):
                self.levels_requests.append("refused")
                raise _HttpFail(code, "no")
            return super().post(url, data, headers)
    gw, memory = Old(), BookGrantMemory()
    for be in _backends(gw, memory, 3):
        assert be.write_levels(_levels_of([b"x"])) is None
        assert be.write_batch([(blake3_kuri(b"x"), b"x")]) == set(), "a missing put-levels turned put off"
    assert gw.levels_requests == ["refused"], f"{len(gw.levels_requests)} doomed put-levels POSTs"
    assert memory.put_levels_refused(BOOK) and not memory.put_route_refused(BOOK)


def test_put_levels_absence_is_remembered_for_the_refusal_ttl():
    from content.gateway_backend import BOOK_GRANT_REFUSAL_TTL_SECONDS, BookGrantMemory
    clock = {"t": 1000.0}
    memory = BookGrantMemory(now=lambda: clock["t"])
    be = _backends(PutGateway(levels_missing=True), memory, 1)[0]
    assert be.write_levels(_levels_of([b"x"])) is None
    clock["t"] += BOOK_GRANT_REFUSAL_TTL_SECONDS - 1
    assert memory.put_levels_refused(BOOK)
    clock["t"] += 2
    assert not memory.put_levels_refused(BOOK)


@pytest.mark.parametrize("code", [403, 503])
def test_a_403_or_503_on_put_levels_is_put_routes_answer_and_remembered_as_such(code):
    from content.gateway_backend import BOOK_GRANT_RETRY_SECONDS, BookGrantMemory
    clock = {"t": 1000.0}

    class Refusing(PutGateway):
        def post(self, url, data, headers):
            if url.endswith("/objects/put-levels") or url.endswith("/objects/put"):
                self.levels_requests.append(url.rsplit("/", 1)[1])
                raise _HttpFail(code, "no")
            return super().post(url, data, headers)
    memory = BookGrantMemory(now=lambda: clock["t"])
    gw = Refusing()
    first, second = _backends(gw, memory, 2)
    assert first.write_levels(_levels_of([b"x"])) is None
    assert second.write_levels(_levels_of([b"x"])) is None and second.write_batch([(blake3_kuri(b"x"), b"x")]) is None
    assert gw.levels_requests == ["put-levels"], "a refused grant or store was asked again on either route"
    assert not memory.put_levels_refused(BOOK), "a 403/503 was remembered as a missing route"
    clock["t"] += BOOK_GRANT_RETRY_SECONDS + 1
    assert memory.put_route_refused(BOOK) == (code == 403)


def test_no_write_grant_means_no_ordered_write():
    gw = PutGateway()
    assert HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post).write_levels(
        _levels_of([b"x"])) is None
    assert gw.levels_requests == []


# ---- part 11 through DeferredWrites.flush ---------------------------------------------------------

def _tree(dw):
    """Two leaves, a folder naming both, a sibling folder, a root naming both folders: three levels."""
    a, b, s = dw.put(b"leaf-a"), dw.put(b"leaf-b"), dw.put(b"leaf-s")
    folder = dw.put(f'{{"items":["{a}","{b}"]}}'.encode())
    root = dw.put(f'{{"items":["{folder}","{s}"]}}'.encode())
    return [a, b, s], folder, root


def _flush_over(gw, memory=None):
    from content.gateway_backend import BookGrantMemory
    from content.store import ContentStore, DeferredWrites
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint(),
                            grant_memory=memory or BookGrantMemory())
    dw = DeferredWrites(ContentStore(be))
    shape = _tree(dw)
    return dw, shape


def test_a_flush_on_a_put_levels_server_is_ONE_request():
    gw = PutGateway()
    dw, (leaves, folder, root) = _flush_over(gw)
    assert dw.flush() == 5
    assert gw.levels_requests == [[leaves, [folder], [root]]] and gw.put_requests == []
    assert gw.caps_seen == [], "a per-object write or read rode along"


def test_an_OLD_server_gets_todays_per_level_writes_and_the_SAME_stored_set():
    from content.gateway_backend import BookGrantMemory
    new_gw = PutGateway()
    _flush_over(new_gw)[0].flush()
    old_gw, memory = PutGateway(levels_missing=True), BookGrantMemory()
    for _ in range(3):                                   # three backends of one requester
        dw, (leaves, folder, root) = _flush_over(old_gw, memory)
        dw.flush()
    assert old_gw.put_requests[:3] == [leaves, [folder], [root]], "the fallback was not one put per level"
    assert old_gw.blobs == new_gw.blobs
    assert memory.put_levels_refused(BOOK)
    assert old_gw.levels_requests == [], "the double's missing route recorded a request"


def test_an_OLD_server_is_asked_about_put_levels_ONCE_for_every_backend_of_the_requester():
    from content.gateway_backend import BookGrantMemory

    class Old(PutGateway):
        def post(self, url, data, headers):
            if url.endswith("/objects/put-levels"):
                self.levels_requests.append("refused")
                raise _HttpFail(404, "no")
            return super().post(url, data, headers)
    gw, memory = Old(), BookGrantMemory()
    for _ in range(3):
        _flush_over(gw, memory)[0].flush()
    assert gw.levels_requests == ["refused"]


def test_a_FAILED_frame_resumes_the_per_level_path_FROM_ITS_LEVEL():
    """The ordered request writes level 0 except the failed frame and skips the rest; the flush then goes
    level by level from level 0 — only the frame it still owes, then every later level whole."""
    class FailsOnTheOrderedRoute(PutGateway):
        """`leaf-b` fails on put-levels only; the per-level `put` that resumes then stores it."""
        def post(self, url, data, headers):
            if url.endswith("/objects/put-levels"):
                self.fail = {blake3_kuri(b"leaf-b")}
                try:
                    return super().post(url, data, headers)
                finally:
                    self.fail = set()
            return super().post(url, data, headers)
    gw = FailsOnTheOrderedRoute()
    dw, (leaves, folder, root) = _flush_over(gw)
    dw.flush()
    assert gw.levels_requests == [[leaves, [folder], [root]]]
    assert gw.put_requests == [[leaves[1]], [folder], [root]], gw.put_requests
    assert all(k in gw.blobs for k in leaves + [folder, root])


def test_a_BIG_object_at_level_k_sends_levels_below_it_in_ONE_request_and_k_onwards_per_level():
    import os
    from content.gateway_backend import PUT_OBJECT_MAX_BYTES
    from content.store import ContentStore, DeferredWrites
    gw = PutGateway()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    dw = DeferredWrites(ContentStore(be))
    a, b = dw.put(b"leaf-a"), dw.put(b"leaf-b")
    # random bytes, as sealed ones are: a long run of [a-z0-9] makes the reference scan's regex backtrack
    big = dw.put(os.urandom(PUT_OBJECT_MAX_BYTES + 1) + f'{{"items":["{a}"]}}'.encode())
    small = dw.put(f'{{"items":["{b}"]}}'.encode())
    root = dw.put(f'{{"items":["{big}","{small}"]}}'.encode())
    dw.flush()
    assert gw.levels_requests == [[[a, b]]], "a level at or above the big object rode the ordered request"
    assert gw.put_requests == [[small], [root]], gw.put_requests
    assert all(k in gw.blobs for k in (a, b, big, small, root))


# ---- #745 gate: a missing response line, and packing unequal frames ---------------------------------

@pytest.mark.parametrize("where", ["middle frame", "last level"])
def test_a_frame_with_NO_response_line_is_NOT_written_and_neither_is_anything_above_it(where):
    """A short or truncated 200 body: the frame has no line. It must come back unwritten — with every frame of
    every later level — never be treated as written, so the per-level path re-writes every one of them, before
    anything above it."""
    from content.store import ContentStore, DeferredWrites

    class Recording(PutGateway):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.stored_order = []

        def _store_frame(self, kuri, body):
            answer = super()._store_frame(kuri, body)
            self.stored_order.append(kuri)
            return answer

    gw = Recording()
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    dw = DeferredWrites(ContentStore(be))
    leaves, folder, root = _tree(dw)
    dropped = leaves[1] if where == "middle frame" else root
    gw.drop_lines = {dropped}
    owed = ({leaves[1], folder, root} if where == "middle frame" else {root})

    dw.flush()
    assert gw.levels_requests == [[leaves, [folder], [root]]]
    rewritten = {k for request in gw.put_requests for k in request}
    assert owed <= rewritten, "a frame with no response line was treated as written"
    expected = [[leaves[1]], [folder], [root]] if where == "middle frame" else [[root]]
    assert gw.put_requests == expected, gw.put_requests
    assert all(k in gw.blobs for k in leaves + [folder, root])
    # on the per-level path, nothing above the dropped frame's level was sent before it
    tail = gw.stored_order[len(leaves) + 2:]
    assert tail[0] == dropped


def test_write_levels_reports_a_missing_line_and_every_later_level_unwritten():
    gw = PutGateway(drop_lines={blake3_kuri(b"b")})
    be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
    levels = _levels_of([b"a", b"b"], [b"c"], [b"d"])
    assert be.write_levels(levels) == {blake3_kuri(x) for x in (b"b", b"c", b"d")}, \
        "a frame with no line, or a level above it, was counted as written"


def test_UNEQUAL_frames_are_packed_so_no_level_is_sent_before_the_one_below_it_is_complete():
    """Levels [[A 100 B, B 100 B], [C 1 B]] under a cap that fits A + barrier + C but not A + B. A first-fit
    packer sends [[A],[C]] then [[B]] — C (level 1) stored before B (level 0), the #724 break. The next
    level's frames may only ride the request that carries the last of the level below, after it."""
    import content.gateway_backend as G
    A, B, C = b"A" * 100, b"B" * 100, b"c"
    k = {x: blake3_kuri(x) for x in (A, B, C)}
    cost = lambda x: len(k[x]) + len(str(len(x))) + 2 + len(x)
    levels = [[(k[A], A), (k[B], B)], [(k[C], C)]]
    old = G.PUT_BATCH_MAX_BYTES
    G.PUT_BATCH_MAX_BYTES = cost(A) + 3 + cost(C) + 5
    try:
        gw = PutGateway()
        be = HttpGatewayBackend(MEDIA, BOOK, const_mint(), get=gw.get, post=gw.post, book_write_mint=_write_mint())
        assert be.write_levels(levels) == set()
    finally:
        G.PUT_BATCH_MAX_BYTES = old
    level_of = {k[A]: 0, k[B]: 0, k[C]: 1}
    sent = [(r, level_of[x]) for r, request in enumerate(gw.levels_requests) for lv in request for x in lv]
    for lvl in (0,):
        last_of_lower = max(r for r, l in sent if l == lvl)
        first_of_upper = min(r for r, l in sent if l == lvl + 1)
        assert last_of_lower <= first_of_upper, f"level {lvl + 1} was sent before level {lvl} completed: {gw.levels_requests}"
    order = list(gw.blobs)
    assert order.index(k[C]) > max(order.index(k[A]), order.index(k[B])), "level 1 was written before level 0"
    assert gw.levels_requests == [[[k[A]]], [[k[B]], [k[C]]]]
