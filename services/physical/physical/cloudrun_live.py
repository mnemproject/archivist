"""Read a LIVE Cloud Run service into the two records the inventory keeps for it (services V3,
docs/services-from-codebooks-build-plan.md S3): the SPEC (`service_config`'s `config`) and the OBSERVED state
(`cloudrun_service` 1.8.0's read-back fields) — plus the TWO-WAY key-level diff between a spec and what is live.

PURE functions over JSON a caller already fetched; nothing here runs gcloud:

  * ``service``  — ``gcloud run services describe <svc> --format=json`` (the Knative ``serving.knative.dev/v1``
    ``Service`` shape: ``metadata``, ``spec.template``, ``status``);
  * ``revision`` — ``gcloud run revisions describe <rev> --format=json``; its ``status.imageDigest`` is the
    digest the revision actually runs (the service's container ``image`` is usually a TAG, which can move);
  * ``iam_policy`` — ``gcloud run services get-iam-policy <svc> --format=json``.

WHAT THE SPEC MANAGES. The spec manages these fields: plain env (``env``), env bound to secrets (``secrets``),
secrets mounted as files (``secret_files``), the code source (``image`` digest, or ``codebook`` + ``build``),
region and service account (``cloud``), the VPC connector and egress (``vpc``), min/max instances and
concurrency (``scaling``), cpu, memory, cpu throttling and the request timeout (``resources``), and ingress and
the public invoker (``access``). Every other setting is left as it is live: probes, startup cpu boost, ports,
non-secret ``valueFrom`` env, a service's own key and book card (``SERVICE_OWN``), non-secret volumes. Those are never a diff entry — the deploy does not touch them
— and ``unmanaged_live`` names the ones present, so ``adopt`` can warn the custodian that they are unmanaged.

THE DIFF NAMES KEYS, NEVER VALUES. Its lines travel into terminals, request responses and logs; an env value is
non-secret by the spec's wall, but a service-account email, a connector or a secret's name is still nothing a
diff needs to print. ``diff_spec_live`` and ``diff_spec_configs`` say WHICH key differs, never what to. (A
secret file's mount path IS its key, so it is named.)

INGRESS. ``config.access.ingress`` holds Cloud Run's own value VERBATIM (``all`` / ``internal`` /
``internal-and-cloud-load-balancing``, ``service_config.SPEC_INGRESS_VALUES``), so a spec round-trips exactly
and the diff compares the verbatim value. The OBSERVED record's ``ingress`` uses ``cloudrun.INGRESS_TIERS`` and
is DERIVED from it by ``LIVE_INGRESS_TIERS``: ``all`` → ``public``; both internal values → ``private``.
``members`` is never derived — it is an application-layer gate (docs/cloud-orchestration-plan.md §5), not a
Cloud Run setting.

THE SERVING REVISION. ``spec.template`` describes the latest CREATED revision, and the digest must be the one
the SERVING revision runs. The two are the same revision only when 100% of traffic routes to the latest revision
and the latest created revision is ready. ``traffic_problems`` names every state where they are not (traffic
split, traffic pinned to a revision, a latest created revision that is not ready, no traffic); in any of them
``spec_config_from_live`` REFUSES (adopting would describe a revision that is not serving) and
``diff_spec_live`` reports each as a line. The digest is read from the revision JSON of ``serving_revision``,
and a revision JSON naming any other revision is not used.

SETTINGS THE SPEC CANNOT EXPRESS AND THAT CHANGE ITS MEANING refuse adoption (and are diff lines): the invoker
IAM check disabled (``run.googleapis.com/invoker-iam-disabled`` — the service is public without an
``allUsers`` binding, so ``public_invoker: false`` would be false), and Direct VPC egress
(``run.googleapis.com/network-interfaces`` — the spec's ``vpc`` is connector-only).

OMITTED SCALARS ARE UNMANAGED (services V2). ``env``, ``secrets`` and ``secret_files`` are complete desired
state; a scalar setting the spec omits is neither deployed nor compared. When the spec STATES a scalar, Cloud
Run's documented default stands in for a live omission (``LIVE_DEFAULTS``): ingress ``all``, cpu throttling on,
concurrency 80, timeout 300 s, min instances 0 — so a spec saying ``cpu_throttling: true`` is in sync with a live
service that carries no throttling annotation.

SECRET FILES. A Cloud Run secret volume (``volumes[].secret``) mounted by a ``volumeMounts`` entry is read as
one file mapping: mount path = ``<mountPath>/<items[0].path>``, version = ``items[0].key`` (``latest`` when
absent) — exactly what ``gcloud run deploy --update-secrets=/abs/path=secret:version`` creates. A secret volume
that one file mapping cannot express (no items, several items) refuses with ``LiveServiceError``.
"""
from __future__ import annotations

import json
import posixpath
import re
from typing import Any, Optional

from .cloudrun import INGRESS_TIERS

# Cloud Run ingress (verbatim, the spec's value) → the OBSERVED record's tier. See the module docstring.
LIVE_INGRESS_TIERS = {
    "all": "public",
    "internal": "private",
    "internal-and-cloud-load-balancing": "private",
}
assert set(LIVE_INGRESS_TIERS.values()) <= set(INGRESS_TIERS)

#: what a deploy gives a service of its own (custodian_toolbox/service_identity.py): its key and its book card. Never a spec's,
#: so never adopted, compared or removed
SERVICE_OWN = ("MNEM_SERVICE_KEY", "MNEM_SERVICE_BOOK")

PUBLIC_INVOKER_ROLE = "roles/run.invoker"
PUBLIC_MEMBER = "allUsers"
# Cloud Run's ingress when the annotation is absent.
DEFAULT_LIVE_INGRESS = "all"

_ANN_INGRESS = "run.googleapis.com/ingress"
_LBL_LOCATION = "cloud.googleapis.com/location"
_ANN_VPC_CONNECTOR = "run.googleapis.com/vpc-access-connector"
_ANN_VPC_EGRESS = "run.googleapis.com/vpc-access-egress"
_ANN_MIN = "autoscaling.knative.dev/minScale"
_ANN_MAX = "autoscaling.knative.dev/maxScale"
_ANN_THROTTLING = "run.googleapis.com/cpu-throttling"
_ANN_STARTUP_BOOST = "run.googleapis.com/startup-cpu-boost"
_ANN_INVOKER_IAM_DISABLED = "run.googleapis.com/invoker-iam-disabled"
_ANN_NETWORK_INTERFACES = "run.googleapis.com/network-interfaces"
_ANN_CLOUDSQL = "run.googleapis.com/cloudsql-instances"
_ANN_SERVICE_MIN = "run.googleapis.com/minScale"
_ANN_SERVICE_MAX = "run.googleapis.com/maxScale"

# Cloud Run's documented default for a managed setting the live JSON may simply omit — equal to absent in the
# diff, on both sides. (Max instances is not here: its default has changed over time.)
LIVE_DEFAULTS = {
    ("access", "ingress"): DEFAULT_LIVE_INGRESS,
    ("resources", "cpu_throttling"): True,
    ("scaling", "concurrency"): 80,
    ("resources", "timeout_seconds"): 300,
    ("scaling", "min"): 0,
}
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}$")


class LiveServiceError(ValueError):
    """The live JSON cannot be read into a spec (no container, no digest, a secret volume no file mapping can
    express…)."""


# ---- reading the Knative shape -------------------------------------------------------------------------

def _meta(service: dict) -> dict:
    return service.get("metadata") or {}


def _template(service: dict) -> dict:
    return (service.get("spec") or {}).get("template") or {}


def _tspec(service: dict) -> dict:
    return _template(service).get("spec") or {}


def _template_annotations(service: dict) -> dict:
    return (_template(service).get("metadata") or {}).get("annotations") or {}


def _container(service: dict) -> dict:
    containers = _tspec(service).get("containers") or []
    if not containers:
        raise LiveServiceError("the live service has no container in spec.template.spec.containers")
    if len(containers) > 1:
        # A sidecar service: the spec describes ONE container, and guessing which is the serving one would
        # adopt the wrong env. Refused rather than half-read.
        raise LiveServiceError(f"the live service runs {len(containers)} containers — a spec describes one; "
                               f"adopt a multi-container service by hand")
    return containers[0]


def _split_env(container: dict) -> tuple:
    """(plain env {name: value}, secret env {name: {secret, version}}, names the spec leaves alone: a non-secret valueFrom, and
    a service's own key and book card, whose values go no further than here)."""
    env: dict = {}
    secrets: dict = {}
    other: list = []
    for item in container.get("env") or []:
        name = item.get("name")
        if not name:
            continue
        if name in SERVICE_OWN:
            other.append(name)
            continue
        ref = (item.get("valueFrom") or {}).get("secretKeyRef")
        if ref is not None:
            secrets[name] = {"secret": ref.get("name"), "version": str(ref.get("key") or "latest")}
        elif "valueFrom" in item:
            other.append(name)          # unmanaged: a valueFrom that is not a secret ref
        else:
            env[name] = item.get("value", "")
    return env, secrets, other


def _secret_volumes(service: dict) -> dict:
    return {v.get("name"): v["secret"] for v in _tspec(service).get("volumes") or []
            if v.get("secret") is not None}


def secret_files(service: dict) -> dict:
    """{absolute file path: {secret, version}} for every secret volume a mount uses. Raises
    `LiveServiceError` for a secret volume one file mapping cannot express (named by its mount path)."""
    volumes = _secret_volumes(service)
    out: dict = {}
    for mount in _container(service).get("volumeMounts") or []:
        secret = volumes.get(mount.get("name"))
        if secret is None:
            continue
        where = mount.get("mountPath") or "?"
        items = secret.get("items") or []
        if len(items) != 1:
            raise LiveServiceError(
                f"the secret volume mounted at {where} has {len(items)} items — a spec secret file is ONE file "
                f"(`--update-secrets=/abs/path=secret:version`); remount it as one file per secret, or adopt by "
                f"hand")
        item = items[0]
        if not item.get("path"):
            raise LiveServiceError(f"the secret volume mounted at {where} names no file path")
        path = posixpath.join(where, item["path"])
        out[path] = {"secret": secret.get("secretName"), "version": str(item.get("key") or "latest")}
    return out


def _digest_of(ref: Optional[str]) -> Optional[str]:
    """The `sha256:<hex>` digest in an image ref or a bare digest, or None."""
    if not isinstance(ref, str):
        return None
    tail = ref.rsplit("@", 1)[-1]
    return tail if _DIGEST_RE.fullmatch(tail) else None


def image_repo(ref: str) -> str:
    """The repository part of an image ref — no `@digest`, no `:tag` (a `:port` in the host is kept)."""
    base = ref.split("@", 1)[0]
    head, sep, last = base.rpartition("/")
    if ":" in last:
        last = last.split(":", 1)[0]
    return f"{head}{sep}{last}"


def _status(service: dict) -> dict:
    return service.get("status") or {}


def serving_revision(service: dict) -> Optional[str]:
    """The revision carrying 100% of traffic (`status.traffic`), or None when traffic is split or absent."""
    routes = [r for r in _status(service).get("traffic") or [] if int(r.get("percent") or 0) > 0]
    if len(routes) != 1 or int(routes[0].get("percent") or 0) != 100:
        return None
    route = routes[0]
    if route.get("revisionName"):
        return route["revisionName"]
    return _status(service).get("latestReadyRevisionName") if route.get("latestRevision") else None


def traffic_problems(service: dict) -> list:
    """Every state in which `spec.template` (the latest CREATED revision) is not the revision serving 100% of
    traffic, as lines naming revisions (never values). Empty = the template describes what is serving."""
    status = _status(service)
    out: list = []
    created, ready = status.get("latestCreatedRevisionName"), status.get("latestReadyRevisionName")
    if created and ready and created != ready:
        out.append(f"latest created revision {created} is not ready")
    routes = [r for r in status.get("traffic") or [] if int(r.get("percent") or 0) > 0]
    if not routes:
        out.append("no revision is serving traffic")
    elif len(routes) > 1:
        out.append("traffic split across revisions")
    elif not routes[0].get("latestRevision"):
        out.append(f"traffic pinned to {routes[0].get('revisionName') or '?'}, not latest")
    return out


def _revision_name(revision: Optional[dict]) -> Optional[str]:
    return ((revision or {}).get("metadata") or {}).get("name")


def live_digest(service: dict, revision: Optional[dict] = None) -> Optional[str]:
    """The digest the SERVING revision runs: the given revision's `status.imageDigest` (the truth about what
    it pulled) — used only when that revision IS the serving one (a revision JSON naming another revision is
    ignored; one with no name is trusted to be the serving one, as the caller described it). Else the
    container image when it is itself digest-pinned AND the template describes the serving revision. None
    when neither — a TAG is never a digest."""
    serving = serving_revision(service)
    if revision is not None:
        name = _revision_name(revision)
        if name is None or name == serving:
            d = _digest_of((revision.get("status") or {}).get("imageDigest"))
            if d:
                return d
    if traffic_problems(service):
        return None
    try:
        return _digest_of(_container(service).get("image"))
    except LiveServiceError:
        return None


def live_ingress(service: dict) -> str:
    """Cloud Run's ingress value, verbatim (absent = Cloud Run's default, `all`)."""
    return (_meta(service).get("annotations") or {}).get(_ANN_INGRESS, DEFAULT_LIVE_INGRESS)


def ingress_tier(ingress: str) -> str:
    """The OBSERVED record's tier for a verbatim Cloud Run ingress value."""
    tier = LIVE_INGRESS_TIERS.get(ingress)
    if tier is None:
        raise LiveServiceError(f"unknown Cloud Run ingress {ingress!r} — map it in LIVE_INGRESS_TIERS first")
    return tier


def public_invoker(iam_policy: Optional[dict]) -> Optional[bool]:
    """Does `allUsers` hold `roles/run.invoker`? None when no policy was read (unknown, not False)."""
    if iam_policy is None:
        return None
    for binding in iam_policy.get("bindings") or []:
        if binding.get("role") == PUBLIC_INVOKER_ROLE and PUBLIC_MEMBER in (binding.get("members") or []):
            return True
    return False


def unmanaged_live(service: dict) -> list:
    """The live settings the spec does NOT manage, present on this service, as key-level lines (never values).
    The deploy leaves each as it is live; `adopt` prints them so the custodian knows. Never a diff entry."""
    container = _container(service)
    out: list = []
    for probe in ("startupProbe", "livenessProbe", "readinessProbe"):
        if container.get(probe):
            out.append(f"{probe} (left as it is live)")
    if _ANN_STARTUP_BOOST in _template_annotations(service):
        out.append("startup cpu boost (left as it is live)")
    if container.get("ports"):
        out.append("container ports (left as they are live)")
    for key, label in (("command", "container command"), ("args", "container args")):
        if container.get(key):
            out.append(f"{label} (left as it is live)")
    if _ANN_CLOUDSQL in _template_annotations(service):
        out.append("Cloud SQL instances (left as they are live)")
    service_ann = _meta(service).get("annotations") or {}
    for ann, label in ((_ANN_SERVICE_MIN, "service-level min instances"),
                       (_ANN_SERVICE_MAX, "service-level max instances")):
        if ann in service_ann:
            out.append(f"{label} (left as it is live)")
    if _invoker_iam_disabled(service):
        out.append("invoker IAM check disabled (the spec cannot express it)")
    if _ANN_NETWORK_INTERFACES in _template_annotations(service):
        out.append("Direct VPC network interfaces (the spec's vpc is connector-only)")
    elif _template_annotations(service).get(_ANN_VPC_EGRESS) and not \
            _template_annotations(service).get(_ANN_VPC_CONNECTOR):
        out.append("vpc egress with no connector (left as it is live)")
    _env, _secrets, other = _split_env(container)
    out += [f"env {n} " + ("is the service's own" if n in SERVICE_OWN else "from a non-secret valueFrom") + " (left as it is live)"
            for n in sorted(other)]
    secret_vols = _secret_volumes(service)
    out += [f"volume mounted at {m.get('mountPath') or m.get('name')} (not a secret; left as it is live)"
            for m in container.get("volumeMounts") or [] if m.get("name") not in secret_vols]
    return out


def _invoker_iam_disabled(service: dict) -> bool:
    for ann in (_meta(service).get("annotations") or {}, _template_annotations(service)):
        if str(ann.get(_ANN_INVOKER_IAM_DISABLED, "")).lower() == "true":
            return True
    return False


def inexpressible_live(service: dict) -> list:
    """Live settings that change what a spec would MEAN and that it cannot express — adoption refuses on
    each, and `diff_spec_live` reports each. Key-level lines."""
    out = []
    if _invoker_iam_disabled(service):
        out.append("invoker IAM check disabled live (the spec cannot express it)")
    if _ANN_NETWORK_INTERFACES in _template_annotations(service):
        out.append("Direct VPC network interfaces live (the spec's vpc is connector-only)")
    return out


def _int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise LiveServiceError(f"expected an integer, got {type(value).__name__}") from None


def _live_view(service: dict, *, project: Optional[str], iam_policy: Optional[dict]) -> dict:
    """Every managed spec section read from the live service — the code source excepted (that needs a
    digest, which `spec_config_from_live` refuses without and `diff_spec_live` compares on its own)."""
    container = _container(service)
    env, secrets, _other = _split_env(container)
    annotations = _template_annotations(service)
    tspec = _tspec(service)
    config: dict = {}
    if env:
        config["env"] = env
    if secrets:
        config["secrets"] = secrets
    files = secret_files(service)
    if files:
        config["secret_files"] = files
    cloud: dict = {"platform": "cloud_run"}
    if project:
        cloud["project"] = project
    region = (_meta(service).get("labels") or {}).get(_LBL_LOCATION)
    if region:
        cloud["region"] = region
    if tspec.get("serviceAccountName"):
        cloud["service_account"] = tspec["serviceAccountName"]
    config["cloud"] = cloud
    vpc = {k: annotations[a] for k, a in (("connector", _ANN_VPC_CONNECTOR), ("egress", _ANN_VPC_EGRESS))
           if annotations.get(a)}
    if vpc.get("connector"):          # egress without a connector is Direct VPC or nothing — not this spec's
        config["vpc"] = vpc
    scaling = {k: v for k, v in (("min", _int(annotations.get(_ANN_MIN))), ("max", _int(annotations.get(_ANN_MAX))),
                                 ("concurrency", _int(tspec.get("containerConcurrency")))) if v is not None}
    if scaling:
        config["scaling"] = scaling
    limits = (container.get("resources") or {}).get("limits") or {}
    resources: dict = {k: str(limits[k]) for k in ("cpu", "memory") if limits.get(k) is not None}
    throttling = annotations.get(_ANN_THROTTLING)
    if throttling is not None:
        resources["cpu_throttling"] = str(throttling).lower() == "true"
    timeout = _int(tspec.get("timeoutSeconds"))
    if timeout is not None:
        resources["timeout_seconds"] = timeout
    if resources:
        config["resources"] = resources
    access: dict = {"ingress": live_ingress(service)}
    invoker = public_invoker(iam_policy)
    if invoker is not None:
        access["public_invoker"] = invoker
    config["access"] = access
    return config


def live_view(service: dict, *, project: Optional[str] = None, iam_policy: Optional[dict] = None) -> dict:
    """The MANAGED spec sections as they stand live (env, secrets, secret_files, cloud, vpc, scaling, resources,
    access) — the code source excepted. PUBLIC for the deploy (services V2), which needs the live env, secret and
    secret-file NAMES to compute its `--remove-*` flags and must read them with this module's parser, not a
    second one. Same shape `spec_config_from_live` builds on; values are the caller's to keep out of logs."""
    return _live_view(service, project=project, iam_policy=iam_policy)


# ---- the spec, from live -------------------------------------------------------------------------------

def spec_config_from_live(service: dict, *, project: str, iam_policy: Optional[dict] = None,
                          revision: Optional[dict] = None, codebook: Optional[dict] = None,
                          build: Optional[dict] = None, public_hex: Any = ()) -> dict:
    """A `service_config` `config` that describes the live service's MANAGED fields — what `adopt` files.

    `project` is the GCP project ID, passed by the caller: the describe's `metadata.namespace` is the project
    NUMBER, which is not what a deploy takes. The code source is `codebook` + `build` when given (the
    pattern — the service's code has a channel), else `image`: the live image's repository pinned to the
    digest the revision runs (`live_digest`). No digest refuses (`LiveServiceError`) — a tag is not a valid
    spec image. The result passes `service_config.deploy_spec_refusal`; if it does not (a secret-shaped env
    value live, an unknown ingress), this raises with the refusal, which names the key and never the value.
    `public_hex` is the deployment's public hex values (its chain genesis and its held apexes' zone ids —
    `Inventory.public_hex()`), which the wall does not count as keys."""
    from .service_config import deploy_spec_refusal
    if not project:
        raise LiveServiceError("pass the GCP project ID — the describe's namespace is the project NUMBER")
    problems = traffic_problems(service) + inexpressible_live(service)
    if problems:
        raise LiveServiceError("the live service cannot be adopted as it stands: " + "; ".join(problems)
                               + " — the spec would not describe what is serving")
    if revision is not None and _revision_name(revision) not in (None, serving_revision(service)):
        raise LiveServiceError(f"the revision JSON is {_revision_name(revision)}, not the serving revision "
                               f"{serving_revision(service)}")
    config = _live_view(service, project=project, iam_policy=iam_policy)
    if (codebook is None) != (build is None):
        raise LiveServiceError("a codebook-sourced spec needs BOTH codebook and build")
    if codebook is not None:
        config["codebook"] = dict(codebook)
        config["build"] = dict(build)
    else:
        digest = live_digest(service, revision)
        if digest is None:
            raise LiveServiceError("no image digest available (no revision status.imageDigest and the container "
                                   "image is a tag) — a tag is not a valid spec image; pass the revision JSON")
        config["image"] = f"{image_repo(_container(service).get('image') or '')}@{digest}"
    refusal = deploy_spec_refusal(config, public_hex=public_hex)
    if refusal is not None:
        raise LiveServiceError(f"the live service cannot be adopted as-is: {refusal}")
    return config


# ---- the observed record, from live --------------------------------------------------------------------

def _traffic(service: dict) -> Optional[str]:
    """`latest` when 100% routes to the latest revision, else the revision carrying the most traffic."""
    routes = (service.get("status") or {}).get("traffic") or []
    if not routes:
        return None
    for r in routes:
        if r.get("latestRevision") and int(r.get("percent") or 0) == 100:
            return "latest"
    pinned = max(routes, key=lambda r: int(r.get("percent") or 0))
    return pinned.get("revisionName") or ("latest" if pinned.get("latestRevision") else None)


def observed_from_live(service: dict, *, revision: Optional[dict] = None) -> dict:
    """Keyword arguments for `cloudrun.build_cloudrun_service`'s 1.8.0 read-back fields: `service`,
    `revision`, `image_digest`, `env_names`, `secret_names` (both sorted NAMES, never values; `secret_names` is
    env bound to secrets — secret FILES are not on the observed record), `traffic`, `endpoint`, and `image`
    (the digest-pinned ref, when a digest is known). Absent facts are left out, never guessed. The record's
    `ingress` tier is the caller's to derive from the spec (`ingress_tier`)."""
    container = _container(service)
    env, secrets, other = _split_env(container)
    status = service.get("status") or {}
    out: dict = {
        "service": _meta(service).get("name"),
        "revision": serving_revision(service) or status.get("latestReadyRevisionName"),
        "env_names": sorted([*env, *other]),
        "secret_names": sorted(secrets),
        "traffic": _traffic(service),
        "endpoint": status.get("url"),
    }
    digest = live_digest(service, revision)
    if digest is not None:
        out["image_digest"] = digest
        out["image"] = f"{image_repo(container.get('image') or '')}@{digest}"
    return {k: v for k, v in out.items() if v is not None}


# ---- the two-way diff ----------------------------------------------------------------------------------

# (section, key, human label) for the managed scalar spec fields compared both ways.
_SCALARS = (
    ("cloud", "region", "region"),
    ("cloud", "service_account", "service account"),
    ("vpc", "connector", "vpc connector"),
    ("vpc", "egress", "vpc egress"),
    ("scaling", "min", "scaling min"),
    ("scaling", "max", "scaling max"),
    ("scaling", "concurrency", "scaling concurrency"),
    ("resources", "cpu", "cpu"),
    ("resources", "memory", "memory"),
    ("resources", "cpu_throttling", "cpu throttling"),
    ("resources", "timeout_seconds", "timeout"),
    ("access", "ingress", "ingress"),
    ("access", "public_invoker", "public invoker"),
)


def _get(config: dict, section: str, key: str) -> Any:
    return (config.get(section) or {}).get(key)


def _secret_entry(entry: Any) -> tuple:
    entry = entry or {}
    return entry.get("secret"), str(entry.get("version") or "latest")


def _diff_secret_map(label: str, a: dict, b: dict, missing_b: str, only_b: str) -> list:
    out = []
    for key in sorted(set(a) | set(b)):
        if key not in b:
            out.append(f"{label} {key} {missing_b}")
        elif key not in a:
            out.append(f"{label} {key} {only_b}")
        else:
            (sa, va), (sb, vb) = _secret_entry(a[key]), _secret_entry(b[key])
            if sa != sb:
                out.append(f"{label} {key} points at a different secret")
            elif va != vb:
                out.append(f"{label} {key} version differs")
    return out


def env_text(value: Any) -> str:
    """The TEXT a spec env value is deployed as, and compared as: a string verbatim, anything else JSON
    (`true`, `3`, `["a","b"]`) — never Python's `str()` (`True`, `['a', 'b']`), which no reader of the env
    expects. The deploy (`custodian_toolbox.tools.deploy._kv_arg`) sends this and `_diff` compares through it,
    so a non-string spec value is in sync with what was sent."""
    return value if isinstance(value, str) else json.dumps(value, separators=(",", ":"), sort_keys=True)


def _diff(a: dict, b: dict, *, missing_b: str, only_b: str, skip: frozenset = frozenset(),
          defaults: Optional[dict] = None, a_omitted_unmanaged: bool = False) -> list:
    """The key-level differences between two configs, in a fixed order. `missing_b` / `only_b` phrase a key
    present on one side only (`"missing live"` / `"live but not in spec"`). Values are compared, never
    printed. A scalar in `skip` is not compared (a side that cannot observe it). `a_omitted_unmanaged`: a
    scalar `a` (the spec) omits is UNMANAGED and not compared — the maps (env, secrets, secret files) stay
    complete either way."""
    out: list = []
    env_a, env_b = a.get("env") or {}, b.get("env") or {}
    for name in sorted(set(env_a) | set(env_b)):
        if name not in env_b:
            out.append(f"env {name} {missing_b}")
        elif name not in env_a:
            out.append(f"env {name} {only_b}")
        elif env_text(env_a[name]) != env_text(env_b[name]):
            out.append(f"env {name} differs")
    out += _diff_secret_map("secret", a.get("secrets") or {}, b.get("secrets") or {}, missing_b, only_b)
    out += _diff_secret_map("secret file", a.get("secret_files") or {}, b.get("secret_files") or {},
                            missing_b, only_b)
    for section, key, label in _SCALARS:
        if (section, key) in skip:
            continue
        va, vb = _get(a, section, key), _get(b, section, key)
        if a_omitted_unmanaged and va is None:
            continue
        if defaults and (section, key) in defaults:
            dflt = defaults[(section, key)]
            va = dflt if va is None else va
            vb = dflt if vb is None else vb
        if va is None and vb is None:
            continue
        if va is None:
            out.append(f"{label} {only_b}")
        elif vb is None:
            out.append(f"{label} {missing_b}")
        elif va != vb:
            out.append(f"{label} differs")
    return out


def diff_spec_live(config: dict, service: dict, *, iam_policy: Optional[dict] = None,
                   revision: Optional[dict] = None) -> list:
    """The TWO-WAY differences between a spec `config` and the live service over the MANAGED fields, as short
    lines naming KEYS (never values): `env FOO missing live`, `env BAR live but not in spec`, `env BAZ
    differs`, `secret X points at a different secret`, `secret file /p missing live`, `service account
    differs`, `vpc connector differs`, `timeout differs`, `ingress differs`, `image digest differs`, … An empty
    list is in sync. Unmanaged settings (`unmanaged_live`) are never an entry. Every `traffic_problems` state
    (split, pinned, a latest created revision not ready) and every `inexpressible_live` setting IS an entry,
    first.

    WHAT THE SPEC MANAGES (services V2, the rule): the maps `env`, `secrets` and `secret_files` are COMPLETE
    desired state — a live name the spec does not hold is a line. A SCALAR the spec omits (vpc, scaling,
    resources, ingress, the public invoker) is UNMANAGED: neither sent by the deploy nor compared here. A
    scalar the spec STATES is compared, with Cloud Run's documented default standing in for a live omission
    (`LIVE_DEFAULTS`: a spec stating `cpu_throttling: true` is in sync with a live service carrying no
    throttling annotation).

    THE INVOKER FAILS CLOSED. A spec that states `access.public_invoker` with no IAM policy read gives the line
    `public invoker unknown live: IAM policy unreadable` — an unread policy is not a match.

    Not compared: the GCP project (the describe carries only its number; the caller read the service FROM the
    spec's project). A codebook-sourced spec's image is not compared (the spec names a codebook, not a digest;
    the deploy's read-back holds it to the digest it built)."""
    live = _live_view(service, project=None, iam_policy=iam_policy)
    skip = set()
    out = list(traffic_problems(service)) + inexpressible_live(service)
    if iam_policy is None:
        skip.add(("access", "public_invoker"))
        if _get(config, "access", "public_invoker") is not None:
            out.append("public invoker unknown live: IAM policy unreadable")
    out += _diff(config, live, missing_b="missing live", only_b="live but not in spec", skip=frozenset(skip),
                 defaults=LIVE_DEFAULTS, a_omitted_unmanaged=True)
    if config.get("image") is not None:
        want, got = _digest_of(config["image"]), live_digest(service, revision)
        if got is None:
            out.append("image digest unknown live (no digest for the serving revision)")
        elif want != got:
            out.append("image digest differs")
    return out


def diff_spec_configs(old: dict, new: dict) -> list:
    """The key-level differences between two spec configs (a proposed change against the current spec): `env
    FOO added`, `env FOO removed`, `env FOO changed`, `secret X points at a different secret`, … — keys only,
    never a value. Also names a changed project and a changed code source."""
    out = _diff(old, new, missing_b="removed", only_b="added")
    if _get(old, "cloud", "project") != _get(new, "cloud", "project"):
        out.append("project changed")
    if any(old.get(k) != new.get(k) for k in ("codebook", "build", "image")):
        out.append("code source changed")
    return [line.replace(" differs", " changed") for line in out]
