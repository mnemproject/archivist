"""O17 R3b: the archive state also lives in the HOLDING namespace book's `children/` entry and — a namespace — in
its OWN book's `/lifecycle.yobj`, where the namespace's members (and the Reading Room) can read it: the ledger (ch1)
is the custodian's book and they cannot.

On the same doubles as R3 (`test_archive_tools`): a REAL ledger and, here, REAL namespace books (strict
validation against each book's own stored type copy, provisioned at the OLD namespace_child 1.0.0 so the 1.1.0
upgrade is exercised, not assumed). The ACL chain double records every call: "no seat change" is asserted as no
add/remove call and an unchanged seat snapshot."""
from __future__ import annotations

import copy

import pytest

import test_archive_tools as r3
from _invkit import ChainedMnembook, make_book  # noqa: E402 — test_archive_tools puts physical/tests on the path

from custodian_toolbox import ToolContext
from custodian_toolbox.registry import TOOLS
from physical.app_registry import NAMESPACE_CHILD_LOCAL_TYPE, build_namespace_child
from physical.namespace_book import child_path, list_children, read_own_state, write_records

NOW, LATER = r3.NOW, r3.LATER
NS_BOOKS = {7: "bk-ns-team", 8: "bk-ns-films"}


class Stack(r3.Stack):
    """R3's stack plus `open_book` over real namespace books; `broken` channels refuse to open."""

    def __init__(self, ledger, chain, books):
        super().__init__(ledger, chain)
        self.books, self.broken, self.opened = books, set(), []

    def open_book(self, book_uuid, channel):
        self.opened.append(channel)
        if channel in self.broken:
            raise ConnectionError("namespace book unreachable")
        assert NS_BOOKS[channel] == book_uuid
        return self.books[channel]


def _setup(tmp_path):
    _ctx, ledger, chain = r3._setup(tmp_path)
    chain.actants[8].add(r3.CUST)                            # both are older namespaces, where the custodian stands
    old = copy.deepcopy(NAMESPACE_CHILD_LOCAL_TYPE)          # a namespace book provisioned before R3b
    old["$version"] = "1.0.0"
    for k in ("lifecycle", "lifecycle_change"):
        old["schema"]["properties"].pop(k)
    books = {}
    for ch, bk in NS_BOOKS.items():
        b = make_book(tmp_path / f"ns{ch}", channel_id=ch, book_uuid=bk, mnembook=ChainedMnembook())
        b.define_type(old, signer="cust", if_absent=False)
        b.anchor(signer="cust", committed_at=NOW)
        books[ch] = b
    # what create_book wrote for the two namespaced books (no state: never archived)
    for ch, kid in ((8, build_namespace_child(21, "bk-films", "volume", namespace_channel=8, purpose="data",
                                              origin_request="req-make-films")),
                    (7, build_namespace_child(22, "bk-code", "repo", namespace_channel=7, purpose="code"))):
        books[ch].file_record(kid, child_path(kid["channel_id"]), ytype=kid["ytype"], signer="cust", anchor=True,
                              committed_at=NOW)
    stack = Stack(ledger, chain, books)
    ctx = ToolContext(stack=r3.Live(stack), signer=r3.SIGNER, sudo_signer=r3.SUDO)
    return ctx, ledger, chain, stack


def _entry(stack, ns, ch):
    found = [c for c in list_children(stack.books[ns]) if c["channel_id"] == ch]
    assert len(found) <= 1
    return {k: v for k, v in found[0].items() if k != "ytype_version"} if found else None


def _own(stack, ns):
    got = read_own_state(stack.books[ns])
    return {k: v for k, v in got.items() if k != "ytype_version"} if got else None


def _no_seat_change(chain, seats):
    assert r3._acl_calls(chain) == [] and r3._seats(chain) == seats


def _sync(ctx, **kw):
    return TOOLS["sync_archive_entries"](ctx, committed_at=LATER, **r3.C, **kw)


# ---- archive / activate: the parent's children entry follows -----------------------------------------------------

def test_a_book_archived_and_activated_its_namespace_books_entry_follows(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    seats, before = r3._seats(chain), _entry(stack, 8, 21)

    out = r3._run(ctx, "archive")
    assert out["status"] == "done", out
    assert (out["children_entry"], out["children_namespace_channel"], out["children_path"]) == \
        ("written", 8, "/children/21.yobj")
    e = _entry(stack, 8, 21)
    assert e["lifecycle"] == "archived"
    assert e["lifecycle_change"] == {"status": "archived", "at": NOW, "reason": "the season is over"}
    assert "by" not in e["lifecycle_change"] and r3.BOB not in str(e)              # no address is copied
    assert {k: v for k, v in e.items() if not k.startswith("lifecycle")} == before   # every other field kept
    assert r3._book(ledger)["lifecycle"] == "archived"
    _no_seat_change(chain, seats)

    back = r3._run(ctx, "activate", reason="new season", committed_at=LATER)
    assert back["status"] == "done" and back["children_entry"] == "written"
    e = _entry(stack, 8, 21)
    assert e["lifecycle"] == "active"
    assert e["lifecycle_change"] == {"status": "active", "at": LATER, "reason": "new season"}
    _no_seat_change(chain, seats)
    assert "lifecycle" not in _entry(stack, 7, 22)                             # another child: untouched


def test_a_sub_namespace_archived_its_entry_in_the_parents_book_is_written_and_follows(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    seats = r3._seats(chain)
    assert _entry(stack, 7, 8) is None                    # no create path ever listed a sub-namespace

    out = r3._run(ctx, "archive", scope="namespace", key="/team/films", requester=r3.ALICE)
    assert out["status"] == "done" and out["children_entry"] == "written" and out["children_namespace_channel"] == 7
    e = _entry(stack, 7, 8)
    assert (e["channel_id"], e["book_uuid"], e["role"], e["namespace_channel"]) == (8, "bk-ns-films", "namespace", 7)
    assert e["lifecycle"] == "archived" and e["lifecycle_change"]["status"] == "archived"
    assert out["own_record"] == "written" and out["own_record_path"] == "/lifecycle.yobj"   # and its OWN book
    own = _own(stack, 8)
    assert (own["channel_id"], own["path"], own["parent_channel"], own["lifecycle"]) == \
        (8, "/team/films", 7, "archived")
    assert own["lifecycle_change"] == e["lifecycle_change"] and r3.ALICE not in str(own)
    assert stack.opened == [7, 8]                         # ledger first (R3), then the parent's entry, then its own

    back = r3._run(ctx, "activate", scope="namespace", key="/team/films", requester=r3.ALICE, committed_at=LATER)
    assert back["children_entry"] == "written" and back["own_record"] == "written"
    assert _entry(stack, 7, 8)["lifecycle"] == "active" and len(list_children(stack.books[7])) == 2
    assert _own(stack, 8)["lifecycle"] == "active" and _own(stack, 8)["lifecycle_change"]["at"] == LATER
    _no_seat_change(chain, seats)


def test_a_top_level_namespace_gets_its_own_book_record_and_a_book_in_no_namespace_says_none(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    seats = r3._seats(chain)
    top = r3._run(ctx, "archive", scope="namespace", key="/team", requester=r3.ALICE)
    assert top["status"] == "done" and top["children_entry"] == "none"      # no parent book (the root)…
    assert "root" in top["children_entry_reason"]
    assert top["own_record"] == "written"                                   # …but its own book carries it
    own = _own(stack, 7)
    assert (own["path"], own["lifecycle"], "parent_channel" in own) == ("/team", "archived", False)
    assert own["lifecycle_change"] == {"status": "archived", "at": NOW, "reason": "the season is over"}
    assert stack.opened == [7]
    loose = r3._run(ctx, "archive", key="bk-loose", requester=r3.CUST)
    assert loose["status"] == "done" and loose["children_entry"] == "none" and "own_record" not in loose
    assert "no namespace" in loose["children_entry_reason"]
    assert stack.opened == [7]
    _no_seat_change(chain, seats)


# ---- a failed second write: done + pending, then repaired by sync_archive_entries --------------------------------

def test_a_failed_children_write_leaves_the_act_done_and_pending_and_sync_repairs_it(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    seats = r3._seats(chain)
    stack.broken.add(8)

    out = r3._run(ctx, "archive")
    assert out["status"] == "done" and out["record"]                   # the ledger decides the act
    assert out["children_entry"] == "pending" and out["children_namespace_channel"] == 8
    assert "sync_archive_entries" in out["children_entry_reason"]
    assert r3._book(ledger)["lifecycle"] == "archived"
    assert "lifecycle" not in _entry(stack, 8, 21)                    # the entry still says nothing

    still = _sync(ctx, dry_run=False)                                  # the book is still unreachable
    assert still["status"] == "failed"
    assert [(f["target"], f["namespace_channel"]) for f in still["failed"]] == [("children", 8), ("own", 8)]

    stack.broken.clear()
    dry = _sync(ctx, dry_run=True)
    assert dry["status"] == "done" and dry["dry_run"] is True and dry["written"] == []
    assert dry["changes"] == [{"target": "children", "scope": "book", "book_uuid": "bk-films", "channel_id": 21,
                               "namespace_channel": 8,
                               "action": "rewrite", "ledger": "archived", "entry": "active"}]
    assert "lifecycle" not in _entry(stack, 8, 21)                    # a dry run writes nothing

    fixed = _sync(ctx, dry_run=False)
    assert fixed["status"] == "done" and fixed["written"][0]["paths"] == ["/children/21.yobj"]
    e = _entry(stack, 8, 21)
    assert e["lifecycle"] == "archived" and e["lifecycle_change"] == \
        {"status": "archived", "at": NOW, "reason": "the season is over"}

    again = _sync(ctx, dry_run=False)                                  # idempotent
    assert again["status"] == "done" and again["changes"] == [] and again["written"] == []
    # entries: bk-films, bk-code, /team/films; own records: /team, /team/films
    assert again["checked"] == again["agree"] == 5
    _no_seat_change(chain, seats)


def test_sync_rewrites_an_entry_that_claims_a_state_the_ledger_does_not_hold(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    r3._run(ctx, "archive", scope="namespace", key="/team/films", requester=r3.ALICE)
    stack.books[7].define_type(NAMESPACE_CHILD_LOCAL_TYPE, signer="cust")
    lying = build_namespace_child(22, "bk-code", "repo", namespace_channel=7, purpose="code", lifecycle="archived",
                                  lifecycle_change={"status": "archived", "at": NOW, "reason": "by hand"})
    stack.books[7].file_record(lying, child_path(22), ytype=lying["ytype"], signer="cust", anchor=True,
                               committed_at=NOW)
    dry = _sync(ctx, dry_run=True)
    assert [(c["channel_id"], c["action"], c["ledger"], c["entry"]) for c in dry["changes"]] == \
        [(22, "rewrite", "active", "archived")]
    _sync(ctx, dry_run=False)
    e = _entry(stack, 7, 22)
    assert e["lifecycle"] == "active" and "lifecycle_change" not in e     # the ledger never archived it
    assert _entry(stack, 7, 8)["lifecycle"] == "archived"                 # the sub-namespace's is untouched
    assert _sync(ctx, dry_run=True)["changes"] == []


def test_sync_backfills_a_missing_entry_only_for_something_with_a_state(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    stack.broken.add(7)
    out = r3._run(ctx, "archive", scope="namespace", key="/team/films", requester=r3.ALICE)
    assert out["children_entry"] == "pending"
    stack.broken.clear()
    dry = _sync(ctx, dry_run=True)
    assert out["own_record"] == "written"                                  # the own book (ch8) is a separate book
    assert [(c["target"], c.get("path"), c["action"]) for c in dry["changes"]] == [("children", "/team/films",
                                                                                    "create")]
    _sync(ctx, dry_run=False)
    assert _entry(stack, 7, 8)["lifecycle"] == "archived"


def test_sync_refuses_a_dry_run_that_is_not_a_bool(tmp_path):
    ctx, *_ = _setup(tmp_path)
    assert _sync(ctx, dry_run="yes")["status"] == "routed"


# ---- a re-file keeps the state ----------------------------------------------------------------------------------

def test_a_re_filed_children_entry_keeps_the_archive_state(tmp_path):
    """create_book's re-drive / create_project's re-drive build the entry afresh (no state): it must not
    un-archive the book in its namespace book, as R3's re-files do not on the ledger."""
    ctx, ledger, chain, stack = _setup(tmp_path)
    r3._run(ctx, "archive")
    archived = _entry(stack, 8, 21)
    fresh = build_namespace_child(21, "bk-films", "volume", namespace_channel=8, purpose="data",
                                  origin_request="req-make-films")
    assert "lifecycle" not in fresh
    out = write_records(stack.books[8], children=[fresh], signer="cust", committed_at=LATER)
    assert out["unchanged"] == ["/children/21.yobj"] and out["anchor"] is None
    assert _entry(stack, 8, 21) == archived

    moved = {**fresh, "purpose": "footage"}                            # a re-file that changes another field
    write_records(stack.books[8], children=[moved], signer="cust", committed_at=LATER)
    e = _entry(stack, 8, 21)
    assert e["purpose"] == "footage" and e["lifecycle"] == "archived" and e["lifecycle_change"] == \
        archived["lifecycle_change"]


def test_the_create_book_writer_carries_the_state_through_namespace_records(tmp_path):
    """`_write_namespace_records` (every create path's writer) over an archived entry keeps it archived."""
    from custodian_toolbox.tools.governance import _write_namespace_records
    ctx, ledger, chain, stack = _setup(tmp_path)
    r3._run(ctx, "archive")
    _write_namespace_records(stack, ledger, 8, signer="cust", committed_at=LATER,
                             children=[build_namespace_child(21, "bk-films", "volume", namespace_channel=8,
                                                             purpose="data", origin_request="req-make-films")])
    assert _entry(stack, 8, 21)["lifecycle"] == "archived"


# ---- a namespace: both copies, each pending on its own, both repaired by sync ------------------------------------

def test_a_sub_namespace_with_both_copies_pending_is_repaired_by_sync(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    seats = r3._seats(chain)
    stack.broken.update({7, 8})
    out = r3._run(ctx, "archive", scope="namespace", key="/team/films", requester=r3.ALICE)
    assert out["status"] == "done" and r3._ns(ledger, "/team/films")["lifecycle"] == "archived"
    assert out["children_entry"] == "pending" and out["own_record"] == "pending"
    assert "/lifecycle.yobj" in out["own_record_reason"] and "sync_archive_entries" in out["own_record_reason"]
    assert stack.opened == [7, 8]                                          # the own record is still attempted

    stack.broken.clear()
    dry = _sync(ctx, dry_run=True)
    assert sorted((c["target"], c["namespace_channel"], c["action"]) for c in dry["changes"]) == \
        [("children", 7, "create"), ("own", 8, "create")]
    assert _entry(stack, 7, 8) is None and _own(stack, 8) is None         # a dry run writes nothing

    fixed = _sync(ctx, dry_run=False)
    assert fixed["status"] == "done"
    assert sorted((w["namespace_channel"], tuple(w["paths"])) for w in fixed["written"]) == \
        [(7, ("/children/8.yobj",)), (8, ("/lifecycle.yobj",))]
    assert _entry(stack, 7, 8)["lifecycle"] == _own(stack, 8)["lifecycle"] == "archived"
    assert _sync(ctx, dry_run=False)["written"] == []                     # idempotent
    _no_seat_change(chain, seats)


def test_only_the_own_record_pending_on_a_top_level_namespace_is_repaired(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    stack.broken.add(7)
    out = r3._run(ctx, "archive", scope="namespace", key="/team", requester=r3.ALICE)
    assert (out["status"], out["children_entry"], out["own_record"]) == ("done", "none", "pending")
    stack.broken.clear()
    r3._run(ctx, "activate", scope="namespace", key="/team", requester=r3.ALICE, committed_at=LATER)
    assert _own(stack, 7)["lifecycle"] == "active"                        # a later act writes the current state
    assert _sync(ctx, dry_run=True)["changes"] == []


def test_sync_rewrites_an_own_record_that_disagrees(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    r3._run(ctx, "archive", scope="namespace", key="/team", requester=r3.ALICE)
    from physical.app_registry import build_namespace_lifecycle
    from physical.namespace_book import write_own_state
    write_own_state(stack.books[7], build_namespace_lifecycle(7, "/team", lifecycle="active"), signer="cust",
                    committed_at=NOW)
    dry = _sync(ctx, dry_run=True)
    assert [(c["target"], c["path"], c["ledger"], c["entry"]) for c in dry["changes"]] == \
        [("own", "/team", "archived", "active")]
    _sync(ctx, dry_run=False)
    assert _own(stack, 7)["lifecycle"] == "archived" and _sync(ctx, dry_run=True)["changes"] == []


# ---- review round 1 (#1272) ---------------------------------------------------------------------------------------

def test_a_new_book_on_a_reused_pooled_channel_does_not_inherit_the_old_books_archived_state(tmp_path):
    """B1: a pooled channel is reused WITH its book uuid for a new book, placed by another request for another
    project (create_book use_pool=True, step 5c). Its entry must read active, never the old book's `archived`
    and its member-readable reason. (The reviewer's probe, kept as the regression test.)"""
    from physical import archive_lifecycle as al
    from custodian_toolbox.tools.governance import _write_namespace_records
    ctx, ledger, chain, stack = _setup(tmp_path)
    r3._run(ctx, "archive")
    assert _entry(stack, 8, 21)["lifecycle"] == "archived"
    _write_namespace_records(stack, ledger, 8, signer="cust", committed_at=LATER,
                             children=[build_namespace_child(21, "bk-films", "repo", namespace_channel=8,
                                                             project_id="newproj", purpose="code",
                                                             origin_request="req-NEW-book")])
    e = _entry(stack, 8, 21)
    assert e["origin_request"] == "req-NEW-book"
    assert e["lifecycle"] == "active" and "lifecycle_change" not in e
    assert "the season is over" not in str(e)
    assert al.child_agrees(e, {"book_uuid": "bk-films", "channel_id": 21, "status": "active"})


def test_sync_reports_a_book_under_a_retired_or_unknown_namespace_once_as_orphaned(tmp_path):
    from physical.app_registry import build_book_registration, build_namespace_registration
    ctx, ledger, chain, stack = _setup(tmp_path)
    ledger.file_namespace_registration(build_namespace_registration(9, "bk-ns-old", "/old", status="retired"),
                                       signer="cust", committed_at=NOW)
    for reg in (build_book_registration("bk-a", 31, None, purpose="data", namespace_channel=9, role="volume"),
                build_book_registration("bk-b", 32, None, purpose="data", namespace_channel=9, role="volume"),
                build_book_registration("bk-c", 33, None, purpose="data", namespace_channel=12, role="volume")):
        ledger.file_book_registration(reg, signer="cust", committed_at=NOW)
    out = _sync(ctx, dry_run=False)
    assert out["status"] == "done" and out["failed"] == []
    assert out["orphaned"] == [
        {"namespace_channel": 9, "channels": [31, 32], "reason": "the holding namespace is retired"},
        {"namespace_channel": 12, "channels": [33], "reason": "no namespace registration holds this channel"}]
    assert 9 not in stack.opened and 12 not in stack.opened


# ---- follow-up: an entry built for a pre-NS2b book is the same placement as its later re-drive -------------------

def test_a_built_entry_carries_origin_request_so_a_create_project_re_drive_keeps_the_state(tmp_path):
    """A book placed before NS2b has no children entry; its first archive BUILDS one from the registration. That
    entry must carry the registration's `origin_request` and `project_id`, or a later `create_project` re-drive
    (which writes the entry afresh with both) is not `same_placement` and writes `active` over `archived`."""
    from physical.app_registry import build_book_registration
    from custodian_toolbox.tools.governance import _write_namespace_records
    ctx, ledger, chain, stack = _setup(tmp_path)
    ledger.file_book_registration(build_book_registration("bk-old", 24, "proj-old", purpose="data",
                                                          namespace_channel=8, role="volume",
                                                          origin_request="req-old"),
                                  signer="cust", committed_at=NOW)
    chain.actants[24], chain.listeners[24] = set(), set()
    assert _entry(stack, 8, 24) is None
    out = r3._run(ctx, "archive", key="bk-old")
    assert out["status"] == "done" and out["children_entry"] == "written"
    built = _entry(stack, 8, 24)
    assert (built["origin_request"], built["project_id"], built["lifecycle"]) == ("req-old", "proj-old", "archived")

    # create_project's re-drive of the request that made it: the entry afresh, no state
    _write_namespace_records(stack, ledger, 8, signer="cust", committed_at=LATER,
                             children=[build_namespace_child(24, "bk-old", "volume", namespace_channel=8,
                                                             project_id="proj-old", purpose="data",
                                                             origin_request="req-old")])
    e = _entry(stack, 8, 24)
    assert e["lifecycle"] == "archived" and e["lifecycle_change"] == built["lifecycle_change"]


# ---- sync races (H2, M4): scheduled, the sync meets a second writer on the same key ---------------------------------
# A second VIEW is a second book object over the SAME content store and the SAME chain (a single view hides the
# race: it never reads what the other wrote). `view` opens one.

def _view(tmp_path, stack, ns=None):
    """A second view of namespace `ns`'s book (or, with no `ns`, of the ledger) over the same store and chain."""
    if ns is None:
        return make_book(tmp_path / "ledger", mnembook=stack.ledger.archiver.mnembook, book_uuid="LEDGER")
    return make_book(tmp_path / f"ns{ns}", channel_id=ns, book_uuid=NS_BOOKS[ns],
                     mnembook=stack.books[ns].archiver.mnembook)


def _archive_pending(ctx, stack):
    """bk-films archived in the ledger while its holding namespace book (ch8) never got the entry."""
    stack.broken.add(8)
    assert r3._run(ctx, "archive")["children_entry"] == "pending"
    stack.broken.clear()


def test_sync_does_not_overwrite_a_fresher_ledger_state_written_mid_run(tmp_path):
    from physical import archive_lifecycle as al
    ctx, ledger, chain, stack = _setup(tmp_path)
    _archive_pending(ctx, stack)                       # the run will read: archived, the entry says active
    other = _view(tmp_path, stack)                     # the console's toolbox: activates the book mid-run
    real, fired = stack.open_book, []

    def open_then_activate(book_uuid, channel):
        if not fired:
            fired.append(channel)
            reg = next(r for r in other.list_book_registrations() if r["book_uuid"] == "bk-films")
            other.file_book_registration(al.transition(reg, al.ACTIVE, at=LATER, by=r3.BOB, reason="new season"),
                                         signer="cust", committed_at=LATER)
        return real(book_uuid, channel)
    stack.open_book = open_then_activate

    out = _sync(ctx, dry_run=False)
    assert fired and out["status"] == "done", out
    assert [(s["target"], s["channel_id"], s["namespace_channel"]) for s in out["skipped"]] == [("children", 21, 8)]
    assert "changed during the run" in out["skipped"][0]["reason"] and "now active" in out["skipped"][0]["reason"]
    assert out["written"] == [] and "lifecycle" not in _entry(stack, 8, 21)   # the stale "archived" was NOT written
    assert r3._book(ledger)["lifecycle"] == "active"

    stack.open_book = real
    again = _sync(ctx, dry_run=False)                  # the next run takes the newer state, from the ledger
    assert again["status"] == "done" and again["skipped"] == [] and again["written"][0]["paths"] == ["/children/21.yobj"]
    e = _entry(stack, 8, 21)
    assert e["lifecycle"] == "active" and e["lifecycle_change"] == {"status": "active", "at": LATER,
                                                                    "reason": "new season"}


def test_sync_does_not_overwrite_a_fresher_own_record_state_written_mid_run(tmp_path):
    from physical import archive_lifecycle as al
    ctx, ledger, chain, stack = _setup(tmp_path)
    stack.broken.add(8)                                # /team/films archived: the own record (ch8) is pending
    out = r3._run(ctx, "archive", scope="namespace", key="/team/films", requester=r3.ALICE)
    assert out["own_record"] == "pending"
    stack.broken.clear()
    other = _view(tmp_path, stack)
    real, calls = stack.open_book, []

    def activate_before_the_own_pass(book_uuid, channel):
        calls.append(channel)
        if len(calls) == 2:                            # the second open: the own-record pass (the first is ch7's)
            reg = next(r for r in other.list_namespace_registrations() if r["path"] == "/team/films")
            other.file_namespace_registration(al.transition(reg, al.ACTIVE, at=LATER, by=r3.ALICE, reason="back"),
                                              signer="cust", committed_at=LATER)
        return real(book_uuid, channel)
    stack.open_book = activate_before_the_own_pass

    out = _sync(ctx, dry_run=False)
    assert out["status"] == "done", out
    assert ("own", 8) in [(s["target"], s["channel_id"]) for s in out["skipped"]]
    assert _own(stack, 8) is None                      # nothing stale written into the namespace's own book


def _race_before_the_write(book, other, ns, fn):
    """Run `fn(other)` (a second writer on the same book) just before `book` files its first record: after it was
    opened and read, before it anchors."""
    fired = []

    def before(real):
        def racing(*a, **k):
            if not fired:
                fired.append(1)
                fn(other)
            return real(*a, **k)
        return racing
    book.file_record, book.file_records = before(book.file_record), before(book.file_records)
    return fired


def _other_child(channel, book_uuid):
    return build_namespace_child(channel, book_uuid, "volume", namespace_channel=8, purpose="data")


def _other_writes_a_child(other):
    kid = _other_child(31, "bk-other")
    other.define_type(NAMESPACE_CHILD_LOCAL_TYPE, signer="cust")
    other.file_record(kid, child_path(31), ytype=kid["ytype"], signer="cust", anchor=True, committed_at=LATER)


def test_a_concurrent_children_write_between_open_and_anchor_is_refused_not_dropped(tmp_path):
    from physical.namespace_book import AnchorRefused
    ctx, ledger, chain, stack = _setup(tmp_path)
    book, other = stack.books[8], _view(tmp_path, stack, 8)
    list_children(book)                                           # opened and read here
    fired = _race_before_the_write(book, other, 8, _other_writes_a_child)
    mine = build_namespace_child(21, "bk-films", "volume", namespace_channel=8, purpose="data",
                                 lifecycle="archived",
                                 lifecycle_change={"status": "archived", "at": NOW, "reason": "x"})

    with pytest.raises(AnchorRefused, match="try again"):
        write_records(book, children=[mine], signer="cust", committed_at=LATER)
    assert fired
    fresh = _view(tmp_path, stack, 8)
    assert sorted(c["channel_id"] for c in list_children(fresh)) == [21, 31]     # the other writer's commit stands
    assert "lifecycle" not in [c for c in list_children(fresh) if c["channel_id"] == 21][0]   # and mine did not land

    retry = write_records(_view(tmp_path, stack, 8), children=[mine], signer="cust", committed_at=LATER)
    assert retry["anchor"] and sorted(c["channel_id"] for c in list_children(_view(tmp_path, stack, 8))) == [21, 31]


def test_a_concurrent_own_record_write_is_refused_not_dropped(tmp_path):
    from physical.app_registry import build_namespace_lifecycle
    from physical.namespace_book import AnchorRefused, write_own_state
    ctx, ledger, chain, stack = _setup(tmp_path)
    book, other = stack.books[8], _view(tmp_path, stack, 8)
    read_own_state(book)
    rec = build_namespace_lifecycle(8, "/team/films", parent_channel=7, lifecycle="archived",
                                    lifecycle_change={"status": "archived", "at": NOW, "reason": "x"})
    _race_before_the_write(book, other, 8, _other_writes_a_child)

    with pytest.raises(AnchorRefused):
        write_own_state(book, rec, signer="cust", committed_at=LATER)
    fresh = _view(tmp_path, stack, 8)
    assert read_own_state(fresh) is None and 31 in [c["channel_id"] for c in list_children(fresh)]


def test_sync_reports_a_refused_anchor_as_failed_never_as_written_and_the_next_run_repairs_it(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    _archive_pending(ctx, stack)
    other = _view(tmp_path, stack, 8)
    fired = _race_before_the_write(stack.books[8], other, 8, _other_writes_a_child)

    out = _sync(ctx, dry_run=False)
    assert fired and out["status"] == "failed", out
    bad = [f for f in out["failed"] if f["target"] == "children"]
    assert [f["namespace_channel"] for f in bad] == [8] and "try again" in bad[0]["reason"]
    assert [w for w in out["written"] if w["namespace_channel"] == 8 and "/children/21.yobj" in w["paths"]] == []
    stack.books[8] = _view(tmp_path, stack, 8)          # what the chain holds (the refused book keeps its tail)
    assert "lifecycle" not in _entry(stack, 8, 21)

    fixed = _sync(ctx, dry_run=False)
    assert fixed["status"] == "done" and _entry(stack, 8, 21)["lifecycle"] == "archived"
    assert 31 in [c["channel_id"] for c in list_children(stack.books[8])]        # the other writer's entry survived


def test_a_second_write_through_the_same_book_is_its_own_base(tmp_path):
    ctx, ledger, chain, stack = _setup(tmp_path)
    book = stack.books[8]
    for ch, t in ((41, NOW), (42, LATER)):
        kid = _other_child(ch, f"bk-{ch}")
        assert write_records(book, children=[kid], signer="cust", committed_at=t)["anchor"]
    assert sorted(c["channel_id"] for c in list_children(_view(tmp_path, stack, 8))) == [21, 41, 42]


# ---- review round 1 (the sync races): books share a REPOSITORY, as `Stack.open_book` does ------------------------

def _shared(tmp_path):
    """Namespace 8's book over a shared index repository (one process), plus the chain and content dir."""
    from index.repository import InMemoryRepository
    chain, repo, d = ChainedMnembook(), InMemoryRepository(), tmp_path / "shared8"
    mk = lambda r=repo: make_book(d, channel_id=8, book_uuid=NS_BOOKS[8], mnembook=chain, repository=r)  # noqa: E731
    first = mk()
    first.define_type(NAMESPACE_CHILD_LOCAL_TYPE, signer="cust")
    k = _other_child(21, "bk-21")
    first.file_record(k, child_path(21), ytype=k["ytype"], signer="cust", anchor=True, committed_at=NOW)
    return chain, mk, lambda: mk(InMemoryRepository())          # (chain, this process's view, ANOTHER process's)


def test_a_refused_write_leaves_no_tail_for_the_next_open_to_build_on(tmp_path):
    from physical.app_registry import build_namespace_lifecycle
    from physical.namespace_book import AnchorRefused, write_own_state
    chain, mine, theirs = _shared(tmp_path)
    book = mine()
    list_children(book)
    k31 = _other_child(31, "bk-31")
    other = theirs()
    other.file_record(k31, child_path(31), ytype=k31["ytype"], signer="cust", anchor=True, committed_at=LATER)
    entry = build_namespace_child(21, "bk-21", "volume", namespace_channel=8, purpose="data", lifecycle="archived",
                                  lifecycle_change={"status": "archived", "at": NOW, "reason": "x"})
    with pytest.raises(AnchorRefused):
        write_records(book, children=[entry], signer="cust", committed_at=LATER)

    again = mine()                                     # what the next `open_book` in this process returns
    assert sorted(c["channel_id"] for c in list_children(again)) == [21, 31]      # no resumed tail: it sees the chain
    own = build_namespace_lifecycle(8, "/team/films", parent_channel=7, lifecycle="archived",
                                    lifecycle_change={"status": "archived", "at": NOW, "reason": "x"})
    assert write_own_state(again, own, signer="cust", committed_at=LATER)["anchor"]
    truth = theirs()
    assert sorted(c["channel_id"] for c in list_children(truth)) == [21, 31]      # 31 survived
    assert "lifecycle" not in [c for c in list_children(truth) if c["channel_id"] == 21][0]


def test_a_writer_landing_while_the_book_is_being_read_is_refused_not_dropped(tmp_path):
    from physical.namespace_book import AnchorRefused
    chain, mine, theirs = _shared(tmp_path)
    book, real = mine(), None
    real = book.list_records

    def reads_then_a_racer_lands(*a, **k):
        out = real(*a, **k)                            # the freshen and the walk are done…
        if not getattr(reads_then_a_racer_lands, "fired", False):
            reads_then_a_racer_lands.fired = True
            o, k31 = theirs(), _other_child(31, "bk-31")      # …and a writer lands before this one's next step
            o.file_record(k31, child_path(31), ytype=k31["ytype"], signer="cust", anchor=True, committed_at=LATER)
        return out
    book.list_records = reads_then_a_racer_lands
    with pytest.raises(AnchorRefused):
        write_records(book, children=[_other_child(41, "bk-41")], signer="cust", committed_at=LATER)
    assert sorted(c["channel_id"] for c in list_children(theirs())) == [21, 31]


def test_an_anchor_that_landed_and_then_raised_is_not_called_refused(tmp_path):
    from physical.namespace_book import AnchorRefused
    chain, mine, theirs = _shared(tmp_path)
    book = mine()
    real = book.anchor

    def lands_then_raises(**k):
        real(**k)
        raise ConnectionError("socket closed after the extrinsic")
    book.anchor = lands_then_raises
    with pytest.raises(ConnectionError):
        write_records(book, children=[_other_child(41, "bk-41")], signer="cust", committed_at=LATER)
    assert 41 in [c["channel_id"] for c in list_children(theirs())]
