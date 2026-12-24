#!/usr/bin/env python3
"""Move an EXISTING archive's keyring escrow to a post-quantum home key (docs/design/post-quantum.md, PQ4).

An archive founded before the post-quantum work granted its home key, which opens every escrowed book key, to the
custodian's account words with X25519 only (v1). This moves the escrow role to a new book whose home key is granted
v2 (hybrid) to the custodian's PQ seed and to nobody else. The custodian's principal book stays where it is.

  check   READ-ONLY, no words: the DRY RUN. Says where the archive stands, what blocks a move, what a move would
          write, and what a move will NOT fix. After a move it reports what is wrong, above all any key escrowed to
          the old home since. Prints book uuids, counts and public-key prefixes, never a key. Exit 0 when nothing
          is wrong.
  move    CHAIN WRITES, on the operator's word. STDIN carries two lines: the custodian's account words, then the 24 PQ
          words. Runs `check` first and refuses on any blocker. Refuses PQ words that are not the key bound to the
          custodian on chain (`PqKeys.Bindings`), when one is bound. Creates the successor, files every held book key
          into it, proves from the chain and the PQ words alone that every one reopens, saves the new home key into
          `--keyring` under its pin, and only then switches. Run it again to continue an interrupted move or to
          repair a finished one. `--no-switch` stops before the keyring is saved.

BEFORE a move, every service that mints book keys must run code that knows the pin (`content.home_successor`).
AFTER it, load the new keyring into every one of them. A service on current code with the old keyring refuses to
escrow until then, and files what it owes at its next mint. A service on OLD code with the new
keyring puts EVERY key in it, not only the ones it mints, under the old home key for good. The new home key itself it
cannot see. `check` names the books.

WHAT A MOVE DOES NOT DO. A key escrowed under the old home key stays exposed through it for good: the old grant and
entries are public history. That includes the principal book's own content, now and later, because its content key IS
the old home key. Those books are closed only by re-keying them (PQ3). Copying their keys to the successor is for
recovery only.

  ops/home-key-successor.py check --rpc ws://127.0.0.1:9944 --store gs://<bucket>/ --keyring /dev/shm/k.json \\
                                  --custodian <ss58>
  ops/home-key-successor.py move  … --genesis 0x<hash>  < two lines on stdin
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from typing import Any, Optional

_spec = importlib.util.spec_from_file_location(
    "ops_keyring_escrow", os.path.join(os.path.dirname(os.path.abspath(__file__)), "keyring-escrow.py"))
_ke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ke)

NOT_MOVED, PREPARED, LINKED, MOVED, NATIVE = "not-moved", "prepared", "linked", "moved", "born-post-quantum"
SWITCH_WARNING = ("every service that mints book keys must already run code that knows the escrow-home pin; this "
                  "tool cannot see what they run")


def bound_pq_key(stack: Any, who: str) -> Optional[str]:
    """The hash of the ML-DSA key bound to `who` on chain, as hex, or None: nothing bound, or a runtime before 109.
    Asked of the METADATA first, so a missing storage is an answer; any other read that fails raises."""
    client = stack.mnembook._client
    if client.get_metadata_storage_function("PqKeys", "Bindings") is None:
        return None
    res = client.query("PqKeys", "Bindings", [who])
    binding = getattr(res, "value", res)
    if not binding:
        return None
    h = binding["pk_hash"]
    return (h if isinstance(h, str) else bytes(h).hex()).lower().removeprefix("0x")


def pq_key_hash(pq_words: str) -> str:
    """The hash the chain would hold for the key these PQ words give, as hex."""
    from mnem_core.pqbind import PqSigner
    return PqSigner.from_words(pq_words).pk_hash.hex()


def _home_grants(book: Any, home_bk: str) -> dict:
    from bootstrap.home_move import home_grants
    return home_grants(book, home_bk)


def _grant_history(stack: Any, home: "tuple[int, str]", live_kuri: str) -> "tuple[dict, bool]":
    from bootstrap.home_move import grant_history
    return grant_history(stack, home, live_kuri)


def _compare(stack: Any, book: Any, home_bk: str, key: Optional[bytes]) -> "tuple[set, list, list]":
    """The books a home holds a key of: (all of them, those whose entry does not open to the keyring's key, those the
    keyring lacks). Without `key` nothing is opened: only what the keyring lacks can be told."""
    from content.escrow import EscrowError, escrow_paths, open_escrowed_key
    entries, wrong, lacking = escrow_paths(book.leaf_map()), [], []
    held = set(stack.keyring.book_uuids())
    for b, p in sorted(entries.items()):
        got: Any = b""
        if key is not None:
            try:
                got = open_escrowed_key(json.loads(book.read_public(p)), home_book_uuid=home_bk, home_key=key,
                                        book_uuid=b)
            except (EscrowError, ValueError):
                got = None
        if got is None or (got and b in held and got != stack.key_for(b)):
            wrong.append(b)
        elif b not in held:
            lacking.append(b)
    return set(entries), wrong, lacking


def check(stack: Any, custodian: str, *, known: "tuple | list" = ()) -> dict:
    """`_check`, with anything that cannot be read as a report instead of a traceback."""
    try:
        return _check(stack, custodian, known=known)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "state": "unreadable", "blockers": [f"{type(exc).__name__}: {exc}"], "problems": [],
                "warnings": []}


def _check(stack: Any, custodian: str, *, known: "tuple | list" = ()) -> dict:
    """The dry run. Reads the chain, the store and the keyring; writes nothing. `blockers` stop a move; `problems` are
    wrong on an archive that already moved; `ok` = neither. `known` = books already accepted as exposed after the
    switch (their old entries stay on chain for good, so they would otherwise fail every later check)."""
    from bootstrap import home_move as hm
    from content.book_id import book_uuid
    from content.escrow import SECRET_FOLDER, escrow_paths, home_grant_path
    from content.home_successor import NoSuccessor, check_successor_home, SuccessorError
    m = stack.mnembook
    genesis = m.genesis_hash()
    blockers: list = []
    problems: list = []
    warnings: list = []
    old = hm.principal_home(stack, custodian)
    pin = stack.pinned_escrow_home()
    book = hm.open_public(stack, old)
    try:
        link = hm.linked_successor(stack, custodian, book=book)
    except NoSuccessor as exc:
        link = None
        problems.append(f"FALSE MARKER: {exc}. Until then nothing new is escrowed")
    prepared = hm.prepared_successors(stack, custodian)
    grants, leaves = _home_grants(book, old[1]), dict(book.leaf_map())
    total = int(m.total_channels() or 0)
    channel_of = {book_uuid(genesis, c): c for c in range(1, total + 1)}
    old_key = stack.key_for(old[1]) if old[1] in stack.keyring.book_uuids() else None
    entries, wrong, lacking = _compare(stack, book, old[1], old_key)
    held = [b for b in stack.keyring.book_uuids() if b in channel_of]
    ever, whole = grants, True
    if link is not None:
        state = MOVED if pin == link["successor_book_uuid"] else LINKED
    elif prepared or pin is not None:
        state = PREPARED
    else:
        state = NOT_MOVED
        if grants and set(grants.values()) == {"v2"}:
            ever, whole = _grant_history(stack, old, leaves.get(home_grant_path(old[1]), ""))
            if whole and set(ever.values()) == {"v2"} and not problems:    # a false marker makes even this one move
                state = NATIVE

    out: dict = {
        "state": state, "genesis": genesis, "custodian": custodian,
        "old_home": {"channel": old[0], "book_uuid": old[1], "escrowed_books": len(entries),
                     "grants": [{"recipient": w[:12], "scheme": s} for w, s in sorted(grants.items())]},
        "keyring_books_on_chain": len(held),
    }
    if state == NATIVE:
        return {**out, "ok": True, "blockers": [], "problems": [], "warnings": [],
                "note": "the home key was only ever granted v2; there is nothing to move"}
    if not whole:
        warnings.append("the home key's grant is v2 now, but its whole history could not be read, so whether it was "
                        "ever granted v1 is NOT known")
    elif ever is not grants and "v1" in ever.values():
        warnings.append("the home key's grant is v2 now, but an earlier version was v1, and that is public history")

    # ---- what stops a move that has not switched yet
    if old_key is None:
        blockers.append(f"the keyring does not hold the old home key by name ({old[1]})")
    if link is None:
        if wrong:
            blockers.append("these old escrow entries do not open to the keyring's key, so one of the two is wrong: "
                            + ", ".join(wrong) + " (settle them with ops/keyring-escrow.py check/stage)")
        if len(prepared) > 1:
            blockers.append("more than one successor was prepared: channels "
                            + ", ".join(str(p["successor_channel"]) for p in prepared))
        if pin is not None and pin not in {p["successor_book_uuid"] for p in prepared}:
            blockers.append(f"the keyring pins {pin}, which is not a successor of this home")
        if hm.marker_refusal(stack, old):
            blockers.append(hm.marker_refusal(stack, old))
    succ = link or (prepared[0] if len(prepared) == 1 else None)
    if succ is None and not m.is_node_in_custodian_set(custodian):
        blockers.append("the custodian is not in the chain's custodian set, so it cannot create the new channel")
    if custodian not in m.channel_actants(old[0]):
        blockers.append(f"the custodian is not a writer of its own principal book (ch{old[0]})")
    # The record of the move is signed with the PQ words' key, so that must be the key the chain knows the custodian by.
    # Not asked once REALLY switched (the marker alone may be false): a repair needs the words the move was made with.
    bound = out["custodian_pq_key_on_chain"] = bound_pq_key(stack, custodian)
    done = succ is not None and hm.switched(stack, (int(succ["successor_channel"]), succ["successor_book_uuid"]), old)
    out["pq_words_must_be_the_bound_key"] = bool(bound) and not done
    if not bound and not done:
        warnings.append("no PQ key is bound to this custodian on chain, so `move` cannot tell whether the PQ words it "
                        "is given are the right ones")

    to_file = set(held) | set(lacking) | {old[1]}
    if succ is not None:
        from mnem_core.pqbind import blake2_256
        home = (int(succ["successor_channel"]), succ["successor_book_uuid"])
        sbook = hm.open_public(stack, home)
        there = set(escrow_paths(sbook.leaf_map()))
        to_file -= there | {home[1]}
        out["successor"] = {"channel": home[0], "book_uuid": home[1], "escrowed_books": len(there),
                            "home_grant_recipient": succ["home_grant_recipient"][:12]}
        try:
            own = check_successor_home(sbook, genesis=genesis, custodian=custodian, predecessor=old, successor=home,
                                       actants=m.channel_actants(home[0]))
            # its OWN record, which only the custodian writes: the copy in the principal book is any writer's to
            # re-sign with another ML-DSA key, since the custodian's signature does not cover that key
            if bound and not done and blake2_256(bytes.fromhex(own["ml_dsa_87_public"])).hex() != bound:
                blockers.append(f"the successor on ch{home[0]} was prepared with other PQ words than the key bound to "
                                f"the custodian on chain now (bound or rotated since). It must not be switched to, "
                                f"and this tool does not replace a prepared successor")
        except SuccessorError as exc:
            blockers.append(str(exc))
        if home[1] in wrong and home[1] not in stack.keyring.book_uuids():
            blockers.append(f"the old home holds an entry named after the successor ({home[1]}) that does not open: a "
                            f"writer of the principal book filed junk there. Unfile it")
        elif home[1] in entries or home[1] in stack.keyring.book_uuids():
            blockers.append(f"the NEW home key is held or escrowed as an ordinary book key ({home[1]}): treat it as "
                            f"exposed and do not use this successor")

    # ---- what is wrong after the switch: `move` run again repairs the first three
    if link is not None:
        if state == LINKED:
            problems.append("the archive is switched, but this keyring does not hold the new home key: load the "
                            "current keyring, or run `move` again with the PQ words to put the key back in it")
        if hm.filed_link(stack, custodian, book=book) is None:
            problems.append("the signed link is missing from the principal book (a writer dropped it); minting is "
                            "not affected; run `move` again to file it")
        home_key = stack.escrow_home_key(home[1]) if state == MOVED else None
        _all, other, absent = _compare(stack, sbook, home[1], home_key)
        if other:
            problems.append(f"the successor holds other keys than this keyring for {', '.join(other)}: the keyring may "
                            f"be an old copy, or hold a newer key that was never filed. Load the newest one. Keep a "
                            f"copy before rebuilding one from the chain with ops/recovery-drill.py --pq-words --write-keyring")
        if absent:
            problems.append(f"this keyring lacks {len(absent)} book key(s) the successor holds, so it is an old copy: "
                            f"load the newest one, or run `move` again, which brings them in (it stops if this copy holds "
                            f"another key for a book: then only the newest one will do)")
        if to_file:
            problems.append(f"{len(to_file)} book key(s) are not in the successor yet: " + ", ".join(sorted(to_file))
                            + "; the next mint files those the keyring holds, and `move` run again files them all")
        late = hm.escrowed_since_the_switch(stack, home, old)
        if late is None:
            problems.append("the successor has no record of the switch, so whether anything was escrowed under the "
                            "old home key since is NOT known; run `move` again")
        else:
            out["escrowed_in_the_old_home_since"] = [
                {"channel": channel_of.get(b), "book_uuid": b, "known": b in set(known)} for b in late]
            fresh = [b for b in late if b not in set(known)]
            if fresh:
                problems.append(f"{len(fresh)} book key(s) were escrowed under the OLD home key after the switch, and "
                                f"are exposed through it for good. A service on code from before PQ4 did this, and "
                                f"does it to EVERY key in its keyring: update it first, then re-key those books. "
                                f"Pass --known <book uuid> for each one dealt with")
        if wrong:
            warnings.append(f"{len(wrong)} old escrow entries no longer match the keyring (books re-keyed since); the "
                            f"old home is no longer used")
    else:
        warnings.append(SWITCH_WARNING)
        if set(grants.values()) == {"v1", "v2"}:
            warnings.append("the OLD home key also has a v2 grant beside its v1 one. That closes nothing: the v1 "
                            "grant still opens it. Only the move does")
        if lacking:
            warnings.append(f"{len(lacking)} book key(s) are in the old home but not in this keyring, which may be an "
                            f"old copy; a move carries them over")
        if succ is None:
            empty = [c for b, c in channel_of.items() if b not in held and b not in entries
                     and m.channel_configurator(c) == custodian and m.is_never_anchored(c)]
            if empty:
                warnings.append("empty channels of the custodian, one of which may be left from an interrupted move "
                                f"and can be used with --successor-channel: {', '.join(map(str, sorted(empty)))}")
        out["would_write"] = {
            "new_channels": 0 if succ else 1,
            "book_keys_filed_in_the_successor": len(to_file),
            "anchors": (0 if succ else 1) + (1 if to_file else 0) + 2,
            "principal_channel": "one marker arikuri; /_successor.yobj and its type; nothing else",
            "keyring": "one new entry, escrow-home:<successor>, and any key it lacked",
        }
    nowhere = sorted(c for b, c in channel_of.items() if b not in held and b not in entries
                     and (succ is None or (b != succ["successor_book_uuid"] and b not in there)))
    if nowhere:
        warnings.append("no key is held or escrowed for these channels, so no words recover them, before or after a "
                        f"move: {', '.join(map(str, nowhere))}")
    out["still_exposed_after_a_move"] = {
        "why": "escrowed under a home key that was granted v1, in public history: closed only by re-keying each book, "
               "and then only for what is written after that",
        "books": len(entries),
        "principal_book": f"ch{old[0]}: its content key IS the old home key, for what it holds and what it gets later",
        "secrets_to_rotate_at_their_source": sorted(
            p.rsplit("/", 1)[-1][:-5] for p in leaves if p.startswith(SECRET_FOLDER + "/") and p.endswith(".yobj")),
    }
    out["custodian_free_balance"] = str(m.free_balance(custodian))
    return {**out, "ok": not blockers and not problems and whole, "blockers": blockers, "problems": problems,
            "warnings": warnings}


def move(stack: Any, *, signer: Any, pq_words: str, keyring_path: str, channel: Optional[int] = None,
         switch: bool = True, say: Any = lambda _line: None) -> dict:
    """The move (CHAIN WRITES). Every step reads the chain first and writes only what is missing, so running it again
    continues an interrupted move and repairs a finished one."""
    from bootstrap import home_move as hm
    cust = signer.ss58_address
    r = check(stack, cust)
    if r["blockers"]:
        raise SystemExit("REFUSED: " + "; ".join(r["blockers"]) + ". Nothing was written")
    if r["state"] == NATIVE:
        raise SystemExit("REFUSED: " + r["note"])
    if r["pq_words_must_be_the_bound_key"] and pq_key_hash(pq_words) != r["custodian_pq_key_on_chain"]:
        raise SystemExit("REFUSED: the PQ words are not the key bound to this custodian on chain "
                         f"(0x{r['custodian_pq_key_on_chain'][:16]}…). Nothing was written")
    try:                                                  # the save this move ends with, tried before any chain write
        stack.keyring.save(keyring_path, merge=True)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"REFUSED: the keyring cannot be saved at {keyring_path} ({exc}). "
                         f"Nothing was written") from None
    who = {"signer": signer, "pq_seed": pq_words}
    if r.get("successor"):
        home = (r["successor"]["channel"], r["successor"]["book_uuid"])
        say(f"continuing with the successor already on chain: ch{home[0]}")
    else:
        home = hm.create_successor(stack, channel=channel, **who)
        say(f"created the successor: ch{home[0]}; its home key is granted v2 to the PQ words only")
    filed = hm.adopt_successor(stack, home, **who)
    say(f"filed {len(filed)} book key(s) in it")
    proof = hm.prove_successor(stack, home, **who)
    say(f"proved from the chain and the PQ words alone: {proof['books_reopened']} book key(s) reopen")
    out = {"successor": {"channel": home[0], "book_uuid": home[1]}, "filed": len(filed), **proof}
    if not switch:
        return {**out, "switched": r["state"] in (LINKED, MOVED),
                "next": "the keyring was not changed; run move again without --no-switch to switch"}
    stack.keyring.save(keyring_path, merge=True)
    say("saved the new home key in the keyring, under its pin")
    hm.link_successor(stack, home, saved_keyring=keyring_path, **who)
    say("switched: the principal channel is marked, and links the successor")
    return {**out, "switched": True,
            "next": "load this keyring into every service that mints, then run check and "
                    "ops/recovery-drill.py --pq-words"}


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=("check", "move"))
    ap.add_argument("--rpc", required=True)
    ap.add_argument("--store", required=True, help="gs://<bucket>/ or a local store directory")
    ap.add_argument("--keyring", required=True, help="the archive's keyring JSON (tmpfs on a node); move adds the pin")
    ap.add_argument("--custodian", required=True, help="the custodian's ss58 address")
    ap.add_argument("--index-db", default="", help="scratch index path (default: a fresh temp dir)")
    ap.add_argument("--known", action="append", default=[], metavar="BOOK_UUID",
                    help="check: a book already known to be escrowed in the old home since the switch, and dealt with")
    ap.add_argument("--genesis", default="", help="move: the chain's genesis hash, from `check`; refuses any other")
    ap.add_argument("--successor-channel", type=int, default=None,
                    help="move: use this EMPTY channel of the custodian (one an interrupted move created)")
    ap.add_argument("--no-switch", action="store_true", help="move: prepare and prove the successor, do not link it")
    return ap


def main(argv: Optional[list] = None, *, chain_client: Any = None, stdin: Any = None) -> int:
    args = _parser().parse_args(argv)
    if args.action == "check":
        r = check(_ke.build(args, chain_client=chain_client), args.custodian, known=args.known)
        print(json.dumps(r, indent=2))
        return 0 if r["ok"] else 1
    if not args.genesis:
        raise SystemExit("REFUSED: move needs --genesis <hash>, the chain it is meant for (`check` prints it)")
    stdin = stdin or sys.stdin
    kp, _priv, _pub = _ke.custodian_from_words(_ke.read_words(stdin), args.custodian)
    pq_words = stdin.readline().strip()
    if len(pq_words.split()) != 24:
        raise SystemExit("REFUSED: the second line of stdin did not carry the custodian's 24 PQ words")
    from content.escrow import EscrowConfig
    try:
        escrow = EscrowConfig.from_pq_seed(kp, pq_words)
    except Exception:  # noqa: BLE001 (the reason may quote the words: never echo it)
        raise SystemExit("REFUSED: the second line is not a PQ seed this custodian can use (24 valid words, and not "
                         "its account words)") from None
    stack = _ke.build(args, chain_client=chain_client, escrow=escrow)
    if stack.mnembook.genesis_hash().lower() != args.genesis.lower():
        raise SystemExit("REFUSED: this is another chain (its genesis hash is not --genesis). Nothing was written")
    from bootstrap.home_move import HomeMoveError
    from content.escrow import EscrowError
    try:
        r = move(stack, signer=kp, pq_words=pq_words, keyring_path=args.keyring, channel=args.successor_channel,
                 switch=not args.no_switch, say=lambda line: print(line, file=sys.stderr))
    except (HomeMoveError, EscrowError) as exc:
        raise SystemExit(f"STOPPED: {exc}") from None
    print(json.dumps(r, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
