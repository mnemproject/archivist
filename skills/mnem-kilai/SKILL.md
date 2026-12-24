---
name: mnem-kilai
expose: operator
description: >-
  mnem-kilai — the LOCAL git-over-books WORKTREE (the "kilai" mechanism): clone any mnembook into a throwaway local
  deployment, buffer commits on the fork (off chain), and push back — fast-forward or
  reconcile-by-merge, never a clobber, never a history rewrite. Use this WHENEVER the user
  wants to: clone/fork a book locally, work on a book without touching the chain until ready,
  fetch the latest origin state into a fork, commit local edits git-style, push a fork back to
  its origin book, diff/log/status a fork, or serve a local read surface over one. Works over a
  LOCAL origin, a GCS-backed cloud origin, OR — for a joiner/operator with NO node — a cloud
  origin reached over the media GATEWAY with just their chain key + the book key + an actant seat
  (the remote-actant push). It is LOCAL + THROWAWAY + REBUILDABLE-FROM-ORIGIN — nothing in the
  worktree is authoritative; delete the dir and re-clone freely. It drives content.kilai.KilaiLocal
  + ops/kilai.py over deployments that mnem-archivist-operator provisioned; a conflicted push becomes
  a pull_request in the request book when one is named (mnem-request-loop), never a forced flip of
  origin's root. ALSO the CODEBOOK-AS-GIT-ORIGIN path: `git push origin` / `git fetch` / `git clone`
  against a codebook (`mnem::<deployment>/ch<N>` through ops/git-remote-mnem), wiring a checkout to its
  codebook (ops/codebook-remote.py), and pull requests reviewed and landed ON the codebook
  (ops/codebook-pr.py) instead of GitHub, and issues filed + closed there (ops/codebook-issue.py).
---

<!-- skill-refs-ok: kilai — in THIS file `kilai` is the MECHANISM (content/kilai.py, ops/kilai.py,
     kilai.json, kilai+relay). The SKILL is mnem-kilai. -->

# mnem-kilai — the local worktree over an origin book

> ⛔ **ONE CODEBOOK, ONE SOURCE OF RECORD** (operator directive, 2026-08-23). Changing a codebook's code
> means cloning a throwaway worktree of the ONE origin book and pushing back to it — never minting a
> SECOND BOOK to hold the change. The forbidden act is `Stack.fork_book` / `new_project` (which
> `provision_book` fulfils: a new channel, a new key, a new root). It is NOT the word "fork" and NOT
> `fork_codebook`, which is a clone into a throwaway worktree and IS this discipline — see the full
> statement in the fork section below.

**What it is:** git's clone/worktree made of treebook machinery. A worktree *knows its origin*
(book + channel), clones its content into a **local store + index** (a throwaway deployment dir),
buffers commits on the fork with **zero chain writes**, and pushes back through the one CAS the whole
system shares.

**What it is as software:** the `content.kilai.KilaiLocal` class plus the `ops/kilai.py` command-line
tool that wraps it, both part of the mnem content stack. To run anything in this skill you need:

- a Python environment with the mnem `content` + `physical` packages and the `ops/` CLIs importable;
- the URL of a chain RPC node (`MNEM_RPC`) and an operator key (`MNEM_OPERATOR_MNEMONIC`);
- **an actant seat** on the origin book's channel (that is what makes a push legal) and the book's
  **content key** (via `MNEM_KEYRING_PATH`);
- one of the three **origins** below — a local store dir, bucket credentials, or a media gateway URL.

Everything else in this document is the model and the operational discipline around those verbs.

**What it is not:** authority. The origin book's chain root is the truth; the worktree is
rebuildable from it at any time. It is also not the day-to-day archiving surface
(mnem-archivist-file files straight onto the live book) — reach for kilai when you want **staged,
reviewable, revertible** work: drafting, bulk restructuring, contributing to a book you don't
custodian (push → PR), or a safe sandbox over a precious book.

**The model generalizes past repo books.** kilai's fetch→commit→push→CAS is how ANY actant writes ANY
book it holds a seat on — not just code repos. The plain-content form is this very skill (kilai's own
`push` → `Stack.anchor_book`) for staged work, or the shared commit tail `content.commit_root` reached
directly via `physical.inventory.PrincipalBook.anchor` (mnem-archivist-file → "Git-push"): fetch the
on-chain root, commit into a local treebook, push the blobs to the shared store, then anchor the root via
the commit-lock CAS. The load-bearing invariant is the same —
**push the blobs to the shared store BEFORE anchoring the root** (never orphan) — and the CAS is the same
fast-forward check. So "wait for the custodian's drain" is ONLY for a writer who is *not* an actant; an
actant git-pushes itself.

## The ONE-cascade rule — the default for EVERY kilai op (not just big trees)

kilai lands a whole change set — one file or a hundred thousand — in **ONE folder cascade, ONE
anchor, with parallel content transfer both directions**. This is the standard path at every size;
the old incremental method (a per-file `file()` loop, each re-cascading the whole tree, then a
sequential blob-by-blob store copy) is **discontinued** — it is O(N²) hashing plus a fresh version of
every ancestor folder per insert (a small change buys a big blob churn), and it gains nothing on a
1-file push (one cascade either way) while it costs hours on a large one. There is no "fast path for
large trees"; there is just how kilai works.

What that means in practice:
- **Building the fork tree = ONE cascade.** Stage every leaf (seal each blob — parallelizable, the
  crypto releases the GIL), then cascade ONCE (`TreeBook.apply_leaves(add=[…])`), never `file()` per
  path in a loop. A whole directory goes in as a single change set.
- **Transfer is parallel, both ways.** The local store's on-disk layout is byte-identical to the GCS
  key layout (`<book_uuid>/blake3/xx/yy/<hash>`), so pushing content up and cloning content down are
  a **parallel `gcloud storage rsync`** of that directory — not a sequential DFS of one blob per
  round-trip. (Content-addressed reads re-hash on the way in, so a bad transfer is caught.)
- **Anchor ONCE.** After the closure is durable in the origin store, a single `push`/`anchor_book`
  flips the root: on a Minimal channel that's one `update_custodian_metadata`; on an AdHoc/Content
  channel a >2046-leaf batch auto-splits into chained lock-free commits — still one logical push,
  the CAS base pinned. Never anchor per file or per batch.
- **Cloning obeys the same rule** — parallel content pull into the local store, then load the tree
  locally (no per-blob network fetch). Delete-and-re-clone stays cheap.

Proven live on a code book: an **8,127-file** tree pushed in **~1 minute** (parallel seal + one
cascade + parallel rsync + single anchor) and cloned back in **~21 s** — the per-file method's
projection for the same tree was **1–2 hours**. This is the mechanism regardless of
size: compose `TreeBook.apply_leaves` (one cascade) + `gcloud storage rsync` (parallel transfer) +
one `anchor_book`. The CLI gives you this shape for free — `clone`/`push` are parallel-by-default
(a single `gcloud storage rsync` both directions for a GCS origin, falling back to the streaming DFS
for a local/gateway origin) and `import-dir` stages a whole directory in ONE cascade. Never a per-file
`file()` loop.

## Three origins — local, GCS cloud, and the media GATEWAY (remote actant)

kilai's origin store is pluggable; the verbs are identical across all three. Pick by what you can reach:

| Origin | When | Env |
|---|---|---|
| **local** | the book's store is a directory on this box | `MNEM_STORE_DIR` + `MNEM_INDEX_DB` |
| **GCS cloud** | you hold bucket creds — you run the deployment, OR you're a granted actant with a prefix-scoped SA (tier-1, even off-deployment) | `MNEM_CLOUD_STORE_REF=gs://bucket[/prefix]` |
| **media gateway** *(remote actant)* | you are a JOINER/operator with **no node** — you hold only your chain key, the book's content key, and an actant seat on the channel | `MNEM_CLOUD_STORE_REF=https://media…` + `MNEM_INDEX_URL=https://index…` |

**Which of the last two rows applies is a creds question, not a location question.** The content plane
is tiered by what credentials a writer holds, and a writer who can talk to the bucket directly should:
an actant granted a **prefix-scoped SA** (`ops/provision-content-plane.sh grant <app> <sa|->`) uses the
**GCS cloud row directly** — `MNEM_CLOUD_STORE_REF=gs://<deployment>-content/<app>` — even when pushing
from off-deployment (a laptop with that SA's key loaded is still tier-1: direct bucket I/O + chain CAS,
the index never in the loop). The **media-gateway row is for actants with NO bucket credentials at all**
(tier-2): it is still the only path for a joiner/operator who holds nothing but a chain key, book key,
and actant seat. Don't reach for the gateway just because you're remote — reach for it because you have
no SA.

**The remote-actant (gateway) path is the important unlock for that credential-less case
(`content.gateway_backend`): a joiner git-pushes a cloud book FROM A LAPTOP with no bucket
creds at all.** It works because git-pushing a channel you seat on never needed a filesystem
or bucket creds — every step goes through a door that already exists on the deployment:

- **read/write blobs** — over the gateway's serve (`GET /<book>/objects/<kuri>`) + accept
  (`POST /<book>/objects`) routes. Each object is authorized by the index's **R3 `/authorize-request`** (the
  same door `ops/collect-keys.py` uses; `make_gateway_mint` builds it: an ephemeral device key signs
  `(book, kuri)`, a one-time chain-key delegation vouches for it, the chain key signs the delegation ONCE,
  cold). The byte push gates only on a **listener** capability (an actant IS a listener), because
  content-addressing makes a push self-validating — you can only ever store bytes under the kuri they hash
  to, so *who-may-push* is all that's left to authorize. A direct **tier-1 bucket PUT** additionally
  lands **create-preconditioned** (`ifGenerationMatch=0` + a recorded crc32c): a name already occupied by
  *different* bytes raises a detected `PreoccupiedName` alarm on push, never a silent skip. The gateway
  accept hop itself carries no bucket precondition — there, content-addressing + verify-on-read remain
  the walls, and the pre-CAS presence gate (`verify_present_meta`, size/crc32c vs the values recorded at
  push) catches a pre-occupied name before any anchor attests it.
- **the authority that MOVES the book** — advancing the root (the chain anchor: commit-lock + `add_arikuri`
  + `update_custodian_metadata` CAS, actant-committable — NB kilai books need an AD-HOC channel
  (`adhoc_arikuri_allowed=true`, the metarium-v5 default): vcs leaves + branch-tip riders are attested
  as individual arikuris OUTSIDE the main root, which a commit+root-only channel rejects; the stack
  refuses a kilai anchor there with the remedy) and the master index projection
  (`POST /books/{book}/projection`, actant-gated) — stays actant-gated, NOT at the byte gateway. So the
  listener-gated byte push is safe composition, not a loosened wall.

So `clone/commit/push` from a laptop are just: `export MNEM_CLOUD_STORE_REF=https://media.<your-deployment>
MNEM_INDEX_URL=https://index.<your-deployment>`, then the normal verbs — the throwaway worktree stays a
local dir, only the *origin* store is the gateway.

## What makes a CLONE fast — and the two things that look like they should and do not

The clone's bill is round trips, never bytes. Three layers; the plan of record is
`docs/clone-transfer-authorization-plan.md`. **CHECK WHICH ARE IN YOUR CHECKOUT before relying on them** —
the third landed later than the first two, and this section is written to be read from a tree that may
predate it:

1. **A book-scoped capability** — one token for the whole book, verified offline, instead of one mint per
   object. `prefetch_book` on `HttpGatewayBackend` (#622–#625, merged 2026-08-23).
2. **A batch route** — `POST /:book/objects/batch`, many objects in one framed response.
   `read_batch` on the same class; `-1` = not held, `-2` = over the response budget, ask again
   (#626 server / #627 client, merged 2026-08-23/24).
3. **A batched sibling pre-read in the walk** — `_pre_read` in `replicate.py`: batch a folder's children,
   authorize only what the batch did not serve, read the remainder in parallel (#629). **This is the
   layer that makes layer 2 reachable at all**, so verify it — and note WHICH grep, because the obvious
   one is wrong here:

       git grep -n 'getattr(src, "read_batch"' -- services/content/content/replicate.py

   One hit: wired. No hit: **#629 has not landed in this checkout, and every clone here is still fetching
   one object at a time** whatever the other two layers say. Matching the `getattr(` too, not just the
   bare name — that file's `_pre_read` carries a long docstring, and a comment mentioning the seam would
   otherwise answer for the seam. That is not hypothetical — `read_batch` was
   built, deployed and verified live against the running service in exactly that state.

   **`git grep "read_batch("` does NOT answer this**, and getting that wrong is instructive. Every call
   site is duck-typed — `getattr(src, "read_batch", None)` then `batch(want)` — so `read_batch(` matches
   only `def` lines, and a second class defining the method reads as "wired" while nothing calls it. The
   general rule below still holds; **for a seam reached through `getattr`, the bare name in the string IS
   the invocation**, so name the file the caller must be in rather than counting hits.

   Measured on ch17 with all three: 563 objects in **105** requests and 0 per-object mints, against 563
   requests and 563 mints before. 87% of objects come back in a batch; the rest are single-child folders,
   which a source tree is mostly made of (73 of ch17's 104 folders have one child) — so a per-BFS-LEVEL
   batch would be 8 requests, and is the next step rather than a shipped one.

**A BOOK GRANT IS WORTH NOTHING WHILE THE GATEWAY DOES NOT HOLD THE BYTES.** On a deployment whose content
bucket is PRIVATE, every read is a 302 to a per-object **signed URL** minted by the index, and a
book-scoped capability carries none — signing is per object by construction. So the grant authorized the
gateway to serve bytes it did not have, the gateway redirected, and the per-object mint came straight back
through the redirect. Correct, deployed, and completely inert. What fixed it was mounting the content
bucket **read-only as a second local backend** (`MS_LAN_ROOT`, which is NOT `MS_STORE_ROOT` — that one also
feeds push-accept). Before promising anyone a clone speedup, check whether the gateway serves or redirects.

**A BATCH ENDPOINT IS NOT FASTER THAN N REQUESTS UNLESS THE SERVER READS CONCURRENTLY.** The first version
resolved its kuris in a serial loop of blocking I/O inside an `async fn`, which moved the per-object wait
from the client into the handler and changed the total by nothing.

**And this generalizes past this one seam:** grep for an INVOCATION, never a definition, and never take
"it is deployed and I watched it work" as evidence that the code path you care about runs. A route can be
live, correct, and reached by nothing. `<name>(` is the right grep for a direct call and the WRONG one
for a duck-typed seam — there, find the file that must hold the caller and grep it for the bare name.

## The guarantees (why a push never loses anyone's work)

- **Reconcile-on-moved-base = MERGE, never rebase.** If origin advanced while you worked, push
  materializes origin's tip locally, 3-way-merges it INTO your branch (two parents, yours first),
  and anchors the merged root — both histories survive. kilai forbids history rewrite.
- **The anchor's CAS base is PINNED** to the origin root the push observed (the
  `anchor-stale-base-clobber` rule: an anchor computed against a root that has since moved would
  silently overwrite the writer who moved it, so the base is carried into the CAS and checked there).
  A writer landing inside the push window makes the anchor **HALT**; the push fetches, re-merges,
  retries (bounded). Proven under real thread races in the stack's own concurrency tests.
- **A conflicted push never flips origin.** `--on-conflict defer` (default) files a
  `vcs_merge_state` on the fork and reports its path. Pass `--pr-book <request book> --pr-channel <n>`
  and the push FILES the `pull_request` itself, carrying that path — and ships the tip's closure to
  origin FIRST, because this lane returns before the ordinary sync-out and a PR naming a kuri the
  merger cannot resolve is worse than no PR. Without those flags nothing is filed and the push says so.
  `report` just prints the conflict triples; `raise` errors.
- **The closure ships before the flip.** Push syncs your new blobs into origin's store *before*
  anchoring (and the anchor's verify walls refuse to attest what isn't durable) — an origin-side
  reader never resolves an attested kuri to nothing.
- **The lock-ownership rule.** The commit-thread lock's *atomic acquire* is the decision — kilai never
  pre-reads who holds it (that would be a TOCTOU). free → acquire + anchor (self-merge); already ours
  → anchor; **held by another → after a bounded retry (~1 block), hand off as a `pull_request`
  (`contended`) rather than keep contending.** You never jump another writer's in-flight commit. (A
  *moved base* is the different case — `Mismatch` → merge + re-anchor.) `push(on_contention="retry")`
  opts out and reports `halted_exhausted` instead. The handoff FILES a PR only when a `pr_filer` is
  wired (`--pr-book`/`--pr-channel`); until PR B of docs/kilai-pr-design.md that filing did not exist
  anywhere, and this line said it did.

## Verbs (ops/kilai.py — env: `MNEM_RPC`, `MNEM_OPERATOR_MNEMONIC`, the origin store per the table above, key via `MNEM_KEYRING_PATH`/`MNEM_CONTENT_KEY_HEX`)

| Verb | What it does |
|---|---|
| `clone --origin-book B --origin-channel N --as <dir>` | Replicate origin into `<dir>/store` (**parallel content pull**, then load the tree locally) + attach the worktree; `<dir>/kilai.json` records the origin identity + fork base. |
| `clone … --shallow` | **O(1) clone, O(depth) append** — copies NOTHING. For adding a few leaves to a LARGE book without pulling it: reads pull only the folders along a touched path on demand (`CachingProxyBackend` over origin), writes go through to origin, and `file`/`rm`/`push` land **directly on main** via the delta anchor (`cascade_delta` + `anchor_book_delta`) — a bounded rebase-on-moved-root loop, never a 3-way merge. NO branches, merge, or offline history (use a full clone for those); requires a delta-safe (post-`size`-field) tree — every live book qualifies. This is the "isolate the sub-tree, change it, push" path, identical for a data book or a code book. |
| `import-dir --as <dir> --branch main --from <path>` | Stage an ENTIRE directory tree into the working copy in **ONE cascade** (parallel seal, then a single `apply_leaves`) — the standard way to bring in many files (`git ls-files` when `<path>` is a repo, else a filesystem walk; submodule gitlinks + symlinks skipped). Never loop `file`. |
| `file --as <dir> --branch main --path p --data-file f` | Edit ONE file in the working copy (`/worktrees/<branch>/…`), sealed + filed **locally only**. For many files use the one-cascade bulk import, NOT a `file` loop (per-call re-cascade — discontinued for bulk). |
| `rm --as <dir> --branch main --path p` | `git rm` — remove a file from the working copy, **locally only**; the next commit records it `removed` and a push ships the deletion. Tree-membership retirement, NOT deaccession: the bytes + every prior anchored root are untouched. Fails loud (`NotInTree`) on a path that isn't filed. |
| `commit --as <dir> --branch main -m "msg"` | Snapshot the worktree into a vcs commit + advance the ref — **buffered on the fork, no chain**. `--link PREDICATE TARGET` (repeatable, mnem-core 0.26.0) links the commit to a document, e.g. `--link intent:achieves blake3://<plan>`; a link is stored unencrypted, and a `--shallow` worktree refuses it. |
| `push --as <dir> --branch main [--on-conflict defer]` | FF or reconcile-by-merge back to origin; exits non-zero on `conflicts`/`halted_exhausted` (retry or open a PR). On a landed push it ALSO syncs the main-tree projection to the master index (`MNEM_INDEX_URL`) so path→kuri resolves against the anchored root — best-effort, warns with the manual `sync-index-projection.py` fallback if it can't (the anchor still landed). |
| `fetch --as <dir>` | Pull origin's live closure into the local store; advances the fork base; **moves no local ref** (your buffered commits survive — deliberately not the Follower's projection refresh). |
| `checkout --as <dir> --refish main --to <path>` | Materialize a ref's WHOLE tree onto disk — the working copy. **A `clone` does NOT write one**: it replicates sealed blobs into `<dir>/store` and loads a tree over them, so `<dir>` holds `kilai.json` + indexes and not one line of source. Anything that needs the book AS FILES (a build, a deploy, an editor) must check it out. All-or-nothing: a leaf that will not decrypt, or a ref that resolves to nothing, refuses and writes NOTHING rather than leaving a source tree with holes in it. Refused on a `--shallow` worktree (no branches, no local content). |
| `branches / log / status / diff / read` | Local, chain-free reads of the fork (`read` is ONE file; `checkout` is the whole tree). |
| `serve --as <dir>` | The local read surface (`ops/kilai-serve.sh` → index + media + the keyless `/<book>/vcs/<ref>/<path>` route) — serves buffered, un-pushed commits too. |

## Work on a kilai code book the git way (`ops/codebook-dev.py`)

For a whole build on a code book: clone it once, work in a local git folder (branches, worktrees, local merges), and
send the result as ONE kilai commit and ONE push. It uses the verbs above and `ops/kilai-as-operator.py`, and files
only what changed, so it avoids the `import-dir` trap (every file re-staged) described further down.

```bash
python ops/codebook-dev.py start  --deployment <D> [--identity <I>] --book <uuid> --channel <N> --to <dir>
python ops/codebook-dev.py finish --to <dir> --plan <path> --build <path> -m "<message>"   # signs nothing
python ops/codebook-dev.py push   --to <dir> --digest <digest>                              # on the person's yes only
```

- **Which books.** Only a kilai code book (`/repo/meta/repo.yobj`). A book with `/git/refs` is refused: use the git
  remote (the codebook-as-git-origin subskill below). A book whose files and `main` commit disagree is refused too:
  see "THE REF/TREE DIVERGENCE CHECK".
- **`finish`** needs a clean local `main` that holds the plan and the build record. The build record is JSON whose
  `plan` is the `--plan` path and whose `base_commit` is the commit `start` printed. It prints the batch (the full
  signing address, the archive, the chain's genesis, the channel, the book, every file and its change, the message,
  the whole build record, the links) and a digest over all of it. Show all of it. It can be run again at any time.
- **`push`** sends that exact batch or nothing. If the book moved since `start`, it refuses, merges nothing and prints
  how to bring the changes in, in a NEW folder. This differs from `kilai.py push`, which reconciles by merge.
  Afterwards it clones the book again and compares the commit, its links and every file with the local `main`.
- **Exit codes:** 0 done; 1 an unexpected error; 2 refused, this run sent nothing; 3 uncommitted toolchain; 4 outcome
  unknown, do not retry; 5 landed, read-back failed (the same command reads back again, without a second push), or an
  earlier batch of this folder landed instead of this one; 130 stopped by Ctrl-C with nothing sent.
- **After exit 4,** read the chain before anything else. The same push command then settles it. If the commit landed,
  it completes the push (the commit object, the index) and reads it back. If it did not, it refuses to send again
  without `--after-unknown`. When `main` has changed since, replace the batch with `finish … --after-unknown` and show
  the new one. Pass that flag only when the person is sure the first push did not land. The tool remembers every
  push that got no answer, so if an earlier one lands late, `finish` and `push` both say so and complete that one.
- **What the content addresses are.** `Plan: <path> <address>` and `Build: <path> <address>` in the message, and the
  `intent:achieves` and `rel:references` links when the installed mnem-core takes `graph`, name the STAGED LEAF: the
  sealed object filed at `/worktrees/main/<path>` in that commit's tree. It is not a hash of the file's text, and
  sealing the same text again gives another address. The path, the address and the message are stored unencrypted.
- **Refused by name, never dropped:** symlinks, submodules, executable files and a backslash in a file name. A kilai
  leaf is a path and its bytes. New files that a `.gitignore` leaves out are not sent; `finish` lists them, so read
  that list.
- **A rename that only changes capitals** (`util.py` to `Util.py`) is invisible to git on a disk that treats the two as
  one name (macOS). `finish` refuses it and prints the commands that fix it. It also warns when another worktree of
  the folder has one, since a merge from there carries the old name.
- **The seed** goes to the program's environment, as with `ops/kilai-as-operator.py`. The same user can read a running
  process's starting environment (`ps eww`), so do not run it on a machine account you share.
- **A secret in a finished batch** is not undone by a second `finish`: on an archive kept in Google Cloud Storage the
  push uploads the clone's whole store, sealed leftovers included. Start again in a new folder.

## Delegating to kilai from another skill

Another skill that needs to WRITE a directory into a book should hand the job here rather than
re-implement staging, cascade, or anchor. The boundary:

**kilai owns the mechanism** — clone (deep or shallow), stage, commit, push, the CAS, reconcile-by-merge,
the deferred `vcs_merge_state` on conflict (and, when the caller names a request book, FILING the
`pull_request` that carries it), and the index projection after a landed push.

**The caller owns the decision** — WHAT bytes to write, WHICH book + channel they belong in, what the
commit message says, and whether the material is allowed to be kept at all.

The caller hands over:

| In | Meaning |
|---|---|
| origin book uuid + channel id | which book is being written |
| a local directory (or a per-path list of files) | the content to land |
| branch + commit message | `main` unless the caller is staging a proposal |
| shallow vs full | append-only data book → shallow; versioned source book → full clone + `commit` |
| access: RPC URL, operator key, book content key, origin store env | the caller's credentials, not kilai's |

kilai hands back:

| Out | Meaning |
|---|---|
| push result `kind` | `fast_forward` \| `merged` \| `up_to_date` \| `conflicts` \| `contended` \| `halted_exhausted` |
| the anchored root kuri (and `commit_kuri` on a full-clone push) | what landed on chain |
| `pr_number` + `pr_path`, on `conflicts`/`contended` | the `pull_request` the handoff FILED — only when a request book was named (`--pr-book`/`--pr-channel`); `None` means no PR exists |
| `pr_error` | a request book was named and the filing FAILED — the push outcome still stands, nothing is lost, re-run once it is reachable |
| a `vcs_merge_state` path, on `conflicts` | carried into the PR's `params` so any actant can finish the reconcile |
| a non-zero exit on `conflicts`/`contended`/`halted_exhausted` | the caller must not treat a conflict as success |

Two rules for the caller: **never treat a shallow push's receipt as a commit** (see the gotchas), and
**never blind-retry a push that timed out** — re-`fetch` and inspect first.

## Flow: contribute to a book you don't custodian

1. `clone` the book → `file` + `commit` on the fork (as many commits as you like, all local).
2. `push` — if you're an actant and origin hasn't diverged: done (FF/merged).
3. If push returns `conflicts` (a deferred `vcs_merge_state`) or `contended`: re-run the push with
   `--pr-book <target's request book> --pr-channel <n>` and it files the `pull_request` for you,
   pointing at your branch tip + merge state (mnem-request-loop fulfils it: the merger reviews the diff
   and merges — always human-gated, and no `decision_policy` rule can auto-sign a merge).
   ⚠️ **NOT the no-write-grant case.** A push by a principal who is not an actant on the target channel
   fails at the chain with `CallForbidden`, which is neither contention nor a stale base, so it RAISES —
   `--pr-book` files nothing. A seatless contributor needs the delegated ingress lane
   (`physical.contribution.stage_contribution`), which has no caller yet: PR D of
   docs/kilai-pr-design.md. Ask the custodian for an actant seat, or use `message` in the meantime.
4. Done with the fork? Delete the dir. Re-clone whenever.

## Flow: REVIEW and MERGE a pull request (the agent gate)

The build loop's shape, on a book: **the gate reviews and files a verdict; the merger merges.** Every
command below exists and is driven end to end by `tests/test_pr_merge_surface.py` — if a step here goes
stale, that suite goes red in the same commit, which is the only reason to trust a recipe in a skill.

The queue lives in the custodian's REQUEST book; the code lives in the TARGET book. Two coordinate pairs,
because they are different books on different channels under different keys.

```bash
kilai.py pr list  --pr-book <req> --pr-channel <n> [--target-book <code>] [--status pending]
kilai.py pr show  --pr-book <req> --pr-channel <n> --target-book <code> --target-channel <m> --number N
kilai.py pr checkout … --number N --to <dir>     # materialize the proposal; run its suite in <dir>
kilai.py pr review   … --number N --verdict approve|request_changes|comment [--body …] [--claim]
kilai.py pr merge    … --number N [--reviewer <ss58>]…   # the MERGER's act, not the gate's
```

**THE DIFF IS KEYLESS AT THE LIBRARY LAYER — AND NO COMMAND IS KEYLESS TODAY.** Both halves matter, and
the second is the one I got wrong once already (#605 corrected the identical overreach for `vcs_diff`).

`bootstrap.pr_surface.proposal_diff` genuinely computes a diff with no content key: it walks structural
yObjs, which are cleartext. So a review-only reviewer CAN be a low-trust agent holding nothing — as a
library caller. But **`pr show` is not that caller**: it goes through `_target_stack` → `build_stacks` →
`KeyRing.key_for`, which RAISES for a book the keyring has no entry for. There is no keyless invocation
of the CLI, so a custodian cannot today review a contribution to a book they hold no key for.

Sharper still: `proposal_diff` has exactly ONE non-test caller (`ops/kilai.py`, keyed), and the toolbox's
`vcs_diff` reaches the book the same way — so keylessness is a library property that **no production
caller exercises today**.

The distinction still decides the design — `pr checkout` unseals bytes to RUN them and needs the key
irreducibly, while the diff does not — which is why they are separate commands and why a keyless open
path is worth building. It is just not built, and saying otherwise advertises a capability the wiring
withholds.

**An approval authorizes ONE TIP, not a branch.** `pr review` pins `reviewed_commit_kuri` to the tip that
would actually land, and `pr merge` refuses unless an approval names exactly that. If the contributor
pushes again, every prior approval is stale by construction and the refusal says so — distinctly from
"nobody reviewed this", because those need different actions.

**Whose approval counts is not optional.** `pr merge` defaults to the merger's own address; `--reviewer`
names others. A **requester's approval of their own PR never counts**. Residual worth knowing: a PR leaf
is re-filable by anyone holding a request-book seat — including the contributor — so the `reviews` array
is only as trustworthy as that book's write ACL. The verifiable answer is who ANCHORED each review
version (`content.commit.path_history`), and wiring that check is the unbuilt half of the two-key gate.

**What `pr merge` does, and what it will not do.** A push handoff leaves NO ref on the target (the anchor
is precisely what failed), so it is the bundle lane: the merge files a throwaway `pr-N` vessel at the tip,
merges ordinarily, and prunes. A conflicted merge is report-first — nothing written or anchored — and the
vessel STAYS, because it is then the only ref at the proposal. A re-run after a crashed status advance
finishes the bookkeeping rather than refusing, so that state is recoverable. `pr merge` is a **chain
write** and stays human-gated: `pull_request` is in `physical.policy.NON_DELEGABLE_KINDS`, so no
`decision_policy` rule can auto-sign a merge.

## Resolving a conflicted reconcile (the merger's discipline)

A `pull_request` / `vcs_merge_state` conflict means the fork's tree and origin's tree BOTH changed the
same leaves since they diverged. kilai handles the *mechanics* (3-way merge, HALT-on-stale-base); this is
how to resolve the *content* well — the same discipline for a code book or a data book, and it is exactly
how you resolve a git merge conflict:

- **Combine complementary changes; don't pick a side.** Two independent edits to the same leaf are usually
  BOTH wanted (worked case: one contributor paginated a handler, another added an auth gate — the merge
  keeps both, gate-then-paginate). Taking one side wholesale (`--ours`/`--theirs`, or "accept origin")
  silently drops a contributor's work. Read what EACH side intended and produce the union.
- **Reconcile 3-way, never replay leaf-by-leaf.** When both sides moved, a 3-way merge against the common
  base (what `push` does) auto-resolves the non-overlapping leaves and isolates the real conflict to a few.
  Replaying the fork's commits one-by-one onto the moved origin (a "rebase") re-fights every divergence —
  slow and error-prone. Prefer the merge; reach for a replay only when a truly linear history is required.
- **Check origin didn't already absorb it.** Before resolving, `fetch` + diff the fork against origin's
  tip: a parallel contributor may have already landed the same change — then there is nothing to merge and
  re-landing it duplicates work (git analogue: the PR was already merged while you worked). Always confirm
  the target state before redoing a reconcile.
- **The tip can move under you.** Origin's root — and a shared fork's tip — can advance mid-resolution
  (another actant/session). kilai's stale-base HALT + bounded retry enforces "re-read before you anchor,
  never a forced flip" on-chain — the same protection a `git push --force-with-lease` gives (vs a blind
  `--force` that clobbers). Re-`fetch` right before the final anchor.
- **Verify before you land.** Rebuild/re-read the merged tree and check it before anchoring — for a code
  book, run its tests. A conflict that resolves cleanly but breaks the *result* is worse than the conflict.

## Pushing a CODE BOOK an app is deployed from — the gate before the anchor

A push to a code book is a RELEASE: the next deploy builds from the tree you just anchored. So the
question is not "did the push land" but "would the image this tree produces actually run", and the
answer cannot come from your checkout — your checkout has every sibling package on `sys.path`, the
vault's variables in the shell, and a key in the agent. **The image has the app's own source plus the
vendored packages, the pinned requirements and the baked ENV** — and for an app built the other way
(mnem packages installed as WHEELS rather than vendored by PATH) the shape differs again; establish
which model an app uses before applying either, per `mnem-gcp-deploy` §1 and §5a.

Measured: four consecutive revisions of one app answered every content page with the same sentence,
for four different causes (no signer · no chain door — `SystemExit` when NEITHER `MNEM_RPC` nor
`MNEM_RELAY_URL` is set, which killed the instance · a package the vendored list did not carry · an
approval that landed on another request),
each shipping with a green suite and a healthy `/-/health`. Each cost a full assemble → push →
approve → deploy cycle, because each was found AFTER the anchor.

**So: assemble, PROVE the tree, then push.** Two static refusals in the assembler (the vendored set
is the import closure WALKED, module- and function-level; every unguarded third-party import is
pinned) and one live probe that opens the book on the assembled tree with the image's own env. Full
recipe, with the commands and the ledger row: **mnem-gcp-deploy §5a**. A worked implementation is
`ops/probe-codebook.py` + `ops/assemble-codebook.py` in the OAR dashboard repo.

This is the code-book twin of the ref/tree check below: that one asks whether the BOOK is coherent,
this one asks whether what you are about to put in it can run.

## THE REF/TREE DIVERGENCE CHECK — run it before you trust any code book (2026-08-22)

**A shallow push moves the ROOT and not the REF, so a book's content and its history drift apart
silently — and every read you would naturally reach for confirms the wrong answer.** The source-of-record
repair below ("deploy + plan pushes to a code book") fixed the *shadow tree*. It did NOT fix the ref, and
nobody noticed for eight days.

Measured on ch17 that day, with a full clone:

| what you ask | what you get |
|---|---|
| the book's anchored root (`clone` reports it) | `19662f0a…`, whose tree holds 897 paths **including** `worktrees/main/docs/k1-build-plan.md` |
| `checkout --refish main` — **what a deploy reads** | **358 files, and the plan doc is NOT among them** |
| the branch tip's date | **2026-08-14**, while content had been pushed through 08-18 and later |

So the deploy was reading a tree eight days stale while every byte pushed since sat in the book,
anchored, resolvable, and invisible to it.

**THE CHECK — and be precise about why this hid, because the tempting explanation is wrong.** It is NOT
that reads lie in general. On a FULL clone `read` goes through the ref (`ops/kilai.py`'s `read` →
`GitBook.read` → `resolve_tree(refish)`), so it would have shown the divergence. The trap is that the
pushes were SHALLOW, and a shallow worktree reads with `read_shallow`, which resolves from the ROOT — so
in the worktree you actually have in front of you, reading your work back returns bytes the ref cannot
reach, and confirms them. The divergence therefore survives exactly as long as nobody opens a full clone.
Listing the book root does not find it either; that finds a *shadow tree*, a different bug.

So the check that separates content from history is to **check out BY REF and look for something you know
you pushed recently**:

    kilai checkout --as <clone> --refish main --to /tmp/ref-check      # note: --to, not --out
    ls /tmp/ref-check/<a file you pushed since the last full-clone commit>

Absent ⇒ the ref is behind the root. Compare `log --branch main`'s newest date against when you last
pushed; if pushes are newer than the tip, every shallow push since was invisible to the deploy.

**Repairing it is a FULL clone plus a commit** — that is what moves the ref, and its parent will be the
stale tip, so the commit legitimately shows everything that accumulated. Before landing it, diff the
book's current-root leaves against your deployable: the root tree may hold files your source tree does
not, and a wholesale `import-dir` would delete them.

## The anchor door and the content door are SEPARATE questions (fixed 2026-08-22)

`build_stacks` had `use_relay = bool(relay_url) and gateway`, so the relay anchor was reachable only to
an operator whose CONTENT also moved over the media gateway. They are orthogonal, and conflating them
has a real cost:

- **how bytes move is a CREDENTIALS question** — a prefix-scoped SA is tier-1 and is explicitly blessed
  off-deployment (docs/content-plane-simplification.md §4);
- **how the root is anchored is a REACHABILITY question** — can this process dial the node at all.

The combination the coupling forbade is the ordinary one for a tenant whose **RPC is VPC-internal**:
bucket credentials, no route to the node. Such an operator was forced onto the per-blob gateway path for
content it could move in one parallel transfer. Measured on ch17, 5,471 objects: **~3 hours of
per-object round trips versus 42 seconds.** Worse than the wait, it invites hand-copying blobs around
the tool — which is exactly how a deploy context stops being derived from the book.

Now: set the relay and it is the chain door with ANY content store (local dir, `gs://` bucket, or the
gateway). If you are cloning a large book and it is crawling, check whether you are on the gateway path
for content when you hold bucket creds.

**The rule generalizes to every tool that reads the anchor, and a PRINTED REMEDIATION is the place it
bites hardest.** `ops/sync-index-projection.py` — the command a failed projection sync tells you to run —
hard-required `MNEM_RPC` and died on `KeyError: 'MNEM_RPC'` for the relay operator, i.e. exactly the
operator most likely to be shown it (found pushing ch17, 2026-08-23: the projection push 500'd and the
suggested fix could not be run at all). It now takes `MNEM_RELAY_URL` (+ `MNEM_RELAY_TOKEN`) as the chain
door, with either a `gs://` bucket or `MNEM_STORE_DIR` for content. So: **when you print a remediation,
check it runs in the environment of the operator who will read it** — a fix that only the node-holding
custodian can run is not a remediation for a tenant whose RPC is VPC-internal.

**What is closed and what is not.** With `MNEM_RELAY_URL` + a `gs://` bucket (or `MNEM_STORE_DIR`) that
remediation now runs with no node — which is the shell `ops/arann-tenant-env.sh` builds for a tenant
custodian, so the mnembyte case is closed. It is NOT closed for a **vault-bound** operator: `_vault_cli`'s
`env_from_context` sets `MNEM_CLOUD_STORE_REF` to the MEDIA GATEWAY ("what an operator acting from the
vault always is"), and the gateway as a CONTENT store is kilai-only wiring — the per-object mint/authorize
plumbing lives in `build_stacks`. There, `sync-index-projection.py` now refuses by name (instead of
`KeyError`) and points at the three ways on: bucket creds, `compute`+`apply` from a host that reaches the
store, or **ask the custodian** — whose chain-watcher refreshes the projection off the anchor event anyway,
so a stale projection is legitimately theirs. A better message is not a working remediation; wiring the
gateway store into that tool is open work, and its cost is the per-folder round trip this section is about.

Also worth carrying: export `MNEM_RELAY_TOKEN` alongside `MNEM_RELAY_URL`. "Keyless" means the relay holds
no chain signing key — every endpoint, reads included, is bearer-gated, and `arann-tenant-env.sh` does not
map a token, so a token-less relay read is a bare `HTTP 401`.

## Run kilai AS AN OPERATOR — the seed stays in the vault (`ops/kilai-as-operator.py`)

kilai predates the operator vault and reads raw env, so "act as the operator" meant exporting a signing
seed by hand — into shell history and `ps`. `ops/kilai-as-operator.py` binds a seat through
`operator_vault.choose()`, builds kilai's env with `_vault_cli.env_from_context()`, and execs kilai with
it: the seed goes vault → memory → child env, never a command line. It prints WHICH seat was bound and
the NAMES of the variables filled, never a value.

**RUN THE TOOLCHAIN FROM A CLEAN CHECKOUT OF MAIN.** `ops/kilai.py` inserts `services/*` on `sys.path`
relative to its OWN location, so kilai runs whatever is in the working tree it is invoked from — a dirty
repo silently ships unreviewed code into someone's book. (Lived: an archivist tree still carrying
concurrency work that had been WITHDRAWN from its PR in review, one anchor from a live book.)
`git worktree add ~/mnem-work/archivist-main origin/main --detach` costs seconds.

`kilai-as-operator.py` enforces exactly that rule mechanically. It takes a `--toolchain` (explicit flag,
else `$MNEM_TOOLCHAIN`, else THIS checkout — the script lives in the archivist, so its own repo is the
natural default), resolves it BEFORE
its imports because that is where they come from, and REFUSES when that checkout has uncommitted changes
— untracked included, since a stray module in `services/` is on `sys.path` exactly like a modified one.
It also refuses when it cannot check at all: a guard that could not run has not passed.

Note what the gate does NOT check: which BRANCH you are on. A clean feature branch satisfies it and still
ships that branch's code. Point `--toolchain` at a detached `origin/main` worktree for a real push.

## SHALLOW SHOULD USE THE WORKTREE — a design gap, not a law of nature

Shallow is the better default for appending to a large book (O(1) clone, O(depth) write), and both of the
reasons it is currently unsafe for a SOURCE book are incidental:

1. **`--path` means two different things** — branch-relative on a full clone, BOOK-REAL on shallow — so
   `--path mnembyte/server.py` silently builds a root-level shadow. Making shallow resolve to
   `worktrees/<branch>/p` like the full clone does removes the entire shadow class; `cascade_delta` does
   not care that the path is deeper, it is O(depth) either way.
2. **The ref never moves.** `push_shallow` → `anchor_actions_delta` advances the root and returns a
   `commit_kuri`, but writes no vcs commit and never touches `vcs/refs/<branch>` — hence `parents: []`
   and `changes: 0`. Everything a real commit needs is already reachable in O(depth): the parent is the
   current tip (one path read), the tree kuri falls out of the cascade, and the change set is the
   buffered `ActionLog` itself.

Until both land, a source book takes a FULL clone and a `commit`. When they land, shallow becomes the
right default everywhere and this whole family of incidents stops being possible.

## A long-lived worktree WEDGES on a half-open websocket — dial with a read timeout (2026-09-10)

A resident holder of a shallow worktree (the Reading Room, a service) keeps ONE substrate websocket to the
node for the life of the process. A public RPC behind a load balancer drops that connection when it idles —
SILENTLY: TCP stays half-open, `recv()` never errors and never returns. Every reconnect wrapper
(`_ReconnectingSubstrate`, `make_rpc_resilient`) fires on an EXCEPTION, so none fired; the first chain read
(`_origin_root` → `channel_custodian_metadata`) sat in `SSL_read` for minutes and every record read and every
stage queued behind it. A fresh process did the same read in 0.8 s — the tell that it is the connection, not
the query.

- Every long-lived `SubstrateInterface` is dialed with `ws_options=mnembook.client.ws_options()` (a 120 s read
  timeout, env `MNEM_WS_READ_TIMEOUT`); `build_stacks` and `dial_substrate` do this (#657). A bare
  `SubstrateInterface(url=…)` in a resident process is the defect.
- `WebSocketTimeoutException` is a DROP: reads are retried on a fresh socket, `author_submit*` never.
- Diagnosing a "hang" without py-spy on macOS: `sample <pid> 1` — a worker parked in `SSL_read` is a dead
  socket; `__psynch_cvwait` is a lock. Compare with a fresh process before suspecting the query shape.

## A BULK push over the gateway on a slow, flaky uplink — what failed five times (2026-10-15)

One live write — 297 records + 280 blobs (124 MB) into a tenant data book, by a vault-bound operator over
the media gateway, from a ~55–80 KB/s uplink — took six attempts. Every failure was in the TRANSPORT, none
in the content or the anchor, and each one is a gap any large kilai push meets on the same path.

- **The index mint's budget is 30 s — now `MNEM_INDEX_POST_TIMEOUT` — and the transport retries no
  timeout.** An object the gateway moves
  can cost an index `/authorize-*` round trip (a book write grant, `/authorize-write-prefix`, is one mint per
  book; the per-object path is one per object) through `bootstrap/kilai.py` `_post_json`, which passes
  `content.transport.index_post_timeout()` (env `MNEM_INDEX_POST_TIMEOUT`, default 30 s; it was a literal
  `timeout=30`, the one transport budget no env reached, beside `MNEM_GATEWAY_{GET,POST,PUT}_TIMEOUT`).
  `content.http_pool` never retries a timeout by design (the #726 gate: a retried stalled PUT tripled the
  time to fail). ONE call timed out at 30 s and the run died at blob 146 of 280 with ~96 MB already sent.
- **That stall was NOT the index — it was a DEAD POOLED CONNECTION (diagnosed afterwards from the App Engine
  request logs, 2026-10-15 UTC, all 3,355 non-heartbeat requests).** The failed mint never reached App
  Engine: no request at all STARTED between 08:06 and 08:23Z, and the run failed at ~08:21. The endpoint it
  called, `/authorize-write`, served 1,024 requests that day with p99 0.42 s and max 4.1 s. What preceded it
  was 15 minutes with NO index traffic — the run was busy PUTting large blobs straight to the bucket —
  so the mint went out on a kept-alive
  connection that the operator's NAT had silently dropped: no FIN, no RST, nothing for urllib3's
  dropped-connection check to see; the request went into a black hole and the read timed out. The earlier
  hang (attempt 4, killed after more than 10 minutes on idle sockets to the storage front-end, inside an 1800 s
  PUT budget) was probably the same thing — the bucket keeps no request log to confirm it. Fixed
  in `content.http_pool`: a connection idle longer than `MNEM_HTTP_IDLE_RESET_S` (default 60 s) is reopened
  rather than reused, and every pooled socket carries TCP keepalive. The lesson that generalizes: **before
  blaming a server for a client timeout, look for the request in the server's own log** — absent means the
  network, and a longer timeout only waits longer for nothing. (The ship retry below still earns its place:
  its fresh pass uses a fresh connection.)
- **The index DOES have a slow tail — on its BATCH endpoints, not the per-object ones.** Same log:
  `/authorize-write-batch` max 25.2 s (p50 1.85 s, n=13), `/presence-batch` max 10.6 s (n=33), the
  projection `put_book` max 8.7 s (n=6); none were cold starts (the day's four loading requests took
  3.3–6.4 s). A bigger batch could push those past a 30 s budget — that is handler cost, so an always-warm
  instance would not fix it; raise `MNEM_INDEX_POST_TIMEOUT` for very large batches until it is looked at.
- **A pre-anchor timeout is SAFE to retry; the anchor is NOT — these are different rules.** "A client
  timeout mid-push is NOT a failure — never blind-retry" (below) is about the CHAIN: a push is many
  extrinsics and a timeout can leave it half-advanced. Shipping a blob is not that. It is content-addressed
  and self-validating, and nothing names it until the anchor attests it, so a ship that landed but timed out
  is an unattested ORPHAN — garbage, never a record pointing at nothing. The same holds for a presence
  probe, which only reads. So bound-retry the byte ship and the durability check ON A TIMEOUT ONLY, and keep
  the anchor on the read-the-chain-then-resume rule. Proven in an app's data-book writer (bounded to 3).
  **kilai push now does this itself:** `_sync_out` re-runs a TIMED-OUT `sync_tree` pass (env
  `MNEM_KILAI_SHIP_ATTEMPTS`, default 3, `1` = off). Each pass prunes what origin holds and writes children
  first, so a retry RESUMES at the frontier rather than re-shipping; only a timeout is retried, classified by
  TYPE anywhere in the cause chain (`content.http_pool.is_timeout`), never by message. The cost is the one
  #726 named: a stall that never clears fails after up to N × the transfer's timeout, not 1×. The GCS
  `rsync` path and a `--shallow` worktree's per-`file` write-through are not covered.
- **The gateway's per-object presence probe SWALLOWS its own failures.** `HttpGatewayBackend.exists`
  catches every exception and answers "not held", so a probe that STALLED makes a verify wall refuse with
  "no longer in the store" for a blob that is there. (`prefetch_presence` is careful: a failed chunk is cached
  as UNKNOWN, neither present nor absent, and `exists` then falls back to its per-object GET — which is the
  path that turns a stall into "missing".) Before refusing on missing blobs, ask again about just the
  missing ones: a blob that is really gone stays missing on every look.
- **A writer that seals AT SHIP TIME has no resume.** `content/crypto.py` `seal` draws a fresh nonce per
  call, so the kuri (a hash of the sealed bytes) differs on every attempt: each re-run re-ships the WHOLE
  closure and leaves the previous attempt's blobs as orphans. Here that was 124 MB per attempt on a link
  that needed ~26–38 minutes for it. In a DEEP (non-shallow) worktree kilai seals ONCE: `file`/`file_many`
  seal into the worktree store and `_sync_out` ships those already-sealed blobs, so a re-push re-sends the
  same kuris. Everything that seals AS it writes to origin is exposed: a `--shallow` worktree (`ops/kilai.py
  file` → `kl.stage` seals straight to origin), `put_blob`/`put_stream`, and writers that call
  `Archiver.archive` per blob (a `Databook` subclass, an intake filer). The fix they need is a SHIP JOURNAL
  (plaintext hash → shipped kuri, re-verified for presence) so a re-run ships only what is missing, and some
  orphan collection for the attempts that did not anchor. Neither exists yet.
- **A write timeout must not cap the whole body on a slow uplink.** The 60 s signed-PUT default once failed every
  object larger than ~3.3 MB at 55 KB/s, because a body sent as bytes is one send under one timeout. #788 made it
  `MNEM_GATEWAY_PUT_TIMEOUT`; #926 STREAMS the signed PUT, so that timeout is now a stall limit and needs no
  sizing. The book-grant POST (`MNEM_GATEWAY_POST_TIMEOUT`, objects up to 8 MiB) still sends bytes: on a slow
  uplink it can time out and fall back to the streamed PUT. To see the uplink, watch a running upload:
  `nettop -P -L 1 -p <pid> -J bytes_in,bytes_out`, twice, a minute apart.
- **A stalled push says NOTHING — and here is how to tell whether it is safe to kill.** Attempt 4 sat for
  more than 10 minutes with flat `bytes_out`, 0 % CPU and two idle TLS sockets; the writer printed nothing
  after preflight, so the log could not say which stage hung. To diagnose: (1) flat `bytes_out` across two
  `nettop` samples means a stall; (2) `lsof -nP -p <pid> -a -i` gives the peer, and `dig +short AAAA <host>`
  on each endpoint tells you which one it is (here the object store and the App Engine index shared one
  front-end range, and the Cloud Run relay sat in another); (3) `sample <pid> 1` (see the section above).
  Before you kill it: if the book's chain root is unchanged (read it via the index or the relay) and the
  stalled sockets go to the store or the index rather than the relay, the anchor has not started, so a
  restart only re-ships. If the relay is involved, read the chain first; that is the never-blind-retry
  rule. And note that `pgrep -f '<script>'` also matches the `zsh -c` wrapper a harness launches it under,
  so read the child process's PID with `pgrep -fl`, or you will watch an idle shell. Open work: per-stage
  progress lines (sealed / shipped N of M / durable / anchoring) and a stall limit on large transfers, not
  only a total deadline.
- **A never-anchored book answers `404 {"detail":"unknown book"}`**, which differs from a route 404 only
  by its `detail` string. A preflight that reads every 404 as "index unreachable" refuses the FIRST write
  to every new book; that was attempt 1. Match the detail. Right after a first anchor, the index keeps
  saying "unknown book" for a few minutes, until the custodian's watcher projects it. That is lag, not a
  failed anchor; read the chain root before concluding anything.
- **The vault-bound operator's projection gap has a working in-process remediation.** (Context: the
  anchor-door section above. `sync-index-projection.py` refuses the gateway content door and wants the
  seed in `MNEM_OPERATOR_MNEMONIC`.) Open the book through `build_stacks` (the gateway wiring), then call
  `content.index_refresh.projection_rows(<book store>, root, head_commit_kuri=<landed commit>)` and
  `content.index_sync.RemoteIndexRepository(base_url=<index>, address=<ss58>, chain_sign=lambda m:
  keypair.sign(m).hex()).put_book(...)`, with the keypair held in memory from the vault. That pushed 320
  paths, stamped, on the tenant data book. It is what the tool should do, and it is proof the gap is
  wiring, not design. Separately, kilai push's own projection follow-on only WARNS on failure and does not
  retry: it timed out while the uplink was saturated, and the watcher caught up on its own. Its budget was a
  fixed 10 s (`RemoteIndexRepository`), then the 30 s mint budget, which a 12k-path code book missed on
  every push; the whole-book `projection` POST now has its own `MNEM_INDEX_PROJECTION_TIMEOUT` (default
  300 s, never below `MNEM_INDEX_POST_TIMEOUT`), while the small routes keep the mint budget.
- **A small push to a big book must not ask about the whole book.** `_sync_out` passes origin's
  `known_root` as `sync_tree(prior_root=…)`; when origin really holds it (a real probe, not the caller's
  word), the parallel walk diffs each changed folder against its twin in that root and skips only the
  UNCHANGED children origin holds. A new or changed folder being present proves nothing about its
  subtree (an interrupted `rsync` up or `copy_missing` over a set can land a parent before its
  children), so those are still walked node by node. Before
  that, a two-file push to a 12k-object code book made 94 presence calls (~10 minutes on a slow link). A
  FIRST push has no prior root and keeps the per-128-node chunks, which are fewer calls when everything is
  new.
- **kilai's store is NOT exposed to the sidecar-meta cache race; keep it that way.** An app cache that
  wrote the data file, then a `.meta.json` beside it, and verified both WITHOUT the lock, read "data with
  no meta yet" as corruption and DELETED a complete entry mid-commit (an intermittent eviction-test
  flake, misread for a while as LRU eviction). `LocalDirBackend` keeps ONE file per object, published by
  an atomic `replace` (re-hashed on read by `ContentStore.get`), so there is no second file to race. If a sidecar file
  is ever added, a verifier that does not hold the lock must treat a MISSING file as a miss, never as
  corruption.

## Gotchas learned the hard way (deploy + plan pushes to a code book)

**To WRITE, clone SHALLOW. Never deep-clone for a push.** A deep clone of a large code book over the media
gateway reached ~935 blobs in an hour and did not finish; the shallow clone of the same book completed in
seconds and pushed a `fast_forward` immediately ("copied nothing"). A deep clone replicates the book; a
write needs only the base root. An hour went into the wrong one before anyone checked.

**The FETCH direction is SERIAL and the push is not.** `content.replicate.sync_tree` dispatches to
`_sync_tree_parallel` only when `concurrency > 1`, and the default is `1`. `kilai.py`'s push passes
`_push_concurrency()` (`MNEM_PUSH_CONCURRENCY`); its fetch — which is what a CLONE runs — passes nothing
and gets the serial walk. Same file, same operation, opposite directions: one remembered, one forgot.
Measured: ~6-7 blobs/min serial. If a clone is crawling, this is why.

**KILLING A CLONE MID-COPY LEAKS THE COMMIT-THREAD LOCK, and a held lock blocks EVERY write to the book.**
`Stack.replicate_book` takes the lock for the whole copy and releases it in a `finally`, which a SIGKILL
skips. The next write dies on `ChannelCustodianMetadataCommitThreadAlreadyLocked`. This has bitten at
least twice, with an identical cause each time. If you stop a clone, release the lock in the SAME breath:

```
origin, *_ = build_stacks(tmpdir, BOOK, CHANNEL, shallow=True, signer=signer)
origin.mnembook.release_commit_lock(CHANNEL, signer=signer)
```

**Release with the key that TOOK it.** The operator's lock needs the operator's key, the custodian's needs
the custodian's — signing with the wrong one is a second failed extrinsic, not a diagnosis.
`force_release_commit_lock` is the sudo path for a holder that is gone.

**`fork_codebook` builds its worktree at a RELATIVE path**, so the CWD decides where a throwaway clone
lands. Run from a source checkout and a clone materialises inside your working tree. Run it from a scratch
dir.

**A nested wrapper script loses PATH.** A wrapper that resolves the operator mnemonic with an inline
`python3` failed when invoked from another script: the interpreter was not found, the mnemonic resolved
EMPTY, and the failure surfaced as `ValueError: Invalid mnemonic: invalid word in phrase with index 0` —
an error naming the KEY for a problem that was an unset environment variable two layers up. Export PATH
explicitly in any wrapper.

## Gotchas learned the hard way (an app's source push)

Three of these cost a working day between them, and each one is invisible until you go looking — the
tool reports success in every case.

- **A `--shallow` push DOES NOT CREATE A COMMIT, and says it does.** It appends leaves and anchors the
  root; the branch ref never moves. `push` returns `{"kind": "fast_forward", "commit_kuri": …}` and the
  CLI's own refusal on `commit` reads *"push lands them directly on main (a delta commit). Just run:
  push."* That receipt is not a commit: read it back and it has `parents: []` and `changes: 0`.

  So after three shallow pushes the book held the new bytes while `vcs/refs` still pointed at the previous
  commit — and everything that reads by REF showed the old tree: `vcs_log`, the console's Code and History
  tabs, and `checkout --refish main`, which is what a deploy uses. The book's content and its history had
  silently diverged.

  **Use shallow to append to a book you are not versioning** (a data book, a firehose). For a SOURCE book,
  where history is the point and the deploy checks out by ref, take the full clone and `commit`. After any
  shallow push to a code book, check `vcs/refs` actually moved.

- **`import-dir` re-stages EVERY file with a fresh kuri**, whatever changed. `kilai diff <origin-head>
  main` after one listed all 358 files as `modified`, including files never touched. Two consequences: the
  commit says nothing about what changed, and — the expensive one — any concurrent push conflicts on every
  file it touched, not just genuinely contended ones. A push conflicted on a module even after that file
  was made byte-identical to origin (sha256 verified both sides), because `merge_trees` compares KURIS and
  the re-staged one was new.

  Use `import-dir` for the first import of a tree. For an edit, use `file --path` per changed file: the
  commit stays legible and the conflict surface equals the files you actually changed.

- **Never root a worktree, a venv, or a long clone under `/tmp`.** A tmp reaper deletes by age while the
  job runs. It took 109 of 115 modules out of an operator's vendored `content` package (keeping exactly
  the 6 the running clone had recently read), emptied a venv's `site-packages` to bare directories, and —
  the one that wasted the most time — deleted a running clone's own object cache underneath it.

  That last one presents as data loss at the ORIGIN: the clone re-reads an object it already fetched,
  `LocalDirBackend` raises `FileNotFoundError`, and `ContentStore.get` translates that to
  `ContentError: unknown kuri <k>` — which reads as "the book is missing a blob". It was not. The object
  was in the bucket the whole time; a control check against a digest that never existed is what separates
  the two answers. It also explains a resumable clone whose progress counter goes BACKWARDS between
  attempts and never converges.

  Put worktrees and their venv somewhere durable (`~/mnem-work/…`). Cheap to do, and the failure it
  prevents looks like book corruption.

## Gotchas learned the hard way (a remote push to an app's code book)

- **A client timeout mid-push is NOT a failure — never blind-retry.** A push/anchor (and a fortiori a
  create_app) is many sequential extrinsics; a client-side timeout can leave the chain PARTLY advanced. Blind
  retry re-forks/re-mints → duplicate books (three orphaned channels came from exactly this). Instead:
  read the on-chain state (`channel_custodian_metadata`, new channels, actant sets), find the exact stopping
  point, and hand-resume ONLY the remaining steps. `clone` is already lock-held + resumable; treat push the
  same way — re-`fetch` and inspect before re-`push`.
- **A fork is ALWAYS RE-KEYED — it NEVER inherits the source key.** `fork_book`/`provision_book` mint the
  fork its OWN key and RE-FILE every source leaf (fetch by kuri, decrypt with the SOURCE key, re-seal under
  the new key + new channel context) — so the fork's root deliberately differs from the source's. Two
  consequences: the FORKER must hold the **source** key (decrypt-to-re-seal), and to `clone` a fresh fork
  you need the **fork's own** key from the keyring (delivered to you if you're not the custodian).
  *History:* an earlier fork implementation copied seals byte-for-byte and inherited the source key — an
  undecryptable-fork incident is WHY the one-primitive re-key exists; if a doc still claims forks inherit
  keys, it predates the fix. **Still true: re-collect the book key right before a real push** — an
  earlier-collected key can be superseded by a rotation.
- **`mint_book_key` auto-persists ONLY when `keyring_paths` are configured.** With paths wired (keyring
  mode: `MNEM_KEYRING_PATH` + backup), every mint saves+verifies to every path in the same call — the
  footgun killer. With NO paths configured it is in-memory only, and forgetting `save_keyring(...)`
  silently loses the key (the "keyring not persisted" incident, twice). Never run a book-minting flow
  without keyring paths.
- **Keyring FORMAT mismatch.** `ops/collect-keys.py --out` writes a FLAT `{book_uuid: hex}` file, but
  `KeyRing.load` (what `MNEM_KEYRING_PATH` feeds) expects nested `{default, keys:{…}}`. `KeyRing.load` now
  tolerates both, but if you hit a `KeyError`/parse issue, that's why. Do NOT pass the key via
  `MNEM_CONTENT_KEY_HEX` on the command line — a live content key there trips the credential-leak guard; use
  a keyfile.
- **A freshly-forked code book's `main` branch is UNBORN** — it has an anchored root folder but no branch
  commits. `clone` shows `branches: (unborn)`; your first `commit --branch main` creates it. Expected, not an
  error.
- **Getting the code IN ≠ getting it DEPLOYED.** Pushing + anchoring a code book as an actant is necessary
  but not sufficient: the custodian does not ship a root anchored by an OFF-LIST key (the
  trusted-publisher supply-chain gate, recorded on the app_runtime and applied by the custodian at deploy
  time). Being an actant lets you push; being a
  registered trusted publisher (or a custodian deploy-once) is what ships it. Confirm publisher-trust +
  the code book's deployable layout with the custodian before anchoring real deploy code.

## Subskill: codebook — pushing an app's deployable to its code book

An app's runtime is a **code book** whose files (`server.py`, `Dockerfile`, `requirements.txt`, …) live at
the **book root**; the custodian's rebuilder builds an image FROM that root (`build root → deploy the
container → map host`). Updating a live app = pushing a new code-book root. This is a kilai push with
app-specific steps and gates — do it in this order, and do NOT improvise a chain write against a live code
book.

1. **Identity FIRST — never reconstruct it from keyring files + grep.** You need: the code book uuid +
   channel, the data/client book uuids, your operator key (an actant of the code book), and the endpoints
   (RPC, index, media, keyring path). This SHOULD be self-serve in your principal book (a `whoami`); if it
   isn't there, that's a gap — record it durably and ask the custodian.
2. **Pre-push checklist (catches the deploys-but-crashes class):** the `Dockerfile` `COPY` line lists EVERY
   runtime module (a missing one = `ModuleNotFoundError` on boot — this has been hit more than once); tests
   green; and if the image installs your services as **pinned wheels**, any change in that source needs the
   **wheel rebuilt** or the deployed runtime ships stale code.
3. **Confirm the deployable layout with the custodian BEFORE anchoring real deploy code.** Files at root vs a
   branch worktree, and which paths the rebuilder reads, are the custodian's contract — verify, don't assume.
4. `clone` the code book (remote-actant over the media gateway if you have no node — see the table above);
   bring the whole deployable in via the **one-cascade bulk import** (`import-dir --from <dir>`), NOT a
   per-file `file` loop; `commit --branch main` (**a freshly-forked/never-branch-committed code book shows
   `branches: (unborn)` — your first commit creates main; expected**); `push` (single anchor,
   parallel-by-default transfer). A whole fork tree lands in one cascade + one anchor — 8,127 files in
   about a minute, measured.
5. **Actant-push ≠ deployed.** You can push as an actant, but the rebuilder IGNORES a root anchored by an
   OFF-LIST key (the trusted-publisher supply-chain gate). Being a **registered trusted publisher** — or the
   custodian doing a **deploy-once** — is what ships it. Confirm which applies to you.
6. **Two-party deploy** (you = operator, someone else = custodian): if you can't land the push or aren't a
   publisher, re-push with `--pr-book/--pr-channel` to file a `pull_request` (or send a `message`/`deploy`
   request) so the custodian applies + redeploys —
   see mnem-request-loop. Secrets/env/domain for the redeploy go via the custodian too (never secrets on the
   request book in plaintext — sealed `store_secret`).

## Subskill: fork a codebook — seed a NEW project from an existing book

> ⛔ **ONE CODEBOOK, ONE SOURCE OF RECORD** (operator directive, 2026-08-23). To change a codebook's
> code: `clone` a throwaway worktree of the ONE origin book, commit, `push` back to that same book. This
> section is for SEEDING A DIFFERENT PRODUCT.
>
> **What is forbidden is MINTING A SECOND BOOK**, not a word. `Stack.fork_book` / `new_project` →
> `provision_book` gives a new channel, its own key and its own root: a second source of record for one
> product's code. That is the act to refuse.
>
> **Two things this does NOT forbid, because both are named "fork" and neither mints anything:**
> - `fork_codebook` (`custodian_toolbox/tools/deploy.py`) is a CLONE into a throwaway worktree — "nothing
>   local is authoritative", in its own words. FIVE skills reference it — `mnem-appengine-deploy`,
>   `mnem-cloudrun-deploy`, `mnem-gcp-deploy`, `mnem-custodian-console-testing` and this one — and the
>   deploy skills make it step 1 while routing their authority back HERE, so forbidding it by name would
>   send an operator to this file to be told not to do what they were just told to do.
> - **A system-service codebook forked PER TENANT** from a mnem-cloud upstream, with opt-in updates
>   (`mnem-chain-acl`, `mnem-gcp-deploy`). Each tenant's copy is that tenant's one source of record; the
>   rule is one book per product per tenant, not one book in the world.
>
> This file also calls the local worktree "the fork" throughout — including five times in its own
> frontmatter `description`, the part loaded into an agent's context (line 9 alone carries two). That is why the rule is stated as
> *a second book*: a rule phrased as "never fork" forbids, by name, the verb its own description
> prescribes, twenty lines apart.
>
> **Why the line is drawn here.** A worktree is throwaway and rebuildable from origin at any moment. A
> second book is permanent, and it drifts silently — by the time anyone notices, both copies have work in
> them and neither is safe to discard.
>
> **NOT the evidence for it.** The ch17 incidents in this file are single-book WRITE-PATH defects, not
> divergence between two books: a shallow push moved the root and not the ref, and `read_shallow`
> resolves from the root, so read-back confirmed the wrong half (see the ref/tree divergence check
> above). One book, two states. Citing them as fork damage would tell an operator with exactly one book
> — the situation in every one of those incidents — that the class does not apply to them, and they would
> skip the check that does. "The deploy checks it out BY REF" is likewise not a guarantee of one state:
> by-ref checkout is the mechanism that let one codebook serve a ref eight days behind its root.
>
> **So when a push conflicts, reconcile by MERGE and push again, or file a `pull_request` against the
> same book. Never resolve a conflict by minting a parallel book** — that converts a merge you do once
> into a divergence you reconcile forever.
>
> ⚠ **Enforced nowhere, and the schema OFFERS the forbidden act.** `physical/requests.py` lists
> `source_book_uuid` among the codebook param keys and validates only that the uuid is PRESENT — never
> what it points at. `app_flow` returns it verbatim and `project_flow` provisions a `purpose="code"` book
> from it. So a `new_project` request can name a live codebook as its seed and nothing anywhere refuses.
>
> **A flat "source is role=code" check is the wrong guard**, and the reason is the predicate rather than
> the scope: the LEGITIMATE `create_app` source is itself code — the template it forks is full of code —
> so that check would refuse the most important sanctioned fork in the system. Tenant-scoping does not
> rescue it either, because both acts happen inside one tenant.
>
> The predicate that separates them is **"is the source the current source of record of a deployed
> product?"** — and both sides are already recorded: ALLOWED when the source is a registered
> `bootstrap_template`; FORBIDDEN when something points at it as its code book (a `register_book(purpose=
> "code")` under an active application, or a filed deploy plan naming it). Buildable from records that
> exist, so this is a predicate to design and test rather than an open question — wanting the early
> refusal where the request is validated, plus a backstop deeper in.
>
> Until that lands this is a rule you keep, not one the code keeps for you.

A **fork** creates a NEW book on a NEW channel whose content starts as a copy of a source codebook,
with the source recorded as the **upstream ancestor** (pull upstream later; reconcile-by-merge). This
is how a new project begins from an existing app's code — the project's provenance records mode = fork.
Two paths, by who you are:

**Path A — you ARE the custodian (direct):** `Stack.fork_book(source_book_uuid, source_channel_id,
configurator=…)` — creates the channel, binds the uuid, copies + re-seals the content under the fork's
OWN fresh key (fork re-keys itself), anchors. Then the create_app/install_app tail if it's an app fork:
seats, `register_book(role="code", purpose=…)`, runtime identity, deploy plan. Full realities (headless
run, resume-from-install_app on timeout, persist minted keys to ≥2 places, blank source unforkable):
**mnem-application-creator → "create_app realities"**.

**Path B — you are an OPERATOR (fork by REQUEST):** forking a codebook you don't custodian is a
**governance request** — file it in the custodian's request book (`new_project`, née `create_app`,
carrying the source book coords); the CUSTODIAN forks the code, arranges the new codebook (channel +
its own key + your actant seat + key delivery) and hands you access. Human-gated by default (it spends
chain state + mints keys — not on the auto-approver's allowlist). Then you `clone` YOUR new book and
work normally. The request may name the parent namespace in `params.namespace` (`--namespace /<parent>`;
accepted at filing, placed by the toolbox from NS2a, carried by the console from NS3; required from NS1b); a new namespace is its own kind, `create_namespace` (target = the new path; params exactly `display`, `sealed`, `admin`; non-delegable, so the custodian approves every one).

Fork gotchas (all learned live):
- **Clone the FORK, never author on a clone of the SOURCE.** A worktree's origin is pinned at clone
  time (`kilai.json`) — commits on a source clone would `push` to the SOURCE book. Materialize files
  out of the source clone for authoring, and `import-dir → commit → push` onto the fork's book once it
  exists.
- A freshly-forked book's `main` is **unborn** (anchored root, no branch commits) — first commit creates it.
- A client timeout mid-fork is NOT a failure — never blind-retry `fork_book` (duplicate books); read
  on-chain state and resume from `install_app`.

## Subskill: the codebook as a git `origin` (git-remote-mnem, codebook-remote, codebook-pr)

Since 2026-11-30 (The operator's plan: each chain is an org, each project a repo; the codebook is MASTER and
GitHub only a mirror plus nightly Releases), a repo's local checkout talks to its codebook with plain git.
This is kilai underneath — `KilaiLocal` + `push_fast_forward` — with git's own semantics on top.

**The layout a git push keeps in the codebook**

| Path | What |
|---|---|
| `/worktrees/main/…` | git `main`'s tree, exactly what deploys, the room and `release-code.py` read (unchanged) |
| `/git/HEAD`, `/git/refs/heads/*`, `/git/refs/tags/*` | one leaf per ref (`<sha>\n`) |
| `/git/bundles/<tip>.bundle` | incremental git bundles, never deleted; replaying them gives EXACT history (same SHAs as GitHub) |
| `/git/modes.json` | executables, symlinks (stored as target text) and submodules (NOT mirrored) of `main` |
| `/git/pulls/<n>.json` | codebook pull requests (below) |
| `/git/issues/<n>.json` | codebook issues (below) |
| `/git/config.json` | `{"protect_main": true}` makes the helper refuse pushes that move main, except a land |

**Wire a checkout (once per machine and checkout; remotes only, never a branch or the working tree)**
```
ops/codebook-remote.py wire <checkout> --remote mnem::mnembyte/ch32 --book <book-uuid> --python <archivist venv python>
ops/codebook-remote.py import <checkout> --dry-run     # size of what GitHub holds (main + tags); writes nothing
ops/codebook-remote.py import <checkout>               # first push: GitHub's main + tags, never local refs
ops/codebook-remote.py status <checkout>               # origin vs github, ref by ref
ops/codebook-remote.py freeze-github <checkout>        # the cutover: GitHub fetch-only, main tracks origin
ops/codebook-remote.py unwire <checkout>               # put back exactly what wire/freeze changed
```
Run `wire` from the archivist's MAIN checkout (the `git-remote-mnem` shim it writes to `~/.local/bin`
points into it; a linked worktree is refused because it disappears). The shim's python must import
`substrateinterface`.

**Name-form remotes, and several codebooks on one checkout (kilai build plan K3)**
```
ops/codebook-remote.py wire <checkout> --name kilai-<chain> --remote mnem::<chain>/<ns path>/<repo>
ops/codebook-remote.py wire <checkout> --name kilai-<chain> --remote mnem::<chain>/<ns path>/<repo> \
    --channel <N> --book <uuid>                               # the override: used as given, no tree walk
ops/codebook-remote.py import <checkout> --remote kilai-<chain> [--dry-run]
ops/codebook-remote.py status <checkout> --remote kilai-<chain>
ops/codebook-remote.py unwire <checkout> --name kilai-<chain>          # this remote only
```
- **Resolved once, at wire time.** A name-form URL (`mnem::<chain>/<ns path>/<repo>`, e.g.
  `mnem::<chain>/kilai/mnemproject/mnem-core`) is turned into a channel and a book by `resolve_for_wire`. The
  result is stored as `remote.<r>.mnemchannel` and `remote.<r>.mnembook`, and the URL it came from as
  `remote.<r>.mnemresolved` (`cmd_wire` in `ops/codebook-remote.py`). The URL keeps the name people read.
  The walk (`content.git_remote.resolve_name`) takes the top-level namespace from
  `ops/namespace-trees/<chain>.applied.jsonl`, then each segment by name in its parent namespace book's
  `/children`, then the repo by name. The chain's parent pointers must agree, and so must the book uuid with
  the genesis when it can be read.
- **The helper refuses a moved URL.** `content.git_remote.channel_for` (called from
  `ops/git-remote-mnem`'s `remote_channel`) refuses a name-form URL with no `mnemchannel`. It also refuses
  when the URL is no longer the `mnemresolved` one (after a `git remote set-url`, say), and tells you to
  re-run `wire`. Nothing is re-resolved behind your back.
- **Ambiguous names are refused, whatever the role or lifecycle.** `content.git_remote._named` judges
  uniqueness over EVERY child of that name: other roles, archived entries and `moved` entries all count.
  Two children of one name is a refusal, never a pick. The one match must also be an active `repo`
  (an active `namespace` for a path segment). `create_book(name=)` does not enforce unique names; only
  `create_repo` does.
- **`--channel N --book <uuid>` override the walk.** Pass both or neither. They are used as given, and
  `check_book` tests the book against the chain's genesis when it can be read; if not, a note says the book
  was not checked. When the walk cannot be done with what this operator holds, `wire` refuses, names the
  override, and changes nothing in git config. The chain reads `bind_operator` puts in `os.environ` are
  removed when the resolve ends, error or not (`_scoped_environ`), so no git child sees `MNEM_*`.
- **Several codebook remotes, each unwired on its own.** `wire --name <r>` (any name but `origin` or
  `github`) ADDS the remote. Nothing is renamed and no branch's upstream changes. What it added is recorded
  under `remotes.<r>` in `<git-common-dir>/mnem-wire.json`, so `unwire --name <r>` removes exactly that
  remote and its `remote.<r>.*` keys, and every other remote stays as it was. Unwiring a wired `origin`
  keeps the named ones too.
- **`--remote <r>` on the other verbs:** `import`, `status`, `freeze-github`, `unwire` (also spelled
  `--name`) and `repair-bundles`. The default is `origin`.
- **GitHub stays `origin` until freeze.** With a named remote, GitHub's `origin` is untouched, and
  `status`/`import` compare with it and read from it (`github_of`). If `origin` itself was wired, they use
  `github` instead. `freeze-github --remote <r>` is the cutover: `origin`'s push URL becomes
  `no-push://…` and `main` tracks `<r>`. Only one remote may freeze GitHub at a time, and
  `unwire --name <r>` puts back the push URLs and `main`'s upstream it recorded.

**Day to day:** `git push origin <branch>`, `git fetch origin`, `git clone mnem::…` — nothing else. The
push signs as the deployment's ACTIVE vault identity (`remote.origin.mnemidentity` to pick another;
`remote.origin.mnemnorelay=true` to anchor over `MNEM_RPC` when the relay token is stale). The seed is an
in-memory keypair, never an env var, and git children (hooks) get no `MNEM_*` at all.

**Push rules — git's, judged against the BOOK, not the client's view:**
- a non-fast-forward needs `+`, and is refused outright on the default branch;
- the default branch is never deleted, and a tag never moves without `+`;
- every push is built on a fresh view of origin and lands as ONE anchored flip CAS-pinned to it
  (`KilaiLocal.push_fast_forward`: never merges — `diverged` if origin moved, and the helper rebuilds,
  up to 4 attempts, then says `fetch first`).

This is the opposite of `kilai.py push`, which reconciles a moved origin by MERGE. For a git checkout
never use `kilai.py push`/`import-dir` on a wired codebook's `main` — the tree would stop matching any
git commit. If something outside git changed `/worktrees/main` (a `release-code.py` push), the next
`git push` of main puts the tree back to exactly git's tree.

**Pull requests on the codebook — review without GitHub**
```
git push origin my-branch
ops/codebook-pr.py open my-branch --title "…"
ops/codebook-pr.py show 3                                  # prints the head to review, its log + --stat
ops/codebook-pr.py review 3 --head <sha> --approve --test ".venv/bin/python -m pytest tests -q"
ops/codebook-pr.py land 3                                  # main + the record move in ONE flip
ops/codebook-pr.py comment 3 --body "…"                    # a signed comment on the PR; ONE flip
ops/codebook-pr.py verify                                  # read-only: author != approver, main only moves by a land
ops/codebook-pr.py protect-main on
```
- A review names the head it read and is refused if the branch moved; a test run must be of that head
  and runs in a clean checkout with no `MNEM_*` env. Only the command, head and exit code go on chain.
- `land` needs the LATEST review to approve the CURRENT head, no failing run at that head, and a
  fast-forward of main.
- **PR comments:** `comment N --body …` appends `{by, at, body}` to the record's optional `comments` array,
  one signed flip each (the same cost as an issue comment). Allowed on an open, merged or closed PR; never
  edited or deleted; it does not move the head, so it never invalidates a review. A record without the
  field reads as an empty list. Records are forever: no secrets, keys or exploit payloads in a comment.
- **Author != approver:** `review` and `land` refuse the PR's opener, anyone who wrote commits on its
  branch, and an `agent`-kind address without the `reviewer` capability (who is an agent, and what it may
  do, comes from `--roster FILE` or `git config remote.<r>.mnemroster`: `{address: {kind, capabilities,
  aliases}}`; keys normalised; a duplicate or malformed roster is refused; an address the roster does not
  list is a person for the equality rules). A PERSON may pass `--self-review` (fails closed: only with a
  roster that lists you as a person; an agent never); the review and the merge then carry `"override": "self"`.
  One identity opening and landing its own PRs now needs that override. `verify` is the custodian-side reader: it lists
  merged PRs whose approver or lander is the author, agents without the capability, a land with no
  approval, an override by anyone a roster does not list as a person (or any override with no roster), and a `main` that moved outside a land; it exits 1 on a violation and cannot undo anything.
- **What none of this stops:** these are tool-side checks over book data. A writer who holds a seat can
  edit `/git/pulls/N.json` or the refs directly, or use another git client; the chain gate is the seat and
  only the seat. `verify` DETECTS such a write afterwards (unless the records and refs were rewritten
  consistently); the remedy is a person revoking the seat and reverting. `by` in a record is the tool's
  `who`, not proven against the flip's signer. Soft separation, by decision (design Q56); the hard wall
  is the `pull_request` request lane, which has no producer yet. Design: docs/codebook-author-approver.md.
- **Where the helper keeps its cache:** `~/.cache/mnem-git/<deployment>/ch<N>/` unless `remote.<r>.mnemcache`
  (or `$MNEM_GIT_CACHE`) names another ABSOLUTE root (`ops/codebook-remote.py wire --cache DIR`); the
  remote's setting wins over the environment. `remote.<r>.mnemcachemax` / `$MNEM_GIT_CACHE_MAX` (`500M`,
  `2G`) caps each codebook's `store/`: over the cap, the store is cleared before the next clone and refills
  from origin (the coarse first cut; least-recently-used eviction is a later step). A cap smaller than the book
  empties the store and refetches the whole book on every operation, and the size is measured by walking the
  store each time. The helper only ever empties a folder it made (marker `.mnem-git-cache`): a non-empty
  folder without one, or a symlinked cache folder or `store/`, is refused (the old default root is adopted once).

**Issues on the codebook — findings filed where the code is (`ops/codebook-issue.py`)**
```
ops/codebook-issue.py open --title "…" --label security --severity high --path x.py --commit <sha> \
    --agent security-scan --run <id> --dedupe-key "<scanner>:<path>:<rule>"
ops/codebook-issue.py list [--all | --status triaged] [--label security] [--assignee <ss58>]
ops/codebook-issue.py show 7 | jq
ops/codebook-issue.py assign 7 [--to <ss58>] [--triaged]   # default: yourself, in_progress
ops/codebook-issue.py comment 7 --body "…"
ops/codebook-issue.py link-pr 7 3                          # open/triaged → in_progress
ops/codebook-pr.py land 3 --closes 7                       # main moves + #3 merged + #7 closed, ONE flip
ops/codebook-issue.py close 7 --reason wontfix --comment "…"
```
- Record: `{number, title, body, labels, severity, filed_by, filed_at, source{agent,run}, refs{paths,commit},
  dedupe_key, status open|triaged|in_progress|closed, assignee, linked_pulls, comments, closed{by,at,reason,pull}}`.
  Every verb is ONE anchored flip built on a fresh view (numbers never collide), signed like `git push`.
- The agent loop: a scanner files with a stable `--dedupe-key` (refused while an unclosed issue holds the
  key, so re-scans do not re-file; a closed one may be re-filed); a triage agent `assign`s itself, fixes on a
  branch, opens a codebook PR, `link-pr`s it, and lands it with `--closes`. A closed or missing issue refuses
  the whole land, so main never moves with the issue half-updated.
- Both tools take `--remote <name>` for a checkout with several codebook remotes (default `origin`). It is
  an option of the tool, so it goes BEFORE the verb: `ops/codebook-issue.py --remote kilai-<chain> list`.
- Records are forever: no secrets, keys or working exploit payloads in titles, bodies or comments — describe
  the finding and point at the path + commit.

**Which pull-request flow?** Two exist, and they do not see each other:

| You are… | Use |
|---|---|
| working in a git checkout wired to its codebook (the repos: room, archivist, cloud, sites, Metarium…) | **`ops/codebook-pr.py`** (records in the codebook, `/git/pulls/`; agents may land under the 2026-11-30 standing authorisation) |
| pushing a kilai fork the kilai way (`kilai.py push`) and it conflicted or contended, or contributing to a book you don't custodian | **`kilai.py pr …`** (`pull_request` in the custodian's REQUEST book; non-delegable, human-gated — see "REVIEW and MERGE a pull request" above) |

**GitHub downstream — the nightly (`ops/codebook-nightly.py`).** The only writer to GitHub once a
checkout is frozen, and it makes NO chain writes: per repo in `~/mnem-work/codebooks.json` it fetches the
codebook into `~/mnem-work/codebook-mirrors/<name>.git`, mirrors every branch and tag to GitHub (never
forced, never deleting; a refused main fails the repo), and when main moved cuts GitHub Release
`vM.N.0` (every nightly moves MINOR; `major NAME --yes` makes the next one MAJOR) as an annotated tag carrying
the notes and a `breaking:` line, pushed to GitHub before `gh release create --verify-tag`, with a source zip +
sha256 and an optional `build` hook (env VERSION OUT NOTES SHA; no tokens). A release GitHub already has for main is adopted, never cut twice. `run --dry-run` plans
without pushing; `install` writes the launchd agent (02:30 local) after checking `gh auth status`.

Code: `services/content/content/git_remote.py`, `codebook_pr.py`, `codebook_issues.py`; `ops/git-remote-mnem`,
`ops/codebook-remote.py`, `ops/codebook-pr.py`, `ops/codebook-issue.py`, `ops/codebook-nightly.py`. Tests:
`services/content/tests/test_git_remote.py`, `test_codebook_remote.py`, `test_codebook_pr.py`, `test_codebook_issues.py`,
`test_codebook_nightly.py`, `services/bootstrap/tests/test_git_remote_kilai.py`.

## kilai: repos in namespaces

The kilai app is the namespace `/kilai` on a chain. Its repos are code books with NO project, named in a
namespace (e.g. `/kilai/mnemproject/mnem-core`), and the name form above resolves to them
(`docs/kilai-agents-build-plan.md`).

- **The tree declares them.** A `[[namespaces]]` table in `ops/namespace-trees/<chain>.toml` may list
  `repos = [{ name = "<repo>", publishers = ["<ss58>", ...] }, ...]` (a bare string is a name with no
  publishers). `ops/namespace-migrate.py plan --chain <chain>` shows one `create_repo` action per repo. It is
  `done` only when the ledger holds the book `create_repo`'s own request made. Any other active book of that
  name in that namespace is a BLOCKER, never `done`.
- **`create_repo` (custodian toolbox, `tools/migration.py`)** runs
  `create_book(namespace=<path>, purpose="code", name=<name>)` for the first publisher (the custodian when
  none is named). It seats the other publishers as writers and delivers each one the book's key when the hand
  can. A key that could not be delivered is listed in `keys_undelivered`, never hidden behind `done`.
  - It is idempotent on (path, name). The request uuid is `repo_request_uuid(path, name)`, so a re-run adopts
    the book the first run made and never makes a second. Matching is per ledger, so it is per chain.
  - A re-run keeps the name on the book's `children/` entry (`_named_child` on `create_book`'s re-drive), so
    name-form links keep resolving. A first run that died part way shows `done` in the plan: re-run
    `create_repo` by hand to finish it.
  - It refuses, with nothing written: a malformed name or publisher list; a namespace the ledger does not hold;
    a name another active book in that namespace already holds.
- **`create_book(name=)` (`tools/governance.py`)** names a projectless book. The name goes on its registration
  and its `children/` entry (`name`, and `label` `<name> (<role>)`). `book_name_refusal` refuses it before any
  write when the name is not `[a-z0-9][a-z0-9._-]{0,63}`, when it is all digits (a link reads that as a
  channel), or when the book has a project. Without `name`, `create_book` is unchanged.
- **kilai's `index.html` (`ops/kilai-index.py`, the toolbox's `render_kilai_index`).** It lists the namespaces
  under `--path` (default `/kilai`) and, in each, its repos with their `mnem::<chain>/<path>/<name>` remote, a
  `git clone` line, the head and the tags. A repo whose name does not resolve by the name-form rule
  (ambiguous, not an active repo, or no `name` on its `children/` entry) is shown with the channel form
  `mnem::<chain>/ch<N>` and a note.
  ```
  ops/kilai-index.py --chain <chain>                              # DRY RUN (the default): writes kilai-index.html locally
  ops/kilai-index.py --chain <chain> --apply --confirm <chain>    # files /index.html; one anchor, only if it changed
  ```
  `--apply` signs on chain, so run it only on the person's word for that chain; `--confirm` must repeat the
  chain name. The page is filed with `Databook.file_leaf` and no `public`, so it is SEALED: only holders of
  the key of the namespace book at `--path` (the `/kilai` book) can read it. It is not a public web page.
  `ops/kilai-index.py` is operator tooling, not part of the public release: a public checkout does not have
  it, and the toolbox's `render_kilai_index` is the same renderer.

## Boundaries

- Provisioning (books, channels, ACLs, chains) — **mnem-archivist-operator** / the metarium skills.
- Day-to-day filing on the live book — **mnem-archivist-file**.
- WHETHER externally-sourced material may be kept at all (its licence) and WHICH sharded path it deserves —
  the **mnem-archivist** skill. It decides, then pushes through you; it never reimplements
  clone/commit/push.
- Governance of a push you can't land — **mnem-request-loop** (`pull_request`); of a fork you can't
  perform — the `new_project` request (see the fork subskill above).
