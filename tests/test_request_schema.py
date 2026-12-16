"""The `request` yType — a BOOK-LOCAL yType for governance requests in an authority's request book. A
status-tracked ask (pending→in_progress→done/rejected) recorded in the book's requests/ area — DATE-SHARDED
at requests/<YYYY-MM>/<DD>/<uuid>.yobj (keyed on the stable created_at, like conversations/), so a book scales
to thousands of requests. Validated against the book-local resolver, walked by the owning authority's loop.
Stays out of the infra census, like agents/ and conversations/. Permanent governance infrastructure (NOT beta)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.device import build_device  # noqa: E402
from content.schema import YObjValidationError  # noqa: E402
from physical.requests import build_request  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

NOW = "2026-07-01"          # a request's stable created_at → its date shard requests/2026-07/01/<uuid>.yobj


def _inv(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    inv = stack.inventory
    inv.define_request_type(signer="op", committed_at="t")           # define the book-local type once
    return inv, chain


def test_file_and_list_a_request(tmp_path):
    inv, _ = _inv(tmp_path)
    req = build_request("grant_balance", target="5Custodian", requester="5Custodian", amount=1_000_000,
                        created_at=NOW)
    _, path = inv.file_request(req, signer="op", committed_at="t")
    assert path == f"/requests/2026-07/01/{req['uuid']}.yobj"          # DATE-SHARDED, not a flat requests/ folder
    got = inv.list_requests()
    assert len(got) == 1
    r = got[0]
    assert r["kind"] == "grant_balance" and r["target"] == "5Custodian"
    assert r["requester"] == "5Custodian" and r["amount"] == 1_000_000
    assert r["status"] == "pending" and r["created_at"] == NOW        # defaults to pending; carries created_at


def test_status_advances_by_re_filing_the_same_shard(tmp_path):
    inv, _ = _inv(tmp_path)
    req = build_request("whitelist_address", target="5NewNode", requester="5Custodian", created_at=NOW)
    inv.file_request(req, signer="op", committed_at="t")
    inv.update_request_status(req["uuid"], "in_progress", created_at=NOW, signer="op", committed_at="t")
    inv.update_request_status(req["uuid"], "done", created_at=NOW, signer="op", committed_at="t")
    got = inv.list_requests()
    assert len(got) == 1                                              # supersedes at the same leaf, not duplicates
    assert got[0]["status"] == "done" and got[0]["uuid"] == req["uuid"]


def test_list_requests_filters_by_status_and_cursors(tmp_path):
    inv, _ = _inv(tmp_path)
    # same created_at ⇒ chronological order collapses to uuid order (the cursor still resumes)
    a = build_request("whitelist_address", target="5A", requester="5A", created_at=NOW)
    b = build_request("grant_balance", target="5B", requester="5B", amount=5, created_at=NOW)
    # create_book now requires an owning project (#377) — this test isn't exercising that rule, just
    # status/cursor filtering, so name a project to keep the ask valid at build.
    c = build_request("create_book", target="collection-x", requester="5C", created_at=NOW,
                      params={"project_id": "op-test"})
    for r in (a, b, c):
        inv.file_request(r, signer="op", committed_at="t")
    inv.update_request_status(b["uuid"], "done", created_at=NOW, signer="op", committed_at="t")

    pending = inv.list_requests(status="pending")
    assert {r["uuid"] for r in pending} == {a["uuid"], c["uuid"]}      # b is done, excluded
    assert all(r["status"] == "pending" for r in pending)

    ordered = inv.list_requests()                                     # stable order by (created_at, uuid)
    first_uuid = ordered[0]["uuid"]
    after = inv.list_requests(after=first_uuid)
    assert first_uuid not in {r["uuid"] for r in after}               # cursor excludes the anchor


def test_reask_on_a_later_day_is_a_distinct_shard(tmp_path):
    """A later-day re-ask is its own leaf under its own date shard — a legitimate re-ask, visible in
    the trail, and the scalability of date shards.

    `created_at` IS IN THE UUID SEED (2026-09-14), and this test used to assert the opposite. The
    seed's determinism now buys idempotency per FILING rather than per logical ask: a retry of the
    same filing carries the same pinned `created_at`, resolves to the same uuid, and lands on the same
    leaf instead of duplicating it. Two different days are two different asks, and the custodian
    closes the one they do not want. The seed changed and this assertion did not — the guard was
    right, the record of what it guards was stale."""
    inv, _ = _inv(tmp_path)
    day1 = build_request("whitelist_address", target="5N", requester="5C", created_at="2026-07-01")
    day2 = build_request("whitelist_address", target="5N", requester="5C", created_at="2026-08-15")
    assert day1["uuid"] != day2["uuid"], "two days are two asks"

    # …and the determinism that makes an at-least-once retry safe is still there
    retry = build_request("whitelist_address", target="5N", requester="5C", created_at="2026-07-01")
    assert retry["uuid"] == day1["uuid"], "a retry of one filing must not duplicate it"

    _, p1 = inv.file_request(day1, signer="op", committed_at="t")
    _, p2 = inv.file_request(day2, signer="op", committed_at="t")
    assert p1 != p2 and "/2026-07/01/" in p1 and "/2026-08/15/" in p2  # distinct date-shard leaves
    assert len(inv.list_requests()) == 2                              # both survive (a re-ask, not a supersede)


def test_shard_pruned_cursor_carries_date_and_advances_to_next_record(tmp_path):
    # carrying (after, after_date) prunes every earlier date shard (a pure path compare) and walks forward to
    # the next record — resume is O(records after the cursor), not O(total).
    inv, _ = _inv(tmp_path)
    d1 = build_request("whitelist_address", target="5A", requester="5C", created_at="2026-07-01")
    d2 = build_request("whitelist_address", target="5B", requester="5C", created_at="2026-07-05")
    d3 = build_request("whitelist_address", target="5D", requester="5C", created_at="2026-08-02")
    for r in (d1, d2, d3):
        inv.file_request(r, signer="op", committed_at="t")
    # after d1: its shard (2026-07/01) + everything earlier is pruned; only later records return
    assert {r["target"] for r in inv.list_requests(after=d1["uuid"], after_date="2026-07-01")} == {"5B", "5D"}
    # advance to d2: only d3 remains
    assert {r["target"] for r in inv.list_requests(after=d2["uuid"], after_date="2026-07-05")} == {"5D"}
    # exhausted: nothing after the last record
    assert inv.list_requests(after=d3["uuid"], after_date="2026-08-02") == []


def test_pruned_cursor_within_a_day_advances_by_uuid(tmp_path):
    # same-day boundary: the cursor keeps later-uuid same-day records + all later days, drops the anchor + earlier
    inv, _ = _inv(tmp_path)
    same_day = sorted((build_request("whitelist_address", target=f"5N{i}", requester="5C", created_at="2026-07-01")
                       for i in range(3)), key=lambda r: r["uuid"])
    later = build_request("grant_balance", target="5L", requester="5C", amount=1, created_at="2026-09-09")
    for r in (*same_day, later):
        inv.file_request(r, signer="op", committed_at="t")
    after = inv.list_requests(after=same_day[0]["uuid"], after_date="2026-07-01")
    uuids = {r["uuid"] for r in after}
    assert same_day[0]["uuid"] not in uuids                          # the anchor is excluded (strictly-greater)
    assert {same_day[1]["uuid"], same_day[2]["uuid"], later["uuid"]} <= uuids   # later-uuid same-day + later day


def test_decommission_choreography_kinds_round_trip(tmp_path):
    # L1: the decommission directive (down) + the completion report (up) are first-class request kinds.
    inv, _ = _inv(tmp_path)
    directive = build_request("decommission", target="5Custodian", requester="5Sudo", created_at=NOW)   # down
    report = build_request("decommissioned", target="5Custodian", requester="5Custodian", created_at=NOW)  # up
    inv.file_request(directive, signer="op", committed_at="t")
    inv.file_request(report, signer="op", committed_at="t")
    kinds = {r["kind"] for r in inv.list_requests()}
    assert {"decommission", "decommissioned"} <= kinds
    # the directive advances like any request (pending → in_progress → done) as the subordinate fulfils it
    inv.update_request_status(directive["uuid"], "done", created_at=NOW, signer="op", committed_at="t")
    done = next(r for r in inv.list_requests() if r["uuid"] == directive["uuid"])
    assert done["status"] == "done"


def test_grant_read_and_grant_write_round_trip(tmp_path):
    # The custodian-tier access-request kinds: target = the book_uuid of an EXISTING book (discovered via the
    # request book's directory/ cards). Fulfilment is grant_on_book(tier=reader|writer) + the HUMAN-run key
    # seal — outside this module; here the kinds just build + file + list like any request.
    inv, _ = _inv(tmp_path)
    read = build_request("grant_read", target="BOOK-UUID-1", requester="5Agent", created_at=NOW)
    write = build_request("grant_write", target="BOOK-UUID-1", requester="5Agent", created_at=NOW)
    assert read["uuid"] != write["uuid"]                              # distinct asks (kind is in the uuid key)
    inv.file_request(read, signer="op", committed_at="t")
    inv.file_request(write, signer="op", committed_at="t")
    got = {r["kind"]: r for r in inv.list_requests()}
    assert set(got) == {"grant_read", "grant_write"}
    for r in got.values():
        assert r["target"] == "BOOK-UUID-1" and r["requester"] == "5Agent" and r["status"] == "pending"


def test_build_request_rejects_out_of_vocabulary(tmp_path):
    with pytest.raises(ValueError):
        build_request("delete_everything", target="5X", requester="5X", created_at=NOW)   # kind not in enum
    with pytest.raises(ValueError):
        build_request("grant_balance", target="5X", requester="5X", status="approved", created_at=NOW)  # bad status


def test_missing_required_field_is_rejected_by_the_schema(tmp_path):
    inv, _ = _inv(tmp_path)
    bad = build_request("grant_balance", target="5X", requester="5X", amount=5, created_at=NOW)
    del bad["requester"]                                              # drop a required field
    with pytest.raises(YObjValidationError):
        inv.file_request(bad, signer="op", committed_at="t")


def test_requests_stay_out_of_the_infra_census_even_after_reload(tmp_path):
    inv, chain = _inv(tmp_path)
    inv.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")   # an infra record
    # create_book now requires an owning project (#377); name one — this test targets census isolation.
    req = build_request("create_book", target="new-channel", requester="5Actant", created_at=NOW,
                        params={"project_id": "op-test"})
    inv.file_request(req, signer="op", committed_at="t")
    inv.anchor(signer="op", committed_at="t")
    root = inv.root_kuri

    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    reloaded = build_stack(cfg, chain_client=chain, content_key=b"k" * 32).inventory
    reloaded.load(root)
    assert reloaded.assets_by_folder()["devices"] == ["dev-1"]        # infra survives
    assert "requests" not in reloaded.assets_by_folder()             # requests NOT in the census
    assert [r["target"] for r in reloaded.list_requests()] == ["new-channel"]   # but still discoverable


def test_different_amount_grant_requests_coexist(tmp_path):
    # Two grant_balance asks from the same requester/target but DIFFERENT amounts must NOT collide on uuid —
    # a legitimate second funding request must not silently overwrite the first (amount is in the uuid key).
    a = build_request("grant_balance", target="5X", requester="5C", amount=100, created_at=NOW)
    b = build_request("grant_balance", target="5X", requester="5C", amount=999, created_at=NOW)
    assert a["uuid"] != b["uuid"]                                     # distinct requests
    identical = build_request("grant_balance", target="5X", requester="5C", amount=100, created_at=NOW)
    assert identical["uuid"] == a["uuid"]                            # a truly identical ask still supersedes


def test_build_request_rejects_empty_target_or_requester(tmp_path):
    with pytest.raises(ValueError):
        build_request("grant_balance", target="", requester="5C", amount=1, created_at=NOW)
    with pytest.raises(ValueError):
        build_request("grant_balance", target="5X", requester="", amount=1, created_at=NOW)


def test_build_request_requires_created_at(tmp_path):
    with pytest.raises(ValueError, match="created_at is required"):
        build_request("grant_balance", target="5X", requester="5C", amount=1, created_at="")


def test_status_advance_refreshes_the_auto_label(tmp_path):
    # The version trail must not read "(pending)" after advancing to done (auto label regenerates for the
    # new status); an operator-CUSTOM label is preserved.
    inv, _ = _inv(tmp_path)
    r = build_request("whitelist_address", target="5N", requester="5C", created_at=NOW)   # auto "…(pending)"
    inv.file_request(r, signer="op", committed_at="t")
    inv.update_request_status(r["uuid"], "done", created_at=NOW, signer="op", committed_at="t")
    got = inv.list_requests()[0]
    assert got["status"] == "done" and "(done)" in got["label"] and "pending" not in got["label"]

    custom = build_request("grant_balance", target="5Y", requester="5C", amount=5, label="Q3 top-up", created_at=NOW)
    inv.file_request(custom, signer="op", committed_at="t")
    inv.update_request_status(custom["uuid"], "done", created_at=NOW, signer="op", committed_at="t")
    got_custom = next(x for x in inv.list_requests() if x["uuid"] == custom["uuid"])
    assert got_custom["label"] == "Q3 top-up"                        # operator-custom text preserved


def test_update_request_status_guards(tmp_path):
    inv, _ = _inv(tmp_path)
    r = build_request("whitelist_address", target="5N", requester="5C", created_at=NOW)
    inv.file_request(r, signer="op", committed_at="t")
    with pytest.raises(KeyError):                                     # no such request (in that shard)
        inv.update_request_status("does-not-exist", "done", created_at=NOW, signer="op", committed_at="t")
    with pytest.raises(ValueError):                                  # status out of the closed vocabulary
        inv.update_request_status(r["uuid"], "approved", created_at=NOW, signer="op", committed_at="t")


def test_list_requests_cursor_survives_status_advance(tmp_path):
    # The cursor is value-based on (created_at, uuid): after advancing an earlier request off `pending`, a
    # resuming loop that passes after=<last processed uuid> must NOT re-emit the already-processed request.
    # Same created_at ⇒ the order is by uuid, so the cursor semantics match the pre-shard behavior.
    inv, _ = _inv(tmp_path)
    reqs = sorted((build_request("whitelist_address", target=f"5N{i}", requester="5C", created_at=NOW)
                   for i in range(4)), key=lambda r: r["uuid"])
    for r in reqs:
        inv.file_request(r, signer="op", committed_at="t")
    cursor = reqs[1]["uuid"]
    inv.update_request_status(cursor, "done", created_at=NOW, signer="op", committed_at="t")  # advance off pending
    after = inv.list_requests(after=cursor, status="pending")
    uuids = {r["uuid"] for r in after}
    assert reqs[2]["uuid"] in uuids and reqs[3]["uuid"] in uuids      # only those AFTER the cursor
    assert reqs[0]["uuid"] not in uuids and reqs[1]["uuid"] not in uuids   # cursor not lost → no re-emit


def test_orchestration_request_kinds_round_trip(tmp_path):
    # deploy_service / stop_service / expose_service (the graduated run_service / publish_application,
    # naming §4) are first-class request kinds; `params` rides the yObj through the strict book-local
    # gate, distinct params = distinct requests.
    from physical.requests import REQUEST_KINDS, build_request, canonical_kind
    assert {"deploy_service", "stop_service", "expose_service"} <= set(REQUEST_KINDS)
    r = build_request("expose_service", "family-site", "5Member…", created_at="2026-07-04",
                      params={"service_kind": "gateway", "subdomain": "family", "ingress": "public"})
    assert r["params"]["subdomain"] == "family"
    other = build_request("expose_service", "family-site", "5Member…", created_at="2026-07-04",
                          params={"service_kind": "gateway", "subdomain": "clan", "ingress": "public"})
    assert r["uuid"] != other["uuid"]                      # different ask, its own request
    inv, _chain = _inv(tmp_path)                            # _inv defines the request type already
    _kuri, path = inv.file_request(r, signer="op", committed_at="t")   # strict gate admits params
    listed = inv.list_requests()
    assert any(e["kind"] == "expose_service" and e.get("params", {}).get("subdomain") == "family"
               for e in listed)
    import pytest
    with pytest.raises(ValueError):
        build_request("run_anything", "x", "y", created_at="2026-07-04")   # closed vocabulary holds
    # Phase 4 (naming §4/§12): the retired legacy names take NO new filing, but historical/relayed
    # requests still fulfil — canonical_kind maps each onto its graduated key.
    for legacy, new in (("create_app", "new_project"), ("run_service", "deploy_service"),
                        ("publish_application", "expose_service")):
        assert legacy not in REQUEST_KINDS and canonical_kind(legacy) == new
        with pytest.raises(ValueError):
            build_request(legacy, "x", "y", created_at="2026-07-04")


def test_params_survive_a_status_advance(tmp_path):
    # A status advance re-files the SAME leaf via build_request; it MUST preserve `params`, else an
    # orchestration ask (expose_service) loses {subdomain,service_kind,ingress} the moment the loop
    # moves it pending → in_progress and arrives at the fulfiller un-actionable (the same drop-at-ingress
    # failure mode, now at the advance step). Everything but status is carried through unchanged.
    inv, _ = _inv(tmp_path)
    params = {"service_kind": "media-server", "subdomain": "tv", "ingress": "public",
              "book_uuid": "9ce7b142-03b2-5329-b77e-9b31f0e0404a"}
    r = build_request("expose_service", "family-site", "5Member…", created_at=NOW, params=params)
    inv.file_request(r, signer="op", committed_at="t")
    inv.update_request_status(r["uuid"], "in_progress", created_at=NOW, signer="op", committed_at="t")
    inv.update_request_status(r["uuid"], "done", created_at=NOW, signer="op", committed_at="t")
    (advanced,) = inv.list_requests()
    assert advanced["status"] == "done"
    assert advanced["params"] == params          # preserved verbatim across BOTH advances
