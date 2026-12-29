"""A3: child phrases, the word confirmation, begin's re-run rules, the founding state machine."""
import json
import os

import pytest

from arann import cli, found
from arann.found import child_phrase

DEV = "bottom drive obey lake curtain smoke basket hold race lonely fit walk"
ROOT24 = " ".join(["abandon"] * 23 + ["art"])    # a public BIP-39 test vector: a founding needs a 24-word root (PD6a)


def test_child_phrases_are_valid_deterministic_and_distinct():
    from substrateinterface import Keypair
    c1 = child_phrase(DEV, "custodian")
    assert c1 == child_phrase(DEV, "custodian")                  # the root re-derives it
    assert Keypair.validate_mnemonic(c1) and len(c1.split()) == 24     # v2 (D9): 24 words even from a 12-word root
    assert c1 != child_phrase(DEV, "operator")                   # roles are independent
    assert c1 != DEV
    assert child_phrase("  " + DEV.replace(" ", "   ") + "\n", "custodian") == c1      # whitespace-insensitive


def test_child_phrase_is_pinned():
    """A fixed vector (re-derived independently in review), so a change to the derivation — which would
    orphan every archive's custodian — cannot slip in."""
    from substrateinterface import Keypair
    kp = Keypair.create_from_mnemonic(child_phrase(DEV, "custodian"), ss58_format=42)
    assert kp.ss58_address == PINNED


def test_a_24_word_root_derives_a_24_word_custodian_child():
    """A root minted now is 24 words, and so is its custodian's child phrase (D9): all 256 bits of the digest,
    so the custodian is as strong as the root behind it."""
    from substrateinterface import Keypair
    root = Keypair.generate_mnemonic(words=24)
    c = child_phrase(root, "custodian")
    assert Keypair.validate_mnemonic(c) and len(c.split()) == 24
    assert c == child_phrase(root, "custodian") and c != child_phrase(DEV, "custodian")


def test_child_phrase_is_v2():
    """The derivation's tag and the vault backup note name v2, so a v1-derived (12-word) archive is recognisable."""
    assert found.CHILD_TAG == b"arann/child-phrase/v2"
    assert "arann child phrase v2" in found.BACKUP_NOTE


def test_an_invalid_root_is_refused():
    with pytest.raises(ValueError):
        child_phrase("not a real phrase at all", "custodian")


def test_confirm_words_needs_every_asked_word():
    words = DEV.split()
    asked = []

    def right(prompt):
        pos = int(prompt.split()[1]) - 1
        asked.append(pos)
        return words[pos]
    assert cli._confirm_words(words, ask=right) is True
    assert len(set(asked)) == 3
    assert cli._confirm_words(words, ask=lambda p: "wrong") is False


def test_confirm_words_asks_across_all_24_of_a_new_root():
    """A 24-word root is checked across the whole paper, not only its first half."""
    from substrateinterface import Keypair
    words = Keypair.generate_mnemonic(words=24).split()
    asked = set()

    def right(prompt):
        pos = int(prompt.split()[1]) - 1
        asked.add(pos)
        return words[pos]
    for _ in range(40):                                   # 3 of 24 each time: P(never past 12) ≈ 1e-11
        assert cli._confirm_words(words, ask=right) is True
    assert max(asked) >= 12


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    return tmp_path / "home" / "arann"


@pytest.mark.parametrize("stdin_tty,stdout_tty", [(False, True), (True, False)])
def test_begin_needs_both_sides_to_be_a_terminal(home, monkeypatch, capsys, stdin_tty, stdout_tty):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: stdin_tty, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: stdout_tty, raising=False)
    shown = []
    monkeypatch.setattr(cli, "_show_words", lambda words: shown.append(words))
    assert cli.main(["begin", "home"]) == 1
    assert "needs a real terminal" in capsys.readouterr().err
    assert shown == []


def _fake_chain(home, sudo="5Someone"):
    (home / "chain").mkdir(parents=True)
    (home / "chain" / "spec.raw.json").write_text("{}")
    (home / "chain" / "keys.public.json").write_text(json.dumps({"name": "home", "sudo": sudo}))


def test_begin_never_mints_new_words_over_an_existing_chain(home, monkeypatch, capsys):
    _fake_chain(home)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    shown = []
    monkeypatch.setattr(cli, "_show_words", lambda words: shown.append(words))
    assert cli.main(["begin", "home"]) == 1
    assert "already has its recovery words" in capsys.readouterr().err
    assert shown == []


def test_begin_mints_and_shows_24_words(home, monkeypatch):
    """A NEW archive's root phrase is 24 words (content.seed_words, owner 2026-12-05); a failed confirm makes
    nothing."""
    from substrateinterface import Keypair
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    shown = []
    monkeypatch.setattr(cli, "_show_words", lambda words: shown.append(words))
    monkeypatch.setattr(cli, "_confirm_words", lambda words: False)
    assert cli.main(["begin", "home"]) == 1
    assert len(shown) == 1 and len(shown[0]) == 24
    assert Keypair.validate_mnemonic(" ".join(shown[0]))


def test_show_words_prints_every_word_of_a_24_word_phrase(monkeypatch, capsys):
    from substrateinterface import Keypair
    words = Keypair.generate_mnemonic(words=24).split()
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    cli._show_words(words)
    out = capsys.readouterr().out
    assert "YOUR 24 WORDS" in out
    assert all(f"{i + 1:>2}. {w}" in out for i, w in enumerate(words))


def test_begin_refuses_words_that_are_not_this_archives(home, tmp_path, capsys):
    _fake_chain(home, sudo="5NotTheDevSudo")
    f = tmp_path / "words"
    f.write_text(DEV)
    os.chmod(f, 0o600)
    assert cli.main(["begin", "home", "--phrase-file", str(f)]) == 1
    assert "not this archive's" in capsys.readouterr().err


def test_a_started_founding_is_refused_with_the_way_out(tmp_path):
    places = found.Places(tmp_path)
    places.started.write_text("{}")
    with pytest.raises(found.FoundError, match="arann chain reset home --confirm home"):
        found.found(deployment="home", data=tmp_path, rpc_ws="ws://127.0.0.1:9944", genesis="0xabc", phrase=DEV)


def test_founding_never_runs_twice(tmp_path):
    found.Places(tmp_path).save({"deployment": "home"})
    with pytest.raises(found.FoundError, match="already founded"):
        found.found(deployment="home", data=tmp_path, rpc_ws="ws://127.0.0.1:9944", genesis="0xabc", phrase=DEV)


def test_founding_refuses_a_non_local_object_store(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "https://storage.googleapis.com")
    with pytest.raises(found.FoundError, match="this machine's object store"):
        found.found(deployment="home", data=tmp_path, rpc_ws="ws://127.0.0.1:9944", genesis="0xabc", phrase=DEV)
    monkeypatch.delenv("STORAGE_EMULATOR_HOST")
    with pytest.raises(found.FoundError, match="this machine's object store"):
        found.found(deployment="home", data=tmp_path, rpc_ws="ws://127.0.0.1:9944", genesis="0xabc", phrase=DEV)


def test_a_synced_vault_is_refused_before_anything_on_chain(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://127.0.0.1:4443")
    synced = os.path.expanduser("~/Desktop/arann-test-vault-never-created")
    with pytest.raises(found.FoundError, match="cloud-synced"):
        found.found(deployment="home", data=tmp_path, rpc_ws="ws://127.0.0.1:9944", genesis="0xabc", phrase=ROOT24,
                    operator_vault=synced)
    assert not os.path.exists(synced)


@pytest.mark.parametrize("output,code,ok", [
    (json.dumps({"ok": True, "compared": True, "channels": [{"channel": 1}]}), 0, True),
    (json.dumps({"ok": True, "compared": False, "channels": [{"channel": 1}]}), 0, False),   # opened, not compared
    (json.dumps({"ok": True, "compared": True, "channels": []}), 0, False),                 # nothing checked
    (json.dumps({"ok": True, "compared": True, "channels": [{"channel": 1}]}), 1, False),   # nonzero exit
    ("not json", 0, False),
])
def test_the_drill_verdict_is_strict(output, code, ok):
    assert found.judge_drill(output, code)["ok"] is ok


def test_drop_placeholder_keeps_only_real_books(tmp_path):
    from content.keyring import KeyRing
    p = tmp_path / "home-custodian-keyring.json"
    KeyRing({"inventory": b"\x01" * 32, "11111111-1111-5111-8111-111111111111": b"\x02" * 32}).save(str(p))
    found.drop_placeholder([str(p)], "inventory")
    ring = KeyRing.load(str(p))
    assert ring.book_uuids() == ["11111111-1111-5111-8111-111111111111"]
    with pytest.raises(KeyError):
        ring.key_for("inventory")


def test_reset_sets_this_foundings_vault_keyring_aside_and_no_other(tmp_path, monkeypatch):
    """Found live: a founding stopped half way left its keys in the vault, and the next one refused over them."""
    from content.keyring import KeyRing
    from content.vault import vault_path
    monkeypatch.setenv("MNEM_VAULT", str(tmp_path / "vault"))
    places = found.Places(tmp_path / "data")
    places.keys_dir.mkdir(parents=True)
    KeyRing({"inventory": b"\x01" * 32}).save(str(places.keyring("home")))
    ours, other = (vault_path(who="custodian", deployment="home", purpose="keyring", identity=ident) for ident in ("custodian--ours", "custodian--other"))
    for path, key in ((ours, b"\x01"), (other, b"\x02")):
        found.Path(path).parent.mkdir(parents=True)
        KeyRing({"inventory": key * 32}).save(str(path))
    torn = found.Path(vault_path(who="custodian", deployment="home", purpose="keyring", identity="custodian--a-torn"))
    torn.parent.mkdir(parents=True)
    torn.write_text('{"keys": ')                                    # another identity's, unreadable: the reset still finishes
    done = found.reset_founding(tmp_path / "data", tmp_path / "chain", "arann_home")
    assert torn.read_text() == '{"keys": ' and any(str(torn) in d and "could not be read" in d for d in done)
    assert not places.keys_dir.exists()                             # the last step ran
    assert not found.Path(ours).exists() and KeyRing.load(str(other)).key_for("inventory") == b"\x02" * 32
    aside, = found.Path(ours).parent.glob("*.before-reset-*")
    assert KeyRing.load(str(aside)).key_for("inventory") == b"\x01" * 32 and any(str(aside) in d for d in done)
    KeyRing({"inventory": b"\x03" * 32}).save(str(ours))           # the next founding's


def test_reset_removes_the_chain_db_and_founding_state_and_moves_keys_aside(tmp_path, monkeypatch):
    chain_root = tmp_path / "chain"
    db = chain_root / "chains" / "arann_home" / "db"
    db.mkdir(parents=True)
    (chain_root / "spec.raw.json").write_text("{}")
    places = found.Places(tmp_path)
    places.started.write_text("{}")
    places.index_db.write_text("x")
    places.keys_dir.mkdir()
    (places.keys_dir / "home-custodian-keyring.json").write_text("{}")
    monkeypatch.setenv("MNEM_VAULT", str(tmp_path / "vault"))
    found.reset_founding(tmp_path, chain_root, "arann_home")
    assert not db.exists() and not places.started.exists() and not places.index_db.exists()
    assert (chain_root / "spec.raw.json").exists()                     # the person's spec stays
    assert not places.keys_dir.exists()
    assert len(list(tmp_path.glob("keys.before-reset-*"))) == 1


def test_chain_reset_needs_the_name_again(home, capsys):
    assert cli.main(["chain", "reset", "home"]) == 1
    assert "--confirm home" in capsys.readouterr().err
PINNED = "5H985LTePwhjtTZNc3xn9QeRibCRg341ph6YYJ7T8HgQTfdF"     # v2 (D9); v1 was 5CK1VYyuXoSgMqqwymrF3NeLzExAmGifvAKhqrRJ647rwnFJ
