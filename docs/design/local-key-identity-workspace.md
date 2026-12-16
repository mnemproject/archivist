# Local key, identity & workspace management — design

Status: **DESIGN (docs-only).** No key store, wallet code path, or live schema is touched by this
document. Every implementation phase that touches keys, the vault, or the global schema is marked
**OPERATOR-GATED**. This is an **additive, going-forward** scheme: the current wallet deployment
(agent-mei's keys, the join flow, the vault) keeps working **untouched** — see §8 (Coexistence).

A runnable, non-destructive prototype of the two pure pieces (the name generator + the folder-path
helper, with a curated wordlist and tests) lives in
[`prototypes/local-key-identity/`](prototypes/local-key-identity/). It never reads or writes a real
key store.

---

## 0. Problem & scope

An operator runs mnem from their own machine. Today their on-chain signing key (sr25519) and content
key (X25519) are minted by `ops/join-request.py` and stored in two homes: the **vault**
(`~/mnem/joiner/<name>/<name>-join-keys.json`, canonical, 0600) and the **deployment workspace**
(`~/.mnem-archivist/<name>/join-keys.json`, working copy, 0600). That works, but:

- key/identity **names are ad-hoc** (`agent-mei`, `mnembyte`) — no machine dimension, no
  disambiguation when one person runs several identities, or one machine hosts several operators;
- there is **no first-class machine identity** — "which machine is this, and who lives on it?";
- there is **no browse-and-toggle** model of "my identities" for the studio surface;
- the **operator-as-service** naming the custodian already does (§4) is not reflected locally.

This design specifies a going-forward **naming grammar** (covering **both operators and users** — §1),
**on-disk tree**, **machine manifest**, **operator↔service mapping**, **user↔directory-principal
mapping**, **local key index / backup format**, and the **mnem-studio identity UX**. The **yettagam
schema delta is zero** — machine manifest reuses `whoami`, users reuse `principal`, operator-as-service
reuses `service`; **no YIP is required** (§9). It reuses existing mechanisms wherever they exist rather
than inventing new ones — the grounding map is §10.

---

## 1. Key naming (going-forward) — operators AND users

The **same** local scheme covers two identity kinds. Only the **trailing segment** differs:

```
Operator:  <machine-uuid-short>-<archive-name>-<random-positive-word>   ← custodian-assigned word
User:      <machine-uuid-short>-<archive-name>-<username>               ← the user's chosen username
```

- **Operator identity** — the trailing token is a **custodian-assigned** positive-environment word
  from the curated corpus (§1.3). The operator is named as a *service* in the archive's ch1 (§4).
- **User identity** — the trailing token is the **user's self-chosen username**. A mnembyte user is a
  **`principal`** registered in the archive's **directory application** (the username directory — the
  book-local `directory_card` primitive keyed by username; other apps instantiate the same directory).
  See §4b.

Both share the first two segments, the machine manifest, the folder tree (§2), the vault mechanics
(§5), and the studio browse/toggle model (§6). Examples: `1a2b3c4d-mnembyte-meadow` (operator on this
machine), `1a2b3c4d-mnembyte-harbor` (a second operator, same archive), `1a2b3c4d-mnembyte-priya`
(a *user* on the same machine+archive), `9f0e1d2c-mnem-archives-oasis` (an operator on a 2nd machine).

### `<machine-uuid-short>` — first 8 hex of a SELF-ASSIGNED UUID
- **The machine id is self-assigned, not derived from hardware.** On first run the machine mints a
  random `uuid4` **once** and stores it locally (in the machine manifest, §3). It is a purely **local
  organizational id** — its job is to disambiguate machines when one machine sends files to another
  (or to an archive). It is **not** hashed or derived from the OS/hardware machine id, so no device
  fingerprint ever leaves the machine.
- **`<machine-uuid-short>` = the first 8 hex of that self-assigned UUID** (dashes stripped). 8 hex =
  32 bits; a fresh random uuid4 makes an accidental clash across a person's own machines negligible
  while keeping names short. N identities on one machine are **not** disambiguated by this segment —
  the trailing `<random-word>`/`<username>` does that.

Prototype: `namegen.new_machine_uuid()` (mint the self-assigned uuid4 — generation only, no persist)
+ `namegen.machine_uuid_short(self_assigned_uuid)` (first 8 hex; both pure).

### `<archive-name>` — slug
Lowercase, non-`[a-z0-9]` runs collapsed to `-`, trimmed. `"Mnem Archives" → mnem-archives`.
Prototype: `namegen.slug_archive`.

### `<random-word>` (operator) — curated positive environment / phenomenon
_(§1.3 — the operator trailing token. For a user, the trailing token is instead the `<username>`; see
below.)_
- Drawn from a **curated corpus of calm, POSITIVE natural phenomena and environments** — flourishing,
  welcoming places and gentle events: `meadow, grove, oasis, harbor, cove, glade, spring, dawn, bloom,
  aurora, lagoon, haven, prairie, highland, wellspring, sunrise, clearing, orchard, delta, reef,
  summit, …` (104 words, [`wordlist.py`](prototypes/local-key-identity/wordlist.py)).
- **Not** a generic English wordlist; **not** harsh/violent/disaster words (no `gale, riptide,
  drought, avalanche, quake, storm, blight, tundra, …` — a test asserts their absence).
- **Every word is lowercase, ASCII, single-token**, and **must not collide with the platform's Tamil
  system vocabulary** (`kilai, arann, kuri, kodi, yobj, yettagam, yff, thirai, …`) or reserved product
  tokens. This keeps an operator name visibly distinct from a system token. The exclusion set is
  `wordlist.RESERVED_TERMS`; an **import-time filter** (`wordlist._filter`) guarantees no reserved
  word can leak into the corpus even if one is added by mistake (tested).
- Picked with a CSPRNG (`secrets.SystemRandom`); a caller passes `exclude=` the words already used on
  this machine+archive so re-mints don't collide (prototype `namegen.pick_word`).

This grammar allows **N operators per machine per archive** (distinct words) and **N machines per
operator** (distinct short ids). The word is the human-friendly handle the custodian reuses as the
operator-service name (§4).

### `<username>` (user) — the user's chosen handle
For a **user** identity the trailing token is the username the user claims in the archive's directory
app. It is slugified with the same `[a-z0-9-]` rule as the archive segment (single token, lowercase,
ascii) so it is filesystem/URL-safe, and it must **not** collide with `RESERVED_TERMS` (a username
`kilai` is rejected, same filter as the operator word). Uniqueness of the username itself is enforced
by the directory app's existing `by-username` pointer (book-local, single-writer — `content/account.py`),
**not** by this local naming layer; locally the username is just the trailing folder/key segment.

---

## 2. Folder layout mirrors the key name

The going-forward workspace tree **mirrors the grammar** as a 3-level path, which is exactly how it is
told apart from the legacy flat layout (§8). Root (env-overridable, prototype `pathspec.py`):

```
~/.mnem-archivist/identities/                         ← going-forward root  ($MNEM_IDENTITY_ROOT)
├── whoami.yobj                                        ← THE machine manifest (whoami-typed — §3)
└── <machine-uuid-short>/                              e.g. 1a2b3c4d/
    └── <archive-name>/                                e.g. mnembyte/
        └── <word-or-username>/                        e.g. meadow/ (operator) OR priya/ (user)
            ├── identity.json                          non-secret manifest → points AT the vault (§5)
            ├── whoami.local.yobj                      optional local cache of on-chain /whoami.yobj
            └── timeline/                              a nested app-space (studio user's discretion)
                ├── timeline.yobj                      the app yObj — pushed to remote, then KEPT or
                └── artifacts/…                        REMOVED locally at the user's discretion
```

- **Secrets are NOT in this tree.** The sr25519 seed + X25519 private stay in the **existing vault**
  (`content.vault`), keyed by `who = op/<machine-uuid-short>/<trailing-segment>` (operator) or
  `who = user/<machine-uuid-short>/<username>` (user), `deployment = <archive-name>`. Using a distinct
  `who` per identity satisfies the vault's existing `VaultCollision` guard (two identities on the same
  archive no longer clobber). Prototype `pathspec.vault_coordinates` returns this `{who, deployment}`
  pair (currently the `op/…` form; the `user/…` prefix is the same shape with a `user` bucket).
- **Key-name ↔ folder-path stay in sync by construction:** the path segments *are* the key-name
  components (`compose_key_name` and `identity_dir` consume the same three tokens). `identity.json`
  also records `key_name` verbatim, so the binding is checkable, not merely conventional.
- **The `timeline.yobj` lifecycle** (push then keep-or-remove) is per the studio user: after a
  successful push to the remote (over the mnembyte broker / kilai, server-side — the studio never
  touches the chain), the local `timeline.yobj` + `artifacts/` may be deleted freely and re-cloned
  from origin later (this is the `kilai` throwaway-worktree property — nothing local is authoritative).

Prototype path helpers are **pure** — `test_helpers_perform_no_io` asserts calling them never creates
the root.

---

## 3. `whoami.yobj` = the machine's own manifest (SAME `whoami` yType)

A single manifest at the workspace root answers **"what is this machine, and who lives on it?"** It is
the machine's own `whoami` — **the same `whoami` yType** as the per-identity one, at machine scope.
The framing (operator's): the on-chain `/whoami.yobj` is *"my session on a machine"*; this local
`whoami.yobj` is *"the machine itself"*, same shape. There is **no separate machine/device manifest
type** — it is `whoami`.

- **Type:** `/ytypes/whoami/` (the existing global type, v2.0.0), filed locally as `whoami.yobj` at
  the workspace root. It is a **local-only** file — never anchored on-chain, never run through the
  global validator as a strict operator-session instance — so it is free to be machine-scoped.
- **Machine name + self-assigned UUID + roster ride as local fields.** `whoami 2.0.0` sets **no**
  `additionalProperties: false`, so a `whoami.yobj` may legally carry extra properties. The machine
  manifest carries, as **local-only** fields:
  - `machine_name` — the human-friendly label the operator gives this machine ("Studio Laptop");
  - `machine_uuid` — the **self-assigned** uuid4 (§1); its first 8 hex is the `<machine-uuid-short>`
    used in every key name / folder path, so the manifest is self-locating against the tree;
  - `identities[]` — the local roster (below).
  These are **not** graduated to the global schema (§9b): the roster is nobody else's business, and
  `machine_name`/`machine_uuid` are local organizational data. See §9 for why this yields **no YIP**.
- **Identities hang under the machine two ways:** (a) structurally, as the
  `<machine>/<archive>/<trailing>/` subtree; (b) as the **local-only `identities[]` roster** —
  `[{key_name, kind: "operator"|"user", archive, trailing (word|username), address (ss58),
  enc_public_hex, vault: {who, deployment}, created_at, active}]`. The roster holds **both** operator
  and user identities uniformly; each entry merely *references* the identity's global type (an
  operator's on-chain `whoami`, or a user's directory `principal`) by `ss58` + `enc_public_hex`.

The filename `whoami.yobj` is intentional and matches the operator's model (same yType at machine
scope). It shares a **basename** with the per-identity on-chain `/whoami.yobj`, but the two never
share a location — the machine one is the local workspace **root**, the per-identity one is a leaf in
that operator's on-chain principal book — so there is no collision in practice.

---

## 4. Operator = a service, custodian-named

The custodian **already** names operators into the archive's ch1 principal book — this design reuses
that, it does not add a mechanism.

- **On seat (arann side):** `ops/join-accept.py` files the operator's `principal`
  (`/principals/<uuid>.yobj`, co-signed), then `ops/file-whoami.py` files the operator's on-chain
  `/whoami.yobj` (`/ytypes/whoami/`, PUBLIC, supersede-in-place, `whoami_uuid(address)`). Membership
  is an `operator_seat` (`physical/app_role.build_operator_seat`, tier ∈ reader/writer/custodian,
  folder = state). **None of this changes.**
- **Operator-as-service naming:** the operator is *also* projectable as a **`service`** record
  (`content/service.build_service`, `/services/<name>.yobj`) exactly as the provisioner names system
  services (`bootstrap_principal_book.py`: record-name at `/services/<name>.yobj`, `custody:runsOn` →
  a device, `identity:signsWith` → the ss58). **The service record name is the operator's
  `<random-word>`** — the human-friendly, per-archive-unique handle from §1. Its `custody:runsOn` edge
  points at a `/ytypes/device/` inventory record (the existing service mechanism, custodian-side);
  the machine is identified across machines by the local self-assigned `machine_uuid` (§1/§3). This is
  the concrete "operator named as a service."
- **Local ↔ custodian mapping.** The local `identity.json` stores the mapping so it is checkable:
  `{key_name, machine_uuid_short, archive, word, operator_address (ss58), enc_public_hex,
  custodian_service_name (= word), principal_book: {uuid, channel}, vault: {who, deployment}}`. The
  local `word` and the custodian's `/services/<word>.yobj` name are the **same token** — that is the
  binding.
- **service_kind.** Initially the operator-service uses `service_kind = "other"` (no schema change).
  Graduating to a dedicated `service_kind = "operator"` is the **deferred, lower-priority** schema
  delta in §9 — only once the projection is proven in the console (§9b: graduate proven types).

---

## 4b. User = a `principal` in the directory application

A **mnembyte user** is not a custodian-named service — it is a **`principal`** (`/ytypes/principal/`,
the person/org identity) registered in the archive's **directory application**: the username directory
built on the book-local **`directory_card`** primitive keyed by username (other apps instantiate the
same directory). The username-uniqueness gate + login records are the existing mnembyte account model
(`content/account.py`: `stream_account`, `/accounts/by-username/<username>.yobj`).

- **"Login using mnembyte" → a directory principal.** The user claims a username; that materializes a
  `principal` (co-signed `proof[]` binding their ss58 ↔ enc_key) + a `directory_card` keyed by the
  username. Locally this identity is materialized under the **same** tree as an operator:
  `<machine-uuid-short>/<archive-name>/<username>/…workspace…`, with its keys in the vault (`who=user/…`).
- **Same local mechanics as an operator** (folder tree, `identity.json`, vault, backup gate, roster).
  The `identity.json` for a user records `kind: "user"`, `username`, `principal_id`, `directory` (the
  directory app id) instead of `custodian_service_name`.
- **Local ↔ directory mapping:** the local `<username>` segment is the same token as the user's
  `directory_card` / `by-username` handle — that is the binding.

## 5. Local key store — well-tracked, backup-friendly

Reuses the **vault** as the single canonical secret home; adds a machine-level **index** so a user can
enumerate, back up, and restore.

- **Secrets** live only in the vault (`content.vault`, 0600, `who/deployment/<self-identifying-name>`
  tree, `VaultCollision` guard). Enumerable today via `ops/vault.py list` / `content.vault.list_vault`.
- **Index / registry (new, local, non-secret):**
  - the machine manifest `identities[]` roster (§3) — the human-facing "list my identities";
  - per-identity `identity.json` — the non-secret manifest that *points at* the vaulted secret (never
    holds seed/private bytes), mirroring the on-chain `credential` custody-record pattern
    (`content/credential.py`: WHERE + a non-secret fingerprint + lifecycle, never bytes).
- **File permissions:** vaulted secrets `0600` under an owner-only tree (existing `_write_0600`,
  `umask 0o077`); `identity.json` / manifest are non-secret but written `0600` for tidiness. The
  workspace tree is created owner-only.
- **Backup bundle** (`mnem keys backup` — gated, §7 phase): a single archive containing, per selected
  identity, the vaulted secret file(s) (seed + enc key), the `identity.json`, the machine manifest, and
  the append-only `key-backup-acks.json` custody log (§ join-request backup gate). Restore lays them
  back into the vault + workspace, refusing to clobber a different secret (VaultCollision semantics).
- **UNRECOVERABLE-IF-LOST handling.** The sr25519 seed and X25519 private are unrecoverable if lost —
  the identity is gone and must be re-minted + re-seated (addresses are dispensable; continuity lives
  in the principal). We reuse the existing **backup gate**: mint **withholds** the usable identity /
  shareable packet behind `.key-backup-pending.json` until the user confirms an off-system backup
  (`--confirm-backup "<where>"`), which appends a non-secret custody ack. The new `mnem keys` surface
  presents the same gate before an identity is marked `active`.

---

## 6. mnem-studio identity model (browse & toggle, like workspaces)

The studio user has **many identities** they browse and toggle between — **both operator identities
and user identities, uniformly** (the only difference is the trailing segment: a custodian-assigned
positive-environment word for an operator, a self-chosen username for a user; the roster carries
`kind` per §3). Reuses and extends the studio client's existing 0600 state file (`mnembyte.client`,
`~/.mnembyte/state.json`) and the `mnem-storyboard` connect flow.

- **State shape (extended, backward-compatible):** today `state.json` is a single
  `{base, token, account_id, username, api_key, default_list_id}`. Extend to
  `{active: "<key_name>", identities: {"<key_name>": {…current shape… + archive, word,
   machine_uuid_short, kind}}}`. A legacy single-identity `state.json` is read as
  `identities: {"<derived>": <old blob>}`, `active` = that one (coexistence, §8).
- **Entry — "connect / login using mnembyte"** offers three doors (all existing mechanisms):
  1. **OAuth / email+password** — the existing `mnembyte.client.signup/login` (bearer token; the agent
     never handles the password beyond that one call). Claims a username → a **user** identity (a
     directory `principal`, §4b), materialized locally as `<machine>/<archive>/<username>/`.
  2. **Local-machine private key** — mint an identity **locally first** (the §1 name, keys in the
     vault via the existing `join-request` mint), **then register** it with cloud mnembyte (the
     join/intake handshake, or a studio-API-key mint). "local creates the key → registers." This is the
     usual path for an **operator** identity (custodian assigns the word); a user may also mint-then-
     register a local key under their chosen username.
  3. **Email → join the list** — no key yet; record the email against the archive's intake list and
     wait for the invite (the existing invite-gated intake door). Becomes door 2 on acceptance.
- **Add** an identity = run a door → a new `<machine>/<archive>/<word>/` folder-space + a roster entry.
  **Select/toggle** = set `state.active` to a `key_name` (pure pointer flip; no key movement).
  **Remove** = drop the roster entry + `state.identities[key]` and, on explicit confirm, delete the
  workspace subtree — **the vaulted secret is left in place** (removal ≠ key destruction; re-add
  re-reads the vault). Never auto-deletes a secret.
- **Delivery:** a new **mnem-archivist skill `manage-your-keys`** (working title) that **bundles into
  the mnem-studio desktop app** exactly as `mnem-storyboard` does — a `skills/manage-your-keys/`
  folder + the `mnem keys` tool under `tools/`, self-updating from `mnembyte.net/skills/<name>`. It is
  the UI over the §1–§5 mechanics.

---

## 7. Phased implementation plan

Each phase is small and reviewable. **Key/wallet/vault-touching and schema-touching phases are
OPERATOR-GATED** — they do not land without explicit operator approval, and they are strictly additive
(they add new names/paths/fields; they never move, rewrite, or delete an existing key).

| Ph | Repo | Lands | Gate |
|----|------|-------|------|
| **0** | mnem-archivist | **This doc** + the pure prototype (`docs/design/prototypes/local-key-identity/`). Docs-only. | none |
| **1** | mnem-archivist | Promote the prototype to a real **pure** module `services/content/content/opname.py` (name generator + wordlist) + `content/identity_paths.py` (folder-path helper). No I/O, no key store. Unit tests. | none (pure) |
| **2** | mnem-archivist | `identity.json` + machine-manifest **read/enumerate** path (`ops/keys.py list`) — reads the vault + workspace, writes nothing. Recognizes legacy vs going-forward (§8). | none (read-only) |
| **3** | mnem-archivist | **Mint into the new tree** — extend the mint choke point so a *new* identity can be created under `identities/<machine>/<archive>/<word>/` with vault `who=op/…`, reusing the existing backup gate. Legacy mint path unchanged. | **OPERATOR-GATED** (writes keys) |
| **4** | mnem-archivist | `ops/keys.py backup`/`restore` (bundle §5) + machine-manifest write. | **OPERATOR-GATED** (writes keys) |
| **5** | mnem-archivist / mnem-studio | The **`manage-your-keys` skill** + `mnem keys` tool; extend `mnembyte.client` state to multi-identity (§6), backward-compatible. Bundle into mnem-studio. | **OPERATOR-GATED** (touches studio credential store) |
| **6** | mnem-cloud | Custodian **operator-as-service projection** (§4): file `/services/<word>.yobj` with `custody:runsOn`→device; surface in the console. `service_kind="other"` initially. | **OPERATOR-GATED** (writes ch1) |
| **7** | mnem-cloud + mnem-archivist | Optional **opt-in migration** (§8): recognize a legacy `join-keys.json`, compute its going-forward name, **copy** (never move) into the new tree + roster. | **OPERATOR-GATED** (touches keys) |
| **8** | yettagam-schema | **None required** (§9). No YIP: machine manifest reuses `whoami`, users reuse `principal`, operator-as-service reuses `service` — the global schema is untouched. Only the *optional* `service_kind="operator"` enum value could ever land here, deferred. | **OPERATOR-GATED** (global schema) — only if pursued |

Ordering rationale: pure code and read-only enumeration first (no gate), then the writing paths, then
the studio surface, then the custodian projection. **No schema phase is needed** — §9 re-pins the
delta to zero (reuse everything); Phase 8 exists only as a placeholder for the optional, deferred
`service_kind` enum value if it is ever pursued.

---

## 8. Coexistence & optional migration (HARD CONSTRAINT)

The current deployment **keeps working untouched.** Concretely:

- **Legacy is recognized and left alone.** A legacy workspace is a flat `~/.mnem-archivist/<name>/`
  (no 3-level nesting, no `identity.json`); a legacy vault key is under `who ∈ {joiner/<name>,
  operator, custodian, sudo}`. The enumerator (`pathspec.is_legacy_workspace`, tested) classifies
  these as legacy and **never rewrites, moves, or renames them.** The new tree lives under a *distinct*
  segment (`identities/`), so the two never overlap.
- **The new scheme is additive / going-forward only.** New identities get the §1 grammar; existing
  ones stay exactly where they are. `agent-mei`'s keys at their current paths, the current
  `join-request`/`join-accept` flow, and the vault layout are **not modified by any phase.**
- **Opt-in migration (Phase 7, gated).** A user may later choose to bring a legacy identity into the
  new tree. Migration is **copy-only**: read the legacy `join-keys.json` (public parts), derive
  `<machine-uuid-short>-<archive>-<word>`, **copy** the secret into the new vault `who` and write the
  workspace + roster — the legacy files are **left in place** and remain the source of truth until the
  user explicitly retires them. No destructive step is ever automatic.

---

## 9. Yettagam schema delta — RESULT: **no YIP required**

**Re-pinned per the operator's correction (machine manifest = the `whoami` yType). The result is the
best §9b outcome: REUSE everything unchanged — NO global schema change, NO YIP.** Current live schema
**6.1.0**; canonical repo `~/Projects/yettagam-net-website`.

### What each identity piece maps to

| Design piece | Global type today | Change? |
|---|---|---|
| **Machine manifest (`whoami.yobj` at root)** | **`whoami 2.0.0`** — the SAME yType, at machine scope | **NO change — reuse.** See confirmation below |
| Per-identity on-chain operator identity | **`whoami 2.0.0`** (`projects[]`) | **NO change** |
| Operator-as-service | **`service 1.1.0`** — `service_kind` enum lacks `operator` | **Reuse as-is** (`service_kind="other"`). Adding `operator` → `service 1.2.0` is an **optional** later nicety, **not required** |
| **User identity (directory user)** | **`principal 3.2.0`** + the app's book-local **`directory_card`** | **NO new global type — reuse `principal 3.2.0` as-is.** See confirmation below |
| Local key identity (key name, folder tree, `identity.json`, machine `machine_name`/`machine_uuid`/`identities[]`) | — | **NO new global field** — purely **book-local / local-only**, referencing the existing global identity by `ss58` + `enc_public_hex` (§9b default) |

**Machine-manifest confirmation (whoami reused, NOT extended).** I re-examined `whoami 2.0.0`'s actual
fields: required `{operator_address, enc_public_hex, principal_book, custodian, deployment, projects,
updated_at}`; optional `{applications (deprecated), seated_at}`; and critically **`additionalProperties`
is unset** (so a `whoami.yobj` instance may legally carry extra properties). Two facts follow:
1. whoami has **no** field named for a human machine name or a self-assigned machine UUID — so there is
   nothing to *map onto* by field-reuse; **but**
2. the machine manifest is a **local-only** file (never anchored on-chain, never validated as a strict
   operator-session instance), and whoami allows additional properties, so it carries `machine_name`,
   `machine_uuid` (the self-assigned uuid4), and the `identities[]` roster as **local-only additional
   properties** on a whoami-typed yObj.

Therefore the machine manifest **reuses the `whoami` type unchanged** — no additive field, **no YIP**.
This is exactly the "reuse unchanged → no YIP at all (best outcome)" branch the operator asked for.
The `machine_name`/`machine_uuid`/`identities[]` stay **local-only** (§9b: don't graduate local
organizational data to the global schema).

*Fallback, explicitly NOT proposed:* if a future need ever requires the machine name/UUID to be
**globally declared** (e.g. so a receiving archive validates them when one machine sends files), the
minimal change would be a small **additive, non-breaking** `whoami` bump adding an optional
`machine {uuid, name}` object (identities[] would still stay local). Noted as the fallback only — the
current design needs neither.

**`principal 3.2.0` confirmation (users reuse, do not extend).** `principal 3.2.0` carries
`principal_id`, `principal_kind` (`person`|`org`), `display_name`, `enc_key`, co-signed `proof[]`, and
`profile{full_name,email,role,organization,contact,timezone,bio}` — everything a directory user needs
(stable identity, seal target, self-verifying key binding, display handle). The **username** is the
directory app's `directory_card`/`by-username` key — **book-local**, not a global `principal` field.
So **reuse `principal 3.2.0` as-is**; `directory_card` stays a book-local, per-app primitive.

**§9b rationale (graduate proven types, not designs; book-local is the default):** nothing in this
design is genuinely cross-archive in a way an existing global type doesn't already cover. The machine
manifest is local; the roster is local; operator identity is the existing on-chain `whoami`; user
identity is the existing `principal`; operator-as-service is the existing `service`. So the global
schema is **left untouched**.

### YIP status (Phase 8)

- **Result: NO YIP.** The earlier "`device 3.2.0` add `name`" proposal is **dropped** — the machine
  manifest is `whoami`-typed, not device-typed, so `device` is not involved at all.
- The only conceivable later global change is the **optional** `service_kind="operator"` enum value
  (`service 1.2.0`), and even that is **deferred / not required** — start with `service_kind="other"`.
  If it is ever pursued it is a tiny additive enum bump, authored off `origin/main` as a Draft PR and
  taken Final→merge→deploy→re-mirror by the maintainer session (per `yettagam-yip-governance`),
  **OPERATOR-GATED**. Until then: **no schema PR is opened by this workstream.**

---

## 10. Grounding map (existing mechanisms reused — not reinvented)

- **Key mint + backup gate:** `mnem-archivist/ops/join-request.py`
  (`.key-backup-pending.json` / `key-backup-acks.json`), `content/keywrap.py`, `content/keygrants.py`.
- **Vault:** `content/vault.py` (`vault_root`/`vault_path`/`deposit`/`list_vault`/`migrate_vault`,
  `VaultCollision`, `_write_0600`); `ops/vault.py` (`list`/`path`/`migrate`/`backfill`).
- **Self-identifying names + write-time gate:** `content/artifact_naming.py`.
- **On-chain identity:** `content/whoami.py` (`/ytypes/whoami/`, `whoami_uuid`), `content/principal.py`,
  `content/credential.py` (custody record, never bytes); `ops/file-whoami.py`, `ops/seed-whoami.py`.
- **Membership + service:** `physical/app_role.py` (`build_operator_seat`), `content/service.py`
  (`build_service`), `physical/agents.py` (`custody:runsOn`, `identity:signsWith` edges).
- **User / directory:** `content/account.py` (`stream_account`, `by-username` uniqueness pointer,
  `ACCOUNT_POINTER_KINDS`), the book-local `directory_card` primitive
  (`services/mnembyte/mnembyte/mnembyte_app.py`); global `principal 3.2.0`.
- **Custodian projection (ch1):** `mnem-cloud/services/custodian-session/.../principal_reader.py`
  (`WHOAMI_PATH`, `SERVICES_FOLDER`, `MEMBERS_ACTIVE_FOLDER`), `book_backends.py`;
  `services/provisioner/.../steps/bootstrap_principal_book.py` (operator/service naming convention).
- **Studio delivery + credential store:** `mnem-studio/README.md` (skills + tools bundle,
  self-update), `tools/mnembyte-client/client.py` (`~/.mnembyte/state.json`, 0600);
  `skills/mnem-storyboard/`.
- **Global schema (reused unchanged):** `yettagam-schema/yettagam-net-website/ytypes/{whoami,service,principal}/…`.

---

## 11. Open decisions for the operator

- **D1 — machine-manifest filename & type. RESOLVED (operator):** the machine manifest is
  `whoami.yobj`, the **same `whoami` yType** at machine scope (not a device-typed manifest). The
  basename matches the per-identity on-chain `/whoami.yobj` but they never share a location, so no
  practical collision (§3).
- **D2 — `machine-uuid-short` length.** **Recommendation: 8 hex (32 bits)** of the self-assigned uuid4.
  Bump to 10–12 only if a single operator runs so many machines that 32-bit clash risk matters
  (unlikely).
- **D3 — machine id source. RESOLVED (operator):** a **self-assigned uuid4**, generated once and
  stored locally (a local organizational id to disambiguate cross-machine file sends). **Not** hashed
  or derived from OS/hardware. `<machine-uuid-short>` = its first 8 hex.
- **D4 — `service_kind="operator"`.** **Recommendation: defer** (start `other`, graduate to a global
  enum value only once the console projection is proven — §9b). This is now the *only* possible future
  global schema touch, and it is optional. Confirm.
- **D5 — going-forward root.** **Recommendation:** `~/.mnem-archivist/identities/` (one archivist home;
  `identities/` segment is the legacy/new discriminator). *Alternative:* a fresh `~/.mnem/identities/`.
- **D6 — studio `state.json` migration.** Extend the existing single-identity file in place
  (backward-compatible read). Confirm that vs a new `identities.json` next to it.
