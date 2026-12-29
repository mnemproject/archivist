"""A fake substrate client that faithfully models the Metarium pallet's CONCURRENCY semantics — the
commit-thread lock (`locked_by` + `AlreadyLocked`), the custodian-metadata compare-and-swap (`from_kuri`
must equal the channel's current custodian metadata), the per-channel arikuri set, the actant gate, and
the commit-thread head (`latest_commit_kuri`). Shared by the concurrency (Eval-3) and commit-chain
(Eval-4) evals so two contending writers behave like the real chain.

THREAD-SAFE: an RLock guards every extrinsic dispatch and storage read, modelling the pallet exactly —
each extrinsic is ONE atomic block-ordered state transition; interleaving happens only at extrinsic
boundaries (so two actants CAN interleave between separate add_arikuri calls and the CAS — the real
race — but never inside one transition). RLock (not Lock) because `sudo` and the force-release path
re-enter submit_extrinsic. This lets N OS threads drive the fake directly in race tests.
"""

import threading


class StorageFunctionNotFound(ValueError):
    """What substrate-interface raises for a storage the runtime does not have (a ValueError subclass)."""


def _account(signer):
    """The AccountId a value denotes — ONE home for the rule, so the sites that apply it cannot drift
    apart. Mirrors what `MnembookClient._submit` records as the signer.

    TWO THINGS IT DOES NOT DO, both deliberate and both sharp edges:

    - `_account(None)` is the string `"None"`, never `None`. So a caller normalising an OPTIONAL
      account slot must check for absence FIRST, or an unset slot becomes equal to a null signer.
    - It does NOT decode bytes: `_account(b"5Grw…")` is a repr, not an address. This file deliberately
      decodes bytes for `kuri` and `book_uuid` because the pallet spells those `BoundedVec<u8>`; an
      AccountId arriving as bytes would be corrupted here silently rather than refused. No caller does
      that today, and it is written down so the next one is not surprised.

    AND IT IS DELIBERATELY NOT APPLIED TO `query()` PARAMS. Writes normalise on both sides now; reads
    do not, so writing with a keypair and reading with the same keypair returns empty. That asymmetry
    looks like the bug this function exists to kill and is not: the read side is ADDRESS-ONLY IN
    REALITY — `principal_channel_of`, `channels_for_listener` and `is_listener` are all typed `str`,
    and substrate-interface cannot SCALE-encode a Keypair as an AccountId storage key. Normalising
    reads would make this double MORE PERMISSIVE THAN THE CHAIN, which is the defect class this whole
    file was fixed to remove. If anything is owed here it is a louder refusal, not a quieter one."""
    return getattr(signer, "ss58_address", None) or str(signer)


class _Receipt:
    def __init__(self, ok=True, error=None, events=None):
        self.is_success = ok
        self.error_message = error
        self.triggered_events = [type("E", (), {"value": e})() for e in (events or [])]
        self.extrinsic_hash = "0xfeed"
        self.block_number = 1


class _Val:
    def __init__(self, value):
        self.value = value


_DEFAULT_COMMIT_POLICY = {"granularity": "AdHoc", "authorized_committer": None, "max_anchor_lag": None}


class MetariumFake:
    def __init__(self):
        self._lock = threading.RLock()   # one atomic transition per extrinsic/read (see module docstring)
        self._cid = 0
        self.actants, self.arikuris = {}, {}
        self.listeners = {}            # channel id -> read-ACL (listener) set
        self.commit_policy = {}        # channel id -> {granularity, authorized_committer, max_anchor_lag}, set
                                       # by `channel_commit_policy_set` (call 35, custodian/configurator-gated);
                                       # absent = AdHoc, the pallet's default (metarium v6). Read back as
                                       # Channels[ch].commit_policy, the v6 struct's shape.
        self.functional_metadata = {}  # channel id -> the custodian-published config pointer (kuri)
        self.custodian = {}            # channel id -> the account that created it (signer of channel_added)
        self.configurator = {}         # channel id -> the channel's configurator (the channel_added param)
        self.locked_by, self.custodian_metadata, self.latest_commit = {}, {}, {}
        self.latest_commit_size = {}   # the thread's cumulative size counter (set on each commit)
        self.cas_history = {}          # channel id -> [(from_kuri, to_kuri, commit_kuri, signer), …] —
                                       # every SUCCESSFUL custodian-metadata CAS in block order (an oracle
                                       # for race tests: the TRUE thread, independent of the yObj links)
        self.inventory_channel = {}    # account -> its inventory channel id (PrincipalChannelOf, self-keyed)
        self.book_uuid_to_channel = {} # bookUUID -> channel id (BookUuidToChannel; bind-once)
        self.channel_book_uuid = {}    # channel id -> bookUUID (ChannelBookUuid; the reverse, bind-once)
        # NAMESPACES (runtime spec 108, calls 36-39). `namespaces=False` models a pre-108 chain: the storage
        # does not exist (a query raises) and the calls are refused as unknown.
        self.namespaces = True
        # NOT MODELLED (add them with the first feature that depends on them): ARCHIVED channels (the pallet
        # gives an archived ancestor no governance and refuses ParentArchived) and CUSTODIAN-SET membership
        # (the fake treats a channel's custodian as always in the set).
        self.namespace_channels = set()  # channels marked as namespaces (NamespaceChannels)
        self.channel_parent = {}         # child channel -> parent namespace (ChannelParent)
        self.sealed = set()              # ChannelSealed
        self.paused = set()              # channel_pause_toggled (configurator or, from 108, a governor)
        # THE SCRIBE SET, opt-in: None = not modelled (every account passes, as before); a set = the pallet's
        # gate on the NAMESPACE calls — a non-scribe signer is CallForbidden, a non-scribe configurator
        # InvalidNode. Opt-in so the long-standing suites that never seat scribes are unchanged.
        self.scribes = None
        # an unknown channel id reads as None from `Channels`, as the pallet's Option decodes it
        self.missing_channels_are_none = True

    def get_block_hash(self, block_id):
        return "0xGENESIS_FAKE"   # a stable stub genesis hash (chain identity never changes)

    def compose_call(self, module, fn, params):
        return {"fn": fn, "params": dict(params)}

    def create_signed_extrinsic(self, call, keypair):
        # THE SIGNER IS AN ACCOUNT, NOT AN OBJECT. The pallet keys every ACL check on the AccountId the
        # extrinsic is signed by, and so does the real client (`getattr(signer, "ss58_address", None) or
        # str(signer)` — mnembook/client.py). Storing the Keypair itself made this double disagree with
        # both in the one dimension it is asked about: `signer not in self.actants[cid]` compared a
        # Keypair against a set of addresses, so EVERY REAL KEYPAIR WAS FORBIDDEN ON EVERY CHANNEL, and
        # a suite could only ever sign with a bare string. That made the double unable to express two
        # different people writing to one book — which is the exact question an app's multi-writer
        # path exists to answer, and it would have been answered "no such thing" forever.
        # `str(...)` for the fallback, matching the client EXACTLY rather than approximately: `or keypair`
        # would hand the object back for any signer whose `ss58_address` is absent or falsy, silently
        # re-arming this very bug for that signer. It also turns a `None` signer into `"None"`, which
        # closes a gap where an UNSIGNED extrinsic passed the custodian/configurator gate (both sides
        # `None`) — unreachable from `MnembookClient._submit`, which raises on a null signer, but a
        # double should not be the one place it is reachable.
        # Tests that sign with a plain string are unaffected: a str has no `ss58_address`.
        return {"call": call, "by": _account(keypair)}

    def submit_extrinsic(self, ext, wait_for_inclusion=True):
        with self._lock:                                   # one atomic block-ordered transition
            return self._dispatch(ext, wait_for_inclusion)

    def _granularity(self, cid) -> str:
        return (self.commit_policy.get(cid) or _DEFAULT_COMMIT_POLICY)["granularity"]

    # ---- namespace rules, as runtime 108's pallet states them (Metarium #19, lib.rs) ----
    _NS_DEPTH = 8

    def _ancestors(self, cid):
        out, cur = [], cid
        while len(out) < self._NS_DEPTH and cur in self.channel_parent:
            cur = self.channel_parent[cur]
            out.append(cur)
        return out

    def _governing(self, who, cid):
        # an actant of an ancestor namespace governs (archived is not modelled)
        return [a for a in self._ancestors(cid) if who in self.actants.get(a, set())]

    def _chain_custodian(self, who, cid):
        return self.custodian.get(cid) == who          # custodian-set membership is not modelled

    def _may_place_under(self, who, ns):
        return (who in (self.custodian.get(ns), self.configurator.get(ns))
                or who in self.actants.get(ns, set()) or bool(self._governing(who, ns)))

    def _valid_parent(self, cid, parent):
        if parent not in self.actants:
            return "ChannelNotFound"
        if parent == cid:
            return "NamespaceCycle"
        if parent not in self.namespace_channels:
            return "ParentNotANamespace"
        walk = self._ancestors(parent)
        if cid in walk:
            return "NamespaceCycle"
        if len(walk) >= self._NS_DEPTH:
            return "NamespaceTooDeep"
        return None

    def _write_parent(self, cid, parent):
        if parent is None:
            self.channel_parent.pop(cid, None)
        else:
            self.channel_parent[cid] = parent

    def _child_count(self, ns):
        return sum(1 for p in self.channel_parent.values() if p == ns)

    def _is_scribe(self, who):
        return self.scribes is None or who in self.scribes

    def get_metadata_storage_function(self, module, name):
        # substrate-interface's metadata lookup: None when the runtime has no such storage (pre-108 namespaces)
        if name in ("NamespaceChannels", "ChannelParent", "NamespaceChildCount", "ChannelSealed") and not self.namespaces:
            return None
        return {"module": module, "storage": name}

    def _namespace_call(self, fn, p, signer):
        if not self.namespaces:
            return _Receipt(False, "CallNotFound")
        if not self._is_scribe(signer):
            return _Receipt(False, "CallForbidden")
        if fn == "channel_added_under":
            parent = p["parent"]
            _cfg = p.get("configurator")
            if _cfg is None or not self._is_scribe(_account(_cfg)):
                return _Receipt(False, "InvalidNode")
            why = self._valid_parent(0, parent)
            if why:
                return _Receipt(False, why)
            if not self._may_place_under(signer, parent):
                return _Receipt(False, "CallForbidden")
            self._cid += 1
            cid = self._cid
            self.actants[cid], self.arikuris[cid], self.locked_by[cid] = set(), set(), None
            self.custodian[cid] = self.custodian.get(parent)   # custodian AND maker: the parent's custodian
            self.configurator[cid] = _account(_cfg)
            self._write_parent(cid, parent)
            return _Receipt(events=[{"event_id": "ChannelCreated", "attributes": [cid]},
                                    {"event_id": "ChannelParentSet", "attributes": [cid, parent]}])
        cid = p.get("channel_id")
        if cid not in self.actants:
            return _Receipt(False, "ChannelNotFound")
        custodian = self._chain_custodian(signer, cid)
        governs = self._governing(signer, cid)
        if fn == "channel_namespace_marked":
            if not (custodian or governs):
                return _Receipt(False, "CallForbidden")
            want = bool(p["is_namespace"])
            if (cid in self.namespace_channels) == want:
                return _Receipt(False, "NamespaceStateUnchanged")
            if not want:
                if self._child_count(cid):
                    return _Receipt(False, "NamespaceHasChildren")
                self.namespace_channels.discard(cid)
            else:
                self.namespace_channels.add(cid)
            return _Receipt(events=[{"event_id": "ChannelNamespaceMarked", "attributes": [cid, want]}])
        if fn == "channel_sealed_set":
            if not (custodian or governs):
                return _Receipt(False, "CallForbidden")
            want = bool(p["sealed"])
            if (cid in self.sealed) == want:
                return _Receipt(False, "NamespaceStateUnchanged")
            (self.sealed.add if want else self.sealed.discard)(cid)
            return _Receipt(events=[{"event_id": "ChannelSealedSet", "attributes": [cid, want]}])
        if fn == "channel_parent_set":
            parent = p.get("parent")
            if not (custodian or governs):
                return _Receipt(False, "CallForbidden")
            if self.channel_parent.get(cid) == parent:
                return _Receipt(False, "NamespaceStateUnchanged")
            if self._child_count(cid):
                return _Receipt(False, "NamespaceHasChildren")
            if parent is None:
                if not custodian:
                    return _Receipt(False, "CallForbidden")
            else:
                why = self._valid_parent(cid, parent)
                if why:
                    return _Receipt(False, why)
                if not self._may_place_under(signer, parent):
                    return _Receipt(False, "CallForbidden")
                if not custodian:
                    within = self._ancestors(parent) + [parent]
                    if not any(g in within for g in governs):
                        return _Receipt(False, "CallForbidden")
            self._write_parent(cid, parent)
            return _Receipt(events=[{"event_id": "ChannelParentSet", "attributes": [cid, parent]}])
        raise NotImplementedError(fn)

    def _dispatch(self, ext, wait_for_inclusion=True):
        # NORMALISED HERE TOO, not only in `create_signed_extrinsic`: a hand-built extrinsic dict —
        # `RelayOverFake.post` builds one, and so does any test reaching past the client — never passes
        # through that constructor, so applying the rule in one place leaves the other free to drift
        # back to comparing an object. One rule, both doors.
        fn, p = ext["call"]["fn"], ext["call"]["params"]
        signer = _account(ext["by"])
        if fn == "sudo":                                   # Sudo.sudo(inner) — Root power; dispatch the inner call
            return self.submit_extrinsic({"call": p["call"], "by": signer}, wait_for_inclusion)
        cid = p.get("channel_id")
        if fn == "force_release_channel_custodian_metadata_commit_thread_lock":
            if cid not in self.actants:
                return _Receipt(False, "ChannelNotFound")
            self.locked_by[cid] = None                     # Root unconditionally frees a stuck lock
            return _Receipt()
        if fn in ("channel_added_under", "channel_namespace_marked", "channel_sealed_set", "channel_parent_set"):
            return self._namespace_call(fn, p, signer)
        if fn == "channel_added":
            self._cid += 1
            self.actants[self._cid], self.arikuris[self._cid], self.locked_by[self._cid] = set(), set(), None
            self.custodian[self._cid] = signer           # channel_added is signed BY the custodian
            # THE THIRD DOOR, and the one the first two passes missed. `configurator` is an
            # AccountId like `actant_node` and `listener`, and it is MORE exposed than either:
            # `stack.py` and `app_setup.py` pass it straight through from a caller and `ops/app.py`
            # passes `args.custodian`. Left raw, a key object stored here made the named configurator
            # unable to publish policy — under its own object OR its correct address string — which is
            # the original bug verbatim, in the one slot the fix for it left out.
            #
            # CONDITIONAL, and that is not tidiness: `_account(None)` is the STRING "None", so
            # normalising unconditionally would make an ABSENT configurator equal a NULL SIGNER and
            # re-open exactly the hole `test_A_NULL_SIGNER_...` pins. Absent stays absent.
            _cfg = p.get("configurator")
            self.configurator[self._cid] = _account(_cfg) if _cfg is not None else None  # ...and names the configurator
            return _Receipt(events=[{"event_id": "ChannelCreated", "attributes": [self._cid]}])
        if fn == "node_added_to_channel_actant_set":
            # `_account` HERE TOO: `actant_node` is an AccountId on the real chain, and seating a
            # Keypair object stores something no signer can ever match — the same bug as the signer's,
            # one door over, and it surfaces as a bare `TypeError` out of an unrelated `sorted()` in a
            # storage read rather than as a refusal. No caller does it today; the next one would.
            self.actants.setdefault(cid, set()).add(_account(p["actant_node"]))
            return _Receipt()
        if fn == "node_added_to_channel_listener_set":
            self.listeners.setdefault(cid, set()).add(_account(p["listener"]))
            return _Receipt()
        if fn in ("node_removed_from_channel_actant_set", "node_removed_from_channel_listener_set"):
            # the pallet: the channel's configurator — or, from runtime 108, a governor through the namespace
            # tree — may take a node out of a set, and the node must be in it
            ns_admin_on_members = (fn.endswith("listener_set") and self.namespaces
                                   and cid in self.namespace_channels and signer in self.actants.get(cid, set()))
            if (self.configurator.get(cid) is not None and signer != self.configurator.get(cid)
                    and not (self.namespaces and self._governing(signer, cid)) and not ns_admin_on_members):
                return _Receipt(False, "CallForbidden")
            members = self.actants if fn.endswith("actant_set") else self.listeners
            node = _account(p["actant_node"] if fn.endswith("actant_set") else p["listener"])
            if node not in members.get(cid, set()):
                return _Receipt(False, "NodeNotFound")
            members[cid].discard(node)
            return _Receipt()
        if fn == "channel_pause_toggled":                 # the configurator, or (108) a governor
            if cid not in self.actants:
                return _Receipt(False, "ChannelNotFound")
            if signer != self.configurator.get(cid) and not (self.namespaces and self._governing(signer, cid)):
                return _Receipt(False, "CallForbidden")
            want = bool(p.get("toggle_value"))
            if (cid in self.paused) == want:
                return _Receipt(False, "ChannelAlreadyPaused" if want else "ChannelAlreadyUnpaused")
            (self.paused.add if want else self.paused.discard)(cid)
            return _Receipt()
        if fn == "channel_configurator_updated":          # the pallet's order: authority, InvalidNode, NotFound
            # authority first (the custodian-set is not modelled: the custodian of a known channel passes)
            if signer != self.custodian.get(cid) and not (self.namespaces and self._governing(signer, cid)):
                return _Receipt(False, "CallForbidden")
            if not self._is_scribe(_account(p["new_configurator"])):
                return _Receipt(False, "InvalidNode")
            if cid not in self.actants:
                return _Receipt(False, "ChannelNotFound")
            self.configurator[cid] = _account(p["new_configurator"])
            return _Receipt()
        if fn == "channel_commit_policy_set":             # v6 call 35: all three axes, atomically
            if cid not in self.actants:
                return _Receipt(False, "ChannelNotFound")
            if signer not in (self.custodian.get(cid), self.configurator.get(cid)):  # the call-33 gate: custodian
                return _Receipt(False, "CallForbidden")                              # OR configurator, never an actant
            if p.get("granularity") not in ("Minimal", "Content", "Detailed", "AdHoc"):
                return _Receipt(False, "InvalidCommitPolicy")
            _c = p.get("authorized_committer")
            self.commit_policy[cid] = {"granularity": p["granularity"],
                                       "authorized_committer": _account(_c) if _c is not None else None,
                                       "max_anchor_lag": p.get("max_anchor_lag")}
            return _Receipt()
        if fn == "arikuri_added":
            if signer not in self.actants.get(cid, set()):
                return _Receipt(False, "CallForbidden")
            if self._granularity(cid) != "AdHoc":           # v6: standalone add_arikuri only on AdHoc
                return _Receipt(False, "AdHocArikuriRejected")
            self.arikuris.setdefault(cid, set()).add(p["kuri"])
            return _Receipt()
        if fn == "channel_functional_metadata_updated":
            if signer not in (self.custodian.get(cid), self.configurator.get(cid)):  # pallet: custodian OR
                return _Receipt(False, "CallForbidden")                              # configurator ONLY (not
            #                                                    any actant) — a plain writer can't publish policy
            if p["kuri"] not in self.arikuris.get(cid, set()):  # content-first: the pointer must be an arikuri
                return _Receipt(False, "ArikuriNotFound")
            self.functional_metadata[cid] = p["kuri"]
            return _Receipt()
        if fn == "channel_custodian_metadata_commit_thread_lock_requested":
            if signer not in self.actants.get(cid, set()):
                return _Receipt(False, "CallForbidden")
            if self.locked_by.get(cid) is not None:
                return _Receipt(False, "ChannelCustodianMetadataCommitThreadAlreadyLocked")
            self.locked_by[cid] = signer
            return _Receipt()
        if fn == "channel_custodian_metadata_commit_thread_lock_release_requested":
            if self.locked_by.get(cid) != signer:
                return _Receipt(False, "ChannelCustodianMetadataCommitThreadNotLockedByNode")
            self.locked_by[cid] = None
            return _Receipt()
        if fn == "channel_custodian_metadata_updated_with_arikuris":
            # Call 34 (the batch commit) is NOT MODELLED. It used to fall through to the bare `_Receipt()` at
            # the end — a silent success that changed nothing — so a caller routed here would "commit" into
            # a chain that never moved. Loud instead. (The client only routes here when the raw client opts
            # in with `supports_batch_commit`, which MetariumFake does not.)
            raise NotImplementedError(
                "channel_custodian_metadata_updated_with_arikuris (call 34) is not modelled in MetariumFake")
        if fn == "channel_custodian_metadata_updated":
            # v6 call 23, in the PALLET'S order (metarium-v6 templates/solochain/pallets/metarium/src/lib.rs,
            # `channel_custodian_metadata_updated`, call_index(23)):
            #   1. the channel exists (ChannelNotFound);
            #   2. the signer is the channel's custodian OR an actant (CallForbidden)            lib.rs:2491-2495
            #   3. a set `authorized_committer` admits ONLY that signer, custodian included
            #      (NotAuthorizedCommitter)                                                      lib.rs:2497-2499
            #   4. the from_kuri CAS, when a root is set (ChannelCustodianMetadataMismatch)      lib.rs:2502-2507
            #   5. ONLY on AdHoc: the commit-thread lock must be held by the signer; every other
            #      tier (Minimal, Content, Detailed) is lock-free — the CAS is the sole mutex     lib.rs:2526-2554
            #   6. on EVERY tier the pallet records to_kuri + commit_kuri as arikuris ITSELF,
            #      idempotently, after all checks                                                lib.rs:2560-2561
            # There is NO "to_kuri must already be an arikuri" precondition in v6 (the v5 content-first
            # `ArikuriNotFound` this fake used to enforce): the call writes them. NOT modelled: the
            # scribe-set gate (lib.rs:2466), kuri length/emptiness and archived/paused checks.
            if cid not in self.actants:
                return _Receipt(False, "ChannelNotFound")
            if signer != self.custodian.get(cid) and signer not in self.actants.get(cid, set()):
                return _Receipt(False, "CallForbidden")
            committer = (self.commit_policy.get(cid) or {}).get("authorized_committer")
            if committer is not None and signer != committer:
                return _Receipt(False, "NotAuthorizedCommitter")
            current = self.custodian_metadata.get(cid)
            if current and p["from_kuri"] != current:          # the compare-and-swap
                return _Receipt(False, "ChannelCustodianMetadataMismatch")
            if self._granularity(cid) == "AdHoc" and self.locked_by.get(cid) != signer:
                return _Receipt(False, "ChannelCustodianMetadataCommitThreadNotLockedByNode")
            self.arikuris.setdefault(cid, set()).update((p["to_kuri"], p["commit_kuri"]))
            self.custodian_metadata[cid] = p["to_kuri"]
            self.latest_commit[cid] = p["commit_kuri"]
            self.latest_commit_size[cid] = int(p.get("commit_size") or 0)
            self.cas_history.setdefault(cid, []).append(
                (p["from_kuri"], p["to_kuri"], p["commit_kuri"], signer))
            if p.get("release_lock"):
                self.locked_by[cid] = None
            return _Receipt()
        if fn == "set_principal_channel":                  # self-keyed (stored under signer); channel must exist
            if cid not in self.actants:
                return _Receipt(False, "ChannelNotFound")
            self.inventory_channel[signer] = cid
            return _Receipt()
        if fn == "channel_book_uuid_set":                  # bind-once both directions; channel must exist
            if cid not in self.actants:
                return _Receipt(False, "ChannelNotFound")
            book_uuid = p["book_uuid"]
            if cid in self.channel_book_uuid:
                return _Receipt(False, "ChannelBookUuidAlreadySet")
            if book_uuid in self.book_uuid_to_channel:
                return _Receipt(False, "BookUuidAlreadyBound")
            self.channel_book_uuid[cid] = book_uuid
            self.book_uuid_to_channel[book_uuid] = cid
            return _Receipt(events=[{"event_id": "ChannelBookUuidSet", "attributes": [cid, book_uuid]}])
        return _Receipt()

    def _channel_exists(self, cid) -> bool:
        """The pallet numbers channels 1..TotalChannels and never deletes one, so every id in that range exists,
        whatever its ACL sets hold. (Existence used to be keyed on an `actants` entry, which a channel seated
        only with listeners lacks: revocation then read its seat as absent and reported a partial revoke `done`.)"""
        return cid in self.actants or (isinstance(cid, int) and 1 <= cid <= self._cid)

    def query(self, module, storage, params):
        with self._lock:                                   # storage reads see whole transitions only
            return self._query(module, storage, params)

    def _query(self, module, storage, params):
        if storage == "Arikuris" and len(params) == 2:
            # the point query behind client.has_arikuri (verify-before-CAS, audit §4.5): present →
            # an ArikuriInfo-shaped value, absent → None (as the pallet's Option decodes).
            kuri = params[1]
            if isinstance(kuri, (bytes, bytearray)):
                kuri = kuri.decode("utf-8")
            present = kuri in self.arikuris.get(params[0], set())
            return _Val({"kuri": kuri, "channel_id": params[0], "deleted": False} if present else None)
        if storage == "TotalArikuris":
            return _Val(len(self.arikuris.get(params[0], set())))
        if storage == "Channels" and not self._channel_exists(params[0]) and self.missing_channels_are_none:
            return _Val(None)                              # the pallet's Option decodes to None for an unknown id
        if storage == "Channels":
            # expose the ACL sets (actants/listeners) the client reads via channel_actants/channel_listeners —
            # so an idempotent add (grant re-run) sees the existing membership, as it would on the real chain.
            return _Val({"custodian_metadata": self.custodian_metadata.get(params[0]),
                         "functional_metadata": self.functional_metadata.get(params[0]),
                         "configurator": self.configurator.get(params[0]),
                         "custodian": self.custodian.get(params[0]),
                         "actants": sorted(self.actants.get(params[0], set())),
                         "listeners": sorted(self.listeners.get(params[0], set())),
                         "commit_policy": dict(self.commit_policy.get(params[0]) or _DEFAULT_COMMIT_POLICY),
                         # the root history: one entry per anchored root (cas_history is the fake's record)
                         "historical_custodian_metadata": [
                             {"custodian_metadata": to} for (_f, to, _c, _s) in self.cas_history.get(params[0], [])]})
        if storage == "ChannelsPerListenerMap":                 # reverse index behind is_listener(cid, addr)
            if params[0] is None:                              # as substrate-interface does when it encodes the key
                raise TypeError("'NoneType' object is not subscriptable")
            return _Val([cid for cid, ls in self.listeners.items() if params[0] in ls])
        if storage == "ChannelCustodianMetadataCommitThreads":
            return _Val({"latest_commit_kuri": self.latest_commit.get(params[0]),
                         "latest_commit_size": self.latest_commit_size.get(params[0], 0)})
        if storage == "TotalChannels":
            return _Val(self._cid)
        if storage in ("NamespaceChannels", "ChannelParent", "NamespaceChildCount", "ChannelSealed"):
            if not self.namespaces:
                raise StorageFunctionNotFound(f"Storage function Metarium.{storage} not found")  # pre-108
            cid = params[0]
            if storage == "NamespaceChannels":
                return _Val(cid in self.namespace_channels)
            if storage == "ChannelParent":
                return _Val(self.channel_parent.get(cid))
            if storage == "NamespaceChildCount":
                return _Val(self._child_count(cid))
            return _Val(cid in self.sealed)
        if storage == "PrincipalChannelOf":
            return _Val(self.inventory_channel.get(params[0]))
        if storage == "BookUuidToChannel":
            # the pallet keys this map by the bookUUID's UTF-8 bytes (a BoundedVec<u8>); the client passes
            # the str through verbatim, so accept either spelling here.
            key = params[0]
            if isinstance(key, (bytes, bytearray)):
                key = key.decode("utf-8")
            return _Val(self.book_uuid_to_channel.get(key))
        if storage == "ChannelBookUuid":
            v = self.channel_book_uuid.get(params[0])
            return _Val(v.encode("utf-8") if isinstance(v, str) else v)
        return _Val(None)

    def query_map(self, module, storage, params):
        with self._lock:
            if storage == "Arikuris":
                return [(k.encode("utf-8"), {}) for k in sorted(self.arikuris.get(params[0], set()))]
            if storage == "Channels":
                ids = set(range(1, self._cid + 1)) | set(self.actants) | set(self.listeners) | set(self.configurator)
                return [(c, self._query(module, storage, [c]).value) for c in sorted(ids)]
            if storage == "PrincipalChannelOf":
                return sorted(self.inventory_channel.items())
            return []
