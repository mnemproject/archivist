"""Audit tools — the cloud-footprint AUDIT LIFECYCLE, run live against a real GCP project and a real
inventory book (docs/audit-completeness-build-plan.md, PR E).

PRs B/C/C2/D built the whole mechanism and left it reachable only from `ops/cloud-footprint.py`, which is a
CLI a human runs from a checkout. These four tools are how the custodian CONSOLE runs it: open a run,
read it, disposition a finding, close it — the same four verbs `POST /v1/audits`, `GET /v1/audits/{id}`,
`POST /v1/audits/{id}/findings/{k}/external` and `POST /v1/audits/{id}/close` are the HTTP face of, exactly
as `describe_service_target` is what `GET /v1/requests/{uuid}/deploy-target` calls today.

NOTHING ABOUT THE AUDIT IS DECIDED HERE. `physical.gcp_discovery.discover_gcp` lists,
`physical.footprint.reconcile_footprint` classifies, `physical.audit_run.build_audit_run` /
`close_blockers` / `close_audit_run` own the lifecycle and its refusals, `physical.externally_managed`
owns what a mark must carry, and `Inventory.file_audit_run` re-checks the immutability and close gates at
the write path. This module maps a named `kind` + params onto those, resolves the live seams, and returns
the record. A second opinion about what counts as a finding is precisely the failure `physical.audit_run`'s
docstring spends four paragraphs refusing, so there is none here.

TESTABILITY (mirrors `tools.deploy`): every tool BODY is a pure function over INJECTED seams — a
`discover(project) -> (discovered, errors)` callable and an `inventory` book object — so the tests run
fully offline against fakes. The LIVE wiring (subprocess/gcloud, the bootstrap Stack, the archivist
toolchain) lives ONLY in the `live_*` factories the `@tool` adapters call, never at module import: this
package declares `dependencies = []` and must stay importable in a bare env with no archivist tree.

THE IMPORT THAT WOULD HAVE 501'd. The discovery this module runs was DEFINED in `ops/cloud-footprint.py`
until this change. `ops/` has no `__init__.py`, resolves via PEP-420 only when the repo ROOT is on
`sys.path`, and is never staged into the toolbox image — `from ops.kilai import _build_stacks` is the
already-recorded live incident (`skills/mnem-custodian-console-testing/SKILL.md` item 2), and it passes
every offline test before it fails in production. So the mechanics moved to `physical.gcp_discovery` /
`physical.footprint`, which the image installs, and the CLI imports them BACK from there. One
implementation, and both consumers mean the same thing by "discovered".

**OPEN AND CLOSE ARE WRITES, AND THEY NEED NO GOVERNANCE PLUMBING — because there is none at this layer.**
The question is worth stating because it looks like one: `describe_service_target` is a read and
`deploy_service` files an on-chain record, yet NEITHER carries any authorization machinery — both are plain
`@tool` entries, and the operator's approve-click upstream (the request leaf, `physical.requests`) IS the
authorization for the tools that need one. An audit run is different again: it is the custodian acting on
THEIR OWN book, about THEIR OWN tenant project, with no operator request to fulfil and nothing granted to
anybody. The plan's PR E puts all four behind custodian-session routes, not the request pipeline. So these
adapters look like `describe_service_target` — resolve the seams, call the pure body — and the fact that
two of them write a leaf changes nothing about the shape.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

from ..registry import tool
from .deploy import DeployConfig, open_inventory_book
from .onboarding import _now_iso

DEFAULT_PROVIDER = "gcp"


class DiscoveryIncomplete(RuntimeError):
    """The provider listing FAILED (auth, a disabled API, a permission gap), so the discovery is partial.
    `.errors` is `[(resource_type, reason)]`, the list `discover_gcp` returns.

    A TYPED REFUSAL RATHER THAN A RUN. `ops/cloud-footprint.py` answers this case with exit 2 — no verdict,
    neither a pass nor a finding — and the console's equivalent is to open no run at all. Recording one
    would put an IMMUTABLE record of a discovery that did not happen into the audit trail: its
    `discovered_count` would be the count of what gcloud managed to list, its findings would classify a
    fraction of the project, and (`physical.audit_run`) nothing downstream could ever tell that run from an
    honest one — including the close, which would then sign a completeness claim over a surface the run
    never saw. `physical.audit_run`'s own docstring names this signal as living in the CLI and not being
    passed; this is where it gets passed."""

    def __init__(self, project: str, errors: list) -> None:
        self.errors = list(errors)
        super().__init__(
            f"REFUSING to open an audit run over {project!r}: the discovery is INCOMPLETE — "
            + "; ".join(f"{kind}: {reason}" for kind, reason in self.errors)
            + ". A failed listing is not an empty one, and a run recorded over a partial discovery is an "
              "immutable record of a moment that was never observed. Fix the listing (gcloud auth · enable "
              "the API · check the project) and re-open.")


class WrongAuditSurface(ValueError):
    """The run named exists, and it audited the OTHER surface — a DNS run reached through the service
    lifecycle's tools, or the reverse.

    Both surfaces file `audit_run` records into ONE folder of ONE book (`audit_runs/`), so a uuid alone
    does not say which audit it belongs to; only the run's frozen `surface` field does. `physical` already
    dispatches the close gate and the closed claim on that field (`audit_run.blockers_for` / `claim_for`),
    so nothing here would be judged by the wrong gate — but a CONSOLE that reads a DNS run through
    `get_audit` renders it under the heading of an audit that was never run, and the plan's §6b names
    exactly that rendering as the false all-clear this surface exists to prevent: "a clean cname audit over
    an apex full of unrecorded hosts". The tool boundary is where that is made impossible, so the refusal
    NAMES the tool that does answer for this run rather than answering anyway."""

    def __init__(self, run_uuid: str, found: str, expected: str, use_instead: str) -> None:
        self.run_uuid, self.found, self.expected = run_uuid, found, expected
        super().__init__(
            f"audit run {run_uuid!r} audited the {found!r} surface and this tool answers for the "
            f"{expected!r} one. They are different audits asking different questions of different "
            f"evidence, and rendering one under the other's heading is how an apex full of unrecorded "
            f"hosts comes to be reported as clean. Use {use_instead!r} for this run.")


class AuditRunNotFound(LookupError):
    """No `audit_runs` leaf for this uuid in the configured inventory book. A typed error so the HTTP
    wrapper can answer 404 — `ToolNotFound` is the package's precedent for "the client named something that
    does not exist" being a 4xx rather than a runner bug.

    **AND IT SAYS WHAT IT ACTUALLY CHECKED.** A run is visible to a later dispatch only once its write is
    ANCHORED, so for a few seconds after `open_audit` returns, the run exists and this lookup cannot see
    it. Measured live on the mnembyte tenant (2026-08-13): the run became readable 6s after the open
    responded, and in that window `get_audit` and `close_audit` both answered "no audit run …" — a definite
    absence for a record that was already filed, which reads as data loss. `_run_of_surface` now WAITS out
    that window; when it still finds nothing it raises this, and the message names the wait rather than
    claiming the book was consulted at a moment it was not."""

    def __init__(self, run_uuid: str, *, waited_s: float = 0.0) -> None:
        self.run_uuid = run_uuid
        self.waited_s = waited_s
        waited = (f" (looked for {waited_s:g}s, re-reading the anchored root each time — a run filed in the "
                  f"last moment or two is not yet anchored and would appear on a retry)") if waited_s else ""
        super().__init__(f"no audit run {run_uuid!r} in the custodian inventory book{waited}")


def _actor(signer: Any) -> str:
    """The address a claim is attributed to: the SIGNER'S OWN ss58, and nothing else.

    There is deliberately no override parameter. `opened_by` / `marked_by` / `closed_by` are the whole
    auditability of these records — "who claimed this, when, and why" — and an attributed actor the caller
    can NAME is not attribution, it is a text field. A request body could then close a run in another
    custodian's name, and the record would be immutable and indistinguishable from an honest one. The key
    that signs the write is the only thing here that cannot be asserted by whoever asked for it."""
    return str(getattr(signer, "ss58_address", "") or "").strip()


# The fields this module stamps from the SIGNER and the CLOCK. A request body naming any of them is
# REFUSED rather than ignored: a caller who set `started_at` believes they set it, and `started_at` is in
# `RECORDED_DISCOVERY` — it would be frozen into an immutable record as the moment the discovery was
# taken, which it was not. Silently dropping the value leaves the same false belief with no error to read.
#
# THE LIST IS THE DISCIPLINE, so it grows with the vocabulary. `filed_by` is here because
# `tools.inventory.file_infra_record` reports one (#535): without the name in this set an ask could reach a
# tool that honoured it, and the refusal would depend on that tool happening not to have a parameter for it
# — which is an accident of a signature, not a wall.
HAND_STAMPED_PARAMS = frozenset({"opened_by", "marked_by", "closed_by", "filed_by",
                                 "started_at", "marked_at", "closed_at", "committed_at",
                                 # `audited_at` is reported by `audit_cname_service_reachability`
                                 # (`tools.domain_audit`) — the moment that read of the book was taken.
                                 # It is in this set for the same reason `started_at` is: a caller who
                                 # names it is stating when a reachability audit was run, and a console
                                 # showing "as of <a moment the ask chose>" beside findings read at a
                                 # different one is a report that dates its own evidence wrongly.
                                 "audited_at",
                                 # `tools.versions`' attribution + moment. `reverted_by`/`forked_by` are a
                                 # `book_version`'s whole auditability and the record is IMMUTABLE once
                                 # filed, so a mis-attributed revert stays mis-attributed forever — the
                                 # `closed_by` argument, on a record with no lifecycle to correct it
                                 # through. `anchored_at` is stronger than `started_at`: it is part of the
                                 # version's IDENTITY (the uuid5 triple), so a caller who names it chooses
                                 # WHICH record their write lands on, and a stated moment matching an
                                 # existing version turns a fresh anchor into an attempted rewrite of an
                                 # old one — refused, but for a reason that has nothing to do with the ask.
                                 "anchored_by", "reverted_by", "forked_by", "anchored_at"})


def _refuse_hand_stamped(kind: str, params: dict) -> dict:
    """Refuse any `HAND_STAMPED_PARAMS` a request tried to set. The pure bodies still ACCEPT them — a test
    needs a fixed clock, and an injected clock is the house pattern — but nothing reachable from an HTTP
    body may reach them."""
    named = sorted(HAND_STAMPED_PARAMS & set(params))
    if named:
        raise ValueError(
            f"{kind} does not accept {named} from the ask — these are stamped by the hand itself, from the "
            f"signing key and the clock. An author a caller can name is not an author (the record would be "
            f"immutable and indistinguishable from an honest one), and `started_at` is part of the "
            f"RECORDED_DISCOVERY a run may never rewrite.")
    return params


# ---- the tools (pure BODIES; injected seams) ---------------------------------------------


def _current(inventory: Any) -> Any:
    """Freshen the book to the anchored root BEFORE anything reads it, and return it.

    **THE BOOK IS NEW ON EVERY DISPATCH.** `live_inventory` builds a `PrincipalBook` per call, and a fresh
    one has an EMPTY tree and an empty `_paths` until `_ensure_current()` reads the anchored root. Two
    reads reach book methods that do not freshen for themselves, and both fail SILENTLY rather than loudly:

      * `get_audit_run` → `_read_sharded_record` is a bare `has_path`, so every run filed by a previous
        dispatch reads as ABSENT — `get_audit` and `close_audit` would 404 on every run on the book.
      * `assets_by_folder` (inside `book_records`) reads `_paths` directly — the empty-asset-map defect
        that file's own docstring now carries.

    And a third, at the WRITE path: `file_audit_run`'s permanence gates (`RECORDED_DISCOVERY`, the
    closed-run refusal) run `_read_sharded_record` BEFORE `_file_sharded_record` freshens, so on a stale
    book they see no existing record and wave through the rewrite they exist to refuse.

    The deploy tools never hit this and looked like a safe precedent: every `LiveFleet` read goes through
    `list_cloudrun_services()`, which freshens for itself. These are the first tools to reach a book method
    that does not, which is why this is a call and not an assumption."""
    inventory._ensure_current()
    return inventory


def open_audit(*, discover: Callable[[str], Any], inventory: Any, signer: Any,
               project: str, provider: str = DEFAULT_PROVIDER,
               started_at: Optional[str] = None,
               committed_at: Optional[str] = None) -> dict:
    """Run the footprint audit and OPEN a run recording what it found. Returns the filed `audit_run` yObj.

    The four steps, each delegated whole:
      1. `discover(project) -> (discovered, errors)` — the provider listing. A non-empty `errors` REFUSES
         (`DiscoveryIncomplete`); see that class.
      2. the BOOK side: `physical.footprint.book_records(inventory)` (the record APIs, never the asset map
         alone — #503), scoped to the audited project by `scope_records_to_project` (a custodian book spans
         every project they run; a record from another one produces verdicts out of thin air, and marks are
         exempt so a wrong-project disposition can be REFUSED OUT LOUD rather than silently dropped).
      3. `reconcile_footprint(..., project=, provider=)` — the classification, including the coverage-gap
         guard and the completeness statement.
      4. `build_audit_run(report, expect_discovered=len(discovered))` and `inventory.file_audit_run`.

    `expect_discovered` is passed DELIBERATELY, not defensively. `build_audit_run` derives the count from
    the report's own classes and raises when the caller's own count disagrees, which is the check that the
    report was built from THIS discovery — the one thing this function could get wrong that nothing
    downstream could detect, because the run would then be an audit trail assembled from two moments.

    A run is opened even when the report is filthy — that is the point of a lifecycle. The findings are a
    frozen snapshot; disposing of them (`mark_finding_external`, or fixing the world) and then closing is
    the work the record exists to track."""
    from physical.audit_run import build_audit_run  # noqa: PLC0415 — pure, kept lazy (import-light)
    from physical.footprint import (book_records, reconcile_footprint,  # noqa: PLC0415
                                    scope_records_to_project)

    project = str(project or "").strip()
    provider = str(provider or DEFAULT_PROVIDER).strip()
    if not project:
        raise ValueError(
            "open_audit needs the `project` it audits — discovery is project-scoped, every "
            "externally_managed mark is scoped to ONE project, and a run that cannot say which project it "
            "saw can be judged against neither")
    discovered, errors = discover(project)
    if errors:
        raise DiscoveryIncomplete(project, errors)
    records, out_of_scope = scope_records_to_project(book_records(_current(inventory)), project)
    report = reconcile_footprint(list(discovered), records, project=project, provider=provider)
    run = build_audit_run(report, provider=provider, project=project,
                          opened_by=_actor(signer) or None,
                          started_at=started_at, expect_discovered=len(discovered))
    kuri, path = inventory.file_audit_run(run, signer=signer, committed_at=committed_at or _now_iso())
    return {"run": run, "uuid": run["uuid"], "status": run["status"], "kuri": kuri, "path": path,
            **_standing(run, inventory.list_externally_managed()),
            # Reported, never silently dropped — the CLI prints the same line. A record naming another
            # project is NOT drift, and an operator who sees a smaller record count than they expect must
            # be able to tell "out of scope for this run" from "missing from the book".
            "out_of_scope_records": len(out_of_scope)}


def _standing(run: dict, marks: list, *, now: Optional[str] = None) -> dict:
    """Where this run's frozen findings STAND against the dispositions in the book right now (#518/#519).

    Returns `{"blockers": [...], "marks_out_of_frame": [...]}`.

    `blockers` is `physical.audit_run.blockers_for` verbatim — the same list the close refuses with, so a
    console renders the Close button's disabled state and its REASON from the close's own vocabulary rather
    than deciding for itself what counts as outstanding.

    **`blockers_for`, NOT `close_blockers`, and the difference is the whole of the DNS surface's safety.**
    `close_blockers` is the SERVICE gate; `blockers_for` dispatches on the run's own frozen `surface` to
    that gate or to `domain_audit_run.domain_close_blockers`. Since D2 the two gates ask structurally
    different questions of the completeness statement, so a DNS run judged by the service gate reads a
    statement carrying the other surface's terms — the answer is arbitrary rather than conservative, and
    the arbitrary direction includes "no blockers". `close_audit_run` and `Inventory.file_audit_run` have
    dispatched here since D2; a tool response that did not would show a console a Close button whose
    enabled state disagreed with the close that follows it.

    `marks_out_of_frame` is the tool layer's answer to a real gap #519 opened: a mark whose `project` is
    MISTYPED is out of the run's frame, so it correctly bars nothing — and, until now, appeared NOWHERE. The
    operator files a disposition, clicks Close, reads "UNFILED …", and is never told that the mark they just
    filed is not about this run. Keeping it out of `blockers` is right; keeping it invisible is not.

    IT ASKS THE FRAME, IT DOES NOT RE-DERIVE IT. Membership is `footprint.marks_in_frame`'s decision — the
    same call `redisposition` makes before judging anything — so this list is the exact complement of the
    set the close was judged on.

    **AN EARLIER VERSION INFERRED THE COMPLEMENT FROM THE RE-JUDGED REPORT'S CONTENTS** (the marks named in
    `externally_managed` / `expired_marks` / `inapplicable_marks` / `unmatched_marks` / `superseded_marks`)
    and could therefore state something FALSE. `footprint._judge_disposition` stops at the first mark that
    APPLIES, so when two marks name one resource the loser is consulted and filed in no class — and it
    would have been reported as out of frame, with "this run discovered no resource with that id", which is
    wrong on both counts. The realistic path there is an operator correcting a mistyped `kind`: `kind` is
    part of the mark's uuid5, so the correction does not supersede the typo and both marks persist. The
    stale one is IN frame and correctly named INAPPLICABLE by the report; a derived set of a derived set
    flipped it into a sentence denying the resource exists.

    It lives in the TOOL's response and not on `FootprintReport`: that dataclass's field set is exactly what
    `report_as_dict` writes and `report_from_dict` DEMANDS in full, so a new field there would refuse every
    run already stored."""
    from physical.audit_run import blockers_for, run_report  # noqa: PLC0415 — pure, kept lazy
    from physical.footprint import marks_in_frame  # noqa: PLC0415 — pure, kept lazy

    in_frame = {_mark_key(m) for m in marks_in_frame(run_report(run), marks, project=run.get("project"),
                                                     provider=run.get("provider"))}
    return {"blockers": blockers_for(run, marks=marks, now=now),
            "marks_out_of_frame": [_out_of_frame(m, run) for m in marks
                                   if _mark_key(m) not in in_frame]}


def _mark_key(mark) -> Any:
    """A mark's identity for set membership — its uuid5 (deterministic on provider/project/kind/
    resource_id, so re-marking supersedes) or, failing that, object identity. Never the resource_id alone:
    two projects legitimately mark same-named resources."""
    if not isinstance(mark, dict):
        return id(mark)
    return mark.get("uuid") or id(mark)


def _out_of_frame(mark: dict, run: dict) -> dict:
    """One out-of-frame mark, as a console can show it. `why` EXPLAINS a decision already taken (the mark
    was not consulted) from the two facts that can produce it; it does not re-take the decision."""
    same_project = (str(mark.get("project") or "").strip().lower()
                    == str(run.get("project") or "").strip().lower())
    same_provider = (str(mark.get("provider") or "").strip().lower()
                     == str(run.get("provider") or "").strip().lower())
    if not same_project or not same_provider:
        why = (f"the mark is scoped to {mark.get('provider')} project {mark.get('project')!r} and this run "
               f"audited {run.get('provider')} project {run.get('project')!r} — check the project id: a "
               f"mark in one tenant never silences a finding in another")
    else:
        why = ("this run discovered no resource with that id, so the mark disposes of nothing HERE — it "
               "may still apply to another run, or the id may be wrong")
    return {"uuid": mark.get("uuid"), "kind": mark.get("kind"), "resource_id": mark.get("resource_id"),
            "project": mark.get("project"), "provider": mark.get("provider"),
            "marked_at": mark.get("marked_at"), "expires_at": mark.get("expires_at"), "why": why}


# The pauses between re-reads while waiting for a just-filed run to become visible, in seconds. The window
# being closed is the ANCHOR: a write is durable immediately and visible to a LATER dispatch only once the
# root it produced is anchored — measured at ~6s on the mnembyte tenant (2026-08-13), during which
# `get_audit` and `close_audit` reported a run that existed as absent.
#
# THEY BACK OFF RATHER THAN TICK, and that is the whole design. A flat one-second poll long enough to cover
# the anchor makes every GENUINE 404 — a typo, a stale link, a uuid from another tenant — wait the entire
# budget before answering, and the console's own timeout ladder is not much longer than that. Backing off
# spends almost nothing on the common case (a run that anchors quickly is found on the first or second
# retry) while capping the cost of a uuid that will never exist at ~12s across six reads.
ANCHOR_POLL_DELAYS = (0.25, 0.5, 1.0, 2.0, 4.0, 4.0)


def _run_once_anchored(inventory: Any, run_uuid: str, *, sleep: Optional[Callable[[float], Any]] = None,
                       delays: Sequence[float] = ANCHOR_POLL_DELAYS) -> tuple:
    """`(run_or_None, seconds_waited)` — the point lookup, re-freshening between attempts until the run
    appears or the delays run out.

    **RE-FRESHENING IS THE MECHANISM, NOT THE SLEEPING.** `_current` reads the ANCHORED root; pausing
    without calling it again would re-ask the same stale tree and burn the budget for nothing. So every
    attempt is a fresh `_ensure_current()` followed by a fresh point lookup, and the pause is only what
    separates them.

    `sleep` is INJECTED, so the suite proves the retry without spending real seconds — a fake records the
    pauses it was asked for, which is also how the budget is asserted. The live default is resolved lazily
    for the reason every live seam in this package is: importing this module should not reach for a clock."""
    waited = 0.0
    for delay in (*delays, None):
        run = _current(inventory).get_audit_run(run_uuid)
        if run is not None or delay is None:
            return run, waited
        if sleep is None:
            import time  # noqa: PLC0415 — live-only, kept lazy
            sleep = time.sleep
        sleep(delay)
        waited += delay


def _run_of_surface(inventory: Any, run_uuid: str, *, surface: str, use_instead: str,
                    sleep: Optional[Callable[[float], Any]] = None) -> dict:
    """The run named, on a FRESHENED book, CHECKED to be one this lifecycle answers for. Raises
    `AuditRunNotFound` (→ 404) or `WrongAuditSurface` (→ 4xx); never returns another surface's run.

    The surface is read through `physical.audit_run.surface_of`, so a run filed before that field existed
    answers `"service"` — a true statement about those records rather than a default (`surface_of`'s own
    rule, and the plan's §6a instruction to D4 in one line). Deriving it any other way here would give this
    package a second opinion about what a legacy run audited."""
    from physical.audit_run import surface_of  # noqa: PLC0415 — pure, kept lazy

    run_uuid = str(run_uuid or "").strip()
    if not run_uuid:
        raise ValueError("this tool needs a `run_uuid`")
    run, waited = _run_once_anchored(inventory, run_uuid, sleep=sleep)
    if run is None:
        raise AuditRunNotFound(run_uuid, waited_s=waited)
    found = surface_of(run)
    if found != surface:
        raise WrongAuditSurface(run_uuid, found, surface, use_instead)
    return run


def _get_run(*, inventory: Any, run_uuid: str, surface: str, use_instead: str,
             now: Optional[str] = None, sleep: Optional[Callable[[float], Any]] = None) -> dict:
    """`get_audit`'s body, with the surface it answers for named by the CALLER rather than by the ask.

    ONE READ PATH FOR BOTH SURFACES. The freshen, the point lookup, the typed 404 and the standing of the
    findings are surface-agnostic — the only thing that differs is which lifecycle's tool is entitled to
    the run, and `_standing` already dispatches the gate on the record's own field. `surface` is a
    parameter of this private helper and of NO registered tool: each adapter passes its own constant, so
    there is no ask through which a caller could read a DNS run under the service heading."""
    run = _run_of_surface(inventory, run_uuid, surface=surface, use_instead=use_instead, sleep=sleep)
    return {"run": run, "uuid": run.get("uuid"), "status": run.get("status"),
            "surface": surface,
            **_standing(run, inventory.list_externally_managed(), now=now)}


def _close_run(*, inventory: Any, signer: Any, run_uuid: str, surface: str, use_instead: str,
               closed_at: Optional[str] = None, sleep: Optional[Callable[[float], Any]] = None) -> dict:
    """`close_audit`'s body, surface-named by the caller — `_get_run`'s twin, for the same reason.

    Every judgement stays where it was: `close_audit_run` dispatches the gate and the claim on the run's
    frozen `surface` (`blockers_for` / `claim_for`), and `Inventory.file_audit_run` re-checks both at the
    write path. What this helper adds is the ONE moment (see `close_audit`) and the refusal to close a run
    belonging to the other lifecycle."""
    run = _run_of_surface(inventory, run_uuid, surface=surface, use_instead=use_instead, sleep=sleep)
    from physical.audit_run import close_audit_run  # noqa: PLC0415 — pure, kept lazy

    at = closed_at or _now_iso()
    marks = inventory.list_externally_managed()
    closed = close_audit_run(run, closed_by=_actor(signer), marks=marks, closed_at=at)
    kuri, path = inventory.file_audit_run(closed, signer=signer, committed_at=at)
    return {"run": closed, "uuid": closed["uuid"], "status": closed["status"], "surface": surface,
            "closed_by": closed.get("closed_by"), "closed_at": closed.get("closed_at"),
            "closed_claim": closed.get("closed_claim"), "kuri": kuri, "path": path,
            **_standing(closed, marks, now=at)}


def get_audit(*, inventory: Any, run_uuid: str, now: Optional[str] = None,
              sleep: Optional[Callable[[float], Any]] = None) -> dict:
    """One audit run by uuid — the point lookup (`Inventory.get_audit_run`), plus where its findings STAND.

    The blockers are DERIVED on every read rather than stored — `physical.footprint.report_as_dict`'s rule
    (the record carries the FACTS; the verdict is recomputed from them by the one derivation, every time it
    is asked for, because a stored verdict is a second derivation that ages).

    They are derived from the run's FROZEN findings judged against the marks in the book RIGHT NOW (#518),
    so a disposition filed after the run opened clears its finding here and the run becomes closable. A
    mark that has since EXPIRED brings its finding back. What does NOT move is the world: a resource that
    was `unfiled` and has since been properly filed stays a finding until a new audit sees it.

    `marks_out_of_frame` carries the dispositions that are not about this run at all — see `_standing`.

    IT ANSWERS FOR THE SERVICE SURFACE AND REFUSES A DNS RUN (`WrongAuditSurface`). Both surfaces file
    into one `audit_runs/` folder, so the uuid alone does not say which audit a run belongs to; the DNS
    lifecycle has its own four verbs in `tools.domain_audit`."""
    from physical.audit_run import SURFACE_SERVICE  # noqa: PLC0415 — pure, kept lazy

    return _get_run(inventory=inventory, run_uuid=run_uuid, surface=SURFACE_SERVICE,
                    use_instead="get_dns_completeness_audit", now=now, sleep=sleep)


# The DNS surface's coordinates, as a mark carries them. Copied BY VALUE rather than imported at module
# load for the reason every `physical` import in this file is lazy (this package declares no archivist
# dependency and must import in a bare env); `test_domain_audit_tools.py` pins them against
# `physical.dns_reconcile`'s own constants, so the copy cannot drift silently.
DNS_MARK_PROVIDER = "cloudflare"
DNS_MARK_KIND = "dns_host"


def _check_mark_scope(*, provider: str, kind: str, project: str, resource_id: str) -> None:
    """Refuse a mark whose SCOPE cannot be about the surface its kind names.

    **THE TRAP THIS CLOSES.** `project` means a cloud project on the service surface and an APEX on the
    DNS one, and `externally_managed` cannot tell them apart — both are strings, and its uuid5 hashes
    whatever it is given. So a DNS mark filed with the tenant's GCP project reaching for a default is a
    valid, anchored, immutable record that is out of every DNS run's frame: it bars nothing, disposes of
    nothing, and the tool that filed it reported a kuri and a path. `_standing` would list it under
    `marks_out_of_frame`, which is the report of a mistake already made — this is the refusal before it.

    TWO RULES, BOTH DECIDABLE FROM THE ASK ALONE:

      * `kind="dns_host"` REQUIRES `provider="cloudflare"`. The uuid5 is over
        `externally_managed:{provider}:{project}:{kind}:{resource_id}`, so a `dns_host` mark filed under
        `gcp` is a different record from the one any DNS run consults — and `gcp` is this module's
        `DEFAULT_PROVIDER`, i.e. what an ask that names only the kind gets.
      * a `cloudflare`-scoped mark's `resource_id` must be a host UNDER its `project`. On this surface the
        scope IS an apex and the resource IS a host beneath it (`dns_reconcile.under_apex`, the same
        containment the mapping record and the reconcile both enforce), so the forgotten-apex case —
        `resource_id="app.mnembyte.net"`, `project="mnembyte-tenant"` — is not a judgement call, it is
        arithmetic. This is the wall that still stands if the adapter's default is ever widened again.

    It refuses rather than repairing: inferring the apex from the host would have this tool decide which
    apex a mark is scoped to, and the apex is the audited scope of a run somebody signs."""
    from physical.dns_reconcile import under_apex  # noqa: PLC0415 — pure, kept lazy
    from physical.domain_mapping import normalize_host  # noqa: PLC0415 — pure, kept lazy

    provider = str(provider or "").strip().lower()
    kind = str(kind or "").strip()
    if kind == DNS_MARK_KIND and provider != DNS_MARK_PROVIDER:
        raise ValueError(
            f"a {DNS_MARK_KIND!r} mark is scoped to provider={DNS_MARK_PROVIDER!r}, and this one names "
            f"provider={provider!r}. The mark's uuid is keyed on the provider, so this would file a "
            f"DIFFERENT record from the one the DNS audit consults: it would be filed, anchored and "
            f"reported as a success while disposing of nothing on either surface. Pass "
            f"provider={DNS_MARK_PROVIDER!r} with the apex as `project`.")
    if provider != DNS_MARK_PROVIDER:
        return
    apex, host = normalize_host(str(project or "")), normalize_host(str(resource_id or ""))
    if not apex or not host or not under_apex(host, apex):
        raise ValueError(
            f"a {DNS_MARK_PROVIDER!r} mark is scoped to an APEX and dispositions a host beneath it, and "
            f"{host or str(resource_id)!r} is not under project={apex or str(project)!r}. On this surface "
            f"`project` is the apex the audit run was bounded by — not the tenant's cloud project, which "
            f"is what a forgotten `project=` would otherwise reach for. A mark outside the run's frame "
            f"bars nothing: the finding stays open while this call reports the disposition filed. Pass "
            f"`project=<the audited apex>`.")


def mark_finding_external(*, inventory: Any, signer: Any, provider: str = DEFAULT_PROVIDER,
                          project: str, kind: str, resource_id: str, reason: str = "",
                          expires_at: Optional[str] = None,
                          marked_at: Optional[str] = None, run_uuid: Optional[str] = None,
                          committed_at: Optional[str] = None) -> dict:
    """Disposition a finding by recording that the resource is somebody ELSE's to run — the
    `externally_managed` mark of PR B. Returns the filed mark.

    THE REFUSALS ARE NOT RE-IMPLEMENTED HERE. `build_externally_managed` already refuses a missing
    `reason` (an unexplained explanation is not one), a missing `project` (a mark is scoped to ONE tenant),
    a missing provider/kind/resource_id and an unreadable `expires_at`; `Inventory.file_externally_managed`
    re-checks them at the write path. Re-stating any of them here would create a second wall that can drift
    from the first, and the drift would be silent in the direction that matters — this record's whole job
    is to SILENCE a finding, so a malformed one silences it for nothing.

    IT DOES NOT TOUCH THE RUN, and `run_uuid` is therefore diagnostic only (it rides into the mark's
    `description` so a reader can see which run prompted the decision). Editing the run's findings to
    remove the finding is exactly the laundering path `Inventory.file_audit_run`'s RECORDED_DISCOVERY gate
    refuses: a re-file may advance the lifecycle and may never change what the run saw.

    **AND IT DOES MAKE THE MARKED RUN CLOSABLE (#518/#519).** The run's findings stay frozen; the
    JUDGEMENT over them is current. `close_blockers` re-judges the stored discovery against the marks in
    the book at the close moment (`audit_run.current_report` → `footprint.redisposition`), so
    dispositioning a finding closes THE RUN THAT RAISED IT — otherwise a run that opened with a finding
    could never be closed at all and `list_audit_runs(status="open")` would grow without bound.

    What that re-judging can and cannot see is the line a console must not blur: a mark filed since the
    run opened clears its finding, and a mark that has since EXPIRED brings the finding back and names the
    lapse — but FIXING THE WORLD (filing the missing service record, deleting the stray resource) is
    invisible here, because it is a change to the cloud rather than a record in the book. That disposition
    is only visible to a NEW run. A COVERAGE GAP survives everything: no mark makes a blind run sighted.

    **A MISTYPED `project` MAKES A MARK INVISIBLE TO THIS RUN, and the tool says so.** The mark is out of
    the run's frame (`footprint._marks_in_frame`), so it bars nothing and appears in no blocker — correctly,
    since a mark in one tenant must never silence a finding in another. But an operator who has just filed
    it and still sees "UNFILED …" needs to be told why, so `get_audit`/`open_audit`/`close_audit` return
    `marks_out_of_frame` beside the blockers (see `_standing`). It is not a blocker and must not be
    rendered as one.

    **IT IS THE MARKING TOOL FOR BOTH SURFACES, AND THAT IS WHY `_check_mark_scope` EXISTS.** A DNS
    finding is dispositioned with this same record type at `provider="cloudflare"`, `project=<apex>`,
    `kind="dns_host"` (`physical.domain_audit_run`'s "MARK SCOPING"), so a second marking tool would be a
    second author of one record class. What a second surface DOES add is a way to get the SCOPE wrong that
    the record layer cannot see — `project` is a cloud project on one surface and an apex on the other,
    both are plain strings, and a mark scoped to the wrong one is filed, anchored and reported as a
    success while disposing of nothing. See `_check_mark_scope`."""
    from physical.externally_managed import build_externally_managed  # noqa: PLC0415 — pure, kept lazy

    _check_mark_scope(provider=provider, kind=kind, project=project, resource_id=resource_id)
    marked_by = _actor(signer)
    description = None
    if run_uuid:
        description = (f"{kind} {resource_id} in {project} is externally managed: {reason} "
                       f"(dispositioning a finding of audit run {run_uuid})")
    mark = build_externally_managed(kind, resource_id, project=project, provider=provider, reason=reason,
                                    marked_by=marked_by, marked_at=marked_at, expires_at=expires_at,
                                    description=description)
    kuri, path = _current(inventory).file_externally_managed(mark, signer=signer,
                                                             committed_at=committed_at or _now_iso())
    return {"mark": mark, "uuid": mark["uuid"], "kuri": kuri, "path": path,
            **({"run_uuid": run_uuid} if run_uuid else {})}


def close_audit(*, inventory: Any, signer: Any, run_uuid: str, closed_at: Optional[str] = None,
                sleep: Optional[Callable[[float], Any]] = None) -> dict:
    """CLOSE a run — the claim that the service surface was fully accounted for. Returns the closed record.

    REFUSES with `physical.audit_run.AuditRunNotClosable`, whose `.blockers` NAMES every outstanding
    finding, while any is undispositioned or the run carries a coverage gap. That is the ONE refusal
    shape: `close_audit_run` raises it, `Inventory.file_audit_run` raises the same type at the write path,
    and a structured second refusal invented here would be a second vocabulary for the same answer — and,
    worse, a second opinion about what counts as a finding. The console renders `.blockers`.

    `closed_by` is the signing key's own address and cannot be passed (`_actor`): a close is a SIGNED
    judgement, and `close_audit_run` refuses an unattributed one outright.

    **ONE MOMENT, USED THREE TIMES, AND IT IS DELIBERATELY NOT TWO PARAMETERS.** #519 made `closed_at`
    load-bearing: it is what every mark's `expires_at` is judged against, so the close gate and the write
    gate reading different moments would let a mark expire between them — live to the check, dead to the
    record. `Inventory.file_audit_run` therefore REFUSES a record whose `closed_at` differs from the
    `committed_at` of the write. Taking a separate `committed_at` here would make that mismatch
    expressible, and every caller would then have to remember to keep two values equal; taking one makes
    it unrepresentable. It is the judgement moment, the stamp on the record, and the commit moment.

    A RETRY AT A LATER MOMENT IS A NEW JUDGEMENT, and this function is safe to retry precisely because it
    re-reads and re-decides: a caller who re-drives it gets a fresh moment, the dispositions re-judged at
    that moment, and either a close or a refusal that is true then. Reusing the first attempt's `closed_at`
    to make a re-commit succeed would file a record claiming the marks were judged at a moment they were
    not — which is the backdating `check_close_moment` exists to refuse, arriving by way of a retry.

    IT ANSWERS FOR THE SERVICE SURFACE AND REFUSES A DNS RUN (`WrongAuditSurface`) — see `get_audit`."""
    from physical.audit_run import SURFACE_SERVICE  # noqa: PLC0415 — pure, kept lazy

    return _close_run(inventory=inventory, signer=signer, run_uuid=run_uuid, surface=SURFACE_SERVICE,
                      use_instead="close_dns_completeness_audit", closed_at=closed_at, sleep=sleep)


# ---- registry wiring (dispatch adapters) -------------------------------------------------


def _audit_cfg(ctx: Any) -> "AuditConfig":
    """The `AuditConfig` for this run: the caller's `ctx.config` if it IS one, else built from the
    non-secret env. A `DeployConfig` on `ctx.config` (the console builds one for the deploy routes) is
    ADOPTED for its inventory coords — the audit reads the same book — with the project still coming from
    the env or the ask, because `DeployConfig` has no notion of a tenant project."""
    cfg = getattr(ctx, "config", None)
    if isinstance(cfg, AuditConfig):
        return cfg
    env_cfg = AuditConfig.from_env()
    if isinstance(cfg, DeployConfig):
        return AuditConfig(project=env_cfg.project,
                           inventory_book_uuid=cfg.inventory_book_uuid or env_cfg.inventory_book_uuid,
                           inventory_channel_id=cfg.inventory_channel_id or env_cfg.inventory_channel_id)
    return env_cfg


@tool("open_audit")
def _open_audit_tool(ctx: Any, **params: Any) -> dict:
    cfg = _audit_cfg(ctx)
    _refuse_hand_stamped("open_audit", params)
    project = str(params.pop("project", "") or "") or cfg.project
    return open_audit(discover=live_gcp_probe(cfg, project), inventory=live_inventory(cfg, ctx),
                      signer=getattr(ctx, "signer", None), project=project, **params)


@tool("get_audit")
def _get_audit_tool(ctx: Any, **params: Any) -> dict:
    return get_audit(inventory=live_inventory(_audit_cfg(ctx), ctx), **params)


@tool("mark_finding_external")
def _mark_finding_external_tool(ctx: Any, **params: Any) -> dict:
    cfg = _audit_cfg(ctx)
    _refuse_hand_stamped("mark_finding_external", params)
    # THE DEFAULT IS THE SERVICE SURFACE'S AND ONLY THE SERVICE SURFACE'S. `cfg.project` is the tenant's
    # GCP project; on the DNS surface `project` is the audited APEX, so defaulting there would answer a
    # forgotten `project=` with a value that is wrong in a way the record layer cannot see — an anchored,
    # immutable mark, out of every DNS run's frame, reported as filed. A DNS mark states its apex or it is
    # refused. (`_check_mark_scope` is the wall behind this line; this line is what stops the ask from
    # ever reaching it with a plausible-looking wrong answer already filled in.)
    if not params.get("project"):
        if _is_dns_mark(params):
            # Its OWN sentence, and not `_check_mark_scope`'s. The two refusals answer different asks: this
            # one is "you named no scope at all on a surface whose scope is an apex", the wall behind it is
            # "the scope you named cannot contain this host". Folding them together would leave the
            # narrowing here unfalsifiable — the containment wall refuses the widened default too, for a
            # different reason, so the two would be indistinguishable from any test and the line could be
            # deleted without anything noticing.
            raise ValueError(
                "a DNS-surface mark states the APEX it is scoped to as `project`, and this ask named "
                "none. The tenant's cloud project is NOT a default here: `project` means a cloud project "
                "on the service surface and an apex on this one, `externally_managed` cannot tell them "
                "apart, and a mark filed under the wrong one is valid, anchored and immutable while it "
                "disposes of nothing — the finding stays open and the call reports a kuri. Pass "
                "`project=<the audited apex>`.")
        params["project"] = cfg.project
    # Checked BEFORE the book is opened — the SAME function the body calls, at an earlier moment, never a
    # second rule. A mis-scoped mark is malformed whatever the book's coordinates are, and an operator who
    # gets "inventory driver unavailable" instead of "that host is not under that apex" is told about the
    # wrong problem; `expose_service` resolves its seams early for the mirror-image reason.
    _check_mark_scope(provider=params.get("provider", DEFAULT_PROVIDER), kind=params.get("kind", ""),
                      project=params.get("project", ""), resource_id=params.get("resource_id", ""))
    return mark_finding_external(inventory=live_inventory(cfg, ctx), signer=getattr(ctx, "signer", None),
                                 **params)


def _is_dns_mark(params: dict) -> bool:
    """Does this ask describe a DNS-surface mark? Either coordinate is enough — an ask naming
    `kind="dns_host"` and no provider, or `provider="cloudflare"` and no kind, is asking about the DNS
    surface with half its scope missing, which is precisely the ask that must not be completed from the
    service surface's config."""
    return (str(params.get("provider") or "").strip().lower() == DNS_MARK_PROVIDER
            or str(params.get("kind") or "").strip() == DNS_MARK_KIND)


@tool("close_audit")
def _close_audit_tool(ctx: Any, **params: Any) -> dict:
    _refuse_hand_stamped("close_audit", params)
    return close_audit(inventory=live_inventory(_audit_cfg(ctx), ctx),
                       signer=getattr(ctx, "signer", None), **params)


# ---- live wiring (production only) -------------------------------------------------------


@dataclass(frozen=True)
class AuditConfig:
    """The env the live audit factories need: the TENANT PROJECT the discovery is bounded by, and the
    custodian inventory book the records live in. No secrets — gcloud rides ADC on the instance and the
    book rides the injected Stack.

    `project` has NO fallback to `GOOGLE_CLOUD_PROJECT`, deliberately. On Cloud Run that variable names
    the project the SERVICE runs in, which for a custodian hand is the platform project, not the tenant it
    is auditing — a fallback would silently audit the wrong project and file an immutable run saying it
    audited the right one. It is named explicitly or it is passed with the ask."""

    project: str = ""
    inventory_book_uuid: str = ""
    inventory_channel_id: str = ""

    @classmethod
    def from_env(cls, env: Optional[dict] = None) -> "AuditConfig":
        e = env if env is not None else os.environ
        return cls(project=e.get("MNEM_TENANT_PROJECT", ""),
                   inventory_book_uuid=e.get("MNEM_INVENTORY_BOOK_UUID", ""),
                   inventory_channel_id=e.get("MNEM_INVENTORY_CHANNEL", ""))


def live_inventory(cfg: Any, ctx: Any) -> Any:
    """The custodian inventory book the audit records live in — the SAME book, at the SAME coords, that
    `live_fleet` opens for the deploy tools, opened by the SAME function (`deploy.open_inventory_book`).

    IT IS A SIBLING OF `live_fleet`, NOT A COPY OF IT, AND NOT `live_fleet` ITSELF. The failure-mode logic
    is genuinely shared — one function decides "no coords / channel 0 / no stack / no archivist toolchain"
    and raises the same `NotImplementedError` (→ 501) for both, so the two can never disagree about when
    the book is unavailable. What differs is the WRAPPING: `live_fleet` returns a `LiveFleet`, an adapter
    that exposes exactly `commission`/`get`/`find`/`set_status` and translates the tool's status vocabulary
    into the record's. The audit needs none of that and does need six methods `LiveFleet` does not expose
    (`assets_by_folder`, `get_asset`, `list_cloudrun_services`, `list_externally_managed`,
    `file_audit_run`, `get_audit_run`, `file_externally_managed`), so widening `LiveFleet` to serve both
    would turn a small, closed adapter into a pass-through of the whole book — and the fleet tools would
    then be able to reach records they have no business writing.

    Fails CLOSED for the same reason `live_fleet` does: with the coords unset, `stack.inventory` addresses
    channel 0 and a read there comes back confidently EMPTY. An empty read here is the worst possible
    answer — every discovered service would classify `unfiled`, the coverage guard would fire on a book
    that is fine, and the operator would be told to file records that already exist."""
    return open_inventory_book(cfg, ctx, purpose="audit-record")


def live_gcp_probe(cfg: Any, project: Optional[str] = None) -> Callable[[str], Any]:
    """The live discovery seam: `physical.gcp_discovery.discover_gcp` over the real gcloud runner, bound to
    nothing — the returned callable takes the project, so the pure body's `discover(project)` contract holds
    and there is one place the audited project is decided (`open_audit`).

    Raises `NotImplementedError` (→ 501) when no project is configured or the archivist toolchain is not
    importable; never fabricates an empty discovery. An empty discovery is the single most dangerous fake
    this module could produce: it reconciles clean, states no completeness, and looks like a healthy tenant
    with nothing in it."""
    project = str(project or getattr(cfg, "project", "") or "").strip()
    if not project:
        raise NotImplementedError(
            "audit driver unavailable: no tenant project to audit — set MNEM_TENANT_PROJECT (or pass "
            "`project` with the ask). There is no default: GOOGLE_CLOUD_PROJECT names the project this "
            "service RUNS in, and auditing that one while recording the tenant's name would be a false "
            "audit trail rather than a missing one.")
    try:
        from physical.gcp_discovery import discover_gcp, live_gcloud_runner  # noqa: PLC0415 — live-only
    except ImportError as e:  # pragma: no cover — path-dependent; the availability contract is tested
        raise NotImplementedError(
            f"audit driver unavailable: the archivist physical toolchain is not importable ({e})") from e

    run = live_gcloud_runner()

    def _discover(for_project: str) -> Any:
        return discover_gcp(for_project, run=run)

    return _discover
