"""`migrate_directory` — run the A6 migration (content.directory_migration) at the custodian's hands: the
directory Databook opened with the custodian's key, every 1.x actant read, the identity model written beside
it, one PINNED anchor. Dry run by default; re-runnable. Turning a tenant ON (`directory_model: "identity"` in the
seat's deployment) is a separate act, after an applied migration has been checked.

NEVER A SECOND PERSON. A seat that bound its address to a person ALREADY here (`operator_seat` 1.3.0 `binds_to`:
an `attach_handle` or `machine_of` seat) files its ch1 record before its directory step; when that step deferred,
the address is in no directory yet. A 1.x record that lists such an address — as its primary or a further
address — is NOT migrated: the row is `bound_skip`, naming the handle(s) the seat binds to and the retry, which
is the seat again (`join_accept` after a fresh `seat_preview`), never this tool.

So the tool reads the custodian's ch1 principal book — `ch1` when given, else the deployment's
`custodian_principal_book` / `custodian_principal_channel` — and REFUSES, writing nothing, when:
  * there is no ch1, or it cannot be read;
  * `ch1` is the directory's own coordinates, or differs from the ch1 the deployment names;
  * ch1 holds no operator seat at all while the directory holds 1.x records (most likely the wrong book), unless
    the call says `acknowledge_no_seats: true` (an archive whose seats all predate ch1 seat records).
`archive` reports what ch1 held (`ch1_seats`, `ch1_bindings`) and what the directory holds (`legacy_records`,
`people`). A directory that was never anchored, or holds neither 1.x records nor people, is refused too: wrong
coordinates must never read as "nothing to migrate".

APPLY WRITES WHAT THE DRY RUN SHOWED, as `backfill_directory`: the dry run returns a `plan_digest` over every row —
path, address, outcome, handle, the sha256 of the 1.x record, the row's flags, for a `present` person the sha256
of the identity the apply would refresh, and on a bound row only the handles it binds to — and an apply must carry
that archive's digest. The apply reads the archive ONCE: it plans, compares the digest, and writes from that same
read, under an anchor pinned to the root it read; a record re-registered after the dry run moves the digest, and a
change after the read fails the anchor.

ONE ARCHIVE PER CALL, MANY ARCHIVES PER OPERATOR. Every result opens with `archive` and ends with `next`, which
says what to do on THAT archive only, so one stuck archive never holds up the rest. The runbook is
docs/directory.md, "Migrating many archives". Where the deployment does not name `directory_model: "identity"`
yet (the archives this tool is for): this, then `backfill_directory`, then name `identity`, then re-run the binding
seats, then check again, then `rename_directory_people`. A seat retry before the model is named is refused (or,
under `actant-1`, never binds). Where it already names `identity`, Identity-page edits may exist and this tool's
apply refreshes `present` people from 1.x, so such an archive uses `backfill_directory` instead: the apply is
REFUSED there unless the call says `refresh_identity_people: true` (JSON true only).

The report names addresses and handles only — never a name or an email."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Optional

from ..registry import tool
from .backfill import _bindings, held_back
from .identity_admin import _operator_seats
from .onboarding import AnchorRaised, ConcurrentChange, _now_iso, _open_settled, _pinned_anchor, \
    anchor_failure
from .seat_records import digest_of

SEAT_RETRY = "re-run that address's seat: join_accept after a fresh seat_preview (never refile_identity)"
ELSEWHERE = " The other archives are not affected."


class _Refused(Exception):
    def __init__(self, reason: str, next_step: str):
        super().__init__(reason)
        self.reason, self.next_step = reason, next_step


def _sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _coords(book: Any, channel: Any) -> Optional[dict]:
    try:
        if book and int(channel) > 0:
            return {"uuid": str(book), "channel": int(channel)}
    except (TypeError, ValueError):
        pass
    return None


def _ch1_of(ch1: Optional[dict], deployment: dict, directory: dict) -> dict:
    """The ch1 principal book to read the operator seats from — checked against the deployment and the directory."""
    named = _coords(deployment.get("custodian_principal_book"), deployment.get("custodian_principal_channel"))
    given = _coords((ch1 or {}).get("uuid"), (ch1 or {}).get("channel")) if ch1 else None
    if ch1 and given is None:
        raise _Refused("the ch1 given is not {uuid, channel} with a positive channel; nothing was read or written",
                       "pass this archive's ch1 principal book as ch1 {\"uuid\": <book>, \"channel\": <n>} (or leave "
                       "ch1 out and name custodian_principal_book and custodian_principal_channel in the "
                       "deployment), then run the dry run again." + ELSEWHERE)
    book = given or named
    if book is None:
        raise _Refused(
            "no ch1 to read the operator seats from — the migration cannot tell a binding seat's address from a "
            "person's; nothing was read or written",
            "supply this archive's ch1 principal book in either way: pass ch1 {\"uuid\": <book>, \"channel\": <n>}, "
            "or name custodian_principal_book and custodian_principal_channel in the deployment; then run the dry "
            "run again." + ELSEWHERE)
    if given and named and given != named:
        raise _Refused(
            f"the ch1 given ({given['uuid']}, channel {given['channel']}) is not the one the deployment names "
            f"({named['uuid']}, channel {named['channel']}); nothing was read or written",
            "pass the deployment's own ch1 (or leave ch1 out to use it); if the deployment's coordinates are "
            "wrong, fix them first. Then run the dry run again." + ELSEWHERE)
    if book == _coords((directory or {}).get("uuid"), (directory or {}).get("channel")):
        if given:
            raise _Refused("the ch1 given is the directory's own book, not the custodian's principal book; nothing "
                           "was read or written",
                           "pass this archive's ch1 principal book (custodian_principal_book / "
                           "custodian_principal_channel), then run the dry run again." + ELSEWHERE)
        raise _Refused("the deployment record is wrong: its custodian_principal_book / custodian_principal_channel "
                       "name the directory's own book, not the custodian's principal book; nothing was read or "
                       "written",
                       "fix custodian_principal_book / custodian_principal_channel in this archive's deployment "
                       "record (or pass the right ch1 once the record agrees), then run the dry run again."
                       + ELSEWHERE)
    return book


def _archive(deployment: dict, directory: dict, ch1: Optional[dict]) -> dict:
    return {"deployment": deployment.get("deployment_name"), "genesis": deployment.get("genesis"),
            "directory_model": deployment.get("directory_model") or None,
            "directory": {"uuid": str((directory or {}).get("uuid")), "channel": (directory or {}).get("channel")},
            "ch1": ch1}


def _plan_digest(rows: list) -> str:
    """Over what the apply would write: the row, the 1.x record's bytes, its flags, the identity a `present` row
    refreshes; and, on a bound row only, the handles it binds to."""
    out = []
    for e in rows:
        r = [e.get("path"), e.get("address"), e.get("outcome"), e.get("handle"), e.get("record_sha256"),
             sorted(e.get("flags") or [])]
        if e.get("identity_sha256"):
            r.append(e["identity_sha256"])
        if e.get("binds_to"):
            r.append(e["binds_to"])
        out.append(r)
    return digest_of({"people": out})


def _identity_model(deployment: dict) -> bool:
    return (deployment.get("directory_model") or "").strip() == "identity"


def _run(ctx: Any, *, directory: dict, deployment: dict, ch1: dict, archive: dict, apply: bool,
         plan_digest: Optional[str], acknowledge_no_seats: bool, refresh_identity_people: bool,
         now: str) -> dict:
    from content import directory_identity as di  # noqa: PLC0415
    from content import directory_migration as dm  # noqa: PLC0415

    try:
        seats = _operator_seats(ctx, ch1)
    except Exception as exc:  # noqa: BLE001
        raise _Refused(
            f"could not read the operator seats on ch1 {ch1['uuid']} (channel {ch1['channel']}): "
            f"{type(exc).__name__} — nothing was written",
            "check that this ch1 is this archive's own principal book and that its key is loaded on this machine, "
            "then run the dry run again." + ELSEWHERE) from None
    bound = _bindings(seats)
    archive.update({"ch1_seats": len(seats), "ch1_bindings": len(bound)})
    stack = getattr(ctx.stack, "raw", ctx.stack)
    stack = stack() if callable(stack) else stack
    try:
        db, root = _open_settled(stack, str(directory["uuid"]), int(directory["channel"]))
        leaves = db.leaf_map()
        records = {p: json.loads(db.retrieve(p)) for p in dm.legacy_paths(leaves)}
        people = di.IdentityDirectory(di.databook_transport(db, signer=ctx.signer), key=db.key,
                                      genesis=deployment["genesis"], deployment=deployment["deployment_name"])
        n_people = len(di.handles_in(leaves))
    except ConcurrentChange:
        raise _Refused("the directory kept changing while it was being read — nothing was written",
                       "run the dry run again.") from None
    except Exception as exc:  # noqa: BLE001
        raise _Refused(f"could not open the directory ({type(exc).__name__}) — nothing was written",
                       "check the directory coordinates and that its key is loaded on this machine, then run the "
                       "dry run again." + ELSEWHERE) from None
    archive.update({"legacy_records": len(records), "people": n_people})
    if not root or (not records and not n_people):
        raise _Refused(
            "the directory book " + ("was never anchored" if not root else "holds neither 1.x records nor people")
            + " — most likely the wrong coordinates; nothing was written",
            "check the directory coordinates in the deployment (directory_databook) and run the dry run again. If "
            "they are right, this archive has nothing to migrate: go on to backfill_directory." + ELSEWHERE)
    if records and not seats and acknowledge_no_seats is not True:
        raise _Refused(
            "ch1 holds no operator seat while the directory holds 1.x records — most likely the wrong ch1, and "
            "with no seats the migration cannot hold back a binding seat's address; nothing was written",
            "check that ch1 is this archive's own principal book. If it is, and no seat on this archive was ever "
            "filed on ch1, run the dry run again with acknowledge_no_seats: true." + ELSEWHERE)

    held, todo = [], {}
    for path, rec in records.items():
        row = held_back(path, rec, people, bound)
        if row:
            held.append(row)
        else:
            todo[path] = rec
    actor = getattr(ctx.signer, "ss58_address", None) or "custodian"

    def rows_of(report: dict) -> list:
        rows = sorted(held + report["people"], key=lambda e: e["path"])
        for e in rows:
            e["record_sha256"] = _sha(records.get(e["path"]))
            if e.get("outcome") == "present" and e.get("handle"):
                e["identity_sha256"] = _sha(people.identity(e["handle"]))
        return rows

    plan = rows_of(dm.migrate(todo, people, actor=actor, now=now, apply=False))
    digest = _plan_digest(plan)
    rows = plan
    if apply:
        if _identity_model(deployment) and refresh_identity_people is not True:
            raise _Refused(
                "this archive already names directory_model \"identity\": the apply would refresh migrated people "
                "from their 1.x records and could undo edits made on the Identity page; nothing was written",
                "use backfill_directory for this archive (its phase 1 migrates 1.x records and never refreshes "
                "anyone), after re-running the binding seats in `bound`; then rename_directory_people. Only to "
                "overwrite people from 1.x on purpose, apply with refresh_identity_people: true." + ELSEWHERE)
        if plan_digest != digest:                         # planned from THIS read: what the apply writes below
            raise _Refused("the apply carries no plan_digest" if not plan_digest else
                           "the archive changed since the dry run (its plan_digest no longer matches)",
                           "nothing was written: run this archive's dry run again, read it, and apply with ITS "
                           "plan_digest." + ELSEWHERE)
        rows = sorted(held + dm.migrate(todo, people, actor=actor, now=now, apply=True)["people"],
                      key=lambda e: e["path"])
        for e, p in zip(rows, plan):
            e["record_sha256"] = p["record_sha256"]
        _pinned_anchor(db, root, signer=ctx.signer, now=now)   # pinned to the root this plan was read from
    counts: dict = {}
    for e in rows:
        counts[e["outcome"]] = counts.get(e["outcome"], 0) + 1
    return {"apply": apply, "people": rows, "counts": counts, "plan_digest": digest,
            "bound": [{"address": e["seat"], "binds_to": e["binds_to"], "path": e["path"], "retry": SEAT_RETRY}
                      for e in held]}


def _next(deployment: dict, report: dict, *, applied: bool) -> str:
    bound = len(report["bound"])
    if _identity_model(deployment):
        if applied:                                  # refresh_identity_people: the operator chose the refresh
            steps = ["check the Identity page"]
            if bound:
                steps.append(f"re-run the {bound} binding seat(s) in `bound` (the identity model binds them)")
            steps += ["backfill_directory (dry run, then apply with its digest)",
                      "rename_directory_people (dry run, then apply with its digest)"]
            return "next on this archive: " + "; then ".join(steps)
        steps = ([f"re-run the {bound} binding seat(s) in `bound` (the identity model binds them)"] if bound else [])
        steps += ["backfill_directory (dry run, then apply with its digest)",
                  "rename_directory_people (dry run, then apply with its digest)"]
        return ("this archive already names directory_model \"identity\", so this tool's apply is refused (it "
                "would refresh people from 1.x over Identity-page edits); next on this archive: "
                + "; then ".join(steps))
    if applied:
        steps = ["backfill_directory (dry run, then apply with its digest)", "check the Identity page",
                 "name directory_model \"identity\""]
    else:
        steps = ["on the operator's word, apply with this plan_digest", "backfill_directory",
                 "name directory_model \"identity\""]
    if bound:
        steps += [f"re-run the {bound} binding seat(s) in `bound` (join_accept after a fresh seat_preview; refused "
                  "or unbinding until the model is named)", "run directory_overview / the backfill dry run again"]
    steps.append("rename_directory_people (dry run, then apply with its digest)")
    return "next on this archive: " + "; then ".join(steps)


@tool("migrate_directory")
def migrate_directory(ctx: Any, *, directory: dict, deployment: dict, ch1: Optional[dict] = None,
                      apply: bool = False, plan_digest: Optional[str] = None, acknowledge_no_seats: bool = False,
                      refresh_identity_people: bool = False, committed_at: Optional[str] = None) -> dict:
    """Plan (default) or apply the migration of one archive's directory. `ch1` is the custodian's principal book
    (default: the deployment's `custodian_principal_book` / `custodian_principal_channel`); an apply needs the dry
    run's `plan_digest`. The report names addresses and handles, counts and flags — never a name or an email."""
    from content import directory_migration as dm  # noqa: PLC0415

    now = committed_at or _now_iso()
    deployment = deployment or {}
    head: dict = {"tool": "migrate_directory", "archive": _archive(deployment, directory, ch1)}
    rerun = "nothing of this run landed: run this archive's dry run again, then apply with its new digest." + ELSEWHERE
    try:
        book = _ch1_of(ch1, deployment, directory)
        head["archive"]["ch1"] = book
        report = _run(ctx, directory=directory, deployment=deployment, ch1=book, archive=head["archive"],
                      apply=bool(apply), plan_digest=plan_digest, acknowledge_no_seats=acknowledge_no_seats,
                      refresh_identity_people=refresh_identity_people, now=now)
    except _Refused as exc:
        return {**head, "status": "refused", "reason": exc.reason, "next": exc.next_step}
    except ConcurrentChange:
        return {**head, "status": "failed", "reason": "the directory changed while migrating", "next": rerun}
    except AnchorRaised as exc:                # the anchor itself raised: say whether it landed
        return {**head, "status": "failed", "landed": exc.landed, "reason": anchor_failure(exc, ""),
                "next": "run this archive's dry run again: it shows what landed (a landed person reads as "
                        "present)." + ELSEWHERE}
    except dm.MigrationFailed as exc:          # names the record's PATH and the error's type — nothing personal
        return {**head, "status": "failed", "reason": f"the migration stopped at {exc} before anchoring",
                "next": "fix that 1.x record, then " + rerun}
    except Exception as exc:  # noqa: BLE001 — nothing anchored: the run is re-runnable from the start
        return {**head, "status": "failed", "reason": f"the migration failed before anchoring ({type(exc).__name__})",
                "next": rerun}
    return {**head, "status": "done" if apply else "planned", **report,
            "next": _next(deployment, report, applied=bool(apply))}
