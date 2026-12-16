"""Everything the console reads from this machine, through ONE gate.

**The console never reads key material.** Every file it opens goes through `_open()`, which resolves the
real path (so a symlink can't smuggle a key in under an allowed name) and checks it against `ALLOWED`:
deployment records, the shelf's chain list, tap progress and staged tap records, the console's own watch
list, `inventory.md` files the person named, and the two PUBLIC address records sign-in needs (a vault
deployment's `active-identity.json` and a local arann's `founding.json`, F2.1), each projected to its
address and nothing else. Anything else raises `Refused`, so a key file, a keyring,
`access.json`, `identity.json` or a token is never opened, however a path reached the reader.
`tests/test_console.py` runs every page over a home full of decoy secrets and asserts none was opened.

Deployment records are PROJECTED field by field (`project_deployment`): some carry a `keys` block of key
paths, and the console never needs or shows it.

The local-node scan reads `ps` (process command lines), and keeps only the flags it understands
(`--base-path`, `--rpc-port`, pruning, `--chain`, `--name`). A node's argv can carry `--node-key`, so raw
command lines are never kept or rendered.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlsplit

RETIRED_MARKERS = (".abandoned-", ".superseded-")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_GENESIS = re.compile(r"^0x[0-9a-fA-F]{64}$")
#: An ss58 address: base58 (no 0, O, I, l), 46–48 characters for the 1-byte prefixes mnem chains use.
SS58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{46,48}$")


class Refused(Exception):
    """A path outside the console's read allowlist."""


@dataclass
class Paths:
    vault: str           # $MNEM_OPERATOR_VAULT, default ~/.mnem-vault
    archivist: str       # ~/.mnem-archivist (deployment folders; the console's own folder lives here)
    shelf: str           # $MNEM_SHELF_DIR, default ~/mnem-shelf
    arann: str = ""      # $ARANN_HOME, default the archivist folder: where arann keeps <dep>/arann/ (F5)

    def __post_init__(self):
        self.arann = self.arann or self.archivist

    @classmethod
    def from_env(cls, env: Optional[dict] = None) -> "Paths":
        env = os.environ if env is None else env
        home = os.path.expanduser("~")
        return cls(vault=env.get("MNEM_OPERATOR_VAULT") or os.path.join(home, ".mnem-vault"),
                   archivist=env.get("MNEM_ARCHIVIST_HOME") or os.path.join(home, ".mnem-archivist"),
                   shelf=env.get("MNEM_SHELF_DIR") or os.path.join(home, "mnem-shelf"),
                   arann=os.path.expanduser(env.get("ARANN_HOME") or "") or "")

    @property
    def watch_file(self) -> str:
        return os.path.join(self.archivist, "console", "chains.json")


@dataclass
class Reader:
    paths: Paths
    extra_allowed: set = field(default_factory=set)   # inventory.md paths named on the watch list
    opened: list = field(default_factory=list)        # every real path opened (tests read this)
    problems: list = field(default_factory=list)      # files skipped (refused / unreadable / malformed)

    def allowed_patterns(self) -> list[str]:
        p = self.paths
        r = os.path.realpath
        return [
            os.path.join(r(p.vault), "deployments", "*", "deployment.json"),
            os.path.join(r(p.archivist), "*", "deployment.json"),
            r(p.watch_file),
            # F2.1 sign-in: public addresses only, each projected to its address field (identities_here)
            os.path.join(r(p.vault), "deployments", "*", "active-identity.json"),
            os.path.join(r(p.arann), "*", "arann", "founding.json"),
            os.path.join(r(p.shelf), "chains.json"),
            os.path.join(r(p.shelf), "progress", "*.json"),
            os.path.join(r(p.shelf), "staged", "storage", "series", "*.yobj"),
            os.path.join(r(p.shelf), "staged", "storage", "taps", "*", "*.yobj"),
            os.path.join(r(p.shelf), "staged", "storage", "taps", "*", "*.progress.json"),
        ]

    def check(self, path: str) -> str:
        real = os.path.realpath(path)
        if real in {os.path.realpath(x) for x in self.extra_allowed} and os.path.basename(real) == "inventory.md":
            return real
        for pat in self.allowed_patterns():
            # fnmatch's `*` crosses "/", so also require the same depth as the pattern
            if fnmatch.fnmatchcase(real, pat) and real.count(os.sep) == pat.count(os.sep):
                return real
        raise Refused(path)

    def _open(self, path: str):
        real = self.check(path)
        self.opened.append(real)
        return open(real, encoding="utf-8")

    # A file the gate refuses, or one that can't be read, is treated as MISSING and noted: one odd
    # symlink or unreadable record must never take every page down (the gate still refused it).
    def json(self, path: str) -> Optional[dict]:
        try:
            with self._open(path) as f:
                return json.load(f)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except Refused:
            self.problems.append(f"refused (resolves outside what the console reads): {path}")
        except (OSError, ValueError, UnicodeDecodeError, RecursionError) as e:
            self.problems.append(f"unreadable ({type(e).__name__}): {path}")
        return None

    def text(self, path: str) -> Optional[str]:
        try:
            with self._open(path) as f:
                return f.read(2_000_000)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except Refused:
            self.problems.append(f"refused (resolves outside what the console reads): {path}")
        except (OSError, UnicodeDecodeError) as e:
            self.problems.append(f"unreadable ({type(e).__name__}): {path}")
        return None

    def listdir(self, d: str) -> list[str]:
        try:
            return sorted(os.listdir(d))
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return []


# ── deployments ───────────────────────────────────────────────────────────────────────────────────────

_CHAIN_STR = re.compile(r"^\s*(?P<name>[^—\s]+)\s*—\s*(?P<rpc>\S+)(?:.*?genesis\s+(?P<genesis>0x[0-9a-fA-F]{64}))?")


def _str(v) -> Optional[str]:
    return v if isinstance(v, str) and v else None


def project_deployment(raw: dict, *, folder: str, source: str) -> dict:
    """The fields the console shows from one deployment.json, and nothing else."""
    out = {"name": _str(raw.get("name")) or folder, "folder": folder, "source": source,
           "role": _str(raw.get("role")) or ("custodian" if raw.get("channels") is not None else None),
           "mode": _str(raw.get("mode")), "status": _str(raw.get("status")),
           "rpc": _str(raw.get("rpc")), "genesis": _str(raw.get("genesis")), "chain_name": None,
           "retired": any(m in folder for m in RETIRED_MARKERS)}
    ch = raw.get("chain")
    if isinstance(ch, dict):
        out["rpc"] = out["rpc"] or _str(ch.get("rpc"))
        out["genesis"] = out["genesis"] or _str(ch.get("genesis")) or _str(ch.get("genesis_hash"))
        out["chain_name"] = _str(ch.get("name"))
    elif isinstance(ch, str):
        m = _CHAIN_STR.match(ch)
        if m:
            out["chain_name"] = m.group("name")
            out["rpc"] = out["rpc"] or m.group("rpc")
            out["genesis"] = out["genesis"] or m.group("genesis")
    if out["genesis"] and not _GENESIS.match(out["genesis"]):
        out["genesis"] = None
    if out["genesis"]:
        out["genesis"] = out["genesis"].lower()
    if out["rpc"] and not _good_url(out["rpc"]):
        out["rpc"] = None
    return out


def _good_url(u: str) -> bool:
    try:
        parts = urlsplit(u)
        return parts.scheme in ("ws", "wss", "http", "https") and bool(parts.hostname) \
            and not (parts.username or parts.password)
    except ValueError:
        return False


def deployments(rd: Reader) -> list[dict]:
    out = []
    vdir = os.path.join(rd.paths.vault, "deployments")
    for name in rd.listdir(vdir):
        raw = rd.json(os.path.join(vdir, name, "deployment.json"))
        if isinstance(raw, dict):
            d = project_deployment(raw, folder=name, source="vault")
            d["role"] = d["role"] or "operator"
            out.append(d)
    for name in rd.listdir(rd.paths.archivist):
        if name == "console":
            continue
        raw = rd.json(os.path.join(rd.paths.archivist, name, "deployment.json"))
        if isinstance(raw, dict):
            out.append(project_deployment(raw, folder=name, source="archivist"))
    return out


# ── identities here: the public addresses that may sign in (F2.1) ──────────────────────────────────────

def _addr(v) -> Optional[str]:
    return v if isinstance(v, str) and SS58.match(v) else None


def identities_here(rd: Reader) -> list[dict]:
    """Every address this machine records as one of its own, with the chain it belongs to:

    - a vault deployment's ACTIVE identity (`deployments/<dep>/active-identity.json` → `address`), on the
      chain that deployment's `deployment.json` names;
    - a local arann's CUSTODIAN (`<archivist>/<dep>/arann/founding.json` → `custodian_addr`, `genesis`).

    Both files are projected to those fields alone. `founding.json` also names the keyring's path and the
    sudo address; neither leaves this function (sudo lives on paper or a Ledger and is never a sign-in)."""
    out = []
    vdir = os.path.join(rd.paths.vault, "deployments")
    for name in rd.listdir(vdir):
        rec = rd.json(os.path.join(vdir, name, "active-identity.json"))
        a = _addr(rec.get("address")) if isinstance(rec, dict) else None
        if not a:
            continue
        dep = rd.json(os.path.join(vdir, name, "deployment.json"))
        d = project_deployment(dep, folder=name, source="vault") if isinstance(dep, dict) else {}
        out.append({"address": a, "deployment": name, "from": "active identity",
                    "genesis": d.get("genesis"), "chain_name": d.get("chain_name") or d.get("name") or name,
                    "retired": any(m in name for m in RETIRED_MARKERS)})
    for name in rd.listdir(rd.paths.arann):            # the same home arann (and the Services page) uses
        if name in ("console", "_arann"):
            continue
        rec = rd.json(os.path.join(rd.paths.arann, name, "arann", "founding.json"))
        a = _addr(rec.get("custodian_addr")) if isinstance(rec, dict) else None
        if not a:
            continue
        g = _str(rec.get("genesis"))
        g = g.lower() if g and _GENESIS.match(g) else None
        out.append({"address": a, "deployment": name, "from": "arann founding", "genesis": g,
                    "chain_name": _str(rec.get("deployment")) if _NAME.match(str(rec.get("deployment") or "")) else name,
                    "retired": any(m in name for m in RETIRED_MARKERS)})
    return out


# ── the shelf (tapping) ───────────────────────────────────────────────────────────────────────────────

def shelf_chains(rd: Reader) -> dict:
    """{code: {name, genesis, deployment}} from the shelf's chains.json."""
    raw = rd.json(os.path.join(rd.paths.shelf, "chains.json")) or {}
    out = {}
    for code, v in raw.items() if isinstance(raw, dict) else ():
        if isinstance(v, dict):
            g = _str(v.get("genesis"))
            out[str(code)] = {"name": _str(v.get("name")), "deployment": _str(v.get("deployment")),
                              "genesis": g.lower() if g and _GENESIS.match(g) else None}
    return out


def shelf_series(rd: Reader) -> list[dict]:
    d = os.path.join(rd.paths.shelf, "staged", "storage", "series")
    out = []
    for name in rd.listdir(d):
        if name.endswith(".yobj"):
            raw = rd.json(os.path.join(d, name)) or {}
            sid = _str(raw.get("series_id"))
            if sid:
                out.append({"series_id": sid, "chain_code": _str(raw.get("chain_code")) or sid.split("-")[0],
                            "site": _str(raw.get("site"))})
    return out


def _nat(v) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _clean_tap(r) -> Optional[dict]:
    """A staged tap record reduced to what the frontier fold reads, or None if it is malformed."""
    if not isinstance(r, dict) or _nat(r.get("tap_seq")) is None or not _str(r.get("tap_id")):
        return None
    chans = [{"channel": c["channel"], "to_root": c["to_root"]} for c in (r.get("channels") or [])
             if isinstance(c, dict) and isinstance(c.get("channel"), (int, str)) and _str(c.get("to_root"))] \
        if isinstance(r.get("channels"), list) else []
    blocks = r.get("blocks") if isinstance(r.get("blocks"), dict) else None
    to_h = _nat(blocks.get("to_height")) if blocks else None
    to_hash = _str(blocks.get("to_hash")) if blocks else None
    if to_hash and not _GENESIS.match(to_hash):        # a block hash has the genesis hash's shape
        to_hash = None
    out_blocks = None
    if to_h is not None:
        out_blocks = {"to_height": to_h, **({"to_hash": to_hash.lower()} if to_hash else {})}
    return {"tap_id": r["tap_id"], "tap_seq": r["tap_seq"], "status": _str(r.get("status")),
            "finished_at": _str(r.get("finished_at")) or "", "channels": chans, "blocks": out_blocks}


def series_taps(rd: Reader, sid: str) -> tuple[list[dict], dict]:
    from ..tap_frontier import taps_dir
    d = taps_dir(rd.paths.shelf, sid)
    records, notes = [], {}
    for name in rd.listdir(d):
        path = os.path.join(d, name)
        if name.endswith(".progress.json"):
            n = rd.json(path)
            if isinstance(n, dict) and _str(n.get("tap_id")):
                notes[n["tap_id"]] = {"tap_id": n["tap_id"]}
        elif name.endswith(".yobj"):
            raw = rd.json(path)                  # unreadable / not JSON: rd.json already noted it
            r = _clean_tap(raw)
            if r:
                records.append(r)
            elif isinstance(raw, dict) and raw.get("ytype") in (None, "/ytypes/tap/"):
                rd.problems.append(f"malformed tap record skipped: {path}")
    return records, notes


_PROGRESS_FIELDS = ("tap_id", "series_id", "volume_id", "chain", "host", "status", "phase", "started_at",
                    "updated_at", "total", "done", "skipped", "error")


def tap_progress(rd: Reader) -> list[dict]:
    d = os.path.join(rd.paths.shelf, "progress")
    out = []
    for name in rd.listdir(d):
        if name.endswith(".json"):
            raw = rd.json(os.path.join(d, name))
            if isinstance(raw, dict) and _str(raw.get("tap_id")):
                p = {k: (raw.get(k) if isinstance(raw.get(k), str) else None) for k in _PROGRESS_FIELDS}
                for k in ("total", "done"):
                    v = raw.get(k) if isinstance(raw.get(k), dict) else {}
                    p[k] = {"objects": _nat(v.get("objects")), "bytes": _nat(v.get("bytes"))}
                p["skipped"] = _nat(raw.get("skipped"))
                out.append(p)
    return out


# ── the console's own watch list ──────────────────────────────────────────────────────────────────────

def watch_list(rd: Reader) -> list[dict]:
    raw = rd.json(rd.paths.watch_file) or {}
    out = []
    for c in raw.get("chains", []) if isinstance(raw, dict) else ():
        try:
            out.append(validate_watch_entry(c))
        except ValueError:
            continue
    return out


def validate_watch_entry(c: dict) -> dict:
    """A watch-list entry as stored, or ValueError naming what is wrong."""
    if not isinstance(c, dict):
        raise ValueError("entry is not an object")
    name = str(c.get("name") or "").strip()
    if not _NAME.match(name):
        raise ValueError("name: letters, digits, dot, dash, underscore (1–64)")
    rpcs = [str(u).strip() for u in (c.get("rpc") or []) if str(u).strip()]
    if not rpcs:
        raise ValueError("at least one RPC endpoint")
    for u in rpcs:
        parts = urlsplit(u)
        if parts.scheme not in ("ws", "wss", "http", "https") or not parts.hostname:
            raise ValueError(f"RPC {u!r}: ws://, wss://, http:// or https:// with a host")
        if parts.username or parts.password:
            raise ValueError("RPC endpoints may not carry credentials")
    genesis = str(c.get("genesis") or "").strip().lower() or None
    if genesis and not _GENESIS.match(genesis):
        raise ValueError("genesis: 0x followed by 64 hex digits")
    inv = str(c.get("inventory_md") or "").strip() or None
    if inv and (not os.path.isabs(inv) or os.path.basename(inv) != "inventory.md"):
        raise ValueError("inventory: an absolute path to a file named inventory.md")
    return {"name": name, "rpc": rpcs, "genesis": genesis, "inventory_md": inv}


def save_watch_list(paths: Paths, entries: list[dict]) -> None:
    """Atomic write of the console's own file (the ONE thing F1 writes)."""
    d = os.path.dirname(paths.watch_file)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".chains.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"chains": [validate_watch_entry(e) for e in entries]}, f, indent=2)
        os.replace(tmp, paths.watch_file)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


# ── inventory.md (nodes + interfaces; the key-custody table is never parsed) ──────────────────────────

def _table(lines: list[str]) -> list[dict]:
    rows = [ln for ln in lines if ln.strip().startswith("|")]
    if len(rows) < 2:
        return []
    cells = lambda ln: [c.strip() for c in ln.strip().strip("|").split("|")]  # noqa: E731
    head = [h.strip("`* ").lower() for h in cells(rows[0])]
    out = []
    for ln in rows[2:]:
        vals = cells(ln)
        out.append({h: (vals[i] if i < len(vals) else "") for i, h in enumerate(head) if h})
    return out


def parse_inventory(md: str) -> dict:
    """{nodes: [...], interfaces: [...], custody_rows: N} from an inventory.md. Sections are found by
    heading; a heading naming keys or custody is counted, never parsed into cells."""
    sections: list[tuple[str, list[str]]] = []
    for ln in md.splitlines():
        if ln.lstrip().startswith("#"):
            sections.append((ln.strip("# ").lower(), []))
        elif sections:
            sections[-1][1].append(ln)
    out = {"nodes": [], "interfaces": [], "custody_rows": 0}
    for title, body in sections:
        if "key" in title or "custody" in title or "secret" in title:
            out["custody_rows"] += max(0, sum(1 for ln in body if ln.strip().startswith("|")) - 2)
            continue
        if "node" in title and not out["nodes"]:
            out["nodes"] = _table(body)
        elif ("interface" in title or "network" in title) and not out["interfaces"]:
            out["interfaces"] = _table(body)
    return out


# ── local nodes (from `ps`, flags only) ───────────────────────────────────────────────────────────────

_NODE_BINS = ("metarium-node", "solochain-template-node", "mnemchain-node", "substrate")
_KEEP_FLAGS = {"--base-path": "base_path", "-d": "base_path", "--rpc-port": "rpc_port",
               "--state-pruning": "state_pruning", "--pruning": "state_pruning",
               "--blocks-pruning": "blocks_pruning", "--chain": "chain_spec", "--name": "name"}


def parse_node_command(cmd: str) -> Optional[dict]:
    argv = cmd.split()
    if not argv or not any(os.path.basename(argv[0]).startswith(b) for b in _NODE_BINS):
        return None
    if len(argv) > 1 and argv[1] in ("key", "build-spec", "export-blocks", "import-blocks", "purge-chain"):
        return None
    node = {"binary": os.path.basename(argv[0]), "validator": "--validator" in argv}
    for i, a in enumerate(argv):
        flag, eq, val = a.partition("=")
        if flag in _KEEP_FLAGS:
            v = val if eq else (argv[i + 1] if i + 1 < len(argv) else "")
            node[_KEEP_FLAGS[flag]] = v
    try:
        node["rpc_port"] = int(node.get("rpc_port") or 9944)
    except ValueError:
        node["rpc_port"] = 9944
    return node


def local_nodes(run: Callable[..., "subprocess.CompletedProcess"] = subprocess.run) -> list[dict]:
    try:
        r = run(["ps", "-axo", "command"], capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001
        return []
    return [n for n in (parse_node_command(ln.strip()) for ln in r.stdout.splitlines()) if n]
