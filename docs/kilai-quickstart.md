# kilai quickstart — clone, edit, push a book from your machine or your app

kilai is mnem's git-over-books mechanism: any mnembook (a codebook holding source, a
databook holding records, a request book) can be cloned into a **local, throwaway
worktree**, edited with git-style verbs, and pushed back. A push is a **fast-forward or a
reconcile-by-merge** against the origin's live anchored root — with the anchor's CAS base
pinned, so a concurrent writer makes your push halt and retry rather than being clobbered,
and history is never rewritten. Nothing in the worktree is authoritative: delete the
directory and re-clone whenever you like.

This is the practical guide. The protocol spec is
[kilai-git-protocol.md](kilai-git-protocol.md), the worktree design is
[kilai-treebook-design.md](kilai-treebook-design.md), and the application runtime contract
(clone/mutate/push from inside a deployed app, PR vs self-merge rules) is
[mnem-application-runtime.md](mnem-application-runtime.md).

## 1. What you need

From your custodian (delivered when you join — see the
[application development guide](application-development-guide.md)):

| credential | env var | what it is |
|---|---|---|
| chain keypair | `MNEM_OPERATOR_MNEMONIC` | your sr25519 identity; must hold an **actant seat** on the book's channel to push |
| book content key | `MNEM_KEYRING_PATH` (or `MNEM_CONTENT_KEY_HEX`) | unseals the book's content; delivered sealed in your join packet |
| book coordinates | — | the origin book uuid + channel id |
| endpoints | see §2 | where content and chain anchors travel |

A **deployed application** holds a [runtime key](#5-the-runtime-key) instead of an
operator mnemonic, and injects it as a `signer=` argument rather than through env.

Run the tools from a repo checkout with the bootstrap venv
(`ops/setup.sh` builds it):

```bash
services/bootstrap/.venv/bin/python ops/kilai.py --help
```

## 2. Connection modes — the environment picks the transport

Content transport and anchor transport are **independent**; set one from each column.

| content (the bytes) | anchor (the chain root flip) |
|---|---|
| `MNEM_STORE_DIR` + `MNEM_INDEX_DB` — a local deployment on disk | `MNEM_RPC` — dial a chain node directly |
| `MNEM_CLOUD_STORE_REF=gs://…` — direct bucket I/O (you hold bucket credentials) | `MNEM_RELAY_URL` (+ `MNEM_RELAY_TOKEN`) — the keyless relay: it composes and reserves the nonce, **you sign locally**, it submits. No node access needed; your key never leaves your process. |
| `MNEM_CLOUD_STORE_REF=https://media.…` + `MNEM_INDEX_URL` — the **remote-actant** mode: blobs move over the media gateway, each transfer authorized per-object by the index (`/authorize-request`; batch + per-book doors cover bulk moves). No filesystem, no bucket creds — just your chain key + the book key + your seat. | |

Precedence: when both `MNEM_RELAY_URL` and `MNEM_RPC` are set, **the relay wins** and the
node is never dialled.

The common external-developer setup — no node, no bucket, a laptop and a seat:

```bash
export MNEM_CLOUD_STORE_REF=https://media.<deployment-host>
export MNEM_INDEX_URL=https://index.<deployment-host>
export MNEM_RELAY_URL=https://relay.<deployment-host>   # + MNEM_RELAY_TOKEN if issued
export MNEM_KEYRING_PATH=~/.mnem-archivist/<deployment>/<deployment>-keyring.json
export MNEM_OPERATOR_MNEMONIC="<your sr25519 mnemonic>"
```

## 3. The CLI — a code update end to end

```bash
K="services/bootstrap/.venv/bin/python ops/kilai.py"

# clone the origin book into a throwaway worktree directory
$K clone --origin-book <book-uuid> --origin-channel <N> --as ~/wt-myfork

# bring the source tree to disk, edit it with your normal tools
$K checkout --as ~/wt-myfork --refish main --to ./src
$EDITOR ./src/...

# stage the edited tree back (ONE cascade; adds/overwrites — deletions need `rm`)
$K import-dir --as ~/wt-myfork --branch main --from ./src
$K file       --as ~/wt-myfork --branch main --path docs/note.md --data-file ./note.md

# commit locally (buffered on the fork, off chain), then push
$K commit --as ~/wt-myfork --branch main -m "describe the change"
$K push   --as ~/wt-myfork --branch main
```

`push` prints what happened: `fast_forward` / `merged` (landed — the new root is anchored
on-chain), `up_to_date`, `conflicts` (deferred merge state; see §6), or `contended`
(another writer held the commit lock — safe to re-run). `fetch`, `log`, `status`, `diff`,
`read`, `branches` work as you'd expect. `serve` opens a local read surface over the fork.

**Shallow mode** (`clone --shallow`) copies nothing and keeps no branches — an O(1)
worktree for appending records to a big book (this is how governance requests are filed).
`file`/`rm` stage into a pending log; `push` lands the buffer as one delta commit.

## 4. The Python API — from inside an application

Two importable layers (installed packages in a service image; on `sys.path` via
`services/*` from a checkout):

- **`content.kilai.KilaiLocal`** — the pure worktree machinery: `clone` / `attach`,
  `file` / `file_many` / `unfile` / `commit`, `push`, `fetch`, `checkout`, `read`, `log`,
  `diff`, `status`; shallow: `stage` / `stage_delete` / `push_shallow` / `read_shallow`.
- **`bootstrap.kilai`** — the live wiring: `build_stacks(dep_dir, book_uuid, channel_id,
  signer=…)` builds the origin + local stacks from the §2 environment (relay, gateway,
  keyring all handled) and returns `(origin_stack, local_stack, key, keypair)`;
  `save_worktree` / `load_state` persist the worktree identity across invocations;
  `materialise_worktree` checks a branch out to `<dep_dir>/src`.

The worked, runnable example is
[examples/kilai_code_update.py](../examples/kilai_code_update.py) — `open_worktree()`
(clone or re-attach) + `update_code()` (file → commit → push, returning the `PushResult`).
The essential shape:

```python
from bootstrap.kilai import build_stacks, save_worktree
from content.kilai import KilaiLocal

origin_stack, local_stack, key, kp = build_stacks(workdir, book_uuid, channel_id,
                                                  signer=runtime_kp)  # or None -> env
kl = KilaiLocal.clone(origin_book_uuid=book_uuid, origin_channel_id=channel_id,
                      origin_stack=origin_stack, local_stack=local_stack, key=key,
                      project_path=f"{workdir}/clone-project.json", signer=kp)
kl.file_many("main", [{"path": "src/app.py", "data": new_source}])
kl.commit("main", "ship the fix", author={"address": kp.ss58_address, "authored_at": now},
          committed_at=now)
res = kl.push("main", signer=kp, author=..., committed_at=now, on_conflict="defer")
save_worktree(workdir, kl)     # so the next invocation can KilaiLocal.attach(...)
```

`signer=` on `build_stacks` is the seam a deployed application uses to inject its own
identity; with `signer=None` it reads `MNEM_OPERATOR_MNEMONIC` (the developer-shell case).

## 5. Connecting to the databook

An application's mutable state lives in its **databook** (`content.databook.Databook`) — a
book of strict-validated typed records, separate from the codebook. Open it over the same
§2 connection:

```python
from bootstrap.kilai import build_stacks
origin_stack, _local, _key, kp = build_stacks(scratch_dir, data_book, data_channel,
                                              signer=runtime_kp)
book = origin_stack.open_book(data_book, data_channel)   # -> content.databook.Databook
if not book.resume():          # load the anchored root BEFORE reading — a fresh process
    book.refresh()             # holds an empty tree until one of these runs

book.list("/")                                     # read surface
record = book.read_record("accounts/a1b2/profile.yobj")
book.file_record(yobj, path, signer=kp)            # strict-validated typed write
book.file_leaf(path, raw_bytes, signer=kp)         # opaque bytes (a log, an artifact)
commit = book.anchor(signer=kp, committed_at=now)  # batch commit: file N, anchor ONCE
```

Runnable example: [examples/databook_connect.py](../examples/databook_connect.py).

**Validation lives at the construction gate, kilai is transport.** `file_record` strict-validates
every record against the book-local yType registry (`/.ytypes/`, populated by `define_type`) —
that is THE gate, and `file_leaf` is the deliberate opaque-bytes exception. kilai's own
`file`/`stage` verbs seal bytes without a schema check (right for source files). So typed
records written over a kilai worktree must run `content.schema.validate_yobj(strict=True,
require_schema=True)` before staging — exactly what `ops/file-request-kilai.py` does — or,
simpler, go through `Databook.file_record` and keep kilai for the code tree.

### 5.1 Defining a yType — the standard

A yType is a JSON document validated by the yettagam meta-schema. Book-local types live at
`/.ytypes/<name>.ytype` inside your own book (registered with `Databook.define_type`, or
`content.book_local_types.define_local_type` over a worktree), are resolved **local-first**
(a local type shadows a global of the same name), and never enter the global schema. The
required shape, modeled on the live `request` type
([requests.py](../services/physical/physical/requests.py)):

```json
{
  "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
  "$version": "1.0.0",
  "$role": "type-definition",
  "name": "note",
  "label": "Note",
  "description": "What this record IS and how its fields are used — write it for a reader.",
  "kind": "concrete",
  "final": false,
  "singleton": false,
  "inherits_from": ["/ytypes/base/"],
  "definition": {"predicateGroups": {}},
  "schema": {
    "type": "object",
    "properties": {
      "title":  {"type": "string", "description": "…"},
      "status": {"type": "string", "x:enum": ["draft", "published"], "description": "…"}
    },
    "required": ["title"]
  }
}
```

The standards that are enforced, or that the tooling assumes:

- **`name`, `inherits_from`, `schema` are required** (registration refuses without them);
  inheritance references use the `/ytypes/<name>/` form and bottom out at `/ytypes/base/`.
- **`$version` is semver and it governs upgrades.** Registration compares the book's stored
  copy: absent/older → filed/upgraded, current → no-op, newer → hands off, and a **MAJOR
  gap is never auto-reconciled in either direction** (MAJOR means non-additive — property
  removal — and auto-upgrading would strip fields existing records validate against).
  Additive changes (a new field, a widened `x:enum`) are MINOR bumps.
- **Every property carries a `description`**, and closed vocabularies are declared with
  `x:enum` — a documented hint your builders enforce (jsonschema does not).
- **The strict gate closes the top level only** (`additionalProperties: false` against the
  resolved schema), so a typo'd field is rejected before sealing while nested objects (e.g.
  an open `extracted_metadata`) stay extensible. The gate also **stamps** each record's
  `ytype_version` from the resolved type at write time.
- A book-local type worth sharing graduates into the open global schema through a **YIP**
  (yettagam.net governance) — until then it is yours alone.

### 5.2 Adding yObjs through kilai

When records travel over a kilai worktree (the request-filing path is the worked example —
[ops/file-request-kilai.py](../ops/file-request-kilai.py)), the process is:

```python
from content.schema import validate_yobj

yobj = {"ytype": "/ytypes/note/", "title": "…", "status": "draft"}   # 1. build
validate_yobj(yobj, strict=True, require_schema=True, load=resolver)  # 2. THE gate (stamps ytype_version)
kl.stage("notes/2026-09/07/<uuid>.yobj",                              # 3. stage at a SHARDED path
         json.dumps(yobj, sort_keys=True).encode(), recorded_at=now,
         ytype="/ytypes/note/")
res = kl.push_shallow(signer=kp, committed_at=now)                    # 4. one delta commit, anchored
```

The type must already be registered in the book (§5.1). On a **full clone**, `resolver` is
`content.book_local_types.book_local_resolver(book, key=…)`; a **shallow** worktree has
fetched no `/.ytypes/`, so bring the type documents with you — the worked example builds a
static loader over the known type docs for exactly this reason
([file-request-kilai.py](../ops/file-request-kilai.py)). A shallow worktree is the right
shape for record appends — O(1) clone, staged blobs written through to origin (durable
before any anchor), the buffer landing as one commit.

### 5.3 Uploading a content file

A content file (a PDF, an image, a video, a dataset) is a **sealed leaf** like any other —
sealed to the book key by default, `public=True` only when you deliberately publish
plaintext. Three conventions make it a well-modelled write (they are what the
`com-mnem-data-modelling-auditor` audit checks):

1. **One item, one folder, one commit.** The media file, its companion metadata yObj, and
   any policy companions (a license note, a process report) land together in a single
   folder and a single anchor.
2. **The shard bucket sits DIRECTLY above the leaf.** A growing collection is date- or
   uuid-sharded, and the leaf's immediate parent must be the bucket:
   `/notes/2026-09-07/talk.pdf` passes, `/2026-09-07/notes/talk.pdf` is a violation the
   shape audit flags (`content.shard_audit`, run via `ops/book-shape.py` or the modelling
   audit). Nothing on the write path refuses it — audit before you anchor.
3. **Tag the leaf's ytype** (kilai's `file`/`stage` default to `/ytypes/document/`;
   `Databook.file_leaf` tags none unless you pass one — use the specific media type when
   one exists) and put the searchable facts in the companion yObj — the index projects
   record properties, never file contents.

Mechanically it is the same two doors as everything else: `Databook.file_leaf(path, data,
signer=…)` + `file_record(meta_yobj, …)` + one `anchor(...)`, or over kilai
`stage(path, data, ytype=…)` / `file(branch, path, data)` for whole trees
(`import-dir` on the CLI). Large transfers in gateway mode ride the index's **batch**
write authorization (one per-book verification, N signed PUTs straight into the
authoritative bucket), so a many-file upload pays the auth gate once instead of per object.

Two disciplines every serving app follows (scripts and batch jobs are exempt):

- **Writes**: never anchor on a request path — a chain round-trip takes seconds. Adopt the
  18-second group-commit **session-write pattern**
  ([app-session-write-pattern.md](app-session-write-pattern.md)): stage the record + ack
  immediately, a scheduled committer anchors each window as one batch.
  [apps/starter-fastapi](../apps/starter-fastapi/README.md) carries the reference
  implementation you copy and wire.
- **Reads**: resolve path→kuri through the deployment's **index**, never a tree walk
  ([mnem-application-pattern.md](mnem-application-pattern.md) — "reads via the master
  index").

## 6. The runtime key

On an archive that gives services a key of their own, a service deployed from a code book gets it by itself, as a setting only it is given, and saves with `book.save(name, data)`:
[application development guide §8.1](application-development-guide.md). The rest of this section is for a service whose
custodian wires the key by hand.

A deployed application never holds an operator's mnemonic. It holds its own
**runtime key** — a low-privilege sr25519 identity that is:

- **minted and scribe'd by the custodian** at app creation (a sudo/founding act), then
  **seated as the actant** on the app's databook — so the app can write exactly its own
  books and nothing else;
- **injected at deploy time** as the `MNEM_RUNTIME_MNEMONIC` secret (Secret Manager /
  deploy env — never baked into the image, never committed);
- **the signer of every commit** the app anchors, and of its R3 gateway/index
  authorizations. The app's end users have **no chain seat**: the runtime signature
  attests "these writes passed my gates", and per-user attribution lives inside the
  records themselves.

In code, the runtime key is simply the `signer=` you pass to `build_stacks`, `file_record`,
`anchor`, and `push`:

```python
from substrateinterface import Keypair
runtime_kp = Keypair.create_from_mnemonic(os.environ["MNEM_RUNTIME_MNEMONIC"], ss58_format=42)
```

How you get one — and everything else a new operator or app is provisioned with — is the
[application development guide](application-development-guide.md).

## 7. Conflicts and pull requests

A push onto a moved origin **merges** (3-way, never rebase, never a force-flip). When the
merge conflicts, `on_conflict="defer"` (the default) leaves the origin untouched and writes
a `vcs_merge_state` on your fork; wire a `pr_filer` (or pass `--pr-book/--pr-channel` to
the CLI) and the conflicted push instead files a **`pull_request`** into the deployment's
request book — a numbered, always-human-gated queue the book's maintainer reviews and
merges. The PR protocol is [kilai-pr-design.md](kilai-pr-design.md).

One rule of custody: **never fork a codebook to work on it** — clone a throwaway worktree
of the one origin book and push back. A second long-lived copy is a second source of
record.
