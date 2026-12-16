# principal-registry

The principal registry (App layer, arch §2/§6): maps substrate **addresses ↔ principals** and tags
each key **control** (access-bearing) or **operational** (acts, but can't expand the principal).

Two §6 invariants:
- **uniqueness index** — an address belongs to ≤1 active principal (one authority).
- **consent binding** (`authorizes_grant(control_key, target)`) — a principal-level grant for the
  principal owning `target` is authorized only by a **control** key of that same principal. This is the
  registry half of "key-control ≠ principal-consent": the coordinator verifies the control-key
  *signature*, the registry confirms the signer is a control key of the target's principal.

## Build status (TDD slices)
- ✅ **P1** — `PrincipalRegistry`: register/add-key with the uniqueness index, `principal_of`,
  `is_control_key`, `control_keys`, `authorizes_grant`, `revoke` (frees addresses), JSON round-trip.
  Stdlib only. `pytest`: 9 passing.
- ✅ **P3** — wired into the coordinator: `authorizes_grant` now backs the coordinator's
  `ConsentAuthorizer`, so principal-consent = control-key signature AND a control key of the target's
  principal. A cross-service integration test (in `services/coordinator/tests/`) runs the **real**
  registry through the coordinator and rejects a control key of a different principal. coordinator: 57 passing.
- ✅ **P2** — FastAPI registry API (`api.create_app`): `POST /principals`, `POST /principals/{pid}/keys`,
  `GET /principals/{pid}/control-keys`, `POST /principals/{pid}/revoke`, `GET /addresses/{address}`,
  `GET /authorizes?control_key=&target=`, `GET /healthz`. Uniqueness conflicts → 409. `pytest`: 18 passing.
- ⏭ P4 — live-verify the registry-backed consent binding on a devnet (grant path is already G8-validated).

## Develop
```bash
python3 -m venv .venv && ./.venv/bin/pip install pytest
./.venv/bin/python -m pytest -q
```
