"""expose_service fulfilment (the graduated publish_application, naming §4) — deploy + record +
subdomain, every param re-checked at the decision, the book carrying both endpoints."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from physical.publish import CloudflareZone, fulfil_publish_application  # noqa: E402
from physical.requests import build_request  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402


def _inv(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    return stack.inventory


def _cf(calls):
    """A Cloudflare double that answers each call in the SHAPE the real API uses.

    It returned `{"result": {...}}` to everything, including the record LISTING — where the real endpoint
    returns a list of rows plus `result_info` paging. `CloudflareZone` refuses a non-list `result` rather
    than reading it as an empty zone, because a replace is delete-then-create and an unreadable listing
    would delete an arbitrary subset of incumbents it never saw. So the guard fired correctly and the
    double was the thing that was wrong.

    A stand-in that answers one shape to every question is the same defect twice over this week: it makes
    the test pass while describing an API nobody serves, and here it made a real data-loss guard look like
    a bug."""
    def api(method, path, payload):
        calls.append((method, path, payload))
        if method == "GET" and "dns_records" in path:
            return {"result": [], "result_info": {"page": 1, "total_pages": 1}}
        return {"result": {"id": "dnsrec-1"}}
    return CloudflareZone(api, zone_id="zone-42")


def test_publish_deploys_maps_and_records_both_endpoints(tmp_path):
    inv = _inv(tmp_path)
    req = build_request("expose_service", "family-site", "5Member…", created_at="2026-07-04",
                        params={"service_kind": "gateway", "subdomain": "family",
                                "state_book": "SITEBOOK", "ingress": "public"})
    calls, deployed = [], []
    out = fulfil_publish_application(
        inv, req,
        deploy=lambda: (deployed.append(1), {"provider_ref": "family-site",
                                             "endpoint": "https://family-site-xyz.a.run.app"})[1],
        cloudflare=_cf(calls), apex="mnem.com", signer="op", committed_at="t")
    assert deployed == [1]
    assert out == {"provider_ref": "family-site", "endpoint": "https://family-site-xyz.a.run.app",
                   "public_host": "family.mnem.com"}
    # the CNAME went to the zone, name = the subdomain, target = the run host (no scheme).
    # SELECTED, not indexed: a replace LISTS the name's incumbents before it creates, so the create is not
    # calls[0] and pinning it there would break again the next time the write grows a pre-flight.
    creates = [c for c in calls if c[0] == "POST"]
    assert len(creates) == 1, f"expected exactly one create, got {[c[:2] for c in calls]}"
    method, path, payload = creates[0]
    assert (method, path) == ("POST", "/zones/zone-42/dns_records")
    assert payload["name"] == "family" and payload["content"] == "family-site-xyz.a.run.app"
    # the book carries the whole story: one record (superseded in place), public tier, both endpoints
    recs = inv.list_cloudrun_services()
    assert len(recs) == 1
    rec = recs[0]
    assert rec["public_host"] == "family.mnem.com" and rec["ingress"] == "public"
    assert rec["owner"] == "5Member…" and rec["request"] == req["uuid"]
    assert rec["state_book"] == "SITEBOOK"


def test_publish_rechecks_every_param_at_the_decision(tmp_path):
    inv = _inv(tmp_path)
    ok = {"service_kind": "gateway", "subdomain": "family", "ingress": "public"}
    cf = _cf([])
    dep = lambda: "x"  # noqa: E731
    r = build_request("expose_service", "s", "5M", created_at="2026-07-04",
                      params={**ok, "subdomain": "Family.Bad!"})
    with pytest.raises(ValueError):
        fulfil_publish_application(inv, r, deploy=dep, cloudflare=cf, apex="mnem.com",
                                   signer="op", committed_at="t")
    r = build_request("expose_service", "s", "5M", created_at="2026-07-04",
                      params={**ok, "ingress": "private"})
    with pytest.raises(ValueError):                       # a private publish is a contradiction
        fulfil_publish_application(inv, r, deploy=dep, cloudflare=cf, apex="mnem.com",
                                   signer="op", committed_at="t")
    r = build_request("deploy_service", "s", "5M", created_at="2026-07-04", params=ok)
    with pytest.raises(ValueError):                       # wrong kind never fulfils here
        fulfil_publish_application(inv, r, deploy=dep, cloudflare=cf, apex="mnem.com",
                                   signer="op", committed_at="t")


def test_publish_refuses_a_service_with_no_endpoint(tmp_path):
    # The review find: a bare provider_ref (no endpoint) would CNAME a subdomain to nothing.
    import pytest
    inv = _inv(tmp_path)
    req = build_request("expose_service", "s", "5M", created_at="2026-07-04",
                        params={"service_kind": "gateway", "subdomain": "s", "ingress": "public"})
    with pytest.raises(ValueError, match="no endpoint"):
        fulfil_publish_application(inv, req, deploy=lambda: "bare-ref-no-endpoint",
                                   cloudflare=_cf([]), apex="mnem.com", signer="op", committed_at="t")
