"""The manifest: parsing, validation, placeholder expansion, start order."""
import copy
from importlib import resources
from pathlib import Path

import pytest
import yaml

from arann.manifest import ManifestError, host_platform, parse, topo_order

DATA = Path("/tmp/arann-test/dep/arann")
TOOLS = Path("/tmp/arann-test/tools")
SHA = "ab" * 32


def base():
    return {
        "apiVersion": "arann/v1",
        "kind": "Deployment",
        "spec": {
            "project": "p1",
            "toolchain": {"thing": {"version": "1.0", "bin": "bin/thing",
                                    "platforms": {"any": {"url": "https://example.test/t.tgz", "sha256": SHA}}}},
            "services": [
                {"name": "a", "run": {"process": ["{tool:thing}", "--root", "{data}/a"]},
                 "ports": [7001], "health": {"tcp": "127.0.0.1:7001"}},
                {"name": "b", "dependsOn": ["a"], "run": {"process": ["echo", "{deployment}", "{project}"]},
                 "env": {"LOGS": "{logs}"}, "health": {"tcp": "127.0.0.1:7002"}},
            ],
            "exports": {"X_HOST": "127.0.0.1:7001", "X_PROJ": "{project}"},
            "localSigner": {"path": "{data}/secrets/s.json"},
        },
    }


def mk(raw=None, **kw):
    return parse(raw or base(), deployment=kw.get("deployment", "dep"), data=DATA, tools_dir=TOOLS)


def test_the_shipped_template_parses():
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    m = parse(raw, deployment="home", data=DATA, tools_dir=TOOLS)
    assert [s.name for s in m.ordered()] == ["object-store", "datastore", "chain", "index", "media",
                                             "intake", "toolbox", "door", "processor", "ticker", "watcher",
                                             "console-auth", "console-hand", "console-session", "console"]
    proc = m.service("processor")
    assert proc.env["MNEM_OPERATOR_MNEMONIC"] == "{secret:custodian-mnemonic}"      # resolved only at launch
    assert proc.env["AUTOAPPROVER_REQUEST_CHANNEL"] == "{founding:books.custodian.req_cid}"
    assert m.service("watcher").health.process
    assert m.toolchain["metarium-node"].local_build
    assert m.service("chain").requires[0].path == str(DATA / "chain" / "spec.raw.json")
    assert "arann chain init home" in m.service("chain").requires[0].hint
    assert "--listen-addr" in m.service("chain").process and "/ip4/127.0.0.1/tcp/30333" in m.service("chain").process
    assert m.exports["STORAGE_EMULATOR_HOST"] == "http://127.0.0.1:4443"
    assert m.exports["DATASTORE_EMULATOR_HOST"] == "127.0.0.1:8081"
    assert m.exports["GOOGLE_APPLICATION_CREDENTIALS"] == str(DATA / "secrets" / "local-signer.json")
    gcs = m.service("object-store")
    assert gcs.process[0] == str(TOOLS / "fake-gcs-server" / "1.56.1" / "fake-gcs-server")
    assert str(DATA / "object-store") in gcs.process
    assert m.service("datastore").init.creates == str(DATA / "datastore" / "WEB-INF")
    for tool in m.toolchain.values():
        assert all(d.url.startswith("https://") for d in tool.platforms.values())


def test_the_processor_gets_the_ch1_seat_registry_as_json(tmp_path):
    """mnem-archivist #1101: without AUTOAPPROVER_SEAT_REGISTRY the local processor auto-delivers no key.
    The shipped template builds it from the founding ch1 book; launch fills both placeholders inside the
    JSON, the channel lands as a NUMBER, and it is the same book as the custody pair."""
    import json

    from arann import launch

    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    data = tmp_path / "data"
    m = parse(raw, deployment="home", data=data, tools_dir=TOOLS)
    proc = m.service("processor")
    data.mkdir()
    (data / "founding.json").write_text(json.dumps({
        "keyring": str(tmp_path / "kr.json"),
        "books": {"custodian": {"inv_cid": 1, "inv_book_uuid": "6dd01907-0000-5000-8000-000000000001",
                                "req_cid": 2, "req_book_uuid": "eee923fb-0000-5000-8000-000000000002"}}}))
    got = launch.resolve(m, proc.env["AUTOAPPROVER_SEAT_REGISTRY"])
    assert json.loads(got) == {"custodian_principal_book": "6dd01907-0000-5000-8000-000000000001",
                               "custodian_principal_channel": 1}
    assert launch.resolve(m, proc.env["AUTOAPPROVER_CUSTODY_BOOK_UUID"]) == "6dd01907-0000-5000-8000-000000000001"


def test_placeholders_expand():
    m = mk()
    a, b = m.service("a"), m.service("b")
    assert a.process == (str(TOOLS / "thing" / "1.0" / "bin" / "thing"), "--root", str(DATA / "a"))
    assert b.process == ("echo", "dep", "p1")
    assert b.env == {"LOGS": str(DATA / "logs")}
    assert m.exports == {"X_HOST": "127.0.0.1:7001", "X_PROJ": "p1"}
    assert m.local_signer == DATA / "secrets" / "s.json"


def test_start_order_follows_dependencies_not_declaration():
    raw = base()
    raw["spec"]["services"].reverse()
    assert [s.name for s in mk(raw).ordered()] == ["a", "b"]


@pytest.mark.parametrize("mutate,needle", [
    (lambda r: r.update(apiVersion="v2"), "apiVersion"),
    (lambda r: r.update(kind="Pod"), "kind"),
    (lambda r: r["spec"].pop("project"), "spec.project"),
    (lambda r: r["spec"].update(target="moon"), "spec.target"),
    (lambda r: r["spec"]["services"].append(copy.deepcopy(r["spec"]["services"][0])), "duplicate"),
    (lambda r: r["spec"]["services"][1].update(dependsOn=["zzz"]), "unknown services"),
    (lambda r: r["spec"]["services"][0].update(dependsOn=["b"]), "cycle"),
    (lambda r: r["spec"]["services"][1].update(ports=[7001]), "port 7001"),
    (lambda r: r["spec"]["services"][0].update(run={"process": ["{nope}"]}), "unknown placeholder"),
    (lambda r: r["spec"]["services"][0].update(run={"process": ["{tool:missing}"]}), "no toolchain entry"),
    (lambda r: r["spec"]["services"][0].update(run={"process": ["x"], "image": "y"}), "exactly one"),
    (lambda r: r["spec"]["services"][0].update(where="mars"), "where"),
    (lambda r: r["spec"]["services"][0].update(name="Bad_Name"), "name"),
    (lambda r: r["spec"]["services"][0].update(health={"http": "x", "tcp": "y"}), "health"),
    (lambda r: r["spec"]["toolchain"]["thing"]["platforms"]["any"].update(sha256="short"), "64 hex"),
    (lambda r: r["spec"]["toolchain"]["thing"]["platforms"]["any"].update(url="http://plain.test/x"), "https"),
    (lambda r: r["spec"]["services"][1].pop("health"), "health is required"),
    (lambda r: r["spec"]["toolchain"]["thing"].update(version="../../.."), "version"),
    (lambda r: r["spec"]["toolchain"]["thing"].update(bin="/usr/bin/evil"), "relative path"),
    (lambda r: r["spec"]["toolchain"]["thing"].update(bin="../x"), "relative path"),
    (lambda r: r["spec"]["exports"].update({"BAD KEY; rm": "x"}), "environment variable name"),
    (lambda r: r["spec"]["exports"].update({"X": "line1\nline2"}), "newline"),
    (lambda r: r["spec"]["services"][0].update(ports=[70000]), "between 1 and 65535"),
    (lambda r: r["spec"]["services"][0].update(init={"run": "echo hi", "creates": "x"}), "a list"),
    (lambda r: r["spec"].update(localSigner="x"), "localSigner"),
    (lambda r: r["spec"]["services"][0].update(env={"X": "{secret:Not_A_Name}"}), "unknown placeholder"),   # an added secret needs a NAME-rule name
    (lambda r: r["spec"]["services"][0].update(env={"X": "{founding:Bad.Path}"}), "unknown placeholder"),
    (lambda r: r["spec"]["services"][0].update(health={"process": False}), "process must be true"),
])
def test_validation_names_the_problem(mutate, needle):
    raw = base()
    mutate(raw)
    with pytest.raises(ManifestError, match=needle):
        mk(raw)


def test_deployment_name_is_checked():
    with pytest.raises(ManifestError, match="deployment name"):
        mk(deployment="../etc")


def test_a_gcp_service_is_not_a_local_one():
    raw = base()
    raw["spec"]["services"][1]["where"] = "gcp"
    m = mk(raw)
    assert [s.name for s in m.local_services()] == ["a"]


def test_topo_order_is_stable_for_independent_services():
    raw = base()
    raw["spec"]["services"][1].pop("dependsOn")
    assert [s.name for s in topo_order(mk(raw).services)] == ["a", "b"]


def test_platform_download_falls_back_to_any():
    m = mk()
    assert m.toolchain["thing"].download_for("darwin-arm64").sha256 == SHA
    raw = base()
    raw["spec"]["toolchain"]["thing"]["platforms"] = {"linux-x86_64": {"url": "https://e.test/x", "sha256": SHA}}
    with pytest.raises(ManifestError, match="no download"):
        mk(raw).toolchain["thing"].download_for("darwin-arm64")


def test_host_platform_shape():
    system, _, machine = host_platform().partition("-")
    assert system in ("darwin", "linux", "windows") and machine


def test_the_intake_runs_on_loopback_with_its_token_and_the_archives_bucket():
    import yaml
    from importlib import resources
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    m = parse(raw, deployment="home", data=DATA, tools_dir=TOOLS)
    svc = m.service("intake")
    assert svc.env["INTAKE_CUSTODIAN_TOKEN"] == "{secret:intake-token}"
    assert svc.env["INTAKE_STORE_DIR"].endswith("/intake") and "INTAKE_BUCKET" not in svc.env
    assert svc.env["INTAKE_DEPLOYMENT"] == "home"
    assert "127.0.0.1" in svc.process and svc.ports == (8072,)


def test_the_toolbox_holds_no_signing_key_of_its_own():
    import yaml
    from importlib import resources
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    svc = parse(raw, deployment="home", data=DATA, tools_dir=TOOLS).service("toolbox")
    assert svc.env["TOOLBOX_TOKEN"] == "{secret:toolbox-token}"
    assert svc.env["TOOLBOX_CUSTODIAN"] == "{founding:custodian_addr}" and svc.env["TOOLBOX_SUDO"] == "{founding:sudo_addr}"
    assert "127.0.0.1" in svc.process and svc.ports == (8073,)
    assert svc.env["TOOLBOX_RECOVERY_PUBLIC"] == "{secret:custodian-recovery-public}"
    assert not any("mnemonic" in v for v in svc.env.values())       # no word reaches the toolbox
