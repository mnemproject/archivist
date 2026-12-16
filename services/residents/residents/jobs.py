"""The resident's jobs, through the concierge's hands (docs/residents-build-plan.md R5b: the portal's job pages).

The portal never opens a book. Everything about a job — the list, the record, its subtitle files, a hand-in, a
submission, a review, a move — is asked of the hands' residents routes with the portal's OWN bearer (never the
hands' general one), naming the signed-in resident (`ctx.resident_id`, never a value from the browser). The hands
decide membership and roles from the job RECORD on every call (`rj.is_member`); the portal re-checks what it is
given (`roles`), so a hands answer about someone else's job is never shown.

Failures are told apart the way `directory.HandsDirectory` tells them apart:
- the hands' own refusals (400/403/404/409/413/422, a JSON body with a `detail`) are `JobRefused` — the portal
  passes the status and the hands' one-line reason on;
- anything else (no answer, a 401 after a rotated bearer, a 5xx, a 3xx — never followed, `_http` — or a malformed
  answer) is `JobsUnavailable`: the portal answers 503 for that one request and keeps every session.

`request(method, url, headers, body: bytes|None) -> (status, body bytes)` is the transport seam (tests pass a fake
hands); the default is the standard library's urllib."""
from __future__ import annotations

import base64
import io
import json
import re
from typing import Any, Optional
from urllib.parse import quote, urlencode

#: what the hands take as a hand-in (`content.residents_copy`: HANDIN_FILE_BYTES; a test holds the two together)
FILE_MAX = 2 * 1024 * 1024
#: what the portal reads back of a subtitle file before giving up on it
READ_MAX = FILE_MAX
#: the hands' refusals that are answers about THIS request, passed on as they are
REFUSALS = frozenset({400, 403, 404, 409, 413, 415, 422, 429})
#: a job's thread (R5d; `content.residents_thread` holds the hands' side, and a test holds the two together)
TEXT_CHARS = 4000
MAX_PICTURES = 10
PICTURE_MAX = 15 * 1024 * 1024
#: one reply's pictures together: the portal → hands leg carries them in base64 inside one Cloud Run request (32 MiB)
REPLY_PICTURES_MAX = 22 * 1024 * 1024
#: what the portal reads back of a kept picture (the hands re-encode to at most this)
PICTURE_READ_MAX = 8 * 1024 * 1024
#: posting a reply waits this long for the hands (they decode and re-encode up to ten photos)
POST_TIMEOUT = 120.0
#: the video's answer, read from the hands and passed on, a piece at a time
STREAM_PIECE = 256 * 1024
#: the video types the portal names on a job's video; any other answer is sent as application/octet-stream
VIDEO_TYPES = frozenset({"video/mp4", "video/webm", "video/quicktime", "video/ogg", "video/x-matroska"})
#: a picture is base64-encoded into the hands' JSON this many bytes at a time (a multiple of 3: no padding inside)
B64_PIECE = 3 * 1024 * 1024
_CID = re.compile(r"b[a-z2-7]{20,200}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_RANGE = re.compile(r"bytes=[0-9]{0,19}-[0-9]{0,19}")
#: what a kept picture's bytes announce → its type (the hands keep JPEG or WebP, nothing else)

_JOB_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_RESERVED = re.compile(r"(?:submission|review-.*)\.yobj", re.IGNORECASE | re.DOTALL)


class JobsUnavailable(Exception):
    """The hands could not answer NOW. Not a refusal: the portal answers 503 and nobody is signed out."""


class JobRefused(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def job_id_ok(v: Any) -> bool:
    return isinstance(v, str) and bool(_JOB_ID.fullmatch(v))


def file_name_ok(v: Any) -> bool:
    """A plain file name (R4's `rj._file_name` rule: any script, at most 255 characters, not `.`/`..`): no path
    separator, no `..`, no NUL or other control character, UTF-8 text. Always percent-encoded into a URL."""
    if not isinstance(v, str) or not v or len(v) > 255 or v.strip() != v:
        return False
    if "/" in v or "\\" in v or ".." in v or re.search(r"[\x00-\x1f\x7f]", v):
        return False
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def handin_name_ok(v: Any, subject_names=None) -> bool:
    """The portal's first look at a hand-in's name (the hands' wall, `rc.check_handin_name`, decides): a plain
    `.vtt` file name — never a path or a round's own record — and, given `subject_names`, exactly one of them."""
    return (file_name_ok(v) and v.endswith(".vtt") and len(v) > 4 and not _RESERVED.fullmatch(v)
            and (subject_names is None or v in subject_names))


def subtitle_names(job: dict) -> frozenset:
    """The job's subject subtitle files, by their exact names: the only names a hand-in may take."""
    return frozenset(f.get("name") for f in (job.get("subject") or {}).get("files") or []
                     if f.get("role") == "subtitle" and isinstance(f.get("name"), str))


def roles(job: dict, who: str) -> frozenset:
    """The parts `who` plays on `job`, from the record (`content.residents_jobs.roles_of`)."""
    out = set()
    if who and who == job.get("assigned_by"):
        out.add("assigner")
    if who and who in (job.get("assigned_to") or ()):
        out.add("assignee")
    if who and who in (job.get("reviewers") or ()):
        out.add("reviewer")
    return frozenset(out)


def waiting_on(job: dict, who: str, rights: frozenset = frozenset()) -> str:
    """What `job` waits on `who` for, or "" — the inbox puts these first (plan §3)."""
    r, status = roles(job, who), job.get("status")
    if "assignee" in r and status in ("assigned", "in_progress", "changes_requested"):
        return {"assigned": "start the work", "in_progress": "finish and submit",
                "changes_requested": "changes were asked for"}[status]
    if "reviewer" in r and status == "submitted" and "may_review" in rights:
        return "review the submission"
    if "assigner" in r and status == "approved":
        return "accept it back in your reading room"
    return ""


def picture_type(data: bytes) -> str:
    """The type of a picture the hands kept — `image/jpeg` or `image/webp` by the bytes' own magic — or ""."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def cid_ok(v: Any) -> bool:
    return isinstance(v, str) and bool(_CID.fullmatch(v))


def reply_id_ok(v: Any) -> bool:
    return isinstance(v, str) and bool(_UUID.fullmatch(v))


def range_ok(v: Any) -> bool:
    """A single `bytes=` range the portal passes on to the hands (anything else is dropped: the whole file)."""
    return isinstance(v, str) and bool(_RANGE.fullmatch(v.strip()))


def video_names(job: dict) -> list:
    """The job's own subject video files (the copy's `media` role), by their exact names."""
    return [f["name"] for f in (job.get("subject") or {}).get("files") or []
            if f.get("role") == "media" and isinstance(f.get("name"), str) and file_name_ok(f["name"])]


class HandsJobs:
    def __init__(self, hands_url: str, token: str, *, request=None, stream=None, timeout: float = 15.0) -> None:
        if not hands_url.startswith(("https://", "http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
            raise ValueError("the hands are reached over https (or on this machine)")
        if not token or len(token) < 32:
            raise ValueError("the residents bearer must be at least 32 characters")
        self.hands_url, self._token, self._timeout = hands_url.rstrip("/"), token, timeout
        self._request = request or self._urllib
        self._stream = stream or self._urllib_stream

    def _urllib(self, method: str, url: str, headers: dict, body: Optional[bytes], *,
                timeout: Optional[float] = None) -> tuple:
        import urllib.error
        import urllib.request
        from ._http import opener
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:                                         # redirects refused: the bearer goes to the hands only
            with opener().open(req, timeout=timeout or self._timeout) as resp:     # noqa: S310 — url checked above
                return resp.status, resp.read(max(READ_MAX, PICTURE_READ_MAX) + 1)
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read(4096)
            except Exception:  # noqa: BLE001
                return e.code, b""

    def _urllib_stream(self, method: str, url: str, headers: dict) -> tuple:
        """`(status, headers, pieces)` — the answer's body read a piece at a time as `pieces` is iterated (and the
        connection closed when it ends, or is abandoned). Redirects refused, as every other call."""
        import urllib.error
        import urllib.request
        from ._http import opener
        req = urllib.request.Request(url, headers=headers, method=method)
        try:
            resp = opener().open(req, timeout=self._timeout)      # noqa: S310 — url checked in __init__
            status = resp.status
        except urllib.error.HTTPError as e:
            resp, status = e, e.code
        head = dict(resp.headers.items()) if getattr(resp, "headers", None) else {}

        def pieces():
            try:
                while True:
                    got = resp.read(STREAM_PIECE)
                    if not got:
                        return
                    yield got
            finally:
                resp.close()
        return status, head, pieces()

    def _call(self, method: str, path: str, *, params: Optional[dict] = None, body: Optional[dict] = None,
              raw: bool = False, limit: int = READ_MAX, timeout: Optional[float] = None,
              json_bytes: Optional[bytearray] = None) -> Any:
        h = {"Authorization": f"Bearer {self._token}", "Accept": "text/vtt" if raw else "application/json"}
        data = None
        if body is not None:
            data, h = json.dumps(body).encode("utf-8"), {**h, "Content-Type": "application/json"}
        elif json_bytes is not None:                 # a body the caller already serialised (sent as it is, no copy)
            data, h = json_bytes, {**h, "Content-Type": "application/json"}
        url = f"{self.hands_url}{path}" + (f"?{urlencode(params)}" if params else "")
        try:
            if timeout and self._request == self._urllib:
                status, got = self._urllib(method, url, h, data, timeout=timeout)
            else:
                status, got = self._request(method, url, h, data)
        except Exception as e:  # noqa: BLE001 — no answer is not a refusal
            raise JobsUnavailable(f"the hands did not answer ({type(e).__name__})") from None
        if status in REFUSALS:
            try:
                detail = json.loads(got or b"null")
            except (ValueError, TypeError):
                detail = None
            if not isinstance(detail, dict) or not isinstance(detail.get("detail"), str):
                raise JobsUnavailable(f"the hands answered {status} without a reason")   # a proxy's, not theirs
            raise JobRefused(status, detail["detail"][:300])
        if status not in (200, 201):
            raise JobsUnavailable(f"the hands answered {status}")
        if raw:
            if not isinstance(got, (bytes, bytearray)) or len(got) > limit:
                raise JobsUnavailable("the hands' file answer is malformed")
            return bytes(got)
        try:
            out = json.loads(got)
        except (ValueError, TypeError):
            raise JobsUnavailable("the hands' answer is not JSON") from None
        if not isinstance(out, dict):
            raise JobsUnavailable("the hands' answer is malformed")
        return out

    @staticmethod
    def _who(rid: str, email: str, session: str) -> dict:
        return {"resident": rid, "email": email, "session": session}

    # ---- reads ----------------------------------------------------------------------------------------------
    def list(self, rid: str) -> list:
        got = self._call("GET", "/residents/jobs", params={"resident": rid})
        jobs = got.get("jobs")
        if not isinstance(jobs, list) or not all(isinstance(j, dict) for j in jobs):
            raise JobsUnavailable("the hands' job list is malformed")
        return [j for j in jobs if roles(j, rid)]          # never another's job, whatever was answered

    def read(self, job_id: str, rid: str) -> dict:
        """`{job, submissions: [{submission, reviews}]}` for a member; JobRefused(404) for anyone else."""
        if not job_id_ok(job_id):
            raise JobRefused(404, "no such job")
        got = self._call("GET", f"/residents/jobs/{job_id}", params={"resident": rid})
        job = got.get("job")
        if not isinstance(job, dict) or job.get("job_id") != job_id or not isinstance(got.get("submissions"), list):
            raise JobsUnavailable("the hands' job answer is malformed")
        if not roles(job, rid):
            raise JobRefused(404, "no such job")
        return got

    def subject_file(self, job_id: str, rid: str, name: str) -> bytes:
        if not job_id_ok(job_id) or not file_name_ok(name):
            raise JobRefused(404, "no such file")
        return self._call("GET", f"/residents/jobs/{job_id}/subject/{quote(name, safe='')}",
                          params={"resident": rid}, raw=True)

    def round_file(self, job_id: str, rid: str, n: int, name: str) -> bytes:
        if not job_id_ok(job_id) or not file_name_ok(name) or not 1 <= int(n) <= 99:
            raise JobRefused(404, "no such file")
        return self._call("GET", f"/residents/jobs/{job_id}/submissions/{int(n)}/files/{quote(name, safe='')}",
                          params={"resident": rid}, raw=True)

    # ---- writes (each carries the session's attribution: who, their confirmed email, the session tag) --------
    @staticmethod
    def _job(job_id: str) -> str:
        if not job_id_ok(job_id):
            raise JobRefused(404, "no such job")
        return job_id

    def start(self, job_id: str, rid: str, email: str, session: str) -> dict:
        self._job(job_id)
        return self._call("POST", f"/residents/jobs/{job_id}/transition",
                          body={**self._who(rid, email, session), "to": "in_progress", "note": "opened the job"})

    def upload(self, job_id: str, rid: str, email: str, session: str, name: str, data: bytes) -> dict:
        self._job(job_id)
        if not handin_name_ok(name):
            raise JobRefused(422, "a hand-in is a .vtt file, named plainly")
        return self._call("POST", f"/residents/jobs/{job_id}/files",
                          body={**self._who(rid, email, session), "name": name,
                                "data_b64": base64.b64encode(data).decode("ascii")})

    def submit(self, job_id: str, rid: str, email: str, session: str, *, files: list, counts: dict,
               notes: str) -> dict:
        self._job(job_id)
        return self._call("POST", f"/residents/jobs/{job_id}/submissions",
                          body={**self._who(rid, email, session), "files": files, "counts": counts, "notes": notes})

    def review(self, job_id: str, rid: str, email: str, session: str, *, submission: int, verdict: str, notes: str,
               line_comments: list) -> dict:
        self._job(job_id)
        return self._call("POST", f"/residents/jobs/{job_id}/reviews",
                          body={**self._who(rid, email, session), "submission": submission, "verdict": verdict,
                                "notes": notes, "line_comments": line_comments})

    # ---- a job's thread and its video (R5d) ------------------------------------------------------------------
    @staticmethod
    def _picture_view(p: Any) -> Optional[dict]:
        if not isinstance(p, dict) or not cid_ok(p.get("cid")) or not isinstance(p.get("thumb"), dict) \
                or not cid_ok(p["thumb"].get("cid")):
            return None
        size = {k: int(p[k]) for k in ("width", "height") if isinstance(p.get(k), int)}
        tsize = {k: int(p["thumb"][k]) for k in ("width", "height") if isinstance(p["thumb"].get(k), int)}
        return {"cid": p["cid"], **size, "thumb": {"cid": p["thumb"]["cid"], **tsize}}

    def _reply_view(self, r: Any, rid: str) -> Optional[dict]:
        """What the page is given of one reply: its words, its pictures by CID, the author's part, and whether it is
        the signed-in resident's own — never another resident's id or address."""
        if not isinstance(r, dict) or not reply_id_ok(r.get("reply_id")):
            return None
        out = {"reply_id": r["reply_id"], "created_at": str(r.get("created_at") or "")[:40],
               "mine": r.get("author") == rid}
        for flag in ("pending", "unreadable", "failed"):
            if r.get(flag):
                out[flag] = True
                return out
        if not isinstance(r.get("text"), str) or not isinstance(r.get("pictures"), list):
            return None
        pics = [self._picture_view(p) for p in r["pictures"]]
        if any(p is None for p in pics):
            return None
        return {**out, "text": r["text"][:TEXT_CHARS], "role": r.get("role") if r.get("role") in
                ("assignee", "reviewer") else "", "pictures": pics}

    def thread(self, job_id: str, rid: str, *, before: Optional[int] = None, limit: Optional[int] = None) -> dict:
        """`{replies, total, older}` — the job's thread, newest last — for a member; JobRefused(404) for anyone else."""
        if not job_id_ok(job_id):
            raise JobRefused(404, "no such job")
        params = {"resident": rid}
        if before is not None:
            params["before"] = int(before)
        if limit is not None:
            params["limit"] = int(limit)
        got = self._call("GET", f"/residents/jobs/{job_id}/thread", params=params)
        replies = got.get("replies")
        if got.get("job_id") != job_id or not isinstance(replies, list):
            raise JobsUnavailable("the hands' thread answer is malformed")
        views = [self._reply_view(r, rid) for r in replies]
        if any(v is None for v in views):
            raise JobsUnavailable("the hands' thread answer is malformed")
        older = got.get("older")
        return {"replies": views, "total": int(got.get("total") or 0),
                "older": older if isinstance(older, int) and older > 0 else None}

    def post_reply(self, job_id: str, rid: str, email: str, session: str, *, reply_id: str, text: str,
                   pictures: list) -> tuple:
        """`(reply view, replay)` — a reply on the job's thread, its pictures as the phone sent them (the hands
        sniff, re-encode and strip them). `pictures` are bytes or readable binary files (the form's spooled parts):
        each is base64-encoded straight into the ONE JSON buffer that is sent, `B64_PIECE` at a time — no list of
        pictures, no base64 strings, no second copy of the body."""
        self._job(job_id)
        if not reply_id_ok(reply_id):
            raise JobRefused(422, "reply_id is a uuid the page chooses once per reply")
        srcs = [io.BytesIO(p) if isinstance(p, (bytes, bytearray)) else p for p in pictures]
        sizes = []
        for src in srcs:
            src.seek(0, io.SEEK_END)
            sizes.append(src.tell())
            src.seek(0)
        head = json.dumps({**self._who(rid, email, session), "reply_id": reply_id, "text": text})[:-1].encode()
        head += b', "pictures": ['
        # ONE buffer of exactly the body's size, filled in place (never grown: no reallocation copies)
        out = bytearray(len(head) + sum(4 * -(-n // 3) + 2 for n in sizes) + max(0, len(sizes) - 1) + 2)
        view, at = memoryview(out), 0

        def put(b: bytes) -> None:
            nonlocal at
            view[at:at + len(b)] = b
            at += len(b)
        put(head)
        for i, src in enumerate(srcs):
            put(b',"' if i else b'"')
            while True:
                piece = src.read(B64_PIECE)
                if not piece:
                    break
                put(base64.b64encode(piece))
            put(b'"')
        put(b"]}")
        view.release()
        if at != len(out):
            raise JobRefused(400, "a picture changed while it was being sent")
        got = self._call("POST", f"/residents/jobs/{job_id}/thread", timeout=POST_TIMEOUT, json_bytes=out)
        view = self._reply_view(got.get("reply"), rid)
        if view is None:
            raise JobsUnavailable("the hands' reply answer is malformed")
        return view, bool(got.get("replay"))

    def thread_file(self, job_id: str, rid: str, cid: str, *, thumb: bool = False) -> tuple:
        """`(bytes, content type)` of a picture on the job's thread (or its thumbnail) — JPEG or WebP, by its bytes."""
        if not job_id_ok(job_id) or not cid_ok(cid):
            raise JobRefused(404, "no such picture")
        params = {"resident": rid, **({"thumb": "1"} if thumb else {})}
        data = self._call("GET", f"/residents/jobs/{job_id}/thread/files/{cid}", params=params, raw=True,
                          limit=PICTURE_READ_MAX)
        ctype = picture_type(data)
        if not ctype:
            raise JobsUnavailable("the hands' picture is not a JPEG or WebP")
        return data, ctype

    def video(self, job_id: str, rid: str, name: str, range_header: Optional[str]) -> tuple:
        """`(status, headers, pieces)` of one of the job's own videos, STREAMED from the hands: 200, 206 (a `Range`
        passed through) or 416; the hands' refusals as JobRefused; anything else JobsUnavailable."""
        if not job_id_ok(job_id) or not file_name_ok(name):
            raise JobRefused(404, "no such video")
        h = {"Authorization": f"Bearer {self._token}", "Accept": "video/*"}
        if range_ok(range_header):
            h["Range"] = range_header.strip()
        url = (f"{self.hands_url}/residents/jobs/{job_id}/video/{quote(name, safe='')}?"
               f"{urlencode({'resident': rid})}")
        try:
            status, head, pieces = self._stream("GET", url, h)
        except Exception as e:  # noqa: BLE001 — no answer is not a refusal
            raise JobsUnavailable(f"the hands did not answer ({type(e).__name__})") from None
        head = {str(k).lower(): str(v) for k, v in (head or {}).items()}

        def drain(n: int) -> bytes:
            out = b""
            try:
                for piece in pieces:
                    out += piece
                    if len(out) > n:
                        break
            finally:
                close = getattr(pieces, "close", None)
                if close:
                    close()
            return out[:n]
        if status in REFUSALS:
            try:
                detail = json.loads(drain(4096) or b"null")
            except (ValueError, TypeError):
                detail = None
            if not isinstance(detail, dict) or not isinstance(detail.get("detail"), str):
                raise JobsUnavailable(f"the hands answered {status} without a reason")
            raise JobRefused(status, detail["detail"][:300])
        keep = {k: head[k] for k in ("content-range", "content-length", "accept-ranges") if k in head}
        if status == 416:
            drain(0)
            return 416, {"Content-Range": keep.get("content-range", ""), "Accept-Ranges": "bytes"}, iter(())
        ctype = head.get("content-type", "").split(";")[0].strip().lower()
        if status not in (200, 206) or (status == 206 and "content-range" not in keep):
            drain(0)
            raise JobsUnavailable(f"the hands answered {status}")
        if ctype not in VIDEO_TYPES:                 # only a video type is ever named; anything else is bytes
            ctype = "application/octet-stream"
        out = {"Content-Type": ctype, "Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff"}
        if "content-range" in keep:
            out["Content-Range"] = keep["content-range"]
        if "content-length" in keep and keep["content-length"].isdigit():
            out["Content-Length"] = keep["content-length"]
        return status, out, pieces
