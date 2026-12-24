"""`ToolContext` — what a tool runs against, and the light helpers to build its live parts.

A tool takes an injected `ToolContext` carrying a chain client + signer and (for book-writing
tools) a built `Stack`. CALLERS build the context — the mnem-cloud HTTP wrapper, the autoapprover
loop, and the intelligent custodian loop each construct a `ToolContext` and hand it to `dispatch`.

The library NEVER resolves secrets and NEVER decides where the signer comes from: `resolve_secret`
(env vs Secret Manager) lives in `mnem_contracts`, which is a mnem-cloud package the archivist
runtime does not have. So the caller resolves the mnemonic and passes it to `keypair_from_mnemonic`
(or injects an already-built signer). This keeps the toolbox dependency-clean: archivist runtime
only (bootstrap / content / physical / mnembook), no `mnem_contracts` / Secret Manager / FastAPI.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

SS58_FORMAT = 42


@dataclass
class ToolContext:
    """The injected runtime a tool executes against.

    - `chain`  — a `mnembook.cloud_chain.CloudChain` (or a fake in tests). Chain tools use it.
    - `signer` — an sr25519 `Keypair` (or a fake). The custodian/sudo key for the deployment; the
      library never builds it from a secret — the caller injects it.
    - `stack`  — a `bootstrap` `Stack` for book-writing tools (provision/file/anchor). Built by the
      caller (the wrapper builds one from env; the autoapprover injects its existing stack).
    - `config` — optional bag of non-secret runtime values a tool may need (deployment coordinates,
      index/media/relay URLs, keyring path, store ref). Plain data, never a secret VALUE.
    """

    chain: Any = None
    signer: Any = None
    stack: Any = None
    config: Any = None
    # OPTIONAL second signer for a deployment whose sudo key ≠ custodian key (imported/BYO tenant):
    # the SUDO key, used only for the participation-gate acts that are genuinely sudo (scribe_add's Root
    # call + fund's balance issuance). Custodian/book ops keep using `signer`. None ⇒ collapsed (founded)
    # model, where `signer` is both.
    sudo_signer: Any = None
    # SUDO IS PARKED HERE (decision 11): this hand never holds the sudo key. A sudo step then goes only to a
    # parking `sudo_signer` (custodian_toolbox.sudo_acts.ParkingSigner), and is refused when there is none;
    # it never falls back to the custodian `signer`. False ⇒ today's behaviour (hosted, collapsed keys).
    sudo_parked: bool = False
    # EVERY KEY THIS HAND HOLDS, by ss58 — the custodian key, the sudo key, and any CONFIGURATOR keys the
    # deployment entrusted to it (a session runtime key, a project's runtime key). The pallet lets exactly
    # one address sign a channel's ACL adds: `channel.configurator`. On a founded tenant that is the
    # custodian for every book; on an imported one it need not be (mummai ch10 is configured by the session
    # runtime key), and a grant signed by the wrong key is CallForbidden. A tool that seats resolves the
    # configurator to a key HERE, or refuses naming it. The caller fills this; empty ⇒ `signer` only.
    signers: dict = field(default_factory=dict)
    # THE SERVICE COPIES' SEAMS (namespaces-and-services §4/§8). `service_copies` is the host's
    # `bootstrap.correspondence_delivery.DeploymentDeliverer`; `deliver_deployment` is its `try_deliver`. A deploy,
    # stop, resume or retire re-delivers a service's copy through the second; a seat made by this hand catches the
    # newly seated actant up through the first. Absent (None) ⇒ nothing is delivered and the act still happens.
    service_copies: Any = None
    deliver_deployment: Any = None
    # THE CONCIERGE'S DOOR (`tools.concierge_chores.ConciergeDoor`): its address and the chores bearer, resolved by the
    # caller. None ⇒ the two chores tools answer that this hand is not connected to one.
    concierge: Any = None

    def signer_for(self, address: Any) -> Any:
        """The keypair this hand holds for `address`, or None. `signer` and `sudo_signer` count without
        being listed, so a caller that filled nothing still resolves the custodian's own channels."""
        if not address:
            return None
        for kp in (self.signer, self.sudo_signer, *self.signers.values()):
            if kp is not None and getattr(kp, "ss58_address", None) == address:
                return kp
        return self.signers.get(address)


def connect_chain(rpc: str) -> Any:
    """Open a `CloudChain` over `rpc` (auto_sign). Lazy `mnembook` import — archivist dep only, so
    importing this module stays light and offline-testable (tests inject a fake chain instead)."""
    if not rpc:
        raise RuntimeError("connect_chain: no chain RPC")
    from mnembook.cloud_chain import CloudChain  # noqa: PLC0415 — live-only, intentionally lazy

    return CloudChain.connect(rpc)


def keypair_from_mnemonic(mnemonic: str) -> Any:
    """Build the sr25519 signer from a mnemonic the CALLER already resolved (env or Secret Manager
    — the library does not resolve secrets). Lazy `substrateinterface` import. The seed is never
    logged and never leaves the caller's process."""
    if not mnemonic:
        raise RuntimeError("keypair_from_mnemonic: no mnemonic")
    from substrateinterface import Keypair  # noqa: PLC0415 — live-only, intentionally lazy

    return Keypair.create_from_mnemonic(mnemonic, ss58_format=SS58_FORMAT)


def build_context(*, chain: Any = None, signer: Any = None, stack: Any = None,
                  config: Optional[Any] = None) -> ToolContext:
    """Convenience constructor — a named-arg builder for a `ToolContext` (mirrors how callers
    assemble one so the shape is documented in one place)."""
    return ToolContext(chain=chain, signer=signer, stack=stack, config=config)
