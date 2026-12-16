"""Reading the organization's Dropbox — read-only, for copying it into projects (docs/project-concierge-build-plan.md
Part 12).

The hands hold a refresh token for a Dropbox app that was granted READ scopes only (`ops/dropbox-authorize.py`
writes it into Secret Manager, never printing it). Three walls live here, each a test:

  * every token refresh asks for exactly `SCOPES` (`scope=` downscopes the access token), and a token whose
    granted scopes reach outside them is refused before any call is made;
  * the client can call only the endpoints in `RPC` and `CONTENT` — nothing that writes, moves, shares or
    deletes exists in this module;
  * a download's bytes are checked against Dropbox's `content_hash` as they stream (`ContentHasher`).

`survey_add` / `survey_summary` are pure: a listing → a per-folder summary (counts, bytes, dates, extensions,
sample names) to depth 3, never a byte of content. `segment` / `rev_segment` turn a Dropbox name into a book path
segment without losing a file whose name is in a script `url_name` drops (Tamil, for one): such a name becomes
`item-<8 hex of SHA-256 of the whole Dropbox id>`.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Callable, Iterator, Optional, Protocol

from . import sources as src
from .sources import rev_segment, segment, survey_summary  # noqa: F401 — the neutral ones, named here too

SCOPES = ("account_info.read", "files.metadata.read", "files.content.read")
TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
RPC = {                                                  # the ONLY JSON endpoints the hands may call
    "account": "https://api.dropboxapi.com/2/users/get_current_account",
    "list_folder": "https://api.dropboxapi.com/2/files/list_folder",
    "list_folder_continue": "https://api.dropboxapi.com/2/files/list_folder/continue",
    "get_metadata": "https://api.dropboxapi.com/2/files/get_metadata",
}
CONTENT = {"download": "https://content.dropboxapi.com/2/files/download"}   # the ONLY content endpoint
BLOCK = 4 * 1024 * 1024                                  # Dropbox's content_hash block


class DropboxError(src.SourceError):
    """Dropbox refused, the transport failed, or a wall was hit. The message never carries a token."""


class NotFound(DropboxError, src.NotFound):
    """No such file or folder (or not in the allowed namespace)."""


class ScopeError(DropboxError):
    """The token's granted scopes reach outside `SCOPES`: nothing is called with it."""


class CursorReset(DropboxError, src.CursorReset):
    """Dropbox reset a listing cursor (`list_folder/continue` → 409 `reset`): the listing must start over."""


class Refused(DropboxError, src.Refused):
    """Dropbox will not hand over THIS file (restricted content, an unsupported file): its fault, not an outage."""


class HashMismatch(DropboxError, src.Mismatch):
    """The streamed bytes do not hash to the file's `content_hash`."""


def scopes_ok(granted) -> bool:
    """True when every granted scope is one of `SCOPES` (a space-separated string or a list; empty is refused)."""
    names = granted.split() if isinstance(granted, str) else list(granted or [])
    return bool(names) and set(names) <= set(SCOPES)


class ContentHasher:
    """Dropbox's content_hash: SHA-256 over the concatenated SHA-256 of each 4 MiB block, fed in any chunking."""

    def __init__(self):
        self._outer, self._block, self._filled = hashlib.sha256(), hashlib.sha256(), 0

    def update(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            take = min(BLOCK - self._filled, len(view))
            self._block.update(view[:take])
            self._filled += take
            view = view[take:]
            if self._filled == BLOCK:
                self._outer.update(self._block.digest())
                self._block, self._filled = hashlib.sha256(), 0

    def hexdigest(self) -> str:
        outer = self._outer.copy()
        if self._filled:
            outer.update(self._block.digest())
        return outer.hexdigest()


class Http(Protocol):
    """The transport: `requests.Session`-shaped. `post` returns an object with `status_code`, `headers`, `json()`,
    `iter_content(n)` and `close()`."""

    def post(self, url: str, **kw): ...


class Download:
    """One file's bytes as a stream (`read(n)`), its Dropbox metadata (`meta`), and the content-hash check: reading
    to the end raises `HashMismatch` when the bytes are not the file Dropbox described."""

    def __init__(self, response, meta: dict):
        self.meta = meta
        self._resp, self._chunks = response, response.iter_content(1024 * 1024)
        self._buf, self._hash, self._done, self.size = b"", ContentHasher(), False, 0

    def read(self, n: int = -1) -> bytes:
        while not self._done and (n < 0 or len(self._buf) < n):
            try:
                chunk = next(self._chunks)
            except StopIteration:
                self._finish()
                break
            except Exception as e:                       # a connection dropped mid-file: the type, never the text
                raise DropboxError(f"the download broke off: {type(e).__name__}") from e
            if chunk:
                self._hash.update(chunk)
                self.size += len(chunk)
                self._buf += chunk
        if n < 0:
            out, self._buf = self._buf, b""
        else:
            out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _finish(self) -> None:
        self._done = True
        want = self.meta.get("content_hash")
        if not want or self._hash.hexdigest() != want:
            raise HashMismatch(f"{self.meta.get('path_display') or self.meta.get('id')}: the bytes do not match "
                               "Dropbox's content_hash")
        if int(self.meta.get("size") or 0) != self.size:
            raise HashMismatch(f"{self.meta.get('path_display') or self.meta.get('id')}: {self.size} bytes, "
                               f"Dropbox said {self.meta.get('size')}")

    def close(self) -> None:
        self._resp.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class DropboxSource:
    """The read-only Dropbox client. `namespace` (a team space's namespace id) roots every path there; without it,
    paths are the linked account's own."""

    def __init__(self, http: Http, *, app_key: str, app_secret: str, refresh_token: str,
                 namespace: Optional[str] = None, clock: Callable[[], float] = time.time):
        if not (app_key and app_secret and refresh_token):
            raise DropboxError("the Dropbox app key, secret and refresh token are all needed")
        self._http, self._key, self._secret, self._refresh = http, app_key, app_secret, refresh_token
        self.namespace, self._clock = namespace, clock
        self._access, self._expires, self.granted, self.scopes_echoed = None, 0.0, (), False

    # -- the token: refreshed with scope= on every refresh, refused if it reaches past SCOPES --------------------

    def _token(self) -> str:
        if self._access and self._clock() < self._expires - 60:
            return self._access
        try:
            r = self._http.post(TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": self._refresh,
                                                 "client_id": self._key, "client_secret": self._secret,
                                                 "scope": " ".join(SCOPES)}, timeout=60)
        except Exception as e:
            raise DropboxError(f"the token refresh failed: {type(e).__name__}") from e
        if r.status_code != 200:
            raise DropboxError(f"the token refresh was refused ({r.status_code})")
        got = r.json()
        # a refresh that names its scopes is held to them; one that names none was downscoped by our `scope=`
        self.scopes_echoed = "scope" in got
        granted = got["scope"] if self.scopes_echoed else " ".join(SCOPES)
        if not scopes_ok(granted):
            raise ScopeError("the Dropbox token reaches past the read-only scopes — nothing is called with it")
        self._access, self._expires = got.get("access_token"), self._clock() + float(got.get("expires_in") or 0)
        self.granted = tuple(sorted(granted.split()))
        if not self._access:
            raise DropboxError("the token refresh returned no access token")
        return self._access

    def _headers(self) -> dict:
        h = {"Authorization": f"Bearer {self._token()}"}
        if self.namespace:
            h["Dropbox-API-Path-Root"] = json.dumps({".tag": "namespace_id", "namespace_id": self.namespace})
        return h

    def _rpc(self, name: str, body: Optional[dict]) -> dict:
        url = RPC[name]                                  # a KeyError is a programming error, never a call
        try:
            r = self._http.post(url, headers={**self._headers(), "Content-Type": "application/json"},
                                data=json.dumps(body) if body is not None else "null", timeout=120)
        except DropboxError:
            raise
        except Exception as e:
            raise DropboxError(f"dropbox {name} failed: {type(e).__name__}") from e
        if r.status_code == 409 and "not_found" in _summary(r):
            raise NotFound(f"dropbox {name}: not found")
        if r.status_code == 409 and name == "list_folder_continue" and _summary(r).startswith("reset"):
            raise CursorReset("dropbox reset the listing cursor")
        if r.status_code != 200:
            raise DropboxError(f"dropbox {name} answered {r.status_code}: {_summary(r)[:200]}")
        return r.json()

    # -- reads ---------------------------------------------------------------------------------------------------

    def account(self) -> dict:
        a = self._rpc("account", None)
        return {"account_id": a.get("account_id"), "name": (a.get("name") or {}).get("display_name"),
                "team": bool(a.get("team"))}

    def status(self) -> dict:
        """What `/sources/dropbox/status` shows: the account, the namespace, and the scopes the current token holds."""
        acct = self.account()
        return {**acct, "namespace": self.namespace, "scopes": list(self.granted),
                "scopes_from": "granted" if self.scopes_echoed else "requested (the refresh named none)"}

    name = "dropbox"

    def survey_roots(self) -> list:
        return [""]

    @staticmethod
    def valid_id(text) -> bool:
        return isinstance(text, str) and re.fullmatch(r"id:[A-Za-z0-9_-]{1,64}", text) is not None

    def page(self, path: str = "", cursor: Optional[str] = None) -> dict:
        """One page of a recursive listing, normalized: `{entries, cursor, has_more}` — resumable from the cursor."""
        if cursor:
            got = self._rpc("list_folder_continue", {"cursor": cursor})
        else:
            got = self._rpc("list_folder", {"path": path, "recursive": True, "include_non_downloadable_files": True,
                                            "limit": 2000})
        return {"entries": [normalize(e) for e in got.get("entries") or []], "cursor": got.get("cursor"),
                "has_more": bool(got.get("has_more"))}

    def folder(self, folder_id: str) -> dict:
        """`metadata` in the neutral shape: the node (its path) and its ancestors (its path's prefixes)."""
        m = self.metadata(folder_id)
        lower = str(m.get("path_lower") or "")
        parts = [p for p in lower.split("/") if p]
        return {".tag": m.get(".tag"), "id": m.get("id"), "node": lower, "path_lower": lower,
                "path_display": str(m.get("path_display") or lower),
                "ancestors": ["/" + "/".join(parts[:i]) for i in range(1, len(parts))]}

    def refresh(self, row: dict):
        """Dropbox downloads the listed revision itself (`rev:`), so a later edit never fails the check: None."""
        return None

    def open(self, row: dict) -> "Download":
        return self.download(row["id"], row.get("rev") or None)

    def walk(self, path: str = "") -> Iterator[dict]:
        got = self.page(path)
        yield from got["entries"]
        while got["has_more"]:
            got = self.page(cursor=got["cursor"])
            yield from got["entries"]

    def metadata(self, path_or_id: str) -> dict:
        return self._rpc("get_metadata", {"path": path_or_id})

    def download(self, file_id: str, rev: Optional[str] = None) -> Download:
        """The file's bytes as a `Download` stream. `rev` pins the exact revision the manifest recorded."""
        arg = {"path": f"rev:{rev}"} if rev else {"path": file_id}
        try:
            r = self._http.post(CONTENT["download"], headers={**self._headers(), "Dropbox-API-Arg": json.dumps(arg)},
                                stream=True, timeout=300)
        except DropboxError:
            raise
        except Exception as e:
            raise DropboxError(f"dropbox download failed: {type(e).__name__}") from e
        if r.status_code == 409:
            why = _summary(r)
            r.close()
            if "not_found" in why:
                raise NotFound(f"dropbox download: {file_id} not found")
            raise Refused(f"dropbox download refused: {why[:200] or 409}")
        if r.status_code != 200:
            r.close()
            raise DropboxError(f"dropbox download answered {r.status_code}")
        try:
            meta = json.loads(r.headers.get("Dropbox-API-Result") or "{}")
        except ValueError:
            r.close()
            raise DropboxError("dropbox download answered without its metadata")
        if meta.get("id") != file_id:
            r.close()
            raise DropboxError("dropbox answered with a different file")
        return Download(r, meta)


def _summary(r) -> str:
    try:
        return str(r.json().get("error_summary") or "")
    except Exception:  # noqa: BLE001 — an error body that is not JSON says nothing useful
        return ""


# -- the neutral shape (Part 12b·A): a Dropbox listing entry → `sources.entry` ------------------------------------

def normalize(e: dict) -> dict:
    """A raw Dropbox entry in the shape every source gives. The tree is keyed by `path_lower` (Dropbox paths are
    unique, case-insensitively), so an entry's parent is its path's parent."""
    lower = str(e.get("path_lower") or "")
    tag = e.get(".tag")
    return src.entry(tag=tag if tag in ("file", "folder") else "deleted", id=str(e.get("id") or lower), node=lower,
                     parent=lower.rpartition("/")[0], name=str(e.get("name") or lower.rpartition("/")[2]),
                     path_display=str(e.get("path_display") or lower), path_lower=lower, rev=str(e.get("rev") or ""),
                     size=int(e.get("size") or 0) if tag == "file" else None,
                     checksum={"kind": "dropbox", "value": e["content_hash"]} if e.get("content_hash") else None,
                     modified=e.get("server_modified"),
                     skip="Dropbox cannot download it (a Paper doc or similar)"
                     if e.get("is_downloadable") is False else None)


def survey_add(state: dict, entries: list) -> dict:
    """`sources.survey_add` over Dropbox entries, raw or already normalized."""
    return src.survey_add(state, [e if "node" in e else normalize(e) for e in entries])


class DropboxLive:  # pragma: no cover — the live transport
    """`requests.Session` as the `Http` — redirects refused, so a bearer never follows Dropbox elsewhere."""

    def __init__(self):
        import requests
        self._s = requests.Session()
        self._s.max_redirects = 0

    def post(self, url: str, **kw):
        return self._s.post(url, allow_redirects=False, **kw)
