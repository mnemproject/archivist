#!/usr/bin/env python3
"""Build the operator-status panel input by DERIVING it from the live inventory book — never a hand-rolled
fixed record set.

Three runs in a row hand-wrote a per-deployment `build-panel.py` with a HARDCODED record list, then had to
manually edit it whenever the inventory grew (a cloud node, a 2nd operator's address, an accessioned disk) —
so the panel silently diverged from the on-chain book until someone remembered to patch the list. This is the
canonical tool: it reads the book's ACTUAL contents (`PrincipalBook.assets_by_folder()` → `get_asset` each),
so every record — present and future — lands in the panel automatically. The book is the source of truth;
the panel is a projection of it (the A2/A3 contract), and `reconcile_inventory` then trivially agrees.

`derive_panel_input(inventory, base=…)` is the pure derivation (testable against any PrincipalBook); the
registry-sourced bits the book doesn't hold — content `books` (+ copy counts), chain `nodes`, `outbox_pending`
— are carried through from `base` (an existing inventory.json / the registry). The CLI wires a read-only
stack from env and writes inventory.json for `ops/operator-status.py --inventory`. That env builder opens
EITHER a LOCAL single-`content_key` deployment OR a CLOUD, per-book-keyed one (mode="cloud" + a KeyRing),
so a cloud archive founded by `bootstrap.founding.found_deployment` gets a real book-derived Infrastructure/
census section (and accurate key-custody status) instead of a panel rendered WITHOUT `--inventory`.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Optional

# the inventory folder whose records are the operator's identity (address/principal live here)
PRINCIPALS, ADDRESSES, SERVICES, STORAGE, CREDENTIALS = (
    "principals", "addresses", "services", "storage", "credentials")
# Stage-3 observability folders the prober + app-runtime records land in. The custodian's fleet is rolled
# up from `applications`/`book_registrations`/`services`/`app_runtimes` (attribution) + `service_health`
# (per-service liveness the prober files); the panel carries only the SLIM subset operator-status renders.
SERVICE_HEALTH, APPLICATIONS, BOOK_REGISTRATIONS, APP_RUNTIMES = (
    "service_health", "applications", "book_registrations", "app_runtimes")


def _book_census(folders: dict) -> dict:
    """The `physical.census` verdict the panel's Infrastructure section renders, computed from the BOOK
    alone (the same `as_panel_census()` payload Eval 2 produces). A pure book derivation has no live-infra
    probe, so it asserts CONSISTENCY only — every record in the folder its function dictates, closed-vocab
    edge predicates, and every edge target resolving (misfiled / bad-predicate / dangling). COMPLETENESS
    (a live address/service/storage with no record → under-count) needs live facts the book can't see, so
    it stays the job of `ops/inventory-eval.py` / `reconcile_inventory`; here `live={}` asserts none.
    `external_refs` carry the `custody:storedOn` targets — a storage record legitimately points at the
    ARCHIVED book (content, not inventory), which would otherwise read as a dangling edge."""
    from content.storage import STORED_ON                  # noqa: PLC0415 — closed-vocab predicate constant
    from physical.census import census                     # noqa: PLC0415 — Eval 2's checker, single source

    records = [(folder, y) for folder, ys in folders.items() for y in ys]
    external = sorted({e.get("yobj") for _f, y in records for e in (y.get("graph") or [])
                       if e.get("predicate") == STORED_ON and e.get("yobj")})
    report = census(records, {}, key_for=lambda _f, _y: None, external_refs=external)
    return report.as_panel_census()


def _fleet_rollup(folders: dict) -> dict:
    """The SLIM per-app fleet the panel carries — derived from the custodian's attribution records
    (`applications`/`book_registrations`/`services`/`app_runtimes`) + the prober's `service_health` records.
    `physical.app_fleet.fleet` already does the whole job — worst-wins health per app + fleet-wide, orphan
    services (no `commissioned_by`), unattributed books (an app_id no application record backs) — so this
    MUST NOT recompute any of it; it only keeps the subset operator-status renders (a full fleet dict is large
    + churny in the panel JSON). `orphan_services` / `unattributed_books` stay identifying strings
    (provider_ref / book label) so the panel diff is stable.

    NOTE — the observability folders (`applications`/`book_registrations`/`app_runtime`/`service_health`) are
    in the inventory's NON_INFRA_TOP set, so they are DELIBERATELY absent from `assets_by_folder()` (which
    feeds the seven-folder census). `derive_panel_input` therefore reads them via their dedicated list methods
    and stitches them into `folders` under these keys before calling us; a folder never populated (no prober,
    no apps) is simply an empty list here, never a KeyError."""
    from physical.app_fleet import fleet as _fleet         # noqa: PLC0415 — single source of the rollup

    fl = _fleet(applications=folders.get(APPLICATIONS, []),
                book_registrations=folders.get(BOOK_REGISTRATIONS, []),
                services=folders.get(SERVICES, []),
                app_runtimes=folders.get(APP_RUNTIMES, []),
                health=folders.get(SERVICE_HEALTH, []))
    return {
        "health": fl["health"],
        "orphan_services": [s.get("provider_ref") or s.get("name") or s.get("uuid")
                            for s in fl["orphan_services"]],
        "unattributed_books": [r.get("book_uuid") or r.get("name") or r.get("uuid")
                               for r in fl["unattributed_books"]],
        "apps": {aid: {"health": fp["health"], "services": len(fp["services"])}
                 for aid, fp in fl["apps"].items()},
    }


def derive_panel_input(inventory: Any, *, base: Optional[dict] = None) -> dict:
    """The operator-status `inventory.json` derived from the BOOK's actual contents — every catalogued
    record, no fixed list. `base` carries through the non-inventory fields (books/nodes/outbox_pending/chain
    notes) the book doesn't hold. Returns the dict to hand `operator-status.py --inventory`."""
    inventory._ensure_current()                       # load the full anchored book (resume / on-chain root)
    by_folder = inventory.assets_by_folder()
    folders = {f: [inventory.get_asset(stem) for stem in stems] for f, stems in by_folder.items()}

    out = dict(base or {})                            # books / nodes / outbox_pending / chain notes pass through
    # the {folders, census} contract operator-status.build_infrastructure expects (skill A2/A3): folders +
    # a `physical.census` verdict, so the panel RENDERS the verdict without recomputing it. The census sees
    # ONLY the seven-folder taxonomy — the observability folders (below) are deliberately outside it, so they
    # must NOT be folded into `folders` here or they'd read as misfiled/dangling.
    out["infrastructure"] = {"folders": folders, "census": _book_census(folders)}
    out["services"] = folders.get(SERVICES, [])       # service yObjs (liveness probed by the panel)
    out["media"] = folders.get(STORAGE, [])           # storage yObjs -> preservation_alerts
    out["credentials"] = folders.get(CREDENTIALS, [])  # credential yObjs -> key-custody alerts
    # Stage-3 observability: the prober files per-service liveness into `service_health/`; the fleet is the
    # per-app rollup of it (worst-wins health, orphans, unattributed books). These four folders live OUTSIDE
    # the census taxonomy (NON_INFRA_TOP), so assets_by_folder() never returns them — read each via its
    # dedicated list method. Best-effort: a book/placement lacking a method contributes []; a panel built
    # WITHOUT the prober / any apps just carries empty rows (never a KeyError).
    obs = {}
    # APPLICATIONS is fed from list_projects — it normalizes native project records (incl. installed apps,
    # kind=application) AND legacy application records, so fleet attribution keys on the owning project.
    for key, method in ((APPLICATIONS, "list_projects"), (BOOK_REGISTRATIONS, "list_book_registrations"),
                        (APP_RUNTIMES, "list_app_runtimes"), (SERVICE_HEALTH, "list_service_health")):
        fn = getattr(inventory, method, None)
        obs[key] = (fn() if callable(fn) else []) or []
    obs[SERVICES] = out["services"]                   # the fleet's attribution reads services from the census folder
    out["service_health"] = obs[SERVICE_HEALTH]
    out["fleet"] = _fleet_rollup(obs)

    principals = folders.get(PRINCIPALS, [])
    if principals and "principal" not in out:
        out["principal"] = principals[0].get("principal_id") or principals[0].get("name")
    addresses = folders.get(ADDRESSES, [])
    if addresses and "address" not in out:            # the operator's CONTROL address (else the first)
        ctrl = next((a for a in addresses if a.get("key_class") == "control"), addresses[0])
        out["address"] = ctrl.get("address") or ctrl.get("name")
    if "roles" not in out:                            # derive a light role hint from the service kinds present
        out["roles"] = sorted({s.get("service_kind") for s in out["services"] if s.get("service_kind")})
    return out


def _get_json(url: str, *, timeout: float = 3.0) -> Optional[dict]:  # pragma: no cover — live-HTTP scrape
    """A best-effort GET of a small JSON gauge (the index's `/metrics`/`/acl/status`/`/integrity/status`).
    Stdlib-only, never raises — the panel must render whether or not the index is up; a failed scrape simply
    leaves the section absent. Kept OUT of the pure derivation (I/O at the CLI edge, per the `base` contract)."""
    import urllib.request  # noqa: PLC0415
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 — operator-supplied index URL
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 — a gauge scrape is best-effort
        return None


def _index_gauges(index_url: str) -> dict:  # pragma: no cover — live-HTTP scrape
    """Scrape the index's observability gauges into the pass-through `base` keys operator-status reads
    (`index_metrics`/`acl_status`/`integrity_status`). Absent gauges are simply omitted — the panel's
    Index-load section tolerates any of them missing."""
    base = index_url.rstrip("/")
    out: dict = {}
    for key, path in (("index_metrics", "/metrics"), ("acl_status", "/acl/status"),
                      ("integrity_status", "/integrity/status")):
        got = _get_json(base + path)
        if got is not None:
            out[key] = got
    return out


def run(inventory: Any, *, base_path: Optional[str] = None, out_path: str,
        index_url: Optional[str] = None) -> dict:
    base = {}
    if base_path:
        try:
            base = json.load(open(base_path))
        except FileNotFoundError:
            base = {}
    if index_url:                                     # merge the live gauges into `base` (same pass-through)
        base.update(_index_gauges(index_url))
    panel = derive_panel_input(inventory, base=base)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(panel, f, indent=2, sort_keys=True)
    return panel


def main(argv: list) -> int:
    if len(argv) < 2:
        print("usage: build-panel.py OUT_inventory.json [BASE_inventory.json]", file=sys.stderr)
        return 2
    out_path = argv[1]
    base_path = argv[2] if len(argv) > 2 else out_path   # default: merge into the existing panel input
    inventory = _build_stack_from_env()
    index_url = os.environ.get("MNEM_INDEX_URL")         # best-effort observability gauges (opt-in via env)
    panel = run(inventory, base_path=base_path, out_path=out_path, index_url=index_url)
    folders = panel.get("infrastructure", {}).get("folders", {})
    n = sum(len(v) for v in folders.values())
    print(f"derived {n} inventory records into {out_path} "
          f"({', '.join(f'{k}:{len(v)}' for k, v in folders.items() if v)})")
    print("render with: ops/operator-status.py --name <name> --mode <mode> --rpc <ws> "
          f"--inventory {out_path} --out OPERATOR_STATUS.md")
    return 0


def _build_stack_from_env():  # pragma: no cover — live-chain wiring (read-only; no signing)
    """A READ-ONLY inventory book from env (no signer — deriving the panel never writes). Builds the stack
    the SAME way the founding/seed flow does, so it opens either mode:

      common  MNEM_RPC, MNEM_INVENTORY_CHANNEL, MNEM_MODE (local|cloud, default local), MNEM_INDEX_DB (opt).
      local   MNEM_CONTENT_KEY_HEX, MNEM_STORE_DIR (default ./store), MNEM_BOOK_REF (default INV).
      cloud   MNEM_CLOUD_STORE_REF (gs://bucket[/prefix]), MNEM_KEYRING_PATH (the per-book KeyRing json —
              keyring-secret.json), MNEM_BOOK_UUID (the inventory book's uuid, which MUST be mapped in that
              keyring), plus GOOGLE_CLOUD_PROJECT + ADC for GCS reads. Built exactly as founding does:
              `build_stack(default_config("cloud", …), chain_client=SubstrateInterface(url=rpc),
              keyring=KeyRing.load(…))` — so `operator-status.py --inventory` yields a book-derived panel
              (and accurate key-custody status) for a per-book-keyed cloud deployment."""
    import os

    from substrateinterface import SubstrateInterface  # noqa: PLC0415

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack

    rpc = os.environ["MNEM_RPC"]
    channel_id = int(os.environ["MNEM_INVENTORY_CHANNEL"])
    mode = os.environ.get("MNEM_MODE", "local")
    index_db = os.environ.get("MNEM_INDEX_DB", "./index.db")

    if mode == "cloud":
        from content.keyring import KeyRing  # noqa: PLC0415
        # cloud deployments key each book with its own key (a KeyRing), so the inventory book is opened by its
        # real bookUUID resolved through the ring — never a single MNEM_CONTENT_KEY_HEX.
        book_uuid = os.environ.get("MNEM_BOOK_UUID") or os.environ.get("MNEM_BOOK_REF", "inventory")
        cfg = default_config("cloud", cloud_store_ref=os.environ["MNEM_CLOUD_STORE_REF"],
                             index_db_path=index_db, inventory_channel_id=channel_id,
                             inventory_book_uuid=book_uuid)
        keyring = KeyRing.load(os.environ["MNEM_KEYRING_PATH"])
        stack = build_stack(cfg, chain_client=SubstrateInterface(url=rpc), keyring=keyring)
    else:
        key = bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"])
        cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./store"),
                             index_db_path=index_db, inventory_channel_id=channel_id,
                             inventory_book_uuid=os.environ.get("MNEM_BOOK_REF", "INV"))
        stack = build_stack(cfg, chain_client=SubstrateInterface(url=rpc), content_key=key)
    return stack.inventory


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
