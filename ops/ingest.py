#!/usr/bin/env python3
"""Generic ingest drain — process a deployment's device-upload spool into ANY book.

The async half of publish-first for the GENERIC ingest surface (`content.inbox`,
`POST /books/{book}/ingest` on the index — docs/generic-ingress-plan.md): each spooled envelope is
dispatched to its FILER (`default` files items at their own paths via `ingest_many`; `timeline`
makes a timeline post). One bad envelope settles to failed/ (bytes kept for retry) and never blocks
the queue. `ops/timeline.py drain` is the timeline-flavored twin over the SAME spool format — a
mixed spool drains identically through either; this one exists so a plain book's drain doesn't have
to reach for a tool named "timeline".

  ops/ingest.py drain --book-uuid B --channel N --spool <dir> [--limit N] [--all]

One deployment spool mixes envelopes for EVERY book that accepts ingress, so `drain` is book-scoped:
it files only the envelopes tagged for `--book-uuid` (plus untagged legacy ones), leaving another
book's envelopes pending for that book's own drain — without the scope, draining one book silently
MISFILES the others' requests into it. `--all` drops the scope (legacy/migration only).

Env for the stack + signer (mirrors ops/timeline.py): MNEM_RPC, MNEM_CONTENT_KEY_HEX,
MNEM_OPERATOR_MNEMONIC, MNEM_STORE_DIR, MNEM_INDEX_DB.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))


def _rebase_to_chain_root(book) -> str:
    """Rebase the book's in-memory tree to the CURRENT on-chain root BEFORE we file + anchor, and RETURN
    that root — the CAS BASE the batch's anchor must be PINNED to (`anchor_book(from_root=<this>)`;
    "" = the chain was unborn at rebase time).

    The commit-thread lock SERIALIZES anchors but does NOT protect against a stale base: a writer whose
    in-memory `from_root` lags the current chain root computes a new root off that stale base and — with a
    correct-looking CAS `from_kuri` — silently CLOBBERS the intervening writes (the 'root corruption / lost
    write' incident: a request settled `done` in the spool but absent from the channel's chain root). Reading
    the chain root here (not the projection, which write-through keeps ≥ the chain but which a cross-process
    writer's anchor can leave behind) makes the base current.

    PINNING the returned base closes the second half of the race: `anchor_book(from_root=None)` reads
    `current` at ANCHOR time and uses it as its own CAS base — it can never HALT, so a writer landing
    between this rebase and the anchor would be silently clobbered. With the base pinned to the
    rebase-time root, that interloper makes the anchor HALT instead (batch settles retryable, no loss).

    Mirrors `PrincipalBook.refresh()` (inventory.py): read `channel_custodian_metadata`, `load(root)`, and
    stop `_ensure_current` from re-clobbering with the (possibly older) projection. Prefer the book's own
    `refresh()` when it has one (a `PrincipalBook`); otherwise do the analogous rebase on the `TreeBook`
    (`stack._book` returns one). Falls back to the projection only when the chain read returns None."""
    if hasattr(book, "refresh"):
        book.refresh()                                # PrincipalBook: reads the chain, loads, marks ensured
        return book.root_kuri or ""                   # …which leaves the tree AT the anchored root
    read = getattr(getattr(book, "archiver", None), "mnembook", None)
    read = getattr(read, "channel_custodian_metadata", None)
    root = read(book.channel_id) if read else None    # the LIVE chain root (fall back to the projection)
    if root and root != book.root_kuri:
        book.load(root)
    return root or ""


import datetime as _dt


def _blake3_kuri(v) -> bool:
    """Whether `v` is a content kuri (the commit schema's `documents[].kuri` pattern) — so a filer that
    returns a real leaf kuri (`request`) enriches the changelog, while one that returns only a path
    (`timeline`/`podcast`/`mail`/`stream`) omits it (kuri is optional in a `documents` entry)."""
    return isinstance(v, str) and v.startswith("blake3://") and len(v) == len("blake3://") + 64


def _documents_from(records) -> list:
    """The commit changelog's leaf deltas from the drained `done` records — each filer reports its `path`
    (or `paths` for the default batch); the drain files FRESH content, so `change="added"`. `kuri` rides
    only when the record carries a real content kuri. Best-effort + schema-valid: the authoritative root
    transition is `to_root` + the `changed` folders `anchor_book` computes; this is the human-readable log.

    A record may also carry `typedef: {path, kuri, change}` (mnem-core 0.25 `mail_filer`: the mailbox's older
    `mail` type doc it superseded so a mail 1.2.0 leaf validates). That type leaf was filed in the same batch and
    rides the same anchor, so it is attested here too, once per path, with the filer's own `change`."""
    docs = []
    typedefs: set = set()
    for r in records:
        if r.get("status") != "done":
            continue
        paths = r.get("paths") or ([r["path"]] if r.get("path") else [])
        for p in paths:
            doc = {"path": p, "change": "added"}
            if _blake3_kuri(r.get("kuri")):
                doc["kuri"] = r["kuri"]
            docs.append(doc)
        td = r.get("typedef")
        if isinstance(td, dict) and td.get("path") and td["path"] not in typedefs:
            typedefs.add(td["path"])
            doc = {"path": td["path"], "change": td.get("change") or "modified"}
            if _blake3_kuri(td.get("kuri")):
                doc["kuri"] = td["kuri"]
            docs.append(doc)
    return docs


def cmd_drain(book, key, signer, args, *, stack=None) -> int:
    """File the spool onto the book, ANCHOR the batch's new root ONCE, VERIFY it landed on the live chain,
    THEN settle each ticket — so a `done` ticket means *reachable from the live chain root*, not merely
    *filed locally* (the lost-write bug: the drain filed leaves + their arikuris but never advanced
    `channel_custodian_metadata`, so `list_requests`, which walks from the root, never saw a drained
    request). `stack` drives the CAS anchor (`Stack.anchor_book`, the single-book twin of
    `PrincipalBook.anchor`/`drain_chain_writes`); it is threaded in from `_build_book_from_env`."""
    from content.inbox import Spool, process_pending, settle_records
    from content.mail import register_mail_filer
    from content.stream import register_stream_filer
    from physical.requests import register_ingest_filer
    register_ingest_filer()   # governance asks (`filer="request"`) drain alongside everything else
    register_mail_filer()     # post-office messages (`filer="mail"`) drain here too
    register_stream_filer()   # Live's remote streamer lane (`filer="stream"`, stream-scoped api key)
    # BUG-fix: file + anchor onto the CURRENT chain root, never a stale base — and PIN the anchor's CAS
    # base to the root rebased to, so an interloping writer HALTs the anchor instead of being clobbered.
    base = _rebase_to_chain_root(book)
    spool = Spool(args.spool)

    # 1 · FILE every envelope BOUND FOR THIS BOOK, DEFERRING the settle — a `done` here is only *filed*,
    #     not yet reachable. Book-scope by default: a single deployment spool mixes envelopes for every
    #     book that accepts ingress, so draining this book must skip (leave pending) another book's
    #     envelopes rather than MISFILE them here. `--all` drops the scope (legacy/migration only).
    scope = None if args.all else args.book_uuid
    results = process_pending(spool, book, key=key, signer=signer, limit=args.limit, settle=False,
                              book_uuid=scope)
    filed = [r for r in results if r["status"] == "done"]

    # 2 · ANCHOR the batch's new root ONCE (all filed envelopes share the one root the filers cascaded to),
    #     then VERIFY the live chain root advanced to it — the file-all → anchor → verify → settle shape.
    anchored, anchor_err = True, None
    if filed:
        if stack is None:
            anchored, anchor_err = False, ("no stack to anchor with — the drained batch was filed locally "
                                           "but its root was NOT anchored on-chain (unreachable)")
        else:
            committed_at = _dt.datetime.now(_dt.timezone.utc).isoformat()
            try:
                docs = _documents_from(filed)
                # A SUBJECT FOR THE SEATLESS LANE. `PrincipalBook.file_request` writes a `summary` and
                # this path does not call it — `ingest_filer` writes through `book.file` — so every
                # commit drained here had `title: None`, and `path_history` (and the console timeline
                # built on it) showed a blank subject for exactly the contributions a reviewer has least
                # context on: the ones filed by someone with no seat and no infra.
                #
                # NO CATEGORY WORD, and the first version of this line had one. It said "requests:",
                # because that is the lane it was written for — but `cmd_drain` registers the mail,
                # stream and default filers alongside the request one and ONE anchor covers the whole
                # MIXED batch. So a plain `/notes/hello.txt` write got the subject "requests: drained 1
                # filing(s)", on any book using the generic ingress. That is a false claim in SHIPPED
                # DATA rather than in a comment, and worse than the null it replaced: a null subject
                # prompts a question, a wrong one answers it.
                #
                # THE PROPERTY THAT MATTERS is that no value in the title can differ between two
                # rebuilds of the same write — `summary` rides inside the signed commit, so a title
                # carrying a clock, or the spool path, adds body drift on top of the signature drift
                # that is already unavoidable. `tests/test_ingest_anchor.py` enforces exactly that, by
                # draining twice into two fresh stacks and comparing.
                #
                # Deriving from `docs` is the easy way to satisfy it, NOT the rule itself — the rule
                # stated as "body-derived" is strictly stronger than the property, and a comment whose
                # rule overshoots its reason either blocks a legitimate change later or gets discarded
                # wholesale by whoever notices the gap. `book.book_uuid` would be fine here and is not
                # in `documents[]`; the spool path would not be, and is not in the body either.
                #
                # It names the leaf when there is one, so a per-leaf timeline row says something about
                # that leaf, exactly as the seated lane's does; a batch says how many rows it carries
                # and claims nothing about their kind.
                #
                # TWO KNOWN GAPS on this lane, for whoever widens it: `_documents_from` hardcodes
                # `change="added"`, so an ingress RE-file (permitted while a request is still pending)
                # titles itself "added" — faithful to the body and wrong about reality. And if the
                # batch's composition ever needs to be explicit, it belongs in the summary dict's
                # `refs` ("what the commit acts on", which `build_commit` already accepts) rather than
                # in per-leaf `documents[]` rows, which would drift the moment one row is re-filed.
                summary = (f"ingress: {docs[0]['change']} {docs[0]['path']}" if len(docs) == 1
                           else f"ingress: drained {len(docs)} filings")
                res = stack.anchor_book(book.book_uuid, book.channel_id, signer=signer,
                                        committed_at=committed_at, documents=docs, summary=summary,
                                        from_root=base)   # PINNED to the rebase-time root (HALT, not clobber)
                anchored = bool(res.landed)
                if res.halted:
                    anchor_err = (f"anchor HALTED: the chain root moved to {res.chain_root} under our base "
                                  f"{res.base} (another writer anchored first) — batch left retryable")
                elif not anchored:
                    anchor_err = "anchor did not land (CAS lost) — batch left retryable"
            except Exception as e:  # noqa: BLE001 — a failed anchor must not settle the batch `done`
                anchored, anchor_err = False, f"anchor failed: {type(e).__name__}: {e}"
        # VERIFY-BEFORE-SETTLE: `done` ⟺ the live chain root IS the book's root (reachable), the guarantee.
        if anchored:
            chain_root = stack.mnembook.channel_custodian_metadata(book.channel_id) if stack else None
            if chain_root != book.root_kuri:
                anchored, anchor_err = False, (f"post-anchor verify FAILED: chain root {chain_root} != "
                                               f"book root {book.root_kuri} — not settling done")

    # 3 · SETTLE: on a confirmed anchor, `done` (bytes dropped); otherwise DOWNGRADE every filed `done` to
    #     `failed` (retryable, bytes kept) so a green ticket never lies about reachability.
    if not anchored:
        for r in filed:
            r["status"], r["error"] = "failed", anchor_err
            r.pop("root_kuri", None)
    settle_records(spool, results)

    for r in results:
        line = r.get("path") or r.get("error") or ""
        print(f"{r['ticket']}  {r['status']}  {line}")
    print(f"drained {len(results)} envelope(s); anchored={anchored}", file=sys.stderr)
    if anchor_err:
        print(anchor_err, file=sys.stderr)
    return 0 if (anchored and all(r["status"] == "done" for r in results)) else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Generic ingest-spool operations (content.inbox over a deployment).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("drain", help="process spooled device uploads into the book (any filer)")
    p.add_argument("--book-uuid", required=True)
    p.add_argument("--channel", required=True, type=int)
    p.add_argument("--spool", required=True, help="the spool dir the index's ingest surface writes to")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--all", action="store_true",
                   help="drain EVERY pending envelope regardless of its book_uuid tag (legacy/"
                        "migration; DEFAULT drains only this --book-uuid's + untagged envelopes)")
    return ap


def _build_book_from_env(book_uuid: str, channel: int):  # pragma: no cover — live-chain wiring
    """Reuse ops/timeline.py's env wiring (loaded under a non-colliding name; ops/ is not a package).
    Returns `(book, key, signer, stack)` via `_build_stack_from_env` — the drain needs the STACK to anchor
    the batch's root (the lost-write fix), so the tuple carries it alongside the book/key/signer. Every
    OTHER ops script keeps using timeline's 3-tuple `_build_book_from_env` (which drops the stack)."""
    spec = importlib.util.spec_from_file_location("ops_timeline", os.path.join(_OPS, "timeline.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._build_stack_from_env(book_uuid, channel)


def main(argv=None) -> int:  # pragma: no cover — env-wired entrypoint
    args = build_parser().parse_args(argv)
    book, key, signer, stack = _build_book_from_env(args.book_uuid, args.channel)
    return cmd_drain(book, key, signer, args, stack=stack)


if __name__ == "__main__":
    raise SystemExit(main())
