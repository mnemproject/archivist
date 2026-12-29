"""The single acts that make a namespace, shared by `create_namespace` (which does them all in one call) and by a
design's steps (one per call). Each chain or ledger act here is ONE write."""
from __future__ import annotations

from typing import Any, Optional


def book_id(client: Any, channel: int) -> str:
    """The one book uuid a channel can have on this chain."""
    from content.book_id import book_uuid  # noqa: PLC0415
    return book_uuid(client.genesis_hash(), channel)


def save_key(stack: Any, paths: list) -> None:
    """Persist the keyring to every path, never dropping a key another process saved meanwhile."""
    if hasattr(stack, "save_keyring"):
        stack.save_keyring(*paths, verify=True)
    else:
        for p in paths:
            stack.keyring.save(p, merge=True)


def key_is_in(path: str, stack: Any, book: str) -> bool:
    """Does the keyring FILE at `path` hold the key this hand has for the book? False for another key too: the save that
    follows then refuses the conflict."""
    import os  # noqa: PLC0415

    from content.keyring import KeyRing  # noqa: PLC0415
    if not os.path.exists(path):
        return False
    ring = KeyRing.load(path)
    return book in ring.book_uuids() and ring.key_for(book) == stack.key_for(book)


def record_custody(stack: Any, custody: Any, book: str, *, signer: Any, committed_at: str) -> Any:
    """Say in the custody inventory WHERE the book's key is kept. Never the key."""
    return stack.register_encryption_key(book, signer=signer, committed_at=committed_at, inventory=custody,
                                         name=f"enckey-{book}", stored_on="custodian keyring")


def namespace_book_record(book: str, channel: int, path: str, *, parent: Optional[int], origin: str,
                          requester: Optional[str], status: str = "active") -> dict:
    """The ledger registration of a namespace's OWN book."""
    from physical.app_registry import build_book_registration  # noqa: PLC0415

    from ..tools.migration import NAMESPACE_BOOK_PROJECT  # noqa: PLC0415 — call-time (cycle)
    return build_book_registration(
        book, channel, NAMESPACE_BOOK_PROJECT, purpose="namespace", status=status, origin_request=origin,
        origin_requester=requester, namespace_channel=parent, role="namespace",
        description=f"the namespace book of {path} (ch{channel})")


def namespace_record(channel: int, book: str, path: str, *, parent: Optional[int], sealed: bool, origin: str,
                     requester: Optional[str], display: Optional[str], created_at: str) -> dict:
    """The ledger registration of a namespace."""
    from physical.app_registry import build_namespace_registration  # noqa: PLC0415
    return build_namespace_registration(channel, book, path, parent_channel=parent, sealed=sealed,
                                        origin_request=origin, created_at=created_at, display=display,
                                        origin_requester=requester)


def book_record_like(reg: dict, **changes: Any) -> dict:
    """`reg` rebuilt with `changes` and every other field it carries (its archive lifecycle and history included).
    A change to None drops the field."""
    from physical.app_registry import build_book_registration, project_id_of  # noqa: PLC0415
    keep = {k: reg.get(k) for k in ("purpose", "status", "name", "label", "description", "origin_request",
                                    "origin_requester", "namespace_channel", "role", "namespace_pending",
                                    "lifecycle", "history")}
    keep.update(changes)
    keep["purpose"], keep["status"] = keep["purpose"] or "", keep["status"] or "active"
    if keep["namespace_channel"] is not None:
        keep["namespace_pending"] = None               # the placement it was waiting for is being recorded
    return build_book_registration(reg["book_uuid"], int(reg["channel_id"]), project_id_of(reg), **keep)


def project_record_like(p: dict, *, namespace_channel: Optional[int]) -> dict:
    """The ledger's record of project `p` with the namespace it lives in changed, and every other field it carries."""
    from physical.app_registry import build_project, project_id_of  # noqa: PLC0415
    name = str(project_id_of(p))
    return build_project(name, p.get("display_name") or name, kind=p.get("kind") or "project",
                         status=p.get("status") or "active", owner=p.get("owner"), outcome=p.get("outcome"),
                         state=p.get("state"), name=p.get("name"), label=p.get("label"),
                         description=p.get("description"), namespace_channel=namespace_channel)


def namespace_record_like(reg: dict, **changes: Any) -> dict:
    """`reg` (a namespace registration) rebuilt with `changes` and every other field it carries."""
    from physical.app_registry import build_namespace_registration  # noqa: PLC0415
    keep = {k: reg.get(k) for k in ("parent_channel", "status", "origin_request", "created_at", "display",
                                    "origin_requester", "lifecycle", "history")}
    keep.update(changes)
    keep["status"] = keep["status"] or "active"
    path = keep.pop("path", reg["path"])
    return build_namespace_registration(int(reg["channel_id"]), reg["book_uuid"], path,
                                        sealed=bool(reg.get("sealed", False)), **keep)
