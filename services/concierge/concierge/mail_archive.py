"""Reading a message the concierge was cc'd on — the attachments a cloud routine's Gmail connector cannot fetch.

The routine's connector can read a mail's text but not its attachment bytes. So archiving a project's mail
(`docs/project-concierge-build-plan.md` P6.1) is the hands': they read the message from the tenant's mailbox
through the Gmail API with domain-wide delegation for `gmail.readonly` — signed keylessly, exactly as
`mail.GmailMailer` signs for `gmail.send` (the Workspace admin authorises the service account's client id for
both scopes) — and file the attachments into the project's folder.

`parse` is pure: a Gmail API message (format=full) → headers, participants and attachment descriptors.
`GmailReader` is the live transport; `MemoryReader` is the test double, holding messages in the API's shape.
"""
from __future__ import annotations

import base64
import re
import time
from datetime import timezone
from email.utils import getaddresses, parsedate_to_datetime
from typing import Optional, Protocol

GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"


class ReadError(Exception):
    """The message could not be read (the transport failed, or Gmail refused)."""


class NotFound(ReadError):
    """Gmail has no such message or attachment."""


class Reader(Protocol):
    def message(self, message_id: str) -> dict: ...
    def attachment(self, message_id: str, attachment_id: str) -> bytes: ...


def _header(headers: list, name: str) -> str:
    for h in headers or []:
        if str(h.get("name", "")).lower() == name.lower():
            return str(h.get("value") or "")
    return ""


def _addresses(value: str) -> list:
    out = []
    for _name, addr in getaddresses([value or ""]):
        addr = addr.strip()
        if addr and "@" in addr:
            out.append(addr)
    return out


def _walk(part: dict, out: list) -> None:
    """Every part with a filename is an attachment (inline images included) — depth-first, in order."""
    name = part.get("filename") or ""
    body = part.get("body") or {}
    if name:
        out.append({"filename": name, "mime": part.get("mimeType") or "application/octet-stream",
                    "size": int(body.get("size") or 0), "attachment_id": body.get("attachmentId"),
                    "data": body.get("data")})
    for child in part.get("parts") or []:
        _walk(child, out)


def _segments(value: str) -> list:
    """An Authentication-Results value split on `;` into result segments with comments removed — a QUOTED string
    is one unit for both (a `;`, `(` or `)` inside `"…"` neither splits nor opens/closes a comment; the #819 gate:
    an attacker-chosen envelope sender may be a quoted local part holding any of them)."""
    segs, cur, depth, quoted, esc = [], [], 0, False, False
    for ch in value:
        if quoted:
            if depth == 0:
                cur.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                quoted = False
            continue
        if ch == '"':
            quoted = True
            if depth == 0:
                cur.append(ch)
        elif ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        elif depth:
            continue
        elif ch == ";":
            segs.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    segs.append("".join(cur).strip())
    return segs


_PROP = re.compile(r'([A-Za-z0-9_.-]+)=("(?:[^"\\]|\\.)*"|[^\s"]+)')


def _results(value: str) -> tuple:
    """`(authserv_id, [(method, result, {ptype.property: value})])` of one Authentication-Results value; a
    property's quoted value is one value (never a source of further results)."""
    parts = _segments(value)
    authserv = parts[0].split()[0].lower() if parts and parts[0].split() else ""
    out = []
    for resinfo in parts[1:]:
        pairs = _PROP.findall(resinfo)
        if not pairs or not resinfo.lstrip().startswith(pairs[0][0] + "="):
            continue
        method, result = pairs[0][0].lower(), pairs[0][1].strip('"').lower()
        props = {k.lower(): v.strip('"').lower() for k, v in pairs[1:]}
        out.append((method, result, props))
    return authserv, out


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].strip().lower().rstrip(".") if "@" in (addr or "") else ""


def _aligned(d: str, from_domain: str) -> bool:
    """The signing domain IS the From domain or a subdomain of it — never a parent (a parent may be a public
    suffix: `header.d=org` is nobody's signature for example.org). DMARC's relaxed alignment is Google's
    `dmarc=pass header.from=…`, which is read separately."""
    return bool(d) and (d == from_domain or d.endswith("." + from_domain))


def authenticated(headers: list, from_addr: str, *, internal_domain: str = "") -> bool:
    """Google vouches for the From domain (the #819 gate, parsed — never a substring):
      * the FIRST `Authentication-Results` header must be Google's (`mx.google.com`); a lower one, or one claiming
        another authserv-id, never counts — and scanning stops at the first;
      * in it, `dmarc=pass` with `header.from` = the From domain, or `dkim=pass` with a `header.d` / `header.i`
        domain aligned with the From domain (a signature by the attacker's own domain is not the sender's);
      * comments are removed before reading, so text inside `( … )` proves nothing.
    Mail inside the tenant's own Workspace domain may carry no Google stamp at all: with `internal_domain` set, a
    From in that domain with NO Authentication-Results header is accepted (an outside forgery of that domain
    always arrives stamped by mx.google.com, and is judged by the stamp)."""
    fd = _domain(from_addr)
    if not fd:
        return False
    first = next((h for h in headers or [] if str(h.get("name", "")).lower() == "authentication-results"), None)
    if first is None:
        return bool(internal_domain) and fd == internal_domain.lower()
    authserv, results = _results(str(first.get("value") or ""))
    if authserv != "mx.google.com":
        return False
    for method, result, props in results:
        if result != "pass":
            continue
        if method == "dmarc" and props.get("header.from", "") == fd:
            return True
        if method == "dkim":
            d = props.get("header.d") or _domain(props.get("header.i", ""))
            if _aligned(d, fd):
                return True
    return False


def _iso_ms(ms) -> str:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ms or 0) / 1000))
    except (TypeError, ValueError, OverflowError):
        return "1970-01-01T00:00:00Z"


def parse(msg: dict) -> dict:
    """`{gmail_id, thread_id, from, to[], cc[], date, received, subject, message_id, labels[], authenticated,
    attachments[]}` from a Gmail API message. `received` is Gmail's own internalDate (trusted: what a filing is
    sharded by); `date` is the sender's Date header (kept in the record, never trusted for placement)."""
    payload = msg.get("payload") or {}
    headers = payload.get("headers") or []
    raw_date = _header(headers, "Date")
    try:
        when = parsedate_to_datetime(raw_date)
        if when.tzinfo is None:
            raise ValueError
        iso = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, IndexError, OverflowError):
        iso = _iso_ms(msg.get("internalDate"))
    senders = _addresses(_header(headers, "From"))
    attachments: list = []
    _walk(payload, attachments)
    return {"gmail_id": str(msg.get("id") or ""), "thread_id": str(msg.get("threadId") or ""),
            "from": senders[0] if len(senders) == 1 else "", "from_count": len(senders),
            "to": _addresses(_header(headers, "To")), "cc": _addresses(_header(headers, "Cc")), "date": iso,
            "received": _iso_ms(msg.get("internalDate")), "subject": _header(headers, "Subject"),
            "message_id": _header(headers, "Message-ID"), "labels": [str(x) for x in msg.get("labelIds") or []],
            "auth_headers": [h for h in headers if str(h.get("name", "")).lower() == "authentication-results"],
            "attachments": attachments}


def attachment_bytes(reader: Reader, gmail_id: str, att: dict) -> bytes:
    """An attachment's bytes: inline `data` when Gmail carried it in the message, else a fetch by id."""
    data = att.get("data")
    if data:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    if not att.get("attachment_id"):
        if not att.get("size"):
            return b""                     # an empty attachment is empty, not an error (the #819 gate)
        raise ReadError(f"attachment {att.get('filename')!r} has neither data nor an id")
    return reader.attachment(gmail_id, att["attachment_id"])


class MemoryReader:
    """Messages in the Gmail API's shape (format=full), attachments by id."""

    def __init__(self):
        self.messages: dict = {}
        self.attachments: dict = {}
        self.fetches: list = []

    def message(self, message_id: str) -> dict:
        if message_id not in self.messages:
            raise NotFound("no such message")
        return self.messages[message_id]

    def attachment(self, message_id: str, attachment_id: str) -> bytes:
        self.fetches.append((message_id, attachment_id))
        try:
            return self.attachments[(message_id, attachment_id)]
        except KeyError:
            raise NotFound("no such attachment")


class GmailReader:  # pragma: no cover — live transport
    """Gmail API reads as `mailbox`, by domain-wide delegation, signed keylessly (see the module docstring).
    `SCOPE` is the one scope the delegation asks for (`mail_box.GmailBox` asks for gmail.modify the same way)."""

    SCOPE = GMAIL_READONLY

    def __init__(self, mailbox: str, service_account: str):
        import threading
        self.mailbox, self.service_account = mailbox, service_account
        self._lock, self._cached = threading.Lock(), None

    def _session(self):
        """One authorised session, kept: its credentials refresh themselves (no IAM signing per attachment)."""
        with self._lock:
            if self._cached is None:
                self._cached = self._new_session()
            return self._cached

    def _new_session(self):
        import google.auth
        from google.auth import iam
        from google.auth.transport.requests import AuthorizedSession, Request
        from google.oauth2 import service_account

        source, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        signer = iam.Signer(Request(), source, self.service_account)
        creds = service_account.Credentials(signer, self.service_account, "https://oauth2.googleapis.com/token",
                                            scopes=[self.SCOPE], subject=self.mailbox)
        return AuthorizedSession(creds)

    def _get(self, url: str) -> dict:
        try:
            r = self._session().get(url, timeout=120)
        except Exception as e:
            raise ReadError(f"the mail transport failed: {type(e).__name__}") from e
        if r.status_code == 404:
            raise NotFound("gmail has no such message or attachment")
        if r.status_code != 200:
            raise ReadError(f"gmail answered {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise ReadError("gmail answered with something that is not JSON") from e

    def message(self, message_id: str) -> dict:
        return self._get(f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}?format=full")

    def attachment(self, message_id: str, attachment_id: str) -> bytes:
        got = self._get(f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}"
                        f"/attachments/{attachment_id}")
        data = got.get("data") or ""
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


_QUOTE_START = re.compile(r"^\s*(on\s.+wrote:|-{2,}\s*(original|forwarded) message|from:\s)", re.IGNORECASE)
_WRAPPED_ON = re.compile(r"^\s*on\s.+<\s*$", re.IGNORECASE)
_WRAPPED_WROTE = re.compile(r"^\s*[^\s<>@]+@[^\s<>@]+>\s+wrote:\s*$", re.IGNORECASE)
_FILE_CMD = re.compile(r"^\s*file\s+([a-z0-9][a-z0-9/-]{0,600})\s*$", re.IGNORECASE)


def own_lines(text: str) -> list:
    """The non-empty lines the sender wrote THEMSELVES: above the first quotation ("On … wrote:", "--- Original
    message", "From:"), never a `>` line. The subject is never part of it — a reply's subject is the question's."""
    kept = []
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        if _QUOTE_START.match(line):
            break
        if _WRAPPED_ON.match(line) and i + 1 < len(lines) and _WRAPPED_WROTE.match(lines[i + 1]):
            break                                         # "On … Name <" / "addr> wrote:" — Gmail wraps it
        if line.lstrip().startswith(">"):
            continue
        if line.strip():
            kept.append(line.strip())
    return kept


_BATCH_CMD = re.compile(r"^\s*(\d{1,2})\s+file\s+([a-z0-9][a-z0-9/-]{0,600})\s*$", re.IGNORECASE)


def batch_command(line: str):
    """`(n, project id)` of one `<n> file <project-id>` line of a batched which-project answer, or None."""
    m = _BATCH_CMD.match(line or "")
    return (int(m.group(1)), m.group(2).lower()) if m else None


def filing_command(text: str) -> str:
    """The project id of an explicit `file <project-id>` command — the FIRST line of the sender's own words, and
    nothing else on it — or "". An answer in prose ("no", "not that one", "neither") is never a command (the #819
    gate: free text is not interpreted)."""
    lines = own_lines(text)
    m = _FILE_CMD.match(lines[0]) if lines else None
    return m.group(1).lower() if m else ""
