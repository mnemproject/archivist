"""Who may SEND through the post office's agent lane (organization plan D3, gate B2).

The plan says a send is "signed by the sending ACTANT": a signing key alone is free to mint, so the door also
requires the signer to be KNOWN on this chain. This module is the resolver the endpoint is handed
(`create_app(known_sender=...)`); it never guesses:

  * an ACTIVE 1.x actant record in the directory whose address (or one of its `addresses`) is the signer — a
    person;
  * an ACTIVE B1 machine (`/ytypes/machine/` with status active) one of whose ACTIVE addresses (`addresses[]`, or a
    1.0.0 record's `machine_address`; `content.directory_machine.machine_addresses_of`) is the signer;
  * an ACTIVE B1 agent (`/ytypes/agent_identity/` active, on an active machine) whose `address` is the signer;
  * a 2.0 address entry (`/ytypes/address/`) naming a person (`person`, 2.3.0) or an actant (`actant`: either link,
    or both, counts), with no status other than active;
  * a REGISTERED SEAT the caller names (e.g. the custodian's own seats).

A machine found in both path families (`/actants/` and `/people/`) is one record, merged to its most restrictive
reading by the record source (`content.directory_machine.directory_records`). Addresses compare by public key (`content.directory_machine.address_key`), so any spelling of a known key is
known. A record source that raises propagates (the endpoint answers 503: fail closed)."""
from __future__ import annotations

from typing import Any, Callable, Iterable


def known_in_directory(records: Iterable[dict], address: str, *, seats: Iterable[str] = ()) -> bool:
    from content.directory_machine import (ADDRESS_YTYPE, AGENT_IDENTITY_YTYPE, MACHINE_YTYPE, address_key,
                                          machine_addresses_of)
    from content.directory_actant import ACTANT_YTYPE

    want = address_key(address)
    if want.startswith("raw:"):
        return False                                       # not a decodable key: never known
    if any(address_key(s) == want for s in seats or ()):
        return True
    records = [r for r in (records or ()) if isinstance(r, dict)]
    active_machines = {(r.get("person"), r.get("machine")) for r in records
                       if r.get("ytype") == MACHINE_YTYPE and r.get("status") == "active"}
    for r in records:
        y = r.get("ytype")
        if y == ACTANT_YTYPE and isinstance(r.get("address"), str) and r.get("status", "active") == "active":
            others = r.get("addresses") if isinstance(r.get("addresses"), list) else []
            if any(address_key(a) == want for a in [r["address"], *others] if isinstance(a, str)):
                return True
        elif y == MACHINE_YTYPE and r.get("status") == "active":
            if any(address_key(a) == want for a in machine_addresses_of(r, active_only=True)):
                return True
        elif y == AGENT_IDENTITY_YTYPE and r.get("status") == "active" \
                and (r.get("person"), r.get("machine")) in active_machines:
            if address_key(r.get("address")) == want:
                return True
        elif y == ADDRESS_YTYPE and (r.get("person") or r.get("actant")) and r.get("status", "active") == "active":
            if address_key(r.get("address")) == want:
                return True
    return False


class DirectorySenderResolver:
    """`resolver(address) -> bool` over a record source (`load_records()`, e.g. the directory book's
    `content.directory_machine.directory_records`) and the registered seats (`seats()`)."""

    def __init__(self, load_records: Callable[[], Iterable[dict]],
                 seats: Callable[[], Iterable[str]] = lambda: ()) -> None:
        self._load = load_records
        self._seats = seats

    def __call__(self, address: Any) -> bool:
        if not isinstance(address, str):
            return False
        return known_in_directory(self._load(), address, seats=self._seats())


__all__ = ["known_in_directory", "DirectorySenderResolver"]
