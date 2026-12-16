"""Authorized resolve (I-Authz): the single index entrypoint the media server calls to turn a
`(book, path, principal)` into a `(kuri, capability)` — composing the three pieces the index owns:

  1. the chain READ-ACL — can the principal READ the book? Read admission = ACTANT ∪ LISTENER. CANONICAL
     SEMANTICS: an actant can read AND write; a listener can ONLY read. A book's OWNER/writer is an
     actant, so read must admit actants too — never gate reads on the listener set alone (gate ②, on-chain);
  2. resolution — path → kuri (the `Resolver` over the persistent projection);
  3. capability — a short-TTL token the media server verifies offline before serving (the handoff to
     serving).

Denials return `None` uniformly, and the read-ACL check runs BEFORE resolution, so a non-reader can't
even probe whether a path exists. The mnembook client is duck-typed (`is_listener` + `channel_actants`),
and `channel_of` maps a book to its channel — both injected, so this stays decoupled from the chain
transport and from where the book↔channel binding is kept.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from . import capability as capability_mod
from .capability import CapabilityMinter
from .resolver import Resolver

DEFAULT_TTL_SECONDS = 300

# The most a single batch may mint, enforced BOTH at the request model (so an unauthenticated oversized
# body is a 422 before anything is allocated) and in `authorize_batch`.
#
# 128, not 512. One ACL check licenses this much MINTING, and a pre-signed URL is not free: on the
# token-only credential path (a Cloud Run / GCE default SA, the documented fallback) every `signed_url`
# costs a credential refresh AND an IAM signBlob call — two network round trips PER KURI, serialized, in
# one handler on a single-process index. At 512 that is ~1024 sequential round trips in a single request,
# which is an authorized reader stalling the index for everyone, and past `ops/kilai.py`'s 30s client
# timeout besides. The client chunks to this size (`content.gateway_backend.MAX_BATCH_KURIS`), so a bigger
# read is more batches, not a refused one.
MAX_BATCH_KURIS = 128


@dataclass(frozen=True)
class Grant:
    """An authorized read: the resolved `kuri`, a capability token scoped to it, and (cloud / private
    backend) an optional pre-signed `redirect_url` the media server can 302 to instead of building its
    own URL — None when the gateway serves the bytes itself (local / LAN / public mirror)."""

    kuri: str
    capability: str
    # Unix seconds at which the capability (and any pre-signed redirect_url) stops being valid. A client
    # that caches a grant MUST honour this rather than assume a TTL: the batch reader guessed "an hour"
    # from the DELEGATION expiry while the capability's own TTL is DEFAULT_TTL_SECONDS (300), so it would
    # happily serve a credential with seconds of life left. Optional so a pre-`expires_at` client is
    # unaffected.
    expires_at: Optional[int] = None
    redirect_url: Optional[str] = None


class AuthorizingResolver:
    def __init__(self, resolver: Resolver, minter: CapabilityMinter, mnembook: Any, *,
                 channel_of: Callable[[str], Optional[int]], ttl_seconds: int = DEFAULT_TTL_SECONDS,
                 url_minter: Optional[Callable[[str, str], Optional[str]]] = None,
                 write_url_minter: Optional[Callable[[str, str], Optional[str]]] = None,
                 resolve_principal: Optional[Callable[[str], list]] = None,
                 chain_verify: Optional[Callable[[str, bytes, str], bool]] = None,
                 presence_probe: Optional[Callable[[str, list], set]] = None,
                 clock: Callable[[], float] = time.time):
        self._resolver = resolver
        self._minter = minter
        self._mnembook = mnembook          # duck-typed: is_listener(channel_id, address) -> bool
        self._channel_of = channel_of      # book_uuid -> channel_id | None
        self._ttl = ttl_seconds
        self._url_minter = url_minter      # (book_uuid, kuri) -> signed GET redirect url (private cloud), or None
        self._write_url_minter = write_url_minter   # (book_uuid, kuri) -> signed PUT url (durable actant write), or None
        # addr -> the addresses co-controlled by the requester's PRINCIPAL (Phase 2c): resolve a multi-key
        # identity to all its keys (via find_principal over the inventory channel). None/[] => bare address.
        self._resolve_principal = resolve_principal
        # R3 (cross-operator): verify a chain-key (sr25519) signature by ss58 address. None => R3 disabled
        # (the signed-request endpoint 403s). Injected so the chain-key scheme stays out of this module and
        # the wiring is unit-tested with a stub (the runtime wires substrate-interface's sr25519 verify).
        self._chain_verify = chain_verify
        # (book_uuid, kuris) -> the subset the AUTHORITATIVE store actually holds. The negotiation half of a
        # push: "which of these do you already have?" answered once, instead of the pusher GETting every
        # object to discover it need not send it. None => `/presence-batch` answers nothing (unwired).
        self._presence_probe = presence_probe
        self._clock = clock

    def _listener_addresses(self, principal_addr: str) -> list:
        """The addresses to check against the channel's listener ACL: the requester, plus — when a
        principal resolver is wired (Phase 2c) — every address co-controlled by the SAME principal, so a
        multi-key user is admitted if ANY of their keys is a listener. This resolves the requester to a
        principal (via `find_principal` over its inventory channel), not a bare address; it falls back to
        just the requester when inventory isn't bootstrapped / unresolved."""
        if self._resolve_principal is None:
            return [principal_addr]
        return self._resolve_principal(principal_addr) or [principal_addr]

    def _can_read(self, channel_id: int, principal_addr: str) -> bool:
        """READ admission = ACTANT (read+write) OR LISTENER (read-only). CANONICAL SEMANTICS: an actant
        can read AND write; a listener can ONLY read. A book's own writer/owner is an ACTANT — so gating
        reads on the listener set ALONE wrongly locks the owner out of their own book. Admit if ANY
        co-controlled key of the requester's principal (Phase 2c) is in EITHER the actant set or the
        listener set. (The ACL seat is necessary, not sufficient — the reader still needs the per-book
        content key; this only gates the capability mint.)"""
        addrs = self._listener_addresses(principal_addr)
        _actants = getattr(self._mnembook, "channel_actants", None)   # duck-typed: some clients read-only
        actants = set(_actants(channel_id) or []) if _actants else set()
        return (any(a in actants for a in addrs)
                or any(self._mnembook.is_listener(channel_id, a) for a in addrs))

    def authorize_read(self, book_uuid: str, path: str, principal_addr: str) -> Optional[Grant]:
        """`Grant(kuri, capability)` iff the book maps to a channel, the requester's PRINCIPAL can READ it
        (an ACTANT or a LISTENER — any co-controlled key counts, Phase 2c), and the path resolves; else
        `None` (no leak of why)."""
        channel_id = self._channel_of(book_uuid)
        if channel_id is None:
            return None
        if not self._can_read(channel_id, principal_addr):
            return None                    # not in the read ACL (actant∪listener) — before resolving (no path probe)
        kuri = self._resolver.resolve(book_uuid, path)
        if kuri is None:
            return None                    # no such path
        redirect_url = self._url_minter(book_uuid, kuri) if self._url_minter else None
        return Grant(kuri=kuri, capability=self._minter.mint(book_uuid, kuri, ttl_seconds=self._ttl),
                     redirect_url=redirect_url)

    @staticmethod
    def _requests_the_sentinel(kuris) -> bool:
        """Is any requested kuri the book-scope sentinel? Then refuse — a 403, not a crash.

        `CapabilityMinter.mint` refuses the sentinel too, and that guard stays: it is the last line, and
        it is what makes `covers()` safe to trust. But `mint` raises `CapabilityError`, and the request's
        kuri is CLIENT-CONTROLLED with no handler for that exception — so an ACL-admitted reader who
        signed for kuri `*` got a 500 out of `/authorize-request` and `/authorize-batch`. Failing closed,
        but a 500 is the wrong answer to a request that is simply not authorized: there is no object named
        `*`, and saying so as a refusal keeps the denial surface uniform instead of advertising an
        internal error the caller can trigger at will."""
        return any(str(k) == capability_mod.BOOK_SCOPE for k in kuris)

    def authorize_request(self, token: Any, delegation: Any) -> Optional[Grant]:
        """**R3 — cross-operator, self-service.** Authorize a SIGNED request for `(book, kuri)` and mint a
        capability for THAT kuri. Unlike `authorize_read` (path-based, and it TRUSTS the `principal` field —
        only safe behind the host's own boundary), this is signature-gated end-to-end: a device key signed
        the request, the chain key (the delegation) vouched for the device, and the proven address is checked
        against the channel's READ ACL (ACTANT ∪ LISTENER — an actant can read too) — no shared secret,
        no trusted principal. It is **kuri-based**, so
        it can authorize the sealed MEDIA blob at a leaf's `source.ypath` (which has no logical path, so the
        path-based `/authorize` cannot) — the two-hop video read. Returns a `Grant` for the requested kuri or
        `None` (no leak of why). `token`/`delegation` are `content.reqauth.RequestToken`/`Delegation`."""
        if self._chain_verify is None:
            return None                                  # R3 not wired (no chain-key verifier)
        if self._requests_the_sentinel([getattr(token, "kuri", "")]):
            return None
        channel_id = self._channel_of(token.book)
        if channel_id is None:
            return None
        from content import reqauth                       # lazy: content is a sibling service

        def _can_read(_book: str, address: str) -> bool:   # ACTANT ∪ LISTENER (an actant can read too)
            return self._can_read(channel_id, address)
        try:
            reqauth.authorize_read(token, delegation, chain_verify=self._chain_verify,
                                   is_listener=_can_read, now=int(self._clock()))
        except reqauth.AuthError:
            return None                                  # bad signature / delegation / freshness / not a listener
        # mint for the REQUESTED kuri (kuri-based — serves the media blob, not just a path's leaf yObj)
        redirect_url = self._url_minter(token.book, token.kuri) if self._url_minter else None
        return Grant(kuri=token.kuri, capability=self._minter.mint(token.book, token.kuri, ttl_seconds=self._ttl),
                     redirect_url=redirect_url)

    MAX_BATCH = MAX_BATCH_KURIS

    def authorize_batch(self, token: Any, delegation: Any, kuris) -> "Optional[list]":
        """**R3 BATCH** — `authorize_request` for a SET of kuris, with the gate run ONCE.

        Every check `authorize_request` performs is a per-BOOK fact: the device signature, the chain-key
        delegation, and the channel's READ ACL. Only the mint is per-kuri. Paying the whole gate per object
        meant ~90 App Engine round trips to open one book, which is what made a gateway-backed operator read
        take minutes. This runs the gate once and then mints for each requested kuri.

        THE SIGNATURE MUST BIND THE SET, or this is not an optimization but a hole: a token signed for one
        kuri would authorize mints for any others a caller appended. `token.kuri` therefore carries
        `reqauth.batch_scope(kuris)` and is recomputed here from the kuris actually supplied — a mismatch is
        a refusal, exactly as a bad signature is. The scope is over the SORTED, DEDUPED set, so the client
        may batch in whatever order it listed.

        Returns a list of `Grant`, one per DISTINCT requested kuri in first-seen order, or `None` (no leak
        of why). Each carries `expires_at`, so a caching client never has to assume a TTL.
        """
        # The gate — bound, deduped, set-bound signature, ACL — is `_batch_gate` (shared with the write
        # batch and the presence negotiation, which run exactly the same checks over the same set).
        # DEDUPED matters here beyond tidiness: each duplicate would cost its own signed-URL mint, two IAM
        # round trips apiece on the token-only credential path. One distinct object, one grant.
        requested = self._batch_gate(token, delegation, kuris, actant_only=False)
        if requested is None:
            return None
        expires_at = int(self._clock()) + int(self._ttl)
        return [Grant(kuri=k,
                      capability=self._minter.mint(token.book, k, ttl_seconds=self._ttl),
                      expires_at=expires_at,
                      redirect_url=self._url_minter(token.book, k) if self._url_minter else None)
                for k in requested]

    def _batch_gate(self, token: Any, delegation: Any, kuris, *, actant_only: bool) -> "Optional[list]":
        """The whole per-BOOK gate for a batch, run ONCE — the shared spine of `authorize_batch` (reads),
        `authorize_write_batch` (writes) and `presence_batch`. Returns the DEDUPED requested kuris in
        first-seen order when the caller is admitted, else `None` (no leak of why).

        Every check a per-object call makes still runs here: the device signature, the chain-key delegation,
        request freshness, and the on-chain ACL — `actant_only=True` gates on the ACTANT set (writes), else
        on ACTANT ∪ LISTENER (reads). Batching is sound precisely because all of those are facts about the
        BOOK; only the per-kuri work (a mint, a presence probe) is per object. Once per book per batch —
        never zero times.

        THE SIGNATURE MUST BIND THE SET: `token.kuri` carries `reqauth.batch_scope(kuris)`, recomputed here
        from the kuris actually supplied, so a token signed for one set can never authorize another the
        caller appended to. Compared BEFORE any ACL work, so a mismatched set never reaches the chain reads.
        """
        if self._chain_verify is None:
            return None                                  # R3 not wired (no chain-key verifier)
        # BOUND FIRST, then materialize (see `authorize_batch`): the O(N) allocation is wasted on a request
        # that is about to be refused.
        if not kuris or len(kuris) > self.MAX_BATCH:
            return None
        requested = list(dict.fromkeys(str(k) for k in kuris))
        if self._requests_the_sentinel(requested):
            return None
        from content import reqauth                       # lazy: content is a sibling service

        if self._scoped_gate(token, delegation, expect_scope=reqauth.batch_scope(requested),
                             actant_only=actant_only) is None:
            return None
        return requested

    def _scoped_gate(self, token: Any, delegation: Any, *, expect_scope: str,
                     actant_only: bool) -> "Optional[int]":
        """The per-BOOK gate itself, with the signature's binding supplied by the caller. Returns the
        book's `channel_id` when the caller is admitted, else `None` (no leak of why).

        Split out of `_batch_gate` so the BOOK-GRANT route runs the identical gate rather than a second
        copy of it. What differs between the request kinds is only what the signature must bind — a batch
        binds its deduped SET (`reqauth.batch_scope`), a prefix request binds its BOOK
        (`reqauth.book_scope`) — and that is now a parameter instead of a reason to duplicate the device
        signature, delegation, freshness and ACL checks. Two copies of an authorization gate are two
        chances for one of them to drift, and the drift would not look like an error.

        The scope is compared before the ACL work, so a mismatched request never reaches the on-chain
        listener/actant reads. It is NOT before EVERY chain read: `_channel_of(token.book)` runs first and
        is itself a live chain lookup (see `runtime.py`). An earlier version of this line said "before any
        chain read", which was simply wrong — the cheap-refusal ordering here is about the ACL, not about
        touching the chain at all."""
        channel_id = self._channel_of(token.book)
        if channel_id is None:
            return None
        from content import reqauth                       # lazy: content is a sibling service

        if getattr(token, "kuri", None) != expect_scope:
            return None

        def _can_read(_book: str, address: str) -> bool:   # ACTANT ∪ LISTENER (an actant can read too)
            return self._can_read(channel_id, address)

        def _is_actant(_book: str, address: str) -> bool:  # WRITES gate on the ACTANT set only
            addrs = self._listener_addresses(address)
            _actants = getattr(self._mnembook, "channel_actants", None)
            actants = set(_actants(channel_id) or []) if _actants else set()
            return any(a in actants for a in addrs)
        try:
            if actant_only:
                reqauth.authorize_write(token, delegation, chain_verify=self._chain_verify,
                                        is_actant=_is_actant, now=int(self._clock()))
            else:
                reqauth.authorize_read(token, delegation, chain_verify=self._chain_verify,
                                       is_listener=_can_read, now=int(self._clock()))
        except reqauth.AuthError:
            return None
        return channel_id

    def authorize_prefix(self, token: Any, delegation: Any) -> "Optional[Grant]":
        """**R3 PREFIX** — ONE capability covering every kuri in `token.book`, or `None`.

        The same gate every read pays, run once, and then a single BOOK-SCOPED mint instead of one per
        object. It exists because the negotiation count, not the byte count, is what made a clone
        unusable: a gateway-backed reader paid an authorization round trip per object — "218 objects
        fetched to open one book, 211 of them individually authorized, 482s" — and `/authorize-batch`
        only reduced that to one round trip per chunk, whose grants then went STALE during a long
        transfer and fell back to per-object mints anyway. A book grant makes the count O(1) and a
        renewal one call.

        NOT A WIDENING OF AUTHORITY, and this is the whole security argument: the chain ACL is
        BOOK-GRANULAR — a principal reads a book or does not — and `authorize_batch` already hands the
        caller that same authority, `MAX_BATCH` objects at a time, on the same gate. This returns the
        authority the caller already had in one token instead of thousands. It grants READ only and
        confers NO LIST: a capability is inert without a kuri, and readers learn their kuris by walking
        the tree, so nothing here lets a holder enumerate a book that could not already be enumerated.

        The signature binds `reqauth.book_scope(token.book)`, so a token signed to read one object cannot
        be replayed here for the whole book, and a grant token for one book cannot be replayed for
        another. `redirect_url` is omitted deliberately: a signed URL is per-object by construction, so
        there is nothing book-scoped to hand back.

        THE CONSUMER IS NOT DEPLOYED YET. A book-scoped capability is only useful once the media server
        understands the sentinel — it verifies capabilities OFFLINE, and today's image hands `*` to
        `Kuri::parse` and answers 500. That is a separate change (the Rust half) and a separate deploy;
        until it ships, this route mints a token nothing can spend."""
        if self._chain_verify is None:
            return None                                  # R3 not wired (no chain-key verifier)
        from content import reqauth                       # lazy: content is a sibling service

        if self._scoped_gate(token, delegation, expect_scope=reqauth.book_scope(token.book),
                             actant_only=False) is None:
            return None
        return Grant(kuri=capability_mod.BOOK_SCOPE,
                     capability=self._minter.mint_book(token.book, ttl_seconds=self._ttl),
                     expires_at=int(self._clock()) + int(self._ttl),
                     redirect_url=None)

    def authorize_write_prefix(self, token: Any, delegation: Any) -> "Optional[Grant]":
        """**R3 WRITE PREFIX** — ONE capability to WRITE any object into `token.book`, or `None`.

        The write twin of `authorize_prefix`, on the WRITE gate: the proven address must be an ACTANT of the
        book (never the listener set) — exactly what `authorize_write_batch` proves before signing N PUT
        URLs. What it hands back differs, and that is the point: one HMAC token (`verb=WRITE`) instead of one
        IAM-signed URL per object, which cost ~5 s for a twenty-object commit. The media server's accept
        route spends it, and derives every object's kuri from its bytes — so the holder can only ever put an
        object at its OWN content address, which a signed URL (any bytes under the name it signs) never
        guaranteed. No list, no delete, no overwrite.

        The signature binds `reqauth.book_write_scope(token.book)`, a request kind of its own: a token signed
        for the read-prefix route cannot be replayed here, and a grant token for one book cannot be replayed
        for another."""
        if self._chain_verify is None:
            return None
        from content import reqauth                       # lazy: content is a sibling service

        if self._scoped_gate(token, delegation, expect_scope=reqauth.book_write_scope(token.book),
                             actant_only=True) is None:
            return None
        return Grant(kuri=capability_mod.BOOK_SCOPE,
                     capability=self._minter.mint_book(token.book, ttl_seconds=self._ttl,
                                                       verb=capability_mod.WRITE),
                     expires_at=int(self._clock()) + int(self._ttl),
                     redirect_url=None)

    def authorize_write_batch(self, token: Any, delegation: Any, kuris) -> "Optional[list]":
        """**R3 WRITE BATCH** — `authorize_write_request` for a SET of kuris, with the gate run ONCE.

        The write twin of `authorize_batch`, and the same argument: the device signature, the chain-key
        delegation and the on-chain ACTANT check are per-BOOK facts; only the signed PUT URL is per-kuri.
        Charging the whole gate per object is what made a 321-file push cost 321 full verifications — the
        write half of the cost `/authorize-batch` already removed from reads.

        The gate is NOT relaxed: writes still require the proven address to be an ACTANT (never the listener
        set), and the signed token still binds the exact deduped set via `reqauth.batch_scope`. Returns one
        `Grant` per DISTINCT requested kuri (its `redirect_url` is the signed PUT URL) in first-seen order,
        or `None`. Requires a `write_url_minter` — without a private cloud bucket there is nothing durable
        to PUT to."""
        if self._write_url_minter is None:
            return None                                  # no cloud bucket to PUT into
        requested = self._batch_gate(token, delegation, kuris, actant_only=True)
        if requested is None:
            return None
        expires_at = int(self._clock()) + int(self._ttl)
        grants = [Grant(kuri=k, capability="", expires_at=expires_at,
                        redirect_url=self._write_url_minter(token.book, k))
                  for k in requested]
        # A grant with no URL is not a grant. The per-object route already refuses one (`ok` demands a
        # `redirect_url`); a batch that returned some must-not-be-used entries would push the decision onto
        # a client that has no way to tell "not minted" from "mint me later".
        return None if any(not g.redirect_url for g in grants) else grants

    def presence_batch(self, token: Any, delegation: Any, kuris) -> "Optional[list]":
        """**THE NEGOTIATION** — "which of these kuris do you already hold?", answered in ONE call.

        This is the half of a push that dominates everything else. `GatewayBackend.exists` has no HEAD route,
        so it probes by GETting the whole object: a push to a destination that already holds most of the
        closure DOWNLOADS THE ENTIRE BOOK in order to discover it need not send it. Git does one negotiation
        and then one transfer; this is mnem's negotiation.

        Gated on READ admission (ACTANT ∪ LISTENER) through the same one-per-book gate as every other batch —
        set membership over content-addressed names reveals nothing a reader could not already probe for one
        at a time, and a pusher is an actant, so an actant passes. Returns the subset of the REQUESTED kuris
        the store holds, filtered to exactly what was asked for (an answer naming a kuri nobody requested is
        dropped, exactly as the read batch filters its grants), or `None` on refusal / no probe wired.

        An UNANSWERABLE probe is `None`, never an empty list: "I hold none of these" and "I cannot tell you"
        must not be the same answer to a pusher, or an unavailable negotiation reads as "re-upload the
        world"."""
        if self._presence_probe is None:
            return None
        requested = self._batch_gate(token, delegation, kuris, actant_only=False)
        if requested is None:
            return None
        held = set(self._presence_probe(token.book, list(requested)) or ())
        return [k for k in requested if k in held]       # only what was ASKED for, in first-seen order

    def authorize_list(self, token: Any, delegation: Any) -> bool:
        """**R3 folder-listing gate.** Verify a SIGNED list request exactly as `authorize_request` does
        (device sig + chain-key delegation + the book's READ ACL: ACTANT ∪ LISTENER) but mint NOTHING —
        a listing returns folder structure, not a kuri capability. The signed `token` binds the request
        to the book (its `kuri` field carries the folder scope, device-signed for freshness/anti-replay).
        Returns True iff the proven address may read the book; False on any bad signature / delegation /
        freshness / not-a-reader / unwired R3 / unknown book (no leak of why)."""
        if self._chain_verify is None:
            return False
        channel_id = self._channel_of(token.book)
        if channel_id is None:
            return False
        from content import reqauth                       # lazy: content is a sibling service

        def _can_read(_book: str, address: str) -> bool:   # ACTANT ∪ LISTENER (an actant can read too)
            return self._can_read(channel_id, address)
        try:
            reqauth.authorize_read(token, delegation, chain_verify=self._chain_verify,
                                   is_listener=_can_read, now=int(self._clock()))
        except reqauth.AuthError:
            return False
        return True

    def authorize_write_request(self, token: Any, delegation: Any) -> Optional[Grant]:
        """**R3 WRITE — the durable-push mirror of `authorize_request`.** Authorize a SIGNED write for
        `(book, kuri)` and mint a signed PUT URL into the private content bucket, so a remote ACTANT can push
        sealed bytes straight into the authoritative store (closing the gap where an HTTP push only reached
        the thin gateway's ephemeral disk). Signature-gated end-to-end (device sig + chain-key delegation),
        and the proven address must be an ACTANT of the book's channel (WRITES gate on actants, not the
        listener set). Content-addressing bounds the PUT to exactly the kuri's bytes. Returns a `Grant` whose
        `redirect_url` carries the signed PUT URL, or `None`. Requires a `write_url_minter` (a private cloud
        bucket); without one (local/dev) there is nothing durable to PUT to → `None`."""
        if self._chain_verify is None or self._write_url_minter is None:
            return None                                  # R3 not wired, or no cloud bucket to PUT into
        channel_id = self._channel_of(token.book)
        if channel_id is None:
            return None
        from content import reqauth                       # lazy: content is a sibling service

        def _is_actant(_book: str, address: str) -> bool:   # WRITES gate on the ACTANT set only
            addrs = self._listener_addresses(address)
            _actants = getattr(self._mnembook, "channel_actants", None)
            actants = set(_actants(channel_id) or []) if _actants else set()
            return any(a in actants for a in addrs)
        try:
            reqauth.authorize_write(token, delegation, chain_verify=self._chain_verify,
                                    is_actant=_is_actant, now=int(self._clock()))
        except reqauth.AuthError:
            return None                                  # bad signature / delegation / freshness / not an actant
        put_url = self._write_url_minter(token.book, token.kuri)
        return Grant(kuri=token.kuri, capability="", redirect_url=put_url)
