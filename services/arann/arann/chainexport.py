"""The chain's history, saved from the chain node into the archive's artifacts bucket: what makes a copy on a disk a full one.

It runs `backup-blocks.sh` (skills/metarium-chain-deployment/assets) on the node, once, just before a copy (`diskcopies`).
Nothing is installed there and nothing runs on a timer. Each run adds one range of finalized blocks under `blocks/ranges/`
and never changes one that is there.

THE NODE STOPS while its database is read, and the script starts it again whatever happens. So `save` looks at the chain
before and after, and does not return until it makes and finalises blocks again (`NodeDown` when it does not).

THE SCRIPT IS SENT EACH TIME, over stdin, and run by root from a fresh folder of root's once its sha256 is what was sent.
Never from /opt/mnem: the node's own user owns that. Its output goes to a file there, so that a line that drops cannot end
it between stopping the node and starting it.
"""
from __future__ import annotations

import dataclasses
import hashlib
import re
import shlex
import subprocess
from pathlib import Path
from typing import Callable, Optional

from . import chainnode as cn
from .gcprender import names, node_exports_only
from .manifest import REPO_ROOT

SCRIPT = REPO_ROOT / "skills" / "metarium-chain-deployment" / "assets" / "backup-blocks.sh"
#: the first run of a long chain writes all of it; `--ssh-flag` below ends a dead line long before this
TIMEOUT = 6 * 3600
READER, WRITER = "roles/storage.objectViewer", "roles/storage.objectCreator"

Run = Callable[..., "tuple[int, str]"]                       # run(argv, stdin=None) -> (exit code, what it said)


class ExportError(RuntimeError):
    """The history was not saved, and the chain works. `command`: what helps, when it is not only another try."""

    def __init__(self, text: str, command: Optional[str] = None):
        super().__init__(text)
        self.command = command


class NodeDown(RuntimeError):
    """The chain was not seen working after the export."""

    def __init__(self, text: str, command: str):
        super().__init__(text)
        self.command = command


@dataclasses.dataclass(frozen=True)
class Place:
    deployment: str
    vm: str
    zone: str
    project: str
    bucket: str
    account: str                                             # the node's service account

    @classmethod
    def of(cls, dep: str, settings) -> "Place":
        n = names(dep, settings)
        return cls(dep, n["node"], settings.node_zone, settings.project, n["artifacts"], n["sa"]("node"))

    def ssh(self, command: str) -> list:
        return ["gcloud", "compute", "ssh", self.vm, "--zone", self.zone, "--project", self.project, "--tunnel-through-iap",
                "--quiet", "--ssh-flag=-oServerAliveInterval=30", "--ssh-flag=-oServerAliveCountMax=10", "--command", command]

    @property
    def start(self) -> str:
        """The person's own command to start a node that stayed down."""
        return shlex.join(["gcloud", "compute", "ssh", self.vm, "--zone", self.zone, "--project", self.project,
                           "--tunnel-through-iap", "--command", "sudo systemctl restart mnem-node"])


def gcloud(argv: list, stdin: Optional[bytes] = None) -> "tuple[int, str]":      # pragma: no cover - the real thing
    kw = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=TIMEOUT if stdin else 120, **kw)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, f"gcloud did not finish ({type(e).__name__})"
    return p.returncode, p.stdout.decode("utf-8", "replace")


# ---- the grant ----------------------------------------------------------------------------------------------------------

def grant(policy: object, bucket: str, account: str) -> "tuple[bool, list]":
    """(may the node add history?, what else it may do on the bucket than read it and add under blocks/ranges/)."""
    who, only = f"serviceAccount:{account}", node_exports_only(bucket)
    may, more = False, []
    for b in (policy.get("bindings") or []) if isinstance(policy, dict) else []:
        members = b.get("members") or []
        if who not in members and not {"allUsers", "allAuthenticatedUsers"} & set(members):
            continue
        said = (b.get("condition") or {}).get("expression")
        if who in members and b.get("role") == WRITER and said == only:
            may = True
        elif who not in members or b.get("role") != READER or said:
            more.append(f"{b.get('role')}" + (f" where {said}" if said else " on the whole bucket")
                        + ("" if who in members else " for everyone"))
    return may, sorted(more)


def _may_write(p: Place, run: Run) -> None:
    """Refused before the node is stopped. An answer that cannot be read stops nothing: the upload itself will tell."""
    import json
    rc, out = run(["gcloud", "storage", "buckets", "get-iam-policy", f"gs://{p.bucket}", "--project", p.project,
                   "--format=json"])
    try:
        policy = json.loads(out[out.index("{"):]) if rc == 0 else None
    except ValueError:
        policy = None
    if isinstance(policy, dict) and not grant(policy, p.bucket, p.account)[0]:
        raise _no_grant(p)


def _no_grant(p: Place) -> ExportError:
    return ExportError("this archive was installed before its chain node could save the history, and needs one small "
                       "permission for it. Run apply once, then copy again", f"arann apply {p.deployment} --only chain-node")


# ---- the export -----------------------------------------------------------------------------------------------------------

def remote(p: Place, sha: str) -> str:
    """Fixed text, and two values that can hold only letters, digits, dots, dashes and underscores."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,62}", p.bucket) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ExportError("the bucket's name is not one arann writes")
    return ("sudo -n /bin/bash -c 'set -u; umask 077; cd /; d=$(mktemp -d /root/arann-export.XXXXXXXX) || exit 1; "
            'trap "rm -rf -- $d" EXIT; cat > "$d/run.sh"; '
            f'if [ "$(sha256sum "$d/run.sh" | cut -c1-64)" != {sha} ]; then echo "arann-export refused -"; exit 1; fi; '
            f'env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LC_ALL=C MNEM_BUCKET={p.bucket} RANGES=1 FULL=0 '
            '/bin/bash "$d/run.sh" > "$d/log" 2>&1 < /dev/null; rc=$?; tail -n 25 "$d/log"; '
            'echo "arann-export $rc $(systemctl is-active mnem-node)"\'')


def _why(p: Place, rc: str, out: str) -> ExportError:
    if rc == "refused":
        return ExportError("the program that saves it did not arrive whole at the chain node, and was not run")
    if "another backup-blocks run holds" in out:
        return ExportError("the chain node is still saving it from an earlier try. Wait a few minutes, then copy again")
    if re.search(r"upload of \S+ failed \(HTTP 403\)", out):
        return _no_grant(p)
    if re.search(r"No space left|ENOSPC", out):
        return ExportError("the chain node has no room to write it out")
    return ExportError(f"the chain node could not save it ({cn._last(re.sub(r'(?m)^arann-export .*$', '', out))})")


def save(p: Place, *, look: Callable[[], cn.Live], run: Run, sleep, clock, script: Path = SCRIPT) -> int:
    """Save what is finalized now. Returns the last block the bucket then holds. Raises `ExportError`, with the chain seen
    working, or `NodeDown`."""
    body = script.read_bytes()
    command = remote(p, hashlib.sha256(body).hexdigest())
    before = look()
    _may_write(p, run)
    try:
        _rc, out = run(p.ssh(command), body)
    finally:                                                 # whatever was said, the node may have been stopped
        try:
            cn._watch(before, look, sleep=sleep, clock=clock)
        except cn.ChainNodeError as e:
            raise NodeDown(str(e), p.start) from None
    said = re.findall(r"^arann-export (\d+|refused) (\S+)\s*$", out, re.M)
    if not said:
        raise ExportError(f"the chain node did not say whether it was saved ({cn._last(out)})")
    done = (re.findall(r"^uploaded range \d{9}-(\d{9}) ", out, re.M)
            or re.findall(r"no new finalized blocks \(last range ends at (\d+),", out))
    if said[-1][0] != "0" or not done:
        raise _why(p, said[-1][0], out)
    return int(done[-1])
