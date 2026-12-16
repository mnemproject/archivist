"""kilai: the five book-local vcs yTypes — defined idempotently in /.ytypes/, strictly validated
builders (a malformed vcs yObj corrupts the repo DAG, so it cannot be constructed), deterministic
uuids (a ref re-file ADVANCES in place; distinct commits never collide)."""
import pytest

from content.archiver import Archiver
from content.book_local_types import book_local_resolver
from content.crypto import generate_key
from content.kilai_types import (BRANCH_NAME_RE, build_repo_meta, build_vcs_commit,
                                 build_vcs_merge_state, build_vcs_ref, build_vcs_tag, commit_path,
                                 ensure_kilai_types, merge_state_path, tag_path)
from content.schema import YObjValidationError, validate_yobj
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

K = "blake3://" + "ab" * 32
AUTHOR = {"address": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY",
          "authored_at": "2026-07-04T00:00:00Z"}


class _FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass


@pytest.fixture()
def book(tmp_path):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()),
                    channel_id=7, book_uuid="RB")


@pytest.fixture()
def load(book):
    key = generate_key()
    ensure_kilai_types(book, key=key, signer="s")
    return book_local_resolver(book, key=key)


def test_ensure_kilai_types_is_idempotent(book):
    key = generate_key()
    assert ensure_kilai_types(book, key=key, signer="s") == 5
    assert ensure_kilai_types(book, key=key, signer="s") == 0


def test_builders_produce_schema_valid_yobjs(load):
    build_repo_meta("RB", load=load)
    build_vcs_commit("RB", load=load, tree_kuri=K, parents=[], generation=1,
                     author=AUTHOR, message="genesis", committed_at="2026-07-04T00:00:00Z")
    build_vcs_ref("RB", load=load, ref="heads/main", commit_kuri=K)
    build_vcs_tag("RB", load=load, name="v1.0.0", object_kuri=K)


def test_strict_gate_rejects_stray_fields_and_bad_author(load):
    good = build_vcs_commit("RB", load=load, tree_kuri=K, parents=[], generation=1,
                            author=AUTHOR, message="m", committed_at="2026-07-04T00:00:00Z")
    with pytest.raises(YObjValidationError):
        validate_yobj({**good, "stray": 1}, strict=True, require_schema=True, load=load)
    with pytest.raises(YObjValidationError):   # author.authored_at is required inside the object
        build_vcs_commit("RB", load=load, tree_kuri=K, parents=[], generation=1,
                         author={"address": "5Grw"}, message="m",
                         committed_at="2026-07-04T00:00:00Z")


def test_branch_and_tag_name_rules(load):
    for bad in ("feat/x", "-lead", "", "a" * 65):
        assert not BRANCH_NAME_RE.match(bad)
        with pytest.raises(ValueError):
            build_vcs_ref("RB", load=load, ref=f"heads/{bad}", commit_kuri=K)
    with pytest.raises(ValueError):
        build_vcs_ref("RB", load=load, ref="remotes/origin-main", commit_kuri=K)  # heads|tags only
    with pytest.raises(ValueError):
        build_vcs_tag("RB", load=load, name="v/1", object_kuri=K)


def test_ref_uuid_is_deterministic_per_ref_so_refiling_advances_in_place(load):
    r1 = build_vcs_ref("RB", load=load, ref="heads/main", commit_kuri=K)
    r2 = build_vcs_ref("RB", load=load, ref="heads/main", commit_kuri="blake3://" + "cd" * 32)
    assert r1["uuid"] == r2["uuid"]            # same pointer identity...
    assert r1 != r2                            # ...new content ⇒ new kuri ⇒ the pointer moved


def test_absent_optionals_are_omitted_never_null(load):
    c = build_vcs_commit("RB", load=load, tree_kuri=K, parents=[], generation=1,
                         author=AUTHOR, message="m", committed_at="2026-07-04T00:00:00Z")
    assert "merge" not in c and "stats" not in c
    r = build_vcs_ref("RB", load=load, ref="heads/main", commit_kuri=K)
    assert "tree_kuri" not in r and "updated_at" not in r


def test_merge_state_builder_is_strict_with_a_deterministic_uuid_per_pair(load):
    K2 = "blake3://" + "cd" * 32
    conflicts = [{"path": "/a.txt", "ours_kuri": K, "theirs_kuri": K2}]
    s = build_vcs_merge_state("RB", load=load, ours_ref="heads/main", ours_commit_kuri=K,
                              theirs_commit_kuri=K2, status="open",
                              created_at="2026-07-04T00:00:00Z", conflicts=conflicts,
                              base_commit_kuri=K)
    assert s["status"] == "open" and "base_commit_kuris" not in s   # absent optionals omitted
    resolved = build_vcs_merge_state("RB", load=load, ours_ref="heads/main", ours_commit_kuri=K,
                                     theirs_commit_kuri=K2, status="resolved",
                                     created_at="2026-07-04T00:00:00Z", conflicts=conflicts)
    assert s["uuid"] == resolved["uuid"]       # same commit pair ⇒ same state, re-filed in place
    for bad in (dict(status="weird"),
                dict(conflicts=[{"path": ""}]),
                dict(conflicts=[{"path": "/a", "resolution": {"choice": "keep"}}]),
                dict(conflicts=[{"path": "/a", "resolution": {"choice": "manual"}}]),
                dict(conflicts=[{"path": "/a", "resolution": {"choice": "ours", "kuri": K}}])):
        kw = {"ours_ref": "heads/main", "ours_commit_kuri": K, "theirs_commit_kuri": K2,
              "status": "open", "created_at": "2026-07-04T00:00:00Z", "conflicts": conflicts,
              **bad}
        with pytest.raises(ValueError):
            build_vcs_merge_state("RB", load=load, **kw)


def test_repo_meta_materialize_list(load):
    meta = build_repo_meta("RB", load=load, materialize=("zeta", "alpha"))
    assert meta["materialize"] == ["alpha", "zeta"]          # deterministic: sorted, deduped
    assert "materialize" not in build_repo_meta("RB", load=load)   # absent = v1, all projected
    with pytest.raises(ValueError):
        build_repo_meta("RB", load=load, materialize=("bad/name",))


def test_sharded_paths():
    digest = "ab" * 32
    assert commit_path(f"blake3://{digest}") == f"/repo/commits/ab/ab/{digest}.yobj"
    p = tag_path("v1.0.0")                     # aa = blake3(name)[:2] — appends forever ⇒ sharded
    assert p.startswith("/repo/refs/tags/") and p.endswith("/v1.0.0.yobj")
    assert len(p.split("/")[4]) == 2
    hex32 = "0f" * 16                          # merge states: aa = uuid.hex[:2]
    assert merge_state_path(hex32) == f"/repo/merges/0f/{hex32}.yobj"
