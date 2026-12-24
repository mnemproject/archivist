"""The concierge's chores, read and changed by the custodian (docs/concierge-chores-build-plan.md K3, K4).

`concierge_chores` (READ): which chores run, with which settings, and when, as the concierge itself answers it.
`set_concierge_chores` (WRITE): the custodian's own act, a PREVIEW and then a CONFIRM. Without `preview_digest` it reads
the record in force and answers what would change, writing nothing. With it, it sends exactly that to the concierge.

THE CONCIERGE WRITES, NOT THIS HAND. The record lives in the directory databook, the concierge is its one writer, and
it takes a change only with the chores bearer, which this hand holds and the concierge's own routine never does. So
there is no chain write here: the record is built by the one factory (`content.concierge_chores.build_chores`), here so
that a preview refuses what the concierge would refuse, and there because it is the wall.

NOTHING IS OVERWRITTEN UNSEEN. The preview digest covers the proposal AND the digest of the record it was made
against, and the concierge compares that same digest again as it writes (409 when it moved).

A PROPOSAL IS WHOLE. It names every chore the running concierge has, so nothing changes by being left out, and none it
does not have: an older concierge that has never heard of a chore is said to be older, not sent a record it refuses."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from ..registry import tool

READ_TOOL = "concierge_chores"
SET_TOOL = "set_concierge_chores"
TIMEOUT_S = 90.0                                    # a write anchors the directory book before it answers
MAX_ANSWER = 1 << 20
FIRST_TEMPLATE = "v1"                               # what a first record says; a later one keeps the record's own


@dataclass(frozen=True)
class ConciergeDoor:
    """Where the concierge is, and the chores bearer. The CALLER resolves the bearer and sets this on the context as
    `ctx.concierge` (the library resolves no secret); the bearer is never in its repr."""

    url: str
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        u = urlsplit(self.url)
        local = u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")
        if not (u.scheme == "https" or local) or not u.hostname or u.username or u.query or u.fragment:
            raise ValueError("the concierge is reached over https (or on this machine)")
        if len(self.token) < 32:
            raise ValueError("the chores bearer is at least 32 characters")


class _Refused(Exception):
    """The concierge, or a check here, said no; nothing was written."""


class _Failed(Exception):
    """No usable answer."""


def _live(door: ConciergeDoor, method: str, body: Optional[dict]) -> tuple:  # pragma: no cover — the live request
    import urllib.error  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    class NoRedirect(urllib.request.HTTPRedirectHandler):       # the bearer goes to the concierge and nowhere else
        def redirect_request(self, *a: Any, **k: Any) -> None:
            return None
    req = urllib.request.Request(
        door.url.rstrip("/") + "/chores", method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {door.token}", "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=TIMEOUT_S) as r:  # noqa: S310 — checked above
            return r.status, r.read(MAX_ANSWER)
    except urllib.error.HTTPError as e:
        return e.code, e.read(MAX_ANSWER)


def _ask(ctx: Any, method: str, body: Optional[dict] = None) -> dict:
    door = getattr(ctx, "concierge", None)
    if door is None:
        raise NotImplementedError(
            "this hand is not connected to a concierge: it needs MNEM_CONCIERGE_URL and the chores bearer "
            "(MNEM_CONCIERGE_CHORES_TOKEN), and the concierge the same bearer as CONCIERGE_CHORES_TOKEN")
    send: Callable = getattr(ctx, "concierge_request", None) or _live
    try:
        status, raw = send(door, method, body)
    except Exception as e:  # noqa: BLE001 — the class only: a message may quote the request
        raise _Failed(f"the concierge did not answer ({type(e).__name__})") from None
    try:
        got = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        got = None
    if status in (200, 201) and isinstance(got, dict):
        return got
    said = got.get("detail") or got.get("error") if isinstance(got, dict) else None
    said = said[:500] if isinstance(said, str) else ""
    if status in (409, 422):
        raise _Refused(said or f"the concierge refused the change ({status})")
    if status == 401:
        raise _Failed("the concierge did not accept the chores bearer: it has none yet, or a different one from this hand's")
    raise _Failed(f"the concierge answered {status}" + (f": {said}" if said else ""))


def _current(ctx: Any) -> dict:
    """`{digest, record, effective: {source, schedule, chores}, errors}` as the concierge answers it, or _Failed."""
    got = _ask(ctx, "GET")
    eff = got.get("effective")
    if not isinstance(got.get("digest"), str) or not isinstance(eff, dict) or not isinstance(eff.get("chores"), dict) \
            or not all(isinstance(r, dict) for r in eff["chores"].values()) or not isinstance(eff.get("schedule"), dict):
        raise _Failed("the concierge's answer about its chores is not one this hand can read")
    return got


def _view(eff: dict) -> dict:
    return {"source": eff.get("source"), "schedule": eff["schedule"],
            "chores": {cid: {"enabled": row.get("enabled") is True, "settings": row.get("settings") or {}}
                       for cid, row in eff["chores"].items()}}


@tool(READ_TOOL)
def concierge_chores(ctx: Any) -> dict:
    try:
        got = _current(ctx)
    except (_Refused, _Failed) as e:
        return {"tool": READ_TOOL, "status": "failed", "reason": str(e)}
    record = got.get("record") if isinstance(got.get("record"), dict) else {}
    return {"tool": READ_TOOL, "status": "done", "digest": got["digest"], **_view(got["effective"]),
            "last_change": {k: record[k] for k in ("updated_at", "updated_by", "reason") if k in record} or None,
            "errors": [str(e)[:500] for e in got.get("errors") or []]}


@tool(SET_TOOL)
def set_concierge_chores(ctx: Any, *, chores: Any, by: str, if_digest: str, reason: Optional[str] = None,
                         preview_digest: Optional[str] = None) -> dict:
    """`chores` is `[{id, enabled, settings?}]`, every chore the concierge has. `by` is the signed-in custodian (the
    console's session fills it, never the page). `if_digest` is the digest the page was showing. The schedule is not
    changed here: the one in force is written back as it is."""
    from content import concierge_chores as cc  # noqa: PLC0415 — like every tool: the runtime packages load lazily

    def answer(status: str, why: Optional[str] = None, **extra: Any) -> dict:
        return {"tool": SET_TOOL, "status": status, **({"reason": why} if why else {}), **extra}
    if not isinstance(by, str) or not by.strip():
        raise ValueError("by is the custodian who makes this change")
    try:
        got = _current(ctx)
        if if_digest != got["digest"]:
            raise _Refused("the concierge's chores changed since this page was opened; look at them again")
        eff, record = got["effective"], got.get("record") if isinstance(got.get("record"), dict) else {}
        named = [str(r.get("id")) if isinstance(r, dict) else "" for r in chores] if isinstance(chores, list) else []
        missing, unknown = (sorted(set(eff["chores"]) - set(named)), [n for n in named if n not in eff["chores"]])
        if unknown:
            raise _Refused(f"the running concierge has no chore named {unknown[0]!r}; it may be older than this page")
        if missing:
            raise _Refused(f"every chore is named, on or off; missing: {', '.join(missing)}")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        # a stored record the concierge does not obey gives nothing: this change is what replaces it
        template = str(record.get("template")) if eff.get("source") == "record" else FIRST_TEMPLATE
        try:
            built = cc.build_chores(template=template, timezone=eff["schedule"].get("timezone"),
                                    morning_hour=eff["schedule"].get("morning_hour"), chores=chores, updated_at=now,
                                    updated_by=by, approved_by=by, reason=reason)
        except ValueError as e:
            raise _Refused(str(e)[:500]) from None
        before = _view(eff)
        after = _view(cc.effective(built, default_timezone="UTC", default_morning_hour=0))
        after["chores"] = {cid: after["chores"][cid] for cid in before["chores"]}
        if before["source"] == "record" and before["chores"] == after["chores"]:
            return answer("already", digest=got["digest"])
        # everything the confirm writes but its instant, and the record it was made against
        want = "sha256:" + hashlib.sha256(json.dumps(
            [got["digest"], {k: v for k, v in built.items() if k != "updated_at"}],
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if preview_digest is None:
            return answer("preview", preview_digest=want, before=before, after=after)
        if preview_digest != want:
            raise _Refused("this is not the change that was previewed; preview it again")
        body = {"if_digest": got["digest"], **{k: built[k] for k in (
            "template", "schedule", "chores", "updated_at", "updated_by", "approved_by", "reason") if k in built}}
    except _Refused as e:
        return answer("refused", str(e))
    except _Failed as e:
        return answer("failed", f"{e}. Nothing was written")
    try:
        done = _ask(ctx, "POST", body)
    except _Refused as e:
        return answer("refused", str(e))
    except _Failed as e:
        return answer("unknown", f"{e}. The change may or may not have been written: look at the chores again")
    if done.get("digest") != cc.digest(built):
        return answer("unknown", "the concierge did not confirm the change that was sent: look at the chores again")
    return answer("done", digest=done["digest"], before=before, after=after)
