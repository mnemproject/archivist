"""`book_reference` — the encounter leaf that attaches another book at a folder (work order P1).

Every expectation here is HARD-CODED. A test that read its expected value from the code under test could
never detect a change to that code (the "expected" would move in lockstep with the "actual"), so the depth
bound, the acl vocabulary, the skip reasons and the type doc's property set are written out as literals.

MUTATION LOG — every claim below was verified by actually making the edit and watching the named tests go
RED, then reverting. The mapping is exact, not approximate (an earlier draft of this file guessed it wrong):

  M1  `MAX_REFERENCE_DEPTH = 4` -> `3`
      RED: test_max_reference_depth_is_four,
           test_a_chain_of_distinct_books_is_cut_at_the_default_bound
  M2  delete the `if pointer in seen: return Skipped(reason=SKIP_CYCLE, ...)` branch in `_follow`
      RED: test_a_to_b_to_a_terminates_with_a_cycle_marker, test_a_self_reference_is_a_cycle,
           test_a_longer_cycle_a_to_b_to_c_to_a_terminates
  M3  remove `_list_or_none`'s `except Exception: return None`
      RED: test_a_target_that_opens_but_cannot_be_read_is_a_marker_not_an_empty_folder,
           test_an_absent_folder_lists_empty_rather_than_raising
  M4  `public=is_public_reference(ref)` -> `public=True` in `file_book_reference`
      RED: test_a_reference_to_a_private_target_is_filed_sealed (+15 more — an unsealed leaf breaks the
           whole read path, which is itself worth knowing)
  M5  `if target is None: return Skipped(reason=SKIP_UNREADABLE, ...)` -> `raise`
      RED: test_a_folder_with_an_unreadable_reference_still_lists_its_other_entries,
           test_an_opener_that_raises_is_a_skip_not_a_walk_failure,
           test_sibling_references_resolve_independently
  M6  remove `_read_reference`'s `except Exception: return None`
      RED: test_an_unreadable_reference_LEAF_degrades_too_not_only_an_unreadable_target
      NOTE: this mutation left the suite GREEN until that test was written. Running the mutations found a
      real hole — the leaf-side degrade was covered by nothing, because every other degrade test fails at
      the TARGET. That is the argument for mutating rather than eyeballing coverage.
  M7  `if pointer is None: return Skipped(reason=SKIP_MALFORMED, ...)` -> `raise`
      RED: test_a_malformed_reference_leaf_degrades_instead_of_raising
  M8  `BOOK_REFERENCE_LOCAL_TYPE["$version"]` 1.1.0 -> 1.0.0, `promoted_from` LEFT IN PLACE (i.e. the D1
      defect: a property added at a frozen version)
      RED: test_type_doc_shape_is_pinned, test_filing_a_reference_registers_the_type_on_the_write_path,
           test_a_stale_copy_in_the_book_is_upgraded_so_the_new_field_files,
           test_a_book_stuck_at_1_0_0_is_upgraded_so_a_promoted_from_record_files
      ALSO RED, in the root suite: tests/test_book_local_type_golden.py::
           test_no_book_local_type_doc_drifted_without_a_version_bump
      This is the mutation that proves the bump is REACHED and load-bearing rather than decorative — the
      last one fails with a strict `promoted_from` rejection against the book's own stored 1.0.0 copy.
  M9  in `_check_promoted_from`, `missing = [k for k in PROMOTED_FROM_REQUIRED if k not in value]`
      -> `missing = []` (accept a partial provenance record)
      RED: test_provenance_is_recorded_whole_or_not_at_all,
           test_a_malformed_promoted_from_is_refused_before_the_type_doc_is_touched
  M10 add `"promoted_from"` to the type's top-level `required` list (the option this file argues AGAINST)
      RED: 23 tests, including test_type_doc_shape_is_pinned,
           test_a_reference_that_records_no_promotion_files_without_provenance,
           test_a_reference_is_strict_validated_against_the_books_own_copy,
           test_sibling_references_resolve_independently
      Worth recording as more than a pass/fail: the BREADTH is the evidence for the required-vs-optional
      decision. Twenty-three tests file references that record no promotion, because that is what this type
      is mostly FOR — so schema-requiring the field would not tighten a promotion, it would break the
      general primitive and push every other caller into fabricating source coordinates.

These run over REAL `Databook`s on a real content store, not mocks: the chains here are actual books
referencing actual books, so the walk exercises the same `list`/`read_record`/sealing path production does.
"""
import json

import pytest
from content.archiver import Archiver
from content.book_reference import (
    ACL_KINDS,
    BOOK_REFERENCE_LOCAL_TYPE,
    BOOK_REFERENCE_YTYPE,
    MAX_REFERENCE_DEPTH,
    PROMOTED_FROM_FIELDS,
    PROMOTED_FROM_REQUIRED,
    PUBLIC_ACL_KIND,
    SKIP_CYCLE,
    SKIP_DEPTH,
    SKIP_MALFORMED,
    SKIP_REASONS,
    SKIP_UNREADABLE,
    Attached,
    BookReferenceError,
    Skipped,
    attach_references,
    build_book_reference,
    build_promoted_from,
    file_book_reference,
    is_public_reference,
)
from content.crypto import generate_key
from content.databook import Databook
from content.store import ContentStore, LocalDirBackend
from test_databook import NOTE_TYPE, ChainedMnembook, _note

COMMITTED = "2026-07-28T00:00:00Z"


class Deployment:
    """A set of real books over ONE shared content store, plus the `opener` a walk resolves through.

    Each book gets its OWN chain stub (the stub holds a single custodian root, so two books sharing one
    would clash on CAS) but they share the store, which is content-addressed and therefore safe to share —
    the same shape as real books in one deployment. `opener` returns only books added with `access=True`, so
    a private target is modelled by the gate saying no, exactly as it does in production."""

    def __init__(self, tmp_path):
        self.store = ContentStore(LocalDirBackend(str(tmp_path)))
        self.books = {}
        self.readable = set()

    def make(self, book_uuid, channel_id, *, access=True):
        book = Databook(Archiver(self.store, ChainedMnembook()), channel_id=channel_id,
                        book_uuid=book_uuid, key=generate_key())
        book.define_type(NOTE_TYPE, signer="s")
        book.anchor(signer="s", committed_at=COMMITTED)
        self.books[(book_uuid, channel_id)] = book
        if access:
            self.readable.add((book_uuid, channel_id))
        return book

    def opener(self, book_uuid, channel_id):
        if (book_uuid, channel_id) not in self.readable:
            return None                      # no access — the private-target case
        return self.books.get((book_uuid, channel_id))


@pytest.fixture()
def dep(tmp_path):
    return Deployment(tmp_path)


def _note_at(book, path, name):
    from uuid import NAMESPACE_URL, uuid5
    book.file_record(dict(_note(body=name), name=name, uuid=str(uuid5(NAMESPACE_URL, f"note:{path}"))),
                     path, signer="s")


def _ref(book, at_path, target, *, display_name="Shared", acl_kind="reader"):
    kuri, path = file_book_reference(book, at_path, book_uuid=target[0], channel_id=target[1],
                                     display_name=display_name, acl_kind=acl_kind, signer="s")
    book.anchor(signer="s", committed_at=COMMITTED)
    return kuri, path


# ---- the type doc: a property living in a docstring or a default is not pinned ------------------------

def test_type_doc_shape_is_pinned():
    """The field list and version, written out. A new property (or a rename) without a deliberate edit here
    goes red — and separately, `tests/test_book_local_type_golden.py` freezes the same set keyed by
    `$version`, so an ADDITION with the version frozen at 1.0.0 is the D1 defect and fails there too."""
    assert BOOK_REFERENCE_LOCAL_TYPE["name"] == "book_reference"
    assert BOOK_REFERENCE_LOCAL_TYPE["$version"] == "1.1.0"
    assert BOOK_REFERENCE_LOCAL_TYPE["$role"] == "type-definition"
    assert BOOK_REFERENCE_LOCAL_TYPE["inherits_from"] == ["/ytypes/base/"]
    assert sorted(BOOK_REFERENCE_LOCAL_TYPE["schema"]["properties"]) == [
        "acl_kind", "book_uuid", "channel_id", "display_name", "promoted_from"]
    # `promoted_from` is deliberately ABSENT from `required` — optional on the type, mandatory on the
    # promotion path. See `test_a_reference_that_records_no_promotion_files_without_provenance` for the
    # reason (a reference to a book that already existed has no fork to describe, and forcing one would
    # make callers fabricate provenance) and the bootstrap suite's
    # `test_a_promotion_always_records_promoted_from` for where the mandate is actually enforced.
    assert sorted(BOOK_REFERENCE_LOCAL_TYPE["schema"]["required"]) == [
        "acl_kind", "book_uuid", "channel_id", "display_name"]
    assert BOOK_REFERENCE_YTYPE == "/ytypes/book_reference/"


def test_no_pinned_root_field_exists():
    """Rule 1: it tracks the TIP and there is NO pinned-root variant in P1. An overloaded "sometimes live"
    field is the named failure mode, so the absence of one is pinned rather than left to review — adding
    `root_kuri`/`pinned`/`mode`/`as_of` to make a pin expressible must break a test.

    CHECKED NESTED TOO, since 1.1.0 gave this type its first sub-object. `promoted_from` carries historical
    coordinates of the SOURCE book — a different book, never consulted during resolution — so it is not a
    pin; but "it's inside an object, so rule 1 doesn't reach it" is exactly how a pin would arrive, and the
    top-level-only check would not have said a word."""
    banned = {"root_kuri", "pinned", "pinned_root", "mode", "as_of", "as_of_root_kuri"}
    props = set(BOOK_REFERENCE_LOCAL_TYPE["schema"]["properties"])
    assert props & banned == set()
    for name, sub in BOOK_REFERENCE_LOCAL_TYPE["schema"]["properties"].items():
        assert set(sub.get("properties") or {}) & banned == set(), f"a pin-shaped key inside {name!r}"


# ---- `promoted_from` — the promotion-provenance edge (added at $version 1.1.0) -----------------------
# The design plan (`docs/shared-folder-as-book-design-plan.md`, mnem-cloud, merged as #225) requires it of
# any reference a promotion created: "a required field, not an optional nicety". Every expectation here is
# a literal for the usual reason — reading the key set off `PROMOTED_FROM_FIELDS` alone would let a rename
# or a dropped key sail through, so the strings are written out AND cross-checked against the constant.

def test_promoted_from_shape_is_pinned():
    """The sub-record's key set and its own `required` list, written out. This is the provenance an auditor
    reads years later; a key silently dropped from it is not recoverable after the fact."""
    assert PROMOTED_FROM_FIELDS == ("book_uuid", "channel_id", "commit_kuri", "folder_path")
    sub = BOOK_REFERENCE_LOCAL_TYPE["schema"]["properties"]["promoted_from"]
    assert sub["type"] == "object"
    assert sorted(sub["properties"]) == ["book_uuid", "channel_id", "commit_kuri", "folder_path"]
    # EVERY key required, including `commit_kuri` — see the next test for why that is not a contradiction
    # with it being nullable.
    assert sorted(sub["required"]) == ["book_uuid", "channel_id", "commit_kuri", "folder_path"]
    assert sorted(PROMOTED_FROM_REQUIRED) == sorted(PROMOTED_FROM_FIELDS)


def test_commit_kuri_is_required_as_a_key_but_nullable_as_a_value():
    """The asymmetry, pinned because it looks like a mistake and is not. A source book can legitimately have
    no commit head at promotion time (local unanchored commits give it a root and no chain head), so a
    non-null value cannot be demanded — but OMITTING the key would make "there was none" and "this build
    forgot to record one" the same record, and only one of those is a fact about the promotion."""
    sub = BOOK_REFERENCE_LOCAL_TYPE["schema"]["properties"]["promoted_from"]
    assert sub["properties"]["commit_kuri"]["type"] == ["string", "null"]
    assert "commit_kuri" in sub["required"]
    got = build_promoted_from(book_uuid="A", channel_id=3, folder_path="/docs/shared", commit_kuri=None)
    assert got == {"book_uuid": "A", "channel_id": 3, "commit_kuri": None,
                   "folder_path": "/docs/shared"}
    assert "commit_kuri" in got                      # present-and-null, not absent
    # and the OTHER three are not nullable — a null there would be a record that only looks walkable
    for key in ("book_uuid", "folder_path"):
        with pytest.raises(BookReferenceError):
            build_promoted_from(**{**{"book_uuid": "A", "channel_id": 3, "folder_path": "/d",
                                     "commit_kuri": "k"}, key: None})
    with pytest.raises(BookReferenceError):
        build_promoted_from(book_uuid="A", channel_id=None, folder_path="/d", commit_kuri="k")


def test_the_folder_path_is_recorded_and_is_not_redundant():
    """`folder_path` is the one key beyond the design plan's mandated three, and it is load-bearing rather
    than decorative: a promotion RE-PATHS the subtree (`/docs/shared/a.txt` in the source becomes `/a.txt`
    in the promoted book), so this prefix is the only way to map a leaf in the target back to where it came
    from. Nothing else on the reference carries it — the target's `book_uuid`/`channel_id` describe the
    DESTINATION, and the leaf does not store its own path."""
    assert "folder_path" in PROMOTED_FROM_FIELDS
    ref = build_book_reference("/docs/shared", book_uuid="B", channel_id=2, display_name="d",
                               acl_kind="reader",
                               promoted_from=build_promoted_from(
                                   book_uuid="A", channel_id=1, folder_path="/docs/shared",
                                   commit_kuri="blake3://commit-7"))
    assert ref["promoted_from"]["folder_path"] == "/docs/shared"
    assert ref["promoted_from"]["book_uuid"] == "A"        # the SOURCE, not the target
    assert ref["book_uuid"] == "B"                         # the target, unchanged


def test_provenance_is_recorded_whole_or_not_at_all():
    """A PARTIAL `promoted_from` raises rather than filing. The failure it prevents is the nastiest kind:
    a record that looks walkable, is not, and is unfalsifiable by the time anyone tries."""
    full = {"book_uuid": "A", "channel_id": 1, "commit_kuri": "k", "folder_path": "/d"}
    for dropped in ("book_uuid", "channel_id", "commit_kuri", "folder_path"):
        partial = {k: v for k, v in full.items() if k != dropped}
        with pytest.raises(BookReferenceError, match="promoted_from"):
            build_book_reference("/r", book_uuid="B", channel_id=2, display_name="d",
                                 acl_kind="reader", promoted_from=partial)
    # the shape is CLOSED as well as complete — a stray key is refused, not quietly sealed in forever
    with pytest.raises(BookReferenceError, match="unknown key"):
        build_book_reference("/r", book_uuid="B", channel_id=2, display_name="d", acl_kind="reader",
                             promoted_from={**full, "root_kuri": "blake3://sneaky"})
    with pytest.raises(BookReferenceError, match="must be an object"):
        build_book_reference("/r", book_uuid="B", channel_id=2, display_name="d", acl_kind="reader",
                             promoted_from="src=A@ch1")           # the old free-text shape


def test_a_reference_that_records_no_promotion_files_without_provenance(dep):
    """THE REQUIRED-VS-OPTIONAL DECISION, pinned. `promoted_from` is optional ON THE TYPE because a
    `book_reference` is not promotion-only: it is the general "attach another book here" leaf, and a
    reference to a book that ALREADY EXISTED (a `connect_book` grant, a `username_card` pointer) has no
    fork to describe. Schema-requiring it would force those callers to FABRICATE source coordinates, which
    is strictly worse than an absent record — unfalsifiable, and it poisons the audit walk the field exists
    to serve.

    So: the key is OMITTED, not null (a null would be a positive claim that provenance was sought and found
    absent), and the record still validates strict against the book's own 1.1.0 copy."""
    a = dep.make("A", 1)
    dep.make("B", 2)
    _kuri, path = _ref(a, "/shared/timeline.yobj", ("B", 2))
    assert "promoted_from" not in a.read_record(path)
    assert build_book_reference("/r", book_uuid="B", channel_id=2, display_name="d",
                               acl_kind="reader").get("promoted_from", "absent") == "absent"


def test_a_promotion_reference_round_trips_its_provenance_through_a_real_book(dep):
    """End to end over a real sealed leaf: what goes in comes back out, and it survives the seal (the
    reference to a private target is sealed, so this also proves the provenance is not being dropped by the
    sealing path)."""
    a = dep.make("A", 1)
    dep.make("B", 2)
    prov = build_promoted_from(book_uuid="A", channel_id=1, folder_path="/shared",
                              commit_kuri="blake3://commit-7")
    _kuri, path = file_book_reference(a, "/shared/timeline.yobj", book_uuid="B", channel_id=2,
                                     display_name="Shared", acl_kind="reader", signer="s",
                                     promoted_from=prov)
    a.anchor(signer="s", committed_at=COMMITTED)
    assert a.read_record(path)["promoted_from"] == {
        "book_uuid": "A", "channel_id": 1, "commit_kuri": "blake3://commit-7",
        "folder_path": "/shared"}


def test_a_malformed_promoted_from_is_refused_before_the_type_doc_is_touched(dep):
    """ORDER, not just outcome. `build_book_reference` validates BEFORE `ensure_book_reference_type` runs,
    so a bad provenance argument costs nothing: no type doc registered, no record written, nothing to clean
    up. (The same ordering discipline `bootstrap.share_folder` needs at a much higher price — there, a late
    validation stranded a provisioned book and left the source book's projection corrupted.)"""
    a = dep.make("A", 1)
    assert not a.has_path("/.ytypes/book_reference.ytype")
    with pytest.raises(BookReferenceError):
        file_book_reference(a, "/shared/timeline.yobj", book_uuid="B", channel_id=2, display_name="d",
                            acl_kind="reader", signer="s", promoted_from={"book_uuid": "A"})
    assert not a.has_path("/.ytypes/book_reference.ytype")     # the type doc was NOT registered
    assert not a.has_path("/shared/timeline.yobj")             # and no leaf was written


def test_acl_kind_vocabulary_is_closed_and_pinned():
    assert ACL_KINDS == ("public", "reader", "writer", "custodian")
    assert PUBLIC_ACL_KIND == "public"
    assert BOOK_REFERENCE_LOCAL_TYPE["schema"]["properties"]["acl_kind"]["x:enum"] == [
        "public", "reader", "writer", "custodian"]
    with pytest.raises(BookReferenceError):
        build_book_reference("/r.yobj", book_uuid="B", channel_id=2, display_name="d", acl_kind="admin")


def test_skip_reason_vocabulary_is_pinned():
    """A client renders these markers, so the strings are an interface, not internal names."""
    assert (SKIP_UNREADABLE, SKIP_MALFORMED, SKIP_CYCLE, SKIP_DEPTH) == (
        "unreadable", "malformed", "cycle", "depth_exceeded")
    assert SKIP_REASONS == ("unreadable", "malformed", "cycle", "depth_exceeded")


def test_build_requires_both_halves_of_the_pointer_and_a_display_name():
    with pytest.raises(BookReferenceError):
        build_book_reference("/r.yobj", book_uuid="", channel_id=2, display_name="d", acl_kind="reader")
    with pytest.raises(BookReferenceError):
        build_book_reference("/r.yobj", book_uuid="B", channel_id=None, display_name="d", acl_kind="reader")
    with pytest.raises(BookReferenceError):
        build_book_reference("/r.yobj", book_uuid="B", channel_id=2, display_name="", acl_kind="reader")


def test_uuid_is_per_path_and_target_not_per_target_alone():
    """Re-filing at the same folder supersedes; the same target from two folders is two records. Keying on
    the target alone would have collapsed the second case into the first."""
    a = build_book_reference("/x/r.yobj", book_uuid="B", channel_id=2, display_name="d", acl_kind="reader")
    b = build_book_reference("/x/r.yobj", book_uuid="B", channel_id=2, display_name="other", acl_kind="public")
    c = build_book_reference("/y/r.yobj", book_uuid="B", channel_id=2, display_name="d", acl_kind="reader")
    assert a["uuid"] == b["uuid"]      # same folder + target -> supersede
    assert a["uuid"] != c["uuid"]      # different folder -> a distinct reference


# ---- PROPERTY 1 — SEALED BY DEFAULT (rule 4) ----------------------------------------------------------
# MUTATION M4: in `file_book_reference`, `public=is_public_reference(ref)` -> `public=True`.
# `test_a_reference_to_a_private_target_is_filed_sealed` goes RED: the raw store bytes parse as the
# reference yObj, i.e. every reader of the PARENT book learns the private target's shape.

def test_a_reference_to_a_private_target_is_filed_sealed(dep):
    """A reference TO a private target is itself a disclosure, so the leaf must be sealed. Checked on the
    RAW STORE BYTES (`read_public` bypasses unsealing), not on a flag — the bytes are what a reader without
    the book key actually gets."""
    a = dep.make("A", 1)
    dep.make("B", 2, access=False)
    _kuri, path = _ref(a, "/shared/timeline.yobj", ("B", 2), acl_kind="reader")
    raw = a.read_public(path)
    with pytest.raises(ValueError):        # sealed: the plaintext yObj is NOT recoverable without the key
        json.loads(raw)
    assert b"B" not in raw or b"book_reference" not in raw
    assert a.read_record(path)["book_uuid"] == "B"     # the key-holder still reads it


def test_a_reference_to_a_public_target_is_filed_public(dep):
    """The one case where unsealed is correct (rule 3): the target's channel is directly readable anyway, so
    the reference discloses nothing that is not already public, and a keyless reader can follow it."""
    a = dep.make("A", 1)
    dep.make("P", 7)
    _kuri, path = _ref(a, "/shared/public.yobj", ("P", 7), acl_kind="public")
    assert json.loads(a.read_public(path))["book_uuid"] == "P"


def test_is_public_reference_is_the_single_authority_for_sealing():
    assert is_public_reference({"acl_kind": "public"}) is True
    for kind in ("reader", "writer", "custodian", "", None):
        assert is_public_reference({"acl_kind": kind}) is False
    assert is_public_reference({}) is False           # fail-closed: no acl_kind -> sealed
    assert is_public_reference(None) is False


def test_file_book_reference_exposes_no_public_flag():
    """Rule 4 made unrepresentable rather than merely discouraged: there is no `public=` to get backwards."""
    import inspect
    assert "public" not in inspect.signature(file_book_reference).parameters


# ---- PROPERTY 2 — DEGRADE, NEVER FAIL (rule 5) --------------------------------------------------------
# There are FOUR independent ways a reference can be unreadable, so there are four mutations, not one — and
# each covers a different test (see the MUTATION LOG in the module docstring): M5 the target the opener
# refuses, M3 a target that opens but cannot be listed, M6 the reference LEAF itself, M7 a leaf that parses
# but is not a well-formed reference. In every case the folder's OTHER entries must still come back; the
# failure the mutations expose is the same each time — one inaccessible reference raises out of the walk and
# the whole folder becomes unlistable.

def test_a_folder_with_an_unreadable_reference_still_lists_its_other_entries(dep):
    """The headline degrade: a folder holding two notes and a reference the reader cannot open still returns
    BOTH notes, and reports the reference as a marker instead of raising."""
    a = dep.make("A", 1)
    dep.make("B", 2, access=False)                    # private target — the opener will say no
    _note_at(a, "/shared/one.yobj", "one")
    _note_at(a, "/shared/two.yobj", "two")
    a.anchor(signer="s", committed_at=COMMITTED)
    _ref(a, "/shared/timeline.yobj", ("B", 2), display_name="Bee's timeline", acl_kind="reader")

    view = attach_references(a, "/shared", opener=dep.opener)

    assert sorted(c.label for c in view.entries) == ["/shared/one.yobj", "/shared/two.yobj"]
    assert view.attached == ()
    assert len(view.skipped) == 1
    skip = view.skipped[0]
    assert skip.reason == "unreadable"
    assert skip.at_path == "/shared/timeline.yobj"
    # the marker carries enough to render "shared folder — you don't have access" with NO 403 round trip
    assert (skip.display_name, skip.acl_kind, skip.book_uuid, skip.channel_id) == (
        "Bee's timeline", "reader", "B", 2)


def test_an_opener_that_raises_is_a_skip_not_a_walk_failure(dep):
    a = dep.make("A", 1)
    dep.make("B", 2)
    _note_at(a, "/shared/one.yobj", "one")
    a.anchor(signer="s", committed_at=COMMITTED)
    _ref(a, "/shared/timeline.yobj", ("B", 2))

    def boom(book_uuid, channel_id):
        raise RuntimeError("index down")

    view = attach_references(a, "/shared", opener=boom)
    assert [c.label for c in view.entries] == ["/shared/one.yobj"]
    assert [s.reason for s in view.skipped] == ["unreadable"]


def test_a_target_that_opens_but_cannot_be_read_is_a_marker_not_an_empty_folder(dep):
    """"No access" must not render as "empty folder". A target whose listing fails is a `Skipped`, which is
    why `_list_or_none` returns None rather than `[]` — the two states are genuinely different to a reader."""
    a = dep.make("A", 1)
    b = dep.make("B", 2)
    _ref(a, "/shared/timeline.yobj", ("B", 2))

    class Unreadable:
        book_uuid, channel_id = "B", 2

        def list(self, path="/"):
            raise RuntimeError("root kuri gone")

        def read_record(self, path):
            raise RuntimeError("no key")

    view = attach_references(a, "/shared", opener=lambda u, c: Unreadable())
    assert view.attached == () and [s.reason for s in view.skipped] == ["unreadable"]
    # and the contrast: the same target, readable and genuinely empty, ATTACHES (empty != inaccessible)
    view2 = attach_references(a, "/shared", opener=lambda u, c: b)
    assert len(view2.attached) == 1 and view2.skipped == ()


def test_a_malformed_reference_leaf_degrades_instead_of_raising(dep):
    """A leaf carrying the reference ytype but not a well-formed reference (a foreign or corrupt write that
    never went through `file_book_reference`'s validation) is a marker, not an exception."""
    a = dep.make("A", 1)
    _note_at(a, "/shared/one.yobj", "one")
    a._tree.file("/shared/broken.yobj", json.dumps({"ytype": BOOK_REFERENCE_YTYPE, "display_name": "X"})
                 .encode("utf-8"), key=a.key, signer="s", ytype=BOOK_REFERENCE_YTYPE)
    a.anchor(signer="s", committed_at=COMMITTED)

    view = attach_references(a, "/shared", opener=dep.opener)
    assert [c.label for c in view.entries] == ["/shared/one.yobj"]
    assert [s.reason for s in view.skipped] == ["malformed"]
    assert view.skipped[0].display_name == "X"


def test_an_unreadable_reference_LEAF_degrades_too_not_only_an_unreadable_target(dep):
    """The other half of the degrade, which is easy to leave unpinned: the failure can be reading the
    REFERENCE LEAF itself (a reader listing a folder whose reference leaf is sealed to a key it does not
    hold), not just opening the target. The folder's other entries must still come back.

    This test exists because mutation-checking found `_read_reference`'s `except` was covered by NOTHING —
    every other degrade test fails at the target, so removing that `except` left the suite green."""
    a = dep.make("A", 1)
    _note_at(a, "/shared/one.yobj", "one")
    a.anchor(signer="s", committed_at=COMMITTED)
    _ref(a, "/shared/timeline.yobj", ("B", 2))

    class KeylessReader:
        """Lists fine (the folder yObjs are readable) but cannot unseal a leaf — no content key."""
        book_uuid, channel_id = "A", 1

        def list(self, path="/"):
            return a.list(path)

        def read_record(self, path):
            raise RuntimeError("cannot unseal without the book key")

    view = attach_references(KeylessReader(), "/shared", opener=dep.opener)
    assert [c.label for c in view.entries] == ["/shared/one.yobj"]
    assert [s.reason for s in view.skipped] == ["unreadable"]
    assert view.skipped[0].at_path == "/shared/timeline.yobj"
    # nothing else is knowable — the leaf never parsed, so the marker is the path alone
    assert (view.skipped[0].book_uuid, view.skipped[0].display_name) == (None, None)


def test_an_absent_folder_lists_empty_rather_than_raising(dep):
    a = dep.make("A", 1)
    view = attach_references(a, "/nothing/here", opener=dep.opener)
    assert view.entries == () and view.attached == () and view.skipped == ()


# ---- PROPERTY 3 — CYCLE DETECTION (rule 6) ------------------------------------------------------------
# MUTATION M2: delete the `if pointer in seen: return Skipped(reason=SKIP_CYCLE, **marker)` branch in
# `_follow`. All three tests below go RED — and with the depth bound still in place they go red on the
# REASON ("depth_exceeded", after re-walking A/B/A/B to the budget) rather than hanging. That is exactly why
# the two bounds are not interchangeable: the depth bound alone loses the diagnosis and does needless work,
# while without EITHER the walk recurses forever.

def test_a_to_b_to_a_terminates_with_a_cycle_marker(dep):
    """A->B->A is expressible, so it is bounded in code. B's reference back to A is skipped `cycle`; the walk
    terminates (no hang, no RecursionError) and A's own attach of B still succeeds."""
    a = dep.make("A", 1)
    b = dep.make("B", 2)
    _ref(a, "/shared/bee.yobj", ("B", 2), display_name="Bee")
    _ref(b, "/back-to-a.yobj", ("A", 1), display_name="Ay")

    view = attach_references(a, "/shared", opener=dep.opener)

    assert len(view.attached) == 1
    attached = view.attached[0]
    assert attached.book_uuid == "B" and attached.channel_id == 2
    assert attached.view.book_uuid == "B" and attached.view.depth == 1
    assert [s.reason for s in attached.view.skipped] == ["cycle"]
    assert attached.view.skipped[0].book_uuid == "A"


def test_a_self_reference_is_a_cycle(dep):
    """The degenerate case: the starting book is seeded into `seen`, so A->A is caught at hop 1."""
    a = dep.make("A", 1)
    _ref(a, "/self.yobj", ("A", 1), display_name="Me")
    view = attach_references(a, "/", opener=dep.opener)
    assert view.attached == () and [s.reason for s in view.skipped] == ["cycle"]


def test_a_longer_cycle_a_to_b_to_c_to_a_terminates(dep):
    a, b, c = dep.make("A", 1), dep.make("B", 2), dep.make("C", 3)
    _ref(a, "/bee.yobj", ("B", 2))
    _ref(b, "/see.yobj", ("C", 3))
    _ref(c, "/back.yobj", ("A", 1))
    view = attach_references(a, "/", opener=dep.opener)
    deepest = view.attached[0].view.attached[0].view
    assert deepest.book_uuid == "C" and deepest.depth == 2
    assert [s.reason for s in deepest.skipped] == ["cycle"]


# ---- PROPERTY 4 — THE DEPTH BOUND (rule 6) ------------------------------------------------------------
# MUTATION M1: `MAX_REFERENCE_DEPTH = 4` -> `3` in content/book_reference.py. Both
# `test_max_reference_depth_is_four` and `test_a_chain_of_distinct_books_is_cut_at_the_default_bound` go
# RED. The second is the one that matters: it exercises the DEFAULT over a real 6-book chain rather than
# restating the literal, so the bound cannot be quietly changed while the tests stay green.

def test_max_reference_depth_is_four():
    assert MAX_REFERENCE_DEPTH == 4


def _chain(dep, uuids):
    """Books `uuids[0] -> uuids[1] -> ... ` each referencing the next at its root. All DISTINCT, so cycle
    detection can never fire and only the depth bound can stop the walk."""
    books = [dep.make(u, i + 1) for i, u in enumerate(uuids)]
    for i, book in enumerate(books[:-1]):
        _ref(book, f"/next-{uuids[i + 1]}.yobj", (uuids[i + 1], i + 2), display_name=f"to {uuids[i + 1]}")
    return books


def test_a_chain_of_distinct_books_is_cut_at_the_default_bound(dep):
    """Six distinct books, A->B->C->D->E->F, walked with the DEFAULT bound. Four hops resolve (B,C,D,E at
    depths 1..4); the fifth is skipped `depth_exceeded`. No cycle set could ever stop this chain — every
    book is distinct — which is why the depth bound is a separate, independently necessary guard."""
    books = _chain(dep, ["A", "B", "C", "D", "E", "F"])
    assert len(books) == 6

    view = attach_references(books[0], "/", opener=dep.opener)

    # walk down the attachments, collecting the book at each hop
    hops, cur = [], view
    while cur.attached:
        cur = cur.attached[0].view
        hops.append((cur.book_uuid, cur.depth))
    assert hops == [("B", 1), ("C", 2), ("D", 3), ("E", 4)]      # exactly four hops resolved
    assert [s.reason for s in cur.skipped] == ["depth_exceeded"]
    assert cur.skipped[0].book_uuid == "F"                       # the 5th hop, refused
    assert cur.skipped[0].display_name == "to F"                 # still renderable


def test_the_depth_bound_is_enforced_from_the_argument_too(dep):
    """`max_depth=1` resolves one hop and refuses the second — the bound is a real parameter, not only a
    module constant, so a caller with a tighter budget gets it."""
    books = _chain(dep, ["A", "B", "C"])
    view = attach_references(books[0], "/", opener=dep.opener, max_depth=1)
    inner = view.attached[0].view
    assert inner.book_uuid == "B" and inner.depth == 1
    assert [s.reason for s in inner.skipped] == ["depth_exceeded"]


def test_max_depth_zero_attaches_nothing(dep):
    books = _chain(dep, ["A", "B"])
    view = attach_references(books[0], "/", opener=dep.opener, max_depth=0)
    assert view.attached == () and [s.reason for s in view.skipped] == ["depth_exceeded"]


# ---- rule 2: resolution does not change the source ypath ---------------------------------------------

def test_resolution_is_pure_read_and_rewrites_nothing_on_the_source_side(dep):
    """Rule 2. `attach_references` takes no signer; this pins that it also files nothing — the source book's
    pending changelog and root are untouched, and the reference leaf keeps its original path."""
    a = dep.make("A", 1)
    dep.make("B", 2)
    _kuri, path = _ref(a, "/shared/timeline.yobj", ("B", 2))
    assert a.pending == ()                          # the `_ref` helper anchored
    root_before = a._tree.root_kuri

    view = attach_references(a, "/shared", opener=dep.opener)

    assert a.pending == ()
    assert a._tree.root_kuri == root_before
    assert view.attached[0].at_path == path == "/shared/timeline.yobj"
    assert a.read_record("/shared/timeline.yobj")["book_uuid"] == "B"


# ---- the attach itself: the referenced book's content shows up at the folder --------------------------

def test_the_referenced_books_entries_appear_at_the_folder(dep):
    """The encounter: walking A's `/shared` yields B's own children grafted in at the reference's path."""
    a = dep.make("A", 1)
    b = dep.make("B", 2)
    _note_at(b, "/post-1.yobj", "p1")
    _note_at(b, "/post-2.yobj", "p2")
    b.anchor(signer="s", committed_at=COMMITTED)
    _ref(a, "/shared/timeline.yobj", ("B", 2), display_name="Bee's timeline", acl_kind="reader")

    view = attach_references(a, "/shared", opener=dep.opener)

    assert isinstance(view.attached[0], Attached)
    assert (view.attached[0].display_name, view.attached[0].acl_kind) == ("Bee's timeline", "reader")
    assert sorted(c.label for c in view.attached[0].view.entries) == [
        "/.ytypes", "/post-1.yobj", "/post-2.yobj"]


def test_a_reference_leaf_is_lifted_out_of_entries(dep):
    """A reference is STRUCTURE, not content: it must not also appear as an ordinary entry, or a client
    would render the attached book twice (once as a folder, once as a stray .yobj)."""
    a = dep.make("A", 1)
    dep.make("B", 2)
    _note_at(a, "/shared/one.yobj", "one")
    a.anchor(signer="s", committed_at=COMMITTED)
    _ref(a, "/shared/timeline.yobj", ("B", 2))
    view = attach_references(a, "/shared", opener=dep.opener)
    assert [c.label for c in view.entries] == ["/shared/one.yobj"]
    assert len(view.attached) == 1


def test_it_tracks_the_tip_a_later_write_to_the_target_is_visible(dep):
    """Rule 1, behaviourally: the reference is not a snapshot. Content filed into the target AFTER the
    reference was written shows up on the next walk, with no re-write on the source side."""
    a = dep.make("A", 1)
    b = dep.make("B", 2)
    _ref(a, "/shared/timeline.yobj", ("B", 2))
    before = attach_references(a, "/shared", opener=dep.opener).attached[0].view
    assert [c.label for c in before.entries] == ["/.ytypes"]

    _note_at(b, "/post-late.yobj", "late")
    b.anchor(signer="s", committed_at=COMMITTED)

    after = attach_references(a, "/shared", opener=dep.opener).attached[0].view
    assert sorted(c.label for c in after.entries) == ["/.ytypes", "/post-late.yobj"]


def test_sibling_references_resolve_independently(dep):
    """One inaccessible reference must not take out its readable sibling (rule 5, at the folder level)."""
    a = dep.make("A", 1)
    dep.make("OK", 2)
    dep.make("NO", 3, access=False)
    _ref(a, "/shared/ok.yobj", ("OK", 2), display_name="Readable")
    _ref(a, "/shared/no.yobj", ("NO", 3), display_name="Private")

    view = attach_references(a, "/shared", opener=dep.opener)
    assert [x.book_uuid for x in view.attached] == ["OK"]
    assert [(s.book_uuid, s.reason) for s in view.skipped] == [("NO", "unreadable")]


# ---- the promotion story this type exists for ---------------------------------------------------------

def test_a_pointer_resolves_the_same_before_and_after_promotion(dep):
    """WHY this type exists. A timeline starts as a subtree of a shared book and is later promoted to its own
    book; the shared book keeps a `book_reference` where the subtree hung. A reader following the SAME
    `{book_uuid, channel_id}` pointer to the shared book reaches the timeline's posts either way, so the
    promotion is non-breaking. Pinned as one test because the guarantee is the pair of readings, not either
    one alone."""
    shared = dep.make("SHARED", 1)
    # BEFORE: the timeline is a subtree of the shared book
    _note_at(shared, "/timelines/ada/post-1.yobj", "p1")
    shared.anchor(signer="s", committed_at=COMMITTED)
    before = attach_references(shared, "/timelines/ada", opener=dep.opener)
    assert [c.label for c in before.entries] == ["/timelines/ada/post-1.yobj"]
    assert before.attached == ()

    # AFTER: promoted to its own book, with a reference left at the same folder path
    own = dep.make("ADA", 9)
    _note_at(own, "/post-1.yobj", "p1")
    own.anchor(signer="s", committed_at=COMMITTED)
    promoted = dep.make("SHARED2", 4)
    _ref(promoted, "/timelines/ada.yobj", ("ADA", 9), display_name="ada", acl_kind="reader")

    after = attach_references(promoted, "/timelines", opener=dep.opener)
    assert [c.label for c in after.attached[0].view.entries if c.label.endswith(".yobj")] == [
        "/post-1.yobj"]
    assert after.attached[0].display_name == "ada"


# ---- registration: the write path is version-aware (the D1/#422 F1 lesson) ----------------------------

def test_filing_a_reference_registers_the_type_on_the_write_path(dep):
    """A `$version` bump applied only at book founding is INERT for the books that need it (#422 F1), so
    every reference write funnels through register-or-UPGRADE. Here: a book that never registered the type
    can still file a reference, because the filer registers it first."""
    a = dep.make("A", 1)
    assert not a.has_path("/.ytypes/book_reference.ytype")
    _ref(a, "/shared/timeline.yobj", ("B", 2))
    doc = json.loads(a.retrieve("/.ytypes/book_reference.ytype"))
    assert doc["name"] == "book_reference" and doc["$version"] == "1.1.0"


def _older_copy(**overrides):
    """A narrower copy of the type doc, as an older build would have left it in a book."""
    import copy
    old = copy.deepcopy(BOOK_REFERENCE_LOCAL_TYPE)
    old["schema"]["properties"].pop("acl_kind")
    old["schema"]["required"] = ["book_uuid", "channel_id", "display_name"]
    old.update(overrides)
    return old


def test_a_stale_copy_in_the_book_is_upgraded_so_the_new_field_files(dep):
    """The upgrade path proven on THIS type, not merely asserted of the mechanism. A book carrying a
    PRE-VERSIONING copy (no `$version`, which `_semver` sorts oldest) has it superseded on the write path,
    so a record carrying `acl_kind` files where it would otherwise be rejected strict."""
    a = dep.make("A", 1)
    old = _older_copy()
    old.pop("$version")
    a.define_type(old, signer="s")
    a.anchor(signer="s", committed_at=COMMITTED)
    assert "acl_kind" not in json.loads(a.retrieve("/.ytypes/book_reference.ytype"))["schema"]["properties"]

    _ref(a, "/shared/timeline.yobj", ("B", 2), acl_kind="reader")   # rejected strict on the older copy

    doc = json.loads(a.retrieve("/.ytypes/book_reference.ytype"))
    assert doc["$version"] == "1.1.0" and "acl_kind" in doc["schema"]["properties"]
    assert a.read_record("/shared/timeline.yobj")["acl_kind"] == "reader"


def test_a_book_stuck_at_1_0_0_is_upgraded_so_a_promoted_from_record_files(dep):
    """THE D1 PROOF FOR THIS BUMP, on this type, against a copy at the REAL previous version — not the
    mechanism asserted in the abstract and not a pre-versioning copy (the test above already covers that
    case, and a doc with NO `$version` sorts oldest, so it would pass even if 1.1.0 had never been written).

    Here the book holds a well-formed 1.0.0 copy, exactly as every book provisioned before this change does.
    `ensure_book_reference_type` on the WRITE PATH — reached from `file_book_reference`, which calls it after
    building the record and BEFORE `file_record` validates it — supersedes that copy with 1.1.0, so a record
    carrying `promoted_from` files. Revert the `$version` in `BOOK_REFERENCE_LOCAL_TYPE` to 1.0.0 and this
    goes RED with a strict-validation failure on `promoted_from`, which is precisely the F1 lesson: a bump
    reachable only at founding would be INERT here, because the book that needs it already exists."""
    from content.schema import YObjValidationError
    a = dep.make("A", 1)
    dep.make("B", 2)
    old = copy_of_1_0_0()
    a.define_type(old, signer="s")
    a.anchor(signer="s", committed_at=COMMITTED)
    stored = json.loads(a.retrieve("/.ytypes/book_reference.ytype"))
    assert stored["$version"] == "1.0.0" and "promoted_from" not in stored["schema"]["properties"]

    prov = build_promoted_from(book_uuid="A", channel_id=1, folder_path="/shared",
                              commit_kuri="blake3://commit-7")
    file_book_reference(a, "/shared/timeline.yobj", book_uuid="B", channel_id=2, display_name="d",
                       acl_kind="reader", signer="s", promoted_from=prov)
    a.anchor(signer="s", committed_at=COMMITTED)

    doc = json.loads(a.retrieve("/.ytypes/book_reference.ytype"))
    assert doc["$version"] == "1.1.0" and "promoted_from" in doc["schema"]["properties"]
    assert a.read_record("/shared/timeline.yobj")["promoted_from"] == prov
    # and the counter-proof that the upgrade is what did the work: against the UN-upgraded 1.0.0 copy the
    # same record is rejected strict, so the bump is load-bearing rather than cosmetic.
    b = dep.make("C", 3)
    b.define_type(copy_of_1_0_0(), signer="s")
    b.anchor(signer="s", committed_at=COMMITTED)
    ref = build_book_reference("/shared/x.yobj", book_uuid="B", channel_id=2, display_name="d",
                               acl_kind="reader", promoted_from=prov)
    with pytest.raises(YObjValidationError, match="Additional properties"):
        b.file_record(ref, "/shared/x.yobj", signer="s")       # no `ensure_*` -> no upgrade -> rejected


def copy_of_1_0_0():
    """The type doc as 1.0.0 left it in every book provisioned before `promoted_from` — the property removed
    AND the version wound back, so this is the real predecessor rather than a doctored current doc."""
    import copy
    old = copy.deepcopy(BOOK_REFERENCE_LOCAL_TYPE)
    old["schema"]["properties"].pop("promoted_from")
    old["$version"] = "1.0.0"
    return old


def test_a_major_divergent_copy_is_not_auto_reconciled_and_the_write_fails_loudly(dep):
    """The #422 `TYPE_MAJOR_MISMATCH` verdict as it applies to THIS type, pinned because it is a surprise
    worth documenting: a book whose copy declares a DIFFERENT MAJOR (here 0.9.0 vs this build's 1.1.0) is
    deliberately NOT upgraded — a major gap is non-additive, so auto-reconciling could strip properties the
    book's own records validate against. The consequence is a HARD WRITE FAILURE rather than a silent heal,
    which is the intended behaviour and requires an explicit migration."""
    from content.schema import YObjValidationError
    a = dep.make("A", 1)
    a.define_type(_older_copy(**{"$version": "0.9.0"}), signer="s")
    a.anchor(signer="s", committed_at=COMMITTED)

    with pytest.raises(YObjValidationError):
        file_book_reference(a, "/shared/timeline.yobj", book_uuid="B", channel_id=2,
                            display_name="d", acl_kind="reader", signer="s")
    # the book's copy is left ALONE — no downgrade, no strip
    assert json.loads(a.retrieve("/.ytypes/book_reference.ytype"))["$version"] == "0.9.0"


def test_a_reference_is_strict_validated_against_the_books_own_copy(dep):
    """An unknown property must be REJECTED (`additionalProperties: False` against the book's own type doc),
    which is the whole reason the registration above has to happen on the write path."""
    from content.book_reference import ensure_book_reference_type
    from content.schema import YObjValidationError
    a = dep.make("A", 1)
    ensure_book_reference_type(a, signer="s")
    ref = build_book_reference("/shared/x.yobj", book_uuid="B", channel_id=2, display_name="d",
                               acl_kind="reader")
    ref["pinned_root"] = "blake3://nope"                     # a pin, smuggled in as an extra property
    with pytest.raises(YObjValidationError, match="Additional properties"):
        a.file_record(ref, "/shared/x.yobj", signer="s")


def test_skipped_and_attached_are_immutable_markers():
    """A client renders these; they must not be mutable state a caller can edit under the walk."""
    from dataclasses import FrozenInstanceError
    with pytest.raises(FrozenInstanceError):
        Skipped(at_path="/x", reason=SKIP_CYCLE).reason = "unreadable"
