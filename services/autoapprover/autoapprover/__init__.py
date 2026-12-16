"""mnem-autoapprover — the custodian request-loop auto-approver as a LOCAL service.

Runs on the custodian's own machine and signs with the custodian's REAL configurator/custodian key
(the SAME custody as the interactive request loop — the key is already on this box; NOT a dedicated
sub-governor key). It runs the request-loop cycle on an HTTP trigger (the local chain-watcher's ch4
hook). Per tick it drains the ingest spool, reads pending ch4 requests after a persisted cursor, runs
the PURE decision (`decision.py`, reusing `physical.policy.match_policy` — the operator's active
`decision_policy` allow-rules ARE the allowlist), then executes / routes / advances each request and
appends to a session log.

INVARIANTS (documented loudly in README + enforced in code):
  - The SEAL step is NEVER automated. A book grant does the on-chain grant then AUTO-DELIVERS the
    content key to the requester's VERIFIED principal (`content.keydelivery`) -> `done`; if delivery
    defers it registers the key-custody pointer + sets status to `in_progress` + files a `seal_task`
    into `seal-queue/` for a human to complete via `ops/seal-content-key.py`. Only `grant_balance` and
    an auto-delivered grant reach `done` autonomously.
  - Non-delegable kinds (`revoke_address`, `add_validator`, `decommission`) always ROUTE, never AUTO.
  - `configured_by_service` routes a grant that targets a book this custodian did NOT create (pallet:
    `channel.configurator == signer`); the custodian can grant on all the books it configured.
  - Key material is never hardcoded, returned over HTTP, or logged; it is loaded locally from env.
"""
from __future__ import annotations

from .decision import Decision, Outcome, decide
from .processor import CycleReport, RequestProcessor

__all__ = ["Decision", "Outcome", "decide", "CycleReport", "RequestProcessor"]
