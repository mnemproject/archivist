"""`arann begin <dep> --existing` on an archive that runs in Google Cloud: how a founding that stopped is finished."""
import pytest

from arann import checklist as cl, cli, found as fnd
from arann.keys import SINGLE, derive
from checklist_world import ADDR, DEP, PROJECT, World

ROOT = " ".join(["abandon"] * 23 + ["art"])


@pytest.fixture
def placed(tmp_path, monkeypatch):
    """Everything before founding installed, by the real apply, so the placement record is the real one."""
    monkeypatch.setitem(World.make_chain.__globals__, "ADDR", derive(ROOT, authority=SINGLE).sudo_address)
    w = World(tmp_path, monkeypatch)
    w.to_media(monkeypatch)
    w.order = []
    monkeypatch.setattr(cli, "cmd_up", lambda a: w.order.append("up") or 0)
    monkeypatch.setattr(cli, "_recover", lambda m, phrase: w.order.append("recovery") or 0)
    w.words = tmp_path / "words"
    w.words.write_text(ROOT)
    w.words.chmod(0o600)
    return w


def begin(w, *more):
    return cli.main(["begin", DEP, "--phrase-file", str(w.words), *more])


def test_a_founding_that_stopped_before_the_runtime_key_is_finished(placed, monkeypatch, capsys):
    w = placed
    w.found(runtime_seated=False)
    seen = {}

    def finish(**kw):
        seen.update(kw)
        w.found()
        w.order.append("runtime")
        return {"seated": [4, 5]}
    monkeypatch.setattr(fnd, "finish_runtime", finish)
    monkeypatch.setattr(cli, "_ours_and_running", lambda m: None)
    monkeypatch.setattr(fnd, "write_room_join", lambda **kw: seen.update(room=kw) or w.order.append("room") or {
        "identity": "x", "packet": {"rpc": "", "content_index": "", "media": ""}})

    def never(*a, **k):
        raise AssertionError("it asked where the services run: a cloud archive's settings already say")
    monkeypatch.setattr("builtins.input", never)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    assert begin(w) == 0
    assert w.order == ["up", "runtime", "recovery", "room"]                 # nothing to fetch or build on this computer
    assert seen["rpc_ws"].startswith("ws://127.0.0.1:")                     # the chain, through the tunnel `up` opened
    assert seen["room"]["content_index"] == f"https://index-dot-{PROJECT}.appspot.com"     # not a port nothing answers on
    assert seen["room"]["media"].startswith("http://127.0.0.1:")
    assert w.archive().turn(cl.BY_ID["founding"], set())["command"] == "arann install demo keys-backup"


@pytest.mark.parametrize("seated,order", [(False, ["up", "runtime", "directory", "recovery"]), (True, ["up", "directory", "recovery"])])
def test_the_people_directory_is_finished_after_the_runtime_key_and_before_the_recovery_check(placed, monkeypatch, seated, order):
    w = placed
    w.found(runtime_seated=seated, directory=None)
    monkeypatch.setattr(cli, "_ours_and_running", lambda m: None)
    monkeypatch.setattr(cli, "cmd_room", lambda a: 0)
    monkeypatch.setattr(fnd, "finish_runtime", lambda **kw: w.order.append("runtime") or {"seated": [4, 5]})
    monkeypatch.setattr(fnd, "finish_directory", lambda **kw: w.order.append("directory") or {"channel_id": 9})
    assert begin(w) == 0 and w.order[:len(order)] == order


def test_a_founding_that_stopped_before_the_seat_repairs_it_first(placed, monkeypatch):
    w = placed
    w.found()
    (w.data / "watchlist.json").unlink()
    monkeypatch.setattr(fnd, "repair_vault", lambda **kw: w.order.append("vault") or "x")
    monkeypatch.setattr(cli, "cmd_room", lambda a: 0)
    assert begin(w) == 0 and w.order[:2] == ["vault", "up"]


def test_begin_before_the_services_are_installed_points_at_the_checklist(tmp_path, monkeypatch, capsys):
    w = World(tmp_path, monkeypatch)
    w.words = tmp_path / "words"
    w.words.write_text(ROOT)
    w.words.chmod(0o600)
    assert begin(w) == 1
    assert "arann checklist demo" in capsys.readouterr().err and not (w.data / "chain").exists()


def test_a_preset_is_not_chosen_for_a_cloud_archive(placed, capsys):
    assert begin(placed, "--preset", "1") == 1 and "no preset to choose" in capsys.readouterr().err
    assert not (placed.data / "config.json").exists() and ADDR


def test_begin_does_not_found_over_a_connection_that_drops(placed, monkeypatch, capsys):
    w = placed
    monkeypatch.setattr(cli, "_ours_and_running", lambda m, tries=1: None)

    def lost(*a, **k):
        raise TimeoutError("timed out")
    monkeypatch.setattr(cli.chain, "rpc", lost)
    monkeypatch.setattr(cli, "_do_found", lambda m, phrase: w.order.append("sign") or 0)
    assert begin(w) == 1 and "sign" not in w.order and "nothing was signed" in capsys.readouterr().err
