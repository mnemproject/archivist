"""Handover 2026-12-19, "known low follow-ups": small refusals and the tests that were missing."""
import os

import pytest

from arann import cli

ROOT12 = "bottom drive obey lake curtain smoke basket hold race lonely fit walk"   # Substrate's public dev phrase
ROOT24 = " ".join(["abandon"] * 23 + ["art"])


def _words(tmp_path, text):
    f = tmp_path / "words"
    f.write_text(text)
    os.chmod(f, 0o600)
    return str(f)


def test_begin_existing_refuses_a_12_word_root_for_a_new_archive_before_anything_is_built(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    built = []
    monkeypatch.setattr(cli, "cmd_fetch", lambda a: built.append("fetch") or 0)
    monkeypatch.setattr(cli, "cmd_up", lambda a: built.append("up") or 0)
    from arann import chain
    monkeypatch.setattr(chain, "init", lambda **k: built.append("chain-init"))
    assert cli.main(["begin", "home", "--phrase-file", _words(tmp_path, ROOT12)]) == 1
    err = capsys.readouterr().err
    assert "24-word" in err and "12 words" in err and "Nothing was made" in err
    assert built == [] and not (tmp_path / "home" / "arann" / "chain" / "spec.raw.json").exists()


def test_begin_still_continues_an_already_founded_12_word_archive(tmp_path, monkeypatch):
    """The refusal is for a NEW founding only: an archive founded with 12 words keeps its root."""
    import json
    from arann.keys import derive
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    home = tmp_path / "home" / "arann"
    (home / "chain").mkdir(parents=True)
    (home / "chain" / "spec.raw.json").write_text("{}")
    (home / "chain" / "keys.public.json").write_text(json.dumps({"name": "home", "sudo": derive(ROOT12).sudo_address}))
    (home / "founding.json").write_text(json.dumps({"deployment": "home", "recovery": {"ok": True}}))
    (home / "watchlist.json").write_text("[]")
    from arann import found
    monkeypatch.setattr(found, "seat_complete", lambda data: True)
    monkeypatch.setattr(cli, "cmd_fetch", lambda a: 0)
    monkeypatch.setattr(cli, "cmd_up", lambda a: 0)
    monkeypatch.setattr(cli, "_room_step", lambda a: 0)
    monkeypatch.setattr(cli, "_org_offer", lambda *a, **k: None)
    assert cli.main(["begin", "home", "--phrase-file", _words(tmp_path, ROOT12)]) == 0


def test_begin_refuses_a_12_word_root_when_a_chain_was_made_but_never_founded_and_names_the_way_out(
        tmp_path, monkeypatch, capsys):
    import json
    from arann.keys import derive
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    home = tmp_path / "home" / "arann"
    (home / "chain").mkdir(parents=True)
    (home / "chain" / "spec.raw.json").write_text("{}")
    (home / "chain" / "keys.public.json").write_text(json.dumps({"name": "home", "sudo": derive(ROOT12).sudo_address}))
    built = []
    monkeypatch.setattr(cli, "cmd_fetch", lambda a: built.append("fetch") or 0)
    monkeypatch.setattr(cli, "cmd_up", lambda a: built.append("up") or 0)
    assert cli.main(["begin", "home", "--phrase-file", _words(tmp_path, ROOT12)]) == 1
    err = capsys.readouterr().err
    assert "never founded" in err and "arann delete home" in err and "Nothing was made" not in err
    assert built == []
