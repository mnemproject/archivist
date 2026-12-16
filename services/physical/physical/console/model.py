"""The console's picture of this machine: chains, nodes, backups. One `snapshot()`; every page and
`ops/console.py snapshot --json` render the same dict.

A chain is its GENESIS HASH. Deployments, shelf chain codes and watch-list entries that name the same
genesis are one chain; an entry with no genesis is keyed by name until a node tells us its genesis.
"""
from __future__ import annotations

import socket
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit
from typing import Callable, Optional

from .. import chain_health
from ..tap_frontier import fold
from . import rpc as rpcmod
from . import sources as src

BLOCK_SECONDS = 6            # Metarium chains author a block every 6 s
CACHE_SECONDS = 10           # one reading per endpoint per 10 s, however many pages ask
ADVANCE_WINDOW = 30          # a reading at least this old is the "earlier head" for the advance check
RUNNING_FRESH_SECONDS = 120  # a running tap whose progress file is older than this is "stalled"
SHELF_WATCHER_LABEL = "net.mnem.shelf"


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


class Prober:
    """Cached, parallel node readings, with a short history per endpoint for the advance check.

    A page never waits longer than PAGE_WAIT for readings. Each endpoint has at most ONE probe in flight:
    a page that arrives while one is still running gets the last reading (or "still reading") instead of
    starting another, so a slow node can't pile up threads however often the page reloads."""

    def __init__(self, probe: Callable[[str], dict] = rpcmod.probe, clock: Callable[[], float] = _now,
                 page_wait: float = rpcmod.PROBE_BUDGET + 1):
        self._probe, self._clock, self.page_wait = probe, clock, page_wait
        self._lock = threading.Lock()
        self._latest: dict[str, dict] = {}
        self._history: dict[str, list[tuple[float, int]]] = {}
        self._inflight: dict[str, tuple[threading.Event, float]] = {}   # url -> (done, started, monotonic)

    def _read(self, url: str) -> dict:
        if rpcmod.is_private_endpoint(url):
            return {"url": url, "ok": False, "unreachable": True,
                    "error": "private network address, not reachable from this machine"}
        try:
            r = dict(self._probe(url))
        except Exception as e:  # noqa: BLE001 — a probe bug is a reading, never a 500
            r = {"url": url, "ok": False, "error": f"probe failed ({type(e).__name__})"}
        r["read_at"] = self._clock()
        return r

    def _run(self, url: str, done: threading.Event) -> None:
        try:
            r = self._read(url)
            with self._lock:
                self._latest[url] = r
                if r.get("ok") and r.get("best") is not None:
                    h = self._history.setdefault(url, [])
                    h.append((r["read_at"], r["best"]))
                    del h[:-20]
        finally:
            with self._lock:
                self._inflight.pop(url, None)
            done.set()

    def read_many(self, urls: list[str], *, refresh: bool = False) -> dict[str, dict]:
        now = self._clock()
        waits: list[threading.Event] = []
        with self._lock:
            for u in dict.fromkeys(urls):
                if u in self._inflight:
                    ev, started = self._inflight[u]
                    # a probe already past its budget is stuck below the deadline checks (a node that
                    # trickles headers or a TLS handshake): later pages don't wait on it at all
                    if time.monotonic() - started < rpcmod.PROBE_BUDGET:
                        waits.append(ev)
                    continue
                fresh = u in self._latest and now - self._latest[u].get("read_at", 0) < CACHE_SECONDS
                if refresh or not fresh:
                    ev = threading.Event()
                    self._inflight[u] = (ev, time.monotonic())
                    waits.append(ev)
                    threading.Thread(target=self._run, args=(u, ev), daemon=True,
                                     name=f"probe {u[:40]}").start()
        deadline = time.monotonic() + self.page_wait
        for ev in waits:
            ev.wait(max(0.0, deadline - time.monotonic()))
        with self._lock:
            out = {}
            for u in urls:
                if u in self._latest:
                    out[u] = dict(self._latest[u])
                elif u in self._inflight:
                    out[u] = {"url": u, "ok": False, "error": "still reading (slow node)"}
            return out

    def earlier_head(self, url: str, read_at: float) -> Optional[int]:
        """The newest head read at least ADVANCE_WINDOW before `read_at` (None if there is none)."""
        with self._lock:
            older = [b for t, b in self._history.get(url, []) if read_at - t >= ADVANCE_WINDOW]
        return older[-1] if older else None


def _judge(prober: Prober, reading: dict) -> tuple[str, str]:
    if reading.get("unreachable"):
        return chain_health.UNKNOWN, reading["error"]
    if not reading.get("ok"):
        return chain_health.DOWN, reading.get("error") or "no answer"
    host = (urlsplit(reading.get("url") or "").hostname or "").lower()
    return chain_health.verdict(peers=reading.get("peers", 0), syncing=reading.get("syncing", False),
                                head=reading.get("best"),
                                prev_head=prober.earlier_head(reading["url"], reading.get("read_at", 0)),
                                solo=host in ("127.0.0.1", "localhost", "::1"))


def _chain_key(genesis: Optional[str], name: str) -> str:
    return genesis or f"name:{name}"


def snapshot(paths: src.Paths, prober: Prober, *, refresh: bool = False,
             units: Optional[Callable[[], dict]] = None,
             nodes_ps: Callable[[], list] = src.local_nodes,
             clock: Callable[[], float] = _now, show_retired: bool = False) -> dict:
    rd = src.Reader(paths)
    from .services import local_deployments
    arann_here = set(local_deployments(paths.arann))       # names only; no file is read
    watch = src.watch_list(rd)
    rd.extra_allowed = {w["inventory_md"] for w in watch if w.get("inventory_md")}
    deps = src.deployments(rd)
    codes = src.shelf_chains(rd)
    series = src.shelf_series(rd)
    progress = src.tap_progress(rd)

    chains: dict[str, dict] = {}

    def chain_for(genesis: Optional[str], name: str) -> dict:
        key = _chain_key(genesis, name)
        if key not in chains:
            chains[key] = {"key": key, "genesis": genesis, "name": None, "names": [], "codes": [],
                           "rpcs": [], "deployments": [], "watched": False, "watch_names": [], "inventory_md": None,
                           "roles_here": [], "series": [], "local_nodes": [], "identities_here": []}
        return chains[key]

    def add_name(c: dict, n: Optional[str], rank: int) -> None:
        """Keep every name seen; show the best-ranked one (3 = the shelf, a watch entry or a custodian's
        own chain name; 2 = a vault deployment folder; 1 = an archivist deployment folder)."""
        if not n:
            return
        if n not in c["names"]:
            c["names"].append(n)
        if rank > c.get("_rank", 0):
            c["name"], c["_rank"] = n, rank

    for code, info in codes.items():
        c = chain_for(info["genesis"], info["name"] or code)
        c["codes"].append(code)
        add_name(c, info["name"], 3)
    for w in watch:
        c = chain_for(w["genesis"], w["name"])
        c["watched"] = True
        c["watch_names"].append(w["name"])           # the forget form posts THESE, never the display name
        c["inventory_md"] = w.get("inventory_md")
        add_name(c, w["name"], 3)
        c["rpcs"] += [u for u in w["rpc"] if u not in c["rpcs"]]
    for d in deps:
        if d["retired"] and not show_retired:
            continue
        c = chain_for(d["genesis"], d["chain_name"] or d["name"])
        add_name(c, d["chain_name"], 3)
        add_name(c, d["name"], 2 if d["source"] == "vault" else 1)
        c["deployments"].append({k: d[k] for k in ("name", "folder", "source", "role", "mode", "status", "retired")})
        if d["rpc"] and d["rpc"] not in c["rpcs"]:
            c["rpcs"].append(d["rpc"])

    # the public addresses this machine holds for each chain (F2.1): who may sign in to act on it
    for i in src.identities_here(rd):
        if i["retired"] and not show_retired:
            continue
        c = chain_for(i["genesis"], i["chain_name"])
        add_name(c, i["chain_name"], 1)
        entry = {k: i[k] for k in ("address", "deployment", "from")}
        if entry not in c["identities_here"]:
            c["identities_here"].append(entry)

    # local nodes: their own RPC tells us which chain they belong to
    local = nodes_ps()
    local_urls = [f"ws://127.0.0.1:{n['rpc_port']}" for n in local]
    readings = prober.read_many([u for c in chains.values() for u in c["rpcs"]] + local_urls, refresh=refresh)
    for n, u in zip(local, local_urls):
        g = (readings.get(u) or {}).get("genesis")
        c = chain_for(g, n.get("name") or f"local:{n['rpc_port']}")
        n = dict(n, rpc=u)
        c["local_nodes"].append(n)
        archive = (n.get("state_pruning") or "").lower() == "archive"
        role = "archive node" if archive else "full node"
        if n.get("validator"):
            role = "validator + " + role
        if role not in c["roles_here"]:
            c["roles_here"].append(role)
        if u not in c["rpcs"]:
            c["rpcs"].append(u)

    # A chain known only by name takes its genesis from its nodes once every node that answered agrees on
    # one, and then joins the row that genesis already has. Nothing is adopted from a node that disagrees.
    alias: dict[str, str] = {}
    for key in [k for k in chains if k.startswith("name:")]:
        c = chains[key]
        seen = {readings[u]["genesis"] for u in c["rpcs"]
                if (readings.get(u) or {}).get("ok") and readings[u].get("genesis")}
        if len(seen) != 1:
            continue
        g = seen.pop()
        alias[key] = g
        del chains[key]
        if g in chains:
            _merge(chains[g], c)
        else:
            c["key"], c["genesis_seen"] = g, g
            chains[g] = c

    # series → chain by shelf code
    code_to_key = {code: _chain_key(info["genesis"], info["name"] or code) for code, info in codes.items()}
    code_to_key = {code: alias.get(k, k) for code, k in code_to_key.items()}
    unit_map = (units() if units else {}) or {}
    watcher = unit_map.get(SHELF_WATCHER_LABEL)
    now = clock()
    backups = []
    for s in series:
        records, notes = src.series_taps(rd, s["series_id"])
        fr = fold(records, notes)
        key = code_to_key.get(s["chain_code"])
        c = chains.get(key) if key else None
        running = None
        last_progress = None
        for p in progress:
            if p.get("series_id") != s["series_id"]:
                continue
            if last_progress is None or (p.get("updated_at") or "") > (last_progress.get("updated_at") or ""):
                last_progress = p
        if last_progress and last_progress.get("status") == "running":
            age = now - (_parse_iso(last_progress.get("updated_at")) or 0)
            running = {"tap_id": last_progress["tap_id"], "phase": last_progress.get("phase"),
                       "stalled": age > RUNNING_FRESH_SECONDS, "age_s": int(age),
                       "done": last_progress.get("done"), "total": last_progress.get("total"),
                       "host": last_progress.get("host")}
        b = {"series_id": s["series_id"], "chain_code": s["chain_code"], "site": s["site"],
             "chain_key": key, "chain_name": c["name"] if c else None,
             "blocks_to": fr.blocks_to or None, "blocks_to_hash": fr.blocks_to_hash or None, "last_tap": (f"{s['series_id']}-T{fr.last_seq:04d}"
                                                             if fr.last_seq else None),
             "last_finished_at": fr.last_finished_at or None, "channels": len(fr.roots),
             "partial": sorted(fr.progress), "running": running,
             "watcher": "loaded" if watcher else "not loaded"}
        backups.append(b)
        if c is not None:
            c["series"].append(s["series_id"])
            if "backup machine" not in c["roles_here"]:
                c["roles_here"].append("backup machine")

    # judge each chain from its best reading; flag endpoints that answer a different chain
    for c in chains.values():
        c.pop("_rank", None)
        c["name"] = c["name"] or (c["names"][0] if c["names"] else c["key"][:12])
        eps = []
        for u in c["rpcs"]:
            r = readings.get(u) or {"url": u, "ok": False, "error": "not read"}
            status, detail = _judge(prober, r)
            mismatch = bool(c["genesis"] and r.get("genesis") and r["genesis"] != c["genesis"])
            if mismatch:
                status, detail = chain_health.DOWN, f"answers a different chain (genesis {r['genesis'][:10]}…)"
            eps.append({"url": u, "status": status, "detail": detail, "mismatch": mismatch,
                        **{k: r.get(k) for k in ("best", "finalized", "peers", "syncing", "chain",
                                                 "spec_name", "spec_version", "genesis")},
                        "read_at": _iso(r["read_at"]) if r.get("read_at") else None,
                        "age_s": int(max(0, now - r["read_at"])) if r.get("read_at") else None})
        c["endpoints"] = eps
        good = [e for e in eps if e["status"] in (chain_health.UP, chain_health.DEGRADED) and not e["mismatch"]]
        best = max(good, key=lambda e: e["best"] or 0) if good else None
        if best:
            c["status"], c["detail"] = best["status"], best["detail"]
            c.update({k: best[k] for k in ("best", "finalized", "peers", "spec_name", "spec_version")})
            if not c["genesis"] and best.get("genesis"):
                c["genesis_seen"] = best["genesis"]
        else:
            unreachable = eps and all(e["status"] == chain_health.UNKNOWN for e in eps)
            c["status"] = chain_health.UNKNOWN if (unreachable or not eps) else chain_health.DOWN
            c["detail"] = (eps[0]["detail"] if eps else "no RPC endpoint on record")
            c.update({"best": None, "finalized": None, "peers": None, "spec_name": None, "spec_version": None})
        c["finality_lag"] = (c["best"] - c["finalized"]) if (c["best"] is not None and c["finalized"] is not None) else None
        for d in c["deployments"]:
            r = "custodian" if d["role"] == "custodian" else "operator"
            if r not in c["roles_here"]:
                c["roles_here"].append(r)
        if not c["roles_here"]:
            c["roles_here"] = ["watch"]
        # RUN HERE: a node of it runs on this machine, or arann keeps a deployment of it here (founded, or
        # by name). Everything else is a chain this machine only watches (the Watching page).
        c["local"] = bool(c["local_nodes"]) or any(i.get("from") == "arann founding" for i in c["identities_here"]) \
            or bool(set(c["names"]) & arann_here)
        c["nodes"] = _nodes_for(rd, c)

    # a tap progress file written by THIS machine also makes it a backup machine for that chain
    me = socket.gethostname()
    for p in progress:
        code = (p.get("series_id") or "").split("-")[0]
        c = chains.get(code_to_key.get(code, ""))
        if c is not None and p.get("host") == me and "backup machine" not in c["roles_here"]:
            c["roles_here"].append("backup machine")

    for b in backups:
        c = chains.get(b["chain_key"]) if b["chain_key"] else None
        fin = c.get("finalized") if c else None
        b["chain_finalized"] = fin
        b["lag_blocks"] = (fin - b["blocks_to"]) if (fin is not None and b["blocks_to"]) else None
        b["headline"] = backup_headline(b, now)

    ordered = sorted(chains.values(), key=lambda c: (c["status"] != chain_health.UP, c["name"].lower()))
    return {"machine": socket.gethostname().split(".")[0], "read_at": _iso(now),
            "chains": ordered, "backups": backups, "problems": list(dict.fromkeys(rd.problems)),
            "units": {k: v for k, v in unit_map.items()}}


def _merge(into: dict, c: dict) -> None:
    """Fold a name-keyed chain row into the genesis-keyed row its nodes proved it to be."""
    for n in c["names"]:
        if n not in into["names"]:
            into["names"].append(n)
    if c.get("_rank", 0) > into.get("_rank", 0):
        into["name"], into["_rank"] = c["name"], c["_rank"]
    for k in ("codes", "rpcs", "roles_here", "series", "watch_names"):
        into[k] += [x for x in c[k] if x not in into[k]]
    into["deployments"] += c["deployments"]
    into["identities_here"] += [x for x in c["identities_here"] if x not in into["identities_here"]]
    into["local_nodes"] += c["local_nodes"]
    into["watched"] = into["watched"] or c["watched"]
    into["inventory_md"] = into["inventory_md"] or c["inventory_md"]


def _nodes_for(rd: src.Reader, c: dict) -> list[dict]:
    """Inventory rows (if an inventory.md is on record) + every endpoint read + every local node."""
    nodes = []
    inv = None
    if c.get("inventory_md"):
        md = rd.text(c["inventory_md"])
        inv = src.parse_inventory(md) if md else None
    c["inventory"] = ({"path": c["inventory_md"], "found": inv is not None,
                       "custody_rows": inv["custody_rows"] if inv else 0,
                       "interfaces": inv["interfaces"] if inv else []} if c.get("inventory_md") else None)
    for row in (inv or {}).get("nodes", []):
        nodes.append({"chain": c["name"], "chain_key": c["key"], "kind": "inventory",
                      "name": row.get("name", ""), "role": row.get("role", ""),
                      "where": row.get("zone", "") or row.get("machine", ""),
                      "rpc": row.get("rpc exposure", "") or row.get("rpc", ""),
                      "status": row.get("status", ""), "height": None})
    for e in c["endpoints"]:
        nodes.append({"chain": c["name"], "chain_key": c["key"], "kind": "endpoint", "name": e["url"],
                      "role": "local" if e["url"].startswith("ws://127.0.0.1:") else "rpc",
                      "where": "this machine" if e["url"].startswith("ws://127.0.0.1:") else "remote",
                      "rpc": e["url"], "status": e["status"], "height": e["best"], "detail": e["detail"]})
    for n in c["local_nodes"]:
        nodes.append({"chain": c["name"], "chain_key": c["key"], "kind": "local process",
                      "name": n.get("name") or n["binary"],
                      "role": ("validator, " if n.get("validator") else "") +
                              ("archive" if (n.get("state_pruning") or "").lower() == "archive" else "pruned"),
                      "where": n.get("base_path") or "(default base path)", "rpc": n["rpc"],
                      "status": "", "height": None})
    return nodes


def _ago(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 90:
        return f"{s} s"
    if s < 5400:
        return f"{s // 60} min"
    if s < 172800:
        return f"{s // 3600} h"
    return f"{s // 86400} days"


def backup_headline(b: dict, now: float) -> str:
    """The sentence the Backups page leads with, for one series. Honest about what runs: the shelf
    watcher (net.mnem.shelf) notices a disk being connected; it does not tap by itself."""
    lag = (f"{b['lag_blocks']:,} blocks behind" if b["lag_blocks"] is not None
           else "lag unknown (chain not read)")
    r = b.get("running")
    if r and not r["stalled"]:
        return f"Tapping now: {r['tap_id']} ({r['phase']}), {lag}"
    if r and r["stalled"]:
        return f"Tap stalled: {r['tap_id']} last moved {_ago(r['age_s'])} ago, {lag}"
    fin = _parse_iso(b.get("last_finished_at"))
    if not fin:
        return "Not backed up yet: no complete tap on this series"
    how = "watching for disks" if b["watcher"] == "loaded" else "by hand"
    return f"Backing up {how}: last tap {_ago(now - fin)} ago, {lag}"
