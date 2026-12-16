"""The `action` + `action_run` yTypes — "on this event, run these steps" as book content (build plan PR 1).

An ACTION is the GitHub-Actions idea made book-native: a definition living IN the book it automates, matched
against events the chain watcher already emits, and recorded as runs. This module is the DATA LAYER only —
the registry that maps a step kind to a runner (PR 2), the trigger→run dispatcher (PR 3) and the run
lifecycle (PR 4) all build on these records and none of them exist yet. Nothing here executes anything.

Plan of record: `docs/kilai-actions-deployer-design.md`. Companions: `docs/kilai-treebook-design.md`
(config-in-inventory, the `pull_request` queue) and `docs/mnem-application-runtime.md` §7 (the rebuilder,
which is today's ONE hardcoded action and becomes the first registered runner in PR 2).

THE DECISIONS THIS MODULE ENCODES — each one is a wall a later PR must not quietly move:

1. `steps[].kind` IS DELIBERATELY NOT A CLOSED VOCABULARY IN THE TYPE. It is a plain string, resolved
   through the book-type registry at DISPATCH time. An `x:enum` of step kinds here would mean every new book
   type that registers a new action kind forces a `$version` bump of this doc in every existing book — which
   is precisely the extensibility the registry exists to provide. The design's whole claim ("a NEW book type
   registers NEW action kinds without touching the dispatcher") is false if the definition type enumerates
   them. The validation of a kind therefore belongs at the match/decision point, never at authoring.
2. `on.event` IS closed, because those four are ENGINE concepts, not book-type concepts. The trigger engine
   itself implements them; a book type cannot add a fifth without dispatcher work. So the closed-vs-open
   split follows who owns the concept, not a general preference for one or the other.
3. `gate` DECLARES an intent; it never GRANTS one. `auto` is a request to skip the human, honoured only when
   the request layer's own rules already permit it. The FLOOR is `physical.policy`'s non-delegable wall, and
   an `action` record is untrusted authoring input — so a `gate` value must be re-checked against that wall
   at decision time, not trusted because it validated here. (This is the x:enum lesson generalized: a closed
   vocabulary in a schema is documentation, not enforcement — `x:enum` is not enforced by the validator at
   all, so any security-bearing vocabulary needs a real check where the decision is made.)
4. A RUN IS NEVER DETERMINISTIC ON ITS TRIGGER. `action_run.uuid` is random (uuid4), unlike the `action`
   definition's deterministic uuid5. Keying a run on `(action_id, root_kuri)` would make a RE-RUN of the same
   commit SUPERSEDE the earlier attempt, silently destroying exactly the history a CI system exists to keep
   ("it failed, I re-ran it, it passed" must be two records). The definition is the opposite case: re-filing
   action `id` X *is* an edit of that workflow, so it supersedes, and the version trail is its history.
5. LOGS ARE A REFERENCE, NEVER INLINE. `log_ref` points at a leaf or media; a run record stays small enough
   to list and project. Inlining a build log would put unbounded bytes in every listing of the runs folder.
6. RUNS ARE APPEND-ONLY AND DATE-SHARDED (`run_shard_path`), per the ≤~1000-entries-per-folder house rule.
   The shard is day-granular, which is the honest bound: a book taking >1000 runs in ONE day outgrows it, and
   `run_shard_path` is the single function to deepen (an hour segment) if that ever happens. It is stated
   rather than assumed because a folder silently past the bound is the failure this rule exists to prevent.

BOOK-LOCAL, NO YIP — same reasoning as `book_reference`: these shapes are moving (the registry's step
vocabulary is literally designed to grow), and a global type wants settled semantics first.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional
from uuid import UUID, uuid4, uuid5

ACTION_YTYPE = "/ytypes/action/"
ACTION_RUN_YTYPE = "/ytypes/action_run/"

_ACTION_NAMESPACE = UUID("9c4e2b71-38af-4d16-b0e5-2a7d94f1c6b8")

# The in-book convention. A dot-prefixed ROOT folder, mirroring `/.ytypes/` (`content.book_local_types`) —
# control/config lives under a dotted root, domain content does not (`/project/`, `/skills/`). This is the
# `.github/workflows` analog: the automation for a book travels IN the book, one source of truth.
ACTIONS_ROOT = "/.actions/"
ACTION_DEFS_PREFIX = "/.actions/defs/"
ACTION_RUNS_PREFIX = "/.actions/runs/"

# (2) Engine-level events — closed, because the trigger engine implements each one.
EVENT_PUSH = "push"                    # a trusted-publisher root_kuri change on a watched branch
EVENT_PULL_REQUEST = "pull_request"    # a `pull_request` filing landed in the request book
EVENT_SCHEDULE = "schedule"            # cron
EVENT_MANUAL = "manual"                # a human/API trigger
EVENTS = (EVENT_PUSH, EVENT_PULL_REQUEST, EVENT_SCHEDULE, EVENT_MANUAL)

# (3) Gate intents — closed, and NOT self-enforcing. See rule 3.
GATE_AUTO = "auto"
GATE_HUMAN = "human"
GATE_POLICY_REF = "policy_ref"
GATES = (GATE_AUTO, GATE_HUMAN, GATE_POLICY_REF)

# Run + step lifecycle. `queued -> running -> done|failed`; a step may also be `skipped`.
RUN_QUEUED, RUN_RUNNING, RUN_DONE, RUN_FAILED = "queued", "running", "done", "failed"
RUN_STATUSES = (RUN_QUEUED, RUN_RUNNING, RUN_DONE, RUN_FAILED)
STEP_STATUSES = (RUN_QUEUED, RUN_RUNNING, RUN_DONE, RUN_FAILED, "skipped")
TERMINAL_RUN_STATUSES = (RUN_DONE, RUN_FAILED)


ACTION_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "action",
    "label": "Action",
    "description": (
        "An automation definition living in the book it automates: on <event>, run <steps>, under <gate>. "
        "The book-native analog of a workflow file. `steps[].kind` is resolved through the book-type action "
        "registry at dispatch, so it is deliberately NOT enumerated here — enumerating it would force a "
        "version bump in every existing book each time a book type registers a new action kind. `gate` "
        "declares an intent and never grants one: the floor is the request layer's non-delegable wall, "
        "re-checked at decision time. Book-local while the step vocabulary is still growing by design."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "id": {"type": "string",
                   "description": "Stable identifier within this book. Re-filing the same id EDITS that "
                                  "action (the record supersedes; the version trail is its history)."},
            "action_name": {"type": "string",
                            "description": "Human label for the action, e.g. 'build and deploy on push'. "
                                           "Named `action_name` rather than `name` because `name` is a "
                                           "base-yObj field and would collide."},
            "on": {"type": "object",
                   "description": "The trigger: {event, filters}. `event` is one of the engine's four "
                                  "(push/pull_request/schedule/manual); `filters` narrows it (a branch/ref, "
                                  "a path glob, a cron expression for schedule) and is engine-interpreted.",
                   "properties": {
                       "event": {"type": "string", "x:enum": list(EVENTS),
                                 "description": "Which engine event fires this action."},
                       "filters": {"type": "object",
                                   "description": "Event-specific narrowing, e.g. {ref: 'heads/main'} or "
                                                  "{cron: '0 3 * * *'}. Interpreted by the trigger engine."},
                   },
                   "required": ["event"]},
            "steps": {"type": "array",
                      "description": "Ordered steps. Each is {kind, with}: `kind` is looked up in the "
                                     "book-type registry (NOT enumerated in this schema — see the type "
                                     "description), `with` carries that runner's parameters.",
                      "items": {"type": "object",
                                "properties": {
                                    "kind": {"type": "string",
                                             "description": "Registry key for the runner, e.g. 'build', "
                                                            "'test', 'deploy', 'publish', 'fixity'. "
                                                            "Validated against the registry at dispatch."},
                                    "with": {"type": "object",
                                             "description": "Parameters passed to that runner."},
                                },
                                "required": ["kind"]}},
            "gate": {"type": "string", "x:enum": list(GATES),
                     "description": "Intent only, never a grant: 'auto' asks to skip the human and is "
                                    "honoured ONLY where the request layer already permits it; 'human' "
                                    "always files for approval; 'policy_ref' defers to the named operator "
                                    "rule. The non-delegable wall is the floor and is re-checked at "
                                    "decision time — this field cannot open a door the request layer shuts."},
            "policy_ref": {"type": "string",
                           "description": "The operator `decision_policy` rule this action defers to when "
                                          "gate == 'policy_ref'. Ignored otherwise."},
            "env_ref": {"type": "string",
                        "description": "Which environment/config record the steps run against (the "
                                       "config-in-inventory reference, e.g. an app env name)."},
            "enabled": {"type": "boolean",
                        "description": "A disabled action is kept but never fires — the reversible off "
                                       "switch, so disabling does not mean deleting the run history's "
                                       "definition."},
        },
        "required": ["id", "action_name", "on", "steps", "gate"],
    },
}


ACTION_RUN_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "action_run",
    "label": "Action Run",
    "description": (
        "One execution of an `action` — the CI-run record. Append-only and date-sharded; its uuid is RANDOM, "
        "not derived from the trigger, so re-running the same commit is a SECOND run rather than a supersede "
        "of the first (a run history whose re-runs overwrite their failures is not a history). Step logs are "
        "carried as references, never inline, so a run stays small enough to list and project."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "run_id": {"type": "string",
                       "description": "This run's identifier, unique per run (never reused by a re-run)."},
            "action_id": {"type": "string",
                          "description": "The `action.id` this run executes."},
            "trigger": {"type": "object",
                        "description": "What fired it: {event, by, root_kuri|pr_ref}. `by` is the actor "
                                       "(the publisher address for push, the operator for manual) and is "
                                       "what the trusted-publisher gate is decided against.",
                        "properties": {
                            "event": {"type": "string", "x:enum": list(EVENTS),
                                      "description": "The event that fired this run."},
                            "by": {"type": "string",
                                   "description": "The triggering actor (ss58 for a push/manual)."},
                            "root_kuri": {"type": "string",
                                          "description": "For push: the root this run builds."},
                            "pr_ref": {"type": "string",
                                       "description": "For pull_request: the PR reference."},
                        },
                        "required": ["event"]},
            "status": {"type": "string", "x:enum": list(RUN_STATUSES),
                       "description": "queued -> running -> done|failed."},
            "steps": {"type": "array",
                      "description": "Per-step outcome, in the definition's order.",
                      "items": {"type": "object",
                                "properties": {
                                    "kind": {"type": "string", "description": "The step's registry kind."},
                                    "status": {"type": "string", "x:enum": list(STEP_STATUSES),
                                               "description": "This step's lifecycle state."},
                                    "log_ref": {"type": "string",
                                                "description": "Path or media reference to the step's log "
                                                               "leaf — a REFERENCE, never the log bytes."},
                                    "outcome": {"type": "string",
                                                "description": "Short machine-readable result, e.g. the "
                                                               "rebuilder's decision reason."},
                                },
                                "required": ["kind", "status"]}},
            "started_at": {"type": "string", "description": "ISO-8601 UTC when the run began."},
            "finished_at": {"type": "string",
                            "description": "ISO-8601 UTC when it reached a terminal status; absent while "
                                           "queued or running."},
        },
        "required": ["run_id", "action_id", "trigger", "status"],
    },
}


class ActionError(ValueError):
    """An `action` or `action_run` could not be BUILT — a caller/authoring error, raised loudly. Distinct
    from a run that FAILS, which is a recorded outcome (`status='failed'`), not an exception: a build error
    means the record is malformed, a failed run means a well-formed record describing a real failure."""


# ---- paths + sharding ---------------------------------------------------------------------------------

# An id becomes a PATH SEGMENT in the book's tree, so it is allowlisted rather than merely slash-checked.
# `.` and `..` match this pattern and are rejected separately below: LBFS stores them as LITERAL segments
# (it does not resolve them), so they cannot escape `/.actions/` — but a segment named `..` is normalized
# away by any HTTP client, which would make the record unaddressable through the media gateway.
_LEAF_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")


def _leaf(value: str, *, what: str) -> str:
    """Validate an id that is about to become a path segment. Rejects the empty string, path separators,
    control characters and whitespace, anything over 64 chars, and the two relative-path names.

    THE FORWARD HAZARD this closes: `run_id` is injectable, and it becomes BOTH the yObj `uuid` and the path
    leaf. Once PR 5 exposes a manual trigger, an untrusted caller who could supply an arbitrary `run_id`
    would be able to SUPERSEDE an existing run — defeating rule 4's append-only guarantee. The uuid4 default
    is the right shape; the injection point is what needs a wall, so the wall lives here where every path is
    derived rather than at each call site."""
    text = str(value or "")
    if not _LEAF_RE.match(text) or text in (".", ".."):
        raise ActionError(f"{what} must match [A-Za-z0-9._-]{{1,64}} and not be '.' or '..', "
                          f"got {value!r}")
    return text


def action_def_path(action_id: str) -> str:
    """Where action `action_id`'s definition lives. One record per id, so re-filing supersedes (rule 4)."""
    return f"{ACTION_DEFS_PREFIX}{_leaf(action_id, what='action id')}.yobj"


def run_shard_path(run_id: str, *, started_at: str) -> str:
    """Where run `run_id` lives: `/.actions/runs/<YYYY>/<MM>/<DD>/<run_id>.yobj`.

    THE SINGLE PLACE the run taxonomy is decided (rule 6). Day-granular, which bounds a folder at one day's
    runs — honest rather than unlimited, and the one function to deepen (add an hour segment) if a book ever
    takes >~1000 runs in a day. The date is taken from the RECORD's string rather than from the clock, so the
    path is a function of the record and a re-derivation lands on the same place.

    THE DATE IS VALIDATED TWICE, because either check alone lets a mis-shard through: the regex fixes the
    SHAPE (`strptime` is lenient about zero-padding, so it happily accepts `2026-8-6` and would shard into
    `.../2026/8/6T0/`), and `strptime` then rejects a well-shaped IMPOSSIBLE date (`2026-13-45`, `0000-00-00`)
    that the regex is content with. A shape-only check is what this function had first, and it silently
    mis-sharded exactly as the test name warned against."""
    leaf = _leaf(run_id, what="run id")
    date = str(started_at or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise ActionError(f"started_at must start with an ISO-8601 date (YYYY-MM-DD), got {started_at!r}")
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError as exc:
        raise ActionError(f"started_at is not a real date: {started_at!r} ({exc})") from exc
    year, month, day = date.split("-")
    return f"{ACTION_RUNS_PREFIX}{year}/{month}/{day}/{leaf}.yobj"


# ---- build (loud on caller error) ---------------------------------------------------------------------

def build_action(*, action_id: str, action_name: str, event: str, steps: list,
                 gate: str = GATE_HUMAN, filters: Optional[dict] = None,
                 policy_ref: Optional[str] = None, env_ref: Optional[str] = None,
                 enabled: bool = True, description: Optional[str] = None) -> dict:
    """A schema-valid `action` yObj.

    `gate` DEFAULTS TO `human` — the safe default, because an action authored without thinking about its gate
    must not be the one that ships without asking. `uuid` is deterministic on `action_id`, so re-filing the
    same id edits that action rather than creating a second one (rule 4's definition half).

    Step `kind`s are NOT validated here (rule 1): this layer cannot know a book type's registry, and
    pretending to check would give a false assurance at the wrong place. Dispatch validates them."""
    _leaf(action_id, what="action id")   # validated at BUILD, not only when a path is derived, so an
    #                                      unusable id cannot sit in a record until someone tries to file it
    if event not in EVENTS:
        raise ActionError(f"on.event={event!r} not in {EVENTS}")
    if gate not in GATES:
        raise ActionError(f"gate={gate!r} not in {GATES}")
    if gate == GATE_POLICY_REF and not policy_ref:
        raise ActionError("gate='policy_ref' names an operator rule — policy_ref is required")
    if not action_name:
        raise ActionError("an action is rendered in a list — action_name is required")
    if not isinstance(steps, (list, tuple)) or not steps:
        raise ActionError("an action with no steps does nothing — steps must be a non-empty list")
    norm_steps = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ActionError(f"steps[{i}] must be an object, got {type(step).__name__}")
        kind = step.get("kind")
        if not kind or not isinstance(kind, str):
            raise ActionError(f"steps[{i}] needs a non-empty string `kind`")
        norm = {"kind": kind}
        if step.get("with") is not None:
            if not isinstance(step["with"], dict):
                raise ActionError(f"steps[{i}].with must be an object")
            norm["with"] = step["with"]
        norm_steps.append(norm)
    on: dict = {"event": event}
    if filters:
        if not isinstance(filters, dict):
            raise ActionError("on.filters must be an object")
        on["filters"] = filters
    if event == EVENT_SCHEDULE and not (filters or {}).get("cron"):
        raise ActionError("on.event='schedule' needs a cron expression in on.filters.cron")
    yobj = {
        "ytype": ACTION_YTYPE, "ytype_label": "Action",
        "name": f"action:{action_id}",
        "label": action_name,
        "description": description or f"{action_name} (on {event})",
        "uuid": str(uuid5(_ACTION_NAMESPACE, f"action:{action_id}")),
        "graph": [],
        "id": action_id, "action_name": action_name, "on": on, "steps": norm_steps,
        "gate": gate, "enabled": bool(enabled),
    }
    if policy_ref:
        yobj["policy_ref"] = policy_ref
    if env_ref:
        yobj["env_ref"] = env_ref
    return yobj


def build_action_run(*, action_id: str, event: str, started_at: str, by: Optional[str] = None,
                     root_kuri: Optional[str] = None, pr_ref: Optional[str] = None,
                     steps: Optional[list] = None, status: str = RUN_QUEUED,
                     run_id: Optional[str] = None) -> dict:
    """A schema-valid `action_run` yObj, born `queued` with every step `queued`.

    `run_id` defaults to a RANDOM uuid4 (rule 4) — a re-run of the same trigger must be a NEW record, so the
    id cannot be derived from `(action_id, root_kuri)`. It is injectable so a caller (and a test) can supply
    a known id without reaching for the clock or the RNG."""
    if event not in EVENTS:
        raise ActionError(f"trigger.event={event!r} not in {EVENTS}")
    if status not in RUN_STATUSES:
        raise ActionError(f"status={status!r} not in {RUN_STATUSES}")
    if not action_id:
        raise ActionError("a run executes an action — action_id is required")
    if not started_at:
        raise ActionError("a run is date-sharded — started_at is required")
    # Validated at BUILD as well as at file time, for the same reason `action_id` is: an unusable id must not
    # sit inside a valid-looking record until someone tries to file it. The uuid4 default always passes; this
    # guards the INJECTED path, which is the one PR 5's manual trigger will expose to a caller.
    rid = _leaf(run_id, what="run id") if run_id else str(uuid4())
    trigger: dict = {"event": event}
    if by:
        trigger["by"] = by
    if root_kuri:
        trigger["root_kuri"] = root_kuri
    if pr_ref:
        trigger["pr_ref"] = pr_ref
    # Guarded to the SAME standard as `build_action`'s steps (an earlier draft was asymmetric here, so
    # `steps=[{}]` leaked a raw KeyError and `steps=["build"]` a TypeError — a caller error must arrive as
    # `ActionError` from both builders, or the module's error contract is only half true).
    run_steps = []
    for i, step in enumerate(steps or []):
        if not isinstance(step, dict):
            raise ActionError(f"steps[{i}] must be an object, got {type(step).__name__}")
        kind = step.get("kind")
        if not kind or not isinstance(kind, str):
            raise ActionError(f"steps[{i}] needs a non-empty string `kind`")
        run_steps.append({"kind": kind, "status": RUN_QUEUED})
    return {
        "ytype": ACTION_RUN_YTYPE, "ytype_label": "Action Run",
        "name": f"run:{rid}",
        "label": f"{action_id} @ {started_at}",
        "description": f"run of {action_id} triggered by {event}",
        "uuid": rid,
        "graph": [],
        "run_id": rid, "action_id": action_id, "trigger": trigger, "status": status,
        "steps": run_steps, "started_at": started_at,
    }


# ---- register + file ----------------------------------------------------------------------------------

def ensure_action_types(databook: Any, *, signer: Any) -> tuple:
    """Register-or-UPGRADE both type docs (`Databook.define_type`, version-aware).

    ON THE WRITE PATH deliberately (the F1 lesson, #422): a `$version` bump applied only at book founding is
    INERT, because the book needing the upgrade already exists. Both filers below call this first, so a
    future additive bump reaches an older ledger before a record depending on it is strict-validated against
    the book's own stored copy."""
    return (databook.define_type(ACTION_LOCAL_TYPE, signer=signer),
            databook.define_type(ACTION_RUN_LOCAL_TYPE, signer=signer))


def file_action(databook: Any, *, action_id: str, action_name: str, event: str, steps: list,
                signer: Any, gate: str = GATE_HUMAN, filters: Optional[dict] = None,
                policy_ref: Optional[str] = None, env_ref: Optional[str] = None,
                enabled: bool = True, anchor: bool = False,
                committed_at: Optional[str] = None) -> tuple:
    """File an `action` definition. Returns `(kuri, normalized_path)`.

    Filed SEALED (the default), because an action definition names deploy targets, env refs and the operator
    rule it defers to — the automation surface of a book is not public information even when the book's
    content is."""
    action = build_action(action_id=action_id, action_name=action_name, event=event, steps=steps,
                          gate=gate, filters=filters, policy_ref=policy_ref, env_ref=env_ref,
                          enabled=enabled)
    ensure_action_types(databook, signer=signer)
    return databook.file_record(action, action_def_path(action_id), signer=signer,
                                anchor=anchor, committed_at=committed_at)


def file_action_run(databook: Any, run: dict, *, signer: Any, anchor: bool = False,
                    committed_at: Optional[str] = None) -> tuple:
    """File an `action_run` at its date shard. Returns `(kuri, normalized_path)`.

    Takes a BUILT run rather than its parts, because a run is filed repeatedly across its lifecycle
    (queued → running → done) and every write must land on the SAME path — deriving the path from the
    record's own `started_at` (via `run_shard_path`) is what guarantees that, whereas re-deriving it from
    the parts at each call would let a later write drift to a different day's folder."""
    run_id, started_at = run.get("run_id"), run.get("started_at")
    if not run_id or not started_at:
        raise ActionError("a run needs run_id + started_at to be filed (use build_action_run)")
    ensure_action_types(databook, signer=signer)
    return databook.file_record(run, run_shard_path(run_id, started_at=started_at), signer=signer,
                                anchor=anchor, committed_at=committed_at)


# ---- the run LIFECYCLE (PR 4) -------------------------------------------------------------------------

ACTION_LOGS_PREFIX = "/.actions/logs/"

# What a step's recorded `outcome`/detail may carry. A run record is readable by anyone who can read the
# book, so it is NOT the place for a failure's free text.
REDACTED = "[redacted]"

# Keys whose values are CAPTURED free text rather than authored tags. A seam commonly returns its stderr or
# a traceback, and those carry the same paths/hostnames/credentials the exception message does — narrowing
# the guard to `message` alone (the first version) closed the channel PR 3 created and left the one a real
# runner is most likely to use wide open.
FREE_TEXT_KEYS = ("message", "stderr", "stdout", "output", "traceback", "detail_text", "log")


def run_log_path(run_id: str, *, started_at: str, index: int, kind: str) -> str:
    """Where one step's log leaf lives — under the RUN's date shard, so a run's logs sit beside the run and
    age out with it: `/.actions/logs/<YYYY>/<MM>/<DD>/<run_id>/<index>-<kind>.log`.

    Keyed by step INDEX as well as kind, because an action may legally carry two steps of the same kind
    (the same reason `StepGate` carries an index) and keying on kind alone would make the second step's log
    overwrite the first's."""
    leaf = _leaf(run_id, what="run id")
    _leaf(str(kind), what="step kind")
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        raise ActionError(f"step index must be a non-negative int, got {index!r}")
    date = str(started_at or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise ActionError(f"started_at must start with an ISO-8601 date (YYYY-MM-DD), got {started_at!r}")
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError as exc:
        raise ActionError(f"started_at is not a real date: {started_at!r} ({exc})") from exc
    year, month, day = date.split("-")
    return f"{ACTION_LOGS_PREFIX}{year}/{month}/{day}/{leaf}/{index}-{kind}.log"


def redact_detail(detail: Optional[dict]) -> dict:
    """A step's detail, safe to put in a RECORD.

    THE RULE THE DESIGN STATES: "a run's failure detail is not an oracle to an untrusted caller". A run
    record is readable by anyone who can read the book, and captured text routinely carries absolute paths,
    hostnames, command lines and occasionally a credential in a URL.

    WHAT IS REMOVED: every `FREE_TEXT_KEYS` value, at ANY depth. The first version stripped only a
    TOP-LEVEL `message`, which closed the channel PR 3 created (`run_step`'s captured `str(exc)`) and left
    open the one a real runner is most likely to use — a seam returning `{"ok": False, "stderr": "..."}`
    reached the record verbatim, and `_as_detail` puts a seam's return dict straight through.

    WHAT IS KEPT: the stable `error` TYPE NAME and every other authored key — those are tags a console keys
    on, and stripping them would make the record useless for the ordinary success case.

    THE VALUE IS REPLACED BY A BARE MARKER, not by a promise. It used to say "see log_ref", which is a
    pointer that the default path (`log_writer=None`) never writes — a record asserting a log that does not
    exist. The step's own `log_ref` is the pointer when there IS one.

    THIS IS NOT A COMPLETE GUARANTEE, and the docstring says so rather than implying one: an authored runner
    can still put text in a key this does not know about, or in `outcome`. What it does guarantee is that
    the CAPTURED channels — the ones this codebase creates without the runner's involvement — cannot leak."""
    if not isinstance(detail, dict):
        return {}

    def _clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: (REDACTED if k in FREE_TEXT_KEYS else _clean(v)) for k, v in value.items()}
        if isinstance(value, list):
            return [_clean(v) for v in value]
        return value

    return _clean(detail)


def start_run(run: dict, *, at: Optional[str] = None) -> dict:
    """`queued` -> `running`. Returns a NEW dict — a run is filed repeatedly across its life, and mutating
    the caller's copy would make the record and the caller's view drift silently."""
    return dict(run, status=RUN_RUNNING, **({"started_at": at} if at else {}))


def advance_step(run: dict, index: int, *, status: str, outcome: Optional[str] = None,
                 log_ref: Optional[str] = None, detail: Optional[dict] = None) -> dict:
    """Record one step's outcome on the run. Returns a NEW run dict.

    `detail` is passed through `redact_detail` HERE rather than trusted from the caller, so there is exactly
    one place a message can reach a record and it is the place that removes it."""
    if status not in STEP_STATUSES:
        raise ActionError(f"step status={status!r} not in {STEP_STATUSES}")
    steps = [dict(s) for s in (run.get("steps") or [])]
    if not 0 <= index < len(steps):
        raise ActionError(f"step index {index} out of range for a run with {len(steps)} steps")
    step = steps[index]
    step["status"] = status
    if outcome is not None:
        step["outcome"] = outcome
    if log_ref is not None:
        step["log_ref"] = log_ref
    safe = redact_detail(detail)
    if safe:
        step["detail"] = safe
    steps[index] = step
    return dict(run, steps=steps)


def finish_run(run: dict, *, finished_at: str) -> dict:
    """Close the run, DERIVING the terminal status from the steps rather than taking it from a caller.

    A run is `failed` iff any step failed; otherwise `done` — a run whose steps were all skipped (nothing to
    build, already up to date, waiting on a human) is a legitimate `done`, not a failure, and calling it one
    would make every healthy no-op look like a broken pipeline. Derived because a caller that passed the
    status could report `done` over a failed step, and the steps are the evidence."""
    if not finished_at:
        raise ActionError("a finished run needs finished_at")
    steps = run.get("steps") or []
    status = RUN_FAILED if any(s.get("status") == RUN_FAILED for s in steps) else RUN_DONE
    return dict(run, status=status, finished_at=finished_at)


def is_terminal(run: dict) -> bool:
    return (run or {}).get("status") in TERMINAL_RUN_STATUSES


def list_runs(databook: Any, *, action_id: Optional[str] = None, status: Optional[str] = None) -> list:
    """Every `action_run` in the book, newest-path last, optionally narrowed.

    Filters by ytype for the same reason `list_actions` does — the folder is a convention. Sorted by the
    path `list_records` returns, which is the date shard, so the ordering is chronological by construction
    rather than by parsing timestamps out of records."""
    records = databook.list_records(ACTION_RUNS_PREFIX.strip("/"))
    out = [r for r in records
           if isinstance(r, dict) and str(r.get("ytype", "")).strip("/") == ACTION_RUN_YTYPE.strip("/")]
    if action_id is not None:
        out = [r for r in out if r.get("action_id") == action_id]
    if status is not None:
        out = [r for r in out if r.get("status") == status]
    return out


def latest_run(databook: Any, action_id: str) -> Optional[dict]:
    """The most recent run of `action_id`, or None.

    ORDERED BY THE RECORD'S OWN `started_at`, NOT BY PATH. An earlier version claimed "a lexical path sort
    IS chronological order" — true ACROSS days (the shard is `YYYY/MM/DD`), and false WITHIN one, because
    the leaf is a uuid4. Two runs on the same day therefore sorted at random, and this returned the older
    one about half the time. Multiple runs per day is the ordinary CI case, and this is the query a status
    badge is built on, so "usually right" is the worst possible behaviour here.

    `run_id` is the tiebreak so the answer is deterministic when two runs share a timestamp."""
    runs = list_runs(databook, action_id=action_id)
    if not runs:
        return None
    return sorted(runs, key=lambda r: (str(r.get("started_at") or ""), str(r.get("run_id") or "")))[-1]


# ---- read ---------------------------------------------------------------------------------------------

def read_action(databook: Any, action_id: str) -> Optional[dict]:
    """The `action` record for `action_id`, or None when absent/unreadable. Tolerant on the read side: a
    caller listing a book's automation must not fail because one definition is unreadable.

    ⚠️ THIS COLLAPSES "unreadable" INTO "absent", AND A DISPATCHER WILL NEED THEM APART. The two states have
    opposite operational meanings: absent means there is no such automation, unreadable means automation
    exists and this reader cannot see it — and silently reading the second as the first is how an operator's
    deploy stops firing with nothing to show why. The sibling case in this codebase faced the same choice and
    went the other way (`book_reference`'s `Skipped`/`SKIP_UNREADABLE` marker). It is collapsed here because
    PR 1 has no dispatcher to inform and a two-state return would be an unused shape; PR 3 should give the
    dispatcher's own lookup a marker rather than reuse this. Recorded so that is a decision, not a discovery."""
    try:
        rec = databook.read_record(action_def_path(action_id))
    except Exception:      # noqa: BLE001 — deliberately total; an unreadable def is "absent" to a reader
        return None
    return rec if isinstance(rec, dict) else None


def list_actions(databook: Any) -> list:
    """Every `action` definition in the book, path-sorted. The enumerator a dispatcher needs to answer
    "which actions fire on this event" — PR 1 shipped only `read_action`, which can answer that question
    solely for an id the caller already knows.

    Returns `[]` for a book with no `/.actions/` folder (a brand-new or actionless book is not an error;
    `Databook.list_records` already collapses `NotInTree` to empty). Non-`action` records that somehow sit
    under the folder are filtered out by ytype rather than assumed away, because the folder is a convention
    and this must not hand a dispatcher something that is not an action."""
    # NO try/except. `Databook.list_records` ALREADY collapses the absent-folder case (`NotInTree -> []`),
    # so a bare `except` here could only ever catch a GENUINE fault — a decryption failure, corrupt json, the
    # wrong key — and turn it into "this book has no automation". The dispatcher would then report zero plans
    # AND zero skips and fire nothing, which is precisely the silent "my action did not run" failure the
    # dispatcher's own docstring calls the hardest bug in a CI system. A real fault must be loud.
    records = databook.list_records(ACTION_DEFS_PREFIX.strip("/"))
    return [r for r in records
            if isinstance(r, dict) and str(r.get("ytype", "")).strip("/") == ACTION_YTYPE.strip("/")]


def is_enabled(action: dict) -> bool:
    """Should this action fire? ABSENT `enabled` means True — an action authored before the field existed is
    live, so the field can only ever turn one OFF. Defaulting the other way would silently disable every
    action already filed.

    The absent-RECORD case is tested by TYPE, not by truthiness: `{}` is a present record with no `enabled`
    field (so: live, per the rule above), while `None` is no record at all (so: not live). A falsy check
    would collapse those two and make an empty record read as disabled — the opposite of the rule."""
    if not isinstance(action, dict):
        return False
    return bool(action.get("enabled", True))


def matches_event(action: dict, event: str) -> bool:
    """Does `action` fire on `event`? Enabled-aware, so the dispatcher (PR 3) cannot forget the off switch.

    FILTERS ARE NOT EVALUATED HERE — only the event name. Filter semantics (ref globs, path globs, cron) are
    the trigger engine's, and a half-implementation in the data layer would be the more dangerous kind of
    wrong: a caller could believe a filtered action had been narrowed when it had not."""
    if not is_enabled(action):
        return False
    return ((action or {}).get("on") or {}).get("event") == event
