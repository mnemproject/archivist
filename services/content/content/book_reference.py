"""The `book_reference` yType — an ENCOUNTER leaf that attaches another book at a folder (work order P1).

A reader walking a book's tree meets a `book_reference` leaf, and the referenced book attaches ITSELF at
that folder. It is the primitive that makes promoting a user's timeline from a shared-channel subtree to its
OWN book non-breaking for readers: a `username_card`'s `{book_uuid, channel_id}` pointer
(`mnembyte.mnembyte_app.build_username_card`) resolves either way, because the shared parent keeps a
reference where the subtree used to hang.

THE SIX RULES this module implements (settled by operator ruling — do not re-litigate in code):

1. IT TRACKS THE TIP. There is NO pinned-root variant and no mode flag. A reference names a book+channel and
   resolution always reads that book's CURRENT root. An overloaded "sometimes live, sometimes pinned" field
   is the explicit failure mode to avoid, so no field here can express a pin — a pinned attach would be a
   DIFFERENT yType with its own name, not a flag on this one.
2. THE SOURCE YPATH DOES NOT CHANGE. Resolution is pure read: nothing in this module writes, re-paths or
   rewrites anything on the source side. `attach_references` takes no signer and appends no pending delta.
3. A PUBLIC TARGET NEEDS NO REFERENCE RESOLUTION — its channel is directly readable and cacheable, so the
   degrade path below is about PRIVATE targets. `acl_kind == "public"` is the reader's signal that it can go
   straight to the target.
4. SEALED BY DEFAULT. A reference leaf is sealed like any other leaf; it is filed PUBLIC only when the target
   itself is public. Backwards, this leaks the shape of someone's private structure to every reader of the
   parent book — a reference TO a private target is itself a disclosure. `file_book_reference` therefore
   DERIVES `public` from `acl_kind` and takes no `public=` argument at all, so the mistake is unrepresentable
   rather than merely discouraged.
5. A WALK THAT MEETS AN UNREADABLE REFERENCE DEGRADES — it is skipped with a marker, never raised. One
   inaccessible reference must not break listing a whole folder, so `FolderView.entries` still carries the
   folder's other children and the failure appears as a `Skipped` alongside them.
6. DEPTH BOUND + CYCLE DETECTION LIVE HERE, IN CODE, NOT IN CONVENTION. A->B->C chains are expected and
   A->B->A is expressible, so both bounds are required and they catch DIFFERENT things: the `seen` set stops
   a revisit (A->B->A), `MAX_REFERENCE_DEPTH` stops an unbounded chain of DISTINCT books (A->B->C->D->...),
   which no cycle set would ever catch. Neither substitutes for the other. The pattern is `checkpoint.
   walk_pending_tail`'s bounded `seen` walk, in its tolerant `_walk_back` form (degrade, per rule 5) —
   note that `navigate`'s own tree walkers have NEITHER bound, which is why this resolver does not use them.

BOOK-LOCAL, NO YIP. The type stays in each book's own `/.ytypes/` namespace (`content.book_local_types`).
A globally-strict shared type needs a YIP once resolution semantics settle, and they are still moving.

`acl_kind` is the EXPECTED access kind, carried so a client renders "shared folder — you don't have access"
without a round trip that will 403. It is a HINT for rendering, never an authorization: the authoritative
gate is the target channel's own actant/listener set, which is why an out-of-date hint still degrades safely
through rule 5 rather than granting or denying anything. Its non-public members are exactly
`physical.app_role.SEAT_TIERS` ("reader", "writer", "custodian") — the house seat vocabulary, restated here
rather than imported because content is the LOWER layer (physical imports content, never the reverse).

`promoted_from` (added at $version 1.1.0) IS THE PROVENANCE EDGE ACROSS THE PROMOTION BOUNDARY, and it is
here because a fork does not inherit history: the promoted book's commit sequence starts at 0 with no
`previous_commit_kuri` reaching the source, so to a reader the history appears to BEGIN at the promotion.
Recording `{book_uuid, channel_id, commit_kuri, folder_path}` as observed at the moment of the fork makes it
walkable backwards instead. Optional on the type (a reference to a book that already existed has no fork to
describe) and MANDATORY on the promotion path — see the required-vs-optional note beside the type's
`required` list, which is where that choice is argued rather than assumed.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional
from uuid import UUID, uuid5

BOOK_REFERENCE_YTYPE = "/ytypes/book_reference/"
_UUID_NAMESPACE = UUID("7f3c1d92-4a68-4b25-9e07-5c8a1f6b3d40")

# The expected-access vocabulary (closed). "public" means the target channel is directly readable, so a
# reader can skip resolution entirely (rule 3); the rest mirror `physical.app_role.SEAT_TIERS`.
PUBLIC_ACL_KIND = "public"
ACL_KINDS = ("public", "reader", "writer", "custodian")

# `promoted_from`'s key set (closed). The design plan mandates `{book_uuid, channel_id, commit_kuri}`; the
# fourth key, `folder_path`, is added because WITHOUT IT THE RECORD IS NOT WALKABLE, which is the field's
# entire stated purpose. A promotion RE-PATHS the subtree (`bootstrap.share_folder`: `/docs/shared/a.txt` in
# A becomes `/a.txt` in B), so mapping any leaf in B back to its source coordinate needs the prefix that was
# stripped, and nothing else on the reference carries it. It is also the key that lets a reader CROSS-CHECK
# this record against the free-text `promotion_purpose` string in B's `book_registration`, which records the
# same four values — two records of one fact that can be compared instead of quietly diverging.
#
# `commit_kuri` is REQUIRED-BUT-NULLABLE, and that asymmetry is deliberate. A source book can legitimately
# have no commit head at promotion time (a book with local unanchored commits has a root but no chain head),
# so a non-null value cannot be demanded — but OMITTING the key would make "there was no commit head" and
# "this build forgot to record one" the same record. Present-and-null says which.
PROMOTED_FROM_FIELDS = ("book_uuid", "channel_id", "commit_kuri", "folder_path")
PROMOTED_FROM_REQUIRED = PROMOTED_FROM_FIELDS       # every key stated; only `commit_kuri`'s VALUE may be null

# The depth bound (rule 6). Counts REFERENCE HOPS from the walk's starting book, so A->B->C->D->E is the
# longest chain that fully resolves and a 5th hop is skipped `SKIP_DEPTH`. Bounded because a chain of
# DISTINCT books is invisible to cycle detection; the value is a budget, not a semantic limit.
MAX_REFERENCE_DEPTH = 4

# Why a reference was not attached — a closed vocabulary, because a client renders these (rule 5's "marker").
SKIP_UNREADABLE = "unreadable"      # the leaf, or the target book, could not be read (the no-access case)
SKIP_MALFORMED = "malformed"        # the leaf parsed but is not a well-formed book_reference
SKIP_CYCLE = "cycle"                # the target is already on this walk's path (A->B->A)
SKIP_DEPTH = "depth_exceeded"       # following it would pass MAX_REFERENCE_DEPTH
SKIP_REASONS = (SKIP_UNREADABLE, SKIP_MALFORMED, SKIP_CYCLE, SKIP_DEPTH)


BOOK_REFERENCE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    # 1.1.0 — MINOR, additive: `promoted_from` joined the property set. A property addition at a frozen
    # `$version` is the D1 defect (every book provisioned earlier validates `strict=True` against its OWN
    # stored copy and would REJECT the new field), so the bump is mandatory, and it is a minor rather than a
    # major because nothing was removed or narrowed: a 1.0.0 record is still a valid 1.1.0 record. The bump
    # is reached by `ensure_book_reference_type` ON THE WRITE PATH (see its docstring and the F1 lesson) —
    # `file_book_reference` calls it before `file_record`, so an older book's copy is superseded before the
    # record that needs the new property is validated against it.
    "$version": "1.1.0",
    "$role": "type-definition",
    "name": "book_reference",
    "label": "Book Reference",
    "description": (
        "An encounter leaf that attaches ANOTHER book at this folder: a reader walking the tree meets it "
        "and the referenced book grafts itself in at that point. It always tracks the referenced book's "
        "TIP (there is no pinned-root form and no mode flag — a pinned attach would be a different type), "
        "and resolution never re-paths anything on the source side. Sealed like any other leaf unless the "
        "target is public. Makes promoting a subtree to its own book non-breaking for readers, because a "
        "pointer at {book_uuid, channel_id} resolves the same before and after the promotion. Book-local "
        "(no global schema, no YIP) while resolution semantics are still moving."
    ),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "book_uuid": {"type": "string",
                          "description": "The bookUUID of the referenced book — half of the house book "
                                         "pointer, the same pair a username_card carries."},
            "channel_id": {"type": "integer",
                           "description": "The referenced book's channel. Resolution reads this channel's "
                                          "CURRENT root, so the reference tracks the tip."},
            "display_name": {"type": "string",
                             "description": "What a reader sees at this folder for the attached book — the "
                                            "label to render, including when the target is unreadable and "
                                            "only the marker can be shown."},
            "acl_kind": {"type": "string", "x:enum": list(ACL_KINDS),
                         "description": "The access a reader is EXPECTED to need: 'public' means the target "
                                        "channel is directly readable so no resolution is needed at all; "
                                        "reader/writer/custodian mirror the seat tiers. A rendering hint "
                                        "only — the target channel's actant/listener set is the real gate — "
                                        "so a stale value degrades, it never grants."},
            "promoted_from": {
                "type": "object",
                "description": "Where this reference's TARGET was promoted OUT OF, as observed at the "
                               "moment of the fork — the walkable provenance edge across the promotion "
                               "boundary. A fork gets fresh lineage (B's commits start at 0 with no "
                               "`previous_commit_kuri` reaching A), so without this a reader sees the "
                               "history begin AT the promotion rather than continue through it. Absent on "
                               "a reference that records no promotion (a plain link to a book that already "
                               "existed) — see the required-vs-optional note below.",
                "properties": {
                    "book_uuid": {"type": "string",
                                  "description": "The SOURCE book the subtree was promoted out of."},
                    "channel_id": {"type": "integer",
                                   "description": "The source book's channel."},
                    "commit_kuri": {"type": ["string", "null"],
                                    "description": "The source channel's commit head at promotion time — "
                                                   "where to resume walking A's history backwards. NULL "
                                                   "when the source had no commit head then; the key is "
                                                   "still required, so 'none existed' and 'none was "
                                                   "recorded' are distinguishable."},
                    "folder_path": {"type": "string",
                                    "description": "The folder in the source book that became the target "
                                                   "book. Required because a promotion RE-PATHS the "
                                                   "subtree, so this prefix is the only way to map a leaf "
                                                   "in the target back to its source coordinate."},
                },
                "required": list(PROMOTED_FROM_REQUIRED),
            },
        },
        # `promoted_from` is deliberately NOT here — OPTIONAL ON THE TYPE, MANDATORY ON THE PROMOTION PATH.
        # Two independent reasons, either alone sufficient:
        #
        #   · A `book_reference` IS NOT PROMOTION-ONLY. It is the general "attach another book here" leaf;
        #     the design plan's own wording is conditional ("required whenever the reference was created by
        #     a promotion"). A reference to a book that already existed — `connect_book`'s governance grant,
        #     a `username_card` pointer, any hand-filed link — has no fork to describe. Schema-requiring it
        #     would force those callers to FABRICATE source coordinates, and a fabricated provenance record
        #     is strictly worse than an absent one: it is unfalsifiable and it poisons exactly the audit
        #     walk the field exists to serve.
        #   · IT WOULD BREAK READING WHAT #434 ALREADY FILED. Records filed before this change carry no
        #     `promoted_from`, and adding it to `required` makes every one of them fail a re-validation
        #     against the 1.1.0 copy. Those records live only in tests TODAY, so this reason is the weaker
        #     of the two on its own — but it is the reason the bump is MINOR rather than MAJOR, and a
        #     `required` addition is a narrowing, i.e. a MAJOR change wearing a minor's number.
        #
        # The design's "required, not an optional nicety" is honoured where it is actually about: the
        # promotion path. `bootstrap.share_folder` ALWAYS populates it (it cannot be switched off there, and
        # `test_a_promotion_always_records_promoted_from` pins that), and `build_book_reference` validates
        # the shape STRICTLY whenever it is supplied — a partial `promoted_from` raises rather than filing a
        # half-record. So the enforcement lives at the write path that knows whether a promotion happened,
        # which is the only layer that can tell.
        "required": ["book_uuid", "channel_id", "display_name", "acl_kind"],
    },
}


class BookReferenceError(ValueError):
    """A `book_reference` could not be BUILT (a bad acl_kind, a missing pointer half). Distinct from the
    degrade path: building is the write side, where a caller error must be loud, whereas a walk that MEETS a
    broken reference must never raise (rule 5) and reports a `Skipped` instead."""


# ---- build + file (the write side — loud on caller error) ---------------------------------------------

def build_promoted_from(*, book_uuid: str, channel_id: int, folder_path: str,
                        commit_kuri: Optional[str]) -> dict:
    """The `promoted_from` sub-record, with every key stated. Callers go through this rather than writing the
    dict inline so a misspelled or omitted key is a `TypeError` at the call site instead of a provenance
    record that is quietly missing the coordinate an auditor will need.

    `commit_kuri=None` is accepted and stored as null — a source with no commit head is a real state, and the
    key's presence is what distinguishes it from a build that never recorded one."""
    return _check_promoted_from({"book_uuid": book_uuid, "channel_id": channel_id,
                                 "folder_path": folder_path, "commit_kuri": commit_kuri})


def _check_promoted_from(value: Any) -> dict:
    """Validate a `promoted_from` and return it normalized, or raise `BookReferenceError`.

    STRICT WHENEVER SUPPLIED, even though the type doc leaves the field optional (see the type doc's
    required-vs-optional note): the choice being made is "no provenance, or COMPLETE provenance" — never a
    partial one. A record naming a source book but no folder would look walkable and not be, and it would
    look walkable to an auditor years after anyone could reconstruct the missing half."""
    if not isinstance(value, dict):
        raise BookReferenceError(f"promoted_from must be an object, got {type(value).__name__}")
    extra = sorted(set(value) - set(PROMOTED_FROM_FIELDS))
    if extra:
        raise BookReferenceError(f"promoted_from has unknown key(s) {extra} — the shape is closed: "
                                 f"{list(PROMOTED_FROM_FIELDS)}")
    missing = [k for k in PROMOTED_FROM_REQUIRED if k not in value]
    if missing:
        raise BookReferenceError(f"promoted_from is missing {missing} — provenance is recorded whole or not "
                                 f"at all; a partial record looks walkable and is not")
    if not value["book_uuid"]:
        raise BookReferenceError("promoted_from.book_uuid names the SOURCE book — it cannot be empty")
    if not value["folder_path"]:
        raise BookReferenceError("promoted_from.folder_path names the promoted folder — it cannot be empty "
                                 "(a promotion re-paths the subtree, so the prefix is not recoverable "
                                 "without it)")
    channel_id = value["channel_id"]
    if channel_id is None or isinstance(channel_id, bool):
        raise BookReferenceError(f"promoted_from.channel_id must be an integer, got {channel_id!r}")
    try:
        channel_id = int(channel_id)
    except (TypeError, ValueError) as exc:
        raise BookReferenceError(f"promoted_from.channel_id must be an integer, got "
                                 f"{value['channel_id']!r}") from exc
    commit_kuri = value["commit_kuri"]
    if commit_kuri is not None and not isinstance(commit_kuri, str):
        raise BookReferenceError(f"promoted_from.commit_kuri must be a string or null, got {commit_kuri!r}")
    return {"book_uuid": str(value["book_uuid"]), "channel_id": channel_id,
            "commit_kuri": commit_kuri, "folder_path": str(value["folder_path"])}


def build_book_reference(at_path: str, *, book_uuid: str, channel_id: int, display_name: str,
                         acl_kind: str, promoted_from: Optional[dict] = None,
                         name: Optional[str] = None, label: Optional[str] = None,
                         description: Optional[str] = None) -> dict:
    """A schema-valid `book_reference` yObj to file at `at_path`.

    `uuid` is deterministic on `(at_path, book_uuid)`, so re-filing a reference at the SAME folder path
    supersedes it (the version trail is the reference's history), while the same target referenced from two
    different folders is two distinct records. Keying on the target alone would have collapsed those two into
    one record; keying on the path alone would have made re-pointing a folder indistinguishable from
    referencing a different book there."""
    if acl_kind not in ACL_KINDS:
        raise BookReferenceError(f"acl_kind={acl_kind!r} not in {ACL_KINDS}")
    if not book_uuid:
        raise BookReferenceError("a book_reference points at a book — book_uuid is required")
    if channel_id is None:
        raise BookReferenceError("a book_reference points at a channel — channel_id is required")
    if not display_name:
        raise BookReferenceError("a book_reference is rendered at a folder — display_name is required")
    ref = {
        "ytype": BOOK_REFERENCE_YTYPE, "ytype_label": "Book Reference",
        "name": name or f"ref:{book_uuid}",
        "label": label or display_name,
        "description": description or f"reference to book {book_uuid} (ch{channel_id})",
        "uuid": str(uuid5(_UUID_NAMESPACE, f"book_reference:{at_path}:{book_uuid}")),
        "graph": [],
        "book_uuid": book_uuid, "channel_id": int(channel_id),
        "display_name": display_name, "acl_kind": acl_kind,
    }
    # OMITTED, not null, when there was no promotion. A `promoted_from: null` would be a POSITIVE claim that
    # provenance was looked for and found absent; the honest encoding of "this reference records no
    # promotion" is that the key is not there. (`promoted_from` is not in the type's `required` list, so an
    # absent key validates; a null one would not, since the sub-schema's type is `object`.)
    if promoted_from is not None:
        ref["promoted_from"] = _check_promoted_from(promoted_from)
    return ref


def is_public_reference(ref_yobj: dict) -> bool:
    """Is this reference's TARGET public — i.e. may the leaf itself be filed unsealed (rule 4)? The single
    authority both `file_book_reference` and any other filer must use; `acl_kind` is the only input, so
    "public leaf" and "public target" cannot drift apart."""
    return (ref_yobj or {}).get("acl_kind") == PUBLIC_ACL_KIND


def ensure_book_reference_type(databook: Any, *, signer: Any) -> Optional[dict]:
    """Register-or-UPGRADE the book's `book_reference` type doc (`Databook.define_type`, version-aware).

    ON THE WRITE PATH deliberately (the F1 lesson from the D1 fix, #422): a `$version` bump that is only
    applied at book founding is INERT, because the book that needs the upgrade already exists. Every
    reference write funnels through `file_book_reference`, which calls this first, so a future additive bump
    reaches an older ledger before the record that depends on it is validated against the book's own copy."""
    return databook.define_type(BOOK_REFERENCE_LOCAL_TYPE, signer=signer)


def file_book_reference(databook: Any, at_path: str, *, book_uuid: str, channel_id: int,
                        display_name: str, acl_kind: str, signer: Any,
                        promoted_from: Optional[dict] = None, anchor: bool = False,
                        committed_at: Optional[str] = None) -> tuple:
    """File a `book_reference` leaf at `at_path`. Returns `(kuri, normalized_path)`.

    THERE IS NO `public=` PARAMETER, and that is the point (rule 4). Sealing is derived from `acl_kind` via
    `is_public_reference`, so a reference to a private target CANNOT be filed public by a caller passing the
    wrong flag — the disclosure this prevents is that the parent book's every reader would otherwise learn
    the shape of someone's private structure.

    `promoted_from` (use `build_promoted_from` to construct it) records the source coordinates when this
    reference is the trace of a PROMOTION. Validated whole-or-not-at-all, and — importantly — validated
    inside `build_book_reference`, which runs BEFORE `ensure_book_reference_type` and `file_record`, so a
    malformed one costs nothing: the type doc is not touched and no record is written."""
    ref = build_book_reference(at_path, book_uuid=book_uuid, channel_id=channel_id,
                               display_name=display_name, acl_kind=acl_kind,
                               promoted_from=promoted_from)
    ensure_book_reference_type(databook, signer=signer)
    return databook.file_record(ref, at_path, signer=signer, public=is_public_reference(ref),
                                anchor=anchor, committed_at=committed_at)


# ---- resolve (the read side — degrades, never raises: rules 5 + 6) -------------------------------------

@dataclass(frozen=True)
class Skipped:
    """A reference a walk met but did not attach — the rule-5 marker. Carries whatever of the reference was
    readable so a client can still render something ("shared folder — you don't have access") rather than a
    blank; on `SKIP_UNREADABLE` at the leaf itself, that may be nothing but the path."""
    at_path: str
    reason: str
    book_uuid: Optional[str] = None
    channel_id: Optional[int] = None
    display_name: Optional[str] = None
    acl_kind: Optional[str] = None


@dataclass(frozen=True)
class Attached:
    """A reference that resolved — the referenced book's view, grafted in at `at_path`."""
    at_path: str
    display_name: str
    book_uuid: str
    channel_id: int
    acl_kind: str
    view: "FolderView"


@dataclass(frozen=True)
class FolderView:
    """One folder as a reader sees it AFTER references are attached: the folder's own children with the
    reference leaves LIFTED OUT of `entries` (they are structure, not content) into `attached` / `skipped`.
    `depth` is the reference-hop count from the walk's starting book, so the caller can see the bound bite."""
    book_uuid: str
    channel_id: int
    path: str
    entries: tuple
    attached: tuple
    skipped: tuple
    depth: int


def is_reference_ytype(ytype: Optional[str]) -> bool:
    """Is this list-item ytype a `book_reference`? Tolerates the trailing-slash-less spelling, because the
    ytype travels as a plain string in a folder list item and both forms appear in the wild."""
    return str(ytype or "").strip("/") == BOOK_REFERENCE_YTYPE.strip("/")


def _identity(book: Any) -> tuple:
    return (str(getattr(book, "book_uuid", "")), int(getattr(book, "channel_id", 0) or 0))


def _list_or_none(book: Any, path: str):
    """The folder's children, or None when the folder cannot be listed AT ALL — an absent path, an empty
    book with no root yet, or bytes that will not parse. None (not `[]`) because the caller must be able to
    tell "unreadable" from "readable and empty": at a reference, the first is a `Skipped` marker and the
    second is a legitimately empty attached folder, and collapsing them would render "no access" as
    "empty folder"."""
    try:
        return list(book.list(path))
    except Exception:      # noqa: BLE001 — deliberately total: rule 5 says a walk NEVER fails here
        return None


def _read_reference(book: Any, at_path: str) -> Optional[dict]:
    """The reference yObj at `at_path`, or None if it cannot be read/unsealed (no key, corrupt, absent)."""
    try:
        rec = book.read_record(at_path)
    except Exception:      # noqa: BLE001 — deliberately total (rule 5)
        return None
    return rec if isinstance(rec, dict) else None


def _pointer(ref: dict) -> Optional[tuple]:
    """`(book_uuid, channel_id)` from a reference, or None when the record is not a well-formed
    `book_reference` — a missing pointer half, or a `channel_id` that is not an integer."""
    book_uuid, channel_id = ref.get("book_uuid"), ref.get("channel_id")
    if not book_uuid or channel_id is None or isinstance(channel_id, bool):
        return None
    try:
        return (str(book_uuid), int(channel_id))
    except (TypeError, ValueError):
        return None


def attach_references(book: Any, path: str = "/", *, opener: Callable[[str, int], Any],
                      max_depth: int = MAX_REFERENCE_DEPTH) -> FolderView:
    """Walk `book`'s folder at `path` and ATTACH every `book_reference` it meets, recursively.

    `opener(book_uuid, channel_id)` is the access gate: it returns a readable book-like (anything with
    `.list(path)` / `.read_record(path)` / `.book_uuid` / `.channel_id` — a `Databook` qualifies), or None
    when the caller has no access. It may also raise; either way the reference is skipped `SKIP_UNREADABLE`
    and the rest of the folder still lists (rule 5). Injecting the opener rather than reaching for a store
    keeps this resolver in the content layer and makes the no-access path directly testable.

    PURE READ (rule 2): no signer, no write, no re-pathing — resolution rewrites nothing on the source side.

    Bounded by BOTH `max_depth` reference hops and a `seen` set of `(book_uuid, channel_id)` seeded with the
    starting book, so A->B->A is skipped `SKIP_CYCLE` at B and an unbounded chain of distinct books is
    skipped `SKIP_DEPTH` (rule 6)."""
    items = _list_or_none(book, path)
    return _view(book, path, items if items is not None else [], opener=opener,
                 max_depth=max_depth, depth=0, seen=frozenset({_identity(book)}))


def _view(book: Any, path: str, items: list, *, opener, max_depth: int, depth: int,
          seen: frozenset) -> FolderView:
    entries, refs = [], []
    for child in items:
        if getattr(child, "is_folder", False) or not is_reference_ytype(getattr(child, "ytype", None)):
            entries.append(child)
        else:
            refs.append(child)
    attached, skipped = [], []
    for child in refs:
        # `Child.label` is the child's full logical path; `Child.name` is a normalized segment
        # ("n1.yobj" -> "n1_yobj") and does NOT round-trip to a path, so it must not be used here.
        at = getattr(child, "label", None) or f"{path.rstrip('/')}/{getattr(child, 'name', '')}"
        got = _follow(book, at, opener=opener, max_depth=max_depth, depth=depth, seen=seen)
        (attached if isinstance(got, Attached) else skipped).append(got)
    ident = _identity(book)
    return FolderView(book_uuid=ident[0], channel_id=ident[1], path=path, entries=tuple(entries),
                      attached=tuple(attached), skipped=tuple(skipped), depth=depth)


def _follow(book: Any, at: str, *, opener, max_depth: int, depth: int, seen: frozenset):
    """Resolve ONE reference leaf to an `Attached` or a `Skipped`. Never raises."""
    ref = _read_reference(book, at)
    if ref is None:
        return Skipped(at_path=at, reason=SKIP_UNREADABLE)
    pointer = _pointer(ref)
    display_name, acl_kind = ref.get("display_name"), ref.get("acl_kind")
    if pointer is None:
        return Skipped(at_path=at, reason=SKIP_MALFORMED, display_name=display_name, acl_kind=acl_kind)
    target_uuid, target_channel = pointer
    marker = {"at_path": at, "book_uuid": target_uuid, "channel_id": target_channel,
              "display_name": display_name, "acl_kind": acl_kind}
    # Cycle BEFORE depth: a revisit is the more specific diagnosis, and on A->B->A it is reached at hop 1,
    # long before any depth budget would notice.
    if pointer in seen:
        return Skipped(reason=SKIP_CYCLE, **marker)
    if depth + 1 > max_depth:
        return Skipped(reason=SKIP_DEPTH, **marker)
    try:
        target = opener(target_uuid, target_channel)
    except Exception:      # noqa: BLE001 — an opener that raises is a no-access answer, not a walk failure
        target = None
    if target is None:
        return Skipped(reason=SKIP_UNREADABLE, **marker)
    items = _list_or_none(target, "/")
    if items is None:      # opened but unreadable -> the marker, NOT an empty folder (see `_list_or_none`)
        return Skipped(reason=SKIP_UNREADABLE, **marker)
    view = _view(target, "/", items, opener=opener, max_depth=max_depth, depth=depth + 1,
                 seen=seen | {pointer})
    return Attached(at_path=at, display_name=display_name or target_uuid, book_uuid=target_uuid,
                    channel_id=target_channel, acl_kind=acl_kind or PUBLIC_ACL_KIND, view=view)
