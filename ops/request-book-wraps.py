#!/usr/bin/env python3
"""Which wraps of a request book's key are v1 (X25519 only) and which are v2 (post-quantum)? READ-ONLY.

An archive's request book has ONE content key, and every seated address holds a copy of it, wrapped to that address's
encryption key (docs/design/request-books-post-quantum.md). One v1 copy is enough to open the whole book to someone who
stores it today and can break X25519 later, so the book is only as strong as its weakest wrap. This report lists them.

  WHAT IS OBSERVED AND WHAT IS INFERRED. An operator is given the request-book key in Packet 2 (the answer to a join),
  which the intake service keeps, not any book. So for most seats the chain does not show the wrap. A seat's line says:
    observed   a wrap was read: a `/keyring` grant leaf in its principal book, or a Packet 2 file given with
               `--responses`. Its scheme is read from the wrapped key itself; a recorded scheme that disagrees is
               reported as `scheme_mismatch`. A v1 wrap that was read always makes the seat v1. A seat is v2 only when
               its JOIN answer was read: a later v2 restore or grant does not undo an earlier v1 answer.
    inferred   no v1 wrap was read, but the seat publishes no hybrid key, so a key given to it can only have been
               sealed v1. (An address put on the channel by hand may hold no key at all; it is counted v1 anyway.)
               A seat that DOES publish one is `unknown` until its join answer is read: it may have been sealed v1
               before it published the key. Service seats get their answer directly, so they usually stay unknown.
    unknown    the seat's principal is missing, held or unreadable (`why` says which).
  The escrow is the other door: the book key is also stored under the custodian's home key, and the home key's own
  grant has a scheme. A v1 wrap of the home key, wherever it is found, opens every escrowed book, this one included.

  WHAT IT CANNOT SEE. Superseded grant leaves in a book's history, copies anyone already took, wraps handed over by
  hand (`ops/seal-content-key.py`), a join answer the intake replaced when it was sent again, and removed seats, which
  still hold the key they were given. A clean report is not proof that no v1 wrap ever existed.

It signs nothing, writes nothing but a scratch index, unwraps no key, and prints no key and no sealed bytes: addresses,
channels, schemes and counts only.

  ops/request-book-wraps.py --rpc ws://127.0.0.1:9944 --store gs://<bucket>/ --keyring /dev/shm/k.json \\
                            --custodian <ss58> --request-channel <n> [--responses <dir>]

  --responses  a local folder holding copies of the intake's `responses/` and `restore-responses/` files (searched
               recursively). They hold sealed keys: keep the copy on tmpfs and remove it afterwards.

Exit: 0 every seat's join answer and the home grant were read, all v2 · 1 at least one v1 wrap · 2 could not run · 3 no v1 found, but something is unknown
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
from typing import Any, Optional

_here = os.path.dirname(os.path.abspath(__file__))
_repo = os.path.dirname(_here)
for _svc in ("content", "physical", "mnembook", "bootstrap", "custodian-toolbox"):
    _p = os.path.join(_repo, "services", _svc)
    if _p not in sys.path:
        sys.path.append(_p)
# the read-only stack wiring is the escrow tool's, so both read a deployment the same way
_spec = importlib.util.spec_from_file_location("ops_keyring_escrow", os.path.join(_here, "keyring-escrow.py"))
_ke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ke)

V1, V2, UNKNOWN = "v1", "v2", "unknown"
EXIT_V2, EXIT_V1, EXIT_CANNOT_RUN, EXIT_UNKNOWN = 0, 1, 2, 3


class CannotRun(Exception):
    """The report cannot be made at all (a wrong channel, a missing key). Never reported as a finding."""


#: The exact size of a wrapped 32-byte book key (mnem_core.keywrap): v1 = ephemeral point 32 + nonce 12 + key 32 +
#: tag 16; v2 = magic 4 + ML-KEM ciphertext 1568 + ephemeral point 32 + nonce 12 + key 32 + tag 16.
V1_LEN, V2_LEN = 92, 1664


def scheme_word(blob: Optional[bytes]) -> str:
    """v1 | v2 from the wrapped key itself (its magic AND its exact size), or unknown for anything else."""
    from content.keywrap import WRAP_SCHEME_V2, wrap_scheme_of
    if not blob:
        return UNKNOWN
    if len(blob) == V2_LEN and wrap_scheme_of(blob) == WRAP_SCHEME_V2:
        return V2
    return V1 if len(blob) == V1_LEN else UNKNOWN


def _recorded_word(scheme: Any) -> str:
    from content.keywrap import WRAP_SCHEME_V1, WRAP_SCHEME_V2
    if scheme is None or scheme == WRAP_SCHEME_V1:
        return V1
    return V2 if scheme == WRAP_SCHEME_V2 else UNKNOWN


def _wrap(source: str, blob: Optional[bytes], recorded: Any) -> dict:
    row = {"source": source, "scheme": scheme_word(blob)}
    if row["scheme"] != _recorded_word(recorded):
        row["scheme_mismatch"] = True
    return row


def grants_in(yobj: Any, source: str) -> "list[dict]":
    """Every wrap in one keygrants leaf. A leaf with no readable grant is one unknown wrap, never none."""
    grants = yobj.get("grants") if isinstance(yobj, dict) else None
    schemes = yobj.get("schemes") if isinstance(yobj, dict) else None
    if not isinstance(grants, dict) or not grants:
        return [{"source": source, "scheme": UNKNOWN}]
    out = []
    for recipient, wrapped in sorted(grants.items()):
        try:
            blob = bytes.fromhex(wrapped)
        except (TypeError, ValueError):
            blob = None
        out.append(_wrap(source, blob, schemes.get(recipient) if isinstance(schemes, dict) else None))
    return out


# ---- Packet 2 (the intake's copies) -------------------------------------------------------------------------

def packet_wraps(folder: str, books: "tuple[str, ...]") -> "tuple[dict, dict]":
    """({book: {principal channel: [wrap, ...]}}, counts) from the answers under `folder`. A wrap's source is `join` or
    `restore`: a join answer lists the joiner's first acts, a restore answer has none. Counted, never skipped in
    silence: a file or folder that could not be read, and an answer with one of these keys but no principal channel."""
    if not os.path.isdir(folder):
        raise CannotRun(f"--responses {folder} is not a folder")
    found: dict = {b: {} for b in books}
    counts = {"files": 0, "unreadable": 0, "with_these_keys": 0, "no_principal_channel": 0}

    def unreadable(_exc: Any) -> None:
        counts["unreadable"] += 1
    for base, dirs, names in os.walk(folder, onerror=unreadable):
        dirs.sort()
        counts["unreadable"] += sum(1 for d in dirs if os.path.islink(os.path.join(base, d)))    # not followed
        for name in sorted(names):
            counts["files"] += 1
            try:
                with open(os.path.join(base, name), encoding="utf-8") as f:
                    answer = json.load(f)
                source = "join" if answer.get("first_acts") else "restore"
                mine = [(b, e) for e in answer.get("keyring") or [] for b in books
                        if b in (e.get("bookUUID"), e.get("book_uuid"))]
            except (OSError, ValueError, AttributeError, TypeError):
                counts["unreadable"] += 1
                continue
            if not mine:
                continue
            counts["with_these_keys"] += 1
            try:
                channel = int(answer.get("principal_channel"))
            except (TypeError, ValueError):
                counts["no_principal_channel"] += 1
                channel = None
            for b, e in mine:
                found[b].setdefault(channel, []).append(_entry_wrap(source, e))
    return found, counts


def _entry_wrap(source: str, entry: dict) -> dict:
    try:
        blob = base64.b64decode(entry.get("sealed_key_b64") or "", validate=True)
    except (TypeError, ValueError):
        blob = None
    if blob and entry.get("sha256") not in (None, hashlib.sha256(blob).hexdigest()):
        blob = None                        # not the bytes that were sealed: nothing can be said about them
    return _wrap(source, blob, entry.get("scheme"))


# ---- the chain's side ---------------------------------------------------------------------------------------

def _keyring_wraps(stack: Any, channel: int, of_book: str, *, skip: str = "") -> "list[dict]":
    """The wraps of `of_book`'s key in one principal book's `/keyring/` leaves, at its anchored root."""
    from content.book_id import book_uuid
    from content.keygrants import KEYRING_FOLDER, select_grants_paths
    root = stack.mnembook.channel_custodian_metadata(channel)
    if not root:
        return []
    bk = book_uuid(stack.mnembook.genesis_hash(), channel)
    book = stack.open_book(bk, channel)
    book.load(root)
    leaves = [p for p, _k in book.walk() if p.startswith(f"/{KEYRING_FOLDER}/") and p.endswith(".yobj")
              and p != skip and not p.startswith(f"/{KEYRING_FOLDER}/escrow/")]     # symmetric, not a wrap
    out = []
    for p in select_grants_paths(leaves, of_book):
        try:
            y = json.loads(book.read_public(p))
        except Exception:  # noqa: BLE001 — a leaf that names this book and cannot be read is unknown, not absent
            out.append({"source": "keyring", "scheme": UNKNOWN})
            continue
        out += grants_in(y, "keyring")
    return out


def _publishes(principal: dict) -> str:
    """What the seat's verified principal publishes: `pq_seed`, `own_seed` (the retired hybrid label) or `classical`."""
    from content.keydelivery import carries_pq_seed_entry
    from content.keywrap import ENC_KEY_SCHEME_HYBRID
    if carries_pq_seed_entry(principal):
        return "pq_seed"
    entries = principal.get("enc_keys")
    if isinstance(entries, list) and any(isinstance(e, dict) and e.get("scheme") == ENC_KEY_SCHEME_HYBRID
                                         for e in entries):
        return "own_seed"
    return "classical"


def seat_row(stack: Any, address: str, *, request_book: str, home_book: str, deployment: dict, packets: dict,
             verify: Any) -> "tuple[dict, list]":
    """(the seat's line, any wraps of the custodian's HOME key found in its principal book)."""
    from custodian_toolbox.seat_record import seat_verdict
    row: dict = {"address": address, "principal_channel": None, "publishes": UNKNOWN, "wraps": []}
    why, home_wraps = None, []
    try:
        channel = stack.mnembook.principal_channel_of(address)
        if not channel:
            why = "no_principal_channel"
        else:
            channel = row["principal_channel"] = int(channel)
            row["wraps"] += packets.get(channel, ())      # first: a wrap that was read counts whatever follows
            verdict = seat_verdict(chain=stack.mnembook, stack=stack, address=address, principal_channel=channel,
                                   deployment=deployment, verify=verify, require_recorded_key=False)
            why = verdict["hold"] or ("no_key" if verdict["no_key"] else None)
            if not why:          # the pointer is the address's own to set: read nothing from a book the record disowns
                row["publishes"] = _publishes(verdict["principal"])
                row["wraps"] += _keyring_wraps(stack, channel, request_book)
                home_wraps = _keyring_wraps(stack, channel, home_book)
    except Exception as exc:  # noqa: BLE001 — one unreadable seat never hides the others; it is unknown, by name
        why = f"unreadable ({type(exc).__name__})"
    schemes = {w["scheme"] for w in row["wraps"]}
    if V1 in schemes:
        row.update(wrap=V1, basis="observed")
    elif why:
        row.update(wrap=UNKNOWN, basis="unknown")
    elif UNKNOWN in schemes:
        row.update(wrap=UNKNOWN, basis="unknown")
        why = "a wrap that could not be read"
    elif any(w["source"] == "join" for w in row["wraps"]):
        row.update(wrap=V2, basis="observed")
    elif row["publishes"] == "classical":
        row.update(wrap=V1, basis="inferred")
    else:
        row.update(wrap=UNKNOWN, basis="unknown")
        why = "its join answer was not read; it may predate the published key"
    if why:
        row["why"] = why
    return row, home_wraps


def escrow_row(stack: Any, home: "tuple[int, str]", request_book: str, elsewhere: "list[dict]") -> dict:
    """The custodian's side: is this book's key escrowed under the home key, and how is the home key wrapped? `elsewhere`
    is every other wrap that opens this book and belongs to no seat: of the home key, or a grant in the request book."""
    from content.escrow import escrow_paths, home_grant_path
    home_cid, home_bk = home
    row: dict = {"home_channel": home_cid, "escrowed": False, "wraps": list(elsewhere)}
    why, granted = None, []
    try:
        root = stack.mnembook.channel_custodian_metadata(home_cid)
        if not root:
            why = "nothing anchored in the custodian's principal book"
        else:
            book = stack.open_book(home_bk, home_cid)
            book.load(root)
            paths = {p for p, _k in book.walk()}
            row["escrowed"] = request_book in escrow_paths(paths)
            path = home_grant_path(home_bk)
            if path in paths:
                granted = grants_in(json.loads(book.read_public(path)), "home_grant")
            direct = _keyring_wraps(stack, home_cid, request_book)      # a hand-made grant of this book's key
            row["wraps"] += direct + granted + _keyring_wraps(stack, home_cid, home_bk, skip=path)
    except Exception as exc:  # noqa: BLE001 — the seats are still reported; this side is unknown
        why = f"unreadable ({type(exc).__name__})"
    schemes = {w["scheme"] for w in row["wraps"]}
    if V1 in schemes:                      # even when the escrow leaf was not seen: the home key opens what it escrows
        row["wrap"] = V1
        why = why or (None if row["escrowed"] else "this book's key was not found escrowed on chain")
    else:
        why = why or (None if row["escrowed"] else "this book's key is not escrowed on chain")
        why = why or (None if granted else "no home grant on chain")
        why = why or ("a wrap that could not be read" if UNKNOWN in schemes else None)
        row["wrap"] = UNKNOWN if why else V2
    if why:
        row["why"] = why
    return row


def _require_request_book(stack: Any, channel: int, book: str) -> None:
    """Refuse a channel that is not a request book: founding gives every request book its own `request` type, and no
    other book should have one. Without this, one mistyped channel number prints a clean report about the wrong book."""
    root = stack.mnembook.channel_custodian_metadata(channel)
    if not root:
        raise CannotRun(f"channel {channel} has nothing anchored: not a request book")
    b = stack.open_book(book, channel)
    b.load(root)
    if "/.ytypes/request.ytype" not in {p for p, _k in b.walk()}:
        raise CannotRun(f"channel {channel} holds no `request` type: not a request book")


def report(stack: Any, *, custodian: str, request_channel: int, responses: str = "", verify: Any = None) -> dict:
    from content.book_id import book_uuid
    mb = stack.mnembook
    if verify is None:
        from custodian_toolbox.tools.onboarding import _live_sr25519_verify as verify
    try:
        home = _ke.home_of(stack, custodian)
    except SystemExit as exc:
        raise CannotRun(str(exc)) from None
    configurator = mb.channel_configurator_of(request_channel)
    if configurator != custodian:
        raise CannotRun(f"channel {request_channel} is not configured by {custodian}: not this custodian's request book")
    if request_channel == home[0]:
        raise CannotRun(f"channel {request_channel} is the custodian's principal book, not its request book")
    request_book = book_uuid(mb.genesis_hash(), request_channel)
    _require_request_book(stack, request_channel, request_book)
    writers = {str(a) for a in (mb.channel_actants(request_channel) or ())}
    readers = {str(a) for a in (mb.channel_listeners(request_channel) or ())}
    packets, counts = (packet_wraps(responses, (request_book, home[1])) if responses
                       else ({request_book: {}, home[1]: {}}, None))
    mine, home_wraps = packets[request_book], [w for ws in packets[home[1]].values() for w in ws]
    home_wraps += _keyring_wraps(stack, request_channel, request_book)          # grants kept in the request book itself
    home_wraps += _keyring_wraps(stack, request_channel, home[1])
    deployment = {"custodian_principal_book": home[1], "custodian_principal_channel": home[0]}
    seats = []
    for address in sorted((writers | readers) - {custodian}):
        row, found = seat_row(stack, address, request_book=request_book, home_book=home[1], deployment=deployment,
                              packets=mine, verify=verify)
        home_wraps += found
        row["seat"] = ("write+read" if address in readers else "write") if address in writers else "read"
        seats.append(row)
    escrow = escrow_row(stack, home, request_book, home_wraps)
    seated = {s["principal_channel"] for s in seats}
    stray = [{"principal_channel": ch, "wraps": w} for ch, w in sorted(mine.items(), key=lambda i: str(i[0]))
             if ch not in seated]           # an answer for an address with no seat now: it still holds the key
    words = [s["wrap"] for s in seats] + [escrow["wrap"]] + [w["scheme"] for r in stray for w in r["wraps"]]
    if counts is None or counts["unreadable"] or not counts["files"]:       # not looked at is not "clean"
        words.append(UNKNOWN)
    return {
        "request_book": {"channel": request_channel, "book_uuid": request_book},
        "verdict": V1 if V1 in words else UNKNOWN if UNKNOWN in words else V2,
        "seats": seats,
        "escrow": escrow,
        "packet2_files": counts if counts is not None else "not given (--responses)",
        "packet2_without_a_seat": stray,
        "summary": {f"{w}_{b}": sum(1 for s in seats if (s["wrap"], s["basis"]) == (w, b))
                    for w, b in ((V1, "observed"), (V1, "inferred"), (V2, "observed"))}
        | {"unknown": sum(1 for s in seats if s["wrap"] == UNKNOWN), "seats": len(seats)},
        "not_covered": ["superseded wraps in book history", "copies already taken", "wraps handed over by hand",
                        "join answers the intake replaced when they were sent again",
                        "seats already removed"],
    }


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rpc", required=True)
    ap.add_argument("--store", required=True, help="gs://<bucket>/ or a local store directory")
    ap.add_argument("--keyring", required=True, help="the deployment's keyring JSON (tmpfs on a node)")
    ap.add_argument("--custodian", required=True, help="the custodian's ss58 address")
    ap.add_argument("--request-channel", required=True, type=int, help="the custodian's request book channel")
    ap.add_argument("--responses", default="", help="a local copy of the intake's answer files (optional)")
    ap.add_argument("--index-db", default="", help="scratch index path (default: a fresh temp dir)")
    return ap


def main(argv: Optional[list] = None, *, chain_client: Any = None, verify: Any = None) -> int:
    args = _parser().parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="request-book-wraps-") as scratch:
            args.index_db = args.index_db or os.path.join(scratch, "index.db")
            r = report(_ke.build(args, chain_client=chain_client), custodian=args.custodian,
                       request_channel=args.request_channel, responses=args.responses, verify=verify)
    except CannotRun as exc:
        print(f"CANNOT RUN: {exc}", file=sys.stderr)
        return EXIT_CANNOT_RUN
    except Exception as exc:  # noqa: BLE001 — an outage must never exit 1, which says "a v1 wrap was found"
        print(f"CANNOT RUN: {type(exc).__name__} while reading the deployment", file=sys.stderr)
        return EXIT_CANNOT_RUN
    print(json.dumps(r, indent=2))
    return {V2: EXIT_V2, V1: EXIT_V1}.get(r["verdict"], EXIT_UNKNOWN)


if __name__ == "__main__":
    sys.exit(main())
