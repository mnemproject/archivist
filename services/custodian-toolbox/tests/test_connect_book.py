"""`connect_book` — the hand that reaches `physical.connect_book.fulfil_connect_book`, which existed with
no caller anywhere in either repo until now.

Verified OFFLINE against the REAL composition: `fulfil_connect_book` runs for every non-gate test, over a
fake mnembook client and a fake request book. That is deliberate rather than incidental — this tool adds
almost no logic of its own, so a suite that stubbed the composition would assert nothing about the two
things only a caller can supply (which channel, and the grantee↔subscriber binding) and nothing at all about
the chain surface it hands over. The `ctx.chain`-vs-`stack.mnembook` mistake in particular does not raise:
`_already_seated` and `preflight_connect_book` treat a missing method as "cannot verify" and carry on, so
the wrong object yields a GREEN result with the idempotence and both preconditions silently switched off.
Only a fake that records which methods were actually called can catch that.
"""
import pathlib as _pl
import sys as _sys

for _sib in ("physical", "content", "bootstrap"):
    _sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / _sib))

import custodian_toolbox.registry  # noqa: F401,E402 — import registers the @tool side effects
from custodian_toolbox import ToolContext  # noqa: E402
from custodian_toolbox.registry import TOOLS, dispatch  # noqa: E402
from custodian_toolbox.tools import governance  # noqa: E402

SIGNER = object()
GRANTEE = "5Grantee"
BOOK_A = "book-a-subscriber"
BOOK_B = "book-b-target"
CHAN_A = 4
CHAN_B = 9
_UNSET = object()


class _FakeChain:
    """The mnembook client surface `fulfil_connect_book` actually reaches. Every call is recorded, because
    the failure this suite exists to catch is a seam that is never called rather than one that errors."""

    def __init__(self, *, actants=None, listeners=None, book_channels=None, scribe=True,
                 balance=10**12, fail=()):
        # `is not None`, never `or`: an EMPTY map is a meaningful fixture here (a chain that knows no
        # books at all is the case the no-channel refusal exists for), and `or` would silently hand it the
        # default instead — a test asserting a refusal would pass against a chain that resolved fine.
        self.actants = dict(actants if actants is not None else {CHAN_B: [], CHAN_A: [GRANTEE]})
        self.listeners = dict(listeners if listeners is not None else {CHAN_B: []})
        self.book_channels = dict(
            book_channels if book_channels is not None else {BOOK_B: CHAN_B, BOOK_A: CHAN_A})
        self._scribe, self._balance, self._fail = scribe, balance, set(fail)
        self.calls = []

    # --- reads
    def channel_for_book(self, book_uuid):
        self.calls.append(("channel_for_book", book_uuid))
        return self.book_channels.get(book_uuid)

    def channel_actants(self, channel_id):
        self.calls.append(("channel_actants", channel_id))
        return list(self.actants.get(int(channel_id), []))

    def channel_listeners(self, channel_id):
        self.calls.append(("channel_listeners", channel_id))
        return list(self.listeners.get(int(channel_id), []))

    def is_node_in_scribe_set(self, addr):
        self.calls.append(("is_node_in_scribe_set", addr))
        return self._scribe

    def free_balance(self, addr):
        self.calls.append(("free_balance", addr))
        return self._balance

    # --- writes
    def add_listener(self, channel_id, addr, *, signer):
        self.calls.append(("add_listener", channel_id, addr, signer))
        if "listener" in self._fail:
            raise RuntimeError("chain says no (listener)")
        self.listeners.setdefault(int(channel_id), []).append(addr)

    def add_actant(self, channel_id, addr, *, signer):
        self.calls.append(("add_actant", channel_id, addr, signer))
        if "actant" in self._fail:
            raise RuntimeError("chain says no (actant)")
        self.actants.setdefault(int(channel_id), []).append(addr)

    def called(self, name):
        return [c for c in self.calls if c[0] == name]


class _RawStack:
    def __init__(self, chain):
        self.mnembook = chain

    def conversation_book(self, book_uuid, channel):   # the ledger open (_open_ledger_from_coords)
        return object()


class _FakeLiveStack:
    def __init__(self, raw):
        self.raw = raw
        self.mnembook = raw.mnembook

    def conversation_book(self, book_uuid, channel):
        return self.raw.conversation_book(book_uuid, channel)


class _FakeRequestBook:
    """A request book with a real LIVE LEAF: `get_request` reads back whatever the last write left, so a
    test can make the stored leaf DIFFER from the one posted to the tool. That divergence is the whole
    point — it is the state a rejected-after-approval request is actually in, and a fake that echoed the
    posted copy could not express it."""

    def __init__(self, leaf=None, raises=None):
        self.statuses = []
        self.leaf = leaf
        self.raises = raises
        self.reads = []

    def get_request(self, request_uuid, *, created_at):
        self.reads.append((request_uuid, created_at))
        if self.raises == "read":
            raise KeyError("no such shard")
        return dict(self.leaf) if self.leaf else None

    def update_request_status(self, request_uuid, new_status, *, created_at, signer, committed_at,
                              result=None, expect_status=None):
        if self.raises == "write":
            raise KeyError("cannot write")
        self.statuses.append({"uuid": request_uuid, "status": new_status, "result": result,
                              "committed_at": committed_at})
        if self.leaf:
            self.leaf = {**self.leaf, "status": new_status}


def _request(**over):
    req = {"ytype": "/ytypes/request/", "uuid": "req-c", "created_at": "2026-08-06T09:30:00Z",
           "kind": "connect_book", "target": BOOK_B, "requester": "5Operator", "status": "pending",
           "params": {"subscriber_book_uuid": BOOK_A, "grantee": GRANTEE, "access": "read"}}
    req.update(over)
    return req


def _run(monkeypatch, *, chain=None, book=None, request=None, live=_UNSET, raises=None, raw=None, **over):
    """`request` is what the CONSOLE posts; `live` is what the BOOK holds. They default to the same leaf —
    pass `live=` to make them diverge, which is the state every H1-class failure lives in."""
    chain = chain if chain is not None else _FakeChain()
    posted = request if request is not None else _request()
    if book is None:
        stored = posted if live is _UNSET else live
        book = _FakeRequestBook(leaf=stored, raises=raises)
    monkeypatch.setattr(governance, "_live_request_book", lambda *a: book)
    ctx = ToolContext(stack=_FakeLiveStack((raw or _RawStack)(chain)), signer=SIGNER)
    params = {"request": posted, "request_book": "reqbook", "request_channel": 3,
              "committed_at": "2026-08-06T10:00:00Z"}
    params.update(over)
    return dispatch("connect_book", ctx, params), chain, book


# ---- the tool is registered ------------------------------------------------------------------------
def test_connect_book_is_a_registered_tool():
    assert "connect_book" in TOOLS


# ---- the channel comes from the CHAIN, never from the request --------------------------------------
def test_the_channel_is_resolved_from_the_chain_not_the_requesters_hint(monkeypatch):
    """`params.channel_id` is a requester-supplied hint. Honouring it would let a requester redirect the
    grant onto a channel they named rather than the book they asked for — the leaf would record the
    request's own words as though they had been honoured."""
    req = _request()
    req["params"]["channel_id"] = 999                      # the hint, pointing somewhere else entirely
    out, chain, _ = _run(monkeypatch, request=req)

    assert out["status"] == "done"
    assert out["channel_id"] == CHAN_B
    assert ("channel_for_book", BOOK_B) in chain.calls
    # every write landed on the RESOLVED channel; nothing touched 999
    assert all(c[1] != 999 for c in chain.calls if c[0] in ("add_listener", "add_actant"))


def test_a_target_that_resolves_to_no_channel_is_refused_not_guessed(monkeypatch):
    out, chain, book = _run(monkeypatch, chain=_FakeChain(book_channels={}))
    assert out["status"] == "routed"
    assert "resolves to no channel" in out["reason"]
    # nothing was written, on chain or on the leaf
    assert not chain.called("add_listener") and not chain.called("add_actant")
    assert book.statuses == []


# ---- the CHAIN OBJECT: the reads must actually happen ----------------------------------------------
def test_the_reads_fulfil_depends_on_are_really_reached(monkeypatch):
    """The `ctx.chain`-vs-`stack.mnembook` mistake is SILENT: CloudChain exposes neither the membership
    reads nor the preconditions, and `fulfil_connect_book` treats a missing method as "cannot verify". So
    the wrong object still returns `done` — with idempotence and both preconditions switched off. What
    proves the right object was handed over is that the reads were CALLED."""
    _out, chain, _ = _run(monkeypatch)
    assert chain.called("is_node_in_scribe_set"), "the scribe-set precondition never ran"
    assert chain.called("free_balance"), "the funded precondition never ran"
    assert chain.called("channel_listeners"), "the already-seated read never ran"


def test_an_already_seated_grantee_is_ADOPTED_not_re_granted(monkeypatch):
    """Idempotence is only real if the read happens: an adopted seat recorded as `granted` would put the
    audit trail at odds with the chain about whether this custodian did anything."""
    chain = _FakeChain(listeners={CHAN_B: [GRANTEE]})
    out, chain, _ = _run(monkeypatch, chain=chain)
    assert out["status"] == "done"
    assert out["result"]["listener"] == "adopted"
    assert not chain.called("add_listener"), "a seated grantee must not be re-granted"


# ---- PARTIAL IS FAILURE ----------------------------------------------------------------------------
def test_a_partial_read_write_grant_reports_FAILED_and_keeps_what_landed(monkeypatch):
    """read_write needs BOTH mechanisms. A listener that landed while the actant did not is `failed` — the
    connection is not what was approved, and a green `done` would say it was. The listener that DID land
    stays in place and is reported: it is a real grant, and pretending otherwise would make the audit
    disagree with the chain."""
    req = _request()
    req["params"]["access"] = "read_write"
    out, chain, book = _run(monkeypatch, chain=_FakeChain(fail=("actant",)), request=req)

    assert out["status"] == "failed"
    assert out["result"]["listener"] == "granted" and out["result"]["actant"] == "failed"
    assert GRANTEE in chain.listeners[CHAN_B], "the mechanism that landed must not be rolled back"
    assert book.statuses[-1]["status"] == "failed"


def test_the_raw_chain_text_stays_custodian_side(monkeypatch):
    """`result.reason` is filed onto a leaf the REQUESTER reads. Raw chain text can carry the configurator
    address, the channel id and other books' identifiers, so it rides `chain_detail` instead."""
    req = _request()
    req["params"]["access"] = "read_write"
    out, _chain, book = _run(monkeypatch, chain=_FakeChain(fail=("actant",)), request=req)

    assert "chain says no" in " ".join(out["chain_detail"])
    filed = book.statuses[-1]["result"]
    assert "chain says no" not in str(filed), "raw chain text must never reach the requester's leaf"


# ---- the APPROVAL ordering -------------------------------------------------------------------------
def test_the_leaf_is_advanced_to_in_progress_before_any_grant_then_settled(monkeypatch):
    """`fulfil_connect_book` refuses a leaf that is not `in_progress`, so the approval goes on the record
    first — the console's Approve click is the approval and that write is its record."""
    _out, _chain, book = _run(monkeypatch)
    assert [s["status"] for s in book.statuses] == ["in_progress", "done"]


def test_a_TERMINAL_LIVE_leaf_is_refused_even_when_the_posted_copy_says_pending(monkeypatch):
    """THE H1 REGRESSION. The console records the leaf as it stood at Approve time and re-posts that
    snapshot; the leaf can be REJECTED in between (a first attempt failed, the custodian changed their mind,
    a second custodian declined, an approve/reject race). Gating on the copy would seat the address anyway
    and then overwrite the decline with `done` — granting exactly what a human refused, on a record that
    then says they approved it.

    `physical`'s own `_check_approved` cannot catch this: the tool synthesizes the `in_progress` it tests."""
    for settled in ("done", "rejected", "closed", "failed"):
        out, chain, book = _run(monkeypatch,
                                request=_request(status="pending"),      # what the console posted
                                live=_request(status=settled))           # what the book actually holds
        assert out["status"] == "routed", settled
        assert "LIVE leaf" in out["reason"] and settled in out["reason"]
        assert book.statuses == [], f"a {settled} leaf was written over"
        assert not chain.called("add_listener") and not chain.called("add_actant")


def test_a_status_that_is_NEITHER_terminal_nor_fulfillable_is_refused(monkeypatch):
    """The gate is an ALLOWLIST, and a blocklist would pass every one of these. `routed` and `answered` are
    real members of REQUEST_STATUSES that mean the request is in someone else's hands; `None` and a dict are
    what a malformed or hand-rolled leaf looks like. A blocklist asks "is this one of the four bad values",
    which is False for all four — so the act would proceed on a leaf nobody claimed was approved."""
    for status in ("routed", "answered", None, {"nested": "thing"}, 7):
        out, chain, book = _run(monkeypatch, live=_request(status=status))
        assert out["status"] == "routed", status
        assert "LIVE leaf" in out["reason"]
        assert book.statuses == [], status
        assert not chain.called("add_listener") and not chain.called("add_actant")


def test_the_LIVE_leaf_governs_the_act_not_the_posted_copy(monkeypatch):
    """Not just the status: the target, the grantee and the access level are all the live leaf's. A copy that has
    drifted — or been edited anywhere along the console → Datastore → Cloud Task path — cannot redirect the
    grant: it is not the ask in the book, so nobody is seated (until 2026-12-27 the leaf's own ask was carried out)."""
    posted = _request()
    posted["target"] = "some-other-book"
    posted["params"] = {**posted["params"], "grantee": "5Attacker", "access": "read_write"}
    out, chain, book = _run(monkeypatch, request=posted, live=_request())
    assert out["status"] == "routed" and "(target, params differ" in out["reason"]
    assert not chain.called("add_listener") and not chain.called("add_actant") and book.statuses == []


def test_a_connect_withdrawn_and_filed_again_for_more_access_is_not_carried_out(monkeypatch):
    """The same target, other params: read was approved, the leaf now asks for write."""
    live = _request()
    live["params"] = {**live["params"], "access": "read_write"}
    out, chain, book = _run(monkeypatch, request=_request(), live=live)
    assert out["status"] == "routed" and "(params differ" in out["reason"]
    assert not chain.called("add_listener") and not chain.called("add_actant") and book.statuses == []


def test_a_leaf_that_is_not_there_is_refused(monkeypatch):
    out, chain, book = _run(monkeypatch, live=None)
    assert out["status"] == "routed" and "not there" in out["reason"]
    assert book.statuses == [] and not chain.called("add_listener")


def test_a_read_that_fails_is_routed_and_says_nothing_was_written(monkeypatch):
    """`_live_request_book`'s `key_for` (an un-keyed book) and the shard read both raise. Unwrapped they
    escape as a 5xx the console reads as "state uncertain, needs reconciliation" — for a case where
    NOTHING was written."""
    out, chain, _book = _run(monkeypatch, raises="read")
    assert out["status"] == "routed"
    assert "could not read request" in out["reason"] and "nothing was written" in out["reason"]
    assert not chain.called("add_listener")


def test_a_failed_approval_write_reports_that_no_grant_was_attempted(monkeypatch):
    out, chain, _book = _run(monkeypatch, raises="write")
    assert out["status"] == "routed" and "no grant was attempted" in out["reason"]
    assert not chain.called("add_listener")


# ---- the grantee ↔ subscriber BINDING --------------------------------------------------------------
def test_an_address_that_is_not_the_subscriber_books_is_refused_before_any_extrinsic(monkeypatch):
    """Nothing in the REQUEST binds `subscriber_book_uuid` to `grantee` — `_validate_connect_book_params`
    checks only that it is a non-empty string differing from the target — so a request can name book A
    alongside an address unrelated to A and the console renders the pairing to the approving human as if it
    had been verified."""
    chain = _FakeChain(actants={CHAN_B: [], CHAN_A: ["5SomebodyElse"]})
    out, chain, book = _run(monkeypatch, chain=chain)

    assert out["status"] == "routed"
    assert "does not act for it" in out["reason"]
    # refused BEFORE the approval write, so the leaf is untouched and a human can still reject it properly
    assert book.statuses == []
    assert not chain.called("add_listener") and not chain.called("add_actant")


def test_a_listener_on_the_subscriber_book_does_not_count_as_holding_it(monkeypatch):
    """ACTANT, not listener: the question is whether the address ACTS FOR book A. Counting a read-only
    member would let anyone seated on A request a grant on A's behalf."""
    chain = _FakeChain(actants={CHAN_B: [], CHAN_A: []}, listeners={CHAN_B: [], CHAN_A: [GRANTEE]})
    out, _chain, _book = _run(monkeypatch, chain=chain)
    assert out["status"] == "routed" and "does not act for it" in out["reason"]


def test_an_UNVERIFIABLE_subscriber_book_is_REFUSED_not_waved_through(monkeypatch):
    """THE H2 REGRESSION, and the reversal of this tool's first behaviour. `subscriber_book_uuid` is a FREE
    STRING THE REQUESTER WRITES. Under `preflight`'s "unknown ⇒ don't block" rule — right for an advisory
    problem list, wrong at a fulfilment decision — a requester turns the check off entirely by naming a book
    the chain has no binding for. Verified against the real composition before the fix: an invented
    subscriber uuid seated a grantee who was an actant of nothing.

    The refusal must also SAY it could not verify, rather than borrowing the definite-negative phrasing: a
    read that did not happen is not evidence that the address does not belong."""
    chain = _FakeChain(book_channels={BOOK_B: CHAN_B})     # book A is unbound on chain
    out, chain, book = _run(monkeypatch, chain=chain)

    assert out["status"] == "routed"
    assert "resolves to no channel" in out["reason"] and "free string" in out["reason"]
    assert "does not act for it" not in out["reason"], "an unread pairing must not be called a bad one"
    assert book.statuses == [] and not chain.called("add_listener")


def test_a_membership_read_that_FAILS_refuses_rather_than_seating(monkeypatch):
    class _Blind(_FakeChain):
        def channel_actants(self, channel_id):
            self.calls.append(("channel_actants", channel_id))
            raise RuntimeError("rpc down")

    out, chain, book = _run(monkeypatch, chain=_Blind())
    assert out["status"] == "routed" and "nothing verified" in out["reason"]
    assert book.statuses == [] and not chain.called("add_listener")


def test_a_request_naming_no_subscriber_or_no_grantee_is_refused(monkeypatch):
    for drop, expect in (("subscriber_book_uuid", "no subscriber_book_uuid"), ("grantee", "no grantee")):
        leaf = _request()
        leaf["params"] = {k: v for k, v in leaf["params"].items() if k != drop}
        out, _chain, book = _run(monkeypatch, request=leaf, live=leaf)
        assert out["status"] == "routed" and expect in out["reason"]
        assert book.statuses == []


# ---- the preconditions -----------------------------------------------------------------------------
def test_an_unfunded_or_non_scribe_grantee_fails_with_the_reason_and_no_extrinsic(monkeypatch):
    """The pallet's own gate on ANY ACL add. Surfaced up front, because `InvalidNode` does not tell an
    operator that their grantee is not a funded scribe."""
    out, chain, book = _run(monkeypatch, chain=_FakeChain(scribe=False))
    assert out["status"] == "failed"
    assert "scribe set" in book.statuses[-1]["result"]["reason"]
    assert not chain.called("add_listener")

    out, chain, book = _run(monkeypatch, chain=_FakeChain(balance=0))
    assert out["status"] == "failed"
    assert "unfunded" in book.statuses[-1]["result"]["reason"]
    assert not chain.called("add_listener")


# ---- the gates all route, none raise ---------------------------------------------------------------
def test_every_gate_returns_a_routed_reason_rather_than_raising(monkeypatch):
    cases = [
        ({"request": "not a dict"}, "got str"),
        ({"request": _request(uuid="")}, "needs the request's uuid"),
        ({"request": _request(created_at="")}, "created_at"),
        ({"request_book": ""}, "needs the request_book"),
        ({"request_channel": 0}, "not a real channel"),          # the #405 unset sentinel
        ({"request_channel": None}, "request_channel"),
    ]
    for over, expect in cases:
        out, chain, book = _run(monkeypatch, **over)
        assert out["status"] == "routed", over
        assert expect in out["reason"], (over, out["reason"])
        assert book.statuses == [] and not chain.called("add_actant")


def test_a_kind_mismatch_is_judged_on_the_LIVE_leaf(monkeypatch):
    out, _chain, book = _run(monkeypatch, request=_request(), live=_request(kind="message"))
    assert out["status"] == "routed" and "on the live leaf" in out["reason"]
    assert book.statuses == []


def test_a_coord_refusal_names_THIS_tool_not_the_one_it_borrowed_the_helper_from(monkeypatch):
    """`_close_coords` was `share_discovery`'s private helper and hard-coded that name into every refusal.
    Reused here, it told a custodian approving a CONNECT that `share_discovery` had refused — naming a tool
    that was never invoked."""
    out, _chain, _book = _run(monkeypatch, request_channel="not-a-number")
    assert out["status"] == "routed"
    assert "connect_book request_channel" in out["reason"]
    assert "share_discovery" not in out["reason"]


def test_the_tool_takes_no_ledger_coords(monkeypatch):
    """It opens no ledger and reads no registration — the channel comes from chain. Accepting coords it
    never consults would let a half-configured session (a principal book with no channel) block a grant on
    a resource the act does not touch."""
    import inspect

    sig = inspect.signature(TOOLS["connect_book"])
    assert "inventory_book_uuid" not in sig.parameters
    assert "inventory_channel" not in sig.parameters


def test_a_fulfilment_that_raises_is_routed_and_says_the_leaf_is_mid_flight(monkeypatch):
    """A traceback out of a tool is a 5xx that says nothing about what landed. The leaf is left
    `in_progress` — deliberately not `failed`, because some mechanisms may have succeeded and only a human
    reading the ACL can tell."""
    def _boom(*_a, **_k):
        raise RuntimeError("the composition exploded")

    monkeypatch.setattr(governance, "_live_connect_book", lambda: (_boom, "in_progress"))
    out, _chain, book = _run(monkeypatch)
    assert out["status"] == "routed"
    assert "left `in_progress`" in out["reason"] and "some mechanisms may have landed" in out["reason"]
    assert [s["status"] for s in book.statuses] == ["in_progress"]


# ---- the content key travels with the seat -------------------------------------------------------------
#
# A SEAT WITHOUT A KEY IS NOT A GRANT, IT IS THE APPEARANCE OF ONE. The channel ACL decides who may FETCH
# a book's sealed bytes; the content key decides who can OPEN them. This tool granted the first and
# stopped, so an approved `connect_book` left the grantee on the ACL, unable to read a single leaf — and
# the leaf recorded `done`. The custodian believes they shared a book; the operator finds an empty-looking
# one; nothing in the record disagrees with either. `create_book`/`create_project` always sealed the key.

def test_the_content_key_is_SEALED_to_the_grantee_when_the_seat_lands(monkeypatch):
    delivered = []
    out, _chain, _book = _run(monkeypatch,
                              deliver=lambda book, who: (delivered.append((book, who)), True)[1])

    assert out["status"] == "done"
    assert out["key_delivered"] is True
    assert delivered == [(BOOK_B, GRANTEE)], "the key was not sealed to the grantee for the target book"
    assert "sealed the content key" in out["reason"]


def test_delivery_runs_AFTER_the_grant_never_before(monkeypatch):
    """`create_book` learned this the hard way (gate finding F2 on #411): a deliver that runs before the
    authorization is verified releases a book key on the strength of a request. Here the authorization IS
    the landed seat."""
    order = []
    real = governance._live_connect_book

    def traced(*a, **k):
        fulfil, status = real(*a, **k)

        def wrapped(*aa, **kk):
            order.append("grant")
            return fulfil(*aa, **kk)
        return wrapped, status

    monkeypatch.setattr(governance, "_live_connect_book", traced)
    _run(monkeypatch, deliver=lambda book, who: (order.append("deliver"), True)[1])
    assert order == ["grant", "deliver"]


def test_a_PARTIAL_grant_delivers_no_key(monkeypatch):
    """The case that matters, and the one a refused-before-fulfilment test cannot reach: fulfilment RUNS
    and comes back unsatisfied (`read_write` where the actant did not land). Delivering the key anyway
    would hand out read access the custodian's own fulfilment just decided was not what was approved —
    and unlike a seat, a delivered key cannot be taken back without rotating it."""
    req = _request()
    req["params"]["access"] = "read_write"
    called = []
    out, _chain, _book = _run(monkeypatch, chain=_FakeChain(fail=("actant",)), request=req,
                              deliver=lambda book, who: (called.append(1), True)[1])
    assert out["status"] == "failed"
    assert called == [], "a key was delivered for a connection that came back PARTIAL"
    assert out["key_delivered"] is None, "a failed grant must not report a delivery verdict at all"


def test_a_grant_REFUSED_before_fulfilment_delivers_no_key(monkeypatch):
    """The cheaper sibling: refused before the chain is touched at all."""
    called = []
    out, _chain, _book = _run(monkeypatch, chain=_FakeChain(book_channels={}),
                              deliver=lambda book, who: (called.append(1), True)[1])
    assert out["status"] != "done"
    assert called == [], "a key was delivered for a connection that did not land"


def test_a_FAILED_delivery_does_not_undo_the_seat_but_is_SAID(monkeypatch):
    """The seat is on-chain and real; the key can be sealed afterwards. What must never happen is a silent
    `done` that reads as a complete grant."""
    out, _chain, _book = _run(monkeypatch, deliver=lambda book, who: False)
    assert out["status"] == "done"                 # the grant stands
    assert out["key_delivered"] is False
    assert "CONTENT KEY NOT DELIVERED" in out["reason"]
    assert "cannot read it" in out["key_detail"]


def test_a_RAISING_deliverer_is_contained_and_reported(monkeypatch):
    def boom(book, who):
        raise RuntimeError("secret manager unavailable")
    out, _chain, _book = _run(monkeypatch, deliver=boom)
    assert out["status"] == "done" and out["key_delivered"] is False
    assert "RuntimeError" in out["key_detail"]


def test_no_deliverer_wired_is_reported_as_an_INCOMPLETE_grant(monkeypatch):
    """The pre-change behaviour, which used to be silent. It is still allowed — a deployment without the
    deliverer can seal deliberately afterwards — but it no longer reads as a finished connection."""
    out, _chain, _book = _run(monkeypatch)          # no deliver=
    assert out["status"] == "done" and out["key_delivered"] is False
    assert "NOT sealed" in out["key_detail"]


def test_the_directory_namespace_is_never_connected(monkeypatch):
    """By its name in the custodian's ledger: this tool is told nothing about the directory."""
    def raw(chain):
        chain.supports_namespaces, chain.is_namespace = (lambda: True), (lambda ch: True)
        chain.namespace_ancestors = lambda ch, limit=8: []
        channel = chain.channel_for_book(_request()["target"])
        stack = _RawStack(chain)
        stack.inventory = type("Ledger", (), {"channel_id": 9, "list_namespace_registrations": lambda _s, **_k: [
            {"path": "/directory", "channel_id": channel}]})()
        return stack
    out, chain, book = _run(monkeypatch, raw=raw)
    assert out["status"] == "routed" and "founding namespace /directory" in out["reason"], out
    assert not [c for c in chain.calls if c[0] in ("add_listener", "add_actant")] and book.statuses == []
