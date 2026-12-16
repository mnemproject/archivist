"""`LiveStack.push_projection` — the custodian's post-anchor push to the MASTER index.

It runs inside `join_accept` at onboarding, so whatever it computes is the first projection a joiner's
book ever has on the master. It computed `dict(book._tree.walk())`, i.e. `navigate.walk_leaf_entries`:
leaves only, no prune, no carried facts. On a book with a GRAFT that pushes the mounted book's ORIGIN
paths (paths this book does not own) while dropping the mount's own path and every folder including `/`,
and it blanks the ytype/size rows because `put_book` is a wholesale replace.

The projection is `index_refresh.full_projection_entries` — the same walk `refresh_tree` uses on the
anchor side. This suite pins the push against `refresh_tree` itself, over a grafted book and a plain one.
"""
from __future__ import annotations

import pathlib as _pl
import sys as _sys

# The SIBLING checkout on the path, the pattern tests/test_deliverers.py documents: `content` is not
# installed in a fresh toolbox venv, and resolving it through an editable install would load a DIFFERENT
# checkout — so this file's whole claim (that the push agrees with content's refresh) would be measured
# against the wrong tree.
_SERVICES = _pl.Path(__file__).resolve().parents[2]
for _sib in ("content", "physical"):
    _sys.path.insert(0, str(_SERVICES / _sib))

import pytest  # noqa: E402

from content.archiver import Archiver  # noqa: E402
from content.cascade import Leaf, Mount, cascade  # noqa: E402
from content.commit import build_commit  # noqa: E402
from content.index_refresh import refresh_tree  # noqa: E402
from content.navigate import MOUNTS_PATH  # noqa: E402
from content.store import ContentStore, LocalDirBackend  # noqa: E402
from content.tree import canonical_json  # noqa: E402
from content.treebook import TreeBook  # noqa: E402

from custodian_toolbox.livestack import LiveStack  # noqa: E402

BOOK, CID = "b" * 32, 9
KEY = b"k" * 32


class _CapturingPusher:
    """The `RemoteIndexRepository` face, recording exactly what the push handed the master."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def root_kuri(self, book_uuid: str):
        return self.calls[-1][0] if self.calls else None

    def put_book(self, book_uuid: str, *, root_kuri, paths, ytypes=None, sizes=None) -> None:
        self.calls.append((root_kuri, dict(paths), dict(ytypes or {}), dict(sizes or {})))

    @property
    def last(self) -> tuple:
        return self.calls[-1][1:]


class _Mnembook:
    def __init__(self, root=None, head=None) -> None:
        self.root, self.head = root, head

    def channel_custodian_metadata(self, channel_id: int):
        return self.root

    def channel_commit_head(self, channel_id: int):
        return self.head


def _anchored(store, root: str) -> _Mnembook:
    """The chain as the push reads it: `root` landed by ONE stored commit, which is the channel's head.
    (A push carries the stamp of the commit that landed its root, and never goes out without one.)"""
    c = build_commit(seq=0, from_root=None, to_root=root, previous_commit_kuri=None, documents=[],
                     changed=[], committed_at="2026-09-28T01:00:00Z", book=BOOK)
    return _Mnembook(root, store.put(canonical_json(c).encode("utf-8")))

    def add_arikuri(self, kuri, channel_id, *, signer):
        pass

    def list_arikuris(self, channel_id):
        return []


class _Stack:
    """The narrow slice of `bootstrap.stack.Stack` that `push_projection` touches."""

    def __init__(self, store, mnembook) -> None:
        self.store, self.mnembook = store, mnembook

    def conversation_book(self, book_uuid, channel_id, key=None):
        class _Book:
            pass

        b = _Book()
        b._tree = TreeBook(Archiver(self.store, self.mnembook), channel_id=channel_id,
                           book_uuid=book_uuid)
        return b


@pytest.fixture()
def store(tmp_path):
    return ContentStore(LocalDirBackend(tmp_path))


def _grafted_root(store) -> tuple[str, str]:
    """A book holding one owned leaf and one GRAFT — `(root_kuri, mounted_folder_kuri)`. The subtree is
    built as its own tree, so its folder yObjs name `/frame.html`: the path that leaks."""
    sub = cascade([Leaf(path="/frame.html", kuri=store.put(b"<html>the stick</html>"), size=22),
                   Leaf(path="/scripts/app.js", kuri=store.put(b"draw()"), size=6)], store).root_kuri
    doc = canonical_json({"mounts": {"/feed/reel-1": sub}}).encode("utf-8")
    root = cascade([Leaf(path="/a.txt", kuri=store.put(b"one"), size=3),
                    Leaf(path=MOUNTS_PATH, kuri=store.put(doc), size=len(doc))],
                   store, mounts=[Mount(path="/feed/reel-1", kuri=sub)]).root_kuri
    return root, sub


def _agreed(store, root: str) -> tuple:
    """THE projection for `root` — whatever the anchor-side `refresh_tree` writes wholesale, taken from it
    rather than restated, so this suite cannot invent a second answer."""
    repo = _CapturingPusher()
    refresh_tree(store, repo, BOOK, root, from_root=None)
    return repo.last


def _push(store, root: str) -> _CapturingPusher:
    pusher = _CapturingPusher()
    LiveStack(_Stack(store, _anchored(store, root)), signer=None, index_pusher=pusher).push_projection(
        BOOK, CID, KEY)
    return pusher


def test_push_projection_agrees_with_the_anchor_side_refresh_on_a_GRAFTED_book(store):
    root, sub = _grafted_root(store)
    pusher = _push(store, root)

    assert pusher.calls and pusher.calls[-1][0] == root
    assert pusher.last == _agreed(store, root)

    paths, ytypes, sizes = pusher.last
    assert paths["/feed/reel-1"] == sub                       # the mount's own path IS pushed
    assert not any(p.startswith("/feed/reel-1/") for p in paths)
    assert "/frame.html" not in paths and "/scripts" not in paths
    assert paths["/"] == root                                 # and the folders the leaf walk dropped
    assert ytypes["/feed/reel-1"] == "/ytypes/list/" and "/feed/reel-1" not in sizes
    assert sizes["/a.txt"] == 3


def test_push_projection_agrees_on_a_book_with_no_mounts_too(store):
    """The overwhelmingly common case must be unchanged by the fix — including gaining the facts it never
    sent, which is what makes the push and the refresh interchangeable rather than merely non-conflicting."""
    root = cascade([Leaf(path="/a.txt", kuri=store.put(b"one"), size=3),
                    Leaf(path="/d/b.txt", kuri=store.put(b"two"), size=3)], store).root_kuri
    assert _push(store, root).last == _agreed(store, root)


def test_push_projection_is_a_no_op_without_an_index_or_a_root(store):
    """Unchanged guards: no master index (the local tee holds the only projection), or a book with no
    content root yet."""
    root, _sub = _grafted_root(store)
    assert LiveStack(_Stack(store, _anchored(store, root)), signer=None).push_projection(BOOK, CID, KEY) is None
    pusher = _CapturingPusher()
    LiveStack(_Stack(store, _Mnembook(None)), signer=None, index_pusher=pusher).push_projection(
        BOOK, CID, KEY)
    assert pusher.calls == []


def test_a_push_whose_commit_cannot_be_resolved_is_skipped_with_a_warning(store, caplog):
    """IX1b gate round 4: a wholesale push with no commit gives a re-filed row `changed_*` = unknown on the
    master and sets its root, so the adopt answers `current` and the row stays unstamped for good. No head
    (or a head that did not land the root within the walk) → no push; the master's own adopt projects it."""
    import logging
    root = cascade([Leaf(path="/a.txt", kuri=store.put(b"one"), size=3)], store).root_kuri
    for mnembook in (_Mnembook(root, None), _Mnembook(root, "blake3://" + "ab" * 32)):
        pusher = _CapturingPusher()
        with caplog.at_level(logging.WARNING, logger="mnem.custodian_toolbox.livestack"):
            LiveStack(_Stack(store, mnembook), signer=None, index_pusher=pusher).push_projection(BOOK, CID, KEY)
        assert pusher.calls == []
        assert any("skipped" in r.getMessage() and "adopt" in r.getMessage() for r in caplog.records)
