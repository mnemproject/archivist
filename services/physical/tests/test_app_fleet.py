"""The fleet view — the custodian's inventory organized by application, with durability classification.
System apps (operator, arann) own the core infra; operator apps own ephemeral infra; the media server is
core (non-losable), the index derived, app runtimes ephemeral."""
from physical.app_fleet import (CORE, DERIVED, EPHEMERAL, app_footprint, durability_of, fleet,
                                is_system_app)
from physical.app_registry import app_uuid, build_application, build_book_registration
from physical.infra import PLATFORM
from physical.cloudrun import build_cloudrun_service


def _svc(kind, ref, **kw):
    return build_cloudrun_service(kind, ref, ingress="public", **kw)


def test_durability_defaults_by_kind_and_explicit_override():
    assert durability_of(_svc("media", "m", commissioned_by=PLATFORM)) == CORE
    assert durability_of(_svc("index", "i", commissioned_by=PLATFORM)) == DERIVED
    assert durability_of(_svc("worker", "loops-rt", commissioned_by="loops")) == EPHEMERAL
    assert durability_of(_svc("worker", "special", commissioned_by="x", durability=CORE)) == CORE


def test_system_vs_operator_apps():
    assert is_system_app("operator") and is_system_app("arann") and is_system_app(PLATFORM)
    assert not is_system_app("loops")


def _fixture():
    applications = [build_application("loops", "loops", kind="platform")]
    regs = [build_book_registration("b-op", 1, "operator"),
            build_book_registration("b-req", 4, "arann"),
            build_book_registration("loops-code", 11, "loops", purpose="code"),
            build_book_registration("loops-data", 12, "loops", purpose="data")]
    services = [_svc("media", "media-svc", commissioned_by=PLATFORM, shared=True),
                _svc("index", "index-svc", commissioned_by=PLATFORM, shared=True),
                _svc("worker", "loops-testnet", commissioned_by="loops", shared=False)]
    return applications, regs, services


def test_app_footprint_rolls_up_books_services_durability():
    applications, regs, services = _fixture()
    fp = app_footprint("loops", applications=applications, book_registrations=regs, services=services)
    assert fp["app_uuid"] == app_uuid("loops") and not fp["system"]
    assert {b["book_uuid"] for b in fp["books"]} == {"loops-code", "loops-data"}
    assert [s["provider_ref"] for s in fp["services"]] == ["loops-testnet"]
    assert fp["durability"] == {CORE: 0, DERIVED: 0, EPHEMERAL: 1}   # loops' runtime is ephemeral


def test_platform_core_infra_rolls_up_under_arann():
    applications, regs, services = _fixture()
    arann = app_footprint("arann", applications=applications, book_registrations=regs, services=services)
    refs = {s["provider_ref"] for s in arann["services"]}
    assert refs == {"media-svc", "index-svc"}                       # the shared core infra
    assert arann["durability"] == {CORE: 1, DERIVED: 1, EPHEMERAL: 0}  # media=core, index=derived
    assert arann["system"]


def test_fleet_partitions_system_and_operator_and_surfaces_core():
    applications, regs, services = _fixture()
    fl = fleet(applications=applications, book_registrations=regs, services=services)
    assert "loops" in fl["operator_apps"]
    assert "operator" in fl["system_apps"] and "arann" in fl["system_apps"]
    assert [s["provider_ref"] for s in fl["shared_core"]] == ["media-svc"]   # the non-losable store-of-record
    # every app that appears anywhere gets a footprint
    assert set(fl["apps"]) >= {"operator", "arann", "loops"}


def test_fleet_flags_orphan_service_and_unattributed_book():
    applications, regs, services = _fixture()
    services.append(_svc("gateway", "mystery-svc"))                 # no commissioned_by, not shared
    regs.append(build_book_registration("ghost", 99, "ghost-app"))  # app_id with no application record
    fl = fleet(applications=applications, book_registrations=regs, services=services)
    assert [s["provider_ref"] for s in fl["orphan_services"]] == ["mystery-svc"]
    assert [r["book_uuid"] for r in fl["unattributed_books"]] == ["ghost"]


def test_fleet_attributes_a_projectless_book_to_its_namespace_not_unattributed():
    """NS2b: a book in a namespace with NO project belongs to its namespace — operator-status and the build panel
    read `unattributed_books` as a problem, so it must not land there."""
    applications, regs, services = _fixture()
    regs.append(build_book_registration("entities", 40, None, purpose="data", namespace_channel=7, role="volume"))
    regs.append(build_book_registration("ghost", 99, "ghost-app"))
    fl = fleet(applications=applications, book_registrations=regs, services=services)
    assert [r["book_uuid"] for r in fl["unattributed_books"]] == ["ghost"]
    assert [r["book_uuid"] for r in fl["namespace_books"][7]] == ["entities"]
    assert None not in fl["apps"]


def test_fleet_attributes_a_native_project_kind_application():
    # An installed app is a project(kind=application) — a NATIVE `project` record (project_id, no app_id),
    # not a legacy `application` record. Fleet must key on project_id_of so its books are ATTRIBUTED (not
    # falsely flagged unattributed) and it gets a footprint. (Regression: fleet used to key on a.get("app_id"),
    # which a project record lacks, so every new-way install's books were reported as orphans.)
    from physical.app_registry import build_project
    applications = [build_project("loops", "loops", kind="application")]   # project_id="loops", NO app_id
    regs = [build_book_registration("loops-code", 11, "loops", purpose="code"),
            build_book_registration("loops-data", 12, "loops", purpose="data")]
    fl = fleet(applications=applications, book_registrations=regs, services=[])
    assert "loops" in fl["apps"] and fl["apps"]["loops"]["application"] is not None
    assert fl["unattributed_books"] == []
    assert {r["book_uuid"] for r in fl["apps"]["loops"]["books"]} == {"loops-code", "loops-data"}
