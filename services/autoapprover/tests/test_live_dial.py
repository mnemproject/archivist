"""`autoapprover.api:live_app` must dial the chain through the reconnect armor.

THE WEDGE REGRESSION (mnembyte join_project, 2026-08-07). `live_app` dialed a bare
`SubstrateInterface(url=rpc)` and handed it to `build_stack`. substrate-interface holds a long-lived
websocket and does NOT auto-reconnect, so in a warm Cloud Run instance one idle-dropped socket turned
EVERY later chain read into an uncaught BrokenPipeError — permanently, because each failed retry kept the
instance warm enough that it never recycled.

Asserted STRUCTURALLY — on the IDENTITY of the object handed to `build_stack` — never on source text: a
source-text pin is satisfied by a comment that merely mentions `dial_substrate`, and pinning one spelling
of the old dial lets `SubstrateInterface(rpc)` or a kwarg variant restore the bug untouched. Every import
in `live_app` is call-time lazy, so the whole dependency tree is faked here (the sibling `mnembook` and
`bootstrap` packages, and the live-only `substrateinterface`, are not on this suite's path).
"""
import sys
import types

import pytest


class _Stop(Exception):
    """Ends live_app at the assertion point — nothing past build_stack is under test here."""


def test_live_app_dials_the_chain_through_the_reconnect_armor(monkeypatch):
    from autoapprover import api

    sentinel = object()
    seen = {}

    def _build_stack(config, **kw):
        seen.update(kw)
        raise _Stop

    signer = types.SimpleNamespace(ss58_address="5Custodian", sign=lambda m: b"\x00" * 64)
    monkeypatch.setitem(sys.modules, "mnembook.client",
                        types.SimpleNamespace(dial_substrate=lambda url: sentinel))
    monkeypatch.setitem(sys.modules, "substrateinterface", types.SimpleNamespace(
        Keypair=types.SimpleNamespace(create_from_mnemonic=lambda *a, **k: signer)))
    monkeypatch.setitem(sys.modules, "bootstrap.stack", types.SimpleNamespace(build_stack=_build_stack))
    monkeypatch.setitem(sys.modules, "bootstrap.plan",
                        types.SimpleNamespace(default_config=lambda *a, **k: object()))
    monkeypatch.setenv("MNEM_RPC", "ws://node:9944")
    monkeypatch.setenv("MNEM_OPERATOR_MNEMONIC", "//Alice")
    monkeypatch.setenv("AUTOAPPROVER_REQUEST_CHANNEL", "4")
    monkeypatch.setenv("AUTOAPPROVER_REQUEST_BOOK_UUID", "req-book-uuid")
    monkeypatch.setenv("MNEM_CONTENT_KEY_HEX", "aa" * 32)
    monkeypatch.delenv("MNEM_CLOUD_STORE_REF", raising=False)
    monkeypatch.delenv("MNEM_KEYRING_PATH", raising=False)
    monkeypatch.delenv("MNEM_SHARED_INDEX_URL", raising=False)

    with pytest.raises(_Stop):
        api.live_app()
    assert seen["chain_client"] is sentinel, \
        "autoapprover no longer dials the chain through the reconnect armor"
