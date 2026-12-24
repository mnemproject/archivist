#!/usr/bin/env python3
"""K2 keyring escrow for an EXISTING deployment: check, stage, push (docs/k2-keyring-escrow-build-plan.md).

New books escrow themselves at mint (`Stack.mint_book_key` → `flush_escrow`). This tool brings a deployment
whose books predate K2 up to the same state, and seals irreplaceable chain seeds (a validator's session seed)
beside the keyring:

  check   READ-ONLY. Which keyring books on this chain have no escrow entry in the custodian's principal book,
          which entries are STALE (do not open to the keyring's current key — a re-mint left them behind),
          which entries name books the keyring does not hold, whether the home key's grant is filed, and which
          named secrets are escrowed. Prints book uuids, counts and 12-hex fingerprints of PUBLIC keys only.
          Exit 0 when nothing is missing.
  stage   The custodian's recovery words on STDIN. Builds every missing entry (+ the home grant + each --secret),
          VERIFIES each one opens (escrowed keys with the home key, the home grant with the words-derived key,
          secrets back to their input) and matches the keyring, and writes a staged batch of CIPHERTEXT only
          (0600). Idempotent: an entry already escrowed AND current is skipped. A STALE entry is replaced
          only with `--supersede <book>` AND when the book's sealed content opens with the keyring's key (an
          older keyring copy can never overwrite a correct chain entry). Files nothing. The batch holds
          12-hex fingerprints so push can verify what it filed; the chain leaves record no hash.
  push    The custodian's recovery words on STDIN. Re-checks the staged batch against the live chain (the home book
          must not have moved since staging), files it in ONE anchor pinned to that root, reads every entry back,
          and re-opens the whole keyring with the words alone. THIS IS A CHAIN WRITE: run it on the operator's word.

POST-QUANTUM (build plan N2). The words this tool takes are the custodian's ACCOUNT words, whose X25519 key is a v1
home grant: right for an existing deployment's custodian (its home key moves only at PQ4). A custodian born
post-quantum native has its home key granted v2 to its PQ seed at the first mint (`content.custodian_escrow`);
against that leaf this tool's v1 home grant is refused by mnem-core (no second, v1 grant), and its drill is
`ops/recovery-drill.py --pq-words`. Once an archive's escrow has moved to a successor home (PQ4,
`ops/home-key-successor.py`), every action here works on that successor, named by the keyring's `escrow-home:` pin.

Key material never leaves the process: the keyring and any secret are read from files (tmpfs on a node —
/dev/shm), the words from stdin; nothing is put in argv, printed, or written except the sealed batch.

  ops/keyring-escrow.py check --rpc ws://127.0.0.1:9944 --store gs://<bucket>/ --keyring /dev/shm/k.json \\
                              --custodian <ss58>
  ops/keyring-escrow.py stage ... --stage /dev/shm/escrow-stage.json \\
                              [--secret portkey-chain-validator-1-session:validator-session-seed:/dev/shm/seed]
  ops/keyring-escrow.py push  ... --stage /dev/shm/escrow-stage.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from typing import Any, Optional

STAGE_VERSION = 1


def fp(b: bytes) -> str:
    """A 12-hex fingerprint for COMPARING two copies of a key — never enough to recover it."""
    return hashlib.sha256(bytes(b)).hexdigest()[:12]


# ---- wiring ----------------------------------------------------------------------------------------------

def build(args: Any, *, chain_client: Any = None, escrow: Any = False, keyring: Any = None) -> Any:
    """A read-only stack over the deployment: its keyring loaded from `--keyring` (never written — this
    tool mints nothing; `escrow=False` is therefore correct), the content store, and a scratch index.

    The stack's own `inventory` handle is never used here, but `build_stack` keys it at build time — so it is
    pointed at a book the keyring HOLDS (any one), never at the literal `inventory` a deployment keyring
    need not carry (a flat per-book keyring raised KeyError here). `keyring` overrides `--keyring` (the
    drill passes an in-memory ring when it has no comparison keyring)."""
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.keyring import KeyRing
    kr = keyring if keyring is not None else KeyRing.load(args.keyring)
    held = kr.book_uuids()
    inv = {"inventory_book_uuid": held[0]} if held else {}
    store = args.store
    index_db = args.index_db or os.path.join(tempfile.mkdtemp(prefix="keyring-escrow-"), "index.db")
    if store.startswith("gs://"):
        cfg = default_config("cloud", chain_url=args.rpc, cloud_store_ref=store, index_db_path=index_db, **inv)
    else:
        cfg = default_config("local", chain_url=args.rpc, storage_dir=store, index_db_path=index_db, **inv)
    if chain_client is None:
        from mnembook.client import dial_substrate
        chain_client = dial_substrate(args.rpc)
    return build_stack(cfg, chain_client=chain_client, keyring=kr, escrow=escrow)


def read_words(stream: Any = None) -> str:
    words = (stream or sys.stdin).readline().strip()
    from content.seed_words import ACCEPTED_WORD_COUNTS
    if len(words.split()) not in ACCEPTED_WORD_COUNTS:
        raise SystemExit("REFUSED: stdin did not carry the custodian's recovery words (12, 15, 18, 21 or 24)")
    return words


def custodian_from_words(words: str, expect: str) -> "tuple[Any, bytes, bytes]":
    """(keypair, recovery_private, recovery_public). Refuses words that are not the named custodian's."""
    from substrateinterface import Keypair

    from content.escrow import recovery_keypair_from_seed, seed_of
    kp = Keypair.create_from_mnemonic(words, ss58_format=42)
    if kp.ss58_address != expect:
        raise SystemExit(f"REFUSED: these words are {kp.ss58_address}, not the custodian {expect}")
    priv, pub = recovery_keypair_from_seed(seed_of(kp))
    return kp, priv, pub


def home_of(stack: Any, custodian: str) -> "tuple[int, str]":
    """The custodian's principal book: the escrow home until the escrow moves (PQ4), and after that still the home that
    exposes every key it ever held. `current_home` is the one in use."""
    from content.book_id import book_uuid
    cid = stack.mnembook.principal_channel_of(custodian)
    if not cid:
        raise SystemExit(f"REFUSED: {custodian} has no principal book on this chain")
    bk = book_uuid(stack.mnembook.genesis_hash(), int(cid))
    if not stack.keyring.has(bk):
        raise SystemExit(f"REFUSED: the keyring does not hold the home book's key ({bk}, ch{cid})")
    return int(cid), bk


def current_home(stack: Any, custodian: str) -> "tuple[int, str]":
    """The escrow home in use: the successor this keyring pins (PQ4), else the custodian's principal book. A principal
    channel marked as moved, with a keyring that pins none, REFUSES: that keyring predates the move."""
    from bootstrap.home_move import linked_successor
    from content.home_successor import SuccessorError
    try:
        pinned = stack.pinned_escrow_home()
        if pinned is not None:
            return int(stack.mnembook.channel_for_book(pinned)), pinned
        principal = home_of(stack, custodian)
        linked = linked_successor(stack, custodian)
    except SuccessorError as exc:
        raise SystemExit(f"REFUSED: {exc}") from None
    if linked is not None:
        raise SystemExit(f"REFUSED: the escrow moved to {linked['successor_book_uuid']} and this keyring does not hold "
                         f"its key (no escrow-home pin): use the current keyring")
    return principal


def parse_secrets(specs: "list[str]") -> dict:
    """`name:purpose:/path` → {name: (purpose, bytes)}. The file is read as-is (no newline stripping)."""
    out = {}
    for spec in specs or ():
        try:
            name, purpose, path = spec.split(":", 2)
        except ValueError:
            raise SystemExit(f"REFUSED: --secret takes name:purpose:/path, got {spec!r}") from None
        with open(path, "rb") as f:
            data = f.read()
        if not data:
            raise SystemExit(f"REFUSED: secret file for {name!r} is empty")
        out[name] = (purpose, data)
    return out


# ---- check -----------------------------------------------------------------------------------------------

def check(stack: Any, custodian: str) -> dict:
    """The read-only report. Book uuids, counts, public-key fingerprints — no key material."""
    from content.escrow import EscrowError, SECRET_FOLDER, escrow_paths, home_grant_path, open_escrowed_key
    from content.home_successor import PIN_PREFIX
    home = current_home(stack, custodian)
    home_cid, home_bk = home
    home_key = stack.escrow_home_key(home_bk)
    book = stack.open_book(home_bk, home_cid, key=home_key)
    root = stack.mnembook.channel_custodian_metadata(home_cid) or ""
    paths = set()
    if root:
        book.load(root)
        paths = set(book.leaf_map())
    escrowed = escrow_paths(paths)
    candidates = stack._escrow_candidates(home_bk)
    stale = []                 # an entry that does not open to the keyring's CURRENT key (e.g. after a re-mint)
    for b, p in sorted(escrowed.items()):
        if not stack.keyring.has(b):
            continue
        try:
            held = open_escrowed_key(json.loads(book.read_public(p)), home_book_uuid=home_bk, home_key=home_key)
        except (EscrowError, ValueError):
            held = None
        if held != stack.key_for(b):
            stale.append(b)
    grant_path = home_grant_path(home_bk)
    recipients = []
    if grant_path in paths:
        recipients = sorted((json.loads(book.read_public(grant_path)).get("grants") or {}))
    return {
        "home": {"channel": home_cid, "book_uuid": home_bk},
        "keyring_books_on_chain": len(candidates) + 1,
        "escrowed": len(escrowed),
        "missing": sorted(b for b in candidates if b not in escrowed),
        "stale": stale,
        "keyring_not_on_chain": sorted(b for b in stack.keyring.book_uuids()
                                       if b != home_bk and not b.startswith(PIN_PREFIX) and b not in set(candidates)),
        "not_in_keyring": sorted(b for b in escrowed if not stack.keyring.has(b)),
        "home_grant_recipients": [r[:12] for r in recipients],
        "secrets": sorted(p.rsplit("/", 1)[-1][:-5] for p in paths
                          if p.startswith(SECRET_FOLDER + "/") and p.endswith(".yobj")),
    }


# ---- stage -----------------------------------------------------------------------------------------------

CONTENTLESS, UNDECIDED, NEITHER = "contentless", "undecided", "neither"


def sealing_key(stack: Any, book_uuid: str, keys: "dict[str, bytes]", *, max_leaves: int = 200) -> str:
    """Which of `keys` ({label: key}) actually SEALS the book's content — the arbiter when the chain's escrow
    and the keyring disagree. Trial-decrypts the book's SEALED leaves from the anchored root (no index).
    Returns a label, or:
      CONTENTLESS — the book has no anchored root, or its leaves are all PUBLIC (plaintext JSON): no sealed
                    content exists that a supersede could strand;
      NEITHER     — sealed leaves exist and neither key opens them (refuse: something else is wrong);
      UNDECIDED   — the book's channel is unknown, a blob could not be read (a wrong or partial store looks
                    exactly like this), or the cap ran out before a verdict. Never treated as a pass.
    It scans EVERY sealed leaf (to the cap) and answers "chain" if the chain's key opens ANY of them — a book
    whose content is sealed under both keys (an already-broken re-mint) must never lose the chain's copy.
    Cross-book shortcut leaves (grafts) hold another book's bytes and are skipped."""
    import json as _json
    from content.archiver import Archiver
    from content.databook import Databook
    m = stack.mnembook
    cid = m.channel_for_book(book_uuid)
    if cid is None:
        return UNDECIDED
    root = m.channel_custodian_metadata(int(cid))
    if not root:
        return CONTENTLESS
    book = Databook(Archiver(stack.make_store(book_uuid), m), channel_id=int(cid), book_uuid=book_uuid,
                    key=bytes(32), repository=stack.repository)
    try:
        book.load(root)
        kuris = list(book.leaf_map().values())
    except Exception:  # noqa: BLE001 — the tree itself is unreadable from this store
        return UNDECIDED
    from content import chunked, navigate
    from content.crypto import DecryptionError
    store = book._tree.store
    sealed_seen = 0
    opened_by: set = set()
    for leaf in kuris[:max_leaves]:
        try:
            # follow an ingested document leaf (a cleartext yObj) to its sealed bytes — `retrieve_leaf`'s rule
            ck = navigate.content_kuri_of(store, leaf, book_uuid=book_uuid)
        except navigate.NotInTree:
            continue                                   # a cross-book SHORTCUT (a graft): another book's bytes
        except Exception:  # noqa: BLE001 — an unreadable leaf: no verdict from this store
            return UNDECIDED
        try:
            blob = bytes(store.get(ck))
        except Exception:  # noqa: BLE001 — a missing/unreadable blob: no verdict from this store
            return UNDECIDED
        if ck == leaf:
            try:
                _json.loads(blob)
                continue                               # a PUBLIC leaf (plaintext yObj): proves nothing
            except Exception:  # noqa: BLE001 — not JSON: a sealed record or a raw sealed file leaf
                pass
        sealed_seen += 1
        for label, k in keys.items():
            try:
                book.archiver.unseal(ck, blob, int(cid), key=k)
                opened_by.add(label)
            except chunked.ChunkedBlobError:
                opened_by.add(label)                   # its chunk MANIFEST opened under this key
            except DecryptionError:
                continue                               # not this key
        if "chain" in opened_by:
            return "chain"                             # ANY content under the chain's key: never supersede it
    if len(kuris) > max_leaves:
        return UNDECIDED
    if opened_by:
        # scanned to the end: no leaf opened under "chain", so a single remaining label is the verdict
        return sorted(opened_by)[0] if len(opened_by) == 1 else UNDECIDED
    return NEITHER if sealed_seen else CONTENTLESS


def stage(stack: Any, custodian: str, *, recovery_private: bytes, recovery_public: bytes,
          secrets: Optional[dict] = None, supersede: "tuple | list" = ()) -> dict:
    """Plan + VERIFY every missing entry; return the staged batch (ciphertext only) with fingerprints.

    A STALE entry (on chain, but not opening to the keyring's current key) is re-staged ONLY when named in
    `supersede`, and only when the book's own sealed content agrees with the keyring (`sealing_key`). An older
    keyring copy — the off-system backup, say — would otherwise overwrite a correct chain entry with a dead
    key, and the drill against that same keyring would pass. A book with no sealed content to arbitrate is
    superseded on the operator's word alone (`supersede`), which is the re-mint-of-a-contentless-book case."""
    from content.escrow import (ESCROWED_KEY_YTYPE, ESCROWED_SECRET_YTYPE, open_escrowed_key,
                                open_escrowed_secret, open_home_key)
    from content.keygrants import KEYGRANTS_YTYPE
    home = current_home(stack, custodian)
    home_cid, home_bk = home
    home_key = stack.escrow_home_key(home_bk)
    base, want = stack.plan_escrow(home, secrets=secrets, recovery_public=recovery_public, verify=True)
    stale = set(check(stack, custodian)["stale"])
    unasked = sorted(stale - set(supersede))
    if unasked:
        raise SystemExit("REFUSED: these escrow entries are STALE (they do not open to the keyring's key): "
                         + ", ".join(unasked) + ". Check which key seals each book's content, then re-run with "
                         "--supersede <book_uuid> for each one the KEYRING is right about. Nothing staged.")
    for b in sorted(stale):
        from content.escrow import escrow_leaf_path
        book = stack.open_book(home_bk, home_cid, key=home_key)
        book.load(base)
        try:
            held = open_escrowed_key(json.loads(book.read_public(escrow_leaf_path(b))), home_book_uuid=home_bk,
                                     home_key=home_key, book_uuid=b)
        except Exception:  # noqa: BLE001 — an unopenable entry carries no competing key
            held = None
        cands = {"keyring": stack.key_for(b)}
        if held is not None:
            cands["chain"] = held
        verdict = sealing_key(stack, b, cands)
        print(f"supersede {b}: keyring {fp(cands['keyring'])} · chain "
              f"{fp(held) if held is not None else 'unopenable'} · content sealed by: {verdict}", file=sys.stderr)
        if verdict == "chain":
            raise SystemExit(f"REFUSED: book {b}'s content is sealed with the key the CHAIN escrows, not the "
                             f"keyring's — this keyring is older than the chain. Nothing staged.")
        if verdict in (UNDECIDED, NEITHER):
            raise SystemExit(f"REFUSED: cannot tell which key seals book {b}'s content ({verdict}: a wrong or "
                             f"partial --store, an unbound book, or neither key opens it). Nothing staged.")
    genesis = stack.mnembook.genesis_hash()
    fingerprints = {}
    for p, (y, yt, label) in want.items():
        if yt == ESCROWED_KEY_YTYPE:
            got = open_escrowed_key(y, home_book_uuid=home_bk, home_key=home_key)
            if got != stack.key_for(label):
                raise SystemExit(f"REFUSED: the staged entry for {label} does not open to the keyring's key")
        elif yt == KEYGRANTS_YTYPE:
            got = open_home_key(y, recovery_private, recovery_public)
            if got != home_key:
                raise SystemExit("REFUSED: the home grant does not open to the home key with these words")
        elif yt == ESCROWED_SECRET_YTYPE:
            name = label.split(":", 1)[1]
            got = open_escrowed_secret(y, genesis=genesis, home_key=home_key)
            if got != secrets[name][1]:
                raise SystemExit(f"REFUSED: the staged secret {name!r} does not open back to its input")
        else:
            raise SystemExit(f"REFUSED: unexpected ytype {yt!r} in the plan")
        fingerprints[label] = fp(got)
    batch = {"version": STAGE_VERSION, "custodian": custodian, "genesis": genesis,
             "home": [home_cid, home_bk], "base": base,
             "entries": {p: {"ytype": yt, "label": label, "yobj": y} for p, (y, yt, label) in want.items()},
             "fingerprints": fingerprints}
    _refuse_plaintext(json.dumps(batch).encode(), stack, secrets)
    return batch


def _refuse_plaintext(blob: bytes, stack: Any, secrets: Optional[dict]) -> None:
    """Belt and braces: a staged batch must carry no key or secret in any common encoding."""
    import base64
    needles = [stack.key_for(b) for b in stack.keyring.book_uuids()]
    needles += [v for _p, v in (secrets or {}).values()]
    for n in needles:
        for enc in (n, n.hex().encode(), n.hex().upper().encode(), base64.b64encode(n)):
            if len(enc) >= 16 and enc in blob:
                raise SystemExit("REFUSED: the staged batch would carry key material — nothing written")


def write_stage(path: str, batch: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(batch, f, indent=1, sort_keys=True)


# ---- push ------------------------------------------------------------------------------------------------

def push(stack: Any, batch: dict, *, signer: Any, recovery_private: bytes, recovery_public: bytes) -> dict:
    """File a staged batch (CHAIN WRITE), read it back, and re-open the whole keyring with the words alone. After the
    escrow moved to a successor (PQ4) the account words open nothing there, so it is re-opened with the home key, and
    `opened_with` says so: the PQ words' own proof is `ops/recovery-drill.py --pq-words`."""
    from content.escrow import open_keyring
    if batch.get("version") != STAGE_VERSION:
        raise SystemExit(f"REFUSED: staged batch version {batch.get('version')!r} is not {STAGE_VERSION}")
    custodian = batch["custodian"]
    if getattr(signer, "ss58_address", signer) != custodian:
        raise SystemExit("REFUSED: the signer is not the custodian the batch was staged for")
    home = current_home(stack, custodian)
    if list(home) != list(batch["home"]) or stack.mnembook.genesis_hash() != batch["genesis"]:
        raise SystemExit("REFUSED: the batch was staged for another home book or chain")
    live = stack.mnembook.channel_custodian_metadata(home[0]) or ""
    if live != batch["base"]:
        raise SystemExit("REFUSED: the home book moved since staging — re-run `stage` (nothing was written)")
    want = {p: (e["yobj"], e["ytype"], e["label"]) for p, e in batch["entries"].items()}
    filed = stack.apply_escrow(home, batch["base"], want, signer=signer)
    root = stack.mnembook.channel_custodian_metadata(home[0])
    book = stack.open_book(home[1], home[0], key=stack.escrow_home_key(home[1]))
    book.load(root)
    moved = stack.pinned_escrow_home() == home[1]
    opened = open_keyring(book, home_book_uuid=home[1], genesis=batch["genesis"],
                          home_key=stack.escrow_home_key(home[1]) if moved else None,
                          recovery_private=recovery_private, recovery_public=recovery_public)
    # a successor home's key is held under its pin, and the entries opening with it is its comparison
    mismatched = [b for b, k in opened["keys"].items()
                  if not (moved and b == home[1]) and stack.keyring.has(b) and stack.key_for(b) != k]
    for label, want_fp in batch["fingerprints"].items():
        if label.startswith("secret:"):
            got = opened["secrets"].get(label.split(":", 1)[1])
        elif label == home[1]:
            got = opened["home_key"]
        else:
            got = opened["keys"].get(label)
        if got is None or fp(got) != want_fp:
            mismatched.append(label)
    return {"filed": filed, "root": root, "opened_with": "home key" if moved else "words", "opened_books": len(opened["keys"]),
            "opened_secrets": sorted(opened["secrets"]), "failed": sorted(opened["failed"]),
            "mismatched": sorted(set(mismatched))}


# ---- cli -------------------------------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=("check", "stage", "push"))
    ap.add_argument("--rpc", required=True)
    ap.add_argument("--store", required=True, help="gs://<bucket>/ or a local store directory")
    ap.add_argument("--keyring", required=True, help="the deployment's keyring JSON (tmpfs on a node)")
    ap.add_argument("--custodian", required=True, help="the custodian's ss58 address")
    ap.add_argument("--index-db", default="", help="scratch index path (default: a fresh temp dir)")
    ap.add_argument("--stage", default="", help="the staged batch path (stage writes it, push reads it)")
    ap.add_argument("--secret", action="append", default=[], help="name:purpose:/path (stage only)")
    ap.add_argument("--supersede", action="append", default=[],
                    help="book uuid whose STALE escrow entry may be replaced (stage only; the book's sealed "
                         "content must agree with the keyring)")
    return ap


def main(argv: Optional[list] = None, *, chain_client: Any = None, stdin: Any = None) -> int:
    args = _parser().parse_args(argv)
    if args.action == "check":
        r = check(build(args, chain_client=chain_client), args.custodian)
        print(json.dumps(r, indent=2))
        return 0 if not r["missing"] and not r["stale"] and r["home_grant_recipients"] else 1
    if not args.stage:
        raise SystemExit("REFUSED: stage/push need --stage <path>")
    words = read_words(stdin)
    kp, priv, pub = custodian_from_words(words, args.custodian)
    del words
    stack = build(args, chain_client=chain_client)
    if args.action == "stage":
        if os.path.exists(args.stage):
            raise SystemExit(f"REFUSED: {args.stage} exists — staging never overwrites a batch")
        batch = stage(stack, args.custodian, recovery_private=priv, recovery_public=pub,
                      secrets=parse_secrets(args.secret), supersede=args.supersede)
        write_stage(args.stage, batch)
        print(json.dumps({"staged": len(batch["entries"]), "home": batch["home"], "base": batch["base"],
                          "fingerprints": batch["fingerprints"]}, indent=2))
        return 0
    if args.secret:
        raise SystemExit("REFUSED: --secret belongs to stage; push files exactly what was staged")
    with open(args.stage) as f:
        batch = json.load(f)
    r = push(stack, batch, signer=kp, recovery_private=priv, recovery_public=pub)
    print(json.dumps(r, indent=2))
    return 0 if not r["failed"] and not r["mismatched"] else 1


if __name__ == "__main__":
    sys.exit(main())
