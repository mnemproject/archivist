"""Port blocks (docs/chain-console-plan.md F2.2, arann plan A11): several deployments on one machine."""
from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import pytest
import yaml

from arann import ports
from arann.manifest import ManifestError, parse

TEMPLATE = Path(__file__).resolve().parents[1] / "arann" / "local.yaml"


def free(p):
    return False


def _manifest(tmp_path, offset=None, name="a"):
    raw = yaml.safe_load(TEMPLATE.read_text())
    if offset is not None:
        raw["spec"]["portOffset"] = offset
    return parse(raw, deployment=name, data=tmp_path / "d", tools_dir=tmp_path / "t", plat="darwin-arm64")


def all_ports(m):
    return {p for s in m.services for p in s.ports}


def test_block_zero_is_todays_ports_and_a_template_without_offset_is_unchanged(tmp_path):
    m = _manifest(tmp_path)
    assert all_ports(m) == set(ports.TEMPLATE_PORTS)
    assert m.exports["MNEM_RPC"] == "ws://127.0.0.1:9944"
    assert all_ports(_manifest(tmp_path, 0)) == set(ports.TEMPLATE_PORTS)


def test_an_offset_moves_every_port_everywhere_it_is_written(tmp_path):
    m = _manifest(tmp_path, 300)
    assert all_ports(m) == {p + 300 for p in ports.TEMPLATE_PORTS}
    text = json.dumps({"exports": dict(m.exports),
                       "services": [{"p": list(s.process), "e": dict(s.env), "h": [s.health.http, s.health.tcp]
                                     if s.health else None} for s in m.services]})
    for p in ports.TEMPLATE_PORTS:              # no block-0 port survives anywhere in the resolved manifest
        assert f":{p}" not in text and f"/{p}" not in text and f'"{p}"' not in text, p
    assert m.exports["MNEM_RPC"] == "ws://127.0.0.1:10244"


@pytest.mark.parametrize("bad", [-1, "100", True, 70000])
def test_a_bad_offset_is_refused(tmp_path, bad):
    with pytest.raises(ManifestError, match="portOffset"):
        _manifest(tmp_path, bad)


def test_an_offset_that_overflows_a_port_is_refused(tmp_path):
    with pytest.raises(ManifestError, match="not a port"):
        _manifest(tmp_path, 40000)              # 30333 + 40000 > 65535


def test_allocate_gives_disjoint_blocks_and_remembers_them(tmp_path):
    a = ports.allocate(tmp_path, "one", in_use=free)
    b = ports.allocate(tmp_path, "two", in_use=free)
    assert (a, b) == (0, ports.STEP)
    assert ports.allocate(tmp_path, "one", in_use=free) == 0          # the same block again
    assert ports.blocks(tmp_path) == {"one": 0, "two": 1}
    sets = [{p + o for p in ports.TEMPLATE_PORTS} for o in (a, b)]
    assert not (sets[0] & sets[1])


def test_a_deployment_from_before_blocks_holds_block_zero(tmp_path):
    (tmp_path / "old" / "arann").mkdir(parents=True)
    (tmp_path / "old" / "arann" / "arann.yaml").write_text("x")
    assert ports.allocate(tmp_path, "new", in_use=free) == ports.STEP


def test_a_busy_port_skips_the_block(tmp_path):
    busy = {9944}                                # e.g. a dev chain already on 9944
    assert ports.allocate(tmp_path, "x", in_use=lambda p: p in busy) == ports.STEP


def test_the_real_bind_check_sees_a_listener():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        assert ports._bind_in_use(s.getsockname()[1])
    finally:
        s.close()


def test_blocks_run_out_below_the_ephemeral_range(tmp_path):
    with pytest.raises(ports.PortError, match="no free port block"):
        ports.allocate(tmp_path, "x", in_use=lambda p: True)
    assert ports.blocks(tmp_path) == {}


def test_release_forgets_a_block_for_reuse(tmp_path):
    ports.allocate(tmp_path, "one", in_use=free)
    ports.allocate(tmp_path, "two", in_use=free)
    assert ports.release(tmp_path, "one") and not ports.release(tmp_path, "one")
    assert ports.allocate(tmp_path, "three", in_use=free) == 0


def test_two_inits_at_once_never_share_a_block(tmp_path):
    got = []
    ts = [threading.Thread(target=lambda n=n: got.append(ports.allocate(tmp_path, f"d{n}", in_use=free)))
          for n in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(got) == [k * ports.STEP for k in range(8)]


def test_a_damaged_registry_is_named_not_overwritten(tmp_path):
    p = ports.registry_path(tmp_path)
    p.parent.mkdir(parents=True)
    p.write_text("{nope")
    with pytest.raises(ports.PortError, match="cannot be read"):
        ports.allocate(tmp_path, "x", in_use=free)
    assert p.read_text() == "{nope"


# ── the CLI ──────────────────────────────────────────────────────────────────────────────────────────

def test_init_gives_each_deployment_its_own_block(tmp_path, monkeypatch, capsys):
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    real = ports.allocate
    monkeypatch.setattr(cli.ports, "allocate", lambda home, dep, **kw: real(home, dep, in_use=free))
    assert cli.main(["init", "first"]) == 0 and cli.main(["init", "second"]) == 0
    a, b = cli.open_manifest("first"), cli.open_manifest("second")
    assert a.exports["MNEM_RPC"] == "ws://127.0.0.1:9944" and b.exports["MNEM_RPC"] == "ws://127.0.0.1:10044"
    assert not (all_ports(a) & all_ports(b))
    capsys.readouterr()
    assert cli.main(["ports", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["blocks"]
    assert [(r["deployment"], r["chain_rpc"]) for r in rows] == [("first", 9944), ("second", 10044)]
    assert cli.main(["init", "first"]) == 0                    # already there: left alone, block unchanged
    assert ports.blocks(tmp_path) == {"first": 0, "second": 1}



# ── review of #1108 ─────────────────────────────────────────────────────────────────────────────────

def test_peek_says_what_allocate_would_give_and_writes_nothing(tmp_path):
    ports.allocate(tmp_path, "one", in_use=free)
    reg = ports.registry_path(tmp_path).read_text()
    assert ports.peek(tmp_path, "two", in_use=free) == ports.STEP
    assert ports.registry_path(tmp_path).read_text() == reg          # nothing recorded
    assert ports.peek(tmp_path, "one", in_use=free) == 0


def test_an_unregistered_manifest_is_counted_on_its_own_offset(tmp_path):
    """The registry moved aside (or a hand-set offset): a deployment's ports are still never handed out."""
    for name, off in (("one", 0), ("two", ports.STEP)):
        (tmp_path / name / "arann").mkdir(parents=True)
        (tmp_path / name / "arann" / "arann.yaml").write_text(f"spec:\n  portOffset: {off}\n")
    assert ports.allocate(tmp_path, "three", in_use=free) == 2 * ports.STEP


def test_an_odd_hand_set_offset_still_keeps_its_ports(tmp_path):
    (tmp_path / "odd" / "arann").mkdir(parents=True)
    (tmp_path / "odd" / "arann" / "arann.yaml").write_text("spec:\n  portOffset: 1878\n")   # media lands on 9944
    off = ports.allocate(tmp_path, "new", in_use=free)
    mine = {p + off for p in ports.TEMPLATE_PORTS}
    assert not (mine & {p + 1878 for p in ports.TEMPLATE_PORTS})


def test_malformed_registry_entries_are_named_not_dropped(tmp_path):
    p = ports.registry_path(tmp_path)
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"format": ports.FORMAT, "blocks": {"one": 0, "bad": "x"}}))
    with pytest.raises(ports.PortError, match="bad"):
        ports.allocate(tmp_path, "two", in_use=free)
    assert "bad" in p.read_text()


def test_the_suite_does_not_depend_on_busy_machine_ports(tmp_path, monkeypatch):
    """conftest stands in for the machine: even with 9944 held, init in a test gets block 0."""
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 9944))
        s.listen(1)
    except OSError:
        pass                                    # something already holds it: the point stands either way
    try:
        assert ports.allocate(tmp_path, "one") == 0
    finally:
        s.close()


def test_plan_move_sees_the_ports_init_would_give(tmp_path, monkeypatch):
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0                      # block 0
    m, exists = cli.manifest_or_template("newhome")
    assert not exists and m.exports["MNEM_RPC"] == "ws://127.0.0.1:10044"
    assert ports.blocks(tmp_path) == {"home": 0}               # the plan recorded nothing


def test_ports_release_frees_only_a_deployment_that_is_gone(tmp_path, monkeypatch, capsys):
    import shutil
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "one"]) == 0
    assert cli.main(["ports", "--release", "one"]) == 1
    assert "still has a manifest" in capsys.readouterr().err
    shutil.rmtree(tmp_path / "one")
    assert cli.main(["ports", "--release", "one"]) == 0 and ports.blocks(tmp_path) == {}


def test_re_init_of_a_deployment_from_before_blocks_keeps_block_zero(tmp_path, monkeypatch):
    """The round-2 case: a running pre-block `home`, its manifest moved aside as `up`'s note advises, then
    `arann init home`. Every record of it names block 0's ports, so it must stay on block 0."""
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    data = tmp_path / "home" / "arann"
    data.mkdir(parents=True)
    (data / "founding.json").write_text("{}")                    # an archive lives here; no manifest, no entry
    monkeypatch.setattr(ports, "port_in_use", lambda p: p in ports.TEMPLATE_PORTS)   # and it is running
    assert ports.peek(tmp_path, "home") == 0
    assert cli.main(["init", "home"]) == 0
    assert cli.open_manifest("home").exports["MNEM_RPC"] == "ws://127.0.0.1:9944"
    assert ports.blocks(tmp_path) == {"home": 0}
    assert ports.allocate(tmp_path, "next") == ports.STEP        # and a new one still goes elsewhere


def test_an_existing_deployment_on_a_held_block_is_refused_not_moved(tmp_path):
    ports.allocate(tmp_path, "one", in_use=free)                 # block 0
    (tmp_path / "old" / "arann").mkdir(parents=True)
    (tmp_path / "old" / "arann" / "founding.json").write_text("{}")
    with pytest.raises(ports.PortError, match="already lives on offset 0"):
        ports.allocate(tmp_path, "old", in_use=free)


def test_plan_move_with_a_damaged_registry_says_so_without_a_traceback(tmp_path, monkeypatch):
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    p = ports.registry_path(tmp_path)
    p.parent.mkdir(parents=True)
    p.write_text("{nope")
    with pytest.raises(SystemExit, match="plan: the port registry"):
        cli.manifest_or_template("newhome")


def test_a_folder_whose_manifest_was_moved_aside_still_holds_block_zero(tmp_path):
    (tmp_path / "home" / "arann").mkdir(parents=True)
    (tmp_path / "home" / "arann" / "founding.json").write_text("{}")      # no arann.yaml for now
    assert ports.allocate(tmp_path, "other", in_use=free) == ports.STEP
