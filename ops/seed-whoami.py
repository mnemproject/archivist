#!/usr/bin/env python3
"""Project + file an operator's `whoami` — the CUSTODIAN side (YIP-0021).

A `whoami` (`content.whoami`) answers "who am I, who is my custodian, how do I reach them, and what do I run"
from an authoritative, chain-anchored source — the operator's OWN principal book — so a context reset never
strands them (the 2026-07-14 incident: an operator guessed the request book from a stale join-response and
every filing 403'd). It is CUSTODIAN-ASSERTED (no proof[] / co-sign): its provenance is this script's
custodian-signed anchor, and it is re-projected on every role edit / config propagation / rotation.

This script RESOLVES everything from live sources — nothing is hand-typed that the chain/inventory already
knows:
  - the operator's principal channel + book (chain `PrincipalChannelOf` → the canonical `uuid5(genesis:ch)`);
  - their attested X25519 `enc_key`, read back from their own principal (the whoami REQUIRES the verified
    enc key — a whoami without it is useless, so we error loud rather than file a half-record);
  - the custodian block (this signer's address + principal book + the request book/channel + the index url);
  - the deployment block (`read_deployment_config()` — genesis / rpc(s) / media / content-index);
  - the applications block (`list_app_roles(operator=…)` grouped by app, RAW declared roles — expansion is a
    CHECK-time concern, never stored).

It files the whoami SEALED at `WHOAMI_PATH` (`/whoami.yobj`) — a world-readable whoami would let anyone
keylessly enumerate every operator's address/enc_key/endpoints/projects, so it is read by the operator with
their OWN book key (delivered on join in Packet 2) and by the custodian as an actant — superseding in place
(the version trail is the audit log). `project_whoami` is the module-level core so sibling scripts
(`ops/assign-app-role.py`, `ops/propagate-custodian-config.py`, `ops/rotate-operator.py`) import it via an
importlib spec rather than re-deriving the projection; importing it runs nothing (the `main` guard below)
— its only import-time act is the idempotent `sys.path` bootstrap for the five services, the same paths
every ops script inserts.

  MNEM_RPC=… MNEM_KEYRING_PATH=… MNEM_OPERATOR_MNEMONIC=… [MNEM_CLOUD_STORE_REF=… | MNEM_STORE_DIR=…] \
      MNEM_INDEX_DB=… MNEM_INVENTORY_CHANNEL=<custodian inv chan> MNEM_INVENTORY_BOOK=<custodian inv book> \
      ops/seed-whoami.py --operator <ss58> \
      [--index-url … --request-book <uuid> --request-channel <n> --deployment-name … --seated-at … --dry-run]
  # run with the custodian venv, e.g. ~/.mnem-archivist/mnem-archives/.venv/bin/python
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _find_request_book(stack) -> "tuple[str, int] | None":
    """Derive the custodian's request book (uuid, channel) from the book registrations — the row whose
    `purpose` mentions "request". Returns None if there is no such row (the caller then errors, telling the
    operator to pass --request-book/--request-channel explicitly; we NEVER guess)."""
    for reg in stack.inventory.list_book_registrations() or []:
        purpose = (reg.get("purpose") or "").lower()
        if "request" in purpose and reg.get("book_uuid") and reg.get("channel_id") is not None:
            return str(reg["book_uuid"]), int(reg["channel_id"])
    return None


def request_book_for(stack, signer, operator, request_book=None, request_channel=None) -> "tuple[str, int]":
    """Where `operator` files their asks: their OWN request book when their seat in ch1 names one, else the pair given, else
    the custodian's shared book from the registrations. The inventory must be the ch1 the chain's pointer names. A given
    pair that is not their own book REFUSES, and so do a list of own books that cannot be read and a successor of somebody
    who had one: each would send them to the shared one."""
    from physical.request_books import own_request_books, request_book_before
    try:
        own = next((b for b in own_request_books(stack, stack.inventory.channel_id, signer.ss58_address)
                    if b["operator_address"] == operator), None)
        before = request_book_before(stack.inventory.list_operator_seats(subtree="rotated"), operator)
    except Exception as e:  # noqa: BLE001 — unread is never "they have none"
        raise SystemExit(f"cannot tell whether {operator} has their own request book ({e}) — run check_request_books, "
                         "then re-run") from None
    given = (str(request_book), int(request_channel)) if None not in (request_book, request_channel) else None
    if own:
        pair = (own["uuid"], own["channel"])
        if given and given != pair:
            raise SystemExit(f"{operator} has their own request book {pair[0]} (channel {pair[1]}), not {given[0]} "
                             f"(channel {given[1]}) — leave out --request-book and --request-channel")
        return pair
    if before:
        raise SystemExit(f"{operator} took over from {before}, who had their own request book, and has none yet. That one is "
                         "never passed on, and the shared book would show their asks to others: make them a new one first (the toolbox's give_request_book)")
    derived = given or _find_request_book(stack)
    if derived is None:
        raise SystemExit("could not derive the request book from the book registrations (no row whose "
                         "purpose mentions 'request') — pass --request-book <uuid> --request-channel <n> "
                         "explicitly (we never guess the correspondence config)")
    return derived


#: What `physical.deployment_config.build_deployment_config` writes when it was given no name: a placeholder,
#: never an archive's name.
_UNNAMED_CONFIG = "deployment"


def whoami_deployment_name(cfg: dict, override: "str | None" = None, env=None) -> str:
    """The archive's name for a whoami's `deployment.name`, in order: `--deployment-name`; the vault-bound
    `MNEM_DEPLOYMENT` (`ops/as-custodian.py` sets it from the vault folder); the deployment_config's `name` (the
    tenant slug the provisioner sealed). A `--deployment-name` that disagrees with the vault-bound name
    REFUSES, naming both. NEVER `chain_name` — that is the chain PROJECT's id, a different name — and never the
    placeholder: with none, this refuses loudly rather than file a whoami naming the wrong archive (the
    operator's vault folder, and every `<name>.local` permalink, follow it)."""
    from content.permalink import ArchiveNameConflict, bound_deployment
    try:
        bound = bound_deployment(override, flag="--deployment-name", env=env)
    except ArchiveNameConflict as e:
        raise SystemExit(f"refused: {e}") from None
    if bound and bound != _UNNAMED_CONFIG:
        return bound
    name = str((cfg or {}).get("name") or "").strip()
    if name and name != _UNNAMED_CONFIG:
        return name
    shown = repr(name) if name else "missing"
    raise SystemExit(f"the deployment_config names no archive (its `name` is {shown}) — pass "
                     "--deployment-name <the archive's name>, or "
                     "re-file the deployment_config with its name. `chain_name` is the chain project's id, "
                     "not the archive's name, and is never used for it.")


def _still_asks_in(book, enc_public_hex, pair) -> "tuple[str, int] | None":
    """The request book their whoami on file names, when that is not `pair` (their own, on record) and they hold no key for
    `pair`: a run of give_request_book stopped before its key reached them. Their room files nothing while the whoami names
    a book it has no key for, so a re-projection leaves them where they ask now, and that tool finishes it."""
    from content.keygrants import KEYRING_FOLDER, merge_grants, select_grants_paths
    from content.whoami import WHOAMI_PATH
    if not book.has_path(WHOAMI_PATH):
        return None
    try:
        paths = [p for p, _k in book.walk() if p.startswith(f"/{KEYRING_FOLDER}/") and p.endswith(".yobj")]
        grants = merge_grants([json.loads(book.read_public(p)) for p in select_grants_paths(paths, pair[0])], pair[0])
    except Exception:  # noqa: BLE001 — unread is never "they hold it"; the operator can write there, so it stops nothing
        grants = None
    if bytes.fromhex(enc_public_hex).hex() in (grants or {}).get("grants", {}):
        return None
    try:
        try:
            leaf = book.read_record(WHOAMI_PATH)
        except Exception:  # noqa: BLE001 — one filed in the clear by an old path
            leaf = json.loads(book.read_public(WHOAMI_PATH))
        now = (leaf["custodian"]["request_book"], int(leaf["custodian"]["request_channel"]))
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"the operator holds no key yet for their own request book {pair[0]}, and which one their whoami "
                         f"names now could not be read ({type(e).__name__}) — their whoami was not filed") from None
    return None if now == pair else now


def project_whoami(stack, signer, operator, *, index_url=None, request_book=None, request_channel=None,
                   deployment_name=None, seated_at=None) -> dict:
    """Project one operator's whoami from live sources — PURE resolution, no writes. Returns
    `{"whoami": <validated yObj>, "book": <the operator's PrincipalBook>, "key": <their book content key>}`
    so the caller can file the leaf (see `file_whoami`). Raises `SystemExit` (loud, human-readable) on every
    unrecoverable gap — no principal channel, no keyring key, principal missing enc_key, missing request book,
    or missing deployment_config — so a half-formed whoami is NEVER filed.

    `request_book`/`request_channel`/`index_url`/`deployment_name`/`seated_at` override the derived values when
    given; otherwise they come from the inventory + chain."""
    from content.book_id import book_uuid
    from content.factory import make_yobj
    from content.schema import validate_yobj

    # bootstrap.correspondence_delivery holds the canonical _find_principal walk (custodian-side).
    from bootstrap.correspondence_delivery import _find_principal

    # --- 1. the operator's principal book (chain → canonical uuid5(genesis:channel)) ---
    pc = stack.mnembook.principal_channel_of(operator)
    if not pc:
        raise SystemExit(f"no principal channel for {operator} — seat the operator first "
                         f"(set_principal_channel + file their principal), then re-run")
    pb_uuid = book_uuid(stack.mnembook.genesis_hash(), pc)

    try:
        their_key = stack.key_for(pb_uuid)
    except KeyError:
        raise SystemExit(f"no keyring entry for the operator's principal book {pb_uuid} (channel {pc}) — "
                         f"the custodian holds this book's content key; add it to MNEM_KEYRING_PATH and re-run")

    book = stack.conversation_book(pb_uuid, pc, key=their_key)
    root = stack.mnembook.channel_custodian_metadata(pc)
    if not root:
        raise SystemExit(f"the operator's principal book (channel {pc}) has no anchored root yet — "
                         f"file + anchor their principal first")
    book.base_on_anchored()             # filed from here, it never undoes what another writer lands in the meantime
    principal = _find_principal(book, their_key)
    if principal is None:
        raise SystemExit(f"no principal yObj found in the operator's book {pb_uuid} (channel {pc}) — "
                         f"file their principal (ops/file-principal.py) before projecting a whoami")
    enc_public_hex = principal.get("enc_key")
    if not enc_public_hex:
        raise SystemExit(f"the operator's principal has no enc_key — a whoami REQUIRES the verified X25519 "
                         f"enc key; re-seed their principal (ops/seed-principal.py) with an enc_public_hex")

    # --- 2. the custodian block (this signer + the request book + the index url) ---
    cust_pc = stack.mnembook.principal_channel_of(signer.ss58_address)
    if not cust_pc:
        raise SystemExit(f"the signing custodian {signer.ss58_address} has no principal channel — "
                         f"set_principal_channel for the custodian first")
    cust_principal_book = book_uuid(stack.mnembook.genesis_hash(), cust_pc)

    req_book, req_chan = request_book_for(stack, signer, operator, request_book, request_channel)
    from physical.request_books import own_request_books
    if None in (request_book, request_channel) and any(
            b["operator_address"] == operator for b in own_request_books(stack, stack.inventory.channel_id, signer.ss58_address)):
        req_book, req_chan = _still_asks_in(book, enc_public_hex, (req_book, req_chan)) or (req_book, req_chan)

    cfg = stack.inventory.read_deployment_config()
    if not cfg:
        raise SystemExit("no deployment_config in the custodian book — file one first "
                         "(physical.deployment_config.build_deployment_config), then re-run")
    idx_url = index_url or cfg.get("core_index_endpoint")
    if not idx_url:
        raise SystemExit("no index url — pass --index-url or set core_index_endpoint in deployment_config")

    # NB: the bundled whoami schema declares custodian.principal_book as a STRING (the custodian's own
    # principal-book uuid) — a plain read-only pointer, NOT the {uuid, channel} object the top-level
    # operator principal_book uses.
    custodian = {"address": signer.ss58_address,
                 "principal_book": cust_principal_book,
                 "request_book": req_book, "request_channel": req_chan, "index_url": idx_url}

    # --- 3. the deployment block (from deployment_config) ---
    rpcs = [r for r in (cfg.get("rpcs") or []) if r]
    if not rpcs:
        raise SystemExit("deployment_config has no rpcs — fix the config first")
    deployment = {"name": whoami_deployment_name(cfg, deployment_name),
                  "genesis": cfg["genesis"], "rpc": rpcs[0],
                  "media": cfg.get("core_media_endpoint"), "content_index": cfg.get("core_index_endpoint")}
    if len(rpcs) > 1:
        deployment["rpcs"] = rpcs
    # where this chain's code channels are (docs/code-distribution-build-plan.md D1) — carried only when
    # the custodian recorded them; a malformed block is refused here, never filed into a whoami
    if cfg.get("code") is not None:
        from content.code_channels import validate_code_block
        try:
            deployment["code"] = validate_code_block(cfg["code"])
        except ValueError as e:
            raise SystemExit(f"deployment_config `code` is malformed — fix the config first: {e}")

    # --- 4. the projects block (RAW declared roles, grouped by project) ---
    # `list_app_roles` still reads the role records keyed on `app_id` (the record surface keeps
    # its name until app_registry retires the write-side); each is projected as a `project_id`.
    by_project: dict[str, set] = {}
    for rec in stack.inventory.list_app_roles(operator=operator, subtree="active") or []:
        project_id = rec.get("app_id")
        if not project_id:
            continue
        by_project.setdefault(project_id, set()).update(rec.get("roles") or ())
    # each project's namespace path (whoami 2.2.0) when the ledger records one; absent means unknown
    from bootstrap.join_flow import _project_namespace_path
    projects = []
    for p in sorted(by_project):
        ns = _project_namespace_path(stack.inventory, p)
        projects.append({"project_id": p, "roles": sorted(by_project[p]), **({"namespace": ns} if ns else {})})

    whoami = make_yobj("whoami", operator_address=operator, enc_public_hex=enc_public_hex,
                       principal_book={"uuid": pb_uuid, "channel": pc},
                       custodian=custodian, deployment=deployment, projects=projects,
                       updated_at=_now(), seated_at=seated_at)
    validate_yobj(whoami, strict=True, require_schema=True)
    return {"whoami": whoami, "book": book, "key": their_key}


def file_whoami(stack, signer, whoami, book, key, *, public: bool = False) -> "tuple[str, str]":
    """File a projected operator whoami SEALED at `WHOAMI_PATH` (supersede-aware) + anchor — the shared write
    tail (`ops/assign-app-role.py` / `ops/propagate-custodian-config.py` / `ops/rotate-operator.py` reuse it).
    SEALED, not public: a world-readable whoami would let anyone keylessly enumerate every operator's
    address/enc_key/endpoints/projects. The operator reads it with their OWN book key (delivered on join in
    Packet 2), and the custodian re-projects it as an actant holding `key`. `book` is a `content.Databook`
    opened with the operator's book key, so `public=False` seals to it. Returns `(kuri, new_root)`."""
    from content.databook import ChangedOnBothSides
    from content.whoami import WHOAMI_PATH, WHOAMI_YTYPE

    try:
        kuri, _ = book.file_record(whoami, WHOAMI_PATH, signer=signer, ytype=WHOAMI_YTYPE, public=public)
        book.anchor(signer=signer, committed_at=_now())
    except ChangedOnBothSides:
        operator = whoami.get("operator_address")
        raise SystemExit(f"another writer changed the whoami of {operator} at the same moment, and theirs was kept. File it "
                         f"again: ops/seed-whoami.py --operator {operator}") from None
    new_root = stack.mnembook.channel_custodian_metadata(whoami["principal_book"]["channel"])
    return kuri, new_root


def build_stack_from_env(signer):
    """Build the custodian stack from the standard env — the file-principal.py pattern (cloud vs local by
    MNEM_CLOUD_STORE_REF, master-index write-through via pusher_from_env). Returns the stack."""
    from substrateinterface import SubstrateInterface

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.index_sync import pusher_from_env
    from content.keyring import KeyRing

    rpc = os.environ["MNEM_RPC"]
    cloud_ref = os.environ.get("MNEM_CLOUD_STORE_REF")
    common = dict(index_db_path=os.environ.get("MNEM_INDEX_DB", "./index.db"),
                  inventory_channel_id=int(os.environ["MNEM_INVENTORY_CHANNEL"]),
                  inventory_book_uuid=os.environ["MNEM_INVENTORY_BOOK"])
    cfg = (default_config("cloud", chain_url=rpc, cloud_store_ref=cloud_ref, **common) if cloud_ref
           else default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./store"), **common))
    index_pusher = pusher_from_env(chain_sign=lambda m: signer.sign(m).hex(), address=signer.ss58_address)
    keyring_path = os.environ.get("MNEM_KEYRING_PATH")
    if not keyring_path:
        raise SystemExit("set MNEM_KEYRING_PATH — the custodian holds the operator's principal-book key there")
    stack = build_stack(cfg, chain_client=SubstrateInterface(url=rpc),
                        keyring=KeyRing.load(keyring_path), index_pusher=index_pusher)
    base_inventory_on_anchored(stack.inventory)
    return stack


def base_inventory_on_anchored(inventory) -> None:
    """Every custodian script reads the inventory to decide what to write, so it reads the root the CHAIN
    anchored: a local root the chain never anchored (an earlier run whose anchor failed left it projected in
    this identity's index db) is set aside and said so (`Databook.base_on_anchored`, a tenant incident 2026-11-14)."""
    from content.databook import UnanchoredRoot
    try:
        base = inventory.base_on_anchored()
    except UnanchoredRoot as exc:
        raise SystemExit(f"refused: {exc}") from None
    if base["set_aside"]:
        print(f"NOTE: the local projection of the inventory held root {base['set_aside']}, which the chain never "
              f"anchored — set aside; working from the chain's anchored root "
              f"{base['anchored'] or '(none: empty book)'}; the shared index may still hold the unanchored root "
              f"until this book's next anchor (reconcile: ops/sync-index-projection.py push)", file=sys.stderr)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Project + file an operator's typed whoami (custodian side).")
    ap.add_argument("--operator", required=True, help="the operator's ss58 address")
    ap.add_argument("--index-url", default=None, help="override the index url (default: deployment_config)")
    ap.add_argument("--request-book", default=None, help="the custodian request-book uuid (else derived)")
    ap.add_argument("--request-channel", type=int, default=None, help="the request-book channel (else derived)")
    ap.add_argument("--deployment-name", default=None, help="override the deployment name")
    ap.add_argument("--seated-at", default=None, help="ISO timestamp the operator was seated (optional)")
    ap.add_argument("--dry-run", action="store_true", help="print the projected whoami JSON to stdout, write nothing")
    args = ap.parse_args(argv)

    from substrateinterface import Keypair
    signer = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    stack = build_stack_from_env(signer)

    projected = project_whoami(stack, signer, args.operator, index_url=args.index_url,
                               request_book=args.request_book, request_channel=args.request_channel,
                               deployment_name=args.deployment_name, seated_at=args.seated_at)
    whoami = projected["whoami"]

    if args.dry_run:
        print(f"# DRY-RUN — would file {whoami['ytype']} for {args.operator} at /whoami.yobj "
              f"(book {whoami['principal_book']['uuid']}, channel {whoami['principal_book']['channel']})",
              file=sys.stderr)
        print(json.dumps(whoami, indent=2))
        return 0

    kuri, new_root = file_whoami(stack, signer, whoami, projected["book"], projected["key"])
    print(f"filed /whoami.yobj for {args.operator} into book {whoami['principal_book']['uuid']} "
          f"(channel {whoami['principal_book']['channel']}); anchored.", file=sys.stderr)
    print(f"root now: {new_root}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
