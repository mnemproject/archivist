# Add a new address (key) to the chain — the standard workflow

Adding an address (a substrate sr25519 key) to a chain follows a fixed sequence. Skipping a step is the
usual cause of "it can't write" / "it has no balance" / "we lost track of whose key this is". Do them in
order. **Every step here is a SIGNED extrinsic — an operator decision (prime directive: never auto-sign).**
Dry-compose the whole batch first, present the exact calls + which key signs + the on-chain effect, get one
yes, then submit; a wrong param in a later call must not leave the earlier ones already on-chain.

## 0. Whose key is it? (this branches the last step)
- **OWN** — you hold the seed (you generated it, or it's a node/agent key you run). → it gets recorded in
  YOUR inventory (step 4a).
- **FOREIGN** — someone else controls the seed (a joining operator's address). → you grant it on-chain but
  **never** file it in your inventory (the `addresses/` folder is own-keys-only; filing a foreign key there
  falsely claims you control it). The on-chain grant IS the record. (See the archivist "Granting a SECOND
  operator".)

## 1. Add it to the scribe set — the known-node gate
A key may participate at all only once it's in the **scribe set**. This is Root origin → **sudo, off-cloud**:
```
sudo.sudo(metarium.forceAddNodeToScribeSet(<addr>))
```
- If it should **create its own channels** (books), also add it to the **custodian set**:
  `sudo.sudo(metarium.forceAddNodeToCustodianSet(<addr>))`.
- Verify: `metarium.isNodeInScribeSet(<addr>)` is true. Without this, every channel-actant add → `CallForbidden`.

## 2. Fund it to ≥ 1 MAI — via a TRANSFER, not a mint
A 0-balance account can't submit ANY extrinsic (every call costs a fee). Check, then top up to **1 MAI**:
```
free = system.account(<addr>).data.free                 # plancks; 1 MAI = 1e12
if free < 1 MAI:  balances.transferKeepAlive(<addr>, 1 MAI - free)   # signed by a FUNDED key
```
- **A transfer, not a mint.** `transfer_keep_alive` moves existing MAI (issuance unchanged). Do NOT use
  `balances.forceSetBalance` (that MINTS, inflating supply — reserve it for genesis).

## 3. Grant it on the channels it needs — the ACL
Per channel the address must read/write:
```
metarium.node_added_to_channel_actant_set(channel_id, <addr>)     # WRITE (actant)
metarium.node_added_to_channel_listener_set(channel_id, <addr>)   # READ  (listener)
```
- Actant requires channel membership even for a scribe — a channel doesn't auto-actant its creator/members.
- For READ of sealed content the listener grant is necessary but not sufficient: the holder also needs the
  content key (sealed to their X25519 enc_key) — that handoff is the archivist's job, not this workflow's.

## 4. Record it
**4a. OWN address → file it in YOUR inventory + insist on a seed backup.** Delegate to
**mnem-archivist-operator**: file an `addresses/` record (`build_address(<addr>, key_class=<control|operational>,
name=…)` — *control* = a key that authorizes/controls; *operational* = a worker/agent/node key) and
**anchor** it (so it's chain-durable, not local-only — Eval 4). Then **INSIST the operator BACKS UP THE
SEED** — surfaced persistently until done (the key-custody alert): a lost seed is an unrecoverable identity.
If the address also has off-box secrets (node key, GRANDPA/session keystore), back those up too and record
the custody pointers in `credentials/` (never the secret bytes).
**4b. FOREIGN address → nothing in your inventory.** The on-chain scribe/ACL grant is the authoritative
record; "who can access my book" is read from the channel's actant/listener sets, not duplicated locally.

## Checklist
1. Whose key — own vs foreign? 2. Scribe set (+ custodian if it creates channels). 3. Funded ≥ 1 MAI (a
transfer). 4. Actant/listener on each channel it needs. 5. Own → inventory `addresses/` + anchor + **seed
backup insisted**; foreign → on-chain only. All steps operator-approved, dry-composed as one batch.
