# Auth, accounts and secrets

> Moved word for word from `SKILL.md` of `mnem-application-creator` (hone step SK2, `docs/design/hone-mnem-application-creator.md` §6). **Load this when the app has sign-in, accounts or a secret.**

## Auth + secrets — the app's identity layer

A public-facing app authenticates its users — and that auth is **designed INTO the app**, not bolted on.
Offer auth designs and build the chosen one WITH the user (a judge-panel of options is a good workflow here).
Whatever the lane, the identity data is modeled as sealed yObjs (via `mnem-app-data-modeling`) in a
**private accounts databook** — never a side user DB.

- **Login-with-mnem (accounts)** — email + a **password verifier** (scrypt + a rotatable server pepper —
  never the password, never reversible) + a public username, as `account`/`profile` yObjs in the accounts
  databook; sessions are short-TTL opaque tokens. The streamer WRITE lane is a scope-bound `api_participant`
  key (write-only). This is the loops precedent (`content.account`, the api-participant lane).
- **Google OAuth (and other OAuth)** — perfectly possible: the app runs the OAuth dance and, on callback,
  files/looks-up the account yObj keyed by the verified OAuth subject. The OAuth **client secret** is NOT
  app data (see below).
- **Public writes** — pair the auth with the §4 sanitization gate (the app-runtime harness: per-kind closed
  params, replay defense, live entitlement) so the app's own actant key can't be turned into a write-anything
  hole.

### Secrets — the custodian holds them (sealed, via the request book)

App secrets (an OAuth client secret, a third-party API key) are **never app data and never in the databook**
— they are **custodian-held config**. The flow keeps the plaintext off every public surface:

1. The operator **seals** the secret to the **custodian's X25519 `enc_key`** (the custodian's principal
   carries it) — so only the custodian can open it.
2. The operator **transmits the sealed blob via the request book** (a governance request carrying the sealed
   bytes — the PUBLIC request book only ever holds ciphertext; this mirrors the `stream_capability`/
   `capdelivery` sealed-delivery pattern, in reverse: operator→custodian).
3. The custodian's request loop **unseals** it (their key), stores it in the secrets pipeline
   (`content.secrets` → Secret Manager), and records the custody pointer (a `credential`, `secrets_ref`) —
   then wires it into the **app's config** so the runtime reads it as an injected secret at deploy (the
   `cloudrun_service`/`app_runtime.secrets_ref`), never from the book.

So: the app is built with auth designed in; the operator authors the code; the **custodian holds the secrets**
and injects them as config — the secret never touches app data, the databook, or the public request book in
the clear.

> **GOTCHA — `.strip()` every credential in code; a stored secret usually has a trailing newline.** A secret
> minted with `echo` or a paste carries a trailing `\n`, and the runtime reads it verbatim from its injected
> env. A credential used in an HTTP header (a Brevo/SendGrid API key, a bearer) then dies at urllib's
> header-injection guard (`ValueError: Invalid header value b'…\n'`) → the call silently returns `status=0`
> and the feature (e.g. verify email) just… doesn't happen. It is INVISIBLE to a shell reproduction, because
> `$(gcloud secrets versions access …)` strips the newline — your hand test passes while the runtime fails.
> So: (1) `.strip()` any credential before you put it in a header; (2) log the transport-error TYPE on a
> failed outbound call (don't swallow it) so this is diagnosable in one deploy, not a multi-hour egress
> goose-chase; (3) mint secret values with `printf %s`, never `echo`. Full ledger entry: mnem-gcp-deploy §7 #6.

## Accounts in the data model (from Layer 2)

**So, for each app, `yettagam-software-design` produces:**

- The **content** yTypes (the app's substance) — e.g. `content.stream`'s `stream` (card) + `stream_session`.
- The **identity/account** yTypes when the app has sign-in / profiles — model them as book yObjs too: e.g.
  an `account` (the sign-in record — email + a password *verifier*, never a plaintext or reversible secret;
  treat the verifier as a credential-class field) and a `profile` (username + display fields), filed in an
  **accounts book** on its own channel. A username/email uniqueness index is a hash-sharded folder
  (`YFF-4`), so lookup is keyed, not a scan. (This is the "login-with-mnem / account layer" every
  multi-user app like loops.mnem.com needs — it is still just yObjs in a book.)
