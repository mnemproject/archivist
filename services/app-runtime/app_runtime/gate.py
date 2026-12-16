"""The delegated-auth sanitization gate — docs/mnem-application-runtime.md §4, as enforced code.

A public-facing runtime holds its OWN actant key: the chain only checks that *some* actant signed, so the
gate's validation IS the security wall. `authorize(intent, credential)` is that wall in one place, and it
either returns an `AuthorizedIntent` (the runtime may then apply business logic + write via its actant key)
or raises a UNIFORM `Rejected` — never disclosing which check failed (no enumeration oracle). The steps,
fail-closed and in this order:

  1. **Authenticate + BIND the caller cryptographically.** Injected `authenticate(credential, intent)
     -> Authn | None`. The R3 device-signed lane (`r3_authenticator`) verifies the signature/delegation/
     freshness AND that the signed token COMMITS to this exact intent — `token.book == intent.target_book`
     and `token.kuri == intent_kuri(intent)` — so a captured credential cannot be paired with a DIFFERENT
     intent. It returns the SIGNED `token.nonce` as the replay key (NOT the caller-chosen `intent.nonce`) —
     the crux fix: a captured signed request carries a fixed signed nonce, so it cannot be replayed under a
     fresh nonce. The api-participant lane (`api_key_authenticator`) is a bearer key (the holder IS the
     authority), so its replay key is the caller-supplied `intent.nonce` (idempotency for a trusted key).
     NEVER the principal-trusting `/authorize` path. Auth runs FIRST so no state (the nonce) is touched for
     an unauthenticated caller (no nonce-flooding DoS).
  2. **Authority wall (kind × target book).** The intent `kind` must be allow-listed FOR THIS target book
     (`kind_targets`) — separating "may write this book" from "may request this kind here" (§4).
  3. **Target-book wall.** The target must be a DATA book the runtime can write in THIS env (`runtime_can_write`)
     — never the code book (invariant 1), never another env's book. Step 7 re-confirms it live on-chain.
  4. **Per-kind params schema.** `registry.validate(kind, params)` — closed shape + closed vocab at ingress.
  5. **Replay defense.** `nonce_store.record_if_new(authn.nonce)` — atomic; a replayed request is rejected.
     The nonce is the AUTHENTICATED one from step 1 (signed, for R3), never a bare caller field.
  6. **Decision-time vocab recheck.** `registry.recheck_vocab(kind, params)` — the xenum-at-match-time wall,
     re-crossed deliberately.
  7. **Entitlement recheck (live).** `is_actant(target, runtime_address)` — the runtime's write-ACL re-verified
     on-chain at decision time (the stream_capability gate, generalized). The on-chain CAS at anchor is the
     ultimate wall; this is the required pre-check.

The gate does NOT write and does NOT fire effects — it authorizes. The runtime applies business logic to the
`AuthorizedIntent`, writes via its actant key, and (only after the anchor) enqueues effects (see effects.py).

NB on the caller's book authorization: the §4 model does NOT require the untrusted caller to be an actant of
the target book (the runtime is the actant amplifier). Binding the SIGNED request to the intent (step 1) is
what stops credential-reuse/replay; any further "may THIS caller ask for THIS?" policy is the app's own
business logic on the returned `AuthorizedIntent`, layered on top of this wall."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from .params import ParamsError, ParamsRegistry


class Rejected(Exception):
    """Uniform rejection. The gate raises this for EVERY failure (bad auth, unbound credential, disallowed
    kind, malformed params, replay, lost entitlement) with no detail — map it to a single 403. Never an oracle."""


@dataclass(frozen=True)
class Intent:
    """A public caller's ask: write `params` of shape `kind` into `target_book`. `nonce` is the replay key
    for the API-key lane (caller-supplied idempotency); the R3 lane IGNORES it and uses the SIGNED
    `token.nonce` instead (so a captured signed request cannot be replayed under a fresh nonce)."""
    kind: str
    target_book: str
    params: dict
    nonce: str = ""


@dataclass(frozen=True)
class Authn:
    """The outcome of authenticating + binding a credential to an intent: the proven `caller_id` and the
    replay `nonce` to record. For R3 the nonce is the SIGNED `token.nonce`; for the API lane it is the
    caller-supplied `intent.nonce`. An authenticator returns None on ANY failure (no oracle)."""
    caller_id: str
    nonce: str


@dataclass(frozen=True)
class AuthorizedIntent:
    """A passed-the-gate intent. `caller_id` is the authenticated identity (an ss58 for the R3 lane, or
    `api:<participant>` for the api lane). `params` is the validated copy. The runtime writes via its OWN
    actant key on behalf of `caller_id` — the caller is authenticated, not an actant."""
    caller_id: str
    kind: str
    target_book: str
    params: dict


def intent_kuri(intent: "Intent") -> str:
    """The deterministic content digest of an intent — what the R3 caller signs into `token.kuri` and the
    gate recomputes to BIND the signature to (kind, target_book, params). blake3 over canonical JSON, the
    same derivation the rest of the ingress uses (a mutated intent breaks the binding)."""
    from content.store import blake3_kuri       # lazy: sibling service
    from content.tree import canonical_json
    return blake3_kuri(canonical_json(
        {"kind": intent.kind, "target_book": intent.target_book, "params": intent.params}).encode("utf-8"))


class RuntimeGate:
    """Composes the §4 contract for one app_runtime, bound to ONE environment. Construct with the config, the
    `env` this instance serves (testnet | mainnet — scopes the writable data books), a closed `ParamsRegistry`,
    a `NonceStore`, the `kind_targets` authority map (kind -> allowed target book_uuids), an `authenticate`
    callable `(credential, intent) -> Authn | None`, and a live `is_actant(book_uuid, address)` check. All are
    REQUIRED — the contract is not satisfiable by omission (a missing `is_actant` would drop the entitlement
    recheck)."""

    def __init__(self, app_runtime: dict, registry: ParamsRegistry, nonce_store: Any, *,
                 env: str, kind_targets: dict, authenticate: Callable[[Any, "Intent"], Optional["Authn"]],
                 is_actant: Callable[[str, str], bool]) -> None:
        self._cfg = app_runtime
        self._registry = registry
        self._nonces = nonce_store
        self._env = env
        self._kind_targets = {k: set(v) for k, v in kind_targets.items()}
        self._authenticate = authenticate
        self._is_actant = is_actant
        self._runtime_address = app_runtime.get("runtime_address")
        if not self._runtime_address:
            raise ValueError("app_runtime has no runtime_address — the gate has no amplifier identity")
        # `env` binds this gate to ONE deploy target (testnet | mainnet): the target-book wall admits ONLY
        # this environment's data books, so a testnet instance can never write the mainnet book (dev/prod
        # data isolation). A deployed instance is told its env; the gate must know it.
        if env not in app_runtime.get("environments", {}):
            raise ValueError(f"app_runtime {app_runtime.get('app_id')!r} has no {env!r} environment "
                             f"(has: {sorted(app_runtime.get('environments', {}))})")

    def authorize(self, intent: "Intent", credential: Any, *, now: int) -> AuthorizedIntent:
        """Run the whole §4 wall. Returns an AuthorizedIntent or raises Rejected (uniform). Any unexpected
        error is folded into Rejected — fail-closed, no leak."""
        try:
            return self._authorize(intent, credential, now=now)
        except Rejected:
            raise
        except (ParamsError, Exception):   # noqa: BLE001 — everything unexpected fails CLOSED, no oracle
            raise Rejected() from None

    def _authorize(self, intent: "Intent", credential: Any, *, now: int) -> AuthorizedIntent:
        # 1 · authenticate + BIND FIRST (no nonce/state touched for an unauthenticated caller). The
        #     authenticator is passed the INTENT so the R3 lane binds the signed token (book + kuri) to it —
        #     a valid credential cannot be paired with a different intent — and returns the replay nonce to
        #     record: the SIGNED token.nonce for R3, so a captured request cannot replay under a fresh nonce.
        authn = self._authenticate(credential, intent)
        if not authn or not authn.caller_id:
            raise Rejected()
        # 2 · authority wall — this kind may target this book
        allowed = self._kind_targets.get(intent.kind)
        if not allowed or intent.target_book not in allowed:
            raise Rejected()
        # 3 · target-book wall — a data book DECLARED FOR THIS ENVIRONMENT (never the code book, never
        #     another environment's book — a testnet instance cannot write the mainnet data book)
        from physical.app_runtime import runtime_can_write   # lazy: sibling service
        if not runtime_can_write(self._cfg, intent.target_book, env=self._env):
            raise Rejected()
        # 4 · per-kind params schema (ingress)
        validated = self._registry.validate(intent.kind, intent.params)
        # 5 · replay defense — the AUTHENTICATED nonce (signed, for R3), atomic, after auth
        if not authn.nonce or not self._nonces.record_if_new(authn.nonce, now=now):
            raise Rejected()
        # 6 · decision-time closed-vocabulary recheck
        self._registry.recheck_vocab(intent.kind, validated)
        # 7 · entitlement recheck — the runtime's write-ACL, live on-chain
        if not self._is_actant(intent.target_book, self._runtime_address):
            raise Rejected()
        return AuthorizedIntent(caller_id=authn.caller_id, kind=intent.kind,
                                target_book=intent.target_book, params=validated)


# ---- the two sanctioned caller-authentication lanes (never the principal-trusting /authorize) ----------

@dataclass(frozen=True)
class R3Credential:
    """The device-signed lane: a reqauth token + its delegation. The caller proves it holds a chain key
    WITHOUT being an actant; the runtime is the actant that writes. The token MUST commit to the intent:
    `token.book == intent.target_book` and `token.kuri == intent_kuri(intent)` (the authenticator enforces)."""
    token: Any
    delegation: Any


def r3_authenticator(*, chain_verify: Callable[[str, bytes, str], bool], now_fn: Callable[[], int],
                     max_age_s: int = 300) -> Callable[[Any, "Intent"], Optional["Authn"]]:
    """An `authenticate(R3Credential, intent) -> Authn | None` over `content.reqauth.verify_request`.
    Verifies signature + delegation + freshness, then BINDS the signed token to the intent (book + content
    digest) and returns the SIGNED `token.nonce` as the replay key — so (a) a valid credential cannot be
    paired with a different intent, and (b) a captured signed request cannot be replayed under a fresh nonce.
    Returns None on ANY failure (no oracle). Replay recording is the gate's job (verify_request is called
    with seen_nonce=None here; the gate records the returned nonce)."""
    from content.reqauth import verify_request   # lazy: sibling service

    def authenticate(cred: Any, intent: "Intent") -> Optional["Authn"]:
        if not isinstance(cred, R3Credential):
            return None
        try:
            addr = verify_request(cred.token, cred.delegation, chain_verify=chain_verify,
                                  now=now_fn(), max_age_s=max_age_s, seen_nonce=None)
        except Exception:   # noqa: BLE001
            return None
        # BIND: the signed request must commit to THIS intent (book + content digest), else a captured
        # credential could authorize an attacker-chosen intent.
        if getattr(cred.token, "book", None) != intent.target_book:
            return None
        if getattr(cred.token, "kuri", None) != intent_kuri(intent):
            return None
        nonce = getattr(cred.token, "nonce", None)
        if not addr or not nonce:
            return None
        return Authn(caller_id=addr, nonce=nonce)   # the SIGNED nonce is the replay key
    return authenticate


@dataclass(frozen=True)
class ApiCredential:
    """The api-participant lane: a key_id + presented secret. Write-only, scope-bound; the RECORD is fetched
    by key_id (O(1), no scan) via the injected `fetch_record`. The holder IS the authority, so the replay key
    is the caller-supplied `intent.nonce` (idempotency for a trusted key, not anti-third-party-replay)."""
    key_id: str
    secret: str


def api_key_authenticator(*, fetch_record: Callable[[str], Optional[dict]],
                          require_scope: str) -> Callable[[Any, "Intent"], Optional["Authn"]]:
    """An `authenticate(ApiCredential, intent) -> Authn | None` over `content.api_participant.check_api_key`.
    `fetch_record(key_id)` returns the participant yObj (or None). None-on-any-failure (absent / revoked /
    wrong scope / wrong secret are indistinguishable — no oracle). The replay key is `intent.nonce` (the
    key-holder is trusted to its scope; the nonce dedups retries)."""
    from content.api_participant import check_api_key   # lazy: sibling service

    def authenticate(cred: Any, intent: "Intent") -> Optional["Authn"]:
        if not isinstance(cred, ApiCredential):
            return None
        rec = check_api_key(fetch_record(cred.key_id), cred.secret, require_scope=require_scope)
        if not rec:
            return None
        return Authn(caller_id=f"api:{rec['participant_id']}", nonce=intent.nonce)
    return authenticate
