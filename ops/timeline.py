#!/usr/bin/env python3
"""Timeline CLI — start a personal timeline book, publish photo posts, read the timeline back.

The operator flow over `content.timeline` (docs/timeline-app-design.md): a timeline is its OWN book,
publish-first — posting files into the book IS the publish; broadcasting is a later layer. The YFF
folder format and default MP metadata policy are chosen ONCE at `start` (the registries are printable
here — the "repo of styles to reference"):

  ops/timeline.py formats                      # the YFF registry (what to pick, what to avoid)
  ops/timeline.py policies                     # the MP registry
  ops/timeline.py start --book-uuid B --channel N --yff 1 [--policy MP-1] [--frequency "weekly-10-or-less"]
  ops/timeline.py post  --book-uuid B --channel N --photo beach.jpg [--photo …] \
      [--posted-at 2026-07-01T10:00:00Z] [--caption "…"] [--policy MP-3] [--alt "…" …]
  ops/timeline.py read  --book-uuid B --channel N [--limit 10]
  ops/timeline.py switch-format --book-uuid B --channel N --yff 3 --effective-from 2026-08-01T00:00:00Z

Env for the stack + signer (mirrors ops/save-conversation.py): MNEM_RPC, MNEM_CONTENT_KEY_HEX (or a
per-book keyring), MNEM_OPERATOR_MNEMONIC (the BOOK OWNER's key — configurator == signer),
MNEM_STORE_DIR, MNEM_INDEX_DB. Run with a venv that has the content deps + substrate-interface.
Leaf arikuris are filed synchronously; the root anchor rides the deployment's drainer as usual.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(ROOT, "services", _s))

from content import metadata_policy, timeline, yff  # noqa: E402


def cmd_formats(_args) -> int:
    for f in yff.REGISTRY.values():
        mark = "  ← ANTI-PATTERN (avoid for anything that grows)" if f.anti_pattern else ""
        print(f"{f.label:6} {f.name:12} {f.description}{mark}")
    return 0


def cmd_policies(_args) -> int:
    for p in metadata_policy.REGISTRY.values():
        keeps = "everything (bytes sealed verbatim)" if p.keeps_everything \
            else (", ".join(sorted(p.keep)) or "nothing")
        print(f"{p.id:6} {p.name:18} keeps: {keeps}")
    return 0


def cmd_start(book, key, signer, args) -> int:
    m = timeline.start_timeline(book, yff_id=args.yff, default_policy=args.policy,
                                expected_frequency=args.frequency, key=key, signer=signer)
    print(f"timeline started on {book.book_uuid}: YFF-{m['yff']}, default {m['default_policy']}",
          file=sys.stderr)
    print(json.dumps(m, indent=2))
    return 0


def _photos_from_args(args) -> list:
    photos = []
    alts = list(args.alt or [])
    for i, p in enumerate(args.photo):
        path = os.path.expanduser(p)
        mime = args.mime or mimetypes.guess_type(path)[0]
        if not mime:
            raise SystemExit(f"cannot guess mime type for {p!r} — pass --mime")
        with open(path, "rb") as fh:
            data = fh.read()
        photo = {"data": data, "mime_type": mime, "label": os.path.basename(path)}
        if i < len(alts):
            photo["alt"] = alts[i]
        photos.append(photo)
    return photos


def cmd_post(book, key, signer, args) -> int:
    out = timeline.post(book, _photos_from_args(args), posted_at=args.posted_at,
                        caption=args.caption, policy=args.policy, key=key, signer=signer)
    p = out["post"]
    print(f"posted {len(p['items'])} photo(s) at {p['posted_at']} under {p['policy']}\n"
          f"  path: {out['path']}\n  root_kuri: {out['root_kuri']}", file=sys.stderr)
    print(out["path"])
    return 0


def cmd_read(book, key, _signer, args) -> int:
    posts = timeline.read_timeline(book, key=key)
    if args.limit:
        posts = posts[:args.limit]
    for p in posts:
        cap = p.get("caption") or ""
        print(f"{p['posted_at']}  [{p['policy']}] {len(p['items'])} photo(s)  {cap}")
        for it in p["items"]:
            print(f"    {it['path']}")
    return 0


def cmd_drain(book, key, signer, args) -> int:
    """Drain the device-upload spool into the timeline book (the async half of publish-first).

    Book-scoped like `ops/ingest.py drain`: one deployment spool mixes envelopes for every book that
    accepts ingress, so file only this `--book-uuid`'s (+ untagged legacy) envelopes and leave the
    rest pending. `--all` drops the scope (legacy/migration only)."""
    from content.timeline_inbox import Spool, process_pending
    scope = None if getattr(args, "all", False) else args.book_uuid
    results = process_pending(Spool(args.spool), book, key=key, signer=signer, limit=args.limit,
                              book_uuid=scope)
    for r in results:
        line = r.get("path") or r.get("error") or ""
        print(f"{r['ticket']}  {r['status']}  {line}")
    print(f"drained {len(results)} post(s)", file=sys.stderr)
    return 0 if all(r["status"] == "done" for r in results) else 1


def cmd_switch_format(book, key, signer, args) -> int:
    m = timeline.switch_format(book, yff_id=args.yff, effective_from=args.effective_from,
                               key=key, signer=signer)
    print(f"format epochs now: {json.dumps(m['format_epochs'])}", file=sys.stderr)
    print(json.dumps(m, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Timeline book operations (content.timeline over a deployment).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("formats", help="print the YFF folder-format registry")
    sub.add_parser("policies", help="print the MP metadata-policy registry")

    def book_args(p):
        p.add_argument("--book-uuid", required=True)
        p.add_argument("--channel", required=True, type=int)

    p = sub.add_parser("start", help="start a timeline on a book (choose YFF + default policy ONCE)")
    book_args(p)
    p.add_argument("--yff", required=True, type=int, help="registered folder format (see `formats`)")
    p.add_argument("--policy", default="MP-1", help="default metadata policy (see `policies`)")
    p.add_argument("--frequency", default=None, help="expected posting frequency, recorded in the manifest")

    p = sub.add_parser("post", help="publish one post of N photos")
    book_args(p)
    p.add_argument("--photo", action="append", required=True, help="photo file (repeatable, ordered)")
    p.add_argument("--alt", action="append", default=None, help="alt text per photo (repeatable, same order)")
    p.add_argument("--posted-at", default=None, help="the post's time (ISO; defaults to the photo's capture time)")
    p.add_argument("--caption", default=None)
    p.add_argument("--policy", default=None, help="per-post MP override")
    p.add_argument("--mime", default=None, help="mime override when the extension can't be guessed")

    p = sub.add_parser("read", help="the timeline, newest first")
    book_args(p)
    p.add_argument("--limit", type=int, default=None)

    p = sub.add_parser("switch-format", help="append a format epoch (never retrofits old shards)")
    book_args(p)
    p.add_argument("--yff", required=True, type=int)
    p.add_argument("--effective-from", required=True, help="ISO time the new format takes effect")

    p = sub.add_parser("drain", help="process spooled device uploads into the timeline book")
    book_args(p)
    p.add_argument("--spool", required=True, help="the spool dir the index's upload surface writes to")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--all", action="store_true",
                   help="drain EVERY pending envelope regardless of its book_uuid tag (legacy/"
                        "migration; DEFAULT drains only this --book-uuid's + untagged envelopes)")
    return ap


COMMANDS = {"start": cmd_start, "post": cmd_post, "read": cmd_read,
            "switch-format": cmd_switch_format, "drain": cmd_drain}


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "formats":
        return cmd_formats(args)
    if args.cmd == "policies":
        return cmd_policies(args)
    book, key, signer = _build_book_from_env(args.book_uuid, args.channel)
    return COMMANDS[args.cmd](book, key, signer, args)


def _build_stack_from_env(book_uuid: str, channel_id: int):  # pragma: no cover — live-chain wiring
    """The deployment's TreeBook for (book_uuid, channel) + its content key + the owner signer + the STACK,
    from env (mirrors ops/save-conversation.py). `Stack._book` loads the freshest root (repository
    projection, falling back to the on-chain anchor) — the resume-before-filing rule, handled by the stack.
    Returns the STACK too (`_build_book_from_env` drops it) so a caller that must ANCHOR — the generic
    ingest drain, `stack.anchor_book` (the lost-write fix) — can drive the CAS, without changing the
    3-tuple contract every other ops script depends on.

    A CLOUD-authoritative deployment (bytes in GCS, not a local dir) sets `MNEM_CLOUD_STORE_REF`
    (`gs://bucket[/prefix]`) — the stack then reads/writes the bucket, exactly like the cloud index;
    without it the store is the local `MNEM_STORE_DIR` (the local-mode default)."""
    from substrateinterface import Keypair, SubstrateInterface

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.crypto import generate_key
    from content.keyring import KeyRing

    rpc = os.environ["MNEM_RPC"]
    owner_kp = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    si = SubstrateInterface(url=rpc)
    cloud_ref = os.environ.get("MNEM_CLOUD_STORE_REF")
    if cloud_ref:
        cfg = default_config("cloud", chain_url=rpc, cloud_store_ref=cloud_ref,
                             index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                             inventory_channel_id=channel_id, inventory_book_uuid=book_uuid)
    else:
        cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./inv-store"),
                             index_db_path=os.environ.get("MNEM_INDEX_DB", "./inv-index.db"),
                             inventory_channel_id=channel_id, inventory_book_uuid=book_uuid)
    # Key resolution mirrors ops/file-principal.py + ops/sync-index-projection.py: prefer a per-book
    # KEYRING (MNEM_KEYRING_PATH) so a keyring-based deployment — the common case; the resident processor
    # is keyring-based — can drain/anchor WITHOUT materializing a raw content key into the environment;
    # else a single MNEM_CONTENT_KEY_HEX; else a fresh key (only sane for a brand-new book, never for
    # touching an existing one — generating a random key silently mis-seals an existing book's writes).
    keyring_path = os.environ.get("MNEM_KEYRING_PATH")
    if keyring_path:
        stack = build_stack(cfg, chain_client=si, keyring=KeyRing.load(keyring_path))
    else:
        key = (bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX")
               else generate_key())
        stack = build_stack(cfg, chain_client=si, content_key=key)
    return stack._book(book_uuid, channel_id), stack.key_for(book_uuid), owner_kp, stack


def _build_book_from_env(book_uuid: str, channel_id: int):  # pragma: no cover — live-chain wiring
    """(book, key, signer) for (book_uuid, channel) — the stable 3-tuple every ops script reuses. A thin
    wrapper over `_build_stack_from_env` that DROPS the stack, so this contract never changes even though
    the drain now needs the stack (it calls `_build_stack_from_env` directly)."""
    book, key, signer, _stack = _build_stack_from_env(book_uuid, channel_id)
    return book, key, signer


if __name__ == "__main__":
    raise SystemExit(main())
