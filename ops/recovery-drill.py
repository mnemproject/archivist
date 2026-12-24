#!/usr/bin/env python3
"""K2 recovery drill: open EVERY book key on a chain from the custodian's recovery words alone (or the one home key),
and compare each to the live keyring by fingerprint — never printing a key (docs/k2-keyring-escrow-build-plan.md).

Input: the custodian's recovery words on STDIN (or `--home-key-file`, the off-system backup path), the chain RPC and
the content store (a bucket, or a tap disk's store directory). It derives the words' X25519 key (K1: HKDF-SHA256,
salt `mnem/identity`, info `mnem/enc-x25519/v1`), opens the home key's grant in the custodian's principal book,
opens every escrowed book key and sealed secret from the ANCHORED root (no index), and reports per channel:

  ch  book_uuid  escrowed  opens  fp(opened)  fp(keyring)  match

`--keyring` (optional) is the comparison source, read in process. `--compare-secret name:/path` compares a sealed
secret to its live copy. Exit 0 only when EVERY channel's key opens (and matches, where a comparison was given)
and every compared secret matches. Fingerprints are the first 12 hex of sha256 — enough to compare two copies,
never enough to recover one.

  gcloud secrets versions access latest --secret custodian-mnemonic | \\
    ops/recovery-drill.py --rpc ws://127.0.0.1:9944 --store gs://<bucket>/ --keyring /dev/shm/k.json \\
      --compare-secret portkey-chain-validator-1-session:/dev/shm/seed

A custodian BORN post-quantum native (design PD1/PD2, build plan N2) has its home key granted v2 to the hybrid key
of its separate 24-word PQ seed, not to its account words: give the PQ words on stdin with `--pq-words` (and
`--custodian <ss58>`, which PQ words cannot give). The drill then also FAILS unless that home grant is v2: a v1
grant to the PQ seed's X25519 key opens with the PQ bundle too, so "it opens" alone would not show it is
post-quantum.

  gcloud secrets versions access latest --secret custodian-pq-words | \\
    ops/recovery-drill.py --pq-words --custodian <ss58> --rpc ws://127.0.0.1:9944 --store gs://<bucket>/ …

An archive whose escrow MOVED to a post-quantum home (PQ4, `ops/home-key-successor.py`): the drill reads the signed
link in the custodian's principal book and drills the successor with `--pq-words`. Give the PQ words the move was made
with. On an archive whose custodian was already bound they are in `custodian-key-pq-words`, not in the secret above.
The old home still opens with the account words: `--retired-home`.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from typing import Any, Optional

_here = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("ops_keyring_escrow", os.path.join(_here, "keyring-escrow.py"))
_ke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ke)
fp = _ke.fp


def drill(stack: Any, custodian: str, *, recovery_private: Optional[bytes] = None,
          recovery_public: Optional[bytes] = None, home_key: Optional[bytes] = None,
          compare_secrets: Optional[dict] = None, compare_keyring: bool = False,
          write_keyring: str = "", require_v2: bool = False, retired_home: bool = False,
          pq_public: Optional[bytes] = None) -> dict:
    """`compare_keyring=True` = the stack's keyring is a COMPARISON source: every channel must then match it,
    and a channel the comparison does not hold FAILS (a missing comparison is never a pass). Without it the
    report says `compared: false` and `ok` means "every channel opens" — nothing more is claimed.
    `write_keyring` = after every channel opens, write the opened keys to a NEW keyring there (create-only,
    0600, a locatable name) — Mode C's fresh keyring. Never written on a failed drill.
    `require_v2` = the recovery key is a PQ seed's: the home grant to `recovery_public` must be v2 (post-quantum),
    or the drill fails (`home_grant_scheme` reports it either way).

    A MOVED escrow (PQ4): when the principal channel is marked as moved, the drill opens the SUCCESSOR, after the full
    check of that book and the custodian's signatures (`pq_public` = the PQ words' ML-DSA-87 key, checked against the
    record). `retired_home=True` drills the old home instead, which is required to open the
    books it held at the switch; the others are listed as not required (`required: false`).
    Whether something was escrowed there AFTER the switch is `ops/home-key-successor.py check`'s question."""
    from content.book_id import book_uuid
    from content.escrow import open_keyring
    m = stack.mnembook
    home_cid = m.principal_channel_of(custodian)
    if not home_cid:
        raise SystemExit(f"FAIL: {custodian} has no principal book on this chain")
    genesis = m.genesis_hash()
    home_bk = book_uuid(genesis, int(home_cid))
    root = m.channel_custodian_metadata(int(home_cid))
    if not root:
        raise SystemExit(f"FAIL: the custodian's principal book (ch{home_cid}) has nothing anchored")
    from content.archiver import Archiver
    from content.databook import Databook
    # Opened with a throwaway key: only PUBLIC leaves are read, and the home key is what we are recovering.
    book = Databook(Archiver(stack.make_store(home_bk), m), channel_id=int(home_cid), book_uuid=home_bk,
                    key=bytes(32), repository=stack.repository)
    book.load(root)
    from content.escrow import EscrowError, escrow_paths
    from content.home_successor import NoSuccessor, check_successor_home, pin_name
    from bootstrap.home_move import linked_successor, old_home_at_the_switch, open_public
    principal, moved, required, warning = (int(home_cid), home_bk), None, None, ""
    try:
        try:
            moved = linked_successor(stack, custodian, pq_public=pq_public, book=book)
        except NoSuccessor as exc:
            try:
                real = linked_successor(stack, custodian, book=book) if pq_public is not None else None
            except NoSuccessor:
                real = None
            if real is not None:
                raise EscrowError(f"the escrow moved to {real['successor_book_uuid']}, and these are not the PQ words "
                                  f"it was signed with") from None
            warning = f"FALSE MARKER: {exc}"        # a writer's false marker must not stop a recovery
        if moved is None and retired_home:
            raise EscrowError("the escrow of this archive has not moved: there is no retired home to drill")
        if moved is not None:
            succ = (int(moved["successor_channel"]), moved["successor_book_uuid"])
            if m.channel_for_book(succ[1]) != succ[0] or book_uuid(genesis, succ[0]) != succ[1]:
                raise EscrowError(f"the successor {succ[1]} is not channel {succ[0]} on this chain")
        if retired_home:
            then = old_home_at_the_switch(stack, succ, principal)
            required = None if then is None else {home_bk, *escrow_paths(then)}
        if moved is not None and not retired_home:
            if recovery_public is not None and not require_v2:
                raise EscrowError(f"the escrow moved to {moved['successor_book_uuid']}, which the account words do not "
                                  f"open: give the PQ words with --pq-words, or drill the old home with "
                                  f"--retired-home")
            home_cid, home_bk = succ
            book, root = open_public(stack, (home_cid, home_bk)), m.channel_custodian_metadata(home_cid)
            check_successor_home(book, genesis=genesis, custodian=custodian, predecessor=principal,
                                 successor=(home_cid, home_bk), actants=m.channel_actants(home_cid),
                                 recovery_public=recovery_public, pq_public=pq_public)
        opened = open_keyring(book, home_book_uuid=home_bk, genesis=genesis, home_key=home_key,
                              recovery_private=recovery_private, recovery_public=recovery_public)
    except EscrowError as exc:
        # no home grant for these words (or it does not open): nothing below can open either
        return {"ok": False, "home": {"channel": int(home_cid), "book_uuid": home_bk}, "root": root,
                "error": str(exc), "warning": warning, "channels": [], "secrets": [],
                "unopened_entries": [], "escrowed_secrets": []}
    have = compare_keyring
    pin = stack.pinned_escrow_home() if have else None
    rows, ok = [], True
    grant_scheme = None
    if recovery_public is not None:
        from content.escrow import read_escrow
        from content.keygrants import merge_grants, scheme_for
        from content.keywrap import WRAP_SCHEME_V1
        merged = merge_grants(read_escrow(book)[2], home_bk) or {}
        grant_scheme = scheme_for(merged, recovery_public) or WRAP_SCHEME_V1
        if require_v2:
            from content.keywrap import WRAP_SCHEME_V2
            ok = grant_scheme == WRAP_SCHEME_V2
    for ch in range(1, int(m.total_channels() or 0) + 1):
        bk = book_uuid(genesis, ch)
        k = opened["keys"].get(bk)
        live = None
        if have and bk == pin:
            live = stack.escrow_home_key(bk)             # the successor's key is held under its pin, never bare
        elif have and stack.keyring.has(bk):
            live = stack.key_for(bk)
        row = {"channel": ch, "book_uuid": bk, "home": bk == home_bk, "opens": k is not None,
               "fp": fp(k) if k is not None else None, "fp_keyring": fp(live) if live is not None else None}
        if have:
            row["match"] = k is not None and live is not None and row["fp"] == row["fp_keyring"]
        else:
            row["match"] = None                      # nothing compared — reported as such (compared: false)
        if required is not None and bk not in required:
            row["required"] = False
        elif not row["opens"] or row["match"] is False:
            ok = False
        rows.append(row)
    secrets = []
    for name, live in (compare_secrets or {}).items():
        got = opened["secrets"].get(name)
        s = {"name": name, "opens": got is not None, "fp": fp(got) if got is not None else None,
             "fp_live": fp(live), "match": got is not None and fp(got) == fp(live)}
        ok = ok and s["match"]
        secrets.append(s)
    written = ""
    if write_keyring and retired_home:
        raise SystemExit("FAIL: the retired home does not hold the keys of newer books; write the keyring from the "
                         "successor (--pq-words)")
    if write_keyring and ok:
        from content.keyring import KeyRing
        if os.path.exists(write_keyring):
            raise SystemExit(f"FAIL: {write_keyring} exists — the drill never overwrites a keyring")
        keys = dict(opened["keys"])
        if moved is not None:
            keys[pin_name(home_bk)] = keys.pop(home_bk)  # under its bare uuid, old code would escrow it (PQ4)
        KeyRing(keys).save(write_keyring)
        os.chmod(write_keyring, 0o600)
        written = write_keyring
    return {"ok": ok, "compared": have, "home": {"channel": int(home_cid), "book_uuid": home_bk}, "root": root,
            "escrow_moved": moved is not None, "warning": warning, "retired_home": retired_home,
            "home_grant_scheme": grant_scheme, "channels": rows, "secrets": secrets,
            "unopened_entries": sorted(opened["failed"]), "escrowed_secrets": sorted(opened["secrets"]),
            "keyring_written": written}


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rpc", required=True)
    ap.add_argument("--store", required=True, help="gs://<bucket>/ or a local store directory (a tap disk)")
    ap.add_argument("--keyring", default="", help="the live keyring JSON to compare against (optional)")
    ap.add_argument("--custodian", default="", help="ss58 (default: derived from the words)")
    ap.add_argument("--home-key-file", default="", help="open with the home key instead of the words")
    ap.add_argument("--pq-words", action="store_true",
                    help="stdin carries the custodian's 24 PQ words (a custodian born post-quantum native), not its "
                         "account words; needs --custodian, and fails unless the home grant is v2")
    ap.add_argument("--retired-home", action="store_true",
                    help="the escrow has moved to a successor home (PQ4): drill the OLD home, with the account words "
                         "or its home key; without this the drill follows the move")
    ap.add_argument("--compare-secret", action="append", default=[], help="name:/path of a live secret")
    ap.add_argument("--index-db", default="")
    ap.add_argument("--write-keyring", default="",
                    help="after a GREEN drill, write the opened keys to a NEW keyring at this path (create-only, "
                         "0600, a locatable name like <deployment>-book-keyring.json) — Mode C step C6")
    return ap


def main(argv: Optional[list] = None, *, chain_client: Any = None, stdin: Any = None) -> int:
    args = _parser().parse_args(argv)
    priv = pub = home_key = pq_public = None
    if args.pq_words and args.retired_home:
        raise SystemExit("FAIL: the retired home is granted to the account words, not to the PQ words")
    custodian = args.custodian
    if args.home_key_file:
        with open(args.home_key_file, "rb") as f:
            raw = f.read()
        if len(raw) == 32:
            home_key = raw                                 # raw key bytes, taken as-is (never stripped)
        else:
            text = raw.decode("ascii", "replace").strip().lower()
            text = text[2:] if text.startswith("0x") else text
            try:
                home_key = bytes.fromhex(text)
            except ValueError:
                raise SystemExit("FAIL: --home-key-file holds neither 32 raw bytes nor 64 hex") from None
            if len(home_key) != 32:
                raise SystemExit("FAIL: --home-key-file holds neither 32 raw bytes nor 64 hex")
        if not custodian:
            raise SystemExit("FAIL: --home-key-file needs --custodian")
    elif args.pq_words:
        if not custodian:
            raise SystemExit("FAIL: --pq-words needs --custodian (the PQ words do not give the account)")
        words = _ke.read_words(stdin)
        from content.escrow import recovery_keypair_from_pq_seed
        try:
            priv, pub = recovery_keypair_from_pq_seed(words)
            from content import pqkeys
            from mnem_core.pq_seed import pq_mini_secret
            pq_public = pqkeys.public_from_private(pqkeys.derive_signing_seed(pq_mini_secret(words)))
        except Exception:  # noqa: BLE001 — never echo the reason, which may quote the words
            raise SystemExit("FAIL: stdin did not carry a 24-word PQ seed") from None
        finally:
            del words
    else:
        words = _ke.read_words(stdin)
        from substrateinterface import Keypair
        kp = Keypair.create_from_mnemonic(words, ss58_format=42)
        del words
        custodian = custodian or kp.ss58_address
        if kp.ss58_address != custodian:
            raise SystemExit(f"FAIL: these words are {kp.ss58_address}, not {custodian}")
        from content.escrow import recovery_keypair_from_seed, seed_of
        priv, pub = recovery_keypair_from_seed(seed_of(kp))
    compare = {}
    for spec in args.compare_secret:
        name, path = spec.split(":", 1)
        with open(path, "rb") as f:
            compare[name] = f.read()
    if args.keyring:
        stack = _ke.build(args, chain_client=chain_client)
    else:
        # THE DISASTER PATH: no keyring exists. An in-memory single-key ring keeps build_stack happy (its
        # inventory handle needs some key); it is never written, never compared, never used to open anything.
        from content.keyring import KeyRing
        stack = _ke.build(args, chain_client=chain_client, keyring=KeyRing.single(os.urandom(32)))
    r = drill(stack, custodian, recovery_private=priv, recovery_public=pub, home_key=home_key,
              compare_secrets=compare, compare_keyring=bool(args.keyring), write_keyring=args.write_keyring,
              require_v2=bool(args.pq_words), retired_home=args.retired_home, pq_public=pq_public)
    print(json.dumps(r, indent=2))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
