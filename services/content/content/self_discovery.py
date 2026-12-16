"""Self-discovery (B2) + access management (B3): answer *whoami* — who am I, who is my custodian,
what do I run — from the COLDEST start: an operator holding only a key + one archive index URL, no
node, no local tree. Also the LOCAL registry an operator uses to join/leave/hide the archives they
relate to (B3) — never a chain write.

The local store is a CACHE; losing it must be recoverable. This module holds the pure pieces of that
recovery (the network/signing wiring is the ops layer's, exactly as `ops/collect-keys.py` keeps
substrate out of its testable core):

- `OperatorRegistry` — the small local registry pairing known archive INDEX URLs with introduced
  substrate ADDRESSES. An operator can relate to MULTIPLE distinct archives, and `genesis` /
  `principal_book` are per-ARCHIVE facts (the SAME address has a different principal_book UUID at
  each archive it has joined) — so the registry is `address -> {index_url -> per-archive record}`,
  each record carrying `{genesis?, principal_book?, hidden, last_whoami?, last_whoami_at?}`. It is a
  REBUILDABLE cache: everything in it is re-derivable from an address + one index URL (the
  `/principal-book` resolve), so nothing here is the only copy of anything authoritative — delete the
  file and re-introduce. `last_whoami` is an extra convenience on top of that: a cached snapshot of the
  last successfully assembled `whoami` answer for a (address, index_url) pair, so a fully offline
  whoami can answer from cache (clearly stale-marked) when the index is unreachable. Persisted
  atomically (temp+rename, 0600).

  Access management rides the same registry, kept to three small, non-overlapping local acts:
  - **join** = `remember_archive` — introduce/update an (address, index_url) relationship.
  - **local forget** = `forget_archive` — drop ONE (address, index_url) entry. Reversible (just
    re-introduce), touches nothing on chain. This is NOT an on-chain revoke — a governed chain write
    to actually revoke an operator's access is explicitly out of scope here.
  - **hide/show** = `hide_archive` / `unhide_archive` — a purely local, reversible display flag. Never
    calls `forget_archive`, never touches chain; it only affects what `archives_for(..., include_hidden=)`
    returns.

- `is_index_up` — a tiny health-check primitive (network injected, so it's unit-testable without a
  socket) for the "discover an archive, then check if its index answers" flow.

- `assemble_whoami` — the pure composer that folds the pieces a cold reader fetches over the index
  (the resolved principal book, the operator's decoded `whoami` leaf, and each archive's HEAD summary)
  into ONE normalized answer. Every field it surfaces traces to an O(1) read — the `/principal-book`
  keyed lookup, the single sealed `whoami` leaf, and per-book `/head` (`content.commit.head_summary`)
  — never a tree walk. It is pure and per-archive already (it takes one archive's already-fetched
  pieces); the registry's multi-archive shape doesn't change its signature — a caller loops over
  `archives_for(address)` and calls it once per archive.

The recovery path (address + one index URL): `/principal-book?address=` → principal_book →
(signed read of `/whoami.yobj` — the `ops/collect-keys.py` capability flow) → custodian + deployment +
`projects[]`; then per archive `/books/{uuid}/list` (books) + `/books/{uuid}/head` (counts/size).
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Iterable, Optional


def _norm_index_url(index_url: str) -> str:
    """Canonicalize an index origin for stable registry keys: strip trailing slashes + lowercase the
    scheme+host. A remembered URL and a freshly-typed one must collide so re-introduction dedupes."""
    return (index_url or "").strip().rstrip("/")


class OperatorRegistry:
    """A rebuildable local cache: `address -> {index_url -> per-archive record}`. NOT authoritative —
    every entry re-derives from an address + one index URL, so it is safe to lose. Each per-archive
    record is `{"genesis": str|None, "principal_book": str|None, "hidden": bool,
    "last_whoami": dict|None, "last_whoami_at": str|None}`. `path` is the JSON file it persists to (a
    home under the vault, chosen by the caller); an absent/empty file loads as empty."""

    def __init__(self, path: Optional[str] = None, *, _data: Optional[dict] = None) -> None:
        self.path = os.path.expanduser(path) if path else None
        self._by_address: dict = dict(_data or {})

    @classmethod
    def load(cls, path: str) -> "OperatorRegistry":
        p = os.path.expanduser(path)
        data: dict = {}
        if os.path.exists(p):
            with open(p) as fh:
                data = json.load(fh) or {}
        return cls(path, _data=data)

    # -- internal -----------------------------------------------------------------------------

    def _record(self, address: str, index_url: str) -> Optional[dict]:
        return self._by_address.get(address, {}).get(_norm_index_url(index_url))

    def _require_record(self, address: str, index_url: str) -> dict:
        url = _norm_index_url(index_url)
        archives = self._by_address.setdefault(address, {})
        return archives.setdefault(url, {"genesis": None, "principal_book": None, "hidden": False,
                                          "last_whoami": None, "last_whoami_at": None})

    # -- join / introduce -----------------------------------------------------------------------

    def remember_archive(self, address: str, index_url: str, *, genesis: Optional[str] = None,
                         principal_book: Optional[str] = None) -> None:
        """Introduce (or re-visit) `address` at `index_url` (idempotent). A later non-None `genesis`
        / `principal_book` supersedes an earlier one for THIS (address, index_url) pair only — it
        never leaks to any other archive this address has joined. A plain re-visit (both None) leaves
        the remembered facts untouched."""
        if not address or not _norm_index_url(index_url):
            raise ValueError("remember_archive requires a non-empty address and index_url")
        entry = self._require_record(address, index_url)
        if genesis:
            entry["genesis"] = genesis
        if principal_book:
            entry["principal_book"] = principal_book

    def remember(self, address: str, index_url: str, *, principal_book: Optional[str] = None) -> None:
        """Back-compat alias for `remember_archive` (no genesis)."""
        self.remember_archive(address, index_url, principal_book=principal_book)

    # -- per-archive queries --------------------------------------------------------------------

    def archives_for(self, address: str, *, include_hidden: bool = False) -> list[str]:
        """The remembered index URLs for `address` (empty if unknown), hidden ones excluded by
        default — the "show hidden" path passes `include_hidden=True` to see everything."""
        archives = self._by_address.get(address, {})
        return [url for url, rec in archives.items() if include_hidden or not rec.get("hidden")]

    def index_urls_for(self, address: str) -> list[str]:
        """Alias for `archives_for(address)` (non-hidden only) — kept for the B2 call shape."""
        return self.archives_for(address)

    def principal_book_for(self, address: str, index_url: str) -> Optional[str]:
        """The remembered principal_book for `address` AT `index_url`, or None (never resolved, or
        this archive was never joined)."""
        rec = self._record(address, index_url)
        return rec.get("principal_book") if rec else None

    def genesis_for(self, address: str, index_url: str) -> Optional[str]:
        """The remembered chain genesis for `address` AT `index_url`, or None."""
        rec = self._record(address, index_url)
        return rec.get("genesis") if rec else None

    def addresses(self) -> list[str]:
        """Every introduced address (the operators this machine has met)."""
        return list(self._by_address)

    # -- whoami cache ----------------------------------------------------------------------------

    def cache_whoami(self, address: str, index_url: str, whoami_snapshot: dict, *, at: str) -> None:
        """Cache the last successfully assembled `whoami` answer for (address, index_url), stamped
        `at` (an ISO timestamp the caller supplies). A convenience cache only — never the only copy of
        anything it holds (every field re-derives from a fresh whoami assembly)."""
        if not address or not _norm_index_url(index_url):
            raise ValueError("cache_whoami requires a non-empty address and index_url")
        entry = self._require_record(address, index_url)
        entry["last_whoami"] = dict(whoami_snapshot)
        entry["last_whoami_at"] = at

    def cached_whoami(self, address: str, index_url: str) -> tuple[Optional[dict], Optional[str]]:
        """The cached `(snapshot, cached_at)` for (address, index_url), or `(None, None)` if never
        cached (or the archive was never joined) — the offline fallback when the index is
        unreachable; the caller is responsible for marking it possibly-stale to a reader."""
        rec = self._record(address, index_url)
        if not rec or rec.get("last_whoami") is None:
            return None, None
        return dict(rec["last_whoami"]), rec.get("last_whoami_at")

    # -- remove access (local only — never a chain write) -----------------------------------------

    def forget_archive(self, address: str, index_url: str) -> bool:
        """Drop ONLY the (address, index_url) entry. True if it was present. Reversible — a fresh
        `remember_archive` re-derives it. This is a LOCAL cache eviction, never an on-chain revoke."""
        archives = self._by_address.get(address)
        if not archives:
            return False
        existed = archives.pop(_norm_index_url(index_url), None) is not None
        if not archives:
            self._by_address.pop(address, None)
        return existed

    def forget(self, address: str) -> bool:
        """Drop `address` entirely (every archive it joined). True if it was present."""
        return self._by_address.pop(address, None) is not None

    # -- hide / show (purely local display flag — never forget, never chain) ----------------------

    def hide_archive(self, address: str, index_url: str) -> bool:
        """Mark (address, index_url) hidden from the default listing. Does NOT forget it and never
        touches chain — strictly a display-declutter flag. False if the archive was never joined."""
        rec = self._record(address, index_url)
        if rec is None:
            return False
        rec["hidden"] = True
        return True

    def unhide_archive(self, address: str, index_url: str) -> bool:
        """Reverse `hide_archive`. False if the archive was never joined."""
        rec = self._record(address, index_url)
        if rec is None:
            return False
        rec["hidden"] = False
        return True

    def is_hidden(self, address: str, index_url: str) -> bool:
        """Whether (address, index_url) is currently hidden (False if never joined)."""
        rec = self._record(address, index_url)
        return bool(rec and rec.get("hidden"))

    # -- serialization ------------------------------------------------------------------------------

    def as_dict(self) -> dict:
        """The serializable snapshot (a deep-ish copy so a caller can't mutate internal state),
        sorted (address, then index_url) so `save`/`load` round-trips are deterministic and
        diff-friendly."""
        out: dict = {}
        for address in sorted(self._by_address):
            archives = self._by_address[address]
            out[address] = {
                url: {
                    "genesis": rec.get("genesis"),
                    "principal_book": rec.get("principal_book"),
                    "hidden": bool(rec.get("hidden", False)),
                    "last_whoami": rec.get("last_whoami"),
                    "last_whoami_at": rec.get("last_whoami_at"),
                }
                for url, rec in sorted(archives.items())
            }
        return out

    def save(self, path: Optional[str] = None) -> str:
        """Persist atomically (temp+fsync+rename, 0600) to `path` (or the load path). Returns the
        path written."""
        dest = os.path.expanduser(path) if path else self.path
        if not dest:
            raise ValueError("save needs a path (none given and the registry was built without one)")
        from content.keyring import atomic_write_text
        atomic_write_text(dest, json.dumps(self.as_dict(), indent=1, sort_keys=True))
        self.path = dest
        return dest


def is_index_up(index_url: str, *, http_get: Callable[[str], Any]) -> bool:
    """Discover -> health-check an archive's index: GET `{index_url}/health` via the injected
    `http_get` (kept out of this module exactly like `ops/collect-keys.py` keeps substrate out of its
    testable core — no real network here, fully unit-testable) and report whether it answered healthy.

    `http_get(url)` is expected to return an object with `.status_code` (int) and `.json()` (dict);
    matches the shape of a `requests`/`httpx` response, so a real caller can pass
    `functools.partial(requests.get, timeout=...)` directly. Any exception from `http_get` (a
    connection error, a timeout) is treated as "not up", never raised — this is a boolean probe, not a
    diagnostic. The `/health` route (`services/index/index/app.py`) returns `{"ok": True}`."""
    url = _norm_index_url(index_url)
    if not url:
        return False
    try:
        resp = http_get(f"{url}/health")
    except Exception:
        return False
    status = getattr(resp, "status_code", None)
    if status is not None and status != 200:
        return False
    try:
        body = resp.json()
    except Exception:
        return False
    return bool(isinstance(body, dict) and body.get("ok") is True)


def assemble_whoami(*, operator_address: str, principal_book: str,
                    whoami_leaf: dict, archives: Iterable[dict]) -> dict:
    """Fold the fetched self-discovery pieces into ONE normalized whoami answer, for a SINGLE
    (operator, archive) pair — `principal_book` here is that archive's principal-book UUID for this
    operator (per-archive, per `OperatorRegistry.principal_book_for(address, index_url)`); a caller
    juggling several joined archives calls this once per archive and keys the results itself.

    `whoami_leaf` is the operator's decoded `whoami` yObj (`content.whoami.build_whoami`'s shape):
    `custodian`, `deployment`, and `projects[]` are lifted verbatim (the leaf is the authority for
    roles + routing). `archives` is an iterable of per-book dicts already fetched over the index —
    each `{"book_uuid", "label"?, "head"?}` where `head` is a `content.commit.head_summary`
    (`{commit_kuri, seq, size_bytes, size_delta_bytes, root_kuri}`) or None for a book with no
    recorded head. Pure: no I/O, no chain, no tree walk — every field is already an O(1) read the
    caller performed. Returns `{operator_address, principal_book, custodian, deployment, projects,
    archives}`."""
    out_archives = []
    for a in archives:
        book_uuid = a.get("book_uuid")
        if not book_uuid:
            raise ValueError(f"assemble_whoami archive entry needs a book_uuid, got {a!r}")
        head = a.get("head") or {}
        out_archives.append({
            "book_uuid": book_uuid,
            "label": a.get("label"),
            "root_kuri": head.get("root_kuri"),
            "commit_kuri": head.get("commit_kuri"),
            "seq": head.get("seq"),
            "size_bytes": head.get("size_bytes"),
        })
    return {
        "operator_address": operator_address,
        "principal_book": principal_book,
        "custodian": whoami_leaf.get("custodian"),
        "deployment": whoami_leaf.get("deployment"),
        "projects": list(whoami_leaf.get("projects") or ()),
        "archives": out_archives,
    }


__all__ = ["OperatorRegistry", "assemble_whoami", "is_index_up"]
