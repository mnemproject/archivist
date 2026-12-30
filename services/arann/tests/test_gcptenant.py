"""The plan for a tenant's services after founding (A4): who reads which key, and what may be public."""
import json
import re
from importlib import resources
from pathlib import Path

import pytest
import yaml

from arann import custody, gcprender, manifest
from arann import gcptenant as gt
from arann.gcprender import GcpSettings, RenderError

FACTS = dict(genesis="0x" + "ab" * 32, custodian="5" + "G" * 47, inventory_channel=3, request_channel=4,
             inventory_book="11111111-1111-4111-8111-111111111111",
             request_book="22222222-2222-4222-8222-222222222222",
             node_ip="10.40.0.2",      # ship-scan: allow private-ip (a test value)
             index_url="https://index-dot-demo-proj.appspot.com")
S = GcpSettings(project="demo-proj")


def _plan():
    return gt.render_services("demo", S, gt.Facts(**FACTS))


def _grants(plan, role="roles/secretmanager.secretAccessor"):
    out = {}
    for it in plan.items:
        for a in it.argvs:
            if a[1:3] == ("secrets", "add-iam-policy-binding") and a[a.index("--role") + 1] == role:
                out.setdefault(a[3], set()).add(a[a.index("--member") + 1].split(":")[1].split("@")[0])
    return out


def test_only_the_toolbox_reads_the_custodian_key_and_its_post_quantum_words():
    g = _grants(_plan())
    assert g[custody.CUSTODIAN_KEY] == g[custody.PQ_WORDS] == {"selfhost-toolbox"}
    assert g == {**{k: set(v) for k, v in gt.READERS.items()}, "arann-demo-capability-key": {"arann-processor"}}
    assert set(custody.KINDS) <= set(g)


def test_every_service_may_read_every_secret_it_starts_with_and_may_do_so_first():
    """Cloud Run refuses to start a service on a secret its account cannot read (the first live install, 28 December)."""
    may, seen = set(), 0
    for it in _plan().items:
        for a in it.argvs:
            if a[1:3] == ("secrets", "add-iam-policy-binding") and a[a.index("--role") + 1].endswith("secretAccessor"):
                may.add((a[a.index("--member") + 1].split(":")[1], a[3]))
            if a[1:3] == ("run", "deploy") and "--set-secrets" in a:
                for one in a[a.index("--set-secrets") + 1].split(","):
                    seen += 1
                    assert (a[a.index("--service-account") + 1], one.split("=")[1].split(":")[0]) in may, (a[3], one)
    assert seen == 4


def test_no_running_service_is_bound_to_the_custodian_key():
    for it in _plan().items:
        for a in it.argvs:
            if a[1] == "secrets":
                continue
            text = " ".join(a)
            assert custody.CUSTODIAN_KEY not in text and custody.PQ_WORDS not in text, it.id


def test_the_intake_is_the_only_public_service_and_sees_only_its_folder():
    runs = {a[3]: a for it in _plan().items for a in it.argvs if a[1:3] == ("run", "deploy")}
    assert {k for k, a in runs.items() if "--allow-unauthenticated" in a} == {"intake"}
    assert "--no-allow-unauthenticated" in runs["processor"]
    grant = next(a for it in _plan().items if it.id == "intake" for a in it.argvs if a[1] == "storage")
    said = grant[grant.index("--condition") + 1]
    assert said == ('^;^expression=resource.name.startsWith("projects/_/buckets/demo-proj-demo-content/objects/intake/") || '
                    'api.getAttribute("storage.googleapis.com/objectListPrefix", "").startsWith("intake/");title=intake-folder-only')


def test_one_processor_runs_one_request_at_a_time():
    run = next(a for it in _plan().items for a in it.argvs if a[1:4] == ("run", "deploy", "processor"))
    assert (run[run.index("--max-instances") + 1], run[run.index("--concurrency") + 1]) == ("1", "1")   # one key, one nonce


def _base():
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    m = manifest.parse(raw, deployment="demo", data=Path("/data/demo/arann"), tools_dir=Path("/data/tools"))
    node = gcprender.NodeBinary("gs://bins/metarium-node", "a" * 64)      # ship-scan: allow gcs-bucket (a test value)
    return gcprender.render(m, GcpSettings(project="demo-proj", node_binary=node), all_to_gcp=True)


def test_every_other_grant_on_the_content_bucket_says_it_has_no_condition():
    base = _base()
    assert any("add-iam-policy-binding" in a and "content" in a[4] for it in base.items for a in it.argvs)
    for it in [*_plan().items, *base.items]:
        for a in it.argvs:
            if a[1:4] == ("storage", "buckets", "add-iam-policy-binding") and "content" in a[4] and it.id != "intake":
                assert a[a.index("--condition") + 1] == "None", it.id


def test_values_go_over_stdin_and_every_item_comes_after_what_it_needs():
    plan, seen = _plan(), set()
    for it in plan.items:
        assert set(it.after) <= seen, it.id
        seen.add(it.id)
        adds = [a for a in it.argvs if a[1:4] == ("secrets", "versions", "add")]
        assert bool(adds) == (it.id in gt.SECRET_ITEMS) == bool(it.stdin_from)
        assert all(a[a.index("--data-file") + 1] == "-" for a in adds)
    assert plan.part == "services"


def test_the_processor_gets_what_a_hosted_tenant_gives_it():
    env = gt.processor_env("demo", "b", gt.Facts(**FACTS))
    assert json.loads(env["AUTOAPPROVER_SEAT_REGISTRY"]) == {
        "custodian_principal_book": FACTS["inventory_book"], "custodian_principal_channel": 3}
    assert env["MNEM_RPC"] == "ws://10.40.0.2:9944"      # ship-scan: allow private-ip (a test value)


@pytest.mark.parametrize("field,bad", [("genesis", None), ("request_channel", True), ("node_ip", "x"),
                                       ("index_url", "http://a"), ("inventory_book", "")])
def test_facts_that_are_missing_or_garbled_are_refused(field, bad):
    with pytest.raises(RenderError):
        gt.Facts(**{**FACTS, field: bad})


def test_an_archive_that_keeps_its_custodian_key_at_home_is_refused():
    with pytest.raises(RenderError, match="stay here"):
        gt.Facts.read({"custodian_addr": "x"}, {}, node_ip="")


def test_only_the_media_server_is_opened_later_and_it_never_mirrors_streams():
    opened = [(it.id, a[4]) for it in _plan().items for a in it.argvs if "allUsers" in a]
    assert opened == [("media-public", "media")]
    # with a mirror folder set, its live-stream reads would need no pass at all; the image sets one, so it is set to nothing
    run = next(a for it in _base().items for a in it.argvs if a[1:4] == ("run", "deploy", "media"))
    assert re.search(r"(^|[,|^])MS_STREAM_MIRROR_DIR=($|[,|])", next(x for x in run if "MS_STREAM_MIRROR_DIR" in x)), run


# ---- the keeper's address, and the way to the chain node without a connector -----------------------------------------------------

def test_the_services_are_told_of_the_keeper_only_by_an_archivist_that_can_make_one():
    import dataclasses
    plain = gt.render_services("demo", S, gt.Facts(**FACTS))
    told = gt.render_services("demo", S, gt.Facts(**FACTS), keeper=True)
    has = lambda plan: {i.id for i in plan.items if "MNEM_KEEPER_URL" in str(i.argvs)}  # noqa: E731
    assert has(plain) == set() and has(told) == {"intake", "processor"}
    assert f"https://selfhost-keeper-<project-number>.{S.region}.run.app" in str(told.items)
    assert dataclasses.replace(S, direct_vpc=False) == S


def test_with_direct_vpc_there_is_no_connector_and_only_the_subnet_reaches_the_node():
    import dataclasses
    plain, plan = (gt.render_services("demo", s, gt.Facts(**FACTS)) for s in (S, dataclasses.replace(S, direct_vpc=True)))
    text = str([i.argvs for i in plan.items])
    assert "vpc-connector" not in text and "vpc-access" not in text and "selfhost-connector" in str([i.argvs for i in plain.items])
    one = next(i for i in plan.items if i.id == "connector")
    rule = one.argvs[0]
    assert one.monthly_usd == 0 and rule[rule.index("--source-ranges") + 1] == gt.SUBNET_RANGE
    assert rule[rule.index("--rules") + 1] == "tcp:9944" and rule[rule.index("--target-tags") + 1] == "arann-demo-node-1"
    deploy = next(a for i in plan.items if i.id == "processor" for a in i.argvs if a[1:3] == ("run", "deploy"))
    assert deploy[deploy.index("--network") + 1] == "arann-demo" and "--subnet" in deploy and "private-ranges-only" in deploy
    assert [i.id for i in plan.items] == [i.id for i in plain.items]


def test_direct_vpc_is_true_or_false():
    import dataclasses
    with pytest.raises(Exception, match="directVpc"):
        dataclasses.replace(S, direct_vpc="yes")
