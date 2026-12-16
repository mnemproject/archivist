"""mnembyte.net's own accounts (plan row N1, docs/mnembyte-net-plan.md; decision 12).

An account is an email address and a password, kept in the tenant's bucket through the same compare-and-set store
as the drive state and the waiting list (`state.GcsKV`; `MemoryKV` in tests), so any number of instances share
it and nothing needs a query:

    accounts/id/<account id>             the account: email, password hash, state, session epoch, tokens
    accounts/email/<sha256(lower email)>  {"id": <account id>} — the one account an address has

The rules, each pinned by a test in tests/test_accounts.py:

1. **One account per address.** The account is written under a fresh random id FIRST, then the address is
   claimed create-if-absent; a lost race deletes its own account and says the address is taken. A crash between
   the two leaves only an account nothing points to — never an address pointing nowhere.
2. **Passwords are argon2id** (`argon2-cffi`; m=19 MiB, t=2, p=1, the OWASP minimum), the parameters stored with
   each hash; a hash made under older parameters is re-hashed on the next good sign-in. Hashing runs under a
   small semaphore so a burst of sign-ins cannot take an instance's memory.
3. **A password is 10 to 128 characters and not a common one** (nor one character repeated, a run like
   `1234567890`, or the address itself). No other composition rules.
4. **An unknown address costs what a known one does**: `check` hashes against a dummy hash, and answers None for
   both an unknown address and a wrong password.
5. **The account never holds a password, or a token, in the clear**: only the argon2id hash and tokens' SHA-256.
6. **Failed sign-ins are counted per ADDRESS, known or not** (plan row N4; `accounts/fails/<sha256>`), so a limit
   reads the same whether the address has an account: after `TURNSTILE_AFTER` failures in `FAIL_WINDOW` a
   sign-in needs Turnstile; after `LOCK_AFTER`, the address is locked for `LOCK_SECONDS`, doubling with each lock
   that day up to a day, and a locked address is refused even with the right password. A good sign-in clears
   the count; a reset (`unlock`) clears the lock. An attempt is noted as PENDING before its password is checked
   (`begin`), so concurrent attempts cannot all pass the gate: past `TURNSTILE_AFTER` failures-plus-pending they
   need Turnstile, and past `LOCK_AFTER` the attempt is refused as busy. Only a CHECKED wrong password (`failed`)
   is a failure and may lock, so attempts that never pass Turnstile cannot lock anyone out. A record that says
   nothing any more is deleted.
7. **A reset link proves the mailbox** (plan row N5): `<account id>.<secret>`, `RESET_SECONDS`, only its digest
   kept, spent by the new password it sets (which also ends every session). At most one reset mail per account
   every `RESET_EVERY` seconds, and `RESETS_PER_DAY` a day.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .state import KEEP, KV, Conflict, _cas

ID_PREFIX = "accounts/id/"
EMAIL_PREFIX = "accounts/email/"
MIN_PASSWORD, MAX_PASSWORD = 10, 128
FAILS_PREFIX = "accounts/fails/"
FAIL_WINDOW = 15 * 60
TURNSTILE_AFTER, LOCK_AFTER = 5, 10
PENDING_SECONDS = 120        # how long an attempt begun and never settled (a dead instance) holds its place
LOCK_SECONDS, LOCK_MAX = 15 * 60, 24 * 3600
RESET_SECONDS, RESET_EVERY, RESETS_PER_DAY = 3600, 120, 5
HASHING_AT_ONCE = 4          # argon2id at 19 MiB each: at most this many in one instance at a time
_NO_ACCOUNT = "a" + "0" * 32          # read on an unknown address's path; never made (ids are random)

# Commonest passwords of 10+ characters (shorter ones are refused by length anyway).
COMMON = frozenset("""
1234567890 0123456789 0987654321 1234567891 1111111111 0000000000 1q2w3e4r5t qwertyuiop password12
password123 password1! password01 passw0rd12 qwerty1234 qwerty12345 1qaz2wsx3edc iloveyou12 abcdefghij
abcd123456 a1b2c3d4e5 asdfghjkl1 asdfghjkl; zxcvbnm123 123456789a 12345678910 123123123123 1q2w3e4r5t6y
qwertyuiop1 password1234 iloveyou123 princess123 football123 baseball123 sunshine123 superman123
letmein123 welcome123 welcome1234 trustno1234 dragon1234 monkey1234 master1234 michael123 shadow1234
administrator changeme123 changeme1234 qazwsxedcrfv 147258369a 1234qwerasdf q1w2e3r4t5 passwordpassword
mnembyte123 mnembyte1234
""".split())


class AccountError(Exception):
    """An account that cannot be made or changed as asked. The message is for the page."""


class AddressTaken(AccountError):
    """The address already has an account."""


def email_key(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _is_run(pw: str) -> bool:
    """One character repeated, or a run up or down (`abcdefghij`, `9876543210`)."""
    if len(set(pw)) == 1:
        return True
    steps = {ord(b) - ord(a) for a, b in zip(pw, pw[1:])}
    return steps in ({1}, {-1})


def password_problem(password: Any, *, email: str = "") -> Optional[str]:
    """Why `password` cannot be used, for the page; None when it can."""
    if not isinstance(password, str):
        return "Choose a password."
    if len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters."
    if len(password) > MAX_PASSWORD:
        return f"Use at most {MAX_PASSWORD} characters."
    folded = password.lower()
    local = email.strip().lower().split("@", 1)[0]
    if folded in COMMON or _is_run(password) or folded in (email.strip().lower(), local):
        return "That password is too easy to guess. Choose another."
    return None


class Hasher:
    """argon2id with the parameters it was made with kept in the hash itself."""

    def __init__(self, *, time_cost: int = 2, memory_cost: int = 19 * 1024, parallelism: int = 1,
                 at_once: int = HASHING_AT_ONCE):
        from argon2 import PasswordHasher, Type
        self._ph = PasswordHasher(time_cost=time_cost, memory_cost=memory_cost, parallelism=parallelism,
                                  type=Type.ID)
        self._gate = threading.BoundedSemaphore(at_once)
        self._dummy = self._ph.hash(secrets.token_urlsafe(16))

    def hash(self, password: str) -> str:
        with self._gate:
            return self._ph.hash(password)

    def verify(self, stored: Optional[str], password: str) -> bool:
        """True when `password` is the one `stored` was made from. `stored` None hashes against a dummy, so an
        unknown address takes as long as a wrong password."""
        from argon2.exceptions import InvalidHashError, VerificationError
        with self._gate:
            try:
                return self._ph.verify(stored or self._dummy, password) and stored is not None
            except (VerificationError, InvalidHashError):
                return False

    def needs_rehash(self, stored: str) -> bool:
        return self._ph.check_needs_rehash(stored)


@dataclass(frozen=True)
class Account:
    id: str
    email: str
    epoch: int
    created: float

    @property
    def subject(self) -> str:
        """Who this account is to the drive (spaces, records): never the address, which may change."""
        return "mb:" + self.id

    @classmethod
    def of(cls, doc: dict) -> "Account":
        return cls(id=doc["id"], email=doc["email"], epoch=int(doc.get("epoch") or 0),
                   created=float(doc.get("created") or 0))


class Accounts:
    def __init__(self, kv: KV, *, hasher: Optional[Hasher] = None, clock: Callable[[], float] = time.time):
        self.kv, self.clock = kv, clock
        self.hasher = hasher or Hasher()

    # ---- reading ----------------------------------------------------------------------------------------------

    def _doc(self, account_id: str) -> Optional[dict]:
        if not re.fullmatch(r"a[0-9a-f]{32}", account_id or ""):
            return None
        got = self.kv.get(ID_PREFIX + account_id)
        return got[0] if got is not None else None

    def _id_for(self, email: str) -> Optional[str]:
        got = self.kv.get(EMAIL_PREFIX + email_key(email))
        return got[0].get("id") if got is not None else None

    def get(self, account_id: str) -> Optional[Account]:
        doc = self._doc(account_id)
        return Account.of(doc) if doc and doc.get("state") == "active" else None

    def by_email(self, email: str) -> Optional[Account]:
        account_id = self._id_for(email)
        return self.get(account_id) if account_id else None

    # ---- making -----------------------------------------------------------------------------------------------

    def create(self, email: str, password: str) -> Account:
        """A new account for `email` (already checked to be an address, and invited). `AccountError` for a
        password that will not do; `AddressTaken` if the address has an account."""
        problem = password_problem(password, email=email)
        if problem:
            raise AccountError(problem)
        if self._id_for(email):
            raise AddressTaken(email)
        hashed = self.hasher.hash(password)
        account_id = "a" + secrets.token_hex(16)
        now = self.clock()
        self.kv.create(ID_PREFIX + account_id, {"id": account_id, "email": email, "hash": hashed,
                                                "state": "active", "epoch": 0, "created": now})
        try:
            self.kv.create(EMAIL_PREFIX + email_key(email), {"id": account_id, "at": now})
        except Conflict:
            got = self.kv.get(ID_PREFIX + account_id)          # rule 1: the address went to someone else first
            if got is not None:
                self.kv.delete(ID_PREFIX + account_id, got[1])
            raise AddressTaken(email)
        return self.get(account_id)

    # ---- the password -----------------------------------------------------------------------------------------

    def check(self, email: str, password: str) -> Optional[Account]:
        """The account when `password` is right for `email`; None for a wrong password AND an unknown address
        (rule 4). A hash under old parameters is replaced."""
        account_id = self._id_for(email)
        # an unknown address reads a (missing) account too, so both paths cost two reads (rule 4)
        doc = self._doc(account_id) if account_id else self._doc(_NO_ACCOUNT)
        live = doc is not None and doc.get("state") == "active"
        if not self.hasher.verify(doc.get("hash") if live else None, password if isinstance(password, str) else ""):
            return None
        if self.hasher.needs_rehash(doc["hash"]):
            fresh = self.hasher.hash(password)
            self.update(account_id, lambda d: dict(d, hash=fresh) if d.get("hash") == doc["hash"] else KEEP)
        return Account.of(doc)

    def set_password(self, account_id: str, password: str) -> Account:
        """A new password; every session the account had ends (its epoch moves on)."""
        doc = self._doc(account_id)
        if doc is None:
            raise AccountError("There is no such account.")
        problem = password_problem(password, email=doc["email"])
        if problem:
            raise AccountError(problem)
        hashed = self.hasher.hash(password)
        return Account.of(self.update(account_id, lambda d: dict(d, hash=hashed, epoch=int(d.get("epoch") or 0) + 1)))

    def end_sessions(self, account_id: str) -> Account:
        """Sign out everywhere: every session made before now stops being one."""
        return Account.of(self.update(account_id, lambda d: dict(d, epoch=int(d.get("epoch") or 0) + 1)))

    # ---- reset by email (plan row N5) --------------------------------------------------------------------------

    def start_reset(self, email: str) -> Optional[tuple]:
        """(account, reset token) for `email`'s account, or None — no account, or a reset mailed too recently."""
        account = self.by_email(email)
        if account is None:
            return None
        now, minted = self.clock(), []

        def change(doc: dict) -> Any:
            minted.clear()
            sent = [t for t in doc.get("resets") or [] if isinstance(t, (int, float)) and now - t < 24 * 3600]
            if (sent and now - max(sent) < RESET_EVERY) or len(sent) >= RESETS_PER_DAY:
                return KEEP
            secret = secrets.token_urlsafe(24)
            minted.append(f"{account.id}.{secret}")
            return dict(doc, reset=digest(secret), reset_exp=now + RESET_SECONDS, resets=sent + [now])
        self.update(account.id, change)
        return (account, minted[0]) if minted else None

    def _reset_live(self, token: str) -> Optional[tuple]:
        """(account id, digest) of a well-formed token whose account holds that digest, unexpired."""
        account_id, _, secret = token.partition(".") if isinstance(token, str) else ("", "", "")
        if not secret or len(secret) > 128:
            return None
        try:
            want = digest(secret)
        except UnicodeEncodeError:
            return None
        doc = self._doc(account_id)
        if not self._reset_ok(doc, want):
            return None
        return account_id, want

    def _reset_ok(self, doc: Optional[dict], want: str) -> bool:
        import hmac
        got = (doc or {}).get("reset")
        return (isinstance(got, str) and hmac.compare_digest(got, want) and doc.get("state") == "active"
                and isinstance(doc.get("reset_exp"), (int, float)) and self.clock() < doc["reset_exp"])

    def reset_for(self, token: str) -> Optional[Account]:
        """The account a live reset link is for, without spending it."""
        live = self._reset_live(token)
        return self.get(live[0]) if live else None

    def finish_reset(self, token: str, password: str) -> Optional[Account]:
        """Set the new password from a live reset link and spend it; None if the link is not live.
        `AccountError` (the link still good) for a password that will not do. Every session ends."""
        live = self._reset_live(token)
        if live is None:
            return None
        account_id, want = live
        doc = self._doc(account_id)
        problem = password_problem(password, email=doc["email"])
        if problem:
            raise AccountError(problem)
        hashed, done = self.hasher.hash(password), []

        def change(d: dict) -> Any:
            done.clear()
            if not self._reset_ok(d, want):
                return KEEP                                 # spent or replaced meanwhile
            done.append(True)
            out = {k: v for k, v in d.items() if k not in ("reset", "reset_exp")}
            return dict(out, hash=hashed, epoch=int(d.get("epoch") or 0) + 1)
        out = self.update(account_id, change)
        if not done:
            return None
        self.unlock(out["email"])
        return Account.of(out)

    # ---- failed sign-ins (plan row N4) -------------------------------------------------------------------------

    def _fails(self, doc: Optional[dict], now: float) -> list:
        """CONFIRMED failures in the window: attempts whose password was checked and wrong."""
        return [t for t in (doc or {}).get("fails") or [] if isinstance(t, (int, float)) and now - t < FAIL_WINDOW]

    @staticmethod
    def _pending(doc: Optional[dict], now: float) -> list:
        """Attempts begun and not yet settled (Turnstile or the hash still running). They gate concurrency only:
        they never lock an address, and one that never settles (a dead instance) is forgotten after
        PENDING_SECONDS."""
        return [t for t in (doc or {}).get("pending") or []
                if isinstance(t, (int, float)) and now - t < PENDING_SECONDS]

    def gate(self, email: str) -> str:
        """`open`, `turnstile` (a sign-in for this address must pass Turnstile) or `locked`."""
        got = self.kv.get(FAILS_PREFIX + email_key(email))
        doc, now = (got[0] if got else None), self.clock()
        until = (doc or {}).get("locked_until")
        if isinstance(until, (int, float)) and now < until:
            return "locked"
        seen = len(self._fails(doc, now)) + len(self._pending(doc, now))
        return "turnstile" if seen >= TURNSTILE_AFTER else "open"

    def _lock(self, doc: dict, now: float) -> dict:
        last = doc.get("last_lock")
        locks = int(doc.get("locks") or 0) if isinstance(last, (int, float)) and now - last < 24 * 3600 else 0
        return dict(doc, fails=[], locks=locks + 1, last_lock=now,
                    locked_until=now + min(LOCK_SECONDS * (2 ** min(locks, 10)), LOCK_MAX))

    def _tidy(self, doc: dict, now: float) -> Any:
        """None (delete the record) once it says nothing: no failure in the window, nothing in flight, no lock,
        none today."""
        last = doc.get("last_lock")
        if self._fails(doc, now) or self._pending(doc, now) or (isinstance(last, (int, float))
                                                                 and now - last < 24 * 3600):
            return doc
        return None

    @staticmethod
    def _without(stamps: list, stamp: Optional[float]) -> list:
        left = list(stamps)
        if stamp in left:
            left.remove(stamp)                              # this attempt's stamp only, never a twin
        return left

    def begin(self, email: str) -> tuple:
        """Note a sign-in attempt for `email` BEFORE its password is checked, so attempts in flight count too
        (a burst cannot all read "open"). (gate, stamp):

        - `locked`: the address is locked; refused, no stamp.
        - `busy`: confirmed failures plus attempts in flight reached LOCK_AFTER; THIS attempt is refused (try
          later), no stamp, and nothing is locked — only a checked wrong password (`failed`) may lock.
        - `turnstile` / `open`: the attempt goes on with a pending stamp, settled by `failed`, `withdraw` or
          `note_success`."""
        now, out = self.clock(), []

        def change(doc: Optional[dict]) -> Any:
            out.clear()
            doc = dict(doc or {})
            until = doc.get("locked_until")
            if isinstance(until, (int, float)) and now < until:
                out.append(("locked", None))
                return KEEP
            fails, pending = self._fails(doc, now), self._pending(doc, now)
            seen = len(fails) + len(pending)
            if seen >= LOCK_AFTER:                          # too many at once: refuse this one, lock nothing
                out.append(("busy", None))
                return KEEP
            # unique at this float's resolution (~2.4e-7 s near 1.8e9), and never outliving its window
            stamp = now - secrets.randbelow(10 ** 6) * 1e-6
            out.append(("turnstile" if seen >= TURNSTILE_AFTER else "open", stamp))
            return dict(doc, fails=fails, pending=pending + [stamp])
        _cas(self.kv, FAILS_PREFIX + email_key(email), change)
        return out[0]

    def failed(self, email: str, stamp: Optional[float]) -> bool:
        """The attempt's password was checked and wrong: its pending stamp becomes a confirmed failure. True when
        this failure LOCKED the address (only confirmed failures count toward LOCK_AFTER)."""
        now, locked = self.clock(), []

        def change(doc: Optional[dict]) -> Any:
            locked.clear()
            doc = dict(doc or {})
            pending = self._without(self._pending(doc, now), stamp)
            until = doc.get("locked_until")
            if isinstance(until, (int, float)) and now < until:
                return dict(doc, pending=pending)           # already locked: the attempt is settled, no more
            fails = self._fails(doc, now) + [now]
            doc = dict(doc, fails=fails[-LOCK_AFTER:], pending=pending)
            if len(fails) < LOCK_AFTER:
                return doc
            locked.append(True)
            return self._lock(doc, now)
        _cas(self.kv, FAILS_PREFIX + email_key(email), change)
        return bool(locked)

    def withdraw(self, email: str, stamp: Optional[float]) -> None:
        """The attempt was never checked (Turnstile refused it, or the instance was busy): it does not count."""
        if stamp is None:
            return
        now = self.clock()

        def change(doc: Optional[dict]) -> Any:
            if not doc or stamp not in (doc.get("pending") or []):
                return KEEP
            return self._tidy(dict(doc, pending=self._without(self._pending(doc, now), stamp)), now)
        _cas(self.kv, FAILS_PREFIX + email_key(email), change)

    def note_failure(self, email: str) -> bool:
        """An attempt and its failure at once (tests, tools). True when it LOCKED the address."""
        gate, stamp = self.begin(email)
        return stamp is not None and self.failed(email, stamp)

    def note_success(self, email: str, stamp: Optional[float] = None) -> None:
        """A good sign-in: the failures so far are forgotten (a lock already counted stays counted) and this
        attempt's stamp is settled; others' attempts in flight stay. A record left saying nothing is deleted."""
        now = self.clock()
        _cas(self.kv, FAILS_PREFIX + email_key(email),
             lambda doc: KEEP if not doc else self._tidy(
                 dict(doc, fails=[], pending=self._without(self._pending(doc, now), stamp)), now))

    def unlock(self, email: str) -> None:
        """A reset proved the mailbox: no lock, no failures."""
        _cas(self.kv, FAILS_PREFIX + email_key(email), lambda doc: None)

    def update(self, account_id: str, change: Callable[[dict], Any]) -> dict:
        """Compare-and-set on the account; `change` gets a copy and returns the new account (or `KEEP`)."""
        def guarded(doc: Optional[dict]) -> Any:
            if doc is None:
                raise AccountError("There is no such account.")
            return change(doc)
        out = _cas(self.kv, ID_PREFIX + account_id, guarded)
        if out is None:
            raise AccountError("There is no such account.")
        return out
