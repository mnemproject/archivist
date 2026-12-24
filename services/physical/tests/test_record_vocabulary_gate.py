"""THE FILE-TIME HALF — `put_asset` enforces a record type's closed vocabularies, not just its builder.

The defect this pins is #506, generalized. `x:enum` is an extension keyword jsonschema IGNORES, so
`validate_yobj(strict=True, require_schema=True)` closes a record's SHAPE and is blind to its VALUES.
Enforcement therefore lived only inside the builders, and every record that reached a book by any other
route — a hand-built dict, a record carried forward from an older write — walked straight past it. On
`domain_mapping.tier` that cost the permanence gate AND released a held apex; PR #513's answer was ONE
checker consulted at build and at file. `content.record_vocab` is the general form of that answer, and
these tests are the property that did not exist before it: EVERY test below that expects a refusal from
`put_asset` FAILS against pre-fix code, because pre-fix `put_asset` files the record happily.

The other half of the property is that this gates WRITES and not READS — a record already in a book with
an out-of-vocabulary kind must stay readable, or the fix would make live books unopenable.
"""
import pytest

from content.factory import make_yobj
from content.service import build_service

from physical.commission import decommission
from physical.cloudrun import build_cloudrun_service
from physical.service_config import build_service_config

from _invkit import ChainedMnembook, FakeMnembook, make_book

DEVICE = "mnem://INV/objects/devices/aa/bb/host-1.yobj"
NOW = "2026-08-10T00:00:00Z"


def _drifted_service(kind="Validator"):
    """A schema-VALID service record carrying an out-of-vocabulary `service_kind` — the shape a hand-built
    dict (or a pre-fix build) produces. `service_kind` is typed `string`, so the strict validation has
    nothing to say about it; only the vocabulary checker does."""
    return {**build_service("validator", runs_on=DEVICE, name="node-1"), "service_kind": kind}


def test_a_valid_service_still_files(tmp_path):
    b = make_book(tmp_path / "c")
    b.put_asset("validator-1", build_service("validator", runs_on=DEVICE, name="validator-1"), signer="c")
    assert b.get_asset("validator-1")["service_kind"] == "validator"


def test_the_three_new_roles_FILE(tmp_path):
    """Not just build — reach the book. The audit found these running; the vocabulary has to let the
    inventory say so."""
    b = make_book(tmp_path / "c")
    for kind in ("toolbox", "chain-relay", "custodian-signer"):
        b.put_asset(kind, build_service(kind, runs_on=DEVICE, name=kind), signer="c")
        assert b.get_asset(kind)["service_kind"] == kind


def test_a_bogus_service_kind_is_REFUSED_AT_FILE_TIME(tmp_path):
    """The new property. Pre-fix this record files: the builder was never involved, and strict validation
    cannot see an x:enum. Rejected BEFORE sealing — nothing on the channel, no root_kuri, asset absent."""
    mb = FakeMnembook()
    b = make_book(tmp_path / "c", channel_id=5, mnembook=mb)
    with pytest.raises(ValueError, match="service_kind"):
        b.put_asset("svc-1", _drifted_service(), signer="c")
    assert mb.arikuris == {} and b.root_kuri is None
    with pytest.raises(KeyError):
        b.get_asset("svc-1")


def test_a_bogus_status_is_refused_at_file_time_too(tmp_path):
    b = make_book(tmp_path / "c")
    bad = {**build_service("index", runs_on=DEVICE, name="idx"), "status": "Active"}
    with pytest.raises(ValueError, match="status"):
        b.put_asset("idx", bad, signer="c")


def test_a_bogus_service_kind_is_refused_at_BUILD_time(tmp_path):
    """The other moment, from the same checker — so the two cannot drift."""
    with pytest.raises(ValueError, match="service_kind"):
        build_service("notakind")


def test_an_ALREADY_FILED_out_of_vocabulary_record_STAYS_READABLE(tmp_path):
    """Writes are gated; reads are not. A record filed by a build that predates the wall must not become
    unreadable — that would turn a data-integrity fix into data loss. Simulated by suppressing the hook
    for the one write that files it (exactly what an older build did), then reading with the hook live."""
    b = make_book(tmp_path / "c")
    import content.record_vocab as rv
    original = rv.check_record_vocabulary
    rv.check_record_vocabulary = lambda _yobj: None          # a pre-fix build files the drifted record
    try:
        b.put_asset("svc-1", _drifted_service(), signer="c")
    finally:
        rv.check_record_vocabulary = original

    assert b.get_asset("svc-1")["service_kind"] == "Validator"       # read: works
    assert "svc-1" in b.assets_by_folder()["services"]               # list/census: works
    # …but re-writing it is refused — the gate is on the write, and only on the write
    with pytest.raises(ValueError, match="service_kind"):
        b.put_asset("svc-1", _drifted_service(), signer="c")


# ---- the decommission path: a wall must not fire AFTER the irreversible step ---------------------------

def _service_book(tmp_path):
    book = make_book(tmp_path / "c", mnembook=ChainedMnembook())
    book.put_asset("relay-1", build_service("chain-relay", runs_on=DEVICE, name="relay-1"), signer="c")
    book.anchor(signer="c", committed_at=NOW)
    return book


def test_decommission_TEARS_DOWN_AND_RECORDS(tmp_path):
    """The end-to-end pair. `decommission` runs the teardown and only then files the record with its
    type's terminal status — and `retired` IS that word, everywhere else in the repo. Before `retired`
    was in the service vocabulary this raised AFTER the delete: resource gone, book still `active`,
    nothing recorded — the exact state the #437 ordering exists to prevent, reached through the wall."""
    book = _service_book(tmp_path)
    torn: list = []
    record = decommission(book, "relay-1", status="retired", signer="c", committed_at=NOW,
                          teardown=lambda rec: torn.append(rec["name"]))
    assert torn == ["relay-1"]                                  # the cloud resource went away
    assert record["status"] == "retired"
    assert book.get_asset("relay-1")["status"] == "retired"     # …AND the book says so


def test_decommission_REFUSES_AN_UNFILEABLE_STATUS_BEFORE_TEARING_ANYTHING_DOWN(tmp_path):
    """A refusal is only containment if it fires before the thing it refuses. Teardown-before-file is
    right for a teardown that FAILS; it is wrong for a write we can already know will be refused. So the
    would-be record meets its type's vocabulary while the resource is still up."""
    book = _service_book(tmp_path)
    torn: list = []
    with pytest.raises(ValueError, match="status"):
        decommission(book, "relay-1", status="decommissioned", signer="c", committed_at=NOW,
                     teardown=lambda rec: torn.append(rec["name"]))
    assert torn == []                                           # nothing deleted
    assert book.get_asset("relay-1")["status"] == "active"      # nothing written


def test_decommission_is_unaffected_for_a_type_with_no_vocabulary(tmp_path):
    """The early check is the file's own check run early, so it can never refuse what the file would have
    accepted — an unregistered type sees no change at all."""
    from content.storage import build_storage
    book = make_book(tmp_path / "c", mnembook=ChainedMnembook())
    book.put_asset("disk-1", build_storage("harddisk", serial_number="SN1", name="disk-1"), signer="c")
    book.anchor(signer="c", committed_at=NOW)
    rec = decommission(book, "disk-1", status="decommissioned", signer="c", committed_at=NOW)
    assert rec["status"] == "decommissioned"


# ---- the two sibling types that carry the SAME vocabulary ---------------------------------------------

def test_cloudrun_service_is_walled_at_FILE_time_too(tmp_path):
    """`cloudrun_service` imports `SERVICE_KINDS` and kept its own second copy of the rule, builder-only.
    It matters more than `/ytypes/service/` itself: `footprint` maps these records into the `services`
    folder, so most of what the audit calls a service is this type."""
    book = make_book(tmp_path / "c", mnembook=ChainedMnembook())
    book.define_cloudrun_type(signer="c", committed_at=NOW)
    good = build_cloudrun_service("chain-relay", "svc-a", ingress="public")
    book.file_cloudrun_service(good, signer="c", committed_at=NOW)          # a new role reaches the book
    assert [r["service_kind"] for r in book.list_cloudrun_services()] == ["chain-relay"]

    for field, drift in (("service_kind", "Validator"), ("status", "Retired"), ("ingress", "Public")):
        with pytest.raises(ValueError, match=field):
            book.file_cloudrun_service({**good, field: drift}, signer="c", committed_at=NOW)
    assert [r["service_kind"] for r in book.list_cloudrun_services()] == ["chain-relay"]   # nothing landed


def test_service_config_is_walled_at_FILE_time_too(tmp_path):
    """`service_config` declares `inherits_from: ["/ytypes/service/"]`, so its vocabulary IS service's —
    it now runs service's checker rather than a third copy of the same two tuples."""
    book = make_book(tmp_path / "c", mnembook=ChainedMnembook())
    book.define_service_config_type(signer="c", committed_at=NOW)
    good = build_service_config("toolbox", config={"rpc": "wss://x"}, name="tb", endpoint="1.2.3.4:80")
    book.file_service_config(good, signer="c", committed_at=NOW)
    assert [r["service_kind"] for r in book.list_service_configs()] == ["toolbox"]

    with pytest.raises(ValueError, match="service_kind"):
        book.file_service_config({**good, "service_kind": "Validator"}, signer="c", committed_at=NOW)
    assert [r["service_kind"] for r in book.list_service_configs()] == ["toolbox"]


def test_the_builders_of_all_three_types_run_the_SAME_tables(tmp_path):
    """No second copy of the rule survives: each builder refuses through the checker its filer runs."""
    with pytest.raises(ValueError, match="service_kind"):
        build_service("notakind")
    with pytest.raises(ValueError, match="service_kind"):
        build_cloudrun_service("notakind", "svc-a")
    with pytest.raises(ValueError, match="service_kind"):
        build_service_config("notakind", config={"rpc": "x"}, name="n", endpoint="e")
    # …and the widened vocabulary reaches all three, from the one tuple
    for kind in ("toolbox", "chain-relay", "custodian-signer"):
        assert build_service(kind)["service_kind"] == kind
        assert build_cloudrun_service(kind, "svc-a")["service_kind"] == kind
        assert build_service_config(kind, config={"rpc": "x"}, name="n",
                                    endpoint="e")["service_kind"] == kind


def test_the_wedge_escape_is_ALL_OR_NOTHING(tmp_path):
    """A drifted record is NOT stuck (the leaf is keyed by asset id, so a corrected record supersedes in
    place) — but every drifted field must be corrected in the SAME write. The obvious operator move, fix
    one field and re-file, never terminates; this is the property to know before meeting one."""
    book = make_book(tmp_path / "c", mnembook=ChainedMnembook())
    import content.record_vocab as rv
    original = rv.check_record_vocabulary
    rv.check_record_vocabulary = lambda _yobj: None
    try:                                                          # a pre-fix build files it doubly drifted
        book.put_asset("svc-1", {**build_service("validator", name="svc-1"),
                                 "service_kind": "mnem-toolbox", "status": "Retired"}, signer="c")
    finally:
        rv.check_record_vocabulary = original

    drifted = book.get_asset("svc-1")
    with pytest.raises(ValueError, match="status"):               # kind fixed, status still drifted
        book.put_asset("svc-1", {**drifted, "service_kind": "toolbox"}, signer="c")
    with pytest.raises(ValueError, match="service_kind"):         # status fixed, kind still drifted
        book.put_asset("svc-1", {**drifted, "status": "retired"}, signer="c")
    book.put_asset("svc-1", {**drifted, "service_kind": "toolbox", "status": "retired"}, signer="c")
    assert book.get_asset("svc-1")["service_kind"] == "toolbox"   # both together: it supersedes in place


def test_a_ytype_with_NO_declared_vocabulary_is_UNAFFECTED(tmp_path):
    """The hook is general but opt-in, so it changes nothing for the six other infra folders until each is
    registered deliberately. This is the remaining hole, stated as a test rather than left implicit:
    `device_kind` has the identical build-only enforcement and this file path does not close it."""
    b = make_book(tmp_path / "c")
    drifted = {**make_yobj("device", device_kind="compute_host", name="host-1"),
               "device_kind": "notakind"}    # the builder refuses this; the FILE path has nothing to say
    b.put_asset("dev-1", drifted, signer="c")
    assert b.get_asset("dev-1")["device_kind"] == "notakind"


# ---- the ORDERING, extracted: `retire_with_teardown` is what both retirement paths now call ------------

def test_retire_with_teardown_checks_then_tears_down_then_files():
    """The three rules `decommission` carried, stated once and asserted as ONE ordered log — a test on the
    return value cannot tell a teardown-then-file from a file-then-teardown, which is the whole of #437."""
    from physical.commission import retire_with_teardown

    log = []
    retire_with_teardown({"ytype": "/ytypes/service/", "name": "relay-1", "status": "active"},
                         status="retired", check=lambda r: log.append(("check", r["status"])),
                         teardown=lambda r: log.append(("teardown", r["status"])),
                         file=lambda r: log.append(("file", r["status"])))
    assert log == [("check", "retired"), ("teardown", "retired"), ("file", "retired")]


def test_retire_with_teardown_uses_the_CALLERS_checker_not_the_registry():
    """THE SEAM, and why it is one. `content.record_vocab`'s registry holds only the ytypes that opted in;
    `cloudrun_service` deliberately is not one of them (its own filer names `check_cloudrun_record`
    directly, which is that module's documented shape for a typed filer). Defaulting both callers to the
    registry lookup would have left `bootstrap.app_decommission`'s up-front check finding nothing — a guard
    that is wired, green, and inert, which is the exact failure this pass exists to stop."""
    from physical.commission import retire_with_teardown

    def refuse(record):
        raise ValueError(f"ingress={record.get('ingress')!r} not allowed")

    torn = []
    with pytest.raises(ValueError, match="ingress"):
        retire_with_teardown({"ytype": "/ytypes/cloudrun_service/", "ingress": "Public"},
                             status="retired", check=refuse,
                             teardown=lambda r: torn.append(r), file=lambda r: torn.append(r))
    assert torn == []               # the refusal fired while the resource was still up


def test_retire_with_teardown_never_anchors_of_its_own_accord():
    """Anchoring is the write path's, not the ordering's: `decommission` anchors explicitly and
    `file_cloudrun_service` anchors itself. A core that anchored would double-commit on one path."""
    from physical.commission import retire_with_teardown

    calls = []
    retire_with_teardown({"ytype": "/ytypes/service/", "name": "relay-1"}, status="retired",
                         check=lambda r: None, file=lambda r: calls.append("file"))
    # The `file` seam is the ONLY thing called. `decommission` adds its own anchor inside that seam and
    # `file_cloudrun_service` anchors itself, so a core that anchored would double-commit on one of them.
    assert calls == ["file"]


def test_retire_with_teardown_infers_dry_run_from_the_teardown():
    from physical.commission import retire_with_teardown

    seen = []

    def dry(record):
        seen.append(record)
        return {"argvs": [], "dry_run": True}
    dry.dry_run = True

    record, filed = retire_with_teardown({"ytype": "/ytypes/service/", "name": "relay-1"},
                                         status="retired", check=lambda r: None, teardown=dry,
                                         file=lambda r: seen.append("FILED"))
    assert filed is False and record["status"] == "retired"
    assert seen == [record], "the plan came back; nothing was filed"


def test_a_new_service_record_must_name_its_platform_but_an_old_one_may_not():
    """#534: optional when FILED (records from before the field must stay re-fileable), required when BUILT, and the
    refusal names the field instead of a KeyError out of the runtime derivation."""
    from physical.cloudrun import check_cloudrun_record

    with pytest.raises(ValueError, match="platform must be one of"):
        build_cloudrun_service("other", "projects/p/services/s", platform=None)
    old = build_cloudrun_service("other", "projects/p/services/s")
    old.pop("platform")
    check_cloudrun_record(old)
