"""The `app_role` policy type — builder walls, deterministic/supersede uuid, `expand_roles` composition
(owner⇒all; committer⇒code-editor⇒code-viewer; reviewer⇒code-viewer; NO cross-class), and the FOLDER-STATE
inventory round-trip: file into app_roles/active/, revoke MOVES the leaf to app_roles/revoked/ (active
leaf-count drops by exactly 1 — the no-counters pin), surviving a restart."""
import pytest

from _invkit import ChainedMnembook, make_book, sqlite_repo

from content.whoami import WHOAMI_ROLES
from physical.app_role import (APP_ROLE_LOCAL_TYPE, BOOK_CREATING_ROLES, app_role_uuid, build_app_role,
                               expand_roles, roles_for)

NOW = "2026-07-14T00:00:00Z"
APP = "loops"
OP = "5Giur1111111111111111111111111111111111111111111111"
OP2 = "5FXJ2222222222222222222222222222222222222222222222"


# ---- build_app_role walls ---------------------------------------------------------------------------

def test_build_rejects_unknown_role():
    with pytest.raises(ValueError, match="unknown roles"):
        build_app_role(APP, OP, ["owner", "wizard"], granted_at=NOW)


def test_build_rejects_empty_roles():
    with pytest.raises(ValueError, match="non-empty"):
        build_app_role(APP, OP, [], granted_at=NOW)


def test_build_rejects_bad_granted_at():
    with pytest.raises(ValueError, match="granted_at is required"):
        build_app_role(APP, OP, ["owner"], granted_at="")


def test_build_shapes_a_record_with_no_status_field():
    r = build_app_role(APP, OP, ["committer"], granted_at=NOW)
    assert r["ytype"] == "/ytypes/app_role/" and r["ytype_label"] == "AppRole"
    assert r["app_id"] == APP and r["operator"] == OP and r["roles"] == ["committer"]
    assert r["granted_at"] == NOW and "updated_at" not in r
    assert "status" not in r                      # folder-state, no status field
    assert "status" not in APP_ROLE_LOCAL_TYPE["schema"]["properties"]


# ---- deterministic / supersede uuid -----------------------------------------------------------------

def test_uuid_is_stable_per_app_operator_and_distinct_across_operators():
    assert app_role_uuid(APP, OP) == app_role_uuid(APP, OP)          # same pair → same uuid (an edit supersedes)
    assert app_role_uuid(APP, OP) != app_role_uuid(APP, OP2)         # different operator → distinct
    assert app_role_uuid(APP, OP) != app_role_uuid("kodi", OP)       # different app → distinct
    assert build_app_role(APP, OP, ["owner"], granted_at=NOW)["uuid"] == app_role_uuid(APP, OP)


# ---- expand_roles: the composition lattice ----------------------------------------------------------

def test_committer_expands_to_code_editor_and_viewer():
    assert expand_roles(["committer"]) == {"committer", "code-editor", "code-viewer"}


def test_reviewer_expands_to_code_viewer():
    assert expand_roles(["reviewer"]) == {"reviewer", "code-viewer"}


def test_owner_expands_to_the_whole_vocabulary():
    # pinned against WHOAMI_ROLES, not a hardcoded count — `editor` was added to the vocabulary and a
    # literal `== 8` here would have failed for the one role that IS correctly conferred by owner.
    assert expand_roles(["owner"]) == set(WHOAMI_ROLES)
    assert "editor" in expand_roles(["owner"])


def test_editor_expands_to_both_editor_classes_and_code_viewer():
    # `editor` is full authorship on BOTH classes without ownership. code-viewer arrives THROUGH
    # code-editor (the fixpoint chains); data-viewer does NOT, because data-editor confers nothing.
    assert expand_roles(["editor"]) == {"editor", "code-editor", "code-viewer", "data-editor"}


def test_editor_may_grow_the_estate():
    assert "editor" in BOOK_CREATING_ROLES
    assert expand_roles(["editor"]) & BOOK_CREATING_ROLES


def test_editor_opens_no_cross_class_edge():
    # the module's standing promise: what `editor` CONFERS still confers nothing on the other class.
    assert expand_roles(["code-editor"]) == {"code-editor", "code-viewer"}
    assert expand_roles(["data-editor"]) == {"data-editor"}


def test_data_editor_does_not_cross_into_code_or_data_viewer():
    # NO cross-class implication, and data-editor does NOT imply data-viewer
    assert expand_roles(["data-editor"]) == {"data-editor"}


def test_unknown_role_is_dropped_not_expanded():
    # fail-safe: a forged/corrupted role confers nothing (it is never a seed)
    assert expand_roles(["reviewer", "superuser"]) == {"reviewer", "code-viewer"}
    assert expand_roles(["superuser"]) == set()


# ---- roles_for: filters app_id/operator -------------------------------------------------------------

def test_roles_for_filters_and_unions():
    records = [
        build_app_role(APP, OP, ["committer"], granted_at=NOW),
        build_app_role(APP, OP2, ["data-editor"], granted_at=NOW),
        build_app_role("kodi", OP, ["owner"], granted_at=NOW),
    ]
    assert roles_for(APP, OP, records) == {"committer", "code-editor", "code-viewer"}
    assert roles_for(APP, OP2, records) == {"data-editor"}
    assert roles_for(APP, "5Nobody", records) == set()


# ---- FOLDER-STATE inventory round-trip: revoke MOVES the leaf ---------------------------------------

def _book(tmp_path, **kw):
    b = make_book(tmp_path / "c", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4, **kw)
    b.define_app_role_type(signer="custodian", committed_at=NOW)
    return b


def test_file_list_filter_revoke_move_and_counts(tmp_path):
    b = _book(tmp_path)
    b.file_app_role(build_app_role(APP, OP, ["owner"], granted_at=NOW),
                    signer="custodian", committed_at=NOW)
    b.file_app_role(build_app_role(APP, OP2, ["data-editor"], granted_at=NOW),
                    signer="custodian", committed_at=NOW)

    assert len(b.list_app_roles()) == 2                         # both active
    assert len(b.list_app_roles(operator=OP)) == 1              # filter by operator
    assert b.list_app_roles(operator=OP)[0]["roles"] == ["owner"]
    assert len(b.list_app_roles(app_id="kodi")) == 0            # filter by app_id

    # revoke MOVES the leaf active→revoked — the no-counters pin: active drops by exactly 1, revoked gains 1
    b.revoke_app_role(APP, OP, signer="custodian", committed_at="2026-07-15T00:00:00Z")
    assert len(b.list_app_roles(subtree="active")) == 1
    assert len(b.list_app_roles(subtree="revoked")) == 1
    assert b.list_app_roles(subtree="active")[0]["operator"] == OP2   # OP2 still active
    revoked = b.list_app_roles(subtree="revoked")[0]
    assert revoked["operator"] == OP and revoked["updated_at"] == "2026-07-15T00:00:00Z"


def test_revoke_missing_raises(tmp_path):
    b = _book(tmp_path)
    with pytest.raises(KeyError):
        b.revoke_app_role(APP, OP, signer="custodian", committed_at=NOW)


def test_survives_restart(tmp_path):
    content_dir, db = tmp_path / "c", tmp_path / "i.db"
    mb = ChainedMnembook()
    b = make_book(content_dir, mnembook=mb, book_uuid="REQBK", channel_id=4, repository=sqlite_repo(db))
    b.define_app_role_type(signer="custodian", committed_at=NOW)
    b.file_app_role(build_app_role(APP, OP, ["committer"], granted_at=NOW),
                    signer="custodian", committed_at=NOW)
    b.revoke_app_role(APP, OP, signer="custodian", committed_at="2026-07-15T00:00:00Z")

    b2 = make_book(content_dir, mnembook=mb, book_uuid="REQBK", channel_id=4, repository=sqlite_repo(db))
    assert len(b2.list_app_roles(subtree="active")) == 0
    assert len(b2.list_app_roles(subtree="revoked")) == 1
    assert b2.list_app_roles(subtree="revoked")[0]["operator"] == OP
