"""The deploy-time live collaborators — the ONLY place the processor touches substrate/stack directly.

Assembled by `api.live_app` (kept out of the import-light core so a missing live extra never breaks
`import autoapprover`). Each class implements one of `execute.py`'s duck-typed seams over the REAL
stack + the custodian's local signing key:

  SubstrateChainSubmitter — `transfer_keep_alive` as a signed Balances extrinsic (spend, never mint).
  StackBookGranter        — create/grant/mint/custody over `bootstrap.stack`; persists
                            the keyring after every mint (a minted key that never hits disk is a lost
                            book). It files NO `book_registration`: `create_book` requests are fulfilled by
                            the SHARED custodian_toolbox `create_book` tool, which registers the book itself
                            (with its project, or — in a namespace with no project — its namespace).
  KeyDeliverer            — `execute.Deliverer` over `content.keydelivery`: resolve the requester's
                            principal book FROM CHAIN (PrincipalChannelOf → the canonical
                            uuid5(genesis:channel) book id), read + VERIFY their principal, seal the
                            book key to their verified enc_key, and file the keyring entry INTO THEIR
                            principal book at `keyring/<bookUUID>.yobj` — as a PUBLIC (unsealed) leaf. Any
                            gate failure returns False → the processor queues the human seal. NEVER logs keys.
  ingest_drain            — the spool-drain closure (step 0): runs the operator-configured drain
                            command (`AUTOAPPROVER_DRAIN_CMD`, e.g. ops/drain-remote-spool.sh with its
                            env) and reports how many envelopes settled; unset → a no-op.
  SubstrateActantGate     — `execute.ActantGate`: the stream_capability security wall — resolve the target
                            book's channel on chain and test the requester is one of its actants (fail-
                            closed). Re-checked at execution, never trusted from the request/policy.
  CapabilityDeliverer     — `execute.CapabilityDeliverer` over content.capdelivery: seal a MINTED,
                            short-lived media-server token to the requester's verified enc_key and file a
                            `stream_capability_grant` into THEIR principal book. The deployment capability
                            key never crosses this seam — only a minted, scoped token does, and only sealed.

Delivery lands in the REQUESTER'S principal book deliberately (filing into the GRANTED book would seal
it with that book's own key — unreadable by the very recipient). The keygrants leaf is filed PUBLIC
(unsealed): its payload is ALREADY per-recipient sealed to the requester's enc_key (the inner seal is the
security boundary), and a guest does NOT hold their principal-book content key — an outer book-key seal
would lock them out. The folder tree is cleartext, so the guest walks to the leaf from the on-chain root,
reads it RAW, and unwraps with enc_private (`ops/collect-keys.py`) — no custodian step, no principal-book
key. The custodian must be an ACTANT of that principal book to file+anchor (a one-time provisioning seat).
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
from datetime import datetime, timezone
from typing import Any, Callable, Optional


# KeyDeliverer + the shared principal walk MOVED to `custodian_toolbox.deliverers` (2026-07-27):
# neither is loop-specific, and the CONSOLE path's hand needs the same deliverer — reaching into
# this service for it would make the console depend on the loop. Imported back so every existing
# `autoapprover.live.KeyDeliverer` reference keeps resolving; the capability deliverer below still
# uses the same `_find_principal_in`, now defined once in the shared library.
from custodian_toolbox.deliverers import KeyDeliverer  # noqa: F401 — re-export, external callers
from custodian_toolbox.deliverers import find_principal_in as _find_principal_in


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SubstrateChainSubmitter:
    """`transfer_keep_alive(target, amount)` — rides `mnembook.transfer` (a REAL
    Balances.transfer_keep_alive from the custodian's OWN funded balance, through the client's
    approver/audit machinery — the decision_policy leash is the standing budget). Returns an object
    with `.block_hash` when the client surfaces one."""

    def __init__(self, stack: Any, signer: Any) -> None:
        self._mnembook = stack.mnembook
        self._signer = signer

    def transfer_keep_alive(self, target: str, amount: int) -> Any:
        receipt = self._mnembook.transfer(target, int(amount), signer=self._signer)
        block = getattr(receipt, "block_hash", None) if receipt is not None else None
        return type("R", (), {"block_hash": block})()


class StackBookGranter:
    """The stack surface the custodian's key drives. `registry_path` (optional) maps existing
    book_uuid → channel for grant_read/grant_write on books created before this service ran;
    books created THIS run are tracked directly."""

    def __init__(self, stack: Any, signer: Any, configurator_addr: str, *,
                 keyring_path: Optional[str] = None, custody_inventory: Any = None,
                 registry_path: Optional[str] = None, ch1_channel: Any = None) -> None:
        self._stack = stack
        self._ch1_channel = ch1_channel          # the seating record, as the deployment names it (None: the chain's pointer)
        self._signer = signer
        self._configurator = configurator_addr
        if keyring_path:
            # fail at BOOT, not mid-request: a generic-named keyring (`keyring.json`) would otherwise raise
            # inside mint_book_key's save AFTER create_book's extrinsic landed — an on-chain book with an
            # unpersisted key. Refusing here surfaces the rename (to `<deployment>-keyring.json`, plus the
            # MNEM_KEYRING_PATH env) at service start, before any request is handled.
            from content.artifact_naming import require_locatable_name
            require_locatable_name(keyring_path, kind="keyring")
        self._keyring_path = keyring_path
        self._custody_inventory = custody_inventory      # the custodian's OWN inventory book (ch3)
        self._created: dict = {}                          # book_uuid -> channel_id (this run)
        self._registry: dict = {}                         # book_uuid -> channel_id (from registry.json)
        if registry_path and os.path.exists(os.path.expanduser(registry_path)):
            with open(os.path.expanduser(registry_path), encoding="utf-8") as f:
                for entry in (json.load(f).get("books") or {}).values():
                    if entry.get("uuid") and entry.get("channel") is not None:
                        self._registry[entry["uuid"]] = int(entry["channel"])

    def create_book(self, configurator: str) -> tuple:
        cid, bk = self._stack.create_book(configurator, signer=self._signer)
        self._created[bk] = cid
        return cid, bk

    def mint_book_key(self, book_uuid: str) -> Any:
        key = self._stack.mint_book_key(book_uuid)
        if self._keyring_path:                            # a minted key that never hits disk is a lost book
            self._stack.keyring.save(self._keyring_path, merge=True)   # the toolbox mints into it too
        return key

    def grant_on_book(self, content_channel_id: Any, addr: str, *, tier: str) -> Any:
        cid = self._channel_for(content_channel_id)
        return self._stack.grant_on_book(cid, addr, tier=tier, content_signer=self._signer,
                                         sudo_signer=None, addr_signer=None)

    def register_key_custody(self, book_uuid: str, *, at: str) -> Optional[str]:
        if self._custody_inventory is None:
            return None
        return self._stack.register_encryption_key(
            book_uuid, signer=self._signer, committed_at=at, inventory=self._custody_inventory,
            name=f"enckey-{book_uuid}", stored_on="custodian keyring (autoapprover)")


    # NOTE: `owns_app` — the membership wall this granter used to mirror — is gone. It had no callers
    # since `Executor._create_book` was delegated to the shared custodian_toolbox `create_book` tool (B1):
    # the gate lives IN the tool (`governance._project_membership`), which now also reads the `app_role`
    # table, so a copy here that read only the record's `owner` was a mirror already showing a different
    # policy than the one that runs.

    #: how long the custodian's book ledger is trusted before it is read again (a book made since appears)
    LEDGER_TTL = 60.0

    def _ledger(self) -> dict:
        """book_uuid → channel for the custodian's ACTIVE books, from its own book-registration ledger (the
        custody inventory, where every book it makes is registered). Read again after LEDGER_TTL."""
        import time as _time
        if self._custody_inventory is None:
            return {}
        cached = getattr(self, "_ledger_cache", None)
        if cached and _time.monotonic() - cached[0] < self.LEDGER_TTL:
            return cached[1]
        books = {}
        try:
            regs = self._custody_inventory.list_book_registrations() or []
        except Exception:  # noqa: BLE001 — an unreadable ledger means "not known", never a grant
            regs = []
        for r in regs:
            if r.get("book_uuid") and r.get("channel_id") is not None and (r.get("status") or "active") == "active":
                books[r["book_uuid"]] = int(r["channel_id"])
        self._ledger_cache = (_time.monotonic(), books)
        return books

    def _configures(self, channel: int) -> bool:
        """The chain says THIS custodian configures the channel (a registration alone is not proof enough: a
        book's configuration can move)."""
        read = getattr(getattr(self._stack, "mnembook", None), "channel_configurator", None)
        if read is None:
            return False
        try:
            return read(int(channel)) == self._configurator
        except Exception:  # noqa: BLE001
            return False

    def configured_by_service(self, book_uuid: str) -> bool:
        """True iff this custodian is the book's configurator: a book it made this run, one in the registry file,
        or one its book-registration ledger records AND the chain says it configures. Before the ledger was
        read, an arann archive (which sets no registry file) routed every grant_read/grant_write to a person."""
        if book_uuid in self._created or book_uuid in self._registry:
            return True
        ch = self._ledger().get(book_uuid)
        return ch is not None and self._configures(ch)

    def home_channels(self) -> set:
        """The channels of the custodian's principal books, whose keys open every escrowed key: this custodian's own
        and, when escrow names another, that one's too. Escrow being off does not exempt the first: keys escrowed
        earlier are still on chain. And the successor the escrow moved to (PQ4), when this keyring pins one: a second
        writer there stops all escrow. A failed chain read raises: the caller must not pass it."""
        escrow = getattr(self._stack, "escrow", None)
        owners = {self._configurator} | ({escrow.custodian} if escrow else set())
        found = {self._stack.mnembook.principal_channel_of(owner) for owner in owners if owner} | {self._ch1_channel}
        pinned = getattr(self._stack, "pinned_escrow_home", None)
        successor = pinned() if callable(pinned) else None
        if successor:
            found.add(int(self._stack.mnembook.channel_for_book(successor)))
        return {int(c) for c in found if c}

    def own_request_books(self) -> list:
        """Every operator's own request book, from the custodian's ch1. A failed read raises."""
        from physical.request_books import own_request_books  # noqa: PLC0415
        return own_request_books(self._stack, self._ch1_channel, self._configurator)

    def governs_protected(self, channel: int, protected: Any) -> Optional[int]:
        """The protected channel that `channel` stands above as a namespace, else None. A failed chain read raises."""
        from physical.system_namespaces import governs_protected  # noqa: PLC0415
        return governs_protected(self._stack.mnembook, channel, protected)

    def founding_namespace(self, channel: int) -> Optional[str]:
        """`/system`, `/directory` or a namespace below one, when `channel` is that by its name in the custodian's
        ledger; else None. Raises when it is a namespace and the ledger cannot say which."""
        from physical.system_namespaces import founding_namespace  # noqa: PLC0415

        def ledger() -> Any:
            if self._custody_inventory is None:
                raise LookupError("no custodian ledger is configured here")
            return self._custody_inventory
        return founding_namespace(self._stack.mnembook, channel, ledger)

    def index_page(self, channel: int, book_uuid: Any) -> Optional[str]:
        """Why the key of a NAMESPACE'S OWN book is a person's to give (it holds or ever held an index page, or its history
        cannot be read), else None. A failed chain read raises."""
        mb = self._stack.mnembook
        supports = getattr(mb, "supports_namespaces", None)      # as `founding_namespace`: an older chain has none
        if not callable(supports) or not supports() or not mb.is_namespace(int(channel)):
            return None
        from custodian_toolbox.tools.kilai_index import index_page_ever_filed  # noqa: PLC0415
        return index_page_ever_filed(self._stack, str(book_uuid), int(channel))

    def _channel_for(self, ref: Any) -> int:
        """create_book hands a channel id straight through; grant_existing hands the book_uuid — map it
        via this run's creations, then the registry. Unknown → raise (the processor isolates it)."""
        if isinstance(ref, int):
            return ref
        if ref in self._created:
            return self._created[ref]
        if ref in self._registry:
            return self._registry[ref]
        ch = self._ledger().get(ref)
        if ch is not None and self._configures(ch):
            return ch
        raise KeyError(f"no channel known for book {ref!r} (not created this run, not in the registry, not a book "
                       f"the custodian's ledger records and configures)")


class SubstrateActantGate:
    """`execute.ActantGate` over the chain — THE stream-capability security wall.

    `is_actant(book_uuid, address)`: resolve the TARGET book's channel on chain
    (`mnembook.channel_for_book`) then test membership in `mnembook.channel_actants(channel)`. This is the
    write-ACL, re-read at EXECUTION so a mint is refused for anyone who is not a current on-chain actant of
    the book they want to push to — trusting neither the request nor the policy. Fail-CLOSED: an
    unresolvable book/channel, or any chain read error, returns False (never mint on doubt)."""

    def __init__(self, mnembook: Any) -> None:
        self._mnembook = mnembook

    def is_actant(self, book_uuid: str, address: str) -> bool:
        try:
            channel = self._mnembook.channel_for_book(book_uuid)
            if not channel:
                return False                               # unbound / unknown book → fail closed
            return address in self._mnembook.channel_actants(channel)
        except Exception:  # noqa: BLE001 — a transient/unknown chain read is "not verified" → fail closed
            return False


class CapabilityDeliverer:
    """`execute.CapabilityDeliverer` over content.capdelivery — the stream-capability twin of
    `KeyDeliverer`.

    try_deliver(book_uuid, requester, token, exp): resolve the requester's principal book from chain
    (`PrincipalChannelOf` → the canonical `uuid5(genesis:channel)` book id — no lookup table), load its
    CURRENT root, find + VERIFY the principal yObj, gate via `deliverable_enc_key`, seal the token via
    `capdelivery.deliver_capability`, and file the cleartext `stream_capability_grant` yObj into THEIR book
    at `capabilities/<bookUUID>.yobj` (superseding — re-delivery overwrites in place), then anchor. False
    on ANY gate/plumbing failure — the processor falls back to the human seal queue. NEVER logs or returns
    the token except sealed inside the grant.

    Delivery lands in the REQUESTER'S principal book deliberately (like KeyDeliverer): it is the one
    surface they can already decrypt (their principal book key was sealed to them at onboarding), so the
    sealed capability rides there. The custodian must be an actant of that principal book to file+anchor
    (the configurator seats itself once, a provisioning act)."""

    def __init__(self, stack: Any, signer: Any, *, verify: Callable[[str, bytes, str], bool]) -> None:
        self._stack = stack
        self._signer = signer
        self._verify = verify

    def try_deliver(self, book_uuid: str, requester_address: str, token: str, exp: int) -> bool:
        from content.book_id import book_uuid as _canonical_book_uuid
        from content.capdelivery import (CAPABILITY_GRANT_TYPE_DOC, CapabilityDeliveryError,
                                         deliver_capability, grant_path)
        from content.keydelivery import deliverable_enc_key

        pc = self._stack.mnembook.principal_channel_of(requester_address)
        if not pc:
            return False                                   # no principal book → defer to the human
        their_uuid = _canonical_book_uuid(self._stack.mnembook.genesis_hash(), pc)
        try:
            their_key = self._stack.key_for(their_uuid)    # the custodian created their book → holds its key
        except KeyError:
            return False
        book = self._stack.conversation_book(their_uuid, pc, key=their_key)   # a content.Databook
        root = self._stack.mnembook.channel_custodian_metadata(pc)
        if not root:
            return False                                   # nothing seeded yet
        try:
            book.load(root)
        except Exception:  # noqa: BLE001 — root anchored but bytes unreachable → a human should look
            return False

        principal = _find_principal_in(book, their_key)  # the shared principal walk
        if principal is None or deliverable_enc_key(principal, requester_address,
                                                    verify=self._verify) is None:
            return False

        try:
            grant = deliver_capability(token, book_uuid, principal, requester_address,
                                       exp=exp, verify=self._verify)
        except CapabilityDeliveryError:
            return False                                   # gate failed post-check → defer

        # Type-def FIRST (the grant's ytype depends on it): `define_type` registers the book-local
        # `stream_capability_grant` type if absent and tracks its leaf; `file_record` is the single
        # construction+validation gate + tracks the grant leaf (SEALED — no `public=True`; the grant is not a
        # guest-readable payload). Both ride the SAME anchor's documents/leaf_kuris (audit completeness). No
        # `_tree`/`_pending` reach — the public Databook surface.
        book.define_type(CAPABILITY_GRANT_TYPE_DOC, signer=self._signer)
        book.file_record(grant, grant_path(book_uuid), signer=self._signer,
                         ytype="/ytypes/stream_capability_grant/")   # /capabilities/<bookUUID>.yobj
        book.anchor(signer=self._signer, committed_at=_now())
        return True


def ingest_drain(stack: Any) -> Callable[[], int]:
    """Step-0 spool drain. `AUTOAPPROVER_DRAIN_CMD` (a full shell command — e.g. the remote-spool drain
    with its env) runs per cycle; the count is the number of settled lines it prints (best-effort).
    Unset → a no-op (a purely webhook-fed deployment with no remote spool)."""
    cmd = os.environ.get("AUTOAPPROVER_DRAIN_CMD")

    def drain() -> int:
        if not cmd:
            return 0
        out = subprocess.run(shlex.split(cmd) if not any(c in cmd for c in "|&;") else ["/bin/sh", "-c", cmd],
                             capture_output=True, text=True, timeout=600)
        settled = [ln for ln in (out.stdout or "").splitlines() if "  done  " in ln or "  failed  " in ln]
        return len(settled)

    return drain
