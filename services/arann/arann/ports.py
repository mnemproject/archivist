"""Port blocks: several arann deployments on one machine (docs/chain-console-plan.md F2.2, arann plan A11).

The local manifest names its ports as `{port:N}`: N is the port in block 0, the one every arann
deployment has used so far (4443, 8081, 9944, 30333, 8066, 8067, 8070, 8072, 8073, 8074). A deployment's `spec.portOffset`
moves every `{port:N}` to N + offset. `arann init` asks this module for an offset and writes it into the
deployment's manifest. A manifest written before this change has literal ports and no offset, and behaves
exactly as before.

The registry is `$ARANN_HOME/_arann/ports.json`: `{"format": "arann-ports/1", "blocks": {"<dep>": k}}`.
Block k is offset `k * STEP`. A block is given out only when:

- no other deployment holds it (in the registry, or implicitly: a deployment folder with a manifest but
  no registry entry is a deployment from before blocks, and holds block 0);
- every port it would use stays below the OS's ephemeral range;
- nothing on this machine is listening on any of them right now.

Writes are atomic, under an exclusive lock on the registry, so two `arann init`s cannot take one block.
Releasing a block (`release`) only forgets it; it stops nothing.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import socket
from pathlib import Path
from typing import Callable, Iterable, Optional

#: 100: block 1 is 4543, 8166, 10044, 30433 …; 25 blocks fit under the ceiling
STEP = 100
#: the lowest ephemeral port on macOS and in Linux's default range is 32768/49152; stay under 32768
CEILING = 32768
FORMAT = "arann-ports/1"
#: the ports block 0 uses, as the template names them
TEMPLATE_PORTS = (4443, 8066, 8067, 8070, 8072, 8073, 8074, 8075, 8076, 8077, 8078, 8081, 9944, 30333)
#: the four local custodian-console services' ports in block 0 (console-auth, -hand, -session, the web app)
CONSOLE_PORTS = (8075, 8076, 8077, 8078)


class PortError(RuntimeError):
    """No block could be given out, or the registry is unreadable; the message says which."""


def registry_path(home: Path) -> Path:
    return Path(home) / "_arann" / "ports.json"


def _read(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {"format": FORMAT, "blocks": {}}
    except (OSError, ValueError) as e:
        raise PortError(f"the port registry {path} cannot be read ({type(e).__name__}); fix or move it aside") from None
    if not isinstance(raw, dict) or raw.get("format") != FORMAT or not isinstance(raw.get("blocks"), dict):
        raise PortError(f"the port registry {path} is not an {FORMAT} file")
    bad = [k for k, v in raw["blocks"].items() if not (isinstance(v, int) and not isinstance(v, bool) and v >= 0)]
    if bad:
        # named, never silently dropped (the next write would otherwise erase them and hand their ports out)
        raise PortError(f"the port registry {path} has entries that are not block numbers: {', '.join(map(str, bad))}")
    return {"format": FORMAT, "blocks": dict(raw["blocks"])}


def blocks(home: Path) -> dict[str, int]:
    return dict(_read(registry_path(home))["blocks"])


def offset_for(home: Path, deployment: str) -> Optional[int]:
    k = blocks(home).get(deployment)
    return None if k is None else k * STEP


def _bind_in_use(port: int) -> bool:
    """True when something on this machine holds the port (a bind to 127.0.0.1 fails)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return False
    except OSError as e:
        return e.errno in (errno.EADDRINUSE, errno.EACCES)
    finally:
        s.close()


#: what `allocate` asks by default; looked up at CALL time, so a test suite can stand in for the machine
port_in_use = _bind_in_use


def _unregistered_offsets(home: Path, known: Iterable[str]) -> dict[str, int]:
    """Deployment folders with a manifest but no registry entry, and the offset each one's manifest says it
    uses: 0 for a manifest from before blocks (literal ports), else its own `spec.portOffset`. A registry
    moved aside or a hand-set offset is still seen, so a new block never lands on a deployment's ports."""
    out: dict[str, int] = {}
    try:
        names = sorted(os.listdir(home))
    except FileNotFoundError:
        return out
    known = set(known)
    for n in names:
        if n.startswith("_") or n in known:
            continue
        y = Path(home) / n / "arann" / "arann.yaml"
        if not y.is_file():
            # a folder holding anything (its manifest moved aside to be re-made) still lives on its ports:
            # count it on block 0, the only block a deployment without a registry entry can have come from
            try:
                if any((Path(home) / n / "arann").iterdir()):
                    out[n] = 0
            except OSError:
                pass
            continue
        off = 0
        try:
            import yaml
            raw = yaml.safe_load(y.read_text())
            v = ((raw or {}).get("spec") or {}).get("portOffset", 0)
            off = v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
        except Exception:  # noqa: BLE001 — an unreadable manifest is counted on block 0, the safe guess
            off = 0
        out[n] = off
    return out


def _choose(held: dict, others: dict[str, int], base: list[int], in_use: Callable[[int], bool]) -> int:
    taken = set(held.values()) | {o // STEP for o in others.values() if o % STEP == 0}
    used = {p + t * STEP for t in set(held.values()) for p in base} | {p + o for o in others.values() for p in base}
    k = 0
    while True:
        if max(base) + k * STEP >= CEILING:
            raise PortError(f"no free port block below {CEILING}: {len(taken)} deployments already hold one")
        mine = {p + k * STEP for p in base}
        if k not in taken and not (mine & used) and not any(in_use(p) for p in sorted(mine)):
            return k
        k += 1


def _existing(home: Path, deployment: str, held: dict) -> Optional[int]:
    """The offset an UNREGISTERED deployment already lives on, when its folder holds anything: a deployment
    from before blocks (or one whose manifest was moved aside to be re-made, as `up`'s stale-manifest note
    advises). It keeps that block, because its founding record, its watchlist, the vault's endpoints and the
    room's seat all name those ports. None for a deployment that does not exist yet."""
    own = Path(home) / deployment / "arann"
    try:
        if not own.is_dir() or not any(own.iterdir()):
            return None
    except OSError:
        return None
    off = _unregistered_offsets(home, set(held) - {deployment}).get(deployment, 0) if (own / "arann.yaml").is_file() else 0
    if off % STEP or (off // STEP) in held.values():
        raise PortError(f"{deployment} already lives on offset {off}, which another deployment's block holds; "
                        f"fix its manifest's portOffset or the registry by hand")
    return off


def peek(home: Path, deployment: str, *, ports: Iterable[int] = TEMPLATE_PORTS,
         in_use: Optional[Callable[[int], bool]] = None) -> int:
    """The offset `allocate` would give now, WITHOUT recording it (for a plan that writes nothing)."""
    base = sorted(set(int(p) for p in ports))
    held = blocks(home)
    if deployment in held:
        return held[deployment] * STEP
    mine = _existing(home, deployment, held)
    if mine is not None:
        return mine
    return _choose(held, _unregistered_offsets(home, list(held) + [deployment]), base,
                   in_use or port_in_use) * STEP


def allocate(home: Path, deployment: str, *, ports: Iterable[int] = TEMPLATE_PORTS,
             in_use: Optional[Callable[[int], bool]] = None) -> int:
    """The deployment's offset: its existing block, or the lowest free one (recorded before returning)."""
    in_use = in_use or port_in_use
    base = sorted(set(int(p) for p in ports))
    path = registry_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name("ports.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reg = _read(path)
        held = reg["blocks"]
        if deployment in held:
            return held[deployment] * STEP
        mine = _existing(home, deployment, held)
        if mine is not None:
            k = mine // STEP                      # registered where it already lives
        else:
            k = None
        try:
            k = k if k is not None else _choose(held, _unregistered_offsets(home, list(held) + [deployment]), base, in_use)
        except PortError as e:
            raise PortError(f"{deployment}: {e}") from None
        held[deployment] = k
        tmp = path.with_name(f".ports.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"format": FORMAT, "blocks": held}, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
        return k * STEP


def release(home: Path, deployment: str) -> bool:
    path = registry_path(home)
    if not path.exists():
        return False
    with open(path.with_name("ports.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reg = _read(path)
        if deployment not in reg["blocks"]:
            return False
        del reg["blocks"][deployment]
        tmp = path.with_name(f".ports.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(reg, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
        return True


def offset_of(home: Path, deployment: str) -> int:
    """The offset a deployment lives on now: its registry block, else its own manifest's `spec.portOffset`, else 0
    (a deployment from before blocks)."""
    k = blocks(home).get(deployment)
    if k is not None:
        return k * STEP
    return _unregistered_offsets(home, []).get(deployment, 0)


def console_clashes(offset: int, taken: Iterable[int] = (), *, in_use: Optional[Callable[[int], bool]] = None) -> list[int]:
    """The console ports (block `offset`) that something on this machine already listens on although the deployment's
    manifest does not use them: an older deployment, from before the console, never had these ports checked, so the
    console's install would find them taken. `taken` is every port the manifest names (those the doctor checks as
    the service's own, with its owner known)."""
    in_use = in_use or port_in_use
    names = {int(p) for p in taken}
    return [p + offset for p in CONSOLE_PORTS if p + offset not in names and in_use(p + offset)]


def clash_advice(port: int, *, manifest_readable: bool = True, deployment: str = "<deployment>") -> str:
    who = ("is held by another program" if manifest_readable else
           "is in use (this deployment's manifest cannot be read, so it may be its own console: arann status says)")
    return (f"port {port} {who}, and the custodian console needs it. Find it with "
            f"`lsof -nP -iTCP:{port} -sTCP:LISTEN`, stop it (or move it to another port); an older manifest gets the "
            f"console's services with `arann init {deployment} --refresh`, then install the console")
