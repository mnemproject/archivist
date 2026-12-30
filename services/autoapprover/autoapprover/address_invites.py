"""The address-invite lane: lets in an address the custodian ALREADY APPROVED BY HAND, without asking a second time. OFF unless
the custodian sets `AUTOAPPROVER_ADDRESS_INVITES` to exactly `ADDRESS_INVITES_ON` (`execute.address_invites_enabled`).

Each tick (cycle step 0f2) it looks at the joins waiting at the intake that came through an invite, and asks the shared toolbox
rule (`custodian_toolbox.tools.address_lane.seat_invited_address`) about each. That rule seats only a join from the one address
an invite was made for, when the custodian ticked "let them in without asking me again" on that approval and everything
is as they approved it. It re-reads all of it itself, and signs no sudo act. Every other join, and every doubt, waits for the custodian
exactly as with the switch off: nothing is declined, nothing is answered. A join through any other invite is not this lane's
and is not even logged by it.

THE CUSTODIAN'S "NO" WINS. The intake counts, for good, how many joins from an address the custodian declined, through any
link. The approval keeps the count it saw at the custodian's click, and one more than that is a "no" to it. No two clocks are
compared. A count that is lower, or cannot be read, says nothing about the order: nobody is let in, and the custodian is asked.
This lane asks for that before a seat, before a book is made, before each thing it gives and once after. A "no" (or an
invite revoked) by then takes what was given off again. An answer is not put over a decline. A decline between two runs
leaves no join to look at, so every seat that gave something is kept on a list at the intake (`given`), one entry per join and invite, and
looked at in every cycle until it is settled: declined → the namespaces are taken off; let in by hand → it is left alone. An
entry is written only as something is about to be given, after the gate passed, so an old "no" never brings one back.

The machinery (the intake's door, the ledger of begun seats, the log of each decision) is the machine-listener lane's. What
differs: the joins are taken in turn, so ones that wait for the custodian never keep a new one from being looked at. A seat
that keeps failing is tried `MAX_FAILS` times, then left to the custodian until the service starts again. A run that stopped
while it was making a book, with no word of which, is never tried again by itself: every try could make one more channel.
An answer the intake did not take counts as such a try: the next run checks everything again before it answers."""
from __future__ import annotations

import hashlib
import json
from typing import Callable, Optional

from .machine_listeners import BY_HAND, IntakeLedger, MachineListenerLane

MAX_FAILS = 5


def answer_digest(answer: dict) -> str:
    """Which answer it is, as the intake says it of the one it stored (`GET /declined`, `answer`: `intake.app._answer_digest`).
    Without the fields that name its type: the intake fills those in."""
    said = {k: v for k, v in answer.items() if not k.startswith("ytype")}
    return hashlib.sha256(json.dumps(said, sort_keys=True).encode()).hexdigest()


class IntakeAddressLedger(IntakeLedger):
    """What this lane began and has not settled: a book being made and the book (`IntakeLedger`), and

      `given~<uuid>~<invite>`             a seat gave something: one per join AND invite, so the same join sent through another
                                          link never hides what the first one gave;
      `answer~<uuid>~<invite>~<digest>`   an answer this lane is about to send (`answer_digest`). An accepted join whose stored
                                          answer is none of these was let in by a person."""

    def give(self, uuid: str, invite_id: str, joiner: str) -> None:
        if f"given~{uuid}~{invite_id}" not in self._notes:
            self._add(f"given~{uuid}~{invite_id}", {"joiner": joiner})

    def answering(self, uuid: str, invite_id: str, answer: dict) -> None:
        self._add(f"answer~{uuid}~{invite_id}~{answer_digest(answer)}", {})

    def sent(self, uuid: str, invite_id: str) -> set:
        """The digests of the answers this lane sent, or was about to."""
        mine = f"answer~{uuid}~{invite_id}~"
        return {k[len(mine):] for k in self._notes if k.startswith(mine)}

    def given(self) -> list:
        """`[(uuid, invite id, joiner)]` of every seat that gave something and is not settled."""
        return [(*k.split("~")[1:], n["joiner"]) for k, n in sorted(self._notes.items()) if k.startswith("given~")]

    def settle(self, uuid: str, invite_id: str) -> None:
        self._drop(f"given~{uuid}~{invite_id}")                 # first: without it the answers' notes say nothing
        for digest in sorted(self.sent(uuid, invite_id)):
            self._drop(f"answer~{uuid}~{invite_id}~{digest}")

    def clear(self, uuid: str, invite_id: str) -> None:
        """The seat is done and answered."""
        self.settle(uuid, invite_id)
        super().clear(uuid, invite_id)


class AddressInviteLane(MachineListenerLane):
    RULE, WORDS = "address_invite", "address invite"

    def __init__(self, *, undo: Callable[..., dict], intake, deployment_name: str, **kw) -> None:
        """`undo(**kw)` is the toolbox's `undo_declined_address`, bound as `seat` is."""
        super().__init__(intake=intake, deployment_name=deployment_name, ledger=IntakeAddressLedger(intake, deployment_name), **kw)
        self._undo = undo
        self._stuck: set = set()                # joins whose declined access is still to be taken off
        self._after = ""                        # the last join looked at: the next cycle goes on after it
        self._fails: dict = {}                  # uuid -> how many runs of its seat did not finish

    def drain(self) -> dict:
        """Settle what earlier runs gave, let in who may come in, settle again. With the switch off, only the settling: a seat
        that was begun is still taken back when its join is declined."""
        before: dict = {"decisions": [], "errors": []}
        try:
            self._ledger.load()
        except Exception as exc:  # noqa: BLE001 — nobody is let in while what was begun cannot be read
            if not self._enabled and str(exc).endswith(" 404"):     # an intake that never kept any: nothing was begun
                return super().drain()
            return {"evaluated": 0, "seated": 0, "decisions": [], "errors": [
                {"uuid": None, "error": f"{self.WORDS}: what was begun could not be read ({type(exc).__name__})"}]}
        self._stuck = self._settle_all(before, set())
        report = super().drain()
        self._settle_all(report, self._stuck)
        report["decisions"] = before["decisions"] + report["decisions"]
        report["errors"] = before["errors"] + report["errors"]
        return report

    def _settle_all(self, report: dict, skip: set) -> set:
        """Look at each seat that gave something and is not settled. The joins that could not be settled."""
        stuck = set()
        for uuid, invite_id, joiner in self._ledger.given():
            if uuid in skip:
                continue
            try:
                ok = self._settle(uuid, invite_id, joiner, report)
            except Exception as exc:  # noqa: BLE001 — looked at again in the next cycle
                ok = False
                report["errors"].append({"uuid": uuid, "error": f"{self.WORDS}: a seat that began could not be looked at "
                                                                f"({type(exc).__name__})"})
            if not ok:
                stuck.add(uuid)
        return stuck

    def _settle(self, uuid: str, invite_id: str, joiner: str, report: dict) -> bool:
        """What became of the join of a seat that gave something. False when something is still to be taken off."""
        now = self._intake.declined(self._dep, uuid)
        # The notes are read again AFTER that: another run may have settled this seat since, and what it left is not this run's
        # to undo. An answer is noted before it is sent, so an accepted join has its note by now.
        self._ledger.load()
        if (uuid, invite_id, joiner) not in self._ledger.given():
            return True
        accepted, through = now["status"] == "accepted", now["invite_id"]
        if not accepted and now["seating"]:                     # a person is admitting them this moment: theirs to finish
            return True
        if accepted and through in (None, invite_id) and now["answer"] not in self._ledger.sent(uuid, invite_id):
            self._ledger.settle(uuid, invite_id)                # let in by hand: theirs to keep
            return True
        res = self._undo(invite_id=invite_id, joiner=joiner, declines=now["declines"],
                         kept_by=through if accepted and through != invite_id else None)
        if res.get("status") == "not_declined":
            if accepted:
                self._ledger.settle(uuid, invite_id)
            return True
        done, reason = res.get("status") == "done", res.get("reason")
        if done:
            self._ledger.settle(uuid, invite_id)
            look = f"look at what {joiner} holds, and give again what is missing"
            try:
                after = self._intake.declined(self._dep, uuid)
                if not accepted and (after["seating"] or after["status"] == "accepted"):
                    done, reason = False, f"{reason} The custodian admitted them at the same moment: {look}"
            except Exception as exc:  # noqa: BLE001 — it is off and settled: said now, or never
                reason = (f"{reason} Whether the custodian admitted them at the same moment could not be read "
                          f"({type(exc).__name__}): if so, {look}")
        self._record(uuid, {"rule": self.RULE, "decision": "undone" if done else "failed", "reason": reason,
                            "invite_id": invite_id, "joiner": joiner}, report)
        return done

    def _read_notes(self) -> None:
        """`drain` read them."""

    def _pick(self, pending: list, via: dict) -> list:
        mine = sorted((r for r in pending if isinstance(r, dict) and isinstance(r.get("uuid"), str)
                       and (via.get(r["uuid"]) or {}).get("invite_id")), key=lambda r: r["uuid"])
        turn = ([r for r in mine if r["uuid"] > self._after] + [r for r in mine if r["uuid"] <= self._after])[: self._max]
        if turn:
            self._after = turn[-1]["uuid"]
        waiting = {r["uuid"] for r in mine}
        self._fails = {u: n for u, n in self._fails.items() if u in waiting}
        return turn

    def _still_wanted(self, uuid: str, req: dict, invite_id: str, seen: int) -> Optional[str]:
        """None while this same join still waits at the intake and the custodian has declined none from this address since they
        approved the invite (it counted `seen` then). The decline is asked for LAST: it is what must not be missed."""
        from custodian_toolbox.tools.address_lane import COUNT_LOST, DECLINED  # noqa: PLC0415
        pending, via = self._intake.pending_with_invites(self._dep)
        stands = self._intake.declined(self._dep, uuid)
        said = stands["declines"]
        if type(said) is not int or type(seen) is not int or said < seen:
            return COUNT_LOST
        if said > seen:
            return DECLINED
        now = next((r for r in pending if isinstance(r, dict) and r.get("uuid") == uuid), None)
        if now is None:
            return "the join was answered meanwhile"
        if now != req or ((via or {}).get(uuid) or {}).get("invite_id") != invite_id:
            return "the join was sent again meanwhile: it is looked at anew"
        return BY_HAND if stands["seating"] else None

    def _one(self, uuid: str, req: dict, came: dict, report: dict) -> Optional[dict]:
        if uuid in self._stuck:
            return {"decision": "route", "reason": "what an earlier run gave this address is looked at first"}
        if self._fails.get(uuid, 0) >= MAX_FAILS:
            return {"decision": "route", "reason": f"the seat did not finish in {MAX_FAILS} tries; the custodian finishes it by "
                                                   f"hand{self._book_said(uuid)}"}
        existing = self._ledger.existing(uuid)
        begun = self._ledger.began(uuid, came["invite_id"]) if existing is None else None
        if begun:                                                                 # a new approval may try anew
            return {"decision": "route", "reason": begun}
        asked: list = []

        def wanted(seen: int) -> Optional[str]:
            asked.append(seen)
            return self._still_wanted(uuid, req, came["invite_id"], seen)

        def waits() -> Optional[str]:                           # as it was asked just before
            return wanted(asked[-1]) if asked else self._waits(uuid)
        res = self._seat(packet=req, invite_id=came["invite_id"], invite_first_use=came.get("first_use"), enabled=self._enabled,
                         existing=existing, on_begin=lambda: self._begin(uuid, came["invite_id"], waits),
                         on_provisioned=lambda coords: self._ledger.set_existing(uuid, coords),
                         on_give=lambda: self._ledger.give(uuid, came["invite_id"], req.get("address")),
                         still_wanted=wanted) or {}
        decision = dict(res.get("decision") or {"decision": "route", "reason": "the rule answered nothing"})
        if res.get("status") == "not_mine":
            return None
        if res.get("status") == "seated":
            return self._answer(uuid, req, came["invite_id"], res, decision, report)
        if decision.get("decision") == "failed":
            self._fails[uuid] = self._fails.get(uuid, 0) + 1
        return decision

    def _book_said(self, uuid: str) -> str:
        book = self._ledger.existing(uuid)
        return (f", naming channel {book['channel_id']} as their principal book, or a second one is made" if book else "")

    def _answer(self, uuid: str, req: dict, invite_id: str, res: dict, decision: dict, report: dict) -> dict:
        """Send the seat's answer; never over a decline. One that is not taken counts as a run that did not finish."""
        why = None
        try:
            why = self._still_wanted(uuid, req, invite_id, res["declines"])
            if why is None:
                self._ledger.answering(uuid, invite_id, res["join_response"])       # BEFORE it is sent
            if why is None and (self._intake.respond(self._dep, res["join_response"], if_declines=res["declines"])
                                or {}).get("declined") is not False:
                why = "the custodian declined it at the same moment (or the intake did not say), and its answer may have gone"
        except Exception as exc:  # noqa: BLE001 — the seat stands
            self._fails[uuid] = self._fails.get(uuid, 0) + 1
            report["errors"].append({"uuid": uuid, "error": f"{self.WORDS} respond: {type(exc).__name__}"})
            return {**decision, "answer_delivered": False,
                    "reason": f"{decision.get('reason')}; the answer was not delivered ({type(exc).__name__})"}
        if why is not None:
            self._fails[uuid] = self._fails.get(uuid, 0) + 1
            return {**decision, "decision": "failed", "answer_delivered": False, "reason": (
                f"{decision.get('reason')}, but {why}. THEY HAVE THEIR ACCESS now. If they were declined it is taken off next; to end it yourself: revoke_access")}
        report["seated"] += 1
        self._clear(uuid, invite_id, report)                    # when it could not: the next cycle finds it accepted and settles it
        return decision


__all__ = ["AddressInviteLane", "IntakeAddressLedger", "answer_digest", "MAX_FAILS"]
