"""Reusable disk → content-book ingest — the right way, replacing the per-run hand-rolled ingest script.

INVENTORY FIRST (non-negotiable — mnem-accession prime-directive 6): register the SOURCE medium (the HDD)
in inventory BEFORE calling this (`build_storage` → `put_asset`; keep its lookup path), plus its location.
Then `ingest_dir` walks the disk and commits each file through the FIXED path (`stack.commit` → `ingest` →
a rich media/document yObj), passing `source_medium` so every yObj records WHERE IT CAME FROM
(`axiom:derivedFrom` edge). So no hardware/location reference is forgotten and provenance is intact.

Idempotent + resumable: files already in the book are skipped (so a re-run after an interruption continues
where it left off). The walk / idempotency / mime / hidden-file logic is DECOUPLED from the chain — you
bind `commit` — so it's unit-testable without a node. The CLI `main()` wires a live stack.
"""
from __future__ import annotations

import mimetypes
import os
from typing import Callable, Optional


def guess_mime(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def ingest_dir(src_dir: str, commit_batch: Callable[[list], None], *,
               is_filed: Callable[[str], bool] = lambda _p: False,
               mime_for: Callable[[str], str] = guess_mime,
               skip_hidden: bool = True, batch_size: int = 500, limit: Optional[int] = None,
               source_medium: Optional[str] = None,
               on_batch: Optional[Callable[[int, int], None]] = None) -> dict:
    """Walk `src_dir` and ingest in BATCHES (the scale path). `commit_batch(items) -> None` commits ONE
    batch (the caller binds `stack.commit_batch` → one cascade + one root move + one queued chain-write per
    batch); `items` = `[{path, data, mime_type, native_path, source_medium}]`. `is_filed(book_path) -> bool`
    skips already-filed paths — **resumable across runs** (bind it to `book.has_path`, which is normalize-
    stable, so a re-run after a timeout continues, not re-files). `skip_hidden` drops dotfiles + macOS `._`
    sidecars. `native_path` (the source-disk path) + `source_medium` ride along as provenance. Returns
    `{ingested, skipped, bytes, batches}`; deterministic order; holds ≤ one batch in memory."""
    src_dir = os.path.abspath(src_dir)
    files: list[str] = []
    for root, dirs, names in os.walk(src_dir):
        if skip_hidden:
            dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fn in names:
            if skip_hidden and fn.startswith("."):     # dotfiles + ._AppleDouble sidecars
                continue
            files.append(os.path.join(root, fn))

    files.sort()
    todo = [f for f in files if not is_filed("/" + os.path.relpath(f, src_dir))]   # skip already-filed (resume)
    skipped = len(files) - len(todo)
    if limit is not None:
        todo = todo[:limit]

    ingested = total = batches = 0
    for i in range(0, len(todo), batch_size):
        chunk = todo[i:i + batch_size]
        items = []
        for full in chunk:
            with open(full, "rb") as f:
                data = f.read()
            items.append({"path": "/" + os.path.relpath(full, src_dir), "data": data,
                          "mime_type": mime_for(os.path.basename(full)),
                          "native_path": full, "source_medium": source_medium})
            total += len(data)
        commit_batch(items)                            # ONE cascade + one root move + one queued chain-write
        ingested += len(items)
        batches += 1
        if on_batch:
            on_batch(batches, ingested)
    return {"ingested": ingested, "skipped": skipped, "bytes": total, "batches": batches}


def main(argv=None) -> int:  # pragma: no cover - live wiring (real stack + chain), not unit-tested
    """Wire a live stack and ingest a disk. Registers nothing — you must have ALREADY registered the source
    medium in inventory (build_storage → put_asset) and pass its lookup path via --source-medium."""
    import argparse
    import datetime
    import sys

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for s in ("content", "mnembook", "physical", "bootstrap", "index"):
        sys.path.insert(0, os.path.join(ROOT, "services", s))

    ap = argparse.ArgumentParser(description="Ingest a disk into a content book (inventory-first).")
    ap.add_argument("--src", required=True, help="the source directory (mounted disk) to ingest")
    ap.add_argument("--rpc", default="ws://127.0.0.1:9944")
    ap.add_argument("--book-uuid", required=True)
    ap.add_argument("--channel", type=int, required=True)
    ap.add_argument("--store", required=True, help="content store dir")
    ap.add_argument("--index-db", required=True)
    ap.add_argument("--key-file", required=True, help="raw content.key")
    ap.add_argument("--signer-uri", required=True, help="dev key URI (e.g. //Alice) or a secret file path")
    ap.add_argument("--source-medium", required=True,
                    help="the ALREADY-REGISTERED source HDD's inventory lookup path (provenance)")
    ap.add_argument("--batch-size", type=int, default=500, help="files per commit (one root move per batch)")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args(argv)

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from index.outbox import SqliteOutbox
    from substrateinterface import Keypair, SubstrateInterface

    si = SubstrateInterface(url=args.rpc)
    signer = (Keypair.create_from_uri(args.signer_uri) if args.signer_uri.startswith("//")
              else Keypair.create_from_mnemonic(open(args.signer_uri).read().strip()))
    key = open(args.key_file, "rb").read()
    cfg = default_config("local", storage_dir=args.store, index_db_path=args.index_db,
                         inventory_channel_id=args.channel, inventory_book_uuid=args.book_uuid)
    stack = build_stack(cfg, chain_client=si, content_key=key)
    stack.outbox = SqliteOutbox(os.path.join(args.store, "outbox.db"))   # async: durable queue
    book = stack._book(args.book_uuid, args.channel)

    def commit_batch(items):  # one cascade + one root move + one queued chain-write per batch (async)
        stack.commit_batch(args.book_uuid, items, args.channel, key=key,
                           committed_at=datetime.datetime.now(datetime.timezone.utc).isoformat())

    summary = ingest_dir(args.src, commit_batch, is_filed=book.has_path, batch_size=args.batch_size,
                         limit=args.limit, source_medium=args.source_medium,
                         on_batch=lambda b, n: print(f"  batch {b}: {n} files staged + queued", flush=True))
    print(f"staged + queued: {summary}")

    # DRAIN the queued chain-writes, then RECONCILE — only report done when nothing is missing.
    posted = stack.drain_chain_writes(args.channel, signer=signer)
    miss = stack.reconcile(args.book_uuid, args.channel)
    print(f"drained {len(posted)} commit(s); reconcile: {'0 missing — all kuris anchored ✓' if not miss else f'⚠️ {len(miss)} MISSING: {sorted(miss)[:5]}'}")
    return 0 if not miss else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
