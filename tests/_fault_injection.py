"""Deterministic fault injectors for the robustness suites — a crash/failure at a CHOSEN operation,
never a random or timed one.

``FaultyChain`` wraps a ``MetariumFake`` (same substrate-client protocol) and fires a scheduled fault
on the Nth matching extrinsic:
- ``mode="raise"``            — raise BEFORE applying (a crash mid-extrinsic: state NOT mutated);
- ``mode="fail_receipt"``     — return a failed receipt WITHOUT applying (the pallet rejected it);
- ``mode="applied_then_raise"`` — apply first, THEN raise (the write landed but the caller never saw
  the receipt — the self-heal / redrive case);
- ``mode="drop"``             — return a SUCCESS receipt WITHOUT applying (the silently-lost write:
  the caller believes it landed; only a verify-before-CAS read can catch it).

``FaultyBackend`` wraps a content-store ``Backend``:
- ``fail_nth_write`` — the Nth write raises IOError (a put that failed mid-flight);
- ``drop_nth_write`` — the Nth write silently no-ops (a put that "succeeded" from the caller's view
  but the object never landed — the cloud partial-write / local≠cloud desync class);
- ``delay``          — a no-op hook a test can point at ``threading.Event().wait`` to widen a race
  window deterministically.

All faults are keyed on monotonic per-op COUNTERS, never wall-clock — runs are reproducible.
"""
from __future__ import annotations

import threading

from _metarium_fake import _Receipt


class InjectedCrash(RuntimeError):
    """The injected mid-operation crash. A distinct type so tests can assert they hit the
    injection and not an unrelated failure."""


class FaultyChain:
    """Wrap a MetariumFake with a deterministic fault schedule.

    ``faults`` is a list of rules: ``{"fn": <extrinsic fn>, "nth": N, "mode": <mode>,
    "channel_id": cid?}`` — the rule fires exactly once, on the Nth extrinsic matching
    ``fn`` (and ``channel_id`` when given; 1-based count of MATCHING calls).

    Note: the fake's ``sudo`` path re-enters ITS OWN submit_extrinsic for the inner call, so a
    rule on an inner fn does not fire through a sudo wrapper — target ``"sudo"`` itself for that.
    """

    def __init__(self, inner, faults=None):
        self.inner = inner
        self.faults = [dict(f) for f in (faults or [])]
        self.fired = []                      # the rules that have gone off, in order (for assertions)
        self._counts = {}                    # (fn, channel_id-or-None) -> matching-call count
        self._lock = threading.Lock()        # counters stay exact under threaded races

    def add_fault(self, *, fn, nth=1, mode="raise", channel_id=None):
        self.faults.append({"fn": fn, "nth": nth, "mode": mode, "channel_id": channel_id})

    # -- the substrate-client protocol: intercept submit, delegate the rest -------------------
    def get_block_hash(self, block_id):
        return self.inner.get_block_hash(block_id)

    def compose_call(self, module, fn, params):
        return self.inner.compose_call(module, fn, params)

    def create_signed_extrinsic(self, call, keypair):
        return self.inner.create_signed_extrinsic(call, keypair)

    def query(self, module, storage, params):
        return self.inner.query(module, storage, params)

    def query_map(self, module, storage, params):
        return self.inner.query_map(module, storage, params)

    def submit_extrinsic(self, ext, wait_for_inclusion=True):
        fn = ext["call"]["fn"]
        cid = ext["call"]["params"].get("channel_id")
        rule = self._match(fn, cid)
        if rule is None:
            return self.inner.submit_extrinsic(ext, wait_for_inclusion)
        mode = rule.get("mode", "raise")
        if mode == "raise":                  # crash BEFORE the transition applies
            raise InjectedCrash(f"injected crash before {fn} (channel {cid})")
        if mode == "fail_receipt":           # the pallet rejected it; nothing applied
            return _Receipt(False, "InjectedFailure")
        if mode == "drop":                   # "succeeded" — but the transition never applied
            return _Receipt()
        if mode == "applied_then_raise":     # the transition landed; the caller never hears back
            receipt = self.inner.submit_extrinsic(ext, wait_for_inclusion)
            raise InjectedCrash(f"injected crash after {fn} applied (channel {cid})")
        raise ValueError(f"unknown fault mode {mode!r}")

    def _match(self, fn, cid):
        with self._lock:
            for rule in self.faults:
                if rule.get("_spent") or rule["fn"] != fn:
                    continue
                if rule.get("channel_id") is not None and rule["channel_id"] != cid:
                    continue
                key = (fn, rule.get("channel_id"))
                self._counts[key] = self._counts.get(key, 0) + 1
                if self._counts[key] == rule.get("nth", 1):
                    rule["_spent"] = True
                    self.fired.append(rule)
                    return rule
                return None                  # counted this call against the first live rule only
            return None


class FaultyBackend:
    """Wrap a content-store Backend with deterministic write faults. Reads pass through untouched
    (integrity-on-read is the ContentStore's own job)."""

    def __init__(self, inner, *, fail_nth_write=None, drop_nth_write=None, delay=None):
        self.inner = inner
        self.fail_nth_write = fail_nth_write
        self.drop_nth_write = drop_nth_write
        self.delay = delay                   # a callable hook (e.g. Event.wait); None = no-op
        self.writes = 0                      # attempts, counted whether or not the blob already exists
        self.dropped = []                    # kuris whose writes were silently swallowed
        self._lock = threading.Lock()

    def write(self, kuri: str, data: bytes) -> None:
        with self._lock:
            self.writes += 1
            n = self.writes
        if self.delay is not None:
            self.delay()
        if self.fail_nth_write is not None and n == self.fail_nth_write:
            raise IOError(f"injected put failure on write #{n} ({kuri})")
        if self.drop_nth_write is not None and n == self.drop_nth_write:
            self.dropped.append(kuri)        # "succeeded" from the caller's view; blob never lands
            return
        self.inner.write(kuri, data)

    def read(self, kuri: str) -> bytes:
        return self.inner.read(kuri)

    def exists(self, kuri: str) -> bool:
        return self.inner.exists(kuri)

    def delete(self, kuri: str) -> None:
        self.inner.delete(kuri)
