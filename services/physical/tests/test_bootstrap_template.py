"""bootstrap_template — the custodian's forkable app-template record (the default fork source) + the
principal's default pointer + the resolver. Mirrors the product/channel_config record pattern."""
import pytest

from _invkit import ChainedMnembook, make_book, sharded

from content.principal import build_principal, principal_default_bootstrap_template
from content.schema import validate_yobj
from content.book_local_types import book_local_resolver
from physical.bootstrap_template import (STATUSES, build_bootstrap_template, resolve_default_template)

NOW = "2026-07-07T12:00:00Z"
SRC = "tmpl-book-uuid-1111"


# ---- the record ------------------------------------------------------------------------------------

def test_build_validates_and_has_deterministic_uuid():
    a = build_bootstrap_template("starter", "Starter", SRC, 7)
    b = build_bootstrap_template("starter", "Renamed", "other-book", 9)   # same template_id
    assert a["uuid"] == b["uuid"], "uuid is deterministic on template_id (repoint supersedes)"
    assert build_bootstrap_template("kodi", "Kodi", SRC, 7)["uuid"] != a["uuid"]
    assert a["source_book_uuid"] == SRC and a["source_channel_id"] == 7 and a["status"] == "active"


def test_build_requires_fields_and_closed_status():
    with pytest.raises(ValueError):
        build_bootstrap_template("", "X", SRC, 7)
    with pytest.raises(ValueError):
        build_bootstrap_template("t", "X", "", 7)
    with pytest.raises(ValueError):
        build_bootstrap_template("t", "X", SRC, "7")            # channel must be int
    with pytest.raises(ValueError):
        build_bootstrap_template("t", "X", SRC, 7, status="live")
    assert set(STATUSES) == {"active", "retired"}


# ---- the principal's default pointer + the resolver ------------------------------------------------

def test_principal_names_the_default_template():
    p = build_principal("5Cust", "org", {"5Cust": "sig"}, default_bootstrap_template="starter")
    assert p["default_bootstrap_template"] == "starter"
    assert principal_default_bootstrap_template(p) == "starter"
    assert principal_default_bootstrap_template(build_principal("5C", "org", {"5C": "s"})) is None


def test_resolve_default_template():
    p = build_principal("5Cust", "org", {"5Cust": "sig"}, default_bootstrap_template="starter")
    templates = [build_bootstrap_template("starter", "Starter", SRC, 7),
                 build_bootstrap_template("kodi", "Kodi", "other", 9)]
    assert resolve_default_template(p, templates) == (SRC, 7)
    # no default set → None
    assert resolve_default_template(build_principal("5C", "org", {"5C": "s"}), templates) is None
    # default names a template that is retired → None (don't fork a retired template)
    retired = [build_bootstrap_template("starter", "Starter", SRC, 7, status="retired")]
    assert resolve_default_template(p, retired) is None
    # default names a template that doesn't exist → None
    assert resolve_default_template(p, [build_bootstrap_template("other", "O", SRC, 7)]) is None


# ---- the PrincipalBook record round-trip -----------------------------------------------------------

def _inv(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.define_bootstrap_template_type(signer="cust", committed_at=NOW)
    return inv


def test_principal_book_record_round_trips_and_supersedes(tmp_path):
    inv = _inv(tmp_path)
    rec = build_bootstrap_template("starter", "Starter", SRC, 7)
    _k, path = inv.file_bootstrap_template(rec, signer="cust", committed_at=NOW)
    assert path == sharded("bootstrap_templates", rec["uuid"])
    (got,) = inv.list_bootstrap_templates()
    assert got["template_id"] == "starter" and got["source_book_uuid"] == SRC

    # repoint the SAME template_id at a re-seeded book → supersedes in place
    rec2 = build_bootstrap_template("starter", "Starter v2", "reseeded-book", 11)
    assert rec2["uuid"] == rec["uuid"]
    inv.file_bootstrap_template(rec2, signer="cust", committed_at=NOW)
    (got,) = inv.list_bootstrap_templates()
    assert got["source_book_uuid"] == "reseeded-book" and got["source_channel_id"] == 11


def test_the_type_is_strict(tmp_path):
    inv = _inv(tmp_path)
    load = book_local_resolver(inv._tree, key=inv.key)
    validate_yobj(build_bootstrap_template("starter", "Starter", SRC, 7),
                  strict=True, require_schema=True, load=load)


def test_list_excludes_retired_by_default(tmp_path):
    inv = _inv(tmp_path)
    inv.file_bootstrap_template(build_bootstrap_template("starter", "S", SRC, 7), signer="cust", committed_at=NOW)
    inv.file_bootstrap_template(build_bootstrap_template("old", "Old", "b", 8, status="retired"),
                                signer="cust", committed_at=NOW)
    assert [t["template_id"] for t in inv.list_bootstrap_templates()] == ["starter"]
    assert len(inv.list_bootstrap_templates(include_retired=True)) == 2
