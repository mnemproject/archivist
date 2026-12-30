"""What `gcpapply` needs to run `gcptenant`'s plan: the values that go over stdin, and the build folders (A4).

Kept beside the engine, not in it: `gcpapply` runs items, resumes and records them; this module only answers "what
goes into this secret" and "what is in this image".

  custody secrets     `custody.send`: only for a one-key archive, only the recorded keys, never the root words
  the intake's token  random, made here in memory and sent once; an existing one is kept
  the native date     the founding record's own, sent once; a different one already there is refused
"""
from __future__ import annotations

import json
import re
import secrets as _secrets
import shutil
from pathlib import Path
from typing import Callable

from custodian_toolbox import gcp_secret_checks as sc

from . import custody, gcptenant
from .manifest import REPO_ROOT

SKIP = ("__pycache__", ".venv", "tests", ".pytest_cache", ".ruff_cache", "build", "dist", "*.egg-info", "deploy",
        "*.pyc", ".DS_Store")
DOCKERFILES = {"intake": "intake/Dockerfile", "processor": "autoapprover/Dockerfile"}


class TenantError(RuntimeError):
    """A service cannot be installed as asked; the message says why. Nothing was sent."""


def _native_since(data: Path) -> bytes:
    since = str(custody._record(data).get("pq_native_since") or "")
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT[0-9:.]+(Z|[+-]\d\d:\d\d)", since):
        raise TenantError("this archive's record does not say when its custodian was made post-quantum; nothing was sent")
    return since.encode()


def _held(run: Callable, project: str, secret: str) -> "tuple[bool, str | None]":
    """(whether the secret has any version, its newest value or None when it cannot be read)."""
    rc, out = run(["gcloud", "secrets", "versions", "list", secret, "--filter=-state:DESTROYED",
                   "--format=value(name)", "--project", project])
    if rc != 0:
        raise TenantError(f"cannot list {secret}'s versions, so nothing was sent")
    if not out.strip():
        return False, None
    rc, held = run(["gcloud", "secrets", "versions", "access", "latest", f"--secret={secret}", "--project", project])
    return True, held if rc == 0 else None


def send_secret(item, *, data: Path, project: str, run: Callable, run_stdin: Callable) -> dict:
    """Send the value of one of `gcptenant`'s secret items, once. Returns {"secret", "version", "fingerprint"}."""
    from .gcpkeys import planned_readers
    name = gcptenant.SECRET_ITEMS.get(item.id)
    if name is None:
        raise TenantError(f"{item.id} is not a secret this plan sends")
    planned = planned_readers(item)
    suffix = f"@{project}.iam.gserviceaccount.com"
    if planned != {f"serviceAccount:{r}{suffix}" for r in gcptenant.READERS[name]}:
        raise TenantError(f"the plan lets others read {name} than it should; nothing was sent")
    try:
        if name in custody.KINDS:
            return custody.send(name, data=data, project=project, secret=name, planned=planned, run=run,
                                run_stdin=run_stdin)
        custody._record(Path(data))                          # a one-key archive, or refused
        sc.refuse_project_wide_readers(run, project)
        sc.refuse_foreign_readers(run, project, name, planned)
    except sc.SecretCheckError as e:
        raise TenantError(str(e)) from None
    there, held = _held(run, project, name)
    if name == gcptenant.INTAKE_TOKEN:
        if there:
            if held is None or not re.fullmatch(r"[0-9a-f]{64}", held.strip()):
                raise TenantError(f"{name} holds a version that is not a token arann made; look at it first. "
                                  f"Nothing was sent")
            return {"secret": name, "version": "already there", "fingerprint": sc.fingerprint(held.strip().encode())}
        value = _secrets.token_hex(32).encode()
    else:
        value = _native_since(Path(data))
        if there:
            if held is None or held.strip().encode() != value:
                raise TenantError(f"{name} already holds another date than this archive's record; nothing was sent")
            return {"secret": name, "version": "already there", "fingerprint": sc.fingerprint(value)}
    rc, out = run_stdin(["gcloud", "secrets", "versions", "add", name, "--data-file", "-", "--project", project], value)
    if rc != 0:
        raise TenantError(f"gcloud refused the new version of {name} (exit {rc})")
    got = re.search(r"Created version \[(\d+)\]", out)
    return {"secret": name, "version": got.group(1) if got else None, "fingerprint": sc.fingerprint(value)}


def build_stamp(service: str, root: Path = REPO_ROOT) -> dict:
    """What `/version` answers in the image: release, commit and mnem-core. Never this machine's folder name."""
    from .installed import build_record
    rec = build_record(service, root=root)
    rec.pop("root", None)
    return rec


def stage(service: str, out: Path, *, root: Path = REPO_ROOT) -> Path:
    """The build folder of one service: its packages from this release, the pinned wheels, its Dockerfile, and
    BUILD.json (what /version answers). Made afresh each time; no build time is written, so the same code gives the
    same folder and the same image name."""
    if service not in DOCKERFILES:
        raise TenantError(f"{service} is not built as an image")
    src, dest = Path(root) / "services", Path(out) / service
    if dest.is_symlink():
        raise TenantError(f"{dest} is a link; refusing to build from it")
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    for pkg in (*gcptenant.CONTEXTS[service], "_wheels"):
        if not (src / pkg).is_dir():
            raise TenantError(f"this Archivist lacks services/{pkg}, so {service} cannot be built; download it again")
        shutil.copytree(src / pkg, dest / pkg, ignore=shutil.ignore_patterns(*SKIP))
    shutil.copyfile(src / DOCKERFILES[service], dest / "Dockerfile")
    (dest / "content" / "content" / "BUILD.json").write_text(
        json.dumps(build_stamp(service, Path(root)), indent=2, sort_keys=True) + "\n")
    return dest


def service_url(run: Callable, project: str, region: str, service: str) -> str:
    rc, out = run(["gcloud", "run", "services", "describe", service, "--region", region, "--project", project,
                   "--format=value(status.url)"])
    url = (out.strip().splitlines() or [""])[-1].strip() if rc == 0 else ""
    if not re.fullmatch(r"https://[a-z0-9-]+(\.[a-z0-9-]+)*\.run\.app", url):
        raise TenantError(f"cannot read the address of {service}; is it deployed?")
    return url


def node_ip(run: Callable, placement: dict) -> str:
    """The chain node's private address, read from the project (it is not in any record)."""
    rc, out = run(["gcloud", "compute", "instances", "describe", placement["node"], "--zone", placement["zone"],
                   "--project", placement["project"], "--format=value(networkInterfaces[0].networkIP)"])
    ip = out.strip() if rc == 0 else ""
    if not re.fullmatch(r"10(\.\d{1,3}){3}", ip):
        raise TenantError("cannot read the chain node's private address; is the node running?")
    return ip


def plan(data: Path, settings, *, run: Callable, keeper: bool = False):
    """The services plan of a founded one-key archive, from its own records and the node's address."""
    from . import found, gcpplace
    data = Path(data)
    placement, founding = gcpplace.read(data), found.Places(data).record()
    if not placement or not founding:
        raise TenantError("install the chain node, store and index and found the archive first; then its services")
    if (placement["project"], placement["region"]) != (settings.project, settings.region):
        raise TenantError(f"this archive is in {placement['project']} ({placement['region']}), not "
                          f"{settings.project} ({settings.region})")
    facts = gcptenant.Facts.read(founding, placement, node_ip=node_ip(run, placement))
    return gcptenant.render_services(founding["deployment"], settings, facts, keeper=keeper)
