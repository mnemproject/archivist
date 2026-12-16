"""The `watch_subscription` yType — the chain watcher's book-driven control plane. A subscription is ONE
channel→delivery row (webhook URL or command argv, exactly one, matching hook_kind — enforced at build);
the uuid is deterministic in (hook_kind, channel, destination) so a rewire supersedes while two services on
the same channel coexist. `watchlist_from_subscriptions` is the PROJECTION: active rows only, closed vocab
re-checked at match time (the x:enum-is-unenforced wall, same as watchlist_from_agents)."""
import pytest

from physical.subscriptions import (WATCHER_KINDS, build_subscription, watcher_kind_of,
                                    watchlist_from_subscriptions)

NOW = "2026-07-05"          # a subscription's stable created_at (NOT its shard key — subscriptions/ shards by uuid)


def _webhook(channel_id=4, endpoint="http://127.0.0.1:8787/wake", **kw):
    return build_subscription(channel_id, hook_kind="webhook", endpoint=endpoint, created_at=NOW, **kw)


def _command(channel_id=4, command=("claude", "-p", "/mnem-request-loop {label}"), **kw):
    return build_subscription(channel_id, hook_kind="command", command=list(command), created_at=NOW, **kw)


# ---- build_subscription: the closed vocabularies + the exactly-one-destination rule ------------------

def test_build_enforces_hook_kind_and_status_vocab():
    with pytest.raises(ValueError):
        build_subscription(4, hook_kind="socket", endpoint="http://x", created_at=NOW)   # kind out of vocab
    with pytest.raises(ValueError):
        _webhook(status="paused")                                     # status out of vocab
    with pytest.raises(ValueError, match="created_at is required"):
        build_subscription(4, hook_kind="webhook", endpoint="http://x", created_at="")


def test_build_requires_exactly_one_destination_matching_the_kind():
    with pytest.raises(ValueError, match="requires endpoint"):
        build_subscription(4, hook_kind="webhook", created_at=NOW)    # webhook without a URL
    with pytest.raises(ValueError, match="requires command"):
        build_subscription(4, hook_kind="command", created_at=NOW)    # command without an argv
    with pytest.raises(ValueError, match="endpoint only"):            # both present, kind=webhook
        build_subscription(4, hook_kind="webhook", endpoint="http://x", command=["echo"], created_at=NOW)
    with pytest.raises(ValueError, match="command only"):              # both present, kind=command
        build_subscription(4, hook_kind="command", command=["echo"], endpoint="http://x", created_at=NOW)


def test_build_shapes_a_webhook_and_a_command_row():
    w = _webhook(owner="autoapprover", hmac_key_env="MNEM_WEBHOOK_KEY")
    assert w["ytype"] == "/ytypes/watch_subscription/" and w["channel_id"] == 4
    assert w["hook_kind"] == "webhook" and w["endpoint"] == "http://127.0.0.1:8787/wake"
    assert w["hmac_key_env"] == "MNEM_WEBHOOK_KEY" and "command" not in w
    c = _command()
    assert c["hook_kind"] == "command" and c["command"][0] == "claude" and "endpoint" not in c


# ---- the deterministic uuid: one row per wiring; different destinations coexist ----------------------

def test_same_wiring_supersedes_different_destination_coexists():
    assert _webhook()["uuid"] == _webhook(owner="renamed")["uuid"]     # identity is the wiring, not the owner
    assert _webhook()["uuid"] != _webhook(endpoint="http://127.0.0.1:9999/wake")["uuid"]   # another service
    assert _webhook()["uuid"] != _webhook(channel_id=7)["uuid"]        # another channel
    assert _command()["uuid"] == _command()["uuid"]                    # canonical argv → stable identity
    assert _command()["uuid"] != _command(command=["echo", "hi"])["uuid"]


# ---- watchlist_from_subscriptions: the projection, walls re-checked at match time --------------------

def test_projection_shapes_webhook_and_command_rows():
    rows = watchlist_from_subscriptions([
        _webhook(owner="autoapprover", hmac_key_env="MNEM_WEBHOOK_KEY"),
        _command(channel_id=2),
    ])
    assert rows[0] == {"channel_id": 4, "label": "autoapprover:4",
                       "webhook": "http://127.0.0.1:8787/wake", "hmac_key_env": "MNEM_WEBHOOK_KEY"}
    assert rows[1] == {"channel_id": 2, "label": "command:2",     # label defaults {owner or hook_kind}:{cid}
                       "hook": ["claude", "-p", "/mnem-request-loop {label}"]}


def test_projection_omits_hmac_key_env_when_unset():
    (row,) = watchlist_from_subscriptions([_webhook()])
    assert "hmac_key_env" not in row                                   # unsigned wiring stays a clean row


def test_projection_is_active_only():
    rows = watchlist_from_subscriptions([_webhook(), _webhook(channel_id=7, status="revoked")])
    assert [r["channel_id"] for r in rows] == [4]                      # the revoked row projects nothing


# ---- watcher_kind facet (docs/naming-and-taxonomy.md §3/§7 — the human follow) ---------------------

def test_watcher_kind_facet_default_and_vocab():
    default = _webhook()
    assert default["watcher_kind"] == "agent" and watcher_kind_of(default) == "agent"
    principal = _webhook(watcher_kind="principal")
    assert principal["watcher_kind"] == "principal" and watcher_kind_of(principal) == "principal"
    with pytest.raises(ValueError, match="watcher_kind"):
        _webhook(watcher_kind="robot")
    # compat: a legacy row filed before the facet reads as agent (never a human follow)
    legacy = _webhook()
    del legacy["watcher_kind"]
    assert watcher_kind_of(legacy) == "agent"
    assert set(WATCHER_KINDS) == {"agent", "principal"}


def test_projection_rechecks_the_wall_at_match_time():
    forged_kind = _webhook()
    forged_kind["hook_kind"] = "webhook "                              # x:enum is unenforced at validation...
    truncated = _webhook(channel_id=9)
    truncated.pop("endpoint")                                          # ...and a tampered row can drop its URL
    mismatched = _command(channel_id=11)
    mismatched["hook_kind"] = "webhook"                                # kind says webhook, carries an argv
    rows = watchlist_from_subscriptions([forged_kind, truncated, mismatched, _command(channel_id=2)])
    # only the coherent row survives: an unknown kind or a kind/destination mismatch projects NOTHING —
    # a mistyped record degrades to silence, it can't smuggle a hook in.
    assert [(r["channel_id"], "hook" in r) for r in rows] == [(2, True)]
