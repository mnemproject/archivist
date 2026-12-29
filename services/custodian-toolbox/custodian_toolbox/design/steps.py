"""Every step a design's job can take. A step is AT MOST ONE chain write.

Each step has three parts, run in this order by `job.advance`:

  * `holds(run, step)`: is the step's outcome already there? Read from the chain and the ledger. True: nothing is
    written.
  * `ready(run, step)`: is what the step rests on still as the plan found it? Raises `Blocked` when not.
  * `write(run, step)`: the one write.

When a write raises, `holds` is asked again: that is how a lost answer is found out, and why no write is ever sent
twice blindly. `Look` says a person has to look; `Keep` says an undo leaves something in place on purpose."""
from __future__ import annotations

import json
import os
import time
from typing import Any, Callable, Optional

from . import acts, contents
from .facts import ACTANT, Addresses, World, channel_of
from .plan import book_role, origin
from .readcache import remember


class Blocked(RuntimeError):
    """What the step rests on is not as the plan found it. Nothing was written."""


class Taken(Blocked):
    """Another design recorded the channel first: this one makes its own."""


class Look(RuntimeError):
    """It cannot be told what an earlier write made. A person looks; nothing is sent again. `op`: the change whose new
    channel it is about."""

    def __init__(self, why: str, op: Optional[str] = None) -> None:
        super().__init__(why)
        self.op = op


class InFlight(RuntimeError):
    """The custodian's key has a write that is sent and in no block yet, so nobody can say what is there. It is no `Blocked`:
    an undo must not read it as "nothing was made"."""


#: how long one call waits for such a write (a block is 6 s), and how often it asks
IN_FLIGHT_WAIT, IN_FLIGHT_EVERY = 20.0, 0.5


class Keep(RuntimeError):
    """An undo leaves this in place, and says why."""


class Run:
    """One call's view of a job: the world as it is now, the request's live leaf and the hand's seams."""

    def __init__(self, world: World, job: dict, *, request_book: Any, leaf: dict, custody: Any = None,
                 keyring_path: Optional[str] = None, save_keys: Any = None, wrap_keys: Any = None,
                 deliver_response: Any = None, replan: Any = None, now: str) -> None:
        self.w, self.job, self.plan = world, job, job["plan"]
        self.request_book, self.leaf, self.custody = request_book, leaf, custody
        self.keyring_path, self.save_keys, self.wrap_keys = keyring_path, save_keys, wrap_keys
        self.deliver_response, self.replan, self.now = deliver_response, replan, now
        self._landed = False
        self.place: tuple = (None, None)               # where a move is about to be recorded (`_new_place`)
        self.body: Optional[str] = None                # the reply, worded before the step that sends or files it
        self.client, self.stack, self.signer, self.me = world.client, world.stack, world.signer, world.me
        self.request = self.plan["request"]
        self.read_mark()

    # ---- the ledger's mark of this design (`physical.design_mark`) ----
    def read_mark(self) -> None:
        """Where the LEDGER says this job is. The request is anybody's who can write its book, and the job record is the
        caller's; only the custodian writes the ledger."""
        from physical.design_mark import stage_of  # noqa: PLC0415
        self.mark = self.w.ledger.get_design_mark(str(self.request_book.book_uuid), self.request["uuid"],
                                                  self.request["created_at"])
        self.stage = stage_of(self.mark, self.job["id"])
        self.own_mark = self.mark if self.mark is not None and self.mark["job"] == self.job["id"] else {}

    @property
    def over(self) -> bool:
        return self.stage in ("done", "undone")

    @property
    def replied(self) -> bool:
        """Does this design send a reply? (The custodian's own does not.)"""
        return self.plan_step("@request", "deliver_reply") is not None

    def new_mark(self, stage: str) -> dict:
        from physical.design_mark import build_design_mark  # noqa: PLC0415
        return build_design_mark(request_book=str(self.request_book.book_uuid), request_uuid=self.request["uuid"],
                                 request_at=self.request["created_at"], job=self.job["id"],
                                 plan_digest=self.job["plan_digest"], baseline=self.job["baseline"],
                                 sealed_ok=self.own_mark.get("sealed_ok", self.job.get("sealed_ok") is True),
                                 stage=stage, at=self.now)

    # ---- what the design made ----
    def origin(self, op: str) -> str:
        return origin(self.request["uuid"], self.job["id"], op)

    def row(self, op: str, do: str) -> dict:
        """The build's own row of a step: what the job says happened to it."""
        return next((s for s in self.job["steps"] if s["id"] == f"{op}:{do}"), {})

    def note(self, op: str, channel: int) -> None:
        self.job["made"][op] = {"channel": int(channel), "book_uuid": acts.book_id(self.client, int(channel))}

    def plan_step(self, op: str, do: str) -> Optional[dict]:
        return next((s for s in self.plan["steps"] if s["op"] == op and s["do"] == do), None)

    def parent(self, step: dict) -> Optional[int]:
        """The channel a thing is made under (None: the root)."""
        under = self.plan_step(step["op"], "create")["under"]
        return None if under is None else self.at(under)

    def at(self, place: dict) -> int:
        """The channel of a place in the plan. A made one is checked again: the job is held by the caller, and a stale
        or altered copy must never point a write at a channel this design did not make."""
        if "channel" in place:
            return int(place["channel"])
        op = place["made"]
        ch = (self.job["made"].get(op) or {}).get("channel")
        if ch is None:
            ch = self.find(op)
        if ch is None:
            raise Blocked(f"nothing was made for {op} yet")
        self.check_made(op, int(ch))
        return int(ch)

    def check_made(self, op: str, channel: int) -> None:
        filed = self.w.registrations(channel)
        others = [str(r.get("origin_request") or "") for r in filed if r.get("origin_request") != self.origin(op)]
        if others:
            why = f"channel {channel} belongs to something else, so it is not what {op} made"
            raise Taken(why) if all(o.startswith("design:") for o in others) else Blocked(why)
        if not filed and channel <= int(self.job["baseline"]):
            raise Blocked(f"channel {channel} is older than this job, so it is not what {op} made")
        if not filed and (channel in self.w.protected() or not self.client.is_never_anchored(channel)):
            raise Blocked(f"channel {channel} is in use already, so it is not what {op} made")
        # `find` looked at the notes itself; a channel that the custodian named was not looked at yet
        if not filed and self.job["made"].get(op, {}).get("named") and channel in self.requests_notes()[0]:
            raise Blocked(f"channel {channel} was made for another request, so it is not what {op} made")
        if not self.w.ours(channel):
            raise Blocked(f"channel {channel} is not this custodian's")

    def nothing_in_flight(self) -> None:
        """Wait until every write this key had sent is in a block; `InFlight` when one is not in time. Asked once a call,
        BEFORE the chain is searched for a new channel: a call that died may have sent the `create` a moment ago. The
        pool's next nonce is read first, so a write that lands in between is one the search then sees."""
        node = self.client._client
        if self._landed or not callable(getattr(node, "rpc_request", None)):       # (a chain double has no pool)
            return
        sent, until = self.client.account_next_index(self.me), time.monotonic() + IN_FLIGHT_WAIT
        while int(node.get_account_nonce(self.me)) < sent:
            if time.monotonic() >= until:
                raise InFlight("a write the custodian sent is not in a block yet, and it may be this one. Resume when it "
                               "went through")
            time.sleep(IN_FLIGHT_EVERY)
        self._landed = True

    def find(self, op: str) -> Optional[int]:
        """The channel an earlier call made for `op`, or None. The ledger says it once it is recorded. Before that, a
        channel made since this job was about to make one (`since`, saved in a call of its own), in the right place,
        ours, with no record, no commit and no book id. Another design at work beside this one may have made it: such a
        channel is as good as ours, the first to record it keeps it, and the other makes its own (`Taken`). One that
        already has a book id was taken further by someone, so a person looks."""
        filed = [r for r in self.w.made_by(self.origin(op))]
        if len({channel_of(r.get("channel_id")) for r in filed}) > 1:
            raise Look(f"the ledger has more than one book made for {op}", op)
        if filed:
            ch = channel_of(filed[0].get("channel_id"))
            self.note(op, ch)
            return ch
        since = self.row(op, "create").get("since")
        if type(since) is not int:
            return None
        self.nothing_in_flight()
        under = self.plan_step(op, "create")["under"]
        if under is not None and "made" in under and not (self.job["made"].get(under["made"])
                                                         or self.find(under["made"])):
            return None
        want = None if under is None else self.at(under)
        taken = {m["channel"] for o, m in self.job["made"].items() if o != op and m.get("channel")}
        found, further = [], []
        for ch in range(max(since, int(self.job["baseline"])) + 1, self.client.total_channels() + 1):
            if ch in taken or ch in self.w.protected() or self.w.registrations(ch) or self.client.channel_parent(ch) != want \
                    or not self.w.ours(ch) or not self.client.is_never_anchored(ch):
                continue
            (further if self.client.book_uuid_of(ch) else found).append(ch)
        if found or further:                           # read after the search: a note is there before its channel is
            self.w.reload()
            named, open_ = self.requests_notes()
            found, further = ([c for c in some if c not in named and not self.w.registrations(c)]
                              for some in (found, further))
            maybe = [c for c in found if any(n["since"] < c and n.get("parent") == want for n in open_)]
            if maybe:
                raise Look(f"channel {', '.join(map(str, maybe))} may be the one made for {op}, or one that another request "
                           "was making when it stopped. Nothing proves which. Say landed with its number if this design made "
                           "it, or not_landed", op)
        if len(found) + len(further) > 1 or further:
            raise Look(f"more than one new channel could be the one made for {op}, or one was taken further by another "
                       f"call (channels {', '.join(map(str, found + further))})", op)
        if found:
            self.note(op, found[0])
            return found[0]
        return None

    def requests_notes(self) -> tuple:
        """What the ledger, as it was last read, says of channels made for other requests (`physical.channel_note`): the ones that
        are named, and the notes of tries that may have made one and did not say which."""
        notes = self.w.ledger.list_channel_notes()
        return {n["channel_id"] for n in notes if n.get("channel_id")}, [n for n in notes if not n.get("channel_id")]

    def book_uuid(self, step: dict) -> str:
        return acts.book_id(self.client, self.at({"made": step["op"]}))

    # ---- keys ----
    def key_paths(self) -> list:
        return [self.keyring_path] if self.keyring_path else list(getattr(self.stack, "keyring_paths", None) or [])

    def in_ring(self, book: str) -> bool:
        """Does the hand hold a key of the book's OWN (never a shared default)?"""
        return str(book) in set(self.stack.keyring.book_uuids())

    def has_key(self, book: str) -> bool:
        """`in_ring`, after fetching a key that another copy of this hand made and saved. Raises when it cannot tell."""
        return self.in_ring(book) or (self.stack.find_book_key(book) is not None and self.in_ring(book))

    def persist(self, book: str) -> None:
        """Put the key in its durable home and be sure of it; raises when it is not there."""
        if self.save_keys is not None:
            self.save_keys(book)
        else:
            paths = self.key_paths()
            if not paths:
                raise Blocked("this hand has nowhere to keep a new key")
            acts.save_key(self.stack, paths)
        if not self.is_saved(book):
            raise RuntimeError("the new key did not read back from where it is kept")

    def is_saved(self, book: str) -> bool:
        if not self.has_key(book):
            return False
        if self.save_keys is not None:
            return True                                # `persist` raised unless its durable home took it
        from content.keyring import KeyRing  # noqa: PLC0415
        for p in self.key_paths():
            p = os.path.expanduser(p)
            if not os.path.exists(p):
                return False
            ring = KeyRing.load(p)
            if str(book) not in ring.book_uuids() or ring.key_for(book) != self.stack.keyring.key_for(book):
                return False
        return bool(self.key_paths())

    def is_escrowed(self, book: str) -> bool:
        """Is this key's sealed copy in the custodian's escrow home? True where the archive keeps no escrow."""
        if not getattr(self.stack, "escrow", None):
            return True
        if self.stack.escrow_home() is None:
            return False
        held = self.stack._escrow_holds(book)
        if held is not None and self.in_ring(book) and held != self.stack.keyring.key_for(book):
            raise Blocked("the escrow holds another key for the new book than this hand does. Nothing was changed: "
                          "compare them with ops/keyring-escrow.py check")
        return held is not None

    # ---- preconditions ----
    def same_places(self, step: dict) -> None:
        """Every namespace the step rests on is where, and as, the plan found it."""
        for ch in step.get("rests") or ():
            was, now = self.plan["facts"]["places"][str(ch)], self.w.place(int(ch))
            if was != now:
                what = ", ".join(k for k in was if was[k] != now[k])
                raise Blocked(f"{was['path']} (channel {ch}) changed since the plan was approved ({what})")

    def same_seats(self, step: dict) -> None:
        """A move with contents copies seats, so the old namespaces must still have exactly the ones the plan read: one taken
        away since is never given back by the copy, and a new one is never lost."""
        for ch in step.get("as_was") or ():
            facts, reg = self.plan["facts"]["touched"], self.w.namespace(int(ch))
            if reg is not None and reg.get("display") != facts[str(ch)]["display"]:
                raise Blocked(f"the name shown for {reg['path']} changed since the plan was approved, and it was to go along. Undo "
                              "this design and plan it again")
            was, now = facts[f"seats:{ch}"], contents.seats_on(self.w, int(ch))
            if was != now:
                raise Blocked(f"the seats on {place_name(self, int(ch))} (channel {ch}) changed since the plan was approved, and "
                              "they were to go along. Undo this design and plan it again")
            for s in self.plan["steps"]:
                if s.get("copies") == ch and s["group"] == step["group"] and self.w.seat_ends(s["address"], int(ch)):
                    raise Blocked(f"{s['address']}'s seat on {place_name(self, int(ch))} got an end date since the plan was "
                                  "approved, and the end date would not go along. Undo this design and plan it again")

    def empty(self, channel: int) -> None:
        inside, kids = self.w.inside(channel), self.client.namespace_child_count(channel)
        if inside or kids:
            raise Blocked(f"channel {channel} is not empty: the ledger has {len(inside)} thing(s) in it and the chain "
                          f"{kids}")


def request_type_current(book: Any) -> bool:
    """Would filing a request in this book write nothing but the request? (An older book first takes a type upgrade,
    which is an anchor of its own.)"""
    from content.book_local_types import TYPE_ABSENT, TYPE_STALE, local_type_state  # noqa: PLC0415
    from physical.requests import REQUEST_LOCAL_TYPE  # noqa: PLC0415
    tree = getattr(book, "_tree", None)
    if tree is None:                                   # a stand-in book: it has no types to upgrade
        return True
    return local_type_state(tree, REQUEST_LOCAL_TYPE, key=book.key) not in (TYPE_ABSENT, TYPE_STALE)


def open_namespace_book(w: World, channel: int) -> Any:
    """Namespace `channel`'s own book, at the root the chain anchored."""
    from ..tools.governance import _namespace_book_of  # noqa: PLC0415
    book, _reg = _namespace_book_of(w.stack, w.ledger, channel)
    remember(book).base_on_anchored()
    return book


# ---- the request ------------------------------------------------------------------------------------------

def design_leaf(book: Any, request: dict) -> dict:
    """The live leaf while it still is this design's request, else `{}`. Its requester can file anything in its place: another
    kind, another design, something nobody can read, or a leaf no book would take again. An undo needs no request, and writes
    nothing over one that is not its own. A read that FAILED raises: it says nothing about the request."""
    from content.crypto import DecryptionError  # noqa: PLC0415
    from content.store import ContentMissing  # noqa: PLC0415
    book.base_on_anchored()                            # a book just opened holds nothing yet, and nothing is no answer
    tree, path = book._tree, book._request_leaf_path(request["uuid"], request["created_at"])
    if not tree.has_path(path):
        return {}
    try:
        data = bytes(tree.retrieve(path, key=book.key))
    except (DecryptionError, ContentMissing):          # sealed for somebody else, or named and never uploaded
        return {}
    try:
        leaf = json.loads(data)
        return leaf if _is_ours(leaf, request) and _can_be_filed(book, leaf) else {}
    except (ValueError, TypeError, AttributeError, RecursionError):    # no JSON, or no request
        return {}


def _is_ours(leaf: Any, request: dict) -> bool:
    from . import contract  # noqa: PLC0415
    result = leaf.get("result") or {}
    return leaf.get("kind") == contract.KIND and leaf.get("uuid") == request["uuid"] \
        and leaf.get("created_at") == request["created_at"] \
        and (leaf.get("params") or {}).get("digest") == request["design_digest"] \
        and isinstance(result, dict) and isinstance(result.get("design_job") or {}, dict)


def _can_be_filed(book: Any, leaf: dict) -> bool:
    """Would the book take this leaf again, as every write on a request must? Raises ValueError when not."""
    from content.book_local_types import book_local_resolver  # noqa: PLC0415
    from content.schema import validate_yobj  # noqa: PLC0415
    from physical.requests import REQUEST_YTYPE  # noqa: PLC0415
    if leaf.get("ytype") != REQUEST_YTYPE:
        return False
    if request_type_current(book):                     # else the first write brings the type up to date, and this is asked again
        validate_yobj(json.loads(json.dumps(leaf)), strict=True, require_schema=True,
                      load=book_local_resolver(book._tree, key=book.key))
    return True


def _still_ours(run: Run, base: dict) -> None:
    """The leaf a write is built from, read again at the root it is pinned to."""
    from physical.inventory import RequestChangedConcurrently  # noqa: PLC0415
    try:
        ours = _is_ours(base, run.request)
    except (TypeError, AttributeError):
        ours = False
    if not ours:
        raise RequestChangedConcurrently("the request became another one while it was written; read it again")


def _claimed(run: Run, leaf: Optional[dict] = None) -> dict:
    return ((run.leaf if leaf is None else leaf).get("result") or {}).get("design_job") or {}


def claimed_by(run: Run, leaf: Optional[dict] = None) -> bool:
    """Does the request's leaf (the live one) carry THIS job's claim: its id, the approved plan and where the chain
    stood?"""
    by = _claimed(run, leaf)
    return by.get("id") == run.job["id"] and by.get("plan_digest") == run.job["plan_digest"] \
        and by.get("baseline") == run.job["baseline"]


def mark_is(stage: str) -> Callable:
    return lambda run, step: run.stage == stage


def marks(stage: str) -> Callable:
    """The one write that moves this design's mark in the ledger."""
    def write(run: Run, step: dict) -> int:
        return int(run.w.ledger.file_design_mark(run.new_mark(stage), signer=run.signer, committed_at=run.now))
    return write


def may_go_on(run: Run, step: dict) -> None:
    """Does the ledger, and for a build the request too, still let this record of the job write? Asked before every step
    of a design that is not over."""
    do, stage = step["do"], run.stage
    if run.own_mark and (run.own_mark["plan_digest"], run.own_mark["baseline"]) != (run.job["plan_digest"], run.job["baseline"]):
        raise Blocked("this record is not the one the ledger's mark of this design was made for")
    if do == "undo_begin":
        _undo_may_begin(run)
        return
    if step.get("undo"):
        if stage != "undoing":
            raise Blocked("the ledger does not say that this design is being undone")
        if do == "close_request":
            raise Blocked("the ledger does not say yet that this design is over")
        return
    if stage == "undoing":
        raise Blocked("this design is being undone, and this record is from before that: use the newer one")
    if do == "close_request":
        raise Blocked("the ledger does not say yet that this design is over")
    if do == "over" and run.replied:                   # the reply is out: whatever became of the request since, it is over
        if stage != "answering":
            raise Blocked("the ledger does not say that this design's reply was sent")
        return
    if not run.leaf:                                   # another kind, another design, or nothing anybody can read
        raise Blocked("the request became another one after this design was approved")
    if do in ("claim", "request_type"):
        return
    if do != "begin" and stage is None:
        raise Blocked("the ledger has no mark of this design")
    if not claimed_by(run):
        raise Blocked("the request is not claimed by this job")
    if run.leaf.get("requester") != run.request["requester"] or \
            (run.leaf.get("params") or {}).get("digest") != run.request["design_digest"]:
        raise Blocked("the request was changed after this design was approved")
    if run.leaf.get("status") != "in_progress":
        raise Blocked(f"the request is {run.leaf.get('status')} now")


def _undo_may_begin(run: Run) -> None:
    """Whatever became of the request, what this job made can be undone; but a design that may be answered as done only on
    the custodian's word that it was not."""
    if run.stage is None and (run.row("@request", "begin").get("state") in ("done", "skipped") or any(
            str(r.get("origin_request") or "").startswith(run.origin("")) for r in run.w.books)):
        raise Blocked("this design began, and the ledger does not show its mark: is this the right request book and ledger?")
    if run.stage is None and not claimed_by(run) \
            and run.row("@request", "claim").get("state") not in ("done", "skipped"):
        raise Blocked("this job never claimed the request, so it made nothing: decline the request instead")
    if run.stage == "answering" and not run.job.get("not_sent"):
        raise Look("the reply that this design is done may be out already. Say not_landed if you know that it was not "
                   "sent, and the undo goes on; say landed if it was, and the design stays built")


#: what a write answers when it did something else that had to come first (its own one write): the step is still to do
AGAIN = object()


def _type_first(write: Callable) -> Callable:
    """A record of a newer type would upgrade the type in an anchor of its own: that is this call's one write then."""
    def first(run: Run, step: dict) -> Any:
        if not request_type_current(run.request_book):
            _type_write(run, step)
            return AGAIN
        return write(run, step)
    return first


def _claim_holds(run: Run, step: dict) -> bool:
    by = _claimed(run)
    if by and by.get("id") != run.job["id"]:
        raise Blocked("another job already works on this request")
    return claimed_by(run) and run.leaf.get("status") in ("in_progress", "closed")


def _claim_ready(run: Run, step: dict) -> None:
    if run.leaf.get("status") not in ("pending", "in_progress"):
        raise Blocked(f"the request was answered already (it is {run.leaf.get('status')}), so nothing is built for it")
    if run.stage is not None:
        raise Blocked("this job began already, and this record is from before that: use the newer one")
    if run.mark is not None and run.mark["stage"] not in ("done", "undone"):
        raise Blocked("another job of this request is not over yet: finish or undo that one first")
    if not request_type_current(run.request_book):
        raise Blocked("the request book's record type is not up to date")
    if run.replan is not None:
        why = run.replan()
        if why:
            raise Blocked(why)


def _say_on_request(run: Run, claim: dict) -> None:
    """Write this design's claim on a request that is in progress already. The request book tries again when the root
    moved, and tells another writer's change by the status, which does not change here: so the record it would write
    again is looked at first, and one that already says this (our own write, its answer lost) is not written twice."""
    from physical.inventory import RequestChangedConcurrently  # noqa: PLC0415
    seen = _claimed(run)

    def say(base: dict) -> dict:
        _still_ours(run, base)
        now = (base.get("result") or {}).get("design_job") or {}
        if now != seen:
            raise RequestChangedConcurrently("the request's design claim changed while it was written; read it again")
        return {**base, "result": {**(base.get("result") or {}), "design_job": claim}}
    run.request_book.file_answer(run.leaf, say, signer=run.signer, committed_at=run.now, expect_status="in_progress")


def _claim_write(run: Run, step: dict) -> None:
    claim = {"id": run.job["id"], "plan_digest": run.job["plan_digest"], "baseline": run.job["baseline"]}
    if run.leaf.get("status") == "in_progress":
        _say_on_request(run, claim)
        return
    run.request_book.base_on_anchored()                # planning again took a while: never mark another request
    if design_leaf(run.request_book, run.request) != run.leaf:
        raise Blocked("the request changed while the design was planned again")
    run.request_book.update_request_status(
        run.request["uuid"], "in_progress", created_at=run.request["created_at"], signer=run.signer,
        committed_at=run.now, result={"design_job": claim}, expect_status=run.leaf.get("status"))


def _type_write(run: Run, step: dict) -> None:
    run.request_book.ensure_request_type(signer=run.signer, committed_at=run.now)


# ---- before the reply ----

#: build steps with no outcome of their own to read, or one that is over by the time the reply is sent
_NOT_READ_AGAIN = ("request_type", "claim", "begin", "note_hand", "seat_hand", "answer_begin", "deliver_reply", "over",
                   "close_request")


def _still_there(run: Run, step: dict) -> bool:
    if step["do"] == "mint":                           # asked to save again it would always answer no (`_mint_holds`)
        book = run.book_uuid(step)
        return run.is_saved(book) and run.is_escrowed(book)
    return bool(ACTS[step["do"]][0](run, step))


def _all_there(run: Run, step: dict) -> None:
    """Everything the reply is about to call done is read once more. What is missing goes back to `todo`, so a Resume
    does it (with its own checks); nothing is ever reported from the job record alone."""
    gone = {s["at"].get("channel") for s in run.plan["steps"] if s["do"] == "unplace"}
    missing, why = [], None
    for s in run.plan["steps"]:
        if s["do"] in _NOT_READ_AGAIN or (s["do"] == "write_children" and s["at"].get("channel") in gone) \
                or "copies" in s:                      # a copied seat somebody took away since was taken away on purpose
            continue
        try:
            if not _still_there(run, s):
                missing.append(s)
        except (Blocked, Keep) as exc:
            why = why or f"{s['id']}: {exc}"
    for s in missing:
        for r in run.job["steps"]:                     # a list is written under its own temporary seat: all three again
            if r["id"] == s["id"] or (s["do"] == "write_children" and r["op"] == s["op"]):
                r["state"] = "todo"
                for k in ("tried", "ours", "lost", "since", "said"):
                    r.pop(k, None)
    if missing:
        raise Blocked("no reply was sent, because this is not there (any more): "
                      + "; ".join(s["text"] for s in missing[:5]) + ". A resume does it again")
    if why:
        raise Blocked(f"no reply was sent: {why}")


def _begin_ready(run: Run, step: dict) -> None:
    others = run.w.other_ledger_writers()              # everything after this rests on what the ledger says
    if others:
        raise Blocked(f"somebody besides the custodian can write the ledger: {', '.join(others)}")


def _over_ready(run: Run, step: dict) -> None:
    """The custodian's own design sends no reply, so what it is called done for is read again here."""
    if not step.get("undo") and not run.replied:
        _all_there(run, step)


# ---- making -----------------------------------------------------------------------------------------------

def _create_holds(run: Run, step: dict) -> bool:
    op = step["op"]
    made = run.job["made"].get(op) or {}
    if made.get("channel") is None:
        return run.find(op) is not None
    ch = int(made["channel"])
    if not made.get("named") and not run.w.registrations(ch) and run.client.book_uuid_of(ch):
        run.job["made"].pop(op)
        raise Look(f"channel {ch} was taken further already, and nothing shows that {op} made it", op)
    try:                                               # named by an earlier call, or by the custodian after a look
        run.note(op, _made(run, step))
    except Blocked:
        run.job["made"].pop(op, None)
        raise
    return True


def _create_ready(run: Run, step: dict) -> None:
    filed = run.plan_step(step["op"], "file_book")
    if filed["kind"] == "namespace" and run.w.namespaces_at(filed["path"]):
        raise Blocked(f"{filed['path']} was made by someone else since the plan was approved")


def _create_write(run: Run, step: dict) -> None:
    parent = run.parent(step)
    ch = (run.client.create_channel(run.me, signer=run.signer) if parent is None else
          run.client.create_channel_under(parent, run.me, signer=run.signer))
    run.note(step["op"], ch)


def _made(run: Run, step: dict) -> int:
    ch = run.at({"made": step["op"]})
    if run.client.channel_parent(ch) != run.parent(step):
        raise Blocked(f"channel {ch} is not where this design made it")
    return ch


def _bound(run: Run, step: dict) -> int:
    ch = _made(run, step)
    if run.client.book_uuid_of(ch) != acts.book_id(run.client, ch):
        raise Blocked(f"channel {ch} has no book id yet")
    return ch


def _keyed(run: Run, step: dict) -> int:
    """Nothing that depends on a new key runs before the key is durably saved."""
    ch = _bound(run, step)
    if not run.is_saved(run.book_uuid(step)):
        raise Blocked("the new book's key is not saved yet")
    return ch


def _book_ready(run: Run, step: dict) -> None:
    ch = _keyed(run, step)
    if step["kind"] == "namespace" and (run.client.channel_actants(ch) or run.client.channel_listeners(ch)):
        raise Look(f"somebody is seated on channel {ch}, which is to become {step['path']}: take the seat off first")


def _bind_holds(run: Run, step: dict) -> bool:
    ch = _made(run, step)
    have = run.client.book_uuid_of(ch)
    if have and have != run.book_uuid(step):
        raise Blocked(f"channel {ch} already has another book id")
    return bool(have)


def _mint_holds(run: Run, step: dict) -> bool:
    """With the hand's own `save_keys` there is nothing to read back, so it is asked to save again (it may be asked any
    number of times), except once the request is answered."""
    book = run.book_uuid(step)
    return run.is_saved(book) and run.is_escrowed(book) and (run.save_keys is None
                                                             or run.leaf.get("status") == "closed")


def _mint_write(run: Run, step: dict) -> int:
    """Mint once, save, and be sure. The mint takes the key the book already has, from the saved keyring or the escrow; a
    key the hand holds but its durable home lacks is saved again, never replaced: something may already be sealed under it."""
    book, ch, held = run.book_uuid(step), run.at({"made": step["op"]}), run.has_key(run.book_uuid(step))
    if not held:
        if run.w.registrations(ch) or not run.client.is_never_anchored(ch):
            raise Look(f"channel {ch} is already in use, but no key for it is in the keyring or the escrow: find the key, "
                       f"never make another")
        run.stack.mint_book_key(book)                  # its escrow copy is filed first, in its one commit, or it raises
        run.persist(book)
        return step["writes"]
    filed = not run.is_escrowed(book)
    if filed and run.stack.settle_escrow(book, run.stack.keyring.key_for(book), converge=True) != \
            run.stack.keyring.key_for(book):
        raise Blocked("another copy of this hand filed another key for the new book: look at it before going on")
    run.persist(book)
    return int(filed)


def _custody_holds(run: Run, step: dict) -> bool:
    from content.credential import build_credential  # noqa: PLC0415
    if run.custody is None:
        raise Blocked("this call names no custody book, and the plan records keys in one")
    cred = build_credential("encryption_key", name=f"enckey-{run.book_uuid(step)}")
    run.custody.base_on_anchored()
    try:
        run.custody.get_asset(cred["uuid"])
    except KeyError:
        return False
    return True


def _book_filed(run: Run, step: dict) -> bool:
    ch = run.at({"made": step["op"]})
    reg = run.w.book(ch)
    return reg is not None and reg.get("origin_request") == run.origin(step["op"])


def _book_record(run: Run, step: dict, *, status: str = "active") -> dict:
    ch, book, parent = run.at({"made": step["op"]}), run.book_uuid(step), run.parent(step)
    who, src = run.request["requester"], run.origin(step["op"])
    if step["kind"] == "namespace":
        return acts.namespace_book_record(book, ch, step["path"], parent=parent, origin=src, requester=who,
                                          status=status)
    from physical.app_registry import build_book_registration  # noqa: PLC0415
    return build_book_registration(book, ch, None, purpose=step["purpose"], status=status, name=step["name"],
                                   origin_request=src, origin_requester=who, namespace_channel=parent,
                                   role=book_role(step["purpose"]))


def _namespace_ready(run: Run, step: dict) -> None:
    """The ledger never calls a thing a namespace, or sealed, that the chain does not."""
    ch = _keyed(run, step)
    if not run.client.is_namespace(ch) or run.client.is_sealed(ch) != bool(step["sealed"]):
        raise Blocked(f"channel {ch} is not on the chain what the design says of it (a namespace"
                      f"{', sealed' if step['sealed'] else ', not sealed'})")


def _file_namespace_write(run: Run, step: dict) -> None:
    ch = run.at({"made": step["op"]})
    run.w.ledger.file_namespace_registration_once(acts.namespace_record(
        ch, run.book_uuid(step), step["path"], parent=run.parent(step), sealed=step["sealed"],
        origin=run.origin(step["op"]), requester=run.request["requester"], display=step.get("display"),
        created_at=run.now), signer=run.signer, committed_at=run.now)


# ---- moving -----------------------------------------------------------------------------------------------

def _ours(run: Run, op: str, do: str, other: str) -> None:
    """Before an undo takes something back: did this design do it? Only what a call of this job saw land is surely its
    own. One that was tried and then found done may be somebody else's, so a person says whose it is."""
    row = run.row(op, do)
    if row.get("ours") or row.get("said"):             # (an undo asks only about what is there: that bears `said` out)
        return
    if row.get("theirs"):
        raise Keep("somebody else moved it")
    if row.get("tried") and do in ("unplace", "unmark"):
        raise Look("the retirement stopped half way, and this record does not show whether the design or somebody else took "
                   "it out of the tree. The ledger has no record for such a namespace, so it cannot stay like this: say "
                   "landed, and it is put back")
    if row.get("tried"):
        raise Look("it is there, but this record does not show whether the design or somebody else did it. Say landed if "
                   "the design did (it is taken back), or not_landed if somebody else did (it stays)")
    raise Keep(other)


def _to(run: Run, step: dict) -> Optional[int]:
    return None if step["to"] is None else run.at(step["to"])


def _under_base(run: Run, ch: int) -> None:
    """What the design changes is still under its base: elsewhere the requester may have no say."""
    base = run.plan["base"]["channel"]
    if base is not None and base not in run.w.spine(ch):
        raise Blocked(f"channel {ch} is no longer under {run.plan['base']['path']}")


def _place_ready(run: Run, step: dict) -> None:
    ch, to = run.at(step["at"]), _to(run, step)
    _under_base(run, ch)
    if run.w.frozen(step["was"]):
        raise Blocked(f"channel {ch} is in {run.w.frozen(step['was'])}, which is archived")
    now = run.client.channel_parent(ch)
    if now != step["was"]:
        raise Blocked(f"channel {ch} was moved since the plan was approved")
    if not run.w.ours(ch):
        raise Blocked(f"channel {ch} is not this custodian's to change")
    why = run.w.protected_refusal(ch)
    if why:
        raise Blocked(why)
    if step.get("empty"):
        run.empty(ch)
    elif any(c is not None and run.w.sealed_over(c) for c in (now, to)):
        raise Blocked("a namespace was sealed since the plan was approved, and no book is moved into or out of a sealed one")
    if step.get("governors") is not None and run.w.governors(to) != step["governors"]:
        raise Blocked("who governs the new place changed since the plan was approved")


def not_there(run: Run, step: dict) -> str:
    """What the chain shows instead of a seat, a move or a retirement that a person said had landed."""
    ch = run.at(step["at"])
    if step["do"] == "seat":
        return f"{step['address']} holds no such seat on channel {ch}"
    now = run.client.channel_parent(ch)
    return f"channel {ch} is {'' if now is None else 'in '}{place_name(run, now)}"


def _place_write(run: Run, step: dict) -> None:
    run.client.set_channel_parent(run.at(step["at"]), _to(run, step), signer=run.signer)


def follows_chain(run: Run, step: dict) -> bool:
    """Does this undo step record a moved thing where the CHAIN has it, because the undo leaves it there? So once the design
    was about to move it, whoever then did: also when the build was stopped before it had recorded it."""
    back = next((u for u in run.job.get("undo") or () if u["op"] == step["op"] and u["do"] == "put_back"), None)
    row = run.row(step["op"], "place")
    return bool(step.get("undo") and step["do"] in ("refile_book", "refile_namespace") and back and back.get("kept")
                and any(row.get(k) for k in ("ours", "tried", "said", "theirs")))


def _under(above: Optional[dict], path: str) -> str:
    """The path a namespace has under the namespace the ledger calls `above` (None: the root)."""
    return f"{'' if above is None else above['path'].rstrip('/')}/{path.rsplit('/', 1)[1]}"


def place_name(run: Run, channel: Optional[int]) -> str:
    if channel is None:
        return "outside the tree"
    reg = run.w.namespace(channel)
    return reg["path"] if reg else f"channel {channel}, which the ledger does not know"


class RecordFirst(RuntimeError):
    """A namespace's own book is recorded after the namespace itself, and that record is behind the chain (again)."""


def _new_place(run: Run, step: dict) -> tuple:
    """`(parent, path)` a move is recorded with; `path` is a namespace's own. Where the undo leaves the thing, both come from
    the chain and the ledger's own path of that parent, never from a guess."""
    if not follows_chain(run, step):
        to, path = _to(run, step), step.get("path")
        if step.get("undo") and path and to is not None and run.w.namespace(to):
            path = _under(run.w.namespace(to), path)   # its old parent may have stayed where the design moved it
        return to, path
    ch = run.at(step["at"])
    here, own = run.client.channel_parent(ch), run.w.namespace(ch)
    a_namespace = run.plan_step(step["op"], "refile_namespace") is not None
    reg = own if step["do"] == "refile_namespace" else run.w.book(ch)
    if reg is None or (a_namespace and own is None):
        raise Keep("the ledger has it retired, so there is no place to record")
    has = channel_of(reg.get("parent_channel" if step["do"] == "refile_namespace" else "namespace_channel"))
    if here is None:
        if has is None:
            return None, reg.get("path")
        raise Blocked(f"the chain has channel {ch} outside the tree, and the ledger has it in {place_name(run, has)}: put it "
                      "in a namespace, then resume")
    above = run.w.namespace(here)
    if above is None or not run.client.is_namespace(here):
        raise Blocked(f"the chain has channel {ch} under channel {here}, which is no namespace the ledger knows: put it in "
                      "one, then resume")
    if not a_namespace:
        return here, None
    path = _under(above, own["path"])
    if (own["path"], channel_of(own.get("parent_channel"))) == (path, here):
        return here, path                              # nothing to say anew, whatever became of the places above
    why = run.w.disagreement(here)
    if why:
        raise Blocked(f"channel {ch} is under {above['path']} on the chain, and its path cannot be told: {why}")
    if any(channel_of(n.get("channel_id")) != ch for n in run.w.namespaces_at(path)):
        raise Blocked(f"the chain has channel {ch} under {above['path']}, and the ledger has another namespace at {path}")
    if own["path"] != path and any(run.w.namespace(c) for c in run.w.inside(ch)):
        raise Keep(f"the ledger has namespaces under {own['path']}, whose paths no single write can change, so its record "
                   "stays as it was")
    if step["do"] == "refile_book":
        raise RecordFirst("it was moved again meanwhile, so the namespace's own record goes first")
    return here, path


def _refile_book_holds(run: Run, step: dict) -> bool:
    run.place = to, _path = _new_place(run, step)
    reg = run.w.book(run.at(step["at"]))
    return reg is not None and channel_of(reg.get("namespace_channel")) == to


def _on_chain_first(run: Run, step: dict) -> None:
    run.place = _new_place(run, step)
    _still_on_chain(run, step)


def _still_on_chain(run: Run, step: dict) -> tuple:
    """The place to record, once the chain, read again, still has the thing there."""
    ch = run.at(step["at"])
    if run.client.channel_parent(ch) != run.place[0]:
        raise Blocked(f"channel {ch} is not in its new place on the chain")
    return run.place


def _refile_book_write(run: Run, step: dict) -> None:
    reg = run.w.book(run.at(step["at"]))
    if reg is None:
        raise Blocked("the ledger no longer has this book")
    to, _path = _still_on_chain(run, step)
    new = acts.book_record_like(reg, namespace_channel=to, role=step["role"] if to is not None else None)
    run.w.ledger.file_book_registration_once(new, replaces=reg, signer=run.signer, committed_at=run.now)


def _refile_namespace_holds(run: Run, step: dict) -> bool:
    run.place = to, path = _new_place(run, step)
    reg = run.w.namespace(run.at(step["at"]))
    return reg is not None and reg.get("path") == path and channel_of(reg.get("parent_channel")) == to


def _refile_namespace_write(run: Run, step: dict) -> None:
    reg = run.w.namespace(run.at(step["at"]))
    if reg is None:
        raise Blocked("the ledger no longer has this namespace")
    to, path = _still_on_chain(run, step)
    run.w.ledger.file_namespace_registration_once(
        acts.namespace_record_like(reg, path=path, parent_channel=to), signer=run.signer, committed_at=run.now)


def _project(run: Run, step: dict) -> dict:
    from physical.app_registry import project_id_of  # noqa: PLC0415
    found = [p for p in run.w.ledger.list_projects() if project_id_of(p) == step["project"]
             and (p.get("status") or "active") == "active"]
    if len(found) != 1:
        why = f"project {step['project']} has {len(found)} active records in the ledger"
        raise Keep(why) if step.get("undo") else Blocked(why)
    return found[0]


def _refile_project_ready(run: Run, step: dict) -> None:
    now, was = channel_of(_project(run, step).get("namespace_channel")), step["was"]
    if step.get("undo"):
        if now != run.at(was):
            raise Keep(f"project {step['project']} was recorded somewhere else since")
        old = _to(run, step)                           # a book that somebody took elsewhere does not hold it here
        if not stands(run, old) or any(s["do"] == "place" and s.get("group") == step["group"] and s["was"] == old
                                       and run.client.channel_parent(run.at(s["at"])) == now for s in run.plan["steps"]):
            raise Keep(f"what project {step['project']} was with was not moved back, so it stays there too")
    elif now != was:
        raise Blocked(f"project {step['project']} was recorded somewhere else since the plan was approved")


def _refile_project_write(run: Run, step: dict) -> None:
    run.w.ledger.file_project_once(acts.project_record_like(_project(run, step), namespace_channel=_to(run, step)),
                                   signer=run.signer, committed_at=run.now)


# ---- the namespaces' own books ----------------------------------------------------------------------------

def _dropped(run: Run, step: dict) -> bool:
    """In an undo: is this a namespace the design made that is about to be retired? Its list needs no change."""
    if not step.get("undo") or "made" not in step["at"]:
        return False
    try:
        ch = run.at(step["at"])
    except Blocked:
        return True
    # one that a project was recorded in stays (`_drop_ready`), so its list has to be right
    return run.w.namespace(ch) is None or not (run.w.inside(ch) or run.w.projects_in(ch))


def _hand_on(run: Run, step: dict) -> bool:
    return run.me in run.client.channel_actants(run.at(step["at"]))


def _list_opens(run: Run, step: dict) -> None:
    """An undo goes on without a namespace's own list when this hand has no key for that book."""
    if not step.get("undo"):
        return
    try:
        run.stack.key_for(acts.book_id(run.client, run.at(step["at"])))
    except KeyError:
        raise Keep("this hand has no key for that namespace's own book, so its list stays as it is") from None


def _seat_hand_holds(run: Run, step: dict) -> bool:
    if _dropped(run, step):
        return True
    if _hand_on(run, step):                            # it was off when the plan was made: an earlier call's seat
        run.row(step["op"], "seat_hand").pop("late", None)
        if is_noted(run, step["op"]):
            if note_is_open(run, step):
                _open(run, run.at(step["at"]))
        else:
            _open(run, run.at(step["at"]))
        return True
    return _nothing_to_list(run, step)                 # then no seat is needed


def _nothing_to_list(run: Run, step: dict) -> bool:
    return _children_holds(run, next(s for s in _group(run, step) if s["do"] == "write_children"))


# On EVERY namespace an open note in the ledger goes before the seat and is closed after it (`physical.temporary_seat`,
# `governance._seated_on_namespace`): without one, a seat an abandoned design left on looks given on purpose. A plan from
# before that has no note steps for a namespace that is not sealed, and is built and undone as it is.
# A SEALED namespace: the custodian takes a seat there only to list a new book, on a person's approval of this very design
# (`design_start(sealed_namespace_ok=True)`), and a seat it happens to hold is no approval.

def _my_note(run: Run, ch: int) -> Optional[dict]:
    from physical.temporary_seat import temporary_seat_uuid  # noqa: PLC0415
    mine = temporary_seat_uuid(ch, run.me, run.request["uuid"])
    return next((n for n in run.w.left_behind(ch)[0] if n.get("uuid") == mine), None)


def note_is_open(run: Run, step: dict) -> bool:
    return _my_note(run, run.at(step["at"])) is not None


def is_noted(run: Run, op: str) -> bool:
    """Does this group's seat go with a note? Then the seat is this job's only while the note is open."""
    return run.plan_step(op, "note_hand") is not None


def seat_in_undo(run: Run, op: str) -> bool:
    """May an undo take this group's seat too? With a note only where the plan says so: not on a sealed namespace, nor
    in a plan from before every seat was noted."""
    note = run.plan_step(op, "note_hand")
    return note is None or note.get("in_undo") is True


def _late(run: Run, step: dict) -> bool:
    """Was a seat asked for whose answer was lost, and never seen since? It may still land, so its note stays open for the
    next approved write to find."""
    return bool(run.row(step["op"], "seat_hand").get("late"))


def _note_hand_holds(run: Run, step: dict) -> bool:
    if _dropped(run, step):
        return True
    if note_is_open(run, step):
        return True
    if _hand_on(run, step):                            # with no note at all it was given on purpose since the plan: it stays
        return not run.w.left_behind(run.at(step["at"]))[0]
    return _nothing_to_list(run, step)


def _note_hand_write(run: Run, step: dict) -> None:
    from physical.temporary_seat import build_temporary_seat  # noqa: PLC0415
    run.w.ledger.file_temporary_seats([build_temporary_seat(run.at(step["at"]), run.me, "open", at=run.now,
                                                            request_uuid=run.request["uuid"])],
                                      signer=run.signer, committed_at=run.now)


def _close_note_holds(run: Run, step: dict) -> bool:
    try:
        return _late(run, step) or not note_is_open(run, step)
    except Blocked:
        return True                                    # an undo: the namespace was never made


def _close_note_write(run: Run, step: dict) -> None:
    """This design's note and the ones that were open before it. A newer one is another run's, whose seat may be coming; and
    while a seat is on, it is another run's, so every note but this design's stays for it."""
    from physical.temporary_seat import closed  # noqa: PLC0415
    ch = run.at(step["at"])
    own, on = _my_note(run, ch), run.me in run.client.channel_actants(ch)
    run.w.ledger.file_temporary_seats([closed(n, at=run.now) for n in run.w.left_behind(ch)[0]
                                       if n["uuid"] == own["uuid"] or (not on and str(n.get("at")) <= str(own["at"]))],
                                      signer=run.signer, committed_at=run.now)


def _sealed_ready(run: Run, step: dict) -> None:
    ch = run.at(step["at"])
    if step.get("undo") or not run.w.sealed_over(ch):
        return
    if not run.plan_step(step["op"], "write_children")["sealed"]:
        raise Blocked(f"channel {ch} was sealed since the plan was approved, so nobody approved writing there")
    if run.own_mark.get("sealed_ok") is not True:      # what the ledger says was approved, not the caller's record
        raise Blocked(f"channel {ch} is a sealed namespace, or under one, and nobody approved writing there for this design")


def _children_ready(run: Run, step: dict) -> None:
    _sealed_ready(run, step)
    if run.w.sealed_over(run.at(step["at"])):
        _book, _put, drop = _children(run, step)
        if drop or any("made" not in c for c in step["channels"]):
            raise Blocked("in a sealed namespace the custodian only lists a new book: nothing is moved or taken off its list")


def _group(run: Run, step: dict) -> list:
    rows = run.job["undo"] if step.get("undo") else run.plan["steps"]
    return [s for s in rows if s["op"] == step["op"]]


def _open(run: Run, ch: int) -> None:
    if ch not in run.job["open_seats"]:
        run.job["open_seats"].append(ch)


def _seat_hand_write(run: Run, step: dict) -> None:
    ch = run.at(step["at"])
    if not run.w.ours(ch):
        raise Blocked(f"channel {ch} is not this custodian's to change")
    _open(run, ch)
    run.client.add_actant(ch, run.me, signer=run.signer)


def _unseat_hand_holds(run: Run, step: dict) -> bool:
    try:
        ch = run.at(step["at"])
    except Blocked:
        return True
    if run.me in run.client.channel_actants(ch):
        return is_noted(run, step["op"]) and not note_is_open(run, step)     # no note of this job: given on purpose, it stays
    run.job["open_seats"] = [c for c in run.job["open_seats"] if c != ch]
    return True


def _unseat_hand_write(run: Run, step: dict) -> None:
    ch = run.at(step["at"])
    run.client.remove_actant(ch, run.me, signer=run.signer)
    run.job["open_seats"] = [c for c in run.job["open_seats"] if c != ch]


def _children(run: Run, step: dict) -> tuple:
    """`(book, entries to file, channels to take off)`: the namespace's list next to what the ledger says of each
    channel this design touched. The ledger is the source, so the same step serves a build and an undo."""
    from physical import archive_lifecycle as al  # noqa: PLC0415
    from physical.namespace_book import list_children  # noqa: PLC0415

    from ..tools.governance import _child_entry_for, _named_child  # noqa: PLC0415
    holder = run.at(step["at"])
    book = open_namespace_book(run.w, holder)
    have = {channel_of(c.get("channel_id")): c for c in list_children(book)}
    put, drop = [], []
    for place in step["channels"]:
        try:
            ch = run.at(place)
        except Blocked:
            continue                                   # an undo: it was never made
        reg = run.w.book(ch)
        if reg is not None and reg.get("role") != "namespace" and channel_of(reg.get("namespace_channel")) == holder:
            now = have.get(ch)
            if now is None or now.get("book_uuid") != reg["book_uuid"] or not al.child_agrees(now, reg):
                put.append(_named_child(_child_entry_for("book", reg, holder, None), reg.get("name"),
                                        reg.get("role") or book_role(reg.get("purpose") or "")))
        elif ch in have:
            drop.append(ch)
    return book, put, drop


def _recorded_elsewhere(run: Run, here: set) -> set:
    """Projects the ledger has in a namespace that is none of `here`: a copy of their details found here is an old one."""
    from physical.app_registry import project_id_of  # noqa: PLC0415
    return {project_id_of(p) for p in run.w.ledger.list_projects() if (p.get("status") or "active") == "active"
            and channel_of(p.get("namespace_channel")) not in (None, *here)}


def _manifests(run: Run, step: dict, book: Any) -> list:
    """The project manifests the old namespace's book holds and the new one's does not yet."""
    from physical.namespace_book import list_manifests  # noqa: PLC0415
    old, ch = step.get("manifests"), run.at(step["at"])
    if old is None or step.get("undo"):
        return []
    path = run.plan_step(step["at"]["made"], "file_namespace")["path"]
    have = {m["project_id"] for m in list_manifests(book) if channel_of(m.get("namespace_channel")) == ch}
    have |= _recorded_elsewhere(run, {old["channel"], ch})
    return [contents.manifest_at(m, path, ch) for m in contents.manifests_of(run.w, old["channel"], old["book_uuid"])
            if m["project_id"] not in have]


def _children_holds(run: Run, step: dict) -> bool:
    if _dropped(run, step):
        return True
    _list_opens(run, step)
    _book, put, drop = _children(run, step)
    if _manifests(run, step, _book):
        return False
    if (put or drop) and step.get("undo") and (not seat_in_undo(run, step["op"]) or run.w.sealed_over(run.at(step["at"]))):
        raise Keep("the custodian's seat there went with a note (the namespace is sealed, or an earlier run left its seat on), "
                   "and an undo takes no such seat: that namespace's own list stays as it is")
    return not put and not drop


def _children_write(run: Run, step: dict) -> None:
    from physical.namespace_book import write_records  # noqa: PLC0415
    book, put, drop = _children(run, step)
    projects = _manifests(run, step, book)
    try:
        write_records(book, children=put, remove_children=drop, manifests=projects, signer=run.signer, committed_at=run.now)
    except Exception:
        try:
            book.roll_back_to_anchored()
        except Exception:  # noqa: BLE001 — the first failure is the one to report
            pass
        raise


# ---- seats ------------------------------------------------------------------------------------------------

def _members(run: Run, step: dict) -> list:
    ch = run.at(step["at"])
    return run.client.channel_actants(ch) if step["tier"] == ACTANT else run.client.channel_listeners(ch)


def _seat_ready(run: Run, step: dict) -> None:
    from ..tools.governance import channel_seats  # noqa: PLC0415
    ch, who = run.at(step["at"]), step["address"]
    _under_base(run, ch)
    if "under" in step and run.client.channel_parent(ch) != (None if step["under"] is None else run.at(step["under"])):
        raise Blocked(f"channel {ch} was moved since the plan was approved")
    if not run.w.ours(ch):
        raise Blocked(f"channel {ch} is not this custodian's to change")
    why = run.w.protected_refusal(ch)
    if not why and step["namespace"] != run.client.is_namespace(ch):
        why = f"channel {ch} {'is no longer' if step['namespace'] else 'has become'} a namespace"
    if not why:
        known = Addresses(run.w, [who])
        flag = known.flag(who)
        why = known.refusal(who, step["tier"], namespace=step["namespace"], seats_of=channel_seats(run.client, ch))
        if not why and flag and flag not in run.plan["flags"]:
            why = f"the directory no longer says what it is ({flag['why']})"
    if why:
        raise Blocked(f"{who} cannot be seated: {why}")


def _seat_write(run: Run, step: dict) -> None:
    ch = run.at(step["at"])
    if step["tier"] == ACTANT:
        run.client.add_actant(ch, step["address"], signer=run.signer)
    else:
        run.client.add_listener(ch, step["address"], signer=run.signer)


def _unseat_ready(run: Run, step: dict) -> None:
    _ours(run, step["op"], "seat", "the seat was given by someone else before this design came to it")


def _unseat_write(run: Run, step: dict) -> None:
    ch = run.at(step["at"])
    if step["tier"] == ACTANT:
        run.client.remove_actant(ch, step["address"], signer=run.signer)
    else:
        run.client.remove_listener(ch, step["address"], signer=run.signer)


# ---- retiring ---------------------------------------------------------------------------------------------

def _going(run: Run, step: dict) -> int:
    """A namespace on its way out: still ours, still empty (chain and ledger), never one of the archive's own."""
    ch = run.at(step["at"])
    if not run.w.ours(ch):
        raise Blocked(f"channel {ch} is not this custodian's to change")
    why = run.w.protected_refusal(ch)
    if why:
        raise Blocked(why)
    run.empty(ch)
    named = run.w.projects_named(ch)
    if named and step.get("group"):
        raise Blocked(f"a project was recorded in the old namespace (channel {ch}) since the plan was approved ({named}): record "
                      "it in the new one, then resume")
    if named:
        raise Blocked(f"the namespace (channel {ch}) is where {named} is recorded: record that in another one, then resume")
    return ch


def _unplace_ready(run: Run, step: dict) -> None:
    ch = _going(run, step)
    _under_base(run, ch)
    if run.client.channel_parent(ch) != step["was"]:
        raise Blocked(f"channel {ch} was moved since the plan was approved")


def _retire_book_write(run: Run, step: dict) -> None:
    reg = run.w.book(run.at(step["at"]))
    run.w.ledger.file_book_registration_once(acts.book_record_like(reg, status="retired"), signer=run.signer,
                                             committed_at=run.now)


def _retire_namespace_write(run: Run, step: dict) -> None:
    reg = run.w.namespace(run.at(step["at"]))
    run.w.ledger.file_namespace_registration_once(acts.namespace_record_like(reg, status="retired"),
                                                  signer=run.signer, committed_at=run.now)


# ---- undoing ----------------------------------------------------------------------------------------------

def _nothing_made(run: Run, step: dict) -> int:
    try:
        return run.at(step["at"])
    except Blocked as exc:
        raise Keep(f"nothing to undo: {exc}") from None


def _drop_unplace_ready(run: Run, step: dict) -> None:
    ch = _nothing_made(run, step)
    under = run.plan_step(step["op"], "create")["under"]
    try:
        where = None if under is None else run.at(under)
    except Blocked:
        where = None
    if run.client.channel_parent(ch) != where:
        raise Keep("it was moved since the design made it")
    _drop_ready(run, step)


def _half_ready(run: Run, step: dict) -> None:
    row = run.row(step["op"], step.get("by", "unplace"))
    if step.get("whole") and not any(row.get(k) for k in ("ours", "said", "tried")):       # an older record of the job
        raise Look("this record does not show whether the design or somebody else retired it. It cannot stay like this: say "
                   "landed, and it is put back")
    _ours(run, step["op"], step.get("by", "unplace"), "someone else took it out of the tree before this design came to it")


def _remark_ready(run: Run, step: dict) -> None:
    """The first write of putting a retired namespace back. One that a move with contents retired for good comes back only when
    its books may, too. One that stopped half way always does: the ledger has no record for it as it is."""
    _half_ready(run, step)
    ch = run.at(step["at"])
    to = run.plan_step(step["op"], "unplace")["was"]
    if not step.get("whole") or run.w.namespace(ch) is not None:
        _never_left_out(run, step, to)                 # not begun while it could not be finished
        return
    if any(channel_of(n.get("channel_id")) != ch for n in run.w.namespaces_at(step["path"])):
        raise Keep("another namespace is at its old path now")
    _old_place(run, to)
    if any(c is not None and run.w.sealed_over(c) for c in (to, ch, run.at(step["new"]))):
        raise Keep("a namespace was sealed since, and no book is moved into or out of a sealed one: what was moved stays "
                   "where it is")
    _nobody_put_out(run, step, [ch])


def _seats_given(run: Run, seat: dict) -> bool:
    """Had the build got past this copied seat? The job record says so, or, when it is an older one, a book that went along
    does: it moves only after all the seats."""
    if run.row(seat["op"], "seat").get("state") in ("done", "skipped"):
        return True
    try:
        return any(s["do"] == "place" and s.get("group") == seat["group"]
                   and run.client.channel_parent(run.at(s["at"])) == run.at(s["to"]) for s in run.plan["steps"])
    except Blocked:                                    # its new namespace is not made yet
        return False


def _nobody_put_out(run: Run, step: dict, olds: list) -> None:
    """Somebody whose seat was taken off the NEW namespace since, or got an end date there, would get back what they no longer
    have, for the old one still has their seat as it was. So then nothing goes back. What belongs to the same move had every seat
    before it (a book moves, and a namespace is retired, only after that), whatever the job record says. What left by another
    change of the design may have gone before."""
    for s in run.plan["steps"]:
        if s.get("copies") not in olds or not (s["group"] == step.get("group") or _seats_given(run, s)):
            continue
        who, ch = s["address"], s["copies"]
        if who not in _members(run, {"at": {"channel": ch}, "tier": s["tier"]}):
            continue
        if who not in _members(run, s):
            raise Keep(f"{who}'s seat was taken off the new namespace since, and the old one still has it, so nothing is moved "
                       "back there")
        if run.w.seat_ends(who, run.at(s["at"])):
            raise Keep(f"{who}'s seat on the new namespace got an end date since, which the one on the old does not have, so "
                       "nothing is moved back there")


def stands(run: Run, ch: int) -> bool:
    """Is old namespace `ch` where the plan found it, on the chain and in the ledger, up to the root?"""
    return run.w.namespace(ch) is not None and run.w.disagreement(ch) is None \
        and run.client.channel_parent(ch) == run.plan["facts"]["touched"][str(ch)]["parent"]


def _back_in_the_tree(run: Run, step: dict) -> None:
    """Putting a retired namespace back is begun by now, or its retirement stopped half way. The ledger has no word for a
    namespace outside the tree, so what is in the way stops the undo, and is never left at that."""
    ch, to = run.at(step["at"]), _to(run, step)
    if run.client.channel_parent(ch) is not None:
        raise Blocked(f"the old {step['path']} (channel {ch}) was put somewhere else since: move it back "
                      f"{'to the top level' if to is None else 'into ' + place_name(run, to)}, then resume")
    reg = None if to is None else run.w.namespace(to)
    if to is not None and reg is None and run.w.namespace(ch) is None:
        raise Keep("its old place was retired since")  # `unremark` takes the mark off again
    _never_left_out(run, step, to)
    inside = sorted({*run.w.inside(ch)})
    if inside or run.client.namespace_child_count(ch):
        raise Blocked(f"something was put in the old {step['path']} (channel {ch}) while it was out of the tree (channels "
                      f"{', '.join(map(str, inside)) or 'the ledger does not know'}): move it out, then resume")
    _half_ready(run, step)


def _unremark_holds(run: Run, step: dict) -> bool:
    """Is the old namespace either back in the tree or no namespace at all? Marked again it can be neither, when the place it
    was to go back to was retired in between."""
    ch = run.at(step["at"])
    return _to(run, step) is None or run.client.channel_parent(ch) is not None or run.w.namespace(ch) is not None \
        or not run.client.is_namespace(ch)


def _reopen_namespace_ready(run: Run, step: dict) -> None:
    _half_ready(run, step)
    if run.w.namespaces_at(step["path"]):
        raise Blocked(f"another namespace is at {step['path']} now: retire that one, then resume")


def _reopen_namespace_write(run: Run, step: dict) -> None:
    ch = run.at(step["at"])
    regs = [n for n in run.w.namespaces if channel_of(n.get("channel_id")) == ch]
    if len(regs) != 1:
        raise Blocked(f"channel {ch} has {len(regs)} namespace registrations; reconcile first")
    run.w.ledger.file_namespace_registration_once(acts.namespace_record_like(regs[0], status="active"),
                                                  signer=run.signer, committed_at=run.now)


def _drop_begun(run: Run, step: dict, ch: int) -> bool:
    """Did the undo take this namespace out of the tree, or its mark off? The ledger cannot describe it like that, so it is
    finished, never left."""
    if run.plan_step(step["op"], "create")["under"] is not None and run.client.channel_parent(ch) is None:
        return True
    return run.w.namespace(ch) is not None and not run.client.is_namespace(ch)


def _old_place(run: Run, to: Optional[int]) -> None:
    """May something go back to `to`? Only where it is in the tree, and nothing at or above it is archived: that can be
    undone, so the undo waits for it."""
    if to is None:
        return
    if run.w.namespace(to) is None or not run.client.is_namespace(to):
        raise Keep("its old place is gone")
    top = run.w.namespace(run.w.spine(to)[-1])         # the ledger's parent alone may be behind: that is still in the tree
    if top is None or channel_of(top.get("parent_channel")) is not None:
        raise Keep("its old place is out of the tree")
    frozen = run.w.frozen(to)
    if frozen:
        path = place_name(run, to)
        raise Blocked(f"its old place {path} is {'' if frozen == path else f'in {frozen}, which is '}archived: activate {frozen}, "
                      "then resume. Until then it stays where it is")


def _never_left_out(run: Run, step: dict, to: Optional[int]) -> None:
    """`_old_place` for a namespace that is out of the tree now. Of a move with contents it is never left like that, so what
    is in the way stops the undo."""
    try:
        _old_place(run, to)
    except Keep as exc:
        if not step.get("whole"):
            raise
        raise Blocked(f"the old {step['path']} is retired half way, and {exc} (channel {to}): put that back, then resume") from None


def _drop_ready(run: Run, step: dict) -> None:
    """A thing this design made goes only while it is empty: a book with no commit, a namespace with nothing in it."""
    ch = _nothing_made(run, step)
    if step["kind"] == "book":
        if not run.client.is_never_anchored(ch):
            raise Keep("it holds content, which an undo never touches")
    elif step.get("group") and _drop_begun(run, step, ch):
        if run.w.inside(ch) or run.client.namespace_child_count(ch) or run.w.projects_in(ch):
            raise Blocked(f"the new namespace (channel {ch}) is out of the tree already, and something was put in it since: move "
                          "its books, namespaces and projects out, then resume")
        return
    elif run.w.inside(ch) or run.client.namespace_child_count(ch):
        raise Keep("something is still in it")
    elif not step.get("group") and (named := run.w.projects_named(ch)):
        if _drop_begun(run, step, ch):                 # out of the tree already: it is finished, never left like that
            raise Blocked(f"the new namespace (channel {ch}) is out of the tree already, and {named} was recorded in it since: "
                          "record that in another one, then resume")
        raise Keep("a project was recorded in it since")    # goes out in the reply, so it names none
    if step.get("group"):                              # made in place of an old one: one of the two has to stay
        if not stands(run, int(step["op"].split("/")[1])):
            raise Keep("the old namespace was not put back, so the new one stays")
        if run.w.projects_in(ch):
            raise Keep("a project was recorded in it since")


def _undo_place_ready(run: Run, step: dict) -> None:
    """Put a move back only where the old place still stands and nothing moved the thing again."""
    if step.get("whole"):
        _back_in_the_tree(run, step)
        return
    ch, to = run.at(step["at"]), _to(run, step)
    now = run.client.channel_parent(ch)
    if step["from"] is not None:
        try:
            came = run.at(step["from"])
        except Blocked:
            raise Keep("it was never moved") from None
        if now != came:
            raise Keep("it was moved again since")
    elif now is not None:
        raise Keep("it was moved again since")
    if to is not None and (run.w.namespace(to) is None or not run.client.is_namespace(to)):
        raise Keep("its old place is gone")
    if step["empty"] and (run.w.inside(ch) or run.client.namespace_child_count(ch)):
        raise Keep("something was put in it since")
    if step.get("half"):
        _half_ready(run, step)
        _old_place(run, to)
    else:
        _ours(run, step["op"], "place", "someone else moved it before this design came to it")
        if not step["empty"] and any(c is not None and run.w.sealed_over(c) for c in (now, to)):
            raise Keep("a namespace was sealed since, and no book is moved into or out of a sealed one: it stays where it is")
        _old_place(run, to)
        olds = {s["copies"] for s in run.plan["steps"] if "copies" in s} if step["empty"] is False and to is not None else set()
        if step.get("group") and not stands(run, to):
            raise Keep("its old place is not back in the tree")
        _nobody_put_out(run, step, [c for c in (run.w.spine(to) if olds else []) if c in olds])


def _unless_nothing(fn: Callable) -> Callable:
    """An undo step's `holds` on something that was never made is an answer (`Keep`), not a fault."""
    def holds(run: Run, step: dict) -> bool:
        _nothing_made(run, step)
        return fn(run, step)
    return holds


def _drop_book_holds(run: Run, step: dict) -> bool:
    ch = run.at(step["at"])
    regs = [r for r in run.w.books if channel_of(r.get("channel_id")) == ch]
    return bool(regs) and all((r.get("status") or "active") != "active" for r in regs)


def _drop_book_write(run: Run, step: dict) -> None:
    """Record the made book as retired, whether or not the build got as far as recording it: a channel that cannot be
    deleted is never left where nothing says what it is."""
    ch = run.at(step["at"])
    reg = run.w.book(ch)
    if reg is not None:
        new = acts.book_record_like(reg, status="retired")
    else:
        new = _retired_from_plan(run, step, ch)
    run.w.ledger.file_book_registration_once(new, signer=run.signer, committed_at=run.now)


def _drop_seat_ready(run: Run, step: dict) -> None:
    """The seat `seat_custodian` gave, so the book could be served. A book that stays is still served, so it stays there."""
    if not _drop_book_holds(run, step):
        raise Keep("the book stays, and the custodian serves it")


def _reopen_book_write(run: Run, step: dict) -> None:
    ch = run.at(step["at"])
    regs = [r for r in run.w.books if channel_of(r.get("channel_id")) == ch]
    if len(regs) != 1:
        raise Blocked(f"channel {ch} has {len(regs)} registrations; reconcile first")
    run.w.ledger.file_book_registration_once(acts.book_record_like(regs[0], status="active"), signer=run.signer,
                                             committed_at=run.now)


def _retired_from_plan(run: Run, step: dict, ch: int) -> dict:
    filed = run.plan_step(step["op"], "file_book")
    under = run.plan_step(step["op"], "create")["under"]
    parent = None if under is None else run.at(under)
    who, src, book = run.request["requester"], run.origin(step["op"]), acts.book_id(run.client, ch)
    if filed["kind"] == "namespace":
        return acts.namespace_book_record(book, ch, filed["path"], parent=parent, origin=src, requester=who,
                                          status="retired")
    from physical.app_registry import build_book_registration  # noqa: PLC0415
    return build_book_registration(book, ch, None, purpose=filed["purpose"], status="retired", name=filed["name"],
                                   origin_request=src, origin_requester=who, namespace_channel=parent,
                                   role=book_role(filed["purpose"]))


# ---- the reply --------------------------------------------------------------------------------------------

def _text(run: Run) -> str:
    from .reply import text  # noqa: PLC0415
    return text(run)


def _deliver_ready(run: Run, step: dict) -> None:
    """The reply of an undo is worded before anything is sent: a read that fails then is no question of whether it went out."""
    if not step.get("undo"):
        _all_there(run, step)
    elif not run.w.rotated(run.request["requester"]):
        try:
            run.body = _text(run)
        except Look:                                   # said by the write, as in a build
            run.body = None


def _deliver_write(run: Run, step: dict) -> Optional[int]:
    from physical.requests import respond_to_request  # noqa: PLC0415
    if run.w.rotated(run.request["requester"]):        # an undo still ends: the answer stays on the request alone
        return 0
    if run.deliver_response is None:
        raise Blocked("this hand cannot send answers")
    if not run.deliver_response(respond_to_request({**run.leaf, "requester": run.request["requester"]},
                                                   run.body or _text(run),
                                                   at=run.now, status="closed")):
        raise Blocked("the reply could not be put in the requester's own book")


def _anothers(run: Run, leaf: dict) -> bool:
    by = (leaf.get("result") or {}).get("design_job") or {}
    return bool(by) and by.get("id") != run.job["id"]


def _close_write(run: Run, step: dict) -> None:
    from physical.inventory import RequestChangedConcurrently  # noqa: PLC0415
    from physical.requests import respond_to_request  # noqa: PLC0415
    body = run.body

    def answer(base: dict) -> dict:
        _still_ours(run, base)
        if not claimed_by(run, base):
            raise RequestChangedConcurrently("the request was taken up again while it was closed; read it again")
        return respond_to_request(base, body, at=run.now, status="closed")
    run.request_book.file_answer(run.leaf, answer,
                                 signer=run.signer, committed_at=run.now, expect_status=run.leaf.get("status"))


def _answered(run: Run, step: dict) -> bool:
    """Undoing: did the custodian answer the request meanwhile? Then their answer stands. In a build nothing on the request
    says that the reply went out: its requester can write that too."""
    if not step.get("undo"):
        return False
    if not run.leaf:
        raise Keep("the request is no longer this design's, so no reply was filed over it")
    return run.leaf.get("status") in ("closed", "rejected")


def _closed(run: Run, step: dict) -> bool:
    """The design is over, and closing only records it: never over a request that somebody took up again."""
    if run.leaf and _anothers(run, run.leaf):
        raise Keep("another job works on the request now, so it stays as it is")
    if _answered(run, step):
        return True
    if not run.leaf or not claimed_by(run):            # an undo that never began has its claim taken off, too
        raise Keep("the request was filed again since the reply, so it stays as it is")
    if run.leaf.get("status") not in ("in_progress", "closed") and not step.get("undo"):
        raise Keep(f"the request is {run.leaf.get('status')} now, and stays so")
    return run.leaf.get("status") == "closed"


def _close_ready(run: Run, step: dict) -> None:
    try:
        run.body = _text(run)
    except (Blocked, Look) as exc:                     # the design is over, so what is missing is not made again
        raise Keep(f"the reply cannot be said once more ({exc}): close the request by hand") from None


def _fine(run: Run, step: dict) -> None:
    return None


def _ledger_book(run: Run, step: dict) -> None:
    run.w.ledger.file_book_registration_once(_book_record(run, step), signer=run.signer, committed_at=run.now)


def _retired_or_never(run: Run, step: dict) -> bool:
    return run.w.namespace(run.at(step["at"])) is None


#: do -> (holds, ready, write)
ACTS: dict = {
    "request_type": (lambda r, s: request_type_current(r.request_book), _fine, _type_write),
    "claim": (_claim_holds, _claim_ready, _type_first(_claim_write)),
    "begin": (lambda r, s: r.stage in ("building", "answering"), _begin_ready, marks("building")),
    "create": (_create_holds, _create_ready, _create_write),
    "bind": (_bind_holds, _made, lambda r, s: r.client.set_book_uuid(_made(r, s), r.book_uuid(s), signer=r.signer)),
    "mint": (_mint_holds, _bound, _mint_write),
    "custody": (_custody_holds, _keyed, lambda r, s: acts.record_custody(
        r.stack, r.custody, r.book_uuid(s), signer=r.signer, committed_at=r.now)),
    "seat_custodian": (lambda r, s: r.me in r.client.channel_actants(_made(r, s)), _keyed,
                       lambda r, s: r.client.add_actant(_made(r, s), r.me, signer=r.signer)),
    "triage": (lambda r, s: s["address"] in r.client.channel_listeners(_made(r, s)), _keyed,
               lambda r, s: r.client.add_listener(_made(r, s), s["address"], signer=r.signer)),
    "file_book": (_book_filed, _book_ready, _ledger_book),
    "mark": (lambda r, s: r.client.is_namespace(_made(r, s)), _keyed,
             lambda r, s: r.client.mark_namespace(_made(r, s), True, signer=r.signer)),
    "seal": (lambda r, s: r.client.is_sealed(_made(r, s)), _keyed,
             lambda r, s: r.client.set_channel_sealed(_made(r, s), True, signer=r.signer)),
    "file_namespace": (lambda r, s: r.w.namespace(_made(r, s)) is not None, _namespace_ready, _file_namespace_write),
    "place": (lambda r, s: r.client.channel_parent(r.at(s["at"])) == _to(r, s), _place_ready, _place_write),
    "refile_book": (_refile_book_holds, _on_chain_first, _refile_book_write),
    "refile_namespace": (_refile_namespace_holds, _on_chain_first, _refile_namespace_write),
    "refile_project": (lambda r, s: channel_of(_project(r, s).get("namespace_channel")) == _to(r, s),
                       _refile_project_ready, _refile_project_write),
    "note_hand": (_note_hand_holds, _sealed_ready, _note_hand_write),
    "seat_hand": (_seat_hand_holds, _sealed_ready, _seat_hand_write),
    "write_children": (_children_holds, _children_ready, _children_write),
    "unseat_hand": (_unseat_hand_holds, _fine, _unseat_hand_write),
    "close_note": (_close_note_holds, _fine, _close_note_write),
    "seat": (lambda r, s: s["address"] in _members(r, s), _seat_ready, _seat_write),
    "unplace": (lambda r, s: r.client.channel_parent(r.at(s["at"])) is None, _unplace_ready,
                lambda r, s: r.client.set_channel_parent(r.at(s["at"]), None, signer=r.signer)),
    "unmark": (lambda r, s: not r.client.is_namespace(r.at(s["at"])), _going,
               lambda r, s: r.client.mark_namespace(r.at(s["at"]), False, signer=r.signer)),
    "retire_book": (lambda r, s: r.w.book(r.at(s["at"])) is None, _going, _retire_book_write),
    "retire_namespace": (_retired_or_never, _going, _retire_namespace_write),
    "answer_begin": (mark_is("answering"), _all_there, marks("answering")),
    "deliver_reply": (_answered, _deliver_ready, _deliver_write),
    "over": (lambda r, s: r.over, _over_ready, lambda r, s: marks("undone" if s.get("undo") else "done")(r, s)),
    "close_request": (_closed, _close_ready, _type_first(_close_write)),
    # undo only
    "undo_begin": (mark_is("undoing"), _fine, marks("undoing")),
    "unseat": (_unless_nothing(lambda r, s: s["address"] not in _members(r, s)), _unseat_ready,
               _unseat_write),
    "put_back": (lambda r, s: r.client.channel_parent(r.at(s["at"])) == _to(r, s), _undo_place_ready, _place_write),
    "drop_unplace": (_unless_nothing(lambda r, s: r.client.channel_parent(r.at(s["at"])) is None), _drop_unplace_ready,
                     lambda r, s: r.client.set_channel_parent(r.at(s["at"]), None, signer=r.signer)),
    "drop_unmark": (_unless_nothing(lambda r, s: not r.client.is_namespace(r.at(s["at"]))), _drop_ready,
                    lambda r, s: r.client.mark_namespace(r.at(s["at"]), False, signer=r.signer)),
    "drop_namespace": (_unless_nothing(_retired_or_never), _drop_ready, _retire_namespace_write),
    "drop_book": (_unless_nothing(_drop_book_holds), _drop_ready, _drop_book_write),
    "drop_seat": (_unless_nothing(lambda r, s: r.me not in r.client.channel_actants(r.at(s["at"]))), _drop_seat_ready,
                  lambda r, s: r.client.remove_actant(r.at(s["at"]), r.me, signer=r.signer)),
    "remark": (lambda r, s: r.client.is_namespace(r.at(s["at"])), _remark_ready,
               lambda r, s: r.client.mark_namespace(r.at(s["at"]), True, signer=r.signer)),
    "unremark": (_unremark_holds, _fine, lambda r, s: r.client.mark_namespace(r.at(s["at"]), False, signer=r.signer)),
    "reopen_book": (lambda r, s: r.w.book(r.at(s["at"])) is not None, _half_ready, _reopen_book_write),
    "reopen_namespace": (lambda r, s: r.w.namespace(r.at(s["at"])) is not None, _reopen_namespace_ready,
                         _reopen_namespace_write),
}
