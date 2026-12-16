#!/usr/bin/env python3
"""Sync a book's lookup-path projection to an index — the BACKFILL / break-glass tool.

Since W2 (the durable fix), the custodian's write path pushes each book's projection to the master index
automatically (`content.index_sync` — a `TeeRepository`/`RemoteIndexRepository` wired via
`build_stack(index_pusher=…)` / `MNEM_SHARED_INDEX_URL`). This script is what's left over for:
  - BACKFILL: books written BEFORE W2 (their projection never reached the master) — re-project once;
  - BREAK-GLASS: a book whose automatic push failed (the `TeeRepository` logged it and kept the local
    write) — re-run the push to reconcile.

The projection (`{book_uuid, root_kuri, paths:{path→kuri}, ytypes, sizes}`) is NON-SECRET — paths are logical names,
kuris are blake3 hashes. `compute` runs where the per-book content key lives (walks the sealed tree) and
emits JSON. From there, two ways to land it on the master:

  # A) push over HTTP — the SAME actant-gated endpoint W2 uses; runs on the custodian's machine, no ssh:
  MNEM_OPERATOR_MNEMONIC=… ops/sync-index-projection.py push \
      --index https://index.example.org --book-uuid <uuid> --channel <n>

  # B) compute → ship JSON → apply directly on the index host (no chain key needed there):
  ops/sync-index-projection.py compute --book-uuid <uuid> --channel <n> --out /tmp/<uuid>.proj.json
  ops/sync-index-projection.py apply   --proj /tmp/<uuid>.proj.json --index-db /opt/mnem-content/index.db

ENV — two independent doors, because reaching the CHAIN and reaching the BYTES are separate questions:
  the CHAIN door (one read: the channel's custodian-metadata root)
      MNEM_RPC          dial a node directly, OR
      MNEM_RELAY_URL    the keyless chain-relay (+ MNEM_RELAY_TOKEN if bearer-gated) — no node at all.
                        The relay WINS when both are set (same precedence as `ops/kilai.py`).
  the CONTENT door (the walk itself reads every folder blob)
      MNEM_CLOUD_STORE_REF=gs://…  a bucket, OR
      MNEM_STORE_DIR               a local store dir.
                        The media GATEWAY (`https://media…`) is NOT wired here — only
                        `bootstrap.kilai.build_stacks` carries the per-object mint/authorize plumbing —
                        so a gateway ref is REFUSED by name rather than failing deep in `_parse_gs_ref`.
  the BOOK KEY — required on EITHER content door (the walk is keyless; opening the store is not)
      MNEM_KEYRING_PATH the per-book keyring (`key_for(book)`), OR
      MNEM_CONTENT_KEY_HEX
  `push` additionally needs MNEM_OPERATOR_MNEMONIC — it signs the actant-gated index write, nothing else.

Every one of the above is refused BY NAME when missing. That is the point of this block: the defect this
script carried was a bare `KeyError: 'MNEM_RPC'` on a printed remediation, and a bare KeyError on any of
the others is the same defect wearing a different variable name.

ONE STATED EXCEPTION, because a promise with a silent exception is worse than a narrower promise: the
store door DEFAULTS rather than refusing. With neither MNEM_CLOUD_STORE_REF nor MNEM_STORE_DIR set,
`_content_door` falls through to a local `./store`. That is a real default and not an oversight — a local
run needs no ceremony — but the blanket claim above used to cover it too, which made the claim false.

And the refusals are ordered to be CHEAP: the content door and the book key are both settled before
`_chain_door` dials anything. A door that only closes after a network call annotates the failure instead
of preventing it, which is what made a missing key cost a websocket timeout on a VPC-internal RPC.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "index", "mnembook", "bootstrap", "physical"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))


def _chain_door(rpc: str | None):
    """The ANCHOR door: `(chain_client, mnembook)` for `build_stack` — exactly one of them is real.

    THE ANCHOR DOOR IS INDEPENDENT OF THE CONTENT DOOR — the same separation `bootstrap.kilai.build_stacks`
    settled. How the bytes move is a CREDENTIALS question (a prefix-scoped SA for the bucket, or the
    gateway); how the chain is reached is a REACHABILITY question: can this process dial the node at all.
    This script asks the chain exactly ONE thing — the channel's custodian-metadata root — and it used to
    demand `os.environ["MNEM_RPC"]` for it.

    That mattered because THIS SCRIPT IS A PRINTED REMEDIATION. When a kilai push lands its anchor but the
    follow-on projection push fails, `ops/kilai.py` tells the operator to run exactly this command — and
    the operator most likely to see that message is a tenant whose RPC is VPC-internal, who anchors over
    the keyless relay and has no route to a node. For them the remediation died on
    `KeyError: 'MNEM_RPC'` (observed live pushing mnembyte ch17 on 2026-08-23, where the projection push
    returned 500 and the suggested fix could not be run at all).

    A relay URL WINS when set — the same precedence `ops/kilai.py` documents — and then no node is dialled:
    the relay-backed client goes to `build_stack` verbatim as `mnembook=`, which documents `chain_client`
    as unused on that path. No signer is needed here; `channel_custodian_metadata` is a READ, gated by the
    operator's bearer token rather than a signature."""
    relay_url = os.environ.get("MNEM_RELAY_URL")
    if relay_url:
        from mnembook.relay_client import RelayMnembook
        token = os.environ.get("MNEM_RELAY_TOKEN")
        # SAY WHICH DOOR WAS TAKEN. The relay silently overriding a set MNEM_RPC is the documented
        # precedence, and a break-glass tool that does not name the endpoint it read leaves an operator
        # unable to tell a stale projection from a read against the wrong chain — `channel_custodian_
        # metadata` would just answer None and the caller prints "nothing to push" and exits 0.
        print(f"chain door: relay {relay_url} (no node dialled"
              + (f"; MNEM_RPC={rpc} ignored — the relay wins)" if rpc else ")"), file=sys.stderr)
        if not token:
            # "Keyless" means the relay holds no chain SIGNING key; every endpoint, reads included, is
            # bearer-gated for DDoS control (see mnembook.relay_client's RELAY CONTRACT). Without a token
            # the read comes back as a bare `HTTP 401` with nothing naming the cause.
            print("WARNING: MNEM_RELAY_TOKEN is unset and the relay is bearer-gated in production — the "
                  "read will 401. Export the per-operator capability token from your seat packet/whoami.",
                  file=sys.stderr)
        return None, RelayMnembook(relay_url, token=token)
    if not rpc:
        raise SystemExit("no chain door: set MNEM_RPC to dial a node, or MNEM_RELAY_URL for the node-less "
                         "relay path (+ MNEM_RELAY_TOKEN if bearer-gated). The relay reads the anchored "
                         "root with ANY content store — a gs:// bucket or a local MNEM_STORE_DIR — since "
                         "content transport and chain transport are separate questions.")
    print(f"chain door: node {rpc}", file=sys.stderr)
    from substrateinterface import SubstrateInterface
    return SubstrateInterface(url=rpc), None


def _content_key() -> dict:
    """The BOOK KEY as `build_stack` kwargs, by either door, refused BY NAME when absent.

    The walk is keyless — logical paths, kuris, and the facts a parent folder already states — but the
    store is opened THROUGH the key, so one of the two variables is required on every content door. A bare
    `KeyError: 'MNEM_CONTENT_KEY_HEX'` here is the same defect as the `KeyError: 'MNEM_RPC'` this function's
    neighbour exists to remove: an operator following the usage text, guessing at a variable name."""
    from content.keyring import KeyRing

    kr = os.environ.get("MNEM_KEYRING_PATH")
    if kr:
        return {"keyring": KeyRing.load(kr)}
    hex_key = os.environ.get("MNEM_CONTENT_KEY_HEX")
    if not hex_key:
        raise SystemExit("no book key: set MNEM_KEYRING_PATH (the per-book keyring, resolved through "
                         "`key_for(book)`) or MNEM_CONTENT_KEY_HEX. The tree WALK is keyless, but opening "
                         "the store is not, so one of the two is required on either content door.")
    return {"content_key": bytes.fromhex(hex_key)}


def _content_door(book_uuid: str, channel: int, rpc: str | None):
    """The CONTENT door: the `StackConfig` for the store this script reads DIRECTLY.

    Resolved BEFORE the chain door on purpose. It is the question that can REFUSE, and refusing before
    anything is dialled is what makes the refusal legible: with a gateway ref and an unreachable MNEM_RPC,
    building the node client first means the operator sees a websocket timeout instead of the message
    naming the actual problem."""
    from bootstrap.plan import default_config

    common = dict(index_db_path=os.environ.get("MNEM_INDEX_DB", "./index.db"),
                  inventory_channel_id=channel, inventory_book_uuid=book_uuid)
    cloud = os.environ.get("MNEM_CLOUD_STORE_REF")
    if cloud and cloud.lower().startswith(("http://", "https://")):
        # Same predicate `bootstrap.kilai.build_stacks` uses to spot a gateway ref. Refuse by NAME: left to
        # `_parse_gs_ref` this is `ValueError: cloud_store_ref must be 'gs://bucket[/prefix]'` from deep
        # inside build_stack, which reads as a malformed variable rather than an unsupported door. Nothing
        # is lost — `_parse_gs_ref` rejects every non-`gs://` ref, so this never worked.
        raise SystemExit(
            f"MNEM_CLOUD_STORE_REF={cloud} is the media GATEWAY, which is not a content door this script "
            f"can read: it opens the store directly, and the gateway's per-object mint/authorize plumbing "
            f"is wired only in `bootstrap.kilai.build_stacks`. Three ways on, by who you are:\n"
            f"  * you hold bucket credentials -> point MNEM_CLOUD_STORE_REF at the gs:// bucket, re-run;\n"
            f"  * you are on a host that reaches the store -> `compute --out p.json` here, then `apply "
            f"--proj p.json --index-db …` on the index host (no chain key needed there);\n"
            f"  * neither (an operator off the deployment) -> ASK THE CUSTODIAN. Their chain-watcher "
            f"refreshes the projection off the anchor event this push already emitted, so a stale "
            f"projection is theirs to re-sync; `ops/file-request-kilai.py --kind message` reaches them.\n"
            f"Wiring the gateway here is open work, not an oversight: the walk is one round trip per "
            f"folder, i.e. the per-object pattern that measured ~3h against 42s on ch17.")
    if cloud:
        # `chain_url` never dials anything today — `preflight` renders it and nothing else reads it — but
        # under the relay there is no node client to construct at all (`build_stack` takes the relay
        # verbatim as `mnembook=`), so passing `chain_url=rpc` with rpc None would replace the mode's
        # default with None: an unusable endpoint recorded as though it were a choice. Keep the default,
        # exactly as `bootstrap.kilai.build_stacks` does since #611.
        return default_config("cloud", cloud_store_ref=cloud, **common,
                              **({"chain_url": rpc} if rpc else {}))
    return default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./store"), **common)


def _compute_projection(book_uuid: str, channel: int) -> dict | None:
    """Walk the anchored tree and return `{book_uuid, root_kuri, paths, ytypes, sizes}` — or None when the
    book has no content root yet (nothing to project). Store env mirrors the live tooling. The walk itself
    is KEYLESS (logical paths + kuris + the facts their parent folder already states); the stack is still
    built with the key because it is how the cloud/local store gets configured."""
    from bootstrap.stack import build_stack
    from content.index_refresh import projection_rows

    rpc = os.environ.get("MNEM_RPC")
    cfg = _content_door(book_uuid, channel, rpc)   # refuses an unreadable store BEFORE anything is dialled
    # …and so does the KEY door. It used to be evaluated as an argument to `build_stack` below, i.e. AFTER
    # `_chain_door` had already constructed `SubstrateInterface(url=rpc)` — which DIALS. So a tenant with a
    # VPC-internal RPC and no book key waited out a websocket timeout and was then told the name of a
    # variable that was knowable before anything was attempted. Every door in this function is meant to be
    # a cheap refusal; one of them was standing behind a network call.
    key = _content_key()
    si, relay = _chain_door(rpc)
    stack = build_stack(cfg, chain_client=si, mnembook=relay, **key)
    root = stack.mnembook.channel_custodian_metadata(channel)
    if not root:
        return None
    book = stack.conversation_book(book_uuid, channel)
    # The projection is a keyless function of the store + the anchored root — the SAME walk the anchor-side
    # refresh uses, so a backfill lands what the watcher would have landed. `dict(book._tree.walk())` did
    # not: leaves only (no `/`, no folder), straight into any GRAFTED subtree (the mounted book's ORIGIN
    # paths), and with no ytype/size for a `put_book` that replaces the row wholesale.
    # …with the IX1b row facts: the type ancestry and the stamp of the commit that landed `root`
    try:
        head = stack.mnembook.channel_commit_head(channel)
    except Exception:  # noqa: BLE001 — a stamp is a projection aid; project without one
        head = None
    rows = projection_rows(book._tree.store, root, head_commit_kuri=head)
    return {"book_uuid": book_uuid, "root_kuri": root, "paths": rows["upserts"], "ytypes": rows["ytypes"],
            "sizes": rows["sizes"], "ancestry": rows["ancestry"], "commit": rows["commit"]}


def cmd_compute(args) -> int:
    proj = _compute_projection(args.book_uuid, args.channel)
    if proj is None:
        print(f"book {args.book_uuid} (ch{args.channel}) has no content root yet — nothing to project",
              file=sys.stderr)
        return 0
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(proj, f)
    print(f"computed {args.book_uuid}: root {proj['root_kuri'][:20]}…, {len(proj['paths'])} paths -> {args.out}")
    if args.index_db:                                  # also apply locally (same-host convenience)
        _apply(proj, args.index_db)
        print(f"applied locally to {args.index_db}")
    return 0


def cmd_push(args) -> int:
    """BACKFILL / break-glass: compute the projection (needs the key) then push it to the MASTER index over
    the SAME actant-gated endpoint W2's write-through uses — from the custodian's machine, no ssh. The chain
    key (MNEM_OPERATOR_MNEMONIC) signs one delegation cold; the projection payload carries no key material."""
    from substrateinterface import Keypair

    from content.index_sync import RemoteIndexRepository

    # REFUSED BY NAME, AND REFUSED FIRST. This was the one env var the module docstring's promise did not
    # cover: a bare `os.environ[...]` further down, which is the exact defect this script was written to
    # remove — "a bare KeyError on any of the others is the same defect wearing a different variable name".
    #
    # And the position matters as much as the message. Read after `_compute_projection`, the KeyError
    # arrived only once the whole KEYED TREE WALK had already run: the operator pays for the expensive,
    # key-requiring part and is then told about a missing variable that was knowable before any of it
    # started. A precondition that fires after the work it guards annotates the failure instead of
    # preventing it.
    seed = os.environ.get("MNEM_OPERATOR_MNEMONIC")
    if not seed:
        raise SystemExit("no signing key: set MNEM_OPERATOR_MNEMONIC — `push` signs the actant-gated "
                         "index write with it (the projection payload itself carries no key material)")

    proj = _compute_projection(args.book_uuid, args.channel)
    if proj is None:
        print(f"book {args.book_uuid} (ch{args.channel}) has no content root yet — nothing to push",
              file=sys.stderr)
        return 0
    kp = Keypair.create_from_mnemonic(seed, ss58_format=42)
    pusher = RemoteIndexRepository(base_url=args.index, address=kp.ss58_address,
                                   chain_sign=lambda m: kp.sign(m).hex())
    from content.index_refresh import row_fact_kwargs
    pusher.put_book(proj["book_uuid"], root_kuri=proj["root_kuri"], paths=proj["paths"],
                    ytypes=proj.get("ytypes"), sizes=proj.get("sizes"),
                    **row_fact_kwargs(pusher, proj.get("ancestry"), proj.get("commit")))
    print(f"pushed {args.book_uuid} to {args.index}: root {proj['root_kuri'][:20]}…, "
          f"{len(proj['paths'])} paths (as {kp.ss58_address})")
    return 0


def _apply(proj: dict, index_db: str) -> None:
    from index.repository import SqliteRepository
    # `.get` on the facts: a projection JSON computed by an OLDER copy of this script carries paths only,
    # and a break-glass tool must still be able to apply the file the operator already has in hand.
    from content.index_refresh import row_fact_kwargs
    repo = SqliteRepository(index_db)
    repo.put_book(proj["book_uuid"], root_kuri=proj["root_kuri"], paths=proj["paths"],
                  ytypes=proj.get("ytypes"), sizes=proj.get("sizes"),
                  **row_fact_kwargs(repo, proj.get("ancestry"), proj.get("commit")))


def cmd_apply(args) -> int:
    with open(args.proj, encoding="utf-8") as f:
        proj = json.load(f)
    _apply(proj, args.index_db)
    from index.repository import SqliteRepository
    from index.resolver import Resolver
    r = Resolver(SqliteRepository(args.index_db))
    print(f"applied {proj['book_uuid']} to {args.index_db}: root {r.resolve(proj['book_uuid'], '/') or '(no /)'}"
          f", {len(proj['paths'])} paths")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Sync a book's lookup-path projection to an index (compute/apply).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compute", help="walk the book (needs its key) and emit the projection JSON")
    c.add_argument("--book-uuid", required=True); c.add_argument("--channel", required=True, type=int)
    c.add_argument("--out", required=True); c.add_argument("--index-db", default=None)
    c.set_defaults(fn=cmd_compute)
    a = sub.add_parser("apply", help="put_book a projection JSON into an index db (no keys needed)")
    a.add_argument("--proj", required=True); a.add_argument("--index-db", required=True)
    a.set_defaults(fn=cmd_apply)
    p = sub.add_parser("push", help="compute + push the projection to a master index over HTTP (actant-gated)")
    p.add_argument("--index", required=True, help="the master index origin, e.g. https://index.example.org")
    p.add_argument("--book-uuid", required=True); p.add_argument("--channel", required=True, type=int)
    p.set_defaults(fn=cmd_push)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
