"""The one signature of a chain upgrade: `Sudo.sudo(System.set_code)`, on the person's click. IT CANNOT BE UNDONE.

It signs only what was shown: the very runtime (by hash) that was built, tried on a copy of the chain and filed in the
chain's own books, on the chain (by genesis) it was tried for, while that chain still runs the version it was tried
from. The act goes through the Archivist's own store of sudo acts and its signer (arann/sudo.py), so it is on record
beside every other, two signers cannot both have it, and one that was cut off is looked for on the chain before
anything is sent again.

The key: an archive with ONE key (custodian and sudo, on Google Cloud) has it in this machine's operator vault, where
the founding put it. It is read here, in the process the click started, checked against the founding's address and the
chain's own Sudo.Key, used once and dropped. No service on this machine is ever given it (arann/launch.py). An archive
whose sudo key is the person's own is refused here: it signs with the words, in a terminal (`arann sudo sign`).
"""
from __future__ import annotations

import dataclasses
import hashlib
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import chain, sudo
from .chainnode import BLOCKS, Live
from .chainrehearsal import CODE

WAIT, POLL = 420.0, 6.0


class EnactError(RuntimeError):
    """`landed`: False, the chain runs its old rules and nothing is on its way; None, that is not known yet; True, the
    new rules are live and something after them is wrong."""

    def __init__(self, text: str, landed: Optional[bool] = False):
        super().__init__(text)
        self.landed = landed


@dataclasses.dataclass(frozen=True)
class Runtime:
    wasm: Path
    blake2: str                        # 0x + 64 hex, as shown to the person
    spec_name: str
    spec_version: int
    genesis: str                       # the chain it was tried for
    was: int                           # the version that chain ran then


#: in the signer's own sentence (sudo.sign), when the first submission's number was used
NONCE_USED = "used its nonce"


def code_hash(url: str, rpc: Optional[Callable] = None) -> str:
    """blake2-256 of the runtime the chain has NOW."""
    got = (rpc or chain.rpc)(url, "state_getStorage", [CODE])
    if not isinstance(got, str) or len(got) < 4:
        raise EnactError("the chain did not return its runtime", None)
    return "0x" + hashlib.blake2b(bytes.fromhex(got[2:]), digest_size=32).hexdigest()


def vault_signers(m: Any, _words: str = "") -> dict:
    """{address: (role, keypair)}, as `sudo.sign` takes it: the archive's one key, from the operator vault."""
    from substrateinterface import Keypair

    from . import custody
    from . import found as fnd
    from .keys import BOTH, SINGLE, authority_of
    record = fnd.Places(m.data).record()
    if not record or authority_of(record) != SINGLE:
        raise EnactError("this archive's sudo key is your own, not one this Archivist holds: sign the upgrade with "
                         f"your words in a terminal (arann sudo sign {m.deployment})")
    try:
        kp = Keypair.create_from_mnemonic(custody.payload(custody.CUSTODIAN_KEY, m.data).decode(), ss58_format=42)
    except custody.CustodyError as e:
        raise EnactError(str(e)) from None
    except Exception:  # noqa: BLE001 — never a traceback near a key
        raise EnactError("the archive's key could not be read from the vault; nothing was signed") from None
    return {kp.ss58_address: (BOTH, kp)}


def enact(m: Any, r: Runtime, *, filed: Callable[[], None], look: Callable[[], Live], code: Callable[[], str],
          say: Callable[[str], None] = print, signers: Callable = vault_signers, sign: Callable = sudo.sign,
          sleep=time.sleep, clock=time.monotonic) -> dict:
    """Put the runtime on the chain and see it working. Returns {act, tx_hash, block, spec_version, code}. `filed`
    raises when the chain's own books do not hold this runtime and its record. Safe to run again."""
    data = Path(r.wasm).read_bytes()
    if "0x" + hashlib.blake2b(data, digest_size=32).hexdigest() != r.blake2:
        raise EnactError("the runtime on this machine is not the one that was shown; nothing was signed")
    act, said = _act_of(m, data), []
    try:
        now, has = look(), code()
    except EnactError:
        raise
    except Exception as e:  # noqa: BLE001
        raise EnactError(f"the chain does not answer ({type(e).__name__}); nothing was signed",
                         None if act else False) from None
    if now.genesis != r.genesis or now.spec_name != r.spec_name:
        raise EnactError("this is not the chain the runtime was tried for; nothing was signed")
    if has != r.blake2:
        if now.spec_version != r.was:
            raise EnactError(f"the chain runs version {now.spec_version} now, and this upgrade was tried from {r.was}. "
                             f"Prepare it again; nothing was signed")
        filed()
        act = sudo.upgrade_act(m, str(r.wasm), why=f"chain upgrade: version {r.was} to {r.spec_version}")
        rc = sign(m, act["id"], words=lambda: "", ask=lambda _: "y", say=said.append, signers=signers)
        act = sudo.store(m).get(act["id"]) or act
        if rc and act.get("status") != "signing":
            why = act.get("error") or (said[-1].strip() if said else "no reason given")
            if "those words" in why:              # the signer's sentence for typed words; here nobody typed any
                why = "the archive's key is not this chain's sudo key; nothing was signed"
            raise EnactError(f"the upgrade was not made: {why}")
        if rc:
            say("  no clear answer after sending; looking at the chain. Nothing is sent again")
    try:
        done = _watch(r, look, code, sure=act is not None and act.get("status") == "signed", sleep=sleep, clock=clock)
    except EnactError as e:
        if e.landed is None and has != r.blake2 and any(NONCE_USED in x for x in said):
            # the number the first signing used is spent and the chain runs the old rules: that signing can never land
            if sudo.refuse(m, act["id"], why="it never reached the chain, and its number was used by something else",
                           say=lambda _: None):
                raise                                        # another signer has it now
            raise EnactError("the upgrade was signed before and never reached the chain. It is closed now; run this again to "
                             "sign it once more", False) from None
        raise
    act = act or {}
    return {"act": act.get("id"), "tx_hash": act.get("tx_hash"), "block": act.get("block"),
            "spec_version": done.spec_version, "code": r.blake2}


def _act_of(m: Any, data: bytes) -> Optional[dict]:
    """The act this runtime was signed with, or may have been."""
    sha = hashlib.sha256(data).hexdigest()
    return next((a for a in sudo.store(m).list() if a.get("status") in ("signed", "signing")
                 and (a["call"]["module"], a["call"]["function"]) == ("System", "set_code")
                 and (a["call"]["params"].get("code") or {}).get("sha256") == sha), None)


def _watch(r: Runtime, look, code, *, sure: bool, sleep, clock) -> Live:
    """The new rules live, exactly these, and blocks made AND finalised under them."""
    until, first, live = clock() + WAIT, None, False
    while True:
        try:
            now = look()
            if now.genesis == r.genesis and code() == r.blake2 and now.spec_version == r.spec_version:
                live, first = True, first or now
                if now.finalized >= first.best + BLOCKS:
                    return now
        except Exception:  # noqa: BLE001 — a dropped read: look again until the time is up
            pass
        if clock() >= until:
            break
        sleep(POLL)
    minutes = int(WAIT // 60)
    if live:
        raise EnactError(f"the new version is live, and the chain has not finalised blocks with it in {minutes} minutes. "
                         f"Do not send the upgrade again", True)
    raise EnactError(f"the new version is not live after {minutes} minutes" + (", though the chain took the upgrade"
                     if sure else "; the upgrade may still be on its way") + ". Run this again: it looks first, and "
                     "sends nothing twice", None)
