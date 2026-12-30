"""The machine invites' limits: the expiry, the caps (Q5), the direct-seat rule, the cool-off and the notices
(docs/actants-and-invites-design.md §5, §7.1, §7.3, §7.5, §11 Q5; §10 row C).

A person may ask, from one of their own machines, for an invite for ONE MORE MACHINE of their own person
(`invite_machine`, an interactive one, seat actant; `invite_actant`, a headless `cloud_vm` or `cloud_run`, seat
listener). The custodian's toolbox fulfils it (`custodian_toolbox.tools.machine_invites`) and reads everything this
module decides from the chain and the directory at the moment it acts. This module is the PURE half:

* **Expiry.** A self-invite (either kind) lasts 24 hours by default and **72 hours at most**; an Add-person or a
  recovery invite (`attach_handle`) 72 hours by default and **7 days at most**; never under 5 minutes (the intake's
  own minimum). Beyond the maximum is refused, never clamped: the asker asked for something else.
* **The caps (Q5).** Per person: 3 open invites, 5 invite requests a day, 10 active machines. Per archive: 100 open
  invites, and 50 people in one bulk create. A request over a cap is refused AT THE REQUEST, never at the seat.
* **Which seat counts (§7.1).** The asking address itself must be an ACTANT ON THAT NAMESPACE'S OWN CHANNEL. A seat
  that is only inherited (an actant of a parent namespace governs below it) does not count.
* **The cool-off (§7.3, §7.5).** When the person has another active address, no seat is made through a requested
  invite until 24 hours after the request; any active address of the person can cancel in that window
  (`revoke_machine_invite`). The invite records when its hold ends (`cool_off_until`, invite 1.3.0), and the seat
  code reads it (`hold_refusal`) on every path that seats.
* **The notices.** At request time and again at the seat, one notice per peer: the creator, the person's other
  addresses, and every other actant of each namespace named. Each is delivered sealed through the message path.

The custodian can change each number: a deployment's `machine_invite_caps` (`caps_of`) overrides the defaults.

PURE: no I/O. Times are ISO 8601 strings."""
from __future__ import annotations

import re
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from uuid import UUID, uuid5

#: The two request kinds that ask for an invite, and what each asks for.
REQUEST_KINDS = ("invite_machine", "invite_actant")
SEAT_OF = {"invite_machine": "actant", "invite_actant": "listener"}
MIN_INVITE = timedelta(minutes=5)
MAX_INVITE = timedelta(days=30)          # the intake's own ceiling (intake.app.MAX_INVITE_TTL)
NOTICE_PHASES = ("request", "seat", "deposit")
_ISO = "%Y-%m-%dT%H:%M:%SZ"
_NOTICE_NAMESPACE = UUID("5e1f0a77-2c3d-4b8e-9f10-6a7b8c9d0e21")


@dataclass(frozen=True)
class Caps:
    """The starting numbers of Q5, as agreed (§11). The custodian can change each (`caps_of`)."""
    self_invite_default_hours: int = 24
    self_invite_max_hours: int = 72
    person_invite_default_hours: int = 72
    person_invite_max_days: int = 7
    open_invites_per_person: int = 3
    requests_per_person_per_day: int = 5
    active_machines_per_person: int = 10
    open_invites_per_archive: int = 100
    bulk_create_people: int = 50
    cool_off_hours: int = 24


DEFAULT_CAPS = Caps()


def caps_of(deployment: Any) -> Caps:
    """The caps for a deployment: the defaults, with any of `deployment.machine_invite_caps` set by the custodian.
    Each value is a non-negative integer; an unknown key or a bad value is refused (ValueError) rather than ignored,
    so a mistyped cap never silently leaves the default in force. An expiry may not exceed the intake's 30 days."""
    raw = deployment.get("machine_invite_caps") if isinstance(deployment, dict) else None
    if raw is None:
        return DEFAULT_CAPS
    if not isinstance(raw, dict):
        raise ValueError("machine_invite_caps is an object of named integers")
    known = {f.name for f in fields(Caps)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"machine_invite_caps has unknown field(s) {sorted(unknown)} (known: {sorted(known)})")
    for k, v in raw.items():
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError(f"machine_invite_caps.{k} is a non-negative integer")
    caps = replace(DEFAULT_CAPS, **raw)
    if timedelta(hours=caps.self_invite_max_hours) > MAX_INVITE or \
            timedelta(days=caps.person_invite_max_days) > MAX_INVITE:
        raise ValueError("an invite never outlives the intake's 30-day ceiling")
    if 0 < caps.cool_off_hours and caps.cool_off_hours >= caps.self_invite_max_hours:
        raise ValueError(f"machine_invite_caps.cool_off_hours ({caps.cool_off_hours}) must be shorter than "
                         f"self_invite_max_hours ({caps.self_invite_max_hours}): an invite that cannot outlive its "
                         f"own hold is a door that seats nobody")
    return caps


def _utc(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required (ISO 8601)")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{field} is not an ISO 8601 instant") from None
    if dt.tzinfo is None:
        raise ValueError(f"{field} must carry a timezone (Z or an offset)")
    return dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(_ISO)


def _expiry(invited_at: str, expires_at: Optional[str], *, default: timedelta, maximum: timedelta,
            what: str) -> str:
    at = _utc(invited_at, "invited_at")
    until = at + default if expires_at is None else _utc(expires_at, "expires_at")
    if until - at < MIN_INVITE:
        raise ValueError(f"{what} lasts at least 5 minutes (expires_at is too soon)")
    if until - at > maximum:
        hours = int(maximum.total_seconds() // 3600)
        said = f"{hours // 24} days" if hours > 72 and hours % 24 == 0 else f"{hours} hours"
        raise ValueError(f"{what} lasts at most {said}; expires_at is beyond that and is refused")
    return iso(until)


def self_invite_expiry(invited_at: str, expires_at: Optional[str], caps: Caps = DEFAULT_CAPS) -> str:
    """The expiry of a self-invite (`invite_machine` or `invite_actant`): 24 hours by default, at most 72 (Q5).
    ValueError beyond the maximum or under 5 minutes."""
    return _expiry(invited_at, expires_at, default=timedelta(hours=caps.self_invite_default_hours),
                   maximum=timedelta(hours=caps.self_invite_max_hours), what="a self-invite")


def person_invite_expiry(invited_at: str, expires_at: Optional[str], caps: Caps = DEFAULT_CAPS) -> str:
    """The expiry of an Add-person or a recovery invite (`attach_handle`): 72 hours by default, at most 7 days (Q5).
    ValueError beyond the maximum or under 5 minutes."""
    return _expiry(invited_at, expires_at, default=timedelta(hours=caps.person_invite_default_hours),
                   maximum=timedelta(days=caps.person_invite_max_days), what="an Add-person or recovery invite")


def address_invite_expiry(invited_at: str, expires_at: str) -> str:
    """The expiry of an invite for one address (`invite_address`): at most 7 days, at least 5 minutes, else ValueError."""
    return _expiry(invited_at, expires_at, default=timedelta(days=7), maximum=timedelta(days=7),
                   what="an invite for an address")


def direct_seat_refusal(asker: str, path: str, channel: int, channel_actants: Iterable[str]) -> Optional[str]:
    """None when `asker` is an ACTANT on `path`'s OWN channel, read from the chain now, else why not. An inherited
    seat (actant of a parent namespace) is not in that channel's actant set, so it never counts (§7.1)."""
    if asker in set(channel_actants or ()):
        return None
    return (f"{asker} is not directly an actant of {path} (channel {channel}): a self-invite grants only namespaces "
            f"where the asking machine itself holds an actant seat on that namespace's own channel; a seat inherited "
            f"from a parent namespace, or a listener seat, does not count")


def cap_refusal(*, open_for_person: int, requests_today: int, active_machines: int, open_in_archive: int,
                caps: Caps = DEFAULT_CAPS, machines: bool = True) -> Optional[str]:
    """None when one more invite request is within every cap, else the first cap it hits. `machines` False: an invite for
    another person's address, which adds no machine to the asker, so that cap is not asked. `requests_today` counts
    THIS request too (the person's invite requests filed in the 24 hours up to it). `active_machines` counts the
    person's active addresses AND their open invites, so open doors cannot carry a person past the machines cap."""
    if requests_today > caps.requests_per_person_per_day:
        return (f"cap: {requests_today} invite requests in 24 hours by this person; at most "
                f"{caps.requests_per_person_per_day} a day")
    if open_for_person >= caps.open_invites_per_person:
        return (f"cap: this person already has {open_for_person} open invites; at most "
                f"{caps.open_invites_per_person} (revoke one, or let it expire)")
    if machines and active_machines >= caps.active_machines_per_person:
        return (f"cap: this person has {active_machines} active machines and open invites; at most "
                f"{caps.active_machines_per_person} (retire a machine or revoke an invite first)")
    if open_in_archive >= caps.open_invites_per_archive:
        return (f"cap: this archive has {open_in_archive} open invites; at most {caps.open_invites_per_archive}")
    return None


def bulk_refusal(people: int, caps: Caps = DEFAULT_CAPS) -> Optional[str]:
    """None when a bulk create of `people` people is within its cap (Q5), else why not."""
    if people > caps.bulk_create_people:
        return f"cap: a bulk create makes at most {caps.bulk_create_people} people at a time ({people} asked)"
    return None


def cool_off_until(requested_at: str, *, other_active_address: bool, caps: Caps = DEFAULT_CAPS) -> Optional[str]:
    """When the hold on a requested invite ends: 24 hours after the request when the person has another active
    address (who can cancel in that window), else None (no hold)."""
    if not other_active_address or caps.cool_off_hours <= 0:
        return None
    return iso(_utc(requested_at, "requested_at") + timedelta(hours=caps.cool_off_hours))


def expiry_after_cool_off(requested_at: str, expires_at: str, cool_off: Optional[str],
                          caps: Caps = DEFAULT_CAPS) -> str:
    """The expiry of a requested invite once its cool-off is known. With no cool-off, `expires_at` as it is. With
    one, the window asked for (`expires_at` minus the request) starts when the cool-off ends, so the invite is usable
    for that long after its hold; never more than the self-invite maximum from the request (72 hours, Q5)."""
    if not cool_off:
        return expires_at
    at, until, hold = _utc(requested_at, "requested_at"), _utc(expires_at, "expires_at"), _utc(cool_off, "cool_off")
    if until > hold:
        return iso(until)
    return iso(min(hold + (until - at), at + timedelta(hours=caps.self_invite_max_hours)))


def hold_refusal(invite: Optional[dict], now: str) -> Optional[str]:
    """None when nothing holds the seat of `invite` at `now`, else why it waits. An invite with a `cool_off_until`
    (a requested machine invite, invite 1.3.0) seats nobody before that instant; an unreadable instant holds
    (fail closed). Any active address of the person may cancel during the hold (`revoke_machine_invite`)."""
    until = (invite or {}).get("cool_off_until")
    if until is None:
        return None
    try:
        held = _utc(now, "now") < _utc(until, "cool_off_until")
    except ValueError:
        return "the invite's cool-off could not be read, so its hold has not ended; nothing was written"
    if held:
        return (f"invite {invite.get('invite_id')} is in its cool-off until {until}: no seat is made before then, and "
                f"any other address of the person can cancel it (revoke_machine_invite); nothing was written")
    return None


def is_open(invite: dict, now: str) -> bool:
    """An OPEN invite that has not expired (`content.invites.status_of` is the full status)."""
    if invite.get("state") != "open":
        return False
    try:
        return _utc(invite.get("expires_at"), "expires_at") > _utc(now, "now")
    except ValueError:
        return False


#: How far a request's own `created_at` may sit AHEAD of the custodian's clock (clock drift), and how old it may be.
CREATED_AT_SKEW = timedelta(minutes=5)
CREATED_AT_MAX_AGE = timedelta(hours=24)


def created_at_refusal(created_at: Any, now: str) -> Optional[str]:
    """None when a request's `created_at` (the REQUESTER's clock) lies in [now − 24h, now + 5 min] by the custodian's
    clock, else why the ask is refused. The per-day cap must not be dodged by dating an ask in the past or the
    future, so an ask outside that window is never fulfilled (ask again)."""
    try:
        at, ref = _utc(created_at, "created_at"), _utc(now, "now")
    except ValueError:
        return "the request's created_at could not be read; nothing was written"
    if at > ref + CREATED_AT_SKEW:
        return (f"the request is dated {iso(at)}, ahead of the custodian's clock ({iso(ref)}) by more than "
                f"{int(CREATED_AT_SKEW.total_seconds() // 60)} minutes; ask again")
    if at < ref - CREATED_AT_MAX_AGE:
        return f"the request is dated {iso(at)}, more than 24 hours before {iso(ref)}; ask again"
    return None


def minted_in_a_day(invites: Iterable[dict], handle: str, now: str) -> int:
    """How many REQUESTED invites (`request_uuid` set) were minted for `handle` in the 24 hours up to `now`, by
    `invited_at`: the CUSTODIAN's clock, whatever state the invite is in now (a revoked one counts). This is what
    the per-day cap counts besides the request book, so request → revoke → request cannot loop."""
    out = 0
    for d in invites:
        if d.get("machine_of") != handle or not d.get("request_uuid"):
            continue
        try:
            at, ref = _utc(d.get("invited_at"), "invited_at"), _utc(now, "now")
        except ValueError:
            out += 1                                   # unreadable: counts (fail closed on a cap)
            continue
        if ref - timedelta(hours=24) <= at <= ref:
            out += 1
    return out


def pending_cancel(rows: Iterable[Any], *, invite_id: str, person_addresses: Iterable[str]) -> Optional[dict]:
    """The first `revoke_machine_invite` request for `invite_id`, filed by an active address of the invite's person,
    that is not yet settled (any status but done, rejected, closed or failed): while one is open, no seat is made
    through the invite, whether or not anyone has fulfilled it yet (§10 row C: "a cancel by any other address of
    the person stops it"). A cancel the custodian REJECTED no longer holds."""
    mine = set(person_addresses)
    for r in rows:
        if not isinstance(r, dict) or r.get("kind") != "revoke_machine_invite":
            continue
        if r.get("status") in ("done", "rejected", "closed", "failed"):
            continue
        if (r.get("params") or {}).get("invite_id") == invite_id and r.get("requester") in mine:
            return r
    return None


def within_a_day(created_at: Any, now: str) -> bool:
    """True when `created_at` is in the 24 hours up to `now` (an unreadable time counts: fail closed on a cap)."""
    try:
        at, ref = _utc(created_at, "created_at"), _utc(now, "now")
    except ValueError:
        return True
    return ref - timedelta(hours=24) <= at <= ref + timedelta(minutes=5)


def notice_uuid(request_uuid: str, phase: str, recipient: str) -> str:
    """The id of one notice: one per (request, phase, recipient), so a re-run re-delivers the SAME leaf."""
    if phase not in NOTICE_PHASES:
        raise ValueError(f"phase must be one of {list(NOTICE_PHASES)}")
    return str(uuid5(_NOTICE_NAMESPACE, f"{request_uuid}:{phase}:{recipient}"))


def short(address: str) -> str:
    """An address as the cards show it: its first 8 and last 4 characters."""
    return f"{address[:8]}…{address[-4:]}" if isinstance(address, str) and len(address) > 12 else str(address)


def notice_recipients(*, asker: str, person_addresses: Iterable[str],
                      namespace_actants: Iterable[Iterable[str]]) -> list:
    """Every peer a notice goes to, ONCE each, in order: the creator, the person's other active addresses, then every
    other actant of each namespace named. `[(address, role)]` with role `creator` | `person` | `namespace`."""
    out: list = []
    seen: set = set()

    def add(a: Any, role: str) -> None:
        if isinstance(a, str) and a and a not in seen:
            seen.add(a)
            out.append((a, role))
    add(asker, "creator")
    for a in person_addresses or ():
        add(a, "person")
    for actants in namespace_actants or ():
        for a in sorted(actants or ()):
            add(a, "namespace")
    return out


def notice_text(*, phase: str, role: str, kind: str, asker: str, handle: str, invite_id: str, namespaces: list,
                at: str, expires_at: str, cool_off: Optional[str], joiner: Optional[str] = None) -> str:
    """One notice's prose (no link, no key, no name: the person by handle, each address by its first 8 and last 4)."""
    what = "an interactive machine" if kind == "invite_machine" else "a headless machine"
    seat = SEAT_OF.get(kind, "listener")
    where = ", ".join(namespaces) if namespaces else "no namespace"
    if phase == "request":
        head = (f"Machine invite {invite_id}: {short(asker)}, a machine of person {handle}, asked at {at} for an "
                f"invite for {what}, to be seated as {seat} on {where}. The invite expires {expires_at}")
        head += (f"; no seat is made before {cool_off}." if cool_off else ".")
    else:
        head = (f"Machine invite {invite_id}: {short(joiner or '')} was seated at {at} as a machine of person "
                f"{handle} ({what}, {seat} on {where}), through the invite {short(asker)} asked for.")
    if role in ("creator", "person"):
        tail = (" If you did not ask for this, cancel the invite from any of your machines (revoke_machine_invite) "
                "and tell your custodian." if phase == "request" else
                " If this is not your machine, retire it from any of your other machines and tell your custodian.")
    else:
        tail = " You are told because you are an actant of a namespace named; your custodian approves each seat."
    return head + tail


# ---- the DEPOSIT notice: the custodian's push to the person's other machines (docs/design/admit-this-address.md §3.6) ----
#
# A deposit through a machine invite (made in the console or by a room) is told to each of the person's OTHER interactive
# machines, sealed, in their own principal book. The notice carries nothing secret and no authority: it only says "this
# address is waiting"; the admission stays a signature from a machine the person holds, after a typed compare. It is JSON,
# not prose, because the depositor controls some of its strings (the nickname above all): the receiver parses only valid
# JSON with a closed key set and a validator per field, and the custodian fills every field from its OWN records.
DEPOSIT_NOTICE_PREFIX = "Machine invite deposit: "      # keeps the room's `Machine invite ` preview filter selecting it
DEPOSIT_NOTICE_KEYS = ("v", "phase", "invite_id", "deposit_uuid", "address", "nickname", "fingerprint", "machine_kind",
                       "namespaces", "deposited_at", "invite_expires_at", "handle", "made_by", "reason")
#: at most this many of one invite's PENDING deposits are told (first two by receipt, and the newest); the rest fold into
#: the row's count
DEPOSIT_NOTICES_PER_INVITE = 3
MADE_BY = {"console": "made in your custodian's console", "self": "made by one of your machines"}
DEPOSIT_REASON = "A machine used this invite and asks to join as yours. Admit it only if it is the one in front of you."
MACHINE_KINDS = ("unclassified", "cloud_vm", "cloud_run")
#: the nickname is the depositor's own string. The room shows it, so only a plain token passes (no spaces, no
#: punctuation that reads as a sentence): anything else is dropped, never repaired.
_NICK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")


def safe_notice_nickname(value: Any) -> Optional[str]:
    """`value` if it passes the one nickname validator AND is a plain token, else None."""
    from .addresskindpackets import clean_nickname  # noqa: PLC0415
    nick = clean_nickname(value)
    return nick if isinstance(nick, str) and _NICK.fullmatch(nick) else None


def deposit_notice_uuid(deposit_uuid: str, recipient: str, nudge: int = 0) -> str:
    """The id of one deposit notice: one per (deposit, recipient). A NUDGE has a distinct nonce in the key (`:n<k>`), so
    it is a new item the mailbox shows, where re-sending the same id would be invisible."""
    if not isinstance(nudge, int) or nudge < 0:
        raise ValueError("nudge is a count from 0")
    return notice_uuid(deposit_uuid if nudge == 0 else f"{deposit_uuid}:n{nudge}", "deposit", recipient)


def deposit_notice_text(*, invite_id: str, deposit_uuid: str, address: str, nickname: Optional[str],
                        fingerprint: Optional[str], machine_kind: str, namespaces: list, deposited_at: str,
                        invite_expires_at: str, handle: str, origin: str) -> str:
    """The deposit notice, sealed text: the fixed prefix and a closed-key JSON object. The caller fills EVERY field from
    the custodian's own records (the invite, the directory, the intake row); the nickname alone is the depositor's, and
    passes the one nickname validator or is dropped. `made_by` and `reason` are fixed sentences."""
    import json  # noqa: PLC0415

    if origin not in MADE_BY:
        raise ValueError(f"origin is one of {list(MADE_BY)}")
    doc = {"v": 1, "phase": "deposit", "invite_id": invite_id, "deposit_uuid": deposit_uuid, "address": address,
           "nickname": safe_notice_nickname(nickname), "fingerprint": fingerprint if _FINGERPRINT.fullmatch(
               str(fingerprint or "")) else None,
           "machine_kind": machine_kind if machine_kind in MACHINE_KINDS else "unclassified",
           "namespaces": [n for n in namespaces if isinstance(n, str)], "deposited_at": deposited_at,
           "invite_expires_at": invite_expires_at, "handle": handle, "made_by": MADE_BY[origin],
           "reason": DEPOSIT_REASON}
    return DEPOSIT_NOTICE_PREFIX + json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_PATH = re.compile(r"^/[A-Za-z0-9._/-]{0,240}$")
_ADDR = re.compile(r"^[A-Za-z0-9]{1,128}$")
_HANDLE = re.compile(r"^[a-z0-9]{4,32}$")
_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def parse_deposit_notice(text: Any) -> Optional[dict]:
    """The deposit notice's fields, or None. ONLY valid JSON with exactly `DEPOSIT_NOTICE_KEYS` and a valid value in
    each: prose around it, a missing or extra key, a nickname that is not a nickname, a fixed sentence that was
    changed, all read as None (the receiver ignores it)."""
    import json  # noqa: PLC0415

    if not isinstance(text, str) or not text.startswith(DEPOSIT_NOTICE_PREFIX):
        return None
    try:
        doc = json.loads(text[len(DEPOSIT_NOTICE_PREFIX):])
    except ValueError:
        return None
    if not isinstance(doc, dict) or set(doc) != set(DEPOSIT_NOTICE_KEYS):
        return None

    def ok(key: str, pattern: Any, *, optional: bool = False) -> bool:
        v = doc[key]
        return (v is None and optional) or (isinstance(v, str) and bool(pattern.fullmatch(v)))
    nick = doc["nickname"]
    if not (doc["v"] == 1 and doc["phase"] == "deposit" and ok("invite_id", _ID) and ok("deposit_uuid", _ID)
            and ok("address", _ADDR) and ok("deposited_at", _TS) and ok("invite_expires_at", _TS)
            and ok("handle", _HANDLE) and ok("fingerprint", _FINGERPRINT, optional=True)
            and (nick is None or safe_notice_nickname(nick) == nick) and doc["machine_kind"] in MACHINE_KINDS
            and doc["made_by"] in MADE_BY.values() and doc["reason"] == DEPOSIT_REASON
            and isinstance(doc["namespaces"], list) and len(doc["namespaces"]) <= 64
            and all(isinstance(n, str) and _PATH.fullmatch(n) for n in doc["namespaces"])):
        return None
    return doc


def deposits_to_tell(deposits_of_one_invite: Iterable[dict]) -> tuple:
    """`(tell, folded)`: of one invite's PENDING deposits (`{uuid, deposited_at, ...}`), `DEPOSIT_NOTICES_PER_INVITE` are
    told and the rest fold into the invite's count: the first two by receipt time keep their places and the last place
    goes to the NEWEST. So a link holder who floods an invite before the real machine arrives cannot take every place,
    and one who floods after cannot push the real machine out of the first two. `deposited_at` MUST be the intake's own
    receipt time, never the depositor's claim. The set is chosen from ALL the pending deposits; a caller that remembers
    what it already told skips those AFTER this choice (`machine_deposit_push`'s `skip=`). It is a cap on the deposits
    still PENDING, not on a day: when a told deposit is answered, the next one takes its place. (The same rule as
    `machinerequestpackets.told_deposits`, which the listing uses; the two are tested against each other.)"""
    rows = sorted((d for d in deposits_of_one_invite if isinstance(d, dict)),
                  key=lambda d: (str(d.get("deposited_at")), str(d.get("uuid"))))
    n = DEPOSIT_NOTICES_PER_INVITE
    if len(rows) <= n:
        return rows, 0
    tell = rows[:n - 1] + [rows[-1]]
    return tell, len(rows) - len(tell)


__all__ = ["DEPOSIT_NOTICE_PREFIX", "DEPOSIT_NOTICE_KEYS", "DEPOSIT_NOTICES_PER_INVITE", "MADE_BY", "DEPOSIT_REASON",
           "deposit_notice_uuid", "deposit_notice_text", "safe_notice_nickname", "parse_deposit_notice", "deposits_to_tell",
           "CREATED_AT_SKEW", "CREATED_AT_MAX_AGE", "created_at_refusal", "minted_in_a_day", "pending_cancel",
           "REQUEST_KINDS", "SEAT_OF", "Caps", "DEFAULT_CAPS", "caps_of", "self_invite_expiry",
           "person_invite_expiry", "address_invite_expiry", "expiry_after_cool_off", "direct_seat_refusal", "cap_refusal", "bulk_refusal",
           "cool_off_until",
           "hold_refusal", "is_open", "within_a_day", "notice_uuid", "notice_recipients", "notice_text", "short",
           "iso", "MIN_INVITE", "NOTICE_PHASES"]
