"""The Google Drive source (Part 12b·B–D) over a fake Drive API: the mandatory shared-drive allow-list, an endpoint
allow-list, the breadth-first walk carried in its cursor, downloads checked by Drive's own checksum, Docs exported as
two files with the 10 MB cap as a skip, the other Google types skipped, throttling as an outage."""
from __future__ import annotations

import hashlib
import json
import re

import pytest

from concierge import gdrive as gd
from concierge import sources as src

DRIVE, OTHER = "0ADriveOne000000", "0ADriveTwo000000"


class Resp:
    def __init__(self, status=200, body=None, content=b""):
        self.status_code, self._body, self._content, self.closed = status, body or {}, content, False

    def json(self):
        return self._body

    def iter_content(self, n):
        for i in range(0, len(self._content), 7000):
            yield self._content[i:i + 7000]

    def close(self):
        self.closed = True


def _err(code, reason, location=""):
    return Resp(code, {"error": {"errors": [{"reason": reason, "location": location}]}})


class FakeDrive:
    """Drive's API over a dict of files, a page limit to force page tokens, and switches for its failures."""

    def __init__(self, page_limit=3):
        self.files, self.data, self.exports = {}, {}, {}
        self.drives = {DRIVE: {"id": DRIVE, "name": "Studio", "restrictions": {}},
                       OTHER: {"id": OTHER, "name": "Accounts", "restrictions": {}}}
        self.calls, self.page_limit, self.fail = [], page_limit, {}

    def add(self, fid, name, parent, *, mime="application/octet-stream", drive=DRIVE, data=None, **extra):
        f = {"id": fid, "name": name, "mimeType": mime, "parents": [parent], "driveId": drive, "trashed": False,
             "modifiedTime": "2026-10-01T00:00:00Z", **extra}
        if data is not None:
            self.data[fid] = data
            f.setdefault("size", str(len(data)))
            f.setdefault("md5Checksum", hashlib.md5(data).hexdigest())
            f.setdefault("headRevisionId", "rev1")
        self.files[fid] = f
        return f

    def get(self, url, params=None, stream=False, timeout=None):
        params = dict(params or {})
        self.calls.append((url, params))
        if url in self.fail:
            return self.fail[url]
        if url == gd.ENDPOINTS["about"]:
            return Resp(body={"user": {"emailAddress": "projects@tenant.example"}})
        if url.startswith(gd.ENDPOINTS["drives"] + "/"):
            d = self.drives.get(url.rsplit("/", 1)[1])
            return Resp(body=d) if d else _err(404, "notFound")
        if url == gd.ENDPOINTS["files"]:
            assert params["corpora"] == "drive" and params["includeItemsFromAllDrives"] == "true"
            assert params["supportsAllDrives"] == "true" and params["driveId"] in self.drives
            if "list" in self.fail:
                return self.fail.pop("list")
            parents = set(re.findall(r"'([^']+)' in parents", params["q"]))
            kids = [f for f in self.files.values() if set(f["parents"]) & parents and f["driveId"] == params["driveId"]
                    and not f["trashed"]]
            start = int(params.get("pageToken") or 0)
            page = kids[start:start + self.page_limit]
            body = {"files": page}
            if start + self.page_limit < len(kids):
                body["nextPageToken"] = str(start + self.page_limit)
            return Resp(body=body)
        m = re.fullmatch(re.escape(gd.ENDPOINTS["files"]) + r"/([^/]+)(/export)?", url)
        if m:
            fid, export = m.group(1), m.group(2)
            if fid not in self.files:
                return _err(404, "notFound")
            if export:
                got = self.exports.get((fid, params["mimeType"]))
                if got is None:
                    return _err(403, "exportSizeLimitExceeded")
                return Resp(content=got)
            if params.get("alt") == "media":
                return Resp(content=self.data[fid])
            return Resp(body=self.files[fid])
        raise AssertionError(f"unexpected Drive call {url}")


def tree():
    d = FakeDrive()
    d.add("folderAAAAA1", "Propositions", DRIVE, mime=gd.FOLDER)
    d.add("folderBBBBB2", "Floor/plans", "folderAAAAA1", mime=gd.FOLDER)          # a "/" in a Drive name
    d.add("fileCCCCCC1", "plan.pdf", "folderBBBBB2", data=b"%PDF floor plan")
    d.add("fileDDDDDD2", "notes.txt", "folderAAAAA1", data=b"install notes")
    d.add("docEEEEEEE1", "Budget", "folderAAAAA1", mime="application/vnd.google-apps.spreadsheet", version="12")
    d.add("drawFFFFFF1", "Sketch", "folderAAAAA1", mime="application/vnd.google-apps.drawing", version="3")
    d.add("formGGGGGG1", "Sign-up", "folderAAAAA1", mime="application/vnd.google-apps.form")
    d.add("shortHHHHH1", "Elsewhere", "folderAAAAA1", mime=gd.SHORTCUT)
    d.add("lockIIIIII1", "locked.bin", "folderAAAAA1", data=b"x", capabilities={"canDownload": False})
    for i in range(4):
        d.add(f"deepJJJJJ{i:02d}", f"d{i}.txt", "folderBBBBB2", data=f"deep {i}".encode())
    d.add("otherKKKKK1", "secret.pdf", OTHER, drive=OTHER, data=b"another drive")       # IN another shared drive
    return d


def walk(source, folder):
    out, cursor = [], None
    for _ in range(100):
        got = source.page(folder, cursor)
        out.extend(got["entries"])
        cursor = got["cursor"]
        if not got["has_more"]:
            return out
    raise AssertionError("the walk never ended")


# ---- the walls ---------------------------------------------------------------------------------------------------

def test_THE_SHARED_DRIVES_ARE_MANDATORY():
    for drives in (None, [], [""], ["../x"]):
        with pytest.raises(ValueError):
            gd.DriveSource(FakeDrive(), drives=drives)


def test_THE_MODULE_NAMES_NO_ENDPOINT_BEYOND_ITS_ALLOW_LIST():
    text = open(gd.__file__, encoding="utf-8").read()
    named = set(re.findall(r"https://www\.googleapis\.com/[\w/.-]+", text))
    # the API base, the read-only Drive scope, and the hands' OWN cloud-platform scope (to sign keylessly) — no other
    assert named == {gd.API, gd.DRIVE_READONLY, "https://www.googleapis.com/auth/cloud-platform"}
    for verb in ("upload", "delete", "trash", "permissions", "copy", "update", "create", "revisions", "changes",
                 "batch"):
        assert verb not in json.dumps(gd.ENDPOINTS) + gd.EXPORT, verb
    assert set(gd.ENDPOINTS) == {"about", "drives", "files"}


def test_A_FOLDER_OUTSIDE_THE_LISTED_DRIVES_IS_NOT_FOUND():
    d = tree()
    d.add("mydriveLL01", "Mine", "rootOfMyDrive", mime=gd.FOLDER, drive=None)   # My Drive / shared with the account
    s = gd.DriveSource(d, drives=[DRIVE])
    for fid in ("mydriveLL01", "otherKKKKK1", "missingMM01"):
        with pytest.raises(src.NotFound):
            s.folder(fid)
    with pytest.raises(src.NotFound):
        s.page("mydriveLL01")


def test_A_LISTING_NEVER_YIELDS_ANOTHER_DRIVES_ITEM():
    class Leaky(FakeDrive):                     # a listing that (wrongly) returns another drive's item
        def get(self, url, params=None, **kw):
            r = super().get(url, params=params, **kw)
            if url == gd.ENDPOINTS["files"] and "folderAAAAA1" in (params or {}).get("q", ""):
                r._body["files"] = list(r._body["files"]) + [dict(self.files["otherKKKKK1"],
                                                                  parents=["folderAAAAA1"])]
            return r
    d = tree()
    leaky = Leaky()
    leaky.files, leaky.data, leaky.drives = d.files, d.data, d.drives
    names = {e["name"] for e in walk(gd.DriveSource(leaky, drives=[DRIVE]), "folderAAAAA1")}
    assert "secret.pdf" not in names


def test_A_FOLDER_KNOWS_ITS_PATH_AND_ANCESTORS():
    s = gd.DriveSource(tree(), drives=[DRIVE])
    f = s.folder("folderBBBBB2")
    assert f["path_display"] == "/Studio/Propositions/Floor∕plans"            # "/" in a name never invents a parent
    assert f["ancestors"] == [DRIVE, "folderAAAAA1"] and f["node"] == "folderBBBBB2"
    root = s.folder(DRIVE)
    assert (root["path_display"], root["ancestors"]) == ("/Studio", [])


def test_STATUS_SAYS_WHO_READS_AND_WHAT_EACH_DRIVE_ALLOWS():
    d = tree()
    d.drives[DRIVE]["restrictions"] = {"downloadRestriction": {"restrictedForReaders": True}}
    st = gd.DriveSource(d, drives=[DRIVE]).status()
    assert st["account"] == "projects@tenant.example"
    assert st["drives"] == [{"id": DRIVE, "name": "Studio", "viewers_can_download": False,
                             "restrictions": {"downloadRestriction": {"restrictedForReaders": True}}}]


# ---- the walk -------------------------------------------------------------------------------------------------------

def test_THE_WALK_IS_BREADTH_FIRST_THROUGH_PAGE_TOKENS_AND_RESUMES_FROM_ITS_CURSOR():
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    got = walk(s, "folderAAAAA1")
    names = sorted(e["name"] for e in got)
    assert "secret.pdf" not in names                                         # another drive is never listed
    assert {"plan.pdf", "notes.txt", "Budget.pdf", "Budget.xlsx", "Sketch.pdf", "d0.txt", "d3.txt"} <= set(names)
    plan = next(e for e in got if e["name"] == "plan.pdf")
    assert plan["path_display"] == "/Studio/Propositions/Floor∕plans/plan.pdf" and plan["parent"] == "folderBBBBB2"
    # resumable: a fresh source carries on from a saved cursor
    first = s.page("folderAAAAA1")
    fresh = gd.DriveSource(d, drives=[DRIVE])
    rest = walk_from(fresh, "folderAAAAA1", first["cursor"])
    assert sorted(e["id"] + (e["export"] or "") for e in first["entries"] + rest) == \
        sorted(e["id"] + (e["export"] or "") for e in got)


def walk_from(source, folder, cursor):
    out = []
    while True:
        got = source.page(folder, cursor)
        out.extend(got["entries"])
        cursor = got["cursor"]
        if not got["has_more"]:
            return out


def test_A_PAGE_LISTS_MANY_PARENTS_AT_ONCE():
    d = FakeDrive(page_limit=1000)
    d.add("topNNNNNNN1", "Top", DRIVE, mime=gd.FOLDER)
    for i in range(120):
        d.add(f"subOOOOOO{i:03d}", f"s{i}", "topNNNNNNN1", mime=gd.FOLDER)
    s = gd.DriveSource(d, drives=[DRIVE])
    walk(s, "topNNNNNNN1")
    lists = [p for u, p in d.calls if u == gd.ENDPOINTS["files"]]
    assert max(p["q"].count(" in parents") for p in lists) == gd.PARENTS_PER_PAGE
    assert len(lists) == 1 + -(-120 // gd.PARENTS_PER_PAGE)                  # the top, then 50 parents a page


def test_WHAT_EACH_KIND_OF_ITEM_BECOMES():
    s = gd.DriveSource(tree(), drives=[DRIVE])
    got = {(e["name"], e["export"]): e for e in walk(s, "folderAAAAA1")}
    assert got[("Budget.pdf", "pdf")]["size"] is None and got[("Budget.xlsx", "xlsx")]["rev"] == "12"
    assert got[("Sketch.pdf", "pdf")] and ("Sketch.docx", "docx") not in got
    assert "Form" in got[("Sign-up", None)]["skip"] or "form" in got[("Sign-up", None)]["skip"]
    assert "shortcut" in got[("Elsewhere", None)]["skip"]
    assert "download" in got[("locked.bin", None)]["skip"]
    plan = got[("plan.pdf", None)]
    assert plan["checksum"]["kind"] == "md5" and plan["rev"] == "rev1" and plan["size"] == len(b"%PDF floor plan")


def test_A_DROPPED_PAGE_TOKEN_IS_A_CURSOR_RESET_AND_THROTTLING_AN_OUTAGE():
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    d.fail["list"] = _err(400, "invalid", "pageToken")
    with pytest.raises(src.CursorReset):
        s.page("folderAAAAA1")
    for resp in (_err(403, "userRateLimitExceeded"), _err(403, "rateLimitExceeded"), _err(429, "")):
        d.fail["list"] = resp
        with pytest.raises(src.Throttled):
            s.page("folderAAAAA1")
    d.fail["list"] = Resp(503)
    with pytest.raises(src.SourceError) as e:
        s.page("folderAAAAA1")
    assert not isinstance(e.value, src.ITEM_FAULTS)


# ---- bytes ---------------------------------------------------------------------------------------------------------

def _row(s, name):
    return next(e for e in walk(s, "folderAAAAA1") if e["name"] == name)


def test_A_FILE_STREAMS_AND_ITS_CHECKSUM_IS_DRIVES():
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    with s.open(_row(s, "plan.pdf")) as f:
        assert f.read(-1) == b"%PDF floor plan"
    d.data["fileCCCCCC1"] = b"%PDF floor plaX"                               # not the bytes Drive described
    with pytest.raises(src.Mismatch):
        s.open(_row(s, "plan.pdf")).read(-1)


def test_SHA256_IS_PREFERRED_WHEN_DRIVE_GIVES_IT():
    d = tree()
    d.files["fileDDDDDD2"]["sha256Checksum"] = hashlib.sha256(b"install notes").hexdigest()
    s = gd.DriveSource(d, drives=[DRIVE])
    row = _row(s, "notes.txt")
    assert row["checksum"]["kind"] == "sha256"
    assert s.open(row).read(-1) == b"install notes"


def test_A_DOC_EXPORTS_AND_ITS_CAP_IS_A_SKIP():
    d = tree()
    d.exports[("docEEEEEEE1", "application/pdf")] = b"%PDF the budget"
    s = gd.DriveSource(d, drives=[DRIVE])
    rows = {e["export"]: e for e in walk(s, "folderAAAAA1") if e["id"] == "docEEEEEEE1"}
    assert s.open(rows["pdf"]).read(-1) == b"%PDF the budget"                 # no checksum to hold it to
    with pytest.raises(src.Skip):                                            # xlsx: over Google's 10 MB
        s.open(rows["xlsx"])


def test_A_FILE_EDITED_AFTER_LISTING_IS_REFRESHED_NOT_FAILED():
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    row = _row(s, "notes.txt")
    assert s.refresh(row) is None                                           # unchanged
    d.data["fileDDDDDD2"] = b"install notes, edited"
    d.files["fileDDDDDD2"].update(headRevisionId="rev2", size=str(len(d.data["fileDDDDDD2"])),
                                  md5Checksum=hashlib.md5(d.data["fileDDDDDD2"]).hexdigest())
    new = s.refresh(row)
    assert new == {"rev": "rev2", "checksum": {"kind": "md5", "value": d.files["fileDDDDDD2"]["md5Checksum"]},
                   "size": len(d.data["fileDDDDDD2"]), "modified": d.files["fileDDDDDD2"]["modifiedTime"]}
    assert s.open({**row, **new}).read(-1) == b"install notes, edited"


def test_A_CALL_THAT_FAILS_NEVER_CARRIES_ITS_TEXT():
    class Boom(FakeDrive):
        def get(self, url, **kw):
            raise RuntimeError("Authorization: Bearer ya29.SECRET")
    with pytest.raises(src.SourceError) as e:
        gd.DriveSource(Boom(), drives=[DRIVE]).status()
    assert "SECRET" not in str(e.value) and "ya29" not in str(e.value)


# ---- the G2 review --------------------------------------------------------------------------------------------------

def test_A_LOCKED_DOC_IS_SKIPPED_NOT_EXPORTED():
    d = tree()
    d.add("lockdocNN01", "Locked budget", "folderAAAAA1", mime="application/vnd.google-apps.spreadsheet",
          version="4", capabilities={"canDownload": False})
    rows = [e for e in walk(gd.DriveSource(d, drives=[DRIVE]), "folderAAAAA1") if e["id"] == "lockdocNN01"]
    assert len(rows) == 1 and "download" in rows[0]["skip"] and rows[0]["export"] is None


@pytest.mark.parametrize("reason", ["dailyLimitExceeded", "domainPolicy", "insufficientPermissions"])
def test_AN_ACCOUNT_WIDE_403_IS_AN_OUTAGE_NOT_THE_ITEMS_FAULT(reason):
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    row = _row(s, "notes.txt")
    d.fail[f"{gd.ENDPOINTS['files']}/fileDDDDDD2"] = _err(403, reason)
    with pytest.raises(src.SourceError) as e:
        s.open(row)
    assert not isinstance(e.value, src.ITEM_FAULTS)


def test_A_FILE_403_THAT_IS_ITS_OWN_IS_REFUSED():
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    row = _row(s, "notes.txt")
    d.fail[f"{gd.ENDPOINTS['files']}/fileDDDDDD2"] = _err(403, "cannotDownloadFile")
    with pytest.raises(src.Refused):
        s.open(row)


@pytest.mark.parametrize("bad", ["../../oauth2/v3/userinfo", "a'b", "x/y", ""])
def test_NO_ID_LEAVES_THE_ALLOW_LISTED_URLS(bad):
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    for call in (lambda: s.folder(bad), lambda: s.open({"id": bad}), lambda: s.refresh({"id": bad})):
        with pytest.raises(src.NotFound):
            call()
    assert all(".." not in u and "'" not in u for u, _p in d.calls)


def test_A_TAMPERED_CURSOR_RESTARTS_NEVER_QUERIES():
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    bad = json.dumps({"queue": [["x' or 'y", "/x"]], "batch": [], "token": None})
    with pytest.raises(src.CursorReset):
        s.page("folderAAAAA1", bad)


def test_A_FILE_OF_ANOTHER_SIZE_IS_REFUSED_EVEN_WITH_ITS_CHECKSUM():
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    row = dict(_row(s, "notes.txt"), size=999)
    with pytest.raises(src.Mismatch):
        s.open(row).read(-1)


def test_A_TRASHED_FOLDER_IS_NOT_FOUND_AND_LISTINGS_ASK_FOR_NO_TRASH():
    d = tree()
    d.files["folderAAAAA1"]["trashed"] = True
    s = gd.DriveSource(d, drives=[DRIVE])
    with pytest.raises(src.NotFound):
        s.folder("folderAAAAA1")
    d.files["folderAAAAA1"]["trashed"] = False
    walk(s, "folderAAAAA1")
    assert all("trashed=false" in p["q"] for u, p in d.calls if u == gd.ENDPOINTS["files"])


def test_RESUMING_FROM_A_CURSOR_STILL_CHECKS_THE_DRIVE():
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    cursor = s.page("folderAAAAA1")["cursor"]
    d.files["folderAAAAA1"]["driveId"] = OTHER                             # moved out of the listed drive
    with pytest.raises(src.NotFound):
        s.page("folderAAAAA1", cursor)


def test_A_REFUSED_DOWNLOAD_CLOSES_ITS_RESPONSE():
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    row = _row(s, "notes.txt")
    refused = _err(403, "cannotDownloadFile")
    d.fail[f"{gd.ENDPOINTS['files']}/fileDDDDDD2"] = refused
    with pytest.raises(src.Refused):
        s.open(row)
    assert refused.closed


def test_A_FILES_DOWNLOAD_QUOTA_IS_THROTTLING_NOT_A_TRY():
    d = tree()
    s = gd.DriveSource(d, drives=[DRIVE])
    row = _row(s, "notes.txt")
    d.fail[f"{gd.ENDPOINTS['files']}/fileDDDDDD2"] = _err(403, "downloadQuotaExceeded")
    with pytest.raises(src.Throttled):
        s.open(row)
