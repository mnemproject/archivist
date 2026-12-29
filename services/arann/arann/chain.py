"""The local chain: a single-validator Metarium chain made from the person's own keys (A2).

`init` builds the chain ONCE: the node's dev spec as a template, with every dev account replaced by keys
derived from the person's phrase (`keys.py`): `//sudo` is sudo and holds the genesis issuance, the
validator keys are the one authority. Everything — plain spec, raw spec, keystore, p2p key, public
record — is built in a temporary folder and renamed into place only when complete, so an interrupted
init leaves nothing that blocks a retry or half-works. The specs are kept verbatim and never regenerated
(the genesis-hash invariant, docs/deployment-lifecycle.md §5).

The genesis hash is recorded by `arann up` once the chain answering on its RPC has proven to be THIS
deployment's chain (its name and its sudo match what init made); afterwards any chain with another
genesis is refused.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from .keys import SPLIT, ChainKeys, ValidatorSeeds, dev_accounts, keystore_entries

UNIT = 10**12                       # MAI has 12 decimals
GENESIS_ISSUANCE = 100 * UNIT       # matches the runtime's own presets: 100 MAI, all to sudo
PATCHED_SECTIONS = ("balances", "validatorSet", "session", "sudo")

Run = Callable[..., subprocess.CompletedProcess]


class ChainError(RuntimeError):
    pass


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def plain(self) -> Path:
        return self.root / "spec.json"

    @property
    def raw(self) -> Path:
        return self.root / "spec.raw.json"

    @property
    def genesis(self) -> Path:
        return self.root / "genesis-hash"

    @property
    def public(self) -> Path:
        return self.root / "keys.public.json"

    def keystore(self, chain_id: str) -> Path:
        return self.root / "chains" / chain_id / "keystore"

    def node_key(self, chain_id: str) -> Path:
        return self.root / "chains" / chain_id / "network" / "secret_ed25519"


def chain_id_for(deployment: str) -> str:
    """The id `arann chain init` gives a chain it MAKES. A chain this deployment joined (A8: moved here
    from GCP or another machine) keeps the id in its own raw spec — use `chain_id_of`."""
    return "arann_" + deployment.replace("-", "_")


def spec_names(raw: Path) -> dict:
    """{name, id} from a raw chainspec file (the node keeps its database and keystore under
    `<base>/chains/<id>/`, and `system_chain` answers with the name)."""
    try:
        spec = json.loads(Path(raw).read_text())
    except (OSError, ValueError) as e:
        raise ChainError(f"cannot read the chainspec {raw}: {e}") from None
    if not isinstance(spec, dict) or not isinstance(spec.get("id"), str) or not isinstance(spec.get("name"), str):
        raise ChainError(f"{raw} has no name and id")
    return {"name": spec["name"], "id": spec["id"]}


def chain_id_of(root: Path, deployment: str) -> str:
    """The id of the chain in `root`: its raw spec's own id when there is one, else what init would make."""
    raw = Paths(Path(root)).raw
    return spec_names(raw)["id"] if raw.exists() else chain_id_for(deployment)


def patch_spec(template: dict, *, deployment: str, keys: ChainKeys,
               dev: Optional[set[str]] = None) -> dict:
    """The dev spec, made the person's own. Fails loudly if the template's shape is not the one expected,
    if it carries any genesis section arann does not replace, or if any dev account survives."""
    spec = json.loads(json.dumps(template))
    spec["name"] = deployment
    spec["id"] = chain_id_for(deployment)
    spec["chainType"] = "Live"
    spec["bootNodes"] = []
    spec["telemetryEndpoints"] = None
    spec["protocolId"] = chain_id_for(deployment)
    try:
        patch = spec["genesis"]["runtimeGenesis"]["patch"]
    except (KeyError, TypeError):
        raise ChainError("the node's dev spec has no genesis.runtimeGenesis.patch — a different node "
                         "version than arann expects") from None
    for section in PATCHED_SECTIONS:
        if section not in patch:
            raise ChainError(f"the node's dev spec has no {section!r} genesis section")
    extra = sorted(set(patch) - set(PATCHED_SECTIONS))
    if extra:
        raise ChainError(f"the node's dev spec has genesis sections arann does not replace: {', '.join(extra)} "
                         f"— a different node version than arann expects")
    patch["balances"] = {"balances": [[keys.sudo_address, GENESIS_ISSUANCE]]}
    patch["validatorSet"] = {"initialValidators": [keys.validator_address]}
    # session keys are written as ss58 addresses of the public keys; the Aura key IS the validator's
    # sr25519 key, so its address is the validator account's own
    patch["session"] = {"keys": [[keys.validator_address, keys.validator_address,
                                  {"aura": keys.validator_address, "grandpa": keys.grandpa_address}]]}
    patch["sudo"] = {"key": keys.sudo_address}
    text = json.dumps(spec)
    leaked = sorted(a for a in (dev if dev is not None else dev_accounts()) if a in text)
    if leaked:
        raise ChainError(f"a well-known dev account survived into the spec: {', '.join(leaked)}")
    return spec


def _run(run: Run, argv: list[str], what: str) -> subprocess.CompletedProcess:
    try:
        r = run(argv, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ChainError(f"{what} could not run: {e}") from None
    if r.returncode != 0:
        raise ChainError(f"{what} failed: {(r.stderr or '').strip()[-2000:]}")
    return r


def init(*, node: Optional[Path], root: Path, deployment: str, seeds: ValidatorSeeds, keys: ChainKeys,
         run: Run = subprocess.run, dev: Optional[set[str]] = None, remote=None) -> Paths:
    """`remote` (nodebuild.Remote) answers for a machine with no node of its own: a finished build's dev spec, the
    raw spec made on a VM from the PUBLIC plain one, and a p2p key made here. The seeds never leave this function."""
    final = Paths(root)
    if final.raw.exists() or final.plain.exists():
        raise ChainError(f"{root} already holds a chain spec; arann never regenerates one (the genesis "
                         f"hash would change). Remove the deployment's chain folder deliberately to start over.")
    if root.exists() and any(root.iterdir()):
        raise ChainError(f"{root} is not empty but holds no chain spec — remove it before making a chain")
    root.parent.mkdir(parents=True, exist_ok=True)
    chain_id = chain_id_for(deployment)
    stage = Path(tempfile.mkdtemp(prefix=".chain-init-", dir=root.parent))
    try:
        os.chmod(stage, 0o700)
        p = Paths(stage)
        made = remote.dev_spec() if remote else _run(
            run, [str(node), "build-spec", "--chain", "dev", "--disable-default-bootnode"], "build-spec").stdout
        try:
            template = json.loads(made)
        except ValueError:
            raise ChainError("build-spec printed something that is not JSON") from None
        spec = patch_spec(template, deployment=deployment, keys=keys, dev=dev)
        p.plain.write_text(json.dumps(spec, indent=2) + "\n")
        if remote:
            plain = p.plain.read_text()
            if any(x.hex() in plain for x in (seeds.aura, seeds.grandpa)):     # it is about to leave this machine
                raise ChainError("the chain's public spec holds a validator seed; nothing was sent")
            p.raw.write_text(remote.raw_spec(plain, keys))
        else:
            p.raw.write_text(_run(run, [str(node), "build-spec", "--chain", str(p.plain), "--raw",
                                        "--disable-default-bootnode"], "build-spec --raw").stdout)
        ks = p.keystore(chain_id)
        ks.mkdir(parents=True)
        os.chmod(ks, 0o700)
        for name, content in keystore_entries(seeds, keys).items():
            fd = os.open(ks / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(content)
        if remote:
            from .nodebuild import CHAIN_RECORD, write_node_key
            write_node_key(p.node_key(chain_id))
            (stage / CHAIN_RECORD).write_text(json.dumps(remote.record(), indent=2, sort_keys=True) + "\n")
        else:
            _run(run, [str(node), "key", "generate-node-key", "--base-path", str(stage), "--chain", str(p.raw)],
                 "generate-node-key")
        if not p.node_key(chain_id).exists():
            raise ChainError("generate-node-key wrote no key where the node will look for it")
        os.chmod(p.node_key(chain_id), 0o600)
        public = {"name": deployment, "sudo": keys.sudo_address, "validator": keys.validator_address,
                  "aura": keys.aura_public, "grandpa": keys.grandpa_public}
        if keys.authority != SPLIT:              # a split chain's record stays byte for byte what it was
            public["authority"] = keys.authority
        if keys.runtime_address:                 # the index is deployed before the founding, and must know it
            public["runtime"] = keys.runtime_address
        p.public.write_text(json.dumps(public, indent=2) + "\n")
        if root.exists():
            root.rmdir()                 # empty (checked above)
        os.rename(stage, root)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return final


# ---- talking to the running node -------------------------------------------------------------------

def rpc(url: str, method: str, params: Optional[list] = None, *, timeout: float = 5.0) -> Any:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read())
    if "error" in out:
        raise ChainError(f"{method}: {out['error']}")
    return out["result"]


def _storage_key(pallet: str, item: str) -> str:
    import xxhash

    def twox128(s: str) -> str:
        b = s.encode()
        return xxhash.xxh64(b, seed=0).digest()[::-1].hex() + xxhash.xxh64(b, seed=1).digest()[::-1].hex()
    return "0x" + twox128(pallet) + twox128(item)


@dataclass(frozen=True)
class Info:
    name: str
    genesis: str
    best: int
    finalized: int
    sudo: Optional[str]
    peers: int


def info(url: str, rpc_fn: Optional[Callable] = None) -> Info:
    from substrateinterface.utils.ss58 import ss58_encode
    call = rpc_fn or rpc                       # looked up at call time: a test can stand in for the node
    name = call(url, "system_chain")
    genesis = call(url, "chain_getBlockHash", [0])
    best = int(call(url, "chain_getHeader")["number"], 16)
    fin_hash = call(url, "chain_getFinalizedHead")
    finalized = int(call(url, "chain_getHeader", [fin_hash])["number"], 16)
    raw = call(url, "state_getStorage", [_storage_key("Sudo", "Key")])
    sudo = ss58_encode(bytes.fromhex(raw[2:])[:32], ss58_format=42) if raw else None
    h = call(url, "system_health")
    peers = int(h["peers"]) if isinstance(h, dict) and isinstance(h.get("peers"), int) else 0
    return Info(name=name, genesis=genesis, best=best, finalized=finalized, sudo=sudo, peers=peers)


def public_record(paths: Paths) -> dict:
    try:
        return json.loads(paths.public.read_text())
    except (OSError, ValueError):
        return {}


def add_runtime_address(paths: Paths, keys: ChainKeys) -> bool:
    """Write the runtime key's ADDRESS into the public record of a one-key chain made before it was kept there. False:
    it is there already. The keys must be this chain's; nothing else in the record changes."""
    rec = public_record(paths)
    if rec.get("authority") != keys.authority or not keys.runtime_address or rec.get("sudo") != keys.sudo_address:
        raise ChainError("those words are not this archive's, or it was not made with one key. Nothing was written")
    if rec.get("runtime") == keys.runtime_address:
        return False
    tmp = paths.public.with_name(paths.public.name + ".tmp")
    tmp.write_text(json.dumps({**rec, "runtime": keys.runtime_address}, indent=2) + "\n")
    os.replace(tmp, paths.public)
    return True


def is_ours(paths: Paths, got: Info) -> bool:
    """The chain answering is this deployment's: same spec name, and the same sudo for a chain arann MADE.
    A node that JOINED a chain (A8.2: `keys.public.json` says joined) is checked by name only, with its
    genesis checked by `record_genesis`: until it has synced, it reports the sudo at its own best block —
    the genesis sudo — which on a chain whose sudo was moved later (`set_key`, e.g. to a Ledger) is not
    the sudo recorded from the old node, and the node would be stopped before it could ever sync."""
    rec = public_record(paths)
    if not rec or got.name != rec.get("name"):
        return False
    return True if rec.get("joined") else got.sudo == rec.get("sudo")


def recorded_genesis(paths: Paths) -> Optional[str]:
    try:
        return paths.genesis.read_text().strip() or None
    except OSError:
        return None


def record_genesis(paths: Paths, got: Info) -> str:
    """Called by `up` only. Records on first sight — but only for a chain proven to be ours — and
    returns "recorded" | "same" | "differs" | "not-ours"."""
    if not is_ours(paths, got):
        return "not-ours"
    known = recorded_genesis(paths)
    if known is None:
        paths.genesis.write_text(got.genesis + "\n")
        return "recorded"
    return "same" if known == got.genesis else "differs"


# ---- finality: ONE place for the arithmetic and its words (hybrid H1, docs/hybrid-mode-plan.md §2) ----------

def finality_needed(validators: int) -> int:
    """GRANDPA finalizes a block when more than 2/3 of the validators vote for it: `n - floor((n-1)/3)` must
    be online. 1 needs 1, 2 need both, 3 need all 3, 4 need 3, 7 need 5."""
    if not isinstance(validators, int) or isinstance(validators, bool) or validators < 1:
        raise ValueError(f"a chain has at least one validator, not {validators!r}")
    return validators - (validators - 1) // 3


def finality_warning(validators: int) -> Optional[str]:
    """The warning for a set whose finality waits on EVERY validator while it has more than one (2 and 3),
    else None. A sleeping laptop that is one of them counts as offline."""
    if finality_needed(validators) < validators or validators < 2:
        return None
    if validators == 2:
        return ("2 validators: finality stops whenever either is offline (this laptop sleeping counts). "
                "Blocks keep coming, but nothing new is final until both are back.")
    return (f"{validators} validators: finality needs all {validators} online, so it is less available than one "
            f"validator. Use 1 (always-on) or 4 (one can be away).")


def finality(validators: int) -> dict:
    """Everything any surface says about finality for a validator set of this size."""
    needed = finality_needed(validators)
    return {"validators": validators, "needed": needed, "can_be_away": validators - needed,
            "line": f"finality needs {needed} of {validators} validator{'s' if validators != 1 else ''} online",
            "warning": finality_warning(validators)}


# ---- every node this arann can see (hybrid H1) ---------------------------------------------------------------

MAX_PEERS = 100            # peers listed, at most
MAX_NAME = 64              # characters of a peer's name kept
RPC_TIMEOUT = 3.0          # seconds a single read waits: a dead node costs seconds, not minutes
OTHER_KEYS = ("name", "where", "health")      # what a record-sourced entry may carry into the report


def _hex_int(h: Any) -> Optional[int]:
    try:
        return int(h, 16)
    except (TypeError, ValueError):
        return None


def _clean(s: Any) -> Optional[str]:
    """A name another machine sent us: printable characters only, and short. Never trusted into a terminal."""
    if s is None:
        return None
    t = "".join(ch for ch in str(s) if ch.isprintable())
    return t[:MAX_NAME]


def _health(best: Optional[int], fin: Optional[int], peers: Optional[int], syncing: Optional[bool],
            should_have_peers: Optional[bool], *, max_gap: int = 5) -> str:
    if syncing:
        return "syncing"
    if should_have_peers and peers == 0:
        return "no peers"
    if best is not None and fin is not None and best - fin > max_gap:
        return f"finality {best - fin} blocks behind"
    return "ok"


def _finality_state(best: Optional[int], fin: Optional[int], syncing: Optional[bool], *, max_gap: int = 5,
                    isolated: bool = False) -> str:
    """Is the chain finalizing NOW, read from what it did (the gap between the best and the finalized block), not
    from who says they are validators: "ok", "stalled" (the gap is wider than a voter being late), "syncing" (this
    node is catching up, so its figures are old) or "unknown"."""
    if syncing:
        return "syncing"
    if best is None or fin is None or isolated:
        return "unknown"        # an isolated node's head may be frozen: the gap proves nothing
    return "ok" if best - fin <= max_gap else "stalled"


def _try(rpc_fn: Callable, url: str, method: str, params: Optional[list] = None) -> Any:
    try:
        return rpc_fn(url, method, params)
    except Exception:  # noqa: BLE001 — an RPC this node does not offer is "unknown", never a failure
        return None


def _read_node(url: str, rpc_fn: Callable, *, where: str, name: Optional[str], validators: Optional[list[str]],
               account: Optional[str], answering: bool) -> tuple[dict, Info]:
    """One node read over its own RPC (raises when it does not answer). `validates` is None when neither its
    account nor its roles are known: never False from silence."""
    i = info(url, rpc_fn)
    roles = _try(rpc_fn, url, "system_nodeRoles")
    health = _try(rpc_fn, url, "system_health")
    health = health if isinstance(health, dict) else {}
    local_id = _try(rpc_fn, url, "system_localPeerId")
    in_set = bool(account and validators and account in validators)
    if account and validators is not None:
        validates: Optional[bool] = in_set
    elif isinstance(roles, list):
        validates = "Authority" in roles
    else:
        validates = None
    node = {"name": _clean(name or where), "where": where,
            "role": None if validates is None else ("validator" if validates else "node"),
            "validates": validates, "best": i.best, "finalized": i.finalized, "peers": i.peers,
            "peer_id": _clean(local_id), "account": account if in_set else None, "answering": answering,
            "syncing": bool(health.get("isSyncing")),
            "health": _health(i.best, i.finalized, i.peers, health.get("isSyncing"), health.get("shouldHavePeers"))}
    return node, i


def nodes(url: str, *, rpc_fn: Optional[Callable] = None, validators: Optional[list[str]] = None,
          answering: str = "this machine", answering_name: Optional[str] = None,
          account: Optional[str] = None, other_nodes: Optional[list[dict]] = None,
          extra: Optional[list[dict]] = None) -> dict:
    """The nodes of the chain as seen from here. Reads only.

    `url` is the node arann talks to (`answering` says where it runs: "this machine", or "GCE VM <name>";
    `account` is its validator account when its machine knows it, a public address). `extra` are other nodes
    arann can reach by their own RPC, each `{url, where, name, account}`: each is read the same way, and a
    peer a node lists that is one of them is not counted twice (matched by peer id). `other_nodes` are nodes
    arann knows only from its own records (the placement's VM), `{name, where, health}` and nothing else: they
    are listed as not seen. Peers come from `system_peers`, which is UNSAFE RPC: a node run with
    --rpc-methods safe (arann's own) does not offer it, and then only each node's connected-peer COUNT is known.
    Every figure a node did not give is None, never a guess."""
    rpc_fn = rpc_fn or (lambda u, m, p=None: rpc(u, m, p, timeout=RPC_TIMEOUT))
    me, i = _read_node(url, rpc_fn, where=answering, name=answering_name, validators=validators,
                       account=account, answering=True)
    out = [me]
    known = {me["peer_id"]} if me["peer_id"] else set()
    for e in extra or []:
        try:
            n, _ = _read_node(e["url"], rpc_fn, where=e.get("where") or "another machine", name=e.get("name"),
                              validators=validators, account=e.get("account"), answering=False)
        except Exception:  # noqa: BLE001 — a node that does not answer is a row, not a failure
            out.append({"name": _clean(e.get("name") or e.get("where")), "where": e.get("where"), "role": None,
                        "validates": None, "best": None, "finalized": None, "peers": None, "peer_id": None,
                        "account": None, "answering": False, "syncing": False, "health": "not answering"})
            continue
        if n["peer_id"] and n["peer_id"] in known:
            continue                                  # the same node reached twice
        if n["peer_id"]:
            known.add(n["peer_id"])
        out.append(n)
    peers_raw = _try(rpc_fn, url, "system_peers")
    listed = isinstance(peers_raw, list)
    for p in (peers_raw if listed else [])[:MAX_PEERS]:
        if not isinstance(p, dict) or not p.get("peerId") or _clean(p.get("peerId")) in known:
            continue
        pid = _clean(p.get("peerId"))
        if not pid:
            continue
        known.add(pid)
        auth = str(p.get("roles") or "").upper() == "AUTHORITY"
        best = p.get("bestNumber")
        out.append({"name": pid, "where": "another machine", "role": "validator" if auth else "node",
                    "validates": auth, "best": best if isinstance(best, int) and not isinstance(best, bool) else _hex_int(best),
                    "finalized": None, "peers": None, "peer_id": pid, "account": None, "answering": False,
                    "syncing": False, "health": "connected"})
    for o in other_nodes or []:
        out.append({"best": None, "finalized": None, "peers": None, "peer_id": None, "account": None,
                    "answering": False, "syncing": False, "validates": None, "role": None, "health": "not seen from here",
                    **{k: _clean(o.get(k)) for k in OTHER_KEYS if k in o}})
    vals = validators or None                      # an empty Vec is as unknown as none
    fin = finality(len(vals)) if vals else None
    out_fin = None
    if fin:
        running = sum(1 for n in out if n["validates"] and n["health"] not in ("not seen from here", "not answering"))
        out_fin = {**fin, "validating_seen": min(running, len(vals)), "peers_listed": listed,
                   "state": _finality_state(i.best, i.finalized, me["syncing"],
                                            isolated=me["health"] == "no peers")}
    return {"chain": i.name, "genesis": i.genesis, "best": i.best, "finalized": i.finalized, "syncing": me["syncing"],
            "validators": vals, "finality": out_fin, "nodes": out}


def render_nodes(rep: dict) -> str:
    """The text of `arann chain nodes`."""
    asof = " (syncing: as of the block this node has reached)" if rep.get("syncing") else ""
    lines = [f"{_clean(rep['chain'])}  best {rep['best']}, finalized {rep['finalized']}{asof}", ""]
    for n in rep["nodes"]:
        tag = "validator" if n["validates"] else ("node" if n["validates"] is False else "node?")
        mark = "  <- answering here" if n.get("answering") else ""
        fin = "" if n.get("finalized") is None else f", finalized {n['finalized']}"
        best = "" if n.get("best") is None else f"best {n['best']}{fin}, "
        who = n.get("name") if n.get("name") != n.get("where") else ""
        lines.append(f"  {n.get('where') or '?':<26} {tag:<10} {best}{n.get('health')}{mark}"
                     + (f"\n    {who}" if who else ""))
    f = rep["finality"]
    lines.append("")
    if rep["validators"] is None or f is None:
        lines.append("validators: unknown (the ValidatorSet storage is missing, empty or unreadable)")
    else:
        lines.append(f"validators ({len(rep['validators'])}): " + ", ".join(rep["validators"]))
        seen = (f"{f['validating_seen']} node(s) seen running as validators" if f["peers_listed"] else
                "this node lists no peers (its RPC is the safe set), so other machines' nodes are not named")
        lines.append(f["line"] + "; " + seen)
        if f["state"] == "stalled":
            lines.append(f"  FINALITY IS STALLED: the finalized block is {rep['best'] - rep['finalized']} behind the "
                         f"best. At least {f['needed']} validators must be online; check the validators' machines.")
        elif f["state"] == "ok":
            lines.append("  finalized is keeping up with the best block this node sees (it cannot tell a halted chain from a quiet one)")
        if f["warning"]:
            lines.append(f"WARNING: {f['warning']}")
    return "\n".join(lines)
