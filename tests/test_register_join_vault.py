"""`ops/register-join.py` end-to-end against the OPERATOR VAULT — specifically the `--dry-run` walls.

`--dry-run` is documented as "do everything read-only; sign nothing, write nothing", and in the vault that
is load-bearing rather than tidy: archiving Packet 2 RELOCATES its `relay_token` into `keys/relay.token`,
and that file deliberately refuses to be overwritten by a DIFFERENT token (the vault cannot tell which
bearer is live). So a read-only look at an unfamiliar packet — the first thing an operator does with one —
used to plant a token that wedged every later real registration and every `join-request --poll` behind
`SecretConflict`. Both walls are asserted here: no vault write under `--dry-run`, and nothing at all for a
packet that was REJECTED.

Lives in tests/ rather than services/content/tests/ because it drives `main()`, which imports
substrate-interface. No network: the RPC probe is stubbed, and `--dry-run` reaches no other I/O.
"""
import importlib.util
import json
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "services", "content"))

from content import operator_vault as ov  # noqa: E402

ADDR = "5Grwva1111111111111111111111111111111111111111"


@pytest.fixture
def rj(monkeypatch):
    pytest.importorskip("substrateinterface")           # main() mints a Keypair from the mnemonic
    spec = importlib.util.spec_from_file_location("register_join",
                                                  os.path.join(_REPO, "ops", "register-join.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    import mnembook.transport as transport
    monkeypatch.setattr(transport, "probe_reachable", lambda *a, **kw: False)   # no socket, ever
    return mod


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv(ov.VAULT_ENV, str(tmp_path / "operator-vault"))
    root = ov.init_vault()
    ident = ov.init_identity(root, "mnem-archives", label="operator", ss58=ADDR,
                             enc_public_hex="ab" * 32)
    ov.write_join_keys(root, "mnem-archives", ident,
                       {"sr25519_mnemonic": "bottom drive obey lake curtain smoke basket hold race "
                                            "lonely fit walk",
                        "sr25519_address": ADDR, "enc_public_hex": "ab" * 32,
                        "enc_private_hex": "cd" * 32, "profile": {}})
    return root, ident


def _workspace(tmp_path, status="accepted"):
    dep = tmp_path / "ws"
    dep.mkdir()
    (dep / "join-keys.json").write_text(json.dumps(
        {"sr25519_address": ADDR,
         "sr25519_mnemonic": "bottom drive obey lake curtain smoke basket hold race lonely fit walk",
         "enc_public_hex": "ab" * 32, "enc_private_hex": "cd" * 32}))
    (dep / "join-response.json").write_text(json.dumps(
        {"status": status, "deployment": "mnem-archives", "principal_channel": 11,
         "rpc": "wss://rpc.example", "media": "https://media.example",
         "content_index": "https://index.example", "relay_token": "tok-from-a-dry-run", "keyring": []}))
    return str(dep)


def test_dry_run_writes_nothing_into_the_vault(rj, vault, tmp_path, capsys):
    root, ident = vault
    rc = rj.main(["--dep", _workspace(tmp_path), "--dry-run", "--index", "https://index.example"])
    assert rc == 0
    assert ov.read_relay_token(root, "mnem-archives", ident) is None    # THE wedge: no bearer planted
    assert ov.read_state(root, "mnem-archives", ident, "join-response.json") is None
    assert ov.read_deployment(root, "mnem-archives") is None
    assert ov.read_keyring(root, "mnem-archives", ident) is None
    assert "[dry-run] would archive Packet 2" in capsys.readouterr().out


def test_dry_run_on_a_rejected_packet_writes_nothing_either(rj, vault, tmp_path):
    root, ident = vault
    with pytest.raises(SystemExit):                     # "not accepted; poll again / ask custodian"
        rj.main(["--dep", _workspace(tmp_path, status="rejected"), "--dry-run"])
    assert ov.read_relay_token(root, "mnem-archives", ident) is None
    assert ov.read_state(root, "mnem-archives", ident, "join-response.json") is None


def _whoami(addr=ADDR, pbook="book-pb", channel=11):
    return {"ytype": "/ytypes/whoami/", "operator_address": addr, "enc_public_hex": "ab" * 32,
            "principal_book": {"uuid": pbook, "channel": channel},
            "projects": [{"project_id": "field-recordings", "roles": ["committer"]}],
            "custodian": {"address": "5Cust", "request_book": "book-rb", "request_channel": 4,
                          "index_url": "https://index.example"},
            "deployment": {"name": "mnem-archives", "content_index": "https://index.example",
                           "media": "https://media.example", "relay_url": "https://relay.example"}}


def test_vault_cache_whoami_stamps_the_cache_with_the_root_it_was_read_at(rj, vault, monkeypatch):
    """THE V3 GAP: `refresh` was the only writer of whoami.yobj + state/sync.json and nothing called it, so
    a registered operator's `whoami` read empty and every freshness check answered STALE forever."""
    root, ident = vault
    ov.write_identity(root, "mnem-archives", ident,
                      {**(ov.read_identity(root, "mnem-archives", ident) or {}), "ss58": ADDR})
    monkeypatch.setattr(rj, "_http_json",
                        lambda url: (200, {"root_kuri": "blake3://cafe"}) if url.endswith("/root_kuri")
                        else (404, {}))
    ctx = ov.choose(root, "mnem-archives", ident)
    summary = rj.vault_cache_whoami(ctx, _whoami(), index="https://index.example",
                                    principal_book="book-pb", principal_channel=11)

    assert summary["principal_root"] == "blake3://cafe"
    who, stamp = ov.read_whoami(root, "mnem-archives", ident)
    assert who["operator_address"] == ADDR
    assert stamp["principal_root"] == "blake3://cafe"           # the cache is CHECKABLE, not just present
    # …and the derived views the skill promises are populated from it
    assert ov.list_projects(root, "mnem-archives", ident) == ["field-recordings"]
    assert "book-pb" in ov.list_books(root, "mnem-archives", ident)
    fresh, stored, current = ov.is_fresh(ctx.reload(), lambda *_a: "blake3://cafe")
    assert (fresh, stored) == (True, "blake3://cafe")


def test_vault_cache_whoami_refuses_a_whoami_for_a_DIFFERENT_deployment(rj, vault, monkeypatch):
    """`refresh` guards the operator address but not the archive: a whoami this operator legitimately holds
    on ANOTHER deployment would otherwise rewrite THIS one's endpoints and flip deployment.json's `name`
    away from the directory holding it."""
    root, ident = vault
    monkeypatch.setattr(rj, "_http_json", lambda url: (200, {"root_kuri": "blake3://cafe"}))
    ctx = ov.choose(root, "mnem-archives", ident)
    elsewhere = _whoami()
    elsewhere["deployment"] = {**elsewhere["deployment"], "name": "some-other-archive"}
    with pytest.raises(ov.VaultError, match="some-other-archive"):
        rj.vault_cache_whoami(ctx, elsewhere, index="https://index.example", principal_book="book-pb")
    assert ov.read_whoami(root, "mnem-archives", ident) == (None, None)
    assert ov.read_deployment(root, "mnem-archives") is None


def test_a_transient_index_failure_still_lands_the_cache_with_a_null_stamp(rj, vault, monkeypatch):
    """`_http_json` catches HTTPError but NOT URLError, so a DNS failure / refused connection used to
    propagate out BEFORE refresh was entered — no cache at all, where the contract promises a cache with a
    null stamp. A blip degrades to STALE, never to "no whoami"."""
    import urllib.error
    root, ident = vault

    def _boom(url):
        raise urllib.error.URLError("name resolution failed")

    monkeypatch.setattr(rj, "_http_json", _boom)
    ctx = ov.choose(root, "mnem-archives", ident)
    summary = rj.vault_cache_whoami(ctx, _whoami(), index="https://index.example",
                                    principal_book="book-pb")
    assert summary["principal_root"] is None
    who, stamp = ov.read_whoami(root, "mnem-archives", ident)
    assert who is not None and stamp["principal_root"] is None


def test_the_remedy_branches_on_the_two_PERMANENT_refusals(rj):
    """"Re-run, it is idempotent" is a loop for a token rotation or a mis-read leaf: both fail identically
    every time and need an operator decision."""
    assert "rotation" in rj._cache_remedy(ov.SecretConflict("different token")).lower()
    assert "write_relay_token" in rj._cache_remedy(ov.SecretConflict("different token"))
    assert "principal book" in rj._cache_remedy(ov.VaultError("whoami identity mismatch for x"))
    assert "idempotent" in rj._cache_remedy(OSError("gateway blip"))


def test_vault_cache_whoami_leaves_a_null_stamp_when_the_root_is_unreadable(rj, vault, monkeypatch):
    """An unknown root must read STALE, never fresh — an unanswerable freshness question is answered
    `stale`. The cache still lands (it is the only copy of the operator's projects/roles)."""
    root, ident = vault
    monkeypatch.setattr(rj, "_http_json", lambda url: (503, {}))
    ctx = ov.choose(root, "mnem-archives", ident)
    summary = rj.vault_cache_whoami(ctx, _whoami(), index="https://index.example",
                                    principal_book="book-pb", principal_channel=11)
    assert summary["principal_root"] is None
    who, stamp = ov.read_whoami(root, "mnem-archives", ident)
    assert who is not None and stamp["principal_root"] is None
    assert ov.is_fresh(ctx.reload(), lambda *_a: "blake3://cafe")[0] is False


def test_the_whoami_projection_WINS_over_the_packet_2_snapshot(rj, vault, tmp_path, monkeypatch):
    """ORDER, not taste. Both writers go through `project_deployment`, so the last one owns
    deployment.json — and Packet 2 is a snapshot frozen at seat time while the whoami is the custodian's
    maintained copy. Cached first, a custodian index migration was silently REVERTED: deployment.json kept
    the old endpoint stamped `derived_from: join-response@…` while whoami.yobj named the new one, and the
    documented "re-run register-join to refresh" pointed every vault-bound tool back at the dead index."""
    import content.keygrants as kg
    root, ident = vault
    migrated = {**_whoami(), "deployment": {"name": "mnem-archives",
                                            "content_index": "https://index-NEW.example",
                                            "media": "https://media-NEW.example"}}
    monkeypatch.setattr(rj, "relay_set_principal_channel", lambda *a, **kw: None)
    monkeypatch.setattr(kg, "unwrap_join_keyring", lambda *a, **kw: {"book-pb": b"\x00" * 32})
    monkeypatch.setattr(rj, "_read_leaf", lambda *a, **kw: json.dumps(migrated).encode())
    monkeypatch.setattr(rj, "_http_json", lambda url: (200, {"root_kuri": "blake3://cafe"}))
    dep = _workspace(tmp_path)
    packet = json.loads(open(os.path.join(dep, "join-response.json")).read())
    packet["relay_url"] = "https://relay.example"
    packet["keyring"] = [{"bookUUID": "book-pb", "channel": 11}]
    open(os.path.join(dep, "join-response.json"), "w").write(json.dumps(packet))

    assert rj.main(["--dep", dep, "--index", "https://index.example"]) == 0
    assert os.path.exists(os.path.join(root, ov.LOCAL_MD))             # C11: regenerated beside VAULT.md
    dj = ov.read_deployment(root, "mnem-archives")
    assert dj["index"] == "https://index-NEW.example"          # the authoritative copy, not the snapshot
    assert dj["media"] == "https://media-NEW.example"
    assert dj["derived_from"].startswith("whoami@")            # …and it SAYS so
    assert dj["relay_url"] == "https://relay.example"          # absent from the whoami ⇒ preserved, not erased


def test_a_failed_whoami_cache_never_fails_the_registration(rj, vault, tmp_path, monkeypatch, capsys):
    """A whoami with no `deployment{}` block is REFUSED by the model (it would null every endpoint). The
    registration's chain act has already landed by then, so the refusal is a warning, never an exit."""
    import content.keygrants as kg
    root, ident = vault
    monkeypatch.setattr(rj, "relay_set_principal_channel", lambda *a, **kw: None)
    monkeypatch.setattr(kg, "unwrap_join_keyring", lambda *a, **kw: {"book-pb": b"\x00" * 32})
    monkeypatch.setattr(rj, "_read_leaf",
                        lambda *a, **kw: json.dumps({**_whoami(), "deployment": {}}).encode())
    monkeypatch.setattr(rj, "_http_json", lambda url: (200, {"root_kuri": "blake3://cafe"}))
    dep = _workspace(tmp_path)
    packet = json.loads(open(os.path.join(dep, "join-response.json")).read())
    packet["relay_url"] = "https://relay.example"
    packet["keyring"] = [{"bookUUID": "book-pb", "channel": 11}]
    open(os.path.join(dep, "join-response.json"), "w").write(json.dumps(packet))

    assert rj.main(["--dep", dep, "--index", "https://index.example"]) == 0     # never an exit
    assert "was NOT cached in the vault" in capsys.readouterr().err
    assert ov.read_whoami(root, "mnem-archives", ident) == (None, None)         # nothing half-written
    assert ov.read_deployment(root, "mnem-archives") is not None                # step 4 still landed


def test_a_real_run_does_archive_the_packet_and_splits_the_token(rj, vault, tmp_path, monkeypatch):
    """The counterpart: without --dry-run the archive lands, and the bearer goes to keys/ — not into the
    freely-listable state file. The one chain act is stubbed (the RPC is unreachable by construction, so
    this exercises the relay branch without a relay)."""
    root, ident = vault
    monkeypatch.setattr(rj, "relay_set_principal_channel", lambda *a, **kw: None)
    dep = _workspace(tmp_path)
    packet = json.loads(open(os.path.join(dep, "join-response.json")).read())
    packet["relay_url"] = "https://relay.example"
    open(os.path.join(dep, "join-response.json"), "w").write(json.dumps(packet))
    rj.main(["--dep", dep, "--index", "https://index.example"])
    stored = ov.read_state(root, "mnem-archives", ident, "join-response.json")
    assert stored["relay_token"] == ov.SECRET_PLACEHOLDER
    assert ov.read_relay_token(root, "mnem-archives", ident) == "tok-from-a-dry-run"
    dj = ov.read_deployment(root, "mnem-archives")
    assert dj["index"] == "https://index.example" and dj["media"] == "https://media.example"
    assert "operator_address" not in dj and "principal_book" not in dj   # identity facts stay identity-side


# ---- the UNKNOWN-vs-unset tri-state (Gap 1) --------------------------------------------------------
#
# The live defect: after the principal channel HAD been set, `--dry-run` printed
#   [dry-run] would set_principal_channel(22) via relayer (currently None)
# because `cur` was initialised to None and, on a VPC-internal `ws://10.x` RPC (the NORMAL operator
# posture), never assigned. An operator reads "currently None" as "the channel is not set" and re-submits
# a seat they already hold. These tests pin the DISTINCTION: an unreachable RPC and a genuinely-unset
# channel must not produce the same sentence.


def _reachable_with(monkeypatch, channel_value):
    """Make the RPC probe succeed and `connect(...).principal_channel_of()` answer `channel_value`."""
    import mnembook.client as client
    import mnembook.transport as transport

    class _MC:
        def principal_channel_of(self, _addr):
            return channel_value

        def set_principal_channel(self, **_kw):
            raise AssertionError("no write in a dry run")

    monkeypatch.setattr(transport, "probe_reachable", lambda *a, **kw: True)
    monkeypatch.setattr(client, "connect", lambda *a, **kw: _MC())


def test_dry_run_says_UNKNOWN_when_the_rpc_is_unreachable_not_None(rj, vault, tmp_path, capsys):
    """THE GAP, verbatim. The `rj` fixture stubs `probe_reachable` to False — the live posture, a private
    join RPC. The dry run may not render that as a fact about the channel.

    Mutation this catches: reverting `read_principal_channel` to `cur = None` + printing
    `(currently {cur})` — the report then says `currently None` and the two asserts on UNKNOWN/`not
    "currently None"` both fail."""
    rc = rj.main(["--dep", _workspace(tmp_path), "--dry-run", "--index", "https://index.example"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "would set_principal_channel(11)" in out
    assert "currently UNKNOWN" in out
    assert "currently None" not in out                      # the whole defect, in one assert
    assert "unreachable from here" in out and "relay prepare path" in out


def test_dry_run_says_None_only_when_the_chain_ACTUALLY_answered_unset(rj, vault, tmp_path, monkeypatch,
                                                                       capsys):
    """The other half of the distinction — without this, a fix that just prints UNKNOWN everywhere passes.
    A reachable RPC whose `PrincipalChannelOf` is genuinely empty must still be reported as a NEGATIVE,
    and must NOT be softened into UNKNOWN.

    Mutation this catches: making `read_principal_channel` return UNKNOWN unconditionally (or dropping the
    `cur is None` branch from `describe_current_channel`)."""
    _reachable_with(monkeypatch, None)
    rj.main(["--dep", _workspace(tmp_path), "--dry-run", "--index", "https://index.example"])
    out = capsys.readouterr().out
    assert "the chain answered, and no principal channel is set" in out
    assert "UNKNOWN" not in out
    assert "via rpc" in out                                 # …and it knows the read path was live


def test_dry_run_reports_a_channel_that_is_already_set(rj, vault, tmp_path, monkeypatch, capsys):
    """The third state: a reachable RPC that answers with the very channel being registered is a no-op,
    and must be said as one rather than as "would set"."""
    _reachable_with(monkeypatch, 11)
    rj.main(["--dep", _workspace(tmp_path), "--dry-run", "--index", "https://index.example"])
    out = capsys.readouterr().out
    assert "principal_channel already 11" in out
    assert "would set_principal_channel" not in out


def test_a_failed_chain_read_is_UNKNOWN_not_unset(rj):
    """A socket the probe called reachable can still refuse to answer. Swallowing that into `None` is the
    same defect with a different cause — and worse, it would make the WRITE branch believe the channel is
    unset. `mc` comes back so the caller can fall through to the relay instead of calling a method on None.

    Mutation this catches: `except Exception: return None, None` in `read_principal_channel`."""
    def _boom(*_a, **_kw):
        raise ConnectionRefusedError("connection refused")

    mc, cur = rj.read_principal_channel("ws://10.0.0.3:9944", ADDR, reachable=True, connect=_boom)
    assert mc is None
    assert cur is rj.UNKNOWN and cur is not None
    assert not cur                                          # falsy, so `if cur and …` guards stay right
    assert repr(cur) == "UNKNOWN"                           # an f-string that forgets to branch is honest


def test_an_unreachable_rpc_is_never_even_asked(rj):
    """No socket, no client, and UNKNOWN — the probe result decides whether the read is attempted at all,
    so a private RPC costs nothing and still does not produce a fabricated `None`."""
    def _never(*_a, **_kw):
        raise AssertionError("connect() must not be attempted on an unreachable RPC")

    mc, cur = rj.read_principal_channel("ws://10.0.0.3:9944", ADDR, reachable=False, connect=_never)
    assert (mc, cur) == (None, rj.UNKNOWN)
    assert "unreachable from here" in rj.describe_current_channel(
        cur, rpc_url="ws://10.0.0.3:9944", reachable=False)


def test_the_custodian_pair_check_never_calls_a_blip_a_broken_book(rj, monkeypatch):
    """The SAME class, audited out of the second read in this script: a 5xx / DNS failure used to print
    the identical "DID NOT resolve — ask the custodian" as a real 404, sending the operator to their
    custodian about an index blip — and making a working correspondence pair (the pair whose loss strands
    them) look lost.

    Mutation this catches: collapsing `describe_book_resolution` back to `ok = st == 200 and ...`."""
    import urllib.error
    monkeypatch.setattr(rj, "_http_json", lambda url: (200, {"root_kuri": "blake3://cafe"}))
    assert rj.describe_book_resolution("https://index.example", "book-rb").startswith("✓")

    monkeypatch.setattr(rj, "_http_json", lambda url: (404, {}))
    assert "DID NOT resolve" in rj.describe_book_resolution("https://index.example", "book-rb")

    monkeypatch.setattr(rj, "_http_json", lambda url: (503, {}))
    blip = rj.describe_book_resolution("https://index.example", "book-rb")
    assert "UNKNOWN" in blip and "DID NOT resolve" not in blip

    def _urlerror(_url):
        raise urllib.error.URLError("name resolution failed")

    monkeypatch.setattr(rj, "_http_json", _urlerror)
    down = rj.describe_book_resolution("https://index.example", "book-rb")
    assert "UNKNOWN" in down and "DID NOT resolve" not in down


# ---- the archive's name is the INTAKE's, never a typed one (the `.local` permalink host follows it) -------

INTAKE = "https://intake.example"


@pytest.fixture
def rj_pure():
    """The module alone, for its pure helpers: no substrate-interface needed (main() is not driven)."""
    spec = importlib.util.spec_from_file_location("register_join_pure",
                                                  os.path.join(_REPO, "ops", "register-join.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _intake(*names, status=200):
    """A fake `GET <intake>/` answering the deployments the intake fronts (keyed by name)."""
    seen = []

    def fetch(url):
        seen.append(url)
        return status, {"service": "mnem-intake", "deployments": {n: {"deployment": n} for n in names}}
    fetch.seen = seen
    return fetch


def test_the_name_is_read_from_an_intake_that_fronts_one_archive(rj_pure):
    fetch = _intake("mnem-archives")
    assert rj_pure.name_from_intake(INTAKE, None, fetch=fetch) == "mnem-archives"
    assert fetch.seen == [INTAKE + "/"]


def test_a_typed_name_the_intake_agrees_with_is_kept(rj_pure):
    assert rj_pure.name_from_intake(INTAKE, "b-archive", fetch=_intake("a-archive", "b-archive")) == "b-archive"


def test_a_typed_name_that_disagrees_with_the_intake_refuses_naming_both(rj_pure, capsys):
    with pytest.raises(SystemExit) as e:
        rj_pure.name_from_intake(INTAKE, "typed-by-hand", fetch=_intake("mnem-archives"))
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert "'typed-by-hand'" in err and "'mnem-archives'" in err


def test_an_intake_fronting_several_archives_never_picks_one(rj_pure, capsys):
    with pytest.raises(SystemExit):
        rj_pure.name_from_intake(INTAKE, None, fetch=_intake("a-archive", "b-archive"))
    assert "a-archive" in capsys.readouterr().err


def test_an_intake_that_cannot_be_read_is_not_a_name(rj_pure):
    with pytest.raises(OSError):
        rj_pure.intake_deployments(INTAKE, fetch=_intake("x", status=503))
    with pytest.raises(ValueError):
        rj_pure.intake_deployments(INTAKE, fetch=_intake())


def test_main_refuses_a_typed_deployment_the_intake_disagrees_with_before_binding(rj, vault, monkeypatch,
                                                                                   capsys):
    root, ident = vault
    monkeypatch.setattr(rj, "_http_json", _intake("mnem-archives"))
    with pytest.raises(SystemExit):
        rj.main(["--intake-url", INTAKE, "--deployment", "typed-by-hand", "--dry-run"])
    err = capsys.readouterr().err
    assert "'typed-by-hand'" in err and "'mnem-archives'" in err
    assert ov.read_state(root, "mnem-archives", ident, "join-response.json") is None


def test_main_reads_the_deployment_from_the_intake_when_it_is_not_typed(rj, vault, tmp_path, monkeypatch,
                                                                         capsys):
    """No --deployment: the intake names the archive, and the vault seat under that name is bound."""
    root, ident = vault
    dep = _workspace(tmp_path)
    ov.write_state(root, "mnem-archives", ident, "join-response.json",
                   json.loads(open(os.path.join(dep, "join-response.json")).read()))
    monkeypatch.setattr(rj, "_http_json", _intake("mnem-archives"))
    assert rj.main(["--intake-url", INTAKE, "--dry-run", "--index", "https://index.example"]) == 0
    assert "# vault: mnem-archives / " in capsys.readouterr().err


def test_packet_2_naming_another_archive_refuses_before_any_act(rj, vault, tmp_path, monkeypatch, capsys):
    """The seat's vault folder vs Packet 2's `deployment`: checked BEFORE set_principal_channel, not only
    when the whoami is cached afterwards."""
    root, ident = vault
    dep = _workspace(tmp_path)
    packet = json.loads(open(os.path.join(dep, "join-response.json")).read())
    packet["deployment"] = "some-other-archive"
    ov.write_state(root, "mnem-archives", ident, "join-response.json", packet)
    acted = []
    monkeypatch.setattr(rj, "relay_set_principal_channel", lambda *a, **kw: acted.append(a))
    with pytest.raises(SystemExit):
        rj.main(["--deployment", "mnem-archives", "--index", "https://index.example"])
    err = capsys.readouterr().err
    assert "'mnem-archives'" in err and "'some-other-archive'" in err
    assert acted == []


def test_the_stored_deposit_receipt_checks_the_bound_name(rj, vault, tmp_path, monkeypatch, capsys):
    """No --intake-url, but join-request saved the deposit receipt: its intake is re-read and its name
    checked, so a seat bound under a hand-typed name still cannot register against another archive."""
    root, ident = vault
    dep = _workspace(tmp_path)
    ov.write_state(root, "mnem-archives", ident, "join-response.json",
                   json.loads(open(os.path.join(dep, "join-response.json")).read()))
    ov.write_state(root, "mnem-archives", ident, "intake-receipt.json",
                   {"intake_url": INTAKE, "deployment": "mnem-archives", "uuid": "u-1", "poll_token": "p"})
    fetch = _intake("renamed-archive")
    monkeypatch.setattr(rj, "_http_json", fetch)
    with pytest.raises(SystemExit):
        rj.main(["--deployment", "mnem-archives", "--dry-run", "--index", "https://index.example"])
    assert INTAKE + "/" in fetch.seen
    err = capsys.readouterr().err
    assert "'mnem-archives'" in err and "'renamed-archive'" in err


def test_an_unreachable_stored_intake_is_a_note_not_a_refusal(rj, vault, tmp_path, monkeypatch, capsys):
    root, ident = vault
    dep = _workspace(tmp_path)
    ov.write_state(root, "mnem-archives", ident, "join-response.json",
                   json.loads(open(os.path.join(dep, "join-response.json")).read()))
    ov.write_state(root, "mnem-archives", ident, "intake-receipt.json",
                   {"intake_url": INTAKE, "deployment": "mnem-archives", "uuid": "u-1", "poll_token": "p"})

    def down(url):
        raise OSError("connection refused")
    monkeypatch.setattr(rj, "_http_json", down)
    assert rj.main(["--deployment", "mnem-archives", "--dry-run", "--index", "https://index.example"]) == 0
    assert "could not re-read the archive's name from the intake" in capsys.readouterr().err


def test_a_DEP_run_checks_packet_2_against_the_intake(rj, vault, tmp_path, monkeypatch, capsys):
    """A legacy workspace run takes its name from Packet 2; an intake naming another archive refuses."""
    monkeypatch.setattr(rj, "_http_json", _intake("renamed-archive"))
    with pytest.raises(SystemExit):
        rj.main(["--dep", _workspace(tmp_path), "--intake-url", INTAKE, "--dry-run",
                 "--index", "https://index.example"])
    err = capsys.readouterr().err
    assert "'mnem-archives'" in err and "'renamed-archive'" in err


@pytest.mark.parametrize("body", [["mnem-archives"], "<html>proxy login</html>", {"service": "something-else"},
                                  {"deployments": ["mnem-archives"]}])
def test_an_intake_answering_200_with_no_discovery_object_is_refused_clearly(rj_pure, body):
    """A list, a proxy page decoded as a string, or an object with no deployments map: never an
    AttributeError, never a guessed name."""
    with pytest.raises(ValueError, match="discovery object"):
        rj_pure.intake_deployments(INTAKE, fetch=lambda url: (200, body))


def test_a_slug_rename_names_what_to_do_not_a_folder_that_does_not_exist(rj, vault, capsys):
    """The seat was joined as `mnem-archives`; the intake now says `renamed-archive`, which the vault has no
    folder for. The remedy must not be `--deployment renamed-archive`."""
    root, _ident = vault
    with pytest.raises(SystemExit):
        rj.check_archive_name("mnem-archives", intake_url=INTAKE, fetch=_intake("renamed-archive"),
                              vault_root=root)
    err = capsys.readouterr().err
    assert "no 'renamed-archive' folder" in err and "join-request.py --intake-url" in err
    assert "re-run with --deployment 'renamed-archive'" not in err


def test_when_the_vault_holds_the_current_name_the_remedy_is_to_bind_it(rj, vault, capsys):
    root, _ident = vault
    ov.init_identity(root, "renamed-archive", label="operator2", ss58="5FHneW2222222222222222222222222222222222222222",
                     enc_public_hex="ab" * 32)
    with pytest.raises(SystemExit):
        rj.check_archive_name("mnem-archives", packet="renamed-archive", vault_root=root)
    assert "re-run with --deployment 'renamed-archive'" in capsys.readouterr().err
