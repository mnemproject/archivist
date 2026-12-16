"""bootstrap.correspondence_delivery — file a custodian's writing into the OPERATOR's own principal book.

Three lanes on one spine (`_open_principal_book` → gate → seal → file PUBLIC → anchor):
`ResponseDeliverer` (a correspondence answer), `RelayDeliverer` (a request routed to a role-holder), and
`DiscoveryDeliverer` (a curated share of project/book coordinates — docs/join-discovery-design.md B2).
The module docstring below describes the response lane, which the other two mirror exactly.

The custodian-side wiring for mnem-correspondence. After `physical.requests.respond_to_request` writes the
answer onto the request-book yObj (the AUDIT trail), a remote operator STILL can't read it — they filed the
`message` over the keyless R3 ingress and were never delivered the request book's content key, so that leaf
is sealed to them. So the custodian ALSO delivers the answer into the OPERATOR's OWN principal book — the one
surface they DO hold the read path to (the same book `ops/collect-keys.py` reads a delivered key from) — at
`/correspondence/<YYYY-MM>/<DD>/<request-uuid>.yobj` (date-sharded on the request's stable `created_at`), a
PUBLIC (book-unsealed) leaf whose `sealed` field is the answer sealed to the operator's verified enc_key
(`content.correspondence`).

This is the exact shape of `autoapprover.live`'s `KeyDeliverer` / `CapabilityDeliverer`: resolve the
requester's principal book FROM CHAIN (`PrincipalChannelOf` → the canonical `uuid5(genesis:channel)` book id,
no lookup table), load its CURRENT root, find + VERIFY the principal yObj, gate on
`content.keydelivery.deliverable_enc_key`, seal via `content.correspondence.deliver_response`, file the
cleartext `correspondence_response` leaf PUBLIC (superseding — re-delivery overwrites in place), then anchor.

It lives here — NOT in the auto-approver executor — because a `message` is HUMAN-answered (not on the
auto-approver's `SUPPORTED_KINDS`): the request loop calls this after the operator writes a reply. Returns
False on ANY gate/plumbing failure (the loop then defers to a human — the same defer contract as a key
delivery). NEVER logs the answer except sealed inside the leaf. The custodian must be an ACTANT of that
principal book to file+anchor (the one-time provisioning seat, as for KeyDeliverer/CapabilityDeliverer).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

_log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _find_principal(book: Any, key: bytes) -> Optional[dict]:
    """Walk a principal book's tree for its `/ytypes/principal/` yObj (the verify target) — the same shape
    the autoapprover deliverers use, inlined so bootstrap does not depend on the autoapprover service.
    `book` is a `content.Databook` (opened with `key`, so `book.retrieve` unseals with it) — the public
    read surface, no `_tree` reach. Any unwalkable tree / non-JSON leaf is skipped → None (defer)."""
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


def _open_principal_book(stack: Any, address: str) -> tuple[Optional[Any], Optional[dict]]:
    """Resolve `address`'s principal book FROM CHAIN and open it at its CURRENT root, returning
    `(book, principal_yobj)` — or `(None, None)` on any step that means "defer to the human".

    The shared spine of all three deliverers in this module (response / relay / discovery), factored out
    because it is the part that talks to the chain and the store, and three copies of it is three places for
    the principal-resolution rules to drift: `PrincipalChannelOf` → the canonical `uuid5(genesis:channel)`
    book id (no lookup table) → the custodian's own key for the book it created → the on-chain root → the
    `/ytypes/principal/` yObj. What each deliverer does NOT share is its gate + seal + leaf, which stay in
    the classes.

    IT VERIFIES NOTHING — the name says `open`, and that is the whole contract. It FINDS the principal
    yObj; whether that principal verifies and whether the recipient is a co-signed member of it is decided
    later, inside each lane's `deliver_*` → `content.keydelivery.deliverable_enc_key`. A future lane that
    read the returned `principal["enc_key"]` and sealed to it directly would be sealing to an UNVERIFIED
    key with nothing here to stop it, and for the discovery lane that gate IS the disclosure boundary. The
    verify stays in the deliver step (one gate, shared by all three lanes) rather than moving here, so
    `deliver_*` remains safe to call with a principal from any source.

    Every failure is a `None` rather than a raise: no principal channel (not seated), no key on the
    custodian's ring, no seeded root, unreachable bytes, or no principal yObj found. The caller returns
    False and a human takes over — the same defer contract as a key delivery."""
    from content.book_id import book_uuid as _canonical_book_uuid

    pc = stack.mnembook.principal_channel_of(address)
    if not pc:
        return None, None                                  # no principal book → defer to the human
    their_uuid = _canonical_book_uuid(stack.mnembook.genesis_hash(), pc)
    try:
        their_key = stack.key_for(their_uuid)              # the custodian created their book → holds its key
    except KeyError:
        return None, None
    book = stack.conversation_book(their_uuid, pc, key=their_key)
    root = stack.mnembook.channel_custodian_metadata(pc)
    if not root:
        return None, None                                  # nothing seeded yet
    try:
        book.load(root)
    except Exception:  # noqa: BLE001 — root anchored but bytes unreachable → a human should look
        return None, None
    principal = _find_principal(book, their_key)
    if principal is None:
        return None, None                                  # no principal FOUND (verification is deliver_*'s)
    return book, principal


class ResponseDeliverer:
    """Deliver a custodian's answer to a `message` into the requester's principal book.

    `try_deliver(request_yobj)`: the ANSWERED request yObj (post `physical.requests.respond_to_request` — it
    carries `uuid`/`requester`/`response`/`responded_at`/`status`). Resolves the requester's principal book
    from chain, loads its CURRENT root, finds + VERIFIES the principal, gates via `deliverable_enc_key`, seals
    the response via `content.correspondence.deliver_response`, files the cleartext `correspondence_response`
    leaf into THEIR book at `/correspondence/<YYYY-MM>/<DD>/<uuid>.yobj` (date-sharded on the request's stable
    `created_at`, so re-delivery supersedes the SAME leaf), then anchors.
    Returns True on delivery, False on ANY gate/plumbing failure (defer to a human — the same fallback as a
    key delivery). NEVER logs the answer except sealed inside the leaf."""

    def __init__(self, stack: Any, signer: Any, *, verify: Callable[[str, bytes, str], bool]) -> None:
        self._stack = stack
        self._signer = signer
        self._verify = verify

    def try_deliver(self, request_yobj: dict) -> bool:
        from content.correspondence import (CORRESPONDENCE_RESPONSE_TYPE_DOC, RESPONSE_YTYPE,
                                            CorrespondenceDeliveryError,
                                             deliver_response, response_path)

        requester = request_yobj.get("requester")
        request_uuid = request_yobj.get("uuid")
        response = request_yobj.get("response")
        created_at = request_yobj.get("created_at")        # STABLE shard key — re-delivery supersedes in place
        if not requester or not request_uuid or not response or not created_at or len(created_at) < 10:
            return False                                   # not an answered message (or no YYYY-MM-DD shard key)

        book, principal = _open_principal_book(self._stack, requester)
        if book is None:
            return False                                   # no principal book / root / principal → defer
        try:
            # deliver_response re-gates on deliverable_enc_key(principal) — a verified principal with an
            # enc_key — and seals the answer to it. A gate failure raises → we defer (the same human-seal
            # fallback as an undeliverable key), never sealing to an unverified/stranger key.
            leaf = deliver_response(request_uuid, response, request_yobj.get("responded_at"),
                                    request_yobj.get("status"), principal, requester, verify=self._verify)
        except CorrespondenceDeliveryError:
            return False

        # PUBLIC leaf: the answer is ALREADY sealed to the operator's enc_key (the inner seal is the whole
        # security boundary), and a guest does NOT hold their principal-book content key — an outer book-key
        # seal would lock out the very operator we're delivering to. Stored plaintext over the cleartext tree,
        # so the operator walks to it from the on-chain root, reads it RAW, and unwraps with their enc-private
        # (ops/read-correspondence.py). Exactly the KeyDeliverer keygrants-leaf shape.
        # Type-def FIRST (the leaf's ytype depends on it): `define_type` registers the book-local
        # `correspondence_response` type if absent and tracks its leaf; `file_record` is the single
        # construction+validation gate + tracks the response leaf — both ride the SAME anchor's
        # documents/leaf_kuris (audit completeness). No `_tree`/`_pending` reach — the public Databook surface.
        book.define_type(CORRESPONDENCE_RESPONSE_TYPE_DOC, signer=self._signer)
        path = response_path(request_uuid, created_at)     # /correspondence/<YYYY-MM>/<DD>/<uuid>.yobj
        book.file_record(leaf, path, signer=self._signer, ytype=RESPONSE_YTYPE, public=True)
        book.anchor(signer=self._signer, committed_at=_now())
        return True


class RelayDeliverer:
    """The relay mirror of `ResponseDeliverer` — route a PENDING request to the operator who holds the
    required app role, by filing it into THAT operator's principal book (the one surface they can read).

    `try_deliver(request_yobj, target_address)`: the request book is a routing hub (mnem-request-loop "role
    gate + relay routing"); when the required role is held by a DIFFERENT operator than the custodian, the
    custodian relays the request INTO that operator's principal book — the outbound twin of the response
    delivery, pointed the other way. Resolves the target's principal book from chain, loads its CURRENT root,
    finds + VERIFIES the principal, gates + seals via `content.correspondence.deliver_relay`, files the
    cleartext `correspondence_relay` leaf into THEIR book at `/relay/<YYYY-MM>/<DD>/<uuid>.yobj` (date-sharded
    on the request's stable `created_at`, so re-relay supersedes the SAME leaf), then anchors.
    Returns True on delivery, False on ANY gate/plumbing failure — False = DEFER to a human (fulfil locally).
    The caller marks the ch4 leaf `routed(routed_to, routed_at)` only AFTER a True. NEVER logs the request
    body except sealed inside the leaf. Same defer contract as a key delivery.

    `origin_book` is the custodian's request-book uuid, SEALED into every relay leaf (inside `sealed`, not
    cleartext — a public leaf must not expose it) so the target learns WHERE to answer after unwrapping (they
    file their answer back onto that request book, referencing the uuid)."""

    def __init__(self, stack: Any, signer: Any, *, verify: Callable[[str, bytes, str], bool],
                 origin_book: str) -> None:
        self._stack = stack
        self._signer = signer
        self._verify = verify
        self._origin_book = origin_book

    def try_deliver(self, request_yobj: dict, target_address: str) -> bool:
        from content.correspondence import (CORRESPONDENCE_RELAY_TYPE_DOC, RELAY_YTYPE,
                                             CorrespondenceDeliveryError, deliver_relay, relay_path)

        request_uuid = request_yobj.get("uuid")
        requester = request_yobj.get("requester")
        created_at = request_yobj.get("created_at")        # STABLE shard key — re-relay supersedes in place
        if not request_uuid or not requester or not created_at or len(created_at) < 10:
            return False                                   # not a relayable request (or no YYYY-MM-DD shard key)
        if not target_address:
            return False                                   # no target to relay to → defer to the human

        book, principal = _open_principal_book(self._stack, target_address)
        if book is None:
            return False                                   # no principal book / root / principal → defer
        try:
            # deliver_relay re-gates on deliverable_enc_key(principal) — a verified principal with an
            # enc_key — and seals the request to it. A gate failure raises → we defer (fulfil locally),
            # never sealing to an unverified/stranger key.
            leaf = deliver_relay(request_yobj, origin_book=self._origin_book, relayed_at=_now(),
                                 principal_yobj=principal, target_address=target_address,
                                 verify=self._verify)
        except CorrespondenceDeliveryError:
            return False

        # PUBLIC leaf: the request is ALREADY sealed to the target's enc_key (the inner seal is the whole
        # security boundary), and a guest does NOT hold their principal-book content key — an outer book-key
        # seal would lock out the very operator we're relaying to. Exactly the ResponseDeliverer leaf shape.
        # Type-def FIRST (the leaf's ytype depends on it): `define_type` registers the book-local
        # `correspondence_relay` type if absent and tracks its leaf; `file_record` is the single
        # construction+validation gate + tracks the relay leaf — both ride the SAME anchor's
        # documents/leaf_kuris (audit completeness). No `_tree`/`_pending` reach — the public Databook surface.
        book.define_type(CORRESPONDENCE_RELAY_TYPE_DOC, signer=self._signer)
        path = relay_path(request_uuid, created_at)         # /relay/<YYYY-MM>/<DD>/<uuid>.yobj
        book.file_record(leaf, path, signer=self._signer, ytype=RELAY_YTYPE, public=True)
        book.anchor(signer=self._signer, committed_at=_now())
        return True


class DiscoveryDeliverer:
    """Deliver a custodian's CURATED discovery share into the operator's own principal book.

    The third lane on the same spine (`_open_principal_book` → gate → seal → file PUBLIC → anchor), and
    a SEPARATE class rather than a builder swapped into `ResponseDeliverer` because what it delivers differs
    in kind: a response is prose about a request the operator already made; a share is COORDINATES the
    custodian human hand-picked, whose whole security property is that only this operator learns them
    (docs/join-discovery-design.md "custodian curation"). That difference is a different payload validator,
    a different AAD domain, a different book-local type and a different tree root — leaving only the
    plumbing to share, which it does.

    `try_deliver(share)`: `share` is a `content.correspondence.discovery_share` record — the request's
    identity (`request_uuid`/`requester`/`created_at`), the `scope`, the curated `shared` list, `shared_at`,
    and (books scope) the `project_uuid`. It is built and validated by the caller
    (`custodian_toolbox.tools.governance.share_discovery`), so this class never reads an inventory: it
    delivers EXACTLY the list it was handed and cannot dump one even by accident.

    Resolves the operator's principal book from chain, loads its CURRENT root, finds + VERIFIES the
    principal, gates + seals via `content.correspondence.deliver_discovery`, files the cleartext
    `discovery_response` leaf into THEIR book at `/discovery/<YYYY-MM>/<DD>/<uuid>.yobj` (date-sharded on
    the request's stable `created_at`, so a re-share supersedes the SAME leaf), then anchors.
    Returns True on delivery, False on ANY gate/plumbing failure — False = DEFER to a human, and the caller
    must NOT close the `discover` request on a False: a request that looks answered but whose share never
    landed is the one failure the operator cannot diagnose from their side. NEVER logs the shared coords
    except sealed inside the leaf."""

    def __init__(self, stack: Any, signer: Any, *, verify: Callable[[str, bytes, str], bool]) -> None:
        self._stack = stack
        self._signer = signer
        self._verify = verify

    def try_deliver(self, share: dict) -> bool:
        from content.correspondence import (DISCOVERY_RESPONSE_TYPE_DOC, DISCOVERY_RESPONSE_YTYPE,
                                            CorrespondenceDeliveryError, deliver_discovery, discovery_path)

        if not isinstance(share, dict):
            return False
        recipient = share.get("requester")
        request_uuid = share.get("request_uuid")
        created_at = share.get("created_at")               # STABLE shard key — a re-share supersedes in place
        if not recipient or not request_uuid or not created_at or len(created_at) < 10:
            return False                                   # not a share record (or no YYYY-MM-DD shard key)

        book, principal = _open_principal_book(self._stack, recipient)
        if book is None:
            return False                                   # no principal book / root / principal → defer
        try:
            # deliver_discovery re-gates on deliverable_enc_key(principal) and seals the curated list to it.
            # A gate failure raises → we defer. For THIS lane the gate IS the disclosure boundary: sealing
            # to an unverified key would hand a stranger coordinates a human chose to share with someone
            # else — worse than an undelivered message.
            leaf = deliver_discovery(share, principal, recipient, verify=self._verify)
        except (CorrespondenceDeliveryError, ValueError, KeyError):
            return False                                   # bad gate, or a malformed share → defer

        # PUBLIC leaf, exactly as the other two lanes: the payload is ALREADY sealed to the operator's
        # enc_key (the inner seal is the whole security boundary), and the operator holds no content key for
        # their own principal book — an outer book-key seal would lock out the recipient. Type-def FIRST
        # (the leaf's ytype depends on it); both ride the SAME anchor's documents/leaf_kuris.
        book.define_type(DISCOVERY_RESPONSE_TYPE_DOC, signer=self._signer)
        path = discovery_path(request_uuid, created_at)     # /discovery/<YYYY-MM>/<DD>/<uuid>.yobj
        book.file_record(leaf, path, signer=self._signer, ytype=DISCOVERY_RESPONSE_YTYPE, public=True)
        book.anchor(signer=self._signer, committed_at=_now())
        return True


#: A namespace tree is at most this deep (`physical.app_registry.NAMESPACE_MAX_DEPTH`); the walk up never goes past
#: it, so a parent pointer that loops cannot hang a delivery.
_LINEAGE_LIMIT = 9


def channel_lineage(mnembook: Any, channel: Any) -> list:
    """`[channel, its parent, its grandparent, ...]` from the chain's `ChannelParent` pointers, the channel
    itself first. A pointer that loops, or a chain that cannot be read, ends the walk (what was read so far
    stands)."""
    out: list = []
    seen: set = set()
    cur = channel
    while cur is not None and cur not in seen and len(out) < _LINEAGE_LIMIT:
        out.append(cur)
        seen.add(cur)
        try:
            cur = mnembook.channel_parent(int(cur))
        except Exception:  # noqa: BLE001 — a read that fails ends the walk, never a delivery
            break
    return out


def actants_over(mnembook: Any, channel: Any, *, exclude: Iterable[str] = ()) -> list:
    """Every actant of `channel` and of the namespaces above it, each once, in the order met (the channel's own
    first). They are the people who govern or write there (O17); a LISTENER is never in it. `exclude` drops
    addresses that need no copy (the custodian's own)."""
    skip = set(exclude)
    out: list = []
    for ch in channel_lineage(mnembook, channel):
        try:
            seated = list(mnembook.channel_actants(int(ch)) or ())
        except Exception:  # noqa: BLE001
            continue
        for a in seated:
            if a and a not in skip and a not in out:
                out.append(a)
    return out


class DeploymentDeliverer:
    """Deliver what is RUNNING from an operator's code book into that operator's own principal book.

    The fourth lane on the same spine (`_open_principal_book` → gate → seal → file PUBLIC → anchor), and
    the only one that is not an answer to an ask. The other three reply to a request the operator filed;
    this one carries a standing fact they would otherwise have no way to see.

    WHY IT HAS TO BE DELIVERED AT ALL. The authoritative `cloudrun_service` record lives in the
    CUSTODIAN's inventory, and the operator holds no key for that book. Without this they cannot see the
    URL of their own service, whether it is running, or the `provider_ref` that `stop_service` /
    `resume_service` take as their target — so they could neither use nor govern a deployment made on
    their behalf.

    `try_deliver(service_yobj)` resolves the OWNER from the record (`owner`, the operator the service was
    deployed for), opens their principal book, gates + seals via `content.correspondence
    .deliver_deployment`, files the cleartext `deployment_record` leaf at
    `/deployments/<project_uuid>/<code_book>/service.yobj` — the custodian ledger's own placement, so a
    redeploy supersedes the SAME leaf — then anchors. Returns True on delivery, False on ANY gate or
    plumbing failure: False means DEFER, never raise, exactly as its three siblings do. A deployment that
    happened is not unwound because the operator could not be told about it.
    """

    def __init__(self, stack: Any, signer: Any, *, verify: Callable[[str, bytes, str], bool],
                 custodian: Optional[str] = None, memory_path: Optional[str] = None) -> None:
        self._stack = stack
        self._signer = signer
        self._verify = verify
        self._custodian = custodian        # the custodian needs no copy of what its own inventory holds
        # What was last delivered to whom, as a hash of the narrowed facts, kept on the CUSTODIAN's side (the
        # copy itself is sealed to the recipient, so the custodian cannot read it back to compare). With it a
        # repeat delivery of an unchanged copy (a catch-up on every later key delivery) writes nothing.
        # `None` ⇒ no memory: every delivery files, as before. A lost or unreadable file only means one refile.
        self._memory_path = memory_path

    def recipients(self, service_yobj: dict) -> list:
        """Who gets this service's copy: its owner, and every actant of its code book and of the namespaces
        above it (design: namespaces-and-services §4). A listener never does. A record that names no code
        channel has no seats to read, so it is the owner alone, as before."""
        out: list = []
        owner = service_yobj.get("owner")
        if owner:
            out.append(owner)
        channel = service_yobj.get("code_channel")
        if isinstance(channel, int) and not isinstance(channel, bool) and channel > 0:
            skip = {self._custodian} if self._custodian else set()
            for a in actants_over(self._stack.mnembook, channel, exclude=skip):
                if a not in out:
                    out.append(a)
        return out

    def deliver_all(self, service_yobj: dict) -> dict:
        """Deliver to every recipient. `{owner: bool, delivered: [addresses], failed: {address: reason}}`. A
        recipient that failed is logged (address and reason class, never a fact of the service) and is not
        remembered as delivered, so the next change to the service, or that actant's next key request
        (`catch_up`), tries it again."""
        owner = service_yobj.get("owner")
        delivered: list = []
        failed: dict = {}
        for who in self.recipients(service_yobj):
            ok, why = self._attempt(service_yobj, who)
            if ok:
                delivered.append(who)
            else:
                failed[who] = why
                _log.warning("service copy of %s not delivered to %s: %s (retried at the next change or their "
                             "next key request)", service_yobj.get("code_book"), who, why)
        return {"owner": bool(owner) and owner in delivered, "delivered": delivered, "failed": failed}

    def try_deliver(self, service_yobj: dict) -> bool:
        """True when the OWNER's copy landed (the deploy's `delivered` flag keeps its meaning); an actant whose
        copy could not land is in `deliver_all`'s `failed` and never fails the act that caused it."""
        return self.deliver_all(service_yobj)["owner"]

    def deliver_to(self, service_yobj: dict, recipient: str) -> bool:
        return self._attempt(service_yobj, recipient)[0]

    def _recall(self) -> dict:
        try:
            with open(self._memory_path, encoding="utf-8") as f:
                got = json.load(f)
            return got if isinstance(got, dict) else {}
        except Exception:  # noqa: BLE001 — absent or unreadable: nothing is remembered, so it files again
            return {}

    def _remember(self, key: str, digest: str) -> None:
        if not self._memory_path:
            return
        try:
            mem = self._recall()
            mem[key] = digest
            tmp = f"{self._memory_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(mem, f, sort_keys=True)
            os.replace(tmp, self._memory_path)
        except Exception:  # noqa: BLE001 — a memory that cannot be written costs one refile later, nothing else
            _log.warning("could not record what was delivered (service copies)", exc_info=True)

    def _attempt(self, service_yobj: dict, recipient: str) -> tuple:
        """One recipient's copy: `(delivered, reason)`. An unchanged copy already filed there is `(True, ...)`
        with no write."""
        from content.correspondence import (DEPLOYMENT_RECORD_TYPE_DOC, DEPLOYMENT_YTYPE,
                                            CorrespondenceDeliveryError, deliver_deployment,
                                            deployment_path, deployment_payload)

        code_book = service_yobj.get("code_book")
        project_uuid = service_yobj.get("project_uuid")
        if not recipient or not code_book or not project_uuid:
            return False, "no recipient or no placement"
        service = service_yobj.get("service") or None
        path = deployment_path(str(project_uuid), str(code_book), service)

        try:
            book, principal = _open_principal_book(self._stack, recipient)
            if book is None:
                return False, "no principal book to file into"
            canon = json.dumps([deployment_payload(service_yobj), bool(service_yobj.get("supersedes_unnamed_delivery"))],
                               sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()
            memo = hashlib.sha256(f"{recipient}\0{path}".encode("utf-8")).hexdigest()
            if self._memory_path and self._recall().get(memo) == digest and book.has_path(path):
                return True, "current"                       # already holds this exact state: no write
            leaf = deliver_deployment(service_yobj, principal, recipient,
                                      delivered_at=_now(), verify=self._verify)
        except CorrespondenceDeliveryError:
            return False, "their principal does not verify or has no key on file"
        except Exception as exc:  # noqa: BLE001 — one recipient's book failing must not stop the others
            return False, f"their book could not be read ({type(exc).__name__})"

        # PUBLIC leaf, for the same reason as its siblings: the facts are ALREADY sealed to the operator's
        # enc_key, and they do not hold this book's content key — an outer book-key seal would lock out the
        # very operator being delivered to. The endpoint is inside the seal, so a public leaf does not
        # publish another operator's service address to anyone who can list the folder.
        try:
            book.define_type(DEPLOYMENT_RECORD_TYPE_DOC, signer=self._signer)
            book.file_record(leaf, path, signer=self._signer, ytype=DEPLOYMENT_YTYPE, public=True)
        # A service that MOVED from the unnamed placement to its named one (services V2: first deployed by
        # params, then from a spec) leaves its old copy at the unnamed leaf. The custodian cannot tell whose an
        # unnamed leaf is (its facts are sealed to the operator), so it is retired only when the toolbox says so
        # (`supersedes_unnamed_delivery`): it sends the marker when no ledger record still sits at the unnamed
        # placement for this (project, codebook), so a failed retiring delivery is repaired by the next spec
        # deploy — never on the strength of a name alone.
            unnamed = deployment_path(str(project_uuid), str(code_book))
            if service and service_yobj.get("supersedes_unnamed_delivery") and book.has_path(unnamed):
                book.unfile_records([unnamed])
            book.anchor(signer=self._signer, committed_at=_now())
        except Exception as exc:  # noqa: BLE001 — a write that failed is reported, never remembered
            return False, f"the copy could not be filed ({type(exc).__name__})"
        if self._memory_path:
            self._remember(memo, digest)
        return True, "delivered"

    def catch_up(self, address: str, records: Iterable[dict], *, channel: Any = None,
                 book_uuid: Optional[str] = None) -> dict:
        """The current state of every service under a seat, delivered to the one actant just seated there.

        The seat is named by its `channel` (an invite's namespace grant knows it) or by the `book_uuid` whose
        content key was just delivered (a key request knows only that; the canonical book id of each channel
        above a service is compared to it). A service is under the seat when its code book's channel is that
        channel or sits below it. Only an ACTANT gets anything: a listener, or an address with no seat over the
        service, gets nothing, and a retired service is not handed to someone new. Every record is tried and a
        failure on one never stops the rest. Returns `{delivered, deferred}` (counts)."""
        from content.book_id import book_uuid as _canonical_book_uuid

        delivered = deferred = 0
        chain = self._stack.mnembook
        for rec in records or ():
            if not isinstance(rec, dict) or rec.get("status") == "retired":
                continue
            code_channel = rec.get("code_channel")
            if not isinstance(code_channel, int) or isinstance(code_channel, bool) or code_channel <= 0:
                continue
            lineage = channel_lineage(chain, code_channel)
            if channel is not None and channel in lineage:
                under = True
            elif book_uuid:
                genesis = chain.genesis_hash()
                under = any(_canonical_book_uuid(genesis, c) == book_uuid for c in lineage)
            else:
                under = False
            if not under or address not in actants_over(chain, code_channel):
                continue
            ok, why = self._attempt(rec, address)
            if ok:
                delivered += 1
            else:
                deferred += 1
                _log.warning("catch-up: service copy of %s not delivered to %s: %s (retried at the next change or "
                             "their next key request)", rec.get("code_book"), address, why)
        return {"delivered": delivered, "deferred": deferred}
