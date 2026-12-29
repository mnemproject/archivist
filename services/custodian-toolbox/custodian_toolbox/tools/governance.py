"""Governance fulfilment tools — the deterministic hands for graduated request kinds.

These are the tools the custodian CONSOLE drives on a human approve-click, and that the AUTOAPPROVER /
custodian loop can dispatch for delegable kinds — the same registry, one composition per kind, no
intelligence. Each tool wraps an EXISTING, tested archivist fulfilment composition against the injected
`ToolContext`, so behavior is identical whether it runs in-process (loop) or behind the mnem-cloud HTTP
wrapper (console).

  * `join_project` — an operator JOINS a project (existing, or their personal `op-<addr8>` default).
    Thin over the merged `bootstrap.join_flow.join_project` (docs/naming-and-taxonomy.md §2/§7/§8):
    file the `app_role`, append `{project_id, roles}` to the operator's whoami, and seat them on the
    project's CODE and DATA books at the tier the role's expansion earns on each — and, when no project
    is named, create the personal default first.
  * `respond_to_request` — the custodian ANSWERS / DECLINES / REPORTS ON a request on its own request-book
    leaf (the console REJECT path, the close-with-a-note path, AND the success path that tells the operator
    what a fulfilment produced). Builds the answered yObj via `physical.requests.respond_to_request`
    (preserving uuid/created_at/kind/target/requester, adding `response`/`responded_at` + a terminal
    `status`) and re-files it at the SAME date-shard leaf via the request book's
    `PrincipalBook.file_request` — the version trail there is the audit log. Then, via the optional
    `deliver_response` seam, DELIVERS that answer into the requester's OWN book — the leaf is sealed to the
    request book's content key, which a remote requester does not hold, so without delivery the answer
    exists nowhere they can read it.
  * `share_discovery` — the custodian answers a `discover` ask with the human's HAND-PICKED subset of
    project/book coordinates, SEALED into the operator's own principal book (`content.correspondence`'s
    `discovery_response` shape via `bootstrap.correspondence_delivery.DiscoveryDeliverer`), then closes the
    ask on the request book with a COUNT — never the coordinates. It reads no ledger and no chain: it
    delivers exactly the list it was given, which is how the design's curation principle is enforced in
    code rather than merely intended (docs/join-discovery-design.md).
  * `create_book` — a project-scoped book for a requester: the membership GATE (owns the owning
    project, OR holds an ACTIVE book-creating `app_role` on it — owner / editor / committer /
    code-editor / data-editor; `join_project`'s default `reviewer` is read-side and does not pass) → create book (custodian =
    configurator) → mint + persist key → writer grant → register_book + key custody → deliver key or
    defer the seal. Mirrors the autoapprover's execute._create_book against the raw Stack; delivery is
    an optional injected seam.
  * `create_project` — the `new_project` request kind's fulfilment: the GATES (reserved id / already-
    exists / no way to persist the minted keys) → `bootstrap.project_flow.create_project` (the project
    record + a code book per `codebook_source` + a data book) → PERSIST the keyring (two books, two
    minted keys) → key custody records → deliver both keys or defer the seals.

  * `set_project_owner` — the custodian REPAIR for a project record filed before `create_project` stamped
    an `owner`: it fills that absent field and re-files the record otherwise verbatim. An ownerless project
    is one nobody can pass `create_book`'s membership gate for AS AN OWNER — a member holding an active
    book-creating `app_role` still passes, so the operator-side remedy is a role grant and the record-side
    repair is this tool. It fills a blank and refuses to overwrite one: changing a present owner transfers
    the project rather than repairing it.

  * `archive_project` / `activate_project` — a project's lifecycle (organization build plan O10, C1): the
    manifest in its namespace's book goes `active` → `archived` and back, each with a reason in its history.
    ONLY the status and the history entry change; no seat does (the operator, 2026-12-07: an archived project's
    ACL stays as it is, and archiving changes its visibility, not who may write). Nothing is deleted.
    R4 removes them with projects; `archive` / `activate` below replace them.

  * `archive` / `activate` — a BOOK's or a NAMESPACE's lifecycle (organization build plan O17, R3; O10 as
    amended): its registration in the custodian's ledger goes `active` → `archived` and back, each with a reason
    in its `history`. ONLY the `lifecycle` and the history entry change: no seat, nothing deleted, nothing to
    restore on activate. Filed by an ACTANT of the namespace that holds it (read from the chain), or the custodian.

The autoapprover Executor delegating its SUPPORTED_KINDS to this registry (so the loop and the
console run the exact same composition) is the remaining B1 slice.

TESTABILITY: `join_project` reaches the FULL bootstrap Stack via `ctx.stack.raw` (join_flow uses
`stack.inventory` / `conversation_book` / `grant_on_book`, not this library's narrow LiveStack surface),
and the join_flow composition is resolved through the lazy `_live_join_project()` indirection so a test
can monkeypatch it to a recorder without the archivist toolchain on the path. The real composition is
already covered by the archivist `bootstrap` suite; here we assert the param mapping + the raw-stack unwrap.
"""
from __future__ import annotations

import json
import os
import re
from time import sleep as _sleep
from typing import Any, Optional

from ..registry import tool
# `_refuse_hand_stamped` comes from `tools.audit` rather than being restated, for `tools.domains`' reason:
# HAND_STAMPED_PARAMS is a growing list and a second copy is the one that will not have grown. The import
# is acyclic — `audit` reaches only `deploy`/`onboarding`, neither of which imports this module.
from .audit import _refuse_hand_stamped
from .onboarding import _now_iso

# Any whitespace ANYWHERE in an ss58 the custodian is about to write into a project's `owner` field. Not a
# `.strip()`: an inner space is as fatal as a trailing one, because the field is compared for EQUALITY by
# the membership gate and a mangled address matches no requester forever.
_WHITESPACE_RE = re.compile(r"\s")


def _live_join_project() -> Any:
    """Resolve the real `bootstrap.join_flow.join_project` composition. Lazy import (archivist runtime dep)
    kept behind this indirection so importing this module stays light AND a test can monkeypatch this
    function to inject a fake composition without `bootstrap` on the path."""
    from bootstrap.join_flow import join_project as _jp  # noqa: PLC0415 — live-only, intentionally lazy

    return _jp


def _channel_configurator(mb: Any, channel_id: int) -> Optional[str]:
    """The channel's CONFIGURATOR address, or None when the row is unreadable (or the chain double does not
    model it). NEVER raises — a caller that must refuse on doubt reads `channel_configurator_of` itself
    (`grant_book` does exactly that); a caller that falls back to the custodian key uses this."""
    try:
        if not hasattr(mb, "channel_configurator_of"):
            return None
        return mb.channel_configurator_of(int(channel_id))
    except Exception:  # noqa: BLE001 — duck-typed chain read; unreadable is None, not a fault
        return None


def _configurator_signer(ctx: Any, mb: Any, channel_id: int) -> Any:
    """THE KEY THAT SEATS on `channel_id` — resolved from every key this hand holds (`ctx.signers` via
    `ToolContext.signer_for`), never assumed to be the custodian's.

    The pallet lets exactly one address sign a channel's ACL adds: `channel.configurator`. On a FOUNDED
    tenant that is the custodian for every book it made; on an IMPORTED one it need not be (mummai's project
    books are configured by a session runtime key), and a seat signed by the wrong key is `CallForbidden`.

    Returns `ctx.signer` when the configurator IS this hand's signer or could not be read (the pre-existing
    fall-back behaviour), the HELD keypair when the configurator is another address this hand holds, and
    `None` when the configurator is another address this hand does NOT hold — so a caller can either fall
    back (`... or ctx.signer`) or refuse naming the address."""
    conf = _channel_configurator(mb, channel_id)
    ours = getattr(ctx.signer, "ss58_address", None)
    if not conf or conf == ours:
        return ctx.signer
    return ctx.signer_for(conf) if hasattr(ctx, "signer_for") else None


def _resolve_operator_principal(stack: Any, operator: str) -> tuple[str, int]:
    """Resolve `operator`'s principal-book coords `(book_uuid, channel)` FROM CHAIN — the on-chain
    `PrincipalChannelOf` map + the canonical `book_uuid(genesis, channel)` binding (no lookup table),
    the same resolution the autoapprover deliverers use. The custodian CONSOLE can't do this (it holds
    no chain client — it delegates to this toolbox), so join_project resolves it here when the caller
    doesn't supply the coords. Raises if the operator has no principal book yet (not seated)."""
    from content.book_id import book_uuid as _canonical  # noqa: PLC0415 — pure, lazy

    mnembook = stack.mnembook
    channel = mnembook.principal_channel_of(operator)
    if not channel:
        raise ValueError(f"join_project: operator {operator} has no principal book on chain "
                         f"(PrincipalChannelOf is empty) — seat the operator before assigning a project")
    return _canonical(mnembook.genesis_hash(), int(channel)), int(channel)


def _open_ledger_from_coords(stack: Any, *, inventory_book_uuid: Optional[str],
                             inventory_channel: Any) -> tuple[Any, Optional[str]]:
    """Open the custodian's LEDGER (ch1 principal/inventory book) from EXPLICIT coordinates — the ONE
    standardized way every governance tool selects the ledger it writes into. Returns
    `(opened_inv | None, coord_error | None)`:
      * an opened `conversation_book` when usable coords are given (the deployed-hand path),
      * `(None, None)` when NEITHER coord is given — the caller resolves the ledger some other way, and
        every caller here now tries the ESTATE's configured book first (`reads.open_estate_ledger`,
        `MNEM_INVENTORY_BOOK_UUID` / `MNEM_INVENTORY_CHANNEL`), leaving `stack.inventory` as a last resort
        valid ONLY for a local/CLI stack that carries real inventory coords,
      * `(None, reason)` when the coords are HALF-given or the channel is unusable — a routed refusal.

    FAIL CLOSED, both halves or neither. The deployed custodian hand's `stack.inventory` addresses channel
    0 — `livestack.build_live_stack` takes no inventory coords and `plan.default_config` leaves
    `inventory_channel_id` None (`build_stack` reads `inventory_channel_id or 0` as the unset sentinel), so
    a SILENT fallback there fails every write on-chain with `ChannelNotFound`. A caller that names a book
    clearly MEANT to direct the write, so a missing/bad channel is a refusal, not a shrug. Channel 0 is the
    unset sentinel (ids allocate from 1), so it refuses like a missing channel. First observed on
    `create_project` (mnembyte 2026-07-27, #405); the SAME gap sank `join_project` (mnembyte 2026-08-05),
    which is why this selection is factored here and shared rather than re-inlined per tool."""
    if inventory_channel is not None and not inventory_book_uuid:
        return None, (f"inventory_channel={inventory_channel!r} was given without an "
                      f"inventory_book_uuid — refusing rather than silently falling back to the "
                      f"stack's default ledger")
    if inventory_book_uuid:
        _ch = None
        if inventory_channel is not None:
            try:
                _ch = int(inventory_channel)
            except (TypeError, ValueError):
                _ch = None
        if _ch is None or _ch <= 0:
            return None, (f"inventory_book_uuid={inventory_book_uuid!r} was given without a usable "
                          f"inventory_channel (got {inventory_channel!r}) — refusing rather than "
                          f"silently falling back to the stack's default ledger")
        return stack.conversation_book(inventory_book_uuid, _ch), None
    return None, None


@tool("join_project")
def join_project(ctx: Any, *, operator: str, custodian: str,
                 operator_principal_book: Optional[str] = None,
                 operator_principal_channel: Optional[int] = None,
                 inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                 project_id: Optional[str] = None, project_uuid: Optional[str] = None,
                 role: Optional[str] = None, operator_book_key: Any = None,
                 committed_at: Optional[str] = None,
                 runtime_address: Optional[str] = None, shared_index_endpoint: Optional[str] = None,
                 shared_media_endpoint: Optional[str] = None, testnet_host: Optional[str] = None,
                 template_id: Optional[str] = None, project_path: str = "./join-fork.json") -> dict:
    """Fulfil an approved `join_project` request by giving `operator` a role on a project. Delegates to the
    merged `bootstrap.join_flow.join_project` against the FULL bootstrap Stack (`ctx.stack.raw`), signed
    with the custodian key (`ctx.signer`). HUMAN-gated by construction (never in the autoapprover allowlist);
    the console approve-click is the authorization, this only executes.

    `params` (the executor / console-supplied fulfilment inputs):
      - `operator`                 : the joining operator's ss58 address                              [required]
      - `custodian`                : the custodian ss58 (project book configurator / whoami custodian)[required]
      - `operator_principal_book` / `operator_principal_channel` : the operator's principal-book coords
                                     (their whoami lives here). OPTIONAL — when absent, RESOLVED FROM
                                     CHAIN from the operator ss58 (PrincipalChannelOf + canonical
                                     book_uuid), so the console (which holds no chain client) need only
                                     pass `operator`                                                    [optional]
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER — where the operator→role `app_role`
                                     record is filed and the project is RESOLVED FROM — opened from these
                                     coords. Supply them whenever the stack may not carry inventory
                                     coordinates, which is ALWAYS true of the deployed custodian hand:
                                     `build_live_stack` accepts none and `plan.default_config` leaves
                                     `inventory_channel_id` None, so `stack.inventory` addresses channel 0
                                     and every write fails ChannelNotFound (the SAME #405 gap as
                                     `create_project` — it sank a real mnembyte join_project 2026-08-05).
                                     Omit only for a local/CLI stack built with them; naming a book WITHOUT
                                     a usable channel is REFUSED (routed), never silently ignored.       [optional]
      - `project_id` / `project_uuid` : the EXISTING project to join; when BOTH absent → the operator's
                                        personal default `op-<addr8>` (created if needed). An explicitly
                                        named project that resolves to NO registered project in the ledger
                                        is REJECTED (routed), never seated onto a phantom.              [optional]
      - `role`                     : requested role — a `content.whoami.WHOAMI_ROLES` member: owner,
                                     editor, committer, code-editor, code-viewer, reviewer, deployer,
                                     data-editor, data-viewer. The custodian may override — default
                                     `reviewer` (join) / `owner` (personal). The role DECIDES THE SEATS:
                                     its expansion earns writer/reader on the project's code and data
                                     books independently (`editor` = writer on both without ownership).
                                     NOTE the default `reviewer` is READ-side: it does not
                                     pass `create_book`'s membership gate (that needs a
                                     `BOOK_CREATING_ROLES` member — owner / editor / committer /
                                     code-editor / data-editor), and the result's `reason` says so when
                                     the filed role cannot create books                                [optional]
      - `operator_book_key`        : the operator principal book's content key, for a per-book-keyed
                                     deployment (None → the stack resolves a single-key deployment)    [optional]
      - `committed_at`             : ISO timestamp (default now)                                       [optional]
      - personal-create inputs (`runtime_address`, `shared_index_endpoint`, `shared_media_endpoint`,
        `testnet_host`, `template_id`, `project_path`) — needed ONLY when no project is named (the
        personal-default create); `join_flow.join_project` raises with the exact missing list if absent.
    """
    stack = getattr(ctx.stack, "raw", ctx.stack)   # the FULL bootstrap Stack join_flow drives
    # THE LEDGER — opened from coords, the SAME standardized selection `create_project` uses. Without it,
    # `join_flow.join_project` falls to `stack.inventory` = channel 0 in the deployed hand and the first
    # ledger write (the `app_role` type def) dies with ChannelNotFound. FAIL CLOSED on half/unusable coords.
    reg_inv, _coord_error = _open_ledger_from_coords(
        stack, inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel)
    if reg_inv is None and not _coord_error:
        # NO PER-CALL COORDS → the ESTATE's configured book, the same derivation `create_book`'s gate and
        # `create_project`'s writes resolve through. Without it a deployed hand falls into join_flow's own
        # `stack.inventory` default, which is channel 0 — where the project this join names resolves to
        # nothing and the operator is told their project is not registered.
        from .reads import open_estate_ledger  # noqa: PLC0415 — call-time (reads imports this module)
        reg_inv, _coord_error = open_estate_ledger(stack, ctx)
    if _coord_error:
        return {"tool": "join_project", "status": "routed", "reason": _coord_error}
    # The operator's principal-book coords: use them if supplied, else resolve from chain (the console
    # can't — it holds no chain client). Both must end up set before join_flow appends to the whoami.
    if operator_principal_book and operator_principal_channel:
        principal_book, principal_channel = operator_principal_book, int(operator_principal_channel)
    else:
        principal_book, principal_channel = _resolve_operator_principal(stack, operator)
    jp = _live_join_project()
    # THE KEY THAT SEATS, per channel — the same resolution `grant_book` makes, which `join_project` never
    # got: its ACL adds were signed with the custodian key under a comment ASSERTING the custodian is the
    # project book's configurator. That is false on an imported tenant — mummai's ch8 is configured by
    # another key — and the pallet gates `node_added_to_channel_{actant,listener}_set` on the configurator,
    # so an approved join died `CallForbidden` (project `example-project`, role `committer`, 2026-09-11).
    # Returning None for a channel this hand holds no configurator key for makes join_flow fall back to the
    # custodian key, i.e. behave exactly as before — and `unheld` below turns the resulting chain refusal
    # into an answer that NAMES the key the seat must come from.
    mb = stack.mnembook
    unheld: dict = {}

    def seat_signer_for(channel_id: int) -> Any:
        held = _configurator_signer(ctx, mb, int(channel_id))
        if held is None:
            unheld[int(channel_id)] = _channel_configurator(mb, int(channel_id))
        return held

    # join_flow raises ValueError for every REFUSAL — an unknown named project, an operator not yet seated,
    # missing personal-create inputs, a bad role. Surface those as a routed reason (a clean decision the
    # console shows the operator), the same shape `create_project`'s gates return, rather than a 502
    # traceback. A genuine fault (ChainError, etc.) is a different type and still propagates.
    try:
        result = jp(stack, operator=operator, custodian=custodian, signer=ctx.signer,
                    committed_at=committed_at or _now_iso(),
                    operator_principal_book=principal_book,
                    operator_principal_channel=principal_channel,
                    project_id=project_id, project_uuid=project_uuid, role=role,
                    operator_book_key=operator_book_key, inventory=reg_inv,
                    runtime_address=runtime_address, shared_index_endpoint=shared_index_endpoint,
                    shared_media_endpoint=shared_media_endpoint, testnet_host=testnet_host,
                    template_id=template_id, project_path=project_path,
                    seat_signer_for=seat_signer_for)
    except ValueError as exc:
        return {"tool": "join_project", "status": "routed", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 — a chain fault, and we may know exactly WHY
        # NAME THE KEY. When a channel we tried to seat on is configured by an address this hand holds no
        # key for, the chain's `CallForbidden` has a knowable cause and a human-actionable repair. Raising
        # the bare fault is what produced the live 502 whose payload said only `CallForbidden` — true, and
        # unactionable. A fault with no such explanation still propagates, unchanged.
        if not unheld:
            raise
        ours = getattr(ctx.signer, "ss58_address", None)
        named = ", ".join(f"channel {ch} is configured by {addr or 'an address that could not be read'}"
                          for ch, addr in sorted(unheld.items()))
        return {"tool": "join_project", "status": "routed",
                "reason": (f"the join could not seat {operator} on the project's books: only a channel's "
                           f"configurator may seat on it, and {named} — this hand signs as {ours} and holds "
                           f"no key for that. Entrust the configurator key to the hand (a configurator "
                           f"secret) or seat from it directly, then re-drive this join; the app_role and "
                           f"whoami writes may already have landed and are idempotent on a re-drive"),
                "configurators": {str(ch): addr for ch, addr in sorted(unheld.items())},
                "chain_detail": [f"{type(exc).__name__}: {exc}"]}
    # SAY WHAT THE FILED ROLE CAN AND CANNOT DO. A joined member's next act is often `create_book`, whose
    # gate honours membership only at a book-creating role — and the default role here is `reviewer`, which
    # is read-side. A fulfilment answer of just "role: reviewer / joined_existing: True" reads as "you're
    # in", and the operator's very next create_book refusal then reads as a contradiction (the exact
    # exitless loop observed live on mnembyte, 2026-08-31). So when the role that was actually filed cannot
    # create books, the result carries a `reason` saying so — the mnem-cloud responder puts `reason` at the
    # head of the operator-facing answer, so the caveat arrives WITH the join, not after the next refusal.
    if isinstance(result, dict) and result.get("role"):
        from physical.app_role import BOOK_CREATING_ROLES, expand_roles  # noqa: PLC0415 — pure, lazy
        if not (expand_roles([result["role"]]) & BOOK_CREATING_ROLES):
            result.setdefault("reason", (
                f"joined project {result.get('project_id')!r} as {result['role']!r} — a read-side role: it "
                f"can view per its grants but does NOT permit creating books in the project (create_book "
                f"needs {_BOOK_CREATING_SENTENCE}); to create books there, re-file join_project asking one "
                f"of those roles"))
    return result


# ---- respond_to_request (the console REJECT / close-with-a-note path) --------------------


def _live_respond_to_request() -> Any:
    """Resolve the pure `physical.requests.respond_to_request` builder (lazy — archivist dep; behind an
    indirection so the module stays light AND a test can monkeypatch it without `physical` on the path)."""
    from physical.requests import respond_to_request as _r  # noqa: PLC0415 — pure, kept lazy

    return _r


def _live_request_book(stack: Any, book_uuid: str, channel: int) -> Any:
    """Open the request book as a `physical.inventory.PrincipalBook` over the raw bootstrap Stack — the
    SAME recipe the autoapprover's `api._book` uses (a bookUUID-namespaced `content.archiver.Archiver`
    over the stack's store + chain, then `PrincipalBook(archiver, channel_id, book_uuid, key)`). Lazy
    archivist imports; behind an indirection so a test can monkeypatch it to a fake book."""
    from content.archiver import Archiver  # noqa: PLC0415 — live-only, intentionally lazy
    from physical.inventory import PrincipalBook  # noqa: PLC0415

    archiver = Archiver(stack.book_store(book_uuid), stack.mnembook)
    return PrincipalBook(archiver, channel_id=int(channel), book_uuid=book_uuid,
                         key=stack.key_for(book_uuid))


#: Statuses a review may CLAIM the PR into — `[0]` is the no-op (leave the queue position alone) and
#: `[1]` is what `claim=True` writes. Not `physical.requests.REQUEST_STATUSES` wholesale: a review is not
#: a fulfilment, so it may never write a terminal status.
#:
#: READ BY `pr_review`, which is worth saying because the first version of this constant had ZERO
#: consumers — declared beside the tool that should have used it while the tool spelled `"in_progress"`
#: inline. A named set nothing reads is a comment wearing a constant's clothes.
PR_REVIEW_CLAIMABLE = ("pending", "in_progress")


@tool("pr_review")
def pr_review(ctx: Any, *, request_book: str, request_channel: int, target_book: str, number: Any,
              verdict: str, reviewed_commit_kuri: str, reviewer: str,
              body: Optional[str] = None, claim: bool = False,
              committed_at: Optional[str] = None) -> dict:
    """Record a REVIEW on a pull request — the second key of the two-key merge, and nothing more.

    THE WRITE A HAND COULD NOT MAKE. A merge is an anchored chain write under the operator's approval
    seam and no console holds a signer, so the console's Merge button cannot land anything — and the
    design (§9) does not ask it to: "the gate reviews and files a verdict; the main loop merges". This
    files the verdict. `ops/kilai.py pr merge` consumes it through
    `physical.requests.approving_review_for` and performs the merge as the operator's own act, via
    `present_decision`/`approved_set`, so the signing wall is untouched.

    PRECISELY WHAT WAS MISSING, because the first version of this docstring overstated it. A producer
    DOES exist: `ops/kilai.py`'s `pr review` has called `append_pr_review` all along, with
    `reviewer=req_signer.ss58_address`. What had no producer was a verdict reachable from a HAND — over
    the toolbox, by anything that is not an operator at a terminal with the signing key. That is the gap
    a console needs closed, and claiming the broader "exists nowhere" was both wrong and unnecessary.

    ⚠ AND IT DOES NOT CLOSE §8.2's SECOND HALF for a console review, which is worth stating rather than
    leaving to be discovered. `mergeable_tip` names chain attribution — who ANCHORED the version that
    added each review — as the remaining half of the two-key model. `ops/kilai.py` is compatible with
    it because the reviewer IS the signing key. Every review filed through this tool is anchored by the
    same custodian hand, so `path_history` can only ever answer "the custodian's hand filed this". For
    reviews that arrive over a hand that half is not merely unwired: it is unclosable without carrying
    the decider's identity in something the chain can attest.

    `params`:
      - `request_book` / `request_channel` : the request book holding the queue, and its channel  [required]
      - `target_book`                      : the CODE book the PR is against                      [required]
      - `number`                           : the PR's number in that book's queue                 [required]
      - `verdict`                          : one of `physical.requests.PR_REVIEW_VERDICTS`         [required]
      - `reviewed_commit_kuri`             : the tip this review actually read                     [required]
      - `reviewer`                         : the HUMAN whose judgement this is                     [required]
      - `body`                             : the review's prose                                    [optional]
      - `claim`                            : also move the row to `in_progress`                     [optional]
      - `committed_at`                     : ISO timestamp (default now)                            [optional]

    `reviewer` IS NOT `ctx.signer`, and conflating them would empty the record of its meaning. The signer
    is the custodian's hand — the same hand for every review it ever writes. The reviewer is the person
    whose judgement is being recorded, and it is what `approving_review_for(reviewers=...)` filters on and
    what `allow_self_approval=False` compares against. A review naming the hand would make every review
    look like the same reviewer, and self-approval undetectable. So it is required, and an empty one is
    refused rather than defaulted.

    `reviewed_commit_kuri` IS REQUIRED for the reason `append_pr_review` gives at length: an approval
    authorizes ONE TIP, not a branch. A stale approval is still RECORDED — you reviewed what you saw, and
    erasing that would lose the audit trail — so this does not refuse a kuri that is no longer the
    proposed tip. It REPORTS the comparison instead (`matches_proposed_tip`), because the caller is
    usually a console that should say "this approves an older tip" rather than discover it at merge time.

    SELF-APPROVAL IS REFUSED HERE, not only at merge time. `approving_review_for` already declines a
    review whose `reviewer` equals the PR's `requester` when `allow_self_approval` is False — but that
    is the merger discovering, later, that a recorded approval was never going to count. Refusing the
    write says so at the moment someone tries, which is the difference between a rule and a footnote.
    A `comment` or `request_changes` from the requester is fine and stays allowed: reviewing your own
    proposal is normal, authorizing it is not.

    ⚠ AND BOTH GUARDS DEPEND ON ONE NAMESPACE, which is worth stating because it is invisible and it
    fails quiet. `reviewer` and `requester` are compared as STRINGS. A caller that names its reviewer in
    a different identity space than the PR's requester — a console user id, an email address — makes the
    comparison never match, and self-approval detection becomes a no-op HERE and in
    `approving_review_for` alike, with nothing failing to say so. So `reviewer` must be the same kind of
    principal the request book records as `requester` (a chain address). The tool cannot verify that:
    neither this codebase nor `build_request` validates the SHAPE of a principal, and inventing a check
    here would refuse the short identifiers the fixtures and some real books legitimately use.
    mnem-cloud's `Operator` record carries `ss58` and no email or user id, so a console has no mapping
    from its authenticated `Actor` to a chain principal today — which is why the console half of this
    feature is not wired yet rather than wired with an unattributable reviewer.

    The trust boundary, plainly: this tool does not authenticate `reviewer`. Its caller does —
    mnem-cloud's `decide_pr` applies `_require_decider` before it ever reaches a hand. A hand that would
    accept an unauthenticated call for this is a hand with an unauthenticated caller, which is a
    different problem in a different layer.
    """
    from content.push import SETTLED_PR_STATUSES  # noqa: PLC0415 — live-only, kept lazy
    from physical.requests import PR_REVIEW_VERDICTS  # noqa: PLC0415

    if verdict not in PR_REVIEW_VERDICTS:
        raise ValueError(f"verdict={verdict!r} not in {PR_REVIEW_VERDICTS}")
    if not str(reviewer or "").strip():
        raise ValueError(
            "a review must name its reviewer — `ctx.signer` is the custodian's hand, the same for every "
            "review it writes, so defaulting to it would make every review look like one reviewer and "
            "self-approval undetectable")
    if not str(reviewed_commit_kuri or "").strip():
        raise ValueError(
            "a review must name the commit it reviewed — an approval authorizes ONE tip, and one that "
            "cannot say which tip cannot be checked for staleness")
    # NO WHITESPACE, and an INNER space is as fatal as a trailing one — this module already states the
    # rule 1600 lines down, for the same reason: the field is compared for EQUALITY. `"5Contributor "`
    # was accepted, written verbatim, and honoured by `approving_review_for`, so one trailing space
    # walked a self-approval past both the write guard below and the merger's `reviewers` allowlist.
    # This is not the shape validator I declined to invent: whitespace is a MANGLING, not one of the
    # short identifiers a real book legitimately uses.
    # A STRING, and no whitespace in it. The first version gated on `isinstance(value, str)` and so
    # FAILED OPEN for anything else: `run_tool` does `fn(ctx, **params)` on a parsed JSON body, so
    # `reviewer=["5Contributor"]` arrived off the wire and was written as the literal `"['5Contributor']"`
    # — containing a space, the very thing the message below claims to prevent. `number` in this same
    # function rejects the type outright; these two skipped validation for every type but one. One
    # posture.
    #
    # `value.strip() != value` is dropped as redundant: the `\s` search already covers a trailing space.
    for field, value in (("reviewer", reviewer), ("reviewed_commit_kuri", reviewed_commit_kuri)):
        if not isinstance(value, str) or _WHITESPACE_RE.search(value):
            raise ValueError(
                f"{field}={value!r} must be a string with no whitespace — it is compared for EQUALITY "
                f"(against the PR's requester, against the merger's `reviewers` allowlist, against the "
                f"proposed tip), so a mangled or wrong-typed copy silently matches nothing and walks "
                f"past every one of those checks")
    # AN INT OR A DIGIT STRING, nothing else. `int(number)` accepted `2.9` and reviewed PR #2 — a
    # governance record filed against a different proposal than the caller named, silently.
    if isinstance(number, bool) or not isinstance(number, (int, str)):
        raise ValueError(f"pr number must be an integer, got {number!r} ({type(number).__name__})")
    if isinstance(number, str):
        if not number.strip().isdigit():
            raise ValueError(f"pr number must be an integer, got {number!r}")
        num = int(number.strip())
    else:
        num = number
    now = committed_at or _now_iso()
    stack = getattr(ctx.stack, "raw", ctx.stack)   # the FULL bootstrap Stack (store + chain + key_for)
    book = _live_request_book(stack, request_book, int(request_channel))
    # READ FIRST, so the reported comparison is against the tip as the QUEUE has it rather than as the
    # caller believes it — the caller's belief is exactly what a stale approval is made of.
    current = book.read_pull_request(str(target_book), num)
    proposed = (current.get("params") or {}).get("to_commit_kuri")
    # A SETTLED ROW IS NOT RE-OPENED, and `in_progress` is BELOW `rejected`, not above it. The
    # docstring used to say `in_progress` was "the ceiling" — true about the VALUE written and false
    # about the EFFECT: one `approve` with `claim` took a REJECTED proposal to `in_progress` with
    # `review_state: approved`, and `mergeable_tip` then answered `(tip, None)`. An explicitly declined
    # contribution became mergeable onto main from a single tool call, reachable from a state the
    # deployed console already produces.
    #
    # `approve` is refused too, not only the claim — and the reason is narrower than "it paints
    # `review_state`", which all three verdicts do (`comment` writes `open` onto a settled row that
    # carried none, so a merged PR can read "open"). None of those can AUTHORIZE anything, and
    # `mergeable_tip` refuses a settled row regardless. The sufficient reason to single out `approve` is
    # that it is the only verdict mistakable FOR authorization: a row reading `approved` invites a human
    # to believe a decision was reversed. Commentary stays allowed because discussion after a decision
    # is normal and re-opens nothing.
    status = current.get("status") or "pending"
    if status in SETTLED_PR_STATUSES and (claim or verdict == "approve"):
        raise ValueError(
            f"pull request #{num} on {target_book} is {status!r} — a settled proposal cannot be "
            f"{'claimed' if claim else 'approved'}. `in_progress` is not above a terminal status, it is "
            f"below it, so writing it here would re-open a decision someone already made. File a "
            f"`comment` if you need to say something about it.")
    requester = current.get("requester")
    if verdict == "approve" and requester and str(reviewer) == str(requester):
        raise ValueError(
            f"{reviewer} filed this pull request, so their approval cannot authorize it — "
            f"`approving_review_for` refuses a self-approval at merge time, and refusing the WRITE says "
            f"so now rather than after someone believes the PR is approved. A `comment` or "
            f"`request_changes` from the requester is allowed.")
    kuri, path = book.append_pr_review(
        str(target_book), num, reviewer=str(reviewer), verdict=verdict,
        reviewed_commit_kuri=str(reviewed_commit_kuri), signer=ctx.signer, committed_at=now,
        body=body, new_status=PR_REVIEW_CLAIMABLE[1] if claim else None)
    return {"tool": "pr_review", "kuri": kuri, "path": path, "number": num,
            "verdict": verdict, "reviewer": str(reviewer),
            "reviewed_commit_kuri": str(reviewed_commit_kuri),
            "proposed_commit_kuri": proposed,
            # THE STALENESS SIGNAL, reported and not enforced. A caller that ignores it files a review
            # `approving_review_for` will not honour, and finds out at merge time instead of at review
            # time — which is the difference between a warning and a mystery.
            #
            # ⚠ IT IS THE RECORD'S TIP, NOT THE MERGER'S. `mergeable_tip` resolves `live_head or
            # recorded`, so on a BRANCH-lane PR — where the branch head can move after the record was
            # written — this can answer True about a tip the merger will still refuse as stale. Latent
            # today (kilai's push handoff writes `source_branch` and the bundle lane holds no ref, so
            # there is no live head to diverge from) and not fixable here as written: resolving a live
            # head needs the CODEBOOK's channel, and this tool is given only the request book's. A
            # `target_channel` parameter would close it, and should not be added until something needs
            # it — the last field added here ahead of a caller was the whole finding of this PR.
            "matches_proposed_tip": bool(proposed) and proposed == str(reviewed_commit_kuri),
            "claimed": bool(claim)}


@tool("respond_to_request")
def respond_to_request(ctx: Any, *, request: dict, response: str,
                       request_book: str, request_channel: int,
                       status: str = "rejected", committed_at: Optional[str] = None,
                       deliver_response: Optional[Any] = None,
                       decision: Optional[dict] = None) -> dict:
    """Answer / decline a request on its OWN request-book leaf — and, when a deliverer is injected, DELIVER
    that answer into the requester's own book so they can actually read it. Builds the answered yObj via
    `physical.requests.respond_to_request` (preserving uuid/created_at/kind/target/requester; adding a
    free-text `response`, `responded_at`, and a terminal `status`) and re-files it at the SAME
    date-shard leaf via the request book's `PrincipalBook.file_request` — a new immutable version at the
    same path, so the version trail there is the exchange's audit log. The custodian's approve/reject
    click is the authorization; this only executes.

    `params`:
      - `request`         : the FULL current request yObj being answered (the console has it from
                            get_request) — its immutable fields are preserved                       [required]
      - `response`        : the free-text answer / decline reason (non-empty)                        [required]
      - `request_book`    : the request book's uuid (the custodian's ch2 / a per-operator request book)[required]
      - `request_channel` : that book's channel id (int)                                             [required]
      - `status`          : terminal status — `rejected` (decline with a reason, the default) or `closed`
                            (a fulfilment report / close-with-a-note). A member of
                            `physical.requests.RESPONSE_STATUSES`, whose third member `answered` is NOT a
                            terminal state — it records a RELAYED target's answer without closing, and the
                            custodian closes after delivering it — so a completed fulfilment uses `closed` [optional]
      - `committed_at`    : ISO timestamp (default now)                                              [optional]
      - `decision`        : `{decided_by, decision_proof}` when the person decided from the mnem arann phone
                            app — the phone's address and its signature over the exact console call. Written
                            onto the answered leaf only if `physical.decision_proof.check_decision` accepts it
                            (it raises otherwise, before anything is filed)                          [optional]
      - `deliver_response`: an optional `deliver_response(answered_request_yobj) -> bool` seam — the live
                            `bootstrap.correspondence_delivery.ResponseDeliverer.try_deliver`. Absent →
                            only the audit leaf is written and the requester (who holds NO content key
                            for the request book) can never read the answer                         [optional]

    WHY the leaf alone is not enough: a remote operator files their request over the keyless R3 ingress and
    is never delivered the request book's content key, so the answered leaf is SEALED TO THEM. The leaf is
    the AUDIT TRAIL; `deliver_response` is what the operator actually READS (a public, enc_key-sealed leaf in
    their OWN principal book at `/correspondence/<YYYY-MM>/<DD>/<uuid>.yobj`, which `ops/read-correspondence
    .py` walks). Observed live on mnembyte 2026-07-27: a `new_project` request was approved and fully
    fulfilled, and the operator's `read-correspondence.py` still correctly reported "no messages".

    Delivery is BEST-EFFORT and runs AFTER the leaf: it never unwinds, masks, or raises over the leaf write,
    exactly as `create_book`/`create_project` treat their `deliver` key seam. The result reports both facts
    independently (`kuri`/`path` = the leaf; `delivered` = the requester can read it) plus a `reason` line
    saying which happened, so a caller — and a console operator — can tell.

    NOTE ON THE PARAM NAME: this seam is `deliver_response`, NOT `deliver`, on purpose. `deliver` is already
    the KEY-delivery seam of `create_book`/`create_project` with the INCOMPATIBLE signature
    `deliver(book_uuid, requester)`, and mnem-cloud's hand injects it by NAME into every tool whose signature
    declares it (`mnem_toolbox.app._with_deliver`). Reusing the name would have silently handed this tool a
    `KeyDeliverer.try_deliver`, whose `TypeError` the best-effort `except` above would swallow — a dead
    deliverer with no log and no failing test, which is precisely the bug this whole change repairs.
    """
    now = committed_at or _now_iso()
    # `decision` only when there is one: a browser decision calls exactly as it always did. A proof that
    # does not check out is DROPPED, never fatal: on the close-after-success path the grant has already
    # happened, and an unclosed leaf (action done, request still pending, open to a later "decline") is far
    # worse than a decision recorded without the phone's signature.
    proof_dropped = None
    stack = getattr(ctx.stack, "raw", ctx.stack)   # the FULL bootstrap Stack (store + chain + key_for)
    book = _live_request_book(stack, request_book, int(request_channel))

    built: dict = {}                                # the answer as it was last built — the one that gets filed

    def build(base: dict) -> dict:
        nonlocal proof_dropped
        if decision is None:
            built["answered"] = _live_respond_to_request()(base, response, at=now, status=status)
            return built["answered"]
        try:
            built["answered"] = _live_respond_to_request()(base, response, at=now, status=status, decision=decision)
        except ValueError as e:  # physical.decision_proof.BadDecisionProof is a ValueError
            proof_dropped = str(e)
            built["answered"] = _live_respond_to_request()(base, response, at=now, status=status)
        return built["answered"]

    # The answer is filed through `file_answer`: built from the leaf AS IT IS at the live root, pinned to it, rebuilt
    # on a stale base, and REFUSED (`RequestChangedConcurrently`, nothing written, nothing delivered) when the leaf's
    # status is no longer the one this call was given — a decision that landed after the caller read the request.
    kuri, path = book.file_answer(request, build, signer=ctx.signer, committed_at=now,
                                  expect_status=request.get("status"))
    answered = built["answered"]
    # DELIVER — best-effort, and STRICTLY after the leaf. The leaf write above is the audit trail and it is
    # already done + anchored; a delivery failure must NOT unwind it, mask it, or raise out of this tool
    # (the same discipline as create_book/create_project's key delivery, step 6/5 below). So the result
    # reports BOTH facts separately — `kuri`/`path` say the leaf was filed, `delivered` says whether the
    # requester can actually READ the answer — and the caller can tell which happened.
    delivered = False
    if deliver_response is not None:
        try:
            # The requester's copy leaves the custodian's phone out: its address, device id and the raw call
            # are the custodian's business, recorded on the request book's own leaf.
            private = ("decided_by", "decision_proof")
            copy = ({k: v for k, v in answered.items() if k not in private}
                    if any(k in answered for k in private) else answered)
            delivered = bool(deliver_response(copy))
        except Exception:  # noqa: BLE001 — best-effort auto; always fall back to the human delivery
            delivered = False
    out = {"tool": "respond_to_request", "uuid": answered.get("uuid"),
           "status": status, "kuri": kuri, "path": path, "delivered": delivered}
    if proof_dropped:
        out["decision_proof_dropped"] = proof_dropped
    if delivered:
        out["reason"] = (f"answered request {answered.get('uuid')} ({status}) on the request book and "
                         f"DELIVERED the answer into the requester's own correspondence lane")
    elif deliver_response is not None:
        out["reason"] = (f"answered request {answered.get('uuid')} ({status}) on the request book, but "
                         f"delivery into the requester's own book FAILED — a remote requester holds no "
                         f"content key for the request book, so until a human delivers it they will "
                         f"never see this answer")
    else:
        out["reason"] = (f"answered request {answered.get('uuid')} ({status}) on the request book; no "
                         f"deliverer was wired, so the answer is NOT in the requester's correspondence "
                         f"lane — a remote requester cannot read the request book")
    return out


# ---- share_discovery (the custodian's CURATED coords, sealed to one operator) -------------


def _live_discover_vocab() -> tuple:
    """Resolve `physical.requests`'s discovery vocabulary — `(DISCOVER_SCOPES, canonical_kind)`. Lazy +
    behind an indirection like every other archivist reach in this module."""
    from physical.requests import DISCOVER_SCOPES, canonical_kind  # noqa: PLC0415 — pure, kept lazy

    return DISCOVER_SCOPES, canonical_kind


def _close_coords(request_book: Optional[str], request_channel: Any, *,
                  tool: str = "share_discovery") -> tuple[Any, Optional[str]]:
    """The request book a governance tool writes its outcome onto, parsed from
    `(request_book, request_channel)`. Returns `(channel_int | None-for-omitted, reason | None)`.

    `tool` names the caller IN THE REFUSAL. It was hard-coded `share_discovery` while this was that tool's
    private helper, and `connect_book` then reused it — so a custodian approving a connect with a bad
    channel was told that `share_discovery` had refused, naming a tool that was never invoked. A shared
    helper that signs someone else's name to its refusals is worse than a duplicated one.

    FAIL CLOSED, both halves or neither, and the channel must be a REAL one — the `_open_ledger_from_coords`
    discipline (#405), applied here because this tool's failure mode is worse than a refused write. The
    coords are consumed AFTER the curated share is sealed into the operator's book, so a bad channel is not
    "the close failed": it is `key_for`/ChannelNotFound raised out of the tool with the disclosure already
    irreversibly made, reported to the console as a 5xx. Hence the parse happens BEFORE the delivery and a
    bad value is a routed refusal that seals nothing.

    Channel 0 is the unset sentinel this codebase produces from an unconfigured hand (ids allocate from 1),
    and `False` is an int in Python that coerces to it — both refused by this gate rather than by the chain,
    after the fact. A float is refused outright: `int(2.9)` would silently close the ask on channel 2.

    WHAT THIS CANNOT CHECK — and why step 4 is wrapped anyway. This gate removes the bad SHAPES; it cannot
    tell whether the named book EXISTS. A typo'd `request_book` is well-shaped, so it passes here and then
    raises `KeyError` out of `stack.key_for` (the keyring refuses any book not on the ring) — or the channel
    is well-formed but not this book's, and `file_request` raises ChannelNotFound. Both land AFTER the
    delivery, which is the failure this gate exists to prevent and can only half-prevent. So the close is
    ALSO wrapped at the call site: an existence fault there reports `delivered=True, closed=False` with the
    reason, which is the truth, instead of a 5xx that hides a share the operator has already received.
    Re-delivery is safe — `discovery_path` keys on the stable request uuid and supersedes in place."""
    given_channel = not (request_channel is None or request_channel == "")
    if not request_book and not given_channel:
        return None, None                                  # omitted entirely — deliver, leave the ask open
    if request_book is not None and not isinstance(request_book, str):
        return None, (f"{tool} was given a non-string request_book "
                      f"({type(request_book).__name__}) — refusing rather than sealing a share and then "
                      f"failing to open a book that cannot be addressed")
    if not request_book:
        return None, (f"{tool} was given request_channel={request_channel!r} without a "
                      f"request_book — refusing rather than sealing a share and then failing to close "
                      f"the ask against an unnamed book")
    if not given_channel:
        return None, (f"{tool} names request_book={request_book!r} without a request_channel — "
                      f"refusing rather than sealing a share and then failing to close the ask")
    if isinstance(request_channel, bool) or isinstance(request_channel, float):
        return None, (f"{tool} request_channel must be an integer channel id, got "
                      f"{request_channel!r} — a bool coerces to the unset sentinel and a float truncates, "
                      f"either way closing the ask on a channel nobody named")
    try:
        channel = int(request_channel)
    except (TypeError, ValueError):
        return None, (f"{tool} request_channel must be an integer channel id, got "
                      f"{request_channel!r}")
    if channel <= 0:
        return None, (f"{tool} request_channel={channel} is not a real channel (ids allocate "
                      f"from 1; 0 is the unset sentinel a deployed hand produces) — refusing before the "
                      f"share is sealed, because a close that fails afterwards cannot be undone")
    return channel, None


def _live_discovery_share() -> Any:
    """Resolve `content.correspondence.discovery_share` — the ONE validator of what a curated share IS,
    shared verbatim with the deliverer that consumes the record. Lazy + monkeypatchable."""
    from content.correspondence import discovery_share as _ds  # noqa: PLC0415 — pure, kept lazy

    return _ds


@tool("share_discovery")
def share_discovery(ctx: Any, *, request: dict, shared: Any, operator: Optional[str] = None,
                    scope: Optional[str] = None, project_uuid: Optional[str] = None,
                    request_book: Optional[str] = None, request_channel: Any = None,
                    committed_at: Optional[str] = None,
                    deliver_discovery: Optional[Any] = None) -> dict:
    """Answer a `discover` ask by delivering the custodian human's HAND-PICKED subset of coordinates,
    SEALED, into the operator's own principal book — then closing the ask on the request book.

    This tool is the enforcement point of the design's CURATION principle (docs/join-discovery-design.md):
    it delivers exactly the `shared` list it was handed and NEVER re-reads a full one. It opens no ledger —
    it takes no `inventory_book_uuid`/`inventory_channel` at all, unlike every other governance tool here —
    precisely so that "dump the estate" is not a reachable state of this code. The listing the human curated
    FROM is `reads.list_projects` / `reads.list_books`, a separate call the console makes before the human
    ticks rows; subset-ness is therefore established by the console's selection, and what this tool can
    still check — and does — is that every entry has the exact shape the operator's next act needs.

    CHAIN vs LEDGER: nothing here touches the chain either. A share is DISCLOSURE, not access. The operator
    still has to file `join_project` (a ledger act) or `connect_book` (the on-chain grant, human-gated) with
    the coords they were given; being told a book_uuid seats nobody.

    `params`:
      - `request`           : the FULL `discover` request yObj being answered (the console has it from
                              get_request) — its `uuid`/`created_at`/`requester`/`params.scope` are the
                              authority for everything below                                    [required]
      - `shared`            : the CURATED sublist. `scope="projects"` →
                              `[{project_id, project_uuid, display?}]`; `scope="books"` →
                              `[{book_uuid, channel_id, purpose?}]`. An EMPTY list is a valid curation
                              ("nothing to share"); a malformed entry is REFUSED, never delivered — a
                              share that arrives unusable surfaces days later as a failed join with no
                              trace back to the curation                                        [required]
      - `operator`          : the recipient. Defaults to the request's own `requester`; supplying a
                              DIFFERENT address is refused (a curated share is for the operator who
                              asked — redirecting it is a disclosure to a third party)          [optional]
      - `scope`             : the scope the caller believes it is answering. Must MATCH the request's own
                              `params.scope` — a books checklist delivered against a projects ask would
                              hand the operator entries their reader parses under the wrong shape [optional]
      - `project_uuid`      : books scope only, and must equal the request's own `params.project_uuid`
                              (defaults to it). Refused under a projects scope                  [optional]
      - `request_book` / `request_channel` : the request book to CLOSE the ask on. Omitted TOGETHER → the
                              share is delivered and the ask left open (reported in `reason`). Half-given,
                              or a channel that is not a real one (<= 0, a bool, a float), is REFUSED
                              BEFORE anything is sealed — see `_close_coords`                   [optional]
      - `committed_at`      : ISO timestamp (default now)                                       [optional]
      - `deliver_discovery` : the `deliver_discovery(share) -> bool` seam — the live
                              `bootstrap.correspondence_delivery.DiscoveryDeliverer.try_deliver`. Declared
                              BY NAME so mnem-cloud's hand injects it the way it injects `deliver_response`
                              into `respond_to_request` (and NOT as `deliver`, whose incompatible
                              `deliver(book_uuid, requester)` key-delivery signature would be swallowed by
                              a best-effort except and leave a dead seam). Absent → nothing is delivered
                              and the ask is NOT closed                                          [optional]

    ORDER — delivery FIRST, then the loop-close, the reverse of `respond_to_request`. There the leaf is the
    audit trail and delivery is a best-effort extra, so the leaf goes first. Here the delivery IS the answer:
    a `closed` discover request whose share never landed tells the operator they were answered while their
    `/discovery` lane stays empty, and there is nothing on their side to diagnose it with. So an undelivered
    share leaves the ask PENDING (status `in_progress`) for the human to retry — the same "a partial grant
    reports failed, never a green done" rule `connect_book` carries.

    The closing note written onto the request leaf carries a COUNT, never the coordinates. That leaf lives
    in the custodian's request book, which other seated operators can read; putting the curated list there
    would undo the curation the seal exists to enforce.

    A GATE failure returns `{status: "routed", reason}` and NEVER raises."""
    scopes, canonical_kind = _live_discover_vocab()

    # 1 · GATES — every refusal before the seal, and a gate never raises.
    if not isinstance(request, dict):
        return {"tool": "share_discovery", "status": "routed",
                "reason": f"share_discovery needs the discover request yObj it is answering, "
                          f"got {type(request).__name__}"}
    # `canonical_kind` indexes an alias dict, so an UNHASHABLE kind (a list/dict off a console-posted JSON
    # body) raises TypeError out of the gate — and `registry.dispatch` wraps nothing, so it would escape as
    # a traceback where this tool's contract promises a routed reason.
    if not isinstance(request.get("kind"), str):
        return {"tool": "share_discovery", "status": "routed",
                "reason": f"request {request.get('uuid')!r} names no string kind "
                          f"(got {type(request.get('kind')).__name__}) — a curated share answers a "
                          f"`discover` ask and nothing else"}
    kind = canonical_kind(request.get("kind"))
    if kind != "discover":
        return {"tool": "share_discovery", "status": "routed",
                "reason": f"request {request.get('uuid')!r} is a {request.get('kind')!r} ask, not "
                          f"`discover` — a curated share answers a discovery question and nothing else"}
    params = request.get("params") or {}
    if not isinstance(params, dict):
        return {"tool": "share_discovery", "status": "routed",
                "reason": f"discover request {request.get('uuid')!r} carries no params — there is no "
                          f"scope to answer"}
    req_scope = params.get("scope")
    if req_scope not in scopes:
        return {"tool": "share_discovery", "status": "routed",
                "reason": f"discover request {request.get('uuid')!r} names scope {req_scope!r}, not in "
                          f"{scopes} — no checklist answers it"}
    if scope is not None and scope != req_scope:
        return {"tool": "share_discovery", "status": "routed",
                "reason": f"share_discovery was called with scope={scope!r} but the request asks "
                          f"{req_scope!r} — the operator's reader parses the share under the scope it "
                          f"asked for, so the two must agree"}
    req_project = params.get("project_uuid")
    if req_scope == "books":
        if not req_project:
            return {"tool": "share_discovery", "status": "routed",
                    "reason": f"discover request {request.get('uuid')!r} is books-scoped but names no "
                              f"project_uuid — refusing to share books under no project"}
        if project_uuid is not None and project_uuid != req_project:
            return {"tool": "share_discovery", "status": "routed",
                    "reason": f"share_discovery was called with project_uuid={project_uuid!r} but the "
                              f"request asks about {req_project!r} — sharing one project's books under "
                              f"another's heading is exactly the mis-curation this gate exists for"}
    elif project_uuid is not None:
        return {"tool": "share_discovery", "status": "routed",
                "reason": "share_discovery was given a project_uuid for a projects-scoped ask — that "
                          "question is about the authority's holdings, not about one project"}
    requester = request.get("requester")
    if not requester:
        return {"tool": "share_discovery", "status": "routed",
                "reason": f"discover request {request.get('uuid')!r} names no requester — there is nobody "
                          f"to seal the share to"}
    if operator is not None and operator != requester:
        return {"tool": "share_discovery", "status": "routed",
                "reason": f"share_discovery was asked to deliver to {operator!r}, but request "
                          f"{request.get('uuid')!r} was filed by {requester!r} — a curated share belongs "
                          f"to the operator who asked for it"}
    # The CLOSE coords are parsed HERE, before anything is sealed — see `_close_coords`. Consuming them
    # after the delivery would turn a bad channel into an irreversible disclosure reported as a 5xx.
    close_channel, coord_error = _close_coords(request_book, request_channel)
    if coord_error:
        return {"tool": "share_discovery", "status": "routed", "reason": coord_error}

    # 2 · the SHARE RECORD — built through `content.correspondence.discovery_share`, the same validator the
    #     deliverer's seal runs, so this tool's refusal and the leaf builder's raise can never disagree
    #     about what is shareable. Every malformed entry lands here as a routed reason, not a traceback.
    now = committed_at or _now_iso()
    try:
        share = _live_discovery_share()(
            request_uuid=request.get("uuid"), requester=requester,
            created_at=request.get("created_at"), scope=req_scope, shared=shared, shared_at=now,
            project_uuid=req_project if req_scope == "books" else None)
    except (ValueError, TypeError) as exc:
        # TypeError too: the entries arrive off a JSON body, and an exotic shape (non-string keys in an
        # entry, say) can surface as a TypeError from a comparison the validator does. Either way it is a
        # bad ask, and the tool's contract is a routed reason rather than a traceback.
        return {"tool": "share_discovery", "status": "routed",
                "reason": f"the curated share is not deliverable as filed: {exc}"}

    count = len(share["shared"])
    if deliver_discovery is None:
        return {"tool": "share_discovery", "status": "in_progress", "uuid": request.get("uuid"),
                "scope": req_scope, "shared_count": count, "delivered": False, "closed": False,
                "reason": f"curated {count} {req_scope} coordinate(s) for {requester}, but NO deliverer "
                          f"was wired — nothing was sealed into their discovery lane and the ask is left "
                          f"pending; a remote operator cannot read the request book"}

    # 3 · DELIVER — the answer itself. Best-effort in the sense that it never raises out of the tool, but
    #     NOT in the sense that the flow proceeds without it: a False stops the close below.
    try:
        delivered = bool(deliver_discovery(share))
    except Exception:  # noqa: BLE001 — a deliverer fault defers to the human, never a 502 mid-curation
        delivered = False
    if not delivered:
        return {"tool": "share_discovery", "status": "in_progress", "uuid": request.get("uuid"),
                "scope": req_scope, "shared_count": count, "delivered": False, "closed": False,
                "reason": f"the curated share of {count} {req_scope} coordinate(s) could NOT be sealed "
                          f"into {requester}'s principal book (unseated, unverified principal, or no "
                          f"enc_key on file) — the ask is left PENDING rather than closed on an answer "
                          f"the operator will never see; deliver it by hand or retry once they verify"}

    # 4 · CLOSE THE LOOP on the request leaf — the operator must see their ask answered. Reuses
    #     `respond_to_request`'s exact machinery (the pure builder + `PrincipalBook.file_request` at the
    #     SAME date-shard leaf, whose version trail is the audit log) rather than a second re-filing path,
    #     so a discover close and a message close are one behaviour. The note carries a COUNT only — the
    #     coordinates stay in the sealed leaf, never on a request book other operators are seated on.
    if close_channel is None:                              # parsed + gated in step 1 — omitted, not bad
        return {"tool": "share_discovery", "status": "delivered", "uuid": request.get("uuid"),
                "scope": req_scope, "shared_count": count, "delivered": True, "closed": False,
                "reason": f"sealed {count} {req_scope} coordinate(s) into {requester}'s discovery lane, "
                          f"but no request_book/request_channel was given — the ask stays open on the "
                          f"request book"}
    note = (f"shared {count} {req_scope} coordinate(s) into your discovery lane — read them with your "
            f"enc key from /discovery in your principal book, then file join_project / connect_book with "
            f"the coordinates you were given")
    stack = getattr(ctx.stack, "raw", ctx.stack)
    # THE SHARE IS ALREADY SEALED INTO THE OPERATOR'S BOOK. `_close_coords` removed the bad shapes, but it
    # cannot know whether the named book EXISTS: a typo'd `request_book` raises KeyError out of
    # `stack.key_for` (the keyring refuses a book not on the ring), and a well-formed channel that is not
    # this book's raises ChannelNotFound at `file_request`. Unwrapped, either becomes a 5xx that says
    # nothing about the disclosure that already happened — the operator has their coords and the console
    # believes the whole act failed. Report the truth instead: delivered, not closed, with the fault named.
    # Re-running is safe (discovery_path supersedes in place), which is what makes reporting-and-stopping
    # the right move rather than attempting a repair here.
    try:
        book = _live_request_book(stack, request_book, close_channel)
        built: dict = {}

        def build(base: dict) -> dict:
            built["answered"] = _live_respond_to_request()(base, note, at=now, status="closed")
            return built["answered"]

        # through `file_answer`: built from the live leaf, pinned, and refused if a decision landed since `request`
        # was read (the share stays sealed; the ask is reported delivered-not-closed below)
        kuri, path = book.file_answer(request, build, signer=ctx.signer, committed_at=now,
                                      expect_status=request.get("status"))
        answered = built["answered"]
    except Exception as exc:  # noqa: BLE001 — the close failing must not erase that the share landed
        return {"tool": "share_discovery", "status": "delivered", "uuid": request.get("uuid"),
                "scope": req_scope, "shared_count": count, "delivered": True, "closed": False,
                "reason": f"sealed {count} {req_scope} coordinate(s) into {requester}'s discovery lane, "
                          f"but could NOT close the ask on request_book={request_book!r} "
                          f"channel={close_channel!r}: {type(exc).__name__}: {exc}. The operator HAS the "
                          f"coordinates; re-run with the right coords to close the ask (the share "
                          f"supersedes in place)"}
    return {"tool": "share_discovery", "status": "delivered", "uuid": answered.get("uuid"),
            "scope": req_scope, "shared_count": count, "delivered": True, "closed": True,
            "kuri": kuri, "path": path,
            "reason": f"sealed {count} {req_scope} coordinate(s) into {requester}'s discovery lane and "
                      f"closed the discover ask on the request book"}


# ---- create_book (project-scoped book creation + writer grant + custody) -----------------


def _dedicated_custody_inventory(stack: Any, *, custody_book_uuid: Optional[str],
                                 custody_channel: Optional[Any]) -> Any:
    """The custodian's OWN inventory book (ch3, its ledger) opened over the raw stack — but ONLY when
    coords are given; else None (no fallback). Mirrors StackBookGranter's `custody_inventory`: the
    register/gate steps that DO fall back to the default inventory compute that themselves (see
    create_book's `reg_inv`), whereas the KEY-CUSTODY record is filed ONLY into a dedicated custody
    inventory — `register_key_custody` returns None when `custody_inventory` is unset (live.py:131-133),
    it never files custody into the default book."""
    if custody_book_uuid and custody_channel:
        return stack.conversation_book(custody_book_uuid, int(custody_channel))
    return None


# The membership gate's answer, as the distinguishable states a single boolean used to collapse into
# one refusal. The collapse cost a live debugging round on the mnembyte tenant (2026-08-12): a governed
# `create_book` was refused for BOTH operator identities with "not a member … create it (new_project) or
# join it (join_project) first", and the truth was that the `mnembyte-net` project record carries NO `owner`
# field at all — a legacy record from before `create_project` began stamping one. Neither remedy the message
# named could ever work: `new_project` makes a DIFFERENT project, and — at the time — `join_project` wrote
# an `app_role` this gate did not read.
#
# THE GATE NOW READS ROLES (mnembyte, 2026-08-31): its refusal always SAID "join it (join_project) first,
# then re-file create_book", and join_project's fulfilment answered "role: reviewer / joined_existing: True"
# — yet the gate compared the record's `owner` field and nothing else, so a freshly joined member re-filed
# and was refused again, forever. The membership the message promised EXISTS (the `app_role` table the join
# files); the gate read a different field. So `_project_membership` now consults that table too: an ACTIVE
# `app_role` whose EFFECTIVE roles (`expand_roles`) include a `BOOK_CREATING_ROLES` member passes
# (`PROJECT_MEMBER`), read-side roles (reviewer / the viewers — including join_project's DEFAULT `reviewer`)
# do not, and every refusal names the real requirement. `list_project_roles`' doctrine stands: an app_role
# is an intention the custodian TRANSLATES, never itself an on-chain access grant — and this gate is one of
# the translators (the custodian's own hand deciding whether to turn the declared role into a new book and
# a writer seat).
PROJECT_OWNED = "owned"            # an ACTIVE record under this id, owned by the requester (the gate passes)
PROJECT_MEMBER = "member"          # owned by someone else, but the requester holds an ACTIVE book-creating
                                   # role on it (the gate passes)
PROJECT_UNKNOWN = "unknown"        # no ACTIVE record under this id in this ledger (or no ledger to read)
PROJECT_OWNERLESS = "ownerless"    # the record EXISTS and carries no owner — and this requester holds no
                                   # book-creating role that would pass regardless
PROJECT_READ_ONLY = "read-only"    # the requester IS a member, but every role they hold is read-side
PROJECT_FOREIGN = "foreign"        # the record exists, its owner is somebody else, and the requester holds
                                   # no app_role on it at all

#: the states the create/adopt gates PASS — everything else maps to a `_membership_refusal` sentence.
PROJECT_PASSES = (PROJECT_OWNED, PROJECT_MEMBER)

# The requirement, spelled once — every refusal that names it names the same set, so the sentences cannot
# drift from `physical.app_role.BOOK_CREATING_ROLES` piecemeal. `owner` is omitted from the prose: an owner
# passes as the owner, and telling a non-owner to ask for `owner` would be advising a transfer.
_BOOK_CREATING_SENTENCE = "owner / editor / committer / code-editor / data-editor"


def _effective_roles(inv: Any, project_id: str, requester: str) -> set:
    """The EFFECTIVE roles `requester` holds on `project_id` in this ledger — the ACTIVE `app_role` records
    (the table `join_project` files into and `revoke_app_role` moves leaves out of), expanded through the
    role lattice (`expand_roles`: owner ⇒ everything, editor ⇒ code-editor + data-editor, committer ⇒
    code-editor ⇒ code-viewer, …). Empty when
    the ledger records none — and empty, fail-closed, for a ledger double that has no role table at all
    (`list_app_roles` missing): a book that cannot answer the question grants nothing."""
    from physical.app_role import roles_for  # noqa: PLC0415 — pure, lazy

    lister = getattr(inv, "list_app_roles", None)
    if lister is None:
        return set()
    return roles_for(project_id, requester, lister(app_id=project_id, operator=requester))


def _project_membership(inv: Any, project_id: str, requester: str) -> str:
    """Which of the six states above the ledger puts `requester` in for `project_id`. The whole gate, and
    the only reader of the `owner` field on a project record — and, since the 2026-08-31 fix, also a reader
    of the `app_role` table (`_effective_roles`), so the membership `join_project` files is the membership
    this gate honours.

    A SYSTEM project is the custodian's own and passes here (the reserve check runs BEFORE this); otherwise
    the id must name an ACTIVE project in the custodian's ledger. `list_projects()` normalizes native
    `project` + legacy `application` records, so both vintages are visible.

    OWNERSHIP passes first (`PROJECT_OWNED`). Failing that, an ACTIVE `app_role` whose effective roles
    intersect `BOOK_CREATING_ROLES` passes (`PROJECT_MEMBER`) — checked BEFORE the ownerless verdict, so a
    project record that predates owner-stamping is still creatable-in by the members the custodian has
    explicitly granted a write role (the role table needs no repair to be true). The remaining verdicts are
    refusals, each a different fact needing a different sentence: an unfinished record
    (`PROJECT_OWNERLESS`), a member whose every role is read-side (`PROJECT_READ_ONLY` — join_project's
    default `reviewer` lands here), and no standing at all (`PROJECT_FOREIGN`).

    A record that exists but is not ACTIVE reads as `PROJECT_UNKNOWN`, exactly as the boolean gate treated
    it — hence the refusal below says "no ACTIVE project record", not "no such project"."""
    from physical.app_registry import SYSTEM_APPS, project_id_of  # noqa: PLC0415 — pure, lazy
    from physical.app_role import BOOK_CREATING_ROLES  # noqa: PLC0415 — pure, lazy

    if project_id in SYSTEM_APPS:
        return PROJECT_OWNED
    if inv is None:
        return PROJECT_UNKNOWN
    for p in inv.list_projects():
        if project_id_of(p) == project_id and p.get("status", "active") == "active":
            owner = p.get("owner")
            if owner and owner == requester:
                return PROJECT_OWNED
            roles = _effective_roles(inv, project_id, requester)
            if roles & BOOK_CREATING_ROLES:
                return PROJECT_MEMBER
            if not owner:
                return PROJECT_OWNERLESS
            return PROJECT_READ_ONLY if roles else PROJECT_FOREIGN
    return PROJECT_UNKNOWN


def _membership_refusal(project_id: str, requester: str, state: str) -> str:
    """The reason a refused membership gate hands back — ONE sentence per state, and no two of them
    interchangeable. The PASS states (`PROJECT_OWNED` / `PROJECT_MEMBER`) map to the plain not-a-member
    text because the adopt path can refuse a caller the state function would pass (a SYSTEM project whose
    adopter is not the custodian; a stamped artifact recorded for a DIFFERENT requester), and a refusal
    must never read as "you own this".

    BOTH create_book gates call this — the create-time membership gate AND the adopt-time entitlement gate.
    That is a security property, not tidiness: `_entitled_to_adopt` refuses with the reason a FRESH request
    uuid would have earned, so comparing the two answers tells a stranger nothing about which request uuids
    are already fulfilled (gate finding F2 on #411, pinned by
    `test_a_non_member_naming_a_fulfilled_request_gets_no_book_and_no_key`). Two reason-writers here would
    re-open that oracle the first time one of them was reworded. (For a caller who could CREATE — a
    write-capable member or the owner — a refusal on a named uuid does reveal that the uuid was fulfilled,
    since a fresh one would have got them a book; that residue is inherent to strict adoption entitlement
    and discloses no coordinates and no key.)"""
    if state in PROJECT_PASSES:
        # a create-CAPABLE caller (owner or book-creating member) was refused ADOPTION, not membership:
        # the uuid it named was fulfilled for a different requester. Telling this caller to "join" would
        # send them round the very re-file loop this gate exists to end — and the no-oracle argument does
        # not apply: a create-capable caller already holds the oracle (a fresh uuid succeeds for them).
        return (f"requester {requester} may create books in project {project_id!r}, but this create_book "
                f"names a request uuid whose book was created for a DIFFERENT requester — adoption is the "
                f"same request re-driven, never another member's book or key. File a FRESH create_book "
                f"request to get your own book")
    if state == PROJECT_UNKNOWN:
        return (f"requester {requester} is not a member of project {project_id!r} — this ledger holds no "
                f"ACTIVE project record under that id, so create it (new_project) or join it "
                f"(join_project) first, then re-file create_book")
    if state == PROJECT_OWNERLESS:
        return (f"project {project_id!r} IS registered in this ledger but its record carries no owner — so "
                f"OWNERSHIP can pass this gate for nobody, {requester} included, until the custodian fills "
                f"the blank with the `set_project_owner` tool. The other way through is membership: an "
                f"active book-creating role ({_BOOK_CREATING_SENTENCE}) passes regardless of the record's "
                f"owner, and this ledger records none for the requester. Repair the owner, or join with "
                f"such a role (join_project), then re-file create_book")
    if state == PROJECT_READ_ONLY:
        return (f"requester {requester} IS a member of project {project_id!r} but every role this ledger "
                f"records for them is read-side (join_project's default `reviewer` only confers "
                f"code-viewer) — create_book needs a book-creating role ({_BOOK_CREATING_SENTENCE}). "
                f"Re-file join_project naming such a role, then re-file create_book")
    return (f"requester {requester} is not a member of project {project_id!r} — it is registered to "
            f"another owner and this ledger records no app_role for the requester on it; join it with a "
            f"book-creating role (join_project naming {_BOOK_CREATING_SENTENCE} — its default `reviewer` "
            f"is read-only and cannot create books), then re-file create_book")


def _reserved_project_refusal(project_id: str) -> str:
    """Why nobody but the custodian gets a book under a system project: said the same for a new request and for one that
    names a fulfilled request (see `_membership_refusal`), so the two cannot be told apart. (Not when the request also names
    a namespace that does not resolve: a new one is refused for that first.)"""
    return (f"project {project_id!r} is a reserved system project — create your own "
            f"(new_project) or join one (join_project), then re-file naming it")


def _entitled_to_adopt(inv: Any, project_id: str, requester: str, configurator: str,
                       registration: Optional[dict] = None) -> bool:
    """May `requester` be handed the ARTIFACT recorded under `project_id` — its coordinates AND its content
    key? The entitlement gate the adopt path runs BEFORE `deliver`.

    This exists because `_find_fulfilled_registration` matches on `origin_request == request_uuid` ALONE, so
    "the artifact exists" is not "this caller owns it". An operator seated as an actant on the request book
    holds its key, can therefore READ other principals' fulfilled request uuids, and
    `build_request(..., uuid=…)` accepts an explicit uuid — so a stranger could name a FULFILLED uuid and,
    with the gates running after `deliver`, be sealed the victim's book content key (`deliver_key` only
    checks that the ATTACKER's own principal verifies; it never checks entitlement to the book). Gate
    finding F2 on #411.

    A STAMPED registration answers exactly. Since the gate began passing non-owner members
    (`PROJECT_MEMBER`), `create_book` stamps `origin_requester` beside `origin_request`, and entitlement to
    a stamped artifact is `origin_requester == requester` — adoption is "the same request, re-driven",
    nothing wider. This is what keeps a MEMBER's own re-drive converging (their stamp matches, whatever the
    project record or their role has since become) without entitling every write-capable member to every
    other member's book and key. Ownership does not override the stamp: an owner naming another member's
    fulfilled uuid is not re-driving that request, and the key is not theirs.

    A LEGACY registration (no `origin_requester` — every pre-stamp record) falls back to the OWNERSHIP scan,
    minus the project's `status`: those books were all created under the owner-only gate, so any-status
    ownership still PROVES this requester is the one the artifact belongs to, and dropping the status
    requirement keeps the deliberate "adopt even when a gate would now refuse" behaviour (a fulfilled
    request whose project was RETIRED between drives still reports its standing artifact, rather than
    misreporting reality as "not a member"). A stranger owns no record under the id at any status, so
    nothing is loosened for them. A reserved SYSTEM project is the custodian's own: only the custodian
    itself."""
    from physical.app_registry import SYSTEM_APPS, project_id_of  # noqa: PLC0415 — pure, lazy

    if project_id in SYSTEM_APPS:
        return requester == configurator
    stamped = (registration or {}).get("origin_requester")
    if stamped:
        return stamped == requester
    if inv is None:
        return False
    return any(project_id_of(p) == project_id and p.get("owner") == requester
               for p in inv.list_projects())


def _not_made(tool: str, exc: Any, audit: list) -> dict:
    """The answer when `bootstrap.making` refuses. The channel in the way is in the audit too: the reason reaches the
    requester, and leaves it out when it is somebody else's."""
    audit.extend({"step": "channel_in_the_way", "channel_id": ch} for ch in exc.channels)
    return {"tool": tool, "status": "routed", "reason": str(exc), "audit": audit}


def _as_anchored(inv: Any) -> None:
    """Read the ledger as the chain holds it now: this hand may have read it long ago, or hold a record that never landed."""
    if hasattr(inv, "base_on_anchored"):
        inv.base_on_anchored()


def _find_fulfilled_registration(inv: Any, project_id: str, request_uuid: str) -> Optional[dict]:
    """The ACTIVE `book_registration` recording that `request_uuid` was already fulfilled with a book under
    `project_id` — the `create_book` dedup read. Registrations are scanned under BOTH derived project uuids
    (`project_uuid_candidates`: the new `project:` seed and the legacy `application:` seed), deduped by
    book_uuid, and matched on the `origin_request` stamp this tool files at creation. None when the request
    has no recorded fulfilment (including every pre-stamp registration — they carry no `origin_request`).

    The match itself lives in `physical.app_registry.find_registration_by_origin_request`, beside the
    `build_book_registration` that WRITES the stamp — `bootstrap.share_folder` adopts on the same key, and
    a second hand-rolled scan that drifted from this one would mean two answers to "was this request
    already fulfilled?". This wrapper keeps the tool-local name the gates document."""
    from physical.app_registry import find_registration_by_origin_request  # noqa: PLC0415 — pure, lazy

    return find_registration_by_origin_request(inv, project_id, request_uuid)


#: The system project NS2a filed a book with a namespace and NO project under, while `book_registration` still
#: required a `project_id`. Since NS2b (book_registration 1.4.0) such a book is registered with no project at
#: all, grouped under its namespace; this name is kept only so `migration.refile_projectless_books` can find the
#: registrations NS2a filed and re-file them.
PROJECTLESS_BOOK_PROJECT = "arann"


def _book_role(purpose: Any) -> str:
    """The role a book plays in its namespace, from its purpose — the rule N2 placed every existing book by
    (`migration._role`): a code book is a `repo`, a `team` book a `team` book, anything else a `volume`."""
    p = str(purpose or "").lower()
    return "repo" if p == "code" else "team" if p == "team" else "volume"


_BOOK_NAME_RE = None


def book_name_refusal(name: Any, *, projectless: bool) -> Optional[str]:
    """Why `name` cannot name a book in its namespace, or None (kilai build plan K1). A name is a link segment
    (`mnem::<chain>/<path>/<name>`, `metarium://<genesis>/<path>/<name>/…`): lower-case, starting with a letter
    or digit, at most 64 characters, and NEVER all digits — an all-digit segment is a channel in a link
    (namespaces plan §6.1). Only a projectless book in a namespace takes one; a project's books are named by
    their project."""
    import re  # noqa: PLC0415

    global _BOOK_NAME_RE
    if _BOOK_NAME_RE is None:
        _BOOK_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
    if not projectless:
        return "a book name is only for a book in a namespace with no project (a project's books are named by it)"
    if not isinstance(name, str) or not _BOOK_NAME_RE.fullmatch(name):
        return f"name={name!r} is not a book name ([a-z0-9][a-z0-9._-]{{0,63}})"
    if name.isdigit():
        return f"name={name!r} is all digits, which a link reads as a channel"
    return None


def _named_child(child: dict, name: Optional[str], role: str) -> dict:
    """The `children/` entry, carrying the book's NAME when it has one (else exactly as built: `ch<N>`). A registration
    with no name of its own carries the book's id there: that is no name."""
    if name and name != child.get("book_uuid"):
        child = {**child, "name": name, "label": f"{name} ({role})"}
    return child


def _resolve_namespace(stack: Any, inv: Any, namespace: Any) -> tuple:
    """READS ONLY. `(namespace_channel, None)` when `namespace` is a well-formed path, held by exactly one
    ACTIVE `namespace_registration` in the ledger `inv`, on a chain that supports namespaces and MARKS that
    channel a namespace; else `(None, reason)`. Every NS2a placement resolves through this BEFORE its first
    chain write, so a namespace that cannot be honoured refuses the whole act — a book or project made
    outside the namespace it asked for is the wrong act, never a degraded success. The one resolver NS6's
    system books use too (`physical.system_namespaces.resolve_namespace`), so both read the ledger alike."""
    from physical.system_namespaces import resolve_namespace  # noqa: PLC0415 — pure, lazy

    return resolve_namespace(getattr(stack, "mnembook", None), inv, namespace)


def _place_under(stack: Any, cid: int, ns_ch: int, *, signer: Any, audit: list) -> None:
    """Put the just-made (or just-claimed) channel `cid` under namespace `ns_ch` on chain. A channel already
    there is left alone; one under ANOTHER parent raises — the callers only hand over a fresh channel or a pool
    channel `_take_from_pool` filtered on its parent, so reaching that is a bug to hear about, not to absorb."""
    client = stack.mnembook
    current = client.channel_parent(cid)
    if current == ns_ch:
        audit.append({"step": "already_placed", "channel_id": cid, "parent": ns_ch})
        return
    if current is not None:
        raise RuntimeError(f"ch{cid} sits under ch{current} on chain, not under the namespace ch{ns_ch}")
    client.set_channel_parent(cid, ns_ch, signer=signer)
    audit.append({"step": "set_parent", "channel_id": cid, "parent": ns_ch})


def governor_audit(stack: Any, ns_ch: Optional[int], requester: Any) -> dict:
    """THE GOVERNOR CHECK (plan §A.4, Level A — RECORDED ONLY). Reads, never decides: walks the target namespace
    `ns_ch` and its ancestors (nearest first) and reads each one's actants, then records whether `requester`
    governs the target (under runtime 108 a namespace's actants govern everything below it). The fulfilment's
    audit carries it, so anyone can check afterwards who asked with what standing, and N4 has the fact it will
    route on. A read that fails is recorded as unknown (`governs: None`) — never as "does not govern"."""
    entry: dict = {"step": "governor_check", "requester": requester, "namespace_channel": ns_ch,
                   "decides": False}
    if ns_ch is None:
        entry.update(governs=False, chain=[], note="the root: only the chain's custodian governs it")
        return entry
    client = getattr(stack, "mnembook", None)
    try:
        if hasattr(client, "namespace_ancestors"):
            chain = [int(ns_ch)] + [int(c) for c in client.namespace_ancestors(int(ns_ch))]
        else:                                   # a client without the walk: the same walk by parent reads
            chain, cur = [int(ns_ch)], client.channel_parent(int(ns_ch))
            while cur is not None and len(chain) <= 8:
                chain.append(int(cur))
                cur = client.channel_parent(int(cur))
        rows = []
        for ch in chain:
            actants = list(client.channel_actants(ch))
            rows.append({"channel_id": ch, "governs": requester in actants})
        entry.update(chain=rows, governs=any(r["governs"] for r in rows))
    except Exception as exc:  # noqa: BLE001 — recorded, never decisive: the custodian approves (D3)
        entry.update(governs=None, error=repr(exc))
    return entry


def _namespace_book_of(stack: Any, ledger: Any, ns_ch: int) -> tuple:
    """`(book, registration)` — the namespace `ns_ch`'s OWN book, opened through the stack, found by its ACTIVE
    `namespace_registration` in `ledger`. Raises when it cannot be found or opened: the caller is writing a record
    the request needs, and a missing book is a failure to report, never a write to skip."""
    from .reads import _ns_channel  # noqa: PLC0415 — call-time (cycle)

    regs = [n for n in ledger.list_namespace_registrations()
            if _ns_channel(n.get("channel_id")) == int(ns_ch) and (n.get("status") or "active") == "active"]
    if len(regs) != 1 or not regs[0].get("book_uuid"):
        raise RuntimeError(f"namespace ch{ns_ch} has {len(regs)} active registrations naming its book — its "
                           f"records cannot be written")
    return stack.open_book(regs[0]["book_uuid"], int(ns_ch)), regs[0]


class NamespaceSeatLeft(RuntimeError):
    """The custodian's temporary seat on a namespace could not be taken away. Never wrapped into a "safe to approve
    again" message: the seat has to come off first (a standing seat governs the whole subtree, runtime 108).
    Also raised when the seat was asked for, the answer was lost, and it is not on chain YET: it may still land."""


#: After an `add_actant` whose answer was lost: how long to wait before each fresh look for a seat that landed late.
_SEAT_RECHECK_S = (6.0, 12.0, 24.0)


def _seat_creator_on_book(stack: Any, cid: int, *, configurator: Any, signer: Any, audit: list) -> None:
    """Seat the custodian that configures a just-made BOOK channel as an actant on it, unless it already is.

    Books only: a namespace channel is made with no standing custodian seat on purpose (runtime 108 — a namespace's
    actants govern everything beneath it), and `create_namespace` does not come through here.

    The pallet lets only a channel's configurator change its ACL, so the seat is added only when the signer IS the
    configurator; any other signer is reported in the audit and left alone, never guessed at (a `CallForbidden`
    here would fail a book that is otherwise complete). A failure of the add itself raises: the book would be
    anchored on chain and invisible to every reader, and a quiet pass is how that went unnoticed before."""
    client = stack.mnembook
    if not configurator:
        audit.append({"step": "custodian_seat_skipped", "channel_id": cid, "reason": "no configurator named"})
        return
    if _signer_address(signer) not in (configurator, signer):
        # a real signer (it has an address) whose address is not the configurator: the pallet would refuse
        audit.append({"step": "custodian_seat_skipped", "channel_id": cid, "actant": configurator,
                      "reason": "the signer is not the channel's configurator"})
        return
    if configurator in client.channel_actants(cid):
        audit.append({"step": "custodian_already_seated", "channel_id": cid, "actant": configurator})
        return
    client.add_actant(cid, configurator, signer=signer)
    audit.append({"step": "seat_custodian_on_book", "channel_id": cid, "actant": configurator})


#: The errors that say nothing was sent, or that the chain answered no. By name: they live in packages this module does
#: not import. `ExtrinsicSentUnread` (sent, outcome unread) is a ChainError too and is deliberately NOT here.
_REFUSED_OUTRIGHT = ("ChainError", "ExtrinsicNotSent", "ExtensionPayloadUnavailable", "SeatRefused", "ApprovalDenied",
                     "SigningError")


def _may_still_land(exc: Optional[BaseException]) -> bool:
    """Did a submit fail in a way that leaves its outcome open? A refusal (the chain's, our own seat guard's,
    or the signer's) is an answer; a timeout or a dropped connection is not."""
    return exc is not None and type(exc).__name__ not in _REFUSED_OUTRIGHT


def _sealed_by(client: Any, ns_ch: int) -> Optional[int]:
    """The namespace whose seal covers `ns_ch`: itself, or the nearest sealed one above it (the rule `seat_custodian`
    keeps: a seal covers its subtree). None = not sealed. A read that fails raises: unknown is never "not sealed"."""
    if not hasattr(client, "is_sealed"):            # a chain from before seals
        return None
    if client.is_sealed(int(ns_ch)):
        return int(ns_ch)
    return next((int(a) for a in client.namespace_ancestors(int(ns_ch)) if client.is_sealed(int(a))), None)


def _namespace_write_refusal(client: Any, ns_ch: int, me: str, *, approved: bool) -> Optional[str]:
    """Why this hand may not write the records of namespace `ns_ch` — or None. ONE function for the check before a
    book is made and the check before the write, so the two never disagree. Reads only; a read that fails raises.

    SEALED: only on a person's approval of this very act (`approved`), whether or not this hand is on the channel at
    this moment — a seat left by a run that died, or held for a second by another approved write, is not permission.
    NOT SEATED: only the channel's configurator can seat this hand, so any other key can never finish the write."""
    seal = _sealed_by(client, ns_ch)
    if seal is not None and not approved:
        under = "" if seal == int(ns_ch) else f" (it sits under sealed namespace ch{seal})"
        return (f"namespace ch{ns_ch} is sealed{under} — writing in a sealed namespace is a human decision, and no person "
                f"approved it for this act")
    if me not in client.channel_actants(int(ns_ch)):
        configurator = client.channel_configurator(int(ns_ch))
        if configurator != me:
            return (f"namespace ch{ns_ch} has no seat for this hand, and only its configurator ({configurator}) "
                    f"may seat on it — this hand signs as {me}")
    return None


def _write_namespace_records_seated(stack: Any, ledger: Any, ns_ch: int, *, signer: Any, audit: list,
                                    committed_at: str, sealed_ok: bool = False,
                                    request_uuid: Optional[str] = None, **kw: Any) -> dict:
    """`_write_namespace_records` through `_seated_on_namespace`."""
    return _seated_on_namespace(
        stack, ledger, ns_ch,
        lambda: _write_namespace_records(stack, ledger, ns_ch, signer=signer, committed_at=committed_at, **kw),
        signer=signer, audit=audit, committed_at=committed_at, sealed_ok=sealed_ok, request_uuid=request_uuid)


def _namespace_act_refusal(client: Any, ledger: Any, ns_ch: int, me: str) -> Optional[str]:
    """`_namespace_write_refusal` for an act that carries no approval for a sealed namespace (every one but
    `create_book` and a design) — or None. SEALED: this hand is never seated for it. Only a seat somebody gave it there
    on purpose is used; one that an open `temporary_seat` note says was left behind is not. Reads only."""
    ch = int(ns_ch)
    if _sealed_by(client, ch) is None:
        return _namespace_write_refusal(client, ch, me, approved=False)
    seated = me in client.channel_actants(ch)
    if seated and not any(n.get("address") == me for n in ledger.list_temporary_seats(ch)):
        return None
    if seated:
        return (f"namespace ch{ch} is sealed, or sits under a sealed one, and the custodian's seat there was left behind "
                f"by an earlier act, so it is no permission. Take it off first (remove_actant ch{ch} {me})")
    return (f"namespace ch{ch} is sealed, or sits under a sealed one, and the custodian ({me}) has no seat there; this "
            f"act never takes one. Use a namespace that is not sealed, or seat the custodian there by hand "
            f"(add_actant ch{ch} {me}), ask again, and take the seat off after")


def _write_on_namespace(stack: Any, ledger: Any, ns_ch: int, write: Any, *, signer: Any, audit: list,
                        committed_at: str, note_id: Optional[str] = None) -> Any:
    """Run `write` (a write into namespace `ns_ch`'s own book) for an act that carries no approval for a sealed one:
    seated for the length of the write, or on the seat this hand was given in a sealed namespace. Raises, with
    nothing seated or written, when `_namespace_act_refusal` says no. `note_id` marks the seat's note as this act's own."""
    client, me = stack.mnembook, _signer_address(signer)
    refused = _namespace_act_refusal(client, ledger, ns_ch, me)
    if refused:
        raise RuntimeError(f"{refused}; nothing was seated and nothing was written")
    if _sealed_by(client, ns_ch) is not None:
        audit.append({"step": "custodian_already_seated", "channel_id": int(ns_ch), "actant": me, "sealed": True,
                      "note": "not added by this act, so not removed by it"})
        return write()                              # never `_seated_on_namespace`: it could add a seat inside a seal
    return _seated_on_namespace(stack, ledger, ns_ch, write, signer=signer, audit=audit, committed_at=committed_at,
                                request_uuid=note_id)


def _seated_on_namespace(stack: Any, ledger: Any, ns_ch: int, write: Any, *, signer: Any, audit: list,
                         committed_at: str, sealed_ok: bool = False, request_uuid: Optional[str] = None) -> Any:
    """`write()`, with this hand SEATED on the namespace channel for exactly the length of the write.

    A namespace made by `create_namespace` has NO seats but its admin's (runtime 108: a namespace's actants govern
    everything beneath it, so a standing custodian seat is refused on purpose), and the chain takes a write to the
    namespace's own book only from an actant. So: refuse first (`_namespace_write_refusal`: a SEALED namespace without
    a person's approval of this very act, or a hand that is not the configurator), then add the seat
    (`seat_custodian`), write, and take it away again (`unseat_custodian`) on any exit this process lives to see: an
    error, an interrupt, an `add_actant` that landed but raised on the way back (the seat is looked for again, for a
    while). A removal that fails, or an add whose answer was lost, raises `NamespaceSeatLeft`, naming the channel.

    The ledger is told first, on every namespace: an open `temporary_seat` note goes in before the seat is asked for,
    and is closed once the seat is seen to be gone. A run that was killed, or could not remove its
    seat, leaves the note open, and the next run that may write there finds both, uses the seat and removes it. (A note that
    stayed open with no seat behind it can cost the custodian a seat given on purpose later: less authority, never
    more, and the act's audit says so.) An open note of ANOTHER address still seated (the custodian's key before a change) is
    reported, not touched. A seat with NO open note (an
    older namespace such as /mnembyte, one somebody gave the custodian on purpose) is left as found, and the audit
    SAYS it was not added by this act."""
    client = stack.mnembook
    ch = int(ns_ch)
    me = _signer_address(signer)
    refused = _namespace_write_refusal(client, ch, me, approved=sealed_ok)
    if refused:
        raise RuntimeError(f"{refused}; nothing was seated and nothing was written")
    sealed = _sealed_by(client, ch) is not None
    if sealed and not sealed_ok:                    # sealed since the line above asked
        raise RuntimeError(f"namespace ch{ch} was sealed just now; nothing was seated and nothing was written")

    held = me in client.channel_actants(ch)
    notes = ledger.list_temporary_seats(ch)         # always: this act closes the ones left open with no seat, too
    ours = [n for n in notes if n.get("address") == me]
    for other in {str(n.get("address")) for n in notes} - {me}:
        if other in client.channel_actants(ch):
            audit.append({"step": "another_key_left_a_seat", "channel_id": ch, "actant": other,
                          **({"sealed": True} if sealed else {"noted": True})})
    said = {"sealed": True} if sealed else {"noted": True} if ours else {}
    if held and not ours:
        audit.append({"step": "custodian_already_seated", "channel_id": ch, "actant": me, **said,
                      "note": "not added by this act, so not removed by it"})
        return write()

    def note(recs: list) -> None:
        ledger.file_temporary_seats(recs, signer=signer, committed_at=committed_at)

    if held:
        audit.append({"step": "custodian_seat_left_behind", "channel_id": ch, "actant": me, **said,
                      "note": "noted by another run that has not removed it; this one does"})
    else:
        from physical.temporary_seat import build_temporary_seat  # noqa: PLC0415 — lazy
        mine = build_temporary_seat(ch, me, "open", at=committed_at, request_uuid=request_uuid)
        note([mine])                                # raises → nothing was seated
        ours = [n for n in ours if n.get("uuid") != mine["uuid"]] + [mine]
        audit.append({"step": "seat_custodian", "channel_id": ch, "actant": me, "temporary": True,
                      **({**said, "by": "a person's approval of this request"} if sealed else {})})
    again = ("" if not ours else "; approving the same request again takes it away" if sealed_ok else
             "; the next act that writes in this namespace takes it away too")
    lost: Optional[BaseException] = None            # the add raised: whether it landed is not known
    try:
        if not held:
            try:
                client.add_actant(ch, me, signer=signer)
            except BaseException as exc:
                lost = exc
                raise
        return write()
    finally:
        # runs on BaseException too. If add_actant raised, the seat may still have landed: re-read, remove only
        # what is there NOW (this act's own seat: we proved it was absent a moment ago, or the open note says so).
        open_question = _may_still_land(lost)
        try:
            seated = me in client.channel_actants(ch)
            if not seated and open_question:
                try:
                    for wait in _SEAT_RECHECK_S:
                        _sleep(wait)
                        seated = me in client.channel_actants(ch)
                        if seated:
                            break
                except BaseException as stop:  # noqa: BLE001 — interrupted: one last look, then say it is open
                    lost = stop
                    seated = me in client.channel_actants(ch)
            if seated:
                try:
                    client.remove_actant(ch, me, signer=signer)
                except Exception:  # noqa: BLE001 — another run may have removed it first: gone is gone
                    if me in client.channel_actants(ch):
                        raise
                audit.append({"step": "unseat_custodian", "channel_id": ch, "actant": me, **said})
        except Exception as exc:  # noqa: BLE001 — raised below as NamespaceSeatLeft, in place of whatever was in flight
            raise NamespaceSeatLeft(
                f"the custodian ({me}) is STILL seated as an actant on namespace ch{ch} — remove it "
                f"(remove_actant ch{ch} {me}) before anything else{again}: {exc}") from exc
        if not seated and open_question:
            raise NamespaceSeatLeft(
                f"the custodian ({me}) asked for a seat on namespace ch{ch} and the answer was lost: it is not on "
                f"chain now, but it may still land — look again before anything else{again}: {lost}") from lost
        if ours:
            from physical.temporary_seat import closed  # noqa: PLC0415 — lazy
            try:
                note([closed(n, at=committed_at) for n in ours])     # only the notes this run saw or made
            except Exception as exc:  # noqa: BLE001 — the seat IS gone; the next run closes the note
                audit.append({"step": "temporary_seat_note_left_open", "channel_id": ch, **(said or {"noted": True}),
                              "error": str(exc)[:200]})


def _sealed_seat_sentence(audit: list) -> str:
    """What a sealed namespace's owner should read about this hand's seat there, for the act's own `reason` (the
    audit's details do not travel to every console). "" when no seat inside a seal, or left behind by another run, was involved."""
    steps = [a for a in audit if a.get("sealed") is True or a.get("noted") is True]
    names = {a.get("step") for a in steps}
    if not names:
        return ""
    ch, out = steps[0].get("channel_id"), ""
    where = f"{'sealed ' if steps[0].get('sealed') else ''}namespace ch{ch}"
    if "unseat_custodian" in names and "custodian_seat_left_behind" in names:
        out += (f"; a seat the custodian had on {where}, noted as temporary by another run and never "
                f"given back, was used for this write and is gone again")
    elif "unseat_custodian" in names:
        out += (f"; on this approval the custodian held a seat on {where} for the one write that "
                f"lists the book, and it is gone again")
    elif "custodian_already_seated" in names:
        out += (f"; the custodian HOLDS A SEAT on {where} that this act did not add and did not "
                f"remove — check whether it should be there")
    for a in steps:
        if a.get("step") == "another_key_left_a_seat":
            out += (f"; ANOTHER KEY ({a.get('actant')}) STILL HOLDS A SEAT on {where} that was meant "
                    f"to be temporary — remove it")
    if "temporary_seat_note_left_open" in names:
        out += (f"; the ledger's note of the seat on ch{ch} could not be closed, so a seat given to the custodian there "
                f"would be taken away by the next {'approved book' if steps[0].get('sealed') else 'write in it'}")
    return out


def _say_the_seat(result: dict, audit: list) -> None:
    """Add `_sealed_seat_sentence` to the act's `reason`, and on its own as `sealed_seat` for a console that shows
    its own words for a finished act."""
    said = _sealed_seat_sentence(audit)
    if said:
        result["reason"] += said
        result["sealed_seat"] = said.removeprefix("; ")


def _write_namespace_records(stack: Any, ledger: Any, ns_ch: int, *, signer: Any, committed_at: str,
                             manifest: Optional[dict] = None, children: Any = (),
                             add_to_manifest: Optional[tuple] = None) -> dict:
    """Write a project's MANIFEST and/or the `children/` entries into namespace `ns_ch`'s own book (NS2b, plan
    D1 / §A.1 step 4), anchored once. `add_to_manifest=(project_id, book)` appends a book to that project's
    existing manifest in this namespace (a `create_book` naming a project whose manifest is here) — when there is
    none here, nothing is invented and the audit says so. RAISES on failure: the records are part of the act, so
    the caller's fulfilment fails and its re-drive (which adopts what was made) writes them, rather than a "done"
    that left the namespace book silent."""
    from physical.namespace_book import list_manifests, write_records  # noqa: PLC0415 — lazy

    book, _reg = _namespace_book_of(stack, ledger, ns_ch)
    note = None
    if add_to_manifest is not None and manifest is None:
        pid, entry = add_to_manifest
        found = [m for m in list_manifests(book) if m.get("project_id") == pid]
        if found:
            m = dict(found[0])
            books = [b for b in (m.get("books") or []) if b.get("channel_id") != entry["channel_id"]]
            m["books"] = books + [entry]
            m.pop("ytype_version", None)
            manifest = m
        else:
            note = f"project {pid} has no manifest in this namespace — the book is listed as a child only"
    out = write_records(book, manifest=manifest, children=children, signer=signer, committed_at=committed_at)
    out = {"step": "namespace_records", "namespace_channel": int(ns_ch), "written": True, **out}
    if note:
        out["note"] = note
    return out


def _kept_manifest(book: Any, fresh: dict) -> dict:
    """The manifest to write for a project that may have one here already: that one as it stands (its status, history,
    origin and any book added since), with the project's own two books put right. None there, or one that names neither
    of them: `fresh`."""
    from physical.namespace_book import list_manifests  # noqa: PLC0415 — lazy
    there = next((m for m in list_manifests(book) if m.get("project_id") == fresh["project_id"]), None)
    own = {b["channel_id"]: b for b in fresh["books"]}
    if there is None or not any(b.get("channel_id") in own for b in there.get("books") or []):
        return fresh                                # none, or an earlier project's that had this id
    books = [own.pop(b.get("channel_id"), b) for b in (there.get("books") or [])]
    return {**{k: v for k, v in there.items() if k != "ytype_version"}, "books": books + list(own.values())}


def _mount_of(namespace: str, project_id: str) -> str:
    """Where a project's VOLUME mounts in the tree: its namespace's path plus the project's own name (the id
    without the namespace prefix a derived id carries) — `/team` + `team-films` → `/team/films`."""
    prefix = "-".join(seg for seg in str(namespace).strip("/").split("/") if seg)
    tail = project_id[len(prefix) + 1:] if prefix and project_id.startswith(prefix + "-") else project_id
    return f"{namespace.rstrip('/')}/{tail}"


def _placement_hand(ctx: Any) -> frozenset:
    """The keys this hand holds (`drive._hand_addresses`): exempt from the directory standing, as in C1. Empty when
    they cannot be read (nobody exempt: fail-closed)."""
    try:
        from .drive import _hand_addresses  # noqa: PLC0415 — call-time (cycle)
        return frozenset(_hand_addresses(ctx))
    except Exception:  # noqa: BLE001
        return frozenset()


@tool("create_book")
def create_book(ctx: Any, *, requester: str, owning_project: Optional[str] = None, configurator: str,
                keyring_path: Optional[str] = None, custody_book_uuid: Optional[str] = None,
                custody_channel: Optional[Any] = None, purpose: str = "",
                committed_at: Optional[str] = None, request_uuid: Optional[str] = None,
                inventory_book_uuid: Optional[str] = None, inventory_channel: Optional[Any] = None,
                deliver: Optional[Any] = None, drive_seat: Optional[str] = None,
                request: Optional[dict] = None, request_book: Optional[str] = None,
                request_channel: Optional[Any] = None, writer: Optional[str] = None,
                use_pool: bool = False, namespace: Optional[str] = None,
                own_namespace_only: bool = False, deployment: Optional[dict] = None,
                requester_directory: Optional[Any] = None, name: Optional[str] = None,
                sealed_namespace_ok: bool = False) -> dict:
    """Create a project-scoped book for `requester` — the canonical composition, mirroring the autoapprover's
    execute._create_book against the raw bootstrap Stack (`ctx.stack.raw`), signed by the custodian
    (`ctx.signer`). EVERY book belongs to a project the requester is a member of (docs/naming-and-taxonomy
    §2), so the membership GATE runs BEFORE any chain write — a bad ask never leaves an orphan/mis-attributed
    book. MEMBERSHIP IS WHAT THE GATE HONOURS, not just ownership (mnembyte, 2026-08-31): the project's
    owner passes, and so does a requester holding an ACTIVE `app_role` on the project whose EFFECTIVE roles
    include a book-creating one (`physical.app_role.BOOK_CREATING_ROLES` — owner / editor / committer /
    code-editor / data-editor; `join_project`'s default `reviewer` is read-side and does NOT pass). Before this, the gate
    read only the record's `owner` while its own refusal advised "join it (join_project) first" — so a
    freshly joined member re-filed and was refused forever. The console approve-click is the authorization;
    this only executes.

    SELF-IDEMPOTENT under an at-least-once re-drive, keyed on `request_uuid` (the ask's own identity — a
    project legitimately owns many books, even of the same purpose, so nothing else about the request is
    stable). The book_registration filed at creation is stamped `origin_request: <request_uuid>` plus
    `origin_requester: <requester>`; a re-run that finds an ACTIVE registration with that stamp ADOPTS the
    book — returns its coordinates and re-attempts key delivery — instead of provisioning a second one. This
    is what makes the CALLER's own outcome record (e.g. mnem-cloud's ChainAction coords) an optimisation
    rather than a correctness dependency: even a retry that lost every record converges on the one book.
    Callers that pass no `request_uuid` get the old always-create behaviour. A try that stopped between the channel
    and its registration (step 5) is found by its `channel_note` (`bootstrap.making`): the note is filed before the channel is
    made and names it straight after, and the re-drive runs steps 2-7 on that channel. Where the note names none and a
    new channel nothing explains is there, it refuses and names it; it never makes a second one.

    ADOPTION IS GATED, NOT TRUSTED. The dedup match is on `origin_request == request_uuid` alone, so the
    match proves the ARTIFACT exists, never that this caller owns it — and the request uuid is not a secret
    (an operator seated on the request book holds its key and can read other principals' fulfilled uuids;
    `build_request` accepts an explicit uuid). So `_entitled_to_adopt` runs BEFORE any coordinates are
    returned and before `deliver`: on a registration stamped `origin_requester`, entitlement is strict
    equality with the requester (adoption is "the same request, re-driven" — a member's own re-drive
    converges; another member, or even the owner, naming that uuid is refused, because the KEY is not
    theirs); on a legacy unstamped registration it falls back to project OWNERSHIP. A refused caller gets
    the plain membership refusal, with no coordinates in the reason and no key. The entitlement check used
    to sit AFTER `deliver`, which released another principal's book key (gate finding F2 on #411).
    Ingress helps but is not the boundary: `physical.requests.ingest_filer` rebuilds the uuid5 with
    `requester` in the seed and forces `requester == by`, but `ops/file-request-kilai.py`'s seated-actant
    path bypasses that entirely.

    Steps (each after the gate passes): create the book (custodian = configurator) → mint + PERSIST its
    content key (a key that never hits disk is a lost book) → grant the requester `writer` → register the
    book under its owning project + a key-custody record in the custodian's inventory → try to DELIVER the
    content key to the requester's verified principal (the injected `deliver` seam); delivered → status
    `delivered`, else the on-chain grant stands and the key seal is DEFERRED (status `in_progress` + a `seal`
    descriptor the caller queues for the human seal, exactly as execute._create_book's `_queue_seal`).

    A GATE failure returns `{status: "routed", reason}` (never raises) — the caller surfaces the reason,
    and the reason says which membership state the ledger actually puts the requester in
    (`_project_membership` / `_membership_refusal`): no ACTIVE project record under that id →
    `new_project`/`join_project`; the record exists but is OWNERLESS (and the requester holds no
    book-creating role) → a custodian `set_project_owner` repair or a role grant; a member whose every role
    is read-side → re-file `join_project` naming a book-creating role; no standing at all → `join_project`
    with such a role. One message for all of these is what sent a live mnembyte fulfilment round an
    exitless loop.

    A FURTHER REFUSAL SITS AHEAD OF ALL OF THESE, AND IT IS NOT A MEMBERSHIP VERDICT. The gate is only as true
    as the book it reads, so the ledger is resolved FIRST, through the shared `reads._ledger`: the per-call
    coords, else the ESTATE's configured book (`MNEM_INVENTORY_BOOK_UUID` / `MNEM_INVENTORY_CHANNEL`), else
    a stack default that names a real channel — and when none of those resolves, the tool refuses NAMING
    THE MISSING CONFIGURATION rather than reporting what it found in a book it never opened. This is the
    defect measured on the live mnembyte hand (2026-08-12): the deployed revision carried both variables,
    only `tools/audit.py` and `tools/deploy.py` read them, and `getattr(stack, "inventory", None)` here
    handed the gate the channel-0 sentinel — an EMPTY listing, returned to the operator as "you are not a
    member of a project that does not exist", whose two named remedies were both dead ends while
    `list_projects` and `list_project_roles`, given the coords, showed the project plainly. A tool that
    could not open a book must never issue a judgement about what is in it. Third instance of the #405
    family, after `create_project` and `join_project`.

    `params`:
      - `requester`         : the operator the book is created for (gets the writer seat)             [required]
      - `owning_project`    : the owning project id (project_id / legacy app_id) the requester belongs to;
                              required unless a `namespace` is given (a book in a namespace may belong to
                              no project, D7)                                                         [optional]
      - `configurator`      : the custodian ss58 (the book's configurator; == the signer's address)  [required]
      - `keyring_path`      : where to PERSIST the minted key (deployment keyring); omit only if the
                              stack's keyring autosaves                                               [optional]
      - `custody_book_uuid` / `custody_channel` : the custodian's ch3 inventory coords (register_book +
                              key custody land here); omitted → the ledger resolved below            [optional]
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER the membership GATE reads and the
                              `book_registration` is filed into. Naming them WINS over both the custody
                              book and the estate's configuration — a caller who names a ledger meant to
                              direct the question. Omitted → `MNEM_INVENTORY_BOOK_UUID` /
                              `MNEM_INVENTORY_CHANNEL`, then a stack default naming a real channel; none
                              of the three → a routed refusal naming the missing configuration, never a
                              membership verdict read out of a book that was never opened              [optional]
      - `purpose`           : a human note stored on the book_registration                           [optional]
      - `committed_at`      : ISO timestamp (default now)                                            [optional]
      - `request_uuid`      : the fulfilled request's uuid — the DEDUP key stamped onto the
                              book_registration (`origin_request`) and resolved before provisioning,
                              so a re-driven approval adopts the existing book; omit for a direct
                              (request-less) invocation                                               [optional]
      - `deliver`           : an optional `deliver(book_uuid, requester) -> bool` seam (the live
                              auto key-deliverer); absent → key delivery is deferred to the seal step [optional]
      - `namespace`         : the namespace path the book is made IN (NS2a). Resolved BEFORE any chain write
                              (`_resolve_namespace`: active in the ledger, marked on chain) — one that
                              cannot be honoured refuses the act, never a book made elsewhere. The new
                              channel (fresh, or from the pool — a pooled channel under another parent is
                              skipped) is placed under it, and its registration carries `namespace_channel`
                              and a `role` from its purpose. WITH NO `owning_project` the book belongs to no
                              project (D7): the membership gate does not apply — such a book is approved by
                              the custodian by hand (Q-A3; the autoapprover routes it) — and the ledger files
                              it under the system project `PROJECTLESS_BOOK_PROJECT`                [optional]
      - `name`              : the book's NAME in its namespace (kilai build plan K1) — a repo's name, e.g.
                              `mnem-core` under `/kilai/mnemproject`. Only for a book with a namespace and
                              NO project (a project's books are named by the project). Stamped on the
                              registration (`name`) and on the namespace's `children/` entry (`name`,
                              `label`), which is what a name-form link (`mnem::<chain>/<path>/<name>`)
                              resolves. `[a-z0-9][a-z0-9._-]{0,63}`, never all digits (a digit segment is a
                              channel). Refused before any chain write when malformed or misplaced  [optional]
      - `own_namespace_only`: the AUTOAPPROVER's flag (a STANDING rule's fulfilment). Set, a book that names NO
                              namespace is routed (nothing about the requester could be checked), and one with a namespace
                              is placed only when the requester is a person and an ACTANT of the namespace's
                              own channel, read from the chain (organization plan A3 by seat, O17 R1), or —
                              D13's project bridge, for a PERSON only, until projects go (O17 R4) — when
                              it is the owning project's OWN namespace (2026-12-05; until R4 this also admits
                              a project-member person who is only a listener there, or holds no seat). An
                              agent (Q2) is never placed; a listener or a chain read that fails is routed; so is a requester the identity directory does not list as
                              active. Everything is read before anything is written
                              (`custodian_toolbox.placement.standing_placement_refusal` → `physical.policy.placement_refusal`); a
                              book with NO project is routed before anything is even READ (Q-A3 beats D13,
                              NS1c). A human approval (the console) leaves it off                       [optional]
      - `sealed_namespace_ok`: a PERSON approved this very request, so this hand may take a seat on its SEALED
                              namespace for the length of the one write that lists the book there, and `reason`
                              says so (`_write_namespace_records_seated`). Default off, so a caller that
                              says nothing is refused BEFORE a book is made. Set only by a surface where a person
                              approves one request by hand; it needs that request's `request_uuid`, and is refused
                              beside `own_namespace_only` (a standing rule is not a person)            [optional]
      - `deployment`        : with `own_namespace_only`, names the identity directory (`directory_databook`,
                              `directory_model`, `deployment_name`, optionally `genesis`) that decides the
                              requester's kind and standing (a person's 2.0 entry; an agent's B1 records; a key
                              this hand holds is exempt). None → no directory: the standing is not consulted and
                              the requester is treated as an AGENT (the capped kind)                    [optional]
      - `requester_directory`: a seam `requester -> (standing, records)` replacing the directory read (tests) [optional]
      - `drive_seat`        : the tenant's DRIVE seat, when the request asked `drive: true` — seated as a
                              writer on the new book and handed its key, in the same act (`connect_drive`).
                              From the custodian's configuration, NEVER from the request. Its principal is
                              checked BEFORE the book is made: an ask for a drive that cannot be connected
                              makes no book                                                            [optional]
    """
    from physical.app_registry import SYSTEM_APPS  # noqa: PLC0415 — pure, lazy

    # `reads` imports THIS module, so its helpers resolve at CALL time (the deferral `set_project_owner`
    # documents) — and they are IMPORTED rather than restated, because "which book is this hand's ledger"
    # must have ONE answer across the package.
    from .reads import _ledger  # noqa: PLC0415

    # 0a · a seat inside a SEAL is a person's decision about ONE request: a flag that is not a plain true, that rides
    #      a standing rule, or that names no request, is refused before anything is read or written.
    if type(sealed_namespace_ok) is not bool:
        raise ValueError("sealed_namespace_ok must be true or false")
    if sealed_namespace_ok and (own_namespace_only or not request_uuid):
        return {"tool": "create_book", "status": "routed",
                "reason": "sealed_namespace_ok is a person's approval of one request — "
                          + ("a standing rule cannot give it" if own_namespace_only else "no request_uuid was named")
                          + "; no book was made"}

    # 0 · Q-A3 BEATS D13, before ANYTHING is read or written: `own_namespace_only` is the standing-rule flag (the
    #     autoapprover sets it), and a book in a namespace with NO project is never a standing rule's to make —
    #     only the custodian's, by hand (`physical.policy.is_projectless_namespace_book`, folded into
    #     `is_non_delegable`). Not even a requester who is a member of a project living in that namespace passes:
    #     that membership is D13's role for a book OF that project, and this book names none. No ledger, stack or
    #     chain is touched, and no dedup adoption runs (a standing rule never made such a book to adopt).
    if own_namespace_only and not owning_project and namespace is not None:
        from physical.policy import non_delegable_reason  # noqa: PLC0415 — pure, lazy
        why = non_delegable_reason({"kind": "create_book", "params": {"namespace": namespace}})
        return {"tool": "create_book", "status": "routed", "reason": f"{why} — no book was made"}
    #     And one that names NO namespace: every check a rule's book gets (the directory, the chain seat) is made against
    #     its namespace, so a person whose access was revoked would still get a book, or a first drive's key, from it.
    if own_namespace_only and namespace is None:
        return {"tool": "create_book", "status": "routed",
                "reason": "a standing rule only makes a book in a namespace, and this request names none; the "
                          "custodian decides by hand — no book was made"}

    now = committed_at or _now_iso()
    stack = getattr(ctx.stack, "raw", ctx.stack)
    signer = ctx.signer
    audit: list[dict] = []

    def rule_refusal(channel: int) -> Optional[str]:
        """Why a standing rule may not give this requester a book in the namespace on `channel` NOW, or None."""
        from ..placement import standing_placement_refusal  # noqa: PLC0415
        return standing_placement_refusal(
            stack, ns_ch=channel, requester=requester,
            project=None if projectless else _find_active_project([reg_inv], owning_project),
            deployment=deployment, requester_directory=requester_directory, hand=_placement_hand(ctx))

    # Two inventories, mirroring StackBookGranter: `custody_inv` is the DEDICATED ch3 custody book (None
    # unless coords are given — the key-custody record files ONLY here); `reg_inv` is the one the GATE and
    # register_book read.
    custody_inv = _dedicated_custody_inventory(stack, custody_book_uuid=custody_book_uuid,
                                               custody_channel=custody_channel)
    if custody_inv is not None and not (inventory_book_uuid or inventory_channel is not None):
        reg_inv = custody_inv
    else:
        # THE LEDGER THE GATE READS, by the shared resolution: per-call coords when the caller named them,
        # else the estate's configured book, else a stack default that names a real channel.
        # `getattr(stack, "inventory", None)` used to be the whole of it, and in a deployed hand that is
        # the channel-0 unset sentinel (`livestack.build_live_stack` passes `build_stack` no inventory
        # coords at all), where `list_projects()` comes back EMPTY. The gate below then read that emptiness
        # as a fact about the REQUESTER and told a live mnembyte operator, of a project two other tools
        # could see, that no such project existed (2026-08-12).
        #
        # A FAILURE TO RESOLVE IS A REFUSAL, NOT A VERDICT: `_ledger` refuses by naming the missing
        # configuration, and that reason is returned verbatim — deliberately none of the three membership
        # sentences, because a tool that could not open the ledger has learned nothing about who is in it.
        _s, reg_inv, _routed_ledger, _stamp = _ledger(ctx, "create_book",
                                                      inventory_book_uuid=inventory_book_uuid,
                                                      inventory_channel=inventory_channel)
        if _routed_ledger:
            return _routed_ledger

    # 1 · GATE — refuse before any chain write (no orphan/mis-attributed book).
    # `writer` (the request's params.writer, docs/mnembyte-net-plan.md A4): the new book's ONE writer, seated in
    # place of the requester; the requester still owns the ask and is the one the key is delivered to. A caller
    # holding the request must pass what the request says — a writer named on the leaf and not passed here would
    # seat the requester on a book meant for someone else, so that mismatch is refused before anything lands.
    # When the caller hands the request in, the two must AGREE both ways: a leaf naming a writer the caller
    # dropped, or a caller naming one the leaf never asked for, is refused.
    if isinstance(request, dict):
        leaf_writer = (request.get("params") or {}).get("writer")
        if leaf_writer != writer:
            return {"tool": "create_book", "status": "routed",
                    "reason": "the writer passed does not match the request's params.writer — no book was made"}
    if writer is not None and drive_seat is not None:
        return {"tool": "create_book", "status": "routed",
                "reason": "a writer and a drive seat are exclusive — no book was made"}
    if writer is not None:
        refused = _writer_refusal(stack, writer, configurator)
        if refused:
            return {"tool": "create_book", "status": "routed", "reason": f"{refused} — no book was made"}
    # A book IN a namespace may belong to no project (D7). Without a namespace it still must (NS1b makes the
    # namespace itself required).
    projectless = not owning_project and namespace is not None
    if projectless:
        owning_project = None       # registered with NO project, grouped under its namespace (NS2b)
    if name is not None:
        refused_name = book_name_refusal(name, projectless=projectless)
        if refused_name:
            return {"tool": "create_book", "status": "routed", "reason": f"{refused_name} — no book was made"}
    if not owning_project and not projectless:
        return {"tool": "create_book", "status": "routed",
                "reason": "create_book names no owning project — create one (new_project) or join one "
                          "(join_project) first, then re-file naming its project_id"}
    if drive_seat is not None:
        # THE LEAF, NOT THE CALLER, SAYS WHETHER THE DRIVE WAS ASKED FOR. A caller that passed the configured
        # seat on every create_book would connect the drive — and with it a link door — to books nobody asked
        # for, past the non-delegable wall `connect_drive` has. So a drive seat needs the request's own
        # coordinates, and the LIVE leaf must be a create_book whose params.drive is literally True.
        if not (isinstance(request, dict) and request_book and request_channel is not None):
            return {"tool": "create_book", "status": "routed",
                    "reason": "a drive seat came without the request it is for (request, request_book, "
                              "request_channel) — the drive is seated only when the live request asks for it; "
                              "no book was made"}
        _st, _bk, live, gate_error = read_live_leaf(
            ctx, tool="create_book", request=request, request_book=request_book,
            request_channel=request_channel, kind="create_book",
            needs_book_because="the drive is seated only when the live request asks for it",
            wrong_kind_because="a drive seat rides only a create_book that asks for the drive")
        if gate_error:
            return {"tool": "create_book", "status": "routed", "reason": f"{gate_error}; no book was made"}
        if ((live or {}).get("params") or {}).get("drive") is not True:
            return {"tool": "create_book", "status": "routed",
                    "reason": "the live create_book request does not ask for the drive (params.drive is not "
                              "true) — a drive seat was passed anyway; no book was made"}
        refused = _drive_seat_refusal(stack, drive_seat)
        if refused:
            return {"tool": "create_book", "status": "routed",
                    "reason": f"{refused} — no new book was made by this attempt"}

    # 1a · DEDUP — was THIS request already fulfilled? The LOOKUP runs before the remaining gates on purpose:
    #      adoption provisions NOTHING (the book, its key, and the writer grant all landed on the first
    #      drive), so it must report the standing artifact even if ledger state has since drifted in a way
    #      the create-time gates would refuse — routing a fulfilled request as "not a member" because the
    #      project was RETIRED between drives would misreport reality. The registration scan needs the owning
    #      project id, hence after gate 1.
    #
    #      But the lookup is not an authorization: `_entitled_to_adopt` (below, INSIDE the branch) still has
    #      to prove this requester owns the artifact before anything is returned or delivered. What moves
    #      ahead of the gates is the reality check, not the release of a key.
    if request_uuid and reg_inv is not None:
        _as_anchored(reg_inv)
        prior = _find_fulfilled_registration(reg_inv, owning_project, request_uuid)
        if prior is not None:
            # FAIL CLOSED on a malformed/legacy registration. These keys are schema-required, but an
            # incomplete record used to raise KeyError/ValueError straight out of the tool — a 500 with no
            # routed reason, on the ADOPT path, i.e. on a re-drive of a request that already succeeded.
            # (Gate finding L2 on #411.)
            try:
                bk, cid = prior["book_uuid"], int(prior["channel_id"])
            except (KeyError, TypeError, ValueError) as exc:
                return {"tool": "create_book", "status": "routed",
                        "reason": f"request {request_uuid} matches a book_registration in this ledger that "
                                  f"names no usable book coordinates ({exc!r}) — refusing to adopt or to "
                                  f"create a second book; reconcile the registration"}
            # ENTITLEMENT BEFORE DELIVERY. Adoption must prove the caller is entitled to THIS artifact, not
            # merely that the artifact exists — `_find_fulfilled_registration` matched on `origin_request`
            # alone, so without this a stranger who names a FULFILLED uuid is handed the victim's
            # coordinates and has the victim's content key sealed into their own principal book. (Gate
            # finding F2 on #411 — the PoC is
            # `test_a_non_member_naming_a_fulfilled_request_gets_no_book_and_no_key`.) A registration this
            # tool filed carries `origin_requester`, and entitlement to it is strict equality — so a
            # member-created book adopts for its member alone, and neither a co-member nor the project's
            # owner can turn the dedup read into that member's key.
            #
            # The refusal reason comes from `_membership_refusal`, the SAME writer the create-time gate
            # below uses — so it is deliberately IDENTICAL to the reason a fresh uuid gets, and carries no
            # coordinates. `reason` reaches the requester (the loop writes
            # it onto the request's response), so naming the adopted book there would both disclose the
            # victim's book_uuid/channel and give a stranger an ORACLE for which request uuids are
            # fulfilled. The coordinates go to the custodian-side `audit` instead, where the operator
            # diagnosing the refusal can see them.
            # A book with NO project (NS2a) was filed under the system project only because the registration
            # schema still needs one; entitlement to it is the stamp alone — the same request, re-driven for the
            # same requester. Never the system project's custodian-only rule, and never the project's name in
            # the refusal: there is no project to name.
            entitled = ((prior.get("origin_requester") or None) == requester if projectless
                        else _entitled_to_adopt(reg_inv, owning_project, requester, configurator,
                                                registration=prior))
            if not entitled and projectless:
                audit.append({"step": "adopt_refused", "book_uuid": bk, "channel_id": cid,
                              "origin_request": request_uuid, "requester": requester,
                              "reason": "not the requester the book was made for"})
                return {"tool": "create_book", "status": "routed", "audit": audit,
                        "reason": "this request was already fulfilled for a different requester — nothing was "
                                  "handed over and no second book was made"}
            if not entitled:
                audit.append({"step": "adopt_refused", "book_uuid": bk, "channel_id": cid,
                              "origin_request": request_uuid, "requester": requester,
                              "reason": "not entitled to the recorded artifact"})
                return {"tool": "create_book", "status": "routed", "audit": audit,
                        "reason": (_reserved_project_refusal(owning_project) if owning_project in SYSTEM_APPS
                                   else _membership_refusal(owning_project, requester,
                                                            _project_membership(reg_inv, owning_project, requester)))}
            if own_namespace_only:      # the key goes out below: a rule may give it only to someone it would still place
                was_in = prior.get("namespace_channel")
                refused = ("the book this request made is in no namespace, so the requester's standing cannot be checked"
                           if was_in is None else rule_refusal(int(was_in)))
                if not refused:         # as a new request is checked: `rule_refusal` lets a member in and leaves this to us
                    member = _project_membership(reg_inv, owning_project, requester)
                    refused = (None if member in PROJECT_PASSES
                               else _membership_refusal(owning_project, requester, member))
                if refused:
                    audit.append({"step": "adopt_refused", "book_uuid": bk, "channel_id": cid,
                                  "origin_request": request_uuid, "requester": requester, "reason": refused})
                    return {"tool": "create_book", "status": "routed", "audit": audit,
                            "reason": f"{refused} — a standing rule hands over no key; no second book was made"}
            audit.append({"step": "adopt_book", "book_uuid": bk, "channel_id": cid,
                          "origin_request": request_uuid})
            if hasattr(stack, "finish_book_key"):       # made in another process, or not at all: the first drive's key was
                from ..design.acts import key_is_in     # noqa: PLC0415 — refused after the channel was there
                stack.finish_book_key(bk, cid)          # raises when it cannot tell
                if keyring_path and bk in stack.keyring.book_uuids() and not key_is_in(keyring_path, stack, bk):
                    stack.keyring.save(keyring_path, merge=True)     # or its save was: it is saved before it is delivered
                audit.append({"step": "finish_book_key", "book_uuid": bk})
            # a first drive that died after registering but before the namespace book's records (5c) is
            # finished here — re-writing them is idempotent (the paths are keyed on the channel / project)
            _prior_ns = prior.get("namespace_channel")
            _ns_still = None
            if _prior_ns is not None:
                _adopt_ns_ledger = reg_inv
                if custody_inv is not None and reg_inv is custody_inv:
                    _s3, _adopt_ns_ledger, _routed3, _stamp3 = _ledger(
                        ctx, "create_book", inventory_book_uuid=None, inventory_channel=None)
                    if _routed3:
                        return {**_routed3, "audit": audit,
                                "reason": f"{_routed3.get('reason')} — the adopted book's namespace records "
                                          f"could not be finished"}
                from physical.app_registry import build_namespace_child  # noqa: PLC0415 — pure, lazy
                from .reads import _ns_channel as _nsc  # noqa: PLC0415 — call-time (cycle)
                _role = prior.get("role") or _book_role(prior.get("purpose"))
                # a projectless book has no project to list, even when NS2a filed it under the system project
                _pid = None if projectless else prior.get("project_id")
                _ns_still = [n for n in _adopt_ns_ledger.list_namespace_registrations()
                             if _nsc(n.get("channel_id")) == int(_prior_ns)
                             and (n.get("status") or "active") == "active"]
            if _prior_ns is not None and not _ns_still:
                # a namespace retired since the first drive has no book to finish records in: SAID, not skipped
                audit.append({"step": "namespace_records", "written": False, "namespace_channel": int(_prior_ns),
                              "reason": "the book's namespace is no longer active in the ledger"})
            elif _prior_ns is not None:
                audit.append(_write_namespace_records_seated(
                    stack, _adopt_ns_ledger, int(_prior_ns), signer=signer, audit=audit, committed_at=now,
                    sealed_ok=sealed_namespace_ok, request_uuid=request_uuid,
                    # the ledger's archive state rides along (R3b): an adopted archived book stays archived in
                    # its namespace book too (and a `pending` entry is repaired by the re-drive)
                    # a NAMED projectless book keeps its name on the re-drive (K1 gate finding: the rebuilt entry
                    # otherwise reverts to `ch<N>` and every name-form link to it stops resolving)
                    children=[_named_child(build_namespace_child(cid, bk, _role, namespace_channel=int(_prior_ns),
                                                    project_id=_pid, purpose=prior.get("purpose") or None,
                                                    origin_request=request_uuid,
                                                    **_archive_lifecycle().child_state(prior)),
                                           name if name is not None else
                                           (prior.get("name") if not _pid and prior.get("name") not in (None, bk)
                                            else None), _role)],
                    add_to_manifest=(None if not _pid else
                                     (_pid, {"channel_id": cid, "book_uuid": bk, "role": _role,
                                             **({"purpose": prior["purpose"]} if prior.get("purpose") else {})}))))
            # A KEY-CUSTODY record for the adopted book. `register_encryption_key` runs AFTER
            # `register_book` on the create path, so a first drive that died between them left the book
            # registered with NO custody record — and the adopt path used to file none and return
            # `custody_ref: None` unconditionally, which also landed in the autoapprover's seal task. The
            # credential is uuid5(name)-deterministic, so re-filing supersedes in place: idempotent on the
            # common adopt. (Gate finding L1 on #411.)
            custody_ref = None
            if custody_inv is not None:
                custody_ref = stack.register_encryption_key(
                    bk, signer=signer, committed_at=now, inventory=custody_inv,
                    name=f"enckey-{bk}", stored_on="custodian keyring")
                audit.append({"step": "register_key_custody", "custody_ref": custody_ref,
                              "adopted": True})
            delivered = False
            if deliver is not None:
                try:
                    delivered = bool(deliver(bk, requester))
                except Exception:  # noqa: BLE001 — best-effort auto; always fall back to the human seal
                    delivered = False
            audit.append({"step": "deliver_key", "delivered": delivered})
            result = {"tool": "create_book", "book": {"channel_id": cid, "book_uuid": bk},
                      "writer": writer if writer is not None else requester,   # who the first run seated
                      "tier": "writer", "custody_ref": custody_ref, "delivered": delivered,
                      "adopted": True, "audit": audit}
            if _ns_still:                       # where it is, as the first run would have said: by the ledger NOW,
                result.update(namespace=_ns_still[0].get("path"), namespace_channel=int(_prior_ns),   # never the ask
                              role=_role, project=_pid)
            if drive_seat is not None:          # idempotent: a re-drive finishes a drive seat the first left
                result["drive"] = _seat_drive(stack, cid, bk, drive_seat, signer, deliver)
                audit.append({"step": "seat_drive", **result["drive"]})
            head = (f"request {request_uuid} was already fulfilled with book {bk} — adopted it "
                    f"(no second book created)")
            if delivered:
                result["status"] = "delivered"
                result["reason"] = f"{head}; key auto-delivered to verified principal {requester}"
            else:
                result["status"] = "in_progress"
                result["seal"] = {"book_uuid": bk, "channel_id": cid, "tier": "writer",
                                  "requester": requester, "custody_ref": custody_ref}
                result["reason"] = f"{head}; key delivery deferred — seal needed"
            _say_the_seat(result, audit)
            return result

    # 1b · THE NAMESPACE, resolved before anything is written (NS2a). Reads only. AFTER the dedup read (1a) on
    #      purpose: a fulfilled request whose namespace was retired or unmarked since still reports the book it
    #      made, rather than "no book was made".
    #      Namespaces are registered in the ch1 LEDGER. When the gate above reads the dedicated ch3 custody book
    #      (custody coords and no ledger coords — the autoapprover's shape), the namespace is looked up in the
    #      ledger the estate configures instead, through the same resolution; one that cannot be opened refuses.
    ns_ch = None
    if namespace is not None:
        ns_inv = reg_inv
        if custody_inv is not None and reg_inv is custody_inv:
            _s2, ns_inv, _routed_ns_ledger, _stamp2 = _ledger(ctx, "create_book", inventory_book_uuid=None,
                                                                inventory_channel=None)
            if _routed_ns_ledger:
                return {**_routed_ns_ledger,
                        "reason": f"{_routed_ns_ledger.get('reason')} — the namespace {namespace} could not be "
                                  f"looked up; no book was made"}
        ns_ch, ns_error = _resolve_namespace(stack, ns_inv, namespace)
        if ns_error:
            return {"tool": "create_book", "status": "routed", "reason": f"{ns_error} — no book was made"}
        ns_ledger = ns_inv
        # the governor check (A.4): recorded, never decisive — reads only, before anything is written
        audit.append(governor_audit(stack, ns_ch, requester))
    if owning_project in SYSTEM_APPS and requester != configurator and not projectless:
        return {"tool": "create_book", "status": "routed",
                "reason": _reserved_project_refusal(owning_project)}
    # The membership gate, in its refusable states (`_project_membership`) rather than one boolean — an
    # ownerless project record is refused with the sentence that names the repair, and a read-only member
    # with the sentence that names the role create_book actually needs. OWNERSHIP passes, and so does an
    # ACTIVE book-creating `app_role` (`PROJECT_MEMBER`) — the membership `join_project` files and this
    # gate's own refusal has always advised.
    # A projectless book has no membership to check: the custodian's own approval is the gate (Q-A3, until roles
    # live on namespaces), which is why the autoapprover never dispatches one.
    membership = (None if projectless
                  else _project_membership(reg_inv, owning_project, requester))
    if not projectless and membership not in PROJECT_PASSES:
        # The state is deliberately NOT emitted as a response field: the adopt-path refusal above is
        # required to be indistinguishable from this one, and a field only one of the two carries is the
        # F2 oracle again, wearing a different hat. The state reaches the operator IN the reason.
        return {"tool": "create_book", "status": "routed",
                "reason": _membership_refusal(owning_project, requester, membership)}
    # 1c · THE CHAIN SEAT, for a standing rule's fulfilment (`own_namespace_only`, the autoapprover), A3 by seat
    #      (O17 R1): the requester must be a person and an actant of the namespace channel, or — D13's project
    #      bridge, until projects go — the namespace is the owning project's own. The directory decides the
    #      requester's kind (fail-closed: "agent") and bars one who is not active. Reads only; routed before
    #      anything is written.
    if own_namespace_only:
        refused = rule_refusal(ns_ch)
        if refused:
            return {"tool": "create_book", "status": "routed", "reason": f"{refused} — no book was made"}
    # 1d · A NAMESPACE this hand may not write in (sealed, or not its configurator) is refused HERE, not at step 5c: found there, the book is
    #      already made and registered but listed nowhere and its key undelivered (seen live, 2026-12-22).
    if ns_ch is not None:
        refused = _namespace_write_refusal(stack.mnembook, ns_ch, _signer_address(signer),
                                           approved=sealed_namespace_ok)
        me = _signer_address(signer)
        if (not refused and ns_ledger is not reg_inv and me not in stack.mnembook.channel_actants(ns_ch)
                and me not in stack.mnembook.channel_actants(int(ns_ledger.channel_id))):
            refused = (f"namespace ch{ns_ch} has no seat for this hand, and it cannot note one it would take: it has "
                       f"no write seat on the ledger that holds the namespace (ch{ns_ledger.channel_id})")
        if refused:
            return {"tool": "create_book", "status": "routed", "reason": f"{refused} — no book was made"}

    # 1e · DID AN EARLIER TRY OF THIS REQUEST MAKE THE CHANNEL and stop before registering it? Reads only: it is finished
    #      below, or this refuses and names it.
    note = None
    if request_uuid:
        from bootstrap import making  # noqa: PLC0415 — live-only, lazy
        if making.keeps_notes(reg_inv):
            seated = writer if writer is not None else requester
            try:
                note = making.look(reg_inv, stack.mnembook, f"create_book:{request_uuid}", me=configurator,
                                   requester=requester, signer=signer, parent=ns_ch, seats=(seated, configurator),
                                   readers=(getattr(stack, "triage_agent", None),),
                                   once=making.for_one_request(request_uuid),
                                   done=lambda: _find_fulfilled_registration(reg_inv, owning_project, request_uuid))
                claimed = [r["channel_id"] for r in (() if note.fresh or note.channel is not None else _pooled_registrations(reg_inv))
                           if seated in stack.mnembook.channel_actants(r["channel_id"])]
                if claimed:
                    raise making.MakingRefused("an earlier try, or another request, may have taken a channel from the pool. A "
                                               "person looks at the channels in the audit first. Nothing was written", *claimed)
            except making.MakingRefused as exc:
                return _not_made("create_book", exc, audit)

    # 2 · create the book — the custodian is the configurator of the books it creates. K2 D3 first: a stack
    #     that cannot escrow the key step 3 mints refuses HERE, before the channel exists.
    if hasattr(stack, "require_escrow"):
        stack.require_escrow("create_book")
    #     And a keyring that disagrees with its file about a book refuses HERE too, for the same reason: step 3's
    #     save would refuse it, after the channel.
    for kp in dict.fromkeys(p for p in (keyring_path, *(getattr(stack, "keyring_paths", None) or ())) if p):
        if os.path.exists(kp):
            stack.keyring.save(kp, merge=True)
    # THE CHANNEL POOL FIRST, when the caller opts in (`use_pool`; see the pool section below for why it is off
    # by default — plan §7, option (a), the operator 2026-12-03): a channel that never held anything is reused before
    # a new one is made. It keeps its book uuid (uuid5 of genesis:channel, bound bind-once on
    # chain), gets a FRESH key at step 3 and no seat it had before; its old ledger copy is retired after the
    # new registration lands (step 5b). An empty pool — or a ledger that holds none — creates as before.
    if use_pool and note is not None and note.channel is None:
        try:
            note.begin()                       # a claimed channel is noted like a new one
        except making.MakingRefused as exc:
            return _not_made("create_book", exc, audit)
    try:
        pooled = (_take_from_pool(stack, reg_inv, signer=signer, configurator=configurator,
                                  seated=writer if writer is not None else requester, audit=audit,
                                  place_under=ns_ch)
                  if use_pool and (note is None or note.channel is None) else None)
    except Exception:
        if note is not None:
            try:
                note.over()
            except Exception:  # noqa: BLE001 — the first failure is the one to report
                pass
        raise
    if pooled is not None:
        cid, bk, pooled_reg = pooled
        if note is not None:
            note.name(cid)
        audit.append({"step": "take_from_pool", "channel_id": cid, "book_uuid": bk,
                      "from_project": pooled_reg.get("project_id")})
    else:
        pooled_reg = None
        # A FRESH channel in a namespace is created AND placed in one act (`channel_added_under`, through
        # `Stack.create_book(namespace_channel=…)`): a failed second step can never leave it at the root.
        resumed = note is not None and note.channel is not None
        try:
            cid, bk = stack.create_book(configurator, signer=signer,
                                        **({"namespace_channel": ns_ch} if ns_ch is not None else {}),
                                        **({"making": note} if note is not None else {}))
        except RuntimeError as exc:
            if note is None or not isinstance(exc, making.MakingRefused):
                raise
            return _not_made("create_book", exc, audit)
        audit.append({"step": "create_book", "channel_id": cid, "book_uuid": bk, **({"resumed": True} if resumed else {}),
                      **({"created_under": ns_ch} if ns_ch is not None else {})})
    # 2b · the namespace (NS2a), before anything is registered — so "registered with a namespace_channel" means
    #      "placed". A fresh channel is already there (this only reads its parent back). A POOLED channel is
    #      moved now; if that fails, the writer seat the claim gave it is taken off again before the error
    #      propagates, so the channel goes back to being an unclaimed pooled channel rather than one every later
    #      pool run skips as "a writer is already seated".
    def _release_claim() -> None:
        if pooled_reg is None:
            return
        claimed_by = writer if writer is not None else requester
        try:
            stack.mnembook.remove_actant(cid, claimed_by, signer=signer)
            audit.append({"step": "pool_release", "channel_id": cid, "removed": claimed_by})
            if note is not None:
                note.over()
        except Exception as rel:  # noqa: BLE001 — the error that led here is the one to raise
            audit.append({"step": "pool_release_failed", "channel_id": cid, "error": repr(rel)})
    if ns_ch is not None:
        try:
            _place_under(stack, cid, ns_ch, signer=signer, audit=audit)
        except Exception:
            _release_claim()
            raise

    # 3 · mint + PERSIST the content key (a minted key that never hits disk is a lost book).
    #     A POOLED channel's book may already have a key on file (read in just above). The save will not replace one,
    #     and a refused save would leave the new key in memory for every later save to trip on. So it is refused
    #     BEFORE the mint and the claimed seat comes off: reuse needs a deliberate re-key before the pool is on.
    try:
        kept = pooled_reg is not None and (stack.keyring.has(bk) or (
            hasattr(stack, "find_book_key") and stack.find_book_key(bk) is not None))
    except Exception:
        _release_claim()
        raise
    if kept:
        _release_claim()
        raise ValueError(f"create_book: the keyring or the escrow already holds a key for the pooled book {bk} (channel {cid}); "
                         f"re-key it deliberately before reusing it. No key was minted")
    unkeyed = None
    try:
        stack.mint_book_key(bk)
        if keyring_path:
            stack.keyring.save(keyring_path, merge=True)      # never drop a key another process saved meanwhile
        audit.append({"step": "mint_book_key", "book_uuid": bk})
    except Exception as exc:  # noqa: BLE001 — raised after step 5, once the same request can adopt the book
        if pooled_reg is not None or reg_inv is None or not request_uuid:
            _release_claim()
            raise
        unkeyed = exc

    # 4 · grant write on the new book: the requester, or the ONE writer the request names in its place.
    seated = writer if writer is not None else requester
    stack.grant_on_book(cid, seated, tier="writer", content_signer=signer,
                        sudo_signer=None, addr_signer=None)
    audit.append({"step": "grant_on_book", "tier": "writer", "address": seated})

    # 4a · THE CUSTODIAN THAT CREATED THE CHANNEL IS AN ACTANT ON IT — always. The node's push-watcher serves a
    #      channel to the index when the deployment's custodian is an actant on it (every watcher), and — only on
    #      a watcher at or after #1460 (2026-12-12) — also when it is the channel's data custodian. A node still
    #      running the older watcher (one tenant's was the 2026-12-03 script) never told the index about a
    #      book this hand made with only the requester seated: it was anchored on chain, its root answered 404
    #      and the room read it as empty (ch29, 2026-12-21; ch18 and ch21 the same). `provision_book` has always
    #      seated "the creator first"; this tool, which replaced it for operator asks, did not. Idempotent (the
    #      pallet refuses a second add), and done for a pooled channel too (a pooled channel is cleared of every
    #      seat). The custodian already holds the book's key, so this adds write authority, not content access.
    _seat_creator_on_book(stack, cid, configurator=configurator, signer=signer, audit=audit)

    # 4b · a channel taken from the pool: re-check, just before it is registered, that the claimed writer is
    #      STILL the only writer (the custodian, seated just above, is the one other seat) — a racer whose back-off
    #      failed would otherwise keep a writer seat on this book
    if pooled_reg is not None:
        client = stack.mnembook
        writers = list(client.channel_actants(cid))
        stray = [w for w in writers if w not in (seated, configurator)]
        if stray:
            for w in stray:
                client.remove_actant(cid, w, signer=signer)
            audit.append({"step": "pool_stray_writers_removed", "channel_id": cid, "removed": stray})
    # 5 · attach the book to its owning project (reg_inv — falls back to the default inventory); and file a
    #     key-custody record ONLY into a DEDICATED custody inventory (custody_inv), like register_key_custody
    #     which returns None when no custody book is configured (never files custody into the default book).
    custody_ref = None
    if reg_inv is not None:
        # `origin_request` stamps the registration with the fulfilled request's uuid — the dedup key the
        # adoption read (1a) resolves on a re-drive — and `origin_requester` with WHOM it was fulfilled
        # for, the entitlement that re-drive checks (`_entitled_to_adopt`: strict equality on a stamped
        # record, so a member-created book adopts for its member and nobody else). Omitted only when no
        # request_uuid is set (test doubles); on the LIVE path a request_uuid is always set, so
        # `register_book` MUST accept these kwargs — a custodian-loop image vendoring an older
        # `bootstrap.stack` would raise TypeError here AFTER create/mint/grant landed on chain (an orphan
        # book, the #411 F1 shape). Rebuild the toolbox hand and the loop image from the same tree.
        reg_kwargs = ({"origin_request": request_uuid, "origin_requester": requester}
                      if request_uuid else {})
        if ns_ch is not None:
            reg_kwargs.update(namespace_channel=ns_ch, role=_book_role(purpose))
        if name is not None:
            reg_kwargs["name"] = name
        reg = stack.register_book(bk, cid, owning_project, signer=signer, committed_at=now,
                                  purpose=purpose, inventory=reg_inv, **reg_kwargs)
        audit.append({"step": "register_book", "project": owning_project,
                      "kuri": reg[0] if isinstance(reg, tuple) else reg})
        # 5b · a channel taken from the pool: its old copy, still filed under the project that released it,
        #      is RETIRED now that the new active registration has landed. Order matters: had it gone first, a
        #      crash in between would leave the book with no active owner; this way the ledger's dedupe (active
        #      wins) answers correctly at every instant.
        if pooled_reg is not None:
            _retire_pooled_copy(reg_inv, pooled_reg, signer=signer, committed_at=now)
            audit.append({"step": "retire_pooled_copy", "project": pooled_reg.get("project_id")})
    if unkeyed is not None:
        raise RuntimeError(f"the book was made (ch{cid}, {bk}) and registered, but its key was not made or not saved, and nobody was given one; "
                           f"approving the same request again adopts this book and finishes: {unkeyed}") from unkeyed
    if custody_inv is not None:
        custody_ref = stack.register_encryption_key(
            bk, signer=signer, committed_at=now, inventory=custody_inv,
            name=f"enckey-{bk}", stored_on="custodian keyring")
        audit.append({"step": "register_key_custody", "custody_ref": custody_ref})

    # 5c · the NAMESPACE BOOK's records (NS2b): a `children/` entry for this book, and — when it belongs to a
    #      project whose manifest lives in this namespace — the book added to that manifest. After the
    #      registration, so a failure here (it raises) leaves a registered book a re-drive ADOPTS and finishes.
    if ns_ch is not None:
        from physical.app_registry import build_namespace_child  # noqa: PLC0415 — pure, lazy
        role_here = _book_role(purpose)
        try:
            audit.append(_write_namespace_records_seated(
                stack, ns_ledger, ns_ch, signer=signer, audit=audit, committed_at=now, sealed_ok=sealed_namespace_ok,
                request_uuid=request_uuid,
                children=[_named_child(build_namespace_child(cid, bk, role_here, namespace_channel=ns_ch,
                                                project_id=owning_project, purpose=purpose or None,
                                                # a FRESH book is active, said explicitly: never the state of an
                                                # older book on a reused (pooled) channel (review B1 on #1272)
                                                origin_request=request_uuid, lifecycle="active"), name, role_here)],
                add_to_manifest=(None if projectless else
                                 (owning_project, {"channel_id": cid, "book_uuid": bk, "role": role_here,
                                                   **({"purpose": purpose} if purpose else {})}))))
        except NamespaceSeatLeft:
            raise                                  # the seat comes off first: never "safe to approve again"
        except Exception as exc:  # noqa: BLE001 — said plainly: the book EXISTS, so the console must not say "blind-retry"
            raise RuntimeError(f"the book was made (ch{cid}, {bk}) and registered; recording it in namespace "
                               f"ch{ns_ch} failed at step 5c (namespace_records); approving the same request again "
                               f"is safe — it adopts this book and finishes the records: {exc}") from exc

    # 6 · deliver the content key to the requester's verified principal, else DEFER the seal (best-effort;
    #     delivery NEVER blocks the grant — mirrors execute._finish_book_grant).
    delivered = False
    if deliver is not None:
        try:
            delivered = bool(deliver(bk, requester))
        except Exception:  # noqa: BLE001 — best-effort auto; always fall back to the human seal
            delivered = False
    audit.append({"step": "deliver_key", "delivered": delivered})

    result = {"tool": "create_book", "book": {"channel_id": cid, "book_uuid": bk}, "writer": seated,
              "tier": "writer", "custody_ref": custody_ref, "delivered": delivered, "audit": audit,
              "from_pool": pooled_reg is not None}
    if ns_ch is not None:
        result.update(namespace=namespace, namespace_channel=ns_ch, role=_book_role(purpose),
                      project=None if projectless else owning_project)
    # 7 · the DRIVE, when asked: a second writer seat and a second sealed key — after the requester's, so a
    #     drive that cannot be seated never costs the requester their book. Reported, never raised.
    if drive_seat is not None:
        result["drive"] = _seat_drive(stack, cid, bk, drive_seat, signer, deliver)
        audit.append({"step": "seat_drive", **result["drive"]})
    if delivered:
        result["status"] = "delivered"
        result["reason"] = f"created book {bk}; key auto-delivered to verified principal {requester}"
    else:
        # on-chain grant done; the key seal is a HUMAN step — hand the caller a seal descriptor to queue
        # (the loop maps it to its build_seal_task; the console surfaces it as a pending seal).
        result["status"] = "in_progress"
        result["seal"] = {"book_uuid": bk, "channel_id": cid, "tier": "writer",
                          "requester": requester, "custody_ref": custody_ref}
        result["reason"] = f"created book {bk}; on-chain grant done; key delivery deferred — seal needed"
    _say_the_seat(result, audit)
    return result


# ---- create_project (the `new_project` request kind's fulfilment) ------------------------


def _live_create_project() -> Any:
    """Resolve the real `bootstrap.project_flow.create_project` recipe. Lazy import (archivist runtime dep)
    behind an indirection so importing this module stays light AND a test can monkeypatch it to a recorder
    without `bootstrap` on the path — the same seam shape as `_live_join_project`."""
    from bootstrap.project_flow import create_project as _cp  # noqa: PLC0415 — live-only, intentionally lazy

    return _cp


def _live_existing_project_books() -> Any:
    """Resolve `bootstrap.project_flow.existing_project_books` — the ledger read the ADOPT gate shares with
    the recipe (same function, same ledger, so the gate's answer and the recipe's adoption always agree).
    Lazy + monkeypatchable for the same reasons as `_live_create_project`."""
    from bootstrap.project_flow import existing_project_books as _epb  # noqa: PLC0415 — intentionally lazy

    return _epb


_SLUG_RE = re.compile(r"[^a-z0-9]+")
#: What a derived project id must look like (NS2a): a lowercase letter, then 1–62 of `[a-z0-9-]`.
_PROJECT_ID_RE = re.compile(r"[a-z][a-z0-9-]{1,62}")


def derive_project_id(requester: str, display: Optional[str] = None,
                      namespace: Optional[str] = None) -> str:
    """The DETERMINISTIC derived project id used when a `new_project` request names none (`project_id` is
    optional in the request contract — "else the custodian derives one", physical.requests
    `_validate_new_project_params`). NO randomness, so re-deriving for the same inputs always yields the
    same id and the already-exists gate can catch a collision:

      * with a `display`: lowercase it, replace every run of non `[a-z0-9]` with `-`, strip leading/trailing
        `-`, truncate to 32 chars (stripping a trailing `-` again) → `proj-<slug>`;
      * with no usable `display` (absent, or it slugs to empty): `proj-<first-8-of-requester-ss58>`,
        lowercased — the same addr8 shape `join_flow.personal_project_id` uses.

    The `proj-` prefix is unconditional, so a derived id can never collide with an operator's personal
    default project (`op-<addr8>`, join_flow) nor with a reserved SYSTEM_APPS id.

    WITH A `namespace` (NS2a, plan §A.1) the prefix is the namespace path itself, its segments joined with
    `-` — `/team` + `Films` → `team-films`, `/a/b` + `X` → `a-b-x` — the shape N2's migrated projects
    already have. Ids stay chain-wide (`project_uuid` derives from the id), so the namespace in the id is
    what keeps two namespaces' `team` projects apart. The prefix always carries a `-`, so it never collides
    with a reserved SYSTEM_APPS id either."""
    if not requester or not isinstance(requester, str):
        raise ValueError("derive_project_id requires a requester ss58 address")
    slug = _SLUG_RE.sub("-", (display or "").lower()).strip("-")[:32].rstrip("-")
    tail = slug or requester[:8].lower()
    if namespace:
        prefix = "-".join(seg for seg in str(namespace).strip("/").split("/") if seg)
        return f"{prefix}-{tail}"
    return f"proj-{tail}"


def _book_keyed(stack: Any, book_uuid: Optional[str]) -> bool:
    """Does the custodian's keyring hold a content key for `book_uuid`? The same probe
    `project_flow._verify_adopted_book` runs (`key_for` raises KeyError on a per-book ring when unmapped; a
    single-key ring resolves everything to its one key, which is correct — the book IS readable). Gate 4's
    "will the recipe mint anything?" question reduces to this, because an adopted book that is already keyed
    is never re-minted. A missing uuid counts as UNKEYED (fail closed → gate 4 applies)."""
    if not book_uuid:
        return False
    if getattr(stack, "keyring", None) is not None and hasattr(stack, "find_book_key"):
        return stack.find_book_key(book_uuid) is not None      # the saved keyring and the escrow too; raises if unread
    try:
        (stack.keyring.key_for(book_uuid) if getattr(stack, "keyring", None) is not None
         else stack.key_for(book_uuid))
    except KeyError:
        return False
    except Exception:  # noqa: BLE001 — an unprobeable ring must not decide "nothing to persist"
        return False
    return True


def _find_active_project(inventories: Any, project_id: str) -> Optional[dict]:
    """The ACTIVE project record for `project_id` in ANY of the custodian ledgers given, or None. The
    RECORD (not a bool) because gate 3 needs its `owner`: a different requester re-creating a live id
    would fork a SECOND project onto the same id (hard refusal), while the SAME owner re-asking is the
    idempotent re-drive the recipe ADOPTS. Reads `list_projects()` + `project_id_of` (which normalizes
    native `project` and legacy `application` records), exactly as `_project_membership` does."""
    from physical.app_registry import project_id_of  # noqa: PLC0415 — pure, lazy

    for inv in inventories:
        if inv is None:
            continue
        for p in inv.list_projects():
            if project_id_of(p) == project_id and p.get("status", "active") == "active":
                return p
    return None


@tool("create_project")
def create_project(ctx: Any, *, requester: str, configurator: str,
                   project_id: Optional[str] = None, display: Optional[str] = None,
                   role: Optional[str] = None, namespace: Optional[str] = None,
                   codebook_source: Optional[str] = None, template_id: Optional[str] = None,
                   source_book_uuid: Optional[str] = None, source_channel_id: Optional[Any] = None,
                   custodian_default_codebook_source: Optional[str] = None,
                   shared_index_endpoint: Optional[str] = None,
                   shared_media_endpoint: Optional[str] = None,
                   data_book_purpose: str = "data",
                   keyring_path: Optional[str] = None,
                   custody_book_uuid: Optional[str] = None, custody_channel: Optional[Any] = None,
                   inventory_book_uuid: Optional[str] = None, inventory_channel: Optional[Any] = None,
                   committed_at: Optional[str] = None,
                   deliver: Optional[Any] = None, request_uuid: Optional[str] = None) -> dict:
    """Fulfil an approved `new_project` request — CREATE a project for `requester`. This is the documented
    fulfilment named by `physical.requests._validate_new_project_params`; without it the custodian falls
    back to the heavier APPLICATION recipe, defeating the create_app / create_project split. Delegates the
    composition to `bootstrap.project_flow.create_project` against the raw bootstrap Stack (`ctx.stack.raw`),
    signed by the custodian (`ctx.signer`): the `kind="project"` record + a CODE book (per `codebook_source`
    — empty / template / fork) + a DATA book, both registered to the project, `requester` seated writer on
    both. HUMAN-gated by construction (new_project is never auto-approved); the approve-click is the
    authorization, this only executes.

    GATES run BEFORE any chain write (a bad ask must never leave a half-made project or an unrecoverable
    book); a gate failure returns `{status: "routed", reason}` and NEVER raises:
      1. `requester` and `configurator` are both required (no owner-less project);
      2. a `project_id` that collides with a reserved `physical.app_registry.SYSTEM_APPS` id is refused
         unless requester == configurator (the custodian's own system projects) — mirrors create_book;
      3. a project already ACTIVE under that id and owned by a DIFFERENT (or unrecorded) owner is refused
         (re-creating would fork a SECOND project onto the same id) — checked via `list_projects()` +
         `project_id_of`, like `_project_membership`. The SAME owner re-asking is NOT refused: that is the
         at-least-once re-drive this tool must converge on, so it falls through to the recipe, which
         ADOPTS the existing books and provisions only what is missing (`project_flow.create_project`
         adopt-or-complete — the project id is the dedup key: `project_uuid` is uuid5-derived from it,
         one id names one project by design, and an absent id derives deterministically). An AMBIGUOUS
         ledger (two active books of one purpose) is routed for human reconciliation, never guessed at;
      4. NO WAY TO PERSIST THE KEYS is refused: this recipe provisions TWO books, each minting its own
         content key, and a minted key that never hits disk is a LOST BOOK. So unless a `keyring_path` is
         given OR the stack has `keyring_paths` configured (whose auto-persist fires inside `mint_book_key`),
         we refuse UP FRONT rather than minting keys we cannot save. Skipped on a FULL adopt (both books
         already exist — nothing new is minted).

    Then: `project_flow.create_project(...)` (owner=requester, custodian=configurator, signer=ctx.signer) →
    PERSIST the keyring via `stack.save_keyring(keyring_path)` (verify=True, so BOTH books' keys are read
    back off disk before we call it done) → a key-custody record per book, filed ONLY into a DEDICATED
    custody inventory (like create_book; `register_key_custody` never falls back to the default book) → try
    to DELIVER each book's content key to the requester's verified principal via the injected `deliver` seam.

    Delivery is BEST-EFFORT and NEVER unwinds the chain writes: both keys delivered → status `delivered`;
    otherwise the books + seats stand and the seals are DEFERRED — status `in_progress` plus a `seals` list
    (one descriptor per undelivered book, each the same shape as create_book's single `seal`; two books
    means two possible seals, which is the only place this departs from create_book's shape).

    `params`:
      - `requester`      : the operator the project is created for (its owner, writer on both books)[required]
      - `configurator`   : the custodian ss58 (the books' configurator; == the signer's address)   [required]
      - `project_id`     : the project id; ABSENT → derived deterministically by `derive_project_id`
                           (see its docstring: `proj-<slug(display)>`, else `proj-<addr8>`)         [optional]
      - `display`        : human name for the project (also feeds the derived id)                   [optional]
      - `role`           : the requester's REQUESTED role — a `content.whoami.WHOAMI_ROLES` member: owner,
                           editor, committer, code-editor, code-viewer, reviewer, deployer, data-editor,
                           data-viewer. `create_project` seats the owner as a writer on both books itself;
                           the whoami `app_role` entry is `join_flow`'s composition, run here in the same
                           fulfilment (see `role_filed`)                                            [optional]
      - `namespace`      : the parent namespace path the project lives in (NS2a). Resolved BEFORE any
                           write (`_resolve_namespace`: active in the ledger, marked on chain) — one that
                           cannot be honoured refuses the act. The derived id becomes
                           `<namespace>-<name>`; the record carries `namespace_channel`; both books are
                           placed under it on chain and registered with it (`repo` / `volume`). A standing
                           project under a DIFFERENT namespace (or none) is refused, never moved. NS2b:
                           the project's MANIFEST is written into the namespace's own book
                           (`/manifests/<project>.yobj`, its repo, volume + mount path, owner, request) with a
                           `children/` entry per book; a failure raises (the re-drive adopts and writes it), and
                           the governor check (A.4) is recorded in the audit                         [optional]
      - `codebook_source`: empty | template | fork (None → `custodian_default_codebook_source` →
                           "template", resolved by `project_flow.resolve_codebook_source`)          [optional]
      - `template_id`    : the template to fork on the "template" path                              [optional]
      - `source_book_uuid` / `source_channel_id` : the chosen book to fork on the "fork" path        [optional]
      - `custodian_default_codebook_source` : the custodian's configured default (fulfilment-side,
                           NOT operator-suppliable)                                                 [optional]
      - `shared_index_endpoint` / `shared_media_endpoint` / `data_book_purpose` : threaded to the recipe
                           for signature parity (a bare project files no runtime today)             [optional]
      - `keyring_path`   : where to PERSIST the two minted keys; omit ONLY when the stack has
                           `keyring_paths` configured (gate 4 refuses otherwise)                    [optional]
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER — where the project record and BOTH
                           book_registrations are filed — OPENED FROM THESE COORDS. Supply them whenever
                           the stack may not carry inventory coordinates, which is ALWAYS true of the
                           deployed custodian hand: `livestack.build_live_stack` accepts none and
                           `plan.default_config` leaves `inventory_channel_id` None, so its
                           `stack.inventory` addresses NO channel and every write fails ChannelNotFound.
                           Omit only for a local/CLI stack built with them. Naming a book WITHOUT a usable
                           channel is REFUSED, never silently ignored.                            [optional]
      - `custody_book_uuid` / `custody_channel` : the ch3 CUSTODY coords — a DIFFERENT book from the ch1
                           ledger above; conflating the two is what hid the missing ledger coords for so
                           long (the gate reads it,
                           and the key-custody records land there); omitted → the stack's default
                           inventory for the gate, and NO custody records                           [optional]
      - `committed_at`   : ISO timestamp (default now)                                              [optional]
      - `deliver`        : an optional `deliver(book_uuid, requester) -> bool` seam (the live auto
                           key-deliverer); absent → key delivery is deferred to the seal step       [optional]
      - `request_uuid`   : the `new_project` request this fulfils — named in the manifest           [optional]
    """
    from physical.app_registry import SYSTEM_APPS  # noqa: PLC0415 — pure, lazy

    from .reads import open_estate_ledger as _open_estate_ledger  # noqa: PLC0415 — call-time (cycle)

    now = committed_at or _now_iso()
    stack = getattr(ctx.stack, "raw", ctx.stack)
    signer = ctx.signer
    audit: list[dict] = []
    # Two inventories, as in create_book: `custody_inv` is the DEDICATED ch3 custody book (None unless coords
    # are given — key-custody records file ONLY there); `reg_inv` is the gate's ledger. It resolves to the
    # OPENED ch1 book below, which is also handed to the recipe explicitly as `inventory=` — the recipe no
    # longer finds its own ledger via `stack.inventory`. (Gate finding G3 on #405: this sentence used to say
    # it fell back to the stack's default inventory, which is exactly the broken behaviour.)
    custody_inv = _dedicated_custody_inventory(stack, custody_book_uuid=custody_book_uuid,
                                               custody_channel=custody_channel)
    # THE LEDGER. Prefer an inventory OPENED FROM COORDINATES the caller supplies — the pattern
    # `respond_to_request` uses (`_live_request_book`) and the one that actually works from a deployed
    # hand. `stack.inventory` is a fallback for callers whose stack carries inventory coords (local/CLI,
    # and the tests); the deployed hand's does NOT: `livestack.build_live_stack` accepts no inventory
    # coordinates and `plan.default_config` leaves `inventory_channel_id` None, so `stack.inventory`
    # there addresses no channel and every write against it fails ChainError(ChannelNotFound). Observed
    # live on mnembyte, 2026-07-27, on the first real create_project. The selection + its fail-closed
    # gates live in `_open_ledger_from_coords`, shared verbatim with `join_project` (#405 + its 2026-08-05
    # join_project recurrence) so the two tools cannot drift apart again.
    opened_inv, _coord_error = _open_ledger_from_coords(
        stack, inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel)
    if opened_inv is None and not _coord_error:
        # NO PER-CALL COORDS → the ESTATE's configured book, BEFORE the stack default. The deployed hand
        # carries `MNEM_INVENTORY_BOOK_UUID` / `MNEM_INVENTORY_CHANNEL` and its `stack.inventory` does not
        # (channel 0), so without this a console that omits the coords writes the project record into the
        # sentinel and dies with ChannelNotFound — the same #405 shape, one layer down. Same derivation
        # `create_book`'s gate resolves through (`reads.open_estate_ledger`).
        opened_inv, _coord_error = _open_estate_ledger(stack, ctx)
    default_inv = opened_inv if opened_inv is not None else getattr(stack, "inventory", None)
    reg_inv = custody_inv if custody_inv is not None else default_inv

    # 1 · GATES — every refusal happens before the first chain write, and a gate NEVER raises.
    if _coord_error:
        return {"tool": "create_project", "status": "routed", "reason": _coord_error}
    if not requester or not configurator:
        return {"tool": "create_project", "status": "routed",
                "reason": "create_project needs both a requester (the project's owner) and a configurator "
                          "(the custodian) — a project with no owner is not creatable"}
    # Type-check the string inputs HERE rather than letting `derive_project_id` raise: a gate that throws
    # breaks the tool's contract (the caller expects a routed reason it can surface to the operator, not a
    # traceback), and these values arrive from a request payload. (Gate finding on #401.)
    for _name, _val in (("requester", requester), ("configurator", configurator),
                        ("project_id", project_id), ("display", display)):
        if _val is not None and not isinstance(_val, str):
            return {"tool": "create_project", "status": "routed",
                    "reason": f"create_project {_name} must be a string, got {type(_val).__name__}"}
    # …and the one non-string field, for the same reason: `int("not-an-int")` would raise ValueError out
    # of a gate. Harmless today (it fires before any mint) but it is the last member of the same class.
    if source_channel_id is not None:
        try:
            source_channel_id = int(source_channel_id)
        except (TypeError, ValueError):
            return {"tool": "create_project", "status": "routed",
                    "reason": f"create_project source_channel_id must be an integer, "
                              f"got {source_channel_id!r}"}
    # 1b · THE NAMESPACE (NS2a), resolved against the ledger the recipe files into and the chain — reads only,
    #      before the id is derived (the id carries it) and before anything is written. One that cannot be
    #      honoured refuses the whole act: a project made outside the namespace it asked for is the wrong act.
    ns_ch = None
    if namespace is not None:
        ns_ch, ns_error = _resolve_namespace(stack, default_inv, namespace)
        if ns_error:
            return {"tool": "create_project", "status": "routed",
                    "reason": f"{ns_error} — no project was made"}
        audit.append(governor_audit(stack, ns_ch, requester))
    pid = project_id or derive_project_id(requester, display, namespace=namespace)
    derived = not project_id
    # A DERIVED id must still be a well-formed one: a namespace segment may start with a digit (`/1a`) and a deep
    # path can run past the length a project id may have. Refused here, before anything is written.
    if derived and not _PROJECT_ID_RE.fullmatch(pid):
        return {"tool": "create_project", "status": "routed",
                "reason": f"the project id derived from this request ({pid!r}) is not a valid project id "
                          f"(a lowercase letter, then 1–62 of [a-z0-9-]) — name a project_id; nothing was made"}
    if pid in SYSTEM_APPS and requester != configurator:
        return {"tool": "create_project", "status": "routed",
                "reason": f"project {pid!r} is a reserved system project — ask for a different project_id "
                          f"(or join it with join_project)"}
    # the gate reads BOTH distinct ledgers: the one the caller pointed us at AND the default inventory the
    # recipe actually files the project record into.
    ledgers = [reg_inv] + ([default_inv] if default_inv is not reg_inv else [])
    for _inv in ledgers:
        _as_anchored(_inv)
    existing_project = _find_active_project(ledgers, pid)
    # what the RECIPE itself will read — its adopt/refuse verdicts key on default_inv alone, so the
    # pre-gates below must probe the SAME ledger or the recipe's own refusal (a raise) escapes this tool.
    recipe_project = _find_active_project([default_inv], pid)
    try:
        # the SAME read the recipe's adoption runs (same function, same ledger) — UNCONDITIONAL, so an
        # AMBIGUOUS ledger (two active books of one purpose) is a routed reason, never a raise, even when
        # the project RECORD is gone and only the registrations survive (gate finding on this change's
        # review: the pre-gate used to run only when the record was found, which is exactly the window
        # where the recipe would have raised uncaught).
        existing_books = _live_existing_project_books()(
            default_inv, pid, purposes=("code", data_book_purpose))
    except ValueError as e:
        return {"tool": "create_project", "status": "routed", "reason": str(e)}
    has_books = any(existing_books.get(p) for p in ("code", data_book_purpose))
    if ns_ch is not None:
        # the recipe refuses (raises) an adopted book under another parent; pre-gate the SAME chain read into a
        # routed reason, as for every other recipe refusal here.
        for _label in ("code", data_book_purpose):
            _reg = existing_books.get(_label)
            if not _reg:
                continue
            try:
                _parent = stack.mnembook.channel_parent(int(_reg["channel_id"]))
            except Exception as exc:  # noqa: BLE001 — an unreadable parent is a refusal, never "at the root"
                return {"tool": "create_project", "status": "routed",
                        "reason": f"could not read where the existing {_label} book of {pid!r} sits on chain "
                                  f"({exc!r}) — nothing was made"}
            if _parent not in (None, ns_ch):
                return {"tool": "create_project", "status": "routed",
                        "reason": f"the existing {_label} book of {pid!r} (ch{_reg['channel_id']}) sits under "
                                  f"ch{_parent} on chain, not under {namespace} (ch{ns_ch}) — look before "
                                  f"moving it; nothing was made"}
    if existing_project is not None:
        # An active project already holds this id. Whose ask this is decides everything:
        #   * a DIFFERENT owner (or a legacy record with none) → the original hard refusal — creating
        #     again would fork a second project onto the same id, and adopting would hand this requester
        #     someone else's books;
        #   * the SAME owner → the idempotent re-drive this tool must CONVERGE on (an at-least-once Cloud
        #     Tasks re-run whose first drive's outcome record was lost, or a mid-recipe crash that filed
        #     the record but not every book): fall through to the recipe, which ADOPTS what exists and
        #     provisions only what is missing (`project_flow.create_project`, adopt-or-complete). This is
        #     what makes the CALLER's coords record an optimisation, not a correctness dependency.
        owner = existing_project.get("owner")
        if not owner or owner != requester:
            whose = f"owned by {owner}" if owner else "with no recorded owner"
            return {"tool": "create_project", "status": "routed",
                    "reason": f"project {pid!r} already exists and is active ({whose}) — creating it again "
                              f"would fork a second project onto the same id; join it (join_project) or "
                              f"pick another id"}
        # the SAME owner re-asking under a namespace the standing record is not in: adopting would move the
        # project by side effect. Moving is `set_project_namespace` / `place_in_namespace`, by hand.
        if ns_ch is not None and existing_project.get("namespace_channel") != ns_ch:
            return {"tool": "create_project", "status": "routed",
                    "reason": f"project {pid!r} already exists under namespace channel "
                              f"{existing_project.get('namespace_channel')!r}, not {namespace} (ch{ns_ch}) — "
                              f"moving a project is set_project_namespace / place_in_namespace, by hand; "
                              f"nothing was made"}
    if has_books and recipe_project is None:
        # registrations survive but the project RECORD (the thing ownership is verified against) does not —
        # an inconsistent ledger. Proceeding would file a fresh record for THIS requester and adopt books
        # that may be someone else's (gate finding: the ownership gate is otherwise bypassed here). The
        # recipe refuses this too (a raise); route it with the same message instead.
        return {"tool": "create_project", "status": "routed",
                "reason": f"project {pid!r} has active book registrations but no active project record in "
                          f"the ledger the recipe files into — an inconsistent ledger (no owner to verify "
                          f"an adoption against); reconcile it before re-running create_project"}
    # gate 4 (nowhere to persist keys) — skipped only when the recipe will mint NOTHING. A full adopt (both
    # books already registered) normally mints nothing; but it can still REPAIR-mint the key of an adopted
    # book that is unkeyed AND contentless (`project_flow._verify_adopted_book` → the recipe's `re_minted`).
    # With no keyring_path and no `stack.keyring_paths`, `mint_book_key` is IN-MEMORY ONLY and that key is
    # LOST the moment the process exits — a minted key with no home, and if `deliver` then succeeds the
    # requester seals content under a key the custodian never retained, which is the exact state
    # `_verify_adopted_book` refuses forever afterwards. So the skip is conditioned on the adopted books
    # ALREADY BEING KEYED, probed the same way the recipe probes (`_book_keyed`). (Gate finding M1 on #411.)
    full_adopt = recipe_project is not None and all(
        existing_books.get(p) for p in ("code", data_book_purpose))
    try:
        mints_nothing = full_adopt and all(
            _book_keyed(stack, (existing_books.get(p) or {}).get("book_uuid"))
            for p in ("code", data_book_purpose))
    except Exception as exc:  # noqa: BLE001 — unread is never "it has no key"
        return {"tool": "create_project", "status": "routed",
                "reason": f"whether this project's books have a key could not be read ({type(exc).__name__}: {exc}), so "
                          "nothing was made. Ask again with the same project id"}
    if not mints_nothing and not keyring_path and not getattr(stack, "keyring_paths", ()):
        return {"tool": "create_project", "status": "routed",
                "reason": "create_project mints a content key for BOTH the code and the data book and has "
                          "nowhere to persist them — pass a keyring_path (or configure the stack's "
                          "keyring_paths); a minted key that never hits disk is a lost book"}
    if full_adopt and not mints_nothing:
        audit.append({"step": "adopt_repair_mint_expected",
                      "note": "a fully-adopted project holds an unkeyed book — the recipe will re-mint its "
                              "key, which gate 4 has confirmed there is somewhere to persist"})

    # A NAMESPACE this hand may not write in is refused HERE, not at step 3b: found there, both books are made and
    # registered, and the namespace lists neither.
    if ns_ch is not None:
        try:
            refused = _namespace_act_refusal(stack.mnembook, default_inv, ns_ch, _signer_address(signer))
        except Exception as exc:  # noqa: BLE001 — a gate never raises; unread is never "allowed"
            refused = f"could not read who may write in {namespace} (ch{ns_ch}) ({type(exc).__name__}: {exc})"
        if refused:
            return {"tool": "create_project", "status": "routed", "reason": f"{refused} — nothing was made"}

    # 2 · the composition: project record (kind="project") + code book (per codebook_source) + data book,
    #     both registered to the project, requester seated writer on both.
    #
    #     PERSIST ON FAILURE TOO, not only on success. The recipe provisions the code book FIRST — minting
    #     and sealing under its key — and only then the data book. If ANYTHING after that first mint raises
    #     (the code book's seats, the fork anchor, the data book's own `provision_book`), the code book is
    #     ALREADY on chain with content sealed under a key that exists only in memory. Letting the exception
    #     escape before the save loses that key: a book on chain nobody can ever read — exactly the incident
    #     gate 4 above exists to prevent, arriving by the back door. In `keyring_path` mode (which gate 4
    #     permits and every happy path uses) `mint_book_key`'s auto-persist is a no-op, so this guard is the
    #     ONLY thing standing between a mid-recipe failure and a lost book. BaseException, not Exception: a
    #     Ctrl-C or SystemExit mid-provision loses it just as permanently. (Gate finding on #401.)
    try:
        summary = _live_create_project()(
            stack, project_id=pid, owner=requester, custodian=configurator, signer=signer, committed_at=now,
            codebook_source=codebook_source, template_id=template_id,
            source_book_uuid=source_book_uuid,
            source_channel_id=source_channel_id,   # already coerced/validated in gate 1
            custodian_default_codebook_source=custodian_default_codebook_source,
            shared_index_endpoint=shared_index_endpoint, shared_media_endpoint=shared_media_endpoint,
            data_book_purpose=data_book_purpose,
            # the recipe files the project record + registrations HERE, not into stack.inventory
            inventory=default_inv,
            **({"namespace_channel": ns_ch} if ns_ch is not None else {}))
    except BaseException as exc:
        if keyring_path:
            try:
                stack.save_keyring(keyring_path)
            except Exception:   # noqa: BLE001 — a failing save must never MASK the original error, which
                pass            #                is the one telling the operator what actually broke
        from bootstrap.making import MakingRefused  # noqa: PLC0415 — live-only, lazy
        if isinstance(exc, MakingRefused):          # an earlier try's channel is in the way: a person reads why
            return _not_made("create_project", exc, audit)
        raise
    code_book = dict(summary.get("code_book") or {})
    data_book = dict(summary.get("data_book") or {})
    adopted = list(summary.get("adopted") or [])
    audit.append({"step": "create_project", "project_id": summary.get("project_id", pid),
                  "codebook_source": summary.get("codebook_source"), "adopted": adopted,
                  "re_minted": list(summary.get("re_minted") or []),
                  "code_book": code_book.get("book_uuid"), "data_book": data_book.get("book_uuid")})

    # 3 · PERSIST THE KEYRING. `provision_book` minted a fresh per-book key for EACH of the two books; those
    #     bytes live only in memory until they are written. `save_keyring(..., verify=True)` writes and then
    #     RELOADS the file, confirming every book's key (both of these) survived the round trip — the check a
    #     bare `keyring.save()` does not do. Skipped only when the stack auto-persisted inside mint_book_key,
    #     or when a FULL adopt minted nothing (gate 4 was skipped, so there may be no path at all).
    if keyring_path:
        stack.save_keyring(keyring_path)
        audit.append({"step": "save_keyring", "path": keyring_path,
                      "books": [code_book.get("book_uuid"), data_book.get("book_uuid")]})
    elif getattr(stack, "keyring_paths", ()):
        audit.append({"step": "save_keyring", "path": None,
                      "note": "stack.keyring_paths auto-persisted inside mint_book_key"})
    else:
        # TELL THE TRUTH. This branch used to log "full adopt — no new keys minted, nothing to persist"
        # unconditionally, which is a LIE whenever the recipe repair-minted (`re_minted`) with no path: that
        # key exists only in memory and is lost on exit. Gate 4's `mints_nothing` now refuses that case up
        # front, so the second note should be unreachable — say so loudly if it ever is not, rather than
        # recording a clean audit over a key-custody hole. (Gate finding M1 on #411.)
        re_minted_now = list(summary.get("re_minted") or [])
        if not re_minted_now:
            audit.append({"step": "save_keyring", "path": None,
                          "note": "full adopt — no new keys minted, nothing to persist"})
        else:
            audit.append({"step": "save_keyring", "path": None, "unpersisted": re_minted_now,
                          "note": f"KEY CUSTODY HOLE: the recipe re-minted {re_minted_now} but there is no "
                                  f"keyring_path and no stack.keyring_paths — those keys were NOT persisted "
                                  f"and are lost when this process exits; recover/re-run with a keyring_path"})

    # 3b · THE MANIFEST (NS2b, plan D1 / §A.1 step 4): the project as its namespace's book records it —
    #      `/manifests/<project>.yobj` naming the repo, the volume and its mount path, the owner and the request
    #      — and a `children/` entry for each book. AFTER the keyring is persisted, so a failure here (it raises)
    #      never costs a key; the re-drive adopts both books (the recipe's adopt-or-complete) and writes it.
    if ns_ch is not None:
        from physical.app_registry import build_manifest, build_namespace_child  # noqa: PLC0415 — pure, lazy
        _pid_now = summary.get("project_id", pid)
        _books = []
        for _label, _b, _role in (("code", code_book, "repo"), (data_book_purpose, data_book, "volume")):
            if _b.get("book_uuid") and _b.get("channel_id") is not None:
                _books.append({"channel_id": int(_b["channel_id"]), "book_uuid": _b["book_uuid"], "role": _role,
                               "purpose": _label,
                               **({"mount": _mount_of(namespace, _pid_now)} if _role == "volume" else {})})
        manifest = build_manifest(_pid_now, display or _pid_now, namespace=namespace, namespace_channel=ns_ch,
                                  books=_books, owner=requester, origin_request=request_uuid, created_at=now)
        children = [build_namespace_child(b["channel_id"], b["book_uuid"], b["role"], namespace_channel=ns_ch,
                                          project_id=_pid_now, purpose=b["purpose"], origin_request=request_uuid)
                    for b in _books]
        try:
            audit.append(_write_on_namespace(
                stack, default_inv, ns_ch,
                lambda: _write_namespace_records(
                    stack, default_inv, ns_ch, signer=signer, committed_at=now, children=children,
                    manifest=_kept_manifest(_namespace_book_of(stack, default_inv, ns_ch)[0], manifest)),
                signer=signer, audit=audit, committed_at=now))
        except NamespaceSeatLeft as exc:           # said with what stands; the next call takes the seat off
            raise NamespaceSeatLeft(f"{exc}. Project {_pid_now} and its books {[b['channel_id'] for b in _books]} were "
                                    f"made; ask again with the same project id to finish it") from exc
        except Exception as exc:  # noqa: BLE001 — said plainly: the project EXISTS
            raise RuntimeError(f"project {_pid_now} and its books {[b['channel_id'] for b in _books]} were made and "
                               f"registered; recording them in namespace ch{ns_ch} failed; asking again with the same "
                               f"project id is safe — it keeps these books and finishes the records: {exc}") from exc

    # 4 · a key-custody record per book — ONLY into a DEDICATED custody inventory (create_book does the same;
    #     live.register_key_custody returns None rather than filing custody into the default book).
    custody_refs: dict = {}
    if custody_inv is not None:
        for label, bk in (("code", code_book.get("book_uuid")), ("data", data_book.get("book_uuid"))):
            if not bk:
                continue
            ref = stack.register_encryption_key(bk, signer=signer, committed_at=now, inventory=custody_inv,
                                                name=f"enckey-{bk}", stored_on="custodian keyring")
            custody_refs[label] = ref
            audit.append({"step": "register_key_custody", "book": label, "custody_ref": ref})

    # 5 · deliver each book's content key to the requester's verified principal, else DEFER that book's seal.
    #     Best-effort: a delivery failure NEVER unwinds the project or its books (mirrors create_book).
    delivered: dict = {}
    seals: list[dict] = []
    for label, book in (("code", code_book), ("data", data_book)):
        bk = book.get("book_uuid")
        if not bk:
            continue
        ok = False
        if deliver is not None:
            try:
                ok = bool(deliver(bk, requester))
            except Exception:  # noqa: BLE001 — best-effort auto; always fall back to the human seal
                ok = False
        delivered[label] = ok
        audit.append({"step": "deliver_key", "book": label, "delivered": ok})
        if not ok:
            seals.append({"book_uuid": bk, "channel_id": book.get("channel_id"), "tier": "writer",
                          "purpose": label, "requester": requester,
                          "custody_ref": custody_refs.get(label)})

    result = {"tool": "create_project", "project_id": summary.get("project_id", pid),
              "project_uuid": summary.get("project_uuid"), "derived_project_id": derived,
              "display": display, "role": role, "role_filed": False,
              "codebook_source": summary.get("codebook_source"), "forked_from": summary.get("forked_from"),
              "code_book": code_book, "data_book": data_book, "adopted": adopted,
              "custody_refs": custody_refs, "delivered": delivered, "audit": audit}
    if ns_ch is not None:
        result.update(namespace=namespace, namespace_channel=ns_ch)
    source_note = summary.get("codebook_source_note")
    if source_note:
        result["codebook_source_note"] = source_note
    # `reason` is what the console operator (and, via the closed request leaf, the requester) READS — an
    # idempotent re-drive must SAY it adopted rather than claim a creation that did not happen this run.
    if len(adopted) == 2:
        head = (f"project {result['project_id']} already existed for this requester — adopted its code + "
                f"data books (idempotent re-run; nothing new was provisioned)")
    elif adopted:
        head = (f"project {result['project_id']} already existed for this requester — adopted its "
                f"{adopted[0]} book and provisioned the missing one")
    else:
        head = f"created project {result['project_id']} with its code + data books"
    if source_note and "code" in adopted:
        head += f"; {source_note}"
    if seals:
        # the project + books + seats stand; the outstanding key seals are a HUMAN step — hand the caller a
        # descriptor per undelivered book (the loop maps each to its build_seal_task).
        result["status"] = "in_progress"
        result["seals"] = seals
        result["reason"] = f"{head}; key delivery deferred for {[s['purpose'] for s in seals]} — seal needed"
    else:
        result["status"] = "delivered"
        result["reason"] = (f"{head}; code + data book keys auto-delivered "
                            f"to verified principal {requester}")
    # THE ROLE IS FILED HERE, IN THE SAME FULFILMENT. The recipe seats the requester writer on both books
    # but records no whoami role; that is `join_flow`'s composition — so it runs next, against the SAME
    # ledger this tool just wrote the project into, and the operator's whoami names the project with the
    # role they asked for the moment the project exists. Before this the reply said "follow up with
    # join_project": a new project appeared on the operator's page as two books under "project not
    # recorded" and a second governance ask was needed to say what the first one already meant.
    #
    # THE PROJECT STANDS EITHER WAY. A role that will not file (join_flow refuses with ValueError; a chain
    # fault) is reported — `role_filed: False` and the reason names it — never raised, because the books
    # and keys are already delivered and a traceback here would read as a project that was not made.
    if role:
        try:
            principal_book, principal_channel = _resolve_operator_principal(stack, requester)
            jp = _live_join_project()
            joined = jp(stack, operator=requester, custodian=configurator, signer=ctx.signer,
                        committed_at=committed_at or _now_iso(),
                        operator_principal_book=principal_book, operator_principal_channel=principal_channel,
                        project_id=result["project_id"], role=role, inventory=reg_inv,
                        # the same per-channel configurator resolution `join_project` makes. These books
                        # were just minted by THIS hand, so it resolves to `ctx.signer` — it is threaded so
                        # the two call sites cannot drift, not because this path is known to need it.
                        seat_signer_for=lambda ch: _configurator_signer(ctx, stack.mnembook, int(ch)))
            result["role_filed"] = True
            result["joined"] = joined
            result["reason"] += (f"; role {role!r} recorded on the operator's whoami for project "
                                 f"{result['project_id']}")
        except Exception as exc:  # noqa: BLE001 — the project stands; the role is what did not file
            result["role_filed"] = False
            result["role_error"] = f"{type(exc).__name__}: {exc}"
            result["reason"] += (f"; requested role {role!r} was NOT filed ({type(exc).__name__}: {exc}) — "
                                 f"follow up with join_project to record it on the operator's whoami")
    return result


# ---- set_project_owner (the custodian repair for a project record with a BLANK owner) ----------------

# The CLOSED param shape of the tool — an unrecognised key is refused rather than swallowed by `**params`,
# for `link_domain`'s reason: every knob here changes WHICH record is rewritten and to WHOM, so a caller
# who misspells `project_id` as `project` must be told, not silently asked a different question.
SET_PROJECT_OWNER_PARAMS = frozenset({"project_id", "project_uuid", "owner",
                                      "inventory_book_uuid", "inventory_channel"})


def _raw_project_record(inv: Any, project_id: str) -> tuple:
    """The project's record AS STORED — `(record, "project"|"application")`, or `(None, None)`.

    Deliberately NOT `list_projects()`: that reader NORMALIZES legacy `application` records (synthesizing
    `project_id`/`project_uuid` onto a copy, `app_registry.normalize_project`), and re-filing a normalized
    copy would file fields the record never had — the opposite of "preserves every other field verbatim",
    and rejected outright by a strict book-local type. So the native folder is read with
    `include_legacy=False` and the legacy folder through `list_applications()`, each yielding its own raw
    record, and the second element names the writer that must file it BACK into the folder it came from.
    Filing a legacy record through `file_project` would fork a SECOND record under the other uuid seed and
    leave the ownerless original standing — two answers to "who owns this project", which is worse than the
    zero we started with. A native `project` wins, matching `list_projects`' own precedence."""
    from physical.app_registry import project_id_of  # noqa: PLC0415 — pure, lazy

    for p in inv.list_projects(include_legacy=False):
        if project_id_of(p) == project_id:
            return p, "project"
    for a in inv.list_applications():
        if project_id_of(a) == project_id:
            return a, "application"
    return None, None


@tool("set_project_owner")
def set_project_owner(ctx: Any, **params: Any) -> dict:
    """FILL the absent `owner` on a project record in the custodian's ledger — the repair
    `_membership_refusal` names, and the only exit from the `PROJECT_OWNERLESS` state.

    A project registered before `create_project` began stamping `owner` has no owner field, and
    `_project_membership` (the gate every `create_book` passes through) can then never answer
    `PROJECT_OWNED` for it. Since the gate began honouring membership (2026-08-31) there IS an operator-side
    way through — an active book-creating `app_role`, granted via `join_project` — but the RECORD stays
    unfinished either way: ownership-gated acts keep refusing until the custodian fills the blank, and that
    repair is this tool's, on the record.

    **IT FILLS A BLANK; IT NEVER OVERWRITES ONE.** A record that already names an owner is REFUSED — even
    when the ask names that same owner. Filling an absent field completes a record that was never finished;
    changing a present one TRANSFERS a project, together with every book filed under it and every future
    `create_book` gate decision, away from the principal who holds it. Those are different acts with
    different authority, and only one of them is a repair. Allowing the same-value case would make the
    difference between them depend on what the record happens to say at the moment the tool runs — so the
    guard would be one stale read away from being a takeover path, and the tool's docstring would no longer
    describe what the tool can do. A genuine transfer needs its own tool, with its own refusals, and the
    current owner's consent recorded somewhere this one never looks. The refusal names the standing owner,
    so a custodian who ran this because the gate refused can see at once that ownership is not the problem.

    Everything else on the record is preserved VERBATIM: the repaired yObj is the stored record plus one
    key, re-filed through the writer it came from (`file_project` for a native `project`, `file_application`
    for a legacy one), whose uuid is deterministic on the project id — so the write SUPERSEDES the record in
    place rather than adding a second one.

    `params` (closed — an unrecognised key is a ValueError, and `committed_at` is refused from the ask by
    `_refuse_hand_stamped` and stamped from the clock):
      - `project_id` / `project_uuid`               : which project. EXACTLY ONE QUESTION, resolved by the
                              shared `reads._project_scope`: neither supplied, an empty one, an id that
                              names no registered project, or two keys naming DIFFERENT projects are all
                              routed refusals — never a repair applied to whichever record happened to
                              match                                                                  [one required]
      - `owner`             : the ss58 to record as the project's owner. Non-empty, whitespace-free  [required]
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER to repair. Supply BOTH whenever the
                              stack may not carry inventory coords — ALWAYS true of the deployed custodian
                              hand, whose `stack.inventory` addresses channel 0 (#405). Resolved through
                              `reads._ledger`, so half-given coords and the channel-0 sentinel are refusals
                              rather than a write aimed at the wrong book                             [optional]

    Emits `{"tool", "status": "repaired", "project_id", "owner", "record", "kuri", "path", "committed_at",
            "ledger"}`; every refusal is either a `{status: "routed", reason}` (a question about the world:
    no such project, already owned) or a ValueError (a malformed ask).
    """
    # `reads` imports THIS module for `_open_ledger_from_coords`, so its helpers are resolved at CALL time —
    # by then `reads` has been imported by the registry and the cycle cannot bite. They are IMPORTED rather
    # than restated because the ledger-selection and project-resolution rules are the reads module's, and a
    # second copy of the channel-0 guard is a copy that will not be there when it is next hardened.
    from .reads import _UNSET, _ledger, _project_scope, _routed  # noqa: PLC0415

    _refuse_hand_stamped("set_project_owner", params)
    extra = set(params) - SET_PROJECT_OWNER_PARAMS
    if extra:
        raise ValueError(f"set_project_owner does not accept {sorted(extra, key=repr)} "
                         f"(allowed: {sorted(SET_PROJECT_OWNER_PARAMS)})")
    owner = params.get("owner")
    if not isinstance(owner, str) or not owner or owner.strip() != owner or _WHITESPACE_RE.search(owner):
        raise ValueError(
            f"set_project_owner needs `owner` — the ss58 address to record as the project's owner, as a "
            f"non-empty string with no whitespace; got {owner!r}. This is a SHAPE check, not a checksum: "
            f"the value is written into the field the membership gate compares a requester against, so an "
            f"address with a stray newline or a padding space would file a project nobody can ever match, "
            f"which is the very state this tool exists to repair.")

    _stack, inv, routed, ledger_stamp = _ledger(ctx, "set_project_owner",
                                                inventory_book_uuid=params.get("inventory_book_uuid"),
                                                inventory_channel=params.get("inventory_channel"))
    if routed:
        return routed
    pid, routed = _project_scope("set_project_owner", inv, project_uuid=params.get("project_uuid", _UNSET),
                                 project_id=params.get("project_id", _UNSET), scope="project")
    if routed:
        return routed

    record, folder = _raw_project_record(inv, pid)
    if record is None:
        # `_project_scope` resolved the id against `list_projects()`, which reads both folders — so getting
        # here means the raw read disagrees with the normalized one. Refuse rather than build a record from
        # the normalized copy: a repair that INVENTS the record it repairs is not a repair.
        return _routed("set_project_owner",
                       f"project {pid!r} resolves in this ledger's registry but no stored record could be "
                       f"read back for it — refusing to write an owner onto a record this tool would have "
                       f"to invent; reconcile the ledger first")
    existing = record.get("owner")
    if existing:
        return _routed("set_project_owner",
                       f"project {pid!r} already names an owner ({existing}) — this tool FILLS a blank "
                       f"owner, it does not change one, because changing one transfers the project and "
                       f"every book filed under it. Refused even when the ask names the same address. If "
                       f"the membership gate is refusing a requester, this is not why")

    now = _now_iso()
    signer = getattr(ctx, "signer", None)
    repaired = dict(record)
    repaired["owner"] = owner
    write = inv.file_project if folder == "project" else inv.file_application
    filed = write(repaired, signer=signer, committed_at=now)
    kuri, path = filed if isinstance(filed, tuple) else (filed, None)
    return {"tool": "set_project_owner", "status": "repaired", "project_id": pid, "owner": owner,
            "record": folder, "kuri": kuri, "path": path, "committed_at": now,
            "ledger": ledger_stamp}


# ---- connect_book (the on-chain grant an operator files with coordinates they were shared) ------------


def _live_connect_book() -> tuple:
    """Resolve `physical.connect_book`'s fulfilment surface — `(fulfil_connect_book, CONNECT_APPROVED_STATUS)`.
    Lazy + behind an indirection like every other archivist reach in this module, so a test can
    monkeypatch it."""
    from physical.connect_book import (  # noqa: PLC0415 — live-only, intentionally lazy
        CONNECT_APPROVED_STATUS,
        fulfil_connect_book,
    )

    return fulfil_connect_book, CONNECT_APPROVED_STATUS


# The ONLY live statuses a request may be fulfilled from — an ALLOWLIST, not a terminal blocklist. A
# blocklist answers "is this one of the four bad values", which is False for `None`, for a dict, and for any
# status added to the vocabulary later; an allowlist answers "is this one of the two I understand", and a
# value nobody anticipated is refused rather than waved through onto a chain grant. `in_progress` is
# included so a re-drive of an attempt that crashed mid-flight can still complete.
FULFILLABLE_STATUSES = ("pending", "in_progress")
CONNECT_FULFILLABLE_STATUSES = FULFILLABLE_STATUSES   # the original name, kept for existing callers

# What an ask SAYS. Everything else on a request leaf (status, answer, result, relay, labels) is the authority's own
# record of it and moves while it stays the same ask. The same fields as the console's `ask` digest (mnem-cloud
# `request_projection.ASK_FIELDS`). The uuid is the leaf's own, never the console's `<book>_<ask>` for an operator's own
# request book: that one is not the leaf's name, so the console posts the leaf as filed.
ASK_FIELDS = ("uuid", "kind", "created_at", "requester", "target", "amount", "params", "in_reply_to")


def _ask_differs(posted: dict, live: dict) -> list:
    """The `ASK_FIELDS` that `live` does not say as `posted` does. Compared as JSON, where `true` is not `1`. A field that
    is absent is one that asks for nothing, the same as null or empty (a re-file at a new status drops an empty one); it
    is never "not checked", or an ask filed again WITH an amount would pass for the one without."""
    def said(y: dict, field: str) -> str:
        value = y.get(field)
        return json.dumps(None if value in ("", {}) else value, sort_keys=True, default=str)
    return [f for f in ASK_FIELDS if said(posted, f) != said(live, f)]


def read_live_leaf(ctx: Any, *, tool: str, request: Any, request_book: Any, request_channel: Any,
                   kind: str, needs_book_because: str, wrong_kind_because: str, book: Any = None) -> tuple:
    """THE PROLOGUE EVERY GOVERNED FULFILMENT SHARES — returns `(stack, book, live, error)`, where `error`
    is a routed-refusal reason and everything before it is None when it is set.

    Address the leaf from the posted copy (uuid + created_at), open the request book, RE-READ the leaf,
    and gate on what is actually there: the kind (`kind` is one kind, or a tuple of the kinds one fulfilment
    serves — `grant_book` answers both `grant_read` and `grant_write`, reading WHICH from the live leaf), the
    live status against `FULFILLABLE_STATUSES`, and that it still asks for what was posted (below).

    **THE COPY IS NOT TRUSTED, AND THAT IS THE WHOLE POINT.** A governance decision travels as a yObj through
    a console, a Datastore record and a Cloud Task, and by the time it arrives the leaf may have been
    REJECTED. Gating on the copy gates on the status at approve-time, so a decline recorded after the click
    is invisible: the tool acts anyway and then overwrites the rejection with `done` — doing exactly what a
    human refused, and leaving a record saying they approved it.

    **AND THE LEAF MUST STILL BE THE ASK THAT WAS POSTED.** Its requester can withdraw a request and file another under
    the same uuid and day: another book, write instead of read. The approval was of the posted one, so a leaf that differs
    from it in any of `ASK_FIELDS` is routed and nothing is written. The act itself still reads only the live leaf, so a
    forged copy gains nothing: it is refused. The caller therefore posts the WHOLE request as it read it (the console and
    the autoapprover both do); a copy that leaves out a field the leaf has is refused.

    WHAT THIS DOES NOT COVER: a leaf swapped AFTER this read. The act is still the approved one, but the tool's status
    writes check the leaf's status only (`expect_status`), so they would mark the swapped-in ask as the one fulfilled.

    IT IS ONE FUNCTION BECAUSE IT IS ONE RULE. `connect_book` wrote this sequence first and the next two
    governed fulfilments (`retire_domain`, `issue_email_address`) needed it verbatim; three copies of a
    trust boundary is three places for one of them to be relaxed, and the relaxation would not look like a
    bug in any of them. Only the two clauses that say WHY this particular tool needs the book, and what this
    particular tool does instead of the kind it was handed, are the caller's — because a generic version of
    those sentences tells an operator nothing."""

    def routed(reason: str) -> tuple:
        return None, None, None, reason

    if not isinstance(request, dict):
        return routed(f"{tool} needs the request yObj naming the leaf to fulfil, "
                      f"got {type(request).__name__}")
    uuid, created_at = request.get("uuid"), request.get("created_at")
    if not isinstance(uuid, str) or not uuid:
        return routed(f"{tool} needs the request's uuid to address its leaf")
    if not isinstance(created_at, str) or len(created_at) < 10:
        return routed(f"{tool} needs the request's created_at to address its date shard, "
                      f"got {created_at!r}")
    if not request_book:
        return routed(f"{tool} needs the request_book holding the leaf — {needs_book_because}")
    channel, coord_error = _close_coords(request_book, request_channel, tool=tool)
    if coord_error or channel is None:
        return routed(coord_error or f"{tool} needs the request_channel alongside request_book")

    stack = getattr(ctx.stack, "raw", ctx.stack)
    try:
        # `book`: a caller that already holds the request book open as ITS one writer (the autoapprover's processor)
        # passes it, so this fulfilment's status writes go through that same object, never a second writer over the
        # same book in one process. Left alone, its re-read would see the PROCESSOR'S CYCLE SNAPSHOT (refreshed at
        # the top of the tick), so a custodian decision anchored mid-cycle would be invisible here. So it is
        # refreshed to the live anchored root first (`refresh()` reloads only when the chain root moved), and the
        # gate reads THAT. What the request book's anchor does NOT cover: `file_request` pins its CAS base, but on a
        # mismatch it rebases and re-files the SAME status it built, so a decision anchored in the short window
        # between this re-read and our status write would be overwritten, not refused. That window is the same for
        # every fulfilment the loop runs; this refresh keeps it to one tool call rather than a whole tick.
        if book is None:
            book = _live_request_book(stack, request_book, channel)
        elif str(getattr(book, "book_uuid", request_book)) != str(request_book):
            return routed(f"{tool} was handed an open request book that is not request_book={request_book!r} — "
                          f"nothing was written")
        else:
            refresh = getattr(book, "refresh", None)
            if callable(refresh):
                refresh()
        live = book.get_request(uuid, created_at=created_at)
    except Exception as exc:  # noqa: BLE001 — a read fault is routed, never a traceback out of a tool
        return routed(f"could not read request {uuid!r} from request_book={request_book!r} "
                      f"channel={channel!r} ({type(exc).__name__}: {exc}) — nothing was written")
    if live is None:
        return routed(f"no request {uuid!r} at created_at={created_at!r} in the request book — refusing to "
                      f"act on a leaf that is not there")
    kinds = kind if isinstance(kind, tuple) else (kind,)
    if live.get("kind") not in kinds:
        wanted = f"`{kind}`" if not isinstance(kind, tuple) else "one of " + ", ".join(f"`{k}`" for k in kinds)
        return routed(f"request {uuid!r} is a {live.get('kind')!r} ask on the live leaf, not {wanted} "
                      f"— {wrong_kind_because}")
    live_status = live.get("status")
    if live_status not in FULFILLABLE_STATUSES:
        return routed(f"request {uuid!r} is {live_status!r} on the LIVE leaf, not one of "
                      f"{list(FULFILLABLE_STATUSES)} — a settled governance record is never "
                      f"re-fulfilled, and fulfilling a rejected one would grant access a human explicitly "
                      f"declined and then overwrite the decline with a success")
    differs = _ask_differs(request, live)
    if differs:
        return routed(f"the request in the book no longer says what was approved ({', '.join(differs)} differ from the "
                      f"request {tool} was given) — nothing was written; read it again and approve it if it is still "
                      f"wanted. A caller must post the whole request as it read it")
    return stack, book, live, None


def _named_books(deployment: Any) -> dict:
    """The shared request book's channel and ch1's, as the caller's `deployment` block names them, for `_never_granted`. An
    ask filed in an operator's OWN request book names that book, so without these its approval is refused."""
    dep = deployment if isinstance(deployment, dict) else {}
    return {"shared_channel": dep.get("custodian_request_channel"), "ch1_channel": dep.get("custodian_principal_channel")}


def _never_granted(stack: Any, *, target: str, channel_id: Any, request_book: str, request_channel: Any,
                   signer: Any = None, directory: Any = None, writer: bool = False, ctx: Any = None,
                   shared_channel: Any = None, ch1_channel: Any = None) -> Optional[str]:
    """Why `target` is a book no approved ask ever hands out, or None. The REQUEST BOOKS (the shared one, whose key
    opens every operator's requests and the answers to them, and each operator's own, read from the custodian's ch1) and the ESCROW HOME (the custodian's principal book, whose key opens
    every escrowed book key; `signer`'s own counts even with escrow off, since keys escrowed earlier stay on chain).
    Both are matched by CHANNEL as well as by name: the channel is the one the chain gave, so another spelling of the
    uuid does not get past. Nor is any namespace ABOVE one of them (`/system`), or above the directory book when the
    caller names it (`directory`, its channel), nor `/system`, `/directory` or a namespace below them, by the name the
    custodian's ledger (read through `ctx`) gives the channel: a writer there governs the seats of every channel below.
    Nor a `writer` seat on the directory book: it says who is an agent and which addresses are revoked. A home or a parent that cannot be read is a refusal, not a pass."""
    from physical.system_namespaces import founding_namespace, governs_protected  # noqa: PLC0415

    def ledger() -> Any:
        from .reads import _ledger  # noqa: PLC0415
        _s, inv, unread, _stamp = _ledger(ctx, "grant", inventory_book_uuid=None, inventory_channel=None)
        if unread:
            raise LookupError(str(unread.get("reason")))
        return inv

    if target == request_book or str(channel_id) == str(request_channel):
        return ("targets the request book itself — every operator's correspondence; a seat there is not an access "
                "grant this tool makes")
    from physical.request_books import own_request_books  # noqa: PLC0415

    from .reads import _estate_coords  # noqa: PLC0415
    raw = getattr(stack, "raw", stack)
    escrow = getattr(raw, "escrow", None)
    owners = {getattr(signer, "ss58_address", None)} | ({escrow.custodian} if escrow else set())
    try:
        ch1 = ch1_channel or _estate_coords(ctx)[1]                 # as the deployment names it; "" when it does not
        homes = {str(c) for c in (ch1, *(raw.mnembook.principal_channel_of(o) for o in owners if o)) if c}
        own = own_request_books(raw, ch1, getattr(signer, "ss58_address", None))      # every operator's own as well
        if any(str(request_channel) == str(b["channel"]) for b in own) and not shared_channel:
            return ("is asked from an operator's own request book, and this call does not name the shared one, so a "
                    "grant of that could not be told apart — refusing rather than risk it")
        if shared_channel and str(channel_id) == str(shared_channel):
            return ("targets the shared request book — every operator's correspondence; a seat there is not an access "
                    "grant this tool makes")
        if any(target == b["uuid"] or str(channel_id) == str(b["channel"]) for b in own):
            return ("targets an operator's own request book — their correspondence with the custodian; a seat there is "
                    "not an access grant this tool makes")
        pinned = getattr(raw, "pinned_escrow_home", None)
        successor = pinned() if callable(pinned) else None          # PQ4: the home the escrow moved to
        if successor:                                               # a second writer there stops all escrow
            homes.add(str(int(raw.mnembook.channel_for_book(successor))))
        below = governs_protected(raw.mnembook, int(channel_id),
                                  {*homes, request_channel, shared_channel, directory,
                                   *(b["channel"] for b in own)})
        founding = founding_namespace(raw.mnembook, int(channel_id), ledger) if below is None else None
    except Exception as exc:  # noqa: BLE001 — duck-typed chain read
        said = f": {exc}" if isinstance(exc, LookupError) else ""
        return (f"could not be checked against the custodian's own book ({type(exc).__name__}{said}) — refusing "
                f"rather than risk it")
    if founding:
        return (f"targets the founding namespace {founding}, which holds the custodian's books or people's; a seat "
                f"there governs who sits on them; it is never granted")
    if writer and directory and str(channel_id) == str(directory):
        return ("targets the people directory — a writer there changes who is an agent and which addresses are "
                "revoked; it is never granted")
    if below is not None:
        return (f"targets a namespace that stands above the custodian's own books (channel {below}) — a seat there "
                f"governs who sits on them; it is never granted")
    if str(channel_id) in homes:
        return ("targets the custodian's own principal book, or the escrow home that succeeded it — its key opens "
                "every escrowed book key; it is never granted")
    return None


@tool("connect_book")
def connect_book(ctx: Any, *, request: dict, request_book: str, request_channel: Any,
                 committed_at: Optional[str] = None, deliver: Optional[Any] = None,
                 deployment: Optional[dict] = None) -> dict:
    """Fulfil ONE APPROVED `connect_book` request — book A subscribes to book B's channel, by seating the
    named address on B — and advance the request leaf to `done` or `failed`.

    THE COMPOSITION ALREADY EXISTED AND WAS UNREACHED. `physical.connect_book.fulfil_connect_book` carries
    the whole act (preconditions, per-mechanism grants, idempotent adoption, the partial-is-failure rule)
    and had NO caller anywhere in either repo. This tool is the hand that reaches it, and it adds no policy
    of its own beyond the three things only a caller can supply: WHICH LEAF IS LIVE, WHICH CHANNEL, and the
    grantee↔subscriber binding.

    THE LEAF IS RE-READ, AND THE COPY IS NOT TRUSTED. `request` names WHICH leaf (uuid + created_at) and
    what was approved, which the leaf must still say (`read_live_leaf`). Everything acted on — kind, status,
    target, params — comes from `book.get_request`, read here, now. A governance decision travels as a yObj through a console, a Datastore record and a Cloud
    Task, and by the time it arrives the leaf may have been REJECTED. Gating on the copy would gate on the
    status at approve time, so a decline recorded after that click would be invisible: the tool would seat
    the address anyway and then overwrite the rejection with `done` — granting exactly what a human
    refused, and leaving a record saying they approved it. `physical`'s own `_check_approved` cannot save
    that, because this tool synthesizes the `in_progress` it checks; a wall you build from the value being
    tested is not a wall. So the gate is the LIVE status, against an ALLOWLIST
    (`CONNECT_FULFILLABLE_STATUSES`), before anything is written.

    THE CHANNEL IS RESOLVED FROM THE CHAIN. `params.channel_id` is a requester-supplied HINT and is ignored
    outright: trusting it would let a requester redirect the grant onto a channel they named rather than the
    book they asked for — the request would say "seat me on book B" and the extrinsic would seat them
    elsewhere, with the leaf recording the request's own words as though they had been honoured.
    `mnembook.client.channel_for_book(target)` is the authority (the on-chain `BookUuidToChannel` map). A
    target that resolves to nothing is a routed refusal, not a fallback to the hint.

    THE GRANTEE↔SUBSCRIBER BINDING IS CHECKED HERE, FAIL-CLOSED, AND NOT LEFT TO `preflight`. Nothing in the
    request binds `subscriber_book_uuid` to `grantee` — `_validate_connect_book_params` checks only that it
    is a non-empty string differing from the target — so a request can name book A alongside an address
    unrelated to A, and the console renders the pairing to the approving human as if it had been verified.
    `physical` cannot resolve it unaided (it holds no book → address mapping) and documents the gap; the
    chain client can, via `channel_for_book` then `channel_actants`.

    It is deliberately NOT passed as `preflight`'s `subscriber_holds_grantee` seam. That seam feeds an
    ADVISORY problem list whose "unknown ⇒ don't block" rule is right for advice and wrong here: this is a
    fulfilment decision about seating an address, `subscriber_book_uuid` is a free string the REQUESTER
    writes, and an unverifiable-therefore-allowed check is one a requester turns off by naming a book the
    chain has no binding for. So an unresolvable subscriber book, a read that fails, and a grantee who is
    not an actant of it are all REFUSED here, with nothing written — and the refusal says which of the
    three it was, rather than inheriting a definite-negative phrasing that a failed read has not earned.

    ACTANT, not listener: the question is whether the address ACTS FOR book A. A read-only member of A is
    not A's principal, and counting one would let anyone seated on A request a grant on A's behalf.

    THE CHAIN OBJECT IS THE MNEMBOOK CLIENT (`stack.mnembook`), not `ctx.chain`. `fulfil_connect_book` wants
    `add_listener`/`add_actant` plus the `channel_listeners`/`channel_actants`/`is_node_in_scribe_set`/
    `free_balance` READS, and the client has all six; `CloudChain` exposes only the idempotent
    `ensure_listener`/`ensure_actant` and none of the reads. Passing `CloudChain` fails LOUDLY (`_grant`'s
    `getattr` has no default, so every mechanism records `failed`) — the danger is the quieter neighbour of
    that mistake: any chain object carrying the WRITES but not the READS returns a green `done` with
    idempotence and both preconditions silently switched off, every already-seated grantee recorded as
    `granted` rather than `adopted`. Which is why the suite asserts the reads were CALLED, not merely that
    the result was right.

    `params`:
      - `request`             : the `connect_book` request being fulfilled, the WHOLE request as read when it was approved:
                                the leaf is RE-READ and must still ask for the same                  [required]
      - `request_book` / `request_channel` : the request book holding the leaf                       [required]
      - `committed_at`        : ISO timestamp (default now)                                          [optional]
      - `deliver`             : `deliver(book_uuid, requester) -> bool`, the auto key-deliverer (the same
                                seam `create_book` takes). Absent → the seat lands and the key seal is
                                DEFERRED, and the result says so                                   [optional]

    It takes NO ledger coords, deliberately: it opens no ledger and reads no registration, so accepting
    them would let a half-configured session block a grant on a coordinate the act never consults.

    Emits `{"tool", "status": "done"|"failed"|"routed", "uuid", "channel_id", "result", "reason"}`. `status`
    mirrors the leaf: PARTIAL IS FAILURE — a listener that landed while the actant did not is `failed`,
    because the connection is not what was approved and a green `done` would say it was. The mechanisms that
    DID land stay in place and are reported in `result`; a caller must not read `failed` as "nothing
    happened". Raw chain text rides `chain_detail` (custodian-side, as `fulfil_connect_book` splits it) and
    never reaches the requester-readable leaf.

    A GATE failure returns `{status: "routed", reason}` and NEVER raises."""
    fulfil, approved_status = _live_connect_book()

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": "connect_book", "status": "routed", "reason": reason, **extra}

    # 1+2 · ADDRESSING AND THE LIVE LEAF — `read_live_leaf`, shared with the other governed fulfilments.
    #       Opening the book and reading it can raise (an un-keyed book, a shard mismatch), and an unwrapped
    #       raise would surface as a 5xx claiming the seat state is uncertain — for a case where nothing
    #       whatsoever was written; the helper routes that too.
    stack, book, live, gate_error = read_live_leaf(
        ctx, tool="connect_book", request=request, request_book=request_book,
        request_channel=request_channel, kind="connect_book",
        needs_book_because="a chain grant whose record cannot be written is a grant nobody can audit",
        wrong_kind_because="this tool seats an address on a book's channel and nothing else")
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]
    mb = stack.mnembook
    now = committed_at or _now_iso()

    target = live.get("target")
    if not isinstance(target, str) or not target:
        return routed(f"connect_book {uuid!r} names no target book on the live leaf — there is no channel "
                      f"to seat anyone on")
    params = live.get("params") or {}
    grantee, subscriber = params.get("grantee"), params.get("subscriber_book_uuid")

    # 3 · THE CHANNEL, from the chain's own book→channel map. Never `params.channel_id`.
    try:
        channel_id = mb.channel_for_book(target)
    except Exception as exc:  # noqa: BLE001 — duck-typed chain read
        return routed(f"could not resolve target book {target!r} to a channel on chain "
                      f"({type(exc).__name__}: {exc}) — refusing rather than seating on the "
                      f"requester-supplied channel_id hint")
    if not channel_id:
        return routed(f"target book {target!r} resolves to no channel on chain (BookUuidToChannel is unset "
                      f"for it) — the request names a book this chain does not know, and the `channel_id` "
                      f"in its params is a requester hint this tool will not act on")
    never = _never_granted(stack, target=target, channel_id=channel_id, request_book=request_book,
                           request_channel=request_channel, signer=ctx.signer, ctx=ctx, **_named_books(deployment))
    if never:
        return routed(f"connect_book {uuid!r} {never}")

    # 4 · THE BINDING — fail-closed, before any write. See the docstring for why this is not preflight's seam.
    bind_error = _refuse_unbound_grantee(mb, subscriber=subscriber, grantee=grantee)
    if bind_error:
        return routed(bind_error, uuid=uuid, channel_id=int(channel_id))

    # 5 · RECORD THE APPROVAL ON THE LIVE LEAF, then fulfil against it. `fulfil_connect_book` refuses a leaf
    #     that is not `in_progress`; the real gate is step 2's live-status allowlist, which has already run.
    try:
        book.update_request_status(uuid, approved_status, created_at=created_at,
                                   signer=ctx.signer, committed_at=now, result=None, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001 — still nothing granted; report it as such
        return routed(f"could not record the approval on request {uuid!r} "
                      f"({type(exc).__name__}: {exc}) — no grant was attempted")

    # the configurator's key signs the seats — resolved from every key this hand holds, like grant_book;
    # a configurator this hand cannot sign for was CallForbidden after the approval write
    conf_signer = _configurator_signer(ctx, mb, int(channel_id)) or ctx.signer
    try:
        result = fulfil(book, {**live, "status": approved_status}, chain=mb, channel_id=int(channel_id),
                        configurator_signer=conf_signer, signer=ctx.signer, committed_at=now)
    except Exception as exc:  # noqa: BLE001 — a fulfilment fault is routed, never a traceback out of a tool
        return routed(f"connect_book fulfilment raised before it could settle the leaf "
                      f"({type(exc).__name__}: {exc}) — the leaf is left `{approved_status}` for a human (or holds the "
                      f"status a concurrent decision gave it); "
                      f"check the channel's ACL before re-driving, as some mechanisms may have landed",
                      uuid=uuid, channel_id=int(channel_id))

    # 6 · DELIVER THE CONTENT KEY. A SEAT WITHOUT A KEY IS NOT A GRANT — it is the appearance of one.
    #
    # The channel ACL decides who may FETCH the sealed bytes; the content key decides who can READ them.
    # This tool granted the first and stopped, so an approved `connect_book` left the grantee seated on the
    # channel and still unable to open a single leaf — and the leaf said `done`. The custodian believes they
    # shared a book, the operator finds an empty-looking one, and nothing in the record disagrees with
    # either of them. `create_book` and `new_project` have always sealed the key to the requester's
    # verified principal; this path simply never did.
    #
    # AFTER the grant, never before. `create_book` learned this the hard way (gate finding F2 on #411): a
    # deliver that runs before the authorization is verified releases a book key on the strength of a
    # request. Here the authorization IS the landed seat, so delivery is gated on it — a partial or failed
    # grant delivers nothing.
    #
    # A failed delivery does NOT fail the connection. The seat is on-chain and real; the key can be sealed
    # afterwards (`ops/collect-keys.py`, or a deliberate re-seal). What must not happen is a silent
    # `done` — so the outcome is reported either way, and `key_delivered: false` is the signal that the
    # grant is incomplete.
    causes = result.pop("cause", None) if isinstance(result, dict) else None
    unsatisfied = bool(isinstance(result, dict) and result.get("reason"))
    key_delivered: Optional[bool] = None
    key_detail: Optional[str] = None
    if not unsatisfied:
        if deliver is None:
            key_delivered = False
            key_detail = ("no key deliverer wired — the seat landed but the content key was NOT sealed to "
                          "the grantee, so they cannot yet READ the book. Seal it deliberately.")
        else:
            try:
                key_delivered = bool(deliver(target, grantee))
                key_detail = None if key_delivered else (
                    "the seat landed but the content key could not be sealed to the grantee — they are on "
                    "the channel and cannot read it until the key is delivered")
            except Exception as exc:  # noqa: BLE001 — the grant stands; the seal is what failed
                key_delivered = False
                key_detail = (f"the seat landed but key delivery raised ({type(exc).__name__}: {exc}) — "
                              f"the grantee is on the channel and cannot read it until the key is sealed")

    out = {"tool": "connect_book", "status": "failed" if unsatisfied else "done",
           "uuid": uuid, "channel_id": int(channel_id), "result": result,
           "key_delivered": key_delivered,
           "reason": (result.get("reason") if isinstance(result, dict) else None)
           or (f"seated {grantee} on book {target} (channel {channel_id}) and sealed the content key to them"
               if key_delivered else
               f"seated {grantee} on book {target} (channel {channel_id}) — CONTENT KEY NOT DELIVERED, so "
               f"they cannot read it yet")}
    if key_detail:
        out["key_detail"] = key_detail
    if causes:
        out["chain_detail"] = list(causes)
    return out


# ---- grant_book: the hand for `grant_read` / `grant_write` -------------------------------------------
# THE ASK WITH NO SURFACE. `grant_read` is delegable, so the autoapprover decides it — under a standing
# `decision_policy` rule. With no rule it ROUTES: the leaf stays `pending`, "route for a human", and the
# human's console answered "grant_read isn't a recognized console action" because no tool existed for a
# plain grant. `grant_on_book` was reachable only inside `create_book` (on a book being minted) and
# `connect_book` (through a subscriber book). An operator asking to READ AN EXISTING BOOK — the simplest
# access ask there is — could be filed, routed, and answered by nobody. This is the hand that answers it.
GRANT_BOOK_KINDS = ("grant_read", "grant_write")
GRANT_BOOK_TIERS = {"grant_read": "reader", "grant_write": "writer"}
GRANT_APPROVED_STATUS = "in_progress"      # the approval write, before anything touches the chain


def _grant_seats_before(mb: Any, channel_id: int, requester: str, tier: str) -> dict:
    """What is ALREADY seated, read before the grant so the result can say `adopted` rather than
    `granted` for a seat that pre-existed (`grant_on_book` is idempotent and reports neither)."""
    seats = {"listener": "adopted" if mb.is_listener(channel_id, requester) else "granted"}
    if tier == "writer":
        seats["actant"] = "adopted" if requester in (mb.channel_actants(channel_id) or []) else "granted"
    return seats


def _grant_seats_landed(mb: Any, channel_id: int, requester: str, tier: str, before: dict) -> Optional[list]:
    """After a grant raised: which seats are on chain NOW that were not before. None when the re-read itself
    fails — reported as such, never as "nothing landed"."""
    try:
        after = _grant_seats_before(mb, channel_id, requester, tier)
    except Exception:  # noqa: BLE001
        return None
    # `_grant_seats_before` says "adopted" for a seat that exists; a seat that was "granted" (absent) before
    # and is "adopted" (present) now is one this attempt landed
    return [k for k, v in after.items() if v == "adopted" and before.get(k) == "granted"]


def channel_seats(mb: Any, channel_id: int) -> Any:
    """`seats_of(address) -> {"writer", "reader"}` over one channel, for `agent_supervision.seat_refusal`."""
    def seats_of(address: str) -> dict:
        return {"writer": address in (mb.channel_actants(channel_id) or []),
                "reader": bool(mb.is_listener(channel_id, address))}
    return seats_of


def _seat_supervision_refusal(stack: Any, deployment: Any, requester: str, tier: str, channel_id: int) -> Optional[str]:
    """Why `requester` may not be seated at `tier` on `channel_id` under supervision, or None. The deployment is
    required (`directory_model: "none"` with no directory book is the only way past the directory)."""
    if not isinstance(deployment, dict):
        return ("this grant needs the deployment (its directory_databook) so the identity directory can say whether "
                "the requester is an agent (B1d); a deployment with no directory says directory_model \"none\"")
    if deployment.get("directory_model") == "none" and not deployment.get("directory_databook"):
        return None
    from physical.agent_supervision import seat_refusal  # noqa: PLC0415

    from .machines import DirectoryUnavailable, read_directory  # noqa: PLC0415
    try:
        records = read_directory(stack, deployment, [requester])
    except DirectoryUnavailable as exc:
        return f"{exc} — the directory must be readable to seat anyone"
    from content.machine_seat import seat_refusal as _machine_seat_refusal  # noqa: PLC0415
    try:                                   # O18′: is this channel a namespace? unreadable counts as yes (fail closed)
        is_ns = bool(stack.mnembook.is_namespace(int(channel_id)))
    except Exception:  # noqa: BLE001
        is_ns = True
    why = _machine_seat_refusal(records, requester, tier, namespace=is_ns)
    if why:
        return why
    return seat_refusal(records, requester, tier, channel_seats(stack.mnembook, channel_id))


@tool("grant_book")
def grant_book(ctx: Any, *, request: dict, request_book: str, request_channel: Any,
               committed_at: Optional[str] = None, deliver: Optional[Any] = None,
               deployment: Optional[dict] = None) -> dict:
    """Fulfil ONE APPROVED `grant_read` / `grant_write` request — seat the REQUESTER on the target book's
    channel at the tier the kind names, seal the content key to them, and advance the leaf.

    ONE TOOL FOR TWO KINDS, AND THE KIND IS READ FROM THE LIVE LEAF. `grant_read` → listener (`reader`);
    `grant_write` → actant + listener (`writer`). The posted copy names WHICH leaf, and what
    was approved (`read_live_leaf`): a copy that says `grant_read` over a leaf that says `grant_write` seats nobody,
    because one of the two is not what the human approved.

    THE GRANTEE IS THE REQUESTER. Unlike `connect_book`, where a subscriber book names a grantee, a grant
    ask has exactly one address it can be about — the one that filed it — and `requester` is stamped by
    the filing path, never by params. So there is no binding to check and no param to trust.

    THE REQUESTER MUST ALREADY HAVE A PRINCIPAL BOOK. `grant_on_book` provisions one when
    `PrincipalChannelOf` is unset — a Root act that needs the sudo key AND the newcomer's own signer, and
    this tool is handed neither, deliberately: fulfilling an access ask must not mint a principal for an
    address nobody registered. An unregistered requester is a routed refusal naming the repair
    (`set_principal_channel`), and nothing is written.

    THE CHANNEL IS RESOLVED FROM THE CHAIN (`channel_for_book`), the same rule as `connect_book`; a target
    that resolves to nothing is refused, not guessed.

    THE KEY DECIDES WHETHER THIS IS DONE. A seat without the content key is the appearance of a grant: the
    ACL lets the requester fetch sealed bytes they cannot open. So the leaf is settled `done` ONLY when the
    key was sealed to the requester's verified principal (`deliver`, the same seam `create_book` and
    `connect_book` take). A landed seat with an undelivered key settles `failed` — TERMINAL, and honest:
    the reason names the seat as landed and the key as missing, so the requester repairs the cause (an
    unverified principal, a missing enc key) and RE-FILES the ask, which supersedes the leaf back to
    `pending`. Not `in_progress`: nothing in either lane re-drives an `in_progress` leaf — the console's
    Approve/Reject are gated on `pending`/`routed` and the autoapprover walks `pending` — so it would sit
    in the custodian's Pending tab with no control, reading as "still working". This is stricter than
    `connect_book`'s `done` + `key_delivered: false`, on purpose: for a read grant the key IS the grant.

    THE CHANNEL'S CONFIGURATOR IS CHECKED BEFORE ANY WRITE — the configurator, not the custodian. The
    pallet lets exactly one address sign a channel's ACL adds: `channel.configurator`. A project book is
    configured by the key that created it, which on mummai is NOT the custodian key this hand signs with
    (ch10: custodian 5GVora…, configurator 5EHJ…), so a grant signed here is refused with CallForbidden —
    after the approval write, leaving a `failed` leaf for a condition knowable up front. The first cut of
    this gate compared the `custodian` field, which matched, and the chain refused anyway. The read is
    `channel_configurator_of`; an unreadable row routes too, since a grant made on doubt is the wrong kind
    of grant. The refusal NAMES the configurator, because that is the key the grant must come from.

    A PARTIAL WRITER GRANT IS REPORTED AS WHAT LANDED. `grant_on_book` is two extrinsics for a writer
    (actant, then listener); if the second fails the requester IS an actant — and an actant reads too. So
    the failure branch re-reads the seats and the leaf says which landed, never "nothing was seated" as a
    blanket.

    THE LEAF NEVER CARRIES CHAIN TEXT. A grant refused by the chain settles the leaf `failed` with fixed
    vocabulary; the exception rides `chain_detail` in the return, custodian-side. The request book is
    readable by the requester, and a varying failure text is an oracle (see `connect_book`'s refusal).

    AN AGENT IS SEATED ONLY WHERE THE CHAIN ABOVE IT ALREADY IS (organization plan B1d, after B1c). A requester the
    identity directory lists as an agent gets a seat only when its person and every agent it reports to already
    hold that tier on this book (`physical.agent_supervision.seat_refusal`); an agent whose chain does not resolve
    gets none. So `deployment` (its `directory_databook`) is REQUIRED: without it nothing can say whether the
    requester is an agent, and the grant is refused. Only a deployment that declares `directory_model: "none"` with
    no directory book grants without the check — it lists no agents.

    `params`:
      - `request`             : the grant request being fulfilled, the WHOLE request as read when it was approved: the
                                leaf is RE-READ and must still ask for the same                      [required]
      - `deployment`          : the deployment (`directory_databook`, or `directory_model: "none"`)  [required]
      - `request_book` / `request_channel` : the request book holding the leaf                       [required]
      - `committed_at`        : ISO timestamp (default now)                                          [optional]
      - `deliver`             : `deliver(book_uuid, requester) -> bool`, the auto key-deliverer      [optional]

    Emits `{"tool", "status": "done"|"failed"|"routed", "uuid", "kind", "tier", "channel_id",
    "key_delivered", "result", "reason"}` (+ `key_detail`, `chain_detail`, `leaf_unsettled`). A GATE
    failure returns `{status: "routed", reason}` and NEVER raises; nothing is written on a routed refusal."""

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": "grant_book", "status": "routed", "reason": reason, **extra}

    stack, book, live, gate_error = read_live_leaf(
        ctx, tool="grant_book", request=request, request_book=request_book,
        request_channel=request_channel, kind=GRANT_BOOK_KINDS,
        needs_book_because="a chain grant whose record cannot be written is a grant nobody can audit",
        wrong_kind_because="this tool seats the requester on an existing book at the tier the kind names, "
                           "and nothing else")
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]
    kind = live.get("kind")
    tier = GRANT_BOOK_TIERS[kind]
    mb = stack.mnembook
    now = committed_at or _now_iso()

    target, requester = live.get("target"), live.get("requester")
    if not isinstance(target, str) or not target:
        return routed(f"{kind} {uuid!r} names no target book on the live leaf — there is no channel to seat "
                      f"anyone on")
    if not isinstance(requester, str) or not requester:
        return routed(f"{kind} {uuid!r} carries no requester on the live leaf — a grant is to an ADDRESS, "
                      f"and this leaf names none")
    from content.directory_machine import is_key_address  # noqa: PLC0415
    if not is_key_address(requester):
        return routed(f"{kind} {uuid!r} names a requester that is not spelled as an address (an ss58 address with a "
                      f"valid checksum, or 0x + 64 hex, with nothing around it); a grant is to an exact address, so "
                      f"the directory and the chain read the same account — nothing was written")
    if target == request_book:                             # by name, before any chain read; `_never_granted` has the rest
        return routed(f"{kind} {uuid!r} targets the request book itself — every operator's correspondence; "
                      f"a seat there is not an access grant this tool makes")

    # THE CHANNEL, from the chain's own book→channel map.
    try:
        channel_id = mb.channel_for_book(target)
    except Exception as exc:  # noqa: BLE001 — duck-typed chain read
        return routed(f"could not resolve target book {target!r} to a channel on chain "
                      f"({type(exc).__name__}: {exc}) — nothing was written")
    if not channel_id:
        return routed(f"target book {target!r} resolves to no channel on chain (BookUuidToChannel is unset "
                      f"for it) — the request names a book this chain does not know")
    channel_id = int(channel_id)
    # a malformed deployment names no directory here; the supervision check below refuses it
    coords = deployment.get("directory_databook") if isinstance(deployment, dict) else None
    never = _never_granted(stack, target=target, channel_id=channel_id, request_book=request_book,
                           request_channel=request_channel, signer=ctx.signer, ctx=ctx, writer=kind == "grant_write",
                           **_named_books(deployment),
                           directory=coords.get("channel") if isinstance(coords, dict) else None)
    if never:
        return routed(f"{kind} {uuid!r} {never}")

    # THE CHANNEL'S CONFIGURATOR — the signer the pallet accepts for an ACL add. Compared on the signer's
    # address when it has one (a bare test signer has none and is not compared); an unreadable row routes.
    ours = getattr(ctx.signer, "ss58_address", None)
    try:
        configurator = mb.channel_configurator_of(channel_id)
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read channel {channel_id}'s configurator ({type(exc).__name__}: {exc}) — "
                      f"refusing rather than granting on doubt; nothing was written")
    # THE KEY THAT SEATS is the configurator's — resolved from every key this hand holds (`ctx.signers`),
    # not assumed to be the custodian's. Held ⇒ that key signs the ACL adds; not held ⇒ refused naming it.
    content_signer = ctx.signer
    if configurator and configurator != ours:
        held = ctx.signer_for(configurator) if hasattr(ctx, "signer_for") else None
        if held is None:
            return routed(f"book {target} (channel {channel_id}) is configured by {configurator}, and only "
                          f"the configurator may seat on it — this hand signs as {ours} and holds no key for "
                          f"{configurator}. Entrust that key to the hand (a configurator secret) or grant from "
                          f"it directly; nothing was written",
                          uuid=uuid, channel_id=channel_id, configurator=configurator)
        content_signer = held

    # THE REQUESTER'S PRINCIPAL — present, or this is not a grant this tool may make.
    try:
        principal_channel = mb.principal_channel_of(requester)
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read the requester's principal channel ({type(exc).__name__}: {exc}) "
                      f"— refusing rather than letting the grant provision one; nothing was written")
    if not principal_channel:
        return routed(f"requester {requester} has no principal book on chain (PrincipalChannelOf is unset) "
                      f"— they must register first (set_principal_channel); this tool will not provision "
                      f"a principal as a side effect of an access ask. Nothing was written",
                      uuid=uuid, channel_id=channel_id)

    from .seat_terms import seat_held  # noqa: PLC0415
    held_before = seat_held(ctx, requester, channel_id)       # a re-seat is only a seat the address did not hold
    try:
        seats = _grant_seats_before(mb, channel_id, requester, tier)
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read channel {channel_id}'s seats ({type(exc).__name__}: {exc}) — "
                      f"nothing was written")

    # SUPERVISION (B1d): an agent is seated only where its person and every agent it reports to already are.
    why = _seat_supervision_refusal(stack, deployment, requester, tier, channel_id)
    if why:
        return routed(f"{why} — nothing was written", uuid=uuid, channel_id=channel_id)

    # RECORD THE APPROVAL ON THE LIVE LEAF, then act against it.
    try:
        book.update_request_status(uuid, GRANT_APPROVED_STATUS, created_at=created_at,
                                   signer=ctx.signer, committed_at=now, result=None, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001 — still nothing granted; report it as such
        return routed(f"could not record the approval on request {uuid!r} "
                      f"({type(exc).__name__}: {exc}) — no grant was attempted")

    base = {"tool": "grant_book", "uuid": uuid, "kind": kind, "tier": tier, "channel_id": channel_id}

    # THE SEAT. `grant_on_book` is idempotent per set; with the principal present it never provisions, so
    # the sudo/addr signers it would need for that are not handed to it.
    try:
        stack.grant_on_book(channel_id, requester, tier=tier, content_signer=content_signer,
                            sudo_signer=None, addr_signer=None)
    except Exception as exc:  # noqa: BLE001 — the chain refused all or part of it: settle `failed`, say WHAT landed
        landed = _grant_seats_landed(mb, channel_id, requester, tier, seats)
        if landed is None:
            what = "the chain refused the grant and the seats could not be re-read — check the channel's ACL"
        elif landed:
            what = f"the chain refused part of the {tier} grant — {', '.join(landed)} landed; the rest did not"
        else:
            what = f"the chain refused the {tier} grant — nothing was seated"
        result = {"tier": tier, "channel_id": channel_id, "outcome": "failed", "key_delivered": False,
                  "landed": landed, "reason": what}
        settled = _settle_leaf(book, uuid, created_at, "failed", ctx.signer, now, result, expect_status="in_progress")
        out = {**base, "status": "failed", "result": result, "key_delivered": False, "reason": what,
               "chain_detail": [f"{type(exc).__name__}: {exc}"]}
        if settled is not None:
            out["leaf_unsettled"] = settled
        return out

    # A seat added by hand closes any open seat term for it (a stale `expire_seat` then removes nothing).
    from .seat_terms import close_on_reseat  # noqa: PLC0415
    term_close = close_on_reseat(ctx, deployment, requester, channel_id, held_before=held_before)

    # THE KEY — after the seat, never before (the seat is the authorization the seal is gated on).
    key_delivered, key_detail = False, None
    if deliver is None:
        key_detail = ("no key deliverer wired — the seat landed but the content key was NOT sealed to the "
                      "requester, so they cannot yet read the book. Seal it deliberately.")
    else:
        try:
            key_delivered = bool(deliver(target, requester))
            if not key_delivered:
                key_detail = ("the seat landed but the content key could not be sealed to the requester — "
                              "their principal did not verify or carries no enc key; they are on the "
                              "channel and cannot read it until the key is delivered")
        except Exception as exc:  # noqa: BLE001 — the seat stands; the seal is what failed
            key_detail = (f"the seat landed but key delivery raised ({type(exc).__name__}: {exc}) — the "
                          f"requester is on the channel and cannot read it until the key is sealed")

    status = "done" if key_delivered else "failed"
    result = {"tier": tier, "channel_id": channel_id, "outcome": "granted" if key_delivered else "seated_no_key",
              "seats": seats, "key_delivered": key_delivered,
              "signed_by": getattr(content_signer, "ss58_address", None)}
    reason = (f"seated {requester} as {tier} on book {target} (channel {channel_id}) and sealed the content "
              f"key to them" if key_delivered else
              f"seated {requester} as {tier} on book {target} (channel {channel_id}) — CONTENT KEY NOT "
              f"DELIVERED: they cannot read it yet. Repair the principal (verified, with an enc key) and "
              f"re-file the ask; the seat stands")
    settled = _settle_leaf(book, uuid, created_at, status, ctx.signer, now, result, expect_status="in_progress")
    out = {**base, "status": status, "result": result, "key_delivered": key_delivered, "reason": reason}
    if term_close is not None:
        out["term_close"] = term_close
    if key_detail:
        out["key_detail"] = key_detail
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out


# ---- connect_drive: seat the tenant's DRIVE on a book ------------------------------------------------
# The drive (mnembyte) files link records into a book as its own seat, so it must be a WRITER there and hold
# the book's key. A writer of the book asks; the custodian approves; this hand seats the drive's seat —
# an address the custodian's configuration names (`drive_seat`), never one the request names — and seals
# the key to it. With the drive serving by grant (`MNEMBYTE_SERVE_GRANTED=1`) nothing else is needed: the
# drive reads the seat off the chain and collects the key itself.
CONNECT_DRIVE_KIND = "connect_drive"


def _writer_refusal(stack: Any, writer: Any, configurator: Any) -> Optional[str]:
    """Why `writer` (create_book's params.writer) cannot be seated on a new book, or None — checked BEFORE the
    book is made, so a refusal never leaves an orphan behind (gate finding B1 on #974: granting an address with
    no principal raises AFTER create_book and mint_book_key landed). The writer must be one canonical address,
    must not be the custodian itself, must not be this tenant's drive seat (seating the drive is `connect_drive`
    / `drive: true`, which are non-delegable), and must already have a principal book on chain."""
    from content.addresses import is_ss58           # lazy, as the rest of this module reaches content
    if not isinstance(writer, str) or not is_ss58(writer):
        return "the writer is not one ss58 address"
    if configurator and writer == configurator:
        return "the writer cannot be the custodian itself"
    drive = (os.environ.get("MNEM_DRIVE_SEAT") or "").strip()
    if drive and writer == drive:
        return "the writer cannot be this tenant's drive seat (connect the drive with drive: true instead)"
    mb = getattr(stack, "mnembook", None)
    if mb is None:
        return "this hand has no chain reader to check the writer"
    try:
        principal = mb.principal_channel_of(writer)
    except Exception as exc:  # noqa: BLE001
        return f"could not read the writer's principal channel ({type(exc).__name__}: {exc})"
    if not principal:
        return (f"the writer {writer} has no principal book on chain — it must be registered "
                f"(whitelisted, with its principal channel) before a book can be made for it")
    # A principal can outlive its place in the scribe set (a revoked address keeps its channel); seating it
    # would fail AFTER the book was made — the same orphan as a missing principal.
    in_set = getattr(mb, "is_node_in_scribe_set", None)
    if in_set is not None:
        try:
            if not in_set(writer):
                return f"the writer {writer} is not in the scribe set (revoked or never whitelisted)"
        except Exception as exc:  # noqa: BLE001
            return f"could not read whether the writer is in the scribe set ({type(exc).__name__}: {exc})"
    return None


def _drive_seat_refusal(stack: Any, drive_seat: Any) -> Optional[str]:
    """Why `drive_seat` cannot be seated and keyed, or None. Its principal must exist: the key is sealed into
    the drive's principal book, and this hand will not provision one for a service as a side effect."""
    if not isinstance(drive_seat, str) or not drive_seat.strip():
        return "this custodian names no drive seat (the tenant's drive is not configured)"
    mb = getattr(stack, "mnembook", None)
    if mb is None:
        return "this hand has no chain reader to check the drive's seat"
    try:
        principal = mb.principal_channel_of(drive_seat)
    except Exception as exc:  # noqa: BLE001
        return f"could not read the drive seat's principal channel ({type(exc).__name__}: {exc})"
    if not principal:
        return (f"the drive's seat {drive_seat} has no principal book on chain — it must be registered "
                f"(set_principal_channel) before a key can be delivered to it")
    return None


def _seat_drive(stack: Any, channel_id: int, book_uuid: str, drive_seat: str, signer: Any,
                deliver: Optional[Any]) -> dict:
    """Seat the drive as a writer on `channel_id` and seal `book_uuid`'s key to it. Reports what landed;
    never raises (the caller has usually already done something it must report)."""
    out: dict = {"seat": drive_seat, "seated": False, "key_delivered": False}
    try:
        stack.grant_on_book(channel_id, drive_seat, tier="writer", content_signer=signer,
                            sudo_signer=None, addr_signer=None)
    except Exception as exc:  # noqa: BLE001
        out["detail"] = "the chain refused seating the drive — nothing was delivered to it"
        out["chain_detail"] = f"{type(exc).__name__}: {exc}"
        return out
    out["seated"] = True
    if deliver is None:
        out["detail"] = "no key deliverer wired — the drive is seated but cannot open the book yet"
        return out
    try:
        out["key_delivered"] = bool(deliver(book_uuid, drive_seat))
    except Exception as exc:  # noqa: BLE001
        out["detail"] = f"key delivery to the drive raised ({type(exc).__name__}: {exc})"
        return out
    if not out["key_delivered"]:
        out["detail"] = ("the drive is seated but its key could not be sealed — its principal did not verify or "
                         "carries no enc key")
    return out


@tool("connect_drive")
def connect_drive(ctx: Any, *, request: dict, request_book: str, request_channel: Any, drive_seat: Any,
                  committed_at: Optional[str] = None, deliver: Optional[Any] = None,
                  deployment: Optional[dict] = None) -> dict:
    """Fulfil ONE APPROVED `connect_drive` request: seat the tenant's drive as a writer on the target book and
    seal the book's key to it, then settle the leaf.

    THE SEAT IS THE CUSTODIAN'S TO NAME. `drive_seat` is a param of THIS call, supplied by the custodian's own
    configuration; the leaf carries only the book. A requester who could name the address would seat anyone
    on any book they write.

    THE REQUESTER MUST ALREADY WRITE THE BOOK. Connecting the drive lets whoever holds a drive link reach
    that book; only someone who can already write it may ask. Read from the chain (`channel_actants`), at
    fulfilment, not at filing.

    The rest is `grant_book`'s discipline: the kind and status from the LIVE leaf, the channel from the
    chain, the channel's configurator signs (or the ask is routed naming it), the approval is recorded
    before anything touches the chain, the leaf is settled `done` only when the key was sealed (`failed`
    otherwise, naming what landed), and no chain text reaches the leaf.

    Emits `{"tool", "status": "done"|"failed"|"routed", "uuid", "channel_id", "drive", "result", "reason"}`.
    A gate failure returns `{status: "routed", reason}`, writes nothing and never raises."""

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": "connect_drive", "status": "routed", "reason": reason, **extra}

    stack, book, live, gate_error = read_live_leaf(
        ctx, tool="connect_drive", request=request, request_book=request_book,
        request_channel=request_channel, kind=CONNECT_DRIVE_KIND,
        needs_book_because="a chain grant whose record cannot be written is a grant nobody can audit",
        wrong_kind_because="this tool seats the tenant's drive on a book, and nothing else")
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]
    mb = stack.mnembook
    now = committed_at or _now_iso()
    target, requester = live.get("target"), live.get("requester")
    if not isinstance(target, str) or not target:
        return routed(f"connect_drive {uuid!r} names no target book on the live leaf")
    if not isinstance(requester, str) or not requester:
        return routed(f"connect_drive {uuid!r} carries no requester on the live leaf")
    if target == request_book:
        return routed(f"connect_drive {uuid!r} targets the request book itself — the drive is never seated "
                      f"on everyone's correspondence")
    refused = _drive_seat_refusal(stack, drive_seat)
    if refused:
        return routed(f"{refused}; nothing was written", uuid=uuid)

    try:
        channel_id = mb.channel_for_book(target)
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not resolve target book {target!r} to a channel on chain "
                      f"({type(exc).__name__}: {exc}) — nothing was written")
    if not channel_id:
        return routed(f"target book {target!r} resolves to no channel on chain — nothing was written")
    channel_id = int(channel_id)
    never = _never_granted(stack, target=target, channel_id=channel_id, request_book=request_book,
                           request_channel=request_channel, signer=ctx.signer, ctx=ctx, **_named_books(deployment))   # by channel too: any spelling
    if never:
        return routed(f"connect_drive {uuid!r} {never}; nothing was written", uuid=uuid, channel_id=channel_id)

    try:
        writers = set(mb.channel_actants(channel_id) or [])
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read channel {channel_id}'s writers ({type(exc).__name__}: {exc}) — "
                      f"nothing was written")
    if requester not in writers:
        return routed(f"{requester} does not write book {target} — only a writer of a book may connect it to "
                      f"the drive; nothing was written", uuid=uuid, channel_id=channel_id)
    # A PRINCIPAL BOOK IS NEVER CONNECTED. The requester writes their own principal book, so the writer gate
    # alone would let the drive — and anyone holding an upload link — write next to the leaves key delivery
    # reads (a junk `/ytypes/principal/` leaf could hide the real one).
    try:
        own_principal = mb.principal_channel_of(requester)
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read {requester}'s principal book ({type(exc).__name__}: {exc}) — refusing "
                      f"rather than risk connecting it; nothing was written")
    if own_principal and int(own_principal) == channel_id:
        return routed(f"book {target} is {requester}'s principal book — a principal book is never connected to "
                      f"the drive; nothing was written", uuid=uuid, channel_id=channel_id)

    ours = getattr(ctx.signer, "ss58_address", None)
    try:
        configurator = mb.channel_configurator_of(channel_id)
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read channel {channel_id}'s configurator ({type(exc).__name__}: {exc}) — "
                      f"refusing rather than granting on doubt; nothing was written")
    content_signer = ctx.signer
    if configurator and configurator != ours:
        held = ctx.signer_for(configurator) if hasattr(ctx, "signer_for") else None
        if held is None:
            return routed(f"book {target} (channel {channel_id}) is configured by {configurator}, and only the "
                          f"configurator may seat on it — this hand signs as {ours} and holds no key for "
                          f"{configurator}; nothing was written",
                          uuid=uuid, channel_id=channel_id, configurator=configurator)
        content_signer = held

    try:
        seats = _grant_seats_before(mb, channel_id, drive_seat, "writer")
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read channel {channel_id}'s seats ({type(exc).__name__}: {exc}) — "
                      f"nothing was written")
    try:
        book.update_request_status(uuid, GRANT_APPROVED_STATUS, created_at=created_at,
                                   signer=ctx.signer, committed_at=now, result=None, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not record the approval on request {uuid!r} ({type(exc).__name__}: {exc}) — "
                      f"no grant was attempted")

    base = {"tool": "connect_drive", "uuid": uuid, "channel_id": channel_id}
    drive = _seat_drive(stack, channel_id, target, drive_seat, content_signer, deliver)
    if not drive["seated"]:
        landed = _grant_seats_landed(mb, channel_id, drive_seat, "writer", seats)
        if landed is None:
            what = ("the chain refused seating the drive, and re-reading its seats failed too — what landed is "
                    "unknown; check the channel's ACL before re-driving")
        elif landed:
            what = f"the chain refused part of seating the drive — {', '.join(landed)} landed"
        else:
            what = "the chain refused seating the drive — nothing was seated"
        result = {"channel_id": channel_id, "outcome": "failed", "key_delivered": False, "landed": landed,
                  "reason": what}
        settled = _settle_leaf(book, uuid, created_at, "failed", ctx.signer, now, result, expect_status="in_progress")
        out = {**base, "status": "failed", "drive": {k: v for k, v in drive.items() if k != "chain_detail"},
               "result": result, "reason": what, "chain_detail": [drive.get("chain_detail")]}
        if settled is not None:
            out["leaf_unsettled"] = settled
        return out
    ok = drive["key_delivered"]
    result = {"channel_id": channel_id, "outcome": "connected" if ok else "seated_no_key", "seats": seats,
              "key_delivered": ok, "signed_by": getattr(content_signer, "ss58_address", None)}
    reason = (f"connected book {target} (channel {channel_id}) to the drive: its seat {drive_seat} writes it "
              f"and holds its key" if ok else
              f"seated the drive {drive_seat} on book {target} (channel {channel_id}) — ITS KEY WAS NOT "
              f"DELIVERED, so the drive cannot open the book yet. Repair the drive's principal and re-file")
    settled = _settle_leaf(book, uuid, created_at, "done" if ok else "failed", ctx.signer, now, result, expect_status="in_progress")
    out = {**base, "status": "done" if ok else "failed", "drive": drive, "result": result, "reason": reason}
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out


def _settle_leaf(book: Any, uuid: str, created_at: str, status: str, signer: Any, now: str,
                 result: dict, expect_status: Optional[str] = None) -> Optional[str]:
    """Advance the leaf to its terminal (or honestly-unfinished) status. Returns None on success, else the
    reason the write failed — the grant already happened, so a failed settle is REPORTED, never raised:
    a traceback here would tell the caller nothing was granted when something was.

    `expect_status` is the status the tool left the leaf at (its approval write, `in_progress`): a decision that
    landed since is NOT overwritten — the settle reports it (`RequestChangedConcurrently`) like any failed one."""
    try:
        book.update_request_status(uuid, status, created_at=created_at, signer=signer,
                                   committed_at=now, result=result, expect_status=expect_status)
        return None
    except Exception as exc:  # noqa: BLE001
        return f"the grant landed but the leaf could not be advanced to {status!r} ({type(exc).__name__}: {exc})"


def _refuse_unbound_grantee(mb: Any, *, subscriber: Any, grantee: Any) -> Optional[str]:
    """The grantee↔subscriber check, as a REFUSAL rather than an advisory. Returns the reason to refuse on,
    or None when the pairing is verified.

    Three distinct outcomes, said distinctly — the whole reason this is not `preflight`'s "unknown ⇒ don't
    block" seam. Telling a custodian "that address does not belong to that book" when the truth is "the
    chain has no binding for that book" is a false claim about a requester, and telling them nothing at all
    while seating the address is worse."""
    if not grantee:
        return "the request names no grantee — there is nobody to seat"
    if not subscriber:
        return ("the request names no subscriber_book_uuid — there is no book on whose behalf the grantee "
                "would be seated, so the pairing cannot be verified")
    try:
        channel = mb.channel_for_book(str(subscriber))
    except Exception as exc:  # noqa: BLE001 — duck-typed chain read
        return (f"could not read the subscriber book {subscriber!r} from chain "
                f"({type(exc).__name__}: {exc}) — refusing rather than seating on a pairing nothing "
                f"verified")
    if not channel:
        return (f"subscriber book {subscriber!r} resolves to no channel on chain, so there is no membership "
                f"to check the grantee against — `subscriber_book_uuid` is a free string the requester "
                f"writes, so allowing the unverifiable case would let any requester skip this check by "
                f"naming a book the chain does not know")
    try:
        actants = [str(a) for a in (mb.channel_actants(int(channel)) or [])]
    except Exception as exc:  # noqa: BLE001 — duck-typed chain read
        return (f"could not read the members of subscriber book {subscriber!r} (channel {channel}) "
                f"({type(exc).__name__}: {exc}) — refusing rather than seating on a pairing nothing "
                f"verified")
    if str(grantee) not in actants:
        return (f"grantee {grantee} is not an actant of subscriber book {subscriber!r} (channel {channel}) "
                f"— the request pairs a book with an address that does not act for it, so approving it "
                f"would seat a principal the request never actually showed the approver")
    return None


# ---- retire_domain (the inverse of expose_service: unmap a host the custodian published) ---


def _live_retire_domain() -> Any:
    """Resolve `physical.publish.fulfil_retire_domain`. Lazy + behind an indirection like every other
    archivist reach in this module, so a test can monkeypatch it."""
    from physical.publish import fulfil_retire_domain  # noqa: PLC0415 — live-only, intentionally lazy

    return fulfil_retire_domain


@tool("retire_domain")
def retire_domain(ctx: Any, *, request: dict, request_book: str, request_channel: Any,
                  custodian_override: bool = False, committed_at: Optional[str] = None) -> dict:
    """Fulfil ONE APPROVED `retire_domain` request — delete the host's CNAME from the zone and release the
    host — and advance the request leaf to `done` or `failed`.

    A GOVERNED KIND WITH NO HAND IS WORSE THAN A 501. `retire_domain` is filed by `ops/services.py` and by
    the console, and `physical.policy` marks it NON-delegable so every one of them reaches a human — and
    `physical.publish.fulfil_retire_domain`, 131 lines carrying the whole act, had no non-test caller and no
    tool. A human approved and there was nothing to dispatch: nothing errored, the ask simply stopped. This
    is the hand, and it adds no rule of its own beyond the three a caller has to supply — which leaf is
    live, which books, and whether a custodian is acting on the owner's behalf.

    **`custodian_override` IS A TOOL ARGUMENT AND CAN NEVER COME FROM THE ASK.** It skips
    `_check_retire_authorized` — the wall that stops a stranger's `retire_domain` from deleting Alice's
    CNAME, releasing the host and publishing over it — so a `params.custodian_override` would be the request
    asking to skip the check that exists to judge it. `retire_domain` has no closed params shape (unlike
    `issue_email_address`), so an ask CAN carry the key; it is REFUSED by name here rather than dropped,
    the `_refuse_owner_params` house rule: a caller who set it believes it authorizes something, and a
    console rendering the ask would show it to the approving human as though it did.

    **THE ZONE IS REQUIRED, NOT OPTIONAL.** `fulfil_retire_domain` accepts `cloudflare=None` for a
    record-only retire, which is right for the archivist's own book-driven callers and wrong for a
    fulfilment: it would flip the record to `retired`, report `done`, release the host for the next
    publish to take — and leave the CNAME resolving to the old service. So `live_cloudflare` is resolved
    BEFORE the leaf is touched and its `NotImplementedError` (→ 501) stands, on an untouched book and an
    untouched zone.

    `params`:
      - `request`             : the `retire_domain` request, the WHOLE request as read when it was approved: the leaf is
                                RE-READ and must still ask for the same                            [required]
      - `request_book` / `request_channel` : the request book holding the leaf                     [required]
      - `custodian_override`  : the custodian retiring on an owner's behalf, or retiring a legacy host whose
                                owner was never recorded. Skips the owner check ONLY — a mainnet host is
                                still unretireable                                                 [optional]
      - `committed_at`        : ISO timestamp (default now)                                        [optional]

    Emits `{"tool", "status": "done"|"failed"|"routed", "uuid", "result", "reason"}`. A GATE failure returns
    `routed` and NEVER raises. An authorization refusal is `failed` with the refusal as its reason: it is a
    definite answer about this requester, not an environment fault, and leaving the leaf fulfillable would
    invite a re-drive of a request that can never succeed."""
    from .deploy import _deploy_cfg, live_cloudflare, open_inventory_book  # noqa: PLC0415 — shared seams

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": "retire_domain", "status": "routed", "reason": reason, **extra}

    _stack, book, live, gate_error = read_live_leaf(
        ctx, tool="retire_domain", request=request, request_book=request_book,
        request_channel=request_channel, kind="retire_domain",
        needs_book_because="a host released with no record of who released it is a binding nobody can audit",
        wrong_kind_because="this tool deletes a CNAME and releases a host and nothing else")
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]

    if "custodian_override" in (live.get("params") or {}):
        return routed(
            f"retire_domain {uuid!r} carries params.custodian_override — refused. The override skips the "
            f"check that decides whether this requester may retire this host, so an ask that sets it is "
            f"asking to be exempt from the judgement of itself. A custodian acting on an owner's behalf "
            f"passes it as an argument of THIS TOOL, where a human is the one supplying it.", uuid=uuid)
    if not live.get("target"):
        return routed(f"retire_domain {uuid!r} names no target on the live leaf — there is no host FQDN "
                      f"to unmap", uuid=uuid)

    # BOTH SEAMS BEFORE THE LEAF IS TOUCHED. Resolving them here turns "no zone token" / "no inventory
    # coords" into a clean 501 on an untouched book and an untouched zone, rather than a half-done retire.
    cfg = _deploy_cfg(ctx)
    cloudflare = live_cloudflare(cfg)
    inventory = open_inventory_book(cfg, ctx, purpose="domain-mapping")
    now = committed_at or _now_iso()

    try:
        book.update_request_status(uuid, "in_progress", created_at=created_at, signer=ctx.signer,
                                   committed_at=now, result=None, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001 — nothing retired yet; report it as such
        return routed(f"could not record the approval on request {uuid!r} "
                      f"({type(exc).__name__}: {exc}) — no retire was attempted", uuid=uuid)

    try:
        result = _live_retire_domain()(inventory, live, cloudflare=cloudflare, signer=ctx.signer,
                                       committed_at=now, custodian_override=bool(custodian_override))
    except Exception as exc:  # noqa: BLE001 — an authorization or permanence refusal, or a zone fault
        reason = (f"retire_domain {uuid!r} was refused or failed ({type(exc).__name__}: {exc}). The record "
                  f"flip and the CNAME delete are ordered so that a refusal touches neither the tree nor "
                  f"the zone; a fault raised after the flip leaves the record retired and the CNAME live, "
                  f"which the DNS completeness audit reports.")
        try:
            book.update_request_status(uuid, "failed", created_at=created_at, signer=ctx.signer,
                                       committed_at=now, result={"error": str(exc)}, expect_status="in_progress")
        except Exception:  # noqa: BLE001 — the outcome above is what matters; say the leaf is stuck
            reason += " The leaf could not be settled and is left `in_progress`."
        return {"tool": "retire_domain", "status": "failed", "uuid": uuid, "result": None, "reason": reason}

    # The retire has happened: a decision that landed on the leaf since the approval is not overwritten, and the
    # outcome is reported rather than raised (`leaf_unsettled`), as in every other fulfilment.
    settled = _settle_leaf(book, uuid, created_at, "done", ctx.signer, now, result, expect_status="in_progress")
    host, deleted = result.get("host"), result.get("dns_deleted")
    return {"tool": "retire_domain", "status": "done", "uuid": uuid, "result": result,
            **({"leaf_unsettled": settled} if settled is not None else {}),
            "reason": (f"retired {host} — the mapping records status=retired and the CNAME was deleted "
                       f"from the zone" if deleted else
                       f"retired {host} — the mapping records status=retired, and NO CNAME was deleted "
                       f"(the record carried no dns_record_id), so check the zone for a stray host")}


# ---- issue_email_address (an address under a held apex, mapped to the requester's principal) ---


def _live_issue_email_address() -> Any:
    """Resolve `physical.email_route.fulfil_issue_email_address`. Lazy + behind an indirection, so a test
    can monkeypatch it."""
    from physical.email_route import (  # noqa: PLC0415 — live-only, intentionally lazy
        fulfil_issue_email_address,
    )

    return fulfil_issue_email_address


@tool("issue_email_address")
def issue_email_address(ctx: Any, *, request: dict, request_book: str, request_channel: Any,
                        committed_at: Optional[str] = None) -> dict:
    """Fulfil ONE APPROVED `issue_email_address` request — file an `email_route` mapping the asked-for
    address to the REQUESTER's principal, under a held apex that has that mail_domain enabled — and settle
    the leaf `done` with the issued address in its `result`.

    THE SAME SHAPE `retire_domain` HAD: `physical.email_route.fulfil_issue_email_address` had no non-test
    caller and no tool, while `ops/issue-email.py issue` reached the record directly, ungoverned. The record
    now has ONE author (`physical.commission.commission_email_route`) which both paths call; this tool is
    what makes the GOVERNED one reachable.

    THE TWO BOOKS ARE PASSED SEPARATELY, and they are not the same book. The `email_route` and `held_domain`
    records live in the custodian's ch1 INVENTORY book; the request leaf lives in a ch2/ch4 REQUEST book at
    different coordinates. Passing one book for both — which is what the fulfilment's single-book default
    would have meant here — is silently wrong either way round: with the request book, there are no held
    apexes and every issuance refuses as "not email-enabled"; with the inventory book, there is no leaf to
    settle and the operator's ask stays pending forever behind a route that was actually filed.

    THE PRINCIPAL IS NOT AN ARGUMENT. The address maps to the requester's own principal, taken by the
    fulfilment from the LIVE leaf's `requester` — an authenticated fact about who filed, not a value anyone
    chose. `issue_email_address` has a CLOSED params shape (`local_part` + `mail_domain`, enforced at build
    by `physical.requests`), so there is no field through which an ask could name someone else's principal,
    and this tool adds no parameter that would reopen one.

    `params`:
      - `request`             : the `issue_email_address` request, the WHOLE request as read when it was approved: the leaf
                                is RE-READ and must still ask for the same                         [required]
      - `request_book` / `request_channel` : the request book holding the leaf                     [required]
      - `committed_at`        : ISO timestamp (default now)                                        [optional]

    Emits `{"tool", "status": "done"|"failed"|"routed", "uuid", "address", "result", "reason"}`. A GATE
    failure returns `routed` and NEVER raises; a refusal from the fulfilment (an un-enabled mail_domain, the
    redirection wall) is `failed` with the refusal as its reason."""
    from .deploy import _deploy_cfg, open_inventory_book  # noqa: PLC0415 — the shared inventory resolver

    def routed(reason: str, **extra: Any) -> dict:
        return {"tool": "issue_email_address", "status": "routed", "reason": reason, **extra}

    _stack, book, live, gate_error = read_live_leaf(
        ctx, tool="issue_email_address", request=request, request_book=request_book,
        request_channel=request_channel, kind="issue_email_address",
        needs_book_because="an address issued with no leaf to settle leaves the operator's ask pending "
                           "forever behind a route that was actually filed",
        wrong_kind_because="this tool issues an email address under a held apex and nothing else")
    if gate_error:
        return routed(gate_error)
    uuid = request["uuid"]
    if not (live.get("requester") or "").strip():
        return routed(f"issue_email_address {uuid!r} names no requester on the live leaf — the address maps "
                      f"to the requester's own principal, so there is nobody to map it to", uuid=uuid)

    inventory = open_inventory_book(_deploy_cfg(ctx), ctx, purpose="email-route")
    now = committed_at or _now_iso()
    try:
        route = _live_issue_email_address()(inventory, live, signer=ctx.signer, committed_at=now,
                                            request_book=book)
    except Exception as exc:  # noqa: BLE001 — a refusal is an answer, never a traceback out of a tool
        reason = (f"issue_email_address {uuid!r} was refused or failed ({type(exc).__name__}: {exc}) — "
                  f"no route was filed")
        try:
            book.update_request_status(uuid, "failed", created_at=request["created_at"], signer=ctx.signer,
                                       committed_at=now, result={"error": str(exc)},
                                       expect_status=live.get("status"))
        except Exception:  # noqa: BLE001
            reason += " The leaf could not be settled and is left as it was."
        return {"tool": "issue_email_address", "status": "failed", "uuid": uuid, "address": None,
                "result": None, "reason": reason}

    # The fulfilment settles the leaf `done` itself (on `request_book`), carrying the issued address.
    return {"tool": "issue_email_address", "status": "done", "uuid": uuid,
            "address": route.get("address"), "result": route,
            "reason": (f"issued {route.get('address')} → {route.get('principal')} under held apex "
                       f"{route.get('root_domain')} (action={route.get('action')})")}


# ---- update_whoami: a person's own identity change (docs/directory-and-team-roles-plan.md §2.4, A4) ----------

UPDATE_WHOAMI_KIND = "update_whoami"

#: The sentences a SELF-PUBLISHED profile update declines with (organization plan, "Profiles, self-published",
#: decided 2026-12-07). They go on the PUBLIC request leaf for the person's room to show, so they name a category,
#: never a value: "a name or email change" says neither which name nor which email.
SELF_PUBLISH_DECLINES = {
    "name_or_email": "a name or email change goes to your custodian",
    "custodian_fields": "status and projects are your custodian's to change, not part of your profile",
    "not_profile": "only your profile fields can be published by yourself; your custodian decides the rest",
    "agent": "an agent never publishes a person's profile; your custodian decides",
    "retired_machine": "this machine is retired, so it cannot publish your profile; your custodian decides",
    "not_yours": "a person publishes only their own profile; your custodian decides",
    "not_active": "only an active person's own address can publish their profile; your custodian decides",
    "stale": "your profile changed since this update was made; make it again against the current one",
    "malformed": "this profile update could not be read as one; your custodian decides",
    "mismatch": "the update in your book is not the one this request names; your custodian decides",
    "not_root": "only your root address or one of your machines can publish your profile; your custodian decides",
    "first_revoked": "your first address is no longer active, so your custodian decides",
    "not_workstation": "this machine is not marked as a workstation, so your custodian decides",
    "too_large": "this profile update is larger than 64 KB; make it smaller",
    "invalid": "this profile update has a field in a shape your profile does not take; your custodian decides",
}


def self_publish_decline(raw: bytes) -> Optional[str]:
    """The key of `SELF_PUBLISH_DECLINES` that keeps the sealed proposal `raw` from being SELF-PUBLISHED, or None when
    every field it changes is a profile field (`content.directory_identity.PROFILE_FIELDS`, `role` included).

    Read from the proposal's own bytes, BEFORE the shape check, so a proposal that also carries a field no proposal
    may carry (`email_confirmed`, `status`, `projects`) is still told the right sentence. ANY field outside the
    profile declines the WHOLE proposal: there is no partial application. A name (`first_name`, `last_name`,
    `full_name`), `email` or `email_confirmed` is the custodian's, even when its value is unchanged (the decision:
    "name and email should not change automatically"); so are `status` and `projects`."""
    from content import directory_identity as di  # noqa: PLC0415
    try:
        doc = json.loads(raw)
    except Exception:  # noqa: BLE001
        return "malformed"
    changes = doc.get("changes") if isinstance(doc, dict) else None
    if not isinstance(changes, dict) or not changes:
        return "malformed"
    outside = set(changes) - set(di.PROFILE_FIELDS)
    if not outside:
        return None
    if outside & (set(di.NAME_FIELDS) | {"email", "email_confirmed"}):
        return "name_or_email"
    if outside & {"status", "projects"}:
        return "custodian_fields"
    return "not_profile"


def _same_email(a: Any, b: Any) -> bool:
    """Two emails compare NORMALISED (`content.addresses.normalize_email`: trimmed, lower-cased, a display-name
    wrapper stripped), as the directory's own index does. Both absent is the same; one absent is not. An address
    that does not normalise compares by its trimmed, lower-cased text."""
    from content.addresses import normalize_email  # noqa: PLC0415
    if not a and not b:
        return True
    if not a or not b:
        return False

    def norm(x: Any) -> str:
        try:
            return normalize_email(str(x))
        except ValueError:
            return str(x).strip().lower()
    return norm(a) == norm(b)


#: Address-row `device` labels that mark a SERVICE key bound to a person's identity (a release signer, a drive), not
#: the person. Such a row never self-publishes the person's profile.
SERVICE_DEVICE_LABELS = frozenset({"releaser", "release", "service", "drive", "server", "bot", "agent", "ci"})
#: The labels a MACHINE address's row may carry that say a service holds the key, so no person sits at it.
SERVICE_LABELS = SERVICE_DEVICE_LABELS | {"hands", "custodian"}
#: The `via` of an identity row that can be the person's ROOT: bound when THEY joined (`join`), or when they joined
#: through an invite naming a person the custodian made first (`invite`). `backfill` (a 1.x migration),
#: `custodian` and `request` rows were added by someone else's hand.
ROOT_VIAS = ("join", "invite")
#: The largest sealed proposal `update_whoami` reads (bytes). A profile is a few paragraphs and some links; anything
#: bigger is refused before any write, on both paths.
MAX_PROPOSAL_BYTES = 64 * 1024


def _identity_root(identity: dict) -> Optional[str]:
    """The person's ROOT — the address that keys their identity — computed ONCE from the identity document, or None
    when it has none that qualifies. The identity carries no "root" flag, so this is the strictest test its data
    supports: the FIRST address row (`addresses[0]`, the address bound when the identity got one; rows are never
    deleted, so it is stable), bound `via` join or invite (`ROOT_VIAS`, the person joining), with no service `device`
    label (`SERVICE_DEVICE_LABELS`). Machine and agent records NEVER define the root: `register_machine` does not
    check that a record's `person` is the root, so a machine keyed by a later row proves nothing about it."""
    rows = identity.get("addresses") or []
    first = rows[0] if rows and isinstance(rows[0], dict) else None
    if first is None or not first.get("address") or first.get("via") not in ROOT_VIAS:
        return None
    if str(first.get("device") or "").strip().lower() in SERVICE_DEVICE_LABELS:
        return None
    return first["address"]


def _root_refusal(identity: dict, records: list, filer_person: str) -> Optional[str]:
    """None when `filer_person` (the requester itself for an identity address; the machine record's `person` for a
    machine filer) IS the person's root (`_identity_root`), and no machine or agent record is keyed by any OTHER
    address of this identity; else why not. A machine keyed by a non-root row is a disagreement: nothing of that
    identity self-publishes until the custodian sorts it out."""
    from content import directory_machine as dm  # noqa: PLC0415
    root = _identity_root(identity)
    if root is None:
        return "an identity whose first address is not a root bound by the person joining (or carries a service label)"
    rows = identity.get("addresses") or []
    keyed = {str(r.get("person")) for r in records
             if r.get("ytype") in (dm.MACHINE_YTYPE, dm.AGENT_IDENTITY_YTYPE)
             and any(dm.same_address(r.get("person"), a.get("address")) for a in rows)}
    if any(not dm.same_address(k, root) for k in keyed):
        return "an identity with a machine or agent keyed by an address that is not its root"
    if not dm.same_address(filer_person, root):
        return "not the person's root (the first address bound when they joined)"
    return None


def _whoami_filer(people: Any, records: list, requester: str, handle: str, *, root_only: bool = False) -> tuple:
    """WHO filed an `update_whoami`, read from the directory: `(who, sources, None)` when `requester` is the person's own
    address, else `(None, None, (reason, decline_key))`.

    `who` is `IdentityDirectory.resolve` of the address that keys the person here (`who["address"]`, the actor a
    self-published version records). `sources` are the rows whose principal books may hold the proposal, in the order
    they are read: `[(row, decline_key_or_None)]`, the key being why a proposal found THERE is not self-published. Two
    shapes of "the person themself":
      * an ACTIVE address in the person's identity (their root, bound when they joined), as before M1: its own book; or
      * M1 (O16): an ACTIVE address of an ACTIVE machine of the person (`content.directory_machine` records, whose
        `person` is the root). The proposal is in the ROOT's principal book, or in the machine address's OWN, where that
        machine's Reading Room seals it. Its own book self-publishes only from an interactive WORKSTATION (decided
        2026-12-23), never under a service label: a person sits there. The machine address is judged by its own row when it has one: not active
        is refused, and a first address that is not active only takes its own book, and self-publishing, away.
    REFUSED: an agent's address (any `agent_identity` record of any status claims it: an address that was ever an
    agent's stays one), an address of a RETIRED machine (or retired on its machine), and an address of another
    person or of nobody. `records` is `directory_records(db, addresses=[requester])`.

    `root_only` (SELF-PUBLISH): only the person's ROOT (`_identity_root`, computed once from the identity) or an
    active machine address of a machine whose `person` IS that root; never a service key, a backfilled row, a device
    the custodian added, or a machine keyed by any of those (`_root_refusal`). The custodian path keeps any active
    row."""
    from content import directory_machine as dm  # noqa: PLC0415
    from content import machine_seat  # noqa: PLC0415

    from .seat_keys import own_row, owned_by  # noqa: PLC0415
    own = None                                         # a machine address's own row, when it is not the root itself

    def refuse(reason: str, key: str) -> tuple:
        return None, None, (reason, key)

    def holds(addresses: Any) -> bool:
        return any(dm.same_address(a, requester) for a in addresses or ())

    recs = [r for r in records or () if isinstance(r, dict)]
    if any(r.get("ytype") == dm.AGENT_IDENTITY_YTYPE and dm.same_address(r.get("address"), requester) for r in recs):
        return refuse(f"{requester} is an agent's address in the directory — an agent never changes a person's "
                      f"identity; nothing was written", "agent")
    machines = [r for r in recs if r.get("ytype") == dm.MACHINE_YTYPE and holds(dm.machine_addresses_of(r))]
    if machines:
        live = [m for m in machines if m.get("status") == "active" and holds(dm.machine_addresses_of(m, active_only=True))]
        if not live:
            return refuse(f"{requester} is an address of a retired machine (or retired on its machine) — it changes "
                          f"no one's identity; nothing was written", "retired_machine")
        person = live[0].get("person")
        if len({str(m.get("person")) for m in live}) != 1 or not isinstance(person, str):
            return refuse(f"{requester} is claimed by more than one person's machine — nothing was written",
                          "not_yours")
        who = people.resolve(person)
        if who is None or who["handle"] != handle:
            return refuse(f"{requester} is a machine address of someone other than {handle} — a person changes "
                          f"only their own identity; nothing was written", "not_yours")
        # `person` is only the key a machine is filed under: whose it is, is its owner (as in `identity_refusal_coded`)
        if not all(owned_by(people, m, handle) for m in live):
            return refuse(f"{requester} is on a machine that is not {handle}'s — a person changes only their own "
                          f"identity; nothing was written", "not_yours")
        if root_only:
            why = _root_refusal(who["identity"], recs, person)
            if why:
                return refuse(f"{requester} is on a machine keyed by {person}, which is {why} — only the person's "
                              f"root or a machine keyed by it self-publishes; nothing was written", "not_root")
        address = person
        if not dm.same_address(person, requester):
            own = own_row(people, person, requester)
        if own is not None and own["handle"] != handle:
            return refuse(f"{requester} is an address of someone other than {handle} in this directory — nothing was "
                          f"written", "not_yours")
        if own is not None and own["status"] != "active":
            return refuse(f"{requester} is {own['status']} — only an active address may change its identity; nothing "
                          f"was written", "not_active")
        if own is not None and root_only and who["status"] != "active":
            return refuse(f"{person}, the first address of {handle}, is {who['status']} — their other machines no "
                          f"longer self-publish; nothing was written", "first_revoked")
    else:
        who = people.resolve(requester)
        if who is None or who["handle"] != handle:
            return refuse(f"{requester} is not an address of {handle} in this directory — a person changes only "
                          f"their own identity; nothing was written", "not_yours")
        if root_only:
            why = _root_refusal(who["identity"], recs, requester)
            if why:
                return refuse(f"{requester} is {why} — only the person's root or an active machine address of "
                              f"theirs self-publishes; nothing was written", "not_root")
        address = requester
    if own is None and who["status"] != "active":
        return refuse(f"{address} is {who['status']} — only an active address may change its identity; nothing "
                      f"was written", "not_active")
    if who["identity"].get("status", "active") != "active":
        return refuse(f"{handle} is {who['identity']['status']} — a person who is not active cannot change their "
                      f"identity; nothing was written", "not_active")
    rows = who["identity"]["addresses"]

    def row_of(a: str) -> dict:
        return next(r for r in rows if r["address"] == a)
    sources = [(row_of(address), None)] if who["status"] == "active" else []
    if own is not None:
        # never a book a revoked address could write: not the first address's, nor its own when the two share one
        closed = [_book_coords(r) for r in rows if r.get("status") != "active"]
        mine = row_of(requester)
        if _book_coords(mine) not in closed:
            sits = (machine_seat.is_interactive_address(recs, requester)
                    # SAID to be one: a record from before machine 1.3.0 names no kind, and only READS as a workstation
                    and all(r.get("kind") == "workstation" for r in machine_seat.machines_listing(recs, requester))
                    and str(own.get("device") or "").strip().lower() not in SERVICE_LABELS)
            sources.append((mine, None if sits else "not_workstation"))
    return who, sources, None


def _book_coords(row: dict) -> Optional[tuple]:
    """`(uuid, channel)` of an address row's principal book, or None when it records none."""
    pb = row.get("principal_book") or {}
    return (str(pb["uuid"]), str(pb.get("channel"))) if pb.get("uuid") else None


def _find_proposal(stack: Any, sources: list, digest: str, learn_key: Any = None) -> dict:
    """The sealed proposal `digest` names, from the first of `sources` (`_whoami_filer`) whose principal book holds it:
    `{raw, book, root, coords, decline}`, `root` being the anchored root it was read at; else `{reason, decline?}`. One
    book that cannot be read, or that holds another proposal, never hides the one that was asked for in the next."""
    from content import directory_identity as di  # noqa: PLC0415

    from .onboarding import _open_settled  # noqa: PLC0415
    seen, books, unread, other, large = set(), 0, None, False, None
    for row, decline in sources:
        pb = row.get("principal_book") or {}
        if not pb.get("uuid"):
            continue
        books += 1
        try:
            coords = (pb["uuid"], int(pb["channel"]))
            if coords in seen:
                continue
            seen.add(coords)
            if learn_key is not None:
                learn_key(coords[0])
            book, root = _open_settled(stack, *coords)
            raw = book.retrieve(di.PROPOSAL_PATH) if book.has_path(di.PROPOSAL_PATH) else None
        except Exception as exc:  # noqa: BLE001
            unread = type(exc).__name__
            continue
        if raw is None:
            continue
        if len(raw) > MAX_PROPOSAL_BYTES:
            large = len(raw)
        elif di.proposal_digest(raw) != digest:
            other = True
        else:
            return {"raw": raw, "book": book, "root": root, "coords": coords, "decline": decline}
    if not books:
        return {"reason": "the requester has no principal book on record to read the proposal from — nothing was "
                          "written", "decline": "malformed"}
    if unread is not None:                             # it may be in the book that could not be read: no verdict
        return {"reason": f"could not read the proposal ({unread}) — nothing was written"}
    if large is not None:
        return {"reason": f"the proposal is {large} bytes, over the {MAX_PROPOSAL_BYTES}-byte cap — nothing was "
                          f"written", "decline": "too_large"}
    if other:
        return {"reason": "the proposal in the requester's book is not the one this request names (sha256 differs) — "
                          "nothing was written", "decline": "mismatch"}
    return {"reason": "no proposal in the requester's principal book — nothing was written", "decline": "mismatch"}


@tool("update_whoami")
def update_whoami(ctx: Any, *, request: dict, request_book: str, request_channel: Any, directory: dict,
                  deployment: dict, committed_at: Optional[str] = None, self_publish: bool = False,
                  live_book: Any = None, learn_key: Any = None) -> dict:
    """Fulfil ONE APPROVED `update_whoami`: apply the requester's sealed proposal to their identity in the
    directory, refresh their own `/identity.json` copies, and settle the leaf.

    POINTER-ONLY. The leaf (in a PUBLIC request book) carries the handle and the proposal's sha256; the
    proposal itself is read from the person's OWN principal books (`_find_proposal`, at `content.directory_identity
    .PROPOSAL_PATH`: the first address's, or the filing machine address's own), and must hash to exactly what the
    request names — what the custodian approved is that document and no other. Nothing personal is written back to the leaf: the result names the handle and the
    new identity's content address.

    WHO MAY FILE (`_whoami_filer`): the person's own active address in their identity (their root), or, under M1,
    an active address of one of their active machines. Never an agent, a retired machine, a revoked address, or
    another person.

    SELF-PUBLISH (`self_publish=True`; organization plan "Profiles, self-published", decided 2026-12-07). The
    autoapprover's narrow rule calls this with NO custodian in the loop. Everything above still holds, and the
    proposal's own bytes — the ones that hash to the leaf's digest — must change ONLY `PROFILE_FIELDS`
    (`self_publish_decline`), and one in a machine address's own book must come from a workstation: a name, the
    email, `email_confirmed`, `status` or `projects` declines the whole proposal, nothing is written, and the routed answer carries `decline`, a sentence the person's room can show
    (`SELF_PUBLISH_DECLINES`), so the custodian decides it by hand. An applied self-published version records the
    PERSON as `updated_by` (their root, the address that keys their identity), and the leaf's result carries
    `self_published: true` and `filed_by` (the root or machine address that filed it). The custodian path
    (`self_publish=False`) keeps names and email (`PROPOSABLE`) and records the custodian as `updated_by`.

    Refused (routed, nothing written) when: the leaf is not a live `update_whoami`; the requester is not the
    person's own active address (above); the proposal is missing, does not hash to the request's digest, or is not
    a well-formed proposal for that handle; it was made against an identity that has since changed (`based_on`).

    `directory` is `{uuid, channel}` of the deployment's directory book; `deployment` carries `genesis` and
    `deployment_name` (the same shape `join_accept` takes). `live_book`: the request book already open in the
    caller's process (the autoapprover's one writer), else it is opened here. `learn_key(book_uuid)`: called before a
    principal book is opened, for a process whose keyring was loaded before that book was made."""
    from content import directory_identity as di  # noqa: PLC0415
    from content import directory_machine as dm  # noqa: PLC0415

    from .onboarding import ConcurrentChange, _open_settled, _pinned_anchor  # noqa: PLC0415

    def routed(reason: str, *, decline: Optional[str] = None, **extra: Any) -> dict:
        out = {"tool": "update_whoami", "status": "routed", "reason": reason, **extra}
        if self_publish and decline:
            out["decline"] = SELF_PUBLISH_DECLINES[decline]
        return out

    stack, book, live, gate_error = read_live_leaf(
        ctx, tool="update_whoami", request=request, request_book=request_book,
        request_channel=request_channel, kind=UPDATE_WHOAMI_KIND,
        needs_book_because="an identity change whose request cannot be settled is a change nobody can audit",
        wrong_kind_because="this tool changes a person's identity in the directory, and nothing else",
        book=live_book)
    if gate_error:
        return routed(gate_error)
    uuid, created_at = request["uuid"], request["created_at"]
    now = committed_at or _now_iso()
    handle, requester = live.get("target"), live.get("requester")
    digest = (live.get("params") or {}).get("proposal_sha256")
    if not handle or not requester or not digest:
        return routed(f"update_whoami {uuid!r} lacks a handle, a requester or a proposal digest on the live leaf")
    try:
        d_book, d_ch = str(directory["uuid"]), int(directory["channel"])
        db, d_root = _open_settled(stack, d_book, d_ch)     # every check below reads THIS snapshot; the anchor pins it
        people = di.IdentityDirectory(di.databook_transport(db, signer=ctx.signer), key=db.key,
                                      genesis=deployment["genesis"], deployment=deployment["deployment_name"])
        records = list(dm.directory_records(db, addresses=[requester]))
        who, sources, refusal = _whoami_filer(people, records, requester, handle, root_only=self_publish)
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not open the directory ({type(exc).__name__}) — nothing was written")
    if refusal is not None:
        return routed(refusal[0], decline=refusal[1], uuid=uuid)
    found = _find_proposal(stack, sources, digest, learn_key)
    if "raw" not in found:
        return routed(found["reason"], decline=found.get("decline"), uuid=uuid)
    raw, pb, pb_root = found["raw"], found["book"], found["root"]
    if self_publish:
        if found["decline"] is not None:
            return routed(f"not self-published: {SELF_PUBLISH_DECLINES[found['decline']]} — nothing was written",
                          decline=found["decline"], uuid=uuid)
        # THE SELF-PUBLISH GATE, over the very bytes the digest names (never the leaf's own claims): any field
        # outside the profile routes the WHOLE proposal to the custodian.
        key = self_publish_decline(raw)
        if key is not None:
            return routed(f"not self-published: {SELF_PUBLISH_DECLINES[key]} — nothing was written", decline=key,
                          uuid=uuid)
    proposal = di.read_proposal(raw, handle=handle)
    if proposal is None:
        return routed("the proposal is not a well-formed proposal for this handle — nothing was written",
                      decline="malformed", uuid=uuid)
    if self_publish and not set(proposal["changes"]) <= set(di.PROFILE_FIELDS):   # belt and braces
        return routed("not self-published: a field outside the profile — nothing was written",
                      decline="not_profile", uuid=uuid)
    current = people.actant(handle)["identity"]["kuri"]
    if proposal["based_on"] != current:
        return routed("the identity has changed since this proposal was made — the person must propose again "
                      "against the current one; nothing was written", decline="stale", uuid=uuid)
    changes = dict(proposal["changes"])
    if "email" in changes and not _same_email(changes["email"], who["identity"].get("email")):
        changes["email_confirmed"] = False             # a new email is the person's word until confirmed
    # `updated_by`: a SELF-PUBLISHED version is the person's own word, so it names the address that keys their
    # identity (the root the proposal was read through; for a machine filer, the machine's `person`), decided
    # 2026-12-08: "record the person as updated_by". A custodian-approved one names the custodian, as before.
    actor = who["address"] if self_publish else (getattr(ctx.signer, "ss58_address", None) or "custodian")
    try:
        # the SHAPE of the document this would write, checked BEFORE the approval is recorded: a field the identity
        # type refuses routes here with nothing written, instead of failing after `in_progress`
        people.check_update(handle, actor=actor, now=now, request=uuid, **changes)
    except Exception as exc:  # noqa: BLE001
        return routed(f"the identity this would write fails validation ({type(exc).__name__}) — nothing was "
                      f"written", decline="invalid", uuid=uuid)
    # A leaf the narrow rule DECLINED carries `result.self_publish` (the sentence the room shows). Once the custodian
    # decides it, that note is overwritten, so the room stops saying "sent to your custodian". Overwritten, not
    # removed: the request book merges `result` key by key, and every other kind relies on that merge.
    prior = (live.get("result") or {}).get("self_publish") if isinstance(live.get("result"), dict) else None
    decided = ({"self_publish": {"outcome": "decided_by_custodian"}}
               if prior is not None and not self_publish else {})

    try:
        book.update_request_status(uuid, GRANT_APPROVED_STATUS, created_at=created_at,
                                   signer=ctx.signer, committed_at=now, result=decided or None, expect_status=live.get("status"))
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not record the approval on request {uuid!r} ({type(exc).__name__}) — no change "
                      f"was made")
    base = {"tool": "update_whoami", "uuid": uuid, "handle": handle}
    try:
        people.update(handle, actor=actor, now=now, request=uuid, **changes)
        _pinned_anchor(db, d_root, signer=ctx.signer, now=now)
    except di.EmailInUse:
        result = {"handle": handle, "outcome": "refused", "reason": "the email already belongs to another person",
                  **decided}
        settled = _settle_leaf(book, uuid, created_at, "failed", ctx.signer, now, result, expect_status="in_progress")
        out = {**base, "status": "failed", "result": result, "reason": result["reason"]}
        if settled is not None:
            out["leaf_unsettled"] = settled
        return out
    except ConcurrentChange:
        result = {"handle": handle, "outcome": "failed", **decided,
                  "reason": "the directory changed while this was being applied; nothing of it landed — re-drive"}
        settled = _settle_leaf(book, uuid, created_at, "failed", ctx.signer, now, result, expect_status="in_progress")
        out = {**base, "status": "failed", "result": result, "reason": result["reason"]}
        if settled is not None:
            out["leaf_unsettled"] = settled
        return out
    except Exception as exc:  # noqa: BLE001
        from .onboarding import anchor_failure  # noqa: PLC0415
        result = {"handle": handle, "outcome": "failed",
                  "reason": anchor_failure(exc, f"the directory write failed ({type(exc).__name__})"),
                  **decided}
        settled = _settle_leaf(book, uuid, created_at, "failed", ctx.signer, now, result, expect_status="in_progress")
        out = {**base, "status": "failed", "result": result, "reason": result["reason"]}
        if settled is not None:
            out["leaf_unsettled"] = settled
        return out

    # The person's own copies: every principal book their active addresses record gets the new document, and
    # the applied proposal is unfiled from the requester's. Best-effort: the directory is the record.
    doc = people.identity(handle)
    copies, copy_failures = 0, []
    books = {(a["principal_book"]["uuid"], int(a["principal_book"]["channel"]))
             for a in doc["addresses"] if a.get("status") == "active" and (a.get("principal_book") or {}).get("uuid")}
    for b_uuid, b_ch in sorted(books):
        try:
            if (b_uuid, b_ch) == found["coords"]:
                b, b_root = pb, pb_root                    # pinned to the snapshot the proposal was read from
            else:
                if learn_key is not None:
                    learn_key(b_uuid)
                b, b_root = _open_settled(stack, b_uuid, b_ch)
            b.file_leaf(di.PRINCIPAL_IDENTITY_PATH, di.identity_bytes(doc), signer=ctx.signer,
                        ytype=di.IDENTITY_YTYPE)
            if b is pb and pb.has_path(di.PROPOSAL_PATH):
                pb.unfile_records([di.PROPOSAL_PATH])
            _pinned_anchor(b, b_root, signer=ctx.signer, now=now)
            copies += 1
        except Exception as exc:  # noqa: BLE001
            from .onboarding import AnchorRaised  # noqa: PLC0415
            copy_failures.append(type(exc).__name__ + (
                (" (landed)" if exc.landed else " (may have landed)") if isinstance(exc, AnchorRaised) else ""))
    # The PUBLIC leaf's result: the handle and counts only. Not the new identity's content address — it would be
    # the next proposal's public `based_on`, and nothing about the change belongs on this leaf.
    result = {"handle": handle, "outcome": "updated", "copies": copies, **decided}
    if self_publish:
        result["self_published"] = True                # applied by the standing rule, no custodian in the loop
        result["filed_by"] = requester                 # the filing address (root or machine); public on the leaf already
    if copy_failures:
        result["copies_deferred"] = copy_failures
    settled = _settle_leaf(book, uuid, created_at, "done", ctx.signer, now, result, expect_status="in_progress")
    out = {**base, "status": "done", "result": result,
           "reason": f"updated {handle}'s identity and refreshed {copies} copy(ies) of it"}
    if settled is not None:
        out["leaf_unsettled"] = settled
    return out



# ---- THE CHANNEL POOL (docs/namespaces-and-channel-pool-plan.md §7, option (a)) -------------------------------
#
# A channel enters the pool only if it NEVER held anything (no root, no root history, no arikuris — the chain
# says so, `MnembookClient.is_never_anchored`), so no link can point into it and no content is recycled. Its
# ledger registration is re-filed `pooled` under the project that released it, every field carried.
#
# THE ORDERING RULE, at release AND at reuse: take the WRITERS off (or, at reuse, claim the channel with our
# own writer seat) FIRST, and only then ask the chain whether anything was ever written. Checking first leaves a
# window in which a writer still seated could anchor content into a channel about to be pooled or handed on.
#
# REUSE IS OPT-IN (`create_book(use_pool=True)`), OFF BY DEFAULT. A reused channel keeps its book uuid, and a
# key-seal task left over from its former project (the autoapprover's `awaiting_seal` queue, `grant_book`
# reader seals) carries only `book_uuid` + `requester`; the sealer seals whatever key the keyring holds when it
# runs — after reuse, the NEW project's key — to the FORMER requester. Until seal tasks carry a key fingerprint
# checked at seal time (or release can see and void them), no unattended path reuses: release and list are
# safe now, reuse is for a caller that has checked there are no pending seals for the channels it takes.


def _signer_address(signer: Any) -> Any:
    return getattr(signer, "ss58_address", signer)


def _namespace_channels(reg_inv: Any) -> set:
    """The channels this ledger registers as NAMESPACES — never pooled, whatever a book record's role says."""
    if reg_inv is None or not hasattr(reg_inv, "list_namespace_registrations"):
        return set()
    # a failed read RAISES (callers refuse or skip): fail-open here would let a namespace be pooled
    return {r.get("channel_id") for r in reg_inv.list_namespace_registrations(include_retired=True)}


def _pooled_registrations(reg_inv: Any) -> list:
    """The ledger's pooled registrations, lowest channel first (namespaces excluded)."""
    if reg_inv is None or not hasattr(reg_inv, "list_book_registrations"):
        return []
    namespaces = _namespace_channels(reg_inv)
    regs = [r for r in reg_inv.list_book_registrations() if r.get("status") == "pooled"
            and isinstance(r.get("channel_id"), int) and r.get("book_uuid")
            and r["channel_id"] not in namespaces]
    return sorted(regs, key=lambda r: r["channel_id"])


def _carried(reg: dict) -> dict:
    """The optional fields a registration carries through a status change (plan §12) — its archive `lifecycle`
    and `history` (O17 R3) included, so a re-file never un-archives a book."""
    return {k: reg[k] for k in ("namespace_channel", "role", "origin_request", "origin_requester",
                                "name", "label", "description", "namespace_pending", "lifecycle", "history")
            if reg.get(k) is not None}


def _registration_like(reg: dict, *, status: str) -> dict:
    """`reg` re-built with a new status and every field it had — built BEFORE any chain change, so a record
    that cannot be built (a legacy registration with no owning id) refuses with nothing touched."""
    from physical.app_registry import build_book_registration, project_id_of  # noqa: PLC0415
    owner = project_id_of(reg)
    if not owner:
        raise ValueError(f"book {reg.get('book_uuid')!r}: its registration names no owning project")
    return build_book_registration(reg["book_uuid"], int(reg["channel_id"]), owner,
                                   purpose=reg.get("purpose") or "", status=status, **_carried(reg))


def _take_from_pool(stack: Any, reg_inv: Any, *, signer: Any, configurator: Any, seated: Any,
                    audit: list, place_under: Optional[int] = None) -> "Optional[tuple]":
    """Claim the first usable pooled channel and return (channel_id, book_uuid, the pooled registration), or
    None. EVERY per-channel failure is a reported `pool_skip`, never an exception out of create_book — one bad
    pooled channel must not stop every book being made.

    The claim, per channel, against a second fulfilment taking the same channel at the same time:
      1. this custodian is the channel's configurator (else the seat changes below cannot be signed);
      2. the channel has NO writer — a writer on a pooled channel is another claim in flight (or tampering);
      3. seat `seated` as its writer, then re-read: the writers must be EXACTLY [seated], else back off
         (take the seat off again) — of two racers at most one sees itself alone;
      4. only now, with no one else able to write, ask the chain whether it was ever anchored;
      5. clear its listeners and re-seat the triage reader.
    The claim happens BEFORE the key is minted (create_book's step 3), so a loser never overwrites a key.

    `place_under` (NS2a): the namespace channel the book is about to be placed in, or None for a book at the
    root. A pooled channel that sits under any OTHER parent on chain is skipped BEFORE it is claimed — with no
    namespace, that is every channel with a parent: a released channel keeps its parent (`release_channel`
    does not move it), and a book registered with no namespace while its channel sits under one would be
    governed by that namespace's admins without anything saying so. Moving it is a custodian's look-first act
    (`place_in_namespace` refuses the same), never a side effect of making a book."""
    client = getattr(stack, "mnembook", None)
    if client is None or not hasattr(client, "is_never_anchored"):
        return None
    me = _signer_address(signer)
    for reg in _pooled_registrations(reg_inv):
        cid, bk = reg["channel_id"], reg["book_uuid"]
        claimed = False
        try:
            parent_of = getattr(client, "channel_parent", None)       # absent on a pre-108 client: no parents
            parent = parent_of(cid) if parent_of is not None else None
            if parent not in (None, place_under):
                audit.append({"step": "pool_skip", "channel_id": cid,
                              "reason": "it sits under another namespace on chain"})
                continue
            if hasattr(client, "channel_configurator") and client.channel_configurator(cid) != me:
                audit.append({"step": "pool_skip", "channel_id": cid, "reason": "not configured by this custodian"})
                continue
            if client.channel_actants(cid):
                audit.append({"step": "pool_skip", "channel_id": cid, "reason": "a writer is already seated"})
                continue
            client.add_actant(cid, seated, signer=signer)
            claimed = True
            if list(client.channel_actants(cid)) != [seated]:
                raise RuntimeError("another fulfilment claimed this channel at the same time")
            if not client.is_never_anchored(cid):
                raise RuntimeError("the chain says it was anchored since it was pooled")
            for listener in list(client.channel_listeners(cid)):
                client.remove_listener(cid, listener, signer=signer)
            if hasattr(stack, "_grant_triage"):
                stack._grant_triage(cid, signer=signer, configurator=configurator)
            return cid, bk, reg
        except Exception as e:  # noqa: BLE001 — skip this channel, never wedge create_book
            if claimed:
                try:
                    client.remove_actant(cid, seated, signer=signer)
                except Exception:  # noqa: BLE001 — best effort; the audit says what happened
                    pass
            audit.append({"step": "pool_skip", "channel_id": cid, "reason": str(e)})
    return None


def _retire_pooled_copy(reg_inv: Any, reg: dict, *, signer: Any, committed_at: str) -> None:
    """Re-file the pooled copy under its OLD project as `retired` (the new owner's copy is already active)."""
    reg_inv.file_book_registration(_registration_like(reg, status="retired"), signer=signer,
                                   committed_at=committed_at)


@tool("release_channel")
def release_channel(ctx: Any, *, channel_id: Any, committed_at: Optional[str] = None,
                    inventory_book_uuid: Optional[str] = None, inventory_channel: Optional[Any] = None) -> dict:
    """Release a NEVER-USED channel into the pool (plan §7). The custodian's act; it signs.

    Refused — with nothing changed — when the channel has no ACTIVE registration in the ledger, is a namespace,
    is not configured by this custodian, or its registration cannot be re-filed. Then:
      1. its WRITERS come off, so nothing can be anchored from here on;
      2. the chain is asked whether it ever held anything (a root, a root history, an arikuri); if it did, the
         writers are put back and the release is refused — content is never recycled, such a channel is
         retired instead;
      3. its listeners come off and the registration is re-filed `pooled`, every field carried.

    Params: `channel_id` (int) and the optional ledger coords (`inventory_book_uuid` + `inventory_channel`,
    resolved like every ledger tool)."""
    from .reads import _ledger  # noqa: PLC0415
    try:
        if isinstance(channel_id, bool):
            raise ValueError
        cid = int(channel_id)
        if cid <= 0 or (isinstance(channel_id, float) and channel_id != cid):
            raise ValueError
    except (TypeError, ValueError):
        return {"tool": "release_channel", "status": "routed",
                "reason": f"channel_id must be a positive integer, got {channel_id!r}"}
    stack = getattr(ctx.stack, "raw", ctx.stack)
    _s, inv, routed, _stamp = _ledger(ctx, "release_channel", inventory_book_uuid=inventory_book_uuid,
                                      inventory_channel=inventory_channel)
    if routed:
        return routed

    def _refuse(reason: str) -> dict:
        return {"tool": "release_channel", "status": "routed", "reason": reason}

    regs = [r for r in inv.list_book_registrations() if r.get("channel_id") == cid]
    reg = next((r for r in regs if r.get("status") == "active"), None)
    if reg is None:
        state = regs[0].get("status") if regs else "unregistered"
        return _refuse(f"channel {cid} has no active registration in this ledger ({state}) — nothing to release")
    if reg.get("role") == "namespace" or cid in _namespace_channels(inv):
        return _refuse(f"channel {cid} is a namespace — a namespace is retired, never pooled")
    try:
        pooled = _registration_like(reg, status="pooled")
    except ValueError as e:
        return _refuse(f"channel {cid}: {e} — not released")
    client = getattr(stack, "mnembook", None)
    if client is None or not hasattr(client, "is_never_anchored"):
        return _refuse("this hand's chain client cannot tell whether the channel was ever used — not released")
    me = _signer_address(ctx.signer)
    try:
        if hasattr(client, "channel_configurator") and client.channel_configurator(cid) != me:
            return _refuse(f"channel {cid} is not configured by this custodian, so its seats cannot be "
                           f"cleared — not released")
        writers = list(client.channel_actants(cid))
    except Exception as e:  # noqa: BLE001
        return _refuse(f"channel {cid}: the chain could not be read ({e}) — not released")

    removed = {"actants": [], "listeners": []}
    try:
        for a in writers:
            client.remove_actant(cid, a, signer=ctx.signer)
            removed["actants"].append(a)
        never = client.is_never_anchored(cid)
    except Exception as e:  # noqa: BLE001 — put back the writers taken off; refuse
        for a in removed["actants"]:
            try:
                client.add_actant(cid, a, signer=ctx.signer)
            except Exception:  # noqa: BLE001
                pass
        return _refuse(f"channel {cid}: {e} — not released; writers restored: {removed['actants']}")
    if not never:
        not_back = []
        for a in removed["actants"]:
            try:
                client.add_actant(cid, a, signer=ctx.signer)
            except Exception:  # noqa: BLE001 — keep restoring the rest; name what did not come back
                not_back.append(a)
        tail = (f"; NOT restored, re-seat by hand: {not_back}" if not_back else "; its writers are back in place")
        return _refuse(f"channel {cid} has held content (a root, a root history or an arikuri) — it can be "
                       f"retired, never pooled{tail}")
    # FILE `pooled` BEFORE the listeners come off: a failed ledger write then leaves the channel with its
    # readers and an active record (writers off — said in the error), never a seatless channel still active.
    now = committed_at or _now_iso()
    inv.file_book_registration(pooled, signer=ctx.signer, committed_at=now)
    for listener in list(client.channel_listeners(cid)):
        client.remove_listener(cid, listener, signer=ctx.signer)
        removed["listeners"].append(listener)
    return {"tool": "release_channel", "status": "done", "channel_id": cid, "book_uuid": reg["book_uuid"],
            "from_project": reg.get("project_id"), "seats_cleared": removed}


# ---- archive_project / activate_project: a project's lifecycle (organization build plan O10, C1) -------------
# A project is its MANIFEST in its namespace's book (`/manifests/<project_id>.yobj`). Archiving or activating it
# changes ONE thing: the manifest's `status`, with a history entry (when, by whom, why, which request) that the
# room's Archived tab reads. It changes NO seat (but the custodian's own, for the length of the write, in
# a namespace where it has none: `_write_on_namespace`). DECISION (the operator, 2026-12-07): an archived project's
# ACL stays as it is — nobody is removed, nobody is added, writers stay writers, new writers are not refused, and there is
# nothing to put back on activate. What archiving changes is the project's VISIBILITY (the room hides it by its
# status), not who holds a seat on its books' channels. (C1 first built a seat-removing archive; it was reduced to
# this before it was ever used on a chain.)
#
# ORDER (mnem-build-loop §4b: a refusal fires BEFORE the one write):
#   1. every gate — the ask's shape, the configurator (a key this hand holds), the ledger, the project and its
#      namespace, the manifest, its status (a no-op is refused), the requester's authority and standing in the
#      identity directory, and a re-read of the manifest (a lost update is refused) — with nothing written;
#   2. the manifest with its new status + history entry, one anchor. A write that raises is decided by reading the
#      manifest back: if it landed (this act's own history entry is the last one), the act is done.
PROJECT_LIFECYCLE_TOOLS = ("archive_project", "activate_project")


def _project_lifecycle(ctx: Any, kind: str, *, requester: Any, configurator: Any, project_id: Any, reason: Any,
                       request_uuid: Optional[str], inventory_book_uuid: Optional[str],
                       inventory_channel: Any, committed_at: Optional[str], deployment: Optional[dict],
                       directory_status: Optional[Any]) -> dict:
    from physical import project_lifecycle as pl  # noqa: PLC0415 — pure, lazy
    from physical.app_registry import project_id_of  # noqa: PLC0415
    from physical.namespace_book import list_manifests  # noqa: PLC0415

    from .drive import _hand_addresses  # noqa: PLC0415
    from .reads import _ledger  # noqa: PLC0415 — call-time (cycle)
    from .restore import read_directory_status  # noqa: PLC0415

    archive = kind == "archive_project"
    to = pl.ARCHIVED if archive else pl.ACTIVE

    def routed(reason_: str, **extra: Any) -> dict:
        return {"tool": kind, "status": "routed", "reason": reason_ + " — nothing was written", **extra}

    # 1 · GATES. Nothing below writes until every one has passed.
    for name, val in (("requester", requester), ("configurator", configurator), ("project_id", project_id)):
        if not isinstance(val, str) or not val.strip():
            return routed(f"{kind} needs `{name}` as a non-empty string")
    try:
        pl.check_reason(reason)
    except ValueError as exc:
        return routed(str(exc))
    # The configurator is the custodian this hand signs as — never a value a caller can point elsewhere: it
    # authorizes the act (as `create_namespace` refuses, migration.py).
    hand = set(_hand_addresses(ctx))
    if configurator not in hand:
        return routed(f"configurator {configurator} is not a key this hand holds", code="not_custodian")
    stack, inv, refused, _stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                          inventory_channel=inventory_channel)
    if refused:
        return refused
    record = next((p for p in inv.list_projects() if project_id_of(p) == project_id), None)
    if record is None:
        return routed(f"no project {project_id!r} in the ledger")
    ns_ch = record.get("namespace_channel")
    if ns_ch is None:
        return routed(f"project {project_id!r} lives in no namespace, so it has no manifest to carry a status "
                      f"(C1 archives a project by its manifest in its namespace's book)")
    ns_ch = int(ns_ch)

    def read_manifest() -> Optional[dict]:
        ns_book, _reg = _namespace_book_of(stack, inv, ns_ch)
        found = next((m for m in list_manifests(ns_book) if m.get("project_id") == project_id), None)
        return None if found is None else {k: v for k, v in found.items() if k != "ytype_version"}

    try:
        manifest = read_manifest()
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not open namespace ch{ns_ch}'s book ({type(exc).__name__}: {exc})")
    if manifest is None:
        return routed(f"project {project_id!r} has no manifest in namespace ch{ns_ch}'s book")
    current = pl.manifest_status(manifest)
    if current == to:
        return routed(f"project {project_id!r} is already {current}", code="no_change")
    # AUTHORITY: the project's owner, or the custodian (any key this hand holds). An admin of the project's
    # namespace may file too once namespace roles exist (plan A3/A4); until then such an ask is the custodian's to
    # approve and run by hand, and this tool is only reached on a human approval (both kinds are non-delegable).
    if requester != manifest.get("owner") and requester not in hand:
        return routed(f"{requester} is neither the owner of project {project_id!r} ({manifest.get('owner')}) nor "
                      f"the custodian; a namespace admin's authority arrives with plan A4", code="not_authorized")

    # STANDING in the identity directory (`restore.read_directory_status`): None = no directory to consult.
    standing_of = directory_status or read_directory_status
    checked = bool(deployment) and requester not in hand       # a hand key is never looked up, so nothing is read
    try:
        if checked:
            mb = stack.mnembook
            genesis = deployment.get("genesis") or (mb.genesis_hash() if hasattr(mb, "genesis_hash") else None)
            # A HAND KEY is the custodian's own and is never looked up: it is not a person in the directory, and
            # its standing there (absent, or retired with an old device) does not bind the custodian. By design.
            st = standing_of(stack=stack, address=requester, deployment=deployment, genesis=str(genesis))
            if st is not None and st != "active":
                return routed(f"the requester {requester} is {st} in the identity directory, not active",
                              code="requester_not_active")
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read the identity directory ({type(exc).__name__})")

    # LOST UPDATE: the manifest must still be what was read at the start (a `create_book` adding a book in
    # between would otherwise be overwritten).
    try:
        if read_manifest() != manifest:
            return routed("the manifest changed during the act, re-run", code="manifest_changed")
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not re-read the manifest ({type(exc).__name__})")

    # THE NAMESPACE'S BOOK must be one this hand may write in.
    try:
        refused = _namespace_act_refusal(stack.mnembook, inv, ns_ch, _signer_address(ctx.signer))
    except Exception as exc:  # noqa: BLE001
        refused = f"could not read who may write in namespace ch{ns_ch} ({type(exc).__name__})"
    if refused:
        return routed(refused, code="namespace_not_writable")

    # 2 · THE MANIFEST: the new status and its history entry, one anchor. Nobody's seat changes; the custodian is
    # on the namespace for the length of the write when it holds no seat there.
    now = committed_at or _now_iso()
    base = {"tool": kind, "project_id": project_id, "namespace_channel": ns_ch, "from": current, "to": to,
            "directory_checked": checked}
    new = pl.transition(manifest, to, at=now, by=requester, reason=reason, request=request_uuid)
    entry = new["history"][-1]
    try:
        written = _write_on_namespace(
            stack, inv, ns_ch,
            lambda: _write_namespace_records(stack, inv, ns_ch, signer=ctx.signer, committed_at=now, manifest=new),
            signer=ctx.signer, audit=[], committed_at=now)
    except Exception as exc:  # noqa: BLE001
        # a seat that did not come off is said whole, whatever became of the write
        left = f". {exc}" if isinstance(exc, NamespaceSeatLeft) else ""
        # DECIDED BY THE READ-BACK, NOT BY THE RAISE: a write that landed and then lost its socket is a write.
        stored: dict = {}
        try:
            stored = read_manifest() or {}
            write_landed = (pl.manifest_status(stored) == to and (stored.get("history") or [None])[-1] == entry)
        except Exception:  # noqa: BLE001
            write_landed = None
        if write_landed:
            return {**base, "status": "done", "manifest": None, "anchor": None, "history_entry": entry,
                    "committed_at": now,
                    "warning": f"the manifest write raised ({type(exc).__name__}) but the manifest reads back "
                               f"{to} with this act's history entry, so the act stands{left}"}
        if write_landed is None:
            return {**base, "status": "failed", "history_entry": entry,
                    "reason": f"the manifest write raised ({type(exc).__name__}) and it could not be read back. "
                              f"Read the manifest: if it says {to} with this history entry the act is done; if "
                              f"not, re-run{left}"}
        now_status = pl.manifest_status(stored)
        return {**base, "status": "failed", "history_entry": entry,
                "reason": f"this act's manifest write did not land ({type(exc).__name__}); the manifest now reads "
                          f"{now_status}" + (" — re-run" if now_status == current else
                                              " (another act changed it) — check its history before re-running")
                          + left}
    return {**base, "status": "done", "manifest": written.get("manifest"), "anchor": written.get("anchor"),
            "history_entry": entry, "committed_at": now}


@tool("archive_project")
def archive_project(ctx: Any, *, requester: str, configurator: str, project_id: str, reason: str,
                    request_uuid: Optional[str] = None, inventory_book_uuid: Optional[str] = None,
                    inventory_channel: Any = None, committed_at: Optional[str] = None,
                    deployment: Optional[dict] = None, directory_status: Optional[Any] = None) -> dict:
    """Fulfil an approved `archive_project` request: the project's manifest goes `active` → `archived`.

    ONLY the manifest's `status` changes, with a history entry (when, by whom, why, which request) that the
    room's Archived tab reads. NO seat changes: every writer and reader keeps the seat they hold, nobody is added,
    and a writer may still be seated while the project is archived (the operator, 2026-12-07). Archiving hides the
    project; it does not lock it. Nothing is deleted.

    `params`: `requester` (who filed: the manifest's `owner`, or the custodian), `configurator` (the custodian's
    ss58 — refused unless it is a key this hand holds), `project_id`, `reason` (non-empty, ≤ 500 characters),
    `request_uuid`, `inventory_book_uuid` / `inventory_channel` (the ch1 ledger, as `create_project` takes them),
    `committed_at`, `deployment` (names the identity directory: `directory_databook`, `directory_model`,
    `deployment_name`, `genesis`; without it no directory is consulted and `directory_checked` is false) and
    `directory_status` (a seam, default `restore.read_directory_status`). A requester who is not active in the
    directory is refused.

    Emits `{"tool", "status": "done"|"failed"|"routed", "project_id", "namespace_channel", "from", "to",
    "directory_checked", "manifest", "anchor", "history_entry", "committed_at"}`. A gate refusal (a bad ask, a
    no-op, an unauthorised requester, a manifest that changed during the act, `namespace_not_writable`: a namespace whose book this hand may not write in,
    such as a sealed one) is `routed` with nothing written;
    a manifest write that does not land is `failed`."""
    return _project_lifecycle(ctx, "archive_project", requester=requester, configurator=configurator,
                              project_id=project_id, reason=reason, request_uuid=request_uuid,
                              inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
                              committed_at=committed_at, deployment=deployment,
                              directory_status=directory_status)


@tool("activate_project")
def activate_project(ctx: Any, *, requester: str, configurator: str, project_id: str, reason: str,
                     request_uuid: Optional[str] = None, inventory_book_uuid: Optional[str] = None,
                     inventory_channel: Any = None, committed_at: Optional[str] = None,
                     deployment: Optional[dict] = None, directory_status: Optional[Any] = None) -> dict:
    """Fulfil an approved `activate_project` request: the project's manifest goes `archived` → `active`.

    ONLY the manifest's `status` changes, with a history entry. NO seat changes: archiving took none, so there is
    nothing to put back, and the project's seats are exactly as they are now. Same params and result shape as
    `archive_project`."""
    return _project_lifecycle(ctx, "activate_project", requester=requester, configurator=configurator,
                              project_id=project_id, reason=reason, request_uuid=request_uuid,
                              inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
                              committed_at=committed_at, deployment=deployment,
                              directory_status=directory_status)


# ---- archive / activate: a BOOK's or a NAMESPACE's lifecycle (organization build plan O17, R3) ------------------
# Archiving moved from projects to a book or a namespace (O17). The state is the `lifecycle` (+ `history`) on the
# thing's REGISTRATION in the custodian's ch1 ledger: a book's `book_registration`, a namespace's
# `namespace_registration` (`physical.archive_lifecycle`: a separate field from the registration's own `status`).
# O10 AS AMENDED: archiving changes ONLY the lifecycle and the visibility. Every seat stays as it was (no actant or
# listener is added or removed; the custodian alone is on a namespace it has no seat on for the length of its own
# write there, `_write_on_namespace`), nothing is deleted, and activating has
# nothing to restore. The room hides archived ones by default behind an Archived tab (O11); the ledger reads leave
# them out of default listings (`reads.list_books` / `list_namespaces`, `include_archived`).
#
# NAMING: one tool per request kind, `archive` and `activate`, each taking the `scope` (book | namespace) the ask
# carries — the tool name IS the request kind, as every other fulfilment tool here (`archive_project` included),
# so a dispatcher routes the approved request to the tool of its own name with its params as they are, and one
# gate sequence serves both scopes instead of four tools drifting apart.
#
# WHO MAY FILE: an ACTANT of the namespace that holds the book (a book), or of the namespace's own channel or its
# parent's (a namespace), read from the chain the way R1's placement reads it (`channel_actants`), and a PERSON in
# the identity directory (an agent is never an actant of a namespace channel, Q2). The custodian (any key this hand
# holds) always may, and is never looked up. A chain read that fails refuses; so does a directory that cannot be
# read. With no directory configured for the deployment, nobody but the custodian can be shown to be a person, so
# only the custodian may (fail-closed, as placement).
#
# ORDER (mnem-build-loop §4b: every refusal fires BEFORE the one write):
#   1. every gate — the ask's shape, the configurator (a key this hand holds), the ledger, the registration (active
#      as a registration), its lifecycle (a no-op is refused), the requester's standing and kind in the directory,
#      the chain seats that authorise them, and a re-read of the registration (a lost update is refused);
#   2. the registration re-filed with its new lifecycle + history entry, one anchor. A write that raises is decided
#      by reading the registration back: if it landed (this act's own history entry is the last one), it is done;
#   3. (R3b) once the ledger reads as done, the state copied into the holding namespace book's `children/` entry,
#      then — a namespace only — into its OWN book's `/lifecycle.yobj` (`_mirror_archive_state`, below). Either
#      failing leaves the act `done`, that copy `pending` (`children_entry` / `own_record`).
ARCHIVE_TOOLS = ("archive", "activate")


def _archive_act(ctx: Any, kind: str, *, requester: Any, configurator: Any, scope: Any, reason: Any,
                 book_uuid: Any, path: Any, request_uuid: Optional[str], inventory_book_uuid: Optional[str],
                 inventory_channel: Any, committed_at: Optional[str], deployment: Optional[dict],
                 requester_directory: Optional[Any]) -> dict:
    from physical import archive_lifecycle as al  # noqa: PLC0415 — pure, lazy
    from physical.app_registry import validate_namespace_path  # noqa: PLC0415

    from ..placement import read_requester_directory  # noqa: PLC0415
    from .drive import _hand_addresses  # noqa: PLC0415
    from .reads import _ledger  # noqa: PLC0415 — call-time (cycle)

    to = al.TARGET[kind]

    def routed(reason_: str, **extra: Any) -> dict:
        return {"tool": kind, "status": "routed", "reason": reason_ + " — nothing was written", **extra}

    # 1 · GATES. Nothing below writes until every one has passed.
    for name, val in (("requester", requester), ("configurator", configurator)):
        if not isinstance(val, str) or not val.strip():
            return routed(f"{kind} needs `{name}` as a non-empty string")
    if scope not in al.SCOPES:
        return routed(f"{kind} needs `scope` as one of {list(al.SCOPES)} (got {scope!r})")
    key_name, key, other = (("book_uuid", book_uuid, path) if scope == "book" else ("path", path, book_uuid))
    if other is not None:
        return routed(f"{kind} with scope {scope!r} takes `{key_name}` only, not both a book_uuid and a path")
    if not isinstance(key, str) or not key.strip() or key.strip() != key:
        return routed(f"{kind} with scope {scope!r} needs `{key_name}` as a non-empty string")
    if scope == "namespace":
        try:
            validate_namespace_path(key)
        except ValueError as exc:
            return routed(str(exc))
    try:
        al.check_reason(reason)
    except ValueError as exc:
        return routed(str(exc))
    # The configurator is the custodian this hand signs as — never a value a caller can point elsewhere.
    hand = set(_hand_addresses(ctx))
    if configurator not in hand:
        return routed(f"configurator {configurator} is not a key this hand holds", code="not_custodian")
    stack, inv, refused, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if refused:
        return refused
    named = f"book {key}" if scope == "book" else f"namespace {key}"

    def read_reg() -> tuple:
        """`(registration minus its ytype_version stamp, None)` or `(None, routed refusal)`."""
        if scope == "book":
            held = [r for r in inv.list_book_registrations() if r.get("book_uuid") == key]
            live = [r for r in held if r.get("status", "active") == "active"]
            if not held:
                return None, routed(f"no {named} is registered in this ledger", code="not_found")
            if not live:
                return None, routed(f"{named}'s registration is {held[0].get('status')}, not active; only a "
                                    f"registered book can be archived or activated", code="not_found")
        else:
            live = [n for n in inv.list_namespace_registrations() if n.get("path") == key]
            if not live:
                return None, routed(f"no ACTIVE {named} is registered in this ledger", code="not_found")
        if len(live) > 1:
            return None, routed(f"{named} is held by {len(live)} active registrations — repair the ledger first",
                                code="ambiguous")
        return {k: v for k, v in live[0].items() if k != "ytype_version"}, None

    try:
        reg, refusal = read_reg()
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not read the ledger ({type(exc).__name__})")
    if refusal:
        return refusal
    current = al.lifecycle_of(reg)
    if current == to:
        return routed(f"{named} is already {current}", code="no_change")

    # AUTHORITY: the custodian (any key this hand holds; never looked up), or a PERSON who is an actant of the
    # namespace holding the book / of the namespace's own channel or its parent's, read from the chain.
    channels = al.authority_channels(scope, reg)
    directory_checked = False
    if requester not in hand:
        try:
            standing, records = (requester_directory(requester) if requester_directory is not None else
                                 read_requester_directory(stack, requester, deployment, hand=frozenset(hand)))
        except Exception as exc:  # noqa: BLE001
            return routed(f"could not read the identity directory for {requester} ({type(exc).__name__})")
        directory_checked = records is not None or standing is not None
        if standing is not None and standing != "active":
            return routed(f"the requester {requester} is {standing} in the identity directory, not active",
                          code="requester_not_active")
        from physical.policy import requester_holder_kind  # noqa: PLC0415
        holder_kind = requester_holder_kind(records, requester)
        actants: dict = {}
        for c in channels:
            try:
                actants[c] = list(stack.mnembook.channel_actants(int(c)) or [])
            except Exception as exc:  # noqa: BLE001 — handed on as the refusal it is
                actants[c] = RuntimeError(type(exc).__name__)
        unread = [c for c in channels if isinstance(actants.get(c), BaseException)]
        why = al.authority_refusal(requester, channels, holder_kind=holder_kind, actants=actants)
        if why:
            return routed(why, code="chain_unreadable" if unread else "not_authorized")

    # LOST UPDATE: the registration must still be what was read at the start.
    try:
        again, refusal = read_reg()
    except Exception as exc:  # noqa: BLE001
        return routed(f"could not re-read the registration ({type(exc).__name__})")
    if refusal or again != reg:
        return routed(f"{named}'s registration changed during the act, re-run", code="registration_changed")

    # 2 · THE REGISTRATION: the new lifecycle and its history entry, one anchor. No seat is read or changed.
    now = committed_at or _now_iso()
    new = al.transition(reg, to, at=now, by=requester, reason=reason, request=request_uuid)
    entry = new["history"][-1]
    base = {"tool": kind, "scope": scope, key_name: key, "ledger": stamp, "from": current, "to": to,
            "channel_id": reg.get("channel_id"), "directory_checked": directory_checked}

    def write() -> Any:
        if scope == "book":
            inv.ensure_book_registration_type(signer=ctx.signer, committed_at=now)
            return inv.file_book_registration(new, signer=ctx.signer, committed_at=now)
        inv.ensure_namespace_registration_type(signer=ctx.signer, committed_at=now)
        return inv.file_namespace_registration(new, signer=ctx.signer, committed_at=now)

    try:
        written = write()
    except Exception as exc:  # noqa: BLE001
        # DECIDED BY THE READ-BACK, NOT BY THE RAISE: a write that landed and then lost its socket is a write.
        try:
            stored, _r = read_reg()
            stored = stored or {}
            landed = al.lifecycle_of(stored) == to and (stored.get("history") or [None])[-1] == entry
        except Exception:  # noqa: BLE001
            stored, landed = {}, None
        if landed:
            return {**base, "status": "done", "history_entry": entry, "committed_at": now,
                    "warning": f"the registration write raised ({type(exc).__name__}) but it reads back {to} "
                               f"with this act's history entry, so the act stands",
                    **_mirror_archive_state(stack, inv, scope, stored, signer=ctx.signer,
                                          committed_at=now)}
        if landed is None:
            return {**base, "status": "failed", "history_entry": entry,
                    "reason": f"the registration write raised ({type(exc).__name__}) and it could not be read "
                              f"back. Read it: if it says {to} with this history entry the act is done; if not, "
                              f"re-run"}
        now_is = al.lifecycle_of(stored)
        return {**base, "status": "failed", "history_entry": entry,
                "reason": f"this act's registration write did not land ({type(exc).__name__}); it now reads "
                          f"{now_is}" + (" — re-run" if now_is == current else
                                         " (another act changed it) — check its history before re-running")}
    kuri = written[0] if isinstance(written, tuple) and written else None
    # 3 · THE NAMESPACE BOOK'S COPY (R3b): only after the ledger reads as done. Its failure never undoes the act.
    return {**base, "status": "done", "record": kuri, "history_entry": entry, "committed_at": now,
            **_mirror_archive_state(stack, inv, scope, new, signer=ctx.signer, committed_at=now)}


# ---- the archive state where members can read it (O17 R3b) ------------------------------------------------------
# The ledger (ch1) is the custodian's book; a namespace's members cannot read it. So the state is ALSO copied into
# the `children/<channel>.yobj` entry the HOLDING namespace's own book keeps for the thing, which its members are
# seated on (R2 delivers them the key): a BOOK's entry in the namespace holding it (`namespace_channel`), a
# NAMESPACE's entry in its PARENT's book (`parent_channel`). A TOP-LEVEL namespace's parent is the root, which is
# the custodian and keeps no namespace book, so it has no entry anywhere and nothing is written (`none`).
#
# The entry carries `lifecycle` and `lifecycle_change` = the registration's latest history entry `{status, at,
# reason}` (`physical.archive_lifecycle.child_state`). NOT `by`: no children entry carries an address.
#
# A NAMESPACE's state is ALSO written into its OWN book, at `/lifecycle.yobj` (`namespace_lifecycle`): its
# members read its own book whatever its depth, and a top-level namespace has no parent book to list it. The own
# book holds no record about itself yet (`/namespace.yobj` is deferred to its YIP), hence a small record of its own.
#
# ORDER: the ledger first (R3's read-back decides the act), then the parent's children entry, then (a namespace)
# the own-book record. A failure of either copy is reported, never raised and never a reversal: the act is `done`
# with that copy `pending` and its reason, and `sync_archive_entries` rewrites any copy that disagrees with the
# ledger. The own-book record is attempted even when the children entry failed (they are separate books).
#
# No create path ever wrote a `children/` entry for a SUB-NAMESPACE (only books get one: create_book,
# create_project), so the first archive/activate of a sub-namespace WRITES its entry (role `namespace`, already in
# the type's vocabulary); a book whose namespace book has no entry for it (placed before NS2b) gets one the same way.
def _archive_lifecycle() -> Any:
    from physical import archive_lifecycle  # noqa: PLC0415 — pure, lazy
    return archive_lifecycle


def _seat_left(book: Any, landed: Any, what: str) -> tuple:
    """`(landed, reason)` after a copy whose seat did not come off: decided by reading the copy back from the root the
    chain holds (`book` may still hold a change the chain never took). The reason (None
    when it landed) sends nobody to the sync for the seat: `seat_left` in the answer says what to do about that."""
    try:
        book.roll_back_to_anchored()
        if landed():
            return True, None
        why = "it was not written"
    except Exception as again:  # noqa: BLE001
        why = f"it could not be read back ({type(again).__name__})"
    return False, f"{what}: {why}. Take the custodian's seat off (`seat_left`), then run sync_archive_entries"


def _mirror_archive_state(stack: Any, ledger: Any, scope: str, reg: dict, *, signer: Any,
                          committed_at: str) -> dict:
    """Both copies of `reg`'s archive state, in order: the holding namespace book's children entry, then — a
    namespace only — its own book's `/lifecycle.yobj`. Never raises."""
    out = _mirror_child_entry(stack, ledger, scope, reg, signer=signer, committed_at=committed_at)
    if scope == "namespace":
        own = _mirror_own_record(stack, ledger, reg, signer=signer, committed_at=committed_at)
        left = " ".join(x["seat_left"] for x in (out, own) if x.get("seat_left"))
        out.update(own, **({"seat_left": left} if left else {}))
    return out


def _own_record_for(reg: dict) -> dict:
    """The `/lifecycle.yobj` a namespace's own book keeps, from its ledger registration (the lifecycle always
    explicit: `active` for one never archived)."""
    from physical import archive_lifecycle as al  # noqa: PLC0415 — pure, lazy
    from physical.app_registry import build_namespace_lifecycle  # noqa: PLC0415

    from .reads import _ns_channel  # noqa: PLC0415 — call-time (cycle)
    state = al.child_state(reg)
    return build_namespace_lifecycle(_ns_channel(reg.get("channel_id")), reg.get("path"),
                                     parent_channel=_ns_channel(reg.get("parent_channel")),
                                     lifecycle=state.get("lifecycle", al.ACTIVE),
                                     lifecycle_change=state.get("lifecycle_change"))


def _mirror_own_record(stack: Any, ledger: Any, reg: dict, *, signer: Any, committed_at: str) -> dict:
    """Copy a namespace's archive state into its OWN book (`/lifecycle.yobj`). NEVER RAISES: `{"own_record":
    "written" | "unchanged" | "pending", …}`, a `pending` one with `own_record_reason`."""
    from physical import archive_lifecycle as al  # noqa: PLC0415 — pure, lazy
    from physical.namespace_book import NAMESPACE_LIFECYCLE_PATH, read_own_state, write_own_state  # noqa: PLC0415

    from .reads import _ns_channel  # noqa: PLC0415 — call-time (cycle)
    cid = _ns_channel(reg.get("channel_id"))
    try:
        book, _nsreg = _namespace_book_of(stack, ledger, cid)
        out = _write_on_namespace(
            stack, ledger, cid,
            lambda: write_own_state(book, _own_record_for(reg), signer=signer, committed_at=committed_at),
            signer=signer, audit=[], committed_at=committed_at)
    except NamespaceSeatLeft as exc:
        landed, why = _seat_left(book, lambda: al.child_agrees(read_own_state(book) or {}, reg),
                                 f"namespace ch{cid}'s own /lifecycle.yobj")
        return {"own_record": "written" if landed else "pending", "own_record_path": NAMESPACE_LIFECYCLE_PATH,
                "seat_left": str(exc), **({"own_record_reason": why} if why else {})}
    except Exception as exc:  # noqa: BLE001 — the act stands; the record is repaired by sync_archive_entries
        return {"own_record": "pending",
                "own_record_reason": f"the ledger reads as done, but namespace ch{cid}'s own /lifecycle.yobj could "
                                     f"not be written ({type(exc).__name__}: {exc}); run sync_archive_entries to "
                                     f"repair it"}
    return {"own_record": "unchanged" if out["unchanged"] else "written", "own_record_path": out["path"],
            "own_record_anchor": out.get("anchor")}


def _child_entry_for(scope: str, reg: dict, holder: int, existing: Optional[dict]) -> dict:
    """The `children/` entry for `reg` in namespace `holder`'s book, carrying the ledger's archive state: the
    existing entry with its state replaced, or — when there is none — one built from the registration. A built one
    carries the registration's `origin_request` (and, for a book, its `project_id`), so a later re-drive of the act
    that placed it (`create_project`, `create_book`) is the same placement (`namespace_book.same_placement`) and
    keeps the state instead of writing `active` over it."""
    from physical import archive_lifecycle as al  # noqa: PLC0415 — pure, lazy
    from physical.app_registry import build_namespace_child, project_id_of  # noqa: PLC0415

    from .reads import _ns_channel  # noqa: PLC0415 — call-time (cycle)
    if existing is None:
        cid = _ns_channel(reg.get("channel_id"))
        if cid is None or not reg.get("book_uuid"):
            raise ValueError(f"the registration names no usable channel_id/book_uuid for its children entry")
        if scope == "book":
            existing = build_namespace_child(cid, reg["book_uuid"], reg.get("role") or _book_role(reg.get("purpose")),
                                             namespace_channel=holder, project_id=project_id_of(reg),
                                             purpose=reg.get("purpose") or None,
                                             origin_request=reg.get("origin_request") or None)
        else:
            existing = build_namespace_child(cid, reg["book_uuid"], "namespace", namespace_channel=holder,
                                             origin_request=reg.get("origin_request") or None)
    return al.with_child_state(existing, reg)


def _holder_of(scope: str, reg: dict) -> Optional[int]:
    """The namespace whose book keeps `reg`'s children entry: a book's holding namespace, a namespace's parent.
    None for a book in no namespace and for a top-level namespace (its parent is the root)."""
    from .reads import _ns_channel  # noqa: PLC0415 — call-time (cycle)
    return _ns_channel(reg.get("namespace_channel" if scope == "book" else "parent_channel"))


def _mirror_child_entry(stack: Any, ledger: Any, scope: str, reg: dict, *, signer: Any, committed_at: str) -> dict:
    """Copy `reg`'s archive state into its children entry. NEVER RAISES: `{"children_entry": "written" |
    "unchanged" | "none" | "pending", …}`, a `pending` one with `children_entry_reason`."""
    from physical import archive_lifecycle as al  # noqa: PLC0415 — pure, lazy
    from physical.namespace_book import child_path, list_children, write_records  # noqa: PLC0415

    from .reads import _ns_channel  # noqa: PLC0415 — call-time (cycle)
    holder = _holder_of(scope, reg)
    if holder is None:
        return {"children_entry": "none",
                "children_entry_reason": ("the book sits in no namespace, so no namespace book lists it"
                                          if scope == "book" else
                                          "a top-level namespace's parent is the root (the custodian), which keeps "
                                          "no namespace book, so no children entry lists it; its own book's "
                                          "/lifecycle.yobj carries the state")}
    cid = _ns_channel(reg.get("channel_id"))
    try:
        book, _nsreg = _namespace_book_of(stack, ledger, holder)
        existing = next((c for c in list_children(book) if _ns_channel(c.get("channel_id")) == cid), None)
        entry = _child_entry_for(scope, reg, holder, existing)
        out = _write_on_namespace(
            stack, ledger, holder,
            lambda: write_records(book, children=[entry], signer=signer, committed_at=committed_at),
            signer=signer, audit=[], committed_at=committed_at)
    except NamespaceSeatLeft as exc:
        landed, why = _seat_left(book, lambda: any(al.child_agrees(c, reg) for c in list_children(book)
                                                  if _ns_channel(c.get("channel_id")) == cid),
                                 f"ch{holder}'s children entry for ch{cid}")
        return {"children_entry": "written" if landed else "pending", "children_namespace_channel": holder,
                "children_path": child_path(cid), "seat_left": str(exc),
                **({"children_entry_reason": why} if why else {})}
    except Exception as exc:  # noqa: BLE001 — the act stands; the entry is repaired by sync_archive_entries
        return {"children_entry": "pending", "children_namespace_channel": holder,
                "children_entry_reason": f"the ledger reads as done, but ch{holder}'s children entry for ch{cid} "
                                         f"could not be written ({type(exc).__name__}: {exc}); run "
                                         f"sync_archive_entries to repair it"}
    return {"children_entry": "unchanged" if out["unchanged"] else "written", "children_namespace_channel": holder,
            "children_path": child_path(cid), "children_anchor": out.get("anchor")}


_ARCHIVE_DOC = """

    `params`: `requester` (who filed: an actant of the namespace holding it, or the custodian), `configurator`
    (the custodian's ss58 — refused unless it is a key this hand holds), `scope` (`book` | `namespace`), exactly
    one of `book_uuid` (scope book) / `path` (scope namespace), `reason` (non-empty, ≤ 500 characters; R3b
    copies it into the namespace books, so every MEMBER of the namespace reads it),
    `request_uuid`, `inventory_book_uuid` / `inventory_channel` (the ch1 ledger), `committed_at`, `deployment`
    (names the identity directory; without one only the custodian may) and `requester_directory` (a seam:
    `requester -> (standing, records)`, default `placement.read_requester_directory`).

    Emits `{"tool", "status": "done"|"failed"|"routed", "scope", "book_uuid"|"path", "ledger", "from", "to",
    "channel_id", "directory_checked", "record", "history_entry", "committed_at", "children_entry", …}`.
    `children_entry` (R3b) reports the copy of the state into the holding namespace's book (a book's namespace,
    a namespace's parent), written AFTER the ledger: `written` | `unchanged` | `none` (no holding namespace
    book: a book in no namespace, a top-level namespace) | `pending` (the act is still `done`; the reason is in
    `children_entry_reason`, and `sync_archive_entries` repairs it). A NAMESPACE also reports `own_record`: its
    state written into its OWN book's `/lifecycle.yobj` after the children entry (`written` | `unchanged` |
    `pending`, with `own_record_reason`), a top-level namespace's included. `seat_left`: the custodian took a seat on
    one of those namespaces for the write and could not give it back; it says which, and what to do. A gate refusal (a bad ask, an
    unknown or inactive registration, a no-op, an unauthorised requester, a chain or directory read that failed, a
    registration that changed during the act) is `routed`, with a `code` where one applies, and nothing written; a
    registration write that does not land is `failed`."""


@tool("archive")
def archive(ctx: Any, *, requester: str, configurator: str, scope: str, reason: str,
            book_uuid: Optional[str] = None, path: Optional[str] = None, request_uuid: Optional[str] = None,
            inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
            committed_at: Optional[str] = None, deployment: Optional[dict] = None,
            requester_directory: Optional[Any] = None) -> dict:
    return _archive_act(ctx, "archive", requester=requester, configurator=configurator, scope=scope,
                        reason=reason, book_uuid=book_uuid, path=path, request_uuid=request_uuid,
                        inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
                        committed_at=committed_at, deployment=deployment, requester_directory=requester_directory)


archive.__doc__ = ("""Fulfil an approved `archive` request: a book's or a namespace's registration goes `active` →
    `archived`.

    ONLY its `lifecycle` changes, with a history entry (when, by whom, why, which request). NO seat changes: every
    actant and listener keeps the seat they hold and nobody is added. Nothing is deleted. Archiving hides it from
    the default listings; a direct read still answers.""" + _ARCHIVE_DOC)


@tool("activate")
def activate(ctx: Any, *, requester: str, configurator: str, scope: str, reason: str,
             book_uuid: Optional[str] = None, path: Optional[str] = None, request_uuid: Optional[str] = None,
             inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
             committed_at: Optional[str] = None, deployment: Optional[dict] = None,
             requester_directory: Optional[Any] = None) -> dict:
    return _archive_act(ctx, "activate", requester=requester, configurator=configurator, scope=scope,
                        reason=reason, book_uuid=book_uuid, path=path, request_uuid=request_uuid,
                        inventory_book_uuid=inventory_book_uuid, inventory_channel=inventory_channel,
                        committed_at=committed_at, deployment=deployment, requester_directory=requester_directory)


activate.__doc__ = ("""Fulfil an approved `activate` request: a book's or a namespace's registration goes
    `archived` → `active`.

    ONLY its `lifecycle` changes, with a history entry. NO seat changes: archiving took none, so there is nothing
    to put back. Same params and result shape as `archive`.""" + _ARCHIVE_DOC)


def _reread_registrations(inv: Any) -> tuple:
    """`({("book", channel): reg}, {("namespace", channel): reg})` — the ACTIVE registrations read AGAIN from the
    ledger, freshened to its chain root first (a long-lived ledger book keeps the tree it last read). Raises when the
    ledger cannot be re-read: the caller then writes nothing."""
    from .reads import _ns_channel  # noqa: PLC0415 — call-time (cycle)
    refresh = getattr(inv, "refresh", None)
    if refresh is not None:
        refresh()
    books = {("book", _ns_channel(r.get("channel_id")), r.get("book_uuid")): r for r in inv.list_book_registrations()
             if (r.get("status") or "active") == "active"}
    namespaces = {("namespace", _ns_channel(n.get("channel_id"))): n for n in inv.list_namespace_registrations()}
    return books, namespaces


def _changed_since_snapshot(fresh: Optional[dict], snap: dict) -> Optional[str]:
    """Why a registration read at the start of a sync run must NOT be written from that snapshot — it was archived
    or activated (or retired) since, by another process on the same custodian key — or None when its archive state
    is still the one the run judged by. The newer ledger state wins; the next run takes it."""
    from physical import archive_lifecycle as al  # noqa: PLC0415 — pure, lazy
    if fresh is None:
        return "its ledger registration is gone or no longer active since the run read it"
    if al.child_state(fresh) != al.child_state(snap):
        return (f"its ledger state changed during the run (read as {al.lifecycle_of(snap)}, now "
                f"{al.lifecycle_of(fresh)}) — the newer ledger state is kept and the next run takes it")
    return None


@tool("sync_archive_entries")
def sync_archive_entries(ctx: Any, *, dry_run: bool, deployment: Optional[dict] = None,
                         inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                         committed_at: Optional[str] = None) -> dict:
    """Rewrite every namespace-book copy of an archive state that disagrees with the LEDGER (O17 R3b) — the
    `children/` entries and each namespace's own `/lifecycle.yobj`:
    the repair for an `archive` / `activate` that reported `children_entry: "pending"`, and the backfill for
    anything archived before R3b.

    The ledger is the source. For every ACTIVE book registration in a namespace and every active namespace with
    a parent, the entry in the holding namespace's book (a book's namespace, a namespace's parent) is compared
    with the registration (`archive_lifecycle.child_agrees`: lifecycle, absent = active, and the latest change
    `{status, at, reason}`). An entry that disagrees is rewritten with the ledger's state, every other field
    kept; a missing entry is written only for something that HAS a state (archived or activated at least once),
    since an entry with no state already reads as active. A top-level namespace has no entry (its parent is the
    root, the custodian), and a book in no namespace has none: neither is looked at for a children entry.

    Then every active namespace's OWN book (a top-level one included): its `/lifecycle.yobj` is compared the same
    way and rewritten, or created when the namespace has a state and the book holds none.

    NARROWS THE RACE WITH A FRESHER STATE (the two writers on one key). The run reads the ledger once, but archive / activate (the console's toolbox,
    another process on the same custodian key) can land mid-run: right before each write the registration is read
    AGAIN from the ledger (freshened to its chain root), and one whose archive state changed since the run read it is
    skipped and reported in `skipped` (the next run takes it; a skipped item is also in `changes`, which lists what
    was judged). A change landing after that re-read can still leave a stale entry until the next run, but never
    clobbers a commit. Each write's anchor is also pinned to the namespace
    book's root as it was read here: another writer's commit in between refuses it (`failed`, "try again"), never
    clobbers it.

    IDEMPOTENT: a second run finds everything agreeing and writes nothing. Each namespace book is written with one
    anchor; one that cannot be opened or written is reported in `failed` and the rest go on. The custodian
    is on a namespace it has no seat on for the length of the write there (`_write_on_namespace`), and the ledger is
    written only to note that seat.

    Params: `dry_run` (required: True reports `changes` and writes nothing), `deployment` (its
    `custodian_principal_book` / `custodian_principal_channel` name the ch1 ledger when the explicit
    `inventory_book_uuid` / `inventory_channel` are not given; else the hand's configured ledger),
    `committed_at`.

    Emits `{"tool", "status": "done"|"failed"|"routed", "dry_run", "ledger", "checked", "agree", "changes":
    [{"target": "children"|"own", "scope", "book_uuid"|"path", "channel_id", "namespace_channel" (the book
    written), "action": "rewrite"|"create", "ledger", "entry"}], "written": [{"namespace_channel", "paths",
    "anchor"}], "failed": [{"namespace_channel", "reason", …}], "skipped": [{"namespace_channel", "target",
    "channel_id", "reason"}] (changed in the ledger during the run: not written), "orphaned": [{"namespace_channel", "channels",
    "reason"}]}` — `failed` when any namespace book could not be read or written. A book (or sub-namespace) whose
    holding namespace is retired or unregistered has no book to be listed in: it is reported once per holder in
    `orphaned`, which does not make the run `failed`."""
    from physical import archive_lifecycle as al  # noqa: PLC0415 — pure, lazy
    from physical.namespace_book import list_children, read_own_state, write_own_state, write_records  # noqa: PLC0415

    from .reads import _ledger, _ns_channel  # noqa: PLC0415 — call-time (cycle)

    kind = "sync_archive_entries"
    if not isinstance(dry_run, bool):
        return {"tool": kind, "status": "routed", "reason": f"{kind} needs `dry_run` as a bool — nothing was written"}
    if inventory_book_uuid is None and inventory_channel is None and isinstance(deployment, dict):
        inventory_book_uuid = deployment.get("custodian_principal_book")
        inventory_channel = deployment.get("custodian_principal_channel")
    stack, inv, refused, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if refused:
        return refused
    try:
        books = [r for r in inv.list_book_registrations() if (r.get("status") or "active") == "active"]
        namespaces = list(inv.list_namespace_registrations())
    except Exception as exc:  # noqa: BLE001
        return {"tool": kind, "status": "routed", "ledger": stamp,
                "reason": f"could not read the ledger ({type(exc).__name__}) — nothing was written"}
    held: dict = {}
    for scope, regs in (("book", books), ("namespace", namespaces)):
        for reg in regs:
            if scope == "book" and reg.get("role") == "namespace":
                continue                       # its archive state is on its namespace registration, taken below
            holder = _holder_of(scope, reg)
            if holder is not None and _ns_channel(reg.get("channel_id")) is not None:
                held.setdefault(holder, []).append((scope, {k: v for k, v in reg.items() if k != "ytype_version"}))

    now = committed_at or _now_iso()
    out: dict = {"tool": kind, "dry_run": dry_run, "ledger": stamp, "checked": 0, "agree": 0, "changes": [],
                 "written": [], "failed": [], "skipped": [], "orphaned": []}
    active_ns = {_ns_channel(n.get("channel_id")) for n in namespaces}
    for holder in sorted(held):
        if holder not in active_ns:
            # a holder that is retired (or was never registered) has no book to keep entries in: said ONCE per
            # holder, as `orphaned`, not as a failure on every run (review nit on #1272)
            try:
                retired = any(_ns_channel(n.get("channel_id")) == holder and n.get("status") == "retired"
                              for n in inv.list_namespace_registrations(include_retired=True))
            except Exception:  # noqa: BLE001
                retired = False
            out["orphaned"].append({"namespace_channel": holder,
                                    "channels": sorted(_ns_channel(r.get("channel_id")) for _s, r in held[holder]),
                                    "reason": "the holding namespace is retired" if retired else
                                              "no namespace registration holds this channel"})
            continue
        try:
            book, _nsreg = _namespace_book_of(stack, inv, holder)
            filed = {_ns_channel(c.get("channel_id")): c for c in list_children(book)}
        except Exception as exc:  # noqa: BLE001 — reported; the other namespaces go on
            out["failed"].append({"namespace_channel": holder, "target": "children",
                                  "reason": f"its book could not be opened or read ({type(exc).__name__}: {exc})"})
            continue
        todo: list = []
        fresh_books: dict = {}
        for scope, reg in held[holder]:
            cid = _ns_channel(reg.get("channel_id"))
            entry = filed.get(cid)
            out["checked"] += 1
            if entry is None and not al.child_state(reg):
                out["agree"] += 1          # never archived, and no entry: nothing to say
                continue
            if entry is not None and al.child_agrees(entry, reg):
                out["agree"] += 1
                continue
            key = ("book_uuid", reg.get("book_uuid")) if scope == "book" else ("path", reg.get("path"))
            out["changes"].append({"target": "children", "scope": scope, key[0]: key[1], "channel_id": cid,
                                   "namespace_channel": holder, "action": "create" if entry is None else "rewrite",
                                   "ledger": al.lifecycle_of(reg),
                                   "entry": None if entry is None else al.lifecycle_of(entry)})
            if not dry_run:
                # H2: judge the write by the ledger NOW, not by the run's first read
                try:
                    if not fresh_books:
                        fresh_books["regs"] = _reread_registrations(inv)
                except Exception as exc:  # noqa: BLE001
                    out["failed"].append({"namespace_channel": holder, "target": "children", "channel_id": cid,
                                          "reason": f"the ledger could not be re-read before writing "
                                                    f"({type(exc).__name__}: {exc}) — nothing was written"})
                    continue
                why = _changed_since_snapshot(fresh_books["regs"][0 if scope == "book" else 1].get(
                                                  (scope, cid, reg.get("book_uuid")) if scope == "book" else (scope, cid)),
                                              reg)
                if why:
                    out["skipped"].append({"namespace_channel": holder, "target": "children", "channel_id": cid,
                                           "reason": why})
                    continue
            try:
                todo.append(_child_entry_for(scope, reg, holder, entry))
            except Exception as exc:  # noqa: BLE001
                out["failed"].append({"namespace_channel": holder, "target": "children", "channel_id": cid,
                                      "reason": f"its entry could not be built ({type(exc).__name__}: {exc})"})
        if dry_run or not todo:
            continue
        try:
            w = _write_on_namespace(
                stack, inv, holder,
                lambda book=book, todo=todo: write_records(book, children=todo, signer=ctx.signer, committed_at=now),
                signer=ctx.signer, audit=[], committed_at=now)
        except Exception as exc:  # noqa: BLE001
            out["failed"].append({"namespace_channel": holder, "target": "children",
                                  "reason": f"its children entries could not be written ({type(exc).__name__}: "
                                            f"{exc})"})
            continue
        out["written"].append({"namespace_channel": holder, "paths": w["children"], "anchor": w.get("anchor")})

    # A NAMESPACE's own book: its `/lifecycle.yobj`, for every active namespace (a top-level one included).
    for ns in sorted(namespaces, key=lambda n: str(n.get("path", ""))):
        cid = _ns_channel(ns.get("channel_id"))
        if cid is None:
            continue
        reg = {k: v for k, v in ns.items() if k != "ytype_version"}
        try:
            book, _nsreg = _namespace_book_of(stack, inv, cid)
            filed = read_own_state(book)
        except Exception as exc:  # noqa: BLE001 — reported; the other namespaces go on
            out["failed"].append({"namespace_channel": cid, "target": "own",
                                  "reason": f"its own book could not be opened or read ({type(exc).__name__}: "
                                            f"{exc})"})
            continue
        out["checked"] += 1
        if (filed is None and not al.child_state(reg)) or (filed is not None and al.child_agrees(filed, reg)):
            out["agree"] += 1
            continue
        out["changes"].append({"target": "own", "scope": "namespace", "path": reg.get("path"), "channel_id": cid,
                               "namespace_channel": cid, "action": "create" if filed is None else "rewrite",
                               "ledger": al.lifecycle_of(reg),
                               "entry": None if filed is None else al.lifecycle_of(filed)})
        if dry_run:
            continue
        try:                                   # H2: judge the write by the ledger NOW, not by the run's first read
            why = _changed_since_snapshot(_reread_registrations(inv)[1].get(("namespace", cid)), reg)
        except Exception as exc:  # noqa: BLE001
            out["failed"].append({"namespace_channel": cid, "target": "own",
                                  "reason": f"the ledger could not be re-read before writing "
                                            f"({type(exc).__name__}: {exc}) — nothing was written"})
            continue
        if why:
            out["skipped"].append({"namespace_channel": cid, "target": "own", "channel_id": cid, "reason": why})
            continue
        try:
            w = _write_on_namespace(
                stack, inv, cid,
                lambda book=book, reg=reg: write_own_state(book, _own_record_for(reg), signer=ctx.signer,
                                                           committed_at=now),
                signer=ctx.signer, audit=[], committed_at=now)
        except Exception as exc:  # noqa: BLE001
            out["failed"].append({"namespace_channel": cid, "target": "own",
                                  "reason": f"its /lifecycle.yobj could not be written ({type(exc).__name__}: {exc})"})
            continue
        out["written"].append({"namespace_channel": cid, "paths": [w["path"]], "anchor": w.get("anchor")})
    out["status"] = "failed" if out["failed"] else "done"
    return out
