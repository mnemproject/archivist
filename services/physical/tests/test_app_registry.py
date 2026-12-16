"""Application registry — every book belongs to an app. The records (application + book_registration), the
canonical app_uuid, the books_by_app ledger + orphan detection, the system apps, and the PrincipalBook filers."""
import pytest

from _invkit import ChainedMnembook, make_book

from physical.app_registry import (APP_KINDS, BOOK_REGISTRATION_YTYPE, PROJECT_KINDS, SYSTEM_APPS,
                                    app_uuid, books_by_app,
                                    build_application, build_book_registration, build_project,
                                    normalize_project, project_id_of, project_uuid,
                                    project_uuid_candidates, unattributed_books)

NOW = "2026-07-08T00:00:00Z"


def test_app_uuid_is_stable_and_distinct():
    assert app_uuid("loops") == app_uuid("loops")
    assert app_uuid("loops") != app_uuid("notes")
    with pytest.raises(ValueError):
        app_uuid("")


def test_build_application_and_book_registration_shape():
    a = build_application("loops", "loops — live streaming", kind="platform", owner="5Op")
    assert a["uuid"] == app_uuid("loops") and a["kind"] == "platform" and a["owner"] == "5Op"
    r = build_book_registration("book-1", 11, "loops", purpose="directory")
    assert r["book_uuid"] == "book-1" and r["channel_id"] == 11
    assert r["app_id"] == "loops" and r["app_uuid"] == app_uuid("loops")


def test_book_registration_requires_an_app():
    with pytest.raises(ValueError, match="belong to a project"):
        build_book_registration("book-1", 11, "")


def test_system_apps_cover_operator_and_arann():
    assert set(SYSTEM_APPS) == {"operator", "arann"}
    assert SYSTEM_APPS["arann"]["kind"] == "system"


def test_books_by_app_and_orphan_detection():
    regs = [build_book_registration("b-op", 1, "operator"),
            build_book_registration("b-req", 4, "arann"),
            build_book_registration("b-loops", 11, "loops")]
    by = books_by_app(regs)
    assert {app for app in by} == {"operator", "arann", "loops"}
    assert by["loops"][0]["book_uuid"] == "b-loops"
    # a channel with no registration is an ORPHAN (the ch11/ch12 bug this closes)
    channels = [(1, "b-op"), (4, "b-req"), (11, "b-loops"), (12, "b-stray")]
    orphans = unattributed_books(channels, regs)
    assert [o["book_uuid"] for o in orphans] == ["b-stray"]


# ---- the PrincipalBook filers -----------------------------------------------------------------------

def _inv(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.define_application_type(signer="cust", committed_at=NOW)
    inv.define_book_registration_type(signer="cust", committed_at=NOW)
    return inv


def test_application_and_registration_round_trip(tmp_path):
    inv = _inv(tmp_path)
    inv.file_application(build_application("loops", "loops", kind="platform"), signer="cust", committed_at=NOW)
    inv.file_book_registration(build_book_registration("b-loops", 11, "loops", purpose="directory"),
                               signer="cust", committed_at=NOW)
    (app,) = inv.list_applications()
    assert app["app_id"] == "loops" and app["uuid"] == app_uuid("loops")
    (reg,) = inv.list_book_registrations()
    assert reg["book_uuid"] == "b-loops" and reg["app_uuid"] == app_uuid("loops")
    # ledger over the filed registrations
    assert list(books_by_app(inv.list_book_registrations())) == ["loops"]


def test_reregistration_supersedes_not_duplicates(tmp_path):
    # Under the GROUPED layout the leaf path is (project_uuid, book_uuid). Re-filing the SAME book under
    # the SAME project → same grouped path → supersede-in-place (one record, latest bytes win). A cross-
    # project transfer is a distinct case (a new leaf under the new project; the old leaf lingers until
    # migration/cleanup) — no longer a single-refile overwrite, per the shard plan's book→owner tradeoff.
    inv = _inv(tmp_path)
    inv.file_book_registration(build_book_registration("b-x", 5, "loops", purpose="v1"),
                               signer="cust", committed_at=NOW)
    inv.file_book_registration(build_book_registration("b-x", 6, "loops", purpose="v2"),
                               signer="cust", committed_at=NOW)
    regs = inv.list_book_registrations()
    assert len(regs) == 1                                      # same (project, book) path → superseded
    assert regs[0]["channel_id"] == 6 and regs[0]["purpose"] == "v2"


# ---- the GROUPED (project-keyed shard) filing + reading (docs/book-registration-project-shard-plan.md) --

def _grouped_path(project_id: str, book_uuid: str) -> str:
    """The expected grouped leaf path for a (project, book) — mirrors Taxonomy.grouped_path (2×2 shard)."""
    pu = project_uuid(project_id)
    return f"/book_registrations/{pu[:2]}/{pu[2:4]}/{pu}/{book_uuid}.yobj"


def test_file_book_registration_writes_the_grouped_path(tmp_path):
    inv = _inv(tmp_path)
    _kuri, path = inv.file_book_registration(build_book_registration("b1", 11, "loops"),
                                             signer="cust", committed_at=NOW)
    assert path == _grouped_path("loops", "b1")


def test_file_book_registration_requires_both_keys(tmp_path):
    inv = _inv(tmp_path)
    reg = build_book_registration("b1", 11, "loops")
    reg.pop("project_uuid")                                    # a reg that names no owning project group
    with pytest.raises(ValueError, match="either its project_uuid or"):
        inv.file_book_registration(reg, signer="cust", committed_at=NOW)


def test_list_by_project_returns_only_that_project(tmp_path):
    inv = _inv(tmp_path)
    inv.file_book_registration(build_book_registration("b-p1", 11, "loops"), signer="cust", committed_at=NOW)
    inv.file_book_registration(build_book_registration("b-p2", 12, "loops"), signer="cust", committed_at=NOW)
    inv.file_book_registration(build_book_registration("b-q1", 21, "kodi"), signer="cust", committed_at=NOW)
    p = inv.list_book_registrations(project_uuid=project_uuid("loops"))
    assert {r["book_uuid"] for r in p} == {"b-p1", "b-p2"}     # loops' books only
    assert all(r["project_id"] == "loops" for r in p)          # never kodi's
    q = inv.list_book_registrations(project_uuid=project_uuid("kodi"))
    assert {r["book_uuid"] for r in q} == {"b-q1"}
    # unknown project → empty (absent group dir is not an error)
    assert inv.list_book_registrations(project_uuid=project_uuid("nope")) == []


def _file_flat(inv, reg):
    """File a reg at the OLD flat path (`/book_registrations/<reg_uuid>.yobj`) — simulate a pre-migration
    leaf the dual-read fallback must still surface."""
    return inv._file_record(reg, f"/book_registrations/{reg['uuid']}.yobj",
                            BOOK_REGISTRATION_YTYPE, signer="cust", committed_at=NOW)


def test_dual_read_dedups_by_book_uuid_grouped_wins(tmp_path):
    inv = _inv(tmp_path)
    # the SAME book at BOTH the old flat path and the new grouped path (a mid-migration state)
    _file_flat(inv, build_book_registration("b-dual", 30, "loops", purpose="OLD-flat"))
    inv.file_book_registration(build_book_registration("b-dual", 30, "loops", purpose="NEW-grouped"),
                               signer="cust", committed_at=NOW)
    # per-project read: one record, the grouped copy wins the book_uuid
    p = inv.list_book_registrations(project_uuid=project_uuid("loops"))
    assert len(p) == 1 and p[0]["purpose"] == "NEW-grouped"
    # no-arg read: same dedup
    allregs = inv.list_book_registrations()
    assert [r["book_uuid"] for r in allregs] == ["b-dual"] and allregs[0]["purpose"] == "NEW-grouped"


def test_per_project_read_matches_legacy_pre_rename_flat_registration(tmp_path, monkeypatch):
    # Gate F1 (#396): a PRE-#255 registration on-chain has app_id/app_uuid but NO project_id/project_uuid
    # (filed under the OLD schema; #255 added no backfill). Reading it today surfaces an app_id-only record.
    # The per-project flat fallback must still match it — via project_id_of (app_id fallback) → new-seed key
    # — else a legacy book is SILENTLY DROPPED (e.g. app_decommission skips archiving it → data loss). We
    # INJECT it into the flat list because the current write schema requires project_id, so it can't be
    # re-filed; but it EXISTS on-chain read-only, which is exactly the read path this exercises.
    inv = _inv(tmp_path)
    legacy = {"ytype": "/ytypes/book_registration/", "uuid": "u-legacy", "book_uuid": "b-legacy",
              "channel_id": 50, "app_id": "loops", "purpose": "pre-rename"}   # app_id only — no project_*
    monkeypatch.setattr(inv, "_split_book_registrations", lambda: ([], [legacy]))
    got = inv.list_book_registrations(project_uuid=project_uuid("loops"))
    assert [r["book_uuid"] for r in got] == ["b-legacy"], "legacy app_id-only flat reg must not be dropped"


def test_no_arg_unions_flat_and_grouped(tmp_path):
    inv = _inv(tmp_path)
    _file_flat(inv, build_book_registration("b-flat", 40, "loops"))           # flat only
    inv.file_book_registration(build_book_registration("b-grp", 41, "kodi"),  # grouped only
                               signer="cust", committed_at=NOW)
    _file_flat(inv, build_book_registration("b-both", 42, "loops"))           # both layouts, same book
    inv.file_book_registration(build_book_registration("b-both", 42, "loops"),
                               signer="cust", committed_at=NOW)
    allregs = inv.list_book_registrations()
    assert {r["book_uuid"] for r in allregs} == {"b-flat", "b-grp", "b-both"}  # union, deduped
    assert inv.walk_all_book_registrations()  # grouped tree only — non-empty (b-grp, b-both)
    assert {r["book_uuid"] for r in inv.walk_all_book_registrations()} == {"b-grp", "b-both"}


def test_empty_book_lists_are_safe(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    assert inv.list_applications() == [] and inv.list_book_registrations() == []
    assert inv.list_projects() == []


# ---- the PROJECT record (rename of application; docs/naming-and-taxonomy.md §2/§7) -------------------

def test_project_uuid_uses_a_new_seed_distinct_from_legacy():
    # ⚠ SEED CONTINUITY: the derived uuid MUST change between the legacy and new seed, else "readers accept
    # both" would be a no-op. project_uuid is stable + distinct; candidates returns (new, legacy).
    assert project_uuid("loops") == project_uuid("loops")
    assert project_uuid("loops") != app_uuid("loops")
    assert project_uuid_candidates("loops") == (project_uuid("loops"), app_uuid("loops"))
    with pytest.raises(ValueError):
        project_uuid("")


def test_build_project_shape_outcome_and_state():
    p = build_project("filmco", "Film Co", kind="platform", owner="5Op",
                      outcome={"mode": "acquire", "genre": "film"}, state="active")
    assert p["ytype"] == "/ytypes/project/" and p["uuid"] == project_uuid("filmco")
    assert p["project_id"] == "filmco" and p["kind"] == "platform" and p["owner"] == "5Op"
    assert p["outcome"] == {"mode": "acquire", "genre": "film"} and p["state"] == "active"


def test_build_project_defaults_to_the_generic_kind():
    # A bare build_project() files an UNGRADUATED project — it must NOT claim to be a published
    # application (that conflation is exactly what the create_app/create_project split ends).
    assert build_project("x", "X")["kind"] == "project"
    # the deprecated legacy builder keeps its legacy default
    assert build_application("x", "X")["kind"] == "application"
    # both names address the same closed vocabulary during the migration
    assert APP_KINDS is PROJECT_KINDS
    assert PROJECT_KINDS == ("project", "skill", "service", "application", "platform", "system")


def test_build_project_rejects_bad_outcome_mode_and_state():
    with pytest.raises(ValueError, match="outcome.mode"):
        build_project("x", "X", outcome={"mode": "sell"})
    with pytest.raises(ValueError, match="state="):
        build_project("x", "X", state="shipping")
    # genre is OPEN — any string is accepted, and outcome is optional
    assert "outcome" not in build_project("x", "X")
    assert build_project("x", "X", outcome={"mode": "install", "genre": "anything-goes"})[
        "outcome"]["genre"] == "anything-goes"


def test_book_registration_carries_project_and_legacy_mirror():
    r = build_book_registration("book-1", 11, "loops", purpose="directory")
    assert r["project_id"] == "loops" and r["project_uuid"] == project_uuid("loops")
    # compat mirror so existing app_id joins keep working during migration (Phase 4 drops these)
    assert r["app_id"] == "loops" and r["app_uuid"] == app_uuid("loops")
    # legacy callers may still pass the owner by the app_id keyword
    r2 = build_book_registration("book-2", 12, app_id="loops")
    assert r2["project_id"] == "loops"


def test_project_id_of_and_normalize_accept_legacy_records():
    legacy_app = build_application("kodi", "Kodi", kind="skill")
    assert project_id_of(legacy_app) == "kodi"
    n = normalize_project(legacy_app)
    assert n["project_id"] == "kodi" and n["project_uuid"] == legacy_app["uuid"]
    # idempotent on a native project record
    native = build_project("kodi", "Kodi", kind="skill")
    assert normalize_project(native)["project_id"] == "kodi"
    # books_by_app keys off either field
    regs = [build_book_registration("b", 1, "kodi")]
    assert list(books_by_app(regs)) == ["kodi"]


def test_project_round_trip_and_list_reads_legacy_too(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.define_project_type(signer="cust", committed_at=NOW)
    inv.define_application_type(signer="cust", committed_at=NOW)
    inv.file_project(build_project("loops", "loops", kind="platform", state="active"),
                     signer="cust", committed_at=NOW)
    # a legacy application record filed under the old folder must still surface via list_projects
    inv.file_application(build_application("legacy", "Legacy app", kind="skill"),
                         signer="cust", committed_at=NOW)
    projects = {p["project_id"]: p for p in inv.list_projects()}
    assert set(projects) == {"loops", "legacy"}
    assert projects["loops"]["uuid"] == project_uuid("loops")
    assert projects["legacy"]["project_uuid"] == app_uuid("legacy")
