"""publish_application fulfilment — run a site + put it on a subdomain, book-recorded end to end
(docs/cloud-orchestration-plan.md §4; the canvas publish of mnem-platform-plan APP-5).

The custodian's request loop calls `fulfil_publish_application` for a `publish_application`
request (PRESENT-for-approval first, or under a decision_policy quota — it spends the custodian's
cloud money): it re-checks every param at the decision (the x:enum wall), runs the deploy + files
the record ATOMICALLY (`commission_cloudrun`), maps the subdomain on the custodian's Cloudflare
zone, and re-files the record with its `public_host` — so the book knows both endpoints and a
teardown walks DNS + Cloud Run from the record.

Cloudflare is reached through an injected `api(method, path, payload) -> dict` (the remote.py
decoupling — this module never imports an HTTP client and is testable offline). The token itself
is a SECRET: it lives in the custodian's sealed secrets (content.secrets), never in a record.

DNS note: a custom host is reached by a ROUTE, and the CNAME is only how DNS finds it. Cloud Run and
App Engine both route by `Host` header and answer Google's own `404 "Error 404 (Not Found)!!1"` for a
name they were never given — so a host needs a DOMAIN MAPPING plus a DNS-ONLY CNAME to
`ghs.googlehosted.com`, and proxying it reintroduces the Host problem AND blocks cert issuance.

The Cloudflare Host-rewrite (Origin Rule) this note used to offer as the alternative is
ENTERPRISE-ONLY — greyed out on a standard zone, and the API-token permission for the
`http_request_origin` ruleset phase is granted by neither DNS-edit nor Config-Rules-edit. It is not a
choice a standard estate has (`skills/mnem-arann/SKILL.md`). `fulfil_link_domain` creates the mapping;
`fulfil_publish_application` still cuts the pre-Cloud-Run proxied CNAME and is the known follow-up.

WRITE SEMANTICS, STATED RATHER THAN INHERITED: `create_cname`/`create_record` are a BARE POST by
default — they do not list, do not delete, and are NOT an upsert. Callers that need the incumbent
record gone pass `replace=True`, which lists and deletes first, and they say why at the call site.
(mnem-cloud's `custodian_gateway.cloudflare_live.LiveCloudflare.create_cname` IS an unconditional
upsert. That is a different client in a different repo; comments here once described its behaviour as
though it were this one's, which made the owner's own re-publish a duplicate-CNAME 500 against live
Cloudflare while every test passed against a fake that accepted duplicates.)
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from .cloudrun import DEPLOY_PLATFORMS, INGRESS_TIERS, platform_of  # noqa: F401 — re-exported for callers
from .commission import commission_cloudrun, commission_domain_mapping
from .domain_mapping import (HOST_YOURS, build_domain_mapping, check_host_publishable,
                             host_occupancy, normalize_host, retire_carry)
from .requests import canonical_kind

SUBDOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

# Cloudflare's maximum `per_page` for dns_records, and a hard stop on the page walk. The same two numbers
# `physical.cloudflare_dns` uses for the READ half; stated again here rather than imported, so the writer
# does not acquire a dependency on the audit's reader (and the reader stays a module the writer's callers
# have no path to).
DNS_PER_PAGE = 100
DNS_MAX_PAGES = 200

# Cloudflare's cap on the `files` array of one purge_cache call. Over-long arrays are rejected outright,
# so `CloudflareZone.purge_files` batches at this size rather than discovering the limit in production.
PURGE_BATCH = 30


class ZoneListingIncomplete(RuntimeError):
    """A `replace=True` write could not establish the FULL set of records already at the name it is about
    to write, so it refuses to write.

    A replace is delete-then-create. A listing that stopped early would leave a record it never saw
    in place, and Cloudflare rejects the second CNAME at one name (error 81053/81058) — so the visible
    outcome of a silent truncation is a 500 partway through, with an arbitrary subset of the incumbents
    already deleted. Raising BEFORE the first delete keeps the zone untouched instead."""


def _rebuildable_fields() -> frozenset:
    """The record keys `build_cloudrun_service` will ACCEPT — its keyword signature, minus the two
    positional identity params. Derived at import from the function itself so that re-filing a record
    (see `publish_service`) preserves every field the constructor knows about, including ones added
    after this module was written. A hand-maintained list here is what silently dropped `project`,
    `region`, `project_uuid` and the App Engine set on every publish."""
    import inspect
    from .cloudrun import build_cloudrun_service
    return frozenset(inspect.signature(build_cloudrun_service).parameters) - {"service_kind",
                                                                              "provider_ref"}


_REBUILDABLE_FIELDS = _rebuildable_fields()


def _rebuildable_mapping_fields() -> frozenset:
    """The same trick for `build_domain_mapping` — the keys a re-file of an EXISTING mapping may carry
    forward, minus the three positional identity params and minus `status` (the retire path is precisely a
    status change, so carrying the old one would make the re-file a no-op). Derived from the constructor
    so a field added there survives a retire without anyone remembering to add it here.

    `description` is EXCLUDED, unlike `_REBUILDABLE_FIELDS`' deliberate inclusion of it, because this
    builder's default embeds the status it is being re-filed to change (`"<host> → <rid> (testnet,
    active)"`) — carrying it forward would leave a retired mapping describing itself as active. The
    constructor regenerates it from the new state instead."""
    import inspect
    from .domain_mapping import build_domain_mapping
    return frozenset(inspect.signature(build_domain_mapping).parameters) - {
        "host", "resource_id", "root_domain", "status", "description"}


_REBUILDABLE_MAPPING_FIELDS = _rebuildable_mapping_fields()


def _total_pages(info: Any, n_rows: int) -> Optional[int]:
    """How many pages this listing has, from Cloudflare's `result_info`, or None when that cannot be
    established. PURE. (The same rule `physical.cloudflare_dns._total_pages` states for the read half —
    None is not "one page"; a SHORT page is the one absence that safely means the end, because that is an
    inference about the page in hand rather than about a field nobody could read.)"""
    try:
        return int((info or {}).get("total_pages"))
    except (AttributeError, TypeError, ValueError):
        return 1 if n_rows < DNS_PER_PAGE else None


class CloudflareZone:
    """A thin, injected-transport Cloudflare zone client. `api(method, path, payload)` performs the
    HTTP call (bearer token inside the callable — minted from sealed secrets, never passed here)
    and returns the parsed JSON body; raises on transport/API failure."""

    def __init__(self, api: Callable[[str, str, Optional[dict]], dict], zone_id: str):
        self._api = api
        self.zone_id = zone_id

    @staticmethod
    def _same_name(row: Any, name: str) -> bool:
        """Does this listed record sit at exactly `name`? PURE.

        Callers pass a name in either of two forms, and both must resolve to the SAME record: the Cloud Run
        publish path passes a bare label (`"app"` — Cloudflare's create appends the zone), the App Engine
        path passes the FQDN (`"app.example.org"`). So a bare label is matched by expanding it against the
        row's OWN `zone_name` rather than by a prefix test: `name.startswith("app.")` would also match
        `app.staging.example.org`, and on the replace path a loose match is not a wrong answer, it is a
        DELETE of an unrelated live record. When a row carries no `zone_name` the only match left is the
        exact one — an un-expandable label matches nothing rather than matching approximately."""
        got = str((row or {}).get("name") or "").strip().rstrip(".").lower()
        want = (name or "").strip().rstrip(".").lower()
        if not got or not want:
            return False
        if got == want:
            return True
        zone_name = str((row or {}).get("zone_name") or "").strip().rstrip(".").lower()
        return bool(zone_name) and got == f"{want}.{zone_name}"

    def list_records(self, rtype: str, name: str) -> list:
        """Every record of type `rtype` sitting at `name` on this zone — the listing half of a `replace`
        write, and the ONLY read this client performs.

        It lives on the WRITER deliberately. `physical.cloudflare_dns.CloudflareDnsReader` is the cname
        audit's discovery client and is structurally incapable of writing (its transport is `get(path)`,
        with no method and no payload); handing that module a write, or handing this client to the audit,
        would dissolve the one property each of them exists to have. A replace needs a listing and a delete
        in the same breath, so the listing is here.

        Filtered by TYPE at the API and by NAME in `_same_name`. The name filter is not sent to Cloudflare
        because the bare-label form the publish path uses (`"app"`) matches nothing there, and a name filter
        that silently returns zero rows would turn every replace into a plain create — which is the exact
        defect this parameter exists to remove, restored invisibly.

        RAISES `ZoneListingIncomplete` rather than returning a short list when the page walk cannot
        establish it reached the end, or when the body's `result` is not a list of rows. A partial listing
        on this surface is not a smaller true answer: it is a set of incumbents that will not be deleted and
        will therefore collide with the create."""
        out: list = []
        page = 1
        while True:
            body = self._api(
                "GET",
                f"/zones/{self.zone_id}/dns_records?type={rtype}&page={page}&per_page={DNS_PER_PAGE}",
                None) or {}
            rows = body.get("result")
            if rows is None:
                rows = []
            if not isinstance(rows, list):
                raise ZoneListingIncomplete(
                    f"the DNS listing for zone {self.zone_id} returned a `result` that is not a list of "
                    f"rows ({type(rows).__name__}) — refusing to treat an unreadable body as an empty zone "
                    f"and delete-then-create over records it may be hiding")
            out.extend(r for r in rows if self._same_name(r, name))
            total = _total_pages(body.get("result_info"), len(rows))
            if total is None:
                raise ZoneListingIncomplete(
                    f"the DNS listing for zone {self.zone_id} returned page {page} with a FULL page of "
                    f"{len(rows)} rows and no readable `result_info.total_pages`, so whether more records "
                    f"exist at {name!r} is unknown. Stopping here would leave an unseen incumbent in place "
                    f"and collide with the create that follows.")
            if page >= total:
                return out
            page += 1
            if page > DNS_MAX_PAGES:
                raise ZoneListingIncomplete(
                    f"the DNS listing for zone {self.zone_id} passed {DNS_MAX_PAGES} pages without "
                    f"reaching the last one ({total} claimed)")

    def create_record(self, rtype: str, name: str, content: str, *, proxied: bool = False,
                      priority: Optional[int] = None, ttl: Optional[int] = None,
                      replace: bool = False) -> str:
        """Create ANY DNS record on the zone and return its record id — the generalized primitive behind
        `create_cname` (and the MX/TXT records the mail plumbing files). `rtype` is the DNS type (`CNAME`,
        `MX`, `TXT`, …); `content` is the record value (the target host, the mail server, the TXT string).
        `priority` rides only when given (MX needs it); `ttl` rides only when given (`create_cname` pins 1 =
        "automatic"). `proxied` is always sent — Cloudflare honours it for A/AAAA/CNAME and ignores it for
        the rest — so `create_cname`'s payload stays byte-identical to what it sent before this generalized.

        **`replace` NAMES THE WRITE SEMANTICS, AND THE DEFAULT IS THE HONEST ONE.** With `replace=False`
        (the default, and what every caller of this client did before the parameter existed) this is a BARE
        POST: it creates a record and it does not look at, and cannot remove, whatever is already at that
        name. It is NOT an upsert, and a long run of comments in this repo used to say it was — inherited,
        wrongly, from mnem-cloud's `custodian_gateway.cloudflare_live.LiveCloudflare.create_cname`, which
        genuinely does delete first. Two different clients; only one of them clobbers.

        `replace=True` LISTS the records of this type at this name and DELETES each before posting. That is
        what makes a second write at the same name succeed at all: Cloudflare refuses a duplicate CNAME on
        one name (error 81053/81058), so the owner re-publishing their own host over a plain create gets an
        API error, not a re-point. It is spelled at the call site — never defaulted on here — because the
        act it authorizes is the destruction of a live DNS record, and the caller is the only layer holding
        the reason it may (on the publish path: an occupancy pre-flight, run on the line above, that has
        just established the host is this requester's own or free).

        NOT ATOMIC, and cannot be: Cloudflare offers no compare-and-swap on a record name. Between the
        delete and the create the host does not resolve, and a create that fails leaves it deleted. That
        window is the price of a name Cloudflare will not let two records share; the listing is refused
        outright (`ZoneListingIncomplete`) rather than truncated, so the window is at least never entered
        on a half-known zone."""
        if replace:
            for row in self.list_records(rtype, name):
                existing_id = str((row or {}).get("id") or "")
                if existing_id:
                    self.delete_record(existing_id)
        payload: dict = {"type": rtype, "name": name, "content": content, "proxied": proxied}
        if ttl is not None:
            payload["ttl"] = ttl
        if priority is not None:
            payload["priority"] = priority
        out = self._api("POST", f"/zones/{self.zone_id}/dns_records", payload)
        return str(((out or {}).get("result") or {}).get("id") or "")

    def create_cname(self, subdomain: str, target_host: str, *, proxied: bool = True,
                     replace: bool = False) -> str:
        """CNAME `<subdomain>` → `target_host` (proxied by default). Returns the DNS record id —
        recorded nowhere secret; the service record's `public_host` is the durable fact. A thin delegator
        over `create_record` sending the IDENTICAL payload it always has ({type,name,content,proxied,ttl:1}).

        `replace=False` is a BARE POST — this method has never been an upsert (see `create_record`), and a
        second create at a name that already holds a CNAME is rejected by Cloudflare rather than replacing
        it. Pass `replace=True` to delete the incumbent CNAME first; the expose paths do, so an owner may
        re-publish their own host, and they say so at the call site."""
        return self.create_record("CNAME", subdomain, target_host, proxied=proxied, ttl=1,
                                  replace=replace)

    def delete_record(self, dns_record_id: str) -> bool:
        """DELETE any DNS record by id. Returns True when the zone confirms the delete (its response echoes
        the deleted record's id). The teardown half of `create_record` / `create_cname`."""
        out = self._api("DELETE", f"/zones/{self.zone_id}/dns_records/{dns_record_id}", None)
        return bool(((out or {}).get("result") or {}).get("id"))

    def delete_cname(self, dns_record_id: str) -> bool:
        """DELETE a CNAME record by id (used by `retire_domain`) — a thin delegator over `delete_record`
        (the delete is type-agnostic; the name is kept for the publish/retire callers)."""
        return self.delete_record(dns_record_id)

    def purge_files(self, urls) -> int:
        """Evict specific URLs from the edge cache (POST `/purge_cache`, `{"files": [...]}`). Returns how
        many URLs were accepted across the batches.

        WHY THIS LIVES HERE and is not a second HTTP client: the de-publish runbook (`ops/depublish.py`)
        deletes an object from the public origin bucket and must then evict what the edge is still serving
        from it. That is the same zone, the same bearer token shape, and the same injected `api` transport
        as the DNS writes above — a second client would be a second place for the token to leak and a
        second set of semantics to get wrong. Note it is a DIFFERENT endpoint from `dns_records`: purge is
        zone-level and takes the PUBLIC URLs, not the object keys.

        BATCHED at `PURGE_BATCH`, because Cloudflare rejects an over-long `files` array outright — and a
        rejected purge on this path is not a slow cache, it is cleartext still being served from an origin
        object the custodian has already deleted and already told a member was gone.

        NOT A GUARANTEE, and the caller must say so. A purge evicts Cloudflare's edge; it cannot reach a
        browser cache, a downstream proxy, a scraper's copy, or anything already served. `ops/depublish.py`
        reports the purge as a step taken, never as erasure achieved."""
        urls = [str(u) for u in urls if u]
        sent = 0
        for i in range(0, len(urls), PURGE_BATCH):
            batch = urls[i:i + PURGE_BATCH]
            self._api("POST", f"/zones/{self.zone_id}/purge_cache", {"files": batch})
            sent += len(batch)
        return sent

    # ---- Cloudflare Email Routing (docs/envelope-build-plan.md §"PR 3") ------------------------------
    # These reach the SAME injected `api` (no HTTP client imported here), but the token they need is a
    # SEPARATE mint from the DNS-only publish token: it must carry the **Email Routing edit** permission
    # (Zone → Email Routing → Edit). Wire the email-capable token when constructing the CloudflareZone used
    # for the mail plumbing; the DNS-only publish token cannot drive these endpoints.

    def enable_email_routing(self) -> dict:
        """Turn ON Email Routing for the zone (POST `/email/routing/enable`) — the one-time prerequisite
        before any routing rule or catch-all takes effect. Returns the parsed API result. Requires a token
        with the Email Routing edit permission (a separate mint from the DNS-only publish token)."""
        out = self._api("POST", f"/zones/{self.zone_id}/email/routing/enable", None)
        return (out or {}).get("result") or {}

    def create_email_rule(self, address: str, worker_name: str) -> str:
        """Route mail addressed to `address` to the Email Worker `worker_name` — a literal-match rule
        (`to == <address>`) with a worker-type action (POST `/email/routing/rules`). Returns the rule id.
        Requires a token with the Email Routing edit permission (a separate mint from the DNS-only token)."""
        payload = {
            "matchers": [{"type": "literal", "field": "to", "value": address}],
            "actions": [{"type": "worker", "value": [worker_name]}],
            "enabled": True,
            "name": f"postoffice: {address} -> {worker_name}",
        }
        out = self._api("POST", f"/zones/{self.zone_id}/email/routing/rules", payload)
        return str(((out or {}).get("result") or {}).get("id") or "")

    def set_catchall_worker(self, worker_name: str) -> dict:
        """Point the zone's CATCH-ALL rule at the Email Worker `worker_name` (PUT
        `/email/routing/rules/catch_all`) — so every address under a mail domain flows to the postoffice
        Worker (which POSTs the inbound packet), the routing decision staying in the custodian's book, not
        the zone. Enabled. Returns the parsed API result. Requires the Email Routing edit permission (a
        separate mint from the DNS-only publish token)."""
        payload = {
            "matchers": [{"type": "all"}],
            "actions": [{"type": "worker", "value": [worker_name]}],
            "enabled": True,
        }
        out = self._api("PUT", f"/zones/{self.zone_id}/email/routing/rules/catch_all", payload)
        return (out or {}).get("result") or {}


def fulfil_publish_application(inventory: Any, request: dict, *, deploy: Callable[[], Any],
                               cloudflare: CloudflareZone, apex: str, signer: Any,
                               committed_at: str) -> dict:
    """Fulfil ONE approved `publish_application` request: deploy + record (atomic) → subdomain →
    record updated with `public_host`. Returns `{provider_ref, endpoint, public_host}` — what the
    loop replies on the request's `done`.

    Every param is RE-CHECKED here at the decision (never trusted from the request author):
    `subdomain` against the closed shape, `ingress` must be exactly `public` (publishing IS the
    public tier — a private publish is a contradiction), `service_kind` via the record builder's
    closed vocabulary. The request's own `kind` must be `expose_service` (or a historical
    `publish_application`, which `canonical_kind` maps onto it)."""
    if canonical_kind(request.get("kind") or "") != "expose_service":
        raise ValueError(f"not an expose_service request: kind={request.get('kind')!r}")
    params = dict(request.get("params") or {})
    subdomain = params.get("subdomain") or ""
    if not SUBDOMAIN_RE.match(subdomain):
        raise ValueError(f"subdomain {subdomain!r} must match {SUBDOMAIN_RE.pattern}")
    if params.get("ingress", "public") != "public":
        raise ValueError("expose_service is the PUBLIC tier — ingress must be 'public'")
    # A REQUESTER-LESS EXPOSE IS REFUSED, rather than quietly minting the thing the wall exists to shrink.
    # `request.get("requester")` used to ride unguarded into both the pre-flight claimant and the mapping's
    # `owner`: absent, the pre-flight compared the incumbent against nobody (so an occupied host refused,
    # which is safe) and then the mapping was filed with NO owner — a brand-new host in exactly the
    # owner-UNKNOWN state every later publish, including the requester's own, is refused for. Creating one
    # of those is a worse outcome than declining a request that does not say who it is for.
    requester = (request.get("requester") or "").strip()
    if not requester:
        raise ValueError(
            f"expose_service request {request.get('uuid')!r} names no requester — refusing rather than "
            f"binding a host to an owner nobody stated. A mapping with no `owner` reads UNKNOWN forever "
            f"(never 'unowned'), so this publish would create a host that the occupancy gate refuses to "
            f"everyone, its own requester included, until a custodian states an owner by hand.")

    public_host = f"{subdomain}.{apex}"
    # PRE-FLIGHT, BEFORE THE RISKY STEP — `commission_cloudrun`'s own discipline (provision first, then
    # record) read the other way round: whatever can be refused must be refused before anything
    # irreversible runs. The identical rule is enforced again at file time by `file_domain_mapping`, but
    # this function files its mapping LAST, so a refusal there arrives after the deploy, after the CNAME,
    # and after the service record — leaving precisely the unrecorded live cname this surface exists to
    # close. The late check stays: a refusal that has become unreachable is cheap, and its unreachability
    # should not be load-bearing.
    # The requester is the CLAIMANT: `check_host_publishable` now also asks whether this host is already
    # somebody else's, which is the question the pre-flight could not previously ask at all. The permanence
    # gate needs the proposed record (its `resource_id` is the `provider_ref` `deploy()` has not produced
    # yet), so it carries `needs_record=True` and is SKIPPED here — leaving `disposition_restated` as the
    # only step that ran, i.e. "was this host disclaimed?" and never "is it taken?". An incumbent mapping
    # therefore passed this line, `deploy()` ran, the CNAME write below fired against a host that was
    # somebody else's, and the refusal (mainnet) or the silent supersede (testnet) arrived below with the
    # world already changed.
    check_host_publishable(inventory.domain_mapping_for(public_host), requester)

    record = commission_cloudrun(
        inventory, service_kind=params.get("service_kind", "gateway"),
        signer=signer, committed_at=committed_at, provision=deploy,
        state_book=params.get("state_book"), image=params.get("image"),
        owner=requester, request=request.get("uuid"), ingress="public")

    run_host = urlparse(record.get("endpoint") or "").hostname or record.get("endpoint") or ""
    if not run_host:
        # deploy() returned only a bare provider_ref (no endpoint) — mapping a subdomain to nothing
        # would create a broken CNAME. Fail loudly at the boundary rather than lean on the CF API
        # to reject empty content; the service was recorded, so this is a fixable publish retry.
        raise ValueError(f"cannot publish {record.get('provider_ref')!r}: the deploy returned no "
                         f"endpoint (run.app host) to map {subdomain!r} to")
    # `replace=True` — STATED HERE, because this call site is the only layer holding the reason it is
    # allowed. `check_host_publishable` ran above and established that `public_host` is free or is this
    # requester's own, so the incumbent CNAME this deletes (if any) is one the requester may replace.
    # Without it, an owner re-publishing their own host gets Cloudflare's duplicate-CNAME rejection
    # (81053/81058) out of a bare POST, not a re-point: `create_cname` is not an upsert.
    dns_record_id = cloudflare.create_cname(subdomain, run_host, replace=True)

    # CARRY THE WHOLE RECORD FORWARD, overriding only what publishing actually changes. This used to
    # re-list the fields to preserve by hand, and a hand-list drifts from the constructor every time a
    # field is added: `project`, `region`, `project_uuid` and the entire App Engine set (`ae_env`,
    # `ae_service`, `ae_version`) were all silently DROPPED on publish — so exposing a service erased
    # the coordinates a teardown resolves from the record and the `ae_version` that names the thing App
    # Engine actually stops. The constructor's own signature is the authority on what may be carried
    # (derived fields like `uuid`/`runtime` are not parameters and would be a TypeError), so a field
    # added there is preserved here automatically and this cannot rot a fourth time.
    from .cloudrun import build_cloudrun_service
    # `description` IS carried, deliberately. It defaults to "<provider> <kind> (<ingress>): <ref>", which
    # looks like a field a rewrite could staleness-trap — but this function commissions with
    # `ingress="public"` above, so the record it is carrying forward already describes itself as public.
    # The only way `description` differs from that default is that someone SET it, and dropping an
    # operator's own text to regenerate a string they had replaced is the actual loss here.
    carried = {k: v for k, v in record.items() if k in _REBUILDABLE_FIELDS}
    updated = build_cloudrun_service(record["service_kind"], record["provider_ref"],
                                     **{**carried, "ingress": "public", "public_host": public_host})
    inventory.file_cloudrun_service(updated, signer=signer, committed_at=committed_at)

    # ALSO record a first-class domain_mapping (tier defaults testnet) — the custodian's inventory is the
    # AUTHORITY over what URL points where, so every publish files a permanent mapping (docs/domain-and-
    # branding-design.md §1). The apex is proven-held (the custodian just used its Cloudflare zone), so it
    # scopes the write. testnet ⇒ freely re-mappable; a deliberate mainnet promotion later freezes the URL.
    #
    # The mapping carries the SERVICE HINT (`service_yobj`) when the service has a deployment placement,
    # so the `cname → service → code_book` walk an operator starts from ("I own this domain — what runs
    # it, and what code is in it?") is one point read instead of a scan. `service_record_path` returns
    # None for a service with no `code_book`: the hint is then simply absent, never guessed at, and the
    # reader falls back to the scan. `resource_kind` is stated because this producer KNOWS what it is
    # pointing at — a `provider_ref` is a service; leaving a reader to infer that from the string is the
    # gap the discriminator closes.
    from .inventory import service_record_path
    commission_domain_mapping(
        inventory, host=public_host, resource_id=record["provider_ref"], root_domain=apex,
        tier="testnet", target=run_host, mapping_kind="proxied_cname",
        dns_record_id=dns_record_id or None, held_domains={apex},
        resource_kind="service", service_yobj=service_record_path(updated),
        # WHOSE the host is, recorded at the moment it is bound. Without this the pre-flight above has
        # nothing to compare a later claimant against, so every host this path creates would read
        # HOST_OWNER_UNKNOWN to the next publish — the wall would refuse the owner's own re-publish while
        # the population it exists to protect kept growing. The same principal the service record already
        # carries as `owner`, so the cname and the service agree on who asked for them.
        owner=requester,
        signer=signer, committed_at=committed_at)
    return {"provider_ref": record["provider_ref"], "endpoint": record.get("endpoint"),
            "public_host": public_host}


def _deployment_for(inventory: Any, resource_id: str) -> Optional[dict]:
    """The EXISTING service record `resource_id` names, or None. The `service_for_mapping` scan without the
    mapping — `footprint`'s own matcher, imported rather than reimplemented so this cannot disagree with the
    reconcile about whether a deployment exists."""
    from .footprint import _norm, _record_ids
    norm = _norm(resource_id)
    return next((r for r in inventory.list_cloudrun_services() if norm in _record_ids(r)), None)


def fulfil_link_domain(inventory: Any, request: dict, *, cloudflare: Optional[CloudflareZone] = None,
                       run_mapping: Optional[Callable[[dict, str], dict]] = None,
                       signer: Any, committed_at: str) -> dict:
    """Fulfil ONE approved `link_domain` request — bind an EXISTING deployment to a host under an apex the
    custodian has OFFERED. The sibling of `fulfil_publish_application` with the deploy removed: nothing is
    provisioned, nothing is spent, and `resource_id` names a service the operator already has.

    Returns `{host, root_domain, resource_id, dns_record_id}` — the request's `result` window.

    FOUR REFUSALS, in this order, and every one of them is decided against the LEDGER rather than against
    the ask:

      1. **A requester-less link is refused**, the `fulfil_publish_application` rule verbatim. The mapping's
         `owner` comes from `request["requester"]`; absent, this would file a host in the owner-UNKNOWN
         state that every later write — the requester's own included — is refused for, and creating one of
         those is worse than declining an ask that does not say who it is for.
      2. **The apex must be HELD and OFFERED**, and the refusal NAMES which failed
         (`held_domain.apex_offer_refusal`). Held is `Inventory.held_domains()` (the three-source union);
         offered is `Inventory.offered_apexes()` (the first-class registry only — an offer is an act with an
         author, and a derived apex has no record for anyone to have authored it on). An apex the custodian
         holds but has not offered refuses HERE, which is the whole of D3a's point: the tenant's own
         infrastructure apexes are held exactly like the operator-facing ones, and nothing distinguishes
         them except a custodian's statement.
      3. **The deployment must EXIST.** `link_domain` binds something that already runs; a `resource_id`
         no service record claims would file a mapping pointing at nothing — precisely the unresolvable
         cname `audit_cnames` exists to find, manufactured by the governed path instead of found by it.
      4. **The occupancy gate**, `check_host_publishable(existing, requester)` — the SAME function the
         expose path pre-flights with, reused rather than restated. Plan §6e predicted this kind would meet
         the four occupancy escapes again, and it does: a link SETS `resource_id`, so it is a re-point like
         any publish, and it goes THROUGH `is_refresh_of_the_same_binding` rather than around it. Nothing
         here passes `custodian_override`: this fulfilment acts on an operator's ask, and an operator's ask
         must never carry the escape that exists for the custodian's own acts.

    Then the write, in the `commission_domain_mapping` order — the DNS act first (when a zone is wired),
    the record filed atomically with it, and the file-time gates re-run over both. The mapping carries
    `owner` = the requester and `resource_kind` when the ask stated one.

    **`cloudflare=None` IS THE RECORD-ONLY MODE, and it is a first-class way to run this fulfilment rather
    than a test convenience.** The host that is already LIVE in DNS and unrecorded in the book is what the
    DNS completeness audit finds and what this kind exists to close; for that host the correct act is to
    file the mapping and touch no zone. It is also the only correct act when the live binding was cut by a
    DIFFERENT mechanism — an App Engine host is an unproxied CNAME to `ghs.googlehosted.com` plus a GCP
    domain mapping (`physical.appengine.expose_appengine`), and re-cutting it as a proxied CNAME to the
    deployment's `endpoint` would 404, because App Engine routes by Host header. Every gate above still
    runs: record-only skips the write, never the refusals.

    THE `replace` PASSED TO `create_cname` IS DECIDED FROM THE OCCUPANCY VERDICT, not inherited and not
    constant — see the comment at the pre-flight. `HOST_YOURS` (the owner re-pointing their own recorded
    binding) replaces; everything else is a bare POST, so a duplicate at a host the book knows nothing
    about is REFUSED BY CLOUDFLARE rather than deleted by this estate."""
    from .held_domain import apex_of, apex_offer_refusal
    from .domain_mapping import DomainMappingError

    if canonical_kind(request.get("kind") or "") != "link_domain":
        raise ValueError(f"not a link_domain request: kind={request.get('kind')!r}")
    params = dict(request.get("params") or {})
    host = normalize_host(params.get("host") or "")
    resource_id = (params.get("resource_id") or "").strip()
    if not host or not resource_id:
        raise ValueError("link_domain needs params.host and params.resource_id")
    requester = (request.get("requester") or "").strip()
    if not requester:
        raise ValueError(
            f"link_domain request {request.get('uuid')!r} names no requester — refusing rather than binding "
            f"a host to an owner nobody stated. A mapping with no `owner` reads UNKNOWN forever (never "
            f"'unowned'), so this link would create a host the occupancy gate refuses to everyone, its own "
            f"requester included, until a custodian states an owner by hand.")

    held, offered = inventory.held_domains(), inventory.offered_apexes()
    refusal = apex_offer_refusal(host, held=held, offered=offered)
    if refusal is not None:
        raise DomainMappingError(refusal)
    apex = apex_of(host, offered=offered)

    deployment = _deployment_for(inventory, resource_id)
    if deployment is None:
        raise DomainMappingError(
            f"no deployment in this inventory claims {resource_id!r}, so there is nothing to link "
            f"{host} to. `link_domain` binds a deployment that ALREADY runs — filing the mapping anyway "
            f"would create a cname resolving to nothing, which is the finding the cname audit exists to "
            f"raise rather than something the governed path should be manufacturing. Deploy first "
            f"(`deploy_service`), or use `expose_service` to deploy and bind in one act.")

    # THE OCCUPANCY PRE-FLIGHT, before the zone is touched. Unlike the expose path there is no deploy to
    # sequence around, but the CNAME write below may still DELETE whatever record is live at the host (see
    # `replace_incumbent`) — so a refusal that arrived after it would have destroyed the incumbent's DNS on
    # its way to saying no. The identical rule runs again at file time inside `file_domain_mapping`; it
    # stays there for the reason stated on the expose path — an unreachable refusal is cheap, and its
    # unreachability should not be load-bearing.
    existing = inventory.domain_mapping_for(host)
    check_host_publishable(existing, requester)

    # A PROXIED CNAME CANNOT ROUTE TO CLOUD RUN, and filing one is worse than refusing: DNS resolves, the
    # record reads correct, the audit sees a bound host — and every request gets Google's own
    # `404 "Error 404 (Not Found)!!1"`, because the Google frontend routes by `Host` header and knows
    # nothing of the custom name. Measured live on mummai 2026-09-14: `starter-app.example.org` served
    # Google's 404 while the service answered its own FastAPI 404 on the `*.run.app` host. Nothing about
    # the filed record says which of those you will get.
    #
    # THIS IS THE SAME FACT THE APP ENGINE PARAGRAPH ABOVE ALREADY STATES — "an App Engine host is an
    # unproxied CNAME to ghs.googlehosted.com plus a GCP domain mapping … re-cutting it as a proxied CNAME
    # to the deployment's endpoint would 404, because App Engine routes by Host header". Cloud Run has the
    # identical property; only App Engine had been noticed.
    #
    # THE ESCAPE IS RECORD-ONLY, deliberately, and it is the whole point of the branch. `cloudflare=None`
    # files the mapping and touches no zone — which is exactly the correct act for a Cloud Run host whose
    # binding was cut by a DOMAIN MAPPING (a DNS-only CNAME to ghs.googlehosted.com). So this refuses
    # MANUFACTURING an unroutable binding, never RECORDING a real one.
    # EVERY TARGET OF THIS FULFILMENT ROUTES BY HOST HEADER, which is the fact the whole branch rests on.
    # `_deployment_for` scans `list_cloudrun_services()` and nothing else, so a linkable target is always a
    # `cloudrun_service` record — and its `platform` is `cloud_run` or `app_engine`, both of which are
    # Google frontends that answer their own `404 "Error 404 (Not Found)!!1"` for a name they were never
    # given. There is no arm for "an origin that serves any Host": this function cannot reach one.
    #
    # That is why the proxied-CNAME path is GONE rather than kept as a default. It was written when the
    # estate's hosts pointed at VMs with public IPs — which serve any Host — and no record this function
    # can look up describes one. Keeping it as the `else` made it dead code that a future platform would
    # silently inherit, and a trace over the suite proved it: it executed zero times in 1453 tests.
    platform = platform_of(deployment)
    if platform == "cloud_run":
        mapping_kind, dns_target = "domain_mapping", "ghs.googlehosted.com"
    elif platform == "app_engine":
        mapping_kind, dns_target = "appengine_domain_mapping", "ghs.googlehosted.com"
    else:
        raise DomainMappingError(
            f"cannot bind {host} to {resource_id!r}: its record names platform {platform!r}, and this "
            f"fulfilment knows how to route {DEPLOY_PLATFORMS}. A platform whose Host behaviour nobody has "
            f"stated is refused rather than guessed at — the guess that was here cut a proxied CNAME, "
            f"which resolves and then serves Google's 404.")

    route_by_mapping = cloudflare is not None and platform == "cloud_run"
    if cloudflare is not None and platform == "app_engine":
        # THE SIBLING WITH THE IDENTICAL CONSEQUENCE, refused rather than left to the old default. An App
        # Engine host is its own GCP domain mapping plus an unproxied CNAME (`physical.appengine
        # .expose_appengine`), and `gcloud run domain-mappings` cannot create one — so this fulfilment can
        # RECORD such a host (below) and must not pretend it can cut one.
        raise DomainMappingError(
            f"cannot bind {host} to {resource_id!r} from here: it is an APP ENGINE service, whose host is "
            f"an unproxied CNAME to ghs.googlehosted.com plus a GCP domain mapping that `expose_service` "
            f"creates (`physical.appengine.expose_appengine`) — a Cloud Run mapping cannot stand in for "
            f"it. Expose it there, then file the live binding here with `record_existing`.")
    if route_by_mapping and run_mapping is None:
        raise DomainMappingError(
            f"cannot bind {host} to {resource_id!r}: it is a CLOUD RUN service, and this fulfilment has no "
            f"`run_mapping` seam to create the domain mapping Google routes by. Cutting a proxied CNAME "
            f"instead is what this refusal exists to stop — it resolves, the record reads correct, and "
            f"every request gets Google's own 404. Inject the seam (the tool wrapper does), or file the "
            f"binding of an ALREADY-live host with `record_existing`, which touches no zone.")

    # WHETHER THE ZONE WRITE MAY DELETE AN INCUMBENT — decided from the occupancy verdict the gate above
    # just cleared, and spelled at the `create_cname` call below. `replace` is NOT inherited from the
    # client: `CloudflareZone.create_cname` is a bare POST by default, and this call site is the only layer
    # holding the reason a delete would be allowed.
    #
    # THE EXPOSE PATH PASSES `replace=True` UNCONDITIONALLY AND THIS ONE MUST NOT, because the two acts
    # differ in what "free" means. `expose_service` has just DEPLOYED the thing it is binding: the host it
    # writes is one this estate is bringing into existence. `link_domain` binds a deployment that already
    # runs, and its defining population is the host that is already LIVE IN DNS and simply unrecorded in
    # the book — `www.mnembyte.net` is exactly that. For such a host `host_occupancy` says HOST_FREE, and
    # that verdict is a statement about the BOOK's knowledge, never about the zone: nothing in this
    # inventory has ever looked at DNS. So a blanket `replace=True` here would let a governed operator ask
    # DELETE a live CNAME the custodian never recorded and cannot describe — converting the one class the
    # DNS completeness audit exists to FIND into a class this tool silently destroys, with the record it
    # files then claiming a binding it had just re-cut.
    #
    # HOST_YOURS is the one verdict that says otherwise: the book holds a LIVE mapping, this requester owns
    # it, and the record names the `dns_record_id` about to be superseded. That is a re-point of a binding
    # the custodian authored, and it needs the delete — a bare POST there is Cloudflare's duplicate-CNAME
    # rejection (81053/81058) on the owner's own re-link, the same 500 the expose path had.
    #
    # So the bare POST is kept for every other case, and Cloudflare's rejection IS the answer rather than a
    # bug: a duplicate on a host the book records nothing for means the zone holds a binding this book
    # cannot account for. The remedy is to RECORD it (drive this fulfilment with `cloudflare=None`, which
    # files the mapping and touches no zone), not to re-cut it.
    replace_incumbent = host_occupancy(existing, requester) == HOST_YOURS

    # WHERE DNS POINTS IS GOOGLE'S NAME, decided above from the platform — never a value the ask supplies.
    # `target` is not in `_LINK_DOMAIN_PARAM_KEYS` precisely so it cannot be: an ask that named its own
    # target could point a host under the custodian's apex at any machine on the internet, which is a
    # different act from binding a deployment the custodian can see.
    #
    # It is no longer the deployment's own endpoint. That was right when a host could be a proxied CNAME
    # to an origin serving any Host; this function cannot reach such a target (see the platform block
    # above), and pointing DNS at a `*.run.app` name is exactly the binding that resolves and then serves
    # Google's 404.
    subdomain = host[:-(len(apex) + 1)]
    provision = None
    # THE MAPPING IS THE ROUTE; THE CNAME IS ONLY HOW DNS FINDS IT. Google learns the host and issues the
    # cert from the mapping, and the CNAME must be DNS-ONLY — proxying it reintroduces the Host problem the
    # mapping just solved AND blocks cert issuance. (The platform block above is where the choice is made
    # and why; this is the act.)
    if route_by_mapping:
        # The mapping is created FIRST and its own CNAME target is what the record then points at — the
        # seam returns what Google says to point at rather than this layer assuming `ghs.googlehosted.com`,
        # because an unsupported region is refused HERE, by the thing that knows.
        def provision():   # noqa: E306 — the DNS act, run FIRST by commission_domain_mapping
            # THE DEPLOYMENT RECORD, not just its id: the mapping is created in the service's OWN region
            # and project, and those are facts the inventory holds rather than anything a caller should be
            # configuring twice. A seam given only an id would have to be told them separately, and the
            # copy that drifts is the one that is not read from the record.
            out = run_mapping(deployment, host) or {}
            cname_to = str(out.get("cname_target") or dns_target)
            return {"dns_record_id": cloudflare.create_cname(subdomain, cname_to, proxied=False,
                                                             replace=replace_incumbent),
                    "target": cname_to}


    from .inventory import service_record_path
    mapping = commission_domain_mapping(
        inventory, host=host, resource_id=resource_id, root_domain=apex,
        tier=params.get("tier") or "testnet",
        mapping_kind=mapping_kind if provision is not None else None,
        # WHAT IS RECORDED IS WHAT WAS OBSERVED. On the writing arm that is the shape just cut. On the
        # RECORD-ONLY arm this fulfilment reads no DNS at all, so it does not know how the live host is
        # bound — and `expose_service` still cuts proxied CNAMEs (the recorded follow-up), so a host cut
        # that way and recorded here would be filed as a domain mapping it is not. `mapping_kind`/`target`
        # are optional on the record precisely so absence can mean UNKNOWN; this estate's own rule is that
        # absence is a question and is never inferred from the shape (`domain_mapping.RESOURCE_KIND_UNKNOWN`).
        provision=provision, target=dns_target if provision is not None else None,
        held_domains=held,
        resource_kind=params.get("resource_kind"),
        service_yobj=service_record_path(deployment),
        # WHOSE the host is, from the request's `requester` and nowhere else. `params.owner` is refused at
        # build time (`requests._refuse_owner_params`), so an ask cannot reach this argument.
        owner=requester,
        signer=signer, committed_at=committed_at)
    return {"host": host, "root_domain": apex, "resource_id": resource_id,
            "dns_record_id": mapping.get("dns_record_id")}


def _check_retire_authorized(existing: dict, request: dict, *, custodian_override: bool) -> None:
    """May THIS requester retire THIS host? Raises `DomainMappingError` if not; returns None to proceed.

    Retiring is a LIFECYCLE act on somebody's binding: it deletes the CNAME from the zone and releases the
    host, after which `host_occupancy` reads the tombstone as `HOST_FREE` and the next publish takes it. So
    it is the owner's decision, or the custodian's on their behalf, and nobody else's — which is exactly
    what `is_refresh_of_the_same_binding` refuses to treat as a refresh at the record layer. This is the
    same rule stated at the layer that has the requester in hand.

    An OWNER-UNKNOWN host needs the override rather than being retireable by anyone who asks. That is the
    `owner_of` reading applied consistently: absence is a question, and the answer to it is not "whoever
    asked first". It is stated as its own refusal because the operator-facing remedy differs — there is
    nobody to be, so a human custodian decides."""
    from .domain_mapping import OWNER_UNKNOWN, DomainMappingError, owner_of

    if custodian_override:
        return
    owner, host = owner_of(existing), existing.get("host")
    requester = (request.get("requester") or "").strip()
    if owner is OWNER_UNKNOWN:
        raise DomainMappingError(
            f"host {host} has no recorded owner, so this retire cannot be shown to be the owner's. "
            f"Retiring releases the host — the next publish takes it — so it is not something an "
            f"owner-unknown record makes available to whoever asks first. A custodian retires it "
            f"deliberately (custodian_override), or states the owner first.")
    if requester != owner:
        raise DomainMappingError(
            f"host {host} is owned by {owner!r}, and this retire_domain was filed by {requester!r} — "
            f"retiring deletes the CNAME and releases the host for the next publish to take, so it "
            f"belongs to the owner. The owner retires their own host; a custodian acting for them "
            f"passes custodian_override.")


def fulfil_retire_domain(inventory: Any, request: dict, *, cloudflare: Optional[CloudflareZone] = None,
                         held_domains: Optional[set] = None, signer: Any,
                         committed_at: str, custodian_override: bool = False) -> dict:
    """Fulfil ONE approved `retire_domain` request — the INVERSE of publish_application's subdomain
    step: unmap a host the custodian published. `target` = the host FQDN (e.g. family-site.example.org).

    **THE REQUESTER MUST BE THE HOST'S OWNER**, and this function is where that is checked — the record
    STATES the owner and the fulfilment has to read it. Nothing else will: `_REBUILDABLE_MAPPING_FIELDS`
    carries `owner` forward, so the retire write re-states the VICTIM's owner and the occupancy gate
    correctly reads `HOST_YOURS` no matter who asked. Driven end to end before this check existed: a
    stranger's `retire_domain` deleted Alice's CNAME from the zone, released the host, and then published
    over it — and the occupancy wall, which is written and tested and correct, fired zero times, because
    the sequence it guards was reached by a caller that had already decided the act was authorized.
    `retire_domain` being in `policy.NON_DELEGABLE_KINDS` (so a human always sees it) is not the same
    property: a human approving "retire family-site.example.org" is not told whose host it is.

    `custodian_override=True` is the legitimate exception — the custodian retiring on an owner's behalf, or
    retiring a legacy host whose owner was never recorded — and it is an EXPLICIT ARGUMENT of this
    fulfilment, never a field an ask can set. A `params.custodian_override` would be the request asking to
    skip the check that exists to judge it. It rides through to `file_domain_mapping`, where it skips the
    occupancy gate ONLY: a mainnet host is still unretireable, override or not.

    RETIRING IS ALWAYS AVAILABLE, except where permanence forbids it. A record the ledger cannot retire is
    one it is stuck with, so the rebuild below runs its carried fields through `retire_carry`, which drops
    any statement no legal record may make (a `managed_externally`/`service_yobj` contradiction, a drifted
    closed vocabulary). Only the MAINNET freeze refuses a retire, and it refuses it as a rule rather than
    as a side effect of the record's own history.

    Book-driven, intent recorded FIRST (like stop_service): (1) find the existing `domain_mapping`
    record for the host; (2) re-file it with status="retired" — the PERMANENCE GATE
    (`file_domain_mapping` → `resolve_mapping_write`) RAISES `DomainMappingError` for a MAINNET host (a
    mainnet URL binding is permanent, so a mainnet host is never reached in step 3); (3) THEN, if a
    `cloudflare` zone is wired and the record carried a `dns_record_id`, delete the CNAME so the host
    stops resolving. Retiring keeps the record (append-only — `list_domain_mappings(include_retired=True)`
    still shows it); it never hard-deletes. Idempotent: an already-retired host returns without a re-file.

    Returns `{host, status: "retired", dns_record_id, dns_deleted}` — the request's `result` window;
    `dns_deleted` is None when no CNAME teardown was attempted (no zone wired or no id on the record)."""
    if request.get("kind") != "retire_domain":
        raise ValueError(f"not a retire_domain request: kind={request.get('kind')!r}")
    host = normalize_host(request.get("target") or "")
    if not host:
        raise ValueError("retire_domain needs a target (the host FQDN to retire)")
    if held_domains is None:
        held_domains = inventory.held_domains()   # default the held-apex set from the first-class registry

    existing = next((m for m in inventory.list_domain_mappings(include_retired=True)
                     if m.get("host") == host), None)
    if existing is None:
        raise ValueError(f"no domain mapping for host {host!r} to retire")
    # AUTHORIZE BEFORE ANYTHING ELSE, including before the idempotent early return — a stranger must not
    # learn from the reply whether a host they do not own is already retired, and a refusal that comes
    # after a state-dependent branch is a refusal with a side channel.
    _check_retire_authorized(existing, request, custodian_override=custodian_override)
    if existing.get("status") == "retired":
        return {"host": host, "status": "retired", "dns_record_id": existing.get("dns_record_id"),
                "dns_deleted": None}   # idempotent — already retired, no re-file, no DNS act

    # (2) intent first — flip the record to retired. The permanence gate rejects a MAINNET host BEFORE any
    # DNS teardown: a retire rejected by ANY of `file_domain_mapping`'s refusals — the permanence rule, the
    # record's own consistency, the disposition restatement, or the schema — touches neither the tree nor
    # the zone. That method's type upgrade is a write, but it runs after ALL of them (see the ordering
    # comment there), so the claim holds unqualified rather than gate-scoped.
    #
    # CARRY THE WHOLE RECORD FORWARD (the `_REBUILDABLE_FIELDS` discipline from publish_service, which
    # exists because a hand-list here silently DROPPED `project`/`region`/`project_uuid` and the whole App
    # Engine set on every publish). The hand-list this replaces would have dropped `managed_externally`,
    # `resource_kind` and `service_yobj` on every retire — turning a custodian's explicit "not ours" back
    # into an absence, which is the one thing the completeness identity cannot survive.
    carried = retire_carry({k: v for k, v in existing.items() if k in _REBUILDABLE_MAPPING_FIELDS})
    # THE ESCAPE FOR AN ALREADY-WEDGED RECORD, and it is `retire_carry` — one implementation, next to the
    # rules it escapes, so a rule added there cannot quietly create a record with no legal next move.
    # `mapping_record_refusal` refuses the externally-managed-plus-service_yobj contradiction AND a drifted
    # closed vocabulary at file time, so no new one of either can be created — but a record that predates
    # a rule would otherwise be unretirable FOREVER, because this rebuild goes through the builder and the
    # builder applies exactly that rule set. A host that can never be retired is worse than the offending
    # write being refused, so the retire resolves it the only way that invents nothing: it drops the
    # offending STATEMENT and keeps everything the custodian actually authored. The version trail keeps
    # the original record; nothing is erased. (Issue #512 for the vocabulary half.)
    retired = build_domain_mapping(
        existing["host"], existing["resource_id"], existing["root_domain"],
        **{**carried, "status": "retired"})
    inventory.file_domain_mapping(retired, signer=signer, committed_at=committed_at,
                                  held_domains=held_domains,
                                  # The occupancy gate refuses a status change by anyone who is not the
                                  # owner (retiring RELEASES the host — it is not a refresh). A custodian
                                  # retire on an owner's behalf, and a retire of an owner-unknown legacy
                                  # host, are authorized above rather than here, so the gate has to be told.
                                  custodian_override=custodian_override)

    # (3) THEN the actual DNS teardown — only after the intent is recorded. Best-effort by design: a zone
    # may not be wired (record-only retire) or the record may predate dns_record_id capture.
    dns_record_id = existing.get("dns_record_id")
    dns_deleted = None
    if cloudflare is not None and dns_record_id:
        dns_deleted = cloudflare.delete_cname(dns_record_id)
    return {"host": host, "status": "retired", "dns_record_id": dns_record_id,
            "dns_deleted": dns_deleted}
