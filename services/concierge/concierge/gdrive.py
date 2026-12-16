"""Reading the organization's Google Drive shared drives — read-only, for copying folders into projects
(docs/project-concierge-build-plan.md Part 12b·B–D). A `sources.Source`.

The hands read Drive as ONE Workspace account (`projects@tenant.example`, a Viewer of the drives to import) by the same
keyless domain-wide delegation they use for the tenant's mail, with the scope `drive.readonly`. The walls, each a test:

  * the drive allow-list is MANDATORY: a folder or file whose `driveId` is not one of the listed shared drives — My
    Drive, something shared with the account, a domain-shared file — is never seen (NotFound);
  * the module can name only the endpoints in `ENDPOINTS` — nothing that writes, moves, shares or trashes;
  * a file's bytes are checked against Drive's `sha256Checksum` (else `md5Checksum`) and its size as they stream;
  * throttling (403 rateLimitExceeded / userRateLimitExceeded, 429) and 5xx are outages, never the item's fault.

Drive cannot list a tree in one call: `page()` walks breadth-first, up to `PARENTS_PER_PAGE` folders at a time, the
walk's queue carried in the cursor (JSON). A Google Doc, Sheet or Slides file is TWO rows — a PDF and an Office file,
each exported (`files.export`, capped by Google at 10 MB: over it, the row is skipped); a Drawing is one PDF; every other
Google type, a shortcut, or a file the account may not download is skipped with the reason.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Optional, Protocol

from . import sources as src

API = "https://www.googleapis.com/drive/v3"
ENDPOINTS = {                                            # the ONLY Drive URLs the hands may call
    "about": API + "/about",
    "drives": API + "/drives",                           # drives.list, and drives.get as /drives/<id>
    "files": API + "/files",                             # files.list, files.get (/files/<id>, alt=media)
}
EXPORT = "/export"                                       # files.export, as /files/<id>/export
DRIVE_READONLY = "https://www.googleapis.com/auth/drive.readonly"
PARENTS_PER_PAGE = 50
PAGE_SIZE = 1000
MAX_DEPTH = 100
FOLDER = "application/vnd.google-apps.folder"
SHORTCUT = "application/vnd.google-apps.shortcut"
EXPORTS = {                                              # Google type → [(format, extension, mime)]
    "application/vnd.google-apps.document": [
        ("pdf", "pdf", "application/pdf"),
        ("docx", "docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")],
    "application/vnd.google-apps.spreadsheet": [
        ("pdf", "pdf", "application/pdf"),
        ("xlsx", "xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")],
    "application/vnd.google-apps.presentation": [
        ("pdf", "pdf", "application/pdf"),
        ("pptx", "pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation")],
    "application/vnd.google-apps.drawing": [("pdf", "pdf", "application/pdf")],
}
FILE_FIELDS = ("id,name,mimeType,parents,driveId,size,md5Checksum,sha256Checksum,headRevisionId,version,"
               "modifiedTime,trashed,capabilities/canDownload")
THROTTLED = ("rateLimitExceeded", "userRateLimitExceeded", "downloadQuotaExceeded")
# a 403 that is about the ACCOUNT, not the item: an outage (no try), never the file's fault
ACCOUNT_WIDE = ("dailyLimitExceeded", "dailyLimitExceededUnreg", "quotaExceeded", "domainPolicy",
                "insufficientPermissions", "authError", "accessNotConfigured")


class Http(Protocol):
    """`requests`-shaped: `get(url, params=…, stream=…, timeout=…)` → `status_code`, `json()`, `iter_content(n)`,
    `close()`."""

    def get(self, url: str, **kw): ...


def _reason(r) -> tuple:
    """(reason, location) of Drive's first error, or ("", "")."""
    try:
        errs = ((r.json() or {}).get("error") or {}).get("errors") or []
        first = errs[0] or {} if errs else {}
        return str(first.get("reason") or ""), str(first.get("location") or "")
    except Exception:  # noqa: BLE001 — a body that is not JSON says nothing useful
        return "", ""


def _raise_for(r, what: str) -> None:
    """A non-200 answer as the error the step tells apart. The message names the call and status, never a token."""
    code, (why, where) = r.status_code, _reason(r)
    if code == 429 or (code == 403 and why in THROTTLED):
        raise src.Throttled(f"drive {what}: throttled ({why or code})")
    if code == 404:
        raise src.NotFound(f"drive {what}: not found")
    if code == 403 and why in ACCOUNT_WIDE:
        raise src.SourceError(f"drive {what}: the account is refused ({why})")
    if code == 403 and why == "exportSizeLimitExceeded":
        raise src.Skip("Google exports at most 10 MB of a document; this one is larger")
    if code == 403:
        raise src.Refused(f"drive {what}: refused ({why or 403})")
    if code == 400 and where == "pageToken":
        raise src.CursorReset("drive dropped the listing's page token")
    raise src.SourceError(f"drive {what} answered {code}{(' ' + why) if why else ''}")


def _body(r) -> dict:
    try:
        return r.json() or {}
    except Exception:  # noqa: BLE001
        return {}


class DriveStream:
    """One item's bytes as a stream (`read(n)`), checked at its end against the row's checksum and size when the row
    has them — an export has neither (Google gives none), and its blake3 is what is recorded. A binary file Drive
    gives no checksum for is held to its size alone."""

    def __init__(self, response, row: dict):
        self._resp, self._chunks = response, response.iter_content(1024 * 1024)
        self._row, self._buf, self._done, self.size = row, b"", False, 0
        ck = row.get("checksum") or {}
        self._kind, self._want = ck.get("kind"), ck.get("value")
        self._hash = hashlib.sha256() if self._kind == "sha256" else hashlib.md5() if self._kind == "md5" else None

    def read(self, n: int = -1) -> bytes:
        while not self._done and (n < 0 or len(self._buf) < n):
            try:
                chunk = next(self._chunks)
            except StopIteration:
                self._finish()
                break
            except Exception as e:                       # a connection dropped mid-file: the type, never the text
                raise src.SourceError(f"the download broke off: {type(e).__name__}") from e
            if chunk:
                if self._hash is not None:
                    self._hash.update(chunk)
                self.size += len(chunk)
                self._buf += chunk
        if n < 0:
            out, self._buf = self._buf, b""
        else:
            out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _finish(self) -> None:
        self._done = True
        if self._hash is not None and self._hash.hexdigest() != self._want:
            raise src.Mismatch(f"{self._row.get('path_display')}: the bytes do not match Drive's {self._kind}")
        if self._row.get("size") is not None and int(self._row["size"]) != self.size:
            raise src.Mismatch(f"{self._row.get('path_display')}: {self.size} bytes, Drive said {self._row['size']}")

    def close(self) -> None:
        self._resp.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class DriveSource:
    """The read-only Drive client over named shared drives. `drives` is the mandatory allow-list of shared-drive ids;
    `account` is who the hands read as (for status only — the session itself is bound to it)."""

    name = "gdrive"

    def __init__(self, http: Http, *, drives, account: str = ""):
        listed = [d for d in (drives or []) if isinstance(d, str) and d.strip()]
        if not listed:
            raise ValueError("the Drive source needs the shared drives it may read (CONCIERGE_GDRIVE_DRIVES)")
        if any(not self.valid_id(d) for d in listed):
            raise ValueError("a shared drive id is letters, digits, '-' and '_'")
        self._http, self.drives, self.account = http, tuple(dict.fromkeys(listed)), account
        self._drive_names: dict = {}

    @staticmethod
    def valid_id(text) -> bool:
        return isinstance(text, str) and re.fullmatch(r"[A-Za-z0-9_-]{10,128}", text) is not None

    # -- calls (every one through `_get`, every URL from ENDPOINTS) -----------------------------------------------

    def _get(self, url: str, what: str, *, stream: bool = False, **params):
        params.setdefault("supportsAllDrives", "true")
        try:
            r = self._http.get(url, params=params, stream=stream, timeout=300 if stream else 120)
        except src.SourceError:
            raise
        except Exception as e:
            raise src.SourceError(f"drive {what} failed: {type(e).__name__}") from e
        if r.status_code != 200:
            try:
                _raise_for(r, what)
            finally:
                if stream:
                    r.close()
        return r

    def _id(self, value: str) -> str:
        """Every id that goes into a URL or a query is one Drive could have made — never `..`, a quote or a slash."""
        if not self.valid_id(value):
            raise src.NotFound("not a Drive id")
        return value

    def _file(self, file_id: str, fields: str = FILE_FIELDS) -> dict:
        self._id(file_id)
        return _body(self._get(f"{ENDPOINTS['files']}/{file_id}", "get", fields=fields))

    def _drive(self, drive_id: str) -> dict:
        self._id(drive_id)
        got = _body(self._get(f"{ENDPOINTS['drives']}/{drive_id}", "drives.get", fields="id,name,restrictions"))
        self._drive_names[drive_id] = str(got.get("name") or drive_id)
        return got

    def _drive_name(self, drive_id: str) -> str:
        if drive_id not in self._drive_names:
            self._drive(drive_id)
        return self._drive_names[drive_id]

    # -- the Source protocol ----------------------------------------------------------------------------------

    def status(self) -> dict:
        about = _body(self._get(ENDPOINTS["about"], "about", fields="user(emailAddress,displayName)"))
        drives = []
        for d in self.drives:
            got = self._drive(d)
            r = got.get("restrictions") or {}
            drives.append({"id": d, "name": got.get("name"),
                           "viewers_can_download": not (r.get("downloadRestriction") or {}).get(
                               "restrictedForReaders", False) and not r.get("copyRequiresWriterPermission", False),
                           "restrictions": r})
        return {"account": (about.get("user") or {}).get("emailAddress") or self.account, "drives": drives}

    def survey_roots(self) -> list:
        return list(self.drives)

    def folder(self, folder_id: str) -> dict:
        """A listed shared drive's root, or a folder inside one: its node (its id), the path of names from the drive
        root, and its ancestors' ids (root first). Anything outside the listed drives is NotFound."""
        if folder_id in self.drives:
            return {".tag": "folder", "id": folder_id, "node": folder_id, "path_lower": "/" +
                    self._drive_name(folder_id).replace("/", "∕").lower(),
                    "path_display": "/" + self._drive_name(folder_id).replace("/", "∕"), "ancestors": []}
        f = self._file(folder_id)
        if f.get("driveId") not in self.drives or f.get("trashed"):
            raise src.NotFound("not in a shared drive the hands may read")
        names, ancestors, parent = [str(f.get("name") or folder_id)], [], (f.get("parents") or [None])[0]
        for _ in range(MAX_DEPTH):
            if parent is None:
                raise src.NotFound("a folder with no way to its shared drive")
            if parent == f["driveId"]:
                names.append(self._drive_name(parent))
                ancestors.insert(0, parent)
                break
            p = self._file(parent, "id,name,parents,driveId")
            names.append(str(p.get("name") or parent))
            ancestors.insert(0, parent)
            parent = (p.get("parents") or [None])[0]
        else:
            raise src.SourceError("a folder deeper than any shared drive allows")
        display = "/" + "/".join(n.replace("/", "∕") for n in reversed(names))
        return {".tag": "folder" if f.get("mimeType") == FOLDER else "file", "id": folder_id, "node": folder_id,
                "path_lower": display.lower(), "path_display": display, "ancestors": ancestors}

    def page(self, folder_id: str, cursor: Optional[str] = None) -> dict:
        """One page of the breadth-first walk below `folder_id`: the children of up to PARENTS_PER_PAGE folders.
        The cursor (JSON) carries the queue of folders still to list, the page token and the batch it belongs to."""
        if cursor:
            st = json.loads(cursor)
            if any(not self.valid_id(fid) for fid, _p in st["queue"] + st["batch"]):
                raise src.CursorReset("a listing cursor with a malformed folder id: the listing starts over")
        else:
            top = self.folder(folder_id)
            st = {"queue": [[folder_id, top["path_display"]]], "batch": [], "token": None}
        if not st["batch"]:
            st["batch"], st["queue"] = st["queue"][:PARENTS_PER_PAGE], st["queue"][PARENTS_PER_PAGE:]
            st["token"] = None
        if not st["batch"]:
            return {"entries": [], "cursor": json.dumps(st), "has_more": False}
        paths = dict((fid, path) for fid, path in st["batch"])
        drive = self._drive_of(folder_id)
        q = "(" + " or ".join(f"'{fid}' in parents" for fid in paths) + ") and trashed=false"
        params = {"q": q, "corpora": "drive", "driveId": drive, "includeItemsFromAllDrives": "true",
                  "pageSize": PAGE_SIZE, "fields": f"nextPageToken,files({FILE_FIELDS})"}
        if st["token"]:
            params["pageToken"] = st["token"]
        got = _body(self._get(ENDPOINTS["files"], "list", **params))
        entries = []
        for f in got.get("files") or []:
            parent = next((p for p in f.get("parents") or [] if p in paths), None)
            if parent is None or f.get("driveId") not in self.drives:
                continue
            entries.extend(self._entries(f, parent, paths[parent], st))
        st["token"] = got.get("nextPageToken")
        if not st["token"]:
            st["batch"] = []
        return {"entries": entries, "cursor": json.dumps(st), "has_more": bool(st["token"] or st["queue"])}

    def _drive_of(self, folder_id: str) -> str:
        if folder_id in self.drives:
            return folder_id
        f = self._file(folder_id, "id,driveId")
        if f.get("driveId") not in self.drives:
            raise src.NotFound("not in a shared drive the hands may read")
        return f["driveId"]

    def _entries(self, f: dict, parent: str, parent_path: str, st: dict) -> list:
        name = str(f.get("name") or f["id"])
        display = f"{parent_path}/{name.replace('/', '∕')}"
        mime, common = f.get("mimeType") or "", {"node": f["id"], "parent": parent, "modified": f.get("modifiedTime")}
        if mime == FOLDER:
            st["queue"].append([f["id"], display])
            return [src.entry(tag="folder", id=f["id"], name=name, path_display=display, **common)]
        if (f.get("capabilities") or {}).get("canDownload") is False:          # before ANY copy, export or not
            return [src.entry(tag="file", id=f["id"], name=name, path_display=display,
                              rev=str(f.get("version") or f.get("headRevisionId") or ""),
                              skip="the shared drive does not let its Viewers download this file", **common)]
        if mime in EXPORTS:
            return [src.entry(tag="file", id=f["id"], name=f"{name}.{ext}", path_display=f"{display}.{ext}",
                              rev=str(f.get("version") or ""), export=fmt, **common)
                    for fmt, ext, _m in EXPORTS[mime]]
        skip = None
        if mime == SHORTCUT:
            skip = "a shortcut points elsewhere; its target is copied where it lives"
        elif mime.startswith("application/vnd.google-apps."):
            skip = f"a Google {mime.rsplit('.', 1)[-1]} has no file to copy"
        checksum = ({"kind": "sha256", "value": f["sha256Checksum"]} if f.get("sha256Checksum") else
                    {"kind": "md5", "value": f["md5Checksum"]} if f.get("md5Checksum") else None)
        return [src.entry(tag="file", id=f["id"], name=name, path_display=display,
                          rev=str(f.get("headRevisionId") or ""),
                          size=int(f["size"]) if f.get("size") is not None else None, checksum=checksum, skip=skip,
                          **common)]

    def refresh(self, row: dict):
        """The file as Drive has it NOW, when its revision moved since it was listed:
        `{rev, checksum, size, modified}`."""
        if row.get("export"):
            return None
        f = self._file(row["id"], "id,headRevisionId,md5Checksum,sha256Checksum,size,modifiedTime")  # checks the id
        rev = str(f.get("headRevisionId") or "")
        if not rev or rev == row.get("rev"):
            return None
        checksum = ({"kind": "sha256", "value": f["sha256Checksum"]} if f.get("sha256Checksum") else
                    {"kind": "md5", "value": f["md5Checksum"]} if f.get("md5Checksum") else None)
        return {"rev": rev, "checksum": checksum, "size": int(f["size"]) if f.get("size") is not None else None,
                "modified": f.get("modifiedTime")}

    def open(self, row: dict) -> DriveStream:
        """The row's bytes: the file itself (`files.get alt=media`), or one export of a Google document. Rows come only
        from this source's own checked listing, so `open` checks the id's shape, not its drive again (a call a file)."""
        self._id(row["id"])
        if row.get("export"):
            mime = next((m for fmt, _e, m in sum(EXPORTS.values(), []) if fmt == row["export"]), None)
            if mime is None:
                raise src.Refused(f"no export as {row['export']}")
            r = self._get(f"{ENDPOINTS['files']}/{row['id']}{EXPORT}", "export", stream=True, mimeType=mime)
        else:
            r = self._get(f"{ENDPOINTS['files']}/{row['id']}", "download", stream=True, alt="media")
        return DriveStream(r, row)


class DriveLive:  # pragma: no cover — the live transport
    """An authorised session as `account`, by domain-wide delegation, signed keylessly by the hands' own service
    account (the GmailReader pattern) — `drive.readonly` only."""

    def __init__(self, account: str, service_account: str):
        import google.auth
        from google.auth import iam
        from google.auth.transport.requests import AuthorizedSession, Request
        from google.oauth2 import service_account as sa

        source, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        signer = iam.Signer(Request(), source, service_account)
        creds = sa.Credentials(signer, service_account, "https://oauth2.googleapis.com/token",
                               scopes=[DRIVE_READONLY], subject=account)
        self._s = AuthorizedSession(creds)

    def get(self, url: str, **kw):
        return self._s.get(url, **kw)
