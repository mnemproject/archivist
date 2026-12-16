"""`route_message`: the custodian's routing lane for AGENT-TO-AGENT messages (AG3, docs/design-machine-agents.md §2.4).

Not a tool (no `@tool`, no request kind, nothing in the registry): the request loop's message lane would call it
for a message an agent filed with `target: <agent address>`. NOTHING CALLS IT YET (the wiring is a later PR). It carries
ONE thing: the closed POINTER NOTE (design section 2.4: `claimed | released | needs_review | out_of_budget | free`, a pointer
to an issue or PR, an optional head and a short subject, never the work, never free text). A free-text message, or a note
that is not exactly that shape, is refused. The caller has already verified the message's signature; this module only
decides whether the custodian may carry it, and carries it.

THE POINTER NOTE. A request-shaped `message` whose `params` is exactly `{body}` and whose body is the CANONICAL JSON
(sorted keys, no spaces, ASCII) of `{note, pointer[, head][, subject]}`: `note` one of `NOTES`; `pointer` an `https://` URL
or a `metarium://` URI (a plain path, no userinfo, query or fragment; at most `MAX_POINTER` characters); `head` a
lowercase hex sha of 7 to 64 characters; `subject` printable ASCII (0x20-0x7e) of at most `MAX_SUBJECT` characters. Nothing else: an unknown field, a duplicate key, a non-canonical spelling or a body over
`MAX_BODY` is refused `not_a_pointer_note`. Whether the pointer really names an open issue or PR is NOT checked here (the
truth is on the codebook; a wrong pointer costs the receiver a look).

THE DAILY CAP (design Q46). At most `DAILY_CAP` (20) routed notes per sending agent per UTC day, counted by the custodian's
clock (never the message's `created_at`). The 21st is refused `daily_cap`. The count lives in the `ledger` the caller injects
(`DailyCap` in memory, `FileDailyCap` on disk): a slot is reserved atomically just before delivery and given back when the
delivery is deferred; a re-route of the same uuid on the same day takes no second slot. No ledger, or one that fails, is
`unavailable` (never an uncapped route). Refused messages take no slot.

ROUTING IS DELIVERY, NOT APPROVAL. The only thing this lane ever writes is the `/relay` leaf of the target agent's
own principal book, through the `deliverer` the caller injects (`bootstrap.correspondence_delivery.RelayDeliverer`).
It seats nobody, grants nothing, answers nothing, and files nothing on the request book. A message that asks for
something is still just text to its receiver: the receiver's processor treats it as a request, never an
instruction (design §2.3).

WHO MAY TALK (decided Q2: the same person only). Every one of these must hold, or the message is REFUSED with a fixed
code and nothing is delivered:
  * the message is a request-shaped `message` (what `mnem_core.request_record` builds: `uuid`, `kind`, `created_at`,
    `requester`, `target`, `params: {body}`): its uuid is the derived one and its `created_at` an ISO date
    (both end up in the relay leaf's path), its `requester` is the signer the caller verified, and its signed `target`
    is the agent it is routed to (the recipient is bound by the signature, never by what the caller passes); its body is
    a pointer note (above);
  * the sender and the target are two different addresses, each an AGENT (an `agent_identity` record claims it)
    that is ACTIVE now: its reporting chain resolves, its host machine and its person are active
    (`seat_keys.identity_refusal_coded`, the test every other signed lane uses);
  * both agents belong to ONE person (the chain's person, compared as an address);
  * both agents hold a seat (actant or listener) on the one NAMESPACE channel the message names, and that channel is a
    REGISTERED, active namespace of this custodian other than the founding `/system` and `/directory`. The deployment
    must name the directory book, the custodian's principal book and the request book (the channels every identity is
    seated on); if it does not, the route is `unavailable` (never open).

Only a rebuilt, closed copy of the message reaches the deliverer (uuid, kind, created_at, requester, target, params.body): nothing else the caller's dict carried (status, response, decided_by...) goes along.

A directory, ledger or chain that cannot be read is `unavailable`, never an allowed route. A relay that the deliverer
did not complete is `deferred`, not final. The result carries a one-line AUDIT record (what, who to whom, which
namespace, when, the note kind (one of `NOTES`), the outcome or the code; NEVER the pointer or the subject; every field
shaped or replaced and bounded), which
is also handed to `audit`, when one is given, and logged.

KNOWN, FOR THE WIRING PR: `RelayDeliverer` seals `origin_book` into the relay (it invites the recipient to answer on the
request book); the reply path is decided (replies go into the origin book: `docs/agent-notes-lane.md`, requirement 4). The wiring must pass ONE long-lived `ledger` (a `FileDailyCap` on the
custodian's disk), or the cap resets with every process.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import stat
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .tools.seat_keys import _holds, identity_refusal_coded

_log = logging.getLogger(__name__)

# The request kind this lane carries: `message`, and only with a pointer-note body (`note_refusal`). Free text is not
# routed between agents (decided by the person); a governance kind is never routed here.
ROUTABLE_KINDS: tuple = ("message",)

NOTES = ("claimed", "released", "needs_review", "out_of_budget", "free")   # design Q46: the closed set, nothing else
DAILY_CAP = 20               # routed notes per sending agent per UTC day (design Q46)
MAX_BODY = 1024              # characters of params.body: the canonical JSON of one pointer note
MAX_POINTER = 300
MAX_SUBJECT = 100
FOUNDING_NAMESPACES = ("/system", "/directory")   # never a route, whatever is registered
MAX_LOGGED = 64

REFUSAL_CODES = (
    "bad_message",        # not a request-shaped message: uuid, created_at, params, or a missing or other `target`
    "not_routable",       # a kind other than `message` (a governance ask is never routed here)
    "not_a_pointer_note",  # a message whose body is not exactly one closed pointer note (free text, an extra field...)
    "daily_cap",          # the sending agent has already had DAILY_CAP notes routed today (UTC)
    "sender_mismatch",    # the message's requester is not the signer the caller verified
    "self_target",        # an agent writing to itself
    "bad_namespace",      # no usable namespace channel, a custodian channel, or one that is not a registered namespace
    "sender_not_agent",   # the sender is a person or a machine, or the directory does not know it
    "target_not_agent",   # the target is a person or a machine, or the directory does not know it
    "not_active",         # the sender is not active now
    "target_not_active",  # the target is not active now
    "other_person",       # the two agents belong to different people
    "not_in_namespace",   # one of them holds no seat on the namespace channel
    "unavailable",        # the directory, the ledger or the chain could not be read, or the deployment names too little
    "delivery_deferred",  # the relay delivery did not complete (the deliverer's own defer contract)
)

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9:.+Z-]{0,32})?")
_CHANNEL = re.compile(r"[0-9]{1,9}")
_HEAD = re.compile(r"[0-9a-f]{7,64}")
_PATH = r"[A-Za-z0-9._~+@:/-]*"          # no `%`: a percent escape is a side channel and a way round the other rules
# An https host is a DNS name with an alphabetic top label: never an IP literal, `localhost` or an internal single label
# (a receiver that ever fetches a pointer must not be pointed at an internal address). A metarium authority is a plain token.
_HTTPS = re.compile(r"https://(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+(?!(?i:localhost|internal|local|localdomain|arpa)(?![A-Za-z]))[A-Za-z]{2,24}(?::[0-9]{1,5})?(?:/" + _PATH + r")?")
_METARIUM = re.compile(r"metarium://[A-Za-z0-9._-]{1,128}(?:/" + _PATH + r")?")
_SUBJECT = re.compile(r"[\x20-\x7e]{1,%d}" % MAX_SUBJECT)    # printable ASCII only: no hidden text (tag characters, zero-width, marks)
_DAYKEY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today() -> str:
    """The UTC day the cap counts in: the custodian's own clock, never anything the message says. A seam for tests."""
    return _now()[:10]


def _pairs(items: list) -> dict:
    out: dict = {}
    for k, v in items:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


def parse_note(body: Any) -> Optional[dict]:
    """The pointer note a body holds, or None when it is not EXACTLY one: canonical JSON of `{note, pointer[, head]
    [, subject]}` (see the module doc). Pure."""
    if not isinstance(body, str) or not body or len(body) > MAX_BODY:
        return None
    try:
        note = json.loads(body, object_pairs_hook=_pairs)
        if not isinstance(note, dict) or json.dumps(note, sort_keys=True, separators=(",", ":")) != body:
            return None          # not the canonical spelling (spaces, key order, \u escapes of plain characters...)
    except (ValueError, RecursionError):
        return None
    if set(note) - {"note", "pointer", "head", "subject"} or not {"note", "pointer"} <= set(note):
        return None
    if note["note"] not in NOTES:
        return None
    pointer = note["pointer"]
    if not (isinstance(pointer, str) and len(pointer) <= MAX_POINTER
            and (_HTTPS.fullmatch(pointer) or _METARIUM.fullmatch(pointer)) and ".." not in pointer):
        return None
    if "head" in note and not (isinstance(note["head"], str) and _HEAD.fullmatch(note["head"])):
        return None
    if "subject" in note:
        sub = note["subject"]
        if not isinstance(sub, str) or not _SUBJECT.fullmatch(sub):      # the pattern bounds the length too
            return None
    return note


def note_refusal(body: Any) -> Optional[str]:
    """PURE: `not_a_pointer_note` when the body is not exactly one closed pointer note, else None."""
    return None if parse_note(body) is not None else "not_a_pointer_note"


class DailyCap:
    """The per-agent, per-UTC-day count, in memory (tests, one process). Every uuid holds one slot in one of two states:
    `pending` (an attempt is in flight) or `delivered`. `reserve` is atomic and answers `"new"` (this call took a slot and
    owns the attempt), `"held"` (the uuid is already DELIVERED: a re-route takes no second slot), `"busy"` (another attempt
    on this uuid is in flight: do not deliver, do not release) or `False` (the day is full). `release` removes ONLY a pending
    uuid (the owner's deferral); `confirm` marks a uuid delivered (adding it if missing). A worker that dies leaves its uuid
    pending: that costs one slot and that uuid for the UTC day, and never an extra note."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._days: dict = {}

    def reserve(self, sender: str, day: str, uuid: str, cap: int) -> Any:
        with self._lock:
            ids = self._days.setdefault((day, sender), {})
            state = ids.get(uuid)
            if state is not None:
                return "held" if state == "delivered" else "busy"
            if len(ids) >= cap:
                return False
            ids[uuid] = "pending"
            return "new"

    def release(self, sender: str, day: str, uuid: str) -> None:
        with self._lock:
            ids = self._days.get((day, sender), {})
            if ids.get(uuid) == "pending":
                del ids[uuid]

    def confirm(self, sender: str, day: str, uuid: str) -> None:
        with self._lock:
            self._days.setdefault((day, sender), {})[uuid] = "delivered"

    def count(self, sender: str, day: str) -> int:
        with self._lock:
            return len(self._days.get((day, sender), {}))


def _yesterday(day: str) -> str:
    from datetime import date, timedelta  # noqa: PLC0415
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


_META = "_meta"     # the ledger file's own record: {kind, high}, never a day


class FileDailyCap:
    """`DailyCap` on disk, so the count survives a restart and is shared by every process of one custodian: a JSON file
    `{day: {sender: {uuid: "pending"|"delivered"}}}` under an exclusive file lock, replaced atomically (a fresh O_EXCL temp file in the same
    folder, mode 0600, synced with its folder). Only `day` and the day before it are kept (and only keys of the form
    YYYY-MM-DD); a key LATER than `day` (a clock that stepped forward and back, a stray key) makes every call raise: the cap is
    never switched off by pruning today's entry. The file also records a HIGH-WATER day (the latest clock it ever served), so a
    clock that steps back after a prune is refused too, and a KIND (`route` here, `report` for `FileReportLedger`), so a ledger
    pointed at the other counter's file refuses instead of mixing counts and pruning the other's days. The file and its `.lock` are
    opened with O_NOFOLLOW and O_NONBLOCK and must be a regular file owned by us with one link, or every call raises. Holds addresses and request uuids only, never content."""

    KIND = "route"

    def __init__(self, path: Any) -> None:
        self.path = Path(path)

    def _write(self, data: dict) -> None:
        folder = self.path.parent
        fd, tmp = tempfile.mkstemp(dir=str(folder), prefix=self.path.name + ".", suffix=".tmp")   # O_EXCL: never a planted name
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps(data, sort_keys=True))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        dfd = os.open(str(folder), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def _clock(self, day: str) -> str:
        """The day a stored key may not be later than (here the day asked about; a subclass may use the custodian's clock)."""
        return day

    def _keep(self, day: str) -> set:
        """The days kept in the file, and the only days a call may name (here the day asked about and the day before)."""
        return {day, _yesterday(day)}

    def _open_checked(self, path: Path, flags: int, mode: int = 0o600) -> int:
        """Open `path` for the ledger and refuse anything that is not OUR plain file: never through a symlink (O_NOFOLLOW), never a
        FIFO or device (O_NONBLOCK, so a planted FIFO cannot hang us; then a regular-file check), never a file another user owns, and
        never one with a second hard link. Raises RuntimeError (the caller answers `unavailable`): the cap is never read from, or
        written through, a file somebody else could steer."""
        try:
            fd = os.open(str(path), flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
        except OSError:
            raise RuntimeError("the route counter cannot be opened as a plain file") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
                raise RuntimeError("the route counter is not a plain file of ours with one link")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _read(self) -> dict:
        try:
            os.lstat(self.path)
        except FileNotFoundError:
            return {}
        except OSError:
            raise RuntimeError("the route counter is unreadable") from None
        fd = self._open_checked(self.path, os.O_RDONLY)
        try:
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                text = fh.read()
        finally:
            if fd >= 0:
                os.close(fd)
        try:
            data = json.loads(text)
        except ValueError:
            raise RuntimeError("the route counter is unreadable") from None      # never reset a count that cannot be read
        if not isinstance(data, dict):
            raise RuntimeError("the route counter is unreadable")
        return data

    def _locked(self, fn: Callable[[dict], Any], day: str) -> Any:
        if not _DAYKEY.fullmatch(day):
            raise RuntimeError("the route counter was given no day")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = self._open_checked(Path(str(self.path) + ".lock"), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data = self._read()
            before = json.dumps(data, sort_keys=True)
            meta = data.pop(_META, None)
            if meta is not None and not (isinstance(meta, dict) and set(meta) == {"kind", "high"}
                                         and isinstance(meta["kind"], str) and isinstance(meta["high"], str)
                                         and _DAYKEY.fullmatch(meta["high"])):
                raise RuntimeError("the route counter is unreadable")
            if meta is not None and meta["kind"] != self.KIND:
                raise RuntimeError("the counter file belongs to another kind of counter")     # a shared file mixes two counters
            clock = self._clock(day)
            seen = [k for k in data if _DAYKEY.fullmatch(k)] + ([meta["high"]] if meta else [])
            high = max(seen) if seen else ""
            if high > clock:
                # a key or a high-water day LATER than today (a clock that stepped back, a stray key): fail closed, never prune today
                raise RuntimeError("the route counter holds a later day than today")
            out = fn(data)
            keep = self._keep(day)
            data = {d: v for d, v in data.items() if d in keep}
            data[_META] = {"kind": self.KIND, "high": max(high, clock)}
            if json.dumps(data, sort_keys=True) != before:
                self._write(data)
            return out
        finally:
            os.close(fd)

    @staticmethod
    def _ids(data: dict, day: str, sender: str, create: bool) -> dict:
        """`{uuid: state}` of one agent's day. An older file held plain lists of uuids: those read as delivered."""
        per_day = data.setdefault(day, {}) if create else data.get(day, {})
        ids = per_day.setdefault(sender, {}) if create else per_day.get(sender, {})
        if isinstance(ids, list):
            ids = {u: "delivered" for u in ids}
            if create:
                per_day[sender] = ids
        return ids

    def reserve(self, sender: str, day: str, uuid: str, cap: int) -> Any:
        def go(data: dict) -> Any:
            ids = self._ids(data, day, sender, True)
            state = ids.get(uuid)
            if state is not None:
                return "held" if state == "delivered" else "busy"
            if len(ids) >= cap:
                return False
            ids[uuid] = "pending"
            return "new"
        return self._locked(go, day)

    def release(self, sender: str, day: str, uuid: str) -> None:
        def go(data: dict) -> None:
            ids = self._ids(data, day, sender, True)
            if ids.get(uuid) == "pending":
                del ids[uuid]
        self._locked(go, day)

    def confirm(self, sender: str, day: str, uuid: str) -> None:
        def go(data: dict) -> None:
            self._ids(data, day, sender, True)[uuid] = "delivered"
        self._locked(go, day)

    def count(self, sender: str, day: str) -> int:
        return self._locked(lambda data: len(self._ids(data, day, sender, False)), day)


def _canonical(address: Any) -> Any:
    if not isinstance(address, str) or len(address) > 128:
        return address
    from .tools.directory_address_kind import canonical  # noqa: PLC0415
    return canonical(address) or address


def _valid_address(address: Any) -> bool:
    from content import directory_machine as dm  # noqa: PLC0415
    return isinstance(address, str) and len(address) <= 128 and bool(dm.is_key_address(address))


def parse_channel(value: Any) -> Optional[int]:
    """A positive channel number from an int or a string of ASCII digits; anything else (5.9, ' 5 ', '0_5', full-width
    digits, a bool, a huge string) is None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value < 10 ** 9 else None
    if isinstance(value, str) and _CHANNEL.fullmatch(value):
        n = int(value)
        return n if n > 0 else None
    return None


def _audit(message: Any, sender: Any, target: Any, channel: Any, outcome: str, code: Optional[str]) -> dict:
    """The audit line: shaped ids and addresses only, each replaced when it has not the shape. No message content, no
    caller-controlled text of any length."""
    uuid = message.get("uuid") if isinstance(message, dict) else None
    line = {"event": "route_message", "at": _now(),
            "request": uuid if isinstance(uuid, str) and _UUID.fullmatch(uuid) else None,
            "from": sender if _valid_address(sender) else "invalid",
            "to": target if _valid_address(target) else "invalid",
            "namespace_channel": parse_channel(channel), "outcome": outcome}
    note = parse_note(message["params"].get("body")) if isinstance(message, dict) and isinstance(message.get("params"), dict) else None
    if note is not None:
        line["note"] = note["note"]              # the kind only (one of NOTES), never the pointer or the subject
    if code:
        line["code"] = code
    return line


def message_refusal(message: Any, sender: Any, target: Any) -> Optional[str]:
    """PURE: the code that refuses this message's SHAPE, or None. Never reads the directory or the chain."""
    from content import directory_machine as dm  # noqa: PLC0415
    if not isinstance(message, dict):
        return "bad_message"
    uuid, created = message.get("uuid"), message.get("created_at")
    if not (isinstance(uuid, str) and _UUID.fullmatch(uuid)):
        return "bad_message"                    # the uuid is a path segment of the relay leaf
    if not (isinstance(created, str) and _DATE.fullmatch(created)):
        return "bad_message"                    # created_at[:7] and [8:10] are path segments of the relay leaf
    try:
        datetime.fromisoformat(created.replace("Z", "+00:00"))      # a real timestamp, time part included
    except ValueError:
        return "bad_message"
    if message.get("kind") not in ROUTABLE_KINDS:
        return "not_routable"
    requester = message.get("requester")
    if not _valid_address(requester) or not _valid_address(sender) or not dm.same_address(requester, sender):
        return "sender_mismatch"
    signed = message.get("target")             # the request record's own `target`: the recipient the sender signed
    if not _valid_address(signed) or not _valid_address(target) or not dm.same_address(signed, target):
        return "bad_message"
    params = message.get("params")
    if not isinstance(params, dict) or set(params) != {"body"}:
        return "bad_message"                    # exactly {body}: a pointer note has no other param
    if note_refusal(params["body"]):
        return "not_a_pointer_note"
    reply = message.get("in_reply_to")
    if reply is not None and not (isinstance(reply, str) and _UUID.fullmatch(reply)):
        return "bad_message"
    # THE UUID IS DERIVED, NEVER TAKEN FROM THE WIRE (`ingest_filer`'s rule): it is rebuilt from the signed fields, and a
    # message whose uuid is anything else is refused. The uuid names the relay leaf, so whoever could choose it could
    # overwrite another relay; derived from the requester, target, date and text, two different messages cannot share one.
    from mnem_core.request_record import build_request  # noqa: PLC0415
    try:
        built = build_request("message", signed, requester, created_at=created, params=dict(params),
                              in_reply_to=reply)
    except ValueError:
        return "bad_message"
    if built["uuid"] != uuid:
        return "bad_message"
    return None


def closed_copy(message: dict) -> dict:
    """What the deliverer is given: exactly the request fields a relay reads, nothing the caller's dict carried besides."""
    params = {"body": message["params"]["body"]}
    out = {"uuid": message["uuid"], "kind": message["kind"], "created_at": message["created_at"],
           "requester": message["requester"], "target": message["target"], "params": params}
    if message.get("in_reply_to") is not None:
        out["in_reply_to"] = message["in_reply_to"]
    return out


def _open(ctx: Any, deployment: dict, addresses: list) -> tuple:
    """`(people, records)` over the deployment's directory book, with the 2.0 entries of `addresses`. A seam: tests
    swap it. Raises when the directory cannot be read."""
    from content import directory_identity as di  # noqa: PLC0415
    from content import directory_machine as dm  # noqa: PLC0415

    from .tools.machines import directory_book  # noqa: PLC0415
    raw = getattr(ctx.stack, "raw", ctx.stack)
    db = directory_book(raw, deployment)
    people = di.IdentityDirectory(di.databook_transport(db, signer=ctx.signer), key=db.key,
                                  genesis=deployment["genesis"], deployment=deployment["deployment_name"])
    return people, list(dm.directory_records(db, addresses=addresses))


def custodian_channels(deployment: dict, extra: Iterable[Any] = ()) -> Optional[set]:
    """The channels every identity is seated on (the directory book, the custodian's principal book, the request
    book) plus `extra`, or None when the deployment does not name ALL THREE: an exclusion that is not known is not
    applied, so the route is refused rather than let through."""
    out: set = set()
    for value in ((deployment.get("directory_databook") or {}).get("channel"),
                  deployment.get("custodian_principal_channel"), deployment.get("custodian_request_channel")):
        n = parse_channel(value)
        if n is None:
            return None
        out.add(n)
    for value in extra:
        n = parse_channel(value)
        if n is not None:
            out.add(n)
    return out


def registered_namespaces(ctx: Any, *, inventory_book_uuid: Any = None, inventory_channel: Any = None) -> dict:
    """`{channel: path}` of this custodian's ACTIVE registered namespaces, without the founding ones. A seam: tests swap
    it. Raises when the ledger cannot be read (the route is then `unavailable`)."""
    from .tools.invites import _namespace_registrations  # noqa: PLC0415
    from .tools.reads import _ns_channel  # noqa: PLC0415
    rows, err = _namespace_registrations(ctx, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if err:
        raise RuntimeError(err)
    out: dict = {}
    for r in rows or []:
        path, channel = r.get("path"), _ns_channel(r.get("channel_id"))
        if channel and isinstance(path, str) and path not in FOUNDING_NAMESPACES \
                and (r.get("status") or "active") == "active":
            out[channel] = path
    return out


def _person_of(records: list, address: str) -> Optional[str]:
    from content import directory_machine as dm  # noqa: PLC0415
    try:
        return dm.resolve_chain(records, address).person
    except dm.ChainError:
        return None


def _seats(ctx: Any, channel: int) -> list:
    stack = getattr(ctx.stack, "raw", ctx.stack)
    stack = stack() if callable(stack) else stack
    mb = stack.mnembook
    return [str(a) for a in (mb.channel_actants(channel) or [])] + [str(a) for a in (mb.channel_listeners(channel) or [])]


def _route(ctx: Any, *, deployment: dict, sender: str, target: str, namespace_channel: Any, message: dict,
                  deliverer: Any, audit: Optional[Callable[[dict], None]] = None,
                  exclude_channels: Iterable[Any] = (), inventory_book_uuid: Any = None,
                  inventory_channel: Any = None, ledger: Any = None) -> dict:
    """Route `message` from agent `sender` to agent `target` in the namespace `namespace_channel`.

    `{outcome: "routed", audit}` after the deliverer filed the relay leaf; `{outcome: "deferred", code:
    "delivery_deferred", audit}` when it did not complete (not final: the caller may try again); else `{outcome:
    "refused", code, audit}` with `code` one of `REFUSAL_CODES`. `deliverer.try_deliver(copy, target) -> bool` is the
    caller's (`RelayDeliverer`); it is called only after EVERY check passed, with `closed_copy(message)`."""
    sender, target = _canonical(sender), _canonical(target)

    def refuse(code: str, outcome: str = "refused") -> dict:
        line = _audit(message, sender, target, namespace_channel, outcome, code)
        _emit(line, audit)
        return {"outcome": outcome, "code": code, "audit": line}

    code = message_refusal(message, sender, target)
    if code:
        return refuse(code)
    if sender == target:
        return refuse("self_target")
    channel = parse_channel(namespace_channel)
    if channel is None:
        return refuse("bad_namespace")
    if ledger is None:
        return refuse("unavailable")              # no counter, no cap: fail closed
    custodian = custodian_channels(deployment, exclude_channels)
    if custodian is None:
        return refuse("unavailable")             # the exclusions are not all known: fail closed
    if channel in custodian:
        return refuse("bad_namespace")

    try:
        namespaces = registered_namespaces(ctx, inventory_book_uuid=inventory_book_uuid,
                                           inventory_channel=inventory_channel)
        if channel not in namespaces:
            return refuse("bad_namespace")
        people, records = _open(ctx, deployment, [sender, target])
        why_s, kind_s, _c = identity_refusal_coded(people, records, sender)
        why_t, kind_t, _c = identity_refusal_coded(people, records, target)
        seated = _seats(ctx, channel)
    except Exception:  # noqa: BLE001 — never a traceback or a message that could carry a value
        return refuse("unavailable")

    # Kind before activity: "not an agent" is the answer for a person or a machine, whatever its status.
    if kind_s != "agent":
        return refuse("sender_not_agent")
    if kind_t != "agent":
        return refuse("target_not_agent")
    if why_s:
        return refuse("not_active")
    if why_t:
        return refuse("target_not_active")

    person_s, person_t = _person_of(records, sender), _person_of(records, target)
    from content import directory_machine as dm  # noqa: PLC0415
    if not person_s or not person_t or not dm.same_address(person_s, person_t):
        return refuse("other_person")
    if not (_holds(seated, sender) and _holds(seated, target)):
        return refuse("not_in_namespace")

    # THE DAILY CAP: a slot is taken (atomically) only now, after every other wall, so a refused message costs none.
    day = _today()
    try:
        taken = ledger.reserve(sender, day, message["uuid"], DAILY_CAP)
    except Exception as e:  # noqa: BLE001 — a counter that cannot answer is never an uncapped route
        # a constant message and the exception's TYPE only: its text may name a path or a value
        _log.warning("route_message: the cap counter failed (%s); the route is refused as unavailable", type(e).__name__)
        return refuse("unavailable")
    if taken is False:
        return refuse("daily_cap")
    if not (isinstance(taken, str) and taken in ("new", "held", "busy")):
        _log.warning("route_message: the cap counter gave an answer that is not new, held, busy or false")
        return refuse("unavailable")
    if taken == "busy":
        return refuse("delivery_deferred", "deferred")   # another worker is on this uuid: not delivered, not released, try later
    try:
        delivered = deliverer.try_deliver(closed_copy(message), target) is True   # exactly True: nothing truthy will do
    except Exception:  # noqa: BLE001
        delivered = False
    if not delivered:
        if taken == "new":           # ONLY the call that took the slot gives it back: a failed retry of a delivered uuid keeps it
            try:
                ledger.release(sender, day, message["uuid"])     # a note that was not carried does not count
            except Exception:  # noqa: BLE001
                _log.warning("route_message could not give a cap slot back", exc_info=True)
        return refuse("delivery_deferred", "deferred")
    try:
        ledger.confirm(sender, day, message["uuid"])             # delivered: the slot stays even if a release raced it
    except Exception:  # noqa: BLE001 — the note is out; a counter that cannot confirm costs a log line, not the route
        _log.warning("route_message could not confirm a cap slot", exc_info=True)
    line = _audit(message, sender, target, channel, "routed", None)
    _emit(line, audit)
    return {"outcome": "routed", "audit": line}


def route_message(ctx: Any, **kw: Any) -> dict:
    """See `_route` for the arguments and the result. This wrapper makes the function TOTAL: whatever the caller passed
    (a deployment that is not a dict, `exclude_channels=None`, a message of the wrong type), the answer is a result,
    never a traceback; anything unexpected is `unavailable`."""
    try:
        return _route(ctx, **kw)
    except Exception:  # noqa: BLE001
        try:
            line = _audit(kw.get("message"), kw.get("sender"), kw.get("target"), kw.get("namespace_channel"),
                          "refused", "unavailable")
        except Exception:  # noqa: BLE001 — a message whose `.get` raises must not make this wrapper raise
            line = {"event": "route_message", "at": _now(), "request": None, "from": "invalid", "to": "invalid",
                    "namespace_channel": None, "outcome": "refused", "code": "unavailable"}
        try:
            _emit(line, kw.get("audit"))
        except Exception:  # noqa: BLE001
            pass
        return {"outcome": "refused", "code": "unavailable", "audit": line}


def _emit(line: dict, sink: Optional[Callable[[dict], None]]) -> None:
    _log.info("route_message %s", {k: v for k, v in line.items() if k != "event"})
    if sink is not None:
        try:
            sink(line)
        except Exception:  # noqa: BLE001 — a failing audit sink must not turn a routed message into a lost one
            _log.warning("route_message audit sink failed", exc_info=True)


__all__ = ["DAILY_CAP", "DailyCap", "FileDailyCap", "NOTES", "REFUSAL_CODES", "ROUTABLE_KINDS", "closed_copy", "custodian_channels", "note_refusal", "parse_note", "message_refusal", "parse_channel",
           "registered_namespaces", "route_message"]
