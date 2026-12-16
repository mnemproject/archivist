"""`ops/migrate-flat-records.py` — the planner that decides which pre-shard FLAT record leaves move.

The CLI's WRITE half goes through kilai over a live relay+gateway, which is out of this path by design
(its sibling `test_migrate_book_registrations.py` makes the same split). What IS testable, and is where
the decisions live, is `plan_migration`: what it selects, what it refuses, and whether a dry run's verdict
is the one a real run would reach.

The one property worth stating up front, because it is the difference from the book_registrations
migration: this one RETIRES the flat twin. That migration deliberately leaves its flat leaves in place —
content books supersede, they do not hard-delete. Here the entire point is to let the flat fallback go,
and a flat leaf left behind is one every reader must keep considering.
"""
import importlib.util
import os

from _invkit import ChainedMnembook, make_book

from physical.app_registry import build_project
from physical.inventory import _flat_path, _uuid_shard

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_CLI = os.path.join(_REPO, "ops", "migrate-flat-records.py")
_spec = importlib.util.spec_from_file_location("migrate_flat_records_cli", _CLI)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)

NOW = "2026-08-07T00:00:00Z"
U1 = "3c1cfc61-f987-5e9f-9f62-14c6929cd545"
U2 = "11111111-f987-5e9f-9f62-14c6929cd545"


def _inv(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.define_project_type(signer="cust", committed_at=NOW)
    return inv


def _flat(inv, uuid, project_id):
    """File a project at the OLD flat path — a pre-shard leaf, as a live book actually holds it."""
    rec = build_project(project_id, project_id, owner="5Owner")
    rec["uuid"] = uuid
    inv._file_record(rec, _flat_path("projects", uuid), rec["ytype"], signer="cust", committed_at=NOW)
    return rec


def _unvalidated(inv, rec, path):
    """File BYPASSING the schema gate — the only way to reproduce a record that predates a tightening,
    since `file_record` strict-validates and so cannot create one through the normal path."""
    import json
    inv._tree.file(path, json.dumps(rec, sort_keys=True).encode(), key=inv.key,
                   signer="cust", ytype=rec["ytype"])
    inv.anchor(signer="cust", committed_at=NOW)


def test_a_flat_leaf_is_planned_to_move_and_to_RETIRE_its_flat_path(tmp_path):
    inv = _inv(tmp_path)
    _flat(inv, U1, "mnembyte")

    actions, counts = mig.plan_migration(inv, folders=("projects",))

    assert counts["migrated"] == 1 and counts["invalid"] == 0
    sharded, flat, record, ytype = actions[0]
    assert sharded == _uuid_shard("projects", U1)
    # the flat path is carried through the plan, so the pusher can retire it in the SAME commit. Without
    # it the record would exist at both paths and every reader would still have to consider both.
    assert flat == _flat_path("projects", U1)
    assert flat != sharded
    assert record["project_id"] == "mnembyte" and ytype == record["ytype"]


def test_a_record_ALREADY_sharded_plans_nothing(tmp_path):
    """Idempotency, and it is a real verdict about layout rather than the vacuous truth about an empty
    folder: the folder holds a record, and the planner still declines to move it."""
    inv = _inv(tmp_path)
    inv.file_project(build_project("already", "already", owner="5Owner"),
                     signer="cust", committed_at=NOW)

    actions, counts = mig.plan_migration(inv, folders=("projects",))
    assert actions == [] and counts["migrated"] == 0 and counts["flat_left"] == 0


def test_running_the_plan_twice_over_a_migrated_book_plans_nothing(tmp_path):
    """The property a re-run depends on. The in-book direct path performs the move, and the planner must
    then agree there is nothing left — the two halves have to see the same book."""
    inv = _inv(tmp_path)
    _flat(inv, U1, "mnembyte")
    assert mig.plan_migration(inv, folders=("projects",))[1]["migrated"] == 1

    inv.migrate_flat_record_leaves(signer="cust", committed_at="2026-08-07T01:00:00Z",
                                   folders=("projects",))

    assert mig.plan_migration(inv, folders=("projects",))[0] == []


def test_one_INVALID_record_is_counted_and_does_not_abort_the_plan(tmp_path):
    """A record the book's own registry rejects must not take the others down with it — the planner
    reports it and keeps going, and the CLI is what refuses to push. Collecting rather than raising is
    what lets a human see EVERY bad record in one run instead of one per invocation."""
    inv = _inv(tmp_path)
    good = _flat(inv, U2, "keeps-going")
    bad = build_project("legacy", "legacy", owner="5Owner")
    bad["uuid"] = U1
    bad["legacy_field"] = "filed before the schema closed"
    _unvalidated(inv, bad, _flat_path("projects", U1))

    actions, counts = mig.plan_migration(inv, folders=("projects",))

    assert counts["invalid"] == 1 and counts["migrated"] == 1
    assert [a[2]["project_id"] for a in actions] == ["keeps-going"]
    assert _flat_path("projects", U1) in counts["reasons"]
    assert good["uuid"] == U2


def test_the_plan_validates_against_the_BOOKS_OWN_type_registry(tmp_path):
    """Not a repo constant. A repo constant makes this gate WEAKER than the direct path's: on a book
    carrying a different type doc it accepts records the book itself rejects, and the pusher then stages
    leaves the book considers invalid. Proven by narrowing the BOOK's type doc and watching the same
    record flip from valid to invalid."""
    inv = _inv(tmp_path)
    _flat(inv, U1, "mnembyte")
    assert mig.plan_migration(inv, folders=("projects",))[1]["invalid"] == 0

    doc = inv._tree.retrieve("/.ytypes/project.ytype", key=inv.key)
    import json
    schema = json.loads(doc)
    schema.setdefault("schema", schema).setdefault("required", []).append("a_field_no_record_has")
    inv._tree.file("/.ytypes/project.ytype", json.dumps(schema, sort_keys=True).encode(),
                   key=inv.key, signer="cust", ytype="/ytypes/ytype/")
    inv.anchor(signer="cust", committed_at="2026-08-07T02:00:00Z")

    assert mig.plan_migration(inv, folders=("projects",))[1]["invalid"] == 1


def test_the_planned_record_is_what_would_be_FILED_not_what_was_read(tmp_path):
    """The plan is the write. `validate_yobj` stamps `ytype_version`, so a planner that returned the
    record as-read would stage bytes that differ from what the direct path writes for the same record —
    and the two migration paths would stop being interchangeable. Compared field-for-field against what
    the in-book path actually produces."""
    inv = _inv(tmp_path)
    _flat(inv, U1, "mnembyte")

    planned = mig.plan_migration(inv, folders=("projects",))[0][0][2]
    inv.migrate_flat_record_leaves(signer="cust", committed_at="2026-08-07T01:00:00Z",
                                   folders=("projects",))
    filed = next(p for p in inv.list_projects() if p["uuid"] == U1)

    assert planned == filed, "the kilai plan and the direct path disagree about the record to write"


def test_a_record_with_no_uuid_or_no_ytype_is_skipped_with_a_reason(tmp_path):
    """Neither is addressable, and guessing the ytype from the folder would re-file the record under a
    type it may not validate against. Left where it is — and SAID SO, because a silent skip in a
    migration reads as 'nothing to do'."""
    inv = _inv(tmp_path)
    rec = build_project("no-ytype", "no-ytype", owner="5Owner")
    rec["uuid"] = U1
    ytype = rec.pop("ytype")
    inv._tree.file(_flat_path("projects", U1), __import__("json").dumps(rec, sort_keys=True).encode(),
                   key=inv.key, signer="cust", ytype=ytype)
    inv.anchor(signer="cust", committed_at=NOW)

    actions, counts = mig.plan_migration(inv, folders=("projects",))
    assert actions == [] and counts["skipped"] == 1
    assert counts["reasons"][_flat_path("projects", U1)] == "no ytype"


def test_an_unreadable_folder_is_reported_not_fatal(tmp_path):
    """One folder that will not read must not stop the other twelve. A migration that dies on the first
    unreadable folder has to be run once per folder to discover what it can actually do."""
    inv = _inv(tmp_path)
    _flat(inv, U1, "mnembyte")
    real = inv._split_record_leaves

    def boom(folder):
        if folder == "applications":
            raise RuntimeError("index says no")
        return real(folder)

    inv._split_record_leaves = boom
    actions, counts = mig.plan_migration(inv, folders=("applications", "projects"))

    assert counts["migrated"] == 1                       # /projects/ still planned
    assert "unreadable" in counts["reasons"]["/applications/"]
