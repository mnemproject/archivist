#!/usr/bin/env python3
"""The mnem APPLICATION CLI — the operator/custodian entry point to the app creator + installer.

Thin wrapper over the tested orchestrations (`bootstrap.app_setup` / `app_flow` / `app_install` +
`physical.infra`). Wears both hats on a single-operator deployment (the custodian forks + installs); on a
two-party deployment the operator files a create_book request and the custodian runs `install`.

Commands:
  setup-template   custodian: create + seed the default bootstrap template (the fork source), register it
  create           create an app: fork the template → install a testnet instance bound to shared index+media
  install          install over an EXISTING code book (skip the fork) — the two-party custodian side
  runtimes         list the custodian's app_runtime records (what apps exist + their env bindings)
  ledger           the infra attribution ledger — which app commissioned which service (shared vs app-owned)
  fleet            the whole fleet organized by app (system + operator), durability mix + health + gaps
  footprint --app-id X   ONE app's footprint — its books, its infra (+ durability + health)
  decommission --app-id X [--force] [--execute]   safely retire an app (durability-gate → tear down
                   ephemeral infra + records). DRY-RUN by default: previews the exact gcloud deletes and
                   changes nothing; pass --execute to perform the deletes and retire the records.

THE SESSION/PROJECT CONVENTION: an operator is always operating on a PROJECT — a working application. Every
session resolves to (operator keys, app_uuid = project uuid): the operator keys come from the env/keyfile
(MNEM_OPERATOR_MNEMONIC), and `--app-id` names the project the command acts on. So `footprint`/`decommission`
are scoped to one app, and the fleet view is how the custodian sees ALL projects at once.

The Cloud Run deploy + Cloudflare host map are NOT done here — `create`/`install` print the `deploy_plan`
the ops layer / rebuilder acts on (build the code book's root → gcloud run deploy → map the host). The chain
Stack is built from env (see `_build_stack_from_env`); keys are resolved at run, never baked.

Env: MNEM_RPC, MNEM_STORE_DIR|MNEM_CLOUD_STORE_REF, MNEM_INDEX_DB, MNEM_INVENTORY_CHANNEL,
     MNEM_INVENTORY_BOOK_UUID, MNEM_CONTENT_KEY_HEX (or keyring), MNEM_OPERATOR_MNEMONIC,
     APP_SHARED_INDEX_ENDPOINT, APP_SHARED_MEDIA_ENDPOINT, APP_DEFAULT_DOMAIN.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _shared_endpoints() -> tuple:
    import os
    idx = os.environ.get("APP_SHARED_INDEX_ENDPOINT")
    media = os.environ.get("APP_SHARED_MEDIA_ENDPOINT")
    if not idx or not media:
        raise SystemExit("set APP_SHARED_INDEX_ENDPOINT + APP_SHARED_MEDIA_ENDPOINT (the shared data gate)")
    return idx, media


def _testnet_host(app_id: str, instance: str) -> str:
    """Derive the testnet subdomain off the custodian's default domain (never hardcoded)."""
    import os
    from physical.domain_mapping import derive_testnet_host
    default_domain = os.environ.get("APP_DEFAULT_DOMAIN")
    if not default_domain:
        raise SystemExit("set APP_DEFAULT_DOMAIN (the custodian's default apex — testnet hosts derive from it)")
    return derive_testnet_host(f"{app_id}-{instance}", default_domain)


def _print_placement(what: str, placement) -> None:
    """NS6: say where a book the system made went — and, when its namespace does not exist yet, that it is
    PENDING (made unparented, for NS5's sweep)."""
    if not placement:
        return
    if placement.get("placement") == "placed":
        print(f"{what}: placed in {placement.get('namespace') or 'ch' + str(placement.get('namespace_channel'))}")
    elif placement.get("placement") == "pending":
        print(f"{what}: namespace PENDING ({placement.get('namespace') or 'none named'}) — "
              f"{placement.get('why')}; made unparented for the namespace sweep")


def cmd_setup_template(stack, signer, args) -> int:
    from bootstrap.app_setup import setup_bootstrap_template
    types = json.load(open(args.data_model)) if args.data_model else []
    skills = json.load(open(args.skills)) if args.skills else []
    out = setup_bootstrap_template(
        stack, template_id=args.template_id, display_name=args.display_name,
        configurator=args.custodian, signer=signer, committed_at=_now(),
        data_model_types=types, skills=skills, namespace=args.namespace)
    _print_placement("template book", out.get("namespace"))
    print(f"bootstrap template '{out['template_id']}' → book {out['book_uuid']} (ch {out['channel_id']})")
    print(f"NEXT: name it default on your principal — default_bootstrap_template={out['set_default']} "
          f"(re-co-sign your principal), then `create` resolves it automatically.")
    return 0


def cmd_create(stack, signer, args) -> int:
    from bootstrap.app_flow import create_app
    idx, media = _shared_endpoints()
    host = _testnet_host(args.app_id, args.instance)
    out = create_app(
        stack, app_id=args.app_id, runtime_address=args.runtime_address, custodian=args.custodian,
        signer=signer, committed_at=_now(), shared_index_endpoint=idx, shared_media_endpoint=media,
        project_path=args.project_path, owner=args.owner, template_id=args.template_id,
        source_book_uuid=args.source_book, source_channel_id=args.source_channel, testnet_host=host,
        namespace=args.namespace)
    _print_placement("code book", out.get("code_namespace"))
    _print_install(out)
    return 0


def cmd_join(stack, signer, args) -> int:
    """Fulfil a `join_project` request — an operator JOINS a project. Names a project (--project-id/
    --project-uuid) → JOIN it (no create); names none → the operator's PERSONAL default project
    (`op-<addr8>`, created via the standard recipe when absent, owned by them). Human-gated (the custodian
    runs it; never on the autoapprover allowlist). The operator's principal-book coords come from their
    seat record (resolve via the console / operator_seat)."""
    from bootstrap.join_flow import join_project, personal_project_id
    idx, media = _shared_endpoints()
    # the personal-default create path mirrors cmd_create's inputs (ignored when joining an existing project)
    host = _testnet_host(args.project_id or personal_project_id(args.operator), args.instance)
    out = join_project(
        stack, operator=args.operator, custodian=args.custodian, signer=signer, committed_at=_now(),
        operator_principal_book=args.operator_principal_book,
        operator_principal_channel=args.operator_principal_channel,
        project_id=args.project_id, project_uuid=args.project_uuid, role=args.role,
        runtime_address=args.runtime_address, shared_index_endpoint=idx, shared_media_endpoint=media,
        testnet_host=host, template_id=args.template_id, project_path=args.project_path)
    verb = "joined existing" if out["joined_existing"] else \
        ("created + owns" if out["created_project"] else "joined")
    print(f"{args.operator[:12]}… {verb} project '{out['project_id']}' as {out['role']}"
          f" (app_role + whoami{'+ data-write' if out['assignment']['granted_write'] else ''})")
    if out.get("create_result"):
        _print_install(out["create_result"])
    return 0


def cmd_install(stack, signer, args) -> int:
    from bootstrap.app_install import install_app
    idx, media = _shared_endpoints()
    host = _testnet_host(args.app_id, args.instance)
    code_book = {"book_uuid": args.code_book, "channel_id": args.code_channel, "branch": args.branch}
    out = install_app(
        stack, app_id=args.app_id, runtime_address=args.runtime_address, code_book=code_book,
        custodian=args.custodian, signer=signer, committed_at=_now(), shared_index_endpoint=idx,
        shared_media_endpoint=media, owner=args.owner, testnet_host=host, namespace=args.namespace)
    _print_install(out)
    return 0


def cmd_runtimes(stack, signer, args) -> int:
    for rt in stack.inventory.list_app_runtimes():
        envs = ", ".join(f"{n}:{e.get('status')}" for n, e in rt.get("environments", {}).items())
        print(f"{rt['app_id']:20} runtime={rt['runtime_address'][:12]}…  [{envs}]")
    return 0


def cmd_ledger(stack, signer, args) -> int:
    from physical.infra import infra_ledger
    ledger = infra_ledger(stack.inventory.list_cloudrun_services())
    print("SHARED (platform defaults):")
    for s in ledger["shared"]:
        print(f"  {s['service_kind']:10} {s['provider_ref']}")
    print("BY APP (app-commissioned):")
    for app_id, svcs in ledger["by_app"].items():
        for s in svcs:
            print(f"  {app_id:16} {s['service_kind']:10} {s['provider_ref']}")
    if ledger["unattributed"]:
        print("UNATTRIBUTED (close these — every service should name its app):")
        for s in ledger["unattributed"]:
            print(f"  {s['service_kind']:10} {s['provider_ref']}")
    return 0


def _fleet(stack):
    from physical.app_fleet import fleet
    inv = stack.inventory
    # list_projects normalizes BOTH native project records (incl. installed apps, kind=application) AND
    # legacy application records, so the fleet attributes books to the project that owns them.
    return fleet(applications=inv.list_projects(), book_registrations=inv.list_book_registrations(),
                 services=inv.list_cloudrun_services(), app_runtimes=inv.list_app_runtimes(),
                 health=inv.list_service_health())


def cmd_fleet(stack, signer, args) -> int:
    """The whole fleet organized by app — the custodian's supervision surface (system + operator apps)."""
    fl = _fleet(stack)
    print(f"FLEET health={fl['health']}  ({len(fl['system_apps'])} system, {len(fl['operator_apps'])} operator apps)")
    for group, ids in (("system", fl["system_apps"]), ("operator", fl["operator_apps"])):
        for aid in ids:
            fp = fl["apps"][aid]
            d = fp["durability"]
            print(f"  [{group:8}] {aid:16} health={fp['health']:8} books={len(fp['books'])} "
                  f"svc={len(fp['services'])} (core={d['core']} derived={d['derived']} eph={d['ephemeral']})")
    if fl["orphan_services"] or fl["unattributed_books"]:
        print("GAPS to close:")
        for s in fl["orphan_services"]:
            print(f"  orphan service   {s['provider_ref']} (no commissioned_by)")
        for r in fl["unattributed_books"]:
            print(f"  unattributed book {r['book_uuid']} (app_id={r.get('app_id')})")
    return 0


def cmd_footprint(stack, signer, args) -> int:
    """One app's footprint — what it owns (books + infra), its durability mix, its health."""
    fp = _fleet(stack)["apps"].get(args.app_id)
    if fp is None:
        print(f"no app {args.app_id!r} in the fleet"); return 1
    print(f"app '{fp['app_id']}' ({'system' if fp['system'] else 'operator'})  health={fp['health']}  "
          f"uuid={fp['app_uuid']}")
    print(f"  books   ({len(fp['books'])}): " + ", ".join(f"{b['book_uuid']}[{b.get('purpose','')}]"
                                                          for b in fp["books"]))
    print(f"  services({len(fp['services'])}):")
    for s in fp["services"]:
        print(f"    {s['provider_ref']:28} {s['durability']:9} {s.get('health','?'):8} {s['service_kind']}")
    return 0


def cmd_decommission(stack, signer, args) -> int:
    """Safely retire an app: durability-gate its books, then tear down its ephemeral infra + records.

    DRY-RUN FIRST. Without `--execute` this is a PREVIEW — it prints the exact `gcloud` deletes the teardown
    WOULD issue and files NOTHING (a dry teardown makes the whole sweep inert). `--execute` performs the real
    deletes AND retires the records. Until this wiring the command injected no teardown at all, so it retired
    the book records while leaving the cloud infra up and billing — the gap this closes."""
    from bootstrap.app_decommission import (DecommissionBlocked, build_decommission_teardown,
                                            decommission_app)
    from physical.service_teardown import TeardownError
    from datetime import datetime, timezone
    execute = getattr(args, "execute", False)
    teardown = build_decommission_teardown(execute=execute, project=getattr(args, "project", None),
                                           region=getattr(args, "region", None))
    try:
        out = decommission_app(stack, app_id=args.app_id, signer=signer,
                               committed_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                               force=args.force, teardown=teardown)
    except DecommissionBlocked as e:
        print(f"BLOCKED: {e}\n(push the app's books to core media+chain first, or re-run with --force)")
        return 1
    except TeardownError as e:
        # The teardown runs BEFORE any record is filed, so a failed delete aborts with the record still
        # ACTIVE and accurate — the resource is up and the book says so. Nothing is orphaned; fix + re-run.
        print(f"TEARDOWN FAILED (nothing retired; the record is still live and accurate): {e}")
        return 1
    if out.get("dry_run"):
        print(f"PREVIEW '{out['app_id']}' [{out['durability']}]: WOULD retire services "
              f"{out['retired_services']} + books {out['retired_books']} + the app record. Nothing was "
              f"changed — re-run with --execute to perform the deletes above and retire the records.")
        return 0
    print(f"decommissioned '{out['app_id']}' [{out['durability']}]: retired services "
          f"{out['retired_services']}, books {out['retired_books']}, app_record={out['application_retired']}")
    return 0


def _print_install(out: dict) -> None:
    print(f"app '{out['app_id']}' installed (testnet):")
    print(f"  data book      : {out['data_book']} (ch {out['data_channel']})")
    if out.get("code_book"):
        print(f"  code book      : {out['code_book']['book_uuid']} (ch {out['code_book']['channel_id']})")
    _print_placement("  data book ns  ", out.get("namespace"))
    print(f"  app_runtime    : {out['app_runtime_uuid']}")
    print(f"  binds shared   : index={out['binds_shared']['index']} media={out['binds_shared']['media']}")
    print(f"  runtime service: {out['runtime_service_ref']} (commissioned_by={out['app_id']})")
    p = out["deploy_plan"]
    print(f"  DEPLOY PLAN    : {p['gcloud']} @ host {p['host']} (build the code book's root, then map host)")


def _keyring_paths() -> list:
    """The paths a minted key MUST be saved to — ≥2 (a primary + a backup) so a single lost file never orphans
    a book. Primary = MNEM_KEYRING_PATH; backup = MNEM_KEYRING_BACKUP (else the primary + '.backup')."""
    import os
    primary = os.environ.get("MNEM_KEYRING_PATH")
    if not primary:
        return []
    backup = os.environ.get("MNEM_KEYRING_BACKUP") or (primary + ".backup")
    return [primary, backup]


def _build_stack_from_env():  # pragma: no cover — live-chain wiring, exercised by the operator
    import os
    from substrateinterface import Keypair, SubstrateInterface  # noqa: PLC0415
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.keyring import KeyRing
    from content.store import generate_key

    rpc = os.environ["MNEM_RPC"]
    channel_id = int(os.environ["MNEM_INVENTORY_CHANNEL"])
    book_ref = os.environ.get("MNEM_INVENTORY_BOOK_UUID", "INV")
    mode = "cloud" if os.environ.get("MNEM_CLOUD_STORE_REF") else "local"
    kp = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    si = SubstrateInterface(url=rpc)
    cfg = default_config(mode, storage_dir=os.environ.get("MNEM_STORE_DIR", "./store"),
                         cloud_store_ref=os.environ.get("MNEM_CLOUD_STORE_REF"),
                         index_db_path=os.environ.get("MNEM_INDEX_DB", "./index.db"),
                         inventory_channel_id=channel_id, inventory_book_uuid=book_ref)
    # PREFER a per-book KEYRING so create/install mint DISTINCT, persistable per-book keys. Fall back to a
    # single content_key ONLY when no keyring path is given — and WARN, because create_app mints new books
    # whose keys can't be persisted in single-key mode (the mummai-archives ch5-8 shared-key incident).
    if os.environ.get("MNEM_KEYRING_PATH"):
        # AUTO-PERSIST wiring (P1, session-identity plan G2): pass the keyring paths INTO the stack so every
        # mint_book_key saves at mint time (a mid-run crash can no longer lose keys — _persist_minted_keys
        # at command end becomes the verify pass, not the only save). MNEM_DEPLOYMENT additionally lands
        # every mint in the key vault (`~/mnem/<who>/<dep>/<dep>-keyring.json`; who = MNEM_VAULT_WHO,
        # default "custodian" — create/install are the custodian's acts).
        vault_id = None
        if os.environ.get("MNEM_DEPLOYMENT"):
            vault_id = (os.environ.get("MNEM_VAULT_WHO") or "custodian", os.environ["MNEM_DEPLOYMENT"])
        # K2 ESCROW: every key this run mints is also sealed under the keyring holder's principal-book key and
        # filed on chain (docs/k2-keyring-escrow-build-plan.md). The home key is granted to the custodian's
        # recovery key: for a custodian BORN post-quantum native (MNEM_OPERATOR_PQ_NATIVE_SINCE) the hybrid key of
        # its separate PQ seed (MNEM_OPERATOR_PQ_WORDS[_FILE]), written v2; for any other custodian its account
        # words' X25519 key, as before [transition: PQ4] (content.custodian_escrow, build plan N2).
        from content.custodian_escrow import custodian_escrow_from_env
        return build_stack(cfg, chain_client=si, keyring=KeyRing.load(os.environ["MNEM_KEYRING_PATH"]),
                           keyring_paths=_keyring_paths(), vault_id=vault_id,
                           escrow=custodian_escrow_from_env(kp)), kp
    key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]) if os.environ.get("MNEM_CONTENT_KEY_HEX") \
        else generate_key()
    print("WARNING: no MNEM_KEYRING_PATH — single-key mode. create/install mint per-book keys that CANNOT be "
          "persisted here; new books fall back to the one key. Set MNEM_KEYRING_PATH to mint + SAVE distinct "
          "per-book keys.", file=sys.stderr)
    return build_stack(cfg, chain_client=si, content_key=key), kp


def _persist_minted_keys(stack, *, allow_ephemeral: bool = False) -> int:
    """Save the keyring to ≥2 locations after a mint — the required follow-up to create / install /
    setup-template. Returns a PROCESS EXIT CODE so a key-losing run is never reported as success:

      • per-book mode (MNEM_KEYRING_PATH set): save + verify to every path → 0.
      • single-key mode, NO mint this run: nothing was lost → 0.
      • single-key mode, a mint this run: the minted per-book key(s) are IN MEMORY ONLY and are lost on
        exit — return 3 (fatal) UNLESS `--allow-ephemeral-keys` was passed. Before this the command still
        exited 0 here, so automation keying on the exit code got a false green while keys were being lost
        (the mummai-archives ch5-8 incident)."""
    paths = _keyring_paths()
    if paths:
        written = stack.save_keyring(*paths)   # verifies each reload
        print(f"✅ keyring saved + verified to {len(written)} locations: {', '.join(written)}", file=sys.stderr)
        print("   NEXT: copy a keyring OFF-SYSTEM + record on-chain custody (register_encryption_key — a "
              "pointer to WHERE the key lives, never the bytes).", file=sys.stderr)
        return 0
    # Single-key mode: the ring starts with NO explicit per-book keys, so any book_uuids() is a mint this
    # run whose key is about to be lost on exit. No mint → nothing lost → success.
    minted = stack.keyring.book_uuids() if stack.keyring is not None else []
    if not minted:
        return 0
    print(f"⚠️  MINTED KEYS NOT PERSISTED: no MNEM_KEYRING_PATH. {len(minted)} per-book key(s) minted this "
          f"run ({', '.join(minted)}) are IN MEMORY ONLY and are now LOST — key_for falls back to the "
          f"default and sealed content becomes undecryptable. Re-run with MNEM_KEYRING_PATH "
          f"(+ MNEM_KEYRING_BACKUP) to mint + SAVE distinct per-book keys.", file=sys.stderr)
    if allow_ephemeral:
        print("   --allow-ephemeral-keys given: proceeding despite the lost keys (exit 0). Use this ONLY for "
              "a throwaway/testnet run whose books you will never need to re-open.", file=sys.stderr)
        return 0
    print("   FAILING (exit 3) so automation does not read a key-losing run as success. Pass "
          "--allow-ephemeral-keys to override intentionally.", file=sys.stderr)
    return 3


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(prog="app.py", description="mnem application creator + installer")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def allow_ephemeral(p):
        # A minting command that finds itself in single-key mode LOSES the minted per-book key on exit and now
        # exits non-zero (see `_persist_minted_keys`). This flag is the explicit "yes, throwaway keys" override.
        p.add_argument("--allow-ephemeral-keys", action="store_true",
                       help="don't fail when minted per-book keys can't be persisted (single-key mode); "
                            "for throwaway/testnet books you will never re-open")

    def common(p, *, need_app=True):
        p.add_argument("--custodian", required=True, help="the custodian ss58 (creates books, signs)")
        if need_app:
            p.add_argument("--app-id", required=True)
            p.add_argument("--runtime-address", required=True, help="the app's own actant ss58 (≠ owner)")
            p.add_argument("--owner", help="the provisioning operator ss58 (code pusher; trusted publisher)")
            p.add_argument("--instance", default="1", help="instance tag for the testnet subdomain")

    st = sub.add_parser("setup-template")
    st.add_argument("--custodian", required=True)
    st.add_argument("--template-id", required=True)
    st.add_argument("--display-name", required=True)
    st.add_argument("--data-model", help="JSON file: a list of yType docs to seed")
    st.add_argument("--skills", help="JSON file: a list of install_skill kwargs")
    st.add_argument("--namespace", help="the namespace the template book goes in (e.g. /team); else pending")
    allow_ephemeral(st)

    cr = sub.add_parser("create"); common(cr); allow_ephemeral(cr)
    cr.add_argument("--template-id", help="fork this template (else the custodian default)")
    cr.add_argument("--source-book"); cr.add_argument("--source-channel", type=int)
    cr.add_argument("--project-path", default="./app-fork.json")
    cr.add_argument("--namespace", help="the namespace the app's books go in (e.g. /team); else pending")

    ins = sub.add_parser("install"); common(ins); allow_ephemeral(ins)
    ins.add_argument("--code-book", required=True); ins.add_argument("--code-channel", type=int, required=True)
    ins.add_argument("--branch", default="main")
    ins.add_argument("--namespace", help="the namespace the data book goes in (e.g. /team); else pending")

    # join — an operator joins a project (existing → JOIN; none → personal default op-<addr8>, created via the
    # recipe). --runtime-address/--template-id are ONLY consumed on the personal-default create path.
    jn = sub.add_parser("join"); common(jn, need_app=False); allow_ephemeral(jn)
    jn.add_argument("--operator", required=True, help="the joining operator ss58")
    jn.add_argument("--operator-principal-book", required=True, help="the operator's principal book uuid")
    jn.add_argument("--operator-principal-channel", type=int, required=True,
                    help="the operator's principal book channel (from their operator_seat)")
    jn.add_argument("--project-id", help="an EXISTING project to join (else the personal default)")
    jn.add_argument("--project-uuid", help="an EXISTING project by uuid (resolves to its project_id)")
    jn.add_argument("--role", help="requested role from the standard set (default: reviewer / owner-if-personal)")
    jn.add_argument("--runtime-address", help="the personal project's runtime ss58 (personal-default create only)")
    jn.add_argument("--template-id", help="fork this template for the personal project (else the default)")
    jn.add_argument("--instance", default="1", help="instance tag for the personal project's testnet subdomain")
    jn.add_argument("--project-path", default="./join-fork.json")

    sub.add_parser("runtimes").add_argument("--custodian", default="")
    sub.add_parser("ledger").add_argument("--custodian", default="")
    sub.add_parser("fleet").add_argument("--custodian", default="")   # the whole fleet, by app + health

    fp = sub.add_parser("footprint"); fp.add_argument("--app-id", required=True)
    dc = sub.add_parser("decommission"); dc.add_argument("--app-id", required=True)
    dc.add_argument("--force", action="store_true", help="override the durability gate (recorded)")
    dc.add_argument("--execute", action="store_true",
                    help="perform the real teardown + record retirement (DEFAULT: dry-run PREVIEW only)")
    dc.add_argument("--project", help="GCP project for the teardown (records carrying none need it; a record "
                    "that names a DIFFERENT project is refused, never overridden)")
    dc.add_argument("--region", help="Cloud Run region for the teardown (a regional delete needs it; App "
                    "Engine ignores it)")

    args = ap.parse_args(argv)
    stack, kp = _build_stack_from_env()
    handlers = {"setup-template": cmd_setup_template, "create": cmd_create, "install": cmd_install,
                "join": cmd_join,
                "runtimes": cmd_runtimes, "ledger": cmd_ledger, "fleet": cmd_fleet,
                "footprint": cmd_footprint, "decommission": cmd_decommission}
    rc = handlers[args.cmd](stack, kp, args)
    # Every command that MINTS a per-book key must persist it to ≥2 places right after — else it is lost on
    # exit and key_for silently falls back to the default (the mummai-archives ch5-8 incident). A key-losing
    # run must FAIL (non-zero) so automation keying on the exit code never sees a false green. `join` mints
    # keys ONLY on its personal-default create path (a no-op persist otherwise).
    if args.cmd in ("setup-template", "create", "install", "join"):
        rc = _persist_minted_keys(stack, allow_ephemeral=args.allow_ephemeral_keys) or rc
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
