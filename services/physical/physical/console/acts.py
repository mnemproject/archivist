"""Confirmation sheets and the act log (docs/chain-console-plan.md §5, F2.1).

Nothing the console does to this machine happens on the request that asks for it. The request PREPARES an
act: a pending record holding exactly what will run (its kind, its target, the lines the sheet shows, the
command if there is one) and who may confirm it. The browser is sent to that act's sheet, and only
**Confirm** on the sheet runs it, once.

- A pending act expires after `TTL` seconds; confirming it later is refused.
- Confirming takes the act out of the store BEFORE anything is checked or run, so a double click or a
  replayed form runs it at most once.
- An act that needs sign-in names the addresses that may confirm it (the chain's identities here). The
  check happens at CONFIRM time against the session that confirms, not when the sheet is shown: a sheet
  opened while signed in and confirmed after signing out is refused.
- Every confirmed or refused act is one line in `acts.jsonl` beside the watch list, owner-only and
  append-only: when, kind, target, the signed-in address and the outcome. A confirmed act writes a
  "started" line before it runs, so a crash mid-act still leaves a trace. No command output, no secrets.
- A REVEAL act (S4c: "Show my console password") returns a secret from `run()`. Confirm answers with the page that
  shows it, once, `no-store`, instead of redirecting with a notice (a URL would keep it). The log line never holds it.
- A BACKGROUND act (F5: `arann up` / `down`, which take minutes) only launches its job when confirmed; the
  job records its own "done" or "failed" line through `record()` when it ends.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

TTL = 600.0
MAX_PENDING = 32
#: expired sheets remembered (by id) so a late Confirm is still logged as refused, not "unknown"
MAX_EXPIRED = 64


@dataclass
class Act:
    kind: str                        # e.g. "watch.forget", "service.start"
    target: str                      # what it acts on, as the log names it (a chain name, "<dep>/<service>")
    title: str                       # the sheet's heading
    lines: list[str]                 # what will happen, one plain sentence each
    run: Callable[[], str]           # does it; returns the notice shown afterwards
    command: Optional[list[str]] = None   # the exact argv, when the act runs a program
    needs_sign_in: bool = False
    local_ok: bool = False           # a local session (the one-time link of `arann ui`) may confirm it too
    facts: list = field(default_factory=list)   # (label, text or list of texts): the friendly sheet's answers
    allowed: frozenset = frozenset()      # addresses that may confirm it (when needs_sign_in)
    back: str = "/chains"            # where the browser goes afterwards
    background: bool = False         # run() only launches a job; the job calls Acts.record when it ends
    key: str = ""                    # what a pending sheet is for: a second open sheet for the same key is refused
    not_allowed_message: str = ""    # when set, a confirm by an identity that is not in `allowed` shows THIS
    fail_message: str = ""           # when set, a failed run() shows THIS (a fixed text: no title, no error text)
    reveal: bool = False             # run() returns a SECRET the Confirm response shows once (never logged, never in a URL)
    confirmed_by: Optional[str] = None    # set at confirm, before run(): who a background job's log line names
    id: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    created: float = 0.0


def _spent() -> str:
    raise ActRefused("that sheet expired")


#: what the log says when the one-time local link confirmed an act: nobody's address
LOCAL = "local link"


class ActRefused(Exception):
    """An act not run; the message is safe to show."""


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Acts:
    def __init__(self, log_path: str, *, clock: Callable[[], float]):
        self.log_path, self.clock = log_path, clock
        self._pending: dict[str, Act] = {}
        self._expired: dict[str, Act] = {}
        self._running: set = set()          # (kind, key) of keyed acts whose run() has not returned
        self._ran: dict[str, tuple[str, bool]] = {}      # act id -> (its back page, a friendly sheet?), once it was started
        self.in_hand = 0                    # how many run() calls have not returned
        self._lock = threading.Lock()

    def _purge(self, now: float) -> None:
        """Move expired sheets to the bounded tombstone list (caller holds the lock)."""
        for k in [k for k, a in self._pending.items() if now - a.created >= TTL]:
            a = self._pending.pop(k)
            a.run = _spent              # a tombstone keeps who/what for the log, never what run() captured
            self._expired[k] = a
        while len(self._expired) > MAX_EXPIRED:
            del self._expired[next(iter(self._expired))]

    def prepare(self, act: Act) -> Act:
        now = self.clock()
        act.created = now
        with self._lock:
            self._purge(now)
            if len(self._pending) >= MAX_PENDING:
                raise ActRefused("too many sheets are open; confirm or cancel one first")
            if act.key:
                if (act.kind, act.key) in self._running:
                    raise ActRefused("that is being done right now: wait for it to finish (a second one would "
                                     "undo the first)")
                for k in [k for k, a in self._pending.items() if a.key == act.key and a.kind == act.kind]:
                    old = self._pending.pop(k)          # one open sheet per key: a newer one replaces the older, so
                    old.run = _spent                    # nothing can hold the key (or make two secrets) by opening sheets
                    self._expired[k] = old
            self._pending[act.id] = act
        return act

    def sweep(self) -> None:
        """Expire old sheets now (each page view calls this), so a value an expired sheet captured leaves
        memory within one request, not whenever the next sheet happens to be prepared."""
        with self._lock:
            self._purge(self.clock())

    def get(self, act_id: str) -> Optional[Act]:
        with self._lock:
            a = self._pending.get(act_id)
        if a is None or self.clock() - a.created >= TTL:
            return None
        return a

    def cancel(self, act_id: str) -> Optional[Act]:
        with self._lock:
            act = self._pending.pop(act_id, None)
        if act is not None:
            act.run = _spent            # drop what run() captured (a secret's value) now, not at GC
        return act

    def confirm(self, act_id: str, who: Optional[str], *, local: bool = False) -> tuple[Act, str]:
        """Run the act once; (act, notice). ActRefused when it may not run, which is logged too."""
        with self._lock:
            act = self._pending.pop(act_id, None)   # spent now: a second confirm finds nothing
            late = self._expired.pop(act_id, None) if act is None else None
        if late is not None:
            self._log(late, who, "refused", "the sheet expired")
            raise ActRefused("that sheet expired; open it again")
        if act is None:
            raise ActRefused("that sheet is unknown or was already used")
        if self.clock() - act.created >= TTL:
            act.run = _spent
            self._log(act, who, "refused", "the sheet expired")
            raise ActRefused("that sheet expired; open it again")
        by_link = local and act.local_ok
        if act.needs_sign_in and not by_link:
            if not who:
                act.run = _spent            # a refused sheet is spent: drop what run() captured now
                self._log(act, who, "refused", "not signed in")
                raise ActRefused("open this page with `arann ui` first" if act.local_ok else
                                 "sign in with mnempass first")
            if who not in act.allowed:
                act.run = _spent
                self._log(act, who, "refused", "address not allowed")
                raise ActRefused(act.not_allowed_message
                                 or "the signed-in identity is not one this chain lists as its own here")
        if by_link and who not in act.allowed:
            who = LOCAL
        act.confirmed_by = who
        self._log(act, who, "started", "")
        slot = (act.kind, act.key) if act.key else None
        if slot:
            with self._lock:
                if slot in self._running:
                    self._log(act, who, "refused", "already running")
                    raise ActRefused("that is being done right now: wait for it to finish")
                self._running.add(slot)
        with self._lock:
            self.in_hand += 1
            self._ran[act_id] = (act.back, bool(act.facts))
            while len(self._ran) > MAX_EXPIRED:
                del self._ran[next(iter(self._ran))]
        try:
            notice = act.run()
        except ActRefused as ex:            # run() looked again and declined: its own words are the reason
            self._log(act, who, "refused", str(ex)[:200])
            with self._lock:
                self._ran.pop(act_id, None)
            raise
        except Exception as ex:  # noqa: BLE001 — the person sees that it failed, and the log says so
            self._log(act, who, "failed", type(ex).__name__)
            if act.fail_message:
                raise ActRefused(act.fail_message) from None
            raise ActRefused(f"{act.title}: failed ({type(ex).__name__}: {str(ex)[:200]})") from ex
        finally:
            with self._lock:
                self.in_hand -= 1
            if slot:
                with self._lock:
                    self._running.discard(slot)
        if not act.background:
            self._log(act, who, "done", "")
        return act, notice

    def ran(self, act_id: str) -> Optional[tuple[str, bool]]:
        """For a sheet that is spent because it was confirmed: (the page that shows it, was it a friendly sheet)."""
        with self._lock:
            return self._ran.get(act_id)

    def record(self, act: Act, who: Optional[str], outcome: str, reason: str = "") -> None:
        """A background act's own ending ("done" / "failed"), written by its job."""
        self._log(act, who, outcome, reason)

    def _log(self, act: Act, who: Optional[str], outcome: str, reason: str) -> None:
        d = os.path.dirname(self.log_path)
        os.makedirs(d, mode=0o700, exist_ok=True)
        line = json.dumps({"at": _iso(self.clock()), "act": act.id, "kind": act.kind, "target": act.target,
                           "by": who, "outcome": outcome, "reason": reason}, sort_keys=True) + "\n"
        fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
