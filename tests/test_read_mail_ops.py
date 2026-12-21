"""ops/read-mail.py — the recipient opens each mail by the scheme the record names for it (N3b review gate).

`cmd_read` opens a mail with `mail.open_mail(..., scheme=(rec.get("schemes") or {}).get(my_addr))` and the private key
`recipient_private(join-keys)` gives (the 96-byte hybrid bundle derived from the keyfile's words, else the 32-byte
X25519 key). Pinned here: a v2-wrapped mail (its `schemes` names the address v2) opens with that bundle; the same
mail under the wrong recorded scheme, or opened with an old key that cannot make the bundle, is skipped with the
documented "could not open … skipping" line and never crashes the run; mail for another address is skipped silently.
The book is a small in-memory stand-in for what the script touches (walk / retrieve / file). Every key is a fresh
throwaway."""
import importlib.util
import json
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "services", "content"))
sys.path.insert(0, os.path.join(_REPO, "ops"))

CREATED = "2026-12-19T10:00:00Z"
OTHER = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"


def _load():
    spec = importlib.util.spec_from_file_location("ops_read_mail", os.path.join(_REPO, "ops", "read-mail.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Book:
    """What `cmd_read` uses of a book: `walk()`, `retrieve(path, key=)` (via read_record) and `file(...)`."""

    def __init__(self):
        self.leaves = {}

    def walk(self):
        return [(p, f"kuri-{i}") for i, p in enumerate(sorted(self.leaves))]

    def retrieve(self, path, *, key):
        return self.leaves[path]

    def file(self, path, data, *, key, signer, ytype=None):
        self.leaves[path] = data


class Me:
    """A throwaway identity: its join-keys file (words + the X25519 key derived from them) and its two public keys."""

    def __init__(self, tmp_path, name="me"):
        from substrateinterface import Keypair

        from content.escrow import seed_of
        from content.keywrap import derive_recipient_keypair, derive_recipient_keypair_v2
        words = Keypair.generate_mnemonic()
        kp = Keypair.create_from_mnemonic(words, ss58_format=42)
        self.address = kp.ss58_address
        priv, self.x25519_public = derive_recipient_keypair(seed_of(kp))
        _bundle, self.hybrid_public = derive_recipient_keypair_v2(seed_of(kp))
        self.keyfile = tmp_path / f"{name}-join-keys.json"
        self.keyfile.write_text(json.dumps({"sr25519_mnemonic": words, "enc_private_hex": priv.hex()}))

    def record(self):
        """Its recipient record: the X25519 key and the (account-seed) hybrid key, so a sender seals v2."""
        from mnem_core.keywrap import ENC_DERIVATION_MLKEM, ENC_KEY_SCHEME_HYBRID
        return {"enc_key": self.x25519_public.hex(),
                "enc_keys": [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": self.hybrid_public.hex(),
                              "derivation": ENC_DERIVATION_MLKEM}]}


def _put_mail(book, recipient, sealed_to, body, *, nonce, schemes="as sealed"):
    from content import mail
    uuid = mail.mail_uuid("5Sender", [recipient], CREATED, "hi", nonce)
    env = mail.seal_mail(body, {recipient: sealed_to}, context=mail.mail_context(uuid))
    rec = {"ytype": mail.MAIL_YTYPE, "uuid": uuid, "sender": "5Sender", "recipients": [recipient],
           "subject": "hi", "created_at": CREATED, "status": "sent",
           "sealed_body": env["sealed_body"], "wrapped_keys": env["wrapped_keys"]}
    labels = env.get("schemes") if schemes == "as sealed" else schemes
    if labels:
        rec["schemes"] = labels
    path = f"/mail/2026-12/19/{uuid}.yobj"
    book.leaves[path] = json.dumps(rec).encode()
    return path, env


def _run(mod, book, keyfile, capsys):
    import argparse
    code = mod.cmd_read(book, b"k" * 32, None, argparse.Namespace(keyfile=str(keyfile), mark_read=False))
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture()
def rm():
    return _load()


def test_a_v2_wrapped_mail_opens_with_the_recipients_hybrid_private_key(rm, tmp_path, capsys):
    from content.keywrap import WRAP_SCHEME_V2
    me = Me(tmp_path)
    book = Book()
    _path, env = _put_mail(book, me.address, me.record(), b"post-quantum hello", nonce="a1")
    assert env["schemes"] == {me.address: WRAP_SCHEME_V2}            # the mail names my wrap v2
    code, out, err = _run(rm, book, me.keyfile, capsys)
    assert code == 0
    assert "post-quantum hello" in out
    assert f"1 message(s) for {me.address}" in err and "could not open" not in err


def test_the_same_v2_mail_under_the_wrong_scheme_or_an_old_key_is_skipped_not_a_crash(rm, tmp_path, capsys):
    from content.keywrap import WRAP_SCHEME_V1
    me = Me(tmp_path)
    book = Book()
    # 1) the record mislabels my v2 wrap as v1: opened as v1, it does not unwrap
    mislabelled, _ = _put_mail(book, me.address, me.record(), b"secret one", nonce="b1",
                               schemes={me.address: WRAP_SCHEME_V1})
    # 2) the wrap is v2 but the record carries no label at all: opened as v1, it does not unwrap
    unlabelled, _ = _put_mail(book, me.address, me.record(), b"secret two", nonce="b2", schemes=None)
    code, out, err = _run(rm, book, me.keyfile, capsys)
    assert code == 0
    assert "secret one" not in out and "secret two" not in out
    for path in (mislabelled, unlabelled):
        assert f"! could not open {path} (" in err and "— skipping" in err
    assert f"0 message(s) for {me.address}" in err

    # 3) an OLD keyfile: the same address, but its enc key was not derived from its words, so no hybrid bundle can be
    #    made (recipient_private falls back to the 32-byte key): a correctly labelled v2 mail is skipped, not a crash
    book2 = Book()
    good, _ = _put_mail(book2, me.address, me.record(), b"secret three", nonce="b3")
    from content.keywrap import generate_recipient_keypair
    old = json.loads(me.keyfile.read_text())
    old["enc_private_hex"] = generate_recipient_keypair()[0].hex()
    old_keyfile = tmp_path / "old-join-keys.json"
    old_keyfile.write_text(json.dumps(old))
    code, out, err = _run(rm, book2, old_keyfile, capsys)
    assert code == 0 and "secret three" not in out
    assert f"! could not open {good} (KeyUnwrapError) — skipping" in err


def test_mail_for_another_address_is_skipped_silently(rm, tmp_path, capsys):
    me = Me(tmp_path)
    someone = Me(tmp_path, name="someone")
    book = Book()
    _put_mail(book, someone.address, someone.record(), b"not yours", nonce="c1")
    mine, _ = _put_mail(book, me.address, me.record(), b"yours", nonce="c2")
    code, out, err = _run(rm, book, me.keyfile, capsys)
    assert code == 0
    assert "yours" in out and "not yours" not in out
    assert "could not open" not in err                                # never tried: not addressed to me
    assert f"1 message(s) for {me.address}" in err


# ---- a born-native identity: its mail is sealed to the PQ-seed key, whose words live in pq-words.json -------------

class BornNative:
    """An identity minted since N1b: `enc_private_hex` is the PQ seed's X25519 half, the PQ words sit in
    `<name>-pq-words.json` beside the keyfile, and the recipient record publishes the PQ-seed hybrid key."""

    def __init__(self, tmp_path, name="bn", write_words=True):
        from substrateinterface import Keypair

        from mnem_core.keywrap import ENC_KEY_SCHEME_HYBRID
        from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
        words = Keypair.generate_mnemonic()
        self.pq_words = Keypair.generate_mnemonic(words=24)
        ident = derive_pq_identity(self.pq_words)
        self.address = Keypair.create_from_mnemonic(words, ss58_format=42).ss58_address
        self.keyfile = tmp_path / f"{name}-join-keys.json"
        from _pq_publish import ENC_DERIVATION_PQ
        self.keyfile.write_text(json.dumps({"sr25519_mnemonic": words, "enc_derivation": ENC_DERIVATION_PQ,
                                            "enc_private_hex": bytes(ident.private_bundle[:32]).hex(),
                                            "enc_public_hex": ident.x25519_public.hex()}))
        if write_words:
            (tmp_path / f"{name}-pq-words.json").write_text(json.dumps({"pq_mnemonic": self.pq_words}))
        self.record = {"enc_key": ident.x25519_public.hex(),
                       "enc_keys": [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": ident.public_bundle.hex(),
                                     "derivation": ENC_DERIVATION_PQ_SEED}]}


def test_mail_sealed_to_a_born_native_identitys_pq_seed_key_opens_from_its_pq_words_file(rm, tmp_path, capsys):
    me = BornNative(tmp_path)
    book = Book()
    _path, env = _put_mail(book, me.address, me.record, b"to my pq seed", nonce="n1")
    assert env["schemes"] == {me.address: "x25519+ml-kem-1024/v2"}
    code, out, err = _run(rm, book, me.keyfile, capsys)
    assert code == 0 and "to my pq seed" in out and "could not open" not in err


def _refused(rm, book, keyfile, capsys):
    """A born-native identity whose words do not give its key is REFUSED before any mail is read (fail closed)."""
    with pytest.raises(SystemExit) as e:
        _run(rm, book, keyfile, capsys)
    msg = str(e.value)
    assert "born post-quantum native" in msg and "pq-words.json" in msg
    return msg


def test_a_born_native_identity_without_its_pq_words_is_refused_not_silently_skipped(rm, tmp_path, capsys):
    me = BornNative(tmp_path, write_words=False)
    book = Book()
    _put_mail(book, me.address, me.record, b"unreachable", nonce="n2")
    _refused(rm, book, me.keyfile, capsys)


def test_a_pq_words_file_that_is_not_this_keyfiles_key_is_refused_and_no_word_is_printed(rm, tmp_path, capsys):
    from substrateinterface import Keypair
    me = BornNative(tmp_path)
    foreign = Keypair.generate_mnemonic(words=24)
    (tmp_path / "bn-pq-words.json").write_text(json.dumps({"pq_mnemonic": foreign}))
    book = Book()
    _put_mail(book, me.address, me.record, b"not for the foreign words", nonce="n3")
    msg = _refused(rm, book, me.keyfile, capsys)
    assert foreign.split()[0] + " " not in msg and "not for the foreign words" not in capsys.readouterr().out


def test_foreign_words_beside_my_keyfile_open_nothing_even_for_mail_sealed_to_them(rm, tmp_path, capsys):
    me = BornNative(tmp_path)
    other = BornNative(tmp_path, name="other")
    (tmp_path / "bn-pq-words.json").write_text(json.dumps({"pq_mnemonic": other.pq_words}))   # foreign words beside mine
    book = Book()
    _put_mail(book, me.address, other.record, b"sealed to the foreign key", nonce="n5")
    _refused(rm, book, me.keyfile, capsys)
    assert "sealed to the foreign key" not in capsys.readouterr().out


def test_older_mail_to_the_account_seed_key_still_opens_beside_a_pq_words_file(rm, tmp_path, capsys):
    from substrateinterface import Keypair
    me = Me(tmp_path)
    (tmp_path / "me-pq-words.json").write_text(json.dumps({"pq_mnemonic": Keypair.generate_mnemonic(words=24)}))
    book = Book()
    _put_mail(book, me.address, me.record(), b"older mail", nonce="n4")
    code, out, err = _run(rm, book, me.keyfile, capsys)
    assert code == 0 and "older mail" in out and "could not open" not in err


@pytest.mark.parametrize("content", ["", "{}", "[]", "null", '{"pq_mnemonic": 5}', '{"pq_mnemonic": "abandon abandon"}',
                                     '{"pq_mnemonic": "' + " ".join(["abandon"] * 24) + '"}'])
def test_a_malformed_pq_words_file_is_no_key_and_no_word_is_printed(rm, tmp_path, capsys, content):
    me = BornNative(tmp_path, write_words=False)
    (tmp_path / "bn-pq-words.json").write_text(content)
    book = Book()
    _put_mail(book, me.address, me.record, b"unreachable", nonce="n6")
    msg = _refused(rm, book, me.keyfile, capsys)
    assert "abandon" not in msg + capsys.readouterr().err


def test_v1_mail_to_a_born_native_identity_opens_with_its_pq_words(rm, tmp_path, capsys):
    me = BornNative(tmp_path)
    book = Book()
    _put_mail(book, me.address, bytes.fromhex(me.record["enc_key"]), b"v1 to the pq key", nonce="n7")
    code, out, err = _run(rm, book, me.keyfile, capsys)
    assert code == 0 and "v1 to the pq key" in out


def test_an_unmarked_identity_with_a_matching_words_file_still_opens_its_pq_mail(rm, tmp_path, capsys):
    """An identity migrated without the born-native marker: the words file that DOES give its key is used."""
    me = BornNative(tmp_path)
    kf = json.loads(me.keyfile.read_text()); kf.pop("enc_derivation")
    me.keyfile.write_text(json.dumps(kf))
    book = Book()
    _put_mail(book, me.address, me.record, b"unmarked but matching", nonce="n8")
    code, out, err = _run(rm, book, me.keyfile, capsys)
    assert code == 0 and "unmarked but matching" in out
