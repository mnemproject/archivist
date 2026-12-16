"""Outbound mail as the concierge's own mailbox — the one act the keyless routine cannot do for itself.

A Claude Code cloud routine gets a Gmail connector that can read, label and draft, but not send (the send
tools are withheld from unattended sessions). So a reply the concierge must SEND — a folder proposal, a link,
a notice to the custodian — is handed to the hands, which send it as the tenant's mailbox through the Gmail
API with domain-wide delegation. The hands hold no key file for this either: the service account signs its
own delegation JWT through the IAM Credentials API (it needs Token Creator on itself), and the Workspace
admin authorises that service account's client id for `gmail.send` on the mailbox.

`build_message` is pure (the route's header-injection wall lives here and in the route); `GmailMailer` is the
live transport; `MemoryMailer` is the test double — it records what would have been sent, raw.

R6 (docs/residents-build-plan.md): a message may carry ONE Reply-To address, a short CC list, and attachments
(`[{filename, mime, bytes}]`, at most MAX_ATTACHMENT_BYTES in all, of the allowlisted types only — a PDF invoice, a
`.vtt`, plain text, CSV). Every header value is refused if it would carry a second line (CR, LF or any control
character): nothing the caller passes can add a header. Who may be CC'd or replied to is the CALLER's wall (the
hands' recipient gate); this module only keeps the message well formed.
"""
from __future__ import annotations

import base64
import re
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Optional, Protocol

GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"
_MESSAGE_ID = re.compile(r"^<[^<>\s]+@[^<>\s]+>$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
MAX_SUBJECT = 300
MAX_BODY = 100_000
MAX_CC = 10
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024              # all attachments of one message together
ATTACHMENT_TYPES = frozenset({"application/pdf", "text/vtt", "text/plain", "text/csv"})
RAW_JSON_LIMIT = 4 * 1024 * 1024                     # larger messages go up through Gmail's upload endpoint
_ADDRESS = re.compile(r"[^@\s<>,;\"'()\[\]\\:]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                      r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")
_FILENAME_KEEP = re.compile(r"[^A-Za-z0-9._ ()+-]")


class MailError(Exception):
    """The transport refused or failed — the caller answers 502, never a partial success. A plain MailError is
    UNKNOWN: a timeout or a 5xx may come after the message was accepted, so it may have gone."""


class MailRefused(MailError):
    """A DEFINITE refusal (Gmail answered 4xx): the message was not sent, and sending again is safe."""


class Mailer(Protocol):
    def send(self, raw: bytes, *, thread_id: Optional[str] = None) -> dict:
        """Send one RFC 5322 message; returns {"id", "thread_id"}."""


def _one_line(name: str, value: str, limit: int) -> str:
    value = str(value or "")
    if not value.strip():
        raise ValueError(f"{name} is required")
    if _CONTROL.search(value):
        raise ValueError(f"{name} must be one line of text (no control characters)")
    if len(value) > limit:
        raise ValueError(f"{name} is longer than {limit} characters")
    return value


def _address(name: str, value) -> str:
    """One plain address (no display name, no list, no second line), or ValueError."""
    if not isinstance(value, str):
        raise ValueError(f"{name} is one email address")
    if _CONTROL.search(value):
        raise ValueError(f"{name} must be one line of text (no control characters)")
    if len(value) > 254 or not _ADDRESS.fullmatch(value):
        raise ValueError(f"{name} is one plain email address")
    return value


def _filename(value) -> str:
    """The attachment's name made safe for a header parameter: a base name of plain characters. A name that would
    carry a second line is REFUSED (never silently rewritten); anything else odd becomes `_`."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("an attachment has a filename")
    if _CONTROL.search(value) or re.search("[\u0085\u2028\u2029]", value):
        raise ValueError("an attachment's filename must be one line of text (no control characters)")
    base = re.split(r"[\\/]", value)[-1]
    safe = _FILENAME_KEEP.sub("_", base).strip(" .")[:120].strip(" .")
    if not safe or set(safe) <= {"_"}:
        raise ValueError("an attachment's filename has no usable characters")
    return safe


def _attachments(items) -> list:
    if items is None:
        return []
    if not isinstance(items, (list, tuple)) or len(items) > MAX_ATTACHMENTS:
        raise ValueError(f"attachments is a list of at most {MAX_ATTACHMENTS} {{filename, mime, bytes}}")
    out, total = [], 0
    for a in items:
        if not isinstance(a, dict) or set(a) != {"filename", "mime", "bytes"}:
            raise ValueError("an attachment is {filename, mime, bytes}")
        mime = a["mime"]
        if not isinstance(mime, str) or mime not in ATTACHMENT_TYPES:
            raise ValueError(f"an attachment's type is one of {sorted(ATTACHMENT_TYPES)}")
        data = a["bytes"]
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("an attachment's bytes are bytes")
        total += len(data)
        if total > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"the attachments are larger than {MAX_ATTACHMENT_BYTES} bytes in all")
        out.append((_filename(a["filename"]), mime, bytes(data)))
    return out


def build_message(*, sender: str, to: str, subject: str, body: str, html: Optional[str] = None,
                  in_reply_to: Optional[str] = None, limit: int = MAX_BODY, reply_to: Optional[str] = None,
                  cc: Optional[list] = None, attachments: Optional[list] = None) -> bytes:
    """One plain-text message (with an optional HTML alternative) from `sender` to exactly one address.
    `in_reply_to` is the replied-to message's own `Message-ID` header value; it threads the reply. `limit` is
    MAX_BODY unless the caller has already held the run's own body to MAX_BODY and added the hands' footer.
    `reply_to` is ONE address; `cc` at most MAX_CC addresses (none repeated, none the `to`); `attachments`
    `[{filename, mime, bytes}]` within MAX_ATTACHMENT_BYTES, of ATTACHMENT_TYPES only. Any header value carrying a
    second line is refused (ValueError), never cleaned up."""
    sender = _address("sender", sender)
    to = _address("to", to)
    subject = _one_line("subject", subject, MAX_SUBJECT)
    if reply_to is not None:
        reply_to = _address("reply_to", reply_to)
    copies = []
    if cc is not None:
        if not isinstance(cc, (list, tuple)) or len(cc) > MAX_CC:
            raise ValueError(f"cc is a list of at most {MAX_CC} addresses")
        copies = [_address("cc", c) for c in cc]
        lowered = [c.lower() for c in copies]
        if len(set(lowered)) != len(lowered) or to.lower() in lowered:
            raise ValueError("cc names each address once, and never the To")
    files = _attachments(attachments)
    if not isinstance(body, str) or not body.strip():
        raise ValueError("body is required")
    if html is not None and not isinstance(html, str):
        raise ValueError("html is text")
    if len(body) > limit or (html is not None and len(html) > limit):
        raise ValueError(f"the body is longer than {limit} characters")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    if copies:
        msg["Cc"] = ", ".join(copies)
    if reply_to is not None:
        msg["Reply-To"] = reply_to
    msg["Subject"] = subject
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    if in_reply_to is not None:
        ref = _one_line("in_reply_to", in_reply_to, 998)
        if not _MESSAGE_ID.match(ref):
            raise ValueError("in_reply_to is a Message-ID header value, <local@domain>")
        msg["In-Reply-To"] = ref
        msg["References"] = ref
    msg.set_content(body)
    if html is not None:
        msg.add_alternative(html, subtype="html")
    for name, mime, data in files:
        maintype, subtype = mime.split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes()


class MemoryMailer:
    """`fail`: the transport fails (an UNKNOWN outcome, MailError); `refuse`: a definite refusal (MailRefused)."""

    def __init__(self, fail: bool = False, refuse: bool = False):
        self.sent: list = []
        self.fail, self.refuse = fail, refuse

    def send(self, raw: bytes, *, thread_id: Optional[str] = None) -> dict:
        if self.refuse:
            raise MailRefused("the transport refused the message")
        if self.fail:
            raise MailError("the transport is down")
        self.sent.append({"raw": raw, "thread_id": thread_id})
        n = len(self.sent)
        return {"id": f"m{n}", "thread_id": thread_id or f"t{n}"}


_CONNECT_PHASE = frozenset({"ConnectTimeout", "NewConnectionError", "NameResolutionError"})


def _before_send(e: BaseException) -> bool:
    """Whether a transport error happened BEFORE any byte of the request could reach Gmail: the connection was never
    made (a connect timeout, a refused connection, a name that does not resolve). Read from the exception's class
    names along its `reason` / `__cause__` / args chain, so the requests stack need not be importable here. Anything
    else — a read timeout, a reset after sending, a TLS error mid-stream — is UNKNOWN: the message may have gone."""
    seen, stack = set(), [e]
    while stack:
        x = stack.pop()
        if not isinstance(x, BaseException) or id(x) in seen:
            continue
        seen.add(id(x))
        if any(c.__name__ in _CONNECT_PHASE for c in type(x).__mro__):
            return True
        stack.extend([getattr(x, "reason", None), x.__cause__, *[a for a in x.args if isinstance(a, BaseException)]])
    return False


def single_shot(session, adapter_cls):
    """`session` with an adapter that never retries (`max_retries=0`) mounted on EVERY prefix it has, and on the two
    defaults — so no request it sends is ever repeated by the transport."""
    for prefix in sorted(set(getattr(session, "adapters", {}) or {}) | {"https://", "http://"}):
        session.mount(prefix, adapter_cls(max_retries=0))
    return session


class GmailMailer:
    """Gmail API `users.messages.send` as `sender`, by domain-wide delegation, signed keylessly.

    The send is split into phases so a failure says whether the message can have gone (the #872 gate):
      1. credentials — the delegation JWT is signed through the IAM Credentials API (signJwt) and exchanged for an
         access token, BEFORE the POST: any failure here is MailRefused (nothing was sent);
      2. connect — a failure to open the connection (connect timeout, refused, unresolvable) is MailRefused;
      3. after connecting — a read timeout, a reset, a 5xx: MailError, UNKNOWN (it may have gone).
    A 4xx answer is MailRefused. `credentials()` and `session(creds)` are the seams the tests replace."""

    def __init__(self, sender: str, service_account: str, *, credentials=None, session=None):
        self.sender, self.service_account = sender, service_account
        self._credentials = credentials or self._live_credentials
        self._session = session or self._live_session

    def _live_credentials(self):  # pragma: no cover — live transport
        import google.auth
        from google.auth import iam
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account

        source, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        signer = iam.Signer(Request(), source, self.service_account)
        creds = service_account.Credentials(signer, self.service_account, "https://oauth2.googleapis.com/token",
                                            scopes=[GMAIL_SEND], subject=self.sender)
        creds.refresh(Request())                         # signJwt + the token exchange, before anything is sent
        return creds

    def _live_session(self, creds):
        """The SEND session: `AuthorizedSession` with every adapter replaced by one that NEVER retries. The phase
        classifier above depends on it — a retrying adapter could re-POST after a read timeout (two messages), or
        turn a connect failure into a late read error (a definite refusal reported as unknown)."""
        from google.auth.transport.requests import AuthorizedSession
        from requests.adapters import HTTPAdapter
        return single_shot(AuthorizedSession(creds), HTTPAdapter)

    def send(self, raw: bytes, *, thread_id: Optional[str] = None) -> dict:
        try:
            creds = self._credentials()
            session = self._session(creds)
        except Exception as e:  # noqa: BLE001 — nothing has been sent yet: a definite refusal, safe to retry
            raise MailRefused(f"the mail credentials could not be prepared: {type(e).__name__}") from e
        if len(raw) <= RAW_JSON_LIMIT:
            url = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
            body = {"raw": base64.urlsafe_b64encode(raw).decode("ascii")}
            if thread_id:
                body["threadId"] = thread_id
            kw = {"json": body}
        else:                                            # a large message (attachments): the multipart upload
            import json as _json
            import secrets as _secrets
            boundary = "mnem" + _secrets.token_hex(16)
            meta = _json.dumps({"threadId": thread_id} if thread_id else {})
            data = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
                    f"--{boundary}\r\nContent-Type: message/rfc822\r\n\r\n").encode("ascii") + raw \
                + f"\r\n--{boundary}--\r\n".encode("ascii")
            url = "https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/send?uploadType=multipart"
            kw = {"data": data, "headers": {"Content-Type": f"multipart/related; boundary={boundary}"}}
        try:
            r = session.post(url, timeout=(10, 60), **kw)
        except Exception as e:  # noqa: BLE001 — classified: before the connection, or unknown
            if _before_send(e):
                raise MailRefused(f"the mail transport could not connect: {type(e).__name__}") from e
            raise MailError(f"the mail transport failed: {type(e).__name__}") from e
        if 400 <= r.status_code < 500:
            raise MailRefused(f"gmail answered {r.status_code}")
        if r.status_code != 200:
            raise MailError(f"gmail answered {r.status_code}")
        try:
            out = r.json()
        except ValueError:
            out = {}            # a 200 is a sent mail; an unreadable answer must not read as a failure (and a retry)
        return {"id": out.get("id"), "thread_id": out.get("threadId") or thread_id}
