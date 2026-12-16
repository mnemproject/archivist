"""Where the parts of a deployment run once some of it is on GCP (A7.5, docs/arann-gcp-build-plan.md §1.2).

`arann apply` records, when an apply finishes, what it put on GCP: `$data/gcp/placement.json` (names only).
From then on every load of the deployment (`cli.open_manifest`, so `arann up`, every unit's `arann launch`,
`arann env`) sees the deployment as it IS, through `overlay(manifest, placement)`:

  - each part on GCP is `where: gcp`, so it is not started here;
  - the parts that stay here are pointed at GCP instead of the emulators:
      chain on GCP        a supervised `gcp-tunnel` service holds the chain's RPC port on this machine
                          (`gcloud compute start-iap-tunnel`, your own login), and everything that
                          depended on `chain` depends on the tunnel instead;
      object store        the local bucket name becomes the GCP bucket, and the storage emulator and the
                          throwaway local signer are dropped (your own login reads the bucket);
      Datastore           the Datastore emulator is dropped and the project is the GCP project; the
                          namespace stays the deployment's;
      index               the local index URL becomes the public App Engine URL;
      media               a supervised `gcp-media-proxy` holds the media port here
                          (`gcloud run services proxy`, your own login), as the media server is private.

The record never holds a key. Removing it (or `arann retire --side gcp`, A7.7) returns the deployment to its
manifest as written.
"""
from __future__ import annotations

import dataclasses
import json
import re
import shutil
from pathlib import Path
from typing import Optional

from .gcprender import GcpPlan, names
from .manifest import Health, Manifest, Service

FORMAT = "arann-gcp-placement/1"
RECORD = Path("gcp") / "placement.json"
#: the content plane goes to GCP WHOLE or not at all: a local index or media server cannot sign links for a
#: GCP bucket with a person's login, and a local index on GCP Datastore lacks its composite indexes
CONTENT_PLANE = ("object-store", "datastore", "index", "media")
REQUIRED = ("deployment", "project", "region", "zone", "to_gcp", "content_bucket", "node", "index_url", "gcloud")


class PlacementError(ValueError):
    """The placement record is unreadable or names something arann does not know."""


def path(data: Path) -> Path:
    return Path(data) / RECORD


def placeable(to_gcp) -> Optional[str]:
    """Why these parts cannot run as placed, or None. The content plane is whole or absent."""
    have = [p for p in CONTENT_PLANE if p in to_gcp]
    if have and len(have) != len(CONTENT_PLANE):
        missing = [p for p in CONTENT_PLANE if p not in to_gcp]
        return (f"{', '.join(have)} on GCP without {', '.join(missing)}: the bucket, Datastore, the index and the "
                f"media server go to GCP together")
    return None


def record(data: Path, plan: GcpPlan, *, account: Optional[str] = None) -> Optional[dict]:
    """Write what a finished apply put on GCP (names and places only), or return None and write nothing when
    the parts do not yet make a deployment that can run as placed (a partial content plane: the deployment
    keeps running here as written). Refuses to repoint a deployment placed in another project, or to shrink
    what is placed: undoing a placement is `arann retire --side gcp` (A7.7)."""
    if not plan.to_gcp or placeable(plan.to_gcp):
        return None
    s = plan.settings
    old = read(data)
    if old is not None:
        if old["project"] != s.project:
            raise PlacementError(f"{plan.deployment} is placed in {old['project']}; it cannot be repointed at "
                                 f"{s.project}. Retire the GCP side first (A7.7)")
        if not set(old["to_gcp"]) <= set(plan.to_gcp):
            raise PlacementError(f"{plan.deployment} has {', '.join(sorted(set(old['to_gcp']) - set(plan.to_gcp)))} "
                                 f"on GCP; an apply does not bring parts back (A7.7 does)")
    n = names(plan.deployment, s)
    body = {"format": FORMAT, "deployment": plan.deployment, "project": s.project, "region": s.region,
            "zone": s.node_zone, "to_gcp": list(plan.to_gcp), "content_bucket": n["content"],
            "node": n["node"], "index_url": f"https://index-dot-{s.project}.appspot.com",
            "gcloud": shutil.which("gcloud") or "gcloud", "account": account}
    from . import journal as jr
    jr._write_atomic(path(data), body)
    return body


def read(data: Path) -> Optional[dict]:
    p = path(data)
    if not p.exists():
        return None
    try:
        body = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise PlacementError(f"cannot read {p}: {e}") from None
    if not isinstance(body, dict) or body.get("format") != FORMAT or not isinstance(body.get("to_gcp"), list):
        raise PlacementError(f"{p} is not arann's GCP placement record")
    if not all(isinstance(x, str) for x in body["to_gcp"]):
        raise PlacementError(f"{p}: to_gcp must list part names")
    missing = [k for k in REQUIRED if not body.get(k) and k != "to_gcp"]
    if missing:
        raise PlacementError(f"{p} lacks {', '.join(missing)}")
    why = placeable(body["to_gcp"])
    if why:
        raise PlacementError(f"{p}: {why}")
    return body


def _sub(value: str, swaps: list[tuple[str, str]]) -> str:
    """Each `old` replaced only as a whole place: followed by the end, `/` or `?` (port 8067 never touches
    80670, a bucket never touches a longer bucket name)."""
    for old, new in swaps:
        value = re.sub(re.escape(old) + r"(?=$|[/?])", lambda _m: new, value)
    return value


def overlay(m: Manifest, p: dict) -> Manifest:
    """The deployment as it runs: `m` with the placement `p` applied (see the module docstring)."""
    if p.get("deployment") not in (None, m.deployment):
        raise PlacementError(f"the GCP placement record is for {p.get('deployment')!r}, not {m.deployment!r}")
    on_gcp = set(p["to_gcp"])
    known = {s.name for s in m.services}
    unknown = sorted(on_gcp - known)
    if unknown:
        raise PlacementError(f"the GCP placement names {', '.join(unknown)}, which this manifest does not have")
    why = placeable(on_gcp)
    if why:
        raise PlacementError(why)
    project, region, zone, gcloud = p["project"], p["region"], p["zone"], p["gcloud"]
    # the tunnel and proxy run as units, restarted with no terminal: they use the gcloud and the account the
    # apply used, never whatever is active when they restart
    unit_env = {"CLOUDSDK_CORE_ACCOUNT": p["account"]} if p.get("account") else {}

    swaps: list[tuple[str, str]] = []
    if "object-store" in on_gcp:
        swaps.append((f"gs://arann-{m.deployment}-content", f"gs://{p['content_bucket']}"))
    if "index" in on_gcp and "index" in known and m.service("index").ports:
        swaps.append((f"http://127.0.0.1:{m.service('index').ports[0]}", p["index_url"]))

    renamed = {}
    extra: list[Service] = []
    if "chain" in on_gcp:
        port = m.service("chain").ports[0]
        extra.append(Service(
            name="gcp-tunnel", where="local",
            process=(gcloud, "compute", "start-iap-tunnel", p["node"], "9944",
                     f"--local-host-port=127.0.0.1:{port}", "--zone", zone, "--project", project),
            env=unit_env, ports=(port,), health=Health(rpc=f"http://127.0.0.1:{port}"),
            restart_unhealthy=True))
        renamed["chain"] = "gcp-tunnel"
    if "media" in on_gcp and "media" in known and m.service("media").ports:
        port = m.service("media").ports[0]
        extra.append(Service(
            name="gcp-media-proxy", where="local",
            process=(gcloud, "run", "services", "proxy", "media", "--region", region, "--port", str(port),
                     "--project", project),
            env=unit_env, ports=(port,), health=Health(tcp=f"127.0.0.1:{port}"), restart_unhealthy=True))
        renamed["media"] = "gcp-media-proxy"

    services = []
    for s in m.services:
        if s.name in on_gcp:
            services.append(dataclasses.replace(s, where="gcp"))
            continue
        services.append(dataclasses.replace(
            s,
            env={k: _sub(v, swaps) for k, v in s.env.items()},
            process=tuple(_sub(a, swaps) for a in s.process),
            depends_on=tuple(renamed.get(d, d) for d in s.depends_on if d not in on_gcp or d in renamed)))
    services = extra + services

    exports = {k: _sub(v, swaps) for k, v in m.exports.items()}
    if "object-store" in on_gcp:   # the whole content plane (placeable): nothing here signs a link any more
        exports.pop("STORAGE_EMULATOR_HOST", None)
        exports.pop("GOOGLE_APPLICATION_CREDENTIALS", None)   # the local signer: your own login reads instead
    if "datastore" in on_gcp:
        exports.pop("DATASTORE_EMULATOR_HOST", None)
        for k in ("DATASTORE_PROJECT_ID", "DATASTORE_DATASET"):
            if k in exports:
                exports[k] = project
    if on_gcp & {"object-store", "datastore"}:
        exports["GOOGLE_CLOUD_PROJECT"] = project
    exports["ARANN_GCP_PROJECT"] = project
    if "index" in on_gcp:
        exports["ARANN_INDEX_URL"] = p["index_url"]
    return dataclasses.replace(m, services=tuple(services), exports=exports)


#: What each placed part IS on Google Cloud, for a person to see and click (the Archivist's status UI, `arann where`).
_GCP_CONSOLE = "https://console.cloud.google.com"


# what gcloud writes when the sign-in behind a tunnel or proxy has expired: restarting cannot help, the person
# signs in again (their step, in their terminal)
_SIGNIN_GONE = re.compile(r"Reauthentication failed|problem refreshing your current auth tokens|invalid_grant|"
                          r"gcloud auth login|You do not currently have an active account", re.I)


def signin_hint(log_text: str) -> Optional[str]:
    """When a gcloud unit's log shows its sign-in has expired: what the person runs, else None."""
    if not log_text or not _SIGNIN_GONE.search(log_text):
        return None
    return ("its gcloud sign-in has expired. Sign in again in your own terminal (`gcloud auth login`, and "
            "`gcloud auth application-default login` if asked), then run `arann up` for this deployment")


def cloud_view(placement: Optional[dict]) -> Optional[dict]:
    """The deployment's parts on GCP, from its placement record only (names, never a key, no gcloud call):
    `{project, region, zone, parts: [{part, kind, resource, address, console_url}], billing_url, custodian_console}`.
    `custodian_console` is where a self-host console deployed by mnem cloud's `ops/selfhost/deploy.py` answers in
    the same project (one project for both halves, Q9); a reader checks it answers before linking to it."""
    if not placement:
        return None
    from .gcprender import _PROJECT
    p, region, zone = placement["project"], placement.get("region", ""), placement.get("zone", "")
    if not _PROJECT.fullmatch(p or ""):
        # the record is re-checked here, not trusted: its names become links and an address the console probes
        return {"error": f"the placement record's project id {p!r} is not a valid GCP project id", "parts": []}
    q = f"?project={p}"
    parts = []
    on = set(placement.get("to_gcp") or [])
    if "chain" in on:
        node = placement.get("node", "")
        parts.append({"part": "chain", "kind": "Compute Engine VM", "resource": f"{node} ({zone})", "address": "",
                      "console_url": f"{_GCP_CONSOLE}/compute/instancesDetail/zones/{zone}/instances/{node}{q}"})
    if "object-store" in on:
        b = placement.get("content_bucket", "")
        parts.append({"part": "object-store", "kind": "Cloud Storage bucket", "resource": f"gs://{b}", "address": "",
                      "console_url": f"{_GCP_CONSOLE}/storage/browser/{b}{q}"})
    if "datastore" in on:
        parts.append({"part": "datastore", "kind": "Firestore in Datastore mode", "resource": "(default)", "address": "",
                      "console_url": f"{_GCP_CONSOLE}/datastore/databases{q}"})
    if "index" in on:
        parts.append({"part": "index", "kind": "App Engine service", "resource": "index",
                      "address": placement.get("index_url", ""),
                      "console_url": f"{_GCP_CONSOLE}/appengine/services{q}"})
    if "media" in on:
        parts.append({"part": "media", "kind": "Cloud Run service (private)", "resource": f"media ({region})",
                      "address": "", "console_url": f"{_GCP_CONSOLE}/run/detail/{region}/media{q}"})
    return {"project": p, "region": region, "zone": zone, "parts": parts,
            "billing_url": f"{_GCP_CONSOLE}/billing/linkedaccount{q}",
            "custodian_console": f"https://console-dot-{p}.appspot.com/"}
