"""The postoffice DRAIN — the custodian-side delivery of spooled inbound mail into operator books.

The endpoint (`postoffice.app`) only SPOOLS; this `MailDrain` performs delivery. For each packet in
`inbound/` it resolves the routing decision against the custodian's `email_route` registry and acts:

  (a) no active route for `envelope_to`      → move to `unrouted/` (kept, visible, never lost);
  (b) `Auto-Submitted` is not "no"           → move to `dropped/` (mail-loop hygiene: never deliver,
                                               never respond to an auto-generated message);
  (c) route `action == "drop"`               → move to `dropped/` (a black-holed address);
  (d) route `action == "file"`               → resolve the operator's principal book (EXACTLY as
                                               `bootstrap.correspondence_delivery.ResponseDeliverer`
                                               does — `principal_channel_of` → canonical book uuid →
                                               `key_for` → load the anchored root → find + verify the
                                               principal), seal the body to the operator's enc_key, file
                                               the PUBLIC `email` leaf, ANCHOR, and move to `delivered/`.

**THE INBOX POLICY (organization build plan D2) is applied in (d), BEFORE anything is sealed, filed or
anchored.** The drain reads the recipient inbox's `inbox_policy` (`/inbox/policy.yobj` — in the principal's
book, or in the namespace's own book for a namespace route) and calls `physical.inbox_policy.decide` with the
AUTHENTICATED sender (`postoffice.sender.authenticated_sender`: the raw `From` address when the provider's
own first Authentication-Results says dmarc=pass with a matching header.from, else None). A sender that is
NOT authenticated is checked against `deny` only (every From value) and dropped on a match; otherwise
`decide` holds it ("sender not authenticated"). A delivered packet records the decision that let it in.

    decide → drop                          → `dropped/` with the decision's reason
    decide → hold                          → `held/` with the reason + `needs_approval`
    decide → deliver, needs_approval       → `held/` (a person approves it — plan D3), NOT filed
    decide → deliver, no approval          → filed as in (d) above (person route)
    no policy, person route                → filed exactly as before D2 (nothing existing changes)
    no policy, namespace route             → `held/`
    policy unreadable / malformed          → `held/` — never delivered on an error (and it STAYS held:
                                             releasing `held/` is plan D3)

A NAMESPACE route never files in D2: `content.envelope.deliver_email` delivers only to a verified PRINCIPAL
(it seals to the principal yObj's X25519 `enc_key` and writes `/correspondence/…`), and a namespace book has
no principal and no recipient enc_key — only the custodian-held book key. Sealing to that would be a new
scheme, so a namespace message the policy would deliver is HELD with that reason instead.

**AGENT MESSAGES (plan D3).** A packet spooled by `POST /send` (`lane == "agent"`) is not routed by an email
route: its recipient is the chain address (or namespace path) the sender SIGNED. The drain re-verifies that
signature from the stored packet (`postoffice.agent.verified_sender`) and hands `decide` the VERIFIED signer —
the agent lane's authenticated sender. The outcomes are the email lane's, with ONE difference: a person with NO
policy does not get agent mail straight in (`decide`'s own "no policy → needs approval"; the email lane keeps
its pre-D2 delivery because that is what it always did, the agent lane is new and has no such history). A
delivered agent message is the sender's sealed `mail` yObj (`content.mail.build_mail`), filed at
`/inbox/<YYYY-MM>/<DD>/<uuid>.yobj` in the recipient's principal book.

**HELD → A REQUEST → RELEASED OR DROPPED (plan D3).** A message held for a PERSON that needs approval files a
`deliver_message` request (pointer-only: the held id + the sha256 of its held bytes, `held_digest`) into the
custodian's request book, filed by the post office's own identity (`postoffice_address`, the drain's signer).
`release_held` is the ONLY way out of `held/` into a book: it re-reads the held packet, checks it against the
request's sha256, re-authenticates the sender, re-reads the recipient's CURRENT policy (a policy that now drops
the sender cancels the release and drops the message; an unreadable one refuses), files it, and moves it to
`delivered/` stamped with the approving request's uuid. A second release finds nothing held and delivers
nothing. `drop_held` (a rejected request) moves it to `dropped/`. Nothing is ever released to a NAMESPACE (no
sealing scheme for one yet), and no request is filed for one.

ANY failure on a single packet leaves it in `inbound/` and moves on — a bad packet never blocks the
queue — and is retried next pass, but only up to `_MAX_DELIVERY_ATTEMPTS`, after which it moves to the
terminal `failed/` dead-letter (still visible + re-injectable) so an undeliverable address can't grow
`inbound/` forever. `drain_once()` returns `{delivered, unrouted, dropped, held, failed, dead_lettered}`.

SINGLE-WRITER: this drain runs in the SAME loop/identity as the request processor and NEVER concurrently
with another principal-book writer — the load-bearing one-writer constraint (docs/envelope-build-plan.md).
The endpoint is stateless precisely so the only book writer is this serialized drain.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
import hashlib
from typing import Any, Callable, Optional

from .agent import AGENT_LANE, agent_mail_path, build_agent_mail, is_namespace, verified_sender

# A routed packet that keeps failing (the operator's principal never verifies / has no enc_key, or a
# persistently-broken book) is retried at most this many drain passes, then dead-lettered to `failed/`
# — bounded so a knowable-undeliverable address can't grow `inbound/` forever (each pass re-reads it).
# Generous on purpose: a legitimately slow-to-verify operator gets many passes before dead-lettering,
# and `failed/` is still visible + re-injectable, so a delivery is deferred out of the hot loop, never lost.
_MAX_DELIVERY_ATTEMPTS = 20

# D3 (gate B2): how many OPEN `deliver_message` requests (pending / in_progress in the request book) may wait at once
# for ONE recipient, and from ONE sender. Over either cap a held message stays held with a note and files NO
# request — the console cannot be flooded by keys that cost nothing to mint. Overridable per drain (config).
MAX_OPEN_REQUESTS_PER_RECIPIENT = 50
MAX_OPEN_REQUESTS_PER_SENDER = 10
_OPEN_STATUSES = ("pending", "in_progress")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# The fields the drain and the store STAMP on a packet as they dispose of it. Everything else is the message as it
# was spooled, and `held_digest` covers exactly that, so a request's sha256 pins the held bytes, not their
# bookkeeping.
_DISPOSITION_KEYS = frozenset({"reason", "needs_approval", "policy_outcome", "policy_reason", "policy_sender",
                               "sender_basis", "approval_request", "approval_created_at", "approval_note",
                               "attempts", "last_error", "released_by_request", "released_at", "release",
                               "delivered_path", "claimed_by_request", "claimed_at"})


def held_digest(packet: dict) -> str:
    """sha256 (hex) of a spooled packet's MESSAGE fields (canonical JSON, disposition stamps excluded) — the
    `held_sha256` a `deliver_message` request carries and the release re-checks."""
    body = {k: v for k, v in packet.items() if k not in _DISPOSITION_KEYS}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


class ReleaseRefused(ValueError):
    """`release_held` refused: nothing was written and the message stays where it was. `str()` is the reason."""


def _find_principal(book: Any) -> Optional[dict]:
    """Walk a principal book's tree for its `/ytypes/principal/` yObj (the verify target) — the SAME shape
    `correspondence_delivery.ResponseDeliverer` uses, inlined so postoffice does not depend on a private
    bootstrap symbol. `book` is a `content.Databook` opened with the operator's key, so `book.retrieve`
    unseals with it. Any unwalkable tree / non-JSON leaf is skipped → None (defer)."""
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


def _agent_wrap_v2(mail_yobj: dict, recipient: str) -> bool:
    """True only when the mail LABELS the recipient's wrap v2 (`schemes`) AND the wrapped key blob is one (the
    hybrid magic and the exact v2 length of a wrapped 32-byte key), as `envelope.deliver_email` checks an email:
    a cleartext label alone is never trusted."""
    import base64
    import binascii

    from content.keywrap import WRAP_SCHEME_V2, wrap_scheme_of
    if (mail_yobj.get("schemes") or {}).get(recipient) != WRAP_SCHEME_V2:
        return False
    try:
        blob = base64.b64decode(str((mail_yobj.get("wrapped_keys") or {}).get(recipient) or ""), validate=True)
    except (binascii.Error, ValueError):
        return False
    return wrap_scheme_of(blob) == WRAP_SCHEME_V2 and len(blob) == _V2_MAIL_WRAP_LEN


#: a v2 wrap of a 32-byte per-message key (mnem-core `envelope._V2_MAIL_WRAP_LEN`): 1,664 bytes
_V2_MAIL_WRAP_LEN = 1664


class MailDrain:
    """Deliver spooled inbound mail into operators' correspondence surfaces.

    Constructed like `ResponseDeliverer` (a `stack` + a `signer` + a `verify`) PLUS the custodian
    `inventory` (a `PrincipalBook`, for `route_for_address`) and the spool `store`. Reuses
    `content.envelope` for the record + sealing (which reuses `content.mail`) — no new cryptography."""

    def __init__(self, store: Any, stack: Any, signer: Any, *,
                 verify: Callable[[str, bytes, str], bool], inventory: Any,
                 send_verify: Optional[Callable[[str, bytes, str], bool]] = None,
                 requests: Any = None, postoffice_address: Optional[str] = None,
                 sender_ref_secret: Optional[bytes] = None,
                 max_open_per_recipient: int = MAX_OPEN_REQUESTS_PER_RECIPIENT,
                 max_open_per_sender: int = MAX_OPEN_REQUESTS_PER_SENDER) -> None:
        self._store = store
        self._stack = stack
        self._signer = signer
        self._verify = verify
        self._inventory = inventory
        # D3: the sr25519 verifier for agent sends (None → no agent packet is ever trusted: each is held), the
        # custodian's request book a `deliver_message` is filed into (None → a held message is not offered to the
        # console), and the post office's own address — the requester of every such request.
        self._send_verify = send_verify
        self._requests = requests
        self._postoffice_address = postoffice_address or getattr(signer, "ss58_address", None)
        # the per-deployment secret an email sender's reference is an HMAC under (gate L4); None → no request is
        # filed for any email (it stays held), and the caps on open requests (gate B2)
        self._sender_ref_secret = sender_ref_secret
        self._max_per_recipient = int(max_open_per_recipient)
        self._max_per_sender = int(max_open_per_sender)

    def drain_once(self) -> dict:
        """One pass over `inbound/`. Returns `{delivered, unrouted, dropped, held, failed, dead_lettered}`. A
        packet that fails (any exception) is LEFT in `inbound/` for the next pass — it never blocks the
        others."""
        from .store import DELIVERED, DROPPED, HELD, UNROUTED

        summary = {"delivered": 0, "unrouted": 0, "dropped": 0, "held": 0, "failed": 0, "dead_lettered": 0}
        for packet in self._store.list_inbound():
            uuid = packet.get("uuid")
            try:
                if packet.get("lane") == AGENT_LANE:                # D3: a signed agent send — no email route
                    bucket, reason, fields = self._agent(packet)
                    self._store.move(uuid, bucket, reason=reason, fields=fields)
                    summary[{DELIVERED: "delivered", DROPPED: "dropped", HELD: "held"}[bucket]] += 1
                    continue
                route = self._inventory.route_for_address(packet.get("envelope_to") or "")
                if route is None:                                   # (a) no route → keep, visible
                    self._store.move(uuid, UNROUTED, reason="no active email_route for envelope_to")
                    summary["unrouted"] += 1
                    continue
                if (packet.get("auto_submitted") or "no") != "no":  # (b) mail-loop hygiene
                    self._store.move(uuid, DROPPED, reason=f"auto-submitted={packet.get('auto_submitted')!r}")
                    summary["dropped"] += 1
                    continue
                if route.get("action") == "drop":                   # (c) black-holed address
                    self._store.move(uuid, DROPPED, reason="route action=drop")
                    summary["dropped"] += 1
                    continue
                if route.get("action") == "file":                   # (d) policy, then deliver
                    bucket, reason, fields = self._file(route, packet)
                    self._store.move(uuid, bucket, reason=reason, fields=fields)
                    summary[{DELIVERED: "delivered", DROPPED: "dropped", HELD: "held"}[bucket]] += 1
                    continue
                raise ValueError(f"unknown route action {route.get('action')!r}")
            except Exception as exc:  # noqa: BLE001 — never block the queue; retry bounded, then dead-letter
                if self._record_failed_attempt(uuid, packet, exc):
                    summary["dead_lettered"] += 1
                else:
                    summary["failed"] += 1
        return summary

    def _record_failed_attempt(self, uuid: Any, packet: dict, exc: Exception) -> bool:
        """Count this packet's failed delivery attempt. Under the cap: re-spool it in `inbound/` with the
        bumped `attempts` (+ `last_error`) so the NEXT pass retries — returns False. At/over the cap: move
        it to the terminal `failed/` dead-letter (still visible + re-injectable) so it stops re-attempting
        forever — returns True. Best-effort: a store hiccup here just leaves the packet as-is for next pass."""
        from .store import FAILED
        try:
            attempts = int(packet.get("attempts") or 0) + 1
            if attempts >= _MAX_DELIVERY_ATTEMPTS:
                self._store.move(uuid, FAILED,
                                 reason=f"undeliverable after {attempts} attempts: {exc}")
                return True
            self._store.put_inbound(uuid, {**packet, "attempts": attempts, "last_error": str(exc)})
        except Exception:  # noqa: BLE001 — can't record → leave the packet untouched, retry next pass
            pass
        return False

    # ---- (d): the inbox policy, then the filing ---------------------------------------------------------

    def _file(self, route: dict, packet: dict) -> tuple:
        """`(bucket, reason, fields)` for a route whose action is `file`. The policy gate runs FIRST; only a
        `deliver` that needs no approval, to a PERSON, reaches `_deliver` (seal → file → anchor). Raises only
        where the pre-D2 drain raised (the principal book cannot be opened), so those packets keep the
        bounded retry; every policy-side error HOLDS instead."""
        from physical.email_route import EmailRouteError, route_target_kind
        from .store import DELIVERED, HELD

        try:
            kind = route_target_kind(route)
        except EmailRouteError as exc:
            return HELD, f"route target unknown: {exc}", {"needs_approval": True}
        if kind == "namespace":
            return self._namespace_gate(route, packet)
        book, principal_addr = self._open_principal_book(route, packet)
        bucket, reason, fields = self._policy_gate(book, packet, namespace=None)
        if bucket == HELD and fields.get("needs_approval"):
            fields = {**fields, **self._file_approval(packet, principal_addr, fields)}
        if bucket != DELIVERED:
            return bucket, reason, fields
        self._deliver(book, principal_addr, packet)
        return DELIVERED, None, fields

    def _agent(self, packet: dict) -> tuple:
        """`(bucket, reason, fields)` for a signed agent send (D3). The signature is re-verified from the stored
        packet first; one that does not verify is HELD and never offered for release. A namespace recipient is
        gated by its own policy and never filed; a person's principal book is opened (a failure there keeps the
        bounded retry, as for email) and the policy decides."""
        from .store import DELIVERED, HELD
        if verified_sender(packet, verify=self._send_verify) is None:
            return HELD, "agent send: the signature does not verify (or no verifier is wired)", {
                "needs_approval": False, "sender_basis": "signature does not verify"}
        recipient = packet.get("recipient")
        if is_namespace(recipient):
            return self._namespace_gate({"namespace": recipient}, packet)
        book, _addr = self._open_principal_book({"principal": recipient}, packet)
        bucket, reason, fields = self._policy_gate(book, packet, namespace=None)
        if bucket == HELD and fields.get("needs_approval"):
            fields = {**fields, **self._file_approval(packet, recipient, fields)}
        if bucket != DELIVERED:
            return bucket, reason, fields
        self._deliver_agent(book, recipient, packet)
        return DELIVERED, None, fields

    def _authenticate(self, packet: dict) -> tuple:
        """`(sender, basis, unauthenticated_from_values)` — the sender an inbox policy may be applied to. An agent
        send: the VERIFIED signer (Q5). Email: `postoffice.sender.authenticated_sender` (aligned DMARC)."""
        if packet.get("lane") == AGENT_LANE:
            sender = verified_sender(packet, verify=self._send_verify)
            return sender, ("chain signature" if sender else "agent signature does not verify"), []
        from .sender import authenticated_sender, unauthenticated_from_values
        sender, basis = authenticated_sender(packet)
        return sender, basis, unauthenticated_from_values(packet)

    def _sender_ref(self, packet: dict, sender: Optional[str]) -> str:
        """How a `deliver_message` request names the sender: the agent's chain address, or an HMAC of the
        authenticated email address under the deployment's secret. Raises ValueError when there is none to give
        (an unauthenticated email sender, or no secret configured)."""
        from physical.requests import email_sender_ref
        if packet.get("lane") == AGENT_LANE:
            if not sender:
                raise ValueError("the agent signature does not verify")
            return sender
        if not sender:
            raise ValueError("the email sender is not authenticated")
        if not self._sender_ref_secret:
            raise ValueError("no sender-reference secret is configured for email (POSTOFFICE_SENDER_REF_SECRET)")
        return email_sender_ref(sender, self._sender_ref_secret)

    def _open_requests(self) -> list:
        out: list = []
        for status in _OPEN_STATUSES:
            out.extend(r for r in (self._requests.list_requests(status=status) or [])
                       if isinstance(r, dict) and r.get("kind") == "deliver_message")
        return out

    def _file_approval(self, packet: dict, recipient: str, fields: dict) -> dict:
        """File the `deliver_message` request a held message waits on (D3), and return the fields that record it
        on the held packet. Idempotent: the request's created_at is the packet's `received_at` (stable), so a pass
        that filed it and then failed re-derives the SAME uuid, and an existing leaf is never re-filed (that would
        revert a decision already taken on it). A filing failure raises: the packet stays in `inbound/` for the
        bounded retry, so a held message is never left without its request silently."""
        if self._requests is None or not self._postoffice_address:
            return {"approval_request": None,
                    "approval_note": "no request book is wired: it stays held, and no request was filed"}
        from physical.requests import build_request, deliver_message_params
        sender, basis, _vals = self._authenticate(packet)
        if sender is None:
            # gate B2: an UNAUTHENTICATED sender never gets a console request — anyone can forge one. It stays in
            # held/ with its reason; the room's inbox view (D4) lists held packets from the spool, not the book.
            return {"approval_request": None,
                    "approval_note": f"the sender is not authenticated ({basis}): no request is filed; it stays "
                                     "held"}
        created_at = str(packet.get("received_at") or "")
        try:
            params = deliver_message_params(
                held_id=str(packet.get("uuid")), held_sha256=held_digest(packet), recipient=recipient,
                sender=self._sender_ref(packet, sender),
                lane=AGENT_LANE if packet.get("lane") == AGENT_LANE else "email")
            req = build_request("deliver_message", recipient, self._postoffice_address, created_at=created_at,
                                params=params)
        except ValueError as exc:
            # a message whose request cannot even be shaped (a route principal that is not an ss58, a packet
            # with no shardable received_at) stays HELD, never offered — it must not dead-letter as a failure
            return {"approval_request": None, "approval_note": f"no request could be filed: {exc}"}
        if self._requests.get_request(req["uuid"], created_at=created_at) is not None:
            return {"approval_request": req["uuid"], "approval_created_at": created_at}
        # gate B2: caps on OPEN requests, counted from the request book itself (its leaves' status), never a counter
        open_reqs = self._open_requests()
        for_recipient = sum(1 for r in open_reqs if r.get("target") == recipient)
        from_sender = sum(1 for r in open_reqs if (r.get("params") or {}).get("sender") == params["sender"])
        if for_recipient >= self._max_per_recipient:
            return {"approval_request": None,
                    "approval_note": f"{for_recipient} requests already wait for this recipient (the cap is "
                                     f"{self._max_per_recipient}): no request is filed; it stays held"}
        if from_sender >= self._max_per_sender:
            return {"approval_request": None,
                    "approval_note": f"{from_sender} requests from this sender already wait (the cap is "
                                     f"{self._max_per_sender}): no request is filed; it stays held"}
        self._requests.file_request(req, signer=self._signer, committed_at=_now())
        return {"approval_request": req["uuid"], "approval_created_at": created_at}

    def _policy_gate(self, book: Any, packet: dict, *, namespace: Optional[str]) -> tuple:
        """Apply the inbox policy held in `book` → `(bucket, reason, fields)`. `bucket` is DELIVERED only when
        the message may be filed now (a person route with no policy — today's behaviour — or `deliver` without
        approval); `fields` then records which decision let it in. Otherwise DROPPED or HELD. Fails CLOSED:
        any error reading or applying the policy holds.

        A sender the post office could not authenticate is checked against `deny` ONLY, over every From value
        (raw fields and decoded): a denied one is dropped, naming the entry. It is never matched against
        `allow` (the raw string is not proof of anything)."""
        from physical.inbox_policy import INBOX_POLICY_YTYPE, decide, deny_match, read_policy
        from .store import DELIVERED, DROPPED, HELD

        held = lambda reason, **f: (HELD, reason, {"needs_approval": True, **f})  # noqa: E731
        try:
            policy = read_policy(book)
        except Exception as exc:  # noqa: BLE001 — an unreadable policy never lets mail through
            return held(f"inbox policy unreadable: {exc}")
        if policy is None:
            if namespace is not None:
                return held(f"namespace {namespace} inbox has no policy")
            if packet.get("lane") == AGENT_LANE:
                # D3: `decide(None, …)` is deliver WITH approval; only the email lane keeps its pre-D2 delivery
                sender, basis, _v = self._authenticate(packet)
                return held("needs approval: no inbox policy", policy_outcome="deliver", policy_reason="no policy",
                            policy_sender=sender, sender_basis=basis)
            return DELIVERED, None, {"policy_outcome": "deliver", "policy_reason": "no policy"}
        if not isinstance(policy, dict) or policy.get("ytype") != INBOX_POLICY_YTYPE:
            return held("inbox policy malformed: /inbox/policy.yobj is not an inbox_policy record")
        try:
            sender, basis, from_values = self._authenticate(packet)
            if sender is None and policy.get("mode") != "off":
                for value in from_values:
                    entry = deny_match(policy.get("deny"), value)
                    if entry:
                        return DROPPED, f"inbox policy: deny {entry} (sender not authenticated)", {
                            "needs_approval": False, "policy_outcome": "drop", "policy_reason": f"deny {entry}",
                            "policy_sender": None, "sender_basis": basis}
            d = decide(policy, sender)
        except Exception as exc:  # noqa: BLE001
            return held(f"inbox policy could not be applied: {exc}")
        fields = {"needs_approval": d.needs_approval, "policy_outcome": d.outcome, "policy_reason": d.reason,
                  "policy_sender": sender, "sender_basis": basis}
        if d.outcome == "drop":
            return DROPPED, f"inbox policy: {d.reason}", fields
        if d.outcome == "deliver" and not d.needs_approval:
            if namespace is None:
                return DELIVERED, None, fields
            return HELD, (f"inbox policy: {d.reason}; namespace delivery is not built yet (D2 holds it: "
                          f"deliver_email seals only to a verified principal's enc_key)"), fields
        if d.outcome == "deliver":
            return HELD, f"needs approval: {d.reason}", fields
        if d.outcome == "hold":
            if sender is None:
                return HELD, f"inbox policy: sender not authenticated ({basis})", fields
            return HELD, f"inbox policy: {d.reason}", fields
        return HELD, f"inbox policy: unknown outcome {d.outcome!r}", {**fields, "needs_approval": True}

    def _namespace_gate(self, route: dict, packet: dict) -> tuple:
        """A namespace route: read the policy in the namespace's own book and apply it. Never files (see the
        module doc) — the result is always `dropped/` or `held/`; a namespace that cannot be resolved or read
        holds."""
        from .store import DELIVERED, HELD
        ns = route.get("namespace")
        try:
            book = self._open_namespace_book(ns)
        except Exception as exc:  # noqa: BLE001
            return HELD, f"namespace {ns} inbox unreadable: {exc}", {"needs_approval": True}
        bucket, reason, fields = self._policy_gate(book, packet, namespace=ns)
        if bucket == DELIVERED:               # unreachable for a namespace (the gate holds); never file one
            return HELD, "namespace delivery is not built yet", {**(fields or {}), "needs_approval": True}
        return bucket, reason, fields

    def _open_namespace_book(self, namespace: Any) -> Any:
        """The namespace's own book, loaded at its anchored root — resolved from the custodian's ACTIVE
        `namespace_registration` for that path. Raises when there is none or it has no anchored root."""
        regs = [r for r in self._inventory.list_namespace_registrations()
                if r.get("path") == namespace and r.get("status", "active") == "active"]
        if len(regs) != 1:
            raise ValueError(f"{len(regs)} active namespace registrations for {namespace!r}")
        channel, book_uuid = regs[0].get("channel_id"), regs[0].get("book_uuid")
        book = self._stack.open_book(book_uuid, channel, key=self._stack.key_for(book_uuid))
        root = self._stack.mnembook.channel_custodian_metadata(channel)
        if not root:
            raise ValueError(f"namespace book {book_uuid} has no anchored root yet")
        book.load(root)
        return book

    def _open_principal_book(self, route: dict, packet: dict) -> tuple:
        """`(book, principal_addr)` — the operator's principal book loaded at its anchored root (as
        `ResponseDeliverer`). READS only. Raises on any plumbing failure (the caller leaves the packet
        spooled for the bounded retry, exactly as before D2)."""
        from content.book_id import book_uuid as _canonical_book_uuid

        principal_addr = route.get("principal")
        received_at = packet.get("received_at") or ""
        if not principal_addr or len(received_at) < 10:
            raise ValueError("route has no principal, or the packet has no shardable received_at")

        pc = self._stack.mnembook.principal_channel_of(principal_addr)
        if not pc:
            raise ValueError(f"no principal channel for {principal_addr}")
        their_uuid = _canonical_book_uuid(self._stack.mnembook.genesis_hash(), pc)
        their_key = self._stack.key_for(their_uuid)                 # custodian created their book → holds key
        book = self._stack.conversation_book(their_uuid, pc, key=their_key)
        root = self._stack.mnembook.channel_custodian_metadata(pc)
        if not root:
            raise ValueError(f"principal book {their_uuid} has no anchored root yet")
        book.load(root)
        return book, principal_addr

    def _deliver(self, book: Any, principal_addr: str, packet: dict) -> str:
        """Seal the body to the operator's verified enc_key, file the PUBLIC `email` leaf, and anchor — the
        ONLY writer in the drain, reached only after the policy gate let the message through. Raises on any
        gate/plumbing failure (the caller leaves the packet spooled)."""
        from content import envelope
        from content.keydelivery import deliverable_enc_key

        received_at = packet.get("received_at") or ""
        principal = _find_principal(book)
        if principal is None:
            raise ValueError("no principal yObj to verify against")

        # Gate + seal to the operator's VERIFIED enc_key (deliver_email re-gates for defense in depth).
        enc_key = deliverable_enc_key(principal, principal_addr, verify=self._verify)
        if enc_key is None:
            raise envelope.EmailDeliveryError(
                f"principal {principal_addr} not deliverable (unverified / no enc_key) — defer")

        uuid = packet["uuid"]
        # The sender/recipient ADDRESSES ride INSIDE the sealed body (never the cleartext leaf) alongside the
        # subject + body — a public email leaf must not expose who mailed whom.
        body_doc = {"subject": packet.get("subject"), "text": packet.get("text"),
                    "html": packet.get("html"), "to": packet.get("envelope_to") or "",
                    "from": packet.get("from") or "", "envelope_from": packet.get("envelope_from") or "",
                    "headers_subset": packet.get("headers_subset") or {}}
        # Seal to the verified PRINCIPAL RECORD, never the bare 32-byte key (build plan N3b): mnem-core chooses
        # the scheme from its `enc_keys[]` (v2 to the PQ-seed hybrid key, v1 only to a principal with no
        # qualifying hybrid key) and refuses v1 to a principal carrying a PQ-seed entry. A refusal defers.
        from content.keydelivery import KeyDeliveryError
        try:
            sealed = envelope.seal_email_body(body_doc, principal, context=envelope.email_context(uuid))
        except KeyDeliveryError as exc:
            raise envelope.EmailDeliveryError(
                f"principal {principal_addr} cannot be sealed v2 and is never sealed v1 — defer: {exc}") from exc
        quarantined = (packet.get("verdicts") or {}).get("dmarc") == "fail"
        record = envelope.build_email_record(
            uuid=uuid, received_at=received_at,
            verdicts=packet.get("verdicts") or {}, quarantined=quarantined,
            message_id_hash=packet.get("message_id_hash") or "",
            sealed_body=sealed["sealed_body"], wrapped_key=sealed["wrapped_key"],
            scheme=sealed.get("scheme"))

        committed_at = _now()
        if book.has_path(envelope.email_path(received_at, uuid)):
            return envelope.email_path(received_at, uuid)      # filed already (a release retried after it landed)
        path = envelope.deliver_email(book, principal, record, principal_address=principal_addr,
                                      verify=self._verify, signer=self._signer, committed_at=committed_at)
        book.anchor(signer=self._signer, committed_at=committed_at)
        return path

    def _deliver_agent(self, book: Any, recipient: str, packet: dict) -> str:
        """File a signed agent message — the sender's sealed `mail` yObj — into the recipient's principal book at
        `/inbox/<YYYY-MM>/<DD>/<uuid>.yobj`, and anchor. Gated like email on a VERIFIED principal with an enc_key
        (raises → defer). Idempotent: a leaf already at that path is not filed again. Returns the path."""
        from content import envelope
        from content.keydelivery import deliverable_enc_key
        from content.keydelivery import carries_pq_seed_entry
        from content.mail import MAIL_LOCAL_TYPE, MAIL_YTYPE

        principal = _find_principal(book)
        if principal is None or deliverable_enc_key(principal, recipient, verify=self._verify) is None:
            raise envelope.EmailDeliveryError(
                f"principal {recipient} not deliverable (unverified / no enc_key) — defer")
        yobj = build_agent_mail(packet)
        if carries_pq_seed_entry(principal) and not _agent_wrap_v2(yobj, recipient):
            # fail closed (design PD1, build plan N3b): a recipient carrying a PQ-seed key is never handed a v1 wrap
            raise envelope.EmailDeliveryError(
                f"refused: the message to {recipient} is not wrapped v2, but {recipient} carries a PQ-seed "
                f"encryption key and is never sealed v1; the sender must seal to their principal — defer")
        path = agent_mail_path(packet["sent_at"], yobj["uuid"])
        if book.has_path(path):
            return path
        committed_at = _now()
        book.define_type(MAIL_LOCAL_TYPE, signer=self._signer)
        book.file_record(yobj, path, signer=self._signer, ytype=MAIL_YTYPE)
        book.anchor(signer=self._signer, committed_at=committed_at)
        return path

    # ---- D3: the way out of held/ -------------------------------------------------------------------------

    def _check_request(self, held_id: str, request: Any) -> dict:
        from physical.requests import _validate_deliver_message_params
        if not isinstance(request, dict) or request.get("kind") != "deliver_message":
            raise ReleaseRefused("not a deliver_message request")
        params = request.get("params")
        try:
            _validate_deliver_message_params(params, request.get("target"))
        except ValueError as exc:
            raise ReleaseRefused(f"the request is malformed: {exc}") from None
        if params["held_id"] != held_id:
            raise ReleaseRefused("the request points at another held message")
        if not request.get("uuid"):
            raise ReleaseRefused("the request has no uuid")
        return params

    def _held_recipient(self, packet: dict) -> Optional[str]:
        """The PERSON a held packet is for, re-derived now: an agent packet's signed recipient; an email packet's
        CURRENT person route. None for a namespace or an address that no longer routes to a person."""
        if packet.get("lane") == AGENT_LANE:
            r = packet.get("recipient")
            return None if is_namespace(r) else r
        from physical.email_route import EmailRouteError, route_target_kind
        route = self._inventory.route_for_address(packet.get("envelope_to") or "")
        if not route or route.get("action") != "file":
            return None
        try:
            if route_target_kind(route) != "principal":
                return None
        except EmailRouteError:
            return None
        return route.get("principal")

    def release_held(self, held_id: str, *, request: dict, auto: bool = False) -> dict:
        """RELEASE one held message because `request` (a `deliver_message`) was approved — by the custodian, or
        (`auto=True`) by the autoapprover's narrow rule. EVERY check runs before any write; a refusal raises
        `ReleaseRefused` and leaves the message held:

          the request is a well-formed deliver_message pointing at `held_id`; the message is in `held/` (else: a
          release already done by THIS request answers `already_released` and delivers nothing; anything else is
          refused); its bytes hash to the request's `held_sha256`; its lane and its recipient (re-derived now) are
          the request's, and the recipient is a person; the sender re-authenticates (agent: the signature;
          email: aligned DMARC, or the deny-only check for an unauthenticated one) and is the request's sender;
          the recipient's CURRENT policy reads (unreadable or malformed → refused).

        A policy that NOW drops the sender CANCELS the release: the message moves to `dropped/` and
        `{"status": "dropped"}` comes back. With `auto=True` it also requires the policy to say `auto_deliver`
        exactly true, the sender to be AUTHENTICATED, and to be on `allow` by an explicit entry (`open` mode alone
        is not enough). Then it CLAIMS the packet (`held/` → `releasing/`, so a drop landing meanwhile finds nothing
        to drop and a message is never filed while the spool says dropped), files it (seal → file → anchor, as the
        drain does) and moves it to `delivered/` with the request's uuid and how it was released (`auto` or
        `by_hand`: plan Q4's "held, never delivered" means never AUTOMATICALLY — a custodian's approval may deliver
        an unlisted sender, and the packet says so). A failed filing puts the claim back in `held/`. A claim left
        by a crash is resumed by the SAME request. Returns `{"status": "delivered", "path"}`."""
        from physical.inbox_policy import INBOX_POLICY_YTYPE, allow_match, decide, deny_match, read_policy
        from .store import DELIVERED, DROPPED, HELD, RELEASING

        params = self._check_request(held_id, request)
        src = HELD
        packet = self._store.get(HELD, held_id)
        if packet is None:
            done = self._store.get(DELIVERED, held_id)
            if done is not None and done.get("released_by_request") == request["uuid"]:
                return {"status": "already_released", "path": done.get("delivered_path")}
            claimed = self._store.get(RELEASING, held_id)
            if claimed is None or claimed.get("claimed_by_request") != request["uuid"]:
                raise ReleaseRefused("the message is not held (released or dropped already, or never held)")
            packet, src = claimed, RELEASING                 # this request's own earlier release stopped half way
        if held_digest(packet) != params["held_sha256"]:
            raise ReleaseRefused("the held message's bytes do not match the request's sha256 (changed since filing)")
        lane = AGENT_LANE if packet.get("lane") == AGENT_LANE else "email"
        if lane != params["lane"]:
            raise ReleaseRefused("the request names another lane")
        recipient = self._held_recipient(packet)
        if recipient is None:
            raise ReleaseRefused("nothing is released to a namespace, or to an address that no longer routes to a "
                                 "person")
        if recipient != params["recipient"]:
            raise ReleaseRefused("the request names another recipient")
        sender, basis, from_values = self._authenticate(packet)
        if lane == AGENT_LANE and sender is None:
            raise ReleaseRefused("the agent signature does not verify")
        try:
            ref = self._sender_ref(packet, sender)
        except ValueError as exc:
            raise ReleaseRefused(f"no request can release this message: {exc}") from None
        if ref != params["sender"]:
            raise ReleaseRefused("the request names another sender")
        try:
            book, _addr = self._open_principal_book({"principal": recipient}, packet)
        except Exception as exc:  # noqa: BLE001
            raise ReleaseRefused(f"the recipient's principal book cannot be opened: {exc}") from None
        try:
            policy = read_policy(book)
        except Exception as exc:  # noqa: BLE001
            raise ReleaseRefused(f"the inbox policy is unreadable: {exc}") from None
        if policy is not None and (not isinstance(policy, dict) or policy.get("ytype") != INBOX_POLICY_YTYPE):
            raise ReleaseRefused("the inbox policy is malformed")

        # the release-time re-check: a policy that NOW drops the sender cancels the release
        dropped_by = None
        d = None
        if policy is not None:
            if sender is None:
                if policy.get("mode") == "off":
                    dropped_by = "off"
                else:
                    dropped_by = next((f"deny {e}" for e in (deny_match(policy.get("deny"), v)
                                                             for v in from_values) if e), None)
            else:
                d = decide(policy, sender)
                if d.outcome == "drop":
                    dropped_by = d.reason
        if dropped_by is not None:
            if not self._store.move_from(src, DROPPED, held_id,
                                         reason=f"release cancelled: the inbox policy now drops the sender "
                                                f"({dropped_by})",
                                         fields={"released_by_request": request["uuid"]}):
                raise ReleaseRefused("the message left the spool bucket meanwhile")
            return {"status": "dropped", "reason": f"the inbox policy now drops the sender ({dropped_by})"}

        if auto:
            if policy is None:
                raise ReleaseRefused("auto: the recipient has no inbox policy")
            if policy.get("auto_deliver") is not True:
                raise ReleaseRefused("auto: the recipient's policy does not say auto_deliver")
            if sender is None:
                raise ReleaseRefused(f"auto: the sender is not authenticated ({basis})")
            if not allow_match(policy.get("allow"), sender):
                raise ReleaseRefused("auto: the sender is not on the policy's allow list (open mode alone is not "
                                     "enough)")
            if d is None or d.outcome != "deliver" or d.needs_approval:
                raise ReleaseRefused("auto: the policy does not deliver this sender without approval")

        # CLAIM it before anything is filed (gate L3): a drop that lands from here on finds nothing in held/
        if src == HELD and not self._store.move_from(HELD, RELEASING, held_id, fields={
                "claimed_by_request": request["uuid"], "claimed_at": _now()}):
            raise ReleaseRefused("the message left held/ meanwhile (dropped, or released by another approval)")
        try:
            if lane == AGENT_LANE:
                path = self._deliver_agent(book, recipient, packet)
            else:
                path = self._deliver(book, recipient, packet)
        except Exception as exc:  # noqa: BLE001 — nothing anchored: the claim goes back, the request stays open
            self._store.move_from(RELEASING, HELD, held_id)
            raise ReleaseRefused(f"delivery failed: {exc}") from None
        if not self._store.move_from(RELEASING, DELIVERED, held_id, fields={
                "released_by_request": request["uuid"], "released_at": _now(), "delivered_path": path,
                "release": "auto" if auto else "by_hand"}):
            raise ReleaseRefused("filed, but the release claim was lost from the spool: look at releasing/")
        return {"status": "delivered", "path": path}

    def drop_held(self, held_id: str, *, request: dict, reason: str = "") -> dict:
        """A REJECTED `deliver_message`: move the held message to `dropped/`, stamped with the request's uuid. Not
        held any more → `{"status": "not_held"}` and nothing changes."""
        from .store import DROPPED, HELD
        params = self._check_request(held_id, request)
        packet = self._store.get(HELD, held_id)
        if packet is None:
            return {"status": "not_held"}           # released, being released, or dropped already: nothing to drop
        if held_digest(packet) != params["held_sha256"]:
            raise ReleaseRefused("the held message's bytes do not match the request's sha256: not dropped")
        moved = self._store.move_from(HELD, DROPPED, held_id,
                                      reason=f"rejected by the custodian{': ' + reason if reason else ''}",
                                      fields={"released_by_request": request["uuid"]})
        return {"status": "dropped" if moved else "not_held"}
