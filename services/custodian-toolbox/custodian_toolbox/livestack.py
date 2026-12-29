"""`LiveStack` + `build_live_stack` — the live archivist Stack a CALLER puts on `ToolContext.stack`.

Book-writing tools (join_accept, and soon create_book / join_project) reach `ctx.stack` for the
custodian book ops: `provision_book`, `key_for`, `file_yobj`, `anchor`, the best-effort index
`push_projection`, the keyless `verify_projection`, `file_operator_seat` (ch1), and
`commission_held_domain` (ch1 inventory). `LiveStack` adapts the archivist `bootstrap.stack.Stack`
(+ an index pusher) to exactly that surface.

`build_live_stack` assembles a `LiveStack` over a real chain — archivist deps ONLY
(`bootstrap`/`content`/`mnembook`/`substrateinterface`), lazy-imported. The SIGNER is passed in: the
CALLER resolves the mnemonic (env vs Secret Manager via its own `mnem_contracts.resolve_secret`) and
hands the built keypair here. That is the dependency wall — this library never resolves a secret, so
it never imports `mnem_contracts` / Secret Manager. (Relocated from the mnem-cloud toolbox's
`onboarding._LiveStack` + the stack half of its `live_ctx`; the `resolve_secret`/`Keypair.create`
half moved to the caller — see docs/unified-custodian-toolbox-build-plan.md.)
"""
from __future__ import annotations

import logging
from typing import Any, Optional

_LOG = logging.getLogger("mnem.custodian_toolbox.livestack")

# per-read cap on the keyless projection-verify HTTP read, so a HUNG index can't stretch a caller's
# lock hold (the mnem-cloud wrapper serializes tool runs under one lock).
_PROJECTION_VERIFY_TIMEOUT = 5.0


class LiveStack:
    """Adapter over the archivist `bootstrap.stack.Stack` (+ index pusher) exposing exactly the surface
    the book-writing tools call. Built by `build_live_stack`; never imported at module load by the tools.
    The content-key seal is the tool's own (onboarding step 4), not a step here."""

    def __init__(self, stack: Any, signer: Any, index_pusher: Any = None, index_url: str = "") -> None:
        self._stack = stack
        self._signer = signer
        # the RemoteIndexRepository (master-index push face) or None for a single-node deployment; the
        # best-effort post-anchor projection push goes THROUGH this.
        self._index_pusher = index_pusher
        # the master index origin — for the KEYLESS, un-gated read that verifies the projection landed.
        self._index_url = index_url

    @property
    def raw(self) -> Any:
        """The underlying archivist `bootstrap.stack.Stack`. Tools that need the FULL Stack API rather
        than this adapter's narrow surface — e.g. `join_project`, which drives
        `bootstrap.join_flow.join_project` (it reads `stack.inventory` / `conversation_book` /
        `grant_on_book` / `list_projects`) — reach it via `ctx.stack.raw`. `getattr(ctx.stack, "raw",
        ctx.stack)` lets a caller inject a bare Stack directly on `ctx.stack` too."""
        return self._stack

    def provision_book(self, configurator: str, *, signer: Any, committed_at: str,
                       writers: Any, readers: Any, purpose: str,
                       namespace_channel: Optional[int] = None,
                       role: Optional[str] = None, namespace: Optional[str] = None,
                       ledger: Any = None) -> tuple[int, str, bytes]:
        # NS2a: the namespace a new book is placed under rides through to `Stack.provision_book` — forwarded
        # only when given, so a stack that predates it is called exactly as before. NS6: so does a system
        # book's `namespace` path (+ the `ledger` it resolves through); read the outcome with `placement_of`.
        ns_kw: dict = ({"namespace_channel": namespace_channel, "role": role}
                       if namespace_channel is not None else {})
        if namespace is not None:
            ns_kw.update(namespace=namespace, ledger=ledger)
        return self._stack.provision_book(configurator, signer=signer, committed_at=committed_at,
                                          writers=writers, readers=readers, purpose=purpose, **ns_kw)

    def placement_of(self, book_uuid: str) -> Optional[dict]:
        """Where `provision_book(namespace=…)` put `book_uuid` (NS6: placed / pending), or None."""
        fn = getattr(self._stack, "placement_of", None)
        return fn(book_uuid) if fn is not None else None

    def key_for(self, book_uuid: str) -> bytes:
        return self._stack.key_for(book_uuid)

    def find_book_key(self, book_uuid: str) -> Optional[bytes]:
        """The book's key, also when another process made it since this one started (`Stack.find_book_key`)."""
        fn = getattr(self._stack, "find_book_key", None)
        return fn(book_uuid) if fn is not None else self._stack.key_for(book_uuid)

    def finish_book_key(self, book_uuid: str, channel_id: int) -> bytes:
        """The key of a book whose making stopped somewhere (`Stack.finish_book_key`)."""
        fn = getattr(self._stack, "finish_book_key", None)
        return fn(book_uuid, channel_id) if fn is not None else self._stack.key_for(book_uuid)

    def file_yobj(self, book_uuid: str, channel_id: int, key: Any, yobj: dict, path: str, *,
                  signer: Any, ytype: str, public: bool = False) -> str:
        bk = self._stack.conversation_book(book_uuid, channel_id, key=key)
        return bk.file_record(yobj, path, signer=signer, ytype=ytype, public=public)

    def define_type(self, book_uuid: str, channel_id: int, key: Any, type_doc: dict, *,
                    signer: Any) -> Optional[dict]:
        """Register-or-upgrade a book-local yType at `/.ytypes/<name>.ytype` (`Databook.define_type`); batch it
        with the record write and anchor once."""
        bk = self._stack.conversation_book(book_uuid, channel_id, key=key)
        return bk.define_type(type_doc, signer=signer)

    def anchor(self, book_uuid: str, channel_id: int, key: Any, *, signer: Any,
               committed_at: str) -> Optional[dict]:
        bk = self._stack.conversation_book(book_uuid, channel_id, key=key)
        commit = bk.anchor(signer=signer, committed_at=committed_at)
        if not commit:
            return None
        receipt = getattr(self._stack.mnembook, "last_receipt", None)
        return {"call": "anchor", "tx_hash": getattr(receipt, "extrinsic_hash", "") or "",
                "block": getattr(receipt, "block_number", None), "skipped": False}

    def push_projection(self, book_uuid: str, channel_id: int, key: Any) -> None:
        """Compute the book's path→kuri projection from its anchored root and PUSH it to the master index —
        a BEST-EFFORT immediacy push. RAISES on a rejected/failed push (e.g. the index's `is_actant(custodian)`
        is briefly false right after anchor → a 403); the seat does NOT chase it (the keyless cascade + the
        verify are the real path). No-op when the deployment has no shared/master index (the local Tee already
        holds the only projection) or the book has no content root yet. Mirrors
        `ops/sync-index-projection.py compute → push`."""
        from content.index_refresh import projection_rows, row_fact_kwargs  # noqa: PLC0415 — lazy

        if self._index_pusher is None:
            return
        root = self._stack.mnembook.channel_custodian_metadata(channel_id)
        if not root:
            return
        book = self._stack.conversation_book(book_uuid, channel_id, key=key)
        book._tree.load(root)                        # also refreshes the LOCAL projection (write-through)
        # `index_refresh.full_projection_entries` — the SAME walk the anchor-side refresh uses, so this
        # push and the watcher's refresh cannot write two different projections of one book. The old
        # `dict(book._tree.walk())` was three disagreements at once: it descended into GRAFTED subtrees and
        # pushed the mounted book's ORIGIN paths as this book's, it yielded leaves only (so `/` and every
        # folder was missing), and it carried no ytype/size — which a wholesale `put_book` then BLANKS.
        # IX1b: the push also carries the type ancestry and the stamp of the commit that landed `root`
        # (resolved from the channel's commit head) — it usually reaches the master BEFORE the adopt,
        # which then answers `current`, so a push without them would leave its rows unstamped for good.
        # IT IS NOT WHAT STAMPS THE ROWS, though (gate round 3): this is a WHOLESALE `put_book`, and
        # `row_facts` on a wholesale write never fills — a same-kuri row keeps whatever stamps it has,
        # including none. The write-through's rows were stamped by `TreeBook.record_commit` →
        # `stamp_rows` (through the tee, on the local index AND the master) when the commit landed; this
        # push carries the stamp for the rows it is the FIRST to write (a master that had no projection
        # yet), and the ancestry for every row.
        try:
            head = self._stack.mnembook.channel_commit_head(channel_id)
        except Exception:  # noqa: BLE001 — a stamp is a projection aid; push without one
            head = None
        rows = projection_rows(book._tree.store, root, head_commit_kuri=head)
        if rows["commit"] is None:
            # NEVER a wholesale push without the commit that landed `root` (gate round 4): on the master,
            # `row_facts` gives a re-filed row `changed_*` = unknown when the write carries no commit, the
            # push sets the master's root, and the adopt that follows answers `current` — so those rows
            # would stay unstamped for good. The load above reached the LOCAL index only; the master
            # gets this root from its own adopt/watcher lane, stamped from the chain.
            _LOG.warning("projection push for %s skipped: the commit that landed %s could not be resolved "
                         "from the channel head (%r); the master's adopt projects it", book_uuid, root, head)
            return
        self._index_pusher.put_book(book_uuid, root_kuri=root, paths=rows["upserts"], ytypes=rows["ytypes"],
                                    sizes=rows["sizes"],
                                    **row_fact_kwargs(self._index_pusher, rows["ancestry"], rows["commit"]))

    def verify_projection(self, book_uuid: str, channel_id: int, index_url: str) -> bool:
        """KEYLESS, UN-GATED confirmation that `index_url` (the index the JOINER reads) holds the book's
        path→kuri at the anchored root — i.e. the joiner can actually READ it — regardless of which mechanism
        landed it (the best-effort push or the keyless projection-event cascade). Reads
        `GET {index_url}/books/{book}/root_kuri` (non-secret, no ACL gate) and compares to the chain's current
        custodian-metadata root (a Merkle root over the whole tree, so an equal root ⟹ the leaves are present).
        True iff they match. NEVER raises — the chain read AND the http read are both guarded; any
        transient/unreachable/absent case is just "not yet landed" (False)."""
        if not index_url:
            return False
        import json  # noqa: PLC0415 — stdlib, lazy to keep the module import-light
        import urllib.request  # noqa: PLC0415
        try:
            root = self._stack.mnembook.channel_custodian_metadata(channel_id)  # chain read — also guarded
            if not root:
                return False
            url = f"{index_url.rstrip('/')}/books/{book_uuid}/root_kuri"
            with urllib.request.urlopen(url, timeout=_PROJECTION_VERIFY_TIMEOUT) as resp:  # noqa: S310 — our index
                got = json.load(resp).get("root_kuri")
        except Exception:  # noqa: BLE001 — chain blip / unreachable / 404 / parse error → not yet landed
            return False
        return bool(got) and got == root

    def file_operator_seat(self, book_uuid: str, channel_id: int, seat_yobj: dict, *,
                           signer: Any, committed_at: str, only: Optional[tuple] = None) -> str:
        """File an `operator_seat` member record into the custodian's ch1 principal book (PART 2). Opens ch1
        with the CUSTODIAN's own key (`key_for`), ensures the book-local `operator_seat` type is defined,
        and files the record (re-seating the same address supersedes the same leaf). Returns the leaf kuri."""
        bk = self._stack.conversation_book(book_uuid, channel_id, key=self._stack.key_for(book_uuid))
        # Pinned to the root it read: ch1 has other writers, and a seat must neither undo theirs nor be undone unseen. The
        # type leaf rides in the same anchor.
        kuri, _path = bk.file_operator_seat_pinned(seat_yobj, signer=signer, committed_at=committed_at, only=only)
        return kuri

    def commission_held_domain(self, book_uuid: str, channel_id: int, *, apex: str, signer: Any,
                               committed_at: str, zone_id: Optional[str] = None,
                               credentials: Optional[dict] = None,
                               dns_provider: str = "cloudflare",
                               offered_to_operators: Optional[bool] = None) -> dict:
        """Record an approved apex as a `held_domain` ACTIVE in the custodian's ch1 inventory book
        (verify-then-file is one atomic op). Opens ch1 with the CUSTODIAN's own key and delegates to the
        runtime-available `physical.commission.commission_held_domain`. `verify=None` because the Cloudflare
        zone-control proof already ran synchronously at the gateway (custodian-console P1) — the write-half
        only files the durable fact. `credentials` is a custody POINTER (the tenant Secret-Manager NAME),
        never the token value. Heavy import is lazy (this module must import without `physical`).

        `offered_to_operators` is TRI-STATE and is forwarded verbatim, `None` included: `build_held_domain`
        reads `None` as THIS CALLER STATES NOTHING and leaves the property off the yObj entirely, which is
        what leaves `carry_forward_offer` (it keys off the property's PRESENCE) something to carry at file
        time. Defaulting it to `False` here instead would make every `zone_id` refresh a silent withdrawal
        of a live offer."""
        from physical.commission import commission_held_domain  # noqa: PLC0415 — runtime dep, lazy

        bk = self._stack.conversation_book(book_uuid, channel_id, key=self._stack.key_for(book_uuid))
        return commission_held_domain(bk, apex=apex, signer=signer, committed_at=committed_at,
                                      verify=None, dns_provider=dns_provider, zone_id=zone_id,
                                      credentials=credentials,
                                      offered_to_operators=offered_to_operators)


def build_live_stack(*, rpc: str, cloud_store_ref: str = "", keyring_path: str = "",
                     keyring_paths: tuple = (), index_url: str = "", signer: Any,
                     escrow: Any = "from_signer", pq_seed: Any = None,
                     pq_native_since: Optional[str] = None) -> LiveStack:
    """Build the LIVE `LiveStack` a caller places on `ToolContext.stack` — the only place
    substrate/mnembook/bootstrap is touched for the book arm. The SIGNER is passed in (the caller
    resolved the mnemonic — this library never touches Secret Manager / `mnem_contracts`). Mirrors the
    stack half of the mnem-cloud toolbox's `onboarding.live_ctx`; the CloudChain for the chain arm is
    built separately by `connect_chain` (both take the same injected signer).

    KEY CUSTODY: `keyring_path` is the read source (a mount is fine); `keyring_paths` are the WRITABLE
    destinations `stack.mint_book_key` AUTO-PERSISTS every minted key to (0600 + verify), so a minted
    book/principal key can never be "minted but never saved" — the mummai ch5-8 / mnembyte ch13 lost-key
    class. Leave it empty ONLY if the caller persists after each mint itself. Two supported shapes:
      • FILE/VM caller: pass ≥1 writable keyring path here — but each MUST have a locatable name (e.g.
        `<deployment>-book-keyring.json`, NOT a generic `keyring.json`), or `build_stack`'s
        `require_locatable_name` gate raises before any mint.
      • CLOUD caller (the mnem-cloud mnem-toolbox wrapper): leave this empty and persist out of band — the
        wrapper reads the IN-MEMORY keyring after a minting tool and pushes it as a new keyring SECRET
        version (the mount is read-only, so a file path here can't be durable anyway). The library stays
        secrets-free either way (it never touches Secret Manager). Such a wrapper sets `stack.raw.keyring_saver`
        (`(book_uuid) -> None`, raising when the key is not kept): then a new key is saved before anything uses it or
        anybody is given it. Without one, only the escrow copy is certain when a tool delivers a key.

    KEYRING ESCROW (K2, docs/k2-keyring-escrow-build-plan.md): by default every key this hand mints is
    ALSO sealed under the custodian principal book's own key and filed there on chain
    (`content.custodian_escrow.custodian_escrow_config`: the signer is the custodian, built from its recovery
    words). For a custodian BORN post-quantum native (`pq_native_since`, its marker's instant) the home grant goes
    v2 to its separate PQ seed (`pq_seed`, its 24 PQ words or mini secret; `EscrowConfig.from_pq_seed`), and a
    born-native custodian without its PQ seed is REFUSED here, never given an account-seed config. When the caller
    passes neither, both are read from the environment (`content.custodian_escrow.custodian_pq_from_env`:
    MNEM_OPERATOR_PQ_NATIVE_SINCE, MNEM_OPERATOR_PQ_WORDS[_FILE]), as ops/app.py and the autoapprover read them. Any other
    custodian keeps `EscrowConfig.from_signer(signer)` [transition: PQ4] (build plan N2). The caller resolves both
    (this library never touches Secret Manager). Pass an explicit `EscrowConfig`, or `escrow=False` to opt out by
    name. A signer with no mnemonic mini secret leaves escrow UNCONFIGURED, so a read-only tool still runs and any
    per-book mint is REFUSED (never silently minted off chain)."""
    # NOT a bare SubstrateInterface: substrate-interface holds a long-lived ws with no auto-reconnect, so
    # in a warm Cloud Run instance ONE idle-dropped socket wedged every later chain read with
    # BrokenPipeError — permanently, because each failed retry kept the instance warm enough to never
    # recycle (mnembyte join_project, 2026-08-07). `dial_substrate` is `connect()`'s own dial: reconnect +
    # single retry on the idempotent reads, writes never auto-retried.
    from mnembook.client import dial_substrate  # noqa: PLC0415 — live-only

    from bootstrap.plan import default_config  # noqa: PLC0415
    from bootstrap.stack import build_stack  # noqa: PLC0415
    from content.index_sync import pusher_from_env  # noqa: PLC0415
    from content.keyring import KeyRing  # noqa: PLC0415

    if not rpc:
        raise RuntimeError("build_live_stack: no chain RPC")
    if signer is None:
        raise RuntimeError("build_live_stack: no signer (the caller resolves the mnemonic + builds it)")
    if escrow == "from_signer":
        from content.custodian_escrow import custodian_escrow_config, custodian_pq_from_env  # noqa: PLC0415
        if pq_seed is None and pq_native_since is None:
            # the same wiring ops/app.py and the autoapprover read (MNEM_OPERATOR_PQ_NATIVE_SINCE +
            # MNEM_OPERATOR_PQ_WORDS[_FILE]): a born-native custodian whose caller passed nothing must still get its
            # PQ-seed config, never a v1 home grant on an empty leaf
            pq_seed, pq_native_since = custodian_pq_from_env()
        if pq_native_since:
            # born post-quantum native: the PQ-seed config or a refusal, never the account-seed fallback below
            escrow = custodian_escrow_config(signer, pq_seed=pq_seed, pq_native_since=pq_native_since)
        else:
            try:
                escrow = custodian_escrow_config(signer)
            except ValueError:
                # A signer not built from recovery words (a dev URI) cannot anchor a words-recoverable escrow. Leave
                # escrow UNCONFIGURED rather than refusing here: a tool that never mints still works, and any mint on
                # a per-book ring refuses at `require_escrow` with the reason (K2 D3).
                escrow = None
    index_pusher = pusher_from_env(chain_sign=lambda m: signer.sign(m).hex(), address=signer.ss58_address)
    if index_pusher is not None:
        # SR6a: every index write the stack's tee and `push_projection` make is one trace event (seat_trace.py)
        from .seat_trace import CountingIndexPusher  # noqa: PLC0415
        index_pusher = CountingIndexPusher(index_pusher)
    # BYO/imported chains do NOT use the founded-tenant literal inventory book ("inventory", channel None):
    # their inventory (book_registration ledger) is a real book on a real channel — for mnem.com tenants,
    # ch1. `default_config("cloud")` defaults to the founded literal; an imported tenant sets
    # MNEM_INVENTORY_BOOK_UUID (+ MNEM_INVENTORY_CHANNEL) so build_stack keys + addresses the RIGHT book.
    # A plain-string coordinate, not a secret — reading it here keeps the library Secret-Manager-free.
    import os  # noqa: PLC0415
    inv_overrides: dict = {}
    if os.environ.get("MNEM_INVENTORY_BOOK_UUID"):
        inv_overrides["inventory_book_uuid"] = os.environ["MNEM_INVENTORY_BOOK_UUID"]
    if os.environ.get("MNEM_INVENTORY_CHANNEL"):
        inv_overrides["inventory_channel_id"] = int(os.environ["MNEM_INVENTORY_CHANNEL"])
    stack = build_stack(
        default_config("cloud", chain_url=rpc, cloud_store_ref=cloud_store_ref, **inv_overrides),
        chain_client=dial_substrate(rpc),
        keyring=KeyRing.load(keyring_path), keyring_paths=tuple(keyring_paths or ()),
        index_pusher=index_pusher, escrow=escrow)
    from .seat_trace import count_anchors  # noqa: PLC0415
    if keyring_path and keyring_path not in tuple(keyring_paths or ()):
        # The ring is a copy from this process's start; another copy of this hand may have saved keys since. A Cloud Run
        # secret mounted at `latest` answers each read of the file with the newest version.
        stack.keyring_source = lambda: KeyRing.load(keyring_path)
    if getattr(stack, "mnembook", None) is not None:
        count_anchors(stack.mnembook)       # SR6a: every anchor extrinsic, whichever Databook made it
    # hand LiveStack the pusher (best-effort immediacy push) AND the index origin (the keyless, un-gated
    # read that VERIFIES the projection actually landed — push OR the projection-event cascade).
    return LiveStack(stack, signer, index_pusher=index_pusher, index_url=index_url)
