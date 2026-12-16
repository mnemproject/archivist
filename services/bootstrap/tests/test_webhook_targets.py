"""Webhook targets in the watcher core — the transport-free half of HTTP delivery. `load_watchlist` reads
rows with EITHER a `hook` argv or a `webhook` URL (a row with neither is skipped — the projection
legitimately emits hookless agent rows); `webhook_payload` is canonical bytes (the signature's message);
`sign_payload` is plain HMAC-SHA256 hex. The POST itself (urllib, retries) lives only in
ops/watch-channels.py — these stay unit-testable with no sockets."""
import hashlib
import hmac
import json

from bootstrap.watcher import WatchTarget, load_watchlist, sign_payload, webhook_payload


def test_load_watchlist_reads_both_deliveries_and_skips_hookless_rows(tmp_path):
    p = tmp_path / "watchlist.json"
    p.write_text(json.dumps([
        {"channel_id": 2, "label": "sudo-req", "hook": ["echo", "{root}"]},
        {"channel_id": 4, "label": "autoapprover:4", "webhook": "http://127.0.0.1:8787/wake",
         "hmac_key_env": "MNEM_WEBHOOK_KEY"},
        {"channel_id": 9, "label": "hookless-agent"},          # a projected agent row with no hook yet
    ]))
    targets = load_watchlist(str(p))
    assert targets[0] == WatchTarget(2, label="sudo-req", hook=("echo", "{root}"))
    assert targets[1] == WatchTarget(4, label="autoapprover:4", webhook="http://127.0.0.1:8787/wake",
                                     hmac_key_env="MNEM_WEBHOOK_KEY")
    assert len(targets) == 2                                   # the hookless row is skipped, not an error


def test_watch_target_defaults_keep_existing_constructors_working():
    t = WatchTarget(2, label="sudo-req", hook=("echo",))       # the pre-webhook shape, unchanged
    assert t.webhook == "" and t.hmac_key_env == ""


def test_webhook_payload_is_canonical_sorted_compact_json():
    t = WatchTarget(4, label="autoapprover:4", webhook="http://127.0.0.1:8787/wake")
    payload = webhook_payload(t, "blake3://r9")
    assert payload == b'{"channel_id":4,"label":"autoapprover:4","root":"blake3://r9"}'   # sorted, compact
    assert payload == webhook_payload(t, "blake3://r9")        # byte-identical across calls (deterministic)


def test_sign_payload_matches_hmac_sha256_hex():
    payload = webhook_payload(WatchTarget(4, label="a"), "blake3://r1")
    key = b"webhook-signing-key"
    assert sign_payload(payload, key) == hmac.new(key, payload, hashlib.sha256).hexdigest()
    assert sign_payload(payload, b"another-key") != sign_payload(payload, key)   # keyed, not a plain digest
