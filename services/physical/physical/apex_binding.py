"""`bind_apex` — bringing a BARE APEX online, as the custodian's own act.

**WHY THIS MODULE EXISTS, stated as the four out-of-band acts it replaces.** Bringing `mnembyte.net`
online on 2026-08-12 was done ENTIRELY BY HAND, because the estate had no path for an apex and every tool
that could have had one correctly declined:

  * `physical.publish.fulfil_link_domain` refuses an apex BY NAME (`held_domain.apex_offer_refusal`): "an
    apex-level binding is the custodian's own act, never something an offer about the hosts under it
    grants". That refusal is right, and it points at a tool that did not exist.
  * `expose_service` publishes a SUBDOMAIN — `physical.appengine.expose_appengine` writes ONE unproxied
    CNAME to `ghs.googlehosted.com`, and a zone root cannot hold a CNAME at all (RFC 1034 §3.6.2).
  * `tools.inventory.file_infra_record` covers storage/device/service/credential/location — not
    `domain_mapping`, so there was not even a way to write down what the hand had done.

So four acts were performed out of band: the A/AAAA records at the zone root, the App Engine domain
mapping, a dispatch rule, and — the one with a lasting cost — NO RECORD AT ALL. The DNS completeness audit
has reported that apex as `1 UNRECORDED` ever since, which is exactly right and exactly useless: the audit
can only say a live host is unaccounted for, never bind it. This function is the act those refusals point
at, and its last step is the record that closes the audit finding.

**THE ORDER OF THE GATES IS THE DESIGN.** Each one runs before anything it could have prevented, so a
refusal at any gate leaves the zone, gcloud AND the book untouched — a property `tests/test_apex_binding.py`
asserts against the fakes' own call lists rather than against this docstring:

  a. NOT AN APEX → `link_domain`. The predicate is `held_domain.is_apex`, INVERTED — the same function
     `apex_offer_refusal` reads to refuse the opposite case, so the two tools cannot both refuse a name (no
     path at all) or both accept one (an operator's offer reaching the zone root).
  b. NOT HELD → `attach_apex`. There is no zone here to write into.
  c. NOT VERIFIED for THIS HAND → `verify_apex`, and this gate is the point of the whole module. Without
     it App Engine answers `IAM_PERMISSION_DENIED on appengine.applications.update`, which names the wrong
     resource and the wrong remedy; on the live bring-up that sentence bought a `roles/appengine.appAdmin`
     grant that changed nothing, after a human had already approved the request. Site Verification
     ownership is per-PRINCIPAL (`physical.site_verification`), so the question is whether the hand is an
     owner — not whether somebody is.
  d. OCCUPIED BY ANOTHER RESOURCE → the EXISTING occupancy derivation (`domain_mapping.
     check_host_publishable`), reused and not re-derived. A same-resource re-bind is a refresh.
  e. THE PLATFORM MAPPING, whose answer carries the REQUIRED DNS RECORDS. They are parsed
     (`appengine.required_dns_records`) and never hard-coded: Google's apex front-end addresses are
     Google's to rotate, and a constant in this repo would point a zone root at the wrong place with every
     gate green, because nothing would have asked.
  f. DNS at the ZONE ROOT, `proxied=False` on every record — App Engine routes by Host header and a proxied
     record answers 404.
  e2. SETTLE THE CERTIFICATE (`settle_certificate`), which is why this sequence is not a straight line. The
     mapping mints a managed certificate the moment it is created and starts validating it against DNS that
     does not exist yet; when that validation fails the pending certificate NEVER retries to a conclusion —
     measured on the live bring-up at TEN HOURS unissued, with the apex serving HTTP 200 and no HTTPS at
     all. The ordering is forced in both directions (create to learn the records, records to validate the
     certificate), so the mapping is re-created ONCE after DNS lands, and never when a certificate has
     already issued.
  g. DISPATCH, MERGED — into the rule set ALREADY IN FORCE, from whichever source can state it. A dispatch
     write REPLACES THE ENTIRE RULE SET, so a file that does not carry every existing rule silently unroutes
     every other host in the project. A checked-in `dispatch.yaml` states that set when one exists and wins
     when it is given; `mnembyte.net` proved the estate cannot assume one does — its two live rules exist
     ONLY inside App Engine, because the file that produced them was hand-written in a temp directory during
     the manual bring-up and is gone. So the platform itself is the fallback source
     (`resolve_dispatch_source`), and the refusal is kept for the case where NEITHER can be obtained.
  h. THE RECORD, through `commission.commission_domain_mapping` — the same writer `link_domain` uses, so
     the mapping-write sequence gates (carry-forward, permanence, occupancy) apply unchanged.

**IDEMPOTENT BY CONSTRUCTION.** A re-bind of an already-bound apex is a supported act, not an error: the
mapping is reused and described, the DNS records are replaced, the dispatch merge is a no-op, and the
record supersedes its predecessor at the same deterministic uuid. That matters because the first population
this tool has to serve is apexes that are ALREADY live and unrecorded — running it against one must be
safe, or nobody will run it.

Every infra seam is INJECTED — `dns` (the zone client), `runner` (gcloud, `(argv) -> (rc, text)`), `sv`
(Site Verification), and `read_dispatch`/`write_dispatch` — so the whole path runs offline under a unit
test, exactly like `physical.publish` and `physical.appengine`.
"""
from __future__ import annotations

from typing import Any, Callable, Optional, Tuple

from .appengine import (AppEngineError, dispatch_rules_from_describe, domain_mapping_exists,
                        gcloud_app_describe_json_argv, gcloud_domain_mapping_create_argv,
                        gcloud_domain_mapping_describe_argv, gcloud_domain_mappings_list_argv,
                        gcloud_dispatch_deploy_argv, merge_dispatch_rule, render_dispatch_yaml,
                        required_dns_records)
from .domain_mapping import check_host_publishable, normalize_host
from .held_domain import is_apex

# The App Engine environments a bind can be asked for. Carried and CHECKED rather than merely reported: the
# two environments differ in how long a managed certificate takes to answer, so the warning this function
# returns is written from it, and an unrecognised value would silently produce the standard-environment
# advice for a flex app.
AE_ENVIRONMENTS = ("standard", "flex")

# The reserved App Engine service every unmatched host already falls through to. A bind onto `default`
# needs no dispatch rule — adding one would be dead weight at best.
AE_DEFAULT_SERVICE = "default"

# The mapping kind an App Engine binding is recorded under — the SAME vocabulary term `expose_appengine`'s
# subdomain path files (`domain_mapping.MAPPING_KINDS`), because the mechanism is the same one. The apex
# differs only in the RECORDS it requires, which is a fact about DNS, not about the platform binding.
APEX_MAPPING_KIND = "appengine_domain_mapping"

MAPPING_CREATED = "created"
MAPPING_ALREADY_PRESENT = "already_present"

# What step (e2) did about the mapping's managed certificate — see `settle_certificate`.
CERT_ISSUED = "issued"              # a certificate is already issued; NOTHING was touched
CERT_NOT_MANAGED = "not_managed"    # no certificate and none pending — nothing to settle
CERT_RECREATED = "recreated"        # a pending-with-no-certificate stall: the mapping was re-created ONCE

DISPATCH_MERGED = "merged"
DISPATCH_UNCHANGED = "unchanged"
DISPATCH_NOT_NEEDED = "not_needed"      # the bind targets `default`, the fall-through

# WHERE THE RULE SET BEING MERGED INTO CAME FROM — reported on the answer, because the two sources do not
# cost the same and a caller cannot otherwise tell which one it got. See `resolve_dispatch_source`.
DISPATCH_SOURCE_FILE = "file"           # a checked-in dispatch.yaml, merged TEXTUALLY (comments preserved)
DISPATCH_SOURCE_PLATFORM = "platform"   # rendered from `gcloud app describe` (complete; no comments to keep)


class ApexBindingError(ValueError):
    """A bind could not proceed. A `ValueError` so that callers already catching this package's refusals
    (`DomainMappingError` is one too) catch these as well — every instance is a refusal that names the tool
    or the act that resolves it."""


def _refuse(message: str) -> None:
    raise ApexBindingError(message)


def bind_apex(*, inventory: Any, apex: str, resource_id: str, project: str,
              dns: Any, runner: Callable[[list], Tuple[int, str]], sv: Any,
              service: Optional[str] = None, ae_env: str = "standard",
              owner: str, committed_at: Optional[str] = None, signer: Any = None,
              read_dispatch: Optional[Callable[[], str]] = None,
              write_dispatch: Optional[Callable[[str], Any]] = None,
              dispatch_deploy_path: str = "dispatch.yaml") -> dict:
    """Bind a bare APEX to an App Engine resource and RECORD it. Returns a dict naming each step's outcome
    (what was created versus what was already present).

    `owner` is the CUSTODIAN — an apex binding is their own act, and there is no requester to take it from.
    It is required for `fulfil_link_domain`'s reason: a mapping with no owner reads UNKNOWN forever, which
    the occupancy gate then refuses to everybody, the custodian included.

    `signer` rides through to `commission_domain_mapping` (the book write is signed like every other); it is
    the only argument here that is not part of the decision.

    `read_dispatch` is OPTIONAL for a named service and `write_dispatch` is not: the rule set being merged
    into can come from a file OR from the platform (`resolve_dispatch_source`, and `dispatch_source` on the
    answer says which), but the merged result has to be materialised somewhere for the deploy to send it.

    Read the module docstring for the gate order and for why each gate is where it is."""
    from .commission import commission_domain_mapping  # noqa: PLC0415 — cycle (commission imports records)

    apex = normalize_host(apex)
    resource_id = (resource_id or "").strip()
    owner = (owner or "").strip()
    service = (service or "").strip() or None
    ae_env = (ae_env or "").strip().lower()

    if not apex:
        _refuse("bind_apex needs the apex to bind (the zone root, e.g. mnembyte.net)")
    if not resource_id:
        _refuse(f"bind_apex needs the `resource_id` {apex} is being bound to — a mapping that names no "
                f"resource is the unresolvable cname the DNS audit exists to FIND, not one to manufacture")
    if not project:
        _refuse("bind_apex needs the GCP `project` (App Engine domain mappings are per-project, and the "
                "ambient one is never assumed)")
    if not owner:
        _refuse(f"bind_apex needs `owner` — the custodian binding {apex}. A mapping filed with no owner "
                f"reads UNKNOWN forever (never 'unowned'), so the occupancy gate would refuse every later "
                f"write on this apex, this custodian's own included, until somebody states an owner by hand.")
    if ae_env not in AE_ENVIRONMENTS:
        _refuse(f"ae_env={ae_env!r} is not one of {AE_ENVIRONMENTS} — the environment decides how long the "
                f"managed certificate takes to answer, so an unrecognised one would report the wrong wait")
    if sv is None:
        _refuse(f"bind_apex needs the Site Verification seam `sv` to establish that this hand OWNS {apex}. "
                f"It is not optional here: an unverified apex makes `gcloud app domain-mappings create` "
                f"fail as `IAM_PERMISSION_DENIED` on `appengine.applications.update`, which names neither "
                f"the real problem nor its remedy. A bind that could not ask is a bind that does not run.")

    held, offered = inventory.held_domains(), inventory.offered_apexes()

    # (a) NOT AN APEX → `link_domain`. `is_apex` is the same predicate `apex_offer_refusal` reads to refuse
    # the mirror case, inverted here rather than restated — see `held_domain.is_apex`.
    if not is_apex(apex, held=held, offered=offered):
        _refuse(f"{apex} is a HOST UNDER an apex, not an apex — `bind_apex` writes A/AAAA records at a ZONE "
                f"ROOT and claims the whole zone's name in the project, which is not what binding one name "
                f"under it should do. Bind a host with `link_domain` (or `expose_service`), which cuts the "
                f"single unproxied CNAME that mechanism actually needs.")

    # (b) NOT HELD → `attach_apex`. Before DNS, before gcloud: there is no zone here to write into.
    if apex not in {normalize_host(a) for a in held}:
        _refuse(f"this custodian does not HOLD {apex} — there is no zone here to create records in, and no "
                f"record for this binding to hang off. Record the apex first with `attach_apex` (which is "
                f"where the zone id and the credential pointer are stated), then bind it.")

    # (c) NOT VERIFIED → `verify_apex`, BEFORE anything reaches DNS or gcloud. THE GATE THIS MODULE EXISTS
    # FOR; ownership is per-principal, so "somebody verified it in Search Console" is not a state the hand
    # can work in.
    _refuse_unverified(sv, apex=apex, project=project)

    # (d) OCCUPANCY, through the existing derivation. A DIFFERENT resource at this apex is a re-point and is
    # judged by `check_host_publishable` — the same function the publish pre-flight and `link_domain` use,
    # which refuses a host the book records as somebody else's. The SAME resource is a refresh: the whole
    # idempotent re-bind path (a re-run to fix DNS, or to record an apex bound by hand) lands here.
    existing = inventory.domain_mapping_for(apex)
    if existing is not None and (existing.get("resource_id") or "") != resource_id:
        check_host_publishable(existing, owner)

    # (e) THE PLATFORM MAPPING. The required records come from its answer — see `required_dns_records`.
    argvs: list = []

    def _run(argv: list, what: str) -> str:
        argvs.append(argv)
        rc, out = runner(argv)
        if rc != 0:
            raise ApexBindingError(f"{what} failed (rc={rc}): {(out or '')[-400:]}")
        return out or ""

    listed = _run(gcloud_domain_mappings_list_argv(project=project),
                  f"listing App Engine domain mappings in {project}")
    if domain_mapping_exists(listed, apex):
        mapping = MAPPING_ALREADY_PRESENT
        mapping_output = _run(gcloud_domain_mapping_describe_argv(domain=apex, project=project),
                              f"`gcloud app domain-mappings describe {apex}`")
    else:
        mapping = MAPPING_CREATED
        mapping_output = _run(gcloud_domain_mapping_create_argv(domain=apex, project=project),
                              f"`gcloud app domain-mappings create {apex}`")
    records = required_dns_records(mapping_output)
    if not records:
        raise ApexBindingError(
            f"the App Engine domain mapping for {apex} reported NO required DNS records, so this bind does "
            f"not know what to write at the zone root — and it will not guess. The addresses an apex "
            f"mapping needs are Google's, they are theirs to rotate, and a set remembered in this repo "
            f"would point {apex} at whatever they used to be with every gate here green. Re-run "
            f"`gcloud app domain-mappings describe {apex} --project {project}` and read what it reports.")

    # (f) DNS AT THE ZONE ROOT. `proxied=False` on EVERY record: App Engine routes by Host header, and a
    # proxied record answers 404 — the same lesson `skills/mnem-domains/SKILL.md` records for host-routed
    # backends, and the one that costs an afternoon because the name resolves perfectly while it 404s.
    #
    # `replace` IS TRUE ONCE PER RECORD TYPE, NOT ONCE PER RECORD, and that distinction is load-bearing. A
    # replace LISTS the records of that type at that name and DELETES them before posting
    # (`CloudflareZone.create_record`) — so replacing on every write would delete the A record written a
    # moment earlier by this same loop, and an apex that Google says needs four A records would end up with
    # the last one. Replacing on the FIRST of each type clears whatever the zone held (which is what makes a
    # re-bind able to re-point) and then ACCUMULATES the rest of the set.
    written = _write_records(dns, apex, records)

    # (e2) SETTLE THE CERTIFICATE — the step the sequence cannot be a straight line without. Read
    # `settle_certificate`: the mapping mints a managed certificate the moment it is created, validation
    # fails against DNS that does not exist yet, and the pending certificate then never retries to a
    # conclusion. It runs AFTER the zone write (there is nothing to validate against before) and BEFORE the
    # dispatch and the record, so a bind that re-creates the mapping still routes and still files.
    certificate = settle_certificate(apex=apex, project=project, mapping_output=mapping_output, run=_run)
    if certificate["outcome"] == CERT_RECREATED:
        # The re-created mapping states its own required records. They are the same set in every case this
        # estate has seen — the addresses belong to the app, not to the mapping instance — but "in every
        # case seen" is not a property, and writing DNS that the CURRENT mapping does not ask for is the
        # exact failure this module refuses to inherit from a constant. So they are compared, and a
        # difference is written rather than assumed away.
        fresh = required_dns_records(certificate["output"])
        if fresh and fresh != records:
            records = fresh
            written = _write_records(dns, apex, fresh)

    # (g) DISPATCH. `default` is the fall-through every unmatched host reaches, so a bind onto it needs no
    # rule. For a NAMED service the rule is MERGED into the rule set already in force, never regenerated:
    # `gcloud app deploy dispatch.yaml` REPLACES THE WHOLE RULE SET for the project, so a file carrying only
    # this apex's rule silently unroutes every other host the app serves — including other tenants'. WHICH
    # rule set that is comes from `resolve_dispatch_source`, and it is reported on the answer.
    dispatch = DISPATCH_NOT_NEEDED
    dispatch_source = None
    if service and service.lower() != AE_DEFAULT_SERVICE:
        if write_dispatch is None:
            raise ApexBindingError(
                f"binding {apex} onto the NAMED service {service!r} needs a dispatch rule ({apex}/* → "
                f"{service}), so the write_dispatch seam is required — the merged rule set has to be "
                f"MATERIALISED somewhere for `gcloud app deploy` to send it. `default` is the only service "
                f"reachable without a dispatch rule, and this is not it.")
        dispatch_source, current = resolve_dispatch_source(
            read_dispatch=read_dispatch, project=project, apex=apex, service=service, run=_run)
        merged = merge_dispatch_rule(current, url=f"{apex}/*", service=service)
        if merged == current:
            dispatch = DISPATCH_UNCHANGED
        else:
            write_dispatch(merged)
            _run(gcloud_dispatch_deploy_argv(dispatch_yaml=dispatch_deploy_path, project=project),
                 f"`gcloud app deploy {dispatch_deploy_path}`")
            dispatch = DISPATCH_MERGED

    # (h) THE RECORD, through the writer `link_domain` uses. Going through `commission_domain_mapping` —
    # rather than assembling a yObj and filing it — is what subjects this write to the whole mapping-write
    # sequence: the owner/disposition/resource-kind carry-forwards, the mainnet permanence freeze, and the
    # occupancy gate again at file time. A record built here and filed directly would walk past all of them.
    #
    # `host` and `root_domain` are BOTH the apex, which `mapping_record_refusal` allows explicitly (`host ==
    # root` or `host.endswith("." + root)`) — an apex sits under itself.
    #
    # `target` carries the record data as the platform stated it, joined: a CNAME binding has one target and
    # an apex has a set, and reporting only the first would describe the zone wrongly. `dns_record_id` can
    # carry only ONE id — a KNOWN GAP, recorded rather than hidden: `fulfil_retire_domain` deletes a single
    # record by that id, so retiring an apex from the book alone would leave the rest of the set behind. The
    # full set is on this function's answer, and closing that gap is a change to the record type.
    filed = commission_domain_mapping(
        inventory, host=apex, resource_id=resource_id, root_domain=apex,
        tier="testnet", mapping_kind=APEX_MAPPING_KIND,
        target=", ".join(f"{r['type']} {r['content']}" for r in written) or None,
        dns_record_id=(written[0]["record_id"] or None) if written else None,
        held_domains=held, resource_kind="service", owner=owner,
        signer=signer, committed_at=committed_at)

    wait = ("a few minutes" if ae_env == "standard" else "up to an hour")
    return {
        "apex": apex, "resource_id": resource_id, "project": project,
        "service": service, "ae_env": ae_env,
        "verified": True,
        "mapping": mapping,
        "records": [{"type": t, "data": d} for t, d in records],
        "dns_records": written,
        "dispatch": dispatch,
        "dispatch_source": dispatch_source,
        "certificate": {k: v for k, v in certificate.items() if k != "output"},
        "mapping_uuid": filed.get("uuid"),
        "superseded": existing is not None,
        "argvs": argvs,
        "warnings": [
            f"App Engine serves {apex} over a MANAGED TLS certificate it provisions once the records above "
            f"resolve; on the {ae_env} environment allow {wait} after the zone-root write before the "
            f"certificate is ready.",
            f"the {len(written)} record(s) at {apex} are UNPROXIED — App Engine routes by Host header, and "
            f"a proxied record at the zone root answers 404 while resolving perfectly.",
        ],
    }


def resolve_dispatch_source(*, read_dispatch: Optional[Callable[[], str]], project: str, apex: str,
                             service: str, run: Callable[[list, str], str]) -> Tuple[str, str]:
    """Step (g)'s first half: decide WHICH rule set the new rule is merged into, and return
    `(source, text)`. Two sources, and the precedence between them is the design:

      1. **AN EXPLICIT FILE WINS whenever one is given** (`dep_dir`/`dispatch_path` at the tool boundary,
         `read_dispatch` here). `mnem-cloud/services/web/dispatch.yaml` is a real, checked-in, commented
         example, and a file that exists is the version-controlled source of record — so it goes on through
         the TEXTUAL `merge_dispatch_rule`, which exists precisely to preserve comments, rule order, and
         keys this code does not know about. Nothing about the platform read improves on that.
      2. **WITH NO FILE, THE PLATFORM.** `gcloud app describe --format=json` reports `dispatchRules`
         structurally; they are rendered back into a dispatch document IN THE ORDER REPORTED (first match
         wins) and the new rule is merged into that rendering.

    **WHAT THE PLATFORM SOURCE COSTS, AND WHAT IT CANNOT COST — the asymmetry is the whole justification.**
    It CANNOT preserve comments, because there is no file to preserve them from: whatever a human wrote
    beside those rules was never in the estate to begin with. It CANNOT LOSE A RULE, because the platform's
    list is by definition complete — it IS the routing being served. The failure this whole step guards
    against is the second one (a deploy that drops another host's rule silently unroutes it), and the
    platform source is the only source that cannot commit it. Losing comments that do not exist is not a
    cost worth refusing a real bind over — which is exactly what the estate did to `mnembyte.net`, whose
    App Engine app serves two live rules and whose code book has no `dispatch.yaml` at all, because the file
    that produced them was hand-written in a temp directory during a manual bring-up and is gone.

    **NEITHER SOURCE → REFUSE.** If there is no file and the describe cannot be read, nothing is known about
    the rules in force, and a dispatch file built from nothing gets deployed OVER them. That refusal is the
    one from before, narrowed to the case that actually warrants it."""
    if read_dispatch is not None:
        return DISPATCH_SOURCE_FILE, (read_dispatch() or "")
    try:
        described = run(gcloud_app_describe_json_argv(project=project),
                        f"`gcloud app describe` (reading {project}'s live dispatch rules, since no "
                        f"dispatch.yaml was given)")
        rules = dispatch_rules_from_describe(described)
    except (ApexBindingError, AppEngineError) as e:
        raise ApexBindingError(
            f"binding {apex} onto the NAMED service {service!r} needs the rule set already in force, and "
            f"NEITHER source could be obtained: no dispatch.yaml was given (pass `dep_dir` if the code book "
            f"carries one) and {project}'s live rules could not be read ({e}). A dispatch deploy REPLACES "
            f"the whole rule set, so a file built from nothing would unroute every other host this app "
            f"serves. Nothing was deployed.") from e
    return DISPATCH_SOURCE_PLATFORM, render_dispatch_yaml(rules)


def _write_records(dns: Any, apex: str, records: list) -> list:
    """Write `records` at the ZONE ROOT and return what was written. `proxied=False` on every one — App
    Engine routes by Host header, and a proxied record at the apex answers 404 while resolving perfectly.

    `replace` IS TRUE ONCE PER RECORD TYPE, NOT ONCE PER RECORD, and that distinction is load-bearing. A
    replace LISTS the records of that type at that name and DELETES them before posting
    (`CloudflareZone.create_record`), so replacing on every write would delete the A record this same loop
    wrote a moment earlier and an apex Google says needs four A records would end up with one. Replacing on
    the FIRST of each type clears whatever the zone held — which is what lets a re-bind re-point — and then
    ACCUMULATES the rest of the set."""
    written: list = []
    replaced_types: set = set()
    for rtype, data in records:
        replace = rtype not in replaced_types
        replaced_types.add(rtype)
        record_id = dns.create_record(rtype, apex, data, proxied=False, replace=replace)
        written.append({"type": rtype, "name": apex, "content": data, "record_id": record_id})
    return written


def settle_certificate(*, apex: str, project: str, mapping_output: str,
                       run: Callable[[list, str], str]) -> dict:
    """Step (e2): make sure the mapping's MANAGED CERTIFICATE is one that can actually issue. Returns
    `{outcome, certificate_id, pending_certificate_id, previous_pending_certificate_id, output}`; performs
    at most ONE re-create and never loops.

    **THE TEN-HOUR STALL, which is why this step exists at all.** `gcloud app domain-mappings create` mints
    a managed certificate IMMEDIATELY and begins validating it. On the live `mnembyte.net` bring-up
    (2026-08-12) the mapping was created before the zone-root records existed, so validation failed — and
    the pending certificate then sat unissued FOR TEN HOURS, with no retry that ever succeeded. The apex
    served HTTP 200 and could not serve HTTPS at all, which is the worst shape this failure could take: every
    check a human runs says the binding worked. Deleting and re-creating the mapping with DNS already correct
    minted a fresh certificate id and unstuck it in minutes. (The stale pending id came from an entirely
    different id range than the certificates being issued that day, which is how it was noticed at all.)

    **THE ORDERING IS FORCED IN BOTH DIRECTIONS, so the sequence cannot be a straight line.** The mapping
    must be created to LEARN the required records — they are the platform's answer and this estate will not
    hard-code Google's addresses to dodge that — and the certificate cannot validate until those records
    resolve. So DNS is written between the two halves, and this step closes the loop.

    **WHAT IT WILL NOT DO, and this is the important half.** An issued `certificateId` is NEVER touched. A
    delete-and-create against a mapping whose certificate has issued destroys a working certificate and takes
    the host's HTTPS down for as long as the new one takes to validate — a self-inflicted outage on the
    routine re-bind, performed by the step that exists to prevent an outage. Presence of an issued id is the
    whole condition, and a mapping that reports a pending id ALONGSIDE an issued one (a renewal in flight) is
    left alone for the same reason.

    **ONCE, NEVER A LOOP.** Issuance is asynchronous and takes minutes; a mapping still pending after the
    re-create is the NORMAL outcome, not an error and not a reason to try again. Waiting here would turn a
    correct bind into a long hang, and re-creating twice would delete the very certificate the first
    re-create had started validating."""
    from .appengine import (certificate_state,  # noqa: PLC0415 — grouped with the other argv builders
                            gcloud_domain_mapping_create_argv, gcloud_domain_mapping_delete_argv)

    state = certificate_state(mapping_output)
    if state["certificate_id"]:
        return {"outcome": CERT_ISSUED, "certificate_id": state["certificate_id"],
                "pending_certificate_id": state["pending_id"],
                "previous_pending_certificate_id": "", "output": mapping_output}
    if not state["pending_id"]:
        # No certificate and nothing pending: the mapping is not managing one at all (a mapping created with
        # `--certificate-management=manual`, or an output that reports no ssl settings). There is no stall
        # to clear, and re-creating a mapping to fix a certificate nobody asked for would be destruction.
        return {"outcome": CERT_NOT_MANAGED, "certificate_id": "", "pending_certificate_id": "",
                "previous_pending_certificate_id": "", "output": mapping_output}

    run(gcloud_domain_mapping_delete_argv(domain=apex, project=project),
        f"`gcloud app domain-mappings delete {apex}` (re-minting a certificate that could not validate)")
    output = run(gcloud_domain_mapping_create_argv(domain=apex, project=project),
                 f"`gcloud app domain-mappings create {apex}` (after the zone root resolves)")
    fresh = certificate_state(output)
    return {"outcome": CERT_RECREATED, "certificate_id": fresh["certificate_id"],
            "pending_certificate_id": fresh["pending_id"],
            "previous_pending_certificate_id": state["pending_id"], "output": output}


def _refuse_unverified(sv: Any, *, apex: str, project: str) -> None:
    """Gate (c): refuse unless `sv`'s identity is an OWNER of `apex`. Returns None to allow.

    THREE OUTCOMES, and the third is the one worth stating — it is `deploy._refuse_unverified_apex`'s rule,
    applied at the act rather than at the expose:

      * an owner → proceed;
      * not an owner (including an apex nobody has verified at all, where `owners` answers None) → refuse,
        naming `verify_apex` and saying that verifying AS A PERSON does not help;
      * the question could not be ASKED (no scoped token, the `serviceAccountTokenCreator` grant missing,
        the API disabled — every one of which arrives as a 403) → ALSO REFUSE, naming the grants from
        `site_verification.missing_grants_for`. An unaskable question is not a yes, and proceeding would
        spend an approved request on the call whose misleading error this whole gate exists to prevent."""
    from .site_verification import (SiteVerificationError, is_owner,  # noqa: PLC0415 — cycle-free, lazy
                                    missing_grants_for)

    identity = str(getattr(sv, "identity", "") or "") or "this hand"
    try:
        owners = sv.owners(apex)
    except SiteVerificationError as e:
        grants = missing_grants_for(e, identity=identity, project=project)
        remedy = "; ".join(str(g) for g in grants) or "give this hand a Site Verification credential"
        raise ApexBindingError(
            f"refusing to bind {apex}: this hand could not establish whether {identity} owns it ({e}). That "
            f"is NOT the same as unverified — the question could not be asked — and it is refused all the "
            f"same, because the `gcloud app domain-mappings create` that would follow reports its most "
            f"likely failure as `IAM_PERMISSION_DENIED` on `appengine.applications.update`, which is not "
            f"what would be wrong. Fix the read first: {remedy}.") from e
    if not is_owner(owners, identity):
        raise ApexBindingError(
            f"refusing to bind {apex}: it is NOT verified for {identity}, and App Engine will not map a "
            f"domain in {project} that the CALLING identity has not proven it owns. Run `verify_apex` for "
            f"{apex} first. Verifying it as a PERSON does not help — Site Verification ownership is "
            f"per-principal and {identity} is the principal GCP checks. GCP reports this as "
            f"`IAM_PERMISSION_DENIED` on `appengine.applications.update`, which has already sent one "
            f"operator to grant `roles/appengine.appAdmin`, and that grant changes nothing.")
