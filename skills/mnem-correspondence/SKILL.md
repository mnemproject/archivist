---
name: mnem-correspondence
expose: operator
description: >-
  Plain-English correspondence between an operator and their custodian over the SAME request book that
  carries typed governance asks — no out-of-band letters. Use this WHENEVER an operator wants to: contact /
  message / ask their custodian a free-text question, check for the custodian's reply, or continue a thread;
  OR a custodian wants to: read pending messages and respond-and-close. It rides the `message` request kind
  (`physical.requests`): the operator files a message via kilai+relay (their request-book seat + relay_token;
  the generic ingress is the legacy/keyless-sender lane, not mounted on every index), the
  custodian ANSWERS (`respond_to_request` → `response` + status `closed`) AND delivers the answer into the
  OPERATOR's OWN principal book, and the operator polls THEIR principal book to read it (the reliable default:
  the reply is sealed to the operator alone and works for every seat vintage; a current seat also holds the
  request-book key and CAN read the response off the source leaf). Continue by
  filing a NEW message with `in_reply_to`. Human-answered by construction (never auto-fulfilled). The
  custodian's side is part of the request loop — see mnem-request-loop; this skill is the flow for both roles.
---

# mnem correspondence — talk to your custodian over the request book

The request book is already the on-chain channel where an operator asks a custodian for typed actions
(`create_book`, `grant_read`, `publish_application`, …). **Correspondence adds a free-text lane on the same
surface** so the two can just *talk* — questions, clarifications, "please re-run the principal filing", "when
will loops.mnem.com move?" — without hand-copied out-of-band messages. One yObj kind (`message`), one answer
written back on the same yObj, one poll to read it. No new infrastructure.

> **Who talks to whom.** Any address seated as an ACTANT of a request book (an operator on its custodian's
> ch4; a custodian on sudo's ch2) may file a `message` UP to that book's owner. The owner (the custodian /
> sudo) answers. It is the same tiering as every other request kind — the correspondence just carries prose.

## The shape (what makes it work)

- **`message`** — a request kind (`physical.requests.REQUEST_KINDS`) whose `params` is a CLOSED shape:
  `{body: string (required), subject?: string}`. Built + validated by `build_request(kind="message", …)`;
  re-built server-side by the ingress filer, so a remote sender cannot smuggle extra fields.
- **The answer is DELIVERED to the operator's principal book; the request yObj is the audit trail.** The
  custodian calls `respond_to_request(request, "<answer>", at=<iso>, status="closed")` — it writes
  `response` + `responded_at` and flips `status` to `closed`, preserving `uuid`/`created_at` so it re-files
  the SAME leaf in the request book (the version trail there is the exchange's audit log). The custodian ALSO
  **delivers the response into the operator's OWN principal book** — the same mechanism as key delivery
  (`content.keydelivery`): seal the answer to the operator's verified `enc_key`, file it as a PUBLIC
  (book-unsealed) leaf at `/correspondence/<YYYY-MM>/<DD>/<request-uuid>.yobj` in their principal book
  (**date-sharded** on the request's stable `created_at`, exactly like the request book itself — so the
  folder scales to thousands of replies and a re-delivery supersedes the SAME leaf). The operator polls
  their principal book for the reply (that's how `collect-keys` reads a delivered key) — the reliable default,
  because it works for EVERY operator regardless of vintage and is sealed to that one operator's enc_key.
  (A **current** seat is ALSO sealed the request book's own content key — it rides Packet 2's keyring as a
  second entry so the operator can file SEALED requests; see "the operator now holds the request-book key"
  below — so a current operator *can* additionally read the custodian's `response` straight off the
  request-book leaf. The principal-book delivery stays the documented poll target: one book, per-operator
  sealed, vintage-independent.)
- **`closed`** is terminal. A closed message is never reopened. To keep talking, the operator files a NEW
  `message` with **`in_reply_to`** = the closed request's uuid — a thread of distinct, individually-auditable
  leaves. (Use `status="rejected"` to decline with a reason instead of `closed`.)
- **Human-answered by construction.** `message` is NOT in the auto-approver's `SUPPORTED_KINDS`, so it always
  routes to the operator behind the custodian — a request loop never auto-closes a message.

## Operator — contact your custodian

**FIRST: take `(request_book, request_channel, index_url)` from your `whoami` — never guess them.** Your
principal book carries a typed `/whoami.yobj` (**SEALED**, not public — read it with your OWN principal-book
key, delivered in Packet 2's keyring; yettagam `whoami` 2.0.0) whose `custodian` block IS the correspondence
config. Your pre-key bootstrap copy of the endpoints (content_index / relay_url / media) also rides Packet 2
itself. Three traps that burned real operators:
- The request book is the **custodian's** book — NOT any book in your `join-response.json` (those are your
  content books). Filing to a guessed book 403s / returns `unknown book` and looks exactly like an auth
  wall (real incident 2026-07-14).
- The SAME index may serve both your content books and the request book, or not — **probe, don't assume**:
  `GET <index_url>/books/<request_book>/root_kuri` must return a real root before you file anything.
- If your whoami lacks the pair (an older seat / missing leaf), that absence IS the bug: get the config
  from the custodian out-of-band and have them `ops/seed-whoami.py` you so the next session is self-serve.

You need a seat (actant) in the custodian's request book, your join keys, your request-book key (Packet 2
keyring, second entry), and your `relay_token` (Packet 2). **File over kilai+relay — the PRIMARY write path
for a seated operator** (node-less, no ingress): content crosses the media gateway, the anchor rides the
keyless relay with your `relay_token`, and your chain key never leaves the machine.

```
MNEM_RELAY_URL=<relay_url> MNEM_RELAY_TOKEN=<your relay_token> MNEM_CLOUD_STORE_REF=<media> \
MNEM_INDEX_URL=<index> MNEM_OPERATOR_MNEMONIC=<your sr25519> MNEM_CONTENT_KEY_HEX=<request-book key> \
  ops/file-request-kilai.py --book <request-book-uuid> --channel <request_channel> \
    --kind message --target "<subject>" --params '{"body":"…"}'
# anchors the leaf byte-identical to the drain-filed one — the custodian reads it the same way.
```

> **Why kilai+relay, not the ingress.** The relay is the universal operator write path; you hold a chain seat
> + key + `relay_token`, so you file straight into the request book. The generic ingress
> (`POST /books/{book}/ingest`, `ops/file-request.py`) is the LEGACY / keyless-sender lane and is **not
> mounted on every index** — notably the App-Engine `default` index, which is stateless and can't host the
> spool+drain, so it returns **404** (reads still 200). That is BY DESIGN, not a gap to fix with
> `INDEX_INGEST_SPOOL_DIR` (a stateless App-Engine spool never drains reliably). The ingress remains for the
> **keyless/seatless** lanes only — API-participant deposits (post-office mail, stream-API) and offline
> device uploads — which have no chain seat and so can't use kilai. As a seated operator you never need it.
>
> Where the ingress IS mounted (a resident-drain index), the equivalent legacy call is
> `ops/file-request.py --index <index-url> --book <request-book-uuid> --kind message --target
> <request-book-uuid> --params '{"body":"…"}' --keyfile <join-keys.json>` — but prefer kilai+relay.

**Always tell the custodian WHERE to write back — name your principal book in the message body.** The
custodian's request loop may run headless, from another machine, or against a partial view of the chain;
don't make it re-derive your delivery target. State it explicitly in every message that expects a reply:
your **principal book_uuid + channel**, the delivery path (`/correspondence/<request-uuid>.yobj`), and your
**`enc_public_hex`** (the key they seal the answer to) + your address. It costs one line and removes a
whole class of "reply delivered to the wrong place / not delivered because the enc_key wasn't resolved"
failures. Example body suffix:

```
… WHERE TO WRITE BACK: my principal book <PB-uuid> (channel <N>), at /correspondence/<request-uuid>.yobj,
PUBLIC leaf sealed to my enc_key <enc_public_hex> (address <ss58>). I poll it with ops/read-correspondence.py.
```

The custodian's `ResponseDeliverer` derives the same target from the chain, so this is belt-and-braces —
but the belt has broken in practice (a stale principal record, an unverified enc_key, or a read-projection
gap on the principal channel all strand the reply), and naming it makes the failure diagnosable from the
message alone.

**Poll YOUR OWN principal book for the reply — the reliable default.** The custodian delivers the answer
into a book that is unambiguously yours: your principal book, at
`/correspondence/<YYYY-MM>/<DD>/<request-uuid>.yobj` (date-sharded on the request's `created_at`), sealed to
your `enc_key` and filed PUBLIC — exactly the shape `collect-keys` reads a delivered key from. Poll it because
it is (a) **per-operator sealed** — only you can read your reply, even when many operators share one request
book; (b) **vintage-independent** — it works whether or not your seat delivered you the request-book key; and
(c) **one book to watch** for every custodian reply. (Older docs said you poll here because you "can't read
the request book" — that is no longer the reason: see "the operator now holds the request-book key" below.) `ops/read-correspondence.py` reads it (it WALKS the `/correspondence` shard tree, mints a read cap
over the SIGNED `/authorize-request`, fetches each new leaf RAW, and unwraps the sealed answer with your
`enc_private_hex` — the same authenticate-by-key-possession flow as `collect-keys`):

```
ops/read-correspondence.py --index <your-index-url> --principal-book <YOUR-principal-book-uuid> \
    --keyfile <your join-keys.json> [--request-uuid <the message uuid> [--created-at <iso>]]
# no leaf yet → not answered; exits non-zero. Poll again later.
# present      → prints {request_uuid, responded_at, status, response} — the answer text; the exchange is done.
# omit --request-uuid → walk the tree and print every reply NEW since your last read (see the cursor below).
```

**The poll is cursored** — it keeps a per-book SEEN-set of request uuids in `correspondence-cursor.json`
beside your keyfile, so each run only FETCHES+unwraps replies it hasn't read yet (listing the shard tree is a
cheap unauthenticated GET; the expensive per-leaf authorize+fetch+decrypt stays O(unread)), then records what
it read. Dedupe is by leaf IDENTITY, **not** a positional water-mark — deliberately, because the custodian
delivers replies in their own answer order and arbitrarily later (a reply can land in an already-polled date
shard), so an order-based cursor would silently skip a late arrival. Pass `--all` to re-read every reply
(ignores the seen-set for selection, still records what it read); `--request-uuid` is always
cursor-independent (add `--created-at` to jump straight to that reply's shard).

If you file a message expecting a reply, poll your principal book — the custodian's request-book yObj is
their audit trail, not your read surface.

**Empty listing or a 403 is NOT always "not answered yet" — it can be a read-projection gap on your
principal channel.** `read-correspondence` needs two index-served facts about your principal book: the
`/correspondence` folder listing (path→kuri) AND an `/authorize-request` grant (read-auth). Since the
content-plane ACL-table cutover, BOTH come from the index's local projections, which fail closed on a
channel they don't cover. Tell the two cases apart: query the chain — if `channel_actants`/`channel_listeners`
on your principal channel include your address (you ARE authorized on-chain) but `/authorize-request` still
403s "not authorized" and the listing is empty, the index's ACL/path projection is simply MISSING your
principal channel (a coverage gap, distinct from cursor lag — `GET /acl/status` can read `ok`). That is a
custodian/index-ops fix, not something you can resolve by re-polling: ask them to force-resync the ACL
projection (`ops/index-acl.py resync --index-db … --rpc …`), confirm your channel is in the watcher's
`watch_subscription` scope, and push the path projection (`ops/sync-index-projection.py push`). Until then
the reply may be delivered and anchored yet unreadable.

**The operator now holds the request-book key — you CAN read the request book directly (an alternative, not
the default).** A current seat seals the custodian request book's OWN content key to your enc_key and ships
it as a SECOND entry in Packet 2's keyring (alongside your principal-book key) — so you can file **sealed**
requests (`join_accept` step 4a `seal_request_key`, `stack.key_for(rb_book)`; test-backed). Because you hold
that key, you can also OPEN the request-book leaves you're authorized to fetch — your own requests and the
custodian's `response`/`status` written back onto them by `respond_to_request` — by unsealing with the
request-book key (`content.crypto.unseal(bytes, rb_key, context=b"mnembook:<request_channel>")`) after an
`/authorize-request` read. So the request book is readable to you, not opaque. **Still prefer the
principal-book poll** for replies: it's sealed to you alone (the request book's key is shared by every
operator seated there), it's one book to watch, and it works for legacy seats that predate key-delivery.
Read the request book directly when you specifically need the on-book audit trail (the full version history
of a request), or when a reply's principal-book delivery is stranded by a projection gap (above) and you
want to confirm the custodian already answered on the source leaf.

**Continue the thread.** A closed message is final. To reply, file a NEW message referencing it — same
kilai+relay lane, with `--in-reply-to`:

```
MNEM_RELAY_URL=<relay_url> MNEM_RELAY_TOKEN=<your relay_token> MNEM_CLOUD_STORE_REF=<media> \
MNEM_INDEX_URL=<index> MNEM_OPERATOR_MNEMONIC=<your sr25519> MNEM_CONTENT_KEY_HEX=<request-book key> \
  ops/file-request-kilai.py --book <request-book-uuid> --channel <request_channel> \
    --kind message --target "re: <subject>" --params '{"body":"Thanks — confirmed, go ahead."}' \
    --in-reply-to <the closed request uuid>
```

> Don't poll forever for a reply that needs a human. If it's urgent and the custodian's loop is idle, a
> message sits `pending` until they run it — same as any human-gated request. The message IS the durable,
> on-chain nudge; you don't need a second channel.

## The THREE lanes of your principal book

Everything the custodian sends you lands in one of three shard trees, each
`<root>/<YYYY-MM>/<DD>/<request-uuid>.yobj`, each with its **own cursor** — a read of one never marks
another's leaves seen:

| lane | tree | what lands there | how to read it |
|---|---|---|---|
| correspondence | `/correspondence` | the custodian's replies to your asks (and inbound email) | `ops/read-correspondence.py …` (the default) |
| relay | `/relay` | requests ROUTED to you as a role-holder | `… --lane relay` (or the older `--relay`) |
| discovery | `/discovery` | the custodian's CURATED coordinates, answering a `discover` ask | `… --lane discovery` |

**Pick the lane by what you asked for.** A `discover` ask is NOT answered in `/correspondence`, and the
default lane will report "no new leaves" while the share sits unread one folder over. That was a real hole:
the operator skill's own worked example told people to collect a curated share with the default command
until the lane existed.

A discovery leaf is a `discovery_response`: PUBLIC envelope (so an operator's poll can route it without a
key), with the shared coordinates SEALED to you alone and padded to a fixed bucket so the ciphertext length
does not publish how many rows you were given. Opening it gives `{scope, shared[, project_uuid]}` — the
coordinates to file `join_project` / `connect_book` with. A share is a **disclosure, not access**: being
told a `book_uuid` seats nobody.

**And a seat is not a key.** The three lanes above carry correspondence; a delivered **content key** is not
one of them — it lands as a `/keyring/<bookUUID>.yobj` grants leaf, read with `ops/collect-keys.py`, and
that is a fourth, differently-shaped delivery. Keep the two layers apart when answering an operator who
"can see the book but not read it": the channel ACL decides who may FETCH sealed bytes, the content key
decides who can OPEN them. A fulfilled `connect_book` now does both (the seal runs AFTER the seat lands,
and its result reports `key_delivered`); `join_project` seats only, so a sealed project book still needs a
`message` ask for the key. A seat with no key is the appearance of a grant — if an operator reports an
empty-looking book, check the keyring leaf before re-examining the ACL.

## Operator — the `/relay/` lane (requests ROUTED TO YOU)

If you hold project roles (`reviewer`/`deployer`/`committer`/… — see your whoami's `projects`), the
custodian may ROUTE another operator's request to you: a `correspondence_relay` leaf lands in YOUR
principal book at `/relay/<YYYY-MM>/<DD>/<request-uuid>.yobj`, sealed to your enc_key exactly like a
correspondence reply. **Poll it beside `/correspondence/`** — `ops/read-correspondence.py --relay …` (same
keyfile, separate cursor, so relay reads never mask reply reads). Each opened relay gives you the request
(uuid/kind/requester/subject/body/params) + `origin_book` — the custodian's request book. **Answer ON that
request book** (you're seated there) with a `message` that references the relayed uuid via `--in-reply-to`;
the custodian records your answer on the original request (`status answered`), delivers it to the original
requester, and closes. Don't sit on a relay — after ~48h unanswered it bounces back to the custodian (the
TTL), and chronic silence is how a role stops being routed to.

## Custodian — read messages and respond

**Get to the next UNPROCESSED message — the `status` field IS your cursor.** You hold the request book's
content key, so you read messages straight out of the book (not delivered to you — that asymmetry is the
operator's). The durable, on-chain water-mark is each request's own `status`: `pending` = unprocessed,
`closed`/`rejected`/`done` = handled. So "the next unprocessed message" is just a status-filtered list,
oldest-first:

```python
# InventoryBook over your request book (the loop's stack already opens it with the request-book key).
pending = request_book.list_requests(status="pending")      # decrypted yObjs, oldest-first by (shard-date, uuid)
msgs = [r for r in pending if r.get("kind") == "message"]   # the correspondence lane (typed kinds are the rest)
```

Because you advance a message to `closed` when you answer it (below), it DROPS OUT of the next
`status="pending"` scan — no separate seen-set to keep. `list_requests` returns the CURRENT version of each
request (a superseded status update is the leaf that survives), so a re-run never re-serves a message you
already closed. This is the same drain your typed-request loop already runs (**mnem-request-loop**); the
`message` kind just routes here.

**Resume a large book in O(new), not O(total) — the shard-pruned path cursor.** On a request book with
thousands of leaves, carry `(after=<last uuid>, after_date=<that request's created_at>)` from the previous
page into the next `list_requests(after=…, after_date=…, status="pending")`. Because a leaf path is
`requests/<YYYY-MM>/<DD>/<uuid>.yobj`, the cursor is a PATH and a single lexical compare **prunes every
earlier date shard without decrypting it** — a resume decrypts only requests after the cursor. Pass BOTH
(uuid alone falls back to an O(total) value cursor). Persist the pair beside your loop state; it's an
optimization on top of the `status` water-mark, not a replacement for it (status is what makes a message
"done"; the path cursor is just how far this scan has walked).

For each pending message: read `params.body`, decide, and answer on the same yObj, then re-file it (it
supersedes the same leaf):

```python
from physical.requests import respond_to_request
from bootstrap.correspondence_delivery import ResponseDeliverer

answered = respond_to_request(msg_request, "Filed your principal into the channel — you're clear to create_book.",
                              at=<iso-now>, status="closed")   # or status="rejected" to decline with a reason

# 1) re-file `answered` at its request-book path (PrincipalBook.file_request supersedes the same leaf) — the
#    AUDIT trail; and
# 2) DELIVER the answer to the operator's principal book so they can actually read it. ResponseDeliverer does
#    the whole custodian side: requester → their principal channel → principal book (from chain), verify the
#    principal, seal the answer to their enc_key via content.correspondence, file it PUBLIC at the date-sharded
#    /correspondence/<YYYY-MM>/<DD>/<request-uuid>.yobj, and anchor. It gates on the SAME deliverable_enc_key(principal) check
#    as key delivery, so an unverified / enc_key-less principal returns False → defer to a human (below).
deliverer = ResponseDeliverer(stack, custodian_signer, verify=sr25519_verify)  # your request loop's stack+key
if not deliverer.try_deliver(answered):
    ...  # deferred: the operator's principal can't take a sealed delivery yet (unverified / no enc_key) —
         # the same defer-to-human case as an undeliverable book key. Queue a human seal / ask them to file
         # their principal, then re-run try_deliver.
```

- **Answer, don't fulfil.** A `message` maps to no extrinsic — respond + re-file + deliver-to-principal-book
  is the whole action. It reaches `closed`, never `done` (that status is for typed actions with a `result`).
- **Deliver where the operator reliably reads it — their principal book.** Always deliver the answer into
  the operator's principal book (above), not only onto the request-book yObj. A current seat DID seal the
  operator the request-book key (so they *could* read your `response` off the source leaf), but the
  principal-book delivery is the contract because it's sealed to that one operator's enc_key (the request
  book's key is shared by all its actants), it's the single book they poll, and it works for legacy seats
  that predate key-delivery. If their principal can't take a sealed delivery yet (`deliverable_enc_key`
  returns None — unverified / no enc_key), that's the same defer-to-human case as a key delivery.
- **The delivery must PROJECT to the master index — or a REMOTE operator STILL reads nothing.** `try_deliver`
  files + anchors `/correspondence/<YYYY-MM>/<DD>/<uuid>.yobj` into the operator's principal book, but a remote
  operator resolves that leaf's kuri through the **MASTER index** (`GET /books/{their principal book}/list`,
  walking the shard folders), not your local one. The standing discipline is **write-through**: build the loop's `stack` with
  `index_pusher=pusher_from_env(chain_sign=…, address=…)` (`content.index_sync`) so the delivery anchor pushes
  the projection synchronously — the SAME contract as key delivery (directive 5). (A content-node watcher run
  with `--store-ref` also refreshes path→kuri on each anchor as a backstop for pusher-less writers, but treat
  write-through as the contract, not that safety net.) Delivered from a pusher-less stack? Backfill: `ops/sync-index-projection.py
  push --book-uuid <their principal book> --channel <n>` (`MNEM_KEYRING_PATH` set — the key stays in-process,
  never printed), then verify `GET /books/<book>/list?folder=/correspondence/<YYYY-MM>/<DD>` returns the leaf
  (the reply's day shard, from its `created_at`). **Symptom when
  skipped:** you answered + `try_deliver`→True, yet the operator's `read-correspondence.py` finds nothing —
  the leaf is anchored but the master index still points at the pre-delivery root.
- **Threads.** If `in_reply_to` is set, the operator is continuing a prior exchange — read the referenced
  request for context before answering.
- **Never auto-answer.** There is no `decision_policy` for prose; every message is your call.
- **Re-verify a message's claims — they go stale between filing and processing.** A message that says "the
  X request kind is in PR #N, not on your build yet" (or any "feature Y isn't available") was true when
  WRITTEN, not necessarily when you PROCESS it — the repo moves. Before acting on such a claim, `git pull`
  main + re-check (`ops/self-update.sh` mid-cycle is cheap). Blindly trusting the framing (or your own first
  `git log`/grep) can send you hand-composing an outcome the now-available structured primitive already does
  (gh#143: a `message` asked for a manual template-fork "since #140 hadn't merged"; #140 had merged by
  processing time — the structured `create_app` was the right tool).

## Cursors — the two sides differ (and why)

"Get to the next unprocessed message" means something different for each role, because each reads a
DIFFERENT book with different rights:

| | Custodian (reads the REQUEST book) | Operator (reads THEIR principal book) |
|---|---|---|
| Surface | the request book's `requests/` tree (holds the content key) | `/correspondence/` (+ `/relay/`) in their own principal book |
| Cursor | the on-chain **`status`** field — `list_requests(status="pending")`; answering flips it to `closed` so it self-drops | a LOCAL **seen-set** statefile (`correspondence-cursor.json`), dedupe by leaf identity |
| Resume | `(after, after_date)` **path cursor** → O(new) shard-pruned scan | walk the shard tree (cheap unauthenticated GET), fetch+decrypt only unseen leaves |
| Ordering | oldest-first `(shard-date, uuid)`, stable | any order — a reply can land late in an already-polled shard |

Why the operator can't use a status water-mark like the custodian: the operator does NOT own the reply
leaves' lifecycle (the custodian writes them, in the custodian's own answer order, arbitrarily later), and
holds no mutable status on them — so an order/position water-mark would silently skip a late arrival. Hence
an **identity seen-set**. The custodian DOES own the request's `status` (they advance it), so the status is
a correct, shared, on-chain water-mark and needs no local statefile — the `(after, after_date)` path cursor
is only a scan-cost optimization on top. Same goal ("next unprocessed"), opposite mechanism, each matched to
who owns the state.

## Boundaries

- **Not encrypted mail.** A `message` is a PUBLIC governance-adjacent note in the request book (like every
  request — never secrets). For private, E2E-sealed principal-to-principal mail, use **mnem-post-office**.
  (The response leaf IS sealed to the operator's enc_key, but only so they can READ it — a delivery detail,
  not confidentiality; still don't put secrets in correspondence.)
- **Not a typed action.** If the ask is actually "create a book" / "grant me read" / "publish X", file that
  TYPED kind (mnem-request-loop) — the custodian can act on it directly. Use `message` for the talk *around*
  those: clarifications, coordination, status, "please re-run …".
- **The custodian's loop owns the read side.** This skill is the correspondence flow; the custodian processes
  messages inside their existing request loop (**mnem-request-loop**), which routes the `message` kind here.
