"""The public-feed derivation — the cross-book projection fed off the SAME refresh as the path projection.

Every test here drives real trees through `refresh_tree` against a real `index.InMemoryRepository`: the
feed is only interesting insofar as the watcher's actual refresh produces it.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

import pytest

from content.cascade import Leaf, cascade
from content.crypto import seal
from content.index_refresh import RefreshIntegrityError, refresh_tree
from content.public_feed import PublicFeedUnavailable, derive_public_posts
from content.store import ContentError, ContentStore, LocalDirBackend

# The sibling `index` package, reached inline at the import site — the same move test_capdelivery.py
# makes, and for the same reason: the projection is only worth testing against the REAL repository the
# watcher writes to, not a local reimplementation of one.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "index"))
from index.repository import InMemoryRepository  # noqa: E402

BOOK = "bk-alice"
KEY = b"k" * 32


@pytest.fixture()
def store(tmp_path):
    return ContentStore(LocalDirBackend(tmp_path))


@pytest.fixture()
def repo():
    return InMemoryRepository()


def post(posted_at: str, *, visibility: str = "public", caption: str = "hi") -> bytes:
    return json.dumps({"ytype": "/ytypes/timeline_post/", "posted_at": posted_at,
                       "visibility": visibility, "caption": caption}).encode()


def _tree(store, files: dict) -> str:
    leaves = [Leaf(path=p, kuri=store.put(data), size=len(data)) for p, data in sorted(files.items())]
    return cascade(leaves, store).root_kuri


def _feed(repo, **kw):
    rows, _ = repo.public_feed(**kw)
    return [(r["book_uuid"], r["path"], r["posted_at"]) for r in rows]


# ---- the projection is produced by the refresh the watcher already runs --------------------------

def test_a_refresh_projects_a_public_post_into_the_feed(store, repo):
    root = _tree(store, {"/posts/2026/a.yobj": post("2026-01-01T00:00:00Z")})
    refresh_tree(store, repo, BOOK, root)
    assert _feed(repo) == [(BOOK, "/posts/2026/a.yobj", "2026-01-01T00:00:00Z")]


def test_the_feed_spans_books_which_the_path_projection_cannot(store, repo):
    """The reason this projection exists: `entries_by_ytype` is book-scoped by construction, so no query
    over it answers across members. One page here holds both books' posts."""
    refresh_tree(store, repo, "bk-alice", _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z")}))
    refresh_tree(store, repo, "bk-bob", _tree(store, {"/p/b.yobj": post("2026-01-02T00:00:00Z")}))
    assert {b for b, _p, _t in _feed(repo)} == {"bk-alice", "bk-bob"}
    # and the per-book projection genuinely cannot: each book's own query sees only its own row
    assert [e["path"] for e in repo.entries_by_ytype("bk-alice", "/ytypes/timeline_post/")[0]] == []


def test_the_order_is_the_records_posted_at_not_the_anchor_order(store, repo):
    """Anchor order is an artifact of which book's watcher got there first. Alice anchors SECOND but
    posted FIRST, so a feed ordered by projection order would put her at the top; it must not."""
    refresh_tree(store, repo, "bk-bob", _tree(store, {"/p/b.yobj": post("2026-01-02T00:00:00Z")}))
    refresh_tree(store, repo, "bk-alice", _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z")}))
    assert [b for b, _p, _t in _feed(repo)] == ["bk-bob", "bk-alice"]     # newest posted_at leads


def test_a_later_post_in_the_same_book_leads_the_feed(store, repo):
    root1 = _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z")})
    refresh_tree(store, repo, BOOK, root1)
    root2 = _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z"),
                          "/p/b.yobj": post("2026-03-09T00:00:00Z")})
    refresh_tree(store, repo, BOOK, root2)                                # an O(delta) refresh
    assert [p for _b, p, _t in _feed(repo)] == ["/p/b.yobj", "/p/a.yobj"]


# ---- VISIBILITY COMES FROM THE ANCHORED RECORD ---------------------------------------------------

def test_a_sealed_record_claiming_public_does_not_appear(store, repo):
    """The hard requirement. The leaf's CLEARTEXT says `visibility: public`, but the anchored tree
    carries it SEALED — so it is not published, and no claim inside it can put it in a public listing.
    The gate is that the derivation reads keylessly: it never sees the claim at all."""
    claim = post("2026-01-01T00:00:00Z")
    assert b'"visibility": "public"' in claim                     # the record really does claim it
    root = _tree(store, {"/p/sealed.yobj": seal(claim, KEY)})
    refresh_tree(store, repo, BOOK, root)
    assert _feed(repo) == []
    # …and the identical record, anchored in the CLEAR, does appear — so the test pins the seal and not
    # some unrelated reason the row was missing
    refresh_tree(store, repo, "bk-plain", _tree(store, {"/p/plain.yobj": claim}))
    assert [p for _b, p, _t in _feed(repo)] == ["/p/plain.yobj"]


def test_a_record_that_is_byte_public_but_not_marked_public_does_not_appear(store, repo):
    """`unlisted` is byte-public — the mirror serves it — and explicitly NOT listed. A listing surface
    takes `public` alone. A record carrying no `visibility` at all is likewise not provably public."""
    root = _tree(store, {"/p/unlisted.yobj": post("2026-01-01T00:00:00Z", visibility="unlisted"),
                         "/p/granted.yobj": post("2026-01-01T00:00:00Z", visibility="granted"),
                         "/p/bare.yobj": json.dumps({"posted_at": "2026-01-01T00:00:00Z"}).encode()})
    refresh_tree(store, repo, BOOK, root)
    assert _feed(repo) == []


def test_a_record_with_no_posted_at_does_not_appear(store, repo):
    root = _tree(store, {"/p/x.yobj": json.dumps({"visibility": "public"}).encode()})
    refresh_tree(store, repo, BOOK, root)
    assert _feed(repo) == []


def test_narrowing_visibility_drops_the_row_on_the_same_delta(store, repo):
    refresh_tree(store, repo, BOOK, _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z")}))
    assert len(_feed(repo)) == 1
    narrowed = _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z", visibility="granted")})
    refresh_tree(store, repo, BOOK, narrowed)
    assert _feed(repo) == []                       # the listing follows the anchored record down


def test_deleting_the_post_drops_its_row(store, repo):
    refresh_tree(store, repo, BOOK, _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z"),
                                                  "/p/b.yobj": post("2026-01-02T00:00:00Z")}))
    refresh_tree(store, repo, BOOK, _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z")}))
    assert [p for _b, p, _t in _feed(repo)] == ["/p/a.yobj"]


def test_removing_the_book_removes_its_listings(store, repo):
    refresh_tree(store, repo, BOOK, _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z")}))
    repo.remove_book(BOOK)
    assert _feed(repo) == []


# ---- REBUILDABLE: a rebuild from the anchored root reconstructs it EXACTLY ------------------------

def test_a_rebuild_reconstructs_the_incremental_feed(store, repo):
    """The projection is derived, so it must be reproducible from the anchored roots alone. Build it the
    long way (five incremental anchors, including a narrowing and a deletion), snapshot it, then throw the
    whole repository away and project the FINAL roots cold — the two must be identical."""
    a1 = {"/p/a.yobj": post("2026-01-01T00:00:00Z")}
    a2 = {**a1, "/p/b.yobj": post("2026-02-01T00:00:00Z"), "/p/priv.yobj": seal(post("2026-05-01T00:00:00Z"), KEY)}
    a3 = {**a2, "/p/b.yobj": post("2026-02-01T00:00:00Z", visibility="granted")}
    a4 = {**a3, "/p/c.yobj": post("2026-03-01T00:00:00Z")}
    b1 = {"/q/z.yobj": post("2026-01-15T00:00:00Z")}
    for files in (a1, a2, a3, a4):
        refresh_tree(store, repo, BOOK, _tree(store, files))
    refresh_tree(store, repo, "bk-bob", _tree(store, b1))
    incremental, _ = repo.public_feed()
    assert len(incremental) == 3                            # a, c, and bob's z — never b, never priv

    cold = InMemoryRepository()
    refresh_tree(store, cold, BOOK, _tree(store, a4))       # cold index → the wholesale rebuild path
    refresh_tree(store, cold, "bk-bob", _tree(store, b1))
    rebuilt, _ = cold.public_feed()
    assert rebuilt == incremental


def test_a_wholesale_rebuild_clears_rows_the_new_root_does_not_support(store, repo):
    """`refresh_tree` escalates to a wholesale rebuild whenever the base is unusable. That path must not
    leave a stale listing behind — it clears the book's rows before deriving from the new root."""
    refresh_tree(store, repo, BOOK, _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z")}))
    later = _tree(store, {"/p/b.yobj": post("2026-02-01T00:00:00Z")})
    refresh_tree(store, repo, BOOK, later, from_root=None)  # from_root=None forces the wholesale path
    assert [p for _b, p, _t in _feed(repo)] == ["/p/b.yobj"]


# ---- the derivation's own contract ----------------------------------------------------------------

def test_derive_drops_every_upserted_path_it_cannot_prove_public(store):
    """A drop for a non-post is not tidiness: a path that USED to hold a public post and now holds a
    folder, an image, or a private record must lose its row on the delta that changed it."""
    kuri = store.put(post("2026-01-01T00:00:00Z", visibility="granted"))
    rows, dropped = derive_public_posts(store, BOOK, {"/p/a.yobj": kuri, "/p": "kuri-of-a-folder"},
                                        ["/p/gone.yobj"])
    assert rows == []
    assert set(dropped) == {"/p/a.yobj", "/p", "/p/gone.yobj"}


def test_an_oversized_blob_at_a_yobj_path_is_never_read(store):
    """The size the parent folder already stated gates the read, so a huge object parked at a `.yobj`
    path cannot pull megabytes into the refresh. A store that RAISES on read proves no read happened."""
    class ItRead(BaseException):
        """A BaseException, so the derivation's own `except Exception` cannot swallow the evidence."""

    class Exploding:
        def get(self, kuri):
            raise ItRead("the derivation read a blob it was told was oversized")

    rows, dropped = derive_public_posts(Exploding(), BOOK, {"/p/big.yobj": "k"}, [],
                                        {"/p/big.yobj": 50_000_000})
    assert rows == [] and dropped == ["/p/big.yobj"]
    # …and the gate is the SIZE, not the exploding store: the same blob under the cap is read
    with pytest.raises(ItRead):
        derive_public_posts(Exploding(), BOOK, {"/p/small.yobj": "k"}, [], {"/p/small.yobj": 10})


def test_a_repository_without_the_feed_surface_still_refreshes_its_paths(store):
    """The feed is a derived cache. A repository that has never heard of it must refresh its path
    projection exactly as before, not raise."""
    class Minimal:
        def __init__(self):
            self.inner = InMemoryRepository()
            for m in ("put_book", "refresh_paths", "root_kuri", "kuri_for", "paths", "set_root"):
                setattr(self, m, getattr(self.inner, m))

    repo = Minimal()
    root = _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z")})
    refresh_tree(store, repo, BOOK, root)
    assert repo.inner.root_kuri(BOOK) == root
    assert repo.inner.kuri_for(BOOK, "/p/a.yobj") is not None


# ---- F1: `posted_at` is member-written, and the sort key derived from it is INDEXED ---------------

def test_an_unbounded_posted_at_cannot_reach_the_projection(store, repo):
    """`MAX_RECORD_BYTES` is 64 KiB, so a record could assert a 60 kB `posted_at` — and the feed's sort
    key is derived from it and indexed, where Datastore caps an indexed value at ~1500 bytes. Writing one
    fails at the backend, AFTER the root advanced, so one member's post could stop their book projecting.
    The record is refused instead: it is not asserting a time."""
    huge = "2026-01-01T00:00:00Z" + "9" * 60_000
    root = _tree(store, {"/p/huge.yobj": post(huge), "/p/ok.yobj": post("2026-01-01T00:00:00Z")})
    refresh_tree(store, repo, BOOK, root)
    assert [p for _b, p, _t in _feed(repo)] == ["/p/ok.yobj"]
    assert all(len(r["cursor"]) < 1500 for r in repo.public_feed()[0])


def test_a_posted_at_that_is_not_a_time_is_refused(store, repo):
    """A feed sorted by time can only list records that assert one. `"9999-99-99"` is not a date, and
    unparseable strings are also how a member would try to pin the top of the page."""
    root = _tree(store, {"/p/bogus.yobj": post("9999-99-99"),
                         "/p/words.yobj": post("last Tuesday"),
                         "/p/empty.yobj": post(""),
                         "/p/real.yobj": post("2026-01-01T00:00:00Z")})
    refresh_tree(store, repo, BOOK, root)
    assert [p for _b, p, _t in _feed(repo)] == ["/p/real.yobj"]


def test_the_ordinary_iso_shapes_a_record_may_use_are_accepted(store, repo):
    """The bound must not become a second, stricter format rule — these are all the same instant."""
    for i, when in enumerate(("2026-01-01T00:00:00Z", "2026-01-01T00:00:00+00:00",
                              "2026-01-01T00:00:00.500Z", "2026-01-01 00:00:00+00:00")):
        refresh_tree(store, repo, f"bk-{i}", _tree(store, {f"/p/{i}.yobj": post(when)}))
    assert len(_feed(repo)) == 4


# ---- F2: "could not read" is not "not public" ----------------------------------------------------

class _Flaky:
    """A store that fails ONE kuri, then heals — a socket blip, not a fact about the record."""

    def __init__(self, inner, bad):
        self._inner, self._bad, self.broken = inner, bad, True

    def get(self, kuri):
        if self.broken and kuri == self._bad:
            raise ContentError("transient: connection reset")
        return self._inner.get(kuri)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_a_transient_read_failure_does_not_de_list_a_still_public_post(store, repo):
    """The failure this guards is silent and PERMANENT. De-listing on a read error would advance the root
    first, so every later delta is empty and the post never gets re-examined — a one-off socket error
    would un-publish a post forever. The refresh must fail instead, leaving the root alone."""
    root1 = _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z")})
    refresh_tree(store, repo, BOOK, root1)
    assert [p for _b, p, _t in _feed(repo)] == ["/p/a.yobj"]

    new_bytes = post("2026-02-01T00:00:00Z")
    root2 = _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z"), "/p/b.yobj": new_bytes})
    flaky = _Flaky(store, store.put(new_bytes))          # the new post's kuri is the one that blips
    with pytest.raises(PublicFeedUnavailable):
        refresh_tree(flaky, repo, BOOK, root2)

    assert repo.root_kuri(BOOK) == root1                     # the root did NOT advance
    assert [p for _b, p, _t in _feed(repo)] == ["/p/a.yobj"]  # …and nothing was de-listed

    flaky.broken = False                                     # the blip passes; the same refresh retries
    refresh_tree(flaky, repo, BOOK, root2)
    assert [p for _b, p, _t in _feed(repo)] == ["/p/b.yobj", "/p/a.yobj"]


def test_a_read_failure_leaves_the_path_projection_untouched_too(store, repo):
    """Derived before the repository is written, so a feed failure cannot half-apply a delta."""
    root1 = _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z")})
    refresh_tree(store, repo, BOOK, root1)
    new_bytes = post("2026-02-01T00:00:00Z")
    root2 = _tree(store, {"/p/a.yobj": post("2026-01-01T00:00:00Z"), "/p/b.yobj": new_bytes})
    with pytest.raises(PublicFeedUnavailable):
        refresh_tree(_Flaky(store, store.put(new_bytes)), repo, BOOK, root2)
    assert repo.kuri_for(BOOK, "/p/b.yobj") is None           # the path was not applied either


def test_sealed_bytes_are_still_a_final_verdict_not_a_failure(store, repo):
    """The other side of the split: a sealed leaf READ fine and simply is not a public record, so it
    de-lists quietly and the refresh completes. Only an unreadable store raises."""
    root = _tree(store, {"/p/sealed.yobj": seal(post("2026-01-01T00:00:00Z"), KEY)})
    assert refresh_tree(store, repo, BOOK, root) > 0          # no raise
    assert _feed(repo) == []


# ---- the `.yobj` cost gate ------------------------------------------------------------------------

def test_a_leaf_that_is_not_a_yobj_is_never_read(store):
    """The refresh is otherwise folder-only. Reading every leaf of every book to look for posts would
    make a photo library's refresh O(bytes); the suffix gate is what keeps it O(records)."""
    class ItRead(BaseException):
        pass

    class Exploding:
        def get(self, kuri):
            raise ItRead("read a leaf that could not be a record")

    rows, dropped = derive_public_posts(Exploding(), BOOK,
                                        {"/p/photo.jpg": "k1", "/p/clip.mp4": "k2", "/p": "k3"}, [])
    assert rows == [] and sorted(dropped) == ["/p", "/p/clip.mp4", "/p/photo.jpg"]


def test_an_absent_leaf_blob_does_not_fail_the_refresh(store, repo):
    """A tree can reference a leaf whose bytes the store does not hold. `refresh_tree` projects such a
    tree unless `verify_leaves=True` — that flag OWNS the condition and raises `RefreshIntegrityError`
    for it. The feed must not quietly turn every refresh into a verifying one: absent is not provably
    public, so the post is not listed, and the refresh completes exactly as it did before."""
    orphan = post("2026-02-01T00:00:00Z")
    kuri = store.put(orphan)
    root = _tree(store, {"/p/gone.yobj": orphan, "/p/here.yobj": post("2026-01-01T00:00:00Z")})
    store.backend.delete(kuri)                               # the tree still names it; the bytes are gone

    assert refresh_tree(store, repo, BOOK, root) > 0          # projects, as it did before this feature
    assert [p for _b, p, _t in _feed(repo)] == ["/p/here.yobj"]
    assert repo.kuri_for(BOOK, "/p/gone.yobj") == kuri        # …and the path is projected regardless


def test_verify_leaves_still_owns_the_absent_blob_alarm(store, repo):
    """The corollary: the condition is not silently swallowed, it belongs to the existing check."""
    orphan = post("2026-02-01T00:00:00Z")
    kuri = store.put(orphan)
    root = _tree(store, {"/p/gone.yobj": orphan})
    store.backend.delete(kuri)
    with pytest.raises(RefreshIntegrityError):
        refresh_tree(store, repo, BOOK, root, verify_leaves=True)


def test_a_present_but_unreadable_blob_is_still_a_raise(store, repo):
    """Absence is final; a blob that IS there and would not come back is not. `store.has` is what tells
    them apart, so the same failure over a kuri the store reports PRESENT must raise instead of de-list."""
    body = post("2026-01-01T00:00:00Z")
    root = _tree(store, {"/p/a.yobj": body})
    broken = _Flaky(store, store.put(body))               # delegates `has` -> the blob really is present
    with pytest.raises(PublicFeedUnavailable):
        refresh_tree(broken, repo, BOOK, root)

    broken.broken = False
    refresh_tree(broken, repo, BOOK, root)                # …and the same store, healed, lists it
    assert [p for _b, p, _t in _feed(repo)] == ["/p/a.yobj"]


def test_a_store_that_cannot_even_answer_present_is_unknown_not_absent(store, repo):
    """The probe is itself a store call and can fail the same way. If it does, nothing is known — and
    "nothing known" must never collapse into "absent", because absent de-lists permanently. A partitioned
    store answers neither question, and the honest verdict is to retry, not to un-publish."""
    body = post("2026-01-01T00:00:00Z")
    root = _tree(store, {"/p/a.yobj": body})
    kuri = store.put(body)

    class Partitioned(_Flaky):
        def has(self, k):
            if self.broken and k == kuri:
                raise ContentError("transient: cannot reach the store to answer presence")
            return self._inner.has(k)

    partitioned = Partitioned(store, kuri)
    with pytest.raises(PublicFeedUnavailable):
        refresh_tree(partitioned, repo, BOOK, root)
    assert repo.root_kuri(BOOK) is None                   # nothing was projected against a guess

    partitioned.broken = False
    refresh_tree(partitioned, repo, BOOK, root)
    assert [p for _b, p, _t in _feed(repo)] == ["/p/a.yobj"]


# ---- D1: what a parser CAN raise, not what its documentation lists --------------------------------

def test_a_deeply_nested_record_does_not_wedge_the_book(store, repo):
    """`json.loads` raises `RecursionError` on deeply nested input — a `RuntimeError`, NOT a `ValueError`.
    A narrow `(ValueError, UnicodeDecodeError)` catch lets it escape as "unreadable", and then the book
    NEVER projects: the root does not advance, every retry is identical, the adopt route 500s forever.
    Member-writable, every backend, from a payload well inside `MAX_RECORD_BYTES`."""
    bomb = (b"[" * 15_000) + (b"]" * 15_000)
    assert len(bomb) < 65536                                  # comfortably a legal leaf
    root = _tree(store, {"/p/bomb.yobj": bomb, "/p/ok.yobj": post("2026-01-01T00:00:00Z")})

    assert refresh_tree(store, repo, BOOK, root) > 0           # the refresh COMPLETES
    assert repo.root_kuri(BOOK) == root                        # …the root advanced
    assert repo.kuri_for(BOOK, "/p/bomb.yobj") is not None      # …every path projected
    assert [p for _b, p, _t in _feed(repo)] == ["/p/ok.yobj"]   # …and the bomb is simply not a record


def test_bytes_that_arrived_are_never_reported_as_unreadable(store, repo):
    """The general rule behind it: once bytes came back, NOTHING that goes wrong interpreting them may
    raise. The split is by call site — `store.get` answers "did bytes arrive", `json.loads` never can."""
    for name, payload in (("bomb", (b"{" * 12_000)), ("binary", b"\xff\xfe\x00garbage"),
                          ("truncated", b'{"visibility": "pub'), ("scalar", b"12345"),
                          ("array", b'[{"visibility": "public", "posted_at": "2026-01-01T00:00:00Z"}]')):
        r = InMemoryRepository()
        root = _tree(store, {f"/p/{name}.yobj": payload})
        assert refresh_tree(store, r, BOOK, root) > 0, name    # no raise, for any of them
        assert r.public_feed() == ([], None), name


# ---- D2: the parse does not bound the string, and never made the key unique -----------------------

def test_a_timestamp_with_unbounded_fractional_digits_is_refused(store, repo):
    """`datetime.fromisoformat` accepts unbounded fractional digits, so `"…T00:00:00." + "9" * 60000`
    PARSES. The length cap is what bounds this, and it is not redundant with the parse — the earlier
    claim that it was is exactly the assumption this pins."""
    from content.public_feed import valid_posted_at

    huge = "2026-01-01T00:00:00." + "9" * 60_000
    assert datetime.fromisoformat(huge)                        # the parser really does accept it
    assert valid_posted_at(huge) is None                       # …and the cap is what refuses it

    root = _tree(store, {"/p/huge.yobj": post(huge), "/p/ok.yobj": post("2026-01-01T00:00:00Z")})
    refresh_tree(store, repo, BOOK, root)
    assert [p for _b, p, _t in _feed(repo)] == ["/p/ok.yobj"]


def test_the_parse_does_not_reject_the_cursor_separator(store):
    """The lender does NOT guarantee what the borrowed invariant assumed: any character is accepted as
    the date/time separator, so a validated `posted_at` may contain `|`. Pinned here so the false premise
    cannot quietly return; `feed_cursor` is what actually keeps the key unique."""
    from content.public_feed import valid_posted_at

    assert valid_posted_at("2026-01-01|00:00:00") == "2026-01-01|00:00:00"
