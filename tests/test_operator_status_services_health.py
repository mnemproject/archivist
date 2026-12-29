"""Stage 3 (Custodian Observability): the operator panel's 🩺 Services-health + 📈 Index-load sections.

Both are PURE render projections (stdlib + an explicit clock / injected gauge dicts) — the prober did the
probing and files `service_health` records; the index exposes its counters at `/metrics`+`/acl`+`/integrity`;
these builders only roll that up for the panel. So they unit-test cleanly against fixtures, like
`preservation_alerts`/`key_custody_alerts` before them:

  services_health_view(records, fleet, *, now, stale_after_s) -> worst-wins overall + per-row staleness +
      orphan/unattributed surfacing (a stale row => ⚪ + an attention line: the prober itself may be down).
  index_metrics_view(metrics, acl, integrity, *, top_n)       -> top-N channels by total + watcher slowest +
      acl/integrity pips + attention on acl-not-ok / integrity-not-ok / a high deny share; missing sections
      tolerated (best-effort scrape => empty rows, never a KeyError)."""
import importlib.util
import os

_OPS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops", "operator-status.py")
_spec = importlib.util.spec_from_file_location("operator_status", _OPS)
opstat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(opstat)

NOW = 1_752_400_000.0            # a fixed epoch "now"
FRESH = NOW - 60                 # 1 min ago
STALE = NOW - 7200              # 2 h ago (> the 1 h default)


def _h(ref, status, *, checked_at=FRESH, app_id="arann", detail=None):
    r = {"provider_ref": ref, "status": status, "checked_at": checked_at, "app_id": app_id}
    if detail is not None:
        r["detail"] = detail
    return r


# ---------- services_health_view ----------
def test_worst_wins_overall():
    """The headline is the worst LIVE status across the services — a single down beats any number of ups."""
    v = opstat.services_health_view([_h("media:8066", "up"), _h("index:8800", "down", detail="refused")],
                                    {}, now=NOW)
    assert v["overall"] == "down"
    assert any("index:8800` is down" in a for a in v["attention"])


def test_all_up_is_up():
    v = opstat.services_health_view([_h("media:8066", "up"), _h("index:8800", "up")], {}, now=NOW)
    assert v["overall"] == "up" and v["attention"] == []


def test_stale_record_downgrades_and_raises_attention():
    """A record older than stale_after_s can't be trusted — it renders ⚪ (unknown) and raises the "prober may
    be down" attention line, and it must NOT count as a live `up` in the worst-wins overall."""
    v = opstat.services_health_view([_h("media:8066", "up", checked_at=STALE)], {}, now=NOW)
    row = v["rows"][0]
    assert row["stale"] is True
    assert v["overall"] == "unknown"                       # stale up counted as unknown, not up
    assert any("stale" in a and "prober" in a for a in v["attention"])


def test_stale_threshold_is_configurable():
    v = opstat.services_health_view([_h("media:8066", "up", checked_at=STALE)], {},
                                    now=NOW, stale_after_s=100_000)
    assert v["rows"][0]["stale"] is False and v["overall"] == "up"


def test_orphans_and_unattributed_surface_as_attention():
    fleet = {"orphan_services": ["stray:9999"], "unattributed_books": ["bk-ghost"], "health": "up"}
    v = opstat.services_health_view([_h("media:8066", "up")], fleet, now=NOW)
    assert v["orphans"] == ["stray:9999"] and v["unattributed_books"] == ["bk-ghost"]
    assert any("orphan" in a for a in v["attention"])
    assert any("no backing application" in a for a in v["attention"])


def test_empty_records_and_fleet_are_tolerated():
    v = opstat.services_health_view([], None, now=NOW)
    assert v["overall"] == "up" and v["rows"] == [] and v["attention"] == []


# ---------- index_metrics_view ----------
def _metrics(**channels):
    return {"requests": {"channels": channels}}


def test_top_n_ordering_by_total():
    m = _metrics(
        **{"7": {"read": {"ok": 5, "deny": 0}, "total": 5},
           "12": {"read": {"ok": 90, "deny": 10}, "write": {"ok": 40, "deny": 1},
                  "list": {"ok": 200, "deny": 0}, "total": 341},
           "3": {"list": {"ok": 50, "deny": 0}, "total": 50}})
    v = opstat.index_metrics_view(m, {}, {}, top_n=2)
    assert [r["channel_id"] for r in v["top_channels"]] == ["12", "3"]   # busiest first, capped to top_n
    top = v["top_channels"][0]
    assert top["read"] == 100 and top["write"] == 41 and top["list"] == 200 and top["deny"] == 11


def test_total_defaults_when_absent():
    """A channel with no explicit `total` gets it summed from read/write/list ok+deny (defensive)."""
    m = _metrics(**{"4": {"read": {"ok": 3, "deny": 1}, "write": {"ok": 2, "deny": 0}}})
    v = opstat.index_metrics_view(m, {}, {})
    assert v["top_channels"][0]["total"] == 6


def test_acl_not_ok_raises_attention():
    v = opstat.index_metrics_view({}, {"ok": False, "reason": "cursor stalled", "cursor_lag": 9}, {})
    assert v["acl"]["ok"] is False and v["acl"]["cursor_lag"] == 9
    assert any("ACL projection is NOT ok" in a and "cursor stalled" in a for a in v["attention"])


def test_integrity_not_ok_raises_attention():
    v = opstat.index_metrics_view({}, {}, {"ok": False, "alarm_count": 3})
    assert v["integrity"] == {"ok": False, "alarm_count": 3}
    assert any("integrity is NOT ok" in a and "3 alarm" in a for a in v["attention"])


def test_integrity_alarm_count_from_alarms_list():
    v = opstat.index_metrics_view({}, {}, {"ok": False, "alarms": [{"a": 1}, {"b": 2}]})
    assert v["integrity"]["alarm_count"] == 2


def test_high_deny_share_raises_attention():
    m = _metrics(**{"9": {"read": {"ok": 5, "deny": 30}, "total": 35}})
    v = opstat.index_metrics_view(m, {}, {})
    assert any("channel `9` denies" in a for a in v["attention"])


def test_low_traffic_deny_does_not_raise():
    """A high deny RATIO on tiny traffic (< 20 total) is noise, not a signal — no attention."""
    m = _metrics(**{"9": {"read": {"ok": 1, "deny": 3}, "total": 4}})
    v = opstat.index_metrics_view(m, {}, {})
    assert not any("denies" in a for a in v["attention"])


def test_watcher_slowest_by_avg_duration():
    m = {"watcher": {"last_sweep": {"duration_s": 4.2, "books_refreshed": 3},
                     "channels": [
                         {"channel_id": 5, "avg_duration_s": 0.10, "refresh_count": 10},
                         {"channel_id": 12, "avg_duration_s": 0.90, "refresh_count": 20},
                         {"channel_id": 7, "avg_duration_s": 0.40, "refresh_count": 5}]}}
    v = opstat.index_metrics_view(m, {}, {}, top_n=2)
    slow = v["watcher"]["slowest_channels"]
    assert [c["channel_id"] for c in slow] == [12, 7]       # slowest avg first, capped
    assert v["watcher"]["last_sweep"]["duration_s"] == 4.2


def test_missing_and_partial_metrics_tolerated():
    """The gauges are scraped best-effort — every section/key can be absent. Nothing may KeyError; all rows
    fall back to empty."""
    assert opstat.index_metrics_view({}, {}, {})["top_channels"] == []
    assert opstat.index_metrics_view(None, None, None)["watcher"]["slowest_channels"] == []
    # a channels map present but each entry missing its class dicts
    v = opstat.index_metrics_view(_metrics(**{"1": {}}), {}, {})
    assert v["top_channels"][0]["total"] == 0


# ---------- render: both sections from a fixture status dict ----------
def _status_with_sections():
    return {
        "deployment": {"name": "x", "mode": "local", "refreshed": "now"},
        "you": {}, "chain": {}, "overall": "degraded",
        "services": [], "books": [], "totals": {}, "attention": [],
        "services_health": opstat.services_health_view(
            [_h("media:8066", "up"), _h("index:8800", "degraded", detail="acl lag"),
             _h("relay:9000", "up", checked_at=STALE)],
            {"orphan_services": ["stray:9999"], "unattributed_books": [], "health": "degraded"}, now=NOW),
        "index_metrics": opstat.index_metrics_view(
            _metrics(**{"12": {"read": {"ok": 90, "deny": 10}, "write": {"ok": 40, "deny": 1},
                               "list": {"ok": 200, "deny": 0}, "total": 341}}),
            {"ok": True, "cursor_lag": 0},
            {"ok": True, "alarm_count": 0},
            top_n=5),
    }


def test_render_shows_both_sections():
    md = opstat.render_status(_status_with_sections())
    assert "## 🩺 Services health" in md
    assert "## 📈 Index load" in md
    assert "media:8066" in md and "index:8800" in md
    assert "acl lag" in md                                  # detail rendered in the row
    assert "orphan service" in md.lower()
    # index-load: pips + top-channel row + watcher line
    assert "ACL projection ok" in md
    assert "| `12` | 100 | 41 | 200 | 11 |" in md          # reads · writes · lists · total denies (10+1+0)


def test_render_omits_sections_when_absent():
    """No prober / no gauges => the sections must not render (they are additive, never blank scaffolding)."""
    md = opstat.render_status({"deployment": {}, "you": {}, "chain": {}, "overall": "healthy",
                               "services": [], "books": [], "totals": {}, "attention": []})
    assert "## 🩺 Services health" not in md and "## 📈 Index load" not in md


def test_cumulative_persisted_preferred_over_the_flush_window():
    """The top-channels table must reflect totals across restarts (`persisted` = flush table + live
    tail), not the since-last-flush window — else the busiest channel looks idle right after a flush."""
    m = {"requests": {"channels": {"12": {"read": {"ok": 3, "deny": 0}, "total": 3}}},
         "persisted": {"channels": {"12": {"read": {"ok": 45900, "deny": 310}, "total": 46210}},
                       "flushed_at": 1_752_400_000.0}}
    v = opstat.index_metrics_view(m, {}, {})
    assert v["top_channels"][0]["total"] == 46210        # cumulative, not the 3-request live window
    assert v["top_channels"][0]["read"] == 46210


def test_requests_fallback_when_never_flushed():
    """No `persisted` section (fresh node / flushing disabled / Datastore) → the since-start
    `requests` section is the cumulative truth, and the view falls back to it."""
    m = {"requests": {"channels": {"7": {"list": {"ok": 8, "deny": 0}, "total": 8}}}}
    v = opstat.index_metrics_view(m, {}, {})
    assert v["top_channels"][0]["total"] == 8


def test_refused_unsigned_listings_count_as_denied():
    """An index with INDEX_REQUIRE_LIST_AUTH=1 counts them in their own classes; a channel whose one caller is cut off
    must still raise attention."""
    m = _metrics(**{"9": {"list": {"ok": 0, "deny": 0}, "list_unsigned": {"ok": 0, "deny": 60},
                          "resolve_unsigned": {"ok": 0, "deny": 40}, "total": 100}})
    v = opstat.index_metrics_view(m, {}, {})
    assert v["top_channels"][0]["deny"] == 100 and any("channel `9` denies" in a for a in v["attention"])
