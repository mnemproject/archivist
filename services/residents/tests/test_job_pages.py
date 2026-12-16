"""The portal's job pages (docs/residents-build-plan.md R5b), against a fake of the concierge's hands.

R5b's acceptance on the portal side, each a test: a resident sees only their jobs (the inbox and a job page name
the signed-in resident to the hands, and the record decides — a hands answer about someone else's job is never
shown); the job page mounts the R5 review screen over the job's subtitle files read THROUGH the portal (never a
book); an assignee opening an `assigned` job starts it (the page's own POST, same-origin); submit uploads each
edited `.vtt` through the hands' `POST …/files` with the session's attribution, refusing bad names and oversize files
before the hands are asked; a reviewer gets the same page read-only and cannot upload; the mail's job link routes
through sign-in and lands on the job (a path-only, same-origin redirect target — no open redirect); a hands outage
answers 503 and signs nobody out. Fixtures are SYNTHETIC lines only.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from fastapi.testclient import TestClient

from residents import pages
from residents.app import Config, create_app, safe_next
from residents.directory import StaticDirectory
from residents.jobs import FILE_MAX, HandsJobs, JobRefused, JobsUnavailable
from residents.login import Login, MemoryCodeStore
from residents.mailer import RecordingMailer
from residents.sessions import MemorySessionStore, Sessions

ORIGIN = "https://residents.example.org"
HANDS = "https://hands.example.org"
TOKEN = "r" * 40
SAME = {"Sec-Fetch-Site": "same-origin"}
JOB = "0b7d8a52-6f0e-4c1a-9d3b-2a1e5f7c9d10"
OTHER_JOB = "1c8e9b63-7a1f-4d2b-8e4c-3b2f6a8d0e21"
TA = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n[unclear] synthetic spoken line\n"
EN = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n[unclear] synthetic english line\n"


def _job(job_id=JOB, *, assignee="ana", reviewer="rev", assigner="boss", status="assigned", title="A talk"):
    return {"job_id": job_id, "kind": "subtitle_review", "status": status, "assigned_by": assigner,
            "assigned_to": [assignee], "reviewers": [reviewer], "instructions": "Fix the [unclear] lines.",
            "due": "2026-11-30", "created_at": "2026-11-10T02:00:00Z", "history": [], "by": {},
            "work_book": "4b0c8e2a-1d3f-4a5b-9c6d-7e8f9a0b1c2d", "needs_copy": True,
            "subject": {"title": title, "source_book": "2f1e7a7c-0f3d-4d8e-9c61-5b2a3e4f6a7b",
                        "source_path": "/videos/talk/bookmark.yobj",
                        "files": [{"name": "talk.mp4", "role": "media", "cid": None},
                                  {"name": "talk.ta.vtt", "role": "subtitle", "cid": None},
                                  {"name": "talk.en.vtt", "role": "subtitle", "cid": None}]}}


class FakeHands:
    """The hands' job routes the portal calls, with their walls (membership from the record, assignee-only files,
    states), answering from tables — and recording every call."""

    def __init__(self):
        self.jobs = {JOB: _job(), OTHER_JOB: _job(OTHER_JOB, assignee="bob", reviewer="rev2", title="Not yours")}
        self.subs = {JOB: [], OTHER_JOB: []}
        self.files = {}
        self.calls = []
        self.down = False
        self.leak = False                # a (broken) list answer that includes another's job

    def request(self, method, url, headers, body):
        self.calls.append((method, url, json.loads(body) if body else None))
        if self.down:
            raise OSError("connection refused")
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        u = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        b = json.loads(body) if body else {}
        who = q.get("resident") or b.get("resident")
        parts = u.path.split("/")[1:]                # residents, jobs, <id>, …
        nope = (404, json.dumps({"detail": "no such job"}).encode())

        def member(job):
            return who in (job["assigned_to"] + job["reviewers"] + [job["assigned_by"]])
        if parts == ["residents", "jobs"]:
            jobs = [j for j in self.jobs.values() if self.leak or member(j)]
            return 200, json.dumps({"jobs": jobs, "months": [], "more": False}).encode()
        job = self.jobs.get(parts[2]) if len(parts) > 2 else None
        if job is None or not member(job):
            return nope
        rest = parts[3:]
        if method == "GET" and rest == []:
            return 200, json.dumps({"job": job, "submissions": self.subs[job["job_id"]]}).encode()
        if method == "GET" and rest[:1] == ["subject"]:
            name = unquote(rest[1])
            if name not in [f["name"] for f in job["subject"]["files"]]:
                return 404, json.dumps({"detail": "no such subtitle file on this job"}).encode()
            return 200, TA if ".en." not in name else EN
        if method == "GET" and rest[:1] == ["submissions"]:
            return 200, self.files[(job["job_id"], int(rest[1]), unquote(rest[3]))]
        if method == "POST" and rest == ["transition"]:
            if who not in job["assigned_to"] or job["status"] != "assigned":
                return 409, json.dumps({"detail": "not that move"}).encode()
            job["status"] = b["to"]
            return 200, json.dumps({"job": job}).encode()
        if method == "POST" and rest == ["files"]:
            if who not in job["assigned_to"]:
                return 403, json.dumps({"detail": "only an assignee hands in files"}).encode()
            if b["name"] not in [f["name"] for f in job["subject"]["files"] if f["role"] == "subtitle"]:
                return 422, json.dumps({"detail": "not one of the job's subtitle files"}).encode()
            n = len(self.subs[job["job_id"]]) + 1
            self.files[(job["job_id"], n, b["name"])] = base64.b64decode(b["data_b64"])
            return 201, json.dumps({"name": b["name"], "cid": "bafk" + "a" * 55, "size": 1, "round": n}).encode()
        if method == "POST" and rest == ["submissions"]:
            n = len(self.subs[job["job_id"]]) + 1
            self.subs[job["job_id"]].append({"submission": {"n": n, "files": b["files"]}, "reviews": []})
            job["status"] = "submitted"
            return 201, json.dumps({"job": job, "submission": {"n": n}}).encode()
        if method == "POST" and rest == ["reviews"]:
            job["status"] = {"approve": "approved"}.get(b["verdict"], "changes_requested")
            return 201, json.dumps({"job": job}).encode()
        return 404, json.dumps({"detail": "Not Found"}).encode()

    def hands_calls(self, method, suffix):
        return [c for c in self.calls if c[0] == method and urlparse(c[1]).path.endswith(suffix)]


def _directory():
    return StaticDirectory({"ana": {"email": "ana@example.org", "rights": []},
                            "rev": {"email": "rev@example.org", "rights": ["may_review"]},
                            "bob": {"email": "bob@example.org", "rights": []}})


@pytest.fixture()
def kit():
    d, mailer, hands = _directory(), RecordingMailer(), FakeHands()
    login = Login(MemoryCodeStore(), mailer, d.resolve, send_sync=True, tenant="Example", pepper=b"p" * 32)
    sessions = Sessions(MemorySessionStore(), b"s" * 32)
    jobs = HandsJobs(HANDS, TOKEN, request=hands.request)
    app = create_app(Config(tenant="Example", origin=ORIGIN), login=login, sessions=sessions, directory=d, jobs=jobs)
    k = type("K", (), {})()
    k.client, k.mailer, k.hands, k.sessions = TestClient(app, base_url=ORIGIN), mailer, hands, sessions
    return k


def _sign_in(k, email, next_path=None):
    data = {"email": email}
    if next_path is not None:
        data["next"] = next_path
    page = k.client.post("/signin/code", data=data, headers=SAME)
    code = re.search(r"Your code is (\d+)", k.mailer.sent[-1]["body"]).group(1)
    form = {"email": email, "code": code}
    m = re.search(r'name="next" value="([^"]*)"', page.text)
    if m:
        form["next"] = m.group(1)
    r = k.client.post("/signin/verify", data=form, headers=SAME, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r


def _tag(k) -> str:
    return hashlib.sha256(k.client.cookies.get("__Host-residents").encode()).hexdigest()


def _upload(k, name="talk.en.vtt", text=EN.decode(), job_id=JOB, headers=SAME):
    return k.client.post(f"/jobs/{job_id}/files", json={"name": name, "vtt": text}, headers=headers)


# ---- a resident sees only their jobs ----------------------------------------------------------------------------

def test_THE_INBOX_SHOWS_ONLY_THE_RESIDENTS_JOBS_WAITING_FIRST(kit):
    k = kit
    k.hands.jobs["2d9fac74-8b2a-4e3c-9f5d-4c3a7b9e1f32"] = _job("2d9fac74-8b2a-4e3c-9f5d-4c3a7b9e1f32",
                                                               status="approved", title="Done already")
    _sign_in(k, "ana@example.org")
    r = k.client.get("/jobs")
    assert r.status_code == 200, r.text
    assert "A talk" in r.text and "Done already" in r.text and "Not yours" not in r.text
    assert r.text.index("A talk") < r.text.index("Done already")          # what waits on her comes first
    assert "Waiting on you: start the work" in r.text
    listed = k.hands.hands_calls("GET", "/residents/jobs")
    assert listed and parse_qs(urlparse(listed[-1][1]).query) == {"resident": ["ana"]}   # the SESSION's resident
    k.hands.leak = True                                                     # a hands answer naming another's job
    assert "Not yours" not in k.client.get("/jobs").text                   # … is never shown


def test_A_RESIDENT_CANNOT_OPEN_ANOTHERS_JOB_OR_ITS_FILES(kit):
    k = kit
    _sign_in(k, "ana@example.org")
    assert k.client.get(f"/jobs/{OTHER_JOB}").status_code == 404
    assert k.client.get(f"/jobs/{OTHER_JOB}/subject/talk.en.vtt").status_code == 404
    assert _upload(k, job_id=OTHER_JOB).status_code == 404
    assert k.client.get("/jobs/not-a-job").status_code == 404
    assert not [c for c in k.hands.calls if "not-a-job" in c[1]]            # a malformed id is not even asked
    assert k.client.get(f"/jobs/{JOB}?resident=bob").status_code == 200      # a resident in the URL is ignored:
    assert all(parse_qs(urlparse(c[1]).query).get("resident") in (None, ["ana"]) for c in k.hands.calls)


# ---- the job page: the review screen over the job's files, through the portal ------------------------------------

def test_AN_ASSIGNEE_GETS_THE_EDITABLE_SCREEN_AND_OPENING_STARTS_THE_JOB(kit):
    k = kit
    _sign_in(k, "ana@example.org")
    r = k.client.get(f"/jobs/{JOB}")
    assert r.status_code == 200, r.text
    assert 'data-mode="edit"' in r.text and 'data-start="1"' in r.text and 'data-round="1"' in r.text
    tracks = json.loads(re.search(r'data-tracks="([^"]*)"', r.text).group(1).replace("&quot;", '"'))
    assert [(t["name"], t["role"], t["url"]) for t in tracks] == [
        ("talk.ta.vtt", "spoken", f"/jobs/{JOB}/subject/talk.ta.vtt"),
        ("talk.en.vtt", "english", f"/jobs/{JOB}/subject/talk.en.vtt")]
    assert pages.asset_url("subtitle_review.js") in r.text and pages.asset_url("job.js") in r.text
    assert 'id="submit-form"' in r.text
    # the files come THROUGH the portal from the hands' read of the common book
    got = k.client.get(f"/jobs/{JOB}/subject/talk.ta.vtt")
    assert got.status_code == 200 and got.content == TA and got.headers["content-type"].startswith("text/vtt")
    # the page's own POST makes the move, with the session's attribution
    s = k.client.post(f"/jobs/{JOB}/start", json={}, headers=SAME)
    assert s.status_code == 200 and s.json() == {"status": "in_progress"}
    moved = k.hands.hands_calls("POST", "/transition")[-1][2]
    assert moved == {"resident": "ana", "email": "ana@example.org", "session": _tag(k), "to": "in_progress",
                     "note": "opened the job"}
    again = k.client.get(f"/jobs/{JOB}")
    assert 'data-start="0"' in again.text and 'data-mode="edit"' in again.text
    assert k.client.post(f"/jobs/{JOB}/start", json={}, headers=SAME).status_code == 409   # already started


def test_THE_JOB_PAGE_KEEPS_THE_CSP_AND_HAS_NO_INLINE_SCRIPT(kit):
    k = kit
    _sign_in(k, "ana@example.org")
    r = k.client.get(f"/jobs/{JOB}")
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "script-src 'self'" in csp and "unsafe" not in csp
    # the page's scripts fetch() their own origin (tracks, save, submit): connect-src must allow exactly that
    directives = dict(d.strip().split(" ", 1) for d in csp.split(";") if d.strip())
    assert directives.get("connect-src") == "'self'"
    # R5d: the job's video and its <track> subtitles come from this origin — media-src 'self', and nothing else moved
    assert directives == {"default-src": "'none'", "script-src": "'self'", "style-src": "'self'",
                          "img-src": "'self' data:", "media-src": "'self'", "connect-src": "'self'",
                          "form-action": "'self'", "frame-ancestors": "'none'", "base-uri": "'none'"}
    scripts = re.findall(r"<script([^>]*)>(.*?)</script>", r.text, re.S)
    assert scripts and all('src="/static/' in attrs and body == "" for attrs, body in scripts)
    assert not re.search(r"<[^>]*\son[a-z]+\s*=", r.text, re.I)          # no inline handlers
    assert "style=" not in r.text                                             # no inline style either
    for name in ("subtitle_review.js", "subtitle_review.css", "job.js", "thread.js"):
        got = k.client.get(pages.asset_url(name))
        assert got.status_code == 200 and got.content == pages.ASSETS[name]
    src = pages.ASSETS["job.js"].decode()
    for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert bad not in src
    assert not re.search(r"https?://", src)


# ---- submit: each edited .vtt through the hands' new route, with the session's attribution ---------------------

def test_SUBMIT_UPLOADS_EACH_FILE_THROUGH_THE_HANDS_WITH_ATTRIBUTION_THEN_SUBMITS_THEIR_CIDS(kit):
    k = kit
    k.hands.jobs[JOB]["status"] = "in_progress"
    _sign_in(k, "ana@example.org")
    up = _upload(k, "talk.en.vtt", EN.decode())
    assert up.status_code == 201, up.text
    assert up.json() == {"name": "talk.en.vtt", "cid": "bafk" + "a" * 55, "size": 1, "round": 1}
    sent = k.hands.hands_calls("POST", "/files")[-1][2]
    assert sent["resident"] == "ana" and sent["email"] == "ana@example.org" and sent["session"] == _tag(k)
    assert base64.b64decode(sent["data_b64"]) == EN and sent["name"] == "talk.en.vtt"
    files = [{"name": "talk.en.vtt", "lang": "en", "cid": up.json()["cid"], "cues": 1, "unclear": 0}]
    s = k.client.post(f"/jobs/{JOB}/submit", json={"files": files, "notes": "heard it",
                                                    "counts": {"cues": 1, "unclear_before": 2, "unclear_after": 0}},
                      headers=SAME)
    assert s.status_code == 201 and s.json() == {"status": "submitted", "submission": 1}
    sub = k.hands.hands_calls("POST", "/submissions")[-1][2]
    assert sub["files"] == files and sub["session"] == _tag(k) and sub["resident"] == "ana"


@pytest.mark.parametrize("name", ["submission.yobj", "review-x.yobj", "notes.txt", "../talk.en.vtt",
                                  "a/b.vtt", "a\\b.vtt", ".vtt", "talk.en.vtt.yobj", "", "x" * 300 + ".vtt"])
def test_A_BAD_NAME_IS_REFUSED_BEFORE_THE_HANDS_ARE_ASKED(kit, name):
    k = kit
    k.hands.jobs[JOB]["status"] = "in_progress"
    _sign_in(k, "ana@example.org")
    assert _upload(k, name).status_code == 422
    assert k.hands.hands_calls("POST", "/files") == []


def test_AN_OVERSIZE_FILE_IS_REFUSED(kit):
    k = kit
    k.hands.jobs[JOB]["status"] = "in_progress"
    _sign_in(k, "ana@example.org")
    big = "WEBVTT\n\n" + "x" * FILE_MAX
    assert _upload(k, text=big).status_code == 413
    assert k.hands.hands_calls("POST", "/files") == []


def test_THE_PORTALS_CAP_IS_THE_HANDS_CAP():
    rc = pytest.importorskip("content.residents_copy")
    assert FILE_MAX == rc.HANDIN_FILE_BYTES


def test_A_REVIEWER_GETS_THE_SAME_PAGE_READ_ONLY_AND_CANNOT_UPLOAD(kit):
    k = kit
    k.hands.jobs[JOB]["status"] = "submitted"
    k.hands.files[(JOB, 1, "talk.ta.vtt")], k.hands.files[(JOB, 1, "talk.en.vtt")] = TA, EN
    k.hands.subs[JOB] = [{"submission": {"n": 1, "files": [
        {"name": "talk.ta.vtt", "lang": "ta", "cid": "bafk" + "b" * 55},
        {"name": "talk.en.vtt", "lang": "en", "cid": "bafk" + "c" * 55}]}, "reviews": []}]
    _sign_in(k, "rev@example.org")
    r = k.client.get(f"/jobs/{JOB}")
    assert r.status_code == 200 and 'data-mode="review"' in r.text and 'data-round="1"' in r.text
    assert 'id="review-form"' in r.text and 'id="submit-form"' not in r.text and 'data-start="0"' in r.text
    assert f"/jobs/{JOB}/rounds/1/files/talk.en.vtt" in r.text            # the submission under review
    assert k.client.get(f"/jobs/{JOB}/rounds/1/files/talk.en.vtt").content == EN
    # a reviewer cannot edit: no upload, no start, no submit reaches the hands
    assert _upload(k).status_code == 403
    assert k.client.post(f"/jobs/{JOB}/start", json={}, headers=SAME).status_code == 403
    assert k.hands.hands_calls("POST", "/files") == [] and k.hands.hands_calls("POST", "/transition") == []
    v = k.client.post(f"/jobs/{JOB}/review", json={"submission": 1, "verdict": "approve", "notes": "good"},
                      headers=SAME)
    assert v.status_code == 201 and v.json() == {"status": "approved"}
    sent = k.hands.hands_calls("POST", "/reviews")[-1][2]
    assert sent["resident"] == "rev" and sent["session"] == _tag(k) and sent["line_comments"] == []
    assert 'data-mode="view"' in k.client.get(f"/jobs/{JOB}").text          # approved: read-only for everyone


def test_AN_ASSIGNEE_IN_A_FINISHED_STATE_CANNOT_UPLOAD(kit):
    k = kit
    k.hands.jobs[JOB]["status"] = "submitted"
    _sign_in(k, "ana@example.org")
    assert _upload(k).status_code == 409
    assert 'data-mode="view"' in k.client.get(f"/jobs/{JOB}").text
    assert k.hands.hands_calls("POST", "/files") == []


def test_WRITES_NEED_THE_SAME_ORIGIN_SIGNAL(kit):
    k = kit
    k.hands.jobs[JOB]["status"] = "in_progress"
    _sign_in(k, "ana@example.org")
    assert _upload(k, headers={"Origin": "https://evil.example"}).status_code == 403
    assert _upload(k, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert k.client.post(f"/jobs/{JOB}/start", json={}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert k.hands.hands_calls("POST", "/files") == []


# ---- the mail's job link routes through sign-in, to the job; no open redirect -----------------------------------

def test_THE_MAIL_LINK_ROUTES_THROUGH_SIGN_IN_TO_THE_JOB(kit):
    k = kit
    r = k.client.get(f"/jobs/{JOB}?t=v1.sometoken.sig")
    assert r.status_code == 401 and 'action="/signin/code"' in r.text
    assert f'name="next" value="/jobs/{JOB}"' in r.text
    assert k.hands.calls == []                                              # nothing is read before sign-in
    done = _sign_in(k, "ana@example.org", f"/jobs/{JOB}")
    assert done.headers["location"] == f"/jobs/{JOB}"
    assert k.client.get(done.headers["location"]).status_code == 200


@pytest.mark.parametrize("target", ["https://evil.example/jobs/" + JOB, "//evil.example", "/\\evil.example",
                                    f"/jobs/{JOB}?x=1", f"/jobs/{JOB}/../../x", "/jobs/../signout", "javascript:x",
                                    f"/jobs/{JOB}#x", "/me", "", f" /jobs/{JOB}"])
def test_SIGN_IN_NEVER_REDIRECTS_ANYWHERE_BUT_A_JOB_PAGE(kit, target):
    k = kit
    assert safe_next(target) == "/"
    done = _sign_in(k, "ana@example.org", target)
    assert done.headers["location"] == "/"


# ---- an outage answers 503 and signs nobody out -----------------------------------------------------------------

def test_A_HANDS_OUTAGE_ANSWERS_503_AND_KEEPS_THE_SESSION(kit):
    k = kit
    k.hands.jobs[JOB]["status"] = "in_progress"
    _sign_in(k, "ana@example.org")
    sid = k.client.cookies.get("__Host-residents")
    k.hands.down = True
    assert k.client.get("/jobs").status_code == 503
    assert k.client.get(f"/jobs/{JOB}").status_code == 503
    assert k.client.get(f"/jobs/{JOB}/subject/talk.en.vtt").status_code == 503
    assert _upload(k).status_code == 503
    assert k.client.cookies.get("__Host-residents") == sid
    assert k.client.get("/me").status_code == 200                          # still signed in
    k.hands.down = False
    assert k.client.get("/jobs").status_code == 200


# ---- the client: refusals passed on, everything else is "unavailable" -------------------------------------------

@pytest.mark.parametrize("status,body,raises", [
    (403, b'{"detail": "only an assignee hands in files"}', JobRefused),
    (409, b'{"detail": "a submitted job takes no files"}', JobRefused),
    (413, b'{"detail": "too big"}', JobRefused),
    (404, b"", JobsUnavailable),                     # a 404 with no reason is a broken path, not "no such job"
    (401, b'{"detail": "unauthorized"}', JobsUnavailable),
    (500, b"", JobsUnavailable), (302, b"", JobsUnavailable), (200, b"[]", JobsUnavailable),
])
def test_THE_CLIENT_TELLS_A_REFUSAL_FROM_AN_OUTAGE(status, body, raises):
    jobs = HandsJobs(HANDS, TOKEN, request=lambda *a: (status, body))
    with pytest.raises(raises):
        jobs.start(JOB, "ana", "ana@example.org", "5e" * 32)


def test_THE_CLIENT_REACHES_ONLY_THE_HANDS():
    with pytest.raises(ValueError):
        HandsJobs("http://hands.example.org", TOKEN)
    with pytest.raises(ValueError):
        HandsJobs(HANDS, "short")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_THE_JOB_SCRIPT_PARSES():
    out = subprocess.run([shutil.which("node"), "--check", str(pages.STATIC_DIR / "job.js")], capture_output=True,
                         text=True, check=False)
    assert out.returncode == 0, out.stderr


def test_THE_PAGES_ARE_MOBILE_FIRST_IN_MNEM_STYLING_WITH_THE_TENANTS_PLACE_IN_THE_HEADER(kit):
    """The design direction (2026-11-11): mnem's tokens copied verbatim from mnem-cloud, and residents.css drawing
    ONLY from them (no colour literal, flat: no radius or shadow of its own); system theme only (no data-theme
    script); mobile first — large tap targets, labels above fields, mobile keyboards; a header that names the
    tenant's place with an empty slot for its logo (a later PR)."""
    k = kit
    tokens = k.client.get(pages.TOKENS_URL)
    assert tokens.status_code == 200 and tokens.headers["content-type"].startswith("text/css")
    assert "COPIED VERBATIM from mnem-cloud services/web/design/tokens.css at mnem-cloud commit" in tokens.text
    assert "--accent: #1717f4;" in tokens.text and "--radius: 0;" in tokens.text and "--shadow-card: none;" in tokens.text
    css = k.client.get(pages.STYLE_URL).text
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", css)          # every colour is a token
    assert not re.search(r"border-radius:(?!var\()|box-shadow:(?!var\()", css)   # flat, by the tokens
    assert "var(--font-body)" in css and "var(--font-mono)" in css and "var(--font-serif)" in css
    assert "min-height:48px" in css
    signin = k.client.get("/").text
    assert signin.index(pages.TOKENS_URL) < signin.index(pages.STYLE_URL)
    assert '<header class="site">' in signin and 'class="place-logo"' not in signin      # no logo: the wordmark
    assert '<span class="place-name">Example</span>' in signin
    assert 'inputmode="email"' in signin and 'autocomplete="email"' in signin
    assert signin.index('<label for="email">') < signin.index('<input id="email"')
    assert "data-theme" not in signin
    _sign_in(k, "ana@example.org")
    inbox = k.client.get("/jobs").text
    assert '<span class="place-name">Example</span>' in inbox and 'class="job"' in inbox
    assert 'name="viewport" content="width=device-width,initial-scale=1"' in inbox


TAMIL = "நேர்காணல்.ta.vtt"
ODD = "talk (2).en.vtt"


def test_A_TAMIL_NAME_AND_A_NAME_WITH_SPACES_WORK_END_TO_END(kit):
    from urllib.parse import quote
    k = kit
    job = k.hands.jobs[JOB]
    job["status"] = "in_progress"
    job["subject"]["files"] = [{"name": "talk.mp4", "role": "media", "cid": None},
                               {"name": TAMIL, "role": "subtitle", "cid": None},
                               {"name": ODD, "role": "subtitle", "cid": None}]
    _sign_in(k, "ana@example.org")
    page = k.client.get(f"/jobs/{JOB}").text
    tracks = json.loads(re.search(r'data-tracks="([^"]*)"', page).group(1).replace("&quot;", '"'))
    assert [(t["name"], t["role"], t["url"]) for t in tracks] == [
        (TAMIL, "spoken", f"/jobs/{JOB}/subject/{quote(TAMIL, safe='')}"),
        (ODD, "english", f"/jobs/{JOB}/subject/{quote(ODD, safe='')}")]   # percent-encoded in the page
    for t in tracks:
        assert k.client.get(t["url"]).status_code == 200
    asked = [c[1] for c in k.hands.hands_calls("GET", "") if "/subject/" in c[1]]
    assert asked and all(quote(TAMIL, safe='') in u or quote(ODD, safe='') in u for u in asked)  # encoded to hands
    for name in (TAMIL, ODD):
        assert _upload(k, name).status_code == 201
    assert [c[2]["name"] for c in k.hands.hands_calls("POST", "/files")] == [TAMIL, ODD]
    assert _upload(k, "talk.en.vtt").status_code == 422                      # not one of this job's subtitles
    assert len(k.hands.hands_calls("POST", "/files")) == 2


@pytest.mark.parametrize("bad", ["%3F", "%2E%2E", "%3F..%2F", "0b7d8a52-6f0e-4c1a-9d3b-2a1e5f7c9d1%3F"])
def test_A_MALFORMED_JOB_ID_IS_NEVER_SENT_TO_THE_HANDS(kit, bad):
    k = kit
    _sign_in(k, "ana@example.org")
    before = len(k.hands.calls)
    for path in ("start", "files", "submit", "review"):
        r = k.client.post(f"/jobs/{bad}/{path}", json={"name": "talk.en.vtt", "vtt": EN.decode()}, headers=SAME)
        assert r.status_code in (404, 405), (path, r.status_code)
    assert len(k.hands.calls) == before
    jobs = HandsJobs(HANDS, TOKEN, request=k.hands.request)
    for call in (lambda: jobs.start("?", "ana", "a@b.c", "5e" * 32),
                 lambda: jobs.upload("..", "ana", "a@b.c", "5e" * 32, "talk.en.vtt", EN),
                 lambda: jobs.submit("../x", "ana", "a@b.c", "5e" * 32, files=[], counts={}, notes=""),
                 lambda: jobs.review("?", "ana", "a@b.c", "5e" * 32, submission=1, verdict="approve", notes="",
                                     line_comments=[])):
        with pytest.raises(JobRefused):
            call()
    assert len(k.hands.calls) == before


def test_A_STREAMED_BODY_WITH_NO_LENGTH_IS_CUT_OFF_AT_THE_CAP(kit):
    from residents.app import JSON_MAX
    k = kit
    k.hands.jobs[JOB]["status"] = "in_progress"
    _sign_in(k, "ana@example.org")
    sent = {"n": 0}

    def chunks():
        piece = b"x" * 65536
        while sent["n"] <= JSON_MAX + 4 * 65536:
            sent["n"] += len(piece)
            yield piece
    r = k.client.post(f"/jobs/{JOB}/files", content=chunks(),
                      headers={**SAME, "Content-Type": "application/json"})
    assert r.status_code == 413
    assert k.hands.hands_calls("POST", "/files") == []


def test_A_LONE_SURROGATE_IS_A_400_NOT_A_500(kit):
    k = kit
    k.hands.jobs[JOB]["status"] = "in_progress"
    _sign_in(k, "ana@example.org")
    raw = b'{"name": "talk.en.vtt", "vtt": "WEBVTT\\n\\ud800"}'
    r = k.client.post(f"/jobs/{JOB}/files", content=raw, headers={**SAME, "Content-Type": "application/json"})
    assert r.status_code == 400
    bad = k.client.post(f"/jobs/{JOB}/files", content=b'{"name": "\\ud800.vtt", "vtt": "WEBVTT"}',
                        headers={**SAME, "Content-Type": "application/json"})
    assert bad.status_code == 422
    assert k.hands.hands_calls("POST", "/files") == []
