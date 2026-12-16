"""O17 R3: `archive` / `activate` a BOOK or a NAMESPACE, on a chain double over a REAL ledger.

The ledger is a real `PrincipalBook` (physical/tests/_invkit: a sealed, anchoring book over a content store), so
every registration is validated strict against the book's own stored type copy — the 1.6.0 / 1.2.0 bumps are
exercised, not assumed. The ACL chain double records EVERY call made on it: "no seat change" is asserted as "no
add/remove actant/listener call" and an unchanged seat snapshot.

O10 as amended: archiving changes ONLY the lifecycle and the visibility. Every seat stays as it was, nothing is
deleted, and there is nothing to restore on activate. O11: the default listings leave archived items out; a
direct read still answers."""
from __future__ import annotations

import copy
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "physical" / "tests"))

import custodian_toolbox.registry  # noqa: F401,E402
from custodian_toolbox import ToolContext  # noqa: E402
from custodian_toolbox.registry import TOOLS  # noqa: E402

from _invkit import ChainedMnembook, make_book  # noqa: E402
from physical.app_registry import build_book_registration, build_namespace_registration  # noqa: E402

NOW, LATER = "2026-12-07T10:00:00Z", "2026-12-07T11:00:00Z"
CUST, HAND2 = "5Cust", "5Hand2"
# real ss58s: the authority rule compares addresses by public key
ALICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"   # actant of /team (ch7)
BOB = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"     # actant of /team/films (ch8)
LISA = "5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y"    # a listener of both
AGENT = "5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy"   # Bob's agent, seated as an actant on ch8
EVE = "5HGjWAeFDfFCWPsjFQdVV2Msvz2XtMktvgocEZcCj68kUMaw"     # a non-member
ACL_CALLS = ("add_actant", "remove_actant", "add_listener", "remove_listener")
C = {"inventory_book_uuid": "LEDGER", "inventory_channel": 1}


class Key:
    def __init__(self, address):
        self.ss58_address = address


SIGNER, SUDO = Key(CUST), Key(HAND2)


class Chain:
    """Each channel's actant (write) and listener (read) sets. EVERY call lands in `calls`."""

    def __init__(self, seats):
        self.actants = {ch: set(s["actants"]) for ch, s in seats.items()}
        self.listeners = {ch: set(s["listeners"]) for ch, s in seats.items()}
        self.calls: list = []
        self.fail: set = set()

    def channel_actants(self, ch):
        self.calls.append(("channel_actants", ch))
        if ch in self.fail:
            raise ConnectionError("rpc down")
        return sorted(self.actants.get(ch, ()))

    def channel_listeners(self, ch):
        self.calls.append(("channel_listeners", ch))
        return sorted(self.listeners.get(ch, ()))

    def genesis_hash(self):
        return "0xgen"

    def _acl(self, name, table, ch, a, add):
        self.calls.append((name, ch, a))
        (table.setdefault(ch, set()).add if add else table.setdefault(ch, set()).discard)(a)

    def add_actant(self, ch, a, *, signer):
        self._acl("add_actant", self.actants, ch, a, True)

    def remove_actant(self, ch, a, *, signer):
        self._acl("remove_actant", self.actants, ch, a, False)

    def add_listener(self, ch, a, *, signer):
        self._acl("add_listener", self.listeners, ch, a, True)

    def remove_listener(self, ch, a, *, signer):
        self._acl("remove_listener", self.listeners, ch, a, False)


SEATS = {7: {"actants": [CUST, ALICE], "listeners": [LISA]},
         8: {"actants": [BOB, AGENT], "listeners": [LISA]},
         21: {"actants": [BOB, ALICE], "listeners": [LISA]},
         22: {"actants": [ALICE], "listeners": [LISA, BOB]},
         23: {"actants": [EVE], "listeners": []}}


class Stack:
    def __init__(self, ledger, chain):
        self.inventory, self.mnembook, self.ledger = ledger, chain, ledger

    def conversation_book(self, book_uuid, channel):
        assert (book_uuid, channel) == ("LEDGER", 1)
        return self.ledger


class Live:
    def __init__(self, raw):
        self.raw = raw


def _directory(table=None):
    """The `requester_directory` seam: `(standing, records)`. A person is listed by an active address entry; an
    agent by an agent_identity record under its person."""
    table = table or {}
    seen: list = []

    def read(requester):
        seen.append(requester)
        if requester == AGENT:
            return "active", [{"ytype": "/ytypes/agent_identity/", "address": AGENT, "person": BOB,
                               "status": "active"}]
        if requester in (ALICE, BOB, LISA, EVE):
            return table.get(requester, "active"), [{"ytype": "/ytypes/address/", "address": requester,
                                                     "status": "active"}]
        return None, None
    read.seen = seen
    return read


def _setup(tmp_path):
    ledger = make_book(tmp_path / "ledger", mnembook=ChainedMnembook(), book_uuid="LEDGER")
    ledger.ensure_book_registration_type(signer="cust", committed_at=NOW)
    ledger.ensure_namespace_registration_type(signer="cust", committed_at=NOW)
    ledger.file_namespace_registration(build_namespace_registration(7, "bk-ns-team", "/team"),
                                       signer="cust", committed_at=NOW)
    ledger.file_namespace_registration(build_namespace_registration(8, "bk-ns-films", "/team/films",
                                                                    parent_channel=7),
                                       signer="cust", committed_at=NOW)
    for reg in (build_book_registration("bk-films", 21, None, purpose="data", namespace_channel=8, role="volume"),
                build_book_registration("bk-code", 22, None, purpose="code", namespace_channel=7, role="repo"),
                build_book_registration("bk-loose", 23, "old-project", purpose="data")):
        ledger.file_book_registration(reg, signer="cust", committed_at=NOW)
    chain = Chain(copy.deepcopy(SEATS))
    stack = Stack(ledger, chain)
    ctx = ToolContext(stack=Live(stack), signer=SIGNER, sudo_signer=SUDO)
    return ctx, ledger, chain


def _run(ctx, kind, *, scope="book", key="bk-films", **kw):
    args = dict(requester=BOB, configurator=CUST, scope=scope, reason="the season is over",
                request_uuid=f"req-{kind}", committed_at=NOW, requester_directory=_directory(), **C)
    args["book_uuid" if scope == "book" else "path"] = key
    args.update(kw)
    return TOOLS[kind](ctx, **args)


def _book(ledger, bk="bk-films"):
    return next(r for r in ledger.list_book_registrations() if r["book_uuid"] == bk)


def _ns(ledger, path):
    return next(r for r in ledger.list_namespace_registrations(include_retired=True) if r["path"] == path)


def _seats(chain):
    return {ch: (sorted(chain.actants[ch]), sorted(chain.listeners[ch])) for ch in chain.actants}


def _acl_calls(chain):
    return [c for c in chain.calls if c[0] in ACL_CALLS]


def _strip(r):
    return {k: v for k, v in r.items() if k not in ("lifecycle", "history", "ytype_version")}


# ---- the round trip: lifecycle and history only, no seat ---------------------------------------------------------

def test_a_book_round_trip_changes_only_its_lifecycle_and_history_and_no_seat(tmp_path):
    ctx, ledger, chain = _setup(tmp_path)
    seats, before = _seats(chain), _book(ledger)

    out = _run(ctx, "archive")
    assert out["status"] == "done", out
    assert (out["scope"], out["book_uuid"], out["from"], out["to"], out["channel_id"]) == \
        ("book", "bk-films", "active", "archived", 21)
    assert out["record"] and out["committed_at"] == NOW and out["directory_checked"] is True
    reg = _book(ledger)
    assert reg["lifecycle"] == "archived" and reg["status"] == "active"      # still an ACTIVE registration
    assert reg["history"] == [{"status": "archived", "at": NOW, "by": BOB, "reason": "the season is over",
                               "request": "req-archive"}]
    assert out["history_entry"] == reg["history"][-1]
    assert _strip(reg) == _strip(before)                                       # nothing else changed or went
    assert _acl_calls(chain) == [] and _seats(chain) == seats
    assert chain.calls == [("channel_actants", 8)]                             # the authority read, only

    back = _run(ctx, "activate", reason="new season", committed_at=LATER)
    assert back["status"] == "done" and (back["from"], back["to"]) == ("archived", "active")
    reg = _book(ledger)
    assert reg["lifecycle"] == "active" and [h["status"] for h in reg["history"]] == ["archived", "active"]
    assert reg["history"][-1] == {"status": "active", "at": LATER, "by": BOB, "reason": "new season",
                                  "request": "req-activate"}
    assert _strip(reg) == _strip(before) and _acl_calls(chain) == [] and _seats(chain) == seats


def test_a_namespace_round_trip_changes_only_its_lifecycle_and_history_and_no_seat(tmp_path):
    ctx, ledger, chain = _setup(tmp_path)
    seats, before = _seats(chain), _ns(ledger, "/team/films")

    out = _run(ctx, "archive", scope="namespace", key="/team/films", requester=ALICE)   # the PARENT's actant
    assert out["status"] == "done", out
    assert (out["scope"], out["path"], out["to"], out["channel_id"]) == ("namespace", "/team/films", "archived", 8)
    ns = _ns(ledger, "/team/films")
    assert ns["lifecycle"] == "archived" and ns["status"] == "active"
    assert ns["history"] == [{"status": "archived", "at": NOW, "by": ALICE, "reason": "the season is over",
                              "request": "req-archive"}]
    assert _strip(ns) == _strip(before)
    # its books and its children are NOT archived with it: only the one registration changed
    assert "lifecycle" not in _book(ledger) and "lifecycle" not in _ns(ledger, "/team")
    assert _acl_calls(chain) == [] and _seats(chain) == seats

    back = _run(ctx, "activate", scope="namespace", key="/team/films", requester=BOB, reason="back")  # its own
    assert back["status"] == "done"
    ns = _ns(ledger, "/team/films")
    assert ns["lifecycle"] == "active" and [h["by"] for h in ns["history"]] == [ALICE, BOB]
    assert _acl_calls(chain) == [] and _seats(chain) == seats


@pytest.mark.parametrize("who", [CUST, HAND2])
def test_the_custodian_may_with_any_hand_key_and_is_never_looked_up_and_reads_no_chain(tmp_path, who):
    ctx, ledger, chain = _setup(tmp_path)
    read = _directory()
    out = _run(ctx, "archive", requester=who, key="bk-loose", requester_directory=read)  # a book in no namespace
    assert out["status"] == "done" and out["directory_checked"] is False
    assert read.seen == [] and chain.calls == []
    assert _book(ledger, "bk-loose")["history"][-1]["by"] == who
    out = _run(ctx, "archive", requester=who, scope="namespace", key="/team", requester_directory=read)
    assert out["status"] == "done" and chain.calls == []


def test_an_actant_of_the_namespaces_own_channel_may_archive_it(tmp_path):
    ctx, ledger, _chain = _setup(tmp_path)
    assert _run(ctx, "archive", scope="namespace", key="/team", requester=ALICE)["status"] == "done"
    assert _ns(ledger, "/team")["lifecycle"] == "archived"


def test_a_seat_changed_by_someone_else_while_archived_is_left_alone_by_activate(tmp_path):
    ctx, _ledger, chain = _setup(tmp_path)
    assert _run(ctx, "archive")["status"] == "done"
    chain.actants[21].add(EVE)
    chain.actants[21].discard(ALICE)
    chain.calls.clear()
    seats = _seats(chain)
    assert _run(ctx, "activate")["status"] == "done"
    assert _seats(chain) == seats and _acl_calls(chain) == []


# ---- refusals, each with nothing written ------------------------------------------------------------------------

def _snapshot(ledger, chain):
    return (copy.deepcopy(ledger.list_book_registrations()),
            copy.deepcopy(ledger.list_namespace_registrations(include_retired=True)), _seats(chain))


def _nothing_written(ledger, chain, snap):
    return _snapshot(ledger, chain) == snap and _acl_calls(chain) == []


def test_a_no_op_is_refused(tmp_path):
    ctx, ledger, chain = _setup(tmp_path)
    snap = _snapshot(ledger, chain)
    out = _run(ctx, "activate")
    assert out["status"] == "routed" and out["code"] == "no_change" and "already active" in out["reason"]
    assert _nothing_written(ledger, chain, snap)
    assert _run(ctx, "archive", scope="namespace", key="/team/films")["status"] == "done"
    snap = _snapshot(ledger, chain)
    again = _run(ctx, "archive", scope="namespace", key="/team/films")
    assert again["code"] == "no_change" and _nothing_written(ledger, chain, snap)
    assert len(_ns(ledger, "/team/films")["history"]) == 1


@pytest.mark.parametrize("scope,key,requester,code,match", [
    ("book", "bk-films", LISA, "not_authorized", "not an actant"),          # a listener
    ("book", "bk-films", EVE, "not_authorized", "not an actant"),           # a non-member
    ("book", "bk-films", AGENT, "not_authorized", "agent"),                 # an agent, though seated on ch8
    ("book", "bk-films", ALICE, "not_authorized", "not an actant of ch8"),  # an ancestor's actant: not the holder
    ("book", "bk-loose", EVE, "not_authorized", "only the custodian"),      # a book in no namespace
    ("namespace", "/team", BOB, "not_authorized", "not an actant of ch7"),  # a child's actant, not the parent's
    ("namespace", "/team/films", LISA, "not_authorized", "not an actant"),
    ("namespace", "/team/films", AGENT, "not_authorized", "agent"),
])
def test_an_unauthorised_requester_is_refused(tmp_path, scope, key, requester, code, match):
    ctx, ledger, chain = _setup(tmp_path)
    snap = _snapshot(ledger, chain)
    out = _run(ctx, "archive", scope=scope, key=key, requester=requester)
    assert out["status"] == "routed" and out["code"] == code and match in out["reason"], out
    assert _nothing_written(ledger, chain, snap)


def test_without_a_directory_only_the_custodian_may(tmp_path):
    """No deployment names a directory: nobody can be shown to be a person, so an actant is refused (fail-closed,
    as placement) and the custodian still may."""
    ctx, ledger, chain = _setup(tmp_path)
    snap = _snapshot(ledger, chain)
    out = _run(ctx, "archive", requester_directory=None)
    assert out["status"] == "routed" and out["code"] == "not_authorized" and "not a person" in out["reason"]
    assert _nothing_written(ledger, chain, snap)
    assert _run(ctx, "archive", requester=CUST, requester_directory=None)["status"] == "done"


@pytest.mark.parametrize("failing,scope,key", [
    ({8}, "book", "bk-films"),
    ({7}, "namespace", "/team/films"),          # the parent's read fails, though BOB on ch8 would pass
])
def test_a_failed_chain_read_is_refused(tmp_path, failing, scope, key):
    ctx, ledger, chain = _setup(tmp_path)
    chain.fail = failing
    snap = _snapshot(ledger, chain)
    out = _run(ctx, "archive", scope=scope, key=key)
    assert out["status"] == "routed" and out["code"] == "chain_unreadable" and "could not be read" in out["reason"]
    assert _nothing_written(ledger, chain, snap)


def test_a_requester_who_is_not_active_in_the_directory_is_refused(tmp_path):
    ctx, ledger, chain = _setup(tmp_path)
    snap = _snapshot(ledger, chain)
    out = _run(ctx, "archive", requester_directory=_directory({BOB: "revoked"}))
    assert out["status"] == "routed" and out["code"] == "requester_not_active"
    assert _nothing_written(ledger, chain, snap) and chain.calls == []


def test_a_directory_that_cannot_be_read_is_refused(tmp_path):
    ctx, ledger, chain = _setup(tmp_path)

    def boom(_requester):
        raise OSError("directory offline")
    snap = _snapshot(ledger, chain)
    out = _run(ctx, "archive", requester_directory=boom)
    assert out["status"] == "routed" and "identity directory" in out["reason"]
    assert _nothing_written(ledger, chain, snap)


@pytest.mark.parametrize("kw,match", [
    ({"reason": ""}, "reason"),
    ({"reason": "x" * 501}, "500"),
    ({"scope": "project"}, "scope"),
    ({"key": ""}, "book_uuid"),
    ({"path": "/team"}, "not both"),
    ({"scope": "namespace", "key": "/Team"}, "must match"),
    ({"key": "bk-nope"}, "no book bk-nope"),
    ({"scope": "namespace", "key": "/nope"}, "no ACTIVE namespace"),
    ({"configurator": None}, "configurator"),
    ({"configurator": BOB}, "not a key this hand holds"),
])
def test_a_bad_ask_is_refused_before_any_write(tmp_path, kw, match):
    ctx, ledger, chain = _setup(tmp_path)
    snap = _snapshot(ledger, chain)
    out = _run(ctx, "archive", **kw)
    assert out["status"] == "routed" and match in out["reason"], out
    assert _nothing_written(ledger, chain, snap)


def test_a_retired_registration_is_refused(tmp_path):
    ctx, ledger, chain = _setup(tmp_path)
    reg = {k: v for k, v in _book(ledger).items() if k != "ytype_version"}
    ledger.file_book_registration({**reg, "status": "retired"}, signer="cust", committed_at=NOW)
    out = _run(ctx, "archive")
    assert out["status"] == "routed" and out["code"] == "not_found" and "retired" in out["reason"]


# ---- a lost update is refused ------------------------------------------------------------------------------------

def test_a_registration_changed_during_the_act_is_refused_with_nothing_written(tmp_path):
    """Between the first read and the re-read, another act re-files the book (a re-placement): the archive must not
    overwrite it with the stale copy it read."""
    ctx, ledger, chain = _setup(tmp_path)
    real, state = ledger.list_book_registrations, {"n": 0}

    def list_book_registrations(*a, **k):
        state["n"] += 1
        rows = real(*a, **k)
        if state["n"] == 1:
            reg = {k2: v for k2, v in _book_from(rows).items() if k2 != "ytype_version"}
            ledger.file_book_registration({**reg, "role": "repo"}, signer="cust", committed_at=NOW)
        return rows
    ledger.list_book_registrations = list_book_registrations
    out = _run(ctx, "archive")
    assert out["status"] == "routed" and out["code"] == "registration_changed" and "re-run" in out["reason"]
    ledger.list_book_registrations = real
    reg = _book(ledger)
    assert "lifecycle" not in reg and reg["role"] == "repo"                     # the other write kept
    assert _acl_calls(chain) == []


def _book_from(rows, bk="bk-films"):
    return next(r for r in rows if r["book_uuid"] == bk)


# ---- the one write: decided by its read-back ---------------------------------------------------------------------

def test_a_write_that_fails_leaves_the_book_as_it_was(tmp_path):
    ctx, ledger, chain = _setup(tmp_path)
    real = ledger.file_book_registration

    def boom(*a, **k):
        raise ConnectionError("socket closed")
    ledger.file_book_registration = boom
    out = _run(ctx, "archive")
    assert out["status"] == "failed" and "did not land" in out["reason"] and "now reads active" in out["reason"]
    ledger.file_book_registration = real
    assert "lifecycle" not in _book(ledger) and _acl_calls(chain) == []
    assert _run(ctx, "archive")["status"] == "done"                             # and a re-run lands it


def test_a_write_that_lands_and_then_raises_is_done(tmp_path):
    ctx, ledger, chain = _setup(tmp_path)
    real = ledger.file_book_registration

    def land_then_raise(*a, **k):
        real(*a, **k)
        raise ConnectionError("socket lost after the anchor landed")
    ledger.file_book_registration = land_then_raise
    out = _run(ctx, "archive")
    assert out["status"] == "done" and "reads back archived" in out["warning"]
    assert _book(ledger)["lifecycle"] == "archived" and _acl_calls(chain) == []


# ---- the reads: default listings hide archived items, include_archived shows them, a direct read answers ----------

def _read(ctx, kind, **kw):
    return TOOLS[kind](ctx, **C, **kw)


def test_the_listings_hide_archived_items_by_default_and_include_archived_shows_them(tmp_path):
    ctx, ledger, _chain = _setup(tmp_path)
    assert _run(ctx, "archive")["status"] == "done"                                       # bk-films
    assert _run(ctx, "archive", scope="namespace", key="/team/films")["status"] == "done"   # /team/films

    books = _read(ctx, "list_books", scope="all")
    assert {b["book_uuid"] for b in books["books"]} == {"bk-code", "bk-loose"} and books["include_archived"] is False
    every = _read(ctx, "list_books", scope="all", include_archived=True)
    rows = {b["book_uuid"]: b for b in every["books"]}
    assert set(rows) == {"bk-films", "bk-code", "bk-loose"}
    assert rows["bk-films"]["lifecycle"] == "archived" and rows["bk-films"]["status"] == "active"
    assert rows["bk-code"]["lifecycle"] == "active"
    # a namespace question: the archived namespace can still be named; its archived book is hidden by default
    assert _read(ctx, "list_books", namespace="/team/films")["books"] == []
    assert [b["book_uuid"] for b in _read(ctx, "list_books", namespace="/team/films",
                                          include_archived=True)["books"]] == ["bk-films"]

    level = _read(ctx, "list_namespaces", parent_channel=7)
    assert level["namespaces"] == []
    shown = _read(ctx, "list_namespaces", parent_channel=7, include_archived=True)["namespaces"]
    assert [(n["path"], n["lifecycle"]) for n in shown] == [("/team/films", "archived")]
    assert shown[0]["counts"] == {"repos": 0, "volumes": 1, "namespaces": 0}
    top = _read(ctx, "list_namespaces")["namespaces"]
    assert [(n["path"], n["lifecycle"]) for n in top] == [("/team", "active")]
    assert top[0]["counts"] == {"repos": 1, "volumes": 0, "namespaces": 0}               # the archived child left out
    assert _read(ctx, "list_namespaces", include_archived=True)["namespaces"][0]["counts"]["namespaces"] == 1

    team = _read(ctx, "get_namespace", path="/team")
    assert team["children"] == [] and [b["book_uuid"] for b in team["books"]] == ["bk-code"]
    team = _read(ctx, "get_namespace", path="/team", include_archived=True)
    assert [(c["path"], c["lifecycle"]) for c in team["children"]] == [("/team/films", "archived")]


def test_a_direct_read_still_answers_an_archived_namespace_or_book(tmp_path):
    ctx, _ledger, _chain = _setup(tmp_path)
    _run(ctx, "archive")
    _run(ctx, "archive", scope="namespace", key="/team/films")
    ns = _read(ctx, "get_namespace", path="/team/films")
    assert "status" not in ns                                                   # answered, not routed
    assert ns["namespace"]["lifecycle"] == "archived" and ns["namespace"]["status"] == "active"
    assert ns["namespace"]["history"][-1]["status"] == "archived"
    assert _read(ctx, "get_namespace", channel_id=8)["namespace"]["path"] == "/team/films"
    book = _read(ctx, "get_book", book_uuid="bk-films")["book"]
    assert (book["lifecycle"], book["status"], book["channel_id"], book["namespace_channel"]) == \
        ("archived", "active", 21, 8)
    assert book["history"][0]["by"] == BOB
    assert _read(ctx, "get_book", book_uuid="bk-code")["book"]["lifecycle"] == "active"
    missing = _read(ctx, "get_book", book_uuid="bk-nope")
    assert missing["status"] == "routed" and missing["code"] == "not_found"


def test_a_refile_by_another_tool_keeps_the_archived_lifecycle(tmp_path):
    """`_registration_like` (pool / retire paths) rebuilds a registration from its fields: it must carry the
    lifecycle and history, or a later re-file would silently un-archive the book."""
    from custodian_toolbox.tools.governance import _registration_like
    ctx, ledger, _chain = _setup(tmp_path)
    _run(ctx, "archive", requester=CUST, key="bk-loose")
    again = _registration_like(_book(ledger, "bk-loose"), status="active")
    assert again["lifecycle"] == "archived" and again["history"][-1]["by"] == CUST


def test_list_namespace_seats_lists_an_archived_namespace_by_default_with_its_lifecycle(tmp_path):
    """An ACCESS read: an archived namespace's seats still grant access (archiving changed none), so it is always
    listed, marked by its `lifecycle`; there is no `include_archived` to hide it."""
    import inspect
    ctx, _ledger, chain = _setup(tmp_path)
    _run(ctx, "archive", scope="namespace", key="/team/films")
    out = _read(ctx, "list_namespace_seats")
    assert "include_archived" not in out
    assert "include_archived" not in inspect.signature(TOOLS["list_namespace_seats"]).parameters
    rows = {n["path"]: n for n in out["namespaces"]}
    assert [(p, r["lifecycle"]) for p, r in sorted(rows.items())] == [("/team", "active"), ("/team/films", "archived")]
    assert rows["/team/films"]["actants"] == sorted([BOB, AGENT]) and rows["/team/films"]["listeners"] == [LISA]
    assert _acl_calls(chain) == []
