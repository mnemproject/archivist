"""Classification/coordinate-derivation logic behind `ops/vault.py backfill`.

The backfill sweeps legacy scattered keys into the structured vault. Its one real risk is
MISclassification — a secret silently skipped, or a non-key (a log that merely says "content")
copied in as if it were a key. These tests pin the pure decision functions so that risk can't
regress; the actual copy (`deposit_file`) is exercised by services/content/tests/test_vault.py.

Deployment names here are generic placeholders (`example-archives`, …) — the tool discovers real
deployments from `~/.mnem-archivist/*/` at runtime and carries no machine-specific state.
"""
import importlib.util
import os

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("ops_vault", os.path.join(_REPO, "ops", "vault.py"))
v = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(v)

DEPLOYMENTS = sorted(
    {"mnem-archives", "example-archives", "example-archives-testnet", "example-chain", "workspace-a"},
    key=len, reverse=True)


def test_skip_reason_excludes_non_keys():
    assert v._skip_reason("content-node.log").startswith("non-key")      # token 'content' but a log
    assert v._skip_reason("fix_edges.py").startswith("non-key")
    assert v._skip_reason("index.sqlite-wal").startswith("non-key")
    assert v._skip_reason(".last-infra-cycle").startswith("hidden")
    assert "operational" in v._skip_reason("deployment.json")
    assert "operational" in v._skip_reason("triage-admin-cursor.json")   # -cursor suffix
    assert "operational" in v._skip_reason("keyring-format.json")
    assert v._skip_reason("chain-keys-secret.json") is None              # a real secret is NOT skipped
    assert v._skip_reason("cloudflare-token.txt") is None                # .txt secret survives


def test_looks_secret_true_for_keys_false_for_records():
    for name in ("chain-keys-secret.json", "custodian-key-secret.json", "content-keyring.json",
                 "cloud-capability.key", "content.key", "intake-custodian-token.txt"):
        assert v._looks_secret(name), name
    for name in ("example-principal.json", "app-fork-widget.json", "registry.json"):
        assert not v._looks_secret(name), name


def test_who_classification():
    assert v._who_for("example-chain-keys-secret") == "sudo"
    assert v._who_for("example-archives-custodian-key-secret") == "custodian"
    assert v._who_for("triage-administrator-key-secret") == "agent/triage-admin"
    assert v._who_for("triage-agent-key-secret") == "agent/triage-agent"
    assert v._who_for("example-archives-keyring") == "operator"


def test_parse_coords_recovers_conventional_name():
    p = os.path.expanduser("~/.mnem-archivist/workspace-a/"
                           "mnem-archives-ch17-example-client-codebook-content-key.json")
    c = v._parse_coords(p, DEPLOYMENTS)
    assert c["deployment"] == "mnem-archives"      # parsed from the filename, not the 'workspace-a' dir
    assert c["channel"] == 17
    assert c["purpose"] == "example-client-codebook-content-key"
    assert c["who"] == "operator"
    assert c["ext"] == "json"


def test_parse_coords_derives_generic_from_dir():
    p = os.path.expanduser("~/.mnem-archivist/example-archives-testnet/chain-keys-secret.json")
    c = v._parse_coords(p, DEPLOYMENTS)
    assert c["deployment"] == "example-archives-testnet"
    assert c["purpose"] == "chain-keys-secret"
    assert c["who"] == "sudo"
    assert c["channel"] is None


def test_parse_coords_desktop_map_overrides_deployment():
    p = os.path.expanduser("~/Desktop/example-archives-backup/custodian-key-secret.json")
    c = v._parse_coords(p, DEPLOYMENTS, {"example-archives-backup": "example-archives"})
    assert c["deployment"] == "example-archives"   # explicit --map wins
    assert c["who"] == "custodian"
    assert c["desktop"] is True


def test_parse_coords_desktop_fallback_strips_backup_suffix():
    # unmapped ~/Desktop dir: fall back to stripping the -backup / -key-backups-<date> suffix
    p = os.path.expanduser("~/Desktop/example-archives-backup/keyring-secret.json")
    c = v._parse_coords(p, DEPLOYMENTS)            # no map passed
    assert c["deployment"] == "example-archives"
    assert c["desktop"] is True


def test_content_dot_key_gets_locatable_purpose():
    p = os.path.expanduser("~/.mnem-archivist/example-chain/content.key")
    c = v._parse_coords(p, DEPLOYMENTS)
    assert c["deployment"] == "example-chain"
    assert c["purpose"] == "content-key"           # remapped from bare 'content'
    assert c["ext"] == "key"
