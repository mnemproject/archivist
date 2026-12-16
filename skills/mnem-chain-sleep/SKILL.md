---
name: mnem-chain-sleep
expose: custodian
description: >-
  mnem-chain-sleep — put a chain tenant to SLEEP and WAKE it later: decommission the chain into a project on
  another, running chain (the host) so it stays restorable with the same genesis hash and head, then
  recommission it from that project. Use this WHENEVER the user says "put the chain to sleep", "decommission
  the chain tenant and keep it restorable", "park this chain", "wake the chain", "recommission the chain",
  or asks how a sleeping chain comes back. It runs the plan of record docs/chain-sleep-mode.md: the one-time
  host setup (host project, the node's seat, the code book's chainspec, the ranged exporter, with
  operator-side push-ranges), the 10 SLEEP steps (freeze, last content tap + anchor, cut the node off, last range to F,
  replay proof, final tap, custody pointers, the chain_sleep record, nothing-moved-past-F check + flip + stop,
  teardown) and the 7 WAKE steps. It drives ops/chain-book.py, ops/shelf.py, recover-chain.sh and
  content.chain_sleep; disks are mnem-accession's, a disaster restore from paper is mnem-restore Mode C.
---

# mnem chain sleep

A chain that is not needed for a while goes to **sleep**: everything needed to rebuild it is kept as a
**project on another, running chain** (the host), and the tenant's cloud footprint is torn down. Waking
rebuilds the SAME chain (same genesis hash, same head F) from that project. Plan of record, every section:
[`docs/chain-sleep-mode.md`](../../docs/chain-sleep-mode.md) (§1 setup, §3 sleep, §4 wake, §6 decisions,
which name the host chain and the first subject). Step numbers below are the plan's and are stable.

> **Who runs this:** the custodian operator of the sleeping chain, with the host chain's custodian for the
> host-side approvals. Every chain write (either chain), every stop or teardown and the control-plane flip
> waits for the operator's explicit word, step by step. Nothing here is run by a loop.

The host project has two books:

| book | holds |
|---|---|
| **code book** (`chain-<name>`) | `chain/chainspec-raw.json` VERBATIM, the chain code ref + `spec_version`, node config, scripts, the service manifest, the restore manifest |
| **data book** (the chain's "disk") | the archive node's block ranges FLAT at `chain/blocks/<from>-<to>.{bin,sha256,json}` and the `chain_sleep` / `chain_wake` records at `sleep/<genesis8>/…`. Every leaf attested |

## Workflow map & progress (render in chat)

Render this map inline in chat when the skill first triggers, when routing is ambiguous (sleep vs wake vs
setup), or when the user asks what's happening; mark the active phase with `▶`.

```
  ┌───────────────────────────────────────────────┐
  │ SETUP (once) · host new_project · node seat   │  §1 — host custodian approves
  │ (join_project → grant_write) · push-spec ·    │
  │ range cron + operator-side push-ranges        │
  └───────────────────────┬───────────────────────┘
                          ▼  awake: operator pushes ranges weekly (§2)
  ┌───────────────────────────────────────────────┐
  │ SLEEP §3 — each step waits for the word       │
  │ 1 preconditions (recent tap, no public RPC)   │
  │ 2 freeze writes   3 last content tap+anchor,  │
  │ cut node (deny-connector-to-node)             │
  │ 4 last range → F  5 replay proof H(F)  ◀ gate │──▶ no proof → no step 9
  │ 6 final tap @F    7 custody pointers          │
  │ 8 chain_sleep record   9 nothing past F →     │
  │ SLEEPING → stop VM   10 teardown (own word)   │
  └───────────────────────┬───────────────────────┘
                          ▼  later
  ┌───────────────────────────────────────────────┐
  │ WAKE §4 — ONE source (old disk XOR books)     │
  │ 1 project+VM  2 pull-spec  3 pull-ranges +    │
  │ recover-chain.sh, H(F) check  4 keys          │
  │ 5 content from TAP DISKS (home book first)    │
  │ 6 services + index (delete the deny rule)     │
  │ 7 SLEEPING → LIVE + chain_wake record         │
  └───────────────────────────────────────────────┘
   read-only wake = steps 1–3 (+5): browsable, not operated
   disks → mnem-accession · paper-only disaster → mnem-restore Mode C
```

For any multi-step run, render the suite-standard progress panel (✅ ▶️ ⬜ ❌, `[n/m]` counter, re-render
the whole block at each milestone, stable step numbers — see `skills/README.md`). Example:

```
Sleep "<name>" → host "<host>"                            [4/10]
  ✅ 1  preconditions — tap series verified, no public RPC
  ✅ 2  writes frozen (5 services at 0, queues paused)
  ✅ 3  last content tap filed; deny-connector-to-node proven
  ▶️ 4  last range — exporting to finalized head…
  ⬜ 5  replay proof — scratch node block F = H(F)
  ⬜ 6  final tap at F, volume closed
  ⬜ 7  custody pointers recorded (no key bytes)
  ⬜ 8  chain_sleep filed + read back on the host
  ⬜ 9  roots unchanged since F → SLEEPING → VM stopped
  ⬜ 10 teardown (separate word, after a wake rehearsal)
```

## Prime directives

1. **The host book saves ONLY the archive node's chain** — block ranges, the chainspec, code refs, records.
   Never a channel's contents: the sealed blobs are the **tap's** job (tap disks + the location manifests
   in the chain's own tapping book). Waking from the host brings back every `root_kuri`; the tap disks bring
   back the bytes those roots name.
2. **A recent tap is required.** The chain's tap series exists and its last tap completed and verified.
   Without one, decommission does not start.
3. **Nothing is written past F.** F is the finalized block the last range ends at (step 4); the chain keeps
   authoring empty blocks after it, and a woken chain resumes at F. Step 3's anchor is the LAST write to the
   sleeping chain; the final tap's own manifests are never filed (step 6).
4. **Every chain write, stop, teardown and control-plane flip waits for the operator's word** — on either
   chain. Present the exact command, wait, run, read back. Teardown (step 10) is a separate word, later.
5. **Wake from ONE source.** The kept VM disk (fast path, continues past F) OR the books (resumes at F),
   never both — two nodes from one genesis with different heads fork the chain. After a wake from the
   books, delete the old disk.
6. **No key bytes in either book.** Custody pointers only (the record builder refuses anything else).

## Where to run the commands

Run every command in this skill from a WORK directory OUTSIDE the archivist checkout, and call the
checkout by its absolute path. Define these once per session:

```bash
A=<a clean archivist checkout, e.g. a detached worktree of origin/main>   # absolute path
W=~/mnem-work/sleep-<name>; mkdir -p "$W" && cd "$W"
K="$A/ops/kilai-as-operator.py --deployment <host> --identity <seat>"
```

**Why:** `kilai-as-operator.py` refuses to run from a checkout with ANY uncommitted change, untracked files
included. Its toolchain gate runs `git status --porcelain` on `$A`, because kilai ships whatever tree it
runs from. The runbook writes files (`at-F.json`, `chain_sleep.ytype`, `record.yobj`, a spec copy), and
any of them left inside `$A` would make step 8 refuse with `REFUSED: the toolchain checkout … has N
uncommitted change(s)`. Every file the runbook writes goes in `$W`; `$A` is only read.

## One-time setup (plan §1, per sleeping chain)

1. **Host project.** On the host deployment, as an operator seated there, file
   `$A/ops/file-request-kilai.py --deployment <host> --identity <who> --kind new_project --target chain-<name>
   --params '{"display":"chain-<name>","role":"owner","codebook_source":"empty"}'`. The host custodian
   approves it in its console. Gate: the project shows one code book and one data book (read their uuids
   and channels from your refreshed whoami — mnem-operator `refresh`). `codebook_source` is one of `empty` /
   `template` / `fork` (validated in `services/physical/physical/requests.py`, `_validate_codebook_params`).
   `--namespace /<parent>` names the parent namespace: from NS2a the toolbox places the project's books
   under it (it must already exist — active in the ledger, marked on chain — or the ask is routed back with
   nothing made); the console carries it from NS3; required from NS1b. If the parent does not exist yet,
   a new namespace is its own kind, `create_namespace` (target = the new path; params exactly `display`, `sealed`, `admin`; non-delegable, so the custodian approves every one).
2. **Node seat** — a dedicated identity `chain-<name>-node` on the host. Mint and register it through the
   mnem-operator `join <deployment>` flow (`$A/ops/join-request.py` → `--confirm-backup` → `--poll` →
   `$A/ops/register-join.py`), so its key is in the vault. Then, FROM THAT IDENTITY and in this order
   (an accepted join seats nobody on a project's books):
   `$A/ops/file-request-kilai.py --deployment <host> --identity chain-<name>-node --kind join_project
   --target <project uuid> --params '{"project_uuid":"<project uuid>","role":"data-editor"}'`, then
   `--kind grant_write --target <data book uuid>`. The host custodian approves each. Fund it with a small
   host-chain balance for its anchors (a `grant_balance` request). While awake, the seat's key also lives in
   the tenant's Secret Manager as `node-host-key`. Gate: the data book's actant set includes the seat.
3. **Code book, first push** (from the operator's machine):
   `gcloud storage cp gs://<tenant project>-artifacts/chainspec-raw.json ./chainspec-raw.json`, then
   `$A/ops/chain-book.py push-spec ./chainspec-raw.json --deployment <host> --identity <owner seat> --book <code
   book uuid> --channel <code book channel>`. It is create-only: the same spec again writes nothing, a
   different one is refused. The code ref + `spec_version` (read live over RPC), node config, scripts and
   the service manifest go in through mnem-kilai (`ops/kilai-as-operator.py`), no dedicated tool.
4. **Ranges, not full dumps.** The node's cron must run the ranged exporter
   (`skills/metarium-chain-deployment/assets/backup-blocks.sh`, default `RANGES=1`), not the old weekly full
   dump. Re-installing the cron is a deployment step, on the custodian's word.
   **The node-side second sink is NOT BUILT.** `backup-blocks.sh` has the hook (`HOST_BOOK_PUSH`, with
   `HOST_BOOK_PUSH_TIMEOUT`, default 3600 s), but `ops/chain-book.py` cannot run on the node as things stand:
   it imports `_vault_cli` and `services/*` relative to an archivist checkout, and binds `--deployment` /
   `--identity` from an operator vault on the machine it runs on. Nothing installs an archivist tree, a venv
   or a vault holding `chain-<name>-node` on the node, and nothing reads `node-host-key` out of Secret
   Manager. A hook set anyway fails every week as a `WARNING` line in the backup log, and the data book
   silently stops growing. **Until it is built, leave `HOST_BOOK_PUSH` unset and push the ranges from the
   operator's machine** after each weekly export (or at least before going to sleep):
   `$A/ops/chain-book.py push-ranges gs://<tenant project>-artifacts/blocks/ranges/ --deployment <host>
   --identity chain-<name>-node --book <data book uuid> --channel <data book channel>`. It skips the ranges
   the book already holds, so it is safe to re-run. The first push also proves the data book's channel is
   not `Minimal`: `push-ranges` refuses one, because its leaves would not be attested.

## SLEEP runbook (plan §3)

Each step is presented and waits for the operator's word. On any failed gate: stop, mark ❌, say why below
the panel, and do not continue to the next step.

**1 · Preconditions.**
- Host project + node seat exist (setup 1–2); `$A/ops/chain-book.py pull-spec --deployment <host> --book <code
  book uuid> --channel <n> --to "$W/spec-check.json"` succeeds and is byte-identical to the tenant's spec.
- The node has NO public RPC, checked live: no extra entry in the tenant deployment config's `rpcs`; no
  `public-tls` / nginx on the node; `gcloud compute firewall-rules list --project <tenant project>` shows no
  rule opening 9944 or 30333 beyond the VPC connector's range; `gcloud compute instances list --project
  <tenant project>` shows no other VM in the node's network (`default-allow-internal` opens every port to
  it). Services reach the node at its reserved internal IP.
- A recent tap: the series' last tap is complete and verified (mnem-accession, `$A/ops/shelf.py status
  <mount>` on its volume).
- Gate fails → stop. Close the public path / run a tap first (mnem-accession), then start again.

**2 · Freeze writes.** For each of `intake`, `autoapprover`, `custodian-session`, `mnem-toolbox`,
`custodian-signer`: `gcloud run services update <svc> --project <tenant project> --region <region>
--scaling=0`. Pause every queue: `gcloud tasks queues list --project <tenant project> --location <region>`,
then `gcloud tasks queues pause <queue> --project <tenant project> --location <region>`. Keep `chain-relay`,
the node and the index up. Gate: every service reports 0 instances, every queue `PAUSED`. (`--scaling=0` is
the stop; `update --no-traffic` leaves the old revision serving — mnem-cloud #415.)

**3 · Last content tap + its manifests (the LAST anchor), then cut the node off.**
- Check first that the Reading Room's push still lands with step 2's services at zero.
- Tap past the previous tap and verify (mnem-accession's loop): `$A/ops/shelf.py open <volume id> --device
  <disk>`, the IAP tunnel to the node, `$A/ops/shelf.py tap <mount> --rpc ws://127.0.0.1:9944`. File that tap's
  manifests into the chain's own tapping book: `$A/ops/stage-locations.py <CODE> --room http://127.0.0.1:8378
  --archive <archive> --book <tapping book uuid>`; show the batch, push on the word, read back on chain.
  **Note the block that anchor finalized in.** This is the last write to the sleeping chain.
- Then close every write path into the node at once. The VPC connector has an IMPLICIT allow rule that never
  shows in `firewall-rules list`, so disabling `allow-run-connector-to-rpc` is not enough. Read the range
  (`gcloud compute networks vpc-access connectors describe <connector> --region <region> --project <tenant
  project> --format='value(ipCidrRange)'`) and add a DENY that outranks both:
  `gcloud compute firewall-rules create deny-connector-to-node --project <tenant project> --network=default
  --direction=INGRESS --action=DENY --rules=tcp:9944 --source-ranges=<connector range>
  --target-tags=mnem-node --priority=900`. Scale `chain-relay` (and `concierge-hands`, if deployed) to zero
  as in step 2.
- **Prove the cut live:** a probe from a connector-attached revision gets no answer on 9944 — never infer it
  from the rule list. **NOT BUILT:** there is no probe revision or script for this yet; until there is, run a
  one-off connector-attached job that opens `<node internal ip>:9944` and show the timeout.
- The tap reaches the node over the IAP tunnel (port 22), which this rule does not touch.
- Resume (abort the sleep) = `gcloud compute firewall-rules delete deny-connector-to-node --project <tenant
  project>`, scale the services back, `gcloud tasks queues resume <queue> …`.

**4 · Last range → F, and the roots AT F.** On the node (IAP ssh), disable the weekly `backup-blocks.sh` cron
line (it would write a range past F). After step 3's anchor is finalized, run it once by hand:
`sudo sh -c 'umask 077; MNEM_BUCKET=<tenant project>-artifacts /opt/mnem-host-push/backup-blocks.sh'` (with
`HOST_BOOK_PUSH` unset). Run ONLY that root-owned copy: root never runs anything under `/opt/mnem`, which the
node user owns. On a node without the pusher, first install the commit's script root-owned
(`sudo install -o root -g root -m 0755 backup-blocks.sh /usr/local/sbin/mnem-backup-blocks`) and run that
instead; it cannot run as `mnem`, which may not stop `mnem-node`. It exports
from the end of the last range to the finalized head. That range's `.json` `to` is **F** and its `to_hash`
is **H(F)**: `gcloud storage cat gs://<tenant project>-artifacts/blocks/ranges/<from>-<F>.json`. Push from the
operator's machine: `$A/ops/chain-book.py push-ranges gs://<tenant project>-artifacts/blocks/ranges/ --deployment
<host> --identity chain-<name>-node --book <data book uuid> --channel <n>`.

Then read every channel's root **at block H(F)** on the archive node, which keeps state at every block, over
the IAP tunnel. The file `at-F.json` this writes is THE source for step 6's gate, step 8's `channels` and
step 9's check. Never take the roots from a tap record: a tap reads roots at ITS OWN finalized head, which is
past F. Run it in `$W` with the archivist venv's python:

```bash
PYTHONPATH="$A/services/physical:$A/services/content:$A/services/mnembook" <venv python> - \
    ws://127.0.0.1:9944 <F> <H(F)> > at-F.json <<'EOF'
# chain-sleep snippet: roots-at-F
import json, sys
from physical import tapper
RPC, F, HF = sys.argv[1], int(sys.argv[2]), sys.argv[3].lower()
v = tapper.rpc_view(RPC)
got = v.block_hash_of(F).lower()
if got != HF:
    sys.exit(f"block {F} on this node is {got}, not H(F) {HF}: wrong F, or not the archive node")
roots = v.channel_roots_snapshot(block_hash=HF)      # {channel: {"root": kuri|None, "custodian": ss58|None}}
books = v.books_snapshot(block_hash=HF)              # {book_uuid: channel}
by_channel = {}
for book, cid in books.items():
    by_channel.setdefault(cid, []).append(book)
channels, rootless = [], []
for cid in sorted(roots):
    root = roots[cid]["root"]
    if not root:
        rootless.append(cid)                         # nothing anchored (or an undecodable entry): say so
        continue
    bound = by_channel.get(cid, [])
    if len(bound) != 1:
        sys.exit(f"channel {cid} is bound to {len(bound)} books at F ({bound}); resolve it by hand")
    channels.append({"channel": cid, "book_uuid": bound[0], "root_kuri": root})
json.dump({"final_block": {"number": F, "hash": HF}, "channels": channels, "rootless": rootless,
           "channel_ids": sorted(roots), "books": books}, sys.stdout, indent=1, sort_keys=True)
EOF
```

Gates:
- F ≥ the block step 3's anchor finalized in.
- The push lands `fast_forward` (or `up_to_date`). A refusal names the range and writes nothing (bad sha256,
  gap, overlap, or a held range whose `.json` differs): fix the source and push again.
- The snippet exits 0. Show its `rootless` list to the operator: those channels have no root at F. If it
  stops on a rooted channel bound to zero books or to several (book aliases), the run stops there. Decide
  with the operator which book uuid the sleep record names for that channel; never pick one silently.

**5 · Replay proof (the only proof the books rebuild the chain).** In a scratch dir, from the BOOKS only:
`$A/ops/chain-book.py pull-spec --deployment <host> --book <code book uuid> --channel <n> --to <scratch>/spec.json`,
`$A/ops/chain-book.py pull-ranges --deployment <host> --book <data book uuid> --channel <n> --to <scratch>/ranges`,
then `BIN=<node binary> $A/skills/metarium-chain-deployment/assets/recover-chain.sh --spec <scratch>/spec.json
--ranges <scratch>/ranges --base <scratch>/chain-data` (no `REPO` needed with `--spec`). Start the scratch
node from `<scratch>/chain-data` without `--validator` and without peers, on an RPC port the IAP tunnel is
not using, and read `chain_getBlockHash [0]` (= genesis) and `chain_getBlockHash [F]` (= H(F)). Gate: both
equal. No proof → **no step 9**; a mismatch means a wrong range or spec in a book: stop and investigate.

**6 · Final tap (closes the disk at F).** Tap again (`$A/ops/shelf.py tap <mount> --rpc
ws://127.0.0.1:9944`): it copies the tapping book's new blobs from step 3 and the final range. Gates, read
from the staged tap record (`~/mnem-shelf/staged/storage/taps/<series>/<tap id>.yobj`):
- `blocks.to_height` = F and `blocks.to_hash` = H(F).
- Every `channels[].to_root` in this tap equals that channel's `root_kuri` in `at-F.json`. A channel this tap
  copied at a root that is not its root at F means a write landed between F and the tap: go back to step 4.

**Do NOT run `ops/stage-locations.py` for this tap**: filing its manifests would be a write after F. They stay
on the volume under `manifests/` and staged under `~/mnem-shelf/staged-locations/<CODE>/`. The tap record has
no field to say "manifests not filed" (**NOT BUILT**); step 7 records it in the restore manifest. Close the
volume: `$A/ops/shelf.py close <mount>`.

**7 · Keys and the restore manifest: pointers, never bytes.**
- Record custody pointers (`{kind, fingerprint, location}`) for the validator/session keys, the node keys,
  sudo, the custodian, and the node's host key (`node-host-key`).
- Book keys are escrowed by K2 as leaves of the custodian's home book (`/keyring/escrow/…`). That is CONTENT,
  on the tap disks, so a wake needs the home book back before any key opens with the custodian's recovery words.
- Move the node keys in `gs://<tenant project>-artifacts/nodekeys/` into the vault before that bucket goes.
- Build the restore manifest with `bootstrap.restore_bundle.build_restore_manifest`. Its bundle-shaped fields
  have no disk counterpart here, so fill them as follows:
  - `archive_db`: the host data book's coordinates, e.g. `"host data book <data book uuid> (channel <n>):
    chain/blocks/, ranges 1..F; no node DB was kept"`.
  - `channels`: the `at-F.json` rows with `disk_path: "n/a: contents are on tap series <series>, located by
    the tapping book's manifests + the final tap's unfiled manifests"`.
  - `key_custody`: the rows above.
- The builder takes no other fields, so add one key to the dict it returns before writing it:
  `manifest["notes"] = ["final tap <tap id>: its manifests were NOT filed (a write after F); they are on
  volume <volume id> under manifests/ and staged under ~/mnem-shelf/staged-locations/<CODE>/"]`.
- Put the manifest in the CODE book through mnem-kilai (`ops/kilai-as-operator.py`). The plan names no path
  for it; use `chain/restore.json`.

**8 · Sleep record.** Build it with `content.chain_sleep.build_chain_sleep`:

```
build_chain_sleep(
    genesis=…,
    final_block=at_f["final_block"],
    channels=at_f["channels"],
    ranges=[every <from>-<to>.bin, 1..F],
    code_book={book_uuid, commit},
    key_custody=[…],
    tap={series, last_tap},
    slept_at=<ISO with tz>,
)
```

Here `at_f` is `json.load(open("at-F.json"))`. The builder refuses a missing hash, a gap in the ranges, key
bytes, and a missing tap. Write the result with `json.dumps(record, sort_keys=True)` to `record.yobj`.

File it in the HOST DATA book at its own `name` + `.yobj` (`/sleep/<genesis8>/<YYYYMMDDTHHMMSSZ>.yobj`).
`chain_sleep` is a BOOK-LOCAL type: the global bundle does not have it, and `kilai.py file` validates every
`.yobj` with the schema required. So stage the type doc FIRST, in the same shallow worktree, and the record
validates against it in the same push. Dump the type doc into `$W`:

`PYTHONPATH="$A/services/content" <venv python> -c 'import json; from content import chain_sleep as cs; print(json.dumps(cs.CHAIN_SLEEP_TYPE_DOC, indent=2, sort_keys=True))' > chain_sleep.ytype`

Then, in `$W` with `K` as defined above, run:

1. `$K -- clone --origin-book <data book uuid> --origin-channel <n> --shallow --as <dir>`
2. `$K -- file --as <dir> --path /.ytypes/chain_sleep.ytype --data-file chain_sleep.ytype`
3. `$K -- file --as <dir> --path <record path> --data-file record.yobj`
4. `$K -- push --as <dir> -m "chain_sleep"`. This is ONE push.

The `.ytype` path is `content.book_local_types.local_type_path("chain_sleep")`. **NOT BUILT:** a
`chain-book.py` subcommand that does this in one step.

The record leaf is attested as an arikuri only because the data book's channel is not `Minimal`. `kilai.py
push` does not check that itself, but step 4's `push-ranges` on this same book refuses a `Minimal` channel,
so a landed step 4 has already proved it. Read the record back on the host chain with
`$K -- read --as <dir> --path <record path>`, and the restore manifest from the code book the same way. This
is the mark on another chain.

**9 · Nothing moved past F, flip, then stop.** Over the IAP tunnel, compare the roots at the CURRENT
finalized head with `at-F.json` and with the sleep record as filed. The roots, the book → channel
bindings and the channel set must all be unchanged, and `total_channels()` must still count only channels
that existed at F:

```bash
PYTHONPATH="$A/services/physical:$A/services/content:$A/services/mnembook" <venv python> - \
    ws://127.0.0.1:9944 at-F.json record.yobj <<'EOF'
# chain-sleep snippet: nothing-past-F
import json, sys
from physical import tapper
RPC, AT_F, SLEEP = sys.argv[1], json.load(open(sys.argv[2])), json.load(open(sys.argv[3]))
v = tapper.rpc_view(RPC)
n, head = v.finalized_head()
now = v.channel_roots_snapshot(block_hash=head)
at_f = {c["channel"]: c["root_kuri"] for c in AT_F["channels"]}
problems = []
books_now = v.books_snapshot(block_hash=head)
if books_now != AT_F["books"]:
    moved = sorted(set(books_now.items()) ^ set(AT_F["books"].items()))
    problems.append(f"book bindings changed since F: {moved}")
if sorted(now) != AT_F["channel_ids"]:
    problems.append(f"channel set changed: {AT_F['channel_ids']} at F, {sorted(now)} at #{n}")
total = v.total_channels()
if not set(range(1, total + 1)) <= set(AT_F["channel_ids"]):
    problems.append(f"TotalChannels is {total} at #{n}: a channel was created after F")
for cid in sorted(set(now) | set(at_f)):
    root = (now.get(cid) or {}).get("root")
    if root != at_f.get(cid):
        problems.append(f"channel {cid}: {at_f.get(cid)} at F, {root} at #{n}")
if {c["channel"]: c["root_kuri"] for c in SLEEP["channels"]} != at_f:
    problems.append("the sleep record's channels are not the roots at F")
if SLEEP["final_block"] != AT_F["final_block"]:
    problems.append(f"the sleep record's final block {SLEEP['final_block']} is not F {AT_F['final_block']}")
if problems:
    sys.exit("NOT SAFE TO STOP, a write landed after F (go back to step 4):\n  " + "\n  ".join(problems))
print(f"nothing moved past F: {len(at_f)} channel roots at #{n} equal block {AT_F['final_block']['number']}'s "
      f"and the sleep record's")
EOF
```

Any difference → a write landed after F: go back to step 4. `$A/ops/shelf.py status <mount>` on the final volume
is a second, weaker check only: it compares against this machine's staged tap frontier, which is at the
final tap's head and not at F, and it needs the volume open.

Then flip the control plane FIRST, so nothing that reconciles LIVE → running restarts anything: mnem-cloud
control-api `POST /custodians/{account_id}/sleep` (LIVE or SUSPENDED → SLEEPING; tenantctl steps `SLEEP` /
`SLEEP_FROM_SUSPENDED`). Then stop the node VM, keeping the instance and its disk:
`gcloud compute instances stop <node vm> --zone <zone> --project <tenant project>`.

**10 · Teardown (thorough, later, on a separate word).** Gate: steps 3–8 verified AND a wake rehearsal (WAKE
in read-only mode) has passed once from the host books + tap disks. Then delete the VM + its disk, the VPC
connector, Cloud Run services, App Engine, queues, the content and artifacts buckets, and (last, optional)
the GCP project — mnem-gcp-deploy / the chain skills for the mechanics.

## WAKE runbook (plan §4)

Choose ONE source first (prime directive 5). If the kept disk still exists and you wake from the books,
delete it afterwards.

1. **Project + VM.** A new GCP project (or the old one if kept); the node VM from the code book's node config
   (metarium-chain-deployment).
2. **Binary + spec.** Build or fetch the node binary at the recorded commit. `$A/ops/chain-book.py pull-spec
   --deployment <host> --book <code book uuid> --channel <n> --to <dir>/chainspec-raw.json` and start from
   it **verbatim** — same genesis hash; every `bookUUID`, permalink and grant binds to it.
3. **Replay.** `$A/ops/chain-book.py pull-ranges … --to <dir>/ranges`, then `$A/skills/metarium-chain-deployment/assets/recover-chain.sh --spec
   <dir>/chainspec-raw.json --ranges <dir>/ranges --base <base>`. Gate: block F's hash equals the sleep
   record's H(F) (as SLEEP step 5).
4. **Keys.** Restore the validator/session keys from the vault (metarium-chain-deployment
   `references/keys-and-genesis.md`); the chain produces blocks again from F.
5. **Content from the TAP DISKS.** A new content bucket, restored disk → store, located by the tapping book's
   manifests plus the final tap's manifests on the volume (they were never filed); the custodian's home book
   FIRST so the K2 escrow opens; verify every channel against its `root_kuri` at F. Mechanics: mnem-restore
   (Mode A/B step 3; Mode C C5–C6 for the from-paper case).
6. **Services + index.** Redeploy services from their codebooks and the recorded image digests; rebuild the
   index (Datastore) from chain + content (`$A/ops/sync-index-projection.py`, then
   `$A/ops/verify-index-completeness.py`). **Waking in the OLD project: first `gcloud compute firewall-rules
   delete deny-connector-to-node --project <tenant project>`**, or the redeployed services cannot reach the
   node; resume the paused queues.
7. **Flip + record.** control-api `POST /custodians/{account_id}/wake` (SLEEPING → LIVE only; a billing
   resume never wakes a sleeping chain). Build `content.chain_sleep.build_chain_wake(genesis=,
   restored_head={number, hash}, sleep_record=<sleep path>, woke_at=, sleep=<the sleep record>)` — passing
   `sleep=` makes it check the restored head equals the record's final block. File it next to the sleep
   record at `/sleep/<genesis8>/wake-<YYYYMMDDTHHMMSSZ>.yobj`, in the same shallow-lane way as SLEEP step 8.
   Stage `/.ytypes/chain_wake.ytype` first, in the same worktree and the same push: `chain_wake` is book-local
   too. Dump it with the step-8 one-liner using `cs.CHAIN_WAKE_TYPE_DOC`.

Read-only wake stops after step 3 (+ 5): the chain is browsable without being operated.

## Record shapes

`services/content/content/chain_sleep.py` holds both book-local yTypes (`/ytypes/chain_sleep/`,
`/ytypes/chain_wake/`) and their pure builders. Paths are named by the UTC second:
`sleep/<genesis first 8 hex>/<YYYYMMDDTHHMMSSZ>.yobj` and `…/wake-<YYYYMMDDTHHMMSSZ>.yobj`. The sleep record's
one edge (`rel:references`) is the final range's commit marker `/chain/blocks/<from>-<F>.json`.

Key-custody rows are `{kind, fingerprint, location}`, pointers only:
- **fingerprint** = an SS58 address, or a hex prefix of **at most 16** characters (optionally `sha256:` /
  `blake3:`). For node keys record an ss58 or a ≤16-hex prefix fingerprint — full digests and libp2p PeerIds
  are refused (a full-length hex value cannot be told apart from key bytes).
- **location** may carry `metarium://0x<64 hex>/…` (e.g. the K2 escrow folder) or a `blake3://<64 hex>` kuri;
  any other run of 64+ hex is refused.
- Refused anywhere in a row: a field named seed / secret / mnemonic / private, and a run of 12+ BIP39 words.

## Where each command lives (origin/main)

| thing | file:line |
|---|---|
| `push-ranges` / `pull-ranges` / `push-spec` / `pull-spec`, `--book --channel --as` | `ops/chain-book.py:448-465` |
| `--deployment --identity --vault` (every vault-bound op) | `ops/_vault_cli.py:61-73` |
| `Minimal`-channel refusal | `ops/chain-book.py:279` |
| `HOST_BOOK_PUSH`, `HOST_BOOK_PUSH_TIMEOUT`, `MNEM_BUCKET` | `skills/metarium-chain-deployment/assets/backup-blocks.sh:15-22, 41, 194-239` |
| `recover-chain.sh --spec --ranges --base`, `BIN` | `skills/metarium-chain-deployment/assets/recover-chain.sh:40-51` |
| `ops/shelf.py open / close / status / tap --rpc` | `ops/shelf.py:393-399, 410-412, 417-419` |
| `ops/stage-locations.py <code> --room --archive --book` | `ops/stage-locations.py:62-65` |
| `ops/file-request-kilai.py --kind --target --params` | `ops/file-request-kilai.py:267-269` |
| `ops/kilai.py clone --shallow / file / push -m / read` (via `ops/kilai-as-operator.py`) | `ops/kilai.py:176-181, 192-195, 205-209, 233-235` |
| `build_chain_sleep` / `build_chain_wake` / `sleep_path` / `wake_path` | `services/content/content/chain_sleep.py:333, 359, 321, 327` |
| `CHAIN_SLEEP_TYPE_DOC` / `CHAIN_WAKE_TYPE_DOC` (the book-local type docs to stage) | `services/content/content/chain_sleep.py:76, 105` |
| `local_type_path` (`/.ytypes/<name>.ytype`) | `services/content/content/book_local_types.py:40` |
| kilai's `.yobj` gate (schema required; pending `/.ytypes/` first) | `services/content/content/kilai.py:702-707, 788-843` |
| `tapper.rpc_view` | `services/physical/physical/tapper.py:101` |
| the two snippets above and the type-before-record push, run as written | `tests/test_chain_sleep_skill.py` |
| `finalized_head` / `channel_roots_snapshot` / `books_snapshot` / `block_hash_of` / `total_channels` | `services/mnembook/mnembook/client.py:1452, 1503, 1555, 1596, 814` |
| custody checks (`_fingerprint`, `check_custody`) | `services/content/content/chain_sleep.py:259, 271` |
| `build_restore_manifest` | `services/bootstrap/bootstrap/restore_bundle.py:38` |
| control-api `/custodians/{account_id}/sleep`, `/wake` | mnem-cloud `services/control-api/src/control_api/app.py:819, 824` |
| `CustodianState.SLEEPING` + transitions; tenantctl `SLEEP` / `WAKE` | mnem-cloud `packages/contracts/src/mnem_contracts/states.py:31, 57-60`; `packages/tenantctl/src/tenantctl/steps.py:142-145` |

## Boundaries

- Disks (register, open, tap, close, stage locations) are **mnem-accession**'s runbook; this skill only says
  when to tap and what to check.
- A restore from the custodian's recovery words + tap disks alone (no host books) is **mnem-restore** Mode C.
- Node build, keys, genesis mechanics → **metarium-chain-deployment** / **metarium-chain-operator**.
- Book writes on the host → **mnem-kilai** (shallow lane for the data book); requests → **mnem-operator**.
- Never regenerate genesis; never run the old node again once the chain is woken from the books.
