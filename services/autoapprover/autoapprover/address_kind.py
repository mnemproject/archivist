"""The address-kind lane's custodian half (docs/directory.md, "Asking from outside the custodian").

A seated address asks, at the public intake (`POST /address-kind/<deployment>`), what a few addresses ARE. This module
is what the loop does with the ask inside its ordinary tick (cycle step 0d): pull the intake's pending asks,
RE-VERIFY each on the trusted side (the intake's word is never load-bearing), answer it through the toolbox's
`answer_ask` and post the answer back for the asker to poll. It files nothing in the request book (no request kind,
no leaf): an ask is a read, and its answer is `{address: {kind, status}}` and nothing else.

  * RE-VERIFIED: the uuid is the one derived from (deployment, asker, nonce); the deployment and chain are ours; the
    signing time is within the window OF `received_at`; the signature verifies. Otherwise answered `refused`.
  * TOO OLD: an ask the custodian's own clock says is older than the window plus a minute is answered `refused`
    (`too_old`) and never evaluated: a stockpiled ask answers nothing.
  * REPLAY: the intake claims each nonce once; a uuid already answered by this process is not answered twice, and an
    ask older than the window is refused whatever (a restart forgets the uuids, never the window).
  * AT MOST `MAX_PER_CYCLE` asks a cycle, so a flood cannot hold the cycle lock.
  * RATE LIMIT: at most `RATE_LIMIT` asks per asker per minute (counted by the intake's `received_at`); the rest are
    answered `refused` (`rate_limited`) without reading the directory.
  * KILL SWITCH: `AUTOAPPROVER_ADDRESS_KIND=0` (`false`, `off`, `no`) answers every ask `refused` (`unavailable`)
    without reading the directory, so a client gets "cannot tell" at once instead of waiting. Default on.
  * ACCESS: see `custodian_toolbox.address_kind_ask`: the asker must be an active identity; only its own address
    and the addresses seated on a channel it is seated on are answered, the rest `unknown`.

A fault on one ask is isolated (uuid and exception TYPE only in the report). Nothing secret is logged."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Optional

from content import addresskindpackets as akp

ADDRESS_KIND_ENV = "AUTOAPPROVER_ADDRESS_KIND"
#: asks taken in one cycle: the rest wait for the next (the lane runs inside the cycle lock)
MAX_PER_CYCLE = 50


def _asker_key(address: str) -> str:
    """One key per asker whatever the spelling, so a re-spelled address does not get a fresh rate allowance."""
    try:
        from content.directory_machine import address_key  # noqa: PLC0415
        return str(address_key(address))
    except Exception:  # noqa: BLE001
        return address


def address_kind_enabled(env: Optional[Mapping[str, str]]) -> bool:
    return str((env or {}).get(ADDRESS_KIND_ENV, "")).strip().lower() not in ("0", "false", "off", "no")


class IntakeAskClient:
    """The two custodian-side calls on the intake (stdlib only). Error text never carries a body."""

    def __init__(self, base_url: str, custodian_token: str, *, timeout: float = 30.0) -> None:
        self._base, self._token, self._timeout = base_url.rstrip("/"), custodian_token, timeout

    def _call(self, method: str, path: str, body: Optional[bytes] = None) -> dict:
        req = urllib.request.Request(f"{self._base}{path}", data=body, method=method,
                                     headers={"X-Custodian-Token": self._token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 — custodian-configured
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"intake address-kind returned {e.code}") from None

    def list_pending_asks(self, deployment: str) -> list:
        return self._call("GET", f"/address-kinds/pending/{deployment}").get("pending", [])

    def respond_ask(self, deployment: str, answer: dict) -> dict:
        return self._call("POST", f"/address-kinds/respond/{deployment}", json.dumps(answer).encode())


class AddressKindLane:
    """Injected collaborators (duck-typed, so the cycle test runs offline):
      - `intake`     — `list_pending_asks(dep)` / `respond_ask(dep, answer)`
      - `answer`     — `answer(asker=, addresses=) -> {outcome: answered|refused, results|code}`; live this is
                       `custodian_toolbox.address_kind_ask.answer_ask` over the hand's context
      - `deployment` — `{deployment_name, genesis?, ...}`; `genesis_hash` is read from `chain` when given
      - `chain`      — a `mnembook` client (its `genesis_hash()`), or None to trust the ask's `genesis` only when
                       `deployment` names one
      - `verify`     — sr25519 `verify(address, msg, sig_hex)`
      - `now`        — epoch seconds (the custodian's clock)
      - `enabled`    — the kill switch (`address_kind_enabled(env)`)
    """

    def __init__(self, *, intake: Any, answer: Callable[..., dict], deployment: dict, verify: Callable[[str, bytes, str], bool],
                 now: Callable[[], int], chain: Any = None, enabled: bool = True,
                 limiter: Optional[akp.RateLimiter] = None) -> None:
        self._intake, self._answer, self._dep = intake, answer, deployment
        self._name = deployment["deployment_name"]
        self._verify, self._now, self._chain, self._enabled = verify, now, chain, enabled
        self._limit = limiter or akp.RateLimiter()
        self._answered: set = set()
        self.errors: list = []

    def _genesis(self) -> str:
        if self._chain is not None:
            client = getattr(self._chain, "client", None) or self._chain
            return str(client.genesis_hash()).lower()
        return str(self._dep.get("genesis") or "").lower()

    def _precheck(self, ask: dict) -> Optional[str]:
        """A refusal code for an ask that must not be evaluated, or None. Re-verifies on the trusted side."""
        try:
            received = akp.parse_ts(ask["received_at"])
            if (ask["uuid"] != akp.request_uuid(self._name, ask["asker"], ask["nonce"])
                    or received is None or ask.get("deployment") != self._name
                    or str(ask.get("genesis", "")).lower() != self._genesis()
                    or akp.window_refusal(ask.get("created_at", ""), now=received)
                    or not akp.verify_request(ask, verify=self._verify)):
                return "bad_request"
            if self._now() - received > akp.WINDOW_SECONDS + 60:
                return "too_old"
        except (KeyError, TypeError):
            return "bad_request"
        return None

    def _respond(self, ask: dict, **kw: Any) -> None:
        self._intake.respond_ask(self._name, akp.build_answer(ask["uuid"], self._name,
                                                              created_at=akp.iso(self._now()), **kw))

    def drain(self) -> dict:
        """Answer every pending intake ask. Returns `{answered, errors}` for the cycle report."""
        done, self.errors = 0, []
        for ask in list(self._intake.list_pending_asks(self._name))[:MAX_PER_CYCLE]:
            uuid = ask.get("uuid") if isinstance(ask, dict) else None
            try:
                done += self._take(ask)
            except Exception as exc:  # noqa: BLE001 — one bad ask must not stop the others
                self.errors.append({"uuid": uuid, "error": f"address_kind: {type(exc).__name__}"})
        return {"answered": done, "errors": list(self.errors)}

    def _take(self, ask: dict) -> int:
        if ask.get("uuid") in self._answered:
            return 0                                           # a replay in this process: never answered twice
        refusal = self._precheck(ask)
        if refusal is None and not self._enabled:
            refusal = "unavailable"
        if refusal is None:
            received = akp.parse_ts(ask["received_at"]) or 0
            if not self._limit.allow(_asker_key(ask["asker"]), received):
                refusal = "rate_limited"
        if refusal is None:
            out = self._answer(asker=ask["asker"], addresses=list(ask["addresses"]))
            if out.get("outcome") == "answered":
                self._respond(ask, results=out["results"])
                self._remember(ask["uuid"])
                return 1
            refusal = str(out.get("code") or "unavailable")
        self._respond(ask, refusal=refusal)
        self._remember(ask["uuid"])
        return 1

    def _remember(self, uuid: str) -> None:
        if len(self._answered) >= 5000:                # bounded: an ask older than the window is refused anyway
            self._answered.clear()
        self._answered.add(uuid)
