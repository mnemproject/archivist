"""Cloudflare DNS DISCOVERY — the live listing half of the cname audit, and NOTHING ELSE.

`physical.dns_reconcile` reconciles the live DNS under a custodian apex against the book's
`domain_mapping` records. This module is where that live listing comes from: the zone lookup for an
apex, and the paginated `dns_records` listing for that zone. It is the sibling of
`physical.gcp_discovery` — same shape, same discipline, different provider — and it is deliberately the
READ HALF of `physical.publish.CloudflareZone`, which owns every write this estate makes to a zone.

**IT CANNOT WRITE, STRUCTURALLY, AND THAT IS THE POINT OF THE TRANSPORT SIGNATURE.** The vendored
clients (`publish.CloudflareZone`, mnem-cloud's `LiveCloudflare`) inject an
`api(method, path, payload) -> dict` callable, which is the right seam for a client that creates and
deletes records. Vendoring that signature here would carry the whole write capability along with the two
read calls: any future edit in this module — or any caller handing it a transport — could express a
POST or a DELETE, and the audit's own discovery would be able to change the thing it is auditing. So the
seam here is `get(path) -> dict`. There is no method parameter and no payload parameter, so a write is
not something this module declines to do, it is something it has no way to say. `create_cname`,
`create_record`, `delete_record` and `txt_roundtrip` are all deliberately absent; every live write stays
in `publish.py` where the publish path already governs it — including the record LISTING that a
`replace=True` write needs, which is `CloudflareZone.list_records` and not this reader. A replace lists
and deletes in the same breath, so its listing belongs to the client that may delete; borrowing this one
for it would put a read used to authorize a delete inside the module whose whole claim is that nothing
downstream of it can write.

**A FAILED LISTING IS NOT AN EMPTY ONE**, and for this surface a PARTIAL listing is not a complete one
either. `discover_dns` returns `(rows, errors)` exactly as `discover_gcp` does, and every consumer must
refuse a verdict while `errors` is non-empty — `physical.domain_audit_run` files no run at all. The
reason is the same one `gcp_discovery` states and it is sharper here: the whole claim this audit exists
to make is "every live host under this apex is accounted for", so a sweep that saw page 1 of 3 and
reported as complete makes every "nothing unrecorded" claim a lie, permanently, in an immutable record.
Hence `dns_records` RAISES rather than truncating when it cannot establish that it reached the last page
(see `_total_pages`) — an unknown is never rendered as the end of the list.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from .domain_mapping import normalize_host

_API = "https://api.cloudflare.com/client/v4"
# Cloudflare's maximum `per_page` for dns_records. Asking for the largest legal page keeps the number of
# round trips (and therefore the number of ways a sweep can half-fail) as small as the API allows.
PER_PAGE = 100
# A hard stop, so a zone whose `result_info` keeps claiming another page cannot spin forever. Reaching it
# RAISES — a listing that stopped early is a partial listing, and this module never hands one back as
# though it were whole.
MAX_PAGES = 200


class DnsListingFailed(RuntimeError):
    """A zone lookup or a records listing did not complete — transport failure, an API error, or a page
    walk that could not establish it had reached the end. Raised rather than returned so no partial row
    set can escape as a value; `discover_dns` is the boundary that turns it into an `errors` entry."""


def _httpx_get(token: str) -> Callable[[str], dict]:
    """The production `get(path) -> dict` seam: a bearer-authenticated Cloudflare GET over httpx.

    LAZY httpx import (the convention `publish.py` and mnem-cloud's provisioner both use), so importing
    this module never drags httpx into an environment that only wants the pure reconcile.

    Note what is NOT here: no method argument, no payload argument. This is the whole read capability of
    the module expressed in one callable, and it is why nothing downstream can turn a discovery into a
    write."""

    def get(path: str) -> dict:  # pragma: no cover — the live HTTP call; every caller of it is tested
        import httpx  # noqa: PLC0415 — lazy: only the live path needs it

        try:
            resp = httpx.request("GET", f"{_API}{path}",
                                 headers={"Authorization": f"Bearer {token}"}, timeout=15.0)
        except httpx.HTTPError as e:
            raise DnsListingFailed(f"Cloudflare GET {path} failed: {e}") from e
        body: dict = {}
        try:
            body = resp.json()
        except ValueError:
            pass
        if resp.status_code >= 300 or not body.get("success", resp.status_code < 300):
            errs = body.get("errors") if isinstance(body, dict) else None
            raise DnsListingFailed(f"Cloudflare GET {path} → {resp.status_code}: "
                                   f"{errs or resp.text[:300]}")
        return body

    return get


def _total_pages(info: Any, n_rows: int) -> Optional[int]:
    """How many pages this listing has, from Cloudflare's `result_info`, or None when that cannot be
    established. PURE.

    None is not "one page". A caller that read an unparseable (or absent) `result_info` as a single page
    would silently truncate every zone larger than `PER_PAGE` — a partial sweep reported as a complete
    one, which is the exact failure this module's docstring refuses. The one case where an absent
    `result_info` IS safely the end is a SHORT page: fewer rows than were asked for means there is no
    next page to miss, and that inference is about the page in hand rather than about a field nobody
    could read."""
    try:
        return int((info or {}).get("total_pages"))
    except (AttributeError, TypeError, ValueError):
        return 1 if n_rows < PER_PAGE else None


class CloudflareDnsReader:
    """The read-only Cloudflare client the cname audit discovers through: an apex → zone id lookup, and
    the zone's DNS records. Two methods, both GETs.

    `get_factory(token) -> get(path) -> dict` is the injected transport (defaults to the live httpx one),
    so every test below runs offline against canned bodies and the only impure line in this module is
    `_httpx_get`'s request. The token is passed per call and held nowhere — the caller resolves it from
    the custodian's sealed secrets, the same way the publish path does."""

    def __init__(self, get_factory: Optional[Callable[[str], Callable[[str], dict]]] = None) -> None:
        self._get_factory = get_factory or _httpx_get

    def zone_ids_for(self, apex: str, token: str) -> list:
        """Every Cloudflare zone id whose name is `apex`. A LIST, not a single id: "no zone" and "two
        zones" are different failures with different fixes (the token cannot see the zone / the account
        holds a duplicate), and collapsing them into a None here would leave `discover_dns` guessing which
        it was looking at."""
        apex = normalize_host(apex)
        if not apex:
            raise DnsListingFailed("a zone lookup needs the apex to look up")
        body = self._get_factory(token)(f"/zones?name={apex}")
        return [str(z.get("id")) for z in (body.get("result") or []) if z.get("id")]

    def dns_records(self, zone_id: str, token: str) -> list:
        """Every DNS record on the zone, following pagination to the LAST page. Returns the raw rows
        (`{id, type, name, content, proxied, …}`) `physical.dns_reconcile` consumes.

        RAISES rather than returning a short list when the walk cannot establish it finished — an
        unreadable `result_info` on a full page, or `MAX_PAGES` reached. The reconcile's completeness
        claim is over "every live host under the apex", so a truncated row set does not degrade the claim,
        it falsifies it: the hosts on the pages nobody fetched are exactly the unrecorded ones the audit
        exists to find, and they would be reported as absent instead of as findings."""
        get = self._get_factory(token)
        out: list = []
        page = 1
        while True:
            body = get(f"/zones/{zone_id}/dns_records?page={page}&per_page={PER_PAGE}")
            rows = body.get("result") or []
            out.extend(rows)
            total = _total_pages(body.get("result_info"), len(rows))
            if total is None:
                raise DnsListingFailed(
                    f"the DNS listing for zone {zone_id} returned page {page} with no readable "
                    f"`result_info.total_pages` and a FULL page of {len(rows)} rows, so whether more "
                    f"records exist is unknown. Stopping here would report a partial sweep as a complete "
                    f"one, and the records on the pages nobody fetched are precisely the unrecorded hosts "
                    f"this audit exists to find.")
            if page >= total:
                return out
            page += 1
            if page > MAX_PAGES:
                raise DnsListingFailed(
                    f"the DNS listing for zone {zone_id} passed {MAX_PAGES} pages without reaching the "
                    f"last one ({total} claimed) — refusing to hand back a truncated listing as a whole "
                    f"one")


def discover_dns(apex: str, *, token: str, reader: Optional[CloudflareDnsReader] = None):
    """Enumerate the live DNS under `apex`. Returns `(rows, errors)`, where `errors` is
    `[(stage, reason)]` for each step that FAILED — `discover_gcp`'s contract exactly, so a consumer
    written against one reads the other without translation.

    **`rows` IS EMPTY WHENEVER `errors` IS NOT**, deliberately, rather than being the partial listing that
    happened to arrive. This is the property `gcp_discovery` gets for free by listing independent resource
    types and gets wrong here if copied literally: there is ONE listing on this surface, so "some of it"
    is not a smaller true answer, it is a false one. A caller that ignored `errors` and used the rows
    would classify every host on the pages it never saw as absent — the report would be shorter, cleaner,
    and wrong in the single direction the audit is built to catch.

    THREE STAGES, EACH A DISTINCT REFUSAL, because the operator's fix differs:
      * the zone lookup failed (auth, a token without Zone:Read);
      * NO zone matched the apex — the custodian believes it holds a domain this token cannot see. Not an
        empty DNS surface: an apex whose records cannot be listed is an apex whose records are UNKNOWN,
        and an unknown must never render as "nothing unrecorded here";
      * TWO or more zones matched — the listing is ambiguous, and picking one would report completeness
        over half of a split zone.
    """
    apex = normalize_host(apex)
    reader = reader or CloudflareDnsReader()
    errors: list = []
    if not apex:
        return [], [("apex", "no apex was given, so there is no zone to list")]
    try:
        zones = reader.zone_ids_for(apex, token)
    except Exception as e:  # noqa: BLE001 — a failed listing is RECORDED, never swallowed
        return [], [("zone", f"{type(e).__name__}: {e}")]
    if len(zones) != 1:
        which = ("no Cloudflare zone is visible for this apex — the token cannot see it, or the apex is "
                 "not held here; its live records are UNKNOWN, which is not the same as absent"
                 if not zones else
                 f"{len(zones)} Cloudflare zones match this apex, so the listing is ambiguous — auditing "
                 f"one of them would state completeness over part of the surface")
        return [], [("zone", which)]
    try:
        rows = reader.dns_records(zones[0], token)
    except Exception as e:  # noqa: BLE001
        return [], [("dns_records", f"{type(e).__name__}: {e}")]
    return rows, errors
