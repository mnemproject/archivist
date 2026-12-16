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
lane's ledger (`SqliteListenerLedger` beside the cursor), and the next tick adopts it instead of making another.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import urllib.error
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

    def respond(self, deployment: str, join_response: dict) -> dict:
        return self._call("POST", f"/respond/{deployment}", json.dumps(join_response).encode("utf-8"))


class InMemoryListenerLedger:
    """The principal book a begun seat made, per intake request uuid (tests; a restart forgets it)."""

    def __init__(self) -> None:
        self._existing: dict = {}

    def existing(self, uuid: str) -> Optional[dict]:
        return self._existing.get(uuid)

    def set_existing(self, uuid: str, coords: dict) -> None:
        self._existing[uuid] = {"channel_id": int(coords["channel_id"]), "book_uuid": str(coords["book_uuid"])}

    def clear(self, uuid: str) -> None:
        self._existing.pop(uuid, None)


class SqliteListenerLedger(InMemoryListenerLedger):
    """The same, kept in sqlite (beside the loop's cursor), so a restart still adopts a begun seat's book."""

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS machine_listener_begun "
                       "(uuid TEXT PRIMARY KEY, channel_id INTEGER NOT NULL, book_uuid TEXT NOT NULL)")

    def existing(self, uuid: str) -> Optional[dict]:
        with sqlite3.connect(self._path) as db:
            row = db.execute("SELECT channel_id, book_uuid FROM machine_listener_begun WHERE uuid = ?",
                             (uuid,)).fetchone()
        return {"channel_id": int(row[0]), "book_uuid": str(row[1])} if row else None

    def set_existing(self, uuid: str, coords: dict) -> None:
        with sqlite3.connect(self._path) as db:
            db.execute("INSERT OR REPLACE INTO machine_listener_begun VALUES (?, ?, ?)",
                       (uuid, int(coords["channel_id"]), str(coords["book_uuid"])))

    def clear(self, uuid: str) -> None:
        with sqlite3.connect(self._path) as db:
            db.execute("DELETE FROM machine_listener_begun WHERE uuid = ?", (uuid,))


class MachineListenerLane:
    """Cycle step 0f. `seat(**kw)` is the toolbox rule (`seat_machine_listener`) bound to the deployment, the
    custodian and the seat's context; `enabled` is the flag (`execute.machine_listeners_enabled`), passed through to
    the rule as its own explicit `enabled`. Off: `drain` reads nothing and seats nothing."""

    def __init__(self, *, intake: Any, seat: Callable[..., dict], deployment_name: str, enabled: bool,
                 ledger: Any = None, log: Optional[Callable[[dict], None]] = None,
                 max_per_cycle: int = MAX_PER_CYCLE) -> None:
        self._intake, self._seat, self._dep = intake, seat, deployment_name
        self._enabled = enabled is True
        self._ledger = ledger if ledger is not None else InMemoryListenerLedger()
        self._log = log or (lambda d: _LOG.warning("machine listener rule: %s", json.dumps(d, sort_keys=True)))
        self._max = int(max_per_cycle)
        self._last: dict = {}                     # uuid -> (decision, reason): the service log says only a change

    def drain(self) -> dict:
        report: dict = {"evaluated": 0, "seated": 0, "decisions": [], "errors": []}
        if not self._enabled:
            return report
        try:
            pending, via = self._intake.pending_with_invites(self._dep)
        except Exception as exc:  # noqa: BLE001 — the intake may be down; the rest of the cycle still runs
            report["errors"].append({"uuid": None, "error": f"machine listener: intake {type(exc).__name__}"})
            return report
        for req in list(pending or ())[: self._max]:
            uuid = req.get("uuid") if isinstance(req, dict) else None
            if not isinstance(uuid, str) or not uuid:
                continue
            report["evaluated"] += 1
            try:
                decision = self._one(uuid, req, (via or {}).get(uuid) or {}, report)
            except Exception as exc:  # noqa: BLE001 — one join's fault never stops the others
                decision = {"decision": "route", "reason": f"the rule could not run ({type(exc).__name__}); the "
                                                           f"custodian decides by hand"}
            self._record(uuid, decision, report)
        return report

    def _one(self, uuid: str, req: dict, came: dict, report: dict) -> dict:
        if not came.get("invite_id"):
            return {"decision": "route", "reason": "this join came through no invite; the custodian decides by hand"}
        res = self._seat(packet=req, invite_id=came["invite_id"], invite_first_use=came.get("first_use"),
                         enabled=self._enabled, existing=self._ledger.existing(uuid),
                         on_provisioned=lambda coords: self._ledger.set_existing(uuid, coords))
        decision = dict((res or {}).get("decision") or {"decision": "route", "reason": "the rule answered nothing"})
        if (res or {}).get("status") == "seated":
            try:
                self._intake.respond(self._dep, res["join_response"])
            except Exception as exc:  # noqa: BLE001 — the seat stands; the next tick re-runs it and answers again
                decision["reason"] = f"{decision.get('reason')}; the answer was not delivered ({type(exc).__name__})"
                decision["answer_delivered"] = False
                report["errors"].append({"uuid": uuid, "error": f"machine listener respond: {type(exc).__name__}"})
                return decision
            self._ledger.clear(uuid)
            report["seated"] += 1
        return decision

    def _record(self, uuid: str, decision: dict, report: dict) -> None:
        what, why = str(decision.get("decision") or "route"), str(decision.get("reason") or "")
        report["decisions"].append((uuid, f"machine_listener:{what}", why))
        if self._last.get(uuid) != (what, why):
            self._last[uuid] = (what, why)
            try:
                self._log({"uuid": uuid, **decision})
            except Exception:  # noqa: BLE001, S110 — the session log still has it
                pass


__all__ = ["MachineListenerLane", "IntakeJoinClient", "InMemoryListenerLedger", "SqliteListenerLedger",
           "MAX_PER_CYCLE"]
