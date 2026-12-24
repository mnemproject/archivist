"""O17 K1 (amended 2026-12-08): `request_keys` — a seated address ASKS for a book's key; the hand reads the chain now.

Doubles: a chain with seats, a namespace tree and seals (as `test_seat_keys`); a directory (`FakePeople` for the
identity directory's `resolve`, plus machine / agent records built by hand over real prefix-42 addresses); a
recording deliverer. Namespace tree:

    ROOT (ch 100) ── DEPT (ch 101, SEALED) ── TEAM (ch 102) ── book on ch 7
    ROOT (ch 100) ── OPEN (ch 103) ── book on ch 8, book on ch 9 (a second book, same namespace)
"""
import hashlib

import pytest
from content import directory_machine as dm
from custodian_toolbox import ToolContext
from custodian_toolbox.registry import dispatch
from custodian_toolbox.tools import seat_keys

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def addr(n: int) -> str:
    body = bytes([42]) + hashlib.sha256(f"rk-{n}".encode()).digest()
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    v, out = int.from_bytes(raw, "big"), ""
    while v:
        v, r = divmod(v, 58)
        out = _B58[r] + out
    return out


CUST = addr(0)
ASHA, ASHA_ROOT, LAPTOP, PHONE, BOT, GONE, STRANGER, OLD = (addr(i) for i in (1, 2, 3, 4, 5, 6, 7, 8))
ROOT, DEPT, TEAM, OPEN = 100, 101, 102, 103
SEALED_BOOK, OPEN_BOOK, OPEN_BOOK2 = "bk-sealed", "bk-open", "bk-open2"
DEP = {"genesis": "0x" + "ab" * 32, "deployment_name": "berlin", "directory_databook": {"uuid": "DIR", "channel": 31}}


class Chain:
    def __init__(self):
        self.books = {SEALED_BOOK: 7, OPEN_BOOK: 8, OPEN_BOOK2: 9}
        self.parents = {7: TEAM, TEAM: DEPT, DEPT: ROOT, 8: OPEN, 9: OPEN, OPEN: ROOT}
        self.sealed = {DEPT}
        self.actants: dict = {7: [CUST], 8: [CUST], 9: [CUST], ROOT: [], DEPT: [], TEAM: [], OPEN: []}
        self.listeners: dict = {}

    def channel_for_book(self, bk):
        return self.books.get(bk)

    def channel_actants(self, ch):
        return list(self.actants.get(ch, []))

    def channel_listeners(self, ch):
        return list(self.listeners.get(ch, []))

    def namespace_ancestors(self, ch):
        out, cur = [], self.parents.get(ch)
        while cur is not None:
            out.append(cur)
            cur = self.parents.get(cur)
        return out

    def is_sealed(self, ch):
        return ch in self.sealed


class Ring:
    def key_for(self, bk):
        return b"k" * 32

    def book_uuids(self):
        return [SEALED_BOOK, OPEN_BOOK, OPEN_BOOK2]


def reg(book, channel, ns):
    return {"book_uuid": book, "channel_id": channel, "namespace_channel": ns, "role": "volume", "status": "active"}


class Ledger:
    channel_id = 1

    def list_book_registrations(self):
        return [reg(SEALED_BOOK, 7, TEAM), reg(OPEN_BOOK, 8, OPEN), reg(OPEN_BOOK2, 9, OPEN)]

    def list_namespace_registrations(self):
        return [{"path": "/berlin/open", "channel_id": OPEN}, {"path": "/berlin/team", "channel_id": TEAM}]


class Stack:
    def __init__(self, chain):
        self.mnembook, self.keyring, self.inventory = chain, Ring(), Ledger()

    def escrow_home_book(self):
        return None


class Signer:
    ss58_address = CUST


class Deliverer:
    def __init__(self, defer=(), granted=()):
        self.defer, self.granted, self.calls = set(defer), set(granted), []

    def try_deliver(self, bk, a):
        self.calls.append((bk, a))
        if a in self.defer:
            return False
        self.granted.add((bk, a))
        return True

    def has_grant(self, bk, a):
        return (bk, a) in self.granted


class FakePeople:
    """The identity directory's `resolve`: `{address: (address_status, person_status)}`."""

    def __init__(self, rows):
        self.rows = rows

    def resolve(self, address):
        for a, (st, person) in self.rows.items():
            if dm.same_address(a, address):
                return {"address": a, "handle": "h-" + a[:4], "status": st, "identity": {"status": person}}
        return None


def machine(person, name, addresses, status="active"):
    return {"ytype": dm.MACHINE_YTYPE, "person": person, "machine": name, "status": status,
            "addresses": [{"address": a, "status": s} for a, s in addresses]}


def agent(person, mach, address, status="active", reports_to=None):
    return {"ytype": dm.AGENT_IDENTITY_YTYPE, "person": person, "responsible": person, "machine": mach,
            "address": address, "status": status, "reports_to": reports_to}


class World:
    def __init__(self):
        self.chain = Chain()
        self.stack = Stack(self.chain)
        self.people = FakePeople({ASHA_ROOT: ("active", "active"), OLD: ("rotated", "active"),
                                  GONE: ("active", "revoked")})
        self.records = [machine(ASHA_ROOT, "laptop", [(LAPTOP, "active")]),
                        machine(ASHA_ROOT, "phone", [(PHONE, "active")]),
                        agent(ASHA_ROOT, "laptop", BOT)]
        self.deliverer = Deliverer()

    def run(self, requester, *, scope="book", book=OPEN_BOOK, path=None, deliverer="default", **kw):
        d = self.deliverer if deliverer == "default" else deliverer
        params = {"requester": requester, "scope": scope, "deployment": DEP, **kw}
        params["book_uuid" if scope == "book" else "path"] = book if scope == "book" else path
        if d is not None:
            params["deliver"], params["has_grant"] = d.try_deliver, d.has_grant
        return dispatch("request_keys", ToolContext(stack=self.stack, signer=Signer()), params)


@pytest.fixture
def w(monkeypatch):
    world = World()
    monkeypatch.setattr(seat_keys, "_open_directory", lambda ctx, dep, requester: (world.people, world.records))
    return world


def only(out):
    return out["books"][0]


# ---- the happy paths ---------------------------------------------------------------------------------------------

def test_a_person_seated_now_gets_the_key(w):
    w.chain.actants[8].append(ASHA_ROOT)
    out = w.run(ASHA_ROOT)
    assert out["status"] == "delivered" and only(out)["outcome"] == "delivered"
    assert w.deliverer.calls == [(OPEN_BOOK, ASHA_ROOT)]


def test_a_listener_seat_is_enough(w):
    w.chain.listeners[8] = [ASHA_ROOT]
    assert w.run(ASHA_ROOT)["status"] == "delivered"


def test_a_machine_address_with_its_own_seat(w):
    w.chain.actants[8].append(LAPTOP)
    out = w.run(LAPTOP)
    assert out["status"] == "delivered" and w.deliverer.calls == [(OPEN_BOOK, LAPTOP)]


def test_two_machines_each_asking_each_get_their_own_sealed_delivery(w):
    w.chain.actants[8] += [LAPTOP, PHONE]
    assert w.run(LAPTOP)["status"] == "delivered"
    assert w.run(PHONE)["status"] == "delivered"
    assert w.deliverer.calls == [(OPEN_BOOK, LAPTOP), (OPEN_BOOK, PHONE)]


def test_a_machine_without_its_own_seat_gets_nothing_from_its_siblings_seat(w):
    w.chain.actants[8].append(LAPTOP)
    out = w.run(PHONE)
    assert out["status"] == "refused" and "holds no seat" in only(out)["reason"] and w.deliverer.calls == []


def test_asking_twice_delivers_once(w):
    w.chain.actants[8].append(ASHA_ROOT)
    w.run(ASHA_ROOT)
    out = w.run(ASHA_ROOT)
    assert out["status"] == "delivered" and only(out)["outcome"] == "already"
    assert w.deliverer.calls == [(OPEN_BOOK, ASHA_ROOT)]


def test_a_namespace_request_covers_every_content_book_the_address_is_seated_on(w):
    w.chain.actants[8].append(ASHA_ROOT)        # seated on one of the namespace's two books only
    out = w.run(ASHA_ROOT, scope="namespace", path="/berlin/open")
    by = {r["book_uuid"]: r["outcome"] for r in out["books"]}
    assert by == {OPEN_BOOK: "delivered"} and out["status"] == "delivered"
    assert w.deliverer.calls == [(OPEN_BOOK, ASHA_ROOT)]


def test_a_namespace_the_ledger_does_not_list_is_refused(w):
    out = w.run(ASHA_ROOT, scope="namespace", path="/berlin/nowhere")
    assert out["status"] == "refused" and "not a namespace" in out["reason"]


# ---- the refusals ------------------------------------------------------------------------------------------------

def test_refused_after_the_seat_is_removed(w):
    w.chain.actants[8].append(ASHA_ROOT)
    w.chain.actants[8].remove(ASHA_ROOT)               # the seat goes before the request is read
    out = w.run(ASHA_ROOT)
    assert out["status"] == "refused" and "seat removed before the request" in only(out)["reason"]
    assert w.deliverer.calls == []


def test_a_delivered_key_is_never_taken_back_when_the_seat_goes(w):
    w.chain.actants[8].append(ASHA_ROOT)
    w.run(ASHA_ROOT)
    w.chain.actants[8].remove(ASHA_ROOT)
    assert (OPEN_BOOK, ASHA_ROOT) in w.deliverer.granted        # nothing here removes a grant: there is no such call
    assert not hasattr(w.deliverer, "revoke")


def test_refused_for_a_revoked_person(w):
    w.chain.actants[8].append(GONE)
    out = w.run(GONE)
    assert out["status"] == "refused" and "revoked" in out["reason"] and w.deliverer.calls == []


def test_refused_for_a_rotated_address(w):
    w.chain.actants[8].append(OLD)
    out = w.run(OLD)
    assert out["status"] == "refused" and "rotated" in out["reason"] and w.deliverer.calls == []


def test_refused_for_an_address_the_directory_does_not_list(w):
    w.chain.actants[8].append(STRANGER)
    out = w.run(STRANGER)
    assert out["status"] == "refused" and "not an address of any identity" in out["reason"]


def test_refused_for_a_retired_machine(w):
    w.records = [machine(ASHA_ROOT, "laptop", [(LAPTOP, "retired")], status="retired")]
    w.chain.actants[8].append(LAPTOP)
    out = w.run(LAPTOP)
    assert out["status"] == "refused" and "retired" in out["reason"]


def test_refused_for_a_machine_of_a_revoked_person(w):
    w.people.rows[ASHA_ROOT] = ("active", "revoked")
    w.chain.actants[8].append(LAPTOP)
    assert w.run(LAPTOP)["status"] == "refused"


def test_a_book_sealed_against_a_governor_above_the_seal_is_withheld(w):
    w.chain.actants[ROOT].append(ASHA_ROOT)            # a governor above the sealed DEPT
    w.chain.actants[7].append(ASHA_ROOT)               # that seated itself on the book directly
    out = w.run(ASHA_ROOT, book=SEALED_BOOK)
    assert out["status"] == "refused" and "sealed namespace" in only(out)["reason"] and w.deliverer.calls == []


def test_the_seal_does_not_withhold_an_address_seated_on_the_seal_itself(w):
    w.chain.actants[ROOT].append(ASHA_ROOT)
    w.chain.actants[DEPT].append(ASHA_ROOT)
    w.chain.actants[7].append(ASHA_ROOT)
    assert w.run(ASHA_ROOT, book=SEALED_BOOK)["status"] == "delivered"


def test_an_agent_seated_on_a_book_gets_the_key_when_never_a_namespace_actant(w):
    w.chain.actants[8].append(BOT)
    out = w.run(BOT)
    assert out["status"] == "delivered" and w.deliverer.calls == [(OPEN_BOOK, BOT)]


def test_an_agent_seated_as_a_namespace_actant_is_refused(w):
    w.chain.actants[8].append(BOT)
    w.chain.actants[OPEN].append(BOT)                  # Q2: an agent is never an actant of a namespace channel
    out = w.run(BOT)
    assert out["status"] == "refused" and "agent" in only(out)["reason"] and w.deliverer.calls == []


def test_an_agent_on_a_retired_machine_is_refused(w):
    w.records = [machine(ASHA_ROOT, "laptop", [(LAPTOP, "retired")], status="retired"), agent(ASHA_ROOT, "laptop", BOT)]
    w.chain.actants[8].append(BOT)
    out = w.run(BOT)
    assert out["status"] == "refused" and "reporting chain" in out["reason"]


def test_not_a_content_book_is_refused(w):
    w.chain.actants[8].append(ASHA_ROOT)
    out = w.run(ASHA_ROOT, book="some-request-book")
    assert out["status"] == "refused" and only(out)["reason"] == seat_keys.NOT_CONTENT


# ---- fail closed --------------------------------------------------------------------------------------------------

def test_no_directory_named_routes_and_delivers_nothing(w):
    w.chain.actants[8].append(ASHA_ROOT)
    out = dispatch("request_keys", ToolContext(stack=w.stack, signer=Signer()),
                   {"requester": ASHA_ROOT, "book_uuid": OPEN_BOOK, "deliver": w.deliverer.try_deliver})
    assert out["status"] == "routed" and w.deliverer.calls == []


def test_an_unreadable_directory_routes(w, monkeypatch):
    def boom(*a):
        raise ConnectionError("down")
    monkeypatch.setattr(seat_keys, "_open_directory", boom)
    w.chain.actants[8].append(ASHA_ROOT)
    out = w.run(ASHA_ROOT)
    assert out["status"] == "routed" and w.deliverer.calls == []


def test_a_deferred_delivery_is_routed_to_the_custodian(w):
    w.chain.actants[8].append(ASHA_ROOT)
    w.deliverer.defer.add(ASHA_ROOT)
    out = w.run(ASHA_ROOT)
    assert out["status"] == "routed" and only(out)["outcome"] == "deferred"


def test_no_deliverer_wired_defers(w):
    w.chain.actants[8].append(ASHA_ROOT)
    out = w.run(ASHA_ROOT, deliverer=None)
    assert out["status"] == "routed" and only(out)["outcome"] == "deferred"


def test_a_chain_read_that_fails_routes(w):
    w.chain.actants[8].append(ASHA_ROOT)
    w.chain.namespace_ancestors = None                # the seal walk cannot be made: fail closed
    out = w.run(ASHA_ROOT)
    assert out["status"] == "routed" and w.deliverer.calls == []


def test_dry_run_delivers_nothing(w):
    w.chain.actants[8].append(ASHA_ROOT)
    out = w.run(ASHA_ROOT, dry_run=True)
    assert out["status"] == "planned" and w.deliverer.calls == []


# ---- review findings ----------------------------------------------------------------------------------------------

def test_a_machine_address_revoked_in_the_directory_is_refused_though_its_record_is_active(w):
    w.people.rows[LAPTOP] = ("revoked", "active")
    w.chain.actants[8].append(LAPTOP)
    out = w.run(LAPTOP)
    assert out["status"] == "refused" and "revoked" in out["reason"] and w.deliverer.calls == []


def test_an_agent_address_revoked_in_the_directory_is_refused(w):
    w.people.rows[BOT] = ("revoked", "active")
    w.chain.actants[8].append(BOT)
    assert w.run(BOT)["status"] == "refused"


def test_a_namespace_request_never_names_a_book_the_address_has_no_seat_on(w):
    w.chain.actants[8].append(ASHA_ROOT)
    out = w.run(ASHA_ROOT, scope="namespace", path="/berlin/open")
    assert [r["book_uuid"] for r in out["books"]] == [OPEN_BOOK] and OPEN_BOOK2 not in str(out)


def test_a_namespace_with_no_seated_book_is_refused_without_listing_any(w):
    out = w.run(ASHA_ROOT, scope="namespace", path="/berlin/open")
    assert out["status"] == "refused" and out["books"] == [] and OPEN_BOOK not in str(out)


def test_a_partial_namespace_answer_is_routed_not_closed(w):
    w.chain.actants[8] += [ASHA_ROOT]
    w.chain.actants[9] += [ASHA_ROOT]
    w.chain.parents[99] = OPEN
    orig = w.chain.channel_actants

    def flaky(ch):
        if ch == 9:
            raise ConnectionError("x")
        return orig(ch)
    w.chain.channel_actants = flaky
    out = w.run(ASHA_ROOT, scope="namespace", path="/berlin/open")
    # book 9's seat list cannot be read: book 8 is delivered alone, and the request stays open and says so
    assert out["status"] == "routed" and out["unread"] == 1 and [r["book_uuid"] for r in out["books"]] == [OPEN_BOOK]


def test_a_failed_book_beside_a_delivered_one_routes_the_leaf(w):
    w.chain.actants[8].append(ASHA_ROOT)
    w.chain.actants[9].append(ASHA_ROOT)
    w.deliverer.defer = set()
    real = w.deliverer.try_deliver

    def one_boom(bk, a):
        if bk == OPEN_BOOK2:
            raise RuntimeError("store down")
        return real(bk, a)
    w.deliverer.try_deliver = one_boom
    out = w.run(ASHA_ROOT, scope="namespace", path="/berlin/open")
    by = {r["book_uuid"]: r["outcome"] for r in out["books"]}
    assert by == {OPEN_BOOK: "delivered", OPEN_BOOK2: "failed"} and out["status"] == "routed"
