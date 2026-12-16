"""Inventory tools — FILING an infrastructure record as the PRIMARY ACT (#535).

Every other record this hand writes is a SIDE EFFECT of doing something else: `deploy_service` files a
`cloudrun_service` while commissioning one, `create_book` / `join_project` file theirs while granting a
seat. Nothing filed a record because filing was the job. The first live audit of the mnembyte estate
(#502–#532) is what demanded it — it reported 16 unfiled resources and 5 unexplained services BY NAME, and
the operator had no mechanism to comply, because none of the hand's 29 tools reached `put_asset`, the only
write path to the seven infra folders. An audit that produces a backlog nobody can act on is a report, not
a lifecycle.

**A DIRECT CUSTODIAN ACT, NOT A GOVERNED REQUEST KIND.** The wider question #535 asks is whether filing
should go through the request pipeline; it should not. This is the custodian recording THEIR OWN estate in
THEIR OWN book, with no operator request to fulfil and nothing granted to anybody — the same class as
`open_audit`, which also writes without a request (`tools.audit`'s docstring, last paragraph). Routing it
through a request would mean the custodian filing an ask with themselves and approving it, which adds a
leaf and no authority. So this module looks like `tools.audit`: resolve the seams, call the pure body.

**ONE TOOL WITH A ROUTING TABLE, NOT SIX NEAR-IDENTICAL FILERS.** Filing a service and filing a storage
record are the same act over a different builder — six `@tool`s would be six copies of one derivation, the
finding PR #513 already made about a rule stated twice. And the table is not written here either:
`physical.commission.build_infra_yobj` IS the routing table over exactly these five builders, in use by
`commission_storage` / `commission_credential` / `file_commissioned` since the commission layer was built.
A second table in this package would be a second answer to "which builder does `service` mean", and the two
would drift silently — the direction that matters being a record filed by one path that the other cannot
supersede.

TESTABILITY (mirrors `tools.audit` / `tools.deploy`): the tool BODY is a pure function over an INJECTED
`inventory` book, so the tests run fully offline. The LIVE wiring lives only in `live_inventory`, which is
`deploy.open_inventory_book` — the SAME book, at the SAME coords, through the SAME fail-closed checks
`live_fleet` and the audit's `live_inventory` use.
"""
from __future__ import annotations

from typing import Any, Optional

from ..registry import tool
# `_actor` / `_refuse_hand_stamped` come from `tools.audit` rather than being restated: they are the
# attribution + hand-stamping discipline of #517, and a second copy would be a second answer to "may an ask
# name the author or the moment?" — a question this package must only ever answer once.
from .audit import _actor, _audit_cfg, _refuse_hand_stamped
from .deploy import open_inventory_book
from .onboarding import _now_iso

# Parameter names that would carry a FINISHED record into this tool. Refused BY NAME rather than left to
# fail as an unexpected builder keyword — see `file_infra_record`'s docstring for why the door stays shut.
PREBUILT_PARAMS = frozenset({"yobj", "yObj", "record", "asset", "yobj_dict"})

# Parameters the HAND decides, with the reason each is refused. Every one of them reaches a builder through
# `**fields` if it is not named here, so each would otherwise be honoured silently.
DECIDED_BY_THE_HAND = {
    "anchor":
        "a tool call is ONE dispatch and it anchors. `live_inventory` builds a NEW `PrincipalBook` per "
        "dispatch, so the only thing that could carry an unanchored leaf to the next call is the local "
        "repository projection of the instance that filed it — which a "
        "hand serving from more than one instance, revision or cold start cannot guarantee. Deferring the "
        "commit therefore does not defer the write, it LOSES it: the leaf is filed locally, the chain root "
        "never holds it, the next dispatch's anchor commits a tree that never contained it, and the call "
        "that lost the record returned a kuri and no error. A batch belongs inside ONE call, filing AND "
        "anchoring together — never handed to a caller as a flag",
    "uuid":
        "the record's uuid is the builder's deterministic uuid5 over the identity it was given, and that "
        "determinism is the whole of `RE-FILING SUPERSEDES`. An ask that names its own uuid can make two "
        "filings of one resource carry different uuids, or two resources carry one",
}

# Per `record_type`, the identity fields OTHER than `name` that `physical.footprint` matches a discovered
# resource against (`record_matches_id`) AND the type's builder accepts. Named only to make the refusal
# below actionable — it tells the caller which field to put a non-name-safe id in. `label` is on every one
# of the five builders and in the match set, so it is stated separately rather than repeated five times.
_ALSO_MATCHED_ON = {
    "service": ("endpoint",),
    "device": ("provider_ref", "serial_number"),
    "storage": ("serial_number",),
    "credential": ("fingerprint",),
    "location": (),
}


def file_infra_record(*, inventory: Any, signer: Any, record_type: str, subtype: str,
                      resource_id: str, committed_at: Optional[str] = None, **fields: Any) -> dict:
    """File ONE infrastructure record into the custodian inventory book. Returns the filed yObj and its leaf.

    `record_type` — service | device | storage | credential | location. It selects the BUILDER, and the
                    known set is `physical.commission.build_infra_yobj`'s, whose `ValueError` names it.
    `subtype`     — the type's own `*_kind`: `service_kind` / `device_kind` / `storage_kind` /
                    `credential_kind` / `place_kind`. Out-of-vocabulary values are refused by the builder.
    `resource_id` — the resource's CANONICAL provider id — the id the audit finding names. It becomes the
                    record's **`name`**, for every one of the five types, because `name` is the field the
                    LEAF KEYS ON: `put_asset` files under `commission.infra_asset_id`, which is
                    `name or address or uuid`, and none of the five builders sets `address`. So:

                      record_type   leaf key            uuid5 keyed on      also matched on (pass these
                                                                            yourself when you have them)
                      ------------------------------------------------------------------------------------
                      service       name = resource_id  endpoint or name    endpoint · label
                      device        name = resource_id  serial/hostname/    provider_ref · serial_number ·
                                                        name                label
                      storage       name = resource_id  serial or name      serial_number · label
                      credential    name = resource_id  name                fingerprint · label
                      location      name = resource_id  name                label

                    `resource_id` reaches NO other field. It used to route per type (service → `endpoint`,
                    credential → `fingerprint`), which put it somewhere the leaf does NOT key on: two `rpc`
                    services with distinct ids both landed on `service-rpc` and the second superseded the
                    first — the exact failure requiring `resource_id` is supposed to prevent. It also meant
                    a service NAME was durably recorded as a reachability `endpoint`. A service's URL is
                    now `endpoint=`, passed alongside, and it is the gcloud service name that is the id.
    `fields`      — any other builder keyword (`label`, `status`, `endpoint`, `fingerprint`, `runs_on`,
                    `within`, …). `name` is accepted ONLY when it equals `resource_id`; disagreeing values
                    are REFUSED rather than resolved, because the losing one is the caller's real intent
                    half the time and a silent loss here is a record the audit cannot match.

    **IT TAKES FIELDS AND CALLS THE BUILDER. IT WILL NEVER TAKE A PRE-BUILT yObj — see #532.** The
    convenient `yobj=` passthrough somebody will eventually want to add is the exact hole #532 just closed,
    re-opened through a new door. `x:enum` is an extension keyword jsonschema IGNORES, so `put_asset`'s
    `validate_yobj(strict=True, require_schema=True)` closes a record's SHAPE and is blind to its
    VOCABULARY; the type's own checker is the only enforcement those vocabularies have, and #532's
    resolution was to consult ONE checker at BOTH moments — build time (`build_service`) and file time (the
    per-ytype hook `content.record_vocab` runs inside `put_asset`). A caller who could hand over a finished
    record would enter at the second moment only. The file-time hook would still fire for the ytypes that
    register one, but every builder refusal that is NOT a closed vocabulary — `build_credential`'s "name is
    required", `build_device`'s provider/connection_interface checks, `build_location`'s `place_kind`, the
    deterministic uuid5 that makes a re-file supersede rather than duplicate — has no file-time twin at all,
    and would be bypassed entirely. Entering through the builder is what makes both moments fire.

    **RE-FILING SUPERSEDES; IT DOES NOT DUPLICATE.** Every one of the five builders derives its `uuid` as a
    deterministic uuid5 over the identity it was given, and `put_asset` keys the leaf on
    `commission.infra_asset_id` (the record's `name`/`address`), so the same inputs land on the same leaf
    and file a new version there. None of the five is non-deterministic, so a retry is safe — unlike
    `open_audit`, whose run uuid is fresh per call. What determinism does NOT protect against is an
    UNDER-SPECIFIED identity: each builder's uuid key falls back through its identity fields to the bare
    `*_kind`, so two locations filed with no `resource_id` and no label would both key on `location:region`
    and the second would silently supersede the first. `resource_id` is therefore required here rather than
    optional as it is on `build_infra_yobj` — this tool exists to file what an audit NAMED, and a finding
    always names a resource.

    THE ACTOR IS THE SIGNING KEY. These five ytypes carry no `filed_by` field, so attribution is the
    signature on the write itself and there is nothing here for an ask to claim; `_refuse_hand_stamped` at
    the adapter keeps the clock out of the ask for the same reason `tools.audit` does.

    NO SECOND WALL. The vocabularies, the required fields and the folder are all decided elsewhere — by the
    builder, by `put_asset`'s strict validation + vocabulary hook, and by `physical.inventory.folder_for`.
    Re-stating any of them here would be a copy that can drift from the original."""
    from physical.commission import (build_infra_yobj, file_infra_asset,  # noqa: PLC0415 — pure, kept lazy
                                     infra_asset_id)
    from physical.footprint import record_matches_id  # noqa: PLC0415
    from physical.inventory import ADDRESS_FOLDERS, folder_for, shard_path  # noqa: PLC0415

    named = sorted(PREBUILT_PARAMS & set(fields))
    if named:
        raise ValueError(
            f"file_infra_record does not accept {named}: it takes FIELDS and calls the builder, and there "
            f"is deliberately no path for a finished record. A pre-built yObj would reach `put_asset` "
            f"without ever passing the builder — and the builder is where a record's vocabulary, its "
            f"required fields and its deterministic uuid are decided (#532: one checker, consulted at BOTH "
            f"the build moment and the file moment). Pass `record_type`, `subtype`, `resource_id` and the "
            f"builder's own fields.")
    decided = sorted(set(DECIDED_BY_THE_HAND) & set(fields))
    if decided:
        raise ValueError(
            f"file_infra_record does not accept {decided} from the ask — "
            + "; ".join(f"`{p}`: {DECIDED_BY_THE_HAND[p]}" for p in decided) + ".")
    record_type = str(record_type or "").strip()
    resource_id = str(resource_id or "").strip()
    if not resource_id:
        raise ValueError(
            "file_infra_record needs the `resource_id` it is filing — the resource's canonical provider id, "
            "which is both what the audit finding names and what the record's deterministic uuid is keyed "
            "on. Without it the builder falls back to the bare kind, so two records of one type would key "
            "on the same id and the second would silently supersede the first rather than being added.")
    # `resource_id` IS the record's `name`, because `name` is what the leaf keys on. A caller who also names
    # `name` is stating the same field twice; if the two disagree one of them has to be discarded, and
    # discarding either silently is how a record gets filed under an id the audit finding does not name.
    also_named = fields.pop("name", None)
    if also_named is not None and str(also_named).strip() != resource_id:
        raise ValueError(
            f"file_infra_record was given two different ids for one record: resource_id="
            f"{resource_id!r} and name={str(also_named).strip()!r}. `name` is the field the LEAF KEYS ON "
            f"(`commission.infra_asset_id`), so `resource_id` becomes it — there is nowhere else for the "
            f"other value to go, and preferring either one silently files the record under an id the audit "
            f"finding may not name, leaving the finding open while this call reports filed and anchored. "
            f"Pass the canonical provider id as `resource_id` and the human name as `label`.")

    # `resource_id` is passed as the record's `name` and NOT as `build_infra_yobj`'s positional
    # `resource_id`, whose per-type routing (service -> endpoint, credential -> fingerprint, device ->
    # provider_ref) lands it in fields the leaf does not key on. Those fields stay the caller's to pass.
    yobj = build_infra_yobj(record_type, subtype, None, name=resource_id, **fields)
    # The record must be MATCHABLE by the id it was filed under, asked of the reconcile's own function. The
    # builders slugify `name` (`^[a-zA-Z0-9_-]+$`), so an id that is a URL, a `gs://` ref or an SA email
    # survives as `https_x_run_app` and matches nothing — and a record the audit cannot match is a write
    # that reports success and leaves the finding it was filed to close standing open.
    if not record_matches_id(yobj, resource_id):
        extra_fields = " · ".join(("label",) + _ALSO_MATCHED_ON.get(record_type, ()))
        raise ValueError(
            f"file_infra_record would file a {record_type} record that the footprint reconcile CANNOT match "
            f"to {resource_id!r}: the builders slugify `name` to `^[a-zA-Z0-9_-]+$`, and this id did not "
            f"survive it (name={yobj.get('name')!r}). Filing it would close nothing — the audit would still "
            f"report the resource UNFILED while this call reported filed and anchored. Either pass the "
            f"provider id in its name-safe form (a Cloud Run service's `metadata.name`, a bucket's name) or "
            f"carry it verbatim in a field the reconcile also reads: {extra_fields}.")
    kuri = file_infra_asset(inventory, yobj, signer=signer)
    # The id the leaf was ACTUALLY keyed on, from the write path's own function — never a second copy of
    # `name or address or uuid`, which is the rule a re-file has to agree with to supersede in place.
    asset_id = infra_asset_id(yobj)
    # The placement, asked of the SAME two functions `put_asset` itself calls — not re-derived from the
    # folder naming rule, which would be a copy that can disagree with where the leaf actually went.
    folder = folder_for(yobj)
    path = shard_path(folder, asset_id, addr_keyed=folder in ADDRESS_FOLDERS)
    # `put_asset` files the leaf LOCALLY and appends to `_pending`; the anchor is what the chain sees, and
    # it is UNCONDITIONAL — see `DECIDED_BY_THE_HAND["anchor"]`. A filed-but-unanchored record is not a
    # deferred write, it is a lost one, and there is no parameter here by which a caller can ask for it.
    commit = inventory.anchor(signer=signer, committed_at=committed_at or _now_iso())
    return {"record": yobj, "record_type": record_type, "uuid": yobj["uuid"], "asset_id": asset_id,
            "kuri": kuri, "folder": folder, "path": path, "anchored": True,
            "commit_kuri": commit, "filed_by": _actor(signer)}


def retire_infra_record(*, inventory: Any, signer: Any, asset_id: str, status: str,
                        committed_at: Optional[str] = None,
                        teardown: Optional[Any] = None, dry_run: Optional[bool] = None) -> dict:
    """Retire ONE infrastructure record — the MIRROR of `file_infra_record`, and the reason it exists is the
    same #535 reason: filing became a primary act while nothing could retire one, so an audit could open a
    finding the operator had no mechanism to close in the other direction.

    It is `physical.commission.decommission`, called. That function carries the ordering the #437 review
    settled — the would-be record is checked against its own type's vocabulary while the resource is still
    up, the teardown runs before the write, and a dry run files nothing — and it had ZERO non-test callers,
    so none of it was reachable from anywhere an operator could stand. This adds no rule of its own.

    `asset_id` — the record's asset id, i.e. its `name` (`physical.commission.infra_asset_id`), which is the
                 id `file_infra_record` filed it under and the id the leaf keys on.
    `status`    — the type's TERMINAL state, and it is the caller's because the five types do not share one
                 word: storage `decommissioned`, credential `revoked`, service `retired`. A wrong one is
                 refused UP FRONT by the type's own vocabulary checker, before any teardown runs.
    `teardown`  — the optional `teardown(record)` that performs the actual cloud delete. Omitted, this
                 retires the RECORD only, which is the honest act when the resource is already gone.
    `dry_run`   — INFERRED from `teardown.dry_run` when not passed. A dry run returns the would-be record
                 having filed and anchored nothing.

    THIS IS A DIRECT CUSTODIAN ACT, not a governed request kind — the same class as `file_infra_record` and
    `open_audit`, for the same reason: the custodian is recording their own estate in their own book, with
    no operator ask to fulfil and nothing granted to anybody."""
    from physical.commission import decommission  # noqa: PLC0415 — live-only, kept lazy

    asset_id = str(asset_id or "").strip()
    if not asset_id:
        raise ValueError(
            "retire_infra_record needs the `asset_id` of the record to retire — the id the record was FILED "
            "under (`physical.commission.infra_asset_id`, i.e. its `name`), which is what `get_asset` looks "
            "it up by. There is deliberately no search-by-description here: retiring the wrong record is a "
            "write onto a live resource's leaf that says it is gone.")
    if not str(status or "").strip():
        raise ValueError(
            "retire_infra_record needs the terminal `status` to file — the five infra types do not share "
            "one word for it (storage `decommissioned`, credential `revoked`, service `retired`), so there "
            "is nothing to default to that would be right for more than one of them.")
    record = decommission(inventory, asset_id, status=status, signer=signer,
                          committed_at=committed_at or _now_iso(), teardown=teardown, dry_run=dry_run)
    filed = not (dry_run if dry_run is not None else bool(getattr(teardown, "dry_run", False)))
    return {"record": record, "asset_id": asset_id, "uuid": record.get("uuid"), "status": status,
            "filed": filed, "anchored": filed, "dry_run": not filed,
            "torn_down": teardown is not None, "retired_by": _actor(signer)}


# ---- registry wiring (dispatch adapters) -------------------------------------------------


@tool("file_infra_record")
def _file_infra_record_tool(ctx: Any, **params: Any) -> dict:
    _refuse_hand_stamped("file_infra_record", params)
    return file_infra_record(inventory=live_inventory(_inventory_cfg(ctx), ctx),
                             signer=getattr(ctx, "signer", None), **params)


@tool("retire_infra_record")
def _retire_infra_record_tool(ctx: Any, **params: Any) -> dict:
    _refuse_hand_stamped("retire_infra_record", params)
    out = retire_infra_record(inventory=live_inventory(_inventory_cfg(ctx), ctx),
                              signer=getattr(ctx, "signer", None), **params)
    record = out.get("record") if isinstance(out, dict) else None
    if out.get("filed") and isinstance(record, dict) and record.get("ytype") == "/ytypes/cloudrun_service/":
        # a retired service tells its actants too: the copy they hold must not keep reading "running"
        from .deploy import redeliver_report  # noqa: PLC0415 — deploy imports this package's siblings
        rep = redeliver_report(ctx, record)
        out["delivered"] = rep["owner"]
        if rep["failed"]:
            out["delivery_failed"] = rep["failed"]
    return out


# ---- live wiring (production only) -------------------------------------------------------


def _inventory_cfg(ctx: Any) -> Any:
    """The config carrying the inventory coords — `tools.audit._audit_cfg`, not a variant of it.

    NO THIRD CONFIG CLASS AND NO THIRD RESOLUTION. This filing arm reads and writes the SAME book the audit
    does, so "where is the inventory book" must have ONE answer. A local resolver here started as a
    two-line duck-type and had already diverged: it adopted a `ctx.config` whole when EITHER coord was
    truthy, where `_audit_cfg` merges cfg and env PER FIELD — so a console carrying only
    `inventory_book_uuid` with the channel in the env worked for the audit tools and 501'd here, on the
    same book, in the same process. `_audit_cfg` returns an `AuditConfig`, whose `project` is irrelevant to
    filing; `open_inventory_book` duck-types on the two coord fields alone."""
    return _audit_cfg(ctx)


def live_inventory(cfg: Any, ctx: Any) -> Any:
    """The custodian inventory book this tool files into — the SAME book, at the SAME coords, opened by the
    SAME function as `deploy.live_fleet` and `audit.live_inventory` (`deploy.open_inventory_book`, extracted
    in #517 so the fail-closed conditions exist once).

    Fails CLOSED with `NotImplementedError` (→ 501) when the coords are unset, the channel is the unset
    sentinel, the ToolContext carries no stack, or the archivist toolchain is not importable. The stakes are
    different here from a read and worse: with the coords unset `stack.inventory` addresses channel 0, where
    a read comes back confidently EMPTY and a WRITE fails on-chain with `ChannelNotFound` — so a fabricated
    fallback would let an operator file the whole audit backlog into nowhere and be told it worked."""
    return open_inventory_book(cfg, ctx, purpose="infra-record")
