"""`physical.dns_reconcile` — the book's `domain_mapping` records against the LIVE DNS under one apex.

The claims pinned here, in the order they matter:

  1. **an unrecorded live CNAME IS the finding** — the case mnem-cloud's apex-keyed corpus cannot
     produce, driven with the apex demonstrably held and other hosts under it correctly mapped;
  2. the completeness identity, checked arithmetically rather than believed:
     `internal + external + marks + unattributed = every live service host under the apex`;
  3. `closed` is TRI-STATE, and `None` (nothing discovered) never renders as an all-clear;
  4. matching is on the mapping's `host` and NOT on `footprint.record_matches_id` — a mapping's
     `resource_id` is what its host POINTS AT, so on a CNAME surface that helper produces a guaranteed
     false match: the target host would report as recorded because something pointed at it;
  5. only CNAME/A/AAAA are reconciled; MX/TXT/other are categorized and never turned into findings;
  6. one host is one finding, whatever number of records address it;
  7. the two directions of drift — an active mapping with no live host (`stale`) and a RETIRED mapping
     whose host is still up (`retired_but_live`, the teardown that did not finish);
  8. a mark disposes of a host, an EXPIRED one stops doing so and the report says why, and a mark scoped
     to a different apex silences nothing — including the uuid5 separation that lets one record type
     serve both the cloud and the DNS surface at once;
  9. a book side with ZERO mappings is a COVERAGE GAP, not an apex-wide finding.
"""
import pytest

from physical.domain_mapping import build_domain_mapping
from physical.externally_managed import build_externally_managed
from physical.dns_reconcile import (DNS_HOST_KIND, DNS_PROVIDER, categorize, dns_coverage_gaps,
                                    reconcile_dns)

APEX = "acme.net"
NOW = "2026-08-08T00:00:00Z"
LATER = "2026-08-09T00:00:00Z"
CUSTODIAN = "5Custodian0000000000000000000000000000000000000000"


def _cname(host, target="svc-a.run.app"):
    return {"id": f"dns-{host}", "type": "CNAME", "name": host, "content": target, "proxied": True}


def _mapping(host, resource_id="svc-a", *, external=None, status="active", tier="testnet"):
    return build_domain_mapping(host, resource_id, APEX, tier=tier, status=status,
                                managed_externally=external)


def _mark(host, *, project=APEX, provider=DNS_PROVIDER, kind=DNS_HOST_KIND, expires_at=None):
    return build_externally_managed(kind, host, project=project, provider=provider,
                                    reason="the tenant's own marketing site, hosted by their agency",
                                    marked_by=CUSTODIAN, marked_at=NOW, expires_at=expires_at)


def _ids(entries):
    return sorted(str(e["id"]) for e in entries)


# ---- (1) the finding the apex-keyed corpus cannot produce ---------------------------------------------

def test_an_unrecorded_live_cname_IS_a_finding_under_an_apex_the_custodian_holds():
    """THE case. mnem-cloud's `_hosted_corpus` builds its match set from held APEXES, so a live CNAME
    under a held apex classifies `hosted_here` the moment the apex is held — which makes this finding
    unreachable by construction. The corpus here is per-HOST, so a host the book does not name is a
    finding no matter whose apex it sits under.

    The fixture is deliberately the hard version: the apex is held and OTHER hosts under it are correctly
    mapped, so nothing about `ghost` is suspicious except that no record names it."""
    report = reconcile_dns([_cname("app.acme.net"), _cname("api.acme.net"), _cname("ghost.acme.net")],
                           [_mapping("app.acme.net"), _mapping("api.acme.net", "svc-b")], apex=APEX)
    assert _ids(report.unfiled) == ["ghost.acme.net"]
    assert _ids(report.filed) == ["api.acme.net", "app.acme.net"]
    assert report.completeness["closed"] is False
    assert not report.is_clean and any("UNFILED" in r for r in report.why_not_clean)


def test_a_fully_recorded_apex_closes():
    """The complement, or the finding above proves only that this reconcile finds everything."""
    report = reconcile_dns([_cname("app.acme.net")], [_mapping("app.acme.net")], apex=APEX)
    assert report.unfiled == [] and report.completeness["closed"] is True
    assert report.is_clean and "CLOSED" in report.completeness["statement"]


# ---- (2)/(3) the identity and its tri-state ------------------------------------------------------------

def test_the_completeness_identity_accounts_for_every_live_host():
    """`internal + external + marks + unattributed + unrecorded = every live service host`. The
    right-hand side is counted HERE, from the fixture, not read back out of the report — a test that
    parametrized over the module's own total would only prove the code agrees with itself."""
    rows = [_cname(h) for h in ("app.acme.net", "api.acme.net", "shop.acme.net", "blog.acme.net",
                                "ghost.acme.net")]
    report = reconcile_dns(rows,
                           [_mapping("app.acme.net"), _mapping("api.acme.net", "svc-b"),
                            _mapping("shop.acme.net", "their-shop", external=True)],
                           marks=[_mark("blog.acme.net")], apex=APEX)
    c = report.completeness
    assert c["internal_mappings"] == 2
    assert c["external_mappings"] == 1
    assert c["externally_managed"] == 1
    assert c["unattributed"] == []
    assert [u["id"] for u in c["unexplained"]] == ["ghost.acme.net"]
    assert (c["internal_mappings"] + c["external_mappings"] + c["externally_managed"]
            + len(c["unattributed"]) + len(c["unexplained"])) == 5 == c["discovered_hosts"]


def test_an_externally_managed_mapping_is_a_RECORD_and_closes_the_surface():
    """`managed_externally=True` is a CLAIM with an author, never an absence — so a surface made entirely
    of hosts the custodian disclaims is a CLOSED one, and the statement counts them in their own term
    rather than folding them into the custodian's."""
    report = reconcile_dns([_cname("shop.acme.net")],
                           [_mapping("shop.acme.net", "their-shop", external=True)], apex=APEX)
    assert report.unfiled == [] and report.completeness["closed"] is True
    assert report.completeness["external_mappings"] == 1
    assert report.completeness["internal_mappings"] == 0


def test_nothing_discovered_STATES_NO_COMPLETENESS_and_is_not_a_clean_bill():
    """The tri-state's third state, and the single most important property on this surface: an empty
    listing and a failed one are indistinguishable from here. `closed` must be None — not False (which
    would read as a finding nobody can act on) and above all not True.

    MUTATION CAUGHT: returning False instead of None here still fails, because the assertion is on the
    identity of None rather than on its falsiness."""
    report = reconcile_dns([], [], apex=APEX)
    assert report.completeness["closed"] is None
    assert "UNSTATED" in report.completeness["statement"]
    assert not report.is_clean, "an unestablished surface is never a clean bill"
    assert report.why_not_clean == [], "…and it is not a FINDING either — nothing is wrong"


def test_an_apexless_reconcile_refuses():
    with pytest.raises(ValueError, match="apex"):
        reconcile_dns([_cname("app.acme.net")], [], apex="")


# ---- (4) matching is on the host ----------------------------------------------------------------------

def test_a_mapping_claims_its_HOST_and_never_the_target_it_points_at():
    """`footprint.record_matches_id` reads `resource_id` as an identity value, and a mapping's
    `resource_id` is WHAT ITS HOST POINTS AT. On a surface whose rows are CNAMEs that is a guaranteed
    false match rather than a theoretical one: here `app.acme.net → svc.acme.net` would make the live,
    UNRECORDED host `svc.acme.net` report as recorded, because something pointed at it.

    MUTATION CAUGHT: swapping the host comparison for `record_matches_id` empties `unfiled`."""
    report = reconcile_dns([_cname("app.acme.net", "svc.acme.net"), _cname("svc.acme.net", "run.app")],
                           [_mapping("app.acme.net", "svc.acme.net")], apex=APEX)
    assert _ids(report.unfiled) == ["svc.acme.net"]
    assert _ids(report.filed) == ["app.acme.net"]


def test_hosts_match_case_insensitively_and_without_a_trailing_dot():
    """The zone spells a name however it likes; the record's identity is the normalized host."""
    row = dict(_cname("app.acme.net"), name="APP.Acme.NET.")
    report = reconcile_dns([row], [_mapping("app.acme.net")], apex="ACME.net")
    assert _ids(report.filed) == ["app.acme.net"] and report.unfiled == []


def test_rows_and_mappings_outside_the_audited_apex_are_scoped_out():
    """A zone can carry a name outside the apex, and a custodian book spans every apex it holds. Either
    one leaking in produces a verdict out of thin air — a phantom finding, or a phantom stale record."""
    outside_row = dict(_cname("app.other.net"), name="app.other.net")
    outside_map = build_domain_mapping("app.other.net", "svc-x", "other.net")
    report = reconcile_dns([_cname("app.acme.net"), outside_row],
                           [_mapping("app.acme.net"), outside_map], apex=APEX)
    assert _ids(report.filed) == ["app.acme.net"]
    assert report.unfiled == [] and report.stale == []


# ---- (5)/(6) what is reconciled, and how much of it ----------------------------------------------------

def test_categorize_makes_the_same_four_way_split_mnem_cloud_does():
    """Word for word, so two repos reporting the same zone do not have two vocabularies for one row."""
    assert [categorize(t) for t in ("CNAME", "A", "AAAA")] == ["service"] * 3
    assert categorize("MX") == "mail"
    assert categorize("TXT") == "verification"
    assert [categorize(t) for t in ("NS", "SRV", "CAA")] == ["other"] * 3


def test_mail_verification_and_other_records_are_categorized_never_reconciled():
    """No `domain_mapping` was ever supposed to exist for an MX or a TXT, so reporting them as unrecorded
    would manufacture findings out of a correctly-empty class — and would bury the one real finding under
    the SPF/DKIM/DMARC rows every live zone carries."""
    rows = [{"id": "m", "type": "MX", "name": "acme.net", "content": "mx.example.com"},
            {"id": "t", "type": "TXT", "name": "acme.net", "content": "v=spf1 -all"},
            {"id": "n", "type": "NS", "name": "acme.net", "content": "ns1.example.com"},
            _cname("ghost.acme.net")]
    report = reconcile_dns(rows, [], apex=APEX)
    assert _ids(report.unfiled) == ["ghost.acme.net"], "only the service row is a finding"
    assert sorted(e["kind"] for e in report.not_modeled) == ["dns_mail", "dns_other",
                                                             "dns_verification"]
    assert report.completeness["discovered_hosts"] == 1, "the identity is over service hosts alone"


def test_one_host_is_ONE_finding_however_many_records_address_it():
    """An A and an AAAA at one name are one name to record and one disposition to make."""
    rows = [{"id": "a", "type": "A", "name": "ghost.acme.net", "content": "203.0.113.1"},
            {"id": "b", "type": "AAAA", "name": "ghost.acme.net", "content": "2001:db8::1"}]
    report = reconcile_dns(rows, [], apex=APEX)
    assert _ids(report.unfiled) == ["ghost.acme.net"]
    assert report.completeness["discovered_hosts"] == 1


# ---- (7) the two directions of drift -------------------------------------------------------------------

def test_an_active_mapping_with_no_live_host_is_STALE():
    report = reconcile_dns([_cname("app.acme.net")],
                           [_mapping("app.acme.net"), _mapping("gone.acme.net", "svc-b")], apex=APEX)
    assert [m["host"] for m in report.stale] == ["gone.acme.net"]
    assert any("stale" in r for r in report.why_not_clean)


def test_a_RETIRED_mapping_whose_host_is_still_live_is_the_teardown_that_did_not_finish():
    """`retire_domain` deletes the CNAME. When it does not, the book says the host is gone and the name
    is still resolving — the more serious direction, and the one a report that only looked at ACTIVE
    mappings would downgrade to a generic 'nobody filed this'. The matched-but-historical record also
    accounts for NOTHING, so the host is UNATTRIBUTED and the surface cannot close over it."""
    report = reconcile_dns([_cname("old.acme.net")],
                           [_mapping("old.acme.net", status="retired")], apex=APEX)
    assert [z["ids"] for z in report.retired_but_live] == [["old.acme.net"]]
    assert [u["id"] for u in report.completeness["unattributed"]] == ["old.acme.net"]
    assert report.completeness["closed"] is False and not report.ok
    assert report.stale == [], "a retired record is not ALSO stale — it is expected-absent, not drift"


def test_a_retired_mapping_whose_host_is_gone_is_neither_finding():
    """A completed retire is correct work and must produce no report at all — the fixture that keeps the
    test above from being satisfied by 'every retired mapping is a finding'."""
    report = reconcile_dns([_cname("app.acme.net")],
                           [_mapping("app.acme.net"), _mapping("old.acme.net", status="retired")],
                           apex=APEX)
    assert report.retired_but_live == [] and report.stale == [] and report.is_clean


# ---- (8) the marks --------------------------------------------------------------------------------------

def test_a_mark_disposes_of_an_unrecorded_host():
    report = reconcile_dns([_cname("blog.acme.net")], [], marks=[_mark("blog.acme.net")],
                           apex=APEX, now=NOW)
    assert report.unfiled == [] and _ids(report.externally_managed) == ["blog.acme.net"]
    assert report.completeness["closed"] is True and report.is_clean


def test_an_EXPIRED_mark_stops_disposing_and_the_report_names_the_lapse():
    """A resource whose only explanation lapsed looks exactly like one that was never explained, and the
    difference — 're-decide' vs 'investigate' — is the whole value of saying so."""
    report = reconcile_dns([_cname("blog.acme.net")], [],
                           marks=[_mark("blog.acme.net", expires_at=NOW)], apex=APEX, now=LATER)
    assert _ids(report.unfiled) == ["blog.acme.net"]
    assert _ids(report.expired_marks) == ["blog.acme.net"]
    assert any("EXPIRED" in r for r in report.why_not_clean)


def test_a_mark_scoped_to_ANOTHER_apex_silences_nothing_and_says_so():
    """Two apexes legitimately carry the same host label. A disposition under one must never close a
    finding under the other — and it must be REPORTED rather than dropped, or the operator sees their
    finding re-raised with no hint that their own mark is scoped elsewhere."""
    report = reconcile_dns([_cname("blog.acme.net")], [],
                           marks=[_mark("blog.acme.net", project="other.net")], apex=APEX, now=NOW)
    assert _ids(report.unfiled) == ["blog.acme.net"]
    assert _ids(report.inapplicable_marks) == ["blog.acme.net"]
    assert "other.net" in report.inapplicable_marks[0]["why"]


def test_a_gcp_mark_and_a_cloudflare_mark_for_the_same_id_are_DIFFERENT_records():
    """One `externally_managed` type serves both surfaces, and what keeps that safe is the identity: the
    uuid5 is over (provider, project, kind, resource_id), so these two never supersede one another and a
    cloud disposition can never arrive as a DNS one. A shared uuid would mean filing one ERASES the other
    — the second write superseding a claim about a completely different thing."""
    gcp = build_externally_managed("cloudrun_service", "acme-worker", project="acme-tenant",
                                   provider="gcp", reason="the vendor runs it", marked_by=CUSTODIAN,
                                   marked_at=NOW)
    dns = build_externally_managed(DNS_HOST_KIND, "acme-worker", project=APEX, provider=DNS_PROVIDER,
                                   reason="their agency runs it", marked_by=CUSTODIAN, marked_at=NOW)
    assert gcp["resource_id"] == dns["resource_id"]
    assert gcp["uuid"] != dns["uuid"]


def test_a_cloud_mark_does_not_reach_the_dns_surface_even_at_the_same_id():
    """The identity keeps the RECORDS apart; `mark_verdict`'s scope test is what keeps the JUDGEMENT
    apart, and the report has to say so rather than quietly ignoring it."""
    cloud = build_externally_managed("cloudrun_service", "blog.acme.net", project="acme-tenant",
                                     provider="gcp", reason="the vendor runs it", marked_by=CUSTODIAN,
                                     marked_at=NOW)
    report = reconcile_dns([_cname("blog.acme.net")], [], marks=[cloud], apex=APEX, now=NOW)
    assert _ids(report.unfiled) == ["blog.acme.net"]
    assert report.externally_managed == []


def test_marks_handed_in_with_the_mappings_are_partitioned_out():
    """A caller who passes the whole book in one list must not have its marks read as records that CLAIM
    hosts — `reconcile_footprint`'s defensive partition, for the same reason: a mark carries an identity
    field, so it would otherwise make every marked host read `filed`."""
    report = reconcile_dns([_cname("blog.acme.net")], [_mark("blog.acme.net")], apex=APEX, now=NOW)
    assert report.filed == [] and _ids(report.externally_managed) == ["blog.acme.net"]


# ---- (9) the coverage guard -----------------------------------------------------------------------------

def test_a_book_side_with_ZERO_mappings_over_a_live_apex_is_a_COVERAGE_GAP():
    """A book opened at the wrong coordinates, or read before it was freshened, returns no mappings — and
    every live host then classifies UNRECORDED. That is an unknown rendered as an apex-wide accusation,
    and once filed it is immutable. The gap says the run is NOT AUTHORITATIVE instead."""
    report = reconcile_dns([_cname("app.acme.net"), _cname("api.acme.net")], [], apex=APEX)
    assert [g["n_discovered"] for g in report.coverage_gaps] == [2]
    assert any("NOT AUTHORITATIVE" in r for r in report.why_not_clean)


def test_an_apex_whose_hosts_are_all_accounted_for_has_NO_gap():
    """The complement, and the reason the guard is about BLINDNESS rather than about emptiness: a gap
    that fired on an honest, fully-mapped apex would bar its close absolutely, and no operator action
    could ever discharge it. CLOSED and NOT AUTHORITATIVE must never appear in one report."""
    report = reconcile_dns([_cname("app.acme.net")], [_mapping("app.acme.net")], apex=APEX)
    assert report.coverage_gaps == [] and report.is_clean


def test_a_marked_host_alone_raises_no_gap_either():
    report = reconcile_dns([_cname("blog.acme.net")], [], marks=[_mark("blog.acme.net")],
                           apex=APEX, now=NOW)
    assert report.coverage_gaps == []


def test_the_gap_predicate_reads_the_record_TYPE_and_not_a_field():
    """A field sniff is disarmed by any record that happens to carry the field. The class of a record is
    a fact about its ytype, so the guard reads the ytype — and a non-mapping record carrying a `host`
    does not make the audit believe it can see mappings."""
    decoy = {"ytype": "/ytypes/machine/", "host": "app.acme.net", "name": "some-vm"}
    gaps = dns_coverage_gaps([{"kind": DNS_HOST_KIND, "id": "app.acme.net"}], [decoy])
    assert [g["n_discovered"] for g in gaps] == [1]


# ---- (9b) the two predicates AGREE — CLOSED and NOT AUTHORITATIVE cannot co-occur -----------------------

# Every shape of `mappings` entry that CLAIMS a host without being a `domain_mapping`. `reconcile_dns` is a
# public pure function documented to take a caller-supplied list, and `by_host` applies no type test — so
# each of these reaches the attribution, which is where the two predicates used to disagree.
_NOT_A_MAPPING = [
    pytest.param({"host": "app.acme.net", "resource_id": "svc-a", "status": "active"}, id="no-ytype"),
    pytest.param({"ytype": None, "host": "app.acme.net", "resource_id": "svc-a"}, id="null-ytype"),
    pytest.param({"ytype": "/ytypes/machine/", "host": "app.acme.net", "name": "some-vm"}, id="wrong-type"),
]


@pytest.mark.parametrize("record", _NOT_A_MAPPING)
def test_a_record_that_is_not_a_domain_mapping_CANNOT_close_the_surface_it_raises_a_gap_over(record):
    """THE #510 contradiction, reassembled on this surface — and the counterexample to "the widened
    exemption is unreachable here".

    The attribution used to tolerate a record with NO `ytype` while the class predicate demanded the exact
    one, so this input reported `closed: True` ("leaving nothing unrecorded") AND a COVERAGE GAP ("NOT
    AUTHORITATIVE, treat those hosts as UNKNOWN") in one report — and, because no operator action
    discharges a gap, a run that could never be closed. The predicates are one predicate now
    (`is_domain_mapping_record`): a record that does not account for the host cannot close the surface,
    and the gap it raises is no longer standing beside a closure claim.

    MUTATION CAUGHT: restoring `None` (or any other value) to the attribution's accepted ytypes."""
    report = reconcile_dns([_cname("app.acme.net")], [record], apex=APEX)
    assert report.completeness["closed"] is False, "a record of no known class closes nothing"
    assert [u["id"] for u in report.completeness["unattributed"]] == ["app.acme.net"]
    assert report.coverage_gaps, "the book side loaded no domain_mapping — the run IS blind"
    assert not report.is_clean
    summary = report.summary()
    assert "is CLOSED" not in summary and "NOT AUTHORITATIVE" in summary


@pytest.mark.parametrize("mappings,marks", [
    pytest.param([], [], id="nothing-at-all"),
    pytest.param([{"host": "app.acme.net"}], [], id="claimed-by-a-classless-record"),
    pytest.param([{"ytype": "/ytypes/machine/", "host": "app.acme.net"}], [], id="claimed-by-a-vm-record"),
    pytest.param([_mapping("app.acme.net", status="retired")], [], id="claimed-by-a-retired-mapping"),
    pytest.param([_mapping("app.acme.net")], [], id="properly-mapped"),
    pytest.param([_mapping("app.acme.net", external=True)], [], id="mapped-as-external"),
    pytest.param([], [_mark("app.acme.net")], id="marked"),
    pytest.param([_mapping("other.acme.net")], [_mark("app.acme.net")], id="marked-and-a-live-mapping"),
])
def test_a_CLOSED_cname_surface_never_carries_a_COVERAGE_GAP(mappings, marks):
    """The IMPLICATION itself, pinned over every disposition this surface can produce — rather than the
    argument for it, which is what the first cut of `dns_coverage_gaps` shipped and which was wrong.

    `closed is True` requires every live host to be MARKED (exempt from the guard) or FILED AND positively
    attributed — and a positive attribution IS the class predicate applied to a record of the very list
    the guard reads. So a closed statement beside a gap is unreachable, and it is unreachable because two
    predicates agree rather than because the surface makes the case impossible."""
    report = reconcile_dns([_cname("app.acme.net")], list(mappings), marks=list(marks), apex=APEX,
                           now=NOW)
    assert not (report.completeness["closed"] is True and report.coverage_gaps), (
        "a report may never say CLOSED and NOT AUTHORITATIVE in one breath")


# ---- (10) the blockers are worded for THIS surface ------------------------------------------------------

def test_the_blockers_are_worded_for_the_CNAME_surface_and_never_the_service_one():
    """`_NOT_CLEAN_REASONS` is ONE table serving both surfaces, and several of its sentences were written
    for the cloud: a DNS run printed "the resource is up and BILLING" about a CNAME (DNS records do not
    bill) and "accounts for nothing ON THE SERVICE SURFACE" — naming the wrong surface inside the finding,
    in the operator's blocker list and quoted beside a signed closed claim.

    The words come off the report's own completeness statement (`footprint._words_for`), so nothing has to
    remember to pass a surface. MUTATION CAUGHT: dropping the `surface` key from
    `dns_completeness_statement`, or pointing `_words_for` back at the service vocabulary."""
    report = reconcile_dns([_cname("old.acme.net"), _cname("ghost.acme.net")],
                           [_mapping("old.acme.net", status="retired"),
                            _mapping("gone.acme.net", "svc-b")], apex=APEX)
    blockers = " | ".join(report.why_not_clean)
    assert "RETIRED-BUT-LIVE" in blockers and "UNATTRIBUTED" in blockers
    assert "billing" not in blockers.lower(), "a CNAME does not bill"
    assert "service surface" not in blockers, "this run is a statement about the CNAME surface"
    assert "cname surface" in blockers and "still resolving" in blockers
    assert "domain_mapping records it" in blockers, "the unrecorded-host sentence names the record to file"
    assert "no live host" in blockers, "and the stale one names what is missing"


def test_the_SERVICE_surface_keeps_its_own_words():
    """The complement — the fix must be a vocabulary and not a rewrite. A cloud resource the book says is
    gone IS still billing, and that is the sentence that gets a teardown finished."""
    from physical.footprint import reconcile_footprint

    record = {"ytype": "/ytypes/cloudrun_service/", "name": "acme-worker", "status": "retired"}
    report = reconcile_footprint([{"kind": "cloudrun_service", "id": "acme-worker"}], [record],
                                 project="acme-tenant", provider="gcp")
    blockers = " | ".join(report.why_not_clean)
    assert "billing" in blockers and "on the service surface" in blockers
    assert "cname surface" not in blockers


def test_every_surface_STAMPS_the_name_its_own_vocabulary_is_keyed_by():
    """The seam between the statement builders and the words. A surface whose statement stamped a name no
    vocabulary answers to would silently render in the other surface's words — the defect above, arriving
    the next time a surface is added rather than today."""
    from physical.footprint import _SURFACE_WORDS, SERVICE_SURFACE
    from physical.dns_reconcile import DNS_SURFACE

    for surface in (SERVICE_SURFACE, DNS_SURFACE):
        assert surface.name in _SURFACE_WORDS, f"{surface.name} has no vocabulary of its own"
    dns = reconcile_dns([_cname("app.acme.net")], [_mapping("app.acme.net")], apex=APEX)
    assert dns.completeness["surface"] == DNS_SURFACE.name
