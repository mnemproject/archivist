"""Self-discovery reads (B2): the two node-less lookups a cold operator needs to answer *whoami*
from an address + one index URL, so losing the whole local tree is recoverable and nothing local is
the only copy of anything authoritative.

Both are exposed as index HTTP routes (`app.create_app`): a node-less operator hits the index instead
of dialling a chain RPC of their own.

- `make_principal_resolver(mnembook)` → `address -> {principal_channel, principal_book} | None`.
  This is the index-side twin of the resolution `ops/collect-keys.py` did over its OWN RPC
  (`principal_channel_of` + `book_uuid(genesis, channel)`) — folded onto the index so a keyholder with
  no node can find WHERE their principal book lives. Chain-public (the on-chain `PrincipalChannelOf`
  map is a keyed read; the derived book UUID is deterministic), so it needs no auth — exactly like
  the existing path→kuri `/list` surface `collect-keys` already leans on.

- `make_head_provider(repo, store_factory)` → `book_uuid -> head_summary | None`. The book's HEAD-commit
  summary (`content.commit.head_summary`) — `{commit_kuri, seq, size_bytes, size_delta_bytes,
  root_kuri}` — so a whoami reports per-book counts/size WITHOUT a tree walk. The head COMMIT KURI is
  the projection's O(1) serving head (`repo.book_heads`, the same record the two-head model maintains);
  the ONE commit yObj it names is read from the content store (`store_factory(book_uuid).get(kuri)`)
  and summarized. O(1): one head-record read + one blob read, never O(book).
"""
from __future__ import annotations

from typing import Any, Callable, Optional


def make_principal_resolver(mnembook: Any) -> Callable[[str], Optional[dict]]:
    """`address -> {principal_channel, principal_book} | None` over a live/duck-typed mnembook client
    (needs `principal_channel_of` + `genesis_hash`). None when the address has no principal channel
    (inventory never bootstrapped) — the caller 404s. Any chain-read blip is treated as "unresolved"
    (None), never a crash, matching the runtime's `_channel_of_uncached` posture."""
    from content.book_id import book_uuid as _book_uuid

    def resolve(address: str) -> Optional[dict]:
        try:
            channel = mnembook.principal_channel_of(address)
            if channel is None:
                return None
            return {"principal_channel": int(channel),
                    "principal_book": _book_uuid(mnembook.genesis_hash(), int(channel))}
        except Exception:  # noqa: BLE001 — a chain read blip is "unresolved", not a 500
            return None

    return resolve


def make_head_provider(repo: Any,
                       store_factory: Callable[[str], Any]) -> Callable[[str], Optional[dict]]:
    """`book_uuid -> head_summary | None`. The head COMMIT is the projection's serving head
    (`repo.book_heads`); its yObj bytes come from `store_factory(book_uuid)` (a `book_uuid -> content
    store` with `.get(kuri) -> bytes`). None when the book has no recorded head (unknown / a legacy
    writer that predates the two-head record) or its head blob can't be read here — the caller 404s
    rather than tree-walking to reconstruct it."""
    import json

    from content.commit import head_summary

    def head(book_uuid: str) -> Optional[dict]:
        heads = repo.book_heads(book_uuid)
        if not heads or not heads.get("serving_commit_kuri"):
            return None
        commit_kuri = heads["serving_commit_kuri"]
        try:
            store = store_factory(book_uuid)
            commit = json.loads(bytes(store.get(commit_kuri)).decode("utf-8"))
        except Exception:  # noqa: BLE001 — an unreadable head blob is "unknown here", not a 500
            return None
        return head_summary(commit, kuri=commit_kuri)

    return head
