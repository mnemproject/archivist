"""create_app — the whole app-creator + installer flow as ONE orchestration (the "functioning application
creator" the operator/custodian runs). It composes the pieces built separately:

  1. RESOLVE the fork source — the custodian's default `bootstrap_template` (or explicit coords);
  2. FORK it into a fresh CODE book (Stack.fork_book — byte-identical seed under a new identity);
  3. INSTALL an instance over that code book (bootstrap.app_install.install_app — data book, runtime config,
     bind to the SHARED index+media, record the infra attributed to the app).

The operator drives create (steps 1–2 are theirs: their code book, their push); the custodian drives install
(step 3 — provisioning + the data gate). Tonight, on a single-operator deployment, one signer wears both
hats, so this runs as one command; on a two-party deployment the operator files a create_book request and the
custodian runs install_app. The Cloud Run deploy + host map are returned as a `deploy_plan` (never inline),
so this is testable over a chain double and honest about the ops boundary."""
from __future__ import annotations

from typing import Any, Optional


def resolve_fork_source(stack: Any, *, template_id: Optional[str] = None,
                        source_book_uuid: Optional[str] = None,
                        source_channel_id: Optional[int] = None, inventory: Any = None) -> tuple:
    """Determine the (book_uuid, channel_id) to fork. Explicit `source_book_uuid`+`source_channel_id` win;
    else resolve `template_id` — against the filed bootstrap_template records first, then, if it is a
    uuid, against the chain's own book→channel map — else the custodian's default. Raises if nothing
    resolves (the caller must name a template or a source — never guess)."""
    if source_book_uuid and source_channel_id is not None:
        return source_book_uuid, source_channel_id
    from physical.bootstrap_template import resolve_default_template
    inv = inventory if inventory is not None else stack.inventory
    templates = inv.list_bootstrap_templates()
    if template_id:
        for t in templates:
            if t["template_id"] == template_id and t.get("status", "active") == "active":
                return t["source_book_uuid"], t["source_channel_id"]
        # A BOOK UUID names a fork source. A requester who wants to start from a book they can see has
        # its uuid and no way to learn the custodian's registered template names — the templates live in
        # the CUSTODIAN's inventory — so naming the book here is the reasonable thing to do, and
        # refusing it taught them nothing except that something was "not filed" (live: project
        # `mdl-store` against the starter codebook, 2026-09-11). The capability was there the whole
        # time; only the field was wrong.
        #
        # This is RESOLUTION, not a guess: `BookUuidToChannel` is the on-chain map, an O(1) keyed read.
        # A uuid that names no book still raises. And a registered template always wins — the loop above
        # runs first — so a custodian who ever registers a uuid-shaped template_id keeps their meaning.
        book, channel = _fork_source_from_book_uuid(stack, template_id)
        if book:
            return book, channel
        raise ValueError(
            f"no active bootstrap_template {template_id!r} filed, and it is not a book uuid this chain "
            f"knows. Name a template the custodian has registered, or give the book to fork as "
            f"source_book_uuid.")
    principal = _custodian_principal(inv)
    coords = resolve_default_template(principal, templates)
    if not coords:
        raise ValueError("no default bootstrap_template configured — name a template_id or a source book")
    return coords


_UUID = __import__("re").compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", __import__("re").I)


def _fork_source_from_book_uuid(stack: Any, value: str) -> tuple:
    """`(book_uuid, channel_id)` when `value` is a uuid naming a book this chain has bound — else
    `(None, None)`. The channel comes from `BookUuidToChannel`, the same map the index's routing guard
    reads, so nothing here is inferred from a naming convention."""
    if not _UUID.match(str(value or "")):
        return None, None
    try:
        channel = stack.mnembook.channel_for_book(str(value))
    except Exception:  # noqa: BLE001 — an unreachable chain is "cannot resolve", not "not a book"
        return None, None
    return (str(value), int(channel)) if channel else (None, None)


def _custodian_principal(inv: Any) -> dict:
    """The custodian's own principal record from its book (for the default_bootstrap_template pointer).
    Returns {} if none is filed (resolve_default_template then yields None)."""
    try:
        principals = inv.list_principals() if hasattr(inv, "list_principals") else []
    except Exception:   # noqa: BLE001
        principals = []
    return principals[0] if principals else {}


def create_app(stack: Any, *, app_id: str, runtime_address: str, custodian: str, signer: Any,
               committed_at: str, shared_index_endpoint: str, shared_media_endpoint: str,
               project_path: str, owner: Optional[str] = None, trusted_publishers: Optional[list] = None,
               template_id: Optional[str] = None, source_book_uuid: Optional[str] = None,
               source_channel_id: Optional[int] = None, testnet_host: Optional[str] = None,
               data_book_purpose: str = "data", data_book: Optional[dict] = None,
               inventory: Any = None, content_store_ref: Optional[str] = None,
               store_service_account: Optional[str] = None,
               provision_store_grant: Any = None, namespace: Optional[str] = None) -> dict:
    """Fork the resolved template into a code book, then install a testnet instance over it. Returns the
    install summary PLUS `code_book` (the forked repo the operator pushes to) and `forked_from`. `data_book`
    (optional `{book_uuid, channel_id}`) adopts an existing book as the data book instead of minting one
    (reuse a granted book / resume a timed-out run — gh#143), passed through to `install_app`.
    `content_store_ref`/`store_service_account`/`provision_store_grant` (content-plane-simplification §3)
    pass through to `install_app`'s tier-1 store binding — the standard creation flow binds the app to its
    own prefix of the shared bucket, not just the endpoint pair.

    `namespace` (NS6, Q-A1/Q-A2): the namespace the request names (`/directory` for a person's personal project).
    With none named both books are PENDING with no namespace named — never inherited from the template. The data
    book FOLLOWS the code book's placement (`placement=`): placed beside it, or pending with it, never looked up a
    second time — so the data book can never land where the code book was refused. Whatever is pending is made
    unparented and recorded on the result (`code_namespace` / `namespace`) and each book's registration."""
    from physical import system_namespaces as sysns

    from .app_install import install_app

    src_book, src_ch = resolve_fork_source(
        stack, template_id=template_id, source_book_uuid=source_book_uuid,
        source_channel_id=source_channel_id, inventory=inventory)

    # FORK → the app's own code book, via provision_book (THE book-creation primitive): channel + uuid + its
    # OWN minted key + the custodian's creator seat + the OWNER's writer seat (the operator pushes code) +
    # the template's content re-sealed under the new key — one uniform call, same as every other book kind.
    code_ch, code_book, _code_key = stack.provision_book(
        custodian, signer=signer, committed_at=committed_at,
        writers=[owner] if (owner and owner != custodian) else (),
        source_book_uuid=src_book, source_channel_id=src_ch,
        namespace=namespace or sysns.UNNAMED, ledger=inventory)
    code_placement = stack.placement_of(code_book) if hasattr(stack, "placement_of") else None
    placed = bool(code_placement and code_placement.get("placement") == sysns.PLACED)
    root = stack._book(code_book, code_ch).root_kuri
    code_ref = {"book_uuid": code_book, "channel_id": code_ch, "branch": "main"}

    # INSTALL → data book + runtime config + shared-infra data gate + infra record. install_app REGISTERS
    # the application FIRST (register-app-first), so it must run before we attribute the code book below —
    # register_book now rejects an app_id with no active `application` record.
    out = install_app(
        stack, app_id=app_id, runtime_address=runtime_address, code_book=code_ref, custodian=custodian,
        signer=signer, committed_at=committed_at, shared_index_endpoint=shared_index_endpoint,
        shared_media_endpoint=shared_media_endpoint, owner=owner, trusted_publishers=trusted_publishers,
        testnet_host=testnet_host, data_book_purpose=data_book_purpose, data_book=data_book,
        inventory=inventory, content_store_ref=content_store_ref,
        store_service_account=store_service_account, provision_store_grant=provision_store_grant,
        **({"placement": code_placement} if code_placement is not None else {"namespace": namespace}))
    # the code book belongs to the app too (the app is now registered by install_app) — with where it sits: its
    # namespace and role, or the namespace it is still waiting for
    ns_kw: dict = {}
    if placed:
        ns_kw = {"namespace_channel": code_placement["namespace_channel"], "role": "repo"}
    elif sysns.pending_marker(code_placement):
        ns_kw = {"namespace_pending": sysns.pending_marker(code_placement)}
    stack.register_book(code_book, code_ch, app_id, signer=signer, committed_at=committed_at,
                        purpose="code", inventory=inventory, **ns_kw)
    out["code_book"] = code_ref
    if code_placement is not None:
        out["code_namespace"] = code_placement
    out["forked_from"] = {"book_uuid": src_book, "channel_id": src_ch, "root_kuri": root}
    return out
