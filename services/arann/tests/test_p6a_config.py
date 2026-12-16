"""P6a: the service inventory, the three presets, the validator (plan §6A.4) and `arann config show|plan`."""
import json

import pytest

from arann import archconfig as ac
from arann import cli


def cfg(preset="2", sets=None, **declared):
    c = ac.from_preset(preset, "home", **declared)
    c["services"].update(sets or {})
    return c


def rules(c, kind="refusals"):
    return {r["rule"] for r in ac.validate(c)[kind]}


GOOD3 = dict(key_backup=True)

# ---- data ----

def test_inventory_covers_the_table_and_never_holds_a_key():
    names = {s.name for s in ac.SERVICES}
    assert {"chain", "object-store", "datastore", "index", "media", "intake", "processor", "watcher", "ticker", "hand",
            "custodian-signer", "custodian-session", "auth", "console", "chain-relay", "door"} <= names
    assert {s.name for s in ac.SERVICES if s.hosted_only} == {"control-api", "billing", "concierge-hands", "domains-edge"}
    assert "sudo" not in names
    assert not any("secret" in json.dumps(c).lower() for c in ac.PRESETS.values())


@pytest.mark.parametrize("preset,exp", [("1", set()), ("2", set()), ("3", set())])
def test_each_preset_is_valid_once_its_declarations_are_made(preset, exp):
    c = ac.from_preset(preset, "home", key_backup=True)
    assert rules(c) == exp


def test_preset_two_matches_the_table():
    s = ac.from_preset("2")["services"]
    assert [s[n] for n in ("chain", "index", "intake", "chain-relay")] == ["cloud"] * 4
    assert [s[n] for n in ("processor", "hand", "console", "auth", "custodian-session")] == ["local"] * 5
    assert s["custodian-signer"] == "off"


def test_unknown_preset_refused():
    with pytest.raises(ac.ConfigError):
        ac.from_preset("9")

# ---- refusals: one test per row ----

def test_content_plane_split_refused():
    c = cfg("3", {"index": "local"}, **GOOD3)
    assert "content-plane-split" in rules(c)
    msg = [r for r in ac.validate(c)["refusals"] if r["rule"] == "content-plane-split"][0]["message"]
    assert "without index" in msg and "go to GCP together" in msg


def test_content_plane_on_both_sides_refused():
    assert "content-plane-split" in rules(cfg("1", {"media": "both"}))


def test_hand_in_cloud_console_local_refused_without_a_secure_channel():
    c = cfg("3", {"console": "local", "auth": "local", "custodian-session": "local"}, **GOOD3)
    assert "approvals-over-open-internet" in rules(c)


def test_a_declared_secure_channel_allows_it_with_a_warning():
    c = cfg("3", {"console": "local", "auth": "local", "custodian-session": "local"}, secure_channel=True, **GOOD3)
    assert "approvals-over-open-internet" not in rules(c)
    assert "secure-channel-declared" in rules(c, "warnings")


def test_hand_local_processor_cloud_refused():
    c = cfg("2", {"processor": "cloud", "watcher": "cloud", "ticker": "cloud"})
    assert "processor-without-key" in rules(c)


def test_console_on_the_internet_without_auth_on_its_side_refused():
    c = cfg("3", {"auth": "local"}, **GOOD3)
    assert "open-console" in rules(c)


def test_console_on_the_internet_without_an_authenticator_refused():
    c = cfg("3", key_backup=True, authenticator=False)
    assert "open-console" in rules(c)


def test_a_local_console_declared_internet_is_held_to_the_same_rule():
    c = cfg("2", console_exposure="internet", authenticator=False)
    assert "open-console" in rules(c)
    assert "open-console" not in rules(cfg("2", console_exposure="internet", authenticator=True))


def test_key_in_the_cloud_without_a_recorded_backup_refused():
    assert "key-without-backup" in rules(cfg("3"))
    assert "key-without-backup" not in rules(cfg("3", **GOOD3))


@pytest.mark.parametrize("name", ["hand", "custodian-signer", "processor", "watcher", "ticker"])
def test_a_never_both_service_twice_refused(name):
    base = cfg("3", {name: "both"}, **GOOD3)
    assert "two-actors-one-key" in rules(base)


def test_a_cloud_signer_with_a_local_hand_refused():
    c = cfg("2", {"custodian-signer": "cloud"})
    assert "two-signers-one-key" in rules(c)


def test_a_local_signer_refused_it_has_no_local_form():
    assert "wrong-side" in rules(cfg("1", {"custodian-signer": "local"}))


def test_hosted_only_services_refused():
    assert "hosted-only" in rules(cfg("1", {"billing": "cloud"}))


def test_a_cloud_service_that_needs_a_chain_it_cannot_reach_refused():
    c = cfg("1", {"intake": "cloud"})                # chain stays on this machine
    r = [x for x in ac.validate(c)["refusals"] if x["rule"] == "cloud-cannot-reach-chain"]
    assert r and r[0]["services"][0] == "intake"
    assert "cannot reach" in r[0]["message"]


def test_a_local_chain_with_a_cloud_relay_refused():
    assert "cloud-cannot-reach-chain" in rules(cfg("1", {"chain-relay": "cloud"}))


def test_a_local_service_with_a_cloud_chain_is_fine():
    assert "cloud-cannot-reach-chain" not in rules(cfg("2"))


def test_pipeline_split_refused_by_default():
    assert "pipeline-split" in rules(cfg("2", {"ticker": "cloud"}))


@pytest.mark.parametrize("name", ["custodian-session", "auth"])
def test_console_stack_split_refused_by_default(name):
    assert "console-stack-split" in rules(cfg("1", {name: "cloud"}))


def test_a_required_service_cannot_be_off():
    assert "service-missing" in rules(cfg("1", {"hand": "off"}))


def test_the_door_runs_only_here():
    assert "wrong-side" in rules(cfg("3", {"door": "cloud"}, **GOOD3))


def test_sudo_is_never_a_service():
    c = cfg("1")
    c["services"]["sudo"] = "local"
    r = ac.validate(c)["refusals"]
    assert r[0]["rule"] == "sudo-not-a-service" and "never a service" in r[0]["message"]


def test_unknown_service_refused():
    c = cfg("1"); c["services"]["nonsuch"] = "local"
    assert "unknown-service" in rules(c)


@pytest.mark.parametrize("name", ["chain-relay", "door", "custodian-signer"])
def test_both_on_a_one_sided_service_refused(name):
    r = [x for x in ac.validate(cfg("3", {name: "both"}, **GOOD3))["refusals"] if x["services"] == [name]]
    assert r and r[0]["rule"] == ("two-actors-one-key" if name == "custodian-signer" else "wrong-side")


# ---- Q19b: beyond the table ----

@pytest.mark.parametrize("preset,sets,rule", [
    ("1", {"console": "cloud", "auth": "cloud", "custodian-session": "cloud"}, "beyond-the-table"),   # local hand, cloud console stack
    ("3", {"processor": "local", "watcher": "local", "ticker": "local"}, "beyond-the-table"),         # cloud hand, local pipeline
    ("3", {"chain": "local"}, "cloud-cannot-reach-chain"),                                          # cloud hand, local chain
    ("3", {k: "local" for k in ac.CONTENT_PLANE}, "beyond-the-table"),                              # cloud pipeline, local content plane
    ("2", {"chain": "local"}, "cloud-cannot-reach-chain"),                                          # cloud content plane, local chain
    ("2", {"hand": "cloud", "custodian-signer": "cloud"}, "beyond-the-table"),                      # the hand moved alone
])
def test_a_mix_beyond_the_table_is_refused(preset, sets, rule):
    c = cfg(preset, sets, key_backup=True, authenticator=True, secure_channel=True)
    assert rule in rules(c)
    assert rules(c) == {rule}


def test_every_shape_the_table_allows_is_not_beyond_it():
    for p in "123":
        assert "beyond-the-table" not in rules(ac.from_preset(p, "h", key_backup=True))
    for ch in ("both",):                                       # hybrid H3: nodes here and in the cloud
        for p in "123":
            assert "beyond-the-table" not in rules(cfg(p, {"chain": ch}, key_backup=True))
    c = cfg("3", {"console": "both", "auth": "both", "custodian-session": "both"}, key_backup=True, secure_channel=True)
    assert "beyond-the-table" not in rules(c)               # preset 3's local read-only console


def test_a_cloud_hand_with_a_local_console_stack_is_beyond_the_table_unless_a_channel_is_declared():
    sets = {"console": "local", "auth": "local", "custodian-session": "local"}
    assert "beyond-the-table" not in rules(cfg("3", sets, secure_channel=True, **GOOD3))
    assert rules(cfg("3", sets, **GOOD3)) == {"approvals-over-open-internet"}   # the named rule speaks first, alone


def test_the_named_rule_speaks_before_the_closing_one():
    assert "beyond-the-table" not in rules(cfg("3", {"index": "local"}, **GOOD3))


def test_the_beyond_rule_is_exact_for_each_wrong_shape():
    wrong = {"beyond-the-table"}
    assert rules(cfg("1", {"console": "cloud", "auth": "cloud", "custodian-session": "cloud"}, authenticator=True)) == wrong
    assert rules(cfg("3", {"processor": "local", "watcher": "local", "ticker": "local"}, **GOOD3)) == wrong
    assert rules(cfg("3", {k: "local" for k in ac.CONTENT_PLANE}, **GOOD3)) == wrong


# ---- the record is strict ----

def _read(tmp_path, body):
    ac.path(tmp_path).write_text(json.dumps(body))
    return ac.read(tmp_path)


@pytest.mark.parametrize("mut", [
    lambda c: c.update(declared=[1]), lambda c: c.update(declared=[]), lambda c: c.update(declared="x"), lambda c: c.pop("preset"),
    lambda c: c.update(preset=[1]), lambda c: c.update(preset="9"),
    lambda c: c["declared"].update(authenticator="false"), lambda c: c["declared"].update(key_backup="no"),
    lambda c: c["declared"].update(secure_channel="no"), lambda c: c["declared"].update(authenticator=1),
    lambda c: c["declared"].update(passphrase="x"), lambda c: c.update(extra=1), lambda c: c.update(format="x"),
    lambda c: c["declared"].update(console_exposure="moon"), lambda c: c["declared"].update(console_exposure=3),
    lambda c: c["services"].update(hand="elsewhere"), lambda c: c["services"].update(hand=["local"]),
    lambda c: c["services"].update(hand=True), lambda c: c.update(services=[]), lambda c: c.update(deployment=5),
])
def test_a_malformed_record_is_refused_not_trusted(tmp_path, mut):
    c = cfg("2")
    mut(c)
    with pytest.raises(ac.ConfigError):
        _read(tmp_path, c)
    with pytest.raises(ac.ConfigError):
        ac.validate(c)


def test_show_never_prints_a_traceback_for_a_bad_record(dep, capsys):
    for bad in ({"format": ac.FORMAT, "services": {}, "declared": [1]}, ["x"], {"format": ac.FORMAT}):
        ac.path(dep.data).write_text(json.dumps(bad))
        assert cli.main(["config", "show", "home"]) == 1
        err = capsys.readouterr().err
        assert err.startswith("config:") and "Traceback" not in err
    ac.path(dep.data).write_text("{nope")
    assert cli.main(["config", "show", "home"]) == 1
    assert cli.main(["config", "show", "home", "--json"]) == 1


def test_a_link_folder_or_fifo_in_place_of_the_record_is_refused(tmp_path):
    import os
    p = ac.path(tmp_path)
    os.symlink(tmp_path / "nowhere", p)                       # dangling
    with pytest.raises(ac.ConfigError):
        ac.read(tmp_path)
    p.unlink()
    (tmp_path / "real").write_text(json.dumps(cfg("2")))
    os.symlink(tmp_path / "real", p)                          # a live link is a link too
    with pytest.raises(ac.ConfigError):
        ac.read(tmp_path)
    p.unlink()
    p.mkdir()
    with pytest.raises(ac.ConfigError):
        ac.read(tmp_path)
    p.rmdir()
    os.mkfifo(p)
    with pytest.raises(ac.ConfigError):
        ac.read(tmp_path)

# ---- warnings: one test per row ----

def test_cloud_intake_with_a_laptop_processor_warns_not_refuses():
    c = cfg("2")
    assert "intake-waits-for-laptop" in rules(c, "warnings")
    assert not ac.validate(c)["refusals"]
    assert "intake-waits-for-laptop" not in rules(cfg("3", **GOOD3), "warnings")


def test_a_local_key_with_no_backup_warns():
    assert "local-key-without-backup" in rules(cfg("1"), "warnings")
    assert "local-key-without-backup" not in rules(cfg("1", key_backup=True), "warnings")


def test_the_lan_door_warns():
    c = cfg("1", {"door": "local"})
    assert "lan-door-open" in rules(c, "warnings")
    assert "lan-door-open" not in rules(cfg("1"), "warnings")

# ---- reading, summary ----

def test_summary_says_who_can_reach_what_and_where_the_key_is():
    rows = {r["service"]: r for r in ac.summary(cfg("2"))}
    assert rows["console"]["reach"] == "this machine only (127.0.0.1)"
    assert rows["intake"]["reach"].startswith("the internet, gated")
    assert ac.key_place(cfg("2")) == "this machine"
    assert ac.key_place(cfg("3")).startswith("Secret Manager")
    assert ac.summary(cfg("3"))[-1]["service"] != "billing"           # hosted-only rows are hidden unless asked for
    assert {r["service"]: r for r in ac.summary(cfg("3"))}["console"]["reach"].endswith("authenticator")
    assert "LAN" in {r["service"]: r for r in ac.summary(cfg("1", {"door": "local"}))}["console"]["reach"]


def test_read_round_trip_and_bad_record(tmp_path):
    assert ac.read(tmp_path) is None
    ac.path(tmp_path).write_text(json.dumps(cfg("2")))
    assert ac.read(tmp_path)["preset"] == "2"
    ac.path(tmp_path).write_text("{not json")
    with pytest.raises(ac.ConfigError):
        ac.read(tmp_path)
    ac.path(tmp_path).write_text(json.dumps({"format": "other", "services": {}}))
    with pytest.raises(ac.ConfigError):
        ac.read(tmp_path)


def test_plan_lists_moves_and_what_a_later_run_must_handle():
    cur = cfg("2")
    req = ac.apply_request(cur, sets={"hand": "cloud"})
    p = ac.plan(cur, req)
    assert {"service": "hand", "from": "local", "to": "cloud"} in p["changes"]
    assert any("passphrase" in t for t in p["when_run"])
    assert p["to_preset"] == "custom" and p["writes"] == "nothing"


def test_a_changed_preset_becomes_custom_and_an_untouched_one_does_not():
    assert ac.apply_request(None, preset="3", sets={"door": "local"})["preset"] == "custom"
    assert ac.apply_request(cfg("2"), declared={"key_backup": True})["preset"] == "2"
    assert ac.apply_request(cfg("2"), preset="custom")["preset"] == "custom"


def test_hand_local_with_only_the_watcher_in_the_cloud_is_still_a_keyless_actor():
    assert "processor-without-key" in rules(cfg("2", {"watcher": "cloud"}))


def test_a_local_session_with_a_cloud_hand_is_over_the_open_internet_too():
    c = cfg("3", {"custodian-session": "local"}, **GOOD3)           # the console itself stays cloud
    assert "approvals-over-open-internet" in rules(c)


def test_plan_with_no_record_needs_a_preset():
    with pytest.raises(ac.ConfigError):
        ac.apply_request(None, sets={"hand": "cloud"})
    assert ac.plan(None, ac.apply_request(None, preset="1"))["changes"]

# ---- the command ----

@pytest.fixture
def dep(tmp_path, monkeypatch):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    return cli.open_manifest("home")


def snapshot(root):
    return sorted((str(p), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file())


def test_show_with_no_record_assumes_nothing_and_writes_nothing(dep, capsys):
    before = snapshot(dep.data)
    assert cli.main(["config", "show", "home"]) == 0
    assert "no config record" in capsys.readouterr().out
    assert snapshot(dep.data) == before and not ac.path(dep.data).exists()


def test_show_prints_the_table_and_the_verdict(dep, capsys):
    ac.path(dep.data).write_text(json.dumps(cfg("2")))
    assert cli.main(["config", "show", "home"]) == 0
    out = capsys.readouterr().out
    assert "hand" in out and "this machine" in out and "intake-waits-for-laptop" in out
    cli.main(["config", "show", "home", "--json"])
    assert json.loads(capsys.readouterr().out)["config"]["preset"] == "2"


def test_show_exits_nonzero_on_a_refused_record(dep, capsys):
    ac.path(dep.data).write_text(json.dumps(cfg("3")))               # cloud key, no backup
    assert cli.main(["config", "show", "home"]) == 1
    assert "REFUSED" in capsys.readouterr().out


def test_plan_prints_and_changes_nothing(dep, capsys):
    ac.path(dep.data).write_text(json.dumps(cfg("2")))
    before = snapshot(dep.data)
    assert cli.main(["config", "plan", "home", "--set", "hand=cloud", "--key-backup"]) == 1      # session still local
    out = capsys.readouterr().out
    assert "hand: local -> cloud" in out and "approvals-over-open-internet" in out and "changed nothing" in out
    assert snapshot(dep.data) == before


def test_plan_a_preset_from_scratch_can_proceed_and_writes_nothing(dep, capsys):
    assert cli.main(["config", "plan", "home", "--preset", "3", "--key-backup"]) == 0
    assert "can proceed" in capsys.readouterr().out
    assert not ac.path(dep.data).exists()


def test_plan_without_a_record_or_preset_says_so(dep, capsys):
    assert cli.main(["config", "plan", "home", "--set", "hand=cloud"]) == 1
    assert "start from a preset" in capsys.readouterr().err
    assert cli.main(["config", "plan", "home", "--preset", "1", "--set", "hand"]) == 1
    assert "service=" in capsys.readouterr().err
    assert cli.main(["config", "plan", "home", "--preset", "1", "--set", "nonsuch=local"]) == 1


# ---- the three presets against §6A.2, written out literally ----

_L, _C, _O = "local", "cloud", "off"
TABLE_6A2 = {      # service: (preset 1, preset 2, preset 3)
    "chain": (_L, _C, _C), "object-store": (_L, _C, _C), "datastore": (_L, _C, _C), "index": (_L, _C, _C),
    "media": (_L, _C, _C), "intake": (_L, _C, _C), "chain-relay": (_O, _C, _C),
    "processor": (_L, _L, _C), "watcher": (_L, _L, _C), "ticker": (_L, _L, _C),
    "hand": (_L, _L, _C), "custodian-signer": (_O, _O, _C),
    "custodian-session": (_L, _L, _C), "auth": (_L, _L, _C), "console": (_L, _L, _C),
    "door": (_O, _O, _O), "control-api": (_O, _O, _O), "billing": (_O, _O, _O),
    "concierge-hands": (_O, _O, _O), "domains-edge": (_O, _O, _O),
}


@pytest.mark.parametrize("i,preset", [(0, "1"), (1, "2"), (2, "3")])
def test_each_preset_is_the_6a2_table(i, preset):
    got = ac.from_preset(preset)["services"]
    assert got == {n: row[i] for n, row in TABLE_6A2.items()}


def test_each_preset_declares_its_exposure_and_nothing_else():
    d = {p: ac.from_preset(p)["declared"] for p in "123"}
    assert d["1"] == {"secure_channel": False, "authenticator": False, "key_backup": False, "console_exposure": "localhost"}
    assert d["2"] == d["1"]
    assert d["3"] == {**d["1"], "console_exposure": "internet", "authenticator": True}


# ---- the command's parsing ----

def test_a_repeated_set_is_refused(dep, capsys):
    ac.path(dep.data).write_text(json.dumps(cfg("2")))
    assert cli.main(["config", "plan", "home", "--set", "hand=local", "--set", "hand=cloud"]) == 1
    assert "twice" in capsys.readouterr().err


@pytest.mark.parametrize("arg", ["Hand=local", "hand=Local", "hand = local", " hand=local", "hand=local "])
def test_set_does_not_fold_case_or_spaces(dep, capsys, arg):
    ac.path(dep.data).write_text(json.dumps(cfg("2")))
    assert cli.main(["config", "plan", "home", "--set", arg]) == 1
    cap = capsys.readouterr()
    assert cap.err.startswith("config:") and "Traceback" not in cap.err and "can proceed" not in cap.out


@pytest.mark.parametrize("svc", ["hand", "processor", "watcher", "ticker"])
def test_set_both_is_kept_as_both_and_refused_for_a_never_both_service(dep, capsys, svc):
    ac.path(dep.data).write_text(json.dumps(cfg("2")))
    assert cli.main(["config", "plan", "home", "--set", f"{svc}=both", "--json"]) == 1
    p = json.loads(capsys.readouterr().out)
    assert {"service": svc, "from": "local", "to": "both"} in p["changes"]
    assert "two-actors-one-key" in {r["rule"] for r in p["validator"]["refusals"]}


def test_an_unknown_service_name_stops_at_the_request_not_the_validator(dep, capsys):
    ac.path(dep.data).write_text(json.dumps(cfg("2")))
    assert cli.main(["config", "plan", "home", "--set", "nonsuch=local"]) == 1
    cap = capsys.readouterr()
    assert "not a service of an archive" in cap.err and cap.out == ""


def test_sudo_is_reported_by_the_validator_not_dropped(dep, capsys):
    ac.path(dep.data).write_text(json.dumps(cfg("2")))
    assert cli.main(["config", "plan", "home", "--set", "sudo=local"]) == 1
    assert "sudo-not-a-service" in capsys.readouterr().out


def test_a_lan_exposure_is_told_apart_from_localhost():
    assert ac.reaches("console", cfg("1", console_exposure="lan")).startswith("declared for the LAN, but the door is off")
    assert "through the door" in ac.reaches("console", cfg("1", {"door": "local"}, console_exposure="lan"))
    assert ac.reaches("console", cfg("1")) == "this machine only (127.0.0.1)"


def test_a_cloud_hand_cannot_reach_a_local_chain():
    c = cfg("3", {"chain": "local"}, **GOOD3)
    hit = [r for r in ac.validate(c)["refusals"] if r["rule"] == "cloud-cannot-reach-chain"]
    assert "hand" in {r["services"][0] for r in hit}
