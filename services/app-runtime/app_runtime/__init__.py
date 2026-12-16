"""mnem application-runtime harness — the enforced §4/§6 backbone of docs/mnem-application-runtime.md.

The reusable pieces a book-as-CODE app server needs so its own actant key (a capability amplifier) cannot
be turned into a public write-anything hole:

  • params.RuntimeGate's per-kind params registry — closed shape + closed-vocab, ingress + decision-time.
  • nonce.NonceStore — required replay defense (in-memory / sqlite).
  • effects.EffectOutbox — external side-effects, effect-after-anchor, at-least-once, idempotency-keyed.
  • gate.RuntimeGate — the sanitization contract in one place (authenticate → authority → params → replay
    → vocab recheck → entitlement), with a UNIFORM rejection (no oracle).

NB: `app_runtime` here is the RUNTIME HARNESS (this service). The `app_runtime` yType/descriptor — the config
that binds code book + data books + runtime identity — is `physical.app_runtime` (a different import root).
"""
from .effects import (DELIVERED, FAILED, PENDING, EffectOutbox, EffectTask, InMemoryEffectOutbox,
                      SqliteEffectOutbox, deliver_pending)
from .gate import (ApiCredential, Authn, AuthorizedIntent, Intent, R3Credential, Rejected, RuntimeGate,
                   api_key_authenticator, intent_kuri, r3_authenticator)
from .nonce import InMemoryNonceStore, NonceStore, SqliteNonceStore, now_seconds
from .params import Field, ParamsError, ParamsRegistry, ParamsSpec

__all__ = [
    "ParamsRegistry", "ParamsSpec", "Field", "ParamsError",
    "NonceStore", "InMemoryNonceStore", "SqliteNonceStore", "now_seconds",
    "EffectTask", "EffectOutbox", "InMemoryEffectOutbox", "SqliteEffectOutbox", "deliver_pending",
    "PENDING", "DELIVERED", "FAILED",
    "RuntimeGate", "Intent", "AuthorizedIntent", "Authn", "Rejected", "intent_kuri",
    "R3Credential", "ApiCredential", "r3_authenticator", "api_key_authenticator",
]
