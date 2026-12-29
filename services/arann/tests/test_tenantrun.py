"""Sending a tenant's secrets and staging its builds (A4): right value, right readers, once."""
import json

import pytest

from arann import custody, gcpapply, tenantrun
from arann import gcptenant as gt
from test_gcptenant import FACTS, S, _plan

PROJECT = "demo-proj"
SINCE = "2026-12-27T00:00:00Z"


class Cloud:
    """gcloud for one project: secrets with versions, clean policies unless told otherwise."""

    def __init__(self, **held):
        self.held, self.wide, self.foreign, self.sent = dict(held), [], [], []

    def run(self, argv):
        if "get-ancestors-iam-policy" in argv:
            pol = {"etag": "x", "bindings": self.wide}
            return 0, json.dumps([{"type": "project", "id": PROJECT, "policy": pol}])
        if "get-iam-policy" in argv:
            return 0, json.dumps({"etag": "x", "bindings": self.foreign})
        if argv[1:4] == ["secrets", "versions", "list"]:
            return 0, "1\n" if argv[4] in self.held else ""
        if argv[1:4] == ["secrets", "versions", "access"]:
            return 0, self.held[next(a for a in argv if a.startswith("--secret=")).split("=")[1]]
        raise AssertionError(argv)

    def run_stdin(self, argv, value):
        assert not any(value.decode() in a for a in argv)
        self.sent.append(argv[4])
        self.held[argv[4]] = value.decode()
        return 0, "Created version [1] of the secret"


def _item(secret):
    return next(i for i in _plan().items if i.id == f"custody-{secret}")


@pytest.fixture
def founded(monkeypatch):
    monkeypatch.setattr(custody, "_record", lambda data: {"pq_native_since": SINCE, "deployment": "demo"})


def _send(cloud, item, tmp_path):
    return tenantrun.send_secret(item, data=tmp_path, project=PROJECT, run=cloud.run, run_stdin=cloud.run_stdin)


def test_the_intake_token_is_random_and_made_once(founded, tmp_path):
    a, b = Cloud(), Cloud()
    _send(a, _item(gt.INTAKE_TOKEN), tmp_path)
    _send(b, _item(gt.INTAKE_TOKEN), tmp_path)
    assert a.held != b.held and len(a.held[gt.INTAKE_TOKEN]) == 64
    assert _send(a, _item(gt.INTAKE_TOKEN), tmp_path)["version"] == "already there"
    assert a.sent == [gt.INTAKE_TOKEN]


def test_the_native_date_is_the_records_and_never_replaced(founded, tmp_path):
    c = Cloud()
    _send(c, _item(gt.PQ_NATIVE), tmp_path)
    assert c.held[gt.PQ_NATIVE] == SINCE
    other = Cloud(**{gt.PQ_NATIVE: "2026-01-01T00:00:00Z"})
    with pytest.raises(tenantrun.TenantError, match="another date"):
        _send(other, _item(gt.PQ_NATIVE), tmp_path)
    assert other.sent == []


@pytest.mark.parametrize("where", ["wide", "foreign"])
def test_nothing_goes_when_someone_else_could_read_it(founded, tmp_path, where):
    c = Cloud()
    setattr(c, where, [{"role": "roles/secretmanager.secretAccessor", "members": ["user:else@example.org"]}])
    with pytest.raises(tenantrun.TenantError):
        _send(c, _item(gt.INTAKE_TOKEN), tmp_path)
    assert c.sent == []


def test_a_plan_that_adds_a_reader_is_refused(founded, tmp_path):
    import dataclasses
    it = _item(gt.INTAKE_TOKEN)
    grant = next(a for a in it.argvs if "add-iam-policy-binding" in a)
    more = tuple("serviceAccount:other@demo-proj.iam.gserviceaccount.com" if x.startswith("serviceAccount:") else x
                 for x in grant)
    c = Cloud()
    with pytest.raises(tenantrun.TenantError, match="lets others"):
        _send(c, dataclasses.replace(it, argvs=(*it.argvs, more)), tmp_path)
    assert c.sent == []


def test_custody_keys_go_only_through_custody(monkeypatch, founded, tmp_path):
    asked = []
    monkeypatch.setattr(custody, "send", lambda kind, **kw: asked.append((kind, kw["secret"])) or {
        "secret": kind, "version": "1", "fingerprint": "x"})
    for kind in custody.KINDS:
        _send(Cloud(), _item(kind), tmp_path)
    assert asked == [(k, k) for k in custody.KINDS]


def test_the_same_code_gives_the_same_build_and_no_tests_or_deploy_files_go(tmp_path):
    a = tenantrun.stage("intake", tmp_path / "a")
    b = tenantrun.stage("intake", tmp_path / "b")
    assert gcpapply.folder_digest(a) == gcpapply.folder_digest(b)
    assert (a / "Dockerfile").is_file() and (a / "_wheels" / "mnem-core.txt").is_file()
    assert not [p for p in a.rglob("*") if p.name in ("tests", "deploy", "__pycache__", ".venv")]
    with pytest.raises(tenantrun.TenantError):
        tenantrun.stage("watcher", tmp_path)


def test_the_dockerfiles_copy_only_what_is_staged(tmp_path):
    import re
    for svc in tenantrun.DOCKERFILES:
        d = tenantrun.stage(svc, tmp_path)
        for src in re.findall(r"^COPY (?!--from)(\S+) ", (d / "Dockerfile").read_text(), re.M):
            assert (d / src).exists(), (svc, src)


def test_new_creates_are_known_by_their_own_names():
    keys = [gcpapply.resource_key(list(a)) for i in _plan().items for a in i.argvs]
    keys = [k for k in keys if k]
    assert len(keys) == len(set(keys))
    assert any("selfhost-connector @" in k for k in keys) and any("arann-demo-processor @" in k for k in keys)


def test_an_address_that_is_not_cloud_runs_is_refused():
    ok = lambda argv: (0, "https://processor-abc-as.a.run.app\n")  # noqa: E731
    assert tenantrun.service_url(ok, PROJECT, "asia-southeast1", "processor").endswith(".run.app")
    with pytest.raises(tenantrun.TenantError):
        tenantrun.service_url(lambda a: (0, "https://evil.example/x"), PROJECT, "r", "processor")


def test_the_image_says_its_release_and_never_a_folder_of_this_machine(tmp_path):
    from pathlib import Path
    d = tenantrun.stage("intake", tmp_path)
    text = (d / "content" / "content" / "BUILD.json").read_text()
    assert json.loads(text)["service"] == "intake" and json.loads(text)["mnem_core"]["version"]
    assert "root" not in json.loads(text) and str(Path.home()) not in text


def test_the_plan_comes_from_the_archives_own_records(monkeypatch, tmp_path):
    from arann import found, gcpplace
    place = {"project": PROJECT, "region": S.region, "zone": "z", "node": "arann-demo-node-1",
             "index_url": FACTS["index_url"]}
    record = {"deployment": "demo", "authority": "single", "genesis": FACTS["genesis"],
              "custodian_addr": FACTS["custodian"],
              "books": {"custodian": {"inv_cid": 3, "inv_book_uuid": FACTS["inventory_book"], "req_cid": 4,
                                      "req_book_uuid": FACTS["request_book"]}}}
    monkeypatch.setattr(gcpplace, "read", lambda d: place)
    monkeypatch.setattr(found.Places, "record", lambda self: record)
    run = lambda argv: (0, FACTS["node_ip"] + "\n")  # noqa: E731
    assert [i.id for i in tenantrun.plan(tmp_path, S, run=run).items] == [i.id for i in _plan().items]
    with pytest.raises(tenantrun.TenantError, match="address"):
        tenantrun.plan(tmp_path, S, run=lambda a: (1, ""))
    record["authority"] = "split"
    with pytest.raises(Exception, match="your machine"):
        tenantrun.plan(tmp_path, S, run=run)
    place["project"] = "other-proj"
    with pytest.raises(tenantrun.TenantError, match="not"):
        tenantrun.plan(tmp_path, S, run=run)
