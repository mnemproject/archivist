"""mnembyte.net's own waiting list (plan row A3w, docs/mnembyte-net-plan.md).

Until 2026-11-20 the front door sent its waiting list to mnem.com's auth service. mnembyte.net now keeps it
itself: one object per address in a bucket of the tenant (`state.GcsKV` under `waitlist/`; `MemoryKV` in tests),
written with the store's compare-and-set, so any number of instances share it. The confirmation mail goes from
the tenant's own sender (hello@example.org): through Gmail, as a Workspace mailbox by domain-wide delegation
(`GmailMailer`, `MNEMBYTE_FRONT_MAIL_SA`), or through the tenant's own Brevo key (`BrevoMailer`) — one or the
other, never both (`mailer_from_env`).

The rules, each pinned by a test in tests/test_waitlist.py:

1. **An entry is kept before any mail is sent, and a failed send never loses it.** The entry says the mail
   failed; asking again sends it again, and `resend_unsent` (the operator's `python -m mnembyte.waitlist resend`)
   sends every one still owed.
2. **A confirm link proves the address.** Its token is `<entry key>.<secret>`; only the secret's SHA-256 is kept,
   it lasts `CONFIRM_SECONDS`, and it works once. An entry is on the list only once confirmed.
3. **No address is told apart.** Joining with an address already on the list, pending or confirmed, reads the
   same as a new one ("check your email") — and so does a join whose mail failed; nothing is mailed to a
   confirmed address again.
4. **Mail to one address is throttled**: at most one confirmation per `RESEND_SECONDS`, `MAILS_PER_DAY` a day —
   except that a mail that FAILED may be asked for again at once (nothing reached the person).
5. **Turnstile, when configured, is checked server-side and fails closed**: no token, a refused token, or a
   siteverify that cannot be reached is "not checked".
6. **Only a confirmed entry is admitted** (plan row N2): `admit` marks it `invited` and mails an invite link
   (`/signup?invite=<entry key>.<secret>`, `INVITE_SECONDS`, only its digest kept). The invite is SPENT when its
   account is made (`spend_invite`, status `joined`), so it opens one sign-up. A failed invite mail is owed like a
   confirmation, and `resend_unsent` sends both kinds.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Any, Callable, Optional
from urllib.parse import urlencode

from .state import KEEP, KV, _cas

log = logging.getLogger("mnembyte.waitlist")

CONFIRM_SECONDS = 7 * 24 * 3600
INVITE_SECONDS = 14 * 24 * 3600
SENDING_GRACE = 15 * 60      # a mail still "sending" after this long is owed (its instance stopped mid-send)
RESEND_SECONDS = 10 * 60
MAILS_PER_DAY = 5
DAY = 24 * 3600
SITEVERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
BREVO_SEND = "https://api.brevo.com/v3/smtp/email"
GMAIL_SEND = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SERVICE_ACCOUNT = re.compile(r"[a-z][a-z0-9-]{4,61}[a-z0-9]@[a-z][a-z0-9-]{4,61}[a-z0-9]\.iam\.gserviceaccount\.com")
PREFIX = "waitlist/"

# Fetch(method, url, body, headers) -> (status, body), as in front.py.
Fetch = Callable[[str, str, Optional[bytes], dict], tuple]

# One address, ASCII only: a local part with none of whitespace, control characters or the characters that mean
# something in an address LIST (`@ < > , ; : " ' ( ) [ ] \`), one @, a dotted domain. It goes into a JSON body for
# Brevo or the To header of a Gmail message, and in the header it must stay exactly one plain mailbox — never a
# group (`x:v@e`), a display name (`f<v@e`), a second recipient (`a,v@e`) or a comment; the same class as the
# concierge's `_ADDRESS`.
_EMAIL = re.compile(r"[^@\s<>,;\"'()\[\]\\:\x00-\x1f\x7f]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+", re.ASCII)


def clean_email(raw: str) -> Optional[str]:
    """The address as entered (stripped), or None if it is not one."""
    email = (raw or "").strip()
    if len(email) > 254 or not email.isascii() or not _EMAIL.fullmatch(email):
        return None
    return email


def entry_key(email: str) -> str:
    """The entry's name: the SHA-256 of the address, case-folded — never the address itself in a key."""
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


class MailFailed(Exception):
    """The mail service did not take the message. The message is for the log, never the page."""


class BrevoMailer:
    """Brevo's transactional send (`POST /v3/smtp/email`) from one sender, plain text."""

    def __init__(self, api_key: str, *, sender: str, name: str = "mnembyte", fetch: Fetch, url: str = BREVO_SEND):
        if not api_key:
            raise ValueError("a Brevo API key is required")
        self._key, self._sender, self._fetch, self._url = api_key, {"email": sender, "name": name}, fetch, url

    def send(self, *, to: str, subject: str, text: str) -> None:
        body = json.dumps({"sender": self._sender, "to": [{"email": to}], "subject": subject,
                           "textContent": text}).encode()
        try:
            status, answer = self._fetch("POST", self._url, body, {"api-key": self._key, "accept": "application/json",
                                                                   "content-type": "application/json"})
        except Exception as e:  # noqa: BLE001 — an unreachable mail service is a failed send, never a crash
            raise MailFailed(f"brevo could not be reached: {e}") from e
        if not 200 <= int(status) < 300:
            # Brevo's 401 "unrecognised IP address" (its authorised-IP list) lands here, with its own words
            raise MailFailed(f"brevo answered {status}: {bytes(answer or b'')[:300]!r}")


class GmailMailer:
    """Gmail API `users.messages.send` as `sender` — a Workspace mailbox — by domain-wide delegation, signed
    keylessly: the drive's service account signs its own delegation JWT through the IAM Credentials API (it needs
    Token Creator on ITSELF), and the Workspace admin authorises that account's client id for `gmail.send` only.
    No key file anywhere; the same transport as the concierge's (services/concierge/concierge/mail.py).

    Plain text, one recipient, the subject one line (control characters refused, so nothing can add a header).
    Any failure — the token, the connection, a non-2xx — is `MailFailed`: the waiting list keeps the entry and
    the mail owed. `token()` is the seam the tests replace; the live one keeps its credentials until they lapse."""

    def __init__(self, service_account: str, *, sender: str, name: str = "mnembyte", fetch: Fetch,
                 token: Optional[Callable[[], str]] = None, url: str = GMAIL_SEND):
        if not _SERVICE_ACCOUNT.fullmatch(service_account or ""):
            raise ValueError("Gmail needs a service account address (…@<project>.iam.gserviceaccount.com)")
        if clean_email(sender) is None:
            raise ValueError("the Gmail sender must be an email address")
        if _CONTROL.search(name):
            raise ValueError("the sender's name is one line")
        self.service_account, self.sender, self._name, self._fetch, self._url = \
            service_account, sender, name, fetch, url
        self._token = token or self._live_token
        self._creds, self._lock = None, threading.Lock()

    def _live_token(self) -> str:  # pragma: no cover — live transport
        import google.auth
        from google.auth import iam
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account
        with self._lock:
            if self._creds is None or not self._creds.valid:
                source, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
                signer = iam.Signer(Request(), source, self.service_account)
                creds = service_account.Credentials(signer, self.service_account,
                                                    "https://oauth2.googleapis.com/token",
                                                    scopes=[GMAIL_SEND_SCOPE], subject=self.sender)
                creds.refresh(Request())                 # signJwt + the token exchange
                self._creds = creds
            return self._creds.token

    def message(self, *, to: str, subject: str, text: str) -> bytes:
        """The raw RFC 5322 message (pure)."""
        rcpt = clean_email(to)
        if rcpt is None:
            raise MailFailed("not an address")
        if _CONTROL.search(subject or ""):
            raise MailFailed("the subject is one line")
        msg = EmailMessage()
        msg["From"] = formataddr((self._name, self.sender))
        msg["To"] = rcpt
        msg["Subject"] = subject
        msg["Date"] = formatdate(usegmt=True)
        msg["Message-ID"] = make_msgid(domain=self.sender.rsplit("@", 1)[-1])
        msg.set_content(text)
        return msg.as_bytes()

    def send(self, *, to: str, subject: str, text: str) -> None:
        raw = self.message(to=to, subject=subject, text=text)
        try:
            token = self._token()
        except Exception as e:  # noqa: BLE001 — no token, nothing sent: a failed send, never a crash
            # the type only: a token endpoint's or IAM's answer is not for the log or the entry
            raise MailFailed(f"gmail credentials could not be prepared: {type(e).__name__}") from e
        body = json.dumps({"raw": base64.urlsafe_b64encode(raw).decode("ascii")}).encode()
        try:
            status, answer = self._fetch("POST", self._url, body, {"authorization": f"Bearer {token}",
                                                                   "accept": "application/json",
                                                                   "content-type": "application/json"})
        except Exception as e:  # noqa: BLE001
            raise MailFailed(f"gmail could not be reached: {e}") from e
        if not 200 <= int(status) < 300:
            raise MailFailed(f"gmail answered {status}: {bytes(answer or b'')[:300]!r}")


MAIL_ENV = ("MNEMBYTE_FRONT_MAIL_SA", "MNEMBYTE_FRONT_BREVO_API_KEY")


def mailer_from_env(env: Any, *, sender: str, fetch: Fetch):
    """The waiting list's mailer: Gmail when `MNEMBYTE_FRONT_MAIL_SA` is set, Brevo when
    `MNEMBYTE_FRONT_BREVO_API_KEY` is. Exactly one: neither, or both, is a ValueError — the sender is never picked
    silently."""
    sa = (env.get("MNEMBYTE_FRONT_MAIL_SA") or "").strip()
    brevo = (env.get("MNEMBYTE_FRONT_BREVO_API_KEY") or "").strip()
    if sa and brevo:
        raise ValueError("set MNEMBYTE_FRONT_MAIL_SA (Gmail) or MNEMBYTE_FRONT_BREVO_API_KEY (Brevo), not both")
    if sa:
        return GmailMailer(sa, sender=sender, fetch=fetch)
    if brevo:
        return BrevoMailer(brevo, sender=sender, fetch=fetch)
    raise ValueError("the waiting list's mail needs MNEMBYTE_FRONT_MAIL_SA (Gmail) or MNEMBYTE_FRONT_BREVO_API_KEY")


class Turnstile:
    """Cloudflare Turnstile's siteverify, failing CLOSED."""

    def __init__(self, site_key: str, secret: str, *, fetch: Fetch, url: str = SITEVERIFY):
        if not site_key or not secret:
            raise ValueError("Turnstile needs both its site key and its secret")
        self.site_key, self._secret, self._fetch, self._url = site_key, secret, fetch, url

    def passes(self, token: Optional[str], *, ip: Optional[str] = None) -> bool:
        if not token or len(token) > 2048:
            return False
        form = {"secret": self._secret, "response": token}
        if ip:
            form["remoteip"] = ip
        try:
            status, body = self._fetch("POST", self._url, urlencode(form).encode(),
                                       {"content-type": "application/x-www-form-urlencoded",
                                        "accept": "application/json"})
            return status == 200 and json.loads(body).get("success") is True
        except Exception:  # noqa: BLE001 — an abuse gate that cannot be checked is closed
            log.warning("mnembyte waitlist: Turnstile could not be checked", exc_info=True)
            return False


@dataclass(frozen=True)
class Joined:
    """What a join did. `mailed` False with `owed` True: the entry is kept, its mail is still owed."""
    mailed: bool
    owed: bool


class Waitlist:
    def __init__(self, kv: KV, *, mailer: Any, public_base: str, clock: Callable[[], float] = time.time,
                 product: str = "mnembyte"):
        self.kv, self.mailer, self.clock, self.product = kv, mailer, clock, product
        self.base = public_base.rstrip("/")

    # ---- the mail --------------------------------------------------------------------------------------------

    # A token kind: (the entry's digest field, its expiry field, its mail-outcome field, its lifetime).
    KINDS = {"confirm": ("confirm", "confirm_exp", "mail", CONFIRM_SECONDS),
             "invite": ("invite", "invite_exp", "invite_mail", INVITE_SECONDS)}

    def _mail(self, email: str, token: str, kind: str = "confirm") -> None:
        if kind == "invite":
            link = f"{self.base}/signup?{urlencode({'invite': token})}"
            self.mailer.send(to=email, subject=f"Your place on {self.product} is ready",
                             text=(f"You asked to join {self.product}, and there is a place for you now.\n\n"
                                   f"Make your account (choose a password):\n\n{link}\n\nThe link works once and "
                                   f"lasts fourteen days. If you did not ask for this, do nothing.\n"))
            return
        link = f"{self.base}/waitlist/confirm?{urlencode({'token': token})}"
        self.mailer.send(to=email, subject=f"Confirm your place on the {self.product} waiting list",
                         text=(f"Someone, we hope you, asked to join the {self.product} waiting list with this "
                               f"address.\n\nConfirm your place:\n\n{link}\n\nThe link lasts seven days. If it was "
                               f"not you, do nothing: an address that is not confirmed is not on the list.\n"))

    # ---- joining ---------------------------------------------------------------------------------------------

    def join(self, email: str) -> Joined:
        """Keep `email` on the list (pending until confirmed) and send its confirmation if one is due."""
        key, now = entry_key(email), self.clock()
        minted: dict = {}

        def change(doc: Optional[dict]) -> Any:
            minted.clear()
            if doc is not None and doc.get("status") in ("confirmed", "invited", "joined"):
                return KEEP                                     # on the list already; nothing to mail
            doc = doc or {"email": email, "status": "pending", "created": now, "mails": []}
            recent = [t for t in doc.get("mails") or [] if isinstance(t, (int, float)) and now - t < DAY]
            failed = doc.get("mail") == "failed"
            if not failed and ((recent and now - max(recent) < RESEND_SECONDS) or len(recent) >= MAILS_PER_DAY):
                return KEEP                                     # mailed a moment ago: no second mail yet
            secret = secrets.token_urlsafe(24)
            minted["token"] = f"{key}.{secret}"
            return dict(doc, confirm=_digest(secret), confirm_exp=now + CONFIRM_SECONDS, mail="sending",
                        mails=(recent + [now])[-4 * MAILS_PER_DAY:])

        _cas(self.kv, PREFIX + key, change)                     # the entry is kept BEFORE any mail goes
        if "token" not in minted:
            return Joined(mailed=False, owed=False)
        return self._send(key, email, minted["token"])

    def _send(self, key: str, email: str, token: str, kind: str = "confirm") -> Joined:
        try:
            self._mail(email, token, kind)
        except Exception as e:  # noqa: BLE001 — a failed send never loses the entry (rule 1)
            log.warning("mnembyte waitlist: the %s mail was not sent (entry kept): %s", kind, e)
            self._mark(key, token, kind, "failed", str(e)[:300])
            return Joined(mailed=False, owed=True)
        self._mark(key, token, kind, "sent", None)
        return Joined(mailed=True, owed=False)

    def _mark(self, key: str, token: str, kind: str, outcome: str, error: Optional[str]) -> None:
        digest = _digest(token.split(".", 1)[1])
        field, _, outcome_field, _ = self.KINDS[kind]

        def change(doc: Optional[dict]) -> Any:
            if doc is None or doc.get(field) != digest:
                return KEEP                                     # a newer mail (or a confirm) came in between
            return dict(doc, **{outcome_field: outcome, outcome_field + "_error": error})
        try:
            _cas(self.kv, PREFIX + key, change)
        except Exception:  # noqa: BLE001 — the entry itself is kept; only its mail note could not be written
            log.warning("mnembyte waitlist: a mail outcome could not be noted", exc_info=True)

    # ---- confirming ------------------------------------------------------------------------------------------

    @staticmethod
    def _split(token: str) -> Optional[tuple]:
        """(entry key, the secret's digest) of a well-formed token, else None."""
        key, _, secret = (token or "").partition(".") if isinstance(token, str) else ("", "", "")
        if not re.fullmatch(r"[0-9a-f]{64}", key) or not secret or len(secret) > 128:
            return None
        try:
            return key, _digest(secret)
        except UnicodeEncodeError:
            return None

    def _live(self, doc: Optional[dict], kind: str, digest: str, status: str, now: float) -> bool:
        field, exp_field, _, _ = self.KINDS[kind]
        want = (doc or {}).get(field)
        return (isinstance(want, str) and hmac.compare_digest(want, digest) and doc.get("status") == status
                and isinstance(doc.get(exp_field), (int, float)) and now < doc[exp_field])

    def _spend(self, token: str, kind: str, status: str, new_status: str, stamp: str) -> Optional[str]:
        got = self._split(token)
        if got is None:
            return None
        key, digest = got
        now, ok = self.clock(), []
        field, exp_field, _, _ = self.KINDS[kind]

        def change(doc: Optional[dict]) -> Any:
            ok.clear()
            if not self._live(doc, kind, digest, status, now):
                return KEEP
            ok.append(doc["email"])
            out = {k: v for k, v in doc.items() if k not in (field, exp_field)}
            return dict(out, status=new_status, **{stamp: now})
        _cas(self.kv, PREFIX + key, change)
        return ok[0] if ok else None

    def confirm(self, token: str) -> bool:
        """True when `token` is a live confirm link: its entry is now confirmed and the link is spent."""
        return self._spend(token, "confirm", "pending", "confirmed", "confirmed") is not None

    # ---- inviting (plan row N2) -----------------------------------------------------------------------------

    def admit(self, email: str) -> str:
        """Invite a CONFIRMED entry: `invited` (mailed), `owed` (kept, its mail failed), or why not —
        `unknown`, `not confirmed`, `already joined`. An entry already invited gets a fresh link (the old one stops)."""
        key, now, minted, why = entry_key(email), self.clock(), {}, []

        def change(doc: Optional[dict]) -> Any:
            minted.clear()
            why.clear()
            status = (doc or {}).get("status")
            if doc is None or status not in ("confirmed", "invited"):
                why.append({None: "unknown", "joined": "already joined"}.get(status, "not confirmed"))
                return KEEP
            secret = secrets.token_urlsafe(24)
            minted["token"] = f"{key}.{secret}"
            return dict(doc, status="invited", invited=now, invite=_digest(secret), invite_exp=now + INVITE_SECONDS,
                        invite_mail="sending", invite_mails=[t for t in doc.get("invite_mails") or []
                                                             if isinstance(t, (int, float))][-20:] + [now])
        _cas(self.kv, PREFIX + key, change)
        if why:
            return why[0]
        got = self._send(key, (self.kv.get(PREFIX + key) or ({},))[0].get("email", email), minted["token"], "invite")
        return "invited" if got.mailed else "owed"

    def admit_next(self, n: int) -> list:
        """Invite the `n` longest-confirmed entries not yet invited: [(email, outcome)]."""
        waiting = sorted((e for e in self.entries() if e.get("status") == "confirmed"),
                         key=lambda e: (e.get("confirmed") or 0, e["key"]))
        return [(e["email"], self.admit(e["email"])) for e in waiting[:max(0, int(n))]]

    def invited(self, token: str) -> Optional[str]:
        """The address a live invite link was sent to, without spending it (the sign-up page shows it)."""
        got = self._split(token)
        if got is None:
            return None
        doc = (self.kv.get(PREFIX + got[0]) or (None,))[0]
        return doc["email"] if self._live(doc, "invite", got[1], "invited", self.clock()) else None

    def spend_invite(self, token: str) -> Optional[str]:
        """Spend a live invite once its account is made: the address, or None if it was not live."""
        return self._spend(token, "invite", "invited", "joined", "joined")

    # ---- the operator's side ---------------------------------------------------------------------------------

    def entries(self) -> list:
        """Every entry (needs a store that lists: `MemoryKV` / `GcsKV`)."""
        out = []
        for name in self.kv.keys(PREFIX):
            got = self.kv.get(PREFIX + name)
            if got is not None:
                out.append(dict(got[0], key=name))
        return out

    def resend_unsent(self) -> tuple:
        """Send a new link for every mail still owed — a pending entry's confirmation, an invited entry's invite —
        whose mail failed, or is still "sending" past `SENDING_GRACE` (never a mail another instance may be
        sending now). (sent, still owed)."""
        sent = owed = 0
        for e in self.entries():
            now, minted = self.clock(), {}

            def change(doc: Optional[dict]) -> Any:
                minted.clear()
                kind = {"pending": "confirm", "invited": "invite"}.get((doc or {}).get("status"))
                if kind is None:
                    return KEEP
                field, exp_field, outcome_field, life = self.KINDS[kind]
                stamps_field = "mails" if kind == "confirm" else "invite_mails"
                stamps = [t for t in doc.get(stamps_field) or [] if isinstance(t, (int, float))]
                stuck = doc.get(outcome_field) == "sending" and (not stamps or now - max(stamps) >= SENDING_GRACE)
                if doc.get(outcome_field) != "failed" and not stuck:
                    return KEEP
                secret = secrets.token_urlsafe(24)
                minted["token"], minted["kind"] = f"{e['key']}.{secret}", kind
                return dict(doc, **{field: _digest(secret), exp_field: now + life, outcome_field: "sending",
                                    stamps_field: ([t for t in stamps if now - t < DAY] + [now])[-4 * MAILS_PER_DAY:]})
            _cas(self.kv, PREFIX + e["key"], change)
            if "token" in minted:
                got = self._send(e["key"], e["email"], minted["token"], minted["kind"])
                sent, owed = sent + got.mailed, owed + got.owed
        return sent, owed


class IpWindow:
    """At most `limit` joins per address per `seconds`, in THIS instance (Turnstile is the gate across them)."""

    def __init__(self, *, limit: int = 10, seconds: float = 600.0, clock: Callable[[], float] = time.time,
                 cap: int = 10_000):
        self.limit, self.seconds, self.clock, self.cap = limit, seconds, clock, cap
        self._seen: dict = {}
        self._lock = threading.Lock()

    def full(self, ip: Optional[str]) -> bool:
        """True when `ip` has used up its window (nothing is recorded)."""
        if not ip:
            return False
        now = self.clock()
        with self._lock:
            return len([t for t in self._seen.get(ip, []) if now - t < self.seconds]) >= self.limit

    def allow(self, ip: Optional[str]) -> bool:
        if not ip:
            return True
        now = self.clock()
        with self._lock:
            if len(self._seen) > self.cap:
                self._seen = {k: v for k, v in self._seen.items() if v and now - v[-1] < self.seconds}
            times = [t for t in self._seen.get(ip, []) if now - t < self.seconds]
            if len(times) >= self.limit:
                self._seen[ip] = times
                return False
            self._seen[ip] = times + [now]
            return True


def main(argv: Optional[list] = None) -> int:  # pragma: no cover — the operator's command, run by hand
    """`python -m mnembyte.waitlist list|resend|admit [email…] [--next N] --bucket B --public-base
    https://mnembyte.net`; resend and admit mail through MNEMBYTE_FRONT_MAIL_SA (Gmail) or
    MNEMBYTE_FRONT_BREVO_API_KEY, as the drive does (`mailer_from_env`)."""
    from .front import urllib_fetch
    from .state import GcsKV
    p = argparse.ArgumentParser(prog="python -m mnembyte.waitlist")
    p.add_argument("action", choices=["list", "resend", "admit"])
    p.add_argument("emails", nargs="*", help="admit: the confirmed addresses to invite")
    p.add_argument("--next", type=int, default=0, help="admit: invite the N longest-confirmed instead")
    p.add_argument("--bucket", required=True)
    p.add_argument("--public-base", default="https://mnembyte.net")
    p.add_argument("--sender", default="hello@example.org")
    a = p.parse_args(argv)
    kv = GcsKV.for_bucket(a.bucket, prefix="")
    if a.action == "list":
        for e in Waitlist(kv, mailer=None, public_base=a.public_base).entries():
            print(json.dumps({k: e.get(k) for k in ("email", "status", "mail", "invite_mail", "created", "confirmed",
                                                    "invited", "joined")}))
        return 0
    try:
        mailer = mailer_from_env(os.environ, sender=a.sender, fetch=urllib_fetch)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    if a.action == "admit":
        w = Waitlist(kv, mailer=mailer, public_base=a.public_base)
        done = w.admit_next(a.next) if a.next else [(e, w.admit(e)) for e in a.emails]
        for email, outcome in done:
            print(f"{email}: {outcome}")
        return 0 if all(o == "invited" for _, o in done) else 1
    sent, owed = Waitlist(kv, mailer=mailer, public_base=a.public_base).resend_unsent()
    print(f"sent {sent}, still owed {owed}")
    return 0 if not owed else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
