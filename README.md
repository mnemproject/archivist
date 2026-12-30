# mnem-archivist

> **Experimental software (version 0.x).** New versions can include breaking changes. We work hard to prevent them,
> but the risk is real and it is yours. Your data's structure is versioned: every record is a yObj of a versioned
> yType, so what an older version wrote stays readable by newer ones.
>
> Version: `python3 ops/version.py`. Updates: `python3 ops/update.py` (check), then `--apply --yes`. Agents: see
> [`AGENTS.md`](AGENTS.md).

The **chain-first content-archiving system** for mnem / Metarium — a complete, self-contained
operator suite. One repo carries everything an operator needs to stand up, run, preserve, and
(deliberately) decommission **named, permanent archiving deployments**: the Python services, the
vendored Rust media server, the full skill suite that operates it all, and the design docs of record.

**The model** (full version: [`docs/architecture.md`](docs/architecture.md)): a Metarium Substrate
solochain is the *only* shared component — a coordinator holding a **public skeleton** of pointers
(kuris, the actant/listener ACL, node info, the commit lock) and nothing semantic. Everything with
meaning is **sealed, content-addressed yObjs** (a kuri = the blake3 digest of the bytes), organized
as a Merkle folder tree whose root — the **`root_kuri`** — is anchored on a channel. So every replica
is self-verifying, a whole book is verifiable by one hash, indexes are rebuildable caches, and reads
by non-listeners reveal existence, not content.

## Your own archive in Google Cloud

This is the way to start. A page on your computer sets up a whole archive in a Google Cloud project of your own: the chain,
the storage and media, the way in for people, the relay, and the custodian console. It shows what each part does, what is
installed, what it costs, and when an update is ready.

```bash
ops/setup.sh                       # one venv per service (it picks Python 3.11 to 3.14)
arann/arann ui                     # opens the page: http://127.0.0.1:8000
```

An AI such as Claude Code can take you through it: open this folder in it and say "set up my own archive". You keep the
recovery words, the sign-ins and every yes to spending. Expect about US$90 a month at Google for a small archive; the page
shows the estimate for yours before anything is made. The setup ends with the [Reading Room](https://get.mnem.com/reading-room/) on your
computer and your first file in your archive.

**Not tried on a real archive yet** (each is covered by tests, so go carefully the first time, with a fresh backup):

- upgrading a running chain;
- pausing and resuming the whole archive;
- auto-pause, which lets the chain node sleep while nobody uses the archive;
- copying the archive to a hard drive from the page;
- updating a service you deployed yourself, or putting back its earlier version.

A service you deploy cannot save into a book by itself yet; that comes in a later release. Azure and AWS are not supported yet.

## Run your own mnem on your own computer

Your own archive on your own computer: a Metarium chain made from your 24 words, the sealed archive, the
index, the media gateway and the custodian's pipeline, with the cloud pieces emulated locally. No account
and no cloud. **[`arann/README.md`](arann/README.md)** is the first run; an AI IDE such as Claude Code can
follow it as written.

```bash
ops/setup.sh                       # one venv per service (it picks Python 3.11 to 3.14)
arann/arann init home
arann/arann doctor home            # what is missing on this machine, and how to fix it
arann/arann fetch home             # the pinned emulators, checksum-verified
# build the Metarium node and the media server once, then: arann/arann adopt home <tool> <path>
arann/arann begin home             # your 24 words, the chain, the services, the founding
```

Then open it in the Reading Room with **Add from vault**. The first timed run on a real Mac (A9,
2026-12-03) came to about 45 minutes of work once the fixes it found were in (#1122, #1125), 28 of them
compiling the node, which signed release binaries (M1) will remove.

## What's in the box

| layer | where | what |
|---|---|---|
| **Skills** (the operator control plane) | [`skills/`](skills/README.md) | 16 Claude Code skills: the master operator, day-to-day filing, projects, preservation/accession, governance request loops, decommission/restore, the bundled Metarium chain skills, and the yettagam schema skills |
| **Services** (Python, one `.venv` each) | `services/` | the archiving stack — see the table below |
| **Media server** (Rust, `:8066`) | [`vendor/mnem-media-server/`](vendor/README.md) | vendored source snapshot of the content gateway (canonical repo: [mnem-media-server](https://github.com/mnemproject/mnem-media-server)) |
| **Ops tooling** | `ops/` | setup, skill install, the green gate (`test-all.sh`), live devnet evals, deploy + node provisioning scripts |
| **Docs of record** | `docs/` | [`architecture.md`](docs/architecture.md) → code map in [`REALIZATION.md`](docs/REALIZATION.md); build history in [`build-log.md`](docs/build-log.md); lifecycle designs (deployment, preservation, content) |
| **Cross-service tests** | `tests/` | end-to-end flows over a shared chain stub (enrollment, exchange, concurrency, commit chains, decommission) |

## Services

| service | role (architecture §) |
|---|---|
| `content/` | content-addressed store, sealing/keywrap, the folder **tree + `root_kuri` cascade**, push replication, Merkle resolution proofs, per-request fetch auth (§4) |
| `mnembook/` | the chain client — a mnembook *is* a metarium channel; arikuris, ACL, locks, the async write outbox (§3) |
| `index/` | the lookup-path index (path → kuri) + capability minting — a **rebuildable cache**, never the truth (§4) |
| `bootstrap/` | clean-slate stack setup, the chain follower loop, the catalog index, backup advisories (§8) |
| `coordinator/` | governance — delegated-admin grants, challenge + consent, hash-chained audit log (§6) |
| `principal-registry/` | addresses ↔ principals, control vs operational key roles, consent binding (§2/§6) |
| `peer-manager/` | light-client peer admission via reserved-peers over loopback RPC — holds no chain key (§5) |
| `physical/` | the physical layer as yObjs — machines, wallets, storage media, network policy; cloud-agnostic (§7) |

## Quickstart (new operator)

The suite is the *brains*; you bring your own forks of the infra it drives
(full instructions: [`skills/README.md`](skills/README.md)):

```bash
git clone <mnem-archivist> && cd mnem-archivist
ops/setup.sh              # per-service .venvs + deps
ops/install-skills.sh     # symlinks every skills/*/ into ~/.claude/skills/
ops/test-all.sh           # the green gate — exit 0 iff everything passes
# then invoke the master skill:  "set up an archive called <name>"
```

**Building an application on a deployment instead?** Start with the
[application development guide](docs/application-development-guide.md) (join → project →
books → deploy → runtime), the [kilai quickstart](docs/kilai-quickstart.md) (clone/edit/push,
databook, yTypes, the runtime key), and the runnable [examples/](examples/README.md).

## Verify everything

```bash
ops/test-all.sh
```

Runs every service's suite in its own `.venv`, the cross-service `tests/`, and the **skill-hygiene
gate** (`ops/check-skill-names.sh` — the bundled skills are transferable templates and must leak no
real deployment names, hashes, or IPs). Currently **ALL GREEN — 1023 tests** across bootstrap,
content, coordinator, index, mnembook, peer-manager, physical, principal-registry, and `tests/`
(`tests/` needs its own `.venv` — `ops/setup.sh` provisions it too — or `test-all.sh` SKIPs it, silently).

**Update (D5):** that SKIP-if-no-`.venv` was silent long enough that `tests/` drifted out of sync
with the services it exercises for weeks with nobody the wiser (two stale test calls broke by #377's
project-scoping requirement on `create_book`, one by #356's channel_config redaction, one mock by
#377's `post_packet(project_uuid=...)` — all fixed). `.github/workflows/root-tests.yml` now runs
`tests/` (with its optional deps installed) on every push/PR, so it can't go quiet again — the defect
is tracked as D5 in mnem-cloud's `docs/outstanding-defects-and-investigations.md`.

## How this is built

A test-driven build loop: **one small slice → write tests → implement → green → (if it touches
infra) live-test against a real devnet on GCP → commit → next.** Slices are tracked in
[`docs/build-log.md`](docs/build-log.md); each architecture section maps to its code in
[`docs/REALIZATION.md`](docs/REALIZATION.md). Chain changes (★) are always **attended** — drafted +
client-side in the loop, applied only with the operator (chain skills + build VM + sudo `setCode`).
Live-test VMs are provisioned for the eval and **always torn down after**.

## Status

Live-validated end to end (2026-07-01, [`ops/founding-eval.py`](ops/founding-eval.py) +
[`ops/live-e2e-eval.py`](ops/live-e2e-eval.py)): **two-level federation on a real chain** — founding
(channels 1–4 + seats; since NS6 a chain with namespaces founds 1–6, with `/system` and `/directory`), a validator joining over the request book and **authoring blocks with its own
keys from a separate GCP project**, an agent creating a book + writing + anchoring over its grant, and
a content-aware **decommission → restore** in which the sealed bytes survive. Runtime upgrades
(bookUUID binding, membership double-map) are live on the reference chain. Readiness verdict:
**fully ready**.

## Licence

The archivist is source-available. It is not open source. Copyright 2026 Portkey Technologies Pte Ltd. You may use
it under the **[PolyForm Noncommercial License 1.0.0](LICENSE)**, for noncommercial purposes. These include
personal use for research, experiment and testing for the benefit of public knowledge, personal study, private
entertainment and hobby projects, without any anticipated commercial application; and use by charitable,
educational, public research, public safety or health, environmental protection and government organizations.
You may change it and share copies, as long as every copy carries the licence terms and the Required Notice in
[`NOTICE`](NOTICE).

Any use that the licence does not permit, such as commercial use, needs a separate commercial licence from Portkey
Technologies Pte Ltd. To ask for one, write to info@mnem.com.

This section is a summary; the licence text governs. It covers the whole download, including
`vendor/mnem-media-server/`. Only the third-party files under `third_party/` keep their own licences
(`third_party/**/LICENSE*`); [`NOTICE`](NOTICE) says more.
