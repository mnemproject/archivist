"""`request_keys` for a NAMESPACE'S OWN book (docs/design/namespace-own-book-keys.md): an address seated on the
namespace's own channel gets its key, under every check a content book has.

The world of `test_request_keys` (ROOT ── DEPT, sealed ── TEAM; ROOT ── OPEN), with each namespace's own book added."""
import pytest
from custodian_toolbox import ToolContext
from custodian_toolbox.registry import dispatch
from custodian_toolbox.tools import kilai_index, seat_keys

from test_request_keys import (ASHA_ROOT, BOT, agent, DEP, DEPT, GONE, LAPTOP, OLD, OPEN, OPEN_BOOK, OPEN_BOOK2, PHONE,
                               ROOT, STRANGER, TEAM, Signer, machine, only, reg, w)  # noqa: F401 — `w` is the fixture

OWN = {ROOT: "bk-ns-root", DEPT: "bk-ns-dept", TEAM: "bk-ns-team", OPEN: "bk-ns-open"}
PATHS = {ROOT: "/berlin", DEPT: "/berlin/dept", TEAM: "/berlin/dept/team", OPEN: "/berlin/open"}


class OwnLedger:
    channel_id = 1

    def __init__(self, content):
        self.books = list(content) + [
            {**reg(bk, ch, {DEPT: ROOT, TEAM: DEPT, OPEN: ROOT}.get(ch)), "role": "namespace"} for ch, bk in OWN.items()]
        self.spaces = [{"path": PATHS[ch], "channel_id": ch, "book_uuid": bk, "status": "active"}
                       for ch, bk in OWN.items()]

    def list_book_registrations(self):
        return list(self.books)

    def list_namespace_registrations(self):
        return list(self.spaces)


@pytest.fixture
def ns(w, monkeypatch):  # noqa: F811
    w.chain.books.update({bk: ch for ch, bk in OWN.items()})
    w.chain.marked = set(OWN)
    w.chain.is_namespace = lambda ch: ch in w.chain.marked
    w.ledger = w.stack.inventory = OwnLedger(w.stack.inventory.list_book_registrations())
    w.pages = {}                                          # {book: why its key is a person's to give}
    monkeypatch.setattr(kilai_index, "index_page_ever_filed", lambda stack, bk, ch: w.pages.get(bk))
    return w


def refusal(out):
    assert out["status"] == "refused", out
    return out.get("code") or only(out)["code"]


def ask(ns, who, ch=OPEN, **kw):
    return ns.run(who, book=OWN[ch], **kw)


# ---- delivered ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("seats", ["actants", "listeners"])
def test_a_seat_on_the_namespaces_own_channel_gets_its_own_books_key(ns, seats):
    getattr(ns.chain, seats).setdefault(OPEN, []).append(ASHA_ROOT)
    out = ask(ns, ASHA_ROOT)
    assert out["status"] == "delivered" and ns.deliverer.calls == [(OWN[OPEN], ASHA_ROOT)]


def test_a_top_level_namespaces_own_book_which_is_placed_in_no_namespace(ns):
    ns.chain.listeners[ROOT] = [ASHA_ROOT]
    assert ask(ns, ASHA_ROOT, ROOT)["status"] == "delivered"


def test_a_machine_gets_it_with_its_own_seat_and_not_with_its_siblings(ns):
    ns.chain.listeners[OPEN] = [LAPTOP]
    assert ask(ns, LAPTOP)["status"] == "delivered"
    assert refusal(ask(ns, PHONE)) == "no_seat" and ns.deliverer.calls == [(OWN[OPEN], LAPTOP)]


def test_an_agent_that_only_listens_gets_it(ns):
    ns.chain.listeners[OPEN] = [BOT]
    assert ask(ns, BOT)["status"] == "delivered"


def test_asking_twice_delivers_once(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ask(ns, ASHA_ROOT)
    out = ask(ns, ASHA_ROOT)
    assert out["status"] == "delivered" and only(out)["outcome"] == "already" and len(ns.deliverer.calls) == 1


def test_a_dry_run_delivers_nothing(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    assert ask(ns, ASHA_ROOT, dry_run=True)["status"] == "planned" and ns.deliverer.calls == []


# ---- who is refused ---------------------------------------------------------------------------------------------------

def test_governing_from_above_is_not_a_seat(ns):
    ns.chain.actants[ROOT].append(ASHA_ROOT)
    out = ask(ns, ASHA_ROOT)
    assert refusal(out) == "no_seat" and out["final"] is True and ns.deliverer.calls == []


def test_a_seat_on_a_book_inside_the_namespace_is_not_a_seat_on_the_namespace(ns):
    ns.chain.actants[8].append(ASHA_ROOT)
    assert refusal(ask(ns, ASHA_ROOT)) == "no_seat" and ns.deliverer.calls == []


def test_a_seat_removed_between_two_deliveries_of_one_request_gets_only_the_first(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.actants[8].append(ASHA_ROOT)
    after_the_first(ns, lambda: ns.chain.actants[8].remove(ASHA_ROOT))
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert outcomes(out) == {OWN[OPEN]: "delivered", OPEN_BOOK: "refused"} and len(ns.deliverer.calls) == 1


def test_a_seat_removed_after_the_key_takes_nothing_back(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ask(ns, ASHA_ROOT)
    ns.chain.listeners[OPEN] = []
    assert refusal(ask(ns, ASHA_ROOT)) == "no_seat" and (OWN[OPEN], ASHA_ROOT) in ns.deliverer.granted


@pytest.mark.parametrize("who, code", [(OLD, "identity_revoked"), (GONE, "identity_revoked"),
                                       (STRANGER, "identity_unlisted")])
def test_a_rotated_address_a_revoked_person_and_a_stranger_get_nothing(ns, who, code):
    ns.chain.actants[OPEN].append(who)
    assert refusal(ask(ns, who)) == code and ns.deliverer.calls == []


@pytest.mark.parametrize("row, code", [(("pending", "active"), "identity_pending"),
                                       (("active", "suspended"), "identity_suspended")])
def test_an_identity_that_is_not_active_gets_nothing(ns, row, code):
    ns.people.rows[ASHA_ROOT] = row
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    assert refusal(ask(ns, ASHA_ROOT)) == code and ns.deliverer.calls == []


def test_a_retired_machine_gets_nothing(ns):
    ns.records = [machine(ASHA_ROOT, "laptop", [(LAPTOP, "retired")], status="retired")]
    ns.chain.listeners[OPEN] = [LAPTOP]
    assert refusal(ask(ns, LAPTOP)) == "machine_retired" and ns.deliverer.calls == []


@pytest.mark.parametrize("ch", [OPEN, ROOT])
def test_an_agent_that_is_an_actant_of_this_namespace_or_one_above_is_refused(ns, ch):
    ns.chain.listeners[OPEN] = [BOT]
    ns.chain.actants[ch].append(BOT)
    out = ask(ns, BOT)
    assert refusal(out) == "agent_namespace_actant" and out["final"] is True and ns.deliverer.calls == []


# ---- seals ------------------------------------------------------------------------------------------------------------

def test_a_sealed_namespaces_own_book_is_closed_to_who_only_governs_above(ns):
    ns.chain.actants[ROOT].append(ASHA_ROOT)
    assert refusal(ask(ns, ASHA_ROOT, DEPT)) == "no_seat" and ns.deliverer.calls == []


def test_a_sealed_namespaces_own_book_opens_to_its_own_member(ns):
    ns.chain.listeners[DEPT] = [ASHA_ROOT]
    assert ask(ns, ASHA_ROOT, DEPT)["status"] == "delivered"


def test_below_a_seal_a_governor_from_above_is_withheld_even_when_seated_there(ns):
    ns.chain.actants[ROOT].append(ASHA_ROOT)
    ns.chain.actants[TEAM].append(ASHA_ROOT)              # it seated itself below the seal
    out = ask(ns, ASHA_ROOT, TEAM)
    assert refusal(out) == "sealed" and ns.deliverer.calls == []
    ns.chain.listeners[DEPT] = [ASHA_ROOT]                # a member of the sealed namespace itself: not withheld
    assert ask(ns, ASHA_ROOT, TEAM)["status"] == "delivered"


def test_two_seals_above_each_need_their_own_seat(ns):
    ns.chain.is_sealed = lambda ch: ch in (DEPT, ROOT)
    ns.chain.actants.setdefault(ROOT, []).append(ASHA_ROOT)
    ns.chain.listeners[TEAM] = [ASHA_ROOT]                # a seat on the outer seal is none on the inner one
    assert refusal(ask(ns, ASHA_ROOT, TEAM)) == "sealed" and ns.deliverer.calls == []


# ---- which book is a namespace's own --------------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["request", "principal", "directory", "ledger", "team", None])
def test_a_namespace_registration_naming_some_other_book_opens_nothing(ns, role):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    for r in ns.ledger.books:
        if r["book_uuid"] == OWN[OPEN]:
            r["role"], r["namespace_channel"] = role, None
    assert refusal(ask(ns, ASHA_ROOT)) == "not_content" and ns.deliverer.calls == []


@pytest.mark.parametrize("broken", ["no_booking", "retired_booking", "two_bookings", "other_channel", "no_channel",
                                    "no_space", "retired_space", "two_spaces"])
def test_records_that_do_not_agree_open_nothing(ns, broken):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    bk, books, spaces = OWN[OPEN], ns.ledger.books, ns.ledger.spaces
    mine, space = next(r for r in books if r["book_uuid"] == bk), next(s for s in spaces if s["book_uuid"] == bk)
    {"no_booking": lambda: books.remove(mine), "retired_booking": lambda: mine.update(status="retired"),
     "two_bookings": lambda: books.append(dict(mine)), "other_channel": lambda: space.update(channel_id=TEAM),
     "no_channel": lambda: mine.update(channel_id=None), "no_space": lambda: spaces.remove(space),
     "retired_space": lambda: space.update(status="retired"),
     "two_spaces": lambda: spaces.append({**space, "path": "/berlin/twin"})}[broken]()
    assert refusal(ask(ns, ASHA_ROOT)) == "not_content" and ns.deliverer.calls == []


def test_a_channel_the_chain_does_not_mark_a_namespace_is_not_one(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.marked.discard(OPEN)
    out = ask(ns, ASHA_ROOT)
    assert out["status"] == "routed" and "does not mark" in only(out)["reason"] and ns.deliverer.calls == []


def test_a_book_the_chain_binds_to_another_channel_is_not_delivered(ns):
    ns.chain.books[OWN[OPEN]] = ROOT
    ns.chain.listeners[ROOT] = [ASHA_ROOT]
    out = ask(ns, ASHA_ROOT)
    assert out["status"] == "routed" and only(out)["outcome"] == "failed" and ns.deliverer.calls == []


def test_the_escrow_home_stays_refused_even_when_registered_as_a_namespaces_own_book(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.stack.escrow_home_book = lambda: OWN[OPEN]
    assert refusal(ask(ns, ASHA_ROOT)) == "escrow_home" and ns.deliverer.calls == []


def test_the_custodians_principal_book_stays_refused_even_when_registered_as_one(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    out = ask(ns, ASHA_ROOT, deployment={**DEP, "custodian_principal_book": OWN[OPEN]})
    assert refusal(out) == "escrow_home" and ns.deliverer.calls == []


@pytest.mark.parametrize("path", ["/system", "/directory", "/system/ledgers"])
def test_a_founding_namespaces_own_book_is_never_handed_out(ns, path):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    next(s for s in ns.ledger.spaces if s["book_uuid"] == OWN[OPEN])["path"] = path
    assert refusal(ask(ns, ASHA_ROOT)) == "not_content"
    assert ns.run(ASHA_ROOT, scope="namespace", path=path)["status"] == "refused" and ns.deliverer.calls == []


def test_a_book_the_custodian_holds_no_key_for_is_not_delivered(ns, monkeypatch):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    monkeypatch.setattr(seat_keys, "_book_keyed", lambda stack, bk: False)
    assert ask(ns, ASHA_ROOT)["status"] == "routed" and ns.deliverer.calls == []


@pytest.mark.parametrize("read", ["is_namespace", "is_sealed", "namespace_ancestors", "channel_actants"])
def test_a_chain_read_that_fails_delivers_nothing(ns, read):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]

    def down(*_a):
        raise ConnectionError("rpc")
    setattr(ns.chain, read, down)
    out = ask(ns, ASHA_ROOT)
    assert out["status"] == "routed" and ns.deliverer.calls == []


def test_a_ledger_that_cannot_list_its_namespaces_delivers_nothing(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]

    def down():
        raise ConnectionError("store")
    ns.ledger.list_namespace_registrations = down
    assert ask(ns, ASHA_ROOT)["status"] == "routed" and ns.deliverer.calls == []


# ---- scope namespace ---------------------------------------------------------------------------------------------------

def outcomes(out):
    return {r["book_uuid"]: r["outcome"] for r in out["books"]}


def after_the_first(ns, act):
    """`act()` happens while the first delivery waits for its signature."""
    real = ns.deliverer.try_deliver

    def deliver(bk, a):
        ok = real(bk, a)
        if len(ns.deliverer.calls) == 1:
            act()
        return ok
    ns.deliverer.try_deliver = deliver


def test_an_address_revoked_during_the_first_delivery_gets_no_second_key(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.actants[8].append(ASHA_ROOT)
    after_the_first(ns, lambda: ns.people.rows.update({ASHA_ROOT: ("revoked", "active")}))
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert outcomes(out) == {OWN[OPEN]: "delivered", OPEN_BOOK: "refused"} and len(ns.deliverer.calls) == 1


@pytest.mark.parametrize("first", ["deferred", "failed"])
def test_an_address_revoked_during_a_first_delivery_that_did_not_land_gets_no_second_key(ns, first):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.actants[8].append(ASHA_ROOT)
    real = ns.deliverer.try_deliver

    def deliver(bk, a):
        if bk != OWN[OPEN]:
            return real(bk, a)
        ns.people.rows[ASHA_ROOT] = ("revoked", "active")
        if first == "failed":
            raise TimeoutError("the wallet never signed")
        return False
    ns.deliverer.try_deliver = deliver
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert outcomes(out) == {OWN[OPEN]: first, OPEN_BOOK: "refused"} and ns.deliverer.calls == []


def test_a_second_identity_read_that_fails_delivers_nothing_more(ns, monkeypatch):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.actants[8].append(ASHA_ROOT)

    def down(*_a):
        raise ConnectionError("store")
    after_the_first(ns, lambda: monkeypatch.setattr(seat_keys, "_open_directory", down))
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert out["status"] == "routed" and outcomes(out) == {OWN[OPEN]: "delivered", OPEN_BOOK: "failed"}


def test_a_machine_recorded_as_an_agent_during_the_first_delivery_is_held_to_the_agents_rule(ns):
    ns.chain.actants[OPEN].append(LAPTOP)
    ns.chain.actants[8].append(LAPTOP)
    after_the_first(ns, lambda: ns.records.append(agent(ASHA_ROOT, "phone", LAPTOP)))
    ns.records = list(ns.records)
    out = ns.run(LAPTOP, scope="namespace", path=PATHS[OPEN])
    assert outcomes(out) == {OWN[OPEN]: "delivered", OPEN_BOOK: "refused"} and len(ns.deliverer.calls) == 1


@pytest.mark.parametrize("bound", [None, TEAM])
def test_an_own_book_the_chain_has_elsewhere_is_said_and_never_left_out(ns, bound):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.actants[8].append(ASHA_ROOT)
    ns.chain.books[OWN[OPEN]] = bound
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert out["status"] == "routed" and outcomes(out) == {OWN[OPEN]: "failed", OPEN_BOOK: "delivered"}


def test_a_seat_read_that_fails_once_is_tried_again(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    real, failed = ns.chain.channel_for_book, []

    def flaky(bk):
        if bk not in failed:
            failed.append(bk)
            raise ConnectionError("rpc")
        return real(bk)
    ns.chain.channel_for_book = flaky
    assert ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])["status"] == "delivered"


def test_the_seats_of_an_own_book_nobody_vouches_for_count_as_unread_when_they_cannot_be_read(ns):
    ns.chain.actants[8].append(ASHA_ROOT)
    next(r for r in ns.ledger.books if r["book_uuid"] == OWN[OPEN])["role"] = "team"
    real = ns.chain.channel_listeners

    def down(ch):
        if ch == OPEN:
            raise ConnectionError("rpc")
        return real(ch)
    ns.chain.channel_listeners = down
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert out["status"] == "routed" and out["unread"] == 1


def test_a_book_left_out_because_its_read_failed_is_never_answered_as_delivered(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.actants[8].append(ASHA_ROOT)
    real = ns.chain.channel_for_book

    def one_down(bk):
        if bk == OPEN_BOOK:
            raise ConnectionError("rpc")
        return real(bk)
    ns.chain.channel_for_book = one_down
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert out["status"] == "routed" and "1 book(s) could not be read" in out["reason"]
    assert outcomes(out) == {OWN[OPEN]: "delivered"}


def test_more_books_than_one_answer_takes_goes_to_the_custodian(ns, monkeypatch):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.actants[8].append(ASHA_ROOT)
    monkeypatch.setattr(seat_keys, "REQUEST_KEYS_MAX_BOOKS", 1)
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert out["status"] == "routed" and "only the first 1 of 2" in out["reason"]


def test_scope_namespace_says_so_when_the_own_books_records_do_not_agree(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.actants[8].append(ASHA_ROOT)
    next(r for r in ns.ledger.books if r["book_uuid"] == OWN[OPEN])["role"] = "team"
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert outcomes(out) == {OWN[OPEN]: "refused", OPEN_BOOK: "delivered"} and OWN[OPEN] in out["reason"]
    ns.chain.listeners[OPEN] = []                         # not named to who holds no seat there
    assert OWN[OPEN] not in str(ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN]))


def test_scope_namespace_covers_its_own_book_first_and_the_books_the_address_is_seated_on(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.actants[8].append(ASHA_ROOT)
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert outcomes(out) == {OWN[OPEN]: "delivered", OPEN_BOOK: "delivered"} and out["books"][0]["book_uuid"] == OWN[OPEN]
    assert OPEN_BOOK2 not in str(out)


def test_scope_namespace_leaves_out_an_own_book_the_address_only_governs(ns):
    ns.chain.actants[ROOT].append(ASHA_ROOT)
    ns.chain.actants[8].append(ASHA_ROOT)
    assert outcomes(ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])) == {OPEN_BOOK: "delivered"}


def test_scope_namespace_from_the_top_takes_a_lower_own_book_only_where_seated_and_never_past_a_seal(ns):
    ns.chain.actants[ROOT].append(ASHA_ROOT)
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.listeners[TEAM] = [ASHA_ROOT]                # below the sealed DEPT, where it holds no seat
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[ROOT])
    assert outcomes(out) == {OWN[ROOT]: "delivered", OWN[OPEN]: "delivered", OWN[TEAM]: "refused"}
    assert OWN[DEPT] not in str(out) and (OWN[TEAM], ASHA_ROOT) not in ns.deliverer.calls


# ---- an index page, now or ever: a person decides ----------------------------------------------------------------------

def test_a_book_that_ever_held_an_index_page_is_never_answered_by_a_rule(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.pages[OWN[OPEN]] = "it once held an index page"
    out = ask(ns, ASHA_ROOT)
    assert out["status"] == "routed" and "a person decides" in out["reason"] and ns.deliverer.calls == []
    assert only(out)["code"] == "holds_index_page" and "namespace" not in only(out) and PATHS[OPEN] not in str(out)
    assert ask(ns, ASHA_ROOT, index_page_ok=[OWN[ROOT]])["status"] == "routed"            # a yes to another book
    assert ask(ns, ASHA_ROOT, index_page_ok=[OWN[OPEN]])["status"] == "delivered"


@pytest.mark.parametrize("beside", [False, True])
def test_the_page_is_asked_about_by_the_chains_mark_whatever_role_the_ledger_gives(ns, beside):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.pages[OWN[OPEN]] = "it once held an index page"
    right = next(r for r in ns.ledger.books if r["book_uuid"] == OWN[OPEN])
    if beside:
        ns.ledger.books.append({**right, "role": "volume"})
    else:
        right["role"] = "volume"
    out = ask(ns, ASHA_ROOT)
    assert out["status"] == "routed" and only(out)["code"] == "holds_index_page" and ns.deliverer.calls == []


@pytest.mark.parametrize("gone", ["seat", "person"])
def test_what_changes_while_the_history_is_read_counts(ns, monkeypatch, gone):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]

    def walk(*_a):
        if gone == "seat":
            ns.chain.listeners[OPEN] = []
        else:
            ns.people.rows[ASHA_ROOT] = ("revoked", "active")
    monkeypatch.setattr(kilai_index, "index_page_ever_filed", walk)
    assert ask(ns, ASHA_ROOT)["status"] == "refused" and ns.deliverer.calls == []


def test_a_person_revoked_while_a_history_that_holds_a_page_is_read_gets_no_other_key(ns, monkeypatch):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    ns.chain.actants[8].append(ASHA_ROOT)

    def walk(*_a):
        ns.people.rows[ASHA_ROOT] = ("revoked", "active")
        return "it once held an index page"
    monkeypatch.setattr(kilai_index, "index_page_ever_filed", walk)
    out = ns.run(ASHA_ROOT, scope="namespace", path=PATHS[OPEN])
    assert outcomes(out) == {OWN[OPEN]: "deferred", OPEN_BOOK: "refused"} and ns.deliverer.calls == []


def test_an_agent_is_no_actant_of_a_marked_channel_whatever_role_the_ledger_gives(ns):
    ns.chain.actants[OPEN].append(BOT)
    next(r for r in ns.ledger.books if r["book_uuid"] == OWN[OPEN])["role"] = "volume"
    assert refusal(ask(ns, BOT)) == "agent_namespace_actant" and ns.deliverer.calls == []


def test_a_delivery_that_raises_may_have_landed(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]

    def deliver(bk, a):
        raise TimeoutError("no word")
    ns.deliverer.try_deliver = deliver
    r = only(ask(ns, ASHA_ROOT))
    assert r["outcome"] == "failed" and r["tried"] is True


def test_a_delivery_that_was_tried_and_not_confirmed_says_so(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    assert "tried" not in only(ask(ns, ASHA_ROOT, deliverer=None))
    ns.deliverer.defer.add(ASHA_ROOT)
    assert only(ask(ns, ASHA_ROOT))["tried"] is True


def test_the_persons_yes_to_the_page_loosens_no_other_check(ns):
    ns.pages[OWN[OPEN]] = "it once held an index page"
    assert refusal(ask(ns, ASHA_ROOT, index_page_ok=[OWN[OPEN]])) == "no_seat" and ns.deliverer.calls == []


def test_a_book_whose_history_cannot_be_read_counts_as_one_that_held_a_page(w):
    why = kilai_index.index_page_ever_filed(w.stack, "bk", 9)              # the double has no store to read
    assert "could not be read" in why


# ---- the name -----------------------------------------------------------------------------------------------------------

def test_the_answer_names_the_namespace_to_who_gets_the_key_or_has_it(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    for outcome in ("delivered", "already"):
        out = ask(ns, ASHA_ROOT)
        assert only(out)["outcome"] == outcome and only(out)["namespace"] == {"path": PATHS[OPEN], "channel": OPEN}
        assert PATHS[OPEN] not in out["reason"]           # the reason is filed where others read it
        assert seat_keys.namespace_reply(out).splitlines()[-3:] == [
            f"namespace: {PATHS[OPEN]}", f"namespace_channel: {OPEN}", f"namespace_book_uuid: {OWN[OPEN]}"]


@pytest.mark.parametrize("why", ["no seat", "sealed", "not active", "deferred", "failed", "dry run"])
def test_no_other_answer_names_it(ns, why):
    ch, kw = TEAM if why == "sealed" else OPEN, {}
    if why != "no seat":
        ns.chain.listeners[ch] = [ASHA_ROOT]
    if why == "sealed":
        ns.chain.actants[ROOT].append(ASHA_ROOT)
    if why == "not active":
        ns.people.rows[ASHA_ROOT] = ("suspended", "active")
    if why == "deferred":
        ns.deliverer.defer.add(ASHA_ROOT)
    if why == "failed":
        ns.chain.marked.discard(ch)
    out = ask(ns, ASHA_ROOT, ch, dry_run=why == "dry run")
    assert out["status"] != "delivered" and PATHS[ch] not in str(out) and seat_keys.namespace_reply(out) is None


def test_a_content_books_answer_names_no_namespace(ns):
    ns.chain.actants[8].append(ASHA_ROOT)
    out = ns.run(ASHA_ROOT)
    assert out["status"] == "delivered" and "namespace" not in only(out) and seat_keys.namespace_reply(out) is None


# ---- the bulk tool is unchanged ------------------------------------------------------------------------------------------

def test_deliver_seated_keys_still_hands_out_content_books_only(ns):
    ns.chain.listeners[OPEN] = [ASHA_ROOT]
    out = dispatch("deliver_seated_keys", ToolContext(stack=ns.stack, signer=Signer()),
                   {"books": [OWN[OPEN]], "deliver": ns.deliverer.try_deliver, "deployment": DEP})
    assert out["books"][0]["skipped"] == seat_keys.NOT_CONTENT and ns.deliverer.calls == []
