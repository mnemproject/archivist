"""create_project — the recipe that creates a PROJECT (the unit of directed work), NOT an application.

Historically a "project" was created by running the APPLICATION recipe (`app_flow.create_app` →
`app_install.install_app`), which conflates a project (the unit of work) with an application (a
distributable): it forks a code book, mints a data book, AND wires an app_runtime + a testnet host + the
shared data gate + an infra ledger entry. A plain project needs none of that runtime machinery — it needs a
project record and two books (code + data), each registered to the project.

`create_project` is that lighter recipe. It:

  0. REGISTERS the project (`kind="project"`) — the owning entity every book is attributed to (mirrors how
     `install_app` files its project first, but kind=project rather than kind=application);
  1. provisions the project's CODE book per `codebook_source` (empty / template / fork);
  2. provisions the project's DATA book;
  3. registers BOTH books (`book_registration`, purpose "code" / "data") — filed grouped by the inventory's
     `file_book_registration` (via `provision_book`'s `app_id`/`purpose` auto-registration → `register_book`).

CODEBOOK SOURCE — the flexible bit (the whole point of this recipe):

  • "empty"    → a FRESH, EMPTY code book (`provision_book` with no fork source). The operator loads code
                 into it later. The new capability create_app never had.
  • "template" → fork the custodian's DEFAULT bootstrap template (or an explicit `template_id`) — today's
                 create_app behavior (`resolve_fork_source(template_id=…)` → fork).
  • "fork"     → fork a CHOSEN source book (`source_book_uuid`+`source_channel_id`). "Fork this particular
                 book" and "select any available book" are the SAME code path — both supply a chosen uuid.

RESOLUTION when `codebook_source` is not given: the operator's request value → the custodian's configured
default (`custodian_default_codebook_source`) → the FALLBACK `"template"` — which degrades to `"empty"` when
nothing NAMED a template and the custodian has no default bootstrap_template (an unseeded project beats a
refusal nobody asked for).

Chain/book-side only, so this stays testable over a chain double (the same discipline as `app_flow`)."""
from __future__ import annotations

from typing import Any, Optional

CODEBOOK_SOURCES = ("empty", "template", "fork")


def resolve_codebook_source(request_value: Optional[str] = None,
                            custodian_default: Optional[str] = None) -> str:
    """The codebook-source resolution cascade: the operator's request value → the custodian's configured
    default → the FALLBACK `"template"` (the starter template — a sensible default that always produces a
    usable code book). Validates the result against the closed vocabulary.

    `custodian_default` is passed in by the caller for now. TODO(custodian-default-codebook-source): read the
    custodian's configured default off the custodian PRINCIPAL record (a `principal.default_codebook_source`
    field), mirroring how `bootstrap_template.resolve_default_template` reads
    `principal.default_bootstrap_template` — so the custodian names their default once on their principal
    rather than every caller threading it through. Until that principal field exists, the caller supplies it."""
    source = request_value or custodian_default or "template"
    if source not in CODEBOOK_SOURCES:
        raise ValueError(f"codebook_source={source!r} not in {CODEBOOK_SOURCES}")
    return source


def _active_project(inv: Any, project_id: str) -> Optional[dict]:
    """The ACTIVE project record for `project_id` in `inv`, or None. Reads `list_projects()` +
    `project_id_of` (normalizes native `project` and legacy `application` records), exactly as the
    calling tool's gates do."""
    from physical.app_registry import project_id_of

    for p in inv.list_projects():
        if project_id_of(p) == project_id and p.get("status", "active") == "active":
            return p
    return None


def existing_project_books(inv: Any, project_id: str, *, purposes: tuple) -> dict:
    """The project's already-registered ACTIVE book per purpose — `{purpose: registration | None}` — the
    lookup `create_project` runs BEFORE provisioning so a re-run ADOPTS what already exists instead of
    minting a duplicate. Registrations are read under BOTH derived project uuids
    (`project_uuid_candidates`: the new `project:` seed and the legacy `application:` seed), deduped by
    book_uuid.

    REGISTRATIONS CARRYING AN `origin_request` ARE EXCLUDED. `purpose` is requester-supplied free text on a
    `create_book` request, and a caller-controlled value must not participate in a dedup identity: an owner
    who filed `create_book` with `purpose="data"` into project P would otherwise have that book adopted as
    P's structural DATA book by a later `new_project` re-drive — seated, reported as `data_book`, and (since
    `needs_seed` is False for data) never shape-checked. `origin_request` is the discriminator that costs
    nothing: the recipe's OWN books are registered through `provision_book` → `register_book` with NO stamp,
    while every book the `create_book` TOOL makes for a request carries the fulfilled request's uuid — and
    both live create_book paths (the console approve and the autoapprover) always pass one. So the recipe
    adopts only books it could itself have made. (Gate finding M2 on #411.)

    RAISES ValueError when more than one active registration carries the same purpose — adopting "the"
    code/data book is then ambiguous, and guessing could hand back the wrong book. The calling tool
    pre-checks with this same function and returns a routed refusal, so a raise here marks a caller that
    skipped the gate."""
    from physical.app_registry import project_uuid_candidates

    regs: list = []
    seen: set = set()
    for pu in project_uuid_candidates(project_id):
        for r in inv.list_book_registrations(pu):
            bu = r.get("book_uuid")
            if not bu or bu in seen:
                continue
            seen.add(bu)
            if r.get("origin_request"):
                continue          # a request-fulfilment book, not one of the recipe's own — see above
            regs.append(r)
    out: dict = {}
    for purpose in purposes:
        matches = [r for r in regs
                   if r.get("purpose") == purpose and r.get("status", "active") == "active"]
        if len(matches) > 1:
            raise ValueError(
                f"project {project_id!r} has {len(matches)} active {purpose!r} book registrations "
                f"({[r.get('book_uuid') for r in matches]}) — adopting one is ambiguous; reconcile the "
                f"ledger before re-running create_project")
        out[purpose] = matches[0] if matches else None
    return out


def _keyed(stack: Any, book_uuid: str) -> bool:
    """Has the book a content key: in the ring, the saved keyring or the escrow (`Stack.find_book_key`)? RAISES when that
    cannot be told. A single-key ring resolves everything to its one key, which is right: the book IS readable."""
    find = getattr(stack, "find_book_key", None)
    if find is not None and getattr(stack, "keyring", None) is not None:
        return find(book_uuid) is not None
    try:
        (stack.keyring.key_for(book_uuid) if getattr(stack, "keyring", None) is not None
         else stack.key_for(book_uuid))
        return True
    except KeyError:
        return False


def _verify_adopted_book(stack: Any, label: str, reg: dict, *, needs_seed: bool,
                         project_id: str) -> bool:
    """Is the registered book WHOLE enough to adopt? Returns whether its content key is present
    (False ⇒ the caller may safely re-mint — see below). Raises ValueError when adoption would hand over
    a broken book; the calling tool pre-gates the ledger-level cases, and these book-level ones surface
    as a loud, precise failure rather than a silent success.

    The checks exist because a project book is registered AT BIRTH (before its mint and its seed):
      * anchored content + NO key in the keyring, saved or in escrow → a LOST KEY. Nothing here can recover it; refuse.
      * `needs_seed` (the codebook_source expects a template/fork seed) + NO anchored root → the original
        run crashed mid-seed; adopting would deliver an EMPTY book as if it were the fork. Refuse.
      * no key + no content → the crash landed between the registration and the mint; nothing was ever
        sealed, so a fresh mint loses nothing. Return False and let the caller re-mint."""
    bk, ch = reg["book_uuid"], int(reg["channel_id"])
    root = stack.mnembook.channel_custodian_metadata(ch)
    keyed = _keyed(stack, bk)
    if not keyed and root:
        raise ValueError(
            f"project {project_id!r}'s {label} book {bk} (ch{ch}) has anchored content but no key in the "
            f"keyring or the escrow — a lost key; adopting it would hand over an unreadable book. Recover the keyring "
            f"or retire the registration before re-running create_project")
    if needs_seed and not root:
        # UNBORN AND OWED A SEED — the earlier run died between the book's creation and its seed. This used
        # to raise, telling a human to "re-seed it or retire the registration": custodian surgery, by hand,
        # for every crash in that window, and the operator's project stuck until someone performed it.
        # The re-drive can finish what it started (the caller seeds THIS book rather than adopting it
        # empty), so this reports the state instead of refusing it. The bar it must not fall below is
        # unchanged: an EMPTY book is never delivered as though it were the fork.
        return "seed-me"
    return keyed


def create_project(stack: Any, *, project_id: str, owner: Optional[str], custodian: str, signer: Any,
                   committed_at: str, codebook_source: Optional[str] = None,
                   template_id: Optional[str] = None, source_book_uuid: Optional[str] = None,
                   source_channel_id: Optional[int] = None,
                   custodian_default_codebook_source: Optional[str] = None,
                   inventory: Any = None,
                   shared_index_endpoint: Optional[str] = None, shared_media_endpoint: Optional[str] = None,
                   data_book_purpose: str = "data",
                   namespace_channel: Optional[int] = None) -> dict:
    """Create a project: its `project` record + a code book (per `codebook_source`) + a data book, with both
    books registered to the project. Returns the code + data book coordinates and the resolved source.

    `codebook_source` ∈ {"empty","template","fork"} (None → resolve via
    `custodian_default_codebook_source` → "template"). `template_id`/`source_book_uuid`+`source_channel_id`
    feed the template/fork paths. `shared_index_endpoint`/`shared_media_endpoint` are accepted for signature
    parity with the app recipe + a future data-gate wiring; a bare project files no runtime/data-gate today
    (docs: a project is lighter than an application).

    The custodian is the books' configurator (seated automatically by `provision_book`); `owner` (the
    operator) is seated as a writer on both books so they can push code + write data.

    `inventory` is the OPEN inventory book to file the project + registrations into. Pass it whenever the
    stack may not carry inventory coordinates — which is ALWAYS true of the deployed custodian hand. Omit
    it only when `stack` was built with them (local/CLI callers, and the tests).

    ADOPT-OR-COMPLETE (self-idempotent on `project_id`): before provisioning ANYTHING the recipe reads the
    ledger — an ACTIVE project record skips the re-file, and an ACTIVE book registration per purpose
    (code / data) ADOPTS that book's coordinates instead of minting a second one; only the missing pieces
    are provisioned. So an at-least-once re-drive of the same fulfilment (a Cloud Tasks retry whose first
    run's outcome record was lost) CONVERGES on the artifacts the first run made, and a run that crashed
    mid-recipe (project filed, a book missing) is COMPLETED by the retry rather than burning the id. A book whose channel
    was made and never registered is found by its note in the ledger (`bootstrap.making`), or the retry refuses. The
    project_id is the right dedup key because it IS the project's identity: `project_uuid` is
    uuid5-derived from it, one id names one project by design, and the calling tool derives an absent id
    deterministically (`derive_project_id`). Ownership is NOT checked here — the calling tool's gate
    refuses a requester adopting someone else's id before the recipe runs. The summary's `adopted` list
    names what was adopted (empty on a fresh create).

    ADOPTION IS VERIFIED, NOT ASSUMED (gate findings on this change's review). A project book is
    registered AT BIRTH — `provision_book` → `create_book(app_id=…)` files the `book_registration`
    BEFORE the key mint and BEFORE the fork seed — so a registration alone does not prove the book is
    whole, and the ownership verdict keys on the project RECORD, which can be lost independently of the
    registrations. So, before adopting, the recipe REFUSES (raises ValueError — the calling tool
    pre-gates the same reads into routed refusals) when: the ledger is INCONSISTENT (active registrations
    but no active project record — there is no owner to verify an adoption against); an adopted book has
    anchored content but NO key in the keyring (a lost key — adopting it would hand over an unreadable
    book); or a code book that a template/fork source expects to be SEEDED has no anchored root (the
    original run crashed mid-seed — adopting it would hand over an empty book as if it were the fork).

    NAMESPACE (NS2a). With `namespace_channel`, the project lives in that namespace: its record carries it,
    and both books are placed under it on chain (`channel_parent_set`) the moment each channel exists, their
    registrations carrying it with a `role` (`repo` for the code book, `volume` for the data book). The
    CALLING TOOL resolves the namespace and checks it is active in the ledger and marked on chain; the
    recipe refuses (ValueError, before any write) only what it alone can see: a standing project record
    filed under a DIFFERENT namespace (or none), or an adopted book that sits under another parent on
    chain. An adopted book still at the root is placed, and its registration re-filed, in the repair step.
    The one defect it REPAIRS itself is an unkeyed, contentless book (the first run crashed in the
    instant between the registration and the mint): nothing was ever sealed, so a fresh mint loses
    nothing — re-minted books are listed in the summary's `re_minted`."""
    from physical.app_registry import PROJECT_LOCAL_TYPE, build_project, project_uuid

    from . import making
    from .app_flow import resolve_fork_source
    from .app_install import _ensure_local_type

    # The inventory to file into. An explicit `inventory` wins — the caller OPENS the book from its
    # coordinates and hands it over, exactly as `respond_to_request` does via `_live_request_book`
    # (custodian_toolbox/tools/governance.py) and as the autoapprover's `api._book` does. That is the
    # pattern that WORKS from a deployed hand: `custodian_toolbox.livestack.build_live_stack` takes no
    # inventory coordinates at all and `bootstrap.plan.default_config` defaults `inventory_channel_id`
    # to None, so `stack.inventory` there addresses NO channel — every write against it fails
    # `ChannelNotFound`. Falling back to `stack.inventory` keeps every local/CLI caller (which builds a
    # fully-configured stack) working unchanged.
    inv = inventory if inventory is not None else stack.inventory
    source = resolve_codebook_source(codebook_source, custodian_default_codebook_source)
    writers = [owner] if (owner and owner != custodian) else ()

    # 0a · READ THE LEDGER FIRST — what does this project already have? An active registration per purpose
    #      is ADOPTED below instead of provisioned again (raises on an ambiguous purpose — the calling
    #      tool pre-gates that into a routed refusal). Pure reads; nothing is written yet.
    project_record = _active_project(inv, project_id)
    existing = existing_project_books(inv, project_id, purposes=("code", data_book_purpose))
    adopt_code, adopt_data = existing.get("code"), existing.get(data_book_purpose)
    adopted = [label for label, reg in (("code", adopt_code), ("data", adopt_data)) if reg is not None]
    roles = {"code": "repo", "data": "volume"}

    # 0a1 · A NAMESPACE THE STANDING ARTIFACTS CONTRADICT is refused before anything is written: re-filing the
    #       record (or adopting a book) under a namespace it was never in would move a project by side effect.
    if namespace_channel is not None:
        namespace_channel = int(namespace_channel)
        if project_record is not None and project_record.get("namespace_channel") != namespace_channel:
            raise ValueError(
                f"project {project_id!r} is already filed under namespace channel "
                f"{project_record.get('namespace_channel')!r}, not ch{namespace_channel} — moving a project is "
                f"place_in_namespace/set_project_namespace, by hand; nothing was written")
        for label, reg in (("code", adopt_code), ("data", adopt_data)):
            if reg is None:
                continue
            parent = stack.mnembook.channel_parent(int(reg["channel_id"]))
            if parent not in (None, namespace_channel):
                raise ValueError(
                    f"the adopted {label} book of {project_id!r} (ch{reg['channel_id']}) sits under ch{parent} "
                    f"on chain, not under the namespace ch{namespace_channel} — look before moving it; nothing "
                    f"was written")

    # 0a2 · NEVER adopt against an INCONSISTENT ledger. The ownership verdict (the calling tool's gate 3)
    #       keys on the project RECORD; the adoption keys on the REGISTRATIONS. When registrations are
    #       active but the record is not, there is no owner to verify the adoption against — proceeding
    #       would file a fresh record for THIS caller and hand them books that may be someone else's.
    #       Refuse loudly; the calling tool pre-gates this same condition into a routed refusal.
    if adopted and project_record is None:
        raise ValueError(
            f"project {project_id!r} has active book registrations "
            f"({[r['book_uuid'] for r in (adopt_code, adopt_data) if r]}) but no active project record — "
            f"an inconsistent ledger (no owner to verify an adoption against); reconcile it before "
            f"re-running create_project")

    # 0a3 · VERIFY each adopted book is WHOLE (registration happens at BIRTH, before the mint and the
    #       seed — see `_verify_adopted_book`). A missing key on a contentless book is the one defect the
    #       retry repairs itself (re-mint below); the unrecoverable shapes raise here, before any write.
    re_minted: list = []
    # `code_state` is the verdict, not just a boolean: `"seed-me"` says the book is whole but UNBORN and
    # owed its seed, which step 2 supplies rather than refusing. Truthy, so it never re-mints — the key is
    # there and re-minting over sealed content is a different (and much worse) repair.
    code_state: Any = None
    if adopt_code is not None:
        code_state = _verify_adopted_book(
            stack, "code", adopt_code, needs_seed=(source != "empty"), project_id=project_id)
        if not code_state:
            re_minted.append("code")
    if adopt_data is not None and not _verify_adopted_book(
            stack, "data", adopt_data, needs_seed=False, project_id=project_id):
        re_minted.append("data")

    # 0b · RESOLVE THE FORK SOURCE next — a READ, and the only step that can fail for reasons outside this
    #     recipe's control (no such template_id, no default template configured, a source book that isn't
    #     filed). It MUST precede the project record, because filing that record is irreversible: a failure
    #     after the write left the project filed with NO books. (Gate finding G2 on #405. Since the
    #     adopt-or-complete read above, a burnt id is RECOVERABLE — a re-run completes the missing books —
    #     but the reorder still makes the common, operator-fixable template failure cost nothing.)
    #     Skipped when the code book is ADOPTED AND WHOLE — nothing will be forked into a book that
    #     already has its contents. An adopted book that is UNBORN (`code_state == "seed-me"`: the earlier
    #     run died between its creation and its seed) is the exception: that book IS about to be forked
    #     into, so its source has to be resolved here like any other.
    src: "Optional[tuple]" = None
    source_note: Optional[str] = None
    if adopt_code is None or code_state == "seed-me":
        if source == "template":
            try:
                src = resolve_fork_source(stack, template_id=template_id, inventory=inv)
            except ValueError as e:
                named = bool(template_id or codebook_source or custodian_default_codebook_source)
                if named or "no default bootstrap_template" not in str(e):
                    raise
                # NOBODY named "template" — it was `resolve_codebook_source`'s own fallback, and this
                # custodian has configured no default template. Refusing here sent a plain "give me a
                # project" ask (the Reading Room's new_project with no codebook knob) into a 400 the
                # operator could not act on (mummai, 2026-09-11: "no default bootstrap_template configured
                # — name a template_id or a source book"). An EMPTY code book is the honest default: the
                # operator asked for a project, not for a seed. A source anyone NAMED still fails loudly.
                source, src = "empty", None
                source_note = ("codebook_source fell back to 'empty': nothing named a source and this "
                               "custodian has no default bootstrap_template")
                if adopt_code is not None:
                    # an earlier run's own empty book: with no source it is owed no seed. Judged again as an empty
                    # one, so it is adopted as it stands, and given a key if it never got one.
                    code_state = _verify_adopted_book(stack, "code", adopt_code, needs_seed=False,
                                                      project_id=project_id)
                    if not code_state:
                        re_minted.append("code")
                    source_note += ("; the code book an earlier run made is empty (if that run named a source, name it "
                                    "again to fill the book)")
        elif source == "fork":
            src = resolve_fork_source(stack, source_book_uuid=source_book_uuid,
                                      source_channel_id=source_channel_id, inventory=inv)

    # 0c · A BOOK AN EARLIER TRY MADE AND NEVER REGISTERED (the window before its registration) is finished, or this refuses
    #      (`making.MakingRefused`) here, before anything is written.
    makings: dict = {}
    if making.keeps_notes(inv):
        for label, purpose, reg in (("code", "code", adopt_code), ("data", data_book_purpose, adopt_data)):
            if reg is None:
                makings[label] = {"making": making.look(
                    inv, stack.mnembook, f"project:{project_id}:{label}", me=custodian, requester=owner or custodian,
                    signer=signer, parent=namespace_channel, seats=(custodian, *writers),
                    readers=(getattr(stack, "triage_agent", None),), once=False,
                    done=lambda purpose=purpose: existing_project_books(inv, project_id, purposes=(purpose,))[purpose])}

    # K2 D3 — a stack that cannot escrow the keys this mints refuses BEFORE the project record is filed.
    mints = adopt_code is None or adopt_data is None or re_minted or (
        code_state == "seed-me" and not _keyed(stack, adopt_code["book_uuid"]))
    if mints and hasattr(stack, "require_escrow"):
        stack.require_escrow("create_project")

    # 1 · REGISTER THE PROJECT (kind="project") — the owning entity both books are attributed to.
    #     `register_book` (invoked by `provision_book`'s app_id path below) requires an ACTIVE project to
    #     exist in the inventory, so this must precede the book provisions. SKIPPED when the record is
    #     already active — a re-file would supersede the standing record (e.g. its owner) for no benefit.
    if project_record is None:
        _ensure_local_type(inv, "project", inv.define_project_type, signer=signer,
                           committed_at=committed_at, type_doc=PROJECT_LOCAL_TYPE)
        inv.file_project(build_project(project_id, project_id, kind="project", owner=owner,
                                       namespace_channel=namespace_channel),
                         signer=signer, committed_at=committed_at)

    def _ns_kw(label: str) -> dict:
        return {**({"namespace_channel": namespace_channel, "role": roles[label]}
                   if namespace_channel is not None else {}), **makings.get(label, {})}

    # 2 · the CODE book: ADOPT the registered one, else provision per `codebook_source`. `provision_book`'s
    #     `app_id`+`purpose` register a fresh book to the project (grouped `book_registration`,
    #     purpose="code") in one uniform call.
    forked_from: Optional[dict] = None
    minted_to_seed: list = []          # never minted again by the repair below: the seed is sealed under this key
    if adopt_code is not None and code_state == "seed-me":
        # the crashed-mid-seed repair: the book exists and is missing its contents, which this run can supply. The
        # earlier run may have died before its key or its seats too; the book holds nothing, so both are safe to make.
        src_book, src_ch = src
        code_ch, code_book = int(adopt_code["channel_id"]), adopt_code["book_uuid"]
        if not _keyed(stack, code_book):
            stack.mint_book_key(code_book)
            minted_to_seed = ["code"]
        stack.add_actant(code_ch, custodian, signer=signer)
        stack.provision_book(custodian, signer=signer, committed_at=committed_at,
                             into_book=(code_ch, code_book),
                             source_book_uuid=src_book, source_channel_id=src_ch)
        forked_from = {"book_uuid": src_book, "channel_id": src_ch}
    elif adopt_code is not None:
        code_ch, code_book = int(adopt_code["channel_id"]), adopt_code["book_uuid"]
        # `forked_from` is unknowable for an adopted book (the registration does not record it) — None.
    elif source == "empty":
        # a FRESH, EMPTY code book — NO fork source, so `provision_book` creates the channel + uuid + its own
        # minted key + the seats and STOPS (step 5's fork-seed is skipped when no source is given); the book
        # starts empty and the operator loads it later.
        code_ch, code_book, _ck = stack.provision_book(
            custodian, signer=signer, committed_at=committed_at, writers=writers,
            app_id=project_id, purpose="code", inventory=inv, **_ns_kw("code"))
    else:
        # resolved in step 0b, BEFORE the project record — see the note there.
        src_book, src_ch = src
        code_ch, code_book, _ck = stack.provision_book(
            custodian, signer=signer, committed_at=committed_at, writers=writers,
            source_book_uuid=src_book, source_channel_id=src_ch,
            app_id=project_id, purpose="code", inventory=inv, **_ns_kw("code"))
        forked_from = {"book_uuid": src_book, "channel_id": src_ch}

    # 2 · the DATA book — adopt the registered one, else a fresh empty book under the project
    #     (purpose="data"), registered the same way.
    if adopt_data is not None:
        data_ch, data_book = int(adopt_data["channel_id"]), adopt_data["book_uuid"]
    else:
        data_ch, data_book, _dk = stack.provision_book(
            custodian, signer=signer, committed_at=committed_at, writers=writers,
            app_id=project_id, purpose=data_book_purpose, inventory=inv, **_ns_kw("data"))

    # 3 · REPAIR adopted books, both idempotent:
    #     * RE-MINT the key of an adopted book that `_verify_adopted_book` proved unkeyed AND contentless
    #       (the crash landed between the birth-registration and the mint; nothing was ever sealed, so a
    #       fresh mint loses nothing). `mint_book_key` auto-persists when the stack has `keyring_paths`;
    #       in keyring_path mode the calling tool's `save_keyring(keyring_path)` persists it right after.
    #     * RE-ASSERT THE SEATS (idempotent `add_actant` — a no-op when already seated): registration also
    #       precedes the seats, so a crash between them leaves a registered-but-unseated book.
    #     On the common adopt (a fully-successful first run) these are cheap already-done no-ops.
    for label, ch, bk in (("code", code_ch, code_book), ("data", data_ch, data_book)):
        if label in re_minted:
            stack.mint_book_key(bk)
        if label in adopted:
            for w in (custodian, *writers):
                stack.add_actant(ch, w, signer=signer)
            # an adopted book still at the root (the first run predates the namespace, or died between the
            # channel and its parent) is PLACED now, and its registration re-filed to say so — gate 0a1 has
            # already refused one under another parent.
            if namespace_channel is not None:
                if stack.mnembook.channel_parent(ch) is None:
                    stack.mnembook.set_channel_parent(ch, namespace_channel, signer=signer)
                reg = adopt_code if label == "code" else adopt_data
                if reg.get("namespace_channel") != namespace_channel or reg.get("role") != roles[label]:
                    stack.register_book(bk, ch, project_id, signer=signer, committed_at=committed_at,
                                        purpose=reg.get("purpose") or ("code" if label == "code"
                                                                       else data_book_purpose),
                                        inventory=inv, origin_request=reg.get("origin_request"),
                                        origin_requester=reg.get("origin_requester"),
                                        namespace_channel=namespace_channel, role=roles[label],
                                        # O17 R3: re-placing an archived book keeps it archived
                                        lifecycle=reg.get("lifecycle"), history=reg.get("history"))

    return {
        "project_id": project_id, "project_uuid": project_uuid(project_id),
        **({"namespace_channel": namespace_channel} if namespace_channel is not None else {}),
        "codebook_source": source,
        **({"codebook_source_note": source_note} if source_note else {}),
        "code_book": {"book_uuid": code_book, "channel_id": code_ch, "branch": "main"},
        "data_book": {"book_uuid": data_book, "channel_id": data_ch, "purpose": data_book_purpose},
        "forked_from": forked_from,
        "adopted": adopted,
        "re_minted": re_minted + minted_to_seed,
    }


__all__ = ["create_project", "existing_project_books", "resolve_codebook_source", "CODEBOOK_SOURCES"]
