"""Custodian setup: stand up the DEFAULT bootstrap template — the one-time act that makes new-app-by-forking
work (docs/mnem-application-runtime.md; the app-creator forks this when a new app names no source).

`setup_bootstrap_template` ties the two halves together as ONE tested orchestration:
  1. `Stack.create_template_app` — create + seed the custodian-owned template book (schema-first: book-local
     data-model yTypes + development skills + an optional app card), anchored once;
  2. record it as a forkable template in the custodian's inventory/principal book
     (`PrincipalBook.file_bootstrap_template`, defining the book-local type first if needed).

It does NOT set `default_bootstrap_template` on the custodian principal — that is a re-CO-SIGN of the
principal claim (a human key act, like adding an address), so the function RETURNS the `template_id` to name
as the default and leaves the signing to the operator (mirrors how `bootstrap_inventory` stops short of the
chain-provisioning key acts). Idempotent by construction: create_template_app supersedes the seed and
`file_bootstrap_template`'s uuid is deterministic on `template_id`, so re-running repoints rather than
duplicates."""
from __future__ import annotations

from typing import Any, Optional


def setup_bootstrap_template(stack: Any, *, template_id: str, display_name: str, configurator: str,
                             signer: Any, committed_at: str, data_model_types: Any = (), skills: Any = (),
                             app_card: Optional[dict] = None, key: "bytes | None" = None,
                             status: str = "active", inventory: Any = None,
                             define_type: bool = True, namespace: Optional[str] = None) -> dict:
    """Create + seed the template book, then record it as a forkable template in `inventory` (defaults to
    `stack.inventory` — the custodian's principal book). `configurator` owns the template (seated to seed +
    anchor). `data_model_types` / `skills` / `app_card` are the seed (see `create_template_app`). Returns a
    summary `{channel_id, book_uuid, key, template_id, record_kuri, record_path, set_default}` — `set_default`
    is the `template_id` the operator must name as `default_bootstrap_template` on their principal (a re-co-sign,
    not done here). Pass `define_type=False` if the book-local `bootstrap_template` type is already defined.

    REQUIRES at least one seed item (a data-model type, a skill, or an app card). An all-empty seed anchors
    NOTHING (anchor_book no-ops on an empty tree → custodian_metadata stays None), producing a book that
    `create_app` then can't fork ("source book has no anchored root") — a confusing error far from the cause
    (gh#143). Fail fast here instead.

    `namespace` (NS6, Q-A1): the namespace the request names for the template, resolved through `inventory`; with
    none named (or none that exists yet) the template book is made unparented and recorded PENDING (the result's
    `namespace`) for NS5's sweep."""
    from physical.bootstrap_template import build_bootstrap_template

    if not (data_model_types or skills or app_card):
        raise ValueError("a bootstrap template needs at least one seed item (data_model_types / skills / "
                         "app_card) — an all-empty seed anchors nothing and is not forkable (gh#143)")
    inv = inventory if inventory is not None else stack.inventory
    ch, book_uuid, tkey = stack.create_template_app(
        configurator=configurator, signer=signer, committed_at=committed_at, key=key,
        data_model_types=data_model_types, skills=skills, app_card=app_card, namespace=namespace, ledger=inv)
    if define_type:
        inv.define_bootstrap_template_type(signer=signer, committed_at=committed_at)
    record = build_bootstrap_template(template_id, display_name, book_uuid, ch,
                                      status=status, created_at=committed_at)
    kuri, path = inv.file_bootstrap_template(record, signer=signer, committed_at=committed_at)
    out = {"channel_id": ch, "book_uuid": book_uuid, "key": tkey, "template_id": template_id,
           "record_kuri": kuri, "record_path": path, "set_default": template_id}
    placement = stack.placement_of(book_uuid) if hasattr(stack, "placement_of") else None
    if placement is not None:
        out["namespace"] = placement
    return out
