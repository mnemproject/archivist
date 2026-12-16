"""channel_config — the custodian's per-mnembook operating policy: a source-of-truth record in the
principal book, PUBLISHED (content-first, public/unsealed) to the channel's functional_metadata so the
book's own operators read policy at startup WITHOUT the content key. One-way custodian→channel."""
import pytest

from _invkit import ChainedMnembook, make_book, sharded

from content.schema import YObjValidationError, validate_yobj
from content.book_local_types import book_local_resolver
from content.store import ContentStore, LocalDirBackend
from physical.channel_config import (ChannelConfigError, build_channel_config, channel_config_endpoints,
                                     publish_channel_config, read_channel_config)

NOW = "2026-07-07T12:00:00Z"
BOOK = "aaaa1111-repo-book"


# ---- the SOURCE OF TRUTH: the record in the custodian's principal book -----------------------------
def _inv(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.define_channel_config_type(signer="cust", committed_at=NOW)
    return inv


def test_principal_book_record_round_trips_and_supersedes(tmp_path):
    inv = _inv(tmp_path)
    rec = build_channel_config(BOOK, 7, protected_main=True, mergers=["5Merger"], policy="PR-only")
    _k, path = inv.file_channel_config(rec, signer="cust", committed_at=NOW)
    assert path == sharded("channel_config", rec["uuid"])
    (got,) = inv.list_channel_configs()
    assert got["target_book"] == BOOK and got["protected_main"] is True and got["mergers"] == ["5Merger"]

    # re-config the SAME book supersedes (deterministic uuid on target_book)
    rec2 = build_channel_config(BOOK, 7, protected_main=False, policy="open-main")
    assert rec2["uuid"] == rec["uuid"]
    inv.file_channel_config(rec2, signer="cust", committed_at=NOW)
    (got,) = inv.list_channel_configs()
    assert got["protected_main"] is False and got["policy"] == "open-main"


def test_connection_endpoints_round_trip_and_reroute(tmp_path):
    inv = _inv(tmp_path)
    rec = build_channel_config(BOOK, 7, index_endpoint="https://index-a.example",
                               media_endpoint="https://media-a.example")
    inv.file_channel_config(rec, signer="cust", committed_at=NOW)
    (got,) = inv.list_channel_configs()
    assert channel_config_endpoints(got) == {"index": "https://index-a.example",
                                             "media": "https://media-a.example"}
    # RE-ROUTE to a different index — a one-record supersede (no data migration; the index rebuilds from
    # chain + GCS). Same book uuid → same record, new endpoint.
    rec2 = build_channel_config(BOOK, 7, index_endpoint="https://index-b.example",
                                media_endpoint="https://media-a.example")
    assert rec2["uuid"] == rec["uuid"]
    inv.file_channel_config(rec2, signer="cust", committed_at=NOW)
    (got2,) = inv.list_channel_configs()
    assert channel_config_endpoints(got2)["index"] == "https://index-b.example"


def test_endpoints_absent_is_none():
    assert channel_config_endpoints(build_channel_config(BOOK, 7)) == {"index": None, "media": None}
    assert channel_config_endpoints({}) == {"index": None, "media": None}


def test_endpoints_publish_and_read_keylessly(tmp_path):
    # the data gate is readable from functional_metadata WITHOUT the content key (the whole point)
    inv = _inv(tmp_path)
    rec = build_channel_config(BOOK, 7, index_endpoint="https://index.example")
    inv.file_channel_config(rec, signer="cust", committed_at=NOW)
    store = ContentStore(LocalDirBackend(tmp_path / "chan-store"))
    mnembook = ChainedMnembook()
    publish_channel_config(mnembook, store, 7, rec, signer="cust")
    got = read_channel_config(mnembook, store, 7)                 # no key passed
    assert channel_config_endpoints(got)["index"] == "https://index.example"


def test_the_type_is_strict(tmp_path):
    inv = _inv(tmp_path)
    load = book_local_resolver(inv._tree, key=inv.key)
    ok = build_channel_config(BOOK, 7, index_endpoint="https://index.example")
    validate_yobj(ok, strict=True, require_schema=True, load=load)
    bad = build_channel_config(BOOK, 7); bad["unexpected_field"] = 1
    with pytest.raises(YObjValidationError):
        validate_yobj(bad, strict=True, require_schema=True, load=load)
    with pytest.raises(ValueError, match="target_book"):
        build_channel_config("", 7)


# ---- the PUBLISHED PROJECTION: functional_metadata on the channel (public, no key) -----------------
def _channel(cid=7):
    """A minimal chain surface with functional_metadata support (ChainedMnembook)."""
    return ChainedMnembook(), cid


def test_publish_is_content_first_and_operator_reads_policy_without_the_key(tmp_path):
    chain, cid = _channel()
    store = ContentStore(LocalDirBackend(tmp_path / "chanstore"))
    cfg = build_channel_config(BOOK, cid, protected_main=True, mergers=["5Merger"])

    kuri = publish_channel_config(chain, store, cid, cfg, signer="cust")
    # content-first: the config kuri IS an arikuri on the channel, and functional_metadata points at it
    assert kuri in chain.list_arikuris(cid)
    assert chain.functional_metadata[cid] == kuri
    assert chain.channel_custodian_metadata(cid) is None        # the CONTENT ROOT was NOT touched

    # an operator reads the data gate with only a chain read + a store read — NO content key
    got = read_channel_config(chain, store, cid)
    assert got["target_book"] == BOOK and got["protected_main"] is True
    # mergers/writers are REDACTED from the public projection (operator ss58 lists never go keyless)
    assert "mergers" not in got
    # it's PUBLIC/plaintext in the store (governance, not sealed content)
    raw = bytes(store.get(kuri)).decode()
    assert '"protected_main":true' in raw and BOOK in raw
    assert "5Merger" not in raw   # the ss58 list is not in the world-readable bytes


def test_public_projection_redacts_operator_lists_and_policy_but_keeps_endpoints(tmp_path):
    """SECURITY: the public functional_metadata projection must NOT expose the operator ss58 lists
    (writers/mergers) or policy — only the data-gate (endpoints) + the required structural fields. The full
    config with writers/mergers/policy stays in the book-local SEALED record."""
    chain, cid = _channel()
    store = ContentStore(LocalDirBackend(tmp_path / "s"))
    cfg = build_channel_config(BOOK, cid, writers=["5Writer1", "5Writer2"], mergers=["5Merger"],
                               policy="strict", index_endpoint="https://index.example",
                               media_endpoint="https://media.example")
    kuri = publish_channel_config(chain, store, cid, cfg, signer="cust")
    raw = bytes(store.get(kuri)).decode()
    # the ss58 values + the policy value must be absent, and none of the three appear as a JSON key
    # ("policy" as a bare word appears in the human `description` string — check the key form instead)
    for secret in ("5Writer1", "5Writer2", "5Merger", "strict", '"writers"', '"mergers"', '"policy"'):
        assert secret not in raw, f"{secret!r} leaked into the public channel_config projection"
    got = read_channel_config(chain, store, cid)  # still valid + still carries the endpoints
    assert got["index_endpoint"] == "https://index.example"
    assert got["media_endpoint"] == "https://media.example"
    assert "writers" not in got and "mergers" not in got and "policy" not in got


def test_functional_metadata_pointer_requires_an_existing_arikuri(tmp_path):
    """Content-first: you cannot point functional_metadata at a kuri that isn't already an arikuri on
    the channel (the pallet rule; the fake models it as ArikuriNotFound)."""
    chain, cid = _channel()
    store = ContentStore(LocalDirBackend(tmp_path / "s"))
    orphan = store.put(b'{"never":"add_arikuri-d"}')
    with pytest.raises(ValueError, match="ArikuriNotFound"):
        chain.set_functional_metadata(cid, orphan, signer="cust")
    assert chain.functional_metadata.get(cid) is None


def test_republish_supersedes_the_pointer(tmp_path):
    chain, cid = _channel()
    store = ContentStore(LocalDirBackend(tmp_path / "s"))
    k1 = publish_channel_config(chain, store, cid, build_channel_config(BOOK, cid, protected_main=True),
                                signer="cust")
    k2 = publish_channel_config(chain, store, cid, build_channel_config(BOOK, cid, protected_main=False),
                                signer="cust")
    assert k2 != k1 and chain.functional_metadata[cid] == k2
    assert read_channel_config(chain, store, cid)["protected_main"] is False


def test_read_is_none_when_unpublished(tmp_path):
    chain, cid = _channel()
    store = ContentStore(LocalDirBackend(tmp_path / "s"))
    assert read_channel_config(chain, store, cid) is None


def test_read_rejects_a_pointer_that_is_not_a_channel_config(tmp_path):
    """Defense-in-depth: the READ side has no book-local type context, so a stale/mis-pointed
    functional_metadata arikuri that resolves to some OTHER blob must not be handed back as trusted
    policy — it is rejected rather than returned untyped."""
    chain, cid = _channel()
    store = ContentStore(LocalDirBackend(tmp_path / "s"))
    # some non-config blob (valid JSON, wrong ytype) attested + pointed at as functional_metadata
    bogus = store.put(b'{"ytype":"/ytypes/media/","name":"not a policy"}')
    chain.add_arikuri(bogus, cid, signer="cust")
    chain.set_functional_metadata(cid, bogus, signer="cust")
    with pytest.raises(ChannelConfigError, match="ytype"):
        read_channel_config(chain, store, cid)

    # a well-typed config missing a required field is also refused
    import json
    partial = build_channel_config(BOOK, cid); del partial["status"]
    kuri = store.put(json.dumps(partial, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    chain.add_arikuri(kuri, cid, signer="cust")
    chain.set_functional_metadata(cid, kuri, signer="cust")
    with pytest.raises(ChannelConfigError, match="required field"):
        read_channel_config(chain, store, cid)
