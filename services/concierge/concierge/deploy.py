"""Cold-start wiring — the hands over a live deployment. Uvicorn serves `--factory concierge.deploy:live_app`.

The hands are the concierge's existing seat (`projects-agent--<addr8>`): listener on every project book they
serve, actant on the directory databook, holding those books' keys in a keyring. Nothing secret is in the
image; all of it comes from Secret Manager at boot.

Env:
  MNEM_RPC, MNEM_OPERATOR_MNEMONIC, MNEM_CLOUD_STORE_REF, MNEM_INDEX_URL, MNEM_KEYRING_PATH,
  MNEM_INDEX_DB, MNEM_STORE_DIR       — as the drive (`services/mnembyte/mnembyte/deploy.py`)
  CONCIERGE_BOOKS      JSON [{"uuid", "channel"}] — the ONLY project books served (read as context/environment)
  CONCIERGE_DIRECTORY  JSON {"uuid", "channel", "genesis"} — the directory databook (the only book written)
  CONCIERGE_TOKEN      ≥32 characters — the bearer the routine's environment injects
  CONCIERGE_CACHE_BUCKET  the snapshot/environment cache bucket
  CONCIERGE_WORK_DIR   where the shallow worktrees cache (default /tmp/concierge)
  CONCIERGE_MAIL_FROM  the tenant mailbox `/mail/reply` sends as (e.g. projects@tenant.example); unset → no mail
  CONCIERGE_MAIL_NOTIFY  the custodian's notify address — the one recipient that needs no actant
  CONCIERGE_MAIL_SA    the service account that signs its own domain-wide-delegation JWT (it needs Token
                       Creator on itself; the Workspace admin authorises its client id for gmail.send)
  CONCIERGE_DRIVE_BASE   the drive's https base (e.g. https://mnembyte.example.org); unset → no /drive/links
  CONCIERGE_DRIVE_TOKEN  the drive's API token, from Secret Manager (mnembyte-api-token) — never the routine's
  CONCIERGE_MAIL_READ    1 → `/mail/archive` reads the mailbox (gmail.readonly, same service account, same keyless
                         signing; the Workspace admin authorises the scope); unset → the route answers 503
  CONCIERGE_MAIL_BOX     1 → the hands work the mailbox themselves — GET /mail/inbox, GET /mail/search, GET /mail/thread/<id>,
                         POST /mail/labels, POST /mail/draft — so the tenant's routine needs NO Gmail connector
                         (gmail.modify, same service account, same keyless signing; the Workspace admin adds
                         https://www.googleapis.com/auth/gmail.modify to the SA's client id); needs
                         CONCIERGE_MAIL_FROM and CONCIERGE_MAIL_SA; unset → those routes answer 503
  DROPBOX_APP_KEY / DROPBOX_APP_SECRET / DROPBOX_REFRESH_TOKEN  the read-only Dropbox app (Part 12), from Secret
                         Manager (`ops/dropbox-authorize.py` writes them); all three or none (none → no "dropbox" source)
  CONCIERGE_DROPBOX_NAMESPACE  optional: a team-space namespace id the linked account can see
  CONCIERGE_GDRIVE_AS    the Workspace account the hands read Google Drive as (projects@tenant.example), by domain-wide
                         delegation with drive.readonly (the admin adds that scope to the SA's client id)
  CONCIERGE_GDRIVE_DRIVES  comma-separated shared-drive ids it may read — MANDATORY with the account: the drive
                         allow-list (the account is a Viewer of exactly these)
  CONCIERGE_IMPORT_STEP_TOKEN  optional: the bearer the scheduler holds — it opens POST /imports/step and nothing
                         else (Secret Manager `concierge-import-step-token`; never the hands' own bearer)
  CONCIERGE_TEAM_BOOKS   JSON [{"uuid", "channel", "team"}] — the TEAM books project folders live in (Part 8 P1),
                         written as the seat; optional (unset → the /projects routes answer 404)
  CONCIERGE_FOLDERS      JSON [{"uuid", "channel", "folder"}] — the concierge's OWN folder in each databook it issues
                         upload links into (docs/concierge-cloud-build-plan.md C8; OAR /archive/uploads/concierge);
                         a databook without one gets no upload link. A team-book project's is derived from its folder.
  CONCIERGE_TENANT       the tenant's short name (e.g. mummai) — shown by GET /tenant (C9); optional
  CONCIERGE_CUSTODIAN    the custodian's name as the concierge addresses them (e.g. the operator); optional
  CONCIERGE_SUBJECT_LABEL  a short lower-case label (e.g. acme) the hands put at the front of the subject of
                         every concierge mail they send or draft, as `[<label>] …` (the morning chapter, /mail/reply,
                         /mail/draft) — tells one tenant's mail from another's in a shared inbox; optional
  CONCIERGE_DIRECTORY_CODEBOOK  JSON {"uuid", "channel"} — the directory CODEBOOK (directory.yaml, PROCESSING.md,
                         templates: the tenant's contract, read by every run through /environment); it must be one
                         of CONCIERGE_BOOKS; optional
  CONCIERGE_TIMEZONE     the tenant's IANA time zone (e.g. Asia/Kolkata; default UTC) — the morning chapter's day
  CONCIERGE_MORNING_HOUR the local hour (0–23, default 7) from which the morning chapter is due
                         (both are DEFAULTS since K1: a filed chores record's schedule wins — no redeploy)
  CONCIERGE_CHORES_TOKEN optional: the bearer the custodian toolbox holds to make the custodian's change to the chores —
                         it opens POST /chores and nothing else (never the hands' own or the step's); unset → 503
  CONCIERGE_RESIDENTS_SETTINGS_TOKEN  optional: the bearer the custodian toolbox holds to fulfil an APPROVED
                         residents settings request — it opens GET/POST /residents/settings and nothing else; unset → 503
  CONCIERGE_RESIDENTS_BOOKS_NAMESPACE  optional (NS7): the namespace path a residents set's common book is made in
                         (`/residents`); carried on each GET /residents/jobs/pending-books entry for the custodian's
                         create_book. Unset → `namespace: null` there, which NS1b will refuse — set it before NS1b
  CONCIERGE_RESIDENTS_TOKEN  optional: the residents PORTAL's bearer — it opens the portal's residents routes
                         (/rights, /invite, /invite/accept, /jobs…, /mail/signin-code; /residents/lookup is gone, Q20) and nothing
                         else. ONE Secret Manager secret, `residents-hands-token`, which the portal also reads by name
                         (residents.platform, R12a) — so the two can never drift; unset → 503
  CONCIERGE_RESIDENTS_INVITE_SECRET  optional: the HMAC secret invite links are signed with; it never leaves the
                         hands (so the portal cannot mint an invite); unset → invitations answer 503
  CONCIERGE_RESIDENTS_LINK_SECRET  optional: the HMAC secret JOB links in job mail are signed with (scope
                         `residents-job`, R6); never the invite secret or a bearer (Secret Manager
                         `residents-link-secret`). The portal, when wired, may hold it to VERIFY a link — a job link is
                         not a login (it only routes the person to sign-in, then the job), so holding it opens nothing.
                         Unset → no job mail is queued (the jobs themselves still work)
  (every one of these is at least 32 characters and distinct from every other secret the hands hold)

IDLE HANDS. Hands deployed before their directory databook and project books exist (a fresh tenant: the
service is stood up first, the books are created by the custodian after) start IDLE instead of crashing:
when CONCIERGE_DIRECTORY is unset or CONCIERGE_BOOKS is unset/empty, `live_app` serves `idle_app` —
`GET /health` answers OK with `idle: true` and the missing setting NAMES, `GET /tenant` (the hands' bearer)
answers the tenant config it has plus `missing`, and every other route answers 503 "not configured yet:
<setting>". Nothing live (seat, chain, buckets) is touched while idle. A setting that is SET but malformed
still refuses to start, as before: idle is for "not yet", never for "wrong".
"""
from __future__ import annotations

import json
from typing import Optional
from uuid import UUID
import os
import threading

from fastapi import Request          # resolved by name: route annotations are strings here (__future__)

from .app import create_app
from .books import DirectoryHand, ProjectHand, ReadBook, WorkHand
from .parts import GcsParts


def parse_books(raw: str) -> set:
    rows = json.loads(raw or "[]")
    if not isinstance(rows, list) or not rows:
        raise ValueError("CONCIERGE_BOOKS is a non-empty JSON list of {uuid, channel}")
    out = set()
    for r in rows:
        uuid, channel = str(r["uuid"]), int(r["channel"])
        if not uuid or channel <= 0:
            raise ValueError(f"bad book coords {r!r}")
        out.add((uuid, channel))
    return out


def check_config(books: set, directory: dict) -> None:
    """The concierge's memory is never served as a project book: `/context` on the directory databook
    would hand every actant's notes to whoever holds the bearer (the #801 gate)."""
    for k in ("uuid", "channel", "genesis"):
        if not directory.get(k):
            raise ValueError(f"CONCIERGE_DIRECTORY needs {k}")
    if (str(directory["uuid"]), int(directory["channel"])) in books:
        raise ValueError("CONCIERGE_BOOKS must not include the directory databook")


def parse_concierge_folders(raw: str, directory: dict) -> dict:
    """`{(uuid, channel): folder}` from CONCIERGE_FOLDERS — never the directory book, one folder per book, each a
    url-friendly absolute path (the drive refuses any other spelling)."""
    from content.record_dest import folder_base
    rows = json.loads(raw or "[]")
    if not isinstance(rows, list):
        raise ValueError("CONCIERGE_FOLDERS is a JSON list of {uuid, channel, folder}")
    out: dict = {}
    for r in rows:
        uuid, channel, folder = str(r["uuid"]), int(r["channel"]), str(r["folder"])
        if (uuid, channel) == (str(directory["uuid"]), int(directory["channel"])):
            raise ValueError("the directory book has no concierge folder")
        if (uuid, channel) in out:
            raise ValueError(f"concierge folder for {uuid}:{channel} listed twice")
        if not folder.startswith("/") or folder_base(folder) != folder.rstrip("/"):
            raise ValueError(f"the concierge folder {folder!r} is not a url-friendly absolute path")
        out[(uuid, channel)] = folder.rstrip("/")
    return out


def parse_team_books(raw: str, directory: dict) -> dict:
    """`{(uuid, channel): team}` from CONCIERGE_TEAM_BOOKS; never the directory book, one team per book."""
    import re
    rows = json.loads(raw or "[]")
    if not isinstance(rows, list):
        raise ValueError("CONCIERGE_TEAM_BOOKS is a JSON list of {uuid, channel, team}")
    out: dict = {}
    for r in rows:
        uuid, channel, team = str(r["uuid"]), int(r["channel"]), str(r["team"])
        try:                                  # the index keeps CANONICAL uuids: anything else orphans every row
            canonical = str(UUID(uuid)) == uuid
        except ValueError:
            canonical = False
        if not canonical or channel <= 0 or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", team):
            raise ValueError(f"bad team book {r!r}")
        if (uuid, channel) == (str(directory["uuid"]), int(directory["channel"])):
            raise ValueError("the directory book is not a team book")
        if (uuid, channel) in out:
            raise ValueError(f"team book {uuid}:{channel} listed twice")
        out[(uuid, channel)] = team
    return out


def make_opener(allowed: set, open_one):
    cache: dict = {}
    lock = threading.Lock()

    def opener(uuid: str, channel: int):
        key = (str(uuid), int(channel))
        if key not in allowed:
            raise KeyError(key)
        with lock:
            if key not in cache:
                cache[key] = open_one(*key)
            return cache[key]
    opener.allowed = frozenset(allowed)          # a membership test that never opens (clones) a book
    return opener


def mail_config(env, mailer_factory=None, reader_factory=None, box_factory=None) -> dict:
    """`create_app` mail kwargs from the env: none when CONCIERGE_MAIL_FROM is unset (the route answers
    503), all three or a refusal to start when it is set — a half-configured mailer is not a mailer."""
    sender = (env.get("CONCIERGE_MAIL_FROM") or "").strip()
    boxed = (env.get("CONCIERGE_MAIL_BOX") or "").strip()
    if boxed not in ("", "0", "1"):
        raise ValueError("CONCIERGE_MAIL_BOX is 1 (the hands read, label and draft in the mailbox) or unset")
    if not sender:
        if boxed == "1":
            raise ValueError("CONCIERGE_MAIL_BOX needs CONCIERGE_MAIL_FROM and CONCIERGE_MAIL_SA")
        return {}
    notify = (env.get("CONCIERGE_MAIL_NOTIFY") or "").strip()
    sa = (env.get("CONCIERGE_MAIL_SA") or "").strip()
    if "@" not in sender or "@" not in notify or "@" not in sa:
        raise ValueError("CONCIERGE_MAIL_FROM needs CONCIERGE_MAIL_NOTIFY and CONCIERGE_MAIL_SA")
    from .mail import _address
    try:                                  # the From every message carries: build_message's own rule, at startup
        _address("CONCIERGE_MAIL_FROM", sender)
    except ValueError as e:
        raise ValueError(f"CONCIERGE_MAIL_FROM is not one plain address: {e}") from None
    if mailer_factory is None:
        from .mail import GmailMailer
        mailer_factory = GmailMailer
    out = {"mailer": mailer_factory(sender, sa), "mail_from": sender, "notify": notify}
    read = (env.get("CONCIERGE_MAIL_READ") or "").strip()
    if read not in ("", "0", "1"):
        raise ValueError("CONCIERGE_MAIL_READ is 1 (read the mailbox for /mail/archive) or unset")
    if read == "1":                       # needs gmail.readonly authorised for the same service account
        if reader_factory is None:
            from .mail_archive import GmailReader
            reader_factory = GmailReader
        out["reader"] = reader_factory(sender, sa)
    if boxed == "1":                      # needs gmail.modify authorised for the same service account
        if box_factory is None:
            from .mail_box import GmailBox
            box_factory = GmailBox
        out["box"] = box_factory(sender, sa)
    return out


def tenant_config(env, directory: Optional[dict], books=None) -> dict:
    """`create_app(tenant=…)`: who this tenant is, for `GET /tenant` (docs/concierge-cloud-build-plan.md C9) —
    names, its directory book, its zone and morning hour; never a secret. The zone and hour are checked by
    `create_app` (a bad one refuses to start). `directory` is None only for IDLE hands (`idle_app`), which
    have none configured yet: the tenant's `directory` is then None."""
    import re
    name = (env.get("CONCIERGE_TENANT") or "").strip()
    if name and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name):
        raise ValueError("CONCIERGE_TENANT is a short lower-case name (letters, digits, hyphens)")
    hour = (env.get("CONCIERGE_MORNING_HOUR") or "7").strip()
    if not hour.isdigit():
        raise ValueError("CONCIERGE_MORNING_HOUR is an hour, 0–23")
    custodian = (env.get("CONCIERGE_CUSTODIAN") or "").strip()
    label = (env.get("CONCIERGE_SUBJECT_LABEL") or "").strip()
    if label and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", label):
        raise ValueError("CONCIERGE_SUBJECT_LABEL is a short lower-case label (letters, digits, hyphens)")
    if len(custodian) > 80 or any(ch in custodian for ch in "<>@\n\r"):
        raise ValueError("CONCIERGE_CUSTODIAN is a name, at most 80 characters")
    codebook = None
    raw = (env.get("CONCIERGE_DIRECTORY_CODEBOOK") or "").strip()
    if raw:
        got = json.loads(raw)
        if not isinstance(got, dict) or set(got) != {"uuid", "channel"}:
            raise ValueError("CONCIERGE_DIRECTORY_CODEBOOK is JSON {uuid, channel}")
        codebook = {"uuid": str(got["uuid"]), "channel": int(got["channel"])}
        if books is not None and (codebook["uuid"], codebook["channel"]) not in books:
            raise ValueError("CONCIERGE_DIRECTORY_CODEBOOK must be one of CONCIERGE_BOOKS (it is read as an environment)")
    return {"tenant": {"name": name, "custodian": custodian, "subject_label": label or None,
                       "directory_codebook": codebook,
                       "timezone": (env.get("CONCIERGE_TIMEZONE") or "UTC").strip(),
                       "morning_hour": int(hour),
                       "directory": ({"uuid": str(directory["uuid"]), "channel": int(directory["channel"])}
                                     if directory is not None else None),
                       "drive_base": (env.get("CONCIERGE_DRIVE_BASE") or "").strip().rstrip("/") or None}}


def drive_config(env, drive_factory=None) -> dict:
    """`create_app(drive=…)` from the env: nothing when CONCIERGE_DRIVE_BASE is unset (the route answers
    503), a client when base and token are both set, a refusal to start when only one is."""
    base = (env.get("CONCIERGE_DRIVE_BASE") or "").strip()
    token = (env.get("CONCIERGE_DRIVE_TOKEN") or "").strip()
    if not base and not token:
        return {}
    if not base or not token:
        raise ValueError("CONCIERGE_DRIVE_BASE and CONCIERGE_DRIVE_TOKEN come together")
    if drive_factory is None:
        from .drive import HttpDrive
        drive_factory = HttpDrive
    return {"drive": drive_factory(base, token)}


def dropbox_config(env, source_factory=None) -> dict:
    """`create_app(dropbox=…)` from the env (Part 12): nothing when no Dropbox secret is set (the routes answer 503),
    a read-only client when the app key, secret and refresh token are all set (from Secret Manager, written by
    `ops/dropbox-authorize.py`), a refusal to start when only some are. `CONCIERGE_DROPBOX_NAMESPACE` roots it in a
    team space the linked account can see."""
    names = ("DROPBOX_APP_KEY", "DROPBOX_APP_SECRET", "DROPBOX_REFRESH_TOKEN")
    got = {n: (env.get(n) or "").strip() for n in names}
    if not any(got.values()):
        return {}
    if not all(got.values()):
        raise ValueError("DROPBOX_APP_KEY, DROPBOX_APP_SECRET and DROPBOX_REFRESH_TOKEN come together")
    from .dropbox import DropboxSource
    if source_factory is None:
        from .dropbox import DropboxLive
        source_factory = DropboxLive
    ns = (env.get("CONCIERGE_DROPBOX_NAMESPACE") or "").strip() or None
    if ns is not None and not ns.isdigit():
        raise ValueError("CONCIERGE_DROPBOX_NAMESPACE is a Dropbox namespace id (digits)")
    return {"sources": {"dropbox": DropboxSource(source_factory(), app_key=got["DROPBOX_APP_KEY"],
                                                 app_secret=got["DROPBOX_APP_SECRET"],
                                                 refresh_token=got["DROPBOX_REFRESH_TOKEN"], namespace=ns)}}


def gdrive_config(env, http_factory=None) -> dict:
    """`create_app(sources={"gdrive": …})` from the env (Part 12b): nothing when neither is set; a read-only Drive
    source when the account (`CONCIERGE_GDRIVE_AS`) AND its shared drives (`CONCIERGE_GDRIVE_DRIVES`, comma-separated
    ids — mandatory: the drive allow-list) are set; a refusal to start when only one is. The session is signed by the
    hands' own service account (`CONCIERGE_MAIL_SA`), as the mail is."""
    account = (env.get("CONCIERGE_GDRIVE_AS") or "").strip()
    drives = [d.strip() for d in (env.get("CONCIERGE_GDRIVE_DRIVES") or "").split(",") if d.strip()]
    if not account and not drives:
        return {}
    if not account or not drives:
        raise ValueError("CONCIERGE_GDRIVE_AS and CONCIERGE_GDRIVE_DRIVES come together — the drives are the wall")
    sa = (env.get("CONCIERGE_MAIL_SA") or "").strip()
    if not sa:
        raise ValueError("the Drive source signs as the hands' service account: CONCIERGE_MAIL_SA")
    from .gdrive import DriveSource
    if http_factory is None:
        from .gdrive import DriveLive
        http_factory = DriveLive
    return {"sources": {"gdrive": DriveSource(http_factory(account, sa), drives=drives, account=account)}}


def sr25519_verifier():
    """`(ss58_address, message, signature_hex) -> bool` with substrate's sr25519 — the chain key's scheme, for the
    delegation an actant's room signs (R4). One implementation, shared with the drive: `content.reqauth`."""
    from content.reqauth import sr25519_verifier as _shared
    return _shared()


# The settings the hands cannot work without; while any is unset they start IDLE (`idle_app`).
IDLE_SETTINGS = ("CONCIERGE_DIRECTORY", "CONCIERGE_BOOKS")


def missing_settings(env) -> list:
    """The NAMES of the unset settings that keep the hands idle, in `IDLE_SETTINGS` order: the directory when
    CONCIERGE_DIRECTORY is blank, the books when CONCIERGE_BOOKS is blank or an empty JSON list. A value that is
    set but malformed is not "missing" — it refuses to start where it is parsed."""
    out = []
    if not (env.get("CONCIERGE_DIRECTORY") or "").strip():
        out.append("CONCIERGE_DIRECTORY")
    raw = (env.get("CONCIERGE_BOOKS") or "").strip()
    if not raw:
        out.append("CONCIERGE_BOOKS")
    else:
        try:
            empty = json.loads(raw) == []
        except ValueError:
            empty = False                         # malformed: parse_books refuses it, loudly
        if empty:
            out.append("CONCIERGE_BOOKS")
    return out


def _idle_directory(env) -> Optional[dict]:
    raw = (env.get("CONCIERGE_DIRECTORY") or "").strip()
    if not raw:
        return None
    d = json.loads(raw)
    for k in ("uuid", "channel", "genesis"):
        if not isinstance(d, dict) or not d.get(k):
            raise ValueError(f"CONCIERGE_DIRECTORY needs {k}")
    return d


def idle_app(env, missing: list):
    """The hands with no directory and/or no books yet: they answer, they never crash. `/health` is OK and says
    what is missing (names only); `/tenant` (the hands' bearer — or a 503 when no bearer is configured yet)
    answers the tenant config it has plus `missing`; every other path answers 503 `not configured yet: …`."""
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    from .app import _NO_STORE

    missing = list(missing)
    directory = _idle_directory(env)
    books = None
    if "CONCIERGE_BOOKS" not in missing:
        books = parse_books(env.get("CONCIERGE_BOOKS") or "")
        if directory is not None:
            check_config(books, directory)
    tenant = tenant_config(env, directory, books)          # a bad tenant setting refuses to start, as configured
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError   # create_app's own zone/hour walls, which idle skips
    try:
        ZoneInfo(tenant["tenant"]["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("CONCIERGE_TIMEZONE is an IANA time zone (e.g. Asia/Kolkata)") from None
    if not 0 <= tenant["tenant"]["morning_hour"] <= 23:
        raise ValueError("CONCIERGE_MORNING_HOUR is an hour, 0–23")
    token = (env.get("CONCIERGE_TOKEN") or "").strip()
    if token and len(token) < 32:
        raise ValueError("the bearer must be at least 32 characters")
    health_missing = missing + ([] if token else ["CONCIERGE_TOKEN"])
    not_yet = "not configured yet: " + ", ".join(missing)

    app = FastAPI(title="concierge-hands (idle)", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        return JSONResponse({"ok": True, "service": "concierge-hands", "idle": True, "missing": health_missing},
                            headers=_NO_STORE)

    @app.get("/tenant")
    def tenant_view(request: Request):
        if not token:
            return JSONResponse({"detail": "not configured yet: CONCIERGE_TOKEN"}, status_code=503,
                                headers=_NO_STORE)
        import hmac
        got = request.headers.get("authorization", "").encode("utf-8")
        if not hmac.compare_digest(got, f"Bearer {token}".encode("utf-8")):
            return JSONResponse({"detail": "unauthorized"}, status_code=401, headers=_NO_STORE)
        return JSONResponse({**tenant, "idle": True, "missing": missing}, headers=_NO_STORE)

    @app.api_route("/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    def not_configured(rest: str):
        return JSONResponse({"detail": not_yet, "idle": True, "missing": missing}, status_code=503,
                            headers=_NO_STORE)

    return app


def live_app():  # pragma: no cover — live wiring
    missing = missing_settings(os.environ)
    if missing:                                    # IDLE: before any live import, seat or bucket
        return idle_app(os.environ, missing)
    return _configured_app()


def _configured_app():  # pragma: no cover — live wiring
    from bootstrap.kilai import build_stacks
    from content.kilai import KilaiLocal
    from substrateinterface import Keypair

    from .cache import GcsCache
    from .status import GcsStatus

    work = os.environ.get("CONCIERGE_WORK_DIR", "/tmp/concierge")
    seat = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)

    def clone(uuid: str, channel: int, role: str = "r", cache_writes: bool = True):
        # a book read as context AND written as a team book gets two worktrees, never one shared directory
        dep_dir = os.path.join(work, f"{uuid}-{channel}" + ("" if role == "r" else f"-{role}"))
        os.makedirs(dep_dir, exist_ok=True)
        origin, local, key, signer = build_stacks(dep_dir, uuid, channel, shallow=True, signer=seat,
                                                  cache_writes=cache_writes)
        kl = KilaiLocal.clone(origin_book_uuid=uuid, origin_channel_id=channel, origin_stack=origin,
                              local_stack=local, key=key, project_path=os.path.join(dep_dir, "clone-project.json"),
                              signer=signer, shallow=True)
        return kl, signer

    d = json.loads(os.environ["CONCIERGE_DIRECTORY"])
    books = parse_books(os.environ["CONCIERGE_BOOKS"])
    check_config(books, d)
    hand: dict = {}
    hand_lock = threading.Lock()

    def directory() -> DirectoryHand:
        with hand_lock:
            if "h" not in hand:
                kl, signer = clone(str(d["uuid"]), int(d["channel"]))
                hand["h"] = DirectoryHand(kl, signer, genesis=d["genesis"])
            return hand["h"]

    mail = {**mail_config(os.environ), **drive_config(os.environ), **tenant_config(os.environ, d, books)}
    sources = {**(dropbox_config(os.environ).get("sources") or {}),       # each source, by its name (Parts 12, 12b)
               **(gdrive_config(os.environ).get("sources") or {})}
    if sources:
        mail["sources"] = sources
    team_books = parse_team_books(os.environ.get("CONCIERGE_TEAM_BOOKS", ""), d)
    folders = parse_concierge_folders(os.environ.get("CONCIERGE_FOLDERS", ""), d)
    return create_app(opener=make_opener(books,
                                         lambda u, c: ReadBook(clone(u, c)[0])),
                      directory=directory, cache=GcsCache(os.environ["CONCIERGE_CACHE_BUCKET"]),
                      status=GcsStatus(os.environ["CONCIERGE_CACHE_BUCKET"]),
                      token=os.environ["CONCIERGE_TOKEN"],
                      projects=make_opener(set(team_books), lambda u, c: ProjectHand(*clone(u, c, "w"))),
                      team_books=team_books, concierge_folders=folders,
                      # imports write through their OWN worktree and keep no copy (the instance's disk is RAM)
                      import_books=make_opener(set(team_books),
                                               lambda u, c: ProjectHand(*clone(u, c, "i", cache_writes=False))),
                      import_step_token=os.environ.get("CONCIERGE_IMPORT_STEP_TOKEN", ""),
                      chores_token=os.environ.get("CONCIERGE_CHORES_TOKEN", "").strip(),
                      residents_settings_token=os.environ.get("CONCIERGE_RESIDENTS_SETTINGS_TOKEN", ""),
                      residents_token=os.environ.get("CONCIERGE_RESIDENTS_TOKEN", ""),
                      residents_invite_secret=os.environ.get("CONCIERGE_RESIDENTS_INVITE_SECRET", ""),
                      residents_link_secret=os.environ.get("CONCIERGE_RESIDENTS_LINK_SECRET", ""),
                      residents_books_namespace=os.environ.get("CONCIERGE_RESIDENTS_BOOKS_NAMESPACE", "").strip(),
                      # a set's common book (R4): one of CONCIERGE_BOOKS (book-ready binds only a book that opens
                      # here), written through its OWN worktree
                      work_books=make_opener(books, lambda u, c: WorkHand(*clone(u, c, "j"))),
                      uploads=GcsParts(os.environ["CONCIERGE_CACHE_BUCKET"]),
                      chain_verify=sr25519_verifier(), **mail)
