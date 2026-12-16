"""SA8: the real `InboxSource` for a hosted tenant, over the narrow read-only credential (Q45: a console API key holding
`agent-inbox:read` (NOT `inbox:read`, which is an AI-connection scope), held 0600 in the agent environment's vault, never a console session, a gcloud token or the runtime key).

READ-ONLY and FAIL CLOSED. One GET, one bearer key, a bounded answer. Anything that is not a clean 200 with the expected
shape raises `InboxReadError`: an empty list is only ever returned for a real, well-formed, empty Inbox, so a dead route, a
revoked key or a garbled answer can never read as an all-clear. The key is read from the vault file by this module, is held
in a private attribute, and appears in no message, repr or exception text. The transport is injectable (`fetch`), so tests
touch no network.

THE CONTRACT is the web console's `GET /service/inbox/pending` (mnem-cloud, row SA7): one GET with no query, answered
`{"pending": [{id, kind, requester, target?, created}]}` and nothing else. The tenant URL is the console's. The route carries
no `params` or card text, so the matchers see only kind, requester and target and can only ever decline to cover an item
(a missing field never widens a match). `PENDING_PATH` names it once.
"""
from __future__ import annotations

import json
import os
import re
import socket
import stat
import time
import http.client
import threading
from datetime import datetime
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from .custodian_agent import InboxItem

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_KIND = re.compile(r"[a-z][a-z0-9_]{0,63}")
_ISO = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.\d{1,9})?(?:Z|[+-](\d\d):(\d\d))")
MAX_FIELD = 256

CREDENTIAL_FILE = "agent-inbox-read.key"    # in the environment's vault/ folder; THE one name (arann's tenantadd must use this one)
PENDING_PATH = "/service/inbox/pending"      # the console's agent route (mnem-cloud SA7)
MAX_BYTES = 1024 * 1024
MAX_ITEMS = 500
TIMEOUT_S = 30
_KEY_RE = re.compile(r"mnk_[A-Za-z0-9_-]{4,64}\.[A-Za-z0-9_-]{8,128}")
_MAX_KEY_FILE = 512


class InboxReadError(RuntimeError):
    """The Inbox could not be read cleanly. The message names what failed, never a key."""


def _check_url(url: Any) -> str:
    if not isinstance(url, str):
        raise InboxReadError("the tenant URL must be a string")
    try:
        u = urlsplit(url)
    except ValueError:
        raise InboxReadError("the tenant URL does not parse") from None
    try:
        port = u.port
    except ValueError:
        raise InboxReadError("the tenant URL has a port that is not a number from 1 to 65535") from None
    if port is not None and not 1 <= port <= 65535:
        raise InboxReadError("the tenant URL has a port that is not a number from 1 to 65535")
    if (u.scheme != "https" or not u.hostname or "@" in u.netloc or u.query or u.fragment
            or u.path not in ("", "/")):
        raise InboxReadError("the tenant URL must be plain https with no user, path, query or fragment")
    return url.rstrip("/")


def _check_key(key: Any) -> str:
    if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
        raise InboxReadError("the read credential is not key-shaped")
    return key


def read_credential(folder: str) -> str:
    """The key from `<folder>/vault/agent-inbox-read.key`: a plain 0600 file of ours with one link, in a 0700 vault, opened
    without following a link, one line, key-shaped. Any other state is refused."""
    vault = os.path.join(folder, "vault")
    try:
        vst = os.lstat(vault)
    except OSError:
        raise InboxReadError("vault/ is missing") from None
    if not stat.S_ISDIR(vst.st_mode) or vst.st_uid != os.geteuid() or stat.S_IMODE(vst.st_mode) != 0o700:
        raise InboxReadError("vault/ is not a plain 0700 folder of ours")
    path = os.path.join(vault, CREDENTIAL_FILE)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise InboxReadError(f"vault/{CREDENTIAL_FILE} is missing or a link") from None
    try:
        st = os.fstat(fd)
        if not (stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1
                and stat.S_IMODE(st.st_mode) == 0o600):
            raise InboxReadError(f"vault/{CREDENTIAL_FILE} is not a plain 0600 file of ours with one link")
        if st.st_size > _MAX_KEY_FILE:
            raise InboxReadError(f"vault/{CREDENTIAL_FILE} is too large")
        data = os.read(fd, _MAX_KEY_FILE + 1)
    finally:
        os.close(fd)
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise InboxReadError(f"vault/{CREDENTIAL_FILE} is not ASCII text") from None
    if text.endswith("\n"):
        text = text[:-1]
    return _check_key(text)


def default_fetch(url: str, headers: dict, timeout: float, max_bytes: int, *, _schemes: tuple = ("https",)) -> tuple:
    """(status, body). https only (`_schemes` is for tests), certificates verified, no redirects (a 3xx is returned as it is, its
    Location never followed), the body capped, and a TRUE total deadline: a timer closes the socket `timeout` seconds after the
    start, so a server that trickles the connection, the headers or the body one small piece at a time is cut off too. A cap or
    deadline hit is an error, never a truncated answer; an error status returns no body."""
    u = urlsplit(url)
    if u.scheme not in _schemes:
        raise InboxReadError("only https is read")
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = cls(u.hostname, u.port, timeout=timeout)
    expired = threading.Event()
    held: list = []                                          # the socket, kept here: `conn.sock` is cleared once a response says "close"

    def cut() -> None:
        expired.set()
        for sock in held:
            try:
                sock.shutdown(socket.SHUT_RDWR)            # wakes a read that is blocked in another thread (close alone does not)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
    timer = threading.Timer(timeout, cut)
    timer.daemon = True
    timer.start()
    try:
        conn.connect()
        held.append(conn.sock)
        if expired.is_set():
            raise InboxReadError("the Inbox read took too long")
        conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""), headers=headers)
        resp = conn.getresponse()
        if expired.is_set():                                # a cut connection can look like a short, finished answer
            raise InboxReadError("the Inbox read took too long")
        status = resp.status
        if status != 200:
            return status, b""
        chunks, total = [], 0
        while True:
            chunk = resp.read(min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise InboxReadError("the answer is too large")
            if expired.is_set():
                raise InboxReadError("the Inbox read took too long")
        if expired.is_set():
            raise InboxReadError("the Inbox read took too long")
        return status, b"".join(chunks)
    except InboxReadError:
        raise
    except (OSError, http.client.HTTPException, ValueError):
        raise InboxReadError("the Inbox read took too long" if expired.is_set() else "the Inbox could not be read") from None
    finally:
        timer.cancel()
        conn.close()


def _real_time(v: str) -> bool:
    """An ISO date and time in the gateway's forms ("...Z", "...+00:00", with or without up to 9 fractional digits), checked as a
    REAL calendar date and time with a real offset (a month 13 or an hour 24 is refused), and bounded."""
    m = _ISO.fullmatch(v) if len(v) <= 40 else None
    if m is None:
        return False
    y, mo, d, h, mi, sec = (int(m.group(i)) for i in range(1, 7))
    oh, om = m.group(7), m.group(8)
    if oh is not None and not (int(oh) <= 23 and int(om) <= 59):
        return False
    try:
        datetime(y, mo, d, h, mi, sec)
    except ValueError:
        return False
    return y >= 1


def _text(v: Any, what: str, *, required: bool) -> Optional[str]:
    if v is None or v == "":
        if required:
            raise InboxReadError(f"an Inbox record has no {what}")
        return None
    if (not isinstance(v, str) or len(v) > MAX_FIELD or not v.isprintable() or v != v.strip()):
        raise InboxReadError(f"an Inbox record has a {what} that is not plain bounded text")
    return v


def _card(r: Any) -> InboxItem:
    """One card from EXACTLY the allowlisted fields {id, kind, requester, target?, created}, each checked and bounded; anything
    else in the record (card text, params, a sealed body, any unknown field) is dropped, and `card_text` is "" and `params` None,
    so nothing a requester wrote can reach a matcher or the digest. An invalid card refuses the whole read (fail closed)."""
    if not isinstance(r, dict):
        raise InboxReadError("an Inbox record is not an object")
    rid, kind, created = r.get("id"), r.get("kind"), r.get("created")
    if not isinstance(rid, str) or not _UUID.fullmatch(rid):
        raise InboxReadError("an Inbox record has an id that is not a UUID")
    if not isinstance(kind, str) or not _KIND.fullmatch(kind):
        raise InboxReadError("an Inbox record has a kind of the wrong form")
    if not isinstance(created, str) or not _real_time(created):
        raise InboxReadError("an Inbox record has a created time of the wrong form")
    requester = _text(r.get("requester"), "requester", required=False) or ""
    target = _text(r.get("target"), "target", required=False)
    return InboxItem(id=rid, kind=kind, requester=requester, card_text="", created=created, target=target, params=None)


class TenantInboxSource:
    """`InboxSource.pending()` over the tenant's read route. Has no write method."""

    def __init__(self, tenant_url: str, key: str, *, fetch: Optional[Callable] = None, max_items: int = MAX_ITEMS):
        self.tenant_url = _check_url(tenant_url)
        self._key = _check_key(key)
        self._fetch = fetch or default_fetch
        self._max_items = max_items

    def __repr__(self) -> str:
        return f"TenantInboxSource({self.tenant_url!r})"

    def pending(self) -> list:
        try:
            status, body = self._fetch(self.tenant_url + PENDING_PATH,
                                       {"Authorization": "Bearer " + self._key, "Accept": "application/json"},
                                       TIMEOUT_S, MAX_BYTES)
        except InboxReadError:
            raise
        except Exception as e:                      # (the text of a transport error is never passed on: it may quote a header)
            raise InboxReadError(f"the Inbox could not be reached ({type(e).__name__})") from None
        if status != 200:
            raise InboxReadError(f"the Inbox answered status {status}, not 200")
        if not isinstance(body, (bytes, bytearray)) or len(body) > MAX_BYTES:
            raise InboxReadError("the Inbox answer is missing or too large")
        try:
            doc = json.loads(bytes(body).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError, MemoryError):
            raise InboxReadError("the Inbox answer is not JSON") from None
        if not isinstance(doc, dict) or set(doc) != {"pending"} or not isinstance(doc["pending"], list):
            raise InboxReadError("the Inbox answer is not the expected shape")
        if len(doc["pending"]) > self._max_items:
            raise InboxReadError("the Inbox holds more items than one run reads")
        items, seen = [], set()
        for r in doc["pending"]:
            it = _card(r)
            if it.id in seen:
                raise InboxReadError("the Inbox lists one id twice")
            seen.add(it.id)
            items.append(it)
        return items
