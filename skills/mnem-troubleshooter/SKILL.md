---
name: mnem-troubleshooter
expose: custodian
description: >-
  The custodian's BREAK-GLASS repair skill. As the CONFIGURATOR of the channels in your own subtree you may
  TEMPORARILY seat a key — your custodian key, or a disposable ephemeral one — on a channel to diagnose or
  repair it (complete a partial fulfilment, deliver a stranded content key, reconcile a chain↔projection
  divergence, read/anchor a book you configure but aren't currently seated on, release a stuck commit lock,
  finish or retire an orphan book), then REMOVE the seat and restore the ACL to exactly how you found it.
  Every intervention is reversible, presented for approval, and audited. Use this WHENEVER a fix needs
  write/anchor access to a channel you configure but aren't a member of, or a scoped throwaway actor. It
  NEVER touches a channel you did not configure — the pallet enforces configurator == signer. Sibling of
  mnem-arann (the devops shell) and mnem-request-loop (fulfilment); this is the repair bench.
---

# mnem troubleshooter

The custodian's **repair bench**. Where `mnem-request-loop` fulfils asks on the happy path and `mnem-arann` runs
the resident pipeline, this skill is what you reach for when something is **half-done, stranded, diverged, or
locked** and the fix needs a hand inside a channel — a book created but not keyed, a key that never reached
its recipient, a member's book you configure but can't write, a projection the master index never got, a
commit thread left locked by a crashed cycle.

The whole skill rests on one on-chain fact:

> **You are the CONFIGURATOR of every channel you created.** `add_actant` / `remove_actant` are
> configurator-signed (the pallet checks `configurator == signer`), so you can seat and unseat writers on
> **your own subtree's** channels at will — including seating **yourself** or a **temporary key** to do a
> repair, then removing it. You CANNOT do this to a channel someone else configured; the chain refuses.
> `Metarium.Channels(<id>).configurator` is the ground truth for "is this mine to touch."

So a repair is: **seat → fix → unseat → restore → record.** The seat is scaffolding; you take it down when
the work is done. (Two seats are NOT scaffolding — see "Temporary vs provisioning seats" — know which you're
adding before you add it.)

## Workflow map & progress (render in chat)

Render this inline when the skill triggers, when routing is ambiguous, or when asked what's happening; mark
the active phase with `▶`.

```
┌──────────────────────┐   ┌───────────────────────┐   ┌──────────────────────┐
│ 1 · DIAGNOSE          │──▶│ 2 · CONFIRM IT'S MINE │──▶│ 3 · SEAT (temp)      │
│ what's the real state?│   │ Channels(id).         │   │ add_actant(id,<key>) │
│ chain vs projection   │   │ configurator == me?   │   │ (present · approve)  │
└──────────────────────┘   └───────────────────────┘   └──────────┬───────────┘
                                                                    ▼
┌──────────────────────┐   ┌───────────────────────┐   ┌──────────────────────┐
│ 6 · RECORD + VERIFY   │◀──│ 5 · UNSEAT + RESTORE  │◀──│ 4 · REPAIR           │
│ ACL == before; audit  │   │ remove_actant(id,<key>)│  │ deliver / anchor /   │
│ the intervention      │   │ (unless provisioning) │   │ reconcile / release  │
└──────────────────────┘   └───────────────────────┘   └──────────────────────┘
```

Use the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]`, re-render at each milestone — see
`skills/README.md`) for any multi-step repair.

## Prime directives (read first)

1. **Only your own subtree.** Before ANY seat, read `Metarium.Channels(<id>).configurator` (or
   `mnembook`'s configurator query) and confirm it is YOUR custodian address. If it isn't, STOP — this is
   not yours to touch; route it to the channel's actual configurator. The chain enforces this, but check
   first so you fail with a clear message, not a mid-batch extrinsic error.
2. **Reversible, minimal-footprint.** A troubleshooting seat is scaffolding: `add_actant` → do the work →
   `remove_actant`. Leave the ACL **exactly as you found it** (capture `channel_actants` / `is_listener`
   BEFORE, restore AFTER). The one exception is a genuine *provisioning* seat you decide to keep — and that
   is a deliberate, recorded choice, never an accident of forgetting to unseat.
3. **Every extrinsic is an explicit operator decision — never auto-sign.** `add_actant`, `remove_actant`,
   `mint_book_key`, a delivery's `anchor`, `register_encryption_key`, a lock release — each is presented
   (the exact call · params · which key signs · the on-chain effect) and approved before `submit`
   (operator-skill directive 3a). A repair is still a sequence of authorized acts.
4. **Complete, don't duplicate.** The failure you're fixing is usually a PARTIAL, not a blank slate. Before
   creating anything, check what already exists (the channel, the grant, the minted key, the delivered
   grant) and finish the MISSING steps — never re-run a `create_book` that already made a channel (it is not
   idempotent; a blind retry orphans a second book). Map the partial precisely first.
5. **Temp keys leave no residue.** An ephemeral key you seat to troubleshoot is removed AND its material
   discarded when done; a temp seat of your own key is removed. Never leave a throwaway actor on a channel.

## Temporary vs provisioning seats (know which before you add)

`add_actant(channel, key)` is the same call either way — the difference is intent, and it dictates whether
step 5 removes it:

- **Temporary (the default here):** you seat to do one repair, then `remove_actant`. Reading a book to
  diagnose, re-anchoring a diverged root, completing a stuck fulfilment with a scoped actor. Restore the ACL.
- **Provisioning (seat and KEEP):** some seats are load-bearing and must persist. The canonical one: **the
  custodian must be an ACTANT of a member's principal book to deliver keys into it** (`content.keydelivery`
  files the sealed grant at `keyring/<bookUUID>.yobj` and anchors — that needs write). When a member's
  principal book was created with only the member seated, seating the custodian is a **one-time provisioning
  act** you keep (autoapprover's live seam calls this out verbatim: *"the configurator seats itself once"*).
  Do NOT remove it — future re-deliveries need it. RECORD it as provisioning so the next operator doesn't
  "tidy it up."

When in doubt: if the seat exists to move ONE fix across the line, it's temporary — remove it. If an ongoing
capability (delivery, serving, reconciliation) depends on it, it's provisioning — keep + record it.

## The repair playbook (worked failure → the fix)

Each is a `seat → fix → (unseat) → verify` around the real mnem primitives.

| Symptom | Real state (diagnose) | Repair |
|---|---|---|
| **Book created but no key delivered** (request stuck; requester granted but can't open) | channel exists + requester is an actant + the book key is in your keyring, but no `keyring/<uuid>.yobj` in the requester's principal book, request still `pending`/`in_progress` | seat the custodian on the principal book if needed (provisioning), `KeyDeliverer.try_deliver(book_uuid, requester)` (seals to their verified enc_key, files + anchors), then `update_request_status(..., done, result={book_uuid})`. Do NOT re-`create_book`. |
| **Can't write a book you configure** (`NodeDoesNotExistInChannelActantSet`) | `Channels(id).configurator == you`, but you're not in `actants` | `add_actant(id, custodian)` (configurator-signed) → do the write/anchor → keep if it's a delivery seat, else `remove_actant`. **RECURRING on every custodian-created principal channel** (hit on both ch6 and ch10, back-to-back admissions) — the standard admission flow seats the JOINER on their new principal channel but not the custodian, so filing that same joiner's principal always bounces once before the fix. Since it is provisioning (kept, never unseated — the custodian needs ongoing write access to deliver future keys there), **seat the custodian as an actant at channel-creation time**, right after `add_actant(channel, joiner)`/`add_listener(channel, joiner)` — don't wait to hit the error. |
| **`read_principal()` returns `None` despite a just-anchored root** | the write landed (compare `channel_custodian_metadata(ch)` — it moved) but `PrincipalBook.read_principal()` returns `None` anyway | **`read_principal()` does NOT self-refresh** — unlike `list_requests()` (which calls `_ensure_current()` internally), it only checks `self.root_kuri is None` and returns early. A `conversation_book()` you just opened has never loaded a root, so the very next call reads a book that's `_require_root`-empty in its own eyes even though the chain root exists. Call `book.refresh()` (re-reads to the chain-authoritative root; cheap, no-op if already current) BEFORE `read_principal()` — every time, not just on a long-lived reader. |
| **Key stranded / recipient can't decrypt** | grant landed but the recipient's principal is unseeded/unverified, or the sealed grant was never filed | if the principal is now verified (`deliverable_enc_key` passes), re-deliver; if not, defer to the human seal — never seal to an unverified key. |
| **A FORKED book won't decrypt** (a freshly-forked code/data book; content unsealable even with "its" key) | `fork_book` copies the source's sealed blobs BYTE-FOR-BYTE and mints NO new key — so the fork is sealed with the SOURCE template's content key, not one of its own. If the source key was minted-but-never-persisted (the `.save()` miss below), it's lost and the fork is undecryptable (only trivial seed content is ever affected — the real content comes later). | Mint a FRESH key for the forked book NOW, `keyring.save(path)` (this time), deliver it to the operator; the old seed leaf becomes harmless permanently-undecryptable clutter. Then the operator re-`collect-keys` + re-clones. So: **always re-collect a book key right before a real push** — an earlier-collected key can have been superseded by exactly this repair (gh#143 ch15). |
| **Chain root ≠ master-index projection** (granted-but-404 on read) | `channel_custodian_metadata(ch)` has content but the master index returns 404 / stale | push the projection to the master index (`ops/sync-index-projection.py push --index <origin> --book-uuid <uuid> --channel <n>`, keyring-aware) — after confirming the master index actually mounts the route (a stale content-node may lack it: **installed-artifact ≠ source** — refresh + restart the index, then push). |
| **Stuck commit lock** (`ChannelCustodianMetadataCommitThreadAlreadyLocked`) | a crashed cycle left the thread locked | `mnembook.release_commit_lock(ch, signer=<holder>)` if you hold it; `force_release_commit_lock(ch, node, signer=<sudo>)` if a DIFFERENT node died holding it. |
| **Orphan / partial book** (channel made, follow-on extrinsics died mid-fulfilment) | a channel with no grant/key, or a duplicate from a bad retry | COMPLETE the usable partial (mint key + grant + deliver + mark done) OR retire the orphan (`remove_actant` + retire) — don't spawn a fresh book beside a usable partial. |
| **A long bootstrap orchestration timed out mid-flight** (`create_app`/`install_app`/`fork_book` — ~10 extrinsics, client 3-min cutoff) | some channels exist + are anchored, others half-seated; the run stopped at a specific step | **NEVER blind-retry** — `create_book`/`fork_book` are NOT idempotent, so re-calling wholesale mints a SECOND code + data book (the ch11/ch16 duplication, gh#143). Instead: (1) read exact on-chain state (which channels, their actants, `custodian_metadata` set-or-None); (2) find the stopping point via the function's OWN numbered step comments (`app_flow.py`/`app_install.py` are `0 · 1 · 2 …`); (3) hand-resume ONLY the remaining steps reusing the created uuids — OR re-call `install_app(..., data_book={book_uuid,channel_id})` (it now ADOPTS an existing data book instead of minting; add_actant/register are idempotent). Consider running these as a background task with a long timeout. |
| **`create_app` fails "no active bootstrap_template 'X' filed"** (though the template genuinely exists) | the stack's default `inventory` (`inventory_channel_id`) ≠ the book where `setup_bootstrap_template` filed it | the inventory footgun (gh#143): `resolve_fork_source` / `register_book` default `inventory` to `stack.inventory`. When composing a one-off script against `bootstrap.stack`, pass `inventory=stack.conversation_book(<CH3_UUID>, 3)` EXPLICITLY to any call touching custodian-inventory records (templates, applications, book_registrations) — don't rely on the stack's default pointer matching where the records live. |
| **Read to verify a member's sealed book** | you configure it, hold its key, but aren't seated to fetch via the gate | seat temporarily (or read by kuri with the content key you hold), inspect, `remove_actant`. |

Diagnostics are read-only and cost nothing — lean on them before seating anything:
`Channels(id)` (configurator/actants/listeners/custodian_metadata), `channel_actants(ch)`,
`is_listener(ch, addr)`, `principal_channel_of(addr)`, `channel_custodian_metadata(ch)` vs the master
index's `GET /books/{uuid}/root_kuri`, and the request book's `list_requests()` (the chain is truth; a
client-side "done" ticket is not).

## Establishing keys (the "establish" half)

Troubleshooting often means putting a key where it belongs, safely:

- **Mint a book's content key:** `stack.mint_book_key(book_uuid)` → persist the keyring immediately
  (`keyring.save(path)` — a minted key that never hits disk is a lost book, the hardest-won lesson). **The
  path MUST be a self-identifying name** (`content.artifact_naming.artifact_name(archive, 'keyring')` /
  `…'content-key', channel=…, book_uuid=…`) — NEVER a bare `keyring.json` / `content.key`, which get orphaned
  + can't be matched back to what they unlock. `is_generic_artifact_name(path)` refuses the bare names.
- **Deliver a content key to a member:** ONLY to a VERIFIED principal — `deliverable_enc_key` must pass
  (principal verifies, requester is a co-signed address, enc_key on file); then `deliver_key` seals it and
  you file `keyring/<bookUUID>.yobj` into THEIR principal book + anchor. Any gate failure → the human seal
  (`ops/seal-content-key.py`); NEVER seal to an unverified key.
- **Ephemeral temp key (scoped actor):** generate a throwaway keypair when you want a disposable signer
  rather than the custodian key (e.g. isolating a risky write). It must be funded + scribe-gated to sign, so
  this is the heavier path — prefer temporarily seating your OWN key unless the scoping is worth it. Either
  way: seat → use → **`remove_actant` + discard the material.**
- **On-chain enc-key registration:** `register_encryption_key(book_uuid, …, inventory=<ch3>)` records the
  custody pointer so the key is accounted for in your inventory, not just in memory.

## When the fault is in the software: file an issue

A repair that exposes a defect in the archivist itself (a tool that half-lands, a refusal that names the wrong
cause) is worth an issue, so the fix ships to everyone in a nightly. Once the repair is done and recorded,
file it on the PUBLIC repo, `mnemproject/archivist`, never on the private `mnemproject/mnem-archivist`
(`AGENTS.md`, "Filing an issue", is the full procedure).

1. One issue per problem. Search first: `gh issue list --repo mnemproject/archivist --search "<words>"`; when
   one matches, add a comment to it (on the person's word) instead of a duplicate.
2. Draft the title and body WITH the person, then run
   `python3 ops/report-issue.py --kind bug|feature|question --title "…" --body-file <file>`. It scrubs the text
   with the ONE scrub shared with the Reading Room (`services/content/content/issue_scrub.py`; its
   docstring lists every rule, in order, and what is not caught), adds diagnostics, and prints the full text and a prefilled link.
   It refuses to produce anything without its BIP39 word list. Show them the full text. The scrub is only a
   backstop: describe keys, recovery words, grants and private book content in words; never paste them. It
   does NOT catch a key in a format not listed, an obfuscated or badly misspelled phrase, grants or private
   book content.
3. Default to `--print` or `--open`, so THEY submit it. Run `--submit` only on their explicit word: it files
   through their own signed-in `gh` (no inherited token, host or repo; the account is named) after a y/N on the
   exact text (`--yes` stands in for that only when they
   said so and there is no terminal to ask in).
4. A problem that is really the Reading Room's goes to `mnemproject/reading-room` (`readingroom issue`).

## Boundaries (what this is NOT)

- **Not a way around consent or ACLs.** You only ever act on channels YOU configure; seating yourself on a
  member's book is a provisioning power over your OWN subtree, recorded and minimal — not a backdoor into
  content you weren't already the custodian of. The read boundary (the content key + the on-chain listener
  set) is unchanged.
- **Not a fulfilment engine.** Routine asks go through `mnem-request-loop`; this is for the ones that broke.
- **Not silent.** Every seat/unseat/mint/deliver/anchor is presented, approved, and recorded — a repair
  leaves an audit trail (what was wrong, what you seated, what you did, that you restored the ACL), so the
  next operator can see exactly what happened. An unremoved temp seat with no record is the anti-pattern.
- **Not a truth check on profile content.** `verify_principal` + `--expect-address` prove the principal is
  genuinely CO-SIGNED by the address it names — cryptographic address ownership, nothing more. They do NOT
  verify anything the principal's `profile`/`display_name`/`bio` fields CLAIM (role, org, "I am the X
  operator"). A principal that self-labels with another product's name, or another operator's role, still
  files+verifies+delivers cleanly if the address+book coordinates are correctly scoped — the claim just
  doesn't make it true. Read the profile text before filing (it's cheap, and a claim like "I run the X app"
  is worth a second look if a DIFFERENT, already-admitted address holds that role), but don't let the
  cryptographic PASS read as an identity attestation it never was.

## Relationship to the suite

- **mnem-arann** installs + runs the resident pipeline; when a channel it operates gets into a broken state,
  this is the bench you take it to.
- **mnem-request-loop** fulfils; a fulfilment that half-lands (partial book, undelivered key) is completed
  here, not re-run.
- **mnem-archivist-operator** provisions; the initial seats are its job, but a missing/incorrect seat
  discovered later is repaired here.
- **mnem-chain-acl / metarium-chain-operator** own the ACL + sudo semantics this skill exercises
  (`add_actant`/`remove_actant`, scribe-gating, `force_*` sudo escapes) — defer to them for the pallet-level
  detail.
