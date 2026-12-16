#!/usr/bin/env python3
"""Bind a quantum-safe key to EVERY account of one deployment, in one run per phase.

`ops/pq-bind.py` binds one account; this drives the same `content.pqbind` over all of a deployment's accounts:
the operator vault's identities for the deployment, its CUSTODIAN (and a separate sudo, if the vault records one)
resolved from the vault's custodian block, plus cloud seats named with `--cloud-secret`. Each account gets its
own NEW 24-word seed (D11/D12): a vault identity's in `keys/pq-words.json`, a cloud identity's in Secret Manager
`<secret>-pq-words` (the custodian's: its block's `pq_seed_secret` if set).

  ops/pq-bind-all.py <common> plan              # read-only: every account, the chain's scribes, what each needs
  ops/pq-bind-all.py <common> mint              # a new 24-word seed for each unbound account that has none
  ops/pq-bind-all.py <common> backup            # at a terminal: shows each account's new words in turn for paper
  ops/pq-bind-all.py <common> fund   [--submit] # the custodian sends --amount to each account short of the fee
  ops/pq-bind-all.py <common> bind   [--submit] # binds every READY account, one after another, stops at a failure
  ops/pq-bind-all.py <common> verify            # read-only: every account, bound to its words' key or why not

  <common> = --rpc ws://127.0.0.1:19945 --genesis 0x… --deployment <vault deployment> --project <gcp project>
             [--cloud-secret <name> …] [--only <ss58> …] [--skip <ss58> …]

Guards before anything: the chain's genesis is --genesis AND the vault deployment's recorded genesis; the
custodian block's project is --project; each secret's address is the identity it is recorded for. Secrets never
leave this process (the vault is read in place, Secret Manager through `gcloud … access` and `gcloud … create
--data-file=-`); nothing is printed except by `backup`, which needs a terminal and clears the screen after each
account. `fund` and `bind` are dry runs (every check, a fee estimate over placeholder signatures, nothing
signed) unless `--submit`; with `--submit` they list what will be signed and ask for a typed yes, print each
completed step as it lands, and on a failure say what was done and which outcome is unknown. Every mint refuses
to overwrite a seed. A tenant RPC is in-VPC; forward it first:

  gcloud compute ssh mnem-node --zone <zone> --project <project> --tunnel-through-iap -- -N -L 19945:127.0.0.1:9944
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Callable, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "services", "content"))

from content import operator_vault as ov  # noqa: E402
from content import pqbind, pqkeys, seed_words  # noqa: E402

PLACEHOLDER_PK = "0x" + "00" * pqkeys.MLDSA87_PUB_LEN
DEFAULT_AMOUNT = 100_000_000_000          # 0.1 unit: about nine binds at today's fee


class Refused(SystemExit):
    def __init__(self, msg: str):
        super().__init__(f"pq-bind-all: REFUSED {msg}")


@dataclass
class Account:
    name: str                              # vault identity dir, or "secret:<name>"
    source: str                            # "vault" | "cloud"
    ss58: str = ""
    role: str = ""                         # "custodian" | "sudo" | ""
    secret_name: str = ""                  # cloud: the seed's Secret Manager name
    pq_secret: str = ""                    # cloud: the PQ words' Secret Manager name
    problem: str = ""                      # why it cannot be handled
    _phrase: Optional[str] = field(default=None, repr=False)
    _pq: Optional[str] = field(default=None, repr=False)

    @property
    def is_custodian(self) -> bool:
        return self.role == "custodian"


class Gcloud:
    """The Secret Manager calls, through gcloud. `run` is injectable for tests."""

    def __init__(self, project: str, run: Callable = subprocess.run):
        self.project, self.run = project, run

    def access(self, name: str) -> Optional[str]:
        r = self.run(["gcloud", "secrets", "versions", "access", "latest", f"--secret={name}",
                      f"--project={self.project}"], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None

    def exists(self, name: str) -> bool:
        return self.run(["gcloud", "secrets", "describe", name, f"--project={self.project}", "--format=value(name)"],
                        capture_output=True, text=True).returncode == 0

    def create(self, name: str, value: str) -> None:
        r = self.run(["gcloud", "secrets", "create", name, f"--project={self.project}",
                      "--replication-policy=automatic", "--data-file=-"], input=value, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"gcloud could not create {name}: {(r.stderr or '').strip()[-300:]} (if the secret "
                               "now exists with no version, delete it by hand before minting again)")


def _keypair(phrase: str):
    from substrateinterface import Keypair  # noqa: PLC0415
    return Keypair.create_from_uri(phrase) if phrase.startswith("//") else Keypair.create_from_mnemonic(phrase)


def _own(phrase: str) -> Optional[str]:
    return None if phrase.startswith("//") else phrase


def _load_pq(a: Account, pq: Optional[str]) -> None:
    """Attach the PQ words if they are valid 24 words, not the account's own seed; else mark the account."""
    if not pq:
        return
    try:
        pqbind.PqSigner.from_words(pq, account_words=_own(a._phrase) if a._phrase else None,
                                   account_public=pqbind._account_bytes(a.ss58))
        a._pq = pq
    except Exception:  # noqa: BLE001 — never echo (a checksum error can quote a word)
        a.problem = a.problem or "its PQ words are not a valid 24-word seed of its own"


def _cloud(a: Account, gc: Gcloud, expect: Optional[str]) -> Account:
    phrase = gc.access(a.secret_name)
    if not phrase:
        a.problem = f"secret {a.secret_name} not readable"
        return a
    try:
        derived = _keypair(phrase).ss58_address
    except Exception:  # noqa: BLE001
        a.problem = f"secret {a.secret_name} is not a phrase or //URI (a JSON seat or token?)"
        return a
    if expect and not ov._same_key(derived, expect):
        a.problem = f"secret {a.secret_name} holds {derived}, not the recorded {a.role or 'account'} {expect}"
        return a
    a.ss58, a._phrase = expect or derived, phrase
    if gc.exists(a.pq_secret):
        _load_pq(a, gc.access(a.pq_secret))
        if a._pq is None and not a.problem:
            a.problem = f"secret {a.pq_secret} exists but has no readable version"
    return a


def collect(root: str, deployment: str, cloud: list[str], gc: Gcloud, *, custodian_secret: Optional[str] = None
            ) -> list[Account]:
    """Every account this run can act for. Reads secrets into the Account (never printed)."""
    idents = ov.list_identities(root, deployment, include_retired=False)
    if not idents:
        raise Refused(f"the vault has no identities for deployment {deployment!r} (ops/identity.py list {deployment})")
    out: list[Account] = []
    for ident in idents:
        rec = ov.read_identity_safe(root, deployment, ident) or {}
        if ov._kind_safe(rec) == ov.CUSTODIAN:
            try:
                b = ov.custodian_block(rec)
            except ov.VaultError as e:
                raise Refused(f"the custodian identity {ident}'s block is unreadable: {e}") from None
            if b["secret_project"] != gc.project:
                raise Refused(f"the custodian's secrets are in {b['secret_project']}, not --project {gc.project}")
            seed = b["seed_secret"]
            out.append(_cloud(Account(name=ident, source="cloud", role="custodian", secret_name=seed,
                                      pq_secret=b.get("pq_seed_secret") or ov.pq_words_secret_name(seed)),
                              gc, rec.get("ss58")))
            if b.get("sudo_seed_secret"):
                sudo = b["sudo_seed_secret"]
                out.append(_cloud(Account(name=f"sudo:{sudo}", source="cloud", role="sudo", secret_name=sudo,
                                          pq_secret=ov.pq_words_secret_name(sudo)), gc, b["sudo_address"]))
            continue
        a = Account(name=ident, source="vault", ss58=rec.get("ss58") or "")
        phrase = (ov.read_join_keys(root, deployment, ident) or {}).get("sr25519_mnemonic")
        if not phrase:
            a.problem = "no sr25519_mnemonic in keys/join-keys.json"
        else:
            try:
                if not ov._same_key(_keypair(phrase).ss58_address, a.ss58):
                    a.problem = "join-keys phrase is not this identity's address"
                else:
                    a._phrase = phrase
            except Exception:  # noqa: BLE001 — never echo the library's message (it can quote a word)
                a.problem = "join-keys phrase does not parse"
        pq = ov.read_pq_words(root, deployment, ident)
        if pq and pq.get("for_address") != a.ss58:
            a.problem = a.problem or "pq-words.json is for another address"
        elif pq and a._phrase:
            _load_pq(a, pq["pq_mnemonic"])
        out.append(a)
    if custodian_secret and any(x.is_custodian for x in out):
        raise Refused("--custodian-secret is only for a vault with no custodian identity; this one records its custodian")
    if not any(x.is_custodian for x in out) and custodian_secret:
        ov._check_secret_name(custodian_secret, "custodian secret")
        out.append(_cloud(Account(name=f"secret:{custodian_secret}", source="cloud", role="custodian",
                                  secret_name=custodian_secret,
                                  pq_secret=ov.pq_words_secret_name(custodian_secret)), gc, None))
    taken = {x.secret_name for x in out if x.secret_name}
    for name in cloud:
        try:
            ov._check_secret_name(name, "--cloud-secret")
        except ov.VaultError:
            raise Refused("a --cloud-secret is not a Secret Manager name (letters, digits, _ and -)") from None
        if name not in taken:
            out.append(_cloud(Account(name=f"secret:{name}", source="cloud", secret_name=name,
                                      pq_secret=ov.pq_words_secret_name(name)), gc, None))
    by_addr: dict[bytes, list[Account]] = {}
    for a in out:                          # grouped by public key: one account under two address prefixes
        if a.ss58:
            by_addr.setdefault(pqbind._account_bytes(a.ss58), []).append(a)
    for group in by_addr.values():          # one address from two sources: act once, on a usable copy
        keep = next((a for a in group if not a.problem), group[0])
        for a in group:
            if a is not keep and not a.problem:
                a.problem, a._phrase, a._pq = f"same address as {keep.name}", None, None
    return out


def _fee_any(s, kp) -> int:
    return pqbind._fee(s, kp, "bind", {"scheme": pqbind.SCHEME_NAME, "pk": PLACEHOLDER_PK, "proof": pqbind.ZERO_SIG,
                                       "owner_signature": pqbind.ZERO_SR25519})


def status(s, a: Account) -> dict:
    """Read-only row for one account: what it is, what it needs next."""
    row = {"name": a.name, "address": a.ss58 or "?", "source": a.source, **({"role": a.role} if a.role else {})}
    if a.problem:
        return {**row, "status": "SKIP", "why": a.problem}
    st = pqbind.read_state(s, a.ss58)
    signer = pqbind.PqSigner.from_words(a._pq, account_public=pqbind._account_bytes(a.ss58)) if a._pq else None
    row.update(free=st.free, epoch=st.epoch, words=bool(a._pq))
    if signer:
        row["pk_hash"] = "0x" + signer.pk_hash.hex()
    if st.binding:
        ok = signer is not None and st.bound_hash() == signer.pk_hash
        return {**row, "status": "BOUND" if ok else "BOUND-OTHER", "bound_at": st.binding.get("bound_at"),
                **({} if ok else {"why": "bound to a key these words do not give" if signer else "no words here"})}
    fee = _fee_any(s, _keypair(a._phrase))
    ed = int(s.get_constant("Balances", "ExistentialDeposit").value or 0)
    row.update(fee=fee, needs=fee + ed)    # paying the fee must leave the account alive
    if not st.binding_open:
        return {**row, "status": "CLOSED", "why": "new bindings are closed on this chain"}
    if not a._pq:
        return {**row, "status": "NEEDS-WORDS"}
    if st.free < fee + ed:
        return {**row, "status": "NEEDS-FUNDS"}
    return {**row, "status": "READY"}


def _confirm(prompt: str, want: str, *, ask: Optional[Callable] = None) -> None:
    ask = ask or input
    if not sys.stdin.isatty():
        raise Refused("--submit needs a terminal to type the confirmation")
    if ask(f"{prompt}\nType '{want}' to go on: ").strip() != want:
        raise Refused("not confirmed; nothing signed")


def _say(row: dict) -> None:
    print(json.dumps(row, default=str), file=sys.stderr, flush=True)


def scribes(s) -> list[str]:
    return sorted(str(k.value) for k, v in s.query_map("Metarium", "ScribeSetMap", page_size=500) if v.value)


def cmd_plan(s, accts, a) -> dict:
    rows = [status(s, x) for x in accts]
    return {"accounts": rows, "chain_scribes_not_covered":
            [x for x in scribes(s) if not any(ov._same_key(x, r["address"]) for r in rows
                                        if r["address"] != "?" and r["status"] != "SKIP")]}


def cmd_mint(s, accts, a, root, gc) -> dict:
    made: list = []
    for x in accts:
        if status(s, x)["status"] != "NEEDS-WORDS":
            continue
        try:
            words = seed_words.new_mnemonic()
            kp = _keypair(x._phrase)
            pqbind.PqSigner.from_words(words, account_words=_own(x._phrase), account_public=kp.public_key)
            if x.source == "vault":
                ov.write_pq_words(root, a.deployment, x.name, words, for_address=x.ss58)
                where = f"{a.deployment}/{x.name}/keys/{ov.PQ_WORDS_NAME}"
            else:
                if gc.exists(x.pq_secret):
                    raise RuntimeError(f"secret {x.pq_secret} already exists; never overwritten")
                gc.create(x.pq_secret, words)
                where = f"projects/{gc.project}/secrets/{x.pq_secret}"
        except Exception as e:  # noqa: BLE001
            raise Refused(f"minting for {x.name} {x.ss58}: {type(e).__name__}: {e if isinstance(e, (RuntimeError, ov.VaultError)) else ''} "
                          f"(minted before it: {json.dumps(made)})") from None
        x._pq, words = words, ""
        made.append({"name": x.name, "address": x.ss58, "stored": where,
                     "pk_hash": "0x" + pqbind.PqSigner.from_words(x._pq).pk_hash.hex()})
        _say(made[-1])
    return {"minted": made}


def cmd_backup(s, accts, a, *, ask: Optional[Callable] = None, out=None) -> dict:
    ask, out = ask or input, out or sys.stdout
    if not (sys.stdin.isatty() and out.isatty()):
        raise Refused("backup shows seed words, so it runs only at a terminal (stdin and stdout)")
    shown = []
    todo = [x for x in accts if x._pq and not x.problem and (a.all or status(s, x)["status"] != "BOUND")]
    for i, x in enumerate(todo, 1):
        ask(f"[{i}/{len(todo)}] {x.name} {x.ss58}: press Enter to show its 24 PQ words")
        out.write(f"\n{x.name}  {x.ss58}\n\n{x._pq}\n\n")
        out.flush()
        ask("Written on paper? Press Enter to clear the screen")
        out.write("\033[2J\033[3J\033[H")
        out.flush()
        shown.append({"name": x.name, "address": x.ss58})
    return {"shown": shown}


def cmd_fund(s, accts, a) -> dict:
    cust = next((x for x in accts if x.is_custodian), None)
    if cust is None or cust.problem:
        raise Refused(f"the custodian pays the transfers, and it is {'not found' if cust is None else cust.problem}")
    if a.amount <= 0:
        raise Refused("--amount must be positive")
    kp = _keypair(cust._phrase)
    short = [r for r in (status(s, x) for x in accts) if not r.get("role") == "custodian" and
             (r["status"] == "NEEDS-FUNDS" or (r["status"] == "NEEDS-WORDS" and r["free"] < r["needs"]))]
    plan = []
    for r in short:
        need = r["needs"] - r["free"]
        if a.amount < need:
            raise Refused(f"{r['name']} {r['address']} needs at least {need}; --amount {a.amount} is too little")
        plan.append({"to": r["name"], "address": r["address"], "holds": r["free"], "send": a.amount})
    if not plan:
        return {"fund": [], "note": "every account can pay its bind"}
    cst = status(s, cust)
    keep = 10 ** 10 + (0 if cst["status"] == "BOUND" else 2 * cst.get("fee", 0))   # its own bind, after paying
    if pqbind.read_state(s, cust.ss58).free < a.amount * len(plan) + keep:
        raise Refused("the custodian cannot cover these transfers and still pay its own bind")
    if not a.submit:
        return {"fund": plan, "from": cust.ss58, "submitted": False}
    _confirm(f"The custodian {cust.name} {cust.ss58} signs {len(plan)} Balances.transfer_keep_alive of {a.amount} each:\n"
             + "\n".join(f"  -> {p['to']} {p['address']}" for p in plan), f"fund {len(plan)}")
    done: list = []
    for p in plan:
        try:
            call = s.compose_call("Balances", "transfer_keep_alive", {"dest": p["address"], "value": a.amount})
            r = s.submit_extrinsic(s.create_signed_extrinsic(call=call, keypair=kp), wait_for_inclusion=True)
        except BaseException as e:  # noqa: BLE001 — a timeout/Ctrl-C: the transfer may still land
            raise Refused(f"transfer to {p['address']}: OUTCOME UNKNOWN ({type(e).__name__}); check its balance "
                          f"before re-running fund. Done before it: {json.dumps(done, default=str)}") from None
        if not r.is_success:
            raise Refused(f"transfer to {p['address']} failed in {r.block_hash}: {r.error_message}. "
                          f"Done before it: {json.dumps(done, default=str)}")
        done.append({**p, "block_hash": r.block_hash})
        _say(done[-1])
    return {"fund": done, "from": cust.ss58, "submitted": True}


def cmd_bind(s, accts, a) -> dict:
    ready = [(x, r) for x, r in ((x, status(s, x)) for x in accts) if r["status"] == "READY"]
    if not ready:
        return {"bind": [], "note": "no account is READY (run plan)"}
    if a.submit:
        _confirm("Each account below signs one PqKeys.bind with its sr25519 key (extrinsic + owner consent) and\n"
                 "its new ML-DSA-87 key (proof of possession). Once bound, losing its words means it can never\n"
                 "rotate or revoke: type the yes only if every one is on paper (backup). A sudo: row signs with\n"
                 "the SUDO key:\n"
                 + "\n".join(f"  {x.name} {x.ss58} pk_hash {r['pk_hash']}" for x, r in ready),
                 f"bind {len(ready)}")
    out: list = []
    for x, _ in ready:
        kp = _keypair(x._phrase)
        signer = pqbind.PqSigner.from_words(x._pq, account_words=_own(x._phrase), account_public=kp.public_key)
        try:
            res = pqbind.bind(s, kp, signer, submit=a.submit)
        except pqbind.PqBindError as e:
            raise Refused(f"{x.name} {x.ss58}: {e}. Done before it: {json.dumps(out, default=str)}") from None
        except BaseException as e:  # noqa: BLE001
            raise Refused(f"{x.name} {x.ss58}: OUTCOME UNKNOWN ({type(e).__name__}); run plan before re-running bind. "
                          f"Done before it: {json.dumps(out, default=str)}") from None
        out.append({"name": x.name, "address": x.ss58, **res})
        _say(out[-1])
    return {"bind": out, "submitted": a.submit}


def cmd_verify(s, accts, a) -> dict:
    rows = []
    for x in accts:
        if x.problem or not x._pq:
            rows.append({"name": x.name, "address": x.ss58 or "?", "bound": None, "matches": False,
                         "why": x.problem or "no PQ words"})
            continue
        v = pqbind.verify(s, x.ss58, pqbind.PqSigner.from_words(x._pq, account_public=pqbind._account_bytes(x.ss58)))
        rows.append({"name": x.name, "address": x.ss58, **v})
    bad = [r["name"] for r in rows if not (r["bound"] and r["matches"])]
    return {"verify": rows, "unverified": bad, "all_bound_and_matching": bool(rows) and not bad}


def _check_addr(x: str, flag: str) -> str:
    try:
        pqbind._account_bytes(x)
    except Exception:  # noqa: BLE001
        raise Refused(f"{flag} {x!r} is not an ss58 address") from None
    return x


def main(argv: Optional[list[str]] = None, *, gcloud_run: Callable = subprocess.run) -> int:
    ap = argparse.ArgumentParser(prog="pq-bind-all.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--rpc", required=True)
    ap.add_argument("--genesis", required=True)
    ap.add_argument("--deployment", required=True, help="the operator vault deployment (ops/identity.py list <d>)")
    ap.add_argument("--project", required=True, help="the tenant's GCP project (Secret Manager)")
    ap.add_argument("--cloud-secret", action="append", default=[], help="a Secret Manager seed to include")
    ap.add_argument("--custodian-secret", help="only when the vault records no custodian identity: its seed secret")
    ap.add_argument("--only", action="append", default=[], help="act only on this ss58 (repeatable)")
    ap.add_argument("--skip", action="append", default=[], help="leave this ss58 out (repeatable)")
    ap.add_argument("--amount", type=int, default=DEFAULT_AMOUNT, help="fund: planck sent to each short account")
    ap.add_argument("--all", action="store_true", help="backup: include accounts already bound")
    ap.add_argument("--submit", action="store_true", help="fund/bind: sign and submit (default: dry run)")
    ap.add_argument("phase", choices=["plan", "mint", "backup", "fund", "bind", "verify"])
    a = ap.parse_args(argv)
    if a.submit and a.phase not in ("fund", "bind"):
        raise Refused(f"--submit applies to fund and bind, not {a.phase}")
    only = [_check_addr(x, "--only") for x in a.only]
    skip = [_check_addr(x, "--skip") for x in a.skip]

    root = ov.vault_root()
    dep = ov.read_deployment(root, a.deployment)
    if not dep:
        raise Refused(f"the vault has no deployment {a.deployment!r}")
    from substrateinterface import SubstrateInterface  # noqa: PLC0415
    s = SubstrateInterface(url=a.rpc)
    chain = s.get_block_hash(0).lower()
    if chain != a.genesis.lower():
        raise Refused(f"this chain's genesis is {chain}, not --genesis {a.genesis}")
    if not dep.get("genesis") or str(dep["genesis"]).lower() != chain:
        raise Refused(f"the vault deployment {a.deployment!r} records genesis {dep.get('genesis')}, not this chain's")
    gc = Gcloud(a.project, gcloud_run)
    accts = collect(root, a.deployment, a.cloud_secret, gc, custodian_secret=a.custodian_secret)
    if only:
        accts = [x for x in accts if any(ov._same_key(x.ss58, o) for o in only) or (x.is_custodian and a.phase == "fund")]
    accts = [x for x in accts if not any(ov._same_key(x.ss58, k) for k in skip)]
    try:
        out = {"plan": lambda: cmd_plan(s, accts, a), "mint": lambda: cmd_mint(s, accts, a, root, gc),
               "backup": lambda: cmd_backup(s, accts, a), "fund": lambda: cmd_fund(s, accts, a),
               "bind": lambda: cmd_bind(s, accts, a), "verify": lambda: cmd_verify(s, accts, a)}[a.phase]()
    except (ov.VaultError, pqbind.PqBindError) as e:
        print(f"pq-bind-all: REFUSED {e}", file=sys.stderr)
        return 1
    finally:
        for x in accts:
            x._phrase = x._pq = None
    print(json.dumps(out, indent=1, default=str), file=sys.stderr if a.phase == "backup" else sys.stdout)
    if a.phase in ("fund", "bind") and not a.submit:
        print("DRY RUN: nothing signed. Re-run with --submit on the owner's word.", file=sys.stderr)
    if a.phase == "verify" and not out["all_bound_and_matching"]:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
