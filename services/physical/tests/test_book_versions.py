"""`physical.book_versions` — the two readability refusals, and the one record a FORK leaves
(docs/book-versions-and-isolated-timelines.md, PR A).

Revert is NOT tested here, because it does not live here: it is one toolbox tool over one chain call
(`custodian_toolbox.tools.versions.revert_to_previous_root_kuri`), and its suite is
`services/custodian-toolbox/tests/test_version_tools.py`. What this module contributes to a revert is
`commit_for_root` — the read of the commit that already describes the target root, and the refusal that
comes with it.

The suite runs against a REAL content store (`ContentStore` over a `LocalDirBackend`) holding REAL
cascaded trees and REAL commit yObjs, and a REAL persisted `PrincipalBook` for the fork record. That is
deliberate: "a fork copies nothing" is a claim about BYTES ON A MEDIUM, and a store fake would answer it
by construction.
"""
import pytest

from _invkit import ChainedMnembook, make_book

from physical.book_versions import (BOOK_VERSION_FOLDER, BOOK_VERSION_YTYPE, FORK, BookVersionError,
                                    RootNotReadable, build_book_version, check_root_readable,
                                    commit_for_root, fork_book)

NOW = "2026-08-17T09:00:00Z"
T1 = "2026-08-17T10:00:00Z"
T2 = "2026-08-17T11:00:00Z"
CUSTODIAN = "5CustodianAddress"
BOOK = "book-under-version"
CHANNEL = 7


# ---- a real store, real trees, a real commit chain ---------------------------------------------------


def _store(tmp_path):
    from content.store import ContentStore, LocalDirBackend
    return ContentStore(LocalDirBackend(str(tmp_path / "books")))


def _tree(store, leaves):
    from content.cascade import Leaf, cascade
    entries = [Leaf(path=p, kuri=store.put(d), ytype="/ytypes/document/", size=len(d))
               for p, d in leaves]
    return cascade(entries, store).root_kuri


def _commit(store, *, seq, from_root, to_root, previous, at):
    """A REAL commit yObj in the store — the thing `commit_for_root` reads."""
    from content.commit import build_commit
    from content.tree import canonical_json
    yobj = build_commit(seq=seq, from_root=from_root, to_root=to_root, previous_commit_kuri=previous,
                        documents=[], changed=[], committed_at=at, book=BOOK)
    return store.put(canonical_json(yobj).encode("utf-8"))


def _objects(tmp_path):
    """Every blob the store holds on disk — the measure of what an act COPIED."""
    return sorted(p.name for p in (tmp_path / "books").rglob("*") if p.is_file())


class FakeChain:
    def __init__(self, root=None, head=None):
        self.roots: dict = {}
        self.heads: dict = {}

    def channel_custodian_metadata(self, channel_id):
        return self.roots.get(int(channel_id))

    def channel_commit_head(self, channel_id):
        return self.heads.get(int(channel_id))


class FakeBookMaker:
    def __init__(self):
        self.calls: list = []

    def __call__(self, *, configurator=None, signer=None, purpose=""):
        self.calls.append({"configurator": configurator, "purpose": purpose})
        return 200 + len(self.calls), f"forked-book-{len(self.calls)}"


class RecordingAnchor:
    def __init__(self):
        self.calls: list = []

    def __call__(self, *, book_uuid, channel_id, to_root, from_root, commit_kuri, signer, committed_at):
        self.calls.append({"book_uuid": book_uuid, "to_root": to_root, "from_root": from_root})


@pytest.fixture
def world(tmp_path):
    """A book with three real roots (A → B → C) and a real commit chain over them, currently on C."""
    store = _store(tmp_path)
    a = _tree(store, [("/notes.txt", b"first")])
    b = _tree(store, [("/notes.txt", b"first"), ("/added.txt", b"second")])
    c = _tree(store, [("/notes.txt", b"changed"), ("/added.txt", b"second")])
    ca = _commit(store, seq=1, from_root=None, to_root=a, previous=None, at=NOW)
    cb = _commit(store, seq=2, from_root=a, to_root=b, previous=ca, at=T1)
    cc = _commit(store, seq=3, from_root=b, to_root=c, previous=cb, at=T2)
    chain = FakeChain()
    chain.roots[CHANNEL], chain.heads[CHANNEL] = c, cc
    inv = make_book(tmp_path / "inventory", mnembook=ChainedMnembook())
    return {"store": store, "A": a, "B": b, "C": c, "CA": ca, "CC": cc,
            "chain": chain, "inv": inv, "tmp": tmp_path}


# ---- commit_for_root: revert's gate ------------------------------------------------------------------


def test_the_commit_that_already_describes_the_target_root_is_found(world):
    """Step 2 of a revert is a READ, never a construction. The commit that anchored a root was filed and
    signed when that root was genuinely the book's state; building a fresh one to describe the same root
    would put two accounts of one state in the history, and nothing decides which is true."""
    kuri, commit = commit_for_root(world["store"], world["chain"], CHANNEL, world["A"])
    assert kuri == world["CA"]
    assert commit["root_kuri"] == world["A"] and commit["seq"] == 1


def test_a_root_this_book_never_anchored_is_REFUSED(world):
    """The refusal a folder fetch structurally cannot make. A root belonging to a co-hosted book reads
    back as a perfectly good folder, so a check that only resolved the tree would let one book be pointed
    at another book's content — a book that resolves, serves, and is not its own. Membership of THIS
    channel's commit chain is what makes the target this book's own past."""
    other_book_root = _tree(world["store"], [("/somebody-elses.txt", b"readable, not ours")])
    assert check_root_readable(world["store"], other_book_root)["items"], "the fixture must be readable"
    with pytest.raises(RootNotReadable, match="not on the commit thread"):
        commit_for_root(world["store"], world["chain"], CHANNEL, other_book_root)


def test_the_off_thread_refusal_NAMES_THE_REVERT_CASE_rather_than_only_a_typo(world):
    """The refusal an operator meets after reverting, when they try to go forward again. A revert moves
    the commit head BACK, so the root they just left is off the thread and this is what answers them —
    about a root they were looking at a minute ago, mid-incident. Told only that it "was never this
    book's state" and most likely belongs to another book, they go hunting a typo or a stale replica for
    a book that is behaving exactly as designed. The message has to name the case that produced it, and
    say that the tree is still there."""
    world["chain"].heads[CHANNEL] = world["CA"]     # the thread as a revert back to root A leaves it
    with pytest.raises(RootNotReadable) as exc:
        commit_for_root(world["store"], world["chain"], CHANNEL, world["C"])
    text = str(exc.value)
    assert "LEFT BEHIND BY AN EARLIER REVERT" in text
    assert "still complete and still readable" in text, "the refusal must not read as data loss"


def test_a_channel_with_no_commit_head_has_nothing_to_revert_to(world):
    """A book that has never anchored has no history to find a target in. Answered as "nothing to revert
    to yet" rather than as a missing root, because the operator's next move is to anchor something."""
    world["chain"].heads.pop(CHANNEL)
    with pytest.raises(RootNotReadable, match="no commit head"):
        commit_for_root(world["store"], world["chain"], CHANNEL, world["A"])


def test_an_unreadable_commit_chain_is_a_READ_failure_named_as_one(world):
    """A replica that cannot produce part of its own history must not be read as a book that has lost it.
    The refusal says the store has not synced — the remedy — rather than implying the root is wrong."""
    world["chain"].heads[CHANNEL] = "blake3://" + "0" * 64
    with pytest.raises(RootNotReadable, match="could not be read"):
        commit_for_root(world["store"], world["chain"], CHANNEL, world["A"])


def test_naming_no_root_is_a_different_complaint_from_an_unreadable_one(world):
    """An empty kuri means the caller identified nothing. Reporting it as "this deployment cannot see that
    root" would send an operator to check their replica for an ask that never named a target."""
    with pytest.raises(BookVersionError) as exc:
        commit_for_root(world["store"], world["chain"], CHANNEL, "")
    assert not isinstance(exc.value, RootNotReadable)


# ---- check_root_readable: fork's gate ----------------------------------------------------------------


def test_a_real_root_reads_and_a_missing_one_is_refused(world):
    assert check_root_readable(world["store"], world["A"])["items"]
    with pytest.raises(RootNotReadable, match="cannot be resolved"):
        check_root_readable(world["store"], "blake3://" + "0" * 64)


def test_a_leaf_kuri_passed_as_a_root_is_refused(world):
    """The most plausible mistake on this path: both are kuris, a console shows them side by side, and a
    leaf pointed at as a root gives every reader a book whose root is not a folder."""
    leaf = world["store"].put(b"just some bytes, not a folder node")
    with pytest.raises(RootNotReadable):
        check_root_readable(world["store"], leaf)


# ---- the fork record ---------------------------------------------------------------------------------


def test_a_record_is_written_for_a_FORK_AND_NOTHING_ELSE():
    """The one-member vocabulary is the design, not an omission. Commits, deltas and reverts are already
    described by commit yObjs that exist and were signed when the root was real, so a record claiming to
    be one would be a second description of the same state — and two descriptions of one state is how a
    history comes to contradict itself with nothing able to adjudicate."""
    v = build_book_version(BOOK, CHANNEL, "kuri://root-a", anchored_by=CUSTODIAN,
                           source_book_uuid="source-book", anchored_at=T1)
    assert v["ytype"] == BOOK_VERSION_YTYPE and v["kind"] == FORK
    for dead in ("commit", "delta", "revert"):
        with pytest.raises(BookVersionError, match="written for a FORK"):
            build_book_version(BOOK, CHANNEL, "kuri://root-a", anchored_by=CUSTODIAN,
                               source_book_uuid="source-book", kind=dead)


def test_a_fork_record_must_state_its_SOURCE_BOOK():
    """`source_book_uuid` is the only fact this record carries that is not already on the new book's own
    commit. Without it the record is a duplicate of the commit, and the link between the two books —
    which nothing anywhere else records — is gone."""
    with pytest.raises(BookVersionError, match="source_book_uuid"):
        build_book_version(BOOK, CHANNEL, "kuri://root-a", anchored_by=CUSTODIAN, source_book_uuid="")


def test_a_fork_record_needs_an_author():
    """A fork creates a book and grants a seat on it. Unattributed, there is no record of who brought it
    into the estate."""
    with pytest.raises(BookVersionError, match="anchored_by"):
        build_book_version(BOOK, CHANNEL, "kuri://root-a", anchored_by="",
                           source_book_uuid="source-book")


def test_identity_is_book_root_and_moment_so_re_deriving_files_one_record():
    """The record is derivable from the fork act. With a random uuid, anything that re-derived it would
    file a second copy and the estate would show two forks where one happened."""
    args = dict(anchored_by=CUSTODIAN, source_book_uuid="source-book", anchored_at=T1)
    assert (build_book_version(BOOK, CHANNEL, "kuri://root-a", **args)["uuid"]
            == build_book_version(BOOK, CHANNEL, "kuri://root-a", **args)["uuid"])
    assert (build_book_version(BOOK, CHANNEL, "kuri://root-a", **{**args, "anchored_at": T2})["uuid"]
            != build_book_version(BOOK, CHANNEL, "kuri://root-a", **args)["uuid"])


# ---- fork_book ---------------------------------------------------------------------------------------


def _fork(world, at_root, maker=None, anchor=None, **kw):
    return fork_book(inventory=world["inv"], store=world["store"],
                     create_book=maker or FakeBookMaker(), anchor=anchor or RecordingAnchor(),
                     source_book_uuid=BOOK, at_root_kuri=at_root, forked_by=CUSTODIAN,
                     signer="cust", anchored_at=T2, committed_at=T2, **kw)


def test_a_fork_COPIES_NO_OBJECTS(world):
    """The claim that makes an isolated timeline cheap enough to be the default. The two books address the
    same immutable objects, so forking is one book creation and one anchor however large the tree is. A
    change that "materializes" a fork by copying the tree would keep every assertion about the returned
    COORDINATES passing while turning a constant-time act into one that scales with the book — so what is
    pinned is the medium.

    READ THE SCOPE HONESTLY: this pins the MECHANISM, with the anchor stubbed, and the mechanism is all
    that ships. The live path refuses (`custodian_toolbox.tools.versions._refuse_live_fork`) because the
    new book cannot READ these shared objects — its store is a different namespace and its key is a
    different key. `RecordingAnchor` is a no-op, so this test could not have seen that and did not; it is
    not evidence that a fork works end to end, and it stays because "if it ever runs, it must not copy"
    is still the property worth holding."""
    before = _objects(world["tmp"])
    result = _fork(world, world["B"])
    assert _objects(world["tmp"]) == before, "the fork copied content instead of sharing it"
    assert result["root_kuri"] == world["B"]
    assert check_root_readable(world["store"], world["B"])["items"]


def test_a_fork_records_the_cross_book_link(world):
    """The one thing that is not already recorded. The new book's own commit says "from: none"; nothing
    anywhere else says which book the tree came from, so without this record the two books are unrelated
    as far as the estate can tell."""
    result = _fork(world, world["A"])
    version = result["version"]
    assert version["kind"] == FORK and version["source_book_uuid"] == BOOK
    assert version["book_uuid"] == result["book_uuid"] != BOOK
    filed = world["inv"].list_book_versions(book_uuid=result["book_uuid"], kind=FORK)
    assert [r["source_book_uuid"] for r in filed] == [BOOK]


def test_an_unreadable_fork_root_creates_NO_BOOK(world):
    """Creating a book is an ON-CHAIN act — a channel, a bound uuid, a triage grant — and none of it is
    reversible from here. Checking readability afterwards would leave a permanently empty book and an
    orphan channel for every mistyped kuri, accumulating under exactly the fork-freely-discard-freely
    workflow this design exists to make cheap. Refusing first costs one read."""
    maker, anchor = FakeBookMaker(), RecordingAnchor()
    with pytest.raises(RootNotReadable):
        _fork(world, "blake3://" + "e" * 64, maker=maker, anchor=anchor)
    assert maker.calls == [], "a book was created for a root that cannot be read"
    assert anchor.calls == []
    assert world["inv"].list_book_versions() == []


def test_a_fork_source_root_need_not_be_in_THIS_channels_history(world):
    """The asymmetry with revert's gate, and it is load-bearing: a fork's source root belongs to another
    book by definition. Demanding commit-chain membership here — the check that makes revert safe — would
    refuse every legitimate fork, which is the whole act."""
    foreign = _tree(world["store"], [("/from-another-book.txt", b"shared")])
    with pytest.raises(RootNotReadable):
        commit_for_root(world["store"], world["chain"], CHANNEL, foreign)   # not this book's past
    assert _fork(world, foreign)["root_kuri"] == foreign                    # …and forking it is fine


# ---- the write path ----------------------------------------------------------------------------------


def test_a_filed_fork_record_cannot_be_REWRITTEN(world):
    """The record says a book was forked from another at a moment — a fact about the past. If it could be
    rewritten, the estate's only account of where a book's content came from could be edited afterwards
    to name a different source."""
    v = build_book_version(BOOK, CHANNEL, world["A"], anchored_by=CUSTODIAN,
                           source_book_uuid="source-book", anchored_at=T1)
    world["inv"].file_book_version(v, signer="cust", committed_at=NOW)
    with pytest.raises(BookVersionError, match="immutable"):
        world["inv"].file_book_version(dict(v, source_book_uuid="a-different-book"),
                                       signer="cust", committed_at=NOW)
    assert world["inv"].get_book_version(v["uuid"])["source_book_uuid"] == "source-book"


def test_an_IDENTICAL_re_file_is_a_no_op(world):
    """The other half of immutability. A retried fulfilment or a resumed write must not turn one fork
    into two records, and must not fail on the second attempt for a reason the operator cannot act on."""
    v = build_book_version(BOOK, CHANNEL, world["A"], anchored_by=CUSTODIAN,
                           source_book_uuid="source-book", anchored_at=T1)
    _k1, p1 = world["inv"].file_book_version(v, signer="cust", committed_at=NOW)
    _k2, p2 = world["inv"].file_book_version(dict(v), signer="cust", committed_at=NOW)
    assert p1 == p2 and len(world["inv"].list_book_versions()) == 1


def test_a_LABEL_may_be_restated_because_it_describes_rather_than_asserts(world):
    """A human's note about a fork, attached after the fact and often changed once more is known.
    Freezing it with the facts would mean the only way to correct a mislabelled fork is a second record
    for a fork that happened once."""
    args = dict(anchored_by=CUSTODIAN, source_book_uuid="source-book", anchored_at=T1)
    v = build_book_version(BOOK, CHANNEL, world["A"], label="scratch", **args)
    world["inv"].file_book_version(v, signer="cust", committed_at=NOW)
    world["inv"].file_book_version(
        build_book_version(BOOK, CHANNEL, world["A"], label="the reviewed branch", **args),
        signer="cust", committed_at=NOW)
    assert world["inv"].get_book_version(v["uuid"])["label"] == "the reviewed branch"
    assert len(world["inv"].list_book_versions()) == 1


def test_the_write_path_re_checks_the_kind_vocabulary(world):
    """`x:enum` is an extension keyword jsonschema ignores, and this path accepts any dict. A record filed
    as `kind="revert"` would be exactly the second description of an already-described state that the
    builder refuses — and, because the record is immutable, it could never be corrected."""
    v = build_book_version(BOOK, CHANNEL, world["A"], anchored_by=CUSTODIAN,
                           source_book_uuid="source-book", anchored_at=T1)
    with pytest.raises(BookVersionError, match="kind must be one of"):
        world["inv"].file_book_version(dict(v, kind="revert"), signer="cust", committed_at=NOW)


def test_the_record_lands_on_the_book_and_reads_back_whole(world):
    """The end-to-end: the fork record is a real leaf in a real persisted book, under the sharded record
    folder, and survives being read back through the book's own reader."""
    result = _fork(world, world["A"], label="pre-migration")
    assert result["path"].split("/")[1] == BOOK_VERSION_FOLDER
    stored = world["inv"].get_book_version(result["uuid"])
    assert stored["root_kuri"] == world["A"] and stored["source_book_uuid"] == BOOK
    assert stored["kind"] == FORK and stored["label"] == "pre-migration"
