"""The status ledger for parallel mail work — leases, a state machine per thread, idempotency, QC verdicts and
run records (W3b, docs/websites-build-plan.md S6).

One routine run is a DISPATCHER that hands each unread thread to its own worker, in parallel. The ledger is what
keeps that honest:

  * a LEASE per thread (`status/leases/<thread>.json`): created atomically; a thread leased by a live run is
    skipped by every other run; a dead run's lease expires;
  * a STATE per thread (`status/threads/<thread>.json`) that moves only along its edges, only by the lease holder,
    each move carrying who/when and its evidence (a Gmail id, a jti, a note path);
  * an IDEMPOTENCY KEY on every side effect (`status/keys/<sha256>.json`): reserved BEFORE the act, so a retried
    worker never sends twice or mints twice — a repeat returns the answer recorded the first time;
  * a QC verdict per thread, written by a fresh checker that compares the sources of truth, not the worker's
    report; "done" is the checker's word;
  * a RUN record (`status/runs/<run>.json`) with its counts.

`StatusStore` is the atomic seam: create-if-absent, compare-and-swap by generation, read, delete. `MemoryStatus`
is the test double; `GcsStatus` uses the bucket's generation preconditions (`if_generation_match=0` is create-if-
absent). The ledger is operational state, not archive content — it lives in the hands' private bucket.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from typing import Optional, Protocol

LEASE_SECONDS = 3000              # a run gets 50 minutes (a re-claim by the holder renews); a dead run frees its threads
KEY_PENDING_SECONDS = 600         # a key whose act never reported back (or whose outcome is unknown) blocks retries this long
KEY_TTL_SECONDS = 7 * 86400       # a recorded answer is replayed for a week, then forgotten (it may hold a capability URL)

STATES = ("claimed", "understood", "proposed", "acting", "replied", "noted", "labelled", "done", "deferred", "failed")
EDGES = {
    "claimed": {"understood", "deferred", "failed"},
    "understood": {"proposed", "acting", "deferred", "failed"},
    "proposed": {"replied", "failed"},
    "acting": {"replied", "noted", "failed"},      # an act with no reply to send goes straight to its note
    "replied": {"noted", "failed"},
    "noted": {"labelled", "failed"},
    "labelled": {"done", "deferred", "failed"},
    "done": set(),
    "deferred": set(),
    "failed": set(),
}
TERMINAL = {"done", "deferred", "failed"}
QC_VERDICTS = ("pass", "fail")

_THREAD = re.compile(r"[0-9a-fA-F]{6,32}")        # a Gmail thread id, as /mail/reply accepts it
_RUN = re.compile(r"[A-Za-z0-9_-]{4,80}")


class LedgerError(ValueError):
    """A refused move. `status` is the HTTP status the hands answer."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


class StatusStore(Protocol):
    def read(self, name: str) -> tuple:
        """`(data dict | None, generation | None)`."""

    def create(self, name: str, data: dict) -> bool:
        """Write only if absent; False when it exists."""

    def replace(self, name: str, data: dict, generation) -> bool:
        """Write only if the current generation is `generation`; False when it moved."""

    def delete(self, name: str, generation) -> bool:
        """Delete only if the current generation is `generation`."""


class MemoryStatus:
    def __init__(self):
        self._data: dict = {}
        self._lock = threading.Lock()
        self._gen = 0

    def read(self, name: str) -> tuple:
        with self._lock:
            got = self._data.get(name)
            return (json.loads(got[0]), got[1]) if got else (None, None)

    def create(self, name: str, data: dict) -> bool:
        with self._lock:
            if name in self._data:
                return False
            self._gen += 1
            self._data[name] = (json.dumps(data), self._gen)
            return True

    def replace(self, name: str, data: dict, generation) -> bool:
        with self._lock:
            got = self._data.get(name)
            if not got or got[1] != generation:
                return False
            self._gen += 1
            self._data[name] = (json.dumps(data), self._gen)
            return True

    def delete(self, name: str, generation) -> bool:
        with self._lock:
            got = self._data.get(name)
            if not got or got[1] != generation:
                return False
            del self._data[name]
            return True


class GcsStatus:  # pragma: no cover — live wiring; the seam is exercised through MemoryStatus
    def __init__(self, bucket: str, *, client=None):
        from google.cloud import storage
        self.bucket = (client or storage.Client()).bucket(bucket)

    def read(self, name: str) -> tuple:
        """Data and generation from ONE object generation (the download is pinned to the generation read)."""
        from google.api_core.exceptions import NotFound, PreconditionFailed
        for _ in range(3):
            blob = self.bucket.get_blob(name)
            if blob is None:
                return None, None
            try:
                return json.loads(blob.download_as_bytes(if_generation_match=blob.generation)), blob.generation
            except (NotFound, PreconditionFailed):
                continue                                  # it moved between the two calls: read it again
        return None, None

    def _put(self, name: str, data: dict, generation) -> bool:
        from google.api_core.exceptions import PreconditionFailed
        try:
            self.bucket.blob(name).upload_from_string(json.dumps(data), content_type="application/json",
                                                      if_generation_match=generation)
            return True
        except PreconditionFailed:
            return False

    def create(self, name: str, data: dict) -> bool:
        return self._put(name, data, 0)

    def replace(self, name: str, data: dict, generation) -> bool:
        if generation is None:                            # None is NO precondition in the client: never a blind write
            return False
        return self._put(name, data, generation)

    def delete(self, name: str, generation) -> bool:
        if generation is None:                            # None is NO precondition in the client: never a blind delete
            return False
        from google.api_core.exceptions import NotFound, PreconditionFailed
        try:
            self.bucket.blob(name).delete(if_generation_match=generation)
            return True
        except (PreconditionFailed, NotFound):
            return False


def check_thread(thread_id) -> str:
    if not isinstance(thread_id, str) or not _THREAD.fullmatch(thread_id):
        raise LedgerError(400, "thread_id is a Gmail thread id (hex)")
    return thread_id.lower()                     # one thread, one name: object names are case-sensitive


def check_run(run_id) -> str:
    if not isinstance(run_id, str) or not _RUN.fullmatch(run_id):
        raise LedgerError(400, "run_id is 4–80 url-safe characters")
    return run_id


class Ledger:
    """The rules over a `StatusStore`. Every method is a single CAS round — a lost race is a refusal (409),
    never a silent overwrite."""

    def __init__(self, store: StatusStore, *, clock):
        self.store, self.clock = store, clock

    # -- leases ------------------------------------------------------------------------------------------
    def claim(self, thread_id: str, run_id: str) -> dict:
        """A lease for `run_id` — new, a takeover of an expired one, or the holder's RENEWAL — and the thread's
        record carrying the same lease identity (a move is checked against both; the #812 gate). A claim whose
        thread record cannot be written gives its lease back and is refused."""
        thread_id, run_id = check_thread(thread_id), check_run(run_id)
        now = self.clock()
        lease = {"thread_id": thread_id, "run_id": run_id, "claimed_at": now, "expires_at": now + LEASE_SECONDS}
        name = f"status/leases/{thread_id}.json"
        if not self.store.create(name, lease):
            have, gen = self.store.read(name)
            if have and have.get("run_id") != run_id and have.get("expires_at", 0) > now:
                raise LedgerError(409, f"thread {thread_id} is leased by run {have.get('run_id')}")
            if have and have.get("run_id") == run_id:
                lease["claimed_at"] = have.get("claimed_at", now)     # a renewal keeps the lease's identity
            if not self.store.replace(name, lease, gen):
                raise LedgerError(409, f"thread {thread_id} was claimed by another run just now")
        if not self._enter(thread_id, lease):
            have, gen = self.store.read(name)
            if have and have.get("run_id") == run_id and have.get("claimed_at") == lease["claimed_at"]:
                self.store.delete(name, gen)
            raise LedgerError(409, f"the thread record of {thread_id} moved — claim it again")
        return lease

    @staticmethod
    def _identity(lease: dict) -> dict:
        return {"run_id": lease.get("run_id"), "claimed_at": lease.get("claimed_at")}

    def _enter(self, thread_id: str, lease: dict) -> bool:
        """Bind the thread record to this lease, in ONE CAS (retried a few times on a lost race). A fresh thread
        or a finished cycle starts a new cycle at `claimed`; a takeover mid-cycle keeps the state (the new holder
        continues what the dead run left)."""
        name = f"status/threads/{thread_id}.json"
        ident = self._identity(lease)
        for _ in range(4):
            have, gen = self.store.read(name)
            step = {"state": "claimed", "at": lease["claimed_at"], "run_id": lease["run_id"]}
            if have is None:
                if self.store.create(name, {"thread_id": thread_id, "state": "claimed", "cycle": 1, "lease": ident,
                                            "qc": None, "history": [step]}):
                    return True
                continue
            if have.get("lease") == ident:
                return True                       # already bound to THIS lease (a renewal, a heartbeat, a retry) —
                                                  # a finished cycle stays finished, so its checker can grade it
            if have.get("state") in TERMINAL:
                out = {**have, "state": "claimed", "cycle": int(have.get("cycle", 1)) + 1, "qc": None,
                       "lease": ident, "history": (have.get("history") or [])[-40:] + [step]}
            else:
                out = {**have, "lease": ident}
            if self.store.replace(name, out, gen):
                return True
        return False

    def _holder(self, thread_id: str, run_id: str) -> dict:
        have, _ = self.store.read(f"status/leases/{thread_id}.json")
        if not have or have.get("run_id") != run_id or have.get("expires_at", 0) <= self.clock():
            raise LedgerError(409, f"run {run_id} does not hold thread {thread_id}")
        return have

    def release(self, thread_id: str, run_id: str) -> None:
        name = f"status/leases/{check_thread(thread_id)}.json"
        have, gen = self.store.read(name)
        if have and have.get("run_id") == check_run(run_id):
            self.store.delete(name, gen)

    # -- the state machine -------------------------------------------------------------------------------
    def move(self, thread_id: str, run_id: str, to: str, *, evidence=None) -> dict:
        thread_id, run_id = check_thread(thread_id), check_run(run_id)
        if to not in STATES:
            raise LedgerError(400, f"state is one of {STATES}")
        ev = {} if evidence is None else evidence
        if not isinstance(ev, dict) or len(ev) > 10 or any(
                not isinstance(k, str) or len(k) > 40 or not isinstance(v, (str, int)) or isinstance(v, bool)
                or len(str(v)) > 300 for k, v in ev.items()):
            raise LedgerError(400, "evidence is at most 10 short string/number fields")
        lease = self._holder(thread_id, run_id)
        name = f"status/threads/{thread_id}.json"
        have, gen = self.store.read(name)
        if not have:
            raise LedgerError(409, "the thread was never claimed")
        if have.get("lease") != self._identity(lease):             # the record belongs to THIS lease (no TOCTOU)
            raise LedgerError(409, f"run {run_id} does not hold thread {thread_id}")
        if to not in EDGES.get(have.get("state"), set()):
            raise LedgerError(409, f"a {have.get('state')} thread does not become {to}")
        step = {"state": to, "at": self.clock(), "run_id": run_id, "evidence": ev}
        out = {**have, "state": to, "history": (have.get("history") or [])[-40:] + [step]}
        if not self.store.replace(name, out, gen):
            raise LedgerError(409, "the thread moved under you — read it again")
        return out

    def qc(self, thread_id: str, run_id: str, verdict: str, *, checks: list, failed=None) -> dict:
        """The CHECKER's verdict on a finished cycle, written ONCE: the checker is never a run that worked this
        cycle (a worker does not grade itself), a `fail` names one of its `checks`, a `pass` names none, and a
        fail marks the cycle `failed` (S6: needs attention)."""
        thread_id, run_id = check_thread(thread_id), check_run(run_id)
        if verdict not in QC_VERDICTS:
            raise LedgerError(400, "verdict is pass or fail")
        if not isinstance(checks, list) or not checks or len(checks) > 20 or \
                any(not isinstance(c, str) or not c or len(c) > 200 for c in checks):
            raise LedgerError(400, "checks lists what was compared (1–20 lines of at most 200 characters)")
        if verdict == "fail" and (not isinstance(failed, str) or failed not in checks):
            raise LedgerError(400, "a fail names the failed check, one of its checks")
        if verdict == "pass" and failed is not None:
            raise LedgerError(400, "a pass names no failed check")
        name = f"status/threads/{thread_id}.json"
        have, gen = self.store.read(name)
        if not have or have.get("state") not in TERMINAL:
            raise LedgerError(409, "a verdict is for a finished cycle (done, deferred or failed)")
        if have.get("qc"):
            raise LedgerError(409, "this cycle already has its verdict")
        history = have.get("history") or []
        start = max((n for n, h in enumerate(history) if h.get("state") == "claimed"), default=0)
        if run_id in {h.get("run_id") for h in history[start:]}:
            raise LedgerError(409, "a run that worked this cycle does not grade it")
        out = {**have, "qc": {"verdict": verdict, "checks": checks, "failed": failed, "by_run": run_id,
                              "at": self.clock()}}
        if verdict == "fail" and have.get("state") != "failed":
            out["state"] = "failed"
            out["history"] = history[-40:] + [{"state": "failed", "at": self.clock(), "run_id": run_id,
                                              "evidence": {"qc": failed[:300]}}]
        if not self.store.replace(name, out, gen):
            raise LedgerError(409, "the thread moved under you — read it again")
        return out

    def thread(self, thread_id: str) -> Optional[dict]:
        have, _ = self.store.read(f"status/threads/{check_thread(thread_id)}.json")
        return have

    # -- runs ---------------------------------------------------------------------------------------------
    def run(self, run_id: str, counts: dict, *, finished: bool = False) -> dict:
        run_id = check_run(run_id)
        if not isinstance(counts, dict) or len(counts) > 20 or \
                any(not isinstance(k, str) or len(k) > 40 or not isinstance(v, int) or isinstance(v, bool) or v < 0
                    for k, v in counts.items()):
            raise LedgerError(400, "counts are at most 20 non-negative integers")
        name = f"status/runs/{run_id}.json"
        have, gen = self.store.read(name)
        now = self.clock()
        out = {"run_id": run_id, "started_at": (have or {}).get("started_at", now), "counts": counts}
        if finished:
            out["finished_at"] = now
        ok = self.store.create(name, out) if have is None else self.store.replace(name, out, gen)
        if not ok:
            raise LedgerError(409, "the run record moved under you — send it again")
        return out

    def run_record(self, run_id: str) -> Optional[dict]:
        have, _ = self.store.read(f"status/runs/{check_run(run_id)}.json")
        return have

    # -- idempotency ---------------------------------------------------------------------------------------
    # A key is bound to ITS request (the #812 gate): the record holds a fingerprint of the route and the
    # canonical body; a replay or an in-flight answer for a different request is a 422, never the old answer.

    @staticmethod
    def fingerprint(scope: str, body: dict) -> str:
        clean = {k: v for k, v in body.items() if k != "idempotency_key"}
        return hashlib.sha256((scope + "\n" + json.dumps(clean, sort_keys=True, separators=(",", ":"),
                                                         default=str)).encode("utf-8")).hexdigest()

    def _key_name(self, scope: str, key: str) -> str:
        return "status/keys/" + hashlib.sha256(f"{scope}\n{key}".encode("utf-8")).hexdigest() + ".json"

    def reserve(self, key, *, scope: str = "", fingerprint: str = "", token: str = "") -> Optional[dict]:
        """Before a side effect: None = go ahead (the key is now reserved for THIS request); a dict = the answer
        recorded the first time for the SAME request (do NOT act again). A different request under the same key
        is a 422; a key in flight, or whose outcome is unknown, is a 409 until it goes stale."""
        if not isinstance(key, str) or not 8 <= len(key) <= 200 or re.search(r"[\x00-\x1f\x7f]", key):
            raise LedgerError(400, "an idempotency key is 8–200 characters on one line")
        name, now = self._key_name(scope, key), self.clock()
        fresh = {"state": "pending", "at": now, "fingerprint": fingerprint, "token": token}
        if self.store.create(name, fresh):
            return None
        have, gen = self.store.read(name)
        if have is None:
            if self.store.create(name, fresh):
                return None
            raise LedgerError(409, "that act is already in flight")
        expired = (have.get("state") == "done" and have.get("at", 0) + KEY_TTL_SECONDS <= now) or \
            (have.get("state") in ("pending", "unknown") and have.get("at", 0) + KEY_PENDING_SECONDS <= now)
        if not expired:
            if have.get("fingerprint", "") != fingerprint:
                raise LedgerError(422, "that idempotency key was used for a different request")
            if have.get("state") == "done":
                return have["result"]
            raise LedgerError(409, "that act is in flight, or its outcome is not yet known — try again later")
        if not self.store.replace(name, fresh, gen):
            raise LedgerError(409, "that act is already in flight")
        return None

    def _mine(self, have: Optional[dict], token: str) -> bool:
        """The reservation is still THIS request's (a late act never writes over a retaken key)."""
        return have is not None and have.get("state") in ("pending", "unknown") and have.get("token", "") == token

    def finish(self, key: str, status: int, body: dict, *, scope: str = "", token: str = "") -> None:
        """After a side effect that HAPPENED (2xx): record its answer under the key."""
        name = self._key_name(scope, key)
        have, gen = self.store.read(name)
        if self._mine(have, token):
            self.store.replace(name, {**have, "state": "done", "at": self.clock(),
                                      "result": {"status": int(status), "body": body}}, gen)

    def abandon(self, key: str, *, scope: str = "", token: str = "") -> None:
        """After a refusal made BEFORE acting: free the key so a retry may act."""
        name = self._key_name(scope, key)
        have, gen = self.store.read(name)
        if self._mine(have, token) and have.get("state") == "pending":
            self.store.delete(name, gen)

    def unknown(self, key: str, *, scope: str = "", token: str = "") -> None:
        """After a failure whose outcome is UNKNOWN (a 5xx — the mail may have gone, the link may exist): keep the
        key blocked, so a retry does not act again until the reservation goes stale."""
        name = self._key_name(scope, key)
        have, gen = self.store.read(name)
        if self._mine(have, token) and have.get("state") == "pending":
            self.store.replace(name, {**have, "state": "unknown", "at": self.clock()}, gen)
