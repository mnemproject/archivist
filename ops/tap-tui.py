#!/usr/bin/env python3
"""Live view of a chain tap — present status, chain status, and a progress bar to completion.

    ops/tap-tui.py                       # the most recent tap on this machine
    ops/tap-tui.py --tap IYK-S2-T0003    # a specific tap
    ops/tap-tui.py --relay https://…     # also probe the chain relay

READ-ONLY. It reads the tapper's progress file (`<shelf>/progress/<tap id>.json`), the tap's journal on
the disk and the disk's free space, and asks the chain's RPC for its head. It never writes anything,
so it is safe to start, stop and restart at any time: before, during or after a tap. Python stdlib
only (curses). Keys: q quit.
"""
from __future__ import annotations

import argparse
import curses
import json
import os
import sys
import threading
import time
import urllib.request
from collections import deque

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _svc in ("content", "physical"):
    sys.path.insert(0, os.path.join(_REPO, "services", _svc))

from physical import shelf as sh  # noqa: E402
from physical import tap_progress as tpg  # noqa: E402

PHASES = ["plan", "survey", "copy", "blocks", "verify", "stage", "done"]


def human(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def dur(s: float) -> str:
    if s is None or s != s or s < 0 or s > 10 * 86400:
        return "--:--:--"
    s = int(s)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


# ── data, gathered off the UI thread ─────────────────────────────────────────────────────────────────

class Watch:
    def __init__(self, tap: str | None, rpc: str | None, relay: str | None):
        self.tap, self.rpc, self.relay = tap, rpc, relay
        self._rpc_fixed = bool(rpc)                       # an --rpc given by hand is never re-chosen
        self.prog: dict | None = None
        self.prog_path: str | None = None
        self.disk: dict = {}
        self.chain: dict = {}
        self.relay_state: dict = {}
        self.journal = {"lines": 0, "mtime": None}
        self.samples: deque = deque(maxlen=120)        # (t, bytes, objects)
        self._lock = threading.Lock()                  # samples: appended by the reader, read by the UI
        self._stop = False

    def start(self):
        threading.Thread(target=self._fast, daemon=True).start()
        threading.Thread(target=self._slow, daemon=True).start()

    def stop(self):
        self._stop = True

    def _fast(self):
        while not self._stop:
            try:
                self._read_progress()
                self._read_disk()
            except Exception:  # noqa: BLE001 — a view never dies on a read
                pass
            time.sleep(0.5)

    def _slow(self):
        while not self._stop:
            for f in (self._read_chain, self._read_relay, self._read_journal):
                try:
                    f()
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(4)

    def _read_progress(self):
        path = tpg.progress_path(self.tap) if self.tap else tpg.latest_progress()
        if not path or not os.path.exists(path):
            return
        with open(path, encoding="utf-8") as f:
            self.prog = json.load(f)
        self.prog_path = path
        d = self.prog.get("done") or {}
        with self._lock:
            self.samples.append((time.monotonic(), d.get("bytes", 0), d.get("objects", 0)))

    def _read_disk(self):
        p = self.prog or {}
        mount = p.get("mount")
        if not mount:
            return
        info = {"mount": mount, "mounted": os.path.ismount(mount)}
        if info["mounted"]:
            st = os.statvfs(mount)
            info["total"] = st.f_frsize * st.f_blocks
            info["free"] = st.f_frsize * st.f_bavail
            try:
                m = sh.read_marker(mount) or {}
                info["label"] = m.get("volume_id")
                info["role"] = m.get("role")
            except Exception:  # noqa: BLE001
                pass
        self.disk = info

    def _read_journal(self):
        p = self.prog or {}
        mount, tid = p.get("mount"), p.get("tap_id")
        if not mount or not tid:
            return
        j = os.path.join(mount, "taps", f"{tid}.journal")
        if not os.path.exists(j):
            return
        n = 0
        with open(j, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                n += chunk.count(b"\n")
        self.journal = {"lines": n, "mtime": os.path.getmtime(j)}

    def _rpc(self, method, params=None):
        url = (self.rpc or "").replace("ws://", "http://").replace("wss://", "https://")
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=4) as r:
            return json.loads(r.read())["result"]

    def _read_chain(self):
        code = ((self.prog or {}).get("series_id") or "").split("-")[0]
        if self.prog and (not self.rpc or (code and code != getattr(self, "_rpc_code", code))) \
                and not self._rpc_fixed:
            self.rpc = _rpc_for(code)                    # re-chosen when the latest tap is another chain's
        self._rpc_code = code
        if not self.rpc:
            self.chain = {"ok": False, "why": "no rpc configured"}
            return
        t0 = time.monotonic()
        try:
            head = int(self._rpc("chain_getHeader")["number"], 16)
            fin_hash = self._rpc("chain_getFinalizedHead")
            fin = int(self._rpc("chain_getHeader", [fin_hash])["number"], 16)
            health = self._rpc("system_health")
            self.chain = {"ok": True, "head": head, "finalized": fin, "peers": health.get("peers"),
                          "syncing": health.get("isSyncing"), "ms": int((time.monotonic() - t0) * 1000)}
        except Exception as e:  # noqa: BLE001
            self.chain = {"ok": False, "why": type(e).__name__}

    def _read_relay(self):
        if not self.relay:
            self.relay_state = {"ok": None, "why": "not configured (--relay)"}
            return
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(self.relay, timeout=5) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        except Exception as e:  # noqa: BLE001
            self.relay_state = {"ok": False, "why": type(e).__name__}
            return
        self.relay_state = {"ok": code < 500, "code": code, "ms": int((time.monotonic() - t0) * 1000)}

    def rate(self):
        """(bytes/s, objects/s) over the last ~30 s of samples."""
        with self._lock:
            snap = list(self.samples)
        s = [x for x in snap if x[0] >= time.monotonic() - 30]
        if len(s) < 2 or s[-1][0] == s[0][0]:
            return 0.0, 0.0
        dt = s[-1][0] - s[0][0]
        return (s[-1][1] - s[0][1]) / dt, (s[-1][2] - s[0][2]) / dt


# ── drawing ──────────────────────────────────────────────────────────────────────────────────────────

C_TITLE, C_LABEL, C_VALUE, C_WARN, C_BAD, C_DIM, C_BAR1, C_BAR2, C_BAR3 = range(1, 10)


def init_colors():
    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    curses.init_pair(C_TITLE, curses.COLOR_MAGENTA, bg)
    curses.init_pair(C_LABEL, curses.COLOR_CYAN, bg)
    curses.init_pair(C_VALUE, curses.COLOR_GREEN, bg)
    curses.init_pair(C_WARN, curses.COLOR_YELLOW, bg)
    curses.init_pair(C_BAD, curses.COLOR_RED, bg)
    curses.init_pair(C_DIM, curses.COLOR_BLUE, bg)
    curses.init_pair(C_BAR1, curses.COLOR_MAGENTA, bg)
    curses.init_pair(C_BAR2, curses.COLOR_CYAN, bg)
    curses.init_pair(C_BAR3, curses.COLOR_GREEN, bg)


def put(win, y, x, text, attr=0):
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    try:
        win.addnstr(y, x, text, max(0, w - x - 1), attr)
    except curses.error:
        pass


_BOXW: dict = {}          # x of a box's values → the room they have (set by draw, read by kv)


def kv(win, y, x, label, value, vattr=None, lw=14, maxw=None):
    maxw = maxw or _BOXW.get(x)
    put(win, y, x, f"{label:<{lw}}", curses.color_pair(C_LABEL))
    text = str(value)
    if maxw is not None and len(text) > maxw - lw:
        text = text[: max(0, maxw - lw - 1)] + "…"
    put(win, y, x + lw, text, vattr if vattr is not None else curses.color_pair(C_VALUE) | curses.A_BOLD)


def box(win, y, x, h, w, title):
    a = curses.color_pair(C_TITLE)
    put(win, y, x, "╔" + "═" * (w - 2) + "╗", a)
    for i in range(1, h - 1):
        put(win, y + i, x, "║", a)
        put(win, y + i, x + w - 1, "║", a)
    put(win, y + h - 1, x, "╚" + "═" * (w - 2) + "╝", a)
    put(win, y, x + 2, f"[ {title} ]", a | curses.A_BOLD)


def bar(win, y, x, width, frac, phase_done):
    frac = 1.0 if phase_done else max(0.0, min(frac, 0.999))
    fill = int(round(frac * width))
    pairs = (C_BAR1, C_BAR2, C_BAR3)
    for i in range(width):
        if i < fill:
            p = pairs[min(2, i * 3 // max(1, width))]
            put(win, y, x + i, "█", curses.color_pair(p) | curses.A_BOLD)
        else:
            put(win, y, x + i, "░", curses.color_pair(C_DIM))


def draw(win, w: Watch, tick: int):
    win.erase()
    H, W = win.getmaxyx()
    p = w.prog or {}
    title = f"▓▒░  {str(p.get('chain') or 'mnem').upper()} // TAP UPLINK  ░▒▓"
    put(win, 0, max(0, (W - len(title)) // 2), title, curses.color_pair(C_TITLE) | curses.A_BOLD)
    if not p:
        put(win, 2, 2, "waiting for a tap… (no progress file yet under ~/mnem-shelf/progress/)",
            curses.color_pair(C_WARN))
        put(win, H - 1, 2, "q quit", curses.color_pair(C_DIM))
        win.noutrefresh()
        return

    status, phase = p.get("status", "?"), p.get("phase", "?")
    st_attr = curses.color_pair({"running": C_VALUE, "complete": C_VALUE, "partial": C_WARN}.get(status, C_BAD))
    blink = "●" if tick % 2 or status != "running" else "○"
    put(win, 1, 2, f"{blink} {status.upper()}", st_attr | curses.A_BOLD)
    put(win, 1, 14, "  ".join((f"[{ph.upper()}]" if ph == phase else ph) for ph in PHASES),
        curses.color_pair(C_LABEL))

    half = max(30, (W - 3) // 2)
    _BOXW[3] = half - 4
    # present status
    box(win, 3, 1, 9, half, "PRESENT STATUS")
    d = w.disk
    kv(win, 4, 3, "volume", f"{p.get('volume_id')}  ({p.get('series_id')})")
    if d.get("mounted"):
        used = d["total"] - d["free"]
        kv(win, 5, 3, "disk", f"mounted · {human(used)} used / {human(d['total'])} · {human(d['free'])} free")
    else:
        kv(win, 5, 3, "disk", "locked / not mounted", curses.color_pair(C_WARN) | curses.A_BOLD)
    kv(win, 6, 3, "mount", d.get("mount") or p.get("mount"))
    kv(win, 7, 3, "tap", f"{p.get('tap_id')}  on {p.get('host')}")
    ch = p.get("channel") or {}
    kv(win, 8, 3, "channel", f"ch{ch.get('channel')}  ({ch.get('index')}/{ch.get('count')})" if ch else "—")
    jm = w.journal.get("mtime")
    kv(win, 9, 3, "checkpoints", f"{p.get('checkpoints', 0)} this run · journal {w.journal.get('lines', 0)} rows"
       + (f" · {int(time.time() - jm)}s ago" if jm else ""))
    kv(win, 10, 3, "skipped", p.get("skipped", 0),
       curses.color_pair(C_WARN if p.get("skipped") else C_VALUE) | curses.A_BOLD)

    # chain status
    cx = 1 + half + 1
    cw = max(30, W - cx - 1)
    _BOXW[cx + 2] = cw - 4
    box(win, 3, cx, 9, cw, "CHAIN STATUS")
    c = w.chain
    plan = p.get("plan") or {}
    fin_at_plan = (plan.get("finalized") or [None])[0]
    if c.get("ok"):
        kv(win, 4, cx + 2, "head", f"#{c['head']:,}")
        kv(win, 5, cx + 2, "finalized", f"#{c['finalized']:,}  (lag {c['head'] - c['finalized']})")
        kv(win, 6, cx + 2, "rpc", f"ok · {c['ms']} ms · {c.get('peers')} peer(s)"
           + (" · SYNCING" if c.get("syncing") else ""))
    else:
        kv(win, 4, cx + 2, "head", "—")
        kv(win, 5, cx + 2, "finalized", "—")
        kv(win, 6, cx + 2, "rpc", f"DOWN ({c.get('why', '…')})", curses.color_pair(C_BAD) | curses.A_BOLD)
    frm = plan.get("blocks_from")
    kv(win, 7, cx + 2, "blocks", f"#{frm if frm is not None else '?'} → #{fin_at_plan if fin_at_plan else '?'}"
       " (tapped → target)")
    tapped = len(plan.get("channels") or [])
    if plan.get("on_chain"):
        # the chain's own channel count, and how many of them carry a root (only those have content)
        cov = plan.get("coverage") or ""
        with_root = cov.split("with a root: ")[1].split(" ")[0] if "with a root: " in cov else "?"
        kv(win, 8, cx + 2, "channels", f"{plan['on_chain']} on chain · {with_root} with a root · {tapped} tapped")
    else:
        kv(win, 8, cx + 2, "roots moved", f"{tapped} channel(s)")
    r = w.relay_state
    if r.get("ok") is None:
        kv(win, 9, cx + 2, "relay", r.get("why", "—"), curses.color_pair(C_DIM))
    elif r.get("ok"):
        kv(win, 9, cx + 2, "relay", f"ok · HTTP {r['code']} · {r['ms']} ms")
    else:
        kv(win, 9, cx + 2, "relay", f"DOWN ({r.get('why') or r.get('code')})", curses.color_pair(C_BAD) | curses.A_BOLD)

    # progress
    tot, done = p.get("total") or {}, p.get("done") or {}
    tb, tobj = tot.get("bytes") or 0, tot.get("objects") or 0
    db, dobj = done.get("bytes") or 0, done.get("objects") or 0
    frac = (db / tb) if tb else ((dobj / tobj) if tobj else 0.0)
    finished = status == "complete"
    box(win, 13, 1, 7, W - 2, "PROGRESS TO COMPLETION")
    bw = max(10, W - 16)
    bar(win, 15, 3, bw, frac, finished)
    pct = 100.0 if finished else min(99.9, frac * 100)
    put(win, 15, 4 + bw, f"{pct:5.1f}%", curses.color_pair(C_TITLE) | curses.A_BOLD)
    bps, ops = w.rate()
    # ETA from a BLEND of the two fractions: a run of tiny files keeps the byte rate low (bytes-only ETA
    # explodes), a run of big media keeps the object rate low; their average tracks real progress.
    fb = (db / tb) if tb else None
    fo = (dobj / tobj) if tobj else None
    fr = [f for f in (fb, fo) if f is not None]
    blend = sum(fr) / len(fr) if fr else 0.0
    rb = (bps / tb) if tb else None
    ro = (ops / tobj) if tobj else None
    rr = [r for r in (rb, ro) if r is not None]
    speed = sum(rr) / len(rr) if rr else 0.0          # blended fraction per second
    eta = 0 if finished else ((1 - min(blend, 1.0)) / speed if speed > 0 else None)
    put(win, 16, 3, f"bytes {human(db)} / {human(tb)}   objects {dobj:,} / {tobj:,}"
        f"   written {done.get('written', 0):,} · reused {done.get('reused', 0):,}",
        curses.color_pair(C_VALUE))
    walking = ""
    if p.get("walked"):
        walking = f"     walked {p.get('walked', 0):,} yObj(s) (tree walk)"
    put(win, 17, 3, f"rate {human(bps)}/s · {ops:.1f} obj/s     ETA {dur(eta)}{walking}",
        curses.color_pair(C_LABEL) | curses.A_BOLD)
    if p.get("error"):
        put(win, 18, 3, f"error: {p['error']}"[: W - 6], curses.color_pair(C_BAD) | curses.A_BOLD)

    # log tail
    top = 20
    put(win, top, 2, "── LOG " + "─" * max(0, W - 10), curses.color_pair(C_TITLE))
    lines = p.get("log") or []
    room = max(0, H - top - 3)
    for i, line in enumerate(lines[-room:]):
        put(win, top + 1 + i, 3, line, curses.color_pair(C_DIM if i < len(lines[-room:]) - 1 else C_VALUE))
    put(win, H - 1, 2, f"q quit · read-only · {w.prog_path}", curses.color_pair(C_DIM))
    win.noutrefresh()


def _rpc_for(code: str):
    """The tapped chain's configured rpc (`ops/shelf.py access <CODE>`), by the series' chain code."""
    try:
        with open(os.path.join(sh.shelf_dir(), "access.json"), encoding="utf-8") as f:
            return (json.load(f).get(code) or {}).get("rpc")
    except Exception:  # noqa: BLE001
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--tap", help="tap id, e.g. IYK-S2-T0003 (default: the most recent)")
    ap.add_argument("--rpc", help="chain RPC (default: the chain's configured rpc)")
    ap.add_argument("--relay", default=os.getenv("MNEM_RELAY_URL"), help="a chain relay URL to probe")
    a = ap.parse_args(argv)
    rpc = a.rpc                                        # else: the tapped chain's own rpc, once known
    w = Watch(a.tap, rpc, a.relay)
    w.start()

    def run(scr):
        curses.curs_set(0)
        init_colors()
        scr.nodelay(True)
        tick = 0
        while True:
            try:
                draw(scr, w, tick)
                curses.doupdate()
            except curses.error:
                pass                                   # e.g. a terminal resized mid-draw
            except Exception:  # noqa: BLE001 — one bad frame never kills the view; the next one redraws
                pass
            k = scr.getch()
            if k in (ord("q"), ord("Q"), 27):
                return
            time.sleep(0.25)
            tick += 1
    try:
        curses.wrapper(run)
    except KeyboardInterrupt:
        pass
    finally:
        w.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
