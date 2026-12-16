"""`physical.domain_audit_run` — the cname audit as a RUN somebody signs.

The DNS surface reuses `physical.audit_run`'s lifecycle rather than growing a second one, so what has to
be pinned is that every property that lifecycle was paid for still holds when the findings are hosts
instead of services — and that the two surfaces cannot be judged by each other's gate:

  * the recorded discovery is IMMUTABLE from the first write; a re-file may advance the lifecycle only;
  * a MARK filed since the run opened DOES clear its finding at close; a host since correctly MAPPED does
    NOT — that is a change to the book's record of the world, and only a new reconcile against live DNS
    can confirm it;
  * a COVERAGE GAP survives every disposition — no mark makes a blind run sighted;
  * the run uuid is RANDOM: two audits of one apex are two runs and neither supersedes the other;
  * a DNS run is judged by the DNS gate, at `close_audit_run` AND at the write path, and its `surface` is
    frozen with the rest of the discovery so it cannot be relabelled into the other gate.
"""
import copy

import pytest

from _invkit import ChainedMnembook, make_book

from physical.audit_run import (CLOSED, OPEN, RECORDED_DISCOVERY, SURFACE_DNS, SURFACE_SERVICE,
                                AuditRunNotClosable, AuditRunUnjudgeable, blockers_for, claim_for,
                                close_audit_run, close_blockers, run_report, surface_of)
from physical.dns_reconcile import DNS_HOST_KIND, DNS_PROVIDER, reconcile_dns
from physical.domain_audit_run import (build_domain_audit_run, domain_close_blockers,
                                       domain_closed_claim, domain_current_report)
from physical.domain_mapping import build_domain_mapping
from physical.externally_managed import build_externally_managed

APEX = "acme.net"
NOW = "2026-08-08T00:00:00Z"
LATER = "2026-08-09T00:00:00Z"
CUSTODIAN = "5Custodian0000000000000000000000000000000000000000"


def _cname(host):
    return {"id": f"dns-{host}", "type": "CNAME", "name": host, "content": "svc-a.run.app"}


def _mapping(host, resource_id="svc-a"):
    return build_domain_mapping(host, resource_id, APEX, managed_externally=False)


def _mark(host, *, expires_at=None):
    return build_externally_managed(DNS_HOST_KIND, host, project=APEX, provider=DNS_PROVIDER,
                                    reason="their agency runs this marketing site",
                                    marked_by=CUSTODIAN, marked_at=NOW, expires_at=expires_at)


def _run(rows, mappings=(), marks=(), **kw):
    report = reconcile_dns(list(rows), list(mappings), marks=list(marks), apex=APEX, now=NOW)
    return build_domain_audit_run(report, apex=APEX, started_at=NOW, **kw)


def _book(tmp_path):
    return make_book(tmp_path / "content", mnembook=ChainedMnembook())


# ---- opening ------------------------------------------------------------------------------------------

def test_opening_records_the_apex_the_surface_and_the_count():
    run = _run([_cname("app.acme.net"), _cname("ghost.acme.net")], [_mapping("app.acme.net")])
    assert run["status"] == OPEN and run["started_at"] == NOW
    assert run["provider"] == DNS_PROVIDER and run["project"] == APEX
    assert run["surface"] == SURFACE_DNS and surface_of(run) == SURFACE_DNS
    assert run["discovered_count"] == 2


def test_a_run_needs_the_apex_it_audited():
    report = reconcile_dns([_cname("app.acme.net")], [_mapping("app.acme.net")], apex=APEX)
    with pytest.raises(ValueError, match="apex"):
        build_domain_audit_run(report, apex="")


def test_two_audits_of_one_apex_are_two_runs():
    """A run is an EVENT, not a keyed entity. A deterministic uuid over (apex, moment) would let a
    re-audit supersede the run before it — and that sequence IS the audit trail."""
    a = _run([_cname("app.acme.net")], [_mapping("app.acme.net")])
    b = _run([_cname("app.acme.net")], [_mapping("app.acme.net")])
    assert a["uuid"] != b["uuid"]


def test_a_report_built_from_a_different_discovery_is_refused():
    report = reconcile_dns([_cname("app.acme.net")], [_mapping("app.acme.net")], apex=APEX)
    with pytest.raises(ValueError, match="not built from this discovery"):
        build_domain_audit_run(report, apex=APEX, expect_discovered=9)


# ---- close: refuses, then grants ------------------------------------------------------------------------

def test_close_REFUSES_while_a_host_is_unrecorded_and_NAMES_it(tmp_path):
    inv = _book(tmp_path)
    run = _run([_cname("app.acme.net"), _cname("ghost.acme.net")], [_mapping("app.acme.net")])
    inv.file_audit_run(run, signer="cust", committed_at=NOW)
    with pytest.raises(AuditRunNotClosable) as e:
        close_audit_run(run, closed_by=CUSTODIAN, closed_at=LATER,
                        marks=inv.list_externally_managed())
    assert any("ghost.acme.net" in b for b in e.value.blockers)


def test_a_mark_filed_since_the_run_opened_CLOSES_the_run_that_raised_the_finding(tmp_path):
    """The discovered set is frozen; the judgement over it is current. Without this a run that opened
    with a finding could never be closed at all, and the open list would grow without bound."""
    inv = _book(tmp_path)
    run = _run([_cname("app.acme.net"), _cname("blog.acme.net")], [_mapping("app.acme.net")])
    inv.file_audit_run(run, signer="cust", committed_at=NOW)
    assert domain_close_blockers(run, marks=inv.list_externally_managed(), now=NOW), (
        "the fixture must start un-closable, or this test proves nothing")

    inv.file_externally_managed(_mark("blog.acme.net"), signer="cust", committed_at=LATER)
    stored = inv.get_audit_run(run["uuid"])
    assert domain_close_blockers(stored, marks=inv.list_externally_managed(), now=LATER) == []
    closed = close_audit_run(stored, closed_by=CUSTODIAN, closed_at=LATER,
                             marks=inv.list_externally_managed())
    inv.file_audit_run(closed, signer="cust", committed_at=LATER)

    after = inv.get_audit_run(run["uuid"])
    assert after["status"] == CLOSED
    for f in RECORDED_DISCOVERY:
        assert after.get(f) == run.get(f), f"{f} must be unchanged by the close"
    assert [u["id"] for u in run_report(after).unfiled] == ["blog.acme.net"], "the past is untouched"


def test_a_host_since_MAPPED_does_not_clear_the_finding_on_THIS_run(tmp_path):
    """The asymmetry, and it is deliberate. A mark is a record in the book, so the re-judging can see it.
    A newly filed `domain_mapping` is a change to the book's record of the WORLD, and whether the host is
    still live is a fact only a new listing establishes — so seeing it would mean re-running the audit.
    The honest way to show the surface changed is a new run."""
    inv = _book(tmp_path)
    run = _run([_cname("app.acme.net"), _cname("ghost.acme.net")], [_mapping("app.acme.net")])
    marks = inv.list_externally_managed()
    # the operator files the missing mapping — in the BOOK, not in this run's frozen evidence
    later_mappings = [_mapping("app.acme.net"), _mapping("ghost.acme.net", "svc-b")]
    assert reconcile_dns([_cname("app.acme.net"), _cname("ghost.acme.net")], later_mappings,
                         apex=APEX).is_clean, "a NEW run over the same rows is clean"
    assert any("ghost.acme.net" in b for b in domain_close_blockers(run, marks=marks, now=LATER)), (
        "…and THIS run still carries the finding it recorded")


def test_an_EXPIRED_mark_brings_the_finding_back_and_names_the_lapse(tmp_path):
    inv = _book(tmp_path)
    run = _run([_cname("blog.acme.net")], [], marks=[_mark("blog.acme.net", expires_at=LATER)])
    assert domain_close_blockers(run, marks=[_mark("blog.acme.net", expires_at=LATER)], now=NOW) == [], (
        "the fixture must be closable BEFORE the expiry, or the expiry proves nothing")
    blockers = domain_close_blockers(run, marks=[_mark("blog.acme.net", expires_at=LATER)],
                                     now="2026-09-01T00:00:00Z")
    assert any("EXPIRED" in b for b in blockers)


def test_a_COVERAGE_GAP_survives_every_disposition(tmp_path):
    """No mark makes a blind run sighted. The gap is a statement about what the AUDIT could not see, so
    nothing an operator files discharges it — the fix is to the audit, never to the apex."""
    inv = _book(tmp_path)
    run = _run([_cname("app.acme.net"), _cname("ghost.acme.net")], [])   # zero mappings loaded
    assert run["findings"]["coverage_gaps"], "the fixture must actually be blind"
    marks = [_mark("app.acme.net"), _mark("ghost.acme.net")]
    blockers = domain_close_blockers(run, marks=marks, now=LATER)
    assert any("NOT AUTHORITATIVE" in b for b in blockers)
    with pytest.raises(AuditRunNotClosable):
        close_audit_run(run, closed_by=CUSTODIAN, closed_at=LATER, marks=marks)


def test_an_apex_with_no_live_host_cannot_be_closed_over(tmp_path):
    """`closed is None` is not a finding and is still not something to sign: an empty listing and a failed
    one are indistinguishable from here."""
    run = _run([], [])
    assert run_report(run).why_not_clean == [], "nothing is WRONG"
    blockers = domain_close_blockers(run, marks=[], now=LATER)
    assert len(blockers) == 1 and "not positively established" in blockers[0]


# ---- immutability + the surface wall ---------------------------------------------------------------------

def test_the_recorded_discovery_is_immutable_from_the_FIRST_write(tmp_path):
    """The laundering path made entirely of legal writes: re-file the still-OPEN run with clean findings,
    then close it normally. The close gate cannot object, because by then there is nothing to object to."""
    inv = _book(tmp_path)
    run = _run([_cname("app.acme.net"), _cname("ghost.acme.net")], [_mapping("app.acme.net")])
    inv.file_audit_run(run, signer="cust", committed_at=NOW)
    laundered = copy.deepcopy(run)
    # The finding MOVED rather than deleted, so `discovered_count` still agrees with the report and the
    # header check cannot be what refuses this. What must refuse it is the immutability of the evidence.
    laundered["findings"]["not_modeled"] += laundered["findings"]["unfiled"]
    laundered["findings"]["unfiled"] = []
    with pytest.raises(ValueError, match="IMMUTABLE"):
        inv.file_audit_run(laundered, signer="cust", committed_at=LATER)


def test_a_dns_run_relabelled_as_a_service_run_cannot_be_re_filed(tmp_path):
    """`surface` decides WHICH GATE judges the close, so a re-file free to change it would be the
    laundering path again, one level up and needing no edit to the evidence at all."""
    inv = _book(tmp_path)
    run = _run([_cname("app.acme.net")], [_mapping("app.acme.net")])
    inv.file_audit_run(run, signer="cust", committed_at=NOW)
    relabelled = dict(run, surface=SURFACE_SERVICE)
    with pytest.raises(ValueError, match="surface"):
        inv.file_audit_run(relabelled, signer="cust", committed_at=LATER)


def test_the_SERVICE_gate_cannot_judge_a_dns_run_and_the_dispatch_is_what_prevents_it():
    """The two gates read the completeness statement and ask their own surface's question of it. Asked of
    a DNS run, the service derivation cannot even find the terms it re-states — so the dispatch is not
    cosmetic, it is the difference between a judged run and an arbitrary answer.

    MUTATION CAUGHT: pointing `blockers_for` (or `Inventory.file_audit_run`) back at `close_blockers`
    turns every DNS close into this raise."""
    run = _run([_cname("app.acme.net")], [_mapping("app.acme.net")])
    assert blockers_for(run, marks=[], now=LATER) == [], "the DNS gate grants this close"
    with pytest.raises(ValueError, match="INCOMPLETE"):
        close_blockers(run, marks=[], now=LATER)


def test_an_unknown_surface_is_REFUSED_rather_than_judged_as_a_service_run():
    """A run whose surface this code does not know is one whose findings it cannot judge. Falling back to
    the service gate would answer a question nobody asked.

    The TYPE is part of the refusal. A bare `ValueError` out of the close gate meant a console catching
    the audit's own error type got a 500 for a record the audit itself refuses to judge, so this raises an
    `AuditRunNotClosable` — true, and renderable — of a subclass that says no gate ran at all, with the
    refusal carried in `.blockers` so a caller that only prints blockers prints something honest."""
    run = dict(_run([_cname("app.acme.net")], [_mapping("app.acme.net")]), surface="quantum")
    with pytest.raises(AuditRunUnjudgeable, match="does not know how to judge") as e:
        blockers_for(run, marks=[], now=LATER)
    assert isinstance(e.value, AuditRunNotClosable), "a console catching the audit's own error must catch"
    assert e.value.blockers and "no gate" in e.value.blockers[0]
    assert "NEW run" in e.value.blockers[0], "there is nothing here to disposition"


def test_an_unknown_surface_gets_no_CLAIM_either_rather_than_a_service_worded_one():
    """`claim_for` fell through to the SERVICE claim for anything that was not `dns`, so the twin of the
    gate would have described a surface no gate ever judged. Both dispatches go through one wall."""
    run = dict(_run([_cname("app.acme.net")], [_mapping("app.acme.net")]), surface="quantum")
    with pytest.raises(AuditRunUnjudgeable):
        claim_for(run, marks=[], now=LATER)


def test_a_run_with_an_unknown_surface_CANNOT_BE_FILED_because_filing_it_wedges_it(tmp_path):
    """`x:enum` is an extension keyword jsonschema ignores, and `build_audit_run` re-checks the surface in
    Python for exactly that reason — but the WRITE PATH accepts any dict and re-checked every other header
    field except this one. A run filed with a surface nothing knows is not merely mislabelled, it is
    WEDGED: the close gate refuses it, correcting it is refused as a change to the RECORDED DISCOVERY, and
    it is invisible under both surface filters — a permanently open row nobody can act on.

    So the two rules that make it a wedge are asserted here beside the refusal, or this test would pass
    just as well if they were gone and the check were merely tidy."""
    inv = _book(tmp_path)
    run = dict(_run([_cname("app.acme.net")], [_mapping("app.acme.net")]), surface="dnss")
    with pytest.raises(ValueError, match="not one of"):
        inv.file_audit_run(run, signer="cust", committed_at=NOW)
    assert inv.get_audit_run(run["uuid"]) is None, "nothing was stored"

    # the wedge the refusal prevents, driven against a run that DID reach the book legitimately: its close
    # would be refused for a reason no disposition answers…
    good = _run([_cname("app.acme.net")], [_mapping("app.acme.net")])
    inv.file_audit_run(good, signer="cust", committed_at=NOW)
    with pytest.raises(AuditRunUnjudgeable):
        blockers_for(dict(good, surface="dnss"), marks=[], now=LATER)
    # …and no re-file could put the surface right, because `surface` is part of the recorded discovery
    # (the SAME rule that refuses a relabelling, pointed at a correction).
    assert "surface" in RECORDED_DISCOVERY
    with pytest.raises(ValueError, match="IMMUTABLE"):
        inv.file_audit_run(dict(good, surface=SURFACE_SERVICE), signer="cust", committed_at=LATER)


def test_a_LEGACY_run_with_no_surface_field_still_files(tmp_path):
    """The write-path check reads through `surface_of`, so ABSENT is accepted and means `service` — every
    run filed before the field existed was a cloud-footprint run. A stricter check would refuse to re-file
    (that is, to CLOSE) every run already on a custodian's book."""
    inv = _book(tmp_path)
    run = _run([_cname("app.acme.net")], [_mapping("app.acme.net")])
    legacy = {k: v for k, v in run.items() if k != "surface"}
    inv.file_audit_run(legacy, signer="cust", committed_at=NOW)
    assert surface_of(inv.get_audit_run(run["uuid"])) == SURFACE_SERVICE


def test_a_legacy_run_cannot_be_BACKFILLED_with_the_surface_it_already_means(tmp_path):
    """Documented rather than fixed, and it is the rule working: `surface` is part of the recorded
    discovery, so stating it on a stored run that omitted it is a change to what the run saw. A console
    "normalize the audit trail" action would fail — and nothing needs normalizing, because `surface_of`
    already reads those records as the service runs they are."""
    inv = _book(tmp_path)
    run = _run([_cname("app.acme.net")], [_mapping("app.acme.net")])
    legacy = {k: v for k, v in run.items() if k != "surface"}
    inv.file_audit_run(legacy, signer="cust", committed_at=NOW)
    with pytest.raises(ValueError, match="IMMUTABLE"):
        inv.file_audit_run(dict(legacy, surface=SURFACE_SERVICE), signer="cust", committed_at=LATER)


def test_a_legacy_run_with_no_surface_field_reads_as_a_service_run():
    """Every run filed before the field existed WAS a cloud-footprint run — it was the only audit there
    was — so this is a true reading of those records rather than a default for new ones."""
    assert surface_of({"uuid": "u", "provider": "gcp"}) == SURFACE_SERVICE


# ---- the claim -------------------------------------------------------------------------------------------

def test_the_closed_claim_is_SCOPED_to_what_was_actually_established(tmp_path):
    """An unqualified claim would let a console render this as 'the DNS of this apex is correct', which
    nothing here checked — not the mail records, and not whether the mapped hosts reach a running
    service. And the sentence quoted is the RE-JUDGED one, so a closed record never carries 'NOT closed'
    inside it."""
    inv = _book(tmp_path)
    run = _run([_cname("app.acme.net")], [_mapping("app.acme.net")])
    closed = close_audit_run(run, closed_by=CUSTODIAN, closed_at=LATER, marks=[])
    inv.file_audit_run(closed, signer="cust", committed_at=LATER)
    claim = inv.get_audit_run(run["uuid"])["closed_claim"]
    assert APEX in claim and "CNAME/A/AAAA" in claim
    assert "is CLOSED" in claim and "NOT closed" not in claim
    assert "audit_cnames" in claim, "it names the audit it is NOT making"
    assert domain_closed_claim(closed, marks=[], now=LATER) == claim


def test_the_close_moment_may_not_precede_the_discovery(tmp_path):
    run = _run([_cname("app.acme.net")], [_mapping("app.acme.net")])
    with pytest.raises(ValueError, match="BEFORE the discovery"):
        close_audit_run(run, closed_by=CUSTODIAN, closed_at="2026-01-01T00:00:00Z", marks=[])


def test_current_report_freezes_the_discovery_and_moves_only_the_judgement():
    """`run_report` is what the audit SAW; `domain_current_report` is where those findings STAND."""
    run = _run([_cname("app.acme.net"), _cname("blog.acme.net")], [_mapping("app.acme.net")])
    assert [u["id"] for u in run_report(run).unfiled] == ["blog.acme.net"]
    now_ = domain_current_report(run, marks=[_mark("blog.acme.net")], now=LATER)
    assert now_.unfiled == [] and [e["id"] for e in now_.externally_managed] == ["blog.acme.net"]
    assert [u["id"] for u in run_report(run).unfiled] == ["blog.acme.net"], "the stored run is untouched"
