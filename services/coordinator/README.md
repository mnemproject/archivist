# coordinator

Permissions coordinator for the governance layer (arch §6) — a server holding a delegated-admin
key (`ScribeAdmin` / `CustodianAdmin`, from chain slices 1–2). It receives an `AccessRequest` to
admit an address to the scribe or custodian set, verifies it, and either auto-grants (signs +
submits `force_add_node_to_scribe_set` / `force_add_node_to_custodian_set`), queues it for human
approval, or rejects.

**Two §6 separations the decision enforces:**
- **key-control ≠ principal-consent** — proving you hold *a* key for an address (challenge-sign)
  is necessary but not sufficient; a principal-level grant also needs a countersignature from one
  of the principal's **control** keys.
- **referral gate** — an unreferred newcomer is never auto-granted; it queues for a human.

| Verification | Outcome |
|---|---|
| key-control not proven | reject |
| no control-key countersignature | reject |
| already in set | reject |
| referral present + valid | auto-approve |
| referral present + invalid referrer | reject |
| no referral | needs human |

## Build status (TDD slices)
- ✅ **G1** — `decision.decide()`: the pure grant-decision core (key-control, principal-consent,
  membership, referral).
- ✅ **G2** — `chain.ChainGrantSubmitter`: signs + submits the grant via the delegated-admin key
  directly (no sudo). Correct per-call param names (`node` for scribe, `custodian` for custodian);
  duck-typed over substrate-interface, fake-tested; `connect()` builds a live submitter lazily.
  `pytest`: 14 passing.
- ✅ **G3** — chain-backed verifiers: `ChainSetOracle.is_in_set(target_set, addr)` (Scribe/Custodian
  SetMap, absent→false) + `ScribeReferralPolicy` (a referrer must themselves be a scribe). Duck-typed,
  fake-tested. `pytest`: 19 passing.
- ✅ **G4** — signature proofs (`proof.py`): `ChallengeStore` (single-use, expiring nonce → target
  key-control, anti-replay) + `verify_consent` over a deterministic `grant_message` (control-key
  consent, bound to target+set). Duck-typed `SignatureVerifier` (live via substrate-interface
  `Keypair`); injected nonce/clock. `pytest`: 28 passing.
- ✅ **G5** — `orchestrator.Coordinator`: wires verify (proofs + membership + referral) → `decide()` →
  grant, with the human-approval queue (`handle` / `approve_pending` / `reject_pending` / `pending`).
  All collaborators duck-typed; unit-tested with fakes (incl. the real `ChallengeStore`). `pytest`: 36 passing.
- ✅ **G6** — tamper-evident grant audit log (`audit.GrantLog`, §6 "record on the admin channel"):
  append-only, hash-chained (`verify_chain` detects edits/removals/reordering), JSONL-persisted, stdlib
  only. Wired into `Coordinator` (records every handled grant). `pytest`: 44 passing.
- ✅ **G7** — FastAPI request API (`api.create_app`): `POST /challenge`, `POST /request`
  (verify→decide→grant), `GET /pending`, `POST /pending/{target}/approve`+`/reject`, `GET /healthz`.
  `live_app()` wires the real coordinator (oracle + verifier + submitter + log). `pytest`: 52 passing.
- ✅ **G8** — **full-flow live verify PASS** (devnet on `mnem-build`, 2026-06-24): real `Keypair`
  signatures for challenge (key-control) + control-key consent → real Coordinator decides AUTO_APPROVE
  → submits via delegated `ScribeAdmin` → `ScribeSetMap[Dave]=True`, audit log recorded + chain verified.
  VM torn down. **The coordinator (G1–G8) is complete + live-validated end-to-end.**

## Develop
```bash
python3 -m venv .venv && ./.venv/bin/pip install pytest
./.venv/bin/python -m pytest -q
```
