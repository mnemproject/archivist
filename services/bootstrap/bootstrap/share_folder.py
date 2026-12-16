"""`share_folder` — PROMOTE a folder to its own book (work order SF1).

SHARING A FOLDER DOES NOT GRANT SUB-BOOK ACCESS. There is no such thing here: the read-ACL is the
channel's listener set, and a channel carries a whole book, so "let them read just this folder" has no
representation on the chain. Promotion is the answer instead — the folder BECOMES a book, and from then
on ordinary book-level access applies to it. Three acts, in this order:

  1. FOUND book B from A's folder — `Stack.provision_book(source_book_uuid=A, source_path=<folder>)`,
     the one book-creation primitive, with the fork seed narrowed to that subtree. B is re-keyed like
     any fork, seated, and (via `app_id`) registered to the project at birth.
  2. VACATE the folder in A and leave a `book_reference` (#434) at the same path, so a reader following
     the old location still resolves — `content.book_reference.file_book_reference`, whose sealing is
     derived from `acl_kind` and cannot be overridden by a caller.
  3. ANCHOR A once: the removals and the reference land in ONE commit, and that commit's `documents`
     attest both halves (a promotion is never half-recorded on A's side).

WHY THE FOLDER IS VACATED, not left in place beside the reference. Two reasons, one mechanical and one
semantic, and either alone settles it:

  · MECHANICAL — a path cannot be both. Folders in this model are DERIVED from leaf paths, so a leaf at
    `/shared` and a folder at `/shared` would put two children with the same label in `/`'s list yObj.
    `cascade` would emit that corrupt folder silently; `cascade_delta` refuses it outright ("a leaf AT a
    path that currently holds a folder → raises"). The reference has to go where the folder was, so the
    folder has to leave.
  · SEMANTIC — a promotion that left A's copy behind would not be a promotion. A's readers would keep
    reading the frozen old bytes forever while every write went to B, and the reference would be
    decorative. `book_reference`'s own docstring says the parent "keeps a reference where the subtree
    USED TO hang" — past tense, and this is the code that makes it true.

Vacating retires TREE MEMBERSHIP only (`Databook.unfile_records` → `TreeBook.unfile`'s contract): A's
sealed bytes stay in A's store and every root A anchored BEFORE the promotion still reaches them, because
each anchored root is a complete snapshot. Nothing is deaccessioned.

CONTENT IS RE-SEALED, NOT REFERENCED — and it cannot be otherwise. Two walls, each independently fatal
to a by-reference adoption:

  · The object key is BOOK-SCOPED (`content.cloud_store`: `<prefix><book_uuid>/<schema>/<ab>/<cd>/<hash>`,
    and `Stack.book_store` namespaces every backend by bookUUID). The same bytes under two book uuids are
    two objects. B's store cannot see A's blobs at all, so there is no reference to adopt.
  · A leaf's seal is bound to its key AND its channel context, and a fork is ALWAYS re-keyed. A verbatim
    blob-copy would not decrypt on B's channel — the latent orphan that once forced a `reset_book` +
    re-mint + re-deliver dance. Re-keying is the entire cryptographic point of the promotion (without it
    B shares A's key and the promotion isolates nothing), and re-keying MEANS re-sealing every leaf.

So the promotion writes B's copy of the plaintext, sealed under B's own key. "No bytes move" is true only
of A — the promotion moves nothing out of A's store — and false of B by necessity. The cost is O(subtree)
once, at promotion time.

RE-PROMOTION IS REFUSED, NOT IDEMPOTENT (`AlreadyPromoted`). A second `share_folder` at a promoted path
cannot be a no-op: `provision_book` would mint a SECOND channel, uuid and key before anything looked at
the reference, and only one of the two books can hang at the path — so the other is stranded, funded, and
invisible. The alternative, ADOPTING the reference already at the path and returning its coordinates,
would mean treating a leaf in A as proof that a book was provisioned, re-keyed and registered; any writer
on A can file that leaf, and the coordinates it names need not exist. A refusal that NAMES the existing
target lets a caller adopt deliberately, which is the same information without the false claim. (Contrast
the `origin_request` adopt below: what makes THAT one legitimate is that the evidence is a registration in
an inventory the custodian writes, never a leaf in the book being promoted.)

That refusal is not a resume mechanism, and it cannot be one: the crash it would have to cover leaves NO
reference to refuse on. A drive that dies after step 1 but before step 3 leaves B provisioned, keyed and
registered with nothing in A pointing at it — `AlreadyPromoted` is silent there by construction, and a
re-drive would mint a SECOND B and strand the first (funded, invisible, holding a copy of the subtree).

RESUME IS `origin_request`, THE ONE KEY THAT SURVIVES THE CRASH. Pass the uuid of the governance request
driving the promotion and step 1 stamps it onto B's `book_registration`
(`provision_book` → `create_book` → `Stack.register_book`); on entry a re-drive RESOLVES that stamp
(`physical.app_registry.find_registration_by_origin_request`, the same dedup read `create_book`'s
fulfilment uses) and, on a hit, ADOPTS the recorded book — skipping step 1 and running steps 2-3 against
it. So the second drive files the reference the first one owed and converges on ONE book. The key is the
REQUEST's uuid, not the path or the folder's content, because that is the only identity stable across
drives: a folder legitimately gets promoted, written to, and promoted again elsewhere. Without an
`origin_request` the old always-provision behaviour stands — an at-least-once caller that passes none is
choosing the orphan risk.

A dedup MATCH IS NOT AN AUTHORIZATION, and this function does not pretend to be the gate. A request uuid is
not a secret (an operator seated on the request book can read other principals' fulfilled uuids), so the
same caveat the governance `create_book` tool answers with `_entitled_to_adopt` applies to any REQUESTER-
driven wrapper built over this: it must prove the requester owns the artifact before returning coordinates
or a key. What this function does provide is a narrow blast radius — the adopt is refused unless the
registration's provenance names THIS source book, channel and folder, so a stranger's fulfilled uuid only
reaches a book they were already promoting the same folder of the same book to make.

WHAT A RESUMED DRIVE DOES NOT RESTORE: the dead drive's PENDING DELTAS. Step 3's claim above — one commit
whose `documents` attest both halves — holds for a promotion that runs start to finish. A drive that died
after `unfile_records` had cascaded (which WRITES THROUGH to the lookup projection, so the vacate outlives
the process even though it never anchored) left its `"removed"` deltas in memory; the resuming drive finds
the folder already gone, so it has nothing to unfile and its commit `documents` name only the reference.
The ROOT it publishes is complete either way — a root is a whole-tree snapshot, so the removals are in it
whether or not a `documents` entry describes them — but the per-path attestation of that one promotion is
split, and a reader reconstructing "what happened to `/docs/shared`" from `documents` alone would see the
reference appear without the removals beside it. Recording it here rather than papering over it: the fix
is a resumable pending log, not something this function can fake.

WHAT ADOPTION VERIFIES, BECAUSE THE STAMP PROVES LESS THAN IT LOOKS. `register_book` runs inside
`create_book`, i.e. at the TOP of `provision_book`, so the stamp lands before the key is minted, the seats
granted or the subtree seeded (the opposite of the governance `create_book` tool, where the registration is
deliberately the LAST step and so means "finished"). A registration is therefore evidence a channel was
created for this request, NOT that a usable book stands behind it. So adoption resolves B's key (`key_for`,
which RAISES on a per-book keyring that never persisted the mint — the loud outcome, because sealing A's
subtree away behind a lost key is unrecoverable) and requires every leaf currently under the folder in A to
be present in B before it will vacate anything. That check is what makes the half-provisioned cases fail
loudly instead of quietly: an unseeded B has none of them, and a leaf a writer added to A BETWEEN the two
drives is in A and not in B, so vacating would strip it from A's tree while B never held it. It is
path-level only — it does not compare bytes, so a leaf EDITED in A between drives is not detected.

PROVENANCE IS PARTIAL, and the shortfall is stated rather than smoothed over. A fork gets fresh lineage:
B's commit sequence starts at 0 with no `previous_commit_kuri` reaching A, so B does not carry A's
history of the promoted leaves. The B→A edge is recorded TWICE, deliberately, from ONE set of values:

  · `book_reference.promoted_from` on the reference left in A — `{book_uuid, channel_id, commit_kuri,
    folder_path}`, a MODELLED, queryable field on the yType (added at its $version 1.1.0), which the design
    plan requires of any reference a promotion created. This is the walkable link, and it is what a reader
    or auditor who met the reference follows backwards across the boundary.
  · `promotion_purpose` in B's `book_registration.purpose` — the same coordinates plus A's ROOT kuri, as a
    parseable free-text string. It survives on B's side, where the reference is not visible, and it is what
    the `origin_request` adopt reads back to prove a resume is resuming THIS promotion.

Both are populated from the same locals in one place (step 2), so the two cannot disagree; on an adopt the
reference's `commit_kuri` is read back OUT of the registration rather than re-observed, because the fork
happened at the first drive (see `_adopt`).

WHAT IS STILL LOST, and no field here closes it: per-leaf commit history, each leaf's original kuri, who
filed each leaf and when, and A's commit chain itself. `promoted_from` names the snapshot to walk back FROM;
it does not reproduce what walking it would tell you. Closing that needs per-leaf provenance and remains an
open design question.

ONE KNOWN ASYMMETRY, recorded rather than papered over: the design plan mandates `commit_kuri` and does not
mention a root kuri, but `commit_kuri` is precisely the coordinate that can be legitimately ABSENT (a source
with local unanchored commits has a root and no chain head — `share_folder` raises without a root, so the
root always exists). So on a source with no commit head, `promoted_from` carries a null where the string in
`promotion_purpose` still carries `root=`. Nothing is lost relative to before this change, and the design's
shape was implemented as written rather than widened unilaterally — but adding `root_kuri` to
`promoted_from` is the obvious follow-up, and it needs a design-plan amendment first because
`book_reference`'s rule 1 bans pin-shaped fields and that name would need distinguishing from a pin.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional


class AlreadyPromoted(ValueError):
    """`share_folder` was called at a path that ALREADY holds a `book_reference` — the folder was
    promoted before. Carries the existing target's coordinates so a caller can adopt it deliberately
    instead of provisioning a second book at the same path (see the module docstring)."""

    def __init__(self, message: str, *, book_uuid: Optional[str] = None,
                 channel_id: Optional[int] = None):
        super().__init__(message)
        self.book_uuid = book_uuid
        self.channel_id = channel_id


class PromotionDiverged(ValueError):
    """An `origin_request` adopt was refused: the book the registration names does not hold every leaf that
    is currently under the folder in A, so vacating A would strip leaves nothing else has (see the module
    docstring on what adoption verifies). Carries the coordinates and the missing paths so the operator can
    reconcile — file the stragglers into B and re-drive, or promote deliberately without the request key."""

    def __init__(self, message: str, *, book_uuid: str, channel_id: int, missing: tuple = ()):
        super().__init__(message)
        self.book_uuid = book_uuid
        self.channel_id = channel_id
        self.missing = missing


@dataclass(frozen=True)
class SharedFolder:
    """The result of a promotion: the new book B, plus the source coordinates the promotion captured.

    `source_root_kuri` / `source_commit_kuri` are A's state as observed BEFORE the promotion wrote to A
    — the snapshot B was cut from, and the only handle back to the history B does not inherit.

    `adopted` is True when B was NOT provisioned by this call — an `origin_request` re-drive resolved the
    book a previous drive had already founded and finished the promotion onto it. Everything else on the
    record still describes THIS drive: the source coordinates are A as observed now, not at first drive, and
    `key` is B's key as the keyring resolves it (never re-minted — that would orphan B's sealed content).
    On an adopt that resumed a drive which had ALREADY vacated the folder, `promoted_paths` is empty and
    `source_folder_kuri` is `""` — there was no folder left in A to take or to address. The first drive's
    record holds those; this one honestly reports that it took nothing."""

    book_uuid: str
    channel_id: int
    key: bytes
    root_kuri: Optional[str]
    at_path: str
    reference_kuri: str
    acl_kind: str
    source_book_uuid: str
    source_channel_id: int
    source_root_kuri: str
    source_folder_kuri: str
    source_commit_kuri: Optional[str]
    promoted_paths: tuple
    adopted: bool = False


def promotion_purpose(source_book_uuid: str, source_channel_id: int, folder_path: str,
                      source_root_kuri: str, source_commit_kuri: Optional[str]) -> str:
    """The provenance string filed as B's `book_registration.purpose` — the only DURABLE record of where
    a promoted book came from (see the module docstring on what that does and does not cover). Fixed
    `key=value` shape so it can be parsed back, not just read."""
    return (f"share_folder src={source_book_uuid}@ch{source_channel_id} path={folder_path} "
            f"root={source_root_kuri} commit={source_commit_kuri or ''}")


_PURPOSE_RE = re.compile(r"^share_folder src=(?P<src>[^@\s]+)@ch(?P<ch>\d+) path=(?P<path>.*?) "
                         r"root=(?P<root>\S*) commit=(?P<commit>\S*)$")


def parse_promotion_purpose(purpose: str) -> Optional[dict]:
    """`promotion_purpose` READ BACK — `{source_book_uuid, source_channel_id, folder_path,
    source_root_kuri, source_commit_kuri}`, or None when the string is not a promotion purpose at all
    (a book registered by any other flow, or a hand-edited note).

    This is what turns the fixed `key=value` shape from a courtesy into a load-bearing one: the
    `origin_request` adopt uses it to prove the registration it found records a promotion OF THIS FOLDER
    OUT OF THIS BOOK before it will vacate anything (`_adopt`). Without that, a request uuid whose book came
    from some other flow — or a re-drive naming a different path than the first one did — would attach a
    reference to a book that was never seeded from the folder being vacated.

    `commit=` renders empty when the source had no commit head, so `source_commit_kuri` is None there
    (the `or ''` in `promotion_purpose`, read back symmetrically)."""
    m = _PURPOSE_RE.match(purpose or "")
    if m is None:
        return None
    return {"source_book_uuid": m.group("src"), "source_channel_id": int(m.group("ch")),
            "folder_path": m.group("path"), "source_root_kuri": m.group("root"),
            "source_commit_kuri": m.group("commit") or None}


def _parent(path: str) -> str:
    head = path.rsplit("/", 1)[0]
    return head or "/"


def _adopt(stack: Any, reg: dict, *, origin_request: str, source_book_uuid: str, source_channel_id: int,
           at: str, promoted: tuple) -> tuple:
    """Take over the book a previous drive of `origin_request` already founded, in place of step 1. Returns
    `(channel_id, book_uuid, key, root_kuri, fork_commit_kuri)`.

    `fork_commit_kuri` is the source commit head THE FIRST DRIVE recorded, read back out of the registration's
    `promotion_purpose`, and it is returned rather than re-observed because the fork happened at the FIRST
    drive. B's sealed content was cut from that snapshot; A has very likely committed again since. Stamping
    this drive's current head into `promoted_from` would name a commit that postdates the content it claims to
    be the provenance of — a plausible-looking, unfalsifiable lie in the one field whose entire job is to be
    trustworthy years later. (The rest of `SharedFolder`'s source coordinates deliberately describe THIS
    drive; see its docstring. `promoted_from` is the exception because it describes the FORK, not the call.)

    VERIFIES rather than trusts, because the stamp lands at the TOP of `provision_book`, before the key, the
    seats and the seed (module docstring: "WHAT ADOPTION VERIFIES"). Three gates, in cost order:

      1. USABLE COORDINATES — schema-required fields, so a miss is a corrupt ledger. Refuses BOTH ways
         (no adopt, no second book): minting on a record we could not read is the exact outcome the dedup
         key exists to prevent.
      2. IT IS THIS PROMOTION — the registration's `purpose` must parse as a `promotion_purpose` naming
         THIS source book, channel and folder. A request uuid is just a string: reused across flows, or a
         re-drive that names a different path than the first one did, it would otherwise attach a reference
         to a book that was never seeded from the folder about to be vacated.
      3. B ACTUALLY HOLDS THE SUBTREE — every leaf currently under the folder in A must be in B, or steps
         2-3 would strip leaves from A that nothing else holds.

    Then B's key — resolved, NEVER re-minted (B's seeded leaves are already sealed under the first drive's
    key; a fresh mint would make every one of them undecryptable)."""
    try:
        bk, cid = str(reg["book_uuid"]), int(reg["channel_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            f"share_folder: origin_request={origin_request!r} matches a book_registration that names no "
            f"usable book coordinates ({exc!r}) — refusing to adopt it OR to promote a second book; "
            f"reconcile the registration") from exc

    got = parse_promotion_purpose(reg.get("purpose") or "")
    if got is None:
        raise PromotionDiverged(
            f"share_folder: origin_request={origin_request!r} names book {bk!r} (ch{cid}), but its "
            f"registration records no promotion provenance ({reg.get('purpose')!r} does not parse as a "
            f"promotion_purpose) — that book was created by some other flow, not seeded from a folder, so "
            f"adopting it would file a reference to content that was never promoted",
            book_uuid=bk, channel_id=cid)
    if (got["source_book_uuid"], got["source_channel_id"], got["folder_path"]) != (
            source_book_uuid, source_channel_id, at):
        raise PromotionDiverged(
            f"share_folder: origin_request={origin_request!r} names book {bk!r} (ch{cid}), but its "
            f"provenance says it was promoted from {got['source_book_uuid']!r}@ch"
            f"{got['source_channel_id']} path={got['folder_path']!r} — not {source_book_uuid!r}@ch"
            f"{source_channel_id} path={at!r}. Re-drive the promotion this request actually made, or use a "
            f"request uuid of its own for this folder",
            book_uuid=bk, channel_id=cid)

    # GATE 3.5 — an EXPLICIT keyring entry for bk, not a resolved-but-possibly-wrong key. On a per-book
    # ring `key_for` already raises loudly when no entry exists (the ch5-8 lesson), but a single-key ring
    # (`KeyRing.single`) treats its shared default as a catch-all for ANY unmapped book — so if the first
    # drive crashed after minting+sealing B's own key but BEFORE that key's `keyring.set()` was persisted,
    # a resume on a single-key deployment would silently resolve the shared default instead of raising,
    # "successfully" open a book that looks empty-but-present, and then VACATE A on the strength of it —
    # permanently voiding the promotion's whole re-key isolation guarantee and losing A's only readable
    # copy. Require the explicit mapping regardless of ring mode; a missing one is exactly the "died
    # between the registration and the seed" case `PromotionDiverged` already exists to name.
    if stack.keyring is not None and bk not in stack.keyring.book_uuids():
        raise PromotionDiverged(
            f"share_folder: origin_request={origin_request!r} names book {bk!r} (ch{cid}), but the keyring "
            f"has no EXPLICIT key for it — only a single-key ring's shared default would resolve, and "
            f"trusting that would risk decrypting B with the wrong key while vacating A on the strength of "
            f"it. The first drive likely died between registering the book and persisting its own minted "
            f"key. mint+persist bk's key, or re-drive once it is (`stack.mint_book_key(bk)` then "
            f"`save_keyring(...)`), before adopting.",
            book_uuid=bk, channel_id=cid)

    key = stack.key_for(bk)
    b = stack.open_book(bk, cid, key=key)
    if not b.resume():
        b.refresh()
    have = {p for p, _k in b.walk()}
    # B's paths are RE-PATHED relative to the promoted folder (`/docs/shared/a.txt` → `/a.txt`) — the
    # subtree seed's contract (`provision_book(source_path=…)`).
    missing = tuple(sorted(p[len(at):] for p in promoted if p[len(at):] not in have))
    if missing:
        raise PromotionDiverged(
            f"share_folder: origin_request={origin_request!r} names book {bk!r} (ch{cid}), but "
            f"{len(missing)} leaf/leaves under {at!r} in A are NOT in it: {list(missing[:5])}"
            f"{'…' if len(missing) > 5 else ''}. Adopting would vacate them from A while nothing else "
            f"holds them. Either the first drive died between the registration and the seed (the "
            f"registration is filed FIRST, so it proves nothing about the content), or a writer added to "
            f"the folder in A between drives. File the missing leaves into {bk!r} and re-drive.",
            book_uuid=bk, channel_id=cid, missing=missing)
    return cid, bk, key, b.root_kuri, got["source_commit_kuri"]


def share_folder(stack: Any, book_uuid: str, channel_id: int, folder_path: str, *,
                 configurator: str, signer: Any, committed_at: str, project_id: str,
                 display_name: Optional[str] = None, acl_kind: str = "reader",
                 writers: Any = (), readers: Any = (), inventory: Any = None,
                 origin_request: Optional[str] = None, namespace: Optional[str] = None) -> SharedFolder:
    """Promote `folder_path` in book `book_uuid` to its own book, and return the `SharedFolder`.

    `acl_kind` is the access a reader is EXPECTED to need at the reference; it also DERIVES the
    reference leaf's sealing (`content.book_reference` rule 4), so the default is the sealed one. Passing
    `"public"` files the reference in PLAINTEXT into A, disclosing B's existence, uuid and channel to
    every reader of A — correct only when B genuinely is public, never a convenience.

    `project_id` is required: B is registered to it at birth via `provision_book(app_id=...)`, so a
    promoted book is never an orphan (and `Stack.register_book`'s register-project-first wall rejects an
    id that resolves to no active project). `writers`/`readers` seat B's channel.

    `origin_request` makes the promotion RESUMABLE under an at-least-once drive: the uuid of the governance
    request being fulfilled, stamped onto B's `book_registration` at step 1 and resolved on entry, so a
    re-drive after a crash between steps ADOPTS the book the first drive founded instead of minting a second
    (module docstring: "RESUME IS `origin_request`"). Omit it and the old always-provision behaviour stands.

    `namespace` (NS6, Q-A1): the namespace the request names for B. Omitted, B is made unparented and recorded
    PENDING with no namespace named (`stack.placement_of`, and `namespace_pending: unnamed` on B's registration) for
    NS5's sweep — never inherited from A.
    An adopt does NOT re-run step 1's seating: `writers`/`readers` on the re-drive are ignored, because B
    holding the subtree (which the adopt checks) already proves `provision_book` got past its seat steps —
    and a re-drive naming DIFFERENT seats is a different request wearing the same uuid, not a resume.

    Raises `AlreadyPromoted` at a path that already holds a reference, `PromotionDiverged` when an
    `origin_request` names a book that does not hold A's current subtree, `BookReferenceError` on an
    `acl_kind` outside the vocabulary, and `ValueError` when the path is not a folder (a leaf, absent, or
    beneath a leaf) — all checked BEFORE anything is provisioned or vacated. The `acl_kind` wall in
    particular is at the very TOP, above `open_book`: see the comment there for the orphan-book-plus-
    corrupted-source failure that validating it late produced.
    """
    from content.book_reference import (ACL_KINDS, BookReferenceError, build_promoted_from,
                                        file_book_reference, is_reference_ytype)
    from content.cascade import normalize_path
    from physical.app_registry import find_registration_by_origin_request

    at = normalize_path(folder_path)
    if at == "/":
        raise ValueError("share_folder: cannot promote the book root — that book already IS a book")
    if not project_id:
        raise ValueError("share_folder: project_id is required — a promoted book belongs to a project")
    # EVERY CALLER INPUT IS VALIDATED HERE, AT THE TOP, BEFORE A SINGLE MUTATION. Not tidiness — this is the
    # fix for a real bug found reviewing #450, and it is RESTORED here because #454 silently dropped it while
    # refactoring this entry block (its commit message does not mention the removal).
    #
    # `acl_kind` was originally checked only deep inside `file_book_reference`, i.e. in step 2. By the time it
    # fired, `provision_book` had already minted book B — channel, uuid, key, seats, project registration and
    # a sealed copy of the whole subtree — and `unfile_records` had already VACATED the folder from A's local
    # projection, which `cascade` writes THROUGH, so the vacate outlives the process even though the call
    # never reached the anchor. One typo'd `acl_kind` therefore left BOTH an orphan B (funded, seated,
    # invisible, with nothing pointing at it) AND a corrupted-but-unanchored A. The second half is the
    # dangerous one: A's projection now holds a folder-less path the chain root knows nothing about, so the
    # next unrelated write+anchor on that book handle commits the vacated root PERMANENTLY, content gone, no
    # record that a promotion was ever attempted.
    #
    # The ordering is pinned by a test that asserts THE FOLDER SURVIVES INTACT, not merely that the right
    # exception type came out — the exception type was already correct while the bug was live, which is
    # precisely why it survived review and why #454 could delete the wall without a test going red. Any input
    # this function grows in future is validated HERE, above `open_book`.
    if acl_kind not in ACL_KINDS:
        raise BookReferenceError(f"share_folder: acl_kind={acl_kind!r} not in {ACL_KINDS} — refusing "
                                 f"BEFORE anything is provisioned or vacated")

    book = stack.open_book(book_uuid, channel_id)
    # Freshen in the house order (`Databook._ensure_current`, `Stack._book`): the local projection FIRST
    # — it includes commits filed locally but not yet anchored, and cutting B from the chain root instead
    # would silently drop them from A's new root — then the chain for a fresh process. The CAS base is a
    # SEPARATE read below: the projection may legitimately run ahead of the chain, and only the chain
    # root is a valid `update_custodian_metadata` base.
    if not book.resume():
        book.refresh()
    source_root = book.root_kuri
    if not source_root:
        raise ValueError(f"share_folder: book {book_uuid!r} has no root (nothing committed) — no folder "
                         f"to promote")
    chain_root = stack.mnembook.channel_custodian_metadata(channel_id) or ""

    # ALREADY-PROMOTED first, and deliberately BEFORE the is-it-a-folder check: after a promotion the
    # path holds a LEAF, so the folder check is the one that would fire, and it would report a
    # path-shape complaint for what is really "you already did this, here is what you got".
    if book.has_path(at):
        existing = next((c for c in book.list(_parent(at)) if c.label == at), None)
        if existing is not None and is_reference_ytype(existing.ytype):
            ref = book.read_record(at)
            raise AlreadyPromoted(
                f"share_folder: {at!r} in book {book_uuid!r} already holds a book_reference to "
                f"{ref.get('book_uuid')!r} (ch{ref.get('channel_id')}) — the folder was already "
                f"promoted. Adopt that book, or promote a different path; a second promotion would "
                f"mint a book that nothing can point at.",
                book_uuid=ref.get("book_uuid"), channel_id=ref.get("channel_id"))
        raise ValueError(f"share_folder: {at!r} in book {book_uuid!r} holds a FILE leaf, not a folder — "
                         f"only a folder can be promoted to a book")

    promoted = tuple(sorted(p for p, _k in book.walk() if p.startswith(at + "/")))
    source_commit_kuri = stack.mnembook.channel_commit_head(channel_id)

    # 1 · FOUND B — the existing provisioning primitive, seed narrowed to this subtree. Re-keyed (every
    # provision mints its OWN key), registered to the project at birth, and stamped with the provenance
    # coordinates. Runs FIRST: A is not touched until there is a real book to point at.
    #
    # ...UNLESS a previous drive of this same `origin_request` already founded it. The resolution sits HERE
    # — after the path checks, before any provisioning — and the two boundaries are both deliberate:
    #
    #   · BEFORE `provision_book`, obviously: adopting after minting would defeat the point.
    #   · AFTER the `AlreadyPromoted` check, not before it. A re-drive that already FINISHED still has its
    #     reference in A, and adopting there would carry us into step 2 to file a second leaf at an occupied
    #     path — a duplicate label `cascade_delta` refuses — reporting a corrupt-tree complaint for "you
    #     already did this". `AlreadyPromoted` names the same book the adopt would have, so nothing is lost.
    reg = None
    if origin_request:
        inv = inventory if inventory is not None else getattr(stack, "inventory", None)
        if inv is None:
            raise ValueError("share_folder: origin_request needs an inventory to resolve it against — pass "
                             "`inventory=`, or use a stack that has one")
        reg = find_registration_by_origin_request(inv, project_id, origin_request)

    # The is-it-a-folder wall applies to a FRESH promotion only. An adopt is resuming a drive that may
    # already have vacated the folder locally: `unfile_records` cascades and WRITES THROUGH to the lookup
    # projection, so a drive that died between the vacate and the anchor leaves A's projection holding a
    # folder-less path that the chain root still knows nothing about. Refusing "no folder at …" there would
    # make that state permanently unresumable — the folder gone from A's projection, the reference never
    # filed, and B stranded. With a matching registration in hand the promotion is PROVEN (source book,
    # channel and folder all checked in `_adopt`), so an empty subtree means "already vacated": step 2
    # unfiles nothing and files the reference the dead drive owed.
    if not promoted and reg is None:
        raise ValueError(f"share_folder: no folder at {at!r} in book {book_uuid!r} (a folder in this "
                         f"model exists only where leaves are under it)")
    source_folder_kuri = book.resolve(at) if promoted else ""

    from physical.system_namespaces import UNNAMED

    if reg is not None:
        new_channel, new_book, key, new_root, fork_commit_kuri = _adopt(
            stack, reg, origin_request=origin_request, source_book_uuid=book_uuid,
            source_channel_id=channel_id, at=at, promoted=promoted)
    else:
        new_channel, new_book, key = stack.provision_book(
            configurator, signer=signer, committed_at=committed_at, writers=writers, readers=readers,
            source_book_uuid=book_uuid, source_channel_id=channel_id, source_path=at,
            app_id=project_id, inventory=inventory, origin_request=origin_request,
            purpose=promotion_purpose(book_uuid, channel_id, at, source_root, source_commit_kuri),
            namespace=namespace or UNNAMED)
        new_root = stack.root_kuri(new_book)
        fork_commit_kuri = source_commit_kuri

    # 2 · VACATE + REFERENCE, both onto the SAME open book so one anchor attests both. Order matters:
    # the reference cannot be filed while the folder still occupies the path (duplicate label).
    #
    # `promoted_from` is built from THE SAME VALUES the `promotion_purpose` string above is built from, and
    # that is the point of doing it here rather than re-reading anything: the queryable record on the
    # reference and the free-text record in B's `book_registration` are two statements of one fact, so they
    # are given one source and cannot drift apart. On an adopt, both halves come from the registration the
    # first drive wrote (`_adopt` returns its `fork_commit_kuri`), which is what keeps them agreeing across a
    # resumed drive too.
    #
    # It is passed UNCONDITIONALLY. `share_folder` has no code path that files a reference without a
    # promotion behind it, so there is no flag to forget and no caller argument that can switch provenance
    # off — the design's "required, not an optional nicety" enforced where the promotion is actually known.
    #
    # BUILT AS ITS OWN STATEMENT, above the vacate, not inline in the `file_book_reference` call: as an
    # argument expression it would be evaluated AFTER `unfile_records`, and a raise from it would then land in
    # exactly the orphan-B-plus-vacated-A window the top-of-function wall exists to close.
    promoted_from = build_promoted_from(book_uuid=book_uuid, channel_id=channel_id, folder_path=at,
                                       commit_kuri=fork_commit_kuri)
    book.unfile_records(promoted)
    ref_kuri, ref_path = file_book_reference(
        book, at, book_uuid=new_book, channel_id=new_channel,
        display_name=display_name or at.rsplit("/", 1)[-1], acl_kind=acl_kind, signer=signer,
        promoted_from=promoted_from)

    # 3 · ONE anchor, CAS-PINNED to the chain root observed BEFORE the promotion. `Databook.anchor`'s
    # default re-reads the live root at CAS time, which can therefore never halt — an interleaved writer
    # on A would be silently clobbered. A promotion holds A open across a whole provisioning flow (many
    # chain round trips), so a racer is not hypothetical: pin the base and let the CAS fail loudly.
    book.anchor(signer=signer, committed_at=committed_at, from_root=chain_root)

    return SharedFolder(
        book_uuid=new_book, channel_id=new_channel, key=key,
        root_kuri=new_root, at_path=ref_path, reference_kuri=ref_kuri,
        acl_kind=acl_kind, source_book_uuid=book_uuid, source_channel_id=channel_id,
        source_root_kuri=source_root, source_folder_kuri=source_folder_kuri,
        source_commit_kuri=source_commit_kuri, promoted_paths=promoted, adopted=reg is not None)


__all__ = ["AlreadyPromoted", "PromotionDiverged", "SharedFolder", "parse_promotion_purpose",
           "promotion_purpose", "share_folder"]
