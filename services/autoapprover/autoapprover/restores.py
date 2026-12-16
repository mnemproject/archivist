"""The restore lane's custodian half — drain, record, fulfil, answer (docs/intake-restore-lane-plan.md, PR 4).

An operator who kept only their words deposits a signed restore request at the public intake. This module is
what the autoapprover does with it, inside its ordinary tick:

  DRAIN (cycle step 0c, `RestoreLane.drain`) — pull the intake's pending restores. RE-VERIFY each on the
      trusted side (the intake's word is never load-bearing): signature, deployment, chain, and the signing
      time within the window OF `received_at`. A forged or stale one is answered `rejected` and never filed. A
      valid one is FILED into the request book as a `restore` request (plan D2: every restore is visible),
      under the restore's own deterministic uuid and `created_at = received_at`, so a re-drain lands on the
      SAME leaf. One the custodian's own clock says is older than a day is answered `expired`.
  DECIDE — the ordinary cycle. `requester_ids_for` adds the reserved principal `seated` ONLY for a `restore`
      and ONLY when the chain gives the requester a principal channel, so a `seated` rule (plan D4) matches.
      No rule → the request routes to a human like any other kind.
  EXECUTE (`RestoreLane.execute`, behind `Executor`) — `custodian_toolbox.tools.restore.restore_keyring`: the
      keyring sealed to the enc key ON RECORD, in the principal book the custodian's seating record (ch1)
      names. A restore the fulfilment HOLDS (the chain's principal pointer does not match the seating record,
      no seat on record, not in the directory) is ROUTED to a human and nothing is posted. Otherwise the
      re-issued Packet 2 (or the refusal) is posted to the intake; the record advances `done` (DELIVERED) or
      `rejected` (REFUSED) with `public_result` only. A failed post
      still advances the record (with `answer_delivered: false`), and the NEXT drain answers it: an intake
      restore still pending whose record is already terminal is answered again from a fresh fulfilment. A
      fulfilment that RAISES (a chain or book read failed) advances the record to `in_progress` (approved, not
      yet answered) instead of stranding it; the next drain fulfils and answers it and settles the record.
  A HUMAN APPROVAL (a restore routed because no rule covered it) is: advance its record to `done` (approve) or
      `rejected` (decline) through the usual request tools; the next drain answers the intake accordingly.
      A held restore stays held after an approval: the fulfilment re-checks the seating record every time.

A RECORDED DECISION IS ONLY ACTED ON WHEN ITS WRITER IS PROVEN. Any seated actant can re-stage a request leaf
at any path, so a `done` / `in_progress` / `rejected` status on the record proves nothing by itself. Before the
drain answers from a record's status, `status_writer(record)` must show (from the signed commit that last wrote
the leaf — `requester_binding.check_status_writer`) that one of `trusted_status_writers` (the custodian's key,
the loop's own key) wrote it. Unproven, or no `status_writer` wired: nothing is fulfilled or answered, and the
drain reports `restore: StatusUnproven` for a human to look at.

A FINAL DECISION STAYS FINAL. Every commit names its own predecessor, so an actant can re-stage an EARLIER
custodian-written status (an `in_progress` from before a human's decline) and pass the writer proof. The lane keeps
a small LOCAL ledger (`ledger`, sqlite beside the process): the first terminal status (`done`, `rejected`,
`closed`, `failed`) it ACTS on (answers) or produces for a restore is recorded, and afterwards the drain acts on that restore
only to re-answer the SAME decision (a failed post); any other status — an approval after a decline, a decline
after an approval — is never acted on (`restore: StatusUnproven`). To stop a restore that was approved, revoke or
rotate the address: the fulfilment re-reads the chain and the custodian's records every time.

A HELD RESTORE is routed to a human ONCE (the ledger remembers it; the reason is in the route and in the cycle
report as `restore: RestoreHeld(<reason>)`), and one still held 24 hours after the intake received it is answered
`rejected` ("too old — sign a fresh one") and recorded final, as an unrecorded restore would be.

KNOWN GAP: if the answer is posted but advancing the record then fails, the operator has their keyring and the
record stays `pending` (the intake restore is settled, so no drain revisits it). It is visible, not harmful.

Nothing secret is logged, recorded, or raised: Packet 2 (the sealed keyring, the relay token) goes only to the
intake; records and results carry outcomes and book uuids.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable, Optional

from .execute import ExecResult, ExecStatus

#: A restore the custodian's own clock says is older than this is answered `expired`, never fulfilled.
RESTORE_MAX_AGE_SECONDS = 24 * 3600
_ANSWER_FROM_RECORD = ("done", "in_progress", "rejected", "closed", "failed")
_TERMINAL = ("done", "rejected", "closed", "failed")
_EXPIRED = "this restore request is too old — sign a fresh one"


class RestoreHeld(Exception):
    """An approved restore the fulfilment HELD for the custodian (see `restore.HELD`): nothing was posted. The
    exception's name in the cycle report carries the fixed hold reason, e.g. `RestoreHeld(principal_mismatch)`."""


class InMemoryRestoreLedger:
    """The lane's local memory of each restore's FINAL decision and whether a hold was routed (tests, and the
    default when no sqlite path is configured — a restart then forgets, which only loses the rollback guard)."""

    def __init__(self) -> None:
        self._final: dict = {}
        self._held: dict = {}

    def final(self, uuid: str) -> Optional[str]:
        return self._final.get(uuid)

    def mark_final(self, uuid: str, status: str) -> None:
        self._final.setdefault(uuid, status)            # the FIRST final decision is the one that stands

    def held(self, uuid: str) -> Optional[str]:
        return self._held.get(uuid)

    def mark_held(self, uuid: str, reason: str) -> None:
        self._held.setdefault(uuid, reason)


class SqliteRestoreLedger(InMemoryRestoreLedger):
    """`InMemoryRestoreLedger`, persisted in a sqlite file beside the process (like the cursor)."""

    _SCHEMA = "CREATE TABLE IF NOT EXISTS restore_ledger (uuid TEXT PRIMARY KEY, final TEXT, held TEXT)"

    def __init__(self, db_path: str) -> None:
        import sqlite3  # noqa: PLC0415
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute(self._SCHEMA)
        self._conn.commit()

    def _get(self, uuid: str, col: str) -> Optional[str]:
        row = self._conn.execute(f"SELECT {col} FROM restore_ledger WHERE uuid = ?", (uuid,)).fetchone()  # noqa: S608
        return row[0] if row else None

    def final(self, uuid: str) -> Optional[str]:
        return self._get(uuid, "final")

    def held(self, uuid: str) -> Optional[str]:
        return self._get(uuid, "held")

    def _set_once(self, uuid: str, col: str, value: str) -> None:
        with self._conn:
            self._conn.execute("INSERT OR IGNORE INTO restore_ledger (uuid) VALUES (?)", (uuid,))
            self._conn.execute(f"UPDATE restore_ledger SET {col} = ? WHERE uuid = ? AND {col} IS NULL",  # noqa: S608
                               (value, uuid))

    def mark_final(self, uuid: str, status: str) -> None:
        self._set_once(uuid, "final", status)

    def mark_held(self, uuid: str, reason: str) -> None:
        self._set_once(uuid, "held", reason)


class IntakeRestoreClient:
    """The two custodian-side restore calls (mirrors `services/intake/intake/client.py`'s `IntakeClient`,
    stdlib only, so the autoapprover takes no new sibling dependency). Error text never carries a body."""

    def __init__(self, base_url: str, custodian_token: str, *, timeout: float = 30.0) -> None:
        self._base = base_url.rstrip("/")
        self._token = custodian_token
        self._timeout = timeout

    def _call(self, method: str, path: str, body: Optional[bytes] = None) -> dict:
        req = urllib.request.Request(f"{self._base}{path}", data=body, method=method,
                                     headers={"X-Custodian-Token": self._token,
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 — custodian-configured
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"intake {path.split('/')[1]} returned {e.code}") from None

    def list_pending_restores(self, deployment: str) -> list:
        return self._call("GET", f"/restores/pending/{deployment}").get("pending", [])

    def respond_restore(self, deployment: str, join_response: dict) -> dict:
        return self._call("POST", f"/restores/respond/{deployment}", json.dumps(join_response).encode())


class RestoreLane:
    """Injected collaborators (duck-typed, so the cycle test runs offline):
      - `intake`       — `list_pending_restores(dep)` / `respond_restore(dep, join_response)`
      - `request_book` — `get_request(uuid, created_at=)` / `file_request(yobj, signer=, committed_at=)`
      - `chain`, `stack` — what `restore_keyring` reads (PrincipalChannelOf, membership, the keyring)
      - `deployment`   — the public endpoints `{deployment_name, rpc, media, index_url, relay_url,
                         custodian_request_book}`, the ch1 seating record's coordinates
                         (`custodian_principal_book`, `custodian_principal_channel`; without them every restore
                         is held), and optionally `directory_databook` / `directory_model`
      - `verify`       — sr25519 `verify(address, msg, sig_hex)`
      - `now`          — epoch seconds (the custodian's clock)
      - `fulfil`       — the fulfilment (defaults to `restore_keyring`); a seam, never request-fed
      - `status_writer`— `status_writer(record) -> address` that wrote the record's current leaf, proven from
                         its signed commit (`requester_binding.BookStatusWriter`); raises when it cannot show it
      - `trusted_status_writers` — the addresses whose recorded decisions the drain acts on (the custodian's,
                         the loop's own). Never the requester; never an ingress drain.
      - `ledger`       — the local final-decision / hold memory (`SqliteRestoreLedger` live)
      - `route`        — `route(record, reason=, at=)`: hand a held, approved restore to a human (the processor's
                         `IntelligenceRouter.route`); called once per restore
    """

    def __init__(self, *, intake: Any, request_book: Any, chain: Any, stack: Any, deployment: dict,
                 signer: Any, verify: Callable[[str, bytes, str], bool], now: Callable[[], int],
                 relay_secret: str = "", relay_ttl_days: int = 0,
                 fulfil: Optional[Callable[..., dict]] = None,
                 status_writer: Optional[Callable[[dict], str]] = None,
                 trusted_status_writers: Iterable[str] = (), ledger: Any = None,
                 route: Optional[Callable[..., Any]] = None) -> None:
        self._intake = intake
        self._book = request_book
        self._chain = chain
        self._stack = stack
        self._dep = deployment
        self._dep_name = deployment["deployment_name"]
        self._signer = signer
        self._verify = verify
        self._now = now
        self._relay_secret = relay_secret
        self._relay_ttl_days = relay_ttl_days
        self._fulfil = fulfil
        self._status_writer = status_writer
        self._trusted_writers = frozenset(str(a) for a in trusted_status_writers if a)
        self._ledger = ledger if ledger is not None else InMemoryRestoreLedger()
        self._route = route
        self.errors: list = []
        if deployment.get("custodian_principal_book") or deployment.get("custodian_principal_channel"):
            # REFUSED AT CONFIG LOAD: a ch1 pair whose book is not its channel's canonical book would read a seat
            # registry that is not this custodian's. (No ch1 at all is allowed: every restore is then held.)
            from custodian_toolbox.seat_record import NoSeatRegistry, ch1_coords  # noqa: PLC0415
            try:
                ch1_coords(deployment, str(self._client().genesis_hash()))
            except NoSeatRegistry as exc:
                raise ValueError(f"the restore lane's deployment names a bad ch1 seating record: {exc}") from None

    # ---- helpers -------------------------------------------------------------------------------------
    def _client(self) -> Any:
        return getattr(self._chain, "client", None) or self._chain

    def _run_fulfil(self, restore: dict) -> dict:
        fulfil = self._fulfil
        if fulfil is None:
            from custodian_toolbox.tools.restore import restore_keyring as fulfil  # noqa: PLC0415
        from content.restorepackets import iso  # noqa: PLC0415
        return fulfil(chain=self._chain, stack=self._stack, request=restore, deployment=self._dep,
                      verify=self._verify, relay_secret=self._relay_secret,
                      relay_ttl_days=self._relay_ttl_days, now=iso(self._now()))

    def _refuse(self, restore: dict, reason: str) -> None:
        from content.joinpackets import build_join_response  # noqa: PLC0415
        from content.restorepackets import iso  # noqa: PLC0415
        self._intake.respond_restore(self._dep_name, build_join_response(
            restore["uuid"], self._dep_name, status="rejected", created_at=iso(self._now()), reason=reason,
            label="restore (rejected)", description=f"restore answer for {restore['uuid']} [rejected]"))

    def _precheck(self, restore: dict) -> Optional[str]:
        """Why this intake restore must not be filed (a fixed reason), or None. Re-verifies on the trusted side."""
        from content.restorepackets import (parse_ts, restore_uuid, restore_window_refusal,  # noqa: PLC0415
                                            verify_restore_request)
        from custodian_toolbox.tools.restore import REFUSALS  # noqa: PLC0415
        try:
            same_uuid = restore["uuid"] == restore_uuid(self._dep_name, restore["address"], restore["nonce"])
            received = parse_ts(restore["received_at"])
        except (KeyError, TypeError):
            return REFUSALS["bad_request"]
        genesis = str(self._client().genesis_hash()).lower()
        if (not same_uuid or received is None or restore.get("deployment") != self._dep_name
                or str(restore.get("genesis", "")).lower() != genesis
                or restore_window_refusal(restore.get("created_at", ""), now=received)
                or not verify_restore_request(restore, verify=self._verify)):
            return REFUSALS["bad_request"]
        return None

    def _proven_decision(self, record: dict, restore: dict) -> None:
        """Raise `StatusUnproven` unless the record is this restore's own and a trusted decision-writer wrote its
        current status (the signed commit that last wrote the leaf)."""
        from .requester_binding import StatusUnproven
        if record.get("kind") != "restore" or record.get("requester") != restore["address"] \
                or (record.get("params") or {}).get("intake_uuid") != restore["uuid"]:
            raise StatusUnproven("the record at this restore's path is not this restore")
        if self._status_writer is None or not self._trusted_writers:
            raise StatusUnproven("no status-writer proof is wired, so a recorded decision is never acted on")
        writer = self._status_writer(record)
        if writer not in self._trusted_writers:
            raise StatusUnproven(f"the status on this record was written by {writer}, not by the custodian")

    def _expired(self, restore: dict) -> bool:
        from content.restorepackets import parse_ts  # noqa: PLC0415
        return self._now() - (parse_ts(restore["received_at"]) or 0) > RESTORE_MAX_AGE_SECONDS

    @staticmethod
    def _restore_from_record(record: dict, dep_name: str, genesis: str) -> dict:
        """The signed intake request, rebuilt from the request-book record's public facts."""
        p = record["params"]
        return {"uuid": record["uuid"], "deployment": dep_name, "address": record["requester"],
                "genesis": genesis, "created_at": p["signed_at"], "nonce": p["nonce"],
                "signature": p["signature"], "received_at": record["created_at"]}

    # ---- step 0c: drain ------------------------------------------------------------------------------
    def drain(self) -> dict:
        """Take every pending intake restore. Returns `{filed, errors}` for the cycle report. Per-restore faults
        are isolated (uuid + exception TYPE only — never a message that could carry a value)."""
        filed = 0
        self.errors = []
        for restore in self._intake.list_pending_restores(self._dep_name):
            try:
                filed += self._take(restore)
            except RestoreHeld as held:            # a FIXED reason word, never a value
                self.errors.append({"uuid": restore.get("uuid"), "error": f"restore: RestoreHeld({held})"})
            except Exception as exc:  # noqa: BLE001 — one bad restore must not stop the others
                self.errors.append({"uuid": restore.get("uuid"), "error": f"restore: {type(exc).__name__}"})
        return {"filed": filed, "errors": list(self.errors)}

    def _take(self, restore: dict) -> int:
        from physical.requests import build_request  # noqa: PLC0415
        refusal = self._precheck(restore)
        if refusal:
            self._refuse(restore, refusal)
            return 0
        record = self._book.get_request(restore["uuid"], created_at=restore["received_at"])
        if record is None and self._expired(restore):
            self._refuse(restore, _EXPIRED)                 # never filed: a day-old ask is signed afresh
            return 0
        if record is None:
            from content.restorepackets import iso  # noqa: PLC0415
            req = build_request("restore", restore["address"], restore["address"],
                                created_at=restore["received_at"], uuid=restore["uuid"],
                                params={"intake_uuid": restore["uuid"], "nonce": restore["nonce"],
                                        "signed_at": restore["created_at"], "signature": restore["signature"]})
            self._book.file_request(req, signer=self._signer, committed_at=iso(self._now()))
            return 1
        status = record.get("status")
        if status == "pending" and self._ledger.held(restore["uuid"]) and self._expired(restore):
            # routed because the fulfilment held it, and nobody resolved it within the day: answered and final
            self._refuse(restore, _EXPIRED)
            self._ledger.mark_final(restore["uuid"], "rejected")
            return 0
        if status in _ANSWER_FROM_RECORD:
            self._proven_decision(record, restore)       # a status is a decision only when the custodian wrote it
            final = self._ledger.final(restore["uuid"])
            if final is not None and final != status:
                from .requester_binding import StatusUnproven  # noqa: PLC0415
                raise StatusUnproven(f"this restore's decision was already final ({final}); a later {status!r} "
                                     "is never acted on")
        if status in ("done", "in_progress"):
            # APPROVED and not yet answered: a failed post, a fulfilment that raised (`in_progress`), or a human
            # approval of a routed restore (`done`). Answer from a fresh fulfilment — never re-filed or re-decided.
            from content.restorepackets import iso  # noqa: PLC0415
            from custodian_toolbox.tools.restore import public_result  # noqa: PLC0415
            out = self._run_fulfil(restore)
            if out["outcome"] == "held":
                return self._held_after_approval(record, restore, out.get("held") or "held")
            self._intake.respond_restore(self._dep_name, out["join_response"])
            if status == "done":
                self._ledger.mark_final(record["uuid"], "done")   # acted on: from now on, the only decision
            if status == "in_progress":
                settled = "done" if out["outcome"] == "reissued" else "rejected"
                self._book.update_request_status(
                    record["uuid"], settled, created_at=record["created_at"], signer=self._signer,
                    committed_at=iso(self._now()), result=public_result(out), expect_status=status)
                self._ledger.mark_final(record["uuid"], settled)
        elif status in _ANSWER_FROM_RECORD:
            # DECLINED (a reject rule, a human, or a refusal whose post failed): answer with the recorded reason
            from custodian_toolbox.tools.restore import REFUSALS  # noqa: PLC0415
            outcome = (record.get("result") or {}).get("outcome")
            self._refuse(restore, REFUSALS.get(outcome, REFUSALS["declined"]))
            self._ledger.mark_final(record["uuid"], status)
        return 0

    def _held_after_approval(self, record: dict, restore: dict, reason: str) -> int:
        """An approved restore the fulfilment holds: answered `rejected` (and final) once it is a day old;
        otherwise routed to a human ONCE and reported with its reason. Nothing is sealed or posted otherwise."""
        uuid = restore["uuid"]
        if self._expired(restore):
            self._refuse(restore, _EXPIRED)
            self._ledger.mark_final(uuid, "rejected")
            return 0
        if self._ledger.held(uuid):
            return 0                                         # already with a human; nothing new to say
        from content.restorepackets import iso  # noqa: PLC0415
        from custodian_toolbox.tools.restore import HELD  # noqa: PLC0415
        self._ledger.mark_held(uuid, reason)
        if self._route is not None:
            self._route(record, reason=f"restore held for the custodian: {HELD.get(reason, reason)}",
                        at=iso(self._now()))
        raise RestoreHeld(reason)

    # ---- AUTO: execute (behind Executor) ---------------------------------------------------------------
    def execute(self, request: dict, *, at: str) -> ExecResult:
        """Fulfil one `restore` request the policy allowed, post the answer, and say how the record advances."""
        from custodian_toolbox.tools.restore import public_result  # noqa: PLC0415
        if (request.get("params") or {}).get("intake_uuid") != request.get("uuid"):
            return ExecResult(ExecStatus.ROUTE, "restore record does not point at its own intake request — route")
        final = self._ledger.final(str(request.get("uuid")))
        if final is not None:
            return ExecResult(ExecStatus.ROUTE, f"this restore was already decided ({final}) — a re-opened record "
                                                "is never executed again; route")
        try:
            restore = self._restore_from_record(request, self._dep_name, str(self._client().genesis_hash()))
            out = self._run_fulfil(restore)
        except Exception as exc:  # noqa: BLE001 — approved but not answerable yet: the next drain retries it
            return ExecResult(ExecStatus.IN_PROGRESS, f"restore approved; fulfilment retried next tick "
                              f"({type(exc).__name__})", result={"outcome": "retrying"})
        if out["outcome"] == "held":
            # The seating record does not back this restore (or the directory does not hold the address): a
            # human looks at it. Nothing is posted, nothing sealed.
            from custodian_toolbox.tools.restore import HELD  # noqa: PLC0415
            self._ledger.mark_held(str(request["uuid"]), out.get("held") or "held")   # the processor routes it
            return ExecResult(ExecStatus.ROUTE, f"restore held for the custodian: "
                              f"{HELD.get(out.get('held'), 'held')} — route")
        result = public_result(out)
        try:
            self._intake.respond_restore(self._dep_name, out["join_response"])
        except Exception:  # noqa: BLE001 — the record still advances; the NEXT drain sees it terminal and
            # the intake restore still pending, and answers again. (Leaving it pending would strand it: the
            # processor marks every request it handled, so it would never be decided again.)
            result["answer_delivered"] = False
        if out["outcome"] == "reissued":
            self._ledger.mark_final(str(request["uuid"]), "done")
            return ExecResult(ExecStatus.DELIVERED, "keyring re-issued to the enc key on record", result=result)
        self._ledger.mark_final(str(request["uuid"]), "rejected")
        return ExecResult(ExecStatus.REFUSED, f"restore refused: {out['outcome']}", result=result)

    # ---- DECIDE: the `seated` principal --------------------------------------------------------------
    def requester_ids_for(self, base: Optional[Callable[[dict], set]] = None) -> Callable[[dict], set]:
        """Wrap the processor's `requester_ids_for`: for a `restore` whose requester the CHAIN seats, add the
        reserved principal `seated`. Never for another kind; never from anything the request says."""
        from physical.policy import SEATED_PRINCIPAL, SEATED_PRINCIPAL_KINDS  # noqa: PLC0415

        def ids(request: dict) -> set:
            out = set(base(request)) if base else {request["requester"]}
            if request.get("kind") in SEATED_PRINCIPAL_KINDS and \
                    self._client().principal_channel_of(request["requester"]):
                out.add(SEATED_PRINCIPAL)
            return out
        return ids


__all__ = ["InMemoryRestoreLedger", "IntakeRestoreClient", "RESTORE_MAX_AGE_SECONDS", "RestoreHeld", "RestoreLane",
           "SqliteRestoreLedger"]
