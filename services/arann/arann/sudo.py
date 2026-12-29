"""`arann sudo`: the archive's sudo acts, on this machine (decision 11; docs/selfhost-mnem-cloud-plan.md §8).

The sudo key never runs in a service. A custodian tool that reaches a sudo step parks it in the archive's data
(`<data>/sudo/acts`, custodian_toolbox.sudo_acts); the person signs it here, one act per unlock:

    arann sudo list <dep> [--json] [--all]     the setup steps, then the parked acts (no secrets; Claude may run it)
    arann sudo show <dep> <id> [--json]        the act's sheet: the call, its signer, who asked and why, its undo
    arann sudo sign <dep> <id>                 in YOUR terminal: the sheet, the words at a hidden prompt, your yes
    arann sudo refuse <dep> <id> [--why TEXT]  mark it refused

Acts only the Archivist starts (a console can never park them) are made here, then signed with `sign`:

    arann sudo upgrade <dep> <wasm>            System.set_code
    arann sudo validator add|remove <dep> <address>
    arann sudo set-key <dep> <new-address>     Sudo.set_key: NOT reversible

The words are asked for one act, checked against the archive's founding record and the chain's sudo, used to sign
that act, and dropped. Nothing caches the key between acts.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from custodian_toolbox import sudo_acts as sa

Say = Callable[[str], None]


def store(m: Any) -> sa.SudoActs:
    return sa.SudoActs(sa.acts_dir(m.data))


def _rpc_ws(m: Any) -> str:
    return m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944")


def chain_info(m: Any) -> Any:
    """The chain's name, genesis and sudo (`arann.chain.info`); raises when it does not answer."""
    from . import chain as ch
    from .cli import chain_rpc
    return ch.info(chain_rpc(m))


def chain_client(m: Any) -> Any:
    """A MnembookClient on the archive's chain (prepare/submit a payload, read a post-condition)."""
    from mnembook.client import MnembookClient, dial_substrate
    return MnembookClient(dial_substrate(_rpc_ws(m), read_timeout=30))


# ---- the setup steps ------------------------------------------------------------------------------------

def setup_steps(m: Any, *, client: Callable[[Any], Any] | None = None) -> list:
    """Founding, the chain's genesis, the first scribe and the first namespaces, each with its state (done,
    not yet, unknown) read from the archive's own files, and from the chain when it answers."""
    from . import chain as ch
    from . import found as fnd
    record = fnd.Places(m.data).record()
    dep = m.deployment
    steps = [
        {"step": "founding", "state": "done" if record else "not yet", "command": f"arann found {dep}",
         "how": "a terminal command: it derives keys from your words"},
        {"step": "the chain's genesis", "state": "done" if ch.Paths(m.data / "chain").raw.exists() else "not yet",
         "command": f"arann chain init {dep}", "how": "a terminal command: it derives keys from your words"},
    ]
    reader = None
    try:
        reader = (client or chain_client)(m)
    except Exception:  # noqa: BLE001 — the chain is not answering: the chain steps are "unknown"
        reader = None
    cust = record.get("custodian_addr")
    scribe = "unknown"
    if cust and reader is not None:
        try:
            scribe = "done" if reader.is_node_in_scribe_set(cust) else "not yet"
        except Exception:  # noqa: BLE001
            scribe = "unknown"
    elif not record:
        scribe = "not yet"
    steps.append({"step": "the first scribe (the custodian in the scribe set)", "state": scribe,
                  "command": f"arann found {dep}", "how": "founding adds it; otherwise a sudo act"})
    ns = "done" if record.get("namespaces") else ("not yet" if record and reader is not None else "unknown")
    if not record:
        ns = "not yet"
    steps.append({"step": "the first namespaces", "state": ns, "command": f"arann found {dep}",
                  "how": "founding makes them on a namespace chain"})
    _close(reader)
    return steps


def chain_block(m: Any, *, info: Callable[[Any], Any] | None = None) -> dict:
    """What the Archivist UI's Sudo tab needs to build an act itself: the chain's RPC (ws) from the manifest, and its
    genesis and sudo as the chain says them now (None, with the error, when it does not answer). No secrets."""
    out = {"rpc": _rpc_ws(m), "genesis": None, "sudo": None, "error": None}
    try:
        got = (info or chain_info)(m)
        out.update(genesis=got.genesis, sudo=got.sudo)
    except Exception as e:  # noqa: BLE001 — not answering is shown, never a traceback
        out["error"] = f"{m.deployment}'s chain is not answering ({type(e).__name__})"
    return out


def _close(c: Any) -> None:
    for obj in (c, getattr(c, "_client", None)):
        fn = getattr(obj, "close", None)
        if callable(fn):
            with contextlib.suppress(Exception):
                fn()
            return


# ---- the sheet ----------------------------------------------------------------------------------------------

def sheet(rec: dict) -> dict:
    """What the person sees before an act is signed. Title and undo come from the catalogue, never the record."""
    call = rec.get("call") or {}
    e = sa.entry(str(call.get("module")), str(call.get("function")), bool(rec.get("sudo"))) or {}
    origin = rec.get("origin") or {}
    return {"id": rec.get("id"), "title": e.get("title") or "not a sudo act the Archivist signs",
            "status": rec.get("status"), "deployment": rec.get("deployment"), "genesis": rec.get("genesis"),
            "call": f"{call.get('module')}.{call.get('function')}", "params": call.get("params") or {},
            "wrapped": "Sudo.sudo(…), a Root call" if rec.get("sudo") else "a plain call by the sudo account",
            "signer": rec.get("signer"), "origin": origin, "why": rec.get("why") or "",
            "undo": e.get("undo") or "", "reversible": bool(e.get("reversible")),
            "created_at": rec.get("created_at"),
            **{k: rec[k] for k in ("tx_hash", "block", "error", "decided_at", "decided_by", "expect") if k in rec}}


def sheet_text(rec: dict) -> str:
    s = sheet(rec)
    lines = [f"  act       {s['id']}  ({s['status']})",
             f"  what      {s['title']}",
             f"  call      {s['call']}  — {s['wrapped']}"]
    for k, v in s["params"].items():
        lines.append(f"    {k:<9} {json.dumps(v)}")
    lines.append(f"  signer    {s['signer']} (the chain's sudo)")
    lines.append(f"  chain     {s['deployment']}  genesis {str(s['genesis'])[:18]}…")
    o = s["origin"]
    by = o.get("by")
    asked = "the Archivist (you)" if by == "archivist" else f"the custodian console, tool {o.get('tool') or '?'}"
    lines.append(f"  asked by  {asked}" + (f", request {o['request']}" if o.get("request") else ""))
    if s["why"]:
        lines.append(f"  {'the console says' if by == 'console' else 'why'}: {s['why']}")
    if s["status"] == "signing":
        c = rec.get("claim") or {}
        lines.append(f"  signing   claimed by {c.get('by')} until {c.get('until')}; after that it may have landed: "
                     "check the chain")
    if not s["reversible"]:
        lines.append("  !! NOT REVERSIBLE !!")
    lines.append(f"  undo      {s['undo']}")
    if (rec.get("call") or {}).get("function") == "set_key" and rec.get("call", {}).get("module") == "Sudo":
        lines.append("  !! After this, ONLY the new key can act as sudo. Make sure you hold it before you sign. !!")
    for k in ("tx_hash", "block", "error", "decided_by", "decided_at"):
        if k in s:
            lines.append(f"  {k:<9} {s[k]}")
    return "\n".join(lines)


# ---- Archivist acts ----------------------------------------------------------------------------------------

def _chain_of(m: Any) -> tuple:
    """(genesis, sudo address) for an act made here: the chain's own when it answers, else the founding record."""
    from . import chain as ch
    from . import found as fnd
    record = fnd.Places(m.data).record()
    try:
        info = chain_info(m)
        return info.genesis, info.sudo or record.get("sudo_addr")
    except Exception:  # noqa: BLE001 — not answering: the recorded genesis and the founding sudo
        genesis = ch.recorded_genesis(ch.Paths(m.data / "chain")) or record.get("genesis")
        return genesis, record.get("sudo_addr")


def make_act(m: Any, module: str, function: str, params: dict, *, sudo: bool, tool: str, why: str = "") -> dict:
    """Park an act the Archivist starts itself (origin archivist). Signing is `arann sudo sign`."""
    genesis, signer = _chain_of(m)
    if not genesis or not signer:
        raise sa.SudoActRefused(f"{m.deployment} has no genesis or sudo address on this machine (arann found)")
    rec = sa.new_record(deployment=m.deployment, genesis=genesis, module=module, function=function,
                        params=params, sudo=sudo, signer=signer, origin={"by": "archivist", "tool": tool}, why=why)
    return store(m).park(rec)


def upgrade_act(m: Any, wasm: str, *, why: str = "") -> dict:
    p = Path(wasm).expanduser().resolve()
    data = p.read_bytes()
    if not data.startswith(b"\0asm") and not data.startswith(b"\x52\xbc\x53\x76"):   # wasm, or zstd-compressed
        raise sa.SudoActRefused(f"{p} is not a runtime wasm")
    return make_act(m, "System", "set_code", {"code": {"file": str(p), "sha256": hashlib.sha256(data).hexdigest()}},
                    sudo=True, tool="arann sudo upgrade", why=why or f"upgrade the runtime to {p.name}")


def validator_act(m: Any, action: str, address: str, *, why: str = "") -> dict:
    fn = {"add": "add_validator", "remove": "remove_validator"}[action]
    return make_act(m, "ValidatorSet", fn, {"who": address}, sudo=True, tool=f"arann sudo validator {action}",
                    why=why)


def set_key_act(m: Any, new: str, *, why: str = "") -> dict:
    return make_act(m, "Sudo", "set_key", {"new": new}, sudo=False, tool="arann sudo set-key", why=why)


# ---- signing ------------------------------------------------------------------------------------------------

def call_params(rec: dict) -> dict:
    """The params as the chain takes them. `System.set_code`'s wasm is loaded now and checked against the hash
    the act was parked with."""
    call = rec["call"]
    params = dict(call["params"])
    if (call["module"], call["function"]) == ("System", "set_code"):
        spec = params["code"]
        data = Path(spec["file"]).read_bytes()
        if hashlib.sha256(data).hexdigest() != spec["sha256"]:
            raise sa.SudoActRefused(f"{spec['file']} changed since the act was made (its sha256 differs); "
                                    "nothing was signed")
        params["code"] = "0x" + data.hex()
    return params


def checkable(rec: dict) -> bool:
    """May a stale `signing` act be claimed again? When `already_done` can read its result on chain; and a runtime
    upgrade, which the first submit's nonce alone settles (`sign`): signed again only with that nonce, one can land."""
    call = rec.get("call") or {}
    key = (call.get("module"), call.get("function"))
    if key == ("System", "set_code"):
        return True
    if key == ("Balances", "transfer_keep_alive"):
        return (rec.get("expect") or {}).get("free_at_least") is not None
    return key in (("Metarium", "force_add_node_to_scribe_set"), ("Metarium", "force_add_node_to_custodian_set"))


def already_done(rec: dict, client: Any) -> str | None:
    """A sentence when the act's post-condition already holds on chain (so it is not signed), else None."""
    call = rec["call"]
    key = (call["module"], call["function"])
    p = call["params"]
    try:
        if key == ("Metarium", "force_add_node_to_scribe_set") and client.is_node_in_scribe_set(p["node"]):
            return f"already done: {p['node']} is a scribe"
        if key == ("Balances", "transfer_keep_alive"):
            target = (rec.get("expect") or {}).get("free_at_least")
            if target is not None and int(client.free_balance(p["dest"])) >= int(target):
                return f"already done: {p['dest']} holds at least {target}"
        if key == ("Metarium", "force_add_node_to_custodian_set") and client.is_node_in_custodian_set(p["custodian"]):
            return f"already done: {p['custodian']} is a custodian"
    except Exception:  # noqa: BLE001 — an unread post-condition is not "done": the person decides
        return None
    return None


def _payload_signature(kp: Any, payload_hex: str) -> str:
    """The chain's payload rule: the payload, or its blake2-256 when it is over 256 bytes."""
    data = bytes.fromhex(payload_hex.removeprefix("0x"))
    if len(data) > 256:
        data = hashlib.blake2b(data, digest_size=32).digest()
    return "0x" + kp.sign(data).hex()


def sign(m: Any, act_id: str, *, words: Callable[[], str], ask: Callable[[str], str], say: Say = print,
         client: Callable[[Any], Any] | None = None, info: Callable[[Any], Any] | None = None,
         signers: Callable[[Any, str], dict] | None = None) -> int:
    """Sign ONE parked act: its sheet, the chain checks, the claim, the words, the person's yes, then submit and
    record. The claim (parked → signing, under the store's lock) keeps the Sudo tab off the act meanwhile."""
    acts = store(m)
    rec = acts.get(act_id)
    if rec is None:
        say(f"sudo: {m.deployment} has no act {act_id}")
        return 1
    if rec.get("id") != act_id:
        say(f"sudo: the record found for {act_id} names another act; nothing was signed")
        return 1
    if rec.get("status") not in sa.OPEN:
        say(f"sudo: act {act_id} is already {rec.get('status')}")
        return 1
    try:
        sa.check(rec)
    except sa.SudoActRefused as e:
        say(f"sudo: act {act_id} is not one the Archivist signs: {e}")
        return 1
    say(sheet_text(rec))
    try:
        got = (info or chain_info)(m)
    except Exception as e:  # noqa: BLE001
        say(f"sudo: {m.deployment}'s chain is not answering ({type(e).__name__}); arann up {m.deployment}")
        return 1
    if got.genesis != rec["genesis"]:
        say(f"sudo: the act is for chain {rec['genesis'][:18]}…, but this archive's chain is {got.genesis[:18]}…; "
            "nothing was signed")
        return 1
    if got.sudo != rec["signer"]:
        say(f"sudo: the act expects sudo {rec['signer']}, but the chain's sudo is {got.sudo}; nothing was signed")
        return 1
    try:
        cl = (client or chain_client)(m)
    except Exception as e:  # noqa: BLE001
        say(f"sudo: could not reach {m.deployment}'s chain ({type(e).__name__}); nothing was signed")
        return 1
    claim = None
    decided = submitted = False
    try:
        stale_checked = False
        if acts.stale(rec):
            # an earlier signer stopped, maybe after it submitted: claimed again only when the chain says not done
            done = already_done(rec, cl)
            if done:
                acts.decide(act_id, "refused", why=done)
                decided = True
                say(f"  {done}; the act is marked refused and nothing was signed")
                return 0
            if not checkable(rec):
                say(f"sudo: an earlier signing of act {act_id} stopped and may have landed. Check the chain; if it "
                    f"did not land, refuse this act (`arann sudo refuse {m.deployment} {act_id}`) and run the tool "
                    "again. Nothing was signed")
                return 1
            # signed again only with the first submit's chain nonce, and only while that nonce is unused: then at
            # most one of the two can ever land
            first = (rec.get("claim") or {}).get("tx_nonce")
            try:
                used = first is None or int(cl.account_next_index(rec["signer"])) > int(first)
            except Exception:  # noqa: BLE001 — a nonce that cannot be read is treated as used
                used = True
            if used:
                say(f"sudo: the first submission of act {act_id} used its nonce; check the chain. If the act did not "
                    f"take effect, refuse it (`arann sudo refuse {m.deployment} {act_id}`) and run the tool again. "
                    "Nothing was signed")
                return 1
            stale_checked = True
        try:
            # hold the act for this terminal: the Sudo tab cannot sign it meanwhile (and this cannot while it does)
            got_claim = acts.claim(act_id, "words", stale_checked=stale_checked)
            claim, pinned = got_claim["nonce"], got_claim.get("tx_nonce")
        except sa.SudoActRefused as e:
            say(f"sudo: {e}; nothing was signed")
            return 1
        done = already_done(rec, cl)                     # again, now that it is ours
        if done:
            acts.decide(act_id, "refused", why=done, claim=claim)
            decided = True
            say(f"  {done}; the act is marked refused and nothing was signed")
            return 0
        params = call_params(rec)
        if signers is None:
            from .cli import _signers_from_words as signers
        from .keys import BOTH
        keys = signers(m, words())                     # the words live only inside this call
        kp = next((k for addr, (role, k) in keys.items() if role in ("sudo", BOTH) and addr == rec["signer"]), None)
        keys = None
        if kp is None:
            say("sudo: those words do not hold this act's sudo key; nothing was signed")
            return 1
        try:
            if ask("  sign it? [y]es / [n]o: ").strip().lower() != "y":
                say("  not signed; the act stays parked (`arann sudo refuse` to refuse it)")
                return 0
            try:
                acts.claim(act_id, "words", nonce=claim)     # renewed: the words and the yes may have taken a while
            except sa.SudoActRefused as e:
                say(f"sudo: {e}")
                return 1
            call = rec["call"]
            try:
                prep = cl.prepare_signing_payload(call["module"], call["function"], params, rec["signer"],
                                                  sudo=rec["sudo"], **({} if pinned is None else {"nonce": pinned}))
                sig = _payload_signature(kp, prep["payload_hex"])
            except Exception as e:  # noqa: BLE001 — nothing was submitted: the act goes back to parked
                say(f"  not signed: {type(e).__name__}: {str(e)[:300]}; the act stays parked")
                return 1
            try:
                # from here the act is never released, only decided or checked on chain
                acts.mark_submitting(act_id, claim, tx_nonce=int(prep["nonce"]))
            except sa.SudoActRefused as e:
                say(f"sudo: {e}")
                return 1
            submitted = True
            try:
                out = cl.submit_prepared(call["module"], call["function"], params, rec["signer"], sig,
                                         sudo=rec["sudo"], nonce=prep["nonce"], era=prep.get("era"),
                                         tip=prep.get("tip", 0), split_errors=True)
            except Exception as e:  # noqa: BLE001 — never a traceback near a key
                # the node refused it, so it cannot land. NOT on a re-sign with the pinned nonce: then a refusal
                # (stale, priority too low) means the FIRST submission holds that nonce and may still land
                if pinned is None and sa.refused_before_broadcast(e):
                    acts.decide(act_id, "failed", error=f"{type(e).__name__}: {e}"[:500], decided_by="words",
                                claim=claim)
                    decided = True
                    say(f"  failed: {type(e).__name__}: {str(e)[:300]}")
                    return 1
                say(f"  no answer after submit ({type(e).__name__}): act {act_id} may have landed; check the chain "
                    f"(`arann sudo list {m.deployment}` shows it as signing)")
                return 1
            except BaseException:
                # ctrl-c while the extrinsic was on its way: it may land. The act stays `signing`, so nothing signs
                # it again until the chain has been checked.
                say(f"\n  interrupted after submit: act {act_id} may have landed; check the chain "
                    f"(`arann sudo list {m.deployment}` shows it as signing)")
                raise
            if not out.get("success"):
                acts.decide(act_id, "failed", error=str(out.get("error") or "the extrinsic failed")[:500],
                            tx_hash=out.get("extrinsic_hash"), decided_by="words", claim=claim)
                decided = True
                say(f"  failed on chain: {out.get('error')}")
                return 1
            inner = sa.sudo_inner_error(out.get("events")) if rec["sudo"] else None
            if inner:                                   # included, but the Root call itself failed (Sudo.Sudid Err)
                acts.decide(act_id, "failed", error=f"the inner call failed: {inner}", tx_hash=out.get("extrinsic_hash"),
                            block=out.get("block_number"), decided_by="words", claim=claim)
                decided = True
                say(f"  included, but the inner call failed: {inner}")
                return 1
            acts.decide(act_id, "signed", tx_hash=out.get("extrinsic_hash"), block=out.get("block_number"),
                        decided_by="words", claim=claim)
            decided = True
            say(f"  signed: {out.get('extrinsic_hash')} in block {out.get('block_number')}")
            return 0
        finally:
            del kp                                       # one act per unlock: the key goes now
    finally:
        if claim and not decided and not submitted:
            with contextlib.suppress(Exception):
                acts.release(act_id, claim)              # stopped before a submit: parked again
        _close(cl)


def refuse(m: Any, act_id: str, *, why: str = "", say: Say = print) -> int:
    try:
        store(m).decide(act_id, "refused", why=why or "refused on the Archivist")
    except sa.SudoActRefused as e:
        say(f"sudo: {e}")
        return 1
    say(f"  act {act_id} refused")
    return 0


def is_tty() -> bool:
    return sys.stdin.isatty()


def to_json(v: Any) -> str:
    return json.dumps(v, indent=2, default=str)


__all__ = [
    "already_done",
    "call_params",
    "chain_block",
    "checkable",
    "make_act",
    "refuse",
    "set_key_act",
    "setup_steps",
    "sheet",
    "sheet_text",
    "sign",
    "store",
    "upgrade_act",
    "validator_act",
]
