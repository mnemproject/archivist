# mnem messenger (SRV-6)

Party-agnostic, threaded, **end-to-end-sealed** messaging over a **mediated** messages book. SS58-address
to SS58-address (person or agent — same lane), delivered through a service that is the book's **sole
writer**. Full design: [`docs/messenger-design.md`](../../docs/messenger-design.md). Member CLI:
[`ops/messenger.py`](../../ops/messenger.py). Host/use skill: [`skills/messenger`](../../skills/messenger).

## The one idea (and why it's safe)

The messages book lives on **its own channel whose SOLE actant is the messenger operator**. Members never
hold a seat — they talk only to this service over a **signed HTTP interface**, the service authenticates
them and enforces *"you see only your own threads,"* and the operator is the only writer. Two guarantees
fall out for free, on top of the E2E sealing:

- **No cross-member reads** — there is no book access to hand out, so no one can walk the tree and read
  another's ciphertext or even its envelope metadata.
- **No unauthorized deletes** — only the operator key writes, so a member has no authority to delete or
  overwrite anything.

Bodies are still sealed end-to-end to recipients' X25519 keys, so **even the operator** (who holds the book
content key) cannot read them. This is the single-writer service model (`services/intake`, `services/loops`)
pointed at **substrate-signature auth** and syncing its roster **live from chain**.

## Endpoints (all but `/healthz` require a signed request)

```
GET  /enc-key/{address}   an address's X25519 enc_key + membership (seal a message to it before sending)
POST /send                file a message into a thread + update every participant's receipt, then anchor
GET  /thread/{thread_id}  the thread's sealed messages (participant-only; the client decrypts)
GET  /inbox               your threads + unread counts (only receipts/<you>/)
POST /mark-read           advance your own read cursor
POST /hooks               register a webhook for new-message notices. Mounted ONLY where the assembly
                          wires a deliverer (`build_app(..., notify=…)`); absent otherwise, because a
                          registration nothing can deliver on is worse than no route. Poll is baseline.
GET  /healthz             liveness + the active roster policy name
```

## The signed-request wire kit (Layer 5)

The one new wire piece beyond the platform kit (canonical JSON + sr25519 signing + `content.mail` sealing).
Every request carries three headers:

| header | value |
|---|---|
| `X-Mnem-Address` | the SS58 address acting (the `from` / caller) |
| `X-Mnem-Timestamp` | unix seconds when the request was signed (freshness / anti-replay) |
| `X-Mnem-Signature` | sr25519 signature (hex) over the canonical string |

The **canonical string** the client signs and the server reconstructs (see `messenger/auth.py`):

```
mnem-messenger:v1:{METHOD}:{path}:{unix_ts}:{sha256_hex(body)}
```

Binding method + path + timestamp + body-hash means a captured signature cannot be replayed against a
different route or a mutated body, and only within a short freshness window (default 300s). Replaying an
identical `/send` inside the window is harmless — the message uuid is deterministic, so re-filing
supersedes the same leaf. The reference client is `ops/messenger.py::signed_headers` (it signs
`canonical_request(...)` **verbatim**; `tests/test_messenger_ops.py` pins that).

E2E holds end to end: `send` resolves each recipient's `enc_key` via `GET /enc-key`, seals the body
client-side (`content.message.seal_message`, a fresh per-message key wrapped to each recipient), and the
service/book only ever hold ciphertext; `thread` returns the sealed messages and the client decrypts with
its X25519 private key.

## Roster — a configurable policy, read live from chain

Membership is not hardcoded — each instance is configured with ONE policy string (`messenger/roster.py`):

| policy | who can message | backed by |
|---|---|---|
| `open` | anyone with a key (permissionless; reachability = a resolvable enc_key) | identity only |
| `channel_actants:<N>` | the write-ACL of channel N | `channel_actants(N)` |
| `channel_members:<N>` | actants ∪ listeners of channel N | actants + listeners |
| `chain_whitelist` | every address admitted on chain | the on-chain whitelist |
| `closed` | no one — the kill switch / default until configured | — |

Recommended safe default for a custodian deployment: `channel_members:<ch4>` (everyone the custodian
approved), without seating anyone on the messages channel. Ships **`closed`**. `open` invites spam — pair
it with rate limits + a recipient block list (service-level, no schema change).

## Write discipline — `done ⟺ landed` (PR #77)

The operator write path is **synchronous, not spooled**: a `/send` files one `message` + N `receipt` yObjs,
then **anchors the book root once** and **verifies the live chain root advanced to it** before returning
success (`messenger/deploy.py::make_anchor`). If the anchor didn't land, `/send` returns **503** and the
client retries — idempotent, since the deterministic uuid re-derives the same leaf. A member is never told
a message was delivered when it isn't reachable from the chain.

## Deploy (Cloud Run)

Build context is `services/` so the sibling packages the Stack needs are copyable:

```sh
cd services
docker build -f messenger/Dockerfile -t <region>-docker.pkg.dev/<proj>/<repo>/messenger:latest .
```

Runtime env (nothing sensitive is baked into the image — keys arrive from Secret Manager / a mounted
keyring at boot; `messenger.deploy:live_app` wires them):

| var | meaning |
|---|---|
| `MNEM_RPC` | the chain RPC url |
| `MNEM_OPERATOR_MNEMONIC` | the operator key — the messages book's **sole actant** AND the signer |
| `MESSENGER_BOOK_UUID` | the messages book uuid |
| `MESSENGER_CHANNEL_ID` | its channel id (the operator-only-actant channel) |
| `MESSENGER_ROSTER` | the roster policy (default `closed`) |
| `MNEM_CLOUD_STORE_REF` | `gs://bucket[/prefix]` for a cloud-authoritative deployment (else local) |
| `MNEM_STORE_DIR` / `MNEM_INDEX_DB` | local store + index paths (local mode) |
| `MNEM_KEYRING_PATH` **or** `MNEM_CONTENT_KEY_HEX` | the book content key (keyring preferred) |

Provisioning the messages book (operator = sole actant) + choosing the roster policy is the **host**
(custodian) role — see the `messenger` skill. `run_service` / `publish_application` is **human-approved**:
ship to main, deploy, then smoke-check the live `/healthz`.

## Tests

```sh
cd services/messenger && ./.venv/bin/python -m pytest -q      # 30: app, auth, roster, deploy, packaging
```

Unit tests run offline with an in-memory book + fake verify/anchor/roster reads. The cold-start wiring
(`deploy.live_app`, `deploy.build_app`) is tested too — every import inside it is call-time lazy, so the
chain/stack tree is faked and the assembly is asserted structurally. That matters more than it sounds:
`build_app` was the only thing that assembles this service, and the seams it forgets to pass are seams no
deployment has. The member CLI's pure parts are covered by `tests/test_messenger_ops.py` at the repo root.
