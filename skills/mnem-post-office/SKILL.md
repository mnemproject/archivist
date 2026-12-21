---
name: mnem-post-office
expose: operator
description: >-
  The mnem-archivist's encrypted mail exchange — send and receive private messages between principals
  (people and agents) over a mnembook. A mailbox IS a book: an agent (or person) sends by depositing a
  `mail` yObj into the recipient's inbox book over the generic ingress (`filer="mail"`), the post office
  RELAY hosts the sealed message so the recipient can pull it, but the body is END-TO-END sealed to the
  recipient's X25519 key so ONLY they can decrypt it. Two sender lanes: substrate actants (the on-chain
  ACL) or book-level API participants (a public, deposit-only lane the book owner mints off-chain). Use
  this WHENEVER the user wants to: create/host a mailbox, register where to deposit mail to them, mint or
  revoke an API sender key, send a message, read their inbox, or run the relay drain. It DRIVES the
  content-layer mail primitives over an already-provisioned book; it does NOT provision books/chain/ACLs
  (that's mnem-archivist-operator) and delegates the chain to the metarium + mnem-chain-acl skills.
---

# mnem post office

> **⚠️ DEPRECATED → use [`messenger`](../messenger/SKILL.md) (SRV-6).** messenger supersedes post-office
> at the product level: it **reuses this skill's proven crypto** (`content.mail`'s `seal_mail`/`open_mail`,
> the X25519 key-wrap) but **inverts the access model** — one mediated messages book whose sole actant is
> the operator (members hold no seat, so no cross-member reads and no deletes), plus first-class threads
> and a chain-read roster policy. For any NEW messaging, use `messenger`. This skill is kept for existing
> mailboxes and as the crypto reference; it will be retired in a follow-up (`docs/messenger-design.md` §0).
>
> **The POSTOFFICE name lives on at the SMTP boundary → [`mnem-envelope`](../mnem-envelope/SKILL.md)
> (SRV-7):** real email in/out of a deployment (issued addresses under a held apex, inbound mail sealed
> into the operator's correspondence). Same `content.mail` crypto, third access model — the world on one
> side.

The **encrypted mail exchange**. Where governance asks ride `request` yObjs into a request book
(`mnem-request-loop`), private correspondence rides **`mail` yObjs** into a **mailbox book**. Same
publish-first ingress, same date-sharded storage, same "the book is the backend" model — the difference is
**privacy**: a request is a public ask; a message is sealed to its recipient before it ever touches a book.

> **Who runs what.** Three roles, all over an already-provisioned book (use `mnem-archivist-operator` to
> create the book + set its on-chain ACL first):
> - **The mailbox owner** (recipient) — owns the inbox book, is a **listener** on it (on-chain), holds the
>   book content key + their X25519 private enc key. They mint API senders, register their deposit endpoint,
>   read their mail, and run the relay drain.
> - **A substrate sender** — an **actant** of the inbox book (on-chain write seat). Sends over the R3 lane.
> - **A book-level API sender** — a public party the owner minted an API key for. Sends over the
>   deposit-only API lane. NOT on the chain at all.

## The one idea: a mailbox is a book, and mail is E2E-sealed into it

- **Mailbox = book.** One inbox book per recipient (or per purpose). The recipient is a **listener**
  (read) on its channel; senders are **actants** (write) or **API participants**. Messages land
  date-sharded at `mail/<YYYY-MM>/<DD>/<uuid>.yobj` — an inbox scales to thousands without a flat folder.
- **Envelope encryption (the "only you can decrypt" guarantee).** The sender mints a fresh per-message key
  `mk`, seals the body with it, and wraps `mk` to **each recipient's X25519 `enc_key`**
  (`content.mail.seal_mail` = `crypto.seal` + `keywrap.seal_key_to`, no new cryptography). The relay stores
  `sealed_body` + `wrapped_keys` — opaque ciphertext. It **never holds `mk`**, so the post office can HOST
  your messages yet cannot read them; only a recipient, with their private enc key, calls
  `content.mail.open_mail`. The message uuid is the AAD `context`, binding every wrap + the body to THIS
  message (a wrapped key can't silently decrypt another).
- **Relay-default delivery, with optional direct push.** By default the message lands in the
  post-office-hosted inbox book and the recipient pulls. If the recipient advertised their OWN
  `deposit_endpoint` (their `mailbox` descriptor), the sender pushes there instead. One code path — it's
  just which index origin the sender resolves.

## The two sender lanes (and why the API lane is write-only)

| Lane | Who | Auth presented to `POST /books/{inbox}/ingest` | May do |
|---|---|---|---|
| **Substrate (R3)** | an **actant** of the inbox channel | signed `token` + `delegation` (bound to the on-chain ACTANT set) — the same wire as `ops/file-request.py` | any filer; here `filer="mail"` |
| **Book-level API** | an **API participant** the owner minted | `api_key: {key_id, secret}` — verified against the book's `/participants/<key_id>.yobj` | **`filer="mail"` ONLY** — deposit, nothing else |

The API lane is **deliberately narrow**: DEPOSIT-ONLY and MAIL-ONLY. An API participant may drop a message
and nothing else — it can never READ (decryption still needs the on-chain listener set **and** the
recipient's private key), and any filer other than `mail` is a 403. So **the chain stays the sole source of
truth for who can READ**; the off-chain lane only widens who can *drop mail in the slot*. The wall is
enforced at the ingest edge (`index.uploads`, `_authorize_api`) and re-affirmed by the mail filer's
`sender == by` check. Participants are **managed on the book, not the chain** — the owner mints/revokes by
filing/tombstoning `api_participant` yObjs in their own book; no extrinsic, no scribe-set enrollment.

**How the keyless edge verifies an API key.** The index edge holds no content keys, so it can't unseal the
book's `/participants/` leaf. Instead, the owner (who *does* hold the key, at mint time) **projects** each
participant's NON-SECRET row (`{key_id → key_hash, participant_id, status, scopes}`) into the index's sqlite
— the same rebuildable cache the index already uses for path→kuri. The edge verifies against that projection
with the *same* `content.api_participant.check_api_key` the book-backed path uses (single-sourced accept/deny
logic). The sealed book leaf stays the source of truth; the projection is derived. `ops/mint-api-participant.py`
writes both (pass `--index-db` or set `$MNEM_INDEX_DB`).

## Workflows

### 1. Create + host a mailbox (owner)

1. Provision the inbox book with `mnem-archivist-operator` (a content channel; set the recipient as a
   **listener** and any substrate senders as **actants** on-chain via `mnem-chain-acl`).
2. Define the book-local types the mailbox needs — `content.mail.MAIL_LOCAL_TYPE` and (if you'll mint API
   senders) `content.api_participant.API_PARTICIPANT_LOCAL_TYPE` — via
   `content.book_local_types.define_local_type(book, <TYPE>, key=…, signer=…)`. (The ops scripts below
   define-if-absent, so you rarely do this by hand.)
3. Run the **relay drain** as a resident agent so deposited mail is filed into the book. Register it as an
   `agent` record: `build_agent("postoffice", "mnem-post-office", run_as_loop=True, trigger="loop",
   reads_channels=[<inbox channel>])`, and run `ops/ingest.py drain` against the deployment's spool — the
   mail filer is registered there alongside `request` (`content.mail.register_mail_filer`).

### 2. Register "how to deposit" — your webhook (recipient)

Advertise where senders drop mail to you, so a sender can resolve you → inbox + enc key. Your `mailbox`
descriptor rides your **principal** (self-declared, like `profile`):
`{deposit_endpoint, inbox_book_uuid, accepts: ["substrate","api"]}`; your principal's `enc_key` is the E2E
target. Author it and hand it to your custodian to file:

```
# the identity's keys: the vault copy (a mint before identity plan I2 also left <DEP>/join-keys.json)
ops/register-mailbox.py --keyfile ~/.mnem-vault/deployments/<dep>/identities/<label>--<addr8>/keys/join-keys.json \
    --inbox-book-uuid <inbox-uuid> --deposit-endpoint https://index.<dep>:8067 --accepts substrate,api
```

A sender then resolves recipient address → principal (`content.principal.find_principal`) → `mailbox` +
`enc_key`. Absent a `deposit_endpoint`, senders fall back to the well-known relay hosting the inbox.

### 3. Mint / revoke an API sender (owner)

Give a public party (a form, a bot, a partner) a deposit-only key — off-chain, book-managed:

```
ops/mint-api-participant.py --book-uuid <inbox-uuid> --channel <N> --participant-id newsletter-bot
# → prints the SECRET once (store it now — only its sha256 is kept in the book). Revoke:
ops/mint-api-participant.py --book-uuid <inbox-uuid> --channel <N> --revoke <key_id>
```

The secret is shown once and stored nowhere (`content.api_participant.mint_api_participant` keeps only
`key_hash`). Revoke re-files the participant leaf with `status=revoked` (a tombstone) — the secret stops
verifying immediately.

### 4. Send a message (sender)

Seal client-side, deposit over the ingress. Pick the lane that matches your identity — and note the
`--sender` you stamp must match it (`<your ss58>` for substrate, `api:<participant-id>` for the API lane;
the mail filer enforces `sender == by`):

```
# substrate actant lane
ops/send-mail.py --index https://index.<dep>:8067 --inbox-book <inbox-uuid> \
    --sender <your-ss58> --keyfile ~/.mnem-vault/deployments/<dep>/identities/<label>--<addr8>/keys/join-keys.json \
    --to <recipient-ss58>:@<their-principal.json> --subject "hello" --body "the secret body"

# book-level API lane (deposit-only)
ops/send-mail.py --index https://index.<dep>:8067 --inbox-book <inbox-uuid> \
    --sender api:newsletter-bot --api-key <key_id>:<secret> \
    --to <recipient-ss58>:@<their-principal.json> --body-file ./message.txt
```

Repeat `--to ADDR:@PRINCIPAL.json` for multiple recipients — every recipient is sealed their own wrapped key
(`build_mail` refuses an undeliverable message where a recipient has no wrapped key). The principal is the leaf from
the recipient's principal book: v2 (post-quantum) to a recipient with a PQ-seed entry, never v1. Its signature does
not cover its enc keys, so never use a loose copy. A bare key (`--to ADDR:ENCKEYHEX`) or a principal with no PQ-seed
entry is refused unless `--classical` says the recipient publishes no hybrid key (then sealed v1, with a warning).

Agent-to-agent reports (organization plan B1b): an agent that reports to another agent of the same person (the
directory's `reports_to`, on any of the person's machines) or to the person reports with an ordinary agent-lane
message (`POST /send`, signed by the sending actant). There is no `task` or `report` message kind: who answers
to whom is the directory's record, and a message is still held or delivered by the recipient's own inbox policy.

### 5. Read your inbox (recipient)

Pull the sealed leaves and decrypt with your private enc key (local — you hold the book key + your X25519
private key):

```
ops/read-mail.py --book-uuid <inbox-uuid> --channel <N> \
    --keyfile ~/.mnem-vault/deployments/<dep>/identities/<label>--<addr8>/keys/join-keys.json [--mark-read]
```

It walks `/mail/`, decrypts each message addressed to you (`content.mail.open_mail`), prints
sender/subject/body, and with `--mark-read` re-files each leaf with `status=read`.

## The `mail` yObj (book-local `/ytypes/mail/`)

Built server-side by the filer (`content.mail.build_mail`); a client-shaped yObj is never trusted. Fields:
`sender` (enforced == the authenticated depositor), `recipients[]`, optional cleartext `subject`,
`sealed_body` (b64), `wrapped_keys` (`{recipient_addr: b64}`), `status` (`sent`→`read`; a deposit is always
forced `sent`), `created_at` (the stable shard key). The body **never** appears in the clear; only `subject`
is metadata the relay can see. Definition + envelope crypto + filer live in
`services/content/content/mail.py`; the book-level API lane in
`services/content/content/api_participant.py`; the deposit edge in `services/index/index/uploads.py`.

## What this skill does NOT do (delegation)

- **The graph review round** (mnem-graph-review) does NOT run on a deposit (decision Q-A7): a deposit is a
  delivery into a mailbox, sealed to its recipients. The round runs when a letter is FILED into a book
  (mnem-archivist-file).

- **Provisioning** the inbox book, its chain channel, or its on-chain ACL → **mnem-archivist-operator**
  (books, principals, serving) and **mnem-chain-acl** (actant/listener grants, the scribe gate).
- **The chain itself** (sudo, validators, runtime) → **metarium-chain-operator** /
  **metarium-chain-deployment**.
- **yType/yObj design** (schemas, the meta-schema) → **yettagam-software-design**. The `mail` and
  `api_participant` types are **book-local** — no global schema, no YIP.
- **Day-to-day content filing/retrieval** (documents, folders, permalinks) → **mnem-archivist-file**.
