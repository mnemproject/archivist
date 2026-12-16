# Preservation Lifecycle

Long-term storage of mnembooks on physical and cloud media: **accession → replicate → migrate →
fixity**, with QR-labelled media and age-based migration alerts. Builds on the storage / location model
in [`identity-and-inventory.md`](identity-and-inventory.md).

> **Why this works:** a mnembook has a single `root_kuri` — the Merkle root over its whole content tree.
> So the entire book *is* one address. A full-book transfer is verifiable by **one hash**: copy every blob
> reachable from `root_kuri`, re-derive the root, compare. The unit is the root. Everything below follows
> from that.

---

## Accession — the term

To **accession** a disk is the formal act of taking it into the archive and recording it (the archival
term of art). It yields:

- an **accession record** — the `storage/` yObj,
- an **accession number** — its UUID, which is what the **QR** encodes.

```
accession(disk):
  1. ingest    — content on the disk → a mnembook (content-address, build the tree, mint/confirm the channel)
                 (skip ingest if the disk already holds a known book's bytes — just verify root_kuri)
  2. record    — write storage/<…>/<uuid>.yobj { kind, serial, accessioned_at, status, lifetime }
  3. bind      — storage.stores += { channel, root_kuri, complete, archived_at }
  4. place     — storage.within = locations/<…>  (prompt the operator: which rack / site)
  5. label     — render the QR of the stable permalink (physical/labels.py) → operator prints + pastes
```

`ingest` is the OAIS content step; `accession` is the umbrella act that also records the medium and labels
it.

---

## The operations (the verbs the operator skill gains)

| op | what it does | safety rule |
|---|---|---|
| **accession** | connect → ingest → write the `storage/` record → bind `stores{book@root}` → place `within` → print QR | assign the accession number first |
| **verify (fixity)** | re-derive `root_kuri` from the medium's bytes; stamp `last_verified_at` | mismatch ⇒ bit-rot ⇒ restore from a replica |
| **replicate** | copy the book (by root) to another disk **or** the cloud; `replicates →`; replica count +1 | content-addressed ⇒ the copy self-verifies |
| **transfer / migrate** | replicate → **verify the destination re-derives the root** → *then* release the source | **never drop the last copy before the new one verifies** |
| **offline / online** | flip `storage.status`; offline = shelved-but-findable | online = retrieve via the location chain, remount, re-serve |

The migrate rule is the load-bearing one: **a move is a verified copy followed by a release.** A botched
transfer can never orphan the only copy. (Same instinct as never destroying data on an unverified path.)

---

## The QR loop

The QR on a physical medium encodes its stable inventory permalink
(`…:8066/<inventoryBookUUID>/objects/storage/<aa>/<bb>/<uuid>.yobj`). Scanning the disk resolves its
accession record → **what it holds** (which mnembooks @ which roots), **where it belongs** (the location
chain), and **its health** (age, last-verified, replica count). Physical object ↔ digital record, both
directions.

---

## The preservation panel

A **Custody & Preservation** section of the operator status panel (`ops/operator-status.py`). It is the
operator's "responsibility at a glance," driven by two facts — **age** and **fixity** — because that is
what long-term storage is actually about (media degrades; interfaces go obsolete; bits rot):

| alert | condition |
|---|---|
| **migration due** | `now − accessioned_at > lifetime(kind)` (HDD ~5y, SSD ~5–7y, tape ~10–30y) |
| **fixity overdue** | `last_verified_at` older than the verify cadence |
| **under-replicated** | replica count `< 2` |
| **offline-only** | no online replica — retrievable only by physically fetching the medium |

It answers: *what do I hold, how many copies, are any rotting, which need migrating, and where do I
physically go to get them.*

---

## Durability invariants

1. **≥ 2 replicas** for any book you intend to keep — at least one online unless deliberately dark-archived.
2. **Verify before release** — migrate = copy → verify root → release; never drop the last copy.
3. **Fixity cadence** — periodically re-derive `root_kuri` from each medium to catch rot early; on
   mismatch, restore from a healthy replica.

---

## Worked example — channel 23 moved offline to a disk in rack 73, Acme

Three yObjs (channel 23 itself stays on-chain — only the `stores` edge references it):

```jsonc
// storage/4f/9a/4f9a…-disk.yobj
{ "ytype": "/ytypes/storage/", "kind": "harddisk", "serial": "WD-ABC123",
  "status": "offline", "accessioned_at": "2026-06-27", "lifetime_years": 5,
  "stores": [ { "channel": 23, "root_kuri": "blake3://e3b0c4…", "complete": true, "archived_at": "2026-06-27" } ],
  "within": "locations/1c/77/1c77…-rack73" }

// locations/1c/77/1c77…-rack73.yobj
{ "ytype": "/ytypes/location/", "kind": "rack", "label": "rack 73", "within": "locations/8b/02/8b02…-acme" }

// locations/8b/02/8b02…-acme.yobj
{ "ytype": "/ytypes/location/", "kind": "site", "name": "Acme" }
```

```
channel 23  (on-chain: ACL · custodian · root_kuri)
   ▲ stores
storage(WD-ABC123, harddisk, OFFLINE)
   │ within
location(rack 73)
   │ within
location(Acme)
```

Read top-down it answers *"where are channel 23's bytes?"* → on disk WD-ABC123, offline, rack 73,
Acme; the `root_kuri` lets a remount prove the disk holds the complete, unaltered tree. Because this
was a **move** (not a copy), the panel flags **under-replicated (1 copy)** and **offline-only** until a
second `stored_on`/`replicates` copy exists.
