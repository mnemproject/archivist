"""How the portal sends mail. Every email goes through the CONCIERGE's mail path (plan §1, R6): one sender per
tenant (`projects@tenant.example` for Acme), logged in its status ledger. R1 defines the seam; R12a adds the hands
route. Locally nothing is mailed: there is no email sign-in in local mode."""
from __future__ import annotations

import logging
from typing import Protocol

_log = logging.getLogger(__name__)


class Mailer(Protocol):
    def send(self, to: str, subject: str, body: str) -> None: ...


class RecordingMailer:
    """Tests: keeps what would have been sent."""

    def __init__(self) -> None:
        self.sent: list = []

    def send(self, to: str, subject: str, body: str) -> None:
        self.sent.append({"to": to, "subject": subject, "body": body})


class RefusingMailer:
    """A deployment with no mail path configured: sign-in codes cannot be delivered, and saying so in the log is
    better than pretending (the person sees the usual 'a code is on its way' and gets nothing — the same as an
    outage, never a disclosure)."""

    def send(self, to: str, subject: str, body: str) -> None:
        raise RuntimeError("no mail path is configured for this residents deployment")


class HandsMailer:
    """Online mode (R12a): a sign-in code goes through the CONCIERGE's mail path — `POST /residents/mail/signin-code`
    on the hands, with the portal's OWN bearer (the same one `HandsDirectory` uses; never the hands' general one).

    THE PORTAL SENDS THE CODE, NOT A MAIL: `{email, code}`. The hands word the subject and body from their own
    template and the tenant name, so the portal's bearer — the most exposed secret of the estate — mails a six-digit
    code in the hands' words or nothing (`send_code`; `Login` calls it when the mailer has it). `send` with free text
    is refused. The hands re-check that the address is an ACTIVE resident's confirmed email, hold it to sign-in's own
    caps, record it in their status ledger, and answer 202 the same way whoever the address is — so a 202 means
    "accepted", never "sent".

    Anything other than a 202 (a refused bearer, a 4xx, a 5xx, a 3xx — redirects are never followed, so the bearer
    never reaches another host — a timeout, no answer) RAISES, like a mail outage: `Login` then refunds the person's
    per-email budget and logs it. The body of a refusal is never echoed (it could carry the address into a log line).

    `post(url, headers, body_bytes) -> status` is the transport seam (tests pass a fake hands); the default is the
    standard library's urllib with redirects refused (`_http`)."""

    PATH = "/residents/mail/signin-code"

    def __init__(self, hands_url: str, token: str, *, post=None, timeout: float = 10.0) -> None:
        if not hands_url.startswith(("https://", "http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
            raise ValueError("the hands are reached over https (or on this machine)")
        if not token or len(token) < 32:
            raise ValueError("the residents bearer must be at least 32 characters")
        self.hands_url, self._token, self._timeout = hands_url.rstrip("/"), token, timeout
        self._post = post or self._urllib_post

    def _urllib_post(self, url: str, headers: dict, body: bytes) -> int:
        import urllib.error
        import urllib.request

        from ._http import opener
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with opener().open(req, timeout=self._timeout) as resp:     # noqa: S310 — url checked above
                resp.read(4096)
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code

    def send(self, to: str, subject: str, body: str) -> None:
        raise RuntimeError("the hands word sign-in mail themselves: HandsMailer sends a code (send_code), never text")

    def send_code(self, to: str, code: str) -> None:
        import json
        payload = json.dumps({"email": to, "code": code}).encode("utf-8")
        headers = {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
                   "Accept": "application/json"}
        try:
            status = self._post(f"{self.hands_url}{self.PATH}", headers, payload)
        except Exception as e:  # noqa: BLE001 — no answer is an outage, said without the address
            raise RuntimeError(f"the hands did not answer the sign-in mail ({type(e).__name__})") from None
        if status != 202:
            raise RuntimeError(f"the hands did not accept the sign-in mail (HTTP {status})")
