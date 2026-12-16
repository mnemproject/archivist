"""connect() to a wss:// gateway should trust it out of the box. A real join hit "unable to get local
issuer certificate" because the hosted RPC omits an intermediate cert and the Python websocket client had no
CA bundle (curl worked via system trust). _ensure_tls_ca points TLS at certifi for wss, no-ops for ws."""
import os

import pytest

from mnembook.client import _ensure_tls_ca


def test_wss_points_tls_at_certifi(monkeypatch):
    certifi = pytest.importorskip("certifi")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    _ensure_tls_ca("wss://rpc.example.test/")
    assert os.environ["SSL_CERT_FILE"] == certifi.where()
    assert os.environ["REQUESTS_CA_BUNDLE"] == certifi.where()


def test_ws_is_a_noop(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    _ensure_tls_ca("ws://127.0.0.1:9944")
    assert "SSL_CERT_FILE" not in os.environ


def test_does_not_override_an_explicit_bundle(monkeypatch):
    pytest.importorskip("certifi")
    monkeypatch.setenv("SSL_CERT_FILE", "/my/own/ca.pem")
    _ensure_tls_ca("wss://rpc.example.test/")
    assert os.environ["SSL_CERT_FILE"] == "/my/own/ca.pem"   # idempotent: never clobbers an operator's choice


# --- reconnect-on-stale-websocket (the /authorize-500-after-node-restart bug) ---
def test_reconnects_and_retries_a_read_once():
    """A stale ws: the first connection's read raises; the wrapper rebuilds + retries the (idempotent) read."""
    from mnembook.client import _ReconnectingSubstrate
    built = {"n": 0}

    class Sub:
        def __init__(self):
            built["n"] += 1
            self._first = built["n"] == 1
        def query(self, *a):
            if self._first:
                raise ConnectionError("websocket closed")   # the stale connection
            return "ok"

    w = _ReconnectingSubstrate(Sub)
    assert w.query("Metarium", "X", []) == "ok"   # reconnect (build #2) + retry → ok
    assert built["n"] == 2


def test_writes_are_never_auto_retried():
    """submit_extrinsic must NOT be retried on a connection error — a retry could double-submit a landed tx."""
    import pytest

    from mnembook.client import _ReconnectingSubstrate
    calls = {"n": 0}

    class Sub:
        def submit_extrinsic(self, *a, **k):
            calls["n"] += 1
            raise ConnectionError("x")

    w = _ReconnectingSubstrate(Sub)
    with pytest.raises(ConnectionError):
        w.submit_extrinsic({})
    assert calls["n"] == 1   # called once, NOT retried


def test_dial_substrate_arms_every_socket_with_a_read_timeout(monkeypatch):
    """A half-open websocket (an LB silently dropping an idle wss) never raises, so the reconnect wrapper
    never fires — the Reading Room sat in SSL_read for minutes (2026-09-10). Every dial now carries a read
    timeout so the dead socket RAISES and the read is retried on a fresh connection."""
    import sys
    import types

    from mnembook import client as C

    seen = {}

    class FakeSI:
        def __init__(self, url, ws_options=None):
            seen["url"], seen["ws_options"] = url, ws_options

    monkeypatch.setitem(sys.modules, "substrateinterface", types.SimpleNamespace(SubstrateInterface=FakeSI))
    monkeypatch.delenv("MNEM_WS_READ_TIMEOUT", raising=False)
    C.dial_substrate("ws://node:9944")
    assert seen["url"] == "ws://node:9944"
    assert seen["ws_options"] == {"timeout": C.WS_READ_TIMEOUT_DEFAULT} and C.WS_READ_TIMEOUT_DEFAULT >= 60
    monkeypatch.setenv("MNEM_WS_READ_TIMEOUT", "45")
    assert C.ws_options() == {"timeout": 45.0}
    monkeypatch.setenv("MNEM_WS_READ_TIMEOUT", "nonsense")
    assert C.ws_options() == {"timeout": C.WS_READ_TIMEOUT_DEFAULT}       # a bad value never disarms it


def test_a_per_connection_read_timeout_tightens_but_never_disarms(monkeypatch):
    """The watcher's finalized-head listener dials with a SHORTER read timeout than the process default:
    a head is due every block, so a silent subscription is dead well inside the index's 90 s heartbeat
    window. An override tightens; a missing/zero/negative/garbage/infinite one keeps the default."""
    import sys
    import types

    from mnembook import client as C

    seen = []

    class FakeSI:
        def __init__(self, url, ws_options=None):
            seen.append(ws_options)

    monkeypatch.setitem(sys.modules, "substrateinterface", types.SimpleNamespace(SubstrateInterface=FakeSI))
    monkeypatch.delenv("MNEM_WS_READ_TIMEOUT", raising=False)
    C.connect("ws://node:9944", read_timeout=45)
    assert seen[-1] == {"timeout": 45.0}
    C.connect("ws://node:9944")
    assert seen[-1] == {"timeout": C.WS_READ_TIMEOUT_DEFAULT}
    for bad in (0, -1, "nonsense", float("inf")):
        assert C.ws_options(bad) == {"timeout": C.WS_READ_TIMEOUT_DEFAULT}
