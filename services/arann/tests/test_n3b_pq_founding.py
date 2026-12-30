"""Post-quantum build plan N3b: arann founds its custodian born post-quantum native.

The custodian gets a PQ seed (its own child phrase of the root), the born-native marker, and an escrow built with
`EscrowConfig.from_pq_seed`, so the founding's home grant is v2 and there is no v1 home grant. Its vault seat's
encryption keys come from the PQ seed; recovery drills it from the PQ words. No key is bound on chain (D-c)."""
import json
from pathlib import Path

import pytest

from arann import found as fnd

ROOT = " ".join(["abandon"] * 23 + ["art"])           # a public BIP-39 test vector, 24 words: never a real key
ROOT12 = "bottom drive obey lake curtain smoke basket hold race lonely fit walk"   # Substrate's public dev phrase


class Stop(Exception):
    pass


@pytest.fixture(autouse=True)
def _own_key_vault(tmp_path, monkeypatch):
    """write_vaults deposits into the KEY vault ($MNEM_VAULT, default ~/mnem): every test here gets its own."""
    monkeypatch.setenv("MNEM_VAULT", str(tmp_path / "key-vault"))


def _cust_kp():
    from substrateinterface import Keypair
    return Keypair.create_from_mnemonic(fnd.child_phrase(ROOT, "custodian"), ss58_format=42)


def test_the_pq_phrase_is_its_own_deterministic_child():
    from substrateinterface import Keypair
    pq = fnd.pq_phrase(ROOT)
    assert pq == fnd.pq_phrase("  " + ROOT + "\n")                       # the root re-derives it
    assert Keypair.validate_mnemonic(pq) and len(pq.split()) == 24
    assert pq != fnd.child_phrase(ROOT, "custodian")                      # never the account's own words


def _founding_escrow(tmp_path, monkeypatch):
    """Run `found` up to the stack build and return the escrow it would found with."""
    import bootstrap.stack as stack
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://127.0.0.1:4443")
    monkeypatch.setattr(fnd, "preflight_vault", lambda v: str(tmp_path / "vault"))
    monkeypatch.setattr(fnd, "_ensure_bucket", lambda name: None)
    seen = {}

    def build_stack(cfg, **kw):
        seen.update(kw)
        raise Stop
    monkeypatch.setattr(stack, "build_stack", build_stack)
    with pytest.raises(Stop):
        fnd.found(deployment="home", data=tmp_path, rpc_ws="ws://x", genesis="0x1", phrase=ROOT,
                  chain_client=object())
    return seen["escrow"]


def test_an_arann_founded_archive_has_no_v1_home_grant(tmp_path, monkeypatch):
    from content.escrow import (EscrowConfig, holds_v2_grant, open_home_key, recovery_hybrid_public_from_pq_seed,
                                recovery_keypair_from_pq_seed, recovery_public_from_seed, seed_of)
    escrow = _founding_escrow(tmp_path, monkeypatch)
    cust = _cust_kp()
    assert escrow.custodian == cust.ss58_address
    assert escrow.recovery_hybrid_public == recovery_hybrid_public_from_pq_seed(fnd.pq_phrase(ROOT))

    home_key = bytes(range(32))
    grant = escrow.home_grant_yobj("home-book", home_key)
    assert holds_v2_grant(grant)
    schemes = grant.get("schemes") or {}
    assert schemes and set(schemes.values()) == {"x25519+ml-kem-1024/v2"}
    # the account seed's (v1) recovery key holds no grant at all
    assert recovery_public_from_seed(seed_of(cust)).hex() not in json.dumps(grant)
    # the PQ words alone open it
    priv, pub = recovery_keypair_from_pq_seed(fnd.pq_phrase(ROOT))
    assert open_home_key(grant, priv, pub) == home_key
    # and the founding's escrow is never the old account-seed one
    assert escrow.recovery_public != EscrowConfig.from_signer(cust).recovery_public


def test_the_founding_records_the_born_native_marker_before_the_chain_is_touched(tmp_path, monkeypatch):
    _founding_escrow(tmp_path, monkeypatch)
    assert not (tmp_path / "founding.json").exists()         # stopped before any extrinsic: nothing recorded


def test_the_vault_seat_is_born_native_with_pq_keys(tmp_path):
    from content import operator_vault as ov
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
    root = ov.init_vault(str(tmp_path / "vault"))
    keyring = tmp_path / "home-custodian-keyring.json"
    keyring.write_text(json.dumps({"keys": {}}))
    cust = _cust_kp()
    pq = fnd.pq_phrase(ROOT)
    ident = fnd.write_vaults(deployment="home", genesis="0x1", rpc_ws="ws://x",
                             cust_words=fnd.child_phrase(ROOT, "custodian"), cust_kp=cust, keyring_path=keyring,
                             books={"inv_book_uuid": "inv", "inv_cid": 3, "req_book_uuid": "req", "req_cid": 4},
                             operator_vault=root, pq_words=pq, pq_native_since="2026-12-18T00:00:00+00:00")
    assert ov.is_pq_native(ov.read_identity(root, "home", ident))
    keys = ov.read_join_keys(root, "home", ident)
    assert keys["enc_public_hex"] == derive_pq_identity(pq).x25519_public.hex()
    assert keys["enc_derivation"] == ENC_DERIVATION_PQ_SEED
    assert " ".join(ov.read_pq_words(root, "home", ident)["pq_mnemonic"].split()) == pq
    # a re-run (a repair, a move) with the same words leaves them; different words are refused
    fnd.write_vaults(deployment="home", genesis="0x1", rpc_ws="ws://x",
                     cust_words=fnd.child_phrase(ROOT, "custodian"), cust_kp=cust, keyring_path=keyring,
                     books={"inv_book_uuid": "inv", "inv_cid": 3, "req_book_uuid": "req", "req_cid": 4},
                     operator_vault=root, merge=True, pq_words=pq, pq_native_since="2026-12-18T00:00:00+00:00")
    with pytest.raises(fnd.FoundError, match="DIFFERENT PQ words"):
        fnd.write_vaults(deployment="home", genesis="0x1", rpc_ws="ws://x",
                         cust_words=fnd.child_phrase(ROOT, "custodian"), cust_kp=cust, keyring_path=keyring,
                         books={"inv_book_uuid": "inv", "inv_cid": 3, "req_book_uuid": "req", "req_cid": 4},
                         operator_vault=root, merge=True, pq_words=fnd.child_phrase(ROOT, "other"),
                         pq_native_since="2026-12-18T00:00:00+00:00")


def test_a_pq_native_seat_is_never_written_without_its_pq_words(tmp_path, monkeypatch):
    monkeypatch.setattr(fnd, "write_vaults", lambda **kw: pytest.fail("wrote a seat without PQ words"))
    places = fnd.Places(tmp_path)
    record = {"deployment": "home", "genesis": "0x1", "rpc": "ws://x", "keyring": str(tmp_path / "k.json"),
              "books": {"custodian": {"req_cid": 4}}, "pq_native_since": "2026-12-18T00:00:00+00:00"}
    places.save(record)
    with pytest.raises(fnd.FoundError, match="post-quantum native"):
        fnd.finish_vault(places, record, cust_words="w", cust_kp=None, vault_root=str(tmp_path / "v"))


def test_repair_rederives_the_pq_words_for_a_pq_native_archive(tmp_path, monkeypatch):
    cust = _cust_kp()
    places = fnd.Places(tmp_path)
    places.save({"deployment": "home", "custodian_addr": cust.ss58_address, "keyring": str(tmp_path / "k.json"),
                 "books": {"custodian": {"req_cid": 4}}, "pq_native_since": "2026-12-18T00:00:00+00:00"})
    monkeypatch.setattr(fnd, "preflight_vault", lambda root: str(tmp_path / "vault"))
    seen = {}
    monkeypatch.setattr(fnd, "finish_vault", lambda places, record, **kw: seen.update(kw) or "custodian--x")
    assert fnd.repair_vault(data=tmp_path, phrase=ROOT) == "custodian--x"
    assert seen["pq_words"] == fnd.pq_phrase(ROOT)


def _capture_drill(monkeypatch):
    import importlib.util
    seen = {}

    class FakeDrill:
        @staticmethod
        def main(argv, stdin):
            seen["argv"], seen["words"] = argv, stdin.read().strip()
            return 1

    monkeypatch.setattr(importlib.util, "module_from_spec", lambda spec: FakeDrill)
    monkeypatch.setattr(type(importlib.util.spec_from_file_location("x", __file__).loader), "exec_module",
                        lambda self, mod: None)
    return seen


def test_recovery_is_drilled_from_the_pq_words_and_requires_v2(tmp_path, monkeypatch):
    seen = _capture_drill(monkeypatch)
    fnd.recovery_check(phrase=ROOT, rpc_ws="ws://x", store="/s", keyring=tmp_path / "k.json",
                       custodian="5Cust", pq_native=True)
    assert seen["words"] == fnd.pq_phrase(ROOT)
    assert seen["argv"][-3:] == ["--pq-words", "--custodian", "5Cust"]


def test_an_older_founding_is_still_drilled_from_its_account_words(tmp_path, monkeypatch):
    seen = _capture_drill(monkeypatch)
    fnd.recovery_check(phrase=ROOT, rpc_ws="ws://x", store="/s", keyring=tmp_path / "k.json")
    assert seen["words"] == fnd.child_phrase(ROOT, "custodian")
    assert "--pq-words" not in seen["argv"]


def test_a_move_opens_the_escrow_with_the_pq_words(tmp_path, monkeypatch):
    from arann import newside
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://127.0.0.1:4443")
    seen = {}

    def drill(argv, words):
        seen["argv"], seen["words"] = argv, words
        return 1, "no report"
    record = {"rpc": "ws://x", "store": "gs://b", "custodian_addr": "5Cust",
              "pq_native_since": "2026-12-18T00:00:00+00:00"}
    with pytest.raises(newside.NewSideError):
        newside._open_all(record, fnd.pq_phrase(ROOT), tmp_path / "ring.json", exports={}, drill=drill)
    assert seen["argv"][-3:] == ["--pq-words", "--custodian", "5Cust"]
    assert seen["words"] == fnd.pq_phrase(ROOT)


def test_launch_gives_the_toolbox_and_processor_the_pq_escrow(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from arann import launch
    from content import operator_vault as ov
    from content.escrow import recovery_hybrid_public_from_pq_seed
    cust = _cust_kp()
    rec = {"vault_identity": "custodian--x", "operator_vault": str(tmp_path), "custodian_addr": cust.ss58_address,
           "pq_native_since": "2026-12-18T00:00:00+00:00"}
    m = SimpleNamespace(data=tmp_path, deployment="home")
    monkeypatch.setattr(launch, "founding_record", lambda data: rec)
    monkeypatch.setattr(launch, "custodian_mnemonic", lambda m: fnd.child_phrase(ROOT, "custodian"))
    monkeypatch.setattr(ov, "read_pq_words", lambda root, dep, ident: {"pq_mnemonic": fnd.pq_phrase(ROOT)})
    hybrid = recovery_hybrid_public_from_pq_seed(fnd.pq_phrase(ROOT)).hex()
    assert launch._secret(m, "custodian-recovery-hybrid-public") == hybrid
    assert launch._secret(m, "custodian-recovery-public") == hybrid[:64]
    assert launch._secret(m, "custodian-pq-words") == fnd.pq_phrase(ROOT)
    assert launch._secret(m, "custodian-pq-native-since") == rec["pq_native_since"]
    # a post-quantum founding whose seat lost its PQ words is refused, never a v1 escrow
    monkeypatch.setattr(ov, "read_pq_words", lambda root, dep, ident: None)
    with pytest.raises(launch.LaunchError, match="holds no PQ words"):
        launch._secret(m, "custodian-recovery-public")


def test_an_older_founding_launches_with_empty_pq_wiring(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from arann import launch
    from content.escrow import recovery_public_from_seed, seed_of
    cust = _cust_kp()
    m = SimpleNamespace(data=tmp_path, deployment="home")
    monkeypatch.setattr(launch, "founding_record", lambda data: {"custodian_addr": cust.ss58_address})
    monkeypatch.setattr(launch, "custodian_mnemonic", lambda m: fnd.child_phrase(ROOT, "custodian"))
    assert launch._secret(m, "custodian-recovery-hybrid-public") == ""
    assert launch._secret(m, "custodian-pq-words") == ""
    assert launch._secret(m, "custodian-pq-native-since") == ""
    assert launch._secret(m, "custodian-recovery-public") == recovery_public_from_seed(seed_of(cust)).hex()


# ---- F: a 24-word root only, and only the FIRST PQ seed comes from it ------------------------------------------

def test_a_born_native_founding_refuses_a_12_word_root_before_touching_anything(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://127.0.0.1:4443")
    monkeypatch.setattr(fnd, "preflight_vault", lambda v: pytest.fail("the vault was touched"))
    with pytest.raises(fnd.FoundError, match="24-word root"):
        fnd.found(deployment="home", data=tmp_path, rpc_ws="ws://x", genesis="0x1", phrase=ROOT12,
                  chain_client=object())
    assert not (tmp_path / "founding-started.json").exists()
    with pytest.raises(fnd.FoundError, match="24-word root"):
        fnd.pq_phrase(ROOT12)


def _seat_with(tmp_path, words):
    from content import operator_vault as ov
    root = ov.init_vault(str(tmp_path / "vault"))
    cust = _cust_kp()
    keyring = tmp_path / "home-custodian-keyring.json"
    keyring.write_text(json.dumps({"keys": {}}))
    ident = fnd.write_vaults(deployment="home", genesis="0x1", rpc_ws="ws://x",
                             cust_words=fnd.child_phrase(ROOT, "custodian"), cust_kp=cust, keyring_path=keyring,
                             books={"inv_book_uuid": "inv", "inv_cid": 3, "req_book_uuid": "req", "req_cid": 4},
                             operator_vault=root, pq_words=words, pq_native_since="2026-12-18T00:00:00+00:00")
    return {"deployment": "home", "vault_identity": ident, "operator_vault": root, "custodian_addr": cust.ss58_address,
            "keyring": str(keyring), "books": {"custodian": {"req_cid": 4}},
            "pq_native_since": "2026-12-18T00:00:00+00:00"}


def test_the_first_seed_is_given_while_the_seat_still_holds_it(tmp_path):
    record = _seat_with(tmp_path, fnd.pq_phrase(ROOT))
    assert fnd.first_pq_seed(record, ROOT) == fnd.pq_phrase(ROOT)
    assert fnd.first_pq_seed({"deployment": "home"}, ROOT) == fnd.pq_phrase(ROOT)     # no seat here (a move)


def test_after_a_rotation_repair_and_recovery_refuse_rather_than_use_the_retired_seed(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    from arann import cli
    rotated = fnd.child_phrase(ROOT, "a-rotated-seed-stands-in")     # any seed the root does not give as custodian-pq
    record = _seat_with(tmp_path, rotated)
    with pytest.raises(fnd.FoundError, match="rotated"):
        fnd.first_pq_seed(record, ROOT)
    places = fnd.Places(tmp_path)
    places.save(record)
    monkeypatch.setattr(fnd, "preflight_vault", lambda root: record["operator_vault"])
    monkeypatch.setattr(fnd, "finish_vault", lambda *a, **k: pytest.fail("wrote a seat with a retired seed"))
    with pytest.raises(fnd.FoundError, match="rotated"):
        fnd.repair_vault(data=tmp_path, phrase=ROOT)
    monkeypatch.setattr(fnd, "recovery_check", lambda **kw: pytest.fail("drilled with a retired seed"))
    monkeypatch.setattr(cli, "_ours_and_running", lambda m, tries=1: None)
    m = SimpleNamespace(data=tmp_path, deployment="home", exports={})
    assert cli._recover(m, ROOT) == 1
    assert "rotated" in capsys.readouterr().err


def _found_through(tmp_path, monkeypatch):
    """Run `found` end to end over fakes (no chain, no store): returns what reached finish_vault."""
    import bootstrap.founding as founding
    import bootstrap.stack as stack
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://127.0.0.1:4443")
    monkeypatch.setattr(fnd, "preflight_vault", lambda v: str(tmp_path / "vault"))
    monkeypatch.setattr(fnd, "_ensure_bucket", lambda name: None)
    monkeypatch.setattr(fnd, "drop_placeholder", lambda paths, placeholder: None)
    fake_stack = type("S", (), {"mnembook": type("M", (), {"principal_channel_of": lambda self, a: None})(),
                                "escrow_pending": []})()
    monkeypatch.setattr(stack, "build_stack", lambda cfg, **kw: fake_stack)
    books = {"inv_cid": 3, "inv_book_uuid": "inv", "req_cid": 4, "req_book_uuid": "req"}
    monkeypatch.setattr(founding, "found_deployment", lambda st, **kw: {"sudo": books, "custodian": books})
    seen = {}
    monkeypatch.setattr(fnd, "write_vaults", lambda **kw: seen.update(kw) or "custodian--x")
    monkeypatch.setattr(fnd, "write_watchlist", lambda *a, **k: None)
    monkeypatch.setattr(fnd, "finish_directory", lambda **kw: {})      # the stand-in chain makes no books (test_local_directory)
    fnd.found(deployment="home", data=tmp_path, rpc_ws="ws://x", genesis="0x1", phrase=ROOT, chain_client=object())
    return seen


def test_the_founding_records_the_marker_and_writes_a_pq_seat(tmp_path, monkeypatch):
    seen = _found_through(tmp_path, monkeypatch)
    record = fnd.Places(tmp_path).record()
    assert record["pq_native_since"] and seen["pq_native_since"] == record["pq_native_since"]
    assert seen["pq_words"] == fnd.pq_phrase(ROOT)


def test_a_pq_seed_without_the_marker_is_refused_never_an_account_seed_seat(tmp_path, monkeypatch):
    monkeypatch.setattr(fnd, "write_vaults", lambda **kw: pytest.fail("wrote an account-seed seat"))
    places = fnd.Places(tmp_path)
    record = {"deployment": "home", "genesis": "0x1", "rpc": "ws://x", "keyring": str(tmp_path / "k.json"),
              "books": {"custodian": {"req_cid": 4}}}                        # no pq_native_since (mutant M40)
    places.save(record)
    with pytest.raises(fnd.FoundError, match="born-native marker"):
        fnd.finish_vault(places, record, cust_words="w", cust_kp=None, vault_root=str(tmp_path / "v"),
                         pq_words=fnd.pq_phrase(ROOT))


def test_the_manifest_wires_the_pq_escrow_to_the_toolbox_and_the_processor():
    import yaml
    from importlib import resources

    from arann.manifest import parse
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    m = parse(raw, deployment="home", data=Path("/tmp/arann-test-data"), tools_dir=Path("/tmp/arann-test-tools"))
    tb = m.service("toolbox").env
    assert tb["TOOLBOX_RECOVERY_HYBRID_PUBLIC"] == "{secret:custodian-recovery-hybrid-public}"
    assert not any("pq-words" in v for v in tb.values())                 # the toolbox gets public keys only
    proc = m.service("processor").env
    assert proc["MNEM_OPERATOR_PQ_WORDS"] == "{secret:custodian-pq-words}"
    assert proc["MNEM_OPERATOR_PQ_NATIVE_SINCE"] == "{secret:custodian-pq-native-since}"


# ---- N3b review gate: the move's escrow words (`newside.rekey`) ---------------------------------------------------
#
# A move re-derives everything on the new machine from the root words. For a born-native archive the escrow (the
# book keyring) opens with the custodian's PQ words, which only the FIRST PQ seed can be re-derived from the root;
# an older archive opens it with the custodian's account (child) words. Pinned end to end through `rekey`, with the
# chain, keystore, vault-keyring sync and drill as stand-ins.

def _move_here(tmp_path, monkeypatch, *, pq_native, seat=None):
    """A new side whose founding record is adopted; returns (data, what the drill and the seat step were given)."""
    from arann import joinnode, newside
    from arann.keys import derive
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://127.0.0.1:4443")
    data = tmp_path / "data"
    data.mkdir()
    record = dict(seat or {})
    record.update({"deployment": "home", "genesis": "0x1", "rpc": "ws://x", "store": "gs://test-home-content",
                   "sudo_addr": derive(ROOT).sudo_address, "custodian_addr": _cust_kp().ss58_address,
                   "keyring": str(tmp_path / "keys" / "home-custodian-keyring.json"),
                   "books": {"custodian": {"req_cid": 4}}})
    if pq_native:
        record["pq_native_since"] = "2026-12-18T00:00:00+00:00"
    else:
        record.pop("pq_native_since", None)
    fnd.Places(data).save(record)
    seen = {"drill": [], "seat": []}

    def drill(argv, words):
        seen["drill"].append((argv, words))
        dest = Path(argv[argv.index("--write-keyring") + 1])
        dest.write_text(json.dumps({"keys": {"book-a": "00" * 32}}))
        return 0, json.dumps({"ok": True, "channels": [{"channel": 4, "opens": True}]})

    def finish_vault(places, rec, **kw):
        seen["seat"].append(kw)
        rec = places.record()
        rec.update({"vault_identity": "custodian--x", "operator_vault": kw["vault_root"]})
        places.save(rec)
        return "custodian--x"

    monkeypatch.setattr(joinnode, "write_keystore", lambda root, **kw: {"node": kw["node"], "validator": "5Val"})
    monkeypatch.setattr(fnd, "preflight_vault", lambda root: str(tmp_path / "vault"))
    monkeypatch.setattr(fnd, "finish_vault", finish_vault)
    monkeypatch.setattr(newside, "_sync_vault_keyrings", lambda record, ident, root: [])
    return data, seen, drill


def _rekey(data, drill):
    from arann import newside
    from arann.keys import derive
    return newside.rekey(data=data, exports={}, phrase=ROOT, node=2, validators=["5Old"],
                         chain_sudo=derive(ROOT).sudo_address, tick_url="http://127.0.0.1:1/tick", drill=drill,
                         say=lambda _s: None)


def test_a_move_of_a_born_native_archive_opens_the_escrow_and_writes_the_seat_with_the_pq_words(tmp_path, monkeypatch):
    data, seen, drill = _move_here(tmp_path, monkeypatch, pq_native=True)
    _rekey(data, drill)
    ((argv, words),) = seen["drill"]
    assert words == fnd.pq_phrase(ROOT)                                   # the PQ words, never the account words
    assert words != fnd.child_phrase(ROOT, "custodian")
    assert argv[-3:] == ["--pq-words", "--custodian", _cust_kp().ss58_address]
    (seat,) = seen["seat"]
    assert seat["pq_words"] == fnd.pq_phrase(ROOT) and seat["merge"] is True
    assert seat["cust_words"] == fnd.child_phrase(ROOT, "custodian")      # the account words sign, as founding


def test_a_move_of_an_older_archive_opens_the_escrow_with_the_account_words(tmp_path, monkeypatch):
    data, seen, drill = _move_here(tmp_path, monkeypatch, pq_native=False)
    _rekey(data, drill)
    ((argv, words),) = seen["drill"]
    assert words == fnd.child_phrase(ROOT, "custodian") and "--pq-words" not in argv
    (seat,) = seen["seat"]
    assert seat["pq_words"] is None


def test_a_move_onto_a_seat_with_a_rotated_pq_seed_is_refused_before_the_escrow_or_the_seat(tmp_path, monkeypatch):
    """The root re-derives only the FIRST PQ seed: on a machine whose seat holds a rotated one, the move must not
    open the escrow (or write the seat) with the retired seed."""
    seat = _seat_with(tmp_path, fnd.child_phrase(ROOT, "a-rotated-seed-stands-in"))
    data, seen, drill = _move_here(tmp_path, monkeypatch, pq_native=True, seat=seat)
    with pytest.raises(fnd.FoundError, match="rotated"):
        _rekey(data, drill)
    assert seen["drill"] == [] and seen["seat"] == []
    assert not (tmp_path / "keys" / "home-custodian-keyring.json").exists()          # no keyring was rebuilt either


# ---- N3b review gate: a vault seat holds BOTH the PQ words and the born-native marker, or NEITHER ----------------

def _write_seat(tmp_path, **pq):
    from content import operator_vault as ov
    root = ov.init_vault(str(tmp_path / "vault"))
    keyring = tmp_path / "home-custodian-keyring.json"
    keyring.write_text(json.dumps({"keys": {}}))
    ident = fnd.write_vaults(deployment="home", genesis="0x1", rpc_ws="ws://x",
                             cust_words=fnd.child_phrase(ROOT, "custodian"), cust_kp=_cust_kp(), keyring_path=keyring,
                             books={"inv_book_uuid": "inv", "inv_cid": 3, "req_book_uuid": "req", "req_cid": 4},
                             operator_vault=root, **pq)
    return root, ident


@pytest.mark.parametrize("pq", [
    {"pq_words": fnd.pq_phrase(ROOT)},                                     # the words without the marker
    {"pq_native_since": "2026-12-18T00:00:00+00:00"},                      # the marker without the words
    {"pq_words": fnd.pq_phrase(ROOT), "pq_native_since": ""},
    {"pq_words": "", "pq_native_since": "2026-12-18T00:00:00+00:00"},
])
def test_a_vault_seat_with_only_one_of_pq_words_and_marker_is_refused_and_nothing_is_written(tmp_path, pq):
    from content import operator_vault as ov
    with pytest.raises(fnd.FoundError, match="needs both its PQ words and its born-native marker"):
        _write_seat(tmp_path, **pq)
    assert ov.list_identities(str(tmp_path / "vault"), "home") == []          # no seat in the operator vault
    kv = tmp_path / "key-vault"
    assert not kv.exists() or not any(p.is_file() for p in kv.rglob("*"))   # the key vault got nothing either


def test_a_vault_seat_with_both_is_born_native_and_with_neither_is_an_account_seed_seat(tmp_path, monkeypatch):
    from content import operator_vault as ov
    from content.keywrap import ENC_DERIVATION
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED
    monkeypatch.setenv("MNEM_VAULT", str(tmp_path / "both" / "key-vault"))
    root, ident = _write_seat(tmp_path / "both", pq_words=fnd.pq_phrase(ROOT),
                              pq_native_since="2026-12-18T00:00:00+00:00")
    assert ov.is_pq_native(ov.read_identity(root, "home", ident))
    assert ov.read_join_keys(root, "home", ident)["enc_derivation"] == ENC_DERIVATION_PQ_SEED
    monkeypatch.setenv("MNEM_VAULT", str(tmp_path / "neither" / "key-vault"))
    root, ident = _write_seat(tmp_path / "neither")
    assert not ov.is_pq_native(ov.read_identity(root, "home", ident))
    assert ov.read_join_keys(root, "home", ident)["enc_derivation"] == ENC_DERIVATION
    assert ov.read_pq_words(root, "home", ident) is None
