# Light-client gateway — gated smoldot access, no public RPC

**Design target** (verified feasible against the node/runtime; **no node fork required**). This is the
access model the architecture moves to: **no public RPC** — clients reach the chain only through a
**Substrate light client (smoldot/substrate-connect)** that peers over libp2p and verifies state
trustlessly (GRANDPA finality + Merkle proofs), connecting only to **gateway** full nodes that admit an
allow-list of **reserved peer IDs**. Full design rationale: `docs/chain-first-archiving-architecture.md` §5.

> If your chain currently still exposes a public RPC (`<your-rpc-host>`); migrating it to this
> gated-gateway model is a separate op. This runbook is the build-ready target.

## Why it works here (verified)
- **Chain side:** AURA + GRANDPA is smoldot-supported; the runtime implements `GrandpaApi`, emits
  GRANDPA justifications (`GRANDPA_JUSTIFICATION_PERIOD = 512`), and the service serves the warp-sync
  proof provider + `/sync/warp` (`node/src/service.rs`). Custom pallets (metarium/nfts/validator-set)
  are invisible to smoldot. Session-managed validator rotation is followable — each `addValidator`/
  `removeValidator` emits a GRANDPA set-change justification the client verifies via warp sync.
- **Peering side:** `--reserved-only` gates the notification set at `on_incoming_connection`, keyed on
  **PeerId**; a light client is an ordinary libp2p peer subject to that gate; the light/sync/state
  request-response handlers then serve any connected (i.e. reserved) peer. Grants apply **live, no
  restart**, via localhost RPC.

## Per-role node flags
```bash
# Validator — isolated, never serves clients
--validator --reserved-only --reserved-nodes <other-validators…> <archive> \
  --public-addr /ip4/<vpc-ip>/tcp/30333 --no-mdns
  # RPC: default localhost only — do NOT pass --rpc-external

# Archive — isolated, internal
--blocks-pruning archive --state-pruning archive \
  --reserved-only --reserved-nodes <validators…> <gateway> --no-mdns
  # RPC: localhost only

# Gateway — serves granted light clients (replaces the public RPC node)
--reserved-only --reserved-nodes <validator/archive upstreams…> \
  --listen-addr /ip4/0.0.0.0/tcp/30334/ws \
  --public-addr /dns/gateway.example/tcp/443/wss \
  --rpc-methods=auto --name gateway-1 --no-mdns
  # TLS/WSS (443 → /ws) terminated in front of the /ws listener.
  # RPC stays localhost — do NOT pass --rpc-external. The peer-manager runs ON this box.
```
The gateway's reserved set holds **both** its upstreams (validators/archive) and granted client PeerIds.
Keep validators' reserved sets static; only the gateway runs the dynamic peer-manager.

## Live peer-grant (localhost RPC, no restart)
```
system_addReservedPeer("/dns/<clientaddr>/tcp/443/wss/p2p/<clientPeerId>")   # grant
system_removeReservedPeer("<clientPeerId>")                                   # revoke (keys on PeerId)
system_setReservedPeers([ …full /p2p/ multiaddr list… ])                      # converge on boot/reconcile
```
- These are **unsafe** methods, allowed over **loopback** under `--rpc-methods=auto` (default-localhost
  binding ⇒ loopback+Auto ⇒ unsafe-allowed). **Co-locate the peer-manager on the gateway** so the source
  stays loopback. **Do NOT set `--rpc-methods=safe`** (it blocks `addReservedPeer` even on loopback).
- **No file-reload** of reserved peers — `--reserved-nodes` is read once at startup; treat any on-disk
  allow-list as source-of-truth the peer-manager *replays* via `setReservedPeers` on boot.
- **Auto-grant-if-scribe lives in the peer-manager** (no on-chain hook): it reads chain state (is the
  address an on-chain scribe?) → if yes, `addReservedPeer`; else human approval → same call. See the
  `metarium-chain-operator` coordinator/peer-manager notes.

## Client chain spec (smoldot)
- **Raw** spec via `export-chain-spec --raw` (NOT a preset/patch spec — smoldot can't run `GenesisBuilder`;
  `build-spec` is deprecated, removal slated 2026-01-04).
- **`bootNodes`** hand-edited to the gateway's `/dns/…/tcp/443/wss/p2p/<gatewayPeerId>` (the emitted spec
  ships empty bootNodes; browsers can only dial **WSS**).
- **No `relayChain`/`para_id`** — solochain; `addChain({ chainSpec })` needs no `potentialRelayChains`.
- **Optional `lightSyncState` checkpoint** via `sync_state_genSyncSpec` on a gateway (internal) for
  near-instant first sync — optional today (young chain), add as the chain ages.
- Ship the spec **embedded in the client app/extension** — nothing is published.

## Non-browser / archivist consumers (Python `substrate-interface`)

The trustless smoldot path above is for **libp2p light-client peers** (browser/JS via `substrate-connect`,
or a CLI smoldot). The **Python archivist** (the mnembook client uses `substrate-interface`) speaks
**JSON-RPC**, not embedded smoldot — so it does NOT change its code to "use a light client"; it just points
its **chain RPC URL** at an endpoint. Two clean options, both keeping the *operator-side* light:
- **Local light/full node exposing localhost RPC** — the operator runs a node that syncs from the cloud
  full node (reverse-dial bootnode) and exposes `127.0.0.1:9944`; the archivist services point there
  (`MNEM_RPC=ws://127.0.0.1:9944`). The services are unchanged — only the URL. This is the pragmatic
  "operator has a node, cloud is the authority/full node" topology (cloud-primary): the local node is a
  **non-authority** follower, so it never affects GRANDPA finality.
- **A gateway that fronts JSON-RPC** — if you expose a gated RPC on the gateway (separate from the localhost
  peer-manager RPC), the archivist points `MNEM_RPC` at its WSS. (The default gateway keeps RPC localhost;
  exposing JSON-RPC is an explicit, separately-gated op.)
The point: **the index/media/content/mnembook services are not rewritten** to go light — the chain access is
a config endpoint, and "operator light client + cloud full node" is achieved at the node/topology layer.

## Gotchas
- **WSS mandatory for browser clients** (TLS WebSocket only — no raw TCP/quic). Non-browser smoldot
  (Node/CLI) can use plain `/ws`.
- **Out-of-band first contact is MANDATORY** — a non-reserved PeerId is rejected at the connection layer;
  there is no in-band "request access". Grant the PeerId *before* first sync (out-of-band hand-off, which
  also carries the genesis fingerprint as the trust anchor). If you run an **intake** path that accepts
  non-reserved connections, it's the one soft spot — keep it tightly slot/rate-limited.
- `--reserved-only` disables Kademlia; still pass `--no-mdns` on all roles in a private VPC.
- Aside (consciously chosen): `KeyOwnerProof = Void` / `MaxSetIdSessionEntries = 0` ⇒ GRANDPA
  equivocation slashing is off; harmless to light clients (warp sync doesn't depend on it).

## Build checklist
1. Build the node from the vendored polkadot-sdk (no patches).
2. Generate keys + raw genesis: `export-chain-spec --raw > chainspec.raw.json`.
3. Stand up validators + archive with the isolated flag sets (mutual `--reserved-nodes`, localhost RPC, `--no-mdns`).
4. Stand up the gateway: WS listener behind 443→/ws TLS, `--public-addr …/wss`, `--reserved-only` with upstreams, `--rpc-methods=auto`, RPC localhost.
5. Capture the gateway PeerId + public WSS multiaddr; optionally generate a `lightSyncState`.
6. Assemble the client chain spec: raw spec + `bootNodes`=gateway `/wss/p2p/<peerid>` + no relayChain (+ optional `lightSyncState`); embed in the client.
7. Deploy the peer-manager on the gateway box (talks to 127.0.0.1 RPC): wire auto-grant (chain-scribe check → `addReservedPeer`) + human-approve; replay the allow-list via `setReservedPeers` on boot.
8. Admit the first peer **out-of-band**: obtain the client PeerId → `system_addReservedPeer(...)` on localhost.
9. Client connects: smoldot `addChain({ chainSpec })` → dials gateway over WSS → reserved ⇒ joins GRANDPA notification set + light/sync/state → warp-syncs → verifies finality + reads state by Merkle proof.
10. Verify the trustless path: client finalizes blocks + answers a state query by Merkle proof **while the gateway's RPC is unreachable externally**.

**Repo evidence:** `templates/solochain/runtime/src/apis.rs` (GrandpaApi/AuraApi), `runtime/src/configs/mod.rs` (grandpa/session/validator-set), `node/src/service.rs` (justifications + warp-proof provider), `node/src/cli.rs` (`export-chain-spec`); `substrate/client/network/src/protocol_controller.rs` (reject keyed on PeerId), `substrate/client/rpc/src/system/mod.rs` (addReservedPeer).
