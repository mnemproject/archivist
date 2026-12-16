"""IntakeClient — the CUSTODIAN side of the intake (used by the local intelligence loop, not the service).

The public intake is a keyless relay; this is the trusted client that drains it. The loop calls
`list_pending()` to pull deposited Packet 1s and `respond()` to post the join_response back. It carries the
custodian capability token (the bearer that gates /pending + /respond) — the ONE credential the intake
trusts, and it authorizes reading/answering only, never any on-chain act.

Transport is injected (`http` callable) so the loop's unit tests run with a fake and never touch the
network; the default is stdlib urllib (no httpx dependency on the custodian side).
"""
from __future__ import annotations

import json
import urllib.request
from typing import Callable, Optional


def _urllib_http(method: str, url: str, headers: dict, body: Optional[bytes]) -> tuple:
    """Default transport: stdlib urllib. Returns (status_code, response_bytes)."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 — custodian-configured URL
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:  # 4xx/5xx carry a body worth surfacing
        return e.code, e.read()


class IntakeClient:
    """Drain the intake from the trusted (custodian) side. `http(method, url, headers, body) ->
    (status, bytes)` is injected for tests; the default hits the real service over urllib."""

    def __init__(self, base_url: str, custodian_token: str, *,
                 http: Callable[..., tuple] = _urllib_http) -> None:
        self._base = base_url.rstrip("/")
        self._token = custodian_token
        self._http = http

    def _headers(self) -> dict:
        return {"X-Custodian-Token": self._token, "Content-Type": "application/json"}

    def list_pending(self, deployment: str) -> list:
        """Pull the deployment's pending Packet 1s (join_request yObjs). Raises on a non-200."""
        status, raw = self._http("GET", f"{self._base}/pending/{deployment}", self._headers(), None)
        if status != 200:
            raise RuntimeError(f"intake /pending returned {status}: {raw[:200]!r}")
        return json.loads(raw).get("pending", [])

    def pending_with_invites(self, deployment: str) -> tuple:
        """`(pending, invites)`: the pending Packet 1s and, per request uuid, `{invite_id, first_use}` for the
        invite it came through (absent when it came through none). Raises on a non-200."""
        status, raw = self._http("GET", f"{self._base}/pending/{deployment}", self._headers(), None)
        if status != 200:
            raise RuntimeError(f"intake /pending returned {status}: {raw[:200]!r}")
        body = json.loads(raw)
        return body.get("pending", []), body.get("invites", {})

    def respond(self, deployment: str, join_response: dict) -> dict:
        """Post the join_response back (advances the paired request's status). Raises on a non-200."""
        body = json.dumps(join_response).encode("utf-8")
        status, raw = self._http("POST", f"{self._base}/respond/{deployment}", self._headers(), body)
        if status != 200:
            raise RuntimeError(f"intake /respond returned {status}: {raw[:200]!r}")
        return json.loads(raw)

    def respond_if_pending(self, deployment: str, join_response: dict) -> dict:
        """Read first, then post (SR3 / design 5.5): when the request is no longer pending the answer is already
        delivered, so nothing is posted. Returns `{"posted": bool, ...}`. Posting twice is harmless anyway (the store
        replaces the answer in place); this makes a second press honest and silent. Raises on a non-200."""
        uuid = join_response.get("request_uuid")
        if not any(r.get("uuid") == uuid for r in self.list_pending(deployment)):
            return {"posted": False, "reason": "already delivered"}
        return {"posted": True, **self.respond(deployment, join_response)}

    def set_seat_progress(self, deployment: str, uuid: str, state: str) -> dict:
        """Tell the joiner's room where the seat is (`approved` | `delayed` | `resending`). Raises on a non-200;
        the error carries the status only."""
        status, raw = self._http("PUT", f"{self._base}/progress/{deployment}/{uuid}", self._headers(),
                                 json.dumps({"state": state}).encode("utf-8"))
        if status != 200:
            raise RuntimeError(f"intake /progress returned {status}")
        return json.loads(raw)

    # ---- the joiner's preview of a pre-approved invite (A1) ----
    def publish_invite_preview(self, deployment: str, preview: dict) -> dict:
        """Publish what an invite brings (`content.invites.joiner_preview`) so the joiner's room can show it
        before the deposit. Raises on a non-200; the error carries the status only."""
        invite_id = str(preview.get("invite_id") or "")
        status, raw = self._http("PUT", f"{self._base}/invites/{deployment}/{invite_id}/preview", self._headers(),
                                 json.dumps(preview).encode("utf-8"))
        if status != 200:
            raise RuntimeError(f"intake preview publish returned {status}")
        return json.loads(raw)

    def withdraw_invite_preview(self, deployment: str, invite_id: str) -> dict:
        """Withdraw an invite's preview (a revoked invite brings nothing). Idempotent. Raises on a non-200."""
        status, raw = self._http("DELETE", f"{self._base}/invites/{deployment}/{invite_id}/preview",
                                 self._headers(), None)
        if status != 200:
            raise RuntimeError(f"intake preview withdraw returned {status}")
        return json.loads(raw)

    # ---- the restore lane (docs/intake-restore-lane-plan.md) ----
    def list_pending_restores(self, deployment: str) -> list:
        """Pull the deployment's pending restore requests. The caller RE-VERIFIES each one. Raises on a non-200."""
        status, raw = self._http("GET", f"{self._base}/restores/pending/{deployment}", self._headers(), None)
        if status != 200:
            raise RuntimeError(f"intake /restores/pending returned {status}: {raw[:200]!r}")
        return json.loads(raw).get("pending", [])

    def respond_restore(self, deployment: str, join_response: dict) -> dict:
        """Post a restore's re-issued Packet 2 (or its refusal). Raises on a non-200. The error text carries
        only the intake's status line, never the posted body (it holds the sealed keyring and relay token)."""
        body = json.dumps(join_response).encode("utf-8")
        status, raw = self._http("POST", f"{self._base}/restores/respond/{deployment}", self._headers(), body)
        if status != 200:
            raise RuntimeError(f"intake /restores/respond returned {status}")
        return json.loads(raw)
