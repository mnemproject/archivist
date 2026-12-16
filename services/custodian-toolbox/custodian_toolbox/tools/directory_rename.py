"""`rename_directory_people`: the copy of Actants PR A2 (docs/actants-and-invites-design.md §3, "Who writes the copy,
and how it is approved"; §10 row A2). Dry run by default; one archive at a time, on the custodian's word.

Since PR A every writer writes both path families, and since PR B every machine record is `machine` 1.3.0 at both
paths. What was written BEFORE them sits in the legacy family only. This tool copies it across, and nothing else:

  1. PERSONS: each 2.x person pointer with no `/people/` copy gets one (mnem-core's own repair,
     `IdentityDirectory._finish_pointers`: the same record as a `person`, without `namespace`).
  2. INDEXES: the email and slug indexes. A missing `/people/` copy is the legacy one as it is; an existing one only
     gains the rows it lacks (`extend`, with the count). A row the two copies map to different handles is never
     changed: the index is skipped, "resolve by hand", and nothing is written to it.
  3. ADDRESS ENTRIES: each entry with no `person` field gets it (`_file_address`: both links, `address` 2.3.0).
  4. MACHINES: each machine record still owned by a root address is re-keyed by the handle that address resolves
     to, as `machine` 1.3.0 (`owner: {handle}`), and filed at BOTH paths through PR B's writer
     (`directory_machine.file_machine`: every wall runs again). Its `kind` is written as it READS today: a record
     filed before 1.3.0 with no kind reads as `workstation` (§7.7 item 2), so it is written `workstation` and the
     row says so; nobody is reclassified by the copy. A handle-owned record with no `/people/` copy gets one.
  5. AGENTS AND AVAILABILITY follow their machine: a `/people/` copy of each, rebuilt by its builder.

Nothing that already has a `/people/` copy is rewritten (an index only gains rows): where the two copies differ, the
readers already take the stricter value and report a finding, and this tool reports the same findings without
picking a side. Two legacy records that land on ONE `/people/` path (after a merge, the source's and the target's
machine of the same name, or both availability records) are never copied over each other: the second is skipped,
naming the first. A re-key the person should judge says so in its row: one through a merge, one whose root address
is revoked or rotated, one whose person is suspended or revoked.

THE DRY RUN IS THE WRITE LIST. The plan is made by running those writers against the directory book behind a proxy
that RECORDS every write instead of making it (`_Recorder`). The dry run lists every write (path, yType, sha256 of
its bytes) and returns a `plan_digest` over them and over every row it skips. An apply must carry that digest: it
works the plan out again on a freshly loaded book, refuses (`PlanMoved`) when the digest differs, and otherwise
files exactly the recorded writes, so the copy writes what the dry run showed, byte for byte. They land under ONE
anchor pinned to the root the plan was made from: a concurrent writer fails the run (`ConcurrentChange`), and
nothing of it lands. The result is then read back from a freshly loaded book.

The REPORT names handles, addresses, machine and agent names only: never a person's name or email (those live in
the sealed identity document, which the copy never opens for writing and never re-seals: no new identity blob)."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any, Optional

from ..registry import tool
from .identity_admin import _raw
from .onboarding import AnchorRaised, ConcurrentChange, _anchored_root, _now_iso, _open_loaded, _pinned_anchor
from .seat_records import digest_of

#: an address entry's path: four single-character shards of the address, then the address (`address_path`)
_ENTRY_RE = re.compile(r"^/[^/]/[^/]/[^/]/[^/]/([^/]+)\.yobj\Z")


class PlanMoved(RuntimeError):
    """The directory changed between the dry run the custodian read and this apply."""


class NewIdentityDocument(RuntimeError):
    """A writer asked to seal a new identity document: the copy never does (it would be a change, not a copy)."""


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _canon(obj: dict) -> bytes:
    rec = {k: v for k, v in obj.items() if k != "ytype_version"}      # stamped by the book at file time
    return json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class _Recorder:
    """The directory book as the copy's writers see it. Every read goes to the book, or to a write this plan has
    already staged; every write is RECORDED, never made. It serves both surfaces the writers use: mnem-core's
    identity `Transport` (read, write, put_blob, read_kuri) and the Databook surface of `directory_machine`
    (has_path, read_record, list_records, define_type, file_record). It cannot anchor."""

    def __init__(self, db: Any, inner: Any):
        self.db, self._inner = db, inner
        self.staged: dict = {}            # path -> write, in the order first staged (a re-stage keeps the last)

    def _stage(self, w: dict) -> None:
        self.staged.pop(w["path"], None)
        self.staged[w["path"]] = w

    # -- the identity transport ------------------------------------------------------------------------------
    def read(self, path: str) -> Optional[bytes]:
        w = self.staged.get(path)
        if w is not None:
            return w["data"] if w["op"] == "leaf" else _canon(w["record"])
        return self.db.retrieve(path) if self.db.has_path(path) else None

    def write(self, path: str, data: bytes, ytype: str, derivative_kuris=()) -> None:
        self._stage({"op": "leaf", "path": path, "ytype": ytype, "data": bytes(data)})

    def put_blob(self, data: bytes) -> str:
        raise NewIdentityDocument("the copy seals no identity document")

    def read_kuri(self, kuri: str) -> bytes:
        return self._inner.read_kuri(kuri)

    # -- the Databook surface (directory_machine) -------------------------------------------------------------
    def has_path(self, path: str) -> bool:
        return path in self.staged or self.db.has_path(path)

    def read_record(self, path: str) -> dict:
        w = self.staged.get(path)
        if w is None:
            # the book stamps `ytype_version` at file time and a staged record has none yet: read both without it,
            # so a staged copy and the record it copies compare equal (no false `agent_differs` finding)
            rec = self.db.read_record(path)
            if isinstance(rec, dict):
                rec.pop("ytype_version", None)
            return rec
        if w["op"] == "leaf":
            return json.loads(w["data"])
        return copy.deepcopy(w["record"])

    def retrieve(self, path: str, key: Any = None) -> bytes:           # `read_local_type`'s read
        from content.navigate import NotInTree  # noqa: PLC0415

        w = self.staged.get(path)
        if w is not None and w["op"] == "type":
            return _canon(w["type"])
        if not self.db.has_path(path):
            raise NotInTree(path)
        return self.db.retrieve(path)

    def list_records(self, folder: str, *, where: Any = None) -> list:
        prefix = f"/{folder.strip('/')}/"
        paths = {p for p in self.db.leaf_map() if p.startswith(prefix) and p.endswith(".yobj")}
        paths |= {p for p, w in self.staged.items() if w["op"] != "type" and p.startswith(prefix)
                  and p.endswith(".yobj")}
        out = []
        for p in sorted(paths):
            rec = self.read_record(p)
            if where is None or where(rec):
                out.append(rec)
        return out

    def define_type(self, type_doc: dict, *, signer: Any, if_absent: bool = True) -> None:
        from content.book_local_types import (TYPE_ABSENT, TYPE_STALE, local_type_path,  # noqa: PLC0415
                                              local_type_state)

        if local_type_state(self, type_doc, key=self.db.key) in (TYPE_ABSENT, TYPE_STALE):
            self._stage({"op": "type", "path": local_type_path(type_doc["name"]), "type": copy.deepcopy(type_doc)})

    def file_record(self, yobj: dict, path: str, *, signer: Any, ytype: Optional[str] = None, anchor: bool = False,
                    committed_at: Optional[str] = None) -> tuple:
        if anchor:
            raise RuntimeError("the copy anchors once, at the end")
        self._stage({"op": "record", "path": path, "ytype": ytype, "record": copy.deepcopy(yobj)})
        return None, path

    def anchor(self, **_kw: Any) -> None:
        raise RuntimeError("the copy anchors once, at the end")

    # -- what was recorded ----------------------------------------------------------------------------------
    def writes(self) -> list:
        out = []
        for w in self.staged.values():
            if w["op"] == "leaf":
                out.append({"op": "leaf", "path": w["path"], "ytype": w["ytype"], "sha256": _sha(w["data"])})
            elif w["op"] == "record":
                out.append({"op": "record", "path": w["path"], "ytype": w["ytype"],
                            "sha256": _sha(_canon(w["record"]))})
            else:
                out.append({"op": "type", "path": w["path"], "ytype": w["type"]["name"],
                            "version": w["type"].get("$version"), "sha256": _sha(_canon(w["type"]))})
        return out


def _rekeyed(rec: dict, handle: str) -> tuple:
    """`rec` (a machine record owned by a root address) as the `machine` 1.3.0 record owned by `handle`, and the
    flags the custodian should read. `person` stays: it is the old-path key (design §3), so the old copy is
    re-filed at the same path and the uuid is unchanged. Raises ValueError when the builder refuses it."""
    from content import directory_machine as dm  # noqa: PLC0415

    base = dm.upgrade_machine(rec)
    flags = []
    if rec.get("kind") is None:
        flags.append("no kind on record: written as it reads, workstation (design §7.7 item 2), not reclassified")
    if dm.machine_holds_root(base):
        flags.append("holds_root dropped: a handle-owned machine records no root (display flag only)")
    new = dm.build_machine(base["person"], base["machine"], addresses=dm.machine_address_entries(base),
                           spec=base["spec"], fingerprint=base.get("fingerprint"), joined_at=base["joined_at"],
                           status=base["status"], retired_at=base.get("retired_at"), owner={"handle": handle},
                           kind=dm.kind_of(base))
    return new, flags


def _plan(db: Any, *, signer: Any, deployment: dict, stamp: str) -> dict:
    """Every write of the copy, recorded against `db` (nothing is written), and one row per record looked at."""
    from content import directory_identity as di  # noqa: PLC0415
    from content import directory_machine as dm  # noqa: PLC0415
    inner = di.databook_transport(db, signer=signer)
    rec = _Recorder(db, inner)
    people = di.IdentityDirectory(di.Transport(read=rec.read, write=rec.write, put_blob=rec.put_blob,
                                               read_kuri=rec.read_kuri),
                                  key=db.key, genesis=deployment["genesis"], deployment=deployment["deployment_name"])
    leaves = sorted(db.leaf_map())
    findings: list = []

    # 1 · person pointers (and which addresses a merge moved: a re-key through one is flagged for the person)
    persons, merged_from = [], {}
    for handle in di.handles_in(leaves):
        target = people.merged_into(handle)
        if target is not None:
            for r in (people.identity(handle) or {}).get("addresses") or []:
                merged_from[r.get("address")] = (handle, target)
        legacy, person = people.pointers(handle)
        if legacy is None and person is None:
            persons.append({"handle": handle, "outcome": "skip",
                            "flags": ["not a person pointer of this directory (another tenant or type)"]})
        elif person is not None:
            people.actant(handle)                       # a disagreement between the copies is a finding
            persons.append({"handle": handle, "outcome": "present",
                            "flags": [] if legacy is not None else ["no legacy copy (not this tool's to write)"]})
        else:
            people._finish_pointers(handle)
            persons.append({"handle": handle, "outcome": "copy", "status": legacy.get("status")})

    # 2 · the two indexes
    indexes = []
    for name, legacy_path, new_path, ytype, maps in (
            ("emails", di.EMAIL_INDEX_PATH, di.PEOPLE_EMAIL_INDEX_PATH, di.EMAIL_INDEX_YTYPE, ("emails",)),
            ("slugs", di.SLUG_INDEX_PATH, di.PEOPLE_SLUG_INDEX_PATH, di.SLUG_INDEX_YTYPE, ("slugs", "person_ids"))):
        old, have = people._yobj(legacy_path), people._yobj(new_path)
        if old is None:
            indexes.append({"index": name, "outcome": "none"})
            continue
        if have is None:                                # no /people/ copy: the legacy one, as it is
            di._validate(old)
            rec.write(new_path, di._dump(old), ytype, [])
            indexes.append({"index": name, "outcome": "copy"})
            continue
        # a /people/ copy exists: rows are only ADDED to it, never changed. A digest the two copies map to
        # different handles is the custodian's to resolve; the copy then writes nothing to this index.
        want, added, clash = copy.deepcopy(have), 0, 0
        for m in maps:
            for digest, handle in sorted((old.get(m) or {}).items()):
                cur = (have.get(m) or {}).get(digest)
                if cur is None:
                    want.setdefault(m, {})[digest] = handle
                    added += 1
                elif cur != handle:
                    clash += 1
        if clash:
            indexes.append({"index": name, "outcome": "skip", "flags": [
                f"{clash} row(s) name a different handle in the /people/ copy: resolve by hand (nothing written)"]})
            continue
        if not added:
            indexes.append({"index": name, "outcome": "present"})
            continue
        if str(old.get("updated_at") or "") > str(want.get("updated_at") or ""):
            want["updated_at"] = old["updated_at"]
        di._validate(want)
        rec.write(new_path, di._dump(want), ytype, [])
        indexes.append({"index": name, "outcome": "extend", "rows_added": added})

    # 3 · address entries: the `person` link
    addresses = []
    for path in leaves:
        m = _ENTRY_RE.match(path)
        if m is None or not di.is_ss58(m.group(1)) or di.address_path(m.group(1)) != path:
            continue
        address = m.group(1)
        entry = people._yobj(path)
        if not isinstance(entry, dict) or di.ytype_name(entry.get("ytype", "")) != "address" \
                or entry.get("address") != address:
            continue
        row = {"address": address}
        handle = di.IdentityDirectory._handle_of(entry)
        if entry.get("person"):
            addresses.append({**row, "handle": handle, "outcome": "present"})
        elif handle is None:
            addresses.append({**row, "outcome": "skip", "flags": ["the entry's link is malformed"]})
        elif people.actant(handle) is None:
            addresses.append({**row, "handle": handle, "outcome": "skip",
                              "flags": ["the entry names no person in this directory"]})
        else:
            people._file_address(address, handle)
            addresses.append({**row, "handle": handle, "outcome": "copy"})

    # 4 · machine records: re-keyed by handle (PR B's writer files both copies)
    machines, copied_hosts = [], {}
    claimed: dict = {}                                  # /people/ path -> the legacy path this run copies to it
    legacy_records = rec.list_records(dm.ACTANTS_FOLDER, where=lambda r: r.get("ytype") in (
        dm.MACHINE_YTYPE, dm.AGENT_IDENTITY_YTYPE, dm.AVAILABILITY_YTYPE))
    for m_rec in [r for r in legacy_records if r.get("ytype") == dm.MACHINE_YTYPE]:
        owner = dm.owner_of(m_rec)
        row = {"person": m_rec.get("person"), "machine": m_rec.get("machine")}
        if owner is None or owner[0] == "department" or not isinstance(m_rec.get("person"), str):
            machines.append({**row, "outcome": "skip", "flags": ["not a person's machine record"]})
            continue
        try:
            old_path = dm.machine_path(m_rec["person"], m_rec["machine"])
        except ValueError:
            machines.append({**row, "outcome": "skip", "flags": ["its person or name is malformed"]})
            continue
        if owner[0] == "handle":
            handle, new, flags = owner[1], m_rec, []
        else:
            try:
                who = people.resolve(owner[1])
            except ValueError:
                who = None
            if who is None:
                machines.append({**row, "outcome": "skip",
                                 "flags": ["its person's address is not in the identity directory"]})
                continue
            handle = who["handle"]
            judge = []
            if owner[1] in merged_from:
                src, tgt = merged_from[owner[1]]
                judge.append(f"via the merge of {src} into {tgt}")
            if who.get("status") in ("revoked", "rotated") and owner[1] not in merged_from:
                judge.append(f"its root address is {who['status']}")
            pst = (who.get("identity") or {}).get("status")
            if pst in ("suspended", "revoked"):
                judge.append(f"its person is {pst}")
            try:
                new, flags = _rekeyed(m_rec, handle)
                flags = judge + flags
            except ValueError as exc:
                machines.append({**row, "handle": handle, "outcome": "skip",
                                 "flags": [f"the 1.3.0 builder refuses it: {exc}"]})
                continue
        new_path = dm.people_machine_path(handle, m_rec["machine"])
        row = {**row, "handle": handle, "kind": dm.kind_of(new), "status": new.get("status")}
        if new_path in claimed:
            machines.append({**row, "outcome": "skip", "flags": [
                f"lands on the same /people/ path as {claimed[new_path]}, copied in this run (two records of one "
                "handle, e.g. after a merge): resolve by hand"]})
            continue
        if rec.db.has_path(new_path):
            if owner[0] == "handle":
                machines.append({**row, "outcome": "present"})
                copied_hosts[old_path] = handle
            else:
                machines.append({**row, "outcome": "skip",
                                 "flags": ["a /people/ copy exists beside a root-owned record: resolve by hand"]})
            continue
        try:
            dm.file_machine(rec, new, signer=signer, committed_at=stamp, anchor=False)
        except ValueError as exc:
            machines.append({**row, "outcome": "skip", "flags": [f"a machine wall refuses it: {exc}"]})
            continue
        copied_hosts[old_path] = handle
        claimed[new_path] = old_path
        machines.append({**row, "outcome": "rekey" if owner[0] == "person" else "copy", "flags": flags})

    # 5 · agents and availability follow their machine
    agents, availability = [], []
    for r in legacy_records:
        if r.get("ytype") == dm.AGENT_IDENTITY_YTYPE:
            row = {"person": r.get("person"), "machine": r.get("machine"), "agent": r.get("agent")}
            host, out, new_path = r.get("machine"), agents, None
        elif r.get("ytype") == dm.AVAILABILITY_YTYPE:
            row = {"person": r.get("person"), "main": r.get("main")}
            host, out = r.get("main"), availability
        else:
            continue
        try:
            handle = copied_hosts.get(dm.machine_path(r["person"], host))
        except (KeyError, ValueError):
            handle = None
        if handle is None:
            out.append({**row, "outcome": "skip", "flags": ["its machine has no /people/ copy"]})
            continue
        new_path = (dm.people_agent_path(handle, host, r["agent"]) if out is agents
                    else dm.people_availability_path(handle))
        row["handle"] = handle
        try:
            src_path = (dm.agent_path(r["person"], host, r["agent"]) if out is agents
                        else dm.availability_path(r["person"]))
        except (KeyError, ValueError):
            src_path = None
        if new_path in claimed:
            out.append({**row, "outcome": "skip", "flags": [
                f"lands on the same /people/ path as {claimed[new_path]}, copied in this run (two records of one "
                "handle, e.g. after a merge): resolve by hand"]})
            continue
        if rec.db.has_path(new_path):
            # `present` only when the path holds THIS record's copy (the same person's): after a merge, the
            # source's availability (or a same-named agent) lands on a /people/ path the target's record holds
            try:
                held = rec.read_record(new_path)
            except Exception:  # noqa: BLE001
                held = None
            held_by = held.get("person") if isinstance(held, dict) else None
            if isinstance(held_by, str) and isinstance(r.get("person"), str) \
                    and dm.same_address(held_by, r["person"]):
                out.append({**row, "outcome": "present"})
            else:
                whose = f"of {held_by}" if isinstance(held_by, str) else "unreadable"
                out.append({**row, "outcome": "skip", "flags": [
                    f"the /people/ path holds another record ({whose}), not this one's copy (e.g. after a merge): "
                    "not copied; resolve by hand"]})
            continue
        try:
            copy_rec = dm._rebuilt(r)
        except ValueError as exc:
            out.append({**row, "outcome": "skip", "flags": [f"its builder refuses it: {exc}"]})
            continue
        dm._define(rec, signer)
        rec.file_record(copy_rec, new_path, signer=signer, ytype=r["ytype"], anchor=False)
        claimed[new_path] = src_path
        out.append({**row, "outcome": "copy"})

    dm.directory_records(rec, findings=findings)       # machine copies that disagree (reported, never resolved)
    findings = people.drain_findings() + findings
    report = {"persons": persons, "indexes": indexes, "addresses": addresses, "machines": machines,
              "agents": agents, "availability": availability, "writes": rec.writes(), "findings": findings}
    counts: dict = {}
    for part in ("persons", "indexes", "addresses", "machines", "agents", "availability"):
        for e in report[part]:
            k = f"{part}_{e['outcome']}"
            counts[k] = counts.get(k, 0) + 1
    counts["writes"] = len(report["writes"])
    report["counts"] = counts
    return {"report": report, "recorder": rec}


def _plan_digest(report: dict) -> str:
    rows = {part: [[e.get(k) for k in ("handle", "address", "person", "machine", "agent", "main", "index", "outcome",
                                                 "rows_added")]
                   + [sorted(e.get("flags") or [])] for e in report[part]]
            for part in ("persons", "indexes", "addresses", "machines", "agents", "availability")}
    return digest_of({"writes": [[w["op"], w["path"], w["ytype"], w["sha256"]] for w in report["writes"]],
                      "rows": rows})


def _replay(db: Any, staged: dict, *, signer: Any, stamp: str) -> None:
    """File exactly the recorded writes, in their order, staged on `db` (the caller anchors once)."""
    for w in staged.values():
        if w["op"] == "type":
            db.define_type(copy.deepcopy(w["type"]), signer=signer, if_absent=True)
        elif w["op"] == "leaf":
            db.file_leaf(w["path"], w["data"], signer=signer, ytype=w["ytype"])
        else:
            db.file_record(copy.deepcopy(w["record"]), w["path"], signer=signer, ytype=w["ytype"], anchor=False,
                           committed_at=stamp)


def _read_back(db: Any, staged: dict) -> list:
    """The paths whose landed content is not what was planned (empty when the copy is exactly the plan)."""
    bad = []
    for path, w in staged.items():
        try:
            if w["op"] == "leaf":
                ok = db.retrieve(path) == w["data"]
            elif w["op"] == "record":
                ok = _canon(db.read_record(path)) == _canon(w["record"])
            else:
                ok = json.loads(db.retrieve(path)).get("$version") == w["type"].get("$version")
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            bad.append(path)
    return bad


def rename(ctx: Any, *, directory: dict, deployment: dict, apply: bool = False, plan_digest: Optional[str] = None,
           now: Optional[str] = None) -> dict:
    """The dry run (`apply` false: the report and its `plan_digest`), or, with the digest of the dry run the
    custodian read, the apply of exactly that plan (refused with `PlanMoved` when it changed)."""
    stamp = now or _now_iso()
    signer = getattr(ctx, "signer", None)
    raw = _raw(ctx)
    db = _open_loaded(raw, str(directory["uuid"]), int(directory["channel"]))
    root = _anchored_root(db)                           # the ONE base the anchor is pinned to
    planned = _plan(db, signer=signer, deployment=deployment, stamp=stamp)
    report, digest = planned["report"], _plan_digest(planned["report"])
    if not apply:
        return {**report, "apply": False, "plan_digest": digest, "anchored_root": root}
    if plan_digest != digest:
        raise PlanMoved()
    staged = planned["recorder"].staged
    if not staged:
        return {**report, "apply": True, "plan_digest": digest, "anchored": None, "read_back": "nothing to write"}
    _replay(db, staged, signer=signer, stamp=stamp)
    anchored = _pinned_anchor(db, root, signer=signer, now=stamp)
    try:
        fresh = _open_loaded(raw, str(directory["uuid"]), int(directory["channel"]))
        back: Any = _read_back(fresh, staged)
        back = "ok" if not back else {"differs": back}
    except Exception as exc:  # noqa: BLE001 — it landed; only the check could not be made
        back = {"unreadable": type(exc).__name__}
    return {**report, "apply": True, "plan_digest": digest, "anchored": anchored, "read_back": back}


@tool("rename_directory_people")
def rename_directory_people(ctx: Any, *, directory: dict, deployment: dict, apply: bool = False,
                            plan_digest: Optional[str] = None, committed_at: Optional[str] = None) -> dict:
    """Plan (default) or apply the copy of every legacy 2.x directory record to `/people/` (Actants PR A2): person
    pointers, both indexes, each address entry's `person` link, and each machine re-keyed by handle as `machine`
    1.3.0 with its agents and availability. An apply needs the dry run's `plan_digest`, writes exactly the writes
    the dry run listed, under one pinned anchor, and reads them back. The report names handles and addresses only."""
    try:
        report = rename(ctx, directory=directory, deployment=deployment, apply=bool(apply), plan_digest=plan_digest,
                        now=committed_at)
    except PlanMoved:
        return {"tool": "rename_directory_people", "status": "refused",
                "reason": "the directory changed since the dry run; read it again (nothing was written)"}
    except ConcurrentChange:
        return {"tool": "rename_directory_people", "status": "failed",
                "reason": "the directory changed while copying: another writer's anchor is its live root, not this "
                          "run's. Re-run the dry run; it shows what is there"}
    except AnchorRaised as exc:
        said = ("this run's anchor landed (the directory's root is now this run's), then the call raised"
                if exc.landed else "the anchor raised and the directory's root could not be read again, so whether "
                                   "this run landed is not known")
        return {"tool": "rename_directory_people", "status": "failed", "landed": exc.landed,
                "reason": f"{said}; it was not read back. Re-run the dry run: it shows what is there "
                          "(a landed copy reads as present)"}
    except Exception as exc:  # noqa: BLE001
        return {"tool": "rename_directory_people", "status": "failed",
                "reason": f"the copy stopped before anchoring ({type(exc).__name__}); nothing of it landed. "
                          "Read the dry run again"}
    if apply and report.get("read_back") not in ("ok", "nothing to write"):
        return {"tool": "rename_directory_people", "status": "failed",
                "reason": "the copy anchored but did not read back as planned", **report}
    return {"tool": "rename_directory_people", "status": "done" if apply else "planned", **report}
