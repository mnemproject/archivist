"""ops/collect-keys.py — the guest self-serve path AUTHENTICATES BY SIGNATURE, not an unsigned principal.

Regression for the PR #131 follow-up: the tool must drive the index's signature-gated `/authorize-request`
(a device token + a chain-key delegation), NOT the path-based `/authorize`, whose docstring documents that it
TRUSTS the unsigned `principal` field and is only safe behind the host's own boundary (services/index/index/
authz.py). We prove the request the tool builds is the R3 shape the index verifies end-to-end, and that no
unsigned `principal` claim is what admits the guest.

Uses an ed25519 stand-in for the chain key (the reqauth unit-test convention), so it runs without
substrate-interface or a live chain — same as content/tests/test_reqauth.py.
"""
import importlib.util
import json
import os
import stat
import sys

import pytest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "services", "content"))

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BOOK = "e4104f18-dc82-51af-98ff-f7f4293eb5bf"
KURI = "blake3://" + "a" * 64


def _load_ops():
    spec = importlib.util.spec_from_file_location("ops_collect_keys",
                                                  os.path.join(_REPO, "ops", "collect-keys.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _chain_key():
    """A stand-in 'chain' key: an ed25519 keypair whose public-key hex plays the ss58 address, with a
    `chain_sign` that signs like the cold key would (the reqauth scheme-agnostic convention)."""
    sk = Ed25519PrivateKey.generate()
    addr = sk.public_key().public_bytes_raw().hex()
    return addr, (lambda m: sk.sign(m).hex())


def _ed25519_verify(address, message, signature):
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(address)).verify(bytes.fromhex(signature), message)
        return True
    except Exception:
        return False


def test_body_carries_no_unsigned_principal_field():
    """The wire body is the signed pair (token + delegation) — there is NO `principal` field anywhere for a
    remote guest to self-claim (that field only exists on the host-boundary-only `/authorize`)."""
    ops = _load_ops()
    addr, chain_sign = _chain_key()
    body = ops.authorize_request_body(addr, chain_sign, BOOK, KURI, now=1_000_000, nonce="abcd")

    assert set(body) == {"token", "delegation"}
    assert "principal" not in body and "principal" not in body["token"] and "principal" not in body["delegation"]
    # the token names the exact (book, kuri) the capability will be scoped to
    assert body["token"]["book"] == BOOK and body["token"]["kuri"] == KURI


def test_signed_request_authenticates_by_key_possession():
    """The full R3 gate the index runs (`content.reqauth.authorize_read`) accepts the tool's body: the
    device signature + the chain-key delegation verify, and the PROVEN address is the requester — so
    admission rides on the signatures, not an asserted principal."""
    from content import reqauth

    ops = _load_ops()
    addr, chain_sign = _chain_key()
    now = 2_000_000
    body = ops.authorize_request_body(addr, chain_sign, BOOK, KURI, now=now, nonce="nonce-1")

    token = reqauth.RequestToken(**body["token"])
    delegation = reqauth.Delegation(**body["delegation"])
    seen = set()
    proven = reqauth.authorize_read(
        token, delegation, chain_verify=_ed25519_verify,
        is_listener=lambda _book, a: a == addr,      # the guest is a reader of their own principal book
        now=now, seen_nonce=lambda n: n in seen)
    assert proven == addr


def test_a_forged_principal_without_the_key_is_rejected():
    """A stranger who KNOWS the granted principal's address but not its key cannot mint a capability: they
    can put the address in the delegation, but they can't produce the chain-key signature over it."""
    from content import reqauth

    ops = _load_ops()
    victim_addr, _victim_sign = _chain_key()          # the address a stranger would try to self-claim
    _attacker_addr, attacker_sign = _chain_key()       # the only key the stranger actually holds
    now = 3_000_000
    # the attacker signs the delegation for the VICTIM's address with the attacker's key → bad signature
    body = ops.authorize_request_body(victim_addr, attacker_sign, BOOK, KURI, now=now, nonce="nonce-2")

    token = reqauth.RequestToken(**body["token"])
    delegation = reqauth.Delegation(**body["delegation"])
    try:
        reqauth.authorize_read(token, delegation, chain_verify=_ed25519_verify,
                               is_listener=lambda _b, _a: True, now=now)
        assert False, "a delegation not signed by the claimed address's key must be rejected"
    except reqauth.AuthError:
        pass


def test_find_grants_leaves_walks_the_keyring_subtree_and_returns_every_leaf(monkeypatch):
    """B10: the guest does not know its role/project, so `_find_grants_leaves` WALKS the `/keyring` subtree
    (the index only lists direct children) and returns EVERY leaf for the book — the flat one AND each
    grouped one — because both layouts are live write targets and each leaf is a full snapshot, so picking
    one would hide the other's grants (the #407 lesson: the guest merges, never chooses). Fakes the index
    listing per folder so it runs with no index/network."""
    ops = _load_ops()
    proj = "d76585ea-1111-4000-8000-000000000000"
    writer = f"/keyring/writer/d7/65/{proj}/{BOOK}.yobj"
    reader = f"/keyring/reader/d7/65/{proj}/{BOOK}.yobj"
    flat = f"/keyring/{BOOK}.yobj"
    other = f"/keyring/writer/d7/65/{proj}/c0000000-2222-4000-8000-000000000000.yobj"

    # a fake keyring subtree: /keyring holds a flat leaf + two role folders (a read grant then a write
    # grant), each sharding down to its grouped leaf, plus a leaf for a DIFFERENT book that must be ignored.
    # Each value is one folder's direct children ({path, kuri, is_folder}).
    tree = {
        "/keyring": [{"path": flat, "kuri": "kuri-FLAT", "is_folder": False},
                     {"path": "/keyring/writer", "kuri": None, "is_folder": True},
                     {"path": "/keyring/reader", "kuri": None, "is_folder": True}],
        "/keyring/writer": [{"path": "/keyring/writer/d7", "kuri": None, "is_folder": True}],
        "/keyring/writer/d7": [{"path": "/keyring/writer/d7/65", "kuri": None, "is_folder": True}],
        "/keyring/writer/d7/65": [{"path": f"/keyring/writer/d7/65/{proj}", "kuri": None, "is_folder": True}],
        f"/keyring/writer/d7/65/{proj}": [{"path": writer, "kuri": "kuri-WRITER", "is_folder": False},
                                          {"path": other, "kuri": "kuri-OTHER-BOOK", "is_folder": False}],
        "/keyring/reader": [{"path": "/keyring/reader/d7", "kuri": None, "is_folder": True}],
        "/keyring/reader/d7": [{"path": "/keyring/reader/d7/65", "kuri": None, "is_folder": True}],
        "/keyring/reader/d7/65": [{"path": f"/keyring/reader/d7/65/{proj}", "kuri": None, "is_folder": True}],
        f"/keyring/reader/d7/65/{proj}": [{"path": reader, "kuri": "kuri-READER", "is_folder": False}],
    }
    monkeypatch.setattr(ops, "_list_folder",
                        lambda _index, _book, folder, sign=None: tree.get(folder, []))

    # every leaf for THIS book, in merge order (flat first, then grouped sorted); the other book's leaf is
    # not returned. No leaf is dropped — a "prefer the grouped leaf" pick would lose the flat one's grants.
    assert ops._find_grants_leaves("https://index", "principal-book", BOOK) == [
        (flat, "kuri-FLAT"), (reader, "kuri-READER"), (writer, "kuri-WRITER")]


def test_find_grants_leaves_resolves_a_legacy_flat_only_book_and_reports_nothing_found(monkeypatch):
    """A book granted before B10 has only the flat leaf — the walk still resolves it (legacy layout). A book
    with no leaf at all returns [], which is how `main` reports "not delivered yet"."""
    ops = _load_ops()
    flat = f"/keyring/{BOOK}.yobj"
    tree = {"/keyring": [{"path": flat, "kuri": "kuri-FLAT", "is_folder": False}]}
    monkeypatch.setattr(ops, "_list_folder", lambda _i, _b, folder, sign=None: tree.get(folder, []))
    assert ops._find_grants_leaves("https://index", "pb", BOOK) == [(flat, "kuri-FLAT")]
    assert ops._find_grants_leaves("https://index", "pb", "c0000000-2222-4000-8000-000000000000") == []


def test_non_reader_is_denied_even_with_a_valid_signature():
    """Signature ok, but the proven address is not on the book's read ACL → denied (the on-chain gate, not
    a self-claim, is authoritative)."""
    from content import reqauth

    ops = _load_ops()
    addr, chain_sign = _chain_key()
    now = 4_000_000
    body = ops.authorize_request_body(addr, chain_sign, BOOK, KURI, now=now, nonce="nonce-3")

    token = reqauth.RequestToken(**body["token"])
    delegation = reqauth.Delegation(**body["delegation"])
    try:
        reqauth.authorize_read(token, delegation, chain_verify=_ed25519_verify,
                               is_listener=lambda _b, _a: False, now=now)
        assert False, "a proven-but-non-reader address must be denied"
    except reqauth.AuthError:
        pass


# ---------------------------------------------------------------------------------------------------------
# NO RAW KEY ON STDOUT/STDERR (2026-10-14). `main` used to `print(key_hex)` even when it ALSO saved the key
# to the vault or `--out`, which put two books' decryption keys into an agent transcript. These drive the
# whole `main` with the network faked out (listing, /authorize-request, the gateway GET, the unwrap) and
# assert on BOTH captured streams.

MNEMONIC = "bottom drive obey lake curtain smoke basket hold race lonely fit walk"
PRINCIPAL_BOOK = "c0ffee00-1111-4000-8000-000000000000"
SECRET_KEY = bytes(range(0x40, 0x60))           # 32 distinctive bytes — easy to spot if it leaks


def _no_key_material(text: str) -> bool:
    """Neither the hex key nor any 16-hex run of it appears (a truncated echo is still a leak)."""
    k = SECRET_KEY.hex()
    return all(k[i:i + 16] not in text for i in range(0, len(k) - 15))


@pytest.fixture
def ck(monkeypatch, tmp_path):
    pytest.importorskip("substrateinterface")     # main derives the requester from the mnemonic
    ops = _load_ops()
    from content import keygrants
    leaf = f"/keyring/{BOOK}.yobj"
    monkeypatch.setattr(ops, "_find_grants_leaves", lambda _i, _pb, _b, sign=None: [(leaf, "kuri-FLAT")])
    monkeypatch.setattr(ops, "_post", lambda _url, _body: (200, {"capability": "cap"}))
    monkeypatch.setattr(ops, "_get", lambda _url, _headers: b'{"grants": {}}')
    monkeypatch.setattr(keygrants, "merge_grants", lambda _leaves, _book: {"stub": True})
    monkeypatch.setattr(keygrants, "unwrap_content_key", lambda _g, _priv, _pub: SECRET_KEY)
    # an EMPTY operator vault, so nothing here can bind (or write) the real ~/.mnem-vault
    monkeypatch.setenv("MNEM_OPERATOR_VAULT", str(tmp_path / "operator-vault"))
    keyfile = tmp_path / "join-keys.json"
    keyfile.write_text(json.dumps({"sr25519_mnemonic": MNEMONIC, "enc_public_hex": "ab" * 32,
                                   "enc_private_hex": "cd" * 32}))
    return ops, str(keyfile)


def _base(keyfile):
    return ["--index", "https://index.example", "--book", BOOK, "--keyfile", keyfile,
            "--principal-book", PRINCIPAL_BOOK]


def test_saving_to_out_prints_no_key_material_only_a_fingerprint(ck, tmp_path, capsys):
    ops, keyfile = ck
    out = tmp_path / "loops-keyring.json"
    assert ops.main(_base(keyfile) + ["--out", str(out)]) == 0
    cap = capsys.readouterr()
    assert _no_key_material(cap.out) and _no_key_material(cap.err)
    assert cap.out == ""                                       # nothing at all on stdout
    # the non-secret confirmation: book uuid + fingerprint + path, on stderr
    assert BOOK in cap.err and ops.key_fingerprint(SECRET_KEY) in cap.err and str(out) in cap.err
    assert json.loads(out.read_text()) == {BOOK: SECRET_KEY.hex()}   # …and the key DID land
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600


def test_saving_to_the_vault_prints_no_key_material(ck, tmp_path, capsys):
    from content import operator_vault as ov

    ops, _keyfile = ck
    addr = "5Grwva1111111111111111111111111111111111111111"
    root = ov.init_vault()
    ident = ov.init_identity(root, "mnem-archives", label="operator", ss58=addr, enc_public_hex="ab" * 32)
    ov.write_join_keys(root, "mnem-archives", ident,
                       {"sr25519_mnemonic": MNEMONIC, "sr25519_address": addr, "enc_public_hex": "ab" * 32,
                        "enc_private_hex": "cd" * 32, "profile": {}})
    rc = ops.main(["--deployment", "mnem-archives", "--index", "https://index.example", "--book", BOOK,
                   "--principal-book", PRINCIPAL_BOOK])
    assert rc == 0
    cap = capsys.readouterr()
    assert _no_key_material(cap.out) and _no_key_material(cap.err)
    assert cap.out == ""
    assert BOOK in cap.err and ops.key_fingerprint(SECRET_KEY) in cap.err
    assert (ov.read_keyring(root, "mnem-archives", ident) or {}).get("keys", {}).get(BOOK) == SECRET_KEY.hex()


def test_print_key_is_the_explicit_opt_in(ck, tmp_path, capsys):
    ops, keyfile = ck
    out = tmp_path / "loops-keyring.json"
    assert ops.main(_base(keyfile) + ["--out", str(out), "--print-key"]) == 0
    cap = capsys.readouterr()
    assert cap.out.strip() == SECRET_KEY.hex()                 # exactly one line: the key, for a pipe
    assert _no_key_material(cap.err)                           # stderr still carries only the fingerprint
    # --print-key with NO destination prints it (and says it was not saved)
    assert ops.main(_base(keyfile) + ["--print-key"]) == 0
    cap = capsys.readouterr()
    assert cap.out.strip() == SECRET_KEY.hex() and "NOT saved" in cap.err


def test_no_destination_and_no_print_key_refuses_before_any_network(ck, monkeypatch, capsys):
    ops, keyfile = ck
    monkeypatch.setattr(ops, "_find_grants_leaves",
                        lambda *_a: (_ for _ in ()).throw(AssertionError("must refuse before the network")))
    assert ops.main(_base(keyfile)) == 2
    cap = capsys.readouterr()
    assert "nowhere to save" in cap.err and cap.out == ""


def test_print_key_help_says_it_prints_a_secret(ck, capsys):
    ops, _keyfile = ck
    with pytest.raises(SystemExit):
        ops.main(["--help"])
    assert "PRINTS A SECRET" in " ".join(capsys.readouterr().out.split())


def test_main_signs_the_walk_of_its_own_principal_book(ck, monkeypatch, tmp_path):
    """An index with INDEX_REQUIRE_LIST_AUTH=1 lists a book only for a proven reader: main hands the walk a signer
    whose headers prove this seat for its principal book."""
    from content import reqauth
    from substrateinterface import Keypair
    ops, keyfile = ck
    got = []
    monkeypatch.setattr(ops, "_find_grants_leaves",
                        lambda _i, _pb, _b, sign=None: got.append(sign()) or [(f"/keyring/{BOOK}.yobj", "kuri-FLAT")])
    ops.main([*_base(keyfile), "--out", str(tmp_path / "walk-test-keyring.json")])
    token = reqauth.RequestToken(**json.loads(got[0]["X-Mnem-Token"]))
    delegation = reqauth.Delegation(**json.loads(got[0]["X-Mnem-Delegation"]))
    assert token.book == PRINCIPAL_BOOK
    assert reqauth.verify_request(
        token, delegation, now=token.ts, chain_verify=lambda address, message, signature: Keypair(
            ss58_address=address).verify(message, "0x" + signature.removeprefix("0x"))) \
        == Keypair.create_from_mnemonic(MNEMONIC, ss58_format=42).ss58_address
