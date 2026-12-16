"""mnem custodian-toolbox — the single shared registry of deterministic fulfilment tools.

The toolbox is a LIBRARY, not a service: a registry of `@tool(kind)` functions that perform the
custodian's deterministic acts (seat a joiner, create a book, grant a seat, file a request
response, ...) given an injected `ToolContext` (chain + signer + stack). Three callers share the
one registry, so their behavior never drifts:

  * the AUTOAPPROVER loop (auto-fulfils delegable kinds),
  * the intelligent CUSTODIAN loop / `mnem-request-loop` (uses the toolbox; GROWS it when a tool is
    missing — the graduation mechanism: add a new `@tool` here and ship it, never improvise),
  * the custodian CONSOLE, via the mnem-cloud `mnem-toolbox` HTTP wrapper.

The library resolves NO secrets and builds NO signer (that stays in the CALLER), so it depends only
on the archivist runtime (bootstrap / content / physical / mnembook) — never on `mnem_contracts`,
Secret Manager, or FastAPI. Design: mnem-cloud `docs/unified-custodian-toolbox-build-plan.md`."""
from .context import ToolContext, connect_chain, keypair_from_mnemonic
from .livestack import LiveStack, build_live_stack
from .registry import TOOLS, ToolNotFound, dispatch, tool

__all__ = [
    "ToolContext", "connect_chain", "keypair_from_mnemonic",
    "LiveStack", "build_live_stack",
    "TOOLS", "ToolNotFound", "dispatch", "tool",
]
