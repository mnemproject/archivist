# Book architecture & flows — custodian / operator / app books

The one abstract map of how books relate, who holds which key, and how keys change hands. It is
**channel-number-free on purpose**: a channel id is an allocation detail that grows with use, but the
architecture is invariant. Resolve a book by its **uuid / registration / `whoami`**, and its channel from the
chain (`BookUuidOf`, `PrincipalChannelOf`) — never hardcode or reason from a number.

## The unit of control

The chain is the control plane. A **channel** is the unit of access control: an **actant** set (write), a
**listener** set (read), and one **configurator/custodian**. Two global gates: the **scribe set** (may
participate at all) and the **custodian set** (may *create* channels). A **book** is a content tree anchored
on a channel. **Every book is CREATED + CONFIGURED + KEYED by a custodian** (the custodian-creates rule);
everyone else is only an actant or listener on it.

## The three book kinds (the map)

```
CHAIN  (scribe set = participation gate · custodian set = may-create-channels)
 └─ CUSTODIAN  (runs infra; creates/configures/keys every book beneath it)
      ├─ inventory book     — the custodian's ledger: principals, services, domains, key-custody
      │                        pointers, app + book registrations, templates
      ├─ request book       — the governance INBOX and the hub: operators file up, replies go down
      ├─ template book(s)   — forkable app seeds (the fork source)
      └─ per OPERATOR  (a seated principal that runs apps):
           └─ operator PRINCIPAL book  — identity (principal), whoami, delivered keyring,
                │                         correspondence, decision policy
                └─ per APP the operator owns  (stood up via create_app):
                     ├─ app CODE book    — the app's SCM (forked from a template); the OWNER pushes code
                     └─ app DATA book(s) — the app's content; the app RUNTIME writes it
```

**Multiplicities (why the numbers can't be in the model).** One chain carries MANY custodians; each custodian
MANY operators; each operator MANY apps; each app one code book + one-or-more data books. The shape —
who-creates-whom, who-holds-which-key, who-hands-to-whom — is the same at every scale.

**Roles per book kind** (configurator is always the custodian):

| book | actant (write) | listener (read) | keyed by |
|---|---|---|---|
| custodian inventory | custodian | — | custodian |
| custodian request book | custodian **+ each operator** (files requests up) | its operators | custodian |
| template | custodian | — | custodian |
| operator principal | operator **+ custodian** (delivers into it) | operator | custodian |
| app code | owner (pushes) **+ custodian** | app runtime (reads code to run) | custodian (its OWN minted key) |
| app data | app runtime (writes) **+ custodian** | owner (optional) | custodian (its OWN minted key) |

The custodian is an actant on the operator/app books it must deliver into or operate — a *provisioning* seat,
kept (distinct from a break-glass temp seat). The **request book is the hub**: it is the only book every
operator can write (to ask) and the only place the custodian's replies + keys are read back.

## Encryption flow — one key per book, minted by the creator, handed out by delivery

- **Per-book key, NO shared default.** Each book has exactly ONE content key; its leaves are sealed under that
  key, bound to the book's channel context. Rotating/revoking one book's key never touches another's.
- **The custodian mints + persists every key at creation** (it creates every book) — to ≥2 places, plus an
  on-chain `register_encryption_key` custody POINTER (where the key lives, never the bytes).
- **A FORK ALWAYS RE-KEYS.** Forking a template → an app code book mints a NEW key and RE-SEALS the content
  under it (+ the new channel's context). A fork NEVER inherits the source's key: a verbatim blob-copy stays
  sealed to the *source* channel + key, so it can't decrypt on the new channel and would leak the template key
  across every app. (`Stack.provision_book` with a fork seed — `fork_book` is its thin wrapper — re-files each leaf under the fresh key; no reset-and-repush dance.)
- **Keys reach a party by DELIVERY, never by sharing the custodian's file.** To let party P read/write book B,
  the custodian SEALS B's key to P's verified X25519 `enc_key` and files a PUBLIC `keygrants` leaf in P's OWN
  principal book; P unwraps it with their enc-private (`collect-keys`). The inner seal is the security
  boundary; the leaf is world-readable but useless without P's private key. AUTOMATED iff P's principal
  VERIFIES (every controlled address co-signed) + P is one of its addresses + it carries an enc_key
  (`content.keydelivery`); any gap → a human seal.
- **The runtime is the exception.** An app runtime has no principal book, so its data-book key isn't delivered
  — the custodian HOLDS it and injects it into the deployed runtime's keyring at deploy.

## The one creation primitive — the encapsulated model

Book creation is LAYERED so the nuances live in exactly one place and every skill/flow composes the same way:

```
LAYER 2 · WRAPPING FLOWS (judgement + handover + records — the request loop / create_app / join)
           "who asked, are they entitled, which params, deliver the key, file the records"
                       │  calls ▼  (never hand-rolls creation)
LAYER 1 · Stack.provision_book(configurator, writers, readers, source?, app_id?, purpose?)
           THE book-creation primitive — identical for EVERY content book:
             channel + bookUUID binding → mint its OWN key (persisted) → seat the CREATOR (actant)
             → seat writers/readers → seed (fork: re-seal the source under the new key | else empty)
             → register to its app
                       │  drives ▼
LAYER 0 · CHAIN extrinsics (channel_added, seats, arikuris, custodian-metadata CAS)
```

- **One call per book kind — the params differ, the steps never do:**

| book being created | provision_book call shape |
|---|---|
| app DATA book | `writers=[runtime]`, `app_id`, `purpose="<data purpose>"` (empty seed) |
| app CODE book | `writers=[owner]`, `source=<template>` (fork seed, re-keyed + re-sealed) |
| granted book (`create_book` ask) | `writers=[requester]` or `readers=[requester]` per tier (empty seed) |
| template book | no extra seats; seed with types/skills/card after |

- **What the primitive does NOT do (deliberately — that's Layer 2):** deliver the key to a principal
  (`content.keydelivery`, the handover), publish a data-gate `channel_config`, or file runtime/infra/deploy
  records. Creation is UNIFORM; handover + records are per-flow.
- **The rule for every skill:** a wrapping flow **never hand-rolls** create-channel + mint + seats — it calls
  the primitive and owns only the judgement (entitled? sane?), the HANDOVER (deliver/hold the key), and the
  RECORDS. Hand-rolling is how the live incidents happened (a book born key-less falling to a shared default;
  a creator unseated on its own book; a fork inheriting the template's seal).
- **The self-configured books use the SAME primitive, different configurator.** An operator's PRINCIPAL
  book, an agent's conversation book, and a governor's own REQUEST book are configured by the OWNER's own
  address (the pallet requires configurator == signer — `PrincipalChannelOf` self-sovereignty), so
  `provision_book(owner, signer=owner_signer)` runs with the owner as creator; the wrappers
  (`create_principal_book` / `create_conversation_book` / the request-book founder) only ADD their one extra
  step (the principal-channel pointer / the `request` yType definition). Every one of them therefore gets its
  OWN minted key like any other book. The principal book's FIRST key handover is the bootstrap seal (below),
  not a delivery.

## Handover flow — bootstrap once, then self-serve

- **The bootstrap seal (the one manual seal that survives).** A brand-new joiner has no verified principal
  yet, so their FIRST key — their principal book's — can't auto-deliver; it rides the join response, sealed to
  the enc_key from their signed join request.
- **Then automatic.** Once the joiner files + verifies their principal and points `PrincipalChannelOf` at it,
  EVERY later key (an app code key, a granted book) auto-delivers into their principal book, gated on the
  verified principal.
- **Write-through.** Every delivery anchors a leaf into the recipient's principal book AND must project to the
  master index, or the recipient resolves a stale root and reads nothing.
- **Load-before-file.** Any write into a NON-EMPTY book (delivering a key, filing a whoami, re-filing a
  principal) must load the book's current anchored root FIRST, then add the leaf — else the anchor's new root
  drops the existing leaves (a silent clobber).

## Workflows

### 1 · JOIN — a stranger becomes a seated operator
```
stranger → [keyless intake]  deposit join request (address + enc_key + self & principal signatures)
custodian: verify BOTH signatures on the trusted side, then ADMIT —
  (sudo)      add to scribe set (participation gate) + fund (so they can self-sign)
  (custodian) create their PRINCIPAL book; seat operator (actant+listener) + seat SELF (actant, to deliver);
              file their principal (from the signed packet) + file their whoami (self-serve identity + custodian coords);
              seat operator on the REQUEST book (their mailbox up);
              return Packet 2 with the BOOTSTRAP principal-book key sealed to their enc_key
operator:   set PrincipalChannelOf → collect the key → seated. Every later key now auto-delivers.
```

### 2 · CREATE_APP — a seated operator stands up an app
```
operator → [request book]  file create_app { app_id, owner, data purpose }
custodian (request loop, HUMAN-gated):
  mint the app RUNTIME identity (fund + scribe + custodian)
  FORK a template → app CODE book  (re-keyed: its OWN minted key, content re-sealed — no reset)
  create the app DATA book(s)      (each its OWN minted key) ; register app + books
  seat owner on code, runtime on data, self on both
  DELIVER the code key to the owner (keydelivery / directive 5) ; HOLD the data key for the runtime
  record a deploy plan               (nothing deployed yet)
operator:  collect the code key → push app code → custodian deploys + publishes the host
```
Long multi-extrinsic orchestration: **run headless**; on a mid-run timeout, RESUME from on-chain state
(re-run install over the already-created books — never re-fork; the fork is the only non-idempotent step).

### 3 · REQUEST / PROCESS — the governance loop (steady state)
```
operator → [request book]  file a typed request (grant_read, create_book, deploy, message, …)
custodian request loop:  drain the ingress spool → judge (entitled? policy?) →
  present-for-approval OR auto-fulfil (matching decision_policy) → fulfil the extrinsic →
  advance status → deliver result/keys DOWN into the operator's principal book
```
The request book is the single audit spine; every reply + key is delivered into the operator's own principal
book (the one surface a remote operator can read).

## The invariants (what keeps it consistent at any scale)

1. **Custodian-creates.** Every book is created/configured/keyed by a custodian; others are only actant/listener.
2. **Per-book key, minted at creation, persisted ≥2 places + an on-chain custody pointer.**
3. **Fork re-keys** — a forked book always gets its own key + re-sealed content (never inherit, never reset).
4. **Deliver to a verified principal** (seal to enc_key → public grants leaf in *their* book) — else a human seal.
5. **Bootstrap once** (principal-book key in Packet 2), then every key auto-delivers.
6. **Load-before-file** on a non-empty book; **write-through** every delivery to the master index.
7. **Resolve by uuid, not channel number** — the number is allocation, the architecture is invariant.
