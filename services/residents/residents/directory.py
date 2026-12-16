"""Who may sign in, and what each resident may do — read on EVERY request (docs/residents-build-plan.md §1.8).

R1 defines the seam and a static implementation (tests, local mode). R2 backs it with the concierge's directory and
the custodian-governed `residents_settings` record. Nothing here is cached: the app asks on each request, so a retired
resident or a removed right stops at the next click.
"""
from __future__ import annotations

import re
from typing import Optional, Protocol

#: The rights a resident can hold (plan §1.7). `resident` is implied by being active.
RIGHTS = frozenset({"may_assign", "may_review", "may_invite", "accounts", "admin"})


#: The hands' ONE answer for "not an active resident" (concierge `/residents/lookup` and `/residents/rights`). Only
#: a 404 carrying exactly this body is "nobody"; any other 404 (a missing route, a wrong prefix, an empty body) is a
#: broken path to the hands, and is unavailable.
NOT_ACTIVE_BODY = {"detail": "not an active resident"}

#: The address shape the hands accept — the SAME rule as `content.residents_settings.check_email` (a test holds the
#: two together). A malformed address is nobody: the portal does not ask the hands about it.
_EMAIL = re.compile(r"[^@\s<>,;\"'()\[\]\\]+@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")


def email_shape(v) -> Optional[str]:
    """`v` lower-cased if it is one well-formed address (`content.residents_settings.check_email`'s rule), else
    None."""
    if not isinstance(v, str):
        return None
    s = v.strip().lower()
    if not _EMAIL.fullmatch(s) or s.count("@") != 1 or len(s) > 254:
        return None
    return s


class DirectoryUnavailable(Exception):
    """The directory could not answer NOW (the hands are unreachable, refused the bearer, or answered nonsense). Not
    "nobody": the portal answers 503 for this request and keeps every session; the person tries again."""


class Directory(Protocol):
    def resolve(self, email: str) -> Optional[str]:
        """The ACTIVE resident this confirmed email belongs to, or None. May raise DirectoryUnavailable."""

    def rights(self, resident_id: str) -> Optional[frozenset]:
        """The resident's current rights, or None when the resident is not active (unknown, pending, retired). May
        raise DirectoryUnavailable — which is never "not active"."""


class StaticDirectory:
    """`{resident_id: {"email": ..., "rights": [...], "active": bool}}` — tests and local mode."""

    def __init__(self, residents: dict) -> None:
        for rid, r in residents.items():
            bad = set(r.get("rights") or ()) - RIGHTS
            if bad:
                raise ValueError(f"{rid}: unknown rights {sorted(bad)}")
        self.residents = residents

    def resolve(self, email: str) -> Optional[str]:
        e = (email or "").strip().lower()
        for rid, r in self.residents.items():
            if e and r.get("active", True) and (r.get("email") or "").strip().lower() == e:
                return rid
        return None

    def rights(self, resident_id: str) -> Optional[frozenset]:
        r = self.residents.get(resident_id)
        if not r or not r.get("active", True):
            return None
        return frozenset(r.get("rights") or ())


class HandsDirectory:
    """Online mode: the concierge's hands answer, through their residents routes and the portal's OWN bearer (never
    the hands' general one): `POST /residents/lookup {"email"}` (who an email is; the address in a body, never a URL) and `GET /residents/rights?id=` (what an
    active resident may do). Asked on EVERY call — no cache — so a retired resident or a revoked right stops at the
    next request. A malformed address is nobody WITHOUT asking (the hands' own rule, `email_shape`), and a 400 from
    the lookup is nobody too (the hands found it malformed). Fails CLOSED without failing EVERYONE: only the hands' own 404 (body exactly
    `{"detail": "not an active resident"}`) is nobody (None); any other 404, a network error, any other status (a 401 after a rotated bearer, a 5xx during a deploy) or a malformed
    or mismatched 200 raises DirectoryUnavailable (a 3xx too: redirects are never followed, `_http`) — the portal
    refuses that one request with a 503 and keeps the
    session (an outage must not sign everyone out).

    `get(url, headers) -> (status, json body or None)` is the transport seam (tests pass a fake hands); the default
    is the standard library's urllib, so the portal needs no HTTP client dependency."""

    def __init__(self, hands_url: str, token: str, *, get=None, post=None, timeout: float = 5.0) -> None:
        if not hands_url.startswith(("https://", "http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
            raise ValueError("the hands are reached over https (or on this machine)")
        if not token or len(token) < 32:
            raise ValueError("the residents bearer must be at least 32 characters")
        self.hands_url, self._token, self._timeout = hands_url.rstrip("/"), token, timeout
        self._get = get or self._urllib_get
        # the LOOKUP posts its address in a JSON body: an email in a query string lands in every request log
        # between here and the hands (Cloud Run's included)
        self._post = post or self._urllib_post

    def _urllib_get(self, url: str, headers: dict) -> tuple:
        return self._urllib(url, headers, None)

    def _urllib_post(self, url: str, headers: dict, body: dict) -> tuple:
        return self._urllib(url, headers, body)

    def _urllib(self, url: str, headers: dict, body: Optional[dict]) -> tuple:
        import json
        import urllib.error
        import urllib.request
        from ._http import opener
        data = None if body is None else json.dumps(body).encode("utf-8")
        if data is not None:
            headers = {**headers, "Content-Type": "application/json"}
        req = urllib.request.Request(url, data=data, headers=headers, method="GET" if data is None else "POST")
        try:                                         # redirects refused: the bearer goes to the hands and nowhere else
            with opener().open(req, timeout=self._timeout) as resp:     # noqa: S310 — url checked above
                return resp.status, json.loads(resp.read(65536) or b"null")
        except urllib.error.HTTPError as e:
            try:                                     # the body says WHICH 404 this is (bounded)
                return e.code, json.loads(e.read(4096) or b"null")
            except Exception:  # noqa: BLE001 — unreadable: not the hands' answer
                return e.code, None

    def _ask(self, path: str, *, bad_request_is_nobody: bool = False, body: Optional[dict] = None,
             **params) -> Optional[dict]:
        """The 200 body (a JSON object), None on the hands' not-active 404 (and, for a lookup, on a 400: the hands
        found the address malformed, which is nobody), DirectoryUnavailable on anything else. With `body`, a POST
        carrying it as JSON; otherwise a GET with `params` in the query."""
        from urllib.parse import urlencode
        h = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        try:
            if body is not None:
                status, body = self._post(f"{self.hands_url}{path}", h, body)
            else:
                status, body = self._get(f"{self.hands_url}{path}?{urlencode(params)}", h)
        except Exception as e:  # noqa: BLE001 — no answer is not "nobody"
            raise DirectoryUnavailable(f"the hands did not answer ({type(e).__name__})") from None
        if status == 404 and body == NOT_ACTIVE_BODY:
            return None
        if status == 400 and bad_request_is_nobody:
            return None
        if status != 200 or not isinstance(body, dict):
            raise DirectoryUnavailable(f"the hands answered {status}")
        return body

    def resolve(self, email: str) -> Optional[str]:
        e = email_shape(email)
        if e is None:                                # malformed: nobody, and the hands are not asked
            return None
        got = self._ask("/residents/lookup", bad_request_is_nobody=True, body={"email": e})
        if got is None:
            return None
        rid = got.get("resident_id")
        if not isinstance(rid, str) or not rid or got.get("status") != "active":
            raise DirectoryUnavailable("the hands' lookup answer is malformed")
        return rid

    def rights(self, resident_id: str) -> Optional[frozenset]:
        if not resident_id:
            return None
        got = self._ask("/residents/rights", id=resident_id)
        if got is None:
            return None
        if got.get("id") != resident_id or not isinstance(got.get("rights"), list):
            raise DirectoryUnavailable("the hands' rights answer is malformed or about someone else")
        return frozenset(r for r in got["rights"] if r in RIGHTS)


class RoomDirectory:
    """Local mode, against the person's own reading room: the one resident is the room's ACTIVE identity, read from
    the running room on every request (`GET /api/archives/<archive>/identities` → `active`). Switch identity in the
    room and the portal follows; no room, or another identity active, and the portal serves nobody."""

    def __init__(self, room_url: str, archive: str, rights: frozenset = frozenset(), *, get=None) -> None:
        bad = set(rights) - RIGHTS
        if bad:
            raise ValueError(f"unknown rights {sorted(bad)}")
        if not room_url.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
            raise ValueError("the reading room is reached on this machine only")
        self.room_url, self.archive, self._rights = room_url.rstrip("/"), archive, frozenset(rights)
        self._get = get

    def active(self) -> Optional[str]:
        return self._read()

    def current(self) -> tuple:
        """(the active identity, its rights) from ONE read of the room — what the portal asks once per request."""
        who = self._read()
        return (who, self._rights) if who else (None, None)

    def _read(self) -> Optional[str]:
        get = self._get
        if get is None:
            import httpx
            get = lambda url: httpx.get(url, timeout=5).json()     # noqa: E731
        try:
            return (get(f"{self.room_url}/api/archives/{self.archive}/identities") or {}).get("active") or None
        except Exception:  # noqa: BLE001 — no room, no resident
            return None

    def resolve(self, email: str) -> Optional[str]:
        return None                                   # no email sign-in locally

    def rights(self, resident_id: str) -> Optional[frozenset]:
        return self._rights if resident_id and resident_id == self.active() else None
