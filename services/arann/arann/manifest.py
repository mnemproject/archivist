"""The arann manifest — one deployment, declared in the shape of a Kubernetes object.

`load(path, deployment=..., data=...)` reads the YAML, checks it, and expands the placeholders, so every
other module works on plain, resolved values. Nothing here starts anything.
"""
from __future__ import annotations

import platform
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

API_VERSION = "arann/v1"
WHERE = ("local", "gcp")
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
_TOOL_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,80}$")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")


def valid_deployment(name: str) -> bool:
    return bool(_NAME.match(name or ""))


def _no_newline(value: str, where: str) -> str:
    if "\n" in value or "\r" in value or "\0" in value:
        raise ManifestError(f"{where}: a newline or NUL cannot appear here")
    return value


def _rel_path(value: str, where: str) -> str:
    parts = Path(value).parts
    if not value or Path(value).is_absolute() or ".." in parts:
        raise ManifestError(f"{where} must be a relative path inside the tool folder (no '..')")
    return value
_PLACEHOLDER = re.compile(r"\{([a-z]+)(?::([A-Za-z0-9_.-]+))?\}")
# resolved when a service STARTS (by `arann launch`), not when the manifest is read: the founding record and
# secret files may not exist yet when the manifest is parsed (before `arann found`)
DEFERRED = ("founding", "secret")
SECRET_NAMES = ("capability-key", "custodian-mnemonic")   # the built-ins; the person's own follow SECRET_NAME
#: a secret the person added to the deployment's store (arann/secretstore.py NAME, the same rule)
SECRET_NAME = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
REPO_ROOT = Path(__file__).resolve().parents[3]


class ManifestError(ValueError):
    """The manifest is malformed. The message names the field, so the person can fix the file."""


@dataclass(frozen=True)
class Download:
    url: Optional[str]            # None for a locally built tool (adopted, not downloaded)
    sha256: Optional[str]         # a locally built tool may leave it unpinned until releases exist
    bin: Optional[str] = None     # this platform's binary path inside the archive, when it differs


@dataclass(frozen=True)
class Tool:
    name: str
    version: str
    archive: str          # "tar.gz" | "none" (a bare binary)
    bin: str              # the binary's path inside the unpacked archive (a platform may override it)
    platforms: Mapping[str, Download]
    local_build: Optional[str] = None   # how to build it, for a tool with no published download yet

    def bin_for(self, plat: str) -> str:
        try:
            return self.download_for(plat).bin or self.bin
        except ManifestError:
            return self.bin

    def download_for(self, plat: str) -> Download:
        if plat in self.platforms:
            return self.platforms[plat]
        if "any" in self.platforms:
            return self.platforms["any"]
        if self.local_build:
            return Download(url=None, sha256=None)
        raise ManifestError(f"toolchain.{self.name}: no download for platform {plat!r} "
                            f"(has: {', '.join(sorted(self.platforms))})")


@dataclass(frozen=True)
class Health:
    http: Optional[str] = None
    tcp: Optional[str] = None     # "host:port"
    process: bool = False         # a worker with no port: healthy once arann's own process stays up
    # a JSON-RPC endpoint (http://host:port): healthy only when `system_health` answers. For a tunnel, whose
    # local port accepts connections even when the far end (or the gcloud sign-in behind it) is gone
    rpc: Optional[str] = None


@dataclass(frozen=True)
class Init:
    run: tuple[str, ...]
    creates: str          # the path that exists once init has run; init is skipped while it exists


@dataclass(frozen=True)
class Requirement:
    path: str
    hint: str             # what to run when the path is missing


@dataclass(frozen=True)
class Service:
    name: str
    where: str
    process: tuple[str, ...] = ()
    image: Optional[str] = None
    env: Mapping[str, str] = field(default_factory=dict)
    ports: tuple[int, ...] = ()
    health: Optional[Health] = None
    depends_on: tuple[str, ...] = ()
    init: Optional[Init] = None
    requires: tuple[Requirement, ...] = ()
    workdir: Optional[str] = None
    # switched on by the person (the network door): while its `requires` are not met it is OFF, which is
    # neither down nor a reason the archive is not up
    optional: bool = False
    # a unit that can be running yet dead inside (a gcloud tunnel or proxy whose sign-in expired): restarted
    # when found unhealthy, even by keep's tick, which otherwise leaves a running unit alone
    restart_unhealthy: bool = False


@dataclass(frozen=True)
class Manifest:
    deployment: str
    target: str
    project: str
    data: Path
    tools_dir: Path
    toolchain: Mapping[str, Tool]
    services: tuple[Service, ...]
    exports: Mapping[str, str]
    local_signer: Optional[Path]

    @property
    def logs(self) -> Path:
        return self.data / "logs"

    def service(self, name: str) -> Service:
        for s in self.services:
            if s.name == name:
                return s
        raise KeyError(name)

    def ordered(self) -> list[Service]:
        """The services in start order: every service after everything it depends on."""
        return topo_order(self.services)

    def local_services(self) -> list[Service]:
        return [s for s in self.ordered() if s.where == "local"]

    def needed_toolchain(self) -> Mapping[str, Tool]:
        """The toolchain this machine actually runs. A deployment with parts placed on GCP (`where: gcp`) runs
        those there, so a tool only they use (the chain node, the media server) is not needed here. A tool is
        needed when a service that still runs here, or an export, names its binary. With nothing placed, every
        tool is needed, exactly as before."""
        if not any(s.where == "gcp" for s in self.services):
            return self.toolchain
        text = []
        for s in self.services:
            if s.where == "gcp":
                continue
            text += [*s.process, *s.env.values(), *(s.init.run if s.init else ())]
            text += [r.path for r in s.requires]
        text += list(self.exports.values())
        blob = "\n".join(text)
        return {n: t for n, t in self.toolchain.items() if str(tool_bin(self.tools_dir, t)) in blob}


def host_platform() -> str:
    """`darwin-arm64`, `darwin-x86_64`, `linux-x86_64`, `linux-arm64` (the toolchain's platform keys)."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    machine = {"aarch64": "arm64", "amd64": "x86_64"}.get(machine, machine)
    return f"{system}-{machine}"


def tool_bin(tools_dir: Path, tool: Tool, plat: Optional[str] = None) -> Path:
    return tools_dir / tool.name / tool.version / tool.bin_for(plat or host_platform())


def topo_order(services) -> list[Service]:
    by_name = {s.name: s for s in services}
    done: list[Service] = []
    state: dict[str, str] = {}

    def visit(name: str, trail: tuple[str, ...]) -> None:
        if state.get(name) == "done":
            return
        if state.get(name) == "visiting":
            loop = " -> ".join(trail[trail.index(name):] + (name,))
            raise ManifestError(f"dependsOn has a cycle: {loop}")
        state[name] = "visiting"
        for dep in by_name[name].depends_on:
            visit(dep, trail + (name,))
        state[name] = "done"
        done.append(by_name[name])

    for s in services:          # declaration order breaks ties, so the order is stable
        visit(s.name, ())
    return done


# ---- loading ---------------------------------------------------------------------------------------

#: libyaml's reader where PyYAML has it: the same safe types and errors, about ten times faster, and every arann command
#: (and each look of the page) reads arann.yaml more than once
_SAFE = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def read_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_SAFE)


def load(path: Path | str, *, deployment: str, data: Path | str, tools_dir: Path | str,
         plat: Optional[str] = None) -> Manifest:
    raw = read_yaml(Path(path).read_text())
    return parse(raw, deployment=deployment, data=Path(data), tools_dir=Path(tools_dir), plat=plat)


def parse(raw: Any, *, deployment: str, data: Path, tools_dir: Path, plat: Optional[str] = None) -> Manifest:
    plat = plat or host_platform()
    if not isinstance(raw, dict):
        raise ManifestError("the manifest must be a mapping")
    if raw.get("apiVersion") != API_VERSION:
        raise ManifestError(f"apiVersion must be {API_VERSION!r}")
    if raw.get("kind") != "Deployment":
        raise ManifestError("kind must be 'Deployment'")
    if not valid_deployment(deployment):
        raise ManifestError(f"deployment name {deployment!r}: lower-case letters, digits and '-', "
                            f"starting with a letter")
    spec = raw.get("spec")
    if not isinstance(spec, dict):
        raise ManifestError("spec must be a mapping")

    target = spec.get("target", "local")
    if target not in ("local", "gcp", "hybrid"):
        raise ManifestError("spec.target must be local, gcp or hybrid")
    project = str(spec.get("project") or "")
    if not project:
        raise ManifestError("spec.project is required")

    offset = spec.get("portOffset", 0)
    if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset < 65535:
        raise ManifestError("spec.portOffset must be a whole number of ports, 0 or more (arann init gives it)")
    toolchain = {name: _tool(name, body) for name, body in (spec.get("toolchain") or {}).items()}
    expand = _expander(deployment=deployment, data=data, project=project, tools_dir=tools_dir,
                       toolchain=toolchain, plat=plat, port_offset=offset)

    services = tuple(_service(i, body, expand) for i, body in enumerate(spec.get("services") or []))
    names = [s.name for s in services]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ManifestError(f"duplicate service names: {', '.join(dupes)}")
    for s in services:
        missing = [d for d in s.depends_on if d not in names]
        if missing:
            raise ManifestError(f"services.{s.name}.dependsOn names unknown services: {', '.join(missing)}")
    topo_order(services)  # raises on a cycle
    ports = [(p, s.name) for s in services if s.where == "local" for p in s.ports]
    seen: dict[int, str] = {}
    for p, n in ports:
        if p in seen:
            raise ManifestError(f"port {p} is claimed by both {seen[p]} and {n}")
        seen[p] = n

    exports_raw = spec.get("exports") or {}
    if not isinstance(exports_raw, dict):
        raise ManifestError("spec.exports must be a mapping")
    exports = {_env_key(k, "exports"): _no_newline(expand(str(v), f"exports.{k}"), f"exports.{k}")
               for k, v in exports_raw.items()}

    signer = spec.get("localSigner")
    if signer is not None and (not isinstance(signer, dict) or not signer.get("path")):
        raise ManifestError("spec.localSigner must be a mapping with a path")
    local_signer = Path(expand(str(signer["path"]), "localSigner.path")) if signer else None

    return Manifest(deployment=deployment, target=target, project=project, data=data, tools_dir=tools_dir,
                    toolchain=toolchain, services=services, exports=exports, local_signer=local_signer)


def _env_key(key: Any, where: str) -> str:
    key = str(key)
    if not _ENV_KEY.match(key):
        raise ManifestError(f"{where}: {key!r} is not a valid environment variable name")
    return key


def _tool(name: str, body: Any) -> Tool:
    where = f"toolchain.{name}"
    if not _TOOL_PART.match(str(name)) or ".." in str(name):
        raise ManifestError(f"{where}: a tool name is letters, digits, '.', '_', '+', '-'")
    if not isinstance(body, dict):
        raise ManifestError(f"{where} must be a mapping")
    local_build = body.get("localBuild")
    for key in ("version", "bin") + (() if local_build else ("platforms",)):
        if not body.get(key):
            raise ManifestError(f"{where}.{key} is required")
    if not _TOOL_PART.match(str(body["version"])) or ".." in str(body["version"]):
        raise ManifestError(f"{where}.version: letters, digits, '.', '_', '+', '-' (no '..')")
    _rel_path(str(body["bin"]), f"{where}.bin")
    archive = body.get("archive", "tar.gz")
    if archive not in ("tar.gz", "none"):
        raise ManifestError(f"{where}.archive must be tar.gz or none")
    plats = {}
    for plat, d in (body.get("platforms") or {}).items():
        if not isinstance(d, dict):
            raise ManifestError(f"{where}.platforms.{plat} must be a mapping")
        if not local_build and (not d.get("url") or not d.get("sha256")):
            raise ManifestError(f"{where}.platforms.{plat} needs url and sha256")
        if local_build and d.get("url"):
            raise ManifestError(f"{where}.platforms.{plat}: a published url and localBuild cannot both be "
                                f"set — once a release exists, remove localBuild")
        sha = str(d["sha256"]).lower() if d.get("sha256") else None
        if sha is not None and not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ManifestError(f"{where}.platforms.{plat}.sha256 must be 64 hex characters")
        if d.get("url") and not str(d["url"]).startswith("https://"):
            raise ManifestError(f"{where}.platforms.{plat}.url must be https")
        pbin = _rel_path(str(d["bin"]), f"{where}.platforms.{plat}.bin") if d.get("bin") else None
        plats[str(plat)] = Download(url=str(d["url"]) if d.get("url") else None, sha256=sha, bin=pbin)
    return Tool(name=name, version=str(body["version"]), archive=archive, bin=str(body["bin"]),
                platforms=plats, local_build=str(local_build) if local_build else None)


def _expander(*, deployment: str, data: Path, project: str, tools_dir: Path, toolchain: Mapping[str, Tool],
              plat: str, port_offset: int = 0):
    import sys
    plain = {"deployment": deployment, "data": str(data), "logs": str(data / "logs"), "project": project,
             "python": sys.executable, "repo": str(REPO_ROOT)}

    def expand(value: str, where: str) -> str:
        def one(m: re.Match) -> str:
            key, arg = m.group(1), m.group(2)
            if key == "tool":
                if arg not in toolchain:
                    raise ManifestError(f"{where}: {{tool:{arg}}} names no toolchain entry")
                return str(tool_bin(tools_dir, toolchain[arg], plat))
            if arg is None and key in plain:
                return plain[key]
            if key == "port" and arg and arg.isdigit():
                # {port:N}: N in block 0, moved by this deployment's spec.portOffset (arann/ports.py)
                port = int(arg) + port_offset
                if not 1 <= port <= 65535:
                    raise ManifestError(f"{where}: {m.group(0)} with portOffset {port_offset} is not a port")
                return str(port)
            # an added secret by its store name; never `local-signer` (built in, read by the storage
            # client from its own file, not through {secret:…})
            if key == "secret" and arg and (arg in SECRET_NAMES or (SECRET_NAME.match(arg) and arg != "local-signer")):
                # a secret goes only into a service's env: in a command it would show in `ps`, and in a
                # health probe, requirement or init it is never resolved at all
                if not re.match(r"services\.[a-z0-9-]+\.env\.", where):
                    raise ManifestError(f"{where}: {m.group(0)} may appear only in a service's env")
                return m.group(0)                      # left for `arann launch`
            if key == "founding" and arg and re.fullmatch(r"[a-z_]+(\.[a-z_]+)*", arg):
                # resolved by `arann launch`, which fills only env, the command and the workdir
                if not re.match(r"services\.[a-z0-9-]+\.(env\.|run\.process$|workdir$)", where):
                    raise ManifestError(f"{where}: {m.group(0)} may appear only in a service's env, command "
                                        f"or workdir")
                return m.group(0)                      # left for `arann launch`
            raise ManifestError(f"{where}: unknown placeholder {m.group(0)}")
        return _PLACEHOLDER.sub(one, value)

    return expand


def _service(i: int, body: Any, expand) -> Service:
    if not isinstance(body, dict):
        raise ManifestError(f"services[{i}] must be a mapping")
    name = body.get("name")
    if not isinstance(name, str) or not _NAME.match(name):
        raise ManifestError(f"services[{i}].name must be lower-case letters, digits and '-'")
    where = f"services.{name}"
    placement = body.get("where", "local")
    if placement not in WHERE:
        raise ManifestError(f"{where}.where must be local or gcp")
    run = body.get("run")
    if not isinstance(run, dict) or (("process" in run) == ("image" in run)):
        raise ManifestError(f"{where}.run must have exactly one of process or image")
    process: tuple[str, ...] = ()
    image = None
    if "process" in run:
        argv = run["process"]
        if not isinstance(argv, list) or not argv:
            raise ManifestError(f"{where}.run.process must be a non-empty list")
        process = tuple(_no_newline(expand(str(a), f"{where}.run.process"), f"{where}.run.process")
                        for a in argv)
    else:
        image = expand(str(run["image"]), f"{where}.run.image")
    env = {_env_key(k, f"{where}.env"): _no_newline(expand(str(v), f"{where}.env.{k}"), f"{where}.env.{k}")
           for k, v in (body.get("env") or {}).items()}
    try:
        ports = tuple(int(expand(str(p), f"{where}.ports")) for p in body.get("ports") or [])
    except (TypeError, ValueError):
        raise ManifestError(f"{where}.ports must be integers") from None
    if any(not 1 <= p <= 65535 for p in ports):
        raise ManifestError(f"{where}.ports must be between 1 and 65535")
    health = None
    if body.get("health"):
        h = body["health"]
        if not isinstance(h, dict) or sum(k in h for k in ("http", "tcp", "process")) != 1:
            raise ManifestError(f"{where}.health must have exactly one of http, tcp or process")
        if "process" in h and h["process"] is not True:
            raise ManifestError(f"{where}.health.process must be true")
        health = Health(http=expand(str(h["http"]), f"{where}.health") if "http" in h else None,
                        tcp=expand(str(h["tcp"]), f"{where}.health") if "tcp" in h else None,
                        process="process" in h)
    elif placement == "local":
        raise ManifestError(f"{where}.health is required: arann waits for it before starting what depends "
                            f"on {name}")
    deps = body.get("dependsOn") or []
    if not isinstance(deps, list):
        raise ManifestError(f"{where}.dependsOn must be a list")
    init = None
    if body.get("init"):
        ib = body["init"]
        if not isinstance(ib, dict) or not isinstance(ib.get("run"), list) or not ib["run"] or not ib.get("creates"):
            raise ManifestError(f"{where}.init needs run (a list) and creates")
        init = Init(run=tuple(expand(str(a), f"{where}.init.run") for a in ib["run"]),
                    creates=expand(str(ib["creates"]), f"{where}.init.creates"))
    reqs = []
    for j, rq in enumerate(body.get("requires") or []):
        if not isinstance(rq, dict) or not rq.get("path") or not rq.get("hint"):
            raise ManifestError(f"{where}.requires[{j}] needs path and hint")
        reqs.append(Requirement(path=expand(str(rq["path"]), f"{where}.requires"),
                                hint=expand(str(rq["hint"]), f"{where}.requires")))
    workdir = expand(str(body["workdir"]), f"{where}.workdir") if body.get("workdir") else None
    return Service(name=name, where=placement, process=process, image=image, env=env, ports=ports,
                   health=health, depends_on=tuple(str(d) for d in deps), init=init, requires=tuple(reqs),
                   workdir=workdir, optional=bool(body.get("optional")))
