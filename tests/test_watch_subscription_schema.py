"""The `watch_subscription` yType filed through the book — a BOOK-LOCAL yType for the chain watcher's
control plane, filed in the custodian's OWN principal book at subscriptions/<aa>/<bb>/<uuid>.yobj
(UUID-sharded — a subscription is a standing object, not an event). Re-filing the same wiring supersedes
the SAME leaf (a rewire/revocation is a version, the trail is the audit log); different destinations on
one channel coexist. The projection (`watchlist_from_subscriptions`) reads `list_subscriptions` straight
into the daemon's watchlist rows. Permanent listener infrastructure (NOT beta)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.schema import YObjValidationError  # noqa: E402
from physical.subscriptions import build_subscription, watchlist_from_subscriptions  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

NOW = "2026-07-05"          # a subscription's stable created_at (NOT its shard key — shards by uuid)


def _inv(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    inv = stack.inventory
    inv.define_subscription_type(signer="op", committed_at="t")       # define the book-local type once
    return inv, chain


def _webhook(channel_id=4, endpoint="http://127.0.0.1:8787/wake", **kw):
    return build_subscription(channel_id, hook_kind="webhook", endpoint=endpoint, created_at=NOW, **kw)


# ---- file + list: the uuid-sharded subscriptions/ leaf, out of the census, status-filterable ----------

def test_file_and_list_a_subscription_at_the_uuid_shard(tmp_path):
    inv, _ = _inv(tmp_path)
    sub = _webhook(owner="autoapprover", hmac_key_env="MNEM_WEBHOOK_KEY")
    _, path = inv.file_subscription(sub, signer="op", committed_at="t")
    u = sub["uuid"]
    assert path == f"/subscriptions/{u[:2]}/{u[2:4]}/{u}.yobj"        # sharded by the row's OWN uuid, not date
    got = inv.list_subscriptions()
    assert len(got) == 1
    s = got[0]
    assert s["channel_id"] == 4 and s["hook_kind"] == "webhook"
    assert s["endpoint"] == "http://127.0.0.1:8787/wake" and s["hmac_key_env"] == "MNEM_WEBHOOK_KEY"


def test_list_subscriptions_filters_by_status(tmp_path):
    inv, _ = _inv(tmp_path)
    active = _webhook()
    revoked = _webhook(channel_id=7, status="revoked")
    inv.file_subscription(active, signer="op", committed_at="t")
    inv.file_subscription(revoked, signer="op", committed_at="t")
    assert {s["uuid"] for s in inv.list_subscriptions(status="active")} == {active["uuid"]}
    assert {s["uuid"] for s in inv.list_subscriptions(status="revoked")} == {revoked["uuid"]}
    assert len(inv.list_subscriptions()) == 2                         # no filter → everything


def test_missing_required_field_is_rejected_by_the_schema(tmp_path):
    inv, _ = _inv(tmp_path)
    bad = _webhook()
    del bad["created_at"]                                             # drop a required field
    with pytest.raises(YObjValidationError):
        inv.file_subscription(bad, signer="op", committed_at="t")


# ---- the deterministic uuid: one leaf per wiring; another destination is another leaf -----------------

def test_same_wiring_supersedes_different_endpoint_coexists(tmp_path):
    inv, _ = _inv(tmp_path)
    first = _webhook()
    rotated = _webhook(hmac_key_env="MNEM_WEBHOOK_KEY_V2")            # same wiring, new key pointer
    assert first["uuid"] == rotated["uuid"]
    inv.file_subscription(first, signer="op", committed_at="t")
    inv.file_subscription(rotated, signer="op", committed_at="t")     # re-filing SUPERSEDES the leaf
    got = inv.list_subscriptions()
    assert len(got) == 1 and got[0]["hmac_key_env"] == "MNEM_WEBHOOK_KEY_V2"

    other = _webhook(endpoint="http://127.0.0.1:9999/wake")           # same channel, ANOTHER service
    inv.file_subscription(other, signer="op", committed_at="t")
    assert len(inv.list_subscriptions()) == 2                         # coexists — destination is identity


def test_revocation_is_a_status_flip_at_the_same_leaf(tmp_path):
    inv, _ = _inv(tmp_path)
    sub = _webhook()
    _, filed_path = inv.file_subscription(sub, signer="op", committed_at="t")
    off = dict(sub)
    off["status"] = "revoked"
    _, revoked_path = inv.file_subscription(off, signer="op", committed_at="t")
    assert revoked_path == filed_path                                 # the SAME leaf — the trail shows the flip
    got = inv.list_subscriptions()
    assert len(got) == 1 and got[0]["status"] == "revoked"
    assert watchlist_from_subscriptions(got) == []                    # ...and it projects nothing


# ---- the book → watchlist round-trip: list_subscriptions feeds the projection directly ----------------

def test_filed_subscriptions_project_into_daemon_rows(tmp_path):
    inv, _ = _inv(tmp_path)
    inv.file_subscription(_webhook(owner="autoapprover"), signer="op", committed_at="t")
    inv.file_subscription(build_subscription(2, hook_kind="command", command=["echo", "{root}"],
                                             created_at=NOW), signer="op", committed_at="t")
    rows = sorted(watchlist_from_subscriptions(inv.list_subscriptions(status="active")),
                  key=lambda r: r["channel_id"])
    assert rows == [{"channel_id": 2, "label": "command:2", "hook": ["echo", "{root}"]},
                    {"channel_id": 4, "label": "autoapprover:4", "webhook": "http://127.0.0.1:8787/wake"}]
