---
name: mnem-operator-recovery
expose: operator
description: >-
  The RECOVERY ROUTINE for executing a live/irreversible mnem operation after a context reset or memory
  loss — when the ephemeral how-to (addresses, book uuids, the exact push/anchor script) is gone and you
  must NOT improvise a chain write from fragments. Use this WHENEVER you are about to run a consequential
  mnem op (a code-book push/deploy, a chain anchor, a grant, a decommission, a key delivery) and you are
  unsure of the identity, addresses, tooling, or gates — or are resuming such work after a summary /
  compaction / new session. It rebuilds execution context from AUTHORITATIVE sources (the principal-book
  whoami, the index, the governing skill, the custodian) and VERIFIES each fact rather than guessing, then
  re-codifies what it rediscovers so the next erasure doesn't repeat the archaeology. It never itself
  anchors/grants/deploys — it routes the actual op to its own skill (mnem-kilai / mnem-archivist-operator /
  mnem-request-loop / mnem-correspondence).
---

# mnem-operator-recovery — rebuild execution context, don't improvise it

**When it triggers:** you're about to execute a live, hard-to-reverse mnem operation and the exact recipe
isn't in front of you — a fresh session, a post-compaction resume, a "just push X / deploy Y" ask whose
tooling lived in a scratchpad that's now gone. The failure mode this prevents: reconstructing a chain write
from keyring files + `grep` and firing it at a live book (wrong-uuid, stale-base clobber, stuck commit-lock,
half-landed anchor, duplicate books — all documented incidents in this repo).

**The one rule:** an irreversible op executed from *reconstructed fragments* is a guess. Replace every guess
with a VERIFIED fact from an authoritative source before you act — and if you can't, ASK the custodian.

## The routine

1. **STOP at the first guess.** The moment you're inferring an address / uuid / command rather than reading
   it from a source of truth, halt the execution path. Discovery first, action second.
2. **IDENTITY from an authoritative source.** Establish who you are and what you own from a source of
   truth, not from scattered keyfiles — and that source is the **typed `/whoami.yobj` in your principal
   book** (yettagam `whoami` 2.0.0; **SEALED** — read it with your OWN principal-book key, which rides Packet
   2's keyring; not public). Read it FIRST: it carries your
   address + enc public, your principal book, your **custodian's address + request_book + request_channel +
   the index_url that serves it** (the correspondence config, whose loss strands you), and the deployment
   endpoints, and the `app_id`s you hold roles on (from an app_id you re-ask the custodian
   for its books — that map is a local cache, not identity).
   **Your WRITE/ANCHOR path is the RELAY, not the rpc** — this is the single most re-strandable fact after an
   erasure. `deployment.relay_url` (the keyless chain-relay) + your per-operator `relay_token` (bearer) is
   how you sign locally and anchor: `set_principal_channel`, file requests, push commits — all via the relay
   (`RelayMnembook` / `ops/register-join.py` / `ops/file-request-kilai.py`, which read `$MNEM_RELAY_TOKEN`).
   The `deployment.rpc` (`ws://10.x`) is INTERNAL — a colocated custodian's node, NOT reachable by you; a
   remote operator who reaches for it stalls. Reads go to `content_index` (keyless projection, node-
   independent). If you lost your `relay_token`, re-derive it from Packet 2 (the join-response) or ask the
   custodian to re-file your whoami (it carries the token) / re-mint — never route a write through the rpc.
   If the whoami is absent, that absence is itself
   a finding: record it and ask the custodian to `ops/seed-whoami.py` you — and do NOT fall back to guessing
   the request book from `join-response.json`, which has stranded operators (wrong book, looks like an auth
   wall). If your KEYS are what's lost: stop — operator addresses are dispensable by doctrine; request a
   ROTATION (`ops/rotate-operator.py` on the custodian side), never a recovery heroic.
3. **RESOLVE + VERIFY every address.** Turn names into uuids via the index/chain, then PROVE each — e.g. the
   index resolves a real book uuid (`GET /books/<uuid>/root_kuri`) while a channel-NUMBER path 404s, so a
   channel number is not an address. Never trust a uuid carried over from a summary; this project has
   mis-fired on stale uuids repeatedly. Cross-check against ≥2 independent sources (keyring + repo/test +
   the live index).
4. **READ THE GOVERNING SKILL BEFORE REVERSE-ENGINEERING.** The procedure is usually already written. Find
   the skill that owns the op (mnem-kilai for book pushes, mnem-archivist-operator for provisioning, the metarium
   skills for chains, …) and read its verbs + gotchas FIRST. Hard lesson: the mnem-kilai skill already documented
   the code-book push — including the "unborn main branch" that looked like a blocker — and reconstructing it
   from scratch was both wasted effort and risk.
5. **PRE-FLIGHT the op's own requirements.** Run the op-specific checklist that catches the
   succeeds-then-crashes class: e.g. a `Dockerfile COPY` that lists EVERY runtime module (a missing one =
   `ModuleNotFoundError` on boot), tests green, pinned wheels rebuilt from changed source. A clean anchor
   that ships broken bytes is not a success.
6. **NAME THE GATES — is a successful op even sufficient?** Separate "the write landed" from "the effect
   happened." Many ops have a downstream gate: an actant can push a code-book root, but the rebuilder IGNORES
   a root anchored by an off-list key (the trusted-publisher gate); a request is filed but a human must
   fulfil it; a key is delivered but must decrypt real content. Know what actually makes the op TAKE EFFECT
   before you value the write.
7. **LOST RECIPE → ASK THE CUSTODIAN.** If the sanctioned procedure genuinely didn't survive, file a
   `message` (mnem-correspondence) asking for it: the procedure, the permissions / publisher-trust, and where
   the identity should live so it's self-serve next time. Asking the authority is correct and cheap; guessing
   at a live op is neither.
8. **RE-CODIFY what you rediscovered.** Close the loop so the next erasure is cheap: write the verified
   identity to durable memory, and FOLD the procedure into the governing skill (a section or subskill). What
   was lost was exactly the knowledge that only ever lived in a scratchpad — put it where it survives.

## This skill is self-demonstrating

It was distilled from a live run of itself: a "push ch15" ask after a context reset where the push script
was gone. The routine produced — identity verified against the live index (and a channel-number address
disproven), the mnem-kilai skill re-read (answering most of it), a real `Dockerfile` bug caught (a runtime module
missing from `COPY`), the trusted-publisher deploy gate surfaced, a custodian `message` filed for the
sanctioned procedure + a whoami, and a durable identity note + a new `mnem-kilai:codebook` subskill written. Same
routine, every time.

## Boundaries

- The ACTUAL operations route to their own skills: book/code pushes → **mnem-kilai** (its `codebook` subskill for
  app deployables); provisioning (books, channels, ACLs, chains) → **mnem-archivist-operator** / the metarium
  skills; a push you can't land → **mnem-request-loop** (`pull_request`); talking to the custodian →
  **mnem-correspondence**.
- LOST INFRASTRUCTURE, not lost context (the cloud project, the vault, every machine gone; only the custodian's
  recovery words + the tap disks survive) is a different routine: **`mnem-restore` Mode C**, which opens every book
  key from the chain's K2 escrow. Its NOT BUILT steps are exactly where this skill's "stop at the first guess"
  applies.
- This skill owns only the *readiness / recovery discipline* that PRECEDES those. It reads, verifies, asks,
  and codifies — it never itself anchors, grants, deploys, or writes to a live book.
