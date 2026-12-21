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


# ---- build plan N2: a custodian BORN post-quantum native ----------------------------------------------------

PQ_WORDS = sub.Keypair.generate_mnemonic(words=24)        # a random throwaway PQ seed, separate from WORDS


def _pq_dep(tmp_path, escrow):
    chain = MetariumFake()
    store = tmp_path / "store"
    cfg = default_config("local", storage_dir=str(store), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1)
    keyring = tmp_path / "dep-book-keyring.json"
    s = build_stack(cfg, chain_client=chain, content_key=bytes(32 * [3]),
                    keyring_paths=[str(keyring), str(tmp_path / "dep-book-keyring.backup.json")], escrow=escrow)
    s.provision_principal(KP.ss58_address, governs=True, role="custodian", committed_at="t",
                          sudo_signer=KP, addr_signer=KP)
    s.provision_book(KP.ss58_address, signer=KP)
    args = ["--rpc", "ws://fake", "--store", str(store), "--index-db", str(tmp_path / "scratch.db")]
    return chain, s, args, keyring


def _home_grant(s):
    from content.escrow import home_grant_path, read_escrow
    from content.keygrants import merge_grants
    home_cid, home_bk = s.escrow_home()
    book = s.open_book(home_bk, home_cid, key=s.key_for(home_bk))
    book.load(s.mnembook.channel_custodian_metadata(home_cid))
    assert home_grant_path(home_bk) in set(book.leaf_map())
    return merge_grants(read_escrow(book)[2], home_bk)


def test_a_born_native_custodians_first_home_grant_is_v2_to_its_pq_seed(tmp_path, capsys):
    """Review finding (1): the FIRST write to an empty home-grant leaf goes v2 to the PQ seed's hybrid key, never v1 to
    its X25519 key, and the drill with the PQ words passes only because it is v2."""
    from content.custodian_escrow import custodian_escrow_config
    from content.escrow import recovery_keypair_from_pq_seed
    from content.keygrants import scheme_for
    from content.keywrap import WRAP_SCHEME_V2
    cfg = custodian_escrow_config(KP, pq_seed=PQ_WORDS, pq_native_since="2026-12-17T00:00:00Z")
    chain, s, args, keyring = _pq_dep(tmp_path, cfg)
    _priv, pq_x = recovery_keypair_from_pq_seed(PQ_WORDS)
    leaf = _home_grant(s)
    assert scheme_for(leaf, pq_x) == WRAP_SCHEME_V2
    assert list(leaf["grants"]) == [pq_x.hex()]                     # no account-seed (v1) grant beside it
    rc, out = _run(chain, [*args, "--keyring", str(keyring), "--pq-words", "--custodian", KP.ss58_address],
                   capsys, words=PQ_WORDS)
    r = json.loads(out.out)
    assert rc == 0 and r["ok"] and r["home_grant_scheme"] == WRAP_SCHEME_V2
    assert all(c["opens"] and c["match"] for c in r["channels"])
    assert PQ_WORDS not in out.out + out.err
    # the account words no longer open the home key: it was never granted to them
    rc, out = _run(chain, [*args, "--keyring", str(keyring)], capsys)
    assert rc == 1 and not json.loads(out.out)["ok"]


def test_a_v1_grant_to_the_pq_key_fails_the_pq_drill_and_the_scheme_aware_plan_upgrades_it(tmp_path, capsys):
    """A v1 grant to the PQ seed's X25519 key opens with the PQ bundle too: the drill must still fail on it, and
    `plan_escrow`'s presence check must not count it as present (it re-plans the grant, v2)."""
    from content.custodian_escrow import custodian_escrow_config
    from content.escrow import home_grant_path, home_grant_yobj, recovery_keypair_from_pq_seed
    from content.keygrants import KEYGRANTS_YTYPE, scheme_for
    from content.keywrap import WRAP_SCHEME_V2
    chain, s, args, keyring = _pq_dep(tmp_path, False)             # minted with escrow off: no home grant yet
    cfg = custodian_escrow_config(KP, pq_seed=PQ_WORDS, pq_native_since="2026-12-17T00:00:00Z")
    s.escrow = cfg
    home = s.escrow_home()
    _priv, pq_x = recovery_keypair_from_pq_seed(PQ_WORDS)
    base, want = s.plan_escrow(home)
    grant_path = home_grant_path(home[1])
    v1 = home_grant_yobj(home[1], s.key_for(home[1]), pq_x, None)    # the bug the review found: v1 to the PQ key
    want[grant_path] = (v1, KEYGRANTS_YTYPE, home[1])
    s.apply_escrow(home, base, want)
    assert scheme_for(_home_grant(s), pq_x) != WRAP_SCHEME_V2
    rc, out = _run(chain, [*args, "--keyring", str(keyring), "--pq-words", "--custodian", KP.ss58_address],
                   capsys, words=PQ_WORDS)
    r = json.loads(out.out)
    assert rc == 1 and not r["ok"] and r["home_grant_scheme"] != WRAP_SCHEME_V2
    assert all(c["opens"] for c in r["channels"])                   # it OPENS: only the scheme check fails it
    base, want = s.plan_escrow(home)
    assert grant_path in want                                       # not "present": it is v1
    s.apply_escrow(home, base, want)
    assert scheme_for(_home_grant(s), pq_x) == WRAP_SCHEME_V2
    rc, out = _run(chain, [*args, "--keyring", str(keyring), "--pq-words", "--custodian", KP.ss58_address],
                   capsys, words=PQ_WORDS)
    assert rc == 0 and json.loads(out.out)["ok"]
    assert grant_path not in s.plan_escrow(home)[1]                 # now present AND v2: nothing to do


def test_an_account_seed_config_meeting_a_v2_home_leaf_is_refused(tmp_path):
    """A missed call site (still `from_signer`) after a custodian went post-quantum: core refuses the v1 add."""
    from content.custodian_escrow import custodian_escrow_config
    from content.escrow import EscrowError
    cfg = custodian_escrow_config(KP, pq_seed=PQ_WORDS, pq_native_since="2026-12-17T00:00:00Z")
    chain, s, args, keyring = _pq_dep(tmp_path, cfg)
    s.escrow = EscrowConfig.from_signer(KP)
    with pytest.raises(EscrowError, match="post-quantum"):
        s.plan_escrow(s.escrow_home())


def test_pq_words_drill_needs_the_custodian(dep, capsys):
    chain, s, args, keyring, _tmp = dep
    with pytest.raises(SystemExit, match="--custodian"):
        drill.main([*args, "--pq-words"], chain_client=chain, stdin=io.StringIO(PQ_WORDS + "\n"))
