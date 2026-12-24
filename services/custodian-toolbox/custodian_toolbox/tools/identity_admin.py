"""The custodian's IDENTITY page, at the toolbox (the directory-done-properly plan of 2026-11-29, C-4).

Reads, for the console's Identity page:
  * `directory_overview` — is there a directory (and which model), how many people, and every OPERATOR SEAT on
    ch1 (`members/active/…`) whose address is NOT in the directory: the people a seat never filed. Those are
    what the backfill, or a one-person "add to directory", finishes.
  * `directory_person_full` — one person: their identity document, and per address the `/whoami.yobj` and the
    `/identity.json` copy as they stand in that address's principal book (present / matches / missing), and a
    proposal they filed themselves (`/identity.proposed.json`), if any.

One write, behind the same PREVIEW + DIGEST confirm as a seat:
  * `directory_edit_person` — the custodian changes a person's PROFILE fields. Without `preview_digest` it
    returns the identity document as it WOULD be and its digest, writing nothing; with the digest it writes
    exactly that (refused when the person changed since the preview), anchors the directory, and refreshes the
    person's `/identity.json` copy in each of their principal books. It REFUSES (routed) any change to a name,
    the email or its confirmation: those are the custodian's own acts, below.

Names and email are the custodian's OWN ACTS (the person, 2026-12-07: "name and email should not change
automatically"; "the self-updating profile should not allow change of email address"), each through its own tool
with a dry run, so the general edit cannot reach them:
  * `directory_set_name` — first, last and/or full name.
  * `directory_set_email` — the email: normalised, one person per confirmed email (the email index), and a NEW
    email is unconfirmed unless the custodian says `email_confirmed: true` in the same act.
  Each answers the `digest` of what it would do (or did); a write given `expect_digest` checks it against the
  person as loaded for that write, and refuses when they changed since the preview.
PENDING: the self-published path does not refuse them yet. `content.directory_identity.PROPOSABLE` still includes
the names and `email`, so an `update_whoami` proposal can carry them, and it goes to the custodian for approval
(the request is non-delegable); the standing rule that auto-approves profile-only proposals and routes names and
email to the custodian is not built.

And `directory_add_person` is Add person (docs/actants-and-invites-design.md §3): the custodian creates a person
with their details, a full name, an optional email and an optional slug (proposed from the full name, checked
unique), BEFORE any address: a handle from a random id. Nothing is placed on a person (§0, no departments: no
`namespace` on the pointer), and it grants nothing (no seat); the invite the custodian then mints (`attach_handle`)
binds the person's first address when they join (`add_address`). `dry_run` writes nothing.

Status, projects and addresses are not edited here: a person is revoked through `revoke_person`, an address
through `remove_address` (each with its chain revocation), and a person's OWN change arrives as a proposal they
file, accepted through the request book (`update_whoami`).

These return personal data (names, emails) to the custodian's own console session only. Nothing logs a value;
an error names its type."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from ..registry import tool
from .seat_records import digest_of, refresh_copies

#: What `directory_edit_person` will not change: names and email are the custodian's own acts, each with its tool.
OWN_ACTS = {"first_name": "directory_set_name", "last_name": "directory_set_name",
            "full_name": "directory_set_name", "email": "directory_set_email",
            "email_confirmed": "directory_set_email"}
MAX_NAME_CHARS = 200


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _raw(ctx: Any) -> Any:
    raw = getattr(ctx.stack, "raw", None)
    return raw() if callable(raw) else (raw or ctx.stack)


def _people(ctx: Any, directory: dict, deployment: dict, *, signer: Any = None):
    from content import directory_identity as di  # noqa: PLC0415

    from .onboarding import _open_loaded, _open_settled  # noqa: PLC0415

    at = (_raw(ctx), str(directory["uuid"]), int(directory["channel"]))
    # with a signer it may write: opened settled, and settled AGAIN (`_settled_root`) right before the first write
    db = _open_settled(*at)[0] if signer is not None else _open_loaded(*at)
    return db, di.IdentityDirectory(di.databook_transport(db, signer=signer), key=db.key,
                                    genesis=deployment["genesis"], deployment=deployment["deployment_name"])


def _operator_seats(ctx: Any, ch1: dict, *, snapshot: bool = False) -> list:
    """The ACTIVE operator seats on the custodian's ch1 principal book: `[{address, tier, principal_channel,
    seated_at}]`. Read with the custodian's own key; a leaf that is not a well-formed seat is skipped.

    `snapshot=True` (the console's `directory_overview` only) reads ch1 through `directory_cache.snapshot_book`,
    reused while ch1's anchored root is unchanged. The write tools (`backfill_directory`, `migrate_directory`)
    call it with the default: a fresh load every time."""
    from .onboarding import _open_loaded  # noqa: PLC0415

    from content.book_id import book_uuid as _canonical  # noqa: PLC0415

    raw = _raw(ctx)
    book = str(ch1["uuid"])
    if snapshot:
        from .. import directory_cache  # noqa: PLC0415
        db = directory_cache.snapshot_book(raw, book, int(ch1["channel"]))
    else:
        db = _open_loaded(raw, book, int(ch1["channel"]), key=raw.key_for(book))
    genesis = raw.mnembook.genesis_hash()
    out = []
    for path in sorted(db.leaf_map()):
        if not path.startswith("/members/active/") or not path.endswith(".yobj"):
            continue
        try:
            rec = json.loads(db.retrieve(path))
            if not (isinstance(rec, dict) and str(rec.get("ytype", "")).rstrip("/").endswith("operator_seat")
                    and rec.get("operator_address")):
                continue
            ch = int(rec["principal_channel"]) if rec.get("principal_channel") else None
            seat = {"address": rec["operator_address"], "tier": rec.get("tier"), "principal_channel": ch,
                    "seated_at": rec.get("seated_at"),
                    # the canonical book of that channel — what "add to directory" (refile_identity) checks
                    "principal_book": {"uuid": _canonical(genesis, ch), "channel": ch} if ch else None}
            # a BINDING seat (`operator_seat` 1.3.0: attach_handle / machine_of) joined a person already here; its
            # address must never become a person of its own. Carried as recorded (any type: the reader decides).
            for key in ("binds_to", "machine_of"):
                if rec.get(key) is not None:
                    seat[key] = rec[key]
            out.append(seat)
        except Exception:  # noqa: BLE001 — one malformed leaf never hides every other seat
            continue
    return out


@tool("directory_overview")
def directory_overview(ctx: Any, *, deployment: dict, ch1: dict, directory: Optional[dict] = None) -> dict:
    """The archive's directory at a glance, and the seated operators the directory does not hold. READ ONLY: ch1
    and the directory are read through `directory_cache` (reused while each book's anchored root is unchanged)."""
    try:
        seats = _operator_seats(ctx, ch1, snapshot=True)
    except Exception as exc:  # noqa: BLE001
        return {"tool": "directory_overview", "status": "failed",
                "reason": f"could not read the operator seats on ch1 ({type(exc).__name__})"}
    if not directory or not directory.get("uuid") or not directory.get("channel"):
        return {"tool": "directory_overview", "status": "done", "has_directory": False, "people": 0,
                "seats": len(seats), "unrecorded": seats}
    try:
        from .directory_reads import _people as _read_people  # noqa: PLC0415 — the read-only, cached opener
        db, people = _read_people(ctx, directory, deployment)
        from content import directory_identity as _di  # noqa: PLC0415
        count = len(_di.handles_in(db.leaf_map()))
        unrecorded = []
        for s in seats:
            try:
                known = people.resolve(s["address"])
            except ValueError:
                known = None
            if known is None:
                unrecorded.append(s)
        return {"tool": "directory_overview", "status": "done", "has_directory": True, "people": count,
                "seats": len(seats), "unrecorded": unrecorded}
    except Exception as exc:  # noqa: BLE001
        return {"tool": "directory_overview", "status": "failed",
                "reason": f"could not read the directory ({type(exc).__name__})"}


def _refusal(people: Any, handle: str, current: Optional[str], raw: bytes, proposal: Optional[dict]) -> Optional[str]:
    """Why `update_whoami` would refuse this DOCUMENT whoever approves it, by the checks it makes itself, or None."""
    from .governance import MAX_PROPOSAL_BYTES, _same_email  # noqa: PLC0415

    if len(raw) > MAX_PROPOSAL_BYTES:
        return "too_large"
    if proposal is None:
        return None                                                            # shown as "malformed" already
    if current and proposal["based_on"] != current:
        return "stale"
    changes = dict(proposal["changes"])
    if "email" in changes and not _same_email(changes["email"], (people.identity(handle) or {}).get("email")):
        changes["email_confirmed"] = False
    try:
        people.check_update(handle, actor="custodian", now=_now(), **changes)
    except Exception:  # noqa: BLE001 — as `update_whoami`: whatever it raises, the change is refused
        return "invalid"
    return None


def _sendable(proposal: Optional[dict]) -> Optional[dict]:
    """The proposal, or None when it cannot travel as JSON (a lone surrogate, NaN): one bad leaf in a person's own book
    must not take their whole page down."""
    try:
        json.dumps(proposal, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return proposal


def _principal_reads(ctx: Any, pb: dict, doc: dict, people: Any, current: Optional[str]) -> dict:
    """What one address's principal book holds: the whoami, whether the identity copy matches, a proposal.

    `proposal_sha256` is the digest an `update_whoami` request names (`params.proposal_sha256`), so the console can
    show WHICH proposal a request is about: a person can have one in the book of each of their machines. It is there
    for a malformed proposal too. `proposal_unread: true` = whether there is one could not be read, which is never "none".
    `proposal_refused` = why `update_whoami` would refuse the document whoever approves it (`_refusal`): `too_large`,
    `stale` (made against an identity other than `current`, the person's identity kuri) or `invalid` (the identity it
    would write fails validation). Three more refusals are NOT told here, because they are not about the document: a
    `"malformed"` proposal, a person who is not active (`identity.status`), and who FILED the request
    (`governance._whoami_filer`: an address that is not theirs, not active or an agent's, or one whose request does
    not reach this book). The console, which knows the request, tells those."""
    from content import directory_identity as di  # noqa: PLC0415

    from .onboarding import _open_loaded  # noqa: PLC0415

    raw = _raw(ctx)
    out: dict = {"principal_book": {"uuid": str(pb["uuid"]), "channel": int(pb["channel"])}}
    try:
        book = _open_loaded(raw, str(pb["uuid"]), int(pb["channel"]), key=raw.key_for(str(pb["uuid"])))
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"could not open their principal book ({type(exc).__name__})"
        return out

    def _leaf(path: str) -> Optional[bytes]:
        try:
            return book.retrieve(path) if book.has_path(path) else None
        except Exception:  # noqa: BLE001
            return None

    def _json(raw: Optional[bytes]) -> Any:
        try:
            return json.loads(raw) if raw else None
        except Exception:  # noqa: BLE001 — a malformed leaf in their own book never breaks this page
            return "malformed"

    w = _json(_leaf("/whoami.yobj"))
    if isinstance(w, dict):
        dep = w.get("deployment")
        if isinstance(dep, dict):
            dep.pop("relay_token", None)                                       # a bearer secret: never shown
        out["whoami"] = w
    else:
        out["whoami"] = None if w is None else "malformed"
    copy = _leaf(di.PRINCIPAL_IDENTITY_PATH)
    out["identity_copy"] = "missing" if copy is None else ("matches" if _json(copy) == doc else "stale")
    try:
        prop = book.retrieve(di.PROPOSAL_PATH) if book.has_path(di.PROPOSAL_PATH) else None
    except Exception:  # noqa: BLE001 — not the same as no proposal: the custodian is told it could not be read
        prop, out["proposal_unread"] = None, True
    if prop is not None:
        out["proposal_sha256"] = di.proposal_digest(prop)
        parsed = _sendable(di.read_proposal(prop, handle=doc["handle"]))
        out["proposal"] = {"changes": parsed["changes"], "based_on": parsed["based_on"]} if parsed else "malformed"
        refused = _refusal(people, doc["handle"], current, prop, parsed)
        if refused:
            out["proposal_refused"] = refused
    return out


@tool("directory_person_full")
def directory_person_full(ctx: Any, *, directory: dict, deployment: dict, handle: str) -> dict:
    """One person in full: the identity document and, per address, their principal book's whoami, copy state
    and any proposal they filed. `status: "missing"` when the handle names no one."""
    try:
        _db, people = _people(ctx, directory, deployment)
        doc, actant = people.identity(handle), people.actant(handle)
    except Exception as exc:  # noqa: BLE001
        return {"tool": "directory_person_full", "status": "failed",
                "reason": f"could not read the directory ({type(exc).__name__})"}
    if doc is None or actant is None:
        return {"tool": "directory_person_full", "status": "missing"}
    seats = []
    for row in doc.get("addresses") or []:
        entry = {k: row.get(k) for k in ("address", "status", "device", "via", "added_at", "changed_at")}
        if row.get("principal_book"):
            entry.update(_principal_reads(ctx, row["principal_book"], doc, people, (actant.get("identity") or {}).get("kuri")))
        seats.append(entry)
    return {"tool": "directory_person_full", "status": "done", "identity": doc, "seats": seats,
            "processing_environments": actant.get("processing_environments") or [],
            "slug": doc.get("slug"),
            # merged into someone else (directory_merge_people): a kept record, not a current person
            "retired": actant.get("status") == "retired"}


def edit_person(ctx: Any, *, directory: dict, deployment: dict, handle: str, changes: dict,
                preview_digest: Optional[str] = None, now: Optional[str] = None) -> dict:
    """Preview (no digest) or apply (with the digest of that preview) a custodian's change to one person."""
    from content import directory_identity as di  # noqa: PLC0415

    from .onboarding import _pinned_anchor, _settled_root  # noqa: PLC0415

    allowed = set(di.PROFILE_FIELDS)
    if not isinstance(changes, dict) or not changes:
        return {"status": "refused", "reason": "nothing to change"}
    own = sorted(set(changes) & set(OWN_ACTS))
    if own:
        tools = sorted({OWN_ACTS[k] for k in own})
        return {"status": "routed",
                "reason": f"{own} are not changed here: a name is changed with directory_set_name and the email "
                          f"(or its confirmation) with directory_set_email, each the custodian's own act "
                          f"({', '.join(tools)})"}
    bad = sorted(set(changes) - allowed)
    if bad:
        return {"status": "refused", "reason": f"{bad} are not changed here (status, projects and addresses have "
                                               "their own tools)"}
    # 5: profile fields are text (or a list for `links`) — refused here, before a preview passes what the strict
    # schema would refuse at save
    for k, v in changes.items():
        if v is not None and not isinstance(v, (str, list)):
            return {"status": "refused", "reason": f"{k} must be text"}
    signer = getattr(ctx, "signer", None)
    db, people = _people(ctx, directory, deployment, signer=signer)
    doc = people.identity(handle)
    if doc is None:
        return {"status": "missing", "reason": "no one with that handle in the directory"}
    after = json.loads(json.dumps(doc))
    for k, v in changes.items():
        if v is None or v == "":
            after.pop(k, None)
        else:
            after[k] = v
    view = {"handle": handle, "before": {k: doc.get(k) for k in sorted(allowed)},
            "after": {k: after.get(k) for k in sorted(allowed)}}
    digest = digest_of(view)
    if not preview_digest:
        return {"status": "preview", "handle": handle, "before": view["before"], "after": view["after"],
                "digest": digest}
    if preview_digest != digest:
        return {"status": "refused", "reason": "this person changed since the preview; preview it again"}
    stamp = now or _now()
    actor = getattr(signer, "ss58_address", None) or "custodian"
    root = _settled_root(db)
    try:
        people.update(handle, actor=actor, now=stamp, **{k: (None if v == "" else v) for k, v in changes.items()})
    except (di.InvalidRecord, ValueError) as exc:
        return {"status": "refused", "reason": f"the record would not be valid ({type(exc).__name__})"}
    _pinned_anchor(db, root, signer=signer, now=stamp)
    copies = list(refresh_copies(_raw(ctx), people, handle, signer=signer, now=stamp).values())
    return {"status": "done", "handle": handle, "copies": copies}


# ---- names and email: the custodian's own acts ---------------------------------------------------------------

def _open_person(ctx: Any, directory: dict, deployment: dict, handle: str, *, signer: Any):
    """`(db, people, doc)`, or `(None, None, reason)` when the handle names no one (a malformed handle included)."""
    from content import directory_identity as di  # noqa: PLC0415

    try:
        di.actant_path(handle)
    except (TypeError, ValueError):
        return None, None, "no one with that handle in the directory"
    db, people = _people(ctx, directory, deployment, signer=signer)
    doc = people.identity(handle)
    if doc is None:
        return None, None, "no one with that handle in the directory"
    return db, people, doc


def _write_act(ctx: Any, db: Any, people: Any, handle: str, changes: dict, *, signer: Any, now: Optional[str]) -> dict:
    """Write `changes` to the person as the custodian (`updated_by`), anchor pinned to the root read at load,
    and refresh every copy of their identity. Returns `{updated_by, updated_at, copies}`."""
    from .onboarding import _pinned_anchor, _settled_root  # noqa: PLC0415

    stamp = now or _now()
    actor = getattr(signer, "ss58_address", None) or "custodian"
    root = _settled_root(db)
    people.update(handle, actor=actor, now=stamp, **changes)
    _pinned_anchor(db, root, signer=signer, now=stamp)
    copies = list(refresh_copies(_raw(ctx), people, handle, signer=signer, now=stamp).values())
    return {"updated_by": actor, "updated_at": stamp, "copies": copies}


STALE = "this person changed since the preview; preview it again (nothing was written)"


def set_name(ctx: Any, *, directory: dict, deployment: dict, handle: str, names: dict, dry_run: bool = False,
             now: Optional[str] = None, expect_digest: Optional[str] = None) -> dict:
    """The custodian sets a person's first, last and/or full name. A name given as "" (or None) is removed; a
    name not given is kept. `dry_run` answers before/after and writes nothing. Every answer that got that far
    carries `digest` (over handle, before, after); `expect_digest` is compared with it inside the same load,
    before anything is written."""
    from content import directory_identity as di  # noqa: PLC0415

    signer = getattr(ctx, "signer", None)
    db, people, doc = _open_person(ctx, directory, deployment, handle, signer=None if dry_run else signer)
    if db is None:                                   # the handle first: an unknown one is `missing`, whatever else
        return {"status": "missing", "handle": handle, "reason": doc}       # as directory_person_full / edit answer
    if not names:
        return {"status": "routed", "handle": handle,
                "reason": f"give at least one of {list(di.NAME_FIELDS)}"}
    clean: dict = {}
    for k, v in names.items():
        if v is not None and not isinstance(v, str):
            return {"status": "routed", "handle": handle, "reason": f"{k} must be text"}
        v = " ".join((v or "").split())
        if len(v) > MAX_NAME_CHARS:
            return {"status": "routed", "handle": handle, "reason": f"{k} is at most {MAX_NAME_CHARS} characters"}
        clean[k] = v or None
    before = {k: doc.get(k) for k in di.NAME_FIELDS}
    after = {**before, **clean}
    if not any(after.values()):
        return {"status": "routed", "handle": handle, "before": before, "after": after,
                "reason": "a person keeps at least one name"}
    out = {"handle": handle, "before": before, "after": after}
    out["digest"] = digest_of(out)
    if expect_digest is not None and expect_digest != out["digest"]:
        return {"status": "routed", "handle": handle, "reason": STALE}
    if after == before:
        return {"status": "planned" if dry_run else "done", **out, "unchanged": True}
    if dry_run:
        return {"status": "planned", **out}
    try:
        wrote = _write_act(ctx, db, people, handle, {k: v for k, v in clean.items() if before.get(k) != v},
                           signer=signer, now=now)
    except (di.InvalidRecord, ValueError) as exc:
        return {"status": "routed", "handle": handle, "reason": f"the record would not be valid ({type(exc).__name__})"}
    return {"status": "done", **out, **wrote}


def set_email(ctx: Any, *, directory: dict, deployment: dict, handle: str, email: Any,
              email_confirmed: Optional[bool] = None, dry_run: bool = False, now: Optional[str] = None,
              expect_digest: Optional[str] = None) -> dict:
    """The custodian sets a person's email. It is stored normalised (one address, trimmed, lower-cased). An email
    another person holds CONFIRMED (the email index) is refused. A NEW email is unconfirmed (as `update_whoami`
    does: a changed address never inherits the old one's confirmation) unless `email_confirmed` says so; the same
    email keeps its confirmation unless `email_confirmed` changes it. `dry_run` writes nothing. `digest` and
    `expect_digest` as for `set_name` (over handle, before, after and both confirmations)."""
    from content import directory_identity as di  # noqa: PLC0415
    from content.addresses import normalize_email  # noqa: PLC0415

    signer = getattr(ctx, "signer", None)
    db, people, doc = _open_person(ctx, directory, deployment, handle, signer=None if dry_run else signer)
    if db is None:                                   # the handle first: an unknown one is `missing`, whatever else
        return {"status": "missing", "handle": handle, "reason": doc}       # as directory_person_full / edit answer
    if email_confirmed is not None and not isinstance(email_confirmed, bool):
        return {"status": "routed", "handle": handle, "reason": "email_confirmed is true or false"}
    try:
        norm = normalize_email(email) if isinstance(email, str) else None
    except ValueError:
        norm = None
    if not norm or len(norm) > 320:
        return {"status": "routed", "handle": handle, "reason": "email is a single address"}
    other = people.lookup_email(norm)
    if other and other != handle:
        return {"status": "routed", "handle": handle,
                "reason": "that email belongs to someone else in the directory (confirmed); nothing was written"}
    try:
        same = bool(doc.get("email")) and normalize_email(doc["email"]) == norm
    except ValueError:
        same = False
    was_confirmed = bool(doc.get("email_confirmed"))
    confirmed = email_confirmed if email_confirmed is not None else (was_confirmed if same else False)
    out = {"handle": handle, "before": doc.get("email"), "after": norm,
           "email_confirmed_before": was_confirmed, "email_confirmed": confirmed}
    out["digest"] = digest_of(out)
    if expect_digest is not None and expect_digest != out["digest"]:
        return {"status": "routed", "handle": handle, "reason": STALE}
    changes: dict = {}
    if doc.get("email") != norm:
        changes["email"] = norm
    if confirmed != was_confirmed or not same:
        changes["email_confirmed"] = confirmed
    if not changes:
        return {"status": "planned" if dry_run else "done", **out, "unchanged": True}
    if dry_run:
        return {"status": "planned", **out}
    try:
        wrote = _write_act(ctx, db, people, handle, changes, signer=signer, now=now)
    except di.EmailInUse:
        return {"status": "routed", "handle": handle,
                "reason": "that email belongs to someone else in the directory (confirmed); nothing was written"}
    except (di.InvalidRecord, ValueError) as exc:
        return {"status": "routed", "handle": handle, "reason": f"the record would not be valid ({type(exc).__name__})"}
    return {"status": "done", **out, **wrote}


@tool("directory_set_name")
def directory_set_name(ctx: Any, *, handle: str, deployment: dict, directory: dict,
                       first_name: Optional[str] = None, last_name: Optional[str] = None,
                       full_name: Optional[str] = None, dry_run: bool = False, now: Optional[str] = None,
                       expect_digest: Optional[str] = None) -> dict:
    """The custodian's own act: change a person's names. Only the names GIVEN change (`""` removes one).
    Answers `{tool, status: planned|done|routed|missing, reason?, handle, before, after, digest, updated_by?,
    updated_at?, copies?}`; `dry_run` writes nothing; with `expect_digest` (a dry run's `digest`) the write is
    refused when the person changed since. Never logs a name."""
    given = {k: v for k, v in (("first_name", first_name), ("last_name", last_name), ("full_name", full_name))
             if v is not None}
    try:
        out = set_name(ctx, directory=directory, deployment=deployment, handle=handle, names=given,
                       dry_run=bool(dry_run), now=now, expect_digest=expect_digest)
    except Exception as exc:  # noqa: BLE001
        from .onboarding import anchor_failure  # noqa: PLC0415
        return {"tool": "directory_set_name", "status": "failed", "handle": handle,
                "reason": anchor_failure(exc, f"could not change this person's name ({type(exc).__name__})")}
    return {"tool": "directory_set_name", **out}


@tool("directory_set_email")
def directory_set_email(ctx: Any, *, handle: str, email: str, deployment: dict, directory: dict,
                        email_confirmed: Optional[bool] = None, dry_run: bool = False, now: Optional[str] = None,
                        expect_digest: Optional[str] = None) -> dict:
    """The custodian's own act: change a person's email (and, optionally in the same act, whether it is
    confirmed). Answers `{tool, status: planned|done|routed|missing, reason?, handle, before, after,
    email_confirmed_before, email_confirmed, digest, updated_by?, updated_at?, copies?}`; `dry_run` writes nothing;
    `expect_digest` as for `directory_set_name`. Never logs an email."""
    try:
        out = set_email(ctx, directory=directory, deployment=deployment, handle=handle, email=email,
                        email_confirmed=email_confirmed, dry_run=bool(dry_run), now=now,
                        expect_digest=expect_digest)
    except Exception as exc:  # noqa: BLE001
        from .onboarding import anchor_failure  # noqa: PLC0415
        return {"tool": "directory_set_email", "status": "failed", "handle": handle,
                "reason": anchor_failure(exc, f"could not change this person's email ({type(exc).__name__})")}
    return {"tool": "directory_set_email", **out}


def _row_view(row: dict) -> dict:
    return {k: row.get(k) for k in ("address", "status", "device", "via", "added_at")}


def label_address(ctx: Any, *, directory: dict, deployment: dict, handle: str, address: str, label: str,
                  preview_digest: Optional[str] = None, now: Optional[str] = None) -> dict:
    """Preview (no digest) or apply the LABEL of one of a person's addresses (what it is for: `laptop`,
    `releaser`; "" removes it). Applying refreshes every copy of the person's identity."""
    from .onboarding import _pinned_anchor, _settled_root  # noqa: PLC0415

    if not isinstance(label, str):
        return {"status": "refused", "reason": "the label is text"}
    from content.nickname import NicknameError, check_nickname, check_unique_among  # noqa: PLC0415

    clean = " ".join(label.split())
    signer = getattr(ctx, "signer", None)
    db, people = _people(ctx, directory, deployment, signer=signer)
    doc = people.identity(handle)
    if doc is None:
        return {"status": "missing", "reason": "no one with that handle in the directory"}
    row = next((a for a in doc.get("addresses") or [] if a["address"] == address), None)
    if row is None:
        return {"status": "refused", "reason": "that address is not one of this person's"}
    if clean:                                   # "" removes the label; anything else is a nickname (§3), unique
        try:
            clean = check_unique_among(check_nickname(clean), [a.get("device") for a in doc["addresses"]
                                                                if a["address"] != address])
        except NicknameError as exc:
            return {"status": "refused", "reason": f"not a nickname: {exc}"}
    view = {"handle": handle, "address": address, "before": row.get("device"), "after": clean or None}
    digest = digest_of(view)
    if not preview_digest:
        return {"status": "preview", **view, "digest": digest}
    if preview_digest != digest:
        return {"status": "refused", "reason": "this address changed since the preview; preview it again"}
    stamp = now or _now()
    root = _settled_root(db)
    actor = getattr(signer, "ss58_address", None) or "custodian"
    if people.set_address_fields(handle, address, actor=actor, now=stamp, device=clean) is None:
        return {"status": "done", "handle": handle, "copies": [], "unchanged": True}
    _pinned_anchor(db, root, signer=signer, now=stamp)
    copies = list(refresh_copies(_raw(ctx), people, handle, signer=signer, now=stamp).values())
    return {"status": "done", "handle": handle, "copies": copies}


def merge_people(ctx: Any, *, directory: dict, deployment: dict, source: str, target: str,
                 labels: Optional[dict] = None, preview_digest: Optional[str] = None,
                 now: Optional[str] = None) -> dict:
    """Preview (no digest) or apply folding person `source` into person `target` (one person, every address;
    `source` is retired, never deleted). `labels` = {address: label} labels addresses as they move. Applying
    anchors the directory once, then refreshes every copy of the merged person. No chain ACL changes: seats
    stay where they are; only who they belong to in the directory changes."""
    from content import directory_identity as di  # noqa: PLC0415

    from .onboarding import _pinned_anchor, _settled_root  # noqa: PLC0415

    labels = {str(k): (" ".join(str(v).split()) if v is not None else None) for k, v in (labels or {}).items()}
    from content.nickname import NicknameError, check_nickname, check_unique_among  # noqa: PLC0415

    try:
        labels = {k: (check_nickname(v) if v else v) for k, v in labels.items()}
    except NicknameError as exc:
        return {"status": "refused", "reason": f"not a nickname: {exc}"}
    if source == target:
        return {"status": "refused", "reason": "a person cannot be merged into themselves"}
    signer = getattr(ctx, "signer", None)
    db, people = _people(ctx, directory, deployment, signer=signer)
    src, tgt = people.identity(source), people.identity(target)
    if src is None or tgt is None:
        return {"status": "missing", "reason": "both handles must name people in the directory"}
    if (people.actant(source) or {}).get("status") == "retired":
        return {"status": "refused", "reason": f"{source} is already retired"}
    if src.get("status") == "revoked":
        return {"status": "refused", "reason": f"{source} is revoked; a revoked person is not merged"}
    if tgt.get("status", "active") != "active":
        return {"status": "refused", "reason": f"{target} is not active; merge only into an active person"}
    have = {a["address"] for a in tgt.get("addresses") or []}
    moving = [_row_view(r) for r in src.get("addresses") or [] if r["address"] not in have]
    stray = sorted(set(labels) - have - {r["address"] for r in src.get("addresses") or []})
    if stray:
        return {"status": "refused", "reason": "a label names an address neither person has"}
    after_rows = [_row_view(r) for r in tgt.get("addresses") or []] + moving
    for r in after_rows:
        if labels.get(r["address"]) is not None:
            r["device"] = labels[r["address"]] or None
    for a, v in labels.items():                 # one nickname per machine of the merged person
        try:
            if v:
                check_unique_among(v, [r.get("device") for r in after_rows if r["address"] != a])
        except NicknameError as exc:
            return {"status": "refused", "reason": f"not a nickname: {exc}"}
    view = {"source": source, "target": target,
            "source_person": {"name": di.person_name(src), "email": src.get("email"),
                              "email_confirmed": bool(src.get("email_confirmed")),
                              "addresses": [_row_view(r) for r in src.get("addresses") or []]},
            "target_person": {"name": di.person_name(tgt), "email": tgt.get("email"),
                              "email_confirmed": bool(tgt.get("email_confirmed"))},
            "addresses_after": after_rows}
    digest = digest_of(view)
    if not preview_digest:
        return {"status": "preview", **view, "digest": digest}
    if preview_digest != digest:
        return {"status": "refused", "reason": "one of these people changed since the preview; preview it again"}
    stamp = now or _now()
    root = _settled_root(db)
    actor = getattr(signer, "ss58_address", None) or "custodian"
    try:
        out = people.merge(source, target, actor=actor, now=stamp, labels=labels)
    except (di.AlreadyInDirectory, di.InvalidRecord, ValueError) as exc:
        return {"status": "refused", "reason": f"the merge would not be valid ({type(exc).__name__})"}
    _pinned_anchor(db, root, signer=signer, now=stamp)
    copies = refresh_copies(_raw(ctx), people, target, signer=signer, now=stamp)
    return {"status": "done", "source": source, "target": target, "moved": out["moved"], "copies": copies,
            "email_confirmed_carried": out.get("email_confirmed_carried", False)}


@tool("directory_label_address")
def _directory_label_address_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `{directory, deployment, handle, address, label, preview_digest?}`. Without the digest
    it is a read (the preview); with it, a custodian-signed write."""
    try:
        out = label_address(ctx, directory=params["directory"], deployment=params["deployment"],
                            handle=params["handle"], address=params["address"], label=params.get("label", ""),
                            preview_digest=params.get("preview_digest"), now=params.get("now"))
        return {"tool": "directory_label_address", **out}
    except KeyError as exc:
        return {"tool": "directory_label_address", "status": "refused", "reason": f"missing {exc.args[0]}"}
    except Exception as exc:  # noqa: BLE001
        from .onboarding import anchor_failure  # noqa: PLC0415
        return {"tool": "directory_label_address", "status": "failed",
                "reason": anchor_failure(exc, f"could not label this address ({type(exc).__name__})")}


@tool("directory_merge_people")
def _directory_merge_people_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `{directory, deployment, source, target, labels?, preview_digest?}`. Without the digest
    it is a read (the preview); with it, a custodian-signed write. Never logs a name or an email."""
    try:
        out = merge_people(ctx, directory=params["directory"], deployment=params["deployment"],
                           source=params["source"], target=params["target"], labels=params.get("labels"),
                           preview_digest=params.get("preview_digest"), now=params.get("now"))
        return {"tool": "directory_merge_people", **out}
    except KeyError as exc:
        return {"tool": "directory_merge_people", "status": "refused", "reason": f"missing {exc.args[0]}"}
    except Exception as exc:  # noqa: BLE001
        from .onboarding import anchor_failure  # noqa: PLC0415
        return {"tool": "directory_merge_people", "status": "failed",
                "reason": anchor_failure(exc, f"could not merge these people ({type(exc).__name__})")}


@tool("directory_edit_person")
def _directory_edit_person_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `{directory, deployment, handle, changes, preview_digest?}`. Without the digest it is a
    read (the preview); with it, a custodian-signed write. Never logs a name or an email."""
    try:
        out = edit_person(ctx, directory=params["directory"], deployment=params["deployment"],
                          handle=params["handle"], changes=params.get("changes") or {},
                          preview_digest=params.get("preview_digest"), now=params.get("now"))
        return {"tool": "directory_edit_person", **out}
    except KeyError as exc:
        return {"tool": "directory_edit_person", "status": "refused", "reason": f"missing {exc.args[0]}"}
    except Exception as exc:  # noqa: BLE001
        from .onboarding import anchor_failure  # noqa: PLC0415
        return {"tool": "directory_edit_person", "status": "failed",
                "reason": anchor_failure(exc, f"could not change this person ({type(exc).__name__})")}


# ---- directory_add_person: Add person, before any address (design §3; no departments, §0) ----------------

def _routed_add(reason: str, **extra: Any) -> dict:
    return {"tool": "directory_add_person", "status": "routed", "reason": reason, **extra}


def add_person(ctx: Any, *, directory: dict, deployment: dict, first_name: Optional[str] = None,
               last_name: Optional[str] = None, full_name: Optional[str] = None, email: Optional[str] = None,
               slug: Optional[str] = None, person_id: Optional[str] = None, dry_run: bool = False,
               now: Optional[str] = None, namespace: Any = None) -> dict:
    """Add a person before they have any address: a full name (or a first and last name), an optional email and an
    optional slug. Grants nothing (no seat), and places them nowhere: a `namespace` given by an older caller is NOT
    recorded (departments are gone, §0); the namespaces a person gets are their invite's grants."""
    from content import directory_identity as di  # noqa: PLC0415

    from .onboarding import _pinned_anchor, _settled_root  # noqa: PLC0415

    kind = "directory_add_person"
    names = {k: (" ".join(v.split()) if isinstance(v, str) else v)
             for k, v in (("first_name", first_name), ("last_name", last_name), ("full_name", full_name))}
    if any(v is not None and not isinstance(v, str) for v in names.values()):
        return _routed_add("a name is text")
    names = {k: v for k, v in names.items() if v}
    if not names:
        return _routed_add("a person needs a name: give a full name, or a first or last name")
    if email is not None and not isinstance(email, str):
        return _routed_add("email is not a single address")
    email = email.strip() if email else None
    if email and not di.usable_email(email):
        return _routed_add("email is not a single address")
    if slug is not None and slug != "":
        if not di.valid_slug(slug):
            return _routed_add(f"{slug!r} is not a slug: lowercase ASCII letters and digits in runs joined by "
                               f"single hyphens, at most {di.SLUG_MAX} characters")
    else:
        slug = None
    pid = person_id or di.new_person_id()
    try:
        di.derive_person_handle(b"\0" * 16, pid)
    except ValueError:
        return _routed_add("person_id is the 32-hex id an earlier dry run or attempt returned")
    signer = getattr(ctx, "signer", None)
    db, people = _people(ctx, directory, deployment, signer=signer)
    display = names.get("full_name") or " ".join(names[k] for k in ("first_name", "last_name") if k in names)
    try:
        plan = people.plan_person(person_id=pid, full_name=display, slug=slug)
    except di.SlugInUse as exc:
        return _routed_add(f"the slug {slug!r} already belongs to someone in this directory; choose another",
                           holder=exc.handle)
    stored = people.identity(plan["handle"]) if plan["existing"] else None
    if stored is not None:
        # THE SAME person_id AGAIN: a retry only when it asks for the person that id made; then the answer is the
        # STORED person, never the request's fields
        differ = people.differs_from_request(plan["handle"], email=email, slug=slug, **names)
        if differ:
            return _routed_add(f"that person_id already made {plan['handle']}, who differs in {', '.join(differ)}; "
                               "a new person needs a new person_id (run without one)", holder=plan["handle"])
        display = di.person_name(stored) or display
    elif email:
        other = people.lookup_email(email)
        if other not in (None, plan["handle"]):
            return _routed_add("that email already belongs to someone else in the directory", holder=other)

    def answer(status: str, p: dict) -> dict:
        person = {"handle": p["handle"], "display": display}
        if p.get("slug"):
            person["slug"] = p["slug"]
        out = {"tool": kind, "status": status, "handle": p["handle"], "person_id": pid,
               "slug_needed": bool(p.get("slug_needed")), "person": person}
        if namespace is not None:
            out["notes"] = ["a namespace is not recorded on a person (departments are gone): give the namespaces "
                            "and the tier on the person's invite (create_invite with attach_handle)"]
        if p.get("slug"):
            out["slug"] = p["slug"]
        return out

    if dry_run:
        return answer("planned", plan)
    stamp = now or _now()
    actor = getattr(signer, "ss58_address", None) or "custodian"
    if stored is not None:
        return answer("done", plan)                         # a retry of a person already made: no write
    root = _settled_root(db)
    try:
        made = people.create_person(person_id=pid, actor=actor, now=stamp, email=email, slug=slug, **names)
    except di.SlugInUse as exc:
        return _routed_add("that slug was just taken by someone else; choose another", holder=exc.handle)
    except di.PersonIdInUse as exc:
        return _routed_add("that person_id already made someone else; run without one", holder=exc.handle)
    except di.EmailInUse:
        return _routed_add("that email already belongs to someone else in the directory")
    except (di.InvalidRecord, ValueError) as exc:
        return _routed_add(f"the record would not be valid ({type(exc).__name__})")
    _pinned_anchor(db, root, signer=signer, now=stamp)
    return answer("done", made)


@tool("directory_add_person")
def _directory_add_person_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `{directory, deployment, full_name?, first_name?, last_name?, email?, slug?, person_id?,
    dry_run?}` (a `namespace` from an older caller is answered with a note and not recorded).

    → `{tool, status: "planned"|"done"|"routed", reason?, handle, person_id, slug?, slug_needed,
        person: {handle, slug?, display}, notes?}` (+ `holder`, the existing handle, for a slug or email
    someone else holds). `dry_run` writes nothing and returns the handle, slug and `person_id` it would use;
    pass that `person_id` back to make exactly that person (and to retry). Never logs a name or an email."""
    try:
        out = add_person(ctx, directory=params["directory"], deployment=params["deployment"],
                         namespace=params.get("namespace"), first_name=params.get("first_name"),
                         last_name=params.get("last_name"), full_name=params.get("full_name"),
                         email=params.get("email"), slug=params.get("slug"), person_id=params.get("person_id"),
                         dry_run=bool(params.get("dry_run", False)), now=params.get("now"))
        return out
    except KeyError as exc:
        return {"tool": "directory_add_person", "status": "routed", "reason": f"missing {exc.args[0]}"}
    except Exception as exc:  # noqa: BLE001
        from .onboarding import anchor_failure  # noqa: PLC0415
        return {"tool": "directory_add_person", "status": "failed",
                "reason": anchor_failure(exc, f"could not add this person ({type(exc).__name__})")}


# ---- directory_set_slug: the custodian types a slug for a person who has none ------------------------------

def set_slug(ctx: Any, *, directory: dict, deployment: dict, handle: str, slug: Any, dry_run: bool = False,
             now: Optional[str] = None, expect_digest: Optional[str] = None) -> dict:
    """Give a person with NO slug (`slug_needed`, or seated before slugs existed) the slug the custodian typed.
    Fixed once made: a person who has one is refused. Same validation and uniqueness as add-person. `digest` and
    `expect_digest` as for `set_name` (over handle, before, after)."""
    from content import directory_identity as di  # noqa: PLC0415

    from .onboarding import _pinned_anchor, _settled_root  # noqa: PLC0415

    kind = "directory_set_slug"
    if not di.valid_slug(slug):
        return {"tool": kind, "status": "routed",
                "reason": f"{slug!r} is not a slug: lowercase ASCII letters and digits in runs joined by single "
                          f"hyphens, at most {di.SLUG_MAX} characters"}
    signer = getattr(ctx, "signer", None)
    db, people = _people(ctx, directory, deployment, signer=signer)
    try:
        doc = people.identity(handle)
    except ValueError:
        doc = None
    if doc is None:
        return {"tool": kind, "status": "missing", "reason": "no one with that handle in the directory"}
    if (people.actant(handle) or {}).get("status") == "retired":
        into = people.merged_into(handle)
        return {"tool": kind, "status": "routed", "handle": handle, **({"holder": into} if into else {}),
                "reason": "this person was merged into someone else; type the slug on the person they were "
                          "merged into"}
    done = {"tool": kind, "status": "done", "handle": handle, "slug": slug, "before": doc.get("slug"),
            "after": slug}
    done["digest"] = digest_of({"handle": handle, "before": done["before"], "after": slug})
    if expect_digest is not None and expect_digest != done["digest"]:
        return {"tool": kind, "status": "routed", "handle": handle, "reason": STALE}
    if doc.get("slug") == slug:
        return done                                          # a repeat: already this slug
    if doc.get("slug"):
        return {"tool": kind, "status": "routed", "handle": handle, "slug": doc["slug"],
                "reason": "this person already has a slug, and a slug is fixed once made"}
    holder = people.slug_holder(slug)
    if holder not in (None, handle):
        return {"tool": kind, "status": "routed", "holder": holder,
                "reason": f"the slug {slug!r} already belongs to someone in this directory; choose another"}
    if dry_run:
        return {**done, "status": "planned"}
    stamp = now or _now()
    actor = getattr(signer, "ss58_address", None) or "custodian"
    root = _settled_root(db)
    try:
        people.set_slug(handle, slug, actor=actor, now=stamp)
    except di.SlugInUse as exc:
        return {"tool": kind, "status": "routed", "holder": exc.handle,
                "reason": "that slug was just taken by someone else; choose another"}
    except di.SlugAlreadySet:
        return {"tool": kind, "status": "routed", "reason": "this person already has a slug"}
    except di.PersonRetired:
        return {"tool": kind, "status": "routed", "reason": "this person was merged into someone else"}
    _pinned_anchor(db, root, signer=signer, now=stamp)
    copies = list(refresh_copies(_raw(ctx), people, handle, signer=signer, now=stamp).values())
    return {**done, "copies": copies}


@tool("directory_set_slug")
def _directory_set_slug_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `{directory, deployment, handle, slug, dry_run?, expect_digest?}` → `{tool, status:
    "planned"|"done"|"routed"|"missing", reason?, handle, slug, before, after, digest, holder?}`. `dry_run` writes
    nothing; a stale `expect_digest` is routed."""
    try:
        return set_slug(ctx, directory=params["directory"], deployment=params["deployment"],
                        handle=params["handle"], slug=params.get("slug"),
                        dry_run=bool(params.get("dry_run", False)), now=params.get("now"),
                        expect_digest=params.get("expect_digest"))
    except KeyError as exc:
        return {"tool": "directory_set_slug", "status": "routed", "reason": f"missing {exc.args[0]}"}
    except Exception as exc:  # noqa: BLE001
        from .onboarding import anchor_failure  # noqa: PLC0415
        return {"tool": "directory_set_slug", "status": "failed",
                "reason": anchor_failure(exc, f"could not set this slug ({type(exc).__name__})")}
