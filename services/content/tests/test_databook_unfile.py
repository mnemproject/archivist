"""`Databook.unfile_records` — the REMOVAL write verb, and the changelog delta it produces.

`anchor()` has always had the consumer side of a removal (`leaf_kuris` skips `change == "removed"`;
`build_commit` names `removed` as a change kind) with nothing on this class able to produce one, so any
removal had to reach into `_tree` and hand-append to `_pending` — the untracked-leaf bug class this class
exists to make unrepresentable. These tests pin the verb's contract, including the pre-check that keeps a
bad path from leaving the in-memory tree half-mutated.

Reuses the harness the sibling `test_databook.py` uses (its local anchor-capable chain double).
"""
import json

import pytest

from content.archiver import Archiver
from content.crypto import generate_key
from content.databook import Databook
from content.navigate import NotInTree
from content.store import ContentStore, LocalDirBackend

from test_databook import NOTE_TYPE, ChainedMnembook, _note

# Hard-coded, not imported: the change-kind string is the wire contract between this verb and
# `build_commit` / `verify_book` / `commit_policy`, all of which compare against the literal "removed".
REMOVED = "removed"


@pytest.fixture()
def book(tmp_path):
    chain = ChainedMnembook()
    b = Databook(Archiver(ContentStore(LocalDirBackend(str(tmp_path))), chain),
                 channel_id=9, book_uuid="DBK", key=generate_key())
    b.chain = chain
    return b


def _seed(book, *bodies):
    book.define_type(NOTE_TYPE, signer="s")
    for i, body in enumerate(bodies):
        rec = dict(_note(body), uuid=f"1111111{i}-2222-4333-8444-555555555555", name=f"n{i}")
        book.file_record(rec, f"/notes/n{i}.yobj", signer="s")
    book.anchor(signer="s", committed_at="t0")
    return [f"/notes/n{i}.yobj" for i in range(len(bodies))]


def test_unfile_records_removes_the_leaves_and_records_a_removed_delta(book):
    paths = _seed(book, "one", "two", "three")
    before_root = book.root_kuri

    out = book.unfile_records([paths[0], paths[2]])

    assert [r["change"] for r in out] == [REMOVED, REMOVED]
    assert [r["path"] for r in out] == [paths[0], paths[2]]
    assert all(r["kuri"].startswith("blake3://") for r in out)
    assert tuple(out) == book.pending                      # TRACKED, not merely returned
    assert book.root_kuri != before_root                   # the tree moved
    assert not book.has_path(paths[0]) and not book.has_path(paths[2])
    assert book.has_path(paths[1])                         # the untouched sibling survives
    assert json.loads(book.retrieve(paths[1]))["body"] == "two"


def test_the_removed_delta_carries_the_kuri_the_leaf_HAD(book):
    """A `"removed"` document must name the retired leaf's kuri — after the removal that kuri is no
    longer resolvable by path, so capturing it before the cascade is the only way to report it."""
    paths = _seed(book, "one")
    was = book.resolve(paths[0])
    out = book.unfile_records(paths[:1])
    assert out[0]["kuri"] == was
    with pytest.raises(NotInTree):
        book.resolve(paths[0])


def test_the_anchor_attests_the_removal_without_attesting_a_dead_blob(book):
    """The commit's `documents` records the removal; `leaf_kuris` (what gets filed as arikuris) must
    NOT — there is no live blob to attest, and re-filing the retired kuri would be a false claim."""
    paths = _seed(book, "one", "two")
    book.unfile_records(paths[:1])
    retired = paths[0]
    commit_kuri = book.anchor(signer="s", committed_at="t1")
    commit = json.loads(book._tree.store.get(commit_kuri).decode("utf-8"))
    docs = {d["path"]: d["change"] for d in commit["documents"]}
    assert docs == {retired: REMOVED}
    assert commit["root_kuri"] == book.root_kuri
    assert book.pending == ()                              # the changelog is drained by the anchor


def test_unfiling_retires_tree_membership_only_the_bytes_stay(book):
    """`TreeBook.unfile`'s contract: the sealed blob is untouched and every root anchored BEFORE the
    removal still reaches it (each anchored root is a complete snapshot). Removal is not deaccession."""
    paths = _seed(book, "one")
    kuri = book.resolve(paths[0])
    book.unfile_records(paths[:1])
    assert book._tree.store.get(kuri)                      # still in the store, still readable


def test_an_absent_path_raises_and_leaves_the_tree_UNTOUCHED(book):
    """The pre-check is load-bearing, not tidy: `TreeBook.apply_leaves` deletes from its leaf map as it
    walks and cascades only at the end, so a raise partway through a batch would leave the in-memory
    tree missing leaves that `root_kuri` still describes — a silently divergent book the next write
    would cascade into a real root. Checking every path first makes a bad batch a no-op."""
    paths = _seed(book, "one", "two", "three")
    before_root, before_leaves = book.root_kuri, sorted(p for p, _k in book.walk())

    with pytest.raises(NotInTree, match="nothing to unfile"):
        book.unfile_records([paths[0], paths[1], "/notes/nope.yobj"])

    assert book.root_kuri == before_root                   # nothing cascaded
    assert sorted(p for p, _k in book.walk()) == before_leaves
    assert book.has_path(paths[0]) and book.has_path(paths[1])   # the GOOD paths are still there
    assert book.pending == ()                              # and no delta was recorded


def test_unfiling_an_empty_list_is_a_no_op(book, monkeypatch):
    """No delta AND no cascade. The root staying put is NOT sufficient evidence on its own: `cascade` is
    deterministic, so re-cascading the same leaf set reproduces the same `root_kuri` and a wasted
    O(book) rebuild would be invisible. Count the cascades."""
    import content.treebook as tb
    paths = _seed(book, "one")
    before = book.root_kuri
    calls = []
    real = tb.cascade
    monkeypatch.setattr(tb, "cascade", lambda *a, **k: (calls.append(1), real(*a, **k))[1])

    assert book.unfile_records([]) == ()

    assert calls == []                                     # not one cascade
    assert book.root_kuri == before and book.pending == ()
    assert book.has_path(paths[0])


def test_paths_are_normalized(book):
    _seed(book, "one")
    out = book.unfile_records(["notes/n0.yobj"])            # no leading slash
    assert out[0]["path"] == "/notes/n0.yobj"
    assert not book.has_path("/notes/n0.yobj")
