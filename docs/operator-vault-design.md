# The operator vault — a self-describing local identity tree + the mnem-operator skill

**Status:** plan of record (2026-08-06), NOT yet built. Parallel track to `docs/join-discovery-design.md`
(C2's operator glue lands INSIDE this skill). No backward compatibility required (user ruling: the
custodian can always re-add an operator to a current project), but the vault ABSORBS the two proto-vault
mechanisms that already exist rather than paralleling them (`~/mnem/joiner/…` and the
`key-backup-acks.json` backup gate).

## The idea

The operator side today is ~20 artifact kinds scattered across `~/.mnem-archivist/<dep>/`,
`~/mnem/joiner/…`, and per-project dirs (survey 2026-08-06). The vault is ONE tree whose **folder
structure IS the decision tree**: the mnem-operator skill becomes self-aware by WALKING it, and identity
selection is interactive narrowing — *deployment → identity → project/book* — asking only at levels with
more than one option, defaulting silently at levels with exactly one.

## Scope: the operator identity plane ONLY

| plane | examples | vault? |
|---|---|---|
| operator identity | join-keys, principal, whoami, packet receipts, content keyrings, relay token, backup acks, kilai coords | **YES — this tree** |
| recreatable working state | kilai worktrees (`codebook-wt/`), index/watch sqlite DBs | NO — stays in workspace dirs; rebuildable from books/chain |
| custodian/tenant ops | `~/.mnem-administration/*`, pipeline DBs, routing configs, chain sudo keys (`~/Projects/mnemchain/keys`) | NO — the custodian's state, different skill (mnem-arann / administration) |

## Naming: the operator vault vs the existing KEY vault

`content/vault.py` (`$MNEM_VAULT`, default `~/mnem`) ALREADY exists — the flat key-CUSTODY tree that
`ops/join-request.py` mandatorily deposits every minted identity into (its `VaultCollision` guard records
the live 2026-07-20 multi-identity clobbering this design fixes structurally). The two coexist, distinctly:
the KEY vault is the custody/backup deposit (flat, name-gated, safety net); THIS design is the OPERATOR
vault — the structured, operative identity tree the skill drives. Module `content/operator_vault.py`,
env `MNEM_OPERATOR_VAULT`, root `~/.mnem-vault`. Whether the key vault eventually folds in is a V2+
conversation; nothing here touches it.

## The tree

```
~/.mnem-vault/                          # never on an iCloud-synced path (Desktop is synced)
  VAULT.md                              # regenerated human-readable index — the skill's self-description
  deployments/
    <deployment>/                       # level 1: WHICH CUSTODIAN DOMAIN?
      deployment.json                   # endpoints + custodian block (existing schema, relocated):
                                        #   rpc?, genesis, index, media, relay_url,
                                        #   custodian{address, request_book, request_channel, …}
      identities/
        <label>--<addr8>/               # level 2: WHICH IDENTITY? human label + ss58 prefix
          identity.json                 # ss58, enc_public_hex, profile{…}, status: active|retired,
                                        #   backed_up[]  ← the key-backup-acks records, folded in:
                                        #   [{kinds, fingerprint, where, backed_up_at}] — REQUIRED
                                        #   before the skill will use the identity for a join
          keys/                         # 0700 dir, 0600 files — the ONLY secrets in the tree
            join-keys.json              # sr25519 mnemonic + X25519 enc_private (existing schema)
            relay.token                 # the per-operator capability token (from Packet 2)
            content-keyring.json        # {keys: {book_uuid: key_hex}} (existing keyring schema)
          whoami.yobj                   # last-fetched whoami: principal coords, projects[]+roles
          books/
            <book_uuid>.json            # level 3 (books): channel_id, purpose, role — COORDS ONLY
                                        #   (keys live in content-keyring.json; no duplication)
          projects/
            <project_id>/coords.json    # level 3 (projects): the kilai coords binding (existing schema)
          state/                        # non-secret operational breadcrumbs
            intake-receipt.json         # Packet-1 receipt (poll token)
            join-response.json          # Packet 2 as received (audit; sealed keys already unwrapped)
            seating-state.json
            correspondence-cursor.json
```

## Freshness — the vault never trusts itself (user concern 2026-08-06: whoami/deployment.json/VAULT.md
going stale)

Three mechanisms, layered; the invariant is **anchor-stamped caches + verify-before-act + renders are
never records**:

1. **Whoami staleness is DETECTABLE in one cheap read.** The whoami lives in the principal book, and every
   re-file (a grant change) moves that channel's anchored root. So the cache is stamped with provenance:
   `whoami.yobj` is stored alongside `state/sync.json` = `{principal_root: <kuri the cache was read at>,
   fetched_at}`. Freshness check = ONE index/chain read of the principal channel's current root; mismatch
   ⇒ stale ⇒ re-pull whoami + books before proceeding. (The same known-root/observed-root trick kilai
   already uses.)
2. **Correspondence is the WAKE SIGNAL.** Grant changes are announced by delivery into the operator's own
   principal book (`/correspondence/…` — the respond/deliver path). The skill's standing rule:
   **check correspondence FIRST** — at session start and before any grant-dependent act (join, push,
   connect, discover). Any new leaf since `correspondence-cursor.json` ⇒ read it AND treat the whoami as
   suspect (refresh). Since correspondence delivery also moves the principal-book root, rule 1 catches it
   even if a message's semantics aren't understood.
3. **Verify-before-act, not verify-on-schedule.** No background daemon: the freshness check runs at
   narrowing time (when an identity is chosen) and again immediately before any act that depends on grants.
   A read-only `list`/`whoami` may serve the cache but ALWAYS displays its age + anchor status
   (`fresh @ root b3… / STALE — refresh?`), never silently.

Derived-file rules:
- **`deployment.json` refresh rides the whoami refresh** — the whoami's `deployment{}` block (index,
  media, relay_url, custodian) is the authoritative, custodian-maintained copy; on every whoami re-pull
  the vault regenerates `deployment.json` from it. It is a projection, stamped `derived_from: whoami@<root>`,
  never hand-maintained.
  **Amended at V1 (2026-08-06, review): it is a MERGE of whoami-over-previous, not a clean regenerate.**
  `relay_url` and `rpcs` are schema-OPTIONAL in the whoami (`joinpackets` emits them only when known), so
  a clean regenerate ERASED the keyless chain-write endpoint on the first refresh — the operator's only
  write path on a private-RPC deployment, gone because a field was absent rather than changed. Each
  endpoint now falls back to the previous file, and a whoami with NO `deployment{}` block is refused
  outright rather than nulling the lot. Fail-stale beats fail-erased: a stale endpoint still works and is
  visibly stamped, an erased one is unrecoverable without a re-join.
  **The cost, and the V2 decision it forced — SETTLED at V2 (2026-08-06): the NULL TOMBSTONE.** Absence can
  no longer express REVOCATION, so revocation gets its own spelling: an endpoint PRESENT in the whoami's
  `deployment{}` block with the value `null` is retracted — `{"relay_url": null}` deletes `relay_url` from
  `deployment.json`; omitting the key preserves whatever was there. `refresh()` returns the dropped keys in
  its summary (`revoked: [...]`) so the act is visible, never silent. The alternative, a
  `refresh(prune=True)` the operator runs deliberately, was REJECTED: it puts the decision on the wrong
  party at the wrong moment. The CUSTODIAN is the one who knows an endpoint is dead; an operator pruning
  against a whoami that legitimately omits `relay_url` (the schema allows it) erases their only chain-write
  path in exactly the way the merge exists to prevent. The tombstone is per-field, in-band, authored by
  whoever retired the endpoint, and auditable in the artifact that carries it. `deployment.json` keeps a
  dated `revoked_endpoints` record of every retraction (what was dropped, from which source), so an
  endpoint that vanishes is answerable without a re-join.
  **The consumer landed in V2; the PRODUCER is a later PR.** `whoami.ytype` types the optional endpoint
  fields as `string`, so the strict write-path gate rejects `{"relay_url": null}` — admitting null is a
  YIP against the published type. Shipping a `--revoke` flag on `ops/refile-whoami.py` before that YIP
  would ship a flag that cannot produce a conformant leaf, so the merge policy lands first (nothing can
  rely on either reading until it exists) and until the YIP a retraction stays a custodian correspondence
  plus a deliberate `project_deployment` call. Residual hazard, recorded at the code: `refresh` does not
  validate the whoami it fetched, so a hand-written non-conformant one carrying a null WILL revoke.
  **Refusals are pre-flight.** Every reason to reject a whoami (a traversing name, an identity mismatch,
  a missing deployment block) is checked BEFORE the first write. `state/sync.json` is a claim that a
  refresh COMPLETED; a stamp left behind by a refresh that then raised reads `fresh` forever and serves a
  cache the vault itself rejected.
- **`VAULT.md` is a RENDER, never a record.** No logic ever reads it; the skill regenerates it on every
  invocation (with a generated-banner + timestamp). It cannot go stale in any way that matters — if it
  disagrees with the tree, the next invocation overwrites it.

Principles baked in:
- **MULTI-IDENTITY PER DEPLOYMENT is the founding requirement** (user, 2026-08-06: the proto-vault's
  defining failure was that it could NOT hold multiple identities for the same archive — everything was
  keyed by deployment alone, `~/.mnem-archivist/<dep>/join-keys.json`, with `-variant` suffix hacks).
  `identities/` is a LIST under each deployment; every identity-scoped artifact (keys, whoami, books,
  projects, state — including the per-identity content keyring and correspondence cursor) lives under the
  identity dir, NEVER at deployment level. The identity dir name `<label>--<addr8>` keeps it
  human-scannable AND collision-free. Corollaries: (a) no code path may resolve "the deployment's
  key/keyring/whoami" — only "the CHOSEN identity's"; (b) the narrowing dialogue MUST ask when a
  deployment holds >1 identity (silent defaulting is only allowed at exactly-one); (c) deployment-level
  state is only what is genuinely identity-independent (`deployment.json` endpoints).
- **Secrets live in exactly one place** (`keys/`, 0700/0600); everything else is coords/state and can be
  listed freely. `books/*.json` carries coordinates only — the key stays in the keyring.
- **`backed_up[]` is structural**: the roster lesson ("always ask where a join identity is backed up")
  becomes a required field; the skill REFUSES to mint/use an un-acked identity for a join, exactly as
  `ops/join-request.py --confirm-backup` gates today (that mechanism migrates here, not duplicated).
- **whoami.yobj is a cache, truth lives in the principal book** — the skill's `--refresh` re-pulls it.
- **VAULT.md is generated, never hand-edited** — one skill command re-walks the tree and rewrites it.

## The mnem-operator skill

Self-aware operator-side counterpart to the custodian skills. On invocation it walks the vault, presents
the narrowing dialogue, then binds every act to the chosen (deployment, identity):

- `whoami` — the chosen identity's whoami + books + roles (tree read; `--refresh` re-pulls)
- `list deployments | identities | projects | books` — tree walks
- `join <deployment>` — the intake flow (Packet 1 → poll → Packet 2 → register), writing VAULT-NATIVE
  (this is `ops/join-request.py` + `ops/register-join.py` rewired to the tree, backup gate included)
- `discover` / `read shares` / `join project` / `connect book` — the join-discovery C2 glue: file a
  `discover` request, poll correspondence for the custodian's curated share, land the shared coords into
  `books/`/`projects/`, then file `join_project`/`connect_book` with the CHOSEN uuid
- `correspond` — file a message / read replies (cursor in `state/`)
- `import` — one-shot adoption of an existing scattered identity into the tree (best-effort; no
  back-compat guarantee — re-seating by the custodian is the sanctioned fallback)

## Build plan (own track, parallel to discovery A/B/C)

- **V1 (archivist)** — `content/operator_vault.py` (BUILT; the name and the env var are settled, see the
  module docstring — `content/vault.py` was already the KEY vault, `$MNEM_VAULT`/`~/mnem`, and sharing
  either the name or the env var would nest this tree inside it): the tree model — resolve/create the
  vault root, walk/enumerate, read/write each artifact kind (schemas UNCHANGED, only relocated), the
  narrowing resolver (`choose(deployment?, identity?)` → a bound OperatorContext), VAULT.md generation,
  AND the freshness core: anchor-stamped caches (`state/sync.json`), `is_fresh(identity)` (compare stored
  principal_root vs a live root read — the read seam injected for tests), `refresh(identity)` (re-pull
  whoami + books, regenerate deployment.json from the whoami's deployment block, restamp). Pure +
  offline-testable. +tests.
- **V2 (archivist ops, BUILT)** — `ops/_vault_cli.py` is the ONE door: `--vault/--deployment/--identity`
  plus `bind(args)`, which turns the model's `AmbiguousChoice`/`NothingToChooseFrom`/`UnknownChoice`/
  `CorruptArtifact` into exit-2 refusals naming the options and the flag that resolves them. No script
  resolves "the deployment's key/keyring/whoami" itself. Precedence: an explicit flag or env var wins, the
  vault fills the gap. Rewired: `join-request` (mints INTO the vault; `--confirm-backup` → `record_backup`,
  release gated on `require_backed_up`), `register-join` (Packet 2 → `state/join-response.json`, keys →
  `content-keyring.json`, endpoints → `deployment.json`, principal coords → `identity.json`; the relay
  token is read from `keys/relay.token`, never off the stored packet, which carries the placeholder),
  `file-request-kilai` (signer + token + book coords from the bound context),
  `read-correspondence` (cursor at `state/correspondence-cursor.json`, enc key from `keys/`),
  `collect-keys` (collected keys → the identity's `content-keyring.json`).
- **V2 (original scope note)** — rewire the operator-side ops scripts to resolve through the vault
  (`MNEM_OPERATOR_VAULT` env / `--vault`, default `~/.mnem-vault` — NOT `MNEM_VAULT`, which points at the
  key vault): join-request, register-join, file-request-kilai,
  read-correspondence, collect-keys. Every script takes an IDENTITY (never just a deployment) — the
  proto-vault's one-identity-per-deployment assumption is the regression to guard against; a script given
  only a deployment with >1 identity REFUSES with the identity list. Vault-native writes; the backup-ack
  gate moves into V1's model. +tests.
- **V3 (skill)** — `skills/mnem-operator/SKILL.md`: the narrowing dialogue, the command surface, the
  self-awareness contract (walk → describe → choose → act), the backup-refusal rule, the FRESHNESS
  contract (correspondence-first; verify-before-act; stale caches surfaced, never silently served), and
  the C2 discovery→join flow as its worked example. Update `ops/backup-secrets.sh` coverage to include
  `~/.mnem-vault`.
- **V4 (import)** — the one-shot `ops/vault-import.py` sweeping the known legacy locations
  (`~/.mnem-archivist/<dep>/join-keys.json` et al., `~/mnem/joiner/…` INCLUDING the `-variant` suffix
  dirs — the proto-vault's multi-identity hack, each becoming a proper identity dir) into the tree,
  reporting what it adopted and what it left (custodian-plane artifacts stay put).

C2 of the discovery plan then lands as skill commands here instead of bare ops scripts.
