---
name: mnem-custodian-decommission
expose: custodian
description: >-
  Gracefully decommission a CUSTODIAN's subtree — archive every channel under its purview to a connected disk
  (verifiable against the chain), recurse the shutdown to its sub-governors, then report completion up to its
  governor. Invoked when the custodian's mnem-request-loop sees a `decommission` directive in its request book
  (or run directly by the custodian operator). Reuses existing primitives (accession + replicate_book + fixity
  + the request-book protocol) — NO chain-state mutation, so the deployment stays restorable.
---

# mnem custodian decommission

Retire a custodian's subtree by moving all its content to cold storage and reporting up — **without mutating
any chain state** (the on-chain resolvers, channels, ACLs, and root_kuris stay intact, so `mnem-restore` can
bring the deployment back by simply restarting). Design of record: `docs/deployment-lifecycle.md` §4.

> **Who runs this:** the CUSTODIAN operator (or its `mnem-request-loop` on a `decommission` directive from
> sudo). Every step that tears down or moves data is DESTRUCTIVE — **present it for explicit operator
> confirmation; never auto-run** (prime directive 3). Nothing on-chain is nulled or written except the
> `decommission`/`decommissioned` request yObjs (status tracking).

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers, when routing is ambiguous, or when the user
asks what's happening; mark the active phase with `▶`.

```
  ┌──────────────────────────┐    ┌──────────────────────────────────┐
  │ 1 · Connect + accession  │───▶│ 2 · Enumerate purview            │
  │ the archive disk (once)  │    │ verify each root_kuri vs chain   │
  └──────────────────────────┘    └────────────────┬─────────────────┘
                                                   ▼
                                  ┌──────────────────────────────────┐
                                  │ 3 · Recurse DOWN: `decommission` │
                                  │ to each sub-governor's request   │
                                  │ book → wait for `decommissioned` │
                                  └────────────────┬─────────────────┘
                                                   ▼
  ┌────────────────────────────────────────────────────────────────┐
  │ 4 · Archive each channel — preservation.replicate_book (disk) │
  │     + verify_fixity vs on-chain root_kuri — GATE: no verified  │
  │     copy → no teardown                                         │
  └────────────────────────────┬───────────────────────────────────┘
                  all verified ▼
  ┌──────────────────────────┐    ┌──────────────────────────────────┐
  │ 5 · Tear down services   │───▶│ 6 · Report UP: `decommissioned`  │
  │ (operator-confirmed)     │    │ to governor → sudo-decommission's│
  └──────────────────────────┘    │ gate reads it                    │
                                  └──────────────────────────────────┘
        NO chain mutation → mnem-restore brings it all back by restarting
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example:

```
Decommission <custodian> subtree · disk <disk-label>      [2/6]
  ✅ 1  archive disk accessioned (device + storage record)
  ▶️ 2  purview enumerated — verifying root_kuris vs chain…
  ⬜ 3  all sub-governors reported decommissioned
  ⬜ 4  every channel replicated + fixity intact
  ⬜ 5  services torn down (media → index → node, confirmed)
  ⬜ 6  decommissioned report filed up to governor
```

## Prime directives
1. **No chain-state mutation.** Do NOT null `PrincipalChannelOf`, do NOT mark channels archived on-chain. The
   signal is the request-book report; "archived" is a storage-record status + the natural `SourceOffline` read
   once services are down. This is what keeps restore a plain restart.
2. **Archive before teardown, verify before trusting.** A channel's content is on the disk AND re-derives to
   the on-chain `root_kuri` (fixity) BEFORE its service is torn down. No verified copy → no teardown.
3. **Bottom-up.** Recurse the directive to YOUR sub-governors and collect their `decommissioned` reports
   BEFORE archiving your own leaves and reporting up. A leaf (no request book) is archived directly by you.
4. **Reuse, don't reinvent.** Accession the disk + copy each book with **mnem-accession** /
   `preservation.replicate_book` (NOT `stack.replicate_book` — see step 4 for why); verify with
   `preservation.verify_fixity`; signal with the request book. This skill only ORCHESTRATES.

## The flow (one custodian's subtree)

1. **Connect the disk + accession it once.** The operator attaches the external disk. Record it in the
   inventory as a **device + storage** record (`commission_storage` / mnem-accession — a `LocalDirBackend`,
   NOT a new listener; you already hold access + the keys). This is the archive destination.
2. **Enumerate your purview.** From your OWN book-registry (drift-free, kept complete by commission=create+file):
   the content books you created (your `encryption_key` credentials name them) + your own inventory/request
   books + the sub-governors and agents you provisioned. Verify each against the chain: `configurator == you`
   and the `root_kuri` you'll archive matches `custodian_metadata`.
3. **Recurse to sub-governors (down).** For each sub-governor you govern, file a `decommission` directive into
   its request book (you're seated as an actant there — L0 downward seat) and wait for its `decommissioned`
   report at `status=done`. (They archive their own subtrees the same way.)
4. **Archive each channel** (yours + your leaves'). Use the **preservation** `replicate_book` — the one that
   FILES a replica storage record carrying the `fixity_anchor` — because step 4's verify needs that record.
   (The other same-named function, `stack.replicate_book(book_uuid, channel_id, dest_store, *, signer,
   project_path)`, is the raw content+blob copy used during cloud provisioning; it records nothing, so fixity
   can't verify against it — do NOT use it here.)
   - **Accession the live book first** if it has no storage record yet (mnem-accession) — `replicate_book`
     copies *from* a `source_accession`.
   - **Copy to the disk:**
     ```
     from physical.preservation import replicate_book, verify_fixity
     rep = replicate_book(inventory, source_accession=<live book's storage record>,
                          src_store=<live store>, dest_store=<disk LocalDirBackend>,
                          dest_storage_kind="disk", signer=<you>,
                          home_book_uuid=<the book's uuid>,                  # CONTENT book → copy sealed blobs
                          chain=<your mnembook client>, channel_id=<the book's channel>,  # attested media
                          key=<the book's content key>,                      # declared chunked files
                          root_kuri=<the on-chain custodian_metadata root_kuri>)   # anchor = the on-chain root
     ```
     **`home_book_uuid` is REQUIRED for a content book** — without it the copy is STRUCTURE-ONLY (folders +
     leaf yObjs) and still reports complete, silently dropping the sealed media (the 530 MB → 23 KB trap).
     **`chain` + `channel_id` are REQUIRED too**: a preservation-model record is SEALED, so the media and
     chunks it names by address are reachable only through the channel's attested kuris (`list_arikuris`).
     For a content book `rep.complete` is True only when that list was read AND every attested kuri verified
     at the disk; otherwise `rep.media_verified` is False and `rep.media_note` says why — do NOT tear down.
     A relay-only client cannot list arikuris; run the archive from a node-backed client. The replica record
     is filed `online` with the SAME `fixity_anchor`.
   - **Verify against the chain root:** `verify_fixity(inventory, rep.accession_number, <disk>, signer=<you>,
     last_verified=<now>, home_book_uuid=<the book's uuid>)` re-derives the disk copy — INCLUDING the sealed
     `source.ypath` blobs (pass `home_book_uuid`, or a rotted media book reads intact) — and checks it against
     that anchor (== the on-chain `root_kuri`, which step 2 already confirmed equals `custodian_metadata`).
     `intact=False` → do NOT tear down; fix the copy first (directive 2).
     **`verify_fixity` does NOT yet read a sealed record's attested media** (only the tree + `source.ypath`
     blobs a cleartext leaf names), so for preservation-model books the media gate is `rep.complete` /
     `rep.media_verified` from step 4's copy — an incomplete copy is filed `offline` + `INCOMPLETE`, never
     `online`.
   - Then mark the storage record `archived`. Reads then return `SourceOffline` (the deep-archive semantics) —
     no on-chain flag.
5. **Tear down your services** once EVERY channel is backed up + verified (operator-confirmed, per service:
   media → index → node/worker). Update the deployment record.
6. **Report up.** File a `decommissioned` report (`file_request`, kind `decommissioned`, requester = you) into
   your GOVERNOR's request book, and advance the `decommission` directive you were fulfilling to `status=done`.
   Your governor's gate reads that report.

## Boundaries (what NOT to do)
- Never null a resolver / mark a channel archived on-chain / delete content before its verified disk copy exists.
- Never auto-run a teardown — every destructive step is operator-confirmed.
- Never fulfil a `decommission` for a subtree that isn't yours (only your own request book).
- Deleting the whole isolation boundary (project/account) is the SUDO-side catch-all (mnem-sudo-decommission),
  not here — you archive + report, sudo tears down the chain.
