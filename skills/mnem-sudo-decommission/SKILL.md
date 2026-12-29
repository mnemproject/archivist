---
name: mnem-sudo-decommission
expose: custodian
description: >-
  Retire a whole deployment (the SUDO-side final teardown) — gated on every custodian having reported
  `decommissioned`, then write the self-describing RESTORE BUNDLE (chainspec verbatim + chain code@commit +
  archive-node DB + archived content + key-custody manifest) and stop services + the validator. Reuses the
  request-book gate + the restore-bundle manifest; NO chain-state mutation, so mnem-restore brings it back by
  restarting. Run by the sudo operator after the custodians have decommissioned (mnem-custodian-decommission).
---

# mnem sudo decommission

The final, deliberate teardown of an entire deployment — leaving a **restorable cold archive**, not a deletion.
Design: `docs/deployment-lifecycle.md` §4–§5. Runs AFTER every custodian has decommissioned its subtree.

> **Who runs this:** the SUDO operator. This stops the chain — the most destructive act in the system.
> **Confirm hard, twice** (prime directive 3), and only proceed once the gate below is satisfied. Nothing
> on-chain is mutated (no nulling) — that is what makes the deployment restorable.

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers, when routing is ambiguous, or when the user
asks what's happening; mark the active phase with `▶`.

```
  ┌───────────────────────────────────────────────────────┐
  │ GATE · sudo's OWN request book (ch2): EVERY custodian │
  │ has a `decommissioned` report at status=done          │
  └────────────────────┬──────────────────────────────────┘
    any missing ──▶ STOP · mnem-custodian-decommission there first
                     │ all reported
                     ▼
  ┌──────────────────────────┐    ┌────────────────────────────────┐
  │ 1 · Archive sudo's own   │───▶│ 2 · RESTORE BUNDLE — chainspec │
  │ books to disk + fixity   │    │ VERBATIM · code@commit · the   │
  │ vs on-chain root_kuri    │    │ archive-node DB (node still UP)│
  └──────────────────────────┘    │ · key-custody POINTERS only    │
                                  └────────────────┬───────────────┘
                                                   ▼
  ┌──────────────────────────┐    ┌────────────────────────────────┐
  │ 3 · Stop services, then  │───▶│ 4 · Isolation-boundary teardown│
  │ the validator (confirmed │    │ (delegate to metarium-* skills;│
  │ hard, twice)             │    │ footprint-reconcile FIRST)     │
  └──────────────────────────┘    └────────────────────────────────┘
       NO chain mutation → mnem-restore restarts from the bundle
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example:

```
Sudo decommission "family-archive"                        [2/6]
  ✅ 1  gate — every custodian reported decommissioned
  ▶️ 2  sudo's own books archived — verifying fixity…
  ⬜ 3  archive-node DB snapshot copied (node still up)
  ⬜ 4  restore bundle written (chainspec verbatim, key pointers)
  ⬜ 5  services stopped, then validator (confirmed twice)
  ⬜ 6  footprint reconcile + isolation-boundary teardown
```

## The gate — every custodian has reported decommissioned
**A one-key cloud archive has no sudo books** (`founding.json` says `"authority": "single"`): its one custodian is its
sudo. There is no custodian report to wait for, so gate on that custodian's own two books being archived and verified, and
on `arann backup <dep> now` holding the keys, before anything stops.

Read **sudo's OWN request book** (ch2): every custodian (= the actant set of that book) must have filed a
`decommissioned` report at `status=done`. If any is missing, **STOP** — that custodian still has live infra;
run `mnem-custodian-decommission` for it (or wait for its report). Freeze new-custodian whitelisting during a
teardown. This gate is data in your own book — you never read a custodian's book for it.

## The teardown (gate satisfied)
1. **Archive sudo's own content** — its inventory/request books — to the connected disk, exactly like a
   custodian: accession the disk (device + storage record), `replicate_book` each, verify against the on-chain
   `root_kuri` (fixity). Operator-confirmed.
2. **Write the RESTORE BUNDLE** (`bootstrap.restore_bundle.build_restore_manifest` → `write_restore_manifest`),
   the self-describing index beside the archive:
   - the **chainspec / genesis — VERBATIM** (restore reproduces the genesis hash byte-for-byte) + `genesis_hash`;
   - the **chain code** repo@commit + `spec_version`;
   - the **archive-node DB snapshot** (the full on-chain state — copy it while the node is still up);
   - per-channel `{book_uuid, channel, root_kuri, disk_path}` (the fixity anchors);
   - **key-custody POINTERS** (`{kind, fingerprint, location}` for the keyring + validator/session/sudo keys —
     off-system per the #13 backup gate; the manifest carries NO key bytes, and the builder rejects any that look
     like secrets);
   - the node topology.
   The inventory/principal book is the fuller manifest; this is the bundle's top-level index.
3. **Stop the services**, then **stop the validator** (operator-confirmed). The chain is now down; the archive
   + bundle are the durable, restorable record.
4. **Safe catch-all:** the surest teardown of the cloud footprint is deleting the whole **isolation boundary**
   (the dedicated GCP project / AWS account / Azure subscription — the reason it's one-per-chain), which catches
   every resource regardless of the book. Delegate that to the chain skills. Run the footprint-reconcile backstop
   FIRST so you know the full footprint before deleting.

## Boundaries
- Do NOT proceed past the gate while any custodian's `decommissioned` report is missing.
- Do NOT mutate chain state (no nulling) — the archive-node DB must capture the full ACTIVE state so restore is
  a plain restart.
- Copy the archive-node DB while the node is UP (a consistent snapshot), then stop it.
- Never put key bytes in the bundle — pointers only (the manifest builder enforces this).
