"""The DNS surface's audits, as tools — and the wall that keeps the TWO cname audits apart.

D2 (#538) built the whole DNS mechanism and left every part of it unreachable: `physical.cloudflare_dns`
(the read-only live listing), `physical.dns_reconcile` (book-vs-DNS), `physical.domain_audit_run` (the
apex-scoped open → mark → close lifecycle) have no tool, and `Inventory.audit_cnames` has had no
production caller since it was written. This module is where the custodian CONSOLE reaches them, exactly
as `tools.audit` is where it reaches the cloud-footprint lifecycle — resolve the seams, call the pure
body, return the record. Nothing about either audit is decided here.

**THERE ARE TWO CNAME AUDITS AND THEY ANSWER DIFFERENT QUESTIONS** (the build plan's §6b, the correction
this module exists to obey):

  * `audit_cname_service_reachability` — `Inventory.audit_cnames`: the book's MAPPINGS against the book's
    SERVICE RECORDS. *Does each recorded cname reach something that is actually running?* It reads no DNS
    and cannot see a host nobody filed a mapping for, because it only ever looks at mappings.
  * `open_dns_completeness_audit` (and its get/close) — `dns_reconcile.reconcile_dns`: the book's MAPPINGS
    against LIVE DNS. *Is there a host out there nobody recorded?* It reads no service records and says
    nothing about whether a mapped host reaches a running service.

A surface that renders them as one claim reports **a clean cname audit over an apex full of unrecorded
hosts** — the exact false all-clear the whole domain build exists to prevent. Three things here make that
hard to do by accident, and they are load-bearing rather than decorative:

  1. **The names.** No tool is called `audit_cnames`; each name says which question it answers.
  2. **Every result STATES its own question** (`audit`, `question`) and states what it did NOT establish
     (`does_not_answer`, naming the other tool). A console that shows a verdict has the sentence that
     qualifies it in the same dict.
  3. **The verdict vocabularies are disjoint.** The completeness audit talks about `blockers` /
     `unrecorded_hosts` / a run's `closed_claim`; the reachability audit talks about `ok` /
     `all_mappings_dispositioned` / `dangling` / `unresolved_services`. Neither result carries a key the
     other one carries — `test_domain_audit_tools.py` pins that — so a template written against one
     cannot silently render the other's numbers under its own heading.

MARKING A DNS FINDING IS `tools.audit.mark_finding_external`, NOT A SECOND TOOL HERE. The disposition on
this surface is the same `externally_managed` record at `provider="cloudflare"`, `project=<apex>`,
`kind="dns_host"`, and a second marking tool would be a second author of one record class. What the second
surface added was a way to get the SCOPE wrong that the record layer cannot see — see
`tools.audit._check_mark_scope`, and the adapter default it stands behind.

TESTABILITY (mirrors `tools.audit`): every body is a pure function over INJECTED seams — a
`discover(apex) -> (rows, errors)` callable and an `inventory` book — so the tests run offline against
fakes. The LIVE wiring lives only in the `live_*` factories, and it fails CLOSED: this package resolves no
secrets (`context.ToolContext`), so the Cloudflare token is INJECTED by the caller from the tenant secret
`cloudflare-api-token`, and its absence is a typed `NotImplementedError` → 501, never a fabricated empty
zone. `discover_dns` already refuses to hand back a partial sweep; nothing here undoes that.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..registry import tool
from .audit import (DNS_MARK_KIND, DNS_MARK_PROVIDER, DiscoveryIncomplete,  # noqa: F401 — re-exported
                    _actor, _audit_cfg, _close_run, _current, _get_run, _refuse_hand_stamped,
                    _standing, live_inventory)
from .onboarding import _now_iso

# What each audit IS, in one token a console can switch on, and the sentence that says what it answered.
# They live beside each other so the difference is legible at a glance — and so the pair can be quoted
# in both results without either module owning half of it.
COMPLETENESS_AUDIT = "dns_completeness"
REACHABILITY_AUDIT = "cname_service_reachability"

_COMPLETENESS_QUESTION = (
    "is there a live host under this apex that no domain_mapping records? (the book's mappings "
    "reconciled against LIVE DNS)")
_COMPLETENESS_SILENT_ON = (
    "whether the recorded hosts reach a service that is actually running — nothing here reads a service "
    "record, and a fully CLOSED cname surface can consist entirely of hosts pointing at stopped services. "
    "That is audit_cname_service_reachability's question.")
_REACHABILITY_QUESTION = (
    "does every recorded cname reach a service that is actually running? (the book's mappings resolved "
    "against the book's own SERVICE RECORDS)")
_REACHABILITY_SILENT_ON = (
    "whether the apex holds live hosts nobody recorded — this audit reads only mappings and no DNS at "
    "all, so it is structurally incapable of seeing a host that has no mapping, and a report with no "
    "findings here says nothing whatever about unrecorded hosts. That is open_dns_completeness_audit's "
    "question.")


def _identity(audit_name: str) -> dict:
    """The two sentences every result on this surface carries: which question it answered, and which one
    it did NOT. Returned as DATA rather than left to the console, because the console is exactly where
    §6b's failure happens — a heading is written once and then renders whatever dict it is handed."""
    if audit_name == COMPLETENESS_AUDIT:
        return {"audit": COMPLETENESS_AUDIT, "question": _COMPLETENESS_QUESTION,
                "does_not_answer": _COMPLETENESS_SILENT_ON}
    return {"audit": REACHABILITY_AUDIT, "question": _REACHABILITY_QUESTION,
            "does_not_answer": _REACHABILITY_SILENT_ON}


# ---- the DNS completeness lifecycle (pure BODIES; injected seams) -------------------------


def open_dns_completeness_audit(*, discover: Callable[[str], Any], inventory: Any, signer: Any,
                                apex: str, started_at: Optional[str] = None,
                                committed_at: Optional[str] = None) -> dict:
    """Reconcile LIVE DNS under `apex` against the book's `domain_mapping` records and OPEN a run
    recording what it found. Returns the filed `audit_run` yObj (surface `dns`).

    The four steps, each delegated whole — `tools.audit.open_audit`'s shape on the other surface:
      1. `discover(apex) -> (rows, errors)` — `physical.cloudflare_dns.discover_dns`. A non-empty `errors`
         REFUSES (`DiscoveryIncomplete`), and the refusal matters more here than on the cloud surface: the
         claim this run exists to make is "every live host under this apex is accounted for", so a sweep
         that saw page 1 of 3 makes every "nothing unrecorded" a lie, permanently, in an immutable record.
      2. the BOOK side: `dns_reconcile.apex_mappings(inventory, apex)` — the mappings INCLUDING RETIRED
         ones plus the marks, in one list the reconcile partitions itself. Retired ones ride along on
         purpose: excluding them downgrades a specific RETIRED-BUT-LIVE finding ("your retire did not
         finish") to a generic unrecorded one, which an operator answers by re-filing a mapping for a host
         they meant to remove.
      3. `reconcile_dns(rows, mappings, apex=…)` — the classification and the completeness statement.
      4. `build_domain_audit_run(report, apex=…, expect_discovered=…)` and `Inventory.file_audit_run`,
         which stamps `surface="dns"` and so selects the close gate this run will be judged by (§6a).

    `expect_discovered` is `len(live_hosts) + len(other_records)` over the SAME rows, through the
    reconcile's own two public splitters — `discovered_count` counts every class, including the
    categorized mail/verification rows. It is passed for `open_audit`'s reason: it is the one error
    nothing downstream could detect, because a run built from one listing and counted from another is an
    audit trail assembled from two moments.

    NO APEX DEFAULT, deliberately, and the config carries none to fall back to. An audit that discovered
    one apex and recorded another would be a false trail rather than a missing one — `AuditConfig.project`
    refuses the same way for the same reason.

    The `_current` call before `apex_mappings` is REDUNDANT and kept: that loader carries its own freshen
    (a precondition it owns precisely because leaving it at the call site is what let the #517 defect
    through), so a mutation removing this call kills no test. What must never be zero is the count — a
    fresh `PrincipalBook` has read nothing, and an unfreshened book returns no mappings, which classifies
    every live host UNRECORDED into an immutable run."""
    from physical.dns_reconcile import (apex_mappings, live_hosts,  # noqa: PLC0415 — pure, kept lazy
                                        other_records, reconcile_dns)
    from physical.domain_audit_run import build_domain_audit_run  # noqa: PLC0415 — pure, kept lazy
    from physical.domain_mapping import normalize_host  # noqa: PLC0415 — pure, kept lazy

    apex = normalize_host(str(apex or ""))
    if not apex:
        raise ValueError(
            "open_dns_completeness_audit needs the `apex` it audits — the discovery is apex-scoped, every "
            "externally_managed mark on this surface is scoped to ONE apex, and a run that cannot say "
            "which apex it saw can be judged against neither")
    rows, errors = discover(apex)
    if errors:
        raise DiscoveryIncomplete(apex, errors)
    mappings = apex_mappings(_current(inventory), apex)
    report = reconcile_dns(list(rows), mappings, apex=apex)
    run = build_domain_audit_run(report, apex=apex, opened_by=_actor(signer) or None,
                                 started_at=started_at,
                                 expect_discovered=len(live_hosts(rows, apex))
                                 + len(other_records(rows, apex)))
    kuri, path = inventory.file_audit_run(run, signer=signer, committed_at=committed_at or _now_iso())
    return {**_identity(COMPLETENESS_AUDIT), "apex": apex, "run": run, "uuid": run["uuid"],
            "status": run["status"], "surface": run["surface"], "kuri": kuri, "path": path,
            "unrecorded_hosts": _unrecorded(run),
            **_standing_of(run, inventory.list_externally_managed())}


def _unrecorded(run: dict) -> list:
    """The hosts this run found under the apex that NO mapping and no mark accounts for — the finding the
    whole surface exists to produce, lifted out of the run's `findings` so a console does not have to know
    the report's internal shape to show it. It is the run's OWN `unfiled` class, filtered to this
    surface's discovered kind: `not_modeled` rows (mail, verification) are categorized and reconciled
    against nothing, so reporting them here would manufacture findings out of a correctly-empty class.

    THE FILTER IS DEFENSIVE AND CURRENTLY UNFALSIFIABLE, which is recorded rather than argued away.
    `reconcile_dns` puts only `dns_host` entries to `_judge_disposition`, so nothing else can reach
    `unfiled` on a DNS run and deleting the `kind` test changes no answer any input can produce (a
    mutation run confirmed it kills no test). It stays because the class it reads is a shared shape whose
    membership is decided in another module — the moment a second dispositionable kind is added there,
    this list would otherwise start naming rows as unrecorded HOSTS that are not hosts."""
    findings = run.get("findings") or {}
    return [u.get("id") for u in (findings.get("unfiled") or []) if u.get("kind") == DNS_MARK_KIND]


def _standing_of(run: dict, marks: list, *, now: Optional[str] = None) -> dict:
    """Where this run's frozen findings stand right now — `tools.audit._standing` verbatim, on a DNS run.

    IT IS THE SAME FUNCTION AND NOT A DNS COPY OF IT. `blockers_for` already dispatches the gate on the
    run's own frozen `surface`, and `marks_in_frame` is surface-agnostic, so a copy here would be a second
    derivation of "what is still outstanding" that could disagree with the close that follows it."""
    return _standing(run, marks, now=now)


def get_dns_completeness_audit(*, inventory: Any, run_uuid: str, now: Optional[str] = None,
                               sleep: Optional[Callable[[float], Any]] = None) -> dict:
    """One DNS run by uuid, plus where its findings STAND — `tools.audit.get_audit`'s twin, through the
    same body (`_get_run`) with this surface named.

    REFUSES a SERVICE run with `WrongAuditSurface`. Both surfaces file into one `audit_runs/` folder, so
    a uuid alone does not say which audit a run belongs to; only its frozen `surface` does, and a console
    that reads a service run here would render a cloud-footprint verdict under a cname heading."""
    from physical.audit_run import SURFACE_DNS  # noqa: PLC0415 — pure, kept lazy

    got = _get_run(inventory=inventory, run_uuid=run_uuid, surface=SURFACE_DNS, sleep=sleep,
                   use_instead="get_audit", now=now)
    return {**_identity(COMPLETENESS_AUDIT), "apex": got["run"].get("project"),
            "unrecorded_hosts": _unrecorded(got["run"]), **got}


def close_dns_completeness_audit(*, inventory: Any, signer: Any, run_uuid: str,
                                 closed_at: Optional[str] = None,
                                 sleep: Optional[Callable[[float], Any]] = None) -> dict:
    """CLOSE a DNS run — the claim that every live host under the apex was accounted for.

    Every refusal is `physical`'s: `close_audit_run` raises `AuditRunNotClosable` with `.blockers` from
    `domain_close_blockers` (the DNS gate, selected by the run's own `surface`), `check_close_moment`
    refuses a backdated close, and `Inventory.file_audit_run` re-checks both plus the immutability of a
    closed run at the write path. The `closed_claim` stored on the record is `domain_closed_claim`'s, which
    already says in words that it establishes nothing about whether the mapped hosts reach a running
    service — the same qualification `does_not_answer` carries here.

    ONE MOMENT for the judgement, the record and the commit — `close_audit`'s rule, and the reason there is
    no separate `committed_at` parameter. REFUSES a SERVICE run (`WrongAuditSurface`)."""
    from physical.audit_run import SURFACE_DNS  # noqa: PLC0415 — pure, kept lazy

    closed = _close_run(inventory=inventory, signer=signer, run_uuid=run_uuid, surface=SURFACE_DNS,
                        sleep=sleep,
                        use_instead="close_audit", closed_at=closed_at)
    return {**_identity(COMPLETENESS_AUDIT), "apex": closed["run"].get("project"),
            "unrecorded_hosts": _unrecorded(closed["run"]), **closed}


# ---- the OTHER cname audit: mappings against service records ------------------------------


def audit_cname_service_reachability(*, inventory: Any, include_retired: bool = False,
                                     audited_at: Optional[str] = None) -> dict:
    """Does every recorded cname reach a service that is actually RUNNING? `Inventory.audit_cnames`,
    reachable in production for the first time. Reads only the book; writes nothing.

    THE FINDINGS, in `physical.domain_mapping.CnameAudit`'s own vocabulary:
      * `dangling`            — the mapping resolves to a service record that is NOT running. The hostname
                                is up and points at something deliberately stopped. Reaching a RECORD is
                                not reaching a service, which is why this class exists at all;
      * `unresolved_services` — the mapping names a service and no service record claims it;
      * `stale_hints`         — the stored `service_yobj` path is dead and the resource_id scan found the
                                service anyway: a WARNING, since the fallback recovered the answer;
      * `unknown_kind`        — filed before the `resource_kind` discriminator and never guessed;
      * `unhinted`            — a service mapping with no hint (the walk costs a scan).

    `all_mappings_dispositioned` is `CnameAudit.complete` — every audited mapping landed in exactly one of
    internal/external — and it is RENAMED here on purpose. "complete" beside a cname audit reads as "the
    cname surface is complete", which is the completeness claim this audit does not make and cannot make:
    the set it is complete OVER is the set of mappings it was handed, and a host with no mapping is
    invisible to it. `resolution` is the weaker true statement about what the walk actually established.

    NO `apex` FILTER. The book-wide set is what `Inventory.audit_cnames` audits, and the identity behind
    `all_mappings_dispositioned` is stated over exactly the set handed in — a second selection rule here
    would silently change what that boolean is about. Grouping by host belongs to the reader.

    `include_retired` is the book method's own parameter and defaults False for its reason: a retired
    mapping's service is legitimately gone, so resolving it manufactures findings out of correctly
    finished work."""
    audit = _current(inventory).audit_cnames(include_retired=include_retired)
    return {**_identity(REACHABILITY_AUDIT),
            "audited_at": audited_at or _now_iso(),
            "include_retired": bool(include_retired),
            "ok": audit.ok,
            "all_mappings_dispositioned": audit.complete,
            "mappings_audited": audit.audited,
            "internal": len(audit.internal),
            "external": len(audit.external),
            "resolution": audit.resolution(),
            "summary": audit.summary(),
            "dangling": [{"host": d["mapping"].get("host"),
                          "resource_id": d["mapping"].get("resource_id"),
                          "service_status": d.get("status")} for d in audit.dangling],
            "unresolved_services": [{"host": u["mapping"].get("host"),
                                     "resource_id": u["mapping"].get("resource_id"),
                                     "hint": u.get("hint")} for u in audit.unresolved_services],
            "stale_hints": [{"host": s["mapping"].get("host"), "hint": s.get("hint")}
                            for s in audit.stale_hints],
            "unknown_kind": [m.get("host") for m in audit.unknown_kind],
            "unhinted": [m.get("host") for m in audit.unhinted]}


# ---- registry wiring (dispatch adapters) -------------------------------------------------


@tool("open_dns_completeness_audit")
def _open_dns_completeness_audit_tool(ctx: Any, **params: Any) -> dict:
    cfg = _audit_cfg(ctx)
    _refuse_hand_stamped("open_dns_completeness_audit", params)
    apex = str(params.pop("apex", "") or "")
    return open_dns_completeness_audit(discover=live_dns_probe(ctx, apex),
                                       inventory=live_inventory(cfg, ctx),
                                       signer=getattr(ctx, "signer", None), apex=apex, **params)


@tool("get_dns_completeness_audit")
def _get_dns_completeness_audit_tool(ctx: Any, **params: Any) -> dict:
    return get_dns_completeness_audit(inventory=live_inventory(_audit_cfg(ctx), ctx), **params)


@tool("close_dns_completeness_audit")
def _close_dns_completeness_audit_tool(ctx: Any, **params: Any) -> dict:
    _refuse_hand_stamped("close_dns_completeness_audit", params)
    return close_dns_completeness_audit(inventory=live_inventory(_audit_cfg(ctx), ctx),
                                        signer=getattr(ctx, "signer", None), **params)


@tool("audit_cname_service_reachability")
def _audit_cname_service_reachability_tool(ctx: Any, **params: Any) -> dict:
    _refuse_hand_stamped("audit_cname_service_reachability", params)
    return audit_cname_service_reachability(inventory=live_inventory(_audit_cfg(ctx), ctx), **params)


# ---- live wiring (production only) -------------------------------------------------------

# The tenant secret the Cloudflare API token lives in. NAMED here and resolved NOWHERE here: this package
# has no Secret Manager / `mnem_contracts` dependency by construction (`context.ToolContext`), so the
# caller (mnem-cloud's custodian session, D5) reads this secret and injects the value on `ctx.config`
# exactly as it already does for `DeployConfig.cf_token`. The name is carried so a 501 can tell an
# operator which secret went unwired, rather than "no token".
CF_TOKEN_SECRET = "cloudflare-api-token"


def live_dns_probe(ctx: Any, apex: Optional[str] = None) -> Callable[[str], Any]:
    """The live discovery seam: `physical.cloudflare_dns.discover_dns` bound to the caller-injected token,
    returning `discover(apex) -> (rows, errors)` so the pure body's contract holds and there is ONE place
    the audited apex is decided (`open_dns_completeness_audit`).

    FAILS CLOSED, with a typed `NotImplementedError` (→ 501), when there is no apex or no token. It never
    fabricates an empty zone, and the reason is sharper than on the cloud surface: an empty listing
    reconciles with NOTHING unrecorded, states a tri-state completeness of None rather than a clean bill
    (`dns_completeness_statement`), and would still put an immutable record of a listing nobody performed
    into the trail. `discover_dns` itself already refuses a partial sweep and refuses an apex whose zone is
    invisible or ambiguous; this factory is the wall in front of it, not a softening of it.

    THE READER, NEVER THE ZONE CLIENT (the plan's §6c). `physical.cloudflare_dns.CloudflareDnsReader` is
    structurally incapable of writing — its transport seam is `get(path)`, with no method and no payload
    parameter — while `publish.CloudflareZone` owns every write this estate makes to a zone. Handing the
    audit the zone client would give a discovery the capability to change what it is auditing, so this
    factory builds the reader and `deploy.live_cloudflare` keeps building the writer."""
    apex = str(apex or "").strip()
    if not apex:
        raise NotImplementedError(
            "dns audit driver unavailable: no apex to audit — pass `apex` with the ask. There is no "
            "default and no env fallback: an audit that discovered one apex and recorded another would be "
            "a false audit trail rather than a missing one.")
    token = str(getattr(getattr(ctx, "config", None), "cf_token", "") or "")
    if not token:
        raise NotImplementedError(
            f"dns audit driver unavailable: no Cloudflare API token — the CALLER must resolve it (the "
            f"tenant secret {CF_TOKEN_SECRET!r}) and pass it as DeployConfig.cf_token on the ToolContext; "
            f"this library resolves no secrets. Refusing rather than listing nothing: an empty zone would "
            f"reconcile with no host unrecorded, which is the false all-clear this audit exists to prevent.")
    try:
        from physical.cloudflare_dns import CloudflareDnsReader, discover_dns  # noqa: PLC0415 — live-only
    except ImportError as e:  # pragma: no cover — path-dependent; the availability contract is tested
        raise NotImplementedError(
            f"dns audit driver unavailable: the archivist physical toolchain is not importable "
            f"({e})") from e

    reader = CloudflareDnsReader()

    def _discover(for_apex: str) -> Any:
        return discover_dns(for_apex, token=token, reader=reader)

    return _discover
