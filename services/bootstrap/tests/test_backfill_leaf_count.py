"""ops/backfill-leaf-count.py — the YIP-0028 backfill's DRY RUN must be the real thing minus the writes.

A dry run whose root is an estimate is decoration: the operator reads it, anchors on the strength of it,
and gets a different tree. So the claim under test is equality — `plan_book` derives the EXACT root a real
`TreeBook._recascade` would adopt — plus its converse, that getting it cost no writes.

Offline: a LocalDirBackend store and a FakeMnembook, no chain, no stack. The anchor half is `stack.
anchor_book`, which is shared plumbing tested elsewhere; what is new here is `DryStore` + `plan_book`.
"""
import importlib.util
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from content import navigate  # noqa: E402
from content.cascade import cascade, Leaf  # noqa: E402
from content.store import ContentStore, LocalDirBackend  # noqa: E402
from content.tree import canonical_json  # noqa: E402
from content.archiver import Archiver  # noqa: E402
from content.treebook import TreeBook  # noqa: E402

KEY = b"k" * 32


def _tool():
    spec = importlib.util.spec_from_file_location(
        "ops_backfill_leaf_count", os.path.join(_REPO, "ops", "backfill-leaf-count.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeMnembook:
    def __init__(self):
        self.roots = {}

    def custodian_metadata(self, channel_id, book_uuid=None):
        return self.roots.get((channel_id, book_uuid))


@pytest.fixture
def store(tmp_path):
    return ContentStore(LocalDirBackend(str(tmp_path / "store")))


def _book(store, files):
    book = TreeBook(Archiver(store, FakeMnembook()), channel_id=1, book_uuid="bk")
    for path, data in sorted(files.items()):
        book.file(path, data, key=KEY, signer=None, file_arikuri=False)
    return book


FILES = {f"/m/{i % 3:02d}/post-{i:02d}.yobj": f"body {i}".encode() for i in range(11)}


def test_the_dry_run_derives_the_root_the_real_backfill_would_anchor(store):
    """The equality the whole tool rests on — asserted against a REAL `_recascade`, not against itself."""
    tool = _tool()
    book = _book(store, FILES)
    plan = tool.plan_book(book)
    assert "skip" not in plan and "anomaly" not in plan, plan

    real = book._recascade().root_kuri
    assert plan["after"] == real, f"dry run said {plan['after']}, the real re-cascade produced {real}"


def test_the_dry_run_WRITES_NOTHING(store):
    """The other half: the root above must have cost no store write, or the 'dry' is a lie."""
    tool = _tool()
    book = _book(store, FILES)

    puts = []
    real_put = store.put
    store.put = lambda data, *a, **kw: (puts.append(1), real_put(data, *a, **kw))[1]
    try:
        tool.plan_book(book)
    finally:
        store.put = real_put
    assert puts == [], f"the dry run performed {len(puts)} store writes"


def test_the_reported_total_is_the_LEAF_total_and_not_a_child_count(store):
    """The count is leaves, not direct children — so it survives the corpus being sharded.

    NOT a pin on "the number came from the cascade rather than a parallel derivation", which the name
    here first claimed: with no graft in the book, `len(book._leaves)` gives the same answer, so this body
    passes under exactly that defect. The graft test below is what distinguishes them, because a graft's
    leaves are in the total and are NOT in `book._leaves`. Verified by mutation: replacing the read-back
    with `len(book._leaves)` leaves this test green and fails that one."""
    tool = _tool()
    book = _book(store, FILES)
    plan = tool.plan_book(book)

    real_root = navigate.read_folder(store, book._recascade().root_kuri)
    assert plan["leaves"] == real_root["leaf_count"] == len(FILES)
    assert plan["folders"] > 1, "an unsharded corpus would not exercise the fold"
    assert plan["leaves"] != len(real_root["items"]), "too flat to distinguish leaves from children"


def test_an_UNCOUNTED_graft_reports_unknown_and_NAMES_the_graft(store):
    """The actionable half of the report. A graft whose root predates 2.1.0 leaves the book unknown, and
    the operator needs to know WHICH one — the count is only obtainable where the graft's bytes are."""
    tool = _tool()
    sub = cascade([Leaf(path="/frame.html", kuri=store.put(b"<html>"), size=6)], store).root_kuri
    stripped = json.loads(bytes(store.get(sub)).decode("utf-8"))
    del stripped["leaf_count"]                                  # a 2.0.0-era subtree root
    bare = store.put(canonical_json(stripped).encode("utf-8"))

    book = _book(store, FILES)
    book.mount_folder("/reel-1", bare)
    plan = tool.plan_book(book)
    assert plan["leaves"] is None, f"reported {plan['leaves']} over an uncounted graft"
    assert plan["unaccounted_mounts"] == ["/reel-1"]

    # positive control: the SAME graft, accounted, reports a number and names nothing.
    # This is ALSO where "the total is the cascade's own number" is actually pinned: the graft's leaf is
    # in the total but is NOT in `book._leaves`, so a parallel re-derivation from the book's own leaf set
    # undercounts by exactly the graft and this assertion fails.
    book2 = _book(store, FILES)
    book2.mount_folder("/reel-1", sub)
    plan2 = tool.plan_book(book2)
    assert plan2["unaccounted_mounts"] == []
    assert plan2["leaves"] == len(FILES) + 1 + 1, plan2["leaves"]   # + the graft's leaf + MOUNTS_PATH
    assert plan2["leaves"] != len(book2._leaves), "the book's own leaf set would have given this answer"


def test_an_empty_book_is_skipped_not_crashed(store):
    tool = _tool()
    book = TreeBook(Archiver(store, FakeMnembook()), channel_id=1, book_uuid="bk")
    assert "skip" in tool.plan_book(book)
