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

**IDEMPOTENT IS NOT THE SAME AS HARMLESS, which is why `record_apex_binding` exists.** A re-bind of a live
apex DELETES its zone-root records and writes them back, needs a Cloudflare zone and a Site Verification
owner, and re-creates a mapping whose certificate is pending. An apex moved by hand and already serving
needs none of that: it needs the record. `record_apex_binding` READS the platform mapping, public DNS and
the dispatch rules, refuses unless all three already say this apex serves this resource, and files the
record. It is given no zone client and no dispatch writer, so it has nothing to change them with.

Every infra seam is INJECTED — `dns` (the zone client), `runner` (gcloud, `(argv) -> (rc, text)`), `sv`
(Site Verification), and `read_dispatch`/`write_dispatch` — so the whole path runs offline under a unit
test, exactly like `physical.publish` and `physical.appengine`.
"""
from __future__ import annotations

import ipaddress
import json
from typing import Any, Callable, Iterable, Optional, Tuple

from .appengine import (AppEngineError, dispatch_rules_from_describe, domain_mapping_exists,
                        gcloud_app_describe_json_argv, gcloud_domain_mapping_create_argv,
                        gcloud_domain_mapping_describe_argv, gcloud_domain_mappings_list_argv,
                        gcloud_dispatch_deploy_argv, merge_dispatch_rule, render_dispatch_yaml,
                        required_dns_records)
from .domain_mapping import check_host_publishable, normalize_host
from .held_domain import enclosing_apexes, is_apex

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
DISPATCH_VERIFIED = "verified"          # record-only: the live rules already route the host to the service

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


# ---- record_apex_binding — the record WITHOUT the bind ---------------------------------------


def record_apex_binding(*, inventory: Any, apex: str, resource_id: str, project: str,
                        runner: Callable[[list], Tuple[int, str]],
                        resolve: Callable[[str, str], list], owner: str,
                        service: Optional[str] = None, also_hosts: Iterable[str] = (),
                        signer: Any = None, committed_at: Optional[str] = None) -> dict:
    """FILE THE RECORD of an apex that is ALREADY live on App Engine. Changes nothing outside the book.

    `link_domain`'s record-only mode for the one name `link_domain` refuses. It takes no zone client, no
    dispatch writer and no Site Verification seam; `runner` is only ever given `list`/`describe` reads.
    Ownership is not asked: it is the precondition of CREATING a mapping, and this creates none — so a hand
    that is not a verified owner, or whose Cloudflare token covers another zone, can still record.

    **WHAT IS FILED IS WHAT WAS OBSERVED.** For the apex and every host in `also_hosts`:

      1. the platform MAPPING exists in `project`;
      2. PUBLIC DNS (`resolve(rtype, host) -> [data]`) answers with that mapping's own required records and
         nothing else (`_observed_records`);
      3. the LIVE dispatch rules send the host to the deployment's own service (`_routed_service`).

    Any disagreement refuses. A certificate still pending is REPORTED, never settled: settling deletes and
    re-creates the mapping.

    `also_hosts` is for the custodian's own hosts on the same service (`www.<apex>`). `link_domain` can only
    record a host under an apex OFFERED to operators, and offering an apex in order to write down its `www`
    would be a different and larger act.

    EVERY HOST CLEARS EVERY GATE BEFORE THE FIRST RECORD IS FILED, the file-time derivation included
    (`resolve_mapping_write`), so a refusal about the second host does not leave the first one filed."""
    from .cloudrun import platform_of  # noqa: PLC0415 — cycle-free, lazy like the rest
    from .commission import commission_domain_mapping  # noqa: PLC0415 — cycle (commission imports records)
    from .domain_mapping import (SERVING_SERVICE_STATUSES, build_domain_mapping,  # noqa: PLC0415
                                 is_externally_managed, resolve_mapping_write)
    from .footprint import _norm, _record_ids  # noqa: PLC0415 — `publish._deployment_for`'s own matcher
    from .inventory import service_record_path  # noqa: PLC0415 — cycle

    apex = normalize_host(apex or "")
    resource_id = (resource_id or "").strip()
    project = (project or "").strip()
    owner = (owner or "").strip()
    stated_service = (service or "").strip().lower()
    if not apex:
        _refuse("record_apex_binding needs the apex to record (the zone root, e.g. mnembyte.net)")
    if not resource_id:
        _refuse(f"record_apex_binding needs the `resource_id` {apex} is bound to")
    if not project:
        _refuse("record_apex_binding needs the GCP `project` (the ambient one is never assumed)")
    if not owner:
        _refuse(f"record_apex_binding needs `owner` — the custodian. A mapping filed with no owner reads "
                f"UNKNOWN forever, and the occupancy gate then refuses every later write on {apex}.")

    held, offered = inventory.held_domains(), inventory.offered_apexes()
    held_norm = {normalize_host(a) for a in held}
    if not is_apex(apex, held=held, offered=offered):
        _refuse(f"{apex} is a HOST UNDER an apex, not an apex. Record it with its apex, in `also_hosts`, or "
                f"with `link_domain` and `record_existing` when that apex is offered to operators.")
    if apex not in held_norm:
        _refuse(f"this custodian does not HOLD {apex}. Record the apex first with `attach_apex`, then record "
                f"what it serves.")

    if isinstance(also_hosts, str):
        _refuse(f"`also_hosts` is a LIST of hosts, not the string {also_hosts!r}")
    hosts = [apex]
    for raw in also_hosts or ():
        host = normalize_host(raw if isinstance(raw, str) else "")
        enclosing = enclosing_apexes(host, apexes=held_norm) if host else set()
        if not enclosing or max(enclosing, key=len) != apex or host in held_norm:
            _refuse(f"`also_hosts` names {raw!r}, which is not a host directly under {apex} — a host is "
                    f"recorded with the apex it belongs to, and an apex on its own.")
        if host not in hosts:
            hosts.append(host)

    # THE DEPLOYMENT, and the service the record itself names. The caller may state `service` as a check,
    # never as the answer: the routing gate below is only as good as the name it compares against.
    #
    # ONLY A RUNNING DEPLOYMENT CAN BE WHAT A LIVE HOST SERVES. A retired record keeps its App Engine service
    # name, which its replacement usually reuses, so every check below would pass against the wrong one.
    claiming = [d for d in inventory.list_cloudrun_services() if _norm(resource_id) in _record_ids(d)]
    if not claiming:
        _refuse(f"no deployment in this inventory claims {resource_id!r}, so recording {apex} against it "
                f"would file a mapping that points at nothing. Deploy it first (`deploy_service`).")
    serving = [d for d in claiming if d.get("status") in SERVING_SERVICE_STATUSES]
    if len(serving) != 1:
        _refuse(f"{resource_id!r} names {len(serving)} RUNNING deployments (of {len(claiming)} recorded), and "
                f"a live host is served by exactly one. Name it by its own `provider_ref`.")
    deployment = serving[0]
    if platform_of(deployment) != "app_engine":
        _refuse(f"{resource_id!r} runs on {platform_of(deployment)!r}; this records App Engine bindings only.")
    ae_service = str(deployment.get("ae_service") or "").strip().lower()
    if not ae_service:
        _refuse(f"the record of {resource_id!r} names no App Engine service, so there is nothing to check "
                f"the live routing of {apex} against.")
    if stated_service and stated_service != ae_service:
        _refuse(f"the record of {resource_id!r} says it runs as App Engine service {ae_service!r}, not "
                f"{stated_service!r}.")
    if deployment.get("project") != project:
        # A record with no project REFUSES too: another app may run a service of the same name (every app has
        # a `default`), and nothing else here would tell them apart.
        _refuse(f"the record of {resource_id!r} says it runs in project {deployment.get('project')!r}, not "
                f"{project!r}.")

    argvs: list = []

    def _read(argv: list, what: str) -> str:
        argvs.append(argv)
        rc, out = runner(argv)
        if rc != 0:
            raise ApexBindingError(f"{what} failed (rc={rc}): {(out or '')[-400:]}")
        return out or ""

    listed = _read(gcloud_domain_mappings_list_argv(project=project),
                   f"listing App Engine domain mappings in {project}")
    try:
        rules = dispatch_rules_from_describe(
            _read(gcloud_app_describe_json_argv(project=project), f"reading {project}'s live dispatch rules"))
    except AppEngineError as e:
        raise ApexBindingError(f"the live dispatch rules of {project} could not be read ({e}), so what "
                               f"{apex} serves is unknown. Nothing was recorded.") from e

    from .appengine import certificate_state  # noqa: PLC0415 — grouped with its only use here
    planned: list = []
    for host in hosts:
        if not domain_mapping_exists(listed, host):
            _refuse(f"{host} has no App Engine domain mapping in {project}, so it is not live there and there "
                    f"is no existing binding to record. `bind_apex` without `record_existing` creates one "
                    f"for an apex; `expose_service` for a host.")
        output = _read(gcloud_domain_mapping_describe_argv(domain=host, project=project),
                       f"`gcloud app domain-mappings describe {host}`")
        observed, missing = _observed_records(host, required_dns_records(output), resolve)
        routed, path_rules = _routed_service(rules, host)
        if routed != ae_service:
            _refuse(f"{host} is routed to App Engine service {routed!r}, and {resource_id!r} runs as "
                    f"{ae_service!r}. The record would name a service that does not answer there.")

        existing = inventory.domain_mapping_for(host)
        if existing is not None and is_externally_managed(existing):
            _refuse(f"the book records {host} as managed externally (not this custodian's). It is live on "
                    f"{resource_id!r}, so one of the two is wrong: re-file that mapping with "
                    f"`managed_externally=False` first if the host is ours.")
        # The deployment's OWN id is filed, not whichever of its names the caller used — unless the book
        # already names this deployment, whose spelling is then kept: a second one would read as a re-point.
        same = existing is not None and _norm(existing.get("resource_id") or "") in _record_ids(deployment)
        filed_as = existing["resource_id"] if same else (deployment.get("provider_ref") or resource_id)
        fields = {
            # A refresh keeps what only the writing path could know: a frozen tier (this act neither
            # promotes nor demotes) and the zone's record id, which `fulfil_retire_domain` deletes by.
            "tier": (existing.get("tier") if same else None) or "testnet",
            # Retiring DELETED that record, so a revived mapping does not inherit its id.
            "dns_record_id": (existing.get("dns_record_id")
                              if same and existing.get("status") == "active" else None),
            "mapping_kind": APEX_MAPPING_KIND,
            "target": ", ".join(f"{t} {d}" for t, d in observed),
            "resource_kind": "service", "owner": owner,
            "service_yobj": service_record_path(deployment)}
        resolve_mapping_write(existing, build_domain_mapping(host, filed_as, apex, **fields),
                              held_domains=held, claimant=owner).raise_if_refused()
        cert = certificate_state(output)
        planned.append((host, filed_as, fields, {
            "host": host, "resource_id": filed_as, "records": [{"type": t, "data": d} for t, d in observed],
            "missing_records": [{"type": t, "data": d} for t, d in missing],
            "path_rules": path_rules,
            "certificate_issued": bool(cert["certificate_id"]),
            "superseded": existing is not None}))

    recorded = []
    for host, filed_as, fields, report in planned:
        filed = commission_domain_mapping(inventory, host=host, resource_id=filed_as, root_domain=apex,
                                          held_domains=held, signer=signer, committed_at=committed_at,
                                          **fields)
        recorded.append({**report, "mapping_uuid": filed.get("uuid")})

    return {"apex": apex, "resource_id": resource_id, "project": project, "service": ae_service,
            "record_only": True, "mapping": MAPPING_ALREADY_PRESENT, "dispatch": DISPATCH_VERIFIED,
            "recorded": recorded, "argvs": argvs}


def _canonical(rtype: str, data: str) -> str:
    """One spelling per DNS answer, so `2001:DB8::15` / `2001:db8:0::15` and a trailing dot compare equal."""
    text = str(data or "").strip()
    if rtype in ("A", "AAAA"):
        try:
            return str(ipaddress.ip_address(text))
        except ValueError:
            return text.lower()
    return text.rstrip(".").lower()


def _observed_records(host: str, required: list, resolve: Callable[[str, str], list]) -> Tuple[list, list]:
    """What public DNS answers for `host`, as `(observed, missing)`, or a refusal.

    STRAYS REFUSE, GAPS ARE REPORTED. An answer the platform did not ask for sends some visitors somewhere
    else, so the host is not simply bound here. A missing address only narrows how the same service is
    reached — except when NO required A record answers, which leaves IPv4 visitors with nothing. A and AAAA are always read together: an apex whose A set moved and whose AAAA still
    points at the old host is the half-finished move this has to notice."""
    if not required:
        _refuse(f"the App Engine domain mapping for {host} reported no required DNS records, so there is "
                f"nothing to compare public DNS against.")
    want = {(t, _canonical(t, d)) for t, d in required}
    types = {t for t, _ in want}
    if types & {"A", "AAAA"}:
        types |= {"A", "AAAA"}
    observed: set = set()
    for rtype in sorted(types):
        try:
            answers = resolve(rtype, host)
        except Exception as e:  # noqa: BLE001 — any failure to ASK is the same refusal
            raise ApexBindingError(f"public DNS for {host} ({rtype}) could not be read ({e}). That is not "
                                   f"the same as no record, so nothing was recorded.") from e
        observed |= {(rtype, _canonical(rtype, a)) for a in answers or ()}
    stray = sorted(observed - want)
    no_ipv4 = "A" in {t for t, _ in want} and "A" not in {t for t, _ in observed}
    if stray or not observed or no_ipv4:
        found = ", ".join(f"{t} {d}" for t, d in sorted(observed)) or "nothing"
        _refuse(f"public DNS for {host} answers {found}, and its App Engine mapping needs "
                f"{', '.join(f'{t} {d}' for t, d in sorted(want))}. "
                f"{'It is not only served from here' if stray else 'It does not point here'}, so there is no "
                f"live binding to record. (A proxied record hides the real one and reads as a mismatch.)")
    return sorted(observed), sorted(want - observed)


def _routed_service(rules: list, host: str) -> Tuple[str, list]:
    """`(service, path_rules)`: the App Engine service the live dispatch `rules` send the WHOLE of `host` to,
    and the earlier rules that take part of it. First match wins, as it does on the platform; no match is the
    `default` service. A rule for part of the host (`/api/*`) says where one path goes, not what the host is
    bound to, so it does not decide — but it is REPORTED, since those paths are answered by something else."""
    partial: list = []
    for rule in rules:
        domain = str(rule.get("domain") or "").strip().lower()
        matches = host.endswith(domain[1:]) if domain.startswith("*") else host == domain
        if not matches:
            continue
        if rule.get("path") == "/*":
            return str(rule.get("service") or "").strip().lower(), partial
        partial.append({"path": rule.get("path"), "service": rule.get("service")})
    return AE_DEFAULT_SERVICE, partial


# DNS type numbers in a DNS-over-HTTPS JSON answer. A CNAME'd host's A answer carries the CNAME too, so the
# answers are filtered by the type that was asked for.
_DOH_TYPES = {"A": 1, "AAAA": 28, "CNAME": 5}


def public_dns_resolver(fetch: Optional[Callable[[str], str]] = None) -> Callable[[str, str], list]:
    """`resolve(rtype, host) -> [data]` over Google's public DNS-over-HTTPS. READ-ONLY, needs no credential,
    and asks what the WORLD sees rather than what one zone holds — which is the question, and is why a
    Cloudflare token scoped to another zone does not matter here.

    NXDOMAIN is an answer (`[]`). Any other non-zero status, or a body that is not the JSON promised, raises:
    a lookup that failed must never read as a host with no records."""
    from urllib.parse import urlencode  # noqa: PLC0415 — live-only

    def _urlopen(url: str) -> str:  # pragma: no cover — real network
        import urllib.request  # noqa: PLC0415
        with urllib.request.urlopen(url, timeout=20.0) as resp:  # noqa: S310 — a fixed https origin
            return resp.read().decode("utf-8")

    get = fetch if fetch is not None else _urlopen

    def _resolve(rtype: str, host: str) -> list:
        payload = json.loads(get("https://dns.google/resolve?" + urlencode({"name": host, "type": rtype})))
        status = payload.get("Status") if isinstance(payload, dict) else None
        if status == 3:
            return []
        if status != 0:
            raise ApexBindingError(f"the resolver answered status {status!r}")
        return [str(a.get("data") or "") for a in payload.get("Answer") or []
                if a.get("type") == _DOH_TYPES[rtype]]

    return _resolve
