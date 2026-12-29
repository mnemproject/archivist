"""Make ONE channel for one request, however often the request is tried.

`look` reads and never writes: it answers what a new try may do, or raises `MakingRefused` with nothing written.
`Making.run` then makes the channel, or gives back the one an earlier try made.

    no note                               a first try: note it, make the channel, put its number in the note
    a note that names a channel           finish that one, once it is checked to be still ours and untouched
    a note with no number, and a new channel that nothing explains
                                          refuse and name it: the earlier try may have made it, and so may somebody else
    a note with no number, no such channel
                                          none was made: make it, unless that try may still be at work

"None was made" is only said once every write the custodian sent is in a block, and the try that wrote the note is over. A
try says so itself when it fails; one that was killed cannot, so it is given `OVER_AFTER`, and a try that took longer
than `MAKE_WITHIN` to write its note makes nothing."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional
from uuid import UUID, uuid4

OVER_AFTER, MAKE_WITHIN = 900.0, 120.0       # seconds
IN_FLIGHT_WAIT, IN_FLIGHT_EVERY = 30.0, 2.0
NAME_TRIES = 3


class MakingRefused(RuntimeError):
    """This try may not make a channel, and made none. `channels`: the ones in the way, for the custodian's own eyes when the
    text does not name them."""

    def __init__(self, text: str, *channels: int) -> None:
        super().__init__(text)
        self.channels = channels


def _now() -> float:
    return time.time()


def _stamp() -> str:
    return datetime.fromtimestamp(_now(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age(at: str) -> float:
    return _now() - datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()


def _number(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def for_one_request(request_uuid: Any) -> bool:
    """Is this the uuid of one asking? A derived one (version 5) names a thing instead, and the same thing may be asked for
    again after its book was retired."""
    try:
        return UUID(str(request_uuid)).version != 5
    except ValueError:
        return True


def keeps_notes(ledger: Any) -> bool:
    """Every real ledger does. (A test's stand-in for one may not.)"""
    return hasattr(ledger, "file_channel_note")


def _settled(client: Any, me: str) -> bool:
    """Is every write this key sent in a block? The pool's next number is read first, so a write that lands in between is
    one the search for a new channel then sees."""
    node = client._client
    if not callable(getattr(node, "rpc_request", None)):         # a chain double has no pool
        return True
    sent, until = client.account_next_index(me), time.monotonic() + IN_FLIGHT_WAIT
    while int(node.get_account_nonce(me)) < sent:
        if time.monotonic() >= until:
            return False
        time.sleep(IN_FLIGHT_EVERY)
    return True


def _on_record(ledger: Any) -> dict:
    """channel -> its registrations, of any status, as a book or as a namespace."""
    out: dict = {}
    for r in (*ledger.list_book_registrations(), *ledger.list_namespace_registrations(include_retired=True)):
        out.setdefault(_number(r.get("channel_id")), []).append(r)
    return out


def look(ledger: Any, client: Any, key: str, *, me: str, requester: str, signer: Any, parent: Optional[int] = None,
         seats: Iterable = (), readers: Iterable = (), once: bool = True, done: Callable[[], Any] = lambda: None) -> "Making":
    """What a try for `key` may do. `me` configures the channel; `seats` and `readers` are who an earlier try may have put on it.
    `once`: the key is one request's, which gets one channel ever. False for a key that can be used again (a project's name, a
    path): there a channel whose book was retired is finished with. `done`: the caller's own search for what an earlier try
    recorded, which found nothing a moment ago. It is asked again on the ledger that the note is read from: another try may
    have recorded it in between."""
    what = f"{key}: "
    # the note lives in the ledger this act records its book in, which need not be the one a tool opens by default
    retire = (f"registers it as retired in this same ledger (register_existing_book with inventory_channel "
              f"{getattr(ledger, 'channel_id', None)} and inventory_book_uuid {getattr(ledger, 'book_uuid', None)})")
    try:
        ledger.base_on_anchored()
        if done():
            raise MakingRefused(f"{what}another try finished this just now. Nothing was written. Ask again")
        note = ledger.get_channel_note(key)
        out = Making(ledger, client, key, requester=requester, signer=signer, parent=parent, note=note)
        if note is None:
            return out
        filed = _on_record(ledger)
        ch = note.get("channel_id")
        if not once and ch in filed and not _in_use(client, ch, filed[ch]):
            out.fresh = True
            return out
        if note["requester"] != requester and (once or ch is not None):      # said without the channel: it is not theirs
            raise MakingRefused(f"{what}this was already asked for by someone else. Nothing was made", *([ch] if ch else []))
        if ch is not None:
            why = _unfit(client, ch, filed.get(ch), me=me, parent=parent, seats=set(seats), readers={*seats, *readers})
            if why:
                way_out = ("For another channel, make a new request" if once else
                           _recorded(filed[ch]) if ch in filed else
                           "Use another name for this one" if why == OTHER_BOOK else
                           f"If nobody needs it, a person {retire}, and asks again")
                raise MakingRefused(f"{what}channel {ch} was made for this, but {why}. A person looks at channel {ch} first. "
                                    f"Nothing was written. {way_out}", ch)
            out.channel = ch
            return out
        if not _settled(client, me):
            raise MakingRefused(f"{what}a write the custodian sent is not in a block yet, and it may make this channel. Ask "
                                "again in a minute. Nothing was written")
        notes = ledger.list_channel_notes()
        others = {n.get("channel_id") for n in notes}                                # made for other requests
        loose = [c for c in range(note["since"] + 1, client.total_channels() + 1)
                 if c not in filed and c not in others and _bare(client, c, me, note.get("parent"))]
        building = bool(loose) and any(m["stage"] in ("building", "undoing") and m["baseline"] < loose[-1]
                                       for m in ledger.list_design_marks())
    except MakingRefused:
        raise
    except Exception as exc:  # noqa: BLE001 — unread is never "nothing was made"
        raise MakingRefused(f"{what}whether an earlier try made its channel could not be read ({type(exc).__name__}: "
                            f"{str(exc)[:120]}). Nothing was written. Ask again") from exc
    # what may be somebody else's is not named to this requester: the custodian finds it in the audit
    if building:
        raise MakingRefused(
            f"{what}a new channel may have been made for this, or by a namespace design that is not finished. Nothing proves "
            "which. Nothing was written. Finish or undo that design first, then ask again", *loose)
    if any(not n.get("channel_id") and n["requester"] != requester and n["since"] < loose[-1]
           and n.get("parent") == note.get("parent") for n in notes if loose):
        raise MakingRefused(
            f"{what}an earlier try stopped while it made the channel, and another request may have made it too. Nothing "
            f"proves whose it is. Nothing was written. Ask again in {int(OVER_AFTER // 60)} minutes. If it stays so, a person "
            f"looks at the channels in the audit. One who knows that nobody needs such a channel {retire}, and asks again",
            *loose)
    if loose:
        raise MakingRefused(
            f"{what}an earlier try stopped while it made the channel. It may be channel {', '.join(map(str, loose[:5]))}"
            f"{' or a later one' if len(loose) > 5 else ''}, but nothing proves it. Nothing was written. Ask again in "
            f"{int(OVER_AFTER // 60)} minutes. If it stays so, a person who knows that nobody needs "
            f"it {retire}, and asks again", *loose)
    if note["busy"] and _age(note["at"]) < OVER_AFTER:
        raise MakingRefused(f"{what}another try may still be at work. Nothing was written. Ask again in "
                            f"{int(OVER_AFTER // 60)} minutes")
    return out


def _in_use(client: Any, ch: int, filed: list) -> bool:
    """Is a book on record for `ch` that is not over? Over: retired, or given back to the pool, where a claimed channel is
    told by its writer (a release takes every writer off)."""
    states = {str(r.get("status") or "active") for r in filed} - {"retired"}
    return bool(states) and (states != {"pooled"} or bool(client.channel_actants(ch)))


def _recorded(filed: list) -> str:
    """The way out for a channel that is in use, of a key that can be used again."""
    book = next((r for r in filed if (r.get("status") or "active") == "active"), None)
    if book is None:                                             # claimed from the pool, and never recorded for the claim
        return "If nobody needs it, a person takes the writer's seat off it, and asks again"
    said = ", ".join(f"{k} {book[f]}" for k, f in (("project", "project_id"), ("purpose", "purpose")) if book.get(f))
    return f"To have that one, ask with what it is recorded with{f' ({said})' if said else ''}"


OTHER_BOOK = "it carries the id of another book"            # (no ledger record can be made for such a channel)


def _unfit(client: Any, ch: int, filed: Optional[list], *, me: str, parent: Optional[int], seats: set,
           readers: set) -> Optional[str]:
    """Why channel `ch`, which the note names, cannot be finished, or None."""
    if filed:
        return f"it is on record already ({', '.join(sorted({str(r.get('status') or 'active') for r in filed}))})"
    from content.book_id import book_uuid  # noqa: PLC0415
    if client.book_uuid_of(ch) not in (None, "", book_uuid(client.genesis_hash(), ch)):
        return OTHER_BOOK
    if client.channel_configurator(ch) != me:
        return "this custodian does not configure it any more"
    if client.channel_parent(ch) != parent:
        return "it sits somewhere else now"
    if set(client.channel_actants(ch)) - seats:
        return "somebody else can write to it"
    if set(client.channel_listeners(ch)) - readers:
        return "somebody else can read it"
    if client.is_namespace(ch):                                  # the tools record a channel before they mark it
        return "it is a namespace now"
    if not client.is_never_anchored(ch):
        return "something was filed in it"
    return None


def _bare(client: Any, ch: int, me: str, parent: Optional[int]) -> bool:
    """A channel as `create` leaves it. The note names it before anything else happens to it, so any other is not ours."""
    return (client.channel_configurator(ch) == me and client.channel_parent(ch) == parent
            and not client.book_uuid_of(ch) and not client.channel_actants(ch) and client.is_never_anchored(ch))


class Making:
    """One try's leave to make a channel. `channel`: the one an earlier try made, or None."""

    def __init__(self, ledger: Any, client: Any, key: str, *, requester: str, signer: Any, parent: Optional[int],
                 note: Optional[dict]) -> None:
        self.ledger, self.client, self.key, self.requester = ledger, client, key, requester
        self.signer, self.parent, self.note = signer, parent, note
        self.channel: Optional[int] = None
        self.fresh = note is None                # nothing of an earlier try is still open
        self.attempt = str(uuid4())
        self.since: Optional[int] = None         # set once this try's own note is in the ledger
        self.begun = 0.0

    def run(self, make: Callable[[], int]) -> int:
        """The channel: the earlier try's, or the one `make()` makes, noted before and named after."""
        if self.channel is not None:
            return self.channel
        self.begin()
        self._in_time()
        try:
            ch = int(make())
        except Exception:
            try:
                self.over()
            except Exception:  # noqa: BLE001 — the first failure is the one to report
                pass
            raise
        return self.name(ch)

    def begin(self) -> None:
        """Say in the ledger that a channel is about to be made. Of two tries at once, one gets through."""
        from physical.channel_note import NoteChanged  # noqa: PLC0415
        if self.since is not None:
            return
        self.begun = _now()
        since = int(self.client.total_channels()) if self.fresh else self.note["since"]
        try:
            self._write(since, busy=True)
        except NoteChanged as exc:
            raise MakingRefused(f"{self.key}: another try is at work on it. This one made no channel for it. Ask again "
                                "later") from exc
        self.since = since
        self._in_time()

    def _in_time(self) -> None:
        """Asked last before the channel is made: after `OVER_AFTER` another try may take this one for dead."""
        if _now() - self.begun > MAKE_WITHIN:
            try:
                self.over()
            except Exception:  # noqa: BLE001 — no channel was made; the next try waits for this one
                pass
            raise MakingRefused(f"{self.key}: this try took too long, so it made no channel. Ask again")

    def name(self, channel: int) -> int:
        """Say which channel it is, before anything else is done to it. Only this try can say it, so it tries again."""
        from physical.channel_note import NoteChanged  # noqa: PLC0415
        for left in range(NAME_TRIES - 1, -1, -1):
            try:
                self._write(self.since, busy=False, channel=int(channel))
                break
            except Exception as exc:
                if not left or isinstance(exc, NoteChanged):
                    raise RuntimeError(f"channel {channel} was made for {self.key}, but the ledger does not say so "
                                       f"({type(exc).__name__}: {str(exc)[:120]}). Its book was not recorded") from exc
        self.channel = int(channel)
        return self.channel

    def over(self) -> None:
        """This try ended and holds no channel it knows of: the next one need not wait for it."""
        self._write(self.since, busy=False)
        self.channel = None

    def _write(self, since: int, *, busy: bool, channel: Optional[int] = None) -> None:
        from physical.channel_note import build_channel_note  # noqa: PLC0415
        at = _stamp()
        new = build_channel_note(self.key, requester=self.requester, since=since, parent=self.parent, busy=busy,
                                 channel_id=channel, attempt=self.attempt, at=at)
        self.ledger.file_channel_note(new, was=self.note, signer=self.signer, committed_at=at)
        self.note = new


__all__ = ["MAKE_WITHIN", "Making", "MakingRefused", "OVER_AFTER", "keeps_notes", "look"]
