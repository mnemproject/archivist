"""`answer_ask`: the custodian's answer to a SIGNED address-kind ask (docs/directory.md, "Asking from outside").

Not a tool (no `@tool`, no request kind): the request loop's address-kind lane calls it after it has re-verified the
asker's signature. It runs the existing read-only `directory_address_kind` through the hand for the addresses the
asker may learn about, and keeps `kind` and `status` of each answer, plus the person's `slug` and the machine's
`nickname` for an active person or machine the asker is co-seated with, and nothing else.

NO SIGNER CAN ENUMERATE THE DIRECTORY. The asker learns about:
  * its own address, and
  * an address that holds a seat (actant or listener) on a channel on which the ASKER also holds a seat (a namespace
    it is in, a book it holds).
Every other address answers `{kind: "unknown", status: "unknown"}`, exactly as an address the directory does not know
does, so the answer says nothing about whether the address exists. The channels the custodian runs the archive with
(the directory book, the custodian's principal book, the request book, anything in `exclude_channels`) never widen
the set: every member of those is seated there, which would make everyone reachable.

THE ASKER must be ACTIVE now (`seat_keys.identity_refusal`: a person's address that is not pending, revoked or
rotated, an active machine address, an active agent). Anything else is a refusal with a fixed reason code, and the
directory is never consulted for the asked addresses.

A directory or chain that cannot be read is `unavailable` for the whole ask, never an `unknown` answer: the caller
must read that as "cannot tell"."""
from __future__ import annotations

from typing import Any, Iterable, Optional

from .tools.seat_keys import _holds, _open_directory, identity_refusal

KINDS = ("person", "machine", "agent", "department_machine", "unknown", "conflict")
STATUSES = ("active", "pending", "revoked", "rotated", "retired", "conflict", "unknown")
UNKNOWN = {"kind": "unknown", "status": "unknown"}


def _key(address: Any) -> str:
    """One spelling for comparing addresses (ss58 under any prefix, or 0x hex), else the string itself."""
    try:
        from content.directory_machine import address_key  # noqa: PLC0415
        return str(address_key(address))
    except Exception:  # noqa: BLE001
        return str(address)


def excluded_channels(deployment: dict, extra: Iterable[Any] = ()) -> set:
    """The channels that never widen an asker's reach: the directory book, the custodian's principal book and request
    book, and `extra`."""
    out: set = set()
    for value in [(deployment.get("directory_databook") or {}).get("channel"),
                  deployment.get("custodian_principal_channel"), deployment.get("custodian_request_channel"),
                  *extra]:
        try:
            if value not in (None, "", 0):
                out.add(int(value))
        except (TypeError, ValueError):
            continue
    return out


def reachable(mb: Any, asker: str, *, exclude: Iterable[int] = ()) -> set:
    """The address keys the asker may learn about: itself and every actant or listener of every channel (outside
    `exclude`) on which it holds a seat. Reads every channel's seats once. Raises on a chain read that failed."""
    skip = {int(c) for c in exclude}
    members: dict = {}
    for cid in range(1, int(mb.total_channels() or 0) + 1):
        if cid in skip:
            continue
        seated = [str(a) for a in (mb.channel_actants(cid) or [])] + [str(a) for a in (mb.channel_listeners(cid) or [])]
        if seated:
            members[cid] = seated
    mine = {cid for cid, seated in members.items() if _holds(seated, asker)}
    keys = {_key(asker)}
    for cid in mine:
        keys.update(_key(a) for a in members[cid])
    return keys


def _key_spelling(address: Any) -> str:
    from .tools.directory_address_kind import canonical  # noqa: PLC0415
    return canonical(address) or str(address)


def _labels(people: Any, address: str) -> dict:
    """`{slug?, nickname?}` of an address the asker is CO-SEATED with (the caller has already limited itself to the
    reachable set): the person's `slug` from the sealed identity document and the machine's nickname, which is the
    address row's `device` label (docs/actants-and-invites-design.md §3, §6). Each is left out when the directory has
    none (the slug arrives with PR B), when it fails the lane's shape checks, or when it cannot be read: a label is a
    convenience, never a reason to refuse the ask. Never a full name, an email or any other field."""
    from content.addresskindpackets import clean_nickname, clean_slug  # noqa: PLC0415
    try:
        row = people.resolve(_key_spelling(address))
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(row, dict):
        return {}
    ident = row.get("identity") if isinstance(row.get("identity"), dict) else {}
    out = {}
    slug, nick = clean_slug(ident.get("slug")), clean_nickname(row.get("device"))
    if slug:
        out["slug"] = slug
    if nick:
        out["nickname"] = nick
    return out


def answer_ask(ctx: Any, *, deployment: dict, asker: str, addresses: list, exclude_channels: Iterable[Any] = ()) -> dict:
    """`{outcome: "answered", results: {address: {kind, status[, slug, nickname]}}}` or `{outcome: "refused", code}` with `code` one of
    `not_active` (the asker is not an active identity here) or `unavailable` (the directory or chain could not be
    read, or the address does not belong to a readable deployment)."""
    from .registry import dispatch  # noqa: PLC0415
    from .tools.directory_address_kind import canonical  # noqa: PLC0415
    asker = canonical(asker) or asker          # the directory files an identity under one (prefix-42) spelling
    try:
        people, records = _open_directory(ctx, deployment, asker)
        why, _kind = identity_refusal(people, records, asker)
    except Exception:  # noqa: BLE001 — never a traceback, never a message that could carry a value
        return {"outcome": "refused", "code": "unavailable"}
    if why:
        return {"outcome": "refused", "code": "not_active"}
    try:
        stack = getattr(ctx.stack, "raw", ctx.stack)
        stack = stack() if callable(stack) else stack
        reach = reachable(stack.mnembook, asker, exclude=excluded_channels(deployment, exclude_channels))
    except Exception:  # noqa: BLE001
        return {"outcome": "refused", "code": "unavailable"}
    wanted = list(dict.fromkeys(addresses))
    allowed = [a for a in wanted if _key(a) in reach]
    results: dict = {a: dict(UNKNOWN) for a in wanted}
    if allowed:
        try:
            out = dispatch("directory_address_kind", ctx, {"deployment": deployment, "addresses": allowed})
        except Exception:  # noqa: BLE001
            return {"outcome": "refused", "code": "unavailable"}
        if not isinstance(out, dict) or out.get("status") != "done" or not isinstance(out.get("answers"), dict):
            return {"outcome": "refused", "code": "unavailable"}
        for address, answer in out["answers"].items():
            if address not in results or not isinstance(answer, dict):
                continue
            kind, status = answer.get("kind"), answer.get("status")
            if kind in KINDS and status in STATUSES:       # kind and status, then the two labels: nothing else
                results[address] = {"kind": kind, "status": status}
                if kind in ("person", "machine") and status == "active":
                    results[address].update(_labels(people, address))
    return {"outcome": "answered", "results": results}
