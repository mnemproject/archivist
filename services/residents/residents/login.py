"""One-time codes: how a resident signs in to the residents portal (docs/residents-build-plan.md, R1).

Carried over from the OAR dashboard's `oar/login.py` (oar-dashboard bbf2344) with its hardening intact and
nothing else: OAR's online mode held every participant's KEY on the server; residents holds none (plan §1.4),
so a code here proves only that someone reached a mailbox, and the concierge records that resident as the one
who acted. What a code is worth: *the concierge acted for the person who could read this mailbox.*

The decisions below all follow from treating a code as a bearer token with a short life:

- **The code is never stored.** Only an HMAC under a server-side pepper. A SALTED HASH ALONE DOES NOT
  BUY WHAT THIS BULLET CLAIMS: six digits is a space of one million and SHA-256 is fast, so an
  attacker holding the store recovers the code in milliseconds and the salt only stops precomputation
  across addresses. The pepper is what makes the store *alone* insufficient — it lives in the process,
  not in the store, so reading the store is no longer a login.
- **Single use.** Consumed on success, and consumed on too many failures — a code that survives its
  own misuse is a code an attacker can keep working on.
- **A wrong code and an unknown email say the SAME thing.** Otherwise the login form is a roster:
  type an address, learn whether that person is on the residency. For a small, named, and not-yet-
  announced cohort, that is a real disclosure.
- **Rate-limited per email AND per source.** Per email alone lets one account be ground from
  anywhere; per source alone lets one machine grind every account. Neither limit is sufficient and
  the pair is cheap.
- **Constant-time comparison**, because a timing difference on a six-digit code is a shortcut.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

#: Long enough to arrive and be typed, short enough that a leaked mailbox is not a standing key.
CODE_TTL_SECONDS = 600
#: Wrong guesses a code survives. The LAST of them consumes it, so this is the total
#: exposure: six digits × five attempts is 1 in 200,000 per code.
MAX_ATTEMPTS = 5
#: Codes per email per window, and per source address per window.
ISSUE_LIMIT_PER_EMAIL = 5
ISSUE_LIMIT_PER_SOURCE = 20
ISSUE_WINDOW_SECONDS = 3600

#: Said to everyone, always — a wrong code, an expired one, an exhausted one, and an email that is
#: not on the residency are one sentence, because any difference between them is a disclosure.
REFUSAL = ("that code is not valid. Codes last ten minutes and can be used once — "
           "ask for a new one and try again.")


_log = logging.getLogger(__name__)


class LoginError(Exception):
    """A refusal the person can act on."""


@dataclass
class Pending:
    """One issued code, as stored. Note what is NOT here: the code."""
    email: str
    person_id: str
    salt: str
    digest: str
    issued_at: float
    attempts: int = 0


class CodeStore(Protocol):
    """Where pending codes live. Deliberately NOT a book — a login code is ephemeral operational
    state, and anchoring one into an immutable archive would be both absurd and permanent."""

    def put(self, email: str, pending: Pending) -> None: ...
    def get(self, email: str) -> Optional[Pending]: ...
    def drop(self, email: str) -> None: ...

    def attempt(self, email: str, judge: Any) -> Any:
        """Read the pending code for `email`, hand it to `judge`, and apply what `judge` decides — as
        ONE atomic step. `judge(pending_or_None)` returns `(result, next)`: `next` is the `Pending` to
        keep, or None to drop it (a pending that was absent stays absent). Returns `result`.

        **ATOMIC, BECAUSE A VERIFY IS A READ-MODIFY-WRITE.** Done as get-then-put, two verifies in
        flight together could both use one code, or two wrong guesses could each count from the same
        `attempts` and the limit would admit more than `MAX_ATTEMPTS`. On one instance that window was
        a thread switch; on a shared store it is a network round trip."""
    def note_issue(self, key: str, now: float) -> int:
        """Record an issue against a rate-limit key; return how many are in the current window."""

    def refund_issue(self, key: str) -> None:
        """Give back the most recent count against `key` — a request that never reached anyone.

        The limit is counted BEFORE the send, and must be: counting after would let a limiter be
        avoided by making sends fail. But the consequence without this is that a person whose codes
        are lost in flight is told "too many codes requested" having received none — refused by a
        budget they never spent, and no wording fixes that because the count is simply wrong."""


class MemoryCodeStore:
    """In-process. Correct for local mode, for tests, and for a single-instance deployment.

    A MULTI-INSTANCE DEPLOYMENT NEEDS THE SHARED STORE, not this one: two instances would each hold
    half the pending codes and a person would be refused whenever the load balancer sent their verify
    to the other one. That failure looks exactly like a wrong code, which is the worst way to
    discover it — hence `DatastoreCodeStore` and a deployment note rather than a default that only
    works small."""

    def __init__(self) -> None:
        self._pending: dict = {}
        self._issues: dict = {}
        self._lock = threading.Lock()
        self._pruned_at = float("-inf")

    def put(self, email: str, pending: Pending) -> None:
        with self._lock:
            # PRUNED HERE, because nothing else expires a pending in memory — and since every request
            # now stores one (a decoy for an unknown address), unpruned it would grow with every
            # address anyone typed. The rate-limit windows are pruned by the same pass.
            # AT MOST ONCE A MINUTE: the pass scans the whole store under the lock, and a flood of
            # distinct addresses would otherwise make every request pay for every earlier one.
            if pending.issued_at - self._pruned_at < 60:
                self._pending[email] = pending
                return
            self._pruned_at = pending.issued_at
            cutoff = pending.issued_at - CODE_TTL_SECONDS
            for k in [k for k, p in self._pending.items() if p.issued_at < cutoff]:
                del self._pending[k]
            old = pending.issued_at - ISSUE_WINDOW_SECONDS
            for k in [k for k, ts in self._issues.items() if not ts or max(ts) < old]:
                del self._issues[k]
            self._pending[email] = pending

    def get(self, email: str) -> Optional[Pending]:
        return self._pending.get(email)

    def drop(self, email: str) -> None:
        with self._lock:
            self._pending.pop(email, None)

    def attempt(self, email: str, judge: Any) -> Any:
        with self._lock:
            pending = self._pending.get(email)
            result, nxt = judge(pending)
            if nxt is not None:
                self._pending[email] = nxt
            elif pending is not None:
                self._pending.pop(email, None)
            return result

    def note_issue(self, key: str, now: float) -> int:
        with self._lock:
            window = [t for t in self._issues.get(key, []) if now - t < ISSUE_WINDOW_SECONDS]
            window.append(now)
            self._issues[key] = window
            return len(window)

    def refund_issue(self, key: str) -> None:
        with self._lock:
            window = self._issues.get(key) or []
            if window:
                window.pop()


#: The Datastore database the shared store lives in — its OWN database, never the index's
#: `(default)`, so the runtime account can be granted this one and nothing the index holds.
LOGIN_DATABASE_DEFAULT = "residents-login"
_CODE_KIND = "ResidentsLoginCode"
_ISSUE_KIND = "ResidentsLoginIssues"


def _race_errors() -> tuple:
    """The exceptions that mean "a concurrent transaction won" — the only ones worth retrying. A commit
    that failed any OTHER way (a deadline, an outage) may have APPLIED, so retrying it would count an
    issue twice; those raise."""
    try:
        from google.api_core import exceptions as gexc
        return (gexc.Aborted, gexc.Conflict)
    except Exception:  # noqa: BLE001 — no google client: nothing is a race
        return ()


def _expires(seconds_from_now: float, now: float):
    """A UTC datetime `seconds_from_now` after `now`, for the Datastore TTL policy on `expires_at`."""
    import datetime as _dt
    return _dt.datetime.fromtimestamp(now + seconds_from_now, tz=_dt.timezone.utc)


#: A window never needs more entries than the largest limit it is compared against, plus one.
_WINDOW_CAP = max(ISSUE_LIMIT_PER_EMAIL, ISSUE_LIMIT_PER_SOURCE) + 1


class DatastoreCodeStore:
    """The SHARED store: pending codes and rate-limit windows in Datastore, so the instance that
    sends a code and the one that checks it need not be the same one — a redeploy, a scale-out or a
    restart between the two no longer turns a correct code into "not valid".

    WHAT IS STORED: the salted HMAC of the code (never the code — the pepper stays in `Login`), the
    person id, the attempt count, the timestamps, and an `expires_at` the database's TTL policy deletes
    by. NOT the email: entities are keyed by HMAC(`key_secret`, email) and the address is supplied by
    the caller on every read. Rate-limit windows are keyed the same way, so a source IP is not
    recoverable from a key by trying all 2^32 of them.

    Every read-modify-write (`attempt`, `note_issue`, `refund_issue`) runs in a transaction. A lost race
    in `attempt` raises, and `Login.verify` answers it with the one refusal, leaving the code for the
    retry; a lost race in a rate-limit update is retried, and nothing else is.

    `client` is a `google.cloud.datastore.Client` bound to the login database (`for_project`), or a
    test double with the same five calls: `key`, `get`, `put`, `delete`, `transaction`."""

    _WINDOW_TRIES = 5

    def __init__(self, client: Any, key_secret: bytes, entity: Any = None) -> None:
        if not key_secret:
            raise ValueError("DatastoreCodeStore needs a key secret: key names must not be guessable")
        self.client = client
        self._secret = key_secret
        if entity is None:
            from google.cloud import datastore
            entity = datastore.Entity
        self._entity = entity

    @classmethod
    def for_project(cls, project: str, key_secret: bytes,
                    database: str = LOGIN_DATABASE_DEFAULT) -> "DatastoreCodeStore":
        from google.cloud import datastore
        return cls(datastore.Client(project=project, database=database), key_secret)

    def probe(self) -> None:
        """A WRITE and a delete of a probe entity — raises unless the database exists AND the runtime
        account may write it. A read alone passes a read-only grant, and then every sign-in would fail
        at its first write.

        ITS OWN KEY PER CALL: a rollout starts several instances at once, and a shared probe key made
        their transactions collide — the losers fell back to memory, which is the bug this store
        exists to end. A lost race is retried like any other."""
        import uuid as _uuid

        k = self.client.key(_CODE_KIND, f"probe-{_uuid.uuid4().hex}")
        races = _race_errors()
        for tried in range(1, self._WINDOW_TRIES + 1):
            try:
                with self.client.transaction():
                    self.client.get(k)
                    # an expiry, so a probe whose delete fails is still cleaned up by the TTL policy
                    self.client.put(self._new(k, {"probe": True,
                                                  "expires_at": _expires(CODE_TTL_SECONDS, time.time())}))
                break
            except races:
                if tried == self._WINDOW_TRIES:
                    raise
        self.client.delete(k)

    def _name(self, value: str) -> str:
        return hmac.new(self._secret, value.encode(), hashlib.sha256).hexdigest()

    def _code_key(self, email: str) -> Any:
        return self.client.key(_CODE_KIND, self._name(f"email:{email}"))

    def _new(self, key: Any, fields: dict) -> Any:
        # NOTHING IS INDEXED: every read is by key, and a Datastore TTL policy does not need its field
        # indexed (the docs advise exempting it at high write rates).
        ent = self._entity(key=key, exclude_from_indexes=tuple(fields))
        ent.update(fields)
        return ent

    @staticmethod
    def _pending(email: str, ent: Any) -> Optional[Pending]:
        if ent is None:
            return None
        return Pending(email=email, person_id=str(ent.get("person_id") or ""),
                       salt=str(ent.get("salt") or ""), digest=str(ent.get("digest") or ""),
                       issued_at=float(ent.get("issued_at") or 0.0),
                       attempts=int(ent.get("attempts") or 0))

    def _pending_entity(self, email: str, p: Pending) -> Any:
        return self._new(self._code_key(email), {
            "person_id": p.person_id, "salt": p.salt, "digest": p.digest,
            "issued_at": float(p.issued_at), "attempts": int(p.attempts),
            "expires_at": _expires(CODE_TTL_SECONDS, float(p.issued_at))})

    def put(self, email: str, pending: Pending) -> None:
        self.client.put(self._pending_entity(email, pending))

    def get(self, email: str) -> Optional[Pending]:
        return self._pending(email, self.client.get(self._code_key(email)))

    def drop(self, email: str) -> None:
        self.client.delete(self._code_key(email))

    def attempt(self, email: str, judge: Any) -> Any:
        with self.client.transaction():
            pending = self._pending(email, self.client.get(self._code_key(email)))
            result, nxt = judge(pending)
            if nxt is not None:
                self.client.put(self._pending_entity(email, nxt))
            elif pending is not None:
                self.client.delete(self._code_key(email))
        return result

    def _window(self, key: str, change: Any) -> list:
        k = self.client.key(_ISSUE_KIND, self._name(key))
        races = _race_errors()
        for tried in range(1, self._WINDOW_TRIES + 1):
            try:
                with self.client.transaction():
                    ent = self.client.get(k)
                    window = change([float(t) for t in ((ent or {}).get("times") or [])])
                    if window is not None:
                        window = window[-_WINDOW_CAP:]
                        self.client.put(self._new(k, {
                            "times": window,
                            "expires_at": _expires(ISSUE_WINDOW_SECONDS, max(window) if window else 0.0)}))
                return window or []
            except races:
                if tried == self._WINDOW_TRIES:
                    raise
        raise RuntimeError("unreachable")  # pragma: no cover

    def note_issue(self, key: str, now: float) -> int:
        def add(times: list) -> list:
            return [t for t in times if now - t < ISSUE_WINDOW_SECONDS] + [float(now)]
        return len(self._window(key, add))

    def refund_issue(self, key: str) -> None:
        self._window(key, lambda times: times[:-1] if times else None)


class Login:
    """Issue and verify one-time codes."""

    def __init__(self, store: CodeStore, mailer: Any, resolve_person: Any, *,
                 now: Any = None, code_length: int = 6, pepper: Optional[bytes] = None,
                 send_sync: bool = False, tenant: str = "") -> None:
        self.store = store
        self.mailer = mailer
        self.resolve_person = resolve_person     # email -> person_id | None
        self._now = now or time.time
        self.code_length = code_length
        # A PROCESS-LOCAL PEPPER BY DEFAULT, and that default has a real consequence worth stating:
        # restarting the deployment invalidates every code in flight, and a multi-instance deployment
        # must be given the SAME pepper explicitly or half the verifies will fail. Both are the honest
        # costs of the store alone not being enough; a pepper read from the store would buy nothing.
        self.pepper = pepper or os.environ.get("RESIDENTS_LOGIN_PEPPER", "").encode() or os.urandom(32)
        self._send_sync = send_sync
        self.tenant = tenant or "the residents portal"

    # ------------------------------------------------------------------ issuing

    def _mint_code(self) -> str:
        """Six digits from a CSPRNG. `secrets`, never `random` — `random` is seeded predictably and
        a login code drawn from it is guessable by anyone who can watch a few."""
        upper = 10 ** self.code_length
        return str(secrets.randbelow(upper)).zfill(self.code_length)

    def _digest(self, email: str, code: str, salt: str) -> str:
        """HMAC-SHA256 under the deployment's pepper.

        A bare salted hash would make the store readable-is-loginable: 10^6 candidates against a fast
        hash is milliseconds of work, and the salt only prevents sharing that work between addresses.
        The pepper is held by the PROCESS and never written to the store, so an attacker who reads the
        store still has nothing to grind against."""
        return hmac.new(self.pepper, f"{salt}:{email.lower()}:{code}".encode(),
                        hashlib.sha256).hexdigest()

    def issue(self, email: str, *, source: str = "") -> None:
        """Send a code, if this email belongs to an active resident.

        RETURNS NOTHING AND RAISES NOTHING for an unknown email. The caller shows "if that address is
        on the portal, a code is on its way" either way — anything else turns the form into a
        roster of who was selected, which for a cohort announced days ago is a disclosure that is not
        the dashboard's to make."""
        now = self._now()
        email = (email or "").strip().lower()
        if not email:
            raise LoginError("an email address is needed")

        # Rate limits FIRST, and counted even for unknown addresses — a limiter that only counts
        # known ones tells an attacker which addresses are real by which ones get limited.
        # The SOURCE first: a source already over its limit then adds no row per address it types.
        if source and self.store.note_issue(f"source:{source}", now) > ISSUE_LIMIT_PER_SOURCE:
            raise LoginError("too many sign-in attempts from here. Try again in an hour.")
        if self.store.note_issue(f"email:{email}", now) > ISSUE_LIMIT_PER_EMAIL:
            raise LoginError("too many codes requested for that address. Try again in an hour.")

        person_id = self.resolve_person(email)

        # THE CODE IS MINTED AND HASHED ON BOTH BRANCHES. A silent return is only silent in what it
        # SAYS: an unknown address that returns here having done no work, against a known one that
        # mints, hashes, writes the store and makes a synchronous HTTPS POST, differs by a network
        # round trip — and a round trip is legible from outside. That hands back exactly the roster
        # the silent return exists to hide, which is the whole disclosure argument defeated by a
        # stopwatch. The remaining difference is the send itself, which is why it is DEFERRED below
        # rather than awaited.
        code = self._mint_code()
        salt = secrets.token_hex(8)
        digest = self._digest(email, code, salt)
        # THE STORE WRITE TOO, on both branches — an unknown address stores a decoy (no person, so it can
        # never sign anyone in: `verify` refuses an empty person). On a shared store the write is a
        # network commit, and doing it for known addresses only was the same stopwatch tell as the
        # send. A failed write ends BOTH branches the same way: silently, nothing sent — an error page
        # for a known address and "a code is on its way" for an unknown one would be the roster again.
        try:
            self.store.put(email, Pending(email=email, person_id=person_id or "", salt=salt,
                                          digest=digest, issued_at=now))
        except Exception:  # noqa: BLE001
            _log.error("could not store a sign-in code; none was sent", exc_info=True)
            return
        if not person_id:
            return                    # silent, deliberately — see the docstring
        body = (f"Your code is {code}.\n\n"
                f"It lasts ten minutes and can be used once. If you did not ask for it, nothing has "
                f"happened to your account — you can ignore this.\n\n"
                f"— {self.tenant}\n")
        try:
            self.deliver(email, f"Your sign-in code for {self.tenant}", body, code=code)
        except Exception:  # noqa: BLE001
            self._refund(email)
            # THE CODE IS ALREADY STORED AND THE BUDGET ALREADY SPENT. Propagating here would let a
            # Brevo outage lock a person out of a code that is sitting valid in the store while their
            # rate limit burns — and it would say so differently than for an unknown address, which is
            # the disclosure again. The person retries; the store's single-use rule makes the stale
            # code harmless.
            _log.warning("could not deliver a sign-in code", exc_info=True)

    def deliver(self, email: str, subject: str, body: str, *, code: Optional[str] = None) -> None:
        """Send the code WITHOUT BLOCKING THE CALLER, on a daemon thread.

        NON-BLOCKING BY DEFAULT, not by override. The previous version was a seam with a synchronous
        body and a docstring asking a deployment to replace it — and nothing did, so the timing tell
        this was meant to remove was still there in every deployment that existed. A seam nobody takes
        is a fix nobody has; the default has to be the safe one, and an override can make it fancier.

        A DAEMON THREAD, not a pool: the estate has already paid for this lesson once, in the CLI that
        would not exit because `concurrent.futures` joins its workers at interpreter shutdown no matter
        what you pass to `shutdown()`. A daemon thread in flight when the process ends simply dies, and
        an undelivered code is the same situation as an undelivered email — the person asks again.

        `Login` stays usable synchronously by passing `send=` — which is what the tests do, since a
        thread would make them race."""
        if self._send_sync:
            self._send(email, subject, body, code)
            return
        threading.Thread(target=self._send_quietly, args=(email, subject, body, code),
                         name="residents-login-send", daemon=True).start()

    def _send(self, email: str, subject: str, body: str, code: Optional[str]) -> None:
        """A mailer that words the mail itself (`send_code`: the hands, online — R12a) is given the CODE and nothing
        else; any other mailer gets the portal's own subject and body."""
        send_code = getattr(self.mailer, "send_code", None)
        if code is not None and callable(send_code):
            send_code(email, code)
        else:
            self.mailer.send(email, subject, body)

    def _send_quietly(self, email: str, subject: str, body: str, code: Optional[str] = None) -> None:
        try:
            self._send(email, subject, body, code)
        except Exception:  # noqa: BLE001 — nobody is waiting; the log is the only place to say so
            _log.warning("could not deliver a sign-in code", exc_info=True)
            self._refund(email)

    def _refund(self, email: str) -> None:
        """A code nobody received did not cost the person a request.

        **THE LOAD-BEARING PROPERTY IS THAT THIS TOUCHES `email:` AND NEVER `source:`**, and the
        symmetry that looks missing here is the whole defence. The per-email budget protects one
        mailbox's owner from being ground; the per-SOURCE budget protects every account from one
        machine. Refunding the source counter would let an attacker who can make sends fail — and a
        flood of requests to addresses that bounce is one way to do that — grind the roster with no
        ceiling at all. So: no source refund, not for symmetry, not for tidiness.

        What this prevents is the case with no good wording: someone refused with "too many codes
        requested" who has received none, out of a budget they never spent."""
        refund = getattr(self.store, "refund_issue", None)
        if refund:
            try:
                refund(f"email:{email}")
            except Exception:  # noqa: BLE001 — a refund that fails is the old behaviour, not worse
                _log.debug("could not refund a rate-limit slot", exc_info=True)

    # ------------------------------------------------------------------ verifying

    def verify(self, email: str, code: str) -> str:
        """Return the `person_id` this code authenticates, or raise the one refusal.

        Every failure path says the SAME sentence, and the caller must not add detail to it."""
        email = (email or "").strip().lower()
        now = self._now()
        typed = (code or "").strip()

        def judge(pending: Optional[Pending]):
            """`(person_id or None, the Pending to keep or None to drop)` — applied atomically by the
            store (`CodeStore.attempt`)."""
            if not pending:
                return None, None
            if now - pending.issued_at > CODE_TTL_SECONDS:
                return None, None
            got = self._digest(email, typed, pending.salt)
            if hmac.compare_digest(got, pending.digest):
                return pending.person_id, None    # SINGLE USE — consumed on success
            # A WRONG GUESS IS COUNTED AFTER THE COMPARISON, and the LAST ALLOWED ONE CONSUMES THE
            # CODE. Counting first and testing `> MAX_ATTEMPTS` let the code survive its own limit
            # and die only on the following attempt — one more guess than the constant says.
            pending.attempts += 1
            if pending.attempts >= MAX_ATTEMPTS:
                # It dies rather than merely refusing: a code that outlives its own misuse is one an
                # attacker can keep working on for the rest of its ten minutes.
                return None, None
            return None, pending

        try:
            person_id = self.store.attempt(email, judge)
        except LoginError:
            raise
        except Exception:  # noqa: BLE001 — a lost transaction or an outage: the code is untouched
            # THE SAME SENTENCE, because any other one is a disclosure; the log says what happened.
            # A transaction that lost a race applied nothing, so the code is still there for a retry.
            _log.warning("the sign-in code store could not complete a verify", exc_info=True)
            raise LoginError(REFUSAL) from None
        if not person_id:
            raise LoginError(REFUSAL)
        return person_id
