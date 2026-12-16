#!/usr/bin/env python3
"""Post-quantum inventory (plan step Q0.1, docs/post-quantum-plan.md): every account on ONE Metarium chain
that holds power or value, merged by address, so we know which keys need a post-quantum binding (Q1.3, Q2.3).

READ-ONLY, AND IT NEEDS NO KEYS. It makes zero writes: no extrinsics, no signing, no files. Everything goes to
stdout. It reads chain state over RPC (substrate-interface `query` / `query_map`) and, for the optional
`key_home` hint, the NAMES of the identity folders in the operator vault (see `vault_key_homes`).

  ops/pq-inventory.py --endpoint wss://rpc.example.net            # table, most powerful first
  ops/pq-inventory.py --endpoint ws://127.0.0.1:9944 --json        # {chain, accounts, warnings}

WHAT IT READS (runtime pallet names from the solochain template's runtime/src/lib.rs):

  Sudo.Key                              -> sudo
  Multisig.Multisigs (pending ops)      -> multisig-signer (depositor + approvals seen on a pending call).
                                           A multisig's members are NOT in chain state otherwise: a sudo that
                                           is a multisig with no pending call shows only as `sudo`.
  ValidatorSet.Validators               -> validator; Session.NextKeys (or QueuedKeys) -> session_keys
                                           {aura (sr25519), grandpa (ed25519)}
  Metarium.CustodianAdmin / CustodianSetMap   -> custodian-admin / custodian
  Metarium.ScribeAdmin / ScribeSetMap         -> scribe-admin / scribe
  Metarium.Channels  (ChannelInfo)      -> channel-owner:chN (its `custodian` field), configurator:chN,
                                           maker:chN, actant:chN, listener:chN
  Metarium.ChannelMembership (bitmask)  -> the same channel roles, from the reverse index (CUSTODIAN=1 ->
                                           channel-owner, CONFIGURATOR=2, MAKER=4, ACTANT=8, LISTENER=16)
  Metarium.ChannelsPerListenerMap       -> listener:chN (the older bounded listener index)
  Metarium.ChannelTransferAccepted      -> transfer-accepted:chN (a custodian that accepted a channel transfer)
  Metarium.PrincipalChannelOf           -> principal:chN (the account's principal book: a person's identity)
  System.Account (free+reserved > 0)    -> holder, with balance
  Nfts.CollectionAccount / Nfts.Account -> nft-collection-owner / nft-owner, with counts

A storage item missing from the connected chain's metadata is skipped with a warning, never a crash.
Addresses are ss58 with prefix 42 (the client is opened with ss58_format=42).

WHY ONLY `--endpoint` AND NO `--deployment`: the only existing deployment -> endpoint resolver reads
`deployment.json` inside the operator vault (content.operator_vault.read_deployment). This script never opens
a file inside the vault, so the endpoint is passed explicitly (`--rpc` is accepted as an alias, matching the
other ops scripts).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

SS58_FORMAT = 42

# Most powerful first. An account sorts by its most powerful role, then by balance (desc), then address.
POWER_ORDER = [
    "sudo", "multisig-signer", "validator", "custodian-admin", "custodian", "scribe-admin", "scribe",
    "channel-owner", "configurator", "maker", "actant", "listener", "transfer-accepted", "principal",
    "holder", "nft-collection-owner", "nft-owner",
]
_RANK = {r: i for i, r in enumerate(POWER_ORDER)}

# pallet-metarium ChannelMembership bitmask (lib.rs ROLE_* consts)
MEMBERSHIP_BITS = [(0b0000_0001, "channel-owner"), (0b0000_0010, "configurator"), (0b0000_0100, "maker"),
                   (0b0000_1000, "actant"), (0b0001_0000, "listener")]


def role_base(role: str) -> str:
    return role.split(":", 1)[0]


def role_rank(role: str) -> int:
    return _RANK.get(role_base(role), len(POWER_ORDER))


# --------------------------------------------------------------------------- decoding helpers

def plain(x):
    """substrate-interface hands back ScaleType objects (with `.value`), tuples of them for multi-key maps,
    or plain values (our fake). Reduce any of those to plain Python."""
    if isinstance(x, (tuple, list)):
        return [plain(i) for i in x]
    if hasattr(x, "value") and not isinstance(x, (str, bytes, int, dict)):
        return x.value
    return x


def _addr(x):
    v = plain(x)
    if isinstance(v, str) and v:
        return v
    return None


def _ch(cid) -> str:
    return f"ch{int(plain(cid))}"


class Inventory:
    def __init__(self):
        self.accounts: dict = {}
        self.warnings: list = []

    def acct(self, address: str) -> dict:
        return self.accounts.setdefault(address, {"address": address, "roles": set(), "balance": None})

    def add(self, address, role: str):
        a = _addr(address)
        if a:
            self.acct(a)["roles"].add(role)

    def warn(self, msg: str):
        self.warnings.append(msg)


# --------------------------------------------------------------------------- chain reads

def has_storage(si, module: str, fn: str) -> bool:
    try:
        return si.get_metadata_storage_function(module, fn) is not None
    except Exception:  # noqa: BLE001 — module missing raises in some versions
        return False


def _read(inv: Inventory, si, module: str, fn: str, *, many: bool, params=None):
    """One storage read, or None (with a warning) when the item is absent or the read fails."""
    if not has_storage(si, module, fn):
        inv.warn(f"{module}.{fn} not in this chain's metadata — skipped")
        return None
    try:
        if many:
            return list(si.query_map(module, fn, params or [], page_size=500))
        return plain(si.query(module, fn, params or []))
    except Exception as e:  # noqa: BLE001 — an inventory reports, it doesn't crash
        inv.warn(f"{module}.{fn} read failed: {type(e).__name__}: {e}")
        return None


def read_sudo(inv, si):
    key = _read(inv, si, "Sudo", "Key", many=False)
    if key:
        inv.add(key, "sudo")
    rows = _read(inv, si, "Multisig", "Multisigs", many=True)
    for k, v in rows or []:
        keys = plain(k)
        ms = keys[0] if isinstance(keys, list) and keys else keys
        val = plain(v) or {}
        for who in [val.get("depositor")] + list(val.get("approvals") or []):
            if who:
                inv.add(who, "multisig-signer")
                inv.acct(who).setdefault("multisig_of", set()).add(_addr(ms))


def read_validators(inv, si):
    vals = _read(inv, si, "ValidatorSet", "Validators", many=False) or []
    for v in vals:
        inv.add(v, "validator")
    keys = {}
    for k, v in _read(inv, si, "Session", "NextKeys", many=True) or []:
        keys[_addr(k)] = plain(v)
    if not keys:
        for pair in _read(inv, si, "Session", "QueuedKeys", many=False) or []:
            pair = plain(pair)
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                keys[_addr(pair[0])] = plain(pair[1])
    for who, sk in keys.items():
        if who and isinstance(sk, dict):
            inv.acct(who)["session_keys"] = {"aura": sk.get("aura"), "grandpa": sk.get("grandpa")}


def read_metarium(inv, si):
    for fn, role in (("CustodianAdmin", "custodian-admin"), ("ScribeAdmin", "scribe-admin")):
        who = _read(inv, si, "Metarium", fn, many=False)
        if who:
            inv.add(who, role)
    for fn, role in (("CustodianSetMap", "custodian"), ("ScribeSetMap", "scribe")):
        for k, v in _read(inv, si, "Metarium", fn, many=True) or []:
            if plain(v):
                inv.add(k, role)
    for k, v in _read(inv, si, "Metarium", "Channels", many=True) or []:
        ch, info = _ch(k), plain(v) or {}
        inv.add(info.get("custodian"), f"channel-owner:{ch}")
        inv.add(info.get("configurator"), f"configurator:{ch}")
        inv.add(info.get("maker"), f"maker:{ch}")
        for who in info.get("actants") or []:
            inv.add(who, f"actant:{ch}")
        for who in info.get("listeners") or []:
            inv.add(who, f"listener:{ch}")
    for k, v in _read(inv, si, "Metarium", "ChannelMembership", many=True) or []:
        who, cid = plain(k)
        flags = int(plain(v) or 0)
        for bit, name in MEMBERSHIP_BITS:
            if flags & bit:
                inv.add(who, f"{name}:{_ch(cid)}")
    for k, v in _read(inv, si, "Metarium", "ChannelsPerListenerMap", many=True) or []:
        for cid in plain(v) or []:
            inv.add(k, f"listener:{_ch(cid)}")
    for k, v in _read(inv, si, "Metarium", "ChannelTransferAccepted", many=True) or []:
        cid, who = plain(k)
        if plain(v):
            inv.add(who, f"transfer-accepted:{_ch(cid)}")
    for k, v in _read(inv, si, "Metarium", "PrincipalChannelOf", many=True) or []:
        inv.add(k, f"principal:{_ch(v)}")


def read_balances(inv, si):
    for k, v in _read(inv, si, "System", "Account", many=True) or []:
        who, info = _addr(k), plain(v) or {}
        data = info.get("data") or {}
        bal = int(data.get("free") or 0) + int(data.get("reserved") or 0)
        if who and bal > 0:
            a = inv.acct(who)
            a["roles"].add("holder")
            a["balance"] = bal
            a["nonce"] = int(info.get("nonce") or 0)


def read_nfts(inv, si):
    for fn, role, field in (("CollectionAccount", "nft-collection-owner", "nft_collections"),
                            ("Account", "nft-owner", "nft_items")):
        for k, _v in _read(inv, si, "Nfts", fn, many=True) or []:
            keys = plain(k)
            who = _addr(keys[0] if isinstance(keys, list) else keys)
            if who:
                a = inv.acct(who)
                a["roles"].add(role)
                a[field] = a.get(field, 0) + 1


def chain_info(si, endpoint: str, inv: Inventory) -> dict:
    info = {"genesis": None, "spec_version": None, "endpoint": endpoint}
    try:
        info["genesis"] = si.get_block_hash(0)
    except Exception as e:  # noqa: BLE001
        inv.warn(f"genesis hash read failed: {e}")
    try:
        si.init_runtime()
        info["spec_version"] = si.runtime_version
    except Exception as e:  # noqa: BLE001
        inv.warn(f"runtime version read failed: {e}")
    return info


# --------------------------------------------------------------------------- key-home hint (names only)

def vault_root() -> Path:
    return Path(os.environ.get("MNEM_OPERATOR_VAULT") or os.path.expanduser("~/.mnem-vault"))


def vault_key_homes(root: Path) -> dict:
    """addr8 (lowercased ss58 prefix) -> sorted labels, from the operator vault's FOLDER NAMES ONLY.

    THE RULE: this walks `<root>/deployments/<dep>/identities/` with Path.iterdir() and reads nothing but the
    directory NAMES `<label>--<addr8>` (content.operator_vault.identity_dirname). It NEVER opens, reads,
    prints or copies any file inside the vault — not identity.json, not deployment.json, not keys/, not a
    keyring or mnemonic. The match is a HINT (an 8-character prefix), not proof the key is there.
    An absent vault means every key_home is `unknown`."""
    homes: dict = {}
    deps = root / "deployments"
    if not deps.is_dir():
        return homes
    for dep in sorted(deps.iterdir()):
        ids = dep / "identities"
        if not ids.is_dir():
            continue
        for d in sorted(ids.iterdir()):
            if not d.is_dir() or "--" not in d.name:
                continue
            label, addr8 = d.name.rsplit("--", 1)
            homes.setdefault(addr8.lower(), set()).add(label)
    return {k: sorted(v) for k, v in homes.items()}


def key_home(address: str, homes: dict) -> str:
    labels = homes.get(address[:8].lower())
    return ",".join(f"vault:{l}" for l in labels) if labels else "unknown"


# --------------------------------------------------------------------------- assemble + render

def collect(si, endpoint: str, *, vault: Path | None = None) -> dict:
    inv = Inventory()
    chain = chain_info(si, endpoint, inv)
    for step in (read_sudo, read_validators, read_metarium, read_balances, read_nfts):
        step(inv, si)
    homes = vault_key_homes(vault if vault is not None else vault_root())
    accounts = []
    for a in inv.accounts.values():
        if not a["roles"]:
            continue    # e.g. session keys recorded for an account with no role
        out = {"address": a["address"],
               "roles": sorted(a["roles"], key=lambda r: (role_rank(r), r)),
               "balance": a["balance"],
               "key_home": key_home(a["address"], homes)}
        for opt in ("session_keys", "nonce", "nft_collections", "nft_items"):
            if opt in a:
                out[opt] = a[opt]
        if "multisig_of" in a:
            out["multisig_of"] = sorted(x for x in a["multisig_of"] if x)
        accounts.append(out)
    accounts.sort(key=lambda o: (min(role_rank(r) for r in o["roles"]), -(o["balance"] or 0), o["address"]))
    return {"chain": chain, "accounts": accounts, "warnings": inv.warnings}


def compact_roles(roles: list) -> str:
    """['actant:ch3', 'actant:ch7', 'sudo'] -> 'sudo, actant:ch3,ch7' (keeps power order)."""
    groups: dict = {}
    for r in roles:
        base, _, rest = r.partition(":")
        groups.setdefault(base, []).append(rest)
    parts = []
    for base, rests in groups.items():
        rests = [x for x in rests if x]
        parts.append(f"{base}:{','.join(rests)}" if rests else base)
    return ", ".join(parts)


def render_table(report: dict) -> str:
    c = report["chain"]
    lines = [f"chain {c['endpoint']}  genesis {c['genesis']}  spec_version {c['spec_version']}",
             f"{len(report['accounts'])} accounts holding power or value (most powerful first)", ""]
    rows = [("ADDRESS", "ROLES", "BALANCE", "KEY_HOME")]
    for a in report["accounts"]:
        roles = compact_roles(a["roles"])
        if a.get("nft_items"):
            roles += f" (nfts {a['nft_items']})"
        rows.append((a["address"], roles, "" if a["balance"] is None else str(a["balance"]), a["key_home"]))
    w = [max(len(r[i]) for r in rows) for i in range(3)]
    for r in rows:
        lines.append(f"{r[0]:<{w[0]}}  {r[1]:<{w[1]}}  {r[2]:>{w[2]}}  {r[3]}")
    for a in report["accounts"]:
        if a.get("session_keys"):
            sk = a["session_keys"]
            lines.append(f"  session keys {a['address']}: aura(sr25519) {sk.get('aura')}  "
                         f"grandpa(ed25519) {sk.get('grandpa')}")
    if report["warnings"]:
        lines += ["", "warnings:"] + [f"  - {w_}" for w_ in report["warnings"]]
    return "\n".join(lines)


def _connect(endpoint: str):
    from substrateinterface import SubstrateInterface  # noqa: PLC0415 — only the live path needs it
    return SubstrateInterface(url=endpoint, ss58_format=SS58_FORMAT)


def main(argv=None, *, substrate=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--endpoint", "--rpc", dest="endpoint", required=True, help="chain RPC, ws:// or wss://")
    ap.add_argument("--json", action="store_true", help="machine output")
    args = ap.parse_args(argv)
    si = substrate if substrate is not None else _connect(args.endpoint)
    report = collect(si, args.endpoint)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render_table(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
