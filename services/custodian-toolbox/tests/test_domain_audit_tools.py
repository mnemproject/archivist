"""The DNS surface's tools — the completeness lifecycle, the reachability audit, and the wall between them.

Everything runs OFFLINE: the bodies take an injected `discover(apex)` seam and an `inventory` book, so no
Cloudflare call is made and no chain is touched. The AUDITS themselves are not re-tested here —
`physical.dns_reconcile` / `physical.domain_audit_run` / `physical.domain_mapping` own their behaviour and
their own suites pin it. What is tested is the WIRING, the SCOPE guards this layer adds, and the one
property no `physical` test can state because it is a property of the tool boundary: **the two cname
audits cannot be mistaken for each other** (the build plan's §6b).

Expectations are built from the `physical` functions DIRECTLY over the same inputs, never read back out of
the tool's own answer.
"""
import pathlib as _pl
import sys as _sys

import pytest

for _sib in ("physical", "content", "index"):
    _sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / _sib))
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / "physical" / "tests"))

from custodian_toolbox import ToolContext  # noqa: E402
from custodian_toolbox.registry import TOOLS, ToolNotFound, dispatch  # noqa: E402
from custodian_toolbox.tools import audit, domain_audit  # noqa: E402

APEX = "acme.net"
PROJECT = "acme-tenant"          # the GCP project — the OTHER meaning of `project`
NOW = "2026-08-08T00:00:00Z"
LATER = "2026-08-09T00:00:00Z"
CUSTODIAN = "5CustodianAddress"


class FakeSigner:
    ss58_address = CUSTODIAN


class FakeStore:
    def __init__(self, *, mappings=(), marks=(), runs=()):
        self.mappings = [dict(m) for m in mappings]
        self.marks = [dict(m) for m in marks]
        self.runs = {r["uuid"]: dict(r) for r in runs}
        self.filed_runs: list = []
        self.filed_marks: list = []


class FakeBook:
    """ONE INSTANCE of a `PrincipalBook` over a `FakeStore`, modelling the half of the real lifecycle these
    tools depend on: a fresh instance sees NOTHING until `_ensure_current()` runs.

    `list_domain_mappings` reads THIS INSTANCE's view (the real one reads the `domain_mappings/` subtree
    through `_list_sharded_records`, which walks `_paths`), while `list_externally_managed` and
    `get_audit_run`... — the asymmetry is `test_audit_tools.FakeBook`'s and is modelled the same way, so
    the offline suite can express the defect a permanently-fresh fake hides: an unfreshened book returns NO
    mappings, and then every live host under the apex classifies UNRECORDED into an immutable run."""

    def __init__(self, store=None, **kw):
        self._store = store if store is not None else FakeStore(**kw)
        self._mappings: list = []
        self._runs: dict = {}
        self.ensured = 0

    @property
    def store(self):
        return self._store

    @property
    def filed_runs(self):
        return self._store.filed_runs

    @property
    def filed_marks(self):
        return self._store.filed_marks

    def reopen(self):
        return FakeBook(self._store)

    def _ensure_current(self):
        self.ensured += 1
        self._mappings = [dict(m) for m in self._store.mappings]
        self._runs = dict(self._store.runs)

    def list_domain_mappings(self, *, include_retired: bool = False, **_kw):
        return [m for m in self._mappings
                if include_retired or str(m.get("status", "")).lower() != "retired"]

    def list_externally_managed(self, **_kw):
        return [dict(m) for m in self._store.marks]

    def get_audit_run(self, run_uuid):
        return self._runs.get(run_uuid)

    def file_audit_run(self, yobj, *, signer, committed_at):
        if yobj.get("status") == "closed" and str(yobj.get("closed_at")) != str(committed_at):
            raise ValueError("a close is stamped at the moment it commits")
        self._store.filed_runs.append((dict(yobj), signer, committed_at))
        self._store.runs[yobj["uuid"]] = dict(yobj)
        self._runs[yobj["uuid"]] = dict(yobj)
        return ("kuri:run", f"audit_runs/aa/bb/{yobj['uuid']}.yobj")

    def file_externally_managed(self, yobj, *, signer, committed_at):
        self._store.filed_marks.append((dict(yobj), signer, committed_at))
        self._store.marks.append(dict(yobj))
        return ("kuri:mark", f"externally_managed/aa/bb/{yobj['uuid']}.yobj")


def _row(name, rtype="CNAME", content="svc.run.app"):
    return {"id": f"r-{name}", "type": rtype, "name": name, "content": content}


def _mapping(host, resource_id="svc-a", **over):
    from physical.domain_mapping import build_domain_mapping

    return dict(build_domain_mapping(host, resource_id, APEX, resource_kind="service"), **over)


def _discover(rows, errors=()):
    calls = []

    def discover(apex):
        calls.append(apex)
        return list(rows), list(errors)

    discover.calls = calls
    return discover


def _open(book, rows, **over):
    kw = {"discover": _discover(rows), "inventory": book, "signer": FakeSigner(), "apex": APEX,
          "started_at": NOW, "committed_at": NOW}
    kw.update(over)
    return domain_audit.open_dns_completeness_audit(**kw)


# ---- open_dns_completeness_audit ---------------------------------------------------------


def test_open_builds_the_run_build_domain_audit_run_would_have_built_and_files_it():
    """The wiring end to end, against the real functions: the live rows + the book's mappings → the
    reconcile → `build_domain_audit_run` → the book. The expected record is built DIRECTLY from the same
    inputs, so anything the tool does to them on the way through shows up as a difference."""
    from physical.dns_reconcile import reconcile_dns
    from physical.domain_audit_run import build_domain_audit_run

    mappings = [_mapping("app.acme.net")]
    rows = [_row("app.acme.net"), _row("ghost.acme.net")]
    book = FakeBook(mappings=mappings)

    out = _open(book, rows)

    expected = build_domain_audit_run(reconcile_dns(rows, mappings, apex=APEX), apex=APEX,
                                      opened_by=CUSTODIAN, started_at=NOW,
                                      run_uuid=out["run"]["uuid"])
    assert out["run"] == expected
    assert out["surface"] == "dns", "the field that selects the close gate (§6a)"
    assert out["status"] == "open" and out["apex"] == APEX
    filed, signer, committed = book.filed_runs[0]
    assert filed == out["run"] and committed == NOW and isinstance(signer, FakeSigner)
    assert out["kuri"] == "kuri:run" and out["path"].endswith(f"{out['uuid']}.yobj")


def test_the_unrecorded_host_is_named_in_the_result_and_in_the_blockers():
    """THE finding of this surface — a live host no mapping records. `blockers` is
    `domain_close_blockers` verbatim (the DNS gate), never a second opinion about what is outstanding."""
    from physical.audit_run import blockers_for

    book = FakeBook(mappings=[_mapping("app.acme.net")])
    out = _open(book, [_row("app.acme.net"), _row("ghost.acme.net")])
    assert out["unrecorded_hosts"] == ["ghost.acme.net"]
    assert out["blockers"] == blockers_for(out["run"], marks=[]) != []
    assert any("ghost.acme.net" in b for b in out["blockers"])


def test_a_clean_apex_opens_a_run_with_no_blockers():
    """The positive control: every live host is recorded, so the cname surface is CLOSED and the run is
    closable the moment it opens."""
    book = FakeBook(mappings=[_mapping("app.acme.net")])
    out = _open(book, [_row("app.acme.net")])
    assert out["unrecorded_hosts"] == [] and out["blockers"] == []


def test_an_INCOMPLETE_listing_opens_NO_RUN_at_all():
    """`discover_dns` returns `(rows, errors)` and empties `rows` whenever `errors` is non-empty — a failed
    listing is not an empty one, and on THIS surface a partial sweep is not a smaller true answer but a
    false one: the hosts on the pages nobody fetched are exactly the unrecorded ones. MUTATION CAUGHT:
    opening the run anyway and reporting the errors alongside it."""
    book = FakeBook()
    with pytest.raises(audit.DiscoveryIncomplete) as e:
        _open(book, [], discover=_discover([], [("zone", "no Cloudflare zone is visible for this apex")]))
    assert e.value.errors == [("zone", "no Cloudflare zone is visible for this apex")]
    assert book.filed_runs == [], "nothing may be recorded over a listing that did not happen"


def test_open_refuses_without_the_apex_it_audits():
    with pytest.raises(ValueError, match="apex"):
        _open(FakeBook(), [], apex="")


def test_open_asks_the_discovery_for_the_NORMALIZED_apex():
    d = _discover([])
    _open(FakeBook(), [], apex="ACME.net.", discover=d)
    assert d.calls == [APEX], "one normalization, the record's own (`normalize_host`)"


def test_the_book_side_carries_RETIRED_mappings_so_a_half_finished_teardown_stays_specific():
    """`apex_mappings` loads retired mappings deliberately: a retired mapping whose CNAME is still live is
    the RETIRED-BUT-LIVE finding ("your retire did not finish"). Filtered out, the same host reports as
    generically UNRECORDED — which an operator answers by filing a mapping for a host they meant to
    remove. MUTATION CAUGHT: loading the mappings with `list_domain_mappings()` instead."""
    book = FakeBook(mappings=[_mapping("gone.acme.net", status="retired")])
    out = _open(book, [_row("gone.acme.net")])
    assert out["run"]["findings"]["retired_but_live"], "the specific finding, not the generic one"
    assert out["unrecorded_hosts"] == []


def test_an_EXISTING_dns_mark_disposes_of_a_live_host_at_open_time():
    """The marks reach the reconcile because `apex_mappings` returns them alongside the mappings (the
    reconcile partitions them itself). Without them every marked host would re-raise as a finding on every
    run, and no disposition on this surface would ever persist."""
    from physical.externally_managed import build_externally_managed

    mark = build_externally_managed("dns_host", "vendor.acme.net", project=APEX, provider="cloudflare",
                                    reason="the vendor runs it", marked_by=CUSTODIAN, marked_at=NOW)
    book = FakeBook(mappings=[_mapping("app.acme.net")], marks=[mark])
    out = _open(book, [_row("app.acme.net"), _row("vendor.acme.net")])
    assert out["unrecorded_hosts"] == [] and out["blockers"] == []
    assert [e["id"] for e in out["run"]["findings"]["externally_managed"]] == ["vendor.acme.net"]


def test_open_hands_the_builder_the_LISTINGS_OWN_COUNT(monkeypatch):
    """`expect_discovered` is `build_audit_run`'s cross-check that the report was built from THIS listing —
    the one error nothing downstream could detect, since the run would then be an audit trail assembled
    from two moments. Every discovered row counts, including the categorized mail/verification ones
    (`discovered_count` sums all four classes). MUTATION CAUGHT: dropping the argument, or counting only
    the service hosts."""
    import physical.domain_audit_run as dar

    seen = {}
    real = dar.build_domain_audit_run

    def spy(report, **kw):
        seen.update(kw)
        return real(report, **kw)

    monkeypatch.setattr(dar, "build_domain_audit_run", spy)
    _open(FakeBook(mappings=[_mapping("app.acme.net")]),
          [_row("app.acme.net"), _row("ghost.acme.net"), _row("acme.net", "MX", "mail.acme.net")])
    assert seen["expect_discovered"] == 3


def test_open_FRESHENS_the_book_before_it_reads_the_mappings():
    """BLOCKER: `live_inventory` builds a NEW book per dispatch and a fresh one has read nothing, so an
    unfreshened read returns NO mappings — every live host classifies UNRECORDED and a blind run is frozen
    into an immutable, confident, wrong accusation against the whole apex. MUTATION CAUGHT: dropping the
    `_current` call (`apex_mappings` carries its own freshen for the same reason, so this pins the
    behaviour rather than one of the two calls)."""
    book = FakeBook(mappings=[_mapping("app.acme.net")])
    assert book.list_domain_mappings() == [], "precondition: the fresh instance genuinely sees nothing"
    out = _open(book, [_row("app.acme.net")])
    assert out["unrecorded_hosts"] == [] and book.ensured >= 1


# ---- get / close ------------------------------------------------------------------------


def test_get_returns_the_stored_run_with_its_DNS_blockers():
    book = FakeBook(mappings=[_mapping("app.acme.net")])
    opened = _open(book, [_row("app.acme.net"), _row("ghost.acme.net")])
    got = domain_audit.get_dns_completeness_audit(inventory=book.reopen(), run_uuid=opened["uuid"])
    assert got["run"] == opened["run"] and got["status"] == "open"
    assert got["blockers"] == opened["blockers"] != []
    assert got["apex"] == APEX and got["unrecorded_hosts"] == ["ghost.acme.net"]


def test_get_finds_a_run_filed_by_a_PREVIOUS_dispatch():
    """`get_audit_run` is a bare `has_path` with no freshen of its own, so without `_current` this 404s on
    every run on the book — half the lifecycle unusable the moment it is deployed."""
    book = FakeBook(mappings=[_mapping("app.acme.net")])
    opened = _open(book, [_row("app.acme.net")])
    nxt = book.reopen()
    assert nxt.get_audit_run(opened["uuid"]) is None, "precondition: a fresh instance cannot see it"
    assert domain_audit.get_dns_completeness_audit(inventory=nxt, run_uuid=opened["uuid"])["uuid"] \
        == opened["uuid"]


def test_close_refuses_while_a_host_is_unrecorded_then_grants_once_it_is_dispositioned():
    """One refusal shape, `physical`'s: `AuditRunNotClosable` carrying the DNS gate's own blockers. And
    the disposition that clears it is a MARK — a host since correctly FILED does not clear a frozen run,
    because that is a change to the book's record of the world which only a new reconcile can confirm."""
    from physical.audit_run import AuditRunNotClosable

    book = FakeBook(mappings=[_mapping("app.acme.net")])
    opened = _open(book, [_row("app.acme.net"), _row("ghost.acme.net")])
    with pytest.raises(AuditRunNotClosable) as e:
        domain_audit.close_dns_completeness_audit(inventory=book, signer=FakeSigner(),
                                                  run_uuid=opened["uuid"])
    assert any("ghost.acme.net" in b for b in e.value.blockers)
    assert len(book.filed_runs) == 1, "the refused close filed nothing"

    audit.mark_finding_external(inventory=book, signer=FakeSigner(), provider="cloudflare", project=APEX,
                                kind="dns_host", resource_id="ghost.acme.net",
                                reason="the vendor's demo box", marked_at=NOW, committed_at=NOW)
    closed = domain_audit.close_dns_completeness_audit(inventory=book, signer=FakeSigner(),
                                                      run_uuid=opened["uuid"], closed_at=LATER)
    assert closed["status"] == "closed" and closed["closed_by"] == CUSTODIAN
    assert closed["uuid"] == opened["uuid"], "a close is the same run, advanced — never a new record"
    assert book.filed_runs[-1][2] == LATER, "one moment: the judgement, the stamp and the commit"


def test_the_closed_claim_says_what_it_did_NOT_establish():
    """`domain_closed_claim`'s qualification, carried on the immutable record: closing this run says
    nothing about whether the recorded hosts reach a running service. An unqualified claim would let a
    console render this as "the DNS of this apex is correct", which nothing here checked."""
    book = FakeBook(mappings=[_mapping("app.acme.net")])
    opened = _open(book, [_row("app.acme.net")])
    closed = domain_audit.close_dns_completeness_audit(inventory=book, signer=FakeSigner(),
                                                       run_uuid=opened["uuid"], closed_at=LATER)
    assert "audit_cnames" in closed["closed_claim"], "it names the audit it is NOT making"
    assert "CNAME/A/AAAA" in closed["closed_claim"]


# ---- the two lifecycles cannot be crossed -----------------------------------------------


def _service_run(book):
    """A SERVICE-surface run on the same book, filed through the cloud-footprint tool — both surfaces
    share one `audit_runs/` folder, which is why a uuid alone does not say which audit a run belongs to."""
    def discover(project):
        return [{"kind": "cloudrun_service", "id": "acme-worker"}], []

    book.list_cloudrun_services = lambda: []
    book.assets_by_folder = lambda: {}
    book.get_asset = lambda stem: {}
    return audit.open_audit(discover=discover, inventory=book, signer=FakeSigner(), project=PROJECT,
                            started_at=NOW, committed_at=NOW)


def test_a_DNS_run_read_through_the_SERVICE_tools_is_REFUSED():
    """§6b at the tool boundary. `physical` already dispatches the close GATE on the run's frozen surface,
    so nothing would be judged wrongly — but a console that reads a DNS run through `get_audit` renders it
    under the cloud-footprint heading, and that rendering is the false all-clear. MUTATION CAUGHT:
    dropping the `_run_of_surface` check (the run is found and answered for)."""
    book = FakeBook(mappings=[_mapping("app.acme.net")])
    opened = _open(book, [_row("app.acme.net")])
    with pytest.raises(audit.WrongAuditSurface) as e:
        audit.get_audit(inventory=book, run_uuid=opened["uuid"])
    assert e.value.found == "dns" and e.value.expected == "service"
    assert "get_dns_completeness_audit" in str(e.value), "the refusal names the tool that does answer"
    with pytest.raises(audit.WrongAuditSurface):
        audit.close_audit(inventory=book, signer=FakeSigner(), run_uuid=opened["uuid"])


def test_a_SERVICE_run_read_through_the_DNS_tools_is_REFUSED():
    book = FakeBook()
    opened = _service_run(book)
    with pytest.raises(audit.WrongAuditSurface) as e:
        domain_audit.get_dns_completeness_audit(inventory=book, run_uuid=opened["uuid"])
    assert e.value.found == "service" and e.value.expected == "dns"
    assert "get_audit" in str(e.value)
    with pytest.raises(audit.WrongAuditSurface):
        domain_audit.close_dns_completeness_audit(inventory=book, signer=FakeSigner(),
                                                  run_uuid=opened["uuid"])


def test_a_legacy_run_with_NO_surface_field_still_reads_as_a_SERVICE_run():
    """§6a's instruction to D4, driven: absent must keep reading `service` — a true statement about every
    run filed before the field existed, not a default. Backfilling one is refused by the record layer
    (`surface` is in RECORDED_DISCOVERY), so this is the only reading that leaves those runs usable."""
    book = FakeBook()
    opened = _service_run(book)
    legacy = {k: v for k, v in book.store.runs[opened["uuid"]].items() if k != "surface"}
    book.store.runs[opened["uuid"]] = legacy
    assert audit.get_audit(inventory=book.reopen(), run_uuid=opened["uuid"])["surface"] == "service"
    with pytest.raises(audit.WrongAuditSurface):
        domain_audit.get_dns_completeness_audit(inventory=book.reopen(), run_uuid=opened["uuid"])


def test_the_standing_blockers_are_the_runs_OWN_surfaces_gate():
    """`_standing` reads `blockers_for`, which dispatches on the record's frozen `surface`. With
    `close_blockers` (the SERVICE gate) hard-coded there instead — which is what it read before this
    change — a DNS run reaches a gate that demands the SERVICE surface's carried completeness terms and
    cannot answer at all. MUTATION CAUGHT: `blockers_for` → `close_blockers` in `_standing`.

    The wrong gate REFUSES here rather than returning a wrong list, which is `_CARRIED_COMPLETENESS`
    working: the terms a re-judging cannot re-derive are required rather than defaulted, precisely so that
    asking one surface's statement the other's question cannot be answered by inventing the difference."""
    from physical.audit_run import close_blockers
    from physical.domain_audit_run import domain_close_blockers

    book = FakeBook(mappings=[_mapping("app.acme.net")])
    out = _open(book, [_row("app.acme.net"), _row("ghost.acme.net")])
    assert out["blockers"] == domain_close_blockers(out["run"], marks=[])
    with pytest.raises(ValueError, match="completeness is INCOMPLETE"):
        close_blockers(out["run"], marks=[])


# ---- the mark scope trap -----------------------------------------------------------------


def _ctx():
    return ToolContext(signer=FakeSigner(), config=audit.AuditConfig(project=PROJECT))


def test_a_DNS_mark_with_a_forgotten_project_is_REFUSED_not_scoped_to_the_GCP_PROJECT():
    """THE TRAP. `project` is a cloud project on one surface and an APEX on the other, and
    `externally_managed` cannot tell them apart — both are strings. The adapter's `setdefault("project",
    cfg.project)` therefore answered a forgotten `project=` with a value that is wrong in a way no layer
    below can see: a valid, anchored, IMMUTABLE mark, out of every DNS run's frame, disposing of nothing,
    reported as filed with a kuri and a path.

    MUTATION CAUGHT: restoring `params.setdefault("project", cfg.project)` unconditionally. The message is
    asserted and not merely the refusal, because the containment wall behind this line refuses the widened
    default too — for a DIFFERENT reason — so anything less specific would leave the narrowing untested."""
    with pytest.raises(ValueError, match="cloud project is NOT a default here"):
        dispatch("mark_finding_external", _ctx(),
                 {"kind": "dns_host", "provider": "cloudflare", "resource_id": "ghost.acme.net",
                  "reason": "the vendor's demo box"})


def test_naming_only_the_KIND_is_still_a_DNS_ask_and_still_gets_no_gcp_project():
    """Either coordinate is enough to recognize the surface. An ask naming `kind="dns_host"` and no
    provider is asking about DNS with half its scope missing — completing it from the service surface's
    config is exactly the silent wrong answer. MUTATION CAUGHT: narrowing `_is_dns_mark` to the provider."""
    with pytest.raises(ValueError, match="cloud project is NOT a default here"):
        dispatch("mark_finding_external", _ctx(),
                 {"kind": "dns_host", "resource_id": "ghost.acme.net", "reason": "theirs"})


def test_a_dns_host_mark_may_not_be_filed_under_the_gcp_provider():
    """The mark's uuid5 is over `provider:project:kind:resource_id`, so a `dns_host` mark at
    `provider="gcp"` — which is what an ask naming only the kind gets, `gcp` being this module's
    DEFAULT_PROVIDER — is a DIFFERENT record from the one any DNS run consults. MUTATION CAUGHT: dropping
    the kind↔provider rule from `_check_mark_scope`."""
    book = FakeBook()
    with pytest.raises(ValueError, match="scoped to provider"):
        audit.mark_finding_external(inventory=book, signer=FakeSigner(), project=APEX,
                                    kind="dns_host", resource_id="ghost.acme.net", reason="theirs")
    assert book.filed_marks == [], "a refused mark files nothing"


def test_a_cloudflare_mark_whose_host_is_not_under_its_apex_is_REFUSED():
    """The wall that still stands if the adapter's default is ever widened again: on this surface the
    scope IS an apex and the resource IS a host beneath it, so the forgotten-apex case is arithmetic
    (`dns_reconcile.under_apex`) rather than a judgement call. MUTATION CAUGHT: dropping the containment
    rule, or repairing the scope by inferring the apex from the host."""
    book = FakeBook()
    with pytest.raises(ValueError, match="not under project"):
        audit.mark_finding_external(inventory=book, signer=FakeSigner(), provider="cloudflare",
                                    project=PROJECT,     # the GCP project, as the old default supplied
                                    kind="dns_host", resource_id="ghost.acme.net", reason="theirs")
    assert book.filed_marks == []


def test_a_correctly_scoped_DNS_mark_files_and_disposes_of_the_run_that_raised_it():
    """The negative control, and the proof that ONE marking tool serves both surfaces: the same
    `mark_finding_external` files the `externally_managed` record at the DNS coordinates, and the run it
    dispositions becomes closable."""
    book = FakeBook(mappings=[_mapping("app.acme.net")])
    opened = _open(book, [_row("app.acme.net"), _row("ghost.acme.net")])
    out = audit.mark_finding_external(inventory=book, signer=FakeSigner(), provider="cloudflare",
                                      project=APEX, kind="dns_host", resource_id="ghost.acme.net",
                                      reason="the vendor's demo box", marked_at=NOW,
                                      run_uuid=opened["uuid"], committed_at=NOW)
    assert out["mark"]["provider"] == "cloudflare" and out["mark"]["project"] == APEX
    assert book.store.runs[opened["uuid"]] == opened["run"], "the run record is untouched"
    got = domain_audit.get_dns_completeness_audit(inventory=book, run_uuid=opened["uuid"])
    assert got["blockers"] == [] and got["marks_out_of_frame"] == []


def test_the_SERVICE_surfaces_project_default_still_works():
    """The other negative control — the default is narrowed, not removed, and a cloud-footprint mark filed
    from a console that never names the tenant project must keep working."""
    book = FakeBook()
    ctx = _ctx()
    ctx.stack = None
    captured = {}

    def fake_live_inventory(cfg, _ctx):
        captured["project"] = cfg.project
        return book

    original = audit.live_inventory
    audit.live_inventory = fake_live_inventory
    try:
        out = dispatch("mark_finding_external", ctx,
                       {"kind": "cloudrun_service", "resource_id": "vendor-analytics",
                        "reason": "the analytics vendor runs it"})
    finally:
        audit.live_inventory = original
    assert out["mark"]["project"] == PROJECT == captured["project"]


def test_audited_at_is_stamped_by_the_hand_and_refused_from_the_ask():
    """The new hand-stamped name this build adds. A caller who set it believes they set it, and a console
    showing "as of <a moment the ask chose>" beside findings read at a different one dates its own
    evidence wrongly. MUTATION CAUGHT: leaving `audited_at` out of `HAND_STAMPED_PARAMS`."""
    assert "audited_at" in audit.HAND_STAMPED_PARAMS
    with pytest.raises(ValueError, match="stamped by the hand itself"):
        dispatch("audit_cname_service_reachability", _ctx(), {"audited_at": "2020-01-01T00:00:00Z"})


@pytest.mark.parametrize("kind,params", [
    ("open_dns_completeness_audit", {"started_at": "2020-01-01T00:00:00Z", "apex": APEX}),
    ("open_dns_completeness_audit", {"opened_by": "5SomebodyElse", "apex": APEX}),
    ("close_dns_completeness_audit", {"closed_by": "5SomebodyElse", "run_uuid": "r"}),
    ("close_dns_completeness_audit", {"closed_at": "2020-01-01T00:00:00Z", "run_uuid": "r"}),
])
def test_no_dns_tool_lets_an_ask_name_the_actor_or_the_moment(kind, params):
    with pytest.raises(ValueError, match="stamped by the hand itself"):
        dispatch(kind, _ctx(), params)


# ---- THE TWO CNAME AUDITS ARE NOT THE SAME AUDIT (§6b) -----------------------------------


def _real_book(tmp_path):
    from _invkit import ChainedMnembook, make_book

    book = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    book.define_cloudrun_type(signer="cust", committed_at=NOW)
    book.define_domain_mapping_type(signer="cust", committed_at=NOW)
    return book


def _publish(book, host, ref, *, status="running"):
    """A running service and the mapping that names it — the shape a healthy publish leaves behind."""
    from physical.cloudrun import build_cloudrun_service
    from physical.domain_mapping import build_domain_mapping
    from physical.inventory import service_record_path

    record = build_cloudrun_service("worker", ref, ingress="public",
                                    project_uuid="ab12cdef-0000-0000-0000-000000000001",
                                    code_book="code-book-aaaa", status=status)
    book.file_cloudrun_service(record, signer="cust", committed_at=NOW)
    book.file_domain_mapping(build_domain_mapping(host, ref, APEX, resource_kind="service",
                                                 service_yobj=service_record_path(record)),
                             signer="cust", committed_at=NOW, held_domains={APEX})
    return record


def test_a_CLEAN_reachability_audit_over_an_apex_FULL_OF_UNRECORDED_HOSTS(tmp_path):
    """§6b, driven end to end against a REAL book: the fixture where the two audits must not be confused.

    The book records ONE mapping and it reaches a RUNNING service — so the reachability audit is clean and
    correct. Live DNS carries three more hosts nobody filed a mapping for — so the completeness audit is
    full of findings and correct. A surface that rendered these as one claim would report "cnames: OK"
    over an apex with three unrecorded hosts on it, which is the false all-clear this build exists to
    prevent.

    Both results are true. What makes them safe to show side by side is that neither can be read as the
    other: the tokens differ, each states its own question, each states what it did not establish and
    NAMES the other tool, and the two dicts share no verdict key."""
    book = _real_book(tmp_path)
    _publish(book, "app.acme.net", "svc-a")

    reach = domain_audit.audit_cname_service_reachability(inventory=book, audited_at=NOW)
    completeness = _open(book, [_row("app.acme.net"), _row("ghost.acme.net"),
                                _row("old.acme.net"), _row("demo.acme.net")])

    assert reach["ok"] is True and reach["dangling"] == [] and reach["unresolved_services"] == []
    assert reach["all_mappings_dispositioned"] is True and reach["mappings_audited"] == 1
    assert sorted(completeness["unrecorded_hosts"]) == ["demo.acme.net", "ghost.acme.net",
                                                        "old.acme.net"]
    assert completeness["blockers"] != []

    # …and the two results SAY different things.
    assert reach["audit"] == "cname_service_reachability"
    assert completeness["audit"] == "dns_completeness"
    assert reach["question"] != completeness["question"]
    assert "open_dns_completeness_audit" in reach["does_not_answer"], (
        "the clean report names the audit whose findings it cannot see")
    assert "audit_cname_service_reachability" in completeness["does_not_answer"]

    shared = set(reach) & set(completeness)
    assert shared == {"audit", "question", "does_not_answer"}, (
        "the ONLY keys the two results share are the three that say which audit each one is — a template "
        "written against one cannot render the other's numbers under its own heading")
    assert not ({"complete", "completeness", "closed", "unrecorded_hosts", "blockers"} & set(reach)), (
        "and the reachability result carries no completeness vocabulary at all")


def test_the_reachability_audit_finds_a_DANGLING_cname_the_completeness_audit_cannot_see(tmp_path):
    """The mirror image, and the reason both are needed: a host that IS recorded, IS live in DNS, and
    points at a service that was deliberately stopped. The completeness audit calls that surface CLOSED —
    correctly, since every live host is recorded — while the reachability audit reports the finding."""
    book = _real_book(tmp_path)
    _publish(book, "app.acme.net", "svc-a", status="idle")     # deliberately suspended

    reach = domain_audit.audit_cname_service_reachability(inventory=book, audited_at=NOW)
    completeness = _open(book, [_row("app.acme.net")])

    assert reach["ok"] is False
    assert [d["host"] for d in reach["dangling"]] == ["app.acme.net"]
    assert reach["dangling"][0]["service_status"] == "idle"
    assert completeness["unrecorded_hosts"] == [] and completeness["blockers"] == [], (
        "the completeness audit is clean and RIGHT to be — it asks a different question")
    assert "running" in reach["summary"] or "NOT ok" in reach["summary"]


def test_the_reachability_tool_reports_what_Inventory_audit_cnames_reports(tmp_path):
    """The exposure itself: the tool's numbers are the book method's own, never a second derivation. Built
    by calling `Inventory.audit_cnames` DIRECTLY over the same book — the method that has had no
    production caller since it was written."""
    book = _real_book(tmp_path)
    _publish(book, "app.acme.net", "svc-a")
    _publish(book, "ghost.acme.net", "svc-ghost", status="retired")

    direct = book.audit_cnames()
    out = domain_audit.audit_cname_service_reachability(inventory=book, audited_at=NOW)
    assert out["ok"] == direct.ok
    assert out["all_mappings_dispositioned"] == direct.complete
    assert out["mappings_audited"] == direct.audited == 2
    assert out["summary"] == direct.summary() and out["resolution"] == direct.resolution()
    assert [d["host"] for d in out["dangling"]] == [d["mapping"]["host"] for d in direct.dangling]
    assert out["audited_at"] == NOW and out["include_retired"] is False


def test_include_retired_is_the_book_methods_own_parameter(tmp_path):
    """A retired mapping's service is legitimately gone, so it is excluded by default — resolving it
    manufactures findings out of correctly finished work. The parameter is passed through, not
    reinterpreted."""
    from physical.domain_mapping import build_domain_mapping

    book = _real_book(tmp_path)
    book.file_domain_mapping(build_domain_mapping("gone.acme.net", "svc-gone", APEX,
                                                  resource_kind="service", status="retired"),
                             signer="cust", committed_at=NOW, held_domains={APEX})
    assert domain_audit.audit_cname_service_reachability(inventory=book)["mappings_audited"] == 0
    assert domain_audit.audit_cname_service_reachability(
        inventory=book, include_retired=True)["mappings_audited"] == 1


# ---- registration + live wiring ----------------------------------------------------------


@pytest.mark.parametrize("kind", ["open_dns_completeness_audit", "get_dns_completeness_audit",
                                  "close_dns_completeness_audit", "audit_cname_service_reachability"])
def test_every_tool_is_REGISTERED_and_DISPATCHABLE(kind):
    """A tool nobody can dispatch is not a tool. `dispatch` raises `ToolNotFound` for an unknown kind, so
    reaching the live seam's 501 instead is what proves the registration — and the registry is the only
    door: it has no fallback and no synthesis."""
    assert kind in TOOLS
    try:
        dispatch(kind, ToolContext(signer=FakeSigner()), {"apex": APEX, "run_uuid": "r"})
    except ToolNotFound:  # pragma: no cover — the failure this test exists to catch
        raise
    except (NotImplementedError, TypeError):
        pass


def test_live_dns_probe_refuses_without_an_apex_rather_than_listing_some_other_zone():
    with pytest.raises(NotImplementedError, match="no apex to audit"):
        domain_audit.live_dns_probe(ToolContext(signer=FakeSigner()), "")


def test_live_dns_probe_fails_CLOSED_with_no_token_and_names_the_tenant_secret():
    """An empty zone reconciles with NOTHING unrecorded. Fabricating one where the token is missing is the
    single most dangerous fake on this surface, so the refusal is typed (→ 501) and it names the secret
    that went unwired. MUTATION CAUGHT: returning a probe that answers `([], [])`."""
    with pytest.raises(NotImplementedError) as e:
        domain_audit.live_dns_probe(ToolContext(signer=FakeSigner()), APEX)
    assert domain_audit.CF_TOKEN_SECRET == "cloudflare-api-token"
    assert "cloudflare-api-token" in str(e.value)


def test_live_dns_probe_binds_the_READ_ONLY_reader_and_never_the_zone_WRITER():
    """§6c: the audit gets `CloudflareDnsReader`, whose transport seam is `get(path)` — no method
    parameter and no payload parameter, so a write is not something it declines to do, it is something it
    has no way to say. `publish.CloudflareZone` keeps every write. MUTATION CAUGHT: building the probe out
    of the zone client for convenience."""
    from custodian_toolbox.tools.deploy import DeployConfig

    ctx = ToolContext(signer=FakeSigner(), config=DeployConfig(cf_token="tok"))
    probe = domain_audit.live_dns_probe(ctx, APEX)
    assert callable(probe)
    cell = probe.__closure__
    readers = [c.cell_contents for c in cell
               if type(c.cell_contents).__name__ == "CloudflareDnsReader"]
    assert readers, "the probe closes over the read-only reader"
    for banned in ("create_cname", "create_record", "delete_record"):
        assert not hasattr(readers[0], banned), f"the audit's client must not be able to {banned}"


def test_the_dns_mark_coordinates_are_physicals_own():
    """The copied-by-value constants, pinned against the definitions they were copied from — the same
    treatment `domain_mapping.SERVING_SERVICE_STATUSES` gets. A drift here would put the scope guard and
    the reconcile on different words for one surface."""
    from physical.dns_reconcile import DNS_HOST_KIND, DNS_PROVIDER

    assert audit.DNS_MARK_PROVIDER == DNS_PROVIDER and audit.DNS_MARK_KIND == DNS_HOST_KIND
