"""The Sudo tab (decision 11, step SU2; docs/selfhost-mnem-cloud-plan.md §8).

For each archive arann keeps on this machine, the tab shows its setup steps (founding, the chain's genesis, the first
scribe, the first namespaces) and its sudo acts: those a custodian console parked, those the Archivist started itself,
and those already decided. Each act has a sheet, and the sheet offers two ways to sign it:

- **Mnempass** (or any browser wallet that holds the chain's sudo address): the console builds the extrinsic's payload
  itself from the act's call spec, the wallet signs it with `signPayload`, the console checks the signature against the
  payload and the sudo address, then submits. One act per signature; the console never holds a key.
- **The words**, in the person's own terminal: `arann sudo sign <dep> <id>`. The words are never typed into a page.

Before it builds anything the console CLAIMS the act (`SudoActs.claim`: parked → signing, under the store's lock), so
the tab and `arann sudo sign` never both submit one act.

The store's module (`custodian_toolbox.sudo_acts`) is stdlib only; it is loaded from this repo's file, so the console's
venv does not need the toolbox installed. Signing needs substrate-interface, sr25519 and mnembook (arann's venv).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import services as svcmod

ACT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")          # the store's own rule
_SERVICES_DIR = Path(__file__).resolve().parents[3]
_ACTS_FILE = _SERVICES_DIR / "custodian-toolbox" / "custodian_toolbox" / "sudo_acts.py"
LIST_TTL = 20.0
LIST_TIMEOUT = 60.0
MAX_PREPARED = 16


class SudoTabError(Exception):
    """Something the tab will not do; the message is safe to show."""


def load_acts_module(path: Path = _ACTS_FILE) -> Any:
    """`custodian_toolbox.sudo_acts` from THIS repo: the module already imported when it is that file, else the file
    loaded under a private name (the package's own __init__ needs the toolbox's dependencies; this file does not)."""
    mod = sys.modules.get("custodian_toolbox.sudo_acts")
    if mod is not None and Path(getattr(mod, "__file__", "")).resolve() == path.resolve():
        return mod
    name = "_mnem_console_sudo_acts"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def signing_available() -> bool:
    """Can this venv build, check and submit an extrinsic? (arann's venv can; the physical venv cannot.)"""
    return all(importlib.util.find_spec(n) is not None for n in ("substrateinterface", "sr25519", "mnembook"))


def sr25519_verify(address: str, message: bytes, signature: bytes) -> bool:
    """The chain's own check of a payload signature: sr25519 over exactly `message`, never `<Bytes>`-wrapped."""
    try:
        import sr25519
        from substrateinterface.utils.ss58 import ss58_decode
        return bool(sr25519.verify(signature, message, bytes.fromhex(ss58_decode(address))))
    except Exception:  # noqa: BLE001 — a malformed address or signature fails closed
        return False


def signed_message(payload_hex: str) -> bytes:
    """What the chain checks a signature over: the payload, or its blake2-256 when it is over 256 bytes."""
    data = bytes.fromhex(payload_hex.removeprefix("0x"))
    return hashlib.blake2b(data, digest_size=32).digest() if len(data) > 256 else data


def signature_bytes(text: str) -> bytes:
    """A wallet's signature as 64 bytes: the MultiSignature type byte (0x01, sr25519) is dropped."""
    t = str(text or "").strip()
    try:
        raw = bytes.fromhex(t[2:] if t.startswith("0x") else t)
    except ValueError:
        raise SudoTabError("the wallet returned something that is not a signature") from None
    if len(raw) == 65 and raw[0] == 1:
        raw = raw[1:]
    if len(raw) != 64:
        raise SudoTabError("the wallet returned something that is not an sr25519 signature")
    return raw


def words_command(dep: str, act_id: str) -> str:
    return f"arann sudo sign {dep} {act_id}"


def refuse_command(dep: str, act_id: str) -> str:
    return f"arann sudo refuse {dep} {act_id}"


@dataclass
class Prepared:
    """One payload the tab built for a wallet: kept until its signature comes back, never longer than the claim."""
    dep: str
    act_id: str
    claim: str
    until: float
    rpc: str
    signer: str
    module: str
    function: str
    sudo: bool
    params: dict
    payload_hex: str
    nonce: int
    era: Any
    tip: int


def _default_client(rpc: str) -> Any:
    from mnembook.client import MnembookClient, dial_substrate
    return MnembookClient(dial_substrate(rpc, read_timeout=30))


def _default_checks() -> Any:
    """arann's own `already_done`, `checkable` and `call_params` (one rule for the terminal and the tab)."""
    for pkg, folder in (("custodian_toolbox", "custodian-toolbox"), ("arann", "arann")):
        here = str(_SERVICES_DIR / folder)  # ship-closure: optional (a sibling service folder named by the caller; all are shipped services)
        if pkg not in sys.modules and here not in sys.path:
            sys.path.insert(0, here)                     # this repo's own copy, before any other install
    from arann import sudo as checks
    return checks


def _close(c: Any) -> None:
    for obj in (c, getattr(c, "_client", None)):
        fn = getattr(obj, "close", None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
            return


class SudoDesk:
    """The tab's reads and its Mnempass signing, over the archives arann keeps here. Everything that touches a chain
    or a toolbox is passed in, so a test runs it with fakes."""

    def __init__(self, arann: svcmod.Arann, *, clock: Callable[[], float] = time.time,
                 chain: Optional[Callable[[str], dict]] = None, client: Optional[Callable[[str], Any]] = None,
                 checks: Optional[Callable[[], Any]] = None,
                 verify: Callable[[str, bytes, bytes], bool] = sr25519_verify,
                 available: Optional[bool] = None):
        self.arann, self.clock = arann, clock
        self.sa = load_acts_module()
        self._chain = chain
        self._client = client or _default_client
        self._checks = checks or _default_checks
        self.verify = verify
        self._available = available
        self._lists: dict[str, tuple[float, dict]] = {}
        self._prepared: dict[str, Prepared] = {}
        self._submitting: set[str] = set()
        self._lock = threading.Lock()

    def waiting(self) -> bool:
        """Is a wallet being asked to sign something this console prepared, or is a signed act being sent?"""
        now = self.clock()
        return bool(self._submitting) or any(p.until > now for p in list(self._prepared.values()))

    @property
    def available(self) -> bool:
        if self._available is None:
            self._available = signing_available()
        return self._available

    # ---- reads ------------------------------------------------------------------------------------------
    def deployments(self) -> list[str]:
        return svcmod.local_deployments(self.arann.home)

    def _dep(self, dep: str) -> str:
        if not svcmod.DEPLOYMENT.match(dep or "") or dep not in self.deployments():
            raise SudoTabError("no such archive on this machine")
        return dep

    def store(self, dep: str) -> Any:
        return self.sa.SudoActs(self.sa.acts_dir(os.path.join(self.arann.home, dep, "arann")), clock=self.clock)

    def arann_list(self, dep: str, *, fresh: bool = False) -> dict:
        """`arann sudo list <dep> --json`: the setup steps and the chain block (rpc, genesis, sudo). Cached briefly
        for page views; `fresh` for a signing."""
        now = time.monotonic()
        with self._lock:
            hit = self._lists.get(dep)
        if hit and not fresh and now - hit[0] < LIST_TTL:
            return hit[1]
        argv = self.arann._argv("sudo", "list", dep, "--json")
        try:
            r = self.arann.run(argv, env=self.arann.env, capture_output=True, text=True, timeout=LIST_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise svcmod.ServicesError(f"arann sudo list {dep} did not answer in time") from None
        except OSError as e:
            raise svcmod.ServicesError(f"arann could not be run ({type(e).__name__})") from None
        if r.returncode != 0:
            why = (r.stderr or r.stdout or "").strip().splitlines()
            raise svcmod.ServicesError((why[-1] if why else f"arann sudo list: exit {r.returncode}")[:300])
        try:
            got = json.loads(r.stdout or "")
        except ValueError:
            raise svcmod.ServicesError("arann sudo list did not print its JSON (an arann from before SU1?)") from None
        if not isinstance(got, dict):
            raise svcmod.ServicesError("arann sudo list printed something unexpected")
        with self._lock:
            self._lists[dep] = (now, got)
        return got

    def setup(self, dep: str) -> tuple[list, Optional[str]]:
        """The setup steps as arann reads them ([{step, state, command, how}]), or an error to show."""
        try:
            got = self.arann_list(dep)
        except svcmod.ServicesError as e:
            return [], str(e)
        rows = []
        for s in got.get("setup") or []:
            if isinstance(s, dict) and isinstance(s.get("step"), str):
                rows.append({k: str(s.get(k) or "") for k in ("step", "state", "command", "how")})
        return rows, None

    def chain(self, dep: str, *, fresh: bool = True) -> dict:
        """{rpc, genesis, sudo, error} of the archive's chain, as arann reads it now."""
        if self._chain is not None:
            return self._chain(dep)
        try:
            c = self.arann_list(dep, fresh=fresh).get("chain")
        except svcmod.ServicesError as e:
            return {"rpc": None, "genesis": None, "sudo": None, "error": str(e)}
        if not isinstance(c, dict):
            return {"rpc": None, "genesis": None, "sudo": None,
                    "error": "this arann does not say its chain (update it)"}
        return {k: (c.get(k) if isinstance(c.get(k), str) else None) for k in ("rpc", "genesis", "sudo", "error")}

    def row(self, dep: str, rec: dict) -> dict:
        """One act, as the list shows it. A `signing` act whose prepared claim ran out reads as parked."""
        sa = self.sa
        try:
            sa.check(rec)
            bad = None
        except sa.SudoActRefused as e:
            bad = str(e)
        origin = rec.get("origin") if isinstance(rec.get("origin"), dict) else {}
        st = self.store(dep)
        return {"id": str(rec.get("id")), "dep": dep, "title": sa.title_of(rec), "status": st.effective_status(rec),
                "by": str(origin.get("by") or "?"), "tool": str(origin.get("tool") or ""),
                "request": str(origin.get("request") or ""), "created_at": str(rec.get("created_at") or ""),
                "decided_at": str(rec.get("decided_at") or ""), "bad": bad,
                "claim": rec.get("claim") if isinstance(rec.get("claim"), dict) else None,
                "stale": st.stale(rec), "href": f"/sudo/{dep}/{rec.get('id')}"}

    def overview(self) -> list[dict]:
        out = []
        for dep in self.deployments():
            entry = {"name": dep, "parked": [], "archivist": [], "decided": [], "error": None}
            entry["setup"], entry["setup_error"] = self.setup(dep)
            try:
                acts = self.store(dep).list()
            except (self.sa.SudoActRefused, OSError) as e:
                acts, entry["error"] = [], str(e)
            for rec in acts:
                if not isinstance(rec, dict) or not isinstance(rec.get("id"), str):
                    continue
                r = self.row(dep, rec)
                if r["status"] not in self.sa.OPEN:
                    entry["decided"].append(r)
                elif r["by"] == "archivist":
                    entry["archivist"].append(r)
                else:
                    entry["parked"].append(r)
            out.append(entry)
        return out

    def record(self, dep: str, act_id: str) -> dict:
        self._dep(dep)
        if not ACT_ID.match(act_id or ""):
            raise SudoTabError("not an act id")
        try:
            rec = self.store(dep).get(act_id)
        except self.sa.SudoActRefused as e:
            raise SudoTabError(str(e)) from None
        if not isinstance(rec, dict) or rec.get("id") != act_id:
            raise SudoTabError(f"{dep} has no act {act_id}")
        return rec

    def sheet(self, dep: str, act_id: str) -> dict:
        """What the act's sheet shows. `refusal` is set when the Archivist would not sign it (no buttons then)."""
        rec = self.record(dep, act_id)
        sa = self.sa
        st = self.store(dep)
        try:
            e = sa.check(rec)
            refusal = None
        except sa.SudoActRefused as ex:
            e, refusal = {}, str(ex)
        call = rec.get("call") if isinstance(rec.get("call"), dict) else {}
        try:
            chain_sudo = self.chain(dep, fresh=False).get("sudo")
        except Exception:  # noqa: BLE001 — the page shows the act whatever the chain says
            chain_sudo = None
        return {"rec": rec, "id": act_id, "dep": dep, "title": sa.title_of(rec) if not refusal else
                "not a sudo act the Archivist signs", "status": st.effective_status(rec),
                "call": f"{call.get('module')}.{call.get('function')}", "params": call.get("params"),
                "sudo": rec.get("sudo") is True, "signer": rec.get("signer"), "genesis": rec.get("genesis"),
                "origin": rec.get("origin") if isinstance(rec.get("origin"), dict) else {},
                "why": rec.get("why") or "", "undo": e.get("undo", ""), "reversible": bool(e.get("reversible")),
                "refusal": refusal, "claim": rec.get("claim") if isinstance(rec.get("claim"), dict) else None,
                "live": st.live_claim(rec) is not None, "stale": st.stale(rec),
                "chain_sudo": chain_sudo, "words": words_command(dep, act_id), "refuse": refuse_command(dep, act_id),
                "available": self.available}

    # ---- Mnempass signing ---------------------------------------------------------------------------------
    def _purge(self) -> None:
        """Drop payloads whose claim ran out, and put their acts back to parked (nothing was sent: a payload being
        submitted is never here, it is in `_submitting`). The caller holds `_lock`."""
        now = self.clock()
        for k in [k for k, p in self._prepared.items() if p.until <= now]:
            p = self._prepared.pop(k)
            try:
                self.store(p.dep).release(p.act_id, p.claim)
            except Exception:  # noqa: BLE001 — a store that cannot be read now: the claim runs out by itself
                pass

    @staticmethod
    def _same(a: dict, b: dict) -> bool:
        return all(a.get(k) == b.get(k) for k in ("call", "signer", "genesis", "sudo", "deployment"))

    def prepare(self, dep: str, act_id: str) -> dict:
        """Check the act again, claim it, and build its payload for the wallet: {extension, payload_hex, nonce,
        claim, until}. Nothing is signed or submitted here."""
        rec = self.record(dep, act_id)
        sa = self.sa
        store = self.store(dep)
        if not self.available:
            raise SudoTabError("this console runs without substrate-interface, so it cannot build the payload: "
                               "start it with arann's venv, or sign in your terminal: " + words_command(dep, act_id))
        status = store.effective_status(rec)
        if status == "signing":
            if store.live_claim(rec):
                c = rec.get("claim") or {}
                raise SudoTabError(f"this act is being signed ({c.get('by')}) until {c.get('until')}")
            raise SudoTabError("an earlier signing of this act stopped and may have landed: check the chain. "
                               f"`{words_command(dep, act_id)}` checks the chain before it signs again")
        if status != "parked":
            raise SudoTabError(f"this act is already {status}")
        try:
            sa.check(rec)
        except sa.SudoActRefused as e:
            raise SudoTabError(f"the Archivist does not sign this act: {e}") from None
        chain = self.chain(dep)
        if chain.get("error") or not chain.get("genesis") or not chain.get("rpc"):
            raise SudoTabError(chain.get("error") or f"{dep}'s chain is not answering; start it from Services")
        if str(chain["genesis"]).lower() != str(rec["genesis"]).lower():
            raise SudoTabError(f"the act is for chain {rec['genesis'][:18]}…, but {dep}'s chain is "
                               f"{str(chain['genesis'])[:18]}…; nothing was signed")
        if chain.get("sudo") != rec["signer"]:
            raise SudoTabError(f"the act expects sudo {rec['signer']}, but the chain's sudo is {chain.get('sudo')}; "
                               "nothing was signed")
        try:
            c = store.claim(act_id, "mnempass")
        except sa.SudoActRefused as e:
            raise SudoTabError(str(e)) from None
        keep = False
        cl = None
        try:
            # what was checked above is what gets built: the record is read again now that it is ours
            now = store.get(act_id)
            if not isinstance(now, dict) or not self._same(rec, now):
                raise SudoTabError("the act changed while it was being checked; nothing was signed. Reload the sheet")
            checks = self._checks()
            cl = self._client(chain["rpc"])
            done = checks.already_done(rec, cl)
            if done:
                store.decide(act_id, "refused", why=done, claim=c["nonce"])
                keep = True
                raise SudoTabError(f"{done}; the act is marked refused and nothing was signed")
            try:
                params = checks.call_params(rec)
            except Exception as e:  # noqa: BLE001 — e.g. a runtime wasm that changed since the act was made
                raise SudoTabError(f"the call cannot be built: {e}") from None
            call = rec["call"]
            try:
                prep = cl.prepare_signing_payload(call["module"], call["function"], params, rec["signer"],
                                                  sudo=rec["sudo"])
            except Exception as e:  # noqa: BLE001
                raise SudoTabError(f"the payload could not be built ({type(e).__name__}: {str(e)[:200]})") from None
            if not isinstance(prep.get("extension"), dict):
                raise SudoTabError("a browser wallet cannot sign this payload ("
                                   f"{prep.get('extension_unavailable') or 'no extension payload'}); sign it in your "
                                   f"terminal: {words_command(dep, act_id)}")
            p = Prepared(dep=dep, act_id=act_id, claim=c["nonce"], until=self.clock() + self.sa.CLAIM_LEASE,
                         rpc=chain["rpc"], signer=rec["signer"], module=call["module"], function=call["function"],
                         sudo=rec["sudo"], params=params, payload_hex=str(prep["payload_hex"]),
                         nonce=int(prep["nonce"]), era=prep.get("era"), tip=int(prep.get("tip") or 0))
            with self._lock:
                self._purge()
                if len(self._prepared) >= MAX_PREPARED:
                    raise SudoTabError("too many signings are waiting; finish or reload one first")
                self._prepared[c["nonce"]] = p
            keep = True
            return {"extension": prep["extension"], "payload_hex": p.payload_hex, "nonce": p.nonce,
                    "claim": c["nonce"], "until": c["until"], "signer": rec["signer"]}
        finally:
            if not keep:
                store.release(act_id, c["nonce"])          # nothing was submitted: parked again
            if cl is not None:
                _close(cl)

    def release(self, dep: str, act_id: str, claim: str) -> bool:
        """The wallet did not sign (declined, no wallet holds the address): the act goes back to parked. Only a
        payload still waiting for its signature is released: never one being submitted, never an unknown claim."""
        self.record(dep, act_id)
        with self._lock:
            if claim in self._submitting:
                return False
            p = self._prepared.get(claim or "")
            if p is None or (p.dep, p.act_id) != (dep, act_id):
                return False
            del self._prepared[claim]
            return self.store(dep).release(act_id, claim)

    def submit(self, dep: str, act_id: str, *, signature: str, nonce: str, claim: str) -> dict:
        """Check the wallet's signature against the payload the tab built and the sudo address, BEFORE anything is
        submitted; then submit it and record the outcome (decided_by mnempass).

        The chain's genesis and Sudo.Key are not read again here: the genesis is inside the signed payload (another
        chain rejects the signature), and if the sudo key moved since prepare, the chain answers RequireSudo and the
        act is recorded failed."""
        self.record(dep, act_id)
        store = self.store(dep)
        with self._lock:
            self._purge()
            p = self._prepared.get(claim or "")
            if p is None or (p.dep, p.act_id) != (dep, act_id):
                raise SudoTabError("that signing is unknown or ran out; start again")
            if str(nonce) != str(p.nonce):
                raise SudoTabError("the signature is for another nonce than the payload built; start again")
            del self._prepared[claim]                      # one signature per payload
            self._submitting.add(claim)                    # release() refuses it from now on
        try:
            return self._submit(store, p, act_id, signature, claim)
        finally:
            with self._lock:
                self._submitting.discard(claim)

    def _submit(self, store: Any, p: Prepared, act_id: str, signature: str, claim: str) -> dict:
        sa = self.sa
        try:
            store.check_claim(act_id, claim)
        except sa.SudoActRefused as e:
            raise SudoTabError(f"{e}; nothing was submitted") from None
        try:
            sig = signature_bytes(signature)
        except SudoTabError:
            store.release(act_id, claim)
            raise
        if not self.verify(p.signer, signed_message(p.payload_hex), sig):
            store.release(act_id, claim)
            raise SudoTabError("the signature does not match the act's payload and the chain's sudo address; "
                               "nothing was submitted")
        try:
            cl = self._client(p.rpc)
        except Exception as e:  # noqa: BLE001 — nothing went out
            store.release(act_id, claim)
            raise SudoTabError(f"the chain cannot be reached ({type(e).__name__}); nothing was submitted") from None
        try:
            try:
                # from here the act is decided, or left to check on chain; the claim records the chain nonce it uses
                store.mark_submitting(act_id, claim, tx_nonce=p.nonce)
            except sa.SudoActRefused as e:
                raise SudoTabError(f"{e}") from None
            try:
                # split_errors: a failure to read the receipt after the node took it is never read as a refusal
                out = cl.submit_prepared(p.module, p.function, p.params, p.signer, "0x" + sig.hex(), sudo=p.sudo,
                                         nonce=p.nonce, era=p.era, tip=p.tip, split_errors=True)
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {str(e)[:300]}"
                if sa.refused_before_broadcast(e):         # never assembled, or a refusal code: it cannot land
                    store.decide(act_id, "failed", error=err, decided_by="mnempass", claim=claim)
                    return {"status": "failed", "error": err}
                # sent, but no answer: it may be in a block. It stays `signing` until someone checks the chain.
                return {"status": "unknown", "error": f"{err}. It may have landed: check the chain"}
        finally:
            _close(cl)
        if not out.get("success"):
            err = str(out.get("error") or "the extrinsic failed")[:500]
            store.decide(act_id, "failed", error=err, tx_hash=out.get("extrinsic_hash"), decided_by="mnempass",
                         claim=claim)
            return {"status": "failed", "error": err, "tx_hash": out.get("extrinsic_hash")}
        inner = sa.sudo_inner_error(out.get("events")) if p.sudo else None
        if inner:                                          # included, but the Root call failed (Sudo.Sudid Err)
            err = f"the inner call failed: {inner}"
            store.decide(act_id, "failed", error=err, tx_hash=out.get("extrinsic_hash"),
                         block=out.get("block_number"), decided_by="mnempass", claim=claim)
            return {"status": "failed", "error": err, "tx_hash": out.get("extrinsic_hash")}
        store.decide(act_id, "signed", tx_hash=out.get("extrinsic_hash"), block=out.get("block_number"),
                     decided_by="mnempass", claim=claim)
        return {"status": "signed", "tx_hash": out.get("extrinsic_hash"), "block": out.get("block_number")}

    def refuse(self, dep: str, act_id: str, why: str = "") -> str:
        """Mark a PARKED act refused (run from a confirmed sheet). An act being signed, or one that may have landed,
        is not refused here."""
        rec = self.record(dep, act_id)
        st = self.store(dep)
        status = st.effective_status(rec)
        if status == "signing":
            raise SudoTabError(refuse_blocked(dep, act_id, stale=st.stale(rec)))
        try:
            st.decide(act_id, "refused", why=(why or "refused on the Archivist's Sudo tab")[:500])
        except self.sa.SudoActRefused as e:
            raise SudoTabError(str(e)) from None
        return f"Act {act_id} refused. Nothing was signed."


def refuse_blocked(dep: str, act_id: str, *, stale: bool) -> str:
    """Why the tab will not refuse an act at `signing`."""
    if stale:
        return (f"this act may have landed: check the chain. `{words_command(dep, act_id)}` checks the chain first, "
                "and marks it refused if it is already done")
    return "this act is being signed now; wait until that ends"
