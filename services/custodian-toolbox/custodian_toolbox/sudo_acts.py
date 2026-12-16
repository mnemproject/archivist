"""Parked sudo acts (decision 11, step SU1; docs/selfhost-mnem-cloud-plan.md §8).

The sudo key never runs in a service. When a custodian tool reaches a sudo step, its sudo signer is a
`ParkingSigner`: it writes the act as a record (`mnem-sudo-act/v1`) and stops the tool with `SudoParked`. The
person signs the act later on the Archivist (its Sudo tab, or `arann sudo sign` in their terminal), and the tool
is run again. Tools are re-runnable, so the second run finds the sudo step done and finishes.

A record is a CALL SPEC (module, function, params), never signed bytes. The Archivist rebuilds the extrinsic
itself, and signs only calls in `CATALOGUE`. A console can park only the entries marked `parkable`; the rest
(`System.set_code`, `Sudo.set_key`, ...) start on the Archivist and nowhere else.

The local store is a folder, `<data>/sudo/acts/<YYYY-MM>/<id>.json`: owner-only, written atomically, symlinks
refused. The hand writes `parked`; the Archivist writes the outcome (`signed`, `refused` or `failed`), once.

A signer CLAIMS an act before it builds the extrinsic (`SudoActs.claim`): under the store's lock the act moves from
`parked` to `signing`, with the signer's claim (who, its pid, when, a lease, a nonce and a phase). Only that signer decides it.
The claim's phase is `prepared` until the signer calls `mark_submitting`, just before the extrinsic goes out; then
it is `submitting`. If the signer stops before it submits, it RELEASES the claim and the act is `parked` again; a
`prepared` claim whose lease ran out counts as parked too (nothing went out). A signer that stops after it marked
`submitting` (ctrl-c, a crash, a lost answer) leaves the act at `signing`: past its lease it is STALE, shown as "may
have landed: check the chain", and claimed again only by a signer that has checked on chain that the act is not done
(`stale_checked`). So one act is never submitted twice, by the Sudo tab, by `arann sudo sign`, or by both.

Stdlib only at import.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NoReturn

SCHEMA = "mnem-sudo-act/v1"
STATUSES = ("parked", "signing", "signed", "refused", "failed")
#: an act still open: parked, or claimed by a signer that is building or submitting it
OPEN = ("parked", "signing")
DECIDED = ("signed", "refused", "failed")
DECIDED_BY = ("words", "mnempass")
ORIGINS = ("console", "archivist")

#: the most a console may park in one funding transfer: the toolbox's funding floor
#: (custodian_toolbox.tools.onboarding.DEFAULT_FUND_PLANCKS, one MAI; a test keeps the two equal)
CONSOLE_FUND_CAP = 10**12

_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_MONTH = re.compile(r"^\d{4}-\d{2}$")
_HEX32 = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")


class SudoActRefused(ValueError):
    """A record the Archivist will not park or sign (not in the catalogue, not parkable from a console, bad
    params), or a store operation it refuses (a symlink, a second decision)."""


#: JSON-RPC errors with which a node refuses an extrinsic before it enters the pool (substrate's author errors):
#: 1010 invalid, 1011 unknown validity, 1014 priority too low, 1015 cycle detected, 1016 immediately
#: dropped. 1012 (temporarily banned) and 1013 (already imported) are NOT here: the same extrinsic may still land.
REFUSED_CODES = frozenset({1010, 1011, 1014, 1015, 1016})


def refused_before_broadcast(exc: BaseException) -> bool:
    """Can this error from a submit be read as "the extrinsic never went out", so the act is `failed`? Only when
    it was never assembled (mnembook's `ExtrinsicNotSent`), or the node answered the submit with a JSON-RPC error
    dict whose code is in `REFUSED_CODES`. Anything else (a string message, a receipt that could not be read, a
    timeout, codes 1012/1013) may have landed: the act stays `signing`, to be checked on chain."""
    if any(c.__name__ == "ExtrinsicNotSent" for c in type(exc).__mro__):
        return True
    if any(c.__name__ == "ExtrinsicSentUnread" for c in type(exc).__mro__):
        return False
    arg = exc.args[0] if getattr(exc, "args", None) else None
    return isinstance(arg, dict) and arg.get("code") in REFUSED_CODES


def sudo_inner_error(events: Any) -> str | None:
    """The inner call's error of an included `Sudo.sudo(…)`: its `Sudo.Sudid` event carries `Err`. The outer
    extrinsic succeeds either way, so this is what says whether the Root call itself did anything. None when the
    event says `Ok` (or there is no Sudid event to read)."""
    for ev in events or []:
        if not isinstance(ev, dict) or ev.get("event_id") != "Sudid":
            continue
        if ev.get("module_id") not in (None, "Sudo"):
            continue
        a = ev.get("attributes")
        if isinstance(a, dict) and "sudo_result" in a:
            r = a["sudo_result"]
        elif isinstance(a, (list, tuple)) and a:
            r = a[0]
        else:
            r = a
        if isinstance(r, dict) and "Err" in r:
            return json.dumps(r["Err"], default=str)[:500]
    return None


def hmac_eq(a: str, b: str) -> bool:
    import hmac
    return bool(a) and hmac.compare_digest(a.encode(), b.encode())


def _address(v: Any) -> bool:
    return isinstance(v, str) and 40 <= len(v) <= 60 and v.isalnum()


def _uint(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _code(v: Any) -> bool:
    """`System.set_code`'s code as it is parked: the wasm's path and its sha256, never the bytes."""
    return (isinstance(v, dict) and set(v) == {"file", "sha256"} and isinstance(v["file"], str) and v["file"]
            and isinstance(v["sha256"], str) and bool(re.fullmatch(r"[0-9a-f]{64}", v["sha256"])))


#: (module, function, sudo) → what the Archivist will sign. `params` maps each parameter to its check.
#: `undo` is the sheet's sentence on whether and how the act can be undone. `parkable`: a console may park it
#: (only the scribe add, the capped funding transfer and the lock release); everything else starts on the
#: Archivist. `console_rule(params) -> (ok, why)`: a further limit on what a console may park.
CATALOGUE: dict = {
    ("Metarium", "force_add_node_to_scribe_set", True): {
        "title": "add a scribe",
        "params": {"node": _address},
        "undo": "Can be undone: remove the address from the scribe set (force_remove_node_from_scribe_set).",
        "reversible": True, "parkable": True},
    ("Metarium", "force_remove_node_from_scribe_set", True): {
        "title": "remove a scribe",
        "params": {"node": _address},
        "undo": "Can be undone: add the address to the scribe set again. Its channel seats are not touched.",
        "reversible": True, "parkable": False},
    ("Metarium", "force_add_node_to_custodian_set", True): {
        "title": "add a custodian",
        "params": {"custodian": _address},
        "undo": "Can be undone: remove the address from the custodian set. Channels it created stay.",
        "reversible": True, "parkable": False},
    ("Metarium", "force_remove_node_from_custodian_set", True): {
        "title": "remove a custodian",
        "params": {"custodian": _address},
        "undo": "Can be undone: add the address to the custodian set again.",
        "reversible": True, "parkable": False},
    ("Metarium", "force_release_channel_custodian_metadata_commit_thread_lock", True): {
        "title": "release a stuck commit lock",
        "params": {"channel_id": _uint, "node": _address},
        "undo": "Nothing to undo: the holder can take the lock again with a new commit.",
        "reversible": True, "parkable": True},
    ("Balances", "transfer_keep_alive", False): {
        "title": "fund an address from the sudo account",
        "params": {"dest": _address, "value": _uint},
        "undo": "Cannot be undone: the funds move. Only the receiver can send them back.",
        "reversible": False, "parkable": True,
        # a console may fund at most the toolbox's own funding floor in one act
        "console_rule": lambda p: (p["value"] <= CONSOLE_FUND_CAP,
                                   f"a console may fund at most {CONSOLE_FUND_CAP} plancks in one act")},
    ("Balances", "force_set_balance", True): {
        "title": "set an account's balance",
        "params": {"who": _address, "new_free": _uint},
        "undo": "Can be undone only by setting the balance again; funds the account spent meanwhile are gone.",
        "reversible": False, "parkable": False},
    ("ValidatorSet", "add_validator", True): {
        "title": "add a validator",
        "params": {"who": _address},
        "undo": "Can be undone: remove the validator. It takes effect at a session change.",
        "reversible": True, "parkable": False},
    ("ValidatorSet", "remove_validator", True): {
        "title": "remove a validator",
        "params": {"who": _address},
        "undo": "Can be undone: add the validator again. If too few validators are left, the chain stops "
                "finalizing.",
        "reversible": True, "parkable": False},
    ("System", "set_code", True): {
        "title": "upgrade the chain's runtime",
        "params": {"code": _code},
        "undo": "Cannot be undone, except by another upgrade. A broken runtime can stop the chain.",
        "reversible": False, "parkable": False},
    ("Sudo", "set_key", False): {
        "title": "hand the sudo key to another address",
        "params": {"new": _address},
        "undo": "CANNOT BE UNDONE. After this, only the new key can act as sudo. Hold the new key before you "
                "sign.",
        "reversible": False, "parkable": False},
}


def entry(module: str, function: str, sudo: bool) -> dict | None:
    """The catalogue entry for a call, or None."""
    return CATALOGUE.get((module, function, bool(sudo)))


def now_iso() -> str:
    return _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    """A random url-safe id that never starts with '-' (a terminal command would read it as an option)."""
    while True:
        i = secrets.token_urlsafe(12)
        if not i.startswith("-"):
            return i


def new_record(*, deployment: str, genesis: str, module: str, function: str, params: dict, sudo: bool,
               signer: str, origin: dict, why: str = "", created_at: str | None = None,
               expect: dict | None = None) -> dict:
    """A fresh `parked` record (not stored; `check` it, then `SudoActs.park` it). `expect`: the act's
    post-condition when the caller knows it (`{"free_at_least": plancks}` for a funding transfer), so the
    Archivist can see the act is already done and not sign it."""
    o = {"by": "", "tool": "", "run": "", "request": ""}
    o.update({k: ("" if v is None else str(v)) for k, v in dict(origin or {}).items() if k in o})
    return {"schema": SCHEMA, "id": new_id(), "deployment": str(deployment),
            "genesis": str(genesis), "call": {"module": module, "function": function, "params": dict(params or {})},
            "sudo": bool(sudo), "signer": str(signer), "origin": o, "why": str(why or "")[:500],
            "created_at": created_at or now_iso(), "status": "parked",
            **({"expect": dict(expect)} if expect else {})}


def check(record: dict) -> dict:
    """The catalogue entry the record is for; `SudoActRefused` when the Archivist would not sign it."""
    if not isinstance(record, dict) or record.get("schema") != SCHEMA:
        raise SudoActRefused(f"not a {SCHEMA} record")
    if not isinstance(record.get("id"), str) or not _ID.match(record["id"]):
        raise SudoActRefused("the act's id is not url-safe")
    for k in ("deployment", "genesis", "signer"):
        if not isinstance(record.get(k), str) or not record[k]:
            raise SudoActRefused(f"the act names no {k}")
    if not _HEX32.match(record["genesis"]):
        raise SudoActRefused("the act's genesis is not a block hash")
    if not _address(record["signer"]):
        raise SudoActRefused("the act's signer is not an address")
    call = record.get("call")
    if not isinstance(call, dict) or not isinstance(call.get("params"), dict):
        raise SudoActRefused("the act's call is not {module, function, params}")
    if not isinstance(record.get("sudo"), bool):
        raise SudoActRefused("the act does not say whether it is wrapped in Sudo.sudo")
    e = entry(str(call.get("module")), str(call.get("function")), record["sudo"])
    if e is None:
        wrap = "Sudo.sudo(…)" if record["sudo"] else "plain"
        raise SudoActRefused(f"{call.get('module')}.{call.get('function')} ({wrap}) is not a sudo act the "
                             f"Archivist signs")
    origin = record.get("origin")
    if not isinstance(origin, dict) or origin.get("by") not in ORIGINS:
        raise SudoActRefused("the act does not say who parked it (console or archivist)")
    if origin["by"] == "console" and not e["parkable"]:
        raise SudoActRefused(f"a console cannot park {call['module']}.{call['function']}: it starts on the "
                             f"Archivist only")
    params = call["params"]
    want = e["params"]
    if set(params) != set(want):
        raise SudoActRefused(f"{call['module']}.{call['function']} takes {sorted(want)}, not {sorted(params)}")
    for k, ok in want.items():
        if not ok(params[k]):
            raise SudoActRefused(f"{call['module']}.{call['function']}: {k} is malformed")
    rule = e.get("console_rule")
    if origin["by"] == "console" and rule is not None:
        ok, why = rule(params)
        if not ok:
            raise SudoActRefused(why)
    expect = record.get("expect")
    if expect is not None and not (isinstance(expect, dict) and set(expect) <= {"free_at_least"}
                                   and all(_uint(v) for v in expect.values())):
        raise SudoActRefused("the act's expect is malformed")
    if record.get("status") not in STATUSES:
        raise SudoActRefused("the act's status is not one of " + ", ".join(STATUSES))
    return e


def title_of(record: dict) -> str:
    call = record.get("call") or {}
    e = entry(str(call.get("module")), str(call.get("function")), bool(record.get("sudo")))
    return e["title"] if e else f"{call.get('module')}.{call.get('function')}"


def acts_dir(deployment_data_dir: Any) -> Path:
    """Where a deployment's parked acts live: `<data>/sudo/acts`."""
    return Path(deployment_data_dir) / "sudo" / "acts"


_THREAD_LOCK = threading.Lock()


#: how long a claim holds an act for its signer, unless the signer says otherwise
CLAIM_LEASE = 300


def _iso_at(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts, _dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(iso: Any) -> float:
    try:
        return _dt.datetime.strptime(str(iso), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.UTC).timestamp()
    except ValueError:
        return 0.0          # an unreadable lease has run out


class SudoActs:
    """The folder store of one deployment's sudo acts: `<root>/<YYYY-MM>/<id>.json`."""

    def __init__(self, root: Any, *, clock: Callable[[], float] = time.time):
        self.root = Path(root)
        self.clock = clock

    # ---- the folder -----------------------------------------------------------------------------------
    @staticmethod
    def _refuse_link(p: Path) -> None:
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode):
            raise SudoActRefused(f"{p} is a symlink; the sudo store refuses it")

    def _dir(self, p: Path) -> Path:
        """`p` made (0700), refusing a symlink anywhere from the store's root down."""
        for q in (self.root.parent, self.root, p) if p != self.root else (self.root.parent, self.root):
            self._refuse_link(q)
        if not self.root.exists():
            os.makedirs(self.root, mode=0o700, exist_ok=True)
        if not p.exists():
            os.mkdir(p, 0o700)
        for q in (self.root, p):
            self._refuse_link(q)
            os.chmod(q, 0o700)
        return p

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """One writer at a time, across processes (the hand, `arann sudo`, the Sudo tab)."""
        self._dir(self.root)
        with _THREAD_LOCK:
            try:
                import fcntl
            except ImportError:  # pragma: no cover — Windows: one process's lock only
                yield
                return
            lock = self.root / ".lock"
            self._refuse_link(lock)
            fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def _path(self, record: dict) -> Path:
        month = str(record.get("created_at") or "")[:7]
        if not _MONTH.match(month):
            raise SudoActRefused("the act's created_at is not an ISO date")
        return self.root / month / f"{record['id']}.json"

    def _write(self, record: dict, path: Path | None = None) -> None:
        path = path if path is not None else self._path(record)
        self._dir(path.parent)
        self._refuse_link(path)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def _read(self, path: Path) -> dict:
        self._refuse_link(path)
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd) as f:
            return json.loads(f.read())

    def _files(self) -> list:
        if not self.root.exists():
            return []
        self._refuse_link(self.root)
        out = []
        for month in sorted(os.listdir(self.root)):
            d = self.root / month
            if not _MONTH.match(month) or os.path.islink(d) or not d.is_dir():
                continue
            for name in os.listdir(d):
                if not name.endswith(".json") or name.startswith("."):
                    continue
                try:
                    regular = stat.S_ISREG(os.lstat(d / name).st_mode)    # never a link, a FIFO or a folder
                except OSError:
                    continue
                if regular:
                    out.append(d / name)
        return out

    def _find(self, act_id: str) -> Path | None:
        if not isinstance(act_id, str) or not _ID.match(act_id):
            raise SudoActRefused("not an act id")
        for p in self._files():
            if p.name == f"{act_id}.json":
                return p
        return None

    # ---- the API --------------------------------------------------------------------------------------
    def park(self, record: dict) -> dict:
        """Store a checked `parked` record and return it. The same call already parked (same deployment,
        genesis, call, wrapping and signer) is returned instead of parked twice: a tool run again before the
        act is signed does not make a second act."""
        check(record)
        if record.get("status") != "parked":
            raise SudoActRefused("only a parked act is parked")
        same = ("deployment", "genesis", "call", "sudo", "signer")
        with self._locked():
            for r in self._all():
                if r.get("status") in OPEN and all(r.get(k) == record.get(k) for k in same):
                    return r
            self._write(record)
        return dict(record)

    def _all(self) -> list:
        out = []
        for p in self._files():
            try:
                rec = self._read(p)
            except (OSError, ValueError):
                continue
            # a record is a JSON object named for its own id; anything else in the folder is skipped
            if isinstance(rec, dict) and p.name == f"{rec.get('id')}.json":
                out.append(rec)
        return out

    def get(self, act_id: str) -> dict | None:
        p = self._find(act_id)
        if p is None:
            return None
        rec = self._read(p)
        if not isinstance(rec, dict) or rec.get("id") != act_id:
            raise SudoActRefused(f"the file for act {act_id} does not hold that act")
        return rec

    def list(self, status: str | None = None) -> list:
        """Acts, newest first; only those with `status` when it is given."""
        if status is not None and status not in STATUSES:
            raise SudoActRefused("status is one of " + ", ".join(STATUSES))
        rows = [r for r in self._all() if status is None or r.get("status") == status]
        return sorted(rows, key=lambda r: (str(r.get("created_at") or ""), str(r.get("id"))), reverse=True)

    def live_claim(self, record: dict) -> dict | None:
        """The claim of a `signing` record while its lease runs, else None."""
        c = record.get("claim")
        if record.get("status") == "signing" and isinstance(c, dict) and _epoch(c.get("until")) > self.clock():
            return c
        return None

    @staticmethod
    def _phase(record: dict) -> str:
        c = record.get("claim") if isinstance(record.get("claim"), dict) else {}
        # a claim with no phase is treated as one that may have been sent (the safe reading)
        return str(c.get("phase") or "submitting")

    def stale(self, record: dict) -> bool:
        """A `signing` record whose lease ran out AFTER its signer marked it submitting: it may have landed."""
        return (record.get("status") == "signing" and self.live_claim(record) is None
                and self._phase(record) == "submitting")

    def effective_status(self, record: dict) -> str:
        """The record's status as a signer should read it: a `signing` act whose `prepared` claim ran out is
        `parked` (its signer stopped before anything went out)."""
        st = str(record.get("status"))
        if st == "signing" and self.live_claim(record) is None and self._phase(record) != "submitting":
            return "parked"
        return st

    def claim(self, act_id: str, by: str, *, lease_seconds: int = CLAIM_LEASE, nonce: str | None = None,
              stale_checked: bool = False) -> dict:
        """Move a parked act to `signing` for one signer (`by`: words | mnempass) and return its claim
        `{by, pid, at, until, nonce}`. Under the store's lock, so two signers cannot both claim it.

        - With `nonce` (the signer's own claim), the lease is renewed, if the act is still that signer's.
        - A `signing` act whose lease runs belongs to its signer: refused.
        - A `signing` act whose `prepared` claim ran out is taken over: nothing went out.
        - A STALE `signing` act (a `submitting` claim run out) may have landed on chain: refused, unless the caller
          has checked on chain that it is not done (`stale_checked=True`).
        A new claim's phase is `prepared`; a renewal keeps the phase."""
        if by not in DECIDED_BY:
            raise SudoActRefused("a claim is by words or mnempass")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 0 < lease_seconds <= 3600:
            raise SudoActRefused("a claim's lease is 1 to 3600 seconds")
        with self._locked():
            p = self._find(act_id)
            if p is None:
                raise SudoActRefused(f"no act {act_id}")
            rec = self._read(p)
            if not isinstance(rec, dict) or rec.get("id") != act_id:
                raise SudoActRefused(f"the file for act {act_id} does not hold that act")
            status = rec.get("status")
            held = rec.get("claim") if isinstance(rec.get("claim"), dict) else {}
            mine = nonce is not None and status == "signing" and hmac_eq(str(held.get("nonce") or ""), nonce)
            if nonce is not None and not mine:
                raise SudoActRefused(f"act {act_id} is no longer claimed by this signer; nothing was signed")
            if status == "signing" and not mine:
                if self.live_claim(rec):
                    raise SudoActRefused(f"act {act_id} is being signed elsewhere ({held.get('by')}) until "
                                         f"{held.get('until')}; try again after that")
                if self.stale(rec) and not stale_checked:
                    raise SudoActRefused(f"an earlier signing of act {act_id} ({held.get('by')}) stopped at "
                                         f"{held.get('until')} and may have landed: check the chain first")
            elif status not in OPEN:
                raise SudoActRefused(f"act {act_id} is already {status}")
            now = self.clock()
            c = {"by": by, "pid": os.getpid(), "at": _iso_at(now), "until": _iso_at(now + lease_seconds),
                 "nonce": nonce or secrets.token_urlsafe(16),
                 "phase": str(held.get("phase") or "prepared") if mine else "prepared"}
            if held.get("tx_nonce") is not None and (mine or self.stale(rec)):
                # the chain nonce an earlier submit used: a re-sign uses the SAME one, so at most one lands
                c["tx_nonce"] = held["tx_nonce"]
            rec["status"] = "signing"
            rec["claim"] = c
            self._write(rec, p)
        return dict(c)

    def check_claim(self, act_id: str, nonce: str) -> dict:
        """The record, when `nonce` is its live claim; `SudoActRefused` otherwise (no claim, another's, run out)."""
        rec = self.get(act_id)
        if rec is None:
            raise SudoActRefused(f"no act {act_id}")
        held = rec.get("claim") if isinstance(rec.get("claim"), dict) else None
        if rec.get("status") != "signing" or not held or not hmac_eq(str(held.get("nonce") or ""), str(nonce or "")):
            if rec.get("status") not in OPEN:
                raise SudoActRefused(f"act {act_id} is already {rec.get('status')}")
            raise SudoActRefused(f"act {act_id} is not claimed by this signer")
        if not self.live_claim(rec):
            raise SudoActRefused(f"the claim on act {act_id} ran out; start again")
        return rec

    def mark_submitting(self, act_id: str, nonce: str, *, tx_nonce: int | None = None,
                        lease_seconds: int = CLAIM_LEASE) -> dict:
        """The signer's last step before the extrinsic goes out: its live claim's phase becomes `submitting`, with
        the chain nonce the extrinsic uses (`tx_nonce`), and its lease is renewed. From here the act is never
        released: it is decided, or left `signing` to be checked on chain. A claim that carries an earlier
        submit's `tx_nonce` is refused another one."""
        with self._locked():
            p = self._find(act_id)
            if p is None:
                raise SudoActRefused(f"no act {act_id}")
            rec = self._read(p)
            if not isinstance(rec, dict) or rec.get("id") != act_id:
                raise SudoActRefused(f"the file for act {act_id} does not hold that act")
            held = self.live_claim(rec)
            if not held or not hmac_eq(str(held.get("nonce") or ""), str(nonce or "")):
                raise SudoActRefused(f"act {act_id} is not claimed by this signer now; nothing was submitted")
            if tx_nonce is not None:
                if isinstance(tx_nonce, bool) or not isinstance(tx_nonce, int) or tx_nonce < 0:
                    raise SudoActRefused("a chain nonce is a non-negative integer")
                if held.get("tx_nonce") is not None and held["tx_nonce"] != tx_nonce:
                    raise SudoActRefused(f"act {act_id} was submitted before with nonce {held['tx_nonce']}; it is "
                                         f"signed again only with that nonce, not {tx_nonce}")
            held = dict(held, phase="submitting", until=_iso_at(self.clock() + lease_seconds))
            if tx_nonce is not None:
                held["tx_nonce"] = tx_nonce
            rec["claim"] = held
            self._write(rec, p)
        return dict(held)

    def release(self, act_id: str, nonce: str) -> bool:
        """The signer stopped BEFORE it submitted: the act goes back to `parked`. False when the act is not that
        signer's any more, or when its claim is `submitting` (then it stays `signing`, to be checked on chain)."""
        with self._locked():
            p = self._find(act_id)
            if p is None:
                return False
            rec = self._read(p)
            if not isinstance(rec, dict) or rec.get("id") != act_id:
                return False
            held = rec.get("claim") if isinstance(rec.get("claim"), dict) else None
            if rec.get("status") != "signing" or not held or not hmac_eq(str(held.get("nonce") or ""), str(nonce)):
                return False
            if self._phase(rec) == "submitting":
                return False
            del rec["claim"]
            rec["status"] = "parked"
            self._write(rec, p)
        return True

    def decide(self, act_id: str, status: str, *, claim: str | None = None, **outcome: Any) -> dict:
        """Write the act's outcome, once. Only an open act (`parked` or `signing`) is decided, and an act being
        signed under a live claim only by its signer (`claim`: its nonce), so two signers cannot both act on it. A
        stale `signing` act (its signer stopped, maybe after it submitted) may be decided by anyone who has
        looked at the chain. The claim is cleared. `outcome`: tx_hash, block, error, why, decided_by ("words" |
        "mnempass")."""
        if status not in DECIDED:
            raise SudoActRefused("an act is decided as " + ", ".join(DECIDED))
        allowed = {"tx_hash", "block", "error", "why", "decided_by"}
        extra = set(outcome) - allowed
        if extra:
            raise SudoActRefused(f"not an outcome field: {sorted(extra)}")
        if outcome.get("decided_by") not in (None, *DECIDED_BY):
            raise SudoActRefused("decided_by is words or mnempass")
        with self._locked():
            p = self._find(act_id)
            if p is None:
                raise SudoActRefused(f"no act {act_id}")
            rec = self._read(p)
            if not isinstance(rec, dict) or rec.get("id") != act_id:
                raise SudoActRefused(f"the file for act {act_id} does not hold that act")
            if rec.get("status") not in OPEN:
                raise SudoActRefused(f"act {act_id} is already {rec.get('status')}")
            held = self.live_claim(rec)
            if held and not hmac_eq(str(held.get("nonce") or ""), str(claim or "")):
                raise SudoActRefused(f"act {act_id} is being signed elsewhere ({held.get('by')}) until "
                                     f"{held.get('until')}")
            rec.pop("claim", None)
            rec["status"] = status
            rec["decided_at"] = now_iso()
            for k, v in outcome.items():
                if v is not None:
                    rec[k] = v if k == "block" and isinstance(v, int) else str(v)[:2000]
            self._write(rec, p)          # back where it was read, never where the file's own fields point
        return rec


class SudoParked(Exception):
    """A tool stopped at a sudo step: the act is parked, waiting for sudo on the Archivist."""

    def __init__(self, record: dict):
        self.record = dict(record)
        self.act_id = str(record.get("id"))
        dep = record.get("deployment") or "<dep>"
        super().__init__(f"waiting for sudo on the Archivist: act {self.act_id} ({title_of(record)}). Sign it in "
                         f"the Archivist's Sudo tab or run `arann sudo sign {dep} {self.act_id}`, then run this "
                         f"again")


class ParkingSigner:
    """The sudo signer of a hand that does not hold the sudo key. A chain client that meets it (it has `park`)
    parks the call instead of signing it. It cannot sign anything: `sign` and `sign_payload` refuse."""

    def __init__(self, store: SudoActs, *, address: str, deployment: str, genesis: str, origin: dict | None = None,
                 why: str = ""):
        self.store = store
        self.ss58_address = address
        self.deployment = deployment
        self.genesis = genesis
        self.origin = {"by": "console", **dict(origin or {})}
        self.why = why

    def park(self, module: str, function: str, params: dict, *, sudo: bool, expect: dict | None = None) -> NoReturn:
        rec = new_record(deployment=self.deployment, genesis=self.genesis, module=module, function=function,
                         params=params, sudo=sudo, signer=self.ss58_address, origin=self.origin, why=self.why,
                         expect=expect)
        raise SudoParked(self.store.park(rec))

    def _refuse(self, *_a: Any, **_k: Any) -> NoReturn:
        raise ValueError("the sudo key is not here: sudo acts are parked and signed on the Archivist "
                         "(its Sudo tab, or `arann sudo sign`)")

    sign = _refuse
    sign_payload = _refuse

    def __repr__(self) -> str:
        return f"ParkingSigner({self.ss58_address})"


def parks(signer: Any) -> bool:
    """Is `signer` a parking signer (it parks a call instead of signing it)?"""
    return callable(getattr(signer, "park", None))
