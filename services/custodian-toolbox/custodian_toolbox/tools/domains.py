"""Domain tools — `attach_apex` (an apex becomes HELD), `offer_apex` (a held apex becomes OFFERED),
`link_domain` (a host becomes BOUND under an offered apex), and `bind_apex` (the ZONE ROOT itself comes
online).

FOUR ACTS ON ONE SURFACE, in the order the surface is walked. `attach_apex` records that the custodian
DNS-controls an apex; `offer_apex` states whether operators may bind under it; `link_domain` binds a host
under an offered apex to a deployment an operator already has. They live together because the third one's
whole vocabulary — held, offered, occupied — is written by the first two.

**`bind_apex` IS THE FOURTH, and it is the one the other three point AT.** `link_domain` refuses an apex by
name — "an apex-level binding is the custodian's own act, never something an offer about the hosts under it
grants" — and until now that act had no tool: bringing `mnembyte.net` online on 2026-08-12 took four
out-of-band steps, the last of which was no record at all, which the DNS completeness audit has reported as
`1 UNRECORDED` ever since. The mechanism is `physical.apex_binding`; what is here is the dispatched path
that makes its gates rules of the running estate.

**WHY `offer_apex` IS HERE, again stated as the defect it closes.** #542 built `offered_to_operators`, its
reader (`is_offered_to_operators`), its set (`offered_apexes`), its carry (`carry_forward_offer`) and the
gate that consumes it (`apex_offer_refusal`, reached from `fulfil_link_domain` and `fulfil_publish_
application`) — and shipped NO WRITER outside `held_domain.build_held_domain` itself. `attach_apex`, the
one act in the estate that files a held_domain, took no offer parameter. So every apex on every book was
absent → False → unofferable, and the held-AND-offered gate refused every `link_domain` and every
`expose_service` there could ever be. The whole operator-facing domain flow was inert behind a field with
no handle. That is the sixth instance of this shape in one day; the answer is not another mutation-tested
pure function but a REGISTERED tool plus a parameter on the act that acquires.

**WHY `link_domain` IS HERE AT ALL, stated as the defect it closes rather than as a feature.** #542 built
the `link_domain` request kind and `physical.publish.fulfil_link_domain` — four gates, mutation-tested,
green — and shipped it with NO NON-TEST CALLER. That is the same shape as the occupancy wall built on
`fulfil_publish_application` (`services/physical/tests/test_host_occupancy.py`'s docstring is the record):
nine mutations all bit, because every mutation targeted a function the estate never runs. A rule is only a
rule on the path that DISPATCHES. So this module's `link_domain` is not a second implementation of the
fulfilment and deliberately holds no rule of its own — it resolves the seams and CALLS
`fulfil_link_domain`, which is what makes those four gates live.

`attach_apex` is the twin of `onboarding.join_accept`: a DETERMINISTIC fulfilment, not an intelligence.
An approved `attach_apex` request (human-gated — never in `DELEGABLE_KINDS`) has already cleared the
Cloudflare zone-control proof + tenant Secret-Manager write at the gateway (custodian-console P1); this
tool only RECORDS the durable fact — the apex held ACTIVE in the custodian's ch1 principal (inventory)
book — by CALLING the runtime-available `physical.commission.commission_held_domain` via the live stack.

The ch1 coordinates (`principal_book` / `principal_channel`) are supplied in `params` by the (not-yet-
wired) executor at fulfilment time, exactly as `join_accept` receives its deployment coords in params.
The tool is PURE + offline-testable: it takes an injected `stack`, imports NO substrate/physical, and the
`@tool` wrapper builds the live stack from env (mirroring `_join_accept_tool`).

`credentials` is a custody POINTER — the tenant Secret-Manager NAME (`cf-token--<apex-dashed>`), NEVER
the token value (custodian-console invariant #3): the raw token lives only in Secret Manager.
"""
from __future__ import annotations

from typing import Any, Optional

from ..registry import tool
# `_current` / `_refuse_hand_stamped` / `_audit_cfg` / `live_inventory` come from `tools.audit`, and
# `live_cloudflare` / `_deploy_cfg` from `tools.deploy`, rather than being restated: the freshen
# precondition, the hand-stamping refusal and the fail-closed book/zone factories are each one answer this
# package must only ever give once. `registry` imports `deploy` and `audit` before `domains`, so these are
# plain module imports rather than lazy ones.
from .apex import live_site_verification
from .audit import _actor, _audit_cfg, _current, _refuse_hand_stamped, live_inventory
from .deploy import (_deploy_cfg, dispatch_file_has_rules, live_cloudflare, live_runner,
                     live_text_runner)
from .onboarding import _now_iso


def attach_apex(*, chain: Any, signer: Any, stack: Any, params: dict, now: Optional[str] = None) -> dict:
    """Fulfil an approved `attach_apex` request by recording the apex ACTIVE in ch1. `stack` drives the
    custodian book op (`commission_held_domain`); `chain`/`signer` mirror the other tools' signature (the
    anchor rides the stack's signer). NEVER runs the CF zone proof (that ran at the gateway, P1).

    `params` (the executor-supplied fulfilment inputs):
      - `apex`              : the custom apex being held ACTIVE                                    [required]
      - `principal_book`    : the custodian's ch1 principal (inventory) book uuid                 [required]
      - `principal_channel` : the ch1 channel id (int)                                            [required]
      - `zone_id`           : the Cloudflare zone id proven at the gateway                        [optional]
      - `secret_name`       : the tenant Secret-Manager NAME of the CF token (a custody pointer)  [optional]
      - `dns_provider`      : the DNS provider (default "cloudflare")                             [optional]
      - `offered_to_operators` : put the apex ON OFFER in the act that acquires it                [optional]

    **THE OFFER PARAMETER IS TRI-STATE AND ITS ABSENCE IS NOT `False`.** An apex acquired FOR operators
    should be offerable in the act that acquires it rather than in a second one nobody remembers to
    perform — that is the whole reason this parameter exists. But `attach_apex` is also the re-file path (a
    `zone_id` refresh, a released→active re-acquisition), and a re-file SUPERSEDES the whole record, so
    writing an unstated offer as `False` would silently WITHDRAW an offer the custodian made months ago,
    one routine re-attach at a time. Absent is therefore passed through as `None` — "this caller states
    nothing" — which `build_held_domain` leaves for `carry_forward_offer` to resolve against the
    predecessor at file time: a FIRST attach that says nothing is stamped `False` (the default stays NOT
    offered, because offering is an act with an author), and a re-attach inherits. A stated non-bool is
    refused by the builder rather than coerced: `"false"` is truthy and would offer the apex.

    Withdrawal has no home here — see `offer_apex`. "Re-attach this apex I already hold, but with the offer
    off" is a sentence about attaching that means something else entirely.

    The reported `offered_to_operators` is the STATED one, and `None` on the answer means this attach stated
    nothing — the book resolved it by carry, and the resolved value is `offered_apexes()`'s to report.
    `commission_held_domain` returns the BUILT yObj rather than the filed one, so this tool will not claim
    to know a value it did not state.
    """
    apex = params["apex"]
    book_uuid = params["principal_book"]
    channel_id = int(params["principal_channel"])
    zone_id = params.get("zone_id")
    secret_name = params.get("secret_name")
    dns_provider = params.get("dns_provider", "cloudflare")
    offered_to_operators = params.get("offered_to_operators")   # absent → None → "states nothing"

    # A custody POINTER, never bytes: `held_domain.credentials` references the tenant Secret-Manager NAME
    # where the CF token VALUE lives — the token itself is never held in the book (invariant #3).
    credentials = {"cf_dns_token": secret_name} if secret_name else None

    held = stack.commission_held_domain(
        book_uuid, channel_id, apex=apex, signer=signer, committed_at=now or _now_iso(),
        zone_id=zone_id, credentials=credentials, dns_provider=dns_provider,
        offered_to_operators=offered_to_operators)

    return {"tool": "attach_apex", "apex": held.get("apex") or apex,
            "held_domain_uuid": held.get("uuid"), "status": held.get("status"),
            "offered_to_operators": held.get("offered_to_operators")}


@tool("attach_apex")
def _attach_apex_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `dispatch("attach_apex", ctx, body)` routes here. Delegates to the pure
    `attach_apex`, unpacking the injected `ToolContext` (chain + signer + the caller-built `stack`). The
    CALLER builds `ctx.stack` (the mnem-cloud HTTP wrapper / the autoapprover, via `build_live_stack`);
    this library never builds it from env/secrets. Unit tests bypass dispatch and call `attach_apex(...)`
    directly with a fake stack (see test_domains_tools.py)."""
    return attach_apex(chain=ctx.chain, signer=ctx.signer, stack=ctx.stack, params=params)


# ---- offer_apex — the supply valve: a held apex goes ON OFFER, or the offer is WITHDRAWN ----

# The CLOSED param shape of the tool. `offered` is REQUIRED and has no default in EITHER direction, which
# is the one design decision in this tool worth arguing. A default of `True` would mean an `offer_apex`
# body that lost its `offered` key in transit OFFERS supply nobody decided to offer; a default of `False`
# would mean the same body WITHDRAWS an offer under a verb that reads as making one. Both are a mutation
# performed on behalf of a caller who stated no direction. So the direction is always stated.
OFFER_APEX_TOOL_PARAMS = frozenset({"apex", "offered"})


def offer_apex(*, inventory: Any, apex: str, offered: Any,
               signer: Any = None, committed_at: Optional[str] = None) -> dict:
    """Put a held apex ON OFFER to operators, or WITHDRAW that offer. Returns
    `{tool, apex, offered_to_operators, held_domain_uuid, status}`.

    **IT HOLDS NO RULE OF ITS OWN**, on `link_domain`'s pattern and for `link_domain`'s reason. The three
    refusals are `held_domain.restate_offer`'s — no record to author the offer on, a non-bool `offered`,
    a released apex — and the copy-forward that keeps `zone_id` / `credentials` / `email` from being
    dropped by the re-file is `restate_offer`'s too. Re-stating any of them here would be a second author
    of the same rule and the first place for it to drift. What this function adds is the two things a
    boundary owes:

      1. **The book is FRESHENED** (`_current`) before a single record is read. `live_inventory` builds a
         NEW `PrincipalBook` per dispatch, and `list_held_domains` → `_list_sharded_records` does NOT
         freshen for itself. On an unfreshened book every apex on the estate reads ABSENT, so
         `restate_offer` refuses with "hold it first" for an apex the custodian is holding — and would
         send them to re-file a record that is sitting right there, through the one path
         (`commission_held_domain`) whose full-record rebuild is what `restate_offer` exists to avoid.
      2. **`offered` is passed through UNCOERCED.** No `bool(...)`, deliberately: the string `"false"`
         off a JSON body is truthy, and coercing it would OFFER an apex whose author believed they had
         withdrawn it. `restate_offer` refuses it by name instead.

    The write ANCHORS itself — `file_held_domain` anchors, and there is no caller-supplied flag that could
    decide otherwise. An offer that is only in the tree is an offer no `offered_apexes()` read on a
    freshly-opened book can see."""
    from physical.commission import commission_apex_offer  # noqa: PLC0415 — live-only, kept lazy

    filed = commission_apex_offer(_current(inventory), apex=apex, offered=offered, signer=signer,
                                  committed_at=committed_at or _now_iso())
    return {"tool": "offer_apex", "apex": filed.get("apex") or apex,
            "offered_to_operators": filed.get("offered_to_operators"),
            "held_domain_uuid": filed.get("uuid"), "status": filed.get("status")}


@tool("offer_apex")
def _offer_apex_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `dispatch("offer_apex", ctx, body)` routes here. **THIS REGISTRATION IS THE POINT
    OF THE CHANGE** — `offered_to_operators` shipped with a reader, a set, a carry and a gate, and the only
    thing that could ever write it was a builder kwarg no registered tool passed. A field only a test can
    set is not a supply valve, it is a constant.

    `committed_at` is refused from the ask by `_refuse_hand_stamped` and stamped from the clock; `apex` and
    `offered` are the whole body. The tool takes FIELDS and calls the builder path — it will not accept a
    pre-built `held_domain` yObj, for `tools.inventory`'s reason: a caller who hands over a finished record
    has bypassed the builder's vocabulary checks and `restate_offer`'s copy-forward at once, and the way
    that fails is a filed apex with its custody pointer silently gone."""
    _refuse_hand_stamped("offer_apex", params)
    extra = set(params) - OFFER_APEX_TOOL_PARAMS
    if extra:
        raise ValueError(f"offer_apex does not accept {sorted(extra, key=repr)} "
                         f"(allowed: {sorted(OFFER_APEX_TOOL_PARAMS)})")
    if "offered" not in params:
        raise ValueError(
            "offer_apex needs `offered` — True puts the apex on offer to operators, False withdraws that "
            "offer. There is no default in either direction: an omitted key would perform whichever of the "
            "two acts this tool guessed, on behalf of a caller who chose neither.")
    inventory = live_inventory(_audit_cfg(ctx), ctx)
    return offer_apex(inventory=inventory, apex=params.get("apex"), offered=params["offered"],
                      signer=getattr(ctx, "signer", None))


# ---- link_domain — bind an EXISTING deployment to a host under an OFFERED apex -------------

# What this tool did to DNS, reported on every answer. The mode is the custodian's decision at fulfilment
# time and NEVER the ask's: `physical.requests._LINK_DOMAIN_PARAM_KEYS` is closed over
# {host, resource_id, resource_kind, tier}, so there is no field a requester could set to reach it.
DNS_CREATED = "created"              # a CNAME was written into the zone by this call
DNS_RECORDED_EXISTING = "recorded_existing"   # the binding was already live; the book now records it
DNS_MODES = (DNS_CREATED, DNS_RECORDED_EXISTING)

# The CLOSED param shape of the TOOL — distinct from the closed shape of the REQUEST it fulfils. Stated so
# an unrecognised key is refused rather than swallowed by `**params`: `record_existing` is the one knob
# that changes what reaches the zone, and a caller who misspells it believes they asked for the other mode.
LINK_DOMAIN_TOOL_PARAMS = frozenset({"request", "record_existing"})


#: Cloud Run DOMAIN MAPPINGS are not offered in every region, and `asia-southeast1` is one of the ones
#: they are not — measured, not assumed. A service there cannot be reached by a custom host at all, so the
#: honest act is to refuse with the remedy (redeploy in a supported region) rather than create a DNS record
#: that resolves to a 404 forever. Kept as data so the refusal can NAME the alternatives.
DOMAIN_MAPPING_REGIONS = ("asia-east1", "asia-northeast1", "asia-northeast2", "asia-south1",
                          "australia-southeast1", "europe-north1", "europe-west1", "europe-west4",
                          "northamerica-northeast1", "southamerica-east1", "us-central1", "us-east1",
                          "us-east4", "us-west1")


def live_run_mapping(runner: Any):
    """The `run_mapping(deployment, host) -> {cname_target}` seam `fulfil_link_domain` takes for a Cloud
    Run target: tell Google the custom name, so its frontend will route the Host it otherwise 404s.

    IT REFUSES AN UNSUPPORTED REGION BEFORE IT TOUCHES ANYTHING. A mapping cannot be created for a service
    in a region without the feature, and the failure mode that matters is the one this replaces: a DNS
    record that resolves, reads correct in the book, and serves Google's 404 forever. The refusal names the
    supported regions because "redeploy somewhere else" is not actionable without them.

    `gcloud beta run domain-mappings create` is the act (GA `run domain-mappings` has no `--region`), and
    it returns the CNAME target — read back rather than assumed, so a change in what Google says to point
    at does not silently become a wrong DNS record."""
    def _map(deployment: dict, host: str) -> dict:
        # READ FROM THE RECORD, never configured beside it: the service's own region and project are what
        # the inventory already holds, and a second copy is the one that goes stale.
        resource_id = str(deployment.get("provider_ref") or "")
        region = str(deployment.get("region") or "")
        project = str(deployment.get("project") or "")
        if not region or not project:
            raise ValueError(
                f"cannot route {host} to {resource_id!r}: its record names no "
                f"{'region' if not region else 'project'}, and a domain mapping is created in the "
                f"service's own — guessing would map a host onto whatever happens to be there.")
        if region not in DOMAIN_MAPPING_REGIONS:
            raise ValueError(
                f"cannot route {host} to {resource_id!r}: Cloud Run domain mappings are not available in "
                f"{region!r}, so Google can never be told this host and it would answer 404 forever. "
                f"Redeploy the service in a supported region ({', '.join(DOMAIN_MAPPING_REGIONS[:4])}, …) "
                f"and link again — or, if the host is ALREADY live by another mechanism, file it with "
                f"`record_existing`, which touches no zone.")
        # IDEMPOTENT BY CONSTRUCTION, the way `apex_binding.bind_apex` already is: DESCRIBE an existing
        # mapping, CREATE only an absent one. `create` on a mapping that exists exits non-zero, and
        # `live_runner` raises — which would make the OWNER RE-POINTING THEIR OWN HOST (an explicitly
        # supported act, with its own test) fail forever after the first link, and would leave a re-drive
        # of any partial run permanently stuck.
        #
        # It also bounds the orphan. A mapping that landed while the CNAME then failed is a live GCP
        # resource with no DNS and no record — precisely what the completeness audit exists to FIND, and
        # not something the governed path should manufacture. Describing first makes the re-drive land on
        # the existing mapping and finish the DNS instead of dying on it.
        listed = runner(["gcloud", "beta", "run", "domain-mappings", "list",
                         "--region", region, "--project", project,
                         "--format=json", "--quiet"]) or []
        # A MAPPING IS HOST-SCOPED *AND* SERVICE-SCOPED, and checking only the host is how a re-point
        # becomes a silent lie. `describe` reports the CNAME target of whatever mapping exists — it does
        # not move it — so an owner re-pointing their own host to a NEW service would get success, a
        # re-cut CNAME to the same target, and a record saying `resource_id=svc-NEW` while Google kept
        # routing to svc-OLD. The audit would read clean, because svc-NEW exists and is running.
        #
        # That is strictly worse than what it replaced: before the idempotence fix this failed LOUDLY on
        # gcloud's ALREADY_EXISTS. A loud failure is a better outcome than a book that disagrees with the
        # world, so the mapped service is compared and a mismatch REFUSES.
        #
        # `apex_binding`'s pattern did not carry this because an App Engine mapping is APP-scoped —
        # routing is `dispatch.yaml`'s job and there is no service to compare. A Cloud Run mapping is
        # service-scoped. The pattern was right; the dimension it had no need of is the one that matters.
        mine = next((m for m in (listed if isinstance(listed, list) else [])
                     if str((m.get("metadata") or {}).get("name") or "") == str(host)), None)
        existing = mine is not None
        if existing:
            routed_to = str((mine.get("spec") or {}).get("routeName")
                            or (mine.get("status") or {}).get("mappedRouteName") or "")
            if not routed_to:
                # AN UNANSWERED QUESTION IS A REFUSAL, not a pass — the last remaining path to the very
                # outcome this guard exists to stop. A row that names no route falls through to
                # `describe`, which reports success without MOVING anything: the record would name our
                # service while Google kept routing wherever it already did, and the audit would read
                # clean. `spec.routeName` is what defines a DomainMapping, so a row without it is a shape
                # change rather than a live path — which is exactly when a silent pass is least noticed.
                #
                # The estate has settled this asymmetry in these words already (`tools/deploy.py`, the
                # unverified-apex gate): "the hand could not ASK … → refuse", because proceeding spends an
                # approval on a question nobody answered. A false refusal costs one delete-and-relink; a
                # silent pass costs a host serving the wrong service with nothing reporting it.
                raise ValueError(
                    f"cannot route {host} to {resource_id!r}: a mapping for that host already exists and "
                    f"does not say which service it routes to, so this cannot tell whether it already "
                    f"points at {resource_id!r} or at something else. Refusing rather than describing it "
                    f"and reporting success: `describe` does not move a mapping. Inspect it with "
                    f"`gcloud beta run domain-mappings describe --domain {host}` and delete it if it is "
                    f"stale.")
            if routed_to != str(resource_id):
                raise ValueError(
                    f"cannot route {host} to {resource_id!r}: Google already maps that host to "
                    f"{routed_to!r}, and `describe` would report success without moving it — the record "
                    f"would say {resource_id!r} while every request kept reaching {routed_to!r}. Delete "
                    f"the existing mapping and link again, or link a different host.")
        argv = ["gcloud", "beta", "run", "domain-mappings",
                "describe" if existing else "create",
                "--domain", str(host), "--region", region, "--project", project,
                "--format=json", "--quiet"]
        if not existing:
            # AFTER the verb, never at it:  IS `describe`/`create`, and inserting there displaced
            # the subcommand into a flag position. Caught by the runner-level test on its first run — the
            # exact transposition that ships green when every test fakes the factory away.
            argv[5:5] = ["--service", str(resource_id)]
        out = runner(argv) or {}
        # **`create` ANSWERS WITH THE RECORDS THEMSELVES; `describe` ANSWERS WITH THE MAPPING.**
        # This read `out["status"]["resourceRecords"]` and so assumed the mapping in both cases. From
        # gcloud's own surface (`surface/run/domain_mappings/create.py`): `create` ends
        # `return mapping.records` — a list of `{name, type, rrdata}` rows, ALREADY UNWRAPPED — while
        # `describe` returns the DomainMapping and `list` returns the mappings (guarded above).
        #
        # So the FIRST link of any host died here on `'list' object has no attribute 'get'`, AFTER the
        # mapping had been created: exactly the orphan the comment above says this path must never
        # manufacture. `oar.example.org` was left mapped in Cloud Run with no CNAME and no record,
        # and the operator's console showed a 502 and a maybe.
        #
        # **RE-WRAPPED RATHER THAN UNWRAPPED, and that distinction is the whole fix.** Picking the
        # first dict out of the list stops the crash and reads a RECORD — whose `.get("status")` is
        # `{}` — so the loop below never runs and every create returns the constant. Google's answer
        # would be ignored on the one path that carries it, and the CNAME-only filter beneath would
        # be dead code. That is the defect `physical.appengine.required_dns_records` refuses by name:
        # *"a hard-coded set is a zone that silently points at the wrong place on the day they
        # rotate."* It would have shipped green, and `publish.py`'s own comment — "the seam returns
        # what Google says to point at rather than this layer assuming ghs.googlehosted.com" — would
        # have become false.
        #
        # A list carrying a `status` key is still read as the mapping, so a future gcloud that wraps
        # `describe` too does not break this again.
        if isinstance(out, list):
            rows = [o for o in out if isinstance(o, dict)]
            out = next((o for o in rows if "status" in o), {"status": {"resourceRecords": rows}})
        rrdata = ""
        # ONLY THE CNAME ROW. A mapping reports A/AAAA rows too (an apex mapping is all of them), and
        # taking the first row with `rrdata` would point a subdomain CNAME at an IP address.
        for rec in (out.get("status", {}) or {}).get("resourceRecords", []) or []:
            if str(rec.get("type", "")).upper() == "CNAME" and rec.get("rrdata"):
                rrdata = str(rec["rrdata"]).rstrip(".")
                break
        # Google's own answer when it gives one; the documented constant when the create returned no
        # records (an already-existing mapping answers with none) — never a guess about a DIFFERENT name.
        return {"cname_target": rrdata or "ghs.googlehosted.com"}

    return _map


def link_domain(*, inventory: Any, request: dict, cloudflare: Any = None,
                run_mapping: Any = None,
                signer: Any = None, committed_at: Optional[str] = None) -> dict:
    """Fulfil ONE approved `link_domain` request. Returns `{tool, dns, host, root_domain, resource_id,
    dns_record_id}`.

    **IT HOLDS NO RULE OF ITS OWN.** Every refusal is `physical.publish.fulfil_link_domain`'s — the
    requester-less link, held-AND-offered (naming which failed), the deployment must exist, and the
    occupancy pre-flight (`check_host_publishable`) before anything reaches the zone — and this function
    exists so that those refusals sit on the path the estate DISPATCHES rather than only on the path the
    tests drive. A gate re-stated here would be a second author of the same rule and the first place for it
    to drift; what is added here is reachability, plus the two preconditions that belong to the BOUNDARY:

      1. **The request's params are re-validated** through `physical.requests._validate_link_domain_params`
         — THE build-time validator, reached by its own name rather than reimplemented. It carries
         `_refuse_owner_params` (an ask may not name its own owner; the fulfilment takes `owner` from
         `request["requester"]` and nowhere else) and the closed params shape. Re-running it here is not
         belt-and-braces: `build_request` validated the ask when it was FILED, and this tool is handed a
         request DICT by its caller — the console's HTTP body, an autoapprover's reconstruction — so the
         build path is not on the line between the ask and this fulfilment. A private name is imported on
         purpose. The alternative is a second copy of the wall, and the instruction that produced this
         module is that a wall which exists once per caller is a wall that is missing on the next one.

      2. **The book is FRESHENED** (`_current`) before a single record is read. `live_inventory` builds a
         NEW `PrincipalBook` per dispatch and a fresh one has read nothing, so an unfreshened book answers
         `held_domains()` and `offered_apexes()` with EMPTY SETS — every link refused — and, if that
         refusal were ever relaxed, `domain_mapping_for(host)` with None, which reads HOST_FREE for every
         host on the estate. That is the occupancy wall silently answering "free" about a host somebody
         else owns, from the one tool whose job is to bind hosts.

    `cloudflare=None` selects the RECORD-ONLY mode (`fulfil_link_domain`'s own, documented there): the
    binding is already live in DNS and this call only makes the book say so. That is the mode that closes
    an unrecorded live host — the finding `open_dns_completeness_audit` raises — and the only correct mode
    when the live CNAME was cut by App Engine's mechanism, which a proxied CNAME to the deployment's
    endpoint would break rather than reproduce.

    KNOWN GAP, recorded rather than hidden: a record-only link files no `dns_record_id`, because this tool
    performs no listing and will not invent one. `fulfil_retire_domain` deletes the CNAME BY that id, so a
    host recorded this way is recorded but not yet teardown-able from the book alone. Recording it is still
    strictly better than the state it replaces (a live host with no record at all), and the id can be filed
    later by a re-link once something in this package reads the zone."""
    from physical.publish import fulfil_link_domain  # noqa: PLC0415 — live-only, kept lazy
    from physical.requests import _validate_link_domain_params  # noqa: PLC0415 — live-only, kept lazy

    if not isinstance(request, dict):
        raise ValueError(
            f"link_domain needs the approved REQUEST record (a dict), got {type(request).__name__} — the "
            f"host's owner comes from its `requester` and from nothing else, so there is no shape of this "
            f"tool that takes bare params.")
    _validate_link_domain_params(dict(request.get("params") or {}), request.get("target"))
    out = fulfil_link_domain(_current(inventory), request, cloudflare=cloudflare,
                             run_mapping=run_mapping, signer=signer,
                             committed_at=committed_at or _now_iso())
    return {"tool": "link_domain",
            "dns": DNS_CREATED if cloudflare is not None else DNS_RECORDED_EXISTING, **out}


@tool("link_domain")
def _link_domain_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `dispatch("link_domain", ctx, body)` routes here. **THIS REGISTRATION IS THE POINT
    OF THE CHANGE** — it is what makes `fulfil_link_domain`'s four gates rules of the running estate rather
    than properties of a test file.

    `record_existing=True` is how a custodian says "the host is already live; record the binding" — it is
    resolved into `cloudflare=None`, and the zone factory is then not even built. Resolving the seams in
    this order matters: `live_inventory` is resolved FIRST and unconditionally, so a missing inventory book
    is a clean 501 on an untouched zone (`_expose_service_tool`'s rule), and `live_cloudflare` is resolved
    ONLY on the arm that writes DNS, so a record-only link works on a hand that has no Cloudflare token —
    which is precisely the hand an operator closing an unrecorded host is likely to be running."""
    _refuse_hand_stamped("link_domain", params)
    extra = set(params) - LINK_DOMAIN_TOOL_PARAMS
    if extra:
        raise ValueError(f"link_domain does not accept {sorted(extra, key=repr)} "
                         f"(allowed: {sorted(LINK_DOMAIN_TOOL_PARAMS)})")
    record_existing = bool(params.get("record_existing", False))
    inventory = live_inventory(_audit_cfg(ctx), ctx)
    # THE MAPPING SEAM RIDES WITH THE ZONE SEAM, and is absent for the same reason on the record-only arm:
    # `record_existing` writes no DNS and creates no route — it files a binding that is already live.
    # Resolved from `live_runner` (the gcloud shell) rather than from config, because the region and
    # project it needs are read off the deployment record at call time.
    return link_domain(inventory=inventory, request=params.get("request"),
                       cloudflare=None if record_existing else live_cloudflare(_deploy_cfg(ctx)),
                       run_mapping=None if record_existing else live_run_mapping(live_runner(_deploy_cfg(ctx))),
                       signer=getattr(ctx, "signer", None))


# ---- bind_apex — the ZONE ROOT itself comes online, as the custodian's own act ----------------

# The CLOSED param shape of the tool. `owner` is deliberately NOT in it: an apex binding is the custodian's
# own act, so whose it is comes from the SIGNER (`_actor`) and from nowhere else. A body that could name an
# owner could file the estate's zone root as belonging to somebody who never asked for it, and the record —
# which the occupancy gate reads for every later write on that apex — would be immutable and honest-looking.
BIND_APEX_TOOL_PARAMS = frozenset({"apex", "resource_id", "project", "service", "ae_env",
                                   "dep_dir", "dispatch_path", "record_existing", "also_hosts"})

# What only the WRITING arm reads. Refused beside `record_existing` rather than ignored: a caller who passes a
# dispatch file believes it will be deployed.
_BIND_APEX_WRITE_ONLY_PARAMS = frozenset({"ae_env", "dep_dir", "dispatch_path"})


def bind_apex(*, inventory: Any, dns: Any, runner: Any, sv: Any, apex: str, resource_id: str,
              project: str, owner: str, service: Optional[str] = None, ae_env: str = "standard",
              read_dispatch: Any = None, write_dispatch: Any = None,
              dispatch_deploy_path: str = "dispatch.yaml",
              signer: Any = None, committed_at: Optional[str] = None) -> dict:
    """Bring a bare apex online: the platform mapping, the zone-root records the platform ASKED for, the
    dispatch rule, and the `domain_mapping` record. Returns `{tool, **the bind's own report}`.

    **IT HOLDS NO RULE OF ITS OWN**, on `link_domain`'s pattern and for `link_domain`'s reason. Every gate
    is `physical.apex_binding.bind_apex`'s — not-an-apex (sent to `link_domain`), not-held (sent to
    `attach_apex`), not-verified-for-THIS-HAND (sent to `verify_apex`), and the occupancy derivation the
    publish path shares — and this function exists so those gates sit on the path the estate DISPATCHES.

    What it adds is the one precondition that belongs to the BOUNDARY: **the book is FRESHENED**
    (`_current`) before a record is read. `live_inventory` builds a NEW `PrincipalBook` per dispatch and a
    fresh one has read nothing, so on an unfreshened book `held_domains()` is EMPTY — every apex in the
    estate reads unheld, and this tool would send a custodian to `attach_apex` for an apex they are holding.
    Worse, `domain_mapping_for(apex)` would answer None, which reads HOST_FREE: the occupancy gate silently
    answering "free" about the estate's own zone root."""
    from physical.apex_binding import bind_apex as _bind_apex  # noqa: PLC0415 — live-only, kept lazy

    out = _bind_apex(inventory=_current(inventory), apex=apex, resource_id=resource_id, project=project,
                     dns=dns, runner=runner, sv=sv, service=service, ae_env=ae_env, owner=owner,
                     read_dispatch=read_dispatch, write_dispatch=write_dispatch,
                     dispatch_deploy_path=dispatch_deploy_path,
                     signer=signer, committed_at=committed_at or _now_iso())
    return {"tool": "bind_apex", **out}


def record_apex_binding(*, inventory: Any, runner: Any, resolve: Any, apex: str, resource_id: str,
                        project: str, owner: str, service: Optional[str] = None, also_hosts: Any = (),
                        signer: Any = None, committed_at: Optional[str] = None) -> dict:
    """`bind_apex`'s record-only arm: file the record of an apex that is already live. Every gate is
    `physical.apex_binding.record_apex_binding`'s; what is added is the freshened book, for `bind_apex`'s
    reason."""
    from physical.apex_binding import record_apex_binding as _record  # noqa: PLC0415 — live-only, kept lazy

    out = _record(inventory=_current(inventory), apex=apex, resource_id=resource_id, project=project,
                  runner=runner, resolve=resolve, service=service, also_hosts=also_hosts, owner=owner,
                  signer=signer, committed_at=committed_at or _now_iso())
    return {"tool": "bind_apex", **out}


def live_public_dns() -> Any:
    """The public-DNS read seam `(rtype, host) -> [data]`. No credential, and no way to write."""
    from physical.apex_binding import public_dns_resolver  # noqa: PLC0415 — live-only, kept lazy

    return public_dns_resolver()


@tool("bind_apex")
def _bind_apex_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `dispatch("bind_apex", ctx, body)` routes here — the act that replaces the four
    out-of-band ones the `mnembyte.net` bring-up needed (the zone-root records, the domain mapping, the
    dispatch rule, and the record nobody could file).

    THE SEAMS ARE RESOLVED IN THIS ORDER, which is `_link_domain_tool`'s rule extended by the two this act
    adds, and the order is about what a MISSING one costs:

      1. `live_inventory` FIRST and unconditionally — a hand with no inventory coordinates is a clean 501
         on an UNTOUCHED zone. Every later seam can only fail after something has been claimed.
      2. the Cloudflare zone, because the records go to the zone root.
      3. the gcloud text runner — `live_text_runner`, the same seam the App Engine deploy/expose arms use
         (the JSON `live_runner` destroys the text this path PARSES its required records out of).
      4. Site Verification LAST of the four, since it is the only one whose absence is itself a refusal
         with a remedy: `physical.apex_binding` refuses a bind it cannot verify rather than running one.

    `owner` is stamped from the SIGNER, and `committed_at` is refused from the ask (`_refuse_hand_stamped`).

    A NAMED service needs the rule set already in force, because a dispatch deploy REPLACES the whole rule
    set and the file deployed must carry every other host's rule. `dep_dir` — the forked code-book worktree
    — states that set when the code book carries a `dispatch.yaml`, and is passed on as the read seam so the
    merge stays textual. It is NOT REQUIRED, and requiring it was a defect: `mnembyte.net` has no
    `dispatch.yaml` anywhere, its two live rules exist only inside App Engine, and this tool refused the
    exact bind it was built for. Without it the rule set is derived from the platform
    (`physical.apex_binding.resolve_dispatch_source`) and the merged result is written to a scratch file to
    be deployed from.

    **`record_existing=True` RECORDS AN APEX THAT IS ALREADY LIVE and changes nothing else** — `link_domain`'s
    parameter, for the name `link_domain` refuses. The Cloudflare and Site Verification factories are then not
    even built, so it works on a hand whose token covers another zone. `also_hosts` (`["www.<apex>"]`) records
    the custodian's own hosts on the same service in the same act."""
    import os  # noqa: PLC0415 — only this arm builds file seams
    import tempfile  # noqa: PLC0415 — same

    _refuse_hand_stamped("bind_apex", params)
    extra = set(params) - BIND_APEX_TOOL_PARAMS
    if extra:
        raise ValueError(f"bind_apex does not accept {sorted(extra, key=repr)} "
                         f"(allowed: {sorted(BIND_APEX_TOOL_PARAMS)})")
    if not params.get("apex"):
        raise ValueError("bind_apex needs `apex` — the zone root to bring online")

    # A REAL BOOLEAN, never a truthy one: this flag decides whether live DNS is rewritten, and "false" and 0
    # must not be left to Python to interpret on either side of that.
    record_existing = params.get("record_existing", False)
    if not isinstance(record_existing, bool):
        raise ValueError(f"bind_apex `record_existing` must be true or false, not {record_existing!r}")
    if record_existing:
        stray = sorted(k for k in _BIND_APEX_WRITE_ONLY_PARAMS if params.get(k) is not None)
        if stray:
            raise ValueError(f"bind_apex with `record_existing` writes only the record, so it does not take "
                             f"{stray}")
        inventory = live_inventory(_audit_cfg(ctx), ctx)
        return record_apex_binding(inventory=inventory, runner=live_text_runner(),
                                   resolve=live_public_dns(), apex=params["apex"],
                                   resource_id=params.get("resource_id"), project=params.get("project"),
                                   service=params.get("service"), also_hosts=params.get("also_hosts") or (),
                                   owner=_actor(getattr(ctx, "signer", None)),
                                   signer=getattr(ctx, "signer", None))
    if params.get("also_hosts"):
        raise ValueError("bind_apex takes `also_hosts` only with `record_existing`: bringing a host online is "
                         "`expose_service`")

    service = (params.get("service") or "").strip() or None
    dep_dir = params.get("dep_dir")
    dispatch_path = params.get("dispatch_path") or "dispatch.yaml"
    read_dispatch = write_dispatch = None
    dispatch_deploy_path = dispatch_path
    if service and service.lower() != "default":
        if dep_dir and dispatch_file_has_rules(os.path.join(dep_dir, dispatch_path)):
            # A code book was forked AND IT CARRIES THE FILE: that dispatch.yaml is the version-controlled
            # source of record, so it is read and written in place, and the merge stays textual (comments,
            # order, unknown keys preserved).
            #
            # THE `os.path.exists` IS THE POINT OF THIS BRANCH, not a tidiness check. A missing file read as
            # empty text is indistinguishable from an app with no routing, and merging into empty yields a
            # file carrying ONE rule — which a dispatch deploy then applies over the whole live table. The
            # forked worktree of a code book that never had a dispatch.yaml is exactly that case — and so is
            # a file that EXISTS but holds no `- url:` rule (empty, comments only, a bare `dispatch:`,
            # `dispatch: []`), which `dispatch_file_has_rules` treats as absent.
            dispatch_file = os.path.join(dep_dir, dispatch_path)

            def read_dispatch() -> str:
                with open(dispatch_file, encoding="utf-8") as fh:
                    return fh.read()
        else:
            # NO FILE (or one with no rules) — the case `mnembyte.net` is, whether or not a worktree was passed. `read_dispatch`
            # stays None, which is how `physical.apex_binding` is told to derive the rule set from the
            # PLATFORM instead; the merged result still has to land on disk for `gcloud app deploy` to send
            # it. It lands in the WORKTREE when there is one (the code book gains the file it lacked, and a
            # later run then has a source of record) and in a scratch directory otherwise, since a rendering
            # with nowhere version-controlled to live is not one to leave in the operator's tree.
            dispatch_file = os.path.join(dep_dir or tempfile.mkdtemp(prefix="bind-apex-dispatch-"),
                                         dispatch_path if dep_dir else "dispatch.yaml")

        dispatch_deploy_path = dispatch_file

        def write_dispatch(text: str) -> None:
            with open(dispatch_file, "w", encoding="utf-8") as fh:
                fh.write(text)

    inventory = live_inventory(_audit_cfg(ctx), ctx)
    cfg = _deploy_cfg(ctx)
    dns = live_cloudflare(cfg)
    runner = live_text_runner()
    sv = live_site_verification(cfg)
    return bind_apex(inventory=inventory, dns=dns, runner=runner, sv=sv,
                     apex=params["apex"], resource_id=params.get("resource_id"),
                     project=params.get("project"), service=service,
                     ae_env=params.get("ae_env") or "standard",
                     read_dispatch=read_dispatch, write_dispatch=write_dispatch,
                     dispatch_deploy_path=dispatch_deploy_path,
                     owner=_actor(getattr(ctx, "signer", None)),
                     signer=getattr(ctx, "signer", None))
