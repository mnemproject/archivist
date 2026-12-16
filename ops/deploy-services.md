# Service deployment runbook

How to deploy the three net-new Access/Governance services (peer-manager, coordinator, principal-registry)
onto the fleet. **This is the operator's playbook** — deployment touches live infra + keys, so the unattended
loop does not run it. All services are FastAPI apps served via a `live_app` factory.

> **Content node (index + media) on a cloud VM is a separate, scripted path:** `ops/provision-content-node.sh`
> (+ `content-node-setup.sh` on the VM) ships the `mnem-*` source + replicated content, builds the operator
> venv, and installs systemd units for the index (`INDEX_*` env) + media server (`MS_*` env) — then
> `public-tls.sh UPSTREAM=127.0.0.1:<media-port> VHOST=mnem-media` fronts the public media surface. Use that
> for the content/index/media trio; the per-service runbook below is for the Access/Governance services.

## Placement & trust (arch §5/§6)

| Service | Runs on | Holds | RPC/exposure |
|---|---|---|---|
| peer-manager | **co-located on the gateway node** | no chain key (edits the node's reserved list) | calls the node's **loopback** RPC; its own API behind the perimeter |
| coordinator | its **own** machine (separate from the gateway + from each other scope) | the `ScribeAdmin` **and/or** `CustodianAdmin` key — **operator share off-cloud (multisig)** for high-privilege scopes (§6) | talks to a node over WS (loopback or reserved peering); API behind the perimeter |
| principal-registry | coordinator-adjacent (or its own) | no chain key | API behind the perimeter |

Key discipline (§6): **separate keys on separate machines per scope**; for high-privilege grants the
coordinator key is a **multisig share with the operator's share off-cloud**, so a compromised server
can't sign alone. The manual human-signed path stays first-class — the coordinator automates the key,
never replaces the manual route.

## Per-service install (each on its target machine)
```bash
git clone <mnemproject/mnem-archivist> && cd mnem-archivist/services/<svc>
python3 -m venv .venv
./.venv/bin/pip install -e ../mnembook                # SIBLING (see below) — required by peer-manager + coordinator
./.venv/bin/pip install -e '.[live]' -e '.[api]'   # substrate-interface (live) + fastapi/uvicorn (api)
```

**Sibling packages are installed by PATH, never declared as a dependency** — the archivist-wide convention
(spelled out in `services/autoapprover/pyproject.toml`; the containerized services do the same thing with
`COPY <sibling> /app/<sibling>` + `pip install`). peer-manager and coordinator now need exactly one:
`mnembook`, because their `connect()` dials the chain through `mnembook.client.dial_substrate` (the
stale-socket armor) instead of a bare `SubstrateInterface`. It is dependency-free, so the extra install line
is all it takes; skip it and `live_app` dies at first connect with `ModuleNotFoundError: mnembook`.

## Serve (systemd unit template)
```ini
# /etc/systemd/system/mnem-<svc>.service
[Service]
User=mnem
WorkingDirectory=/opt/mnem-archivist/services/<svc>
# bind to LOOPBACK only; a TLS terminator / the perimeter fronts external access
ExecStart=/opt/mnem-archivist/services/<svc>/.venv/bin/uvicorn --factory \
  <pkg>.api:live_app --host 127.0.0.1 --port 87xx
Environment=MNEM_WS_URL=ws://127.0.0.1:9944
Restart=on-failure
[Install]
WantedBy=multi-user.target
```
Factories: `peer_manager.api:live_app` (gateway loopback RPC), `coordinator.api:live_app`
(pass the admin SURIs via a secret manager, never plaintext), `principal_registry.api:live_app`.
The coordinator/peer-manager `live_app(...)` take `ws_url`/`http_url` (+ the coordinator the admin
SURIs) — wire them from the host's secret store, not the unit file.

## On-chain prerequisites (operator, once)
- Set the delegated admins so the coordinator key can grant directly (chain slices 1–2):
  `sudo.sudo(metarium.set_scribe_admin(Some(<coordinator scribe key>)))` and likewise
  `set_custodian_admin`. (The live delegated-admin grant path is devnet-validated — see PROGRESS G8.)
- Genesis `sudo.key` = the k-of-n multisig (chain slice 4/5).

## Perimeter (Gate 1, §5)
- Every service API is **loopback/perimeter-only** — never `--rpc-external`, no public bind.
- Capture each machine's firewall as a `network_policy` yObj; run the `physical/reconcile.py` two-gate
  check (Gate-1 firewall vs Gate-2 `ScribeSetMap`) once the live `granted`/`reachable` feeds are wired.

## Persistence
peer-manager (`ReservedPeerStore.to_json/from_json`) and coordinator (`pending_to_json/restore_pending`
+ `GrantLog.to_jsonl`) snapshot to disk; on boot, restore and `replay()` re-pushes the reserved set.
Point each at a persistent path and snapshot on change.

## Verify after deploy
- `GET /healthz` on each service.
- peer-manager: a scribe `POST /request` → `auto_approve` and the node's `system_reservedPeers` reflects it.
- coordinator: a referred+consented `POST /request` → grant → `ScribeSetMap` changes (mirror the G8 live test).
