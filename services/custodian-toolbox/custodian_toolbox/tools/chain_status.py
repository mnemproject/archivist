"""ONE cheap read of the chain the custodian is actually on — and the three answers it can give.

The custodian console cannot dial the chain. A tenant's RPC is VPC-internal (`MNEM_RPC=ws://10.0.0.3:9944`)
and the session runs outside that VPC; the HAND is what reaches it. So "what block are we on" has to arrive
in a browser the same way every other privileged fact does: as a tool here, called over HTTP, rendered.

WHAT IT READS, AND WHY ONLY THIS MUCH. Six fixed JSON-RPC calls, O(1) in the size of the estate, no state
queries, no history, no subscription:

  * `chain_getHeader` and `chain_getFinalizedHead`+`chain_getHeader` — the BEST and the FINALIZED block. The
    gap between them is the single number that tells a custodian whether the chain is healthy: a best block
    that climbs while finalized stands still is a GRANDPA/validator problem that no other cheap read shows.
  * `system_chain` + `state_getRuntimeVersion` — which chain this node thinks it is, and which runtime is
    live. A spec version that moved is how a custodian notices a runtime upgrade landed.
  * `chain_getBlockHash(0)` — the GENESIS, checked against the genesis this tenant is configured for. See
    below; this is the one that gets its own field rather than being a row in a table.
  * `system_health` — peers / syncing, free from the same connection, and BEST-EFFORT: a node with the
    health RPC unexposed still answers everything above, and dropping the whole read over an optional
    extra would be its own dishonesty.

THE GENESIS CHECK IS NOT A FIELD, IT IS A VERDICT. A node that answers happily on the right address with the
WRONG genesis is not a degraded chain, it is a DIFFERENT chain — every channel id, every book uuid
(`uuid5(genesis, channel)`) and every ACL a custodian reasons about belongs to the other one. Rendered as one
more row of a status table that is a number nobody reads; carried as `genesis_mismatch` with a statement that
says so, it is the first thing on the page. The expected value is NOT held here and is not in this hand's env:
the tenant's `MNEM_CHAIN_GENESIS` is the SESSION's (`SeatConfig.genesis`), and the caller passes it as
`expect_genesis`. One author for the configured value, and a hand that is asked "does this match?" rather than
one that keeps its own copy of the answer to drift from. No `expect_genesis` ⇒ `genesis_matches` is None and
the statement says the check was not asked for — never a quiet True.

THREE STATES, AND NONE OF THEM IS A ZERO. `state` is `not_configured` / `unreachable` / `answered`, and the
whole point of the split is that a console must never render `0`, `—` or an empty page for the first two:
"block 0" reads as a chain at genesis and an empty page reads as fine. A tenant with no `MNEM_RPC` is a
DIFFERENT sentence from a tenant whose node is down — one is a deployment that was never wired, the other is
an outage — and both name the address that was tried (or the fact that there was none) so the operator knows
where to look. `statement` is the hand's own sentence for each, so the console renders one authored line
instead of assembling prose out of booleans.

AN UNREACHABLE NODE IS THIS TOOL'S ANSWER, NOT ITS FAILURE. Every other tool here treats a chain that will
not answer as an error, and rightly: a `grant` that cannot reach the chain granted nothing. This tool was
ASKED whether the chain is up, so "it is not" is the result, returned as a 200 with `reachable: false`. A 502
would put the fact an operator asked for behind a transport error that reads as the console being broken.

TESTABILITY: the body is pure over an injected `connect(rpc, timeout) -> reader` seam, where `reader` needs
only `rpc_request(method, params) -> {"result": ...}` — the surface `substrateinterface.SubstrateInterface`
already has, and the surface the estate's own probes already drive (`ops/infra-probe.py`,
`ops/operator-status.py`). No test dials anything; `live_chain_reader` is the only live wiring and is
lazy-imported, exactly like every other live seam in this package.
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Callable, Optional

from ..registry import tool

# The identity this reading stamps on every result. The console restates it and refuses an answer that does
# not carry it — a hand old enough to predate this tool 404s cleanly, but one that answers SOMETHING else
# would otherwise be rendered under these headings.
READING = "chain_status"

NOT_CONFIGURED = "not_configured"
UNREACHABLE = "unreachable"
ANSWERED = "answered"

# The whole read is six small JSON-RPC round-trips against a node on the tenant's own VPC. Ten seconds is
# generous for that and deliberately far under the session's 30s foreground-read budget
# (`toolbox_calls.READ_TIMEOUT_S`), so a node that is merely slow surfaces as THIS tool's own "timed out
# after 10s" sentence rather than as the proxy above it giving up with nothing to say.
CHAIN_READ_TIMEOUT_S = 10.0


def _int_from_hex(v: Any) -> Optional[int]:
    """A substrate header `number` is a hex string (`"0x1a2b"`) on some nodes and an int on others. Return an
    int for either and None for anything else — a block number we cannot read is None, never 0."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        try:
            return int(v, 16) if v.startswith("0x") else int(v)
        except ValueError:
            return None
    return None


def _result(res: Any) -> Any:
    """Unwrap a JSON-RPC envelope. `SubstrateInterface.rpc_request` returns `{"result": ...}`; a fake (or a
    transport that already unwrapped) may hand back the payload directly."""
    if isinstance(res, dict) and "result" in res:
        return res["result"]
    return res


def _looks_like_a_timeout(e: BaseException) -> bool:
    """Did this failure come from waiting, rather than from being refused? Worth distinguishing because the
    operator's next move differs: a timeout says the node may be alive and wedged, a refusal says nothing is
    listening. Duck-typed on the message as well as the type — a websocket library's timeout is often a
    plain `Exception` whose text is the only evidence."""
    if isinstance(e, TimeoutError):
        return True
    return "timed out" in str(e).lower() or "timeout" in str(e).lower()


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def chain_status(*, rpc: str, connect: Callable[[str, float], Any],
                 expect_genesis: str = "", timeout: float = CHAIN_READ_TIMEOUT_S,
                 now: Optional[Callable[[], str]] = None) -> dict:
    """Read the chain at `rpc` and return one of the three states. Pure over the `connect` seam.

    `expect_genesis` is the tenant's CONFIGURED genesis (the caller's `MNEM_CHAIN_GENESIS`). Empty ⇒ the
    check was not asked for and `genesis_matches` is None; it is never silently True.

    Never raises for a chain that will not answer — that is the answer. It CAN still raise for a caller
    error (a `connect` seam that is not callable), which is a bug in the wiring, not a fact about the chain.
    """
    stamp = (now or _now_iso)()
    rpc = str(rpc or "").strip()
    expect = str(expect_genesis or "").strip()
    base = {"reading": READING, "rpc": rpc, "checked_at": stamp,
            "expected_genesis": expect, "timeout_s": float(timeout)}

    if not rpc:
        return {**base, "state": NOT_CONFIGURED, "reachable": False,
                "statement": ("This deployment has no chain RPC configured, so there is no node to ask. "
                              "MNEM_RPC is unset on the custodian hand — nothing was contacted, and none "
                              "of the chain facts below could be read. This is a deployment that was "
                              "never wired, not a node that is down.")}

    try:
        reader = connect(rpc, float(timeout))

        def _rpc(method: str, params: list) -> Any:
            return _result(reader.rpc_request(method, params))

        head = _rpc("chain_getHeader", []) or {}
        best = _int_from_hex(head.get("number") if isinstance(head, dict) else None)
        final_hash = _rpc("chain_getFinalizedHead", [])
        final_head = _rpc("chain_getHeader", [final_hash]) or {}
        finalized = _int_from_hex(final_head.get("number") if isinstance(final_head, dict) else None)
        chain_name = _rpc("system_chain", [])
        runtime = _rpc("state_getRuntimeVersion", []) or {}
        genesis = _rpc("chain_getBlockHash", [0])
    except Exception as e:  # noqa: BLE001 — a chain that will not answer IS this tool's answer
        timed_out = _looks_like_a_timeout(e)
        how = (f"the read timed out after {float(timeout):g}s" if timed_out
               else f"{type(e).__name__}: {e}")
        return {**base, "state": UNREACHABLE, "reachable": False,
                "timed_out": timed_out, "error": f"{type(e).__name__}: {e}",
                "statement": (f"The chain node at {rpc} could not be reached — {how}. No block number is "
                              f"shown because none was read: this is not a chain at block zero, it is a "
                              f"node that did not answer. Check that the node is running and that this "
                              f"custodian's network can reach that address.")}

    # BEST-EFFORT, and only this one: a node with `system_health` unexposed has still answered everything
    # above, and discarding a good reading over an optional extra would be its own kind of dishonesty.
    peers = is_syncing = should_have_peers = None
    node_version = None
    try:
        health = _rpc("system_health", []) or {}
        if isinstance(health, dict):
            peers = health.get("peers")
            is_syncing = health.get("isSyncing")
            should_have_peers = health.get("shouldHavePeers")
        node_version = _rpc("system_version", [])
    except Exception:  # noqa: BLE001, S110 — optional; absence is reported as None, never as 0/False
        pass

    genesis_s = str(genesis or "") if genesis is not None else ""
    matches: Optional[bool] = (genesis_s.lower() == expect.lower()) if expect else None
    lag = (best - finalized) if isinstance(best, int) and isinstance(finalized, int) else None

    if matches is False:
        statement = (f"THIS IS NOT THE CHAIN THIS TENANT IS CONFIGURED FOR. The node at {rpc} reports "
                     f"genesis {genesis_s}, and this deployment is configured for {expect}. Every channel "
                     f"id, book uuid and ACL this custodian reasons about belongs to the configured chain, "
                     f"so nothing read from this node can be trusted to be about this archive. Do not act "
                     f"on the figures below.")
    elif matches is None:
        statement = (f"Reached the node at {rpc}. No configured genesis was supplied, so this reading is "
                     f"NOT confirmed to be the chain this tenant believes it is on — set "
                     f"MNEM_CHAIN_GENESIS on the custodian session to have that checked.")
    elif isinstance(lag, int) and lag > 0:
        statement = (f"Reached the node at {rpc}; genesis matches this tenant's configured chain. "
                     f"Finality is {lag} block(s) behind the best block.")
    else:
        statement = (f"Reached the node at {rpc}; genesis matches this tenant's configured chain, and "
                     f"finality is level with the best block.")

    return {**base, "state": ANSWERED, "reachable": True,
            "chain": chain_name, "node_version": node_version,
            "spec_name": (runtime.get("specName") if isinstance(runtime, dict) else None),
            "spec_version": (runtime.get("specVersion") if isinstance(runtime, dict) else None),
            "best_block": best, "finalized_block": finalized, "finality_lag": lag,
            "genesis": genesis_s, "genesis_matches": matches,
            "genesis_mismatch": (matches is False),
            "peers": peers, "is_syncing": is_syncing, "should_have_peers": should_have_peers,
            "statement": statement}


# ---- live wiring (production only) -------------------------------------------------------


def live_chain_reader(rpc: str, timeout: float) -> Any:
    """A FRESH read-only `SubstrateInterface` over `rpc`, built per call. Lazy import — `substrateinterface`
    is the `live` extra, and this module stays offline-importable so the tests never touch a network.

    NOT `ctx.chain`, and that is the point of the whole tool. The hand's cached `CloudChain` is built once at
    first tool use and reused; asking it whether the chain is up would answer out of a connection opened
    minutes or hours ago, which is exactly the plausible-but-stale answer this surface exists to avoid. A
    fresh connect makes "the node is down" observable at the moment it is asked.

    Read-only by construction: nothing is signed here, no signer is in scope, and the only calls made are
    `rpc_request` reads."""
    from substrateinterface import SubstrateInterface  # noqa: PLC0415 — live-only, intentionally lazy

    return SubstrateInterface(url=rpc, ws_options={"timeout": float(timeout)})


# The params the HAND stamps, which a caller may not. `checked_at` is the moment the read happened; a
# caller-chosen moment would date the evidence to a time nobody looked. `rpc` is refused for a sharper
# reason: it is the ADDRESS the hand dials, and accepting it from the console would turn a status read into
# an arbitrary outbound connection from inside the tenant's VPC.
_HAND_STAMPED = ("checked_at", "rpc", "connect", "now", "state", "reachable", "statement")


@tool("chain_status")
def _chain_status_tool(ctx: Any, **params: Any) -> dict:
    """Read the tenant's chain and report best/finalized height, chain + runtime identity, genesis (checked
    against `expect_genesis`) and node health. Accepts only `expect_genesis`; everything else is the hand's."""
    bad = sorted(k for k in _HAND_STAMPED if k in params)
    if bad:
        raise ValueError(
            f"chain_status does not accept {bad} — those are the HAND's to determine. The address dialed "
            f"comes from this deployment's own MNEM_RPC (a status read is not a way to make the hand "
            f"connect anywhere the caller names), and the moment of the reading is the hand's clock. Pass "
            f"only `expect_genesis`, the genesis this tenant is configured for.")
    rpc = str(getattr(getattr(ctx, "config", None), "rpc", "") or "")
    return chain_status(rpc=rpc, connect=live_chain_reader,
                        expect_genesis=str(params.get("expect_genesis") or ""))
