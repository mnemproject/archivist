"""Preservation lifecycle ops (Phase 4b–4e) — the verbs the operator gains over the durable media that
hold a book's bytes, all driven by the one fact a mnembook gives us: the `root_kuri` is the Merkle root
over the whole content tree, so a full book *is* one address and a full-book copy is verifiable by one
hash (copy every blob reachable from the root, re-derive, compare).

The ops act on an `PrincipalBook` (the persisted storage records — Phase 3) plus the `ContentStore`s that
ARE the media:

- **verify_fixity** (4b) — re-derive a book's tree from its medium against the storage record's
  `fixity_anchor`; stamp `last_verified` on success, flag bit-rot otherwise. Never stamps a rotting copy.
- **replicate_book** (4c) — copy a book by root to another medium and record the REPLICA (an
  `identity:replicates` edge → the source). Content-addressed ⇒ the copy self-verifies; replica count +1.
- **migrate_book** (4d) — copy → verify the destination re-derives the root → only THEN release the
  source (`content.safe_migrate`); promote the destination record, decommission the source. The
  load-bearing invariant: the last copy is never dropped before the new one verifies.
- **set_storage_status** (4e) — flip a medium online↔offline (a new storage-record version). Offline
  stays findable via the `spatial:within` location chain (the record + its edges remain).

Every state change files a NEW immutable version of the storage record (a new kuri, the current pointer
advances) — never a mutation in place — and goes through `PrincipalBook.put_asset` (the closed-predicate +
function-determines-folder gates). Content imports are lazy, mirroring `accession.py`, so the `physical`
package keeps no module-load dependency on the content service.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

STORED_ON = "custody:storedOn"          # storage record → the book whose bytes the medium holds
REPLICATES = "identity:replicates"      # replica record → the source record it copies (authoritative dir)

_ROT_MSG = ("bit-rot: the medium failed fixity (a referenced blob is missing or corrupt) — restore from "
            "a healthy replica; do NOT release this copy")
_OK_MSG = "fixity verified: the medium re-derives the book root intact"


@dataclass(frozen=True)
class FixityResult:
    """The outcome of a fixity check on one medium. `intact` is True only when every kuri reachable from
    the `fixity_anchor` is present + re-hashes correctly on the medium — AND, when the check ran
    chain-aware (a `chain` was passed), the policy-aware `verify_book` verdict is clean too; then
    `last_verified` carries the stamp written as a new storage-record version. On bit-rot `intact` is
    False, `missing` names what the medium could not re-derive, `last_verified` is None (a rotting copy
    is never marked fresh), and `message` says restore-from-a-replica. `policy_report` is the
    `content.verify_book.VerifyBookReport` when the chain-aware pass ran, else None."""

    accession_number: str
    fixity_anchor: str
    intact: bool
    missing: list[str]
    last_verified: Optional[str]
    message: str
    policy_report: Optional[Any] = None


def _stored_on_target(record: dict) -> Optional[str]:
    """The book this medium holds — the `custody:storedOn` edge target carried on the storage record."""
    for edge in record.get("graph", []) or []:
        if edge.get("predicate") == STORED_ON:
            return edge.get("yobj")
    return None


def verify_fixity(inventory: Any, accession_number: str, store: Any, *, signer: Any,
                  last_verified: str, home_book_uuid: Optional[str] = None,
                  chain: Any = None, channel_id: Any = None,
                  book_policy: Optional[dict] = None) -> FixityResult:
    """Re-derive the book from `store` (the medium) and check it against the storage record's `fixity_anchor`.
    The check is `verify_present(store, manifest(store, root_kuri=anchor, home_book_uuid=...))` — empty ⇒
    complete + intact (content-addressing makes re-derivation == verification). On success, stamp
    `last_verified` by filing a NEW version of the storage record. On any missing/corrupt blob, return a
    bit-rot signal and stamp NOTHING. Pass `last_verified` explicitly (the caller owns the clock).

    **Pass `home_book_uuid` for a CONTENT book** so the check is CONTENT-AWARE — the manifest ALSO includes
    each native leaf's sealed `source.ypath` media blob (the actual bytes), so `intact` means the CONTENT
    survived, not merely the folder/leaf structure. WITHOUT it (the default) the check is structure-only, and a
    media book whose bytes were never copied would still read `intact` (the 530 MB → 23 KB trap). Omit it only
    for an index/shortcut book (whose bytes live in another book).

    **Pass `chain` + `channel_id` for a POLICY-AWARE pass** (docs/channel-commit-policy.md §verification):
    after the store fixity holds, the ONE `content.verify_book` entrypoint runs too — so "verified" means
    the same thing here as at the integrity watcher. When the record's anchor IS the live chain root the
    full per-tier verdict runs (Content/Detailed manifest completeness, head linkage) against the MEDIUM's
    store; when the anchor is an older snapshot, the snapshot's own root must still be chain-attested
    (arikuris are append-only — a root the chain never anchored is not a preserved book state). Requires
    the medium to hold the commit chain (`replicate` with `history_head`) for the full live verdict; a
    structure-only replica fails `head_linkage` — that failure is REAL (the medium cannot prove its
    history). `book_policy` is the decrypted `/policy/commit` residue when the caller holds the book key
    (exempts `path_overrides`). Opt-in: with `chain=None` the check is exactly the store fixity above."""
    from content.replicate import manifest, verify_present
    from content.store import ContentError

    record = inventory.get_asset(accession_number)
    anchor = record.get("fixity_anchor")
    if not anchor:
        raise ValueError(f"storage record {accession_number!r} has no fixity_anchor to verify against")

    try:
        kuris = manifest(store, root_kuri=anchor, home_book_uuid=home_book_uuid)
        missing = sorted(verify_present(store, kuris))
    except ContentError:
        # the closure can't even be built — an interior folder yObj (or the root) is absent/corrupt
        return FixityResult(accession_number, anchor, intact=False, missing=[anchor],
                            last_verified=None, message=_ROT_MSG)
    if missing:
        return FixityResult(accession_number, anchor, intact=False, missing=missing,
                            last_verified=None, message=_ROT_MSG)

    report = None
    if chain is not None and channel_id is not None:
        report = _verify_policy(chain, store, int(channel_id), anchor,
                                book_uuid=home_book_uuid or "", book_policy=book_policy)
        if not report.ok:
            kinds = sorted({v["kind"] for v in report.violations})
            return FixityResult(
                accession_number, anchor, intact=False,
                missing=sorted({k for v in report.violations for k in v.get("kuris", ())}),
                last_verified=None, policy_report=report,
                message=(f"policy verification failed ({', '.join(kinds)}): the medium re-derives its "
                         f"tree but the chain-declared invariants do not hold — see policy_report"))

    inventory.put_asset(accession_number, {**record, "last_verified": last_verified}, signer=signer)
    return FixityResult(accession_number, anchor, intact=True, missing=[],
                        last_verified=last_verified, message=_OK_MSG, policy_report=report)


def _verify_policy(chain: Any, store: Any, channel_id: int, anchor: str, *,
                   book_uuid: str, book_policy: Optional[dict]) -> Any:
    """The chain-aware half of a fixity pass: the full live `verify_book` verdict when the medium is AT
    the live root, else the snapshot check — the anchored history is append-only, so an older medium is
    healthy iff its own root is (still) chain-attested and its tree re-derives (checked by the caller)."""
    from content.verify_book import VerifyBookReport, verify_book

    live_root = chain.channel_custodian_metadata(channel_id)
    if live_root == anchor:
        return verify_book(chain, store, channel_id, book_uuid=book_uuid, book_policy=book_policy)
    report = VerifyBookReport(channel_id=int(channel_id), book_uuid=book_uuid,
                              granularity="", anchored_root=live_root)
    has = getattr(chain, "has_arikuri", None)
    if has is None:
        report.checked["snapshot_root_attested"] = "skipped: chain exposes no arikuri read"
    elif has(anchor, channel_id):
        report.checked["snapshot_root_attested"] = ("ok: medium predates the live root "
                                                    f"{live_root}; its own root is chain-attested")
    else:
        report.violate("snapshot_root_attested",
                       f"the medium's root {anchor} was never anchored on channel {channel_id} — "
                       f"not a preserved state of this book", [anchor])
    return report


@dataclass(frozen=True)
class ReplicaResult:
    """The outcome of a replication: the new replica's accession number, the source it copies, the content
    `ReplicationReport` (so the caller sees how many kuris were copied / verified), and whether the
    destination is complete. `complete` True ⇒ the replica self-verified ⇒ replica count +1."""

    accession_number: str
    source_accession: str
    report: Any
    complete: bool
    # The ATTESTED half (see `replicate_book`): whether the chain-attested kuris — the media and chunks a
    # SEALED record names by address, which no tree walk reaches — were copied and verified present.
    # `media_verified=False` on a content book means `complete` is False, and `media_note` says why.
    media_verified: Optional[bool] = None
    media_note: str = ""
    attested_report: Any = None


def _place_within(inventory: Any, *, signer: Any, within: Optional[str],
                  location: Optional[dict]) -> Optional[str]:
    """If a built `location` yObj is given, file it first and return its permalink as the `within` target;
    otherwise pass `within` through. Mirrors `accession.accession`'s placement step."""
    if location is not None:
        loc_uuid = location["uuid"]
        inventory.put_asset(loc_uuid, location, signer=signer)
        return inventory.permalink(loc_uuid)
    return within


def replicate_book(inventory: Any, *, source_accession: str, src_store: Any, dest_store: Any,
                   dest_storage_kind: str, signer: Any, root_kuri: Optional[str] = None,
                   home_book_uuid: Optional[str] = None,
                   dest_serial_number: Optional[str] = None, within: Optional[str] = None,
                   location: Optional[dict] = None, status: str = "online",
                   chain: Any = None, channel_id: Optional[int] = None,
                   arikuris: Optional[list] = None, key: Optional[bytes] = None,
                   **dest_kwargs: Any) -> ReplicaResult:
    """Copy a book (by its `root_kuri`) from `src_store` to `dest_store` and record the destination as a
    REPLICA in the inventory book. The copy is content-addressed, so it self-verifies (`replicate` returns
    `complete`); the replica record is `online` with the SAME `fixity_anchor`, the destination medium's own
    identity (`dest_serial_number` / cloud `**dest_kwargs`), the book it holds carried over from the source
    (`custody:storedOn`), and an `identity:replicates` edge → the source record (the one authoritative
    direction). Replica count +1. `root_kuri` defaults to the source record's fixity anchor.

    **Pass `home_book_uuid` for a CONTENT book** so the copy is CONTENT-AWARE — `replicate` then also copies
    each native leaf's sealed `source.ypath` media blob, and `complete` means the BYTES were copied, not just
    the folder/leaf structure (without it a media book copies structure-only and still reports `complete` —
    the 530 MB → 23 KB trap). Omit it only for an index/shortcut book (whose bytes live in another book).

    **The ATTESTED media** (`chain` + `channel_id`, or an explicit `arikuris`). A preservation-model record
    is SEALED, so the media and chunk kuris it names by address sit inside ciphertext and no tree walk —
    content-aware or not — reaches them; `replicate` copied the record and reported `complete` without its
    bytes. They are attested on the channel, so the chain's arikuri set is the complete list, and this
    copies (child-first, `sync_attested`) and then VERIFIES every one at the destination.

    **FAIL-CLOSED FOR A CONTENT BOOK.** This is the copy an archive-then-decommission trusts, so with
    `home_book_uuid` set, `complete` is True only when the attested set was obtained AND every attested
    kuri is verified present at the destination. No `chain`/`arikuris`, a listing that raised (a relay
    client), or an attested kuri the source could not produce → `complete=False`, `media_verified=False`,
    and `media_note` says which. An index book (no `home_book_uuid`) keeps the old meaning unless an
    attested set is supplied."""
    from content.replicate import (attested_coverage_error, commit_policy_unknown, list_attested,
                                   sync_attested, unattested_media_reason, verify_present)
    from content.replicate import replicate as _replicate
    from content.storage import build_storage

    source = inventory.get_asset(source_accession)
    anchor = source.get("fixity_anchor")
    root = root_kuri or anchor
    if not root:
        raise ValueError(f"source storage record {source_accession!r} has no root to replicate")

    report = _replicate(src_store, dest_store, root_kuri=root, home_book_uuid=home_book_uuid)

    note = ""
    media_verified: Optional[bool] = None
    thin = (unattested_media_reason(chain, channel_id)
            if home_book_uuid is not None and chain is not None and channel_id is not None else None)
    if thin:                                        # a content book on a Minimal channel: unverifiable
        arikuris, note, media_verified = None, thin, False
    elif arikuris is None and chain is not None and channel_id is not None:
        arikuris, note = list_attested(chain, channel_id, book=home_book_uuid, covers=root)
        if arikuris is None:
            media_verified = False                  # asked for the attested set and could not get it
    elif arikuris is None and home_book_uuid is not None:
        note = "no chain/channel_id or arikuris given: the attested media could not be listed"
    elif arikuris is not None:
        cov = attested_coverage_error(arikuris, root)
        if cov:                                     # a given set that is not this book's: fail closed
            arikuris, note, media_verified = None, cov, False
    if arikuris is not None and home_book_uuid is not None:
        # a file whose record DECLARES a chunked layout has only its manifest on chain; its chunks come from
        # the declaration, read with the book key (docs/flat-commit-fee-plan.md). Without the key that cannot
        # be done, and the replica is NOT called complete on the chain's list alone.
        from content.completeness import with_declared
        arikuris, keyless = with_declared(src_store, root, arikuris, key=key, channel_id=channel_id,
                                          book_uuid=home_book_uuid)
        if keyless:
            note, media_verified = keyless, False
    attested = None
    if arikuris is not None:
        attested = sync_attested(src_store, dest_store, arikuris, home_book_uuid=home_book_uuid,
                                 book=home_book_uuid)
        # A full integrity READ of each attested kuri at the destination (malformed entries were skipped
        # unread by the pass and are not blobs anyone holds, so they are not part of the check).
        still = verify_present(dest_store, [k for k in dict.fromkeys(a for a in arikuris
                                                                     if isinstance(a, str))
                                            if _content_address(k)])
        keyless = media_verified is False                # set above: declarations could not be read
        media_verified = not still and not attested.unavailable and not keyless
        missing = sorted(set(still) | set(attested.unavailable))
        if missing:
            note = (f"{len(missing)} attested kuri(s) not verified at the destination "
                    f"(first: {missing[0]})" + (f"; {note}" if keyless and note else ""))
    elif home_book_uuid is not None:
        media_verified = False
    if not note and home_book_uuid is not None:
        note = commit_policy_unknown(chain) or ""     # verified, but a Minimal channel was not ruled out
    complete = bool(report.complete) and media_verified is not False

    # AN INCOMPLETE COPY IS NOT FILED AS A LIVE REPLICA. `online` with the book's fixity anchor is what the
    # inventory counts as a live copy, and a decommission trusts that count; a copy missing its media (or
    # any of its tree) is filed `offline` — the existing vocabulary's "not serving" — with a description
    # that says it is an INCOMPLETE, unverified copy and why, so it can never be mistaken for one.
    record_status = status if complete else "offline"
    if not complete:
        why = note or f"{len(report.missing)} tree kuri(s) missing at the destination"
        dest_kwargs = {**dest_kwargs, "description": f"INCOMPLETE replica — not a verified copy: {why}"}
    within = _place_within(inventory, signer=signer, within=within, location=location)
    replica = build_storage(dest_storage_kind, status=record_status, fixity_anchor=anchor,
                            stores=_stored_on_target(source), within=within,
                            replicates=inventory.permalink(source_accession),
                            serial_number=dest_serial_number, **dest_kwargs)
    suid = replica["uuid"]
    inventory.put_asset(suid, replica, signer=signer)
    return ReplicaResult(accession_number=suid, source_accession=source_accession,
                         report=report, complete=complete, media_verified=media_verified,
                         media_note=note or "", attested_report=attested)


def _content_address(kuri: str) -> bool:
    from content.replicate import _valid_attested
    return _valid_attested(kuri)


@dataclass(frozen=True)
class MigrationResult:
    """The outcome of a migration (a verified copy + a release). `done` is True only when the destination
    verified complete AND the source was then released — only then is `dest_accession` the new live record
    and the source demoted to `decommissioned`. If the destination was incomplete, `done` is False,
    `dest_accession` is None, `blocked` names what couldn't be verified, and NOTHING was released or
    re-recorded — the source copy + its record stay whole (the last copy is never dropped)."""

    source_accession: str
    dest_accession: Optional[str]
    report: Any
    done: bool
    blocked: list[str]
    refused: str = ""     # why the migration refused before copying (a content book with no attested list)


def migrate_book(inventory: Any, *, source_accession: str, src_store: Any, dest_store: Any,
                 dest_storage_kind: str, signer: Any, root_kuri: Optional[str] = None,
                 dest_serial_number: Optional[str] = None, within: Optional[str] = None,
                 location: Optional[dict] = None, status: str = "online",
                 decommissioned_status: str = "decommissioned",
                 home_book_uuid: Optional[str] = None, chain: Any = None,
                 channel_id: Optional[int] = None, arikuris: Optional[list] = None,
                 key: Optional[bytes] = None, **dest_kwargs: Any) -> MigrationResult:
    """Move a book from `src_store` to `dest_store`: copy → verify the destination re-derives the root →
    only THEN release the source (`content.safe_migrate`). On success, file the destination as the live
    storage record and demote the source to `decommissioned`. If the destination can't be verified
    complete, `safe_migrate` releases NOTHING and this records NOTHING — the source copy and its record
    stay whole (the load-bearing invariant: the last copy is never dropped before the new one verifies).
    `root_kuri` defaults to the source record's fixity anchor.

    **A CONTENT book (`home_book_uuid`) migrates its ATTESTED media too, or not at all.** A sealed
    preservation-model record names its media and chunks inside ciphertext, so the tree copy cannot see
    them, and a move used to delete the records from the source while their media stayed on a medium this
    then marked decommissioned. Pass `chain` + `channel_id` (or `arikuris`): the attested set is copied
    child-first and verified at the destination BEFORE anything is released, and any unverified attested
    kuri blocks every delete. If the set cannot be listed (no chain given, or the read raised — a relay
    client), the migration REFUSES: nothing copied, nothing deleted, nothing re-recorded, and
    `MigrationResult.refused` says why."""
    from content.migrate import safe_migrate
    from content.replicate import attested_coverage_error, list_attested, unattested_media_reason
    from content.storage import build_storage

    source = inventory.get_asset(source_accession)
    anchor = source.get("fixity_anchor")
    root = root_kuri or anchor
    if not root:
        raise ValueError(f"source storage record {source_accession!r} has no root to migrate")

    note = ""
    # Asked for (a content book, a chain, or an explicit set) ⇒ REQUIRED: `safe_migrate` then refuses on no
    # set AND on a set that does not cover the anchored root (an empty listing, the wrong channel_id).
    wants = home_book_uuid is not None or chain is not None or arikuris is not None
    thin = (unattested_media_reason(chain, channel_id)
            if home_book_uuid is not None and chain is not None and channel_id is not None else None)
    if thin:                                        # a content book on a Minimal channel: refuse
        arikuris, note = None, thin
    elif arikuris is None and chain is not None and channel_id is not None:
        arikuris, note = list_attested(chain, channel_id, book=home_book_uuid, covers=root)
    elif arikuris is None and home_book_uuid is not None:
        note = ("no chain/channel_id or arikuris given: a content book's attested media cannot be listed, "
                "so it cannot be verified at the destination")
    if (arikuris is not None and home_book_uuid is not None and not note
            and attested_coverage_error(arikuris, root) is None):   # a set that is not this book's refuses
        # in safe_migrate with its own reason; only a covering set is expanded
        # a migration DELETES the source, so it must move every declared file's chunks too — which takes the
        # book key (docs/flat-commit-fee-plan.md). Keyless, it REFUSES rather than risk releasing a manifest
        # whose chunks were never copied.
        from content.completeness import with_declared
        arikuris, keyless = with_declared(src_store, root, arikuris, key=key, channel_id=channel_id,
                                          book_uuid=home_book_uuid)
        if keyless:
            arikuris, note = None, keyless
    report = safe_migrate(src_store, dest_store, root_kuri=root, home_book_uuid=home_book_uuid,
                          attested=arikuris, require_attested=wants,
                          attested_note=f"refused to migrate {home_book_uuid or 'the book'}: {note}"
                          if note else "")
    if not report.done:
        # refused, or the destination did not verify complete -> safe_migrate deleted NOTHING -> touch
        # no record (the source stays the live, `online` copy)
        return MigrationResult(source_accession=source_accession, dest_accession=None, report=report,
                               done=False, blocked=list(report.blocked), refused=report.refused)

    within = _place_within(inventory, signer=signer, within=within, location=location)
    dest = build_storage(dest_storage_kind, status=status, fixity_anchor=anchor,
                         stores=_stored_on_target(source), within=within,
                         serial_number=dest_serial_number, **dest_kwargs)
    dest_uuid = dest["uuid"]
    inventory.put_asset(dest_uuid, dest, signer=signer)
    inventory.put_asset(source_accession, {**source, "status": decommissioned_status}, signer=signer)
    return MigrationResult(source_accession=source_accession, dest_accession=dest_uuid, report=report,
                           done=True, blocked=[])


def set_storage_status(inventory: Any, accession_number: str, status: str, *, signer: Any) -> str:
    """Flip a medium's lifecycle `status` by filing a NEW version of its storage record (never a mutation
    in place — the prior versions stay as immutable history). Returns the new kuri. `status` must be in the
    storage vocabulary {online, offline, archived, lost, decommissioned}; an unknown value raises rather
    than corrupting the record. Going offline keeps the record + its `spatial:within` edge, so an
    offline-shelved medium stays findable via the location chain."""
    from content.storage import STATUSES

    if status not in STATUSES:
        raise ValueError(f"status={status!r} not in {STATUSES}")
    record = inventory.get_asset(accession_number)
    return inventory.put_asset(accession_number, {**record, "status": status}, signer=signer)


def go_offline(inventory: Any, accession_number: str, *, signer: Any) -> str:
    """Shelve a medium: flip its status to `offline` (shelved-but-findable). Returns the new kuri."""
    return set_storage_status(inventory, accession_number, "offline", signer=signer)


def go_online(inventory: Any, accession_number: str, *, signer: Any) -> str:
    """Bring a shelved medium back: flip its status to `online` (remount + re-serve). Returns the new
    kuri."""
    return set_storage_status(inventory, accession_number, "online", signer=signer)
