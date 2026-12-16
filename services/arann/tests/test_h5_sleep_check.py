"""Hybrid H5 (docs/hybrid-mode-plan.md §5): the judge of shape A's sleep test. The live run (a throwaway GCP project and
a laptop that sleeps) is the person's word and spend; this is what reads its two `arann chain nodes --json` files."""
import json

import pytest

from arann import cli, hybridcheck as hc


def node(where, role, fin=100, health="ok", best=None):
    return {"where": where, "name": where, "role": role, "validates": role == "validator", "best": best or fin + 1,
            "finalized": fin, "health": health, "answering": where == "GCE VM arann-demo-node-2"}


def reading(fin, here_fin=None, validators=1, here_role="node", chain="demo-chain", here=True):
    nodes = [node("GCE VM arann-demo-node-2", "validator", fin)]
    if here:
        nodes.append(node(hc.HERE, here_role, fin if here_fin is None else here_fin))
    return {"chain": chain, "best": fin + 1, "finalized": fin, "validators": [f"5V{i}" for i in range(validators)],
            "nodes": nodes}


def names(res, ok=None):
    return {c["name"]: c["ok"] for c in res["checks"]}


def test_a_laptop_that_slept_while_finality_went_on_passes():
    res = hc.sleep_test(reading(100), reading(300), slept_seconds=1200)        # 1200 s / 6 s = 200 blocks
    assert res["ok"] is True and set(names(res).values()) == {True}
    assert "passed" in hc.render(res)


def test_finality_that_stalled_while_the_laptop_slept_fails():
    res = hc.sleep_test(reading(100), reading(103), slept_seconds=1200)
    assert res["ok"] is False and names(res)["finality"] is False
    assert "FINALITY STALLED" in hc.render(res)


def test_the_bar_is_half_the_blocks_the_sleep_should_have_made():
    assert hc.sleep_test(reading(100), reading(199), slept_seconds=1200)["ok"] is False     # 99 < 100
    assert hc.sleep_test(reading(100), reading(200), slept_seconds=1200)["ok"] is True      # 100 >= 100
    assert hc.sleep_test(reading(100), reading(101), slept_seconds=6)["ok"] is True         # at least one block


def test_a_node_still_catching_up_is_waiting_not_a_pass_and_not_a_fail():
    res = hc.sleep_test(reading(100), reading(300, here_fin=150), slept_seconds=1200)
    assert res["ok"] is None and names(res)["caught-up"] is None and "still catching up" in hc.render(res)
    assert hc.sleep_test(reading(100), reading(300, here_fin=296), slept_seconds=1200)["ok"] is True


def test_a_missing_local_node_after_the_wake_is_waiting():
    res = hc.sleep_test(reading(100), reading(300, here=False), slept_seconds=1200)
    assert res["ok"] is None and "not in the after reading" in hc.render(res)


def test_a_failure_wins_over_waiting():
    res = hc.sleep_test(reading(100), reading(101, here_fin=50), slept_seconds=1200)
    assert res["ok"] is False


@pytest.mark.parametrize("before,why", [
    (reading(100, validators=2), "2 validators, not one"),
    (reading(100, validators=3), "3 validators, not one"),
    (reading(100, here_role="validator"), "shape B"),
    (reading(100, here=False), "not in the before reading"),
    ({**reading(100), "validators": None}, "could not be read"),
    ({**reading(100), "validators": []}, "could not be read")])
def test_it_is_only_shape_a_that_is_tested(before, why):
    res = hc.sleep_test(before, reading(300), slept_seconds=1200)
    assert res["ok"] is False and why in hc.render(res)


def test_two_chains_are_not_compared():
    res = hc.sleep_test(reading(100), reading(300, chain="other"), slept_seconds=1200)
    assert names(res)["same-chain"] is False and res["ok"] is False


def test_missing_figures_fail_rather_than_guess():
    bad = {**reading(300), "finalized": None}
    assert names(hc.sleep_test(reading(100), bad, slept_seconds=1200))["finality"] is False


@pytest.mark.parametrize("slept", [0, -5, None, True])
def test_the_sleep_must_be_said(slept):
    with pytest.raises(ValueError, match="how long"):
        hc.sleep_test(reading(100), reading(300), slept_seconds=slept)


@pytest.mark.parametrize("junk", [None, [], {"nodes": "x"}, "text"])
def test_a_reading_that_is_not_chain_nodes_output_is_refused(junk):
    with pytest.raises(ValueError, match="before reading"):
        hc.sleep_test(junk, reading(300), slept_seconds=60)
    with pytest.raises(ValueError, match="after reading"):
        hc.sleep_test(reading(100), junk, slept_seconds=60)


def _files(tmp_path, a, b):
    (tmp_path / "a.json").write_text(json.dumps(a))
    (tmp_path / "b.json").write_text(json.dumps(b))
    return ["chain", "sleep-check", "--before", str(tmp_path / "a.json"), "--after", str(tmp_path / "b.json"),
            "--slept", "1200"]


def test_the_command_exits_0_1_3_and_reads_only_files(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "open_manifest", lambda d: pytest.fail("the check opens no deployment"))
    assert cli.main(_files(tmp_path, reading(100), reading(300))) == 0
    assert cli.main(_files(tmp_path, reading(100), reading(101))) == 1
    assert cli.main(_files(tmp_path, reading(100), reading(300, here_fin=10))) == 3
    capsys.readouterr()
    assert cli.main(_files(tmp_path, reading(100), reading(300)) + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_the_command_refuses_unreadable_input_without_a_traceback(tmp_path, capsys):
    argv = _files(tmp_path, reading(100), reading(300))
    (tmp_path / "a.json").write_text("{nope")
    assert cli.main(argv) == 2 and "cannot be read as JSON" in capsys.readouterr().err
    (tmp_path / "a.json").write_text(json.dumps({"x": 1}))
    assert cli.main(argv) == 2 and "chain nodes --json" in capsys.readouterr().err
    assert cli.main(argv[:-1] + ["0"]) == 2


# ---- the scenario H3 builds: the chain runs HERE, the VM is only "not seen", this machine's node answers ------

def own(fin, *, best=None, syncing=False, health="ok", role="node", validators=1, chain="demo-chain"):
    """`arann chain nodes --json` on the laptop: its own node answers (so the figures are its own view) and the VM is
    listed from the record only. The VM does NOT answer."""
    best = fin + 1 if best is None else best
    here = {"where": hc.HERE, "name": hc.HERE, "role": role, "validates": role == "validator" if role else None,
            "best": best, "finalized": fin, "health": health, "answering": True, "syncing": syncing}
    vm = {"where": "GCE VM arann-demo-node-2", "name": "arann-demo-node-2", "role": None, "validates": None,
          "best": None, "finalized": None, "health": "not seen from here (its RPC is on the VM; open its IAP tunnel to read it)",
          "answering": False, "syncing": False}
    return {"chain": chain, "best": best, "finalized": fin, "syncing": syncing,
            "validators": [f"5V{i}" for i in range(validators)], "nodes": [here, vm]}


def test_a_synced_laptop_that_saw_finality_go_on_passes_without_comparing_itself_to_itself():
    res = hc.sleep_test(own(100), own(300), slept_seconds=1200)
    assert res["ok"] is True
    assert "own view" in hc.render(res)


def test_right_after_waking_a_still_syncing_laptop_is_wait_never_a_false_fail():
    for after in (own(103, best=300, syncing=True, health="syncing"),     # catching up
                  own(103, best=300),                                       # not flagged syncing, far behind its best
                  own(103, health="no peers")):
        res = hc.sleep_test(own(100), after, slept_seconds=1200)
        assert res["ok"] is None, hc.render(res)
        assert names(res)["finality"] is None and "cannot judge" in hc.render(res)


def test_a_synced_laptop_that_saw_finality_stall_fails():
    assert hc.sleep_test(own(100), own(103), slept_seconds=1200)["ok"] is False


def test_the_laptops_role_not_visible_is_not_called_a_plain_node():
    res = hc.sleep_test(own(100, role=None), own(300), slept_seconds=1200)
    assert res["ok"] is None and names(res)["shape"] is None and "cannot tell" in hc.render(res)
    assert "plain node" not in "".join(c["detail"] for c in res["checks"] if c["name"] == "shape" and c["ok"])


def test_the_validator_set_must_not_change_between_the_readings():
    res = hc.sleep_test(own(100), {**own(300), "validators": ["5Other"]}, slept_seconds=1200)
    assert res["ok"] is False and "validator set changed" in hc.render(res)


def test_a_laptop_that_is_the_validator_fails_in_this_kind_of_reading_too():
    assert hc.sleep_test(own(100, role="validator"), own(300), slept_seconds=1200)["ok"] is False
