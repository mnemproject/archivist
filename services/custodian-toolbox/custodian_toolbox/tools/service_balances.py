"""The services that have a key of their own, for the console's Services page and for the filling of their balances
(`service_identity`; docs/application-development-guide.md §8.1).

`list_service_access` reads: who they are, from the inventory's records, and every balance in ONE question to the chain.
`top_up_service` fills one balance, from the CUSTODIAN's own: a plain transfer, no sudo. The caller says how much at most (the
console keeps each service's daily limit); this hand decides by itself WHO may get anything, from its own records and the chain:
a service of this archive, not stopped or retired, whose key is seated on its data book now."""
from __future__ import annotations

from typing import Any, Optional

from ..registry import tool

MAI = 10**12
#: the highest level a service's balance is ever filled to, whatever the caller asks
HIGHEST_LEVEL = 20 * MAI
#: what stays with the custodian: below it nothing is sent, because the archive's own work is paid from there. A new archive
#: starts its custodian with 10 MAI (`arann.found.CUSTODIAN_FUND`)
CUSTODIAN_KEEPS = 2 * MAI


def _rows(identity: Any) -> list:
    out = []
    for r in identity.records():
        address = identity._address_in(r)  # noqa: SLF001 — one package
        if address:
            out.append({"service": r.get("provider_ref"), "region": r.get("region"), "address": address,
                        "code_book": r.get("code_book"), "data_book": r.get("state_book"), "owner": r.get("owner"),
                        "stopped": identity._stopped_in(r), "retired": r.get("status") == "retired"})  # noqa: SLF001
    return sorted(out, key=lambda r: str(r["service"]))


def balances(mb: Any, addresses: list) -> dict:
    """`{address: plancks | None}` in one read of the chain. None: not read, which is never the same as empty."""
    wanted = list(dict.fromkeys(addresses))
    if not wanted:
        return {}
    reader = mb._multi_reader()  # noqa: SLF001 — the client's own one-question read, as `channel_anchor_state` uses it
    if reader is None:                       # a client without it (a test double)
        return {a: _one(mb, a) for a in wanted}
    key, many = reader
    keys = [key("System", "Account", [a]) for a in wanted]
    found = {k.to_hex(): v for k, v in many(keys) or []}
    return {a: _free(found[k.to_hex()]) if k.to_hex() in found else None for a, k in zip(wanted, keys)}


def _free(answer: Any) -> Optional[int]:
    value = getattr(answer, "value", answer)
    if value is None:                        # the chain answered: no such account
        return 0
    try:
        return int(value["data"]["free"])
    except (KeyError, TypeError, ValueError):
        return None


def _one(mb: Any, address: str) -> Optional[int]:
    try:
        return _free(mb._client.query("System", "Account", [address]))  # noqa: SLF001
    except Exception:  # noqa: BLE001 — not read
        return None


def _identity(ctx: Any) -> Any:
    from .deploy import _deploy_cfg, live_fleet, live_identity  # noqa: PLC0415 — sibling, lazy
    cfg = _deploy_cfg(ctx)
    return live_identity(cfg, ctx, live_fleet(cfg, ctx))


def service_access(identity: Any) -> dict:
    """Amounts are strings of plancks: a browser's numbers lose their last digits."""
    rows = _rows(identity)
    mine = identity.ctx.signer.ss58_address
    going = [r["address"] for r in rows if not (r["stopped"] or r["retired"])]
    free = balances(identity._raw().mnembook, [*going, mine]) if going else {}  # noqa: SLF001
    said = lambda a: None if free.get(a) is None else str(free[a])  # noqa: E731
    return {"status": "done", "services": [{**r, "free": said(r["address"])} for r in rows],
            "custodian": mine, "custodian_free": said(mine), "custodian_keeps": str(CUSTODIAN_KEEPS),
            "one_key": _one_key(identity.ctx, mine)}


def _one_key(ctx: Any, mine: str) -> bool:
    """Whether the custodian's key is sudo's too, as this hand signs: then there is no other purse to fill it from."""
    from .chain import _sudo_hand  # noqa: PLC0415 — sibling
    try:
        return getattr(_sudo_hand(ctx), "ss58_address", None) == mine
    except ValueError:                       # sudo is parked and nothing here can park for it: certainly another's
        return False


def top_up(identity: Any, *, service: str, address: str, below: int, to: int, most: int) -> dict:
    """`{status, sent, free}`. `routed`: nothing was sent, and why. `unknown`: it may have been sent, so it counts as sent."""
    below, to, most = (_plancks(n, v) for n, v in (("below", below), ("to", to), ("most", most)))
    if not below <= to <= HIGHEST_LEVEL:
        raise ValueError(f"a balance is filled when it is below {below} and up to {to}: `to` is at least `below`, and at most "
                         f"{HIGHEST_LEVEL}")
    no = lambda why, **more: {"status": "routed", "sent": "0", "service": service, "reason": why, **more}  # noqa: E731
    row = next((r for r in _rows(identity) if r["service"] == service and r["address"] == address), None)
    if row is None:
        return no(f"{service!r} has no key {address} on this archive's list")
    if row["stopped"] or row["retired"]:
        return no(f"the access of {service!r} was stopped" if row["stopped"] else f"{service!r} is retired")
    mb, mine = identity._raw().mnembook, identity.ctx.signer.ss58_address  # noqa: SLF001
    if not row["data_book"] or address not in mb.channel_actants(identity._channel_of(row["data_book"])):  # noqa: SLF001
        return no(f"the key of {service!r} has no access to its data book, so its balance is not filled")
    free = balances(mb, [address, mine])
    if free[address] is None or free[mine] is None:
        return no("the balances could not be read")
    if free[address] >= below:
        return {"status": "done", "sent": "0", "service": service, "free": str(free[address])}
    amount = min(to - free[address], most)
    if free[mine] - amount < CUSTODIAN_KEEPS:
        return no("the custodian's own balance is too low", custodian_free=str(free[mine]))
    from ..sudo_acts import refused_before_broadcast  # noqa: PLC0415
    from .chain import _audit_from_receipt  # noqa: PLC0415 — sibling
    try:
        # the amount itself, never "up to a level": the balance may have changed since it was read, and the day's limit counts this
        tx = _audit_from_receipt("transfer_keep_alive", mb.transfer(address, amount, signer=identity.ctx.signer))
    except Exception as e:  # noqa: BLE001 — what counts is whether anything may have gone out
        what = f"{type(e).__name__}: the transfer to {service!r} failed"
        if refused_before_broadcast(e):
            return no(what)
        return {"status": "unknown", "sent": str(amount), "service": service, "reason": f"{what}, and it may have gone out"}
    return {"status": "done", "sent": str(amount), "service": service, "free": str(free[address] + amount), "audit": [tx]}


def _plancks(name: str, value: Any) -> int:
    text = str(value).strip() if isinstance(value, (int, str)) and not isinstance(value, bool) else ""
    if not text.isdecimal() or int(text) <= 0:
        raise ValueError(f"{name} is a whole number of plancks above 0, got {value!r}")
    return int(text)


@tool("list_service_access")
def _list_service_access_tool(ctx: Any) -> dict:
    """Every service with a key of its own: its address, its data book, whether its access was stopped, its balance. Reads only."""
    identity = _identity(ctx)
    if identity is None:
        return {"status": "none", "services": [], "reason": "this archive gives services no keys of their own"}
    return service_access(identity)


@tool("top_up_service")
def _top_up_service_tool(ctx: Any, *, service: str, address: str, below: Any, to: Any, most: Any) -> dict:
    """Fill the balance of one service's key from the custodian's own, when it is below `below`: up to `to`, and never more than
    `most` in this act. Sends nothing to an address that is not such a key, or was stopped."""
    identity = _identity(ctx)
    if identity is None:
        raise ValueError("this archive gives services no keys of their own, so there is no balance to fill")
    return top_up(identity, service=service, address=address, below=below, to=to, most=most)

