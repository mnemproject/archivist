"""SA8: `arann.tenantinbox.for_environment`: the real InboxSource for a tenant environment FOLDER. The URL comes from the folder's
own sidecar (never a caller's argument) after SA4's check passes. Temp folders, invented values."""
import json
import os

import pytest

from arann import tenantenv as T
from arann import tenantinbox as TIB
from tests.test_sa4_tenantenv import make_env

physical = pytest.importorskip("physical.tenant_inbox")
KEY = "mnk_AbCdEf123456.invented-secret-value-0000"
UUID = "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c01"


def fetcher(items=()):
    seen = []

    def f(url, headers, timeout, max_bytes):
        seen.append((url, dict(headers)))
        return 200, json.dumps({"pending": list(items)}).encode()
    f.seen = seen
    return f


@pytest.fixture
def env(tmp_path_factory):
    f = make_env(tmp_path_factory.mktemp("w"))
    p = f / "vault" / physical.CREDENTIAL_FILE
    p.write_text(KEY + "\n")
    os.chmod(p, 0o600)
    return f


def test_the_url_and_key_come_from_the_folder(env):
    f = fetcher([{"id": UUID, "kind": "create_book", "requester": "5X", "created": "2026-12-15T00:00:00Z"}])
    s = TIB.for_environment(str(env), "acme-archive", fetch=f)
    assert [i.id for i in s.pending()] == [UUID]
    (url, headers), = f.seen
    assert url == "https://console.example.org" + physical.PENDING_PATH and headers["Authorization"] == "Bearer " + KEY
    assert s.tenant_url == json.loads((env / "environment.json").read_text())["tenant_url"]


def test_the_host_is_pinned_to_the_sidecar_there_is_no_url_parameter():
    import inspect
    assert list(inspect.signature(TIB.for_environment).parameters) == ["folder", "archive", "fetch"]
    assert not hasattr(physical, "for_environment")


def test_a_different_sidecar_url_changes_the_host_and_nothing_else_can(env):
    sc = json.loads((env / "environment.json").read_text())
    sc["tenant_url"] = "https://other.example.org"
    (env / "environment.json").write_text(json.dumps(sc))
    f = fetcher()
    TIB.for_environment(str(env), "acme-archive", fetch=f).pending()
    assert f.seen[0][0].startswith("https://other.example.org/")


def test_a_missing_credential_file_is_refused_by_the_environment_check(env):
    os.unlink(env / "vault" / physical.CREDENTIAL_FILE)
    with pytest.raises(T.EnvCheckError):
        TIB.for_environment(str(env), "acme-archive", fetch=fetcher())


@pytest.mark.parametrize("breakage", ["vault_mode", "folder_mode", "key_mode", "stray_file"])
def test_an_unsound_environment_reads_nothing(env, breakage):
    if breakage == "vault_mode":
        os.chmod(env / "vault", 0o755)
    elif breakage == "folder_mode":
        os.chmod(env, 0o755)
    elif breakage == "key_mode":
        os.chmod(env / "vault" / physical.CREDENTIAL_FILE, 0o644)
    else:
        (env / "vault" / "x").write_text("y")
        os.chmod(env / "vault" / "x", 0o644)
    f = fetcher()
    with pytest.raises(T.EnvCheckError):
        TIB.for_environment(str(env), "acme-archive", fetch=f)
    assert f.seen == []


def test_the_wrong_archive_name_is_refused(env):
    with pytest.raises(T.EnvCheckError):
        TIB.for_environment(str(env), "other-archive", fetch=fetcher())
    with pytest.raises(T.EnvCheckError):
        TIB.for_environment(str(env), "", fetch=fetcher())


def test_a_sidecar_url_with_a_path_is_refused_by_the_source(env):
    sc = json.loads((env / "environment.json").read_text())
    sc["tenant_url"] = "https://console.example.org/some/path"
    (env / "environment.json").write_text(json.dumps(sc))
    with pytest.raises(physical.InboxReadError):
        TIB.for_environment(str(env), "acme-archive", fetch=fetcher())


def test_a_bad_key_file_is_refused_with_no_key_text(env):
    (env / "vault" / physical.CREDENTIAL_FILE).write_text("not a key\n")
    with pytest.raises(physical.InboxReadError) as e:
        TIB.for_environment(str(env), "acme-archive", fetch=fetcher())
    assert "not a key" not in str(e.value)


def test_the_credential_name_matches_the_sa10_writer_when_it_is_present():
    ta = pytest.importorskip("arann.tenantadd")
    assert ta.CREDENTIAL_FILE == physical.CREDENTIAL_FILE
