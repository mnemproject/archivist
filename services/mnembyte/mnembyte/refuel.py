"""Fee refuel (mnembyte.net plan row A5): the drive's seat pays a fee for every commit it pushes. Before a push,
the seat's free balance is checked; below a threshold, a FLOAT seat tops it up. An empty float stops the write
with a sentence a person can act on — never a chain error from deep inside a push — and raises an alarm first.

    seat balance  <  threshold          →  float sends (target − balance) to the seat, keep-alive
    float balance <  float_floor        →  alarm (once per cooldown)
    float cannot cover the shortfall    →  the write still goes ahead while the seat holds at least `minimum`
                                           (it can pay for many commits yet); below that, FloatEmpty: the write
                                           does not start, nothing was staged on chain

It runs on the push path, so it is cheap when nothing is needed: one balance read, and a top-up's transfer only
when the seat is low. A transfer is not visible to a balance read until its block lands, so after a top-up the
seat is treated as funded for `settle_seconds` rather than topped up again by the next push (one transfer, not
a burst of them).

Configuration (deploy.refuel_from_env):
    MNEMBYTE_FLOAT_MNEMONIC        the float seat's words (Secret Manager); absent ⇒ no refuel (tenant drives)
    MNEMBYTE_REFUEL_THRESHOLD_MAI  top up when the seat holds less than this   (default 2)
    MNEMBYTE_REFUEL_TARGET_MAI     top up to this                               (default 5)
    MNEMBYTE_FLOAT_FLOOR_MAI       alarm when the float holds less than this    (default 10)
    MNEMBYTE_SEAT_MINIMUM_MAI      with a dry float, keep writing while the seat holds this (default 0.5)
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

log = logging.getLogger("mnembyte.refuel")

PLANCKS_PER_MAI = 10 ** 12


#: what a keep-alive transfer needs on top of the amount it sends: the float's own fee and its existential deposit.
#: A float holding less than `need + TRANSFER_MARGIN` is treated as empty — so a nearly-empty float answers with
#: FloatEmpty's sentence, not a ChainError from inside the transfer.
TRANSFER_MARGIN = 10 ** 10            # 0.01 MAI


class FloatEmpty(RuntimeError):
    """The fee float cannot cover the seat's top-up. The write must not start."""


def mai(x: float) -> int:
    return int(round(float(x) * PLANCKS_PER_MAI))


def _fmt(plancks: int) -> str:
    return f"{plancks / PLANCKS_PER_MAI:.4f} MAI"


class Refuel:
    """`balance(address) -> plancks` and `transfer(dest, plancks)` (signed by the float) are the chain seams;
    `alarm(message)` is told when the float runs low or dry."""

    def __init__(self, *, seat: str, float_address: str, balance: Callable[[str], int],
                 transfer: Callable[[str, int], Any], threshold: int, target: int, float_floor: int,
                 alarm: Optional[Callable[[str], None]] = None, clock: Callable[[], float] = time.monotonic,
                 settle_seconds: float = 30.0, alarm_every: float = 3600.0, minimum: int = 0):
        if not (0 < threshold <= target):
            raise ValueError("refuel needs 0 < threshold <= target")
        if seat == float_address:
            raise ValueError("the float must be a different seat from the one it refuels")
        self.seat, self.float_address = seat, float_address
        self.balance, self.transfer = balance, transfer
        self.threshold, self.target, self.float_floor = int(threshold), int(target), int(float_floor)
        if not (0 <= int(minimum) < self.threshold):
            raise ValueError("refuel needs 0 <= minimum < threshold")
        self.minimum = int(minimum)
        self.alarm = alarm or (lambda m: log.error("%s", m))
        self.clock = clock
        self.settle_seconds, self.alarm_every = float(settle_seconds), float(alarm_every)
        self._lock = threading.Lock()
        self._settled_until = 0.0
        self._last_alarm = -1e18
        self.topups = 0

    def _raise_alarm(self, message: str) -> None:
        now = self.clock()
        if now - self._last_alarm >= self.alarm_every:
            self._last_alarm = now
            try:
                self.alarm(message)
            except Exception:  # noqa: BLE001 — an alarm that fails must not stop the write it warns about
                log.exception("mnembyte: the refuel alarm could not be raised")

    def __call__(self) -> None:
        """Make sure the seat can pay for the push about to happen. Raises FloatEmpty when it cannot."""
        with self._lock:
            if self.clock() < self._settled_until:
                return
            have = int(self.balance(self.seat))
            if have >= self.threshold:
                return
            need = self.target - have
            pool = int(self.balance(self.float_address))
            if pool - need < self.float_floor:
                self._raise_alarm(f"mnembyte fee float is low: {_fmt(pool)} at {self.float_address}; "
                                  f"the seat {self.seat} holds {_fmt(have)} and needs {_fmt(need)}")
            if pool < need + TRANSFER_MARGIN:
                if self.minimum > 0 and have >= self.minimum:
                    return                     # the seat can still pay; the alarm above has said the float is dry
                raise FloatEmpty(
                    "mnembyte cannot save right now: the drive has run out of chain fees. The operator has been "
                    "told; try again later. Nothing was saved.")
            try:
                self.transfer(self.seat, need)
                self.topups += 1
            finally:
                # settle even when the transfer's outcome is unknown (a timeout while waiting for inclusion): a
                # second `need` must not be sent while the first may still land
                self._settled_until = self.clock() + self.settle_seconds
            log.warning("mnembyte: topped the seat up by %s from the float (it held %s)", _fmt(need), _fmt(have))
