# peer-manager

Light-client peer admission for the Metarium gateway (access layer, arch §5).

The peer-manager decides which libp2p peers may join the gateway's **reserved-peer**
allow-list, and enforces it by editing the node's reserved list over **loopback RPC**
(`setReservedPeers` on boot; `addReservedPeer`/`removeReservedPeer` live). It never holds a
chain key — a compromise admits revocable reconnaissance peers, never writes or content.

**Admission decision** (`peer_manager/admission.py`):
| Requester address | Decision | Basis |
|---|---|---|
| ∈ on-chain `ScribeSetMap` | auto-approve | `scribe` |
| not a scribe | queue for human approval | `newcomer` |
| first contact | out-of-band peer-id handshake, operator-granted | `oob` |

**Allow-list** (`peer_manager/allowlist.py`): the idempotent set of admitted peers (keyed on
PeerId) that is replayed to the node.

## Build status (TDD slices)
- ✅ **A1** — admission decision + reserved-peer store (pure logic).
- ✅ **A2** — `PeerManager` orchestration: decide → enforce (loopback RPC `add/remove`), human-approval
  queue (`approve_pending`), out-of-band grant (`grant_oob`), `revoke`, and boot `replay`
  (`setReservedPeers`). RPC is a `Protocol`, so this is fully unit-tested with a fake. **`pytest`: 21 passing.**
- ✅ **A3** — loopback JSON-RPC client (`node_rpc.LoopbackRpc`): `system_addReservedPeer`(full
  multiaddr) / `system_removeReservedPeer`(PeerId) / `system_reservedPeers`(). Dependency-free
  (stdlib urllib), injectable transport, unit-tested with a fake. **`pytest`: 27 passing.**
- ✅ **A4** — wired `LoopbackRpc` into the manager: multiaddr-aware grants (`add` takes a full
  multiaddr, `remove` takes the PeerId), additive `replay()`, multiaddr carried through the pending
  queue. An integration test proves the real client backs the manager. **`pytest`: 28 passing.**
- ✅ **A5** — `ChainScribeOracle.is_scribe(address)` queries `Metarium.ScribeSetMap` (bool ValueQuery,
  absent → false). Duck-typed over the `substrate-interface` client, so unit tests use a fake — no
  lib, no node; `connect()` builds a live client lazily (`pip install '.[live]'`). **`pytest`: 33 passing.**
- ✅ **A6** — challenge-response (`ChallengeStore`): `issue()` a single-use, expiring nonce bound to
  (peer_id, address); `verify()` checks the signature (duck-typed `SignatureVerifier`; live via
  substrate-interface `Keypair`, offline crypto) + consumes it (anti-replay). Injected nonce/clock →
  deterministic tests. **`pytest`: 42 passing.**
- ✅ **A7** — FastAPI request API (`api.create_app`): `POST /challenge`, `POST /request`
  (challenge+signature gated → decide), `GET /pending`, `POST /pending/{id}/approve`, `POST /oob`,
  `POST /revoke/{id}`, `GET /reserved`, `POST /replay`, `GET /healthz`. `live_app()` wires the real
  oracle + RPC + verifier; serve with `uvicorn --factory peer_manager.api:live_app`. **`pytest`: 50 passing.**

**Peer-manager core complete (A1–A7) + live-validated (A3/A5/end-to-end on a devnet).**
- ✅ **A8** — allow-list persistence: `ReservedPeerStore.to_json/from_json` (JSON snapshot/restore);
  on restart, restore the store and `replay()` re-pushes it to the node.
- ✅ **A9** — human-queue persistence: `PeerManager.pending_to_json/restore_pending`; a restored
  newcomer can still be approved (and is then enforced with its multiaddr).
- ✅ **A10** — intake rate-limiting (`ratelimit.RateLimiter`, per-key token bucket, clock-injected),
  wired into `POST /request` → **429** when a peer exceeds its slot rate (§5 intake slot-limiting).
  `pytest`: 64 passing.

Remaining hardening (backlog): the live `--reserved-only` gateway node wiring (operator/live).

## Develop
```bash
python3 -m venv .venv && ./.venv/bin/pip install pytest
./.venv/bin/python -m pytest -q
```
