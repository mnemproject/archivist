"""service_health — the custodian loop's per-service liveness record + its per-app / fleet rollup (worst-wins)."""
import pytest

from _invkit import ChainedMnembook, make_book

from physical.app_fleet import app_footprint, fleet
from physical.app_registry import build_application, build_book_registration
from physical.cloudrun import build_cloudrun_service
from physical.infra import PLATFORM
from physical.service_health import (DOWN, UNKNOWN, UP, build_service_health, worst)

NOW = "2026-07-08T00:00:00Z"


def _svc(kind, ref, **kw):
    return build_cloudrun_service(kind, ref, ingress="public", **kw)


def test_build_and_worst():
    h = build_service_health("svc-1", UP, checked_at=NOW, app_id="loops")
    assert h["provider_ref"] == "svc-1" and h["status"] == UP
    with pytest.raises(ValueError):
        build_service_health("svc-1", "exploded", checked_at=NOW)
    assert worst([UP, UP]) == UP
    assert worst([UP, DOWN, "degraded"]) == DOWN
    assert worst([]) == UP                                    # nothing unhealthy


def test_health_record_supersedes(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.define_service_health_type(signer="c", committed_at=NOW)
    inv.file_service_health(build_service_health("svc-1", UP, checked_at=NOW), signer="c", committed_at=NOW)
    inv.file_service_health(build_service_health("svc-1", DOWN, checked_at="2026-07-08T01:00:00Z"),
                            signer="c", committed_at=NOW)
    (h,) = inv.list_service_health()                          # one record per provider_ref (superseded)
    assert h["status"] == DOWN


def test_fleet_rolls_health_up_per_app_and_fleet_wide():
    applications = [build_application("loops", "loops", kind="platform")]
    regs = [build_book_registration("loops-data", 12, "loops")]
    services = [_svc("media", "media-svc", commissioned_by=PLATFORM, shared=True),
                _svc("worker", "loops-rt", commissioned_by="loops")]
    health = [build_service_health("media-svc", UP, checked_at=NOW),
              build_service_health("loops-rt", DOWN, checked_at=NOW)]

    loops = app_footprint("loops", applications=applications, book_registrations=regs,
                          services=services, health=health)
    assert loops["services"][0]["health"] == DOWN and loops["health"] == DOWN   # loops runtime is down

    fl = fleet(applications=applications, book_registrations=regs, services=services, health=health)
    assert fl["apps"]["loops"]["health"] == DOWN
    assert fl["apps"]["arann"]["health"] == UP                # media is up
    assert fl["health"] == DOWN                               # worst across the fleet


def test_unprobed_service_is_unknown():
    services = [_svc("worker", "loops-rt", commissioned_by="loops")]
    fp = app_footprint("loops", services=services, health=[])   # no health records
    assert fp["services"][0]["health"] == UNKNOWN and fp["health"] == UNKNOWN
