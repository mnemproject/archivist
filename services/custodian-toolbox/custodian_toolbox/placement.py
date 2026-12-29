"""A STANDING RULE's book placement in a namespace, decided by CHAIN SEAT (organization build plan §4 A3, reworked
by O17 R1: roles are gone, the only access is the chain's actant / listener seats).

`create_book` calls `standing_placement_refusal` when the autoapprover fulfils it (`own_namespace_only`), after the
namespace is resolved and the project-membership gate passed, and BEFORE anything is written. It reads, and only
reads:

  * the requester's KIND and STANDING in the identity directory (`read_requester_directory`), when a directory is
    configured for placement (the autoapprover's `AUTOAPPROVER_PLACEMENT_DEPLOYMENT`; none → the standing is not
    consulted). The kind comes from the directory's machine / agent_identity records (B1) through
    `physical.policy.requester_holder_kind`, which answers "person" only for an address the directory positively
    lists as a person's — an unreadable or ambiguous answer is "agent", the capped kind. A PERSON's standing is
    the 2.0 directory's (`restore.read_directory_status`, C1's reader); an AGENT's comes from B1's records
    (`physical.policy.agent_directory_standing`: its record active, on an active machine, under a person who is
    active) and from its own row, when it has one. A key this hand holds needs no entry, as in C1, but one the
    directory does name is held to it. A service identity with neither an address entry nor a B1 record (the mnembyte
    drive seat, any hand seat on another machine) is "absent", and routed. "absent" is ONLY that: an address some record names, but whose standing cannot be read from it, is
    `UNSETTLED`, one that a live machine of someone else's lists is `CONTESTED`, and a directory whose model keeps no
    standing is `NO_STANDING`; all three are routed;
  * the namespace channel's ACTANT set, from the chain (`stack.mnembook.channel_actants(ns_ch)`), the way the
    governor check and the grant tools read seats.

and hands them to the pure rule `physical.policy.placement_refusal`: a person who is an actant of the namespace's
own channel is placed; a listener, an agent (never an actant of a namespace channel, plan Q2) or anyone else is
routed — unless D13's project bridge holds for a PERSON, until projects go (O17 R4). Until then the bridge also
admits a project-member person who is only a listener of the namespace, or holds no seat there; it never admits an
agent. FAIL-CLOSED throughout: a read that cannot be made is a refusal, never a pass."""
from __future__ import annotations

from typing import Any, Callable, Optional

#: Standings that are never "active". The directory's model keeps no per-address status (`directory_model` "actant-1",
#: or "none" beside a directory book), so whether someone in it was revoked cannot be told.
NO_STANDING = "of no recorded standing"
#: A record names the address, but it has no active standing of its own: a retired machine's address, or one with no row
#: in its person's identity (a live machine's too).
UNSETTLED = "listed, but with no active standing of its own,"
#: A live machine lists the address and names someone else as its owner: two people claim it, so it speaks for neither.
CONTESTED = "of contested ownership"


def _on_anothers_machine(open_people: Callable[[], Any], records: list, address: str) -> bool:
    """True when a LIVE machine lists `address` as active and is not wholly that of the person the directory binds the
    address to (for an agent with no row of its own, its record's person). `open_people()` is the identity directory,
    opened only when there is such a machine.

    A machine is its OWNER's (`seat_keys.owned_by`), and `person` is only the key it is filed under. The key must lead
    to this person too, whatever its own status (a revoked first address still does). `seat_keys.identity_refusal` asks
    the same two things, so its `machine_claimed_twice` is never an active standing here."""
    from content import directory_machine as dm  # noqa: PLC0415

    from .tools.directory_address_kind import canonical  # noqa: PLC0415
    from .tools.seat_keys import owned_by  # noqa: PLC0415

    def handle_at(a: Any) -> Optional[str]:
        key = canonical(a)
        row = people.resolve(key) if key else None
        return row["handle"] if row else None

    live = [m for m in records if isinstance(m, dict) and m.get("ytype") == dm.MACHINE_YTYPE
            and any(dm.same_address(a, address) for a in dm.machine_addresses_of(m, active_only=True))]
    if not live:
        return False
    people = open_people()
    mine = handle_at(address) or next((handle_at(r.get("person")) for r in records if isinstance(r, dict)
                                       and r.get("ytype") == dm.AGENT_IDENTITY_YTYPE
                                       and dm.same_address(r.get("address"), address)), None)

    # two machines filed under two keys are two claims, as in `seat_keys`, even when one person owns both
    return len({str(m.get("person")) for m in live}) != 1 or not all(
        handle_at(m.get("person")) == mine and owned_by(people, m, mine) for m in live)


def read_requester_directory(stack: Any, requester: str, deployment: Optional[dict], *,
                             hand: Any = frozenset()) -> tuple:
    """`(standing, records)` for `requester` in the deployment's identity directory.

    `records`: `content.directory_machine.directory_records(book, addresses=[requester])` (every machine and agent
    record, plus the requester's own entries), or None when there is no directory or it cannot be read — which
    `requester_holder_kind` answers as "agent".
    `standing`: None ONLY when the deployment names no directory, or `requester` is a key in `hand` that no record names
    (the custodian's own keys need no entry, as in C1; one the directory does name is held to its standing, because a
    revoked person is still a "person").
    Otherwise, for a PERSON (`requester_holder_kind`), `restore.read_directory_status` — "active" / "absent" / a
    status, or `NO_STANDING` where that answers None (a directory without per-address status: a missing standing is
    a refusal here, though a restore passes it); for an AGENT, `agent_directory_standing` over the records, with the
    person's standing read the same way, and the agent's OWN row too when it has one (`revoke_access` marks it there);
    an agent whose own entry leads to no row is `UNSETTLED`.
    "absent" means no record read here names the address, under any spelling of its key: one that is named is
    `UNSETTLED` instead. An "active" one is `CONTESTED` when a live machine of someone else's lists the address
    (`_on_anothers_machine`). Records that cannot be read (or an entry of the address's that does not name it) give
    "unreadable", for a key in `hand` too. A standing read failure RAISES (the caller routes)."""
    if not isinstance(deployment, dict) or not isinstance(deployment.get("directory_databook"), dict):
        return None, None
    from physical.policy import agent_directory_standing, directory_names, requester_holder_kind  # noqa: PLC0415

    from .tools.directory_address_kind import _people, canonical  # noqa: PLC0415
    from .tools.onboarding import _open_loaded  # noqa: PLC0415
    from .tools.restore import read_directory_status  # noqa: PLC0415

    records: Optional[list] = None
    try:
        from content.directory_identity import address_path  # noqa: PLC0415
        from content.directory_machine import ADDRESS_YTYPE, directory_records  # noqa: PLC0415
        d = deployment["directory_databook"]
        db = _open_loaded(stack, str(d["uuid"]), int(d["channel"]))
        key = canonical(requester)
        records = list(directory_records(db, addresses=[requester, key]))
        has_entry = any(r.get("ytype") == ADDRESS_YTYPE and r.get("address") == key for r in records)
        if key and db.has_path(address_path(key)) and not has_entry:
            raise ValueError("the address's own entry does not name it")
    except Exception:  # noqa: BLE001 — unreadable records: the kind falls to "agent" (capped), never "person"
        records = None
    if records is None:
        return "unreadable", None
    if not directory_names(records, requester):
        return (None if requester in set(hand or ()) else "absent"), records
    genesis = deployment.get("genesis")
    if not genesis:
        genesis = stack.mnembook.genesis_hash()

    def standing_of(address: str) -> Any:
        got = read_directory_status(stack=stack, address=address, deployment=deployment, genesis=str(genesis))
        return NO_STANDING if got is None else got

    standing = standing_of(requester)
    # an agent needs no row of its own, but an ENTRY that leads to no row is broken: its row may stand revoked elsewhere
    if requester_holder_kind(records, requester) != "person" and (
            standing == "active" or (standing == "absent" and not has_entry)):
        standing = agent_directory_standing(records, requester, standing_of)
    if standing == "active" and _on_anothers_machine(
            lambda: _people(db, {**deployment, "genesis": str(genesis)}), records, requester):
        return CONTESTED, records
    # named, so never "absent": that is the drive exemption's "the directory says nothing of it"
    return (UNSETTLED if standing == "absent" else standing), records


def configured_drive_seat(deployment: Optional[dict]) -> Optional[str]:
    """The deployment's own CONFIGURED drive identity, for the D13 bridge's drive exemption (REMOVED BY R4): this
    hand's `MNEM_DRIVE_SEAT` (what `drive.py` and `_writer_refusal` check the drive seat against) and/or the
    deployment's `drive_seat` (what `revocation` protects). None when neither is set, or when the two are set and
    name different addresses (fail-closed: no exemption on a doubtful configuration). Never from a request."""
    import os  # noqa: PLC0415
    env = (os.environ.get("MNEM_DRIVE_SEAT") or "").strip()
    dep = deployment.get("drive_seat") if isinstance(deployment, dict) else None
    dep = dep.strip() if isinstance(dep, str) else ""
    if env and dep:
        from physical.policy import is_configured_drive_seat  # noqa: PLC0415
        return env if is_configured_drive_seat(dep, env) else None
    return env or dep or None


def standing_placement_refusal(stack: Any, *, ns_ch: int, requester: str, project: Optional[dict],
                               deployment: Optional[dict] = None,
                               requester_directory: Optional[Callable[[str], tuple]] = None,
                               hand: Any = frozenset()) -> Optional[str]:
    """None when a standing rule may place the book in the namespace on channel `ns_ch`, else the routed reason.
    Reads only. `requester_directory(requester) -> (standing, records)` is a seam (default
    `read_requester_directory` over `deployment`, with `hand` the keys this hand holds).
    The configured drive identity (`configured_drive_seat`) is handed to the bridge's drive exemption, and — having
    no directory entry by nature — its "absent" standing (no record names it) is not a bar; any other standing still
    routes. Both are REMOVED BY R4."""
    from physical.policy import (ChainUnreadable, is_configured_drive_seat, placement_refusal,  # noqa: PLC0415
                                 requester_holder_kind)

    # 1 · the directory: standing (a failure routes) and kind (a failure is "agent")
    try:
        if requester_directory is not None:
            standing, records = requester_directory(requester)
        else:
            standing, records = read_requester_directory(stack, requester, deployment, hand=hand)
    except Exception as exc:  # noqa: BLE001
        return f"could not read the identity directory for {requester} ({type(exc).__name__}); the custodian " \
               f"decides by hand"
    holder_kind = requester_holder_kind(records, requester)
    drive = configured_drive_seat(deployment)                  # the drive exemption, REMOVED BY R4
    if standing == "absent" and is_configured_drive_seat(requester, drive):
        standing = None                   # a service identity has no directory entry; the bridge decides

    # 2 · the namespace channel's actants, from the chain (a failed read is handed on as the refusal it is)
    try:
        actants: Any = list(stack.mnembook.channel_actants(int(ns_ch)) or [])
    except Exception as exc:  # noqa: BLE001
        actants = ChainUnreadable(f"{type(exc).__name__}")

    # 3 · the pure rule
    return placement_refusal(ns_ch, requester, project, holder_kind=holder_kind, actants=actants,
                             directory_status=standing, drive_seat=drive)
