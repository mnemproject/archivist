"""The tool registry + dispatch — the deterministic core of the custodian toolbox.

A `kind` string names a tool; `dispatch` looks it up and runs it against an injected
`ToolContext`, or raises `ToolNotFound`. There is NO fallback, NO synthesis, NO "build it if
missing": an unknown `kind` is an error, full stop. That is the whole safety property of the
toolbox — it can only ever execute tools a human wrote and registered here. The intelligent
custodian loop GROWS the toolbox by adding a new `@tool` in code and shipping it — never by
improvising a tool at runtime.
"""
from __future__ import annotations

from typing import Any, Callable

# The tool table: kind -> tool function `fn(ctx, *, ...) -> dict | list[dict]`.
TOOLS: dict[str, Callable[..., Any]] = {}


class ToolNotFound(Exception):
    """Raised when a `kind` has no registered tool. A typed error so a caller (the HTTP wrapper)
    can map it to 404, not 500 — an unknown tool is a client naming a nonexistent capability,
    never a runner bug."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"unknown tool: {kind!r}")


def tool(kind: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register `fn` under `kind`. Duplicate kinds are a programming error (fail at import)."""

    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        if kind in TOOLS:
            raise ValueError(f"tool kind {kind!r} is already registered")
        TOOLS[kind] = fn
        return fn

    return register


def dispatch(kind: str, ctx: Any, params: dict | None) -> Any:
    """Run the tool named `kind` against `ctx` (a `ToolContext`) with `params` (kwargs).
    Unknown `kind` → `ToolNotFound` (never build/guess a tool). Bad params surface as the
    tool's own `TypeError`/`ValueError` — deterministic, for the caller to map to a 4xx."""
    fn = TOOLS.get(kind)
    if fn is None:
        raise ToolNotFound(kind)
    from . import timing  # noqa: PLC0415 — call-time (timing imports nothing back, kept lazy for symmetry)
    _t0, _cold = timing.begin()
    ok = False
    try:
        result = _run(fn, kind, ctx, params)
        ok = True
        return result
    finally:
        timing.record(kind, params, _t0, _cold, ok)


def _run(fn: Callable[..., Any], kind: str, ctx: Any, params: dict | None) -> Any:
    dep = (params or {}).get("deployment")
    if isinstance(dep, dict) and getattr(ctx, "stack", None) is not None:
        from .tools.machines import install_seat_guard  # noqa: PLC0415 — call-time (cycle)
        try:                                    # O18′: only a workstation is seated as a namespace actant
            install_seat_guard(ctx.stack, dep)
        except Exception:  # noqa: BLE001 — the guard is a backstop; the tools check too
            pass
    return fn(ctx, **(params or {}))


# Register the built-in tools by importing their modules for the `@tool(...)` side effects.
# Placed last so `tool`/`TOOLS` already exist when a tools module imports them back.
from .tools import audit as _audit_tools  # noqa: E402,F401
# `apex` imports `deploy` and `audit` for their seams, so it is listed after them for the same reason
# `domains` is: the module it imports must have run its own `@tool` registrations first.
from .tools import chain as _chain_tools  # noqa: E402,F401
# `chain_status` is a READ over its own short-lived connection, not a driver wrapper over `ctx.chain` —
# hence its own module rather than a stanza in `chain`, whose every tool is a write.
from .tools import chain_status as _chain_status_tools  # noqa: E402,F401
from .tools import deploy as _deploy_tools  # noqa: E402,F401
from .tools import apex as _apex_tools  # noqa: E402,F401
from .tools import domain_audit as _domain_audit_tools  # noqa: E402,F401
from .tools import domains as _domains_tools  # noqa: E402,F401
from .tools import governance as _governance_tools  # noqa: E402,F401
# `drive` imports `governance` (the shared seat-and-key helpers), so it is listed after it.
from .tools import drive as _drive_tools  # noqa: E402,F401
# `top_up` (set_top_up_rule / top_up_rules / revoke_top_up_rule): the custodian's standing top-up rule.
from .tools import top_up as _top_up_tools  # noqa: E402,F401
# `machines` (register_machine / retire_machine) imports `governance` (the live-leaf prologue, settle) and
# `revocation` (retire_machine takes the machine's addresses off every channel).
from .tools import machines as _machines_tools  # noqa: E402,F401
# `machine_agent_edit` (directory_edit_machine / directory_edit_agent; PT2, MC2) imports `machines` (the directory seam).
from .tools import machine_agent_edit as _machine_agent_edit_tools  # noqa: E402,F401
# `machine_workstation` (directory_mark_workstation): the custodian's workstation tick on a machine already seated.
from .tools import machine_workstation as _machine_workstation_tools  # noqa: E402,F401
# `commission_agent` (AG1): preview-then-confirm commission of a machine agent; inert (a tool, not a request kind).
from .tools import commission_agent as _commission_agent_tools  # noqa: E402,F401
# `machine_reads` (list_actant_machines, O16) reads the directory through `directory_cache.directory_snapshot` (READ
# ONLY, reused while the book's anchored root is unchanged); the write tools keep `machines.directory_book`.
from .tools import machine_reads as _machine_reads_tools  # noqa: E402,F401
# `people_machines` (list_people_and_machines; actants PR F, the Phase 1 derived view) reads through the same seam.
from .tools import people_machines as _people_machines_tools  # noqa: E402,F401
# `directory_address_kind` (Q2: what an address is, from the directory only) reads through `machines.directory_book`.
from .tools import directory_address_kind as _directory_address_kind_tools  # noqa: E402,F401
from .tools import inventory as _inventory_tools  # noqa: E402,F401
# `deployments` (list_deployments, assign_deployment_namespace; PR J) imports `inventory` (its live book) — listed after it.
from .tools import deployments as _deployments_tools  # noqa: E402,F401
from .tools import onboarding as _onboarding_tools  # noqa: E402,F401
from .tools import reads as _reads_tools  # noqa: E402,F401
# `migration` imports `reads` (the ledger and channel helpers), so it is listed after it.
from .tools import migration as _migration_tools  # noqa: E402,F401
# `kilai_index` (render_kilai_index; kilai build plan K4) imports `migration` and `reads` — listed after both.
from .tools import kilai_index as _kilai_index_tools  # noqa: E402,F401
# `restore` imports `onboarding` (the seal + escrow-home guard), so it is listed after it.
from .tools import restore as _restore_tools  # noqa: E402,F401
# `revocation` imports `onboarding` (the pinned-anchor helpers) and, lazily, `governance` — listed after both.
from .tools import revocation as _revocation_tools  # noqa: E402,F401
from .tools import directory_migration as _directory_migration_tools  # noqa: E402,F401
from .tools import directory_reads as _directory_reads_tools  # noqa: E402,F401
# `namespace_seats` (list_namespace_seats, O17) reads the ledger and chain helpers of `reads`.
from .tools import namespace_seats as _namespace_seats_tools  # noqa: E402,F401
# `seat_custodian` (seat_custodian_on_books: a dry run, and a digest-guarded apply) reads the ledger and chain helpers of `reads` and `governance`.
from .tools import seat_custodian as _seat_custodian_tools  # noqa: E402,F401
# `request_book_records` (check_request_books, repair_request_book) reads `reads` and, lazily, `onboarding`.
from .tools import request_book_records as _request_book_records_tools  # noqa: E402,F401
# `give_request_book` (a seated operator's own request book) reads both of these and `own_request_book`.
from .tools import give_request_book as _give_request_book_tools  # noqa: E402,F401
# `retire_leftover_channel` (what a stopped make left behind) reads `request_book_records` and, lazily, `migration`.
from .tools import retire_leftover as _retire_leftover_tools  # noqa: E402,F401
# `seat_records` registers `seat_preview` and `refile_identity`; it imports `onboarding` helpers lazily.
from .tools import seat_records as _seat_records_tools  # noqa: E402,F401
# `shelf` (file_shelf_records) imports `onboarding` helpers and, lazily, `governance` — listed after both.
from .tools import shelf as _shelf_tools  # noqa: E402,F401
from .tools import invites as _invites_tools  # noqa: E402,F401
# `seat_keys` (deliver_seated_keys, O17 K1: deliver-on-seat) imports nothing from the other tool modules.
from .tools import seat_keys as _seat_keys_tools  # noqa: E402,F401
# `identity_admin` (the console's Identity page) imports `seat_records` and, lazily, `onboarding`/`directory_reads`.
from .tools import identity_admin as _identity_admin_tools  # noqa: E402,F401
# `backfill` imports `identity_admin`, `onboarding` and `seat_records` — listed after them.
from .tools import backfill as _backfill_tools  # noqa: E402,F401
# `directory_photos` (a person's photo and public profile) imports `identity_admin` and `seat_records`.
from .tools import directory_photos as _directory_photos_tools  # noqa: E402,F401
# `versions` imports `audit` (the hand-stamped wall, the actor, the live inventory), `deploy` (the config
# it adopts) and `onboarding`, so it is listed after all three — the same ordering rule `apex` and
# `domain_audit` follow: a module it imports must have run its own `@tool` registrations first.
from .tools import versions as _versions_tools  # noqa: E402,F401
from .tools import vcs as _vcs_tools  # noqa: E402,F401
# `system_services` (system_services_state, populate_system_service; PR I1): `/system/services/<service>` and its code book.
from .tools import system_services as _system_services_tools  # noqa: E402,F401
# `service_installs` (file_service_installs, list_service_installs; auto-update S3): what build each service runs.
from .tools import service_installs as _service_installs_tools  # noqa: E402,F401
# `concierge_chores` (concierge_chores, set_concierge_chores; chores K3/K4): the concierge's chores, through its own door.
from .tools import concierge_chores as _concierge_chores_tools  # noqa: E402,F401
# `service_keys` (mint_service_key; PR I3, Q22): a deployed service's own key into Secret Manager, through the ONE
# shared pre-send check (`gcp_secret_checks`, which arann's gcpkeys uses too).
from .tools import service_keys as _service_keys_tools  # noqa: E402,F401
# `service_balances` (list_service_access, top_up_service): the services with a key of their own.
from .tools import service_balances as _service_balances_tools  # noqa: E402,F401
# `directory_rename` (rename_directory_people; actants PR A2, the copy to /people/) imports `identity_admin`,
# `onboarding` and `seat_records` — listed after them.
from .tools import directory_rename as _directory_rename_tools  # noqa: E402,F401

# `machine_invites` (invite_machine, invite_actant, confirm_machine, revoke_machine_invite, invite_pending_person;
# Actants PR C) and `key_cleanup` (remove_from_namespace, key_cleanup_status; the cleanup command, Q12) import
# `invites`, `onboarding`, `governance` and `revocation`, so they come after them.
from .tools import machine_invites as _machine_invites_tools  # noqa: E402,F401
# `address_invites` (invite_address: an invite for another person's address) builds on `machine_invites`.
from .tools import address_invites as _address_invites_tools  # noqa: E402,F401
from .tools import key_cleanup as _key_cleanup_tools  # noqa: E402,F401
# `seat_terms` (set_seat_term, expire_seat; seat-expiry row X2; and the read list_seat_terms) removes through
# `key_cleanup.remove_from_namespace` and checks `invites.namespace_refusal` and `revocation`, so it comes after them.
from .tools import seat_terms as _seat_terms_tools  # noqa: E402,F401
# `machine_listeners` (seat_machine_listener; Actants PR G, the narrow listener rule, OFF unless the autoapprover's
# AUTOAPPROVER_MACHINE_LISTENERS says so) imports `invites`, `machine_invites`, `machines` and `onboarding`.
from .tools import machine_listeners as _machine_listeners_tools  # noqa: E402,F401
# `address_lane` (seat_invited_address: let in an address the custodian already approved by hand; OFF unless the
# autoapprover's AUTOAPPROVER_ADDRESS_INVITES says so) builds on `address_invites` and `onboarding`.
from .tools import address_lane as _address_lane_tools  # noqa: E402,F401
# `tool_timing` (CW5): a read of the per-tool seconds `dispatch` records.
from .tools import tool_timing as _tool_timing_tools  # noqa: E402,F401
# `seat_status` (SR2: did this seat land? a read) imports `reads` (the chain-read helpers) and `seat_answer`.
from .tools import seat_status as _seat_status_tools  # noqa: E402,F401
# `seat_answer_rebuild` (SR3: make Packet 2 again for a landed seat) imports `onboarding` (the seal), `seat_status`.
from .tools import seat_answer_rebuild as _seat_answer_rebuild_tools  # noqa: E402,F401

from .tools import design as _design_tools  # noqa: E402,F401
