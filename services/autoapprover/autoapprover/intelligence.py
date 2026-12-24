"""Routing to the intelligence service — the ROUTE outcome's actuator.

For a ROUTE outcome (a policy miss, a non-delegable kind, an unsupported kind, or a book grant that
failed the configurator check), the request is NOT auto-fulfilled. Instead:

  - If an `intelligence` service endpoint is configured (the `intelligence` SERVICE_KIND, §5), POST a
    request SUMMARY to it so the intelligence agent can decide/act. The request is left `pending` on
    chain (the intelligence/human loop advances it) and recorded in the state book's `routed/` list.
  - If no endpoint is configured, do nothing on-chain but still record it in `routed/` — the human
    agent loop (mnem-request-loop) picks the pending request up.

The HTTP client is INJECTED (a `HttpPoster` Protocol) so tests use a fake and unit tests never make a
network call. The summary carries NO secrets — it is public governance metadata only.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Protocol


class HttpPoster(Protocol):
    """Minimal injectable HTTP surface. Live impl wraps `requests.post`; tests fake it."""
    def post(self, url: str, json: dict) -> Any: ...


@dataclass(frozen=True)
class RouteResult:
    routed: bool          # True iff we successfully POSTed to an intelligence endpoint
    endpoint: Optional[str]
    reason: str


def request_summary(request: dict, *, reason: str, request_book: Optional[str] = None) -> dict:
    """The public metadata the intelligence service needs to pick up a routed request. No secrets. `request_book` is the
    one it was filed in when that is an operator's own; absent, it is the shared one."""
    return {
        **({"request_book": request_book} if request_book else {}),
        "uuid": request.get("uuid"),
        "kind": request.get("kind"),
        "target": request.get("target"),
        "requester": request.get("requester"),
        "amount": request.get("amount"),
        "created_at": request.get("created_at"),
        "route_reason": reason,
    }


class IntelligenceRouter:
    """Routes ROUTE-outcome requests to the configured intelligence endpoint (or records-only)."""

    def __init__(self, *, state: Any, http: Optional[HttpPoster] = None,
                 endpoint: Optional[str] = None) -> None:
        self._state = state
        self._http = http
        self._endpoint = endpoint

    def route(self, request: dict, *, reason: str, at: str,
              request_book: Optional[str] = None) -> RouteResult:
        summary = request_summary(request, reason=reason, request_book=request_book)
        entry = dict(summary)
        entry["routed_at"] = at
        result: RouteResult
        if self._endpoint and self._http is not None:
            try:
                self._http.post(self._endpoint, json=summary)
                entry["delivered"] = True
                result = RouteResult(True, self._endpoint, f"posted to intelligence: {reason}")
            except Exception as exc:                       # noqa: BLE001 — record + leave pending
                entry["delivered"] = False
                entry["error"] = str(exc)
                result = RouteResult(False, self._endpoint,
                                     f"intelligence POST failed ({exc}); left pending: {reason}")
        else:
            entry["delivered"] = False
            result = RouteResult(False, None,
                                 f"no intelligence endpoint; left pending for the human loop: {reason}")
        self._state.append_routed(entry)
        return result
