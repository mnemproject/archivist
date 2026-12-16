"""services V3 (docs/services-from-codebooks-build-plan.md S3): reading a LIVE Cloud Run service into a spec
(`service_config` config), into the observed `cloudrun_service` fields, and the two-way key-level diff.

Every fixture is SYNTHETIC — the Knative v1 `Service` shape `gcloud run services describe --format=json`
prints, with made-up values."""
from copy import deepcopy

import pytest

from physical.cloudrun import build_cloudrun_service
from physical.cloudrun_live import (LIVE_DEFAULTS, LIVE_INGRESS_TIERS, LiveServiceError, diff_spec_configs,
                                    diff_spec_live, image_repo, ingress_tier, observed_from_live, public_invoker,
                                    serving_revision, spec_config_from_live, traffic_problems, unmanaged_live)
from physical.service_config import build_service_config, deploy_spec_refusal

PROJECT = "example-tenant"
DIGEST = "sha256:" + "b" * 64
OTHER_DIGEST = "sha256:" + "c" * 64
REPO = "asia-southeast1-docker.pkg.dev/example-tenant/apps/worker"
SA = "worker-sa@example-tenant.iam.gserviceaccount.com"
ENV_VALUE = "https://example.invalid/books"
SECRET_NAME = "worker-api-token"


def describe(**over) -> dict:
    """A synthetic `gcloud run services describe` result."""
    svc = {
        "apiVersion": "serving.knative.dev/v1",
        "kind": "Service",
        "metadata": {
            "name": "demo-worker",
            "namespace": "123456789012",
            "labels": {"cloud.googleapis.com/location": "asia-southeast1"},
            "annotations": {"run.googleapis.com/ingress": "all"},
        },
        "spec": {
            "template": {
                "metadata": {"annotations": {
                    "autoscaling.knative.dev/minScale": "0",
                    "autoscaling.knative.dev/maxScale": "3",
                    "run.googleapis.com/cpu-throttling": "false",
                    "run.googleapis.com/vpc-access-connector": "demo-connector",
                    "run.googleapis.com/vpc-access-egress": "private-ranges-only",
                }},
                "spec": {
                    "containerConcurrency": 40,
                    "timeoutSeconds": 300,
                    "serviceAccountName": SA,
                    "containers": [{
                        "image": f"{REPO}:release-7",
                        "env": [
                            {"name": "BOOKS_URL", "value": ENV_VALUE},
                            {"name": "LOG_LEVEL", "value": "info"},
                            {"name": "API_TOKEN", "valueFrom": {"secretKeyRef": {"name": SECRET_NAME,
                                                                                 "key": "4"}}},
                            {"name": "SEED", "valueFrom": {"secretKeyRef": {"name": "worker-seed",
                                                                            "key": "latest"}}},
                        ],
                        "resources": {"limits": {"cpu": "1", "memory": "512Mi"}},
                    }],
                },
            },
            "traffic": [{"latestRevision": True, "percent": 100}],
        },
        "status": {
            "latestReadyRevisionName": "demo-worker-00007-abc",
            "url": "https://demo-worker-xyz.a.run.app",
            "traffic": [{"latestRevision": True, "percent": 100, "revisionName": "demo-worker-00007-abc"}],
        },
    }
    for path, value in over.items():
        node = svc
        keys = path.split("__")
        for k in keys[:-1]:
            node = node[k]
        if value is None:
            node.pop(keys[-1], None)
        else:
            node[keys[-1]] = value
    return svc


REVISION = {"metadata": {"name": "demo-worker-00007-abc"}, "status": {"imageDigest": f"{REPO}@{DIGEST}"}}
IAM_PUBLIC = {"bindings": [{"role": "roles/run.invoker", "members": ["allUsers"]}], "etag": "x"}
IAM_PRIVATE = {"bindings": [{"role": "roles/run.invoker", "members": [f"serviceAccount:{SA}"]}]}
CODEBOOK = {"project_uuid": "ab12cdef-0000-0000-0000-000000000001", "uuid": "code-book-aaaa", "channel": 11}
BUILD = {"context": "services/worker", "dockerfile": "Dockerfile"}


def _container(svc):
    return svc["spec"]["template"]["spec"]["containers"][0]


def _tann(svc):
    return svc["spec"]["template"]["metadata"]["annotations"]


# ---- spec_config_from_live ------------------------------------------------------------------------------

def test_env_and_secrets_are_split_by_valueFrom():
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    assert cfg["env"] == {"BOOKS_URL": ENV_VALUE, "LOG_LEVEL": "info"}
    assert cfg["secrets"] == {"API_TOKEN": {"secret": SECRET_NAME, "version": "4"},
                              "SEED": {"secret": "worker-seed", "version": "latest"}}


def test_a_secret_ref_with_no_key_reads_as_latest():
    svc = describe()
    _container(svc)["env"][2]["valueFrom"]["secretKeyRef"].pop("key")
    cfg = spec_config_from_live(svc, project=PROJECT, revision=REVISION)
    assert cfg["secrets"]["API_TOKEN"] == {"secret": SECRET_NAME, "version": "latest"}


def test_cloud_placement_uses_the_passed_project_not_the_namespace_number():
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    assert cfg["cloud"] == {"platform": "cloud_run", "project": PROJECT, "region": "asia-southeast1",
                            "service_account": SA}
    with pytest.raises(LiveServiceError):
        spec_config_from_live(describe(), project="", revision=REVISION)


def test_vpc_present_and_absent():
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    assert cfg["vpc"] == {"connector": "demo-connector", "egress": "private-ranges-only"}
    svc = describe()
    for k in ("run.googleapis.com/vpc-access-connector", "run.googleapis.com/vpc-access-egress"):
        _tann(svc).pop(k)
    assert "vpc" not in spec_config_from_live(svc, project=PROJECT, revision=REVISION)


def test_scaling_and_resources():
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    assert cfg["scaling"] == {"min": 0, "max": 3, "concurrency": 40}
    assert cfg["resources"] == {"cpu": "1", "memory": "512Mi", "cpu_throttling": False, "timeout_seconds": 300}
    svc = describe()
    _tann(svc)["run.googleapis.com/cpu-throttling"] = "true"
    _tann(svc).pop("autoscaling.knative.dev/minScale")
    cfg = spec_config_from_live(svc, project=PROJECT, revision=REVISION)
    assert cfg["resources"]["cpu_throttling"] is True
    assert cfg["scaling"] == {"max": 3, "concurrency": 40}


@pytest.mark.parametrize("live,verbatim,tier", [("all", "all", "public"), ("internal", "internal", "private"),
                                                ("internal-and-cloud-load-balancing",
                                                 "internal-and-cloud-load-balancing", "private"),
                                                (None, "all", "public")])
def test_the_spec_holds_ingress_verbatim_and_the_tier_is_derived(live, verbatim, tier):
    svc = describe()
    if live is None:
        svc["metadata"]["annotations"].pop("run.googleapis.com/ingress")   # absent = Cloud Run's default
    else:
        svc["metadata"]["annotations"]["run.googleapis.com/ingress"] = live
    cfg = spec_config_from_live(svc, project=PROJECT, revision=REVISION)
    assert cfg["access"]["ingress"] == verbatim                  # round-trips exactly
    assert ingress_tier(cfg["access"]["ingress"]) == tier        # the observed record's tier, derived
    assert diff_spec_live(cfg, svc, revision=REVISION) == []


def test_the_two_internal_values_are_different_specs():
    svc = describe()
    svc["metadata"]["annotations"]["run.googleapis.com/ingress"] = "internal-and-cloud-load-balancing"
    cfg = spec_config_from_live(svc, project=PROJECT, revision=REVISION)
    svc["metadata"]["annotations"]["run.googleapis.com/ingress"] = "internal"
    assert diff_spec_live(cfg, svc, revision=REVISION) == ["ingress differs"]


def test_members_is_never_derived_and_an_unknown_ingress_refuses():
    assert "members" not in LIVE_INGRESS_TIERS.values()
    with pytest.raises(LiveServiceError):
        ingress_tier("something-new")
    svc = describe()
    svc["metadata"]["annotations"]["run.googleapis.com/ingress"] = "something-new"
    with pytest.raises(LiveServiceError, match="ingress"):
        spec_config_from_live(svc, project=PROJECT, revision=REVISION)


def test_public_invoker_true_false_none():
    assert public_invoker(IAM_PUBLIC) is True
    assert public_invoker(IAM_PRIVATE) is False
    assert public_invoker({}) is False
    assert public_invoker(None) is None
    assert spec_config_from_live(describe(), project=PROJECT, revision=REVISION,
                                 iam_policy=IAM_PUBLIC)["access"]["public_invoker"] is True
    assert spec_config_from_live(describe(), project=PROJECT, revision=REVISION,
                                 iam_policy=IAM_PRIVATE)["access"]["public_invoker"] is False
    assert "public_invoker" not in spec_config_from_live(describe(), project=PROJECT, revision=REVISION)["access"]


def test_the_image_is_the_repo_pinned_to_the_revision_digest():
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    assert cfg["image"] == f"{REPO}@{DIGEST}"
    assert "codebook" not in cfg and "build" not in cfg


def test_a_digest_pinned_container_image_needs_no_revision():
    svc = describe()
    _container(svc)["image"] = f"{REPO}@{DIGEST}"
    assert spec_config_from_live(svc, project=PROJECT)["image"] == f"{REPO}@{DIGEST}"


def test_a_missing_digest_is_refused():
    with pytest.raises(LiveServiceError, match="digest"):
        spec_config_from_live(describe(), project=PROJECT)                       # tag + no revision
    with pytest.raises(LiveServiceError, match="digest"):
        spec_config_from_live(describe(), project=PROJECT, revision={"status": {}})


def test_codebook_and_build_are_the_source_when_given():
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION, codebook=CODEBOOK, build=BUILD)
    assert cfg["codebook"] == CODEBOOK and cfg["build"] == BUILD and "image" not in cfg
    with pytest.raises(LiveServiceError):
        spec_config_from_live(describe(), project=PROJECT, revision=REVISION, codebook=CODEBOOK)


@pytest.mark.parametrize("kwargs", [{"revision": REVISION, "iam_policy": IAM_PUBLIC},
                                    {"revision": REVISION, "codebook": CODEBOOK, "build": BUILD}])
def test_the_result_passes_the_spec_walls_and_builds(kwargs):
    cfg = spec_config_from_live(describe(), project=PROJECT, **kwargs)
    assert deploy_spec_refusal(cfg) is None
    rec = build_service_config("worker", name="demo-worker", config=cfg)
    assert rec["config"]["secrets"] == cfg["secrets"]


def test_a_secret_shaped_live_env_value_refuses_without_echoing_it():
    svc = describe()
    leaked = "0x" + "3f" * 32
    _container(svc)["env"].append({"name": "PRIVATE_KEY", "value": leaked})
    with pytest.raises(LiveServiceError) as exc:
        spec_config_from_live(svc, project=PROJECT, revision=REVISION)
    assert "PRIVATE_KEY" in str(exc.value) and leaked not in str(exc.value)


def test_the_deployments_public_genesis_live_is_adopted_and_another_hex_is_not():
    genesis = "0x" + "e9" * 32
    svc = describe()
    _container(svc)["env"].append({"name": "MNEM_CHAIN_GENESIS", "value": genesis[2:].upper()})
    with pytest.raises(LiveServiceError):
        spec_config_from_live(svc, project=PROJECT, revision=REVISION)          # no exemption given
    cfg = spec_config_from_live(svc, project=PROJECT, revision=REVISION, public_hex=(genesis,))
    assert cfg["env"]["MNEM_CHAIN_GENESIS"] == genesis[2:].upper()
    with pytest.raises(LiveServiceError):
        spec_config_from_live(svc, project=PROJECT, revision=REVISION, public_hex=("0x" + "ab" * 32,))


def test_a_multi_container_service_refuses():
    svc = describe()
    svc["spec"]["template"]["spec"]["containers"].append({"image": "sidecar"})
    with pytest.raises(LiveServiceError):
        spec_config_from_live(svc, project=PROJECT, revision=REVISION)


def test_image_repo_strips_tag_and_digest_but_keeps_a_port():
    assert image_repo(f"{REPO}:release-7") == REPO
    assert image_repo(f"{REPO}@{DIGEST}") == REPO
    assert image_repo(f"{REPO}:t@{DIGEST}") == REPO
    assert image_repo("localhost:5000/app:dev") == "localhost:5000/app"


# ---- observed_from_live --------------------------------------------------------------------------------

def test_observed_fields():
    obs = observed_from_live(describe(), revision=REVISION)
    assert obs == {"service": "demo-worker", "revision": "demo-worker-00007-abc", "image_digest": DIGEST,
                   "image": f"{REPO}@{DIGEST}", "env_names": ["BOOKS_URL", "LOG_LEVEL"],
                   "secret_names": ["API_TOKEN", "SEED"], "traffic": "latest",
                   "endpoint": "https://demo-worker-xyz.a.run.app"}
    rec = build_cloudrun_service("worker", "demo-worker", project=PROJECT, region="asia-southeast1", **obs)
    assert rec["env_names"] == ["BOOKS_URL", "LOG_LEVEL"] and "deploy_state" not in rec


def test_observed_traffic_pinned_to_a_revision():
    svc = describe(status__traffic=[{"revisionName": "demo-worker-00005-old", "percent": 100},
                                    {"latestRevision": True, "revisionName": "demo-worker-00007-abc",
                                     "percent": 0}])
    assert observed_from_live(svc, revision=REVISION)["traffic"] == "demo-worker-00005-old"


def test_observed_without_a_digest_leaves_it_out():
    obs = observed_from_live(describe())
    assert "image_digest" not in obs and "image" not in obs


def test_observed_never_carries_a_value():
    blob = repr(observed_from_live(describe(), revision=REVISION))
    assert ENV_VALUE not in blob and SECRET_NAME not in blob


# ---- diff_spec_live ------------------------------------------------------------------------------------

def _adopted(**kwargs):
    return spec_config_from_live(describe(), project=PROJECT, revision=REVISION, iam_policy=IAM_PUBLIC, **kwargs)


def test_diff_is_empty_right_after_adopt():
    assert diff_spec_live(_adopted(), describe(), iam_policy=IAM_PUBLIC, revision=REVISION) == []
    assert diff_spec_live(_adopted(codebook=CODEBOOK, build=BUILD), describe(), iam_policy=IAM_PUBLIC,
                          revision=REVISION) == []


def test_diff_without_a_policy_fails_closed_on_a_managed_invoker():
    """services V2 gate: an unread IAM policy is not a match. The adopted spec states `public_invoker`, so no
    policy is a line; a spec that omits it is not compared."""
    assert diff_spec_live(_adopted(), describe(), revision=REVISION) == [
        "public invoker unknown live: IAM policy unreadable"]
    unmanaged = _adopted()
    unmanaged["access"].pop("public_invoker")
    assert diff_spec_live(unmanaged, describe(), revision=REVISION) == []


def _live_changed():
    """The live service drifted from the adopted spec in every comparable way."""
    svc = describe()
    c = _container(svc)
    c["env"] = [{"name": "BOOKS_URL", "value": "https://other.invalid/"},            # differs
                {"name": "EXTRA", "value": "1"},                                     # live only
                {"name": "API_TOKEN", "valueFrom": {"secretKeyRef": {"name": "another-secret", "key": "4"}}},
                {"name": "SEED", "valueFrom": {"secretKeyRef": {"name": "worker-seed", "key": "2"}}},
                {"name": "NEW_SECRET", "valueFrom": {"secretKeyRef": {"name": "new-one", "key": "1"}}}]
    # LOG_LEVEL dropped (missing live)
    c["resources"]["limits"] = {"cpu": "2", "memory": "512Mi"}
    svc["spec"]["template"]["spec"]["serviceAccountName"] = "someone-else@example-tenant.iam.gserviceaccount.com"
    svc["spec"]["template"]["spec"]["containerConcurrency"] = 80
    svc["metadata"]["labels"]["cloud.googleapis.com/location"] = "europe-west1"
    svc["metadata"]["annotations"]["run.googleapis.com/ingress"] = "internal"
    t = _tann(svc)
    t["run.googleapis.com/vpc-access-connector"] = "other-connector"
    t.pop("run.googleapis.com/vpc-access-egress")
    t.pop("autoscaling.knative.dev/minScale")
    t["autoscaling.knative.dev/maxScale"] = "9"
    t["run.googleapis.com/cpu-throttling"] = "true"
    svc["spec"]["template"]["spec"]["timeoutSeconds"] = 60
    _add_secret_file(svc, "live-only-vol", "/secrets/extra", "extra.json", "extra-secret", "1")
    return svc


def test_diff_names_each_kind_of_difference_both_ways():
    lines = diff_spec_live(_adopted(), _live_changed(), iam_policy=IAM_PRIVATE,
                           revision={"status": {"imageDigest": f"{REPO}@{OTHER_DIGEST}"}})
    assert set(lines) == {
        "env BOOKS_URL differs", "env EXTRA live but not in spec", "env LOG_LEVEL missing live",
        "secret API_TOKEN points at a different secret", "secret SEED version differs",
        "secret NEW_SECRET live but not in spec",
        "region differs", "service account differs", "vpc connector differs", "vpc egress missing live",
        "scaling max differs", "scaling concurrency differs", "cpu differs",
        "cpu throttling differs", "ingress differs", "public invoker differs", "image digest differs",
        "timeout differs", "secret file /secrets/extra/extra.json live but not in spec",
    }


def test_diff_names_spec_keys_missing_live_and_live_keys_missing_from_spec():
    spec = _adopted()
    spec["secrets"]["GONE"] = {"secret": "gone-secret", "version": "latest"}
    spec.pop("vpc")
    spec["secret_files"] = {"/secrets/gone/key.json": {"secret": "gone-file", "version": "latest"}}
    spec["resources"].pop("timeout_seconds")
    lines = diff_spec_live(spec, describe(), iam_policy=IAM_PUBLIC, revision=REVISION)
    assert set(lines) == {"secret GONE missing live", "secret file /secrets/gone/key.json missing live"}
    # the spec OMITS vpc and timeout, so both are UNMANAGED (services V2) — never a line, whatever is live


def test_diff_never_contains_a_value():
    lines = diff_spec_live(_adopted(), _live_changed(), iam_policy=IAM_PRIVATE,
                           revision={"status": {"imageDigest": f"{REPO}@{OTHER_DIGEST}"}})
    blob = "\n".join(lines)
    for value in (ENV_VALUE, "https://other.invalid/", SECRET_NAME, "another-secret", "worker-seed", SA,
                  "someone-else", "demo-connector", "other-connector", "europe-west1", "asia-southeast1",
                  DIGEST, OTHER_DIGEST, "512Mi", "internal", "extra-secret"):
        assert value not in blob, value


def test_diff_reports_an_unknown_live_digest_for_an_image_spec():
    assert diff_spec_live(_adopted(), describe(), iam_policy=IAM_PUBLIC) == [
        "image digest unknown live (no digest for the serving revision)"]


def _add_secret_file(svc, volume, mount, path, secret, key=None):
    tspec = svc["spec"]["template"]["spec"]
    item = {"path": path}
    if key is not None:
        item["key"] = key
    tspec.setdefault("volumes", []).append({"name": volume, "secret": {"secretName": secret, "items": [item]}})
    _container(svc).setdefault("volumeMounts", []).append({"name": volume, "mountPath": mount})


def _hands_like():
    """A service shaped like the real hands: a keyring secret mounted as a file, plus a probe, a startup cpu
    boost, ports and a non-secret volume — the last four unmanaged."""
    svc = describe()
    _add_secret_file(svc, "keyring-vol", "/secrets/keyring", "keyring.json", "hands-keyring", "latest")
    svc["spec"]["template"]["spec"]["volumes"].append({"name": "scratch", "emptyDir": {}})
    c = _container(svc)
    c["volumeMounts"].append({"name": "scratch", "mountPath": "/tmp/x"})
    c["ports"] = [{"containerPort": 8080, "name": "http1"}]
    c["startupProbe"] = {"tcpSocket": {"port": 8080}}
    _tann(svc)["run.googleapis.com/startup-cpu-boost"] = "true"
    return svc


def test_a_secret_file_is_adopted_by_mount_path():
    cfg = spec_config_from_live(_hands_like(), project=PROJECT, revision=REVISION)
    assert cfg["secret_files"] == {"/secrets/keyring/keyring.json": {"secret": "hands-keyring",
                                                                     "version": "latest"}}
    assert deploy_spec_refusal(cfg) is None


def test_a_secret_file_item_with_no_key_reads_as_latest():
    svc = describe()
    _add_secret_file(svc, "v", "/secrets/a", "a.json", "a-secret")
    assert spec_config_from_live(svc, project=PROJECT, revision=REVISION)["secret_files"] == {
        "/secrets/a/a.json": {"secret": "a-secret", "version": "latest"}}


def test_adopting_a_hands_like_service_diffs_empty():
    svc = _hands_like()
    cfg = spec_config_from_live(svc, project=PROJECT, revision=REVISION, iam_policy=IAM_PUBLIC)
    assert diff_spec_live(cfg, svc, iam_policy=IAM_PUBLIC, revision=REVISION) == []


def test_unmanaged_settings_are_warned_about_but_never_a_diff_entry():
    svc = _hands_like()
    _container(svc)["env"].append({"name": "POD_IP", "valueFrom": {"fieldRef": {"fieldPath": "x"}}})
    unmanaged = unmanaged_live(svc)
    assert set(unmanaged) == {"startupProbe (left as it is live)", "startup cpu boost (left as it is live)",
                              "container ports (left as they are live)",
                              "env POD_IP from a non-secret valueFrom (left as it is live)",
                              "volume mounted at /tmp/x (not a secret; left as it is live)"}
    cfg = spec_config_from_live(svc, project=PROJECT, revision=REVISION)
    assert diff_spec_live(cfg, svc, revision=REVISION) == []
    assert "hands-keyring" not in " ".join(unmanaged)


@pytest.mark.parametrize("items", [[], [{"key": "1", "path": "a"}, {"key": "2", "path": "b"}]])
def test_a_secret_volume_one_file_cannot_express_refuses(items):
    svc = describe()
    svc["spec"]["template"]["spec"]["volumes"] = [{"name": "multi", "secret": {"secretName": "s", "items": items}}]
    _container(svc)["volumeMounts"] = [{"name": "multi", "mountPath": "/secrets/multi"}]
    with pytest.raises(LiveServiceError, match="/secrets/multi"):
        spec_config_from_live(svc, project=PROJECT, revision=REVISION)


def test_secret_files_are_not_on_the_observed_record():
    obs = observed_from_live(_hands_like(), revision=REVISION)
    assert obs["secret_names"] == ["API_TOKEN", "SEED"]
    assert "hands-keyring" not in repr(obs) and "secret_files" not in obs


def test_timeout_is_parsed_and_diffed():
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    svc = describe()
    svc["spec"]["template"]["spec"]["timeoutSeconds"] = 900
    assert diff_spec_live(cfg, svc, revision=REVISION) == ["timeout differs"]


# ---- diff_spec_configs (a proposed change) --------------------------------------------------------------

def test_spec_to_spec_diff_uses_change_words_and_no_values():
    old = _adopted()
    new = deepcopy(old)
    new["env"]["LOG_LEVEL"] = "debug"
    new["env"]["ADDED"] = "x"
    del new["env"]["BOOKS_URL"]
    new["secrets"]["API_TOKEN"] = {"secret": "rotated", "version": "1"}
    lines = diff_spec_configs(old, new)
    assert set(lines) == {"env LOG_LEVEL changed", "env ADDED added", "env BOOKS_URL removed",
                          "secret API_TOKEN points at a different secret"}
    assert "debug" not in " ".join(lines) and "rotated" not in " ".join(lines)
    assert diff_spec_configs(old, deepcopy(old)) == []


# ---- the SERVING revision (review #911 item 1) ------------------------------------------------------------

D1, D2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64


def _pinned_and_broken():
    """Traffic pinned 100% to s-1; latest ready s-2; latest created s-3 (failed) — the template is s-3's."""
    svc = describe()
    svc["status"] = {"latestReadyRevisionName": "s-2", "latestCreatedRevisionName": "s-3", "url": "u",
                     "traffic": [{"revisionName": "s-1", "percent": 100}]}
    return svc


def _rev(name, digest):
    return {"metadata": {"name": name}, "status": {"imageDigest": f"{REPO}@{digest}"}}


def test_the_serving_revision_is_the_one_carrying_all_traffic():
    assert serving_revision(describe()) == "demo-worker-00007-abc"
    assert serving_revision(_pinned_and_broken()) == "s-1"
    split = describe(status__traffic=[{"revisionName": "a", "percent": 50}, {"revisionName": "b", "percent": 50}])
    assert serving_revision(split) is None


def test_a_pinned_service_with_an_unready_latest_refuses_adoption_and_diffs_both_states():
    svc = _pinned_and_broken()
    assert traffic_problems(svc) == ["latest created revision s-3 is not ready", "traffic pinned to s-1, not latest"]
    with pytest.raises(LiveServiceError) as exc:
        spec_config_from_live(svc, project=PROJECT, revision=_rev("s-1", D1))
    assert "pinned to s-1" in str(exc.value) and "s-3 is not ready" in str(exc.value)
    assert ENV_VALUE not in str(exc.value)
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    lines = diff_spec_live(cfg, svc, revision=_rev("s-1", D1))
    assert "traffic pinned to s-1, not latest" in lines and "latest created revision s-3 is not ready" in lines
    assert "image digest differs" in lines                     # s-1's digest, not the spec's


def test_a_latest_ready_revision_that_is_not_serving_is_not_the_digest():
    """The defect the gate reproduced: the spec pinned to s-2's digest and diff said in sync while s-1 served."""
    svc = _pinned_and_broken()
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    cfg["image"] = f"{REPO}@{D2}"
    lines = diff_spec_live(cfg, svc, revision=_rev("s-2", D2))   # a revision JSON for a NON-serving revision
    assert lines != [] and "image digest unknown live (no digest for the serving revision)" in lines


def test_split_traffic_refuses_and_is_a_diff_line():
    svc = describe(status__traffic=[{"revisionName": "demo-worker-00007-abc", "latestRevision": True, "percent": 90},
                                    {"revisionName": "demo-worker-00006-old", "percent": 10}])
    with pytest.raises(LiveServiceError, match="traffic split"):
        spec_config_from_live(svc, project=PROJECT, revision=REVISION)
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    assert "traffic split across revisions" in diff_spec_live(cfg, svc, revision=REVISION)


def test_an_unready_latest_created_revision_alone_refuses():
    svc = describe()
    svc["status"]["latestCreatedRevisionName"] = "demo-worker-00008-new"
    with pytest.raises(LiveServiceError, match="00008-new is not ready"):
        spec_config_from_live(svc, project=PROJECT, revision=REVISION)
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    assert diff_spec_live(cfg, svc, revision=REVISION) == ["latest created revision demo-worker-00008-new is not ready"]


def test_a_revision_json_for_another_revision_refuses_adoption():
    with pytest.raises(LiveServiceError, match="not the serving revision"):
        spec_config_from_live(describe(), project=PROJECT, revision=_rev("demo-worker-00006-old", D1))


def test_observed_revision_is_the_serving_one():
    svc = describe(status__traffic=[{"revisionName": "demo-worker-00005-old", "percent": 100}])
    assert observed_from_live(svc)["revision"] == "demo-worker-00005-old"


# ---- settings the spec cannot express (review item 3) ------------------------------------------------------

def test_invoker_iam_disabled_refuses_adoption_and_is_a_diff_line():
    svc = describe()
    svc["metadata"]["annotations"]["run.googleapis.com/invoker-iam-disabled"] = "true"
    with pytest.raises(LiveServiceError, match="invoker IAM check disabled"):
        spec_config_from_live(svc, project=PROJECT, revision=REVISION, iam_policy=IAM_PRIVATE)
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION, iam_policy=IAM_PRIVATE)
    assert diff_spec_live(cfg, svc, revision=REVISION, iam_policy=IAM_PRIVATE) == [
        "invoker IAM check disabled live (the spec cannot express it)"]
    assert "invoker IAM check disabled (the spec cannot express it)" in unmanaged_live(svc)


def test_direct_vpc_refuses_adoption():
    svc = describe()
    t = _tann(svc)
    t.pop("run.googleapis.com/vpc-access-connector")
    t["run.googleapis.com/network-interfaces"] = '[{"network":"n","subnetwork":"s"}]'
    with pytest.raises(LiveServiceError, match="Direct VPC"):
        spec_config_from_live(svc, project=PROJECT, revision=REVISION)


def test_egress_without_a_connector_is_not_filed_as_vpc():
    svc = describe()
    _tann(svc).pop("run.googleapis.com/vpc-access-connector")
    cfg = spec_config_from_live(svc, project=PROJECT, revision=REVISION)
    assert "vpc" not in cfg
    assert "vpc egress with no connector (left as it is live)" in unmanaged_live(svc)
    assert diff_spec_live(cfg, svc, revision=REVISION) == []


def test_more_unmanaged_settings_are_named_but_never_diffed():
    svc = describe()
    c = _container(svc)
    c["command"] = ["/bin/app"]
    c["args"] = ["--serve"]
    _tann(svc)["run.googleapis.com/cloudsql-instances"] = "p:r:i"
    svc["metadata"]["annotations"]["run.googleapis.com/minScale"] = "1"
    svc["metadata"]["annotations"]["run.googleapis.com/maxScale"] = "100"
    unmanaged = unmanaged_live(svc)
    for want in ("container command (left as it is live)", "container args (left as it is live)",
                 "Cloud SQL instances (left as they are live)", "service-level min instances (left as it is live)",
                 "service-level max instances (left as it is live)"):
        assert want in unmanaged, want
    assert "/bin/app" not in " ".join(unmanaged) and "p:r:i" not in " ".join(unmanaged)
    cfg = spec_config_from_live(svc, project=PROJECT, revision=REVISION)
    assert diff_spec_live(cfg, svc, revision=REVISION) == []


# ---- defaults are symmetric (review item 4) ----------------------------------------------------------------

def _bare():
    """A live service carrying none of the defaulted settings."""
    svc = describe()
    t = _tann(svc)
    for k in ("run.googleapis.com/cpu-throttling", "autoscaling.knative.dev/minScale"):
        t.pop(k)
    svc["spec"]["template"]["spec"].pop("containerConcurrency")
    svc["spec"]["template"]["spec"].pop("timeoutSeconds")
    svc["metadata"]["annotations"].pop("run.googleapis.com/ingress")
    return svc


def test_a_spec_stating_cloud_run_defaults_is_in_sync_with_a_live_service_omitting_them():
    assert LIVE_DEFAULTS[("resources", "cpu_throttling")] is True
    cfg = spec_config_from_live(_bare(), project=PROJECT, revision=REVISION)
    cfg["resources"]["cpu_throttling"] = True
    cfg["resources"]["timeout_seconds"] = 300
    cfg["scaling"]["concurrency"] = 80
    cfg["scaling"]["min"] = 0
    cfg["access"]["ingress"] = "all"
    assert diff_spec_live(cfg, _bare(), revision=REVISION) == []


def test_a_live_service_stating_defaults_is_in_sync_with_a_spec_omitting_them():
    cfg = spec_config_from_live(_bare(), project=PROJECT, revision=REVISION)
    svc = _bare()
    _tann(svc)["run.googleapis.com/cpu-throttling"] = "true"
    _tann(svc)["autoscaling.knative.dev/minScale"] = "0"
    svc["spec"]["template"]["spec"]["containerConcurrency"] = 80
    svc["spec"]["template"]["spec"]["timeoutSeconds"] = 300
    assert diff_spec_live(cfg, svc, revision=REVISION) == []


@pytest.mark.parametrize("section,key,value,line", [
    ("resources", "cpu_throttling", False, "cpu throttling differs"),
    ("resources", "timeout_seconds", 60, "timeout differs"),
    ("scaling", "concurrency", 10, "scaling concurrency differs"),
    ("scaling", "min", 1, "scaling min differs"),
])
def test_a_non_default_still_differs_from_absent(section, key, value, line):
    cfg = spec_config_from_live(_bare(), project=PROJECT, revision=REVISION)
    cfg.setdefault(section, {})[key] = value
    assert diff_spec_live(cfg, _bare(), revision=REVISION) == [line]


def test_live_view_is_the_managed_sections_read_by_this_parser():
    """services V2 reads the live env / secret / secret-file NAMES through `live_view` to compute its
    `--remove-*` flags — the same parser the spec and the diff use, never a second one."""
    from physical.cloudrun_live import live_view
    view = live_view(describe())
    assert set(view["env"]) == {"BOOKS_URL", "LOG_LEVEL"}
    assert set(view["secrets"]) == {"API_TOKEN", "SEED"}
    assert view["access"]["ingress"] == "all" and "image" not in view


# ---- services V2: omitted scalars are unmanaged; the invoker fails closed ---------------------------------

def test_scalars_the_spec_omits_are_not_compared_but_the_maps_stay_complete():
    spec = {"env": {"BOOKS_URL": ENV_VALUE, "LOG_LEVEL": "info"},
            "secrets": {"API_TOKEN": {"secret": SECRET_NAME, "version": "4"},
                        "SEED": {"secret": "worker-seed", "version": "latest"}},
            "cloud": {"platform": "cloud_run", "project": PROJECT, "region": "asia-southeast1",
                      "service_account": SA}}
    assert diff_spec_live(spec, describe(), revision=REVISION) == [], \
        "live max 3, concurrency 40, no throttling, a connector, cpu/memory: all unmanaged by this spec"
    spec["env"].pop("LOG_LEVEL")
    assert diff_spec_live(spec, describe(), revision=REVISION) == ["env LOG_LEVEL live but not in spec"]


def test_a_stated_vpc_with_none_live_is_missing_live():
    svc = describe()
    for k in ("run.googleapis.com/vpc-access-connector", "run.googleapis.com/vpc-access-egress"):
        _tann(svc).pop(k)
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION)
    assert {"vpc connector missing live", "vpc egress missing live"} <= set(
        diff_spec_live(cfg, svc, revision=REVISION))


@pytest.mark.parametrize("want", [True, False])
def test_a_spec_managing_the_invoker_with_no_policy_read_is_a_drift_line(want):
    cfg = spec_config_from_live(describe(), project=PROJECT, revision=REVISION, iam_policy=IAM_PUBLIC)
    cfg["access"]["public_invoker"] = want
    assert diff_spec_live(cfg, describe(), iam_policy=None, revision=REVISION) == [
        "public invoker unknown live: IAM policy unreadable"]
    cfg["access"].pop("public_invoker")
    assert diff_spec_live(cfg, describe(), iam_policy=None, revision=REVISION) == []


def test_env_text_is_json_for_non_strings_and_the_spec_diff_compares_through_it():
    """The deploy sends a non-string spec env value as JSON (`env_text`), so the diff must hold the live string
    to that text — `True` is sent as `true`, and `true` live is in sync; Python's `str()` would call it drift."""
    from physical.cloudrun_live import _diff, env_text
    assert (env_text("x"), env_text(True), env_text(3), env_text(["a", "b"])) == ("x", "true", "3", '["a","b"]')
    assert _diff({"env": {"F": True, "N": 3}}, {"env": {"F": "true", "N": "3"}},
                 missing_b="missing live", only_b="live but not in spec") == []
    assert _diff({"env": {"F": True}}, {"env": {"F": "True"}},
                 missing_b="missing live", only_b="live but not in spec") == ["env F differs"]
