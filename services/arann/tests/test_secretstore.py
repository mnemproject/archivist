"""F6: the deployment's secret store (docs/chain-console-plan.md). Names, places and ages are listed; a
value is written atomically and owner-only, read strictly, and never printed."""
from __future__ import annotations

import builtins
import io
import json
import os
import stat

import pytest

from arann import launch
from arann.secretstore import BUILT_IN, FileStore, SecretError

VALUE = "cf-token-DECOY-91c2"


def test_put_get_list_remove(tmp_path):
    s = FileStore(tmp_path, clock=lambda: 2_000_000_000.0)
    s.put("cloudflare-token", VALUE)
    p = tmp_path / "secrets" / "cloudflare-token"
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600 and stat.S_IMODE(os.stat(p.parent).st_mode) == 0o700
    assert s.get("cloudflare-token") == VALUE
    names = [e.name for e in s.list()]
    assert names == ["capability-key", "custodian-mnemonic", "local-signer", "intake-token", "toolbox-token",
                     "cloudflare-token"]
    assert VALUE not in json.dumps([e.as_dict(2_000_000_000.0) for e in s.list()])
    assert s.remove("cloudflare-token") and not s.remove("cloudflare-token")
    with pytest.raises(SecretError, match="no secret named"):
        s.get("cloudflare-token")


def test_listing_never_opens_a_secret(tmp_path, monkeypatch):
    s = FileStore(tmp_path)
    s.put("a-token", VALUE)
    (tmp_path / "secrets" / "capability-key").write_text("0" * 64)
    opened = []
    real = builtins.open
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: (opened.append(str(p)), real(p, *a, **k))[1])
    monkeypatch.setattr(os, "open", lambda *a, **k: (_ for _ in ()).throw(AssertionError("os.open during list")))
    rows = s.list()
    assert opened == [] and {r.name for r in rows} >= {"a-token", "capability-key"}


@pytest.mark.parametrize("name", ["capability-key", "custodian-mnemonic"])
def test_built_ins_are_listed_but_never_set_or_removed_here(tmp_path, name):
    s = FileStore(tmp_path)
    with pytest.raises(SecretError, match="built in"):
        s.put(name, "x")
    with pytest.raises(SecretError, match="built in"):
        s.remove(name)
    assert name in BUILT_IN


@pytest.mark.parametrize("name", ["", "Upper", "../x", "a/b", ".hidden", "x" * 64, "-lead"])
def test_names_are_checked_before_any_path_is_built(tmp_path, name):
    with pytest.raises(SecretError, match="name"):
        FileStore(tmp_path).put(name, "v")


def test_values_are_bounded(tmp_path):
    with pytest.raises(SecretError, match="1 to"):
        FileStore(tmp_path).put("t", "")
    with pytest.raises(SecretError, match="1 to"):
        FileStore(tmp_path).put("t", "x" * (64 * 1024 + 1))


def test_a_loose_or_odd_file_is_refused_on_read(tmp_path):
    s = FileStore(tmp_path)
    s.put("t", VALUE)
    p = tmp_path / "secrets" / "t"
    os.chmod(p, 0o644)
    with pytest.raises(SecretError, match="readable by others") as e:
        s.get("t")
    assert VALUE not in str(e.value)
    p.unlink()
    os.symlink(tmp_path / "elsewhere", p)
    with pytest.raises(SecretError, match="not a regular file"):
        s.get("t")
    assert "t" not in [x.name for x in s.list()]        # a symlink is not listed as a secret either


def test_the_launcher_resolves_a_stored_secret_and_names_a_missing_one(tmp_path):
    class M:
        data = tmp_path
        deployment = "zeta"
    FileStore(tmp_path).put("cloudflare-token", VALUE)
    assert launch.resolve(M, "{secret:cloudflare-token}") == VALUE
    with pytest.raises(launch.LaunchError, match="arann secrets <deployment> set nope"):
        launch.resolve(M, "{secret:nope}")
    with pytest.raises(launch.LaunchError, match="only in a service's env"):
        launch.resolve(M, "{secret:cloudflare-token}", secrets=False)


# ── the CLI ──────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def cli_home(tmp_path, monkeypatch, capsys):
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "zeta"]) == 0
    capsys.readouterr()
    return cli


def test_cli_set_reads_stdin_and_never_prints_the_value(cli_home, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr("sys.stdin", io.StringIO(VALUE + "\n"))
    assert cli_home.main(["secrets", "zeta", "set", "cloudflare-token"]) == 0
    out = capsys.readouterr()
    assert VALUE not in out.out + out.err and "saved" in out.out
    assert FileStore(cli_home.data_dir("zeta")).get("cloudflare-token") == VALUE      # the pipe's newline dropped
    assert cli_home.main(["secrets", "zeta", "list", "--json"]) == 0
    listed = capsys.readouterr().out
    assert VALUE not in listed
    assert "cloudflare-token" in [r["name"] for r in json.loads(listed)["secrets"]]


def test_cli_refuses_a_built_in_and_a_missing_name(cli_home, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("x"))
    assert cli_home.main(["secrets", "zeta", "set", "capability-key"]) == 1
    assert "built in" in capsys.readouterr().err
    assert cli_home.main(["secrets", "zeta", "remove"]) == 2


def test_a_service_reads_an_added_secret_through_its_manifest(cli_home, monkeypatch):
    """End to end, as the #1106 review asked: a manifest naming {secret:cloudflare-token} in a service's env
    loads, and the launcher hands the stored value to that service. Before the fix the manifest refused it."""
    from arann import launch
    m = cli_home.open_manifest("zeta")
    y = cli_home.manifest_path("zeta")
    text = y.read_text()
    anchor = "    - name: watcher\n"
    assert anchor in text
    # give the watcher one more env line that reads the added secret (its env block follows its run block)
    import yaml as _yaml
    raw = _yaml.safe_load(text)
    w = next(s for s in raw["spec"]["services"] if s["name"] == "watcher")
    w.setdefault("env", {})["CF_TOKEN"] = "{secret:cloudflare-token}"
    y.write_text(_yaml.safe_dump(raw, sort_keys=False))
    m = cli_home.open_manifest("zeta")
    svc = m.service("watcher")
    assert svc.env["CF_TOKEN"] == "{secret:cloudflare-token}"           # left for the launcher
    FileStore(m.data).put("cloudflare-token", VALUE)
    assert launch.resolve(m, svc.env["CF_TOKEN"]) == VALUE


@pytest.mark.parametrize("bad", ["{secret:Upper}", "{secret:a.b}", "{secret:-lead}"])
def test_a_secret_placeholder_with_a_bad_name_is_refused_by_the_manifest(cli_home, bad):
    import yaml as _yaml
    from arann.manifest import ManifestError
    y = cli_home.manifest_path("zeta")
    raw = _yaml.safe_load(y.read_text())
    next(s for s in raw["spec"]["services"] if s["name"] == "watcher").setdefault("env", {})["X"] = bad
    y.write_text(_yaml.safe_dump(raw, sort_keys=False))
    with pytest.raises((ManifestError, SystemExit)):
        cli_home.open_manifest("zeta")


def test_a_secret_placeholder_outside_env_is_still_refused(cli_home):
    import yaml as _yaml
    from arann.manifest import ManifestError
    y = cli_home.manifest_path("zeta")
    raw = _yaml.safe_load(y.read_text())
    w = next(s for s in raw["spec"]["services"] if s["name"] == "watcher")
    w["run"]["process"] = list(w["run"]["process"]) + ["{secret:cloudflare-token}"]
    y.write_text(_yaml.safe_dump(raw, sort_keys=False))
    with pytest.raises(ManifestError, match="only in a service's env"):
        cli_home.open_manifest("zeta")


def test_the_local_signer_is_listed_as_built_in_never_as_an_added_secret(tmp_path):
    s = FileStore(tmp_path)
    (tmp_path / "secrets").mkdir(mode=0o700)
    (tmp_path / "secrets" / "local-signer.json").write_text("{}")
    rows = {e.name: e for e in s.list()}
    assert rows["local-signer"].built_in and "local-signer.json" not in rows
    with pytest.raises(SecretError, match="built in"):
        s.put("local-signer", "x")


def test_a_file_removed_while_listing_is_simply_not_there(tmp_path, monkeypatch):
    s = FileStore(tmp_path)
    s.put("a-token", VALUE)
    real = os.lstat

    def vanishing(p, *a, **k):
        if str(p).endswith("/a-token"):
            raise FileNotFoundError(p)
        return real(p, *a, **k)
    monkeypatch.setattr(os, "lstat", vanishing)
    assert "a-token" not in [e.name for e in s.list()]


def test_an_oversized_file_is_refused_not_cut_short(tmp_path):
    s = FileStore(tmp_path)
    s.put("t", "x")
    p = tmp_path / "secrets" / "t"
    p.write_bytes(b"y" * (64 * 1024 + 1))
    os.chmod(p, 0o600)
    with pytest.raises(SecretError, match="larger than"):
        s.get("t")


def test_local_signer_is_not_a_placeholder_secret(cli_home):
    import yaml as _yaml
    from arann.manifest import ManifestError
    y = cli_home.manifest_path("zeta")
    raw = _yaml.safe_load(y.read_text())
    next(s for s in raw["spec"]["services"] if s["name"] == "watcher").setdefault("env", {})["X"] = "{secret:local-signer}"
    y.write_text(_yaml.safe_dump(raw, sort_keys=False))
    with pytest.raises((ManifestError, SystemExit)):
        cli_home.open_manifest("zeta")


def test_the_intake_token_is_made_once_owner_only(tmp_path):
    from arann import launch
    a = launch.intake_token(tmp_path)
    assert len(a) == 64 and launch.intake_token(tmp_path) == a
    p = tmp_path / "secrets" / "intake-token.key"
    assert (p.stat().st_mode & 0o777) == 0o600


def test_a_persons_own_secret_called_intake_token_is_never_the_intakes_bearer(tmp_path):
    from arann import launch
    (tmp_path / "secrets").mkdir(mode=0o700)
    own = tmp_path / "secrets" / "intake-token"               # as an arann before this one let a person set it
    own.write_text("my own value")
    assert launch.intake_token(tmp_path) != "my own value"
    assert own.read_text() == "my own value"
