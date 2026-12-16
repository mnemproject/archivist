"""`arann sign` runs for hours beside the console; a toolbox restart must not end it (found by the local
console's end-to-end run, 2026-12-05: it exited on the first refused connection)."""
from arann import cli


def test_sign_waits_for_a_toolbox_that_went_away(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "words")
    monkeypatch.setattr(cli, "_signers_from_words", lambda m, phrase: {})
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)
    answers = iter(["down", "down", "up", "stop"])

    def toolbox(m, method, path, body=None, timeout=30.0):
        what = next(answers)
        if what == "down":
            raise cli.ToolboxUnreachable("tool: home's toolbox is not answering on 127.0.0.1:8073")
        if what == "up":
            return 204, None
        raise KeyboardInterrupt
    monkeypatch.setattr(cli, "_toolbox_call", toolbox)
    assert cli.main(["sign", "home"]) == 0
    out = capsys.readouterr()
    assert out.err.count("waiting for it") == 1            # said once, not on every retry
    assert "the toolbox is back" in out.out


def test_a_one_shot_tool_call_still_ends_with_the_message():
    assert issubclass(cli.ToolboxUnreachable, SystemExit)
