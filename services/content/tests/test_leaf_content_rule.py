"""LN5: ONE leaf-to-content rule (`navigate.leaf_source` + `navigate.content_kuri_of`).

Five places parsed a leaf's `source.ypath` themselves — `TreeBook._content_kuri`, `KilaiLocal._content_kuri`,
`replicate._native_content_kuri`, `treediff.content_kuri`, `fixity._native_blob_kuris` — and they had
drifted: the replication walk read `(obj.get("source") or {}).get("ypath")`, which raises AttributeError
on a leaf whose `source` is a string, where the read side treated the same leaf as its own content. These
pin the rule once, and pin every caller to it.
"""
import json

import pytest

from content import fixity, navigate, replicate, treediff
from content.files import ypath_for
from content.navigate import NotInTree, content_kuri_of, leaf_source
from content.store import ContentStore, LocalDirBackend
from content.tree import canonical_json

BOOK, OTHER = "BK", "OTHERBOOK"
SEALED = "blake3://" + "ab" * 32


def _store(tmp_path):
    return ContentStore(LocalDirBackend(str(tmp_path / "s")))


def _leaf(**source):
    return canonical_json({"ytype": "/ytypes/document/", "name": "Document leaf", "source": source}).encode()


@pytest.mark.parametrize("raw", [
    b"\x00\xffsealed bytes",                                  # a sealed blob: not UTF-8
    b"not json",                                              # UTF-8, not JSON
    b"[1, 2]",                                                # JSON, not an object
    canonical_json({"ytype": "/ytypes/x/"}).encode(),         # no source
    canonical_json({"source": "a string"}).encode(),          # a source that is not an object
    canonical_json({"source": ["list"]}).encode(),
    canonical_json({"source": {"mime_type": "x"}}).encode(),  # a source with no ypath
    canonical_json({"source": {"ypath": ""}}).encode(),
])
def test_a_leaf_with_no_source_edge_IS_its_own_content(tmp_path, raw):
    store = _store(tmp_path)
    k = store.put(raw)
    assert leaf_source(raw) is None
    assert content_kuri_of(store, k, book_uuid=BOOK) == k
    assert content_kuri_of(store, k, raw, book_uuid=BOOK) == k


def test_a_same_book_pointer_names_its_sealed_content(tmp_path):
    store = _store(tmp_path)
    raw = _leaf(ypath=ypath_for(BOOK, SEALED))
    k = store.put(raw)
    assert leaf_source(raw) == (BOOK, SEALED) == leaf_source(json.loads(raw))
    assert content_kuri_of(store, k, book_uuid=BOOK) == SEALED


def test_raw_is_used_INSTEAD_of_a_store_read(tmp_path):
    class NoGets:
        def get(self, kuri):
            raise AssertionError(f"read {kuri} although the caller held its bytes")

    raw = _leaf(ypath=ypath_for(BOOK, SEALED))
    assert content_kuri_of(NoGets(), "blake3://" + "cd" * 32, raw, book_uuid=BOOK) == SEALED


def test_a_cross_book_shortcut_is_NotInTree_for_a_reader(tmp_path):
    store = _store(tmp_path)
    k = store.put(_leaf(ypath=ypath_for(OTHER, SEALED)))
    with pytest.raises(NotInTree, match="cross-book shortcut"):
        content_kuri_of(store, k, book_uuid=BOOK)


@pytest.mark.parametrize("ypath", ["files/blake3/ab/ab/abab.ydata", 5])
def test_a_ypath_that_names_nowhere_is_LOUD_for_a_reader(tmp_path, ypath):
    """Present but not a self-contained files ypath: the leaf claims to point somewhere. Reading it as its
    own content would unseal cleartext JSON into a misleading DecryptionError."""
    store = _store(tmp_path)
    k = store.put(_leaf(ypath=ypath))
    with pytest.raises(ValueError):
        content_kuri_of(store, k, book_uuid=BOOK)


# ---- every caller is the one rule ------------------------------------------------------------------

def test_the_replication_walk_follows_only_NATIVE_pointers():
    assert replicate._native_content_kuri(json.loads(_leaf(ypath=ypath_for(BOOK, SEALED))), BOOK) == SEALED
    assert replicate._native_content_kuri(json.loads(_leaf(ypath=ypath_for(OTHER, SEALED))), BOOK) is None
    assert replicate._native_content_kuri(json.loads(_leaf(ypath="files/nowhere")), BOOK) is None
    assert replicate._native_content_kuri(None, BOOK) is None
    assert replicate._native_content_kuri({}, BOOK) is None


def test_THE_DIFFERENCE_a_string_source_is_no_edge_in_the_replication_walk_too():
    """The one place the copies disagreed. `replicate._native_content_kuri` did
    `(obj.get("source") or {}).get("ypath")`, so a leaf yObj whose `source` is a STRING (or a list) raised
    AttributeError out of a tree closure walk, while `TreeBook`/`KilaiLocal` read the same leaf as its own
    content. The read side was right: such a leaf has no source edge, so there is no blob to follow."""
    assert replicate._native_content_kuri({"ytype": "/ytypes/x/", "source": "collect-keys"}, BOOK) is None
    assert replicate._native_content_kuri({"source": ["a"]}, BOOK) is None


def test_the_treebook_the_diff_and_the_fixity_manifest_agree_with_the_rule(tmp_path):
    from content.treebook import TreeBook

    store = _store(tmp_path)
    native = store.put(_leaf(ypath=ypath_for(BOOK, SEALED)))
    foreign = store.put(_leaf(ypath=ypath_for(OTHER, SEALED)))
    stringy = store.put(canonical_json({"source": "a string"}).encode())
    book = TreeBook.__new__(TreeBook)                 # the rule needs only its store and uuid
    book.store, book.book_uuid = store, BOOK
    assert book._content_kuri(native) == SEALED and book._content_kuri(stringy) == stringy
    with pytest.raises(NotInTree):
        book._content_kuri(foreign)
    # identity only, any book: a shortcut's identity is its target
    assert treediff.content_kuri(store, native) == SEALED == treediff.content_kuri(store, foreign)
    assert treediff.content_kuri(store, stringy) == stringy
    assert treediff.content_kuri(store, "blake3://" + "ee" * 32) == "blake3://" + "ee" * 32   # absent
    assert fixity._native_blob_kuris(store, {native, foreign, stringy}, BOOK) == {SEALED}
    assert navigate.content_kuri_of is content_kuri_of


def test_field_names_ANOTHER_edge_of_the_same_shape():
    """`field` reads a record's `thumbnail.ypath` with the same rules — so `restage_record` has no parse
    of its own."""
    raw = canonical_json({"source": {"ypath": ypath_for(BOOK, SEALED)},
                          "thumbnail": {"ypath": ypath_for(OTHER, SEALED)}}).encode()
    assert leaf_source(raw) == (BOOK, SEALED)
    assert leaf_source(raw, field="thumbnail") == (OTHER, SEALED)
    assert leaf_source(canonical_json({"thumbnail": "a string"}).encode(), field="thumbnail") is None
    assert leaf_source(raw, field="absent") is None
    with pytest.raises(ValueError, match="thumbnail.ypath"):
        leaf_source({"thumbnail": {"ypath": 5}}, field="thumbnail")
