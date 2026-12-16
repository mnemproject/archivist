"""The index mint's POST budget is `content.transport.index_post_timeout()` (env `MNEM_INDEX_POST_TIMEOUT`),
not a literal 30 — the one transport timeout no env reached (a live 280-object push died on it)."""
from __future__ import annotations

import content.http_pool as http_pool
from bootstrap import kilai as bk


def test_the_mint_post_uses_the_env_budget(monkeypatch):
    seen = {}

    def fake_request(method, url, *, body=None, headers=None, timeout=30.0, trust="default"):
        seen.update(method=method, url=url, timeout=timeout)
        return 200, b'{"ok": true}'

    monkeypatch.setattr(http_pool, "request", fake_request)
    monkeypatch.setenv("MNEM_INDEX_POST_TIMEOUT", "95")
    assert bk._post_json("https://idx/authorize-write", {"a": 1}) == (200, {"ok": True})
    assert seen == {"method": "POST", "url": "https://idx/authorize-write", "timeout": 95.0}
    monkeypatch.delenv("MNEM_INDEX_POST_TIMEOUT")
    bk._post_json("https://idx/authorize-write", {})
    assert seen["timeout"] == 30.0
