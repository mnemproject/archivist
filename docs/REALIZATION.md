# Architecture → code realization map

How each section of the chain-first archiving architecture (`docs/architecture.md`) is realized in this repo
(and the chain repo). Status: ✅ built+tested · 🔬 live-validated on a devnet · 📤 operator-gated · ↗ lives elsewhere.

| § | Architecture topic | Realized in | Status |
|---|---|---|---|
| 1 | Principles (light-client verification, content-addressing, encryption = read boundary, cloud-agnostic, two gates) | cross-cutting — see §5/§6/§7 rows; cloud-agnostic shape = `provider`/`provider_ref` in `services/physical` schemas | ✅ |
| 2 | Identity & the principal (substrate keys; principal = app-layer yObj; control vs operational keys) | `services/principal-registry/` (`registry.py`: address↔principal, `KeyRole`, uniqueness index) | ✅ |
| 3 | Channels = books (metarium channels, actant/listener sets) | `mnemproject/mnemchain` metarium pallet (pre-existing) | ✅ on-chain |
| 4 | Content, serving & provenance (content-addressed store, **tree + `root_kuri` cascade**, kuri, serving) | `services/content/` (store/crypto/keywrap/archiver + **tree/cascade/navigate/treebook**, serving/qr) → `services/index` (lookup-path, control plane) + `mnem-media-server` (the gateway, separate Rust repo). **Design: [`docs/content-architecture.md`](content-architecture.md)** | ✅ tree built (T1–T4); index + media-server in progress |
| 5 | Access layer — light client + gated peering | `services/peer-manager/` (admission decision, `LoopbackRpc` reserved-peers, `ChainScribeOracle`, challenge-response, FastAPI API, persistence A8/A9, rate-limit A10); two-gate model → `services/physical/` `network_policy`+`network_observation`+`reconcile.py` | ✅ + 🔬 (A3/A5/e2e on devnet) |
| 6 | Governance & coordination (delegated admins, k-of-n sudo, key-control ≠ principal-consent, audit trail) | `services/coordinator/` (`decision` §6 gate, `chain` delegated-admin submit, `proof` challenge+consent, `orchestrator`, `audit` hash-chained log, API) + `services/principal-registry` (`authorizes_grant` consent binding); chain slices 1–2 (delegated `ScribeAdmin`/`CustodianAdmin`) + slice 4 (multisig `sudo.key`) | ✅ + 🔬 (G8 full-flow + delegated-admin grant on devnet) |
| 7 | Physical layer (machine/device/storage/firewall yObjs, custody locator, cloud-agnostic) | `services/physical/` (schemas: `machine`, `hardware_wallet`, `network_policy`, `network_observation`, `storage_location`, `cloud_object_store`; `locator.py` custody graph; `validate.py`) | ✅ (schema drafts) |
| 8 | Lifecycle (UNO bootstrap → scribe enrollment → custodian promotion) | demonstrated by `tests/test_e2e_enrollment.py` (newcomer → scribe → peer-admitted); chain genesis = multisig sudo (slice 4/5) | ✅ + 🔬 |
| 9 | Supporting actors (coordinators, peer-manager) | `services/coordinator/`, `services/peer-manager/` | ✅ |
| 10 | Threat model & fixes | key-control≠consent (`coordinator` + `registry`), challenge-sign (`proof`), referral gate (`verify`), intake rate-limit (A10), tamper-evident audit (`audit`), two-gate reconcile (`reconcile`), k-of-n sudo (chain slice 4), VM teardown protocol (loop) | ✅ |
| 11 | What exists vs net-new | net-new = everything in this repo; chain upgrades = [mnemchain#1](https://github.com/mnemproject/mnemchain/pull/1) | ✅ / 📤 (PR review) |
| 12 | Open forks (pending decisions) | tracked with the build (yType YIP publication, custody predicate namespace, live firewall reconciliation, gateway node wiring) | 📤 |
| 13 | Glossary | — | n/a |

## Verify
`ops/test-all.sh` → **333 tests green** (coordinator, peer-manager, physical, principal-registry, content [the tree model], index, mnembook, bootstrap, cross-service e2e).
Live-validated on a devnet (then VM torn down): chain extrinsics (Slice 5), peer-manager admission (A3/A5/e2e),
the coordinator delegated-admin grant + full challenge+consent→grant flow (G8).

## What's left (all operator-gated — see PROGRESS "For the operator's return")
- Merge [mnemchain#1](https://github.com/mnemproject/mnemchain/pull/1).
- Publish the physical/principal yTypes via YIPs (irreversible — operator's call).
- Live firewall↔chain reconciliation against the real fleet (reads production infra).
- The `--reserved-only` gateway node wiring. (The content/cascade/kuri pipeline is now built HERE — see §4 + `docs/content-architecture.md` — now built here, not pending elsewhere.)
