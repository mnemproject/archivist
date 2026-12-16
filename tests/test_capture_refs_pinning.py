"""mnem-blog's capture_refs.py: DNS is resolved once per connection and the connection goes to the address that was
checked (no DNS rebinding), redirects are put to `allow` before they are fetched, the browser's only way out is the
pinned client, and a fetch has an overall deadline and a byte cap."""
from __future__ import annotations

import importlib.util
import io
import pathlib
import socket
import urllib.request

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "mnem-blog" / "scripts" / "capture_refs.py"
PUBLIC, LOOPBACK = "93.184.216.34", "127.0.0.1"


@pytest.fixture()
def cr():
    spec = importlib.util.spec_from_file_location("capture_refs_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ai(ip):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]


class Stop(OSError):
    pass


@pytest.fixture()
def net(monkeypatch):
    """A resolver that answers from a queue, and a connect that records where it went and stops there."""
    state = {"answers": [], "lookups": [], "connects": []}

    def getaddrinfo(host, *a, **k):
        state["lookups"].append(host)
        return _ai(state["answers"].pop(0) if len(state["answers"]) > 1 else state["answers"][0])

    def create_connection(addr, *a, **k):
        state["connects"].append(addr)
        raise Stop("stopped at connect")
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    return state


def test_there_is_no_lookup_cache(cr):
    assert not hasattr(cr._host_refusal, "cache_info")
    assert cr.PINNED_DNS is True


@pytest.mark.parametrize("scheme,port", [("http", 80), ("https", 443)])
def test_a_rebinding_name_connects_to_the_address_that_was_checked(cr, net, tmp_path, scheme, port):
    net["answers"] = [PUBLIC, LOOPBACK]            # public for the check, loopback for anyone who asks again
    assert cr.refuse_private(f"{scheme}://rebind.example/x") == ""      # the pre-check sees public …
    net["lookups"].clear()
    with pytest.raises(Exception):
        cr.fetch_to(f"{scheme}://rebind.example/x", str(tmp_path / "out"))
    # … but the connection resolves again itself, sees loopback, and refuses: it never connects to a later answer
    assert net["lookups"] == ["rebind.example"]
    assert net["connects"] == []


def test_a_loopback_answer_at_connect_time_is_refused_without_connecting(cr, net, tmp_path):
    net["answers"] = [LOOPBACK]
    with pytest.raises(Exception) as e:
        cr.fetch_to("http://rebind.example/x", str(tmp_path / "out"))
    assert "non-public" in str(e.value)
    assert net["connects"] == []
    assert not (tmp_path / "out").exists()


def test_a_public_answer_is_connected_to_by_address(cr, net, tmp_path):
    net["answers"] = [PUBLIC]
    with pytest.raises(Exception):
        cr.fetch_to("https://ok.example/x", str(tmp_path / "out"))
    assert net["connects"] == [(PUBLIC, 443)]


def test_public_then_loopback_never_reaches_loopback(cr, net, tmp_path):
    net["answers"] = [PUBLIC, LOOPBACK, LOOPBACK]
    for _ in range(2):                              # two fetches: the second lookup answers loopback, and is refused
        with pytest.raises(Exception):
            cr.fetch_to("http://rebind.example/x", str(tmp_path / "out"))
    assert net["connects"] == [(PUBLIC, 80)]
    assert all(c[0] != LOOPBACK for c in net["connects"])


def test_no_proxy_from_the_environment(cr, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
    op = cr._opener(True)
    proxies = [h for h in op.handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert all(not h.proxies for h in proxies)      # an empty ProxyHandler: the default (env) one is never added


class _Req:
    def __init__(self, url):
        self.full_url = url
        self.headers = {}

    def get_method(self):
        return "GET"


def test_a_redirect_is_put_to_allow_before_it_is_fetched(cr):
    asked = []

    def allow(u):
        asked.append(u)
        return "disallowed by robots.txt" if "other.example" in u else ""
    h = cr._PublicOnlyRedirects()
    req = urllib.request.Request("https://a.example/x")
    req.mnem_allow = allow
    with pytest.raises(cr.Refused, match="robots"):
        h.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "https://other.example/y")
    assert asked == ["https://other.example/y"]
    new = h.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "https://a.example/z")
    assert new is not None and new.mnem_allow is allow
    with pytest.raises(cr.Refused, match="scheme"):
        h.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "file:///etc/passwd")


def test_the_overall_deadline_and_the_byte_cap(cr, monkeypatch, tmp_path):
    class Body(io.BytesIO):
        headers = {"Content-Type": "text/html"}

        def geturl(self):
            return "https://ok.example/x"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Op:
        def __init__(self, data):
            self.data = data

        def open(self, req, timeout=None):
            return Body(self.data)
    monkeypatch.setattr(cr, "_OPENER", Op(b"x" * 300_000))
    ctype, final, truncated = cr.fetch_to("https://ok.example/x", str(tmp_path / "a"), max_bytes=100_000)
    assert truncated and not (tmp_path / "a").exists()
    ctype, final, truncated = cr.fetch_to("https://ok.example/x", str(tmp_path / "b"))
    assert not truncated and (tmp_path / "b").stat().st_size == 300_000
    with pytest.raises(cr.TooSlow):
        cr.fetch_to("https://ok.example/x", str(tmp_path / "c"), deadline=-1)
    assert not (tmp_path / "c").exists()
    assert cr.MAX_BYTES <= 50 * 1024 * 1024


class _Route:
    def __init__(self, url, nav=False):
        self.request = type("R", (), {"url": url, "method": "GET", "headers": {}, "post_data_buffer": None,
                                      "is_navigation_request": lambda self: nav})()
        self.done = None

    def abort(self):
        self.done = ("abort",)

    def continue_(self):
        self.done = ("continue",)

    def fulfill(self, **kw):
        self.done = ("fulfill", kw)


def test_the_browser_only_gets_what_the_pinned_client_fetched(cr, monkeypatch):
    monkeypatch.setattr(cr, "refuse_private", lambda u: "non-public" if "lan" in u else "")
    fetched = []

    def fetch(u, m, h, b):
        fetched.append(u)
        return 200, {"content-type": "text/css"}, b"body{}"
    refused = []
    handle = cr.route_handler(refused, allow=lambda u: "robots says no" if "blocked" in u else "", fetch=fetch)
    ok, lan, ws, nav_no, sub_blocked, data = (_Route("https://cdn.example/a.css"), _Route("http://lan.example/"),
                                             _Route("ws://x.example/"), _Route("https://blocked.example/", nav=True),
                                             _Route("https://blocked.example/img.png"), _Route("data:text/plain,hi"))
    for r in (ok, lan, ws, nav_no, sub_blocked, data):
        handle(r)
    assert ok.done[0] == "fulfill" and ok.done[1]["body"] == b"body{}"
    assert lan.done == ("abort",) and ws.done == ("abort",) and nav_no.done == ("abort",)
    assert sub_blocked.done[0] == "fulfill"          # robots.txt is asked for navigations, not every image
    assert data.done == ("continue",)                # no network
    assert fetched == ["https://cdn.example/a.css", "https://blocked.example/img.png"]
    assert set(refused) == {"http://lan.example/", "ws://x.example/", "https://blocked.example/"}


def test_a_failed_sub_fetch_is_aborted_not_left_to_the_browser(cr, monkeypatch):
    monkeypatch.setattr(cr, "refuse_private", lambda u: "")

    def fetch(*a):
        raise cr.Refused("larger than 20 MB")
    refused = []
    r = _Route("https://big.example/v.mp4")
    cr.route_handler(refused, fetch=fetch)(r)
    assert r.done == ("abort",) and refused == ["https://big.example/v.mp4"]


def test_the_browser_resolves_nothing_itself():
    src = SCRIPT.read_text()
    assert '--host-resolver-rules=MAP * ~NOTFOUND' in src
    assert "route.continue_()" not in src.split("def route_handler")[1].split("return route.fulfill")[0] \
        .replace('return route.continue_()            # no network', '')


def test_capture_asks_allow_for_the_first_url_and_files_nothing_when_it_says_no(cr, net, tmp_path):
    net["answers"] = [PUBLIC]
    rec = cr.capture("https://ok.example/x", str(tmp_path / "c"), allow=lambda u: "robots says no")
    assert rec["failed"]["all"] == "robots says no" and rec["artefacts"] == []
    assert net["connects"] == []


@pytest.mark.parametrize("addr", [
    "64:ff9b::7f00:1", "64:ff9b::c0a8:101", "64:ff9b::a00:1", "64:ff9b::a9fe:a9fe",      # NAT64 → loopback/LAN/metadata
    "64:ff9b:1::1", "64:ff9b:1::7f00:1",                                                  # local-use NAT64
    "2002:7f00:1::1", "2002:c0a8:101::1", "2002:a9fe:a9fe::1", "2002:5db8:d822::1",        # 6to4 (not global at all; refused outright)
    "2001:0:4136:e378:8000:63bf:3fff:fdd2", "2001::1",                                    # Teredo
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::127.0.0.1", "::1", "fe80::1", "fd00::1",
    "127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1",
])
def test_addresses_that_carry_or_are_non_public_hosts_are_refused(cr, addr):
    import ipaddress
    assert not cr.is_public(ipaddress.ip_address(addr))


@pytest.mark.parametrize("addr", ["64:ff9b::5db8:d822", "93.184.216.34",
                                  "2606:2800:220:1:248:1893:25c8:1946"])
def test_a_public_host_in_a_wrapper_range_is_allowed(cr, addr):
    import ipaddress
    assert cr.is_public(ipaddress.ip_address(addr))


def test_a_name_answering_nat64_loopback_is_refused(cr, monkeypatch):
    monkeypatch.setattr(cr.socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("64:ff9b::7f00:1", 0, 0, 0))])
    ip, why = cr.resolve_public("evil.example")
    assert not ip and "non-public" in why


def test_one_slow_resource_is_cut_off_by_the_overall_deadline(cr, monkeypatch):
    class Slow(io.BytesIO):
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return b"x"                     # an endless trickle that never trips a per-read timeout

    class Op:
        def open(self, req, timeout=None):
            return Slow()
    monkeypatch.setattr(cr, "_BROWSER_OPENER", Op())
    with pytest.raises((cr.TooSlow, cr.Refused)):
        cr.browser_fetch("https://slow.example/", deadline=0.05, max_bytes=10**12)


def test_the_browser_is_locked_down_beyond_routing():
    src = SCRIPT.read_text()
    assert "--host-resolver-rules=MAP * ~NOTFOUND" in src
    assert "disable_non_proxied_udp" in src
    assert "route_web_socket" in src and "RTCPeerConnection" in src
    assert "redirect hops aren't routed" not in src and "A REDIRECT hop is not routed" not in src


def test_render_closes_websockets_and_hides_webrtc(cr, monkeypatch):
    seen = {}

    class Ctx:
        def route_web_socket(self, pattern, handler):
            seen["ws"] = handler

    refused = []
    cr._close_websockets(Ctx(), refused)
    closed = []
    seen["ws"](type("W", (), {"url": "ws://x.example/", "close": lambda self: closed.append(1)})())
    assert closed == [1] and refused == ["ws://x.example/"]
