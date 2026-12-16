"""Directory READS for the custodian console (docs/directory-and-team-roles-plan.md §5, C1): who is in the
directory, and who an address belongs to. Read-only: these open the directory Databook with the custodian's
key, read, and never anchor. They read the book through `directory_cache.snapshot_book`: the loaded book is
reused while its anchored root has not moved (see that module for what is cached and what invalidates it).

THEY RETURN PERSONAL DATA (names, emails) — by design, to the custodian's own console session, which shows them
only to a signed-in member allowed to see the directory and holds them in memory only. Nothing here logs a value;
an error names its type."""
from __future__ import annotations

from typing import Any, Optional

from .. import directory_cache
from ..registry import tool

MAX_RESOLVE = 500


def display_name(doc: Optional[dict]) -> Optional[str]:
    """The person's full name: `full_name`, else first + last, else None."""
    if not doc:
        return None
    if doc.get("full_name"):
        return doc["full_name"]
    parts = [doc.get("first_name"), doc.get("last_name")]
    name = " ".join(p for p in parts if p)
    return name or None


def _people(ctx: Any, directory: dict, deployment: dict):
    from content import directory_identity as di  # noqa: PLC0415

    stack = getattr(ctx.stack, "raw", ctx.stack)
    stack = stack() if callable(stack) else stack
    # READ ONLY: a SnapshotBook has no write verb, so the transport's write and blob upload cannot run
    db = directory_cache.snapshot_book(stack, str(directory["uuid"]), int(directory["channel"]))
    return db, di.IdentityDirectory(di.databook_transport(db, signer=None), key=db.key,
                                    genesis=deployment["genesis"], deployment=deployment["deployment_name"])


def _summary(handle: str, doc: dict, actant: dict) -> dict:
    return {"handle": handle, "name": display_name(doc), "first_name": doc.get("first_name"),
            "last_name": doc.get("last_name"), "email": doc.get("email"),
            "email_confirmed": bool(doc.get("email_confirmed")), "status": doc.get("status", "active"),
            "addresses": [{k: a.get(k) for k in ("address", "status", "device", "via", "added_at", "changed_at")}
                          for a in doc.get("addresses") or []],
            "projects": doc.get("projects") or [], "role": doc.get("role"),
            "environments": len(actant.get("processing_environments") or []),
            # merged into someone else (directory_merge_people): kept as a record, never a current person
            "retired": actant.get("status") == "retired",
            # their fixed readable slug (identity); None for a person whose slug is still to be typed. No
            # namespace: nothing is placed on a person (departments are gone, design §0)
            "slug": doc.get("slug"),
            "updated_at": doc.get("updated_at")}


@tool("directory_people")
def directory_people(ctx: Any, *, directory: dict, deployment: dict) -> dict:
    """Everyone in the identity directory, one summary each (name, email, status, addresses, projects, slug)."""
    try:
        db, people = _people(ctx, directory, deployment)
        out = []
        from content import directory_identity as di  # noqa: PLC0415
        for handle in di.handles_in(db.leaf_map()):      # a pointer in EITHER family names a person
            doc, actant = people.identity(handle), people.actant(handle)
            if doc is not None and actant is not None:
                out.append(_summary(handle, doc, actant))
        return {"tool": "directory_people", "status": "done", "people": out}
    except Exception as exc:  # noqa: BLE001
        return {"tool": "directory_people", "status": "failed",
                "reason": f"could not read the directory ({type(exc).__name__})"}


@tool("directory_person")
def directory_person(ctx: Any, *, directory: dict, deployment: dict, handle: str) -> dict:
    """One person's summary, or `status: "missing"`."""
    try:
        _db, people = _people(ctx, directory, deployment)
        doc, actant = people.identity(handle), people.actant(handle)
    except Exception as exc:  # noqa: BLE001
        return {"tool": "directory_person", "status": "failed",
                "reason": f"could not read the directory ({type(exc).__name__})"}
    if doc is None or actant is None:
        return {"tool": "directory_person", "status": "missing"}
    return {"tool": "directory_person", "status": "done", "person": {
        **_summary(handle, doc, actant), "processing_environments": actant.get("processing_environments") or []}}


@tool("directory_resolve")
def directory_resolve(ctx: Any, *, directory: dict, deployment: dict, addresses: list) -> dict:
    """Who each address belongs to: `{address: {handle, name, address_status, person_status}}`; an address not in
    the directory is absent from the map. At most MAX_RESOLVE addresses per call."""
    wanted = [a for a in dict.fromkeys(addresses or []) if isinstance(a, str)]
    if len(wanted) > MAX_RESOLVE:
        return {"tool": "directory_resolve", "status": "routed",
                "reason": f"at most {MAX_RESOLVE} addresses per call"}
    try:
        _db, people = _people(ctx, directory, deployment)
        found = {}
        for a in wanted:
            try:
                r = people.resolve(a)
            except ValueError:                    # not an address: simply not in the directory
                r = None
            if r is not None:
                found[a] = {"handle": r["handle"], "name": display_name(r["identity"]),
                            "address_status": r["status"], "person_status": r["identity"].get("status", "active")}
        return {"tool": "directory_resolve", "status": "done", "people": found}
    except Exception as exc:  # noqa: BLE001
        return {"tool": "directory_resolve", "status": "failed",
                "reason": f"could not read the directory ({type(exc).__name__})"}


@tool("directory_inventory")
def directory_inventory(ctx: Any, *, directory: dict, deployment: dict) -> dict:
    """STEP 0 of the actants PR A (docs/actants-and-invites-design.md §10): a READ-ONLY count of what a live
    directory holds, so the migration plan is written from facts. It reads leaf PATHS only (never a record, a
    name, an email or an address), opens the book with the custodian's key, anchors nothing and writes nothing.
    It is run only on the person's word (a live gate)."""
    import re  # noqa: PLC0415

    from content import directory_identity as di  # noqa: PLC0415
    from content import directory_migration as dm  # noqa: PLC0415

    try:
        db, _people_dir = _people(ctx, directory, deployment)
        paths = list(db.leaf_map())
    except Exception as exc:  # noqa: BLE001
        return {"tool": "directory_inventory", "status": "failed",
                "reason": f"the directory could not be read ({type(exc).__name__})"}
    legacy = {p for p in paths if p.startswith("/actants/")}
    people = {p for p in paths if p.startswith("/people/")}
    machines = re.compile(r"/machines/")
    return {"tool": "directory_inventory", "status": "done", "read_only": True,
            "directory_model": (deployment.get("directory_model") or "").strip() or "(unset)",
            "leaves": len(paths),
            "legacy_1x_records": len(dm.legacy_paths(paths)),
            "actant_pointers": len(di.handles_in(legacy)),
            "people_pointers": len(di.handles_in(people)),
            "handles_in_either_family": len(di.handles_in(paths)),
            "address_entries": len([p for p in paths if re.match(r"^/(?:[^/]/){%d}[^/]+\.yobj$" % di.ADDRESS_SHARD, p)
                                    and p.rsplit("/", 1)[-1].removesuffix(".yobj").startswith(p[1:2 * di.ADDRESS_SHARD:2])]),
            "machine_and_agent_records_under_actants": len([p for p in legacy if machines.search(p)]),
            "machine_and_agent_records_under_people": len([p for p in people if machines.search(p)]),
            "availability_records_under_actants": len([p for p in legacy if p.endswith("/availability.yobj")]),
            "availability_records_under_people": len([p for p in people if p.endswith("/availability.yobj")]),
            "caveat": "the leaves are the book's at `anchored_root` (the chain's root, read at the start of this "
                      "call); a leaf staged by an earlier session and never anchored is not counted",
            "anchored_root": _anchored_root_of(db),
            "indexes": sorted(p for p in paths if p in (di.EMAIL_INDEX_PATH, di.SLUG_INDEX_PATH,
                                                         di.PEOPLE_EMAIL_INDEX_PATH, di.PEOPLE_SLUG_INDEX_PATH))}


def _anchored_root_of(db: Any) -> Optional[str]:
    if getattr(db, "anchored_root", None):            # a SnapshotBook: the root its leaves are read at
        return db.anchored_root
    try:
        return db.archiver.mnembook.channel_custodian_metadata(db.channel_id) or None
    except Exception:  # noqa: BLE001 — a double without a chain
        return None
