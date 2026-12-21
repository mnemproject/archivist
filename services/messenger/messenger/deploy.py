"""Cold-start wiring — bind the messenger app's injected seams to a live deployment `Stack`.

`create_app` takes four callables so the app is testable with fakes: `verify` (sr25519), `resolve_enc_key`
(address → X25519 pub, via the principal book), `anchor` (file-then-anchor, returning whether it landed on
chain), and `roster` (membership policy). This module constructs them from a `Stack` + the messages book,
holding the operator `signer` and the book `key` (from Secret Manager in production, never in the image).

The one security-critical piece is `make_anchor`: it enforces the `done ⟺ landed` invariant (PR #77) — a
send is only acknowledged once the book's new root has actually landed on the live chain, so a member is
never told a message was delivered when it isn't reachable from the chain.
"""
from __future__ import annotations

import os
import time as _time

from typing import Any, Callable, Optional

from content import principal as _principal

from .app import create_app
from .roster import build_roster


def substrate_verify(address: str, message: str, signature_hex: str) -> bool:
    """The real sr25519 gate — `Keypair(ss58_address=addr).verify(msg, sig)`. Imported lazily so unit
    tests (which inject a fake verify) need no substrate-interface."""
    from substrateinterface import Keypair
    return bool(Keypair(ss58_address=address).verify(message, signature_hex))


def make_resolve_enc_key(*, principal_channel_of: Callable[[str], "Optional[int]"],
                         read_principal: Callable[[int], "Optional[dict]"],
                         verify: Callable[[str, Any, str], bool]) -> Callable[[str], "Optional[bytes]"]:
    """address → its verified X25519 public enc_key (raw bytes), or None if the address has no resolvable,
    co-signature-verified principal / enc_key. Reuses `content.principal.find_principal` (the same resolver
    the rest of mnem uses), so an unverifiable principal yields no key (unreachable, not spoofable)."""
    def resolve(address: str) -> "Optional[bytes]":
        p = _principal.find_principal(address, principal_channel_of=principal_channel_of,
                                      read_principal=read_principal, verify=verify)
        hexk = (p or {}).get("enc_key")
        return bytes.fromhex(hexk) if hexk else None
    return resolve


def make_resolve_recipient(*, principal_channel_of: Callable[[str], "Optional[int]"],
                           read_principal: Callable[[int], "Optional[dict]"],
                           verify: Callable[[str, Any, str], bool]) -> Callable[[str], "Optional[dict]"]:
    """address → `{enc_key, enc_keys[]}` from its VERIFIED principal (the same resolver as `make_resolve_enc_key`),
    or None. `enc_keys` is what lets a member seal v2 to a post-quantum recipient (build plan N3b)."""
    def resolve(address: str) -> "Optional[dict]":
        p = _principal.find_principal(address, principal_channel_of=principal_channel_of,
                                      read_principal=read_principal, verify=verify)
        if not p or not p.get("enc_key"):
            return None
        # `enc_keys` is ALWAYS a list ([] for a classical member), so a client can tell "no hybrid key" from a
        # service that does not say
        return {"enc_key": p["enc_key"], "enc_keys": list(p["enc_keys"]) if isinstance(p.get("enc_keys"), list) else []}
    return resolve


def make_anchor(stack: Any, book: Any, book_uuid: str, channel_id: int, signer: Any) -> Callable[[str], bool]:
    """file-then-anchor: anchor the book's new root ONCE and confirm the live chain root advanced to it
    (`done ⟺ landed`). Returns False if the anchor did not land OR the chain root does not match the book
    root — the caller (`/send`, `/mark-read`) then returns 503 and the client retries (idempotent).

    The CAS base is PINNED to the root this server's tree is known to extend (captured at build time,
    advanced on every landed anchor) — never read at anchor time. A mailbox book can have a SECOND writer
    (the post-office relay drain); with an anchor-time base, a deposit racing that drain would silently
    CLOBBER its root (the stale-base lost-write class). Pinned, the race HALTs instead: we reload the
    book to the drain's fresh root and return False (503) — the client's idempotent retry re-deposits
    onto the fresh tree and the next anchor lands. Both writes survive."""
    state = {"base": book.root_kuri or ""}   # the root the in-memory tree extends (the CAS base)

    def anchor(committed_at: str) -> bool:
        res = stack.anchor_book(book_uuid, channel_id, signer=signer, committed_at=committed_at,
                                from_root=state["base"])
        if getattr(res, "halted", False):
            # another writer (the relay drain) advanced the chain past our base: rebase to THEIR root
            # and refuse — the 503 retry re-applies the deposit on the fresh tree. Never clobber.
            live = stack.mnembook.channel_custodian_metadata(channel_id)
            if live:
                book.load(live)
                state["base"] = live
            return False
        if not getattr(res, "landed", False):
            return False
        state["base"] = getattr(res, "root_kuri", None) or state["base"]
        return stack.mnembook.channel_custodian_metadata(channel_id) == book.root_kuri
    return anchor


def build_app(stack: Any, *, book: Any, key: bytes, book_uuid: str, channel_id: int, signer: Any,
              roster_spec: str, verify: Callable[[str, Any, str], bool] = substrate_verify,
              notify: Any = None, now: Callable[[], float] = _time.time):
    """Assemble the live messenger app over a deployment `Stack`. `roster_spec` is the policy string
    (open / channel_actants:<N> / channel_members:<N> / chain_whitelist / closed). Chain reads come off
    `stack.mnembook`; principal resolution off `stack.inventory`.

    `notify` (optional) is the webhook deliverer `(url, secret, payload) -> None`. It has no env wiring
    yet, so a deployment gets the poll baseline — but it is a PARAMETER now, because it was not one
    before: `create_app` accepted `notify`, this assembly never passed it, and nothing else assembles
    the service, so `POST /hooks` was mounted in every deployment with no path by which a notice could
    ever be delivered. That route now mounts only when this argument is wired."""
    mnembook = stack.mnembook
    roster = build_roster(roster_spec, read_actants=mnembook.channel_actants,
                          read_listeners=mnembook.channel_listeners,
                          is_whitelisted=mnembook.is_node_in_scribe_set, now=now)
    resolve_enc_key = make_resolve_enc_key(principal_channel_of=mnembook.principal_channel_of,
                                           read_principal=stack.inventory.read_principal, verify=verify)
    resolve_recipient = make_resolve_recipient(principal_channel_of=mnembook.principal_channel_of,
                                               read_principal=stack.inventory.read_principal, verify=verify)
    anchor = make_anchor(stack, book, book_uuid, channel_id, signer)
    return create_app(book, key=key, signer=signer, roster=roster, verify=verify,
                      resolve_enc_key=resolve_enc_key, anchor=anchor, notify=notify, now=now,
                      resolve_recipient=resolve_recipient)


def live_app():
    """Production wiring, mirroring `ops/timeline.py::_build_stack_from_env`: build the deployment `Stack`,
    load the messages book (the operator is its SOLE actant → configurator == signer), and assemble the
    app over it. Uvicorn serves this as `--factory messenger.deploy:live_app`. Env:

      MNEM_RPC                     the chain RPC url
      MNEM_OPERATOR_MNEMONIC       the operator key — the messages book's sole actant AND the signer
      MESSENGER_BOOK_UUID          the messages book uuid
      MESSENGER_CHANNEL_ID         its channel id (the operator-only-actant channel)
      MESSENGER_ROSTER             the roster policy (default `closed` — safe until configured)
      MNEM_CLOUD_STORE_REF         gs://bucket[/prefix] for a cloud-authoritative deployment (else local)
      MNEM_STORE_DIR / MNEM_INDEX_DB          local store + index paths (local mode)
      MNEM_KEYRING_PATH | MNEM_CONTENT_KEY_HEX  the book content key (keyring preferred; never baked in)

    Nothing here is a secret in the image — keys arrive from Secret Manager / the mounted keyring at boot.
    """
    from mnembook.client import dial_substrate
    from substrateinterface import Keypair

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content import message as _message
    from content.keyring import KeyRing

    rpc = os.environ["MNEM_RPC"]
    book_uuid = os.environ["MESSENGER_BOOK_UUID"]
    channel_id = int(os.environ["MESSENGER_CHANNEL_ID"])
    roster_spec = os.environ.get("MESSENGER_ROSTER", "closed")
    owner_kp = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    # Dial through the stale-socket armor, never a bare SubstrateInterface: this `si` lives for the
    # whole Cloud Run instance, and one idle-dropped websocket would wedge every later chain read
    # permanently (rationale in `mnembook.client.dial_substrate`'s docstring).
    si = dial_substrate(rpc)

    cloud_ref = os.environ.get("MNEM_CLOUD_STORE_REF")
    if cloud_ref:
        cfg = default_config("cloud", chain_url=rpc, cloud_store_ref=cloud_ref,
                             index_db_path=os.environ.get("MNEM_INDEX_DB", "./msg-index.db"),
                             inventory_channel_id=channel_id, inventory_book_uuid=book_uuid)
    else:
        cfg = default_config("local", storage_dir=os.environ.get("MNEM_STORE_DIR", "./msg-store"),
                             index_db_path=os.environ.get("MNEM_INDEX_DB", "./msg-index.db"),
                             inventory_channel_id=channel_id, inventory_book_uuid=book_uuid)
    keyring_path = os.environ.get("MNEM_KEYRING_PATH")
    if keyring_path:
        stack = build_stack(cfg, chain_client=si, keyring=KeyRing.load(keyring_path))
    else:
        stack = build_stack(cfg, chain_client=si,
                            content_key=bytes.fromhex(os.environ["MNEM_CONTENT_KEY_HEX"]))

    book = stack._book(book_uuid, channel_id)
    key = stack.key_for(book_uuid)
    _message.define_message_types(book, key=key, signer=owner_kp)   # idempotent — no-op once defined
    return build_app(stack, book=book, key=key, book_uuid=book_uuid, channel_id=channel_id,
                     signer=owner_kp, roster_spec=roster_spec)
