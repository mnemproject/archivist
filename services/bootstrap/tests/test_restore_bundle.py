"""The restore bundle manifest — the self-describing index decommission leaves + restore reads. Records
pointers + fixity anchors, never secrets; restore re-verifies content against the recorded root_kuris."""
import pytest

from bootstrap.restore_bundle import (build_restore_manifest, read_restore_manifest,
                                       verify_bundle_content, write_restore_manifest)

CHANNELS = [{"book_uuid": "book-1", "channel": 1, "root_kuri": "blake3://aaa", "disk_path": "/mnt/d/1"},
            {"book_uuid": "book-2", "channel": 2, "root_kuri": "blake3://bbb", "disk_path": "/mnt/d/2"}]
KEYS = [{"kind": "encryption_key", "fingerprint": "sha256:ff", "location": "vault-A"}]


def _manifest():
    return build_restore_manifest(name="acme-archive", genesis_hash="0xGEN", chain_code="MetariumProject/Metarium@abc123",
                                  spec_version=102, archive_db="/mnt/d/chain-db.tar", channels=CHANNELS,
                                  key_custody=KEYS, nodes=[{"name": "validator-1", "role": "validator"}],
                                  created_at="2026-07-01T00:00:00Z")


def test_manifest_carries_genesis_code_channels_and_custody_pointers():
    m = _manifest()
    assert m["genesis_hash"] == "0xGEN"                              # restore reproduces this verbatim
    assert m["chain"]["code"].endswith("@abc123") and m["chain"]["spec_version"] == 102
    assert m["chain"]["archive_db"] == "/mnt/d/chain-db.tar"
    assert {c["book_uuid"] for c in m["channels"]} == {"book-1", "book-2"}
    assert m["key_custody"][0]["location"] == "vault-A"             # a custody POINTER


def test_manifest_round_trips_through_disk(tmp_path):
    p = str(tmp_path / "bundle" / "restore.json")
    write_restore_manifest(p, _manifest())
    assert read_restore_manifest(p)["genesis_hash"] == "0xGEN"


def test_a_secret_looking_custody_field_is_rejected():
    for bad in ({"kind": "seed", "seed": "abandon abandon..."},        # a mnemonic
                {"kind": "encryption_key", "key_hex": "00" * 32},      # raw key bytes
                {"kind": "node_key", "private": "..."}):
        with pytest.raises(ValueError, match="secret"):
            build_restore_manifest(name="x", genesis_hash="0x", chain_code="r@c", spec_version=1,
                                   archive_db="db", channels=[], key_custody=[bad], nodes=[],
                                   created_at="t")


def test_verify_bundle_content_flags_only_the_mismatched_channels():
    m = _manifest()
    faithful = verify_bundle_content(m, resolve_root=lambda ch: {1: "blake3://aaa", 2: "blake3://bbb"}[ch])
    assert faithful == []                                           # both roots match → restore is faithful
    tampered = verify_bundle_content(m, resolve_root=lambda ch: {1: "blake3://aaa", 2: "blake3://WRONG"}[ch])
    assert [c["channel"] for c in tampered] == [2]                  # channel 2's content doesn't match the chain
