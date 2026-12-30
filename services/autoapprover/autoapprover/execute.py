"""Per-kind on-chain execution + the seal-task queue — the AUTO branch's actuator.

The service runs LOCALLY on the custodian's machine and signs with the custodian's REAL
configurator/custodian key (the same key already on this box, driving the interactive request loop) —
NOT a dedicated sub-governor key. What that key can autonomously do — and where the human is
structurally back in the loop — is encoded here:

  grant_balance  -> `balances.transfer_keep_alive(target, amount)` from the custodian's OWN funded,
                    quota-bounded balance (NEVER force_set_balance — that mints; the transfer spends
                    from the standing budget, it does not create money). The leash on the
                    decision_policy rule is that budget. Reaches `done` fully autonomously — no content
                    key, no seal.

  top_up         -> the automated top-up lane (`physical.top_up`): fund the requester's OWN address up to the
                    lower of the level it asked for and the rule's cap, sending only the shortfall, from the
                    custodian's own balance (`transfer_keep_alive`, like grant_balance). Before anything is sent:
                    the requester binding, the directory (an AGENT, or an address the directory does not list as
                    an active person's, is the custodian's to decide), a fresh balance read, and the rule's
                    cool-down / per-period / budget / use limits counted from the request book's paid leaves.
                    Any of them failing ROUTES to the custodian; nothing is refused.

  create_book    -> delegated to the SHARED `custodian_toolbox` registry (`dispatch("create_book", ...)`)
                    so the loop and the custodian console run the EXACT same composition (gate on project
                    membership → create book with the custodian as configurator → mint+persist key → writer
                    grant → register_book + key custody → try the auto key-deliverer). The Executor only maps
                    the request → tool params and the tool result → an ExecResult: `delivered` (key
                    auto-delivered to the requester's verified principal) or `in_progress` + a seal_task
                    (the SEAL IS NEVER AUTOMATED); a gate refusal comes back `routed`. Only the uuid-only /
                    no-owning pre-check stays in the loop (its actionable ROUTE reason, no chain read).

  grant_read /   -> `stack.grant_on_book` on an EXISTING book. Because the custodian is the
  grant_write       configurator of its own books, it can grant on all of them. `configured_by_service`
                    stays as the router for a grant that targets a book this custodian did NOT create
                    (e.g. another custodian's book): if that book has a different configurator,
                    execution FAILS CLEANLY and the request is ROUTEd to intelligence instead. Ends
                    `delivered` (auto-delivery) or `in_progress` + a seal_task.

  stream_capability -> a media-server PUSH capability for a media/stream book (self-serve, so the
                    custodian never hand-mints one over the shared deployment key). THE SECURITY WALL,
                    re-checked HERE at execution regardless of any decision_policy (defense in depth, like
                    the x:enum / non-delegable walls): the requester MUST be a verified on-chain ACTANT of
                    the TARGET book's channel — else NEVER mint, and ROUTE citing "requester is not an
                    actant". When the gate holds: MINT a scoped, short-lived token custodian-side
                    (CapabilityMinter over the deployment key — that key NEVER leaves this process; TTL is
                    clamped to a bounded max) and DELIVER it SEALED to the requester's verified enc_key
                    (content.capdelivery) -> `delivered` with a NON-secret result {book_uuid, exp} (the
                    token itself is world-readable NOWHERE — only in the sealed grant). No verified
                    enc_key / no deliverer -> queue a seal_task -> `in_progress` (defer, mirroring the
                    book-grant path). No minter wired -> ROUTE (the operator hasn't configured the key).

  request_keys   -> a seated address asks for a book's content key (organization plan O17 K1, amended 2026-12-08:
                    keys are delivered ON REQUEST). A hard-coded narrow rule, not a decision_policy (the kind is
                    non-delegable). The SHARED toolbox `request_keys` reads the CHAIN now: the requester (bound to
                    the filing) holds a seat on the book's channel, belongs to an active identity, and no seal
                    withholds the book from it. Pass -> the key is sealed to THAT address's own encryption key and
                    filed in its principal book -> `delivered`. Anything else ROUTEs: the leaf stays pending for the
                    custodian, with the reason noted for the requester (`result.request_keys`).

  update_whoami  -> a person's OWN profile-only update, self-published (organization plan "Profiles,
                    self-published"): a hard-coded narrow rule, not a decision_policy (the kind stays
                    non-delegable). The SHARED toolbox `update_whoami` runs with `self_publish=True`: it finds the
                    filer in the directory (the person's root, or an active machine address; never an agent, a
                    retired machine or another person), reads the sealed proposal the leaf's digest names, and
                    applies it only when it changes `PROFILE_FIELDS` alone. Names, email, `email_confirmed`,
                    `status` and `projects` ROUTE to the custodian, with a sentence for the person on the leaf.

`SUPPORTED_KINDS` is the AUTO allowlist passed to `decision.decide`. All collaborators are duck-typed
(no substrate import here) so `test_processor` drives a full cycle with fakes.
"""
from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, replace
from datetime import timedelta
from enum import Enum
from typing import Any, Callable, Mapping, Optional, Protocol

from .state import StateBook, build_seal_task

_log = logging.getLogger(__name__)

# The kinds this service can execute AUTONOMOUSLY (the AUTO allowlist). Everything else routes even
# under an allow-rule. `grant_balance` completes fully; the book grants stop at the seal;
# `stream_capability` reaches `delivered` (sealed token) or `in_progress` (defer to a seal task).
SUPPORTED_KINDS = frozenset({"grant_balance", "create_book", "grant_read", "grant_write",
                             "stream_capability", "restore", "deliver_message", "top_up", "update_whoami",
                             "request_keys", "invite_machine", "invite_actant", "confirm_machine",
                             "revoke_machine_invite"})

# Kinds the processor sends to the Executor WITHOUT a decision_policy rule, because the Executor itself applies a
# hard-coded narrow rule and routes everything else to the custodian (organization plan D3). `deliver_message` and
# `update_whoami` are non-delegable, so no standing rule can approve them — or widen these rules: see
# `Executor._deliver_message` and `Executor._update_whoami` (a person's own profile-only update, self-published).
# `request_keys` (O17 K1, 2026-12-08) is the same: `Executor._request_keys` reads the chain and delivers a book's key
# only to an address that holds a seat on it now and belongs to an active identity.
# The four machine-invite kinds (Actants PR C, docs/actants-and-invites-design.md §5 and §7) are narrow too, and
# OFF unless `AUTOAPPROVER_MACHINE_INVITES` is on: `Executor._machine_invite`.
MACHINE_INVITE_KINDS = frozenset({"invite_machine", "invite_actant", "confirm_machine", "revoke_machine_invite"})
NARROW_AUTO_KINDS = frozenset({"deliver_message", "update_whoami", "request_keys"}) | MACHINE_INVITE_KINDS

#: A3: the deployment JSON (the restore lane's shape: `directory_databook` {uuid, channel}, `directory_model`,
#: `deployment_name`, optionally `genesis`) naming the identity directory a namespace PLACEMENT consults. Its own
#: switch: the restore lane's `AUTOAPPROVER_RESTORE_DEPLOYMENT` never turns it on.
PLACEMENT_DEPLOYMENT_ENV = "AUTOAPPROVER_PLACEMENT_DEPLOYMENT"
#: B1d: for the grant_read / grant_write SEAT check only (`seat_deployment`), the path of a `{uuid, channel}` JSON file
#: naming the directory book (arann writes one when its directory is made, after the processor started). Read on
#: each use. ABSENT means "no directory yet" (nothing lists an agent). Present but malformed raises (routes).
PLACEMENT_DIRECTORY_FILE_ENV = "AUTOAPPROVER_SEAT_DIRECTORY_FILE"
#: B1d: the same JSON as `PLACEMENT_DEPLOYMENT_ENV`, for the grant_read / grant_write SEAT check ONLY (a hosted tenant's
#: provisioner sets it from the tenant's directory). It never turns A3 placement on.
SEAT_DEPLOYMENT_ENV = "AUTOAPPROVER_SEAT_DEPLOYMENT"
#: The kill switch for self-published profiles: `0` / `false` / `off` / `no` turns the narrow `update_whoami` rule
#: off (every one routes to the custodian) without touching placement or seats. Unset or anything else: ON — the
#: person decided the policy (organization plan, "Profiles, self-published").
SELF_PUBLISH_ENV = "AUTOAPPROVER_SELF_PUBLISH"


def self_publish_enabled(env: Optional[Mapping[str, str]]) -> bool:
    return str((env or {}).get(SELF_PUBLISH_ENV, "")).strip().lower() not in ("0", "false", "off", "no")


#: The kill switch for key requests: `0` / `false` / `off` / `no` turns the narrow `request_keys` rule off (every
#: request routes to the custodian) without touching placement, seats or self-published profiles. Unset or anything
#: else: ON. Modelled on `SELF_PUBLISH_ENV`.
REQUEST_KEYS_ENV = "AUTOAPPROVER_REQUEST_KEYS"


def request_keys_enabled(env: Optional[Mapping[str, str]]) -> bool:
    return str((env or {}).get(REQUEST_KEYS_ENV, "")).strip().lower() not in ("0", "false", "off", "no")


#: The switch for the machine-invite narrow rules (Actants PR C): OFF unless `1` / `true` / `on` / `yes`. Off, every
#: `invite_machine`, `invite_actant`, `confirm_machine` and `revoke_machine_invite` routes to the custodian, who
#: approves it by hand. On, `Executor._machine_invite` runs the SHARED toolbox fulfilment, which makes every check
#: itself (the asker's direct seats now, the caps, the expiry, the cool-off) and routes on any doubt. It never seats
#: anyone: `join_accept` stays the custodian's by hand (the one exception, a LISTENER seat for a self-invited machine, is
#: its own switch below, `MACHINE_LISTENERS_ENV`). Unlike the kill switches above, unset means OFF.
MACHINE_INVITES_ENV = "AUTOAPPROVER_MACHINE_INVITES"


def machine_invites_enabled(env: Optional[Mapping[str, str]]) -> bool:
    return str((env or {}).get(MACHINE_INVITES_ENV, "")).strip().lower() in ("1", "true", "on", "yes")


#: The switch for the narrow LISTENER rule (Actants PR G, `machine_listeners.MachineListenerLane`): a self-invited,
#: unclassified machine of an active person seated as a LISTENER, never an actant, without waiting for the custodian.
#: OFF unless the custodian sets it to EXACTLY `MACHINE_LISTENERS_ON` (case and all): `1`, `true`, `on`, `yes` and
#: every other value leave it off, so no blanket "turn the narrow rules on" setting, no copied template and no other
#: switch (`AUTOAPPROVER_MACHINE_INVITES` included) ever turns it on. It is read from the service's own environment
#: only, never from a deployment JSON or a request. Off, every join waits for the custodian, by hand.
MACHINE_LISTENERS_ENV = "AUTOAPPROVER_MACHINE_LISTENERS"
MACHINE_LISTENERS_ON = "seat-self-invited-listeners"


def machine_listeners_enabled(env: Optional[Mapping[str, str]]) -> bool:
    return isinstance(env, Mapping) and env.get(MACHINE_LISTENERS_ENV) == MACHINE_LISTENERS_ON


#: The switch for letting in an address the custodian already approved by hand (`address_invites.AddressInviteLane`). Like the
#: one above: OFF unless EXACTLY this value, read from the service's own environment only, and turned on by no other switch.
ADDRESS_INVITES_ENV = "AUTOAPPROVER_ADDRESS_INVITES"
ADDRESS_INVITES_ON = "let-in-approved-addresses"


def address_invites_enabled(env: Optional[Mapping[str, str]]) -> bool:
    return isinstance(env, Mapping) and env.get(ADDRESS_INVITES_ENV) == ADDRESS_INVITES_ON


def address_invites_setting(env: Optional[Mapping[str, str]]) -> str:
    """One line for the service log: whether the rule is on, and a value that was set but does not turn it on."""
    raw = (env or {}).get(ADDRESS_INVITES_ENV) if isinstance(env, Mapping) else None
    if address_invites_enabled(env):
        return f"ON ({ADDRESS_INVITES_ENV}={ADDRESS_INVITES_ON}): an address the custodian approved with that tick is let in"
    if raw is None or not str(raw).strip():
        return "off (the custodian admits every invited address by hand)"
    return f"off: {ADDRESS_INVITES_ENV} is set, but only the exact value {ADDRESS_INVITES_ON!r} turns it on"


def machine_listeners_setting(env: Optional[Mapping[str, str]]) -> str:
    """One line for the service log: whether the rule is on, and a value that was set but does not turn it on."""
    raw = (env or {}).get(MACHINE_LISTENERS_ENV) if isinstance(env, Mapping) else None
    if machine_listeners_enabled(env):
        return f"ON ({MACHINE_LISTENERS_ENV}={MACHINE_LISTENERS_ON}): self-invited unclassified machines are " \
               f"seated as listeners when every check holds; actant seats stay the custodian's"
    if raw is None or not str(raw).strip():
        return "off (the custodian seats every machine by hand)"
    return f"off: {MACHINE_LISTENERS_ENV} is set, but only the exact value {MACHINE_LISTENERS_ON!r} turns it on"


def _deployment_env(env: Optional[Mapping[str, str]], name: str) -> Optional[dict]:
    raw = (env or {}).get(name)
    if raw is None or not str(raw).strip():
        return None
    import json  # noqa: PLC0415
    try:
        dep = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"{name} is not valid JSON ({exc.__class__.__name__})") from None
    d = dep.get("directory_databook") if isinstance(dep, dict) else None
    if not isinstance(d, dict) or not d.get("uuid") or d.get("channel") in (None, "", 0, "0"):
        raise ValueError(f"{name} must be a JSON object naming directory_databook {{uuid, channel}}")
    return dep


def placement_deployment(env: Optional[Mapping[str, str]]) -> Optional[dict]:
    """The placement directory deployment from `env[PLACEMENT_DEPLOYMENT_ENV]`: None when unset or blank (the
    directory is not consulted); else a JSON object naming `directory_databook` as `{uuid, channel}` — anything else
    raises ValueError (the caller ROUTES the placement; nothing crashes)."""
    return _deployment_env(env, PLACEMENT_DEPLOYMENT_ENV)


def seat_deployment(env: Optional[Mapping[str, str]]) -> Optional[dict]:
    """B1d: the directory a grant_read / grant_write SEAT consults — `placement_deployment` when that is set, else
    `SEAT_DEPLOYMENT_ENV` (a hosted tenant), else `PLACEMENT_DIRECTORY_FILE_ENV`'s file (arann). ONLY the seat check
    reads the last two, so they never turn A3 placement on. None: not consulted. Malformed or unreadable raises
    ValueError (the caller routes)."""
    dep = placement_deployment(env)
    if dep is None:
        dep = _deployment_env(env, SEAT_DEPLOYMENT_ENV)
    if dep is not None:
        return dep
    import json  # noqa: PLC0415
    import os  # noqa: PLC0415
    path = (env or {}).get(PLACEMENT_DIRECTORY_FILE_ENV)
    if not path or not str(path).strip():
        return None
    try:
        os.stat(path)
    except FileNotFoundError:
        return None                       # ONLY a missing file is "no directory yet"; any other error routes
    except OSError as exc:
        raise ValueError(f"{PLACEMENT_DIRECTORY_FILE_ENV} ({path}) could not be read "
                         f"({exc.__class__.__name__})") from None
    try:
        with open(path) as f:
            d = json.loads(f.read() or "{}")
    except (OSError, ValueError) as exc:
        raise ValueError(f"{PLACEMENT_DIRECTORY_FILE_ENV} ({path}) could not be read "
                         f"({exc.__class__.__name__})") from None
    if not isinstance(d, dict) or not d.get("uuid") or d.get("channel") in (None, "", 0, "0"):
        raise ValueError(f"{PLACEMENT_DIRECTORY_FILE_ENV} ({path}) must name {{uuid, channel}}")
    return {"directory_databook": {"uuid": str(d["uuid"]), "channel": int(d["channel"])}, "directory_model": "identity"}


# Book grants reach `in_progress` (a seal_task is queued for a human); only grant_balance -> `done`.
FULLY_AUTONOMOUS_KINDS = frozenset({"grant_balance", "top_up"})

# TTL bounds for a minted stream capability (seconds). `params.ttl_seconds` is clamped into this range
# at fulfilment — a request/policy value is never trusted to set an unbounded lifetime.
STREAM_CAPABILITY_DEFAULT_TTL = 3600      # 1 hour
STREAM_CAPABILITY_MAX_TTL = 86400         # 24 hours (the bounded max)


class ExecStatus(str, Enum):
    DONE = "done"                 # fully fulfilled autonomously (grant_balance)
    DELIVERED = "delivered"       # book grant + key auto-delivered to a verified principal (keydelivery)
    IN_PROGRESS = "in_progress"   # on-chain part done; a seal_task awaits a human (delivery deferred)
    ROUTE = "route"               # execution could not proceed cleanly -> route to intelligence
    FAILED = "failed"             # a hard error the loop should surface (not a clean route)
    REFUSED = "refused"           # fulfilled AS A REFUSAL (a restore for an unseated address) -> `rejected`
    SETTLED = "settled"           # the fulfilment itself settled the leaf (update_whoami's toolbox tool): no advance


@dataclass(frozen=True)
class ExecResult:
    status: ExecStatus
    reason: str
    block_hash: Optional[str] = None
    book_uuid: Optional[str] = None
    seal_task: Optional[dict] = None
    # A NON-secret window written onto the request's `result` when advancing (the requester's view of what
    # fulfilment produced — e.g. stream_capability's {book_uuid, exp}). NEVER a token/key: the capability
    # token rides ONLY the sealed grant, never the world-readable request record.
    result: Optional[dict] = None
    # A hand grant that re-seated an address closes its open seat term (`close_on_reseat`); its answer rides here
    # (`{status: closed|moved|failed|skipped, ...}`) so the processor and the logs can see it. None when nothing was
    # asked of a term (no directory, a seat already held, no open term).
    term_close: Optional[dict] = None


class ChainSubmitter(Protocol):
    """The custodian key's on-chain actions. Live impl wraps substrate-interface; tests fake it."""
    def transfer_keep_alive(self, target: str, amount: int) -> Any: ...


class BookGranter(Protocol):
    """The stack surface the custodian's key drives (bootstrap/stack.py), duck-typed.

    `configured_by_service(book_uuid)` routes grant_read/grant_write: True iff THIS custodian is that
    book's configurator (which it is for every book it created; the pallet enforces it on-chain too, so
    we check first to route a grant that targets another custodian's book cleanly). `create_book` /
    `mint_book_key` / `grant_on_book` / `register_key_custody` mirror the stack. `_channel_for`,
    `home_channels`, `governs_protected` and `founding_namespace` are
    what a grant is checked against first (`Executor._never_granted`); a granter without them grants nothing existing.
    """
    def configured_by_service(self, book_uuid: str) -> bool: ...
    def _channel_for(self, ref: Any) -> int: ...
    def home_channels(self) -> set: ...                             # the custodian's own principal channels
    def own_request_books(self) -> list: ...                        # operators' own request books: [{uuid, channel}]
    def governs_protected(self, channel: int, protected: Any) -> Optional[int]: ...   # a namespace above one of them
    def founding_namespace(self, channel: int) -> Optional[str]: ...                  # /system, /directory, by name
    def create_book(self, configurator: str) -> tuple: ...          # -> (channel_id, book_uuid)
    def mint_book_key(self, book_uuid: str) -> Any: ...
    def grant_on_book(self, content_channel_id: Any, addr: str, *, tier: str) -> Any: ...
    def register_key_custody(self, book_uuid: str, *, at: str) -> Optional[str]: ...
    # NOTE: no `register_book` here any more (NS2a): `create_book` is the SHARED toolbox tool, which registers the
    # book itself against the raw Stack; nothing in this loop called the granter's copy.
    # NOTE: there is deliberately no membership/attribution method here any more. The `owns_app` wall this
    # protocol used to carry went dead when `_create_book` was delegated to the SHARED custodian_toolbox
    # `create_book` tool (B1) — the membership gate lives IN the tool (`governance._project_membership`,
    # which reads project ownership AND the `app_role` table), and a mirrored copy here is one that drifts.


class Deliverer(Protocol):
    """Verified key delivery (content.keydelivery over the stack). `try_deliver` seals the book's content
    key to the requester's VERIFIED principal enc_key and files the grants into the book, returning True;
    it returns False when delivery must DEFER (no verified principal / no enc_key) — then a seal_task is
    queued for the human/intelligence path. Optional: a deployment with no deliverer wired always queues
    the seal (the pre-keydelivery behavior)."""
    def try_deliver(self, book_uuid: str, requester_address: str) -> bool: ...


class ActantGate(Protocol):
    """THE stream-capability security wall (chain-backed): `is_actant(book_uuid, address)` re-checks — at
    EXECUTION, never trusting the request or the policy — whether `address` is a verified on-chain ACTANT
    (write-ACL) of the TARGET book's channel. The live impl resolves book_uuid -> channel
    (`mnembook.channel_for_book`) then tests membership in `mnembook.channel_actants(channel)`. Returns
    False for a non-actant (mint is refused) OR when the book/channel can't be resolved (fail-closed)."""
    def is_actant(self, book_uuid: str, address: str) -> bool: ...


class CapabilityMinter(Protocol):
    """Mints a scoped, short-lived media-server capability token custodian-side. Duck-typed so execute.py
    stays free of an `index` import; the live impl is `index.capability.CapabilityMinter` (HMAC over the
    deployment capability key). `mint(book_uuid, kuri, *, ttl_seconds) -> token`. The deployment key lives
    ONLY inside this object — a token, never the key, crosses this seam."""
    def mint(self, book_uuid: str, kuri: str, *, ttl_seconds: int) -> str: ...


class CapabilityDeliverer(Protocol):
    """Verified capability delivery (content.capdelivery over the stack) — the stream-capability twin of
    `Deliverer`. `try_deliver` seals the minted `token` to the requester's VERIFIED principal enc_key and
    files a `stream_capability_grant` yObj into the requester's principal book, returning True; it returns
    False when delivery must DEFER (no verified principal / no enc_key) — then a seal_task is queued.
    `exp` is the token's unix expiry (surfaced non-secret in the grant). NEVER logs/returns the token
    except sealed."""
    def try_deliver(self, book_uuid: str, requester_address: str, token: str, exp: int) -> bool: ...


def learn_key(stack: Any, uuid: Any, keyring_path: Any) -> None:
    """Take ONE book's key from the keyring file when this process does not hold it: the keyring is loaded once, at
    start, and another hand (the toolbox) saves the keys of books made later. Says nothing on a miss: whatever opens the
    book next fails with its own reason. A key already held is never replaced."""
    ring = getattr(stack, "keyring", None)
    if ring is None or not uuid or not keyring_path or ring.has(uuid):
        return
    try:
        from content.keyring import KeyRing  # noqa: PLC0415
        fresh = KeyRing.load(keyring_path)
        if fresh.has(uuid):
            ring.set(uuid, fresh.key_for(uuid))
    except Exception:  # noqa: BLE001
        return


class Executor:
    """Runs the AUTO branch for one request against the custodian's local signing key.

    Collaborators are injected (duck-typed): `submitter` (chain), `granter` (stack), `state` (the state
    book, where seal_tasks land), `configurator_addr` (the custodian signer's ss58, the configurator of
    its own books), and an optional `deliverer` (content.keydelivery — auto-seal to a verified
    principal). For `stream_capability`, three more OPTIONAL seams: `actant_gate` (the chain-backed
    security wall — is the requester an on-chain actant of the target book?), `capability_minter` (mints a
    scoped short-lived token custodian-side over the deployment key), and `capability_deliverer`
    (content.capdelivery — seals the token to the requester's verified enc_key). If the minter/gate are
    not wired, `stream_capability` ROUTEs to a human (the operator hasn't configured the key). NEVER logs
    or returns key/token material.
    """

    def __init__(self, *, submitter: ChainSubmitter, granter: BookGranter, state: StateBook,
                 configurator_addr: str, deliverer: Optional[Deliverer] = None,
                 actant_gate: Optional[ActantGate] = None,
                 capability_minter: Optional[CapabilityMinter] = None,
                 capability_deliverer: Optional[CapabilityDeliverer] = None,
                 toolbox_ctx: Any = None, keyring_path: str = "",
                 custody_book_uuid: str = "", custody_channel: Optional[int] = None,
                 bind_requester: Optional[Callable[[dict], str]] = None,
                 restorer: Any = None, placement_env: Optional[Mapping[str, str]] = None,
                 message_releaser: Any = None, postoffice_address: Optional[str] = None,
                 balance_of: Optional[Callable[[str], int]] = None,
                 clock: Optional[Callable[[], Any]] = None,
                 top_up_ledger: Any = None, top_up_floor: Optional[int] = None,
                 request_book: Any = None, directory_env: Optional[Mapping[str, str]] = None,
                 machine_invite_minter: Optional[Callable[..., dict]] = None,
                 seat_channel: Optional[int] = None,
                 deliver_response: Optional[Callable[[dict], bool]] = None, by_hand: bool = False) -> None:
        # True only where a PERSON approves each request this executor carries out (arann's Approve). The loop, whose
        # authority is a standing rule, never sets it.
        self._by_hand = by_hand
        self._submitter = submitter
        self._granter = granter
        self._state = state
        self._configurator_addr = configurator_addr
        self._deliverer = deliverer
        self._actant_gate = actant_gate
        self._capability_minter = capability_minter
        self._capability_deliverer = capability_deliverer
        # create_book is fulfilled by the SHARED custodian_toolbox registry (the loop uses the same
        # toolbox as the console) — `toolbox_ctx` is the injected custodian_toolbox.ToolContext the
        # `create_book` tool runs against (chain unused; only ctx.stack + ctx.signer), and the
        # keyring/custody coords are the tool's book-creation inputs. The `granter` still backs the
        # grant_read/grant_write/stream_capability paths (unchanged).
        self._toolbox_ctx = toolbox_ctx
        self._keyring_path = keyring_path
        self._custody_book_uuid = custody_book_uuid
        self._custody_channel = custody_channel
        # THE REQUESTER BINDING (requester_binding.py): `bind_requester(request)` returns the address that
        # filed the leaf, or raises RequesterUnbound. None → NOTHING executes (fail closed): a loop that
        # cannot prove who filed a request does not act for the address it names.
        self._bind_requester = bind_requester
        # `restore` (docs/intake-restore-lane-plan.md): the restore lane (`autoapprover.restores.RestoreLane`)
        # fulfils, answers the intake, and says how the record advances. Unwired → restores route to a human.
        self._restorer = restorer
        # A3: the environment `AUTOAPPROVER_PLACEMENT_DEPLOYMENT` is read from — ONLY when a namespace placement
        # runs (`placement_deployment`), never at construction, so a malformed value routes placements and never
        # stops the loop starting. Unset → the directory is not consulted for placement (as before A3).
        self._placement_env = placement_env
        # names the directory for `_never_granted` ONLY, where the rest of `placement_env` is not wanted (arann's Approve)
        self._directory_env = directory_env if directory_env is not None else placement_env
        # `deliver_message` (organization plan D3): the post office drain (`postoffice.drain.MailDrain`), whose
        # `release_held(..., auto=True)` runs every check of the narrow rule before it writes; and the post
        # office's own address — the only requester whose deliver_message this loop acts on. Unwired → route.
        self._message_releaser = message_releaser
        self._postoffice_address = postoffice_address
        # `top_up`: the requester's free balance read from the chain at fulfilment (never the request's own
        # `balance_seen`), and the wall clock the cool-down is measured by. Unwired balance → top-ups route.
        self._balance_of = balance_of
        self._clock = clock
        # what THIS process paid since the processor last read the book (a paid leaf is visible to the next read
        # only after its status write lands), so two asks in one tick never both pay past a limit
        # the custodian's own payment ledger (`top_up_ledger.TopUpLedger`) the limits are counted from, and the
        # balance the custodian keeps for itself (`AUTOAPPROVER_TOP_UP_FLOOR`, plancks). Either unset → every
        # automated top_up routes; no ledger → a by-hand one is refused too (its payment could not be counted).
        self._top_up_ledger = top_up_ledger
        self._top_up_floor = top_up_floor
        # `update_whoami` (self-published profiles): the request book the processor already holds open, handed to
        # the toolbox fulfilment so its status writes go through the loop's ONE writer. Unwired → route.
        self._request_book = request_book
        # the machine-invite narrow rules: `mint_link(deployment=, ttl_seconds=)`, the intake's door (the custodian's
        # capability). Unwired → `invite_machine` / `invite_actant` route even with the flag on.
        self._machine_invite_minter = machine_invite_minter
        # the custodian's ch1 (AUTOAPPROVER_SEAT_REGISTRY), printed in every seal_task's note as the real
        # `--seat-channel`, so the human sealing by hand never types a channel number. None → the CLI's default.
        self._seat_channel = seat_channel
        # `deliver_response(answered_request) -> bool`: a reply sealed into the requester's own book. Unwired: a key
        # request is answered all the same, and the requester is not told where the namespace is.
        self._deliver_response = deliver_response
        self._shared_book = request_book
        self._own_book: Optional[str] = None        # set by `for_book`: the ask's book, when it is not the shared one

    def for_book(self, request_book: Any, *, bind_requester: Callable[[dict], str]) -> "Executor":
        """This executor for asks filed in ANOTHER request book: who filed them is proven from THAT book's commits, and a
        tool that settles its own leaf settles it there. Everything that limits or records what the custodian does (the
        payment ledger, the floor, the keyring, the chain hand) is the SAME object, so a second book is not a second
        allowance. No restore lane: a restore is filed, answered and settled in the shared book only."""
        uuid = getattr(request_book, "book_uuid", None)
        if not uuid or bind_requester is None:
            raise ValueError("an executor for a request book needs the book's uuid and its own requester check")
        other = copy.copy(self)
        other._request_book, other._bind_requester, other._restorer = request_book, bind_requester, None
        other._own_book = str(uuid)
        other._shared_book = self._shared_book        # its own asks may still name the shared book as a target
        return other

    def execute(self, request: dict, *, at: str, top_up: Optional[dict] = None) -> ExecResult:
        kind = request.get("kind")
        # Q-A3 FIRST (NS1c): a create_book in a namespace with NO project is the custodian's to approve by hand,
        # never this loop's. `decide` already routes it (the wall is in `physical.policy.is_non_delegable`); this
        # re-asserts it for any caller that reached the Executor some other way, BEFORE anything is read — the
        # requester binding (a request-book read), the ledger, the stack or the chain.
        from physical.policy import is_projectless_namespace_book, non_delegable_reason
        if is_projectless_namespace_book(request):
            return ExecResult(ExecStatus.ROUTE, non_delegable_reason(request))
        if kind in SUPPORTED_KINDS:
            refusal = self._unbound(request)
            if refusal is not None:
                return refusal
        if kind == "grant_balance":
            return self._grant_balance(request)
        if kind == "top_up":
            return self._top_up(request, top_up)
        if kind == "create_book":
            return self._create_book(request, at=at)
        if kind in ("grant_read", "grant_write"):
            return self._grant_existing(request, at=at)
        if kind == "stream_capability":
            return self._stream_capability(request, at=at)
        if kind == "deliver_message":
            return self._deliver_message(request)
        if kind == "update_whoami":
            return self._update_whoami(request, at=at)
        if kind == "request_keys":
            return self._request_keys(request)
        if kind in MACHINE_INVITE_KINDS:
            return self._machine_invite(request, at=at)
        if kind == "restore":
            if self._own_book is not None:
                return ExecResult(ExecStatus.ROUTE, "a restore is answered from the shared request book, where the "
                                                    "restore lane files it, never from an operator's own book — route")
            if self._restorer is None:
                return ExecResult(ExecStatus.ROUTE, "restore lane not wired (no intake configured) — route")
            return self._restorer.execute(request, at=at)
        return ExecResult(ExecStatus.ROUTE, f"kind {kind!r} has no autonomous executor — route")

    def _unbound(self, request: dict) -> Optional[ExecResult]:
        """ROUTE (to a human, never execute) unless the leaf's `requester` is proven to have filed it.

        Every autonomous kind acts FOR `requester` — a transfer, a grant, a book, a capability — and on the
        kilai lane any seated actant can stage a leaf naming another address
        (`tests/test_kilai_request_requester_forgery.py`). Checked here, at execution, regardless of what
        any decision_policy allowed, like the other walls in this module."""
        from .requester_binding import RequesterUnbound
        if self._bind_requester is None:
            return ExecResult(ExecStatus.ROUTE, "no requester binding is wired, so who filed this request "
                                                "cannot be proven — a human decides it")
        try:
            self._bind_requester(request)
        except RequesterUnbound as exc:
            return ExecResult(ExecStatus.ROUTE, f"requester not bound to the filing: {exc}")
        except Exception as exc:  # noqa: BLE001 — a binding that errors proves nothing: refuse, never act
            return ExecResult(ExecStatus.ROUTE, f"requester binding failed: {exc}")
        return None

    def _deliver_message(self, request: dict) -> ExecResult:
        """THE NARROW AUTO RULE for a held message (organization plan D3). Hard-coded, not a decision_policy: the
        kind is non-delegable, so no standing rule can approve it or widen this. It RELEASES only when ALL hold —
        each re-checked here or in `release_held(auto=True)` BEFORE anything is written — else it ROUTES to the
        custodian, who approves or rejects in the console:

          * the requester binding proved who filed the leaf (`_unbound`, already run), and the requester is the
            POST OFFICE's own address — not any actant;
          * the params are the closed deliver_message shape (the recipient is a PERSON; nothing goes to a
            namespace);
          * the held bytes still hash to the request's sha256;
          * the sender authenticates NOW: an agent's chain signature, or aligned DMARC for email;
          * the recipient's CURRENT policy says `auto_deliver` exactly true AND names the sender on `allow` by an
            explicit entry (an `open` mode alone is not enough), and does not drop it.

        A policy that now drops the sender cancels: the message is dropped and the request is rejected."""
        from physical.requests import _validate_deliver_message_params
        if self._message_releaser is None:
            return ExecResult(ExecStatus.ROUTE, "no post office is wired to this loop — the custodian decides")
        if not self._postoffice_address or request.get("requester") != self._postoffice_address:
            return ExecResult(ExecStatus.ROUTE, "a deliver_message filed by anyone but the post office is never "
                                                "auto-approved — the custodian decides")
        params = request.get("params")
        try:
            _validate_deliver_message_params(params, request.get("target"))
        except ValueError as exc:
            return ExecResult(ExecStatus.ROUTE, f"malformed deliver_message: {exc}")
        try:
            out = self._message_releaser.release_held(params["held_id"], request=request, auto=True)
        except Exception as exc:  # noqa: BLE001 — a refusal (or a fault) is the custodian's to decide, never a write
            return ExecResult(ExecStatus.ROUTE, f"not auto-delivered: {exc} — the custodian decides")
        status = (out or {}).get("status")
        if status in ("delivered", "already_released"):
            return ExecResult(ExecStatus.DELIVERED, f"held message {params['held_id']} released by the narrow "
                                                    f"auto-delivery rule",
                              result={"held_id": params["held_id"], "outcome": "delivered"})
        if status == "dropped":
            return ExecResult(ExecStatus.REFUSED, f"held message {params['held_id']} dropped: {out.get('reason')}",
                              result={"held_id": params["held_id"], "outcome": "dropped"})
        return ExecResult(ExecStatus.ROUTE, f"release answered {status!r} — the custodian decides")

    def _profile_deployment(self) -> tuple:
        """`(directory, deployment, None)` for the self-published profile rule, or `(None, None, reason)`. The
        directory is `AUTOAPPROVER_PLACEMENT_DEPLOYMENT`, else `AUTOAPPROVER_SEAT_DEPLOYMENT` (arann's bare directory
        file names no `deployment_name`, which the identity directory is bound to, so it cannot serve here). The
        genesis is the deployment's, else the chain's own."""
        try:
            dep = placement_deployment(self._placement_env) or _deployment_env(self._placement_env,
                                                                               SEAT_DEPLOYMENT_ENV)
        except ValueError as exc:
            return None, None, f"{exc}; a self-published profile cannot consult its directory"
        if dep is None:
            return None, None, ("no people directory is configured (AUTOAPPROVER_PLACEMENT_DEPLOYMENT), so who filed "
                                "a profile update cannot be read")
        if (dep.get("directory_model") or "identity") != "identity" or not dep.get("deployment_name"):
            return None, None, ("the configured directory is not an identity directory naming its deployment_name, "
                                "so a profile cannot be self-published there")
        genesis = dep.get("genesis")
        if not genesis:
            try:
                genesis = self._stack().mnembook.genesis_hash()
            except Exception as exc:  # noqa: BLE001
                return None, None, f"the chain's genesis could not be read ({type(exc).__name__})"
        return (dep["directory_databook"], {"genesis": str(genesis), "deployment_name": dep["deployment_name"]},
                None)

    def _stack(self) -> Any:
        return getattr(getattr(self._toolbox_ctx, "stack", None), "raw", getattr(self._toolbox_ctx, "stack", None))

    def _update_whoami(self, request: dict, *, at: str) -> ExecResult:
        """THE NARROW SELF-PUBLISH RULE for a person's own profile (organization plan, "Profiles, self-published",
        decided 2026-12-07: "name and email should not change automatically - thats it"). Hard-coded, not a
        decision_policy: `update_whoami` stays non-delegable, so no standing rule can approve it or widen this. It
        APPLIES only when ALL hold, else it ROUTES to the custodian, who decides in the console as before:

          * the requester binding proved who filed the leaf (`_unbound`, already run);
          * the toolbox's own `update_whoami` fulfilment, with `self_publish=True`, re-reads the LIVE leaf, finds the
            filer in the directory — the person's root, or an active address of one of their active machines (M1);
            never an agent, a retired machine or another person — reads the sealed proposal from the root's principal
            book, or from the machine address's own when that machine is a workstation, checks it hashes to the leaf's digest, and checks THOSE bytes change only
            `PROFILE_FIELDS`. A name, email, `email_confirmed`, `status` or `projects` declines the whole proposal.

        Applied: the tool settled the leaf itself (`in_progress` then `done`, the custodian path's record) → SETTLED.
        Declined: ROUTE, and when the tool gave a sentence for the person (`decline`) it rides `result.self_publish`
        so the processor can note it on the leaf (still `pending`) for the room to show."""
        if not self_publish_enabled(self._placement_env):
            return ExecResult(ExecStatus.ROUTE, f"self-published profiles are off ({SELF_PUBLISH_ENV}) — the "
                                                f"custodian decides")
        if self._request_book is None or self._toolbox_ctx is None:
            return ExecResult(ExecStatus.ROUTE, "no request book or toolbox is wired for self-published profiles — "
                                                "the custodian decides")
        directory, deployment, reason = self._profile_deployment()
        if reason:
            return ExecResult(ExecStatus.ROUTE, f"{reason} — the custodian decides")
        stack = self._stack()
        if stack is None:
            return ExecResult(ExecStatus.ROUTE, "no stack is wired to read the directory — the custodian decides")
        self._learn_directory_key(stack, {"directory_databook": directory})
        from custodian_toolbox import dispatch
        try:
            out = dispatch("update_whoami", self._toolbox_ctx, {
                "request": request, "request_book": getattr(self._request_book, "book_uuid", None),
                "request_channel": getattr(self._request_book, "channel_id", None), "directory": directory,
                "deployment": deployment, "committed_at": at, "self_publish": True,
                "live_book": self._request_book,
                # a machine seated since this process started: its own book's key is only in the keyring file
                "learn_key": lambda uuid: learn_key(stack, uuid, self._keyring_path)})
        except Exception as exc:  # noqa: BLE001 — a fault applies nothing the custodian has not seen
            return ExecResult(ExecStatus.ROUTE, f"the self-publish check could not run ({type(exc).__name__}) — the "
                                                f"custodian decides")
        status = (out or {}).get("status")
        if status in ("done", "failed"):
            if out.get("leaf_unsettled"):
                return ExecResult(ExecStatus.FAILED, f"update_whoami {status}, but {out['leaf_unsettled']}",
                                  result=out.get("result"))
            return ExecResult(ExecStatus.SETTLED, out.get("reason") or status, result=out.get("result"))
        decline = (out or {}).get("decline")
        note = {"self_publish": {"outcome": "sent_to_custodian", "reason": decline}} if decline else None
        return ExecResult(ExecStatus.ROUTE, f"not self-published: {(out or {}).get('reason')} — the custodian "
                                            f"decides", result=note)

    def _machine_invite(self, request: dict, *, at: str) -> ExecResult:
        """THE NARROW RULES for the machine-invite kinds (Actants PR C), behind `AUTOAPPROVER_MACHINE_INVITES`, OFF by
        default. Hard-coded, not a decision_policy: the four kinds are non-delegable. With the flag on, the SHARED
        toolbox fulfilment runs (it re-reads the leaf, checks the asker's DIRECT seats now, the caps, the expiry, and
        records the cool-off; a revoke or a confirmation only narrows or records), and settles the leaf itself.
        Anything it routes stays pending for the custodian. Nothing here seats a machine."""
        kind = request.get("kind")
        if not machine_invites_enabled(self._placement_env):
            return ExecResult(ExecStatus.ROUTE, f"machine invites are answered by the custodian only "
                                                f"({MACHINE_INVITES_ENV} is off)")
        if self._request_book is None or self._toolbox_ctx is None:
            return ExecResult(ExecStatus.ROUTE, "no request book or toolbox is wired for machine invites — the "
                                                "custodian decides")
        if kind in ("invite_machine", "invite_actant") and self._machine_invite_minter is None:
            return ExecResult(ExecStatus.ROUTE, "no invite door minter is wired — the custodian decides")
        directory, deployment, reason = self._profile_deployment()
        if reason:
            return ExecResult(ExecStatus.ROUTE, f"{reason} — the custodian decides")
        stack = self._stack()
        if stack is None:
            return ExecResult(ExecStatus.ROUTE, "no stack is wired to read the chain — the custodian decides")
        self._learn_directory_key(stack, {"directory_databook": directory})
        from custodian_toolbox import dispatch
        call = {"request": request, "request_book": getattr(self._request_book, "book_uuid", None),
                "request_channel": getattr(self._request_book, "channel_id", None),
                "deployment": {**deployment, "directory_databook": directory,
                               # every request book is counted: the shared one, and the list in ch1
                               "custodian_principal_channel": self._seat_channel,
                               "custodian_request_book": getattr(self._shared_book, "book_uuid", None),
                               "custodian_request_channel": getattr(self._shared_book, "channel_id", None)},
                "committed_at": at, "live_book": self._request_book}
        if kind in ("invite_machine", "invite_actant"):
            call["mint_link"] = self._machine_invite_minter
        try:
            out = dispatch(kind, self._toolbox_ctx, call)
        except Exception as exc:  # noqa: BLE001 — a fault applies nothing the custodian has not seen
            return ExecResult(ExecStatus.ROUTE, f"the {kind} fulfilment could not run ({type(exc).__name__}) — the "
                                                f"custodian decides")
        status = (out or {}).get("status")
        if status in ("done", "failed"):
            return ExecResult(ExecStatus.SETTLED, (out or {}).get("reason") or status, result={"settled": status})
        return ExecResult(ExecStatus.ROUTE, f"{kind}: {(out or {}).get('reason')} — the custodian decides")

    def _request_keys(self, request: dict) -> ExecResult:
        """THE NARROW AUTO RULE for a key request (O17 K1, amended 2026-12-08). Hard-coded, not a decision_policy:
        `request_keys` is non-delegable, so no standing rule can approve it or widen this. The requester binding
        proved who filed the leaf (`_unbound`, already run); the toolbox `request_keys` then reads the chain at
        request time and delivers through `self._deliverer` ONLY when the requester holds a seat now, belongs to an
        active identity and is not withheld by a seal. Anything else ROUTES to the custodian and the leaf stays
        pending, with the reason on `result.request_keys` for the requester to read. A delivered key is never
        taken back.

        A refusal the toolbox marks FINAL (`final`: the address holds no seat now, its identity is revoked, rotated
        or retired, an agent asked for a namespace actant's keys — `custodian_toolbox.tools.seat_keys.REFUSAL_FINAL`,
        the one place that classifies) is REJECTED here with the reason, so the queue stays clean. Every other
        refusal may recover and stays pending for the custodian. `AUTOAPPROVER_REQUEST_KEYS=0` turns the rule off."""
        if not request_keys_enabled(self._placement_env):
            return ExecResult(ExecStatus.ROUTE, f"key requests are answered by the custodian only "
                                                f"({REQUEST_KEYS_ENV} is off)")
        if self._toolbox_ctx is None or self._deliverer is None:
            return ExecResult(ExecStatus.ROUTE, "no toolbox or key deliverer is wired for key requests — the "
                                                "custodian decides")
        from physical.requests import _validate_request_keys_params
        params = request.get("params")
        try:
            _validate_request_keys_params(params, request.get("target"))
        except ValueError as exc:
            return ExecResult(ExecStatus.ROUTE, f"malformed request_keys: {exc}")
        directory, deployment, reason = self._profile_deployment()
        if reason:
            return ExecResult(ExecStatus.ROUTE, f"{reason} — the custodian decides")
        stack = self._stack()
        if stack is None:
            return ExecResult(ExecStatus.ROUTE, "no stack is wired to read the chain — the custodian decides")
        self._learn_directory_key(stack, {"directory_databook": directory})
        from custodian_toolbox import dispatch
        call = {"requester": request.get("requester"), "scope": params["scope"],
                "deployment": {**deployment, "directory_databook": directory},
                "deliver": self._deliverer.try_deliver,
                "has_grant": getattr(self._deliverer, "has_grant", None)}
        call["book_uuid" if params["scope"] == "book" else "path"] = request.get("target")
        try:
            out = dispatch("request_keys", self._toolbox_ctx, call)
        except Exception as exc:  # noqa: BLE001 — a fault delivers nothing the custodian has not seen
            return ExecResult(ExecStatus.ROUTE, f"the key request could not be checked ({type(exc).__name__}) — "
                                                f"the custodian decides")
        status = (out or {}).get("status")
        books = [{"book_uuid": b.get("book_uuid"), "outcome": b.get("outcome"),
                  **({k: b[k] for k in ("code", "reason") if b.get(k)} if b.get("outcome") == "refused" else {})}
                 for b in (out or {}).get("books", [])]
        if status == "delivered":
            self._tell_where(request, out)
            return ExecResult(ExecStatus.DELIVERED, f"key request answered: {out.get('reason')}",
                              result={"request_keys": {"outcome": "delivered", "books": books}})
        if status == "refused" and (out or {}).get("final") is True:
            return ExecResult(ExecStatus.REFUSED, f"key request refused for good: {out.get('reason')}",
                              result={"request_keys": {"outcome": "refused", "final": True,
                                                       "reason": out.get("reason"), "books": books}})
        note = {"request_keys": {"outcome": "refused" if status == "refused" else "sent_to_custodian",
                                 "reason": (out or {}).get("reason"), "books": books}}
        return ExecResult(ExecStatus.ROUTE, f"key not delivered: {(out or {}).get('reason')} — the custodian "
                                            f"decides", result=note)

    def _tell_where(self, request: dict, out: dict) -> None:
        """Tell the requester, in their own book and nowhere else, which namespace the key they got is of. The path never
        goes on the request: everybody seated on the request book can read that. Best effort: the key is theirs already."""
        from datetime import datetime, timezone  # noqa: PLC0415

        from custodian_toolbox.tools.seat_keys import namespace_reply  # noqa: PLC0415
        from physical.requests import respond_to_request  # noqa: PLC0415
        text = namespace_reply(out)
        if text is None or self._deliver_response is None:
            return
        try:
            at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if not self._deliver_response(respond_to_request(request, text, at=at, status="closed")):
                _log.warning("key request %s: the reply naming the namespace could not be delivered", request.get("uuid"))
        except Exception as exc:  # noqa: BLE001
            _log.warning("key request %s: the reply naming the namespace failed (%s)", request.get("uuid"),
                         type(exc).__name__)

    def _grant_balance(self, request: dict) -> ExecResult:
        target = request.get("target")
        amount = int(request.get("amount") or 0)
        if not target or amount <= 0:
            return ExecResult(ExecStatus.FAILED, "grant_balance needs a target and a positive amount")
        # transfer_keep_alive from the custodian's OWN funded balance — a quota-bounded spend, not a
        # mint. The leash on the decision_policy rule (max_cumulative_amount) is the standing budget.
        result = self._submitter.transfer_keep_alive(target, amount)
        block = getattr(result, "block_hash", None) if result is not None else None
        return ExecResult(ExecStatus.DONE, f"transferred {amount} to {target}", block_hash=block)

    def _top_up(self, request: dict, context: Optional[dict]) -> ExecResult:
        """THE AUTOMATED TOP-UP (`physical.top_up`). `context` = {rule} from the processor: the allow rule that
        matched. Every check below ROUTES to the custodian when it does not hold; only a plan inside every limit
        sends, and it sends the shortfall only.

        The limits are counted from the custodian's own ledger (`top_up_ledger`), never from the request book,
        whose leaves the requester can rewrite. The payment is RESERVED there, atomically with the plan that
        allows it, BEFORE the transfer, keyed by the request's leaf path, and settled after: a leaf is paid at
        most once, and a payment whose outcome is unknown stays counted.

        `context` = {by_hand: True, fund_to: plancks} is the custodian's OWN approval (arann's console): the level
        is the lower of the one asked and the one the custodian approved, no rule, directory, limit or floor
        applies, and the payment is still reserved in the ledger and counted against the lane's limits."""
        from datetime import datetime, timezone  # noqa: PLC0415

        from physical.requests import shard_path  # noqa: PLC0415
        from physical.top_up import TopUpPlan, plan_top_up  # noqa: PLC0415
        ctx = context or {}
        by_hand = bool(ctx.get("by_hand"))
        if not by_hand and ctx.get("refused"):
            return ExecResult(ExecStatus.ROUTE, f"top_up: {ctx['refused']} — the custodian decides")
        ledger = self._top_up_ledger
        if ledger is None:
            return ExecResult(ExecStatus.ROUTE, "no top-up ledger is configured (TOP_UP_LEDGER_PATH), so a payment "
                                                "could not be counted against the limits — route")
        requester = request.get("requester")
        if request.get("target") != requester:
            return ExecResult(ExecStatus.ROUTE, "a top_up funds only its requester's own address — route")
        created, uuid = str(request.get("created_at") or ""), str(request.get("uuid") or "")
        if len(created) < 10 or not uuid:
            return ExecResult(ExecStatus.ROUTE, "a top_up without its created_at and uuid has no leaf path — route")
        key = shard_path(created, uuid)
        if by_hand:
            fund_to = ctx.get("fund_to")
            if isinstance(fund_to, bool) or not isinstance(fund_to, int) or fund_to <= 0:
                return ExecResult(ExecStatus.ROUTE, "approving a top_up by hand names the level approved (fund_to, "
                                                    "plancks) — route")
            asked = request.get("amount")
            if isinstance(asked, bool) or not isinstance(asked, int) or asked <= 0:
                return ExecResult(ExecStatus.ROUTE, "a top_up without a positive level — route")
            rule = {"uuid": "by-hand"}
        else:
            rule = ctx.get("rule")
            if not isinstance(rule, dict):
                return ExecResult(ExecStatus.ROUTE, "top_up reached the executor without the rule that allowed it — route")
            refusal = self._top_up_directory(requester)
            if refusal is not None:
                return ExecResult(ExecStatus.ROUTE, refusal)
        if self._balance_of is None:
            return ExecResult(ExecStatus.ROUTE, "no balance reader is wired, so the shortfall cannot be known — route")
        # Both balances are read BEFORE the ledger's write lock (a chain read can block for minutes, and the lock
        # is shared with arann's by-hand approvals). `read_at` is when: a payment settled at or after it is not in
        # these reads yet, so the plan counts it as unsettled (out of the purse) and as in flight to its requester.
        wall = self._clock or (lambda: datetime.now(timezone.utc))      # one clock for read_at and settled_at
        read_at = wall()
        try:
            balance = int(self._balance_of(requester))
        except Exception as exc:  # noqa: BLE001 — an unread balance funds nothing
            return ExecResult(ExecStatus.ROUTE, f"the requester's balance could not be read ({type(exc).__name__}) "
                                                f"— route")
        purse = None
        if not by_hand:
            try:
                purse = int(self._balance_of(self._configurator_addr))
            except Exception:  # noqa: BLE001 — unread: the plan routes on it
                purse = None
        now = self._clock() if self._clock else datetime.now(timezone.utc)

        def unseen(row: dict) -> bool:
            """Not (surely) in the balances read at `read_at`: unsettled, or settled less than `_SETTLE_GRACE`
            before the read (a balance may be served by a node a block or two behind the one the transfer used)."""
            if row["status"] != "paid":
                return True
            at = row.get("settled_at")
            return at is not None and at >= read_at - _SETTLE_GRACE

        def plan(counted: list) -> Any:
            # a payment to this requester the balance read does not show yet: its shortfall is not known
            if any(unseen(r) and isinstance(r.get("requester"), str) and _same_address(r["requester"], requester)
                   for r in counted):
                return TopUpPlan(route=f"a payment to {requester} is in flight or landed after its balance was read: "
                                       f"the next look sees it")
            if by_hand:
                level = min(int(request["amount"]), int(ctx["fund_to"]))
                return TopUpPlan(send=max(0, level - balance), level=level, balance=balance)
            rows = [dict(r, status="unseen") if unseen(r) else r for r in counted]
            return plan_top_up(request, rule, balance=balance, paid=rows, now=now, purse=purse,
                               floor=self._top_up_floor, same_address=_same_address)

        state, p, token = ledger.reserve(key, uuid=uuid, requester=str(requester), rule=rule.get("uuid"), now=now,
                                         plan=plan)
        if state == "duplicate":
            same = p.get("key") == key or (isinstance(p.get("requester"), str)
                                           and _same_address(p["requester"], requester))
            if not same:
                # another requester's payment holds this uuid (a copied uuid): never read it as this one's
                return ExecResult(ExecStatus.ROUTE, f"this request's uuid is already in the custodian's ledger for "
                                                    f"{p.get('requester')} ({p.get('key')}) — the custodian decides")
            if p.get("status") == "paid":                # paid before; only its status write was lost
                return ExecResult(ExecStatus.DONE, f"{p.get('key')} was paid before ({p.get('sent')}): nothing sent "
                                                   f"again", block_hash=p.get("block"),
                                  result={"sent": p.get("sent"), "funded_to": p.get("level"), "rule": p.get("rule"),
                                          "paid_at": p.get("paid_at"), "ledger": "paid before"})
            return ExecResult(ExecStatus.ROUTE, f"a payment for {p.get('key')} is {p.get('status')} in the custodian's "
                                                f"ledger (it began and did not report back): check the chain, then "
                                                f"clear it")
        if p.route:
            return ExecResult(ExecStatus.ROUTE, f"top_up: {p.route} — the custodian decides")
        result = {"sent": p.send, "balance_before": p.balance, "funded_to": p.level, "rule": rule.get("uuid"),
                  "paid_at": now.isoformat()}
        if state != "reserved":                          # nothing to send: already at the level
            return ExecResult(ExecStatus.DONE, f"{requester} already holds {p.balance}, at or above {p.level}: "
                                               f"nothing sent", result={**result, "sent": 0})
        try:
            sent = self._submitter.transfer_keep_alive(requester, p.send)
        except Exception as exc:  # noqa: BLE001 — it may have landed: the reservation stays counted
            ledger.mark_unknown(key, token, f"{type(exc).__name__}: {exc}")
            return ExecResult(ExecStatus.ROUTE, f"the transfer for {key} raised ({type(exc).__name__}); whether it "
                                                f"landed is unknown, so it stays counted — the custodian checks")
        block = getattr(sent, "block_hash", None) if sent is not None else None
        ledger.settle(key, token, paid_at=now, block=block, settled_at=wall())
        return ExecResult(ExecStatus.DONE, f"topped {requester} up by {p.send} to {p.level}",
                          block_hash=block, result=result)

    def _top_up_directory(self, requester: Any) -> Optional[str]:
        """None when the directory lets a standing rule fund `requester`; else the routed reason. When a directory
        is configured (`seat_deployment`), the requester must be listed as an ACTIVE person's address or machine
        (`requester_holder_kind` "person" — fail closed: anything the directory does not positively list counts as
        an agent), never an agent: an agent's top-up is the custodian's to decide. Unset: routed (fail closed),
        since without a directory an agent's machine and a person's cannot be told apart."""
        try:
            dep = seat_deployment(self._placement_env)
        except ValueError as exc:
            return f"{exc}; a top_up cannot consult its directory"
        if dep is None:                 # no directory: whether the requester is a person's machine or an agent is
            return ("no people directory is configured (AUTOAPPROVER_PLACEMENT_DEPLOYMENT), so whether the requester "
                    "is a person's machine or an agent cannot be read: an automated top_up needs it")
        stack = getattr(getattr(self._toolbox_ctx, "stack", None), "raw", getattr(self._toolbox_ctx, "stack", None))
        if stack is None:
            return "no stack is wired to read the directory a top_up consults"
        self._learn_directory_key(stack, dep)
        try:
            from custodian_toolbox.placement import read_requester_directory  # noqa: PLC0415
            from physical.policy import requester_holder_kind  # noqa: PLC0415
            standing, records = read_requester_directory(stack, requester, dep)
        except Exception as exc:  # noqa: BLE001 — a directory that cannot be read funds nothing
            return f"the directory could not be read for a top_up ({type(exc).__name__})"
        if requester_holder_kind(records, requester) != "person":
            return (f"{requester} is an agent (or not listed as a person's active address or machine) in the "
                    f"directory: an agent's top-up is the custodian's to decide")
        if standing not in (None, "active"):
            return f"{requester} is {standing} in the directory, not active"
        return None

    def _create_book(self, request: dict, *, at: str) -> ExecResult:
        # create_book is fulfilled by the SHARED custodian_toolbox registry — the SAME composition the
        # custodian console runs (docs/unified-custodian-toolbox-build-plan.md B1). The loop no longer owns
        # a private create/mint/grant/register path: it maps the request → tool params, dispatches the
        # `create_book` tool against `self._toolbox_ctx` (which the tool gates + executes against the raw
        # Stack), then maps the tool's result → an ExecResult. The membership/reserved-system gates now live
        # IN the tool (it reads the custodian's inventory); only the uuid-only / no-owning pre-check stays
        # here, so the loop keeps its actionable ROUTE reason without a chain read.
        from custodian_toolbox import dispatch
        from physical.policy import is_projectless_namespace_book, non_delegable_reason

        params = request.get("params") or {}
        requester = request.get("requester")
        if params.get("drive") is True:
            # the drive half is `connect_drive`, which is non-delegable (physical.policy) — and this loop holds
            # no drive seat to name. The custodian approves it in the console.
            return ExecResult(ExecStatus.ROUTE,
                              "create_book with drive: true also connects the drive — the custodian approves "
                              "that in the console")
        namespace = params.get("namespace")
        owning = params.get("project_id") or params.get("app_id")
        if is_projectless_namespace_book(request):
            # Q-A3 (2026-12-05): already refused at the top of `execute`; kept here so this method is walled on
            # its own too (defence in depth — it is the one place a projectless book could be dispatched from).
            return ExecResult(ExecStatus.ROUTE, non_delegable_reason(request))
        if not owning:
            # a bare project UUID can't be resolved to a book owner at fulfilment — route actionably rather
            # than leave it silently unfulfilled forever.
            if params.get("project_uuid") or params.get("app_uuid"):
                return ExecResult(ExecStatus.ROUTE,
                                  "create_book named only a project uuid — name the project by project_id "
                                  "(the fulfiller attributes books by id), then re-file")
            return ExecResult(ExecStatus.ROUTE,
                              "create_book names no owning project — create one with new_project or join "
                              "one with join_project, then re-file create_book naming its project_id")

        if namespace is None and not self._by_hand:
            # a rule's checks on the requester (the directory, the chain seat) are made against the namespace: with none
            # named, a person whose access was revoked would still get a book from the rule
            return ExecResult(ExecStatus.ROUTE,
                              "create_book names no namespace — a standing rule only makes a book in one, because that "
                              "is where the requester's standing is checked; the custodian decides by hand")

        tool_params: dict = {
            "requester": requester,
            "owning_project": owning,
            "configurator": self._configurator_addr,
            "keyring_path": self._keyring_path,
            "purpose": params.get("purpose", ""),
            "committed_at": at,
            # the request's own uuid is the tool's DEDUP key: it stamps the book_registration
            # (`origin_request`) and a re-driven fulfilment of the same request ADOPTS the existing book
            # instead of minting a second one.
            "request_uuid": request.get("uuid"),
        }
        if namespace is not None:
            # NS2a: the tool resolves the namespace (active in the ledger, marked on chain) before any write,
            # places the book under it and stamps the registration — or refuses, which surfaces as ROUTE.
            # `own_namespace_only`: a standing rule places a book only where the requester is a person and an
            # ACTANT of the namespace's channel, read from the chain (A3 by seat, O17 R1,
            # `physical.policy.placement_refusal`), or — D13's project bridge, until projects go — in the
            # namespace of the project they are a member of (2026-12-05). Anything else is routed to the custodian.
            tool_params["namespace"] = namespace
            tool_params["own_namespace_only"] = True
            try:
                tool_params["deployment"] = placement_deployment(self._placement_env)
            except ValueError as exc:
                return ExecResult(ExecStatus.ROUTE, f"{exc} — the namespace placement cannot consult its directory; "
                                                    f"the custodian decides by hand")
        if params.get("writer") is not None:
            # the ONE writer the request names (A4: a hosted-drive space's own seat), seated in place of the
            # requester; passed with the leaf so the tool can check the two agree.
            tool_params["writer"] = params["writer"]
            tool_params["request"] = request
        if self._custody_book_uuid and self._custody_channel:
            tool_params["custody_book_uuid"] = self._custody_book_uuid
            tool_params["custody_channel"] = self._custody_channel
        # The auto key-deliverer (content.keydelivery) is the tool's optional `deliver(book_uuid, requester)`
        # seam; absent → the tool defers to the seal (in_progress), exactly as before.
        tool_params["deliver"] = self._deliverer.try_deliver if self._deliverer is not None else None

        result = dispatch("create_book", self._toolbox_ctx, tool_params)
        status = result.get("status")
        if status == "routed":
            # the tool's gate refused (not a member / reserved system project) — surface its reason.
            return ExecResult(ExecStatus.ROUTE, result["reason"])
        book_uuid = result["book"]["book_uuid"]
        # THE REQUESTER'S VIEW OF WHAT WAS MADE, on the request leaf: where the new book is and who writes it.
        # Coordinates only (never a key) — a requester waiting on its book reads them here instead of
        # guessing from the ledger (the hosted drive's provisioner waits on exactly this, A4).
        window = {"book_uuid": book_uuid, "channel_id": result["book"]["channel_id"]}
        if result.get("writer"):
            window["writer"] = result["writer"]
        if status == "delivered":
            return ExecResult(ExecStatus.DELIVERED, result["reason"], book_uuid=book_uuid, result=window)
        # in_progress: on-chain grant done, key seal deferred — queue the human seal exactly like the old
        # _queue_seal did (identical build_seal_task shape), from the tool's `seal` descriptor.
        task = build_seal_task(request, request_book=self._own_book, book_uuid=book_uuid, tier="writer", grant_block=None,
                               key_custody_ref=result.get("custody_ref"), at=at,
                               seat_channel=self._seat_channel)
        self._state.append_seal_task(task)
        return ExecResult(ExecStatus.IN_PROGRESS, result["reason"], book_uuid=book_uuid, seal_task=task,
                          result=window)

    def _grant_existing(self, request: dict, *, at: str) -> ExecResult:
        requester = request.get("requester")
        book_uuid = request.get("target")
        tier = "reader" if request.get("kind") == "grant_read" else "writer"
        # The custodian can grant on any book IT configured. A grant that targets a book with a
        # DIFFERENT configurator (e.g. another custodian's book) fails cleanly here (pallet:
        # configurator == signer) -> ROUTE to the human/intelligence path, which grants via that book's
        # own configurator.
        if not self._granter.configured_by_service(book_uuid):
            return ExecResult(ExecStatus.ROUTE,
                              f"book {book_uuid} was not configured by this custodian (different "
                              f"configurator) — cannot grant; routing to intelligence")
        never, channel = self._never_granted(book_uuid, writer=tier == "writer")
        if never:
            return ExecResult(ExecStatus.ROUTE, never)
        refusal = self._seat_supervision(requester, book_uuid, tier)
        if refusal:
            return ExecResult(ExecStatus.ROUTE, f"{refusal} — the custodian decides by hand")
        reseat = self._reseat_before(requester, book_uuid)
        grant = self._granter.grant_on_book(channel, requester, tier=tier)   # the channel just checked, not a lookup
        block = getattr(grant, "block_hash", None) if grant is not None else None
        term_close = self._reseat_after(reseat, requester)
        custody_ref = self._granter.register_key_custody(book_uuid, at=at)
        res = self._finish_book_grant(request, book_uuid=book_uuid, tier=tier,
                                      grant_block=block, custody_ref=custody_ref, at=at,
                                      what=f"{tier} grant on {book_uuid}")
        return replace(res, term_close=term_close) if term_close is not None else res

    def _never_granted(self, book_uuid: Any, *, writer: bool = False) -> "tuple[Optional[str], Optional[int]]":
        """`(why, None)` when no standing rule ever hands this book out, else `(None, channel)` with the ONE channel
        that was checked: the caller seats on exactly that, so a second lookup cannot give another answer. Never
        handed out: the shared request book (its key opens every operator's requests), each operator's own, and the custodian's own principal book
        (the escrow home, whose key opens every escrowed key), any namespace above one of them or above the
        directory book, `/system` and `/directory` by name (a writer there governs their seats), a namespace's own book
        that ever held an index page (it can name what is in sealed namespaces below), nor a `writer`
        seat on the directory book itself. The console's `grant_book` refuses the same.
        FAILS CLOSED: no request book wired, or a channel or home that cannot be read, sends the ask to a person."""
        rb = self._shared_book
        if rb is None:
            return "no request book is configured here, so a grant of it could not be told apart — route", None
        wall = "its key opens every operator's requests, so no rule grants it — route"
        if book_uuid == getattr(rb, "book_uuid", None):
            return f"{book_uuid} is the request book: {wall}", None
        try:
            directory = ((seat_deployment(self._directory_env) or {}).get("directory_databook") or {}).get("channel")
        except ValueError as exc:
            return f"{exc}; the grant cannot consult its directory", None
        try:
            channel = int(self._granter._channel_for(book_uuid))
            homes = self._granter.home_channels()
            own = self._granter.own_request_books()          # the WHOLE list: this executor's own book is one of many
            below = self._granter.governs_protected(
                channel, {*homes, getattr(rb, "channel_id", None), directory, *(b["channel"] for b in own)})
            founding = self._granter.founding_namespace(channel) if below is None else None
            page = self._granter.index_page(channel, book_uuid)
        except Exception as exc:  # noqa: BLE001 — duck-typed ledger and chain reads
            return (f"could not check {book_uuid} against the custodian's own principal book ({type(exc).__name__}) "
                    f"— route"), None
        if str(channel) == str(getattr(rb, "channel_id", None)):
            return f"{book_uuid} is on the request book's channel: {wall}", None
        if any(book_uuid == b["uuid"] or channel == b["channel"] for b in own):
            return (f"{book_uuid} is an operator's own request book: its key opens their correspondence with the "
                    f"custodian, so no rule grants it — route"), None
        if writer and directory and channel == int(directory):
            return (f"{book_uuid} is the people directory: a writer there changes who is an agent and which addresses "
                    f"are revoked, so no rule grants it — route"), None
        if founding:
            return (f"{book_uuid} is the founding namespace {founding}, which holds the custodian's books or people's: "
                    f"a seat there governs who sits on them, so no rule grants it — route"), None
        if below is not None:
            return (f"{book_uuid} is a namespace above the custodian's own books (channel {below}): a seat there "
                    f"governs who sits on them, so no rule grants it — route"), None
        if page:
            return (f"{book_uuid} is a namespace's own book, and {page}: a person decides on its key, and gives it with an "
                    f"invite or connect_book — route"), None
        if channel in homes:
            return (f"{book_uuid} is the custodian's own principal book: its key opens every escrowed key, so no rule "
                    f"grants it — route"), None
        return None, channel

    def _reseat_before(self, requester: Any, book_uuid: Any) -> Optional[tuple]:
        """`(deployment, channel, held_before)` read BEFORE a hand grant, or None when no seat term can exist (no
        directory configured, no toolbox stack, or no channel for the book). The channel is the one the grant will seat
        on: the granter's own (registry / ledger, `_channel_for`), else the chain's binding for the book.
        `held_before` is `custodian_toolbox.tools.seat_terms.seat_held`: whether the requester held any seat on the
        channel. Never raises: a grant is never held up by it."""
        try:
            dep = seat_deployment(self._placement_env)
            stack = getattr(getattr(self._toolbox_ctx, "stack", None), "raw", getattr(self._toolbox_ctx, "stack", None))
            if dep is None or stack is None:
                return None
            channel = None
            if hasattr(self._granter, "_channel_for"):
                try:
                    channel = self._granter._channel_for(book_uuid)
                except Exception:  # noqa: BLE001 — fall back to the chain's own binding
                    channel = None
            if not channel:
                channel = stack.mnembook.channel_for_book(book_uuid)
            if not channel:
                return None
            from custodian_toolbox.tools.seat_terms import seat_held  # noqa: PLC0415
            return dep, int(channel), seat_held(self._toolbox_ctx, requester, int(channel))
        except Exception:  # noqa: BLE001
            return None

    def _reseat_after(self, reseat: Optional[tuple], requester: Any) -> Optional[dict]:
        """After a hand grant landed: an address that held no seat before has its OPEN seat term closed `reseated`
        (`close_on_reseat`), so a stale `expire_seat` removes nothing. Runs inside the processor's serial cycle, and
        under the toolbox's per-chain lock. Returns the answer (for `ExecResult.term_close`) and logs a `skipped`,
        `failed` or `moved` one at WARNING. Best effort: it never raises and never undoes the seat."""
        if reseat is None:
            return None
        dep, channel, held = reseat
        try:
            from custodian_toolbox.tools.seat_terms import close_on_reseat  # noqa: PLC0415
            self._learn_directory_key(getattr(getattr(self._toolbox_ctx, "stack", None), "raw",
                                              getattr(self._toolbox_ctx, "stack", None)), dep)
            out = close_on_reseat(self._toolbox_ctx, dep, requester, channel, held_before=held)
        except Exception as exc:  # noqa: BLE001
            out = {"status": "failed", "reason": f"the open term could not be closed ({type(exc).__name__})"}
        if isinstance(out, dict) and out.get("status") in ("skipped", "failed", "moved"):
            _log.warning("seat term not closed after a hand grant on channel %s: %s (%s)", channel,
                         out.get("status"), out.get("reason"))
        return out

    def _seat_supervision(self, requester: Any, book_uuid: Any, tier: str) -> Optional[str]:
        """B1d: a standing rule never seats an AGENT the directory lists above what its person and every agent it
        reports to hold on the book (`physical.agent_supervision.seat_refusal`). Consulted when the directory is
        configured (`seat_deployment`: `AUTOAPPROVER_PLACEMENT_DEPLOYMENT`, or arann's directory file): configured but
        unreadable or malformed ROUTES; unset leaves the grant as before B1d (no directory says who is an agent)."""
        try:
            dep = seat_deployment(self._placement_env)
        except ValueError as exc:
            return f"{exc}; the grant cannot consult its directory"
        if dep is None:
            return None
        from content.directory_machine import is_key_address  # noqa: PLC0415
        if not is_key_address(requester):
            return (f"the requester {requester!r} is not spelled as an address (an ss58 address with a valid checksum, "
                    f"or 0x + 64 hex, with nothing around it), so the directory cannot say whether it is an agent")
        stack = getattr(getattr(self._toolbox_ctx, "stack", None), "raw", getattr(self._toolbox_ctx, "stack", None))
        if stack is None:
            return "no stack is wired to read the agent's chain and the book's seats"
        self._learn_directory_key(stack, dep)
        try:
            from custodian_toolbox.tools.governance import _seat_supervision_refusal
            on_chain = stack.mnembook.channel_for_book(book_uuid)
            # the check reads the channel the seat will LAND on (the granter's own map), and the chain must agree
            seat_ch = self._granter._channel_for(book_uuid) if hasattr(self._granter, "_channel_for") else on_chain
            if not seat_ch or not on_chain or int(seat_ch) != int(on_chain):
                return (f"book {book_uuid}: the channel the grant would seat on ({seat_ch!r}) is not the one the "
                        f"chain maps it to ({on_chain!r})")
            return _seat_supervision_refusal(stack, dep, requester, tier, int(seat_ch))
        except Exception as exc:  # noqa: BLE001 — a check that cannot run grants nothing
            return f"the agent supervision check could not run ({type(exc).__name__})"

    def _learn_directory_key(self, stack: Any, dep: dict) -> None:
        """The processor loads its keyring once, at boot; on arann the directory book and its key are made later
        (`setup_directory`, by the toolbox, saved to the same keyring file). On a miss, take THAT ONE book's key from
        the keyring file, so a directory made after boot does not route every grant until a restart (B1d review 2).
        The key stays in memory, as every other key the processor holds; nothing is logged."""
        learn_key(stack, ((dep or {}).get("directory_databook") or {}).get("uuid"), self._keyring_path)

    # ---- stream_capability: the self-serve media-server push capability -----------------------------

    def _stream_capability(self, request: dict, *, at: str) -> ExecResult:
        """Self-serve a media-server PUSH capability for a media/stream book (target = book_uuid).

        SECURITY INVARIANTS (honored here, re-checked at execution — never trusted from the request or the
        policy; see the x:enum / non-delegable walls for the pattern):
          - the deployment capability key NEVER leaves this process — we mint a SCOPED, short-lived token
            over it and deliver ONLY that token, ONLY sealed to a verified enc_key;
          - a token is minted ONLY for a book the requester is a verified on-chain ACTANT of — re-checked
            HERE via the ActantGate, regardless of any matched decision_policy allow-rule (a policy only
            decides auto-vs-human; THIS is the hard wall);
          - TTL is clamped to a bounded max (STREAM_CAPABILITY_MAX_TTL).
        """
        requester = request.get("requester")
        book_uuid = request.get("target")
        if not book_uuid or not requester:
            return ExecResult(ExecStatus.FAILED, "stream_capability needs a target (book_uuid) and requester")

        # No key configured -> this custodian can't self-serve capabilities; ROUTE to a human (don't crash).
        # (The live wiring leaves the minter/gate unset when MNEM_CAPABILITY_KEY_HEX is absent.)
        if self._capability_minter is None or self._actant_gate is None:
            return ExecResult(ExecStatus.ROUTE,
                              "no capability minter/actant-gate wired (deployment capability key not "
                              "configured) — routing stream_capability to a human")

        # (a) THE ACL GATE — the hard security wall. Re-check on chain that the requester is an ACTANT of
        # the TARGET book. A non-actant (or an unresolvable book) => NEVER mint; ROUTE citing it. This holds
        # even when a decision_policy allow-rule matched (defense in depth).
        if not self._actant_gate.is_actant(book_uuid, requester):
            return ExecResult(ExecStatus.ROUTE,
                              f"requester {requester} is not an actant of {book_uuid} — refusing to mint a "
                              f"stream capability (never mint for a book the requester cannot write)")

        # (b) mint a scoped, short-lived token custodian-side (TTL clamped). The kuri isn't checked for a
        # stream PUT (the media server authorizes by BOOK; content-addressing self-validates the bytes), so
        # a stable placeholder kuri is passed — the token binds to book_uuid + exp.
        ttl = self._clamp_ttl((request.get("params") or {}).get("ttl_seconds"))
        placeholder_kuri = f"mnem://{book_uuid}/stream"
        token = self._capability_minter.mint(book_uuid, placeholder_kuri, ttl_seconds=ttl)
        exp = self._token_exp(token, ttl=ttl)

        # (c) deliver it SEALED to the requester's verified enc_key -> DELIVERED with a NON-secret result
        # {book_uuid, exp}. The token is put in the SEALED grant only — never in the request result or
        # anything world-readable. No verified enc_key / no deliverer / delivery error -> defer (seal task).
        result_window = {"book_uuid": book_uuid, "exp": exp}
        if self._capability_deliverer is not None:
            try:
                if self._capability_deliverer.try_deliver(book_uuid, requester, token, exp):
                    return ExecResult(ExecStatus.DELIVERED,
                                      f"stream capability minted (ttl={ttl}s) + sealed to verified principal "
                                      f"{requester} for {book_uuid}",
                                      book_uuid=book_uuid, result=result_window)
                deferred = "no verified enc_key on file, or a post-quantum recipient not sealable v2"
            except Exception as e:  # noqa: BLE001 — best-effort auto; fall back to the human seal path
                deferred = f"delivery errored ({type(e).__name__})"
        else:
            deferred = "no capability deliverer wired"

        # Defer: queue a seal_task (a human seals the already-minted-and-scoped token to the requester) and
        # leave the request in_progress — mirroring the book-grant defer path. The seal_task carries no
        # token bytes (build_seal_task never does); the human re-mints/seals out of band.
        task = build_seal_task(request, request_book=self._own_book, book_uuid=book_uuid, tier="stream_capability",
                               grant_block=None, key_custody_ref=None, at=at,
                               seat_channel=self._seat_channel)
        self._state.append_seal_task(task)
        return ExecResult(ExecStatus.IN_PROGRESS,
                          f"stream capability minted (ttl={ttl}s); sealed delivery deferred ({deferred}) — "
                          f"seal queued for {requester} on {book_uuid}",
                          book_uuid=book_uuid, seal_task=task, result=result_window)

    @staticmethod
    def _clamp_ttl(requested: Any) -> int:
        """Clamp `params.ttl_seconds` into (0, STREAM_CAPABILITY_MAX_TTL]; a missing/invalid value falls to
        the default. A request/policy value NEVER sets an unbounded lifetime — the bounded max is enforced
        here, at execution, not trusted from the wire."""
        try:
            ttl = int(requested)
        except (TypeError, ValueError):
            return STREAM_CAPABILITY_DEFAULT_TTL
        if ttl <= 0:
            return STREAM_CAPABILITY_DEFAULT_TTL
        return min(ttl, STREAM_CAPABILITY_MAX_TTL)

    @staticmethod
    def _token_exp(token: str, *, ttl: int) -> int:
        """The token's own unix `exp` (from the v1.<payload>.<sig> body) — surfaced NON-secret in the grant
        + the request window so a client tells a live grant from a stale one without decrypting. Best-effort
        decode (the token is our own mint, so this normally succeeds); on any parse failure, fall back to a
        computed `now + ttl` (a close upper bound — never let exp-surfacing break a successful mint/deliver)."""
        import base64
        import json as _json
        import time
        try:
            payload = token.split(".")[1]
            data = _json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            return int(data["exp"])
        except Exception:  # noqa: BLE001 — unparseable token → approximate from the ttl we minted with
            return int(time.time()) + int(ttl)

    def _finish_book_grant(self, request: dict, *, book_uuid: str, tier: str, grant_block: Optional[str],
                           custody_ref: Optional[str], at: str, what: str) -> ExecResult:
        """After the on-chain grant: try to AUTO-DELIVER the content key to the requester's verified
        principal (content.keydelivery). Success -> DELIVERED (done, no human step). Deferred (no verified
        enc_key) or no deliverer wired -> queue a seal_task -> IN_PROGRESS (the human/loop delivers). A
        delivery that ERRORS falls back to the seal path too — auto-delivery never blocks the grant."""
        requester = request.get("requester")
        if self._deliverer is not None:
            try:
                if self._deliverer.try_deliver(book_uuid, requester):
                    return ExecResult(ExecStatus.DELIVERED,
                                      f"{what}; key auto-delivered to verified principal {requester}",
                                      block_hash=grant_block, book_uuid=book_uuid)
                deferred = "no verified enc_key on file, or a post-quantum recipient not sealable v2"
            except Exception as e:  # noqa: BLE001 — best-effort auto; always fall back to the human seal
                deferred = f"delivery errored ({type(e).__name__})"
        else:
            deferred = "no deliverer wired"
        return self._queue_seal(request, book_uuid=book_uuid, tier=tier, grant_block=grant_block,
                                custody_ref=custody_ref, at=at,
                                reason=f"{what}; on-chain grant done; key delivery deferred ({deferred}) "
                                       f"— seal queued")

    def _queue_seal(self, request: dict, *, book_uuid: str, tier: str, grant_block: Optional[str],
                    custody_ref: Optional[str], at: str, reason: str) -> ExecResult:
        # THE SEAL IS NEVER AUTOMATED. File a seal_task for a human to complete via
        # ops/seal-content-key.py; the request stays in_progress (not done) until they do.
        task = build_seal_task(request, request_book=self._own_book, book_uuid=book_uuid, tier=tier, grant_block=grant_block,
                               key_custody_ref=custody_ref, at=at,
                               seat_channel=self._seat_channel)
        self._state.append_seal_task(task)
        return ExecResult(ExecStatus.IN_PROGRESS, reason, block_hash=grant_block,
                          book_uuid=book_uuid, seal_task=task)


#: a payment settled this shortly before a balance read is not taken as shown by it (a lagging node)
_SETTLE_GRACE = timedelta(minutes=2)


def _same_address(a: Any, b: Any) -> bool:
    """Two addresses are the same when their public keys are (an ss58 in another prefix is the same machine)."""
    if a == b:
        return True
    try:
        from content.directory_machine import address_key  # noqa: PLC0415
        return address_key(a) == address_key(b)
    except Exception:  # noqa: BLE001 — not comparable: not the same
        return False
