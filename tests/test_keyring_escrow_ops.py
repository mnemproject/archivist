"""ops/keyring-escrow.py — bring a PRE-K2 deployment's keyring onto the chain: check → stage → push, over the
faithful MetariumFake with a real 12-word custodian keypair."""
import base64
import importlib.util
import io
import json
import os
import pathlib

import pytest

from _metarium_fake import MetariumFake
from bootstrap.plan import default_config
from bootstrap.stack import build_stack

sub = pytest.importorskip("substrateinterface")
REPO = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ops_keyring_escrow", REPO / "ops" / "keyring-escrow.py")
ops = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ops)

WORDS = sub.Keypair.generate_mnemonic()
KP = sub.Keypair.create_from_mnemonic(WORDS, ss58_format=42)
@pytest.mark.parametrize("n", [12, 24])
def test_read_words_takes_a_12_or_a_24_word_custodian(n):
    words = sub.Keypair.generate_mnemonic(words=n)
    assert ops.read_words(io.StringIO(words + "\n")) == words


def _lose_key(s, book_uuid):
    """The crash these tests replay: the first key never reached the keyring, in memory OR on disk. The stack
    saves with merge=True, so a key popped from memory alone is read back from the file and a re-mint is
    (rightly) refused as a conflict; the files must lose it too."""
    s.keyring._keys.pop(book_uuid)
    for p in s.keyring_paths:
        if os.path.exists(p):
            disk = type(s.keyring).load(p)
            disk._keys.pop(book_uuid, None)
            disk.save(p)


def test_read_words_refuses_a_short_line():
    with pytest.raises(SystemExit):
        ops.read_words(io.StringIO("only three words\n"))


SEED = b"validator session seed \x00\x01\x02 not a real one"


@pytest.fixture
def dep(tmp_path):
    """A deployment founded BEFORE K2 (escrow off): a principal book, a request book, three more books, the
    keyring persisted to a file. Returns (chain, args-prefix)."""
    chain = MetariumFake()
    store = tmp_path / "store"
    cfg = default_config("local", storage_dir=str(store), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1)
    keyring = tmp_path / "dep-book-keyring.json"
    s = build_stack(cfg, chain_client=chain, content_key=bytes(32 * [3]),
                    keyring_paths=[str(keyring), str(tmp_path / "dep-book-keyring.backup.json")], escrow=False)
    s.provision_principal(KP.ss58_address, governs=True, role="custodian", committed_at="t",
                          sudo_signer=KP, addr_signer=KP)
    for _ in range(3):
        s.provision_book(KP.ss58_address, signer=KP)
    secret = tmp_path / "seed"
    secret.write_bytes(SEED)
    args = ["--rpc", "ws://fake", "--store", str(store), "--keyring", str(keyring),
            "--custodian", KP.ss58_address, "--index-db", str(tmp_path / "scratch.db")]
    return chain, args, tmp_path, secret, s


def _run(chain, argv, words=WORDS, capsys=None):
    rc = ops.main(argv, chain_client=chain, stdin=io.StringIO(words + "\n"))
    out = capsys.readouterr().out if capsys else ""
    return rc, out


def test_check_stage_push_then_check_is_clean_and_the_words_open_everything(dep, capsys):
    chain, args, tmp, secret, s = dep
    rc, out = _run(chain, ["check", *args], capsys=capsys)
    r = json.loads(out)
    assert rc == 1 and len(r["missing"]) == 4 and r["home_grant_recipients"] == [] and r["escrowed"] == 0

    stage = str(tmp / "stage.json")
    rc, out = _run(chain, ["stage", *args, "--stage", stage,
                           "--secret", f"test-chain-validator-1-session:validator-session-seed:{secret}"],
                   capsys=capsys)
    assert rc == 0 and json.loads(out)["staged"] == 6          # 4 books + home grant + the seed
    assert (pathlib.Path(stage).stat().st_mode & 0o777) == 0o600
    before = chain.custodian_metadata.get(1)

    rc, out = _run(chain, ["push", *args, "--stage", stage], capsys=capsys)
    r = json.loads(out)
    assert rc == 0, r
    assert r["mismatched"] == [] and r["failed"] == [] and r["opened_books"] == 5
    assert r["opened_secrets"] == ["test-chain-validator-1-session"]
    assert chain.custodian_metadata[1] != before

    rc, out = _run(chain, ["check", *args], capsys=capsys)
    r = json.loads(out)
    assert rc == 0 and r["missing"] == [] and r["escrowed"] == 4 and len(r["home_grant_recipients"]) == 1
    assert r["secrets"] == ["test-chain-validator-1-session"]


def test_a_rerun_stages_nothing(dep, capsys):
    chain, args, tmp, _secret, _s = dep
    _run(chain, ["stage", *args, "--stage", str(tmp / "a.json")], capsys=capsys)
    _run(chain, ["push", *args, "--stage", str(tmp / "a.json")], capsys=capsys)
    rc, out = _run(chain, ["stage", *args, "--stage", str(tmp / "b.json")], capsys=capsys)
    assert rc == 0 and json.loads(out)["staged"] == 0


def test_the_wrong_words_refuse_before_anything_is_staged(dep, capsys):
    chain, args, tmp, _secret, _s = dep
    with pytest.raises(SystemExit, match="not the custodian"):
        _run(chain, ["stage", *args, "--stage", str(tmp / "x.json")], words=sub.Keypair.generate_mnemonic())
    assert not (tmp / "x.json").exists()


def test_the_staged_batch_holds_no_key_or_secret_in_any_encoding(dep, capsys):
    chain, args, tmp, secret, s = dep
    stage = tmp / "stage.json"
    _run(chain, ["stage", *args, "--stage", str(stage),
                 "--secret", f"v1:validator-session-seed:{secret}"], capsys=capsys)
    blob = stage.read_bytes()
    keys = [s.key_for(b) for b in s.keyring.book_uuids()] + [SEED]
    for k in keys:
        for enc in (k, k.hex().encode(), k.hex().upper().encode(), base64.b64encode(k)):
            assert enc not in blob


def test_push_refuses_when_the_home_book_moved_since_staging(dep, capsys):
    chain, args, tmp, _secret, s = dep
    stage = str(tmp / "stage.json")
    _run(chain, ["stage", *args, "--stage", stage], capsys=capsys)
    from content.book_id import book_uuid
    home = s.open_book(book_uuid(s.mnembook.genesis_hash(), 1), 1)    # another writer moves ch1
    if chain.custodian_metadata.get(1):
        home.load(chain.custodian_metadata[1])
    home.define_type({"$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
                      "$role": "type-definition", "name": "note", "label": "Note", "description": "n",
                      "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
                      "schema": {"type": "object", "properties": {}, "required": []}}, signer=KP)
    home.anchor(signer=KP, committed_at="t5")
    with pytest.raises(SystemExit, match="moved since staging"):
        _run(chain, ["push", *args, "--stage", stage])


def test_check_prints_no_key_material(dep, capsys):
    chain, args, tmp, _secret, s = dep
    _run(chain, ["stage", *args, "--stage", str(tmp / "s.json")], capsys=capsys)
    _run(chain, ["push", *args, "--stage", str(tmp / "s.json")], capsys=False)
    out = capsys.readouterr()
    text = (out.out + out.err).encode()
    for b in s.keyring.book_uuids():
        k = s.key_for(b)
        assert k.hex().encode() not in text and base64.b64encode(k) not in text


def test_check_flags_a_stale_entry_and_stage_push_supersede_it(dep, capsys):
    """A re-mint after a crash leaves an escrow entry holding the OLD key: check says so, stage+push fix it."""
    chain, args, tmp, _secret, s = dep
    _run(chain, ["stage", *args, "--stage", str(tmp / "a.json")], capsys=capsys)
    _run(chain, ["push", *args, "--stage", str(tmp / "a.json")], capsys=capsys)
    victim = sorted(s.keyring.book_uuids())[-1]
    _lose_key(s, victim)
    s.mint_book_key(victim)                           # escrow is off on this stack: only the keyring moves
    rc, out = _run(chain, ["check", *args], capsys=capsys)
    r = json.loads(out)
    assert rc == 1 and r["stale"] == [victim] and r["missing"] == []
    with pytest.raises(SystemExit, match="STALE"):                # never superseded unasked
        _run(chain, ["stage", *args, "--stage", str(tmp / "x.json")])
    rc, out = _run(chain, ["stage", *args, "--stage", str(tmp / "b.json"), "--supersede", victim], capsys=capsys)
    assert rc == 0 and json.loads(out)["staged"] == 1
    rc, out = _run(chain, ["push", *args, "--stage", str(tmp / "b.json")], capsys=capsys)
    assert rc == 0 and json.loads(out)["mismatched"] == []
    rc, out = _run(chain, ["check", *args], capsys=capsys)
    assert rc == 0 and json.loads(out)["stale"] == []


def test_an_older_keyring_never_overwrites_a_correct_chain_entry(dep, capsys):
    """The SanDisk case: a keyring copy OLDER than a re-mint. The chain holds the key that seals the book's
    content; the old keyring holds a dead one. stage --supersede must REFUSE, not replace."""
    chain, args, tmp, _secret, s = dep
    _run(chain, ["stage", *args, "--stage", str(tmp / "a.json")], capsys=capsys)
    _run(chain, ["push", *args, "--stage", str(tmp / "a.json")], capsys=capsys)
    victim = sorted(s.keyring.book_uuids())[-1]
    cid = s.mnembook.channel_for_book(victim)
    s.commit(victim, "/doc.txt", b"sealed with the current key", int(cid), key=s.key_for(victim),
             signer=KP, committed_at="t9")
    old = tmp / "old-book-keyring.json"
    from content.keyring import KeyRing
    kr = KeyRing.load(str(tmp / "dep-book-keyring.json"))
    kr.set(victim, bytes(32 * [9]))                              # the stale copy: a key that seals nothing
    kr.save(str(old))
    old_args = [a if a != str(tmp / "dep-book-keyring.json") else str(old) for a in args]
    with pytest.raises(SystemExit, match="older than the chain"):
        _run(chain, ["stage", *old_args, "--stage", str(tmp / "c.json"), "--supersede", victim])
    assert not (tmp / "c.json").exists()


def test_build_works_on_a_flat_keyring_with_no_inventory_and_no_default(dep, capsys):
    """A deployment keyring is per-book: no `inventory` entry, no catch-all default. build() keyed the
    stack's inventory on the literal `inventory` and raised KeyError on exactly this shape."""
    chain, args, tmp, _secret, s = dep
    from content.keyring import KeyRing
    flat = KeyRing({b: s.key_for(b) for b in s.keyring.book_uuids()})
    assert not flat.has("inventory")
    path = tmp / "flat-book-keyring.json"
    flat.save(str(path))
    flat_args = [a if a != str(tmp / "dep-book-keyring.json") else str(path) for a in args]
    rc, out = _run(chain, ["check", *flat_args], capsys=capsys)
    assert json.loads(out)["home"]["channel"] == 1


def test_an_undecided_arbitration_refuses(dep, capsys):
    """A wrong --store makes every blob unreadable — that must REFUSE, never fall back to --supersede alone."""
    chain, args, tmp, _secret, s = dep
    _run(chain, ["stage", *args, "--stage", str(tmp / "a.json")], capsys=capsys)
    _run(chain, ["push", *args, "--stage", str(tmp / "a.json")], capsys=capsys)
    victim = sorted(s.keyring.book_uuids())[-1]
    cid = s.mnembook.channel_for_book(victim)
    s.commit(victim, "/doc.txt", b"sealed content", int(cid), key=s.key_for(victim), signer=KP, committed_at="t9")
    _lose_key(s, victim)
    s.mint_book_key(victim)                                      # stale on chain now, and the book HAS content
    import shutil
    victim_dir = next(p for p in (tmp / "store").rglob(victim) if p.is_dir())
    shutil.rmtree(victim_dir)                                    # the store no longer holds the book's blobs
    with pytest.raises(SystemExit, match="cannot tell which key"):
        _run(chain, ["stage", *args, "--stage", str(tmp / "u.json"), "--supersede", victim])
    assert not (tmp / "u.json").exists()


def test_content_under_both_keys_keeps_the_chain_key(dep, capsys):
    """An already-broken re-mint: some content sealed under the old (chain-escrowed) key, some under the new.
    Whichever leaf happens to open first, any content under the chain's key must block the supersede."""
    chain, args, tmp, _secret, s = dep
    _run(chain, ["stage", *args, "--stage", str(tmp / "a.json")], capsys=capsys)
    _run(chain, ["push", *args, "--stage", str(tmp / "a.json")], capsys=capsys)
    victim = sorted(s.keyring.book_uuids())[-1]
    cid = int(s.mnembook.channel_for_book(victim))
    s.commit(victim, "/z-old.txt", b"under the chain key", cid, key=s.key_for(victim), signer=KP, committed_at="t1")
    _lose_key(s, victim)
    s.mint_book_key(victim)
    s.commit(victim, "/a-new.txt", b"under the keyring key", cid, key=s.key_for(victim), signer=KP,
             committed_at="t2")
    with pytest.raises(SystemExit, match="older than the chain"):
        _run(chain, ["stage", *args, "--stage", str(tmp / "m.json"), "--supersede", victim])
