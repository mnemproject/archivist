"""PR 4 (docs/book-registration-project-shard-plan.md): the flat→grouped migrator
(`ops/migrate-book-registrations.py`). Exercises the pure `migrate_book_registrations()` function against a
real persisted PrincipalBook — re-filing OLD flat `book_registrations/<reg_uuid>.yobj` leaves into the
GROUPED `book_registrations/<pp>/<qq>/<project_uuid>/<book_uuid>.yobj` layout — asserting:
  • each migrated book is readable at its grouped path (a legacy app_id-only record normalized first);
  • the run is idempotent (a second full run performs ZERO writes);
  • --dry-run writes nothing and takes no anchor;
  • the old flat leaves are LEFT in place (dual-read fallback), and counted.
The live-chain Stack wiring (build_stack_from_env) is out of this path by design.
"""
import importlib.util
import os

from _invkit import ChainedMnembook, make_book

from physical.app_registry import (BOOK_REGISTRATION_YTYPE, app_uuid, build_book_registration,
                                    normalize_project, project_uuid)

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_CLI = os.path.join(_REPO, "ops", "migrate-book-registrations.py")
_spec = importlib.util.spec_from_file_location("migrate_book_registrations_cli", _CLI)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)

NOW = "2026-07-27T00:00:00Z"


def _inv(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.define_application_type(signer="cust", committed_at=NOW)
    inv.define_book_registration_type(signer="cust", committed_at=NOW)
    return inv


def _file_flat(inv, reg):
    """File a reg at the OLD flat path (`/book_registrations/<reg_uuid>.yobj`) — a pre-migration leaf."""
    return inv._file_record(reg, f"/book_registrations/{reg['uuid']}.yobj",
                            BOOK_REGISTRATION_YTYPE, signer="cust", committed_at=NOW)


def _grouped_book_uuids(inv, project_id):
    """The book_uuids actually present in a project's GROUPED dir (not the dual-read union)."""
    return {r["book_uuid"] for r in inv._read_grouped_registrations(project_uuid(project_id))}


def test_migrates_flat_leaves_into_the_grouped_layout(tmp_path):
    inv = _inv(tmp_path)
    # three current-shape flat regs across two projects
    _file_flat(inv, build_book_registration("b-p1", 11, "loops", purpose="one"))
    _file_flat(inv, build_book_registration("b-p2", 12, "loops", purpose="two"))
    _file_flat(inv, build_book_registration("b-q1", 21, "kodi", purpose="three"))

    counts = mig.migrate_book_registrations(inv, "cust", committed_at=NOW, deployment="test")
    assert counts["migrated"] == 3 and counts["skipped"] == 0
    assert counts["flat_left"] == 3   # the old flat leaves are LEFT in place (dual-read)

    # each is now readable at its GROUPED path, filed under the right project
    assert _grouped_book_uuids(inv, "loops") == {"b-p1", "b-p2"}
    assert _grouped_book_uuids(inv, "kodi") == {"b-q1"}
    # the per-project read (the O(project) API the consumers use) returns them too, with fields preserved
    loops = {r["book_uuid"]: r for r in inv.list_book_registrations(project_uuid=project_uuid("loops"))}
    assert loops["b-p1"]["purpose"] == "one" and loops["b-p1"]["channel_id"] == 11


def test_second_run_is_idempotent_zero_writes(tmp_path):
    inv = _inv(tmp_path)
    _file_flat(inv, build_book_registration("b-p1", 11, "loops"))
    _file_flat(inv, build_book_registration("b-q1", 21, "kodi"))

    first = mig.migrate_book_registrations(inv, "cust", committed_at=NOW)
    assert first["migrated"] == 2

    writes_before = len(inv.archiver.mnembook.calls)   # arikuri writes recorded by the fake chain
    root_before = inv.archiver.mnembook.root

    second = mig.migrate_book_registrations(inv, "cust", committed_at=NOW)
    assert second["migrated"] == 0 and second["skipped"] == 2   # already grouped → all skipped
    assert second["flat_left"] == 2                             # flat leaves still there (dual-read)
    # ZERO writes on the idempotent re-run: no new arikuris, no new anchor (root unchanged)
    assert len(inv.archiver.mnembook.calls) == writes_before
    assert inv.archiver.mnembook.root == root_before


def test_dry_run_writes_nothing(tmp_path):
    inv = _inv(tmp_path)
    _file_flat(inv, build_book_registration("b-p1", 11, "loops"))
    _file_flat(inv, build_book_registration("b-p2", 12, "loops"))

    writes_before = len(inv.archiver.mnembook.calls)
    root_before = inv.archiver.mnembook.root

    counts = mig.migrate_book_registrations(inv, "cust", committed_at=NOW, dry_run=True)
    assert counts["migrated"] == 2 and counts["flat_left"] == 2   # reports what WOULD migrate
    # nothing written: the grouped dirs are still empty, no arikuris, no anchor
    assert _grouped_book_uuids(inv, "loops") == set()
    assert len(inv.archiver.mnembook.calls) == writes_before
    assert inv.archiver.mnembook.root == root_before


def test_legacy_app_id_only_flat_reg_is_normalized_and_migrated(tmp_path, monkeypatch):
    # A PRE-#255 registration has app_id/app_uuid but NO project_id/project_uuid. The current grouped write
    # schema REQUIRES project_id/project_uuid, so such a record can't be re-filed through the validated path
    # as-is — the migrator normalizes it first (normalize_project surfaces project_id/project_uuid from the
    # legacy app_id/app_uuid). It EXISTS on-chain read-only, so we INJECT it into the flat list (as the
    # existing per-project-read test does), exactly the read path this exercises.
    inv = _inv(tmp_path)
    legacy = {"ytype": "/ytypes/book_registration/", "ytype_label": "Book Registration",
              "name": "b-legacy", "label": "loops:b-legacy", "description": "pre-rename", "graph": [],
              "uuid": "u-legacy", "book_uuid": "b-legacy", "channel_id": 50,
              "app_id": "loops", "app_uuid": app_uuid("loops"),   # legacy mirror; NO project_id/project_uuid
              "purpose": "pre-rename", "status": "active"}
    monkeypatch.setattr(inv, "_split_book_registrations", lambda: ([], [legacy]))

    counts = mig.migrate_book_registrations(inv, "cust", committed_at=NOW)
    assert counts["migrated"] == 1 and counts["flat_left"] == 1

    # REACHABILITY (the gate finding): it must land under the NEW-seed key the per-project READERS use
    # (project_uuid("loops")) — NOT normalize_project's legacy-seed (app_uuid) value — else it's unreachable
    # once PR 5 drops the flat fallback. _read_grouped_registrations reads ONLY the grouped layout (no flat
    # fallback), so this is the "flat fallback disabled" reachability proof the readers rely on.
    grouped = inv._read_grouped_registrations(project_uuid("loops"))
    assert [r["book_uuid"] for r in grouped] == ["b-legacy"]
    assert grouped[0]["project_id"] == "loops" and grouped[0]["purpose"] == "pre-rename"
    # and it is NOT filed under the legacy-seed key (the exact mis-key the gate caught)
    assert inv._read_grouped_registrations(app_uuid("loops")) == []
