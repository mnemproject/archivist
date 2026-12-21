"""`answer_ask`: the custodian's answer to a SIGNED machine-requests ask (docs/design/admit-this-address.md §3).

Not a tool (no `@tool`, no request kind, nothing written to the chain or the request book): the autoapprover's
machine-requests lane calls it after it has re-verified the asker's signature. It answers one question for the
asker's OWN person: which machine invites of mine have a machine waiting at the door, and where does each stand?

  * THE ASKER must be an ACTIVE address of an ACTIVE person, on a machine that reads as an INTERACTIVE workstation
    (`machine_seat.is_interactive_address`, the test the invite ask and the admission use). Anything else is a refusal
    with a fixed code (`not_active`, `not_interactive`, `unavailable`) and the invites are never read.
  * THE ANSWER holds only invites whose `machine_of` is the asker's person. There is no parameter naming another
    person or invite, so there is nothing to enumerate.
  * ROW FIELDS are the closed set of §3.3, filled from the custodian's own records (invite, directory, the intake's
    row for the deposit). `nickname` and `machine_fingerprint` are the depositor's own claims (hints); the nickname
    passes `clean_nickname` and is dropped if it does not.
  * A directory, invite book or chain that cannot be read is `unavailable` for the whole ask, never an empty list:
    the caller must read that as "cannot tell".

`deposits` is what the intake's `GET /pending/<deployment>` says, one dict per deposit:
`{uuid, address, nickname?, deposited_at, invite_id, machine?, machine_is_hint?, deposits?, first_use?}` (the lane
builds it from the pending packets and the intake's `invites` map)."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional

from .tools.seat_keys import _open_directory, identity_refusal_coded

MAX_ROWS = 20
CLOSED_WINDOW = timedelta(hours=24)
STATES = ("no_deposit", "waiting", "held", "admitted", "seated", "declined", "expired", "revoked")
ROW_KEYS = ("invite_id", "origin", "deposit_uuid", "address", "address_short", "nickname", "machine_fingerprint",
            "machine_is_hint", "machine_kind_asked", "namespaces", "deposited_at", "invite_expires_at",
            "deposits_on_invite", "first_use", "state", "hold_until", "admitted")
_NICK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")


def _utc(value: Any) -> Optional[datetime]:
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _verifier() -> Any:
    from content.reqauth import sr25519_verifier  # noqa: PLC0415
    return sr25519_verifier()


def _recent(doc: dict, now: datetime) -> bool:
    """A closed invite (used, revoked, expired) is listed for 24 hours after it closed."""
    when = doc.get("used_at") if doc.get("state") == "used" else doc.get("revoked_at") if (
        doc.get("state") == "revoked") else doc.get("expires_at")
    at = _utc(when)
    return at is not None and now - CLOSED_WINDOW <= at <= now + timedelta(minutes=5)


def _namespaces(doc: dict) -> list:
    out = []
    for n in ((doc.get("grants") or {}).get("namespaces") or ()):
        if isinstance(n, dict) and isinstance(n.get("path"), str):
            out.append(n["path"])
    return out


def _same(a: Any, b: Any) -> bool:
    from content import directory_machine as dm  # noqa: PLC0415
    return dm.same_address(a, b)


def _admitted(doc: dict, address: str, *, identity: Optional[dict], records: list,
              verify: Callable[[str, bytes, str], bool]) -> Optional[dict]:
    """The `admitted` object when the invite's stored confirmation names `address` AND still checks out in full (its
    confirmer is still an active interactive address of the person; the signature verifies), else None."""
    from content.machine_confirm import confirmation_refusal  # noqa: PLC0415

    conf = doc.get("confirmation")
    if not isinstance(conf, dict) or not _same(conf.get("address"), address):
        return None
    if confirmation_refusal(conf, invite=doc, joiner=address, identity=identity, records=records, verify=verify):
        return None
    return {"address": conf["address"], "by": conf["confirmer"]}      # the stored confirmation has no time: none is made up


def safe_nickname(value: Any) -> Optional[str]:
    """The depositor's own label, kept only when it is one plain token (letters, digits, `.`, `_`, `-`; no spaces): the
    nickname rule allows spaces, which would let a link-holder put a sentence in front of the person. The room must still
    show it only as "calls itself ...", never as a fact."""
    from content.addresskindpackets import clean_nickname  # noqa: PLC0415
    nick = clean_nickname(value)
    return nick if nick is not None and _NICK.fullmatch(nick) else None


def _row(doc: dict, now_s: str, now: datetime, state: str, dep: Optional[dict], *, n_deposits: int,
         admitted: Optional[dict] = None, address: Optional[str] = None) -> dict:
    from content import machine_invite as mi  # noqa: PLC0415

    dep = dep or {}
    address = address if address is not None else dep.get("address")
    fp = dep.get("machine")
    row = {
        "invite_id": doc["invite_id"],
        "origin": "self" if doc.get("request_uuid") else "console",
        "deposit_uuid": dep.get("uuid"),
        "address": address,
        "address_short": mi.short(address) if address else None,
        "nickname": safe_nickname(dep.get("nickname")),
        "machine_fingerprint": fp if isinstance(fp, str) else None,
        "machine_is_hint": True,
        "machine_kind_asked": doc.get("machine_kind", "unclassified"),
        "namespaces": _namespaces(doc),
        "deposited_at": dep.get("deposited_at"),
        "invite_expires_at": doc.get("expires_at"),
        "deposits_on_invite": n_deposits,
        "first_use": dep.get("first_use") if isinstance(dep.get("first_use"), bool) else None,
        "state": state,
        "hold_until": None,
        "admitted": admitted,
    }
    hold = _utc(doc.get("cool_off_until"))
    if state == "held" and hold is not None:
        row["hold_until"] = doc["cool_off_until"]
    return row


def build_rows(invites: Iterable[dict], deposits: Iterable[dict], *, handle: str, identity: Optional[dict],
               records: list, now: str, verify: Callable[[str, bytes, str], bool]) -> tuple:
    """`(rows, truncated)`: PURE over what was read. One row per deposit of each of the person's machine invites that
    is open or closed in the last 24 hours; an open invite nobody used is one `no_deposit` row. Newest first, at
    most `MAX_ROWS`."""
    from content import invites as iv  # noqa: PLC0415
    from content.machinerequestpackets import told_deposits  # noqa: PLC0415

    at = _utc(now)
    if at is None:
        raise ValueError("now must be YYYY-MM-DDTHH:MM:SSZ")
    by_invite: dict = {}
    for d in deposits or ():
        if isinstance(d, dict) and d.get("invite_id"):
            by_invite.setdefault(d["invite_id"], []).append(d)
    rows: list = []
    told_uuids: list = []
    for doc in invites:
        if not (isinstance(doc, dict) and iv.invite_kind(doc) == "machine" and doc.get("machine_of") == handle):
            continue
        status = iv.status_of(doc, now)
        if status != "open" and not _recent(doc, at):
            continue
        mine = sorted(by_invite.get(doc["invite_id"], ()), key=lambda d: str(d.get("deposited_at")))
        if status == "open":
            told_uuids.extend(d.get("uuid") for d in told_deposits(mine)[0])
        n = max(len(mine), *(d["deposits"] for d in mine if isinstance(d.get("deposits"), int)), 0) if mine else 0
        if status == "open":
            if not mine:
                rows.append(_row(doc, now, at, "no_deposit", None, n_deposits=0))
            for d in mine:
                adm = _admitted(doc, d.get("address"), identity=identity, records=records, verify=verify)
                hold = _utc(doc.get("cool_off_until"))
                state = "admitted" if adm else ("held" if hold is not None and hold > at else "waiting")
                rows.append(_row(doc, now, at, state, d, n_deposits=n, admitted=adm))
        elif status == "used":
            used_by = doc.get("address")
            seated = [d for d in mine if _same(d.get("address"), used_by)]
            if seated:
                rows.extend(_row(doc, now, at, "seated", d, n_deposits=n) for d in seated)
            elif used_by:
                rows.append(_row(doc, now, at, "seated", None, n_deposits=n, address=used_by))
            rows.extend(_row(doc, now, at, "declined", d, n_deposits=n) for d in mine if d not in seated)
        else:                                          # revoked | expired
            if not mine:
                rows.append(_row(doc, now, at, status, None, n_deposits=0))
            rows.extend(_row(doc, now, at, status, d, n_deposits=n) for d in mine)
    # What VA3 TOLD the person about is kept FIRST (the room refreshes the row of a notice from this list before it shows
    # a sheet, and must find it), then the rest fill newest first up to MAX_ROWS.
    told = {u for u in told_uuids if u}
    newest = lambda r: (str(r["deposited_at"] or ""), r["invite_id"])  # noqa: E731
    kept = sorted((r for r in rows if r["deposit_uuid"] in told), key=newest, reverse=True)
    rest = sorted((r for r in rows if r["deposit_uuid"] not in told), key=newest, reverse=True)
    out = (kept + rest)[:MAX_ROWS] if len(kept) < MAX_ROWS else kept[:MAX_ROWS]
    out.sort(key=newest, reverse=True)
    return out, len(rows) > MAX_ROWS


def _of_this_archive(doc: Any, deployment: dict) -> bool:
    """An invite minted for ANOTHER archive (its own `deployment` or `genesis` differs from this one's) is never listed,
    whatever book it sits in. A record that names neither is not excluded here: the invite kind and the person already
    bind it."""
    if not isinstance(doc, dict):
        return False
    name, genesis = deployment.get("deployment_name"), str(deployment.get("genesis") or "").lower()
    if name and doc.get("deployment") not in (None, name):
        return False
    if genesis and doc.get("genesis") not in (None, "") and str(doc["genesis"]).lower() != genesis:
        return False
    return True


def read_invites(ctx: Any, deployment: dict, cache: Optional[dict] = None) -> list:
    """Every readable invite in the directory book, read from a book LOADED first (`_open_loaded`: a fresh Databook
    answers from an empty memory)."""
    from .tools.machine_invites import _directory, all_invites  # noqa: PLC0415

    if cache is not None and "invites" in cache:
        return cache["invites"]
    db, _root = _directory(ctx.stack, deployment)
    out = all_invites(db)
    if cache is not None:
        cache["invites"] = out
    return out


def _directory_db(ctx: Any, deployment: dict, cache: Optional[dict]) -> Any:
    """The directory book, LOADED, opened once per `cache` (one drain), else per call."""
    from .tools.machines import directory_book  # noqa: PLC0415
    if cache is not None and "db" in cache:
        return cache["db"]
    raw = getattr(ctx.stack, "raw", ctx.stack)
    raw = raw() if callable(raw) else raw
    db = directory_book(raw, deployment)
    if cache is not None:
        cache["db"] = db
    return db


def answer_ask(ctx: Any, *, deployment: dict, asker: str, deposits: list, now: str,
               verify: Optional[Callable[[str, bytes, str], bool]] = None, cache: Optional[dict] = None) -> dict:
    """`{outcome: "answered", person: {handle}, requests: [row...], truncated}` or `{outcome: "refused", code}` with
    `code` one of `not_active`, `not_interactive`, `unavailable`. `cache`: a dict the caller keeps for ONE drain, so the
    directory book is opened and the invites read once for many asks, not once per ask (a flood of junk asks from fresh
    keys would otherwise cost a book load each, under the cycle lock)."""
    from content import machine_seat  # noqa: PLC0415

    try:
        people, records = _open_directory(ctx, deployment, asker, _directory_db(ctx, deployment, cache))
        why, _kind, _code = identity_refusal_coded(people, records, asker)
        row = people.resolve(asker) if not why else None
    except Exception:  # noqa: BLE001 — never a traceback, never a message that could carry a value
        return {"outcome": "refused", "code": "unavailable"}
    if why or not isinstance(row, dict) or not row.get("handle"):
        return {"outcome": "refused", "code": "not_active"}
    if not machine_seat.is_interactive_address(records, asker):
        return {"outcome": "refused", "code": "not_interactive"}
    handle, identity = row["handle"], row.get("identity")
    try:
        # the confirmer of an admission may be another machine of the person: read the records for every address
        addresses = [a["address"] for a in (identity or {}).get("addresses") or () if isinstance(a, dict)
                     and isinstance(a.get("address"), str)]
        from content import directory_machine as dm  # noqa: PLC0415
        records = list(dm.directory_records(_directory_db(ctx, deployment, cache), addresses=addresses or [asker]))
        rows, truncated = build_rows([d for d in read_invites(ctx, deployment, cache) if _of_this_archive(d, deployment)],
                                     deposits, handle=handle, identity=identity,
                                     records=records, now=now, verify=verify or _verifier())
    except Exception:  # noqa: BLE001
        return {"outcome": "refused", "code": "unavailable"}
    return {"outcome": "answered", "person": {"handle": handle}, "requests": rows, "truncated": truncated}


def asker_sealer(ctx: Any, *, verify: Callable[[str, bytes, str], bool]) -> Callable[[str, str, bytes], Optional[str]]:
    """`seal(asker, uuid, payload) -> hex | None`: `payload` sealed to the asker's VERIFIED principal record, read from
    the asker's own principal book (the same gate every correspondence delivery uses: the principal verifies, the
    asker is one of its co-signed addresses, it carries an `enc_key`). v2 (X25519 + ML-KEM-1024) to its PQ-seed hybrid
    key, and NEVER v1 when it carries a PQ-seed entry (build plan N3b, `content.recipient_seal`); else the tier rule.
    None when any step fails (never sealed to an unverified key, never in clear, never v1 to a PQ-native asker). The
    context binds the seal to the ask's uuid. The envelope is self-describing (a v2 blob starts with the hybrid
    magic): the Reading Room opens it with `keywrap.unwrap_key_any`, so the closed answer shape is unchanged."""
    from bootstrap.correspondence_delivery import _open_principal_book  # noqa: PLC0415
    from content.keydelivery import deliverable_enc_key  # noqa: PLC0415
    from content.recipient_seal import seal_to  # noqa: PLC0415

    from content.machinerequestpackets import seal_context  # noqa: PLC0415
    from .tools import invites as inv  # noqa: PLC0415

    def seal(asker: str, uuid: str, payload: bytes) -> Optional[str]:
        try:
            _book, principal = _open_principal_book(inv._raw(ctx.stack), asker)
            enc_key = deliverable_enc_key(principal, asker, verify=verify) if principal else None
            if not enc_key:
                return None
            sealed, _scheme = seal_to(payload, principal, context=seal_context(uuid),
                                      what=f"the machine-requests answer {uuid}")
            return sealed.hex()
        except Exception:  # noqa: BLE001 — undelivered, never a traceback carrying the rows
            return None
    return seal


__all__ = ["answer_ask", "asker_sealer", "build_rows", "read_invites", "MAX_ROWS", "ROW_KEYS", "STATES"]
