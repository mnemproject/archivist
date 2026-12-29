"""Deliverer seams — the automatic half of key delivery, beside the tools that take the seam.

`create_book` / `create_project` accept a `deliver(book_uuid, requester) -> bool` seam: after the grant
lands, try to hand the requester the book's content key; if it can't be delivered, the grant still stands
and the key seal is DEFERRED to a human. `KeyDeliverer` is the automatic implementation.

WHY IT LIVES HERE (moved from `autoapprover.live`, 2026-07-27):
    It was written for the autoapprover — the LOOP path — but it is not loop-specific: it needs only a
    Stack plus `content.keydelivery` / `content.book_id` / `content.keygrants`. The CONSOLE path
    (mnem-cloud's `mnem-toolbox` HTTP hand) needs the same deliverer, and reaching into `autoapprover`
    for it would make the console hand depend on the loop service — an inverted layering whose only
    alternative was vendoring the whole loop service into the console image. `custodian_toolbox` is
    already shipped in that image (it IS the tool library the hand wraps), so this home costs nothing
    and both callers get the same code. The autoapprover imports it back from here.

    This was a MOVE, not a rewrite: the logic is unchanged from `autoapprover/live.py`, so old-vs-new
    diffs clean. Behaviour changes belong in their own commit.

THE SEATING RECORD (restore-lane review, round 2). `KeyDeliverer` used to seal to the first principal found in
whatever book `PrincipalChannelOf(requester)` named — a pointer the address itself sets. With only the sr25519
key, a thief could aim it at the request book, file a principal there with their own enc key, and have every
auto-approved grant sealed to them. It now runs `seat_record.seat_verdict` (D6 of
docs/intake-restore-lane-plan.md): the custodian's ch1 `operator_seat` must name the same channel, that channel
must be plainly the requester's own principal book, and the principal is read at its fixed path (and must carry
the recorded key when the seat records one). Without a `seat_registry` (the ch1 coordinates) nothing is
auto-delivered: the human seal queue takes it.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable, Optional

from .tools.onboarding import _now_iso

_log = logging.getLogger(__name__)

#: Runtime switch for mnem-core 0.21.0's v2-by-default grants (docs/design/mnem-core-0-21-deploy-order.md, Rollback).
#: Unset, empty, 1/true/yes/on: hybrid (the default). 0/false/no/off: `deliver_key(hybrid=False)`, so NEW grants are
#: sealed v1 to a recipient WITHOUT a PQ-seed encryption entry. A value that is none of these is treated as ON (the
#: default) and logged: a typo must not turn the post-quantum default off silently, and must not stop deliveries
#: either. Read at every delivery, so a restart of the writer with the variable changed is the whole rollback. It
#: does not re-wrap grants already written, but a re-delivery to the SAME recipient while it is off rewrites that
#: recipient's grant as v1.
#: FAIL CLOSED (design PD1, build plan N2; mnem-core 0.24 `deliver_key`): the switch never applies to a recipient whose
#: principal carries a PQ-seed entry (`keydelivery.carries_pq_seed_entry`). For such a recipient, with the switch off
#: (or when no single PQ-seed key qualifies, or the v2 seal fails) core raises `KeyDeliveryError` and nothing is
#: written; `try_deliver` returns False, the delivery DEFERS to the human seal queue exactly as for an unverified
#: principal, and its grant is never rewritten as v1.
HYBRID_ENV = "MNEM_KEY_DELIVERY_HYBRID"


def hybrid_delivery_enabled() -> bool:
    raw = os.environ.get(HYBRID_ENV, "").strip().lower()
    if raw in ("", "1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    _log.warning("%s=%r is not 0/1/true/false/yes/no/on/off: keeping hybrid (v2) delivery ON", HYBRID_ENV, raw)
    return True


def find_principal_in(book: Any, key: bytes) -> Optional[dict]:
    """Walk a principal book's tree for its `/ytypes/principal/` yObj (the verify target). Shared by both
    deliverers (key + capability) so the resolution is defined once. `book` is a `content.Databook`
    (opened with `key`, so `book.retrieve` unseals with it) — the public read surface, no `_tree` reach.
    Any unwalkable tree / non-JSON leaf is simply skipped → None (defer to the human)."""
    try:
        for p, _k in book.walk():
            if not p.endswith((".yobj", ".json")):
                continue
            try:
                y = json.loads(book.retrieve(p))
            except Exception:  # noqa: BLE001 — a non-JSON leaf is simply not the principal
                continue
            if y.get("ytype") == "/ytypes/principal/":
                return y
    except Exception:  # noqa: BLE001 — unwalkable tree → defer
        return None
    return None


#: `KeyDeliverer._recipient`'s states, in words for a person
_WRAP_REFUSALS = {
    "no_principal": "it has no principal book",
    "no_registry": "this hand is not told where the seating records are",
    "verdict_failed": "its seating record could not be read",
    "held": "its principal book does not match its seating record",
    "no_book_key": "this hand holds no key to its principal book",
    "no_root": "nothing was ever written to its principal book",
    "load_failed": "its principal book could not be read",
    "no_enc_key": "it has published no encryption key that checks out",
}


class KeyDeliverer:
    """`execute.Deliverer` over content.keydelivery — the automatic half of directive 5.

    try_deliver(book_uuid, requester): resolve the requester's principal book from chain
    (`PrincipalChannelOf` → `content.book_id.book_uuid(genesis, channel)` — the canonical binding, no
    lookup table), load its CURRENT root, find + VERIFY the principal yObj, gate via
    `deliverable_enc_key`, seal via `deliver_key`, and file the grants yObj into THEIR book at the
    role-labelled `keyring/<role>/<aa>/<bb>/<project_uuid>/<book_uuid>.yobj` leaf (superseding —
    re-delivery overwrites in place), then anchor. False on ANY gate/plumbing failure — the caller falls
    back to the human seal queue.

    LAYOUT (plan B10). The grants leaf is role-labelled + project-grouped. `role` and `project_uuid` are
    supplied by the OPTIONAL resolvers below (`role_of(book_uuid, requester)`, `project_uuid_of(book_uuid)`)
    — the delivery SEAM (`try_deliver(book_uuid, requester)`) is UNCHANGED so no caller (incl. mnem-cloud's
    injected `deliver`) has to know about them. When either resolver is absent or returns None, delivery
    falls back to the LEGACY flat `/keyring/<book_uuid>.yobj` — auto-delivery never breaks over a missing
    label. The `<role>` segment is a cleartext label, never authority (see `content.keygrants`); the inner
    per-recipient X25519 seal is the whole security boundary.

    MIXED LAYOUTS ARE SAFE BY MERGE, NOT BY PREFERENCE. Two writers can legitimately file different homes
    for the same book (this deliverer with resolvers wired vs. one without — mnem-cloud's console hand — and
    `role` itself changes when a read grant is followed by a write grant). So read-before-extend MERGES
    every candidate leaf (`select_grants_paths` + `merge_grants`) instead of picking one: a preference would
    make the other writer's leaf invisible, i.e. a key delivered but un-unwrappable. And a delivery only
    reports True once the recipient's entry has been READ BACK through the readers' own path — a write that
    cannot be read back must not claim success."""

    def __init__(self, stack: Any, signer: Any, *, verify: Callable[[str, bytes, str], bool],
                 role_of: Optional[Callable[[str, str], Optional[str]]] = None,
                 project_uuid_of: Optional[Callable[[str], Optional[str]]] = None,
                 seat_registry: Optional[dict] = None,
                 after_delivered: Optional[Callable[[str, str], Any]] = None) -> None:
        # `after_delivered(book_uuid, requester)` runs once a key has been delivered and read back: the service
        # catch-up (namespaces-and-services §4). Its failure never changes the key delivery's answer.
        self._after_delivered = after_delivered
        self._seat_registry = dict(seat_registry) if seat_registry else None
        self._stack = stack
        self._signer = signer
        self._verify = verify
        self._role_of = role_of
        self._project_uuid_of = project_uuid_of

    def _leaf_path(self, book_uuid: str, requester_address: str) -> str:
        """The grants-leaf path to file at: the role-labelled grouped path when BOTH a role and a
        project_uuid resolve, else the legacy flat path. A resolver that raises is treated as "unknown"
        (fall back to flat) — a labelling lookup must never break a delivery that otherwise can proceed —
        but it is LOGGED at warning with the traceback, because a resolver that fails every call quietly
        moves every delivery to the other layout, and a silent layout switch is the thing that used to be
        diagnosable only from the tree."""
        from content.keygrants import flat_keyring_leaf_path, keyring_leaf_path
        role = project = None
        try:
            role = self._role_of(book_uuid, requester_address) if self._role_of else None
            project = self._project_uuid_of(book_uuid) if self._project_uuid_of else None
        except Exception:  # noqa: BLE001 — a resolver hiccup → flat fallback, never a failed delivery
            _log.warning("keyring label resolver failed for book %s (requester %s) — filing the grant at "
                         "the legacy flat leaf; readers merge both layouts so the grant is still "
                         "readable, but the label is lost", book_uuid, requester_address, exc_info=True)
            role = project = None
        if role and project:
            return keyring_leaf_path(role, project, book_uuid)
        return flat_keyring_leaf_path(book_uuid)

    def _existing_grants(self, book: Any, book_uuid: str) -> Optional[dict]:
        """The book's current grants for `book_uuid`, MERGED across every keyring leaf that carries them —
        so a second recipient EXTENDS rather than replaces, whichever leaf the previous writer used. Walks
        the book's `/keyring/` leaves, takes them ALL (`keygrants.select_grants_paths`) and unions their
        maps (`merge_grants`); reads each RAW via `read_public` (the leaf is unsealed; `retrieve` would try
        to unseal plaintext). Merging rather than picking is the #407 lesson applied correctly: a preference
        would strand the other writer's grants behind the leaf this one does not extend. Any walk failure →
        None (treat as first delivery); an individual unreadable leaf is skipped."""
        from content.keygrants import KEYRING_FOLDER, merge_grants, select_grants_paths
        try:
            candidates = [p for p, _k in book.walk()
                          if p.startswith(f"/{KEYRING_FOLDER}/") and p.endswith(".yobj")]
        except Exception:  # noqa: BLE001 — unwalkable tree → treat as first delivery
            return None
        leaves = []
        for chosen in select_grants_paths(candidates, book_uuid):
            try:
                leaves.append(json.loads(book.read_public(chosen)))
            except Exception:  # noqa: BLE001 — one unreadable leaf must not drop the others
                _log.warning("keyring leaf %s in the recipient's book is unreadable — skipped for the "
                             "grants merge", chosen, exc_info=True)
        return merge_grants(leaves, book_uuid)

    # The states `_recipient` answers. "ok" carries the recipient's loaded principal book, its verified principal
    # and enc_key. NO_GRANT_POSSIBLE are states in which no grant can be on file for the address's verified key
    # (there is no principal book, nothing was ever anchored in it, or there is no verified enc key a grant could
    # be sealed to); the rest are reads that could not be made.
    _NO_GRANT_POSSIBLE = frozenset({"no_principal", "held", "no_root", "no_enc_key"})

    def _recipient(self, book_uuid: str, address: str) -> tuple:
        """Resolve `address`'s principal book the way delivery does: `PrincipalChannelOf`, checked against the
        custodian's seating record (never the pointer alone), the book opened with the custodian's key and
        loaded at its anchored root, and the verified principal's enc_key. Returns `(state, book, principal,
        enc_key)`; `state` is "ok" or the first step that stopped it. Shared by `try_deliver` (which defers on
        any non-ok state) and `has_grant` (which tells "no grant can exist" from "could not read")."""
        from content.book_id import book_uuid as _canonical_book_uuid
        from content.keydelivery import deliverable_enc_key

        pc = self._stack.mnembook.principal_channel_of(address)
        if not pc:
            return "no_principal", None, None, None        # no principal book → defer to the human
        # THE SEATING RECORD, not the pointer: the requester sets PrincipalChannelOf itself
        if not self._seat_registry:
            _log.warning("no seat registry (ch1) is configured, so key delivery of book %s to %s is left to a "
                         "human: the chain's principal pointer alone is never trusted", book_uuid, address)
            return "no_registry", None, None, None
        from .seat_record import HOLD_REASONS, seat_verdict
        try:
            verdict = seat_verdict(chain=self._stack.mnembook, stack=self._stack, address=address,
                                   principal_channel=int(pc), deployment=self._seat_registry,
                                   verify=self._verify, require_recorded_key=False)
        except Exception:  # noqa: BLE001 — cannot read the record or the book → a human should look
            _log.warning("could not check the seating record for %s; delivery of %s left to a human",
                         address, book_uuid, exc_info=True)
            return "verdict_failed", None, None, None
        if verdict["hold"] or verdict["no_key"]:
            _log.warning("key delivery of book %s to %s left to a human: %s", book_uuid, address,
                         HOLD_REASONS.get(verdict["hold"], "no principal that verifies at its fixed path"))
            return "held", None, None, None
        their_uuid = _canonical_book_uuid(self._stack.mnembook.genesis_hash(), pc)
        try:
            their_key = self._stack.key_for(their_uuid)    # the custodian created their book → holds its key
        except KeyError:
            return "no_book_key", None, None, None
        book = self._stack.conversation_book(their_uuid, pc, key=their_key)   # a content.Databook
        root = self._stack.mnembook.channel_custodian_metadata(pc)
        if not root:
            return "no_root", None, None, None             # nothing seeded yet
        try:
            book.load(root)
        except Exception:  # noqa: BLE001 — root anchored but bytes unreachable → a human should look
            return "load_failed", None, None, None

        principal = verdict["principal"]                   # the fixed-path principal the verdict checked
        enc_key = deliverable_enc_key(principal, address, verify=self._verify)
        if principal is None or enc_key is None or enc_key.lower() != verdict["enc_key"]:
            return "no_enc_key", None, None, None
        return "ok", book, principal, enc_key

    def has_grant(self, book_uuid: str, address: str, *, post_quantum: bool = False) -> Optional[bool]:
        """Does `address` already hold `book_uuid`'s content key? True when a key grant for this book, sealed to
        the address's VERIFIED enc_key, is filed in its principal book (every keyring leaf for the book, merged,
        exactly as the readers and `try_deliver` resolve them). False when it is not, or when no grant can be
        on file (no principal book, nothing anchored in it, no verified enc_key: a delivery would defer).
        None when it cannot be answered (no seating record configured, the record or the book unreadable, a
        keyring leaf for this book unreadable with no grant found in the others): the caller reports such an
        address as unknown and does not deliver. Writes nothing; never raises for a read that fails.
        `post_quantum`: only a grant sealed v2 counts; a v1 one is False, and a delivery seals it again."""
        from content.keygrants import KEYRING_FOLDER, merge_grants, scheme_for, select_grants_paths
        from content.keywrap import WRAP_SCHEME_V2
        try:
            state, book, _principal, enc_key = self._recipient(book_uuid, address)
        except Exception:  # noqa: BLE001 — a chain read that fails is "unknown", never "no grant"
            _log.warning("could not resolve %s's principal book to look for a grant of %s", address,
                         book_uuid, exc_info=True)
            return None
        if state != "ok":
            return False if state in self._NO_GRANT_POSSIBLE else None
        try:
            candidates = [p for p, _k in book.walk()
                          if p.startswith(f"/{KEYRING_FOLDER}/") and p.endswith(".yobj")]
        except Exception:  # noqa: BLE001 — an unwalkable tree is unknown, not "no grant"
            return None
        leaves, unreadable = [], False
        for chosen in select_grants_paths(candidates, book_uuid):
            try:
                leaves.append(json.loads(book.read_public(chosen)))
            except Exception:  # noqa: BLE001
                unreadable = True
        merged = merge_grants(leaves, book_uuid)
        if merged and bytes.fromhex(enc_key).hex() in merged.get("grants", {}) and (
                not post_quantum or scheme_for(merged, bytes.fromhex(enc_key)) == WRAP_SCHEME_V2):
            return True
        return None if unreadable else False

    def wrap_refusal(self, address: str) -> Optional[str]:
        """Why no key could be wrapped for `address` now, or None. Reads only: `design_plan` asks it before anything
        is made, so a design whose requester cannot receive the keys is sent back instead of half built."""
        state, _book, _principal, _enc = self._recipient("(a new book)", address)
        return None if state == "ok" else _WRAP_REFUSALS.get(state, f"its principal book could not be used ({state})")

    def native_recipient(self, address: str) -> tuple:
        """`(why not | None, enc_key | None)`: whether a key can be delivered to `address` now AND would be sealed
        post-quantum, because it was born native. Reads only."""
        from content.keydelivery import carries_pq_seed_entry
        state, _book, principal, enc_key = self._recipient("(a new book)", address)
        if state != "ok":
            return _WRAP_REFUSALS.get(state, f"its principal book could not be used ({state})"), None
        if not carries_pq_seed_entry(principal):
            return "it has no post-quantum key of its own, so its asks could not be protected in one", None
        if not hybrid_delivery_enabled():
            return f"this hand delivers no post-quantum key now ({HYBRID_ENV} is off)", None
        return None, enc_key.lower()

    def wrap_for(self, book_uuid: str, address: str) -> dict:
        """The `keygrants` envelope that hands `book_uuid`'s key to `address` alone, sealed exactly as `try_deliver`
        seals it, and WRITTEN NOWHERE: a design's one reply carries it. Raises `KeyDeliveryError` when it cannot be
        sealed; never falls back to a weaker seal or an unverified key."""
        from content.keydelivery import KeyDeliveryError, deliver_key
        if self._is_escrow_home(book_uuid, address):
            raise KeyDeliveryError("this is the key of the keyring escrow home, which is never handed to anyone")
        state, _book, principal, _enc = self._recipient(book_uuid, address)
        if state != "ok":
            raise KeyDeliveryError(_WRAP_REFUSALS.get(state, f"its principal book could not be used ({state})"))
        return deliver_key(book_uuid, self._stack.key_for(book_uuid), principal, address, verify=self._verify,
                           hybrid=hybrid_delivery_enabled())

    def try_deliver(self, book_uuid: str, requester_address: str) -> bool:
        from content.keydelivery import KeyDeliveryError, deliver_key
        from content.keygrants import KEYGRANTS_TYPE_DOC

        if self._is_escrow_home(book_uuid, requester_address):
            # K2 (D5): the custodian principal book's key is the ESCROW HOME key — it opens every escrowed
            # book key on chain. Handing it to anyone but the custodian hands out the whole keyring, so
            # this never auto-delivers it; a human decides (and should decline).
            _log.error("refusing to deliver book %s's key to %s: it is the keyring escrow home key "
                       "(the custodian's principal book), which opens every escrowed key", book_uuid,
                       requester_address)
            return False
        state, book, principal, enc_key = self._recipient(book_uuid, requester_address)
        if state != "ok":
            return False                                   # every non-ok state defers to the human seal

        # read any existing grants — MERGED across every keyring leaf, whichever layout wrote them — so a
        # second recipient extends rather than replaces, then file at the role-labelled grouped leaf (flat
        # fallback). A twin left behind under the other layout is harmless because readers MERGE; it would
        # NOT be harmless under a layout preference (that is F1: a delivery that reports success and leaves
        # the key unreadable).
        path = self._leaf_path(book_uuid, requester_address)
        existing = self._existing_grants(book, book_uuid)
        try:
            grants = deliver_key(book_uuid, self._stack.key_for(book_uuid), principal,
                                 requester_address, verify=self._verify, grants_yobj=existing,
                                 hybrid=hybrid_delivery_enabled())
        except KeyDeliveryError as exc:
            # FAIL CLOSED (design PD1): a PQ-seed recipient that cannot be sealed v2 is DEFERRED, never sealed v1;
            # nothing was written. The reason names no key.
            _log.warning("deferring book %s's key to %s: %s", book_uuid, requester_address, exc)
            return False

        # PUBLIC leaf: the grants payload is ALREADY per-recipient sealed to the requester's enc_key, so the
        # outer book-key seal is pure harm — it would lock out the very guest we're delivering to (a guest
        # does not hold their principal-book content key). Stored plaintext, the folder tree being cleartext,
        # so the guest walks to it (on-chain root) + reads it RAW + unwraps with enc_private. Security is the
        # INNER seal (keygrants.add_grant), untouched. (Fixes docs/app-runtime-gaps.md "guests lack key".)
        # Type-def FIRST (the grants leaf's ytype depends on it): `define_type` registers the book-local
        # `keygrants` type if absent and tracks its leaf in the book's changelog; `file_record` is the single
        # construction+validation gate + tracks the grants leaf — both ride the SAME anchor's
        # documents/leaf_kuris (audit completeness). No `_tree`/`_pending` reach — the public Databook surface.
        book.define_type(KEYGRANTS_TYPE_DOC, signer=self._signer)
        book.file_record(grants, path, signer=self._signer, ytype="/ytypes/keygrants/", public=True)
        book.anchor(signer=self._signer, committed_at=_now_iso())

        # READ-BACK GATE. A write that cannot be read back must not return True. We re-run the READERS' own
        # resolution (`_existing_grants` = walk + select_grants_paths + merge) over the anchored tree and
        # require the recipient's entry to be there. This is what stops a "successful" delivery that lands
        # in a leaf nobody consults (F1) from being reported as delivered: the caller sees False and queues
        # the human seal instead of a guest who cannot unwrap.
        readback = self._existing_grants(book, book_uuid)
        # `add_grant` keys entries on `bytes.hex()` (lower-case); normalise the principal's declared enc_key
        # the same way so a differently-cased hex string is not read as a missing grant.
        entry_key = bytes.fromhex(enc_key).hex()
        if not readback or entry_key not in readback.get("grants", {}):
            _log.error("key delivery for book %s to %s filed at %s but the grant did NOT read back through "
                       "the readers' resolution — reporting FAILURE so the human seal queue picks it up",
                       book_uuid, requester_address, path)
            return False
        if self._after_delivered is not None:
            try:
                self._after_delivered(book_uuid, requester_address)
            except Exception:  # noqa: BLE001 — the key is delivered; the catch-up is the next change's to repair
                _log.warning("service catch-up after the key of %s to %s failed", book_uuid, requester_address,
                             exc_info=True)
        return True

    def _is_escrow_home(self, book_uuid: str, requester_address: str) -> bool:
        """True when `book_uuid` is the escrow home (the configured custodian's principal book) and the
        requester is someone other than that custodian. Fails CLOSED: if escrow is configured but the home
        cannot be resolved, a delivery is not attempted for a book that might be it."""
        if str(book_uuid).startswith("escrow-home:"):         # content.home_successor.PIN_PREFIX: never a book
            return True
        raw = getattr(self._stack, "raw", self._stack)        # a LiveStack adapter carries no escrow surface
        cfg = getattr(raw, "escrow", None)
        if not cfg or requester_address == cfg.custodian:
            return False
        try:
            home = raw.escrow_home_book()
        except Exception:  # noqa: BLE001 — cannot tell → refuse rather than risk handing out the home key
            _log.warning("could not resolve the keyring escrow home; refusing to auto-deliver %s", book_uuid,
                         exc_info=True)
            return True
        return bool(home) and book_uuid == home

    def _find_principal(self, book: Any, key: bytes) -> Optional[dict]:
        return find_principal_in(book, key)


__all__ = ["KeyDeliverer", "find_principal_in"]
