"""M2: the HTTP transport — http_get (read) + send (push) against the media server's routes, capability in
the header, client injected. Wires into R2's ReadThroughCache + W2's push_to_receivers end-to-end."""
import pytest

from content.remote import ReadThroughCache
from content.push import push_to_receivers
from content.serving import SourceOffline
from content.store import ContentStore, LocalDirBackend, blake3_kuri
from content.transport import CAPABILITY_HEADER, make_http_get, make_send


def test_http_get_mints_a_capability_and_fetches_by_kuri():
    calls = []
    def get(url, headers):
        calls.append((url, headers))
        return b"sealed bytes"
    http_get = make_http_get(lambda book, kuri: f"cap:{book}:{kuri}", get=get)
    data = http_get("http://host:8066/BK/objects/blake3://abc")
    assert data == b"sealed bytes"
    url, headers = calls[0]
    assert url == "http://host:8066/BK/objects/blake3://abc"
    assert headers[CAPABILITY_HEADER] == "cap:BK:blake3://abc"   # cap minted for the parsed (book, kuri)


def test_http_get_wired_into_the_read_through_cache(tmp_path):
    data = b"remote sealed content"
    kuri = blake3_kuri(data)
    def get(url, headers):
        return data if kuri in url else (_ for _ in ()).throw(LookupError("404"))
    cache = ReadThroughCache(ContentStore(LocalDirBackend(tmp_path)),
                             hosts_for=lambda b: ["http://hostB:8066"],
                             http_get=make_http_get(lambda b, k: "tok", get=get))
    assert cache.fetch("BK", kuri) == data        # fetched over HTTP, re-hash-verified, cached


def test_send_posts_each_blob_and_acks(tmp_path):
    posts = []
    def post(url, data, headers):
        posts.append((url, data, headers[CAPABILITY_HEADER]))
        return blake3_kuri(data).encode()         # the receiver returns the derived kuri
    leaf, folder = b"leaf bytes", b"folder bytes"
    lk, fk = blake3_kuri(leaf), blake3_kuri(folder)
    send = make_send("BK", lambda b, k: f"cap:{k}", post=post)
    ack = send("http://hostB:8066", "root-kuri", {lk: leaf, fk: folder})
    assert ack.complete and set(ack.stored) == {lk, fk}
    assert {p[0] for p in posts} == {"http://hostB:8066/BK/objects"}   # posted to the accept route
    assert all(p[2].startswith("cap:") for p in posts)


def test_send_wired_into_push_to_receivers():
    received = {}
    def post(url, data, headers):
        received[blake3_kuri(data)] = data
        return blake3_kuri(data).encode()
    send = make_send("BK", lambda b, k: "tok", post=post)
    leaf = b"pushed leaf"; lk = blake3_kuri(leaf)
    res = push_to_receivers("root", {lk: leaf}, ["http://h1:8066"], send=send, target=1)
    assert res.acked == ["http://h1:8066"] and res.satisfied
    assert received[lk] == leaf                   # the blob reached the (fake) receiver


def test_http_get_failure_is_a_host_miss(tmp_path):
    # a host that errors → http_get raises → ReadThroughCache moves on → SourceOffline when none serve it
    def get(url, headers):
        raise ConnectionError("unreachable")
    cache = ReadThroughCache(ContentStore(LocalDirBackend(tmp_path)),
                             hosts_for=lambda b: ["http://down:8066"],
                             http_get=make_http_get(lambda b, k: "tok", get=get))
    with pytest.raises(SourceOffline):
        cache.fetch("BK", blake3_kuri(b"nowhere"))


# ---- the gateway's HTTP timeouts are an env setting (a slow link, 2026-10-12) ----------------------------


def test_gateway_timeouts_default_and_env(monkeypatch):
    from content import transport as T
    monkeypatch.delenv("MNEM_GATEWAY_GET_TIMEOUT", raising=False)
    monkeypatch.delenv("MNEM_GATEWAY_POST_TIMEOUT", raising=False)
    assert (T.gateway_get_timeout(), T.gateway_post_timeout()) == (30.0, 60.0)
    monkeypatch.setenv("MNEM_GATEWAY_GET_TIMEOUT", "600")
    monkeypatch.setenv("MNEM_GATEWAY_POST_TIMEOUT", "900")
    assert (T.gateway_get_timeout(), T.gateway_post_timeout()) == (600.0, 900.0)
    for bad in ("nonsense", "0", "-5", "inf", "nan", "1e12"):   # a bad value never disarms the timeout
        monkeypatch.setenv("MNEM_GATEWAY_GET_TIMEOUT", bad)
        assert T.gateway_get_timeout() == 30.0


def test_the_default_get_and_post_use_the_env_timeouts(monkeypatch):
    from content import http_pool, transport as T
    seen = []
    monkeypatch.setattr(http_pool, "request",
                        lambda method, url, **kw: seen.append((method, kw["timeout"])) or (200, b"ok"))
    monkeypatch.setenv("MNEM_GATEWAY_GET_TIMEOUT", "111")
    monkeypatch.setenv("MNEM_GATEWAY_POST_TIMEOUT", "222")
    assert T._default_get("https://g/x", {}) == b"ok"
    assert T._default_post("https://g/x", b"d", {}) == b"ok"
    assert seen == [("GET", 111.0), ("POST", 222.0)]


def test_the_signed_put_uses_the_env_put_timeout(monkeypatch):
    """A write's timeout bounds the whole body send, so on a slow uplink it must be raisable — before this
    it was a literal 60 and a 15 MB object could never ship at ~55 KB/s (2026-10-15)."""
    from content import gateway_backend as G, http_pool, transport as T
    monkeypatch.delenv("MNEM_GATEWAY_PUT_TIMEOUT", raising=False)
    assert T.gateway_put_timeout() == 60.0
    seen = []
    monkeypatch.setattr(http_pool, "request",
                        lambda method, url, **kw: seen.append((method, kw["timeout"])) or (200, b""))
    monkeypatch.setenv("MNEM_GATEWAY_PUT_TIMEOUT", "1800")
    G._default_put("https://bucket/o", b"bytes")
    assert seen == [("PUT", 1800.0)]
    monkeypatch.setenv("MNEM_GATEWAY_PUT_TIMEOUT", "nonsense")   # a bad value never disarms it
    assert T.gateway_put_timeout() == 60.0


def test_the_signed_put_streams_so_its_timeout_is_a_stall_limit(monkeypatch):
    """As bytes, a 15 MB picture could not beat 60 s on a resident's uplink (2026-10-23, seven times):
    streamed, the timeout bounds a stall, not the body (`test_http_pool_stream`)."""
    from content import gateway_backend as G, http_pool
    seen = []
    monkeypatch.setattr(http_pool, "request",
                        lambda method, url, **kw: seen.append(kw.get("stream")) or (200, b""))
    G._default_put("https://bucket/o", b"bytes")
    assert seen == [True]
