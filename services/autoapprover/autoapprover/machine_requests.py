"""The machine-requests lane's custodian half (docs/design/admit-this-address.md §3, VA2).

A seated person's interactive machine asks, at the public intake (`POST /machine-requests/<deployment>`), which
machines are waiting to join as that person. This is what the loop does with the ask inside its ordinary tick (cycle
step 0d, beside the address-kind lane it copies): pull the intake's pending asks, RE-VERIFY each on the trusted side,
answer it through the toolbox's `answer_ask`, SIGN the closed body with the custodian's key, SEAL it to the asker's
verified `enc_key`, and post the envelope back for the asker to poll. It files nothing in the request book (no request
kind, no leaf, no chain write): an ask is a read. The intake never sees the rows: it relays an opaque envelope.

  * RE-VERIFIED, TOO OLD, REPLAY, AT MOST `MAX_PER_CYCLE`, RATE LIMIT (12 a minute): as the address-kind lane.
  * A body that cannot be sealed (the asker has no verified `enc_key`) is answered `refused` / `unavailable`: rows are
    never posted in clear.
  * ON by default (the person's decision, 2026-12-13: the room's "machines waiting" list depends on this answer). Off
    only when `AUTOAPPROVER_MACHINE_REQUESTS` is `0` / `false` / `off` / `no`; an unrecognised value logs a warning and
    leaves it on. The lane still needs INTAKE_URL, INTAKE_CUSTODIAN_TOKEN and a deployment name, else it is not wired.
    What it answers is narrow and READ-ONLY: only to an active, interactive address of an active person, and only
    rows of machine invites minted for THAT person on THIS archive (`machine_requests_ask`). It files nothing and
    approves nothing: the admission (`confirm_machine`) is the person's own signature from a machine already admitted,
    and the lane never decides it. While it is off nothing is wired, asks wait at the intake and the room reads that as
    "cannot tell".

A fault on one ask is isolated (uuid and exception TYPE only in the report). Nothing secret is logged."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Optional

from content import machinerequestpackets as mrp

MACHINE_REQUESTS_ENV = "AUTOAPPROVER_MACHINE_REQUESTS"
#: asks taken in one cycle: the rest wait for the next (the lane runs inside the cycle lock)
MAX_PER_CYCLE = 50


_OFF = ("0", "false", "off", "no")
_ON = ("", "1", "true", "on", "yes")


def machine_requests_enabled(env: Optional[Mapping[str, str]]) -> bool:
    """ON unless explicitly off. An unrecognised value (a typo such as `of`) is logged and leaves the lane ON."""
    v = str((env or {}).get(MACHINE_REQUESTS_ENV, "")).strip().lower()
    if v in _OFF:
        return False
    if v not in _ON:
        import logging  # noqa: PLC0415
        logging.getLogger("autoapprover").warning(
            "%s=%r is not a recognised value: the lane stays ON. To turn it off set 0, false, off or no.",
            MACHINE_REQUESTS_ENV, v[:20])
    return True


def _asker_key(address: str) -> str:
    try:
        from content.directory_machine import address_key  # noqa: PLC0415
        return str(address_key(address))
    except Exception:  # noqa: BLE001
        return address


def make_machine_requests_lane(env: Mapping[str, str], *, answer: Callable[..., dict], signer: Any, toolbox_ctx: Any,
                               chain: Any, verify: Callable[[str, bytes, str], bool], deployment_name: str,
                               now: Callable[[], int]) -> "MachineRequestsLane":
    """The live wiring of the lane, in one place a test can call: the intake client, the custodian's signature and its
    OWN address (named in every answer so the room can pin it), the real asker sealer. `api.live_app` calls this."""
    from custodian_toolbox.machine_requests_ask import asker_sealer  # noqa: PLC0415

    return MachineRequestsLane(
        intake=IntakeMachineClient(env["INTAKE_URL"], env["INTAKE_CUSTODIAN_TOKEN"]), answer=answer,
        sign=lambda m: signer.sign(m).hex(), seal=asker_sealer(toolbox_ctx, verify=verify),
        signer_address=signer.ss58_address, deployment={"deployment_name": deployment_name}, chain=chain,
        verify=verify, now=now)


def deposits_from_pending(pending: Mapping[str, Any]) -> list:
    """The intake's `GET /pending/<deployment>` (`{pending: [packet], invites: {uuid: {invite_id, first_use, machine,
    deposits}}}`) as one dict per deposit THROUGH AN INVITE: `{uuid, address, nickname, deposited_at (the intake's receipt time), invite_id,
    machine, first_use, deposits}`. The nickname is the packet's own `profile.device` (the depositor's claim; the
    answerer cleans it). A packet with no invite is not a machine-invite deposit and is left out."""
    invites = (pending or {}).get("invites") or {}
    out: list = []
    skipped: list = []
    for packet in (pending or {}).get("pending") or ():
        if not isinstance(packet, dict):
            continue
        row = invites.get(packet.get("uuid")) or {}
        if not row.get("invite_id"):
            continue
        if not isinstance(row.get("received_at"), str) or not row["received_at"]:
            skipped.append(packet.get("uuid"))      # an intake that predates the receipt time: no honest order, so no row
            continue
        profile = packet.get("profile") if isinstance(packet.get("profile"), dict) else {}
        # `deposited_at` is the INTAKE's receipt time (`received_at`), never the packet's `created_at`: that is the
        # depositor's own claim and could back-date or future-date a deposit to take a cap slot or push a row out. An
        # intake that predates the field gives no row at all (skipped, reported in the log).
        out.append({"uuid": packet.get("uuid"), "address": packet.get("address"),
                    "nickname": profile.get("device"), "deposited_at": row.get("received_at"),
                    "invite_id": row["invite_id"], "machine": row.get("machine"),
                    "first_use": row.get("first_use"), "deposits": row.get("deposits")})
    if skipped:
        import logging  # noqa: PLC0415
        logging.getLogger("autoapprover").warning("machine-requests: %d deposit(s) have no intake receipt time and are "
                                                  "left out (the intake predates the field)", len(skipped))
    return out


class IntakeMachineClient:
    """The custodian-side calls on the intake (stdlib only). Error text never carries a body."""

    def __init__(self, base_url: str, custodian_token: str, *, timeout: float = 30.0) -> None:
        self._base, self._token, self._timeout = base_url.rstrip("/"), custodian_token, timeout

    def _call(self, method: str, path: str, body: Optional[bytes] = None) -> dict:
        req = urllib.request.Request(f"{self._base}{path}", data=body, method=method,
                                     headers={"X-Custodian-Token": self._token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 — custodian-configured
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"intake machine-requests returned {e.code}") from None

    def list_pending_asks(self, deployment: str) -> list:
        return self._call("GET", f"/machine-requests/pending/{deployment}").get("pending", [])

    def respond_ask(self, deployment: str, answer: dict) -> dict:
        return self._call("POST", f"/machine-requests/respond/{deployment}", json.dumps(answer).encode())

    def list_deposits(self, deployment: str) -> list:
        return deposits_from_pending(self._call("GET", f"/pending/{deployment}"))


class MachineRequestsLane:
    """Injected collaborators (duck-typed, so the cycle test runs offline):
      - `intake`     — `list_pending_asks(dep)` / `respond_ask(dep, answer)` / `list_deposits(dep)`
      - `answer`     — `answer(asker=, deposits=, now=, cache=) -> {outcome: answered|refused, person, requests, truncated |
                       code}`; live this is `custodian_toolbox.machine_requests_ask.answer_ask` over the hand's context
      - `sign`       — `sign(message: bytes) -> hex`: the custodian's sr25519 signature; `signer_address` is its address,
                       named in the answer (a claim the asker checks against the custodian address it already trusts)
      - `seal`       — `seal(asker, uuid, payload: bytes) -> hex | None`: sealed to the asker's VERIFIED `enc_key`;
                       None when it cannot be (no principal book, no verified key): the ask is then refused
      - `deployment` — `{deployment_name, genesis?}`
      - `chain`      — a `mnembook` client (its `genesis_hash()`), or None to trust `deployment["genesis"]`
      - `verify`     — sr25519 `verify(address, msg, sig_hex)`
      - `now`        — epoch seconds (the custodian's clock)
    """

    def __init__(self, *, intake: Any, answer: Callable[..., dict], sign: Callable[[bytes], str],
                 seal: Callable[[str, str, bytes], Optional[str]], signer_address: str, deployment: dict,
                 verify: Callable[[str, bytes, str], bool], now: Callable[[], int], chain: Any = None,
                 limiter: Optional[mrp.RateLimiter] = None) -> None:
        self._intake, self._answer, self._sign, self._seal = intake, answer, sign, seal
        self._signer_address = signer_address
        self._dep, self._name = deployment, deployment["deployment_name"]
        self._verify, self._now, self._chain = verify, now, chain
        self._limit = limiter or mrp.RateLimiter(mrp.RATE_LIMIT, mrp.RATE_WINDOW_SECONDS)
        self._answered: set = set()
        self._cache: dict = {}                      # one drain's directory book and invites (see `answer_ask`)
        self.errors: list = []

    def _genesis(self) -> str:
        if self._chain is not None:
            client = getattr(self._chain, "client", None) or self._chain
            return str(client.genesis_hash()).lower()
        return str(self._dep.get("genesis") or "").lower()

    def _precheck(self, ask: dict) -> Optional[str]:
        try:
            received = mrp.parse_ts(ask["received_at"])
            if (ask.get("kind") != mrp.MACHINE_REQUEST_KIND
                    or ask["uuid"] != mrp.request_uuid(self._name, ask["asker"], ask["nonce"])
                    or received is None or ask.get("deployment") != self._name
                    or str(ask.get("genesis", "")).lower() != self._genesis()
                    or mrp.window_refusal(ask.get("created_at", ""), now=received)
                    or not mrp.verify_request(ask, verify=self._verify)):
                return "bad_request"
            if self._now() - received > mrp.WINDOW_SECONDS + 60:
                return "too_old"
        except (KeyError, TypeError):
            return "bad_request"
        return None

    def _respond(self, ask: dict, **kw: Any) -> None:
        self._intake.respond_ask(self._name, mrp.build_answer(ask["uuid"], self._name,
                                                              created_at=mrp.iso(self._now()), **kw))

    def drain(self) -> dict:
        """Answer every pending intake ask. Returns `{answered, errors}` for the cycle report."""
        done, self.errors = 0, []
        self._cache = {}
        deposits: list = []
        deposits_read = False
        # NEWEST FIRST: a flood of old junk must not push a real ask past the signing window behind it
        asks = sorted((a for a in self._intake.list_pending_asks(self._name) if isinstance(a, dict)),
                      key=lambda a: (str(a.get("received_at") or ""), str(a.get("uuid") or "")), reverse=True)
        for ask in asks[:MAX_PER_CYCLE]:
            uuid = ask.get("uuid") if isinstance(ask, dict) else None
            try:
                if not deposits_read and ask.get("uuid") not in self._answered:
                    try:
                        deposits, deposits_read = self._intake.list_deposits(self._name), True
                    except Exception as exc:  # noqa: BLE001 — cannot read the door: every ask is "cannot tell"
                        deposits, deposits_read = None, True
                        self.errors.append({"uuid": None, "error": f"machine_requests deposits: {type(exc).__name__}"})
                done += self._take(ask, deposits)
            except Exception as exc:  # noqa: BLE001 — one bad ask must not stop the others
                self.errors.append({"uuid": uuid, "error": f"machine_requests: {type(exc).__name__}"})
        return {"answered": done, "errors": list(self.errors)}

    def _take(self, ask: dict, deposits: Optional[list]) -> int:
        if ask.get("uuid") in self._answered:
            return 0                                           # a replay in this process: never answered twice
        refusal = self._precheck(ask)
        if refusal is None:
            received = mrp.parse_ts(ask["received_at"]) or 0
            if not self._limit.allow(_asker_key(ask["asker"]), received):
                refusal = "rate_limited"
        if refusal is None and deposits is None:
            refusal = "unavailable"
        if refusal is None:
            out = self._answer(asker=ask["asker"], deposits=deposits, now=mrp.iso(self._now()), cache=self._cache)
            if out.get("outcome") == "answered":
                refusal = self._post_answer(ask, out)
                if refusal is None:
                    self._remember(ask["uuid"])
                    return 1
            else:
                refusal = str(out.get("code") or "unavailable")
        self._respond(ask, refusal=refusal)
        self._remember(ask["uuid"])
        return 1

    def _post_answer(self, ask: dict, out: dict) -> Optional[str]:
        """Sign, seal and post. A refusal code when it cannot be sealed: rows never leave in clear."""
        created = mrp.iso(self._now())
        body = {"uuid": ask["uuid"], "deployment": self._name, "status": "answered", "as_of": created,
                "person": out["person"], "requests": out["requests"], "truncated": bool(out.get("truncated"))}
        sealed = self._seal(ask["asker"], ask["uuid"], mrp.answer_payload(body))
        if not sealed:
            return "unavailable"
        signature = self._sign(mrp.answer_msg(self._name, self._genesis(), ask["uuid"], ask["asker"], created, body,
                                                         self._signer_address))
        self._intake.respond_ask(self._name, mrp.build_answer(ask["uuid"], self._name, sealed=sealed,
                                                              signature=signature, signer=self._signer_address,
                                                              created_at=created))
        return None

    def _remember(self, uuid: str) -> None:
        if len(self._answered) >= 5000:                # bounded: an ask older than the window is refused anyway
            self._answered.clear()
        self._answered.add(uuid)
