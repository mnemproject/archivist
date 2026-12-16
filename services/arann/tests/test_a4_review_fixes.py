"""A4 review fixes: a partial founding is repairable, a crash-looping worker is never "up", the capability
key is made atomically and read strictly, secrets stay out of argv, and the manifest wires the media server
and the processor to the archive's real stores."""
import json
import os
import stat
import sys
from importlib import resources

import pytest
import yaml

from arann import backends, cli, controller, found, launch, toolchain
from arann.backends import label_for
from arann.manifest import ManifestError, parse

DEV = "bottom drive obey lake curtain smoke basket hold race lonely fit walk"


def _raw(services, exports=None):
    return {"apiVersion": "arann/v1", "kind": "Deployment",
            "spec": {"project": "p", "services": services, "exports": exports or {}}}


class Backend:
    name = "fake"

    def __init__(self, uptime=3600.0):
        self.running: set[str] = set()
        self.started: list[str] = []
        self._uptime = uptime

    def start(self, label, argv, env, log):
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("boom\n")
        self.started.append(label)
        self.running.add(label)

    def stop(self, label):
        self.running.discard(label)

    def is_running(self, label):
        return label in self.running

    def uptime(self, label):
        return self._uptime if label in self.running else None


# ---- H1: a service `arann launch` would refuse waits; begin repairs the seat before up --------------

def test_a_service_launch_would_refuse_waits_instead_of_starting(tmp_path):
    m = parse(_raw([
        {"name": "proc", "run": {"process": ["p"]}, "health": {"tcp": "127.0.0.1:1"},
         "env": {"W": "{secret:custodian-mnemonic}"}},
        {"name": "after", "dependsOn": ["proc"], "run": {"process": ["a"]}, "health": {"tcp": "127.0.0.1:2"}}]),
        deployment="dep", data=tmp_path / "d", tools_dir=tmp_path / "t")
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "founding.json").write_text(json.dumps({"custodian_addr": "5C"}))   # no vault seat
    b = Backend()
    said = []
    r = controller.up(m, b, check=lambda h: False, say=said.append, timeout=1)
    assert b.started == [] and r.started == []
    assert "no vault seat" in r.waiting["proc"] and r.waiting["after"] == "needs proc"


def test_begin_repairs_an_unseated_founding_before_up(tmp_path, monkeypatch):
    from arann.keys import derive
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    home = tmp_path / "home" / "arann"
    (home / "chain").mkdir(parents=True)
    (home / "chain" / "spec.raw.json").write_text("{}")
    (home / "chain" / "keys.public.json").write_text(json.dumps({"name": "home", "sudo": derive(DEV).sudo_address}))
    # founded, but the vault step never finished (A3-era record, or a crash after founding)
    (home / "founding.json").write_text(json.dumps({"deployment": "home", "vault_identity": "custodian--x"}))
    order = []
    monkeypatch.setattr(cli, "cmd_fetch", lambda a: order.append("fetch") or 0)
    monkeypatch.setattr(cli, "cmd_up", lambda a: order.append("up") or 0)
    monkeypatch.setattr(cli, "_repair_vault", lambda m, p: order.append("vault") or 0)
    monkeypatch.setattr(cli, "_recover", lambda m, p: order.append("recovery") or 0)
    words = tmp_path / "words"
    words.write_text(DEV)
    os.chmod(words, 0o600)
    assert cli.main(["begin", "home", "--phrase-file", str(words)]) == 0
    assert order == ["fetch", "vault", "up", "recovery"]


def test_the_watchlist_is_written_only_after_the_seat_is_recorded(tmp_path, monkeypatch):
    places = found.Places(tmp_path)
    record = {"deployment": "home", "genesis": "0x1", "rpc": "ws://x", "keyring": str(tmp_path / "k.json"),
              "books": {"custodian": {"req_cid": 4}}}
    places.save(record)
    seen = {}

    def fake_write_vaults(**kw):
        seen["watchlist_before_seat"] = (tmp_path / "watchlist.json").exists()
        return "custodian--5c"
    monkeypatch.setattr(found, "write_vaults", fake_write_vaults)
    assert not found.seat_complete(tmp_path)
    found.finish_vault(places, record, cust_words="w", cust_kp=None, vault_root=str(tmp_path / "v"),
                       tick_url="http://127.0.0.1:9070/tick")
    assert seen["watchlist_before_seat"] is False
    assert found.seat_complete(tmp_path)
    assert json.loads((tmp_path / "watchlist.json").read_text())[0]["webhook"] == "http://127.0.0.1:9070/tick"


def test_the_tick_url_follows_the_processor_port(tmp_path, monkeypatch):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    assert cli.tick_url_for(cli.open_manifest("home")) == "http://127.0.0.1:8070/tick"


def test_reset_also_clears_the_services_state(tmp_path):
    for d in ("watcher", "processor", "media-store", "datastore"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "x").write_text("old")
    (tmp_path / "watchlist.json").write_text("[]")
    (tmp_path / "chain").mkdir()
    found.reset_founding(tmp_path, tmp_path / "chain", "arann_home")
    # the datastore goes too: its ACL cursor is a block number on the OLD chain
    assert not any((tmp_path / d).exists() for d in ("watcher", "processor", "datastore", "watchlist.json"))
    assert not (tmp_path / "media-store").exists()
    aside = list(tmp_path.glob("media-store.before-reset-*"))
    assert len(aside) == 1 and (aside[0] / "x").read_text() == "old"       # moved aside, never deleted


def test_chain_reset_refuses_while_any_service_runs(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    b = Backend()
    b.running.add(label_for("home", "processor"))            # the chain is down, the processor is not
    monkeypatch.setattr(cli, "backend_for", lambda m, session=None: b)
    assert cli.main(["chain", "reset", "home", "--confirm", "home"]) == 1
    assert "processor running" in capsys.readouterr().err


def test_a_running_unit_that_can_no_longer_launch_is_stopped(tmp_path):
    m = parse(_raw([{"name": "proc", "run": {"process": ["p"]}, "health": {"tcp": "127.0.0.1:1"},
                     "requires": [{"path": "{data}/founding.json", "hint": "found first"}]}]),
              deployment="dep", data=tmp_path / "d", tools_dir=tmp_path / "t")
    b = Backend()
    b.running.add(label_for("dep", "proc"))                  # left over from before a reset
    said = []
    r = controller.up(m, b, check=lambda h: True, say=said.append, timeout=1)
    assert "proc" in r.waiting and not b.running
    assert any("proc: stopped" in x for x in said)


def test_repair_keeps_a_seat_that_already_works(tmp_path, monkeypatch):
    """An A3-era archive: seat written and in use, but no operator_vault in the record and no watchlist.
    The repair must not rewrite the vault (that would replace the room's keyring and the active identity)."""
    from content import operator_vault as ov
    from substrateinterface import Keypair
    cust = Keypair.create_from_mnemonic(found.child_phrase(DEV, "custodian"), ss58_format=42)
    places = found.Places(tmp_path)
    places.save({"deployment": "home", "custodian_addr": cust.ss58_address, "vault_identity": "custodian--x",
                 "keyring": str(tmp_path / "k.json"), "books": {"custodian": {"req_cid": 4}}})
    monkeypatch.setattr(found, "preflight_vault", lambda root: str(tmp_path / "vault"))
    monkeypatch.setattr(ov, "read_join_keys", lambda root, dep, ident: {
        "sr25519_address": cust.ss58_address, "sr25519_mnemonic": "w"})
    monkeypatch.setattr(found, "write_vaults", lambda **kw: (_ for _ in ()).throw(AssertionError("rewrote")))
    assert found.repair_vault(data=tmp_path, phrase=DEV) == "custodian--x"
    assert places.record()["operator_vault"] == str(tmp_path / "vault")
    assert found.seat_complete(tmp_path)


def test_begin_does_not_claim_success_while_services_wait(tmp_path, monkeypatch, capsys):
    from arann.keys import derive
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    home = tmp_path / "home" / "arann"
    (home / "chain").mkdir(parents=True)
    (home / "chain" / "spec.raw.json").write_text("{}")
    (home / "chain" / "keys.public.json").write_text(json.dumps({"name": "home", "sudo": derive(DEV).sudo_address}))
    (home / "founding.json").write_text(json.dumps({"deployment": "home", "recovery": {"ok": True}}))
    (home / "watchlist.json").write_text("[]")
    monkeypatch.setattr(found, "seat_complete", lambda data: True)
    monkeypatch.setattr(cli, "cmd_fetch", lambda a: 0)

    def up(a):
        a.waiting = ["processor"]
        return 0
    monkeypatch.setattr(cli, "cmd_up", up)
    words = tmp_path / "words"
    words.write_text(DEV)
    os.chmod(words, 0o600)
    assert cli.main(["begin", "home", "--phrase-file", str(words)]) == 1
    err = capsys.readouterr().err
    assert "still waiting: processor" in err


# ---- M1: a worker is up only when ITS process has run for the settle time -------------------------

def _worker(tmp_path):
    return parse(_raw([{"name": "w", "run": {"process": ["w"]}, "health": {"process": True}}]),
                 deployment="dep", data=tmp_path / "d", tools_dir=tmp_path / "t")


def test_a_crash_looping_worker_is_never_reported_up(tmp_path, monkeypatch):
    monkeypatch.setattr(controller, "PROCESS_SETTLE", 0.2)
    m = _worker(tmp_path)
    b = Backend(uptime=0.0)                         # always a fresh restart
    with pytest.raises(controller.UpError):
        controller.up(m, b, say=lambda s: None, timeout=0.5)
    b.running.add(label_for("dep", "w"))            # KeepAlive keeps bringing it back
    with pytest.raises(controller.UpError, match="keeps restarting"):
        controller.up(m, b, say=lambda s: None, timeout=0.5)
    assert controller.status(m, b)[0].healthy is False


def test_a_settled_worker_is_up_and_left_alone(tmp_path):
    m = _worker(tmp_path)
    b = Backend(uptime=60.0)
    assert controller.up(m, b, say=lambda s: None, timeout=1).started == ["w"]
    said = []
    assert controller.up(m, b, say=said.append, timeout=1).started == []
    assert any("w: already up" in s for s in said) and b.started == [label_for("dep", "w")]
    assert controller.status(m, b)[0].healthy is True


@pytest.mark.parametrize("text,secs", [("00:07", 7), ("01:02:03", 3723), ("2-00:00:01", 172801), ("", None)])
def test_etime_parsing(text, secs):
    assert backends.parse_etime(text) == secs


def test_the_launchd_pid_is_the_jobs_own():
    out = "gui/501/x = {\n\tstate = running\n\truns = 3\n\tpid = 4242\n\tendpoints = {\n\t\tpid = 1\n\t}\n}"
    assert backends.launchd_pid(out) == 4242
    assert backends.launchd_pid("state = waiting") is None


def test_the_launchd_uptime_reads_the_running_pid(tmp_path):
    class R:
        def __init__(self, out): self.returncode, self.stdout, self.stderr = 0, out, ""
    b = backends.LaunchdBackend(agents_dir=tmp_path, run=lambda cmd: R("\tstate = running\n\tpid = 77\n"))
    assert b.uptime("l", pid_uptime=lambda pid: 9.0 if pid == 77 else None) == 9.0


def _sandboxed() -> bool:
    """Is this run inside a sandbox (the codebook nightly's walled gate)? There `ps` (setuid) cannot run at all."""
    if sys.platform != "darwin":
        return False
    import ctypes
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    return lib.sandbox_check(os.getpid(), None, 0) == 1


@pytest.mark.skipif(_sandboxed(), reason="inside a sandbox: /bin/ps is setuid and cannot run (the walled nightly gate)")
def test_the_session_backend_reports_a_real_uptime(tmp_path):
    b = backends.SessionBackend(tmp_path / "run")
    b.start("l", [sys.executable, "-c", "import time; time.sleep(30)"], dict(os.environ), tmp_path / "l.log")
    try:
        up_for = b.uptime("l")
        assert up_for is not None and 0 <= up_for < 30
    finally:
        b.stop("l")
    assert b.uptime("l") is None


# ---- M4 / L1: the capability key, and secrets never in argv -----------------------------------------

def test_the_capability_key_is_made_once_owner_only_and_leaves_no_temp_file(tmp_path):
    key = launch.capability_key(tmp_path)
    path = tmp_path / "secrets" / "capability-key"
    assert len(key) == 64 and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert launch.capability_key(tmp_path) == key
    assert [p.name for p in path.parent.iterdir()] == ["capability-key"]


@pytest.mark.parametrize("content,mode,why", [
    ("", 0o600, "damaged"),
    ("ab" * 16, 0o600, "damaged"),                  # 32 hex chars: truncated
    ("zz" * 32, 0o600, "damaged"),
    ("ab" * 32, 0o644, "readable by others"),
])
def test_a_bad_capability_key_stops_the_launch(tmp_path, content, mode, why):
    path = tmp_path / "secrets" / "capability-key"
    path.parent.mkdir()
    path.write_text(content)
    os.chmod(path, mode)
    with pytest.raises(launch.LaunchError, match=why):
        launch.capability_key(tmp_path)


def test_a_key_file_of_non_text_bytes_is_damaged_not_a_crash(tmp_path):
    path = tmp_path / "secrets" / "capability-key"
    path.parent.mkdir()
    path.write_bytes(b"\xff\xfe" * 32)
    os.chmod(path, 0o600)
    with pytest.raises(launch.LaunchError, match="damaged"):
        launch.capability_key(tmp_path)


def test_an_unexpected_launch_error_is_a_wait_not_a_crash(tmp_path, monkeypatch):
    m = parse(_raw([{"name": "proc", "run": {"process": ["p"]}, "health": {"tcp": "127.0.0.1:1"},
                     "env": {"W": "{secret:custodian-mnemonic}"}}]),
              deployment="dep", data=tmp_path / "d", tools_dir=tmp_path / "t")

    def broken(m):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
    monkeypatch.setattr(launch, "custodian_mnemonic", broken)
    r = controller.up(m, Backend(), check=lambda h: False, say=lambda s: None, timeout=1)
    assert "UnicodeDecodeError" in r.waiting["proc"]


def test_a_vault_error_reading_the_custodian_key_is_a_launch_error(tmp_path, monkeypatch):
    from content import operator_vault as ov
    m = parse(_raw([{"name": "p", "run": {"process": ["p"]}, "health": {"tcp": "127.0.0.1:1"}}]),
              deployment="dep", data=tmp_path, tools_dir=tmp_path)
    (tmp_path / "founding.json").write_text(json.dumps({"vault_identity": "c", "operator_vault": "/v"}))

    def corrupt(*a):
        raise ov.VaultError("join-keys.json is not JSON")
    monkeypatch.setattr(ov, "read_join_keys", corrupt)
    with pytest.raises(launch.LaunchError, match="VaultError"):
        launch.custodian_mnemonic(m)


def test_a_secret_is_never_resolved_into_a_command(tmp_path):
    with pytest.raises(ManifestError, match="only in a service's env"):
        parse(_raw([{"name": "s", "run": {"process": ["bin", "{secret:capability-key}"]},
                     "health": {"tcp": "127.0.0.1:1"}}]), deployment="d", data=tmp_path, tools_dir=tmp_path)
    with pytest.raises(ManifestError, match="only in a service's env"):
        parse(_raw([{"name": "s", "run": {"process": ["bin"]}, "health": {"tcp": "127.0.0.1:1"}}],
                   exports={"K": "{secret:capability-key}"}), deployment="d", data=tmp_path, tools_dir=tmp_path)
    with pytest.raises(ManifestError, match="env, command or workdir"):
        parse(_raw([{"name": "s", "run": {"process": ["bin"]}, "health": {"tcp": "127.0.0.1:1"},
                     "requires": [{"path": "{founding:keyring}", "hint": "h"}]}]),
              deployment="d", data=tmp_path, tools_dir=tmp_path)
    # a service NAMED env is not a way around it
    with pytest.raises(ManifestError, match="only in a service's env"):
        parse(_raw([{"name": "env", "run": {"process": ["bin", "{secret:capability-key}"]},
                     "health": {"tcp": "127.0.0.1:1"}}]), deployment="d", data=tmp_path, tools_dir=tmp_path)
    # and the launcher refuses one even if a manifest got past the parser
    m = parse(_raw([{"name": "s", "run": {"process": ["bin"]}, "health": {"tcp": "127.0.0.1:1"}}]),
              deployment="d", data=tmp_path, tools_dir=tmp_path)
    with pytest.raises(launch.LaunchError, match="ps"):
        launch.resolve(m, "{secret:capability-key}", secrets=False)


# ---- M2 / M3: the shipped manifest ------------------------------------------------------------------

def _shipped():
    return yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())["spec"]["services"]


def test_the_media_server_has_no_write_folder_of_its_own():
    media = next(s for s in _shipped() if s["name"] == "media")
    assert "MS_DURABLE_ROOT" not in media["env"]


def test_the_processor_reads_and_writes_the_archives_index():
    services = _shipped()
    proc = next(s for s in services if s["name"] == "processor")
    index = next(s for s in services if s["name"] == "index")
    assert proc["env"]["MNEM_SHARED_INDEX_URL"] == f"http://127.0.0.1:{index['ports'][0]}"
    assert "index" in proc["dependsOn"]


def test_an_older_manifest_is_noted(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    path = cli.manifest_path("home")
    raw = yaml.safe_load(path.read_text())
    raw["spec"]["services"] = [s for s in raw["spec"]["services"] if s["name"] != "watcher"]
    for s in raw["spec"]["services"]:          # what the first A4 template had
        if s["name"] == "media":
            s["env"]["MS_DURABLE_ROOT"] = "{data}/media-store"
        if s["name"] == "processor":
            del s["env"]["MNEM_SHARED_INDEX_URL"]
            s["dependsOn"].remove("index")
    path.write_text(yaml.safe_dump(raw))
    cli._note_stale_manifest(cli.open_manifest("home"))
    out = capsys.readouterr().out
    assert "watcher (missing)" in out and "-MS_DURABLE_ROOT" in out
    assert "+MNEM_SHARED_INDEX_URL" in out and "needs index" in out


def test_a_current_manifest_gets_no_note(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    cli._note_stale_manifest(cli.open_manifest("home"))
    assert "note" not in capsys.readouterr().out


# ---- L6: the adopted binary must run here ----------------------------------------------------------

def test_a_java_class_file_is_not_a_universal_binary(tmp_path):
    p = tmp_path / "x"
    p.write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x41rest")       # class file, version 65
    assert toolchain.executable_kind(p) is None
    p.write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x02rest")       # fat binary, 2 architectures
    assert toolchain.executable_kind(p) == "Mach-O universal"


def test_only_this_systems_executables_run_here():
    assert toolchain.runs_here("Mach-O", "Darwin") and toolchain.runs_here("ELF", "Linux")
    assert not toolchain.runs_here("ELF", "Darwin") and not toolchain.runs_here("Mach-O", "Linux")
    assert not toolchain.runs_here(None, "Darwin")
