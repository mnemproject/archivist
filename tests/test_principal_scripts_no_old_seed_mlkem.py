"""Decision D12 (reason corrected in design PD1, revision 7): an ML-KEM key must come ONLY from the separate 24-word
PQ seed, never from the account's own sr25519 mini secret (`hkdf-sha256(sr25519-mini-secret)/mnem-enc-mlkem1024/v1`).
Not because a quantum attacker could derive that mini secret from the public key: Shor's algorithm recovers the
sr25519 secret SCALAR, not the mini secret that is hashed to produce it. The reasons are ENTROPY (an account minted
before 2026-12-05 has 12 words, 128 bits, which caps any key derived from it near NIST level 1; the PQ seed is always
24 words) and KEY SEPARATION (signing and encryption from different secrets, and an encryption identity that can
rotate without moving the account). So no own-seed entry is published.

`ops/seed-principal.py` and `ops/register-mailbox.py` used to publish exactly that entry in the principal's
`enc_keys[]`, and `keydelivery.deliver_key(hybrid=True)` accepts it, so v2 grants were being sealed to it. These
tests pin the fix: the principal each script prints carries the classical X25519 `enc_key` as before and NO
`enc_keys[]` (ML-KEM / hybrid) entry, and a grant to it falls back to v1.

Build plan N2 adds the other half: an identity MINTED post-quantum native (the born-native marker) publishes its
PQ-seed `enc_key` and ONE `enc_keys[]` entry from its PQ seed, keyed on the marker and never on whether PQ words
exist (a bound operator identity holds PQ words and must publish exactly what it did before).

Every key here is a throwaway built from a fresh random mnemonic in a temp dir; no real key is read."""
import importlib.util
import json
import os
import re
import uuid

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

pytest.importorskip("substrateinterface")

from substrateinterface import Keypair  # noqa: E402

from content import keydelivery, keygrants  # noqa: E402
from content.keywrap import (ENC_DERIVATION_MLKEM, ENC_KEY_SCHEME_HYBRID, WRAP_SCHEME_V2,  # noqa: E402
                             derive_recipient_keypair, hybrid_enc_key_entry)
from content.principal import build_principal, _claim_msg, verify_principal  # noqa: E402

SCRIPTS = {"seed-principal": ["--name", "throwaway"],
           "register-mailbox": ["--inbox-book", "00000000-0000-4000-8000-000000000001"]}


def _load(stem):
    spec = importlib.util.spec_from_file_location(f"{stem.replace('-', '_')}_no_old_seed_mlkem",
                                                  os.path.join(_REPO, "ops", f"{stem}.py"))  # ship-closure: optional (one of the two shipped ops scripts named in SCRIPTS above)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _verify(addr, msg, sig_hex):
    try:
        return Keypair(ss58_address=addr).verify(msg, bytes.fromhex(sig_hex))
    except Exception:
        return False


@pytest.fixture
def throwaway(tmp_path):
    """A random identity whose enc key IS derived from its seed, so the old code path would publish a hybrid entry."""
    mnemonic = Keypair.generate_mnemonic()
    kp = Keypair.create_from_mnemonic(mnemonic, ss58_format=42)
    seed = bytes(kp.seed_hex)
    enc_priv, enc_pub = derive_recipient_keypair(seed)
    keyfile = tmp_path / "join-keys.json"
    keyfile.write_text(json.dumps({"sr25519_mnemonic": mnemonic, "sr25519_address": kp.ss58_address,
                                   "enc_public_hex": enc_pub.hex()}))
    return {"keyfile": str(keyfile), "address": kp.ss58_address, "kp": kp, "seed": seed,
            "enc_pub": enc_pub, "enc_priv": enc_priv}


def _run(stem, throwaway, capsys):
    mod = _load(stem)
    assert mod.main(["--keyfile", throwaway["keyfile"]] + SCRIPTS[stem]) == 0
    out = capsys.readouterr().out
    return json.loads(out[out.index("{"):out.rindex("}") + 1])


def test_the_throwaway_would_have_published_an_old_seed_entry(throwaway):
    """Precondition: the old code's call succeeds for this identity, so the tests below are meaningful."""
    entry = hybrid_enc_key_entry(throwaway["seed"], enc_key_hex=throwaway["enc_pub"].hex())
    assert entry["scheme"] == ENC_KEY_SCHEME_HYBRID and entry["derivation"] == ENC_DERIVATION_MLKEM


@pytest.mark.parametrize("stem", sorted(SCRIPTS))
def test_the_script_publishes_the_classical_enc_key_and_no_mlkem_entry(stem, throwaway, capsys):
    principal = _run(stem, throwaway, capsys)
    assert principal["enc_key"] == throwaway["enc_pub"].hex()          # the classical X25519 entry, as before
    assert "enc_keys" not in principal                                   # no ML-KEM / hybrid entry at all
    assert "mlkem" not in json.dumps(principal).lower()
    assert verify_principal(principal, verify=_verify)
    if stem == "register-mailbox":
        assert principal["mailbox"]["inbox_book_uuid"] == SCRIPTS[stem][1]


@pytest.mark.parametrize("stem", sorted(SCRIPTS))
def test_a_hybrid_delivery_to_the_scripts_principal_falls_back_to_v1(stem, throwaway, capsys):
    principal = _run(stem, throwaway, capsys)
    book = str(uuid.uuid4())
    content_key = os.urandom(32)
    assert keydelivery.deliverable_hybrid_key(principal, throwaway["address"], verify=_verify) is None
    grants = keydelivery.deliver_key(book, content_key, principal, throwaway["address"], verify=_verify,
                                     hybrid=True)
    assert keygrants.scheme_for(grants, throwaway["enc_pub"]) != WRAP_SCHEME_V2
    assert not (grants.get("schemes") or {})
    assert keygrants.unwrap_content_key(grants, throwaway["enc_priv"], throwaway["enc_pub"]) == content_key


def test_no_ops_script_publishes_an_old_seed_mlkem_entry():
    """No publish path in ops/ derives the ML-KEM entry from the account seed."""
    hits = []
    for name in sorted(os.listdir(os.path.join(_REPO, "ops"))):
        if name.endswith(".py"):
            text = open(os.path.join(_REPO, "ops", name), encoding="utf-8").read()  # ship-closure: optional (each file listed from this repo's own ops folder)
            if re.search(r"\bhybrid_enc_key_entry\b|\bderive_recipient_keypair_v2\b", text):
                hits.append(name)
    assert hits == []


def test_a_record_already_carrying_an_old_seed_entry_is_left_as_it_is(throwaway):
    """This change stops NEW publications only. A principal already filed with an old-seed entry is not rewritten
    or stripped by anything here (a separate cleanup row handles those), and the library still reads it."""
    kp, pid = throwaway["kp"], throwaway["address"]
    entry = hybrid_enc_key_entry(throwaway["seed"], enc_key_hex=throwaway["enc_pub"].hex())
    principal = build_principal(pid, "person", {kp.ss58_address: (kp.sign(_claim_msg(pid)).hex(), "control")},
                                algo="sr25519", enc_key=throwaway["enc_pub"].hex(), enc_keys=[entry])
    before = json.dumps(principal, sort_keys=True)
    assert keydelivery.deliverable_hybrid_key(principal, pid, verify=_verify) == bytes.fromhex(entry["key"])
    keydelivery.deliver_key(str(uuid.uuid4()), os.urandom(32), principal, pid, verify=_verify, hybrid=True)
    assert json.dumps(principal, sort_keys=True) == before
    assert principal["enc_keys"] == [entry]


# ---- build plan N2: a BORN-NATIVE identity publishes its PQ-seed entry; nothing else changes ------------------

from mnem_core.keydelivery import KeyDeliveryError  # noqa: E402
from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, bundle_from_pq_seed, derive_pq_identity  # noqa: E402

_PQ_LABEL = ENC_DERIVATION_PQ_SEED


def _pq_identity(tmp_path, *, marker_in_keys=True, vault_record=False, words_file=True, sub="ident"):
    """A random throwaway identity minted the PQ-native way (its enc pair from a separate random PQ seed), laid out
    as the vault keeps it: `<ident>/keys/join-keys.json` and `<ident>/keys/pq-words.json`."""
    mnemonic, pq_words = Keypair.generate_mnemonic(), Keypair.generate_mnemonic(words=24)
    kp = Keypair.create_from_mnemonic(mnemonic, ss58_format=42)
    ident = derive_pq_identity(pq_words)
    keys_dir = tmp_path / sub / "keys"
    keys_dir.mkdir(parents=True)
    keys = {"sr25519_mnemonic": mnemonic, "sr25519_address": kp.ss58_address,
            "enc_public_hex": ident.x25519_public.hex(), "enc_private_hex": ident.x25519_private.hex()}
    if marker_in_keys:
        keys.update(enc_derivation=_PQ_LABEL, pq_native={"since": "2026-12-17T00:00:00Z"})
    (keys_dir / "join-keys.json").write_text(json.dumps(keys))
    if words_file:
        (keys_dir / "pq-words.json").write_text(json.dumps({"pq_mnemonic": pq_words, "for_address": kp.ss58_address}))
    if vault_record:
        (tmp_path / sub / "identity.json").write_text(json.dumps(
            {"ss58": kp.ss58_address, "pq_native": {"since": "2026-12-17T00:00:00Z"}}))
    return {"keyfile": str(keys_dir / "join-keys.json"), "address": kp.ss58_address, "kp": kp,
            "pq_words": pq_words, "ident": ident}


def _run_keyfile(stem, keyfile, capsys):
    mod = _load(stem)
    rc = mod.main(["--keyfile", keyfile] + SCRIPTS[stem])
    out = capsys.readouterr()
    return rc, (json.loads(out.out[out.out.index("{"):out.out.rindex("}") + 1]) if rc == 0 else None), out.err


@pytest.mark.parametrize("stem", sorted(SCRIPTS))
@pytest.mark.parametrize("where", ["keys", "vault_record"])
def test_a_born_native_identity_publishes_one_pq_seed_entry_and_its_enc_key(stem, where, tmp_path, capsys):
    t = _pq_identity(tmp_path, marker_in_keys=(where == "keys"), vault_record=(where == "vault_record"))
    rc, principal, _err = _run_keyfile(stem, t["keyfile"], capsys)
    assert rc == 0
    assert principal["enc_key"] == t["ident"].x25519_public.hex()
    assert len(principal["enc_keys"]) == 1
    entry = principal["enc_keys"][0]
    assert entry["derivation"] == _PQ_LABEL and entry["scheme"] == ENC_KEY_SCHEME_HYBRID
    assert entry["key"] == t["ident"].public_bundle.hex()
    assert ENC_DERIVATION_MLKEM not in json.dumps(principal)          # never an old-seed entry
    assert t["pq_words"] not in json.dumps(principal) and t["pq_words"] not in _err
    assert verify_principal(principal, verify=_verify)


@pytest.mark.parametrize("stem", sorted(SCRIPTS))
def test_an_unmarked_identity_with_pq_words_publishes_what_it_did_before(stem, tmp_path, capsys):
    """A bound operator identity holds PQ words (for its ML-DSA key) and an account-seed enc key: no marker, so its
    record is exactly the pre-N2 one, even with `pq-words.json` right beside its keys."""
    mnemonic = Keypair.generate_mnemonic()
    kp = Keypair.create_from_mnemonic(mnemonic, ss58_format=42)
    _priv, pub = derive_recipient_keypair(bytes(kp.seed_hex))
    keys_dir = tmp_path / "op" / "keys"
    keys_dir.mkdir(parents=True)
    (keys_dir / "join-keys.json").write_text(json.dumps(
        {"sr25519_mnemonic": mnemonic, "sr25519_address": kp.ss58_address, "enc_public_hex": pub.hex()}))
    (keys_dir / "pq-words.json").write_text(json.dumps(
        {"pq_mnemonic": Keypair.generate_mnemonic(words=24), "for_address": kp.ss58_address}))
    rc, principal, _err = _run_keyfile(stem, str(keys_dir / "join-keys.json"), capsys)
    assert rc == 0 and principal["enc_key"] == pub.hex() and "enc_keys" not in principal


@pytest.mark.parametrize("stem", sorted(SCRIPTS))
def test_a_born_native_identity_without_its_pq_words_publishes_nothing(stem, tmp_path, capsys):
    t = _pq_identity(tmp_path, words_file=False)
    rc, principal, err = _run_keyfile(stem, t["keyfile"], capsys)
    assert rc == 1 and principal is None and "PQ words" in err


@pytest.mark.parametrize("stem", sorted(SCRIPTS))
def test_a_born_native_identity_whose_words_do_not_give_its_enc_key_publishes_nothing(stem, tmp_path, capsys):
    t = _pq_identity(tmp_path)
    other = Keypair.generate_mnemonic(words=24)
    words_file = os.path.join(os.path.dirname(t["keyfile"]), "pq-words.json")
    with open(words_file, "w", encoding="utf-8") as f:
        json.dump({"pq_mnemonic": other, "for_address": t["address"]}, f)
    rc, principal, err = _run_keyfile(stem, t["keyfile"], capsys)
    assert rc == 1 and principal is None and other not in err


@pytest.mark.parametrize("stem", sorted(SCRIPTS))
def test_a_grant_to_a_born_native_principal_is_v2_and_opens_from_the_pq_seed_alone(stem, tmp_path, capsys):
    t = _pq_identity(tmp_path)
    _rc, principal, _err = _run_keyfile(stem, t["keyfile"], capsys)
    book, content_key = str(uuid.uuid4()), os.urandom(32)
    grants = keydelivery.deliver_key(book, content_key, principal, t["address"], verify=_verify, hybrid=True)
    pub = t["ident"].x25519_public
    assert keygrants.scheme_for(grants, pub) == WRAP_SCHEME_V2
    assert keygrants.unwrap_content_key(grants, bundle_from_pq_seed(t["pq_words"]), pub) == content_key
    # the fail-closed rule holds for it: the rollback switch off DEFERS, it never seals v1
    with pytest.raises(KeyDeliveryError):
        keydelivery.deliver_key(book, content_key, principal, t["address"], verify=_verify, hybrid=False)


@pytest.mark.parametrize("stem", sorted(SCRIPTS))
def test_the_mints_enc_derivation_alone_is_a_born_native_signal(stem, tmp_path, capsys):
    """Join keys a PQ-native mint wrote record `enc_derivation` = the PQ-seed label; with no `pq_native` field and no
    vault record that is still the mint's own word, so the entry is published."""
    t = _pq_identity(tmp_path, marker_in_keys=False)
    keys = json.loads(open(t["keyfile"]).read())
    keys["enc_derivation"] = _PQ_LABEL
    with open(t["keyfile"], "w", encoding="utf-8") as f:
        json.dump(keys, f)
    rc, principal, _err = _run_keyfile(stem, t["keyfile"], capsys)
    assert rc == 0 and [e["derivation"] for e in principal["enc_keys"]] == [_PQ_LABEL]
