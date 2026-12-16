"""`fulfil_publish_application` must not LOSE fields when it re-files the service record.

Publishing commissions the service, then re-files its `cloudrun_service` record to stamp
`public_host`. That second write used to rebuild the record from a hand-written list of fields to
carry forward — and a hand-written list drifts from the constructor every time a field is added.

The fields at risk are precisely the ones the DEPLOY supplies rather than the caller. `commission_cloudrun`
takes a `provision()` return and forwards its extra keys as record fields, because some facts are
"only learned by doing": App Engine's `ae_version` is assigned by gcloud and cannot be known before
the deploy runs. Those keys reach the record through commission and were then thrown away by the
publish rebuild — so `ae_version` is the concrete loss, and it is the identity App Engine actually
stops. Publishing a service to the public tier destroyed the record's ability to name a stoppable
thing.

`fulfil_publish_application` had NO tests, which is how this went unnoticed. These are those tests.
The last one is the one that matters: it asserts a property of the CONSTRUCTOR rather than a list of
field names, so it keeps holding for fields nobody has added yet — the only kind of test that stops
this recurring.

SCOPE NOTE, so a reader is not misled: publish also never SOURCES `project`, `region`, `project_uuid`
or `code_book` — it passes none of them to `commission_cloudrun`, so a published service has no GCP
coordinate and no lineage edge at all. That is a real gap, but it is a gap in what publish supplies,
not in what the rebuild preserves, and it is deliberately not fixed here.
"""
from _invkit import ChainedMnembook, FakeZoneApi, make_book

from physical.cloudrun import build_cloudrun_service
from physical.publish import _REBUILDABLE_FIELDS, CloudflareZone, fulfil_publish_application

NOW = "2026-08-08T00:00:00Z"
APEX = "example.test"


# The shared honest zone (`_invkit.FakeZoneApi`) — publishing's DNS half is not what these tests are
# about (test_publish.py covers it), but the publish path's CNAME write is a `replace`, so the transport
# has to be able to answer the listing that precedes the POST.
_Api = FakeZoneApi


def _inv(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.ensure_cloudrun_type(signer="cust", committed_at=NOW)
    return inv


def _publish(inv, provisioned):
    """Drive one publish. `provisioned` is the deploy's return — the ONLY channel by which
    deploy-discovered fields reach the record on this path."""
    request = {"kind": "publish_application", "uuid": "req-1", "requester": "5Owner",
               "params": {"subdomain": "app", "service_kind": "gateway", "ingress": "public"}}
    return fulfil_publish_application(
        inv, request, deploy=lambda: provisioned, cloudflare=CloudflareZone(_Api(), "zone-1"),
        apex=APEX, signer="cust", committed_at=NOW)


def _published_record(inv):
    recs = inv.list_cloudrun_services()
    assert len(recs) == 1, f"expected exactly one service record, got {len(recs)}"
    return recs[0]


def test_publishing_preserves_the_app_engine_identity(tmp_path):
    """The concrete regression. `ae_version` is assigned by gcloud during the deploy, arrives via the
    provision return, and is the identity App Engine actually stops. The old hand-list did not carry
    it, so publishing erased it."""
    inv = _inv(tmp_path)
    _publish(inv, {"provider_ref": "svc", "endpoint": "https://svc.appspot.com",
                   "platform": "app_engine", "ae_env": "standard", "ae_service": "svc",
                   "ae_version": "20260808t000000"})

    rec = _published_record(inv)
    assert rec["public_host"] == f"app.{APEX}", "the publish did not take effect"
    assert rec["platform"] == "app_engine"
    assert rec["ae_env"] == "standard"
    assert rec["ae_service"] == "svc"
    assert rec["ae_version"] == "20260808t000000"


def test_publishing_still_applies_what_it_is_SUPPOSED_to_change(tmp_path):
    """The counterweight. "Preserve everything" must not become "preserve everything INCLUDING the
    fields publishing exists to change" — a carry-forward that clobbered `public_host` with the
    pre-publish value would pass every preservation test above while doing nothing."""
    inv = _inv(tmp_path)
    out = _publish(inv, {"provider_ref": "svc", "endpoint": "https://svc-xyz.run.app"})

    rec = _published_record(inv)
    assert rec["ingress"] == "public", "publish is the PUBLIC tier"
    assert rec["public_host"] == f"app.{APEX}"
    assert out["public_host"] == f"app.{APEX}"


def test_a_second_publish_does_not_erode_the_record(tmp_path):
    """Idempotency against attrition. Re-publishing must not shed fields a little at a time — the
    failure mode a hand-list produces is silent and cumulative, so the record after two publishes must
    equal the record after one."""
    inv = _inv(tmp_path)
    provisioned = {"provider_ref": "svc", "endpoint": "https://svc.appspot.com",
                   "platform": "app_engine", "ae_env": "standard", "ae_service": "svc",
                   "ae_version": "20260808t000000"}
    _publish(inv, provisioned)
    first = dict(_published_record(inv))

    _publish(inv, provisioned)
    assert _published_record(inv) == first


def test_every_constructor_field_is_carried_including_ones_not_yet_invented(tmp_path):
    """The property that makes this un-rottable. Rather than asserting a list of field names — the very
    thing that drifted — assert the carry set IS the constructor's keyword surface. A field added to
    `build_cloudrun_service` tomorrow is preserved automatically, and reintroducing a hand-written list
    fails here immediately.

    The two positional identity params are excluded because publish passes them explicitly. Derived
    fields (`uuid`, `ytype`, `runtime`, …) are absent because they are not parameters at all — passing
    one would be a TypeError, which is the wall this relies on."""
    import inspect
    params = set(inspect.signature(build_cloudrun_service).parameters)

    assert _REBUILDABLE_FIELDS == params - {"service_kind", "provider_ref"}
    # every field the old hand-list omitted, named so a regression reads as the bug it is
    for lost in ("platform", "ae_env", "ae_service", "ae_version", "project", "region",
                 "project_uuid", "code_book", "code_channel", "commissioned_by", "shared"):
        assert lost in _REBUILDABLE_FIELDS
    # derived fields must NOT be in the carry set — carrying one would raise on the rebuild
    for derived in ("uuid", "ytype", "runtime", "runtime_class"):
        assert derived not in _REBUILDABLE_FIELDS


def test_a_deliberately_set_description_SURVIVES_publishing(tmp_path):
    """`description` looks like a staleness trap — it defaults to "<provider> <kind> (<ingress>): <ref>",
    so carrying it across a rewrite that changes `ingress` seems wrong. It is not: publish commissions
    with `ingress="public"`, so the record being carried already reads public. The real risk runs the
    other way, and excluding the field to "regenerate" it is what loses an operator's own text."""
    inv = _inv(tmp_path)
    _publish(inv, {"provider_ref": "svc", "endpoint": "https://svc-xyz.run.app",
                   "description": "the intake gateway for mnembyte"})

    rec = _published_record(inv)
    assert rec["description"] == "the intake gateway for mnembyte"
    assert rec["ingress"] == "public"
