"""Read tools — the custodian's DISCOVERY surface, and the first tools in this registry that write nothing.

Everything else here is a fulfilment hand: it signs, it mints, it grants. These tools only LOOK. That is a
contract, not an accident, and it is visible in the signatures: none of them touches `ctx.signer`, and none
declares a `keyring_path` / `deliver` / `deliver_response` parameter, so the mnem-cloud wrapper's injection
seams (`mnem_toolbox.app._with_deliver` and friends, which inject BY NAME into any tool whose signature
declares them) skip these tools entirely. A read tool that grew a deliverer would be a key-release path
wearing a listing's clothes.

CHAIN vs LEDGER — the distinction this module exists to keep honest (docs/join-discovery-design.md):

  * PROJECTS, BOOK REGISTRATIONS, ROLES, and MEMBER SEATS are LEDGER constructs. They live as yObjs in the
    custodian's ch1 inventory book (docs/naming-and-taxonomy.md §2/§7): `projects/`, `book_registrations/`,
    `app_roles/<subtree>/`, `members/<subtree>/`. The chain has never heard of a "project" — it knows
    channels and addresses. So `list_projects` / `list_books` / `list_project_roles` / `list_operator_seats`
    are ledger reads, and their answers are only as true as the ledger they are pointed at.
  * The ACTANT / LISTENER sets of a channel are CHAIN state — the on-chain ACL, the ground truth about who
    may write and who may read. `list_book_access` is the ONE tool here that asks the chain. When a role
    record and the chain disagree, the chain is what actually gates access: a role is an intention the
    custodian TRANSLATES into seats, and the translation can lag, fail, or have been revoked out of band.

Which is why the two are separate tools rather than one merged "who has access" view: merging them would
paper a ledger intention over a chain fact, and the whole point of a discovery surface is to let an operator
SEE the drift. Project-level membership, when a UI wants it, is a DERIVED VIEW — the union of the project's
books' on-chain sets, computed by joining `list_books` onto `list_book_access` — and is shown read-only.

A READ THAT LIES IS WORSE THAN A READ THAT REFUSES. These tools feed a CURATION surface: a custodian ticks
rows out of these listings and shares that subset with an operator, who then joins against the coordinates.
A listing that silently reports the wrong scope gets the wrong thing shared. So every ambiguity here is a
routed refusal rather than a plausible-looking list:

  * LEDGER COORDS ARE EXPLICIT AND FAIL CLOSED. Ledger tools take `inventory_book_uuid` +
    `inventory_channel` and open the book through the SHARED `governance._open_ledger_from_coords` — the
    same selection `create_project` and `join_project` use, imported rather than re-inlined so the tools
    cannot drift. The deployed custodian hand's `stack.inventory` addresses CHANNEL 0 (`build_live_stack`
    takes no inventory coords, `plan.default_config` leaves `inventory_channel_id` None, `build_stack`
    reads `inventory_channel_id or 0` as the unset sentinel) — the #405 gap that sank a live
    `create_project` (mnembyte 2026-07-27) and then a live `join_project` (2026-08-05). A read against
    channel 0 fails FAR less loudly than a write: it comes back EMPTY. So the fallback to `stack.inventory`
    is itself gated on that book naming a real channel — and it is the LAST resort, behind the estate's own
    configuration (`MNEM_INVENTORY_BOOK_UUID` / `MNEM_INVENTORY_CHANNEL`, `_ledger` → `open_estate_ledger`),
    because a deployed hand names its ledger there and nowhere else. Every ledger response is STAMPED with
    the `ledger` it actually read, so a caller can show the operator which of the three answered.
  * A SUPPLIED-BUT-EMPTY PROJECT KEY IS A REFUSAL, NOT A WIDER SCOPE. `project_uuid=""` or an explicit
    `project_id=None` under a project-scoped question must never silently return the custodian's whole
    estate — that is how another project's books end up on a curate checklist under the selected project's
    heading. The unfiltered listing is available, but only by naming it: `scope="all"`.
  * AN UNRESOLVABLE PROJECT IS A REFUSAL, NOT AN EMPTY LIST. "no books" and "no such project" are
    different answers; `join_flow._resolve_project_id` hardened exactly this way, and these reads are
    symmetric with it.
"""
from __future__ import annotations

from typing import Any, Optional

from ..registry import tool
from .audit import _audit_cfg
from .governance import _open_ledger_from_coords

# The "caller said nothing at all" sentinel. It exists because `None` is a THING a caller can send: the
# mnem-cloud wrapper dispatches JSON params, so a route that always includes `"project_uuid": null` is
# saying "I have no project", which under a project-scoped question is an error to surface, not a licence
# to list everything. Only an omitted parameter is silence.
_UNSET = object()

ROLE_SUBTREES = ("active", "revoked")       # app_roles/<subtree>/ — state lives in the PATH
SEAT_SUBTREES = ("active", "rotated")       # members/<subtree>/  — likewise (rotation is one-way)


def _raw(ctx: Any) -> Any:
    """The FULL bootstrap Stack behind the context — `ctx.stack.raw` when a LiveStack wrapper is injected,
    else `ctx.stack` itself (a caller may inject a bare Stack). Same unwrap every governance tool does."""
    return getattr(ctx.stack, "raw", ctx.stack)


def _principal_book_uuid(mnembook: Any, channel: int) -> str:
    """An address's principal BOOK uuid from its channel — the canonical `book_uuid(genesis, channel)`
    binding, with no lookup table to be stale against.

    Factored so there is ONE author for it. `governance._resolve_operator_principal` makes the same
    derivation for `join_project`, and this module's own docstring states the rule the two were about to
    break: a shared selection is imported rather than re-inlined so the tools cannot drift. They differ
    only in what they do when the pointer is unset — raise there, a named state here — which is the
    caller's decision and not part of the derivation."""
    from content.book_id import book_uuid as _canonical  # noqa: PLC0415 — pure, lazy
    return _canonical(mnembook.genesis_hash(), int(channel))


def _routed(kind: str, reason: str) -> dict:
    """A refusal in the shape every tool in this registry uses — a DECISION the caller can surface to the
    operator verbatim, never a raise. Reads refuse for the same reason writes do: a wrong answer delivered
    confidently is worse than no answer."""
    return {"tool": kind, "status": "routed", "reason": reason}


def _ledger_stamp(inv: Any, source: str, *, book_uuid: Optional[str] = None,
                  channel: Any = None) -> dict:
    """Which book actually answered — stamped onto every ledger response so A2/A3 (and an operator staring
    at an empty list) can tell WHERE the answer came from rather than assuming the intended ledger. Reads
    the book's own `book_uuid`/`channel_id` when it exposes them, falling back to the coords we opened with.

    `channel` is always an int (or None). The fallback branch takes the caller's RAW parameter, which
    `_open_ledger_from_coords` accepts as anything int-coercible — a JSON caller sending `"7"` would
    otherwise put a string into this field while the `channel_id` branch puts an int, making the response
    contract an int|str union over an input detail the caller cannot see. Coercion here is safe precisely
    because the value already passed that gate; the `except` covers only the stack-default branch, where
    the channel comes off the book rather than the (validated) params."""
    channel_id = getattr(inv, "channel_id", None)
    raw = channel_id if channel_id else channel
    try:
        resolved = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        resolved = None
    return {"book_uuid": getattr(inv, "book_uuid", None) or book_uuid,
            "channel": resolved, "source": source}


def _estate_coords(ctx: Any) -> tuple[str, str]:
    """The ESTATE's configured ledger coordinates — `(book_uuid, channel_id)` as strings, empty when the
    hand carries none.

    NOT A FOURTH RESOLUTION. It is `tools.audit._audit_cfg`, the one this package already uses to answer
    "where is this hand's inventory book" for the deploy / audit / infra-record arms: the caller's
    `ctx.config` when it carries the coords, else `MNEM_INVENTORY_BOOK_UUID` + `MNEM_INVENTORY_CHANNEL`
    off the env, merged PER FIELD. A deployed custodian revision carries both variables, which is precisely
    why the answer must not be re-derived here — a second reader is a second thing to forget to set, and
    the whole failure this exists to close is one arm of the package knowing the coords while another reads
    a book at channel 0 and reports what it found there as a fact about an operator."""
    cfg = _audit_cfg(ctx)
    return (str(getattr(cfg, "inventory_book_uuid", "") or ""),
            str(getattr(cfg, "inventory_channel_id", "") or ""))


def open_estate_ledger(stack: Any, ctx: Any) -> tuple[Any, Optional[str]]:
    """Open the ledger at the ESTATE's configured coords (`_estate_coords`) — `(inv|None, coord_error|None)`,
    with `(None, None)` meaning "this hand configures no inventory book", which is the CALLER's decision to
    act on, not this function's.

    Shared with the `governance` writers (`create_project`, `join_project`) so the deployed hand's
    configured ledger is found by ONE derivation whether a tool reads it or writes into it. A coord error —
    a configured book with no usable channel — comes back as the refusal `_open_ledger_from_coords` writes,
    wrapped so it names the two env variables: an operator reading it has to know which of them is wrong."""
    book, channel = _estate_coords(ctx)
    if not (book or channel):
        return None, None
    try:
        opened, coord_error = _open_ledger_from_coords(
            stack, inventory_book_uuid=book or None, inventory_channel=channel or None)
    except (KeyError, ValueError) as exc:
        return None, (f"the estate's configured ledger (MNEM_INVENTORY_BOOK_UUID={book!r}, "
                      f"MNEM_INVENTORY_CHANNEL={channel!r}) could not be opened: {exc!r}")
    if coord_error:
        return None, (f"the estate's configured ledger is unusable — {coord_error} "
                      f"(from MNEM_INVENTORY_BOOK_UUID / MNEM_INVENTORY_CHANNEL)")
    return opened, None


def _ledger(ctx: Any, kind: str, *, inventory_book_uuid: Optional[str],
            inventory_channel: Any) -> tuple[Any, Any, Optional[dict], Optional[dict]]:
    """Resolve `(stack, ledger, routed_or_None, ledger_stamp_or_None)` for a ledger read.

    Four outcomes, all fail-closed, in precedence order:
      * COORDS GIVEN — open the book through the shared `_open_ledger_from_coords` (half-given or
        channel<=0 coords are its refusal, verbatim). An open that RAISES is converted to a refusal too:
        `conversation_book` resolves the book's content key, and `key_for` raises `KeyError` for a book the
        deployment's keyring never recorded (the no-default-fallback hardening) — a real, reachable input
        error that must not leave this module as a traceback. A caller that named a book always WINS: the
        hand's own configuration is a default, never an override.
      * NO COORDS, ESTATE CONFIGURED — the hand's OWN inventory book, at the coords its revision carries
        (`open_estate_ledger` → `MNEM_INVENTORY_BOOK_UUID` / `MNEM_INVENTORY_CHANNEL`). This is the deployed
        custodian's real ledger, and reading it is the whole point: without this step a hand that IS
        configured still fell through to `stack.inventory` below, because `livestack.build_live_stack`
        passes `build_stack` no inventory coordinates at all.
      * NO COORDS, NO ESTATE — fall back to `stack.inventory`, but ONLY if that book names a real channel.
        The deployed hand's does not: it addresses channel 0, and reading channel 0 returns a confident
        EMPTY listing rather than an error. So an absent inventory, or one sitting on the unset sentinel,
        is a refusal that NAMES the missing configuration. A local/CLI stack built with real inventory
        coords passes this untouched, which is exactly the case the fallback exists for.

    The STAMP comes back WITH the ledger rather than being rebuilt per caller, because `source` is a fact
    only this function knows once there are three ways in: a caller-side `"coords" if book_uuid else
    "stack-default"` ternary would report the estate's book as the stack default — the answer credited to
    the one place it did not come from."""
    stack = _raw(ctx)
    try:
        opened, coord_error = _open_ledger_from_coords(
            stack, inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel)
    except (KeyError, ValueError) as exc:
        return stack, None, _routed(kind, f"could not open the ledger book {inventory_book_uuid!r} on "
                                          f"channel {inventory_channel!r}: {exc!r}"), None
    if coord_error:
        return stack, None, _routed(kind, coord_error), None
    if opened is not None:
        return stack, opened, None, _ledger_stamp(opened, "coords", book_uuid=inventory_book_uuid,
                                                  channel=inventory_channel)

    estate_book, estate_channel = _estate_coords(ctx)
    estate, estate_error = open_estate_ledger(stack, ctx)
    if estate_error:
        return stack, None, _routed(kind, f"{kind} was given no inventory_book_uuid/inventory_channel and "
                                          f"{estate_error}"), None
    if estate is not None:
        return stack, estate, None, _ledger_stamp(estate, "estate-config", book_uuid=estate_book,
                                                  channel=estate_channel)

    inv = getattr(stack, "inventory", None)
    if inv is None:
        return stack, None, _routed(kind, f"{kind} was given no inventory_book_uuid/inventory_channel, this "
                                          f"hand configures none (MNEM_INVENTORY_BOOK_UUID / "
                                          f"MNEM_INVENTORY_CHANNEL are unset), and this stack carries no "
                                          f"default inventory — name the ch1 ledger to read"), None
    channel = getattr(inv, "channel_id", None)
    if channel in (None, 0):
        return stack, None, _routed(
            kind, f"{kind} was given no inventory_book_uuid/inventory_channel, this hand configures none "
                  f"(MNEM_INVENTORY_BOOK_UUID / MNEM_INVENTORY_CHANNEL are unset), and this stack's "
                  f"default inventory addresses channel {channel!r} — the unset sentinel a deployed "
                  f"custodian hand produces (#405). Reading it would return a confident EMPTY listing, "
                  f"so: set those two on the hand, or name the ch1 ledger's coords explicitly"), None
    return stack, inv, None, _ledger_stamp(inv, "stack-default")


def _project_scope(kind: str, inv: Any, *, project_uuid: Any, project_id: Any,
                   scope: str) -> tuple[Optional[str], Optional[dict]]:
    """Resolve a project-scoped question to `(project_id | None-for-all, routed_or_None)`.

    The whole point is to distinguish THREE cases a single `if key:` test collapses into one:
      * `scope="all"`      → the deliberate custodian-wide listing (None). Naming a project alongside it is
        a contradiction, so it is refused rather than silently resolved one way;
      * NOTHING SUPPLIED   → refused. A project-scoped tool with no project is an under-specified question,
        and answering it with the whole estate is how another project's rows land under this project's
        heading on a curate checklist;
      * SUPPLIED BUT EMPTY (`""`, or an explicit `null` from a JSON caller) → refused, for the same reason
        and more loudly: the caller believed it had a project.

    A supplied key is then RESOLVED AND VALIDATED against the ledger's project registry — an id that names
    no registered project, or a uuid matching neither derived seed, is a refusal, never an empty listing.
    Symmetric with `bootstrap.join_flow._resolve_project_id`, which hardened the same way so a join could
    never be seated onto a phantom project.

    BOTH KEYS SUPPLIED: both are resolved and must AGREE. Letting the id quietly win is the same class of
    bug as the empty key widening scope — a console that serializes both fields off a project row can carry
    one stale from the previous selection, and the answer would then be proj-a's books under proj-b's
    heading on the curate checklist, with nothing anywhere saying so. Agreement is common and proceeds
    silently; disagreement is a contradictory ask, refused like `scope="all"` alongside a named project.
    """
    from physical.app_registry import project_id_of, project_uuid_candidates  # noqa: PLC0415 — pure, lazy

    if scope not in ("project", "all"):
        return None, _routed(kind, f"scope={scope!r} is not a scope — use 'project' (the default, with a "
                                   f"project_id/project_uuid) or 'all'")
    named = [n for n, v in (("project_id", project_id), ("project_uuid", project_uuid)) if v is not _UNSET]
    if scope == "all":
        if named:
            return None, _routed(kind, f"scope='all' asks for every project, but {' and '.join(named)} "
                                       f"names one — say which question you are asking")
        return None, None
    if not named:
        return None, _routed(kind, f"{kind} names no project — pass a project_id or project_uuid, or ask "
                                   f"for the custodian-wide listing explicitly with scope='all'")
    for name, value in (("project_id", project_id), ("project_uuid", project_uuid)):
        if value is not _UNSET and not value:
            return None, _routed(kind, f"{name}={value!r} was supplied but is empty — refusing rather than "
                                       f"widening to every project; pass a real id, or scope='all'")

    projects = list(inv.list_projects())
    from_id = from_uuid = None
    if project_id is not _UNSET:
        # An explicit id must EXIST. `join_flow._resolve_project_id` used to return a bare id verbatim, so a
        # typo filed a role against a project that was never registered; the same typo here would render an
        # empty checklist that reads as "this project has nothing", which is a different lie.
        if not any(project_id_of(p) == project_id for p in projects):
            return None, _routed(kind, f"project_id {project_id!r} resolves to no registered project in "
                                       f"this ledger — name a registered project, or create it first")
        from_id = project_id
    if project_uuid is not _UNSET:
        for p in projects:                   # uuid → id, over BOTH migration seeds
            candidate = project_id_of(p)
            if candidate and project_uuid in project_uuid_candidates(candidate):
                from_uuid = candidate
                break
        if from_uuid is None:
            return None, _routed(kind, f"project_uuid {project_uuid!r} resolves to no registered project "
                                       f"in this ledger — name the project_id, or register the project "
                                       f"first")
    if from_id and from_uuid and from_id != from_uuid:
        return None, _routed(kind, f"project_id {project_id!r} and project_uuid {project_uuid!r} name "
                                   f"DIFFERENT projects ({from_id!r} and {from_uuid!r}) — say which "
                                   f"question you are asking")
    return from_id or from_uuid, None


# ---- list_projects (the ledger's project registry) --------------------------------------


@tool("list_projects")
def list_projects(ctx: Any, *, inventory_book_uuid: Optional[str] = None,
                  inventory_channel: Any = None, include_legacy: bool = True) -> dict:
    """The projects registered in the custodian's LEDGER — the owning entities every book and every role
    hangs off (docs/naming-and-taxonomy.md §2/§7). A LEDGER read: a project is a yObj in the ch1 inventory
    book, not chain state; the chain knows only channels.

    `include_legacy` (default True) passes through to `PrincipalBook.list_projects`, which also reads the
    pre-rename `application/` folder and NORMALIZES those records (surfacing `project_id`/`project_uuid`
    from `app_id`/`uuid`), a native `project` winning over a legacy record for the same id. Pass False to
    see the native registry alone.

    `params`:
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER to read. Supply BOTH whenever the stack
                              may not carry inventory coords — ALWAYS true of the deployed custodian hand,
                              whose `stack.inventory` addresses channel 0 (#405). Half-given → routed  [optional]
      - `include_legacy`    : also read + normalize legacy `application` records (default True)        [optional]

    Emits `{"tool", "ledger", "projects": [{"project_id", "project_uuid", "display", "status",
    "namespace_channel"}]}` — `namespace_channel` is the namespace the project lives in (None: none recorded).

    `project_uuid` is read as `project_uuid` OR `uuid`, and that is not belt-and-braces: `build_project`
    stores the derived uuid under the yObj's own `uuid` field and files NO `project_uuid` key, while
    `normalize_project` (the legacy `application/` reader) SYNTHESIZES `project_uuid`. So reading only
    `project_uuid` returns None for every NATIVE project and a value for every legacy one — precisely
    backwards. `project_id` goes through `physical.app_registry.project_id_of` (native `project_id`, else
    legacy `app_id`). The remaining fields are `.get()`-tolerant: a discovery listing must survive a partial
    row rather than raise over one bad leaf.
    """
    from physical.app_registry import project_id_of  # noqa: PLC0415 — pure, lazy

    _stack, inv, routed, stamp = _ledger(ctx, "list_projects", inventory_book_uuid=inventory_book_uuid,
                                  inventory_channel=inventory_channel)
    if routed:
        return routed
    rows = list(inv.list_projects(include_legacy=include_legacy))
    return {"tool": "list_projects",
            "ledger": stamp,
            "projects": [{"project_id": project_id_of(p),
                          # `uuid` is where build_project puts it; `project_uuid` is the normalized legacy
                          # key. Both, in that order of preference — see the docstring.
                          "project_uuid": p.get("project_uuid") or p.get("uuid"),
                          "display": p.get("display_name") or p.get("display") or p.get("label"),
                          "status": p.get("status", "active"),
                          "namespace_channel": _ns_channel(p.get("namespace_channel"))}
                         for p in rows]}


# ---- list_books (the ledger's book_registration records) --------------------------------


@tool("list_books")
def list_books(ctx: Any, *, project_uuid: Any = _UNSET, project_id: Any = _UNSET,
               scope: str = "project", inventory_book_uuid: Optional[str] = None,
               inventory_channel: Any = None, namespace: Any = _UNSET, include_archived: bool = False) -> dict:
    """The books a project owns — the `book_registration` records in the LEDGER. Still a ledger read: a
    registration says which project a book BELONGS to, and says nothing about who may read or write it
    (that is `list_book_access`, on chain).

    Selection is EXPLICIT (see the module docstring): name a project with `project_id` or `project_uuid`,
    or ask for the custodian-wide listing with `scope="all"`. Supplying neither, or supplying an empty
    one, is a routed refusal — a project-scoped question answered with every project's books would put
    other projects' rows under this project's heading on a curate checklist.

    A named project is resolved to its project_id and VALIDATED against the ledger's registry first, so an
    unknown id/uuid is a refusal rather than an empty list. Its registrations are then read under BOTH
    derived uuids (`project_uuid_candidates`: the new `project:` seed and the legacy `application:` seed),
    merged and deduped by `book_uuid` — the same loop `find_registration_by_origin_request` runs. One
    candidate is not enough: `list_book_registrations(uuid)` reads the GROUPED directory
    `book_registrations/<aa>/<bb>/<project_uuid>/`, whose name is whichever seed was current when the
    registration was FILED, and its flat dual-read fallback only rescues old FLAT leaves — it does not
    reach a grouped dir filed under the other seed. So a pre-rename project's books are invisible to a
    single-candidate read.

    `params`:
      - `project_uuid` / `project_id`               : which project (exactly one question, see above)[optional]
      - `scope`                                     : `project` (default) or `all`                   [optional]
      - `namespace`                                 : a namespace PATH instead of a project — every ACTIVE
                                                      registration placed in it, INCLUDING books with no
                                                      project (D7, NS2b). Exclusive with a project and with
                                                      scope='all'; an unknown path is refused                [optional]
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER (see `list_projects`)           [optional]
      - `include_archived`                          : also list ARCHIVED books (O17 R3, O11). Default False:
                                                      an archived book is left out of every listing here,
                                                      as the room hides it behind its Archived tab; `get_book`
                                                      still answers for it                               [optional]

    Emits `{"tool", "ledger", "project_id", "scope", "include_archived",
            "books": [{"book_uuid", "channel_id" (int), "purpose", "status", "lifecycle", "project_id",
                       "namespace_channel", "role", "malformed"?}]}` (+ `"namespace"`, `"namespace_channel"` for a
    namespace question). `status` is the REGISTRATION's (active | retired | pooled); `lifecycle` is the book's
    archive state (active | archived, `physical.archive_lifecycle`). `project_id` is None for a book that sits in a namespace with no project.
    `channel_id` is coerced to int — it is the key every chain call (`list_book_access`, any ACL read)
    needs, and a registration filed by an older or hand-rolled path can carry it as a string. A row whose
    channel cannot be coerced is REPORTED with `channel_id: None` and `malformed: true` rather than raising
    over it: one bad leaf must not blank the whole listing, and the flag lets a curate UI disable the row
    instead of offering a book nobody can actually connect to.
    """
    _stack, inv, routed, stamp = _ledger(ctx, "list_books", inventory_book_uuid=inventory_book_uuid,
                                  inventory_channel=inventory_channel)
    if routed:
        return routed
    ns_answer: Optional[dict] = None
    if namespace is not _UNSET:
        # A NAMESPACE question (NS2b): the books placed in it, whether or not they belong to a project. It is
        # one question — naming a project or asking for everything beside it is a contradiction, refused.
        if project_id is not _UNSET or project_uuid is not _UNSET or scope == "all":
            return _routed("list_books", "a namespace and a project (or scope='all') are two different questions "
                                         "— ask one")
        held = [n for n in inv.list_namespace_registrations() if n.get("path") == namespace
                and n.get("status", "active") == "active"] if isinstance(namespace, str) and namespace else []
        if len(held) != 1 or _ns_channel(held[0].get("channel_id")) is None:
            return _routed("list_books", f"namespace {namespace!r} is not (uniquely) active in this ledger — "
                                         f"name an active namespace path")
        ns_ch = _ns_channel(held[0].get("channel_id"))
        pid = None
        rows = [r for r in inv.list_book_registrations() if r.get("status", "active") == "active"
                and _ns_channel(r.get("namespace_channel")) == ns_ch]
        ns_answer = {"namespace": namespace, "namespace_channel": ns_ch}
    else:
        pid, routed = _project_scope("list_books", inv, project_uuid=project_uuid,
                                     project_id=project_id, scope=scope)
        if routed:
            return routed

    if ns_answer is not None:
        pass
    elif pid is None:                        # scope="all" — the deliberate custodian-wide listing
        rows = list(inv.list_book_registrations())
    else:
        from physical.app_registry import project_uuid_candidates  # noqa: PLC0415 — pure, lazy

        rows, seen = [], set()
        for candidate in project_uuid_candidates(pid):
            for r in inv.list_book_registrations(candidate):
                bu = r.get("book_uuid")
                if bu in seen:
                    continue
                seen.add(bu)
                rows.append(r)

    from physical.archive_lifecycle import is_archived, lifecycle_of  # noqa: PLC0415 — pure, lazy

    books = []
    for r in rows:
        if not include_archived and is_archived(r):
            continue                         # O11: hidden by default, behind the Archived tab
        row = {"book_uuid": r.get("book_uuid"), "channel_id": None,
               "purpose": r.get("purpose", ""), "status": r.get("status", "active"),
               "lifecycle": lifecycle_of(r),
               "project_id": r.get("project_id") or r.get("app_id"),
               "namespace_channel": _ns_channel(r.get("namespace_channel")), "role": r.get("role")}
        try:
            row["channel_id"] = int(r.get("channel_id"))
        except (TypeError, ValueError):
            row["malformed"] = True          # reported, not raised over — see the docstring
        books.append(row)
    return {"tool": "list_books",
            "ledger": stamp,
            "project_id": pid, "scope": "namespace" if ns_answer else scope, "include_archived": bool(include_archived),
            "books": books, **(ns_answer or {})}


# ---- list_namespaces / get_namespace (the ledger's namespace registrations) -------------
#
# LEDGER reads, like `list_projects` / `list_books`: a `namespace_registration` is a yObj in the custodian's
# inventory book (docs/namespaces-and-channel-pool-plan.md §12). The chain's `ChannelParent` (runtime 108)
# is the truth for parents; these report what the custodian's ledger RECORDS, stamped with the book that
# answered. The counts are computed from the ledger, never from the namespace books themselves.


def _ns_channel(value: Any) -> Optional[int]:
    """A channel as an int, or None when it is absent or unusable. A float that is not a whole number is
    unusable, never truncated: `int(100.9)` is 100, and answering for ch100 is a confident wrong answer."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _book_role(reg: dict) -> str:
    """The role a book plays in its namespace. A namespaced book filed with no `role` counts as a
    `volume` (plan §2: data books are volumes; only a code book is ever made a repo on purpose)."""
    return reg.get("role") or "volume"


def _active_books(inv: Any) -> list:
    return [r for r in inv.list_book_registrations() if r.get("status", "active") == "active"]


def _visible(rows: list, include_archived: bool) -> list:
    """`rows` without the ARCHIVED ones (O17 R3, O11) unless `include_archived`."""
    if include_archived:
        return list(rows)
    from physical.archive_lifecycle import is_archived  # noqa: PLC0415 — pure, lazy
    return [r for r in rows if not is_archived(r)]


def _ns_counts(channel: int, books: list, namespaces: list) -> dict:
    """`{repos, volumes, namespaces}` for one namespace, from the ACTIVE book registrations naming it
    and the active namespace registrations under it (archived ones already left out by the caller, unless it
    asked for them)."""
    inside = [b for b in books if _ns_channel(b.get("namespace_channel")) == channel]
    return {"repos": sum(1 for b in inside if _book_role(b) == "repo"),
            "volumes": sum(1 for b in inside if _book_role(b) == "volume"),
            "namespaces": sum(1 for n in namespaces if _ns_channel(n.get("parent_channel")) == channel)}


def _ns_refusal(kind: str, code: str, reason: str, **extra: Any) -> dict:
    """A namespace read's routed refusal, carrying a machine-readable `code` — `invalid` (the question is
    malformed), `not_found` (the ledger holds no such namespace) or `ambiguous` (it holds more than one) —
    so a caller such as mnem.com's custodian-session can map it to a status without parsing the reason."""
    return {**_routed(kind, reason), "code": code, **extra}


def _ns_row(reg: dict) -> dict:
    from physical.archive_lifecycle import lifecycle_of  # noqa: PLC0415 — pure, lazy
    return {"channel_id": _ns_channel(reg.get("channel_id")), "book_uuid": reg.get("book_uuid"),
            "path": reg.get("path"), "sealed": bool(reg.get("sealed", False)), "lifecycle": lifecycle_of(reg)}


@tool("list_namespaces")
def list_namespaces(ctx: Any, *, inventory_book_uuid: Optional[str] = None,
                    inventory_channel: Any = None, parent_channel: Optional[int] = None,
                    include_archived: bool = False) -> dict:
    """The ACTIVE namespaces registered DIRECTLY under `parent_channel` (None = the top level, directly
    under the root `/`, which is the custodian and has no record) — one level of the tree, the shape the
    console and the room page through.

    Each comes with counts computed from the ledger: `repos` (active book registrations in it with role
    `repo`), `volumes` (role `volume`, or no role), `namespaces` (active child namespace registrations).
    `sealed` is reported beside them, and a sealed namespace's counts are reported TOO: this is a custodian
    read. Plan §3.1's rule (a sealed child shows only its existence to the PARENT's members) is for the
    surfaces that serve members, which must drop the counts themselves.

    A `parent_channel` that is not an ACTIVE registered namespace is a routed refusal (`code: "not_found"`,
    stamped with the ledger), never an empty listing: "no children" and "no such parent" are different
    answers. A malformed one is `code: "invalid"`.

    `params`:
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER (see `list_projects`)           [optional]
      - `parent_channel`                            : the parent namespace's channel; None = top     [optional]
      - `include_archived`                          : also list (and count) ARCHIVED namespaces and books
                                                      (O17 R3, O11). Default False: they are left out of the
                                                      level and of the counts. An archived parent may still be
                                                      listed by its channel                                [optional]

    Emits `{"tool", "ledger", "parent_channel", "include_archived",
            "namespaces": [{"channel_id", "book_uuid", "path", "sealed", "lifecycle",
                            "origin_request"?, "counts": {"repos", "volumes", "namespaces"}}]}`.
    """
    kind = "list_namespaces"
    if parent_channel is not None:
        parsed = _ns_channel(parent_channel)
        if parsed is None or parsed <= 0:
            return _ns_refusal(kind, "invalid", f"parent_channel={parent_channel!r} is not a channel — pass a "
                                                f"positive integer, or omit it for the top level")
        parent_channel = parsed
    _stack, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if routed:
        return routed
    every = list(inv.list_namespace_registrations())            # active, all parents — one read
    if parent_channel is not None and not any(_ns_channel(n.get("channel_id")) == parent_channel
                                              for n in every):
        return _ns_refusal(kind, "not_found", f"no ACTIVE namespace is registered on channel {parent_channel} "
                                              f"in this ledger, so it has no children to list",
                           ledger=stamp)
    books = _visible(_active_books(inv), include_archived)
    shown = _visible(every, include_archived)
    level = sorted((n for n in shown if _ns_channel(n.get("parent_channel")) == parent_channel),
                   key=lambda n: str(n.get("path", "")))
    rows = []
    for reg in level:
        row = _ns_row(reg)
        if reg.get("origin_request"):                # the request it was made on: how a setup finds what it made (N3)
            row["origin_request"] = reg["origin_request"]
        row["counts"] = _ns_counts(row["channel_id"], books, shown)
        rows.append(row)
    return {"tool": kind, "ledger": stamp, "parent_channel": parent_channel,
            "include_archived": bool(include_archived), "namespaces": rows}


@tool("get_namespace")
def get_namespace(ctx: Any, *, inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                  channel_id: Optional[int] = None, path: Optional[str] = None,
                  include_archived: bool = False) -> dict:
    """One namespace from the ledger, by EXACTLY ONE of `channel_id` / `path`: its registration, its
    active child namespaces, and its books (the active book registrations naming it as their
    `namespace_channel`). Both or neither, or a malformed key, is a routed refusal with `code: "invalid"`; a
    namespace the ledger does not hold is `code: "not_found"`, never an empty answer; a path held by MORE
    THAN ONE active registration is `code: "ambiguous"`, never a pick (the filer refuses to create that
    state, but a ledger written by an older or hand-rolled path may still hold it). A retired registration
    is still found (its `status` says so) when no active one holds the key.

    `params`:
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER (see `list_projects`)           [optional]
      - `channel_id` | `path`                       : which namespace (exactly one)
      - `include_archived`                          : also list ARCHIVED children and books (O17 R3, O11).
                                                      The namespace ITSELF is answered whatever its lifecycle:
                                                      this is a direct read                               [optional]

    Emits `{"tool", "ledger", "include_archived",
            "namespace": {"channel_id", "book_uuid", "path", "parent_channel", "sealed", "status", "lifecycle",
                          "history"?, "origin_request"?, "created_at"?},
            "children": [{"channel_id", "book_uuid", "path", "sealed", "lifecycle"}],
            "books": [{"book_uuid", "channel_id", "role", "purpose", "project_id", "lifecycle"}]}` (books by
    channel). `status` is the registration's (active | retired); `lifecycle` the archive state (active | archived).
    """
    from physical.app_registry import project_id_of  # noqa: PLC0415 — pure, lazy

    kind = "get_namespace"
    given = [n for n, v in (("channel_id", channel_id), ("path", path)) if v is not None]
    if len(given) != 1:
        return _ns_refusal(kind, "invalid", "get_namespace takes exactly one of channel_id or path "
                                            f"(got {' and '.join(given) if given else 'neither'})")
    if channel_id is not None:
        wanted = _ns_channel(channel_id)
        if wanted is None or wanted <= 0:
            return _ns_refusal(kind, "invalid", f"channel_id={channel_id!r} is not a channel — pass a "
                                                f"positive integer")
    elif not isinstance(path, str) or not path:
        return _ns_refusal(kind, "invalid", f"path={path!r} is not a namespace path")
    _stack, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if routed:
        return routed
    every = list(inv.list_namespace_registrations(include_retired=True))
    if channel_id is not None:
        match = [n for n in every if _ns_channel(n.get("channel_id")) == wanted]
        named = f"channel {wanted}"
    else:
        match = [n for n in every if n.get("path") == path]
        named = f"path {path!r}"
    if not match:
        return _ns_refusal(kind, "not_found", f"no namespace is registered at {named} in this ledger",
                           ledger=stamp)
    # an active registration outranks retired ones at the same path (a path is reusable after retiring);
    # two ACTIVE ones is a ledger that contradicts itself, and picking one would hide the other.
    live = [n for n in match if n.get("status", "active") == "active"]
    if len(live) > 1:
        chans = sorted(str(_ns_channel(n.get("channel_id"))) for n in live)
        return _ns_refusal(kind, "ambiguous", f"{named} is held by {len(live)} ACTIVE namespace registrations "
                                              f"(channels {', '.join(chans)}) — ask by channel_id, and repair "
                                              f"the ledger", ledger=stamp)
    reg = (live or match)[0]
    ns = _ns_channel(reg.get("channel_id"))
    namespace = {**_ns_row(reg), "parent_channel": _ns_channel(reg.get("parent_channel")),
                 "status": reg.get("status", "active")}
    for extra in ("origin_request", "created_at", "history"):
        if reg.get(extra):
            namespace[extra] = reg[extra]
    from physical.archive_lifecycle import lifecycle_of  # noqa: PLC0415 — pure, lazy
    children = [_ns_row(n) for n in sorted(_visible(every, include_archived), key=lambda n: str(n.get("path", "")))
                if n.get("status", "active") == "active" and _ns_channel(n.get("parent_channel")) == ns]
    books = [{"book_uuid": b.get("book_uuid"), "channel_id": _ns_channel(b.get("channel_id")),
              "role": _book_role(b), "purpose": b.get("purpose", ""), "project_id": project_id_of(b),
              "lifecycle": lifecycle_of(b)}
             for b in _visible(_active_books(inv), include_archived)
             if _ns_channel(b.get("namespace_channel")) == ns]
    books.sort(key=lambda b: (b["channel_id"] or 0, str(b["book_uuid"])))   # stable, by channel
    return {"tool": kind, "ledger": stamp, "include_archived": bool(include_archived), "namespace": namespace,
            "children": children, "books": books}


@tool("get_book")
def get_book(ctx: Any, *, book_uuid: Any, inventory_book_uuid: Optional[str] = None,
             inventory_channel: Any = None) -> dict:
    """One book's registration from the ledger, by `book_uuid` — the DIRECT read beside `list_books`, so it
    answers whatever the book's lifecycle (an ARCHIVED book is left out of default listings, never out of this)
    and whatever its registration's status. A LEDGER read: who may read or write it is `list_book_access`.

    A book the ledger does not hold is a routed refusal with `code: "not_found"`; a malformed `book_uuid` is
    `code: "invalid"`.

    Emits `{"tool", "ledger", "book": {"book_uuid", "channel_id", "purpose", "status", "lifecycle", "history"?,
    "project_id", "namespace_channel", "role"}}`."""
    from physical.app_registry import project_id_of  # noqa: PLC0415 — pure, lazy
    from physical.archive_lifecycle import lifecycle_of  # noqa: PLC0415

    kind = "get_book"
    if not isinstance(book_uuid, str) or not book_uuid.strip():
        return _ns_refusal(kind, "invalid", f"book_uuid={book_uuid!r} is not a book uuid")
    _stack, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if routed:
        return routed
    reg = next((r for r in inv.list_book_registrations() if r.get("book_uuid") == book_uuid), None)
    if reg is None:
        return _ns_refusal(kind, "not_found", f"no book {book_uuid} is registered in this ledger", ledger=stamp)
    book = {"book_uuid": book_uuid, "channel_id": _ns_channel(reg.get("channel_id")),
            "purpose": reg.get("purpose", ""), "status": reg.get("status", "active"),
            "lifecycle": lifecycle_of(reg), "project_id": project_id_of(reg),
            "namespace_channel": _ns_channel(reg.get("namespace_channel")), "role": reg.get("role")}
    if reg.get("history"):
        book["history"] = reg["history"]
    return {"tool": kind, "ledger": stamp, "book": book}


# ---- list_book_access (the ON-CHAIN ACL — ground truth) ---------------------------------


@tool("list_book_access")
def list_book_access(ctx: Any, *, channel_id: Any) -> dict:
    """Who may WRITE and who may READ a book — read straight off the CHAIN. The one tool in this module
    that is not a ledger read, and the only one whose answer is authoritative about access.

    Actants hold write AND read; listeners hold read only (the read ACL is actants ∪ listeners — an actant
    seat is never "write-only"). The lists are returned as the chain reports them, unmerged, because the
    two seats are what a grant/revoke actually manipulates.

    Read this ALONGSIDE `list_project_roles`, never instead of it: a role is the custodian's recorded
    INTENTION, this is the state that gates access, and the gap between them is the thing worth seeing.

    `params`:
      - `channel_id` : the book's channel (int-coercible, > 0)                                     [required]

    Emits `{"tool", "channel_id", "actants": [ss58…], "listeners": [ss58…], "exists": bool}`.

    `exists` is false when BOTH sets come back empty. A real book always has at least its configurator in
    the actant set (creation seats it), so both-empty is what an unallocated / nonexistent channel looks
    like from here — the chain answers "no members" rather than erroring. It stays a 200 with the empty
    lists intact: the caller decides whether that means "nobody has access" or "no such book", and a read
    tool should not turn a chain fact into an exception.

    A `channel_id` that is absent, non-coercible, or <= 0 is a routed refusal: channel ids allocate from 1,
    so 0 is the UNSET sentinel the deployed hand's default config produces (`inventory_channel_id or 0`) —
    the same #405 shape `_open_ledger_from_coords` refuses. Reading channel 0 would come back plausibly
    empty and report "nobody has access to this book", which is a lie about an unset value.
    """
    try:
        cid = int(channel_id)
    except (TypeError, ValueError):
        return _routed("list_book_access",
                       f"list_book_access needs an integer channel_id, got {channel_id!r}")
    if cid <= 0:
        return _routed("list_book_access",
                       f"channel_id={cid} is not a real channel (ids allocate from 1; 0 is the unset "
                       f"sentinel) — name the book's channel rather than reading an unset one")
    # The chain reach is guarded like the ledger open: a stack without a chain client, or a client that
    # rejects the channel, is a routed reason rather than a traceback out of a read tool.
    try:
        mb = _raw(ctx).mnembook
        actants, listeners = list(mb.channel_actants(cid)), list(mb.channel_listeners(cid))
    except (AttributeError, KeyError, ValueError) as exc:
        return _routed("list_book_access",
                       f"could not read the on-chain ACL for channel {cid}: {exc!r}")
    return {"tool": "list_book_access", "channel_id": cid, "actants": actants, "listeners": listeners,
            "exists": bool(actants or listeners)}


# ---- list_project_roles (the app_role policy plane — LEDGER, not chain) -----------------


@tool("list_project_roles")
def list_project_roles(ctx: Any, *, project_id: Any = _UNSET, project_uuid: Any = _UNSET,
                       scope: str = "project", subtree: str = "active",
                       inventory_book_uuid: Optional[str] = None,
                       inventory_channel: Any = None) -> dict:
    """The operators→roles table for a project — the `app_role` records (YIP-0021), read from the LEDGER.

    THESE ARE INTENTIONS THAT TRANSLATE, NOT CHAIN STATE. An `app_role` is the custodian's record of what
    powers an operator holds over a project's books; the custodian TRANSLATES it into on-chain seats and
    key deliveries — and `create_book`'s membership gate is one of the translators (an ACTIVE record whose
    effective roles include a `BOOK_CREATING_ROLES` member is what lets a non-owner member have a project
    book created). It is never itself an ON-CHAIN access grant. To see what actually gates access, read
    `list_book_access` on the project's channels. A divergence between the two is custodian signal.

    Keyed by `app_id` — which IS the project_id (`list_app_roles(app_id=…)` filters on the record's
    `app_id`), NOT a project uuid. So a caller naming only a `project_uuid` gets it resolved to a
    project_id first, over both migration seeds. Selection follows the same explicit rules as `list_books`:
    name a project, or ask for every project's roles with `scope="all"`; an empty or unresolvable key is a
    refusal, never an empty list, because "no roles" and "no such project" are different answers.

    NO STATUS FIELD — STATE LIVES IN THE PATH. `app_roles/active/` holds the live grants; a revoke MOVES
    the leaf to `app_roles/revoked/` (`revoke_app_role`). Hence `subtree` (default `"active"`) rather than
    a status filter, and an unrecognized subtree is refused rather than silently walking a folder that does
    not exist and reporting nobody holds any role.

    DECLARED vs EXPANDED. The stored record carries the RAW declared roles; `ROLE_IMPLIES` expands them at
    CHECK time only (owner ⇒ every role; editor ⇒ code-editor + data-editor; committer ⇒ code-editor ⇒
    code-viewer; reviewer ⇒ code-viewer),
    with deliberately NO cross-class edge (code* ↛ data*, and data-editor does not confer data-viewer).
    Both are emitted, separately: `roles` is what the ledger says, `expanded` is what a check would confer.
    Collapsing them would make a listing look like a grant of powers nobody declared. `expand_roles` is
    fail-safe — an unknown role is DROPPED, never expanded — so a corrupted or forged record can only ever
    show FEWER powers here, never more.

    `params`:
      - `project_id` / `project_uuid`               : which project (exactly one question)           [optional]
      - `scope`                                     : `project` (default) or `all`                   [optional]
      - `subtree`                                   : `active` (live grants, default) or `revoked`   [optional]
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER (see `list_projects`)           [optional]

    Emits `{"tool", "ledger", "project_id", "subtree", "scope",
            "roles": [{"operator", "roles", "expanded", "granted_at", "updated_at"}]}`.
    """
    from physical.app_role import expand_roles  # noqa: PLC0415 — pure, lazy

    if subtree not in ROLE_SUBTREES:
        return _routed("list_project_roles",
                       f"subtree={subtree!r} is not an app_roles subtree — use one of {list(ROLE_SUBTREES)} "
                       f"(state lives in the path: a revoke MOVES the leaf, it flips no status)")
    _stack, inv, routed, stamp = _ledger(ctx, "list_project_roles", inventory_book_uuid=inventory_book_uuid,
                                  inventory_channel=inventory_channel)
    if routed:
        return routed
    pid, routed = _project_scope("list_project_roles", inv, project_uuid=project_uuid,
                                 project_id=project_id, scope=scope)
    if routed:
        return routed

    roles = []
    for r in inv.list_app_roles(app_id=pid, subtree=subtree):
        declared = list(r.get("roles") or [])
        roles.append({"operator": r.get("operator"), "roles": declared,
                      "expanded": sorted(expand_roles(declared)),
                      "granted_at": r.get("granted_at"), "updated_at": r.get("updated_at")})
    return {"tool": "list_project_roles",
            "ledger": stamp,
            "project_id": pid, "scope": scope, "subtree": subtree, "roles": roles}


# ---- list_operator_seats (the custodian's durable member registry) ----------------------


@tool("list_operator_seats")
def list_operator_seats(ctx: Any, *, subtree: str = "active", tier: Optional[str] = None,
                        console_user_id: Optional[str] = None,
                        inventory_book_uuid: Optional[str] = None,
                        inventory_channel: Any = None) -> dict:
    """The operators this custodian governs — the `operator_seat` records (YIP-0021), read from the LEDGER.

    The "who do I govern" list the chain never enumerated: `PrincipalChannelOf` answers "does THIS address
    have a principal book", one address at a time, so without this registry a custodian-wide question
    degenerates into an O(channels × actants) chain walk. The seat registry is the durable answer, and it
    is the natural source for an IAM "add operator" picker — choose a governed member, rather than pasting
    a bare ss58.

    Like `app_role`, there is NO status field — state lives in the PATH: `members/active/` holds the live
    members, and rotating an address MOVES its leaf to `members/rotated/`. Rotation is ONE-WAY (
    `file_operator_seat` refuses to re-seat a rotated address, with no override), which is why the rotated
    view carries `rotated_at` / `rotated_to` / `reason`: the successor address is the only forward path,
    so a reader of a retired seat needs to be told where it went. An unrecognized `subtree` is refused
    rather than walking a folder that does not exist and reporting no members at all.

    `params`:
      - `subtree`                                   : `active` (live members, default) or `rotated`  [optional]
      - `tier`                                      : filter to one seat tier (None → all)           [optional]
      - `console_user_id`                           : RESOLVE this console account to one address    [optional]
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER (see `list_projects`)           [optional]

    Emits `{"tool", "ledger", "subtree",
            "seats": [{"operator_address", "tier", "principal_channel", "name", "label",
                       "console_user_id"?, "rotated_at"?, "rotated_to"?, "reason"?}]}`,
    plus `{"console_user_id", "operator_address"}` when a `console_user_id` was given.

    `console_user_id` RESOLVES HERE RATHER THAN AT THE CALLER, and that is the point of the parameter.
    The rule lives in `physical.app_role.operator_address_for_console_user`: exactly one match or
    `None`, because two seats claiming one console account is a misconfiguration and picking one would
    attribute a governance decision to an address chosen by iteration order. mnem-cloud reaches seats
    through THIS TOOL over HTTP and deliberately does not import `physical`, so a resolver it cannot
    call is a resolver it will re-implement — as a first-hit `next(...)`, by convention, losing the
    ambiguity rule silently. Answering the question here is what keeps the rule in one place.

    A `console_user_id` that resolves to nothing is `operator_address: None`, NOT a refusal: "no seat
    links this account" is a real answer a caller must handle (by declining the decision), and the
    listing it came with is what lets that caller say why.
    `principal_channel` comes along because it is the coordinate every follow-on act needs (delivering a
    key, filing correspondence) — a seat listing without it forces a second chain lookup per operator.
    """
    if subtree not in SEAT_SUBTREES:
        return _routed("list_operator_seats",
                       f"subtree={subtree!r} is not a members subtree — use one of {list(SEAT_SUBTREES)} "
                       f"(state lives in the path: a rotation MOVES the leaf, it flips no status)")
    # RESOLUTION IS AN ACTIVE-SEATS QUESTION ONLY, and refusing the combination is the point rather
    # than silently ignoring the subtree. Resolving against `rotated` answers "who did this account
    # used to be" — with a RETIRED, never-reinstatable address, under the key a caller writes into a
    # review's `reviewer`. `subtree` is already a caller-controlled query param on a live endpoint
    # (`GET /v1/inventory/operators?subtree=`), so this is a URL away from attributing a governance
    # decision to a dispensed key.
    #
    # The rule was always "rotated seats are the CALLER's filter". Moving the resolver in here made
    # this function the caller and left that precondition behind — a resolver a console can reach with
    # the wrong subtree is cheaper to get wrong, not harder.
    if console_user_id is not None and subtree != "active":
        return _routed("list_operator_seats",
                       f"console_user_id cannot be resolved against subtree={subtree!r} — a rotated "
                       f"address is retired and can never be reinstated, so resolving one would name a "
                       f"dispensed key as the operator a decision belongs to. Ask the `active` subtree, "
                       f"or list `{subtree}` without a console_user_id to audit who an account used to be")
    stack, inv, routed, stamp = _ledger(ctx, "list_operator_seats", inventory_book_uuid=inventory_book_uuid,
                                  inventory_channel=inventory_channel)
    if routed:
        return routed

    # The hand answers one call at a time, so a slow listing here holds up everything behind it. Only the seats are read,
    # at the root the chain holds now, and through the blobs this process has read before: a blob is named by its hash and
    # kept sealed, so a changed ledger names other blobs and is never answered from old ones.
    if inv is not getattr(stack, "inventory", None):         # the stack's own book is long-lived, and written through
        from ..design.readcache import remember  # noqa: PLC0415
        remember(inv)
    # ONE read, unfiltered, serves the listing and the resolution below: both speak of the same ledger.
    every = inv.anchored_operator_seats(subtree=subtree)
    seats = []
    for s in every:
        if tier is not None and s.get("tier") != tier:
            continue
        seat = {"operator_address": s.get("operator_address"), "tier": s.get("tier"),
                "principal_channel": s.get("principal_channel"),
                "name": s.get("name"), "label": s.get("label")}
        # the rotation trail — present ONLY on a rotated record (an active seat carries none), and carried
        # through verbatim so a reader of a retired seat learns its successor.
        # `console_user_id` joins them: present only on a seat that has one, and the field a console
        # needs to attribute a web decision to a chain principal. Emitted from the same
        # present-only loop so an absent link stays absent rather than becoming a null a reader has to
        # interpret.
        for k in ("rotated_at", "rotated_to", "reason", "console_user_id"):
            if s.get(k) is not None:
                seat[k] = s[k]
        seats.append(seat)
    out = {"tool": "list_operator_seats",
           "ledger": stamp,
           "subtree": subtree, "seats": seats}
    if console_user_id is not None:
        # The rule (exactly one match, or None) stays in `physical` and is applied here, which is the
        # only place a hand can reach it.
        #
        # OVER `every`, deliberately, and not over `seats` above. `tier` is dropped: a tier
        # filter can hide one of two seats claiming the same account and collapse an AMBIGUITY into a
        # confident single hit, which is the one answer this rule exists to refuse. So the resolution
        # reads the unfiltered subtree, and its answer is therefore NOT always present in the `seats`
        # listing beside it when a `tier` was given. Saying so because the obvious "simplification" is
        # to pass `seats` in, and it is wrong.
        # The ACTIVE seats, said again although any other subtree was refused above. Two ordered guards: if
        # the refusal is ever removed, this is what stops a retired address being resolved, and a reader
        # deleting one should have to notice the other.
        active = every if subtree == "active" else inv.anchored_operator_seats(subtree="active")
        from physical.app_role import operator_address_for_console_user  # noqa: PLC0415 — live-only
        out["console_user_id"] = console_user_id
        out["operator_address"] = operator_address_for_console_user(
            active, console_user_id)
    return out


# ---- describe_principal (CHAIN pointer + the address's OWN claim about itself) -----------

# The whoami fields this tool passes on. An ALLOWLIST, not a redaction list, and that direction is the
# point: the whoami schema grows on the archivist's cadence (it has already gained `relay_token` under
# `deployment`), so a denylist would ship every future field to the console by default and only stop
# leaking one once somebody noticed. The two it must never carry are already here to be excluded —
# `deployment.relay_token` is the OPERATOR's own capability token for the relay (a bearer secret: it is
# what authorizes their writes), and `enc_public_hex` is their key-of-record, which belongs to the key
# path and not to a card a custodian reads to recognise a name.
#
# `operator_address` IS carried, and is the one field here that is not display: it is what the
# address-match check below compares, and the console renders that check rather than the value.
_WHOAMI_CLAIM_FIELDS = ("operator_address", "name", "label", "projects", "seated_at", "updated_at")

# FIELD-GRANULAR, because the whole-object exclusion above was drawn at the wrong altitude: `custodian`
# and `deployment` were dropped entire to exclude ONE key inside each, and with them went the only two
# facts that let a custodian PLACE an unfamiliar address. `custodian.address` answers "does this whoami
# even claim to belong to me?" — a whoami naming a different custodian beside a request on this one is
# the single loudest signal on the card — and `deployment.name` answers the same question for the
# estate. Neither is a secret; `relay_token` and `enc_public_hex` are, and they are not here.
_WHOAMI_NESTED_CLAIM_FIELDS = (("custodian", "address", "custodian_address"),
                               ("deployment", "name", "deployment_name"))

# A claim is attacker-controlled text bound for a console. Verbatim is right — normalizing a
# self-published name is how a custodian loses the ability to compare it with what is in the book — but
# verbatim does not mean unbounded: the leaf's holder chooses these bytes, and nothing downstream caps
# them. A name is a name at 200 characters.
_MAX_CLAIM_CHARS = 200
_MAX_CLAIM_PROJECTS = 100


def _seat_time_placeholder(leaf_name: Any, leaf_label: Any, address: str) -> bool:
    """Is this the name the CUSTODIAN's own seat flow stamps, rather than one the operator chose?

    `content.joinpackets.build_whoami` — the builder `join_accept` files every seated operator's first
    whoami with — hardcodes `name = f"whoami-{address[:8]}"` and
    `label = f"operator whoami ({address[:8]}…)"`. Nothing in the seat path ever replaces them, so on a
    real mummai leaf the "identity" this tool resolves is the address, spelled three ways.

    Rendering that under "says it is" is worse than rendering nothing: it looks like a published name,
    so a custodian reads a filled-in card and concludes the operator identified themselves. Detected
    EXACTLY (by reconstructing the builder's own f-strings, not by sniffing a prefix) so an operator who
    genuinely chose a name starting with "whoami-" is not silently erased.
    """
    head = str(address or "")[:8]
    return str(leaf_name or "") == f"whoami-{head}" and str(leaf_label or "") == f"operator whoami ({head}…)"


def _bounded(value: Any) -> Any:
    """One claim value, shape-gated and length-capped.

    Content is never altered — only truncated, and only past a length no human name reaches. A value that
    is not a scalar at all is DROPPED rather than passed on: these fields are rendered as text by a
    console, and a dict arriving where a name belongs is "Objects are not valid as a React child", i.e.
    a rendering crash chosen by whoever wrote the leaf."""
    if isinstance(value, str):
        return value if len(value) <= _MAX_CLAIM_CHARS else value[:_MAX_CLAIM_CHARS] + "…"
    return value if isinstance(value, (int, float, bool)) else None


def _claimed_projects(leaf: dict) -> list:
    """The holdings the leaf declares, with PRE-MIGRATION ones folded in.

    A whoami <2.0.0 carries its holdings under the deprecated `applications[]` (`app_id`), and the ytype
    still declares the key. `join_flow._append_project_to_whoami` folds those into `projects[]` for
    exactly this reason — dropping them is the anti-orphaning rule it exists to enforce — and a reader
    that did not fold them reports "declares no holdings" about an operator on an older leaf who
    declares several. Under this tool's present-vs-empty doctrine that absence is read as a positive
    claim, which makes it the wrong kind of wrong."""
    def _rows(value: Any) -> list:
        """The entries of an attacker-chosen field. THE FIELD TYPES ARE CHOSEN BY THE LEAF'S HOLDER —
        `build_whoami` is one way to write a whoami, not the only one — so `value or []` is not a guard:
        `5 or []` is `5`, and iterating it raises `TypeError` straight out of this tool. That was a 500
        on the console's request-detail view, reachable by publishing a junk whoami: the exact "resolver
        that raised takes the decision down with it" this tool exists to avoid, arriving through the one
        input an attacker fully controls."""
        return list(value) if isinstance(value, (list, tuple)) else []

    def _roles(entry: dict) -> list:
        return [_bounded(r) for r in _rows(entry.get("roles"))
                if isinstance(r, (str, int, float))][:_MAX_CLAIM_PROJECTS]

    out, seen = [], set()
    for entry in _rows(leaf.get("projects")):
        if isinstance(entry, dict) and isinstance(entry.get("project_id"), str) and entry["project_id"]:
            out.append({"project_id": _bounded(entry["project_id"]), "roles": _roles(entry)})
            seen.add(entry["project_id"])
    for entry in _rows(leaf.get("applications")):
        if (isinstance(entry, dict) and isinstance(entry.get("app_id"), str) and entry["app_id"]
                and entry["app_id"] not in seen):
            out.append({"project_id": _bounded(entry["app_id"]), "roles": _roles(entry)})
            seen.add(entry["app_id"])
    return out[:_MAX_CLAIM_PROJECTS]


def _whoami_claim(leaf: Any, address: str = "") -> dict:
    """The renderable half of a whoami leaf — the allowlists, present-only, bounded.

    PRESENT-ONLY, because absent and empty are different claims: a whoami that declares no `projects`
    says "I hold nothing here", while one this tool could not find the key on says nothing at all, and a
    card that renders `[]` for both tells a custodian the first thing when the truth is the second.
    Missing keys therefore stay missing rather than becoming nulls the console has to re-interpret.

    Values pass through unaltered apart from a length cap. This is a CLAIM the address makes about
    itself, and the one thing a resolver of self-published text must not do is improve it — a
    normalized, title-cased, defaulted name is a name the custodian cannot compare against what is
    actually in the book.

    The ONE judgement it does make is `name_is_placeholder`: the seat flow's own stamped name is
    withheld from `name`/`label` and flagged instead, because passing it through would render the
    address as though it were a published identity. The raw values stay reachable as
    `placeholder_name`/`placeholder_label` — withheld from the identity slot, not hidden."""
    if not isinstance(leaf, dict):
        return {}
    out = {k: _bounded(leaf[k]) for k in _WHOAMI_CLAIM_FIELDS
           if leaf.get(k) is not None and k != "projects"}
    out = {k: v for k, v in out.items() if v is not None}     # `_bounded` drops non-scalars
    for parent, key, flat in _WHOAMI_NESTED_CLAIM_FIELDS:
        nested = leaf.get(parent)
        if isinstance(nested, dict) and _bounded(nested.get(key)) is not None:
            out[flat] = _bounded(nested[key])
    projects = _claimed_projects(leaf)
    if leaf.get("projects") is not None or leaf.get("applications") is not None:
        out["projects"] = projects
    if _seat_time_placeholder(out.get("name"), out.get("label"), address):
        out["name_is_placeholder"] = True
        out["placeholder_name"], out["placeholder_label"] = out.pop("name", None), out.pop("label", None)
    return out


@tool("describe_principal")
def describe_principal(ctx: Any, *, address: Any) -> dict:
    """What ONE address says about itself — its on-chain principal-book pointer, and the `/whoami.yobj`
    leaf found there. The resolver behind the console's request-detail identity card.

    THE WHOLE ANSWER IS A CLAIM, AND THE TOOL NAME IS THE ONLY PLACE THAT CAN SAY SO ONCE. A whoami is
    SELF-PUBLISHED: `PrincipalChannelOf` is set by `set_principal_channel`, which is self-keyed (an
    address points its own pointer, no authorization), and the leaf it leads to is written by the holder
    of that book. So an address can publish a whoami naming itself anything at all, and this tool will
    faithfully report it. Nothing here is evidence that the name is the person. The response therefore
    carries `self_published: True` and every caller is expected to render it AS a claim, attributed to
    the address's own book, with the raw ss58 still on screen beside it — because the attack this
    surface invites is exactly one stranger publishing a trusted name and a custodian approving on the
    strength of a label the system printed.

    WHAT IS ACTUALLY VERIFIABLE lives in the OTHER reads, and a caller should render it separately:
    `list_project_roles` (the custodian's own `app_role` record), `list_operator_seats` (the custodian's
    member registry), `list_book_access` (the on-chain ACL that really gates the book). Those are the
    custodian's records and the chain's state; this one is the subject's own testimony. Merging the two
    into one "identity" panel is the failure mode — see this module's CHAIN vs LEDGER note, which draws
    the same line for a different pair.

    ONE FACT HERE IS CHECKED RATHER THAN REPEATED: `address_matches` says whether the whoami found at
    the address's OWN principal channel declares that same `operator_address`. A false there means the
    pointer and the leaf disagree about who this is — a stale re-point, a rotated address, or a book
    holding somebody else's identity — and it is the difference between "this address says it is X" and
    "this address points at a book that says it is somebody else". Absent when there is no whoami to
    compare, because a check that did not run must not render as a check that passed.

    `params`:
      - `address` : the ss58 to resolve (the request's `requester`)                            [required]

    Emits `{"tool", "address", "state", "self_published": True, "principal_channel", "principal_book",
            "whoami", "address_matches", "reason"}`.

    `state` is one of — and the distinctions are the point, because each carries a DIFFERENT repair:
      * `answered`              — a whoami was read; `whoami` holds the claim.
      * `no_principal_channel`  — the CHAIN ANSWERED, and the answer is that this address has no
                                  principal book (`PrincipalChannelOf` is empty). A real, common, benign
                                  state for an address that was never seated — and NOT a fault in the
                                  record being decided. Conflating it with a failed read is how an unset
                                  pointer came to be reported as an "unverified principal" about a
                                  record that was fine (mummai, 2026-09-10).
      * `no_whoami`             — the book exists and is readable, and carries no `/whoami.yobj`. The
                                  address is seated but has never published who it is.
      * `unreadable`            — the pointer resolved and the leaf would not come back: no key for that
                                  book in this hand's keyring (the no-default-fallback rule raises rather
                                  than guessing), an unanchored root, a parse failure. `reason` names it.
      * `chain_unreachable`     — the chain read itself failed. The question was never put.
    Only `answered` carries a `whoami`; every other state carries a `reason` and a null claim, so a
    caller can never mistake "we could not look" for "there is nobody there".

    NEVER RAISES, AND NEVER REFUSES ON THE SUBJECT. A malformed `address` is the only routed refusal
    (the caller sent nothing to resolve). Everything downstream degrades into a `state`, because this
    tool annotates a decision that must remain makeable without it: a custodian looking at a request
    from an address nobody can resolve still has to be able to approve or reject it, and a resolver that
    raised would take the whole detail view down to say "I don't know who this is".
    """
    addr = str(address or "").strip()
    if not addr:
        return _routed("describe_principal",
                       "describe_principal needs an `address` to resolve — the ss58 whose principal book "
                       "and whoami are being read")

    stack = _raw(ctx)
    base = {"tool": "describe_principal", "address": addr, "self_published": True,
            "principal_channel": None, "principal_book": None, "whoami": None}

    # 0 · IS THERE A CHAIN CLIENT AT ALL. Separated from the RPC failure below because the two send an
    # operator to opposite places: an unwired stack is a DEPLOYMENT fault ("this hand was built without a
    # chain client"), and reporting it as "the chain could not be asked" sends them to check an RPC that
    # is fine. Same reason `chain_status` distinguishes `not_configured` from `unreachable`.
    mb = getattr(stack, "mnembook", None) if stack is not None else None
    if mb is None:
        return {**base, "state": "chain_unreachable",
                "reason": ("this hand has no chain client wired, so the principal-channel map could not "
                           "be consulted — a deployment fault, not a statement about the address or the "
                           "node")}

    # 1 · THE POINTER, from chain. Self-keyed on the subject's side, so this is the address's own claim
    # about WHERE its identity lives — but it is a claim only that address can make, which is more than
    # can be said for the leaf's contents.
    try:
        channel = mb.principal_channel_of(addr)
    except Exception as exc:  # noqa: BLE001 — an RPC that will not answer is a state, not a traceback
        return {**base, "state": "chain_unreachable",
                "reason": (f"the chain could not be asked for {addr}'s principal channel "
                           f"({type(exc).__name__}: {exc}) — this says nothing about whether the address "
                           f"has one")}
    if not channel:
        return {**base, "state": "no_principal_channel",
                "reason": (f"the chain answered: {addr} has no principal book (PrincipalChannelOf is "
                           f"empty). The address has never been seated, so there is no whoami to read — "
                           f"this is a fact about the address, not a failure of this read")}
    # COERCED IN ITS OWN GUARDED STEP, and `{channel!r}` below is deliberate. An earlier draft did the
    # coercion inside the try AND again inside its own `except` handler — so a chain client answering a
    # non-numeric channel raised the SAME exception a second time, out of the handler, out of the tool,
    # and out of `dispatch` (which catches nothing) as a 500 on the request-detail view: the one outcome
    # this tool's contract says is impossible. A handler must never re-evaluate what may have raised.
    try:
        ch = int(channel)
    except (TypeError, ValueError):
        return {**base, "state": "unreadable",
                "reason": (f"the chain returned {channel!r} as {addr}'s principal channel, which is not a "
                           f"channel id — the pointer is unusable, so no book can be derived from it")}

    # 2 · THE BOOK, derived — `book_uuid(genesis, channel)` is the canonical binding, so there is no
    # lookup table to be stale against. `unreadable`, NOT `chain_unreachable`: the chain answered the
    # question it was asked, and what failed is turning its answer into coordinates.
    try:
        book_uuid = _principal_book_uuid(mb, ch)
    except Exception as exc:  # noqa: BLE001
        return {**base, "state": "unreadable", "principal_channel": ch,
                "reason": (f"{addr}'s principal channel is {ch}, and its book uuid could not be derived "
                           f"({type(exc).__name__}: {exc})")}
    found = {**base, "principal_channel": ch, "principal_book": book_uuid}

    # 3 · THE LEAF. Sealed by the canonical builders and read with this hand's key for that book; a
    # public (plaintext) leaf is tolerated exactly as `join_flow._append_project_to_whoami` tolerates
    # one, so a pre-sealing operator still resolves.
    try:
        from content.whoami import WHOAMI_PATH  # noqa: PLC0415 — live-only
        book = stack.conversation_book(book_uuid, ch)
        # THE READER'S FRESHEN, NOT THE WRITER'S. A fresh opener starts empty until it loads the book's
        # root, so without a freshen `has_path` reports absent for a leaf that is plainly there.
        #
        # `refresh()` rather than `_ensure_current()`, and the difference is not cosmetic.
        # `_ensure_current` is the pre-WRITE freshen: it starts from the local repository projection and
        # replaces it with the chain root only when the projection is PROVABLY stale (in the chain's
        # anchored history — `content.commit_root.freshen_verdict`); a projection it cannot judge is
        # kept. That is correct for a writer, which needs its own not-yet-anchored local commits and is
        # protected by the anchor CAS. This is a long-lived READER of a book a DIFFERENT writer advances
        # (the operator re-files their own whoami; so does `join_flow` on every grant), and "cannot judge"
        # must not mean "serve the projection" here — a stale claim would miss a project granted minutes
        # ago. `refresh()` is the one written for this caller: unconditionally chain-authoritative,
        # reloading whenever the anchored root differs.
        book.refresh()
        # A FRESHEN THAT LOADED NOTHING IS NOT AN EMPTY BOOK. `refresh` returns normally when the
        # metadata read comes back empty — an unanchored root, a decode hiccup, a chain that answered
        # something that is not a dict — leaving the tree at `root_kuri = None`. `has_path` is then a
        # lookup in an empty dict: False, with no error. Reported as `no_whoami`, that renders to a
        # custodian as "this operator never published who they are" — a confident statement about a
        # person, manufactured out of a read that never happened. It is `unreadable`, which is where this
        # tool's own docstring always assigned an unanchored root.
        if getattr(book, "root_kuri", None) is None:
            return {**found, "state": "unreadable",
                    "reason": (f"{addr}'s principal book ({book_uuid}, channel {ch}) never loaded — its "
                               f"anchored root could not be read from here, so nothing can be said about "
                               f"what the book does or does not contain")}
        if not book.has_path(WHOAMI_PATH):
            return {**found, "state": "no_whoami",
                    "reason": (f"{addr}'s principal book ({book_uuid}, channel {ch}) holds no "
                               f"{WHOAMI_PATH} — the address is seated but has not published who it is")}
        try:
            leaf = book.read_record(WHOAMI_PATH)
        except Exception as sealed_exc:  # noqa: BLE001 — a public leaf cannot be unsealed; read it plaintext
            # THE FALLBACK MUST NOT SWALLOW THE FAILURE IT IS STANDING IN FOR. A sealed read fails for two
            # very different reasons: the leaf is plaintext (the pre-sealing operator this arm exists for),
            # or the seal would not open (wrong key, corrupt blob, hash mismatch). Only the first has a
            # plaintext leaf waiting behind it. An earlier draft ran the public read unconditionally and
            # reported whatever came back — so a book whose whoami could not be unsealed AT ALL rendered as
            # `answered` with an empty claim: the one shape this tool's five states exist to make
            # impossible. If the plaintext arm does not produce an object, the SEALED error is the real
            # one and is what gets named.
            import json  # noqa: PLC0415 — only this arm needs it
            try:
                leaf = json.loads(book.read_public(WHOAMI_PATH))
            except Exception:  # noqa: BLE001 — not a plaintext leaf either
                leaf = None
            if not isinstance(leaf, dict):
                return {**found, "state": "unreadable",
                        "reason": (f"{addr}'s whoami leaf at {book_uuid} would not unseal "
                                   f"({type(sealed_exc).__name__}: {sealed_exc}), and it is not a "
                                   f"plaintext leaf either")}
    except KeyError as exc:
        # `key_for` RAISES for a book this deployment's keyring never recorded (the no-default-fallback
        # hardening) — named separately because the repair is "record the key", which no other arm's
        # wording would send an operator to.
        return {**found, "state": "unreadable",
                "reason": (f"{addr}'s whoami could not be unsealed: this hand's keyring holds no content "
                           f"key for book {book_uuid} ({exc!r}). The claim is unreadable from here; the "
                           f"address's seats and roles are still readable from the ledger and the chain")}
    except Exception as exc:  # noqa: BLE001 — network, root, unseal, parse: one leaf, five ways
        return {**found, "state": "unreadable",
                "reason": (f"{addr}'s whoami leaf at {book_uuid} could not be read "
                           f"({type(exc).__name__}: {exc})")}

    if not isinstance(leaf, dict):
        # The sealed read SUCCEEDED and handed back something that is not an object. `_whoami_claim` maps
        # that to `{}`, which under `answered` would render as an operator who published an empty identity
        # rather than as a leaf nobody can interpret.
        return {**found, "state": "unreadable",
                "reason": (f"{addr}'s whoami leaf at {book_uuid} is a {type(leaf).__name__}, not a whoami "
                           f"object")}
    claim = _whoami_claim(leaf, addr)
    declared = claim.get("operator_address")
    return {**found, "state": "answered", "whoami": claim,
            # Absent when the leaf declares no address at all — a check that could not run must not
            # render as one that passed.
            **({"address_matches": declared == addr} if declared else {}),
            "reason": None}



@tool("list_pool")
def list_pool(ctx: Any, *, inventory_book_uuid: Optional[str] = None,
              inventory_channel: Optional[Any] = None) -> dict:
    """The CHANNEL POOL (docs/namespaces-and-channel-pool-plan.md §7): every book registration the ledger
    holds as `pooled` — channels that never held anything, released to be reused before a new channel is
    made. Lowest channel first (the order `create_book` takes them in). A read: no signer, no keyring."""
    _s, inv, routed, stamp = _ledger(ctx, "list_pool", inventory_book_uuid=inventory_book_uuid,
                                     inventory_channel=inventory_channel)
    if routed:
        return routed
    books = sorted(({"book_uuid": r.get("book_uuid"), "channel_id": r.get("channel_id"),
                     "purpose": r.get("purpose") or "", "from_project": r.get("project_id")}
                    for r in inv.list_book_registrations() if r.get("status") == "pooled"),
                   key=lambda b: (b["channel_id"] is None, b["channel_id"] or 0))
    return {"tool": "list_pool", "ledger": stamp, "books": books}
