"""A new node for a chain that already runs elsewhere (A8.2, docs/arann-move-build-plan.md §3.3).

`arann chain init` MAKES a chain. A move instead brings a new node into the chain the archive already has,
on GCP or on another machine, so that the archive can be handed over without the chain ever stopping:

  prepare        the node's folder: the raw chainspec BYTE FOR BYTE (the genesis-hash invariant,
                 docs/deployment-lifecycle.md §5), a fresh p2p key, the public record (`keys.public.json`:
                 the chain's name and sudo, read from the old node), the genesis hash, and `node.json`
                 saying this node JOINED. No keystore yet: it syncs as a non-validator.
  import_ranges  optional: replay the old side's finalized block ranges into the node's database first,
                 so the p2p sync has only the tail to fetch. Every range is checked before the first is
                 imported (`ranges.verify`); each imported range is recorded, so a kill re-imports at most
                 the one it was in.
  bootnodes      the old node's p2p address (through the person's tunnel), kept in `node.json`; the
                 chain service is started with it (`node_args`).
  sync_check     the new node shares the old one's genesis, is within a block or two of its finality, and
                 has the same block hash at a common finalized height.
  write_keystore the rekey step: validator node n's own Aura and GRANDPA seeds, from the person's words
                 (`keys.validator_seeds(phrase, node=n)`), create-only.

The chain's id is the raw spec's own (`chain.chain_id_of`), so the database and keystore land where the
node looks for them whatever the deployment is called here.

Nothing here signs anything or talks to the old side except to read it over RPC. Importing ranges needs
the node stopped (its database is single-process); the move's step stops it first.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Optional

from . import chain, ranges
from .chain import ChainError, Paths
from .keys import keystore_entries

RECORD = "node.json"
IMPORTED = "imported-ranges.json"
FORMAT = "arann-joined-node/1"
_PEER = re.compile(r"^/(ip4|ip6|dns|dns4|dns6)/[^/\s]+/tcp/\d{1,5}/p2p/[1-9A-HJ-NP-Za-km-z]{20,80}$")
Run = Callable[..., subprocess.CompletedProcess]
Rpc = Callable[..., object]


class NotSynced(RuntimeError):
    """The new node is still catching up: try again shortly (not a failure)."""


def _write_json(path: Path, body: dict, mode: int = 0o644) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(body, indent=2, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _public(root: Path) -> dict:
    try:
        pub = json.loads(Paths(Path(root)).public.read_text())
    except (OSError, ValueError):
        return {}
    return pub if isinstance(pub, dict) else {}


def record(root: Path) -> dict:
    """node.json of a joined node; {} for a node arann MADE. A joined node whose node.json is missing or
    unreadable is an error, never a quiet {} — it would otherwise start like a made one, with
    `--validator --force-authoring` (FAIL CLOSED). The second marker that says "joined" is in
    keys.public.json, written by `prepare` beside it."""
    path = Path(root) / RECORD
    if not path.exists():
        if _public(root).get("joined"):
            raise ChainError(f"{root} is a joined node but its {RECORD} is missing; refusing to treat it as a "
                             f"chain this machine made")
        return {}
    try:
        rec = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise ChainError(f"{path} is unreadable ({e}); refusing to start the node without it") from None
    if not isinstance(rec, dict) or rec.get("format") != FORMAT or not rec.get("joined"):
        raise ChainError(f"{path} is not a joined node's record; refusing to start the node without it")
    return rec


def is_joined(root: Path) -> bool:
    """True if either marker says this node joined a chain that runs elsewhere (even a damaged one)."""
    return (Path(root) / RECORD).exists() or bool(_public(root).get("joined"))


def prepare(*, node_bin: Path, root: Path, spec_bytes: bytes, genesis: str, sudo: str,
            run: Run = subprocess.run) -> dict:
    """Make the folder a joining node runs from. Safe to run again with the same spec; any other spec, or a
    folder holding something else, is refused. Built in a temporary folder and renamed into place."""
    sha = hashlib.sha256(spec_bytes).hexdigest()
    final = Paths(Path(root))
    if final.raw.exists():
        rec = record(root) if is_joined(root) else {}
        if rec.get("spec_sha256") == sha and final.raw.read_bytes() == spec_bytes:
            return rec
        raise ChainError(f"{root} already holds another chain's spec; a joining node is made only in an empty "
                         f"folder")
    if Path(root).exists() and any(Path(root).iterdir()):
        raise ChainError(f"{root} is not empty but holds no chain spec — remove it before joining a chain")
    try:
        spec = json.loads(spec_bytes)
    except ValueError:
        raise ChainError("the chainspec is not JSON") from None
    if not isinstance(spec, dict) or not isinstance((spec.get("genesis") or {}).get("raw"), dict):
        raise ChainError("the chainspec is not a RAW spec (no genesis.raw)")
    if not isinstance(spec.get("id"), str) or not isinstance(spec.get("name"), str):
        raise ChainError("the chainspec has no name and id")
    if not re.fullmatch(r"0x[0-9a-f]{64}", genesis or ""):
        raise ChainError(f"not a genesis hash: {genesis!r}")
    Path(root).parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".chain-join-", dir=Path(root).parent))
    try:
        os.chmod(stage, 0o700)
        p = Paths(stage)
        p.raw.write_bytes(spec_bytes)
        chain._run(run, [str(node_bin), "key", "generate-node-key", "--base-path", str(stage),
                         "--chain", str(p.raw)], "generate-node-key")
        if not p.node_key(spec["id"]).exists():
            raise ChainError("generate-node-key wrote no key where the node will look for it")
        os.chmod(p.node_key(spec["id"]), 0o600)
        p.genesis.write_text(genesis + "\n")
        p.public.write_text(json.dumps({"name": spec["name"], "sudo": sudo, "joined": True}, indent=2) + "\n")
        rec = {"format": FORMAT, "joined": True, "name": spec["name"], "id": spec["id"], "spec_sha256": sha,
               "genesis": genesis, "bootnodes": [], "validator_node": None}
        _write_json(stage / RECORD, rec)
        if Path(root).exists():
            Path(root).rmdir()           # empty (checked above)
        os.rename(stage, root)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return rec


def _require_joined(root: Path) -> dict:
    rec = record(root) if is_joined(root) else {}
    if not rec.get("joined"):
        raise ChainError(f"{root} is not a joined node (no {RECORD})")
    return rec


def set_bootnodes(root: Path, addrs: list[str]) -> dict:
    """The old node's p2p address(es), each a multiaddr ending in /p2p/<peer id>."""
    rec = _require_joined(root)
    bad = [a for a in addrs if not isinstance(a, str) or not _PEER.match(a)]
    if bad or not addrs:
        raise ChainError(f"a bootnode is a multiaddr such as /ip4/127.0.0.1/tcp/40333/p2p/<peer id>; got {bad or addrs}")
    rec["bootnodes"] = list(addrs)
    _write_json(Path(root) / RECORD, rec)
    return rec


def peer_address(p2p: str, rpc_url: str, rpc: Rpc) -> str:
    """The old node's full p2p address: the side's multiaddr, with its peer id read from the node itself
    (`system_localPeerId`) when the side did not name it."""
    if "/p2p/" in p2p:
        addr = p2p
    else:
        peer = rpc(rpc_url, "system_localPeerId", None)
        addr = f"{p2p.rstrip('/')}/p2p/{peer}"
    if not _PEER.match(addr):
        raise ChainError(f"not a p2p address: {addr!r}")
    return addr


def node_args(argv: list[str], root: Path) -> list[str]:
    """The chain service's command line for a JOINED node: its bootnodes added; `--force-authoring` taken
    out (a node that joins must never author before it is in sync with the others); and `--validator`
    taken out until the rekey step has written its keystore. A node arann MADE is left as it is."""
    if not is_joined(root):
        return list(argv)
    rec = record(root)                     # raises on a damaged record: the node is not started
    out = [a for a in argv if a != "--force-authoring"]
    if rec.get("validator_node") is None:
        out = [a for a in out if a != "--validator"]
    for b in rec.get("bootnodes") or []:
        out += ["--bootnodes", b]
    return out


def imported(root: Path) -> list[str]:
    try:
        got = json.loads((Path(root) / IMPORTED).read_text())
    except (OSError, ValueError):
        return []
    return list(got.get("ranges") or []) if isinstance(got, dict) else []


def import_ranges(*, node_bin: Path, root: Path, folder: Path, genesis: str, run: Run = subprocess.run,
                  say: Callable[[str], None] = print) -> dict:
    """Check every finished range in `folder`, then import those not yet imported, in order. The node must
    be stopped. Returns the evidence: how many ranges, the last block and its hash."""
    rec = _require_joined(root)
    found, unfinished = ranges.scan(Path(folder))
    summary = ranges.verify(found, genesis=genesis)          # every range, before the node sees one
    done = imported(root)
    raw = Paths(Path(root)).raw
    skipped = 0
    for r in sorted(found, key=lambda r: r.frm):
        if r.name in done:
            skipped += 1
            continue
        say(f"  importing blocks {r.frm}–{r.to}")
        try:
            res = run([str(node_bin), "import-blocks", "--chain", str(raw), "--base-path", str(root), "--binary",
                       "--state-pruning", "archive", "--blocks-pruning", "archive", str(r.files["bin"])],
                      capture_output=True, text=True, errors="replace")
        except OSError as e:
            raise ChainError(f"import-blocks could not run: {e}") from None
        if res.returncode != 0:
            raise ChainError(f"import-blocks failed on range {r.name}: {(res.stderr or '').strip()[-2000:]}")
        done.append(r.name)
        _write_json(Path(root) / IMPORTED, {"ranges": done})
    return {"ranges": len(found), "imported": len(found) - skipped, "skipped": skipped,
            "unfinished": unfinished, "to": summary["to"], "to_hash": summary["to_hash"], "chain": rec["name"]}


def sync_check(new_url: str, old_url: str, rpc: Rpc, *, max_lag: int = 2) -> dict:
    """The new node is in the old one's chain and caught up with it. Raises NotSynced while it is still
    catching up, and ChainError if it is on another chain or another fork."""
    def finalized(url: str) -> int:
        head = rpc(url, "chain_getFinalizedHead", None)
        return int(rpc(url, "chain_getHeader", [head])["number"], 16)

    ng, og = rpc(new_url, "chain_getBlockHash", [0]), rpc(old_url, "chain_getBlockHash", [0])
    if ng != og:
        raise ChainError(f"the new node's genesis {ng} is not the old node's {og}")
    nf, of = finalized(new_url), finalized(old_url)
    if nf < 1:
        raise NotSynced("the new node has not finalized any block of the chain yet")
    if of - nf > max_lag:
        raise NotSynced(f"the new node has finalized block {nf}; the old one {of}")
    h = min(nf, of)
    nh, oh = rpc(new_url, "chain_getBlockHash", [h]), rpc(old_url, "chain_getBlockHash", [h])
    if nh != oh:
        raise ChainError(f"at finalized block {h} the new node has {nh} and the old one {oh}: not the same chain")
    return {"genesis": ng, "height": h, "hash": nh, "new_finalized": nf, "old_finalized": of}


def write_keystore(root: Path, *, phrase: str, node: int, validators: list[str]) -> dict:
    """Validator node `node`'s keystore (create-only), derived HERE from the words, so the seeds, the keys
    and the node number can never disagree. Refused:
      - for node 1 (the chain's first validator: a joined node never takes its keys);
      - when node n's validator account is already in the chain's validator set (`validators`, read from
        the chain just before): two nodes authoring and voting with one key fork the chain;
      - for words that are not this chain's (their sudo is not its sudo);
      - when the keystore already holds any other key (it would be another node's).
    Running it again with the same words and node is a no-op."""
    from .keys import authority_of, derive, validator_seeds
    rec = _require_joined(root)
    if not isinstance(node, int) or isinstance(node, bool) or node < 2:
        raise ChainError("a node that joins a chain is validator node 2 or higher; node 1's keys are the "
                         "chain's first validator's")
    pub = Paths(Path(root)).public
    public = json.loads(pub.read_text())
    keys = derive(phrase, node=node, authority=authority_of(public))
    seeds = validator_seeds(phrase, node=node)
    if public.get("sudo") != keys.sudo_address:
        raise ChainError("these words are not this chain's: their sudo is not the chain's sudo")
    if keys.validator_address in set(validators) and rec.get("validator_node") != node:
        raise ChainError(f"validator node {node} ({keys.validator_address}) is already in the chain's validator "
                         f"set; a new node needs a number no validator uses")
    ks = Paths(Path(root)).keystore(rec["id"])
    entries = keystore_entries(seeds, keys)
    if ks.exists():
        foreign = sorted(n for n in set(os.listdir(ks)) - set(entries) if not n.startswith("."))
        if foreign:
            raise ChainError(f"{ks} already holds keys of another node; refusing to add node {node}'s")
    ks.mkdir(parents=True, exist_ok=True)
    os.chmod(ks, 0o700)
    for name, content in entries.items():
        path = ks / name
        if path.exists() and path.stat().st_size > 0:
            if path.read_text() != content:
                raise ChainError(f"{path} differs from node {node}'s key")
            continue
        # whole or not at all: written beside it and renamed (an empty file left by an old kill is replaced)
        tmp = ks / f".{name}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    public.update({"validator": keys.validator_address, "aura": keys.aura_public, "grandpa": keys.grandpa_public,
                   "node": node})
    _write_json(pub, public)
    rec["validator_node"] = node
    _write_json(Path(root) / RECORD, rec)
    return {"node": node, "validator": keys.validator_address}
