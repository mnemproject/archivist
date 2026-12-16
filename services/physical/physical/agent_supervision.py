"""What an agent that reports to other agents may be SEATED on (organization build plan B1d; O17 R1).

An agent record may name a supervisor in `reports_to`: another agent of the SAME person (on any of the person's
machines), or the person (`content.directory_machine.resolve_chain` follows it). Supervision bounds SEATS, and only
seats: an agent is seated on a book only where its person and every agent it reports to already sit at that tier
(`seat_refusal`). "Its person sits there" means one of the person's ACTIVE machines' active addresses holds the seat
(M1, O16): never the root (the recovery words' address, which is never a machine's) and never an agent's. An agent whose chain does not resolve is seated nowhere. Accountability is FLAT and is not
touched: every agent names the person in `responsible`.

O17 R1 removed the role-based half of this module (namespace roles, the role ceilings and their cascade): the only
access there is is the chain's actant and listener seats, so the seat check is the whole of supervision.

PURE and FAIL-CLOSED: the directory `records` and the seat read are INJECTED; anything that cannot be read is a
refusal, never a pass.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional


def seat_refusal(records: Iterable[dict], address: Any, tier: str, seats_of: Any) -> Optional[str]:
    """None when seating `address` at `tier` ("reader" or "writer") on ONE book's channel is within supervision,
    else the reason. For a direct seat (`grant_read` / `grant_write`): an address
    the directory LISTS as an agent is seated only where its person AND every agent it reports to already hold
    that tier on the same channel (a writer seat needs theirs to be writer; a reader seat, either), so a seat never
    exceeds what the chain above it holds there. An agent whose chain does not resolve is seated nowhere.

    "Its person holds it" (M1, O16): ANY address of the person's ACTIVE machines that is itself active holds that
    tier — the union over `content.directory_machine.active_machine_addresses`. NEVER the person's ROOT address
    (the seed identity from their recovery words, which is never a machine's and is kept out of daily use), never a
    retired machine's address, never an agent's. A person with no active machine address holds nothing, so their
    agents are seated nowhere.

    `seats_of(holder) -> {"writer": bool, "reader": bool}` reads the channel's seats for one address (INJECTED;
    raising is a refusal). An address the directory does not list as an agent is not this rule's (None) — a
    person's seat is the person's. PURE but for the injected read; FAIL-CLOSED."""
    if tier not in ("reader", "writer"):
        return f"tier must be reader or writer, not {tier!r}"
    from .policy import is_listed_agent  # noqa: PLC0415
    recs = list(records or ())
    if not is_listed_agent(recs, address):
        return None
    try:
        from content.directory_machine import ChainError, active_machine_addresses, resolve_chain  # noqa: PLC0415
        chain = resolve_chain(recs, address)
        machine_addresses = active_machine_addresses(recs, chain.person)
    except ChainError as e:
        return f"{address} is an agent whose reporting chain does not resolve ({e}); it may be seated on nothing"
    except Exception as e:  # noqa: BLE001
        return f"{address} is an agent whose reporting chain could not be read ({type(e).__name__})"

    def holds(holder: str) -> tuple:
        try:
            held = seats_of(holder) or {}
        except Exception as e:  # noqa: BLE001 — unread is never "held"
            return None, (f"could not read {holder}'s seats on this book ({type(e).__name__}); refusing rather "
                          f"than seating an agent on doubt")
        return (bool(held.get("writer")) if tier == "writer" else bool(held.get("reader") or held.get("writer"))), None

    if not machine_addresses:
        return (f"{address} is an agent: it is seated only where its person already is, and its person "
                f"{chain.person} has no active machine address (the root is never one) to hold a seat")
    person_ok = False
    for holder in machine_addresses:
        ok, why = holds(holder)
        if why:
            return why
        if ok:
            person_ok = True
            break
    if not person_ok:
        return (f"{address} is an agent: it is seated only where its person and every agent it reports to already "
                f"are, and its person {chain.person} holds no {tier} seat on this book on any active machine "
                f"address (the root and retired machines never count)")
    for holder in [a["address"] for a in chain.supervisors]:
        ok, why = holds(holder)
        if why:
            return why
        if not ok:
            return (f"{address} is an agent: it is seated only where its person and every agent it reports to "
                    f"already are, and the agent it reports to {holder} holds no {tier} seat on this book")
    return None
