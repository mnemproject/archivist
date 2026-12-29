"""Hand a chain's validation to a new node, and take the old validators away (A8.3,
docs/arann-move-build-plan.md §3.3, §3.6, §4).

The chain never stops. A new node (A8.2: `joinnode`, synced, with validator node n's keystore) becomes a
validator, then the old validators are removed, one at a time:

  add      1. fund the new validator account from //sudo (it pays its own setKeys fee)   signed by sudo
           2. `session.setKeys` with its Aura and GRANDPA public keys                    signed by the new validator
           3. `sudo(validatorSet.addValidator(new))`                                     signed by sudo
           then wait: its keys enter the Aura and GRANDPA authority sets at a session change, it authors a
           block, and finality advances past that block.
  remove   for each old validator: `sudo(validatorSet.removeValidator(old))`, then wait until its keys
           have left both authority sets and finality advances without it. Never the last validator,
           never a validator that is staying, never before the new one is authoring.

THE PERSON'S WORD. Every batch of chain writes is shown first (`ask(text) -> bool`) and nothing is signed
on anything but a yes. The keys sign in memory only, rebuilt from the words for the call (`//sudo`, and
the new validator's Aura key from `keys.validator_seeds(phrase, node)`); nothing is written.

RESUMING. Before each write the chain's FINALIZED state is read: a write whose effect is already there is
skipped (the account holds the funds, its next keys are these keys, it is in the set, it is not in the
set). So a kill between any two writes resumes without repeating one that landed. A write that fails is
checked again the same way: if its effect is there after all (a resubmitted add that met `AlreadyValidator`,
a nonce already used by the killed run's pending copy), it counts as done. Each write's dispatch result is
checked, including the inner result of a `sudo` call (a failed inner call is a successful extrinsic with
`Sudid { sudo_result: Err }`), and its finality is waited for with a deadline that says what to check.

FINALITY IS THE HAZARD. With two validators, GRANDPA needs both votes. So the handover refuses to begin
unless the new node is running as a validator with its keys and synced (`ready`), refuses to remove
anything unless finality is moving now and the staying validators are finality voters at the finalized
head, and reports an old validator removed only once its keys are gone from the authority sets AT THE
FINALIZED HEAD and finality has moved on again under the new voters. Stopping the old node any earlier
would leave the block that changes the voters needing a vote that never comes.

`ChainOps` is everything the handover needs from a chain; `SubstrateChain` speaks it over the node's RPC
(substrate-interface), and the tests use a chain double that runs sessions, authorities and finality.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Optional, Protocol

from .chain import UNIT, ChainError

#: what the new validator account is given for its own fees (setKeys); the rest stays with sudo
FUND = 1 * UNIT
Ask = Callable[[str], bool]
Say = Callable[[str], None]


class Declined(RuntimeError):
    """The person did not say yes; nothing was signed."""


class NotYet(RuntimeError):
    """The chain has not reached the state waited for yet (a session change takes up to two sessions)."""


@dataclass(frozen=True)
class Call:
    module: str
    function: str
    params: dict
    sudo: bool = False               # wrapped in Sudo.sudo, signed by the sudo key

    def describe(self) -> str:
        inner = f"{self.module}.{self.function}({', '.join(f'{k}={v}' for k, v in self.params.items())})"
        return f"sudo({inner})" if self.sudo else inner


class ChainOps(Protocol):
    """Every READ is of the chain's state at its FINALIZED head, except `best` and `author_of`: a write
    that is only in a best block may still be dropped, and GRANDPA's voters change only once the block
    that changes them is final."""
    def sudo_key(self) -> Optional[str]: ...
    def validators(self) -> list[str]: ...
    def next_keys(self, account: str) -> Optional[dict]: ...
    def free_balance(self, account: str) -> int: ...
    def aura_authorities(self) -> list[str]: ...
    def grandpa_authorities(self) -> list[str]: ...
    def best(self) -> int: ...
    def finalized(self) -> int: ...
    def author_of(self, block: int) -> Optional[str]: ...
    def submit(self, call: Call, signer) -> str: ...


@dataclass(frozen=True)
class NewValidator:
    node: int
    account: str
    aura: str          # 0x-hex public key
    grandpa: str       # 0x-hex public key


NOT_THEIRS = "these words are not this chain's: their sudo is not the chain's sudo"


def _signers(phrase: str, node: int, chain_sudo: str):
    """(sudo keypair, the new validator's keypair, its public facts) — in memory only."""
    from substrateinterface import Keypair, KeypairType

    from .keys import _normal, derive, sudo_keypair, validator_seeds
    words = _normal(phrase)
    keys = derive(words, node=node)
    seeds = validator_seeds(words, node=node)
    sudo = sudo_keypair(words, chain_sudo)
    if sudo is None:
        raise ChainError(NOT_THEIRS)
    val = Keypair.create_from_seed(seeds.aura.hex(), crypto_type=KeypairType.SR25519, ss58_format=42)
    if val.ss58_address != keys.validator_address:
        raise ChainError("the validator key does not match its address")          # a derivation bug, not the person's
    return sudo, val, NewValidator(node=node, account=keys.validator_address, aura=keys.aura_public,
                                   grandpa=keys.grandpa_public)


def _norm(h: Optional[str]) -> Optional[str]:
    return h.lower() if isinstance(h, str) else h


def pending_adds(ops: ChainOps, new: NewValidator) -> list[str]:
    """The add writes whose effect is not final on chain yet, in order: fund, set-keys, add."""
    out = []
    if ops.free_balance(new.account) < FUND // 2:
        out.append("fund")
    nk = ops.next_keys(new.account) or {}
    if _norm(nk.get("aura")) != _norm(new.aura) or _norm(nk.get("grandpa")) != _norm(new.grandpa):
        out.append("set-keys")
    if new.account not in ops.validators():
        out.append("add")
    return out


def finality_moving(ops: ChainOps, *, max_gap: int = 5) -> dict:
    """Finality is close behind the best block: every voter is voting now."""
    best, fin = ops.best(), ops.finalized()
    if best - fin > max_gap:
        raise ChainError(f"finality is {best - fin} blocks behind (best {best}, finalized {fin}): a finality voter "
                         f"is not voting. Check that every validator's node is running and connected "
                         f"(arann where on each side) before changing the validator set")
    return {"best": best, "finalized": fin}


def _after_add(ops: ChainOps, account: str) -> str:
    """What finality needs once `account` is in the set: the one arithmetic (chain.finality), with its warning."""
    from .chain import finality
    f = finality(len(set(ops.validators()) | {account}))
    return f"{f['line']}." + (f" WARNING: {f['warning']}" if f["warning"] else "")


def add_validator(ops: ChainOps, *, phrase: str, node: int, ask: Ask, ready: Callable[[], dict],
                  say: Say = print) -> dict:
    """Make validator node `node` a validator: the writes not on chain yet, after one yes for all of them.
    `ready()` must confirm the new node can vote (running as a validator, its keystore written, synced,
    connected); once it is in the set, finality needs it."""
    if not isinstance(node, int) or isinstance(node, bool) or node < 2:
        raise ChainError("node 1 is the chain's first validator; a node added in a move is 2 or higher")
    sudo, val, new = _signers(phrase, node, ops.sudo_key())
    if ops.sudo_key() != sudo.ss58_address:
        raise ChainError("these words are not this chain's: their sudo is not the chain's sudo")
    todo = pending_adds(ops, new)
    calls = {
        "fund": (Call("Balances", "transfer_keep_alive", {"dest": new.account, "value": FUND}), sudo),
        "set-keys": (Call("Session", "set_keys", {"keys": {"aura": new.aura, "grandpa": new.grandpa}, "proof": "0x"}),
                     val),
        "add": (Call("ValidatorSet", "add_validator", {"who": new.account}, sudo=True), sudo),
    }
    landed: dict = {}
    checks: dict = {}
    if todo:
        checks = {"new_node": ready(), "finality": finality_moving(ops)}
        text = (f"Make node {node} ({new.account}) a validator. These chain writes will be signed:\n"
                + "\n".join(f"  - {calls[t][0].describe()}  (signed by "
                            f"{'sudo' if calls[t][1] is sudo else 'the new validator'})" for t in todo)
                + f"\nFrom the session change after this, {_after_add(ops, new.account)}")
        if not ask(text):
            raise Declined("not signed: the person did not say yes")
        for t in todo:
            if t not in pending_adds(ops, new):          # landed since we looked (a resumed move)
                continue
            call, signer = calls[t]
            say(f"  signing {call.describe()}")
            try:
                landed[t] = ops.submit(call, signer)
            except Exception:
                if t in pending_adds(ops, new):          # not there after all: a real failure
                    raise
                landed[t] = "already on chain"
    return {"node": node, "account": new.account, "aura": new.aura, "grandpa": new.grandpa,
            "writes": landed, "checks": checks,
            "already_on_chain": [t for t in ("fund", "set-keys", "add") if t not in todo]}


def authoring(ops: ChainOps, new: dict, *, since_block: int, window: int = 50) -> dict:
    """Raises NotYet until the new validator's keys are in both authority sets at the FINALIZED head, it
    has authored a block after `since_block`, and finality has passed that block (which needs its vote)."""
    if _norm(new["aura"]) not in {_norm(a) for a in ops.aura_authorities()}:
        raise NotYet("the new validator's Aura key is not an authority yet (it joins at a session change)")
    if _norm(new["grandpa"]) not in {_norm(g) for g in ops.grandpa_authorities()}:
        raise NotYet("the new validator's GRANDPA key is not a finality voter yet")
    best = ops.best()
    authored = None
    for n in range(max(since_block + 1, best - window), best + 1):
        if ops.author_of(n) == new["account"]:
            authored = n
            break
    if authored is None:
        raise NotYet("the new validator has not authored a block yet")
    fin = ops.finalized()
    if fin < authored:
        raise NotYet(f"finality ({fin}) has not passed the new validator's block {authored} yet")
    return {"authored": authored, "finalized": fin}


def remove_validators(ops: ChainOps, *, phrase: str, keep: list[str], ask: Ask, wait: Callable[[str], None],
                      leaving: Optional[list[str]] = None, say: Say = print) -> dict:
    """Remove every validator not in `keep`, ONE AT A TIME, after one yes for the list: each removal is
    followed by `wait(account)`, which must return only once that validator is gone (see `removed`).

    `leaving` is what the caller saved BEFORE the first removal (every account it is removing): an account
    already out of the set is still waited for, so a run killed after its removal landed but before it had
    left the authority sets does not end early. In any case it ends only when no key but `keep`'s is an
    Aura authority or a GRANDPA voter at the finalized head."""
    from .keys import sudo_keypair
    sudo = sudo_keypair(phrase, ops.sudo_key())
    if sudo is None:
        raise ChainError(NOT_THEIRS)
    current = ops.validators()
    if not keep:
        raise ChainError("nothing to keep: removing every validator would stop the chain")
    missing = [k for k in keep if k not in current]
    if missing:
        raise ChainError(f"{', '.join(missing)} is not a validator yet; add it before removing the others")
    auras = {_norm(a) for a in ops.aura_authorities()}
    grandpas = {_norm(g) for g in ops.grandpa_authorities()}
    idle = [k for k in keep if _norm((ops.next_keys(k) or {}).get("aura")) not in auras
            or _norm((ops.next_keys(k) or {}).get("grandpa")) not in grandpas]
    if idle:
        raise ChainError(f"{', '.join(idle)} is in the set but not yet an authority and a finality voter at the "
                         f"finalized head; wait for the session change")
    old = [v for v in current if v not in keep]
    done: dict = {}
    landed = [v for v in (leaving or []) if v not in keep and v not in current]
    for v in landed:                                     # removed by an earlier run: wait until it has left
        say(f"  {v} was removed earlier; waiting until it has left the authority sets")
        wait(v)
    if not old:
        _only_kept_vote(ops, keep)
        return {"removed": done, "kept": keep, "waited": landed}
    moving = finality_moving(ops)
    text = ("Remove the old validators from the chain, one at a time (each waits until the chain has finalized "
            "without it before the next):\n"
            + "\n".join(f"  - sudo(ValidatorSet.remove_validator(who={v}))  (signed by sudo)" for v in old)
            + "\nKeep every old node running until arann says it has left.")
    if not ask(text):
        raise Declined("not signed: the person did not say yes")
    for v in old:
        now = ops.validators()
        if v in now:
            if len(now) <= 1:
                raise ChainError("refusing to remove the chain's last validator")
            finality_moving(ops)
            say(f"  signing sudo(ValidatorSet.remove_validator(who={v}))")
            try:
                done[v] = ops.submit(Call("ValidatorSet", "remove_validator", {"who": v}, sudo=True), sudo)
            except Exception:
                if v in ops.validators():
                    raise
                done[v] = "already on chain"
        wait(v)
    _only_kept_vote(ops, keep)
    return {"removed": done, "kept": keep, "finality": moving, "waited": landed}


def _only_kept_vote(ops: ChainOps, keep: list[str]) -> None:
    """No key but `keep`'s is an Aura authority or a GRANDPA voter at the finalized head."""
    kept = [ops.next_keys(k) or {} for k in keep]
    aura = {_norm(k.get("aura")) for k in kept}
    grandpa = {_norm(k.get("grandpa")) for k in kept}
    extra = [a for a in ops.aura_authorities() if _norm(a) not in aura] + \
            [g for g in ops.grandpa_authorities() if _norm(g) not in grandpa]
    if extra:
        raise ChainError(f"{len(extra)} key(s) other than the kept validators' still author or vote at the "
                         f"finalized head; an old validator has not left yet — keep its node running and run "
                         f"the step again")


def removed(ops: ChainOps, account: str, old_keys: dict, *, seen: dict) -> dict:
    """Raises NotYet until `account` has really left: out of the validator set, its keys gone from both
    authority sets AT THE FINALIZED HEAD (so the block that changed the voters is final), and finality has
    advanced again after that under the new voters. `seen` is the caller's dict, kept across polls."""
    if account in ops.validators():
        raise NotYet(f"{account} is still in the validator set")
    if old_keys.get("aura") and _norm(old_keys["aura"]) in {_norm(a) for a in ops.aura_authorities()}:
        raise NotYet(f"{account}'s Aura key is still an authority at the finalized head")
    if old_keys.get("grandpa") and _norm(old_keys["grandpa"]) in {_norm(g) for g in ops.grandpa_authorities()}:
        raise NotYet(f"{account}'s GRANDPA key is still a finality voter at the finalized head")
    fin = ops.finalized()
    if "gone_at" not in seen:
        seen["gone_at"] = fin
        raise NotYet("its keys are gone at the finalized head; waiting for one more finalization without it")
    if fin <= seen["gone_at"]:
        raise NotYet("finality has not advanced since its keys left")
    return {"account": account, "left_at": seen["gone_at"], "finalized": fin}


def wait_for(check: Callable[[], dict], *, timeout: float, every: float = 6.0,
             sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> dict:
    """Poll `check` until it stops raising NotYet; ChainError (anything else) ends it at once."""
    deadline = clock() + timeout
    while True:
        try:
            return check()
        except NotYet:
            if clock() >= deadline:
                raise
            sleep(every)


def new_node_ready(*, rpc_url: str, rpc: Callable, chain_root, node: int) -> Callable[[], dict]:
    """The `ready` check for a new node on THIS machine: its joined record says validator node `node`, its
    keystore holds node `node`'s two entries (names only; nothing is read), and the node itself says it is
    an authority, synced and connected (safe RPC only)."""
    from pathlib import Path

    from . import joinnode
    from .chain import Paths

    def check() -> dict:
        rec = joinnode.record(Path(chain_root))
        if rec.get("validator_node") != node:
            raise ChainError(f"the new node's keystore is not written for node {node} yet (the rekey step)")
        ks = Paths(Path(chain_root)).keystore(rec["id"])
        pub = joinnode._public(Path(chain_root))
        want = {b"aura".hex() + str(pub.get("aura", ""))[2:], b"gran".hex() + str(pub.get("grandpa", ""))[2:]}
        have = set(os_listdir(ks))
        if not want <= have:
            raise ChainError(f"the new node's keystore {ks} does not hold node {node}'s keys")
        roles = rpc(rpc_url, "system_nodeRoles", None) or []
        if "Authority" not in roles:
            raise ChainError("the new node is not running as a validator (restart it after the rekey step: "
                             "arann down/up)")
        health = rpc(rpc_url, "system_health", None) or {}
        if health.get("isSyncing") or int(health.get("peers") or 0) < 1:
            raise ChainError("the new node is still syncing or has no peers; wait, and check the tunnel")
        return {"roles": roles, "peers": int(health.get("peers") or 0)}
    return check


def os_listdir(path) -> list[str]:
    import os
    try:
        return os.listdir(path)
    except OSError:
        return []


# ---- over RPC ---------------------------------------------------------------------------------------

def sudid_error(events) -> Optional[str]:
    """The inner dispatch error of a `Sudo.sudo` call from its events, or None when it succeeded."""
    for ev in events or []:
        e = getattr(ev, "value", ev)
        e = e.get("event", e) if isinstance(e, dict) else e
        if not isinstance(e, dict):
            continue
        if e.get("module_id") == "Sudo" and e.get("event_id") == "Sudid":
            attrs = e.get("attributes") or {}
            result = attrs.get("sudo_result", attrs) if isinstance(attrs, dict) else attrs
            if isinstance(result, dict) and "Err" in result:
                return str(result["Err"])
    return None


def decode_grandpa_authorities(raw_hex: str) -> list[str]:
    """`Vec<(ed25519 public [u8;32], weight u64)>` as SCALE (the GrandpaApi answer): the public keys."""
    data = bytes.fromhex(raw_hex[2:] if raw_hex.startswith("0x") else raw_hex)
    mode = data[0] & 0b11
    if mode == 0:
        n, off = data[0] >> 2, 1
    elif mode == 1:
        n, off = int.from_bytes(data[:2], "little") >> 2, 2
    elif mode == 2:
        n, off = int.from_bytes(data[:4], "little") >> 2, 4
    else:
        raise ChainError("the GRANDPA authority list is too long to be one")
    if len(data) != off + 40 * n:
        raise ChainError("the GRANDPA authority list does not decode")
    return ["0x" + data[off + 40 * i: off + 40 * i + 32].hex() for i in range(n)]


class SubstrateChain:
    """`ChainOps` over a node's websocket RPC (`ws://127.0.0.1:9944` on arann). Reads are at the finalized
    head; a write waits for inclusion, then for finality within `final_timeout` seconds."""

    def __init__(self, url: str, *, final_timeout: float = 300.0, answer_timeout: float = 120.0):
        from substrateinterface import SubstrateInterface
        # a receive timeout on the socket: substrate-interface's watch for a write's inclusion otherwise
        # waits forever on a status it does not handle (invalid, usurped, future) or a closed subscription
        self.si = SubstrateInterface(url=url, ss58_format=42, ws_options={"timeout": answer_timeout})
        self.final_timeout = final_timeout

    def _fin_hash(self) -> str:
        return self.si.get_chain_finalised_head()

    def _q(self, module: str, item: str, params=None):
        return self.si.query(module, item, params or [], block_hash=self._fin_hash()).value

    def sudo_key(self) -> Optional[str]:
        return self._q("Sudo", "Key")

    def validators(self) -> list[str]:
        return list(self._q("ValidatorSet", "Validators") or [])

    def next_keys(self, account: str) -> Optional[dict]:
        return self._q("Session", "NextKeys", [account])

    def free_balance(self, account: str) -> int:
        return int(((self._q("System", "Account", [account]) or {}).get("data") or {}).get("free") or 0)

    def aura_authorities(self) -> list[str]:
        return [a if isinstance(a, str) else str(a) for a in (self._q("Aura", "Authorities") or [])]

    def grandpa_authorities(self) -> list[str]:
        """From pallet-grandpa's `Authorities` storage at the finalized head; on a runtime without it, from
        the GrandpaApi runtime call at the same block (substrate-interface's own `runtime_call` does not know
        GrandpaApi, so the call is made and decoded here)."""
        fin = self._fin_hash()
        try:
            got = self.si.query("Grandpa", "Authorities", [], block_hash=fin).value
        except Exception:  # noqa: BLE001 — no such storage in this runtime's metadata
            got = None
        if got:
            return [g[0] if isinstance(g, (list, tuple)) else g for g in got]
        raw = self.si.rpc_request("state_call", ["GrandpaApi_grandpa_authorities", "0x", fin])["result"]
        return decode_grandpa_authorities(raw)

    def best(self) -> int:
        return int(self.si.get_block_header()["header"]["number"])

    def finalized(self) -> int:
        return int(self.si.get_block_header(block_hash=self._fin_hash())["header"]["number"])

    def author_of(self, block: int) -> Optional[str]:
        got = self.si.get_block(block_number=block, include_author=True)
        return (got or {}).get("author")

    def submit(self, call: Call, signer) -> str:
        from substrateinterface.exceptions import SubstrateRequestException
        c = self.si.compose_call(call_module=call.module, call_function=call.function, call_params=call.params)
        if call.sudo:
            c = self.si.compose_call(call_module="Sudo", call_function="sudo", call_params={"call": c})
        ext = self.si.create_signed_extrinsic(call=c, keypair=signer)
        try:
            from websocket import WebSocketTimeoutException
        except ImportError:  # pragma: no cover — substrate-interface depends on websocket-client
            WebSocketTimeoutException = TimeoutError
        try:
            receipt = self.si.submit_extrinsic(ext, wait_for_inclusion=True)
        except SubstrateRequestException as e:
            raise ChainError(f"{call.describe()} was not accepted: {e}. If an earlier attempt is still pending, "
                             f"wait a minute and run the move again") from None
        except (WebSocketTimeoutException, TimeoutError):
            raise ChainError(f"no word from the node about {call.describe()}; run the move again — it reads the "
                             f"chain first and signs only what is not there") from None
        if not receipt.is_success:
            raise ChainError(f"{call.describe()} failed: {receipt.error_message}")
        if call.sudo:
            err = sudid_error(receipt.triggered_events)
            if err:
                raise ChainError(f"{call.describe()} failed inside sudo: {err}")
        number = int(self.si.get_block_header(block_hash=receipt.block_hash)["header"]["number"])
        deadline = time.monotonic() + self.final_timeout
        while self.finalized() < number:
            if time.monotonic() >= deadline:
                raise ChainError(f"{call.describe()} is in block {number} but not final after "
                                 f"{self.final_timeout:.0f} s: finality has stalled. Every validator's node must be "
                                 f"running and connected (arann where); the move continues once it is")
            time.sleep(3)
        if self.si.get_block_hash(number) != receipt.block_hash:
            # the block it was in did not become final: whether it landed is decided by re-reading the effect
            raise ChainError(f"{call.describe()} was in block {receipt.block_hash}, which did not become final")
        return receipt.block_hash
