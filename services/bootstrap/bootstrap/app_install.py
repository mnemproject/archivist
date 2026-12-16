"""Install an app INSTANCE — the custodian-side act that turns a forked code book into a live app on testnet
(docs/mnem-application-runtime.md). This is the second half of the creator flow: the operator forks the
bootstrap template + pushes code (Stack.fork_book / app_setup); the custodian then runs THIS to provision the
instance's data book, bind it to the SHARED index+media, persist the runtime config, and record the infra.

One tested orchestration, chain/book-side only (the Cloud Run deploy + the Cloudflare host map are returned as
a `deploy_plan` for the ops layer / the rebuilder — never run inline, so this stays testable over a chain
double):

  1. **data book** — the custodian creates the app's data book (custodian-creates rule) and seats the
     runtime_address as its ACTANT (the runtime writes it via its own key; §4 amplifier);
  2. **runtime config** — build the `app_runtime` (testnet env: this data book, running, public, host, and the
     endpoint pinned to the shared index+media) and FILE it into the custodian book (source of truth);
  3. **data gate** — bind the data book to the SHARED infra by publishing a `channel_config` to the channel's
     functional_metadata (index_endpoint/media_endpoint = the shared defaults), so the app — local or remote —
     resolves the same gate at startup with no content key and nothing hardcoded;
  4. **infra ledger** — record the app's runtime service `commissioned_by=<app_id>, shared=False` (the app's
     OWN infra; the media+index it binds to stay the platform's shared defaults) — so every service is
     attributed (`physical.infra`).

Reuse-first: an install binds to the shared index+media by default — it does NOT commission new shared infra.
Only when an app genuinely can't use them does the creator request its own (a `run_service` grant), still
filed with attribution."""
from __future__ import annotations

import logging
from typing import Any, Optional

_LOG = logging.getLogger(__name__)


def _ensure_local_type(inv: Any, type_name: str, define: Any, *, signer: Any, committed_at: str,
                       type_doc: Optional[dict] = None) -> None:
    """Register a book-local type on a write path. Pass `type_doc` (the constant this build ships) and it is
    REGISTER-OR-UPGRADE: `define` runs when the book holds no copy OR holds one at an OLDER `$version`, and
    is skipped when the book is current — or AHEAD of this build, which is never downgraded
    (`book_local_types.local_type_state`). Without `type_doc` it degrades to presence-only.

    Prefer passing it. If-absent-only means a book provisioned by an older build NEVER learns a new
    property, and `file_record`'s strict validation (`additionalProperties: False`, resolved against THAT
    book's own copy) then rejects the first record carrying it — the #411 `book_registration.origin_request`
    break, on every pre-existing ledger."""
    from content.book_local_types import (TYPE_AHEAD, TYPE_CURRENT, TYPE_MAJOR_MISMATCH,
                                           local_type_path, local_type_state)
    from content.navigate import NotInTree
    if type_doc is not None:
        # TYPE_MAJOR_MISMATCH joins CURRENT/AHEAD as hands-off: a MAJOR (non-additive) gap must not trigger
        # an auto-`define` here — that would strip properties the book's existing records validate against.
        if local_type_state(inv._tree, type_doc, key=inv.key) not in (
                TYPE_CURRENT, TYPE_AHEAD, TYPE_MAJOR_MISMATCH):
            define(signer=signer, committed_at=committed_at)
        return
    try:
        inv._tree.resolve(local_type_path(type_name))
    except NotInTree:
        define(signer=signer, committed_at=committed_at)


def commission_infra_for_app(stack: Any, *, app_id: str, service_kind: str, signer: Any, committed_at: str,
                             provision: Any = None, provider_ref: Optional[str] = None,
                             endpoint: Optional[str] = None, durability: str = "ephemeral",
                             ingress: str = "private", inventory: Any = None,
                             project: Optional[str] = None, region: Optional[str] = None,
                             **fields: Any) -> dict:
    """Provision EXTRA infra for an app + record it attributed to that app — the custodian's act when an app
    needs its own service beyond the shared defaults. The ask reaches here two ways:

      • STRUCTURED — a `run_service` / `publish_application` request the loop fulfils; or
      • NOVEL (correspondence) — the app files a plain-English `message` describing something the structured
        kinds don't cover; the custodian CONSIDERS it, calls this to provision, updates the app's inventory
        (the fleet picks it up automatically via `commissioned_by`), and answers on the message
        (`respond_to_request`, closing it).

    The new service is filed `commissioned_by=<app_id>` (attribution) + `durability` (default `ephemeral` —
    app compute the app can lose + rebuild; set `core`/`derived` only if it genuinely holds unique data, which
    then the durability audit must cover). `provision` (optional) is the real deploy; omit to record only.
    Returns the `cloudrun_service` yObj — the fleet view now shows it under this app."""
    from physical.commission import commission_cloudrun
    inv = inventory if inventory is not None else stack.inventory
    return commission_cloudrun(inv, service_kind=service_kind, signer=signer, committed_at=committed_at,
                               provision=provision, provider_ref=provider_ref, endpoint=endpoint,
                               ingress=ingress, commissioned_by=app_id, durability=durability,
                               project=project, region=region, **fields)


def _adopted_namespace_channel(stack: Any, channel_id: int) -> Optional[int]:
    """The namespace channel an EXISTING book sits under, read from the chain: its parent, when the chain marks that
    parent a namespace; else None (at the root, a pre-108 chain, or a client with no namespace surface). A read that
    fails is None too — it claims no placement — and is logged, never raised: the install itself does not depend on
    it, and an understated namespace is what NS5's sweep finds."""
    client = getattr(stack, "mnembook", None)
    if client is None or not all(hasattr(client, m) for m in ("supports_namespaces", "channel_parent", "is_namespace")):
        return None
    try:
        if not client.supports_namespaces():
            return None
        parent = client.channel_parent(int(channel_id))
        if parent is None or not client.is_namespace(int(parent)):
            return None
        return int(parent)
    except Exception as exc:  # noqa: BLE001 — a read that cannot be made claims nothing
        _LOG.warning("install_app: could not read where the adopted data book ch%s sits (%r); its namespace is not "
                     "recorded on this run", channel_id, exc)
        return None


def _namespace_path(inv: Any, channel: int) -> Optional[str]:
    """The ledger's path for a namespace channel (one active registration), for the result only; None if unknown."""
    try:
        held = [n for n in inv.list_namespace_registrations() if (n.get("status") or "active") == "active"
                and int(n.get("channel_id") or 0) == int(channel)]
    except Exception:  # noqa: BLE001 — the result's label only
        return None
    return str(held[0].get("path")) if len(held) == 1 else None


def install_app(stack: Any, *, app_id: str, runtime_address: str, code_book: dict, custodian: str,
                signer: Any, committed_at: str, shared_index_endpoint: str, shared_media_endpoint: str,
                owner: Optional[str] = None, trusted_publishers: Optional[list] = None,
                testnet_host: Optional[str] = None, data_book_purpose: str = "data",
                runtime_provider_ref: Optional[str] = None, ingress: str = "public",
                data_book: Optional[dict] = None, inventory: Any = None,
                content_store_ref: Optional[str] = None,
                store_service_account: Optional[str] = None,
                provision_store_grant: Any = None, namespace: Optional[str] = None,
                placement: Optional[dict] = None) -> dict:
    """Provision + wire + record a testnet app instance. `code_book` is the forked repo the runtime executes
    (`{book_uuid, channel_id, branch}`); `runtime_address` is the app's own actant identity (≠ owner);
    `custodian` creates the data book + signs. `shared_index_endpoint`/`shared_media_endpoint` are the
    platform's shared defaults the data book binds to. Returns a summary + a `deploy_plan` the ops layer /
    rebuilder acts on (build the code_book's root → gcloud run deploy → map `testnet_host`).

    `data_book` (optional `{book_uuid, channel_id}`): ADOPT an existing book as the app's data book instead of
    minting a new one. Two uses (gh#143): (a) point the app at a book the operator was already granted (rather
    than stranding it and minting a fresh one — the ch11/ch16 duplication); (b) SAFE RESUME after a timeout —
    pass the data book the interrupted run already created so a re-call continues instead of minting a second.

    PRECONDITION (docs/app-runtime-gaps.md gap 1): `runtime_address` must ALREADY be a scribe'd chain node —
    seating it as the data book's actant is a `node_added_to_channel_actant_set` call, and the chain rejects a
    non-scribe'd node (`InvalidNode`). Mint + scribe (a sudo/founding act) the runtime identity FIRST; this
    orchestration provisions + wires but does not scribe. A live run against a chain where the runtime is not a
    known node fails at `add_actant(runtime)` — expected until that setup step exists.

    TIER-1 STORE BINDING (content-plane-simplification §3/§4, item 3): pass `content_store_ref` (the
    deployment's ONE private bucket, `gs://<deployment>-content`) to bind the app to its OWN prefix of the
    shared store — `<content_store_ref>/<app_id>` — which the runtime uses as its direct store
    (`MNEM_CLOUD_STORE_REF`; the existing per-book prefixing then yields the `<app>/<book>/…` layout, one
    stable IAM prefix condition per app forever — adding a book never touches IAM). `store_service_account`
    names the long-lived, prefix-scoped SA the runtime runs as (default: the `mnem-app-<app_id>@…`
    convention, minted by `ops/provision-content-plane.sh grant`); `provision_store_grant(app_id, sa_email)`
    (optional) is the REAL IAM grant — injected like every commission `provision`, omit to record-only (the
    deploy_plan then carries the grant command for the ops layer).

    NAMESPACE (NS6, Q-A1/Q-A2): `namespace` is the one the request names (`/directory` for a person's personal
    project), resolved through `inventory`; `placement` FOLLOWS a sibling's placement instead (`create_app` passes
    its code book's, so the two books sit together, or are pending together — never a second lookup). The new data
    book is placed as a `volume`; with no namespace named, one the chain does not have yet, or a chain refusal, it
    is made unparented and recorded PENDING (the result's `namespace`, and `namespace_pending` on its registration).
    The project record carries `namespace_channel` ONLY from a placement that actually happened — it is filed first
    without one (books register project-first) and re-filed with the channel once the data book is in it — because
    D13's `namespace_is_projects_own` trusts that field."""
    from physical import system_namespaces as sysns
    from physical.app_registry import PROJECT_LOCAL_TYPE, build_project
    from physical.app_runtime import APP_RUNTIME_LOCAL_TYPE, build_app_runtime
    from physical.channel_config import (CHANNEL_CONFIG_LOCAL_TYPE, build_channel_config,
                                         publish_channel_config)
    from physical.commission import commission_cloudrun

    inv = inventory if inventory is not None else stack.inventory
    # the app's author (owner) is inherently a trusted publisher of its own code; default to that so a
    # single-operator app installs without a separate allow-list (still overridable / extendable).
    publishers = list(trusted_publishers) if trusted_publishers else ([owner] if owner else [])
    if not publishers:
        raise ValueError("install_app needs trusted_publishers (or an owner to default to) — a running "
                         "runtime requires a supply-chain allow-list (docs §7)")

    # 0 · REGISTER THE PROJECT FIRST (bootstrap) — the owning entity every book/service is attributed to.
    #     An installed application is a FIRST-CLASS PROJECT of kind="application" (the same structure as an
    #     exploratory project — reads normalize the legacy `application` record via list_projects). Books are
    #     created UNDER it; nothing is orphaned.
    _ensure_local_type(inv, "project", inv.define_project_type, signer=signer, committed_at=committed_at,
                       type_doc=PROJECT_LOCAL_TYPE)
    inv.file_project(build_project(app_id, app_id, kind="application", owner=owner),
                     signer=signer, committed_at=committed_at)

    # 1 · the app's DATA book — ADOPT an existing one if given (resume / reuse a granted book), else
    #     `provision_book` (THE book-creation primitive) creates it UNDER the app: channel + uuid + its OWN
    #     minted key (the custodian holds it — injected into the deployed runtime's keyring, never delivered
    #     to a principal; the runtime has no principal book) + the custodian's creator seat + the runtime's
    #     writer seat, all in one uniform call. The adopt path re-asserts registration + seats (idempotent).
    adopted_ns: Optional[int] = None
    if data_book:
        data_ch, data_book = data_book["channel_id"], data_book["book_uuid"]
        # A RE-RUN that adopts the data book must not UNDERSTATE where it sits: step 0 just re-filed the project
        # WITHOUT `namespace_channel` (books register project-first), and this branch used to stop there — so a
        # resumed install of an app whose data book IS in a namespace dropped the project's namespace (and the
        # book's own) from the ledger. The CHAIN says whether the adopted book sits under a namespace; only then
        # do the registration and the project name it (D13's `namespace_is_projects_own` trusts the project's
        # field, so it comes from the chain, never from the caller). A read that cannot be made claims nothing.
        adopted_ns = _adopted_namespace_channel(stack, data_ch)
        # O17 R3: the re-registration carries the book's archive state (`lifecycle` + `history`) from the
        # registration it already has, as `project_flow`'s re-placement does — a resumed install never
        # un-archives a book. Read from the ledger `register_book` files into (its default, `stack.inventory`).
        prior = next((r for r in stack.inventory.list_book_registrations()
                      if r.get("book_uuid") == data_book and (r.get("status") or "active") == "active"), None) or {}
        stack.register_book(data_book, data_ch, app_id, signer=signer, committed_at=committed_at,
                            purpose=data_book_purpose, lifecycle=prior.get("lifecycle"),
                            history=prior.get("history"),
                            **({"namespace_channel": adopted_ns, "role": "volume"} if adopted_ns is not None else {}))
        stack.add_actant(data_ch, runtime_address, signer=signer)
        stack.add_actant(data_ch, custodian, signer=signer)
        if adopted_ns is not None:
            inv.file_project(build_project(app_id, app_id, kind="application", owner=owner,
                                           namespace_channel=adopted_ns),
                             signer=signer, committed_at=committed_at)
    else:
        # the registration goes into the SAME ledger the project was just filed in (`inv`), which is also the
        # ledger the namespace resolves through
        data_ch, data_book, _key = stack.provision_book(
            custodian, signer=signer, committed_at=committed_at, writers=[runtime_address],
            app_id=app_id, purpose=data_book_purpose, inventory=inv, ledger=inv, role="volume",
            **({"placement": placement} if placement is not None else {"namespace": namespace or sysns.UNNAMED}))
        placed = stack.placement_of(data_book) if hasattr(stack, "placement_of") else None
        if placed and placed.get("placement") == sysns.PLACED:
            # the data book IS in the namespace now: only now does the project record name it as its own
            inv.file_project(build_project(app_id, app_id, kind="application", owner=owner,
                                           namespace_channel=int(placed["namespace_channel"])),
                             signer=signer, committed_at=committed_at)

    # 1b · the TIER-1 STORE BINDING (§3): the app's own prefix of the shared content bucket + the
    #      prefix-scoped SA — recorded in the runtime config; the IAM grant itself is the injected
    #      provision (or the deploy_plan's grant step when running record-only).
    store = None
    if content_store_ref:
        # record ONLY a real SA email — a half-formed placeholder filed on-chain is indistinguishable
        # from a real one to any consumer (and would ride --service-account verbatim). Without one,
        # the record carries just the prefix ref and the deploy plan's grant step mints the SA ('-').
        store = {"ref": f"{content_store_ref.rstrip('/')}/{app_id}"}
        if store_service_account:
            store["service_account"] = store_service_account
        if provision_store_grant is not None:
            provision_store_grant(app_id, store_service_account or "-")

    # 2 · the runtime CONFIG — testnet env bound to this data book + the shared data gate; filed as truth
    endpoint = {"index": shared_index_endpoint, "media": shared_media_endpoint}
    testnet_env: dict = {
        "data_books": [{"book_uuid": data_book, "channel_id": data_ch, "purpose": data_book_purpose}],
        "status": "running", "ingress": ingress, "host": testnet_host, "endpoint": endpoint}
    if store:
        testnet_env["store"] = store
    cfg = build_app_runtime(
        app_id, runtime_address, code_book, owner=owner, trusted_publishers=publishers,
        environments={"testnet": testnet_env})
    _ensure_local_type(inv, "app_runtime", inv.define_app_runtime_type, signer=signer,
                       committed_at=committed_at, type_doc=APP_RUNTIME_LOCAL_TYPE)
    runtime_kuri, runtime_path = inv.file_app_runtime(cfg, signer=signer, committed_at=committed_at)

    # 3 · the DATA GATE — publish channel_config to the data channel's functional_metadata, pinned to shared
    cc = build_channel_config(data_book, data_ch, protected_main=True,
                              index_endpoint=shared_index_endpoint, media_endpoint=shared_media_endpoint)
    _ensure_local_type(inv, "channel_config", inv.define_channel_config_type,
                       signer=signer, committed_at=committed_at, type_doc=CHANNEL_CONFIG_LOCAL_TYPE)
    inv.file_channel_config(cc, signer=signer, committed_at=committed_at)
    config_kuri = publish_channel_config(stack.mnembook, stack.make_store(data_book), data_ch, cc, signer=signer)

    # 4 · the INFRA LEDGER — record the app's runtime service, attributed to the app (shared=False); it BINDS
    #     the shared media+index (they stay the platform's shared defaults, not re-commissioned here)
    svc = commission_cloudrun(
        inv, service_kind="worker", signer=signer, committed_at=committed_at,
        provider_ref=runtime_provider_ref or f"{app_id}-testnet", endpoint=testnet_host,
        state_book=data_book, owner=owner, ingress=ingress,
        commissioned_by=app_id, shared=False)

    from physical.app_registry import app_uuid as _app_uuid
    placement = stack.placement_of(data_book) if hasattr(stack, "placement_of") else None
    if placement is None and adopted_ns is not None:
        placement = sysns.placed(_namespace_path(inv, adopted_ns), adopted_ns)
    return {
        "app_id": app_id, "app_uuid": _app_uuid(app_id),
        "data_book": data_book, "data_channel": data_ch,
        **({"namespace": placement} if placement is not None else {}),
        "app_runtime_uuid": cfg["uuid"], "app_runtime_path": runtime_path,
        "channel_config_kuri": config_kuri,
        "runtime_service_ref": svc["provider_ref"],
        "binds_shared": {"index": shared_index_endpoint, "media": shared_media_endpoint},
        "store": store,
        "deploy_plan": {
            "env": "testnet", "code_book": code_book, "host": testnet_host,
            "build_from": "code_book.root", "gcloud": f"gcloud run deploy {app_id}-testnet",
            "map_host": testnet_host,
            # tier-1 store steps (§3): the IAM grant + the runtime's direct-store env — the ops layer
            # runs the grant (idempotent; '-' mints the conventional mnem-app-<app>@ SA and echoes
            # its real email) and deploys with the prefix-scoped SA as workload identity
            **({"store_grant": f"ops/provision-content-plane.sh <PROJECT> <DEPLOYMENT> <REGION> "
                               f"grant {app_id} {store.get('service_account', '-')}",
                "store_env": {"MNEM_CLOUD_STORE_REF": store["ref"]},
                **({"service_account": store["service_account"]}
                   if store.get("service_account") else {})} if store else {})},
    }
