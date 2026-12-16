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
    active). A key this hand holds is exempt from the standing, as in C1. A service identity with neither an
    address entry nor a B1 record (the mnembyte drive seat, any hand seat on another machine) is "absent", and
    routed;
  * the namespace channel's ACTANT set, from the chain (`stack.mnembook.channel_actants(ns_ch)`), the way the
    governor check and the grant tools read seats.

and hands them to the pure rule `physical.policy.placement_refusal`: a person who is an actant of the namespace's
own channel is placed; a listener, an agent (never an actant of a namespace channel, plan Q2) or anyone else is
routed — unless D13's project bridge holds for a PERSON, until projects go (O17 R4). Until then the bridge also
admits a project-member person who is only a listener of the namespace, or holds no seat there; it never admits an
agent. FAIL-CLOSED throughout: a read that cannot be made is a refusal, never a pass."""
from __future__ import annotations

from typing import Any, Callable, Optional


def read_requester_directory(stack: Any, requester: str, deployment: Optional[dict], *,
                             hand: Any = frozenset()) -> tuple:
    """`(standing, records)` for `requester` in the deployment's identity directory.

    `records`: `content.directory_machine.directory_records(book, addresses=[requester])` (every machine and agent
    record, plus the requester's own entries), or None when there is no directory or it cannot be read — which
    `requester_holder_kind` answers as "agent".
    `standing`: None when the deployment names no directory, or `requester` is a key in `hand` (exempt, as in C1).
    Otherwise, for a PERSON (`requester_holder_kind`), `restore.read_directory_status` — "active" / "absent" / a
    status, or None for a directory without per-address status; for an AGENT, `agent_directory_standing` over the
    records, with the person's standing read the same way. Records that cannot be read give an agent standing of
    "unreadable". A standing read failure RAISES (the caller routes)."""
    if not isinstance(deployment, dict) or not isinstance(deployment.get("directory_databook"), dict):
        return None, None
    from physical.policy import agent_directory_standing, requester_holder_kind  # noqa: PLC0415

    from .tools.onboarding import _open_loaded  # noqa: PLC0415
    from .tools.restore import read_directory_status  # noqa: PLC0415

    records: Optional[list] = None
    try:
        from content.directory_machine import directory_records  # noqa: PLC0415
        d = deployment["directory_databook"]
        db = _open_loaded(stack, str(d["uuid"]), int(d["channel"]))
        records = list(directory_records(db, addresses=[requester]))
    except Exception:  # noqa: BLE001 — unreadable records: the kind falls to "agent" (capped), never "person"
        records = None
    if requester in set(hand or ()):
        return None, records
    genesis = deployment.get("genesis")
    if not genesis:
        genesis = stack.mnembook.genesis_hash()

    def standing_of(address: str) -> Any:
        return read_directory_status(stack=stack, address=address, deployment=deployment, genesis=str(genesis))

    if requester_holder_kind(records, requester) == "person":
        return standing_of(requester), records
    if records is None:
        return "unreadable", None
    return agent_directory_standing(records, requester, standing_of), records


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
    no directory entry by nature — its "absent" standing is not a bar (any other standing still routes). Both are
    REMOVED BY R4."""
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
