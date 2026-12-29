"""C1 (organization build plan O10): `archive_project` / `activate_project` on a chain double.

DECISION (the operator, 2026-12-07): an archived project's ACL stays as it is. Archive and activate change ONLY the
manifest's status and add one history entry (when, by whom, why, which request); they change no seat. The chain
double below records EVERY call made on it, so "no seat change" is asserted as "no book channel was read or written" and
as an unchanged actant/listener snapshot. The gates still refuse before the one write, and a lost update is still
refused."""
from __future__ import annotations

import copy

import pytest

import custodian_toolbox.registry  # noqa: F401
from custodian_toolbox import ToolContext
from custodian_toolbox.registry import TOOLS

from test_namespace_placement import NamespaceBook  # noqa: E402

DEPLOYMENT = {"deployment_name": "t", "genesis": "0xgen", "directory_databook": {"uuid": "dir", "channel": 9}}

CUST, OWNER, BOB, READER, EVE = "5Cust", "5Owner", "5Bob", "5Reader", "5Eve"
HAND2, CONF = "5Hand2", "5Conf"       # a second key this hand holds (sudo), and ch22's configurator key
NS_CH, NS_PATH, PID = 7, "/team", "team-films"
ACL_CALLS = ("add_actant", "remove_actant", "add_listener", "remove_listener")


class Key:
    def __init__(self, address):
        self.ss58_address = address


SIGNER, SUDO, CONF_KEY = Key(CUST), Key(HAND2), Key(CONF)


class Chain:
    """Each channel's actant (write) and listener (read) sets. EVERY method call lands in `calls` (name, args), so
    a test can assert the archive/activate never touched the chain, and any ACL change it did make is visible."""

    def __init__(self, seats):
        self.actants = {ch: set(s["actants"]) for ch, s in seats.items()}
        self.listeners = {ch: set(s["listeners"]) for ch, s in seats.items()}
        self.calls: list = []

    def _rec(self, name, *args):
        self.calls.append((name, *args))

    def channel_actants(self, ch):
        self._rec("channel_actants", ch)
        return sorted(self.actants[ch])

    def channel_listeners(self, ch):
        self._rec("channel_listeners", ch)
        return sorted(self.listeners[ch])

    def channel_configurator_of(self, ch):
        self._rec("channel_configurator_of", ch)
        return CUST

    def channel_for_book(self, book_uuid):
        self._rec("channel_for_book", book_uuid)
        return None

    def genesis_hash(self):
        self._rec("genesis_hash")
        return "0xgen"

    def add_actant(self, ch, a, *, signer):
        self._rec("add_actant", ch, a)
        self.actants[ch].add(a)

    def remove_actant(self, ch, a, *, signer):
        self._rec("remove_actant", ch, a)
        self.actants[ch].discard(a)

    def add_listener(self, ch, a, *, signer):
        self._rec("add_listener", ch, a)
        self.listeners[ch].add(a)

    def remove_listener(self, ch, a, *, signer):
        self._rec("remove_listener", ch, a)
        self.listeners[ch].discard(a)


class Ledger:
    channel_id = 1

    def __init__(self, projects):
        self.projects = list(projects)

    def list_projects(self):
        return list(self.projects)

    def list_namespace_registrations(self, *_, **__):
        return [{"path": NS_PATH, "channel_id": NS_CH, "book_uuid": "bk-ns", "status": "active"}]

    def list_temporary_seats(self, _ch, **_):
        return []


class Stack:
    def __init__(self, ledger, chain):
        self.inventory, self.mnembook, self.calls, self.ns_books = ledger, chain, [], {}

    def open_book(self, book_uuid, channel):
        return self.ns_books.setdefault(book_uuid, NamespaceBook(book_uuid, channel, self.calls))


class _Live:
    def __init__(self, raw):
        self.raw = raw


# Bob writes on both books and listens only on 21 (on 22 he is an actant-only writer, as `provision_book` seats
# writers); the owner writes and listens on both (as `grant_write` seats them); the reader only listens. Three
# DIFFERENT hand keys sit as actants: the custodian signer (21), the sudo key (22) and ch22's configurator (22).
SEATS = {21: {"actants": [CUST, OWNER, BOB], "listeners": [OWNER, BOB, READER]},
         22: {"actants": [HAND2, CONF, OWNER, BOB], "listeners": [OWNER, READER]},
         NS_CH: {"actants": [CUST], "listeners": []}}   # an older namespace, where the custodian stands


def _setup(*, project=None, manifest=True):
    from physical.app_registry import build_manifest
    chain = Chain(copy.deepcopy(SEATS))
    ledger = Ledger([project or {"project_id": PID, "status": "active", "owner": OWNER, "namespace_channel": NS_CH}])
    stack = Stack(ledger, chain)
    nsbook = stack.open_book("bk-ns", NS_CH)
    if manifest:
        nsbook.records[f"/manifests/{PID}.yobj"] = build_manifest(
            PID, "Films", namespace=NS_PATH, namespace_channel=NS_CH, owner=OWNER, origin_request="req-1",
            books=[{"channel_id": 21, "book_uuid": "bk-code", "role": "repo"},
                   {"channel_id": 22, "book_uuid": "bk-data", "role": "volume", "mount": "/team/films"}])
    ctx = ToolContext(stack=_Live(stack), signer=SIGNER, sudo_signer=SUDO, signers={CONF: CONF_KEY})
    return ctx, stack, chain, nsbook


def _run(ctx, kind, **kw):
    args = dict(requester=OWNER, configurator=CUST, project_id=PID, reason="the season is over",
                request_uuid=f"req-{kind}", committed_at="2026-12-06T10:00:00Z")
    args.update(kw)
    return TOOLS[kind](ctx, **args)


def _manifest(nsbook):
    return nsbook.records[f"/manifests/{PID}.yobj"]


def _seats(chain):
    return {ch: (sorted(chain.actants[ch]), sorted(chain.listeners[ch])) for ch in chain.actants}


def _acl_calls(chain):
    return [c for c in chain.calls if c[0] in ACL_CALLS]


def _calls(chain):
    """Every call but the one question the act may ask: who may write in the namespace's own book."""
    return [c for c in chain.calls if c != ("channel_actants", NS_CH)]


# ---- the round trip: status and history only, no seat ------------------------------------------------------

def test_archive_and_activate_change_only_the_status_and_history_and_leave_every_seat_as_it_is():
    ctx, _stack, chain, nsbook = _setup()
    seats_before = _seats(chain)
    books_before = copy.deepcopy(_manifest(nsbook)["books"])

    out = _run(ctx, "archive_project")
    assert out["status"] == "done", out
    assert (out["from"], out["to"], out["project_id"], out["namespace_channel"]) == \
        ("active", "archived", PID, NS_CH)
    assert out["anchor"] and out["manifest"] and out["committed_at"] == "2026-12-06T10:00:00Z"
    m = _manifest(nsbook)
    assert m["status"] == "archived"
    assert m["history"] == [{"status": "archived", "at": "2026-12-06T10:00:00Z", "by": OWNER,
                             "reason": "the season is over", "request": "req-archive_project"}]
    assert out["history_entry"] == m["history"][-1]
    # ZERO seat changes: every writer is still a writer, every reader a reader, nobody added, nothing removed
    assert _seats(chain) == seats_before
    assert _acl_calls(chain) == []
    assert _calls(chain) == []                       # no book's seats were read: they play no part in the act
    assert nsbook.anchors == 1

    back = _run(ctx, "activate_project", reason="new season")
    assert back["status"] == "done", back
    assert (back["from"], back["to"]) == ("archived", "active")
    m = _manifest(nsbook)
    assert m["status"] == "active" and [h["status"] for h in m["history"]] == ["archived", "active"]
    assert m["history"][-1]["reason"] == "new season" and nsbook.anchors == 2
    assert _seats(chain) == seats_before and _calls(chain) == []
    # nothing was deleted: the manifest keeps every field it had
    assert m["books"] == books_before and m["owner"] == OWNER


def test_the_history_entry_carries_no_seat_fields():
    ctx, _stack, _chain, nsbook = _setup()
    _run(ctx, "archive_project")
    _run(ctx, "activate_project")
    for entry in _manifest(nsbook)["history"]:
        assert set(entry) <= {"status", "at", "by", "reason", "request"}, entry


def test_a_seat_changed_by_someone_else_while_archived_is_left_alone_by_activate():
    ctx, _stack, chain, _nsbook = _setup()
    assert _run(ctx, "archive_project")["status"] == "done"
    chain.actants[21].add(EVE)                    # a writer seated while archived: not refused, not removed
    chain.actants[21].discard(BOB)                # a writer revoked while archived: not put back
    chain.listeners[22].add(EVE)
    chain.calls.clear()
    seats = _seats(chain)
    assert _run(ctx, "activate_project")["status"] == "done"
    assert _seats(chain) == seats and _calls(chain) == []


@pytest.mark.parametrize("who", [CUST, HAND2, OWNER])
def test_the_custodian_may_file_with_any_hand_key_and_so_may_the_owner(who):
    ctx, _stack, chain, nsbook = _setup()
    assert _run(ctx, "archive_project", requester=who)["status"] == "done"
    assert _manifest(nsbook)["history"][-1]["by"] == who and _calls(chain) == []


# ---- gates: refused with nothing written -------------------------------------------------------------------

def _nothing_written(chain, nsbook, seats, records, anchors=0):
    return _seats(chain) == seats and _calls(chain) == [] and nsbook.anchors == anchors and nsbook.records == records


@pytest.mark.parametrize("kw,match", [
    ({"requester": EVE}, "neither the owner"),
    ({"reason": ""}, "reason"),
    ({"reason": "x" * 501}, "500"),
    ({"project_id": "nope"}, "no project"),
    ({"project_id": ""}, "project_id"),
    ({"configurator": None}, "configurator"),
    ({"requester": EVE, "configurator": EVE}, "not a key this hand holds"),     # L1: never trusted from the ask
    ({"configurator": CONF + "x"}, "not a key this hand holds"),
])
def test_a_bad_ask_is_refused_before_any_write(kw, match):
    ctx, _stack, chain, nsbook = _setup()
    seats, records = _seats(chain), copy.deepcopy(nsbook.records)
    out = _run(ctx, "archive_project", **kw)
    assert out["status"] == "routed" and match in out["reason"], out
    assert _nothing_written(chain, nsbook, seats, records)


def test_an_unauthorised_requester_is_refused_for_activate_too():
    ctx, _stack, chain, nsbook = _setup()
    _run(ctx, "archive_project")
    seats, records = _seats(chain), copy.deepcopy(nsbook.records)
    out = _run(ctx, "activate_project", requester=EVE)
    assert out["status"] == "routed" and out["code"] == "not_authorized"
    assert _nothing_written(chain, nsbook, seats, records, anchors=1)


def test_a_no_op_is_refused_activate_on_an_active_project():
    ctx, _stack, chain, nsbook = _setup()
    seats, records = _seats(chain), copy.deepcopy(nsbook.records)
    out = _run(ctx, "activate_project")
    assert out["status"] == "routed" and out["code"] == "no_change" and "already active" in out["reason"]
    assert _nothing_written(chain, nsbook, seats, records)


def test_archiving_twice_is_refused_the_second_time():
    ctx, _stack, chain, nsbook = _setup()
    _run(ctx, "archive_project")
    out = _run(ctx, "archive_project")
    assert out["code"] == "no_change" and _calls(chain) == [] and nsbook.anchors == 1
    assert len(_manifest(nsbook)["history"]) == 1


def test_a_project_outside_a_namespace_or_without_a_manifest_is_refused():
    ctx, _stack, chain, nsbook = _setup(project={"project_id": PID, "status": "active", "owner": OWNER})
    assert "no namespace" in _run(ctx, "archive_project")["reason"]
    assert _calls(chain) == [] and nsbook.anchors == 0 and "status" not in _manifest(nsbook)
    ctx, _stack, chain, nsbook = _setup(manifest=False)
    out = _run(ctx, "archive_project")
    assert out["status"] == "routed" and "no manifest" in out["reason"] and not chain.calls and nsbook.anchors == 0


def test_a_requester_who_is_not_active_is_refused_with_nothing_written():
    ctx, _stack, chain, nsbook = _setup()
    seats, records = _seats(chain), copy.deepcopy(nsbook.records)
    out = _run(ctx, "archive_project", deployment=DEPLOYMENT, directory_status=_standing({OWNER: "suspended"}))
    assert out["status"] == "routed" and out["code"] == "requester_not_active"
    assert _nothing_written(chain, nsbook, seats, records)


def test_a_directory_that_cannot_be_read_refuses_with_nothing_written():
    ctx, _stack, chain, nsbook = _setup()
    seats, records = _seats(chain), copy.deepcopy(nsbook.records)

    def boom(**_):
        raise OSError("directory offline")
    out = _run(ctx, "archive_project", deployment=DEPLOYMENT, directory_status=boom)
    assert out["status"] == "routed" and "identity directory" in out["reason"]
    assert _nothing_written(chain, nsbook, seats, records)


def test_a_genesis_that_cannot_be_read_routes_with_nothing_written():
    ctx, _stack, chain, nsbook = _setup()

    def no_genesis():
        raise ConnectionError("rpc down")
    chain.genesis_hash = no_genesis
    seats, records = _seats(chain), copy.deepcopy(nsbook.records)
    out = _run(ctx, "archive_project", deployment={k: v for k, v in DEPLOYMENT.items() if k != "genesis"},
               directory_status=_standing({}))
    assert out["status"] == "routed" and _nothing_written(chain, nsbook, seats, records)


def _standing(table):
    seen = []

    def read(*, stack, address, deployment, genesis):
        seen.append((address, genesis))
        return table.get(address, "active")
    read.seen = seen
    return read


def test_an_active_requester_passes_the_directory_and_directory_checked_is_reported():
    ctx, _stack, chain, nsbook = _setup()
    read = _standing({})
    out = _run(ctx, "archive_project", deployment=DEPLOYMENT, directory_status=read)
    assert out["status"] == "done" and out["directory_checked"] is True
    assert read.seen == [(OWNER, "0xgen")] and _calls(chain) == []
    assert _run(ctx, "activate_project")["directory_checked"] is False        # no deployment: nothing consulted


def test_a_hand_key_requester_is_never_looked_up_in_the_directory():
    """BY DESIGN: a key this hand holds is the custodian's own, not a person in the directory. Even when the
    directory says that key is retired (an old device), the custodian may archive and activate."""
    ctx, _stack, chain, _nsbook = _setup()
    read = _standing({HAND2: "retired"})
    out = _run(ctx, "archive_project", requester=HAND2, deployment=DEPLOYMENT, directory_status=read)
    assert out["status"] == "done" and read.seen == []
    assert out["directory_checked"] is False and _calls(chain) == []             # nothing was looked up


def test_a_hand_key_requester_with_a_deployment_that_names_no_genesis_never_reads_the_chain_for_it():
    ctx, _stack, chain, _nsbook = _setup()
    out = _run(ctx, "archive_project", requester=CUST,
               deployment={k: v for k, v in DEPLOYMENT.items() if k != "genesis"}, directory_status=_standing({}))
    assert out["status"] == "done" and _calls(chain) == []


# ---- L2: a manifest that changes during the act is never overwritten --------------------------------------------

def _race_the_reread(nsbook):
    """After the first read of the namespace's manifests, a `create_book` adds a book before the re-read."""
    real, state = nsbook.list_records, {"n": 0}

    def list_records(folder, **kw):
        state["n"] += 1
        rows = real(folder, **kw)
        if state["n"] == 1:
            m = _manifest(nsbook)
            m["books"] = m["books"] + [{"channel_id": 30, "book_uuid": "bk-new", "role": "volume"}]
        return rows
    nsbook.list_records = list_records


def test_a_manifest_changed_during_the_act_is_refused_with_nothing_written():
    ctx, _stack, chain, nsbook = _setup()
    _race_the_reread(nsbook)
    out = _run(ctx, "archive_project")
    assert out["status"] == "routed" and out["code"] == "manifest_changed" and "re-run" in out["reason"]
    assert _calls(chain) == [] and nsbook.anchors == 0
    m = _manifest(nsbook)
    assert "status" not in m and [b["channel_id"] for b in m["books"]] == [21, 22, 30]   # the other write kept


# ---- the one write: decided by its read-back ---------------------------------------------------------------

def test_a_manifest_write_failure_leaves_the_project_as_it_was_and_the_chain_untouched():
    ctx, _stack, chain, nsbook = _setup()
    nsbook.fail = True
    out = _run(ctx, "archive_project")
    assert out["status"] == "failed" and "did not land" in out["reason"] and "now reads active" in out["reason"]
    assert "status" not in _manifest(nsbook) and nsbook.anchors == 0 and _calls(chain) == []
    nsbook.fail = False
    assert _run(ctx, "archive_project")["status"] == "done"                  # and a re-run lands it
    assert _manifest(nsbook)["status"] == "archived"


def test_a_manifest_write_that_lands_and_then_raises_is_done():
    ctx, _stack, chain, nsbook = _setup()
    real_anchor = nsbook.anchor

    def anchor_then_lose_socket(**kw):
        real_anchor(**kw)
        raise ConnectionError("socket lost after the anchor landed")
    nsbook.anchor = anchor_then_lose_socket
    out = _run(ctx, "archive_project")
    assert out["status"] == "done" and "reads back archived" in out["warning"]
    assert _manifest(nsbook)["status"] == "archived" and _calls(chain) == []


def test_the_write_read_back_must_find_this_acts_entry_not_any_archived_one():
    """The write raised and did NOT land; meanwhile another act archived the manifest with its own entry. The
    read-back sees `archived` but not THIS entry, so this act did not land."""
    ctx, _stack, chain, nsbook = _setup()

    def someone_else_wrote(yobj, path, **kw):
        nsbook.records[path] = {**yobj, "history": [{**yobj["history"][-1], "request": "req-other"}]}
        raise ConnectionError("the write failed")
    nsbook.file_record = someone_else_wrote
    out = _run(ctx, "archive_project")
    assert out["status"] == "failed" and _calls(chain) == []
    assert "now reads archived" in out["reason"] and "another act changed it" in out["reason"]


def test_a_write_and_read_back_that_both_fail_says_to_read_the_manifest():
    ctx, _stack, chain, nsbook = _setup()
    real_list = nsbook.list_records
    state = {"broken": False}

    def write_fails(yobj, path, **kw):
        state["broken"] = True
        raise ConnectionError("the write failed")

    def list_records(folder, **kw):
        if state["broken"]:
            raise ConnectionError("the book cannot be read")
        return real_list(folder, **kw)
    nsbook.file_record, nsbook.list_records = write_fails, list_records
    out = _run(ctx, "archive_project")
    assert out["status"] == "failed" and "could not be read back" in out["reason"]
    assert out["history_entry"]["status"] == "archived" and _calls(chain) == []
