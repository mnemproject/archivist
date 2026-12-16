"""The delegated-asks lane's READERS (ST3 wiring; `docs/standing-rules.md`, hard requirement W4). Pure: every source is
handed in, so these run offline and the lane stays OFF until its flag is set.

WHAT A DEPOSITOR CAN DO, AND WHAT THESE REFUSE. A seated machine writes a book it is an actant of, and a deposit is a JSON
body its sender wrote. So:

  * RULES (`read_rules`) are accepted ONLY from records whose own signed filing names the CUSTODIAN's address as the
    writer (`signer`, handed in by the source from the commit evidence, never read out of the record), sitting at the
    one path a rule lives at (`/policy/<aa>/<bb>/<uuid>.yobj`), and passing the one validator
    (`standing_rule_problem`). A look-alike leaf at any other path, or filed by any other key, is not a rule.
  * DEPOSITS (`read_deposits`) are rebuilt from the packet's VERIFIED signatures: the `requester` is the address the
    verified packet is signed for, `packet_ok` is the verdict of `principal_from_join_request` made HERE, `first_use` is
    computed HERE from the intake's pending list and the invite's own state. The depositor's own `requester`,
    `packet_ok` or `first_use` are never read, and the result carries only the six fields the lane reads (nothing
    of the packet, its keyring or its token is copied onward).
  * DUPLICATE JSON KEYS (`loads_marking_duplicates`): `json.loads` keeps the LAST of `"packet_ok": false, ..., "packet_ok":
    true`, so a depositor could say one thing to a reader that keeps the first and another to one that keeps the last.
    A body with a repeated key at any depth is marked, and a deposit that holds a marked object is `packet_ok: false`,
    never an ask. A repeated key in a RULE's body is refused the same way (`read_rules`).
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable, Optional

from physical.standing_rules import STANDING_RULE_YTYPE, standing_rule_problem


class DuplicateKeysDict(dict):
    """A parsed JSON object whose source text repeated a key (the last value won, as `json.loads` does). Only
    `loads_marking_duplicates` makes one."""


def _mark(pairs: list) -> dict:
    out = dict(pairs)
    return DuplicateKeysDict(out) if len(out) != len(pairs) else out


def loads_marking_duplicates(text: Any) -> Any:
    """`json.loads` that returns a `DuplicateKeysDict` for every object with a repeated key, at any depth."""
    return json.loads(text, object_pairs_hook=_mark)


def has_duplicate_keys(value: Any, _depth: int = 0) -> bool:
    """True when `value` (as `loads_marking_duplicates` built it) holds a marked object anywhere. A structure nested
    deeper than the parser itself allows is treated as marked (fail closed)."""
    if _depth > 64:
        return True
    if isinstance(value, DuplicateKeysDict):
        return True
    if isinstance(value, dict):
        return any(has_duplicate_keys(v, _depth + 1) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(has_duplicate_keys(v, _depth + 1) for v in value)
    return False


# ---- the rules -----------------------------------------------------------------------------------------------------

def rule_path(uuid: str) -> str:
    """The one path a rule lives at in the custodian's policy book."""
    from physical.inventory import POLICY_FOLDER, _uuid_shard  # noqa: PLC0415
    return _uuid_shard(POLICY_FOLDER, uuid)


def read_rules(leaves: Iterable[Any], *, custodian: str) -> list:
    """The `book_delegation` records the custodian itself wrote. `leaves` are `{path, record, signer}`: `record` the
    leaf's decrypted yObj, `signer` the address whose signature filed that version of the path (the source's reading of
    the signed commit; never a field of the record). Everything else is dropped without a word, one by one:

      * the signer is not `custodian` (a seated machine can stage a leaf at any path of a book it writes);
      * the record is not a `book_delegation` that passes `standing_rule_problem`, or holds a repeated JSON key;
      * the leaf is not at the rule's own path (`rule_path(uuid)`, compared as the exact string);
      * the custodian's own filings show the uuid more than once (an old active version could outlive a revoked one).

    `custodian` must be a non-empty string: no custodian, no rule."""
    if not isinstance(custodian, str) or not custodian:
        return []
    kept: dict = {}
    seen: dict = {}
    for leaf in leaves or ():
        if not isinstance(leaf, dict):
            continue
        record = leaf.get("record")
        if not isinstance(record, dict) or record.get("ytype") != STANDING_RULE_YTYPE:
            continue
        uuid = record.get("uuid")
        if not isinstance(uuid, str) or not uuid:
            continue
        if leaf.get("signer") != custodian:
            continue
        seen[uuid] = seen.get(uuid, 0) + 1         # a uuid the custodian filed twice is ambiguous: the OLD version may be active
        if has_duplicate_keys(record) or standing_rule_problem(record) is not None:
            continue
        if leaf.get("path") != rule_path(uuid):    # the exact string: no relative path, no doubled slash
            continue
        kept[uuid] = record
    return [r for u, r in kept.items() if seen[u] == 1]


def filer_of(commit_signer: Any, requester: Any, *, trusted: Iterable[str]) -> Optional[str]:
    """The `filer` a request leaf is given by the request reader. It comes ONLY from the signed filing commit: the
    commit's signer, except that a signer listed in `trusted` (the custodian key and the ingress drain keys, matched as
    the EXACT string, the same test as `requester_binding`) filed on the requester's behalf, so the filer is the
    requester. Another spelling of a trusted key is not trusted: it stays the signer (an address that is not a trusted
    string is never promoted). No signer, no filer."""
    if not isinstance(commit_signer, str) or not commit_signer:
        return None
    if isinstance(requester, str) and requester and commit_signer in {str(t) for t in trusted if t}:
        return requester
    return commit_signer


# ---- the deposits --------------------------------------------------------------------------------------------------

DEPOSIT_KEYS = ("uuid", "requester", "invite_id", "nickname", "packet_ok", "first_use")


def _unverified(uuid: Any) -> dict:
    return {"uuid": uuid, "requester": None, "invite_id": None, "nickname": None, "packet_ok": False,
            "first_use": False}


def read_deposits(pending: Iterable[Any], via: Any, *, verify: Callable[[str, bytes, str], bool],
                  invite_used: Callable[[str], Any]) -> list:
    """The lane's deposits, one per pending packet that has a string uuid, rebuilt as `DEPOSIT_KEYS` and nothing else.

    `pending` is the intake's pending packets (parsed with `loads_marking_duplicates`), `via` the intake's `{uuid:
    {invite_id, ...}}` (only its `invite_id` is read: the invite a deposit came through is the intake's record, not a
    claim in the packet), `verify(address, message, sig_hex)` is sr25519, `invite_used(invite_id)` is True when the
    invite is already used. A deposit is `packet_ok` only when its packet has no repeated key and
    `principal_from_join_request` accepts it; `requester` is then the packet's address, which that call has bound to the
    two signatures. It is `first_use` only when `invite_used` says False, the intake's own `first_use` is True, and the
    intake's `received_at` makes it the strictly earliest verified deposit through its invite (never the packet's
    `created_at`). Anything that cannot be checked is `False`, and an `invite_used` that raises
    makes the whole read fail (the lane reports it and approves nothing)."""
    from content.joinpackets import principal_from_join_request  # noqa: PLC0415

    packets = [p for p in (pending or ()) if isinstance(p, dict) and isinstance(p.get("uuid"), str) and p["uuid"]]
    via = via if isinstance(via, dict) else {}
    rows: list = []
    for packet in packets:
        uuid = packet["uuid"]
        came = via.get(uuid)
        invite_id = came.get("invite_id") if isinstance(came, dict) else None
        ok = False
        if not has_duplicate_keys(packet) and isinstance(invite_id, str) and invite_id:
            try:
                ok = (isinstance(packet.get("address"), str)
                      and principal_from_join_request(packet, verify=verify) is not None)
            except Exception:  # noqa: BLE001 — a packet that cannot be checked does not verify
                ok = False
        if not ok:
            rows.append((packet, _unverified(uuid)))
            continue
        profile = packet.get("profile")
        nickname = profile.get("device") if isinstance(profile, dict) else None
        rows.append((packet, {"uuid": uuid, "requester": packet["address"], "invite_id": invite_id,
                              "nickname": nickname if isinstance(nickname, str) and nickname else None,
                              "packet_ok": True, "first_use": False}))
    # FIRST USE (H1). Never the packet's own `created_at` (the depositor sets it: a later depositor could backdate). All of:
    # the invite is not used, the INTAKE's own atomic claim says this deposit got the link first, and the INTAKE's own
    # `received_at` makes it the strictly earliest verified deposit through the invite (a missing, non-string or tied
    # value is not first).
    def received(row: dict) -> Optional[str]:
        came = via.get(row["uuid"])
        value = came.get("received_at") if isinstance(came, dict) else None
        return value if isinstance(value, str) and value else None

    earliest: dict = {}
    for _packet, row in rows:
        stamp = received(row)
        if row["packet_ok"] and stamp is not None:
            earliest.setdefault(row["invite_id"], []).append(stamp)
    used: dict = {}
    for _packet, row in rows:
        if not row["packet_ok"]:
            continue
        invite_id = row["invite_id"]
        if invite_id not in used:
            used[invite_id] = invite_used(invite_id)
        stamp, came = received(row), via.get(row["uuid"])
        stamps = sorted(earliest.get(invite_id, []))
        row["first_use"] = (used[invite_id] is False and isinstance(came, dict) and came.get("first_use") is True
                            and stamp is not None and stamps[0] == stamp and stamps.count(stamp) == 1)
    return [row for _packet, row in rows]


class IntakeDepositSource:
    """The custodian side of the intake's `/pending/<deployment>` (stdlib only), parsed with
    `loads_marking_duplicates`. Error text never carries a body. Mirrors `machine_listeners.IntakeJoinClient`, which this
    lane does not reuse because that client parses with the last key winning."""

    def __init__(self, base_url: str, custodian_token: str, deployment: str, *, timeout: float = 30.0) -> None:
        self._base, self._token, self._dep, self._timeout = base_url.rstrip("/"), custodian_token, deployment, timeout

    def pending(self) -> tuple:
        req = urllib.request.Request(f"{self._base}/pending/{self._dep}", method="GET",
                                     headers={"X-Custodian-Token": self._token})
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 — the configured intake
                body = loads_marking_duplicates(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"intake pending returned {exc.code}") from None
        if not isinstance(body, dict):
            raise RuntimeError("intake pending: not an object")
        return body.get("pending") or [], body.get("invites") or {}


def deposits_reader(source: Any, *, verify: Callable[[str, bytes, str], bool],
                    invite_used: Callable[[str], Any]) -> Callable[[], list]:
    """The lane's `pending_deposits` over an intake source (`source.pending() -> (pending, via)`)."""
    def read() -> list:
        pending, via = source.pending()
        return read_deposits(pending, via, verify=verify, invite_used=invite_used)
    return read


def rules_reader(source: Callable[[], Iterable[Any]], *, custodian: str) -> Callable[[], list]:
    """The lane's `rules` over a leaf source (`source() -> [{path, record, signer}]`)."""
    def read() -> list:
        return read_rules(source(), custodian=custodian)
    return read


__all__ = ["DEPOSIT_KEYS", "DuplicateKeysDict", "IntakeDepositSource", "deposits_reader", "filer_of", "has_duplicate_keys",
           "loads_marking_duplicates", "read_deposits", "read_rules", "rule_path", "rules_reader"]
