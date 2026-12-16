"""ops/recovery-drill.py — every book key on a chain opens from the custodian's 12 words alone (or the one home
key), matched to the keyring by fingerprint, never printed. Over the faithful MetariumFake."""
import base64
import importlib.util
import io
import json
import pathlib

import pytest

from _metarium_fake import MetariumFake
from bootstrap.plan import default_config
from bootstrap.stack import build_stack
from content.escrow import EscrowConfig, escrow_leaf_path

sub = pytest.importorskip("substrateinterface")
REPO = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ops_recovery_drill", REPO / "ops" / "recovery-drill.py")
drill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drill)

WORDS = sub.Keypair.generate_mnemonic()
KP = sub.Keypair.create_from_mnemonic(WORDS, ss58_format=42)


@pytest.fixture
def dep(tmp_path):
    chain = MetariumFake()
    store = tmp_path / "store"
    cfg = default_config("local", storage_dir=str(store), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1)
    keyring = tmp_path / "dep-book-keyring.json"
    s = build_stack(cfg, chain_client=chain, content_key=bytes(32 * [3]),
                    keyring_paths=[str(keyring), str(tmp_path / "dep-book-keyring.backup.json")],
                    escrow=EscrowConfig.from_signer(KP))
    s.provision_principal(KP.ss58_address, governs=True, role="custodian", committed_at="t",
                          sudo_signer=KP, addr_signer=KP)
    for _ in range(2):
        s.provision_book(KP.ss58_address, signer=KP)
    args = ["--rpc", "ws://fake", "--store", str(store), "--index-db", str(tmp_path / "scratch.db")]
    return chain, s, args, keyring, tmp_path


def _run(chain, argv, capsys, words=WORDS):
    rc = drill.main(argv, chain_client=chain, stdin=io.StringIO(words + "\n"))
    return rc, capsys.readouterr()


def test_the_words_alone_open_every_channel_and_match_the_keyring(dep, capsys):
    chain, s, args, keyring, _tmp = dep
    rc, out = _run(chain, [*args, "--keyring", str(keyring)], capsys)
    r = json.loads(out.out)
    assert rc == 0 and r["ok"]
    assert len(r["channels"]) == 4 and all(c["opens"] and c["match"] for c in r["channels"])


def test_the_home_key_alone_opens_every_channel(dep, capsys, tmp_path):
    chain, s, args, keyring, tmp = dep
    from content.book_id import book_uuid
    hk = tmp / "home.key"
    hk.write_text(s.key_for(book_uuid(s.mnembook.genesis_hash(), 1)).hex())
    rc, out = _run(chain, [*args, "--keyring", str(keyring), "--home-key-file", str(hk),
                           "--custodian", KP.ss58_address], capsys, words="")
    assert rc == 0 and json.loads(out.out)["ok"]


def test_a_book_minted_without_escrow_fails_the_drill(dep, capsys):
    chain, s, args, keyring, tmp = dep
    s.escrow = False
    cid, bk, _k = s.provision_book(KP.ss58_address, signer=KP)
    rc, out = _run(chain, [*args, "--keyring", str(keyring)], capsys)
    r = json.loads(out.out)
    assert rc == 1 and not r["ok"]
    row = next(c for c in r["channels"] if c["channel"] == cid)
    assert row["opens"] is False and row["fp_keyring"] is not None


def test_a_tampered_entry_fails_the_drill(dep, capsys):
    chain, s, args, keyring, tmp = dep
    s.escrow = False
    cid, bk, _k = s.provision_book(KP.ss58_address, signer=KP)
    s.escrow = EscrowConfig.from_signer(KP)
    home = s.escrow_home()
    base, want = s.plan_escrow(home)
    y, yt, label = want[escrow_leaf_path(bk)]
    bad = dict(y, sealed=y["sealed"][:-4] + ("0000" if y["sealed"][-4:] != "0000" else "1111"))
    s.apply_escrow(home, base, {escrow_leaf_path(bk): (bad, yt, label)})
    rc, out = _run(chain, [*args, "--keyring", str(keyring)], capsys)
    r = json.loads(out.out)
    assert rc == 1 and bk in r["unopened_entries"]
    assert next(c for c in r["channels"] if c["channel"] == cid)["opens"] is False


def test_the_wrong_words_open_nothing(dep, capsys):
    chain, s, args, keyring, tmp = dep
    other = sub.Keypair.generate_mnemonic()
    with pytest.raises(SystemExit, match="not"):
        drill.main([*args, "--custodian", KP.ss58_address], chain_client=chain, stdin=io.StringIO(other + "\n"))


def test_a_sealed_secret_is_compared_and_a_wrong_copy_fails(dep, capsys):
    chain, s, args, keyring, tmp = dep
    home = s.escrow_home()
    base, want = s.plan_escrow(home, secrets={"v1-session": ("validator-session-seed", b"the seed")})
    s.apply_escrow(home, base, want)
    good, wrong = tmp / "good", tmp / "wrong"
    good.write_bytes(b"the seed")
    wrong.write_bytes(b"another seed")
    rc, out = _run(chain, [*args, "--keyring", str(keyring), "--compare-secret", f"v1-session:{good}"], capsys)
    assert rc == 0 and json.loads(out.out)["secrets"][0]["match"] is True
    rc, out = _run(chain, [*args, "--keyring", str(keyring), "--compare-secret", f"v1-session:{wrong}"], capsys)
    assert rc == 1 and json.loads(out.out)["secrets"][0]["match"] is False


def test_no_key_or_secret_bytes_reach_stdout_or_stderr(dep, capsys):
    chain, s, args, keyring, tmp = dep
    rc, out = _run(chain, [*args, "--keyring", str(keyring)], capsys)
    text = (out.out + out.err).encode()
    assert rc == 0
    for b in s.keyring.book_uuids():
        k = s.key_for(b)
        for enc in (k.hex().encode(), k.hex().upper().encode(), base64.b64encode(k)):
            assert enc not in text
    assert WORDS.encode() not in text


# ---- gate round 1 (#940 review) -------------------------------------------------------------------------

def test_the_disaster_path_runs_with_no_keyring_by_words_and_by_home_key(dep, capsys):
    """No keyring exists after a disaster. Both paths must run, open every channel, and say compared: false."""
    chain, s, args, keyring, tmp = dep
    rc, out = _run(chain, list(args), capsys)
    r = json.loads(out.out)
    assert rc == 0 and r["ok"] and r["compared"] is False and all(c["opens"] for c in r["channels"])
    from content.book_id import book_uuid
    hk = tmp / "home.key"
    hk.write_text("0x" + s.key_for(book_uuid(s.mnembook.genesis_hash(), 1)).hex().upper() + "\n")
    rc, out = _run(chain, [*args, "--home-key-file", str(hk), "--custodian", KP.ss58_address], capsys, words="")
    assert rc == 0 and json.loads(out.out)["ok"]


def test_a_comparison_keyring_that_holds_none_of_the_books_fails(dep, capsys):
    """Another tenant's keyring: nothing matches because nothing is THERE — that is a failure, not a pass."""
    chain, s, args, keyring, tmp = dep
    from content.keyring import KeyRing
    other = tmp / "other-book-keyring.json"
    KeyRing({"not-a-book-here": bytes(32 * [4])}).save(str(other))
    rc, out = _run(chain, [*args, "--keyring", str(other)], capsys)
    r = json.loads(out.out)
    assert rc == 1 and not r["ok"] and r["compared"] is True and all(c["match"] is False for c in r["channels"])


def test_write_keyring_writes_the_opened_keys_once_and_never_overwrites(dep, capsys):
    chain, s, args, keyring, tmp = dep
    from content.keyring import KeyRing
    out_path = tmp / "restored-book-keyring.json"
    rc, out = _run(chain, [*args, "--write-keyring", str(out_path)], capsys)
    assert rc == 0 and (out_path.stat().st_mode & 0o777) == 0o600
    restored = KeyRing.load(str(out_path))
    for b in s.keyring.book_uuids():
        assert restored.key_for(b) == s.key_for(b)
    with pytest.raises(SystemExit, match="never overwrites"):
        _run(chain, [*args, "--write-keyring", str(out_path)], capsys)
