"""The deposit push's loop half (docs/design/admit-this-address.md §3.6, VA3): when a machine deposits through a machine
invite, tell the person's other interactive machines (`custodian_toolbox.machine_deposit_push`), inside the ordinary
tick (cycle step 0g). A WRITE to the person's principal books (sealed notices), never a request, never an admission:
the custodian forwards, the person's own machine signs.

  * OFF unless `AUTOAPPROVER_MACHINE_PUSH` is `1` / `true` / `on` / `yes` (its own switch; a push anchors a sealed
    message per recipient machine, so it is opt-in). Needs the intake and a people directory, like the lanes beside it.
  * ONCE per (deposit, recipient): the toolbox derives the id from both, and this lane remembers in process which
    deposits it has told (every recipient delivered), so an idle tick does nothing. A restart forgets, and re-tells a
    still-pending deposit once (the same leaf, superseded in place).
  * A deposit with a notice that could not be sealed is retried next tick. At most `MAX_PER_CYCLE` DEPOSITS are told a
    cycle (each counts once, however many machines it is told to; the limit is handed to the push).
  * The push gets EVERY pending deposit and the set already told (`skip=`): the per-invite cap of three is chosen from all
    of an invite's deposits, then the told ones are left out. Filtering the told ones first would let the cap slide onto
    the next three each cycle, so a flood of deposits on one invite would be told, three a cycle, without end.
A fault is isolated and reported by exception TYPE only; nothing secret is logged."""
from __future__ import annotations

from typing import Any, Callable, Mapping, Optional

MACHINE_PUSH_ENV = "AUTOAPPROVER_MACHINE_PUSH"
MAX_PER_CYCLE = 25


def machine_push_enabled(env: Optional[Mapping[str, str]]) -> bool:
    return str((env or {}).get(MACHINE_PUSH_ENV, "")).strip().lower() in ("1", "true", "on", "yes")


class DepositPushLane:
    """Injected collaborators (duck-typed, so the cycle test runs offline):
      - `intake` — `list_deposits(dep)` (as `machine_requests.IntakeMachineClient`)
      - `push`   — `push(deposits=, now=, skip=, limit=) -> {told: [{deposit_uuid, delivered, ...}], folded, skipped}`; live this is
                   `custodian_toolbox.machine_deposit_push.push_deposit_notices` over the hand's context
      - `now`    — ISO time
    """

    def __init__(self, *, intake: Any, push: Callable[..., dict], deployment: dict, now: Callable[[], str]) -> None:
        self._intake, self._push, self._name, self._now = intake, push, deployment["deployment_name"], now
        self._told: set = set()
        self.errors: list = []

    def drain(self) -> dict:
        self.errors = []
        try:
            deposits = list(self._intake.list_deposits(self._name))
        except Exception as exc:  # noqa: BLE001
            self.errors.append({"uuid": None, "error": f"machine_push deposits: {type(exc).__name__}"})
            return {"told": 0, "errors": list(self.errors)}
        if not deposits:
            return {"told": 0, "errors": []}
        try:
            out = self._push(deposits=deposits, now=self._now(), skip=set(self._told), limit=MAX_PER_CYCLE)
        except Exception as exc:  # noqa: BLE001 — never a traceback carrying a value
            self.errors.append({"uuid": None, "error": f"machine_push: {type(exc).__name__}"})
            return {"told": 0, "errors": list(self.errors)}
        failed = {t.get("deposit_uuid") for t in out.get("told", ()) if not t.get("delivered")}
        sent = {t.get("deposit_uuid") for t in out.get("told", ())} - failed
        # a deposit the push skipped for good (no other machine, closed invite) is not retried every tick either, but a
        # skip because the person has no OTHER interactive machine may change: only told ones are remembered
        if len(self._told) >= 5000:
            self._told.clear()
        self._told.update(sent)
        for uuid in failed:
            self.errors.append({"uuid": uuid, "error": "machine_push: a notice could not be sealed"})
        return {"told": len(sent), "errors": list(self.errors)}
