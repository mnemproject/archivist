"""`backfill_directory` — bring everyone ALREADY seated into the identity directory (the directory-done-properly
plan of 2026-11-29, A-4). Dry run by default; re-runnable; one archive at a time, on the custodian's word.

Three phases, in order:

  1. LEGACY RECORDS — every actant 1.x record NOT yet migrated is written into the identity model beside it (the
     A6 migration, `content.directory_migration.migrate`). A record whose person is already in the identity model
     is reported `present` and NOT refreshed: once someone is a person here, the Identity page is where they are
     edited, and a re-run must never put a 1.x name or status back over a custodian's edit.
  2. SEATED BUT UNRECORDED — every ACTIVE operator seat on ch1 (`members/active/…`) whose address the directory
     does not hold (and that no legacy record claims) is added as a person, into the CANONICAL principal book of
     the seat's channel, only when the address is really seated there (an actant on that channel) and that book is
     not the custodian's escrow home — the same guards as `refile_identity`. The name and email are what the
     person declared in the principal filed in their own book (`/principals/*.yobj`), the email UNCONFIRMED; a
     book holding none, or more than one, for that address gets no name and is flagged for the custodian.
     A BINDING SEAT is never added: a seat record (`operator_seat` 1.3.0) that names `binds_to` (an
     `attach_handle` or `machine_of` seat) joined a person ALREADY here, so its address is no person of its own.
     When its directory step was deferred, the backfill does not bind it either (it has neither the invite nor
     the machine confirmation the seat checks): the row is `bound_skip`, flagged with the retry — the seat again
     (`join_accept` after a fresh `seat_preview`), as `refile_identity` says. A legacy record (phase 1) that
     lists such an address is held back the same way until the seat has run again.
  3. THE PERSON'S OWN COPY — every person's `/identity.json` is filed (or refreshed) in the principal book of each
     of their active or pending addresses. The dry run compares with what is there, so a settled archive plans
     nothing.

APPLY WRITES WHAT THE DRY RUN SHOWED: an apply carries the dry run's `plan_digest` (over every row: address,
outcome, handle, copy); the tool works the plan out again first and refuses when it moved. The directory's writes
(phases 1-2) land under ONE pinned anchor: a concurrent writer fails the run, which then anchors nothing and is
re-run. Each copy anchors its own principal book; a copy that fails is reported for `refile_identity`.

The REPORT names addresses and handles only — never a name or an email. After an applied backfill has been
checked, the archive is switched on by naming `directory_model: "identity"` in its config (mnem.com:
`ops/set-custodian-directory.py --model identity`)."""
from __future__ import annotations

import json
from typing import Any, Optional

from ..registry import tool
from .identity_admin import _operator_seats, _raw
from .onboarding import ConcurrentChange, _anchored_root, _now_iso, _open_loaded, _pinned_anchor, anchor_failure
from .seat_records import digest_of, file_identity_copy


class PlanMoved(RuntimeError):
    """The archive changed between the dry run the custodian read and this apply."""


def _seat_principals(raw: Any, address: str, pb: dict) -> list:
    """Every principal in the seat's principal book that names `address`."""
    book = _open_loaded(raw, str(pb["uuid"]), int(pb["channel"]), key=raw.key_for(str(pb["uuid"])))
    found = []
    for path in sorted(book.leaf_map()):
        if not path.startswith("/principals/") or not path.endswith(".yobj"):
            continue
        try:
            rec = json.loads(book.retrieve(path))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(rec, dict) and rec.get("address") == address:
            found.append(rec)
    return found


def _declared(principal: dict) -> dict:
    from content import directory_identity as di  # noqa: PLC0415

    prof = principal.get("profile") or {}
    name = principal.get("display_name") or prof.get("full_name") or None
    email = prof.get("email")
    return {"full_name": name.strip() if isinstance(name, str) and name.strip() else None,
            "email": di.usable_email(email) if isinstance(email, str) else None}


def _seated_ok(raw: Any, address: str, pb: dict) -> Optional[str]:
    """Why `address` may NOT be put into `pb` (the refile_identity guards), or None when it may."""
    from content.book_id import book_uuid as _canonical  # noqa: PLC0415

    from .onboarding import refuse_escrow_home  # noqa: PLC0415

    if _canonical(raw.mnembook.genesis_hash(), int(pb["channel"])) != str(pb["uuid"]):
        return "the seat's principal book is not the canonical book of its channel"
    try:
        refuse_escrow_home(raw, str(pb["uuid"]), where="backfill")
    except ValueError:
        return "the seat names the custodian's own principal book"
    seated = getattr(raw.mnembook, "channel_actants", None)
    if seated is None or address not in set(seated(int(pb["channel"])) or ()):
        return "the address is not seated on its principal book's channel"
    return None


def _bindings(seats: list) -> dict:
    """address → the handles its ch1 seat records BIND it to (`binds_to`, or `machine_of` alone), over EVERY
    active record for the address — one binding record is enough to hold the address back, whatever the others
    say. A value that is not a handle string is kept as "?" (still a binding: fail closed)."""
    out: dict = {}
    for seat in seats:
        for key in ("binds_to", "machine_of"):
            if seat.get(key) is not None:
                v = seat[key]
                out.setdefault(seat["address"], set()).add(v if isinstance(v, str) and v else "?")
    return {a: sorted(h) for a, h in out.items()}


def _bound_flag(handles: list) -> str:
    return (f"a binding seat (binds_to {' / '.join(handles)}): the address joins that person and never becomes "
            "a person of its own — the retry is the seat again (join_accept after a fresh seat_preview), not "
            "the backfill or refile_identity")


def held_back(path: str, rec: Any, people: Any, bound: dict) -> Optional[dict]:
    """The `bound_skip` row for a 1.x record that lists — as its primary or a further address — the address of a
    BINDING seat the directory does not hold yet, or None. Such a record is never migrated: its address joins the
    person the seat names, through the seat's own retry (shared by `backfill_directory` and `migrate_directory`)."""
    from content import directory_migration as dm  # noqa: PLC0415

    address = rec.get("address") if isinstance(rec, dict) else None
    if not isinstance(address, str):
        return None

    def _unplaced(a: str) -> bool:
        if a not in bound:
            return False
        try:
            return people.resolve(a) is None
        except ValueError:
            return True

    for a in [address] + [r["address"] for r in dm._rows(rec)]:
        if _unplaced(a):
            return {"path": path, "address": address, "outcome": "bound_skip", "binds_to": bound[a],
                    "seat": a, "flags": [f"lists {a}, whose seat is " + _bound_flag(bound[a])]}
    return None


def _run(ctx: Any, *, directory: dict, deployment: dict, ch1: dict, apply: bool, stamp: str) -> dict:
    from content import directory_identity as di  # noqa: PLC0415
    from content import directory_migration as dm  # noqa: PLC0415

    signer = getattr(ctx, "signer", None)
    actor = getattr(signer, "ss58_address", None) or "custodian"
    raw = _raw(ctx)
    db = _open_loaded(raw, str(directory["uuid"]), int(directory["channel"]))
    root = _anchored_root(db)
    people = di.IdentityDirectory(di.databook_transport(db, signer=signer), key=db.key,
                                  genesis=deployment["genesis"], deployment=deployment["deployment_name"])

    seats = _operator_seats(ctx, ch1)
    bound = _bindings(seats)

    # 1 · legacy records — only those not migrated yet
    legacy, todo = [], {}
    for path in dm.legacy_paths(db.leaf_map()):
        rec = json.loads(db.retrieve(path))
        address = rec.get("address") if isinstance(rec, dict) else None
        known = people.resolve(address) if isinstance(address, str) and di.is_ss58(address) else None
        if known is not None and known["identity"]["addresses"][0]["address"] == address:
            legacy.append({"path": path, "address": address, "handle": known["handle"], "outcome": "present",
                           "flags": ["already a person: edited on the Identity page, not refreshed from 1.x"]})
        else:
            held = held_back(path, rec, people, bound)
            if held:                                     # a binding seat's address: never placed from 1.x
                legacy.append(held)
                continue
            todo[path] = rec
    migrated = dm.migrate(todo, people, actor=actor, now=stamp, apply=apply)
    legacy += migrated["people"]

    # which addresses phase 1 places (primary AND every further address a record lists)
    claimed: dict = {}
    for path, rec in todo.items():
        if not isinstance(rec, dict) or not rec.get("address"):
            continue
        for row in [{"address": rec["address"]}] + dm._rows(rec):
            claimed.setdefault(row["address"], rec["address"])

    # 2 · seated but unrecorded
    seated, seen = [], set()
    for seat in seats:
        address, pb = seat["address"], seat.get("principal_book")
        if address in seen:
            continue
        seen.add(address)
        entry = {"address": address, "flags": []}
        try:
            known = people.resolve(address)
        except ValueError:
            seated.append({**entry, "outcome": "skip", "flags": ["not an address"]})
            continue
        if known is not None:
            continue
        if address in bound:                             # never a second person; never bound here either
            seated.append({**entry, "outcome": "bound_skip", "binds_to": bound[address],
                           "flags": [_bound_flag(bound[address])]})
            continue
        if address in claimed:
            if claimed[address] != address:
                legacy_flag = f"listed in the legacy record of {claimed[address]}: joins that person"
                for e in legacy:
                    if e.get("address") == claimed[address]:
                        e["flags"].append(f"also places the seated address {address}")
                seated.append({**entry, "outcome": "joins", "flags": [legacy_flag]})
            continue
        if not pb:
            seated.append({**entry, "outcome": "skip", "flags": ["the seat names no principal channel"]})
            continue
        why = _seated_ok(raw, address, pb)
        if why:
            seated.append({**entry, "outcome": "skip", "flags": [why]})
            continue
        try:
            found = _seat_principals(raw, address, pb)
        except Exception as exc:  # noqa: BLE001
            found = []
            entry["flags"].append(f"their principal book could not be read ({type(exc).__name__})")
        if len(found) == 1:
            decl = _declared(found[0])
            entry["flags"].append("name and email as they declared them")
        else:
            decl = {"full_name": None, "email": None}
            if len(found) > 1:
                entry["flags"].append("more than one principal names this address: name them by hand")
        if not decl["full_name"]:
            entry["flags"].append("no name on record")
        entry["email"] = "unconfirmed" if decl["email"] else "none"
        if not apply:
            seated.append({**entry, "outcome": "add", "handle": people.planned_handle(address),
                           "principal_book": pb})
            continue
        try:
            handle = people.create(address=address, actor=actor, now=stamp, full_name=decl["full_name"],
                                   email=decl["email"], email_confirmed=False,
                                   principal_book={"uuid": str(pb["uuid"]), "channel": int(pb["channel"])},
                                   via="backfill", source="backfill")
        except di.AlreadyInDirectory:
            seated.append({**entry, "outcome": "conflict",
                           "flags": entry["flags"] + ["this address already belongs to someone — resolve by hand"]})
            continue
        seated.append({**entry, "outcome": "add", "handle": handle, "principal_book": pb})

    wrote = apply and (any(e.get("outcome") == "migrate" for e in migrated["people"])
                       or any(e.get("outcome") == "add" for e in seated))
    if wrote:
        _pinned_anchor(db, root, signer=signer, now=stamp)

    # 3 · the person's own copy (compared with what is there, on a dry run)
    copies, done = [], set()

    def _copy(handle: str, address: str, pb: Optional[dict], doc: Optional[dict]) -> None:
        if address in done:
            return
        done.add(address)
        item = {"handle": handle, "address": address}
        if not pb:
            copies.append({**item, "copy": "no principal book on record"})
            return
        try:
            if not apply:
                if doc is None:
                    copies.append({**item, "copy": "would file"})
                    return
                book = _open_loaded(raw, str(pb["uuid"]), int(pb["channel"]), key=raw.key_for(str(pb["uuid"])))
                have = book.retrieve(di.PRINCIPAL_IDENTITY_PATH) if book.has_path(di.PRINCIPAL_IDENTITY_PATH) else None
                same = have is not None and json.loads(have) == doc
                copies.append({**item, "copy": "unchanged" if same else ("would refresh" if have else "would file")})
                return
            item["copy"] = file_identity_copy(raw.open_book, principal_book=str(pb["uuid"]),
                                              principal_channel=int(pb["channel"]),
                                              principal_key=raw.key_for(str(pb["uuid"])), doc=doc,
                                              signer=signer, now=stamp)
        except Exception as exc:  # noqa: BLE001 — the directory stands; the copy is a follow-up
            from .onboarding import copy_deferred  # noqa: PLC0415
            item["copy"] = copy_deferred(exc)
        copies.append(item)

    for handle in di.handles_in(db.leaf_map()):
        try:
            doc = people.identity(handle)
        except Exception:  # noqa: BLE001
            continue
        for row in (doc or {}).get("addresses") or []:
            if row.get("status") in ("active", "pending"):
                _copy(handle, row["address"], row.get("principal_book"), doc)
    if not apply:                                        # people this dry run would create: planned copies
        for e in legacy:
            if e.get("outcome") == "migrate" and e.get("handle"):
                rec = todo.get(e["path"]) or {}
                _copy(e["handle"], e["address"], rec.get("principal_book") or None, None)
        for e in seated:
            if e.get("outcome") == "add":
                _copy(e["handle"], e["address"], e.get("principal_book"), None)

    for e in seated:
        e.pop("principal_book", None)
    counts: dict = {}
    for e in legacy:
        counts[e["outcome"]] = counts.get(e["outcome"], 0) + 1
    for e in seated:
        counts["seated_" + e["outcome"]] = counts.get("seated_" + e["outcome"], 0) + 1
    for c in copies:
        v = c["copy"]
        key = ("copy_filed" if v.startswith("/") else "copy_unchanged" if v == "unchanged" else
               "copy_would_file" if v in ("would file", "would refresh") else
               "copy_no_book" if v.startswith("no principal") else "copy_deferred")
        counts[key] = counts.get(key, 0) + 1
    return {"apply": apply, "legacy": legacy, "seated": seated, "copies": copies, "counts": counts}


def _plan_digest(report: dict) -> str:
    def row(e: dict, *head: Any) -> list:
        # a binding seat's row also carries the handles it names; every other row is as before (same digest)
        return [*head, e["binds_to"]] if e.get("binds_to") else list(head)

    return digest_of({
        "legacy": [row(e, e.get("path"), e.get("address"), e.get("outcome"), e.get("handle"))
                   for e in report["legacy"]],
        "seated": [row(e, e.get("address"), e.get("outcome"), e.get("handle")) for e in report["seated"]],
        "copies": [[c["address"], c["handle"], c["copy"]] for c in report["copies"]]})


def backfill(ctx: Any, *, directory: dict, deployment: dict, ch1: dict, apply: bool = False,
             plan_digest: Optional[str] = None, now: Optional[str] = None) -> dict:
    """The dry run (`apply` false: the report and its `plan_digest`), or — with the digest of the dry run the
    custodian read — the apply of exactly that plan (refused with `PlanMoved` when it changed)."""
    stamp = now or _now_iso()
    plan = _run(ctx, directory=directory, deployment=deployment, ch1=ch1, apply=False, stamp=stamp)
    digest = _plan_digest(plan)
    if not apply:
        return {**plan, "plan_digest": digest, "next": None}
    if plan_digest != digest:
        raise PlanMoved()
    done = _run(ctx, directory=directory, deployment=deployment, ch1=ch1, apply=True, stamp=stamp)
    return {**done, "plan_digest": digest,
            "next": "check the people on the Identity page, then name directory_model \"identity\" for this archive"}


@tool("backfill_directory")
def backfill_directory(ctx: Any, *, directory: dict, deployment: dict, ch1: dict, apply: bool = False,
                       plan_digest: Optional[str] = None, committed_at: Optional[str] = None) -> dict:
    """Plan (default) or apply the backfill of one archive's directory: legacy records, seated-but-unrecorded
    operators, and every person's /identity.json copy. An apply needs the dry run's `plan_digest`. The report
    names addresses and handles only."""
    from content import directory_migration as dm  # noqa: PLC0415

    try:
        report = backfill(ctx, directory=directory, deployment=deployment, ch1=ch1, apply=bool(apply),
                          plan_digest=plan_digest, now=committed_at)
    except PlanMoved:
        return {"tool": "backfill_directory", "status": "refused",
                "reason": "the archive changed since the dry run; read it again — nothing was written"}
    except ConcurrentChange:
        return {"tool": "backfill_directory", "status": "failed",
                "reason": "the directory changed while backfilling; nothing of this run landed in it — re-run"}
    except dm.MigrationFailed as exc:
        return {"tool": "backfill_directory", "status": "failed",
                "reason": f"a legacy record stopped the run at {exc} before anchoring — fix it and re-run"}
    except Exception as exc:  # noqa: BLE001
        return {"tool": "backfill_directory", "status": "failed",
                "reason": anchor_failure(exc, f"the backfill stopped ({type(exc).__name__}); its writes are "
                                              "idempotent — read the dry run again and re-run")}
    return {"tool": "backfill_directory", "status": "done" if apply else "planned", **report}
