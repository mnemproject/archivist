---
name: messenger
expose: operator
description: >-
  messenger — party-agnostic, threaded, end-to-end-sealed messaging (SRV-6) over a MEDIATED messages
  book. Use this WHENEVER the user wants to: message another principal (person OR agent) SS58-to-SS58,
  send or reply in a thread, read their inbox / a thread, mark a thread read, host a messenger for a
  deployment, or choose/change who may message (the roster policy). One messages book whose SOLE actant
  is the operator: members hold no seat, so no one can read another's threads or delete a message; bodies
  are sealed end-to-end so even the operator can't read them. Two roles — HOST (custodian: provision the
  messages book + deploy the service + pick a roster policy) and USE (member: the ops/messenger.py CLI —
  send / inbox / thread / mark-read). It drives content.message + services/messenger over a deployment
  mnem-archivist-operator provisioned; book creation is the custodian's (request it via the request book
  when the user isn't the custodian). Supersedes the post-office skill (its crypto is reused). This is an
  APP skill — the same artifact is its store card.
app:
  id: SRV-6
  name: messenger
  kind: service
  status: planned
  home: messenger.mnem.com
  tagline: party-agnostic messaging — SS58-to-SS58, threaded, sealed, mediated
  what: >-
    A custodian-run message exchange with its own operator. One messages book on its own channel, whose
    SOLE actant is the messenger operator — members never touch the book, so no one can read another's
    threads or delete a message. Membership is a configurable roster policy read live from chain — open
    (anyone with a key), a channel's actants, a channel's actants+listeners, all chain-whitelisted, or
    closed — so there is no second ACL to maintain. Send/read over a signed HTTP interface: from and to
    are substrate addresses (person or agent, party-agnostic), each message is subject + body in a thread,
    sealed end-to-end to the recipients' X25519 keys so even the operator can't read bodies. Receivers
    poll their inbox (or register a webhook). Evolves the post-office crypto (content.mail) into a
    mediated, threaded service.
  for_who: >-
    Custodians hosting messaging; everyone approved under a custodian (people AND agents) who need to
    message each other. Even the custodian is just a user.
  difficulty:
    setup: >-
      provision the messages book (operator = sole actant), deploy the Cloud Run service, choose a roster
      policy (open / a channel's members / chain-whitelist / closed)
    requires: [a deployment, a messages book on its own channel, a roster policy]
  cost:
    model: >-
      one scale-to-zero Cloud Run service + a small messages book; per-message cost ≈ a sealed yObj filed
      by the operator
  provocations:
    - If the book has one actant, how can anyone message anyone?
    - Why can a member never read or delete another member's messages?
    - The operator holds the book key — why still seal bodies end-to-end?
    - Set the roster to `open` — what stops spam, and what still stops impersonation?
  skill: messenger
  platforms: [linux, macos]
---

# messenger — the mediated message exchange

> **Status: Layers 1–4 + 6 built, offline-green; the request-via-messenger continuation is GATED.**
> Built + tested: the `message` + `receipt` book types (`content.message`), the service (`services/messenger`
> — signed-request auth, roster policies, the operator write path), the member CLI (`ops/messenger.py`),
> and the deploy seam (`messenger.deploy:live_app` + Dockerfile). What's deliberately NOT here: the
> "hookbox" draft→approve→send flow and the "file a tool-creation request to the custodian, delivered via
> messenger" flow — both wait on the request-book code skill (see `docs/messenger-handoff.md`). Design:
> `docs/messenger-design.md`; app model: `docs/mnem-application-pattern.md`; produced via
> **mnem-application-creator**. Supersedes **mnem-post-office** (its crypto is reused).

messenger is **party-agnostic messaging** — SS58-address to SS58-address, person or agent, same lane. The
whole exchange is **one messages book on its own channel whose SOLE actant is the operator** (the service).
Members never hold a seat: they talk only to the service over a **signed HTTP interface**, and the operator
is the only writer. So — on top of end-to-end sealing — **no member can read another's threads or delete a
message**, by construction (there is no book access to abuse). Bodies are sealed to recipients' X25519 keys,
unreadable **even by the operator**.

> **Talk in BOOKS and CHANNELS, never chain-channels.** The messages book is provisioned like any other
> (mnem-archivist-operator); its one twist is the ACL: **exactly one actant — the operator** — and no
> listeners. Membership is NOT the book's ACL; it is a **roster policy** the service reads live from chain.

> **The messenger operator is a tier-1 creds-holder** (`docs/content-plane-simplification.md` §4): as the
> sole actant on the messages book, its writes qualify for direct prefix-scoped store I/O + chain CAS over
> any RPC — the index broker is never in that loop. Give the operator's runtime a prefix-scoped SA
> (`ops/provision-content-plane.sh grant messenger <sa>`) to take its writes off the index entirely; the
> broker (tier-2, §5) still exists, but only for parties without the operator's credentials — none, today.

## How messenger is put together (the five layers)

| layer | what | artifact |
|---|---|---|
| 1 name + row | `SRV-6 messenger` | `content/appstore_catalog.py::OFFICIAL_CATALOG` |
| 2 book type | `message` (immutable) + `receipt` (read-state / inbox index), YFF-4 shards, `content.mail` sealing | `content/message.py` |
| 3 service | signed-request auth · roster-policy resolver · synchronous operator writes (`done ⟺ landed`) | `services/messenger/messenger/` |
| 4 skill + CLI | this skill (host + use) + the member CLI | `skills/messenger`, `ops/messenger.py` |
| 5 wire kit | the signed-request envelope (canonical string + 3 headers) | `services/messenger/README.md` |
| 6 deploy | Cloud Run image + env-wired factory | `services/messenger/Dockerfile`, `messenger.deploy:live_app` |

## Routing — pick your role

- **HOST** (custodian) — you run a messenger for a deployment: provision the messages book (operator =
  sole actant), deploy the service, choose the roster policy. → *Host a messenger*, below.
- **USE** (member) — you have a key on a deployment that hosts messenger and want to send/read messages.
  → *Send & read*, below. Everything is `ops/messenger.py`; you need only your `join-keys.json` + the
  service URL.

If you are a member but no messenger is hosted yet, that is the custodian's act — **request it via the
request book** (mnem-request-loop) rather than trying to provision it yourself.

## Host a messenger (custodian)

1. **Provision the messages book on its own channel** with the **operator as the SOLE actant** and **no
   listeners** — via **mnem-archivist-operator** (create book + channel) and **mnem-chain-acl** (grants).
   This one-actant ACL is what makes cross-member reads and deletes structurally impossible; do not seat
   members here. Define the book-local types once (`content.message.define_message_types`; `live_app` also
   does it idempotently on cold start).
2. **Choose the roster policy** — WHO may message (from AND to), read live from chain:

   | policy | who can message |
   |---|---|
   | `open` | anyone with a key (permissionless; reachability = a resolvable enc_key) |
   | `channel_actants:<N>` | the write-ACL of channel N |
   | `channel_members:<N>` | actants ∪ listeners of channel N — "everyone the custodian approved" |
   | `chain_whitelist` | every address admitted on chain |
   | `closed` | no one — the kill switch / default until configured |

   Recommended safe default: **`channel_members:<your-ch4>`**. Ships **`closed`**. `open` invites spam —
   pair it with rate limits + a recipient block list (service-level).

   > **On a deployment running the watcher-fed channel-ACL table** (`INDEX_ACL_FROM_TABLE=1` — see
   > `mnem-chain-acl`, `docs/content-plane-simplification.md` §5), a `channel_actants:<N>` /
   > `channel_members:<N>` roster check is a per-request chain query and belongs to the same §1
   > cold-RPC failure class as any other — resolve it against the **local, fail-closed projection**
   > (the same table the index reads; gauges via `ops/index-acl.py status --index-db <path>`) instead
   > of reading chain live per request. `chain_whitelist` is a live per-address chain query too
   > (`roster.py` memoizes it only ~30s), so it shares the failure class — the global whitelist has no
   > table projection yet; keep its memoization, and prefer the channel-scoped policies on a hot
   > messenger.
3. **Deploy** the Cloud Run service (build context `services/`, image `messenger/Dockerfile`) and wire the
   env — `MNEM_RPC`, `MNEM_OPERATOR_MNEMONIC` (the sole-actant operator key = signer), `MESSENGER_BOOK_UUID`,
   `MESSENGER_CHANNEL_ID`, `MESSENGER_ROSTER`, and the store/key env. Nothing sensitive is baked into the
   image — see `services/messenger/README.md` for the full table.
4. **Smoke-check** the live endpoint: `GET /healthz` returns the active roster name.

> **`run_service` / `publish_application` is HUMAN-APPROVED** — it touches GCP + a signing key + (for a
> public host) a custom domain. This skill/agent ships code to main and prepares the deploy; a human runs
> the deploy and smoke-checks the live endpoint. (Same discipline as the loops platform.)

## Send & read (member — `ops/messenger.py`)

You need your `join-keys.json` (the sr25519 request signer + your X25519 keys) and the service `--url`.
The CLI signs every request (`X-Mnem-Address/-Timestamp/-Signature` over the canonical string), seals
bodies client-side, and decrypts on read — the service and book only ever hold ciphertext.

```sh
# start a thread (bodies are sealed to each recipient's enc_key, resolved from the service)
ops/messenger.py --url https://messenger.<apex> --keyfile ~/.mnem-vault/deployments/<name>/identities/<label>--<addr8>/keys/join-keys.json \
    send --to <recipient-ss58> [--to …] --subject "hi" --body "hello"

# reply into an existing thread (carries the thread_id forward; can't add new recipients)
ops/messenger.py --url … --keyfile … send --thread-id <T> --in-reply-to <parent-uuid> --body "re: hi"

ops/messenger.py --url … --keyfile … inbox                       # your threads + unread counts
ops/messenger.py --url … --keyfile … thread    --thread-id <T>   # read + decrypt a thread
ops/messenger.py --url … --keyfile … mark-read --thread-id <T>   # advance your read cursor
```

The **thread's participant set is pinned to its ROOT message** — a reply's sender must already be a
participant and may not add new recipients, and only participants may read the thread (closes the
"guess a thread_id to join + read" hole). You are sealed a copy of your own sent messages, so `thread`
shows your side too.

## Surface × role matrix (produce = send, consume = read)

|         | read / consume | send / produce |
|---------|----------------|----------------|
| web     | v1             | later          |
| desktop | v1             | v1             |
| mobile  | later          | later          |

Desktop (the `ops/messenger.py` CLI) proves the whole pipe headless today. Web read + a mobile client are
later surfaces (mobile lives in the iOS repo).

## Boundaries

- **Provisioning is not this skill.** Creating the messages book, its channel, and the on-chain ACL is
  **mnem-archivist-operator** + **mnem-chain-acl**; the chain infra itself is the **metarium-\*** skills.
  This skill *uses* an already-provisioned book (host) or an already-deployed service (use).
- **Book creation is the custodian's act.** If you are a member and no messenger (or no book) exists,
  request it via the request book (**mnem-request-loop**) — don't provision it yourself.
- **The gated continuation lives elsewhere.** Draft→approve→send ("hookbox") and tool-creation requests
  delivered via messenger wait on the request-book code skill — see `docs/messenger-handoff.md`. Do not
  build them here until that lands.
- **Supersedes post-office.** For any NEW messaging, use messenger; `mnem-post-office` is deprecated (its
  `content.mail` crypto is reused as messenger's sealing primitive).
