"""System services under `/system/services/<service>`, each with its code book (actants-and-invites design §9, Q8, Q23; PR I).

A SYSTEM SERVICE is one the deployment itself runs for the archive, as the deployment's own manifest lists it (arann's
`installed.json`), never one deployed from a person's code book. An operator's deployment (a `cloudrun_service` record
in the inventory) is never one: nothing here reads the inventory's deployments to find them.

    /system/services/<service>           the system service's namespace (the custodian seated as its admin)
    /system/services/<service>/code      its code book: everything the build needs, and SYSTEM_RELEASE.json naming the release

THE ORDER (Q23, the chicken and egg). The first install deploys straight from the checkout: the chain, the books and the
services that write them do not exist yet. Right after it, `/system/` is POPULATED: each system service gets its
namespace and code book, and the release just deployed is filed as the first version. Adopting an existing archive's
running services is the same step. Both are a DRY RUN first (`plan_populate`, with a `plan_digest`), then the person's
word (`apply` carries the digest and is refused if the plan moved). Adoption redeploys nothing.

FROM THE RECORDED COMMIT, NEVER THE WORKING TREE. A release is read out of git's object store at the commit the service
was deployed from (`release_from_commit`): `git ls-tree` and `git cat-file`, never a file on disk. A checkout with
uncommitted changes is refused anyway (`refuse_dirty`): what is filed must be what a clean checkout of the tag holds.

WHAT ONE CODE BOOK HOLDS (`CATALOG`, read from how each is built today): the service's own directory, the shared packages
its build pulls in, the build recipe, and the manifest (release tag, commit, the commit's tree id, the file set's id).

  index   App Engine. `arann/gcpbuild.py` assembles it: `services/index` and `services/content` flat beside app.yaml, the
          hash-pinned mnem-core wheel unpacked, requirements-appengine.txt as requirements.txt. NOT self-contained, so
          `content`, the wheel and its pin, and the assembler itself are filed with it.
  media   Cloud Run. `gcloud builds submit vendor/mnem-media-server` (arann/gcprender.py): the folder IS the build
          context, so it is filed alone.

WHETHER WHAT RUNS MATCHES (`compare_running`): "matches", "differs" or "cannot tell", never a guess. The media server is
tagged by the tree of its folder (`arann upgrade`'s `:<tree12>`); the index's App Engine version is named by the digest
of the folder `assemble` builds (`a<digest>`), which arann can compute only when the recorded commit is the checkout's
clean HEAD; otherwise "cannot tell".
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any, Callable, Iterable, Optional

SYSTEM_ROOT = "/system/services"
MANIFEST_PATH = "SYSTEM_RELEASE.json"
MANIFEST_TYPE = "system_service_release"
MANIFEST_SCHEMA = 1

MATCHES, DIFFERS, CANNOT_TELL = "matches", "differs", "cannot tell"

Git = Callable[[list], "tuple[int, str]"]          # git argv (without "git") -> (rc, stdout)

CATALOG: dict = {
    "index": {
        "platform": "app_engine",
        "service_dir": "services/index",
        "shared": ["services/content", "services/_wheels/mnem-core.txt", "{mnem_core_wheel}",
                   "services/arann/arann/gcpbuild.py"],
        "recipe": {"kind": "app_engine_flat", "assembler": "services/arann/arann/gcpbuild.py:assemble",
                   "app_yaml": "services/index/deploy/app.yaml",
                   "requirements": "services/index/deploy/requirements-appengine.txt",
                   "packages": ["services/index/index", "services/content/content"],
                   "vendor_wheel": "services/_wheels/mnem-core.txt"},
    },
    "media": {
        "platform": "cloud_run",
        "service_dir": "vendor/mnem-media-server",
        "shared": [],
        "recipe": {"kind": "cloud_build", "context": "vendor/mnem-media-server",
                   "image_tag": "the context folder's git tree id, first 12"},
    },
}

_SERVICE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


class SystemServiceRefused(ValueError):
    """The step cannot run as asked; nothing was written. The message says why. `step`, when set, is the one request
    that unblocks it (a dict: what to file and who approves it)."""

    def __init__(self, message: str, step: Optional[dict] = None):
        super().__init__(message)
        self.step = step


LEGACY_ROOT = "/system"


def root_step() -> dict:
    """The routed step when `/system/services` does not exist: the founding makes `/system` and `/directory` only, so
    this namespace is made once per archive, by a `create_namespace` request that the person approves (never auto)."""
    return {"step": "create_namespace", "path": SYSTEM_ROOT, "parent": LEGACY_ROOT, "admin": "the custodian",
            "approval": "the person's, in the custodian console (a human-approved request, never filed automatically)"}


def missing_root_refusal() -> "SystemServiceRefused":
    return SystemServiceRefused(
        f"{SYSTEM_ROOT} is not a namespace in this ledger, and the founding makes only {LEGACY_ROOT} and /directory. "
        f"Next step: create {SYSTEM_ROOT} first (a `create_namespace` request for {SYSTEM_ROOT} under {LEGACY_ROOT}, "
        f"which the person approves in the custodian console); then plan the populate again. Nothing was written",
        step=root_step())


def system_path(service: str) -> str:
    if not (isinstance(service, str) and _SERVICE.match(service)):
        raise SystemServiceRefused(f"{service!r} is not a system service name")
    return f"{SYSTEM_ROOT}/{service}"


def request_uuid(scope: str, what: str, service: str) -> str:
    """One service, one act: re-running an interrupted populate adopts what the first run made."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"mnem-system-services:{scope}:{what}:{service}"))


def digest_of(view: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(view, sort_keys=True, separators=(",", ":"),
                                                 default=str).encode()).hexdigest()


# ---- git: the recorded commit, never the working tree ----------------------------------------------------------

def _git(git: Git, argv: list, what: str) -> str:
    rc, out = git(list(argv))
    if rc != 0:
        raise SystemServiceRefused(f"git could not read {what}: {(str(out).strip().splitlines() or ['exit'])[-1]}; "
                                   f"nothing was written")
    return str(out)


def refuse_dirty(git: Git) -> None:
    """A checkout with uncommitted (or untracked, unignored) changes is refused: what is filed must be the release."""
    out = _git(git, ["status", "--porcelain"], "the checkout's state")
    if out.strip():
        raise SystemServiceRefused("this checkout has uncommitted changes; set them aside first (a release is filed "
                                   "only from a clean checkout, from its recorded commit). Nothing was written")


def _wheel_path(git: Git, commit: str) -> str:
    pin = _git(git, ["show", f"{commit}:services/_wheels/mnem-core.txt"], "the mnem-core pin at the commit")
    m = re.search(r"^mnem-core==([^\s]+)\s", pin, re.M)
    if not m:
        raise SystemServiceRefused("services/_wheels/mnem-core.txt at the commit has no `mnem-core==X` pin")
    return f"services/_wheels/mnem_core-{m.group(1)}-py3-none-any.whl"


def release_paths(git: Git, service: str, commit: str) -> list:
    """The paths one service's code book holds at `commit`: its directory, then its shared packages."""
    entry = CATALOG.get(service)
    if entry is None:
        raise SystemServiceRefused(f"{service!r} is not in the system service catalog ({', '.join(sorted(CATALOG))})")
    out = [entry["service_dir"]]
    for p in entry["shared"]:
        out.append(_wheel_path(git, commit) if p == "{mnem_core_wheel}" else p)
    return out


def _ls(git: Git, commit: str, paths: list) -> list:
    """`[(path, blob sha, mode)]` for every file under `paths` at `commit`, sorted. A path missing is refused."""
    files = []
    for p in paths:
        out = _git(git, ["ls-tree", "-r", "-z", "--full-tree", commit, "--", p], f"{p} at {commit[:12]}")
        got = [e for e in out.split("\0") if e]
        if not got:
            raise SystemServiceRefused(f"{p} is not in commit {commit[:12]}; the release cannot be filed")
        for e in got:
            meta, path = e.split("\t", 1)
            mode, kind, sha = meta.split()
            if kind == "blob":
                files.append((path, sha, mode))
    return sorted(set(files))


def release_from_commit(git: Git, service: str, *, commit: str, tag: Optional[str], version: Optional[str]) -> dict:
    """The manifest of `service`'s release at the RECORDED `commit`, read from git objects only."""
    if not (isinstance(commit, str) and _SHA.match(commit)):
        raise SystemServiceRefused(f"{service}: no recorded commit ({commit!r}); the service's install record must "
                                   f"name the full commit it was deployed from")
    full = _git(git, ["rev-parse", "--verify", f"{commit}^{{commit}}"], f"commit {commit[:12]}").strip()
    tree = _git(git, ["rev-parse", f"{full}^{{tree}}"], f"the tree of {full[:12]}").strip()
    paths = release_paths(git, service, full)
    files = _ls(git, full, paths)
    trees = {p: _git(git, ["rev-parse", f"{full}:{p}"], f"{p} at {full[:12]}").strip() for p in paths}
    entry = CATALOG[service]
    return {"$type": MANIFEST_TYPE, "schema": MANIFEST_SCHEMA, "service": service, "platform": entry["platform"],
            "release_tag": tag, "version": version, "commit": full, "tree": tree, "paths": trees,
            "service_dir": entry["service_dir"], "shared": paths[1:], "recipe": entry["recipe"],
            "files": len(files), "content_id": digest_of([[p, s, m] for p, s, m in files]),
            # the same file set without modes: what a deploy re-derives from the CLONED head (a clone's exec bits
            # are the one thing a code book is not trusted to carry), `tree_matches`
            "blobs_id": digest_of([[p, s] for p, s, _m in files])}


def release_files(git: Git, manifest: dict) -> list:
    """`[{"path", "data"}]`: every file of the release, read from git objects at the manifest's commit, then the
    manifest itself. The file set is re-derived and must equal the manifest's `content_id` (a moved ref refuses)."""
    commit = manifest["commit"]
    files = _ls(git, commit, [manifest["service_dir"], *manifest["shared"]])
    if digest_of([[p, s, m] for p, s, m in files]) != manifest.get("content_id"):
        raise SystemServiceRefused(f"{manifest['service']}: the files at {commit[:12]} are not the ones the plan "
                                   f"named; nothing was written")
    out = []
    for path, sha, _mode in files:
        rc, data = git(["cat-file", "blob", sha])
        if rc != 0:
            raise SystemServiceRefused(f"git could not read {path} at {commit[:12]}; nothing was written")
        out.append({"path": path, "data": data if isinstance(data, bytes) else str(data).encode()})
    out.append({"path": MANIFEST_PATH, "data": (json.dumps(manifest, sort_keys=True, indent=1) + "\n").encode()})
    return out


# ---- what runs, against what the commit builds -----------------------------------------------------------------

def expected_running(service: str, manifest: dict, *, index_version: Optional[str] = None) -> Optional[str]:
    """What the running service would carry if it runs this release: media's image tag (its folder's tree, 12), the
    index's App Engine version id (only when arann could compute it; None = cannot tell)."""
    if service == "media":
        t = (manifest.get("paths") or {}).get("vendor/mnem-media-server")
        return t[:12] if t else None
    if service == "index":
        return index_version or None
    return None


def compare_running(service: str, running: Optional[str], expected: Optional[str]) -> str:
    """`running` is the image ref (media) or serving version id (index) read from GCP; None = it could not be read."""
    if not running or not expected:
        return CANNOT_TELL
    if service == "media":
        ref = running.split("@", 1)[0]
        tag = ref.rsplit(":", 1)[1] if ":" in ref.rsplit("/", 1)[-1] else None
        if tag is None:
            return CANNOT_TELL                     # a digest-only image says nothing of the tree it came from
        return MATCHES if tag == expected else DIFFERS
    return MATCHES if running == expected else DIFFERS


# ---- the plan ---------------------------------------------------------------------------------------------------

def _row_state(service: str, state: Optional[dict], manifest: dict) -> tuple:
    """`(status, steps)` for one service from what the ledger holds for `/system/services/<service>`."""
    path = system_path(service)
    steps = []
    state = state or {}
    if not state.get("namespace"):
        steps.append({"step": "create_namespace", "path": path, "admin": "the custodian (as for every namespace)"})
    if not state.get("code_book"):
        steps.append({"step": "create_code_book", "namespace": path, "purpose": "code"})
    head = state.get("head")
    if head:
        if head.get("commit") == manifest["commit"] and head.get("content_id") == manifest["content_id"]:
            return "already populated", []
        return "populated with another release", []
    steps.append({"step": "file_first_version", "book": f"{path}/code", "release_tag": manifest.get("release_tag"),
                  "commit": manifest["commit"], "tree": manifest["tree"], "files": manifest["files"],
                  "content_id": manifest["content_id"]})
    return "to populate", steps


def plan_populate(*, entries: dict, manifests: dict, running: dict, state: dict,
                  placements: Optional[dict] = None) -> dict:
    """The dry run. `entries` is the deployment's install record (`{name: entry}`); `manifests[name]` the release read
    from the entry's recorded commit; `running[name]` the comparison (`{status, running, expected}`); `state` the
    toolbox's `system_services_state` answer; `placements[name]` where the service runs (`{project, service,
    region?}`, filed beside the release so `deploy_service` can refuse any other deploy there; None when not
    recorded). Writes nothing. Every field the apply depends on is under the digest, the placement included: a
    placement that changes after the dry run changes the digest the person said yes to."""
    legacy = sorted(n for n, r in (state.get("services") or {}).items() if (r or {}).get("legacy"))
    wanted = [n for n in legacy if n in entries]
    if wanted:
        raise SystemServiceRefused(
            f"{', '.join(wanted)} already live under the old layout ({LEGACY_ROOT}/<service>); this archive keeps its "
            f"layout as it is. Ask the person before anything is filed under {SYSTEM_ROOT}. Nothing was written")
    if not state.get("system"):
        raise missing_root_refusal()
    rows, skipped = [], []
    for name in sorted(entries):
        e = entries[name]
        if name not in CATALOG:
            skipped.append({"service": name, "where": e.get("where"),
                            "why": ("runs from the checkout (a local service restarts from it, §9); not code-booked "
                                    "by this step" if e.get("where") == "local" else
                                    "not an Archivist-built system service (a binary, or the console from mnem-cloud)")})
            continue
        if e.get("source") != "archivist" or e.get("where") not in ("appengine", "cloudrun"):
            skipped.append({"service": name, "where": e.get("where"), "why": "not deployed to GCP from the Archivist"})
            continue
        m = manifests[name]
        status, steps = _row_state(name, (state.get("services") or {}).get(name), m)
        cmp_ = running.get(name) or {"status": CANNOT_TELL}
        rows.append({"service": name, "where": e.get("where"), "namespace": system_path(name),
                     "code_book": f"{system_path(name)}/code", "status": status, "steps": steps,
                     "release": {k: m.get(k) for k in ("release_tag", "version", "commit", "tree", "content_id",
                                                       "files", "service_dir", "shared")},
                     "running": cmp_,
                     "placement": (placements or {}).get(name),
                     "record": {"installed.json": {"detail.code_book": "the new book's uuid",
                                                   "detail.code_channel": "its channel",
                                                   "detail.code_root": "the root the first version anchors",
                                                   "detail.head_deployed": cmp_.get("status") == MATCHES}},
                     "redeploys": False})
    plan = {"services": rows, "not_code_booked": skipped,
            "note": "adoption files what runs and redeploys nothing; a service that 'differs' is shown so, and the "
                    "person decides whether to file it anyway or redeploy first"}
    return {"plan": plan, "plan_digest": digest_of(plan)}


def to_apply(planned: dict, *, include_differs: bool = False) -> list:
    """The rows an apply acts on: those still to populate. A row whose running service DIFFERS is filed only when the
    person said so (`include_differs`); otherwise it is left, and says why."""
    out = []
    for r in planned["plan"]["services"]:
        if r["status"] != "to populate":
            continue
        if r["running"].get("status") == DIFFERS and not include_differs:
            continue
        out.append(r)
    return out


# ---- the code book's state, read from the ledger ---------------------------------------------------------------

def _ch(v: Any) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def system_state(*, namespaces: Iterable[dict], books: Iterable[dict],
                 head_of: Callable[[str, int], Optional[dict]], only: Optional[str] = None) -> dict:
    """`{system: {...}|None, services: {name: {namespace, namespace_channel, code_book, code_channel, head}}}` from the
    ledger's active registrations: only namespaces directly under `/system`, and only code books registered in them.
    `head_of(book, channel)` reads the head's SYSTEM_RELEASE.json (None: an empty book). Writes nothing."""
    active = [n for n in namespaces if (n.get("status") or "active") == "active"]
    sysns = [n for n in active if n.get("path") == SYSTEM_ROOT]
    out: dict = {"system": ({"path": SYSTEM_ROOT, "channel_id": _ch(sysns[0].get("channel_id"))} if len(sysns) == 1
                            else None), "services": {}}
    code = [b for b in books if (b.get("status") or "active") == "active"
            and (b.get("role") == "repo" or b.get("purpose") == "code")]
    # the OLD layout, `/system/<service>` (an archive populated before the move): still seen, so the deploy guard holds
    # there as it did; never populated into by this layout's steps (`legacy` rows are kept as they are)
    seen = [(str(n.get("path") or ""), n, False) for n in active]
    for path, n, _ in sorted(seen, key=lambda t: t[0].startswith(SYSTEM_ROOT + "/"), reverse=True):
        legacy = False
        if path.startswith(SYSTEM_ROOT + "/") and "/" not in path[len(SYSTEM_ROOT) + 1:]:
            name = path[len(SYSTEM_ROOT) + 1:]
        elif (path.startswith(LEGACY_ROOT + "/") and "/" not in path[len(LEGACY_ROOT) + 1:]
              and path != SYSTEM_ROOT):
            name, legacy = path[len(LEGACY_ROOT) + 1:], True
        else:
            continue
        if name in out["services"]:
            continue                                   # the new layout wins where both exist
        if only is not None and name != only:
            continue                                   # a deploy reads its own service's head, no other
        ch = _ch(n.get("channel_id"))
        held = [b for b in code if ch is not None and _ch(b.get("namespace_channel")) == ch]
        row = {"namespace": path, "namespace_channel": ch, "code_book": None, "code_channel": None, "head": None}
        if legacy:
            row["legacy"] = True
        if len(held) == 1:
            row.update(code_book=held[0].get("book_uuid"), code_channel=_ch(held[0].get("channel_id")))
            row["head"] = head_of(row["code_book"], row["code_channel"])
        elif len(held) > 1:
            row["note"] = f"{len(held)} code books in {path}: resolve by hand"
        out["services"][name] = row
    return out


def populated(state: dict, service: str) -> Optional[dict]:
    """The `/system/services/<service>` row when the service is POPULATED (its code book has a head), else None. The head check
    of a deploy applies only to a populated service."""
    row = (state.get("services") or {}).get(service)
    return row if row and row.get("code_book") and row.get("head") else None


# ---- THE HEAD CHECK: one function, for the toolbox's deploy_service and arann's converge alike (PR I2) ------------

def refuse_unless_head(state: dict, *, service: str, code_book: Optional[str], expected_root: Optional[str],
                       content_id: Optional[str] = None) -> Optional[str]:
    """The refusal (a sentence) for deploying `service` from anything but its code book's head, or None.

    Applies ONLY to a POPULATED service; a not-yet-populated one deploys as today (None). Refused: another code book
    (or none: a checkout), a root that is not the head, and, when `content_id` is given, a head that does not hold
    that release. THE ONE COPY: `tools/deploy.py`'s `deploy_service` and arann's `Converge` both call this."""
    row = populated(state, service)
    if row is None:
        return None
    root = row["head"].get("root_kuri")
    if code_book != row["code_book"]:
        return (f"{service} is a populated system service: it deploys only from {row['namespace']}/code "
                f"({row['code_book']}), not from {code_book or 'a checkout'}. Refused; nothing was deployed")
    if not expected_root or str(expected_root).strip() != root:
        return (f"{service} deploys only its code book's head ({root}); {expected_root or 'no root'} was asked. "
                f"Refused; nothing was deployed")
    if content_id is not None and row["head"].get("content_id") != content_id:
        return (f"{service}: the head {root} holds {row['head'].get('content_id') or 'no release manifest'}, not the "
                f"release {content_id}. Refused; nothing was deployed")
    return None


# ---- WHERE a system service runs, filed beside its release (the deploy check's second key) --------------------------

_PROJECT = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_REGION = re.compile(r"^[a-z]+-[a-z]+[0-9]+$")


def check_placement(service: str, placement: Any) -> Optional[dict]:
    """`{project, service, region?}` (where arann runs `service`), checked, or None when none is given (a code book
    filed before placements were recorded has none). Filed in SYSTEM_RELEASE.json beside the release; it is not part of
    the release (`content_id`), so the release a plan showed is compared without it."""
    if placement is None:
        return None
    if not isinstance(placement, dict) or set(placement) - {"project", "service", "region"}:
        raise SystemServiceRefused(f"{service}: placement must be {{project, service, region?}}, not {placement!r}")
    project, name, region = placement.get("project"), placement.get("service"), placement.get("region") or None
    if not (isinstance(project, str) and _PROJECT.match(project)):
        raise SystemServiceRefused(f"{service}: placement project {project!r} is not a GCP project id")
    if not (isinstance(name, str) and _SERVICE.match(name)):
        raise SystemServiceRefused(f"{service}: placement service {name!r} is not a service name")
    if region is not None and not (isinstance(region, str) and _REGION.match(region)):
        raise SystemServiceRefused(f"{service}: placement region {region!r} is not a GCP region")
    return {"project": project, "service": name, **({"region": region} if region else {})}


def refuse_by_placement(state: dict, *, project: Optional[str], region: Optional[str], service: str,
                        code_book: Optional[str]) -> Optional[str]:
    """The refusal for a deploy whose TARGET is where a populated system service runs (its filed placement: project,
    service name and, when both say one, region), from anything but that service's own code book; or None. A deploy
    from the service's own code book is `refuse_unless_head`'s to judge.

    `project` is the target's project as the deploy will use it (the request's, else its spec's). A target with NO
    project cannot be told apart from the placement (it would land in whatever project gcloud resolves), so a target
    named like a placed system service with no project FAILS CLOSED rather than skip the check."""
    for name, row in (state.get("services") or {}).items():
        pl = ((row or {}).get("head") or {}).get("placement")
        if not (populated(state, name) and isinstance(pl, dict)):
            continue
        if pl.get("service") != service:
            continue
        if not project and code_book != row["code_book"]:
            return (f"{service} names no project (neither the request nor a spec gives one), and a system service "
                    f"{name} runs as {service} in {pl.get('project')}: the deploy cannot be told apart from it. "
                    f"Refused; name the project. Nothing was deployed")
        if pl.get("project") != project:
            continue
        if pl.get("region") and region and pl["region"] != region:
            continue
        if code_book == row["code_book"]:
            return None
        return (f"{service} in {project}{' (' + region + ')' if region else ''} is where the system service {name} "
                f"runs: it deploys only from {row['namespace']}/code's head (`arann upgrade`), not from "
                f"{code_book or 'an image or a checkout'}. Refused; nothing was deployed")
    return None


def system_service_of_book(state: dict, code_book: Optional[str]) -> Optional[str]:
    """The system service whose code book `code_book` is, or None (a deploy that is not of a system service)."""
    for name, row in (state.get("services") or {}).items():
        if code_book and row.get("code_book") == code_book:
            return name
    return None


def _blob_sha(data: bytes, width: int) -> str:
    h = hashlib.sha256() if width == 64 else hashlib.sha1()  # noqa: S324 — git's own object id, not a security hash
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def tree_matches(root_dir: Any, manifest: dict) -> Optional[str]:
    """Does the CLONED tree at `root_dir` hold exactly the release `manifest` names? None if it does, else the refusal.

    Re-derived from the files on disk (git's blob id of each file under the service dir and the shared paths), so a
    build reads a tree that was checked, not a manifest's word for it. Anything extra or missing under those paths
    refuses; a manifest that does not match its own head (SYSTEM_RELEASE.json in the tree) refuses."""
    import os  # noqa: PLC0415
    base = os.fspath(root_dir)
    try:
        with open(os.path.join(base, MANIFEST_PATH), encoding="utf-8") as f:
            filed = json.load(f)
    except (OSError, ValueError):
        return f"the cloned head has no readable {MANIFEST_PATH}; refused, nothing was built"
    if {k: filed.get(k) for k in ("commit", "content_id")} != {k: manifest.get(k) for k in ("commit", "content_id")}:
        return (f"the cloned head's {MANIFEST_PATH} names {str(filed.get('commit'))[:12]}, not the release "
                f"{str(manifest.get('commit'))[:12]}; refused, nothing was built")
    width = len(str(manifest.get("commit") or ""))
    rows = []
    for top in [manifest["service_dir"], *manifest.get("shared", [])]:
        full = os.path.join(base, top)
        if os.path.isfile(full):
            walk = [(os.path.dirname(full), [], [os.path.basename(full)])]
        elif os.path.isdir(full):
            walk = os.walk(full)
        else:
            return f"{top} is not in the cloned head; refused, nothing was built"
        if os.path.islink(full):
            return f"{top} is a symlink in the cloned head; refused, nothing was built"
        for d, dirs, names in walk:
            for n in [*dirs, *names]:
                if os.path.islink(os.path.join(d, n)):     # a build (copytree, Cloud Build) would follow it
                    return (f"{os.path.relpath(os.path.join(d, n), base)} is a symlink in the cloned head; refused, "
                            f"nothing was built")
            for n in names:
                p = os.path.join(d, n)
                with open(p, "rb") as f:
                    data = f.read()
                rows.append([os.path.relpath(p, base).replace(os.sep, "/"), _blob_sha(data, width)])
    rows.sort()
    if manifest.get("blobs_id"):
        ok = digest_of(rows) == manifest["blobs_id"]
    else:                                   # a book filed before blobs_id: modes from the clone's exec bits
        ok = digest_of([[p, s, "100755" if os.access(os.path.join(base, p), os.X_OK) else "100644"]
                        for p, s in rows]) == manifest.get("content_id")
    if not ok:
        return (f"the cloned head's files are not the release {manifest.get('content_id')} ({len(rows)} files "
                f"re-derived); refused, nothing was built")
    return None
