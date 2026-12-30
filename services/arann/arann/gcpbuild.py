"""What `arann apply` deploys to App Engine, assembled on this machine (A7.4c, docs/arann-gcp-build-plan.md).

`assemble(dest, ...)` writes two deploy folders, each self-contained and checked before anything is sent:

  default/   the App Engine `default` service App Engine requires before any other: one tiny WSGI page,
             as arann-index (never the App Engine default account)
  index/     the index, the way services/index/deploy/app.yaml says it must be deployed: the `content` and
             `index` packages FLAT beside app.yaml (App Engine puts only the app root on sys.path),
             requirements-appengine.txt AS requirements.txt, and an app.yaml with `service: index`, its own
             service account, and this deployment's env. The capability key goes in by Secret Manager NAME
             (the index resolves it at runtime): no secret value is ever written here.

The import preflight (`physical.appengine.preflight_imports`) runs on the index folder; a third-party import
that requirements.txt does not name stops the apply here, not as a 500 after the deploy.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Optional

import yaml

from .gcprender import INDEX_QUEUE, KEEPER_SA, GcpSettings, names
from .manifest import REPO_ROOT

SERVICES = REPO_ROOT / "services"
DEFAULT_MAIN = '''"""The App Engine default service of an arann deployment: App Engine requires one. It serves one line."""


def app(environ, start_response):
    start_response("200 OK", [("Content-Type", "text/plain; charset=utf-8")])
    return [b"arann\\n"]
'''


#: installed on App Engine as dependencies of what requirements.txt names (fastapi -> pydantic; the
#: google-cloud-* clients -> google-auth, google-api-core, google-crc32c, requests -> certifi, urllib3;
#: substrate-interface -> scalecodec; google-auth -> cryptography). The preflight names imports one by one
#: and does not know a requirement's own dependencies.
TRANSITIVE = ("pydantic", "google", "google-api-core", "google-api-core-exceptions", "google-auth",
              "google-auth-transport-requests", "google-crc32c", "certifi", "urllib3", "scalecodec", "cryptography")
#: NOT installed: imported by `content` only INSIDE functions the index never calls (image thumbnails, QR
#: codes, schema validation, the physical/mnembook layers). Allowed only while every import of them is
#: function-level, which `module_level_lazy_imports` checks on the very folder that is deployed.
#: `websocket` (websocket-client, via substrate-interface): since mnem-core 0.13.0 (B11 wave c) the wheel carries
#: `kilai_stacks`, whose `make_rpc_resilient` imports it inside the function; the index never builds kilai stacks.
LAZY_ONLY = ("jsonschema", "mnembook", "physical", "pillow", "pillow-heif", "qrcode", "websocket")
_LAZY_MODULES = ("jsonschema", "mnembook", "physical", "PIL", "pillow_heif", "qrcode", "websocket")


def module_level_lazy_imports(folder: Path) -> list[str]:
    """`file: module` for every import of a LAZY_ONLY module that would run at import time (not inside a
    function), `importlib.import_module("<it>")` included, and inside if/try/with/match at module level.
    What it cannot see: a module-level CALL into a function that then imports one of them. Today none
    does (the review of #1162 traced every one to a guarded request path); a new one is a boot error on
    App Engine that the A7.4 version check (its own URL, before any traffic) catches before it serves."""
    import ast
    found = []
    for path in sorted(Path(folder).rglob("*.py")):
        tree = ast.parse(path.read_text(errors="replace"))

        def walk(body):
            for n in body:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    continue                                  # runs only when called
                names = []
                if isinstance(n, ast.Import):
                    names = [a.name for a in n.names]
                elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                    names = [n.module]
                for nm in names:
                    if nm.split(".")[0] in _LAZY_MODULES:
                        found.append(f"{path.relative_to(folder)}: {nm}")
                # importlib.import_module("<lazy>") at module level runs at import time too
                for call in ast.walk(n):
                    if (isinstance(call, ast.Call) and getattr(call.func, "attr", getattr(call.func, "id", ""))
                            == "import_module" and call.args and isinstance(call.args[0], ast.Constant)
                            and str(call.args[0].value).split(".")[0] in _LAZY_MODULES):
                        found.append(f"{path.relative_to(folder)}: {call.args[0].value}")
                for child in ast.iter_child_nodes(n):
                    if isinstance(child, ast.stmt):
                        walk([child])
                    elif isinstance(child, (ast.ExceptHandler, getattr(ast, "match_case", ast.ExceptHandler))):
                        walk(child.body)
        walk(tree.body)
    return found


class BuildError(RuntimeError):
    """A deploy folder could not be assembled or did not pass its checks; nothing was deployed."""


def index_pusher(data: Path) -> Optional[str]:
    """The one address whose access reports this archive's index takes: its watcher's. None: it has no cloud watcher."""
    from . import found
    try:
        return found.runtime_address(data)
    except (found.FoundError, ValueError) as e:
        raise BuildError(str(e)) from None


def index_env(deployment: str, s: GcpSettings, pusher: Optional[str] = None) -> dict:
    """`pusher` (`index_pusher`): without the queue the index has no report routes at all; without the address it
    refuses every report."""
    n = names(deployment, s)
    return {**({"INDEX_TASKS_QUEUE": INDEX_QUEUE, "INDEX_TASKS_LOCATION": s.region, "INDEX_TRUSTED_PUSHERS": pusher,
                "INDEX_KEEPER_SA": f"{KEEPER_SA}@{s.project}.iam.gserviceaccount.com"}
               if pusher else {}),
            "INDEX_METRICS": "1",
            "INDEX_CAPABILITY_KEY_SECRET": n["capability"],
            "SECRETS_PROJECT": s.project,
            "INDEX_DATASTORE_NAMESPACE": deployment,
            "INDEX_CLOUD_STORE_REF": f"gs://{n['content']}"}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _vendor_mnem_core(folder: Path, services: Optional[Path] = None) -> None:
    """Unpack the pinned mnem-core wheel (services/_wheels/mnem-core.txt) into `folder`, flat. The wheel's sha256 is
    checked against the pin first; a missing, unpinned or different wheel stops the build (nothing is deployed)."""
    import hashlib
    import re
    import zipfile
    wheels = (SERVICES if services is None else Path(services)) / "_wheels"
    pin = re.search(r"^mnem-core==([^\s]+)\s+--hash=sha256:([0-9a-f]{64})\s*$", (wheels / "mnem-core.txt").read_text(),
                    re.M)
    if not pin:
        raise BuildError("services/_wheels/mnem-core.txt has no `mnem-core==X --hash=sha256:...` pin")
    version, digest = pin.groups()
    whl = wheels / f"mnem_core-{version}-py3-none-any.whl"
    if not whl.is_file():
        raise BuildError(f"the pinned mnem-core wheel is missing: {whl.name}. Nothing was deployed")
    if hashlib.sha256(whl.read_bytes()).hexdigest() != digest:
        raise BuildError(f"{whl.name} does not match the sha256 in mnem-core.txt. Nothing was deployed")
    with zipfile.ZipFile(whl) as z:
        for name in z.namelist():
            if name.startswith("mnem_core/") and not name.endswith("/"):
                target = folder / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(z.read(name))


#: the marker a code-book build leaves in the deployed index folder (PR I2): App Engine versions carry no labels,
#: so the code book root is stamped as a FILE in what is deployed (never an env variable); its version id, the
#: digest of the folder, then moves with the root too
CODE_ROOT_MARKER = "SYSTEM_CODE_ROOT.json"


def assemble(dest: Path, *, deployment: str, settings: GcpSettings, services: Optional[Path] = None,
             code_root: Optional[dict] = None, pusher: Optional[str] = None) -> Path:
    """(Re)build `dest/default` and `dest/index`. Deterministic: the same arann and settings give the same
    files, so an apply's fingerprint of what it deploys is stable.

    `services` is the `services/` folder to read: this checkout's by default; a POPULATED index (PR I2) passes the
    `services/` of its code book's head, cloned, so the build reads that tree and nothing else. `code_root`
    (`{code_book, root_kuri, commit, content_id}`) is then written into the index folder as CODE_ROOT_MARKER.
    `pusher` is `index_pusher` of the archive's data folder."""
    dest = Path(dest)
    services = SERVICES if services is None else Path(services)
    if dest.exists():
        shutil.rmtree(dest)
    sa = names(deployment, settings)["sa"]("index")

    d = dest / "default"
    _write(d / "app.yaml", yaml.safe_dump({
        "runtime": "python312", "service": "default", "service_account": sa,
        "instance_class": "F1", "automatic_scaling": {"min_instances": 0, "max_instances": 1}}, sort_keys=True))
    _write(d / "main.py", DEFAULT_MAIN)
    _write(d / "requirements.txt", "gunicorn>=21\n")
    # every folder carries its own .gcloudignore: without one, `gcloud app deploy` WRITES one into the folder, which
    # changes the folder's digest (the version name) between the deploy and its check (found on a live apply)
    _write(d / ".gcloudignore", ".gcloudignore\n__pycache__/\n*.pyc\n")

    i = dest / "index"
    base = yaml.safe_load((services / "index" / "deploy" / "app.yaml").read_text())
    if not isinstance(base, dict) or "entrypoint" not in base:
        raise BuildError("services/index/deploy/app.yaml is not the index's App Engine descriptor")
    base.update({"service": "index", "service_account": sa,
                 "env_variables": {**(base.get("env_variables") or {}), **index_env(deployment, settings, pusher)}})
    _write(i / "app.yaml", yaml.safe_dump(base, sort_keys=True))
    _write(i / ".gcloudignore", ".gcloudignore\n__pycache__/\n*.pyc\ntests/\n")
    shutil.copyfile(services / "index" / "deploy" / "requirements-appengine.txt", i / "requirements.txt")
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "tests", ".pytest_cache")
    for pkg in ("index", "content"):
        shutil.copytree(services / pkg / pkg, i / pkg, ignore=ignore)
    _vendor_mnem_core(i, services)   # `content` re-exports mnem_core (B10): it goes flat beside it, from the hash-pinned wheel

    if code_root is not None:
        import json  # noqa: PLC0415
        _write(i / CODE_ROOT_MARKER, json.dumps({k: code_root.get(k) for k in
                                                 ("code_book", "root_kuri", "commit", "content_id")},
                                                sort_keys=True, indent=1) + "\n")
    from physical.appengine import preflight_imports
    lazy = module_level_lazy_imports(i)
    if lazy:
        raise BuildError(f"the index's deploy folder imports {', '.join(lazy)} at module level; those are not "
                         f"installed on App Engine, so it would not boot. Nothing was deployed")
    report = preflight_imports(str(i), extra_provided=TRANSITIVE + LAZY_ONLY)
    if not report.ok:
        bad = sorted(report.missing) + [str(p) for p, _ in report.unparseable]
        raise BuildError(f"the index's deploy folder would not boot on App Engine ({', '.join(bad)}: imported "
                         f"but not in requirements.txt, or not parseable). Nothing was deployed")
    return dest
