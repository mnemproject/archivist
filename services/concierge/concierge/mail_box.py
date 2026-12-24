"""Working the tenant mailbox itself — read, search, label and draft — so a tenant's routine needs no Gmail connector.

The hourly routine used the claude.ai Gmail connector to find its unread threads, search for the hands' own question
threads, read them (RAW, to authenticate the sender), label them and leave drafts for the custodian. With
`CONCIERGE_MAIL_BOX=1` the hands do those acts as the mailbox, through the Gmail API by domain-wide delegation for
`gmail.modify`, signed keylessly exactly as `mail_archive.GmailReader` signs for `gmail.readonly` and
`mail.GmailMailer` for `gmail.send` (the Workspace admin authorises the service account's client id for the scope).
The routes (`app.py`, "the mailbox") are narrow: FIXED queries (the unread inbox, and a closed set of named searches —
the caller never writes a query), a thread's text part only (never HTML, never attachment bytes), labels under
`directory/` only (plus removing `UNREAD`), and drafts — never a send — to the same recipients `/mail/reply` allows.
gmail.modify COULD send, so `GmailBox` refuses every URL outside the few it needs (`_allowed`), `/send` above all.

Pure helpers here (`thread_rows`, `thread_view`, `plain_text`, `label_to_add`, `label_to_remove`) carry the routes'
shape; `GmailBox` is the live transport and `MemoryBox` the test double, holding messages in the API's own shape
(format=full). Reads raise `mail_archive.NotFound` / `ReadError`, as the reader does.
"""
from __future__ import annotations

import base64
import re
import time
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from datetime import datetime
from typing import Optional, Protocol

from . import mail_archive as ma

GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
INBOX_QUERY = "is:unread in:inbox"                 # FIXED: the caller never supplies a query
ALERTS_SENDER = "googlealerts-noreply" + "@" + "google.com"
# while the press_alerts chore is on, alerts are its own: they never take a place in the dispatcher's list
INBOX_NO_ALERTS_QUERY = f"{INBOX_QUERY} -from:{ALERTS_SENDER}"
ALERTS_QUERY = f"{INBOX_QUERY} from:{ALERTS_SENDER}"
PRESS_TAG = "[press]"                              # how the custodian sends a link for the press list: the subject starts so
# the named searches the run makes (run.md §8g, §8i, §9c; SKILL.md morning mode) — each a FIXED query; `since` is the
# one with a parameter, a validated date. The label kinds are not a search at all: the threads carrying that label,
# by its id (exact — no guess at Gmail's search spelling of a label); a label not made yet has no threads. A step's
# own conditions (a label it must NOT carry, a reply not yet applied) are the run's to check on the thread: a search
# only narrows.
SEARCHES = {
    "which-project": 'subject:"[concierge] which project?"',
    "confirm-create": 'subject:"[concierge] confirm: create" older_than:14d',
    "confirm-map": 'subject:"[concierge] confirm:" subject:map',
    "since": "after:{since}",
}
LABEL_SEARCHES = {"waiting": "directory/waiting", "awaiting-confirmation": "directory/awaiting-confirmation"}
SCAN = 1000                                        # thread ids listed to order a list oldest first
KEY_CACHE = 5000                                   # GmailBox: thread keys kept by (id, historyId)
READ_WORKERS = 8                                   # thread metadata read in parallel (a small bounded pool)
READ_BUDGET = 120.0                                # seconds for one listing's reads; past it, 503 "warming" (cached)
_CURSOR = re.compile(r"(\d{1,16}):([0-9a-fA-F]{6,32})")
PAGE_DEFAULT, PAGE_MAX = 20, 50
MAX_TEXT_BYTES = 200 * 1024                        # a message's text/plain part, as returned
MAX_AUTH_BYTES = 1024 * 1024                       # larger: listed, never authenticated (the run defers it)
MAX_LABEL = 225                                    # Gmail's own limit on a label name
MAX_LABELS_A_CALL = 10
LABEL_PREFIX = "directory/"
_LABEL = re.compile(r"directory(?:/[a-z0-9._~-]+)+")          # ASCII, lower case: never \w, never IGNORECASE
_CHARSET = re.compile(r"""charset\s*=\s*"?([A-Za-z0-9._:-]+)"?""", re.IGNORECASE)
# the charsets a text part is decoded with; anything else (idna, punycode, undefined, a codec with side effects) is
# read as utf-8 with replacement
_CHARSETS = re.compile(r"utf-?8|us-ascii|ascii|iso-8859-(?:[1-9]|1[0-6])|windows-125[0-8]|cp125[0-8]"
                       r"|utf-?16(?:-?[bl]e)?|utf-?32(?:-?[bl]e)?|gb2312|gbk|gb18030|big5|shift_jis|sjis"
                       r"|euc-(?:jp|kr|cn)|iso-2022-jp|koi8-[ru]")


class Conflict(ma.ReadError):
    """Gmail answered 409 (a label of that name exists already — Gmail compares names without case)."""


class Warming(Exception):
    """A listing could not read every thread's key within READ_BUDGET (a cold, large mailbox). What was read stays
    cached in the live box, so a retry soon after is faster; the route answers 503 "warming"."""


class Refused(RuntimeError):
    """`GmailBox` was asked for a URL outside the few it may call — a bug, never a mailbox state."""


class Box(Protocol):
    def thread_ids(self, query: Optional[str], cap: int, *, label_id: Optional[str] = None) -> tuple:
        """`([thread id, …] in Gmail's order — newest first —, truncated)` of the threads `query` matches, or (with
        `label_id` and no query) carrying that label; `truncated` when ids beyond `cap` exist."""
    def thread(self, thread_id: str, *, full: bool) -> dict:
        """The thread in the API's shape, `{id, messages: [...]}`; `full` → format=full, else metadata (Subject)."""
    def label_sets(self, kind: str, target: str) -> list:
        """The label ids of the message (`kind` "messages") or of each message of the thread ("threads")."""
    def labels(self) -> list: ...
    def create_label(self, name: str) -> dict: ...
    def modify(self, kind: str, target: str, add: list, remove: list) -> None: ...
    def create_draft(self, raw: bytes, thread_id: Optional[str]) -> dict:
        """`{id, message: {id, threadId}}`."""


# ---- the shapes the routes answer ----------------------------------------------------------------------------

def _internal(msg: dict) -> int:
    try:
        return int(msg.get("internalDate") or 0)
    except (TypeError, ValueError):
        return 0


def search_query(kind, since=None) -> tuple:
    """`(query, label name)` of a named search — exactly one of them set — or ValueError. `since` (YYYY-MM-DD)
    belongs to `kind=since` alone."""
    if not isinstance(kind, str) or kind not in set(SEARCHES) | set(LABEL_SEARCHES):
        raise ValueError(f"kind is one of {sorted(set(SEARCHES) | set(LABEL_SEARCHES))}")
    if kind != "since":
        if since is not None:
            raise ValueError("since belongs to kind=since")
        return (None, LABEL_SEARCHES[kind]) if kind in LABEL_SEARCHES else (SEARCHES[kind], None)
    try:
        if not isinstance(since, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
            raise ValueError
        day = datetime.strptime(since, "%Y-%m-%d")
    except ValueError:
        raise ValueError("since is a date, YYYY-MM-DD") from None
    return SEARCHES["since"].format(since=day.strftime("%Y/%m/%d")), None


def press_query(notify: str) -> str:
    """The custodian's own unread mails whose subject MAY start with `[press]`: Gmail's search drops the brackets, so
    the caller checks the subject itself. `notify` is the deploy's own setting."""
    return f"{INBOX_QUERY} from:{notify} subject:press"


def parse_cursor(value) -> Optional[tuple]:
    """`(internal_date_ms, thread_id)` of a cursor `<ms>:<thread id>` (the `next` of the page before), None for
    None, or ValueError."""
    if value is None:
        return None
    m = _CURSOR.fullmatch(value) if isinstance(value, str) else None
    if not m:
        raise ValueError("cursor is the next of the page before, <internal date ms>:<thread id>")
    return int(m.group(1)), m.group(2)


_NOT_KEYED = frozenset({"DRAFT", "SPAM", "TRASH"})


def thread_key_ms(msgs: list) -> int:
    """A thread's key date: its newest message that is not a draft (the run's own drafts are left in old threads),
    in spam or in trash — the messages Gmail orders a list by. A thread of nothing else keys on all of them."""
    real = [m for m in msgs if not _NOT_KEYED & set(m.get("labelIds") or [])]
    return max((_internal(m) for m in real or msgs), default=0)


def _read_keys(box: Box, tids: list, *, budget: float, workers: Optional[int] = None) -> dict:
    """`{thread id: (key ms, id, messages)}` for every thread that still exists, read by a small pool within
    `budget` seconds — or Warming. A thread Gmail no longer has (deleted since the listing) is left out; any other
    read error is raised. Reads still running when the budget ends finish in the background and fill the live box's
    cache; the ones not started are cancelled."""
    def one(tid: str):
        try:
            t = box.thread(tid, full=False)
        except ma.NotFound:
            return tid, None
        msgs = list(t.get("messages") or [])
        return tid, (thread_key_ms(msgs), str(t.get("id") or tid), msgs)

    out: dict = {}
    if not tids:
        return out
    pool = ThreadPoolExecutor(max_workers=max(1, min(workers or READ_WORKERS, len(tids))))
    try:
        futures = [pool.submit(one, t) for t in tids]
        done, pending = wait(futures, timeout=budget, return_when=FIRST_EXCEPTION)
        for f in done:
            tid, got = f.result()                        # a read error other than NotFound is the listing's
            if got is not None:
                out[tid] = got
        if pending:
            raise Warming(f"read {len(done)} of {len(tids)} threads in {budget:.0f} s")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return out


def thread_rows(box: Box, query: Optional[str], limit: int, cursor: Optional[tuple] = None, *,
                label_id: Optional[str] = None, budget: Optional[float] = None) -> dict:
    """One page of the threads `query` matches (or that carry `label_id`), OLDEST first: `{threads: [{thread_id,
    message_ids, last_internal_date, subject}], next, truncated}`.

    A KEYSET page: a thread's key is `(its newest real message's internal date, its id)` (`thread_key_ms`: never a
    draft, spam or trash); `cursor` is the key of the last thread already seen, and a page is the `limit` smallest
    keys above it, over EVERY listed thread — never Gmail's list order, which a draft or a label change can leave
    disagreeing with the key. So a thread that leaves the list between pages (the run marked it read) shifts nothing,
    and a thread that gets a new message moves to the new end — seen again, never skipping another. `next` is the last
    row's key (None when nothing is above it). Up to SCAN thread ids are listed for every page; `truncated` says more
    match (the very oldest beyond them are not listed). The keys are read by `_read_keys` (a pool of READ_WORKERS,
    within READ_BUDGET — else Warming).
    """
    ids, truncated = box.thread_ids(query, SCAN, label_id=label_id)
    seen = _read_keys(box, list(reversed(ids)), budget=READ_BUDGET if budget is None else budget)
    oldest = [t for t in reversed(ids) if t in seen]     # a thread deleted since the listing is simply gone

    def read(tid: str) -> tuple:
        return seen[tid]

    def key(tid: str) -> tuple:
        ms, real, _ = read(tid)
        return ms, real

    def above(tid: str) -> bool:
        return cursor is None or key(tid) > cursor

    # EXACT: every listed thread's key is read and the page is the `limit` smallest above the cursor — whatever
    # order Gmail lists them in. A live box keeps each thread's key by its historyId, so only a thread that changed
    # since the last listing is read again.
    rest = sorted((t for t in oldest if above(t)), key=key)
    page, more = rest[:limit], len(rest) > limit
    rows = []
    for tid in page:
        ms, real, msgs = read(tid)
        first = (msgs[0].get("payload") or {}).get("headers") if msgs else []
        rows.append({"thread_id": real, "message_ids": [str(m.get("id") or "") for m in msgs],
                     "last_internal_date": ma._iso_ms(ms), "subject": ma._header(first, "Subject")})
    nxt = f"{key(page[-1])[0]}:{key(page[-1])[1]}" if page and more else None
    return {"threads": rows, "next": nxt, "truncated": bool(truncated)}


def _text_part(part: dict) -> Optional[dict]:
    """The first text/plain part that is not an attachment, depth-first — never inside an attachment or a forwarded
    message (message/rfc822), whose text is not this message's."""
    mime = str(part.get("mimeType") or "").lower()
    if part.get("filename") or mime == "message/rfc822":
        return None
    if mime == "text/plain":
        return part
    for child in part.get("parts") or []:
        got = _text_part(child)
        if got is not None:
            return got
    return None


def _decode(raw: bytes, charset: str) -> str:
    name = (charset or "").strip().lower()
    if not _CHARSETS.fullmatch(name):
        name = "utf-8"
    try:
        return raw.decode(name, errors="replace")
    except (LookupError, UnicodeError, ValueError):
        return raw.decode("utf-8", errors="replace")


def plain_text(payload: dict) -> tuple:
    """`(text, truncated)` of a message's text/plain part — never its HTML, never an attachment — at most
    MAX_TEXT_BYTES of UTF-8. No text part is `("", False)`; a part Gmail did not carry inline is `("", True)`."""
    part = _text_part(payload or {})
    if part is None:
        return "", False
    data = (part.get("body") or {}).get("data")
    if not data:
        return "", bool((part.get("body") or {}).get("attachmentId"))
    # strict: base64 that is not base64 is an unreadable part (the lenient decoder would silently drop it)
    raw = base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)
    m = _CHARSET.search(ma._header(part.get("headers") or [], "Content-Type"))
    text = _decode(raw, m.group(1) if m else "utf-8")
    encoded = text.encode("utf-8")
    if len(encoded) <= MAX_TEXT_BYTES:
        return text, False
    return encoded[:MAX_TEXT_BYTES].decode("utf-8", errors="ignore"), True


def _message_view(msg: dict, internal_domain: str, names: dict) -> dict:
    p = ma.parse(msg)
    p["labels"] = [names.get(x, x) for x in p["labels"]]
    size = int(msg.get("sizeEstimate") or 0)
    view = {"gmail_id": p["gmail_id"], "rfc822_message_id": p["message_id"], "date": p["date"],
            "from": p["from"], "to": p["to"], "cc": p["cc"], "subject": p["subject"], "labels": p["labels"],
            "size": size, "text": None, "text_truncated": False,
            "attachments": [{"filename": a["filename"], "mime_type": a["mime"], "size": int(a["size"])}
                            for a in p["attachments"]],
            "authenticated": False, "auth_reason": None}
    if size > MAX_AUTH_BYTES:
        view["auth_reason"] = "too large to authenticate"
        return view
    view["text"], view["text_truncated"] = plain_text(msg.get("payload") or {})
    if {"SPAM", "TRASH"} & set(p["labels"]):
        view["auth_reason"] = "in spam or trash"
    elif p["from_count"] != 1:
        view["auth_reason"] = "no single sender"
    elif ma.authenticated(p["auth_headers"], p["from"], internal_domain=internal_domain):
        view["authenticated"] = True
    else:
        view["auth_reason"] = "not authenticated for its From domain"
    return view


def message_view(msg: dict, internal_domain: str, names: Optional[dict] = None) -> dict:
    """One message of a thread as the route answers it. `authenticated` is `mail_archive.authenticated` — the parser
    `/mail/archive` uses — over the message's own headers; a message over MAX_AUTH_BYTES is listed with no text and
    never authenticated (the run defers it). `labels` are NAMES (`names`: label id → name; a system label's id is
    its name, an id with no name is shown as it is). A message that cannot be read (a malformed part, an odd header) is
    listed as `unreadable` — never a failure of the whole thread, which a stranger could otherwise send to stop every
    later run."""
    try:
        return _message_view(msg, internal_domain, names or {})
    except Exception:  # noqa: BLE001 — one bad message is that message's verdict, never the thread's
        gid = msg.get("id") if isinstance(msg, dict) else None
        labels = msg.get("labelIds") if isinstance(msg, dict) else None
        return {"gmail_id": str(gid or ""), "rfc822_message_id": "", "date": "", "from": "", "to": [], "cc": [],
                "subject": "", "labels": [(names or {}).get(str(x), str(x)) for x in labels]
                if isinstance(labels, list) else [], "size": 0,
                "text": None, "text_truncated": False, "attachments": [], "authenticated": False,
                "auth_reason": "unreadable"}


def thread_view(thread: dict, internal_domain: str, names: Optional[dict] = None) -> dict:
    return {"thread_id": str(thread.get("id") or ""),
            "messages": [message_view(m, internal_domain, names) for m in thread.get("messages") or []]}


def label_to_add(name) -> str:
    """A label the hands may ADD: `directory/<segment>[/<segment>…]`, segments of ASCII lower-case letters, digits
    and `.`, `_`, `~`, `-` (never `.` or `..` alone), at most MAX_LABEL characters."""
    if not isinstance(name, str) or len(name) > MAX_LABEL or not _LABEL.fullmatch(name) \
            or any(seg in (".", "..") for seg in name.split("/")):
        raise ValueError(f"a label added is directory/<lower-case url-safe segments>, at most {MAX_LABEL} "
                         f"characters: {name!r}")
    return name


def label_to_remove(name) -> str:
    """A label the hands may REMOVE: `UNREAD` (marking it read) or a `directory/…` label."""
    if name == "UNREAD":
        return name
    try:
        return label_to_add(name)
    except ValueError:
        raise ValueError(f"a label removed is UNREAD or directory/…: {name!r}") from None


# ---- the transports ------------------------------------------------------------------------------------------

class MemoryBox:
    """A mailbox in the API's shape: `messages` {gmail id: format=full message (threadId, labelIds, internalDate,
    sizeEstimate)}; `queries` records every list query; `searches` {query: [thread id, newest first]} answers a
    named search; `drafts` every draft, raw. `fail` → every call is a ReadError (an outage)."""

    def __init__(self):
        self.messages: dict = {}
        self.label_list: list = [{"id": n, "name": n, "type": "system"}
                                 for n in ("INBOX", "UNREAD", "SPAM", "TRASH", "DRAFT", "SENT", "STARRED")]
        self.queries: list = []
        self.searches: dict = {}
        self.drafts: list = []
        self.created: list = []
        self.modified: list = []
        self.order: Optional[list] = None                # newest first; None → by key, as Gmail lists
        self.fail = False

    def _up(self) -> None:
        if self.fail:
            raise ma.ReadError("the mailbox is down")

    def _threads(self) -> dict:
        out: dict = {}
        for m in self.messages.values():
            out.setdefault(m["threadId"], []).append(m)
        return {t: sorted(ms, key=_internal) for t, ms in out.items()}

    def thread_ids(self, query: Optional[str], cap: int, *, label_id: Optional[str] = None) -> tuple:
        self._up()
        self.queries.append(query if label_id is None else f"labelIds={label_id}")
        if label_id is not None:
            hits = [(thread_key_ms(ms), t) for t, ms in self._threads().items()
                    if any(label_id in (m.get("labelIds") or []) for m in ms)]
            ids = [t for _, t in sorted(hits, reverse=True)]
        elif query in self.searches:
            ids = list(self.searches[query])
        elif query and query.startswith(INBOX_QUERY):
            # Gmail's own rule: a thread matches when ONE of its messages meets every term
            terms = query[len(INBOX_QUERY):].split()

            def meets(m: dict) -> bool:
                # the headers alone: a search never fails on a mail's body
                about = ma.parse({**m, "payload": {"headers": (m.get("payload") or {}).get("headers") or []}})
                facts = {"from": about["from"].lower(), "subject": about["subject"].lower()}
                return {"UNREAD", "INBOX"} <= set(m.get("labelIds") or []) and all(
                    (t.split(":", 1)[1].lower() in facts[t.lstrip("-").split(":", 1)[0]]) != t.startswith("-")
                    for t in terms)
            hits = [(thread_key_ms(ms), t) for t, ms in self._threads().items() if any(meets(m) for m in ms)]
            ids = [t for _, t in sorted(hits, reverse=True)]
        else:
            ids = []
        if self.order is not None:                       # Gmail's list order, when a test says it differs
            ids = [t for t in self.order if t in set(ids)]
        return ids[:cap], len(ids) > cap

    def thread(self, thread_id: str, *, full: bool) -> dict:
        self._up()
        ms = self._threads().get(thread_id)
        if not ms:
            raise ma.NotFound("no such thread")
        return {"id": thread_id, "messages": ms}

    def label_sets(self, kind: str, target: str) -> list:
        self._up()
        hit = ([self.messages[target]] if target in self.messages else []) if kind == "messages" \
            else (self._threads().get(target) or [])
        if not hit:
            raise ma.NotFound("no such message or thread")
        return [set(m.get("labelIds") or []) for m in hit]

    def labels(self) -> list:
        self._up()
        return [dict(x) for x in self.label_list]

    def create_label(self, name: str) -> dict:
        self._up()
        if any(x["name"].casefold() == name.casefold() for x in self.label_list):
            raise Conflict("a label of that name exists")
        row = {"id": f"Label_{len(self.label_list)}", "name": name, "type": "user"}
        self.label_list.append(row)
        self.created.append(name)
        return dict(row)

    def modify(self, kind: str, target: str, add: list, remove: list) -> None:
        self._up()
        known = {x["id"] for x in self.label_list}
        if not set(add) | set(remove) <= known:
            raise ma.ReadError("gmail answered 400 (an unknown label id)")
        hit = ([self.messages[target]] if target in self.messages else []) if kind == "messages" \
            else (self._threads().get(target) or [])
        if not hit:
            raise ma.NotFound("no such message or thread")
        self.modified.append((kind, target, list(add), list(remove)))
        for m in hit:
            have = [x for x in m.get("labelIds") or [] if x not in remove]
            m["labelIds"] = have + [x for x in add if x not in have]

    def create_draft(self, raw: bytes, thread_id: Optional[str]) -> dict:
        self._up()
        if thread_id is not None and thread_id not in self._threads():
            raise ma.NotFound("no such thread")
        self.drafts.append({"raw": raw, "thread_id": thread_id})
        n = len(self.drafts)
        return {"id": f"r-{n}", "message": {"id": f"d{n}", "threadId": thread_id or f"t{n}"}}


_ID = r"[A-Za-z0-9_-]{1,128}"
_GET_OK = re.compile(rf"/labels|/threads|/threads/{_ID}|/messages/{_ID}")
_POST_OK = re.compile(rf"/labels|/drafts|/(?:messages|threads)/{_ID}/modify")


class GmailBox(ma.GmailReader):
    """Gmail API as `mailbox` with `gmail.modify`, by domain-wide delegation, signed keylessly — the reader's own
    session (`GmailReader._new_session`) with this scope. gmail.modify can SEND, so every URL is checked against the
    few this box calls (`_allowed`): never a `/send`, never `/drafts/send`, never a delete."""

    SCOPE = GMAIL_MODIFY
    API = "https://gmail.googleapis.com/gmail/v1/users/me"

    def __init__(self, mailbox: str, service_account: str):
        import threading
        super().__init__(mailbox, service_account)
        # thread id → historyId (from the latest listing) and thread id → (historyId, metadata): bounded together,
        # one lock — the metadata reads run in parallel (`_read_keys`)
        self._versions: dict = {}
        self._metas: dict = {}
        self._meta_lock = threading.Lock()

    def _remember(self, rows: list) -> None:
        with self._meta_lock:
            for t in rows:
                tid = str(t["id"])
                self._versions.pop(tid, None)            # re-inserted: the newest listing is the last to go
                self._versions[tid] = str(t.get("historyId") or "")
            while len(self._versions) > KEY_CACHE:
                gone = next(iter(self._versions))
                self._versions.pop(gone)
                self._metas.pop(gone, None)

    def _allowed(self, method: str, url: str) -> None:
        if not url.startswith(self.API + "/") or "/send" in url:
            raise Refused(f"the mailbox box never calls {method} {url}")
        path = url[len(self.API):].split("?", 1)[0]
        if not (_GET_OK if method == "GET" else _POST_OK).fullmatch(path):
            raise Refused(f"the mailbox box never calls {method} {path}")

    def _get(self, url: str) -> dict:
        self._allowed("GET", url)
        return super()._get(url)

    def _post(self, url: str, body: dict) -> dict:
        self._allowed("POST", url)
        try:
            r = self._session().post(url, json=body, timeout=60)
        except Exception as e:
            raise ma.ReadError(f"the mail transport failed: {type(e).__name__}") from e
        if r.status_code == 404:
            raise ma.NotFound("gmail has no such message or thread")
        if r.status_code == 409:
            raise Conflict("gmail answered 409")
        if not 200 <= r.status_code < 300:
            raise ma.ReadError(f"gmail answered {r.status_code}")
        try:
            return r.json() if r.content else {}
        except ValueError:
            return {}

    def thread_ids(self, query: Optional[str], cap: int, *, label_id: Optional[str] = None) -> tuple:
        from urllib.parse import urlencode
        ids, token = [], None
        while True:
            params = {"q": query, "maxResults": 500} if label_id is None else {"labelIds": label_id, "maxResults": 500}
            if token:
                params["pageToken"] = token
            got = self._get(f"{self.API}/threads?{urlencode(params)}")
            rows = [t for t in got.get("threads") or [] if t.get("id")]
            ids += [str(t["id"]) for t in rows]
            self._remember(rows)
            token = got.get("nextPageToken")
            if not token or len(ids) >= cap:
                break
        return ids[:cap], bool(token) or len(ids) > cap

    def thread(self, thread_id: str, *, full: bool) -> dict:
        if full:
            return self._get(f"{self.API}/threads/{thread_id}?format=full")
        with self._meta_lock:
            version = self._versions.get(thread_id)
            hit = self._metas.get(thread_id)
        if version and hit is not None and hit[0] == version:
            return hit[1]                              # unchanged since it was read: its key and subject stand
        got = self._get(f"{self.API}/threads/{thread_id}?format=metadata&metadataHeaders=Subject")
        with self._meta_lock:
            if version and self._versions.get(thread_id) == version:   # still listed (never re-adds a trimmed id)
                self._metas[thread_id] = (version, got)
        return got

    def label_sets(self, kind: str, target: str) -> list:
        got = self._get(f"{self.API}/{kind}/{target}?format=minimal")
        msgs = (got.get("messages") or []) if kind == "threads" else [got]
        return [set(m.get("labelIds") or []) for m in msgs]

    def labels(self) -> list:
        return list(self._get(f"{self.API}/labels").get("labels") or [])

    def create_label(self, name: str) -> dict:
        return self._post(f"{self.API}/labels", {"name": name, "labelListVisibility": "labelShow",
                                                 "messageListVisibility": "show"})

    def modify(self, kind: str, target: str, add: list, remove: list) -> None:
        self._post(f"{self.API}/{kind}/{target}/modify", {"addLabelIds": list(add), "removeLabelIds": list(remove)})

    def create_draft(self, raw: bytes, thread_id: Optional[str]) -> dict:
        message = {"raw": base64.urlsafe_b64encode(raw).decode("ascii")}
        if thread_id:
            message["threadId"] = thread_id
        return self._post(f"{self.API}/drafts", {"message": message})
