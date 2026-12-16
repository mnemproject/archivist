"""The delegated-asks lane (ST3): the autoapprover's branch that lets a STANDING RULE (ST1, `book_delegation`) answer an
ask a person would otherwise click. OFF by default, behind `MNEM_DELEGATED_ASKS`. Design: mnem-reading-room
`docs/design-machine-agents.md` Part 4; `docs/standing-rules.md`.

THE SWITCH (`delegated_asks_mode`): unset, empty, `0` or anything else is OFF; `dry-run` decides and audits but approves
nothing; `1` is live. No other spelling counts (not `on`, not `true`, not `ON`). Off, `drain` calls NO collaborator at all,
and the processor without the lane is byte for byte what it was.

WHAT ONE TICK DOES (cycle step 0h, before the request book is read). For each pending ask:

  1. A KIND THE LANE NEVER HANDLES is skipped before anything is read: only `create_book` (a real request leaf) and
     `join_seat` (NOT a request kind: built here from a DEPOSIT, `build_join_seat_ask`) are looked at. `create_namespace`,
     every decline kind, `grant_balance`, deploys, revocations and the rest are not matched, not read, not touched: they
     stay for the human exactly as today.
  2. A request is proven to be filed by its `requester` (`bind_requester`; a deposit by its verified packet signature and
     the first use of its link). No proof, no match.
  3. The caller's FACTS are read (`read_facts`) and `match_book_delegation` decides. Its own walls hold: the cool-off,
     the `paused` and `revoked` states, the expiry, the limits.
  4. On a match the approval is filed through `approve`, the SAME signing path the human click uses (the toolbox), and an
     AUDIT record names the rule. On no match the ask is left to the human untouched, with an audit line that says why.

FAIL CLOSED. A rules read that fails, a pending read that fails, facts that cannot be read, a binding that raises, an
approve that raises: nothing is approved. IDEMPOTENT: a ledger claims an ask BEFORE `approve` runs, so a second tick (or a
restart after a crash mid-approve) never approves it again; a claim that never finished is left for the human, loudly.
Usage counts are the caller's, and the lane adds what it approved THIS tick, so two asks in one tick cannot both pass a
limit of one.

NO SECRET IS LOGGED. The synthetic ask carries only the fields the matcher reads; the audit record carries ids, the rule's
uuid, the kind, the outcome and the matcher's plain reason, never a packet, a keyring, a token or a nickname's owner.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime
from typing import Any, Callable, Mapping, Optional

from physical.requests import canonical_kind
from physical.standing_rules import STANDING_MAY, STANDING_RULE_YTYPE, match_book_delegation

DELEGATED_ASKS_ENV = "MNEM_DELEGATED_ASKS"
MODE_LIVE = "1"
MODE_DRY = "dry-run"
#: asks looked at in one cycle; the rest wait for the next (the lane runs inside the cycle lock)
MAX_PER_CYCLE = 20
_LOG = logging.getLogger("autoapprover")


def now_iso() -> str:
    from datetime import datetime, timezone  # noqa: PLC0415
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def delegated_asks_mode(env: Optional[Mapping[str, str]]) -> str:
    """`live`, `dry-run` or `off`. Exact values only: unset, `0`, `on`, `true`, ` 1`, `DRY-RUN` are all `off`."""
    raw = env.get(DELEGATED_ASKS_ENV) if isinstance(env, Mapping) else None
    if raw == MODE_LIVE:
        return "live"
    if raw == MODE_DRY:
        return "dry-run"
    return "off"


def delegated_asks_setting(env: Optional[Mapping[str, str]]) -> str:
    """One line for the service log."""
    mode = delegated_asks_mode(env)
    if mode == "live":
        return (f"ON ({DELEGATED_ASKS_ENV}={MODE_LIVE}): a matching standing rule approves create_book and join_seat "
                f"asks; every other ask stays the custodian's")
    if mode == "dry-run":
        return f"DRY RUN ({DELEGATED_ASKS_ENV}={MODE_DRY}): matches are audited as 'would approve'; nothing is approved"
    raw = env.get(DELEGATED_ASKS_ENV) if isinstance(env, Mapping) else None
    if raw is None or not str(raw).strip():
        return "off (every ask waits for the custodian)"
    return (f"off: {DELEGATED_ASKS_ENV} is set, but only the exact values {MODE_LIVE!r} and {MODE_DRY!r} turn it on")


def build_join_seat_ask(deposit: Any) -> Optional[dict]:
    """The matcher's synthetic `join_seat` ask, built from one DEPOSIT, or None when the deposit cannot be one.

    `deposit` is what the intake handed the lane: `{uuid, requester, invite_id, nickname, packet_ok, first_use}`.
    The ask carries ONLY what the matcher reads (`standing_rules` section join_seat): kind, status, the joining address
    and `params {invite, nickname}`. Nothing else of the deposit (no keyring, no relay token, no packet body) is copied.
    A deposit whose packet signature did not verify, or whose invite link was used before, has no ask: the lane would
    be matching on an address nobody proved."""
    if not isinstance(deposit, dict) or deposit.get("packet_ok") is not True or deposit.get("first_use") is not True:
        return None
    requester, invite_id, nickname = deposit.get("requester"), deposit.get("invite_id"), deposit.get("nickname")
    if not all(isinstance(v, str) and v for v in (requester, invite_id, nickname)):
        return None
    return {"kind": "join_seat", "status": "pending", "requester": requester,
            "params": {"invite": invite_id, "nickname": nickname}}


class InMemoryAskLedger:
    """Which asks the lane has claimed (tests; a restart forgets it)."""

    def __init__(self) -> None:
        self._rows: dict = {}

    def claim(self, ref: str, rule: str, at: str) -> bool:
        """True when `ref` was free and is now claimed; False when it already was. Atomic."""
        if ref in self._rows:
            return False
        self._rows[ref] = {"rule": rule, "state": "begun", "at": at}
        return True

    def finish(self, ref: str, state: str) -> None:
        if ref in self._rows:
            self._rows[ref]["state"] = state

    def state(self, ref: str) -> Optional[str]:
        row = self._rows.get(ref)
        return row["state"] if row else None

    def request_refs(self) -> list:
        """H2: the uuids of every REQUEST the lane ever claimed (any state), whether or not it is still pending."""
        return [ref[len("request:"):] for ref in self._rows if ref.startswith("request:")]

    def usage_all(self, day: str) -> dict:
        """W3: `{rule uuid: (claims on UTC `day`, claims in all)}`, counting EVERY claim whatever its state (begun, failed
        and done). A claim is a place under the rule's limit the moment it is made (F1), so a half-done approval is
        counted and nothing here is ever given back."""
        out: dict = {}
        for row in self._rows.values():
            today, total = out.get(row["rule"], (0, 0))
            out[row["rule"]] = (today + (1 if str(row["at"])[:10] == day else 0), total + 1)
        return out


def _check_ledger_file(path: str) -> None:
    """The ledger is the lane's memory of what it approved: refuse a path that is a symlink, or an existing file another
    user owns (somebody else could then edit the counts). Raises, so a lane that cannot trust its ledger never starts."""
    import os  # noqa: PLC0415
    if os.path.islink(path):
        raise PermissionError("the delegated-asks ledger path is a symlink")
    if os.path.exists(path) and hasattr(os, "geteuid") and os.stat(path).st_uid != os.geteuid():
        raise PermissionError("the delegated-asks ledger file is owned by another user")


class SqliteAskLedger(InMemoryAskLedger):
    """The same, in sqlite beside the loop's cursor: a restart never re-approves."""

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path
        _check_ledger_file(path)
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS delegated_asks "
                       "(ref TEXT PRIMARY KEY, rule TEXT NOT NULL, state TEXT NOT NULL, at TEXT NOT NULL)")

    def claim(self, ref: str, rule: str, at: str) -> bool:
        with sqlite3.connect(self._path) as db:
            cur = db.execute("INSERT OR IGNORE INTO delegated_asks VALUES (?, ?, 'begun', ?)", (ref, rule, at))
            return cur.rowcount == 1

    def finish(self, ref: str, state: str) -> None:
        with sqlite3.connect(self._path) as db:
            db.execute("UPDATE delegated_asks SET state = ? WHERE ref = ?", (state, ref))

    def state(self, ref: str) -> Optional[str]:
        with sqlite3.connect(self._path) as db:
            row = db.execute("SELECT state FROM delegated_asks WHERE ref = ?", (ref,)).fetchone()
        return row[0] if row else None

    def request_refs(self) -> list:
        with sqlite3.connect(self._path) as db:
            rows = db.execute("SELECT ref FROM delegated_asks WHERE substr(ref, 1, 8) = 'request:'").fetchall()
        return [str(r[0])[len("request:"):] for r in rows]

    def usage_all(self, day: str) -> dict:
        with sqlite3.connect(self._path) as db:
            rows = db.execute("SELECT rule, COUNT(*), SUM(CASE WHEN substr(at, 1, 10) = ? THEN 1 ELSE 0 END) "
                              "FROM delegated_asks GROUP BY rule", (day,)).fetchall()
        return {str(rule): (int(today or 0), int(total)) for rule, total, today in rows}


class DelegatedAsksLane:
    """Cycle step 0h. Every collaborator is injected (duck-typed), so the lane runs offline:

      - `rules()`                  -> the book_delegation records on file (the custodian's policy book), any status
      - `pending_requests()`       -> the pending request leaves (real kinds; create_book is the one looked at). Each carries
                                      `filer`, set ONLY from the signed filing commit and overwriting whatever the leaf says
                                      (`delegated_readers.filer_of`: the commit signer, or the requester when the signer is
                                      an exactly-listed trusted filer: the custodian key or an ingress drain key)
      - `pending_deposits()`       -> the deposits waiting at the intake, `{uuid, requester, invite_id, nickname, ...}`
      - `bind_requester(request)`  -> raises unless the leaf's `requester` is proven to have filed it (the executor's
                                      own binding); a request-sourced ask without one is never matched
      - `read_facts(ask, rules)`   -> the matcher's `facts` for this ask (directory, namespaces, invites, usage, ...)
      - `approve(ask, rule, *, source, ref)` -> files the approval through the human click's signing path; returns a
                                      dict with `status` `done` (anything else is treated as not done)
      - `audit(record)`            -> the durable audit sink (the session log gets `decisions` regardless)
      - `now()`                    -> `YYYY-MM-DDTHH:MM:SSZ`
    """

    def __init__(self, *, mode: str, rules: Callable[[], Any], pending_requests: Callable[[], Any],
                 pending_deposits: Callable[[], Any], read_facts: Callable[[dict, list], dict],
                 approve: Callable[..., Any], now: Callable[[], str],
                 bind_requester: Optional[Callable[[dict], Any]] = None,
                 audit: Optional[Callable[[dict], None]] = None, ledger: Any = None,
                 max_per_cycle: int = MAX_PER_CYCLE) -> None:
        self._mode = mode if mode in ("live", "dry-run") else "off"
        self._rules, self._requests, self._deposits = rules, pending_requests, pending_deposits
        self._bind, self._facts, self._approve, self._now = bind_requester, read_facts, approve, now
        self._audit = audit or (lambda rec: _LOG.warning("delegated ask: %s", json.dumps(rec, sort_keys=True)))
        self._ledger = ledger if ledger is not None else InMemoryAskLedger()
        self._max = int(max_per_cycle)
        self._last: dict = {}                      # key -> (outcome, reason): the service log says only a change
        self._tick = 0                             # W2: which tick this is
        self._served: dict = {}                    # W2: ledger key -> the tick it was first seen or last looked at

    @property
    def mode(self) -> str:
        return self._mode

    def drain(self) -> dict:
        report: dict = {"mode": self._mode, "evaluated": 0, "approved": 0, "decisions": [], "errors": []}
        if self._mode == "off":
            return report
        # W1/H2: every request the ledger holds is the lane's or the human's, whatever else this tick does. Read BEFORE any
        # early return, so a failed rules read, a paused rule set or a ledger that cannot count cannot hand the processor
        # an ask it already half-did. A ledger that cannot say sets `claimed_unknown`: the processor then holds every
        # `create_book` (the one kind the lane acts on) rather than decide one twice.
        report["claimed"] = []
        try:
            report["claimed"] = [r for r in self._ledger.request_refs() if isinstance(r, str) and r]
        except Exception as exc:  # noqa: BLE001
            report["claimed_unknown"] = True
            report["errors"].append({"uuid": None, "error": f"delegated asks: ledger {type(exc).__name__}"})
        try:
            rules = [r for r in (self._rules() or ()) if isinstance(r, dict) and r.get("ytype") == STANDING_RULE_YTYPE]
        except Exception as exc:  # noqa: BLE001 — no rules read, nothing approved
            report["errors"].append({"uuid": None, "error": f"delegated asks: rules {type(exc).__name__}"})
            return report
        if not rules:
            return report
        try:                                       # W3: cross-tick usage comes from the ledger, never from answers alone
            stamp = str(self._now())
            datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")        # a junk clock is not a day: nothing is counted from it
            day = stamp[:10]
            ledger_usage = self._ledger.usage_all(day)
            if not isinstance(ledger_usage, dict):
                raise ValueError("usage")
        except Exception as exc:  # noqa: BLE001 — a limit nobody can count is a limit nobody can honour: approve nothing
            report["errors"].append({"uuid": None, "error": f"delegated asks: usage {type(exc).__name__}"})
            return report
        grantees = [r.get("grantee") for r in rules]
        asks = []
        for source, read in (("request", self._requests), ("deposit", self._deposits)):
            try:
                asks.extend(self._candidates(source, read() or ()))
            except Exception as exc:  # noqa: BLE001 — the other source still runs; this one approves nothing
                report["errors"].append({"uuid": None, "error": f"delegated asks: {source}s {type(exc).__name__}"})
        # F2: a claim a PREVIOUS process began and never finished (a crash between claim and finish) is the human's now,
        # and is said once per process, loudly, instead of being filtered in silence
        for source, ref, ask in asks:
            key = _key(source, ref)
            if self._ledger.state(key) == "begun" and key not in self._last:
                self._record(source, ref, ask, None, "failed", "an earlier approval was interrupted; check before "
                                                              "approving by hand", report)
                report["errors"].append({"uuid": ref, "error": "delegated ask: an earlier approval was interrupted"})
        # a claimed ask (done, failed or interrupted) is the human's now: it must not hold a place in the window and
        # starve the asks behind it
        asks = [a for a in asks if self._ledger.state(_key(a[0], a[1])) is None]
        # round 2: a request's `requester` is the filer's own word until it is bound (later, and at a cost). No rule names
        # it as a grantee, so no rule can cover it and it needs no binding, no read and no place in the window: forged
        # requester names are free to ignore. (A flood under a REAL grantee's name still costs places: see the PR.)
        # round 3: the `requester` is the filer's own word, so a flood can type a REAL grantee's address. A request holds a
        # place only when its `filer` (the VERIFIED filing signer: the request reader sets it from the signed commit
        # evidence, overwriting anything the leaf says) IS the requester it names, and that requester is a rule's grantee.
        # The window then buckets by `filer`, so a forged victim name takes no place and the victim's own asks are
        # never queued behind it.
        def _admit(a: tuple) -> Optional[str]:
            if a[0] != "request":
                return None
            if not _names_a_grantee(a[2].get("requester"), grantees):
                return "no standing rule names this requester"
            if not _is_filer(a[2]):
                return "the filing signer is not shown to be the requester"
            return None
        why = {id(a): _admit(a) for a in asks}
        for a in asks:
            if why[id(a)]:
                self._record(a[0], a[1], a[2], None, "left", why[id(a)], report)
        named = [a for a in asks if not why[id(a)]]
        asks = named
        # W2: an unverified deposit costs nothing to say "left" about, so it never takes a place in the window
        unbuilt = [a for a in asks if a[2].get("unbuilt")]
        built = [a for a in asks if not a[2].get("unbuilt")]
        for source, ref, ask in unbuilt:
            report["evaluated"] += 1
            self._record(source, ref, ask, None, "left", "the deposit is not a verified first use of an invite link "
                                                          "with a requester, invite and nickname", report)
        # W2/M1: the window is keyed on REFS, not on list positions, and SHARED: deposits (verified, one per invite) hold
        # half of it, requests the rest, either taking what the other leaves; inside a source every requester gets one
        # place per round, and inside a requester the least recently looked-at ask goes first (a new ask counts from the
        # tick it was first seen), ties by ref. So a flood of uncovered asks from one requester delays neither a deposit
        # nor another requester's ask, and a list that grows, shrinks or reorders between ticks skips none.
        self._tick += 1
        keys = {_key(a[0], a[1]) for a in built}
        self._served = {k: v for k, v in self._served.items() if k in keys}
        for source, ref, _ask in built:
            self._served.setdefault(_key(source, ref), self._tick)
        window = self._share([a for a in built if a[0] == "deposit"], [a for a in built if a[0] == "request"])
        for source, ref, _ask in window:
            self._served[_key(source, ref)] = self._tick
        used: dict = {}                            # rule uuid -> [today, total] CLAIMED (or previewed) THIS tick
        for source, ref, ask in window:
            report["evaluated"] += 1
            try:
                self._one(source, ref, ask, rules, used, report, ledger_usage)
            except Exception as exc:  # noqa: BLE001 — one ask's fault never stops the others, nor approves it
                self._record(source, ref, ask, None, "failed", f"could not run ({type(exc).__name__}); the custodian "
                                                                f"decides by hand", report)
                report["errors"].append({"uuid": ref, "error": f"delegated ask: {type(exc).__name__}"})
        return report

    def _share(self, deposits: list, requests: list) -> list:
        quota_deposits = (self._max + 1) // 2
        take_deposits = min(len(deposits), quota_deposits + max(0, (self._max - quota_deposits) - len(requests)))
        take_requests = min(len(requests), self._max - take_deposits)
        return self._fair(deposits)[:take_deposits] + self._fair(requests)[:take_requests]

    def _fair(self, items: list) -> list:
        """One place per requester per round; inside a requester, least recently looked-at first, ties by ref."""
        def order(a: tuple) -> tuple:
            return (self._served[_key(a[0], a[1])], _key(a[0], a[1]))
        buckets: dict = {}
        for a in sorted(items, key=order):
            who = a[2].get("filer") if a[0] == "request" else a[2].get("requester")
            buckets.setdefault(_bucket(who), []).append(a)
        queues = sorted(buckets.values(), key=lambda q: order(q[0]))
        out: list = []
        while queues:
            out.extend(q.pop(0) for q in queues)
            queues = [q for q in queues if q]
        return out

    # ---- the candidates ------------------------------------------------------------------------------------------

    @staticmethod
    def _candidates(source: str, items: Any) -> list:
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if source == "request":
                kind = canonical_kind(item.get("kind") or "") if isinstance(item.get("kind"), str) else None
                # THE KIND WALL, before anything is read: a kind the standing door never covers is not looked at.
                if (kind != "create_book" or item.get("status") != "pending" or not isinstance(item.get("uuid"), str)
                        or not item["uuid"]):
                    continue
                out.append((source, item["uuid"], item))
            else:
                ref = item.get("uuid")
                if not isinstance(ref, str) or not ref:
                    continue
                out.append((source, f"deposit:{ref}", build_join_seat_ask(item) or {"kind": "join_seat", "unbuilt": True}))
        return out

    # ---- one ask -------------------------------------------------------------------------------------------------

    def _one(self, source: str, ref: str, ask: dict, rules: list, used: dict, report: dict,
             ledger_usage: Optional[dict] = None) -> None:
        if canonical_kind(ask.get("kind") or "") not in STANDING_MAY:      # defence in depth: never reached
            return
        if source == "request":
            if self._bind is None:
                self._record(source, ref, ask, None, "left", "no requester binding is wired, so who filed this ask "
                                                              "cannot be proven", report)
                return
            try:
                self._bind(ask)
            except Exception as exc:  # noqa: BLE001 — a binding that cannot prove anything proves nothing
                self._record(source, ref, ask, None, "left", f"requester not bound to the filing ({type(exc).__name__})",
                             report)
                return
        try:
            facts = self._facts(ask, rules)
        except Exception as exc:  # noqa: BLE001
            self._record(source, ref, ask, None, "left", f"facts could not be read ({type(exc).__name__}); never "
                                                         f"allow without them", report)
            return
        facts = _with_used(_with_ledger(facts, rules, ledger_usage or {}), used)
        match = match_book_delegation(rules, ask, now=self._now(), facts=facts)
        if match.rule is None:
            self._record(source, ref, ask, None, "left", match.reason or "no standing rule covers this ask", report)
            return
        rule_uuid = str(match.rule.get("uuid"))
        if self._mode == "dry-run":
            _count(used, rule_uuid)                # a faithful preview: the second would-approve meets the same limit
            self._record(source, ref, ask, rule_uuid, "would_approve", "dry run: nothing was approved", report)
            return
        key = _key(source, ref)
        if not self._ledger.claim(key, rule_uuid, self._now()):
            return
        if source == "request":
            if ref not in report["claimed"]:
                report["claimed"].append(ref)      # W1: the processor must not decide this ask again this cycle
        # F1: counted at CLAIM time and never undone. A half-done approval (the book made, a later step failed) used
        # a place under the limit all the same; failing closed means it keeps it.
        _count(used, rule_uuid)
        try:
            result = self._approve(ask, match.rule, source=source, ref=ref)
        except Exception as exc:  # noqa: BLE001 — claimed and not finished: the human sees it, it is never retried
            self._finish(key, "failed")
            self._record(source, ref, ask, rule_uuid, "failed", f"the approval did not complete "
                                                                  f"({type(exc).__name__}); left for the custodian",
                         report)
            report["errors"].append({"uuid": ref, "error": f"delegated approve: {type(exc).__name__}"})
            return
        if not isinstance(result, dict) or result.get("status") != "done":
            self._finish(key, "failed")
            self._record(source, ref, ask, rule_uuid, "failed", "the approval path did not finish; left for the "
                                                                  "custodian", report)
            return
        report["approved"] += 1                    # it WAS approved: a ledger that cannot say so does not unsay it
        try:
            self._ledger.finish(key, "done")
        except Exception as exc:  # noqa: BLE001 — the claim stands as `begun`; the next process says so (F2)
            report["errors"].append({"uuid": ref, "error": f"delegated ask: ledger finish {type(exc).__name__}"})
        self._record(source, ref, ask, rule_uuid, "approved", "approved by the standing rule", report)

    def _finish(self, key: str, state: str) -> None:
        try:
            self._ledger.finish(key, state)
        except Exception:  # noqa: BLE001, S110 — the claim stands as `begun`, which is the safe side
            pass

    def _record(self, source: str, ref: str, ask: dict, rule: Optional[str], outcome: str, reason: str,
                report: dict) -> None:
        kind = ask.get("kind") if isinstance(ask.get("kind"), str) else None
        report["decisions"].append((ref, f"delegated:{outcome}", reason))
        key = _key(source, ref)
        if self._last.get(key) == (outcome, reason):
            return
        self._last[key] = (outcome, reason)
        try:
            self._audit({"at": self._now(), "mode": self._mode, "source": source, "ref": ref, "kind": kind,
                         "rule": rule, "outcome": outcome, "reason": reason})
        except Exception:  # noqa: BLE001, S110 — the session log still has it
            pass


def _names_a_grantee(requester: Any, grantees: list) -> bool:
    from physical.standing_rules import _same_address  # noqa: PLC0415 — the matcher's own address comparison
    return isinstance(requester, str) and any(_same_address(requester, g) for g in grantees)


def _bucket(who: Any) -> str:
    """The window bucket of a filer: its PUBLIC KEY (`address_key`), so any spelling of one key (another ss58 prefix, 0x hex)
    is the same requester. An address that cannot be parsed is its own bucket by its raw text."""
    if not isinstance(who, str):
        return ""
    try:
        from content.directory_machine import address_key  # noqa: PLC0415
        return "k:" + str(address_key(who))
    except Exception:  # noqa: BLE001
        return "raw:" + who


def _is_filer(request: dict) -> bool:
    from physical.standing_rules import _same_address  # noqa: PLC0415
    filer, who = request.get("filer"), request.get("requester")
    return isinstance(filer, str) and isinstance(who, str) and bool(filer) and _same_address(filer, who)


def _key(source: str, ref: str) -> str:
    """The ledger key: per source, so a request whose uuid reads like a deposit's ref can never claim the deposit (F3)."""
    return f"{source}:{ref}"


def _count(used: dict, rule_uuid: str) -> None:
    slot = used.setdefault(rule_uuid, [0, 0])
    slot[0] += 1
    slot[1] += 1


def _with_ledger(facts: Any, rules: list, ledger_usage: dict) -> Any:
    """W3: `facts` whose `usage` is, per rule, the LARGER of what the facts reader counted and what the ledger holds (claims
    per rule, begun, failed and done; `today` is the UTC day). A rule the reader gave no row for stays without one (the matcher
    refuses it: the ledger raises a count, it never stands in for the reader). A facts `usage` that is not a mapping is left
    as it is (the matcher refuses it). Never mutates the caller's dict."""
    if not isinstance(facts, dict):
        return facts
    usage = facts.get("usage", {})
    if not isinstance(usage, dict):
        return facts
    merged = dict(usage)
    for rule in rules:
        rule_uuid = rule.get("uuid")
        today, total = ledger_usage.get(rule_uuid, (0, 0))
        row = merged.get(rule_uuid)
        if isinstance(row, dict) and isinstance(row.get("today"), int) and isinstance(row.get("total"), int):
            merged[rule_uuid] = {"today": max(row["today"], today), "total": max(row["total"], total)}
    return {**facts, "usage": merged}


def _with_used(facts: Any, used: dict) -> Any:
    """`facts` with what this tick already approved added to each rule's usage (never mutates the caller's dict)."""
    if not isinstance(facts, dict) or not used:
        return facts
    usage = facts.get("usage")
    if not isinstance(usage, dict):
        return facts
    merged = dict(usage)
    for rule_uuid, (today, total) in used.items():
        row = merged.get(rule_uuid)
        if isinstance(row, dict) and isinstance(row.get("today"), int) and isinstance(row.get("total"), int):
            merged[rule_uuid] = {"today": row["today"] + today, "total": row["total"] + total}
    return {**facts, "usage": merged}


def lane_from_env(env: Optional[Mapping[str, str]], *, ledger: Any = None, **seams: Any) -> Optional["DelegatedAsksLane"]:
    """The lane `api.live_app` wires: None when the flag is off; otherwise a lane of the flag's own mode whose live
    readers are NOT wired yet (each raises, so each tick reports it and approves nothing)."""
    mode = delegated_asks_mode(env)
    if mode == "off":
        return None

    def unwired(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the live readers and the approval path are not wired yet")
    wired = {"rules": unwired, "pending_requests": unwired, "pending_deposits": unwired, "read_facts": unwired,
             "approve": unwired}
    unknown = set(seams) - set(wired) - {"bind_requester", "audit"}
    if unknown:
        raise TypeError(f"unknown seams: {sorted(unknown)}")
    wired.update(seams)
    return DelegatedAsksLane(mode=mode, now=now_iso, ledger=ledger, **wired)


class HeldRequestsGuard:
    """The lane's drain while the flag is OFF but a ledger from an earlier ON period exists (round 2). It approves nothing
    and reads nothing but the ledger's request refs, read-only: they are reported as `claimed`, so the processor's step 1
    still leaves a half-done `create_book` to the human after the flag is turned off. A ledger that cannot be read sets
    `claimed_unknown` (every `create_book` is held). The report is mode `off`, so a cycle's own report is unchanged."""

    def __init__(self, path: str) -> None:
        self._path = path

    def drain(self) -> dict:
        report: dict = {"mode": "off", "evaluated": 0, "approved": 0, "decisions": [], "errors": [], "claimed": []}
        try:
            with sqlite3.connect(f"file:{self._path}?mode=ro", uri=True) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'delegated_asks'").fetchone():
                    rows = db.execute("SELECT ref FROM delegated_asks WHERE substr(ref, 1, 8) = 'request:'").fetchall()
                    report["claimed"] = [str(r[0])[len("request:"):] for r in rows]
        except Exception as exc:  # noqa: BLE001 — fail closed: while the ledger is unreadable no create_book is decided
            report["claimed_unknown"] = True
            report["errors"].append({"uuid": None, "error": f"delegated asks: held ledger {type(exc).__name__}"})
        return report


def lane_for_app(env: Optional[Mapping[str, str]], ledger_path: str, **seams: Any) -> Optional["DelegatedAsksLane"]:
    """What `api.live_app` calls: the lane the flag asks for, with its sqlite ledger beside the cursor. Off, there is no
    ledger file and no lane (None). Whatever the flag, a seam not handed in stays unwired and raises, so the lane approves
    nothing until its live readers and approval path exist."""
    mode = delegated_asks_mode(env)
    if mode == "off":
        import os  # noqa: PLC0415
        return HeldRequestsGuard(ledger_path) if os.path.lexists(ledger_path) else None
    return lane_from_env(env, ledger=SqliteAskLedger(ledger_path), **seams)


__all__ = ["HeldRequestsGuard", "lane_for_app", "lane_from_env", "DelegatedAsksLane", "InMemoryAskLedger", "SqliteAskLedger", "build_join_seat_ask", "delegated_asks_mode",
           "delegated_asks_setting", "now_iso", "DELEGATED_ASKS_ENV", "MODE_LIVE", "MODE_DRY", "MAX_PER_CYCLE"]
