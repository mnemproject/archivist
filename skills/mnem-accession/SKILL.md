---
name: mnem-accession
expose: custodian
description: >-
  Long-term preservation of mnembooks on physical and cloud media. Use when the operator wants to
  accession a disk (record it + paste a QR), copy or migrate a whole mnembook between disks/cloud as a
  unit, run a fixity check, take a book offline / bring it online, or answer "is a disk too old, or a book
  under-replicated?". ALSO the hands-on runbook for CHAIN TAPPING disks (`ops/shelf.py`): register a tap
  HDD, unlock/mount it from the vault, tap a chain onto it, resume after an unplug or restart, stage the
  tap + blob-location records, and close it before unplugging. The disk-lifecycle counterpart to the mnem-archivist-operator master skill; full
  model in docs/preservation-lifecycle.md.
---

# mnem accession & preservation

Operate the **storage / location** layer of the inventory: take media into the archive, keep mnembooks
alive across years and across media, and surface what needs attention. Reads the model in
[`docs/preservation-lifecycle.md`](../../docs/preservation-lifecycle.md) and the entity model in
[`docs/identity-and-inventory.md`](../../docs/identity-and-inventory.md).

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers in a session, when routing is ambiguous,
or when the user asks what's happening; mark the active operation with `▶`.

```
┌─────────────────────────┐      ┌───────────────────────────────────────────┐
│ Accession a disk        │      │ Custody & Preservation alerts             │
│ register medium FIRST → │      │ "disk too old?"  → migration due          │
│ ingest → storage yObj   │      │ "book at risk?"  → under-replicated (<2)  │
│ (accession no.) + QR    │      │ "bytes intact?"  → fixity overdue         │
└───────────┬─────────────┘      │ "reachable?"     → offline-only           │
            │ book on medium     └──────────────────┬────────────────────────┘
            ▼                            each alert │ routes to an op below
┌──────────────────────────────────────┐            ▼
│ Replicate ──▶ copy by root_kuri,     │   ┌────────────────────────┐
│              replica record (+1)     │◀──│ Fixity check           │
│ Migrate   ──▶ copy → VERIFY dest     │   │ re-derive root_kuri    │
│              root → THEN release src │   │ from the medium; stamp │
└──────────────────┬───────────────────┘   │ last_verified iff green│
                   ▼                       └────────────────────────┘
        ┌─────────────────────┐
        │ Offline ◀──▶ Online │  shelved-but-findable ⇄ remounted + serving
        └─────────────────────┘
 book filing / status → mnem-archivist-operator · chain/ACL → metarium-* / mnem-chain-acl
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter,
re-render the whole block at each milestone, stable step numbers — see `skills/README.md`).
Example, mid-migrate:

```
Migrate book "family-archive" · <disk-a> → <disk-b>            [2/5]
  ✅ 1  source + destination media registered in inventory
  ▶️ 2  copying by root — all blobs reachable from root_kuri…
  ⬜ 3  destination re-derives root_kuri (verify before release)
  ⬜ 4  source released — dest promoted online, source decommissioned
  ⬜ 5  storage records versioned; replica count + alerts reported
```

## The one enabling fact
A mnembook has a single **`root_kuri`** — the Merkle root over its whole content tree. So a book *is* one
address, and a full-book transfer is verifiable by **one hash**: copy every blob reachable from
`root_kuri`, re-derive the root, compare. Everything below rests on this — you handle the book **as a unit**.

**Physical layout is per-book, not a global constant — take it from the storage record, never assume
the bucket root.** Post content-plane-simplification (`docs/content-plane-simplification.md` §3), new apps
namespace under an `<app>/` prefix (`gs://<deployment>-content/<app>/<book_uuid>/…`, wired by
`install_app(content_store_ref=…)`); existing books stay on the current flat `<book_uuid>/<schema>/…`
layout — that's the design's migration stance: content-addressing makes a later migration a mechanical
copy, not a forced rewrite now. Copy-by-root itself (accession/replicate/migrate) is layout-agnostic — it
tree-walks from `root_kuri`, never lists — but any accession tooling that *does* list-by-prefix (e.g. a
disk-side sanity scan) must read the book's **full** prefix off its storage/store record, never assume
either layout.

**Never point the custodian's orphan GC (`ops/orphan-gc.py`) at an accessioned offline copy.** It walks
*live* chain roots only, to compute cloud-store reachability — it has no notion of a disk sitting in
inventory. An offline medium's bytes are unreachable from any live root by construction (that's the point
of taking it offline); running the reaper against it, or restoring from it into a live prefix without
going through the accession ops, is out of scope for the reaper and not what it's for.

## Prime directives (non-negotiable)
1. **Verify before release.** A *migrate* is a *copy → verify the destination re-derives `root_kuri` →
   then release the source.* **Never drop the last copy before the new one verifies.** (Same instinct as
   never destroying data on an unverified path.)
2. **≥ 2 replicas** for anything you mean to keep; at least one online unless deliberately dark-archived.
   Report the copy count; recommend raising 1 → 2.
3. **Function decides the folder — and which folders exist is the book's TAXONOMY, not hardcoded.** A
   medium that holds content is `custody:storedOn` → `storage/`; a medium that holds a key is
   `custody:sealedOn` → `devices/`. The folder set + the ytype→folder routing come from the `inventoryBook`
   taxonomy (versioned data in [`mnemproject/taxonomy`](https://github.com/mnemproject/taxonomy), bundled
   at `content/taxonomies/inventoryBook.taxonomy.json`, loaded by `content.taxonomy.load_taxonomy`) — so
   `storage/` vs `devices/` is the taxonomy's call, refreshed with `ops/mirror-taxonomy.py`, never assumed.
   Catalogue a medium **once**, by its function (enforced — `put_asset` raises `AlreadyCataloguedError` on a
   second folder, the taxonomy's `catalogued_once` rule). Storage holds bytes; a location is a place;
   `book → custody:storedOn → storage → spatial:within → location`. Edge predicates come from the **closed**
   yettagam vocabulary (`content/predicates.py`); a typo/free-text predicate is rejected before sealing.
4. **Secrets are never stored.** A `credential` / `storage` record holds custody + fingerprints, never the
   key/seed bytes.
5. **`fixity_anchor` must be a REAL root — file the storage record AFTER the book has one.** The anchor pins
   the `root_kuri` the medium re-derives to, so it cannot be set before that root exists. For a normal
   content book the root predates accession (no issue). For the **self-describing inventory's own-disk
   record** it's a chicken-and-egg: file the other six folders first so the book HAS a root, THEN
   `build_storage(..., fixity_anchor=inv.root_kuri)` and file it last — never seal a `blake3://pending`
   placeholder (a real run did, and the fixity check then had nothing real to verify against).
6. **Register the SOURCE medium FIRST, then carry provenance into every ingested yObj.** Before sealing a
   single byte off a disk, **register that disk in inventory** (`build_storage` → a `storage/` record for
   the source HDD, with its serial/capacity + a `spatial:within` location) — hardware/location references
   are the easiest thing to forget, and a lost source is unrecoverable provenance. THEN ingest each file
   with `source_medium=<the source storage record's lookup path>`, so the media yObj records **where it came
   from as a graph edge** (`axiom:derivedFrom` → the source medium) in addition to `provenance.native_path`.
   Order is non-negotiable: **inventory first (source + store + device + location), ingest second.** A real
   run registered the *store* disk but not the *source* — so the ingested media couldn't say where it came
   from. `stack.commit(..., source_medium=…)` and `TreeBook.ingest(..., source_medium=…)` thread it through.

## Ingesting a whole disk — use `ops/ingest_disk.py`, don't hand-roll it

To ingest a mounted disk's files into a content book: (1) **register the source disk FIRST** (build_storage →
put_asset; keep its lookup path) + its location, then (2) run **`ops/ingest_disk.py`** (`ingest_dir`), which
walks the disk and commits each file through the FIXED path (`stack.commit` → rich media/document yObj with
extracted metadata + a `axiom:derivedFrom` provenance edge to that source-disk record). It **skips hidden +
`._` sidecars** and **skips already-filed paths (resumable across runs)**. Pass `--source-medium <the
registered disk's lookup path>`. Never re-author a one-off ingest script — that's how a run shipped raw
leaves with no metadata + no provenance.

## Chain tapping disks — working a tap HDD (`ops/shelf.py`)

A tap disk holds a copy of a whole chain's content, laid out exactly like GCS, on an encrypted volume
(for a cloud archive arann made, start with `arann copies <dep>`: `mnem-selfhost`, "Copies on your own
hard drives"; it does the setup and the taps below for that archive). Volumes are named `<CHAIN>-S<series>-V<nnn>` (IYK-S2-V001 =
tenant-a, series 2, volume 1). S1 = LUKS2 + ext4 (Linux), S2 = VeraCrypt + exFAT (macOS or Linux). This is
how an agent actually works one, learned on IYK-S2-V001 (5 TB LaCie Mobile Secure, 2026-11-13/14).

**Rules that never bend**
- **Identify the disk by size + serial, never by `/dev/diskN` alone.** `diskutil list external physical`
  first. Other external disks on the machine belong to other people and projects; never touch a disk
  that is not the staged volume (the Acme 2 TB LaCie, `/Volumes/LaCie`, is off limits). `open` refuses a
  disk whose size or serial differs from the staged `storage` record before the passphrase goes anywhere.
- **The series passphrase lives in the vault only.** The tools pipe it on stdin; it is never printed,
  never in argv, never on the disk, never in a transcript. Only `ops/shelf.py passphrase-show <series>`
  prints it, and only to an interactive terminal, for the PERSON to copy onto paper. Never read the vault
  file yourself. Never record a drive's PSID or recovery code if the person pastes one.
- **`sudo` is the person's.** You cannot type their Mac password. Run any command that needs it in their
  Terminal panel (`run_in_terminal`) and tell them it is waiting for their password.
- **Chain writes need their word.** Taps and records are STAGED under `~/mnem-shelf/`; filing or pushing
  is a separate step on the person's explicit go-ahead.

**The loop**
1. **Register** (once per disk): `ops/shelf.py register IYK --series 2 --device /dev/diskN --mount
   ~/mnem-shelf/mnt/IYK-S2-V001 [--serial <from the case>]` is a dry run; `--apply` erases, at the
   person's terminal (they type the volume ID and the device). macOS often reports no USB serial: read it
   off the case and pass `--serial`.
2. **Open** (every reconnect): `ops/shelf.py open IYK-S2-V001 --device /dev/diskN` (in the person's
   terminal: one `sudo chown` of the device nodes, because macOS resets them to root on every
   reconnect; VeraCrypt (FUSE-T) then mounts AS THE PERSON at `~/mnem-shelf/mnt/<VID>`, not under
   `/Volumes`). It checks the marker `MNEM-VOLUME.json` names that volume, or locks it again.
3. **Reach the chain**: tenant-a's RPC is private; open the IAP tunnel in the background:
   `gcloud compute ssh mnem-node --project <tenant-project> --zone asia-southeast1-b --tunnel-through-iap --
   -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 9944:10.0.0.10:9944`
   (`ops/shelf.py access IYK` already points the tapper at `ws://127.0.0.1:9944` + `gs://<bucket>`).
   The tunnel dies with the machine's sleep/restart; reopen it before a resume.
4. **Look, then tap**: `ops/shelf.py status <mount>` (read-only plan), then `ops/shelf.py tap <mount>`.
   Run it in the background (hours for media). It mirrors each book's GCS prefix (sealed leaves hide the
   media), walks yObjs post-order with the root last, checkpoints to the journal + SQLite series index.
   **Watch it live:** `ops/tap-tui.py [--tap <id>] [--relay <chain relay URL>]` in the person's own terminal
   (stdlib curses, read-only: it reads `~/mnem-shelf/progress/<tap>.json`, the tap's journal and the
   chain RPC; start or quit it any time). It shows the disk, the phase and checkpoints, the chain's
   head and finalized block, the block range being tapped, RPC and relay health, and a progress bar
   with bytes, objects, rate and ETA. The totals come from a survey of each changed book's GCS prefix
   against the series index before the copy starts.
5. **Interrupted?** (unplug, restart, sleep, Ctrl-C) Nothing is lost past the last checkpoint. Reconnect,
   `open`, reopen the tunnel, run the SAME `tap <mount>`: the unfinished tap resumes under its own tap id
   and always re-mirrors. `--remirror` forces a catch-up of channels whose root has not moved.
6. **Stage the records**: the tap stages `storage/taps/<series>/<tap>.yobj` + manifests, and copies its
   manifests (they ARE the blob locations since 2026-11-16) into `~/mnem-shelf/staged-locations/<CODE>/` at
   `<bucket>/<book>/manifests/<series>/T<tttt>-V<vvv>.bin` — one file per volume and book. Upload them
   into the chain's TAPPING book through the running Reading Room (the one writer):
   `ops/stage-locations.py IYK --room http://127.0.0.1:8378 --archive tenant-a --book <tapping book uuid>`
   (tenant-a: ch16, `4e024d38-…`). It prints the batch; show it, push only on their word, read back on chain.
   **File the shelf records** (series, volume, taps) into the custodian's inventory book through the console,
   never with the custodian's key on this machine: `ops/shelf.py file <CODE>` prints what would be filed;
   `--stage --room … --archive …` seals the bundle in the person's own principal book (show the target card
   first, push on their word); `--request` files the pointer-only `file_shelf_records` request; the custodian
   approves it in the console and the toolbox files and anchors in ch1. Read back `/storage/…` in ch1.
7. **Close** before unplugging: `ops/shelf.py close ~/mnem-shelf/mnt/<VID>` (VeraCrypt dismount + lock).

**A volume in a file (container).** When the person wants a copy on a disk that already holds other
things (and says so for that disk), the volume can be a VeraCrypt container FILE on it instead of the
whole disk: `ops/shelf.py register <CODE> --series 2 --container /Volumes/<disk>/mnem-shelf/<VID>.hc --size
20G --mount ~/mnem-shelf/mnt/<VID> --site <site> --serial <case serial>`, then `open <VID> --container <file>`.
Nothing else on that disk is erased or touched, no `sudo` is needed (macOS, S2 only), and the record's
serial is `<disk serial>:<file name>`. The disk's other folders still belong to other people: never list,
move or delete them. First used for a test chain's tape-out on a LaCie disk, 2026-12-03, on
The operator's word for that disk.

**Field notes**
- Small objects are slow through VeraCrypt (FUSE-T): about 3 objects/s, so a delta of tens of thousands of
  tiny yObjs takes hours even when it is only a few GB. Big media goes much faster.
- **A tap is a good neighbour.** It runs at background priority (nice +10, `taskpolicy -b` on macOS,
  `ionice -c2 -n7` on Linux). It holds about 256 MB read ahead at most, counting reads still in flight
  at the size of recent objects; one very large object narrows the window for a while, then it re-opens.
  While free memory is under 12% it first stops reading ahead and drains what it holds, then waits
  ("paused: memory low" in the live view, re-reported every minute with how long). On an 8 GB Mac with other heavy jobs running (TTS, whisper), the tap is
  rarely what makes the machine slow; check `ps -Ao pid,%cpu,rss,comm -r` before stopping it.
- Don't run `lsof +D` on the mount to check for open files: it walks the whole disk and takes minutes.
- exFAT on a big disk uses 1 MB clusters: thousands of tiny yObjs cost far more disk than bytes; expected.
- macOS writes AppleDouble `._*` files on exFAT; the tapper and every listing ignore them.
- Bad or missing objects in the source are skipped and listed in the tap's `skipped`, never fatal; report
  them to the person rather than retrying blindly.
- A volume that fills mid-tap stops cleanly; register the next volume of the series and `tap` it.
- Order of chains: tenant-a first, then mummai. Locations are the tap's own manifests (plan §4.3c,
  2026-11-16): a tap files one small file per (volume, book), so a first tap is one push of tens of files,
  not tens of thousands of shard records. Earlier `blob_locations` shards (tenant-a ch16; ch84's first
  1,500) stay valid and are read together with the manifests. The relay refuses batches above ~600 rows
  (413); manifests stay far under that.

## The operations (and the code that implements them)

All five verbs are SHIPPED. The builders live in `services/content/` (pure, schema-valid yObjs); the
operator-facing ops in `services/physical/` (they file/update records on a persisted `PrincipalBook` and
operate over `ContentStore` media); the alerts in `ops/`. Each state change files a **new immutable
storage-record version** via `PrincipalBook.put_asset` (the closed-predicate + function-determines-folder
gates) — never a mutation in place.

| op | function | what it does |
|---|---|---|
| **accession** | `physical/accession.py` `accession(inventory, *, stores, root_kuri, storage_kind, signer, location=… \| within=…, …)` | *ingest* content → a mnembook (or confirm an existing `root_kuri`) → `build_storage` the `storage/` yObj (UUID = **accession number**) bound `custody:storedOn` → the book + `fixity_anchor=root_kuri`, placed `spatial:within` a location → render + print the **QR** (`physical/labels.py`) |
| **verify (fixity)** | `physical/preservation.py` `verify_fixity(inventory, accession_number, store, *, signer, last_verified, home_book_uuid=None, chain=None, channel_id=None, book_policy=None) -> FixityResult` | re-derive from the medium: `verify_present(store, manifest(store, root_kuri=fixity_anchor, home_book_uuid=…))` — empty ⇒ intact ⇒ stamp `last_verified` (new version); missing/corrupt ⇒ `intact=False` + "restore from a replica", **no stamp**. **Pass `home_book_uuid` for a CONTENT book** so it re-derives the sealed `source.ypath` media blobs too (else structure-only — a book whose bytes never copied still reads intact: the 530 MB → 23 KB trap). Omit for an index/shortcut book. **Pass `chain` + `channel_id` for the POLICY-AWARE pass** (`content/verify_book.py` — the ONE verifier the integrity watcher also runs, docs/channel-commit-policy.md §verification): a medium at the live root gets the full per-tier verdict (a Content/Detailed manifest check needs the commit chain ON the medium — `replicate` with `history_head`); an older-anchor medium is a healthy SNAPSHOT iff its root is chain-attested. `intact` + the stamp then require BOTH passes; `policy_report` carries the report. |
| **replicate** | `preservation.py` `replicate_book(inventory, *, source_accession, src_store, dest_store, dest_storage_kind, signer, home_book_uuid=None, …) -> ReplicaResult` | `replicate(...)` the book by root (self-verifying) → file a REPLICA record (online, same `fixity_anchor`, the dest medium's identity) with an `identity:replicates` → source edge. Replica count +1. **Pass `home_book_uuid` for a CONTENT book** so the sealed media blobs copy too (not just structure); omit for an index book. **Also pass `chain` + `channel_id`** (or `arikuris`): a sealed preservation-model record's media/chunks are reachable only through the channel's attested kuris; for a content book `complete` is fail-closed on them (`media_verified` / `media_note`), including a listing that does not contain the anchored root (empty / wrong channel). An incomplete copy's replica record is filed `offline` with an `INCOMPLETE` description, never `online`. **Also pass `key`** (the book's content key): files whose records declare a chunked layout have only their manifest on chain, and their chunks come from the declaration; without the key a content copy is never `media_verified`. |
| **transfer / migrate** | `preservation.py` `migrate_book(inventory, *, source_accession, src_store, dest_store, dest_storage_kind, signer, home_book_uuid=None, chain=None, channel_id=None, arikuris=None, …) -> MigrationResult` | `safe_migrate(...)`: copy → **verify the destination root** → *then* release the source; promote the dest record (online), demote the source → `decommissioned`. An unverified dest releases + re-records **nothing** (directive 1). **For a CONTENT book pass `home_book_uuid` + `chain` + `channel_id`** (a node-backed client and the BOOK's channel): the attested set (a sealed record's media + chunks) is copied child-first and read back BEFORE any delete, and any unverified attested kuri blocks every delete. It REFUSES (`refused`, nothing copied/deleted/decommissioned) when the set cannot be listed or does not include the anchored root (an empty listing, the wrong channel). **Calling WITHOUT them skips the media**: the structure moves, the sealed media stays on the medium that is then decommissioned. **Pass `key` too**: without the book key a content-book migration REFUSES, because a declared file's chunks could not be moved before the release. |
| **offline / online** | `preservation.py` `set_storage_status(inventory, accession_number, status, *, signer)` (+ `go_offline` / `go_online`) | flip `storage.status` via a new version; offline = shelved but **findable** (the `spatial:within` chain says where + `fixity_anchor` re-proves on remount); online = retrieve, remount, re-serve |

### Accession — the recorded shape (the real 4.0.0 yObj)
The bindings are base `graph` **edges** (one authoritative direction; the reverse is derived at read
time) — there are **no** scalar `stores`/`within` fields. The QR encodes the permalink of this yObj.
```jsonc
// storage/<aa>/<bb>/<uuid>.yobj   (uuid = the accession number)
{ "ytype": "/ytypes/storage/", "storage_kind": "harddisk", "serial_number": "<serial>",
  "status": "online|offline|archived|lost|decommissioned",
  "accessioned_at": "<YYYY-MM-DD>", "last_verified": "<YYYY-MM-DD>",
  "media_lifetime": "P5Y", "fixity_anchor": "blake3://…",          // = the book root_kuri
  "graph": [
    { "predicate": "custody:storedOn", "yobj": "<book lookup path>" },   // WHICH book this medium holds
    { "predicate": "spatial:within",   "yobj": "locations/<aa>/<bb>/<uuid>.yobj" }, // WHERE it lives
    { "predicate": "identity:replicates", "yobj": "<source storage permalink>" }    // replicas only
  ] }
```

## The QR loop
The QR on a medium encodes its stable permalink, `https://<chain>.local/<inventory channel>/<path in book>`
(e.g. `https://tenant-a.local/5/storage/<aa>/<bb>/<uuid>.yobj`; the rule for every chain since 2026-11-26).
The chain name comes from `content.permalink.chain_name_for`: `MNEM_CHAIN_NAME` as an override, the operator
vault's `deployments/<name>/` folder name for a held archive (the tool names the archive — `default_config(...,
deployment=)` / `PrincipalBook(..., deployment=)`, a genesis, or `MNEM_DEPLOYMENT`, which `ops/as-custodian.py`
and the operator env set from the vault), else a cloud tenant's `MNEM_TENANT_ID` (or
`StackConfig.chain_name` passed explicitly); without any of them the record falls back
to the older `mnem://<inventoryBookUUID>/objects/assets/<uuid>.yobj`. Labels already printed keep whatever
they encode. Scanning resolves the accession
record → **what it holds** (books @ roots), **where it belongs** (the location chain), **its health** (age,
last-verified, replica count). Physical object ↔ digital record, both directions.

## Custody & Preservation panel
The operator status panel (`ops/operator-status.py`) has a SHIPPED **Custody & Preservation** section,
computed by `preservation_alerts(media, *, now, fixity_cadence_days=180)` — pure, **inventory-sourced**
(it reads the `storage/` yObjs straight off the inventory; **zero chain reads**), books grouped by
`fixity_anchor`. Pass the operator's storage records in via `inventory["media"]`; `collect_status` folds
the alerts into the panel's Attention list, and `--demo` shows the section.

| alert | condition (as implemented) |
|---|---|
| **migration due** | age `now − accessioned_at` > service life — explicit `media_lifetime` ("P5Y") wins, else per-kind default: **harddisk 5y · tape 20y · vault 10y · cloud 5y** |
| **fixity overdue** | `last_verified` (or, until the first verify, `accessioned_at`) older than the cadence (default 180d) |
| **under-replicated** | a book held by `< 2` live copies (decommissioned/lost don't count) |
| **offline-only** | a book with a copy but **none online** — retrievable only by physically fetching a medium |

## Sensitivity tiering (where the records live)
A storage record is **private** infrastructure. An operator who publishes their identity but hides where
their hardware sits runs **two inventory channels** (`physical/tiers.py` + `physical/tiered.py`):
- **PUBLIC** channel (the one in the on-chain `PrincipalChannelOf` map): `principals/` · `addresses/` ·
  `services/` — so anyone can `find_principal`.
- **PRIVATE** channel (restricted read-ACL): `devices/` · `locations/` · **`storage/`** · `credentials/`.

So accession/replicate/migrate file to the **private** tier. A single-channel operator (N=1) is the
degenerate case — one channel serves both. `TieredInventory` routes by folder tier automatically.

## Scope boundary
This skill handles **infrastructure media** (disks, buckets, vaults) holding mnembooks. A physical object
the archive is *about* (an artwork, a poster, a paper certificate) is a **content/collection subject**, not
a storage medium — it gets a content mnembook + (optionally) its own physical-object record + a QR, in a
collection book, **not** the inventory's `storage/`. Same QR/permalink toolkit, different registry.

## When to hand back
Chain-side work (channels, ACL, nodes, genesis) → **metarium-chain-operator** / **mnem-chain-acl**. General
provisioning / status / book filing → the **mnem-archivist-operator** master skill.
