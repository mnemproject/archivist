"""Building the portal for a deployment or a laptop.

- `online_app(...)`: the hosted portal. Codes and sessions in the shared Datastore stores (several Cloud Run
  instances), every secret passed in (R12 wires them from Secret Manager), the directory and the mailer given by the
  caller (R2 and R6 provide the concierge-backed ones). Online, the directory is the concierge's hands: pass
  `hands_url` and `residents_token` (the portal's own bearer) and `HandsDirectory` asks them on every request.
- `local_app()`: `RESIDENTS_ARCHIVE=mummai uvicorn residents.serve:local_app --factory --host 127.0.0.1 --port 8390`
  — the resident is whoever the person's reading room acts as (read from the room on every request), loopback and
  local Host only, no email.
"""
from __future__ import annotations

import os
from typing import Optional

from .app import ROOM, Config, create_app, unguarded_routes
from .directory import Directory, HandsDirectory, RoomDirectory
from .jobs import HandsJobs
from .login import DatastoreCodeStore, Login
from .logo import HandsLogo
from .mailer import Mailer
from .pow import Pow, derive_key
from .sessions import DatastoreSessionStore, Sessions


def online_app(*, tenant: str, origin: str, project: str, pepper: bytes, session_secret: bytes,
               key_secret: bytes, mailer: Mailer, directory: Optional[Directory] = None, hands_url: str = "",
               residents_token: str = "", proxy_hops: int = 1, jobs: Optional[HandsJobs] = None, logo=None):
    """`jobs`: the resident's job pages through the hands (R5b) — built from `hands_url` and the bearer when those
    are given; otherwise the caller's (or none: the job pages answer 404). `logo`: the place's logo (R5c) — read
    from the hands (`HandsLogo`, cached by CID) the same way; otherwise the caller's (or none: the wordmark)."""
    if directory is None:
        if not hands_url or not residents_token:
            raise ValueError("the online portal needs a directory: the hands' URL and the residents bearer")
        directory = HandsDirectory(hands_url, residents_token)
        jobs = jobs or HandsJobs(hands_url, residents_token)
        logo = logo or HandsLogo(hands_url, residents_token)
    elif hands_url or residents_token:
        raise ValueError("pass a directory OR the hands' URL and bearer, not both")
    for name, v in (("pepper", pepper), ("session_secret", session_secret), ("key_secret", key_secret)):
        if not v or len(v) < 32:
            raise ValueError(f"{name} must be at least 32 bytes")
    if len({pepper, session_secret, key_secret}) != 3:
        raise ValueError("the pepper, the session secret and the key secret must be three different secrets")
    codes = DatastoreCodeStore.for_project(project, key_secret)
    codes.probe()                                    # refuse to boot on a store it cannot write
    login = Login(codes, mailer, directory.resolve, pepper=pepper, tenant=tenant)
    sessions = Sessions(DatastoreSessionStore.for_project(project), session_secret)
    pow = online_pow(session_secret, codes)
    return _checked(create_app(Config(tenant=tenant, origin=origin, proxy_hops=proxy_hops),
                               login=login, sessions=sessions, directory=directory, pow=pow, jobs=jobs,
                               logo=logo))


def online_pow(session_secret: bytes, codes) -> Pow:
    """The sign-in proof of work (R1c). Its key is DERIVED from the session secret (no new secret to create), and a
    solved challenge is spent through the code store's windowed counter: a Datastore transaction, so it is single-use
    across every instance. The window (an hour) outlives the challenge (ten minutes)."""
    import time

    def mark_used(challenge: str) -> bool:
        return codes.note_issue(f"pow:{challenge}", time.time()) == 1

    return Pow(derive_key(session_secret), mark_used=mark_used)


def _checked(app):
    bad = unguarded_routes(app)
    if bad:
        raise RuntimeError(f"routes outside the session guard: {bad}")
    return app


def local_app():
    """Against the person's own reading room: the resident is whoever the room acts as on RESIDENTS_ARCHIVE."""
    port = os.environ.get("RESIDENTS_PORT", "8390")
    archive = os.environ.get("RESIDENTS_ARCHIVE", "").strip()
    if not archive:
        raise RuntimeError("set RESIDENTS_ARCHIVE to the archive the reading room has joined (e.g. mummai)")
    room = os.environ.get("RESIDENTS_ROOM_URL", "http://127.0.0.1:8377")
    rights = frozenset(r for r in os.environ.get("RESIDENTS_LOCAL_RIGHTS", "").split(",") if r)
    directory = RoomDirectory(room, archive, rights)
    tenant = os.environ.get("RESIDENTS_TENANT", "this machine")
    return _checked(create_app(Config(tenant=tenant, origin=f"http://127.0.0.1:{port}", mode="local",
                                      local_resident=ROOM), login=None, sessions=None, directory=directory))
