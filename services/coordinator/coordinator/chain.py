"""Chain-submit adapter: sign + submit a scribe/custodian grant via the delegated-admin key.

The `force_add_node_to_*_set` extrinsics accept Root OR the delegated admin (chain slices 1–2),
so the coordinator's `ScribeAdmin` / `CustodianAdmin` key signs the call DIRECTLY — no sudo
wrapping. Verified call shapes (metarium pallet):
  - scribe:    Metarium.force_add_node_to_scribe_set    { node:      AccountId }
  - custodian: Metarium.force_add_node_to_custodian_set { custodian: AccountId }
(The param names differ — `node` vs `custodian`.)

Duck-typed over the substrate-interface client (compose_call / create_signed_extrinsic /
submit_extrinsic) so it's unit-tested with a fake; `connect()` builds a live client lazily.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from .decision import GrantTarget

# (call_function, param_name) per target set — param names differ between the two calls.
_CALL = {
    GrantTarget.SCRIBE: ("force_add_node_to_scribe_set", "node"),
    GrantTarget.CUSTODIAN: ("force_add_node_to_custodian_set", "custodian"),
}
_MODULE = "Metarium"


@dataclass(frozen=True)
class GrantResult:
    success: bool
    block_hash: Optional[str]
    error: Optional[str]


class ChainGrantSubmitter:
    def __init__(self, client: Any, scribe_admin_key: Any = None, custodian_admin_key: Any = None):
        self._client = client
        self._keys = {GrantTarget.SCRIBE: scribe_admin_key, GrantTarget.CUSTODIAN: custodian_admin_key}

    def _ensure_live(self) -> None:
        """Reconnect a STALE websocket BEFORE compose/sign — the same probe `MnembookClient._ensure_live`
        runs, and needed here for the same reason.

        Dialing through `dial_substrate` is NOT sufficient on its own for this class. The armor
        (`_ReconnectingSubstrate`) only reconnects on the calls in `_RETRY_READS`, and `grant`'s three —
        `compose_call`, `create_signed_extrinsic`, `submit_extrinsic` — are none of them: they pass straight
        through, and the internal reads they make happen on the INNER object where the wrapper cannot see
        them. So without this probe the armor is INERT on this path and an idle-dropped socket still
        surfaces as `BrokenPipeError` deep inside `compose_call`, wedging every later grant on a warm
        process — the exact failure the armor was adopted to close.

        `get_chain_head` IS in `_RETRY_READS`, so a probe that fails rebuilds the inner and the following
        compose+sign+submit bind to the fresh socket. No-op against a bare/fake client that has no such
        method, and one cheap head read against a healthy one. NEVER raises: a probe failure must not mask
        the real submit error below."""
        probe = getattr(self._client, "get_chain_head", None)
        if not callable(probe):
            return
        try:
            probe()
        except Exception:  # noqa: BLE001 — the compose/submit below surfaces the real error if still dead
            pass

    def grant(self, target_address: str, target_set: GrantTarget) -> GrantResult:
        key = self._keys[target_set]
        if key is None:
            raise ValueError(f"no admin key configured for {target_set.value} grants")
        self._ensure_live()
        call_function, param = _CALL[target_set]
        call = self._client.compose_call(_MODULE, call_function, {param: target_address})
        ext = self._client.create_signed_extrinsic(call=call, keypair=key)
        receipt = self._client.submit_extrinsic(ext, wait_for_inclusion=True)
        ok = bool(receipt.is_success)
        return GrantResult(
            success=ok,
            block_hash=getattr(receipt, "block_hash", None),
            error=None if ok else getattr(receipt, "error_message", "submit failed"),
        )


def connect(ws_url: str = "ws://127.0.0.1:9944",
            scribe_admin_suri: Optional[str] = None,
            custodian_admin_suri: Optional[str] = None) -> ChainGrantSubmitter:
    """Live submitter against a node's loopback RPC (live-only — `.[live]` extra). The admin
    SURIs are the delegated-admin secret keys (kept off-cloud in production; per-scope)."""
    from mnembook.client import dial_substrate  # noqa: PLC0415 (intentionally lazy)
    from substrateinterface import Keypair  # noqa: PLC0415 (intentionally lazy)

    # Dial through the stale-socket armor, never a bare SubstrateInterface: the submitter this returns
    # is held for the process lifetime by `coordinator.api:live_app`, and one idle-dropped websocket
    # would wedge every later chain read permanently (see `mnembook.client.dial_substrate`).
    client = dial_substrate(ws_url)
    sk = Keypair.create_from_uri(scribe_admin_suri) if scribe_admin_suri else None
    ck = Keypair.create_from_uri(custodian_admin_suri) if custodian_admin_suri else None
    return ChainGrantSubmitter(client, sk, ck)
