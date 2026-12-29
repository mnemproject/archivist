"""ops/_pq_publish.reader_private — the one key every ops reader opens mail, grants and capabilities with.

A born-native identity opens ONLY with the bundle of its PQ words, checked against its enc key (public half); missing or
non-matching words are refused (fail closed, no word or key in the message). Any other identity keeps its account-seed
key, except that a words file that DOES give its key is used. Wired into messenger, request-capability, collect-keys and
read-mail (those four are pinned below). Every identity here is a fresh throwaway."""
import importlib.util
import json
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "services", "content"))
sys.path.insert(0, os.path.join(_REPO, "ops"))

import _pq_publish as pqp  # noqa: E402


def _identity(tmp_path, *, born=True, words_file=True, name="id"):
    from substrateinterface import Keypair

    from mnem_core.pq_seed import derive_pq_identity
    words = Keypair.generate_mnemonic(words=24)
    ident = derive_pq_identity(words)
    keys = {"sr25519_mnemonic": Keypair.generate_mnemonic(),
            "enc_private_hex": bytes(ident.private_bundle[:32]).hex(), "enc_public_hex": ident.x25519_public.hex()}
    if born:
        keys["enc_derivation"] = pqp.ENC_DERIVATION_PQ
    kf = tmp_path / f"{name}-join-keys.json"
    kf.write_text(json.dumps(keys))
    if words_file:
        (tmp_path / f"{name}-pq-words.json").write_text(json.dumps({"pq_mnemonic": words}))
    return keys, str(kf), words, ident


def test_a_born_native_identity_opens_with_the_bundle_of_its_pq_words(tmp_path):
    keys, kf, _w, ident = _identity(tmp_path)
    assert pqp.reader_private(keys, keyfile=kf) == bytes(ident.private_bundle) and len(ident.private_bundle) == 96


@pytest.mark.parametrize("how", ["missing", "foreign", "malformed", "empty"])
def test_a_born_native_identity_without_matching_words_is_refused(tmp_path, how):
    from substrateinterface import Keypair
    keys, kf, words, _i = _identity(tmp_path, words_file=(how != "missing"))
    wf = tmp_path / "id-pq-words.json"
    if how == "foreign":
        wf.write_text(json.dumps({"pq_mnemonic": Keypair.generate_mnemonic(words=24)}))
    elif how == "malformed":
        wf.write_text('{"pq_mnemonic": 5}')
    elif how == "empty":
        wf.write_text("")
    with pytest.raises(pqp.ReaderRefused) as e:
        pqp.reader_private(keys, keyfile=kf)
    # three in a row: one word alone may be a plain English one ("this") that the message itself uses
    assert " ".join(words.split()[:3]) not in str(e.value) and keys["enc_private_hex"] not in str(e.value)


def test_an_unmarked_identity_keeps_its_account_key_and_uses_matching_words_when_present(tmp_path):
    from mnem_core.recipient_keys import recipient_private
    keys, kf, _w, ident = _identity(tmp_path, born=False)
    assert pqp.reader_private(keys, keyfile=kf) == bytes(ident.private_bundle)            # a matching words file is used
    os.remove(tmp_path / "id-pq-words.json")
    assert pqp.reader_private(keys, keyfile=kf) == recipient_private(keys)                # none: as before


def test_the_match_is_on_the_public_half(tmp_path):
    """Words whose bundle differs from the stored private bytes but whose public key matches still open (the public
    half is what binds the identity); words whose public key differs never do."""
    from substrateinterface import Keypair
    keys, kf, _w, _i = _identity(tmp_path)
    keys["enc_public_hex"] = keys["enc_public_hex"].upper()
    assert len(pqp.reader_private(keys, keyfile=kf)) == 96
    keys["enc_public_hex"] = "00" * 32
    with pytest.raises(pqp.ReaderRefused):
        pqp.reader_private(keys, keyfile=kf)


def _load(script):
    spec = importlib.util.spec_from_file_location("ops_" + script.replace("-", "_").replace(".py", ""),
                                                  os.path.join(_REPO, "ops", script))  # ship-closure: optional (ops/messenger.py, the one script its callers name, which ships)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_messenger_opens_with_the_pq_bundle_and_refuses_without_the_words(tmp_path):
    keys, kf, _w, ident = _identity(tmp_path)
    mod = _load("messenger.py")
    sign, address, pub, priv = mod._load_identity(kf)
    assert priv == bytes(ident.private_bundle) and pub == bytes.fromhex(keys["enc_public_hex"])
    os.remove(tmp_path / "id-pq-words.json")
    mod._READER_REFUSAL.clear()
    sign, address, pub, priv = mod._load_identity(kf)       # send / inbox / mark-read still work: only `thread` needs the key
    assert priv is None and pub == bytes.fromhex(keys["enc_public_hex"]) and address
    class A: _identity = (sign, address, pub, priv)
    with pytest.raises(SystemExit) as e:
        mod.cmd_thread(None, address, pub, A)
    assert "born post-quantum native" in str(e.value)


def test_messenger_derives_the_public_key_from_the_first_32_bytes_of_the_bundle(tmp_path):
    keys, kf, _w, ident = _identity(tmp_path)
    kj = json.loads(open(kf).read()); kj.pop("enc_public_hex")
    open(kf, "w").write(json.dumps(kj))
    sign, address, pub, priv = _load("messenger.py")._load_identity(kf)
    assert pub == bytes(ident.x25519_public) and priv == bytes(ident.private_bundle)


def test_without_enc_public_hex_the_private_half_decides(tmp_path):
    from substrateinterface import Keypair
    keys, kf, _w, ident = _identity(tmp_path)
    keys.pop("enc_public_hex")
    assert pqp.reader_private(keys, keyfile=kf) == bytes(ident.private_bundle)
    keys["enc_private_hex"] = keys["enc_private_hex"].upper()
    assert pqp.reader_private(keys, keyfile=kf) == bytes(ident.private_bundle)           # case-insensitive
    keys["enc_private_hex"] = "00" * 32
    with pytest.raises(pqp.ReaderRefused):
        pqp.reader_private(keys, keyfile=kf)


def test_after_a_rotation_the_retired_or_next_words_still_open_what_the_keyfile_names(tmp_path):
    """`mint-next` / `promote` move the words that give join-keys.json's enc key to pq-words.retired-<stamp>.json and put
    new words in pq-words.json; the keyfile keeps the old enc key. The matching retired (or next) words are used; the
    current non-matching ones are not."""
    from substrateinterface import Keypair
    keys, kf, old_words, ident = _identity(tmp_path)
    new_words = Keypair.generate_mnemonic(words=24)
    (tmp_path / "id-pq-words.retired-2026-12-19.json").write_text(json.dumps({"pq_mnemonic": old_words}))
    (tmp_path / "id-pq-words.json").write_text(json.dumps({"pq_mnemonic": new_words}))
    assert pqp.reader_private(keys, keyfile=kf) == bytes(ident.private_bundle)
    os.remove(tmp_path / "id-pq-words.retired-2026-12-19.json")
    (tmp_path / "id-pq-words.next.json").write_text(json.dumps({"pq_mnemonic": old_words}))
    assert pqp.reader_private(keys, keyfile=kf) == bytes(ident.private_bundle)
    os.remove(tmp_path / "id-pq-words.next.json")
    with pytest.raises(pqp.ReaderRefused):                      # only non-matching words left
        pqp.reader_private(keys, keyfile=kf)


def test_also_keyfiles_supply_the_words_of_a_bound_seat(tmp_path):
    keys, kf, _w, ident = _identity(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    copy = tmp_path / "elsewhere" / "copy-join-keys.json"
    copy.write_text(json.dumps(keys))                            # a copied keyfile: no words beside it
    with pytest.raises(pqp.ReaderRefused):
        pqp.reader_private(keys, keyfile=str(copy))
    assert pqp.reader_private(keys, keyfile=str(copy), also_keyfiles=[kf]) == bytes(ident.private_bundle)


def test_the_born_native_marker_on_the_vault_record_beside_a_keyfile_is_honoured(tmp_path):
    """The marker may sit ONLY on `<identity>/identity.json` beside `keys/`, not in the keys: still born-native, so refused."""
    from mnem_core import operator_vault as ov
    keys, kf, _w, _i = _identity(tmp_path, born=False, words_file=False)
    kdir = tmp_path / "ident" / "keys"; kdir.mkdir(parents=True)
    vkf = kdir / "join-keys.json"; vkf.write_text(json.dumps(keys))
    (tmp_path / "ident" / "identity.json").write_text(json.dumps({"pq_native": {"since": "2026-12-19T00:00:00Z"}}))
    assert ov.is_pq_native({"pq_native": {"since": "2026-12-19T00:00:00Z"}})
    with pytest.raises(pqp.ReaderRefused):
        pqp.reader_private(keys, keyfile=str(vkf))


@pytest.mark.parametrize("script", ["request-capability.py", "collect-keys.py", "read-mail.py", "messenger.py"])
def test_every_ops_reader_gets_its_key_from_the_shared_helper(script):
    """The four readers must not build their key with the plain account-seed `recipient_private` (which returns only
    the 32-byte key for a born-native identity): each goes through `reader_private` and turns a refusal into a clean exit."""
    src = open(os.path.join(_REPO, "ops", script), encoding="utf-8").read()  # ship-closure: optional (the four ops readers in the parametrize list, each a shipped ops script)
    assert "reader_private(" in src and "ReaderRefused" in src and "recipient_private(" not in src.replace(
        "def recipient_private", "")


def test_a_keyfile_folder_with_glob_characters_still_finds_its_retired_words(tmp_path):
    from substrateinterface import Keypair
    folder = tmp_path / "a[1]"; folder.mkdir()
    keys, kf, old_words, ident = _identity(folder)
    (folder / "id-pq-words.retired-2026-12-19.json").write_text(json.dumps({"pq_mnemonic": old_words}))
    (folder / "id-pq-words.json").write_text(json.dumps({"pq_mnemonic": Keypair.generate_mnemonic(words=24)}))
    assert pqp.reader_private(keys, keyfile=kf) == bytes(ident.private_bundle)


def test_a_refusal_does_not_leak_to_the_next_identity_loaded_by_messenger(tmp_path):
    a_keys, a_kf, _w, _i = _identity(tmp_path, words_file=False, name="a")
    b_keys, b_kf, _w2, _i2 = _identity(tmp_path, born=False, name="b")
    kj = json.loads(open(b_kf).read()); kj.pop("enc_private_hex"); open(b_kf, "w").write(json.dumps(kj))
    mod = _load("messenger.py")
    mod._load_identity(a_kf)
    assert mod._READER_REFUSAL
    sign, address, pub, priv = mod._load_identity(b_kf)
    assert priv is None and not mod._READER_REFUSAL
