"""Version tools — revert a book to an older root, and fork a new book from one
(docs/book-versions-and-isolated-timelines.md, PR B).

TWO TOOLS. `revert_to_previous_root_kuri` is "go back to this one" and `fork_book` is "start a new
timeline from this one".

**ONE OF THEM RUNS.** `fork_book` REFUSES on the live path (`_refuse_live_fork` →
`CrossBookContentUnreachable`) and does so before creating anything, because a forked book can read
neither the source's objects (the store is namespaced per book) nor their contents (the seal key is per
book). It is registered and it is honest about being unfinished, which is the only combination that does
not cost a channel per attempt. Everything below about the fork describes the MECHANISM, which is real
and tested offline, not a path an operator can take today.

**THE REVERT IS ONE CHAIN CALL.** `MnembookClient.update_custodian_metadata(channel_id, from_kuri=,
to_kuri=, commit_kuri=, signer=)` — read the current metadata for `from_kuri`, read the target root's
EXISTING commit for `commit_kuri`, submit. It does NOT go through `Stack.anchor_book`, so no commit is
constructed, the constructive-transition guard and its `allow_reset` are not on this path at all, and
there is no anchor seam to inject. It writes no record: the chain event carries from→to plus the commit,
so the event IS the record, and the index picks the change up through its existing watcher.

The one thing that call is wrapped in is the COMMIT-THREAD LOCK, when — and only when — the channel's
`adhoc_arikuri_allowed` policy says the pallet requires it (the default). That is not extra serialization
invented on top of the CAS: the CAS orders root advances, the lock orders them against standalone arikuri
filers the CAS cannot see. `revert_to_previous_root_kuri` spells out both halves.

There is deliberately no `list_book_versions` tool here. A version list is a READ of things that already
exist — the commit yObjs and the anchor history — and the console can walk the commit chain directly;
adding a projection for it would be maintaining a second copy of the chain's own history.

NOTHING ABOUT VERSIONING IS DECIDED HERE beyond that. `physical.book_versions` owns the readability
refusal (`commit_for_root`) and the fork's record. This module maps a named `kind` + params onto them,
resolves the live seams, and adds the ONE judgement that needs the custodian's ledger rather than the
book: whether anything is DEPLOYED from the book being reverted, and therefore what the operator must
file next.

**THE ONE RULE THIS MODULE ADDS: A REVERT NEVER DEPLOYS.** Reverting a CODE book moves the book's root;
it does not touch the running service, and this tool will not make it. It returns the `deploy_service`
ask(s) the caller should file, named in full, and reports `deployed: False`.

That is a decision, not a limitation, and the failure it avoids is the loud one. A revert is what an
operator reaches for when something is wrong, and it is usually reached for FAST. If the tool redeployed
as a side effect, then "let me look at what the code was yesterday" and "put yesterday's code in front of
every user" would be the same click — and the second is a production change that must be authored, not
inherited from the first. The inverse case is just as bad: reverting a code book and SILENTLY leaving the
old revision serving, with nothing in the result saying so, leaves an operator certain they rolled back
while the incident continues. So the tool does neither silently. It states which services deploy from the
book, that none of them were touched, and the exact ask that would touch them.

**WHY THE CODE-BOOK QUESTION IS ANSWERED FROM THE LEDGER, not from a flag on the book.** A book is a code
book here iff some `cloudrun_service` record names it as its `code_book` — that is, iff something is
actually deployed from it. There is no `is_code_book` bit to set, get stale, and be wrong in both
directions; the evidence for "this revert changes what could be served" is the same evidence the deploy
path itself uses, and it names WHICH services rather than merely warning that some exist. A book with no
deployments produces no asks, which is the honest answer for a data book and for a code book nobody has
deployed yet.

TESTABILITY (mirrors `tools.audit` and `tools.deploy`): every tool BODY is a pure function over INJECTED
seams — an `inventory` book, a content `store`, the `chain` client, and (for the fork) a `create_book`
callable — so the tests run fully offline against fakes. The LIVE wiring (the bootstrap Stack, the
archivist toolchain) lives ONLY in the `live_*` factories the `@tool` adapters call, never at module
import: this package declares `dependencies = []` and must stay importable in a bare env with no
archivist tree.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..registry import tool
# `_refuse_hand_stamped` is IMPORTED, not re-implemented, and the message it prints is audit-flavoured for
# it. That is the cheaper of the two costs: the alternative is a second wall over the same
# `HAND_STAMPED_PARAMS` set, which is how one of them ends up not knowing about a name the other refuses —
# and this module ADDS names to that set (`anchored_by`, `reverted_by`, `forked_by`, `anchored_at`), so a
# private copy here would be the copy that drifts first. `tools.apex` reuses it for the same reason.
from .audit import _actor, _refuse_hand_stamped, live_inventory
from .deploy import DeployConfig
from .onboarding import _now_iso

# The service statuses whose deployment still describes something that COULD be serving. A `retired`
# record is a service that was torn down: naming a `deploy_service` ask for it would tell an operator to
# re-create infrastructure they deliberately removed, on the strength of a revert that has nothing to do
# with it. `idle` is included — an idle service is scaled to nothing, not deleted, and the next request
# starts it on whatever revision is configured.
LIVE_SERVICE_STATUSES = ("running", "idle")


def deploy_asks_for(inventory: Any, book_uuid: str, head_root: Optional[str] = None) -> list:
    """The `deploy_service` asks that would put this book's CURRENT root in front of users — one per live
    service the custodian's ledger says deploys from it. Empty for a data book, and for a code book with
    nothing deployed.

    Each ask is the full parameter set for the request the operator files next, not a hint: the revert
    returns these instead of acting on them, and an ask an operator has to complete by hand is one they
    will complete differently from what the record says, on the path where being fast matters most.

    Reads the SERVICE records, so the answer names services rather than counting them. `provider_ref` is
    the service's canonical provider id and the name the deploy actually uses; the project/region/platform
    come off the same record, so the ask cannot address a different deployment from the one that prompted
    it.

    A SERVICE WITH A SPEC (services V2) gets a SPEC-PATH ask instead: its deploy takes no image, root or
    platform (the spec owns them, and the toolbox refuses them), and its own way back is `rollback_to` the
    digest that served before the current one (`previous_digests[0]`) — no rebuild, the exact image that
    ran. With no previous digest recorded, the ask is a plain spec redeploy, which builds the codebook head
    (after this revert, the reverted code) and says so in `note`; it carries `expected_root` = `head_root` (the
    root this revert just set) when known, because a spec-path build refuses without the root it is bound to.

    Only LIVE DEPLOY specs count — `find_service_spec`'s rule (`is_deploy_spec`, not `retired`): a
    control-plane `service_config` that shares a service's name does not move that service to the spec
    path, here or in the toolbox."""
    spec_names = _spec_names(inventory)
    asks = []
    for svc in inventory.list_cloudrun_services():
        if svc.get("code_book") != book_uuid or svc.get("status") not in LIVE_SERVICE_STATUSES:
            continue
        # The LIVE SPEC decides, by name, exactly as the toolbox's `find_service_spec` does — never the record's
        # own `spec` ref, which a retired or non-deploy spec can leave behind.
        if svc.get("provider_ref") in spec_names:
            asks.append(_spec_path_ask(svc, book_uuid, head_root))
            continue
        params = {"service": svc.get("provider_ref"), "code_book": book_uuid}
        for field, key in (("project", "project"), ("region", "region"),
                           ("code_channel", "code_channel"), ("platform", "platform")):
            if svc.get(field) is not None:
                params[key] = svc.get(field)
        asks.append({"kind": "deploy_service", "params": params,
                     "service_record_uuid": svc.get("uuid"),
                     "status": svc.get("status")})
    return asks


def _spec_names(inventory: Any) -> set:
    """The names of the inventory's LIVE DEPLOY specs — the toolbox's spec-path key (name alone), counted
    exactly as `deploy.find_service_spec` counts them: a `service_config` whose config is a deploy spec
    (`is_deploy_spec`) and whose status is not `retired`. An inventory with no such listing has none."""
    lister = getattr(inventory, "list_service_configs", None)
    if not callable(lister):
        return set()
    from physical.service_config import is_deploy_spec  # noqa: PLC0415 — the spec path needs physical
    return {r.get("name") for r in (lister() or [])
            if is_deploy_spec(r.get("config")) and r.get("status") != "retired"}


def _spec_path_ask(svc: dict, book_uuid: str, head_root: Optional[str] = None) -> dict:
    """The `deploy_service` ask for a spec'd service — only the params the spec path accepts."""
    params: dict = {"service": svc.get("provider_ref"), "code_book": book_uuid}
    for field in ("project_uuid", "code_channel"):
        if svc.get(field) is not None:
            params[field] = svc.get(field)
    previous = list(svc.get("previous_digests") or [])
    ask = {"kind": "deploy_service", "params": params, "service_record_uuid": svc.get("uuid"),
           "status": svc.get("status"), "path": "spec"}
    if previous:
        params["rollback_to"] = previous[0]
    else:
        if head_root:
            params["expected_root"] = head_root
        ask["note"] = ("no previous digest is recorded for this service, so this is a spec redeploy: it builds "
                       "the codebook HEAD, which after this revert is the reverted code")
    return ask


# ---- the tools (pure BODIES; injected seams) ---------------------------------------------


def revert_to_previous_root_kuri(*, chain: Any, store: Any, inventory: Any, signer: Any,
                                 book_uuid: str, channel_id: Any, to_root_kuri: str) -> dict:
    """Point the channel's custodian metadata at an older root kuri. THE WHOLE OPERATION, in three steps
    over one existing chain call:

      1. read the channel's CURRENT custodian metadata → `from_kuri`;
      2. read the EXISTING commit yObj for the target root → `commit_kuri`
         (`physical.book_versions.commit_for_root`);
      3. `update_custodian_metadata(channel_id, from_kuri=, to_kuri=, commit_kuri=, signer=)`.

    **NOTHING IS BUILT AND NOTHING IS WRITTEN BESIDES THAT ONE EXTRINSIC.** No commit is constructed — the
    target root already has one, filed and signed when that root was genuinely the book's state, and
    building a second description of the same root is how two descriptions come to disagree. No version
    record is filed either: the chain event carries from→to plus the commit, so the event IS the record.
    Nothing is written to the index; its existing watcher picks the change up from the chain event.

    **THE CAS IS THE SAFETY, and there is deliberately no second one INVENTED on top of it.** `from_kuri`
    must equal the channel's current metadata; a stale one hard-fails `ChannelCustodianMetadataMismatch`
    with nothing written. So no caller-supplied "I expect the book to be on X" assertion is accepted — it
    would be a weaker copy of a check the chain already performs atomically.

    **THE COMMIT-THREAD LOCK IS NOT THAT, THOUGH, AND IT IS TAKEN WHEN THE CHANNEL'S POLICY SAYS SO.**
    The two are easy to conflate and the pallet does not: the CAS serializes ROOT ADVANCES, the lock
    serializes root advances against writers filing STANDALONE ARIKURIS, which the CAS cannot see. Per
    `MnembookClient.update_custodian_metadata`'s own contract, the discipline follows the channel's
    `adhoc_arikuri_allowed` policy — read here, never assumed (`channel_adhoc_arikuri_allowed`):

      * **True — the DEFAULT, per-blob channels:** the lock is REQUIRED. It is taken with
        `request_commit_lock` and freed by `release_lock=True` in the same extrinsic. Skipping it would
        race any concurrent arikuri filer on the channel, which is exactly what it exists to stop — and
        because True is the default, skipping it is wrong for MOST channels rather than an edge case.
      * **False — commit+root-only channels:** no lock; the CAS is the sole serializer and `release_lock`
        is ignored. Taking one here would be the redundant serialization worth avoiding.

    Nothing is hand-rolled: the mechanism is the pallet's own, and the release is best-effort on any
    failure so a refused write never wedges the thread (the discipline `Stack.commit` already follows).

    **THE LOCK IS TAKEN AFTER THE GATE, NEVER BEFORE IT.** Step 2 walks the commit chain, which is
    several reads and can refuse. Taking the lock first would mean every mistyped kuri held the channel's
    commit thread for the length of a chain walk and then released it — visible to other writers as
    contention caused entirely by asks that were never going to write anything.

    The ONE refusal this adds is the readability one, in step 2, and it is not a duplicate of the CAS:
    the CAS checks that the base did not move and never that the DESTINATION exists. A target whose commit
    this deployment cannot read — a typo, an unsynced replica, or a root belonging to another book — would
    otherwise be accepted by every wall between here and the chain, leaving a book that reads as
    unresolvable to everyone. Recoverable by pointing back, but silent, and arrived at mid-recovery.

    **A REVERT IS NOT ITSELF REVERTIBLE, and the result says so rather than implying otherwise.** The
    tempting sentence — "nothing was destroyed, so just run it backwards" — is true about the BYTES and
    false about the CHAIN. `update_custodian_metadata` moves the commit-thread head to the commit it
    carries, so after reverting to `R_old` the head is `C_old` and `C_new` has left the thread; step 2
    walks that thread, so the return trip is refused. That refusal is correct and the result therefore
    names `abandoned_root_kuri` / `abandoned_commit_kuri` up front, sets `revertible: False`, and says
    what the way forward actually is (write the content as a new commit). It also states the seq re-use
    the moved-back head causes — see `physical.book_versions`' header.

    A REVERT NEVER DEPLOYS (see the module header). The `deploy_service` ask(s) for whatever the ledger
    says deploys from this book are returned, complete; `deployed` is False on every result this function
    can produce."""
    from physical.book_versions import BookVersionError, commit_for_root  # noqa: PLC0415

    book_uuid = str(book_uuid or "").strip()
    to_root_kuri = str(to_root_kuri or "").strip()
    if not to_root_kuri:
        raise BookVersionError(
            "revert_to_previous_root_kuri needs `to_root_kuri` — the root to go back to. There is no "
            "'previous root' default: which state to return to is the operator's judgement, and guessing "
            "it would pick one under exactly the pressure that makes a wrong guess expensive")
    # THE BOOK AND THE CHANNEL MUST BE THE SAME THING ON CHAIN, checked before anything else moves.
    # Everything after this line addresses the CHANNEL and everything reported back names the BOOK: the
    # deploy asks are computed from `book_uuid`, and the result sentence says "book X now points at R".
    # If the two are not bound to each other, the tool moves channel B while telling the operator it
    # rolled back book A — and the ask it hands them names services that deploy from a book nothing
    # happened to. `BookUuidToChannel` is the on-chain authority (`MnembookClient.channel_for_book`), the
    # same one `fulfil_connect_book` resolves its target through rather than trusting a caller's pairing.
    if book_uuid:
        bound = chain.channel_for_book(book_uuid)
        if bound is None or int(bound) != int(channel_id):
            raise BookVersionError(
                f"book {book_uuid} is bound to channel {bound!r} on chain, not to channel {channel_id} — "
                f"refusing to move a channel while reporting a revert of a book that does not live on "
                f"it. The deploy asks this tool returns are computed from the BOOK, so a mismatched pair "
                f"would hand back services that deploy from a book nothing happened to.")
    # Read BEFORE the update, for the result: the update moves this head, and the operator needs to know
    # which commit it moved off. See the abandoned-root reporting below.
    head_before = chain.channel_commit_head(int(channel_id))
    from_kuri = str(chain.channel_custodian_metadata(int(channel_id)) or "").strip()
    if not from_kuri:
        raise BookVersionError(
            f"channel {channel_id} has no custodian metadata, so there is nothing to revert FROM — this "
            f"book has not reached its first anchored root")
    if to_root_kuri == from_kuri:
        raise BookVersionError(
            f"channel {channel_id} is ALREADY at {to_root_kuri} — refusing to submit an extrinsic that "
            f"moves nothing. (The CAS would pass and write a no-op transition, which reads in the chain "
            f"history as a revert that happened.)")
    commit_kuri, commit = commit_for_root(store, chain, channel_id, to_root_kuri)
    # The channel's own policy decides the lock discipline — READ, never assumed. See the docstring.
    adhoc = bool(chain.channel_adhoc_arikuri_allowed(int(channel_id)))
    if adhoc:
        chain.request_commit_lock(int(channel_id), signer=signer)
    # `commit_size` IS THE TARGET COMMIT'S OWN `size_bytes`, and it is not optional bookkeeping. The
    # client defaults it to 0 and the pallet stores whatever it is given as the channel's
    # `latest_commit_size`, which `Stack.commit` reads as `prev_total` and adds its delta to. That counter
    # is an INVARIANT, not a statistic — every writer records the true post-commit total (stack.py's
    # delta-commit path spells this out) — so a revert that let it default to 0 would leave a 10 GB book
    # reporting 0 bytes and every later commit compounding from the wrong base, permanently and silently.
    # The right value was already read in step 2: the commit that describes the target root recorded the
    # book's true total AT that root, which is exactly the total the book has again once this lands.
    commit_size = int(commit.get("size_bytes") or 0)
    try:
        chain.update_custodian_metadata(int(channel_id), from_kuri=from_kuri, to_kuri=to_root_kuri,
                                        commit_kuri=commit_kuri, signer=signer, release_lock=adhoc,
                                        commit_size=commit_size)
    except Exception:
        if adhoc:
            try:
                chain.release_commit_lock(int(channel_id), signer=signer)
            except Exception:  # noqa: BLE001 — best-effort; a stuck lock is force-releasable by sudo
                pass
        raise
    asks = deploy_asks_for(inventory, book_uuid, head_root=to_root_kuri) if book_uuid else []
    return {"tool": "revert_to_previous_root_kuri", "book_uuid": book_uuid,
            "channel_id": int(channel_id), "root_kuri": to_root_kuri, "from_root_kuri": from_kuri,
            "commit_kuri": commit_kuri, "seq": commit.get("seq"), "commit_size": commit_size,
            # THE ROOT THIS LEAVES BEHIND, NAMED — because the operator can no longer get back to it
            # through this tool, and the moment to say so is now rather than on the attempt.
            "abandoned_root_kuri": from_kuri, "abandoned_commit_kuri": head_before,
            "revertible": False,
            # WHO STILL SEES THE ABANDONED ROOT. This revert MOVES THE HEAD BACK, so the abandoned root never
            # appears in the thread's history — the evidence a forward commit would leave for a reader's
            # freshen to follow. A warm process that OBSERVED the abandoned head notices the rewind
            # (`content.commit_root.freshen_verdict`, step 3) and reloads — unless it holds UNANCHORED work of
            # its own on the abandoned root, which it refuses to drop or to anchor back over this revert
            # (`ProjectionConflict`) until someone decides. A process whose projection was PERSISTED (a sqlite
            # index.db) and that restarted without ever seeing that head cannot tell a rewound thread from its
            # own unanchored work, and keeps serving the abandoned root until it is refreshed
            # (`Databook.refresh()`) or its index is rebuilt.
            "readers": (
                f"Warm instances that read this book at {from_kuri} follow the revert on their next read. One "
                f"that holds UNANCHORED work of its own on {from_kuri} refuses instead (ProjectionConflict) "
                f"until it is restarted (a restart discards that in-memory work; re-file anything still "
                f"wanted on {to_root_kuri}). A process that restarts with a PERSISTED index still holding {from_kuri} "
                f"cannot tell this revert from its own unanchored work: refresh it (or rebuild its index) "
                f"before trusting its reads."),
            "deployed": False, "deploy_asks": asks,
            "reason": (
                f"channel {channel_id} now points at {to_root_kuri} (was {from_kuri}), carrying that "
                f"root's own commit {commit_kuri} and that commit's own size of {commit_size} bytes. "
                f"Nothing was rewritten and no bytes were destroyed: the tree at {from_kuri} is still "
                f"complete and still readable at its own root. THIS IS NOT UNDOABLE BY RUNNING THE TOOL "
                f"BACKWARDS, though — the same extrinsic moved the commit-thread head back to "
                f"{commit_kuri}, so commit {head_before} and everything forward of it has left the "
                f"thread, and a revert to {from_kuri} will now be refused as off-thread. Going forward "
                f"again means writing that content as a NEW commit. Note also that the next ordinary "
                f"commit on this book takes seq {int(commit.get('seq') or 0) + 1} — the seq the "
                f"abandoned commit already used — so two commits will share the uuid derived from it "
                f"(they stay distinct by kuri, which is what the chain indexes). "
                + (f"{len(asks)} service(s) deploy from this book and NONE were touched: what is serving "
                   f"is unchanged. File the deploy_service ask(s) above to put this root in front of "
                   f"users." if asks else
                   "No service in this custodian's ledger deploys from this book, so nothing is serving "
                   "from it and there is nothing further to file."))}


def fork_book(*, inventory: Any, store: Any, create_book: Callable[..., Any], anchor: Callable[..., Any],
              signer: Any, source_book_uuid: str, at_root_kuri: str,
              configurator: Optional[str] = None, purpose: str = "", label: Optional[str] = None,
              committed_at: Optional[str] = None) -> dict:
    """Fork `source_book_uuid` at `at_root_kuri` into a NEW book. Returns the new book's coords and the
    `fork` version filed for it.

    THE MECHANISM ONLY — the registered tool refuses before reaching this (`_refuse_live_fork`). What is
    modelled here is the fork as designed: the two books address the same immutable objects, so nothing is
    copied however large the tree is, and `physical.book_versions.fork_book` refuses an unreadable root
    BEFORE creating the book so a mistyped kuri cannot leave an orphan channel behind. What is missing is
    everything that would make the shared objects READABLE from the new book. Called only by the tests.

    NO DEPLOY ASKS, and the asymmetry with the revert is the point: a fork creates a book nothing has
    ever deployed from. Carrying the source's asks across would tell an operator to deploy their new,
    unreviewed timeline over the running service — the exact act forking exists to let them avoid."""
    from physical.book_versions import fork_book as _fork  # noqa: PLC0415

    result = _fork(inventory=inventory, store=store, create_book=create_book, anchor=anchor,
                   source_book_uuid=source_book_uuid, at_root_kuri=at_root_kuri,
                   forked_by=_actor(signer), signer=signer, configurator=configurator,
                   purpose=purpose, label=label, committed_at=committed_at or _now_iso())
    return {"tool": "fork_book", **result, "deployed": False, "deploy_asks": [],
            "reason": (f"forked book {source_book_uuid} at {at_root_kuri} into new book "
                       f"{result['book_uuid']} (channel {result['channel_id']}). The content is SHARED — "
                       f"nothing was copied — and the source book was not moved.")}


# ---- registry wiring (dispatch adapters) -------------------------------------------------


def _versions_cfg(ctx: Any) -> "VersionsConfig":
    """The `VersionsConfig` for this run: the caller's `ctx.config` if it IS one, else built from the
    non-secret env. A `DeployConfig` (what the console builds for the deploy routes) is ADOPTED for its
    inventory coords — the version records live in the same custodian book the deploy records do."""
    cfg = getattr(ctx, "config", None)
    if isinstance(cfg, VersionsConfig):
        return cfg
    env_cfg = VersionsConfig.from_env()
    if isinstance(cfg, DeployConfig):
        return VersionsConfig(inventory_book_uuid=cfg.inventory_book_uuid or env_cfg.inventory_book_uuid,
                              inventory_channel_id=cfg.inventory_channel_id or env_cfg.inventory_channel_id)
    return env_cfg


@tool("revert_to_previous_root_kuri")
def _revert_tool(ctx: Any, **params: Any) -> dict:
    _refuse_hand_stamped("revert_to_previous_root_kuri", params)
    stack = _require_stack(ctx, "revert_to_previous_root_kuri")
    book_uuid = str(params.get("book_uuid") or "")
    # THE CHAIN OBJECT IS THE MNEMBOOK CLIENT (`stack.mnembook`), never `ctx.chain` — the trap
    # `tools.governance.fulfil_connect_book` documents at length, walked into again here. `ctx.chain` is a
    # `mnembook.cloud_chain.CloudChain` (see `custodian_toolbox.context`), which exposes the idempotent
    # `ensure_listener`/`ensure_actant` and nothing else; it has no `channel_custodian_metadata`, no
    # `channel_commit_head`, no `channel_adhoc_arikuri_allowed`, no lock pair, no
    # `update_custodian_metadata`, and no `__getattr__` to forward them. The revert calls all six, so on
    # the console path this was an `AttributeError` on the first read — and on the autoapprover path,
    # which builds `ToolContext(chain=None, …)` (`autoapprover/api.py`), an `AttributeError` on `None`,
    # reached AFTER the fail-closed Stack gate had already passed. The client is on the stack and has all
    # six, so it is taken from there, exactly as `fulfil_connect_book` takes it.
    return revert_to_previous_root_kuri(chain=stack.mnembook,
                                        store=stack.book_store(book_uuid),
                                        inventory=live_inventory(_versions_cfg(ctx), ctx),
                                        signer=getattr(ctx, "signer", None), **params)


@tool("fork_book")
def _fork_book_tool(ctx: Any, **params: Any) -> dict:
    """REFUSED ON THE LIVE PATH, before anything is created. See `_refuse_live_fork`."""
    _refuse_hand_stamped("fork_book", params)
    _require_stack(ctx, "fork_book")
    _refuse_live_fork()


# ---- live wiring (production only) -------------------------------------------------------


@dataclass(frozen=True)
class VersionsConfig:
    """The env the live version factories need: the custodian inventory book the records live in. No
    secrets — the book rides the injected Stack."""

    inventory_book_uuid: str = ""
    inventory_channel_id: str = ""

    @classmethod
    def from_env(cls, env: Optional[dict] = None) -> "VersionsConfig":
        import os  # noqa: PLC0415
        e = env if env is not None else os.environ
        return cls(inventory_book_uuid=e.get("MNEM_INVENTORY_BOOK_UUID", ""),
                   inventory_channel_id=e.get("MNEM_INVENTORY_CHANNEL", ""))


def _require_stack(ctx: Any, kind: str) -> Any:
    """The Stack, or a `NotImplementedError` (→ 501) NAMING what is missing. Fails CLOSED for
    `live_inventory`'s reason: without a stack there is no store to prove a root readable against, and a
    tool that degraded to "assume it reads" would anchor on exactly the faith this design refuses."""
    stack = getattr(ctx, "stack", None)
    if stack is None:
        raise NotImplementedError(
            f"{kind} needs a bootstrap Stack on the ToolContext — it is where the book's content store "
            f"(to PROVE the target root is readable), the chain read, and the anchor all come from. "
            f"There is no degraded mode: a revert that could not check the root would anchor on faith, "
            f"which is the one thing this tool exists to refuse.")
    return stack


def _refuse_live_fork() -> None:
    """THE FORK HAS NO LIVE WIRING, and this is where it says so — before `create_book`, which is the
    only ordering that costs nothing.

    The seam that used to sit here did `stack.book_for(new_book).load(at_root_kuri)` and could not work:
    content stores are namespaced PER BOOK (`bootstrap.stack.Stack.make_store` →
    `LocalDirBackend(base/<book_uuid>)` / `CloudObjectStoreBackend(prefix=f"{prefix}{book_uuid}/")`), so
    the brand-new book's store holds not one of the source's objects and the load raises `ContentError:
    unknown kuri`. And it raised AFTER `create_book`, which is an on-chain act — a channel, a bound uuid,
    a triage grant, none of it reversible — so every fork attempt burned a channel and left a permanently
    empty book behind. That is the precise failure `physical.book_versions.fork_book` orders its OWN
    readability check to avoid, defeated one layer up by a store that reads the wrong namespace.

    **COPYING THE CLOSURE IS NOT THE MISSING PIECE EITHER**, which is why this refuses rather than
    reaching for `content.replicate.copy_missing`. Two things are absent, and copying answers only one:
    the bytes are in the wrong namespace, AND they are sealed under the SOURCE book's key, which the
    per-book keyring will not hand to another book (it raises for an un-recorded book rather than falling
    back to a default). A fork that copied the tree would produce a book holding every byte and able to
    decrypt none of them — green at the coordinates, unreadable in use. It would also, on its own, turn
    the act this design is built on from one channel creation and one anchor into a full duplication of
    the book; whether an isolated timeline is worth a second copy of a 10 GB tree is the operator's
    judgement about cost, and it is not one to make silently on their behalf inside a bug fix.

    So: refuse, name both halves, and burn nothing. `physical.book_versions.fork_book` stays whole and
    tested against fakes, ready for whichever cross-book read story lands."""
    from physical.book_versions import CrossBookContentUnreachable  # noqa: PLC0415

    raise CrossBookContentUnreachable(
        "fork_book cannot run against a live deployment yet, and it refuses BEFORE creating anything so "
        "that no attempt burns a channel. A fork gives a new book a root whose objects belong to the "
        "source book, and the new book can reach neither half of them: content stores are namespaced per "
        "book (`<prefix><book_uuid>/`), so the new book's store holds none of those objects; and the "
        "leaves are sealed under the source book's key, which the per-book keyring will not resolve for "
        "another book. Copying the closure across would fix the first and leave the second — a book "
        "holding every byte and able to decrypt none — as well as making a fork cost a full duplicate of "
        "the tree, which is a decision about storage this tool must not take on an operator's behalf. "
        "Nothing was created, no channel was consumed, and the source book was not touched.")
