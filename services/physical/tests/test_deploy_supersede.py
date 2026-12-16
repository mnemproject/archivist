"""AD7 (pure part): the supersede rule (physical.deploy_supersede). Inert: no request book, lock or deploy is touched."""
import copy
import itertools
import random

import pytest

from physical.deploy_supersede import (closed_preview, plan_supersede, plan_target, superseded_decision,
                                       superseded_response, target_key)

BOOK, SVC = "apps-book", "site"


def req(uuid, at, *, status="pending", kind="redeploy_service", target=SVC, book=BOOK, **extra):
    return {"uuid": uuid, "kind": kind, "target": target, "status": status, "created_at": at,
            "params": {"code_book": book, "target": target}, **extra}


def closes(plan):
    return {c["uuid"]: c["decision"] for c in plan["close"]}


def test_newer_root_supersedes_older_pending():
    plan = plan_target([req("a", "2026-12-13T10:00:00Z"), req("b", "2026-12-13T11:00:00Z"),
                        req("c", "2026-12-13T12:00:00Z")])
    assert plan["latest"] == plan["approvable"] == "c"
    assert closes(plan) == {"a": {"reason": "superseded", "superseded_by": "c"},
                            "b": {"reason": "superseded", "superseded_by": "c"}}     # all point at the LATEST
    assert [c["uuid"] for c in plan["close"]] == ["a", "b"]                            # oldest first


def test_supersede_is_closed_with_reason_not_rejected():
    d = superseded_decision("c")
    assert d == {"reason": "superseded", "superseded_by": "c"}
    out = closed_preview(req("a", "2026-12-13T10:00:00Z"), "c", at="2026-12-13T12:00:01Z")
    assert out["status"] == "closed" and out["status"] != "rejected"
    assert out["decision"] == d and "superseded" in out["response"] and "c" in superseded_response("c")


def test_a_single_pending_request_is_just_the_latest():
    plan = plan_target([req("a", "2026-12-13T10:00:00Z")])
    assert plan == {"latest": "a", "approvable": "a", "close": [], "queued_behind": [], "unordered": []}


def test_nothing_to_plan():
    assert plan_target([]) == {"latest": None, "approvable": None, "close": [], "queued_behind": [], "unordered": []}
    assert plan_supersede([]) == {}


def test_latest_is_by_created_at_not_by_list_order():
    a, b = req("a", "2026-12-13T10:00:00Z"), req("b", "2026-12-13T11:00:00Z")
    for order in ([a, b], [b, a]):
        assert plan_target(order)["latest"] == "b"


def test_equal_created_at_is_broken_by_uuid():
    plan = plan_target([req("aaa", "2026-12-13T10:00:00Z"), req("zzz", "2026-12-13T10:00:00Z"),
                        req("mmm", "2026-12-13T10:00:00Z")])
    assert plan["latest"] == "zzz" and set(closes(plan)) == {"aaa", "mmm"}


def test_created_at_compares_as_time_across_offsets_and_forms():
    # 11:00+02:00 is 09:00Z: OLDER than 10:00Z even though it sorts later as text
    plan = plan_target([req("early", "2026-12-13T11:00:00+02:00"), req("late", "2026-12-13T10:00:00Z")])
    assert plan["latest"] == "late"
    # a naive time is taken as UTC; a date alone is midnight
    assert plan_target([req("d", "2026-12-13"), req("t", "2026-12-13T00:00:01")])["latest"] == "t"
    # fractional seconds count
    assert plan_target([req("x", "2026-12-13T10:00:00.5Z"), req("y", "2026-12-13T10:00:00.25Z")])["latest"] == "x"


def test_only_pending_older_requests_are_closed():
    plan = plan_target([req("done", "2026-12-13T09:00:00Z", status="done"),
                        req("rej", "2026-12-13T09:10:00Z", status="rejected"),
                        req("cls", "2026-12-13T09:20:00Z", status="closed"),
                        req("fail", "2026-12-13T09:30:00Z", status="failed"),
                        req("ans", "2026-12-13T09:40:00Z", status="answered"),
                        req("old", "2026-12-13T10:00:00Z"), req("new", "2026-12-13T11:00:00Z")])
    assert set(closes(plan)) == {"old"} and plan["latest"] == "new"


def test_finished_requests_take_no_part_even_when_newer():
    plan = plan_target([req("old", "2026-12-13T10:00:00Z"), req("newer-done", "2026-12-13T11:00:00Z", status="done")])
    assert plan["latest"] == plan["approvable"] == "old" and plan["close"] == []


def test_in_flight_is_not_interrupted_newest_is_approvable():
    plan = plan_target([req("run", "2026-12-13T10:00:00Z", status="in_progress"), req("new", "2026-12-13T11:00:00Z")])
    assert plan["approvable"] == "new" and plan["queued_behind"] == ["run"] and plan["close"] == []


@pytest.mark.parametrize("status", ["in_progress", "routed"])
def test_a_protected_older_request_is_never_closed(status):
    plan = plan_target([req("prot", "2026-12-13T09:00:00Z", status=status), req("mid", "2026-12-13T10:00:00Z"),
                        req("new", "2026-12-13T11:00:00Z")])
    assert set(closes(plan)) == {"mid"} and plan["queued_behind"] == ["prot"]


SIGNED = {"decided_by": "5Fphone", "decision_proof": {"format": "arann-req-v1", "message": "m", "signature": "ab"}}


def test_a_request_carrying_a_signed_decision_is_never_closed():
    plan = plan_target([req("ok", "2026-12-13T09:00:00Z", **SIGNED), req("new", "2026-12-13T11:00:00Z")])
    assert plan["close"] == [] and plan["queued_behind"] == ["ok"] and plan["approvable"] == "new"


@pytest.mark.parametrize("extra", [{"decided_by": "5Fphone"}, {"decision_proof": {"format": "x"}},
                                   {"decided_by": "", "decision_proof": {"format": "x"}},
                                   {"decided_by": "5F", "decision_proof": {}},
                                   {"decision": {"approved": True}}, {"decision": {"status": "approved"}}])
def test_half_a_decision_or_the_old_guess_protects_nothing(extra):
    plan = plan_target([req("old", "2026-12-13T09:00:00Z", **extra), req("new", "2026-12-13T11:00:00Z")])
    assert set(closes(plan)) == {"old"}


def test_a_newer_protected_request_supersedes_older_pending_and_nothing_executes():
    plan = plan_target([req("old", "2026-12-13T09:00:00Z"), req("run", "2026-12-13T11:00:00Z", status="in_progress")])
    assert plan["latest"] == "run" and plan["approvable"] is None
    assert closes(plan) == {"old": {"reason": "superseded", "superseded_by": "run"}} and plan["queued_behind"] == []


def test_only_same_kind_is_coalesced():
    plan = plan_target([req("a", "2026-12-13T10:00:00Z"),
                        req("first", "2026-12-13T11:00:00Z", kind="deploy_service"),
                        req("rb", "2026-12-13T12:00:00Z", kind="rollback_service"),
                        req("stop", "2026-12-13T12:30:00Z", kind="stop_service")])
    assert plan["latest"] == "a" and plan["close"] == []


def test_rollback_never_superseded_by_a_deploy_and_never_supersedes_one():
    reqs = [req("rb", "2026-12-13T10:00:00Z", kind="rollback_service"), req("rd", "2026-12-13T11:00:00Z")]
    out = plan_supersede(reqs)
    assert list(out.values())[0]["close"] == [] and list(out.values())[0]["latest"] == "rd"
    assert all(c["uuid"] != "rb" for p in out.values() for c in p["close"])


def test_only_same_target_is_coalesced():
    reqs = [req("a1", "2026-12-13T10:00:00Z"), req("a2", "2026-12-13T11:00:00Z"),
            req("b1", "2026-12-13T12:00:00Z", target="other"),
            req("c1", "2026-12-13T12:30:00Z", book="other-book")]
    out = plan_supersede(reqs)
    assert set(out) == {(BOOK, SVC), (BOOK, "other"), ("other-book", SVC)}
    assert out[(BOOK, SVC)]["latest"] == "a2" and set(closes(out[(BOOK, SVC)])) == {"a1"}
    assert out[(BOOK, "other")]["close"] == [] and out[("other-book", SVC)]["close"] == []


def test_plan_target_refuses_a_mixed_list():
    with pytest.raises(ValueError, match="ONE target"):
        plan_target([req("a", "2026-12-13T10:00:00Z"), req("b", "2026-12-13T11:00:00Z", target="other")])
    with pytest.raises(ValueError, match="ONE target"):
        plan_target([req("a", "2026-12-13T10:00:00Z"), req("b", "2026-12-13T11:00:00Z", book="other-book")])


def test_target_key_is_codebook_and_service():
    assert target_key(req("a", "x")) == (BOOK, SVC)
    assert target_key({"uuid": "u", "target": "s"}) == (None, "s")
    assert target_key({"uuid": "u", "target": "s", "params": "junk"}) == (None, "s")


@pytest.mark.parametrize("bad", [None, "", "not a time", 20261213, "2026-13-45T00:00:00Z", ["2026-12-13"]])
def test_an_unreadable_created_at_is_unordered_never_closed_never_latest(bad):
    plan = plan_target([req("bad", bad), req("a", "2026-12-13T10:00:00Z"), req("b", "2026-12-13T11:00:00Z")])
    assert plan["unordered"] == ["bad"] and plan["latest"] == "b"
    assert "bad" not in closes(plan) and set(closes(plan)) == {"a"}


def test_missing_created_at_alone_executes_nothing():
    r = req("bad", None)
    del r["created_at"]
    plan = plan_target([r])
    assert plan["latest"] is None and plan["approvable"] is None and plan["unordered"] == ["bad"]


@pytest.mark.parametrize("bad", [{}, {"uuid": ""}, {"uuid": 5}, "x", None])
def test_every_request_needs_a_uuid(bad):
    with pytest.raises(ValueError, match="uuid"):
        plan_target([bad])
    with pytest.raises(ValueError, match="uuid"):
        plan_supersede([bad])


def test_the_same_request_listed_twice_is_one_request():
    a = req("a", "2026-12-13T10:00:00Z")
    plan = plan_target([a, dict(a), req("b", "2026-12-13T11:00:00Z")])
    assert [c["uuid"] for c in plan["close"]] == ["a"]


def test_inputs_are_not_modified():
    reqs = [req("a", "2026-12-13T10:00:00Z"), req("b", "2026-12-13T11:00:00Z", status="in_progress"),
            req("c", "2026-12-13T12:00:00Z")]
    before = copy.deepcopy(reqs)
    out = plan_supersede(reqs)
    for p in out.values():
        for c in p["close"]:
            c["decision"]["reason"] = "tampered"              # the plan's dicts are its own
    assert reqs == before
    assert plan_supersede(reqs) == plan_supersede(before)


def test_idempotent_apply_then_replan():
    reqs = [req("a", "2026-12-13T10:00:00Z"), req("b", "2026-12-13T11:00:00Z"), req("c", "2026-12-13T12:00:00Z"),
            req("run", "2026-12-13T09:00:00Z", status="in_progress")]
    first = plan_target(reqs)
    by = {r["uuid"]: r for r in reqs}
    applied = [closed_preview(by[c["uuid"]], c["decision"]["superseded_by"], at="2026-12-13T12:05:00Z") if c["uuid"] in by
               and c["uuid"] in closes(first) else r for r in reqs for c in [{"uuid": r["uuid"],
               "decision": closes(first).get(r["uuid"], {})}]]
    second = plan_target(applied)
    assert second["close"] == [] and second["latest"] == first["latest"] == "c"
    assert second["approvable"] == first["approvable"] and second["queued_behind"] == first["queued_behind"]
    assert plan_target(applied) == second                                      # and again


def test_idempotent_over_random_histories():
    rng = random.Random(7)
    statuses = ["pending", "pending", "pending", "in_progress", "routed", "done", "closed", "rejected", "failed"]
    for trial in range(200):
        n = rng.randint(0, 8)
        reqs = [req(f"u{trial}-{i}", f"2026-12-13T{rng.randint(0, 23):02d}:{rng.choice([0, 30]):02d}:00Z",
                    status=rng.choice(statuses), kind=rng.choice(["redeploy_service"] * 4 + ["deploy_service"]))
                for i in range(n)]
        plan = plan_target(reqs)
        by = {r["uuid"]: r for r in reqs}
        applied = [closed_preview(r, plan["latest"], at="2026-12-14T00:00:00Z") if r["uuid"] in closes(plan) else r
                   for r in reqs]
        again = plan_target(applied)
        assert again["close"] == [] and again["latest"] == plan["latest"] and again["approvable"] == plan["approvable"]
        # the invariants: a protected, non-pending or other-kind request is never in `close`; the latest is never closed
        for uuid in closes(plan):
            r = by[uuid]
            assert r["status"] == "pending" and r["kind"] == "redeploy_service" and uuid != plan["latest"]
        # order independence
        shuffled = reqs[:]
        rng.shuffle(shuffled)
        assert plan_target(shuffled)["latest"] == plan["latest"]
        assert {c["uuid"] for c in plan_target(shuffled)["close"]} == set(closes(plan))


def test_execute_is_never_a_closed_request():
    for perm in itertools.permutations([req("a", "2026-12-13T10:00:00Z"), req("b", "2026-12-13T11:00:00Z"),
                                        req("c", "2026-12-13T12:00:00Z", status="in_progress")]):
        plan = plan_target(list(perm))
        assert plan["approvable"] not in closes(plan)


def test_inert_it_imports_nothing_but_the_standard_library():
    import ast
    import physical.deploy_supersede as m
    mods = set()
    for node in ast.walk(ast.parse(open(m.__file__).read())):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module)
    assert mods <= {"__future__", "datetime", "typing"}, mods


def test_nothing_queues_behind_when_the_latest_is_itself_in_flight():
    plan = plan_target([req("run1", "2026-12-13T09:00:00Z", status="in_progress"),
                        req("run2", "2026-12-13T10:00:00Z", status="routed")])
    assert plan["latest"] == "run2" and plan["approvable"] is None
    assert plan["queued_behind"] == [] and plan["close"] == []


def test_nothing_here_runs_anything_the_latest_is_only_approvable():
    plan = plan_target([req("a", "2026-12-13T10:00:00Z")])
    assert "execute" not in plan and plan["approvable"] == "a"


def test_an_in_flight_rollback_or_first_deploy_on_the_same_target_is_not_listed_as_queued_behind():
    for kind in ("rollback_service", "deploy_service"):
        plan = plan_target([req("x", "2026-12-13T09:00:00Z", kind=kind, status="in_progress"),
                            req("b", "2026-12-13T10:00:00Z")])
        assert plan["approvable"] == "b" and plan["queued_behind"] == []       # the toolbox lock, not this function


def test_conflicting_duplicates_are_refused_not_first_wins():
    a = req("a", "2026-12-13T10:00:00Z")
    changed = {**a, "created_at": "2026-12-13T12:00:00Z"}
    with pytest.raises(ValueError, match="share the uuid"):
        plan_target([a, changed])
    with pytest.raises(ValueError, match="share the uuid"):
        plan_target([changed, a])
    with pytest.raises(ValueError, match="share the uuid"):
        plan_target([a, {**a, "status": "closed"}])
    with pytest.raises(ValueError, match="share the uuid"):
        plan_supersede([a, {**a, "target": "other"}])           # across targets too


@pytest.mark.parametrize("bad", [["x"], {"x": 1}, 5, ("a",)])
def test_an_unhashable_or_non_string_target_is_a_value_error(bad):
    with pytest.raises(ValueError, match="strings"):
        plan_supersede([req("a", "2026-12-13T10:00:00Z", target=bad)])
    with pytest.raises(ValueError, match="strings"):
        plan_supersede([req("a", "2026-12-13T10:00:00Z", book=bad)])


def test_routed_is_protected_on_purpose():
    plan = plan_target([req("r", "2026-12-13T09:00:00Z", status="routed"), req("n", "2026-12-13T10:00:00Z")])
    assert plan["close"] == [] and plan["queued_behind"] == ["r"]


def test_a_backwards_clock_closes_the_truly_newer_request_a_documented_departure():
    # `truly_newer` was filed second but carries an earlier timestamp: by clock it is the OLDER one. Ancestry (the toolbox's
    # authoritative check) is what catches this; this function orders by time, as documented.
    plan = plan_target([req("first", "2026-12-13T10:05:00Z"), req("truly_newer", "2026-12-13T10:00:00Z")])
    assert plan["latest"] == "first" and set(closes(plan)) == {"truly_newer"}


@pytest.mark.parametrize("status", ["rejected", "closed", "done", "failed", "answered"])
def test_a_finished_request_with_a_signed_decision_takes_no_part(status):
    # a signed REJECT (status rejected) and an approved-then-closed request both carry decided_by + decision_proof
    done = req("fin", "2026-12-13T12:00:00Z", status=status, **SIGNED)
    plan = plan_target([req("a", "2026-12-13T10:00:00Z"), done])
    assert plan["latest"] == plan["approvable"] == "a" and plan["close"] == [] and plan["queued_behind"] == []
    older = plan_target([done | {"created_at": "2026-12-13T09:00:00Z"}, req("c", "2026-12-13T11:00:00Z")])
    assert older["latest"] == "c" and older["queued_behind"] == [] and older["close"] == []


def test_a_pending_request_is_not_closed_by_one_the_person_rejected():
    plan = plan_target([req("A", "2026-12-13T10:00:00Z"), req("B", "2026-12-13T11:00:00Z", status="rejected", **SIGNED)])
    assert plan["approvable"] == "A" and plan["close"] == []


def test_a_signed_pending_request_is_protected_and_not_approvable():
    plan = plan_target([req("s", "2026-12-13T12:00:00Z", **SIGNED), req("a", "2026-12-13T10:00:00Z")])
    assert plan["latest"] == "s" and plan["approvable"] is None and set(closes(plan)) == {"a"}
