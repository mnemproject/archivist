"""O17 R2 (K1): `deliver_seated_keys` — a seated address gets the book key; none below a seal for a governor
above it (K2).

Doubles: a chain with seats, a namespace tree and seals; a keyring; a recording `deliver` seam and a
`has_grant` read. Namespace tree used throughout:

    ROOT (ch 100) ── DEPT (ch 101, SEALED) ── TEAM (ch 102) ── book on ch 7
    ROOT (ch 100) ── OPEN (ch 103) ── book on ch 8
"""
import pytest

from custodian_toolbox import ToolContext
from custodian_toolbox.registry import dispatch

ROOT, DEPT, TEAM, OPEN = 100, 101, 102, 103
SEALED_BOOK, OPEN_BOOK, UNKEYED = "bk-sealed", "bk-open", "bk-unkeyed"
CUSTODIAN = "5Custodian"


class Chain:
    def __init__(self):
        self.books = {SEALED_BOOK: 7, OPEN_BOOK: 8, UNKEYED: 9}
        self.parents = {7: TEAM, TEAM: DEPT, DEPT: ROOT, 8: OPEN, OPEN: ROOT}
        self.sealed = {DEPT}
        self.actants: dict = {7: [CUSTODIAN], 8: [CUSTODIAN], ROOT: [], DEPT: [], TEAM: [], OPEN: []}
        self.listeners: dict = {}
        self.fail_seal_read = False
        self.reads = 0

    def channel_for_book(self, bk):
        return self.books.get(bk)

    def channel_actants(self, ch):
        self.reads += 1
        return list(self.actants.get(ch, []))

    def channel_listeners(self, ch):
        self.reads += 1
        return list(self.listeners.get(ch, []))

    def namespace_ancestors(self, ch):
        out, cur = [], self.parents.get(ch)
        while cur is not None:
            out.append(cur)
            cur = self.parents.get(cur)
        return out

    def is_sealed(self, ch):
        if self.fail_seal_read:
            raise ConnectionError("socket dropped")
        return ch in self.sealed


class Ring:
    def __init__(self, books):
        self.books = set(books)

    def book_uuids(self):
        return sorted(self.books)

    def key_for(self, bk):
        if bk not in self.books:
            raise KeyError(bk)
        return b"k" * 32


def reg(book, channel, ns, role="volume", status="active"):
    return {"book_uuid": book, "channel_id": channel, "namespace_channel": ns, "role": role, "status": status}


class Ledger:
    """The ch1 ledger's book registrations, as `reads._ledger` hands them over (the stack's own inventory)."""
    channel_id = 1

    def __init__(self, regs):
        self.regs = list(regs)

    def list_book_registrations(self):
        return list(self.regs)


class Stack:
    def __init__(self, chain, ring, home=None):
        self.mnembook, self.keyring, self.home = chain, ring, home
        self.inventory = Ledger([reg(SEALED_BOOK, 7, TEAM), reg(OPEN_BOOK, 8, OPEN, role="repo"),
                                 reg(UNKEYED, 9, OPEN)])

    def escrow_home_book(self):
        if isinstance(self.home, Exception):
            raise self.home
        return self.home


class Signer:
    ss58_address = CUSTODIAN


class Deliverer:
    """Records deliveries; `defer` → False, `boom` → raises. `granted` answers has_grant; `unknown` → None."""

    def __init__(self, granted=(), defer=(), boom=(), unknown=()):
        self.granted, self.defer, self.boom, self.unknown = set(granted), set(defer), set(boom), set(unknown)
        self.calls: list = []

    def try_deliver(self, bk, addr):
        self.calls.append((bk, addr))
        if addr in self.boom:
            raise RuntimeError("store unreachable")
        if addr in self.defer:
            return False
        self.granted.add((bk, addr))
        return True

    def has_grant(self, bk, addr):
        if addr in self.unknown:
            return None
        return (bk, addr) in self.granted


def world():
    chain = Chain()
    return chain, Stack(chain, Ring({SEALED_BOOK, OPEN_BOOK}))


def run(stack, deliverer=None, **kw):
    ctx = ToolContext(stack=stack, signer=Signer())
    params = dict(kw)
    if deliverer is not None:
        params["deliver"] = deliverer.try_deliver
    return dispatch("deliver_seated_keys", ctx, params)


def row(out, bk):
    return next(r for r in out["books"] if r["book_uuid"] == bk)


def test_a_newly_seated_listener_gets_the_key():
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    d = Deliverer()
    out = run(stack, d, books=[OPEN_BOOK])
    assert out["status"] == "done"
    r = row(out, OPEN_BOOK)
    assert r["channel_id"] == 8 and r["delivered"] == ["5Reader"] and d.calls == [(OPEN_BOOK, "5Reader")]
    assert r["already"] == [CUSTODIAN]                       # the hand holds the keyring: never delivered to


def test_an_already_granted_address_is_skipped():
    chain, stack = world()
    chain.listeners[8] = ["5Reader", "5New"]
    d = Deliverer(granted={(OPEN_BOOK, "5Reader")})
    r = row(run(stack, d, books=[OPEN_BOOK]), OPEN_BOOK)
    assert "5Reader" in r["already"] and r["delivered"] == ["5New"] and d.calls == [(OPEN_BOOK, "5New")]
    # a second pass delivers nothing
    d.calls.clear()
    r = row(run(stack, d, books=[OPEN_BOOK]), OPEN_BOOK)
    assert r["delivered"] == [] and d.calls == [] and set(r["already"]) == {CUSTODIAN, "5Reader", "5New"}


def test_a_deferred_delivery_is_reported():
    chain, stack = world()
    chain.actants[8] = [CUSTODIAN, "5NoPrincipal"]
    r = row(run(stack, Deliverer(defer={"5NoPrincipal"}), books=[OPEN_BOOK]), OPEN_BOOK)
    assert r["deferred"] == ["5NoPrincipal"] and r["delivered"] == []


def test_an_address_whose_grant_cannot_be_read_is_unknown_and_not_delivered():
    chain, stack = world()
    chain.listeners[8] = ["5Hazy"]
    d = Deliverer(unknown={"5Hazy"})
    r = row(run(stack, d, books=[OPEN_BOOK]), OPEN_BOOK)
    assert r["unknown"] == ["5Hazy"] and d.calls == []


def test_without_any_grant_read_every_seated_address_is_unknown():
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    calls = []
    out = run(stack, books=[OPEN_BOOK], deliver=lambda bk, a: calls.append((bk, a)) or True)
    assert row(out, OPEN_BOOK)["unknown"] == ["5Reader"] and calls == []


def test_a_governor_above_a_seal_with_no_seat_on_it_is_withheld():
    chain, stack = world()
    chain.actants[ROOT] = ["5Gov"]
    chain.actants[7] = [CUSTODIAN, "5Gov"]                  # seated itself below the seal (advisory on chain)
    chain.listeners[7] = ["5Member"]
    d = Deliverer()
    r = row(run(stack, d, books=[SEALED_BOOK]), SEALED_BOOK)
    assert r["withheld_below_seal"] == [{"address": "5Gov", "seal": DEPT}]
    assert r["delivered"] == ["5Member"] and (SEALED_BOOK, "5Gov") not in d.calls


@pytest.mark.parametrize("seat", ["actant", "listener"])
def test_a_governor_that_is_seated_on_the_sealed_namespace_gets_it(seat):
    chain, stack = world()
    chain.actants[ROOT] = ["5Gov"]
    (chain.actants if seat == "actant" else chain.listeners).setdefault(DEPT, []).append("5Gov")
    chain.actants[7] = [CUSTODIAN, "5Gov"]
    r = row(run(stack, Deliverer(), books=[SEALED_BOOK]), SEALED_BOOK)
    assert r["delivered"] == ["5Gov"] and r["withheld_below_seal"] == []


def test_an_actant_of_a_namespace_below_the_seal_is_not_withheld():
    chain, stack = world()
    chain.actants[TEAM] = ["5Lead"]
    chain.actants[7] = [CUSTODIAN, "5Lead"]
    r = row(run(stack, Deliverer(), books=[SEALED_BOOK]), SEALED_BOOK)
    assert r["delivered"] == ["5Lead"]


def test_a_failed_seal_read_makes_the_book_unreadable_with_nothing_delivered():
    chain, stack = world()
    chain.listeners[7] = ["5Member"]
    chain.listeners[8] = ["5Reader"]
    chain.fail_seal_read = True
    d = Deliverer()
    out = run(stack, d, books=[SEALED_BOOK, OPEN_BOOK])
    sealed = row(out, SEALED_BOOK)
    assert "socket dropped" in sealed["unreadable"] and sealed["delivered"] == []
    assert all(bk != SEALED_BOOK for bk, _a in d.calls)
    # every book reads a seal (the shared ROOT), so nothing was readable: routed, nothing delivered at all
    assert out["status"] == "routed" and d.calls == []


def test_a_book_the_keyring_does_not_hold_is_unreadable():
    chain, stack = world()
    chain.listeners[9] = ["5Reader"]
    out = run(stack, Deliverer(), books=[UNKEYED])
    assert out["status"] == "routed" and "no content key" in row(out, UNKEYED)["unreadable"]


def test_dry_run_delivers_nothing():
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    d = Deliverer()
    out = run(stack, d, books=[OPEN_BOOK], dry_run=True)
    assert out["status"] == "planned" and row(out, OPEN_BOOK)["delivered"] == ["5Reader"] and d.calls == []


def test_every_keyring_book_by_default_and_the_books_filter():
    chain, stack = world()
    chain.listeners[7] = ["5Member"]
    chain.listeners[8] = ["5Reader"]
    d = Deliverer()
    out = run(stack, d)
    assert [r["book_uuid"] for r in out["books"]] == sorted([SEALED_BOOK, OPEN_BOOK])
    assert set(d.calls) == {(SEALED_BOOK, "5Member"), (OPEN_BOOK, "5Reader")}
    d2 = Deliverer()
    out = run(stack, d2, books=[OPEN_BOOK])
    assert [r["book_uuid"] for r in out["books"]] == [OPEN_BOOK] and d2.calls == [(OPEN_BOOK, "5Reader")]


def test_limit_pages_through_the_keyring():
    chain, stack = world()
    first = run(stack, Deliverer(), limit=1)
    assert [r["book_uuid"] for r in first["books"]] == [OPEN_BOOK] and first["next_after"] == OPEN_BOOK
    second = run(stack, Deliverer(), limit=1, after=first["next_after"])
    assert [r["book_uuid"] for r in second["books"]] == [SEALED_BOOK] and "next_after" not in second


def test_a_book_named_in_deployment_as_the_escrow_home_is_skipped():
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    d = Deliverer()
    out = run(stack, d, deployment={"custodian_principal_book": OPEN_BOOK})
    assert "escrow home" in row(out, OPEN_BOOK)["skipped"] and (OPEN_BOOK, "5Reader") not in d.calls


# ---- review round 1 --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("registration", [
    None,                                                    # a request / principal book: no registration at all
    reg("bk-other", 50, None),                               # registered but placed in no namespace
    reg("bk-other", 50, OPEN, role="request"),               # a role that is not repo / volume
    reg("bk-other", 50, OPEN, status="retired"),             # a retired registration (status: active|retired|pooled)
    reg("bk-other", 50, 0),                                  # namespace_channel 0: the unset sentinel
])
@pytest.mark.parametrize("explicit", [False, True])
def test_only_a_content_book_gets_keys(registration, explicit):
    """Every keyring book used to be eligible: request books (the stack seats requesters as actants there),
    principal books, the directory, ledgers. Only an active, namespaced repo/volume registration counts."""
    chain, stack = world()
    chain.books["bk-other"] = 50
    chain.actants[50] = [CUSTODIAN, "5Requester"]
    stack.keyring.books.add("bk-other")
    if registration is not None:
        stack.inventory.regs.append(registration)
    d = Deliverer()
    out = run(stack, d, **({"books": ["bk-other"]} if explicit else {}))
    assert ("bk-other", "5Requester") not in d.calls
    if explicit:
        assert row(out, "bk-other")["skipped"] == "not a content book"
    else:                                                    # a keyring run neither pages nor reports it
        assert "bk-other" not in [r["book_uuid"] for r in out["books"]] and out["not_content"] == 1


# ---- follow-ups (review of #1236) ------------------------------------------------------------------------------

def test_an_archived_book_still_gets_keys():
    """O10: archiving changes no ACL. `lifecycle` (R3) is the book's archive state; it is not read here."""
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    stack.inventory.regs[1]["lifecycle"] = "archived"
    d = Deliverer()
    out = run(stack, d, books=[OPEN_BOOK])
    assert row(out, OPEN_BOOK)["delivered"] == ["5Reader"] and d.calls == [(OPEN_BOOK, "5Reader")]


def test_a_ledger_whose_registrations_cannot_be_listed_routes_the_call():
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]

    def broken():
        raise ConnectionError("store unreachable")

    stack.inventory.list_book_registrations = broken
    d = Deliverer()
    out = run(stack, d)
    assert out["status"] == "routed" and "store unreachable" in out["reason"] and d.calls == []


@pytest.mark.parametrize("bad", ["ch-eight", 8.5, True])
def test_a_registration_channel_that_cannot_be_parsed_makes_the_book_unreadable(bad):
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    stack.inventory.regs[1]["channel_id"] = bad
    d = Deliverer()
    r = row(run(stack, d, books=[OPEN_BOOK, SEALED_BOOK]), OPEN_BOOK)
    assert "not a channel" in r["unreadable"] and (OPEN_BOOK, "5Reader") not in d.calls


def test_a_keyring_run_pages_over_content_books_only():
    """Request, principal, directory and ledger books used to fill a page with `skipped` rows."""
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    for i in range(5):                                       # sort before both content books
        stack.keyring.books.add(f"bk-a-request-{i}")
    first = run(stack, Deliverer(), limit=1)
    assert [r["book_uuid"] for r in first["books"]] == [OPEN_BOOK] and first["next_after"] == OPEN_BOOK
    assert first["not_content"] == 5 and row(first, OPEN_BOOK)["delivered"] == ["5Reader"]
    second = run(stack, Deliverer(), limit=1, after=first["next_after"])
    assert [r["book_uuid"] for r in second["books"]] == [SEALED_BOOK] and "next_after" not in second


def test_a_ledger_that_cannot_be_read_routes_the_call():
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    stack.inventory = None
    d = Deliverer()
    out = run(stack, d)
    assert out["status"] == "routed" and "ledger" in out["reason"] and d.calls == []


def test_a_ledger_channel_that_disagrees_with_the_chain_makes_the_book_unreadable():
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    stack.inventory.regs[1]["channel_id"] = 88
    d = Deliverer()
    r = row(run(stack, d, books=[OPEN_BOOK, SEALED_BOOK]), OPEN_BOOK)
    assert "channel 88" in r["unreadable"] and d.calls == []


def test_the_escrow_home_is_resolved_from_the_stack_without_deployment():
    chain, stack = world()
    chain.books["bk-home"] = 50
    chain.actants[50] = [CUSTODIAN, "5Seated"]
    stack.keyring.books.add("bk-home")
    stack.inventory.regs.append(reg("bk-home", 50, OPEN))   # even were it registered as content
    stack.home = "bk-home"
    d = Deliverer()
    out = run(stack, d)
    assert "escrow home" in row(out, "bk-home")["skipped"] and ("bk-home", "5Seated") not in d.calls


@pytest.mark.parametrize("broken", ["raises", "no_read"])
def test_an_escrow_home_that_cannot_be_resolved_refuses_the_whole_call(broken, monkeypatch):
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    if broken == "raises":
        stack.home = ConnectionError("socket dropped")
    else:
        monkeypatch.delattr(Stack, "escrow_home_book")
    d = Deliverer()
    out = run(stack, d)
    assert out["status"] == "routed" and "escrow home" in out["reason"] and out["books"] == [] and d.calls == []


def test_a_chain_client_without_namespace_ancestors_makes_the_book_unreadable():
    """No walk must not read as "no ancestors": that handed a governor above a seal the key."""
    chain, stack = world()
    chain.actants[ROOT] = ["5Gov"]
    chain.actants[7] = [CUSTODIAN, "5Gov"]

    class NoWalk:
        def __init__(self, c):
            self.c = c

        def __getattr__(self, n):
            if n == "namespace_ancestors":
                raise AttributeError(n)
            return getattr(self.c, n)

    stack.mnembook = NoWalk(chain)
    d = Deliverer()
    out = run(stack, d, books=[SEALED_BOOK])
    assert "namespace_ancestors" in row(out, SEALED_BOOK)["unreadable"] and d.calls == []
    assert out["status"] == "routed"


def test_an_explicit_books_list_pages_with_after():
    """`after` used to be ignored for an explicit list: a paging loop re-read the first page forever."""
    chain, stack = world()
    d = Deliverer()
    first = run(stack, d, books=[SEALED_BOOK, OPEN_BOOK], limit=1)
    assert [r["book_uuid"] for r in first["books"]] == [OPEN_BOOK] and first["next_after"] == OPEN_BOOK
    second = run(stack, d, books=[SEALED_BOOK, OPEN_BOOK], limit=1, after=first["next_after"])
    assert [r["book_uuid"] for r in second["books"]] == [SEALED_BOOK] and "next_after" not in second


def test_one_delivery_raising_does_not_stop_the_others():
    chain, stack = world()
    chain.listeners[8] = ["5A", "5Boom", "5C"]
    d = Deliverer(boom={"5Boom"})
    out = run(stack, d, books=[OPEN_BOOK])
    r = row(out, OPEN_BOOK)
    assert r["delivered"] == ["5A", "5C"] and r["failed"][0]["address"] == "5Boom"
    assert "store unreachable" in r["failed"][0]["error"] and out["status"] == "done"


def test_reads_all_happen_before_any_delivery():
    chain, stack = world()
    chain.listeners[7] = ["5Member"]
    chain.listeners[8] = ["5Reader"]
    seen = []

    class Watching(Deliverer):
        def try_deliver(self, bk, addr):
            seen.append(chain.reads)
            return super().try_deliver(bk, addr)

    run(stack, Watching())
    assert len(seen) == 2 and seen[0] == seen[1] == chain.reads   # no chain read after the first delivery


def test_the_tool_never_removes_a_seat():
    chain, stack = world()
    chain.listeners[8] = ["5Reader"]
    before = (dict(chain.actants), dict(chain.listeners))
    run(stack, Deliverer(), books=[OPEN_BOOK])
    assert (chain.actants, chain.listeners) == before
