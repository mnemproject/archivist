"""No standing rule hands out the request book or the custodian's own principal book (docs/design/
request-books-post-quantum.md). The first key opens every operator's requests; the second opens every escrowed key."""
import pytest
from _binding_fakes import BOUND_TO_REQUESTER
from autoapprover.execute import ExecStatus, Executor
from autoapprover.live import StackBookGranter
from autoapprover.state import InMemoryStateBook
from physical.requests import build_request
from test_delivery import ALICE, CA, CUSTODIAN, _Deliverer, _Granter, _Submitter


class _RequestBook:
    def __init__(self, book_uuid, channel_id):
        self.book_uuid, self.channel_id = book_uuid, channel_id


class _Chain:
    def __init__(self, home=9, broken=False):
        self.home, self.broken = home, broken

    def principal_channel_of(self, address):
        if self.broken:
            raise ConnectionError("no node")
        return self.home if address == CUSTODIAN else None


class _Stack:
    def __init__(self, chain, escrow=True):
        self.mnembook, self.granted = chain, []
        self.escrow = type("E", (), {"custodian": CUSTODIAN})() if escrow else None

    def grant_on_book(self, cid, addr, **_kw):
        self.granted.append((cid, addr))
        return type("G", (), {"block_hash": "0xg"})()


def _ask(granter, target, kind="grant_read", request_book=_RequestBook("bk-req", 4)):
    deliverer = _Deliverer(ok=True)
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=granter,
                  state=InMemoryStateBook(), configurator_addr=CUSTODIAN, deliverer=deliverer,
                  request_book=request_book)
    return ex.execute(build_request(kind, target, ALICE, created_at=CA), at=CA), deliverer


def _live(books, **chain):
    stack = _Stack(_Chain(**chain))
    granter = StackBookGranter(stack, None, CUSTODIAN)
    granter._created.update(books)
    return granter, stack


@pytest.mark.parametrize("kind", ["grant_read", "grant_write"])
def test_the_request_book_is_routed_by_name(kind):
    granter = _Granter()
    cid, request_book = granter.create_book(CUSTODIAN)
    r, deliverer = _ask(granter, request_book, kind, _RequestBook(request_book, cid))
    assert r.status is ExecStatus.ROUTE and "request book" in r.reason and deliverer.calls == []


@pytest.mark.parametrize("book, says", [("another-spelling", "request book"), ("home", "every escrowed key")])
def test_the_request_book_and_the_home_book_are_routed_by_channel(book, says):
    granter, stack = _live({"another-spelling": 4, "home": 9})
    r, deliverer = _ask(granter, book)
    assert r.status is ExecStatus.ROUTE and says in r.reason
    assert stack.granted == [] and deliverer.calls == []


def test_a_home_book_that_cannot_be_read_routes():
    granter, stack = _live({"plain": 12}, broken=True)
    r, deliverer = _ask(granter, "plain")
    assert r.status is ExecStatus.ROUTE and "could not check" in r.reason
    assert stack.granted == [] and deliverer.calls == []


def test_the_request_book_is_routed_by_name_even_when_its_recorded_channel_is_stale():
    granter, stack = _live({"bk-req": 12})
    r, deliverer = _ask(granter, "bk-req")
    assert r.status is ExecStatus.ROUTE and "is the request book" in r.reason
    assert stack.granted == [] and deliverer.calls == []


@pytest.mark.parametrize("home", [9, None])
def test_any_other_book_is_still_granted(home):
    granter, stack = _live({"plain": 12}, home=home)
    r, deliverer = _ask(granter, "plain")
    assert r.status is ExecStatus.DELIVERED
    assert stack.granted == [(12, ALICE)] and deliverer.calls == [("plain", ALICE)]


@pytest.mark.parametrize("escrow", [None, False])
def test_with_escrow_off_the_custodians_own_book_is_still_routed_and_others_granted(escrow):
    """Keys escrowed before it was turned off are still on chain, so its key still opens them."""
    granter, stack = _live({"home": 9, "plain": 12})
    stack.escrow = escrow
    r, deliverer = _ask(granter, "home")
    assert r.status is ExecStatus.ROUTE and stack.granted == [] and deliverer.calls == []
    assert _ask(granter, "plain")[0].status is ExecStatus.DELIVERED


def test_an_escrow_custodian_other_than_this_one_is_protected_too():
    granter, stack = _live({"theirs": 30, "ours": 9})
    stack.mnembook.principal_channel_of = {CUSTODIAN: 9, "5Other": 30}.get
    stack.escrow.custodian = "5Other"
    for book in ("theirs", "ours"):
        assert _ask(granter, book)[0].status is ExecStatus.ROUTE
    assert stack.granted == []


def test_a_channel_lookup_that_fails_once_never_lets_the_home_book_through():
    """The first look (is it ours?) and the grant answered, and the check between them hit a dropped socket."""
    granter, stack = _live({"home": 9})
    real, looks = granter._channel_for, []

    def flaky(ref):
        looks.append(ref)
        if len(looks) == 1:
            raise KeyError(ref)
        return real(ref)

    granter._channel_for = flaky
    r, deliverer = _ask(granter, "home")
    assert r.status is ExecStatus.ROUTE and "could not check" in r.reason
    assert stack.granted == [] and deliverer.calls == []


def test_the_seat_lands_on_the_channel_that_was_checked():
    granter, stack = _live({"plain": 12})
    real, looks = granter._channel_for, []

    def moves(ref):                                    # a second look at the same book would answer with the home
        if isinstance(ref, str):
            looks.append(ref)
            return 12 if len(looks) == 1 else 9
        return real(ref)

    granter._channel_for = moves
    r, _ = _ask(granter, "plain")
    assert r.status is ExecStatus.DELIVERED and stack.granted == [(12, ALICE)]


def test_an_approver_given_no_request_book_grants_nothing_existing():
    granter, stack = _live({"plain": 12})
    r, deliverer = _ask(granter, "plain", request_book=None)
    assert r.status is ExecStatus.ROUTE and "no request book is configured" in r.reason
    assert stack.granted == [] and deliverer.calls == []


def test_a_request_book_the_granter_does_not_know_is_routed_to_a_person():
    r, deliverer = _ask(_Granter(), "bk-req")
    assert r.status is ExecStatus.ROUTE and deliverer.calls == []


class _Tree(_Chain):
    """A chain with namespaces: /system (2) above the custodian's ledger (9) and request book (4), /directory (3) above
    the directory book (30), /team (5) above an ordinary book (12)."""
    UP = {9: [2], 4: [2], 30: [3], 12: [5]}
    down = False
    written = ()                                          # channels whose book was ever written to

    def channel_custodian_metadata(self, ch):
        return "k:root" if ch in self.written else None

    channel_commit_head = channel_custodian_metadata

    def supports_namespaces(self):
        return True

    def is_namespace(self, ch):
        return ch in (2, 3, 5, 6, 7)

    def namespace_ancestors(self, ch, limit=8):
        if self.down:
            raise ConnectionError("no node")
        return self.UP.get(ch, [])


class _Ledger:
    """The custodian's ledger: which channel is which namespace."""
    PATHS = {2: "/system", 3: "/directory", 5: "/team", 6: "/team/a", 7: "/team/b"}
    down = False

    def list_namespace_registrations(self, include_retired=False):
        assert include_retired
        if self.down:
            raise ConnectionError("no store")
        return [{"path": p, "channel_id": c} for c, p in self.PATHS.items()]

    def list_book_registrations(self):
        return []


def _tree(books, env=None, ledger=None):
    stack = _Stack(_Tree())
    stack.register_encryption_key = lambda *_a, **_k: "custody"
    granter = StackBookGranter(stack, None, CUSTODIAN, custody_inventory=ledger or _Ledger())
    granter._created.update(books)
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=granter, placement_env=env or {},
                  state=InMemoryStateBook(), configurator_addr=CUSTODIAN, deliverer=_Deliverer(ok=True),
                  request_book=_RequestBook("bk-req", 4))
    return ex, stack


@pytest.mark.parametrize("kind", ["grant_read", "grant_write"])
def test_a_namespace_above_the_custodians_books_is_routed(kind):
    """An actant of /system governs the seats of the ledger and the request book below it."""
    ex, stack = _tree({"system": 2, "team": 5})
    r = ex.execute(build_request(kind, "system", ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "namespace above" in r.reason and stack.granted == []
    assert ex.execute(build_request(kind, "team", ALICE, created_at=CA), at=CA).status is ExecStatus.DELIVERED


@pytest.mark.parametrize("below", [4, 9])
def test_a_namespace_above_either_one_alone_is_routed(below):
    ex, stack = _tree({"ns": 7})
    stack.mnembook.UP = {below: [6, 7]}
    r = ex.execute(build_request("grant_write", "ns", ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and f"channel {below}" in r.reason and stack.granted == []


def test_the_namespace_above_the_directory_is_routed_when_the_deployment_names_it(monkeypatch):
    import json
    monkeypatch.setattr(Executor, "_seat_supervision", lambda self, *a: None)
    env = {"AUTOAPPROVER_SEAT_DEPLOYMENT": json.dumps({"directory_databook": {"uuid": "bk-dir", "channel": 30}})}
    ex, stack = _tree({"dir-ns": 3}, env)
    r = ex.execute(build_request("grant_write", "dir-ns", ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "channel 30" in r.reason and stack.granted == []


@pytest.mark.parametrize("path, status", [("/directory", ExecStatus.ROUTE), ("/directory/people", ExecStatus.ROUTE),
                                          ("/system", ExecStatus.ROUTE), ("/directoryx", ExecStatus.DELIVERED)])
def test_a_founding_namespace_is_routed_by_name_with_nothing_below_it(path, status):
    """A migrated chain: people's books are at the root, and no directory is named here."""
    ledger = _Ledger()
    ledger.PATHS = {7: path}
    ex, stack = _tree({"ns": 7}, ledger=ledger)
    stack.mnembook.UP = {}
    assert ex.execute(build_request("grant_write", "ns", ALICE, created_at=CA), at=CA).status is status


@pytest.mark.parametrize("kind", ["grant_read", "grant_write"])
def test_a_namespaces_own_book_that_ever_held_an_index_page_is_routed(monkeypatch, kind):
    """The page can name what is in sealed namespaces below, and a standing rule would hand out the book's key."""
    from custodian_toolbox.tools import kilai_index
    ex, stack = _tree({"team": 5, "book": 12})
    monkeypatch.setattr(kilai_index, "index_page_ever_filed", lambda stack, bk, ch: "it once held an index page")
    r = ex.execute(build_request(kind, "team", ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "a person decides" in r.reason and stack.granted == []
    assert ex.execute(build_request(kind, "book", ALICE, created_at=CA), at=CA).status is ExecStatus.DELIVERED


def test_a_namespaces_own_book_whose_history_cannot_be_read_is_routed():
    ex, stack = _tree({"team": 5})
    stack.mnembook.written = (5,)                         # written to, and this double has no store to read it from
    r = ex.execute(build_request("grant_read", "team", ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "could not be read" in r.reason and stack.granted == []


@pytest.mark.parametrize("how", ["unreadable", "does not name it", "none"])
def test_a_namespace_the_ledger_cannot_name_is_routed_and_an_ordinary_book_is_not_asked_about(how):
    ledger = _Ledger()
    ledger.down, ledger.PATHS = how == "unreadable", {}
    ex, stack = _tree({"ns": 7, "book": 12}, ledger=ledger)
    if how == "none":
        ex._granter._custody_inventory = None
    r = ex.execute(build_request("grant_read", "ns", ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "could not check" in r.reason and stack.granted == []
    assert how != "none" or "LookupError" in r.reason
    assert ex.execute(build_request("grant_read", "book", ALICE, created_at=CA), at=CA).status is ExecStatus.DELIVERED


def test_the_directory_can_be_named_for_this_check_alone(tmp_path):
    """arann's Approve: the directory file only, and nothing else of `placement_env`. The book itself takes no writer."""
    f = tmp_path / "directory.json"
    ex, stack = _tree({"dir-ns": 3, "bk-dir": 30})
    ex._directory_env = {"AUTOAPPROVER_SEAT_DIRECTORY_FILE": str(f)}
    f.write_text('{"uuid": "bk-dir", "channel": 30}')
    for target in ("dir-ns", "bk-dir"):
        r = ex.execute(build_request("grant_write", target, ALICE, created_at=CA), at=CA)
        assert r.status is ExecStatus.ROUTE and stack.granted == []
    assert ex.execute(build_request("grant_read", "bk-dir", ALICE, created_at=CA), at=CA).status is ExecStatus.DELIVERED
    f.write_text("not json")                                                            # there, but unreadable: route
    r = ex.execute(build_request("grant_read", "dir-ns", ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "cannot consult" in r.reason


def test_a_namespace_tree_that_cannot_be_read_routes():
    ex, stack = _tree({"team": 5})
    stack.mnembook.down = True
    r = ex.execute(build_request("grant_read", "team", ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "could not check" in r.reason and stack.granted == []


def test_the_home_the_escrow_moved_to_is_routed():
    """PQ4: the successor takes no second writer, or it refuses every new key."""
    ex, stack = _tree({"succ": 40, "team": 5})
    stack.pinned_escrow_home = lambda: "succ-uuid"
    stack.mnembook.channel_for_book = lambda b: 40 if b == "succ-uuid" else None
    r = ex.execute(build_request("grant_write", "succ", ALICE, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and stack.granted == []
    assert ex.execute(build_request("grant_write", "team", ALICE, created_at=CA), at=CA).status is ExecStatus.DELIVERED
