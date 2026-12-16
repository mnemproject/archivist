# messenger (SRV-6) — design

> **Status: design.** Built through `mnem-application-creator`. Party-agnostic messaging —
> substrate-address to substrate-address, threaded, end-to-end sealed, delivered through a mediating
> service. Evolves **post-office** (`skills/mnem-post-office`, never carded): reuses its proven crypto
> (`content.mail.seal_mail` / `open_mail`, X25519 key-wrap) but **inverts the access model**.

## 0 · The one idea, and how it differs from post-office

| | post-office | **messenger** |
|---|---|---|
| unit | a mailbox = the **recipient's** book | ONE **messages** book for the whole service |
| who can write | actants of the inbox channel, or minted API keys | only the **operator** (the service) |
| who can read the book | any listener on the channel (sees all envelopes) | **nobody** but the operator |
| privacy | E2E sealing only | E2E sealing **and** access mediation |
| delete protection | version trail only | **structural** — members have no seat to delete with |
| membership | per-book ACL, seat by seat | a **configurable roster policy** (open · channel actants · channel members · all chain-whitelisted · closed), read live from chain |
| threads | none | first-class |

The inversion: in post-office a member holds a chain seat on the book and privacy rests entirely on
encryption. In messenger the **messages book lives on its own channel whose SOLE actant is the messenger
operator**. Members never get a seat. They talk only to the service over a signed HTTP interface; the
service authenticates them, enforces "you see only your own threads," and is the only writer. Two guarantees
fall out for free:

- **No cross-member reads** — there is no book access to hand out, so no one can walk the tree and read
  another's ciphertext or even its envelope metadata.
- **No unauthorized deletes** — only the operator key writes, so a member literally has no authority to
  delete or overwrite anything.

This is the **single-writer service** model already proven by `services/loops/live/app.py` (sign-in) and
`services/intake` (join) — pointed at **substrate-signature auth** instead of passwords, and syncing its
roster **from the chain** instead of an accounts book.

## 1 · Name + row

- **messenger** · `messenger.mnem.com` (informational only) · **SRV-6** (`kind="service"`, custodian-run).
- Registered: `SRV-6` in `services/content/content/appstore.py::OFFICIAL_CATALOG` (done).
- **Greenfield** — nothing is live yet, so messenger is *the* messaging product, not a peer of post-office.
  It **reuses** post-office's proven crypto (`content.mail`'s `seal_mail` / `open_mail` / `mail_context` —
  correct, keep it as the sealing primitive) but **supersedes** the post-office skill, which is retired
  rather than carried alongside. `content.message` is the primary type.

## 2 · Book type (schema-first → yettagam-software-design)

Two book-local yTypes in the single messages book. **Messages are immutable; read-state is separate** —
so flipping "read" never rewrites a message (or its ciphertext), and one recipient's state can't clobber
another's.

### `message` (immutable content) — `/ytypes/message/`
Superset of post-office's `mail` yObj + threading:

| field | type | note |
|---|---|---|
| `sender` | ss58 | authenticated == the signer of the /send request |
| `recipients` | [ss58] | every one must have a `wrapped_keys` entry (deliverability wall) |
| `subject` | str | cleartext thread subject; set on the thread root, echoed on replies |
| `sealed_body` | b64 | `ChaCha20-Poly1305(body, mk, AAD=uuid)` — opaque to the operator |
| `wrapped_keys` | {ss58: b64} | per-recipient `mk` sealed to their X25519 `enc_key` |
| `thread_id` | str | stable thread key (hash of root: sender+sorted-recipients+subject+nonce) |
| `in_reply_to` | str? | parent message `uuid` (linear/tree reconstruction) |
| `seq` | int | monotonic within the thread; assigned by the operator at file time |
| `created_at` | ISO | stable shard key |
| `uuid` | str | deterministic (sender, recipients, created_at, subject, nonce) |

Reuse `content.mail.seal_mail` / `open_mail` / `mail_context` verbatim for the sealed fields — no new crypto.

### `receipt` (per-recipient view) — `/ytypes/receipt/`
One per `(recipient, thread)`. Doubles as the recipient's **inbox index**:

| field | type | note |
|---|---|---|
| `recipient` | ss58 | whose view this is |
| `thread_id` | str | the thread |
| `subject` | str | denormalized for a cheap inbox listing |
| `participants` | [ss58] | thread membership (the authz set for GET /thread) |
| `last_seq_seen` | int | read cursor; unread = thread head seq − this |
| `updated_at` | ISO | for inbox ordering |

Written/updated by the **operator** on every send (bump head, create receipts for new participants) and on
mark-read (advance `last_seq_seen`). Fully rebuildable from `threads/` — a cache with authority, like the index.

### LBFS layout (shard growing folders day one — YFF-4 hash-prefix)
```
threads/<aa>/<thread_id>/<NNNN>-<uuid>.yobj     # canonical messages, ordered by seq within a thread
receipts/<recipient_ss58>/<aa>/<thread_id>.yobj  # per-recipient inbox / read-state
```
- `GET /thread/{id}` = read one `threads/<aa>/<id>/` prefix.
- `GET /inbox` (for addr) = walk `receipts/<addr>/` — bounded by threads that addr is in.
Exact yType inheritance (`/ytypes/base/`), demo-yObj validation, and shard widths → **yettagam-software-design**.

## 3 · Ingest — a mediating service, NOT a drain filer

Members are **not** actants of the messages book, so the generic ingress (`filer=`, R3-against-actant-set)
does not apply. The messenger Cloud Run service **is** the ingest. It introduces a **third auth lane**
alongside R3-actant and API-key: **detached substrate signature verified against the live roster policy.**

Every request carries a detached sr25519 signature by the acting address over the canonical request body
(reuse the platform kit's canonical-JSON + signing; verify with the same `verify(address, msg, sig)` used
for principals). Endpoints:

| method | who | does |
|---|---|---|
| `GET /enc-key/{addr}` | any member | returns the verified X25519 `enc_key` + membership status for `addr` (proxies `find_principal`) so a sender can seal E2E **before** sending |
| `POST /send` | sender | verify sig binds to `from`; check `roster.allows(from)` **and** `roster.allows(to)` for every recipient; operator files the `message` (client already sealed body + wrapped keys — service never sees plaintext) and updates each recipient's `receipt` |
| `GET /inbox` | caller | verify sig; return **only** `receipts/<caller>/` (thread summaries + unread) |
| `GET /thread/{id}` | caller | verify sig; iff caller ∈ `participants`, return the sealed messages; **client decrypts** with its X25519 private key |
| `POST /mark-read` | caller | verify sig; advance caller's `receipt.last_seq_seen` (own view only) |
| `POST /hooks` | caller | *(optional)* register a webhook URL + shared secret; service POSTs a content-free "new message in thread X" notice on delivery. **Poll is the baseline; the hook is opt-in.** |

E2E holds end to end: the sender seals with `content.mail.seal_mail` to each recipient's `enc_key` client-side;
the service and book hold only ciphertext; the recipient unwraps with their X25519 private key on read.

### Write discipline — `done ⟺ landed` (PR #77)
The operator's write path is **synchronous**, not spooled: a `/send` files one `message` + N `receipt` yObjs
into the messages book, then **anchors the new root ONCE** and **verifies the live chain root advanced to
it** before returning success — the same invariant `ops/ingest.py::cmd_drain` now enforces. Reuse
`bootstrap.stack.Stack.anchor_book(book_uuid, channel_id, signer=...)` and re-read
`channel_custodian_metadata(channel_id)` to confirm `chain_root == book.root_kuri`; if the anchor did not
land, the `/send` fails (the client retries) rather than reporting a message that isn't reachable from the
chain. A `mark-read` (one `receipt` rewrite) anchors the same way. This is why the service writes directly
rather than through the generic ingress spool — an interactive send needs the landed confirmation inline,
and the anchor-and-verify discipline gives exactly that.

### Roster — a configurable policy, read live from chain (no second ACL to maintain)
Membership is **not** hardcoded. Each messenger instance is configured with one **roster policy** — a
resolver `Roster.allows(address) -> bool` (+ optional `members() -> set | None`, `None` = unbounded) backed
by chain reads, cached and refreshed on the `ops/watch-channels.py` chain-watch hook (or a short TTL). The
policy governs who the service accepts a send **from** and **to**; the book model underneath is unchanged.

| policy | who can message | backed by |
|---|---|---|
| `open` | anyone with a key — the widest, permissionless. `allows()` always true; reachability = the recipient has a resolvable `enc_key` | none (identity only) |
| `channel_actants:<N>` | write-ACL of channel N | `channel_actants(N)` |
| `channel_members:<N>` | actants ∪ listeners of channel N (read+write ACL) | `channel_actants(N)` ∪ `channel_listeners(N)` |
| `chain_whitelist` | every address admitted on chain (the whitelist / scribe set) | the on-chain whitelist query |
| `closed` | no one — kill switch / not-yet-open default | empty |

`channel_members:<ch4>` reproduces the original "everyone the custodian approved" case (`{custodian} ∪
{agents} ∪ {sudo} ∪ listeners`) without seating anyone on the messages channel. `open` is the fully
party-agnostic public exchange. Recommended safe default for a custodian deployment:
`channel_members:<ch4>`; ship with `closed` until configured. (`open` invites spam — pair it with per-sender
rate limits and a recipient-side block list; both are service-level, no schema change.) Policies are
single-select per instance for v1; composition (e.g. actants ∪ an explicit allowlist book) is a later add.

## 4 · Skill + workspace

- **`messenger` skill** — two roles:
  - **host** (custodian): provision the messages book on its own channel with the operator as **sole
    actant** → **mnem-archivist-operator**; grants/ACL → **mnem-chain-acl**; deploy the Cloud Run service
    and configure its roster policy (§3). `run_service`/`publish_application` is **human-approved** (not in the
    auto-allowlist) — ship code to main first, deploy, then smoke-check the live endpoint.
  - **use** (member): `ops/messenger.py` (send / inbox / thread / mark-read) proves the whole pipe headless.
- **Surface × role matrix** (produce = send, consume = read):

  |        | read / consume | send / produce |
  |--------|----------------|----------------|
  | web    | v1 | later |
  | desktop| v1 | v1 |
  | mobile | later | later |

## 5 · Wire kit

Reuse the platform kit (canonical JSON + sr25519 signing + `content.mail` sealing). The one new wire piece
is the **signed-request envelope** (detached sig over canonical body) shared by every endpoint — small,
documented in the kit; no heavy app kit (unlike loops's HLS). Mobile client lives in the iOS repo, later.

## 6 · Build order (checklist)

1. ✅ Name + SRV-6 row taken (`appstore.py`); `messenger.mnem.com` reserved.
2. ✅ Book type — `content/message.py` (`message` + `receipt` yTypes, YFF-4 shards) via
   yettagam-software-design; reuses `content.mail` crypto; tests in `content/tests/test_message.py`.
3. ✅ Service — `services/messenger/` app (signed-request auth, roster-policy resolver, operator writes,
   `done ⟺ landed` anchor), modeled on the single-writer services; `deploy.live_app` cold-start seam.
4. ✅ Skill (`skills/messenger/SKILL.md`, house style, host + use roles + surface matrix) + `ops/messenger.py`
   (send / inbox / thread / mark-read) + `tests/test_messenger_ops.py`.
5. ✅ Wire kit note (signed-request envelope) — `services/messenger/README.md`.
6. ◑ Register: card ships in `OFFICIAL_CATALOG` (filed by `seed_official`; run `ops/appstore.py seed` on a
   deployment to file it live); platform-plan §1 reference ✅; hygiene gate `ops/check-skill-names.sh`
   green for `messenger`; Dockerfile + packaging test ✅.
7. ⛔ GATED (request-book code skill) — request-via-messenger + draft→approve→send. See the handoff.

## 7 · Decisions (resolved)

- **Greenfield — messenger supersedes post-office.** Nothing is live; the post-office skill is retired, its
  crypto (`content.mail`) kept as the sealing primitive under `content.message`.
- **Roster is a configurable policy** (§3) — `open` / `channel_actants` / `channel_members` / `chain_whitelist`
  / `closed`, read live from chain, single-select per instance for v1. Not a hardcoded ch4 set.
- **Read-state as separate `receipt` yObjs**, not a field on `message` — required for immutable messages +
  multi-recipient (a status field would force a ciphertext rewrite per read and let one recipient clobber
  another). `receipt` also **doubles as the inbox index** — book-native, rebuildable, no side datastore on a
  scale-to-zero service.
- **Auth = detached sr25519 sig verified against the roster**, a third lane distinct from R3-actant and
  API-key — because membership is party-agnostic substrate identity resolved from chain, not owner-minted
  keys, and members do no capability-scoped book writes (so R3's delegation machinery is unneeded).
- **Synchronous `done ⟺ landed` write path** (§3) — the operator files + `anchor_book` + verifies the live
  chain root inline; `/send` fails rather than reporting an unlanded message.
