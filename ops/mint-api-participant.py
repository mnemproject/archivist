#!/usr/bin/env python3
"""Mint (or revoke) a book-level API participant — the post office's PUBLIC deposit-only lane.

The substrate lane (actants/listeners) is the on-chain source of truth for access, but a mailbox also
wants a lighter lane: a newsletter bot, a form, a partner service that should be able to DROP a message
into a mailbox WITHOUT being enrolled on the chain. That lane is an API key pair the book OWNER mints
and revokes by filing/tombstoning an `api_participant` yObj in their OWN book — no chain extrinsic, no
scribe-set enrollment (`content.api_participant`). It is deliberately NARROW: write-only, deposit-only.
It can NEVER read (decryption still needs the on-chain listener set plus a recipient's private key).

This is the book-OWNER side (you hold the book): it builds the local TreeBook from env (the
`ops/ingest.py` wiring), ensures the `api_participant` yType is defined in the book, then mints or
revokes. The SECRET is persisted to the KEY VAULT at a self-identifying path
(`<$MNEM_VAULT|~/mnem>/operator/<deployment>/<deployment>-ch<N>-<book8>-api-participant-<id>-secret.json`)
— before P1 of the session-identity plan it was stderr-ONLY and stored nowhere (gap G6). Only its hash lives
in the yObj. The public `key_id` goes to stdout. The secret is NOT echoed: the operator hands it over from
the vault copy, whose path is printed. It used to be ALSO shown on stderr, which put a live bearer into
whatever captured the run (the 2026-10-14 collect-keys lesson); `--print-secret` is the explicit opt-in.

  ops/mint-api-participant.py --book-uuid B --channel N --participant-id newsletter-bot \
      --deployment <archive-name> [--rate-limit 100]
  ops/mint-api-participant.py --book-uuid B --channel N --revoke <key_id>

Env for the stack + signer (mirrors ops/ingest.py / ops/timeline.py): MNEM_RPC, MNEM_CONTENT_KEY_HEX,
MNEM_OPERATOR_MNEMONIC, MNEM_STORE_DIR, MNEM_INDEX_DB; MNEM_DEPLOYMENT names the archive when
--deployment is omitted. Run with a venv that has the content deps + substrate-interface (any service
venv from ops/setup.sh, e.g. services/bootstrap/.venv/bin/python).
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


def _ensure_type(book, key, signer) -> None:
    """Idempotently define the `api_participant` yType into the book's /.ytypes/ — resolving it fails
    with NotInTree (via the book-local resolver's global fallback for a truly-absent type) until it is;
    define it once so participant yObjs validate against (base ⊕ api_participant)."""
    from content import api_participant as ap
    from content.book_local_types import book_local_resolver, define_local_type
    from content.navigate import NotInTree

    try:
        book_local_resolver(book, key=key)("api_participant")  # local-first read of the type leaf
        return  # already present (local or global) — nothing to define
    except (NotInTree, FileNotFoundError):
        pass
    define_local_type(book, ap.API_PARTICIPANT_LOCAL_TYPE, key=key, signer=signer)


def _project(args, book_uuid: str, key_id: str, record: dict) -> None:
    """Project the participant's NON-SECRET verification row into the index db, so the keyless index
    edge can verify a deposit's api_key WITHOUT the content key (it can't unseal the book leaf). The
    sealed book leaf stays source of truth; this is a rebuildable cache row, like path→kuri. Without it
    the key won't verify at the edge (every deposit 403s) until projected."""
    if not args.index_db:
        print("! no --index-db (or MNEM_INDEX_DB / INDEX_DB_PATH) — the sealed leaf was written, but the "
              "key is NOT yet verifiable at the index edge until you project it there.", file=sys.stderr)
        return
    from index.repository import SqliteRepository
    repo = SqliteRepository(args.index_db)
    repo.put_api_participant(book_uuid, key_id, record)
    repo.close()
    print(f"# projected key_id {key_id} → {args.index_db} (verifiable at the index edge).", file=sys.stderr)


def cmd_mint(book, key, signer, args) -> int:
    import json

    from content import api_participant as ap
    from content.vault import deposit as vault_deposit

    _ensure_type(book, key, signer)
    secret, key_id, yobj = ap.mint_api_participant(args.participant_id, rate_limit=args.rate_limit)
    # PERSIST the secret to the key vault BEFORE filing anything (P1, session-identity plan G6: it used to
    # be printed to stderr and stored nowhere — an unrecorded secret). A vault failure aborts the mint
    # cleanly (nothing filed yet); the operator hands the secret to the participant from the vault copy.
    # ARCHIVE SCOPE IS CORRECT HERE — no `identity=`, deliberately. The secret being vaulted belongs to the
    # PARTICIPANT, not to whichever operator seat ran the mint, and the participant is already named in full
    # by the filename: `<deployment>-ch<N>-<book8>-api-participant-<id>-secret`. Two participants cannot
    # collide (different id/book/channel), and the one case that DOES share a path — the same participant-id
    # on the same book — is the same principal, where a shared path is the point. Adding the minter's
    # identity would only hide one participant's secret from the operator who has to hand it over.
    vpath = vault_deposit(
        json.dumps({"participant_id": args.participant_id, "key_id": key_id, "secret": secret,
                    "book_uuid": args.book_uuid, "channel": args.channel}, indent=2),
        who="operator", deployment=args.deployment,
        purpose=f"api-participant-{args.participant_id}-secret",
        channel=args.channel, book_uuid=args.book_uuid, ext="json")
    ap.file_api_participant(book, yobj, key=key, signer=signer)
    _project(args, args.book_uuid, key_id, yobj)

    print("=" * 78, file=sys.stderr)
    print(f"# API participant minted for {args.participant_id!r} (deposit-only, write-only).", file=sys.stderr)
    print(f"    key_id : {key_id}", file=sys.stderr)
    if getattr(args, "print_secret", False):
        print(f"    secret : {secret}", file=sys.stderr)   # the explicit opt-in (--print-secret) only
    print(f"# secret persisted to the key vault (NOT printed): {vpath}", file=sys.stderr)
    print("# Hand the secret to the participant FROM that file; back it up off-system (only the hash lives "
          "in the yObj).", file=sys.stderr)
    print(f"# The participant presents (key_id, secret) and deposits mail as sender api:{args.participant_id}.",
          file=sys.stderr)
    print("=" * 78, file=sys.stderr)
    print(key_id)  # the public handle, to stdout
    return 0


def cmd_revoke(book, key, signer, args) -> int:
    from content import api_participant as ap
    from content.inspect import read_record

    kuri = ap.revoke_api_participant(book, args.revoke, key=key, signer=signer)
    if kuri is None:
        print(f"no participant with key_id {args.revoke!r} in this book — nothing to revoke.", file=sys.stderr)
        return 1
    # re-project the now-revoked record so the edge stops accepting it too (status=revoked → check fails)
    _project(args, args.book_uuid, args.revoke,
             read_record(book, ap.participant_path(args.revoke), key=key))
    print(f"revoked key_id {args.revoke} — re-filed as a status=revoked tombstone.", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Mint or revoke a book-level, deposit-only API participant (content.api_participant).")
    ap.add_argument("--book-uuid", required=True, help="the mailbox book's uuid (you hold it)")
    ap.add_argument("--channel", required=True, type=int, help="the book's channel id")
    ap.add_argument("--participant-id", default=None,
                    help="the handle deposits are attributed to (mail sender becomes api:<participant-id>)")
    ap.add_argument("--rate-limit", type=int, default=None,
                    help="optional deposits-per-window ceiling the relay MAY enforce")
    ap.add_argument("--print-secret", action="store_true",
                    help="ALSO show the minted secret on stderr. THIS PRINTS A SECRET (a live deposit bearer) "
                         "into whatever captures the run — terminal scrollback, CI, an agent transcript. By "
                         "default only its vault path is shown; hand it over from that file.")
    ap.add_argument("--revoke", default=None, metavar="KEY_ID",
                    help="revoke mode: tombstone the participant with this key_id (re-file status=revoked)")
    ap.add_argument("--deployment", default=os.environ.get("MNEM_DEPLOYMENT"),
                    help="the archive (deployment) name — names the vault path the minted secret is "
                         "persisted under (defaults to $MNEM_DEPLOYMENT; required to mint)")
    ap.add_argument("--index-db", default=os.environ.get("MNEM_INDEX_DB") or os.environ.get("INDEX_DB_PATH"),
                    help="the index sqlite db to project the verification row into (so the edge can verify "
                         "the key); defaults to $MNEM_INDEX_DB / $INDEX_DB_PATH")
    return ap


def _build_book_from_env(book_uuid: str, channel: int):  # pragma: no cover — live-chain wiring
    """Reuse ops/timeline.py's env wiring (loaded under a non-colliding name; ops/ is not a package)."""
    spec = importlib.util.spec_from_file_location("ops_timeline", os.path.join(_OPS, "timeline.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._build_book_from_env(book_uuid, channel)


def main(argv=None) -> int:  # pragma: no cover — env-wired entrypoint
    args = build_parser().parse_args(argv)
    if not args.revoke and not args.participant_id:
        build_parser().error("pass --participant-id to mint, or --revoke <key_id> to revoke")
    if not args.revoke and not args.deployment:
        build_parser().error("minting needs --deployment (or $MNEM_DEPLOYMENT) — the secret is persisted "
                             "to the key vault under the deployment's name, never stderr-only")
    book, key, signer = _build_book_from_env(args.book_uuid, args.channel)
    if args.revoke:
        return cmd_revoke(book, key, signer, args)
    return cmd_mint(book, key, signer, args)


if __name__ == "__main__":
    raise SystemExit(main())
