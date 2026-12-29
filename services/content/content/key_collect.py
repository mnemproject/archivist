"""Collect a delivered content key IN-PROCESS — the guest side of `content.keydelivery`, for a service seat.

`ops/collect-keys.py` is the same walk for a person at a shell. A long-running service (the drive) that is
granted a book must take that book's key without a person: this module is the walk as a library, over an
injected `Http` seam so it is tested without a network.

When a custodian grants a seat a book, it seals the book's content key to the seat's X25519 key and files a
`keygrants` leaf, PUBLIC, in the seat's principal book: `/keyring/<role>/<aa>/<bb>/<project>/<book>.yobj`, or the
legacy flat `/keyring/<book>.yobj` — both layouts live, several leaves per book possible. The walk:

  1. list `/keyring` over the index's public folder listing (every page), collecting every `.yobj`;
  2. keep the leaves for the book, in `keygrants.select_grants_paths` merge order — all of them, never one;
  3. for each, a read capability from the SIGNED `/authorize-request` (a device token vouched for by a
     chain-key delegation: the seat proves key possession; no unsigned principal);
  4. fetch the leaf raw from the media gateway (public bytes);
  5. merge the grants and unwrap with the seat's key: its PQ seed's bundle first (post-quantum design PD1, build plan
     N2: a seat born post-quantum native has every grant sealed to the hybrid key of its separate PQ seed, and the
     96-byte bundle from that seed ALONE opens v2 and v1 grants to its `enc_key`), then the given X25519 pair, then
     each RETIRED pair (the seat's earlier `enc_key`, kept for the grants sealed to it before).

The key is returned, never logged. `KeyNotDelivered` says the grant has not landed (no leaf, or none sealed to
this seat): a book the seat is seated on but cannot open YET.
"""
from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterable, Optional, Protocol

from . import reqauth
from .keygrants import merge_grants, select_grants_paths, unwrap_content_key

#: the delegation only has to outlive the round trips of one collect
DELEGATION_TTL_SECONDS = 600
#: a /keyring tree with more folders than this is not a principal book's — stop rather than walk forever
MAX_FOLDERS = 2000
#: listing pages in one walk, all folders together — a cursor that never ends is a broken index
MAX_PAGES = 5000


class KeyNotDelivered(Exception):
    """The seat holds no grant for the book yet (no leaf, or no entry sealed to its key)."""


class CollectFailed(Exception):
    """The walk could not be completed (the index or the media gateway refused) — try again later."""


class Http(Protocol):
    def get_json(self, url: str, headers: Optional[dict] = None) -> tuple: ...   # (status, dict)
    def post_json(self, url: str, body: dict) -> tuple: ...           # (status, dict)
    def get_bytes(self, url: str, headers: dict) -> bytes: ...


class UrllibHttp:  # pragma: no cover — live wiring; the walk is tested over a fake Http
    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout

    def _open(self, req):
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310 — operator-set URLs
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            # unreachable, reset, timed out: the walk could not be done now — never an exception the caller
            # does not know to expect
            raise CollectFailed(f"the index or media gateway could not be reached ({type(e).__name__})") from e

    def get_json(self, url: str, headers: Optional[dict] = None) -> tuple:
        status, raw = self._open(urllib.request.Request(url, headers=headers or {}, method="GET"))
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {}

    def post_json(self, url: str, body: dict) -> tuple:
        status, raw = self._open(urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                                        headers={"content-type": "application/json"}))
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {}

    def get_bytes(self, url: str, headers: dict) -> bytes:
        status, raw = self._open(urllib.request.Request(url, headers=headers, method="GET"))
        if status != 200:
            raise CollectFailed(f"the media gateway answered {status}")
        return raw


def default_media(index_url: str) -> str:
    """index.<domain> → media.<domain>, the convention `ops/collect-keys.py` follows."""
    return index_url.replace("//index.", "//media.", 1) if "//index." in index_url else index_url


def _list(http: Http, index_url: str, book: str, folder: str, pages: list,
          sign: Optional[Callable[[], dict]] = None) -> list:
    """The direct children of `folder` — only entries whose path IS a child of it (an index answering with
    anything else is not trusted to steer the walk)."""
    out, cursor = [], None
    while True:
        pages[0] += 1
        if pages[0] > MAX_PAGES:
            raise CollectFailed("the index's listing of /keyring does not end")
        q = {"folder": folder}
        if cursor:
            q["cursor"] = cursor
        status, got = http.get_json(f"{index_url}/books/{book}/list?{urllib.parse.urlencode(q)}",
                                    sign() if sign is not None else None)
        if status == 404:
            return out                              # no such folder (yet): nothing delivered here
        if status != 200 or not isinstance(got, dict):
            raise CollectFailed(f"the index answered {status} listing {folder}")
        for e in got.get("entries") or []:
            path = e.get("path") if isinstance(e, dict) else None
            if isinstance(path, str) and path.startswith(folder + "/") and "/" not in path[len(folder) + 1:] \
                    and path[len(folder) + 1:] not in ("", ".", ".."):
                out.append(e)
        cursor = got.get("next_cursor")
        if not cursor:
            return out


def grants_leaves(http: Http, index_url: str, principal_book: str, granted_book: str,
                  sign: Optional[Callable[[], dict]] = None) -> list:
    """`[(path, kuri)]` for every grants leaf of `granted_book` under `/keyring`, in merge order. `sign()` gives the
    headers of one signed listing; an index that asks for them (`INDEX_REQUIRE_LIST_AUTH`) refuses the walk without."""
    kuri_by_path: dict = {}
    frontier, seen, pages = ["/keyring"], 0, [0]
    while frontier:
        seen += 1
        if seen > MAX_FOLDERS:
            raise CollectFailed("the /keyring tree is larger than any principal book's")
        for e in _list(http, index_url, principal_book, frontier.pop(), pages, sign):
            path = e.get("path")
            if not isinstance(path, str):
                continue
            if e.get("is_folder"):
                frontier.append(path)
            elif path.endswith(".yobj") and e.get("kuri"):
                kuri_by_path[path] = e["kuri"]
    return [(p, kuri_by_path[p]) for p in select_grants_paths(list(kuri_by_path), granted_book)]


def recipient_candidates(*, pq_seed: Any = None, enc_private: Optional[bytes] = None,
                         enc_public: Optional[bytes] = None, retired: Iterable = ()) -> "list[tuple[bytes, bytes]]":
    """The `(private, public)` pairs a reader opens a grant with, in order: the PQ seed's (96-byte bundle, X25519
    public), then `(enc_private, enc_public)`, then each retired pair. `enc_private` may be the 32-byte X25519 key or
    a 96-byte bundle. Raises `ValueError` when none is given. In memory only; nothing is logged."""
    out: "list[tuple[bytes, bytes]]" = []
    if pq_seed is not None:
        from mnem_core.pq_seed import derive_pq_identity
        ident = derive_pq_identity(pq_seed)
        out.append((ident.private_bundle, ident.x25519_public))
        del ident
    if enc_private is not None and enc_public is not None:
        out.append((bytes(enc_private), bytes(enc_public)))
    for priv, pub in retired or ():
        out.append((bytes(priv), bytes(pub)))
    if not out:
        raise ValueError("collect_content_key needs the seat's PQ seed or an enc key pair")
    return out


def collect_content_key(*, http: Http, index_url: str, principal_book: str, granted_book: str, address: str,
                        chain_sign: Callable[[bytes], str], enc_private: Optional[bytes] = None,
                        enc_public: Optional[bytes] = None, media_url: Optional[str] = None,
                        now: Optional[Callable[[], float]] = None, pq_seed: Any = None,
                        retired: Iterable = ()) -> bytes:
    """The content key of `granted_book`, as delivered to `address`: opened with the seat's PQ seed (its 24 PQ
    words or 32-byte mini secret), its X25519 pair `enc_*`, or a retired pair, the first that holds a grant
    (`recipient_candidates`)."""
    candidates = recipient_candidates(pq_seed=pq_seed, enc_private=enc_private, enc_public=enc_public,
                                      retired=retired)
    index_url = index_url.rstrip("/")
    media = (media_url or default_media(index_url)).rstrip("/")
    clock = now or time.time
    # one delegation for the whole walk (the chain key signs once); each listing has its own token
    delegate = chain_sign if isinstance(chain_sign, reqauth.SessionDelegate) else \
        reqauth.SessionDelegate(chain_sign, ttl_seconds=DELEGATION_TTL_SECONDS)

    def sign() -> dict:
        return reqauth.list_request_headers(address, delegate, principal_book, route="list", now=int(clock()),
                                            nonce=os.urandom(12).hex())
    leaves = grants_leaves(http, index_url, principal_book, granted_book, sign)
    if not leaves:
        raise KeyNotDelivered(f"no grant for {granted_book} has been delivered to {address} yet")
    fetched = []
    for path, kuri in leaves:
        body = reqauth.authorize_request_body(address, chain_sign, principal_book, kuri, now=int(clock()),
                                              nonce=os.urandom(12).hex(), ttl_seconds=DELEGATION_TTL_SECONDS)
        status, grant = http.post_json(f"{index_url}/authorize-request", body)
        if status != 200 or not isinstance(grant, dict) or not grant.get("capability"):
            raise CollectFailed(f"the index refused a read of a grants leaf ({status})")
        headers = {"x-mnem-capability": grant["capability"]}
        if grant.get("redirect_url"):
            headers["x-mnem-redirect"] = grant["redirect_url"]
        try:
            raw = http.get_bytes(f"{media}/{urllib.parse.quote(principal_book, safe='')}/objects"
                                 f"{urllib.parse.quote(path, safe='/')}", headers)
            fetched.append(json.loads(raw))
        except ValueError:
            raise CollectFailed(f"a grants leaf was not JSON ({path})")
    grants = merge_grants(fetched, granted_book)
    if grants is None:
        raise KeyNotDelivered(f"the grants leaves carry no grant for {granted_book}")
    for priv, pub in candidates:
        try:
            return unwrap_content_key(grants, priv, pub)
        except Exception:  # noqa: BLE001 — not sealed to this key: try the next (a retired one opens old grants)
            continue
    raise KeyNotDelivered(f"no grant for {granted_book} is sealed to this seat's key")
