"""The services & applications window — the custodian's whole fleet from cloudrun/ records; a
member's own list from the request book (status + result), with stop as a request."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from physical.commission import commission_cloudrun  # noqa: E402
from physical.fleet import custodian_fleet, fleet_summary, member_services, stop_request  # noqa: E402
from physical.requests import build_request  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402


def _inv(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    return stack.inventory


def test_custodian_fleet_lists_applications_first_with_summary(tmp_path):
    inv = _inv(tmp_path)
    commission_cloudrun(inv, service_kind="worker", signer="op", committed_at="t",
                        provider_ref="drain-1", owner="5A…")
    commission_cloudrun(inv, service_kind="gateway", signer="op", committed_at="t",
                        provider_ref="family-site", ingress="public", owner="5B…",
                        endpoint="https://family-xyz.a.run.app")
    from physical.cloudrun import build_cloudrun_service
    site = build_cloudrun_service("gateway", "family-site", ingress="public",
                                  endpoint="https://family-xyz.a.run.app",
                                  owner="5B…", public_host="family.mnem.com")
    inv.file_cloudrun_service(site, signer="op", committed_at="t")

    fleet = custodian_fleet(inv)
    assert [r["provider_ref"] for r in fleet] == ["family-site", "drain-1"]   # applications first
    s = fleet_summary(fleet)
    # `by_platform` is part of the summary since App Engine support: the platforms cost differently at rest
    # (Cloud Run and App-Engine-standard scale to zero; App-Engine-flex holds a VM), so the panel has to
    # distinguish them. Both services here are Cloud Run.
    assert s == {"total": 2, "by_status": {"running": 2},
                 "by_ingress": {"public": 1, "private": 1}, "applications": 1,
                 "by_platform": {"cloud_run": 2}}
    assert custodian_fleet(inv, status="retired") == []


def test_member_window_shows_their_requests_with_results_and_stop_control(tmp_path):
    inv = _inv(tmp_path)                                   # doubles as the request book (PrincipalBook)
    inv.define_request_type(signer="op", committed_at="t")
    r = build_request("expose_service", "family-site", "5MEMBER", created_at="2026-07-04",
                      params={"service_kind": "gateway", "subdomain": "family", "ingress": "public"})
    inv.file_request(r, signer="op", committed_at="t")
    other = build_request("deploy_service", "their-thing", "5SOMEONE_ELSE", created_at="2026-07-04",
                          params={"service_kind": "worker"})
    inv.file_request(other, signer="op", committed_at="t")

    # fulfilment advances the status AND attaches the result — params survive the advance
    inv.update_request_status(r["uuid"], "done", created_at="2026-07-04", signer="op", committed_at="t",
                              result={"provider_ref": "family-site",
                                      "endpoint": "https://family-xyz.a.run.app",
                                      "public_host": "family.mnem.com"})
    mine = member_services(inv, "5MEMBER")
    assert len(mine) == 1                                   # only THEIR services, not someone else's
    e = mine[0]
    assert e["status"] == "done" and e["result"]["public_host"] == "family.mnem.com"
    assert e["params"]["subdomain"] == "family"             # params preserved across the advance

    # control = a stop REQUEST (the member never touches Cloud Run)
    stop = stop_request("family-site", "5MEMBER", created_at="2026-07-05")
    inv.file_request(stop, signer="op", committed_at="t")
    mine2 = member_services(inv, "5MEMBER")
    assert mine2[0]["kind"] == "stop_service" and mine2[0]["status"] == "pending"


def test_member_window_orders_same_day_run_then_stop_correctly(tmp_path):
    # The review find: list_requests orders by (date, uuid-hash), NOT time — so a same-day
    # run→stop could show the service still running. member_services must sort by created_at.
    inv = _inv(tmp_path)
    inv.define_request_type(signer="op", committed_at="t")
    run = build_request("deploy_service", "svc-x", "5MEMBER", created_at="2026-07-04T09:00:00Z",
                        params={"service_kind": "worker"})
    inv.file_request(run, signer="op", committed_at="t")
    stop = stop_request("svc-x", "5MEMBER", created_at="2026-07-04T18:00:00Z")   # later SAME day
    inv.file_request(stop, signer="op", committed_at="t")
    mine = member_services(inv, "5MEMBER")
    assert len(mine) == 1 and mine[0]["kind"] == "stop_service"   # latest-by-time wins, not by uuid
