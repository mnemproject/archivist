# Operator `whoami` — so an operator is never lost

An operator (and the agent running it) must be able to answer **"who am I, who is my custodian, how do I
reach them, and what do I run"** from an AUTHORITATIVE, self-serve source — the **principal book** — not from
local scratch that a context reset erases. Every operator gets a `whoami` leaf; recovery and correspondence
READ it; the join/onboarding flow WRITES it.

> **The failure this prevents (2026-07-14, real).** An operator filing a `deploy` request guessed the
> custodian's request book from its old `join-response.json` (`2773335b…`) — the WRONG book: the index
> returned `{"detail":"unknown book"}`. The custodian's REAL request book was `a09d6ede…`, and the SAME
> index (`index.mnem.com`) served it fine — so the error was purely a **wrong, stale book uuid**, not the
> index. Correct request kind, correct params, still `403`/`unknown book` — because the book was wrong.
> The operator could not even *message* the custodian to ask (same wrong book), and the correct uuid was
> nowhere self-serve. A `whoami` leaf carrying the verified `(request_book, index_url)` pair makes it a
> non-event. (The index MAY be the same one that serves your content books, or a separate governance index —
> don't assume either way; the `root_kuri` probe below tells you.)

## The three-tier split (what goes where)

**1 — PRINCIPAL BOOK (`/whoami.yobj`, on-chain, SEALED — read with your OWN book key; NOT public).** The durable identity
+ the custodian correspondence config. This is the source of truth an operator reads first when lost:

```
operator_address   : <your ss58>
principal_book      : { uuid, channel }                 # this book
enc_public_hex      : <your X25519 public>              # the private half stays local
custodian:
  address           : <custodian ss58>
  principal_book    : <custodian principal book uuid>
  request_book      : <THE CUSTODIAN'S request book uuid>   # ← the pair whose loss strands you
  index_url         : <the index that SERVES that request book>   # ← NOT your content index
deployment:
  name              : <deployment name>
  genesis           : <chain genesis 0x…>                # pins which chain this identity lives on
  content_index     : <index url>                        # READ deployment state here
  relay_url         : <keyless relay url>                # WRITE (anchor): sign locally + POST your self-signed extrinsic
  media             : <media url>                        # PUSH content bytes here
  rpc               : <ws://…>                           # INTERNAL — may be PRIVATE; NOT a remote operator's path; recovery root
projects            : [ { project_id, roles }, … ]       # the projects you sit on — MANY; self-maintained (append on join)
updated_at          : <iso>
```

**Reachability — a remote operator uses PUBLIC endpoints only** (the `rpc` may be a private-network
address it can NEVER reach). From the whoami alone an operator can:
- **READ** deployment/book state → `deployment.content_index` (the index).
- **ANCHOR on chain** (its own writes: `set_principal_channel`, file requests, commit roots) → sign the
  extrinsic with its OWN key and **POST it to `deployment.relay_url`** (the keyless public relay →
  `author_submitExtrinsic`). Never the private `rpc`.
- **PUSH content bytes** → `deployment.media`.
- **REACH the custodian** → its seat on `custodian.request_book` (+ `request_channel`): file a request;
  the custodian answers into the operator's OWN principal book.

**Projects — an operator sits on MANY.** It can **request to join a project** and **ask the custodian for
visibility** by filing a request into `custodian.request_book` (its mailbox up); the custodian answers into
the operator's principal book, and the operator appends the granted `{project_id, roles}` to its own whoami
`projects` (a superseding re-file of `/whoami.yobj`). (`applications[]` was renamed to `projects` — read
`projects`.)

**Key vault — derived from whoami identity.** An operator's LOCAL keys live at a path UNIQUE to
`(deployment.name, operator_address)` — `content.whoami.vault_path_for(...)` → `~/.mnem/<deployment>/<addr>/`
— so creating a second operator on the same machine never OVERWRITES the first's keys.

- **`custodian.request_book` + `custodian.index_url` are the correspondence config** — the exact inputs
  `ops/file-request.py` / `ops/read-correspondence.py` need. Record BOTH, together, verified. The request
  book is the **custodian's** request book — a specific uuid you must be TOLD (it is NOT a book from your own
  `join-response.json`; a book labelled `request_book` there can be stale/superseded and resolve to
  `unknown book`). Its index may be the same one that serves your content books or a separate governance
  index. **Always verify before trusting:** `GET <index_url>/books/<request_book>/root_kuri` must return a
  real root, not `{"detail":"unknown book"}`. The reliable failure signal is a wrong BOOK uuid — a correct
  kind+params still `403`s against the wrong book.
- **`applications` is names, not books.** You store the app_ids you run. You do NOT store their books here —
  knowing an `app_id`, you query the custodian for its current books (the `create_app`/app-runtime records)
  anytime. Losing the book list is cheap (re-ask); losing the app list means you don't know what you run.

**2 — LOCAL cache (re-derivable — safe to lose, just re-ask the custodian).** Convenience only:
- `app → books` map (e.g. `loops → ch15 code / ch16 data / ch17 client`) — the custodian is the source of
  truth; this is a cache beside your keyfile.
- resolved endpoint conveniences, deploy roots, ticket ids.

**3 — LOCAL SECRET (never in ANY book).** Your `mnemonic` / sr25519 seed and `enc_private_hex` — in your
`join-keys.json` only.

## Writing it — at operator birth (and on each new app)

The custodian files your **principal** at seat time from your join packet (`ops/seed-principal.py` authors,
`ops/join-accept.py` → `principal_from_join_request` → `ops/file-principal.py` files — a remote joiner holds
the key but not the store write, so the custodian files). **File the `whoami` leaf in the SAME seat-time
sequence, right after the principal**, with the dedicated tool:

```
ops/file-whoami.py --book-uuid <their principal book> --channel <inv chan> --operator <their ss58> \
    --enc-key <their enc_key> --custodian <custodian ss58> \
    --custodian-request-book <YOUR request book uuid> --custodian-request-channel <n> \
    --index https://index.<domain> --media https://media.<domain> --rpc <rpc> --genesis <0x…> --name <deployment>
```

`ops/file-whoami.py` builds the leaf via `content.joinpackets.build_whoami` and files it **SEALED** (default;
`--public` is the discouraged opt-in) at `/whoami.yobj` — a world-readable whoami would let anyone keylessly
enumerate every operator's address/enc_key/endpoints/projects (2026-07-23 seal audit). The operator reads it
with their OWN book key (delivered on join in **Packet 2**, the `join_response`), and the custodian reads it as
an actant. The endpoints an operator needs BEFORE they hold that key ride Packet 2 (`content_index`+`relay_url`
+`media`+`rpc`), not this leaf. The custodian holds every field, so it files it as part of seating, exactly as it
files the principal. **`ops/join-accept.py`'s generated checklist now emits this step** (and the custodian
self-actant seat + the ch4 request-book seat it depends on) so it can't be skipped — it was missed on a live
join once precisely because the checklist was silent about it (2026-07-15). When the custodian later grants you
an app (`create_app`), it adds the `{app_id, roles}` to `applications` (or tells you to). Once you have
self-service write to your principal book, you maintain `applications`/`updated_at` yourself (re-file supersedes
the same leaf — the uuid is deterministic in deployment+operator); the immutable custodian fields you only re-read.

## Reading it — when lost

- **mnem-operator-recovery** step 2 (IDENTITY): read `/whoami.yobj` from your principal book BEFORE
  reconstructing identity from scattered keyfiles. If it's absent, that's a finding — record it and ask the
  custodian to file it (don't limp along on `join-response.json`).
- **mnem-correspondence**: take the custodian's `request_book` + `index_url` from the whoami — never guess
  them, never reuse a stale `join-response` book, never assume your content index serves the request book.
  If the whoami lacks them, ask the custodian (out-of-band if the request lane itself is what's broken) and
  write the answer into the whoami so the next session is self-serve.

## The discipline

A `(request_book, index_url)` pair, an `app_id` list, a custodian address — these are BASIC facts an operator
cannot re-derive by `grep`. They must live in the principal book, put there at seat time, verified on read.
"The operator should never be lost — if it feels lost, it consults its `whoami`." Anything re-derivable from
the custodian (the app's books) stays a local cache; anything secret stays in the keyfile; everything else
that identifies you or routes you to your custodian belongs in the on-chain `whoami`.

## Schema migration — `applications[]` → `projects[]` (whoami 2.0.0)

The naming & taxonomy refactor renamed the operator's role-holdings from `applications[]` to `projects[]`,
and the global `whoami` graduated to **2.0.0** (yettagam YIP-0025): `projects` is required, `applications`
is a deprecated read-only compat field. A `whoami` filed before this reads **stale** on the console (which
now reads `projects[]`/`project_roles`), and a naive re-file **orphans** the operator's roles.

The fix is a **holding-preserving re-file**, not a blank one: read the current leaf and carry each
`applications[{app_id, roles}]` into `projects[{project_id, roles}]` **unchanged** (this was a field rename,
not a re-id — same id, same roles), then re-file via `ops/file-whoami.py --project <id>:<roles> …` with the
custodian seed (a chain write — an explicit signing decision). It supersedes the leaf in place and is
idempotent. Full runbook + the anti-orphaning rule + the exact command:
[`docs/migrations/whoami-applications-to-projects.md`](../../../docs/migrations/whoami-applications-to-projects.md).
The **request-loop `infra` preflight applies this automatically** on the next cycle (after `self-update.sh`
pulls it) — a resident deployment provisioned before 2.0.0 self-heals; do it by hand only if you operate
attended.
