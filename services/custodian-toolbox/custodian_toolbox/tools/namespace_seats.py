"""`list_namespace_seats` — who sits in each department, read off the chain (organization plan O17).

O17 (decided 2026-12-07): there are no roles; the only access is the chain's seats. A department is a namespace
channel; the people in it are the ACTANTS (read and write) and LISTENERS (read) of that channel. Nothing is
inherited: a seat on a namespace channel is a seat on that channel only (the books below are seated just in time).

One call for the whole tree, so the console's org chart does not make one `list_book_access` per department.
READ ONLY. The namespace list is the LEDGER's active namespace registrations (as `list_namespaces` reads them);
the seats are the CHAIN's (as `list_book_access` reads them). A namespace whose seats cannot be read is listed with
`unreadable` and no seats, never as an empty department; the others are unaffected.

CACHED: the ledger's namespace registrations only, through `directory_cache.memo_by_root`, reused while the ledger
book's anchored root is unchanged (a namespace created, archived or retired anchors the ledger, so the next call
misses). The SEATS are never cached: they are chain state with no root to key on, and a seat is what a write's
permission rests on, so every call reads them live.
"""
from __future__ import annotations

from typing import Any, Optional

from .. import directory_cache
from ..registry import tool
from .reads import _ledger, _ns_channel, _raw


def _registrations(stack: Any, inv: Any) -> list:
    """The ledger's active namespace registrations, reused while its anchored root is unchanged. A ledger that
    names no book or channel (a test double, a bare stack) is read fresh."""
    book, channel = getattr(inv, "book_uuid", None), getattr(inv, "channel_id", None)
    if not book or not isinstance(channel, int) or channel <= 0:
        return inv.list_namespace_registrations()
    return directory_cache.memo_by_root(stack, book, channel, "namespace_registrations",
                                        inv.list_namespace_registrations,
                                        root_after=lambda: getattr(inv, "root_kuri", None))


@tool("list_namespace_seats")
def list_namespace_seats(ctx: Any, *, inventory_book_uuid: Optional[str] = None,
                         inventory_channel: Any = None) -> dict:
    """Every registered namespace (archived ones included, each row with its lifecycle), with its channel's actants
    and listeners. A RETIRED registration is not listed.

    This is an ACCESS read, not a browsing listing: archiving changes no seat (O17 R3, O10 as amended), so an
    archived namespace's actants can still write and its listeners still read. Hiding it would hide live access.
    Each row carries its `lifecycle` (active | archived) so a caller can mark it. The `include_archived` parameter
    R3 first gave this read was REMOVED (#1264): it no longer takes one.

    Emits `{"tool", "ledger", "namespaces": [{"path", "channel_id", "parent_channel", "sealed",
    "lifecycle", "actants": [ss58…], "listeners": [ss58…], "unreadable"?}]}`, sorted by path. A ledger that cannot
    be opened is the routed refusal `_ledger` gives."""
    from physical.archive_lifecycle import lifecycle_of  # noqa: PLC0415 — pure, lazy

    kind = "list_namespace_seats"
    _stack, inv, routed, stamp = _ledger(ctx, kind, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if routed:
        return routed
    try:
        mb = _raw(ctx).mnembook
    except AttributeError as exc:
        mb, no_chain = None, f"no chain client ({exc})"
    else:
        no_chain = None
    rows = []
    for reg in sorted(_registrations(_stack, inv), key=lambda n: str(n.get("path", ""))):
        cid = _ns_channel(reg.get("channel_id"))
        row = {"path": reg.get("path"), "channel_id": cid, "parent_channel": _ns_channel(reg.get("parent_channel")),
               "sealed": bool(reg.get("sealed")), "lifecycle": lifecycle_of(reg), "actants": [], "listeners": []}
        if reg.get("origin_request"):
            row["origin_request"] = reg["origin_request"]
        if no_chain:
            row["unreadable"] = no_chain
        elif cid is None or cid <= 0:
            row["unreadable"] = f"the registration names no channel ({reg.get('channel_id')!r})"
        else:
            try:
                row["actants"] = list(mb.channel_actants(cid))
                row["listeners"] = list(mb.channel_listeners(cid))
            except Exception as exc:  # noqa: BLE001 — one department unreadable never empties the chart
                row["actants"], row["listeners"] = [], []
                row["unreadable"] = f"the chain's seats for channel {cid} could not be read ({type(exc).__name__}: {exc})"
        rows.append(row)
    return {"tool": kind, "ledger": stamp, "namespaces": rows}
