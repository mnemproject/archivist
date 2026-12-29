"""`installed.json`: what each service of a deployment runs, and which release it came from (S6 U2,
docs/selfhost-mnem-cloud-plan.md §7).

One file per deployment, `<data>/installed.json` (schema `mnem-installed/v1`):

    {"schema": "mnem-installed/v1", "deployment": "home", "updated_at": "…",
     "services": {
       "index": {"where": "appengine", "source": "archivist", "version": "0.4.2", "commit": "<sha>",
                 "detail": {"project": "p", "service": "index", "version": "a1b2c3…"},
                 "at": "…", "by": "arann apply",
                 "previous": {… the entry it replaced, without its own previous …}},
       "chain": {"where": "local", "source": "binary:metarium-node", "version": "0.4.2", "commit": "<sha>",
                 "digest": "<sha256 of the binary>", …},
       "console": {"where": "appengine", "source": "console", "version": "0.4.2", "commit": "<mnem-cloud sha>",
                   "by": "deploy.py", …}}}

Every service carries the release VERSION it runs (the person: "each service should be tracked with the update
version"), the commit of its source, and for a binary its sha256. `previous` is what `arann upgrade --rollback`
returns to. Writers: `arann up` (local services), `arann apply` (the archive half on GCP), and mnem cloud's
`ops/selfhost/deploy.py` (the console half), each through `record()` here or the same file shape. A writer
records only the services it placed; the rest of the file is kept.

It holds names, versions and digests only: never a key, a secret or an address with a credential in it.
"""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Optional

from .manifest import REPO_ROOT, Manifest

SCHEMA = "mnem-installed/v1"
FILE = "installed.json"
WHERE = ("local", "appengine", "cloudrun", "gce")
#: the fields a writer may set on a service (anything else is refused, so nothing private slips in)
FIELDS = ("where", "source", "version", "commit", "digest", "detail")


class InstalledError(RuntimeError):
    pass


def _ops(name: str, file: str):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "ops" / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def suite_pin():
    return _ops("mnem_ops_suite_pin", "suite-pin.py")


def prints_tool():
    return _ops("mnem_ops_service_prints", "_service_prints.py")


def with_prints(entries: Mapping, root: Path = REPO_ROOT) -> dict:
    """`entries` with the fingerprint of what each cloud service of THIS release was made from (ops/_service_prints.py). One
    of another release (put back, say) keeps what it had. For services that were just deployed from the files here."""
    here, made, out = archivist_release(root), None, {}
    for name, e in entries.items():
        if e.get("where") in ("appengine", "cloudrun", "gce") and e.get("version") == here["version"] and (
                e.get("source") == "console" or e.get("commit") == here["commit"]):
            made = prints_tool().of_folder(root) if made is None else made
            detail = {k: v for k, v in (e.get("detail") or {}).items() if k != "print"}
            e = {**e, "detail": {**detail, **({"print": made[name]} if name in made else {})}}
        out[name] = e
    return out


def version_tool():
    return _ops("mnem_ops_version", "version.py")


def source_of(service: str) -> str:
    """The source a service deploys from (the suite pin's map); an unknown service is the Archivist's own code."""
    return suite_pin().SERVICES.get(service, "archivist")


def archivist_release(repo: Path = REPO_ROOT) -> dict:
    """The version and commit of the Archivist code that is running (this checkout)."""
    try:
        cur = version_tool().current(repo)
    except Exception as e:  # noqa: BLE001 — a release install has no .git; say so instead of failing an `up`
        return {"version": "unknown", "commit": "", "error": str(e)}
    return {"version": cur["version"], "commit": cur["commit"], "dirty": cur["dirty"]}


# ---- BUILD.json: what build a local service was started as (auto-update plan S2) -----------------------------
#
# `arann launch` writes `<data>/build/<service>.json` just before it exec()s the service and points the service at it
# (MNEM_BUILD_FILE), so the service's /version (content.build_info) answers what it was STARTED from, at every start,
# including a KeepAlive restart after the checkout moved. The record carries the pid: exec() keeps it, so a reader can
# tell the record of the running process from one a dead start left (a worker with no port is confirmed that way).

BUILD_SCHEMA = "mnem-build/v1"


def core_pin(root: Path = REPO_ROOT) -> dict:
    """The mnem-core a code tree pins (`services/_wheels/mnem-core.txt`): {version, sha256}, empty when it pins none."""
    try:
        text = (Path(root) / "services" / "_wheels" / "mnem-core.txt").read_text()
    except OSError:
        return {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("mnem-core==") and "--hash=sha256:" in line:
            ver = line.split("==", 1)[1].split()[0]
            return {"version": ver, "sha256": line.split("--hash=sha256:", 1)[1].split()[0]}
    return {}


def build_record(service: str, *, root: Path = REPO_ROOT, release: Optional[dict] = None) -> dict:
    """What a service started from the code at `root` is: the release version and commit (`ops/version.py`), whether
    the tree had uncommitted changes, and the mnem-core it pins."""
    rel = release or archivist_release(root)
    out = {"schema": BUILD_SCHEMA, "service": service, "version": rel.get("version") or "unknown",
           "commit": rel.get("commit") or "", "mnem_core": core_pin(root), "root": str(root)}
    if rel.get("dirty"):
        out["dirty"] = True
    return out


def build_file(data: Path, service: str) -> Path:
    return Path(data) / "build" / f"{service}.json"


def write_build(data: Path, service: str, rec: Mapping, *, pid: Optional[int] = None,
                now: Optional[datetime] = None) -> Path:
    """Write the record (owner-readable, atomically) with the pid and time of this start."""
    p = build_file(data, service)
    p.parent.mkdir(parents=True, exist_ok=True)
    body = {**rec, "pid": os.getpid() if pid is None else pid,
            "started_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")}
    tmp = p.with_suffix(f".json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, p)
    return p


def read_build(data: Path, service: str) -> Optional[dict]:
    try:
        body = json.loads(build_file(data, service).read_text())
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) and body.get("schema") == BUILD_SCHEMA else None


def path(data: Path) -> Path:
    return Path(data) / FILE


def read(data: Path) -> dict:
    p = path(data)
    try:
        body = json.loads(p.read_text())
    except FileNotFoundError:
        return {"schema": SCHEMA, "services": {}}
    except ValueError as e:
        raise InstalledError(f"{p} is not JSON ({e}); move it aside and run `arann up` again") from None
    if not isinstance(body, dict) or body.get("schema") != SCHEMA or not isinstance(body.get("services"), dict):
        raise InstalledError(f"{p}: not a {SCHEMA} file")
    return body


@contextmanager
def _locked(data: Path) -> Iterator[None]:
    Path(data).mkdir(parents=True, exist_ok=True)
    with open(Path(data) / f".{FILE}.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


#: detail keys that only describe what runs (a file's size and mtime, the fingerprint of its source): a change there alone is not
#: a new install
_NOISE = ("stamp", "print")


def _identity(e: Mapping) -> tuple:
    detail = {k: v for k, v in (e.get("detail") or {}).items() if k not in _NOISE}
    return tuple(e.get(k) for k in ("where", "source", "version", "commit", "digest")) + (
        json.dumps(detail, sort_keys=True),)


def made_now(services) -> dict:
    """What `as_made` takes, for `services` deployed just now from the files here."""
    rel, prints = archivist_release(), prints_tool().of_folder(REPO_ROOT)
    return {n: {"version": rel["version"], "commit": rel["commit"], "print": prints.get(n)} for n in services}


def as_made(entries: Mapping, made: Mapping, current: Mapping) -> dict:
    """`entries` as each was really deployed: `made` is {service: {version, commit, print}} noted when it was. One that is
    not in it keeps what is recorded of it now; with nothing recorded it gets no fingerprint, so its version decides."""
    out = {}
    for name, e in entries.items():
        m, old = made.get(name), current.get(name)
        if m:
            detail = {k: v for k, v in (e.get("detail") or {}).items() if k != "print"}
            e = {**e, "version": m["version"], "commit": m["commit"], "detail": {
                **detail, **({"print": m["print"]} if m.get("print") else {})}}
        elif old and e.get("where") != "local":
            e = {**e, "version": old.get("version"), "commit": old.get("commit"),
                 "detail": {**(e.get("detail") or {}), **{k: v for k, v in (old.get("detail") or {}).items() if k == "print"}}}
        out[name] = e
    return out


def record(data: Path, deployment: str, entries: Mapping[str, Mapping], *, by: str,
           now: Optional[datetime] = None, made: Optional[Mapping] = None) -> dict:
    """Record what `entries` ({service: {where, source, version, commit, digest?, detail?}}) now run. An entry
    that changed keeps the one it replaced as `previous`; an unchanged one keeps its time and its previous. `made` (`as_made`): what of it was
    deployed and from what; without it, all of it was deployed just now, by the Archivist that is here."""
    at = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    entries = with_prints(entries) if made is None else entries
    with _locked(data):
        body = read(data)
        entries = entries if made is None else as_made(entries, made, body["services"])
        body["deployment"] = deployment
        for name, e in entries.items():
            bad = set(e) - set(FIELDS)
            if bad:
                raise InstalledError(f"{name}: unknown fields {sorted(bad)}")
            if e.get("where") not in WHERE:
                raise InstalledError(f"{name}: where must be one of {WHERE}")
            new = {k: e[k] for k in FIELDS if e.get(k) not in (None, "")}
            old = body["services"].get(name)
            if old and _identity(old) == _identity(new):
                if new.get("detail") != old.get("detail"):     # only the file's stamp moved: update it in place
                    old["detail"] = new.get("detail")
                continue
            new.update(at=at, by=by)
            if old:
                new["previous"] = {k: v for k, v in old.items() if k != "previous"}
            body["services"][name] = new
        body["updated_at"] = at
        p = path(data)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, p)
    return body


def forget(data: Path, names, *, source: Optional[str] = None) -> dict:
    """Drop the entries for `names` (only those from `source`, when given): what no longer runs here at all."""
    with _locked(data):
        if not path(data).exists():
            return read(data)
        body = read(data)
        for name in names:
            e = body["services"].get(name)
            if e is not None and (source is None or e.get("source") == source):
                del body["services"][name]
        body["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        p = path(data)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, p)
    return body


def _digest(binary: Path, prior: Optional[Mapping]) -> Optional[str]:
    """sha256 of a binary; reused from the prior entry while the file's size and mtime are unchanged."""
    try:
        st = binary.stat()
    except OSError:
        return None
    stamp = f"{st.st_size}:{int(st.st_mtime)}"
    if prior and (prior.get("detail") or {}).get("stamp") == stamp and prior.get("digest"):
        return prior["digest"]
    h = hashlib.sha256()
    with open(binary, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def owned_by_console(prior: Optional[Mapping] = None) -> set:
    """Local services whose entries `arann console` writes (S4b: the console, its auth, session and hand, run from a
    pinned mnem-cloud commit): `arann up` never records them, so it never stamps them with the Archivist's commit.
    Their names come from `arann.console.SERVICES` when that module is here, and any entry already recorded with
    source "console" is kept as it is."""
    names: set = set()
    try:
        from . import console as local_console          # S4b; absent on an arann from before it
        names |= {str(n) for n in getattr(local_console, "SERVICES", ()) or ()}
    except Exception:  # noqa: BLE001
        pass
    names |= {n for n, e in (prior or {}).items() if isinstance(e, Mapping) and e.get("source") == "console"}
    return names


def local_entries(m: Manifest, names: Optional[list] = None, *, release: Optional[dict] = None,
                  prior: Optional[Mapping] = None) -> dict:
    """The entries for this deployment's local services (all, or `names`): the running Archivist release, and for a
    service that runs a pinned binary (the node, the media server) the binary's sha256."""
    from .manifest import host_platform, tool_bin
    rel = release or archivist_release()
    prior = prior or {}
    console_owned = owned_by_console(prior)
    out = {}
    for s in m.local_services():
        if names is not None and s.name not in names:
            continue
        if s.name in console_owned:
            continue
        src = source_of(s.name)
        e = {"where": "local", "source": src, "version": rel["version"], "commit": rel["commit"]}
        if src == "archivist":
            from .svccode import active_pin          # S5: a service moved on its own runs its pinned release
            pin = active_pin(m.data, s.name)
            if pin:
                e.update(version=pin["version"], commit=pin["commit"])
        if src.startswith("binary:"):
            tool = m.toolchain.get(src.split(":", 1)[1])
            if tool is not None:
                b = tool_bin(m.tools_dir, tool, host_platform())
                d = _digest(b, prior.get(s.name))
                if d:
                    e["digest"] = d
                    st = b.stat()
                    e["detail"] = {"tool_version": tool.version, "stamp": f"{st.st_size}:{int(st.st_mtime)}"}
        out[s.name] = e
    return out


def record_local(m: Manifest, names: Optional[list] = None) -> dict:
    prior = read(m.data)["services"]
    return record(m.data, m.deployment, local_entries(m, names, prior=prior), by="arann up")


def gcp_entries(placement: Mapping, *, release: Optional[dict] = None, index_version: Optional[str] = None,
                node_digest: Optional[str] = None) -> dict:
    """The entries for the archive half on GCP, from the placement record (names only)."""
    rel = release or archivist_release()
    on = set(placement.get("to_gcp") or []) if isinstance(placement.get("to_gcp"), list) else set()
    project, region = placement.get("project", ""), placement.get("region", "")
    out = {}
    if "index" in on:
        out["index"] = {"where": "appengine", "source": "archivist", "version": rel["version"],
                        "commit": rel["commit"],
                        "detail": {"project": project, "service": "index",
                                   **({"version": index_version} if index_version else {})}}
    if "media" in on:
        # on Cloud Run the media server is BUILT from the Archivist's vendored source, not a published binary
        out["media"] = {"where": "cloudrun", "source": "archivist", "version": rel["version"],
                        "commit": rel["commit"], "detail": {"project": project, "region": region, "service": "media"}}
    if "chain" in on:
        e = {"where": "gce", "source": source_of("chain"), "version": rel["version"], "commit": rel["commit"],
             "detail": {"project": project, "zone": placement.get("zone", ""), "vm": placement.get("node", "")}}
        if node_digest:
            e["digest"] = node_digest
        out["chain"] = e
    return out


# ---- against a release ----------------------------------------------------------------------------------------

def binary_sha(platform_entry) -> Optional[str]:
    """The sha256 of the binary a pin's platform entry says will RUN (`bin_sha256`; `sha256` for a raw asset):
    what installed.json records for a binary, so what it is compared with."""
    if not isinstance(platform_entry, dict):
        return None
    v = platform_entry.get("bin_sha256", platform_entry.get("sha256"))
    return v if isinstance(v, str) else None


#: the chain's node. A release may name builds of it, but an update never moves it: it is the chain's own step, with its
#: own yes (`arann.upgrade.chain_upgrade` reports it)
CHAIN_NODE = "binary:metarium-node"


#: console services on Google Cloud that mnem cloud's deploy.py BUILDS FROM THE ARCHIVIST'S OWN services (the session, the
#: hand, the relay): they move with the Archivist as well as with the console's commit
ARCHIVIST_BUILT = ("custodian-session", "selfhost-toolbox", "selfhost-relay")


def other_archivist(name: str, e: Mapping, version: Optional[str], commit: Optional[str]) -> bool:
    """Was this console service built from another Archivist than `version` at `commit`? By the Archivist's commit when
    arann noted it (`note_archivist`), else by the release the deploy recorded. Never for one that holds none of its code."""
    if name not in ARCHIVIST_BUILT:
        return False
    had = (e.get("detail") or {}).get("archivist_commit")
    return had != commit if had and commit else e.get("version") != version


def note_archivist(data: Path, names, commit: str) -> None:
    """Note the Archivist's commit on console services that were just deployed from it. deploy.py records its own commit and
    the release only; the entry's `previous` and time stay as deploy.py wrote them."""
    with _locked(data):
        if not path(data).exists():
            return
        body = read(data)
        for name in names:
            e = body["services"].get(name)
            if e is not None and name in ARCHIVIST_BUILT:
                e["detail"] = {**(e.get("detail") or {}), "archivist_commit": commit}
        p = path(data)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, p)


def _wanted(pin: Mapping, source: str, where: str) -> Optional[dict]:
    """What the release says a service from `source` should run: {commit} or {digest} (or None: unchanged)."""
    src = (pin.get("sources") or {}).get(source)
    if not src:
        return None
    if not isinstance(src, dict):
        return None
    if source.startswith("binary:"):
        from .manifest import host_platform
        # arann's own platform names (manifest.host_platform): a GCE node is linux-x86_64
        plat = "linux-x86_64" if where == "gce" else host_platform()
        plats = src.get("platforms") if isinstance(src.get("platforms"), dict) else {}
        d = plats.get(plat)
        want = binary_sha(d)
        return {"digest": want, "asset": d.get("asset")} if want else None
    return {"commit": src.get("commit")} if isinstance(src.get("commit"), str) else None


def compare(installed: Mapping, pin: Optional[Mapping]) -> list[dict]:
    """One row per installed service: what it runs, what the release wants, and whether it is behind."""
    rows = []
    if pin is not None and not (isinstance(pin, Mapping) and isinstance(pin.get("sources"), Mapping)):
        pin = None                                          # a malformed pin compares as no release at all
    for name, e in sorted((installed.get("services") or {}).items()):
        if not isinstance(e, Mapping):
            continue
        row = {"name": name, "where": e.get("where"), "version": e.get("version"), "source": e.get("source"),
               "latest": pin.get("version") if pin else None, "behind": False}
        if pin:
            w = _wanted(pin, str(e.get("source", "")), str(e.get("where", "")))
            if w and "digest" in w:
                # a binary is behind when its digest differs (its version field is the Archivist's, not the
                # binary's); with no digest recorded, when the release is newer than what recorded it
                row["behind"] = (e.get("digest") != w["digest"]) if e.get("digest") else \
                    _older(e.get("version"), pin.get("version"))
            else:
                # a checkout past the release (a merged PR after the nightly) is ahead, not behind
                row["behind"] = bool(w) and (e.get("commit") != w.get("commit") or name in ARCHIVIST_BUILT) and \
                    _older(e.get("version"), pin.get("version"))
        rows.append(row)
    return rows


def _older(have: Optional[str], latest: Optional[str]) -> bool:
    V = version_tool()
    try:
        return V.parse(have) < V.parse(latest)
    except Exception:  # noqa: BLE001 — "unknown" or missing: the release is the better-known one
        return True


def latest_pin(repo: Path = REPO_ROOT) -> Optional[dict]:
    """The pin of the newest release tag this checkout has (no fetch: `arann keep`/`ops/update.py` fetch), or None."""
    V, SP = version_tool(), suite_pin()
    try:
        tags = V.release_tags(repo)
    except Exception:  # noqa: BLE001 — not a clone
        return None
    for _v, tag in reversed(tags):
        env = SP.from_tag(repo, tag)
        if env:
            ok, why = (False, "")
            try:                                  # bound to THIS tag: a pin replayed from another release is not it
                commit = subprocess.run(["git", "-C", str(repo), "rev-parse", f"{tag}^{{commit}}"],
                                        capture_output=True, text=True).stdout.strip()
                ok, why = SP.verify(env, tag_version=V.fmt(_v), tag_commit=commit)
            except Exception as e:  # noqa: BLE001 — PinError, or a crafted pin
                why = f"not checked: {e}"
            if not isinstance(env["pin"].get("version"), str):
                continue
            return {**env["pin"], "_signed": ok, "_signature": why, "_tag": tag}
    return None


def render(rows: list[dict]) -> list[str]:
    if not rows:
        return ["  nothing recorded yet (arann up / apply records it)"]
    out = []
    for r in rows:
        tail = ""
        if r["latest"]:
            tail = f"  → {r['latest']} available" if r["behind"] else "  (current)"
        out.append(f"  {r['name']:<18} {r['where'] or '?':<10} {r['version'] or '?':<10}{tail}")
    return out


# ---- confirming what RUNS, and the service_install record (auto-update plan S3) -----------------------------
#
# installed.json says what arann STARTED. Before anything is filed in the archive's inventory book as a
# `service_install` (physical.service_install), the running service must confirm it:
#   - a service with an HTTP health route: its own `/version` (content.build_info) answers the version and commit;
#   - a worker with no port: the BUILD.json arann's launcher wrote at its start names those, its pid is alive, and it
#     started after `since` (so a record left by an earlier start never confirms a restart that did not happen).
# Filing is the custodian's signature (the person's wallet on an arann archive), so it can wait: what could not be
# filed goes to <data>/upgrade/installs-pending.json and is filed again later, after checking it still holds.

PENDING = "installs-pending.json"


def http_base(health) -> Optional[str]:
    """`scheme://host:port` of a service's HTTP health probe, or None (a TCP or process probe)."""
    from urllib.parse import urlsplit
    url = getattr(health, "http", None)
    if not url:
        return None
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}" if u.scheme in ("http", "https") and u.netloc else None


def _get_json(url: str, timeout: float = 3.0) -> Optional[dict]:
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:       # noqa: S310 — a loopback service of ours
            if r.status != 200:
                return None
            body = json.loads(r.read(1 << 16))
    except Exception:  # noqa: BLE001 — not answering, not JSON: not confirmed
        return None
    return body if isinstance(body, dict) else None


def _alive(pid) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def confirm(m: Manifest, name: str, want: Mapping, *, since: Optional[datetime] = None, fetch=_get_json,
            alive=_alive) -> dict:
    """Does the RUNNING service `name` report the build `want` ({version, commit})? Returns
    `{ok, confirmed_by, seen, why}`; `seen` is what the service (or its start record) said."""
    svc = next((s for s in m.local_services() if s.name == name), None)
    if svc is None:
        return {"ok": False, "why": f"{name} is not a local service of {m.deployment}", "seen": None}
    base = http_base(svc.health)
    if base:
        seen = fetch(base + "/version")
        how = "version_probe"
        if seen is None:
            return {"ok": False, "confirmed_by": how, "seen": None, "why": f"{name}'s /version did not answer"}
    else:
        seen = read_build(m.data, name)
        how = "start_record"
        if seen is None:
            return {"ok": False, "confirmed_by": how, "seen": None, "why": f"{name} left no start record"}
        if not alive(seen.get("pid")):
            return {"ok": False, "confirmed_by": how, "seen": seen,
                    "why": f"the process {name}'s start record names is not running"}
        if since is not None:
            try:
                started = datetime.fromisoformat(str(seen.get("started_at")))
            except ValueError:
                started = None
            if started is None or started < since.replace(microsecond=0):
                return {"ok": False, "confirmed_by": how, "seen": seen,
                        "why": f"{name}'s start record is from before this restart"}
    for k in ("version", "commit"):
        if want.get(k) and seen.get(k) != want.get(k):
            return {"ok": False, "confirmed_by": how, "seen": seen,
                    "why": f"{name} reports {k} {seen.get(k)!r}, not {want.get(k)!r}"}
    if seen.get("version") in (None, "", "unknown") or not seen.get("commit"):
        return {"ok": False, "confirmed_by": how, "seen": seen, "why": f"{name} reports no version or commit"}
    return {"ok": True, "confirmed_by": how, "seen": seen, "why": ""}


def install_record(m: Manifest, name: str, confirmation: Mapping, *, by: str,
                   now: Optional[datetime] = None) -> dict:
    """The fields `file_service_installs` takes for one confirmed service (from what the service SAID)."""
    if not confirmation.get("ok"):
        raise InstalledError(f"{name} is not confirmed: {confirmation.get('why')}")
    seen = confirmation["seen"]
    e = read(m.data)["services"].get(name) or {}
    prev = (e.get("previous") or {}).get("version")
    core = seen.get("mnem_core") if isinstance(seen.get("mnem_core"), dict) else {}
    rec = {"deployment": m.deployment, "service": name, "where": "local", "source": source_of(name),
           "version": seen["version"], "commit": seen["commit"], "confirmed_by": confirmation["confirmed_by"],
           "confirmed_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"), "by": by}
    core = {k: core[k] for k in ("version", "sha256") if isinstance(core.get(k), str) and core[k]}
    if core:
        rec["mnem_core"] = core
    if prev and prev != seen["version"]:
        rec["previous_version"] = prev
    return rec


def _pending_path(data: Path) -> Path:
    return Path(data) / "upgrade" / PENDING


def read_pending(data: Path) -> list:
    try:
        body = json.loads(_pending_path(data).read_text())
    except (OSError, ValueError):
        return []
    return [r for r in body.get("records", []) if isinstance(r, dict)] if isinstance(body, dict) else []


def _write_pending(data: Path, records: list) -> None:
    p = _pending_path(data)
    if not records:
        p.unlink(missing_ok=True)
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"records": records}, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, p)


def still_holds(m: Manifest, rec: Mapping) -> bool:
    """Is a pending record still true of what installed.json says runs? A service moved since is not filed."""
    e = read(m.data)["services"].get(rec.get("service")) or {}
    return e.get("version") == rec.get("version") and e.get("commit") == rec.get("commit")


def file_installs(m: Manifest, records: list, call, *, say=print) -> dict:
    """File `records` (with any still-true pending ones) in ONE call of `file_service_installs` over the toolbox
    (`call(tool, params)`). What could not be filed is kept pending; never raises. Returns the tool's answer, or
    `{status: "pending", reason}`."""
    by_name = {r["service"]: r for r in read_pending(m.data) if still_holds(m, r)}
    by_name.update({r["service"]: r for r in records})
    todo = [by_name[k] for k in sorted(by_name)]
    if not todo:
        _write_pending(m.data, [])
        return {"status": "done", "filed": []}
    try:
        out = (call("file_service_installs", {"records": todo}) if call is not None else
               {"status": "pending", "reason": "this deployment runs no toolbox to file them with"})
    except (Exception, SystemExit) as e:  # noqa: BLE001 — ToolboxUnreachable is a SystemExit
        out = {"status": "failed", "reason": str(e) or type(e).__name__}
    if (out or {}).get("status") == "done":
        _write_pending(m.data, [])
        return out
    _write_pending(m.data, todo)
    why = (out or {}).get("reason") or (out or {}).get("status") or "no answer"
    say(f"  the service_install records wait to be filed ({why}); they are filed again at the next tick")
    return {"status": "pending", "reason": why, "records": todo}
