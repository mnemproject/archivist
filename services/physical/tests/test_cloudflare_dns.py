"""`physical.cloudflare_dns` — the live DNS listing, and the two ways it can lie.

The reader is one half of the cname audit's honesty. The reconcile can only be as complete as the row set
it is handed, so what is pinned here is:

  1. the module is structurally INCAPABLE of writing — no method that creates or deletes, and a transport
     seam with no method and no payload parameter, so a write is not declined, it is unsayable;
  2. the page walk reaches the LAST page, and REFUSES rather than truncating when it cannot establish
     that it did — a sweep that saw page 1 of 3 and reported as complete makes every "nothing unrecorded"
     claim a lie;
  3. a failed or partial listing never escapes as ROWS. `discover_dns` hands back `([], errors)`, never
     the fraction that happened to arrive, so a consumer that ignored `errors` would get an obviously
     empty answer rather than a plausibly short one;
  4. an apex with NO visible zone is a refusal, not an empty DNS surface — unknown records are unknown.
"""
import inspect

import pytest

from physical import cloudflare_dns as cf
from physical.cloudflare_dns import CloudflareDnsReader, DnsListingFailed, discover_dns


def _rows(n, first=0):
    return [{"id": f"r{first + i}", "type": "CNAME", "name": f"h{first + i}.acme.net",
             "content": "svc.example.com"} for i in range(n)]


def _get(table):
    """A `get(path) -> body` seam over a `{key: body-or-exception}` table, recording every call.

    Keys are either `"/zones?name"` (the zone lookup) or an INT page number. The page is read out of the
    query string rather than matched as a substring, because `"page=1"` is a substring of
    `"per_page=100"` — a fake that matched loosely would answer page 2 with page 1's body and quietly
    turn the pagination tests into tests of nothing."""
    calls = []

    def get(path):
        calls.append(path)
        key = "/zones?name" if "/zones?name" in path else int(
            path.split("?", 1)[1].split("page=", 1)[1].split("&", 1)[0])
        body = table.get(key, {"result": [], "result_info": {"total_pages": 1}})
        if isinstance(body, Exception):
            raise body
        return body

    get.calls = calls
    return get


def _reader(table):
    return CloudflareDnsReader(get_factory=lambda _token: _get(table))


# ---- (1) it cannot write ------------------------------------------------------------------------------

def test_the_reader_offers_exactly_two_reads_and_no_write():
    """The expected set is written out here, independently — not derived from the class — so ADDING a
    write method to the module fails this test instead of being absorbed by it."""
    public = {n for n, _ in inspect.getmembers(CloudflareDnsReader, inspect.isfunction)
              if not n.startswith("_")}
    assert public == {"zone_ids_for", "dns_records"}


def test_the_transport_seam_cannot_express_a_write():
    """The vendored clients inject `api(method, path, payload)`, which carries the whole write capability
    alongside the two reads this module needs. Here the seam is `get(path)`: one parameter, no method, no
    body. A POST is not refused, it is unsayable — which is a property of the signature rather than of
    anybody's discipline."""
    params = list(inspect.signature(cf._httpx_get("tok")).parameters)
    assert params == ["path"]


def test_the_module_names_no_mutating_http_verb():
    """Belt to the signature's braces: a future edit that reached for a write would have to name one of
    these, and this fails the moment it does."""
    source = inspect.getsource(cf)
    for verb in ('"POST"', '"PUT"', '"PATCH"', '"DELETE"'):
        assert verb not in source, f"{verb} appears in a module that must only ever read"


# ---- (2) the page walk --------------------------------------------------------------------------------

def test_the_walk_follows_every_page_to_the_last_one():
    """Three pages, 250 rows. MUTATION CAUGHT: dropping the loop (returning page 1) leaves 100."""
    pages = {1: {"result": _rows(100, 0), "result_info": {"total_pages": 3}},
             2: {"result": _rows(100, 100), "result_info": {"total_pages": 3}},
             3: {"result": _rows(50, 200), "result_info": {"total_pages": 3}}}
    got = _reader(pages).dns_records("zone1", "tok")
    assert [r["id"] for r in got] == [f"r{i}" for i in range(250)]


def test_a_full_page_with_no_readable_page_count_REFUSES_rather_than_truncating():
    """Cloudflare said nothing about how many pages there are and returned a FULL one, so whether more
    records exist is UNKNOWN. Stopping here would report a partial sweep as a complete one — and the rows
    on the pages nobody fetched are exactly the unrecorded hosts the audit exists to find."""
    reader = _reader({1: {"result": _rows(cf.PER_PAGE)}})
    with pytest.raises(DnsListingFailed, match="unknown"):
        reader.dns_records("zone1", "tok")


def test_a_SHORT_page_with_no_page_count_is_legitimately_the_end():
    """The complement, and the reason the rule above is about the page in hand rather than about the
    missing field: fewer rows than were asked for means there is no next page to miss. Without this the
    reader would refuse every small zone and the audit could never run at all."""
    assert len(_reader({1: {"result": _rows(3)}}).dns_records("zone1", "tok")) == 3


def test_a_page_walk_that_never_reaches_its_claimed_last_page_REFUSES():
    """A zone whose `result_info` keeps promising another page must not spin, and must not hand back what
    it collected on the way: a truncated listing is the failure this whole module is shaped against."""
    forever = {"result": _rows(1), "result_info": {"total_pages": 10_000}}
    reader = CloudflareDnsReader(get_factory=lambda _t: (lambda _path: forever))
    with pytest.raises(DnsListingFailed, match="truncated"):
        reader.dns_records("zone1", "tok")


# ---- (3) a failed listing is not an empty one ---------------------------------------------------------

def test_a_records_listing_failure_is_an_ERROR_and_yields_no_rows():
    rows, errors = discover_dns("acme.net", token="tok", reader=_reader(
        {"/zones?name": {"result": [{"id": "z1"}]},
         1: DnsListingFailed("403 Forbidden")}))
    assert rows == [] and [stage for stage, _why in errors] == ["dns_records"]
    assert "403" in errors[0][1]


def test_a_PARTIAL_listing_never_escapes_as_rows():
    """THE property. Page 1 arrived, page 2 did not. There is exactly ONE listing on this surface, so
    "some of it" is not a smaller true answer — it is a false one, and a caller that ignored `errors`
    would classify every host on page 2 as absent. So the rows the walk collected are DROPPED and the
    caller gets an obviously empty answer beside a loud error, never a plausibly short one."""
    reader = _reader({"/zones?name": {"result": [{"id": "z1"}]},
                      1: {"result": _rows(100), "result_info": {"total_pages": 2}},
                      2: DnsListingFailed("upstream timeout")})
    rows, errors = discover_dns("acme.net", token="tok", reader=reader)
    assert rows == [], "a partial sweep must not be handed back as a listing"
    assert errors and errors[0][0] == "dns_records"


def test_a_clean_listing_reports_no_errors():
    """The fixture must be able to SUCCEED, or every refusal above proves nothing."""
    rows, errors = discover_dns("acme.net", token="tok", reader=_reader(
        {"/zones?name": {"result": [{"id": "z1"}]},
         1: {"result": _rows(2), "result_info": {"total_pages": 1}}}))
    assert errors == [] and len(rows) == 2


# ---- (4) the zone lookup ------------------------------------------------------------------------------

def test_no_visible_zone_is_a_REFUSAL_not_an_empty_dns_surface():
    """An apex whose records cannot be listed is an apex whose records are UNKNOWN. Returning `([], [])`
    here would reconcile as "no live host under this apex", which is a confident negative built out of a
    permission gap — and, filed, an immutable one."""
    rows, errors = discover_dns("acme.net", token="tok", reader=_reader({"/zones?name": {"result": []}}))
    assert rows == [] and errors and errors[0][0] == "zone"
    assert "UNKNOWN" in errors[0][1]


def test_two_matching_zones_are_a_REFUSAL_rather_than_a_choice():
    """Auditing one of two zones would state completeness over part of the surface."""
    rows, errors = discover_dns("acme.net", token="tok", reader=_reader(
        {"/zones?name": {"result": [{"id": "z1"}, {"id": "z2"}]}}))
    assert rows == [] and errors and "ambiguous" in errors[0][1]


def test_the_zone_lookup_normalizes_the_apex():
    """`Acme.NET.` and `acme.net` are one zone — the same normalization the mapping record's own uuid5 is
    keyed on, so the audit cannot look up a zone under a spelling the book never uses."""
    get = _get({"/zones?name": {"result": [{"id": "z1"}]}})
    CloudflareDnsReader(get_factory=lambda _t: get).zone_ids_for("  Acme.NET. ", "tok")
    assert get.calls == ["/zones?name=acme.net"]


def test_an_apexless_discovery_refuses_before_asking_anything():
    rows, errors = discover_dns("", token="tok", reader=_reader({}))
    assert rows == [] and errors and errors[0][0] == "apex"
