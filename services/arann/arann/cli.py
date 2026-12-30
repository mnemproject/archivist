"""arann — run your own mnem.

    arann ui      [--port 8000]     open the Archivist page: your deployments, their services and updates
    arann init    <deployment>      copy the local manifest template into the deployment folder
    arann doctor  <deployment>      can this machine run it?
    arann fetch   <deployment>      download + checksum-verify the toolchain
    arann up      <deployment>      start what the manifest declares (resident; --session for no units)
    arann status  <deployment>      declared vs running (--json: one record, read by the Reading Room)
    arann room    <deployment>      write the local join the Reading Room reads (begin runs it last)
    arann down    <deployment>      stop everything, in reverse order
    arann env     <deployment>      print the exports as shell `export` lines (--unset to take them out)
    arann logs    <deployment> <service>
    arann ports                     the port block each deployment holds (init gives one; --json)
    arann delete  <deployment> --confirm <deployment> [--stop]   remove its data folder; the vault stays
    arann node join <deployment> --spec <raw.json> --rpc <url> --bootnode <multiaddr> [--full]
                                    a node of someone else's chain here, and nothing else (then: arann up)
    arann cloud-console create-owner|reset-password|reset-2fa|show <deployment> --email E
                                    the logins of a self-host console on your own Google Cloud project, guided
    arann secrets <deployment> list|set|remove [name]   names, places and ages (--json); `set` reads the
                                    value from stdin, never from the command line
    arann keep    <deployment> on|off|status   keep a RESIDENT deployment healthy: a per-user timer runs
                                    `arann keep <deployment> tick` every 5 minutes, which runs
                                    `arann up --resident` unless the deployment was stopped (--json for status)
    arann adopt   <deployment> <tool> <path>   install a locally built binary (until releases publish it)
    arann chain build <deployment>  build the node and runtime in your Google Cloud project, on a temporary VM
    arann chain init <deployment>   make YOUR chain from your recovery phrase (read from stdin or
                                    --phrase-file; never from the command line)
    arann chain info <deployment>   genesis, best and finalized block, sudo — and the genesis check
    arann found   <deployment>      found your archive on your running chain (phrase as for chain init)
    arann recovery-check <deployment>   prove your recovery words alone reopen every book key (K2 drill)
    arann begin   <deployment>      the whole first run: mint your 24 words, confirm them, make the
                                    chain, start everything, found, check recovery. Later runs continue
                                    where it stopped: arann begin <deployment> --existing
    arann chain reset <deployment> --confirm <deployment>   start the chain over after a founding that
                                    could not finish (spec stays, its keys are set aside)
    arann invite  <deployment>      an invite link to the archive's own intake (intake.local); you admit
                                    or decline whoever uses it
    arann init <deployment> --refresh   rewrite arann.yaml from this arann's template (keeps its ports)
    arann sign    <deployment>      sign the archive's acts (from the console) with your recovery words, here;
                                    the browser wallet is the other way
    arann where   <deployment>      what runs where: services, the chain and its validators, sizes on
                                    disk, an open move (--json for one record)
    arann plan-move <deployment> --from <side.yaml> | --to <side.yaml>
                                    the plan for moving the archive here (--from) or to GCP (--to):
                                    every step and the preflight. Changes nothing.
    arann move <deployment> --from <side.yaml> [--abandon]
                                    run (or continue) that move; each chain write and the switch-over wait
                                    for your word. --abandon stops it before the switch-over
    arann retire <deployment> --side <old> --confirm <deployment>   the old side, after a finished move
    arann eval <deployment> --confirm <deployment>   the end-to-end check against the deployment as placed
                                    (writes a book and signs on chain: throwaway deployments only)
    arann pause|resume <deployment> <service>…   hold services back (a move's switch-over)
    arann pause|resume <deployment> --target gcp [--plan]   stop / start the whole cloud side (node VM, Cloud
                                    Run, App Engine), each on your yes; disks, buckets and Datastore are kept
    arann home | checklist <deployment> [--json]   this computer's archives; one cloud archive's services and what each needs
    arann new <name> --project ID --region R --yes   set up a cloud archive here; makes nothing in Google Cloud
    arann install|update <deployment> <service>|--all --yes, rollback <deployment> <service> --yes   one service of the
                                    checklist at a time; exit 3 at a step only you can do (arann/checklist.py)
    arann autopause <deployment> [status | on --hours N | off | wake] --yes   let the chain node sleep while nobody uses a
                                    cloud archive (arann/autopause.py)
    arann copies <deployment> [status --json | connect | setup | copy <disk> --yes]   copies of a cloud archive on your own
                                    encrypted hard disks (arann/diskcopies.py)
    arann backup <deployment> target <folder>|now [--stop]|status|verify   the custody part (vaults, keyring,
                                    secrets, founding record, chainspec, manifest, node keys) and the data part
                                    (chain database, object store, datastore; copied at rest: --stop stops and
                                    restarts a running deployment) to an ENCRYPTED disk, with a sha256
                                    manifest; status is needed, fresh or stale (--json)
    arann backup <deployment> drill [--snapshot S] [--scratch DIR] [--keep-temp]   restore the backup into a
                                    temporary folder and check it opens (read-only; starts nothing; the folder
                                    is removed after); report in <data>/backup/drill.json
    arann backup <deployment> schedule on [--every H] [--stop]|off|status   the data backup on a timer, through
                                    the same code as `now --data`; `--stop` stops and restarts a resident one

Folders: the deployment lives in $ARANN_HOME/<deployment>/arann/ (ARANN_HOME defaults to
~/.mnem-archivist, the deployment registry `mnem-archivist-operator` already keeps); the toolchain is
shared by every deployment in $ARANN_HOME/_arann/tools/.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import shutil
import sys
from importlib import resources
from pathlib import Path

import getpass
import subprocess

from . import chain, controller, doctor, ports, secretstore, toolchain
from .backends import Backend, BackendError, SessionBackend, label_for, resident_backend
from .manifest import (Manifest, ManifestError, host_platform, load, parse, read_yaml, tool_bin,
                       valid_deployment)
from .upgrade import Locked as _UpgradeLocked, upgrade_lock

STATE = "arann-state.json"
CHAIN_SERVICE = "chain"


def chain_rpc(m: Manifest) -> str:
    """The chain's RPC as HTTP, from the manifest's own MNEM_RPC export (one source for the port)."""
    url = m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944")
    return url.replace("ws://", "http://", 1).replace("wss://", "https://", 1)


def home() -> Path:
    h = Path(os.environ.get("ARANN_HOME") or Path.home() / ".mnem-archivist").expanduser().resolve()
    if any(c.isspace() for c in str(h)):
        # the Datastore emulator's launcher runs ${JAVA} unquoted, so a path with a space breaks it
        raise SystemExit(f"ARANN_HOME must not contain spaces: {h}")
    return h


def data_dir(deployment: str) -> Path:
    return home() / deployment / "arann"


def tools_dir() -> Path:
    return home() / "_arann" / "tools"


def manifest_path(deployment: str) -> Path:
    return data_dir(deployment) / "arann.yaml"


def open_written(deployment: str) -> Manifest:
    """The manifest exactly as written in arann.yaml, with no GCP placement over it: for what compares it with
    the template (init --refresh, the stale-manifest note), for env's unset lines, and for apply's chain guard."""
    path = manifest_path(deployment)
    if not path.is_file():
        raise SystemExit(f"no manifest at {path} — run: arann init {deployment}")
    return load(path, deployment=deployment, data=data_dir(deployment), tools_dir=tools_dir())


def open_manifest(deployment: str) -> Manifest:
    path = manifest_path(deployment)
    if not path.is_file():
        raise SystemExit(f"no manifest at {path} — run: arann init {deployment}")
    m = load(path, deployment=deployment, data=data_dir(deployment), tools_dir=tools_dir())
    # the deployment as it RUNS: the parts a finished `arann apply` put on GCP (A7.5, gcpplace.py)
    from . import gcplink, gcpplace
    try:
        placed = gcpplace.read(m.data)
        m = gcpplace.overlay(m, placed) if placed else m
    except gcpplace.PlacementError as e:
        raise SystemExit(f"{e} — fix or remove it to use {deployment}") from None
    try:                                       # hybrid H3b: the tunnel to a cloud node's p2p port, if one is linked
        link = gcplink.read(m.data)
        return gcplink.overlay(m, link) if link and m.service("chain").where == "local" else m
    except gcplink.LinkError as e:
        raise SystemExit(f"{e} — fix or remove it (arann chain link {deployment} --remove)") from None


def _state(m: Manifest) -> dict:
    try:
        return json.loads((m.data / STATE).read_text())
    except (OSError, ValueError):
        return {}


def _mode(backend: str) -> str:
    return "session" if backend == "session" else "resident"


def _write_state(m: Manifest, state: dict) -> None:
    """Atomic and durable: a reader (keep-healthy's tick) never sees a half-written state file, and after a
    crash the file is the old one or the new one, never an empty one."""
    p = m.data / STATE
    tmp = p.with_name(f".{STATE}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w") as f:
            f.write(json.dumps(state) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    fd = os.open(p.parent, os.O_RDONLY)          # the rename itself, on the disk
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save_state(m: Manifest, backend: str, *, up: bool) -> None:
    _write_state(m, {"backend": backend, "up": up})


def backend_for(m: Manifest, *, session: bool | None = None) -> Backend:
    """`up` chooses; every later command uses whatever `up` chose (kept in arann-state.json)."""
    if session is None:
        session = _state(m).get("backend") == "session"
    return SessionBackend(m.data / "run") if session else resident_backend()


def cmd_init(a) -> int:
    dest = manifest_path(a.deployment)
    if dest.exists() and getattr(a, "refresh", False):
        return _refresh_manifest(a.deployment, yes=getattr(a, "yes", False))
    if dest.exists():
        print(f"{dest} already exists; leaving it. (`arann init {a.deployment} --refresh` rewrites it from "
              f"this arann's template, keeping its ports.)")
        return 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    template = resources.files("arann").joinpath("local.yaml").read_text()
    # a port block of its own, so several deployments can run on one machine (arann/ports.py)
    try:
        offset = ports.allocate(home(), a.deployment)
    except ports.PortError as e:
        print(f"init: {e}", file=sys.stderr)
        return 1
    head, sep, rest = template.partition("\nspec:\n")
    if not sep:
        ports.release(home(), a.deployment)
        print("init: the template has no spec block", file=sys.stderr)
        return 1
    dest.write_text(f"{head}{sep}  # given by `arann init` ($ARANN_HOME/_arann/ports.json): every {{port:N}} "
                    f"below is N + this\n  portOffset: {offset}\n{rest}")
    try:
        open_manifest(a.deployment)   # validate what was written
    except (ManifestError, SystemExit):
        dest.unlink(missing_ok=True)
        ports.release(home(), a.deployment)
        raise
    # the capability key from the start (atomic, owner-only, made once): `arann apply` sends it to GCP before
    # any `arann up` on a deployment made for GCP, and the local index and media must mint with the same one
    from .launch import LaunchError, capability_key
    try:
        capability_key(data_dir(a.deployment))
    except LaunchError as e:
        print(f"init: wrote {dest}, but {e}", file=sys.stderr)
        return 1
    print(f"wrote {dest} (port block {offset // ports.STEP}: chain RPC on {9944 + offset})")
    return 0


def _service_diff(old, new) -> list[str]:
    """What rewriting the manifest from the template would change in a service the person already has: an env
    value, the command, the ports, what it depends on. (A service only the template has is an addition.)"""
    have = {sv.name: sv for sv in old.services}
    out = []
    for t in new.services:
        mine = have.get(t.name)
        if mine is None:
            continue
        for k in sorted(set(mine.env) | set(t.env)):
            if mine.env.get(k) != t.env.get(k):
                out.append(f"{t.name}: {k} {'removed' if k not in t.env else ('added' if k not in mine.env else 'changed')}")
        if tuple(mine.process) != tuple(t.process):
            out.append(f"{t.name}: its command")
        if tuple(mine.ports) != tuple(t.ports):
            out.append(f"{t.name}: ports {list(mine.ports)} -> {list(t.ports)}")
        if tuple(mine.depends_on) != tuple(t.depends_on):
            out.append(f"{t.name}: depends on {list(t.depends_on)}")
    for name in sorted(set(have) - {t.name for t in new.services}):
        out.append(f"{name}: removed")
    return out


def _refresh_manifest(deployment: str, *, yes: bool = False) -> int:
    """Rewrite an existing arann.yaml from this arann's template, KEEPING its port block. It first shows what that
    would change in services the person already has (a setting they changed, a port they moved) and goes on
    only with `--yes`; services only the template has are simply added. The old file is kept beside it."""
    import secrets as _sec
    import time as _time

    import yaml
    dest = manifest_path(deployment)
    old = open_written(deployment)
    if [s.name for s in old.services] == ["chain"]:
        print(f"init: {deployment} is a node of someone else's chain (node.yaml); nothing to refresh",
              file=sys.stderr)
        return 1
    offset = (yaml.safe_load(dest.read_text()).get("spec") or {}).get("portOffset", 0)
    template = resources.files("arann").joinpath("local.yaml").read_text()
    head, sep, rest = template.partition("\nspec:\n")
    body = (f"{head}{sep}  # given by `arann init` ($ARANN_HOME/_arann/ports.json): every {{port:N}} "
            f"below is N + this\n  portOffset: {offset}\n{rest}")
    new = parse(yaml.safe_load(body), deployment=deployment, data=old.data, tools_dir=old.tools_dir)
    changes = _service_diff(old, new)
    added = sorted({s.name for s in new.services} - {s.name for s in old.services})
    if changes and not yes:
        print(f"init: rewriting {dest} from this arann's template would also change what you have:\n  "
              + "\n  ".join(changes) + f"\nIf that is what you want, run it again with --yes (the old file is "
              f"kept beside it). Nothing was changed.", file=sys.stderr)
        return 1
    busy = [p for sv in new.services if sv.name in added for p in sv.ports if ports.port_in_use(p)]
    if busy:
        print(f"init: port(s) {', '.join(map(str, busy))} for the new service(s) are in use on this machine; "
              f"nothing was changed", file=sys.stderr)
        return 1
    keep = dest.with_name(f"arann.yaml.before-{_time.strftime('%Y%m%dT%H%M%S')}-{_sec.token_hex(3)}")
    fd = os.open(keep, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(dest.read_text())
    tmp = dest.with_name(".arann.yaml.refresh")
    tmp.write_text(body)
    os.replace(tmp, dest)
    try:
        open_manifest(deployment)
    except BaseException:
        os.replace(keep, dest)                             # any failure: the old file is back in place
        raise
    print(f"rewrote {dest} from this arann's template (port block {offset // ports.STEP} kept); the old one is "
          f"{keep}." + (f" New services: {', '.join(added)} — `arann up {deployment}` starts them." if added else ""))
    return 0


def door_marker(m: Manifest) -> Path:
    return m.data / "door" / "open"


def cmd_door(a) -> int:
    """`arann door <dep> open|close|status`: the archive's door to the local network (D3). Open, it is the one
    service that listens beyond this machine: the intake's public routes, the chain's safe RPC, the index's reads
    and signature-checked routes, the media server's object routes and the uploads the index signed — under the
    name <dep>-archive.local. Closed (the default), nothing of the archive is reachable from another device."""
    from . import door as doormod
    m = open_manifest(a.deployment)
    try:
        svc = m.service("door")
    except KeyError:
        print(f"door: {a.deployment} has no door yet; `arann init {a.deployment} --refresh` (with --yes if it lists "
              f"changes you agree to), then try again", file=sys.stderr)
        return 1
    marker, label = door_marker(m), label_for(m.deployment, "door")
    ends = doormod.endpoints(m.deployment, svc.ports[0])
    if a.action == "status":
        b = backend_for(m)
        print(json.dumps({"open": marker.exists(), "running": b.is_running(label),
                          "name": f"{doormod.public_name(m.deployment)}.local", "address": doormod.network_address(),
                          "port": svc.ports[0], "endpoints": ends}, indent=2))
        return 0
    if a.action == "close":
        marker.unlink(missing_ok=True)
        # stopped whether or not it looks running: a unit between KeepAlive restarts is not "running" but loaded,
        # and would come back (the door also answers nothing once its marker is gone)
        backend_for(m).stop(label)
        print(f"the door of {a.deployment} is closed: nothing of it is reachable from another device. Reading "
              f"Rooms that joined on the network cannot reach it until it is opened again.")
        return 0
    ip = doormod.network_address()
    net = doormod.network_of(ip)
    if not ip or not net:
        print("door: this machine is not on a network it can recognise right now (no address, or no router whose "
              "hardware address it can read); connect to the network to open the door on", file=sys.stderr)
        return 1
    marker.parent.mkdir(parents=True, exist_ok=True)
    import time as _time
    # the network it is opened ON: moved to another network, the door stops answering until it is opened again
    marker.write_text(json.dumps({"opened_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
                                  "port": svc.ports[0], "address": ip, "network": net}))
    print(f"the door of {a.deployment} is open on the network {net} as {ends['intake']} "
          f"(this machine: {ip}). Moved to another network, it stops answering until opened again.")
    print(f"Starting it: `arann up {a.deployment}` (only what is missing starts).")
    a2 = argparse.Namespace(deployment=a.deployment, session=None, timeout=a.timeout, leave_running=True)
    return cmd_up(a2)


def cmd_invite(a) -> int:
    """`arann invite <dep>`: an invite link to this archive's own intake (L1). Anyone holding it can ask to
    join, and the custodian then admits or declines them; the link expires (default a week)."""
    import urllib.error
    import urllib.request

    from .launch import intake_token
    m = open_manifest(a.deployment)
    if [s.name for s in m.services] == ["chain"]:
        print(f"invite: {a.deployment} is a node of someone else's chain; invites to it are its custodian's",
              file=sys.stderr)
        return 1
    try:
        port = m.service("intake").ports[0]
    except (KeyError, IndexError):
        print(f"invite: {a.deployment} runs no intake yet; `arann init {a.deployment} --refresh`, then "
              f"`arann up {a.deployment}`", file=sys.stderr)
        return 1
    body = json.dumps({"ttl_seconds": int(a.hours * 3600)}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/invites/{a.deployment}", data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {intake_token(m.data)}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            out = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"invite: the intake refused ({e.code}): {e.read()[:300].decode('utf-8', 'replace')}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as e:
        print(f"invite: {a.deployment}'s intake is not answering on 127.0.0.1:{port} ({e}); `arann up "
              f"{a.deployment}`", file=sys.stderr)
        return 1
    token = out["invite_url"].split("?invite=", 1)[1]
    if getattr(a, "network", False):
        from . import door as doormod
        if not (m.data / "door" / "open").exists():
            print(f"invite: the door to the network is closed; open it first: arann door {a.deployment} open",
                  file=sys.stderr)
            return 1
        base = doormod.endpoints(a.deployment, m.service("door").ports[0])["intake"]
        print(f"invite link for {a.deployment}, for a Reading Room ON THIS NETWORK (expires {out['expires_at']}):")
        print(f"  {base}/join/{a.deployment}?invite={token}")
        print("Anyone on this network who has the link can ask to join; you then admit or decline them. Admit "
              "them as joining \"on the network\" so their Reading Room is given the door's addresses.")
        return 0
    named = f"http://intake.local:{a.console_port}/join/{a.deployment}?invite={token}"
    print(f"invite link for {a.deployment}, for a Reading Room ON THIS COMPUTER (expires {out['expires_at']}):")
    print(f"  {named}")
    print(f"  (the archivist console's intake.local name; the same without it: {out['invite_url']})")
    print("An identity in a Reading Room on this computer pastes it in Join an archive; you then admit or decline "
          "it. This archive is reachable from this computer only: the link opens nothing elsewhere.")
    return 0


def _system_view(m) -> dict:
    """Which GCP system services the ledger shows populated (`upgrade.system_view`): `arann apply` skips their deploy."""
    from . import upgrade as up
    return up.system_view(m)


class ToolboxUnreachable(SystemExit):
    """The archive's toolbox did not answer (stopped, restarting). A SystemExit, so a one-shot command ends with
    the message as before; `arann sign`, which runs for hours, catches it and waits for the toolbox instead."""


def _toolbox_call(m, method: str, path: str, body: Optional[dict] = None, timeout: float = 30.0):
    import urllib.error
    import urllib.request

    from .launch import toolbox_token
    try:
        port = m.service("toolbox").ports[0]
    except (KeyError, IndexError):
        raise SystemExit(f"tool: {m.deployment} runs no toolbox yet; `arann init {m.deployment} --refresh`, then "
                         f"`arann up {m.deployment}`") from None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {toolbox_token(m.data)}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None
    except (urllib.error.URLError, OSError) as e:
        raise ToolboxUnreachable(f"tool: {m.deployment}'s toolbox is not answering on 127.0.0.1:{port} ({e}); "
                         f"`arann up {m.deployment}`") from None


def _hand_call(m, method: str, path: str, body: Optional[dict] = None, timeout: float = 30.0):
    """`_toolbox_call` for the custodian console's hand (S4): its port, its token (an owner-only file), `/v1` routes."""
    import urllib.error
    import urllib.request

    try:
        port = m.service("console-hand").ports[0]
    except (KeyError, IndexError):
        raise ToolboxUnreachable(f"sign: {m.deployment}'s manifest has no console-hand; "
                                 f"`arann init {m.deployment} --refresh`") from None
    try:
        token = secretstore.FileStore(m.data).get("console-hand-token")
    except Exception:  # noqa: BLE001 — the message names the step, never a value
        raise ToolboxUnreachable(f"sign: the console's hand token is missing; "
                                 f"`arann console {m.deployment} install`") from None
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None
    except (urllib.error.URLError, OSError) as e:
        raise ToolboxUnreachable(f"sign: {m.deployment}'s console hand is not answering on 127.0.0.1:{port} ({e}); "
                                 f"`arann up {m.deployment}`") from None


def cmd_tool(a) -> int:
    """`arann tool <dep> run|status|take|answer`: the archivist console's way to the archive's toolbox (L2). It
    prints one JSON record. The token stays with arann; the console never holds it."""
    m = open_manifest(a.deployment)
    if a.action == "run":
        try:
            params = json.loads(sys.stdin.read() or "{}") if a.params == "-" else json.loads(a.params or "{}")
        except ValueError:
            print(json.dumps({"error": "params are not JSON"}))
            return 2
        code, out = _toolbox_call(m, "POST", "/runs", {"tool": a.name, "params": params})
    elif a.action == "status":
        code, out = _toolbox_call(m, "GET", f"/runs/{a.name}")
    elif a.action == "take":
        code, out = _toolbox_call(m, "POST", "/signing/take", {}, timeout=40.0)
        if code == 204:
            out = {"job": None}
    elif a.action == "hold":
        code, out = _toolbox_call(m, "POST", f"/signing/{a.name}/hold", {})
    else:
        answer = json.loads(sys.stdin.read() or "{}")
        code, out = _toolbox_call(m, "POST", f"/signing/{a.name}",
                                  {"signature": str(answer.get("signature") or ""),
                                   "refused": str(answer.get("refused") or "")[:200],
                                   "release": bool(answer.get("release")), "by": str(answer.get("by") or "")[:64]})
    print(json.dumps(out if out is not None else {}))
    return 0 if code in (200, 204) else 1


def _signers_from_words(m, phrase: str) -> dict:
    """{address: (role, keypair)} for this archive, from the recovery words: its sudo and its custodian. The words are
    checked against the archive's founding record and the chain's sudo first; another archive's words sign
    nothing. They live in this process only."""
    from substrateinterface import Keypair

    from . import chain as ch
    from . import found as fnd
    from . import newside
    from .keys import BOTH, SINGLE, _normal, authority_of
    record = fnd.Places(m.data).record()
    if not record:
        raise SystemExit(f"sign: {m.deployment} has no founding record on this machine")
    rpc = (m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944").replace("wss://", "https://", 1)
           .replace("ws://", "http://", 1))
    try:
        chain_sudo = ch.info(rpc).sudo
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"sign: {m.deployment}'s chain is not answering ({type(e).__name__}); arann up {m.deployment}")
    try:
        _, cust = newside.check_words(record, phrase, chain_sudo=chain_sudo)
        if authority_of(record) == SINGLE:       # one key is both: it signs either way
            return {cust.ss58_address: (BOTH, cust)}
        sudo = Keypair.create_from_uri(_normal(phrase) + "//sudo", ss58_format=42)
    except newside.NewSideError as e:
        raise SystemExit(f"sign: {e}") from None
    except Exception:  # noqa: BLE001 — never a traceback near the words
        raise SystemExit("sign: those are not a recovery phrase (12 or 24 words of the recovery word list); nothing was signed") from None
    return {sudo.ss58_address: ("sudo", sudo), cust.ss58_address: ("custodian", cust)}


def _sign_job(job: dict, kp) -> str:
    """The signature the toolbox checks: over the bytes (a message), or the chain's payload rule (an extrinsic:
    the payload, or its blake2-256 when it is over 256 bytes)."""
    import hashlib
    data = bytes.fromhex(str(job.get("data") or "0x")[2:])
    if job.get("kind") == "payload":
        if len(data) > 256:
            data = hashlib.blake2b(data, digest_size=32).digest()
    else:
        # a message is signed as a wallet's signRaw signs it, inside <Bytes>…</Bytes>: such a signature can never
        # also be a valid signature over an extrinsic payload
        data = b"<Bytes>" + data + b"</Bytes>"
    return "0x" + kp.sign(data).hex()


def _sign_sources(m) -> list:
    """The signing queues `arann sign` answers, asked afresh each round: the archive's toolbox (acts from the
    archivist console), and with the custodian console installed here (S4), its hand (acts from that console)."""
    from . import console as _console
    out = [("toolbox", _toolbox_call)]
    if _console.installed(m.data) is not None:
        out.append(("console hand", _hand_call))
    return out


def cmd_sign(a) -> int:
    """`arann sign <dep>`: sign the archive's acts with your recovery words, in this terminal (L2/L4, alongside the
    browser wallet). It asks for the words at a hidden prompt, checks they are this archive's, then answers the
    signing requests waiting on the archive's toolbox and, with the custodian console installed, on its hand, each
    after your yes. The words stay in this process; no service ever sees them. Ctrl-C ends it."""
    m = open_manifest(a.deployment)
    if not sys.stdin.isatty():
        print("sign: run it in a terminal (it asks for your recovery words at a hidden prompt)", file=sys.stderr)
        return 1
    signers = _signers_from_words(m, getpass.getpass("your recovery words (12 or 24, not shown): "))
    print(f"signing for {a.deployment} as sudo and custodian; waiting for acts from the archivist console"
          f"{' and the custodian console' if len(_sign_sources(m)) > 1 else ''} (Ctrl-C to stop)")
    import time as _time
    all_for = set()                              # (source, run) whose CUSTODIAN signatures the person said yes to
    released: dict = {}                          # (source, job id) → when we handed it back (another signer's key)
    tools: dict = {}
    pause: dict = {}                             # source → its back-off
    next_try: dict = {}                          # source → when to ask it again (monotonic)
    down: set = set()                            # sources not answering (a restart): wait, never quit
    turn = 0

    def back_off(label: str, seconds: Optional[float] = None) -> None:
        pause[label] = seconds if seconds is not None else min(30.0, (pause.get(label) or 1.0) * 2)
        next_try[label] = _time.monotonic() + pause[label]
    try:
        while True:
            sources = _sign_sources(m)           # the console installed or removed while this runs: follow it
            label, via = sources[turn % len(sources)]
            turn += 1
            try:
                now = _time.monotonic()
                if next_try.get(label, 0.0) > now:       # backing off: ask the other queue meanwhile
                    soonest = min(next_try.get(lb, 0.0) for lb, _ in sources)
                    if soonest > now:                    # every queue is backing off: wait for the first
                        _time.sleep(soonest - now)
                    continue
                wait = 20.0 if len(sources) == 1 else 5.0
                try:
                    code, job = via(m, "POST", "/signing/take", {"wait": wait}, timeout=wait + 20.0)
                except ToolboxUnreachable:
                    if label not in down:
                        print(f"sign: the {label} is not answering (stopped or restarting); waiting for it "
                              f"(Ctrl-C to stop)", file=sys.stderr)
                        down.add(label)
                    back_off(label)
                    continue
                if label in down:
                    print(f"sign: the {label} is back")
                    down.discard(label)
                if code == 401:
                    if via is _toolbox_call:
                        print(f"sign: the {label} refused this arann's token; stopped", file=sys.stderr)
                        return 1
                    if label not in down:                # the console re-installed while its old hand runs
                        print(f"sign: the {label} refused its token (re-installed? `arann up {m.deployment}`); "
                              f"still answering the toolbox", file=sys.stderr)
                        down.add(label)
                    back_off(label)
                    continue
                if code not in (200, 204):
                    back_off(label)
                    continue
                pause[label] = 0.0
                next_try.pop(label, None)
                if code == 204 or not job or not job.get("id"):
                    continue
                key = (label, job["id"])
                if key in released and _time.monotonic() - released[key] < 60:
                    via(m, "POST", f"/signing/{job['id']}", {"release": True})
                    back_off(label, 2.0)                 # it is another signer's: leave it to them
                    continue
                hit = signers.get(job.get("address"))
                if hit is None:                          # not one of this archive's keys: another signer's job
                    via(m, "POST", f"/signing/{job['id']}", {"release": True})
                    released[key] = _time.monotonic()
                    continue
                role, kp = hit
                run = (label, str(job.get("run") or ""))
                if run not in tools:
                    if via is _toolbox_call and run[1]:
                        _, st = via(m, "GET", f"/runs/{run[1]}")
                        tools[run] = (st or {}).get("tool") or "?"
                    elif via is not _toolbox_call:       # the hand has no /runs and its jobs name no run
                        tools[run] = str(job.get("tool") or "custodian console")
                call = (job.get("payload") or {}).get("method") if job.get("kind") == "payload" else None
                print(f"\n  {tools.get(run, '?')}: {job.get('what') or ('a chain call' if call else 'a message')}"
                      f"  — {role}, {'extrinsic ' + str(call)[:42] if call else job.get('kind')}"
                      f"{'  (from the custodian console)' if via is not _toolbox_call else ''}")
                # "all" is for a custodian key that is only that: a one-key archive's also signs as sudo, so each is asked
                if role == "custodian" and run in all_for:
                    answer = "y"
                else:
                    hint = "[y]es / [n]o" + (" / [a]ll of this act's custodian signatures" if role == "custodian" else "")
                    answer = input(f"  sign it? {hint}: ").strip().lower()
                if answer == "a" and role == "custodian":
                    all_for.add(run)
                    answer = "y"
                if answer != "y":
                    via(m, "POST", f"/signing/{job['id']}", {"refused": "declined in arann sign",
                                                            "by": job.get("address")})
                    print("  not signed")
                    continue
                code, out = via(m, "POST", f"/signing/{job['id']}", {"signature": _sign_job(job, kp)})
                print("  signed" if code == 200 else f"  not accepted: {(out or {}).get('error')}")
            except ToolboxUnreachable:             # it went away in the middle of an act: wait for it
                if label not in down:
                    print(f"sign: the {label} is not answering (stopped or restarting); waiting for it "
                          f"(Ctrl-C to stop)", file=sys.stderr)
                    down.add(label)
                back_off(label)
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


def cmd_console(a) -> int:
    """`arann console <dep> install|uninstall|status`: the custodian console on this machine (S4). `install` points
    the deployment at an adopted mnem-cloud build and makes its secrets; `arann up` then starts its four services."""
    from . import console as _console
    m = open_manifest(a.deployment)
    rest = list(getattr(a, "rest", []) or [])
    wants_help = any(r in ("-h", "--help") and (i == 0 or rest[i - 1] != "--name") for i, r in enumerate(rest))
    a.value = None
    if a.action in ("source", "converge", "acts"):       # one value, and no option
        what = {"source": "<mnem-cloud checkout>", "converge": "<mnem-cloud commit, 40 hex>", "acts": "on|off"}[a.action]
        if wants_help:
            print(f"usage: arann console {m.deployment} {a.action} {what}\n\n"
                  + ("the mnem-cloud checkout upgrades build the console from" if a.action == "source" else
                     "let the console act on what an owner approves in it, signed with the custodian key (restarts its "
                     "services), or stop it" if a.action == "acts" else
                     "move the console to this mnem-cloud commit (build, switch, restart; put back on failure)"))
            return 0
        options = [r for r in rest if r.startswith("-")]
        if options:
            print(f"console: {a.action} does not take {', '.join(options)}"
                  + (" (a path starting with '-': write it ./-name)" if a.action == "source" else ""),
                  file=sys.stderr)
            return 1
        if len(rest) > 1:
            print(f"console: {a.action} takes one value: arann console {m.deployment} {a.action} {what}",
                  file=sys.stderr)
            return 1
        a.value, rest = (rest[0] if rest else None), []
    if a.action != "user" and rest:              # the remainder holds this action's own options: read them here
        op = argparse.ArgumentParser(prog=f"arann console {m.deployment} {a.action}", add_help=False,
                                     allow_abbrev=False)
        op.add_argument("--owner", action="append", help="an owner's email (repeat for more); install")
        op.add_argument("--commit", help="which adopted build (a commit prefix); install")
        op.add_argument("--purge", action="store_true", help="uninstall: also delete its secrets")
        op.add_argument("--json", action="store_true")
        op.add_argument("stray", nargs="?")
        if wants_help:
            op.print_help()
            return 0
        try:
            o = op.parse_args(rest)
        except SystemExit:
            print(f"console: {a.action} takes --owner, --commit, --purge or --json ({' '.join(rest)})",
                  file=sys.stderr)
            return 1
        if o.stray is not None:
            print(f"console: {a.action} takes no value ({o.stray!r}); a build is chosen with --commit",
                  file=sys.stderr)
            return 1
        a.owner = (a.owner or []) + (o.owner or [])
        a.commit, a.purge, a.json = o.commit or a.commit, o.purge or a.purge, o.json or a.json
    takes = {"install": ("owner", "commit"), "uninstall": ("purge",), "status": ("json",), "source": (),
             "converge": (), "acts": ()}
    if a.action in takes:                        # an option another action takes is refused, never ignored
        foreign = [f"--{f}" for f in ("owner", "commit", "purge", "json")
                   if f not in takes[a.action] and getattr(a, f, None)]
        if foreign:
            print(f"console: {a.action} does not take {', '.join(foreign)}", file=sys.stderr)
            return 1
    if a.action == "status":
        rec = _console.installed(m.data)
        builds = _console.adopted(m.tools_dir)
        port = None
        try:
            port = m.service("console").ports[0]
        except (KeyError, IndexError):
            pass
        why = _console.stale(m.data)
        out = {"installed": bool(rec), "commit": (rec or {}).get("commit"), "stale": why,
               "url": f"http://127.0.0.1:{port}" if (rec and port) else None,
               "adopted": [b.get("commit") for b in builds], "acts": bool(rec) and _console.acts_on(m.data)}
        if a.json:
            print(json.dumps(out))
        elif rec:
            print(f"  custodian console {rec['commit'][:12]} installed; {out['url'] or 'no port (arann init --refresh)'}")
            print(f"  its acts are {'ON' if out['acts'] else 'off'} (arann console {m.deployment} acts on|off)")
            if why:
                print(f"  {why.replace('<dep>', m.deployment)}")
        else:
            print("  custodian console not installed" + (f"; built here: {', '.join(c[:12] for c in out['adopted'])}"
                                                       if out["adopted"] else
                                                       f"; first: arann adopt {m.deployment} console <mnem-cloud checkout>"))
        return 0
    missing = [n for n in _console.SERVICES if n not in {s.name for s in m.services}]
    if a.action == "install" and missing:               # an old manifest: refresh it first
        print(f"console: {m.deployment}'s manifest has no console services; run arann init {m.deployment} --refresh",
              file=sys.stderr)
        return 1
    if a.action == "user":
        up = argparse.ArgumentParser(prog=f"arann console {m.deployment} user", add_help=False, allow_abbrev=False,
                                     description="the console's logins; what prints a one-time secret (add, "
                                                 "reset-password, reset-2fa) runs only in your own terminal")
        up.add_argument("what", choices=tuple(_console.USER_ACTIONS))
        up.add_argument("email")
        up.add_argument("--name", help="add: the person's name")
        up.add_argument("--to-clipboard", action="store_true",
                        help="reset-password: put the new password on this computer's clipboard, never printed")
        if wants_help:
            up.print_help()
            return 0
        given = [f for f, v in (("--owner", a.owner), ("--commit", a.commit), ("--purge", a.purge),
                                ("--json", a.json)) if v]
        if given:
            print(f"console: user does not take {', '.join(given)}", file=sys.stderr)
            return 1
        try:
            u = up.parse_intermixed_args(rest)
        except SystemExit:
            print(f"console: arann console {m.deployment} user <{'|'.join(_console.USER_ACTIONS)}> <email> "
                  f"[--name N] [--to-clipboard]", file=sys.stderr)
            return 1
        try:
            return _console.user(m, u.what, u.email, name=u.name, to_clipboard=u.to_clipboard)
        except KeyboardInterrupt:                # stopped (at the prompt or while admin ran): no traceback
            print("console: stopped", file=sys.stderr)
            return 130
        except Exception as e:  # noqa: BLE001 — ConsoleError, LaunchError: sentences without values
            print(f"console: {e}", file=sys.stderr)
            return 1
    if a.action == "acts" and a.value not in ("on", "off"):
        print(f"console: arann console {m.deployment} acts on|off", file=sys.stderr)
        return 1
    if a.action in ("source", "converge") and not getattr(a, "value", None):
        print(f"console: {a.action} needs a value (arann console {m.deployment} {a.action} "
              f"{'<mnem-cloud checkout>' if a.action == 'source' else '<commit>'})", file=sys.stderr)
        return 1
    try:
        if a.action == "acts":
            _console.acts(m, a.value == "on")
            return 0
        if a.action == "source":
            _console.set_source(m, Path(a.value))
            print(f"  upgrades build the console from {_console.source_checkout(m)}")
            return 0
        if a.action == "converge":
            if missing:
                print(f"console: {m.deployment}'s manifest has no console services; run arann init "
                      f"{m.deployment} --refresh", file=sys.stderr)
                return 1
            _console.converge(m, a.value)
            return 0
        if a.action == "install":
            from .backends import label_for
            from .launch import custodian_mnemonic
            b = backend_for(m)
            _console.install(m.data, m.tools_dir, owners=a.owner or [], commit=a.commit,
                             custodian_words=lambda: custodian_mnemonic(m), deployment=m.deployment,
                             is_running=lambda n: b.is_running(label_for(m.deployment, n)))
            print(f"  start it: arann up {m.deployment}; then make your login, in your own terminal: "
                  f"arann console {m.deployment} user add <email>")
        else:
            _console.uninstall(m.data, purge=a.purge)
            print(f"  its services stop at the next: arann up {m.deployment}")
    except Exception as e:  # noqa: BLE001 — ConsoleError, LaunchError, SecretError: their sentences hold no value
        print(f"console: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_sudo(a) -> int:
    """`arann sudo …`: the archive's sudo acts (decision 11). The logic is in `arann.sudo`."""
    from custodian_toolbox.sudo_acts import SudoActRefused

    from . import sudo as su
    m = open_manifest(a.deployment)
    act = a.sudo_cmd
    try:
        if act == "list":
            steps = su.setup_steps(m)
            acts = su.store(m).list(None if a.all else "parked")
            if a.json:
                print(su.to_json({"deployment": m.deployment, "setup": steps, "acts": [su.sheet(r) for r in acts],
                                  "chain": su.chain_block(m)}))
                return 0
            print(f"{m.deployment}: setup")
            for s in steps:
                print(f"  {s['state']:<9} {s['step']}   ({s['command']})")
            print(("all acts" if a.all else "parked acts") + (":" if acts else ": none"))
            for r in acts:
                sh = su.sheet(r)
                print(f"  {sh['id']}  {sh['status']:<8} {sh['title']}  ({sh['call']}, asked by "
                      f"{(sh['origin'] or {}).get('by')}, {sh['created_at']})")
            return 0
        if act == "show":
            rec = su.store(m).get(a.id)
            if rec is None:
                print(f"sudo: {m.deployment} has no act {a.id}", file=sys.stderr)
                return 1
            print(su.to_json(su.sheet(rec)) if a.json else su.sheet_text(rec))
            return 0
        if act == "sign":
            if not su.is_tty():
                print("sudo: run it in YOUR terminal (it asks for your recovery words at a hidden prompt)",
                      file=sys.stderr)
                return 1
            try:
                return su.sign(m, a.id, words=lambda: getpass.getpass("your recovery words (12 or 24, not shown): "),
                               ask=input)
            except (KeyboardInterrupt, EOFError):
                print("\n  stopped; nothing was signed")
                return 1
        if act == "refuse":
            return su.refuse(m, a.id, why=a.why or "")
        if act == "upgrade":
            rec = su.upgrade_act(m, a.wasm, why=a.why or "")
        elif act == "validator":
            rec = su.validator_act(m, a.action, a.address, why=a.why or "")
        elif act == "set-key":
            rec = su.set_key_act(m, a.address, why=a.why or "")
        else:  # pragma: no cover — argparse refuses the rest
            return 2
        print(su.sheet_text(rec))
        print(f"parked. Sign it in your terminal: arann sudo sign {m.deployment} {rec['id']}")
        return 0
    except (SudoActRefused, OSError) as e:
        print(f"sudo: {e}", file=sys.stderr)
        return 1


def _console_clashes(deployment: str, offset: int) -> dict:
    """The console ports of this deployment's block that another program holds, for the ones its manifest does not
    name (see ports.console_clashes), and whether the manifest could be read: an unreadable one names no ports, so
    its own console (if running) could show up as a clash, and the row says why it cannot be sure."""
    try:
        taken = [p for svc in open_manifest(deployment).local_services() for p in svc.ports]
        readable = True
    except (Exception, SystemExit):  # noqa: BLE001 — a missing or unreadable manifest is not a reason to hide a clash
        taken, readable = [], False
    return {"ports": ports.console_clashes(offset, taken), "manifest_readable": readable}


def cmd_gcp_drift(a) -> int:
    """Internal: read the GCP project against the pause record and keep the reading (gcppause.judge). Started detached
    by `arann status --json`, which never waits for gcloud. A refresh that cannot run says why in the reading."""
    from . import gcppause, gcpplace
    data = data_dir(a.deployment)          # no manifest needed (a broken one is not a reason to say nothing)
    try:
        placement = gcpplace.read(data)
        rec = gcppause.read(data)
    except (gcpplace.PlacementError, gcppause.PauseError) as e:
        try:
            gcppause.store_unread(data, str(e))
        except OSError:
            pass
        return 1
    if not placement or not rec or rec.get("state") != "paused":
        return 0
    got = gcppause.read_project(data, placement, rec)
    return 0 if "drift" in got else 1


def cmd_ports(a) -> int:
    """`arann ports`: which port block each deployment on this machine holds; `--release <dep>` frees the
    block of a deployment whose folder is gone (it refuses while the deployment still has a manifest)."""
    if a.release:
        if not valid_deployment(a.release):
            print(f"ports: {a.release!r} is not a deployment name", file=sys.stderr)
            return 2
        if manifest_path(a.release).exists():
            print(f"ports: {a.release} still has a manifest ({manifest_path(a.release)}); its block stays",
                  file=sys.stderr)
            return 1
        try:
            gone = ports.release(home(), a.release)
        except ports.PortError as e:
            print(f"ports: {e}", file=sys.stderr)
            return 1
        print(f"{a.release}: port block {'released' if gone else 'was not held'}.")
        return 0
    try:
        held = ports.blocks(home())
    except ports.PortError as e:
        print(f"ports: {e}", file=sys.stderr)
        return 1
    rows = [{"deployment": d, "block": k, "offset": k * ports.STEP, "chain_rpc": 9944 + k * ports.STEP,
             "registered": True} for d, k in sorted(held.items(), key=lambda kv: kv[1])]
    try:    # the oldest deployments (made before port blocks) hold a block too, but are in no registry
        for d, off in sorted(ports._unregistered_offsets(home(), list(held)).items(), key=lambda kv: kv[1]):
            rows.append({"deployment": d, "block": off // ports.STEP if off % ports.STEP == 0 else None,
                         "offset": off, "chain_rpc": 9944 + off, "registered": False})
    except OSError:
        pass
    for r in rows:
        c = _console_clashes(r["deployment"], r["offset"])
        r["console_clashes"], r["manifest_readable"] = c["ports"], c["manifest_readable"]
    if a.json:
        print(json.dumps({"step": ports.STEP, "blocks": rows}))
    else:
        for r in rows:
            blk = "?" if r["block"] is None else r["block"]
            print(f"  {r['deployment']:<24} block {blk:>2}  offset {r['offset']:>5}  chain RPC {r['chain_rpc']}"
                  + ("" if r["registered"] else "  (unregistered: made before port blocks)"))
            for port in r["console_clashes"]:
                print(f"    CLASH  {ports.clash_advice(port, manifest_readable=r['manifest_readable'], deployment=r['deployment'])}")
        if not rows:
            print("  no deployment holds a port block yet")
    return 0


def _gcp_settings(a):
    """GcpSettings from spec.gcp in the deployment's arann.yaml, with the command line winning."""
    from . import gcprender as gr
    spec = (read_yaml(manifest_path(a.deployment).read_text()) or {}).get("spec")
    raw = spec.get("gcp") if isinstance(spec, dict) else None
    binary = None
    if getattr(a, "node_binary", None):
        url, _, sha = a.node_binary.partition("#")
        binary = gr.NodeBinary(url, sha)
    elif not ((raw or {}).get("node") or {}).get("binary"):
        from . import nodebuild                      # the node built with this chain's own genesis (arann chain build)
        try:
            made = nodebuild.chain_build(data_dir(a.deployment) / "chain")
        except RuntimeError as e:
            raise gr.RenderError(str(e)) from None
        if made and (a.project or (raw or {}).get("project")) == made["project"]:
            binary = gr.NodeBinary(made["node"], made["node_sha256"])
    return gr.GcpSettings.from_spec(raw, project=a.project, region=a.region, zone=a.zone,
                                    machine_type=getattr(a, "machine_type", None), node_binary=binary)


def _console_names(a):
    """`--console`: the names of the self-host console half (`--session-name`, or `--no-session` for a console without the archive link)."""
    if not getattr(a, "console", False):
        return None
    from . import gcpdoctor
    if getattr(a, "no_session", False):
        return gcpdoctor.ConsoleNames(session=None)
    name = getattr(a, "session_name", None)
    return gcpdoctor.ConsoleNames(session=name) if name else gcpdoctor.ConsoleNames()


def _shared_with_console(cmd: list, s, run=None) -> Optional[str]:
    """Self-host (Q9, one project): the console half's auth keeps its accounts in the project's `(default)` Datastore,
    and its services live in the project's one App Engine app, so when the console was deployed first both exist. The archive half uses it when it is
    exactly what the archive half would make (Datastore mode, this region); anything else is refused as before."""
    from . import gcpdoctor
    if cmd[1:3] == ["app", "create"]:
        # the console half made the project's one App Engine app; the index joins it as another service
        rc, out = (run or gcpdoctor.gcloud)(["gcloud", "app", "describe", "--project", s.project, "--format=json"])
        try:
            app = json.loads(out) if rc == 0 else {}
        except ValueError:
            app = {}
        from .gcprender import _ae_region
        # App Engine names two regions its own way (us-central, europe-west): compare against both (review of #1231)
        return (f"the console half's App Engine app, in {s.region}"
                if app.get("locationId") in (s.region, _ae_region(s.region)) else None)
    if cmd[1:4] != ["firestore", "databases", "create"] or "(default)" not in cmd:
        return None
    rc, out = (run or gcpdoctor.gcloud)(["gcloud", "firestore", "databases", "describe", "--database=(default)",
                                         "--project", s.project, "--format=json"])
    try:
        db = json.loads(out) if rc == 0 else {}
    except ValueError:
        db = {}
    from .gcprender import _ae_region
    if db.get("type") == "DATASTORE_MODE" and db.get("locationId") in (s.region, _ae_region(s.region)):
        return f"the console half's (default) database, Datastore mode in {s.region}"
    return None


def cmd_doctor(a) -> int:
    m = open_manifest(a.deployment)
    if getattr(a, "target", "local") == "gcp":
        from . import gcpdoctor, gcptenant
        from .gcprender import RenderError
        try:
            checks = gcpdoctor.checks(m.deployment, _gcp_settings(a), gcpdoctor.gcloud,
                                     console=_console_names(a),
                                     **gcptenant.doctor_facts(m.data, _gcp_settings(a).project))
        except RenderError as e:
            print(f"doctor: {e}", file=sys.stderr)
            return 2
        for c in checks:
            mark = "ok  " if c.ok else ("FAIL" if c.required else "warn")
            print(f"  {mark}  {c.name:<30} {c.detail}")
        from . import gcppause
        paused = gcppause.state(m.data)
        if paused:
            print(f"  note  the cloud side is {paused['state']} (since {paused['since']}): arann paused it on "
                  f"purpose; start it with: arann resume {m.deployment} --target gcp")
        from . import autopause
        if not paused and autopause.there(m.data):
            from . import checklist as cl, gcpapply
            try:                                       # asleep on purpose is not broken either
                print(f"  note  {autopause.words(autopause.look(cl.Archive.open(m.deployment), gcpapply.gcloud))}")
            except (autopause.AutoPauseError, cl.ChecklistError) as e:
                print(f"  note  whether the chain node sleeps is not known: {e}")
        good = doctor.ok(checks)
        print("ready for GCP." if good else "not ready for GCP — fix the FAIL lines above (nothing was changed).")
        return 0 if good else 1
    try:
        b = backend_for(m)
        owned = lambda name: b.is_running(label_for(m.deployment, name))  # noqa: E731
    except BackendError:
        owned = lambda name: False  # noqa: E731 — the platform check below says why
    try:
        off = ports.offset_of(home(), m.deployment)
    except ports.PortError:
        off = 0
    checks = doctor.run(m, owned=owned, offset=off)
    from . import gcppause
    paused = gcppause.state(m.data)
    if paused:
        # paused on purpose is not broken: said, and never a FAIL
        checks.append(doctor.Check("gcp side", paused["state"] != "unreadable",
                                   paused.get("error") or f"{paused['state']} since {paused['since']}; start it "
                                   f"with: arann resume {m.deployment} --target gcp", required=False))
    for c in checks:
        mark = "ok  " if c.ok else ("FAIL" if c.required else "warn")
        print(f"  {mark}  {c.name:<28} {c.detail}")
    good = doctor.ok(checks)
    print("ready." if good else "not ready — fix the FAIL lines above.")
    return 0 if good else 1


def cmd_fetch(a) -> int:
    m = open_manifest(a.deployment)
    try:
        # a chain made from a build in the person's project needs no node built for this machine
        toolchain.fetch_all(m, without=frozenset({"metarium-node"}) if _finished_build(m) else frozenset())
    except (toolchain.ToolchainError, _apply_error()) as e:
        print(f"fetch failed: {e}", file=sys.stderr)
        return 1
    return 0


def _note_stale_console(m) -> None:
    """The archivist was updated since its custodian console was built: say so (it still starts, as before)."""
    from . import console as _console
    try:
        why = _console.stale(m.data)
    except OSError:
        return
    if why:
        print(f"note: {why.replace('<dep>', m.deployment)}", file=sys.stderr)


def cmd_up(a) -> int:
    """`up` holds the backup gate SHARED for its whole run: a backup copying the data part at rest (the
    chain's database) holds it exclusively, so neither can start under the other. Applies to the person, the
    console and keep-healthy's tick alike. The backup's own restart (it already holds the gate) goes through."""
    m = open_manifest(a.deployment)
    from . import backup as bk
    _recover_interrupted_copy(m)
    if _OWN_COPY_LOCK is not None:
        return _cmd_up(a, m)
    try:
        gate = bk.enter_gate(m.data)
    except bk.BackupError as e:
        print(f"{m.deployment}: {e}", file=sys.stderr)
        return 1
    try:
        return _cmd_up(a, m)
    finally:
        gate.release()


def _cmd_up(a, m: Manifest) -> int:
    from . import gcppause
    paused = gcppause.state(m.data)
    if paused and paused["state"] in ("paused", "pausing"):
        # nothing here can work without its chain; `arann resume --target gcp` brings this half up as well
        print(f"{m.deployment}'s cloud side is {paused['state']} (since {paused['since']}): start it with "
              f"`arann resume {m.deployment} --target gcp`, which starts this machine's half too", file=sys.stderr)
        return 1
    plat = host_platform()
    missing = [t.name for t in m.needed_toolchain().values() if not toolchain.is_installed(m.tools_dir, t, plat)]
    if missing:
        print(f"toolchain not fetched: {', '.join(missing)} — run: arann fetch {a.deployment}", file=sys.stderr)
        return 1
    state = _state(m)
    previous = state.get("backend")
    b = backend_for(m, session=a.session)
    # a state file from before `down` kept the mode has no "up" field: it existed only while running.
    # Compare the MODE (session vs resident), not the backend name: launchd and systemd are the same mode,
    # so a deployment folder carried from a Mac to Linux is not refused.
    if previous and _mode(previous) != _mode(b.name) and state.get("up", True):
        print(f"{m.deployment} was started with {previous}; run `arann down {m.deployment}` first, then up "
              f"with the new mode.", file=sys.stderr)
        return 1
    m.data.mkdir(parents=True, exist_ok=True)
    _save_state(m, b.name, up=True)
    _note_stale_manifest(m)
    _note_stale_console(m)
    try:
        # leave_running only from keep's tick (passed only then, so a person's `up` is exactly as before)
        extra = {"leave_running": True} if getattr(a, "leave_running", False) else {}
        result = controller.up(m, b, timeout=a.timeout, **extra)
    except controller.UpError as e:
        print(f"up failed: {e}", file=sys.stderr)
        return 1
    if CHAIN_SERVICE in result.waiting or "gcp-tunnel" in result.waiting:
        # without its chain nothing else here can work, so this is a stop, not a partial start
        why = result.waiting.get(CHAIN_SERVICE) or result.waiting.get("gcp-tunnel")
        print(f"up stopped: the chain is not reachable yet — {why}", file=sys.stderr)
        return 1
    # the chain answers here from its own node, or (placed on GCP) through the tunnel on the same port
    chain_unit = next((n for n in (CHAIN_SERVICE, "gcp-tunnel") if any(sv.name == n for sv in m.local_services())),
                      None)
    if chain_unit:
        paths = chain.Paths(m.data / "chain")
        try:
            got = chain.info(chain_rpc(m))
        except Exception as e:  # noqa: BLE001 — the node is up (health passed) but not answering RPC yet
            print(f"  chain: up, but its RPC did not answer yet ({e}); check with: arann chain info {m.deployment}")
        else:
            verdict = chain.record_genesis(paths, got)
            if verdict in ("not-ours", "differs"):
                b.stop(label_for(m.deployment, chain_unit))
                why = ("the chain answering is not the one this deployment made (its name or sudo differ)"
                       if verdict == "not-ours" else
                       f"the chain's genesis {got.genesis} differs from the recorded one")
                print(f"up failed: {why}. The {chain_unit} service was stopped.", file=sys.stderr)
                return 1
            note = " (recorded)" if verdict == "recorded" else ""
            print(f"  chain: genesis {got.genesis[:18]}…{note}, block {got.best}, finalized {got.finalized}")
    a.waiting = list(result.waiting)
    _record_installed_local(m, result)
    if result.waiting:
        # "is partly up" is read by the Archivist console (physical/console/services.py) to tell a partial
        # start (exit 0) from a full one; keep the phrase, or change both together
        print(f"{m.deployment} is partly up ({b.name}); waiting: {', '.join(result.waiting)}. "
              f"Environment for clients: arann env {m.deployment}")
    else:
        print(f"{m.deployment} is up ({b.name}). Environment for clients: arann env {m.deployment}")
    return 0


def _record_installed_local(m: Manifest, result) -> None:
    """installed.json (S6 U2). A service this `up` STARTED runs this checkout's release. One that was already
    running was left alone (it may run older code): it keeps its entry, or, the first time, is recorded with an
    unknown version, which `arann upgrade` restarts onto this code. Waiting and switched-off services are not
    recorded. Never fails an `up`."""
    from . import installed
    try:
        started = [n for n in result.started]
        installed.record_local(m, started)
        known = installed.read(m.data)["services"]
        console_owned = installed.owned_by_console(known)
        off = {s.name for s in m.local_services()
               if s.optional and any(not Path(rq.path).exists() for rq in s.requires)}
        untracked = {s.name: {"where": "local", "source": installed.source_of(s.name), "version": "unknown"}
                     for s in m.local_services()
                     if s.name not in known and s.name not in started and s.name not in result.waiting
                     and s.name not in off and s.name not in console_owned}
        if untracked:
            installed.record(m.data, m.deployment, untracked, by="arann up (already running)")
    except Exception as e:  # noqa: BLE001
        print(f"  note: could not record installed.json ({e})", file=sys.stderr)


def _note_stale_manifest(m: Manifest) -> None:
    """An arann.yaml written by an older arann (`init` never overwrites it) lacks services added since,
    e.g. a deployment made at A3 has no index, media, processor or watcher. Say so instead of starting
    less than the person expects."""
    try:
        m = open_written(m.deployment)   # compared AS WRITTEN: a GCP placement's overlay is not a stale manifest
    except SystemExit:
        pass
    if [s.name for s in m.services] == ["chain"]:
        return                  # a node-only deployment (node.yaml), never compared with local.yaml
    try:
        import yaml
        template = parse(yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text()),
                         deployment=m.deployment, data=m.data, tools_dir=m.tools_dir)
    except Exception:  # noqa: BLE001 — a note only; never stop `up` over it
        return
    have = {sv.name: sv for sv in m.services}
    differs = []
    for t in template.services:
        mine = have.get(t.name)
        if mine is None:
            differs.append(f"{t.name} (missing)")
            continue
        added = sorted(set(t.env) - set(mine.env))
        dropped = sorted(set(mine.env) - set(t.env))
        deps = sorted(set(t.depends_on) - set(mine.depends_on))
        bits = ([f"+{k}" for k in added] + [f"-{k}" for k in dropped] + [f"needs {d}" for d in deps])
        if bits:
            differs.append(f"{t.name} ({', '.join(bits)})")
    if differs:
        print(f"  note: this arann.yaml was written by an older arann and differs from what arann now runs: "
              f"{'; '.join(differs)}. To update it, move {manifest_path(m.deployment)} aside and run: "
              f"arann init {m.deployment} (then copy back any changes you made).")


def tick_url_for(m: Manifest) -> str:
    """The processor's /tick URL, from the manifest's own port for it (one place to change a port)."""
    from . import found as fnd
    try:
        svc = m.service("processor")
    except KeyError:
        return fnd.PROCESSOR_TICK
    return f"http://127.0.0.1:{svc.ports[0]}/tick" if svc.ports else fnd.PROCESSOR_TICK


def _local_url(m: Manifest, service: str) -> str:
    """`http://127.0.0.1:<port>` of a service, from the manifest's own first port for it."""
    try:
        svc = m.service(service)
    except KeyError:
        raise NotReady(f"{m.deployment}'s arann.yaml has no {service} service — it was written by an older "
                       f"arann; see `arann up {m.deployment}`") from None
    if not svc.ports:
        raise NotReady(f"{m.deployment}'s {service} service names no port")
    return f"http://127.0.0.1:{svc.ports[0]}"


def cmd_room(a) -> int:
    """Write the local join (Packet 2) into the archive's vault seat, so the Reading Room joins it with
    "Add from vault" (A6). Needs no words."""
    from . import found as fnd
    m = open_manifest(a.deployment)
    try:
        # an index on Google Cloud has no port here (the chain and the media server do: the tunnel and the proxy)
        index = m.exports["ARANN_INDEX_URL"] if "ARANN_INDEX_URL" in m.exports else _local_url(m, "index")
        out = fnd.write_room_join(data=m.data, content_index=index, media=_local_url(m, "media"))
    except (fnd.FoundError, NotReady) as e:
        print(f"room: {e}", file=sys.stderr)
        return 1
    pk = out["packet"]
    print(f"  room join written for {m.deployment} (identity {out['identity']}): chain {pk['rpc']}, "
          f"index {pk['content_index']}, media {pk['media']}, no relay")
    print(f"  in the Reading Room: open {m.deployment}, Add from vault → {out['identity']}")
    return 0


def _room_step(a) -> int:
    """`begin`'s last step. Never stops `begin`: the archive is founded and running without it, and
    `arann room` can write it any time later."""
    if cmd_room(a):
        print(f"  note: the Reading Room's join was not written; when the above is fixed, run: "
              f"arann room {a.deployment}", file=sys.stderr)
    return 0


def _is_joined(m: Manifest) -> bool:
    from . import joinnode
    try:
        return joinnode.is_joined(m.data / "chain")
    except Exception:  # noqa: BLE001 — a status never fails over this; "not joined" is the safe answer
        return False


def fnd_record(m: Manifest) -> dict:
    from . import found as fnd
    try:
        return fnd.Places(m.data).record() or {}
    except Exception:  # noqa: BLE001
        return {}


def _is_archive(m: Manifest) -> bool:
    try:
        argv = list(m.service(CHAIN_SERVICE).process)
    except KeyError:
        return False
    return "--state-pruning" in argv and argv[argv.index("--state-pruning") + 1:][:1] == ["archive"]


def cmd_delete(a) -> int:
    """`arann delete <dep> --confirm <dep> [--stop]`: remove a deployment's data folder (its chain database,
    local object store and Datastore, logs and secrets), turn keep-healthy off and free its port block. The
    vault is never touched: the identity's keys stay. Refused while a service runs, unless --stop, and while a
    backup copies the data part."""
    if a.confirm != a.deployment:
        print(f"delete: type the deployment's name to confirm: --confirm {a.deployment}", file=sys.stderr)
        return 2
    data = data_dir(a.deployment)
    if data.is_symlink() or data.parent.is_symlink():
        print(f"delete: {data} is a symbolic link; delete what it points to by hand, after checking it",
              file=sys.stderr)
        return 1
    m = open_manifest(a.deployment)
    from . import backup as bk
    _recover_interrupted_copy(m)                 # as `down` does: a dead copy's record must not outlive this
    try:
        # a `backup now` writes into <data>/backup: it cannot run under the delete, nor the delete under it.
        # now.lock FIRST, then the gate: the order `backup now` takes them in, one order everywhere
        run = bk.hold_run_lock(m.data, m.deployment)
    except bk.BackupError as e:
        print(f"delete: {e}; nothing was deleted", file=sys.stderr)
        return 1
    gate = _gate_or_refuse(m, "delete")
    if gate is None:
        run.release()
        return 1
    try:
        # the scheduled backup's timer off first (it would fire into nothing, and a bootout under a running tick
        # is refused above by now.lock); put back when the delete does not happen, whatever stopped it
        from . import backupsched as _sched
        sk = _sched.Scheduler(m.deployment, home=home(), log=m.logs / "backup-schedule.log",
                              env=controller.unit_env())
        try:
            sk_was_on = sk.is_on()
            sk.off()
        except Exception as e:  # noqa: BLE001
            print(f"delete: the scheduled backup could not be turned off ({e}; arann backup {m.deployment} "
                  f"schedule off); nothing was deleted", file=sys.stderr)
            return 1
        rc = 1
        try:
            rc = _cmd_delete(a, m)
            return rc
        finally:
            if rc != 0 and sk_was_on and m.data.exists():
                try:
                    sk.on(_state(m).get("backend"))
                except Exception:  # noqa: BLE001
                    print(f"delete: the scheduled backup is off now: arann backup {m.deployment} schedule on",
                          file=sys.stderr)
    finally:
        run.release()
        gate.release()


def _cmd_delete(a, m: Manifest) -> int:
    import shutil
    import time as _time
    data = data_dir(a.deployment)
    # The operator's rule (2026-12-03), here as well as in the console: an archive of one's own chain is deleted
    # only with a verified backup. Checked BEFORE anything stops, against the live chain.
    from . import backupcheck, joinnode
    try:
        joined = joinnode.is_joined(m.data / "chain")
    except Exception:  # noqa: BLE001 — an unreadable join record is not "someone else's chain"
        joined = False
    founded = bool(fnd_record(m))
    needs_backup = not (joined and not founded and not _is_archive(m))
    if needs_backup and getattr(a, "no_backup", False):
        # the person's own escape hatch, typed in their own terminal: the console never passes it
        print(f"  backup: NOT checked (--no-backup). {m.deployment}'s chain history is deleted with no copy.")
        needs_backup = False
    if needs_backup:
        url = chain_rpc(m)
        try:
            fin = chain.info(url).finalized
        except Exception:  # noqa: BLE001 — a chain that cannot be read cannot be checked
            fin = None
        ok, why = backupcheck.verified(
            genesis=chain.recorded_genesis(chain.Paths(m.data / "chain")), finalized=fin,
            hash_at=lambda h: chain.rpc(url, "chain_getBlockHash", [h]), shelf=backupcheck.shelf_dir())
        if not ok:
            print(f"delete: refused, no verified backup: {why}. Nothing was stopped or deleted.", file=sys.stderr)
            return 1
        print(f"  backup: {why}")
    b = backend_for(m)
    running = [r.name for r in controller.status(m, b) if r.running]
    if running and not a.stop:
        print(f"delete: {', '.join(running)} still running; stop them first (arann down {m.deployment}) "
              f"or add --stop", file=sys.stderr)
        return 1
    # keep-healthy off FIRST, so no tick can start the services between the stop and the delete
    try:
        keeper_for(m).off()
    except Exception as e:  # noqa: BLE001 — a timer that will not go is named, and nothing is deleted
        print(f"delete: keep-healthy could not be turned off ({e}); nothing was deleted", file=sys.stderr)
        return 1
    from . import console as _console
    # a console move running now would start its services again after the stop (or into a deleted folder)
    with _console.console_lock(data, wait=True, say=print):
        running = [r.name for r in controller.status(m, b) if r.running]   # again: a move may have ended
        if running and not a.stop:                       # started while it waited: not stopped unasked
            print(f"delete: {', '.join(running)} started meanwhile; run with --stop (or arann down first). "
                  f"Nothing was deleted; keep-healthy is now off (arann keep {a.deployment} on turns it back on)",
                  file=sys.stderr)
            return 1
        if running:
            failed = getattr(controller.down(m, b), "failed", [])
            _save_state(m, b.name, up=bool(failed))
            if failed:
                print(f"delete: could not stop {', '.join(failed)}; nothing was deleted", file=sys.stderr)
                return 1
        still = [r.name for r in controller.status(m, b) if r.running]     # a stop that timed out says nothing
        if still:
            print(f"delete: {', '.join(still)} still running after the stop; nothing was deleted", file=sys.stderr)
            return 1
        stamp = _time.strftime("%Y%m%dT%H%M%S")
        # the custodian's keyring holds book keys minted here that may be nowhere else: KEEP it, outside the data
        kept = None
        if (data / "keys").exists():
            kept = home() / "_arann" / "kept-keys" / f"{a.deployment}-{stamp}"
            kept.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(kept.parent, 0o700)
            os.replace(data / "keys", kept)
        # rename aside, free the block, THEN delete: a failure part-way never strands a half-deleted deployment
        trash = data.with_name(f".arann.deleting-{stamp}")      # beside it, in the same deployment folder
        os.replace(data, trash)
        ports.release(home(), a.deployment)
        shutil.rmtree(trash, ignore_errors=True)
    try:
        data.parent.rmdir()                 # the deployment folder, only if nothing else lives there
    except OSError:
        pass
    left = " (some files could not be removed: " + str(trash) + ")" if trash.exists() else ""
    print(f"{a.deployment}: deleted {data}{left}. The vault is unchanged"
          + (f"; the custodian's keyring is kept in {kept}." if kept else "."))
    return 0


def status_record(m: Manifest, rows: list) -> dict:
    """What `arann status --json` prints: the Reading Room's Services view reads this, never the files."""
    from . import found as fnd
    record = fnd.Places(m.data).record() or {}
    ports = {sv.name: list(sv.ports) for sv in m.services}
    return {
        "deployment": m.deployment,
        "backend": _state(m).get("backend"),
        "genesis": chain.recorded_genesis(chain.Paths(m.data / "chain")),
        "founded": bool(record),
        # a node of someone else's chain (arann node join / joinnode): its own record says so, never a guess
        # from which services are listed (a hybrid deployment can list only `chain` too)
        "joined": _is_joined(m),
        # the chain keeps every block and state (--state-pruning archive): deleting it needs a verified backup
        "archive_node": _is_archive(m),
        "up": bool(rows) and all(r.ok for r in rows),
        "services": [{"name": r.name, "where": r.where, "running": r.running, "healthy": r.healthy,
                      "state": r.state,
                      "ports": ports.get(r.name, [])} for r in rows],
        # the parts placed on GCP, from the placement record (names only): the Archivist's status UI shows them
        "gcp": _gcp_view(m, live=True),
        # what the person must do for a part that cannot recover by itself (an expired gcloud sign-in)
        "hints": _signin_hints(m, rows),
    }


def _rpc_url(m: Manifest) -> str:
    return m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944").replace("ws://", "http://", 1).replace(
        "wss://", "https://", 1)


def _gcp_view(m: Manifest, *, live: bool = False) -> Optional[dict]:
    """The cloud view; with `live`, a paused one also says which parts are running again (gcppause.with_drift)."""
    from . import gcppause, gcpplace
    try:
        placement = gcpplace.read(m.data)
        view = gcppause.annotate(gcpplace.cloud_view(placement), m.data)
        return (gcppause.with_drift(view, _rpc_url(m), deep=lambda: gcppause.judge(
            m.data, placement, ttl=gcppause.DRIFT_TTL)) if live else view)
    except gcpplace.PlacementError as e:
        return {"error": str(e)}


def _custodian_runs_status(a) -> int:
    """`arann status <deployment> --custodian-runs <folder> --archive <name>`: the scheduled custodian agent's run history
    (SA5). Reads `<folder>/runs/` only; a history that cannot be trusted is refused, not guessed at."""
    from . import custodian_runs as cr
    if not a.archive:
        print("status: --custodian-runs needs --archive <name>", file=sys.stderr)
        return 1
    try:
        s = cr.summary(a.custodian_runs, a.archive, now=getattr(a, "now", None))
    except cr.RunRecordError as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 1
    print(json.dumps(s, indent=2) if getattr(a, "json", False) else cr.render_summary(s))
    return 0 if s["ok"] else 3


def cmd_status(a) -> int:
    if getattr(a, "custodian_runs", None):
        return _custodian_runs_status(a)
    m = open_manifest(a.deployment)
    rows = controller.status(m, backend_for(m))
    if getattr(a, "json", False):
        print(json.dumps(status_record(m, rows), indent=2))
        return 0 if all(r.ok for r in rows) else 3
    for r in rows:
        print(f"  {r.name:<20} {r.state}")
    for hint in _signin_hints(m, rows):
        print(f"  ! {hint}")
    return 0 if all(r.ok for r in rows) else 3


def _gate_or_refuse(m: Manifest, what: str):
    """`down` and `delete` wait for a backup copying the data part (a `down` would be undone by its restart,
    and a `delete` followed by its restart would start an empty folder: a fresh genesis). They hold the gate
    shared while they run, so a backup cannot begin under them either. None means refused (and said why)."""
    from . import backup as bk
    pid = bk.copy_in_progress(m.data)
    gate = None
    if pid is None:
        try:
            gate = bk.enter_gate(m.data)
        except bk.BackupError:
            pid = bk.copy_in_progress(m.data) or "?"
    if gate is None:
        print(f"{what}: a backup (pid {pid}) is copying the data part of {m.deployment} now; run it again when the "
              f"backup is done (it starts again only what it stopped)", file=sys.stderr)
    return gate


def _signin_hints(m, rows) -> list:
    """For each unhealthy gcloud tunnel or proxy whose log shows an expired sign-in: say so, with the person's step."""
    from .gcpplace import signin_hint
    out = []
    for r in rows:
        if r.ok:
            continue
        svc = next((s for s in m.services if s.name == r.name), None)
        if svc is None or not svc.restart_unhealthy:
            continue
        hint = signin_hint(controller.since_start(controller.log_path(m, svc)))
        if hint:
            out.append(f"{r.name}: {hint}")
    return out


def cmd_down(a) -> int:
    m = open_manifest(a.deployment)
    # a backup killed mid-copy left its state_before (up:true): settled first, or the next keep-healthy tick
    # would put it back over this down's up:false and start what was just put down
    _recover_interrupted_copy(m)
    gate = _gate_or_refuse(m, "down")
    if gate is None:
        return 1
    try:
        return _cmd_down(m)
    finally:
        gate.release()


def _cmd_down(m: Manifest) -> int:
    b = backend_for(m)
    from . import console as _console
    # a console move running now would start its services again after this stop: let it finish first
    with _console.console_lock(m.data, wait=True, say=print):
        result = controller.down(m, b)
    failed = getattr(result, "failed", [])
    # KEEP the mode: a bare `up` later starts the deployment the way it ran (a session deployment must not
    # come back as resident launchd/systemd units). An explicit --session/--resident still switches it —
    # but only once everything really stopped, so a unit still holding its port is never "down".
    _save_state(m, b.name, up=bool(failed))
    if failed:
        print(f"{m.deployment}: could not stop {', '.join(failed)}; it still counts as running. Fix that and run "
              f"`arann down {m.deployment}` again.", file=sys.stderr)
        return 1
    print(f"{m.deployment} is down.")
    return 0


def cmd_env(a) -> int:
    m = open_manifest(a.deployment)
    written = open_written(a.deployment)
    # what the GCP placement took away (the emulators, the local signer) is unset, so a shell that loaded the
    # env before the apply does not keep pointing at them
    for k in written.exports:
        if k not in m.exports:
            print(f"unset {k}")
    for k, v in m.exports.items():
        print(f"unset {k}" if a.unset else f"export {k}={shlex.quote(v)}")
    return 0


def cmd_adopt(a) -> int:
    m = open_manifest(a.deployment)
    if a.tool == "console":                      # S4: a pinned mnem-cloud commit, built once per machine
        from . import console as _console
        try:
            _console.adopt(m.tools_dir, Path(a.path).expanduser().resolve(), python=sys.executable)
        except (_console.ConsoleError, subprocess.CalledProcessError, OSError) as e:
            print(f"adopt failed: {e}", file=sys.stderr)
            return 1
        print(f"  next: arann console {m.deployment} install --owner you@example.org")
        return 0
    if a.tool not in m.toolchain:
        print(f"no toolchain entry {a.tool!r}", file=sys.stderr)
        return 1
    src = Path(a.path)
    try:
        kind = toolchain.executable_kind(src)
    except OSError as e:
        print(f"adopt failed: cannot read {src}: {e.strerror}", file=sys.stderr)
        return 1
    if not toolchain.runs_here(kind):
        what = f"a {kind} executable" if kind else "not an executable (no Mach-O or ELF header)"
        print(f"adopt failed: {src} is {what}, which does not run on this machine", file=sys.stderr)
        return 1
    print(f"  {src.name}: {kind} executable")
    try:
        toolchain.adopt(m.tools_dir, m.toolchain[a.tool], host_platform(), src)
    except (toolchain.ToolchainError, OSError) as e:
        print(f"adopt failed: {e}", file=sys.stderr)
        return 1
    try:
        b = backend_for(m)
        users = [sv.name for sv in m.local_services()
                 if any(f"/{a.tool}/" in arg for arg in sv.process) and b.is_running(label_for(m.deployment, sv.name))]
    except BackendError:
        users = []
    if users:
        print(f"  running services still use the old binary: {', '.join(users)} — restart them "
              f"(arann down {m.deployment} && arann up {m.deployment})")
    return 0


def _read_phrase(a) -> str:
    if a.phrase_file:
        path = Path(a.phrase_file)
        try:
            if path.stat().st_mode & 0o077:
                raise SystemExit(f"{path} is readable by others; chmod 600 it first")
            return path.read_text()
        except OSError as e:
            raise SystemExit(f"cannot read {path}: {e.strerror}") from None
    if sys.stdin.isatty():
        return getpass.getpass("recovery phrase (12 or 24 words, not shown): ")
    return sys.stdin.read()


def cmd_chain_init(a) -> int:
    from .keys import SINGLE, SPLIT, derive, validator_seeds
    m = open_manifest(a.deployment)
    authority = SINGLE if a.one_key else SPLIT
    if a.one_key:
        from .gcpplace import CONTENT_PLANE
        where = {sv.name: sv.where for sv in m.services}
        here = [n for n in ("chain", *CONTENT_PLANE) if where.get(n) != "gcp"]
        if here:
            print("chain init: one key for custodian and sudo is only for an archive that runs on Google Cloud, and "
                  f"this one keeps {', '.join(here)} on this machine. Nothing was made", file=sys.stderr)
            return 1
    try:
        if a.new and (m.data / "chain" / "spec.raw.json").exists():       # before any words are made or shown
            print(f"{m.deployment} already has its chain and its recovery words; nothing was made", file=sys.stderr)
            return 1
        made = chain.Paths(m.data / "chain")
        if a.one_key and chain.public_record(made).get("authority") == SINGLE:      # made before its record kept the address
            added = chain.add_runtime_address(made, derive(_read_phrase(a), authority=SINGLE))
            print(f"{m.deployment} already has its chain. " + (
                "The address its access watcher signs with is now in its record; no key changed" if added else
                "Its record is complete; nothing was changed"))
            return 0
        source = _chain_source(m, a)                              # what makes the chain: also before any words
        if source is None:
            return 1
        if a.new:
            phrase = _new_words(f"arann chain init {m.deployment}{' --one-key' if a.one_key else ''} --new")
            if phrase is None:
                return 1
        else:
            phrase = _read_phrase(a)
        if a.one_key and len(phrase.split()) != 24:
            print("chain init: an archive made with one key needs 24 recovery words. Nothing was made", file=sys.stderr)
            return 1
        keys = derive(phrase, authority=authority)
        seeds = validator_seeds(phrase)
        del phrase                      # (only drops this name; the keystore never receives the phrase)
        paths = chain.init(root=m.data / "chain", deployment=m.deployment, seeds=seeds, keys=keys, **source)
    except (ValueError, RuntimeError, OSError) as e:         # ChainError, ApplyError and JournalError are RuntimeErrors
        print(f"chain init failed: {e}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        return _google_slow("chain init")
    except KeyboardInterrupt:
        return _build_stopped("chain init", m)
    print(f"made {paths.raw}")
    print(f"  sudo       {keys.sudo_address}   "
          + ("(the custodian: one key for both, as on a hosted archive)" if a.one_key
             else "(your //sudo key — not stored on this machine)"))
    print(f"  validator  {keys.validator_address}   (its seeds alone are in the node's keystore)")
    print(f"next: copy your keys to an encrypted disk: arann install {m.deployment} keys-backup" if a.one_key
          else f"start it with: arann up {m.deployment}")
    return 0


def _apply_error():
    from .gcpapply import ApplyError
    return ApplyError


def _build_stopped(what: str, m: Manifest) -> int:
    from . import nodebuild
    vm = any(j.state != "done" for j in nodebuild.jobs(m.data))
    print(f"\n{what}: stopped. No chain was made or changed. "
          + ("The temporary VM carries on; run the same command again to continue" if vm else "To start over, run the same command again"),
          file=sys.stderr)
    return 130


def _google_slow(what: str) -> int:
    print(f"{what}: gcloud did not answer in time. Nothing is lost: run the same command again to continue", file=sys.stderr)
    return 1


def _build_apply(m: Manifest, console):
    """The Apply a build VM's plan runs through: the doctor, a yes for each item, the journal. `console`: whether the
    self-host console half shares the project NOW (`_console_names`), which the doctor must know."""
    from . import gcpapply, gcpdoctor, gcptenant

    def make(plan, *, builder):
        if not sys.stdin.isatty():
            raise gcpapply.ApplyError("this makes a temporary VM in your Google Cloud project and asks for your yes "
                                      "first; run it in a terminal")
        doctor = lambda removing=frozenset(): gcpdoctor.checks(  # noqa: E731
            plan.deployment, plan.settings, gcpdoctor.gcloud, removing=removing, console=console,
            **gcptenant.doctor_facts(m.data, plan.settings.project))
        return gcpapply.Apply(plan, data=m.data, chain_root=m.data / "chain", ask=_one_yes(plan), doctor=doctor, builder=builder)
    return make


def _one_yes(plan, ask=None):
    """One question for the whole build, not one for each of its small steps: what it makes, and the most it can cost."""
    said: list = []

    def answer(_item: str) -> bool:
        if not said:
            costs = [i.once_usd for i in plan.items]
            price = ("What it costs is not known for this machine or region" if None in costs else
                     f"It costs {'about' if any(i.once_about for i in plan.items) else 'at most'} US${sum(costs):.2f}, once")
            said.append((ask or _yes)("\n".join(
                [f"Building your chain's program in {plan.settings.project} takes these steps:", *(f"  - {i.title}" for i in plan.items),
                 f"{price}. The machine is deleted when it is done.",
                 f"(The exact commands: arann chain build {plan.deployment} --plan)", "Run them all?"])))
        return said[0]
    return answer


def _finished_build(m: Manifest):
    """The newest finished build a chain for Google Cloud can be made from: of the commit this deployment pins, under
    this chain's name. None: the chain runs here, or nothing was built."""
    from . import nodebuild
    tool = m.toolchain.get("metarium-node")
    if tool is None or _written_chain_where(m.deployment) != "gcp":
        return None
    done = [j for j in nodebuild.jobs(m.data) if j.state == "done" and (j.commit, j.spec_name) == (tool.version, m.deployment)]
    return done[-1] if done else None


def _built_node(m: Manifest, a):
    """`_finished_build` as `chain.init`'s `remote`, or None."""
    from . import nodebuild
    job = _finished_build(m)
    if job is None:
        return None
    apply = _build_apply(m, _console_names(a))
    return nodebuild.Remote(m.data, job, lambda raw, spec: nodebuild.run_job(m, raw, spec=spec, apply=apply))


def _chain_source(m: Manifest, a) -> Optional[dict]:
    """What `chain.init` makes the chain with, for `chain init` and `begin` alike: {node, remote}. None, said, when there
    is neither a build nor a node here."""
    remote = _built_node(m, a)
    if remote is not None:
        return {"node": None, "remote": remote}
    tool = m.toolchain.get("metarium-node")
    if tool is not None and toolchain.is_installed(m.tools_dir, tool, host_platform()):
        return {"node": tool_bin(m.tools_dir, tool, host_platform()), "remote": None}
    print(f"the metarium-node binary is not installed — arann fetch {m.deployment} says how"
          + (f"; or have it built in your Google Cloud project: arann chain build {m.deployment}"
             if _written_chain_where(m.deployment) == "gcp" else ""), file=sys.stderr)
    return None


def cmd_chain_build(a) -> int:
    """Build the chain's node and runtime from Metarium's source on a temporary VM in the person's project. It changes
    no chain: an existing one keeps the runtime and node it has."""
    from . import gcprender as gr, nodebuild
    m = open_manifest(a.deployment)
    try:
        root = m.data / "chain"
        made = nodebuild.chain_build(root)
        name = a.spec_name or (made or {}).get("spec_name")
        if name is None and chain.Paths(root).raw.exists():
            print("chain build: this chain was not made from a build, so say its runtime's own name with --spec-name "
                  "(the spec_name its RPC answers to state_getRuntimeVersion). A runtime under another name cannot "
                  "upgrade it", file=sys.stderr)
            return 2
        settings = _gcp_settings(a)
        tool = m.toolchain.get("metarium-node")
        job = nodebuild.build_job(m.data, settings, deployment=m.deployment, spec_name=name or m.deployment,
                                  commit=a.commit or (tool.version if tool else ""), machine_type=a.build_machine_type)
        already = job.state == "done"
        if a.plan:
            print(f"already built: {job.id}" if already else nodebuild.plan(m, job).render())
            return 0
        job = nodebuild.run_job(m, job, apply=_build_apply(m, _console_names(a)))
    except (gr.RenderError, RuntimeError, OSError) as e:
        print(f"chain build: {e}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        return _google_slow("chain build")
    except KeyboardInterrupt:
        return _build_stopped("chain build", m)
    rec = nodebuild.record(m.data, job)
    print(f"{'already built' if already else 'built'} {job.id}: Metarium {rec['commit']}, chain {rec['spec_name']}, runtime {rec['spec_version']}")
    print(f"  node     {job.url('node')}#{rec['files']['node']['sha256']}")
    print(f"  runtime  {nodebuild.folder(m.data, job.id) / nodebuild.WASM}  (blake2-256 {rec['wasm_blake2_256']})")
    if chain.Paths(root).raw.exists():
        print("Your chain was not changed.")
    elif _written_chain_where(m.deployment) != "gcp":
        print(f"next: set services.chain.where to gcp in {manifest_path(m.deployment)}, then arann chain init "
              f"{m.deployment} (it uses a build only for a chain that runs on Google Cloud)")
    elif tool is None or (job.commit, job.spec_name) != (tool.version, m.deployment):
        print(f"next: arann chain build {m.deployment} --project {job.project}\n"
              f"  (without --commit or --spec-name: arann chain init makes {m.deployment} only from a build of the "
              f"commit arann.yaml pins, named {m.deployment})")
    else:
        # a new cloud archive has one key (checklist.py says the same): without --one-key it would be made with two
        print(f"next: arann chain init {m.deployment} --one-key --new")
    return 0


def cmd_chain_info(a) -> int:
    m = open_manifest(a.deployment)
    paths = chain.Paths(m.data / "chain")
    try:
        got = chain.info(chain_rpc(m))
    except Exception as e:  # noqa: BLE001
        print(f"the chain did not answer on {chain_rpc(m)}: {e}", file=sys.stderr)
        return 1
    ours = chain.is_ours(paths, got)
    known = chain.recorded_genesis(paths)
    print(f"  chain      {got.name}" + ("" if ours else "   ← not this deployment's chain (name or sudo differ)!"))
    if known is None:
        print(f"  genesis    {got.genesis}   (not recorded yet — `arann up {m.deployment}` records it)")
    else:
        print(f"  genesis    {got.genesis}" + ("" if known == got.genesis else
                                               f"   ← DIFFERS from the recorded {known}!"))
    print(f"  block      {got.best} (finalized {got.finalized})")
    print(f"  sudo       {got.sudo}")
    print(f"  peers      {got.peers}")
    return 0 if ours and (known is None or known == got.genesis) else 1


def _loopback_rpc(v: str) -> str:
    """An RPC URL on this machine only: nothing here may be pointed at another host."""
    from urllib.parse import urlsplit
    u = urlsplit(v.replace("ws://", "http://", 1).replace("wss://", "https://", 1))
    if u.scheme not in ("http", "https") or u.hostname not in ("127.0.0.1", "localhost", "::1") or not u.port:
        raise argparse.ArgumentTypeError("a URL on this machine with a port, like http://127.0.0.1:9955")
    return f"{u.scheme}://{u.hostname}:{u.port}"


def cmd_chain_nodes(a) -> int:
    """Every node of the chain this arann can see (hybrid H1). Reads only; nothing is signed or started."""
    from . import gcppause, gcpplace, where
    m = open_manifest(a.deployment)
    url = chain_rpc(m)
    answering, name = "this machine", None
    try:
        placed = gcpplace.read(m.data)
    except gcpplace.PlacementError as e:
        print(f"the GCP placement record cannot be read: {e}", file=sys.stderr)
        return 1
    on_gcp = bool(placed and "chain" in placed["to_gcp"])
    if a.local_rpc and not on_gcp:
        print("--local-rpc is for a chain whose node runs on GCP; here the chain's own node is this machine's",
              file=sys.stderr)
        return 2
    paths = chain.Paths(m.data / "chain")
    rec = chain.public_record(paths)
    here_account = rec.get("validator") if isinstance(rec, dict) else None
    extra: list[dict] = []
    others: list[dict] = []
    if on_gcp:
        # the chain's RPC here is the tunnel to the VM. A local node of the same chain (shape A: the laptop is a
        # full node) answers on the manifest's own, un-placed port: read it too, by its own RPC
        answering, name = f"GCE VM {placed['node']}", placed["node"]
        account = None
        # The tunnel takes the chain's own local port, so a laptop node of this chain runs on another one that
        # only the person (or H3, which will record it) knows: `--local-rpc`. Without it, the laptop's node is
        # listed from the records as not seen, never guessed.
        if a.local_rpc:
            extra.append({"url": a.local_rpc, "where": "this machine", "name": "this machine",
                          "account": here_account})
        elif (m.data / "chain" / "spec.raw.json").exists():
            others.append({"name": "this machine", "where": "this machine",
                           "health": "not seen from here (give its RPC with --local-rpc)"})
    else:
        account = here_account
    try:
        from . import gcpnode
        others += gcpnode.as_others(m.data)          # cloud nodes `arann apply --role` made (hybrid H3): named, not seen
    except Exception as e:  # noqa: BLE001
        print(f"the record of the cloud nodes cannot be read: {e}", file=sys.stderr)
        return 1
    try:
        vals = where.validators(url, lambda u, mth, p=None: chain.rpc(u, mth, p, timeout=chain.RPC_TIMEOUT))
    except Exception:  # noqa: BLE001 — unknown is said in the report
        vals = None
    try:
        rep = chain.nodes(url, validators=vals, answering=answering, answering_name=name, account=account,
                          extra=extra, other_nodes=others)
    except Exception as e:  # noqa: BLE001
        try:
            rec = gcppause.state(m.data)
        except Exception:  # noqa: BLE001
            rec = None
        if rec and rec.get("state") in ("paused", "pausing"):
            print(f"{a.deployment}: the cloud side is paused ({rec['state']} since {rec.get('since')}), so the chain "
                  f"makes no blocks and lists no nodes. Start it with: arann resume {a.deployment} --target gcp",
                  file=sys.stderr)
        else:
            print(f"the chain is not answering on {url} ({type(e).__name__}). Is it running? "
                  f"arann status {a.deployment}", file=sys.stderr)
        return 1
    print(json.dumps(rep, indent=2) if a.json else chain.render_nodes(rep))
    return 0


def cmd_chain_sleep_check(a) -> int:
    """`arann chain sleep-check --before F --after F --slept SECONDS` (hybrid H5): judge shape A's sleep test from two
    `arann chain nodes --json` readings. Reads two files; runs nothing and signs nothing."""
    from . import hybridcheck
    readings = []
    for label, path in (("before", a.before), ("after", a.after)):
        try:
            readings.append(json.loads(Path(path).read_text()))
        except (OSError, ValueError) as e:
            print(f"sleep-check: the {label} reading {path} cannot be read as JSON ({type(e).__name__})", file=sys.stderr)
            return 2
    try:
        res = hybridcheck.sleep_test(readings[0], readings[1], slept_seconds=a.slept)
    except ValueError as e:
        print(f"sleep-check: {e}", file=sys.stderr)
        return 2
    print(json.dumps(res, indent=2) if a.json else hybridcheck.render(res))
    return {True: 0, False: 1, None: 3}[res["ok"]]


def _ask_yes(prompt: str):
    def ask(text: str) -> bool:
        print(text)
        return input(prompt).strip().lower() in ("y", "yes")
    return ask


def cmd_chain_promote(a) -> int:
    """`arann chain promote <dep> [--node N | --where gcp]` (hybrid H2): make this machine's synced node (or the
    placed VM's) a validator. The checks and the finality table need no words; signing is in YOUR terminal."""
    from . import promote
    m = open_manifest(a.deployment)
    tty = sys.stdin.isatty()
    try:
        return promote.promote_command(
            m, node=a.node, where=a.where, check=a.check, tty=tty,
            read_phrase=lambda: getpass.getpass("your recovery words (12 or 24, not shown): "),
            ask=_ask_yes("  sign these? [y]es / [n]o: "))
    except (KeyboardInterrupt, EOFError):
        print("\n  stopped; run it again and it picks up where the chain is")
        return 1


def _chain_link_remove(m: Manifest) -> int:
    """Stop the tunnel unit BEFORE the record goes: without the record the unit leaves the manifest, and `arann down`
    would never stop a tunnel that still runs. A unit that will not stop keeps the record, so the next `down` can."""
    from . import gcplink
    from .backends import BackendError, label_for
    if gcplink.read(m.data) is None:
        print("no link is recorded")
        return 0
    b = backend_for(m)
    label = label_for(m.deployment, gcplink.UNIT)
    try:
        if b.is_running(label):
            print(f"  {gcplink.UNIT}: stopping")
        b.stop(label)
    except (BackendError, OSError) as e:
        print(f"link: could not stop the tunnel ({e}); the link is still recorded. Stop it "
              f"(`arann down {m.deployment}`), then remove the link", file=sys.stderr)
        return 1
    gcplink.remove(m.data)
    print("link removed and its tunnel stopped; the chain here dials no cloud node after its next start")
    return 0


def cmd_chain_link(a) -> int:
    """`arann chain link <dep> [--node N] [--local-port P] [--check | --remove]` (hybrid H3b): make this machine's
    node dial a cloud node of its chain through an IAP tunnel. One read of the VM's serial console; no resource is
    made and nothing is signed."""
    from . import gcplink
    m = open_manifest(a.deployment)
    try:
        if a.remove:
            return _chain_link_remove(m)
        gcloud = shutil.which("gcloud") or "gcloud"
        p = gcplink.plan(m, node=a.node, local_port=a.local_port, gcloud=gcloud)
        e = p["entry"]
        tunnel = gcplink.tunnel_argv({"gcloud": gcloud, "vm": e["vm"], "local_port": p["port"], "zone": e["zone"],
                                      "project": p["project"]})
        print(f"{m.deployment}: link this machine's node to cloud node {e['node']} ({e['vm']}, {p['project']})")
        print("  reads once:  " + " ".join(p["serial"]))
        print("  then runs as a unit of this deployment (arann up): " + " ".join(tunnel))
        print(f"  and starts the chain with: --reserved-nodes /ip4/127.0.0.1/tcp/{p['port']}/p2p/<the VM's peer id>")
        if a.check:
            print("checked; nothing was read from GCP or written")
            return 0
        from . import gcpapply
        rc, acct = gcpapply.gcloud(["gcloud", "config", "get-value", "account", "--quiet"])
        body = gcplink.make(m, node=a.node, local_port=a.local_port, gcloud=gcloud,
                            account=(acct.strip().splitlines() or [""])[-1] if rc == 0 else None, run=gcpapply.gcloud)
    except (gcplink.LinkError, gcplink.gcpnode.NodeRecordError) as e:
        print(f"link: {e}", file=sys.stderr)
        return 1
    except FileNotFoundError:
        print("link: gcloud is not installed here (or not on PATH); nothing was read or written", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print("link: gcloud did not answer in time; nothing was written", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"link: could not run gcloud: {e}; nothing was written", file=sys.stderr)
        return 1
    print(f"  linked: {gcplink.address(body)}")
    print(f"  the chain takes the peer, and the tunnel unit starts, when the deployment is next started: "
          f"`arann down {m.deployment}` then `arann up {m.deployment}` (`up` never restarts a running service). "
          f"Until then the VM has no peers.")
    return 0


def cmd_chain_demote(a) -> int:
    """`arann chain demote <dep> --node N | --account ADDRESS` (hybrid H2): take a validator out."""
    from . import promote
    m = open_manifest(a.deployment)
    tty = sys.stdin.isatty()
    try:
        return promote.demote_command(
            m, node=a.node, account=a.account, check=a.check, tty=tty,
            read_phrase=lambda: getpass.getpass("your recovery words (12 or 24, not shown): "),
            ask=_ask_yes("  sign it? [y]es / [n]o: "))
    except (KeyboardInterrupt, EOFError):
        print("\n  stopped; run it again and it picks up where the chain is")
        return 1


class NotReady(Exception):
    """A precondition a person can fix (the message says how)."""


def _ours_and_running(m: Manifest, *, tries: int = 1) -> "chain.Info":
    """`tries`: how often to ask before giving up. Reads only, so asking again is safe."""
    import time
    paths = chain.Paths(m.data / "chain")
    for left in reversed(range(tries)):
        try:
            got = chain.info(chain_rpc(m))
            break
        except Exception as e:  # noqa: BLE001
            if not left:
                raise NotReady(f"the chain is not answering ({e}) — run: arann up {m.deployment}") from None
            time.sleep(1)
    if not chain.is_ours(paths, got) or chain.recorded_genesis(paths) != got.genesis:
        raise NotReady(f"the chain answering is not {m.deployment}'s, or its genesis is not recorded yet — "
                       f"run: arann up {m.deployment}")
    return got


#: how often the chain is asked before a founding, a second apart when it is on Google Cloud. It must answer every time
STEADY = 20


def _steady(m: Manifest) -> None:
    """A founding signs its records one after another and cannot be resumed: one that is cut off means a new chain. So a
    connection that drops now (a phone's hotspot, a weak wifi) is refused before it begins. Reads only. One that has begun
    or is finished is left to the founding's own refusal."""
    import time

    from . import found as fnd, gcpplace
    places, placed = fnd.Places(m.data), gcpplace.read(m.data)
    if places.started.exists() or places.founding.exists():
        return
    away = bool(placed and "chain" in placed["to_gcp"])
    _ours_and_running(m, tries=3)
    if away:
        print("  checking your connection to the chain (about a minute) …", flush=True)
    for n in range(STEADY):
        try:
            chain.rpc(chain_rpc(m), "system_health")
        except Exception as e:  # noqa: BLE001
            how = ("Use a steadier connection (not a phone's hotspot)" if away else
                   f"See what the chain says (arann logs {m.deployment} chain)")
            raise NotReady(f"the chain stopped answering ({e}, at try {n + 1} of {STEADY}). A founding cannot be resumed if it "
                           f"is cut off, so it was not begun and nothing was signed. {how}, then run it again") from None
        if away:
            time.sleep(1)


def _check_words(m: Manifest, phrase: str) -> None:
    """Words supplied for an EXISTING deployment must be its words: their //sudo is the chain's sudo."""
    from .keys import authority_of, derive
    public = chain.public_record(chain.Paths(m.data / "chain"))
    if public and derive(phrase, authority=authority_of(public)).sudo_address != public.get("sudo"):
        raise NotReady("those words are not this archive's — their sudo is not the chain's sudo")


def _recover(m: Manifest, phrase: str) -> int:
    from . import found as fnd
    rec = fnd.Places(m.data).record()
    if not rec:
        raise NotReady(f"{m.deployment} is not founded yet — run: arann found {m.deployment}")
    _ours_and_running(m)
    if rec.get("pq_native_since"):
        try:
            fnd.first_pq_seed(rec, phrase)          # a rotated PQ seed is not the root's: refuse, never drill a retired one
        except fnd.FoundError as e:
            print(f"RECOVERY CHECK REFUSED — {e}", file=sys.stderr)
            return 1
    print("  checking recovery: your recovery words alone must reopen every book key …")
    with fnd.exported(dict(m.exports), unset=_dropped(m)):
        placed = _placed_store(m)                         # the escrow lives in the placed GCP bucket, if any
        store = f"gs://{placed[0]}" if placed else rec["store"]
        rep = fnd.recovery_check(phrase=phrase, rpc_ws=rec["rpc"], store=store, keyring=Path(rec["keyring"]),
                                 custodian=rec.get("custodian_addr") or "",
                                 pq_native=bool(rec.get("pq_native_since")))   # a v2 home grant: the PQ words
    fnd.record_recovery(m.data, rep)
    if not rep.get("ok"):
        detail = rep.get("error") or json.dumps({k: v for k, v in rep.items() if k != "raw"})[:1500]
        print(f"RECOVERY CHECK FAILED — do not rely on this archive until it passes: {detail}", file=sys.stderr)
        return 1
    print(f"  recovery check: passed — your recovery words reopen all {len(rep.get('channels') or [])} book keys")
    return 0


def _dropped(m: Manifest) -> list[str]:
    """What the GCP placement took out of the exports: unset for the length of a founding or a check."""
    try:
        return [k for k in open_written(m.deployment).exports if k not in m.exports]
    except SystemExit:
        return []


def _placed_store(m: Manifest):
    from . import gcpplace
    placed = gcpplace.read(m.data)
    if placed and "object-store" in placed["to_gcp"]:
        return placed["content_bucket"], placed["project"]
    return None


def _do_found(m: Manifest, phrase: str) -> int:
    from . import found as fnd
    from .keys import authority_of
    got = _ours_and_running(m, tries=5)          # the words are typed: one lost answer does not ask for them again
    rpc_ws = m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944")
    try:
        _check_words(m, phrase)
        with fnd.exported(dict(m.exports), unset=_dropped(m)):
            rec = fnd.found(deployment=m.deployment, data=m.data, rpc_ws=rpc_ws, genesis=got.genesis,
                            authority=authority_of(chain.public_record(chain.Paths(m.data / "chain"))),
                            phrase=phrase, tick_url=tick_url_for(m), placed_store=_placed_store(m))
    except (fnd.FoundError, ValueError) as e:
        print(f"found failed: {e}", file=sys.stderr)
        return 1
    print(f"  founded: sudo {rec['sudo_addr']}, custodian {rec['custodian_addr']}")
    print(f"  vault identity: {rec['vault_identity']}")
    return _recover(m, phrase)


def _seat_runtime(m: Manifest, phrase: str) -> int:
    """A one-key archive whose founding stopped before its runtime key was seated: seat it now (idempotent)."""
    from . import found as fnd
    _ours_and_running(m)
    try:
        did = fnd.finish_runtime(data=m.data, phrase=phrase, rpc_ws=m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944"))
    except (fnd.FoundError, ValueError) as e:
        print(f"runtime key: {e}", file=sys.stderr)
        return 1
    print(f"  runtime key seated on channels {', '.join(map(str, did['seated'])) or '(already)'}")
    return 0


def _make_directory(m: Manifest, phrase: str) -> int:
    """An archive whose founding stopped before its people directory was made: make it (safe to run again)."""
    from . import found as fnd
    _ours_and_running(m)
    try:
        with fnd.exported(dict(m.exports), unset=_dropped(m)):
            did = fnd.finish_directory(data=m.data, phrase=phrase, rpc_ws=m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944"))
    except (fnd.FoundError, ValueError) as e:
        print(f"people directory: {e}", file=sys.stderr)
        return 1
    print(f"  people directory: channel {did['channel_id']}")
    from . import console as _console
    try:
        _console.told_of_directory(m)
    except (RuntimeError, OSError) as e:                # the directory is made; the console learns of it at its next start
        print(f"  the custodian console does not know of it yet, or did not start again ({e}): arann down {m.deployment}, then arann up {m.deployment}")
    return 0


def _repair_vault(m: Manifest, phrase: str) -> int:
    from . import found as fnd
    try:
        with fnd.exported(dict(m.exports)):
            ident = fnd.repair_vault(data=m.data, phrase=phrase, tick_url=tick_url_for(m))
    except (fnd.FoundError, ValueError) as e:
        print(f"vault repair failed: {e}", file=sys.stderr)
        return 1
    print(f"  vault identity written: {ident}")
    return 0


def _guarded(fn, *args) -> int:
    try:
        return fn(*args)
    except (NotReady, ValueError) as e:       # ValueError: words or a record that are not what they should be
        print(str(e), file=sys.stderr)
        return 1


def cmd_found(a) -> int:
    m = open_manifest(a.deployment)

    def run() -> int:
        _steady(m)                          # before the words are asked for, and before anything is signed
        return _do_found(m, _phrase_for(a))
    return _guarded(run)


def cmd_recovery_check(a) -> int:
    m = open_manifest(a.deployment)
    phrase = _phrase_for(a)

    def run() -> int:
        _check_words(m, phrase)
        return _recover(m, phrase)
    return _guarded(run)


def cmd_chain_reset(a) -> int:
    from . import found as fnd
    m = open_manifest(a.deployment)
    from . import joinnode
    if joinnode.is_joined(m.data / "chain"):
        print(f"{m.deployment}'s node joined a chain that runs elsewhere; a reset would only drop this copy of "
              f"it. To stop a move that brought it here: arann move {m.deployment} --abandon", file=sys.stderr)
        return 1
    from . import gcpkeys, gcpplace
    placed = gcpplace.read(m.data)
    if (placed and "chain" in placed["to_gcp"]) or gcpkeys.node_one_on_gcp(m.data / "chain") is not None:
        print(f"{m.deployment}'s chain runs on GCP; a reset here would drop only this machine's copy of its "
              f"founding state while the chain keeps its own. To start over: retire the GCP side (arann retire "
              f"--side gcp, A7.7), then apply and found again", file=sys.stderr)
        return 1
    if a.confirm != m.deployment:
        print(f"this deletes {m.deployment}'s chain database and its founding state. The chain spec stays, and the "
              f"keys this founding made are set aside, not deleted. To go ahead, re-run with --confirm {m.deployment}", file=sys.stderr)
        return 1
    try:
        b = backend_for(m)
        running = [sv.name for sv in m.local_services() if b.is_running(label_for(m.deployment, sv.name))]
    except BackendError:
        running = []
    if running:
        # all of them, not just the chain: the reset removes state the others are using
        print(f"stop everything first ({', '.join(running)} running): arann down {m.deployment}", file=sys.stderr)
        return 1
    try:
        chain_id = chain.chain_id_of(m.data / "chain", m.deployment)
    except chain.ChainError as e:
        print(f"chain reset: {e}", file=sys.stderr)
        return 1
    done = fnd.reset_founding(m.data, m.data / "chain", chain_id)
    for line in done:
        print(f"  {line}" if "could not be read" in line else f"  set aside {line}" if " -> " in line
              else f"  removed {line}")
    print(f"reset. Start again with: arann begin {m.deployment} --existing")
    return 0


def _phrase_for(a) -> str:
    return " ".join(_read_phrase(a).split())


def _confirm_words(words: list[str], ask=None, picks: int = 3) -> bool:
    import secrets as _s
    ask = ask or (lambda prompt: getpass.getpass(prompt))     # typed back without echo
    positions = sorted(_s.SystemRandom().sample(range(len(words)), picks))
    for pos in positions:
        if ask(f"  word {pos + 1} (not shown): ").strip().lower() != words[pos]:
            return False
    return True


def _show_words(words: list[str]) -> None:
    """On the terminal's ALTERNATE screen, so the words never land in the scrollback."""
    print("\033[?1049h\033[H", end="")
    try:
        print(f"YOUR {len(words)} WORDS — write them down on paper, in order, now. They are the only way back\n"
              "into this archive; nothing on this machine keeps them, and nobody can reset them for you.\n")
        for i in range(0, len(words), 4):
            print("   " + "   ".join(f"{i + j + 1:>2}. {words[i + j]:<10}" for j in range(min(4, len(words) - i))))
        input("\nPress Enter when they are written down …")
    finally:
        print("\033[?1049l", end="", flush=True)


def _new_words(again: str) -> Optional[str]:
    """New recovery words, shown on this terminal once and proved written down. None (said why) when they were not:
    the words then exist nowhere, and nothing was made from them."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"{again} shows your new 24 words, so it needs a real terminal. Run it in a terminal, or bring "
              "existing words instead.", file=sys.stderr)
        return None
    from content.seed_words import new_mnemonic
    phrase = new_mnemonic()                       # 24 words (content.seed_words.MNEMONIC_WORDS)
    words = phrase.split()
    _show_words(words)
    print("Type back three of your words to show they are written down:")
    if not _confirm_words(words):
        print(f"Those did not match. Nothing was made; run `{again}` again for new words.", file=sys.stderr)
        return None
    return phrase


def _config_step(m, a) -> Optional[int]:
    """P6b: setup's first question, where each service runs. None means carry on with the local first run. With no
    `--preset` an interactive run is OFFERED the choice (Enter skips it); a script is not asked. Only preset 1 can be run
    here: a cloud preset is shown with its PLANNED steps and nothing is written or started. The record is written by
    `archconfig.apply_setup` only, on the person's yes bound to the plan's digest."""
    from . import archconfig as ac, gcpplace
    tty = bool(sys.stdin.isatty() and sys.stdout.isatty())
    preset = getattr(a, "preset", None)
    if _written_chain_where(m.deployment) == "gcp":        # its own settings say where it runs: nothing to choose
        why = ("so there is no preset to choose" if preset else "so its services are installed first, one at a time"
               if gcpplace.read(m.data) is None else "")
        if why:
            print(f"begin: {m.deployment} runs in Google Cloud, {why}. See what comes next with: arann checklist "
                  f"{m.deployment}", file=sys.stderr)
            return 1
        return None
    try:
        cur = ac.read(m.data)
        if cur is not None:
            if preset and preset != cur["preset"]:
                print(f"begin: {m.deployment} already records preset {cur['preset']}; to change it, plan and run a "
                      f"change: arann config plan {m.deployment} --preset {preset}", file=sys.stderr)
                return 1
            return None
        if not preset:
            if not tty:
                print(f"note: {m.deployment} has no config record; choose where its services run with --preset 1 "
                      f"(see: arann config offer)", file=sys.stderr)
                return None
            print(ac.render_offer(m.deployment))
            try:
                preset = input("Which? 1, 2, 3 (Enter to skip for now): ").strip()
            except (EOFError, OSError):                   # no one is really there to answer: skipped, never guessed
                return None
            if not preset:
                return None
            if preset not in ("1", "2", "3"):
                print("begin: choose 1, 2 or 3 here; Custom is `arann config plan " + m.deployment + " --preset custom ...`",
                      file=sys.stderr)
                return 1
        req = ac.from_preset(preset, m.deployment)
        pl = ac.plan(None, req)
        print(ac.render_plan(pl, m.deployment))
        if pl["validator"]["refusals"]:
            print("begin: this choice cannot proceed as it is (see above); nothing was written", file=sys.stderr)
            return 1
        if preset != "1":
            for line in ac.planned_cloud_steps(req, m.deployment):
                print(f"  {line}")
            print(f"begin: the first run here is preset 1. Preset {preset} is planned above and run by nothing yet; "
                  "nothing was written or started.", file=sys.stderr)
            return 1
        yes, expect = getattr(a, "yes", False), getattr(a, "expect", None)
        if yes or expect:
            if not yes or expect != pl["digest"]:
                print("begin: --yes goes with --expect, the digest shown above; nothing was written", file=sys.stderr)
                return 1
        elif tty:
            if not _yes(f"Record preset {preset} for {m.deployment}? It writes a record only."):
                print("nothing written")
                return 1
        else:
            print(f"begin: to record this and go on: arann begin {m.deployment} --preset {preset} --yes --expect "
                  f"{pl['digest']}", file=sys.stderr)
            return 1
        res = ac.apply_setup(m.data, req, yes=True, expect=pl["digest"])
        print(f"config: {res['status']} ({res['path']})")
    except ac.ConfigError as e:
        print(f"begin: {e}", file=sys.stderr)
        return 1
    return None


def cmd_begin(a) -> int:
    """The first run, in one command; on a later run it continues where it stopped. The phrase lives in
    this process's memory only."""
    from substrateinterface import Keypair

    from . import found as fnd
    m = open_manifest(a.deployment)
    code = _config_step(m, a)                          # P6b: where the services run, chosen and recorded first
    if code is not None:
        return code
    has_chain = (m.data / "chain" / "spec.raw.json").exists()
    record = fnd.Places(m.data).record()
    if a.phrase_file or a.existing:
        phrase = _phrase_for(a)
        try:
            _check_words(m, phrase)
        except (NotReady, ValueError) as e:
            print(str(e), file=sys.stderr)
            return 1
        if not record and len(phrase.split()) != 24:
            # a NEW founding is post-quantum native and needs a 24-word root (found.pq_phrase refuses a 12-word one):
            # say so now, before the toolchain is fetched or the chain spec is built, not after they exist. An
            # archive that is already founded keeps whatever root it was founded with.
            n = len(phrase.split())
            if has_chain:
                print(f"{m.deployment}'s chain was made with a {n}-word root and was never founded, and a new archive "
                      f"needs a 24-word root phrase. To start over with new words: arann delete {m.deployment}, "
                      f"then arann begin {m.deployment}.", file=sys.stderr)
            else:
                print(f"a new archive needs a 24-word root phrase (this one has {n} words). Nothing was made; give "
                      f"your 24 words, or run `arann begin {m.deployment}` for new ones.", file=sys.stderr)
            return 1
    elif has_chain or record:
        print(f"{m.deployment} already has its recovery words (its chain exists). To continue, give them back: "
              f"arann begin {m.deployment} --existing", file=sys.stderr)
        return 1
    else:
        phrase = _new_words("arann begin")
        if phrase is None:
            return 1

    steps = [("fetch", lambda: cmd_fetch(a))]
    if not has_chain:
        def _init() -> int:
            from .keys import derive, validator_seeds
            try:
                source = _chain_source(m, a)
                if source is None:
                    return 1
                p = chain.init(root=m.data / "chain", deployment=m.deployment, seeds=validator_seeds(phrase),
                               keys=derive(phrase), **source)
            except (ValueError, RuntimeError, OSError) as e:
                print(f"chain init failed: {e}", file=sys.stderr)
                return 1
            except subprocess.TimeoutExpired:
                return _google_slow("begin")
            except KeyboardInterrupt:
                return _build_stopped("begin", m)
            print(f"  chain spec made: {p.raw}")
            return 0
        steps.append(("chain", _init))
    a.session = getattr(a, "session", None)
    a.timeout = getattr(a, "timeout", controller.DEFAULT_TIMEOUT)
    a.waiting = []
    if record and not fnd.seat_complete(m.data):
        # BEFORE up: the vault seat is what the processor launches with. Founded but never seated (a
        # failure or ^C after founding, or an archive founded by an older arann) is repaired first; it
        # needs only the words and the record, not the running chain.
        steps.append(("vault", lambda: _repair_vault(m, phrase)))
    steps.append(("up", lambda: cmd_up(a)))
    if not record:
        steps.append(("found", lambda: _steady(m) or _do_found(m, phrase)))
        steps.append(("services", lambda: cmd_up(a)))     # the services that waited for the founding
    elif fnd.needs_runtime(record) or fnd.needs_directory(record):
        if fnd.needs_runtime(record):
            steps.append(("runtime key", lambda: _seat_runtime(m, phrase)))
        if fnd.needs_directory(record):
            steps.append(("people directory", lambda: _make_directory(m, phrase)))
        steps.append(("recovery", lambda: _recover(m, phrase)))
    elif not (record.get("recovery") or {}).get("ok"):
        steps.append(("recovery", lambda: _recover(m, phrase)))
    steps.append(("room", lambda: _room_step(a)))   # the local join the Reading Room reads (A6)
    for name, step in steps:
        print(f"== {name}")
        try:
            code = step()
        except NotReady as e:
            print(str(e), file=sys.stderr)
            code = 1
        if code:
            print(f"begin stopped at {name}; fix what it said, then continue with: "
                  f"arann begin {m.deployment} --existing", file=sys.stderr)
            return code
    if getattr(a, "waiting", None):
        print(f"\nYour archive {m.deployment} is founded, but these services are still waiting: "
              f"{', '.join(a.waiting)}. See why with: arann up {m.deployment}", file=sys.stderr)
        return 1
    print(f"\nYour archive {m.deployment} is running on your own chain.")
    _org_offer(m, interactive=bool(sys.stdin.isatty() and sys.stdout.isatty()))
    return 0


def _org_call(m, timeout: float = 900.0):
    """The planner's `call` over this archive's local toolbox (a seam the tests replace)."""
    from . import orgsetup
    return orgsetup.make_call(lambda method, path, body=None, timeout=30.0: _toolbox_call(m, method, path, body, timeout),
                              m.deployment, timeout=timeout,
                              pending=orgsetup.FileMap(data_dir(m.deployment) / "org-pending-invites.json"))


def cmd_org(a) -> int:
    """`arann org templates|plan|apply <dep>`: the organization root and namespaces setup offers (a template), shown as
    a plan and made only on the person's yes. `plan` writes nothing. `apply` needs `--yes` and the plan's fingerprint
    (`--expect`, printed by `plan`): it plans afresh, refuses if that is not the plan the yes was given to, and makes
    what is missing; a second apply of the same plan makes nothing. Each namespace is signed by the custodian."""
    from custodian_toolbox.org import blueprint, cards, founding, people, templates

    from . import orgsetup
    if a.action == "templates":
        for t in templates.describe():
            print(f"{t['name']:<20} {t['title']}: {t['summary']}")
        return 0
    if a.action == "cards":                      # the prompt cards of the console (§4.2): static, nothing of the archive
        if a.json:
            print(json.dumps(cards.prompt_cards(), indent=2))
        else:
            for c in cards.prompt_cards():
                print(f"{c['title']}" + (f"  (setup step {c['step']})" if c["step"] else "") + f"\n  {c['prompt']}\n  {c['note']}\n")
        return 0
    if not a.deployment:
        print(f"org: {a.action} needs a deployment: arann org {a.action} <deployment>", file=sys.stderr)
        return 2
    m = open_manifest(a.deployment)
    root = a.root or m.deployment
    try:
        call = _org_call(m)
        if a.action in ("people-plan", "people-apply"):
            if getattr(a, "deeper_path", None):          # N5: a path under a person's folder (arann/orgdeeper.py); refuses --add-person with it
                from . import orgdeeper
                return orgdeeper.run(a, m, call)
            if getattr(a, "add_person", None):
                return _org_person_add(a, m, call)
            return _org_people(a, m, call, root)
        if a.action == "plan":
            prop = founding.propose(a.template, call, root=root, ctx={"scope": m.deployment},
                                    archive=_defaults_for(a.template, m))
            if a.json:
                print(json.dumps({k: prop[k] for k in ("template", "root", "fingerprint", "plan")}, indent=2, default=str))
            else:
                print(founding.render(prop))
                print(f"\nnothing was made. On your yes, each namespace is FILED for your click in the custodian console "
                      f"(a namespace is always your decision; this command never makes one):\n  "
                      f"{orgsetup.command(m.deployment, prop, a.root)}")
            return 0 if prop["plan"]["validation"]["ok"] else 1
        try:
            with orgsetup.apply_lock(data_dir(m.deployment), "organization"):
                res = founding.apply(a.template, call, yes=bool(a.yes), expect=a.expect, root=root,
                                      ctx={"scope": m.deployment}, archive=_defaults_for(a.template, m), prepare=True)
        except founding.FoundingRefused as e:
            print(f"org: {e}", file=sys.stderr)
            return 1
        print(f"org: {orgsetup.summary(res)}")
        return 1 if res["status"] == "stopped" else 0
    except (templates.TemplateError, blueprint.BlueprintError, people.PeopleRefused) as e:
        print(f"org: {e}", file=sys.stderr)
        return 2
    except orgsetup.OrgError as e:
        print(f"org: {e}", file=sys.stderr)
        return 1


def _defaults_for(template: str, m) -> Optional[str]:
    """N1: the `blank` template also plans the archive's default namespaces (`custodian_toolbox.org.defaults`)."""
    return m.deployment if template == "blank" else None


def _system_index_version(m):  # pragma: no cover — assembles the index folder from this checkout to name its version
    """`a<digest>` of the index folder this checkout builds (as `arann apply` names its App Engine version), or None."""
    import tempfile

    from . import gcpbuild, gcpplace, gcprender as gr
    from .upgrade import version_id
    placement = gcpplace.read(m.data) or {}
    if not placement:
        return None
    s = gr.GcpSettings.from_spec(_gcp_spec(m.deployment), project=placement.get("project"), region=placement.get("region"),
                                 zone=placement.get("zone"))
    with tempfile.TemporaryDirectory(prefix="arann-index-") as d:
        return version_id(gcpbuild.assemble(Path(d), deployment=m.deployment, settings=s,
                                            pusher=gcpbuild.index_pusher(m.data)))


def cmd_system(a) -> int:
    """`arann system <dep> plan|apply`: populate /system after the first install, or adopt the running system services
    (design §9, Q23). `plan` writes nothing and prints the plan_digest; `apply` needs `--yes` and `--expect <digest>`,
    plans again, refuses if it moved, and files only what the plan showed. Nothing is redeployed."""
    from custodian_toolbox import system_services as ss

    from . import gcpapply, gcpplace, orgsetup, systemsvc
    m = open_manifest(a.deployment)
    call = systemsvc.make_call(lambda method, path, body=None, timeout=30.0: _toolbox_call(m, method, path, body,
                                                                                           timeout))
    kw = dict(git=systemsvc.git_runner(), gcloud=gcpapply.gcloud, call=call,
              index_version=lambda: _system_index_version(m), placement=gcpplace.read(m.data))
    try:
        if a.action == "plan":
            planned = systemsvc.gather(m, **kw)
            print(systemsvc.as_json(planned) if a.json else systemsvc.render(planned, m.deployment))
            return 0
        if not a.yes or not a.expect:
            print("system: apply needs the person's yes and the plan's digest: --yes --expect <plan_digest> "
                  f"(from `arann system {m.deployment} plan`)", file=sys.stderr)
            return 2
        # THE UPGRADE'S LOCK TOO: populating and an upgrade both write the same code books and installed.json entries
        with upgrade_lock(m.data), orgsetup.apply_lock(data_dir(m.deployment), "system services"):
            res = systemsvc.apply(m, expect=a.expect, include_differs=bool(a.include_differs), **kw)
    except (ss.SystemServiceRefused, systemsvc.SystemError_, _UpgradeLocked) as e:   # Locked: nothing was written
        print(f"system: {e}", file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2, default=str))
    return 0 if res["status"] == "done" else 1


def _people_specs(path: Optional[str]) -> list:
    """The first people, from a JSON file (`-` for stdin): `[{name, email?, namespaces: [PATH, ...], seat?}]`."""
    if not path:
        raise SystemExit("org: say who the first people are: --people FILE, a JSON list of "
                         "{name, email?, namespaces: [PATH, ...], seat?}")
    try:
        text = sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()
        return json.loads(text)
    except (OSError, ValueError) as e:
        raise SystemExit(f"org: could not read the people ({e})") from None


def _stdout_is_terminal() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def _show_links(cards, res: dict, h: dict, call, who: str) -> None:
    """Print the hand-over card (the intake link, shown ONCE) only when stdout is a terminal AT THIS MOMENT. The terminal test
    before the apply can be outrun (a console click landing between the plan and the apply turns a filing run into an
    invite run); if the output is no longer a terminal the link is NOT printed and the pending trail is kept, so the person's
    own terminal picks it up when they run the same command again."""
    if h["links"] and not _stdout_is_terminal():
        print(f"{who}: an invite was made, but its link is not shown here because the output is not a terminal. Run the same "
              "command again in your own terminal: it finds the invite and shows its link.", file=sys.stderr)
        return
    if h["links"]:
        print("\n" + cards.render_card(cards.step_card("handover", res, intake_base=h["intake"])))
    getattr(call, "release", lambda: None)()


def _refuse_link_to_a_pipe(who: str, makes_invite: bool) -> bool:
    """The intake link is shown ONCE, on the person's own terminal. A run that would make an invite (and so print its link)
    while its output is not a terminal (an assistant's run, a pipe, a file) is refused before anything is made: prints why
    and returns True. Shared by `first-user apply` and `org people-apply` (both the one-person and the bulk route)."""
    if makes_invite and not _stdout_is_terminal():
        print(f"{who}: this run makes an invite and prints its link once. Run this command in your own terminal (not through an "
              "assistant, a pipe or a file), so the link stays with you. Nothing was made.", file=sys.stderr)
        return True
    return False


def cmd_first_user(a) -> int:
    """`arann first-user plan|apply <archive> --name NAME [--email E] [--slug S]` (P1b, arann/firstuser.py): the first Reading Room
    user as ONE fingerprinted plan: the default namespaces and the person's folder (each FILED for the person's console click,
    never made here), the repo book (the person's click, not made here), the person, their seat and invite, and the intake link
    shown once. `plan` writes nothing. `apply` needs `--yes --expect <fingerprint>` and is safe to run again after each click."""
    from custodian_toolbox.org import cards, people

    from . import firstuser as fu
    from . import orgsetup
    existing = fu.existing_deployments(home())
    try:
        fu.check_name(a.deployment, existing)                # FIRST: nothing is opened or asked for a name that is refused
    except fu.FirstUserRefused as e:
        print(f"first-user: {e}", file=sys.stderr)
        return 1
    m = open_manifest(a.deployment)
    person = {"name": a.name, **({"email": a.email} if getattr(a, "email", None) else {}),
              **({"slug": a.slug} if getattr(a, "slug", None) else {})}
    ctx = {"scope": m.deployment}
    try:
        call = _org_call(m)
        p = fu.propose(m.deployment, person, call, ctx, existing=existing)
        cmd = (f"arann first-user apply {m.deployment} --name {shlex.quote(a.name)}"
               + (f" --email {shlex.quote(a.email)}" if getattr(a, "email", None) else "") + f" --slug {shlex.quote(p['person']['slug'])}"
               + (f" --console-port {a.console_port}" if a.console_port != 8000 else "") + " --yes --expect ")
        if a.action == "plan":
            if a.json:
                print(json.dumps({**{k: p[k] for k in ("archive", "person", "path", "repo", "fingerprint", "confirmation", "parts",
                                                       "blocked")}, "namespaces": p["namespaces_listed"]}, indent=2, default=str))
            else:
                print(fu.render(p))
                print("\nnothing was made." + ("" if p["blocked"] else f" On your yes (the folder name is permanent):\n  {cmd}{p['fingerprint']}"))
            return 1 if p["blocked"] else 0
        if _refuse_link_to_a_pipe("first-user", fu.makes_invite(p)):
            return 1
        with orgsetup.apply_lock(data_dir(m.deployment), "first user"):
            res = fu.apply(m.deployment, person, call, yes=bool(a.yes), expect=a.expect, ctx=ctx, existing=existing)
    except (fu.FirstUserRefused, orgsetup.OrgError, PermissionError) as e:
        print(f"first-user: {e}", file=sys.stderr)
        return 1
    mark = {"done": "done", "filed": "filed for your click", "waiting": "after your click", "console": "your click in the console",
            "earlier": "shown once, earlier",
            "ready": "ready", "failed": "STOPPED"}
    for x in res["parts"]:
        print(f"  {x['part']:<11} {mark.get(x['state'], x['state'])}")
    h = people.handover(res, f"http://intake.local:{a.console_port}")
    _show_links(cards, res, h, call, "first-user")
    for w in res.get("warnings") or []:
        print(f"first-user: warning, {w}", file=sys.stderr)
    if res["status"] != "done" and not res["invites"]:
        print(f"first-user: filed for your click in the custodian console (a namespace is always your decision; this command "
              f"never makes one). After you approve them, run the same command again:\n  {cmd}{res['fingerprint']}")
    return 0 if res["status"] != "stopped" else 1


def _org_person_add(a, m, call) -> int:
    """N3: `arann org people-plan|people-apply <dep> --add-person NAME [--email E] [--slug S]`: ONE fingerprinted plan of the
    person, their folder `parann/<archive>/<slug>/`, their seat (that folder only) and their invite. `people-plan` writes
    nothing and shows the four parts, the folder's confirmation (a slug is permanent) and the command. `people-apply` needs
    `--yes --expect <fingerprint>`: it FILES the folder for the person's click in the custodian console and makes nothing
    else; after the click, the same command adds the person and makes the invite (one link, shown once)."""
    from custodian_toolbox.org import cards, people
    from custodian_toolbox.org import person_add as pa

    from . import orgsetup
    person = {"name": a.add_person, **({"email": a.email} if getattr(a, "email", None) else {}),
              **({"slug": a.slug} if getattr(a, "slug", None) else {})}
    ctx = {"scope": m.deployment}
    try:
        prop = pa.propose(m.deployment, person, call, ctx)
    except pa.PersonAddRefused as e:
        print(f"org: {e}", file=sys.stderr)
        return 1
    cmd = (f"arann org people-apply {m.deployment} --add-person {shlex.quote(a.add_person)}"
           + (f" --email {shlex.quote(a.email)}" if getattr(a, "email", None) else "") + f" --slug {prop['person']['slug']}"
           + (f" --console-port {a.console_port}" if a.console_port != 8000 else "") + " --yes --expect ")
    if a.action == "people-plan":
        if a.json:
            print(json.dumps({k: prop[k] for k in ("archive", "person", "path", "fingerprint", "expires_at", "confirmation", "parts", "blocked", "plan")},
                             indent=2, default=str))
        else:
            print(pa.render(prop))
            print("\nnothing was made." + (f" Set the archive up first: arann first-user plan {m.deployment} --name {shlex.quote(a.add_person)}"
                                           if prop["blocked"] else f" On your yes (the folder name is permanent):\n  {cmd}{prop['fingerprint']}"))
        return 1 if prop["blocked"] else 0
    state = {x["part"]: x["state"] for x in prop["parts"]}
    if _refuse_link_to_a_pipe("org", state.get("invite") != "done" and (state.get("folder") == "done" or bool(getattr(a, "approval", None)))):
        return 1
    try:
        kit = orgsetup.approval_kit(m, data_dir(m.deployment), getattr(a, "approval", None))
        with orgsetup.apply_lock(data_dir(m.deployment), "people"):
            res = pa.apply(m.deployment, {**person, "slug": prop["person"]["slug"]}, call, yes=bool(a.yes), expect=a.expect,
                           ctx=ctx, **kit)
    except (pa.PersonAddRefused, orgsetup.OrgError, PermissionError) as e:
        print(f"org: {e}", file=sys.stderr)
        return 1
    mark = {"done": "done", "filed": "filed for your click", "waiting": "after your click", "failed": "STOPPED", "ready": "ready"}
    for x in res["parts"]:
        print(f"  {x['part']:<8} {mark.get(x['state'], x['state'])}")
    h = people.handover(res, f"http://intake.local:{a.console_port}")
    _show_links(cards, res, h, call, "org")
    for w in res.get("warnings") or []:                     # after the link, so a warning never hides it
        print(f"org: warning, {w}\n  If the link above did not show, run the same command again WITHOUT --approval: it finds "
              "everything made and picks up the invite.", file=sys.stderr)
    if res["status"] == "stopped":
        stopped = [r for r in res["results"] if r["state"] == "refused"]
        print(f"org: stopped at {stopped[0]['id']}: {stopped[0].get('why')}\nTo continue, with the same yes:\n  {cmd}{res['fingerprint']}"
              + ("\n(this run used a console approval: the plan has moved, so get a NEW approval for the new fingerprint "
                 "and add --approval FILE)" if getattr(a, "approval", None) else ""))
        return 1
    if res["status"] == "waiting":
        print(f"org: the folder {res['path']}/ is filed for your click in the custodian console (a namespace is always your "
              f"decision; this command never makes one). After you approve it, run the same command again:\n  {cmd}{res['fingerprint']}")
    return 0


def _org_people(a, m, call, root: str) -> int:
    """Steps 8 and 9: `arann org people-plan|people-apply <dep> --template T --people FILE`. A SEPARATE plan from the
    organization's (step 7): each person is added to the directory as a pending person (granted nothing) and given an
    invite that carries the custodian's grants (`namespaces`) and binds the person. `people-plan` writes nothing and
    prints the plan, its fingerprint and the command; `people-apply` needs `--yes` and that fingerprint, invites only
    into namespaces the organization already has, and prints the intake and one link per person (step 9), to hand over
    yourself. Each write is
    signed by the custodian: with nobody to sign it stops, says so, and prints the command to run again."""
    from custodian_toolbox.org import cards, people, templates

    from . import orgsetup
    specs = _people_specs(a.people)
    bp = templates.instantiate(a.template, root=root)
    ctx = {"scope": m.deployment}
    shown = shlex.quote(a.people)
    cmd = (f"arann org people-apply {m.deployment} --template {a.template}" + (f" --root {shlex.quote(a.root)}" if a.root else "")
           + f" --people {shown}" + (f" --console-port {a.console_port}" if a.console_port != 8000 else "") + " --yes --expect ")
    if a.action == "people-plan":
        prop = people.propose(bp, specs, call, ctx)
        if a.json:
            print(json.dumps({k: prop[k] for k in ("people", "root", "fingerprint", "blocked", "plan")}, indent=2, default=str))
        else:
            print(cards.render_card(cards.step_card("people", prop, command=cmd + prop["fingerprint"])))
            print("\nnothing was made." + (" Found the organization first: arann org plan " + m.deployment if prop["blocked"] else ""))
        return 0 if cards.step_card("people", prop)["state"] != "blocked" else 1
    from custodian_toolbox.org import plan as _pl
    shown_plan = people.propose(bp, specs, call, ctx)["plan"]
    if _refuse_link_to_a_pipe("org", any(st["id"].startswith("invite:") and st["state"] != _pl.EXISTS for st in shown_plan["steps"])):
        return 1
    try:
        with orgsetup.apply_lock(data_dir(m.deployment), "people"):
            res = people.apply(bp, specs, call, yes=bool(a.yes), expect=a.expect, ctx=ctx)
    except (people.PeopleRefused, orgsetup.OrgError) as e:
        print(f"org: {e}", file=sys.stderr)
        return 1
    stopped = [r for r in res["results"] if r["state"] == "refused"]
    added = [r["id"].split(":", 1)[1] for r in res["results"] if r["state"] == "done" and r["tool"] == "directory_add_person"]
    print("org: " + (f"added {', '.join(added)}" if added else "added nobody new")
          + (f"; stopped at {stopped[0]['id']}: {stopped[0].get('why')}" if stopped else ""))
    h = people.handover(res, f"http://intake.local:{a.console_port}")
    _show_links(cards, res, h, call, "org")                 # the links are out: only now is the pending trail dropped
    if res["status"] == "stopped":
        print(f"To continue, with the same yes:\n  {cmd}{res['fingerprint']}")
        return 1
    return 0


def _org_offer(m, *, interactive: bool = False, call=None, ask=None) -> None:  # noqa: ARG001 — the old signature, kept for callers
    """The last thing `arann begin` does. An archive has NO organization root of its own (decision 2026-12-15): `begin` no
    longer proposes one, asks about one or files one. It points at the first-user plan, which lists the default namespaces
    (`/kilai`, `/parann`, `/apps`, `/system/services`) and makes nothing until the person's yes. It reads nothing from the
    toolbox, so it cannot fail a begin that succeeded."""
    print(f"\nNext, when you are ready: your first user and the archive's default namespaces, as ONE plan that makes nothing "
          f"until your yes:\n  arann first-user plan {m.deployment} --name \"<their name>\" [--email <their email>]\n"
          f"(An archive has no organization root of its own. `arann org templates` lists other shapes, which you choose on purpose.)")


def manifest_or_template(deployment: str) -> tuple[Manifest, bool]:
    """The deployment's manifest, or — when it has none yet (the new side of a move) — the template as
    it WOULD be written, read in memory. Writes nothing."""
    path = manifest_path(deployment)
    if path.is_file():
        return open_manifest(deployment), True
    import yaml
    raw = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())
    # the ports `arann init` WOULD give it (ports.peek writes nothing), not block 0's: on a machine where
    # another deployment holds block 0, a plan checked against 9944 would see that deployment's chain
    try:
        raw["spec"]["portOffset"] = ports.peek(home(), deployment)
    except ports.PortError as e:
        raise SystemExit(f"plan: {e}") from None
    return parse(raw, deployment=deployment, data=data_dir(deployment), tools_dir=tools_dir()), False


def cmd_where(a) -> int:
    from . import where
    m = open_manifest(a.deployment)
    try:
        rows = controller.status(m, backend_for(m))
    except BackendError:
        rows = []
    pic = where.picture(m, status_rows=rows)
    print(json.dumps(pic.as_json(), indent=2) if a.json else pic.render())
    return 0


def cmd_render(a) -> int:
    """The GCP plan for a deployment (A7.1): every gcloud command in order, with its monthly estimate. Runs
    nothing and changes nothing."""
    from . import gcprender as gr
    m = open_manifest(a.deployment)
    try:
        settings = _gcp_settings(a)
        target = a.target or ("hybrid" if m.target == "hybrid" else "gcp")
        if a.role:                                   # hybrid H3: the plan `apply --role` would run
            from . import gcpnode
            plan = gr.render_node(m, settings, node=a.node if a.node is not None else gcpnode.next_number(m.data),
                                  role=a.role)
        elif a.node is not None:
            print("render --node needs --role validator|node", file=sys.stderr)
            return 2
        else:
            plan = gr.render(m, settings, all_to_gcp=(target == "gcp"))
    except (gr.RenderError, gcpnode_error()) as e:
        print(f"render: {e}", file=sys.stderr)
        return 2
    print(gr.dumps(plan) if a.json else plan.render())
    return 0


def gcpnode_error():
    from .gcpnode import NodeRecordError
    return NodeRecordError


def jn_error():
    from .journal import JournalError
    return JournalError


def _written_chain_where(deployment: str) -> str:
    w = open_written(deployment)
    return w.service("chain").where if "chain" in {s.name for s in w.services} else "local"


def cmd_apply(a) -> int:
    """Run the GCP plan (A7.4): one item at a time, each on your yes, resumable. `--abandon` closes an open
    apply (what it made stays on GCP)."""
    from . import gcpapply, gcpnode, gcprender as gr, where
    m = open_manifest(a.deployment)
    try:
        if a.abandon:
            gone = gcpapply.abandon(m.data)
            print(f"apply {gone} closed; what it made stays on GCP" if gone else "no apply is open")
            return 0
        if not sys.stdin.isatty():
            print("apply asks for your yes before each item; run it in a terminal", file=sys.stderr)
            return 2
        settings = _gcp_settings(a)
        target = a.target or ("hybrid" if m.target == "hybrid" else "gcp")
        validators = None
        if a.role:                                   # hybrid H3: one more node of the chain that runs here
            if a.target or a.console:
                print("apply --role makes one cloud node of this chain; it takes no --target or --console",
                      file=sys.stderr)
                return 2
            from . import gcpnode
            number = a.node if a.node is not None else gcpnode.next_number(m.data)
            plan = gr.render_node(m, settings, node=number, role=a.role)
            validators = lambda: where.validators(chain_rpc(m), where.default_rpc)  # noqa: E731
        elif a.node is not None:
            print("apply --node needs --role validator|node", file=sys.stderr)
            return 2
        else:
            plan = gr.render(m, settings, all_to_gcp=(target == "gcp"))
        if a.only:                                   # one service of the checklist: the same items `arann install` runs
            from . import checklist
            plan = checklist.row_plan(plan, a.only)
        console = _console_names(a)
        doctor = None
        if console is not None:
            # self-host (one project for both halves, Q9): the console half may already be there, so the doctor
            # apply runs first must accept its services and the buckets Google makes for App Engine
            from . import gcpdoctor, gcptenant
            doctor = (lambda removing=frozenset(): gcpdoctor.checks(plan.deployment, plan.settings, gcpdoctor.gcloud,
                                                                     removing=removing, console=console,
                                                                     **gcptenant.doctor_facts(m.data, plan.settings.project)))
        run = gcpapply.Apply(plan, data=m.data, chain_root=m.data / "chain", ask=_yes, doctor=doctor,
                             shared=(lambda cmd: _shared_with_console(cmd, plan.settings)) if console is not None else None,
                             phrase=lambda: getpass.getpass("your recovery words (12 or 24, not shown): "),
                             # the manifest AS WRITTEN decides where node 1 lives, never the placement record
                             chain_where=_written_chain_where(a.deployment), validators=validators,
                             # a populated system service is never deployed from the checkout (PR I2 review)
                             system=lambda: _system_view(m))
        out = run.run_all()
    except (gr.RenderError, gcpapply.ApplyError, jn_error(), gcpnode.NodeRecordError, *_checklist_errors(a)) as e:
        print(f"apply: {e}", file=sys.stderr)
        return 1
    print(f"apply {out['apply']}: {out['status']}" + (f"; ran {', '.join(out['ran'])}" if out["ran"] else ""))
    return 0


def _checklist_errors(a) -> tuple:
    if not getattr(a, "only", None):
        return ()
    from .checklist import ChecklistError
    return (ChecklistError,)


def cmd_checklist(a) -> int:
    """What the local Archivist page reads and starts: home, checklist, install, update, rollback, new
    (arann/checklist.py, arann/checklistrun.py). Exit 0 done, 3 at a step only the person can do, else a problem."""
    from . import checklist as cl, checklistrun as cr
    try:
        if a.cmd == "home":
            body = cl.home()
            print(json.dumps(body) if a.json else "\n".join(
                [f"Archivist {body['archivist']['version']}; Google account {body['google']['account'] or 'none'}"]
                + [f"  {d['name']:<24} {d['services_well']} of {d['services_total']} running, "
                   f"{d['state'].replace('_', ' ')}" for d in body["deployments"]]))
            return 0
        if a.cmd == "checklist":
            if a.check:
                cr.look_all(cr.Runner(a.deployment))
            body = cl.checklist(cl.Archive.open(a.deployment))
            print(json.dumps(body) if a.json else cl.render(body))
            return 0
        if a.cmd == "finish":
            if not a.yes:
                print("finish: nothing was changed. Say yes to it with --yes", file=sys.stderr)
                return 2
            return cr.finish(cr.Runner(a.deployment), a.step, a.state)
        if a.cmd == "new":
            if not a.yes:
                print(f"new: sets up {a.name} on this computer for the Google project {a.project} ({a.region}); nothing is "
                      f"made in Google Cloud. Re-run with --yes", file=sys.stderr)
                return 2
            print(f"wrote {cr.new(a.name, a.project, a.region, root=home())}")
            return 0
        if a.cmd != "rollback" and bool(a.service) == bool(a.all):
            print(f"{a.cmd}: name one service, or --all", file=sys.stderr)
            return 2
        r = cr.Runner(a.deployment)
        if a.cmd == "install" and a.service == "keys-backup" and not a.yes and sys.stdin.isatty():
            try:
                return cr.guide_backup(r, ask=input, arann=main)
            except (KeyboardInterrupt, EOFError):          # Ctrl-C at a question: no traceback
                print("\nStopped. Nothing is lost, and a copy that was already finished stays. Run this again when you are "
                      "ready.")
                return cr.YOUR_TURN
        if not a.yes:
            print(cl.render(cl.checklist(r.a)) + f"\n\n{a.cmd}: nothing was run. Say yes to it with --yes", file=sys.stderr)
            return 2
        if a.cmd == "install":
            return cr.install(r, a.service, expect=a.expect)
        if a.cmd == "update":
            return cr.update(r, a.service, ["update", a.deployment, a.service or "--all", "--yes",
                                            *(["--to", a.to] if a.to else [])], to=a.to, expect=a.expect)
        return cr.rollback(r, a.service)
    except (cr.Busy, _UpgradeLocked) as e:                # nothing was started: not a failure
        print(f"{a.cmd}: {e}", file=sys.stderr)
        return cr.BUSY if a.cmd == "update" else 1
    except (cl.ChecklistError, jn_error()) as e:
        print(f"{a.cmd}: {e}", file=sys.stderr)
        return 1


def cmd_autopause(a) -> int:
    """`arann autopause <dep> [status|on|off|wake]`: does the chain node sleep while nobody uses the archive (arann/autopause.py)."""
    from . import autopause as ap, checklist as cl, checklistrun as cr
    if a.hours is not None and (a.action != "on" or not ap.MIN_HOURS <= a.hours <= ap.MAX_HOURS):
        print(f"autopause: --hours goes with `on`, and is {ap.MIN_HOURS} to {ap.MAX_HOURS}", file=sys.stderr)
        return 2
    try:
        r = cr.Runner(a.deployment)
        if a.action == "status":
            print(f"{a.deployment}: " + (ap.words(ap.look(r.a, r.run)) if ap.there(r.a.data) else
                                         "no auto-pause: the chain node stays on"))
            return 0
        if not a.yes:
            what = {"on": f"turns auto-pause on: the chain node stops after {a.hours or 'the set number of'} hours without use, and "
                          "starts when somebody needs it, which can take a few minutes. Files can be opened while it sleeps. Where the "
                          "keeper is not there yet, it is installed in your Google project",
                    "off": "turns auto-pause off, and starts the chain node if it sleeps. It then costs what it did before",
                    "wake": "starts the chain node if it sleeps"}[a.action]
            print(f"autopause: this {what}. Nothing was done. Say yes to it with --yes", file=sys.stderr)
            return 2
        return cr.auto_pause(r, a.action, a.hours)
    except (cr.Busy, cl.ChecklistError, ap.AutoPauseError, jn_error()) as e:
        print(f"autopause: {e}", file=sys.stderr)
        return 1


def cmd_copies(a) -> int:
    """Copies of a cloud archive on the person's own hard disks (arann/diskcopies.py). `setup` prints; it erases nothing."""
    from . import checklist as cl, diskcopies as dc
    try:
        if (a.action == "copy") != bool(a.volume):
            print("copies: `copy` takes the name of one disk (arann copies " + a.deployment + "), and nothing else does",
                  file=sys.stderr)
            return 2
        c = dc.Copies(a.deployment)
        if a.action == "copy":
            return c.copy(a.volume, yes=a.yes, checked=a.disk_checked)
        if a.action != "status":
            return c.connect() if a.action == "connect" else c.setup()
        if a.check:
            c.look()
        body = c.status()
        print(json.dumps(body) if a.json else dc.render(body))
        return 0
    except (cl.ChecklistError, jn_error()) as e:
        print(f"copies: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130                                           # what was copied is recorded, and the next copy carries on


def eval_env(m: Manifest) -> dict:
    """Where the e2e checks look, from the deployment AS PLACED (A7.5b): the index's URL (local, or the
    public App Engine URL), the media port (the local server, or the proxy to the private one on GCP), the
    processor, and the store (the local bucket, or the GCP one)."""
    from . import gcpplace

    def port(name: str) -> int:
        try:
            return m.service(name).ports[0]
        except (KeyError, IndexError):
            raise SystemExit(f"eval: this deployment has no {name} service with a port; eval checks the "
                             f"index, the media server and the processor") from None
    placed = gcpplace.read(m.data) or {}
    on_gcp = set(placed.get("to_gcp") or [])
    return {
        "ARANN_INDEX_URL": placed["index_url"] if "index" in on_gcp else f"http://127.0.0.1:{port('index')}",
        "ARANN_MEDIA_URL": f"http://127.0.0.1:{port('media')}",
        "ARANN_PROCESSOR_URL": f"http://127.0.0.1:{port('processor')}",
        "ARANN_STORE_REF": (f"gs://{placed['content_bucket']}" if "object-store" in on_gcp
                            else f"gs://arann-{m.deployment}-content"),
    }


def cmd_eval(a) -> int:
    """The end-to-end check for any target (A7.5b): create a book, write, anchor, read back through the index
    and the media server, verify against the chain. It WRITES a book into the archive and signs on chain with
    the custodian's key, so it runs only with --confirm <deployment>, for a throwaway deployment."""
    m = open_manifest(a.deployment)
    if a.confirm != a.deployment:
        print(f"eval writes a new book into {a.deployment} and signs it on its chain. Run it only on a throwaway "
              f"deployment, with: arann eval {a.deployment} --confirm {a.deployment}", file=sys.stderr)
        return 2
    founding = m.data / "founding.json"
    try:
        rec = json.loads(founding.read_text())
    except (OSError, ValueError):
        print(f"eval: {a.deployment} is not founded (no readable {founding})", file=sys.stderr)
        return 1
    if not isinstance(rec, dict) or rec.get("deployment") != a.deployment:
        print(f"eval: {founding} is not {a.deployment}'s founding record", file=sys.stderr)
        return 1
    test = Path(__file__).resolve().parents[1] / "tests" / "test_live_stack.py"
    if not test.is_file():
        print(f"eval: {test} is not in this arann (it runs from a checkout)", file=sys.stderr)
        return 1
    env = {**os.environ, **m.exports, **eval_env(m),
           "ARANN_FOUNDING": str(founding), "ARANN_LIVE_WRITE": a.deployment, "ARANN_EVAL_STRICT": "1"}
    for k in ("STORAGE_EMULATOR_HOST", "DATASTORE_EMULATOR_HOST", "GOOGLE_APPLICATION_CREDENTIALS"):
        if k not in m.exports:
            env.pop(k, None)                    # placed on GCP: no emulator, and your own login
    for k, v in eval_env(m).items():
        print(f"  {k}={v}")
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(test)],
                          env=env, cwd=str(test.parents[1])).returncode

def _refuse_move_when_placed(deployment: str) -> bool:
    from . import gcpplace
    if gcpplace.read(data_dir(deployment)):            # no manifest needed: a new machine has none yet
        print(f"move: {deployment} has parts placed on GCP by `arann apply`; moving a placed deployment is A7.7. "
              f"Until then, `arann where {deployment}` shows what runs where", file=sys.stderr)
        return True
    return False


def cmd_plan_move(a) -> int:
    if _refuse_move_when_placed(a.deployment):
        return 1
    from . import moveplan
    from .side import SideError, load_side, local_side
    try:
        remote = load_side(a.from_side or a.to_side)
    except SideError as e:
        print(f"plan-move: {e}", file=sys.stderr)
        return 2
    m, exists = manifest_or_template(a.deployment)
    if not a.from_side and not exists:
        print(f"plan-move: {a.deployment} has no deployment on this machine to move", file=sys.stderr)
        return 1
    try:
        plan = moveplan.plan_move(deployment=a.deployment, local=local_side(m), remote=remote,
                                  from_remote=bool(a.from_side), manifest=m, manifest_exists=exists)
    except moveplan.PlanError as e:
        print(f"plan-move: {e}", file=sys.stderr)
        return 1
    print(json.dumps(plan.as_json(), indent=2) if a.json else plan.render())
    return 0 if plan.ready else 1


def _yes(prompt: str) -> bool:
    """The person's yes, typed at the terminal. Without a terminal there is no one to say it: no."""
    if not sys.stdin.isatty():
        print(prompt + "\n(no terminal to answer on: taken as no)", file=sys.stderr)
        return False
    print(prompt)
    return input("  yes / no: ").strip().lower() in ("y", "yes")


def _words_at_prompt() -> str:
    from .move import MoveError
    if not sys.stdin.isatty():
        raise MoveError("arann move asks for your recovery words at a hidden prompt; run it in a terminal")
    return getpass.getpass("your recovery words (12 or 24, not shown): ")


def _move_ops(m, old, j, *, exists: bool):
    from . import moveops

    def init():
        if not manifest_path(m.deployment).exists():
            if cmd_init(argparse.Namespace(deployment=m.deployment)):
                from .move import MoveError
                raise MoveError(f"could not write {m.deployment}'s manifest")
        return open_manifest(m.deployment)
    return moveops.HereOps(m, old, journal_dir=j.path.parent, backend=backend_for(m),
                           init=None if exists else init)


def cmd_move(a) -> int:
    """`arann move <dep> --from <side.yaml>`: run (or continue) the agreed move, step by step, asking for the
    person's word at each chain write and before the switch-over. `--abandon` stops it before the
    switch-over. A move to GCP (`--to`) waits for A7."""
    if _refuse_move_when_placed(a.deployment):
        return 1
    from . import journal as jn
    from . import move as mv
    from . import moveplan
    from .side import SideError, load_side, local_side
    try:
        remote = load_side(a.from_side or a.to_side)
    except SideError as e:
        print(f"move: {e}", file=sys.stderr)
        return 2
    m, exists = manifest_or_template(a.deployment)
    try:
        plan = moveplan.plan_move(deployment=a.deployment, local=local_side(m), remote=remote,
                                  from_remote=bool(a.from_side), manifest=m, manifest_exists=exists)
    except moveplan.PlanError as e:
        print(f"move: {e}", file=sys.stderr)
        return 1
    if not plan.runnable:
        print(plan.render())
        print("move: " + (plan.notes[0] if plan.notes else "this move cannot run yet"), file=sys.stderr)
        return 1
    try:
        j = jn.open_move(m.data)
        if j is not None and j.body.get("direction") == "config-run":
            print(f"move: a change of configuration ({j.move_id}) is open; finish it with `arann config run {a.deployment} "
                  f"...` or undo it with `--abandon` first", file=sys.stderr)
            return 1
        if j is not None and j.body.get("direction") == "gcp-apply":
            print(f"move: apply {j.move_id} is open; finish it with `arann apply {a.deployment}` or close it "
                  f"with `arann apply {a.deployment} --abandon` first", file=sys.stderr)
            return 1
        if j is not None:
            jn.require_same_agreement(j, plan.agreement())
        elif a.abandon:
            print(f"move: {a.deployment} has no open move to abandon", file=sys.stderr)
            return 1
        else:
            print(plan.render())
            if not plan.ready:
                print("move: the preflight above has failures; fix them, then run this again", file=sys.stderr)
                return 1
            if not _yes(f"Start this move of {a.deployment} ({plan.direction})? Each chain write and the "
                        f"switch-over still wait for your word."):
                print("nothing started")
                return 0
            j = jn.create(m.data, direction=plan.direction, agreement=plan.agreement(), plan=plan.plan())
    except jn.JournalError as e:
        print(f"move: {e}", file=sys.stderr)
        return 1
    ops = _move_ops(m, remote, j, exists=exists)
    try:
        if a.abandon:
            mv.abandon(j, ops, ask=_yes, read_phrase=_words_at_prompt)
            return 0
        out = mv.run(j, ops, ask=_yes, read_phrase=_words_at_prompt)
    except (mv.MoveError, jn.JournalError, mv.Declined) as e:
        print(f"move: {e}", file=sys.stderr)
        return 1
    if out["status"] == "verified":
        print(f"the archive is here now. When you are sure, retire the old side: arann retire {a.deployment} "
              f"--side {plan.old.where} --confirm {a.deployment}")
        return 0
    print(f"move: stopped at {out['step']} ({out['status']}); run `arann move {a.deployment} "
          f"--from {a.from_side}` again to carry on", file=sys.stderr)
    return 3 if out["status"] == "waiting" else 1


def cmd_retire(a) -> int:
    """`arann retire <dep> --side <old> --confirm <dep>`: the old side of a verified move, on the person's word."""
    from . import journal as jn
    from . import move as mv
    from . import moveops
    m = open_manifest(a.deployment)
    done = [j for j in jn.journals(m.data) if j.status == "verified" and j.body.get("direction") not in ("gcp-apply", "config-run")]
    if not done:
        print(f"retire: {a.deployment} has no finished move; the old side is retired only after one",
              file=sys.stderr)
        return 1
    j = done[-1]
    old = j.body["agreement"]["old"]
    try:
        mv.retire(j, moveops.OldSideElsewhere(old.get("where", ""), a.deployment), deployment=a.deployment,
                  side=a.side, confirm=a.confirm, ask=_yes)
    except mv.MoveError as e:
        print(f"retire: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_pause(a) -> int:
    """`arann pause <dep> <service>… --why …`: hold services back (a move's switch-over, on the old side).
    `arann pause <dep> --target gcp`: stop the cloud side (gcppause)."""
    if getattr(a, "target", "local") == "gcp":
        return _gcp_pause(a, "pause")
    if not a.services or not a.why:
        print("pause: name the services and say --why (or --target gcp to pause the cloud side)", file=sys.stderr)
        return 2
    from . import switchover as so
    from .backends import label_for
    m = open_manifest(a.deployment)
    names = {s.name for s in m.local_services()}
    bad = [s for s in a.services if s not in names]
    if bad:
        print(f"pause: {m.deployment} has no service {', '.join(bad)}", file=sys.stderr)
        return 2
    b = backend_for(m)
    from . import console as _console
    try:
        # the console lock: a pause of console-auth must not land in the middle of a converge or install
        with _console.console_lock(m.data, wait=True, say=print):
            for svc in a.services:
                so.pause(m.data, svc, why=a.why, stop=lambda n=svc: b.stop(label_for(m.deployment, n)))
                print(f"  {svc}: paused ({a.why})")
    except KeyboardInterrupt:
        print("pause: stopped waiting for the console lock", file=sys.stderr)
        return 1
    except (_console.ConsoleError, OSError) as e:
        print(f"pause: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_resume(a) -> int:
    if getattr(a, "target", "local") == "gcp":
        return _gcp_pause(a, "resume")
    if not a.services:
        print("resume: name the services (or --target gcp to start the cloud side)", file=sys.stderr)
        return 2
    from . import switchover as so
    m = open_manifest(a.deployment)
    bad = [s for s in a.services if s not in {sv.name for sv in m.local_services()}]
    if bad:
        print(f"resume: {m.deployment} has no service {', '.join(bad)}", file=sys.stderr)
        return 2
    from . import console as _console
    try:
        with _console.console_lock(m.data, wait=True, say=print):
            for svc in a.services:
                so.resume(m.data, svc)
                print(f"  {svc}: no longer paused; start it with: arann up {m.deployment}")
    except KeyboardInterrupt:
        print("resume: stopped waiting for the console lock", file=sys.stderr)
        return 1
    except (_console.ConsoleError, OSError) as e:
        print(f"resume: {e}", file=sys.stderr)
        return 1
    return 0


def _validator_count(m: Manifest) -> Optional[int]:
    """How many validators the chain has, read through its RPC here; None when it does not answer."""
    from . import where
    url = m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944").replace("ws://", "http://", 1).replace(
        "wss://", "https://", 1)
    try:
        vals = where.validators(url, where.default_rpc)
    except Exception:  # noqa: BLE001 — unknown is said in the plan
        return None
    return None if vals is None else len(vals)


def _write_estimate(m, s) -> None:
    from . import gcppause
    try:
        gcppause.write_estimate(m.data, s)              # the home page's "about US$… a month" (never fatal)
    except OSError:
        pass


def _gcp_pause(a, verb: str) -> int:
    """`arann pause|resume <dep> --target gcp` (gcppause): show exactly what stops or starts, what it saves or
    costs, then do it on the person's yes (typed here, or --yes from the Archivist UI's confirmed sheet)."""
    from . import gcppause, gcpplace
    m = open_manifest(a.deployment)
    if a.services:
        print(f"{verb}: --target gcp takes no service names: it {verb}s the whole cloud side", file=sys.stderr)
        return 2
    try:
        placement = gcpplace.read(m.data)
    except gcpplace.PlacementError as e:
        print(f"{verb}: {e}", file=sys.stderr)
        return 1
    if not placement:
        print(f"{verb}: {m.deployment} has nothing placed on GCP (no gcp/placement.json)", file=sys.stderr)
        return 2
    from . import checklist as cl, checklistrun as cr
    stop = cr.in_the_way(m.data, verb, m.deployment)
    if stop:
        print(f"{verb}: {stop}", file=sys.stderr)
        return 1
    run = gcppause.gcloud_runner(placement)
    try:
        rec = gcppause.read(m.data)
        vals = _validator_count(m) if verb == "pause" and "chain" in placement["to_gcp"] else None
        # the prices are read for a person; only the console's confirmed job (--expect: its sheet showed them) skips them
        s = gcppause.survey(placement, run, validators=vals, record=rec, audit=a.plan or not a.expect)
    except gcppause.PauseError as e:
        print(f"{verb}: " + (f"Google asks you to sign in again. Run: {cl.SIGN_IN}" if gcpplace.signin_hint(str(e)) else str(e)),
              file=sys.stderr)
        return 1
    priced = s                                          # the survey that read the prices
    if a.plan:
        _write_estimate(m, priced)
        print(json.dumps(s.as_json(), indent=2) if a.json else s.render(verb))
        return 0
    if a.expect and a.expect != s.fingerprint():
        print(f"{verb}: the project changed since the plan you agreed to was shown; nothing was done. Look at the "
              f"plan again.", file=sys.stderr)
        return 1
    print(s.render(verb))
    if not a.yes and not _yes(f"\n{'Pause' if verb == 'pause' else 'Start'} {m.deployment}'s cloud side as above?"):
        print("nothing done.")
        return 1
    serving = lambda project, status: gcppause.app_serving(  # noqa: E731
        project, status, gcloud_bin=placement.get("gcloud") or "gcloud", account=placement.get("account"))
    act = cr.Pausing(cl.Records(m.data), verb)
    try:
        with act.held():                               # outermost, as every action of the checklist takes it
            stop = cr.in_the_way(m.data, verb, m.deployment)
            if stop:
                print(f"{verb}: {stop}", file=sys.stderr)
                rc = 1
            else:
                rc = _gcp_pause_now(a, verb, m, placement, run, serving, vals, priced, a.expect or s.fingerprint(), act)
            act.end(rc == 0)
            return rc
    except cl.ChecklistError as e:                     # another action holds the lock, or its record cannot be written
        print(f"{verb}: {e}", file=sys.stderr)
        return 1


def _gcp_pause_now(a, verb: str, m, placement: dict, run, serving, vals, priced, shown: str, act) -> int:
    """`_gcp_pause` after the yes, under the one-action lock."""
    from . import checklist as cl, checklistrun as cr, gcppause
    from . import console as _console
    from . import upgrade as up
    with contextlib.ExitStack() as held:
        try:
            # the locks `arann upgrade` takes, in its order (upgrade lock, then console lock): no upgrade, console
            # install or converge runs while the cloud side stops or starts. Taken after the yes, so a slow answer
            # never holds anything up; the project is read AGAIN under them, because whoever held the locks may have
            # changed it, and nothing is done unless it is still what the person agreed to.
            held.enter_context(up.upgrade_lock(m.data))
            held.enter_context(_console.console_lock(m.data, wait=True, say=print))
        except up.Locked as e:
            print(f"{verb}: {e}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print(f"{verb}: stopped waiting for the console lock; nothing was done", file=sys.stderr)
            return 1
        except OSError as e:
            print(f"{verb}: a lock folder cannot be locked ({e}); nothing was done", file=sys.stderr)
            return 1
        try:
            s = gcppause.survey(placement, run, validators=vals, record=gcppause.read(m.data), audit=False)
        except gcppause.PauseError as e:
            print(f"{verb}: {e}", file=sys.stderr)
            return 1
        if s.fingerprint() != shown:
            print(f"{verb}: the project changed while this waited for the console lock; nothing was done. Look at "
                  f"the plan again.", file=sys.stderr)
            return 1
        _write_estimate(m, priced)         # only a plan that is acted on (a refused one leaves the last estimate alone)
        try:
            if verb == "pause":
                gcppause.pause(m.data, s, run=run, app_serving=serving, on_part=act.on_part)
                return 0
            gcppause.resume(m.data, s, run=run, app_serving=serving, on_part=act.on_part)
        except gcppause.PauseError as e:
            print(f"{verb}: {e}", file=sys.stderr)
            return 1
        except OSError as e:     # a write mid-change: what already changed is in the pause record
            print(f"{verb}: {e}; check `arann where {m.deployment}` for what changed", file=sys.stderr)
            return 1
    act.silent = True                                  # everything is started: only the answer is missing now
    if not cl.is_cloud(open_written(m.deployment)):
        act.step("Waiting until the archive answers", 1, 1)
        return _wait_started(m, placement, timeout=a.wait)
    left = cr.answers_again(cr.Runner(m.deployment), act.step, timeout=a.wait)
    if left:
        print(f"{m.deployment} is started, but this does not answer yet: {', '.join(left)}. Look again with: arann checklist "
              f"{m.deployment} --check", file=sys.stderr)
    return 1 if left else 0


def _wait_started(m: Manifest, placement: dict, *, timeout: float, sleep=None, clock=None, http=None) -> int:
    """After a start: wait until the archive answers again, as `arann where` reads it (the chain answers through
    this machine, every service here is healthy) and the index on App Engine answers its /health."""
    import time
    from . import gcpapply, where
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    http = http or gcpapply._http_status
    on = set(placement.get("to_gcp") or [])
    deadline, nudged, why = clock() + timeout, False, ""
    print(f"waiting for {m.deployment} to answer again (up to {int(timeout)} s)…")
    while True:
        try:
            b = backend_for(m)
            rows = controller.status(m, b)
        except BackendError as e:
            b, rows, backend_error = None, [], str(e)
        else:
            backend_error = ""
        pic = where.picture(m, status_rows=rows)
        try:
            idx = http(placement["index_url"].rstrip("/") + "/health") if "index" in on else 200
        except Exception:  # noqa: BLE001 — not answering yet
            idx = 0
        chain_ok = pic.chain is not None
        local_ok = not backend_error and all(r.ok for r in rows)
        if chain_ok and idx == 200 and local_ok:
            c = pic.chain
            print(f"{m.deployment} is healthy again: block {c['best']} (finalized {c['finalized']}), the index "
                  f"answers, every service here is up.")
            return 0
        why = "; ".join(x for x in (
            "" if chain_ok else f"the chain does not answer yet ({pic.chain_error})",
            "" if idx == 200 else f"the index answers {idx or 'nothing'}",
            "" if local_ok else ("this machine's services cannot be read: " + backend_error if backend_error
                                 else "not up here: " + ", ".join(r.name for r in rows if not r.ok))) if x)
        if chain_ok and not local_ok and not nudged and b is not None and _state(m).get("up", True):
            nudged = True              # this machine's half (the tunnel, the proxy, the processor) catches up
            try:
                controller.up(m, b)
            except controller.UpError as e:
                why += f"; arann up: {e}"
        if clock() >= deadline:
            print(f"{m.deployment}'s cloud side is started, but it is not healthy yet: {why}. "
                  f"Look again with: arann where {m.deployment}", file=sys.stderr)
            return 1
        sleep(10)


def cmd_launch(a) -> int:
    """Run by launchd/systemd/session units: build the service's env (secrets included) and exec it."""
    from . import launch
    if a.home:
        os.environ["ARANN_HOME"] = a.home
    m = open_manifest(a.deployment)
    try:
        launch.exec_service(m, m.service(a.service))
    except (launch.LaunchError, KeyError, OSError, ValueError) as e:
        print(f"arann launch {a.deployment} {a.service}: {e}", file=sys.stderr)
        return 1
    return 0      # pragma: no cover — exec replaced the process


#: the four archive-pruning lines `--full` takes out of node.yaml (checked: a template that no longer holds
#: them makes `node join --full` fail rather than quietly write an archive node)
_ARCHIVE_LINES = """          - --state-pruning
          - archive
          - --blocks-pruning
          - archive
"""
MAX_SPEC = 64 * 1024 * 1024


def cmd_node_join(a) -> int:
    """`arann node join <dep> --spec <raw.json> --rpc <their rpc> --bootnode <multiaddr> [--full]`: a node of
    someone else's chain on this machine, and nothing else. A thin wrapper over arann/joinnode.py (the path a
    move's prepare step takes). Everything that can be checked is checked BEFORE anything is written: the
    folder must not exist, the spec must be JSON for the chain their node runs, the bootnode must resolve.
    Then it takes a port block, writes the manifest and prepares the node's folder. On any failure after
    that it removes exactly what it made (the folder did not exist before; the block is released only if
    this call took it). Starting it is `arann up`. It signs nothing and writes nothing to any chain."""
    from . import joinnode
    data = data_dir(a.deployment)
    if data.exists() or manifest_path(a.deployment).exists():
        print(f"node join: {data} already exists; a node is made only under a new name", file=sys.stderr)
        return 1
    try:
        spec_bytes = Path(a.spec).expanduser().read_bytes()
    except OSError as e:
        print(f"node join: cannot read the chainspec {a.spec}: {e}", file=sys.stderr)
        return 1
    if len(spec_bytes) > MAX_SPEC:
        print("node join: the chainspec is larger than 64 MiB", file=sys.stderr)
        return 1
    try:
        spec = json.loads(spec_bytes)
        spec_name = spec.get("name")
        is_raw = isinstance((spec.get("genesis") or {}).get("raw"), dict)
    except (ValueError, AttributeError):
        print("node join: the chainspec is not a JSON chainspec", file=sys.stderr)
        return 1
    if not is_raw:
        print("node join: the chainspec is not a RAW spec (no genesis.raw); ask for theirs as built with --raw",
              file=sys.stderr)
        return 1
    # their node over HTTP(S): chain.info and chain.rpc speak JSON-RPC over urllib, which has no ws://
    rpc_http = a.rpc.replace("ws://", "http://", 1).replace("wss://", "https://", 1)
    try:
        got = chain.info(rpc_http)
    except Exception as e:  # noqa: BLE001 — any failure to read their node stops here, before anything is written
        print(f"node join: cannot read the chain at {a.rpc} ({type(e).__name__}: {e})", file=sys.stderr)
        return 1
    try:
        addr = joinnode.peer_address(a.bootnode, rpc_http, chain.rpc)   # read-only; resolved before any write
    except Exception as e:  # noqa: BLE001
        print(f"node join: the bootnode {a.bootnode!r} cannot be used ({type(e).__name__}: {e})", file=sys.stderr)
        return 1
    if not got.genesis or not got.sudo:
        print(f"node join: the chain at {a.rpc} did not say its genesis and sudo", file=sys.stderr)
        return 1
    if spec_name != got.name:
        print(f"node join: the chainspec is for {spec_name!r} but the node at {a.rpc} runs {got.name!r}",
              file=sys.stderr)
        return 1
    template = resources.files("arann").joinpath("node.yaml").read_text()
    if a.full:
        if template.count(_ARCHIVE_LINES) != 1:
            print("node join: node.yaml no longer holds the archive-pruning lines; cannot make a full node",
                  file=sys.stderr)
            return 1
        template = template.replace(_ARCHIVE_LINES, "")
    head, sep, rest = template.partition("\nspec:\n")
    try:
        had_block = a.deployment in ports.blocks(home())
        offset = ports.allocate(home(), a.deployment)
    except ports.PortError as e:
        print(f"node join: {e}", file=sys.stderr)
        return 1
    made_parent = not data.parent.exists()
    try:
        data.mkdir(parents=True)
        manifest_path(a.deployment).write_text(f"{head}{sep}  # given by `arann node join` "
                                               f"($ARANN_HOME/_arann/ports.json)\n  portOffset: {offset}\n{rest}")
        m = open_manifest(a.deployment)
        tool = m.toolchain["metarium-node"]
        if not toolchain.is_installed(m.tools_dir, tool, host_platform()):
            raise chain.ChainError(f"the Metarium node is not installed here yet: arann adopt {a.deployment} "
                                   f"metarium-node <path to a built solochain-template-node>")
        joinnode.prepare(node_bin=tool_bin(m.tools_dir, tool, host_platform()), root=m.data / "chain",
                         spec_bytes=spec_bytes, genesis=got.genesis, sudo=got.sudo)
        joinnode.set_bootnodes(m.data / "chain", [addr])
    except BaseException as e:  # noqa: BLE001 — remove exactly what this call made, whatever went wrong
        import shutil
        shutil.rmtree(data, ignore_errors=True)            # it did not exist before this call
        if made_parent:
            try:
                data.parent.rmdir()
            except OSError:
                pass
        if not had_block:
            ports.release(home(), a.deployment)
        if not isinstance(e, Exception):
            raise
        print(f"node join: {e}", file=sys.stderr)
        return 1
    kind = "a full" if a.full else "an archive"
    print(f"{a.deployment}: {kind} node of {got.name} (genesis {got.genesis[:18]}…), bootnode {addr}, "
          f"RPC on 127.0.0.1:{9944 + offset}. Start it with: arann up {a.deployment} --session (or --resident)")
    return 0


def keeper_for(m: Manifest):
    from . import keep
    return keep.Keeper(m.deployment, home=home(), log=m.logs / "keep-healthy.log", env=controller.unit_env())


def _gcp_spec(deployment: str) -> Optional[dict]:
    spec = (read_yaml(manifest_path(deployment).read_text()) or {}).get("spec")
    raw = spec.get("gcp") if isinstance(spec, dict) else None
    return raw if isinstance(raw, dict) else None


def cmd_upgrade(a) -> int:
    """S6 U3: `arann upgrade <dep> --plan | --apply --yes | --rollback --yes` (arann/upgrade.py)."""
    from . import installed as ins
    from . import upgrade as up
    from . import zipinstall
    m = open_manifest(a.deployment)
    if getattr(a, "apply", False) or getattr(a, "rollback", False):
        from . import gcppause
        paused = gcppause.state(m.data)
        if paused:
            # App Engine is off and Cloud Run is closed: an upgrade would fail half-way, or land in a paused project
            print(f"upgrade: {m.deployment}'s cloud side is {paused['state']}; start it first with "
                  f"`arann resume {m.deployment} --target gcp`", file=sys.stderr)
            return 1
    try:
        if a.check:
            res = up.check(m, keep_last_auto=bool(a.unattended))
            if a.json:
                print(json.dumps(res, indent=2))
            else:
                print(f"{a.deployment}: on {res['current']}"
                      + (f"; latest {res['latest']}" if res["code_moves"] else "")
                      + (f"; services to move: {', '.join(res['behind'])}" if res["behind"] else "")
                      + ("" if res["available"] else "; nothing to move")
                      + (f" (could not fetch: {res['fetch_error']})" if res["fetch_error"] else ""))
                if res["available"]:
                    print(f"  plan it: arann upgrade {a.deployment} --plan; apply on the person's word: --apply --yes")
                fd = res.get("feed") or {}
                cu = res.get("chain_upgrade")
                if cu:
                    print(f"  {cu['title']}: Metarium {cu['from']} → {cu['to']} ({cu['note']})")
                if fd.get("version") or fd.get("error"):
                    print(f"  feed {fd.get('url')}: " + (f"{fd['version']} " if fd.get("version") else "")
                          + ("verified" if fd.get("ok") else f"not used ({fd.get('error')})")
                          + (f"; signed {fd['created_at'][:10]}" if isinstance(fd.get("created_at"), str) else "")
                          + (f"; per service: {', '.join(fd['behind'])}" if fd.get("behind") else ""))
                for w in fd.get("warnings") or []:
                    print(f"  WARNING: {w}")
            return 0
        if getattr(a, "feed", None):
            from . import feed as feedmod
            feedmod.set_url(m.data, None if a.feed == "default" else a.feed)
            print(f"{a.deployment}: release feed {feedmod.feed_url(m.data)}")
            return 0
        if a.auto:
            if a.auto == "nightly" and not a.yes:
                raise up.UpgradeError("auto-update applies signed, non-breaking releases with no chain write by "
                                      "itself, once a day from `arann keep`: ask the person, then re-run with --yes")
            if up.on_google(m):               # nothing of it runs here, so keep-healthy's timer only looks for updates
                k = keeper_for(m)
                if a.auto == "nightly":
                    k.on(None, resident=False)
                elif k.is_on():
                    k.off()
                up.set_auto(m.data, a.auto)
                from . import checklist as cl
                cl.Records(m.data).say("Updates install by themselves from now on" if a.auto == "nightly" else
                                       "Updates wait for you from now on")
                print(f"{a.deployment}: " + ("updates install by themselves, once a day while this computer is on: only signed "
                      "releases, never a breaking one, never a chain upgrade" if a.auto == "nightly" else
                      "updates wait for you"))
                return 0
            up.set_auto(m.data, a.auto)
            print(f"{a.deployment}: auto-update {a.auto}" + (
                " (applied by `arann keep` once a day: only signed releases, never a breaking one or one that "
                "writes to a chain; keep-healthy must be on)" if a.auto == "nightly" else ""))
            return 0
        if getattr(a, "service", None):
            # S5: ONE local service to the verified release (or back to what it ran), confirmed by the service itself
            if not a.yes:
                raise up.UpgradeError(f"moving {a.service} restarts it on other code: ask the person, then re-run "
                                      "with --yes")
            with up.upgrade_lock(m.data):
                verified = None
                if not a.rollback:
                    verified = up.verified_release(m)
                    if a.expect_version and verified.get("version") != a.expect_version:
                        raise up.UpgradeError(f"the feed now names {verified.get('version')}, not {a.expect_version} "
                                              f"(what was shown): check again; nothing moved")
                try:
                    res = up.move_service(m, a.service, rollback=a.rollback, backend=backend_for(m),
                                          verified=verified)
                finally:
                    up.refresh(m)
            print(json.dumps(res) if a.json else f"{a.deployment}: {res['service']} {res['from']} → {res['to']} "
                  f"(confirmed by {res['confirmed_by']}; service_install record: {res['record']})")
            return 0
        here = up.with_pin(m, up.checkout())
        google = up.on_google(m)
        if google and (a.rollback or a.converge):
            raise up.UpgradeError(up.BY_ONE.format(dep=a.deployment))
        if a.converge:
            if not a.yes or not os.environ.get(up.CONVERGE_MARK):
                raise up.UpgradeError("converge moves live services: it runs only from --apply/--rollback (--yes)")
            if here["dirty"]:
                raise up.UpgradeError("this checkout has uncommitted changes: converging would deploy code that is "
                                      "in no release; set them aside first (nothing moved)")
            from . import gcpapply
            from .console_bridge import console_upgrader
            from . import systemsvc
            c = up.Converge(m=m, here=here, run=gcpapply.gcloud, fetch=gcpapply._http_status, backend=backend_for(m),
                            gcp_spec=_gcp_spec(a.deployment), console=console_upgrader(m, here),
                            local_console=up.local_console(),
                            # PR I2: a populated system service is filed into its code book, then its head deployed
                            # None when this deployment runs no toolbox (nothing can be populated); one that is
                            # configured but does not answer then reads as UNREADABLE, and refuses (fail closed)
                            toolbox=systemsvc.toolbox_call_for(m, timeout=900.0),
                            git=systemsvc.git_runner(), may_file=bool(a.may_file), pin_verified=up.pin_verified,
                            # S5: every restarted service confirms the build itself; the venv's core follows the pin
                            confirm=ins.confirm, core=up.reinstall_core)
            res = c.all()
            print(json.dumps(res, indent=2) if a.json else f"{a.deployment}: every service runs {res['version']}"
                  + (f", with {up.kept_words(res['kept_programs'])}" if res["kept_programs"] else "")
                  + (f" (moved: {', '.join(res['converged'])})" if res["converged"] else " (nothing had to move)"))
            return 0
        if here.get("install") == "zip" and not a.rollback:
            fd = up.feed_check(m, call=None)    # a clone plans from tags it has; a download from the signed feed
        else:
            fd = {}
        plan = up.plan_for(m, here)
        plan.notes[:0] = fd.get("warnings") or []
        if a.apply or a.rollback:
            if not a.yes:
                print(plan.render())
                raise up.UpgradeError("an upgrade moves the code and live services: ask the person, then re-run "
                                      "with --yes")
            if here["dirty"]:
                raise up.UpgradeError("this checkout has uncommitted changes; set them aside first (nothing moved)")
            if a.apply and plan.edited and not plan.code["moves"]:     # a rollback or a converge must still work: only here
                raise up.UpgradeError(f"files of this version are not as the release has them "
                                      f"({zipinstall.first_few(plan.edited)}), so the services would run code that is in no "
                                      f"release. Nothing moved. Put those files back as they were, then try again")
            rel = plan.release or {}
            if a.apply and a.expect_plan and a.expect_plan != up.plan_id(plan):
                raise up.UpgradeError("the plan changed since it was shown (a new release, or a service moved): "
                                      "check again and show the person the new plan (nothing moved)")
            if a.apply and not a.allow_unverified:
                if plan.code["moves"] and not rel.get("signed"):
                    print(plan.render())
                    raise up.UpgradeError(f"the release pin is not verified ({rel.get('signature') or 'no pin'}); "
                                          "nothing moved. Re-run with --allow-unverified only on the person's word")
                if not plan.code["moves"] and plan.behind() and not (plan.code["at_release"] and rel.get("signed")
                                                                      and rel.get("version") == here["version"]):
                    print(plan.render())
                    raise up.UpgradeError("this checkout is not exactly a verified release, so the services would move "
                                          "to code in no release; nothing moved. Re-run with --allow-unverified only "
                                          "on the person's word")
            up.refuse_zip(plan, here, rollback=a.rollback)
            if google:
                if not (plan.code["moves"] or plan.behind()):
                    print(json.dumps({"applied": False}) if a.json else "nothing had to move")
                    return 0
                if a.allow_unverified:
                    raise up.UpgradeError("an archive on Google Cloud takes signed releases only. Nothing moved")
                up.refresh(m)              # the list takes only the release that was found last, and this plan is newer
                try:
                    res = up.through_the_list(m, to=rel.get("version"))
                finally:
                    up.refresh(m)
                print(json.dumps(res) if a.json else "upgraded")
                return 0
            with up.upgrade_lock(m.data):  # Locked: refused, nothing ran, the check file stays as it is
                try:
                    res = up.orchestrate(a.deployment, code_moves=plan.code["moves"], rollback=a.rollback,
                                         to=rel.get("tag") if plan.code["moves"] else None,
                                         may_file=True, **up.feed_args(m, rel))  # the person's yes: a code book may be filed
                finally:
                    up.refresh(m)          # the banner and the Updates page say what is true now
            if a.apply:
                res = {**res, "kept_programs": plan.kept()}
            done = "upgraded" + (f"; {up.kept_words(plan.kept())}" if plan.kept() else "")
            print(json.dumps(res) if a.json else done if not a.rollback
                  else "rolled back" + (f"; {res['warning']}" if res.get("warning") else "") if res["rolled_back"]
                  else f"nothing to go back to: {res['reason']}")
            return 0
        print(json.dumps(plan.as_json(), indent=2) if a.json else plan.render())
        return 0
    except Exception as e:  # noqa: BLE001 — UpgradeError, InstalledError, a gcloud/OS error: one line, rc 1
        print(f"upgrade: {e}", file=sys.stderr)
        return 1


def cmd_keep(a) -> int:
    """`arann keep <dep> on|off|status`: an `arann up --resident` timer (docs/chain-console-plan.md F5b)."""
    from . import keep
    m = open_manifest(a.deployment)
    k = keeper_for(m)
    try:
        if a.action == "on":
            k.on(_state(m).get("backend"))
            print(f"{m.deployment}: kept healthy — `arann up {m.deployment} --resident` runs every "
                  f"{keep.INTERVAL // 60} minutes ({k.label}).")
        elif a.action == "off":
            k.off()
            print(f"{m.deployment}: no longer kept healthy; its services keep running as they are.")
        elif a.action == "tick":
            _recover_interrupted_copy(m)              # a backup killed mid-copy must not hold it down forever
            from . import upgrade as up
            google = up.on_google(m)          # its services run on Google Cloud: there is nothing here to start
            go, why = (True, "") if google else keep.should_tick(_state(m))
            stamp = __import__("time").strftime("%Y-%m-%dT%H:%M:%S")
            if not go:
                print(f"{stamp} keep {m.deployment}: skipped — {why}")
                return 0
            from . import gcppause
            paused = gcppause.state(m.data)
            if paused:                 # no update and no start while the cloud side is paused on purpose
                print(f"{stamp} keep {m.deployment}: skipped — the cloud side is {paused['state']} "
                      f"(arann resume {m.deployment} --target gcp)")
                return 0
            try:                       # once a day: the update check (and the opt-in auto-update); never stops a tick
                line = up.daily(m)
                if line:
                    print(f"{stamp} keep {m.deployment}: {line}")
            except Exception as e:  # noqa: BLE001
                print(f"{stamp} keep {m.deployment}: update check failed ({e})")
            if google:
                return 0
            print(f"{stamp} keep {m.deployment}: start what is missing (arann up --resident, running units left alone)")
            a.session = False
            a.timeout = controller.DEFAULT_TIMEOUT
            a.leave_running = True
            from . import console as _console
            # never in the middle of a console move: it would start the units that move has just stopped, and
            # its failed health wait could stop the new ones
            with contextlib.ExitStack() as held:
                try:
                    held.enter_context(_console.console_lock(m.data))
                except _console.ConsoleError:
                    print(f"{stamp} keep {m.deployment}: skipped — a console change is running; the next tick "
                          f"looks again")
                    return 0
                return cmd_up(a)
    except keep.KeepError as e:
        print(f"keep {a.action}: {e}", file=sys.stderr)
        return 1
    on = k.is_on()
    if a.action == "on" and not on:          # read back: a timer that did not load is not "kept healthy"
        print(f"keep on: the timer {k.label} was installed but is not loaded", file=sys.stderr)
        return 1
    if a.action == "status":
        if getattr(a, "json", False):
            print(json.dumps({"deployment": m.deployment, "on": on, "interval": keep.INTERVAL, "label": k.label,
                              "log": str(k.log)}))
        else:
            print(f"{m.deployment}: keep-healthy is {'on' if on else 'off'}")
    return 0


def cmd_secrets(a) -> int:
    """`arann secrets <dep> list|set|remove`: names, places and ages; a value only ever from stdin."""
    import time as _time
    from .secretstore import FileStore, SecretError
    m = open_manifest(a.deployment)
    store = FileStore(m.data)
    try:
        if a.action == "list":
            now = _time.time()
            rows = [e.as_dict(now) for e in store.list()]
            if a.json:
                print(json.dumps({"deployment": m.deployment, "secrets": rows}))
            else:
                for r in rows:
                    age = "—" if r["age_s"] is None else f"{r['age_s'] // 86400} d"
                    print(f"  {r['name']:<24} {age:>6}  {r['place']}")
            return 0
        if not a.name:
            print(f"secrets {a.action}: name the secret", file=sys.stderr)
            return 2
        if a.action == "set":
            if sys.stdin.isatty():
                value = getpass.getpass(f"value for {a.name} (not shown): ")
            else:
                value = sys.stdin.read()
                if value.endswith("\n"):
                    value = value[:-1]          # one trailing newline is the pipe's, not the secret's
            store.put(a.name, value)
            print(f"{m.deployment}: secret {a.name} saved ({len(value)} characters; the value is not shown).")
            return 0
        if a.action == "remove":
            gone = store.remove(a.name)
            print(f"{m.deployment}: secret {a.name} {'removed' if gone else 'was not there'}.")
            return 0
    except SecretError as e:
        print(f"secrets {a.action}: {e}", file=sys.stderr)
        return 1
    return 2


def _backup_data_check(m: Manifest):
    """(ok, why) of the chain tap under backupcheck's rule, read from the live chain (or why it cannot be)."""
    from . import backupcheck
    url = chain_rpc(m)
    try:
        fin = chain.info(url).finalized
    except Exception:  # noqa: BLE001 — a chain that does not answer is reported, not fatal
        fin = None
    return backupcheck.verified(genesis=chain.recorded_genesis(chain.Paths(m.data / "chain")), finalized=fin,
                                hash_at=lambda h: chain.rpc(url, "chain_getBlockHash", [h]),
                                shelf=backupcheck.shelf_dir())


def _finalized_or_none(m: Manifest):
    try:
        return chain.info(chain_rpc(m)).finalized
    except Exception:  # noqa: BLE001 — not recorded when the chain does not answer
        return None


def _restore_state(m: Manifest, state: dict) -> None:
    """Put the deployment's state file back exactly as it was (none, if there was none)."""
    if state:
        _write_state(m, state)
    else:
        (m.data / STATE).unlink(missing_ok=True)


def _recover_interrupted_copy(m: Manifest) -> None:
    """A backup killed mid-copy (SIGKILL, a crash, a reboot) left its lock file unheld, the deployment marked
    up:false and maybe its pauses: put the state back as it was before that backup, and lift only the pauses
    it made (a person's own pause stays). Run by `up`, keep-healthy's tick and `backup now`."""
    from . import backup as bk

    def restore(rec: dict) -> None:
        # only over the backup's own up:false: a state someone set since (an `up`) is theirs and stays
        if "state_before" in rec and not _state(m).get("up"):
            _restore_state(m, rec.get("state_before") or {})
        _lift_backup_holds(m.data, bk.HELD_WHY)
        print(f"{m.deployment}: a backup (pid {rec.get('pid', '?')}) was interrupted while it copied the data "
              f"part; its state from before is put back", file=sys.stderr)
    try:
        bk.recover_interrupted(m.data, restore)
    except Exception as e:  # noqa: BLE001 — never let a failed recovery stop every `up` and tick
        print(f"{m.deployment}: an interrupted backup's state could not be put back ({type(e).__name__}: {e}); "
              f"check {bk.copy_lock(m.data)} and {m.data / STATE}", file=sys.stderr)


def _lift_backup_holds(data: Path, why: str) -> list[str]:
    from . import switchover as so
    from .launch import PAUSED
    lifted = []
    folder = data / PAUSED
    if not folder.is_dir():
        return lifted
    for marker in sorted(folder.iterdir()):
        try:
            if marker.is_file() and marker.read_text().startswith(why):
                so.resume(data, marker.name)
                lifted.append(marker.name)
        except OSError:
            continue
    return lifted


#: the copy lock this process holds while it starts the deployment again (its own `up` is not refused)
_OWN_COPY_LOCK = None


def _start_again(m: Manifest, before: dict, *, only: list, lock, quiet: bool) -> Optional[str]:
    """`arann up <dep>` in the mode it ran, starting again ONLY the services in `only` (those that ran before
    the backup stopped them): the others are held by a pause marker for the up, and the hold is lifted after.
    Run while the copy lock and the gate are still held.

    Judged by what runs afterwards, not by up's exit code: with the chain held (it was not running before), up
    says "the chain is not reachable yet" and exits 1, and that is not a failed restart. A restart that raises,
    or leaves one of `only` not running, is one: the person is told. Either way the state from before the
    backup is written back exactly, so keep-healthy does afterwards what it did before (never more because
    of the backup). With --json, up's lines go to stderr. None when it started again, else why not."""
    import contextlib
    from . import backup as bk
    from . import switchover as so
    global _OWN_COPY_LOCK
    held = [sv.name for sv in m.local_services()
            if sv.name not in only and not so.is_paused(m.data, sv.name)]
    why = None
    rc = None
    interrupted: Optional[BaseException] = None
    try:
        lock.update(held=held)                     # recorded before the markers, for a backup killed here
        for name in held:
            so.pause(m.data, name, why=f"{bk.HELD_WHY} (pid {os.getpid()})")
        _OWN_COPY_LOCK = lock
        with contextlib.redirect_stdout(sys.stderr) if quiet else contextlib.nullcontext():
            rc = main(["up", m.deployment])
    except BaseException as e:  # noqa: BLE001 — whatever up raised (^C too), the state is put back
        why = f"arann up failed ({type(e).__name__}: {e})"
        if not isinstance(e, (Exception, SystemExit)):
            interrupted = e                        # raised again once the state is back
    finally:
        _OWN_COPY_LOCK = None
        for name in held:
            so.resume(m.data, name)
    if interrupted is not None:
        _restore_state(m, before)
        _say_err(f"backup now: interrupted while {m.deployment} started again; run: arann up {m.deployment}")
        raise interrupted
    if why is None:
        try:
            b = backend_for(m)
            down = [r.name for r in controller.status(m, b) if r.name in only and not r.running]
        except Exception as e:  # noqa: BLE001
            down, why = [], f"its services could not be checked ({type(e).__name__}: {e})"
        if down:
            why = (f"arann up exited {rc}; " if rc else "") + f"{', '.join(down)} not running after it"
    _restore_state(m, before)
    if why is not None:
        _say_err(f"backup now: {m.deployment} did not start again ({why}); run: arann up {m.deployment}")
    return why


def _say_err(text: str) -> None:
    """A line on stderr that never raises: after a hangup the terminal is gone (EIO), and what follows (the
    state put back, the locks let go) must still run."""
    try:
        print(text, file=sys.stderr)
    except OSError:
        pass


def _off_the_terminal(m: Manifest) -> None:
    """After SIGHUP (the terminal closed) every write to it fails: fds 1 and 2 (this process's, and those
    of what `up` starts from here on) go to <data>/backup/after-hangup.log instead, or /dev/null."""
    from . import backup as bk
    try:
        fd = os.open(bk.backup_dir(m.data) / "after-hangup.log",
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_CLOEXEC", 0), 0o600)
    except OSError:
        fd = os.open(os.devnull, os.O_WRONLY)
    try:
        for f in (sys.stdout, sys.stderr):
            try:
                f.flush()                          # what is buffered for the dead terminal goes now, or never
            except Exception:  # noqa: BLE001 — EIO, a closed file, or a flush this signal interrupted
                pass
        os.dup2(fd, 1)                             # (dup2 clears close-on-exec on 1 and 2)
        os.dup2(fd, 2)
    finally:
        os.close(fd)


class _HangupSafe:
    """sys.stdout / sys.stderr during `backup now`: the first write the dead terminal refuses (EIO, with or
    without a SIGHUP: a disowned job never gets one, and a foreground job gets it a moment late) moves fds 1 and
    2 off the terminal and writes again there; one that still fails is dropped. So a stop and a restart never
    end on a print."""

    def __init__(self, f, m: Manifest, moved: dict):
        self._f, self._m, self._moved = f, m, moved

    def _again(self, do):
        try:
            return do()
        except OSError:
            if not self._moved["done"]:
                self._moved["done"] = True
                try:
                    _off_the_terminal(self._m)
                except Exception:  # noqa: BLE001
                    pass
            try:
                return do()
            except (OSError, ValueError):
                return None

    def write(self, text):
        n = self._again(lambda: self._f.write(text))
        return len(text) if n is None else n

    def flush(self):
        self._again(self._f.flush)

    def __getattr__(self, name):
        return getattr(self._f, name)


@contextlib.contextmanager
def _hangup_safe(m: Manifest):
    """sys.stdout and sys.stderr as _HangupSafe for the whole of `backup now`, its error handlers included (an
    error printed after the restart must not end on EIO). Any refused write (EIO; also EPIPE or ENOSPC on a
    redirect) moves BOTH streams to the log; a line whose flush failed may appear twice there."""
    moved = {"done": False}
    out, err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = _HangupSafe(out, m, moved), _HangupSafe(err, m, moved)
    try:
        yield
    finally:
        if sys.stdout.__class__ is _HangupSafe:
            sys.stdout = out
        if sys.stderr.__class__ is _HangupSafe:
            sys.stderr = err


def _backup_now(m: Manifest, a, bk) -> int:
    """The custody part always; the data part with --data (or --stop), at rest only. Order: check the target
    (before anything stops); put back a copy that was interrupted; close the gate (refused while an `arann up`
    or a move's start runs; `up` is refused while it is closed); take the copy lock and mark the deployment
    `up: false` (keep-healthy leaves it); only THEN read what is live, counting a unit loaded but not running
    (a crash loop, a restart throttle); with --stop, stop it; copy (custody first); read what is live AGAIN and
    drop the data part if anything is; then always start again what was stopped (still under the gate), or put
    the state back as it was, and release the lock and the gate.
    Exit 1 when the data part was asked for and not copied, or the deployment did not start again."""
    local = [sv.name for sv in m.local_services()]
    bk.preflight(data=m.data, deployment=m.deployment)          # (an unencrypted target stops nothing)
    _recover_interrupted_copy(m)
    has_data = bool(bk.data_parts(m.data, local))
    want_data = bool(getattr(a, "data", False) or a.stop)
    out = sys.stderr if a.json else sys.stdout
    gate = lock = b = None
    before: dict = {}
    fin = None
    stopped: list = []
    running: list = []
    data_reason = None
    restart_error = None
    r = None
    # what the console reads back under --json even when an error follows the stop (cmd_backup prints it)
    a.outcome = {"stopped": stopped, "started_again": None, "restart_error": None}

    def at_rest():
        live = controller.loaded(m, b)
        return (f"{', '.join(live)} came up during the copy, so the copy may be torn; it was dropped"
                if live else None)

    # SIGTERM (a `kill`, launchd) or SIGHUP (a terminal closed, a logout) while the gate is closed ends the run
    # THROUGH `finally`, so what was stopped starts again and the state goes back; one arriving during that
    # restart waits for its end
    import signal
    term = {"on": False, "old": {}, "late": None, "during": None, "copying": False}
    caught = (signal.SIGTERM, signal.SIGHUP)

    def set_term(handler) -> bool:
        try:
            olds = {s: signal.signal(s, handler) for s in caught}
        except ValueError:                       # not the main thread: nothing to install
            return False
        term["on"] = True
        term["old"] = {s: (h if h is not None else signal.SIG_DFL) for s, h in olds.items()}
        return True

    def put_back_handlers() -> None:
        for s, h in term["old"].items():
            signal.signal(s, h)

    def on_term(signum, frame):
        # one handler, a flag flipped as the copy ends (no swap there, so no window where a SIGTERM could cut
        # `finally` short): during the copy it ends the run, after it the run ends once the restart is done
        if signum == signal.SIGHUP:
            try:
                _off_the_terminal(m)               # the terminal is gone: the restart must not write to it
            except Exception:  # noqa: BLE001 — a handler must not raise into the code it interrupted
                pass
        if term["copying"]:
            term["during"] = signum
            raise SystemExit(128 + signum)
        term["late"] = signum
    run = None
    try:
        # now.lock FIRST: with another `backup now` running, nothing is stopped (S2)
        run = bk.hold_run_lock(m.data, m.deployment)
        if want_data and has_data:
            b = backend_for(m)
            try:
                gate = bk.close_gate(m.data)
            except bk.BackupError as e:
                data_reason = str(e)
        if gate is not None:
            term["copying"] = True
            set_term(on_term)
            before = _state(m)                                 # read under the gate: nothing changes it now
            lock = bk.hold_copy_lock(m.data, state_before=before)
            if lock.inherited:
                # a dead copy the recovery did not see (it died just now): its state from before is the one to
                # write back, and its holds go
                before = lock.record.get("state_before") or {}
                _lift_backup_holds(m.data, bk.HELD_WHY)
                print(f"{m.deployment}: a backup (pid {lock.inherited.get('pid', '?')}) was interrupted while it "
                      f"copied the data part; its state from before is put back at the end", file=sys.stderr)
            _save_state(m, b.name, up=False)
            fin = _finalized_or_none(m)                          # read BEFORE the chain stops
            running = controller.loaded(m, b)                   # read under the gate and the lock
            if running and a.stop:
                print(f"{m.deployment}: stopping {', '.join(running)} for the data copy (it starts again after)",
                      file=out)
                stopped[:] = running
                # with --json, stdout carries the JSON alone: what down says goes to stderr
                failed = getattr(controller.down(m, b, say=lambda s: print(s, file=out)), "failed", [])
                still = controller.loaded(m, b)
                if failed or still:
                    data_reason = f"could not stop {', '.join(failed or still)}"
            elif running:
                data_reason = (f"{', '.join(running)} running (a unit loaded but restarting counts). The chain's "
                               f"database is copied only at rest: arann backup {m.deployment} now --stop (stops "
                               f"it, copies, starts it again)")
        else:
            fin = _finalized_or_none(m)
        with_data = want_data and has_data and gate is not None and data_reason is None
        r = bk.now(data=m.data, deployment=m.deployment, keep=a.keep, keep_data=a.keep_data,
                   finalized=lambda: fin, allow_missing=a.allow_missing,
                   allow_older_chain=getattr(a, "allow_older_chain", False), with_data=with_data,
                   local_services=local, at_rest=at_rest if with_data else None, run_lock_held=True)
        term["copying"] = False
    finally:
        term["copying"] = False
        try:
            if stopped:
                restart_error = _start_again(m, before, only=stopped, lock=lock, quiet=a.json)
                a.outcome.update(started_again=restart_error is None, restart_error=restart_error)
            elif lock is not None:
                _restore_state(m, before)
            if term["during"] is not None:
                # ended by a signal during the copy: one line with the outcome (after a hangup it goes to the log)
                _say_err(f"backup now: ended by signal {term['during']} during the copy, so no new backup; "
                         + ("nothing was stopped" if not stopped else "started again" if restart_error is None
                            else f"NOT started again ({restart_error})"))
        finally:
            if lock is not None:
                lock.release()
            if gate is not None:
                gate.release()
            if run is not None:
                run.release()
            if term["on"]:
                put_back_handlers()
    restarted = restart_error is None
    if r.get("data_error"):
        data_reason = r["data_error"]
    if term["late"] is not None:
        # ended by a signal after the copy: one line with the outcome (after a hangup it goes to the log)
        copied = "copied" if not (want_data and has_data and data_reason is not None) else \
            f"NOT copied ({data_reason})"
        _say_err(f"backup now: ended by signal {term['late']} after the copy: {r['snapshot']}; data part "
                 f"{copied if want_data and has_data else 'not asked for'}; "
                 + ("started again" if restarted else f"NOT started again ({restart_error})"))
        raise SystemExit(128 + term["late"])
    data_failed = want_data and has_data and data_reason is not None
    if data_failed:
        print(f"backup now: the data part was NOT copied: {data_reason}. The custody part was copied.",
              file=sys.stderr)
    ok = restarted and not data_failed
    if a.json:
        print(json.dumps({**r, "ok": ok, "data_skipped_running": running if data_failed and not stopped else [],
                          "data_not_copied": data_reason if data_failed else None,
                          "stopped": stopped, "started_again": restarted, "restart_error": restart_error}))
        return 0 if ok else 1
    parts = ", ".join(f"{k} {v}" for k, v in r["parts"].items())
    print(f"{m.deployment}: backed up {r['files']} file(s), {r['bytes']:,} bytes, to {r['snapshot']} "
          f"({parts}); {r['kept']} kept" + (f", {len(r['removed'])} old removed" if r["removed"] else "") + ".")
    if r.get("not_removed"):
        print(f"  could not remove old backup(s) {', '.join(r['not_removed'])}: check the target disk")
    if r["missing"]:
        print(f"  not there yet (nothing to copy): {', '.join(r['missing'])}")
    if r["allowed_missing"]:
        print(f"  gone on purpose (--allow-missing): {', '.join(r['allowed_missing'])}; the last backup "
              f"holding each is kept")
    if has_data and not want_data:
        print(f"  the data part (chain, object store, datastore) was not copied; copy it with: "
              f"arann backup {m.deployment} now --data (add --stop if it runs)")
    return 0 if ok else 1


def _backup_drill(m: Manifest, a, bk) -> int:
    """`arann backup <dep> drill`: restore the backup into a temporary folder and check it opens (backupdrill.py).
    Read-only against the live deployment: no service is started, nothing is written to the chain."""
    from . import backupdrill as dr
    r = dr.drill(data=m.data, deployment=m.deployment, snapshot=a.snapshot or None,
                 scratch=Path(a.scratch) if a.scratch else None, keep_temp=a.keep_temp)
    if a.json:
        print(json.dumps(r))
        return 0 if r["ok"] else 1
    mark = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
    print(f"{m.deployment}: restore drill of {r['snapshot']} ({r['picked']}; {r['scope']}): "
          + ("PASSED" if r["ok"] else f"FAILED ({', '.join(r['failed'])})"))
    for c in r["checks"]:
        print(f"  [{mark[c['status']]}] {c['name']}: {c['detail']}")
    if r.get("cleaned"):
        print("  the temporary folder (it held copies of the keys) was removed")
    for line in r["not_done"]:
        print(f"  not done: {line}")
    if r.get("record_error"):
        print(f"  {r['record_error']}", file=sys.stderr)
    return 0 if r["ok"] else 1


@contextlib.contextmanager
def _temp_env(add: dict):
    """os.environ with `add` for the block, as it was after."""
    old = {k: os.environ.get(k) for k in add}
    os.environ.update(add)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _marker_is_backups(p: Path, bk) -> bool:
    try:
        return p.read_text().startswith(bk.HELD_WHY)
    except (OSError, ValueError):
        return False                   # unreadable: not ours, so it counts as a person's pause


def _no_backup_running(m: Manifest, bk, what: str):
    """now.lock held (released by the caller), after checking no data copy is in progress: `launchctl bootout`
    (what `schedule on|off` does) kills a running scheduled backup, and a `--stop` one could leave the
    deployment stopped. BackupError when one runs."""
    pid = bk.copy_in_progress(m.data)
    if pid:
        raise bk.BackupError(f"a backup (pid {pid}) is copying the data part now; {what} when it is done")
    return bk.hold_run_lock(m.data, m.deployment)


def _backup_schedule(m: Manifest, a, bk) -> int:
    """`arann backup <dep> schedule on|off|status|tick`: the data backup on a timer (backupsched.py)."""
    from . import backupsched as sched
    from . import keep
    sub = a.path or "status"
    if sub not in ("on", "off", "status", "tick"):
        print(f"backup schedule: {sub!r} is not on, off, status or tick", file=sys.stderr)
        return 2
    sk = sched.Scheduler(m.deployment, home=home(), log=m.logs / "backup-schedule.log", env=controller.unit_env())
    stamp = __import__("time").strftime("%Y-%m-%dT%H:%M:%S")
    try:
        if sub == "on":
            if a.stop:
                ok, why = sched.resident_ok(_state(m))
                if not ok:
                    raise bk.BackupError(f"--stop: {why}")
            bk.preflight(data=m.data, deployment=m.deployment)      # a target that cannot be used is said now
            every = a.every if a.every is not None else sched.DEFAULT_EVERY_H
            # the timer runs under `env -i`: the vaults this shell resolves are recorded, and a tick uses them
            vaults = sched.vault_paths(m.data, os.environ)
            held = _no_backup_running(m, bk, "changing the schedule")      # a bootout would kill a running tick
            try:
                cfg = sched.write_config(m.data, every_h=every, stop=a.stop, keep_n=a.keep, keep_data=a.keep_data,
                                         now_iso=bk._iso(__import__("time").time()), vaults=vaults)
                sk.on(_state(m).get("backend"))
                if not sk.is_on():
                    raise keep.KeepError(f"the timer {sk.label} was installed but is not loaded")
            except Exception as e:  # noqa: BLE001 — no settings without a timer, whatever went wrong
                sched.remove_config(m.data)
                if isinstance(e, keep.KeepError):
                    raise
                raise bk.BackupError(f"the timer could not be installed ({type(e).__name__}: {e})") from None
            finally:
                held.release()
            print(f"{m.deployment}: the data backup runs every {every:g} h ({sk.label})"
                  + (", stopping the deployment for the copy and starting it again." if a.stop else ".")
                  + " The timer looks hourly: a backup is made at the first look after 90% of the interval.")
            if not a.stop:
                print("  without --stop, a deployment that is running at the time gets the custody part only (the "
                      "chain's database is copied at rest); add --stop to schedule it with the stop")
            return 0
        if sub == "off":
            held = _no_backup_running(m, bk, "turning the schedule off")
            try:
                sk.off()
                sched.remove_config(m.data)
            finally:
                held.release()
            print(f"{m.deployment}: no scheduled backup any more; the backups already made stay.")
            return 0
        cfg = sched.read_config(m.data)
        if sub == "status":
            on = sk.is_on()
            last = bk._read_json(bk.backup_dir(m.data) / "last.json")
            info = {"deployment": m.deployment, "on": on, "label": sk.label, "settings": cfg,
                    "next_due": sched.next_due(cfg, last) if cfg else None}
            if a.json:
                print(json.dumps(info))
            else:
                print(f"{m.deployment}: scheduled backup is {'on' if on else 'off'}"
                      + (f", every {cfg['every_s'] / 3600:g} h" + (", with --stop" if cfg["stop"] else "")
                         if cfg else "") + (f"; next due about {info['next_due']}" if info["next_due"] else ""))
                if on and not cfg:
                    print(f"  the timer is loaded but its settings are gone: arann backup {m.deployment} "
                          f"schedule on")
            return 0
        # tick
        if cfg is None:
            if sched.config_path(m.data).exists():       # the timer fired on settings that cannot be read
                print(f"{stamp} backup {m.deployment}: NOT run — {sched.config_path(m.data)} is unreadable or has "
                      f"an interval under 1 h; set it again: arann backup {m.deployment} schedule on",
                      file=sys.stderr)
                return 1
            print(f"{stamp} backup {m.deployment}: skipped — no schedule is set")
            return 0
        from . import gcppause
        paused = gcppause.state(m.data)
        if paused:
            print(f"{stamp} backup {m.deployment}: skipped — the cloud side is {paused['state']} "
                  f"(arann resume {m.deployment} --target gcp)")
            return 0
        go, why = sched.due(cfg, bk._read_json(bk.backup_dir(m.data) / "last.json"), sched.now_t())
        if not go:
            print(f"{stamp} backup {m.deployment}: skipped — {why}")
            return 0
        if cfg["stop"]:
            from .launch import PAUSED
            folder = m.data / PAUSED
            held_by_others = [] if not folder.is_dir() else [
                p.name for p in sorted(folder.iterdir()) if p.is_file() and not _marker_is_backups(p, bk)]
            if held_by_others:       # a person's pause (a move's switch-over): the restart would not be the same
                print(f"{stamp} backup {m.deployment}: skipped — {', '.join(held_by_others)} paused on purpose "
                      f"(arann resume {m.deployment} <service>); a stopping backup waits for it")
                return 0
        if cfg["stop"] and not sched.resident_ok(_state(m))[0]:
            print(f"{stamp} backup {m.deployment}: skipped — {sched.resident_ok(_state(m))[1]}", file=sys.stderr)
            return 1
        from . import console as _console
        from . import upgrade as _up
        with contextlib.ExitStack() as held:
            try:
                held.enter_context(_console.console_lock(m.data))
            except _console.ConsoleError:
                print(f"{stamp} backup {m.deployment}: skipped — a console change is running; the next tick looks "
                      f"again")
                return 0
            try:                       # an upgrade moves the services: never stop them under it
                held.enter_context(_up.upgrade_lock(m.data))
            except _up.Locked:
                print(f"{stamp} backup {m.deployment}: skipped — an upgrade is running; the next tick looks again")
                return 0
            print(f"{stamp} backup {m.deployment}: {why}; backing up the data part"
                  + (" (stopping the deployment for it)" if cfg["stop"] else ""))
            # the timer's clean environment lacks the vault variables: the vaults recorded by `schedule on` are
            # used, and a tick that would back up another vault than the one the person set refuses
            recorded = cfg.get("vaults")
            moved = sched.founding_moved(m.data, cfg)
            if moved:                  # injecting the recorded vaults would hide it: the tick refuses instead
                print(f"{stamp} backup {m.deployment}: NOT run — {moved} since `schedule on`; check the vaults, "
                      f"then run arann backup {m.deployment} schedule on again", file=sys.stderr)
                return 1
            with _temp_env(sched.vault_env(cfg, os.environ)):
                if recorded and (str(bk.key_vault_root(m.data)) != recorded.get("key")
                                 or str(bk.operator_vault_root(m.data)) != recorded.get("operator")):
                    print(f"{stamp} backup {m.deployment}: NOT run — the key or operator vault this tick sees is "
                          f"not the one `schedule on` recorded (a variable changed); run arann backup "
                          f"{m.deployment} schedule on again from the shell that has them", file=sys.stderr)
                    return 1
                args = argparse.Namespace(deployment=m.deployment, action="now", path="", keep=cfg["keep"],
                                          keep_data=cfg["keep_data"], allow_missing=False,
                                          allow_older_chain=False, data=True, stop=cfg["stop"], json=False)
                try:
                    rc = _backup_now(m, args, bk)
                except bk.BackupError as e:
                    if "is running now" in str(e):          # a drill or another backup holds now.lock
                        print(f"{stamp} backup {m.deployment}: skipped — {e}; the next tick looks again")
                        return 0
                    print(f"{stamp} backup {m.deployment}: {e}", file=sys.stderr)
                    return 1
            print(f"{stamp} backup {m.deployment}: " + ("done" if rc == 0 else f"finished with exit {rc}; see above"))
            return rc
    except keep.KeepError as e:
        raise bk.BackupError(str(e)) from None


def cmd_backup(a) -> int:
    """`arann backup <dep> target|now|status|verify`: the custody part to an encrypted disk (backup.py)."""
    from . import backup as bk
    m = open_manifest(a.deployment)
    tick = a.action == "schedule" and a.path == "tick"
    with _hangup_safe(m) if a.action == "now" or tick else contextlib.nullcontext():
        return _cmd_backup(a, m, bk)


def _cmd_backup(a, m: Manifest, bk) -> int:
    misplaced = [flag for flag, given, ok in (
        ("--every", a.every is not None, a.action == "schedule" and a.path == "on"),
        ("--snapshot", bool(a.snapshot), a.action == "drill"), ("--scratch", bool(a.scratch), a.action == "drill"),
        ("--keep-temp", a.keep_temp, a.action == "drill")) if given and not ok]
    if misplaced:
        print(f"backup {a.action}: {', '.join(misplaced)} does not apply here "
              f"(--every is for `schedule on`; --snapshot, --scratch, --keep-temp are for `drill`)", file=sys.stderr)
        return 2
    try:
        if a.action == "target":
            if not a.path:
                t = bk.read_target(m.data)
                print(f"{m.deployment}: backup target {t}" if t else
                      f"{m.deployment}: no backup target yet (arann backup {m.deployment} target <folder>)")
                return 0
            rec = bk.set_target(Path(a.path), data=m.data)
            print(f"{m.deployment}: backups go to {rec['path']} ({rec['why']}).")
            return 0
        if a.action == "now":
            return _backup_now(m, a, bk)
        if a.action == "drill":
            return _backup_drill(m, a, bk)
        if a.action == "schedule":
            return _backup_schedule(m, a, bk)
        if a.action == "status":
            local = [sv.name for sv in m.local_services()]
            r = bk.status(data=m.data, deployment=m.deployment, data_check=lambda: _backup_data_check(m),
                          finalized=lambda: _finalized_or_none(m), local_services=local)
            if a.json:
                print(json.dumps(r))
                return 0
            print(f"{m.deployment}: backup {r['state']}" + (f" — {'; '.join(r['reasons'])}" if r["reasons"] else ""))
            if r["last"]:
                print(f"  last: {r['last']['when']} on {r['last']['target']} ({r['last']['files']} files)")
            print(f"  target: {r['target'] or 'none'}"
                  + (" (not attached)" if r["target"] and not r["target_present"] else ""))
            d = r["data"]
            if d["state"] == "none":
                print("  data part: nothing here to copy (no local chain, object store or datastore)")
            else:
                print(f"  data part: {d['state']}" + (f", from {d['when']}" if d.get("when") else "")
                      + (f" (chain finalized {d['finalized']:,} then)" if isinstance(d.get("finalized"), int) else ""))
            if "chain_tap" in r:
                print(f"  chain tap on the shelf: {'yes' if r['chain_tap']['ok'] else 'no'} — {r['chain_tap']['why']}")
            return 0
        if a.action == "verify":
            r = bk.verify(data=m.data, deployment=m.deployment)
            if a.json:
                print(json.dumps(r))
            else:
                for which in ([r] + ([r["data_snapshot"]] if r.get("data_snapshot")
                                     and r["data_snapshot"]["snapshot"] != r["snapshot"] else [])):
                    label = "" if which is r else "the data backup "
                    print(f"{m.deployment}: {label}{which['snapshot']}: {which['files']} file(s) "
                          + ("all match the manifest." if not which["problems"]
                             else f"— {len(which['problems'])} problem(s):"))
                    for p in which["problems"]:
                        print(f"  {p}")
                if r.get("note"):
                    print(f"  note: {r['note']}")
            return 0 if r["ok"] else 1
    except bk.BackupError as e:
        if getattr(a, "json", False):
            print(json.dumps({"ok": False, "action": a.action, "error": str(e), **getattr(a, "outcome", {})}))
        else:
            print(f"backup {a.action}: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 — under --json the caller (the console) always gets one JSON object
        if not getattr(a, "json", False):
            raise
        print(json.dumps({"ok": False, "action": a.action, "error": f"{type(e).__name__}: {e}",
                          **getattr(a, "outcome", {})}))
        return 1
    return 2


def cmd_logs(a) -> int:
    m = open_manifest(a.deployment)
    try:
        svc = m.service(a.service)
    except KeyError:
        print(f"no service {a.service!r}; have: {', '.join(s.name for s in m.services)}", file=sys.stderr)
        return 1
    print(controller.tail(controller.log_path(m, svc), a.lines))
    return 0


def _deployment(name: str) -> str:
    """Checked BEFORE any path is built from it: lower-case letters, digits and '-', starting with a letter."""
    if not valid_deployment(name):
        raise argparse.ArgumentTypeError(f"{name!r}: a deployment name is lower-case letters, digits and '-', "
                                         f"starting with a letter")
    return name


def cmd_cloud_console(a) -> int:
    """`arann cloud-console create-owner|reset-password|reset-2fa|show <dep> --email E`: the logins of a self-host
    console deployed to the person's own Google Cloud project (docs/cloud-console-owner-design.md)."""
    from . import cloudowner as co
    try:
        t = co.target_from(data_dir(a.deployment), a.deployment, project=a.project, source=a.source)
        if a.commit:
            t.commit = a.commit
        return co.execute(t, a.action, a.email, fx=co.Effects(), name=a.name, to_clipboard=a.to_clipboard, yes=a.yes,
                          revoke=True if a.revoke else (False if a.keep_login else None))
    except co.OwnerError as e:
        print(f"cloud-console: {e}", file=sys.stderr)
        return 1


def cmd_config(a) -> int:
    """`arann config show | plan` (arann/archconfig.py, plan §6A): reads, validates, prints. Writes nothing."""
    from . import archconfig as ac
    from . import configrun as cr
    from . import journal as jn
    if a.config_cmd == "tenant":                      # Q22: a hosted tenant as it is, read-only; writes nothing
        from . import tenant as t
        try:
            body = t.check(a.project, region=a.region)
        except t.TenantError as e:
            print(f"config: {e}", file=sys.stderr)
            return 1
        rec = cr.tenant_record(body, a.name or a.project)
        print(json.dumps(rec, indent=2) if a.json else cr.render_tenant(rec))
        return 0
    if a.config_cmd == "offer":                       # P6b: the setup's choice; reads nothing of any archive
        print(json.dumps(ac.setup_card(a.deployment or "<archive>"), indent=2) if a.json else ac.render_offer(a.deployment or "<archive>"))
        return 0
    m = open_manifest(a.deployment)
    try:
        cur = ac.read(m.data)
        if a.config_cmd == "show":
            if a.json:
                print(json.dumps({"config": cur, "validator": ac.validate(cur) if cur else None,
                                  "summary": ac.summary(cur) if cur else None}, indent=2))
            else:
                print(ac.render_show(cur, a.deployment))
            return 1 if cur and ac.validate(cur)["refusals"] else 0
        sets = ac.parse_sets(a.set)
        declared = {"secure_channel": True if a.secure_channel else None, "authenticator": True if a.authenticator else None,
                    "key_backup": True if a.key_backup else None, "console_exposure": a.console_exposure}
        req = ac.apply_request(cur, preset=a.preset or "", sets=sets, declared=declared, deployment=a.deployment)
        pl = ac.plan(cur, req)
        if a.config_cmd == "run" and a.abandon:
            res = cr.abandon(m.data, a.deployment, confirm=a.confirm, env=_config_env(m))
            print(f"config: {res['status']} {res['run']}; undone: {', '.join(res['undone']) or 'nothing'}")
            return 0
        if a.config_cmd == "run":                     # P6c: journaled, resumable, only on the yes bound to the plan
            res = cr.run(m.data, a.deployment, req, digest=a.digest, card=a.expect, yes=bool(a.yes), confirm=a.confirm,
                         env=_config_env(m))
            if res["status"] == "stopped":
                print(f"config: stopped at {res['at']}: {res['why']}\nTo continue, run the same command again; to undo, add "
                      f"--abandon.", file=sys.stderr)
                return 1
            print(f"config: done ({res['run']}): {', '.join(res['steps'])}")
            return 0
        if a.config_cmd == "apply":                   # P6b: the ONE door that writes the record
            res = ac.apply_setup(m.data, req, yes=bool(a.yes), expect=a.expect)
            print(f"config: {res['status']} ({res['path']}); nothing was started, stopped or moved")
            for line in ac.planned_cloud_steps(req, a.deployment):
                print(f"  {line}")
            return 0
        moves = cur is not None and bool(pl["changes"])              # P6c: a change of where services run is planned as a sheet
        sh = cr.build_sheet(a.deployment, cur, req, _config_env(m)) if moves else None
        if a.json:
            print(json.dumps({**pl, "sheet": sh} if sh else pl, indent=2))
        else:
            print(ac.render_plan(pl, a.deployment))
            if sh:
                print(cr.render_sheet(sh))
                if not sh["blockers"] and not sh["unrunnable"]:
                    print("On your yes: " + cr.run_command(a.deployment, _config_flags(a), sh))
            elif not pl["validator"]["refusals"]:
                print(f"digest: {pl['digest']}\nOn your yes: arann config apply {a.deployment} " + _config_flags(a)
                      + f" --yes --expect {pl['digest']}")
        return 1 if pl["validator"]["refusals"] else 0
    except (ac.ConfigError, cr.RunRefused) as e:
        print(f"config: {e}", file=sys.stderr)
        return 1
    except jn.JournalError as e:
        print(f"config: {e}", file=sys.stderr)
        return 1


def _config_env(m):
    """The live readers a change is planned and run against (arann/configrun.py). Each answers None for "could not read"."""
    from . import configrun as cr
    from . import gcpplace

    def invites():
        """The OPEN invites, read from this archive's own toolbox on 127.0.0.1, or None when they cannot be read. It never
        makes the toolbox's token (`launch.toolbox_token` would): with no token file or no toolbox port nothing is called."""
        try:
            if not (m.data / "secrets" / "toolbox-token.key").is_file() or not m.service("toolbox").ports:
                return None
            out = _org_call(m, timeout=15.0)("list_invites", {})
        except (Exception, SystemExit):  # noqa: BLE001 — the toolbox is not up (ToolboxUnreachable is a SystemExit), or answered badly: unreadable, never "none"
            return None
        return out.get("invites") if isinstance(out.get("invites"), list) else None

    def last_seen():                                  # Q20: when the watcher's state last changed (it records where it got to)
        import datetime
        newest = 0.0
        for p in (m.data / "watcher").rglob("*") if (m.data / "watcher").is_dir() else ():
            with contextlib.suppress(OSError):
                newest = max(newest, p.stat().st_mtime)
        return (datetime.datetime.fromtimestamp(newest, datetime.timezone.utc).isoformat(timespec="seconds")
                if newest else None)

    def live():
        with contextlib.suppress(gcpplace.PlacementError):
            return {"placement": gcpplace.read(m.data)}
        return {"placement": "unreadable"}
    return cr.Env(invites=invites, last_seen=last_seen, live=live)


def _config_flags(a) -> str:
    """The request flags of a `config plan`, as they must be typed again on the yes (shell-quoted)."""
    out = []
    if a.preset:
        out.append(f"--preset {a.preset}")
    out += [f"--set {shlex.quote(x)}" for x in (a.set or [])]
    for flag in ("secure_channel", "authenticator", "key_backup"):
        if getattr(a, flag):
            out.append("--" + flag.replace("_", "-"))
    if a.console_exposure:
        out.append(f"--console-exposure {a.console_exposure}")
    return " ".join(out)


def _quiet_tenant_env_error(message: str):
    """argparse echoes values in its errors ("ignored explicit argument ...", "unrecognized arguments: ..."); for `tenant-env`
    that could print a key someone typed by mistake, so its errors say only that the arguments were wrong."""
    print("tenant-env: the arguments were not understood (values are not shown); see `arann tenant-env --help`", file=sys.stderr)
    raise SystemExit(2)


def cmd_tenant_env(a) -> int:
    """`arann tenant-env add | credential`: a tenant archive's environment folder on this machine (arann/tenantadd.py).
    A separate command so `arann env <deployment>` keeps its grammar. The credential is only ever typed at a hidden prompt."""
    from . import tenantadd as ta
    from datetime import datetime, timezone
    try:
        if a.tenant_env_cmd == "add":
            rec = ta.add(a.root, a.name, tenant_url=a.tenant_url, address=a.address, home=home(),
                         now=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            print(f"tenant-env: made {rec['folder']} (port {rec['port']}); next: arann tenant-env credential {rec['folder']}")
            return 0
        if a.refused_value is not None or a.extra:
            print("tenant-env: the key is typed at the hidden prompt only, never given as an argument (nothing was read)",
                  file=sys.stderr)
            return 1
        ta.enter_credential(a.folder, replace=a.replace)
        return 0
    except ta.AddError as e:
        print(f"tenant-env: {e}", file=sys.stderr)
        return 1


def cmd_tenant(a) -> int:
    """`arann tenant check | plan-upgrade | upgrade` on a HOSTED tenant's GCP project (arann/tenant.py, docs/tenant-management.md)."""
    from . import tenant as t
    from . import tenant_install as ti
    kw = {"region": a.region}
    try:
        if a.tenant_cmd == "check":
            body = t.check(a.project, to=a.to, cloud_repo=Path(a.cloud_checkout) if a.cloud_checkout else None,
                           installs=ti.read(home(), a.project), **kw)
            print(json.dumps(body, indent=2) if a.json else t.render_check(body))
            return 0
        opts = dict(archivist_commit=a.archivist_commit, cloud_commit=a.cloud_commit,
                    context=Path(a.context) if a.context else None, image=a.image, health_route=a.health_route, **kw)
        if a.tenant_cmd == "plan-upgrade":
            plan = t.plan_upgrade(a.project, a.service, **opts)
            print(json.dumps(plan.as_dict(), indent=2) if a.json else plan.text())
            return 0
        res = t.upgrade(a.project, a.service, yes=a.yes, hand_unverified_yes=a.hand_unverified_yes,
                        journal=Path(a.journal) if a.journal else None, keep_hold=a.keep_hold, **opts)
        if not res.get("noop"):                       # the install record (UP9): what this upgrade left running
            tag = t.parse_tag(t.split_image(res["image"])["tag"])
            try:
                ti.record(home(), a.project, a.service, revision=res["new"], previous_revision=res["previous"],
                          image=res["image"], archivist_commit=tag["archivist"], cloud_commit=tag["cloud"],
                          deploy="arann tenant upgrade")
            except (OSError, ValueError) as e:
                print(f"tenant: upgraded, but the install record was not written ({type(e).__name__})", file=sys.stderr)
        print(json.dumps(res) if a.json else f"upgraded {a.service}: {res['previous']} -> {res['new']}; undo: {' '.join(res['rollback'])}"
              + (f"; journal: {res['journal']}" if res.get("journal") else ""))
        return 0
    except t.TenantError as e:
        print(f"tenant: {e}", file=sys.stderr)
        return 1


def cmd_ui(a) -> int:
    """The Archivist page (`ops/console.py open`), started if it is not running and opened with a one-time link."""
    script = Path(__file__).resolve().parents[3] / "ops" / "console.py"
    if not script.is_file():
        print(f"ui: the Archivist page is not beside this arann ({script})", file=sys.stderr)
        return 1
    return subprocess.run([sys.executable, str(script), "open", "--port", str(a.port),
                           *(["--print-link"] if a.print_link else [])]).returncode


def _console_flags(sp) -> None:
    """For the commands that may make a temporary build VM."""
    sp.add_argument("--console", action="store_true", help="self-host: the console half shares this project (as apply's)")
    sp.add_argument("--session-name", help="--console: as apply's")
    sp.add_argument("--no-session", action="store_true", help="--console: as apply's")


def main(argv=None) -> int:
    if argv is None:                    # an older version of a downloaded install runs the current one instead
        from .zipinstall import hand_over
        hand_over(sys.argv[1:])
    p = argparse.ArgumentParser(prog="arann", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("init", cmd_init), ("doctor", cmd_doctor), ("fetch", cmd_fetch), ("status", cmd_status),
                     ("down", cmd_down), ("room", cmd_room)):
        sp = sub.add_parser(name)
        sp.add_argument("deployment", type=_deployment)
        if name == "status":
            sp.add_argument("--json", action="store_true", help="one JSON record (the Reading Room reads this)")
            sp.add_argument("--custodian-runs", metavar="FOLDER",
                            help="show the scheduled custodian agent's run history from this environment folder instead")
            sp.add_argument("--archive", help="--custodian-runs: the archive the folder is for")
            sp.add_argument("--now", type=float, help=argparse.SUPPRESS)
        if name == "doctor":
            sp.add_argument("--target", choices=("local", "gcp"), default="local",
                            help="gcp: check the GCP project instead of this machine (read-only)")
            sp.add_argument("--project", help="--target gcp: the GCP project id (else spec.gcp.project)")
            sp.add_argument("--region", help="--target gcp: the region (else spec.gcp.region)")
            sp.add_argument("--zone", help=argparse.SUPPRESS)
            sp.add_argument("--session-name", help="--console: the Cloud Run service name of the session (default custodian-session)")
            sp.add_argument("--no-session", action="store_true",
                            help="--console: the console was deployed without the archive link, so there is no session to check")
            sp.add_argument("--console", action="store_true",
                            help="--target gcp: also check the self-host console half that shares this project (its services, secrets and who may read them)")
        if name == "init":
            sp.add_argument("--refresh", action="store_true",
                            help="rewrite an existing arann.yaml from this arann's template, keeping its ports")
            sp.add_argument("--yes", action="store_true",
                            help="with --refresh: also when it changes settings you have (it lists them first)")
        sp.set_defaults(fn=fn)
    sp = sub.add_parser("ui", help="open the Archivist page on this computer")
    sp.add_argument("--port", type=int, default=8000)
    sp.add_argument("--print-link", action="store_true", help="print the one-time link instead of opening a browser")
    sp.set_defaults(fn=cmd_ui)
    sp = sub.add_parser("env")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--unset", action="store_true",
                    help="print `unset` lines, to take the emulator settings back out of a shell")
    sp.set_defaults(fn=cmd_env)
    sp = sub.add_parser("up")
    sp.add_argument("deployment", type=_deployment)
    mode = sp.add_mutually_exclusive_group()
    mode.add_argument("--session", dest="session", action="store_true", default=None,
                      help="plain child processes, no launchd/systemd units (nothing survives a reboot)")
    mode.add_argument("--resident", dest="session", action="store_false",
                      help="launchd/systemd login services (the default for a first `up`)")
    sp.add_argument("--timeout", type=float, default=controller.DEFAULT_TIMEOUT)
    sp.set_defaults(fn=cmd_up)
    sp = sub.add_parser("adopt")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("tool")
    sp.add_argument("path")
    sp.set_defaults(fn=cmd_adopt)
    ch = sub.add_parser("chain").add_subparsers(dest="chain_cmd", required=True)
    sp = ch.add_parser("init")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--phrase-file", help="a file (chmod 600) holding the recovery phrase")
    sp.add_argument("--new", action="store_true",
                    help="make new recovery words, show them here once, and check that they are written down")
    sp.add_argument("--one-key", action="store_true",
                    help="a cloud archive only: the custodian is also the chain's sudo, so the cloud toolbox can do "
                         "every custodian act. Whoever takes over the Google Cloud project then controls the chain")
    _console_flags(sp)
    sp.set_defaults(fn=cmd_chain_init)
    sp = ch.add_parser("build", help="build the chain's node and runtime from Metarium's source, on a temporary VM in "
                                     "your Google Cloud project (asks first; changes no running chain)")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--commit", help="the full 40-character Metarium commit (else the one arann.yaml pins)")
    sp.add_argument("--spec-name", help="the runtime's name (else this chain's; a new chain gets the deployment's)")
    sp.add_argument("--project")
    sp.add_argument("--region")
    sp.add_argument("--zone")
    sp.add_argument("--build-machine-type", help="the VM's machine type (else e2-standard-8)")
    _console_flags(sp)
    sp.add_argument("--plan", action="store_true", help="print the plan and its price; run nothing")
    sp.set_defaults(fn=cmd_chain_build)
    sp = ch.add_parser("reset")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--confirm", default="", help="the deployment's name again, to say you mean it")
    sp.set_defaults(fn=cmd_chain_reset)
    sp = ch.add_parser("info")
    sp.add_argument("deployment", type=_deployment)
    sp.set_defaults(fn=cmd_chain_info)
    sp = ch.add_parser("nodes", help="every node of the chain this arann can see, and what finality needs")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--local-rpc", type=_loopback_rpc, default=None, metavar="URL",
                    help="this machine's own node of a chain whose validator is on the cloud (its RPC, on "
                         "127.0.0.1): read as well, so it is listed with its best block")
    sp.set_defaults(fn=cmd_chain_nodes)
    sp = ch.add_parser("sleep-check", help="judge shape A's sleep test from two `chain nodes --json` readings (reads "
                                           "two files; runs nothing)")
    sp.add_argument("--before", required=True, metavar="FILE", help="`arann chain nodes <dep> --json` just before the sleep")
    sp.add_argument("--after", required=True, metavar="FILE", help="the same, after the laptop woke")
    sp.add_argument("--slept", required=True, type=float, metavar="SECONDS", help="how long the laptop slept")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_chain_sleep_check)
    sp = ch.add_parser("link", help="make this machine's node dial a cloud node of its chain (an IAP tunnel to the VM's "
                                    "p2p port), so the VM can sync; reads the VM's serial console once")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--node", type=int, default=None, help="the cloud node's number (needed when there are several)")
    sp.add_argument("--local-port", type=int, default=None, metavar="PORT",
                    help="this machine's end of the tunnel (default: the chain's p2p port + 10000)")
    sp.add_argument("--check", action="store_true", help="show the read, the tunnel and the argument; touch nothing")
    sp.add_argument("--remove", action="store_true", help="delete the link record")
    sp.set_defaults(fn=cmd_chain_link)
    sp = ch.add_parser("promote", help="make a synced node a validator (one yes for the batch; shows what "
                                       "finality will need)")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--node", type=int, help="the validator node number its keys were made for (default: the "
                                             "number this machine's node holds)")
    sp.add_argument("--where", choices=("here", "gcp"), default="here",
                    help="here: this machine's node; gcp: the node on the placed VM (needs --node)")
    sp.add_argument("--check", action="store_true", help="only the checks and the finality table; sign nothing")
    sp.set_defaults(fn=cmd_chain_promote)
    sp = ch.add_parser("demote", help="take a validator out (one yes; refuses the last, or one that would leave "
                                      "finality waiting on a node that is offline)")
    sp.add_argument("deployment", type=_deployment)
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--node", type=int, help="the validator node number")
    g.add_argument("--account", help="the validator's address (no words needed to check)")
    sp.add_argument("--check", action="store_true", help="only the checks and the finality table; sign nothing")
    sp.set_defaults(fn=cmd_chain_demote)
    for name, fn in (("found", cmd_found), ("recovery-check", cmd_recovery_check), ("begin", cmd_begin)):
        sp = sub.add_parser(name)
        sp.add_argument("deployment", type=_deployment)
        sp.add_argument("--phrase-file", help="a file (chmod 600) holding your recovery phrase")
        sp.add_argument("--existing", action="store_true",
                        help="give your existing recovery words (12 or 24) at a hidden prompt (nothing written to disk)")
        if name == "begin":
            _console_flags(sp)
            sp.add_argument("--preset", choices=("1", "2", "3"), help="where the services run (see: arann config offer)")
            sp.add_argument("--yes", action="store_true", help="with --preset: record it (needs --expect)")
            sp.add_argument("--expect", help="with --yes: the digest begin printed for the preset")
        sp.set_defaults(fn=fn)
    sp = sub.add_parser("org", help="the organization and its first people (setup steps 7-9): templates, plan, apply, people-plan, people-apply, cards")
    sp.add_argument("action", choices=("templates", "plan", "apply", "people-plan", "people-apply", "cards"))
    sp.add_argument("deployment", type=_deployment, nargs="?")
    sp.add_argument("--template", default="blank", help="art-foundation, technology-company or blank (see `templates`)")
    sp.add_argument("--root", help="the organization's name (default: the archive's name)")
    sp.add_argument("--json", action="store_true", help="plan as one JSON record")
    sp.add_argument("--yes", action="store_true", help="apply: the person said yes to the plan they were shown")
    sp.add_argument("--expect", help="apply: the plan's fingerprint the yes was given to (plan prints it)")
    sp.add_argument("--people", help="people-plan/people-apply: a JSON file (or -) of the first people: "
                                     "[{name, email?, namespaces: [PATH, ...], seat?}]")
    sp.add_argument("--add-person", help="people-plan/people-apply: ONE person with their own folder (person, folder, seat, "
                                         "invite as one plan); NAME as they are called")
    sp.add_argument("--email", help="--add-person: their email")
    sp.add_argument("--slug", help="--add-person: their folder name under parann/<archive>/ (permanent; derived when not given)")
    sp.add_argument("--approval", help="people-apply --add-person: a JSON file (or -) holding the console's SIGNED approval of "
                                       "this plan (A4b); with it this command hands the approval to the toolbox, whose direct "
                                       "create_namespace VERIFIES it (signature under the console-hand key, this plan, 15 minutes, "
                                       "once) before it makes the folder; this command checks nothing with a key. Not yet verified "
                                       "(A4c): the by-hand request route and the invite's seat. See "
                                       "custodian_toolbox/org/approval.py; without it the folder is only filed for the click")
    sp.add_argument("--deeper-path", help="people-plan/people-apply: a path under a person's folder (research/music), with --slug "
                                          "and --authority; the folders are FILED for the click, never made")
    sp.add_argument("--authority", help="--deeper-path: the path-authority's approval as a JSON file (or -)")
    sp.add_argument("--agreed", help="--deeper-path: the changed path the person agreed to (when the verdict is CHANGED)")
    sp.add_argument("--console-port", type=int, default=8000, help="the archivist console's port, for the intake.local links")
    sp.set_defaults(fn=cmd_org)
    sp = sub.add_parser("first-user", help="the first Reading Room user as ONE plan: namespaces, repo, person, folder, seat, invite, "
                                           "intake link (plan, then apply on the person's yes; every namespace is their console click)")
    sp.add_argument("action", choices=("plan", "apply"))
    sp.add_argument("deployment", type=_deployment, help="the archive, by its name")
    sp.add_argument("--name", required=True, help="the first person, as they are called")
    sp.add_argument("--email", help="their email")
    sp.add_argument("--slug", help="their folder name under parann/<archive>/ (permanent; derived when not given)")
    sp.add_argument("--json", action="store_true", help="plan as one JSON record")
    sp.add_argument("--yes", action="store_true", help="apply: the person said yes to the plan they were shown")
    sp.add_argument("--expect", help="apply: the plan's fingerprint the yes was given to (plan prints it)")
    sp.add_argument("--console-port", type=int, default=8000, help="the archivist console's port, for the intake.local links")
    sp.set_defaults(fn=cmd_first_user)
    sp = sub.add_parser("system", help="/system/services/<service> and its code book: populate after the first install, or "
                                       "adopt the running system services (plan, then apply on the person's yes)")
    sp.add_argument("action", choices=("plan", "apply"))
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--json", action="store_true", help="plan as one JSON record")
    sp.add_argument("--yes", action="store_true", help="apply: the person said yes to the plan they were shown")
    sp.add_argument("--expect", help="apply: the plan_digest the yes was given to (plan prints it)")
    sp.add_argument("--include-differs", action="store_true",
                    help="apply: also file a service whose running build differs (the person decided so)")
    sp.set_defaults(fn=cmd_system)
    sp = sub.add_parser("invite", help="an invite link to this archive's own intake")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--hours", type=float, default=7 * 24, help="how long the link works (default a week, at most 30 days)")
    sp.add_argument("--console-port", type=int, default=8000, help="the archivist console's port, for the intake.local link")
    sp.add_argument("--network", action="store_true", help="a link for a Reading Room on this network (the door must be open)")
    sp.set_defaults(fn=cmd_invite)
    sp = sub.add_parser("console", help="the custodian console on this machine: install, uninstall, status (S4)",
                        allow_abbrev=False)
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("action", choices=("install", "uninstall", "status", "acts", "source", "converge", "user"))
    sp.add_argument("rest", nargs=argparse.REMAINDER,
                    help="user add|reset-password|reset-2fa|show|disable|enable <email> [--name N] [--to-clipboard]; "
                         "acts on|off; source <mnem-cloud checkout upgrades build from>; converge <mnem-cloud commit, 40 hex>")
    sp.add_argument("--owner", action="append", help="an owner's email (repeat for more); install")
    sp.add_argument("--commit", help="which adopted build (a commit prefix); install. Default: the most recently built")
    sp.add_argument("--purge", action="store_true", help="uninstall: also delete its secrets (every password stops working)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_console)
    sp = sub.add_parser("door", help="the archive's door to the local network: open, close, status")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("action", choices=("open", "close", "status"))
    sp.add_argument("--timeout", type=float, default=60.0)
    sp.set_defaults(fn=cmd_door)
    sp = sub.add_parser("tool", help="the archive's custodian toolbox (the archivist console uses this)")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("action", choices=("run", "status", "take", "hold", "answer"))
    sp.add_argument("name", nargs="?", default="", help="run: the tool; status/answer: the id")
    sp.add_argument("--params", default="{}", help="run: the tool's params as JSON, or - for stdin")
    sp.set_defaults(fn=cmd_tool)
    sp = sub.add_parser("sign", help="sign the archive's acts with your recovery words, in this terminal")
    sp.add_argument("deployment", type=_deployment)
    sp.set_defaults(fn=cmd_sign)
    su = sub.add_parser("sudo", help="the archive's sudo acts: list, show, sign (your words, your terminal), refuse"
                        ).add_subparsers(dest="sudo_cmd", required=True)
    sp = su.add_parser("list", help="the setup steps and the parked acts (prints no secrets)")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--all", action="store_true", help="also the acts already signed, refused or failed")
    for name, hlp in (("show", "an act's sheet"), ("sign", "sign one act with your recovery words, in this terminal"),
                      ("refuse", "refuse a parked act")):
        sp = su.add_parser(name, help=hlp)
        sp.add_argument("deployment", type=_deployment)
        sp.add_argument("id")
        if name == "show":
            sp.add_argument("--json", action="store_true")
        if name == "refuse":
            sp.add_argument("--why", default="")
    sp = su.add_parser("upgrade", help="park a runtime upgrade (System.set_code) for `arann sudo sign`")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("wasm")
    sp.add_argument("--why", default="")
    sp = su.add_parser("validator", help="park a validator add or remove (hybrid mode)")
    sp.add_argument("action", choices=("add", "remove"))
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("address")
    sp.add_argument("--why", default="")
    sp = su.add_parser("set-key", help="park handing the sudo key to another address (NOT reversible)")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("address")
    sp.add_argument("--why", default="")
    for name in ("list", "show", "sign", "refuse", "upgrade", "validator", "set-key"):
        su.choices[name].set_defaults(fn=cmd_sudo)
    sp = sub.add_parser("where")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_where)
    sp = sub.add_parser("render", help="the GCP plan: every gcloud command in order, with its monthly cost "
                                       "(runs nothing)")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--target", choices=("gcp", "hybrid"), default=None,
                    help="gcp: everything that may go to GCP; hybrid: only the services whose where is gcp "
                         "(default: hybrid when spec.target is hybrid, else gcp)")
    sp.add_argument("--project", help="the GCP project id (else spec.gcp.project)")
    sp.add_argument("--region", help="the GCP region (else spec.gcp.region, else asia-southeast1)")
    sp.add_argument("--zone", help="the node's zone (else <region>-b)")
    sp.add_argument("--machine-type", help="the node's machine type (else e2-standard-2)")
    sp.add_argument("--node-binary", metavar="GS_URL#SHA256", help="a linux-x86_64 metarium-node in GCS")
    sp.add_argument("--role", choices=("validator", "node"), default=None,
                    help="hybrid: the plan for ONE more cloud node of this chain (what `apply --role` runs)")
    sp.add_argument("--node", type=int, default=None, help="--role: the node number (default as apply's)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_render)
    sp = sub.add_parser("eval", help="the end-to-end check (writes a book and signs on chain: throwaway "
                                     "deployments only, with --confirm <deployment>)")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--confirm", default=None)
    sp.set_defaults(fn=cmd_eval)
    sp = sub.add_parser("apply", help="run the GCP plan, one item at a time, each on your yes (resumable)")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--target", choices=("gcp", "hybrid"), default=None)
    sp.add_argument("--project")
    sp.add_argument("--region")
    sp.add_argument("--zone")
    sp.add_argument("--machine-type")
    sp.add_argument("--node-binary", metavar="GS_URL#SHA256")
    sp.add_argument("--abandon", action="store_true", help="close the open apply; what it made stays")
    sp.add_argument("--only", metavar="SERVICE", help="only the items of one service of `arann checklist` (chain-node, …)")
    sp.add_argument("--role", choices=("validator", "node"), default=None,
                    help="hybrid: make ONE more node of this chain (which keeps running here) as a GCE VM: a validator "
                         "(its own keystore goes to the VM's secret; `arann chain promote` makes it author) or a "
                         "plain archive node (no keys)")
    sp.add_argument("--node", type=int, default=None,
                    help="--role: the node number, 2 or more (default: one past the highest cloud node, else 2)")
    sp.add_argument("--console", action="store_true",
                    help="self-host: the console half shares this project (its services and App Engine's buckets are not foreign)")
    sp.add_argument("--session-name", help="--console: the Cloud Run service name of the session (default custodian-session)")
    sp.add_argument("--no-session", action="store_true", help="--console: the console has no archive link (no session yet)")
    sp.set_defaults(fn=cmd_apply)
    sp = sub.add_parser("plan-move")
    sp.add_argument("deployment", type=_deployment)
    way = sp.add_mutually_exclusive_group(required=True)
    way.add_argument("--from", dest="from_side", metavar="SIDE_YAML",
                     help="move the archive HERE from the side this file describes (GCP, or another machine)")
    way.add_argument("--to", dest="to_side", metavar="SIDE_YAML",
                     help="move the archive from here TO the GCP side this file describes (needs A7)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_plan_move)
    sp = sub.add_parser("move", help="run (or continue) an agreed move; see plan-move")
    sp.add_argument("deployment", type=_deployment)
    way = sp.add_mutually_exclusive_group(required=True)
    way.add_argument("--from", dest="from_side", metavar="SIDE_YAML")
    way.add_argument("--to", dest="to_side", metavar="SIDE_YAML")
    sp.add_argument("--abandon", action="store_true", help="stop an unfinished move before its switch-over")
    sp.set_defaults(fn=cmd_move)
    sp = sub.add_parser("retire", help="remove the old side of a finished move, on your word")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--side", required=True, choices=("gcp", "local-network", "this-machine"))
    sp.add_argument("--confirm", metavar="DEPLOYMENT", help="repeat the deployment's name")
    sp.set_defaults(fn=cmd_retire)
    for name, fn in (("pause", cmd_pause), ("resume", cmd_resume)):
        sp = sub.add_parser(name, help=f"{name} services of a deployment (a move's switch-over), or with "
                                       f"--target gcp, {'stop' if name == 'pause' else 'start'} its whole cloud side")
        sp.add_argument("deployment", type=_deployment)
        sp.add_argument("services", nargs="*")
        if name == "pause":
            sp.add_argument("--why")
        sp.add_argument("--target", choices=("local", "gcp"), default="local",
                        help="gcp: the cloud side (node VM, Cloud Run, App Engine); disks and data are kept")
        sp.add_argument("--plan", action="store_true", help="--target gcp: show what would change, change nothing")
        sp.add_argument("--json", action="store_true", help="--plan as one JSON record (the Archivist UI reads it)")
        sp.add_argument("--yes", action="store_true",
                        help="--target gcp: the person already said yes (the Archivist UI's confirmed sheet)")
        sp.add_argument("--expect", help="--target gcp: the plan's fingerprint the yes was given to")
        if name == "resume":
            sp.add_argument("--wait", type=float, default=600.0,
                            help="--target gcp: seconds to wait for the archive to answer again (default 600)")
        sp.set_defaults(fn=fn)
    sp = sub.add_parser("launch", help=argparse.SUPPRESS)
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("service")
    sp.add_argument("--home", default="")
    sp.set_defaults(fn=cmd_launch)
    sp = sub.add_parser("gcp-drift", help=argparse.SUPPRESS)
    sp.add_argument("deployment")
    sp.set_defaults(fn=cmd_gcp_drift)
    sp = sub.add_parser("ports", help="which port block each deployment on this machine holds")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--release", metavar="DEPLOYMENT", default="",
                    help="free the block of a deployment whose folder is gone")
    sp.set_defaults(fn=cmd_ports)
    nd = sub.add_parser("node", help="a node of someone else's chain on this machine").add_subparsers(
        dest="node_cmd", required=True)
    sp = nd.add_parser("join", help="prepare a node of a chain that runs elsewhere (then: arann up)")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--spec", required=True, help="the chain's RAW chainspec (JSON)")
    sp.add_argument("--rpc", required=True, help="one of their nodes' RPC, to read the genesis, name and sudo")
    sp.add_argument("--bootnode", required=True,
                    help="their p2p multiaddr; /p2p/<peer id> is read from --rpc when it is left out")
    sp.add_argument("--full", action="store_true", help="a full node (pruned state); the default is archive")
    sp.set_defaults(fn=cmd_node_join)
    sp = sub.add_parser("upgrade", help="move every service of a deployment to the latest release (plan, apply, "
                        "rollback), each step checked")
    sp.add_argument("deployment", type=_deployment)
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--plan", action="store_true", help="what would move (the default; changes nothing)")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--rollback", action="store_true")
    g.add_argument("--converge", action="store_true", help=argparse.SUPPRESS)
    sp.add_argument("--may-file", action="store_true", help=argparse.SUPPRESS)   # set by --apply/--rollback only
    g.add_argument("--check", action="store_true", help="fetch the release tags and record what an upgrade would "
                   "move (<data>/upgrade/update-check.json); changes no service")
    sp.add_argument("--unattended", action="store_true", help="with --check: nobody asked for it (the open page's own "
                    "check), so a failed automatic update stays on record")
    g.add_argument("--auto", choices=("nightly", "off"), help="opt in to (or out of) the daily auto-update from "
                   "`arann keep`: signed, non-breaking releases with no chain write only")
    g.add_argument("--feed", metavar="URL", help="read the release feed at this https:// or file:// address "
                   "('default': get.mnem.com's archivist/nightly line); the daily check verifies what it names")
    sp.add_argument("--service", metavar="NAME", default=None, help="move only this local service: to the release "
                    "the verified feed names, or with --rollback back to what it ran (S5); --yes")
    sp.add_argument("--expect-version", default=None, help="with --service: refuse unless the feed still names this "
                    "release (what the person saw)")
    sp.add_argument("--yes", action="store_true", help="the person agreed to this upgrade")
    sp.add_argument("--expect-plan", default=None, help="with --apply: refuse unless the plan is still this one (the "
                    "fingerprint `--check` recorded and the person saw)")
    sp.add_argument("--allow-unverified", action="store_true",
                    help="apply a release whose suite pin is not verified (only on the person's word)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_upgrade)
    sp = sub.add_parser("keep", help="keep a resident deployment healthy: `arann up --resident` on a timer")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("action", choices=("on", "off", "status", "tick"))
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_keep)
    sp = sub.add_parser("secrets", help="the deployment's secrets: list names, places and ages; set from stdin")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("action", choices=("list", "set", "remove"))
    sp.add_argument("name", nargs="?", default="")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_secrets)
    sp = sub.add_parser("delete", help="remove a deployment's data folder (never the vault); type its name")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--confirm", required=True, metavar="DEPLOYMENT", help="the deployment's name, typed again")
    sp.add_argument("--stop", action="store_true", help="stop its services first")
    sp.add_argument("--no-backup", action="store_true",
                    help="delete an archive of your own chain WITHOUT a verified backup (its history is lost); "
                         "for your own terminal only, the console never passes it")
    sp.set_defaults(fn=cmd_delete)
    sp = sub.add_parser("home", help="this computer's archives, for the local Archivist page (read-only)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_checklist)
    sp = sub.add_parser("checklist", help="a cloud archive's services: what is installed, what waits, what is yours to do")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--check", action="store_true", help="first ask Google whether each installed service answers")
    sp.set_defaults(fn=cmd_checklist)
    for name, hlp in (("install", "install one service of the checklist, or --all that are left"),
                      ("update", "move one service, or --all, to the newest release"),
                      ("rollback", "put one service back on the version before")):
        sp = sub.add_parser(name, help=hlp)
        sp.add_argument("deployment", type=_deployment)
        sp.add_argument("service", nargs=None if name == "rollback" else "?", help="a service id of `arann checklist`")
        if name != "rollback":
            sp.add_argument("--all", action="store_true")
        if name == "install":
            sp.add_argument("--expect", metavar="PLAN", help="refuse unless what was shown is still so: the `plan` of the "
                                                            "service (or, with --all, of the archive) in checklist --json")
        if name == "update":
            sp.add_argument("--to", metavar="VERSION", help="refuse unless the newest release is still this one")
            sp.add_argument("--expect", metavar="PLAN", help="for chain-upgrade, always: the `plan` that was shown, in "
                                                            "checklist --json")
        sp.add_argument("--yes", action="store_true", help="the person confirmed what was shown; nothing prompts")
        sp.set_defaults(fn=cmd_checklist)
    sp = sub.add_parser("finish", help="tick or skip a step that is left once every service runs; chain-source files it")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("step", choices=("first-file", "namespace", "another-computer", "invite-person", "chain-source"))
    sp.add_argument("state", choices=("done", "skipped", "to_do"))
    sp.add_argument("--yes", action="store_true", help="the person confirmed it; nothing prompts")
    sp.set_defaults(fn=cmd_checklist)
    sp = sub.add_parser("new", help="set up a new cloud archive on this computer; makes nothing in Google Cloud")
    sp.add_argument("name", type=_deployment)
    sp.add_argument("--project", required=True)
    sp.add_argument("--region", required=True)
    sp.add_argument("--yes", action="store_true")
    sp.set_defaults(fn=cmd_checklist)
    sp = sub.add_parser("autopause", help="let the chain node sleep while nobody uses a cloud archive: status, on, off, wake")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("action", nargs="?", default="status", choices=("status", "on", "off", "wake"))
    sp.add_argument("--hours", type=int, default=None, help="for on: hours without use before it sleeps (1 to 24; 2 at first)")
    sp.add_argument("--yes", action="store_true", help="the person confirmed it; nothing prompts")
    sp.set_defaults(fn=cmd_autopause)
    sp = sub.add_parser("copies", help="copies of a cloud archive on your own encrypted hard disks")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("action", nargs="?", default="status", choices=("status", "connect", "setup", "copy"),
                    help="setup prints the commands that set up a disk; it runs none of them")
    sp.add_argument("volume", nargs="?", default="", help="for copy: the disk, as status names it")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--check", action="store_true", help="for status: first ask the chain and the bucket how much there is")
    sp.add_argument("--yes", action="store_true", help="for copy: the person confirmed it, and what Google charges for it")
    sp.add_argument("--disk-checked", action="store_true",
                    help="for copy: the disk was checked after it was pulled out or the power went during a copy")
    sp.set_defaults(fn=cmd_copies)
    sp = sub.add_parser("backup", help="backups to an encrypted disk: target, now, status, verify, drill, schedule")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("action", choices=("target", "now", "status", "verify", "drill", "schedule"))
    sp.add_argument("path", nargs="?", default="",
                    help="for target: a folder on an encrypted disk; for schedule: on, off, status (default) or tick")
    sp.add_argument("--every", type=float, default=None,
                    help="for schedule on: hours between data backups (default 24, at least 1)")
    sp.add_argument("--snapshot", default="", help="for drill: the backup to restore (a stamp; default the last "
                                                   "data backup, else latest)")
    sp.add_argument("--scratch", default="", help="for drill: a folder to restore in (default a temporary folder); "
                                                  "it holds copies of the keys while the drill runs")
    sp.add_argument("--keep-temp", action="store_true",
                    help="for drill: leave the restored folder in place (it holds COPIES OF THE KEYS)")
    sp.add_argument("--keep", type=int, default=14, help="for now: how many backups to keep (default 14)")
    sp.add_argument("--keep-data", type=int, default=3,
                    help="for now: how many backups holding the data part to keep (each is a full copy; default 3)")
    sp.add_argument("--allow-missing", action="store_true",
                    help="for now: a part the last backup held is gone ON PURPOSE (e.g. a vault moved for good); "
                         "the last backup holding it is still kept")
    sp.add_argument("--allow-older-chain", action="store_true",
                    help="for now --data: the chain database is behind the last data backup of the same genesis ON "
                         "PURPOSE (restored or rolled back); the higher copy is still kept")
    sp.add_argument("--data", action="store_true",
                    help="for now: also copy the data part (chain database, object store, datastore, ...); only "
                         "at rest, so a running deployment needs --stop")
    sp.add_argument("--stop", action="store_true",
                    help="for now: implies --data; stop the running deployment so the data part is copied at "
                         "rest, then start again what ran. For schedule on: every scheduled run does that "
                         "(a resident deployment only)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_backup)
    sp = sub.add_parser("cloud-console", help="the logins of a self-host console on your own Google Cloud project: "
                        "create-owner, reset-password, reset-2fa, show (guided; no environment variables)")
    sp.add_argument("action", choices=("create-owner", "reset-password", "reset-2fa", "show"))
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--email", required=True)
    sp.add_argument("--project", help="the console's Google Cloud project (default: what the deploy recorded)")
    sp.add_argument("--source", help="your mnem-cloud checkout (default: what the deploy recorded)")
    sp.add_argument("--commit", help="the mnem-cloud commit the console runs (default: what the deploy recorded)")
    sp.add_argument("--name", help="create-owner only (refused for the others): the person's display name")
    sp.add_argument("--to-clipboard", action="store_true", help="reset-password: a generated password goes to the clipboard, never printed")
    sp.add_argument("--yes", action="store_true", help="I read the sheet above: go on without asking")
    end = sp.add_mutually_exclusive_group()
    end.add_argument("--revoke", action="store_true", help="revoke the Google login at the end without asking")
    end.add_argument("--keep-login", action="store_true", help="leave the Google login in place without asking")
    sp.set_defaults(fn=cmd_cloud_console)
    sp = sub.add_parser("config", help="where each service runs, local or cloud: show, or plan a change (writes nothing)")
    cf = sp.add_subparsers(dest="config_cmd", required=True)
    sp = cf.add_parser("show", help="the current config and service table, and what the validator says")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_config)
    sp = cf.add_parser("offer", help="the setup's choice: the three presets and Custom, each with its table (reads nothing)")
    sp.add_argument("deployment", type=_deployment, nargs="?")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_config)
    for verb, hlp in (("plan", "what a requested change would do and what the validator says; changes nothing"),
                      ("apply", "write the config record (a first record or a declaration) on your yes and the plan's digest; "
                                "moves no service")):
        sp = cf.add_parser(verb, help=hlp)
        sp.add_argument("deployment", type=_deployment)
        sp.add_argument("--preset", choices=("1", "2", "3", "custom"), help="start from a preset (default: the current config)")
        sp.add_argument("--set", action="append", metavar="SERVICE=local|cloud|off|both", help="a per-service choice (custom)")
        sp.add_argument("--secure-channel", action="store_true", help="declare a secure channel between console and a cloud hand")
        sp.add_argument("--authenticator", action="store_true", help="declare an authenticator on the console's logins")
        sp.add_argument("--key-backup", action="store_true", help="declare an encrypted key backup is recorded")
        sp.add_argument("--console-exposure", choices=("localhost", "lan", "internet"))
        sp.add_argument("--json", action="store_true")
        if verb == "apply":
            sp.add_argument("--yes", action="store_true", help="you said yes to the plan you were shown")
            sp.add_argument("--expect", help="the plan's digest the yes was given to (plan prints it)")
        sp.set_defaults(fn=cmd_config)
    sp = cf.add_parser("run", help="run a planned change of where services run: journaled, resumable, on your yes "
                                   "bound to the plan's digest and card, naming the archive")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("--preset", choices=("1", "2", "3", "custom"))
    sp.add_argument("--set", action="append", metavar="SERVICE=local|cloud|off|both")
    sp.add_argument("--secure-channel", action="store_true")
    sp.add_argument("--authenticator", action="store_true")
    sp.add_argument("--key-backup", action="store_true")
    sp.add_argument("--console-exposure", choices=("localhost", "lan", "internet"))
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--digest", help="the plan's digest (config plan prints it)")
    sp.add_argument("--expect", metavar="CARD", help="the plan's target card (config plan prints it)")
    sp.add_argument("--yes", action="store_true", help="you said yes to the plan you were shown")
    sp.add_argument("--confirm", metavar="ARCHIVE", help="your word naming the archive")
    sp.add_argument("--abandon", action="store_true", help="undo what an unfinished change made, by label (before the record is written)")
    sp.set_defaults(fn=cmd_config)
    sp = cf.add_parser("tenant", help="a hosted tenant as it is, from `arann tenant check` (read-only; writes nothing, moves nothing)")
    sp.add_argument("project")
    sp.add_argument("--region", default="asia-southeast1")
    sp.add_argument("--name", help="the name to give the record (default: the project)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_config)
    sp = sub.add_parser("tenant-env", help="a tenant archive's environment folder on this machine: add (folder, vault, sidecar) and credential (hidden prompt)")
    sp.error = _quiet_tenant_env_error
    if (sys.argv[1:] if argv is None else list(argv))[:1] == ["tenant-env"]:
        p.error = _quiet_tenant_env_error
    te = sp.add_subparsers(dest="tenant_env_cmd", required=True)
    sp = te.add_parser("add", help="make the folder from your own ports file (no key is made here)",
                       description="Make the environment folder for a tenant archive. The port comes from your OWN ports file, $ARANN_HOME/_arann/tenant-ports.json (ARANN_HOME defaults to ~/.mnem-archivist, so by default ~/.mnem-archivist/_arann/tenant-ports.json): mode 0600, one port per archive, for example {\"acme-archive\": 8401, \"widgets\": 8402}. No key is made here.")
    sp.error = _quiet_tenant_env_error
    sp.add_argument("name", help="the archive (it must be in your tenant-ports.json)")
    sp.add_argument("--root", required=True, help="the folder that will hold the environment (yours, not group/world writable)")
    sp.add_argument("--tenant-url", required=True, help="the tenant console's https URL")
    sp.add_argument("--address", required=True, help="the person's PUBLIC address (the Room makes the identity)")
    sp.set_defaults(fn=cmd_tenant_env)
    sp = te.add_parser("credential", help="take the agent's read key at a hidden prompt (never an argument, a pipe or chat)",
                       description="Take the agent's read credential, a console API key holding the agent-inbox:read capability, at a hidden terminal prompt; it is written 0600 as vault/agent-inbox-read.key. Never an argument, a pipe or chat.")
    sp.error = _quiet_tenant_env_error
    sp.add_argument("folder")
    sp.add_argument("--replace", action="store_true", help="replace a credential that is already there")
    for hidden in ("--key", "--secret", "--token", "--credential", "--password"):        # refused WITHOUT echoing the value
        sp.add_argument(hidden, dest="refused_value", default=None, help=argparse.SUPPRESS)
    sp.add_argument("extra", nargs="*", help=argparse.SUPPRESS)
    sp.set_defaults(fn=cmd_tenant_env)
    sp = sub.add_parser("tenant", help="a hosted tenant's GCP project: check (read-only), plan-upgrade, upgrade one Cloud Run service")
    tn = sp.add_subparsers(dest="tenant_cmd", required=True)
    for name, hlp in (("check", "read-only: services, live revisions, image commits, how far behind"),
                      ("plan-upgrade", "the steps and commands to upgrade one Cloud Run service; changes nothing"),
                      ("upgrade", "run that plan: no-traffic revision, checks, traffic shift, restore on failure (needs --yes)")):
        sp = tn.add_parser(name, help=hlp)
        sp.add_argument("--project", required=True, help="the tenant's GCP project")
        sp.add_argument("--region", default="asia-southeast1")
        sp.add_argument("--json", action="store_true")
        if name == "check":
            sp.add_argument("--to", default="origin/main", help="what to compare with: a ref of this checkout")
            sp.add_argument("--cloud-checkout", help="a mnem-cloud checkout, to count the cloud commits behind")
        else:
            sp.add_argument("--service", required=True, help="a Cloud Run service of the tenant")
            sp.add_argument("--archivist-commit", help="build from this archivist commit (default origin/main)")
            sp.add_argument("--cloud-commit", help="the mnem-cloud commit in the staged context (default: the one live now)")
            sp.add_argument("--context", help="a staged build folder, made by mnem-cloud's deploy script for this service")
            sp.add_argument("--image", help="an image already built, instead of --context")
            sp.add_argument("--health-route", default="/healthz", help="checked on the new revision before it gets traffic; "
                            "`none` accepts Ready alone")
            if name == "upgrade":
                sp.add_argument("--yes", action="store_true", help="the person agreed to this upgrade")
                sp.add_argument("--journal", help="append what moved (and the rollback line) here; default "
                                "$ARANN_HOME/_arann/tenant-journal/<project>.jsonl. Never holds env values")
                sp.add_argument("--keep-hold", action="store_true", help="assert the service's env names still include "
                                "MNEM_KEY_DELIVERY_HYBRID after the upgrade (refuses and restores if not)")
                sp.add_argument("--hand-unverified-yes", action="store_true", help="a tenant with two hands of inverted names "
                                "needs this: the person acknowledges the upgrade cannot check which hand the service signs with")
        sp.set_defaults(fn=cmd_tenant)
    sp = sub.add_parser("logs")
    sp.add_argument("deployment", type=_deployment)
    sp.add_argument("service")
    sp.add_argument("-n", "--lines", type=int, default=50)
    sp.set_defaults(fn=cmd_logs)
    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except ManifestError as e:
        print(f"manifest error: {e}", file=sys.stderr)
        return 2
    except BackendError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
