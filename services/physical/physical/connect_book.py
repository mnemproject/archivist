"""`connect_book` — book A subscribes to book B's channel, as a FIRST-CLASS GOVERNANCE ACT.

This makes "let book A read (and maybe write) book B's channel" a human-approved request kind instead of an
operator script run out of band. The motivating case: mnembyte listening on a user's OWN channel so the
user's posts can ride the public timeline — today that seat is granted by a hand-run script, which means the
grant leaves no auditable governance trail and nobody had to approve it on the record.

WHAT THE CHAIN ACTUALLY OFFERS — TWO MECHANISMS, NOT ONE FLAG
------------------------------------------------------------
The metarium pallet has two separate channel-ACL extrinsics, and this module models them as two separate
mechanisms because that is what they are:

  * `listener`  = READ.        `node_added_to_channel_listener_set{channel_id, listener}`
  * `actant`    = READ+WRITE.  `node_added_to_channel_actant_set{channel_id, actant_node}`

Both are signed by the channel's CONFIGURATOR (else `CallForbidden`), and both require the grantee to be a
FUNDED member of the global scribe set (else `InvalidNode`) — see `mnembook.client` module docstring.

They are two extrinsics, so THEY FAIL INDEPENDENTLY. A `read_write` connection whose listener add landed and
whose actant add did not is NOT a success: the grantee can read and silently cannot write, and a green `done`
would tell both the requester and the approver that the connection is complete. So the outcome of EACH
mechanism is recorded on its own and the request reaches `done` ONLY when every mechanism the access level
requires landed; anything less is `failed` WITH A REASON naming which mechanism did not. A boolean `write`
flag could not express this — it would collapse "read ok, write not granted" into a single true/false and
lose exactly the distinction that has to render as a failure.

NON-DELEGABLE, EXPLICITLY
------------------------
`connect_book` is in `physical.policy.NON_DELEGABLE_KINDS`, not merely absent from the autoapprover's
`SUPPORTED_KINDS`. A kind that grants access must never be auto-fulfillable, and a wall that rests on an
omission from a dispatch table is one line away from being removed by a future executor. See the comment at
`policy.NON_DELEGABLE_KINDS`.

THE REFUSAL PATH IS NOT AN EXISTENCE ORACLE
-------------------------------------------
`connect_book` names another principal's book by uuid. If the reply distinguished "no such book" from "that
book exists but is not yours to see" from "the approver said no", then anyone able to file a request could
enumerate the deployment's private books by watching which refusal came back — a probe with a governance
paper trail, which is worse than a bare probe. So `refuse_connect_book` emits ONE reply
(`CONNECT_REFUSAL_REPLY`) for all three causes, byte-identical. The APPROVER sees the real cause (it is the
`cause` on the returned `ConnectRefusal`, and it is logged at INFO custodian-side); the requester's leaf
carries only the constant. This is why the cause is deliberately NOT written to the request's `result`: the
request book is readable by the requester, so a `result.cause` would be the oracle by another route.

THE HUMAN-APPROVAL GATE IS ENFORCED HERE, NOT ASSUMED OF THE CALLER
-------------------------------------------------------------------
`fulfil_connect_book` REFUSES a request that is not in `CONNECT_APPROVED_STATUS`, and refuses one whose
status is terminal. Before that check existed, "requires human approval" was an unwritten CALLER contract:
a loop that called fulfilment straight off a `pending` leaf would have granted channel access with nobody
on the record, and a loop that re-fulfilled a `rejected` leaf would have granted access a human explicitly
DECLINED. Both refusals raise BEFORE any validation, any chain read and any extrinsic, and write nothing —
a guard that recorded a failure onto the leaf it is protecting would itself be the corruption.

A DUPLICATE-ADD ERROR IS `adopted`, NOT `failed`
------------------------------------------------
`_already_seated` is a read, and a read can fail transiently. When it does it returns False (a missing read
must never become a silent skip), so the grant is ATTEMPTED — and the pallet then correctly rejects the
duplicate with `NodeAlreadyExistsInChannel*Set`. Treating that as `failed` would record a REAL, LIVE grant
as a terminal failure: the audit trail this kind exists to create would then disagree with the chain, and
because `failed` is terminal the true outcome could never be corrected on that leaf. So a duplicate/already
error maps to `OUTCOME_ADOPTED` — the post-condition holds, which is precisely what `adopted` means.

WHAT A REQUESTER MAY READ ABOUT A FAILURE
-----------------------------------------
The same oracle rule that governs refusals governs FAILURES. `result.reason` lands on a leaf the REQUESTER
can read, so it names the MECHANISM and nothing else — never raw pallet/chain text, which can carry the
configurator address, the channel id, other books' identifiers and the pallet's own error names. The raw
detail goes custodian-side: logged at WARNING, and returned to the caller under `cause` (never filed) —
the same split as `ConnectRefusal.reply` (requester) vs `ConnectRefusal.cause` (approver).

THE grantee ↔ subscriber_book_uuid INVARIANT IS OPTIONALLY ENFORCED, AND OTHERWISE APPROVER-VERIFIED
----------------------------------------------------------------------------------------------------
`params.grantee` is the address seated on B's channel and `params.subscriber_book_uuid` is book A, but
NOTHING IN THE REQUEST BINDS THEM: a request may name book A and an address that has nothing to do with
book A, and an approver's console would render that pairing as though it were verified. This module cannot
enforce it unaided — `physical` deliberately holds no book_uuid → authorised-address mapping (it never
imports `mnembook`, and the duck-typed `chain` surface has no such read either), so resolving A's addresses
is not a capability it has. So the invariant is INJECTABLE: pass `subscriber_holds_grantee(book_uuid,
grantee) -> bool` and both `preflight_connect_book` (so the APPROVER sees the mismatch before saying yes)
and `fulfil_connect_book` (so an approval cannot outrun it) will block on it. Omit it and the pairing is
APPROVER-VERIFIED, not code-enforced — stated here out loud rather than left as a silent gap. A caller that
CAN resolve A's addresses should always pass it.

DELETION IS NOT REVOCATION
--------------------------
There is deliberately NO `disconnect_book` kind and no un-grant function in this module. Removing an address
from a channel's listener set does not un-read what it already read, and the book's per-book content key is
already in the grantee's hands — so an "un-connect" would advertise a symmetric operation that does not
exist. Real revocation is a KEY ROTATION (re-key the book, re-seal to the remaining holders), which is a
separate and much heavier act. Shipping a tidy-looking inverse here would be a lie about what it undoes.

Every collaborator is DUCK-TYPED (`physical` never imports `mnembook`): `chain` needs
`is_node_in_scribe_set` / `free_balance` / `channel_listeners` / `channel_actants` / `add_listener` /
`add_actant` — the `MnembookClient` surface, faked in tests.
"""
from __future__ import annotations

import logging

from dataclasses import dataclass
from typing import Any, Callable, Optional
from uuid import UUID, uuid5

_log = logging.getLogger(__name__)

CONNECT_BOOK_KIND = "connect_book"

# --- the two mechanisms, and which ones each access level requires -----------------------------------
MECHANISM_LISTENER = "listener"        # read  — node_added_to_channel_listener_set
MECHANISM_ACTANT = "actant"            # write — node_added_to_channel_actant_set (read+write)
CONNECT_MECHANISMS = (MECHANISM_LISTENER, MECHANISM_ACTANT)

# `read_write` requires BOTH: the codebase's writer tier is actant + listener everywhere it is granted
# (`bootstrap.stack.grant_on_book`, `mnembook.cloud_chain.seat`) — an actant that is not also a listener
# cannot read back its own writes. Ordered listener-first so a read seat exists before a write seat.
ACCESS_MECHANISMS: dict = {
    "read": (MECHANISM_LISTENER,),
    "read_write": (MECHANISM_LISTENER, MECHANISM_ACTANT),
}

# --- per-mechanism outcomes -------------------------------------------------------------------------
OUTCOME_GRANTED = "granted"            # the extrinsic landed in this fulfilment
OUTCOME_ADOPTED = "adopted"            # already seated — the existing grant is adopted, never re-granted
OUTCOME_FAILED = "failed"              # attempted and did not land
OUTCOME_NOT_REQUESTED = "not_requested"    # this access level does not need this mechanism
# The outcomes that MEAN the mechanism's post-condition holds. `done` requires every REQUIRED mechanism to
# be in here — asserted against this tuple rather than by listing strings at each call site.
SATISFIED_OUTCOMES = (OUTCOME_GRANTED, OUTCOME_ADOPTED)

# --- the human-approval gate ------------------------------------------------------------------------
# WHICH status means "a human approved this". `pending` is the un-reviewed ask; `in_progress` is what an
# authority advances a request to once it has APPROVED it and taken the work on (see
# `requests.REQUEST_STATUSES` and `Inventory.update_request_status`). There is deliberately no `approved`
# status to point at — `REQUEST_STATUSES` is a closed vocabulary and does not contain one, so `in_progress`
# IS the approved-and-being-fulfilled state, and `physical.requests` rejects "approved" outright.
CONNECT_APPROVED_STATUS = "in_progress"

# The statuses a request never moves OUT of. A retry is a NEW request leaf, never a re-advance of a settled
# one, so fulfilling a terminal leaf would overwrite a settled governance record — and on a `rejected` leaf
# would grant the access a human explicitly declined. Kept as DATA so the wall is enumerable and so a test
# can pin that this tuple ⊎ the non-terminal statuses covers ALL of `requests.REQUEST_STATUSES`: a status
# added to that vocabulary then cannot land without being classified here.
TERMINAL_REQUEST_STATUSES = ("done", "rejected", "closed", "failed")

# --- the funded-scribe-set precondition -------------------------------------------------------------
# The pallet rejects an ACL add for a node that is not a funded scribe with `InvalidNode` — an opaque error
# that tells the operator nothing about what to do. Surfaced UP FRONT instead (`preflight_connect_book`), so
# a request that cannot succeed says why before any extrinsic is attempted.
DEFAULT_MIN_PLANCKS = 1
SCRIBE_PRECONDITION = (
    "the grantee must be a FUNDED member of the on-chain scribe set before any channel ACL grant — the "
    "metarium pallet rejects a non-scribe or zero-balance node with InvalidNode. Seat it first "
    "(force_add_node_to_scribe_set + a funding transfer; mnembook.cloud_chain.ensure_scribe / ensure_funded)")

# --- refusal: ONE reply, three causes ---------------------------------------------------------------
REFUSAL_NOT_FOUND = "not_found"        # no such book / no channel for it
REFUSAL_NOT_VISIBLE = "not_visible"    # it exists, but not to this requester
REFUSAL_DECLINED = "declined"          # the approver said no
REFUSAL_CAUSES = (REFUSAL_NOT_FOUND, REFUSAL_NOT_VISIBLE, REFUSAL_DECLINED)

# THE ONE REPLY. Byte-identical for every cause in `REFUSAL_CAUSES` — see the module docstring. It must not
# name the book, the channel, the cause, or anything else that varies with WHY: any field that varies is the
# oracle. Deliberately free of interpolation so it cannot accidentally acquire one.
CONNECT_REFUSAL_REPLY = (
    "connect_book was not granted. No connection was made and no access was changed. If you believe this "
    "connection should be available to you, take it up with the custodian out of band.")

# --- what a REQUESTER may read about a mechanism FAILURE ---------------------------------------------
# Raw pallet/chain text must not reach `result.reason`: the request book is readable by the REQUESTER, and a
# chain error can name the configurator address, the channel id, other books' identifiers and the pallet's
# own error names — which rebuilds, by another route, the existence oracle `refuse_connect_book` exists to
# prevent. The leaf therefore gets the MECHANISM name plus this note; the raw text goes custodian-side (a
# WARNING log, and the `cause` list on the RETURNED dict, which is never filed).
CHAIN_DETAIL_WITHHELD = "the chain detail is custodian-side and is deliberately not in this record"

# Pallet error fragments that mean "the post-condition ALREADY HOLDS" — an idempotent ADOPT, never a
# failure. This is the SAME conservative substring match as `mnembook.cloud_chain._ALREADY_MARKERS`, and it
# is duplicated rather than imported ON PURPOSE: `physical` never imports `mnembook` (the chain is duck-typed
# throughout this module), so importing it would invert the dependency the whole layer is built on. Matched
# case-insensitively against `str(exc)` because the pallet ships no typed subclass and its error text varies
# by runtime version — the same reason `content.kilai._is_lock_contention` keys off `str(exc)`.
ALREADY_SEATED_MARKERS = ("already", "AlreadyExists", "DuplicateNode", "NodeAlreadyExists",
                          "AlreadyMember", "AlreadyInSet")

# The dedup key namespace — see `connection_key`.
_CONNECTION_UUID_NAMESPACE = UUID("e3f4a5b6-7c8d-4e9f-a0b1-c2d3e4f5a6b7")


class ConnectBookError(ValueError):
    """A `connect_book` request this module refuses to reason about at all (wrong kind, malformed params) —
    an author/caller bug, distinct from a governance REFUSAL (`refuse_connect_book`) and from a mechanism
    failure (a `failed` fulfilment). Never carries the refusal-path reply."""


@dataclass(frozen=True)
class ConnectRefusal:
    """A refusal, split into the two things that must NOT be the same object.

    `reply` is what the REQUESTER reads — `CONNECT_REFUSAL_REPLY`, identical for every cause.
    `cause` is what the APPROVER/operator sees — one of `REFUSAL_CAUSES`. It is returned to the caller and
    logged custodian-side; it is NEVER written to the request leaf (the requester can read that)."""
    cause: str
    reply: str = CONNECT_REFUSAL_REPLY


def connection_key(request: dict) -> str:
    """The request-derived DEDUP KEY for the connection a `connect_book` asks for — a uuid5 over
    (target book, subscriber book, grantee). Re-approving the same connection therefore lands on the same
    key, which is what lets fulfilment ADOPT an existing grant instead of double-granting.

    `access` is deliberately NOT in the key. The key identifies the CONNECTION (this grantee, on this book,
    for this subscriber); the access level is the LEVEL on that connection, not a second connection. So a
    later `read_write` ask over an existing `read` connection is an UPGRADE: it adopts the listener seat
    already in place and adds only the actant. Folding `access` in would mint a second key for the same
    seat and the listener add would look like a fresh grant when it is not.

    `reason` and `channel_id` are excluded too — free text and a re-resolved hint must not change identity.
    (Contrast the request's own `uuid`, which folds ALL of `params`: two asks differing only in `reason` are
    two distinct request leaves — correct, they are two distinct asks — but ONE connection.)"""
    params = _params(request)
    seed = (f"connection:{request.get('target')}:{params.get('subscriber_book_uuid')}:"
            f"{params.get('grantee')}")
    return str(uuid5(_CONNECTION_UUID_NAMESPACE, seed))


def _params(request: dict) -> dict:
    return dict(request.get("params") or {})


def _check_kind(request: dict) -> None:
    from .requests import canonical_kind
    if canonical_kind(request.get("kind") or "") != CONNECT_BOOK_KIND:
        raise ConnectBookError(f"not a connect_book request: kind={request.get('kind')!r}")


def _check_approved(request: dict) -> None:
    """The HUMAN-APPROVAL GATE. Raises unless `request` is in `CONNECT_APPROVED_STATUS`, and raises on a
    TERMINAL leaf — checked in that order so a settled record gets the more specific message.

    It RAISES rather than recording a `failed` outcome, deliberately: neither case is a fulfilment result. A
    not-yet-approved leaf must be left exactly as the approver will find it, and writing anything at all onto
    a terminal leaf is the corruption this guard exists to prevent — a guard that filed a failure onto the
    record it protects would defeat itself. Raising also means no extrinsic is attempted, so a mis-sequenced
    caller cannot leave a half-connection behind."""
    status = request.get("status")
    if status in TERMINAL_REQUEST_STATUSES:
        raise ConnectBookError(
            f"connect_book {request.get('uuid')} is already settled (status={status!r} is terminal) — a "
            f"settled governance record is never re-fulfilled; a retry is a NEW request leaf. Re-fulfilling "
            f"a 'rejected' leaf would grant access a human explicitly declined")
    if status != CONNECT_APPROVED_STATUS:
        raise ConnectBookError(
            f"connect_book {request.get('uuid')} is NOT APPROVED (status={status!r}; fulfilment requires "
            f"{CONNECT_APPROVED_STATUS!r}) — this kind grants channel access, so a human approval must be on "
            f"the record before any grant is attempted")


def _is_already_seated_error(exc: Exception) -> bool:
    """Does this chain error mean the grantee is ALREADY seated (the post-condition holds)? See
    `ALREADY_SEATED_MARKERS` for why this is a substring match and why it is not imported from `mnembook`."""
    text = str(exc).lower()
    return any(marker.lower() in text for marker in ALREADY_SEATED_MARKERS)


def required_mechanisms(request: dict) -> tuple:
    """The mechanisms this request's access level requires, in grant order. Raises on an access level outside
    `ACCESS_MECHANISMS` — re-checked HERE at the decision and never trusted from the request author, the same
    rule the x:enum walls follow (jsonschema does not enforce x:enum, so a hand-built leaf can carry
    anything)."""
    access = _params(request).get("access")
    if access not in ACCESS_MECHANISMS:
        raise ConnectBookError(f"connect_book access {access!r} not in {tuple(ACCESS_MECHANISMS)}")
    return ACCESS_MECHANISMS[access]


def preflight_connect_book(chain: Any, request: dict, *,
                           min_plancks: int = DEFAULT_MIN_PLANCKS,
                           subscriber_holds_grantee: Optional[Callable] = None) -> list[str]:
    """The BLOCKING preconditions for this request, as human-readable strings — empty list when clear.

    Surfacing this is the whole point: without it the pallet's `InvalidNode` is the operator's only signal,
    and `InvalidNode` does not say "your grantee is not a funded scribe". Checked (read-only, no extrinsic):
      * the grantee is in the global scribe set (`is_node_in_scribe_set`);
      * the grantee has at least `min_plancks` free balance (`free_balance`);
      * `subscriber_holds_grantee(subscriber_book_uuid, grantee)` — the grantee↔subscriber BINDING, when the
        caller can supply that mapping. Nothing in the REQUEST binds those two fields, so without this a
        request can name book A alongside an address unrelated to book A and an approver's console renders
        the pairing as if it were verified. This module cannot resolve it unaided (`physical` holds no
        book_uuid → address mapping — see the module docstring), so it is injected; omitted, the pairing is
        APPROVER-VERIFIED rather than code-enforced.
    The first two are the pallet's own gate on ANY channel actant/listener add.

    Call it BEFORE approving (so the approver sees a doomed request as doomed) and again inside
    `fulfil_connect_book` (so an approval that raced a de-funding still fails with the reason, not
    opaquely). A `chain` that does not expose a check — or an omitted `subscriber_holds_grantee` — is treated
    as "cannot verify" and does NOT block: a missing read must not manufacture a refusal."""
    _check_kind(request)
    params = _params(request)
    grantee = params.get("grantee")
    if not grantee:
        raise ConnectBookError("connect_book needs params.grantee (the address to be seated)")

    problems: list[str] = []
    is_scribe: Optional[Callable] = getattr(chain, "is_node_in_scribe_set", None)
    if callable(is_scribe) and not is_scribe(grantee):
        problems.append(f"grantee {grantee} is NOT in the on-chain scribe set — {SCRIBE_PRECONDITION}")
    balance: Optional[Callable] = getattr(chain, "free_balance", None)
    if callable(balance):
        free = int(balance(grantee) or 0)
        if free < min_plancks:
            problems.append(f"grantee {grantee} free balance {free} < {min_plancks} plancks (unfunded) — "
                            f"{SCRIBE_PRECONDITION}")
    subscriber = params.get("subscriber_book_uuid")
    if callable(subscriber_holds_grantee) and not subscriber_holds_grantee(subscriber, grantee):
        problems.append(f"grantee {grantee} is NOT held by subscriber book {subscriber} — the request pairs "
                        f"a book with an address that does not belong to it, so approving it would seat a "
                        f"principal the request never actually showed the approver")
    return problems


def _already_seated(chain: Any, channel_id: int, mechanism: str, grantee: str) -> bool:
    """Is the mechanism's post-condition already true on-chain? Read-only; an unavailable read returns
    False (take the write path — `ensure_*`-style idempotence, never a silent skip on a failed read)."""
    reader = getattr(chain, "channel_listeners" if mechanism == MECHANISM_LISTENER else "channel_actants",
                     None)
    if not callable(reader):
        return False
    try:
        return grantee in (reader(channel_id) or [])
    except Exception:                                          # noqa: BLE001 — duck-typed chain read
        return False


def _grant(chain: Any, channel_id: int, mechanism: str, grantee: str, *, signer: Any) -> None:
    call = getattr(chain, "add_listener" if mechanism == MECHANISM_LISTENER else "add_actant")
    call(channel_id, grantee, signer=signer)


def fulfil_connect_book(inventory: Any, request: dict, *, chain: Any, channel_id: int,
                        configurator_signer: Any, signer: Any, committed_at: str,
                        min_plancks: int = DEFAULT_MIN_PLANCKS,
                        subscriber_holds_grantee: Optional[Callable] = None) -> dict:
    """Fulfil ONE APPROVED `connect_book` request: drive each mechanism the access level requires, then
    advance the request to `done` (all required mechanisms satisfied) or `failed` (anything less) with a
    reason. Returns the `result` window written onto the request leaf, PLUS a `cause` key that is
    custodian-side only and deliberately NOT filed (see below).

    APPROVAL IS ENFORCED, NOT ASSUMED. The request must be in `CONNECT_APPROVED_STATUS`, and must not be
    terminal — `_check_approved` raises otherwise, before any validation, chain read or extrinsic, and writes
    nothing. This kind grants channel access; leaving "a human approved this" to a caller convention is the
    one thing that would make the whole governance wrapper decorative.

    `channel_id` is book B's channel, RESOLVED BY THE CALLER from the target book_uuid — never taken from
    `params.channel_id`, which is a requester-supplied hint (trusting it would let a requester redirect the
    grant onto a channel they named rather than the book they asked for). `configurator_signer` signs the ACL
    extrinsics (the pallet requires the channel's configurator); `signer` writes the request book.

    PARTIAL IS FAILURE. Each mechanism is attempted independently and its outcome recorded separately
    (`granted` / `adopted` / `failed` / `not_requested`); the request is `done` ONLY when every REQUIRED
    mechanism's outcome is in `SATISFIED_OUTCOMES`. A listener that landed while the actant did not is
    `failed` — the connection is not what was approved, and a green `done` would say it was. The mechanisms
    that DID land are left in place and reported: they are real grants, and silently pretending otherwise
    would make the audit disagree with the chain.

    IDEMPOTENT on `connection_key`: a mechanism already seated is `adopted`, not re-granted (the pallet
    rejects a duplicate add outright, and more importantly a re-approval must not read as a second grant in
    the audit trail). A re-approval is a NEW approved request leaf for the SAME `connection_key` — not a
    second run over a settled leaf, which `_check_approved` refuses — and it lands `done` having granted
    nothing new.

    A DUPLICATE-ADD ERROR IS `adopted`. `_already_seated` returns False on an unavailable read, so a
    TRANSIENT read failure sends a genuinely-seated grantee down the write path, where the pallet rejects the
    duplicate. Recording that as `failed` would file a real live grant as a terminal failure and put the audit
    trail permanently at odds with the chain, so `_is_already_seated_error` maps it to `OUTCOME_ADOPTED`.

    THE REQUESTER'S `reason` CARRIES NO CHAIN TEXT. `result.reason` names only the mechanisms and
    `CHAIN_DETAIL_WITHHELD`; the raw error strings ride the returned `cause` list and a WARNING log,
    custodian-side. Same split as `ConnectRefusal.reply` vs `.cause`, for the same oracle reason.

    The funded-scribe precondition is RE-CHECKED here (an approval can race a de-funding), as is
    `subscriber_holds_grantee` when supplied; when either does not hold the request goes straight to `failed`
    with the precondition spelled out — no extrinsic is attempted, so no half-connection is created by a
    doomed run."""
    _check_kind(request)
    _check_approved(request)
    from .requests import _validate_connect_book_params
    params = _params(request)
    _validate_connect_book_params(params, request.get("target"))
    grantee = params["grantee"]
    needed = required_mechanisms(request)
    key = connection_key(request)

    outcomes = {m: OUTCOME_NOT_REQUESTED for m in CONNECT_MECHANISMS}
    base_result = {"connection_key": key, "access": params["access"],
                   "subscriber_book_uuid": params["subscriber_book_uuid"],
                   "grantee": grantee, "channel_id": int(channel_id),
                   "mechanisms_required": list(needed)}

    # (0) the preconditions, re-checked at the decision. A doomed request attempts NOTHING. These strings are
    # OURS (not chain text) and name only what the requester already supplied, so they are safe on the leaf.
    blocked = preflight_connect_book(chain, request, min_plancks=min_plancks,
                                     subscriber_holds_grantee=subscriber_holds_grantee)
    if blocked:
        return _advance(inventory, request, "failed", signer=signer, committed_at=committed_at,
                        result={**base_result, **outcomes,
                                "reason": "precondition not met: " + "; ".join(blocked)})

    # (1) each mechanism, INDEPENDENTLY. One failing does not skip the rest: the operator needs the full
    # picture of what landed, and a mechanism that succeeded is a real grant that must be reported.
    # `causes` collects the RAW chain text for the custodian; it never reaches the leaf.
    causes: list[str] = []
    for mechanism in needed:
        if _already_seated(chain, channel_id, mechanism, grantee):
            outcomes[mechanism] = OUTCOME_ADOPTED     # idempotent — adopt, never double-grant
            continue
        try:
            _grant(chain, channel_id, mechanism, grantee, signer=configurator_signer)
            outcomes[mechanism] = OUTCOME_GRANTED
        except Exception as exc:                       # noqa: BLE001 — duck-typed chain error
            if _is_already_seated_error(exc):
                # The post-condition HOLDS — `_already_seated`'s read must have failed transiently and sent a
                # genuinely-seated grantee down the write path. Recording `failed` here would file a REAL
                # grant as a terminal failure and leave the audit permanently disagreeing with the chain.
                outcomes[mechanism] = OUTCOME_ADOPTED
                _log.info("connect_book %s: %s already seated (chain rejected the duplicate add) — ADOPTED, "
                          "not failed: %s", request.get("uuid"), mechanism, exc)
                continue
            outcomes[mechanism] = OUTCOME_FAILED
            causes.append(f"{mechanism}: {exc}")       # custodian-side ONLY — never filed (oracle)

    # (2) done ONLY if every required mechanism is satisfied — asserted against SATISFIED_OUTCOMES.
    unsatisfied = [m for m in needed if outcomes[m] not in SATISFIED_OUTCOMES]
    if unsatisfied:
        # The requester-readable reason names the MECHANISMS and nothing else. Raw chain text is withheld:
        # it can carry the configurator address, the channel id and other books' identifiers, and this leaf
        # is readable by the requester — see CHAIN_DETAIL_WITHHELD.
        reason = (f"PARTIAL connection — required {list(needed)}, not satisfied {unsatisfied}. "
                  f"{CHAIN_DETAIL_WITHHELD}")
        result = {**base_result, **outcomes, "reason": reason}
        # The custodian's line gets the raw detail; the LEAF does not.
        _log.warning("connect_book %s partial: %s | chain detail (custodian-side): %s",
                     request.get("uuid"), reason, "; ".join(causes) or "none")
        filed = _advance(inventory, request, "failed", signer=signer, committed_at=committed_at,
                         result=result)
        return {**filed, "cause": causes}
    result = {**base_result, **outcomes,
              "adopted": all(outcomes[m] == OUTCOME_ADOPTED for m in needed)}
    return _advance(inventory, request, "done", signer=signer, committed_at=committed_at, result=result)


def refuse_connect_book(inventory: Any, request: dict, *, cause: str, signer: Any, committed_at: str,
                        at: str) -> ConnectRefusal:
    """REFUSE a `connect_book` and write the requester's reply — `CONNECT_REFUSAL_REPLY`, byte-identical for
    every `cause` in `REFUSAL_CAUSES`. Returns the `ConnectRefusal` so the caller (the operator's console /
    the request loop) has the real cause; the cause is also logged custodian-side.

    The leaf gets `status="rejected"` + the constant `response` and NOTHING that varies with the cause — no
    `result`, no cause field, no cause-specific label. The request book is readable by the requester, so any
    varying field would rebuild the existence oracle this function exists to prevent: with three
    distinguishable replies, filing `connect_book` against a guessed book_uuid becomes a membership test for
    the deployment's private books.

    `at` is the caller's clock (like every other `committed_at`/`created_at` in this codebase) — passing
    `datetime.now()` here would make the refusal non-deterministic and un-testable for byte-identity.

    A TERMINAL leaf is refused outright (the same wall `fulfil_connect_book` carries). Unlike fulfilment this
    does NOT require `CONNECT_APPROVED_STATUS` — declining a `pending` ask is the normal path, and declining
    one already taken on (`in_progress`) is legitimate too. But re-refusing a SETTLED leaf would overwrite a
    settled governance record, and on a `done` leaf would replace the record of a grant that really happened
    with a rejection that never did. Not one of the #444 review's findings, but the same hazard it named on
    the fulfilment path: this module's other write must not be the way in."""
    _check_kind(request)
    if request.get("status") in TERMINAL_REQUEST_STATUSES:
        raise ConnectBookError(
            f"connect_book {request.get('uuid')} is already settled (status={request.get('status')!r} is "
            f"terminal) — refusing it again would overwrite a settled governance record; on a 'done' leaf it "
            f"would replace a grant that really happened with a rejection that did not")
    if cause not in REFUSAL_CAUSES:
        raise ConnectBookError(f"refusal cause {cause!r} not in {REFUSAL_CAUSES}")
    from .requests import respond_to_request

    _log.info("connect_book %s refused (cause=%s, target=%s) — the requester's reply is the "
              "non-discriminating constant", request.get("uuid"), cause, request.get("target"))
    # through `file_answer`: built from the live leaf, pinned to the live root, and refused
    # (`RequestChangedConcurrently`) if a decision landed since `request` was read
    inventory.file_answer(request, lambda base: respond_to_request(base, CONNECT_REFUSAL_REPLY, at=at,
                                                                  status="rejected"),
                          signer=signer, committed_at=committed_at, expect_status=request.get("status"))
    return ConnectRefusal(cause=cause)


def _advance(inventory: Any, request: dict, status: str, *, signer: Any, committed_at: str,
             result: dict) -> dict:
    inventory.update_request_status(request["uuid"], status, created_at=request["created_at"],
                                    signer=signer, committed_at=committed_at, result=result,
                                    expect_status=request.get("status"))
    return result


__all__ = ["ACCESS_MECHANISMS", "ALREADY_SEATED_MARKERS", "CHAIN_DETAIL_WITHHELD",
           "CONNECT_APPROVED_STATUS", "CONNECT_BOOK_KIND", "CONNECT_MECHANISMS", "CONNECT_REFUSAL_REPLY",
           "ConnectBookError", "ConnectRefusal", "MECHANISM_ACTANT", "MECHANISM_LISTENER",
           "OUTCOME_ADOPTED", "OUTCOME_FAILED", "OUTCOME_GRANTED", "OUTCOME_NOT_REQUESTED",
           "REFUSAL_CAUSES", "REFUSAL_DECLINED", "REFUSAL_NOT_FOUND", "REFUSAL_NOT_VISIBLE",
           "SATISFIED_OUTCOMES", "SCRIBE_PRECONDITION", "TERMINAL_REQUEST_STATUSES", "connection_key",
           "fulfil_connect_book", "preflight_connect_book", "refuse_connect_book", "required_mechanisms"]
