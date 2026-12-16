"""B1: `arann backup` (docs/local-console-and-move-up-plan.md §3). The custody part goes only to an encrypted,
non-iCloud folder; a backup is hashed into a MANIFEST and checked; status says needed, fresh or stale with
reasons; verify catches a tampered file; old backups rotate; nothing prints a file's content."""
from __future__ import annotations

import argparse
import json
import os
import stat
from pathlib import Path

import pytest

from arann import backup as bk
from arann import cli

REAL_CMD_UP = cli.cmd_up            # taken before any test stands in for it
REAL_DOWN = cli.controller.down     # the same, for controller.down

DECOYS = ["vault-seed-DECOY-7f3a", "opvault-joinkey-DECOY-11b2", "keyring-bookkey-DECOY-c0de",
          "capability-DECOY-99aa", "founding-DECOY-addr", "chainspec-DECOY-genesis", "manifest-DECOY-yaml"]

ENCRYPTED = lambda p: (True, "Scratch (apfs) is encrypted (FileVault)")      # noqa: E731
PLAIN = lambda p: (False, "Scratch (apfs) is not encrypted")                 # noqa: E731
OTHER_DISK = lambda p: 2 if "/target" in str(p) else 1                       # noqa: E731


@pytest.fixture(autouse=True)
def _scratch_home(tmp_path, monkeypatch):
    """No test may reach the real ~/mnem or ~/.mnem-vault through a default: HOME is a scratch folder, and the
    vault variables are unset unless a test sets them."""
    monkeypatch.setenv("HOME", str(tmp_path / "scratch-home"))
    monkeypatch.delenv("MNEM_VAULT", raising=False)
    monkeypatch.delenv("MNEM_OPERATOR_VAULT", raising=False)


def _disks(p) -> frozenset:
    """The physical disks under a path, as a double: the target is on its own disk, the rest on disk0."""
    return frozenset({"disk9"}) if "/target" in str(p) else frozenset({"disk0"})


@pytest.fixture(autouse=True)
def _physical_disks(monkeypatch):
    monkeypatch.setattr(bk, "physical_disks", _disks, raising=False)


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


@pytest.fixture
def world(tmp_path):
    data = tmp_path / "home" / "dep" / "arann"
    vault, opv = tmp_path / "vault", tmp_path / "opvault"
    _write(vault / "custodian" / "dep" / "seat" / "dep-keyring.json", DECOYS[0])
    _write(opv / "deployments" / "dep" / "identities" / "custodian--abcd1234" / "keys" / "join-keys.json", DECOYS[1])
    _write(opv / "deployments" / "dep" / "identities" / "custodian--abcd1234" / "whoami.yobj", "cache")
    _write(data / "keys" / "dep-custodian-keyring.json", DECOYS[2])
    _write(data / "secrets" / "capability-key", DECOYS[3])
    _write(data / "founding.json", json.dumps({"custodian_addr": DECOYS[4]}))
    _write(data / "chain" / "spec.raw.json", DECOYS[5])
    _write(data / "arann.yaml", DECOYS[6])
    _write(data / "logs" / "chain.log", "not custody")
    target = tmp_path / "target"
    target.mkdir()
    env = {"MNEM_VAULT": str(vault), "MNEM_OPERATOR_VAULT": str(opv)}
    clock = [1_800_000_000.0]
    return {"data": data, "target": target, "env": env, "tmp": tmp_path, "clock": clock,
            "tick": lambda s=1: clock.__setitem__(0, clock[0] + s)}


def _kw(w, **extra):
    return dict(data=w["data"], deployment="dep", env=w["env"], probe=ENCRYPTED, device=OTHER_DISK,
                home=w["tmp"] / "fakehome", clock=lambda: w["clock"][0], **extra)


def _target(w):
    return bk.set_target(w["target"], data=w["data"], probe=ENCRYPTED, device=OTHER_DISK, home=w["tmp"] / "fakehome",
                         clock=lambda: w["clock"][0])


def _status(w, services=(), finalized=lambda: None):
    """Custody tests run with no local data services (the data part has its own tests below)."""
    return bk.status(data=w["data"], deployment="dep", env=w["env"], clock=lambda: w["clock"][0],
                     local_services=services, finalized=finalized)


def _no_decoys(*texts):
    blob = "\n".join(t if isinstance(t, str) else json.dumps(t) for t in texts)
    for d in DECOYS:
        assert d not in blob, "a custody file's content reached an output"


# ---- the target ----

def test_an_unencrypted_target_is_refused(world):
    with pytest.raises(bk.BackupError, match="not encrypted"):
        bk.set_target(world["target"], data=world["data"], probe=PLAIN, device=OTHER_DISK)
    assert not (world["data"] / "backup" / "target.json").exists()


@pytest.mark.parametrize("sub", ["Library/Mobile Documents/com~apple~CloudDocs/keys", "Desktop/keys",
                                 "Documents/backups"])
def test_an_icloud_synced_target_is_refused(world, sub):
    home = world["tmp"] / "fakehome"
    (home / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "Desktop").mkdir(parents=True)
    t = home / sub
    t.mkdir(parents=True, exist_ok=True)
    with pytest.raises(bk.BackupError, match="iCloud"):
        bk.set_target(t, data=world["data"], probe=ENCRYPTED, device=OTHER_DISK, home=home)


def test_desktop_is_fine_when_it_does_not_sync(world, monkeypatch):
    monkeypatch.setattr(bk, "physical_disks", lambda p: frozenset({"disk9" if "Desktop" in str(p) else "disk0"}))
    home = world["tmp"] / "fakehome"
    (home / "Desktop" / "keys").mkdir(parents=True)
    assert bk.set_target(home / "Desktop" / "keys", data=world["data"], probe=ENCRYPTED, device=lambda p: 2
                         if "Desktop" in str(p) else 1, home=home)["path"].endswith("Desktop/keys")


def test_the_same_disk_as_the_data_is_refused(world):
    with pytest.raises(bk.BackupError, match="same volume"):
        bk.set_target(world["target"], data=world["data"], probe=ENCRYPTED, device=lambda p: 1)


def test_a_missing_folder_is_refused(world):
    with pytest.raises(bk.BackupError, match="not a folder"):
        bk.set_target(world["tmp"] / "nope", data=world["data"], probe=ENCRYPTED, device=OTHER_DISK)


def test_now_checks_the_target_again(world):
    _target(world)
    with pytest.raises(bk.BackupError, match="not encrypted"):
        bk.now(**{**_kw(world), "probe": PLAIN})
    assert not (world["data"] / "backup" / "last.json").exists()


def test_macos_probe_reads_diskutil():
    import plistlib
    import subprocess

    def run(answer):
        return lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, plistlib.dumps(answer), b"")
    ok, why = bk._macos_encrypted(Path("/Volumes/X"), run=run({"VolumeName": "X", "FilesystemType": "apfs",
                                                               "FileVault": True}))
    assert ok and "encrypted" in why
    ok, why = bk._macos_encrypted(Path("/Volumes/X"), run=run({"VolumeName": "X", "FilesystemType": "apfs",
                                                               "FileVault": False, "Encryption": False}))
    assert not ok and "not encrypted" in why


@pytest.mark.parametrize("encrypted", [True, False])
def test_macos_probe_asks_hdiutil_about_a_disk_image(encrypted):
    """`hdiutil create -encryption` encrypts below APFS: diskutil says FileVault/Encryption False (seen live),
    so for a disk image the image's own `image-encrypted` decides."""
    import plistlib
    import subprocess
    vol = {"VolumeName": "B", "FilesystemType": "apfs", "FileVault": False, "Encryption": False,
           "BusProtocol": "Disk Image", "DeviceNode": "/dev/disk5s1"}
    images = {"images": [
        {"image-path": "/x/other.dmg", "image-encrypted": True, "system-entities": [{"dev-entry": "/dev/disk9s1"}]},
        {"image-path": "/x/b.dmg", "image-encrypted": encrypted,
         "system-entities": [{"dev-entry": "/dev/disk4"}, {"dev-entry": "/dev/disk5s1"}]}]}

    def run(cmd, **k):
        return subprocess.CompletedProcess(cmd, 0, plistlib.dumps(vol if cmd[0] == "diskutil" else images), b"")
    ok, why = bk._macos_encrypted(Path("/Volumes/B"), run=run)
    assert ok is encrypted
    assert ("encrypted disk image (/x/b.dmg)" in why) if encrypted else ("not encrypted" in why)


def test_linux_probe_follows_dm_slaves(tmp_path, monkeypatch):
    sysb = tmp_path / "sys"
    _write(sysb / "dm-1" / "dm" / "uuid", "LVM-abc")
    (sysb / "dm-1" / "slaves").mkdir(parents=True)
    (sysb / "dm-1" / "slaves" / "dm-0").mkdir()
    _write(sysb / "dm-0" / "dm" / "uuid", "CRYPT-LUKS2-xyz")
    _write(sysb / "dm-2" / "dm" / "uuid", "LVM-plain")
    assert bk._dm_is_crypt("dm-1", sysb) and bk._dm_is_crypt("dm-0", sysb) and not bk._dm_is_crypt("dm-2", sysb)


# ---- now, status, verify ----

def test_needed_then_now_then_fresh(world):
    assert _status(world)["state"] == "needed"
    _target(world)
    r = bk.now(**_kw(world))
    snap = Path(r["snapshot"])
    assert r["files"] == 8 and r["missing"] == []
    assert (world["target"] / "dep" / "latest").resolve() == snap.resolve()
    man = json.loads((snap / "MANIFEST.json").read_text())
    assert set(man["files"]) == {
        "vault/custodian/dep/seat/dep-keyring.json",
        "operator-vault/deployments/dep/identities/custodian--abcd1234/keys/join-keys.json",
        "operator-vault/deployments/dep/identities/custodian--abcd1234/whoami.yobj",
        "keys/dep-custodian-keyring.json", "secrets/capability-key", "founding/founding.json",
        "chainspec/spec.raw.json", "manifest/arann.yaml"}
    world["tick"](60)
    s = _status(world)
    assert s["state"] == "fresh" and s["reasons"] == [] and s["last"]["files"] == 8
    v = bk.verify(data=world["data"], deployment="dep")
    assert v["ok"] and v["files"] == 8


def test_a_changed_secret_makes_it_stale_with_a_reason(world):
    _target(world)
    bk.now(**_kw(world))
    (world["data"] / "secrets" / "capability-key").write_text("rotated-DECOY")
    (world["data"] / "secrets" / "toolbox-token.key").write_text("new-DECOY")
    s = _status(world)
    assert s["state"] == "stale"
    assert s["reasons"] == ["custody changed since the last backup: 2 files differ (secrets 2)"]
    world["tick"]()
    bk.now(**_kw(world))
    assert _status(world)["state"] == "fresh"


def test_operator_vault_caches_do_not_make_it_stale(world):
    _target(world)
    bk.now(**_kw(world))
    (Path(world["env"]["MNEM_OPERATOR_VAULT"]) / "VAULT.md").write_text("a regenerated render")
    assert _status(world)["state"] == "fresh"
    (Path(world["env"]["MNEM_VAULT"]) / "custodian" / "dep" / "seat" / "more.json").write_text("k")
    assert _status(world)["reasons"] == ["custody changed since the last backup: 1 file differs (key vault 1)"]


def test_older_than_a_day_is_stale(world):
    _target(world)
    bk.now(**_kw(world))
    world["tick"](25 * 3600)
    s = _status(world)
    assert s["state"] == "stale" and s["reasons"] == ["older than 24h (25 h)"]


def test_status_reports_the_chain_tap_apart(world):
    _target(world)
    bk.now(**_kw(world))
    s = bk.status(data=world["data"], deployment="dep", env=world["env"], clock=lambda: world["clock"][0],
                  data_check=lambda: (False, "no complete tap of this chain is on the shelf"), local_services=())
    assert s["state"] == "fresh" and s["chain_tap"] == {"ok": False,
                                                          "why": "no complete tap of this chain is on the shelf"}
    assert s["data"]["state"] == "none"


def test_verify_catches_a_tampered_file(world):
    _target(world)
    snap = Path(bk.now(**_kw(world))["snapshot"])
    f = snap / "secrets" / "capability-key"
    os.chmod(f, 0o600)
    f.write_text("tampered")
    (snap / "secrets" / "extra").write_text("x")
    (snap / "founding" / "founding.json").unlink()
    v = bk.verify(data=world["data"], deployment="dep")
    assert not v["ok"]
    assert sorted(v["problems"]) == ["founding/founding.json: missing", "secrets/capability-key: hash differs",
                                     "secrets/extra: not in the manifest"]


def test_retention_keeps_the_last_n(world):
    _target(world)
    names = []
    for _ in range(5):
        names.append(Path(bk.now(**_kw(world, keep=3))["snapshot"]).name)
        world["tick"](3600)
    left = [p.name for p in bk.snapshots(world["target"] / "dep")]
    assert left == names[-3:]
    assert bk.latest(world["target"] / "dep").name == names[-1]
    assert not [p for p in (world["target"] / "dep").iterdir() if p.name.endswith(".partial")]


def test_two_backups_in_one_second_do_not_collide(world):
    _target(world)
    a = bk.now(**_kw(world))["snapshot"]
    b = bk.now(**_kw(world))["snapshot"]
    assert a != b and b.endswith("-2")


def test_permissions(world):
    _target(world)
    snap = Path(bk.now(**_kw(world))["snapshot"])
    for root, dirs, files in os.walk(world["target"] / "dep"):
        for d in dirs:
            p = Path(root) / d
            if not p.is_symlink():
                assert stat.S_IMODE(os.stat(p).st_mode) == 0o700, p
        for f in files:
            assert stat.S_IMODE(os.lstat(Path(root) / f).st_mode) == 0o600, f
    assert stat.S_IMODE(os.stat(world["target"] / "dep").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(snap).st_mode) == 0o700
    for name in ("last.json", "target.json"):
        assert stat.S_IMODE(os.stat(world["data"] / "backup" / name).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(world["data"] / "backup").st_mode) == 0o700


def test_last_json_holds_hashes_only(world):
    _target(world)
    bk.now(**_kw(world))
    text = (world["data"] / "backup" / "last.json").read_text()
    _no_decoys(text)
    assert "capability-key" not in text and "join-keys" not in text
    last = json.loads(text)
    assert len(last["fingerprint"]) == 64 and all(len(v) == 64 for v in last["entries"].values())


def test_nothing_to_back_up_is_refused(tmp_path):
    data = tmp_path / "d"
    data.mkdir()
    (tmp_path / "target").mkdir()
    bk.set_target(tmp_path / "target", data=data, probe=ENCRYPTED, device=OTHER_DISK, home=tmp_path)
    with pytest.raises(bk.BackupError, match="nothing to back up"):
        bk.now(data=data, deployment="dep", env={"MNEM_VAULT": str(tmp_path / "v"),
                                                 "MNEM_OPERATOR_VAULT": str(tmp_path / "o")},
               probe=ENCRYPTED, device=OTHER_DISK, home=tmp_path)


# ---- the command line: no content in any output ----

def test_cli_never_prints_content(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "ah"))
    vault, opv = tmp_path / "vault", tmp_path / "opvault"
    monkeypatch.setenv("MNEM_VAULT", str(vault))
    monkeypatch.setenv("MNEM_OPERATOR_VAULT", str(opv))
    assert cli.main(["init", "zeta"]) == 0
    data = cli.data_dir("zeta")
    _write(vault / "custodian" / "zeta" / "k.json", DECOYS[0])
    _write(opv / "deployments" / "zeta" / "identities" / "c--1" / "keys" / "join-keys.json", DECOYS[1])
    _write(data / "secrets" / "toolbox-token.key", DECOYS[3])
    _write(data / "founding.json", json.dumps({"x": DECOYS[4]}))
    target = tmp_path / "target"
    target.mkdir()
    monkeypatch.setattr(bk, "os_probe", ENCRYPTED)
    monkeypatch.setattr(bk, "_dev", OTHER_DISK)
    # the CLI uses the module defaults; rebind them to the doubles
    monkeypatch.setattr(bk, "set_target", _bound(bk.set_target))
    monkeypatch.setattr(bk, "now", _bound(bk.now))
    monkeypatch.setattr(bk, "preflight", _bound(bk.preflight))
    monkeypatch.setattr(cli, "_backup_data_check", lambda m: (False, "no complete tap of this chain is on the shelf"))
    monkeypatch.setattr(cli, "_finalized_or_none", lambda m: None)
    outs = []
    for argv in (["target", str(target)], ["now"], ["status", "--json"], ["status"], ["verify"],
                 ["now", "--json"], ["verify", "--json"], ["target"]):
        rc = cli.main(["backup", "zeta", *argv])
        out = capsys.readouterr()
        outs += [out.out, out.err]
        assert rc == 0, (argv, out.err)
    _no_decoys(*outs)
    st = json.loads(outs[4])
    assert st["state"] == "fresh" and st["chain_tap"]["ok"] is False and st["data"]["state"] == "none"
    (data / "secrets" / "toolbox-token.key").write_text("changed-DECOY")
    assert cli.main(["backup", "zeta", "status"]) == 0
    out = capsys.readouterr().out
    assert "stale" in out and "1 file differs" in out
    _no_decoys(out)


def _bound(fn):
    """The function with the encryption probe and the disk check replaced by doubles."""
    def call(*a, **k):
        return fn(*a, **{"probe": ENCRYPTED, "device": OTHER_DISK, **k})
    return call


def test_cli_refuses_an_unencrypted_target(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "ah"))
    assert cli.main(["init", "zeta"]) == 0
    (tmp_path / "t").mkdir()
    real = bk.set_target
    monkeypatch.setattr(bk, "set_target", lambda p, **k: real(p, probe=PLAIN, device=OTHER_DISK, **k))
    assert cli.main(["backup", "zeta", "target", str(tmp_path / "t")]) == 1
    assert "not encrypted" in capsys.readouterr().err


# ---- review of #1247: each finding reproduced ----

def _manifest_files(snapshot) -> set:
    return set(json.loads((Path(snapshot) / "MANIFEST.json").read_text())["files"])


# 1. nothing is skipped silently

def test_a_linked_vault_folder_is_followed(world):
    outside = world["tmp"] / "elsewhere"
    _write(outside / "seat-key.json", "linked-DECOY")
    os.symlink(outside, Path(world["env"]["MNEM_VAULT"]) / "linked")
    _target(world)
    snap = bk.now(**_kw(world))["snapshot"]
    assert "vault/linked/seat-key.json" in _manifest_files(snap)
    (outside / "seat-key.json").write_text("changed")
    assert _status(world)["state"] == "stale"


def test_an_unreadable_folder_fails_now_and_status(world):
    _target(world)
    bk.now(**_kw(world))
    locked = Path(world["env"]["MNEM_VAULT"]) / "custodian"
    os.chmod(locked, 0)
    try:
        with pytest.raises(bk.BackupError, match="cannot be read"):
            bk.now(**_kw(world))
        s = _status(world)
        assert s["state"] == "stale" and any("cannot be read" in r for r in s["reasons"])
    finally:
        os.chmod(locked, 0o700)


def test_a_dangling_link_is_a_problem(world):
    os.symlink(world["tmp"] / "gone", world["data"] / "secrets" / "old-token")
    _target(world)
    with pytest.raises(bk.BackupError, match="points nowhere"):
        bk.now(**_kw(world))
    assert _status(world)["state"] == "needed" and "points nowhere" in " ".join(_status(world)["reasons"])


def test_a_pipe_or_socket_is_a_problem(world):
    os.mkfifo(Path(world["env"]["MNEM_VAULT"]) / "agent.pipe")
    _target(world)
    with pytest.raises(bk.BackupError, match="not a regular file"):
        bk.now(**_kw(world))


def test_a_folder_link_that_loops_is_refused(world):
    seat = Path(world["env"]["MNEM_VAULT"]) / "custodian"
    os.symlink(seat, seat / "dep" / "again")
    _target(world)
    with pytest.raises(bk.BackupError, match="loops"):
        bk.now(**_kw(world))


# 2. the vaults the founding recorded; a part that went missing; retention per part

def _record_vault(w, vault: Path):
    rec = {"custodian_addr": DECOYS[4], "operator_vault": w["env"]["MNEM_OPERATOR_VAULT"],
           "vault_identity": "seat", "keyring_locations": [
               str(w["data"] / "keys" / "dep-custodian-keyring.json"),
               str(vault / "custodian" / "dep" / "seat" / "dep-keyring.json")]}
    (w["data"] / "founding.json").write_text(json.dumps(rec))


def test_the_key_vault_the_founding_recorded_is_used_without_mnem_vault(world):
    _record_vault(world, Path(world["env"]["MNEM_VAULT"]))
    env = {"MNEM_OPERATOR_VAULT": world["env"]["MNEM_OPERATOR_VAULT"]}       # no $MNEM_VAULT here
    _target(world)
    snap = bk.now(**{**_kw(world), "env": env})["snapshot"]
    assert "vault/custodian/dep/seat/dep-keyring.json" in _manifest_files(snap)


def test_a_recorded_vault_other_than_mnem_vault_is_kept_too(world):
    _record_vault(world, Path(world["env"]["MNEM_VAULT"]))
    other = world["tmp"] / "vault2"
    _write(other / "x.json", "other-vault")
    _target(world)
    snap = bk.now(**{**_kw(world), "env": {**world["env"], "MNEM_VAULT": str(other)}})["snapshot"]
    files = _manifest_files(snap)
    assert "vault/x.json" in files and "vault-recorded/custodian/dep/seat/dep-keyring.json" in files


def test_a_part_missing_since_the_last_backup_is_refused(world):
    _target(world)
    first = Path(bk.now(**_kw(world, keep=1))["snapshot"])
    last_before = (world["data"] / "backup" / "last.json").read_text()
    vault = Path(world["env"]["MNEM_VAULT"])
    vault.rename(world["tmp"] / "vault-moved")
    world["tick"]()
    with pytest.raises(bk.BackupError, match="the key vault was in the last backup but is missing now"):
        bk.now(**_kw(world, keep=1))
    assert first.is_dir() and (world["data"] / "backup" / "last.json").read_text() == last_before
    s = _status(world)
    assert s["state"] == "stale" and "the key vault was in the last backup but is missing now" in s["reasons"]
    bk.now(**_kw(world, keep=1, allow_missing=True))              # the person's word: it is gone on purpose


def test_retention_keeps_the_newest_backup_of_each_part(world):
    _target(world)
    with_vault = Path(bk.now(**_kw(world, keep=2))["snapshot"]).name
    Path(world["env"]["MNEM_VAULT"]).rename(world["tmp"] / "vault-moved")
    for _ in range(4):
        world["tick"](60)
        bk.now(**_kw(world, keep=2, allow_missing=True))
    left = [p.name for p in bk.snapshots(world["target"] / "dep")]
    assert len(left) == 3 and left[0] == with_vault


# 3. the node's keys are custody

def test_the_node_keystore_and_network_key_are_custody(world):
    chains = world["data"] / "chain" / "chains" / "dep_local"
    _write(chains / "keystore" / "617572610abc", "aura-DECOY")
    _write(chains / "network" / "secret_ed25519", "p2p-DECOY")
    _write(chains / "db" / "full" / "000001.sst", "not custody")
    _target(world)
    files = _manifest_files(bk.now(**_kw(world))["snapshot"])
    assert {"node/dep_local/keystore/617572610abc", "node/dep_local/network/secret_ed25519"} <= files
    assert not [f for f in files if "/db/" in f]
    (chains / "keystore" / "617572610abc").write_text("rotated")
    assert _status(world)["reasons"] == ["custody changed since the last backup: 1 file differs (node keys 1)"]


# 4. durability: files and folders reach the disk before the record, and the record before retention

def test_everything_is_synced_before_the_record_and_retention(world, monkeypatch):
    _target(world)
    bk.now(**_kw(world, keep=1))
    events = []
    real_sync_dir, real_write, real_rm = bk._sync_dir, bk._write_json, bk.shutil.rmtree
    monkeypatch.setattr(bk, "_fsync", lambda fd: events.append("file"))
    monkeypatch.setattr(bk, "_sync_dir", lambda p: (events.append(("dir", Path(p).name)), real_sync_dir(p)))
    monkeypatch.setattr(bk, "_write_json", lambda p, o: (events.append(("record", Path(p).name)), real_write(p, o)))
    monkeypatch.setattr(bk.shutil, "rmtree", lambda p, **k: (events.append("retention"), real_rm(p, **k)))
    world["tick"]()
    bk.now(**_kw(world, keep=1))
    assert events.count("file") >= 9                                   # 8 files and the manifest
    stage_synced = max(i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "dir"
                       and e[1].endswith(".partial"))
    dep_synced = max(i for i, e in enumerate(events) if e == ("dir", "dep"))
    record = events.index(("record", "last.json"))
    assert stage_synced < dep_synced < record < events.index("retention")


# 6. a link under the target cannot lead the copy off the checked disk

def test_a_linked_deployment_folder_under_the_target_is_refused(world):
    elsewhere = world["tmp"] / "plain-disk"
    elsewhere.mkdir()
    os.symlink(elsewhere, world["target"] / "dep")
    _target(world)
    with pytest.raises(bk.BackupError, match="is a link"):
        bk.now(**_kw(world))
    assert list(elsewhere.iterdir()) == []


def test_a_deployment_folder_on_another_volume_is_refused(world):
    _target(world)
    (world["target"] / "dep").mkdir()
    dev = lambda p: 3 if "/target/dep" in str(p) else OTHER_DISK(p)     # noqa: E731 — a disk mounted there
    with pytest.raises(bk.BackupError, match="another volume"):
        bk.now(**{**_kw(world), "device": dev})


# 7. smaller ones

def test_status_says_when_the_last_backup_is_gone_from_the_target(world):
    _target(world)
    import shutil
    shutil.rmtree(bk.now(**_kw(world))["snapshot"])
    s = _status(world)
    assert s["state"] == "stale" and any("is not on the target any more" in r for r in s["reasons"])


def test_the_macos_probe_asks_about_the_device_of_the_path_itself():
    from types import SimpleNamespace as NS
    import stat as st
    table = {"/Volumes/B/backups": NS(st_dev=0x1000005, st_mode=st.S_IFDIR),
             "/dev/disk4": NS(st_dev=0, st_mode=st.S_IFBLK, st_rdev=0x1000004),
             "/dev/disk5s1": NS(st_dev=0, st_mode=st.S_IFBLK, st_rdev=0x1000005)}
    assert bk._dev_node("/Volumes/B/backups", stat=table.__getitem__,
                        devs=["/dev/disk4", "/dev/disk5s1"]) == "/dev/disk5s1"


def test_cli_refuses_a_missing_part_until_allowed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "ah"))
    vault = tmp_path / "vault"
    monkeypatch.setenv("MNEM_VAULT", str(vault))
    monkeypatch.setenv("MNEM_OPERATOR_VAULT", str(tmp_path / "opvault"))
    assert cli.main(["init", "zeta"]) == 0
    _write(vault / "custodian" / "zeta" / "k.json", DECOYS[0])
    (tmp_path / "target").mkdir()
    monkeypatch.setattr(bk, "set_target", _bound(bk.set_target))
    monkeypatch.setattr(bk, "now", _bound(bk.now))
    monkeypatch.setattr(bk, "preflight", _bound(bk.preflight))
    monkeypatch.setattr(cli, "_finalized_or_none", lambda m: None)
    assert cli.main(["backup", "zeta", "target", str(tmp_path / "target")]) == 0
    assert cli.main(["backup", "zeta", "now"]) == 0
    vault.rename(tmp_path / "vault-moved")
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "now"]) == 1
    assert "the key vault was in the last backup but is missing now" in capsys.readouterr().err
    assert cli.main(["backup", "zeta", "now", "--allow-missing"]) == 0
    out = capsys.readouterr().out
    assert "gone on purpose (--allow-missing): the key vault was in the last backup but is missing now" in out
    _no_decoys(out)


# ---- re-review of #1247 ----

def test_a_linked_chains_folder_still_backs_up_the_node_keys(world):
    """R1: <data>/chain/chains as a link is followed, as _walk follows linked folders."""
    real = world["tmp"] / "node-elsewhere" / "chains"
    _write(real / "dep_local" / "keystore" / "617572610abc", "aura-DECOY")
    _write(real / "dep_local" / "network" / "secret_ed25519", "p2p-DECOY")
    os.symlink(real, world["data"] / "chain" / "chains")
    _target(world)
    files = _manifest_files(bk.now(**_kw(world))["snapshot"])
    assert {"node/dep_local/keystore/617572610abc", "node/dep_local/network/secret_ed25519"} <= files


def test_a_dangling_chains_link_is_a_problem(world):
    os.symlink(world["tmp"] / "gone", world["data"] / "chain" / "chains")
    _target(world)
    with pytest.raises(bk.BackupError, match="points nowhere"):
        bk.now(**_kw(world))


@pytest.mark.parametrize("which, label", [("MNEM_VAULT", "the key vault"),
                                          ("MNEM_OPERATOR_VAULT", "the operator vault")])
def test_a_founded_archive_whose_vault_cannot_be_found_is_refused(world, which, label):
    """R2: the first backup of a founded archive with no vault anywhere is refused, and status says so."""
    env = {k: v for k, v in world["env"].items() if k != which}      # unset; nothing recorded; no ~ default
    _target(world)
    with pytest.raises(bk.BackupError, match=f"{label} cannot be found.*nothing was copied"):
        bk.now(**{**_kw(world), "env": env})
    assert not (world["data"] / "backup" / "last.json").exists()
    s = bk.status(data=world["data"], deployment="dep", env=env, clock=lambda: world["clock"][0])
    assert s["state"] == "needed" and any(f"{label} cannot be found" in r for r in s["reasons"])
    bk.now(**{**_kw(world), "env": env, "allow_missing": True})     # the person's word


def test_pointing_at_another_vault_cannot_rotate_the_old_one_away(world):
    """R3: with keep=2, a vault B in place of vault A is refused (most of A's files are gone); with
    --allow-missing, the newest backup holding A's files is still kept however many runs follow."""
    _target(world)
    bk.now(**_kw(world, keep=2))
    other = world["tmp"] / "vault-b"
    _write(other / "custodian" / "other" / "seat" / "other-keyring.json", "b")
    env_b = {**world["env"], "MNEM_VAULT": str(other)}
    world["tick"]()
    with pytest.raises(bk.BackupError, match="the key vault: 1 of 1 files the last backup held are gone"):
        bk.now(**{**_kw(world, keep=2), "env": env_b})
    s = bk.status(data=world["data"], deployment="dep", env=env_b, clock=lambda: world["clock"][0])
    assert "the key vault: 1 of 1 files the last backup held are gone" in s["reasons"]
    for _ in range(3):
        world["tick"](60)
        bk.now(**{**_kw(world, keep=2), "env": env_b, "allow_missing": True})
    held = [s for s in bk.snapshots(world["target"] / "dep")
            if "vault/custodian/dep/seat/dep-keyring.json" in _manifest_files(s)]
    assert held, "the only backup of vault A was rotated away"


def test_a_target_on_the_same_physical_disk_is_refused(world, monkeypatch):
    """R4: another APFS volume in the internal container has its own st_dev but the same physical disk."""
    monkeypatch.setattr(bk, "physical_disks", lambda p: frozenset({"disk0"}))
    with pytest.raises(bk.BackupError, match="same physical disk"):
        _target(world)


@pytest.mark.parametrize("broken", ["device", "disks"])
def test_a_disk_check_that_cannot_answer_refuses(world, monkeypatch, broken):
    def boom(p):
        raise OSError(5, "Input/output error")
    if broken == "device":
        with pytest.raises(bk.BackupError, match="cannot tell"):
            bk.set_target(world["target"], data=world["data"], probe=ENCRYPTED, device=boom)
    else:
        monkeypatch.setattr(bk, "physical_disks", lambda p: frozenset())
        with pytest.raises(bk.BackupError, match="cannot tell"):
            _target(world)


def test_macos_physical_disks_read_the_apfs_physical_store():
    import plistlib
    import subprocess

    def run(answer):
        return lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, plistlib.dumps(answer), b"")
    assert bk._macos_physical_disks("/dev/disk3s5", run=run(
        {"APFSPhysicalStores": [{"APFSPhysicalStore": "disk0s2"}], "ParentWholeDisk": "disk3"})) == {"disk0"}
    assert bk._macos_physical_disks("/dev/disk7s1", run=run({"ParentWholeDisk": "disk7"})) == {"disk7"}


def test_linux_physical_disks_follow_slaves_to_the_whole_disk(tmp_path):
    sysdev = tmp_path / "sys"
    (sysdev / "block" / "sda" / "sda2").mkdir(parents=True)
    (sysdev / "block" / "dm-0" / "slaves").mkdir(parents=True)
    os.symlink(sysdev / "block" / "sda" / "sda2", sysdev / "block" / "dm-0" / "slaves" / "sda2")
    (sysdev / "dev" / "block").mkdir(parents=True)
    os.symlink(sysdev / "block" / "dm-0", sysdev / "dev" / "block" / "253:0")
    assert bk._linux_physical_disks("253:0", sys_root=sysdev) == {"sda"}


def test_the_target_device_must_be_the_one_seen_at_preflight(world):
    """R5: the device checked at preflight is the one written to (a disk swapped between the two is refused)."""
    _target(world)
    calls = {"n": 0}

    def dev(p):
        if "/target" in str(p):
            calls["n"] += 1
            return 2 if calls["n"] == 1 else 7          # a different disk appears after the check
        return 1
    with pytest.raises(bk.BackupError, match="changed since it was checked"):
        bk.now(**{**_kw(world), "device": dev})


def test_latest_moves_only_after_the_full_sync(world, monkeypatch):
    _target(world)
    events = []
    real_full, real_latest = bk._full_sync, bk._point_latest
    monkeypatch.setattr(bk, "_full_sync", lambda p: (events.append("full"), real_full(p)))
    monkeypatch.setattr(bk, "_point_latest", lambda d, n: (events.append("latest"), real_latest(d, n)))
    bk.now(**_kw(world))
    assert events.index("full") < events.index("latest")


def test_with_the_target_detached_it_is_not_fresh(world):
    _target(world)
    bk.now(**_kw(world))
    world["target"].rename(world["tmp"] / "unplugged")
    s = _status(world)
    assert s["state"] == "stale" and s["target_present"] is False
    assert any(r.startswith("not verified: the target is not attached") for r in s["reasons"])


def test_snapshots_sort_numerically(tmp_path):
    for n in ("20270101T000000Z", "20270101T000000Z-10", "20270101T000000Z-2", "20261231T235959Z"):
        (tmp_path / n).mkdir()
    assert [p.name for p in bk.snapshots(tmp_path)] == ["20261231T235959Z", "20270101T000000Z",
                                                        "20270101T000000Z-2", "20270101T000000Z-10"]


def test_a_stage_left_by_a_dead_run_is_named_then_removed(world):
    """#1250 review 4, finding 3: `now` holds now.lock, so a stage folder it finds is a dead run's (killed
    mid-copy): status names it, and the next `now` removes it."""
    _target(world)
    bk.now(**_kw(world))
    tag = bk.stage_tag(bk.archive_identity(world["data"]))
    other = world["target"] / "dep" / f".{bk._stamp(world['clock'][0])}.{tag}.x1y2.partial"
    _write(other / "data" / "chain" / "half-copied", "a dead run's copy")
    s = _status(world)
    assert s["state"] == "stale" and any(other.name in r and "interrupted" in r for r in s["reasons"])
    world["tick"]()
    r = bk.now(**_kw(world))
    assert not other.exists() and other.name in r["removed_partial"]


# ---- the third review of #1247 ----

def _plist_run(answers: dict, images: list):
    """A `run` double: `diskutil info -plist <what>` answers from `answers[what]`, `hdiutil info -plist` lists
    `images`."""
    import plistlib
    import subprocess

    def run(cmd, **k):
        if cmd[0] == "hdiutil":
            return subprocess.CompletedProcess(cmd, 0, plistlib.dumps({"images": images}), b"")
        what = cmd[-1]
        if what not in answers:
            return subprocess.CompletedProcess(cmd, 1, b"", b"no such disk")
        return subprocess.CompletedProcess(cmd, 0, plistlib.dumps(answers[what]), b"")
    return run


def _image(path: str, *devs: str) -> dict:
    return {"image-path": path, "system-entities": [{"dev-entry": d} for d in devs]}


def test_macos_an_image_resolves_to_the_disk_its_file_is_on():
    """B1 (seen live by the reviewer): an attached image's APFS store is its own virtual disk (disk4); the disk
    that matters is the one holding the image FILE (disk0, the data's)."""
    answers = {"/dev/disk5s1": {"APFSPhysicalStores": [{"APFSPhysicalStore": "disk4s1"}], "ParentWholeDisk": "disk5"},
               "/dev/disk3s5": {"APFSPhysicalStores": [{"APFSPhysicalStore": "disk0s2"}], "ParentWholeDisk": "disk3"}}
    run = _plist_run(answers, [_image("/Users/x/bk.dmg", "/dev/disk4", "/dev/disk4s1", "/dev/disk5")])
    node_of = {"/Users/x/bk.dmg": "/dev/disk3s5"}.get
    assert bk._macos_physical_disks("/dev/disk5s1", run=run, node_of=node_of) == {"disk0"}


def test_macos_an_image_inside_an_image_resolves_all_the_way_down():
    answers = {"/dev/disk7s1": {"APFSPhysicalStores": [{"APFSPhysicalStore": "disk6s1"}]},
               "/dev/disk5s1": {"APFSPhysicalStores": [{"APFSPhysicalStore": "disk4s1"}]},
               "/dev/disk3s5": {"APFSPhysicalStores": [{"APFSPhysicalStore": "disk0s2"}]}}
    run = _plist_run(answers, [_image("/Users/x/outer.dmg", "/dev/disk4"),
                               _image("/Volumes/outer/inner.dmg", "/dev/disk6")])
    node_of = {"/Users/x/outer.dmg": "/dev/disk3s5", "/Volumes/outer/inner.dmg": "/dev/disk5s1"}.get
    assert bk._macos_physical_disks("/dev/disk7s1", run=run, node_of=node_of) == {"disk0"}


def test_macos_an_image_whose_file_cannot_be_placed_is_unknown():
    answers = {"/dev/disk5s1": {"APFSPhysicalStores": [{"APFSPhysicalStore": "disk4s1"}]}}
    run = _plist_run(answers, [_image("/gone/bk.dmg", "/dev/disk4")])
    assert bk._macos_physical_disks("/dev/disk5s1", run=run, node_of=lambda p: None) == set()


def test_linux_a_loop_device_resolves_to_the_disk_of_its_backing_file(tmp_path):
    """B1 on Linux: LUKS on a loop file resolves to loopN; the disk that matters holds the backing file."""
    sysdev = tmp_path / "sys"
    (sysdev / "block" / "sda" / "sda2").mkdir(parents=True)
    (sysdev / "block" / "loop0" / "loop").mkdir(parents=True)
    (sysdev / "block" / "loop0" / "loop" / "backing_file").write_text("/home/x/bk.img\n")
    (sysdev / "block" / "dm-0" / "slaves").mkdir(parents=True)
    os.symlink(sysdev / "block" / "loop0", sysdev / "block" / "dm-0" / "slaves" / "loop0")
    (sysdev / "dev" / "block").mkdir(parents=True)
    os.symlink(sysdev / "block" / "dm-0", sysdev / "dev" / "block" / "253:0")
    os.symlink(sysdev / "block" / "sda" / "sda2", sysdev / "dev" / "block" / "8:2")
    dev_of = {"/home/x/bk.img": "8:2"}.get
    assert bk._linux_physical_disks("253:0", sys_root=sysdev, dev_of=dev_of) == {"sda"}
    assert bk._linux_physical_disks("253:0", sys_root=sysdev, dev_of=lambda p: None) == set()


@pytest.mark.parametrize("where", ["vault", "opvault", "usb"])
def test_a_target_on_the_disk_of_a_custody_source_is_refused(world, monkeypatch, where):
    """S1: not only the data's disk: the key vault's, the operator vault's and a recorded keyring's too."""
    usb = world["tmp"] / "usb" / "dep-keyring.json"
    _write(usb, DECOYS[0])
    rec = json.loads((world["data"] / "founding.json").read_text())
    rec["keyring_locations"] = [str(usb)]
    (world["data"] / "founding.json").write_text(json.dumps(rec))
    monkeypatch.setattr(bk, "physical_disks", lambda p: frozenset(
        {"disk9" if ("/target" in str(p) or f"/{where}" in str(p)) else "disk0"}))
    with pytest.raises(bk.BackupError, match="same physical disk as"):
        bk.set_target(world["target"], data=world["data"], probe=ENCRYPTED, device=OTHER_DISK,
                      home=world["tmp"] / "fakehome", env=world["env"])


def test_a_full_target_is_a_sentence_not_a_traceback(world, monkeypatch):
    """N1: ENOSPC / EIO while copying or making folders is a BackupError; the stage is removed."""
    _target(world)

    def full(src, dst):
        raise OSError(28, "No space left on device", str(dst))
    monkeypatch.setattr(bk, "_copy_hashed", full)
    with pytest.raises(bk.BackupError, match="No space left on device"):
        bk.now(**_kw(world))
    assert not [p for p in (world["target"] / "dep").iterdir() if p.name.endswith(".partial")]

    def eio(base, rel_dir, made):
        raise OSError(5, "Input/output error", str(base))
    monkeypatch.setattr(bk, "_copy_hashed", REAL_COPY)
    monkeypatch.setattr(bk, "_mkdirs", eio)
    with pytest.raises(bk.BackupError, match="Input/output error"):
        bk.now(**_kw(world))


REAL_COPY = bk._copy_hashed


def test_two_backups_at_once_are_refused(world):
    """N2: two `now` runs would share last.json's tmp and retention: the second is refused."""
    _target(world)
    held = bk.hold_run_lock(world["data"], "dep")
    try:
        with pytest.raises(bk.BackupError, match="another backup of dep is running"):
            bk.now(**_kw(world))
    finally:
        held.release()
    bk.now(**_kw(world))


def test_a_broken_latest_pointer_is_reported(world):
    """N3: verify and status say when `latest` is broken and the newest backup was used instead."""
    _target(world)
    snap = Path(bk.now(**_kw(world))["snapshot"])
    link = world["target"] / "dep" / "latest"
    link.unlink()
    os.symlink("20990101T000000Z", link)
    v = bk.verify(data=world["data"], deployment="dep")
    assert v["ok"] and v["snapshot"] == str(snap) and "latest" in v["note"]
    s = _status(world)
    assert s["state"] == "stale" and any("`latest` pointer" in r for r in s["reasons"])


# ---- the fourth review of #1247 ----

@pytest.mark.parametrize("how", ["deleted", "unreadable"])
def test_a_lost_target_record_is_not_fresh(world, how):
    """1: `now` and `verify` refuse without target.json, so status must not say fresh."""
    _target(world)
    bk.now(**_kw(world))
    assert _status(world)["state"] == "fresh"
    rec = world["data"] / "backup" / "target.json"
    if how == "deleted":
        rec.unlink()
    else:
        rec.write_text("{not json")
    s = _status(world)
    assert s["state"] == "stale"
    assert any(r.startswith("the backup target is not recorded any more") for r in s["reasons"])


def test_a_linked_folder_inside_a_vault_on_the_targets_disk_is_refused(world, monkeypatch):
    """2: the vault root is on another disk, but a folder linked inside it lives on the target's disk."""
    vault = Path(world["env"]["MNEM_VAULT"])
    usb = world["tmp"] / "usb" / "dep"
    usb.mkdir(parents=True)
    (vault / "custodian" / "dep").rename(usb)
    os.symlink(usb, vault / "custodian" / "dep")
    _target(world)
    monkeypatch.setattr(bk, "physical_disks", lambda p: frozenset(
        {"disk9" if ("/target" in str(p) or "/usb" in str(p)) else "disk0"}))
    with pytest.raises(bk.BackupError, match="same physical disk as the target"):
        bk.now(**_kw(world))
    assert not (world["data"] / "backup" / "last.json").exists()


# ---- the fifth review of #1247 ----

def _other_archive(world, name="dep"):
    """Another archive with the same deployment name (another machine, or another ARANN_HOME)."""
    data = world["tmp"] / "elsewhere" / name / "arann"
    _write(data / "secrets" / "capability-key", "other")
    _write(data / "founding.json", json.dumps({"custodian_addr": "5Other"}))
    _write(data / "chain" / "spec.raw.json", "another chain's spec")
    _write(data / "chain" / "genesis-hash", "0xother")
    bk.set_target(world["target"], data=data, probe=ENCRYPTED, device=OTHER_DISK, home=world["tmp"] / "fakehome")
    return data


def test_the_archive_is_recorded_in_each_backup(world):
    _write(world["data"] / "chain" / "genesis-hash", "0xabc")
    _target(world)
    snap = Path(bk.now(**_kw(world))["snapshot"])
    man = json.loads((snap / "MANIFEST.json").read_text())
    assert man["archive"]["genesis"] == "0xabc" and man["archive"]["chainspec"]
    assert json.loads((world["data"] / "backup" / "last.json").read_text())["archive"] == man["archive"]


def test_another_archive_with_the_same_name_cannot_share_the_folder(world):
    """Two archives named `dep` share <target>/dep: the second must not rotate the first one's backups away."""
    _target(world)
    mine = [Path(bk.now(**_kw(world, keep=1))["snapshot"]).name]
    other = _other_archive(world)
    with pytest.raises(bk.BackupError, match="another archive"):
        bk.now(**{**_kw(world, keep=1), "data": other})
    assert [p.name for p in bk.snapshots(world["target"] / "dep")] == mine


def test_the_same_archive_after_its_first_up_is_still_the_same(world):
    """Before the first `up` only the chainspec is known; the genesis recorded later does not make it another."""
    _target(world)
    bk.now(**_kw(world))
    _write(world["data"] / "chain" / "genesis-hash", "0xabc")
    world["tick"]()
    bk.now(**_kw(world))


def test_a_key_file_that_is_a_link_is_disk_checked(world, monkeypatch):
    """Nit: a FILE linked into a vault, on the target's disk, is refused like a linked folder."""
    vault = Path(world["env"]["MNEM_VAULT"])
    key = vault / "custodian" / "dep" / "seat" / "dep-keyring.json"
    usb = world["tmp"] / "usb" / "dep-keyring.json"
    usb.parent.mkdir(parents=True)
    key.rename(usb)
    os.symlink(usb, key)
    _target(world)
    monkeypatch.setattr(bk, "physical_disks", lambda p: frozenset(
        {"disk9" if ("/target" in str(p) or "/usb" in str(p)) else "disk0"}))
    with pytest.raises(bk.BackupError, match="same physical disk as the target"):
        bk.now(**_kw(world))


def test_a_backup_that_could_not_be_removed_is_not_listed_as_removed(world, monkeypatch):
    _target(world)
    for _ in range(3):
        world["tick"](60)
        r = bk.now(**_kw(world, keep=1))
    monkeypatch.setattr(bk.shutil, "rmtree", lambda p, **k: None)      # a removal that fails silently
    world["tick"](60)
    r = bk.now(**_kw(world, keep=1))
    assert r["removed"] == [] and r["not_removed"]

# ---- the data part (decision 4) ----

ALL = ("chain", "object-store", "datastore", "intake", "toolbox", "processor", "watcher")


def _with_data(w):
    d = w["data"]
    _write(d / "chain" / "chains" / "dep" / "db" / "full" / "000001.sst", "chain-db-bytes")
    _write(d / "object-store" / "arann-dep-content" / "book" / "obj", "sealed-bytes")
    _write(d / "datastore" / "WEB-INF" / "appengine-generated" / "local_db.bin", "datastore-bytes")
    _write(d / "intake" / "deposit.json", "{}")
    _write(d / "media-store" / "cache", "a cache, not backed up")


def test_data_parts_are_only_local_services_folders(world):
    _with_data(world)
    assert [p.name for p in bk.data_parts(world["data"], ALL)] == ["data/chain", "data/object-store",
                                                                    "data/datastore", "data/intake"]
    assert [p.name for p in bk.data_parts(world["data"], ["chain"])] == ["data/chain"]   # the rest on GCP


def test_now_with_data_copies_it_into_the_same_manifest(world):
    _with_data(world)
    _target(world)
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 5000))
    snap = Path(r["snapshot"])
    man = json.loads((snap / "MANIFEST.json").read_text())
    assert man["has_data"] is True and r["with_data"] is True
    for rel in ("data/chain/chains/dep/db/full/000001.sst", "data/object-store/arann-dep-content/book/obj",
                "data/datastore/WEB-INF/appengine-generated/local_db.bin", "data/intake/deposit.json"):
        assert rel in man["files"]
    assert not [f for f in man["files"] if "media-store" in f]
    assert bk.verify(data=world["data"], deployment="dep")["ok"]
    for root, dirs, files in os.walk(snap / "data"):
        assert all(stat.S_IMODE(os.stat(Path(root) / x).st_mode) == 0o700 for x in dirs)
        assert all(stat.S_IMODE(os.stat(Path(root) / x).st_mode) == 0o600 for x in files)
    last = json.loads((world["data"] / "backup" / "last.json").read_text())
    assert last["data"]["finalized"] == 5000 and last["data"]["snapshot"] == snap.name
    assert not [p for p in last["parts"] if p.startswith("data/")]            # custody parts only
    s = _status(world, ALL, finalized=lambda: 5100)
    assert s["state"] == "fresh" and s["data"]["state"] == "fresh"
    (world["data"] / "object-store" / "arann-dep-content" / "book" / "obj2").write_text("more")
    assert "custody changed" not in " ".join(_status(world, ALL)["reasons"])  # data never moves the fingerprint


def test_without_a_data_backup_it_is_stale(world):
    _with_data(world)
    _target(world)
    bk.now(**_kw(world))
    s = _status(world, ALL)
    assert s["state"] == "stale" and s["data"]["state"] == "needed"
    assert s["reasons"] == ["the data part (chain, object store, datastore) has not been backed up yet: "
                            "arann backup dep now --data (add --stop if it runs)"]


def test_the_chain_past_the_data_backup_makes_it_stale(world):
    _with_data(world)
    _target(world)
    bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 5000))
    assert _status(world, ALL, finalized=lambda: 6000)["state"] == "fresh"
    s = _status(world, ALL, finalized=lambda: 6001)
    assert s["state"] == "stale"
    assert s["reasons"] == ["the chain is 1,001 blocks past the last data backup (block 5,000; more than 1,000)"]


def test_an_old_data_part_is_stale_even_after_a_custody_backup(world):
    _with_data(world)
    _target(world)
    bk.now(**_kw(world, with_data=True, local_services=ALL))
    world["tick"](25 * 3600)
    bk.now(**_kw(world))           # custody only: not refused as "missing", the data record is carried
    s = _status(world, ALL)
    assert s["state"] == "stale" and s["reasons"] == ["the data part is older than 24h (25 h)"]


def test_retention_keeps_the_newest_data_backup(world):
    _with_data(world)
    _target(world)
    data_snap = Path(bk.now(**_kw(world, with_data=True, local_services=ALL, keep=2))["snapshot"]).name
    for _ in range(4):
        world["tick"](60)
        bk.now(**_kw(world, keep=2))
    left = [p.name for p in bk.snapshots(world["target"] / "dep")]
    assert len(left) == 3 and left[0] == data_snap


def test_status_says_when_the_data_backup_is_gone_from_the_target(world):
    import shutil
    _with_data(world)
    _target(world)
    data_snap = bk.now(**_kw(world, with_data=True, local_services=ALL))["snapshot"]
    world["tick"]()
    bk.now(**_kw(world))
    shutil.rmtree(data_snap)
    s = _status(world, ALL)
    assert s["state"] == "stale" and s["reasons"] == [
        f"the last data backup ({Path(data_snap).name}) is not on the target any more"]


# ---- the command line: --stop (review of #1250, finding 5) ----

class _Row:
    def __init__(self, name, running):
        self.name, self.running = name, running


BEFORE = {"backend": "session", "up": True}


class _Calls(list):
    """The calls the doubles saw; `.st` is the doubles' running flag."""


def _cli_world(tmp_path, monkeypatch, *, running=True, up_rc=0, up_raises=None, down_raises=None,
               names=("chain", "datastore"), up_starts=None):
    """`names`: the services that run while `running`; `up_starts`: whether the fake up starts them (default:
    when it exits 0). `st["loaded"]` adds a chain unit that is loaded but not running (a crash loop)."""
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "ah"))
    monkeypatch.setenv("MNEM_VAULT", str(tmp_path / "vault"))
    monkeypatch.setenv("MNEM_OPERATOR_VAULT", str(tmp_path / "opvault"))
    assert cli.main(["init", "zeta"]) == 0
    data = cli.data_dir("zeta")
    _write(data / "chain" / "db" / "x.sst", "db")
    _write(data / "datastore" / "WEB-INF" / "local_db.bin", "ds")
    (data / "arann-state.json").write_text(json.dumps(BEFORE))
    (tmp_path / "target").mkdir()
    for fn in ("set_target", "now", "preflight"):
        monkeypatch.setattr(bk, fn, _bound(getattr(bk, fn)))
    monkeypatch.setattr(cli, "_finalized_or_none", lambda m: 777)
    assert cli.main(["backup", "zeta", "target", str(tmp_path / "target")]) == 0
    calls = _Calls()
    st = calls.st = {"running": running, "loaded": False}
    monkeypatch.setattr(cli, "backend_for", lambda m, session=None: type("B", (), {"name": "session"})())

    def status(m, b):
        return [_Row(n, st["running"] and n in names) for n in ("chain", "datastore")]
    monkeypatch.setattr(cli.controller, "status", status)
    monkeypatch.setattr(cli.controller, "loaded", lambda m, b: sorted(
        {r.name for r in status(m, b) if r.running} | ({"chain"} if st["loaded"] else set())), raising=False)

    def down(m, b, say=print):
        calls.append("down")
        if down_raises:
            raise down_raises
        st["running"] = False
        return type("R", (), {"failed": []})()
    monkeypatch.setattr(cli.controller, "down", down)

    def up(a):
        calls.append("up")
        if up_raises:
            raise up_raises
        st["running"] = (up_rc == 0) if up_starts is None else up_starts
        return up_rc
    monkeypatch.setattr(cli, "cmd_up", up)
    return data, calls


def _state_file(data) -> dict:
    p = data / "arann-state.json"
    return json.loads(p.read_text()) if p.exists() else {}


def test_cli_a_running_deployment_is_not_stopped_without_the_flag(tmp_path, monkeypatch, capsys):
    """--data on a running deployment: custody is copied, the data part is not, and the exit is 1."""
    data, calls = _cli_world(tmp_path, monkeypatch)
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "now", "--data"]) == 1
    out = capsys.readouterr()
    said = out.out + out.err
    assert calls == [] and "the data part was NOT copied: chain, datastore running" in said and "--stop" in said
    last = json.loads((data / "backup" / "last.json").read_text())
    assert last["data"] is None and isinstance(last["fingerprint"], str)
    assert _state_file(data) == BEFORE and not bk.copy_lock(data).exists()


def test_cli_plain_now_copies_no_data_part(tmp_path, monkeypatch, capsys):
    """D: the data part is opt-in, so a plain `now` (stopped or running) copies custody alone, quickly."""
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "now"]) == 0
    out = capsys.readouterr().out
    assert calls == [] and "--data" in out
    assert json.loads((data / "backup" / "last.json").read_text())["data"] is None
    assert _state_file(data) == BEFORE and not bk.copy_lock(data).exists()


def test_cli_stop_stops_copies_at_rest_and_starts_again(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch)
    seen = {}
    bound_now = bk.now

    def watching_now(**k):
        seen.update(running=cli.controller.status(None, None)[0].running, state=_state_file(data),
                    lock=bk.copy_in_progress(data))
        return bound_now(**k)
    monkeypatch.setattr(bk, "now", watching_now)
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "now", "--stop", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)          # stdout is the JSON alone
    assert calls == ["down", "up"] and r["started_again"] is True
    assert seen == {"running": False, "state": {"backend": "session", "up": False}, "lock": os.getpid()}
    assert r["with_data"] is True and r["parts"]["data/chain"] == 1 and r["parts"]["data/datastore"] == 1
    assert json.loads((data / "backup" / "last.json").read_text())["data"]["finalized"] == 777
    assert not bk.copy_lock(data).exists()


@pytest.mark.parametrize("how", [{"up_rc": 1}, {"up_raises": SystemExit("no manifest")},
                                 {"up_raises": RuntimeError("launchd said no")}])
def test_cli_a_failed_start_puts_the_state_back(tmp_path, monkeypatch, capsys, how):
    """5a, 5c: up failing (an exit code, or an exception) writes the state from before back, so keep-healthy
    starts it on its next tick; the person is told, and the backup exits 1."""
    data, calls = _cli_world(tmp_path, monkeypatch, **how)
    assert cli.main(["backup", "zeta", "now", "--stop"]) == 1
    assert calls == ["down", "up"] and _state_file(data) == BEFORE
    err = capsys.readouterr().err
    assert "did not start again" in err and "arann up zeta" in err
    assert json.loads((data / "backup" / "last.json").read_text())["data"]["finalized"] == 777   # copy kept


def test_cli_a_stop_that_raises_still_starts_it_again(tmp_path, monkeypatch):
    """5b: the stop is inside the try, so a part-way stop is started again."""
    data, calls = _cli_world(tmp_path, monkeypatch, down_raises=RuntimeError("unit would not stop"))
    with pytest.raises(RuntimeError):
        cli.main(["backup", "zeta", "now", "--stop"])
    assert calls == ["down", "up"] and not bk.copy_lock(data).exists()


def test_cli_an_unencrypted_target_stops_nothing(tmp_path, monkeypatch, capsys):
    """5d: the target is checked before anything stops."""
    data, calls = _cli_world(tmp_path, monkeypatch)
    monkeypatch.setattr(bk, "preflight", lambda **k: (_ for _ in ()).throw(bk.BackupError(
        "Scratch (apfs) is not encrypted")))
    assert cli.main(["backup", "zeta", "now", "--stop"]) == 1
    assert calls == [] and _state_file(data) == BEFORE and "not encrypted" in capsys.readouterr().err


def test_cli_a_stopped_deployment_is_held_stopped_during_the_copy(tmp_path, monkeypatch, capsys):
    """5e: not running and no --stop: the data part is copied, with the state up:false and the copy lock held,
    so keep-healthy and `arann up` (the console's Start) cannot start the chain mid-copy."""
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    seen = {}
    bound_now = bk.now

    def watching_now(**k):
        seen["state"] = _state_file(data)
        seen["up_refused"] = REAL_CMD_UP(argparse.Namespace(deployment="zeta"))
        seen["why"] = capsys.readouterr().err
        return bound_now(**k)
    monkeypatch.setattr(bk, "now", watching_now)
    assert cli.main(["backup", "zeta", "now", "--data"]) == 0
    assert calls == [] and seen["state"] == {"backend": "session", "up": False}
    assert seen["up_refused"] == 1 and "is copying the data part" in seen["why"]
    assert _state_file(data) == BEFORE and not bk.copy_lock(data).exists()
    assert json.loads((data / "backup" / "last.json").read_text())["data"] is not None


def test_cli_stop_starts_again_even_when_the_copy_fails(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch)
    monkeypatch.setattr(bk, "now", lambda **k: (_ for _ in ()).throw(bk.BackupError("the disk is full")))
    assert cli.main(["backup", "zeta", "now", "--stop"]) == 1
    assert calls == ["down", "up"] and "the disk is full" in capsys.readouterr().err
    assert not bk.copy_lock(data).exists()


def test_a_lock_left_by_a_process_that_is_gone_does_not_block(tmp_path):
    data = tmp_path / "d"
    _write(bk.copy_lock(data), "999999999")
    assert bk.copy_in_progress(data) is None
    lock = bk.hold_copy_lock(data)
    assert json.loads(bk.copy_lock(data).read_text())["pid"] == os.getpid()
    lock.release()


# ---- the re-review of #1250 (A-G) ----

def test_a_lock_file_nobody_holds_is_not_a_copy_in_progress(tmp_path):
    """B: the lock is a flock, not a pid. A file naming a LIVE pid (pid 1, or one reused after a reboot) but
    held by nobody does not block `arann up`."""
    data = tmp_path / "d"
    _write(bk.copy_lock(data), json.dumps({"pid": 1, "state_before": BEFORE}))
    assert bk.copy_in_progress(data) is None
    assert bk.interrupted_copy(data) == {"pid": 1, "state_before": BEFORE}


def test_the_copy_lock_is_held_until_released(tmp_path):
    data = tmp_path / "d"
    data.mkdir()                     # the lock lives in <data>/backup, and never makes <data> itself
    lock = bk.hold_copy_lock(data, state_before=BEFORE)
    rec = json.loads(bk.copy_lock(data).read_text())
    assert rec["pid"] == os.getpid() and rec["state_before"] == BEFORE
    assert bk.copy_in_progress(data) == os.getpid() and bk.interrupted_copy(data) is None
    with pytest.raises(bk.BackupError, match="another backup"):
        bk.hold_copy_lock(data)
    lock.release()
    assert not bk.copy_lock(data).exists() and bk.copy_in_progress(data) is None


def _killed_copy(data):
    """What a backup killed (SIGKILL) mid-copy leaves: up:false, its lock (not held), its pause markers."""
    from arann.launch import paused_marker
    (data / "arann-state.json").write_text(json.dumps({"backend": "session", "up": False}))
    _write(bk.copy_lock(data), json.dumps({"pid": 999999999, "state_before": BEFORE}))
    _write(paused_marker(data, "index"), bk.HELD_WHY + " (pid 999999999)\n")
    _write(paused_marker(data, "media"), "the person's own pause\n")
    return paused_marker


@pytest.mark.parametrize("argv", [["up", "zeta"], ["keep", "zeta", "tick"], ["backup", "zeta", "now"]])
def test_a_killed_copy_is_put_back_by_the_next_up_tick_or_backup(tmp_path, monkeypatch, argv):
    """B: the next `up`, keep-healthy tick or backup puts back the state from before the killed copy and lifts
    only the pauses the backup made; the person's own pause stays."""
    data, _calls = _cli_world(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "cmd_up", REAL_CMD_UP)
    paused_marker = _killed_copy(data)
    cli.main(argv)
    assert not bk.copy_lock(data).exists()
    assert not paused_marker(data, "index").exists() and paused_marker(data, "media").exists()
    assert _state_file(data) == BEFORE


def test_cli_a_service_started_after_the_lock_is_not_copied(tmp_path, monkeypatch, capsys):
    """A: `running` is read AFTER the lock is taken and the state is up:false. A service that started in
    between drops the data part (custody is still copied), and the exit is 1."""
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    taking = bk.hold_copy_lock

    def racing(*a, **k):
        lock = taking(*a, **k)
        calls.st["running"] = True                    # something started just before the lock
        return lock
    monkeypatch.setattr(bk, "hold_copy_lock", racing)
    assert cli.main(["backup", "zeta", "now", "--data"]) == 1
    said = "".join(capsys.readouterr())
    assert calls == [] and "NOT copied" in said
    last = json.loads((data / "backup" / "last.json").read_text())
    assert last["data"] is None and isinstance(last["fingerprint"], str)
    assert _state_file(data) == BEFORE and not bk.copy_lock(data).exists()


def test_now_a_fifo_in_a_data_folder_drops_only_the_data_part(world):
    """C: custody first; a fifo in a data folder drops the data part with a reason, custody is kept."""
    _with_data(world)
    _target(world)
    os.mkfifo(world["data"] / "intake" / "pipe")
    r = bk.now(**_kw(world, with_data=True, local_services=ALL))
    assert r["with_data"] is False and "pipe" in r["data_error"]
    man = json.loads((Path(r["snapshot"]) / "MANIFEST.json").read_text())
    assert man["has_data"] is False and not [f for f in man["files"] if f.startswith("data/")]
    assert not (Path(r["snapshot"]) / "data").exists()
    assert bk.verify(data=world["data"], deployment="dep")["ok"]
    assert json.loads((world["data"] / "backup" / "last.json").read_text())["data"] is None


def test_now_an_unreadable_data_file_drops_only_the_data_part(world):
    _with_data(world)
    _target(world)
    bad = world["data"] / "object-store" / "arann-dep-content" / "book" / "obj"
    os.chmod(bad, 0)
    try:
        r = bk.now(**_kw(world, with_data=True, local_services=ALL))
    finally:
        os.chmod(bad, 0o600)
    assert r["with_data"] is False and r["data_error"]
    assert not (Path(r["snapshot"]) / "data").exists()
    assert bk.verify(data=world["data"], deployment="dep")["ok"]


def test_cli_a_fifo_exits_1_with_custody_kept(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    os.mkfifo(data / "datastore" / "sock")
    assert cli.main(["backup", "zeta", "now", "--data"]) == 1
    assert "sock" in "".join(capsys.readouterr())
    last = json.loads((data / "backup" / "last.json").read_text())
    assert last["data"] is None and isinstance(last["fingerprint"], str)
    assert _state_file(data) == BEFORE and not bk.copy_lock(data).exists()


def test_now_without_room_on_the_target_drops_the_data_part(world):
    """D: free space is checked before the data part is copied."""
    _with_data(world)
    _target(world)
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, free=lambda p: 10))
    assert r["with_data"] is False and "free" in r["data_error"]
    assert bk.verify(data=world["data"], deployment="dep")["ok"]


def test_status_names_a_data_folder_not_in_the_last_data_backup(world):
    """E: a data folder holding files that the last data backup did not hold is named."""
    _with_data(world)
    _target(world)
    bk.now(**_kw(world, with_data=True, local_services=ALL))
    (world["data"] / "watcher").mkdir()                         # empty: nothing to lose yet
    assert _status(world, ALL)["state"] == "fresh"
    _write(world["data"] / "toolbox" / "directory.json", "{}")
    s = _status(world, ALL)
    assert s["state"] == "stale" and s["reasons"] == [
        "the toolbox's state (toolbox) holds files but was not in the last data backup"]


def test_processor_and_watcher_state_are_in_the_data_part(world):
    """F: the processor's state, the watcher's state and its watchlist are copied; media-store (a cache) not."""
    _with_data(world)
    _target(world)
    _write(world["data"] / "processor" / "state" / "rules.json", "{}")
    _write(world["data"] / "watcher" / "watch-state.sqlite", "sqlite")
    _write(world["data"] / "watchlist.json", "[]")
    r = bk.now(**_kw(world, with_data=True, local_services=ALL))
    files = json.loads((Path(r["snapshot"]) / "MANIFEST.json").read_text())["files"]
    for rel in ("data/processor/state/rules.json", "data/watcher/watch-state.sqlite",
                "data/watchlist/watchlist.json"):
        assert rel in files
    assert not [f for f in files if "media-store" in f]
    assert [p.name for p in bk.data_parts(world["data"], ["object-store"])] == ["data/object-store"]


def test_cli_stop_starts_again_only_what_ran(tmp_path, monkeypatch):
    """G: only the services that ran before are started again: the rest are held (paused) during the up, and
    the hold is lifted after; a pause of the person's own is left as it was."""
    from arann.launch import paused_marker
    data, calls = _cli_world(tmp_path, monkeypatch)
    _write(paused_marker(data, "media"), "the person's own pause\n")
    seen = {}

    def up(a):
        calls.append("up")
        seen["held"] = sorted(p.name for p in (data / "paused").iterdir()
                              if p.read_text().startswith(bk.HELD_WHY))
        calls.st["running"] = True
        return 0
    monkeypatch.setattr(cli, "cmd_up", up)
    assert cli.main(["backup", "zeta", "now", "--stop"]) == 0
    assert calls == ["down", "up"]
    # every local service but the two that ran (chain, datastore) and the one the person paused (media)
    local = {sv.name for sv in cli.open_manifest("zeta").local_services()}
    assert seen["held"] == sorted(local - {"chain", "datastore", "media"})
    assert {"door", "index", "processor", "watcher"} <= set(seen["held"])
    assert sorted(p.name for p in (data / "paused").iterdir()) == ["media"]
    assert not bk.copy_lock(data).exists()


# ---- the third review of #1250 ----

def test_a_loaded_unit_that_is_not_running_counts_as_live(tmp_path, monkeypatch):
    """B2a: a unit loaded but crash-looping or in a restart throttle is not 'at rest': launchd keeps it
    (KeepAlive), systemd restarts it (`activating (auto-restart)`). Both count."""
    import subprocess
    from arann import backends, controller
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "ah"))
    assert cli.main(["init", "zeta"]) == 0
    m = cli.open_manifest("zeta")

    def launchctl(cmd, **k):
        if cmd[:2] == ["launchctl", "print"] and cmd[-1].endswith(".svc.chain"):
            return subprocess.CompletedProcess(cmd, 0, "state = not running\nlast exit code = 1\n", "")
        return subprocess.CompletedProcess(cmd, 113, "", "Could not find service")
    ld = backends.LaunchdBackend(agents_dir=tmp_path / "agents", run=launchctl)
    assert not ld.is_running("com.mnem.arann.zeta.svc.chain") and ld.is_loaded("com.mnem.arann.zeta.svc.chain")
    assert controller.loaded(m, ld) == ["chain"]

    def systemctl(cmd, **k):
        if "show" in cmd and cmd[-1].endswith(".svc.chain.service"):
            return subprocess.CompletedProcess(cmd, 0, "activating\n", "")
        if "show" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "inactive\n", "")
        return subprocess.CompletedProcess(cmd, 3, "", "")
    sd = backends.SystemdBackend(units_dir=tmp_path / "units", run=systemctl)
    assert controller.loaded(m, sd) == ["chain"]
    (tmp_path / "units").mkdir()
    (tmp_path / "units" / "com.mnem.arann.zeta.svc.index.service").write_text("[Unit]\n")   # left by up
    assert controller.loaded(m, sd) == ["chain", "index"]


def test_cli_a_loaded_chain_is_not_copied(tmp_path, monkeypatch, capsys):
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    calls.st["loaded"] = True
    assert cli.main(["backup", "zeta", "now", "--data"]) == 1
    assert calls == [] and "chain" in "".join(capsys.readouterr())
    assert json.loads((data / "backup" / "last.json").read_text())["data"] is None


def test_cli_something_that_starts_during_the_copy_drops_the_data_part(tmp_path, monkeypatch, capsys):
    """B2: the units are read again after the copy; anything live then means the copy may be torn."""
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    copying = bk._copy_hashed

    def copy(src, dst):
        if "/datastore/" in str(src):
            calls.st["loaded"] = True                    # the chain's unit came back mid-copy
        return copying(src, dst)
    monkeypatch.setattr(bk, "_copy_hashed", copy)
    assert cli.main(["backup", "zeta", "now", "--data"]) == 1
    assert "during the copy" in "".join(capsys.readouterr())
    last = json.loads((data / "backup" / "last.json").read_text())
    assert last["data"] is None and isinstance(last["fingerprint"], str)


def test_cli_an_up_in_progress_keeps_the_data_part_out(tmp_path, monkeypatch, capsys):
    """B2b: an `arann up` holds the gate (shared) for its whole run; the backup needs it exclusively."""
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    gate = bk.enter_gate(data)
    try:
        assert cli.main(["backup", "zeta", "now", "--data"]) == 1
    finally:
        gate.release()
    assert "an up, down, delete or move is running" in "".join(capsys.readouterr()) and calls == []
    assert _state_file(data) == BEFORE and json.loads((data / "backup" / "last.json").read_text())["data"] is None


def test_up_holds_the_gate_for_its_whole_run(tmp_path, monkeypatch):
    """B2b: while `up` runs (past its check), a backup cannot take the gate; after it, it can."""
    data, _calls = _cli_world(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "cmd_up", REAL_CMD_UP)
    seen = {}

    def body(a, m):
        try:
            bk.close_gate(m.data).release()
            seen["backup could start"] = True
        except bk.BackupError:
            seen["backup could start"] = False
        return 0
    monkeypatch.setattr(cli, "_cmd_up", body)
    assert cli.main(["up", "zeta"]) == 0
    assert seen == {"backup could start": False}
    bk.close_gate(data).release()


def test_up_is_refused_while_a_backup_holds_the_gate(tmp_path, monkeypatch, capsys):
    data, _calls = _cli_world(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "cmd_up", REAL_CMD_UP)
    monkeypatch.setattr(cli, "_cmd_up", lambda a, m: pytest.fail("up ran under a backup"))
    gate = bk.close_gate(data)
    try:
        assert cli.main(["up", "zeta"]) == 1
    finally:
        gate.release()
    assert "backup" in capsys.readouterr().err


def test_cli_stop_with_the_chain_down_and_others_up(tmp_path, monkeypatch, capsys):
    """S2: only the datastore ran. The chain is held during the restart, so `up` says 'the chain is not
    reachable' (exit 1): that is not a failed restart; the state from before is written back as it was."""
    from arann.launch import paused_marker
    data, calls = _cli_world(tmp_path, monkeypatch, names=("datastore",), up_rc=1, up_starts=True)
    seen = {}
    up = cli.cmd_up

    def watching_up(a):
        seen["chain held"] = paused_marker(data, "chain").exists()
        return up(a)
    monkeypatch.setattr(cli, "cmd_up", watching_up)
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "now", "--stop", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["started_again"] is True and calls == ["down", "up"] and seen == {"chain held": True}
    assert not paused_marker(data, "chain").exists() and _state_file(data) == BEFORE


def test_verify_checks_the_data_backup_too(world):
    """S3: status calls the data part fresh from last.data.snapshot, which need not be `latest`."""
    _with_data(world)
    _target(world)
    data_snap = Path(bk.now(**_kw(world, with_data=True, local_services=ALL))["snapshot"])
    world["tick"]()
    bk.now(**_kw(world))                                    # custody only: `latest` moves on
    assert bk.verify(data=world["data"], deployment="dep")["ok"]
    victim = data_snap / "data" / "intake" / "deposit.json"
    os.chmod(victim, 0o600)
    victim.write_text("tampered")
    v = bk.verify(data=world["data"], deployment="dep")
    assert not v["ok"] and v["data_snapshot"]["snapshot"] == str(data_snap)
    assert "data/intake/deposit.json: hash differs" in v["data_snapshot"]["problems"]


def test_a_recovery_that_raises_does_not_stop_up_or_the_tick(tmp_path, monkeypatch, capsys):
    """N5: a recovery that fails is reported, and `up` / the tick go on."""
    data, _calls = _cli_world(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "cmd_up", REAL_CMD_UP)
    monkeypatch.setattr(cli, "_cmd_up", lambda a, m: 0)
    monkeypatch.setattr(bk, "recover_interrupted", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "EIO")))
    assert cli.main(["up", "zeta"]) == 0
    assert cli.main(["keep", "zeta", "tick"]) == 0
    assert "could not be put back" in capsys.readouterr().err


def test_json_errors_are_json(tmp_path, monkeypatch, capsys):
    """N6: under --json, a refusal (or any error) still prints one JSON object on stdout."""
    data, calls = _cli_world(tmp_path, monkeypatch)
    capsys.readouterr()
    monkeypatch.setattr(bk, "preflight", lambda **k: (_ for _ in ()).throw(bk.BackupError("not encrypted")))
    assert cli.main(["backup", "zeta", "now", "--json"]) == 1
    r = json.loads(capsys.readouterr().out)
    assert r["ok"] is False and "not encrypted" in r["error"]
    monkeypatch.setattr(bk, "preflight", lambda **k: (_ for _ in ()).throw(RuntimeError("launchd said no")))
    assert cli.main(["backup", "zeta", "now", "--json"]) == 1
    assert "launchd said no" in json.loads(capsys.readouterr().out)["error"]


def test_a_reader_checking_the_lock_does_not_refuse_a_backup(tmp_path):
    """N6: copy_in_progress takes the lock shared for a moment; a backup taking it then waits, and does not
    report the dead pid in the file as 'another backup'."""
    import fcntl
    import threading
    data = tmp_path / "d"
    _write(bk.copy_lock(data), json.dumps({"pid": 999999999}))
    fd = os.open(bk.copy_lock(data), os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_SH)
    threading.Timer(0.2, os.close, [fd]).start()
    lock = bk.hold_copy_lock(data)
    assert bk.copy_in_progress(data) == os.getpid()
    lock.release()


# ---- the fourth review of #1250 ----

def test_a_data_folder_that_is_a_broken_link_is_a_data_error(world):
    """1 (blocker): object-store replaced by a link to a detached disk is not skipped silently."""
    import shutil
    _with_data(world)
    _target(world)
    shutil.rmtree(world["data"] / "object-store")
    os.symlink(world["tmp"] / "detached" / "object-store", world["data"] / "object-store")
    r = bk.now(**_kw(world, with_data=True, local_services=ALL))
    assert r["with_data"] is False and "points nowhere" in r["data_error"]
    assert json.loads((world["data"] / "backup" / "last.json").read_text())["data"] is None


def test_status_names_a_data_folder_that_is_a_broken_link(world):
    import shutil
    _with_data(world)
    _target(world)
    bk.now(**_kw(world, with_data=True, local_services=ALL))
    shutil.rmtree(world["data"] / "object-store")
    os.symlink(world["tmp"] / "detached" / "object-store", world["data"] / "object-store")
    s = _status(world, ALL)
    assert s["state"] == "stale" and any("object-store" in r and "points nowhere" in r for r in s["reasons"])


def test_a_data_folder_the_last_data_backup_held_is_refused_when_gone(world):
    """1: a folder the last data backup held and that is gone now is refused (unless --allow-missing), and
    status says stale."""
    import shutil
    _with_data(world)
    _target(world)
    bk.now(**_kw(world, with_data=True, local_services=ALL))
    shutil.rmtree(world["data"] / "intake")
    s = _status(world, ALL)
    assert s["state"] == "stale" and any(
        "intake" in r and "was in the last data backup" in r for r in s["reasons"])
    world["tick"]()
    r = bk.now(**_kw(world, with_data=True, local_services=ALL))
    assert r["with_data"] is False and "was in the last data backup" in r["data_error"]
    assert "--allow-missing" in r["data_error"]
    world["tick"]()
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, allow_missing=True))   # the person's word
    assert r["with_data"] is True and r["data_error"] is None
    assert _status(world, ALL)["state"] == "fresh"


def test_a_data_folder_linked_onto_the_targets_disk_is_a_data_error(world):
    """7: the data folders are disk-checked too."""
    import shutil
    _with_data(world)
    _target(world)
    moved = world["tmp"] / "target-disk-os"
    shutil.move(str(world["data"] / "object-store"), moved)
    os.symlink(moved, world["data"] / "object-store")
    r = bk.now(**_kw(world, with_data=True, local_services=ALL))
    assert r["with_data"] is False and "same physical disk as the target" in r["data_error"]


def test_data_backups_have_their_own_smaller_keep(world):
    """5: up to `keep_data` snapshots holding data are kept (the space check covers one copy, not 14)."""
    _with_data(world)
    _target(world)
    made = []
    for _ in range(4):
        world["tick"](60)
        made.append(Path(bk.now(**_kw(world, with_data=True, local_services=ALL, keep_data=2))["snapshot"]).name)
    left = [p.name for p in bk.snapshots(world["target"] / "dep")]
    assert left == made[-2:]
    world["tick"](60)
    bk.now(**_kw(world))                                   # custody-only runs still keep 14
    assert len(bk.snapshots(world["target"] / "dep")) == 3


def test_cli_an_error_after_the_stop_with_a_failed_restart_says_it_is_down(tmp_path, monkeypatch, capsys):
    """2: under --stop --json, an error after the stop and a failed restart: the JSON says started_again
    false and why, so the console can see the archive is down."""
    data, calls = _cli_world(tmp_path, monkeypatch, up_rc=1)
    monkeypatch.setattr(bk, "now", lambda **k: (_ for _ in ()).throw(bk.BackupError("the disk is full")))
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "now", "--stop", "--json"]) == 1
    r = json.loads(capsys.readouterr().out)
    assert r["ok"] is False and "the disk is full" in r["error"]
    assert r["started_again"] is False and r["restart_error"] and r["stopped"] == ["chain", "datastore"]


def test_cli_a_successful_json_now_says_ok(tmp_path, monkeypatch, capsys):
    """8."""
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "now", "--data", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


@pytest.mark.parametrize("argv", [["down", "zeta"], ["delete", "zeta", "--confirm", "zeta", "--no-backup"]])
def test_down_and_delete_are_refused_during_a_data_copy(tmp_path, monkeypatch, capsys, argv):
    """4: a `down` during a --stop copy would be undone by the restart; a `delete` would be followed by a
    restart on an empty folder (a fresh genesis). Both wait for the copy."""
    data, calls = _cli_world(tmp_path, monkeypatch)
    lock = bk.hold_copy_lock(data, state_before=BEFORE)
    try:
        assert cli.main(argv) == 1
    finally:
        lock.release()
    assert "copying the data part" in capsys.readouterr().err
    assert calls == [] and data.is_dir() and (data / "chain" / "db" / "x.sst").is_file()


def test_the_state_from_before_is_read_under_the_gate(tmp_path, monkeypatch):
    """6: a state change that lands just before the gate closes is the one written back."""
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    closing = bk.close_gate
    late = {"backend": "session", "up": False}

    def close(d, **k):
        g = closing(d, **k)
        (data / "arann-state.json").write_text(json.dumps(late))     # e.g. an `arann down` just finished
        return g
    monkeypatch.setattr(bk, "close_gate", close)
    assert cli.main(["backup", "zeta", "now", "--data"]) == 0
    assert _state_file(data) == late


def test_the_real_up_runs_under_the_gate_the_backup_holds(tmp_path, monkeypatch, capsys):
    """The restart after --stop goes through the REAL cmd_up (only its body stubbed): it is not refused by the
    gate the backup itself holds, and the gate is still closed to anyone else while it runs."""
    data, calls = _cli_world(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "cmd_up", REAL_CMD_UP)
    seen = {}

    def body(a, m):
        calls.append("up-body")
        try:
            bk.enter_gate(m.data).release()
            seen["others could start"] = True
        except bk.BackupError:
            seen["others could start"] = False
        calls.st["running"] = True
        return 0
    monkeypatch.setattr(cli, "_cmd_up", body)
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "now", "--stop", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert calls == ["down", "up-body"] and seen == {"others could start": False}
    assert r["started_again"] is True and r["with_data"] is True and _state_file(data) == BEFORE
    bk.enter_gate(data).release()                     # open again afterwards


# ---- fifth review (#1250) ----

@pytest.mark.parametrize("argv", [["down", "zeta"], ["delete", "zeta", "--confirm", "zeta"]])
def test_down_or_delete_after_a_killed_copy_settles_its_record_first(tmp_path, monkeypatch, argv):
    """1: after a SIGKILLed --stop copy, `down` (and a `delete`, even one refused) settles the dead copy's
    record first, so the next keep-healthy tick does not put back its up:true and start what was put down."""
    data, _calls = _cli_world(tmp_path, monkeypatch, running=False)
    monkeypatch.setattr(cli, "cmd_up", REAL_CMD_UP)
    paused_marker = _killed_copy(data)
    cli.main(argv)
    assert not bk.copy_lock(data).exists()
    assert not paused_marker(data, "index").exists() and paused_marker(data, "media").exists()
    if argv[0] == "down":
        assert _state_file(data)["up"] is False
        started = []
        monkeypatch.setattr(cli, "_cmd_up", lambda a, m: started.append("up") or 0)
        cli.main(["keep", "zeta", "tick"])
        assert started == [] and _state_file(data)["up"] is False


def test_a_dead_copy_does_not_overwrite_a_state_someone_set_since(tmp_path, monkeypatch):
    """1: the dead copy's state_before goes back only while the state is still its own up:false."""
    data, _calls = _cli_world(tmp_path, monkeypatch, running=False)
    _killed_copy(data)
    since = {"backend": "resident", "up": True}
    (data / "arann-state.json").write_text(json.dumps(since))
    cli._recover_interrupted_copy(cli.open_manifest("zeta"))
    assert _state_file(data) == since and not bk.copy_lock(data).exists()


def test_stop_json_prints_only_json_on_stdout_with_the_real_down(tmp_path, monkeypatch, capsys):
    """2: the REAL controller.down (with a stand-in backend) says what it stops on stderr under --json."""
    data, calls = _cli_world(tmp_path, monkeypatch)
    st = calls.st

    class Backend:
        name = "session"

        def is_running(self, label):
            return st["running"]

        def stop(self, label):
            st["running"] = False
    monkeypatch.setattr(cli.controller, "down", lambda m, b, **k: REAL_DOWN(m, Backend(), **k))
    capsys.readouterr()
    assert cli.main(["backup", "zeta", "now", "--stop", "--json"]) == 0
    out = capsys.readouterr()
    r = json.loads(out.out)
    assert r["stopped"] and r["started_again"] is True and "stopping" in out.err


def test_the_data_backup_records_its_genesis_and_height(world):
    """3: the genesis and the finalized height, in the MANIFEST and in last.json's data record."""
    _with_data(world)
    _write(world["data"] / "chain" / "genesis-hash", "0xabc")
    _target(world)
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 120))
    man = json.loads((Path(r["snapshot"]) / bk.MANIFEST).read_text())
    assert man["data"] == {"genesis": "0xabc", "finalized": 120}
    rec = json.loads((world["data"] / "backup" / "last.json").read_text())["data"]
    assert rec["genesis"] == "0xabc" and rec["finalized"] == 120


def test_a_lower_height_for_the_same_genesis_is_refused(world):
    """3: a chain database behind the last data backup of the same genesis (restored, rolled back) is not
    copied over it unless --allow-older-chain (its own word: --allow-missing is about gone parts); custody
    still is."""
    _with_data(world)
    _write(world["data"] / "chain" / "genesis-hash", "0xabc")
    _target(world)
    bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 120))
    world["tick"]()
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 50))
    assert r["with_data"] is False and "50" in r["data_error"] and "120" in r["data_error"]
    assert "--allow-older-chain" in r["data_error"]
    world["tick"]()
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 50, allow_missing=True))
    assert r["with_data"] is False and "--allow-older-chain" in r["data_error"]
    world["tick"]()
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 50, allow_older_chain=True))
    assert r["with_data"] is True and r["data_error"] is None


def test_the_newest_data_backup_of_each_genesis_is_kept(world):
    """3: --keep-data never removes the only copy of an earlier chain database (chain/ wiped or set up again)."""
    _with_data(world)
    _write(world["data"] / "chain" / "genesis-hash", "0xold")
    _target(world)
    first = Path(bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 900))["snapshot"])
    (world["data"] / "chain" / "genesis-hash").unlink()                 # chain/ set up again, not yet up
    _write(world["data"] / "chain" / "chains" / "dep" / "db" / "full" / "000001.sst", "a new chain")
    for _ in range(3):
        world["tick"](60)
        r = bk.now(**_kw(world, with_data=True, local_services=ALL, keep=1, keep_data=1, allow_missing=True))
        assert r["with_data"] is True
    assert first.is_dir() and first.name not in r["removed"]


def test_only_our_own_stage_folders_count_as_half_made(world):
    """Nit (and N6): only `.<stamp>.<this archive's tag>.<random>.partial` is a stage of ours; another dot folder,
    or another archive's stage, is left alone."""
    _target(world)
    bk.now(**_kw(world))
    dep = world["target"] / "dep"
    ours = f".20261201T000000Z.{bk.stage_tag(bk.archive_identity(world['data']))}.ab12.partial"
    other = ".20261201T000000Z.0123456789ab.ab12.partial"
    for n in (".mine.partial", ours, other, ".20261201T000000Z.ab12.partial"):
        (dep / n).mkdir()
    r = bk.now(**_kw(world))
    assert r["removed_partial"] == [ours]
    assert not (dep / ours).exists()
    assert all((dep / n).is_dir() for n in (".mine.partial", other, ".20261201T000000Z.ab12.partial"))


def test_status_does_not_call_a_live_runs_stage_half_made(world):
    """Nit: while a `now` holds now.lock, its stage folder is not an interrupted run's."""
    _target(world)
    bk.now(**_kw(world))
    tag = bk.stage_tag(bk.archive_identity(world["data"]))
    (world["target"] / "dep" / f".20261201T000000Z.{tag}.ab12.partial").mkdir()
    lock = bk.hold_run_lock(world["data"], "dep")
    try:
        assert not any("half-made" in r for r in _status(world)["reasons"])
    finally:
        lock.release()
    assert any("half-made" in r for r in _status(world)["reasons"])


def test_sigterm_during_a_stop_copy_still_starts_again(tmp_path, monkeypatch):
    """Nit: a SIGTERM during --stop ends the run through `finally`: what was stopped starts again, the state is
    put back, the lock and the handler are released."""
    import signal
    data, calls = _cli_world(tmp_path, monkeypatch)
    got = []
    mine = lambda s, f: got.append(s)        # noqa: E731 — stands in for the default (which would end pytest)
    old = signal.signal(signal.SIGTERM, mine)
    real_now = bk.now

    def killed(**k):
        os.kill(os.getpid(), signal.SIGTERM)
        return real_now(**k)
    monkeypatch.setattr(bk, "now", killed)
    try:
        with pytest.raises(SystemExit):
            cli.main(["backup", "zeta", "now", "--stop"])
        assert signal.getsignal(signal.SIGTERM) is mine and got == []
    finally:
        signal.signal(signal.SIGTERM, old)
    assert calls == ["down", "up"] and _state_file(data) == BEFORE and not bk.copy_lock(data).exists()


def test_a_keyboard_interrupt_in_the_restart_still_puts_the_state_back(tmp_path, monkeypatch):
    """Nit: ^C during the restart: the state from before is written back, the backup's holds are lifted."""
    from arann.launch import PAUSED
    data, calls = _cli_world(tmp_path, monkeypatch, up_raises=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        cli.main(["backup", "zeta", "now", "--stop"])
    assert _state_file(data) == BEFORE and not bk.copy_lock(data).exists()
    folder = data / PAUSED
    assert not folder.is_dir() or not any(p.read_text().startswith(bk.HELD_WHY) for p in folder.iterdir())


def test_the_state_file_is_synced_before_it_replaces_the_old_one(tmp_path, monkeypatch):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "ah"))
    assert cli.main(["init", "zeta"]) == 0
    m = cli.open_manifest("zeta")
    seen = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(cli.os, "fsync", lambda fd: (seen.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(cli.os, "replace", lambda a, b: (seen.append("replace"), real_replace(a, b))[1])
    cli._write_state(m, {"backend": "session", "up": True})
    assert "fsync" in seen and seen.index("fsync") < seen.index("replace")
    assert _state_file(m.data) == {"backend": "session", "up": True}


def test_a_custody_backup_does_not_recreate_a_deleted_deployment(world):
    """Nit: a `now` whose deployment folder was deleted (before it, or under it) writes nothing there."""
    import shutil
    _target(world)
    keep = world["tmp"] / "data-copy"
    shutil.copytree(world["data"], keep)
    shutil.rmtree(world["data"])
    with pytest.raises(bk.BackupError):
        bk.now(**_kw(world))
    assert not world["data"].exists()
    shutil.copytree(keep, world["data"])
    pointing = bk._point_latest

    def deleted_under_it(dep_dir, name):
        pointing(dep_dir, name)
        shutil.rmtree(world["data"])
    import arann.backup as mod
    mod_point = mod._point_latest
    try:
        mod._point_latest = deleted_under_it
        with pytest.raises(bk.BackupError):
            bk.now(**_kw(world))
    finally:
        mod._point_latest = mod_point
    assert not world["data"].exists()


def test_delete_waits_for_a_running_custody_backup(tmp_path, monkeypatch, capsys):
    """Nit: `delete` holds now.lock, so a custody `now` cannot run under it (nor it under one)."""
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    lock = bk.hold_run_lock(data, "zeta")
    try:
        assert cli.main(["delete", "zeta", "--confirm", "zeta", "--no-backup"]) == 1
    finally:
        lock.release()
    assert "backup" in capsys.readouterr().err and (data / "chain" / "db" / "x.sst").is_file()


# ---- sixth review (#1250) ----

def _status_probe(data, hold_s=0.15):
    """What `status` does for a moment: now.lock taken shared (run_in_progress), let go after `hold_s`."""
    import fcntl
    import threading
    fd = os.open(bk.backup_dir(data) / "now.lock", os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_SH)
    threading.Timer(hold_s, lambda: os.close(fd)).start()


def test_a_status_probe_does_not_make_a_backup_fail(world):
    """S1: `now` waits out the instant a `status` holds now.lock shared, instead of refusing."""
    _target(world)
    bk.now(**_kw(world))
    _status_probe(world["data"])
    lock = bk.hold_run_lock(world["data"], "dep")
    lock.release()
    _status_probe(world["data"])
    world["tick"]()
    assert bk.now(**_kw(world))["files"] > 0


def test_a_status_probe_does_not_make_a_delete_fail(tmp_path, monkeypatch):
    """S1: the same for `delete`, which holds now.lock too."""
    data, _calls = _cli_world(tmp_path, monkeypatch, running=False)
    bk.hold_run_lock(data, "zeta").release()                 # now.lock exists, as after any backup
    _status_probe(data)
    assert cli.main(["delete", "zeta", "--confirm", "zeta", "--no-backup"]) == 0
    assert not data.exists()


def test_stop_stops_nothing_while_a_custody_backup_runs(tmp_path, monkeypatch, capsys):
    """S2: --stop takes now.lock BEFORE the gate, the copy lock and the stop: with another `now` running it
    stops nothing, and refuses."""
    data, calls = _cli_world(tmp_path, monkeypatch)
    lock = bk.hold_run_lock(data, "zeta")
    try:
        assert cli.main(["backup", "zeta", "now", "--stop"]) == 1
    finally:
        lock.release()
    assert calls == [] and "another backup" in capsys.readouterr().err
    assert _state_file(data) == BEFORE and not bk.copy_lock(data).exists()


def test_keep_data_keeps_that_many_data_copies_with_custody_runs_between(world):
    """S3: --keep-data N keeps the last N data backups, however many custody-only runs come between."""
    _with_data(world)
    _target(world)
    datas = []
    for i in range(3):
        world["tick"](60)
        r = bk.now(**_kw(world, with_data=True, local_services=ALL, keep=2, keep_data=2,
                         finalized=lambda i=i: 100 + i))
        datas.append(Path(r["snapshot"]).name)
        for _ in range(2):
            world["tick"](60)
            bk.now(**_kw(world, keep=2, keep_data=2))
    names = {s.name for s in bk.snapshots(world["target"] / "dep")}
    assert datas[1] in names and datas[2] in names and datas[0] not in names


def test_a_copy_without_a_height_does_not_push_out_a_higher_one(world):
    """S3: an at-rest copy (finalized unknown) after a higher one: the higher one stays."""
    _with_data(world)
    _write(world["data"] / "chain" / "genesis-hash", "0xabc")
    _target(world)
    high = Path(bk.now(**_kw(world, with_data=True, local_services=ALL, keep=1, keep_data=1,
                             finalized=lambda: 900))["snapshot"])
    world["tick"](60)
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, keep=1, keep_data=1, finalized=lambda: None))
    assert r["with_data"] is True and high.is_dir()


def test_taking_the_copy_lock_keeps_a_dead_records_state_before(tmp_path):
    """N1: a dead copy's record met by the lock keeps its state_before (the up:false now is that copy's)."""
    data = tmp_path / "d"
    data.mkdir()
    _write(bk.copy_lock(data), json.dumps({"pid": 999999999, "state_before": BEFORE}))
    lock = bk.hold_copy_lock(data, state_before={"backend": "session", "up": False})
    try:
        assert lock.record["state_before"] == BEFORE and lock.inherited["pid"] == 999999999
        assert json.loads(bk.copy_lock(data).read_text())["state_before"] == BEFORE
    finally:
        lock.release()


def test_a_dead_record_met_by_the_copy_lock_still_puts_its_state_back(tmp_path, monkeypatch):
    """N1: a killed copy the recovery did not see (it died in between) is settled by the next backup: its
    state from before is written back at the end, and its holds are lifted."""
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    paused_marker = _killed_copy(data)
    monkeypatch.setattr(cli, "_recover_interrupted_copy", lambda m: None)
    assert cli.main(["backup", "zeta", "now", "--data"]) == 0
    assert _state_file(data) == BEFORE and not bk.copy_lock(data).exists()
    assert not paused_marker(data, "index").exists() and paused_marker(data, "media").exists()


def test_the_lock_record_is_written_before_it_is_cut(tmp_path, monkeypatch):
    """N2: pwrite first, then ftruncate to its length: a SIGKILL between them never leaves an empty record."""
    data = tmp_path / "d"
    data.mkdir()
    lock = bk.hold_copy_lock(data, state_before=BEFORE)
    seen = []
    real_pwrite, real_trunc = os.pwrite, os.ftruncate
    monkeypatch.setattr(bk.os, "pwrite", lambda fd, b, o: (seen.append(("pwrite", o)), real_pwrite(fd, b, o))[1])
    monkeypatch.setattr(bk.os, "ftruncate", lambda fd, n: (seen.append(("ftruncate", n)), real_trunc(fd, n))[1])
    try:
        lock.update(held=[])
    finally:
        monkeypatch.undo()
        rec = json.loads(bk.copy_lock(data).read_text())
        lock.release()
    assert seen[0] == ("pwrite", 0) and all(n > 0 for op, n in seen if op == "ftruncate")
    assert rec["held"] == [] and rec["state_before"] == BEFORE


def test_a_sigterm_during_the_restart_waits_for_its_end(tmp_path, monkeypatch, capsys):
    """N3: a SIGTERM after the copy (during the restart) does not cut the restart short; it ends the run after,
    with one line saying what happened (F3, ninth review)."""
    import signal
    data, calls = _cli_world(tmp_path, monkeypatch)
    fake_up = cli.cmd_up

    def up(a):
        os.kill(os.getpid(), signal.SIGTERM)
        return fake_up(a)
    monkeypatch.setattr(cli, "cmd_up", up)
    mine = lambda s, f: None                 # noqa: E731
    old = signal.signal(signal.SIGTERM, mine)
    try:
        with pytest.raises(SystemExit):
            cli.main(["backup", "zeta", "now", "--stop"])
        assert signal.getsignal(signal.SIGTERM) is mine
    finally:
        signal.signal(signal.SIGTERM, old)
    assert calls == ["down", "up"] and _state_file(data) == BEFORE and not bk.copy_lock(data).exists()
    err = capsys.readouterr().err
    assert f"ended by signal {int(signal.SIGTERM)} after the copy" in err and "started again" in err


def test_the_state_file_write_syncs_its_folder_and_leaves_no_tmp(tmp_path, monkeypatch):
    """N4: the folder is fsynced after the rename; a failed write leaves no tmp file behind."""
    monkeypatch.setenv("ARANN_HOME", str(tmp_path / "ah"))
    assert cli.main(["init", "zeta"]) == 0
    m = cli.open_manifest("zeta")
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(cli.os, "fsync", lambda fd: (synced.append(os.path.isdir(f"/dev/fd/{fd}")
                                                                    or stat.S_ISDIR(os.fstat(fd).st_mode)),
                                                      real_fsync(fd))[1])
    cli._write_state(m, {"backend": "session", "up": True})
    assert True in synced                                   # a directory was fsynced
    monkeypatch.setattr(cli.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError(28, "No space left")))
    with pytest.raises(OSError):
        cli._write_state(m, {"backend": "session", "up": False})
    assert not [p for p in m.data.iterdir() if p.name.endswith(".tmp")]
    assert _state_file(m.data) == {"backend": "session", "up": True}


@pytest.mark.parametrize("key", ["/etc/hosts", "//etc/hosts"])
def test_verify_refuses_a_manifest_key_outside_the_backup(tmp_path, key):
    """N5: an absolute key (or one whose first segment is empty) would hash a file outside the backup."""
    snap = tmp_path / "snap"
    snap.mkdir()
    sha, n = bk._sha256_file(Path("/etc/hosts"))
    (snap / bk.MANIFEST).write_text(json.dumps({"files": {key: {"sha256": sha, "size": n}}}))
    assert any(p.startswith(key) for p in bk.verify_dir(snap)["problems"])


# ---- seventh review (#1250) ----

def test_after_an_intended_rollback_a_daily_data_backup_still_runs(world):
    """B1: the height is compared with the NEWEST data backup of the genesis, not the highest: after a rollback
    taken with --allow-older-chain (120 → 50), a plain run at 55 is copied; the 120 copy is still kept."""
    _with_data(world)
    _write(world["data"] / "chain" / "genesis-hash", "0xabc")
    _target(world)
    high = Path(bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 120))["snapshot"])
    world["tick"]()
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 50, allow_older_chain=True))
    assert r["with_data"] is True
    for h in (55, 60):
        world["tick"]()
        r = bk.now(**_kw(world, with_data=True, local_services=ALL, keep_data=1, finalized=lambda h=h: h))
        assert r["with_data"] is True and r["data_error"] is None
    assert high.is_dir()
    world["tick"]()
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 58))
    assert r["with_data"] is False and "(60)" in r["data_error"]           # still: below the last one


@pytest.mark.parametrize("signame", ["SIGTERM", "SIGHUP"])
def test_a_hangup_during_a_stop_copy_still_starts_again(tmp_path, monkeypatch, signame):
    """S2: SIGHUP (a terminal closed, a logout) ends the run through `finally` as SIGTERM does; both handlers
    are put back."""
    import signal
    sig = getattr(signal, signame)
    data, calls = _cli_world(tmp_path, monkeypatch)
    mine = lambda s, f: None                 # noqa: E731
    olds = {s: signal.signal(s, mine) for s in (signal.SIGTERM, signal.SIGHUP)}
    real_now = bk.now

    def killed(**k):
        os.kill(os.getpid(), sig)
        return real_now(**k)
    monkeypatch.setattr(bk, "now", killed)
    try:
        with pytest.raises(SystemExit):
            cli.main(["backup", "zeta", "now", "--stop"])
        assert signal.getsignal(signal.SIGTERM) is mine and signal.getsignal(signal.SIGHUP) is mine
    finally:
        for s, h in olds.items():
            signal.signal(s, h)
    assert calls == ["down", "up"] and _state_file(data) == BEFORE and not bk.copy_lock(data).exists()


def test_delete_takes_now_lock_before_the_gate(tmp_path, monkeypatch, capsys):
    """S3: one order everywhere (now.lock, then the gate), as `backup now` takes them; a delete meeting a
    --data run that holds now.lock is refused without having held the gate."""
    data, calls = _cli_world(tmp_path, monkeypatch, running=False)
    order = []
    run, enter = bk.hold_run_lock, bk.enter_gate
    monkeypatch.setattr(bk, "hold_run_lock", lambda *a, **k: order.append("now.lock") or run(*a, **k))
    monkeypatch.setattr(bk, "enter_gate", lambda *a, **k: order.append("gate") or enter(*a, **k))
    held = run(data, "zeta")                        # a --data run, before it closes the gate
    try:
        assert cli.main(["delete", "zeta", "--confirm", "zeta", "--no-backup"]) == 1
    finally:
        held.release()
    assert order == ["now.lock"] and "backup" in capsys.readouterr().err
    assert (data / "chain" / "db" / "x.sst").is_file()
    order.clear()
    assert cli.main(["delete", "zeta", "--confirm", "zeta", "--no-backup"]) == 0
    assert order == ["now.lock", "gate"]


def test_the_gate_refusal_names_what_may_hold_it(tmp_path):
    data = tmp_path / "d"
    data.mkdir()
    g = bk.enter_gate(data)
    try:
        with pytest.raises(bk.BackupError, match="an up, down, delete or move is running"):
            bk.close_gate(data, tries=1)
    finally:
        g.release()


def test_verify_refuses_a_linked_folder_inside_the_backup(tmp_path):
    """N6: a folder inside the backup that is a link would hash files outside it."""
    outside = tmp_path / "outside"
    _write(outside / "f", "x")
    snap = tmp_path / "snap"
    (snap / "data").mkdir(parents=True)
    os.symlink(outside, snap / "data" / "linked")
    sha, n = bk._sha256_file(outside / "f")
    (snap / bk.MANIFEST).write_text(json.dumps({"files": {"data/linked/f": {"sha256": sha, "size": n}}}))
    assert any(p.startswith("data/linked/f") for p in bk.verify_dir(snap)["problems"])


def test_an_inherited_dead_copy_with_stop_and_services_running(tmp_path, monkeypatch):
    """Gap: a dead copy met only by the lock, while services run and --stop is given: they are stopped and
    started again, the state from before the DEAD copy is written back, and its holds are lifted."""
    data, calls = _cli_world(tmp_path, monkeypatch)
    paused_marker = _killed_copy(data)
    monkeypatch.setattr(cli, "_recover_interrupted_copy", lambda m: None)
    assert cli.main(["backup", "zeta", "now", "--stop"]) == 0
    assert calls == ["down", "up"] and _state_file(data) == BEFORE and not bk.copy_lock(data).exists()
    assert not paused_marker(data, "index").exists() and paused_marker(data, "media").exists()


# ---- eighth review (#1250) ----

def test_a_hangup_with_the_terminal_gone_still_starts_everything_again(tmp_path, monkeypatch):
    """S1: SIGHUP from a closed terminal: every write to it fails (EIO) from then on. The run still ends
    through `finally`, its output goes to a log under <data>/backup, and EVERY stopped service starts again."""
    import signal
    import sys
    data, calls = _cli_world(tmp_path, monkeypatch)
    st = calls.st
    started = []

    def up(a):                                   # says a line per service, as the real up does
        calls.append("up")
        for n in ("chain", "datastore"):
            print(f"  {n}: starting")
            print(f"  {n}: starting", file=sys.stderr)
            started.append(n)
        st["running"] = True
        return 0
    monkeypatch.setattr(cli, "cmd_up", up)
    master, slave = os.openpty()
    real_now = bk.now

    def hung_up(**k):
        os.close(master)                         # the terminal window closed
        os.kill(os.getpid(), signal.SIGHUP)
        return real_now(**k)
    monkeypatch.setattr(bk, "now", hung_up)
    mine = lambda s, f: None                     # noqa: E731
    olds = {s: signal.signal(s, mine) for s in (signal.SIGTERM, signal.SIGHUP)}
    saved = os.dup(1), os.dup(2)
    out, err = sys.stdout, sys.stderr
    try:
        os.dup2(slave, 1)
        os.dup2(slave, 2)
        sys.stdout = open(1, "w", buffering=1, closefd=False)
        sys.stderr = open(2, "w", buffering=1, closefd=False)
        with pytest.raises(SystemExit):
            cli.main(["backup", "zeta", "now", "--stop"])
    finally:
        sys.stdout, sys.stderr = out, err
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in (*saved, slave):
            os.close(fd)
        for s, h in olds.items():
            signal.signal(s, h)
    assert calls == ["down", "up"] and started == ["chain", "datastore"] and st["running"] is True
    assert _state_file(data) == BEFORE and not bk.copy_lock(data).exists()
    log = bk.backup_dir(data) / "after-hangup.log"
    assert "datastore: starting" in log.read_text()
    assert "ended by signal" in log.read_text() and "started again" in log.read_text()   # the outcome, too


# ---- ninth review (#1250) ----

def test_the_terminal_gone_with_no_sighup_still_starts_everything_again(tmp_path, monkeypatch):
    """F1: a disowned job never gets SIGHUP (and a foreground one gets it a moment late), but its writes fail
    with EIO at once: the first refused write moves the output to the log, and every stopped service starts
    again; the run ends normally."""
    import sys
    data, calls = _cli_world(tmp_path, monkeypatch)
    st = calls.st
    started = []

    def up(a):
        calls.append("up")
        for n in ("chain", "datastore"):
            print(f"  {n}: starting")
            print(f"  {n}: starting", file=sys.stderr)
            started.append(n)
        st["running"] = True
        return 0
    monkeypatch.setattr(cli, "cmd_up", up)
    master, slave = os.openpty()
    real_now = bk.now

    def hung_up(**k):
        os.close(master)                         # the terminal is gone, and no SIGHUP comes
        return real_now(**k)
    monkeypatch.setattr(bk, "now", hung_up)
    saved = os.dup(1), os.dup(2)
    out, err = sys.stdout, sys.stderr
    try:
        os.dup2(slave, 1)
        os.dup2(slave, 2)
        sys.stdout = open(1, "w", buffering=1, closefd=False)
        sys.stderr = open(2, "w", buffering=1, closefd=False)
        rc = cli.main(["backup", "zeta", "now", "--stop"])
    finally:
        sys.stdout, sys.stderr = out, err
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in (*saved, slave):
            os.close(fd)
    assert rc == 0
    assert calls == ["down", "up"] and started == ["chain", "datastore"] and st["running"] is True
    assert _state_file(data) == BEFORE and not bk.copy_lock(data).exists()
    log = (bk.backup_dir(data) / "after-hangup.log").read_text()
    assert "datastore: starting" in log and "backed up" in log


def test_an_error_after_the_restart_with_the_terminal_gone_lands_in_the_log(tmp_path, monkeypatch):
    """Tenth review nit 2: the copy fails after --stop and the terminal is gone with no SIGHUP and nothing
    written yet: the error cmd_backup prints after the restart goes to the log, not to an EIO traceback."""
    import sys
    data, calls = _cli_world(tmp_path, monkeypatch)
    master, slave = os.openpty()

    def broken(**k):
        os.close(master)
        raise bk.BackupError("the target disk went away")
    monkeypatch.setattr(bk, "now", broken)
    saved = os.dup(1), os.dup(2)
    out, err = sys.stdout, sys.stderr
    try:
        os.dup2(slave, 1)
        os.dup2(slave, 2)
        sys.stdout = open(1, "w", buffering=1, closefd=False)
        sys.stderr = open(2, "w", buffering=1, closefd=False)
        monkeypatch.setattr(cli.controller, "down", lambda m, b, say=None: None)    # says nothing
        rc = cli.main(["backup", "zeta", "now", "--stop"])
    finally:
        sys.stdout, sys.stderr = out, err
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in (*saved, slave):
            os.close(fd)
    assert rc == 1 and calls[-1] == "up" and _state_file(data) == BEFORE
    assert "the target disk went away" in (bk.backup_dir(data) / "after-hangup.log").read_text()


def test_a_flush_that_raises_in_the_hangup_handler_does_not_escape(tmp_path, monkeypatch):
    """F2: a SIGHUP that interrupts a blocked write makes flush() raise RuntimeError (reentrant call): moving
    off the terminal swallows it and still moves fds 1 and 2."""
    import sys

    class Reentrant:
        def flush(self):
            raise RuntimeError("reentrant call")
    data, _ = _cli_world(tmp_path, monkeypatch)
    moved = []
    monkeypatch.setattr(os, "dup2", lambda a, b: moved.append(b))
    monkeypatch.setattr(sys, "stdout", Reentrant())
    monkeypatch.setattr(sys, "stderr", Reentrant())
    cli._off_the_terminal(type("M", (), {"data": data})())
    assert moved == [1, 2]


def test_the_newest_data_backup_with_a_height_is_kept(world):
    """N1: the height check compares with the newest data backup that has a height, so retention keeps it:
    after 120, an intended 50, and at-rest runs with no height (--keep-data 1), a run at 55 still passes."""
    _with_data(world)
    _write(world["data"] / "chain" / "genesis-hash", "0xabc")
    _target(world)
    bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 120))
    world["tick"]()
    bk.now(**_kw(world, with_data=True, local_services=ALL, finalized=lambda: 50, allow_older_chain=True))
    for _ in range(2):
        world["tick"]()
        assert bk.now(**_kw(world, with_data=True, local_services=ALL, keep=1, keep_data=1))["with_data"]
    world["tick"]()
    r = bk.now(**_kw(world, with_data=True, local_services=ALL, keep=1, keep_data=1, finalized=lambda: 55))
    assert r["with_data"] is True and r["data_error"] is None


def test_verify_refuses_a_linked_file_inside_the_backup(tmp_path):
    """Gap: a file in the backup that is a link (to a file with the right hash) is not a copy."""
    outside = tmp_path / "outside"
    _write(outside, "x")
    snap = tmp_path / "snap"
    (snap / "data").mkdir(parents=True)
    os.symlink(outside, snap / "data" / "f")
    sha, n = bk._sha256_file(outside)
    (snap / bk.MANIFEST).write_text(json.dumps({"files": {"data/f": {"sha256": sha, "size": n}}}))
    assert any(p.startswith("data/f") for p in bk.verify_dir(snap)["problems"])


def test_a_machine_identitys_keys_are_not_backed_up(world):
    """A machine key has no backup by design: not copied, not fingerprinted. A root whose profile merely says
    "machine" is still backed up (only the top-level kind decides). Decoy contents only."""
    base = Path(world["env"]["MNEM_OPERATOR_VAULT"]) / "deployments" / "dep" / "identities"
    for name, rec in (("machine-x--eeee5555", {"label": "m", "kind": "machine"}),
                      ("tricky--ffff6666", {"label": "t", "profile": {"note": '"kind": "machine"'}})):
        (base / name / "keys").mkdir(parents=True)
        (base / name / "identity.json").write_text(json.dumps(rec))
        (base / name / "keys" / "join-keys.json").write_text("DECOY")
    _target(world)
    snap = Path(bk.now(**_kw(world))["snapshot"])
    files = set(json.loads((snap / "MANIFEST.json").read_text())["files"])
    pre = "operator-vault/deployments/dep/identities/"
    assert pre + "tricky--ffff6666/keys/join-keys.json" in files
    assert not [f for f in files if "machine-x--eeee5555/keys" in f]
    assert not list(snap.rglob("machine-x--eeee5555/keys/*"))
