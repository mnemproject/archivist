"""A new runtime tried on a COPY of the chain before it is ever put on the real one.

`System.set_code` cannot be taken back, and with one validator a runtime that panics stops the chain for good. So:

  copy    every key and value of the live chain at one finalised block, read over its RPC. Chain state is what every
          node of the chain holds: no key, and nothing sealed is opened. The new runtime takes the old one's place. The
          block numbers, the clock and the validator are the genesis's own, with Substrate's PUBLIC test key as the
          validator, so the copy can make blocks and the real validator's keys are never needed.
  try     a temporary VM starts it with the new node (nodebuild `try`). The runtime version the state was last used
          with stays the live one, so the first block runs exactly the migrations the real upgrade would run.
  judge   the version it ran, blocks made and finalised, and no kind of record with fewer entries than before.

What this does not prove: anything that depends on the real validator's keys, on several validators, or on the chain's
age in blocks; and that a value whose shape changed reads the same. It counts entries, it does not compare them.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Optional

from . import chain

FORMAT = "arann-chain-rehearsal/1"
PAGE, VALUES = 1000, 200
CODE = "0x" + b":code".hex()
CHILD = "0x" + b":child_storage:".hex()
_HEX = re.compile(r"0x(?:[0-9a-f]{2})*")
#: Substrate's well-known //Alice: sr25519 (account and block author) and ed25519 (finality voter). Public everywhere.
ALICE = "d43593c715fdd31c61141abd04a99fd6822c8558854ccde39a5684e7a56da27d"
ALICE_GRANDPA = "88dc3417d5058ec4b4503e0c12ea1a0a89be200fe98922423d4334014fa6b0ee"
#: these start again in the copy, from the chain's own genesis; the two kinds of `KEPT` in them come from the live chain
FRESH = ("System", "Timestamp", "Aura", "Grandpa", "Session", "ValidatorSet")
KEPT = (("System", "Account"), ("System", "LastRuntimeUpgrade"))


class RehearsalError(RuntimeError):
    """The new runtime was not shown to work on a copy. Nothing was done to the real chain."""


def _twox128(s: str) -> str:
    return chain._storage_key(s, "")[2:34]


def read_state(url: str, *, rpc: Optional[Callable] = None) -> "tuple[dict, str]":
    """({key: value}, the finalised block's hash): the whole state at ONE block, so it is of one moment."""
    call = rpc or (lambda u, m, p=None: chain.rpc(u, m, p, timeout=60.0))
    at = call(url, "chain_getFinalizedHead")
    keys: list = []
    while True:
        page = call(url, "state_getKeysPaged", ["0x", PAGE, keys[-1] if keys else None, at])
        if keys and page and page[0] <= keys[-1]:
            raise RehearsalError("the chain listed its records out of order; try again")
        keys += page
        if len(page) < PAGE:
            break
    top: dict = {}
    for i in range(0, len(keys), VALUES):
        got = call(url, "state_queryStorageAt", [keys[i:i + VALUES], at])
        for k, v in (pair for change in got for pair in change["changes"]):
            top[k] = v
    if set(top) != set(keys) or not all(isinstance(v, str) and _HEX.fullmatch(v) and _HEX.fullmatch(k)
                                        for k, v in top.items()):
        raise RehearsalError("the chain's records could not all be read; try again")
    return top, at


def counts(keys) -> dict:
    """{kind of record: entries}: a kind is the first 32 bytes of a key, its pallet and item."""
    out: dict = {}
    for k in keys:
        out[k[:66]] = out.get(k[:66], 0) + 1
    return out


def _one(top: dict, pallet: str, item: str, size: int) -> str:
    v = top.get(chain._storage_key(pallet, item)) or ""
    if not v.startswith("0x04") or len(v) != 4 + 2 * size:
        raise RehearsalError(f"this chain's genesis does not name one validator the way arann writes it ({pallet}.{item})")
    return v[4:]


def _rekey(key: str, swap: dict) -> str:
    """A map key whose data names the validator, with its hash made again for the test key."""
    data = key[66:]
    if not any(old in data for old in swap):
        return key
    import xxhash
    raw = bytes.fromhex(data)
    for size, hasher in ((8, lambda b: xxhash.xxh64(b, seed=0).digest()[::-1]),
                         (16, lambda b: hashlib.blake2b(b, digest_size=16).digest())):
        if hasher(raw[size:]) == raw[:size]:
            plain = raw[size:].hex()
            for old, new in swap.items():
                plain = plain.replace(old, new)
            return key[:66] + hasher(bytes.fromhex(plain)).hex() + plain
    raise RehearsalError("a record of the genesis names the validator in a way arann cannot copy")


def make_copy(live: dict, genesis: dict, wasm: bytes) -> dict:
    """The raw spec of the copy. `genesis`: this chain's own raw spec. Pure."""
    try:
        first = genesis["genesis"]["raw"]["top"]
    except (KeyError, TypeError):
        raise RehearsalError("this chain's raw spec is not one arann made") from None
    if any(k.startswith(CHILD) for k in live):
        raise RehearsalError("this chain keeps child records, which this rehearsal does not copy")
    if CODE not in live:
        raise RehearsalError("the chain's records hold no runtime")
    validator = _one(first, "ValidatorSet", "Validators", 32)
    aura = _one(first, "Aura", "Authorities", 32)
    grandpa = _one(first, "Grandpa", "Authorities", 40)[:64]
    swap = {validator: ALICE, aura: ALICE, grandpa: ALICE_GRANDPA}

    def swapped(text: str) -> str:
        for old, new in swap.items():
            text = text.replace(old, new)
        return text
    pallets = {"0x" + _twox128(p) for p in FRESH}
    kept = {chain._storage_key(p, i) for p, i in KEPT}
    # a pallet's own note of which layout its records have: always the live one, or a migration runs twice or never
    layout = _twox128(":__STORAGE_VERSION__:")

    def fresh(k: str) -> bool:
        return k[:34] in pallets and k[:66] not in kept and k[34:66] != layout
    top = {k: v for k, v in live.items() if not fresh(k)}
    top |= {_rekey(k, swap): swapped(v) for k, v in first.items() if fresh(k)}
    top[CODE] = "0x" + wasm.hex()
    return {**{k: v for k, v in genesis.items() if k != "genesis"}, "name": f"copy of {genesis.get('name')}",
            "id": f"{genesis.get('id')}_copy", "protocolId": f"{genesis.get('id')}_copy", "bootNodes": [],
            "telemetryEndpoints": None, "genesis": {"raw": {"top": top, "childrenDefault": {}}}}


def judge(report: Any, before: dict, *, spec_name: str, spec_version: int) -> dict:
    """The rehearsal's result in a few facts, for the upgrade record; raises when it does not show the runtime works.
    `before`: `counts` of the live state the copy was made from, taken on THIS machine."""
    try:
        items = {str(k): int(v) for k, v in report["items"].items()}
        ran, best, final = (report["spec_name"], report["spec_version"]), int(report["best"]), int(report["finalized"])
        if report["format"] != FORMAT:
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise RehearsalError("the rehearsal's report is not one arann can read") from None
    if ran != (spec_name, spec_version):
        raise RehearsalError("the copy ran another runtime than the one to be tried")
    if best < 20 or final < 10:
        raise RehearsalError("the copy did not make and finalise enough blocks")
    pallets = {"0x" + _twox128(p) for p in FRESH}
    kept = {chain._storage_key(p, i) for p, i in KEPT}
    # a block's own scratch records (its digest, its events) come and go; every other kind may grow, never shrink
    lost = {k: (n, items.get(k, 0)) for k, n in before.items()
            if items.get(k, 0) < n and (k[:34] not in pallets or k in kept)}
    if lost:
        some = ", ".join(f"{k[:18]}… {a} to {b}" for k, (a, b) in sorted(lost.items())[:3])
        raise RehearsalError(f"with the new runtime the copy has fewer records than your chain: {len(lost)} kind(s) "
                             f"({some}). A person must look at this before the chain is upgraded")
    return {"spec_name": spec_name, "spec_version": spec_version, "blocks": best, "finalized": final,
            "kinds_of_records": len(before), "records": sum(before.values())}
