"""`action` + `action_run` — the data layer of the actions/deployer build plan (PR 1).

Every expectation here is HARD-CODED. A test that read its expected value from the code under test could
never detect a change to that code (the "expected" would move in lockstep with the "actual"), so the two
vocabularies, the gate default, the shard shape and both type docs' property sets are written out as literals.

MUTATION LOG — every row below was RUN: the edit applied, the suite executed, the RED set recorded, then
reverted. The listed tests are the MEASURED failures, not a guess (three earlier guesses in this file were
wrong and are corrected here — M4 and M8 each catch one more test than expected, and M4 catches a different
set entirely).

  M1  both `gate: str = GATE_HUMAN` defaults -> `GATE_AUTO`
      RED (1): test_gate_defaults_to_human_not_auto
  M2  drop the `if gate == GATE_POLICY_REF and not policy_ref` guard
      RED (1): test_policy_ref_gate_without_a_rule_is_refused
  M3  `rid = run_id or str(uuid4())` -> `uuid5(_ACTION_NAMESPACE, f"run:{action_id}:{root_kuri}")`
      (i.e. make a run deterministic on its trigger — the rule-4 violation)
      RED (1): test_two_runs_of_the_same_trigger_are_distinct_records
  M4  `run_shard_path` returns a FLAT `f"{ACTION_RUNS_PREFIX}{run_id}.yobj"` (drop the date shard)
      RED (4): test_a_filed_run_lands_in_its_date_shard_and_round_trips,
               test_a_run_refiled_after_midnight_stays_in_its_original_folder,
               test_run_shard_path_is_day_granular, test_runs_on_different_days_land_in_different_folders
  M5  `is_enabled` default `True` -> `False`
      RED (1): test_an_action_without_the_enabled_field_is_live
      NOTE: this test ALREADY caught a real bug during authoring — `is_enabled` first read
      `bool((action or {}).get("enabled", True)) if action else False`, which sent an EMPTY dict (a present
      record with no `enabled` field) down the `else False` branch and reported it disabled, contradicting
      the documented rule. The fix tests by TYPE (`isinstance(action, dict)`) instead of truthiness.
  M6  `matches_event` drops its `is_enabled` check
      RED (1): test_a_disabled_action_matches_nothing
  M7  add `"x:enum": ["build", "test", "deploy"]` to `steps.items.properties.kind`
      RED (1): test_step_kind_is_not_enumerated_in_the_schema
      NOTE: the registry-extensibility wall (module rule 1). NOTHING else in the suite notices this
      addition, which is exactly why it needs its own test — an enum here would silently break every future
      book type that registers a new kind, and no behavioural test would ever fail.
  M8  `file_action` adds `public=True`
      RED (2): test_an_action_definition_is_filed_sealed, test_a_filed_action_round_trips
  M9  `file_action_run` derives the path from a fixed date instead of the RECORD's own `started_at`
      RED (2): test_a_filed_run_lands_in_its_date_shard_and_round_trips,
               test_a_run_refiled_after_midnight_stays_in_its_original_folder
  M10 remove the `not isinstance(steps, (list, tuple)) or not steps` guard
      RED (1): test_an_action_with_no_steps_is_refused
  M11 remove the `event == EVENT_SCHEDULE and not cron` guard
      RED (1): test_a_schedule_action_without_a_cron_is_refused

These run over a REAL `Databook` on a real content store, not a mock, so filing exercises the same
type-registration + sealing + `list`/`read_record` path production uses.
"""
import pytest
from content.actions import (
    ACTION_DEFS_PREFIX,
    ACTION_LOCAL_TYPE,
    ACTION_RUN_LOCAL_TYPE,
    ACTION_RUN_YTYPE,
    ACTION_RUNS_PREFIX,
    ACTION_YTYPE,
    ACTIONS_ROOT,
    EVENT_MANUAL,
    EVENT_PULL_REQUEST,
    EVENT_PUSH,
    EVENT_SCHEDULE,
    EVENTS,
    GATE_AUTO,
    GATE_HUMAN,
    GATE_POLICY_REF,
    GATES,
    RUN_DONE,
    RUN_FAILED,
    RUN_QUEUED,
    RUN_RUNNING,
    RUN_STATUSES,
    STEP_STATUSES,
    TERMINAL_RUN_STATUSES,
    ActionError,
    REDACTED,
    action_def_path,
    advance_step,
    finish_run,
    is_terminal,
    redact_detail,
    run_log_path,
    start_run,
    build_action,
    build_action_run,
    ensure_action_types,
    file_action,
    file_action_run,
    is_enabled,
    list_actions,
    matches_event,
    read_action,
    run_shard_path,
)
from content.archiver import Archiver
from content.crypto import generate_key
from content.databook import Databook
from content.store import ContentStore, LocalDirBackend
from test_databook import ChainedMnembook

COMMITTED = "2026-08-06T00:00:00Z"
STARTED = "2026-08-06T09:15:00Z"


@pytest.fixture()
def book(tmp_path):
    store = ContentStore(LocalDirBackend(str(tmp_path)))
    bk = Databook(Archiver(store, ChainedMnembook()), channel_id=7,
                  book_uuid="codebook-1", key=generate_key())
    bk.anchor(signer="s", committed_at=COMMITTED)
    return bk


def _steps():
    return [{"kind": "build"}, {"kind": "test", "with": {"suite": "unit"}}]


# ---- the vocabularies: closed sets, written out --------------------------------------------------------

def test_the_four_engine_events_are_exactly_these():
    """Engine-level, so closed (module rule 2). A fifth event is dispatcher work, not authoring."""
    assert EVENTS == ("push", "pull_request", "schedule", "manual")


def test_the_three_gates_are_exactly_these():
    assert GATES == ("auto", "human", "policy_ref")


def test_run_and_step_statuses_are_pinned():
    assert RUN_STATUSES == ("queued", "running", "done", "failed")
    assert STEP_STATUSES == ("queued", "running", "done", "failed", "skipped")
    assert TERMINAL_RUN_STATUSES == ("done", "failed")


def test_the_in_book_convention_is_a_dotted_root_like_ytypes():
    """Control/config lives under a dot-prefixed root (mirroring `/.ytypes/`); domain content does not."""
    assert ACTIONS_ROOT == "/.actions/"
    assert ACTION_DEFS_PREFIX == "/.actions/defs/"
    assert ACTION_RUNS_PREFIX == "/.actions/runs/"


# ---- rule 1: the registry wall — step kinds are NOT enumerated -----------------------------------------

def test_step_kind_is_not_enumerated_in_the_schema():
    """THE EXTENSIBILITY WALL (module rule 1). An `x:enum` of step kinds would force a `$version` bump of
    this doc in every existing book each time a book type registers a new action kind — which is the whole
    thing the registry exists to avoid. Kinds are validated against the registry at DISPATCH, not here."""
    kind = ACTION_LOCAL_TYPE["schema"]["properties"]["steps"]["items"]["properties"]["kind"]
    assert kind["type"] == "string"
    assert "x:enum" not in kind


def test_the_engine_owned_fields_ARE_enumerated():
    """The converse of the rule: what the ENGINE owns is closed, so the split is principled rather than a
    blanket preference. `on.event` and `gate` carry an `x:enum`; a step `kind` does not."""
    on_event = ACTION_LOCAL_TYPE["schema"]["properties"]["on"]["properties"]["event"]
    assert on_event["x:enum"] == ["push", "pull_request", "schedule", "manual"]
    assert ACTION_LOCAL_TYPE["schema"]["properties"]["gate"]["x:enum"] == ["auto", "human", "policy_ref"]


# ---- build: the gate default + the authoring guards ---------------------------------------------------

def test_gate_defaults_to_human_not_auto():
    """The safe default: an action authored without thinking about its gate must not be the one that ships
    without asking."""
    assert build_action(action_id="a", action_name="A", event=EVENT_PUSH, steps=_steps())["gate"] == "human"


def test_policy_ref_gate_without_a_rule_is_refused():
    with pytest.raises(ActionError, match="policy_ref is required"):
        build_action(action_id="a", action_name="A", event=EVENT_PUSH, steps=_steps(),
                     gate=GATE_POLICY_REF)


def test_policy_ref_gate_with_a_rule_carries_it():
    a = build_action(action_id="a", action_name="A", event=EVENT_PUSH, steps=_steps(),
                     gate=GATE_POLICY_REF, policy_ref="rule-7")
    assert (a["gate"], a["policy_ref"]) == ("policy_ref", "rule-7")


def test_an_action_with_no_steps_is_refused():
    for empty in ([], None, "build"):
        with pytest.raises(ActionError):
            build_action(action_id="a", action_name="A", event=EVENT_PUSH, steps=empty)


def test_a_schedule_action_without_a_cron_is_refused():
    with pytest.raises(ActionError, match="cron"):
        build_action(action_id="nightly", action_name="N", event=EVENT_SCHEDULE, steps=_steps())
    ok = build_action(action_id="nightly", action_name="N", event=EVENT_SCHEDULE, steps=_steps(),
                      filters={"cron": "0 3 * * *"})
    assert ok["on"] == {"event": "schedule", "filters": {"cron": "0 3 * * *"}}


def test_an_unknown_event_or_gate_is_refused():
    with pytest.raises(ActionError):
        build_action(action_id="a", action_name="A", event="on_tuesday", steps=_steps())
    with pytest.raises(ActionError):
        build_action(action_id="a", action_name="A", event=EVENT_PUSH, steps=_steps(), gate="maybe")


def test_a_malformed_step_is_refused_loudly():
    for bad in ([{"no_kind": 1}], ["build"], [{"kind": ""}], [{"kind": "build", "with": "x"}]):
        with pytest.raises(ActionError):
            build_action(action_id="a", action_name="A", event=EVENT_PUSH, steps=bad)


def test_steps_keep_their_order_and_drop_nothing():
    a = build_action(action_id="a", action_name="A", event=EVENT_PUSH,
                     steps=[{"kind": "build"}, {"kind": "test", "with": {"suite": "unit"}},
                            {"kind": "deploy", "with": {"env": "testnet"}}])
    assert [s["kind"] for s in a["steps"]] == ["build", "test", "deploy"]
    assert a["steps"][1]["with"] == {"suite": "unit"}
    assert "with" not in a["steps"][0]


def test_refiling_the_same_action_id_is_an_edit_not_a_second_action():
    """Definition uuid is deterministic on the id, so re-filing supersedes (module rule 4, definition half)."""
    first = build_action(action_id="ship", action_name="Ship", event=EVENT_PUSH, steps=_steps())
    edited = build_action(action_id="ship", action_name="Ship faster", event=EVENT_PUSH,
                          steps=[{"kind": "deploy"}])
    assert first["uuid"] == edited["uuid"]
    other = build_action(action_id="other", action_name="Other", event=EVENT_PUSH, steps=_steps())
    assert other["uuid"] != first["uuid"]


# ---- rule 4: a run is NEVER deterministic on its trigger ----------------------------------------------

def test_two_runs_of_the_same_trigger_are_distinct_records():
    """A re-run of the same commit must be a SECOND record. Deriving the run id from
    `(action_id, root_kuri)` would make the re-run SUPERSEDE the failure it was meant to retry — a run
    history whose re-runs overwrite their failures is not a history."""
    a = dict(action_id="ship", event=EVENT_PUSH, started_at=STARTED, root_kuri="ROOT-1")
    one, two = build_action_run(**a), build_action_run(**a)
    assert one["run_id"] != two["run_id"]
    assert one["uuid"] != two["uuid"]
    assert (run_shard_path(one["run_id"], started_at=STARTED)
            != run_shard_path(two["run_id"], started_at=STARTED))


def test_a_run_id_can_be_injected_so_a_caller_need_not_touch_the_rng():
    r = build_action_run(action_id="ship", event=EVENT_MANUAL, started_at=STARTED, run_id="run-42")
    assert r["run_id"] == "run-42" and r["uuid"] == "run-42"


def test_an_injected_run_id_is_validated_at_BUILD_symmetrically_with_action_id():
    """The injected `run_id` is the path PR 5's manual trigger will expose to a caller, and it becomes BOTH
    the yObj uuid and the path leaf — so it gets the same build-time wall as `action_id` rather than only the
    file-time one. The uuid4 default always passes."""
    for value in ("a/b", "..", ".", "x" * 65, " "):
        with pytest.raises(ActionError):
            build_action_run(action_id="ship", event=EVENT_MANUAL, started_at=STARTED, run_id=value)
    assert build_action_run(action_id="ship", event=EVENT_MANUAL, started_at=STARTED)["run_id"]


def test_a_run_is_born_queued_with_every_step_queued():
    r = build_action_run(action_id="ship", event=EVENT_PUSH, started_at=STARTED, steps=_steps())
    assert r["status"] == "queued"
    assert [s["status"] for s in r["steps"]] == ["queued", "queued"]
    assert [s["kind"] for s in r["steps"]] == ["build", "test"]
    assert "finished_at" not in r


def test_the_trigger_carries_only_the_parts_it_was_given():
    push = build_action_run(action_id="a", event=EVENT_PUSH, started_at=STARTED,
                            by="5Pub", root_kuri="ROOT-1")
    assert push["trigger"] == {"event": "push", "by": "5Pub", "root_kuri": "ROOT-1"}
    pr = build_action_run(action_id="a", event=EVENT_PULL_REQUEST, started_at=STARTED, pr_ref="pr/3")
    assert pr["trigger"] == {"event": "pull_request", "pr_ref": "pr/3"}


def test_a_run_needs_an_action_and_a_start():
    with pytest.raises(ActionError):
        build_action_run(action_id="", event=EVENT_PUSH, started_at=STARTED)
    with pytest.raises(ActionError):
        build_action_run(action_id="a", event=EVENT_PUSH, started_at="")
    with pytest.raises(ActionError):
        build_action_run(action_id="a", event="nope", started_at=STARTED)
    with pytest.raises(ActionError):
        build_action_run(action_id="a", event=EVENT_PUSH, started_at=STARTED, status="pending")


# ---- rule 6: the run taxonomy ------------------------------------------------------------------------

def test_run_shard_path_is_day_granular():
    assert run_shard_path("r1", started_at="2026-08-06T09:15:00Z") == "/.actions/runs/2026/08/06/r1.yobj"


def test_runs_on_different_days_land_in_different_folders():
    a = run_shard_path("r1", started_at="2026-08-06T23:59:59Z")
    b = run_shard_path("r2", started_at="2026-08-07T00:00:01Z")
    assert a.rsplit("/", 1)[0] != b.rsplit("/", 1)[0]
    assert a.startswith("/.actions/runs/2026/08/06/") and b.startswith("/.actions/runs/2026/08/07/")


def test_a_non_iso_started_at_is_refused_rather_than_silently_mis_sharded():
    """The name of this test is a PROMISE, and an earlier shape-only check broke it: `2026-8-6T09:15:00Z`
    sharded into `.../2026/8/6T0/` and `2026-..-..` into `.../2026/../../`. Both halves of the validation are
    load-bearing — the regex catches lenient zero-padding that `strptime` accepts, and `strptime` catches
    well-shaped impossible dates the regex accepts."""
    for bad in ("", "yesterday", "2026-08", "26-08-06", "2026/08/06",
                "2026-8-6T09:15:00Z",        # lenient padding — strptime alone would ACCEPT this
                "2026-8-6", "2026-08-/x", "2026-..-..", "2026-08-0",
                "2026-13-45", "0000-00-00", "2026-02-30", "abcd-ef-gh"):   # shape ok, date impossible
        with pytest.raises(ActionError):
            run_shard_path("r1", started_at=bad)


def test_a_leap_day_that_exists_is_accepted_and_one_that_does_not_is_refused():
    """The date check must be a real calendar check, not a range check."""
    assert run_shard_path("r", started_at="2028-02-29") == "/.actions/runs/2028/02/29/r.yobj"
    with pytest.raises(ActionError):
        run_shard_path("r", started_at="2027-02-29")


def test_an_id_that_would_become_a_bad_path_segment_is_refused():
    """An id becomes a path SEGMENT, so it is allowlisted rather than merely slash-checked. `.` and `..`
    match the allowlist and are refused separately: LBFS keeps them as LITERAL segments (so they cannot
    escape `/.actions/`), but any HTTP client normalizes them away, which would make the record
    unaddressable through the media gateway."""
    bad = ["a/b", "", ".", "..", " ", "\n", "\t", "a b", "a\0b", "x" * 65, "../evil", "a\\b", "é"]
    for value in bad:
        with pytest.raises(ActionError):
            action_def_path(value)
        with pytest.raises(ActionError):
            run_shard_path(value, started_at=STARTED)


def test_a_bad_action_id_is_refused_at_BUILD_not_only_when_a_path_is_derived():
    """Otherwise an unusable id sits inside a valid-looking record until someone tries to file it."""
    for value in ("", "..", "a/b", "x" * 65):
        with pytest.raises(ActionError):
            build_action(action_id=value, action_name="A", event=EVENT_PUSH, steps=_steps())


def test_a_long_but_legal_id_is_accepted():
    assert action_def_path("x" * 64).endswith(f"{'x' * 64}.yobj")
    assert action_def_path("build-and_deploy.v2") == "/.actions/defs/build-and_deploy.v2.yobj"


def test_a_malformed_run_step_is_refused_by_ActionError_like_the_action_builder():
    """Both builders must report a caller error the same way, or the module's error contract is half true."""
    for bad in ([{}], ["build"], [{"kind": None}], [{"kind": ""}]):
        with pytest.raises(ActionError):
            build_action_run(action_id="a", event=EVENT_PUSH, started_at=STARTED, steps=bad)


def test_action_def_path_is_one_record_per_id():
    assert action_def_path("ship") == "/.actions/defs/ship.yobj"


# ---- enabled + matching ------------------------------------------------------------------------------

def test_an_action_without_the_enabled_field_is_live():
    """Absent means True, so the field can only ever turn one OFF — defaulting the other way would silently
    disable every action already filed before the field existed."""
    assert is_enabled({"on": {"event": "push"}}) is True
    assert is_enabled({"enabled": False}) is False
    assert is_enabled({}) is True
    assert is_enabled(None) is False


def test_a_disabled_action_matches_nothing():
    a = build_action(action_id="a", action_name="A", event=EVENT_PUSH, steps=_steps(), enabled=False)
    assert matches_event(a, "push") is False


def test_matches_event_is_the_event_name_only():
    a = build_action(action_id="a", action_name="A", event=EVENT_PUSH, steps=_steps(),
                     filters={"ref": "heads/main"})
    assert matches_event(a, "push") is True
    assert matches_event(a, "pull_request") is False


def test_filters_are_NOT_evaluated_by_matches_event():
    """Filter semantics belong to the trigger engine. A half-implementation here would be the dangerous kind
    of wrong: a caller could believe a filtered action had been narrowed when it had not. So an action
    filtered to `heads/main` still matches the bare `push` event at THIS layer, deliberately."""
    a = build_action(action_id="a", action_name="A", event=EVENT_PUSH, steps=_steps(),
                     filters={"ref": "heads/release", "paths": ["src/**"]})
    assert matches_event(a, "push") is True


# ---- filing over a real book -------------------------------------------------------------------------

def test_filing_an_action_registers_both_types_on_the_write_path(book):
    """Register-or-upgrade happens on the WRITE path (the #422/F1 lesson): a `$version` bump applied only at
    book founding is inert for books that already exist."""
    file_action(book, action_id="ship", action_name="Ship", event=EVENT_PUSH, steps=_steps(), signer="s")
    book.anchor(signer="s", committed_at=COMMITTED)
    assert book.read_record("/.ytypes/action.ytype")["name"] == "action"
    assert book.read_record("/.ytypes/action_run.ytype")["name"] == "action_run"


def test_a_filed_action_round_trips(book):
    file_action(book, action_id="ship", action_name="Ship it", event=EVENT_PUSH, steps=_steps(),
                signer="s", gate=GATE_AUTO, env_ref="testnet", filters={"ref": "heads/main"})
    book.anchor(signer="s", committed_at=COMMITTED)
    got = read_action(book, "ship")
    assert got["id"] == "ship" and got["action_name"] == "Ship it"
    assert got["ytype"] == ACTION_YTYPE
    assert got["gate"] == "auto" and got["env_ref"] == "testnet"
    assert got["on"] == {"event": "push", "filters": {"ref": "heads/main"}}
    assert [s["kind"] for s in got["steps"]] == ["build", "test"]


def test_an_action_definition_is_filed_sealed(book):
    """An action names deploy targets, env refs and the operator rule it defers to — a book's automation
    surface is not public information even when its content is.

    ASSERTED UNCONDITIONALLY. An earlier draft wrapped this in `if raw is not None:`, which would have let
    the test pass while asserting NOTHING the day the store stopped exposing `.get` — the same
    guard-with-a-blind-spot shape the golden-type guard exists to close. Every needle below is also chosen to
    be genuinely present in the plaintext (the filters and the deploy target, not just the label), so the
    assertion cannot be trivially true."""
    kuri, path = file_action(book, action_id="ship", action_name="Ship", event=EVENT_PUSH,
                            steps=[{"kind": "deploy", "with": {"env": "mainnet-target"}}], signer="s",
                            env_ref="prod-env-ref", filters={"ref": "heads/main"})
    book.anchor(signer="s", committed_at=COMMITTED)
    raw = book.archiver.store.get(kuri)
    assert raw, "the filed blob must be readable for this test to mean anything"
    for needle in (b"heads/main", b"Ship", b"mainnet-target", b"prod-env-ref", b"deploy"):
        assert needle not in raw, f"{needle!r} leaked in plaintext — the definition was not sealed"


def test_reading_an_absent_action_is_none_not_an_error(book):
    assert read_action(book, "never-filed") is None


def test_a_filed_run_lands_in_its_date_shard_and_round_trips(book):
    run = build_action_run(action_id="ship", event=EVENT_PUSH, started_at=STARTED,
                           by="5Pub", root_kuri="ROOT-1", steps=_steps(), run_id="run-1")
    kuri, path = file_action_run(book, run, signer="s")
    book.anchor(signer="s", committed_at=COMMITTED)
    assert path.strip("/").startswith(".actions/runs/2026/08/06")
    got = book.read_record("/.actions/runs/2026/08/06/run-1.yobj")
    assert got["run_id"] == "run-1" and got["ytype"] == ACTION_RUN_YTYPE
    assert got["trigger"]["root_kuri"] == "ROOT-1"


def test_a_run_refiled_after_midnight_stays_in_its_original_folder(book):
    """The lifecycle writes the SAME run repeatedly (queued -> running -> done). The path comes from the
    RECORD's own `started_at`, so a run that starts at 23:59 and finishes at 00:01 does not leave a
    half-written twin in the next day's folder."""
    run = build_action_run(action_id="ship", event=EVENT_PUSH, started_at="2026-08-06T23:59:00Z",
                           steps=_steps(), run_id="run-late")
    _, first = file_action_run(book, run, signer="s")
    book.anchor(signer="s", committed_at=COMMITTED)
    finished = dict(run, status=RUN_DONE, finished_at="2026-08-07T00:01:00Z")
    _, second = file_action_run(book, finished, signer="s")
    book.anchor(signer="s", committed_at=COMMITTED)
    assert first == second
    assert "/2026/08/06/" in second
    assert book.read_record(second)["status"] == "done"


def test_filing_a_run_without_its_identity_is_refused(book):
    with pytest.raises(ActionError):
        file_action_run(book, {"action_id": "a", "started_at": STARTED}, signer="s")
    with pytest.raises(ActionError):
        file_action_run(book, {"run_id": "r", "action_id": "a"}, signer="s")


def test_ensure_action_types_is_idempotent(book):
    ensure_action_types(book, signer="s")
    ensure_action_types(book, signer="s")
    book.anchor(signer="s", committed_at=COMMITTED)
    assert book.read_record("/.ytypes/action.ytype")["$version"] == "1.0.0"


def test_a_run_records_a_failure_as_a_STATUS_not_an_exception(book):
    """A failed run is a well-formed record describing a real failure; `ActionError` means the record itself
    is malformed. Conflating the two would make a legitimate build failure look like a bug in the filer."""
    run = build_action_run(action_id="ship", event=EVENT_PUSH, started_at=STARTED, run_id="r-fail")
    failed = dict(run, status=RUN_FAILED, finished_at=STARTED,
                  steps=[{"kind": "build", "status": "failed", "log_ref": "/logs/r-fail/build",
                          "outcome": "untrusted_publisher"}])
    _, path = file_action_run(book, failed, signer="s")
    book.anchor(signer="s", committed_at=COMMITTED)
    got = book.read_record(path)
    assert got["status"] == "failed"
    assert got["steps"][0]["outcome"] == "untrusted_publisher"
    assert got["steps"][0]["log_ref"] == "/logs/r-fail/build"


# ---- rule 5: logs are references, never inline --------------------------------------------------------

def test_the_run_schema_carries_a_log_REFERENCE_and_no_inline_log_field():
    """A run must stay small enough to list and project; inlining build output would put unbounded bytes in
    every listing of the runs folder."""
    step = ACTION_RUN_LOCAL_TYPE["schema"]["properties"]["steps"]["items"]["properties"]
    assert "log_ref" in step
    assert not {"log", "logs", "output", "stdout"} & set(step)


# ---- the type docs: a property living in a docstring is not pinned ------------------------------------

def test_action_type_doc_shape_is_pinned():
    """Written out. A new property or rename without a deliberate edit here goes red — and
    `tests/test_book_local_type_golden.py` freezes the same set keyed by `$version`, so an ADDITION with the
    version frozen at 1.0.0 is the D1 defect and fails there too."""
    assert ACTION_LOCAL_TYPE["$version"] == "1.0.0"
    assert ACTION_LOCAL_TYPE["name"] == "action"
    assert sorted(ACTION_LOCAL_TYPE["schema"]["properties"]) == [
        "action_name", "enabled", "env_ref", "gate", "id", "on", "policy_ref", "steps"]
    assert sorted(ACTION_LOCAL_TYPE["schema"]["required"]) == [
        "action_name", "gate", "id", "on", "steps"]


def test_action_run_type_doc_shape_is_pinned():
    assert ACTION_RUN_LOCAL_TYPE["$version"] == "1.0.0"
    assert ACTION_RUN_LOCAL_TYPE["name"] == "action_run"
    assert sorted(ACTION_RUN_LOCAL_TYPE["schema"]["properties"]) == [
        "action_id", "finished_at", "run_id", "started_at", "status", "steps", "trigger"]
    assert sorted(ACTION_RUN_LOCAL_TYPE["schema"]["required"]) == [
        "action_id", "run_id", "status", "trigger"]


def test_action_name_is_not_called_name_because_name_is_a_base_field():
    """`name` is a base-yObj field carrying `action:<id>`; the human label had to be a distinct property or
    it would collide with it."""
    a = build_action(action_id="ship", action_name="Ship it", event=EVENT_PUSH, steps=_steps())
    assert a["name"] == "action:ship" and a["action_name"] == "Ship it"
    assert "name" not in ACTION_LOCAL_TYPE["schema"]["properties"]


# ---- the enumerator (PR 3 needs it; PR 1 shipped only read_action) ------------------------------------

def test_list_actions_returns_every_definition(book):
    for i in ("ship", "nightly", "check"):
        file_action(book, action_id=i, action_name=i.title(), event=EVENT_PUSH, steps=_steps(), signer="s")
    book.anchor(signer="s", committed_at=COMMITTED)
    assert sorted(a["id"] for a in list_actions(book)) == ["check", "nightly", "ship"]


def test_list_actions_on_a_book_with_no_actions_is_empty_not_an_error(book):
    """A brand-new or actionless book is not an error — `list_records` already collapses NotInTree."""
    assert list_actions(book) == []


def test_list_actions_filters_by_ytype_rather_than_trusting_the_folder(book):
    """The folder is a CONVENTION. A dispatcher must not be handed something that is not an action just
    because it sits in the right place."""
    file_action(book, action_id="ship", action_name="Ship", event=EVENT_PUSH, steps=_steps(), signer="s")
    # A realistic stray: a RUN record misfiled into the defs folder (both are `/.actions/` residents).
    stray = build_action_run(action_id="ship", event=EVENT_PUSH, started_at=STARTED, run_id="stray")
    book.file_record(stray, "/.actions/defs/stray.yobj", signer="s")
    book.anchor(signer="s", committed_at=COMMITTED)
    got = list_actions(book)
    assert [a["id"] for a in got] == ["ship"]


def test_list_actions_sees_a_disabled_action_because_filtering_is_the_callers_job(book):
    """Enumeration and matching are separate concerns: a console listing a book's automation must show the
    disabled ones, and `matches`/`is_enabled` is where firing is decided."""
    file_action(book, action_id="off", action_name="Off", event=EVENT_PUSH, steps=_steps(),
                signer="s", enabled=False)
    book.anchor(signer="s", committed_at=COMMITTED)
    assert [a["id"] for a in list_actions(book)] == ["off"]


def test_list_actions_lets_a_REAL_fault_propagate_instead_of_reporting_no_actions(book):
    """`list_records` already collapses the absent-folder case, so a bare `except` here could only ever catch
    a GENUINE fault — a decryption failure, corrupt json, the wrong key — and turn it into "this book has no
    automation". A dispatcher would then report zero plans AND zero skips and fire nothing: the silent
    "my action did not run" failure that is the hardest bug in a CI system. Found by a mutation that
    reddened nothing when the swallow was re-added."""
    class Broken:
        def list_records(self, folder, **kw):
            raise RuntimeError("decrypt failed")
    with pytest.raises(RuntimeError, match="decrypt failed"):
        list_actions(Broken())


# ---- the run LIFECYCLE (PR 4) — content's own API, tested in content's own suite ---------------------
# The integration (execute_plan driving these through a real dispatch) lives in the bootstrap suite. These
# are here so `cd services/content && pytest` catches a regression in content's OWN functions — a caller
# running only this package would otherwise exercise none of them.

def test_redaction_keeps_the_error_TYPE_and_drops_the_free_text():
    """The design's rule: a run's failure detail is not an oracle to an untrusted caller. The type name is a
    stable tag; the message routinely carries paths, hostnames and occasionally a credential."""
    safe = redact_detail({"error": "RuntimeError", "message": "/srv/x token=SECRET", "revision": "r7"})
    assert safe["error"] == "RuntimeError"
    assert safe["revision"] == "r7", "a runner's authored detail survives"
    assert "SECRET" not in str(safe) and safe["message"] == REDACTED


def test_redaction_tolerates_a_non_dict():
    assert redact_detail(None) == {} and redact_detail("x") == {} and redact_detail({}) == {}


def test_the_lifecycle_functions_return_new_dicts():
    """A run is filed repeatedly across its life; mutating the caller's copy would let the record and the
    caller's view drift apart silently."""
    run = build_action_run(action_id="a", event=EVENT_PUSH, started_at=STARTED,
                           steps=_steps(), run_id="r1")
    start_run(run)
    advance_step(run, 0, status="done")
    finish_run(run, finished_at=STARTED)
    assert run["status"] == "queued"
    assert [s["status"] for s in run["steps"]] == ["queued", "queued"]


def test_finish_run_derives_failed_from_the_steps():
    run = build_action_run(action_id="a", event=EVENT_PUSH, started_at=STARTED,
                           steps=_steps(), run_id="r1")
    run = advance_step(run, 0, status="done")
    run = advance_step(run, 1, status="failed")
    assert finish_run(run, finished_at=STARTED)["status"] == "failed"


def test_a_run_of_only_skipped_steps_is_done_not_failed():
    """Nothing to build / already up to date / waiting on a human is a healthy no-op."""
    run = build_action_run(action_id="a", event=EVENT_PUSH, started_at=STARTED,
                           steps=_steps(), run_id="r1")
    for i in (0, 1):
        run = advance_step(run, i, status="skipped")
    assert finish_run(run, finished_at=STARTED)["status"] == "done"


def test_advance_step_is_by_index_so_duplicate_kinds_stay_independent():
    run = build_action_run(action_id="a", event=EVENT_PUSH, started_at=STARTED,
                           steps=[{"kind": "deploy"}, {"kind": "deploy"}], run_id="r1")
    run = advance_step(run, 1, status="failed", outcome="untrusted_publisher")
    assert [s["status"] for s in run["steps"]] == ["queued", "failed"]
    assert run["steps"][1]["outcome"] == "untrusted_publisher"


def test_advance_step_refuses_a_bad_index_or_status():
    run = build_action_run(action_id="a", event=EVENT_PUSH, started_at=STARTED,
                           steps=_steps(), run_id="r1")
    for bad_index in (-1, 2, 99):
        with pytest.raises(ActionError):
            advance_step(run, bad_index, status="done")
    with pytest.raises(ActionError):
        advance_step(run, 0, status="nearly_done")


def test_a_log_leaf_path_is_keyed_by_run_date_index_and_kind():
    assert run_log_path("r1", started_at=STARTED, index=2, kind="deploy") == \
        "/.actions/logs/2026/08/06/r1/2-deploy.log"


def test_a_log_path_refuses_a_bad_index_run_id_or_date():
    for bad in (-1, "0", True):
        with pytest.raises(ActionError):
            run_log_path("r1", started_at=STARTED, index=bad, kind="build")
    for bad_id in ("..", "a/b", ""):
        with pytest.raises(ActionError):
            run_log_path(bad_id, started_at=STARTED, index=0, kind="build")
    with pytest.raises(ActionError):
        run_log_path("r1", started_at="2026-02-30", index=0, kind="build")


def test_is_terminal_is_the_run_vocabulary_not_a_guess():
    assert is_terminal({"status": "done"}) and is_terminal({"status": "failed"})
    assert not is_terminal({"status": "running"}) and not is_terminal({})
