"""The machine-listener lane: the narrow listener rule's half in the loop (docs/actants-and-invites-design.md §7.3
option 2, Q7, §10 row G). OFF unless the custodian sets `AUTOAPPROVER_MACHINE_LISTENERS` to exactly
`MACHINE_LISTENERS_ON` (`execute.machine_listeners_enabled`).

Each tick (cycle step 0f), with the flag on, the lane pulls the intake's pending joins and, for each, asks the SHARED
toolbox rule (`custodian_toolbox.tools.machine_listeners.seat_machine_listener`) whether it may seat the joiner as a
LISTENER: a self-invited, `unclassified` machine of an active person, on the namespaces its creator sits on directly,
past the cool-off, with no cancel pending, within the caps, confirmed by another interactive machine of the person,
and needing no sudo act. The rule re-reads everything itself. When it seats, the lane posts Packet 2 back to the intake
(as the custodian's admit does). Anything else stays pending at the intake for the custodian, exactly as with the
flag off: nothing is declined, nothing is answered.

It never seats a namespace ACTANT: the seat itself forces every namespace to listener (`join_accept`'s
`listener_only`), and an actant ask simply waits for a human (Q7). Like every join, the seat does give the machine an
actant (write) seat on the custodian's REQUEST BOOK, its mailbox up, so it can file requests (`request_keys` first);
that governs no namespace. It never signs a sudo act. It files nothing in the request book itself.

EVERY DECISION IS LOGGED: each join it looks at is a `(uuid, "machine_listener:<seat|route|failed>", reason)` entry in
the cycle's decisions, which the processor appends to the session log in the state book (the loop's log of every
decision), and a change of decision for a join is also written to the service log. Nothing secret is logged: Packet 2
(the sealed keyring, the relay token) goes only to the intake.

A seat that began and did not finish (its principal book made, then a fault) keeps the book's coordinates in the
lane's ledger, and the next tick adopts it instead of making another. The ledger is at the INTAKE (`IntakeListenerLedger`):
the service that runs the lane may be replaced at any moment, and its disk goes with it. A run notes that it is about to
make a book BEFORE it does. Of two runs at once only one can write that note, and a run whose answer was lost there is
never tried again by itself: every try could make one more channel.
"""
from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

#: joins looked at in one cycle; the rest wait for the next (the lane runs inside the cycle lock)
MAX_PER_CYCLE = 20
_LOG = logging.getLogger("autoapprover")


class IntakeJoinClient:
    """The two custodian-side calls on the intake's join door (stdlib only; mirrors `intake.client.IntakeClient`).
    Error text never carries a body."""

    def __init__(self, base_url: str, custodian_token: str, *, timeout: float = 30.0) -> None:
        self._base, self._token, self._timeout = base_url.rstrip("/"), custodian_token, timeout

    def _call(self, method: str, path: str, body: Optional[bytes] = None) -> dict:
        req = urllib.request.Request(f"{self._base}{path}", data=body, method=method,
                                     headers={"X-Custodian-Token": self._token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 — the configured intake
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"intake {path.split('/')[1]} returned {e.code}") from None

    def pending_with_invites(self, deployment: str) -> tuple:
        body = self._call("GET", f"/pending/{deployment}")
        return body.get("pending", []), body.get("invites", {})

    def declined(self, deployment: str, uuid: str) -> dict:
        """`{declines, status, seating, invite_id, answer}`: how many joins from the address behind `uuid` the custodian declined,
        and how that request stands (`answer`: `answer_digest` of the one stored). Raises when that is not said."""
        said = self._call("GET", f"/declined/{deployment}/{uuid}")
        return {k: said[k] for k in ("declines", "status", "seating", "invite_id", "answer")}

    def lane_notes(self, deployment: str) -> dict:
        """What the lanes began and have not settled, `{key: note}` (`IntakeLedger`)."""
        return self._call("GET", f"/lane/{deployment}")["notes"]

    def put_lane_note(self, deployment: str, key: str, note: dict, *, only_new: bool = False) -> bool:
        """`only_new`: write it only when there is none yet. False = there was one. Raises when that is not said (an older
        intake writes over it)."""
        said = self._call("PUT", f"/lane/{deployment}/{key}{'?only_new=true' if only_new else ''}", json.dumps(note).encode("utf-8"))
        return bool(said["created"]) if only_new else True

    def drop_lane_note(self, deployment: str, key: str) -> None:
        self._call("DELETE", f"/lane/{deployment}/{key}")

    def respond(self, deployment: str, join_response: dict, *, if_declines: Optional[int] = None) -> dict:
        since = f"?if_declines={int(if_declines)}" if if_declines is not None else ""
        return self._call("POST", f"/respond/{deployment}{since}",
                          json.dumps(join_response).encode("utf-8"))


class AlreadyBegun(RuntimeError):
    """Another run is making this joiner's book, or began to and its answer was lost."""


BEGAN = ("an earlier run began to make their book and its answer was lost: a channel may have been made for them. The custodian "
         "looks for it and admits them by hand, or revokes this invite and approves a new one")
MAKING = ("another run may still be making their book: it is looked at again in the next cycle. Leave this join and its invite as "
          "they are until then")
BY_HAND = "the custodian is admitting them by hand"
MAY_STILL_RUN = 3600                    # seconds: no run is still making a book this long after it noted that it began


class IntakeLedger:
    """What a lane began and has not finished, kept at the INTAKE (`/lane`). One note per thing, so no write is over another:

      `making~<uuid>~<invite>`   a run began to make the joiner's book: which run, and when. Written only when there is none:
                                 one run makes it;
      `book~<uuid>`              the book it made.

    `load()` reads them all, at the start of every cycle. A note that cannot be written raises, and what it was for is not
    done. `KIND` keeps one lane's notes apart from another's: none goes on with a book another began."""

    KIND = ""

    def __init__(self, intake: Any, deployment_name: str) -> None:
        self._intake, self._dep, self._notes = intake, deployment_name, {}
        self._runs: set = set()                 # what this process began: it is over whenever another join is looked at
        self._unused: dict = {}                 # key -> run: noted here, but no book was asked for

    def load(self) -> None:
        self._notes = dict(self._intake.lane_notes(self._dep))
        for key, run in list(self._unused.items()):
            if (self._notes.get(key) or {}).get("run") == run:
                self._drop(key)
                del self._unused[key]           # one that is not there yet may still arrive: it is taken back then

    def _put(self, key: str, note: dict) -> None:
        self._intake.put_lane_note(self._dep, key, note)
        self._notes[key] = note

    def _add(self, key: str, note: dict) -> bool:
        """Write it only when there is none yet, whatever this run read before. False = there was one."""
        new = self._intake.put_lane_note(self._dep, key, note, only_new=True)
        if new:
            self._notes[key] = note
        return new

    def _drop(self, key: str) -> None:
        if key in self._notes:
            self._intake.drop_lane_note(self._dep, key)
            del self._notes[key]

    def existing(self, uuid: str) -> Optional[dict]:
        book = self._notes.get(f"{self.KIND}book~{uuid}")
        return {"channel_id": int(book["channel_id"]), "book_uuid": str(book["book_uuid"])} if book else None

    def set_existing(self, uuid: str, coords: dict) -> None:
        self._put(f"{self.KIND}book~{uuid}", {"channel_id": int(coords["channel_id"]), "book_uuid": str(coords["book_uuid"])})

    def begin(self, uuid: str, invite_id: str) -> None:
        """Note that a book is being made, and read every note once more: no other run may have made one, or be making one through
        another invite. Raises: no book is made, and what was noted here is taken back (at the next `load` when not now)."""
        key, run = f"{self.KIND}making~{uuid}~{invite_id}", secrets.token_hex(8)
        self._runs.add(run)
        self._unused[key] = run
        try:
            new = self._add(key, {"run": run, "at": int(time.time())})
        except KeyError:                                        # an older intake writes over the note that was there
            del self._unused[key]
            raise
        except Exception:  # noqa: BLE001 — it may have been written all the same: the note itself says
            new = False
        notes = dict(self._intake.lane_notes(self._dep))
        mine = (notes.get(key) or {}).get("run") == run         # also when the write went through and its answer did not
        others = [n for k, n in notes.items() if k != key and k.startswith(f"{self.KIND}making~{uuid}~")]
        self._notes = notes
        if new and not mine:                                    # finished by another run, or taken for lost, since
            raise AlreadyBegun("the note of their book was taken away meanwhile")
        if not mine:
            raise AlreadyBegun("another run is making their book" if key in notes else "that a book is made could not be noted")
        if self.existing(uuid) is not None or any(self._may_run(n) for n in others):
            self.not_begun(uuid, invite_id)
            raise AlreadyBegun("another run made their book, or is making it")
        del self._unused[key]

    def _may_run(self, note: dict) -> bool:
        """Whether the run that wrote this note may still be at it."""
        at = note.get("at")
        return note.get("run") not in self._runs and type(at) is int and abs(time.time() - at) < MAY_STILL_RUN

    def not_begun(self, uuid: str, invite_id: str) -> None:
        """This run's `begin` led to nothing: no book was asked for."""
        key = f"{self.KIND}making~{uuid}~{invite_id}"
        self._unused[key] = (self._notes.get(key) or {}).get("run")         # until it is gone
        self._drop(key)
        del self._unused[key]

    def began(self, uuid: str, invite_id: str) -> Optional[str]:
        """What to say of a book begun and not known, or None."""
        note = self._notes.get(f"{self.KIND}making~{uuid}~{invite_id}")
        return None if note is None else MAKING if self._may_run(note) else BEGAN

    def clear(self, uuid: str, invite_id: str) -> None:
        """The seat is done and answered."""
        self._drop(f"{self.KIND}making~{uuid}~{invite_id}")
        self._drop(f"{self.KIND}book~{uuid}")


class InMemoryListenerLedger:
    """The principal book a begun seat made, per intake request uuid (tests; a restart forgets it)."""

    def __init__(self) -> None:
        self._existing: dict = {}
        self._making: set = set()

    def load(self) -> None:
        pass

    def begin(self, uuid: str, invite_id: str) -> None:
        if (uuid, invite_id) in self._making:
            raise AlreadyBegun("another run is making their book")
        self._making.add((uuid, invite_id))

    def not_begun(self, uuid: str, invite_id: str) -> None:
        self._making.discard((uuid, invite_id))

    def began(self, uuid: str, invite_id: str) -> Optional[str]:
        return BEGAN if (uuid, invite_id) in self._making else None

    def existing(self, uuid: str) -> Optional[dict]:
        return self._existing.get(uuid)

    def set_existing(self, uuid: str, coords: dict) -> None:
        self._existing[uuid] = {"channel_id": int(coords["channel_id"]), "book_uuid": str(coords["book_uuid"])}

    def clear(self, uuid: str, invite_id: str) -> None:
        self._existing.pop(uuid, None)
        self._making.discard((uuid, invite_id))


class SqliteListenerLedger(InMemoryListenerLedger):
    """The books begun seats made, kept in sqlite beside the loop's cursor: where they were before `IntakeListenerLedger`, which
    still reads them from here."""

    TABLE = "machine_listener_begun"

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path
        with sqlite3.connect(path) as db:
            db.execute(f"CREATE TABLE IF NOT EXISTS {self.TABLE} "
                       "(uuid TEXT PRIMARY KEY, channel_id INTEGER NOT NULL, book_uuid TEXT NOT NULL)")

    def existing(self, uuid: str) -> Optional[dict]:
        with sqlite3.connect(self._path) as db:
            row = db.execute(f"SELECT channel_id, book_uuid FROM {self.TABLE} WHERE uuid = ?",  # noqa: S608 — a constant
                             (uuid,)).fetchone()
        return {"channel_id": int(row[0]), "book_uuid": str(row[1])} if row else None

    def set_existing(self, uuid: str, coords: dict) -> None:
        with sqlite3.connect(self._path) as db:
            db.execute(f"INSERT OR REPLACE INTO {self.TABLE} VALUES (?, ?, ?)",  # noqa: S608 — a constant
                       (uuid, int(coords["channel_id"]), str(coords["book_uuid"])))

    def clear(self, uuid: str, invite_id: str) -> None:
        super().clear(uuid, invite_id)
        with sqlite3.connect(self._path) as db:
            db.execute(f"DELETE FROM {self.TABLE} WHERE uuid = ?", (uuid,))  # noqa: S608 — a constant


class IntakeListenerLedger(IntakeLedger):
    """The listener lane's notes at the intake. `older`: the books an earlier version of this service kept on its own disk."""

    KIND = "listener-"

    def __init__(self, intake: Any, deployment_name: str, older: Any = None) -> None:
        super().__init__(intake, deployment_name)
        self._older = older

    def existing(self, uuid: str) -> Optional[dict]:
        return super().existing(uuid) or (self._older.existing(uuid) if self._older is not None else None)

    def clear(self, uuid: str, invite_id: str) -> None:
        super().clear(uuid, invite_id)
        if self._older is not None:
            self._older.clear(uuid, invite_id)


class MachineListenerLane:
    """Cycle step 0f. `seat(**kw)` is the toolbox rule (`seat_machine_listener`) bound to the deployment, the
    custodian and the seat's context; `enabled` is the flag (`execute.machine_listeners_enabled`), passed through to
    the rule as its own explicit `enabled`. Off: `drain` reads nothing and seats nothing."""

    RULE, WORDS = "machine_listener", "machine listener"        # in the session log, and in what a person reads

    def __init__(self, *, intake: Any, seat: Callable[..., dict], deployment_name: str, enabled: bool,
                 ledger: Any = None, log: Optional[Callable[[dict], None]] = None,
                 max_per_cycle: int = MAX_PER_CYCLE) -> None:
        self._intake, self._seat, self._dep = intake, seat, deployment_name
        self._enabled = enabled is True
        self._ledger = ledger if ledger is not None else InMemoryListenerLedger()
        self._log = log or (lambda d: _LOG.warning("%s rule: %s", self.WORDS, json.dumps(d, sort_keys=True)))
        self._max = int(max_per_cycle)
        self._last: dict = {}                     # uuid -> (decision, reason): the service log says only a change

    def _read_notes(self) -> None:
        self._ledger.load()

    def _begin(self, uuid: str, invite_id: str, still: Callable[[], Optional[str]]) -> None:
        """Right before a book is made: note it, so that no other run makes one too, and THEN look once more whether the join
        still waits: another run may have finished it, and cleared its note, a moment ago. Raises: no book is made."""
        self._ledger.begin(uuid, invite_id)
        try:
            why = still()
        except Exception:
            self._ledger.not_begun(uuid, invite_id)
            raise
        if why:
            self._ledger.not_begun(uuid, invite_id)
            raise AlreadyBegun(why)

    def _waits(self, uuid: str) -> Optional[str]:
        pending, _via = self._intake.pending_with_invites(self._dep)
        if not any(isinstance(r, dict) and r.get("uuid") == uuid for r in pending or ()):
            return "the join was answered meanwhile"
        return BY_HAND if self._intake.declined(self._dep, uuid)["seating"] else None

    def _pick(self, pending: list, via: dict) -> list:
        """The joins looked at in this cycle."""
        return pending[: self._max]

    def drain(self) -> dict:
        report: dict = {"evaluated": 0, "seated": 0, "decisions": [], "errors": []}
        if not self._enabled:
            return report
        try:
            self._read_notes()
        except Exception as exc:  # noqa: BLE001 — nobody is seated while what was begun cannot be read
            report["errors"].append({"uuid": None, "error": f"{self.WORDS}: what was begun could not be read ({type(exc).__name__})"})
            return report
        try:
            pending, via = self._intake.pending_with_invites(self._dep)
        except Exception as exc:  # noqa: BLE001 — the intake may be down; the rest of the cycle still runs
            report["errors"].append({"uuid": None, "error": f"{self.WORDS}: intake {type(exc).__name__}"})
            return report
        for req in self._pick(list(pending or ()), via or {}):
            uuid = req.get("uuid") if isinstance(req, dict) else None
            if not isinstance(uuid, str) or not uuid:
                continue
            try:
                decision = self._one(uuid, req, (via or {}).get(uuid) or {}, report)
            except Exception as exc:  # noqa: BLE001 — one join's fault never stops the others
                decision = {"decision": "route", "reason": f"the rule could not run ({type(exc).__name__}); the "
                                                           f"custodian decides by hand"}
            if decision is None:                      # another rule's join, or nobody's
                continue
            report["evaluated"] += 1
            self._record(uuid, decision, report)
        return report

    def _one(self, uuid: str, req: dict, came: dict, report: dict) -> Optional[dict]:
        if not came.get("invite_id"):
            return {"decision": "route", "reason": "this join came through no invite; the custodian decides by hand"}
        existing = self._ledger.existing(uuid)
        begun = self._ledger.began(uuid, came["invite_id"]) if existing is None else None
        if begun:                                                                 # a new approval may try anew
            return {"decision": "route", "reason": begun}
        res = self._seat(packet=req, invite_id=came["invite_id"], invite_first_use=came.get("first_use"),
                         enabled=self._enabled, existing=existing,
                         on_begin=lambda: self._begin(uuid, came["invite_id"], lambda: self._waits(uuid)),
                         on_provisioned=lambda coords: self._ledger.set_existing(uuid, coords))
        decision = dict((res or {}).get("decision") or {"decision": "route", "reason": "the rule answered nothing"})
        if (res or {}).get("status") == "seated":
            try:
                self._intake.respond(self._dep, res["join_response"])
            except Exception as exc:  # noqa: BLE001 — the seat stands; the next tick re-runs it and answers again
                decision["reason"] = f"{decision.get('reason')}; the answer was not delivered ({type(exc).__name__})"
                decision["answer_delivered"] = False
                report["errors"].append({"uuid": uuid, "error": f"{self.WORDS} respond: {type(exc).__name__}"})
                return decision
            report["seated"] += 1
            self._clear(uuid, came["invite_id"], report)
        return decision

    def _clear(self, uuid: str, invite_id: str, report: dict) -> None:
        """They are in and answered: notes that stay do them no harm."""
        try:
            self._ledger.clear(uuid, invite_id)
        except Exception as exc:  # noqa: BLE001
            report["errors"].append({"uuid": uuid, "error": f"{self.WORDS}: its notes were not cleared ({type(exc).__name__})"})

    def _record(self, uuid: str, decision: dict, report: dict) -> None:
        what, why = str(decision.get("decision") or "route"), str(decision.get("reason") or "")
        report["decisions"].append((uuid, f"{self.RULE}:{what}", why))
        if self._last.get(uuid) != (what, why):
            self._last[uuid] = (what, why)
            try:
                self._log({"uuid": uuid, **decision})
            except Exception:  # noqa: BLE001, S110 — the session log still has it
                pass


__all__ = ["MachineListenerLane", "IntakeJoinClient", "IntakeLedger", "IntakeListenerLedger", "InMemoryListenerLedger",
           "SqliteListenerLedger", "AlreadyBegun",
           "MAX_PER_CYCLE"]
