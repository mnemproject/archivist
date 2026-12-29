"""The index watcher on the chain node, with no Docker: pack it, find what was packed, put it on the node (A4).

  stage(...)     the source folder Cloud Build packs (`services/index/ops/build-watcher-bundle.py` turns it into one
                 tar.gz named by its sha256). Its build carries a tag made from the source, so the same code is the
                 same tag;
  bundle(...)    the sha256 that build reported, read from Cloud Build and never from the bucket;
  step(...)      the plan's `arann node-watcher <bundle> <bucket path> <node> <zone> --project P --env …`: over an IAP
                 tunnel, install, update or roll back. The node's side is `nodewatcher_install.py`.

VALUES CANNOT BECOME COMMANDS. Every value must match its own strict pattern, here and again on the node. The command
sent is fixed text plus two base64 words (the install script and the values as JSON), so no shell reads a value.

NO KEY PASSES THROUGH HERE. The step sends the secret's NAME; the watcher's launcher reads it on the node, in memory.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import shutil
import zlib
from pathlib import Path
from typing import Callable, Optional

from . import nodewatcher_install as on_node
from .gcprender import GcpPlan, names
from .manifest import REPO_ROOT

CONTEXT, BUNDLE = "<context:watcher>", "<bundle:watcher>"
#: where a package's own code is, under services/
PACKAGES = {"content": "content/content", "mnembook": "mnembook/mnembook", "index": "index/index"}
OPS = ("push-watcher.py", "watcher-launch.py", "mnem-index-push-node.service", "watcher-deps.lock",
       "build-watcher-bundle.py")
INSTALLER = Path(__file__).with_name("nodewatcher_install.py")
#: the node's own Debian and Python, so what is built and tried there runs on the node
BUILDER = "python:3.11-slim-bookworm"
_SKIP = shutil.ignore_patterns("__pycache__", "*.pyc", ".*", "BUILD.json")
_NAME = r"[a-z]([-a-z0-9]{0,61}[a-z0-9])?"
_ZONE = r"[a-z]+-[a-z]+[0-9]{1,2}-[a-z]"
Run = Callable[[list], "tuple[int, str]"]


class NodeWatcherError(RuntimeError):
    """The watcher was not packed or not installed; the message says what runs on the node now."""


# ---- pack ------------------------------------------------------------------------------------------------

def _digest(folder: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(folder.rglob("*"), key=lambda p: p.relative_to(folder).as_posix()):
        if p.is_file():
            data = p.read_bytes()
            h.update(f"{p.relative_to(folder).as_posix()}\0{len(data)}\0".encode() + data)
    return h.hexdigest()


def stage(dest: Path, source: str, *, services: Optional[Path] = None) -> tuple[Path, str]:
    """Lay the build's folder out at `dest`; returns it and its tag. `source` is gs://<artifacts>/watcher."""
    if not re.fullmatch(on_node.SOURCE, source):
        raise NodeWatcherError("the place for the watcher's bundle is not a bucket's watcher folder")
    services, dest = Path(services or REPO_ROOT / "services"), Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    try:
        for name, where in PACKAGES.items():
            shutil.copytree(services / where, dest / name, ignore=_SKIP)
        for name in OPS:
            shutil.copyfile(services / "index" / "ops" / name, dest / name)
        (dest / "_wheels").mkdir()
        pin = (services / "_wheels" / "mnem-core.txt").read_text()
        version = re.search(r"^mnem-core==([^\s]+)", pin, re.M).group(1)
        for name in ("mnem-core.txt", f"mnem_core-{version}-py3-none-any.whl"):
            shutil.copyfile(services / "_wheels" / name, dest / "_wheels" / name)
    except (OSError, AttributeError) as e:
        raise NodeWatcherError(f"this checkout lacks part of the watcher ({e}); nothing was built") from None
    tag = "arann-watcher-" + hashlib.sha256(f"{source}\n{BUILDER}\n{_digest(dest)}".encode()).hexdigest()[:40]
    (dest / "cloudbuild.json").write_text(json.dumps({
        "steps": [{"name": BUILDER, "entrypoint": "python3",
                   "args": ["-B", "build-watcher-bundle.py", ".", "/tmp/watcher", "--upload", source]}],
        "timeout": "1200s", "tags": [tag], "options": {"logging": "GCS_ONLY"}}, indent=1) + "\n")
    return dest, tag


def bundle(tag: str, *, project: str, region: str, account: str, run: Run) -> str:
    """The sha256 the newest good build of exactly this source reported."""
    rc, out = run(["gcloud", "builds", "list", "--region", region, "--project", project, "--filter",
                   f"tags={tag} AND status=SUCCESS", "--sort-by=~createTime", "--limit=5", "--format=json", "--quiet"])
    try:
        builds = json.loads(out) if rc == 0 else None
        for b in builds:
            if tag not in b["tags"] or b["status"] != "SUCCESS" or not b["serviceAccount"].endswith(f"/{account}"):
                continue
            sha = base64.b64decode(b["results"]["buildStepOutputs"][0], validate=True).decode().strip()
            if re.fullmatch(on_node.SHA, sha):
                return sha
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise NodeWatcherError("cannot read from Cloud Build which watcher was packed; nothing was sent to the "
                               "node") from None
    raise NodeWatcherError("this release's watcher is not packed yet (the step `image-watcher`); nothing was sent to "
                           "the node")


def resolve(argv: list, plan: GcpPlan, *, data: Path, run: Run) -> list:
    """Fill in the two placeholders of the plan that are this module's; any other argv comes back as it is."""
    if not any(CONTEXT in a or BUNDLE in a for a in argv):
        return argv
    s, n = plan.settings, names(plan.deployment, plan.settings)
    folder, tag = stage(Path(data) / "gcp" / "context" / s.project / "watcher", f"gs://{n['artifacts']}/watcher")
    out = [a.replace(CONTEXT, str(folder)) for a in argv]
    if any(BUNDLE in a for a in out):
        sha = bundle(tag, project=s.project, region=s.region, account=n["sa"]("build"), run=run)
        out = [a.replace(BUNDLE, sha) for a in out]
    return out


# ---- install -----------------------------------------------------------------------------------------------

def parse(cmd: list) -> tuple[dict, str, str, str]:
    """The step's words, each checked: ({bundle, source, env}, node, zone, project)."""
    if len(cmd) != 10 or cmd[:2] != ["arann", "node-watcher"] or cmd[6] != "--project" or cmd[8] != "--env" \
            or not all(isinstance(a, str) for a in cmd):
        raise NodeWatcherError("the node-watcher step is not in the form the plan writes")
    sha, source, node, zone, project, listed = cmd[2], cmd[3], cmd[4], cmd[5], cmd[7], cmd[9]
    for what, value, pattern in (("node", node, _NAME), ("zone", zone, _ZONE),
                                 ("project", project, on_node.SETTINGS["PROJECT"])):
        if not re.fullmatch(pattern, value):
            raise NodeWatcherError(f"the {what} is not a valid name")
    pairs = [p.partition("=") for p in listed[3:].split("|")] if listed.startswith("^|^") else []
    env = {k: v for k, _, v in pairs}
    if len(env) != len(pairs) or env.get("PROJECT") != project:
        raise NodeWatcherError("the settings are not the plan's: one is given twice, or names another project")
    try:
        return on_node.check({"bundle": sha, "source": source, "env": env}), node, zone, project
    except on_node.Refused as e:
        raise NodeWatcherError(f"{e}; nothing was sent to the node") from None


def remote_command(wanted: dict) -> str:
    """Fixed text and two base64 words. Python reads both; the shells on the way see only letters and digits."""
    script = base64.b64encode(zlib.compress(INSTALLER.read_bytes(), 9)).decode()
    values = base64.b64encode(json.dumps(wanted, sort_keys=True).encode()).decode()
    return ("sudo -n /usr/bin/python3 -I -c 'import base64,sys,zlib;"
            "exec(compile(zlib.decompress(base64.b64decode(sys.argv[1])),\"node-watcher\",\"exec\"))' "
            f"{script} {values}")


def _result(out: str) -> Optional[dict]:
    for line in reversed(out.splitlines()):
        if line.startswith(on_node.RESULT):
            try:
                got = json.loads(line[len(on_node.RESULT):])
            except (ValueError, binascii.Error):
                return None
            return got if isinstance(got, dict) and isinstance(got.get("result"), str) else None
    return None


def step(cmd: list, *, run: Run, say: Callable[[str], None] = print) -> dict:
    """Run the step. Returns what to record; raises, saying what the node runs now, when the new one does not work."""
    wanted, node, zone, project = parse(list(cmd))
    rc, out = run(["gcloud", "compute", "ssh", node, "--zone", zone, "--project", project, "--tunnel-through-iap",
                   "--quiet", "--command", remote_command(wanted)])
    got, sha = _result(out), wanted["bundle"][:12]
    if got is None:
        last = ([x for x in on_node.scrub(out).splitlines() if x.strip()] or [f"exit {rc}"])[-1][:300]
        raise NodeWatcherError(f"no answer from {node} about the watcher ({last}). It may or may not have been "
                               f"changed; run this again: it finishes what was started, or changes nothing")
    if rc == 0 and got["result"] in ("running", "unchanged") and got.get("bundle") == wanted["bundle"]:
        how = f"watcher {sha} is running on {node}" + (", nothing to change" if got["result"] == "unchanged" else "")
        say(f"  {how}")
        return {"how": how, "command": list(cmd), "release": str(got.get("release"))}
    why = "; ".join(on_node.scrub(str(got[k])) for k in ("error", "log") if got.get(k)) \
        or "it finished no cycle in time"
    if got["result"] == "went-back":
        now = f"went back to the previous version ({str(got.get('back_to_bundle'))[:12]}), " + (
            "which is running" if got.get("back_works") else "but it has not finished a cycle either: the index is not "
            "being kept up to date")
    else:
        now = {"stopped": "there was no earlier version to go back to, so no watcher runs on the node now",
               "not-working": "it is the version that worked before, so it stays, and the service keeps trying",
               "refused": "the watcher on the node was not changed",
               }.get(got["result"], "run this again: it finishes what was started, or changes nothing")
    raise NodeWatcherError(f"watcher {sha} is not running on {node}: {now}. Why: {why}")
