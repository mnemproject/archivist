#!/usr/bin/env python3
"""Bind, verify, rotate or revoke an account's quantum-safe key on a Metarium runtime-109 chain.

  ops/pq-bind.py --rpc <ws://…> --genesis <0x…> --account <ss58> plan
  ops/pq-bind.py --rpc … --genesis … --account … verify      < (line 1: PQ words)
  ops/pq-bind.py --rpc … --genesis … --account … bind        < (line 1: account secret, line 2: PQ words)
  ops/pq-bind.py --rpc … --genesis … --account … rotate      < (… line 2: bound PQ words, line 3: new PQ words)
  ops/pq-bind.py --rpc … --genesis … --account … revoke      < (line 1: account secret, line 2: bound PQ words)

Secrets come on STDIN only: never argv, never a file, never printed. The account secret is its phrase or a
//dev URI; the PQ words are the account's SEPARATE 24-word seed (decision D11; `ops/pq-words.py` mints and
stores them). `bind`, `rotate` and `revoke` are DRY RUNS unless `--submit` is given: every check runs and the
fee is estimated over placeholder signatures; the real proof and signatures are made only on --submit, so a
dry run hands the RPC node no usable authorization. Guards before anything: the chain's genesis is `--genesis`,
the stdin secret's address is `--account`, the PQ words are not the account's own phrase.

A tenant RPC is in-VPC only; reach it through an SSH port-forward over IAP and point --rpc at it:

  gcloud compute ssh mnem-node --zone <zone> --project <project> --tunnel-through-iap -- -N -L 19945:127.0.0.1:9944
  # then: --rpc ws://127.0.0.1:19945

The custodian (sudo) of a provisioner tenant, its secret piped from Secret Manager (the PQ words from their
own secret, `<seed-secret>-pq-words`):

  { gcloud secrets versions access latest --secret=custodian-key --project=<p>; echo;
    gcloud secrets versions access latest --secret=custodian-key-pq-words --project=<p>; echo; } \\
  | ops/pq-bind.py --rpc ws://127.0.0.1:19945 --genesis 0x… --account <custodian ss58> bind     # dry run
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "services", "content"))

from content import pqbind  # noqa: E402

NEEDS = {"plan": 0, "verify": 1, "bind": 2, "revoke": 2, "rotate": 3}


def _lines(n: int) -> list[str]:
    out = []
    for i in range(n):
        line = sys.stdin.readline()
        if not line.strip():
            raise SystemExit(f"pq-bind: stdin line {i + 1} is empty (this command reads {n} secret line(s))")
        out.append(line.strip())
    return out


def _keypair(secret: str):
    from substrateinterface import Keypair  # noqa: PLC0415
    return Keypair.create_from_uri(secret) if secret.startswith("//") else Keypair.create_from_mnemonic(secret)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pq-bind.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--rpc", required=True)
    ap.add_argument("--genesis", required=True, help="the chain's genesis hash; refuses any other chain")
    ap.add_argument("--account", required=True, help="the account's ss58; refuses a stdin secret for another")
    ap.add_argument("--submit", action="store_true", help="sign and submit (bind/rotate/revoke); default: dry run")
    ap.add_argument("command", choices=sorted(NEEDS))
    a = ap.parse_args(argv)

    secrets = _lines(NEEDS[a.command])
    from substrateinterface import SubstrateInterface  # noqa: PLC0415
    s = SubstrateInterface(url=a.rpc)
    genesis = s.get_block_hash(0).lower()
    if genesis != a.genesis.lower():
        raise SystemExit(f"pq-bind: REFUSED this chain's genesis is {genesis}, not --genesis {a.genesis}")

    try:
        if a.command == "plan":
            st = pqbind.read_state(s, a.account)
            out = {"chain": f"{st.spec_name} {st.spec_version}", "binding_open": st.binding_open, "epoch": st.epoch,
                   "bound": st.binding, "free": st.free}
        elif a.command == "verify":
            out = pqbind.verify(s, a.account, pqbind.PqSigner.from_words(
                secrets[0], account_public=pqbind._account_bytes(a.account)))
        else:
            account_secret = secrets[0]
            kp = _keypair(account_secret)
            if kp.ss58_address != a.account:
                raise SystemExit(f"pq-bind: REFUSED the stdin secret is {kp.ss58_address}, not --account {a.account}")
            own = None if account_secret.startswith("//") else account_secret
            first = pqbind.PqSigner.from_words(secrets[1], account_words=own, account_public=kp.public_key)
            if a.command == "bind":
                out = pqbind.bind(s, kp, first, submit=a.submit)
            elif a.command == "revoke":
                out = pqbind.revoke(s, kp, first, submit=a.submit)
            else:
                new = pqbind.PqSigner.from_words(secrets[2], account_words=own, account_public=kp.public_key)
                out = pqbind.rotate(s, kp, first, new, submit=a.submit)
            secrets.clear()
            account_secret = ""
    except pqbind.PqBindError as e:
        print(f"pq-bind: REFUSED {e}", file=sys.stderr)
        return 1
    print(json.dumps({"command": a.command, "account": a.account, **out}, indent=1, sort_keys=True, default=str))
    if a.command in ("bind", "rotate", "revoke") and not a.submit:
        print("DRY RUN: no proof or signature was made or sent. Re-run with --submit on the owner's word.",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
