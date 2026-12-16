"""Service secrets — sealed under a per-service WRAP key (never the book key), service-context-bound,
rotated by re-store, unsealed only at cold start."""
import pytest

from content import secrets
from content.crypto import DecryptionError, generate_key
from content.store import ContentStore, LocalDirBackend

CONF = {"cloudflare_token": "cf-abc", "state_book_key": "aa" * 32, "oauth_client_secret": "s3cr3t"}


def test_seal_unseal_round_trip_is_service_bound():
    w = generate_key()
    blob = secrets.seal_secrets(CONF, w, service="kodi-ingest-drain")
    assert secrets.unseal_secrets(blob, w, service="kodi-ingest-drain") == CONF
    with pytest.raises(DecryptionError):
        secrets.unseal_secrets(blob, generate_key(), service="kodi-ingest-drain")   # wrong wrap key
    with pytest.raises(DecryptionError):
        secrets.unseal_secrets(blob, w, service="other-service")   # lifted onto another service
    assert b"cf-abc" not in blob and b"s3cr3t" not in blob         # sealed means sealed


def test_store_load_and_cold_start(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    w = generate_key()
    kuri = secrets.store_secrets(store, CONF, w, service="site-engine")
    assert kuri.startswith("blake3://")
    assert secrets.load_secrets(store, kuri, w, service="site-engine") == CONF
    # THE runtime entrypoint: the injected callable stands in for Secret Manager under the SA's IAM
    fetched = []
    conf = secrets.cold_start(lambda: (fetched.append(1), w)[1], store, kuri, service="site-engine")
    assert conf == CONF and fetched == [1]


def test_rotation_is_a_new_kuri(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    w = generate_key()
    k1 = secrets.store_secrets(store, CONF, w, service="s")
    k2 = secrets.store_secrets(store, {**CONF, "cloudflare_token": "cf-NEW"}, w, service="s")
    assert k1 != k2                                              # rotation = a new version, new ref
    assert secrets.load_secrets(store, k2, w, service="s")["cloudflare_token"] == "cf-NEW"
    assert secrets.load_secrets(store, k1, w, service="s")["cloudflare_token"] == "cf-abc"
