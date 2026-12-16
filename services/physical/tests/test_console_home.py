"""The Archivist's minimal home (2026-12-07): what runs where, the way to the custodian console, make a new archive."""
from physical.console import pages, services


def _status(gcp=None):
    return {"backend": "session", "mode": "session", "genesis": "0xab", "founded": True, "up": True, "joined": False,
            "archive_node": True, "gcp": gcp,
            "services": [{"name": "processor", "where": "local", "running": True, "healthy": True, "state": "up",
                          "ports": [8070]}]}


GCP = services._clean_gcp({
    "project": "p1", "region": "r1", "billing_url": "https://console.cloud.google.com/billing/linkedaccount?project=p1",
    "custodian_console": "https://console-dot-p1.appspot.com/",
    "parts": [{"part": "chain", "kind": "Compute Engine VM", "resource": "node-1 (r1-b)", "address": "",
               "console_url": "https://console.cloud.google.com/compute/instancesDetail/zones/r1-b/instances/node-1?project=p1"},
              {"part": "index", "kind": "App Engine service", "resource": "index",
               "address": "https://index-dot-p1.appspot.com",
               "console_url": "https://evil.example/steal"}]})


def test_no_archive_says_so_and_offers_to_make_one():
    page = pages.home_page([], available=True, consoles={})
    assert "no archive on this machine yet" in page and "Make a new archive" in page
    assert "Bring another archive under management" in page


def test_an_archive_on_gcp_lists_its_parts_and_only_google_console_links():
    page = pages.home_page([{"name": "demo", "status": _status(GCP), "error": None}], available=True, consoles={})
    assert "On Google Cloud" in page and "node-1 (r1-b)" in page and "https://index-dot-p1.appspot.com" in page
    assert "console.cloud.google.com/compute" in page and "evil.example" not in page
    assert "Make a new archive" in page                     # a new archive is offered beside existing ones
    assert "Open the custodian console" not in page        # not shown until the console has answered


def test_the_custodian_console_link_appears_once_it_answered():
    page = pages.home_page([{"name": "demo", "status": _status(GCP), "error": None}], available=True,
                           consoles={"demo": "https://console-dot-p1.appspot.com/"})
    assert 'href="https://console-dot-p1.appspot.com/"' in page and "Open the custodian console" in page


def test_a_local_archive_says_it_runs_here():
    page = pages.home_page([{"name": "home", "status": _status(None), "error": None}], available=True, consoles={})
    assert "Runs on this machine." in page and "On Google Cloud" not in page


def test_bad_gcp_fields_are_dropped_not_shown():
    g = services._clean_gcp({"project": "p", "custodian_console": "javascript:alert(1)",
                             "billing_url": "http://x", "parts": [{"part": "x", "address": "http://plain"}]})
    assert g["custodian_console"] == "" and g["billing_url"] == "" and g["parts"][0]["address"] == ""
    assert services._clean_gcp({"error": "cannot read"})["error"] == "cannot read"
    assert services._clean_gcp("nonsense") is None


def test_only_a_self_host_console_address_is_probed_or_linked():
    """Review of #1239: a hand-edited placement must never point the console's probe at a local port or another host."""
    for bad in ("https://console-dot-x@127.0.0.1:8070/#.appspot.com/", "https://evil.example/",
                "https://console-dot-p1.appspot.com.evil.example/"):
        assert services._clean_gcp({"project": "p1", "custodian_console": bad, "parts": []})["custodian_console"] == ""
    assert services._clean_gcp({"project": "p1", "custodian_console": "https://console-dot-proj-x2.appspot.com/",
                                "parts": []})["custodian_console"] == "https://console-dot-proj-x2.appspot.com/"


def test_an_archive_fully_on_gcp_is_not_degraded():
    st = _status(GCP)
    st["services"] = []
    page = pages.home_page([{"name": "demo", "status": st, "error": None}], available=True, consoles={})
    assert "degraded" not in page
