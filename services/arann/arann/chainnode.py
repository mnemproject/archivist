"""Which program the chain's node runs on its VM, and moving it to a newer build of Metarium and back.

This is the half of a chain upgrade that CAN be undone. The runtime (the chain's rules, `System.set_code`) cannot, so
it comes after, and only once the new program has been seen making and finalising blocks on the old rules.

  direction   may this build be put on this chain at all? "The commit differs" is not "newer": the runtime's own
              spec_version, read from the live chain, decides.
  move        a snapshot of the chain's disk, then the VM's two settings (object and sha256) in ONE change, then the
              VM's own start script, which refuses a program whose sha256 is not the setting's. Then the program that
              really runs is read back and the chain is watched. Anything wrong: the old settings again, and the same
              checks of the old program.

What is running is `$data/chain/running.json`. `build.json` beside it keeps naming the build the GENESIS was made from
and is never rewritten. A move that was cut off leaves `$data/chain/moving.json`, which holds the way back; the next
`move` finishes or undoes it. The node stops for the time a restart takes: with one validator, no block is made then.
"""
from __future__ import annotations

import dataclasses
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import chain, journal as jr
from .nodebuild import _plain

RUNNING, MOVING = "running.json", "moving.json"
FORMAT = "arann-chain-node/1"
KEYS = ("mnem-binary", "arann-binary-sha256")
_SHA = re.compile(r"[0-9a-f]{64}")
_OBJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,200}")
WAIT, POLL = 420.0, 6.0
#: blocks past the head seen after the restart: enough that this program made and finalised them itself
BLOCKS = 3

Run = Callable[[list], "tuple[int, str]"]


class ChainNodeError(RuntimeError):
    """`back`: True, the old program is running again; False, it is not; None, nothing was changed."""
    back: Optional[bool] = None

    def __init__(self, text: str, back: Optional[bool] = None):
        super().__init__(text)
        self.back = back


@dataclasses.dataclass(frozen=True)
class Program:
    """An object in the archive's artifacts bucket, and its sha256."""
    object: str
    sha256: str

    def __post_init__(self):
        if not (isinstance(self.object, str) and _OBJECT.fullmatch(self.object) and ".." not in self.object):
            raise ChainNodeError("the node program's name is not one arann writes")
        if not (isinstance(self.sha256, str) and _SHA.fullmatch(self.sha256)):
            raise ChainNodeError("the node program has no valid sha256")


@dataclasses.dataclass(frozen=True)
class Node:
    vm: str
    disk: str
    zone: str
    project: str


@dataclasses.dataclass(frozen=True)
class Live:
    genesis: str
    best: int
    finalized: int
    spec_name: str
    spec_version: int


def live(url: str, rpc: Optional[Callable] = None) -> Live:
    call = rpc or chain.rpc
    got = chain.info(url, call)
    v = call(url, "state_getRuntimeVersion")
    if not isinstance(v, dict) or not isinstance(v.get("specName"), str) or type(v.get("specVersion")) is not int:
        raise ChainNodeError("the chain did not say which version of its rules it runs")
    return Live(got.genesis, got.best, got.finalized, v["specName"], v["specVersion"])


def direction(build: dict, now: Live) -> str:
    """'runtime': the program, then the rules. 'program': the program only, as this Metarium left the rules' number
    alone (the chain refuses an equal one). Raises for another chain's build, and for an older one."""
    name, spec = build.get("spec_name"), build.get("spec_version")
    if not isinstance(name, str) or type(spec) is not int:
        raise ChainNodeError("the build does not say which chain and version it is for")
    if name != now.spec_name:
        raise ChainNodeError(f"this build is for the chain {_plain(name, 60)}, and yours is {_plain(now.spec_name, 60)}. "
                             f"Nothing was changed")
    if spec < now.spec_version:
        raise ChainNodeError(f"this build is OLDER than your chain (version {spec}, and the chain runs "
                             f"{now.spec_version}). Nothing was changed")
    return "runtime" if spec > now.spec_version else "program"


# ---- records ---------------------------------------------------------------------------------------------------------

def _load(path: Path) -> Optional[dict]:
    try:
        body = json.loads(path.read_text())
        if not isinstance(body, dict) or body.get("format") != FORMAT:
            raise ValueError("another format")
        return body
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ChainNodeError(f"cannot read {path} ({e}); nothing was changed") from None


def running(root: Path) -> Optional[dict]:
    """{program, sha256, build, commit, previous}: what `move` last left running; None for a node never moved."""
    return _load(Path(root) / RUNNING)


# ---- the VM ----------------------------------------------------------------------------------------------------------

def _last(out: str) -> str:
    return _plain(([ln for ln in str(out).splitlines() if ln.strip()] or ["no output"])[-1])


def _settings(node: Node, run: Run) -> Program:
    """What the VM is told to run, from Google."""
    rc, out = run(["gcloud", "compute", "instances", "describe", node.vm, "--zone", node.zone, "--project",
                   node.project, "--format=json(status,metadata.items)"])
    if rc:
        raise ChainNodeError(f"Google did not describe the chain's VM {node.vm} ({_last(out)})")
    try:
        body = json.loads(out)
        items = {i["key"]: i.get("value") for i in body["metadata"]["items"]}
    except (ValueError, KeyError, TypeError):
        raise ChainNodeError(f"the VM {node.vm} has no settings arann can read") from None
    if body.get("status") != "RUNNING":
        raise ChainNodeError(f"the chain's VM {node.vm} is not running ({_plain(body.get('status'), 40)}). "
                             f"Start it first")
    return Program(items.get(KEYS[0]), items.get(KEYS[1]))


def _set(node: Node, p: Program, run: Run) -> None:
    """Both settings in one change: a name with the other's sha256 is a node that will not start."""
    rc, out = run(["gcloud", "compute", "instances", "add-metadata", node.vm, "--zone", node.zone, "--project",
                   node.project, "--metadata", f"{KEYS[0]}={p.object},{KEYS[1]}={p.sha256}"])
    if rc:
        raise ChainNodeError(f"Google did not accept the VM's new settings ({_last(out)})")
    if _settings(node, run) != p:
        raise ChainNodeError("the VM's settings are not what was just written")


#: fixed text, no value in it. The script runner reports success whatever the script did, so the answer is what is
#: installed and whether it is active, never an exit code
_RESTART = ("sudo -n google_metadata_script_runner startup >/dev/null 2>&1; "
            "echo arann-node $(sudo -n sha256sum /opt/mnem/metarium-node | cut -c1-64) "
            "$(systemctl is-active mnem-node)")


def _restart(node: Node, p: Program, run: Run) -> None:
    rc, out = run(["gcloud", "compute", "ssh", node.vm, "--zone", node.zone, "--project", node.project,
                   "--tunnel-through-iap", "--quiet", "--command", _RESTART])
    said = re.findall(r"^arann-node ([0-9a-f]{64}) (\S+)\s*$", out, re.M)
    if not said:
        raise ChainNodeError(f"the VM did not say what it runs now ({_last(out)})")
    sha, state = said[-1]
    if sha != p.sha256:
        raise ChainNodeError("the VM still has another program installed: its start script refused this one, or could "
                             "not fetch it")
    if state not in ("active", "activating"):
        raise ChainNodeError(f"the program was installed and did not start ({_plain(state, 40)})")


def _watch(before: Live, look: Callable[[], Live], *, sleep, clock) -> Live:
    """The same chain, the same rules, nothing lost, and BLOCKS new blocks made and finalised."""
    until, first, last = clock() + WAIT, None, "it does not answer"
    while True:
        try:
            now = look()
        except Exception as e:  # noqa: BLE001 — restarting: every way of not answering is the same here
            now, last = None, f"it does not answer ({type(e).__name__})"
        if now is not None:
            if now.genesis != before.genesis:
                raise ChainNodeError("the node answers for ANOTHER chain")
            if (now.spec_name, now.spec_version) != (before.spec_name, before.spec_version):
                raise ChainNodeError("the chain's rules changed while only its program was being moved")
            if now.finalized >= before.finalized:
                first = first or now
                if now.best >= first.best + BLOCKS and now.finalized >= first.best + 1:
                    return now
                last = f"block {now.best}, finalised {now.finalized}"
            else:
                last = f"it is at finalised block {now.finalized}, behind {before.finalized}"
        if clock() >= until:
            raise ChainNodeError(f"the chain did not carry on within {int(WAIT // 60)} minutes: {last}")
        sleep(POLL)


# ---- moving ----------------------------------------------------------------------------------------------------------

def snapshot_name(node: Node, p: Program, at: int) -> str:
    """With the block it was taken at: an earlier try's snapshot of an older chain is never taken for this one's."""
    return f"{node.disk[:38]}-{p.sha256[:8]}-{at}"


def _steady(run: Run) -> Run:
    """A gcloud that hangs or cannot start is a step that failed, so the way back still runs."""
    def go(cmd: list) -> "tuple[int, str]":
        try:
            return run(cmd)
        except (OSError, subprocess.SubprocessError) as e:
            return 1, f"gcloud did not finish ({type(e).__name__})"
    return go


def _snapshot(node: Node, name: str, run: Run) -> None:
    rc, out = run(["gcloud", "compute", "snapshots", "create", name, "--source-disk", node.disk,
                   "--source-disk-zone", node.zone, "--project", node.project])
    if rc and "already exists" not in out:
        raise ChainNodeError(f"no snapshot of the chain's disk could be made ({_last(out)}). Nothing was changed")
    rc, out = run(["gcloud", "compute", "snapshots", "describe", name, "--project", node.project,
                   "--format=value(status)"])
    if rc or out.strip() != "READY":
        raise ChainNodeError(f"the snapshot {name} is not ready ({_last(out)}). Nothing was changed; run this again")


def move(root: Path, node: Node, to: Program, *, build: Optional[str], commit: Optional[str], look: Callable[[], Live],
         run: Run, say: Callable[[str], None] = print, sleep=time.sleep, clock=time.monotonic) -> Optional[dict]:
    """Move the node to `to`. Returns running.json's body, or None when it already ran and works. Raises ChainNodeError
    with `back` saying what runs now. Safe to run again after any interruption."""
    root, run = Path(root), _steady(run)
    has, cut, now = _settings(node, run), _load(root / MOVING), running(root)
    if cut:
        old, before = Program(**cut["old"]), Live(**cut["before"])
        if has not in (old, Program(**cut["new"])):
            raise ChainNodeError("the VM's settings were changed by something other than arann since a move was cut off. "
                                 "Nothing was changed")
        if Program(**cut["new"]) != to:                       # another target now: finish going back first
            say("  an earlier move was cut off; going back to the program that ran before it")
            _back(root, node, old, before, look, run=run, sleep=sleep, clock=clock, why="an earlier move was cut off")
            cut, has = None, old
    if not cut:
        try:
            before = look()
        except Exception as e:  # noqa: BLE001
            raise ChainNodeError(f"the chain does not answer ({type(e).__name__}), so it is not moved now") from None
        old = has
        if old == to:
            _watch(before, look, sleep=sleep, clock=clock)
            if now and now["sha256"] == to.sha256:
                return None
            return _record(root, to, old, build, commit, None)
        name = snapshot_name(node, to, before.finalized)
        say(f"  a snapshot of the chain's disk first: {name}")
        _snapshot(node, name, run)
        jr._write_atomic(root / MOVING, {"format": FORMAT, "old": dataclasses.asdict(old), "snapshot": name,
                                         "new": dataclasses.asdict(to), "before": dataclasses.asdict(before)})
        cut = {"snapshot": name}
    try:
        say("  giving the node its new program; the chain pauses while it restarts")
        _set(node, to, run)
        _restart(node, to, run)
        say("  watching it make and finalise blocks")
        _watch(before, look, sleep=sleep, clock=clock)
    except ChainNodeError as e:
        _back(root, node, old, before, look, run=run, sleep=sleep, clock=clock, why=str(e), snapshot=cut["snapshot"])
        raise ChainNodeError(f"the new program did not work: {e}. The old one is running again", True) from None
    return _record(root, to, old, build, commit, cut["snapshot"])


def _back(root: Path, node: Node, old: Program, before: Live, look, *, run, sleep, clock, why: str,
          snapshot: str = "") -> None:
    """The old program again, seen working; moving.json stays until it is."""
    try:
        _set(node, old, run)
        _restart(node, old, run)
        _watch(before, look, sleep=sleep, clock=clock)
    except ChainNodeError as e:
        kept = f" The chain's disk as it was is the snapshot {snapshot}." if snapshot else ""
        raise ChainNodeError(f"{why}. Going back did not work either: {e}. YOUR CHAIN MAY BE STOPPED.{kept} Run this "
                             f"again: it goes on from here", False) from None
    (root / MOVING).unlink(missing_ok=True)


def _record(root: Path, to: Program, old: Program, build, commit, snapshot) -> dict:
    body = {"format": FORMAT, "program": to.object, "sha256": to.sha256, "build": build, "commit": commit,
            "previous": dataclasses.asdict(old) if old != to else None, "snapshot": snapshot}
    jr._write_atomic(root / RUNNING, body)
    (root / MOVING).unlink(missing_ok=True)                   # after the record: cut off between, the next run ends it
    return body
