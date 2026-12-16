"""`arann where` — what runs where, and how it is doing (A8, docs/arann-move-build-plan.md §3.8).

One picture of a deployment: each service with where it runs and its health; the chain (genesis, best
and finalized block, peers) and its validator set; the size of each data folder on disk; and an open move,
if there is one, with the step it is at. It reads only.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import journal as jn
from .chain import finality
from .manifest import Manifest

FOLDERS = ("chain", "object-store", "datastore", "media-store")


def decode_accounts(raw_hex: Optional[str]) -> Optional[list[str]]:
    """A SCALE `Vec<AccountId32>` from storage, as ss58 addresses; None when absent or malformed."""
    if not raw_hex:
        return None
    from substrateinterface.utils.ss58 import ss58_encode
    try:
        data = bytes.fromhex(raw_hex[2:] if raw_hex.startswith("0x") else raw_hex)
    except ValueError:
        return None
    if not data:
        return None
    mode = data[0] & 0b11
    if mode == 0:
        n, off = data[0] >> 2, 1
    elif mode == 1:
        n, off = int.from_bytes(data[:2], "little") >> 2, 2
    elif mode == 2:
        n, off = int.from_bytes(data[:4], "little") >> 2, 4
    else:
        return None                                  # a list this big is not a validator set
    if len(data) != off + 32 * n:
        return None
    return [ss58_encode(data[off + 32 * i: off + 32 * (i + 1)], ss58_format=42) for i in range(n)]


def validators(url: str, rpc: Callable) -> Optional[list[str]]:
    from .chain import _storage_key
    return decode_accounts(rpc(url, "state_getStorage", [_storage_key("ValidatorSet", "Validators")]))


def folder_bytes(path: Path) -> Optional[int]:
    if not path.exists():
        return None
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def _human(n: Optional[int]) -> str:
    if n is None:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n} B"


@dataclass
class Picture:
    deployment: str
    target: str
    services: list[dict] = field(default_factory=list)
    chain: Optional[dict] = None
    chain_error: Optional[str] = None
    sizes: dict = field(default_factory=dict)
    move: Optional[dict] = None
    gcp: Optional[dict] = None
    installed: list = field(default_factory=list)          # S6 U2: each service's release, against the latest
    latest: Optional[dict] = None
    installed_error: Optional[str] = None
    update_check: Optional[dict] = None          # <data>/upgrade/update-check.json (U6), as last written

    def as_json(self) -> dict:
        return {"deployment": self.deployment, "target": self.target, "services": self.services,
                "chain": self.chain, "chain_error": self.chain_error, "sizes": self.sizes, "move": self.move,
                "gcp": self.gcp, "installed": self.installed, "latest": self.latest,
                "installed_error": self.installed_error}

    def render(self) -> str:
        placed = bool(self.gcp and self.gcp.get("parts"))
        lines = [f"{self.deployment} (target: {self.target}{', placed on GCP' if placed else ''})", "",
                 "Services on this machine:" if placed else "Services:"]
        for s in self.services:
            lines.append(f"  {s['name']:<14} {s['where']:<6} {s['state']}")
        if self.gcp and self.gcp.get("error"):
            lines += ["", f"On Google Cloud: the placement record cannot be read: {self.gcp['error']}"]
        elif placed:
            g = self.gcp
            lines += ["", f"On Google Cloud (project {g['project']}, {g['region']}):"]
            pz = g.get("paused")
            if pz and pz.get("state") == "unreadable":
                lines.append(f"  the pause record cannot be read: {pz.get('error')}")
            elif pz and g.get("drift"):
                lines.append(f"  PARTLY PAUSED (the record says paused since {pz.get('since')}), but: "
                             + "; ".join(d["what"] for d in g["drift"]) + ". It bills as running.")
                if g.get("drift_unread"):
                    lines.append(f"  (the project could not be read in full: {g['drift_unread']})")
                lines.append(f"  Restore the rest: arann resume {self.deployment} --target gcp; or stop what runs "
                             f"again: arann pause {self.deployment} --target gcp")
            elif pz and g.get("drift_unread") and pz.get("state") == "paused":
                lines.append(f"  PAUSED ({pz['state']} since {pz.get('since')}): arann stopped the cloud side on "
                             f"purpose. Start it with: arann resume {self.deployment} --target gcp")
                lines.append(f"  (not checked against the project, which could not be read: {g['drift_unread']})")
            elif pz:
                lines.append(f"  PAUSED ({pz['state']} since {pz.get('since')}): arann stopped the cloud side on "
                             f"purpose. Start it with: arann resume {self.deployment} --target gcp")
            for p in g["parts"]:
                where_ = p["address"] or p["resource"]
                lines.append(f"  {p['part']:<14} {p['kind']}: {where_}")
            lines.append(f"  custodian console (if deployed): {g['custodian_console']}")
        lines += ["", "Chain:"]
        if self.chain:
            c = self.chain
            lines.append(f"  {c['name']}, genesis {c['genesis'][:18]}…")
            lines.append(f"  block {c['best']} (finalized {c['finalized']}), peers {c['peers']}")
            vals = c.get("validators")
            if vals is None:
                lines.append("  validators: unknown (this runtime has no ValidatorSet storage the way arann reads it)")
            else:
                lines.append(f"  validators ({len(vals)}): " + ", ".join(vals))
                f = finality(len(vals)) if vals else None
                lines.append(f"  {f['line']}" if f else "  validators: the set is empty")
                if f and f["warning"]:
                    lines.append(f"  WARNING: {f['warning']}")
        elif ((self.gcp or {}).get("paused") or {}).get("state") in ("paused", "pausing"):
            lines.append("  paused: the node VM is stopped, so the chain makes no blocks until it is started")
        else:
            lines.append(f"  not answering: {self.chain_error}")
        lines += ["", "On disk:"]
        for k, v in self.sizes.items():
            lines.append(f"  {k:<14} {_human(v)}")
        lines += ["", "Installed (release per service)" + (
            f", latest {self.latest['version']}{'' if self.latest.get('signed') else ' (pin not verified)'}:"
            if self.latest else ":")]
        if self.installed_error:
            lines.append(f"  cannot read installed.json: {self.installed_error}")
        else:
            from .installed import render as render_installed
            lines += render_installed(self.installed)
            if any(r.get("behind") for r in self.installed) and self.latest and self.latest.get("signed"):
                lines.append(f"  an update is available: arann upgrade {self.deployment} --plan")
            elif any(r.get("behind") for r in self.installed):
                lines.append("  a newer release exists, but its suite pin is not verified: check before upgrading")
            uc = self.update_check
            if uc:
                lines.append(f"  last update check {uc.get('checked_at')}: "
                             + ("an update is waiting for the person" if uc.get("available") else "nothing to move")
                             + f"; auto-update {uc.get('auto', 'off')}"
                             + (f"; last auto-update {uc['last_auto'].get('outcome')} ({uc['last_auto'].get('to')})"
                                if isinstance(uc.get("last_auto"), dict) else ""))
            else:
                lines.append(f"  no update check yet: arann upgrade {self.deployment} --check")
        lines += ["", "Move:"]
        if self.move:
            m = self.move
            lines.append(f"  open: {m['move_id']} ({m['direction']}), at step {m['step']} ({m['state']})")
            if m.get("asking"):
                lines.append(f"  waiting for your word: {m['asking']}")
        else:
            lines.append("  none open")
        return "\n".join(lines)


def default_rpc(url: str, method: str, params: Optional[list] = None):
    from .chain import rpc
    return rpc(url, method, params)


def picture(m: Manifest, *, status_rows: list, rpc: Callable = default_rpc) -> Picture:
    pic = Picture(deployment=m.deployment, target=m.target)
    from . import gcppause, gcpplace
    try:
        pic.gcp = gcppause.annotate(gcpplace.cloud_view(gcpplace.read(m.data)), m.data)
    except gcpplace.PlacementError as e:
        pic.gcp = {"error": str(e)}
    for r in status_rows:
        pic.services.append({"name": r.name, "where": r.where, "running": r.running, "healthy": r.healthy,
                             "state": getattr(r, "state", None) or ("up" if (r.running and r.healthy) else
                                      ("starting/unhealthy" if r.running else "down"))})
    url = m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944").replace("ws://", "http://", 1).replace(
        "wss://", "https://", 1)
    try:
        got = _info(url, rpc)
    except Exception as e:  # noqa: BLE001 — a stopped chain is part of the picture
        pic.chain_error = str(e)
    else:
        try:
            vals = validators(url, rpc)
        except Exception:  # noqa: BLE001 — the rest of the chain's reading still stands
            vals = None
        pic.chain = {"name": got.name, "genesis": got.genesis, "best": got.best, "finalized": got.finalized,
                     "peers": got.peers, "sudo": got.sudo, "validators": vals,
                     "finality": finality(len(vals)) if vals else None}
    if pic.gcp and not pic.gcp.get("error"):
        answered = pic.chain is not None
        pic.gcp = gcppause.with_drift(pic.gcp, url, probe=lambda r, i: {**gcppause.PROBE("", i), "chain": answered},
                                      deep=lambda: gcppause.judge(m.data, gcpplace.read(m.data)))
    from . import installed as ins
    try:
        pin = ins.latest_pin()
        pic.latest = ({"version": pin["version"], "tag": pin["_tag"], "signed": pin["_signed"],
                       "signature": pin["_signature"]} if pin else None)
        pic.installed = ins.compare(ins.read(m.data), pin)
        from .upgrade import read_check
        pic.update_check = read_check(m.data)
    except Exception as e:  # noqa: BLE001 — a crafted pin or a broken file must never stop `where`
        pic.installed_error = str(e) if isinstance(e, ins.InstalledError) else f"{type(e).__name__}: {e}"
    for name in FOLDERS:
        pic.sizes[name] = folder_bytes(m.data / name)
    try:
        open_ = jn.open_move(m.data)
    except jn.JournalError as e:
        pic.move = {"move_id": "?", "direction": "?", "step": "?", "state": f"unreadable: {e}"}
    else:
        if open_ is not None:
            step = open_.next_step()
            pic.move = {"move_id": open_.move_id, "direction": open_.body.get("direction"),
                        "step": step, "state": open_.state(step) if step else "done",
                        "asking": open_.body["steps"][step].get("asking") if step else None}
    return pic


def _info(url: str, rpc: Callable):
    """`chain.info`, over the given rpc (so tests can answer for the node)."""
    from substrateinterface.utils.ss58 import ss58_encode

    from .chain import Info, _storage_key
    name = rpc(url, "system_chain", None)
    genesis = rpc(url, "chain_getBlockHash", [0])
    best = int(rpc(url, "chain_getHeader", None)["number"], 16)
    fin = rpc(url, "chain_getFinalizedHead", None)
    finalized = int(rpc(url, "chain_getHeader", [fin])["number"], 16)
    raw = rpc(url, "state_getStorage", [_storage_key("Sudo", "Key")])
    sudo = ss58_encode(bytes.fromhex(raw[2:])[:32], ss58_format=42) if raw else None
    peers = int(rpc(url, "system_health", None)["peers"])
    return Info(name=name, genesis=genesis, best=best, finalized=finalized, sudo=sudo, peers=peers)
