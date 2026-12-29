"""Shared for the arann suite: a test must never depend on which ports happen to be busy on the machine
running it (review of #1108). `ports.port_in_use` is looked up at call time, so standing in for it here
makes every `arann init` in every test pick its block from the registry alone. test_ports.py checks the
real bind through `ports._bind_in_use`."""
import pytest


@pytest.fixture(autouse=True)
def _no_machine_ports(monkeypatch):
    from arann import ports
    monkeypatch.setattr(ports, "port_in_use", lambda p: False)


@pytest.fixture(autouse=True)
def _no_real_deployments(monkeypatch, tmp_path_factory):
    """No test may read or change the person's own deployments: `~/.mnem-archivist` is an empty folder here. Without it
    a test of a made-up `home` read the real one on a Mac that has it, and failed only in the nightly, which has none.
    A test that makes deployments sets ARANN_HOME itself, after this."""
    monkeypatch.setenv("ARANN_HOME", str(tmp_path_factory.mktemp("no-deployments")))


@pytest.fixture(autouse=True)
def _no_network_version_checks(monkeypatch):
    """`arann apply` checks an App Engine version over HTTPS; no test may reach the internet doing so."""
    from arann import gcpapply

    def refuse(url):
        raise AssertionError(f"a test reached for the network: {url}")
    monkeypatch.setattr(gcpapply, "_http_status", refuse)


@pytest.fixture(autouse=True)
def _no_machine_units(monkeypatch):
    """No test may read or change THIS machine's launchd/systemd units. A machine running a real arann deployment
    (the release Mac runs `home`) has units whose labels a test's same-named deployment shares
    (`label_for(dep, svc)`), so a real `launchctl print` answered "running" and `chain reset` refused, failing 40
    tests there and nowhere else. A backend built with the default runner gets one that answers "not loaded" for
    every query and makes no change; tests that pass their own `run=` are untouched."""
    import subprocess

    from arann import backends

    def machine_free(cmd):
        return subprocess.CompletedProcess(list(cmd), 113, "", "no machine units in tests")

    for cls in (backends.LaunchdBackend, backends.SystemdBackend):
        orig = cls.__init__

        def init(self, *a, _orig=orig, **k):
            a = list(a)
            if len(a) >= 2:                            # (dir, run, …) given positionally
                if a[1] is backends._run:
                    a[1] = machine_free
            elif k.get("run", backends._run) is backends._run:
                k["run"] = machine_free
            _orig(self, *a, **k)
        monkeypatch.setattr(cls, "__init__", init)


@pytest.fixture(autouse=True)
def _no_machine_disk(monkeypatch):
    """No test may depend on how full THIS machine's disk is. The backup drill keeps a floor of free space on the
    live data's disk (`backupdrill._floor`, about 10% of it), so on a release Mac with 19 GB free every drill test
    refused with "not enough room". Tests see a 1 TB disk with 900 GB free; the tests of the refusal patch
    `shutil.disk_usage` themselves, after this, and win."""
    import shutil

    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**12, 10**11, 9 * 10**11))


@pytest.fixture(autouse=True)
def _no_release_feed_or_live_toolbox(monkeypatch, tmp_path_factory):
    """`arann upgrade --check` reads the release feed (S4) and the archive's toolbox: no test reaches get.mnem.com, and
    none asks a toolbox that happens to listen on this machine (the person's own archive). A test that wants either
    passes its own `feed_read` / `feed_call`, or sets MNEM_ARCHIVIST_FEED itself."""
    from arann import upgrade
    missing = tmp_path_factory.mktemp("feed") / "latest.json"
    monkeypatch.setenv("MNEM_ARCHIVIST_FEED", missing.as_uri())
    monkeypatch.setattr(upgrade, "_toolbox_or_none", lambda m: None)


@pytest.fixture(autouse=True)
def _no_two_hand_tenants(tmp_path_factory, monkeypatch):
    """`arann tenant upgrade` fails closed without the private tenant-hands file; the suite points it at an empty one
    (no tenant has two hands). A test of the gate writes its own file and overrides this."""
    f = tmp_path_factory.mktemp("hands") / "tenant-hands-empty.json"
    f.write_text("{}")
    monkeypatch.setenv("MNEM_TENANT_HANDS_FILE", str(f))


@pytest.fixture(autouse=True)
def _output_is_the_persons_terminal(monkeypatch):
    """Tests run as the person at their own terminal, where an invite's link may print. The tests of the rule itself
    (test_link_terminal_guard.py, test_p1b_first_user.py) turn it off on purpose."""
    from arann import cli
    monkeypatch.setattr(cli, "_stdout_is_terminal", lambda: True)
