"""join_project — the custodian-run fulfilment of a `join_project` request: an operator JOINS a project
(docs/naming-and-taxonomy.md §2/§7/§8). The twin of `app_flow.create_app` on the membership side, and
HUMAN-gated exactly like `create_app`: the custodian runs it (ops/app.py::cmd_join), it is never in the
autoapprover allowlist. `new_project` CREATES a named project; `join_project` JOINS one (or gives the
operator their personal default).

Two shapes, decided by whether the request named a project:

  • EXISTING project (`project_id`/`project_uuid`) → JOIN it. Do NOT create anything. The requested `role`
    (a member of `content.whoami.WHOAMI_ROLES`) is honored, else a conservative `reviewer` default (the
    custodian can override — this op takes a `role` arg). NOTE `reviewer` is READ-side: it does not pass
    `create_book`'s membership gate (`physical.app_role.BOOK_CREATING_ROLES` — owner / editor / committer /
    code-editor / data-editor do), and the toolbox `join_project` tool's result says so when the filed role
    cannot create books.
  • NO project named → the operator's PERSONAL default project `op-<addr8>`. Create it via the standard
    recipe (`app_flow.create_app` — fork the custodian's default template + install a data book + register
    the project) IF it does not already exist (idempotent — a second join is a no-op create), then assign the
    operator as its `owner` (they own their personal project).

Both shapes end in `assign_operator_to_project` — the reusable three-step "give this operator a role on this
project": file the `app_role` policy record, append the project to the operator's `whoami`, and seat them on
the project's books at the tier the role's EXPANSION earns on each class (code and data alike — see step 3
there). That helper is factored to stand alone so the intake/seat flow (Part 3) reuses it verbatim.

Chain/book-side only (the personal-project create returns `create_app`'s `deploy_plan` for the ops layer —
never run inline), so this stays testable over a chain double, the same discipline as `app_flow`."""
from __future__ import annotations

import json
from typing import Any, Callable, Optional


# ---- personal-project identity + project/book resolution (pure helpers over the custodian ledger) -----

def personal_project_id(operator: str) -> str:
    """The deterministic personal-project id for an operator — `op-<first-8-of-ss58>`, lowercased (the
    "always ≥1 project" default when a join names none). Deterministic, so a re-join resolves the SAME
    project and never creates a second."""
    if not operator or not isinstance(operator, str):
        raise ValueError("personal_project_id requires an operator ss58 address")
    return ("op-" + operator[:8]).lower()


def _project_exists(inv: Any, project_id: str) -> bool:
    """True iff `project_id` is a registered project (native `project` OR legacy `application`) in the
    custodian's ledger — the idempotency check for the personal-default create."""
    from physical.app_registry import project_id_of
    return any(project_id_of(p) == project_id for p in inv.list_projects())


def _resolve_project_id(inv: Any, *, project_id: Optional[str], project_uuid: Optional[str]) -> Optional[str]:
    """The project_id a join names: the explicit `project_id`, else the project whose derived uuid matches
    `project_uuid` (trying both migration seeds). Returns None when neither is given (the personal-default
    signal). REJECTS an explicitly named project that resolves to no registered project — a `project_id`
    that is not in the ledger, or a `project_uuid` that maps to none — so a join is never seated onto a
    phantom project (before: a bare `project_id` was returned verbatim, so a typo'd/unknown id proceeded to
    file an `app_role` for a project that does not exist). The two selection paths are now symmetric."""
    if project_id:
        if not _project_exists(inv, project_id):
            raise ValueError(f"join_project: project_id {project_id!r} resolves to no registered project — "
                             f"name a registered project, or create it first")
        return project_id
    if not project_uuid:
        return None
    from physical.app_registry import project_id_of, project_uuid_candidates
    for p in inv.list_projects():
        pid = project_id_of(p)
        if pid and project_uuid in project_uuid_candidates(pid):
            return pid
    raise ValueError(f"join_project: project_uuid {project_uuid!r} resolves to no registered project — "
                     f"name the project_id, or register the project first")


def _find_project_book(inv: Any, project_id: str, *, purpose: str = "data") -> Optional[dict]:
    """The project's primary book of one PURPOSE — the active `book_registration` for `project_id` with the
    given `purpose`. Returns `{book_uuid, channel_id}` or None (a project with no book of that purpose yet).
    Uses the index the custodian already keeps (book_registration records), never a tree walk.

    Named for what it does: it has always been purpose-parameterised, and the old name `_find_data_book`
    said "data" while the join flow now asks it for the CODE book too."""
    from physical.app_registry import project_id_of, project_uuid
    # Per-project read (O(project)): this scopes to ONE known project_id, so read only that project's grouped
    # subfolder. The grouped dir is keyed by the record's `project_uuid`, which the builder derives as
    # `project_uuid(project_id)`. The `project_id_of == project_id` filter is now a harmless guard; purpose +
    # status still select the row.
    for reg in inv.list_book_registrations(project_uuid=project_uuid(project_id)):
        if project_id_of(reg) == project_id and reg.get("purpose") == purpose \
                and reg.get("status", "active") == "active":
            return {"book_uuid": reg["book_uuid"], "channel_id": int(reg["channel_id"])}
    return None


#: Nothing imports the old name today (checked repo-wide), but it was module-private-by-convention only and
#: an out-of-tree caller would break silently on a rename. Kept as a thin alias, not a second implementation.
_find_data_book = _find_project_book


#: WHICH TIER A ROLE EARNS ON A BOOK OF EACH PURPOSE — the (purpose → ordered (conferred role, tier)) table
#: the grant step reads. Ordered because the first match wins: an expansion holding `code-editor` earns
#: `writer` on the code book and the `code-viewer` row is not consulted. A purpose no row matches gets NO
#: grant at all, which is the correct answer for e.g. `deployer` (operational, not access).
_GRANT_TIERS: dict[str, tuple[tuple[str, str], ...]] = {
    "code": (("code-editor", "writer"), ("code-viewer", "reader")),
    "data": (("data-editor", "writer"), ("data-viewer", "reader")),
}


def _tier_for(purpose: str, effective: "set[str]") -> Optional[str]:
    """The tier `effective` (an `expand_roles` result) earns on a book of `purpose` — `writer`, `reader`, or
    None for no grant. PURE."""
    for conferred, tier in _GRANT_TIERS.get(purpose, ()):
        if conferred in effective:
            return tier
    return None


# ---- the reusable assignment (app_role + whoami + book grants) ------------------------------------------

def assign_operator_to_project(stack: Any, *, project_id: str, operator: str, role: str, custodian: str,
                               signer: Any, committed_at: str,
                               operator_principal_book: str, operator_principal_channel: int,
                               operator_book_key: Any = None, data_book: Optional[dict] = None,
                               inventory: Any = None,
                               seat_signer_for: Optional[Callable[[int], Any]] = None) -> dict:
    """Give `operator` the role `role` on `project_id` — the reusable three-step assignment shared by the
    join flow AND the intake/seat flow (Part 3). Standalone by design: pass the operator's principal-book
    coordinates (uuid + channel) and, if the deployment is per-book-keyed, its `operator_book_key`; a
    single-key deployment resolves the key from the stack (`operator_book_key=None`). All three steps are
    idempotent/supersede-in-place, so a re-run re-asserts the same membership rather than duplicating it.

      1. app_role — file the operator→role policy record into the custodian's inventory (the source of truth
         the custodian projects into the whoami and consults at request-routing time). Re-filing the same
         (project, operator) supersedes (a role edit).
      2. whoami — append `{project_id, roles:[role]}` to the operator's `/whoami.yobj` projects[], MIRRORING
         every existing entry (never re-file blank — the anti-orphaning rule of
         docs/migrations/whoami-applications-to-projects.md), and re-file it into the operator's principal
         book (supersede-in-place). Reuses the same read-current-leaf → rebuild-via-`content.whoami.
         build_whoami` mechanics as ops/refile-whoami.py / ops/file-whoami.py.
      3. book grants — seat the operator on BOTH of the project's purpose-classified books, at the tier the
         role's EXPANSION (`physical.app_role.expand_roles`) earns on each: `code-editor` ⇒ writer on the
         CODE book, else `code-viewer` ⇒ reader; `data-editor` ⇒ writer on the DATA book, else `data-viewer`
         ⇒ reader; no conferred role for a class ⇒ no grant on that class. Skipped cleanly for a purpose the
         project has no book of yet (a project may register one later; the assignment is still recorded).
         BEFORE: this hardcoded `writer` on the DATA book for every role, so a `committer` — whose whole
         power is the code book — was seated on the one book its role says nothing about, and on none of the
         one it does. A `reviewer` got a write seat.

    `role` must be a member of `content.whoami.WHOAMI_ROLES` (owner, editor, committer, code-editor,
    code-viewer, reviewer, deployer, data-editor, data-viewer).

    `seat_signer_for(channel_id) -> keypair | None` names THE KEY THAT SEATS, per channel. The pallet gates
    `node_added_to_channel_{actant,listener}_set` on the channel's CONFIGURATOR, and the custodian key is
    NOT that key on every deployment: an IMPORTED tenant's project books are configured by whatever key
    created them (mummai ch8/ch10 are configured by a session runtime key), so a seat signed by the
    custodian is refused `CallForbidden` — the live failure this argument exists to fix (mummai, project
    `example-project`, role `committer`, 2026-09-11). `None`, or a resolver returning None for a channel,
    falls back to `signer` — today's behaviour exactly, so every local/CLI caller is unchanged. It governs
    the ACL ADDS ONLY; the `app_role` and `whoami` content writes stay the custodian's own (`signer`), since
    those are writes to books the custodian configures. Returns a summary dict."""
    from content.whoami import WHOAMI_ROLES
    from physical.app_role import build_app_role, expand_roles

    from physical.app_role import APP_ROLE_LOCAL_TYPE

    from .app_install import _ensure_local_type

    inv = inventory if inventory is not None else stack.inventory
    if role not in WHOAMI_ROLES:
        raise ValueError(f"assign_operator_to_project role {role!r} not in the standard role set "
                         f"{sorted(WHOAMI_ROLES)}")

    # 1 · app_role — the operators→roles policy record (define the book-local type on first use, idempotent).
    _ensure_local_type(inv, "app_role", inv.define_app_role_type, signer=signer, committed_at=committed_at,
                       type_doc=APP_ROLE_LOCAL_TYPE)
    role_yobj = build_app_role(project_id, operator, [role], granted_at=committed_at, updated_at=committed_at)
    _role_kuri, role_path = inv.file_app_role(role_yobj, signer=signer, committed_at=committed_at)

    # 2 · whoami — append the project (mirroring the rest) + re-file into the operator's principal book.
    whoami_out = _append_project_to_whoami(
        stack, project_id=project_id, roles=[role], operator=operator,
        book_uuid=operator_principal_book, channel=operator_principal_channel,
        key=operator_book_key, signer=signer, committed_at=committed_at,
        namespace=_project_namespace_path(inv, project_id))

    # 3 · book grants — the tier the role's EXPANSION earns, on EACH of the project's classified books.
    effective = expand_roles([role])
    books: dict = {}
    grants: list = []
    for purpose in ("code", "data"):
        # the caller may hand the DATA book directly (the personal-default create knows the book it just
        # minted) — skip the registry re-read for it, resolve the other purpose from the ledger.
        book = data_book if (purpose == "data" and data_book is not None) \
            else _find_project_book(inv, project_id, purpose=purpose)
        books[purpose] = book
        tier = _tier_for(purpose, effective)
        if book is None or tier is None:
            continue
        channel_id = int(book["channel_id"])
        # THE KEY THAT SEATS is the channel's CONFIGURATOR's — resolved per channel by the caller's
        # resolver, falling back to `signer` when it names none (a founded deployment, where the custodian
        # IS the configurator of every book it made).
        content_signer = signer
        if seat_signer_for is not None:
            content_signer = seat_signer_for(channel_id) or signer
        # sudo_signer/addr_signer are only consumed if `operator` has no principal book yet (grant_on_book
        # would provision one) — a joining operator was already seated, so those paths are never taken.
        stack.grant_on_book(channel_id, operator, tier=tier, content_signer=content_signer,
                            sudo_signer=signer, addr_signer=signer,
                            principal_namespace="/directory")   # NS6: the operator is a person (Q-A1)
        grants.append({"purpose": purpose, "book_uuid": book.get("book_uuid"),
                       "channel_id": channel_id, "tier": tier})

    data_book = books["data"]
    return {"project_id": project_id, "operator": operator, "role": role,
            "app_role_path": role_path, "whoami": whoami_out,
            # `data_book` + `granted_write` keep their EXISTING meaning for existing readers
            # (ops/app.py's summary line): the data book, and whether a WRITE seat landed on it.
            "data_book": data_book, "granted_write": any(g["purpose"] == "data" and g["tier"] == "writer"
                                                         for g in grants),
            "code_book": books["code"], "grants": grants}


def _project_namespace_path(inv: Any, project_id: str) -> Optional[str]:
    """The namespace PATH project `project_id` lives in, from the ledger `inv` (its project record's
    `namespace_channel` → that namespace's registration), or None when none is recorded. None is "unknown" on a
    whoami (2.2.0), never "the root" — which is why a ledger that cannot answer the question also gives None
    rather than a guess."""
    from physical.app_registry import project_id_of
    if inv is None or not hasattr(inv, "list_namespace_registrations"):
        return None
    ns_ch = next((p.get("namespace_channel") for p in inv.list_projects()
                  if project_id_of(p) == project_id and p.get("status", "active") == "active"), None)
    if ns_ch is None:
        return None
    held = [n for n in inv.list_namespace_registrations() if n.get("channel_id") == ns_ch]
    return held[0].get("path") if len(held) == 1 else None


def _append_project_to_whoami(stack: Any, *, project_id: str, roles: "list | tuple", operator: str,
                              book_uuid: str, channel: int, key: Any, signer: Any,
                              committed_at: str, namespace: Optional[str] = None) -> dict:
    """Read the operator's current `/whoami.yobj`, append/replace this project's entry (mirroring every other
    entry — never drop a holding), rebuild it with `content.whoami.build_whoami`, and re-file it into the
    principal book (supersede-in-place, one anchor). Preserves the leaf's sealed/public mode and any
    deployment extras the builder does not model (e.g. `relay_token`) so a re-file never strands a remote
    operator. Raises if the operator has no whoami leaf yet (they must be seated first).

    `namespace` (whoami 2.2.0) is the path the project lives in, when the ledger records one; an entry already on
    the leaf keeps its own."""
    from content.whoami import WHOAMI_PATH, WHOAMI_YTYPE, build_whoami

    book = stack.conversation_book(book_uuid, channel, key=key) if key is not None \
        else stack.conversation_book(book_uuid, channel)
    # freshen a fresh-process opener to the latest anchored root before reading (the whoami was filed by a
    # different book instance; a brand-new opener starts empty until it loads the on-chain root).
    book._ensure_current()
    if not book.has_path(WHOAMI_PATH):
        raise ValueError(f"operator {operator} has no {WHOAMI_PATH} in principal book {book_uuid} — seat the "
                         f"operator (file their principal + whoami) before assigning them to a project")
    # The whoami is SEALED by the canonical builders; tolerate a public (plaintext) leaf too, and re-file in
    # whatever mode it was found so the operator's reader keeps working.
    was_public = False
    try:
        leaf = book.read_record(WHOAMI_PATH)
    except Exception:   # noqa: BLE001 — a public leaf can't be unsealed; read it plaintext
        leaf = json.loads(book.read_public(WHOAMI_PATH))
        was_public = True

    # Carry EVERY existing holding so a re-file never strands one (the anti-orphaning rule): both the
    # current `projects[]` AND any legacy `applications[]` a PRE-migration leaf still carries (whoami <2.0.0).
    # build_whoami only folds applications→projects when projects is EMPTY, so we fold them here (app_id →
    # project_id, deduped) before appending the new one — else the operator's pre-migration app roles vanish.
    existing = list(leaf.get("projects") or [])
    _seen = {p.get("project_id") for p in existing}
    for a in (leaf.get("applications") or []):
        if isinstance(a, dict) and a.get("app_id") and a["app_id"] not in _seen:
            existing.append({"project_id": a["app_id"], "roles": list(a.get("roles") or [])})
            _seen.add(a["app_id"])
    projects = [p for p in existing if p.get("project_id") != project_id]
    projects.append({"project_id": project_id, "roles": list(roles),
                     **({"namespace": namespace} if namespace else {})})

    new = build_whoami(
        leaf["operator_address"], leaf["enc_public_hex"],
        principal_book=leaf["principal_book"], custodian=leaf["custodian"],
        deployment=leaf["deployment"], projects=projects, updated_at=committed_at,
        seated_at=leaf.get("seated_at"), uuid=leaf.get("uuid"),
        name=leaf.get("name"), label=leaf.get("label"))
    # Preserve deployment extras build_whoami does not model (relay_token) — dropping it would strand a
    # remote operator's write path.
    for extra in ("relay_token",):
        val = (leaf.get("deployment") or {}).get(extra)
        if val and extra not in new["deployment"]:
            new["deployment"][extra] = val

    kuri, path = book.file_record(new, WHOAMI_PATH, signer=signer, ytype=WHOAMI_YTYPE,
                                  public=was_public, anchor=True, committed_at=committed_at)
    return {"path": path, "kuri": kuri, "projects": projects, "public": was_public}


# ---- the orchestration ----------------------------------------------------------------------------------

def join_project(stack: Any, *, operator: str, custodian: str, signer: Any, committed_at: str,
                 operator_principal_book: str, operator_principal_channel: int,
                 project_id: Optional[str] = None, project_uuid: Optional[str] = None,
                 role: Optional[str] = None, operator_book_key: Any = None,
                 shared_index_endpoint: Optional[str] = None, shared_media_endpoint: Optional[str] = None,
                 runtime_address: Optional[str] = None, testnet_host: Optional[str] = None,
                 template_id: Optional[str] = None, project_path: str = "./join-fork.json",
                 create_app_fn: Any = None, inventory: Any = None,
                 seat_signer_for: Optional[Callable[[int], Any]] = None) -> dict:
    """Fulfil a `join_project` request. When `project_id`/`project_uuid` name an EXISTING project → JOIN it
    (no create; `role` default `reviewer`). When NEITHER is given → the operator's PERSONAL default project
    `op-<addr8>`, created via the standard recipe (`create_app_fn`, default `app_flow.create_app`) if absent,
    then assigned to the operator as `owner`.

    The personal-create path needs the same inputs `ops/app.py::cmd_create` supplies — `runtime_address`,
    `shared_index_endpoint`, `shared_media_endpoint`, `testnet_host` (+ the custodian's default template, or
    `template_id`); it returns `create_app`'s summary (including the `deploy_plan`) under `created_project`.

    NS6 (Q-A2): the personal project goes under `/directory`, with the person's principal book — resolved through
    the same ledger `inv`. On a chain without `/directory` yet its books are made unparented and recorded PENDING
    (`create_result`'s `namespace` / `code_namespace`, and `namespace_pending` on their registrations).

    `seat_signer_for` is threaded straight to `assign_operator_to_project` — see there for why a channel's
    ACL adds may need a key that is NOT `signer` (an imported tenant's books are configured by another key).
    Returns a summary dict with the assignment result."""
    inv = inventory if inventory is not None else stack.inventory

    resolved_id = _resolve_project_id(inv, project_id=project_id, project_uuid=project_uuid)

    created_project: Optional[dict] = None
    data_book: Optional[dict] = None
    if resolved_id is not None:
        # EXISTING project — JOIN it, no create. Conservative default role.
        target_id = resolved_id
        assign_role = role or "reviewer"
    else:
        # PERSONAL default — the operator's own project; create it via the standard recipe if absent.
        target_id = personal_project_id(operator)
        assign_role = role or "owner"
        if not _project_exists(inv, target_id):
            # TODO(create-project-recipe): the personal-default create should graduate to
            # `bootstrap.project_flow.create_project` (a PROJECT with a flexible codebook_source), not the
            # APPLICATION recipe `app_flow.create_app` — a personal project needs no app_runtime/testnet wiring.
            if create_app_fn is None:
                from .app_flow import create_app as create_app_fn
            missing = [n for n, v in (("runtime_address", runtime_address),
                                      ("shared_index_endpoint", shared_index_endpoint),
                                      ("shared_media_endpoint", shared_media_endpoint),
                                      ("testnet_host", testnet_host)) if not v]
            if missing:
                raise ValueError(f"join_project personal-default create needs {missing} (the same inputs "
                                 f"cmd_create supplies) — the operator named no project so one must be created")
            # Thread the SAME ledger `inv` into the recipe — `create_app` files its project record + book
            # registrations against `inventory=`, defaulting to `stack.inventory` when omitted. In the
            # deployed hand that default addresses channel 0, so a personal-default create would hit the
            # very ChannelNotFound this change exists to kill (after minting the code book). The named-join
            # path already routes writes through `inv` via `assign_operator_to_project(inventory=inv)`.
            from physical.system_namespaces import DIRECTORY_NAMESPACE
            created_project = create_app_fn(
                stack, app_id=target_id, runtime_address=runtime_address, custodian=custodian,
                signer=signer, committed_at=committed_at, shared_index_endpoint=shared_index_endpoint,
                shared_media_endpoint=shared_media_endpoint, project_path=project_path, owner=operator,
                template_id=template_id, testnet_host=testnet_host, inventory=inv,
                namespace=DIRECTORY_NAMESPACE)
            # the just-created data book — hand it straight to the assignment (skip the registry re-read)
            if created_project.get("data_book"):
                data_book = {"book_uuid": created_project["data_book"],
                             "channel_id": int(created_project["data_channel"])}

    assignment = assign_operator_to_project(
        stack, project_id=target_id, operator=operator, role=assign_role, custodian=custodian,
        signer=signer, committed_at=committed_at, operator_principal_book=operator_principal_book,
        operator_principal_channel=operator_principal_channel, operator_book_key=operator_book_key,
        data_book=data_book, inventory=inv, seat_signer_for=seat_signer_for)

    return {"project_id": target_id, "operator": operator, "role": assign_role,
            "joined_existing": resolved_id is not None,
            "created_project": bool(created_project), "create_result": created_project,
            "assignment": assignment}


__all__ = ["join_project", "assign_operator_to_project", "personal_project_id"]
