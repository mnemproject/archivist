"""Phase 5 (5a): the operator panel's Custody & Preservation section. The alerts are computed PURELY from
the inventory-sourced storage records (the Phase 4 yObjs) — no chain reads — so a refresh stays light:

  - migration-due   : age (now − accessioned_at) > the medium's service life (media_lifetime, else by kind)
  - fixity-overdue  : last_verified (or, until first verify, accessioned_at) older than the verify cadence
  - under-replicated: a book held by < 2 live copies
  - offline-only    : a book with no ONLINE copy (retrievable only by physically fetching a medium)

`preservation_alerts(media, now=…)` is pure (stdlib + an explicit clock), so it unit-tests cleanly."""
import datetime as dt
import importlib.util
import os

_OPS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops", "operator-status.py")
_spec = importlib.util.spec_from_file_location("operator_status", _OPS)
opstat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(opstat)

NOW = dt.date(2026, 6, 27)
ROOT_A = "blake3://" + "aa" * 32
ROOT_B = "blake3://" + "bb" * 32


def _medium(uuid, *, kind="harddisk", status="online", accessioned="2026-01-01", anchor=ROOT_A,
            lifetime=None, last_verified=None, book="mnem://BK-A/objects/", replicates=None):
    """A storage record shaped like the Phase 4 yObj (the panel reads the bindings off `graph`)."""
    graph = [{"predicate": "custody:storedOn", "yobj": book}]
    if replicates:
        graph.append({"predicate": "identity:replicates", "yobj": replicates})
    rec = {"uuid": uuid, "storage_kind": kind, "status": status, "accessioned_at": accessioned,
           "fixity_anchor": anchor, "graph": graph}
    if lifetime:
        rec["media_lifetime"] = lifetime
    if last_verified:
        rec["last_verified"] = last_verified
    return rec


def test_under_replicated_when_a_book_has_one_copy():
    al = opstat.preservation_alerts([_medium("s1", anchor=ROOT_A)], now=NOW)
    assert ROOT_A in [b["anchor"] for b in al["books"]]
    assert any(b["anchor"] == ROOT_A and b["replicas"] == 1 and b["under_replicated"] for b in al["books"])
    assert al["under_replicated"]


def test_two_copies_clear_the_under_replicated_alert():
    media = [_medium("s1", anchor=ROOT_A),
             _medium("s2", anchor=ROOT_A, status="online", replicates="mnem://INV/objects/storage/s1.yobj")]
    al = opstat.preservation_alerts(media, now=NOW)
    book = next(b for b in al["books"] if b["anchor"] == ROOT_A)
    assert book["replicas"] == 2 and not book["under_replicated"] and not book["offline_only"]
    assert not al["under_replicated"]


def test_offline_only_when_no_copy_is_online():
    media = [_medium("s1", status="offline", anchor=ROOT_A),
             _medium("s2", status="offline", anchor=ROOT_A)]
    al = opstat.preservation_alerts(media, now=NOW)
    book = next(b for b in al["books"] if b["anchor"] == ROOT_A)
    assert book["offline_only"] and not book["under_replicated"]   # 2 copies, but none online
    assert al["offline_only"]


def test_decommissioned_media_do_not_count_as_a_copy():
    media = [_medium("s1", status="online", anchor=ROOT_A),
             _medium("s2", status="decommissioned", anchor=ROOT_A)]
    al = opstat.preservation_alerts(media, now=NOW)
    book = next(b for b in al["books"] if b["anchor"] == ROOT_A)
    assert book["replicas"] == 1 and book["under_replicated"]      # the decommissioned one isn't a copy


def test_migration_due_when_age_exceeds_service_life():
    old = _medium("s1", kind="harddisk", accessioned="2020-01-01")   # ~6.5y on a 5y harddisk
    fresh = _medium("s2", kind="harddisk", accessioned="2026-01-01")  # ~6 months
    al = opstat.preservation_alerts([old, fresh], now=NOW)
    assert "s1" in al["migration_due"] and "s2" not in al["migration_due"]


def test_media_lifetime_overrides_the_kind_default():
    # a harddisk accessioned ~3y ago: default life 5y => not due; an explicit P2Y => due
    rec_default = _medium("s1", kind="harddisk", accessioned="2023-06-27")
    rec_short = _medium("s2", kind="harddisk", accessioned="2023-06-27", lifetime="P2Y")
    al = opstat.preservation_alerts([rec_default, rec_short], now=NOW)
    assert "s1" not in al["migration_due"] and "s2" in al["migration_due"]


def test_fixity_overdue_uses_last_verified_then_falls_back_to_accession():
    recent = _medium("s1", accessioned="2020-01-01", last_verified="2026-05-01")   # verified last month
    stale = _medium("s2", accessioned="2020-01-01", last_verified="2024-01-01")     # >2y since verify
    never = _medium("s3", accessioned="2020-01-01")                                  # never verified, old
    al = opstat.preservation_alerts([recent, stale, never], now=NOW, fixity_cadence_days=180)
    assert "s1" not in al["fixity_overdue"]
    assert "s2" in al["fixity_overdue"] and "s3" in al["fixity_overdue"]


def test_collect_status_folds_preservation_from_inventory_media():
    # inventory-sourced media flow through collect_status into s["preservation"] + the attention list
    inv = {"address": None, "media": [_medium("s1", anchor=ROOT_A)]}   # one copy => under-replicated
    s = opstat.collect_status(name="x", mode="local", rpc_url="ws://127.0.0.1:1", inventory=inv)
    assert "preservation" in s and s["preservation"]["under_replicated"]
    assert any("under-replicated" in a for a in s["attention"])


def test_render_includes_the_custody_and_preservation_section():
    media = [_medium("s1", status="offline", anchor=ROOT_A, accessioned="2018-01-01")]
    s = {"deployment": {"name": "fam"}, "preservation": opstat.preservation_alerts(media, now=NOW)}
    md = opstat.render_status(s)
    assert "Custody & Preservation" in md
    assert "migration" in md.lower() and "replica" in md.lower()
