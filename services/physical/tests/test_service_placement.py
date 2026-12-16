"""A deployed service is placed BY the codebook it runs — `deployments/<aa>/<bb>/<project>/<code_book>/`.

The gap this closes: a `cloudrun_service` record carried `project_uuid` but no edge to the CODEBOOK it was
deployed from, even though `deploy_service` accepted `code_book`/`code_channel` and dropped both. So the
ledger could not answer "which codebook is running in production?" — the question the operator's audit
exists for. Putting the codebook in the PATH makes the edge structural: no builder signature can drop it and
still produce a filed record.

What is pinned here, in the order the claims were made:
  1. the placement is exactly `/deployments/<aa>/<bb>/<project_uuid>/<code_book>/service.yobj`, with the
     shard prefix taken from the PROJECT (asserted as a literal, so a silent geometry change is caught);
  2. two codebooks under ONE project land in ONE directory — the O(project) listing;
  3. re-filing the same (project, codebook) SUPERSEDES: one leaf, latest content. The uniqueness constraint;
  4. a record with NO code_book keeps the legacy `cloudrun/` placement and stays listed (backward compat);
  5. a record that GAINS a code_book MOVES — the legacy twin is retired, and the reader never doubles it;
  6. `unlinked_services` flags exactly the services missing the edge;
  7. `build_cloudrun_service` omits `code_book` entirely when absent — never null, never "".
"""
import pytest

from _invkit import ChainedMnembook, make_book, sharded

from physical.app_fleet import fleet
from physical.cloudrun import build_cloudrun_service
from physical.inventory import _deployment_dir, _deployment_path

NOW = "2026-08-07T00:00:00Z"
SIGNER = "signer"
# Chosen so the expected shard prefix is readable in the literal below: `<aa>/<bb>` = "ab"/"12".
PROJECT = "ab12cdef-0000-0000-0000-000000000001"
OTHER_PROJECT = "cd34ef56-0000-0000-0000-000000000002"
CODE_A = "code-book-aaaa"
CODE_B = "code-book-bbbb"


def _book(tmp_path):
    book = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    book.define_cloudrun_type(signer=SIGNER, committed_at=NOW)
    return book


def _svc(ref, **kw):
    return build_cloudrun_service("worker", ref, ingress="private", **kw)


def test_placement_is_literally_project_sharded_then_codebook():
    """The path shape itself — asserted literally, not against the helper that produces it."""
    assert (_deployment_path(PROJECT, CODE_A)
            == f"/deployments/ab/12/{PROJECT}/{CODE_A}/service.yobj")
    assert _deployment_dir(PROJECT) == f"/deployments/ab/12/{PROJECT}"


def test_record_with_project_and_codebook_lands_at_the_deployment_path(tmp_path):
    book = _book(tmp_path)
    _kuri, path = book.file_cloudrun_service(
        _svc("svc-a", project_uuid=PROJECT, code_book=CODE_A, code_channel=11),
        signer=SIGNER, committed_at=NOW)
    assert path == f"/deployments/ab/12/{PROJECT}/{CODE_A}/service.yobj"
    assert book._tree.has_path(path)
    assert book.service_for_codebook(PROJECT, CODE_A)["provider_ref"] == "svc-a"
    assert book.service_for_codebook(PROJECT, CODE_B) is None


def test_two_codebooks_under_one_project_share_one_directory(tmp_path):
    """The O(project) listing: both services are read out of a SINGLE directory, and a third service
    belonging to another project is not in it."""
    book = _book(tmp_path)
    for ref, code in (("svc-a", CODE_A), ("svc-b", CODE_B)):
        book.file_cloudrun_service(_svc(ref, project_uuid=PROJECT, code_book=code),
                                   signer=SIGNER, committed_at=NOW)
    book.file_cloudrun_service(_svc("svc-elsewhere", project_uuid=OTHER_PROJECT, code_book=CODE_A),
                               signer=SIGNER, committed_at=NOW)

    group = _deployment_dir(PROJECT)
    leaves = [p for p in book._tree.leaf_map() if p.startswith(group + "/")]
    assert sorted(leaves) == sorted([f"{group}/{CODE_A}/service.yobj", f"{group}/{CODE_B}/service.yobj"])

    assert {s["provider_ref"] for s in book.services_for_project(PROJECT)} == {"svc-a", "svc-b"}
    assert {s["provider_ref"] for s in book.services_for_project(OTHER_PROJECT)} == {"svc-elsewhere"}


def test_refiling_the_same_project_and_codebook_supersedes(tmp_path):
    """One service per codebook. A second deploy of the same codebook REPLACES the record — it does not
    accumulate a second leaf that a reader would then have to disambiguate."""
    book = _book(tmp_path)
    book.file_cloudrun_service(_svc("svc-a", project_uuid=PROJECT, code_book=CODE_A, status="running"),
                               signer=SIGNER, committed_at=NOW)
    book.file_cloudrun_service(_svc("svc-a", project_uuid=PROJECT, code_book=CODE_A, status="idle"),
                               signer=SIGNER, committed_at=NOW)

    group = _deployment_dir(PROJECT)
    assert [p for p in book._tree.leaf_map() if p.startswith(group + "/")] == \
        [f"{group}/{CODE_A}/service.yobj"]
    assert book.service_for_codebook(PROJECT, CODE_A)["status"] == "idle"
    assert [s["status"] for s in book.list_cloudrun_services()] == ["idle"]


def test_record_without_codebook_keeps_the_legacy_placement_and_stays_listed(tmp_path):
    """Backward compatibility, in both halves: the path does not move, and the reader still sees it."""
    book = _book(tmp_path)
    svc = _svc("legacy-svc", project_uuid=PROJECT)     # a project, but NO codebook
    _kuri, path = book.file_cloudrun_service(svc, signer=SIGNER, committed_at=NOW)

    assert path == sharded("cloudrun", svc["uuid"])
    assert [s["provider_ref"] for s in book.list_cloudrun_services()] == ["legacy-svc"]
    # ...and it is NOT reachable through the by-project lookups: a record with no codebook has no home
    # under a project, and inventing one would turn a visible gap into a false answer.
    assert book.services_for_project(PROJECT) == []


def test_gaining_a_codebook_moves_the_record_and_retires_the_legacy_twin(tmp_path):
    """The migration case, which must not double-count. Re-filing with a codebook files the new leaf AND
    retires the old one in the same commit — so the old path is gone and the reader returns ONE record."""
    book = _book(tmp_path)
    before = _svc("svc-a", project_uuid=PROJECT)
    _kuri, legacy_path = book.file_cloudrun_service(before, signer=SIGNER, committed_at=NOW)
    assert book._tree.has_path(legacy_path)

    after = _svc("svc-a", project_uuid=PROJECT, code_book=CODE_A, code_channel=11)
    assert after["uuid"] == before["uuid"], "same provider_ref → same record identity"
    _kuri, new_path = book.file_cloudrun_service(after, signer=SIGNER, committed_at=NOW)

    assert new_path == _deployment_path(PROJECT, CODE_A)
    assert not book._tree.has_path(legacy_path), "the legacy twin must be retired, not left to linger"
    listed = book.list_cloudrun_services()
    assert len(listed) == 1 and listed[0]["code_book"] == CODE_A


def test_list_returns_the_union_of_both_placements(tmp_path):
    """A caller must not see a service disappear because it moved — nor lose sight of one that never did."""
    book = _book(tmp_path)
    book.file_cloudrun_service(_svc("placed", project_uuid=PROJECT, code_book=CODE_A),
                               signer=SIGNER, committed_at=NOW)
    book.file_cloudrun_service(_svc("legacy"), signer=SIGNER, committed_at=NOW)
    assert {s["provider_ref"] for s in book.list_cloudrun_services()} == {"placed", "legacy"}
    assert {s["provider_ref"] for s in book.list_cloudrun_services(status="running")} == \
        {"placed", "legacy"}
    assert book.list_cloudrun_services(status="retired") == []


def test_unlinked_services_flags_exactly_the_ones_missing_the_codebook_edge():
    services = [_svc("linked", project_uuid=PROJECT, code_book=CODE_A),
                _svc("no-codebook", project_uuid=PROJECT),
                _svc("nothing-at-all")]
    fl = fleet(services=services)
    assert [s["provider_ref"] for s in fl["unlinked_services"]] == ["no-codebook", "nothing-at-all"]
    # distinct from the attribution class: `orphan_services` says nothing about provenance
    assert [s["provider_ref"] for s in fl["orphan_services"]] == \
        ["linked", "no-codebook", "nothing-at-all"]


def test_builder_omits_the_codebook_key_entirely_when_it_is_absent():
    """Not a null, not an empty string — ABSENT. A missing edge must stay visibly missing so the audit can
    report it, and a falsy-but-present value would sail past a schema that only types the field."""
    svc = _svc("no-codebook", project_uuid=PROJECT)
    assert "code_book" not in svc and "code_channel" not in svc
    with_edge = _svc("has-codebook", project_uuid=PROJECT, code_book=CODE_A, code_channel=11)
    assert with_edge["code_book"] == CODE_A and with_edge["code_channel"] == 11


def test_deployment_path_refuses_a_missing_key():
    for project, code in ((PROJECT, ""), ("", CODE_A), (None, CODE_A)):
        with pytest.raises(ValueError):
            _deployment_path(project, code)


# ---- the identity/placement mismatch (gate finding H1 on #502) ------------------------------------
#
# A record's uuid is `uuid5(provider_ref)`; its placement keys on (project, codebook). One identity can
# therefore address MANY leaves — one per codebook it was ever deployed from — so every write must retire
# the others by IDENTITY, not by the placement it happens to be leaving. These are the cases that proves it.

def _file(book, ref, **kw):
    """Build and FILE a service record, returning it — the write path under test."""
    rec = _svc(ref, **kw)
    book.file_cloudrun_service(rec, signer=SIGNER, committed_at=NOW)
    return rec


def test_redeploying_from_a_DIFFERENT_codebook_leaves_exactly_one_record(tmp_path):
    """Left unretired, the reader returns two records for one service and the audit answers "which
    codebook is running?" with the one that is NOT — a confidently wrong answer, delivered through the
    very mechanism added to make that question answerable."""
    book = _book(tmp_path)
    _file(book, "svc", project_uuid=PROJECT, code_book=CODE_A, endpoint="https://old")
    _file(book, "svc", project_uuid=PROJECT, code_book=CODE_B, endpoint="https://new")

    recs = book.list_cloudrun_services()
    assert len(recs) == 1, f"one service must be one record, got {len(recs)}"
    assert recs[0]["code_book"] == CODE_B and recs[0]["endpoint"] == "https://new"
    assert book.service_for_codebook(PROJECT, CODE_A) is None, "a superseded codebook must not still claim it"
    assert book.service_for_codebook(PROJECT, CODE_B) is not None
    assert len(book.services_for_project(PROJECT)) == 1


def test_a_refile_that_DROPS_the_codebook_retires_the_deployment_leaf(tmp_path):
    """The reverse direction, and the one that hides a RETIREMENT. An ordinary redeploy with no codebook
    files at the legacy path; if the deployment leaf survives it shadows the fresh record and a flip to
    `retired` becomes invisible — the fleet reports a decommissioned service as still running."""
    book = _book(tmp_path)
    _file(book, "svc", project_uuid=PROJECT, code_book=CODE_A, status="running")
    _file(book, "svc", status="retired")

    recs = book.list_cloudrun_services()
    assert len(recs) == 1 and recs[0]["status"] == "retired"
    assert book.list_cloudrun_services(status="retired") != [], "the retirement must be visible"
    assert book.services_for_project(PROJECT) == []


def test_a_service_that_moves_BETWEEN_projects_leaves_no_stray(tmp_path):
    """Why the supersede scan is not scoped to the record's own project: a project-scoped scan cannot see
    a leaf under a DIFFERENT project, and a stray the write path cannot see is a duplicate the reader
    will eventually pick."""
    book = _book(tmp_path)
    _file(book, "svc", project_uuid=OTHER_PROJECT, code_book=CODE_A)
    _file(book, "svc", project_uuid=PROJECT, code_book=CODE_A)

    assert len(book.list_cloudrun_services()) == 1
    assert book.services_for_project(OTHER_PROJECT) == []
    assert len(book.services_for_project(PROJECT)) == 1


def test_an_id_that_would_restructure_the_path_is_REFUSED(tmp_path):
    """Both ids become path segments. A separator nests an extra level and a relative segment writes
    literal `..` parts, filing a record at a path no lookup reconstructs. No traversal escape exists here
    (`normalize_path` does not resolve `..`) — this is well-formedness, and refusing beats filing
    something unfindable."""
    for bad in ("a/b", "..", ".", " book "):
        with pytest.raises(ValueError, match="path segment"):
            _deployment_path(PROJECT, bad)
        with pytest.raises(ValueError, match="path segment"):
            _deployment_path(bad, CODE_A)


def test_a_stray_scan_that_CANNOT_READ_fails_the_write_loudly(tmp_path):
    """The fail-loud contract, pinned. `_deployment_leaves_for` reads every deployment record to find the
    leaves this write must retire — and if that read is allowed to fail quietly, the write retires nothing
    and reports success. The stale leaf then wins the read with nothing looking wrong, and no reader can
    recover it because `list_cloudrun_services` has no tiebreak between two deployment leaves of one uuid.
    The write path is the only defence, so a silent hole in it is unrecoverable.

    This is pinned because the guarded version passes every other test in this file: the docstring saying
    "deliberately unguarded" is not a contract, and the finding it prevents was found in review, not by
    the suite."""
    book = _book(tmp_path)
    _file(book, "svc", project_uuid=PROJECT, code_book=CODE_A, endpoint="https://old")

    def unreadable(*a, **kw):
        raise RuntimeError("a deployment leaf could not be opened")

    book._tree.read_subtree = unreadable
    with pytest.raises(RuntimeError, match="could not be opened"):
        _file(book, "svc", project_uuid=PROJECT, code_book=CODE_B, endpoint="https://new")
