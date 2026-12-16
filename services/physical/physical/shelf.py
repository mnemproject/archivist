"""Chain tapping, T2 — registering a disk onto the shelf (docs/chain-tapping-plan.md §3, §7, §10b, §11).

Registering a disk = choose its chain and series → the next volume ID → encrypt + format it
(`physical.shelf_format`, the only destructive part) → write the self-describing skeleton (marker,
README, genesis, empty store/taps/manifests) → stage the series + volume records → print its label.

This module is the NON-destructive half:

- **chain config** — one row per chain (`chains.json` in the shelf dir): code, name, genesis,
  inventory channel name, deployment. Permalinks are `https://<name>.local/<inventory channel>/…`.
  A disk is matched to its chain by GENESIS, never by guess (§10).
- **staging** — the series and volume records this machine has registered, as JSON under
  `<shelf dir>/staged/…` at the same paths they take in the inventory book. Filing them into the book
  is a chain write: it waits for the custodian's word and is not done here.
- **the volume skeleton** — `MNEM-VOLUME.json`, `README.txt`, `chain/chainspec-raw.json`, and the empty
  `store/`, `taps/`, `manifests/`, `chain/blocks/` folders. Written only onto an EMPTY filesystem.
- **the series passphrase** (D13: one per series) — minted once through the key vault
  (`content.vault.deposit`, create-only, 0600). It is NEVER written to a disk, a record, the staging dir
  or stdout; `reveal_passphrase` only answers a real terminal, for copying onto paper.

The shelf dir holds no keys. It is `$MNEM_SHELF_DIR`, default `~/mnem-shelf`.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from content import tapping as t
from content.keyring import atomic_write_bytes

SHELF_ENV = "MNEM_SHELF_DIR"
DEFAULT_SHELF = "~/mnem-shelf"
CHAINS_FILE = "chains.json"
STAGED_DIR = "staged"

MARKER_NAME = "MNEM-VOLUME.json"
README_NAME = "README.txt"
MARKER_FORMAT = "mnem-volume/1"
LAYOUT_DIRS = ("store", "taps", "manifests", "chain", "chain/blocks")

#: What a freshly formatted filesystem may already contain, per OS. Anything else means the disk is
#: not empty, and the skeleton refuses to write onto it.
IGNORABLE_ENTRIES = frozenset({"lost+found", ".Spotlight-V100", ".fseventsd", ".Trashes", ".DS_Store",
                               ".TemporaryItems", "System Volume Information", "$RECYCLE.BIN"})

# Crockford base32 (no I, L, O, U): unambiguous when copied by hand. 10 groups of 4 = 40 chars = 200 bits.
_PASS_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_PASS_GROUPS, _PASS_GROUP_LEN = 10, 4

#: Fields a marker may carry. Everything is public description; nothing here can unlock anything.
MARKER_FIELDS = ("format", "volume_id", "series_id", "chain_code", "chain_name", "chain_genesis", "role",
                 "filesystem", "encryption", "permalink", "series_permalink", "registered_at")


class ShelfError(ValueError):
    """A registration step refused (wrong disk, unknown chain, non-empty filesystem, …)."""


def shelf_dir() -> str:
    return os.path.abspath(os.path.expanduser(os.path.expandvars(os.environ.get(SHELF_ENV) or DEFAULT_SHELF)))


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _write_json(path: str, obj: Any, *, mode: int = 0o644) -> str:
    atomic_write_bytes(path, (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode("utf-8"), mode=mode)
    return path


# ── chain config (§10: one row per chain) ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ChainConfig:
    code: str                     # D11, e.g. IYK
    name: str                     # tenant-a
    genesis: str                  # the chain's genesis hash — how a disk is matched to its chain
    inventory_channel: str        # the inventory book's channel NAME (permalink segment)
    deployment: str               # the key-vault deployment the series passphrases live under
    inventory_channel_id: Optional[int] = None   # the inventory book's channel NUMBER: what the room's links name

    def room_link(self, path: str) -> str:
        """`http://<name>.local:8377/<inventory channel number>/<path>`: what a disk label's QR encodes, the link the
        Reading Room opens (2026-11-30). Needs the channel's number (`ops/shelf.py chain-set <code>
        --inventory-channel-id N`); the old per-chain domain on labels printed before led nowhere."""
        if self.inventory_channel_id is None:
            raise ShelfError(f"chain {self.code}: the inventory channel's NUMBER is not set, so a label cannot carry "
                             f"the room's link; run `ops/shelf.py chain-set {self.code} --inventory-channel-id <n>`")
        from content.permalink import room_link  # noqa: PLC0415
        return room_link(self.name, self.inventory_channel_id, path)

    def permalink(self, path: str) -> str:
        """`https://<name>.local/<inventory channel>/<path>` — the host is the chain's NAME (2026-11-26,
        all chains); there is no per-chain domain any more."""
        return t.permalink(self.name, self.inventory_channel, path)


def load_chains(root: Optional[str] = None) -> dict[str, ChainConfig]:
    path = os.path.join(root or shelf_dir(), CHAINS_FILE)
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    # `domain` was the permalink host under the 2026-11-11 rule; the host is now `<name>.local`, so a row
    # written before 2026-11-26 still loads and its old domain is ignored (and dropped on the next write).
    return {code: ChainConfig(code=code, **{k: v for k, v in row.items() if k != "domain"})
            for code, row in raw.items()}


def add_chain(cfg: ChainConfig, root: Optional[str] = None) -> str:
    """Add (or confirm) a chain row. A code or genesis already bound to something else is refused: a
    second row for one genesis is exactly how a disk would get matched to the wrong chain."""
    t.series_id(cfg.code, 1)                                  # validates the code shape
    t.permalink(cfg.name, cfg.inventory_channel, "/")         # validates chain name + channel name
    for f in ("name", "genesis", "deployment"):
        if not str(getattr(cfg, f) or "").strip():
            raise ShelfError(f"chain {cfg.code}: {f} is required")
    chains = load_chains(root)
    for other in chains.values():
        if other.code != cfg.code and other.genesis == cfg.genesis:
            raise ShelfError(f"genesis {cfg.genesis} is already chain {other.code}")
    if cfg.code in chains and chains[cfg.code] != cfg:
        raise ShelfError(f"chain {cfg.code} is already configured differently; edit {CHAINS_FILE} by hand")
    chains[cfg.code] = cfg
    body = {c.code: {k: v for k, v in c.__dict__.items() if k != "code"} for c in chains.values()}
    return _write_json(os.path.join(root or shelf_dir(), CHAINS_FILE), body)


def set_inventory_channel_id(code: str, channel_id: int, root: Optional[str] = None) -> str:
    """Record chain `code`'s inventory channel NUMBER (labels' QR). Refuses changing a number already set."""
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id < 0:
        raise ShelfError(f"the inventory channel number is a whole number, got {channel_id!r}")
    chains = load_chains(root)
    if code not in chains:
        raise ShelfError(f"chain {code} is not configured; run `ops/shelf.py chain-add {code} …` first")
    old = chains[code]
    if old.inventory_channel_id not in (None, channel_id):
        raise ShelfError(f"chain {code}'s inventory channel is already {old.inventory_channel_id}; edit {CHAINS_FILE} "
                         "by hand if it really changed (labels already printed carry the old number)")
    chains[code] = ChainConfig(**{**old.__dict__, "inventory_channel_id": channel_id})
    body = {c.code: {k: v for k, v in c.__dict__.items() if k != "code"} for c in chains.values()}
    return _write_json(os.path.join(root or shelf_dir(), CHAINS_FILE), body)


def from_vault(deployment: str, *, name: Optional[str] = None, genesis: Optional[str] = None,
               vault_root: Optional[str] = None) -> tuple:
    """(name, genesis) for a chain row, from the operator vault's `deployments/<deployment>/`: the folder name is
    the chain name and its deployment.json names the genesis (mnem-reading-room docs/archive-name-build-plan.md).
    A `name` or `genesis` given by hand must agree with the vault; with no vault folder both must be given."""
    from content import operator_vault as ov
    root = vault_root or ov.vault_root()
    if not os.path.isdir(ov.deployment_dir(root, deployment)):
        if not (name and genesis):
            raise ShelfError(f"the vault has no deployment {deployment!r}: join it first, or give --name and "
                             "--genesis")
        return name, genesis
    vault_genesis = (ov.read_deployment(root, deployment) or {}).get("genesis")
    if name and name != deployment:
        raise ShelfError(f"--name {name!r} is not the vault's name for this archive ({deployment!r}); the folder "
                         "name is the chain name")
    if genesis and vault_genesis and genesis != vault_genesis:
        raise ShelfError(f"--genesis {genesis} is not the genesis the vault holds for {deployment!r} "
                         f"({vault_genesis})")
    if not (genesis or vault_genesis):
        raise ShelfError(f"the vault's {deployment!r} names no genesis yet; give --genesis")
    return deployment, genesis or vault_genesis


def chain_for_genesis(genesis: str, root: Optional[str] = None) -> ChainConfig:
    for c in load_chains(root).values():
        if c.genesis == genesis:
            return c
    raise ShelfError(f"no configured chain has genesis {genesis!r}; refusing to guess (§10)")


# ── staging (records waiting for the custodian's word) ───────────────────────────────────────────────

def staged_path(path: str, root: Optional[str] = None) -> str:
    return os.path.join(root or shelf_dir(), STAGED_DIR, path.lstrip("/"))


def stage_record(path: str, yobj: dict, root: Optional[str] = None) -> str:
    """Stage `yobj` for the inventory book at `path`. Re-staging identical content is a no-op; a
    DIFFERENT record at the same path is refused (an ID is never reused, §1 rule 3)."""
    dest = staged_path(path, root)
    if os.path.exists(dest):
        with open(dest, encoding="utf-8") as f:
            if json.load(f) == yobj:
                return dest
        raise ShelfError(f"a different record is already staged at {path}")
    return _write_json(dest, yobj)


def restage_volume(path: str, yobj: dict, root: Optional[str] = None) -> Optional[str]:
    """Stage a NEW VERSION of a volume record (the one record here that changes: its taps keep it current,
    physical-inventory plan P6). Only `/storage/volumes/…` paths; the volume's ID and accession number must not
    change. Returns the staged path, or None when nothing changed."""
    name = os.path.basename(path)
    vid = name[:-5] if name.endswith(".yobj") else ""
    try:
        t.parse_volume_id(vid)
    except ValueError:
        raise ShelfError(f"{path} is not a volume record's path") from None
    if path != t.volume_path(vid):
        raise ShelfError(f"{path} is not a volume record's path")
    old = read_staged(path, root)
    if old is None:
        raise ShelfError(f"no volume record is staged at {path}")
    for k in ("name", "uuid", "volume_label", "serial_number", "ytype"):
        if old.get(k) != yobj.get(k):
            raise ShelfError(f"{path}: a new version cannot change {k!r}")
    if old == yobj:
        return None
    return _write_json(staged_path(path, root), yobj)


def read_staged(path: str, root: Optional[str] = None) -> Optional[dict]:
    dest = staged_path(path, root)
    if not os.path.exists(dest):
        return None
    with open(dest, encoding="utf-8") as f:
        return json.load(f)


def staged_volume_ids(sid: str, root: Optional[str] = None) -> list[str]:
    d = os.path.dirname(staged_path(t.volume_path(t.volume_id(*t.parse_series_id(sid), 1)), root))
    if not os.path.isdir(d):
        return []
    out = []
    for name in os.listdir(d):
        vid = name[:-5] if name.endswith(".yobj") else None
        try:
            if vid and t.parse_volume_id(vid).series_id == sid:
                out.append(vid)
        except ValueError:
            continue
    return sorted(out, key=lambda v: t.parse_volume_id(v).volume_seq)


def staged_volumes(root: Optional[str] = None) -> list[tuple[str, dict]]:
    """Every volume record staged on this machine, any chain or series: [(volume ID, record)]."""
    d = os.path.dirname(staged_path(t.volume_path("AAA-S1-V001"), root))
    out = []
    for name in sorted(os.listdir(d)) if os.path.isdir(d) else ():
        if name.endswith(".yobj"):
            try:
                t.parse_volume_id(name[:-5])
            except ValueError:
                continue
            with open(os.path.join(d, name), encoding="utf-8") as f:
                out.append((name[:-5], json.load(f)))
    return out


def next_volume_seq(sid: str, root: Optional[str] = None) -> int:
    """The next volume number of a series on this machine's shelf records. Volume IDs are never reused,
    so a retired volume still counts."""
    ids = staged_volume_ids(sid, root)
    return (t.parse_volume_id(ids[-1]).volume_seq + 1) if ids else 1


# ── the volume skeleton (§3) ─────────────────────────────────────────────────────────────────────────

def volume_marker(chain: ChainConfig, series: dict, vid: str, *, registered_at: str) -> dict:
    """The marker written at the root of a volume: how a machine recognises the disk. Public
    description only (MARKER_FIELDS); it names the encryption scheme, never a key."""
    ref = t.parse_volume_id(vid)
    if ref.chain_code != chain.code or ref.series_id != series["series_id"]:
        raise ShelfError(f"volume {vid} does not belong to series {series['series_id']} of {chain.code}")
    if series["chain_genesis"] != chain.genesis:
        raise ShelfError("the series record's genesis does not match the chain config")
    return {"format": MARKER_FORMAT, "volume_id": vid, "series_id": series["series_id"],
            "chain_code": chain.code, "chain_name": chain.name, "chain_genesis": chain.genesis,
            "role": series["role"], "filesystem": series["filesystem"], "encryption": series["encryption"],
            "permalink": chain.permalink(t.volume_path(vid)),
            "series_permalink": chain.permalink(t.series_path(series["series_id"])),
            "registered_at": registered_at}


_OPEN_HOWTO = {
    "luks2": (
        "Linux:   sudo cryptsetup open /dev/sdX mnem && sudo mount /dev/mapper/mnem /mnt\n"
        "         (close: sudo umount /mnt && sudo cryptsetup close mnem)\n"
        "macOS:   no native LUKS. Use a Linux machine or a Linux VM with the disk passed through.\n"
        "Windows: use a Linux machine, or WSL2 with `wsl --mount --bare` then the Linux steps."),
    "veracrypt": (
        "All OSes: install VeraCrypt (veracrypt.fr; on macOS it also needs macFUSE), choose the disk\n"
        "          (the whole device, not a file), mount it with the series passphrase. Inside is exFAT,\n"
        "          which macOS, Windows and Linux all read natively."),
}


def render_readme(marker: dict) -> str:
    """Plain words for whoever finds this disk, possibly decades from now, possibly without mnem."""
    howto = _OPEN_HOWTO[marker["encryption"]]
    return f"""THIS DISK IS {marker['volume_id']}

A preservation copy of the mnem chain "{marker['chain_name']}" ({marker['chain_code']}),
genesis {marker['chain_genesis']}.
It is volume {marker['volume_id']} of disk series {marker['series_id']} ({marker['role']}).
Record: {marker['permalink']}
Registered {marker['registered_at']}.

WHAT IS ON IT
  MNEM-VOLUME.json        what this disk is (no keys).
  chain/chainspec-raw.json  the chain's genesis, so the chain can be rebuilt from the disks alone.
  chain/blocks/           block ranges exported from the chain (A-B.bin, each with a .sha256 beside it).
  store/<bucket>/...      content blobs at exactly their cloud object keys:
                          <prefix><book uuid>/blake3/ab/cd/<blake3 hash of the bytes>.
                          A blob's name IS the blake3 hash of its bytes, so any copy can be checked.
  taps/                   one record per copying session (tap) and its journal.
  manifests/              per tap: the line "mnem-tap-manifest/1 ..." then the blob hashes it wrote,
                          as raw 32-byte values, sorted.

This disk is not complete on its own. Every volume of series {marker['series_id']} together holds
the chain; a volume fills up and the next one continues.

HOW TO OPEN IT
The whole disk is encrypted ({marker['encryption']}), with {marker['filesystem']} inside.
{howto}

THE PASSPHRASE IS NOT ON THIS DISK.
One passphrase opens every volume of series {marker['series_id']}. The custodian of
"{marker['chain_name']}" keeps it in their key vault and on paper. Private books inside are also
sealed with book keys that are not on this disk.
"""


def _entries(mount: str) -> list[str]:
    return [e for e in os.listdir(mount) if e not in IGNORABLE_ENTRIES]


def read_marker(mount: str) -> Optional[dict]:
    p = os.path.join(mount, MARKER_NAME)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        m = json.load(f)
    if m.get("format") != MARKER_FORMAT:
        raise ShelfError(f"{p} is not a {MARKER_FORMAT} marker")
    t.parse_volume_id(m.get("volume_id"))
    return m


def recognise(mount: str, root: Optional[str] = None) -> tuple[dict, ChainConfig]:
    """A connected disk → (its marker, its chain). Refuses a disk with no marker or an unknown genesis."""
    m = read_marker(mount)
    if m is None:
        raise ShelfError(f"{mount} has no {MARKER_NAME}: not a registered volume")
    chain = chain_for_genesis(m["chain_genesis"], root)
    if chain.code != m["chain_code"]:
        raise ShelfError(f"marker says chain {m['chain_code']} but genesis is chain {chain.code}")
    return m, chain


def write_skeleton(mount: str, marker: dict, *, chainspec: Optional[bytes] = None) -> list[str]:
    """Write the volume skeleton onto a freshly formatted, mounted filesystem. Idempotent for the SAME
    volume (a re-run after an interruption finishes the job); refuses a disk that holds another volume's
    marker or anything other than the skeleton."""
    if not os.path.isdir(mount):
        raise ShelfError(f"{mount} is not a mounted directory")
    extra = set(marker) - set(MARKER_FIELDS)
    if extra:
        raise ShelfError(f"marker carries unexpected fields {sorted(extra)}")
    existing = read_marker(mount)
    if existing is not None:
        if existing.get("volume_id") != marker["volume_id"]:
            raise ShelfError(f"{mount} is already {existing.get('volume_id')}; refusing to overwrite it")
        return []          # the marker is written last, so a marker means the skeleton is finished
    if existing is None and not _only_skeleton(mount):
        raise ShelfError(f"{mount} is not empty ({sorted(_entries(mount))[:5]}); refusing to write a volume onto it")
    written = []
    for d in LAYOUT_DIRS:
        os.makedirs(os.path.join(mount, d), exist_ok=True)
    if chainspec is not None:
        written.append(_write_bytes(os.path.join(mount, "chain", "chainspec-raw.json"), chainspec))
    written.append(_write_bytes(os.path.join(mount, README_NAME), render_readme(marker).encode("utf-8")))
    # the marker last: a disk with a marker is a finished skeleton
    written.append(_write_json(os.path.join(mount, MARKER_NAME), marker))
    return written


def _only_skeleton(mount: str) -> bool:
    """True if the filesystem holds nothing but (part of) an unfinished skeleton: the README, an empty
    store/taps/manifests, and chain/ with at most the chainspec and an empty blocks/. That is what an
    interrupted `write_skeleton` leaves, and nothing a real disk with data on it could look like."""
    for e in _entries(mount):
        p = os.path.join(mount, e)
        if e == README_NAME and os.path.isfile(p):
            continue
        if e in ("store", "taps", "manifests") and os.path.isdir(p) and not os.listdir(p):
            continue
        if e == "chain" and os.path.isdir(p):
            inner = set(os.listdir(p))
            blocks = os.path.join(p, "blocks")
            if inner <= {"blocks", "chainspec-raw.json"} and (
                    not os.path.exists(blocks) or (os.path.isdir(blocks) and not os.listdir(blocks))):
                continue
        return False
    return True


def _write_bytes(path: str, data: bytes) -> str:
    atomic_write_bytes(path, data, mode=0o644)
    return path


# ── the series passphrase (D12, D13) ─────────────────────────────────────────────────────────────────

def _purpose(sid: str) -> str:
    t.parse_series_id(sid)
    return f"tap-{sid.lower()}-passphrase"


def new_passphrase() -> str:
    raw = "".join(secrets.choice(_PASS_ALPHABET) for _ in range(_PASS_GROUPS * _PASS_GROUP_LEN))
    return "-".join(raw[i:i + _PASS_GROUP_LEN] for i in range(0, len(raw), _PASS_GROUP_LEN))


def series_passphrase_path(chain: ChainConfig, sid: str) -> str:
    from content.vault import WHO_CUSTODIAN, vault_path  # noqa: PLC0415
    return vault_path(who=WHO_CUSTODIAN, deployment=chain.deployment, purpose=_purpose(sid), ext="txt")


def ensure_series_passphrase(chain: ChainConfig, sid: str) -> tuple[str, bool]:
    """The series' passphrase lives in the key vault; mint it the first time (D13: one per series, so
    it is minted exactly once and never replaced). Returns (vault path, minted_now) — NEVER the value."""
    from content.vault import WHO_CUSTODIAN, deposit  # noqa: PLC0415
    path = series_passphrase_path(chain, sid)
    if os.path.exists(path):
        return path, False
    deposit(new_passphrase() + "\n", who=WHO_CUSTODIAN, deployment=chain.deployment,
            purpose=_purpose(sid), ext="txt")
    return path, True


def load_series_passphrase(chain: ChainConfig, sid: str) -> bytes:
    """For the encrypt/mount runner only: the passphrase as bytes, to be piped on stdin and dropped."""
    path = series_passphrase_path(chain, sid)
    if not os.path.exists(path):
        raise ShelfError(f"series {sid} has no passphrase in the vault yet")
    with open(path, "rb") as f:
        return f.read().strip()


def reveal_passphrase(chain: ChainConfig, sid: str, *, stream=None, tty: Optional[bool] = None) -> None:
    """Print the passphrase so the custodian can copy it onto paper — ONLY to an interactive terminal.
    A pipe, a log, an agent's shell is refused, so the value does not land in a transcript by accident."""
    stream = stream or sys.stdout
    is_tty = (stream.isatty() and sys.stdin.isatty()) if tty is None else tty
    if not is_tty:
        raise ShelfError("the passphrase is only shown on an interactive terminal (copy it onto paper there)")
    stream.write(load_series_passphrase(chain, sid).decode("utf-8") + "\n")
