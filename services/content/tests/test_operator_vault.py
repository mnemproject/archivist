"""operator_vault — the operator's identity tree: narrowing, the backup gate, freshness, the render.

Everything here is OFFLINE against a tmp_path root: the module's only live reads are the injected
`read_current_root` / `fetch_whoami` seams, which is the point — the freshness core is testable without a
chain or an index. The founding requirement (MULTI-IDENTITY per deployment) gets its own tests: narrowing
must ASK rather than guess, and no accessor may reach a sibling identity's material.
"""
from __future__ import annotations

import json
import os
import stat

import pytest

from content import operator_vault as ov

NOW = "2026-08-06T12:00:00Z"

WHOAMI = {
    "ytype": "/ytypes/whoami/",
    "name": "whoami",
    "operator_address": "5Grwva1111111111111111111111111111111111111111",
    "enc_public_hex": "ab" * 32,
    "principal_book": {"uuid": "book-principal-1", "channel": 11},
    "custodian": {"address": "5Cust0dian", "principal_book": "cust-book",
                  "request_book": "req-book", "request_channel": 4,
                  "index_url": "https://index.example"},
    "deployment": {"name": "mnem-archives", "genesis": "0xgen", "rpc": "wss://rpc.example",
                   "media": "https://media.example", "content_index": "https://index.example",
                   "relay_url": "https://relay.example"},
    "projects": [{"project_id": "proj-a", "roles": ["actant"]}],
    "updated_at": NOW,
}


# ---- fixtures ------------------------------------------------------------------------------------

@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "vault"
    monkeypatch.setenv(ov.VAULT_ENV, str(r))
    return str(ov.init_vault())


def _seed_identity(root, dep="mnem-archives", label="operator", ss58="5Grwva1111111111111111111111111111111111111111"):
    return ov.init_identity(root, dep, label=label, ss58=ss58, enc_public_hex="ab" * 32, now=NOW)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# ---- root + skeleton -----------------------------------------------------------------------------

def test_root_defaults_to_dot_mnem_vault(monkeypatch):
    monkeypatch.delenv(ov.VAULT_ENV, raising=False)
    assert ov.vault_root() == os.path.abspath(os.path.expanduser("~/.mnem-vault"))


def test_root_does_not_read_the_key_vault_env(monkeypatch):
    """`$MNEM_VAULT` is the KEY vault (content.vault, ~/mnem). Sharing it would build the operator vault
    INSIDE the key vault for anyone who moved that to an external HDD."""
    monkeypatch.delenv(ov.VAULT_ENV, raising=False)
    monkeypatch.setenv("MNEM_VAULT", "/Volumes/HDD/mnem")
    assert ov.vault_root() == os.path.abspath(os.path.expanduser("~/.mnem-vault"))


def test_init_creates_skeleton_owner_only(root):
    assert os.path.isdir(os.path.join(root, "deployments"))
    assert _mode(root) == 0o700
    assert _mode(os.path.join(root, "deployments")) == 0o700


def test_init_refuses_a_cloud_synced_root(tmp_path):
    synced = tmp_path / "Library" / "Mobile Documents" / "vault"
    with pytest.raises(ov.SyncedLocationRefused):
        ov.init_vault(str(synced))
    assert ov.init_vault(str(synced), allow_synced=True)   # deliberate override still possible


@pytest.mark.parametrize("frag", ["Desktop/mnem", "Documents/mnem", "Dropbox/mnem", "Library/Mobile Documents/x"])
def test_synced_locations_detected(tmp_path, frag):
    assert ov.is_synced_location(str(tmp_path / frag))


def test_default_root_is_not_synced(monkeypatch):
    monkeypatch.delenv(ov.VAULT_ENV, raising=False)
    assert not ov.is_synced_location(ov.vault_root())


# ---- identity dir naming -------------------------------------------------------------------------

def test_identity_dirname_is_label_and_addr8_lowercased():
    assert ov.identity_dirname("Operator Main", "5GrwvaEF...") == "operator-main--5grwvaef"


def test_identity_dirname_requires_both_halves():
    with pytest.raises(ValueError):
        ov.identity_dirname("", "5Grwvaef")
    with pytest.raises(ValueError):
        ov.identity_dirname("label", "5Gr")


def test_two_identities_same_label_get_distinct_dirs(root):
    a = ov.init_identity(root, "d", label="ops", ss58="5AAAAAAAaaa")
    b = ov.init_identity(root, "d", label="ops", ss58="5BBBBBBBbbb")
    assert a != b and set(ov.list_identities(root, "d")) == {a, b}


# ---- modes ---------------------------------------------------------------------------------------

def test_keys_dir_is_0700_and_key_files_are_0600(root):
    ident = _seed_identity(root)
    ov.write_join_keys(root, "mnem-archives", ident, {
        "name": "operator", "sr25519_address": "5Grwva1", "sr25519_mnemonic": "word " * 12,
        "enc_public_hex": "ab" * 32, "enc_private_hex": "cd" * 32, "profile": {}})
    ov.write_relay_token(root, "mnem-archives", ident, "tok-123")
    ov.write_keyring(root, "mnem-archives", ident, {"default": None, "keys": {"b1": "ff" * 32}, "single": False})
    kd = ov.keys_dir(root, "mnem-archives", ident)
    assert _mode(kd) == 0o700
    for name in (ov.JOIN_KEYS_NAME, ov.RELAY_TOKEN_NAME, ov.KEYRING_NAME):
        assert _mode(os.path.join(kd, name)) == 0o600, name


# ---- typed round-trips (schemas relocated verbatim) ------------------------------------------------

def test_join_keys_roundtrip_preserves_the_existing_schema(root):
    ident = _seed_identity(root)
    secrets = {"name": "operator", "sr25519_address": "5Grwva1", "sr25519_mnemonic": "alpha bravo charlie",
               "enc_public_hex": "ab" * 32, "enc_private_hex": "cd" * 32, "profile": {"role": "operator"}}
    ov.write_join_keys(root, "mnem-archives", ident, secrets)
    assert ov.read_join_keys(root, "mnem-archives", ident) == secrets


def test_join_keys_refuses_a_partial_record(root):
    ident = _seed_identity(root)
    with pytest.raises(ValueError):
        ov.write_join_keys(root, "mnem-archives", ident, {"sr25519_address": "5Grwva1"})


def test_relay_token_roundtrip(root):
    ident = _seed_identity(root)
    ov.write_relay_token(root, "mnem-archives", ident, "  tok-abc\n")
    assert ov.read_relay_token(root, "mnem-archives", ident) == "tok-abc"
    assert ov.read_relay_token(root, "mnem-archives", "nope--00000000") is None


def test_keyring_roundtrip_canonical_and_flat(root):
    ident = _seed_identity(root)
    canon = {"default": None, "keys": {"b1": "11" * 32, "b2": "22" * 32}, "single": False}
    ov.write_keyring(root, "mnem-archives", ident, canon)
    assert ov.read_keyring(root, "mnem-archives", ident) == canon
    ov.write_keyring(root, "mnem-archives", ident, {"b3": "33" * 32})     # collect-keys flat form
    assert ov.read_keyring(root, "mnem-archives", ident) == {
        "default": None, "keys": {"b3": "33" * 32}, "single": False}


def test_keyring_file_loads_with_the_real_keyring_loader(root):
    """The relocated file is still a `content.keyring` keyring — V2's rewiring must be mechanical."""
    from content.keyring import KeyRing
    ident = _seed_identity(root)
    ov.write_keyring(root, "mnem-archives", ident, {"default": None, "keys": {"b1": "ab" * 32}, "single": False})
    kr = KeyRing.load(ov.keyring_path(root, "mnem-archives", ident))
    assert kr.key_for("b1") == bytes.fromhex("ab" * 32)


def test_book_records_are_coords_only(root):
    ident = _seed_identity(root)
    ov.write_book(root, "mnem-archives", ident, "book-1",
                  {"channel_id": 9, "purpose": "code", "role": "actant", "key_hex": "ff" * 32})
    rec = ov.read_book(root, "mnem-archives", ident, "book-1")
    assert rec == {"book_uuid": "book-1", "channel_id": 9, "purpose": "code", "role": "actant"}
    assert "key_hex" not in rec


def test_project_coords_roundtrip_uses_kilai_field_names(root):
    ident = _seed_identity(root)
    ov.write_coords(root, "mnem-archives", ident, "proj-a",
                    {"book_uuid": "book-1", "channel_id": 9, "chain_id": "0xgen", "roles": ["actant"]})
    assert ov.read_coords(root, "mnem-archives", ident, "proj-a") == {
        "project_id": "proj-a", "book_uuid": "book-1", "channel_id": 9, "chain_id": "0xgen",
        "roles": ["actant"]}


@pytest.mark.parametrize("name", ov.STATE_ARTIFACTS)
def test_state_artifacts_roundtrip(root, name):
    ident = _seed_identity(root)
    payload = {"artifact": name, "n": 1}
    ov.write_state(root, "mnem-archives", ident, name, payload)
    assert ov.read_state(root, "mnem-archives", ident, name) == payload


def test_intake_receipt_and_join_response_shapes_are_stored_verbatim(root):
    """Everything EXCEPT the relay_token, which is a live bearer capability and gets relocated."""
    ident = _seed_identity(root)
    receipt = {"intake_url": "https://join.example", "deployment": "mnem-archives", "genesis": "0xgen",
               "uuid": "req-1", "poll_token": "tok"}
    resp = {"status": "accepted", "deployment": "mnem-archives", "principal_channel": 11,
            "keyring": [{"channel": 11, "bookUUID": "book-principal-1"}], "media": "https://media.example",
            "content_index": "https://index.example", "rpc": "wss://rpc.example",
            "relay_url": "https://relay.example", "relay_token": "SECRET-tok", "genesis": "0xgen"}
    ov.write_state(root, "mnem-archives", ident, "intake-receipt.json", receipt)
    ov.write_state(root, "mnem-archives", ident, "join-response.json", resp)
    assert ov.read_state(root, "mnem-archives", ident, "intake-receipt.json") == receipt
    stored = ov.read_state(root, "mnem-archives", ident, "join-response.json")
    assert stored == {**resp, "relay_token": ov.SECRET_PLACEHOLDER}
    assert ov.read_relay_token(root, "mnem-archives", ident) == "SECRET-tok"


def test_deployment_json_roundtrip(root):
    ov.init_deployment(root, "mnem-archives", {"name": "mnem-archives", "index": "https://index.example",
                                               "custodian": {"address": "5Cust0dian"}})
    assert ov.read_deployment(root, "mnem-archives")["index"] == "https://index.example"


# ---- enumeration ---------------------------------------------------------------------------------

def test_enumeration_walks_the_tree(root):
    a = ov.init_identity(root, "dep-a", label="one", ss58="5AAAAAAAaaa")
    ov.init_identity(root, "dep-b", label="two", ss58="5BBBBBBBbbb")
    ov.write_book(root, "dep-a", a, "b1", {"channel_id": 1})
    ov.write_book(root, "dep-a", a, "b2", {"channel_id": 2})
    ov.write_coords(root, "dep-a", a, "p1", {"roles": []})
    assert ov.list_deployments(root) == ["dep-a", "dep-b"]
    assert ov.list_identities(root, "dep-a") == [a]
    assert ov.list_books(root, "dep-a", a) == ["b1", "b2"]
    assert ov.list_projects(root, "dep-a", a) == ["p1"]


# ---- narrowing ------------------------------------------------------------------------------------

def test_choose_defaults_silently_at_exactly_one(root):
    ident = _seed_identity(root)
    ctx = ov.choose(root)
    assert (ctx.deployment, ctx.identity) == ("mnem-archives", ident)
    assert ctx.label == "operator"


def test_choose_raises_ambiguous_for_multiple_identities_with_the_options(root):
    """THE FOUNDING REQUIREMENT: >1 identity on one deployment must ASK, never guess."""
    a = ov.init_identity(root, "mnem-archives", label="operator", ss58="5AAAAAAAaaa")
    b = ov.init_identity(root, "mnem-archives", label="agent", ss58="5BBBBBBBbbb")
    with pytest.raises(ov.AmbiguousChoice) as e:
        ov.choose(root)
    assert e.value.level == "identity"
    assert sorted(e.value.options) == sorted([a, b])
    assert ov.choose(root, identity=b).identity == b       # answering the question binds it


def test_choose_raises_ambiguous_for_multiple_deployments(root):
    ov.init_identity(root, "dep-a", label="one", ss58="5AAAAAAAaaa")
    ov.init_identity(root, "dep-b", label="two", ss58="5BBBBBBBbbb")
    with pytest.raises(ov.AmbiguousChoice) as e:
        ov.choose(root)
    assert e.value.level == "deployment"
    assert e.value.options == ["dep-a", "dep-b"]


def test_choose_raises_when_there_is_nothing(root):
    with pytest.raises(ov.NothingToChooseFrom):
        ov.choose(root)
    ov.init_deployment(root, "empty")
    with pytest.raises(ov.NothingToChooseFrom):
        ov.choose(root)


def test_choose_rejects_unknown_names(root):
    _seed_identity(root)
    with pytest.raises(ov.UnknownChoice):
        ov.choose(root, deployment="nope")
    with pytest.raises(ov.UnknownChoice):
        ov.choose(root, identity="nobody")


def test_identity_can_be_named_by_label_address_or_prefix(root):
    ident = _seed_identity(root, label="operator", ss58="5Grwva1111111111111111111111111111111111111111")
    for spec in (ident, "operator", "5Grwva1111111111111111111111111111111111111111", "5grwva11"):
        assert ov.choose(root, identity=spec).identity == ident


def test_same_label_twice_is_ambiguous_by_label(root):
    ov.init_identity(root, "d", label="ops", ss58="5AAAAAAAaaa")
    ov.init_identity(root, "d", label="ops", ss58="5BBBBBBBbbb")
    with pytest.raises(ov.AmbiguousChoice):
        ov.choose(root, identity="ops")


# ---- multi-identity isolation ---------------------------------------------------------------------

def test_no_accessor_reaches_a_sibling_identitys_material(root):
    """Two seats on ONE archive, each with its own keys/whoami/books. Every accessor is identity-scoped
    by path, so a context bound to one CANNOT surface the other's material."""
    dep = "mnem-archives"
    a = ov.init_identity(root, dep, label="operator", ss58="5AAAAAAAaaa", enc_public_hex="aa" * 32)
    b = ov.init_identity(root, dep, label="agent", ss58="5BBBBBBBbbb", enc_public_hex="bb" * 32)
    for name, tag in ((a, "a"), (b, "b")):
        ov.write_join_keys(root, dep, name, {"name": tag, "sr25519_address": f"5{tag}",
                                             "sr25519_mnemonic": f"seed-{tag}", "enc_public_hex": tag * 64,
                                             "enc_private_hex": tag * 64, "profile": {}})
        ov.write_relay_token(root, dep, name, f"tok-{tag}")
        ov.write_keyring(root, dep, name, {"default": None, "keys": {f"book-{tag}": "11" * 32}, "single": False})
        ov.write_whoami(root, dep, name, {"operator_address": f"5{tag}"}, principal_root=f"root-{tag}", now=NOW)
        ov.write_book(root, dep, name, f"book-{tag}", {"channel_id": 1})

    ca, cb = ov.choose(root, dep, a), ov.choose(root, dep, b)
    assert ca.join_keys()["sr25519_mnemonic"] == "seed-a"
    assert cb.join_keys()["sr25519_mnemonic"] == "seed-b"
    assert ca.relay_token() == "tok-a" and cb.relay_token() == "tok-b"
    assert ca.keyring()["keys"] == {"book-a": "11" * 32}
    assert cb.keyring()["keys"] == {"book-b": "11" * 32}
    assert ca.books() == ["book-a"] and cb.books() == ["book-b"]
    assert cb.book("book-a") is None                       # not reachable from the sibling context
    assert ca.whoami()[1]["principal_root"] == "root-a"
    assert cb.whoami()[1]["principal_root"] == "root-b"
    assert ca.keyring_path != cb.keyring_path


def test_deployment_json_holds_nothing_identity_scoped(root):
    """A deployment-level `operator_address`/`principal_book` IS the one-identity-per-deployment
    regression. `refresh` projects them into identity.json instead."""
    dep = "mnem-archives"
    ident = _seed_identity(root)
    ctx = ov.choose(root, dep, ident)
    ov.refresh(ctx, lambda b, c: (WHOAMI, "root-1"), now=NOW)
    dj = ov.read_deployment(root, dep)
    assert "operator_address" not in dj and "principal_book" not in dj
    assert ov.read_identity(root, dep, ident)["principal_book"] == {"uuid": "book-principal-1", "channel": 11}


# ---- the backup gate ------------------------------------------------------------------------------

def test_fresh_identity_is_not_backed_up_and_is_refused(root):
    ident = _seed_identity(root)
    ctx = ov.choose(root)
    assert ov.read_identity(root, "mnem-archives", ident)["backed_up"] == []
    with pytest.raises(ov.NotBackedUp) as e:
        ov.require_backed_up(ctx)
    assert ident in str(e.value)


def test_recording_a_backup_opens_the_gate(root):
    ident = _seed_identity(root)
    ack = ov.record_backup(root, "mnem-archives", ident, where="offline USB in the safe", now=NOW)
    assert ack == {"kinds": list(ov.REQUIRED_BACKUP_KINDS),
                   "fingerprint": {"sr25519_address": "5Grwva1111111111111111111111111111111111111111",
                                   "enc_public_hex": "ab" * 32},
                   "where": "offline USB in the safe", "backed_up_at": NOW}
    ctx = ov.choose(root)
    assert ov.require_backed_up(ctx) == ack


def test_backup_ack_needs_a_location(root):
    ident = _seed_identity(root)
    with pytest.raises(ValueError):
        ov.record_backup(root, "mnem-archives", ident, where="   ")


def test_partial_kind_coverage_does_not_open_the_gate(root):
    ident = _seed_identity(root)
    ov.record_backup(root, "mnem-archives", ident, kinds=["sr25519_seed"], where="USB", now=NOW)
    with pytest.raises(ov.NotBackedUp):
        ov.require_backed_up(ov.choose(root))
    ov.record_backup(root, "mnem-archives", ident, where="USB", now=NOW)
    assert ov.require_backed_up(ov.choose(root))


def test_legacy_join_request_ack_is_accepted(root):
    """ops/join-request.py writes `{name, kinds, fingerprint, backed_up_at: '<where>'}` — the location note
    lands in `backed_up_at`. V2 must not have to rewrite history to migrate an existing operator."""
    ident = _seed_identity(root)
    rec = ov.read_identity(root, "mnem-archives", ident)
    rec["backed_up"] = [{"name": "operator", "kinds": ["sr25519_seed", "x25519_enc_key"],
                         "fingerprint": {"sr25519_address": "5Grwva1", "enc_public_hex": "ab" * 32},
                         "backed_up_at": "offline USB in the safe"}]
    ov.write_identity(root, "mnem-archives", ident, rec)
    assert ov.is_backed_up(rec)
    assert ov.require_backed_up(ov.choose(root))


def test_backup_acks_are_append_only(root):
    ident = _seed_identity(root)
    ov.record_backup(root, "mnem-archives", ident, where="USB", now=NOW)
    ov.record_backup(root, "mnem-archives", ident, where="paper in the safe", now=NOW)
    assert [a["where"] for a in ov.read_identity(root, "mnem-archives", ident)["backed_up"]] == \
        ["USB", "paper in the safe"]


# ---- freshness ------------------------------------------------------------------------------------

def _fake_root_reader(mapping):
    """The injected live-root seam: `(book_uuid, channel) -> kuri | None`."""
    def read(book_uuid, channel):
        return mapping.get(book_uuid)
    return read


def test_whoami_read_always_carries_its_stamp(root):
    ident = _seed_identity(root)
    ctx = ov.choose(root)
    assert ctx.whoami() == (None, None)
    ov.write_whoami(root, "mnem-archives", ident, WHOAMI, principal_root="root-1", now=NOW)
    who, stamp = ov.choose(root).whoami()
    assert who == WHOAMI
    assert stamp == {"principal_root": "root-1", "fetched_at": NOW}


def test_is_fresh_true_when_the_stamp_matches_the_live_root(root):
    ident = _seed_identity(root)
    ov.write_whoami(root, "mnem-archives", ident, WHOAMI, principal_root="root-1", now=NOW)
    ctx = ov.choose(root)
    fresh, stored, current = ov.is_fresh(ctx, _fake_root_reader({"book-principal-1": "root-1"}))
    assert (fresh, stored, current) == (True, "root-1", "root-1")


def test_is_fresh_false_when_the_channel_root_moved(root):
    ident = _seed_identity(root)
    ov.write_whoami(root, "mnem-archives", ident, WHOAMI, principal_root="root-1", now=NOW)
    ctx = ov.choose(root)
    fresh, stored, current = ov.is_fresh(ctx, _fake_root_reader({"book-principal-1": "root-2"}))
    assert (fresh, stored, current) == (False, "root-1", "root-2")


def test_is_fresh_false_when_unknowable(root):
    """No stamp, or no readable live root ⇒ stale. An unanswerable freshness question is never 'fine'."""
    ident = _seed_identity(root)
    ctx = ov.choose(root)
    assert ov.is_fresh(ctx, _fake_root_reader({}))[0] is False
    ov.write_whoami(root, "mnem-archives", ident, WHOAMI, principal_root="root-1", now=NOW)
    assert ov.is_fresh(ov.choose(root), _fake_root_reader({}))[0] is False


def test_refresh_rewrites_whoami_regenerates_deployment_and_restamps(root):
    ident = _seed_identity(root)
    ov.write_deployment(root, "mnem-archives", {"name": "mnem-archives", "index": "https://stale.example",
                                                "registered_at": "2026-01-01T00:00:00Z"})
    ov.write_whoami(root, "mnem-archives", ident, {"stale": True}, principal_root="root-0", now="2026-01-01T00:00:00Z")
    ctx = ov.choose(root)
    assert ov.is_fresh(ctx, _fake_root_reader({"book-principal-1": "root-9"}))[0] is False

    calls = []

    def fetch(book_uuid, channel):
        calls.append((book_uuid, channel))
        return WHOAMI, "root-9"

    summary = ov.refresh(ctx, fetch, now=NOW)

    # first refresh: the principal book isn't known yet, so the fetcher is asked with no coords
    assert calls == [(None, None)]
    who, stamp = ov.read_whoami(root, "mnem-archives", ident)
    assert who == WHOAMI
    assert stamp == {"principal_root": "root-9", "fetched_at": NOW}
    assert ov.is_fresh(ov.choose(root), _fake_root_reader({"book-principal-1": "root-9"}))[0] is True

    dj = ov.read_deployment(root, "mnem-archives")
    assert dj["index"] == "https://index.example"          # regenerated FROM the whoami, stale value gone
    assert dj["media"] == "https://media.example"
    assert dj["rpc"] == "wss://rpc.example"
    assert dj["genesis"] == "0xgen"
    assert dj["relay_url"] == "https://relay.example"
    assert dj["custodian"]["request_book"] == "req-book"
    assert dj["derived_from"] == "whoami@root-9" and dj["derived_at"] == NOW
    assert dj["registered_at"] == "2026-01-01T00:00:00Z"   # provenance preserved, not derived
    assert summary["principal_root"] == "root-9"

    # ...and once refresh has projected the principal book, the NEXT read knows which coords to ask at
    ov.refresh(ov.choose(root), fetch, now=NOW)
    assert calls[-1] == ("book-principal-1", 11)


def test_refresh_syncs_books_and_project_coords(root):
    ident = _seed_identity(root)
    who = json.loads(json.dumps(WHOAMI))
    who["projects"] = [{"project_id": "proj-a", "roles": ["actant"],
                        "book_uuid": "book-a", "channel_id": 9},
                       {"project_id": "proj-b", "roles": ["listener"]}]
    ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)

    assert ov.list_projects(root, "mnem-archives", ident) == ["proj-a", "proj-b"]
    assert sorted(ov.list_books(root, "mnem-archives", ident)) == ["book-a", "book-principal-1"]
    assert ov.read_book(root, "mnem-archives", ident, "book-principal-1")["purpose"] == "principal"
    assert ov.read_coords(root, "mnem-archives", ident, "proj-a")["book_uuid"] == "book-a"
    assert ov.read_coords(root, "mnem-archives", ident, "proj-b").get("book_uuid") is None
    assert ov.read_coords(root, "mnem-archives", ident, "proj-b")["roles"] == ["listener"]


def test_refresh_fills_the_stamp_from_the_root_reader_when_the_fetcher_has_none(root):
    ident = _seed_identity(root)
    ov.refresh(ov.choose(root), lambda b, c: (WHOAMI, None),
               _fake_root_reader({"book-principal-1": "root-7", None: "root-7"}), now=NOW)
    assert ov.read_sync(root, "mnem-archives", ident)["principal_root"] == "root-7"


def test_refresh_refuses_an_empty_read(root):
    _seed_identity(root)
    with pytest.raises(ov.VaultError):
        ov.refresh(ov.choose(root), lambda b, c: (None, "root-9"), now=NOW)


def test_refresh_isolates_identities(root):
    dep = "mnem-archives"
    a = ov.init_identity(root, dep, label="operator", ss58="5AAAAAAAaaa")
    b = ov.init_identity(root, dep, label="agent", ss58="5BBBBBBBbbb")
    who_b = json.loads(json.dumps(WHOAMI))
    who_b["operator_address"] = "5BBBBBBBbbb"
    who_b["principal_book"] = {"uuid": "book-principal-b", "channel": 12}
    ov.refresh(ov.choose(root, dep, b), lambda bk, c: (who_b, "root-b"), now=NOW)
    assert ov.read_whoami(root, dep, a) == (None, None)     # the sibling was untouched
    assert ov.read_identity(root, dep, a).get("principal_book") is None
    assert ov.read_identity(root, dep, b)["principal_book"]["uuid"] == "book-principal-b"


# ---- VAULT.md -------------------------------------------------------------------------------------

def test_render_is_deterministic_with_an_injected_now(root):
    _seed_identity(root)
    assert ov.render_vault_md(root, now=NOW) == ov.render_vault_md(root, now=NOW)
    assert NOW in ov.render_vault_md(root, now=NOW)


def test_render_shows_every_identity_with_backup_and_freshness_status(root):
    dep = "mnem-archives"
    a = ov.init_identity(root, dep, label="operator", ss58=WHOAMI["operator_address"],
                         enc_public_hex="aa" * 32)
    b = ov.init_identity(root, dep, label="agent", ss58="5BBBBBBBbbb", enc_public_hex="bb" * 32)
    ov.record_backup(root, dep, a, where="offline USB", now=NOW)
    ov.refresh(ov.choose(root, dep, a), lambda bk, c: (WHOAMI, "root-9"), now=NOW)

    md = ov.render_vault_md(root, now=NOW)
    assert a in md and b in md
    assert "2 identities" in md                            # the skill MUST ask
    assert "backed up" in md and "NOT BACKED UP" in md     # a's ack, b's absence
    assert "root-9" in md and "no whoami cached" in md
    assert "proj-a" in md and "book-principal-1" in md
    assert "https://index.example" in md


def test_render_handles_an_empty_vault(root):
    assert "No deployments yet" in ov.render_vault_md(root, now=NOW)


def test_write_vault_md_lands_at_the_root_with_the_generated_banner(root):
    _seed_identity(root)
    p = ov.write_vault_md(root, now=NOW)
    assert p == os.path.join(root, "VAULT.md")
    text = open(p, encoding="utf-8").read()
    assert text.startswith(ov.BANNER)
    assert "DO NOT EDIT" in text


# ---- untrusted input: path traversal ---------------------------------------------------------------
#
# Every one of these strings reaches a path component from OUTSIDE — a whoami is written by the custodian,
# a curated share names books the operator has never seen. Reproduced in review before the gate landed.

TRAVERSALS = ["../keys/content-keyring", "..", ".", "", "../../../../escaped", "a/b", "a\\b",
              ".hidden", "x\x00y", "../../<other>/keys/join-keys.json"]


@pytest.mark.parametrize("evil", TRAVERSALS)
def test_write_book_refuses_a_traversing_uuid(root, evil):
    ident = _seed_identity(root)
    with pytest.raises(ov.UnsafeName):
        ov.write_book(root, "mnem-archives", ident, evil, {"channel_id": 1})


@pytest.mark.parametrize("evil", TRAVERSALS)
def test_write_coords_refuses_a_traversing_project_id(root, evil):
    ident = _seed_identity(root)
    with pytest.raises(ov.UnsafeName):
        ov.write_coords(root, "mnem-archives", ident, evil, {"roles": []})


@pytest.mark.parametrize("evil", TRAVERSALS)
def test_reads_refuse_traversal_too(root, evil):
    ident = _seed_identity(root)
    for fn in (ov.read_book, ov.read_coords, ov.read_state):
        with pytest.raises(ov.UnsafeName):
            fn(root, "mnem-archives", ident, evil)


def test_a_hostile_whoami_cannot_overwrite_the_keyring(root):
    """`principal_book.uuid = "../keys/content-keyring"` was an ATOMIC replace of the keyring — every book
    key gone, and atomically, so not even a truncated file to notice."""
    ident = _seed_identity(root)
    ov.write_keyring(root, "mnem-archives", ident, {"default": None, "keys": {"b1": "ab" * 32}, "single": False})
    hostile = json.loads(json.dumps(WHOAMI))
    hostile["principal_book"] = {"uuid": "../keys/content-keyring", "channel": 11}
    with pytest.raises(ov.UnsafeName):
        ov.refresh(ov.choose(root), lambda b, c: (hostile, "root-9"), now=NOW)
    assert ov.read_keyring(root, "mnem-archives", ident)["keys"] == {"b1": "ab" * 32}


def test_a_hostile_whoami_cannot_write_outside_the_vault(root, tmp_path):
    ident = _seed_identity(root)
    hostile = json.loads(json.dumps(WHOAMI))
    hostile["projects"] = [{"project_id": "../../../../../../escaped", "roles": ["actant"]}]
    with pytest.raises(ov.UnsafeName):
        ov.refresh(ov.choose(root), lambda b, c: (hostile, "root-9"), now=NOW)
    assert not (tmp_path / "escaped").exists()
    # ...and it did not land HALF of the refresh before hitting the bad component
    assert ov.read_whoami(root, "mnem-archives", ident) == (None, None)
    assert ov.read_deployment(root, "mnem-archives") is None


def test_a_hostile_name_cannot_reach_a_sibling_identity(root):
    """The adversarial half of the isolation test: not just "the accessors are scoped" but "a crafted name
    cannot un-scope them"."""
    dep = "mnem-archives"
    a = ov.init_identity(root, dep, label="alice", ss58="5AAAAAAAaaa")
    b = ov.init_identity(root, dep, label="bob", ss58="5BBBBBBBbbb")
    ov.write_join_keys(root, dep, a, {"name": "alice", "sr25519_address": "5A",
                                      "sr25519_mnemonic": "ALICE-SECRET-SEED", "enc_public_hex": "aa" * 32,
                                      "enc_private_hex": "aa" * 32, "profile": {}})
    cb = ov.choose(root, dep, b)
    for evil in (f"../../{a}/keys/join-keys.json", f"../{a}/keys/join-keys.json"):
        with pytest.raises(ov.UnsafeName):
            cb.state(evil)
        with pytest.raises(ov.UnsafeName):
            cb.book(evil)
    assert "ALICE-SECRET-SEED" not in json.dumps(ov.read_join_keys(root, dep, b) or {})


# ---- untrusted input: identity cross-wiring --------------------------------------------------------

def test_refresh_refuses_another_operators_whoami(root):
    """Reproduced in review: refreshing bob with alice's whoami gave bob/identity.json ALICE's ss58 and
    principal book while bob's keys stayed — sign-as-bob, claim-alice."""
    dep = "mnem-archives"
    bob = ov.init_identity(root, dep, label="bob", ss58="5BBBBBBBbbb", enc_public_hex="bb" * 32)
    alice_whoami = json.loads(json.dumps(WHOAMI))       # operator_address = 5Grwva…, a DIFFERENT operator
    ctx = ov.choose(root, dep, bob)
    with pytest.raises(ov.VaultError) as e:
        ov.refresh(ctx, lambda b, c: (alice_whoami, "root-9"), now=NOW)
    assert "mismatch" in str(e.value)

    rec = ov.read_identity(root, dep, bob)
    assert rec["ss58"] == "5BBBBBBBbbb"                 # untouched
    assert "principal_book" not in rec
    assert ov.read_whoami(root, dep, bob) == (None, None)


def test_refresh_passes_the_identity_to_the_fetch_seam(root):
    """The seam takes `ss58` — a fetcher keyed only on (book, channel) cannot express whose whoami it is."""
    _seed_identity(root)
    seen = {}

    def fetch(book_uuid, channel, ss58=None):
        seen["ss58"] = ss58
        return WHOAMI, "root-9"

    ov.refresh(ov.choose(root), fetch, now=NOW)
    assert seen["ss58"] == WHOAMI["operator_address"]


def test_refresh_accepts_a_whoami_with_no_operator_address(root):
    """Only a CONFLICT refuses; a whoami that simply doesn't name an operator is not a mismatch."""
    ident = _seed_identity(root)
    who = json.loads(json.dumps(WHOAMI))
    who.pop("operator_address")
    ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)
    assert ov.read_identity(root, "mnem-archives", ident)["ss58"] == WHOAMI["operator_address"]


# ---- secrets never land outside keys/ ---------------------------------------------------------------

def test_a_production_whoamis_relay_token_is_split_into_keys(root):
    """content/joinpackets.py embeds `relay_token` in the whoami's deployment block."""
    ident = _seed_identity(root)
    who = json.loads(json.dumps(WHOAMI))
    who["deployment"]["relay_token"] = "SECRET-relay-bearer"
    ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)

    cached, _ = ov.read_whoami(root, "mnem-archives", ident)
    assert cached["deployment"]["relay_token"] == ov.SECRET_PLACEHOLDER
    assert ov.read_relay_token(root, "mnem-archives", ident) == "SECRET-relay-bearer"


def test_no_secret_survives_outside_the_keys_dir(root):
    """Walk the whole tree: every secret-looking value must live under a `keys/` dir and nowhere else."""
    dep = "mnem-archives"
    ident = _seed_identity(root)
    ov.write_join_keys(root, dep, ident, {
        "name": "operator", "sr25519_address": WHOAMI["operator_address"],
        "sr25519_mnemonic": "SECRET-alpha bravo charlie", "enc_public_hex": "ab" * 32,
        "enc_private_hex": "SECRET-cdcd", "profile": {}})
    who = json.loads(json.dumps(WHOAMI))
    who["deployment"]["relay_token"] = "SECRET-relay-bearer"
    ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)
    ov.write_state(root, dep, ident, "join-response.json",
                   {"status": "accepted", "relay_token": "SECRET-relay-bearer"})
    ov.write_vault_md(root, now=NOW)

    offenders = []
    for dirpath, _dirs, files in os.walk(root):
        if os.path.basename(dirpath) == "keys":
            continue
        for fn in files:
            p = os.path.join(dirpath, fn)
            text = open(p, encoding="utf-8", errors="replace").read()
            if "SECRET-" in text:
                offenders.append(os.path.relpath(p, root))
            for field in ("relay_token", "sr25519_mnemonic", "enc_private_hex"):
                if f'"{field}"' in text and ov.SECRET_PLACEHOLDER not in text:
                    offenders.append(f"{os.path.relpath(p, root)} ({field})")
    assert offenders == []


# ---- endpoint preservation --------------------------------------------------------------------------

def test_refresh_preserves_optional_endpoints_the_whoami_omits(root):
    """`relay_url`/`rpcs` are schema-OPTIONAL — joinpackets emits them only when known. A plain overwrite
    erased the keyless chain-write endpoint on the first refresh."""
    dep = "mnem-archives"
    _seed_identity(root)
    ov.write_deployment(root, dep, {"name": dep, "index": "https://index.example",
                                    "media": "https://media.example", "rpc": "wss://rpc.example",
                                    "genesis": "0xgen", "relay_url": "https://relay.example",
                                    "rpcs": ["wss://a", "wss://b"]})
    lean = json.loads(json.dumps(WHOAMI))
    lean["deployment"] = {"name": dep, "content_index": "https://index2.example"}   # everything else absent
    ov.refresh(ov.choose(root), lambda b, c: (lean, "root-9"), now=NOW)

    dj = ov.read_deployment(root, dep)
    assert dj["index"] == "https://index2.example"      # what the whoami DID say wins
    assert dj["relay_url"] == "https://relay.example"   # ...and what it didn't say survives
    assert dj["rpcs"] == ["wss://a", "wss://b"]
    assert dj["rpc"] == "wss://rpc.example"
    assert dj["media"] == "https://media.example"
    assert dj["genesis"] == "0xgen"


def test_an_explicit_null_tombstone_revokes_an_endpoint(root):
    """THE V2 DECISION. Absence preserves (fail-stale beats fail-erased), so revocation needs its own
    spelling: an explicit `null` in the whoami's deployment block DELETES the endpoint. The custodian —
    the only party who knows an endpoint is dead — expresses it in-band, per field."""
    dep = "mnem-archives"
    _seed_identity(root)
    ov.write_deployment(root, dep, {"name": dep, "index": "https://index.example",
                                    "media": "https://media.example",
                                    "relay_url": "https://relay.example"})
    who = json.loads(json.dumps(WHOAMI))
    who["deployment"] = {"name": dep, "content_index": "https://index.example", "relay_url": None}
    summary = ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)

    dj = ov.read_deployment(root, dep)
    assert "relay_url" not in dj                       # retracted, NOT resurrected from the previous file
    assert dj["media"] == "https://media.example"      # a field merely ABSENT still survives
    assert summary["revoked"] == ["relay_url"]         # and the drop is reported, never silent


def test_a_tombstone_for_an_endpoint_we_never_had_is_not_reported_as_revoked(root):
    dep = "mnem-archives"
    _seed_identity(root)
    ov.write_deployment(root, dep, {"name": dep, "index": "https://index.example"})
    who = json.loads(json.dumps(WHOAMI))
    who["deployment"] = {"name": dep, "content_index": "https://index.example", "relay_url": None}
    summary = ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)
    assert summary["revoked"] == []


def test_a_revocation_leaves_a_dated_record_of_what_was_dropped(root):
    """An erased endpoint is not recoverable from the file, and `relay_url` is the only chain-write path on
    a private-RPC deployment. Nothing READS this record; it exists so "my relay endpoint vanished" is
    answerable without a re-join."""
    dep = "mnem-archives"
    ov.write_deployment(root, dep, {"name": dep, "relay_url": "https://relay.example"})
    _dj, revoked = ov.project_deployment(root, dep, {"name": dep, "relay_url": None},
                                         derived_from="whoami@root-9", now=NOW)
    assert revoked == ["relay_url"]
    record = ov.read_deployment(root, dep)["revoked_endpoints"]["relay_url"]
    assert record == {"was": "https://relay.example", "derived_from": "whoami@root-9", "at": NOW}


def test_an_empty_string_is_absent_not_a_value_and_not_a_tombstone(root):
    """Packet 2 sends `""` for an unpublished media/index and deployment.json is SHARED across identities,
    so letting `""` through blanked a working gateway for every seat on the deployment."""
    dep = "mnem-archives"
    ov.write_deployment(root, dep, {"name": dep, "media": "https://media.example"})
    _dj, revoked = ov.project_deployment(root, dep, {"name": dep, "media": ""},
                                         derived_from="join-response@x", now=NOW)
    assert revoked == []
    assert ov.read_deployment(root, dep)["media"] == "https://media.example"


_CODE = {"mnem-archivist": {"project_uuid": "11111111-1111-4111-8111-111111111111",
                            "codebook": {"uuid": "22222222-2222-4222-8222-222222222222", "channel": 30}}}


def test_refresh_projects_the_code_block_into_deployment_json(root):
    """The chain's code channels (code-distribution D1) ride the whoami's deployment block into
    deployment.json like every other endpoint — a dict value, under the same merge policy."""
    dep = "mnem-archives"
    _seed_identity(root)
    who = json.loads(json.dumps(WHOAMI))
    who["deployment"]["code"] = _CODE
    ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)
    assert ov.read_deployment(root, dep)["code"] == _CODE
    assert "code" in ov.ENDPOINT_KEYS


def test_an_absent_code_block_preserves_and_a_null_revokes(root):
    dep = "mnem-archives"
    _seed_identity(root)
    ov.write_deployment(root, dep, {"name": dep, "index": "https://index.example", "code": _CODE})
    ov.refresh(ov.choose(root), lambda b, c: (WHOAMI, "root-9"), now=NOW)       # WHOAMI carries no code
    assert ov.read_deployment(root, dep)["code"] == _CODE

    who = json.loads(json.dumps(WHOAMI))
    who["deployment"]["code"] = None
    summary = ov.refresh(ov.choose(root), lambda b, c: (who, "root-10"), now=NOW)
    dj = ov.read_deployment(root, dep)
    assert "code" not in dj
    assert summary["revoked"] == ["code"]
    assert dj["revoked_endpoints"]["code"]["was"] == _CODE


def test_extra_refuses_an_endpoint(root):
    """`extra` carries caller-owned PROVENANCE. Routing an endpoint around the merge would reintroduce the
    second policy this function exists to remove."""
    with pytest.raises(ValueError):
        ov.project_deployment(root, "mnem-archives", {"name": "mnem-archives"},
                              derived_from="x", extra={"relay_url": "https://sneaky.example"})


def test_refresh_refuses_a_whoami_with_no_deployment_block(root):
    _seed_identity(root)
    ov.write_deployment(root, "mnem-archives", {"name": "mnem-archives", "index": "https://index.example"})
    who = json.loads(json.dumps(WHOAMI))
    who["deployment"] = {}
    with pytest.raises(ov.VaultError):
        ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)
    assert ov.read_deployment(root, "mnem-archives")["index"] == "https://index.example"


def test_a_refused_whoami_leaves_no_freshness_stamp(root):
    """THE REFUSAL MUST BE PRE-FLIGHT. Raising after the write left the cache stamped FRESH at the very
    root the vault rejected: `is_fresh` then answers True forever, so the operator is served a cache the
    vault refused and never gets prompted to retry."""
    dep = "mnem-archives"
    ident = _seed_identity(root)
    before = ov.read_identity(root, dep, ident)
    who = json.loads(json.dumps(WHOAMI))
    who["deployment"] = {}

    with pytest.raises(ov.VaultError):
        ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)

    assert ov.read_whoami(root, dep, ident) == (None, None)          # no cache, no stamp
    assert ov.read_sync(root, dep, ident) is None
    assert ov.read_identity(root, dep, ident) == before              # no projection either
    assert ov.is_fresh(ov.choose(root), _fake_root_reader({"book-principal-1": "root-9"}))[0] is False


def test_a_refused_whoami_does_not_restamp_an_earlier_good_refresh(root):
    """The same, with a cache already present: a failed refresh must not move the stamp forward onto a
    root whose whoami was never accepted."""
    dep = "mnem-archives"
    ident = _seed_identity(root)
    ov.refresh(ov.choose(root), lambda b, c: (WHOAMI, "root-1"), now=NOW)

    bad = json.loads(json.dumps(WHOAMI))
    bad["deployment"] = {}
    with pytest.raises(ov.VaultError):
        ov.refresh(ov.choose(root), lambda b, c: (bad, "root-2"), now="2026-09-09T00:00:00Z")

    who, stamp = ov.read_whoami(root, dep, ident)
    assert stamp == {"principal_root": "root-1", "fetched_at": NOW}   # unmoved
    assert who["deployment"]["content_index"] == "https://index.example"
    # ...and the vault correctly reports itself STALE against the root it never accepted
    assert ov.is_fresh(ov.choose(root), _fake_root_reader({"book-principal-1": "root-2"}))[0] is False


# ---- relocated secrets are never silently replaced ---------------------------------------------------

def test_an_older_artifact_cannot_downgrade_a_live_relay_token(root):
    """V4's importer will feed OLD artifacts, each carrying the token that was live when it was written.
    Taking the last one silently swaps a working capability for a revoked one."""
    dep = "mnem-archives"
    ident = _seed_identity(root)
    ov.write_state(root, dep, ident, "join-response.json", {"status": "accepted", "relay_token": "LIVE"})
    assert ov.read_relay_token(root, dep, ident) == "LIVE"

    with pytest.raises(ov.SecretConflict) as e:
        ov.write_state(root, dep, ident, "seating-state.json", {"relay_token": "OLD-REVOKED"})
    assert "relay.token" in str(e.value)
    assert ov.read_relay_token(root, dep, ident) == "LIVE"           # untouched


def test_relocating_an_identical_token_is_a_no_op(root):
    dep = "mnem-archives"
    ident = _seed_identity(root)
    ov.write_state(root, dep, ident, "join-response.json", {"relay_token": "SAME"})
    ov.write_state(root, dep, ident, "seating-state.json", {"relay_token": "SAME"})
    assert ov.read_relay_token(root, dep, ident) == "SAME"


def test_two_different_tokens_in_one_payload_are_refused(root):
    """Keeping the first would silently drop the second."""
    ident = _seed_identity(root)
    with pytest.raises(ov.SecretConflict):
        ov.write_state(root, "mnem-archives", ident, "join-response.json",
                       {"relay_token": "A", "deployment": {"relay_token": "B"}})
    assert ov.read_relay_token(root, "mnem-archives", ident) is None


def test_a_whoami_carrying_a_stale_token_is_refused_not_applied(root):
    dep = "mnem-archives"
    ident = _seed_identity(root)
    ov.write_relay_token(root, dep, ident, "LIVE")
    who = json.loads(json.dumps(WHOAMI))
    who["deployment"]["relay_token"] = "OLD-REVOKED"
    with pytest.raises(ov.SecretConflict):
        ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)
    assert ov.read_relay_token(root, dep, ident) == "LIVE"


def test_write_relay_token_still_rotates_deliberately(root):
    """The explicit setter is how a caller MEANS to replace the token — only the side-effect path refuses."""
    dep = "mnem-archives"
    ident = _seed_identity(root)
    ov.write_relay_token(root, dep, ident, "OLD")
    ov.write_relay_token(root, dep, ident, "NEW")
    assert ov.read_relay_token(root, dep, ident) == "NEW"


# ---- the placeholder resolves back for the caller that sends it ---------------------------------------

def test_the_placeholder_is_not_a_token_until_resolved(root):
    """A mechanical V2 rewire of register-join reads `relay_token` off the stored Packet 2 — it must not
    get the literal placeholder and send it as a bearer."""
    dep = "mnem-archives"
    ident = _seed_identity(root)
    resp = {"status": "accepted", "relay_url": "https://relay.example", "relay_token": "REAL-TOKEN"}
    ov.write_state(root, dep, ident, "join-response.json", resp)

    plain = ov.read_state(root, dep, ident, "join-response.json")
    assert plain["relay_token"] == ov.SECRET_PLACEHOLDER

    resolved = ov.read_state(root, dep, ident, "join-response.json", with_secrets=True)
    assert resolved["relay_token"] == "REAL-TOKEN"
    assert resolved["relay_url"] == "https://relay.example"          # everything else untouched

    ctx = ov.choose(root)
    assert ctx.state("join-response.json")["relay_token"] == ov.SECRET_PLACEHOLDER
    assert ctx.state("join-response.json", with_secrets=True)["relay_token"] == "REAL-TOKEN"


def test_resolve_secrets_reaches_a_nested_placeholder(root):
    """The whoami carries it one level down, in the deployment block."""
    ident = _seed_identity(root)
    who = json.loads(json.dumps(WHOAMI))
    who["deployment"]["relay_token"] = "REAL-TOKEN"
    ov.refresh(ov.choose(root), lambda b, c: (who, "root-9"), now=NOW)

    ctx = ov.choose(root)
    cached, _ = ctx.whoami()
    assert cached["deployment"]["relay_token"] == ov.SECRET_PLACEHOLDER
    assert ov.resolve_secrets(ctx, cached)["deployment"]["relay_token"] == "REAL-TOKEN"
    assert ident in ctx.keys_dir


def test_resolve_secrets_leaves_the_placeholder_when_there_is_no_token(root):
    _seed_identity(root)
    ctx = ov.choose(root)
    payload = {"relay_token": ov.SECRET_PLACEHOLDER}
    assert ov.resolve_secrets(ctx, payload) == payload


def test_reading_without_secrets_does_not_materialise_the_token(root):
    """The default must not touch keys/ — a listing or a diff has no reason to hold a bearer capability."""
    dep = "mnem-archives"
    ident = _seed_identity(root)
    ov.write_state(root, dep, ident, "join-response.json", {"relay_token": "REAL-TOKEN"})
    assert "REAL-TOKEN" not in json.dumps(ov.read_state(root, dep, ident, "join-response.json"))


# ---- a corrupt sibling does not block minting ---------------------------------------------------------

def test_a_corrupt_identity_does_not_block_minting_a_new_one(root):
    """The ss58-uniqueness scan reads every sibling. An unreadable record cannot PROVE a collision, and
    the loud failure belongs at bind time, not at mint time."""
    dep = "mnem-archives"
    bad = ov.init_identity(root, dep, label="bad", ss58="5BBBBBBBbbb")
    with open(os.path.join(ov.identity_dir(root, dep, bad), ov.IDENTITY_NAME), "w", encoding="utf-8") as f:
        f.write("{truncated")

    fresh = ov.init_identity(root, dep, label="new", ss58="5AAAAAAAaaa")
    assert fresh in ov.list_identities(root, dep)
    assert ov.read_identity(root, dep, fresh)["ss58"] == "5AAAAAAAaaa"

    with pytest.raises(ov.CorruptArtifact):                          # still loud where it matters
        ov.choose(root, dep, bad)


# ---- modes on an implicitly-created tree -------------------------------------------------------------

def test_implicitly_created_intermediate_dirs_are_owner_only(tmp_path, monkeypatch):
    """`os.makedirs(mode=…)` applies the mode to the LEAF only — intermediates got 0777 & ~umask. On a
    bare tree (no init_vault) that left four world-listable levels of custody MAP above a tight keys/."""
    r = str(tmp_path / "implicit")
    monkeypatch.setenv(ov.VAULT_ENV, r)
    old = os.umask(0o022)                                # the usual developer umask
    try:
        ident = ov.init_identity(r, "mnem-archives", label="operator", ss58="5AAAAAAAaaa")
        ov.write_join_keys(r, "mnem-archives", ident, {
            "name": "v", "sr25519_address": "5A", "sr25519_mnemonic": "s", "enc_public_hex": "ab" * 32,
            "enc_private_hex": "cd" * 32, "profile": {}})
    finally:
        os.umask(old)

    for d in (r, os.path.join(r, "deployments"), ov.deployment_dir(r, "mnem-archives"),
              ov.identities_dir(r, "mnem-archives"), ov.identity_dir(r, "mnem-archives", ident),
              ov.keys_dir(r, "mnem-archives", ident)):
        assert _mode(d) == 0o700, d
    assert _mode(os.path.join(ov.keys_dir(r, "mnem-archives", ident), ov.JOIN_KEYS_NAME)) == 0o600


# ---- retired identities ------------------------------------------------------------------------------

def test_a_lone_retired_identity_is_not_silently_bound(root):
    """`status` was written and never read: a deployment holding one retired seat defaulted onto it."""
    ident = ov.init_identity(root, "mnem-archives", label="old", ss58="5AAAAAAAaaa", status="retired")
    with pytest.raises(ov.NothingToChooseFrom) as e:
        ov.choose(root)
    assert "retired" in str(e.value)
    assert ov.choose(root, identity=ident).identity == ident          # naming it explicitly still works
    assert ov.choose(root, include_retired=True).identity == ident


def test_retiring_one_of_two_makes_the_other_the_silent_default(root):
    dep = "mnem-archives"
    live = ov.init_identity(root, dep, label="live", ss58="5AAAAAAAaaa")
    ov.init_identity(root, dep, label="old", ss58="5BBBBBBBbbb", status="retired")
    assert ov.choose(root).identity == live
    with pytest.raises(ov.AmbiguousChoice):
        ov.choose(root, include_retired=True)


def test_listing_shows_retired_identities_by_default(root):
    dep = "mnem-archives"
    live = ov.init_identity(root, dep, label="live", ss58="5AAAAAAAaaa")
    old = ov.init_identity(root, dep, label="old", ss58="5BBBBBBBbbb", status="retired")
    assert sorted(ov.list_identities(root, dep)) == sorted([live, old])
    assert ov.list_identities(root, dep, include_retired=False) == [live]


def test_init_identity_merges_and_does_not_resurrect_a_retired_seat(root):
    dep = "mnem-archives"
    ident = ov.init_identity(root, dep, label="operator", ss58=WHOAMI["operator_address"])
    ov.refresh(ov.choose(root), lambda b, c: (WHOAMI, "root-9"), now=NOW)
    ov.record_backup(root, dep, ident, where="USB", now=NOW)
    rec = ov.read_identity(root, dep, ident)
    rec["status"] = "retired"
    ov.write_identity(root, dep, ident, rec)

    again = ov.init_identity(root, dep, label="operator", ss58=WHOAMI["operator_address"])
    assert again == ident
    merged = ov.read_identity(root, dep, ident)
    assert merged["status"] == "retired"                   # not resurrected by the default
    assert merged["principal_book"] == {"uuid": "book-principal-1", "channel": 11}
    assert merged["whoami_refreshed_at"] == NOW            # freshness provenance kept
    assert len(merged["backed_up"]) == 1                   # acks kept


def test_init_identity_can_reactivate_explicitly(root):
    ident = ov.init_identity(root, "mnem-archives", label="v", ss58="5AAAAAAAaaa", status="retired")
    ov.init_identity(root, "mnem-archives", label="v", ss58="5AAAAAAAaaa", status="active")
    assert ov.read_identity(root, "mnem-archives", ident)["status"] == "active"


# ---- one ss58, one identity dir ------------------------------------------------------------------------

def test_the_same_ss58_under_a_different_label_is_refused(root):
    """Two dirs for one address split its keyring and make every lookup by that address ambiguous
    forever — `identity_dirname` keys on the label, so it cannot catch this on its own."""
    dep = "mnem-archives"
    first = ov.init_identity(root, dep, label="operator", ss58="5AAAAAAAaaa")
    with pytest.raises(ov.VaultError) as e:
        ov.init_identity(root, dep, label="operator-laptop", ss58="5AAAAAAAaaa")
    assert first in str(e.value)
    assert ov.list_identities(root, dep) == [first]


def test_the_same_ss58_and_label_is_idempotent(root):
    dep = "mnem-archives"
    a = ov.init_identity(root, dep, label="operator", ss58="5AAAAAAAaaa")
    assert ov.init_identity(root, dep, label="operator", ss58="5AAAAAAAaaa") == a
    assert ov.list_identities(root, dep) == [a]


def test_the_same_ss58_on_a_different_deployment_is_fine(root):
    """One address legitimately holds seats on several archives."""
    a = ov.init_identity(root, "dep-a", label="operator", ss58="5AAAAAAAaaa")
    b = ov.init_identity(root, "dep-b", label="operator", ss58="5AAAAAAAaaa")
    assert a == b and ov.list_deployments(root) == ["dep-a", "dep-b"]


# ---- brittle error paths --------------------------------------------------------------------------------

def test_record_backup_survives_a_null_backed_up_field(root):
    ident = _seed_identity(root)
    rec = ov.read_identity(root, "mnem-archives", ident)
    rec["backed_up"] = None                                # a hand edit / an import that emitted null
    ov.write_identity(root, "mnem-archives", ident, rec)
    ov.record_backup(root, "mnem-archives", ident, where="USB", now=NOW)
    assert ov.require_backed_up(ov.choose(root))["where"] == "USB"


def test_an_ack_whose_only_location_is_a_timestamp_does_not_open_the_gate(root):
    """A vault-written ack that lost its `where`. "2026-08-06T12:00:00Z" is not an answer to WHERE."""
    ident = _seed_identity(root)
    rec = ov.read_identity(root, "mnem-archives", ident)
    rec["backed_up"] = [{"kinds": list(ov.REQUIRED_BACKUP_KINDS), "fingerprint": {},
                         "backed_up_at": NOW}]
    ov.write_identity(root, "mnem-archives", ident, rec)
    assert not ov.is_backed_up(rec)
    with pytest.raises(ov.NotBackedUp):
        ov.require_backed_up(ov.choose(root))


def test_a_corrupt_file_names_itself(root):
    ident = _seed_identity(root)
    p = os.path.join(ov.identity_dir(root, "mnem-archives", ident), ov.IDENTITY_NAME)
    with open(p, "w", encoding="utf-8") as f:
        f.write("{not json")
    with pytest.raises(ov.CorruptArtifact) as e:
        ov.read_identity(root, "mnem-archives", ident)
    assert ov.IDENTITY_NAME in str(e.value)


def test_the_render_survives_a_corrupt_identity_and_keeps_going(root):
    """The render is what an operator reaches for WHEN something is broken; a raw JSONDecodeError made the
    whole vault unwalkable, including the one view that could have shown them the damage."""
    dep = "mnem-archives"
    good = ov.init_identity(root, dep, label="good", ss58="5AAAAAAAaaa")
    bad = ov.init_identity(root, dep, label="bad", ss58="5BBBBBBBbbb")
    with open(os.path.join(ov.identity_dir(root, dep, bad), ov.IDENTITY_NAME), "w", encoding="utf-8") as f:
        f.write("{truncated")

    md = ov.render_vault_md(root, now=NOW)
    assert good in md and bad in md
    assert "BROKEN" in md


def test_a_corrupt_identity_stays_visible_to_narrowing(root):
    """It must not silently drop out of the option list — that would let `choose` default onto its healthy
    sibling as "the only one"."""
    dep = "mnem-archives"
    ov.init_identity(root, dep, label="good", ss58="5AAAAAAAaaa")
    bad = ov.init_identity(root, dep, label="bad", ss58="5BBBBBBBbbb")
    with open(os.path.join(ov.identity_dir(root, dep, bad), ov.IDENTITY_NAME), "w", encoding="utf-8") as f:
        f.write("{truncated")
    with pytest.raises(ov.AmbiguousChoice) as e:
        ov.choose(root)
    assert bad in e.value.options


def test_resolve_matches_the_recorded_label_not_only_the_slug(root):
    """identity.json says "Operator Main"; the dir only ever holds "operator-main"."""
    ident = ov.init_identity(root, "mnem-archives", label="Operator Main", ss58="5AAAAAAAaaa")
    assert ident == "operator-main--5aaaaaaa"
    assert ov.choose(root, identity="Operator Main").identity == ident
    assert ov.choose(root, identity="operator-main").identity == ident


def test_vault_md_is_never_read_back(root):
    """It is a RENDER: a hand edit survives nothing and influences nothing."""
    ident = _seed_identity(root)
    ov.write_vault_md(root, now=NOW)
    with open(os.path.join(root, "VAULT.md"), "w", encoding="utf-8") as f:
        f.write("hand-edited nonsense\n")
    assert ov.choose(root).identity == ident               # narrowing unaffected
    ov.write_vault_md(root, now=NOW)
    assert "nonsense" not in open(os.path.join(root, "VAULT.md"), encoding="utf-8").read()


# ---- the MACHINE kind (O16): minted on one machine, never the person's root, no backup, cannot be downgraded ----

M_SS58 = "5MachineAaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def _machine(root, dep="mnem-archives", label="machine-studio", ss58=M_SS58, **kw):
    return ov.init_identity(root, dep, label=label, ss58=ss58, enc_public_hex="cd" * 32, kind=ov.MACHINE,
                            profile={"device": label}, now=NOW, **kw)


def test_machine_kind_is_recorded_and_has_no_backup(root):
    m = _machine(root)
    rec = ov.read_identity(root, "mnem-archives", m)
    assert rec["kind"] == "machine" and rec["backed_up"] == []
    assert ov.identity_kind(rec) == ov.MACHINE and ov.is_machine(rec)
    assert ov.is_backed_up(rec) is False


def test_is_backed_up_is_false_for_a_machine_even_with_an_ack_in_the_file(root):
    m = _machine(root)
    rec = ov.read_identity(root, "mnem-archives", m)
    rec["backed_up"] = [{"kinds": list(ov.REQUIRED_BACKUP_KINDS), "where": "somewhere", "backed_up_at": NOW}]
    ov.write_identity(root, "mnem-archives", m, rec)                       # same kind: allowed
    assert ov.is_backed_up(ov.read_identity(root, "mnem-archives", m)) is False


def test_kind_survives_init_identity_rerun(root):
    m = _machine(root)
    # a re-run with no kind keeps it, and still has no ack
    assert ov.init_identity(root, "mnem-archives", label="machine-studio", ss58=M_SS58, status="active") == m
    rec = ov.read_identity(root, "mnem-archives", m)
    assert rec["kind"] == "machine" and rec["backed_up"] == []
    # a re-run naming the root kind refuses, and the record is untouched
    with pytest.raises(ov.VaultError, match="cannot be changed"):
        ov.init_identity(root, "mnem-archives", label="machine-studio", ss58=M_SS58, kind=ov.OPERATOR)
    assert ov.read_identity(root, "mnem-archives", m)["kind"] == "machine"


def test_a_root_identity_cannot_be_turned_into_a_machine_by_init(root):
    r = _seed_identity(root)
    with pytest.raises(ov.VaultError, match="cannot be changed"):
        ov.init_identity(root, "mnem-archives", label="operator", ss58="5Grwva1111111111111111111111111111111111111111",
                         kind=ov.MACHINE)
    assert "kind" not in ov.read_identity(root, "mnem-archives", r)


def test_init_identity_takes_only_operator_or_machine(root):
    with pytest.raises(ov.VaultError):
        ov.init_identity(root, "d", label="x", ss58="5AAAAAAAaaa", kind=ov.CUSTODIAN)
    with pytest.raises(ov.VaultError):
        ov.init_identity(root, "d", label="x", ss58="5AAAAAAAaaa", kind="admin")


def test_write_identity_cannot_drop_or_add_the_machine_mark(root):
    m = _machine(root)
    rec = ov.read_identity(root, "mnem-archives", m)
    rec.pop("kind")
    with pytest.raises(ov.VaultError, match="fixed when it is created"):
        ov.write_identity(root, "mnem-archives", m, rec)
    assert ov.read_identity(root, "mnem-archives", m)["kind"] == "machine"
    r = _seed_identity(root)
    rec = ov.read_identity(root, "mnem-archives", r)
    rec["kind"] = "machine"
    with pytest.raises(ov.VaultError, match="fixed when it is created"):
        ov.write_identity(root, "mnem-archives", r, rec)
    assert "kind" not in ov.read_identity(root, "mnem-archives", r)


def test_machine_refuses_backup_and_the_join_gate(root):
    m = _machine(root)
    with pytest.raises(ov.MachineKeyRefused, match="machine identity"):
        ov.record_backup(root, "mnem-archives", m, where="offline USB")
    assert ov.read_identity(root, "mnem-archives", m)["backed_up"] == []
    ctx = ov.choose(root, "mnem-archives", m)
    with pytest.raises(ov.MachineKeyRefused):
        ov.require_backed_up(ctx)


def test_require_portable_refuses_a_machine_for_same_key_and_export(root):
    m = _machine(root)
    r = _seed_identity(root)
    ov.require_portable(ov.read_identity(root, "mnem-archives", r), "export")           # a root passes
    with pytest.raises(ov.MachineKeyRefused, match="export"):
        ov.require_portable(ov.read_identity(root, "mnem-archives", m), "export")


def test_an_old_entry_without_kind_loads_as_root(root):
    r = _seed_identity(root)
    p = os.path.join(ov.identity_dir(root, "mnem-archives", r), ov.IDENTITY_NAME)
    old = json.load(open(p))
    old.pop("kind", None)
    json.dump(old, open(p, "w"))
    rec = ov.read_identity(root, "mnem-archives", r)
    assert ov.identity_kind(rec) == ov.OPERATOR == ov.ROOT and not ov.is_machine(rec)
    assert ov.list_identities(root, "mnem-archives", kind=ov.OPERATOR) == [r]
    ov.record_backup(root, "mnem-archives", r, where="offline USB")
    assert ov.is_backed_up(ov.read_identity(root, "mnem-archives", r)) is True


def test_a_machine_is_not_an_operator_seat(root):
    r = _seed_identity(root)
    m = _machine(root)
    assert ov.list_identities(root, "mnem-archives", kind=ov.OPERATOR) == [r]
    assert ov.list_identities(root, "mnem-archives", kind=ov.MACHINE) == [m]
    # an operator act with two identities on the archive is no longer ambiguous, and never lands on the machine
    assert ov.choose(root, "mnem-archives", kind=ov.OPERATOR).identity == r
    with pytest.raises(ov.KindRefused, match="machine identity"):
        ov.choose(root, "mnem-archives", m, kind=ov.OPERATOR)


def test_vault_render_says_machine_not_unbacked(root):
    _machine(root)
    text = ov.render_vault_md(root, now=NOW)
    assert "machine identity — no backup" in text and "NOT BACKED UP" not in text


def test_write_identity_fails_closed_on_an_unreadable_record(root):
    m = _machine(root)
    p = os.path.join(ov.identity_dir(root, "mnem-archives", m), ov.IDENTITY_NAME)
    open(p, "w").write("{not json")
    with pytest.raises(ov.VaultError, match="unreadable"):
        ov.write_identity(root, "mnem-archives", m, {"label": "x", "ss58": M_SS58})
    assert open(p).read() == "{not json"
