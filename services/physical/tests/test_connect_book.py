"""`connect_book` (SF3) — the pins for the four properties that make it a governance act, not a script.

READ THIS BEFORE EDITING. Every expectation below is HARD-CODED, never read from the module under test. A
test that derives its expected value from the code it guards moves in lockstep with a regression and can
never go red — the same rule `tests/test_book_local_type_golden.py` spells out for the golden snapshot. So
`assert "connect_book" in NON_DELEGABLE_KINDS` is the pin; `assert kind in NON_DELEGABLE_KINDS` for a `kind`
sourced from the module would not be. Likewise the refusal reply's byte-identity is asserted against the
CONSTANT and across three real call sites, not against a re-derived string.

WHAT EACH PROPERTY IS PINNED BY, AND THE MUTATION THAT PROVES IT (all four verified red by hand — see the PR
body for the recorded output):

  1. NON-DELEGABLE      `test_connect_book_is_explicitly_in_the_non_delegable_list`
                        mutation: delete "connect_book" from `physical.policy.NON_DELEGABLE_KINDS` -> RED.
                        Also pinned at the two behavioural walls (`build_policy` refuses to author a rule;
                        `match_policy` refuses to return one even if a hand-built rule reached the book),
                        because membership in a tuple is only a wall if the tuple is consulted.
  2. PARTIAL -> failed  `test_a_partial_grant_is_failed_not_done`
                        mutation: make the status choice unconditional `"done"` in `fulfil_connect_book` ->
                        RED. Asserted on the STATUS RECORDED IN THE BOOK, not on the return value.
  3. NO ORACLE          `test_the_three_refusal_causes_produce_byte_identical_replies`
                        mutation: interpolate the cause into `CONNECT_REFUSAL_REPLY` -> RED.
  4. IDEMPOTENT         `test_re_approval_adopts_the_existing_grant_and_never_double_grants`
                        mutation: make `_already_seated` return False -> RED (the fake chain raises on a
                        duplicate add exactly as the pallet does, so a double-grant cannot pass silently).

The `$version` bump has its own pin here too (`test_the_request_type_doc_bumped_its_version_...`). It was
written because the golden snapshot could not force it — `connect_book` and `failed` are closed-VOCABULARY
additions living in `x:enum` hints, and the snapshot keyed on property SETS only. **That gap is now closed**
(2026-07-29): the golden guard freezes closed vocabularies too, so an unbumped vocabulary change fails there
as hard as property drift. This pin is kept because it is STRICTER, not redundant — it names the two specific
members, so dropping `connect_book` from the enum while adding some other member would satisfy the golden
guard (vocabulary changed, version bumped) and still fail here.

THE #444 ADVERSARIAL REVIEW FIXES have their own section at the bottom of this file, one block per finding,
each naming its mutation. The review found four things the pins above did NOT catch:

  1. APPROVAL GATE     `test_fulfilment_refuses_an_unapproved_pending_request`,
                       `test_fulfilment_refuses_a_settled_terminal_leaf` (all four terminals).
                       Fulfilment never checked the request's OWN status, so "requires human approval" was an
                       unwritten CALLER contract — not a property of the module.
  2. DUPLICATE=ADOPTED `test_a_duplicate_add_error_is_adopted_never_failed` (over five pallet spellings) +
                       `test_a_real_chain_failure_is_still_failed_and_not_swallowed_as_adopted` (the other
                       half — the fix must not launder genuine failures) +
                       `test_an_adopted_duplicate_and_a_real_failure_in_one_run_stay_distinguishable`.
  4a. NO FAILURE ORACLE `test_the_failure_reason_carries_no_raw_chain_text` — the refusal path was careful and
                       the FAILURE path was not.
  4b. grantee BINDING  `test_an_unbound_grantee_is_blocked_when_the_caller_can_verify_the_binding` +
                       `test_an_omitted_binding_verifier_does_not_manufacture_a_blocker`.
  4c. ALIAS SAFETY     `test_the_connect_book_params_wall_is_reached_through_canonical_kind`.

Note what the approval gate changed about the IDEMPOTENCE pin: a re-approval is a NEW approved request leaf
carrying the same `connection_key`, NOT a second fulfilment over the settled `done` leaf (which is now
refused). That was always the real shape; the old test just happened to drive the easier one.
"""
import copy

import pytest
from _invkit import ChainedMnembook, make_book

from physical.connect_book import (ACCESS_MECHANISMS, CHAIN_DETAIL_WITHHELD, CONNECT_APPROVED_STATUS,
                                   CONNECT_MECHANISMS, CONNECT_REFUSAL_REPLY, MECHANISM_ACTANT,
                                   MECHANISM_LISTENER, OUTCOME_ADOPTED, OUTCOME_FAILED, OUTCOME_GRANTED,
                                   OUTCOME_NOT_REQUESTED, REFUSAL_CAUSES, SATISFIED_OUTCOMES,
                                   TERMINAL_REQUEST_STATUSES, ConnectBookError, connection_key,
                                   fulfil_connect_book, preflight_connect_book, refuse_connect_book,
                                   required_mechanisms)
from physical.policy import (NON_DELEGABLE_KINDS, build_policy, is_non_delegable, match_policy,
                             non_delegable_reason)
from physical.requests import (CONNECT_ACCESS_LEVELS, REQUEST_KINDS, REQUEST_LOCAL_TYPE,
                              REQUEST_STATUSES, build_request)

NOW = "2026-07-28T00:00:00Z"
AT = "2026-07-28T01:00:00Z"
BOOK_B = "BOOK-B-UUID"            # the book being subscribed TO (the request's target)
BOOK_A = "BOOK-A-UUID"            # the subscriber (mnembyte, in the motivating case)
GRANTEE = "5Mnembyte"             # the address seated on B's channel
CHANNEL_B = 77                    # B's channel, resolved by the CALLER (never from params)


# --- fakes -------------------------------------------------------------------------------------------

class FakeChain:
    """The duck-typed slice of `MnembookClient` that `physical.connect_book` uses.

    Faithful on the two things the pallet actually enforces, because a fake that is lenient where the chain
    is strict turns a real bug into a green test:
      * a DUPLICATE add RAISES (the pallet rejects `NodeAlreadyExistsInChannel*Set`), so a double-grant
        cannot pass silently — that is what gives the idempotence test its teeth;
      * `fail` lets one mechanism fail while the other succeeds, which is the whole point of SF3.
    """

    def __init__(self, *, scribe=True, balance=10, fail=()):
        self.listeners: dict = {}
        self.actants: dict = {}
        self._scribe = scribe
        self._balance = balance
        self._fail = set(fail)
        self.calls: list = []            # every ATTEMPTED add, in order — the double-grant detector

    # -- reads used for the precondition + idempotence
    def is_node_in_scribe_set(self, address):
        return self._scribe

    def free_balance(self, address):
        return self._balance

    def channel_listeners(self, channel_id):
        return list(self.listeners.get(channel_id, []))

    def channel_actants(self, channel_id):
        return list(self.actants.get(channel_id, []))

    # -- the two mechanisms
    def add_listener(self, channel_id, listener, *, signer):
        return self._add(MECHANISM_LISTENER, self.listeners, channel_id, listener)

    def add_actant(self, channel_id, actant_node, *, signer):
        return self._add(MECHANISM_ACTANT, self.actants, channel_id, actant_node)

    def _add(self, mechanism, store, channel_id, addr):
        self.calls.append((mechanism, channel_id, addr))
        if mechanism in self._fail:
            raise RuntimeError(f"ChainError: {mechanism} add rejected")
        seated = store.setdefault(channel_id, [])
        if addr in seated:                       # the pallet's own duplicate rejection
            raise RuntimeError("ChainError: NodeAlreadyExistsInChannelSet")
        seated.append(addr)

    def adds_of(self, mechanism):
        return [c for c in self.calls if c[0] == mechanism]


class FlakyReadChain(FakeChain):
    """The grantee IS genuinely seated, but the ACL read fails transiently.

    This is the exact shape of the #444 review's finding 2. `_already_seated` swallows the read error and
    returns False (a missing read must never become a silent skip), so the grant IS attempted — and the
    pallet then correctly rejects the duplicate. Pre-seat via `.listeners` / `.actants`.

    `duplicate_error` is the pallet's rejection text, parameterized: the marker match must hold across the
    real spellings, not just the one this fake happened to pick."""

    def __init__(self, *, duplicate_error="ChainError: NodeAlreadyExistsInChannelSet", **kw):
        super().__init__(**kw)
        self.duplicate_error = duplicate_error
        self.reads = 0

    def channel_listeners(self, channel_id):
        self.reads += 1
        raise RuntimeError("ChainError: state query failed (transient RPC hiccup)")

    def channel_actants(self, channel_id):
        self.reads += 1
        raise RuntimeError("ChainError: state query failed (transient RPC hiccup)")

    def _add(self, mechanism, store, channel_id, addr):
        self.calls.append((mechanism, channel_id, addr))
        if mechanism in self._fail:            # a GENUINE rejection, so adopt+fail can be mixed in one run
            raise RuntimeError(f"ChainError: {mechanism} add rejected")
        if addr in store.get(channel_id, []):
            raise RuntimeError(self.duplicate_error)
        store.setdefault(channel_id, []).append(addr)


# A chain error that LEAKS: it names the configurator address, a channel id and another book's uuid — exactly
# the material a requester must not be able to read back off their own request leaf. Deliberately free of any
# `ALREADY_SEATED_MARKERS` fragment, so it takes the FAILED path and not the adopt path.
LEAKY_CHAIN_ERROR = ("ChainError: CallForbidden — configurator 5SecretConfiguratorAddress has no rights on "
                     "channel 4242 of book PRIVATE-BOOK-UUID")
LEAKED_TOKENS = ("5SecretConfiguratorAddress", "PRIVATE-BOOK-UUID", "CallForbidden", "4242")


class LeakyChain(FakeChain):
    """Every add fails with `LEAKY_CHAIN_ERROR` — the oracle-leak probe for `result.reason`."""

    def _add(self, mechanism, store, channel_id, addr):
        self.calls.append((mechanism, channel_id, addr))
        raise RuntimeError(LEAKY_CHAIN_ERROR)


def _book(tmp_path):
    """A REAL persisted request book (the request type registered through the write path)."""
    return make_book(tmp_path / "content", mnembook=ChainedMnembook())


def _request(access="read_write", **overrides):
    params = {"subscriber_book_uuid": BOOK_A, "grantee": GRANTEE, "access": access}
    params.update(overrides)
    return build_request("connect_book", BOOK_B, "5Requester", created_at=NOW, params=params)


def _filed(book, request):
    book.file_request(request, signer="cust", committed_at=NOW)
    return request


def _current(book, uuid):
    return next(r for r in book.list_requests() if r["uuid"] == uuid)


def _approved(book, request):
    """File a request and ADVANCE IT TO THE APPROVED STATUS, returning the stored leaf.

    Fulfilment refuses anything that is not `in_progress` (the approval gate — #444 review finding 1), so
    every fulfilment test drives the real sequence: file (pending) -> a human approves (in_progress) ->
    fulfil. Deliberately NOT a helper that stamps `status` onto the dict in memory: the gate must be
    satisfied by the status RECORDED IN THE BOOK, which is what a live loop would read back."""
    _filed(book, request)
    book.update_request_status(request["uuid"], "in_progress", created_at=NOW, signer="cust",
                              committed_at=NOW)
    return _current(book, request["uuid"])


# =====================================================================================================
# PROPERTY 2 — connect_book is EXPLICITLY non-delegable (not merely absent from a dispatch table)
# =====================================================================================================

def test_connect_book_is_explicitly_in_the_non_delegable_list():
    """THE PIN. Mutation: remove "connect_book" from `physical.policy.NON_DELEGABLE_KINDS` -> RED.

    Membership in the LIST is the wall. The autoapprover's `SUPPORTED_KINDS` omission is a second, weaker
    line of defence — a future executor is one line away from closing it — so absence from that frozenset is
    asserted separately below and is explicitly NOT the thing this test relies on."""
    assert "connect_book" in NON_DELEGABLE_KINDS
    # and it is a real request kind (a wall around a kind that does not exist protects nothing)
    assert "connect_book" in REQUEST_KINDS


def test_connect_book_is_non_delegable_through_the_single_predicate():
    """`is_non_delegable` (added by #432 alongside the params-level `NON_DELEGABLE_PARAMS` wall) is now the
    ONE predicate every caller consults — `match_policy`, `build_policy` and the autoapprover's ROUTE reason
    all read it rather than the tuple directly. So the tuple membership above is only a wall if the predicate
    agrees; assert it at the predicate too, or a future refactor of `is_non_delegable` could quietly stop
    honouring the kind-level tuple with every tuple-membership test still green.

    connect_book is walled at the KIND level, not the params level: it is asymmetric however it is
    parameterized (both `read` and `read_write` grant access), unlike `deploy_service` which is asymmetric
    only on `platform="app_engine"`."""
    assert is_non_delegable(_request("read")) is True
    assert is_non_delegable(_request("read_write")) is True
    # the operator-facing reason names the wall, so nobody is invited to author a rule that can never fire
    reason = non_delegable_reason(_request())
    assert reason is not None and "non-delegable" in reason and "connect_book" in reason
    # ...and it is a KIND-level wall — no params axis is involved, so a params-only wall would be wrong here
    from physical.policy import NON_DELEGABLE_PARAMS
    assert "connect_book" not in NON_DELEGABLE_PARAMS


def test_no_standing_rule_can_be_authored_for_connect_book():
    """The wall is CONSULTED, not just declared: `build_policy` refuses to author the rule at all."""
    with pytest.raises(ValueError, match="non-delegable"):
        build_policy("connect_book", "5Mnembyte", effect="allow", created_at="2026-07-01")


def test_a_hand_built_connect_book_rule_never_matches():
    """Defence in depth. The policy area is just yObjs and `x:enum` is an unenforced hint, so a rule dict
    can reach the book without passing `build_policy`. `match_policy` must still refuse it — otherwise the
    loop's judge step would auto-fulfil an access grant."""
    smuggled = {"uuid": "u1", "kind": "connect_book", "principal": "5Requester",
                "effect": "allow", "status": "active", "uses": 0, "cumulative_amount": 0,
                "created_at": "2026-07-01"}
    req = _request()
    assert match_policy([smuggled], req, today="2026-07-02") is None


# The SECOND line of defence — absence from the autoapprover's `SUPPORTED_KINDS` — is NOT asserted here.
# `autoapprover` is not on the physical test venv's path, so the `pytest.importorskip("autoapprover.execute")`
# idiom this repo uses elsewhere for that assertion SKIPS here, and a skipped assertion is an unpinned
# property that merely looks pinned. It is pinned for real, where both packages import, at
# services/autoapprover/tests/test_decision.py::test_connect_book_is_absent_from_the_autoapprover_allowlist
# (alongside the decision-time wall, ::test_connect_book_allow_rule_still_routes_to_human).


# =====================================================================================================
# PROPERTY 1 — two mechanisms, not one flag; and PROPERTY 1b — partial => failed, never done
# =====================================================================================================

def test_the_two_mechanisms_are_named_separately_and_read_write_needs_both():
    """Hard-coded, so collapsing the mechanism set into a boolean goes red."""
    assert CONNECT_MECHANISMS == ("listener", "actant")
    assert CONNECT_ACCESS_LEVELS == ("read", "read_write")
    assert ACCESS_MECHANISMS["read"] == ("listener",)
    assert ACCESS_MECHANISMS["read_write"] == ("listener", "actant")
    assert required_mechanisms(_request("read")) == ("listener",)
    assert required_mechanisms(_request("read_write")) == ("listener", "actant")


def test_a_full_read_write_grant_lands_done_with_both_mechanisms_granted(tmp_path):
    """The baseline the partial case is measured against — both extrinsics land, status is `done`."""
    book, chain = _book(tmp_path), FakeChain()
    req = _approved(book, _request("read_write"))

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    assert _current(book, req["uuid"])["status"] == "done"
    assert result["listener"] == OUTCOME_GRANTED
    assert result["actant"] == OUTCOME_GRANTED
    assert chain.channel_listeners(CHANNEL_B) == [GRANTEE]
    assert chain.channel_actants(CHANNEL_B) == [GRANTEE]


def test_a_partial_grant_is_failed_not_done(tmp_path):
    """*** THE HEADLINE PIN (contract property 1). ***

    The listener add lands, the actant add does NOT. The grantee can read and silently cannot write — that
    is NOT the connection that was approved, so it must render `failed` WITH A REASON.

    Mutation that proves this is pinned: make the status choice in `fulfil_connect_book` unconditionally
    `"done"` -> RED here. Asserted on the status RECORDED IN THE BOOK (the requester's and the console's
    view), not merely on the returned dict — a fulfilment that returned "failed" while filing `done` would
    be the exact silent-green bug this test exists to catch."""
    book, chain = _book(tmp_path), FakeChain(fail=(MECHANISM_ACTANT,))
    req = _approved(book, _request("read_write"))

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    stored = _current(book, req["uuid"])
    assert stored["status"] == "failed"            # hard-coded: NOT "done", NOT "rejected"
    assert stored["status"] != "done"
    # the reason names the mechanism that did not land — an opaque failure is the thing being fixed
    assert "actant" in stored["result"]["reason"]
    assert result["listener"] == OUTCOME_GRANTED   # what DID land is reported, not silently discarded
    assert result["actant"] == OUTCOME_FAILED
    # ...and the chain state agrees with the record: the listener seat is real and stays.
    assert chain.channel_listeners(CHANNEL_B) == [GRANTEE]
    assert chain.channel_actants(CHANNEL_B) == []


def test_a_partial_grant_the_other_way_round_is_also_failed(tmp_path):
    """The mechanisms fail INDEPENDENTLY, so the pin must hold in both directions — a status choice keyed
    only on the last mechanism attempted would pass the test above and fail here."""
    book, chain = _book(tmp_path), FakeChain(fail=(MECHANISM_LISTENER,))
    req = _approved(book, _request("read_write"))

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    assert _current(book, req["uuid"])["status"] == "failed"
    assert result["listener"] == OUTCOME_FAILED
    # the actant was still ATTEMPTED — one mechanism failing must not skip the rest, or the operator gets
    # a half-picture of what happened on-chain.
    assert result["actant"] == OUTCOME_GRANTED
    assert chain.adds_of(MECHANISM_ACTANT)


def test_a_read_only_connection_does_not_need_the_actant_mechanism(tmp_path):
    """`read` requires ONE mechanism, so a successful listener grant is a complete `done` — the partial
    rule must not misfire into `failed` just because the actant was never requested."""
    book, chain = _book(tmp_path), FakeChain()
    req = _approved(book, _request("read"))

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    assert _current(book, req["uuid"])["status"] == "done"
    assert result["listener"] == OUTCOME_GRANTED
    assert result["actant"] == OUTCOME_NOT_REQUESTED
    assert chain.adds_of(MECHANISM_ACTANT) == []          # never attempted
    assert chain.channel_actants(CHANNEL_B) == []


def test_failed_is_in_the_status_vocabulary_and_is_not_a_response_status():
    """`failed` must be filable (the vocabulary is closed and re-checked in `build_request` /
    `update_request_status`), and must NOT have leaked into the RESPONSE statuses — `respond_to_request` is
    the correspondence lane, and a fulfilment failure is not an answer to a question."""
    from physical.requests import RESPONSE_STATUSES, TERMINAL_RESPONSE_STATUSES
    assert "failed" in REQUEST_STATUSES
    assert "failed" not in RESPONSE_STATUSES
    assert "failed" not in TERMINAL_RESPONSE_STATUSES
    assert build_request("connect_book", BOOK_B, "5R", created_at=NOW, status="failed",
                         params={"subscriber_book_uuid": BOOK_A, "grantee": GRANTEE,
                                 "access": "read"})["status"] == "failed"


def test_done_requires_every_mechanism_to_be_in_the_satisfied_set():
    """The satisfaction rule as a value, hard-coded: only `granted` and `adopted` mean the post-condition
    holds. Mutation: add `OUTCOME_FAILED` to `SATISFIED_OUTCOMES` -> RED (and the partial test above goes
    red too, which is the point of asserting both)."""
    assert SATISFIED_OUTCOMES == ("granted", "adopted")
    assert OUTCOME_FAILED not in SATISFIED_OUTCOMES
    assert OUTCOME_NOT_REQUESTED not in SATISFIED_OUTCOMES


# =====================================================================================================
# PROPERTY 6 — the refusal path is NOT an existence oracle
# =====================================================================================================

def test_the_three_refusal_causes_produce_byte_identical_replies(tmp_path):
    """*** THE ORACLE PIN (contract property 6). ***

    The same request, refused for each of the three causes, must produce a BYTE-IDENTICAL leaf. If the
    reply varied by cause, filing `connect_book` against a guessed book_uuid would become a membership test
    for the deployment's private books — a probe with a governance paper trail.

    Mutation that proves this is pinned: interpolate the cause into `CONNECT_REFUSAL_REPLY` (or write it to
    the request's `result`) -> RED.

    Note WHAT is compared: the full stored yObj, serialized. Not just the `response` string — a cause
    leaking into `label`, `description` or `result` would be just as good an oracle, and comparing only the
    reply text would miss it."""
    import json

    leaves, refusals = [], []
    assert REFUSAL_CAUSES == ("not_found", "not_visible", "declined")   # hard-coded: all three covered
    for i, cause in enumerate(REFUSAL_CAUSES):
        book = _book(tmp_path / f"c{i}")
        req = _filed(book, _request())
        refusal = refuse_connect_book(book, req, cause=cause, signer="cust", committed_at=NOW, at=AT)
        refusals.append(refusal)
        leaves.append(json.dumps(_current(book, req["uuid"]), sort_keys=True))

    assert len(set(leaves)) == 1, (
        "the refusal leaf differs by cause — that is an existence oracle:\n" + "\n".join(leaves))
    stored = json.loads(leaves[0])
    assert stored["response"] == CONNECT_REFUSAL_REPLY
    assert stored["status"] == "rejected"
    assert "result" not in stored              # nothing cause-shaped rides the requester-visible window

    # ...while the APPROVER still sees the real cause — the whole point of splitting reply from cause.
    assert [r.cause for r in refusals] == list(REFUSAL_CAUSES)
    assert {r.reply for r in refusals} == {CONNECT_REFUSAL_REPLY}


def test_the_refusal_reply_names_neither_the_book_nor_the_cause():
    """A structural belt to the byte-identity brace: the constant must not contain any of the varying
    inputs. Catches a reply that is currently identical only because the test happens to use one book."""
    for leak in (BOOK_A, BOOK_B, GRANTEE, *REFUSAL_CAUSES):
        assert leak not in CONNECT_REFUSAL_REPLY, f"{leak!r} leaks into the refusal reply"


def test_an_unknown_refusal_cause_is_refused_outright(tmp_path):
    """The cause vocabulary is closed. A typo'd cause must raise rather than silently become a fourth,
    distinguishable refusal shape."""
    book = _book(tmp_path)
    req = _filed(book, _request())
    with pytest.raises(ConnectBookError, match="refusal cause"):
        refuse_connect_book(book, req, cause="rate_limited", signer="cust", committed_at=NOW, at=AT)


# =====================================================================================================
# PROPERTY 5 — idempotent on the request-derived dedup key
# =====================================================================================================

def test_re_approval_adopts_the_existing_grant_and_never_double_grants(tmp_path):
    """*** THE IDEMPOTENCE PIN (contract property 5). ***

    A RE-APPROVAL of the same connection must ADOPT both existing seats — not re-grant them. The fake chain
    raises on a duplicate add exactly as the pallet does, so a double-grant cannot pass silently; and the ADD
    COUNT is asserted, so a re-grant that happened to be tolerated would still go red.

    Driven as a re-approval ACTUALLY happens, which the #444 review's finding 1 forced this test to get
    right: a SECOND approved request leaf (a distinct `uuid` — it is a distinct ask — carrying the SAME
    `connection_key`), not a second `fulfil_connect_book` call over the settled `done` leaf. Re-running a
    terminal leaf is now refused outright (see `test_fulfilment_refuses_a_settled_terminal_leaf`), and it was
    never the real shape: a settled governance record is never re-advanced.

    Mutation that proves this is pinned: make `_already_seated` return False -> RED."""
    book, chain = _book(tmp_path), FakeChain()
    req = _approved(book, _request("read_write"))

    first = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                configurator_signer="cfg", signer="cust", committed_at=NOW)
    assert (first["listener"], first["actant"]) == (OUTCOME_GRANTED, OUTCOME_GRANTED)
    assert len(chain.calls) == 2                       # exactly one add per mechanism

    # the RE-ASK: same connection, a genuinely different request leaf (`reason` joins the uuid seed)
    again = _approved(book, _request("read_write", reason="re-approved after a second review"))
    assert again["uuid"] != req["uuid"]                               # a distinct ask...
    assert connection_key(again) == connection_key(req)               # ...one connection

    second = fulfil_connect_book(book, again, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    assert (second["listener"], second["actant"]) == (OUTCOME_ADOPTED, OUTCOME_ADOPTED)
    assert second["adopted"] is True
    assert len(chain.calls) == 2, f"re-approval issued a SECOND grant: {chain.calls}"
    assert _current(book, req["uuid"])["status"] == "done"        # the first leaf stays done, not failed
    assert _current(book, again["uuid"])["status"] == "done"      # ...and so does the re-ask
    assert chain.channel_listeners(CHANNEL_B) == [GRANTEE]        # seated exactly once
    assert chain.channel_actants(CHANNEL_B) == [GRANTEE]


def test_the_dedup_key_is_stable_across_re_asks_and_is_the_connection_not_the_request(tmp_path):
    """The key is derived from (target, subscriber, grantee) — so a re-ask that differs only in `reason`
    (a DIFFERENT request uuid, correctly: it is a different ask) is the SAME connection, and an `access`
    upgrade adopts the seat already in place rather than minting a second connection."""
    plain = _request("read")
    with_reason = _request("read", reason="mnembyte needs to carry your posts")
    upgraded = _request("read_write")

    assert plain["uuid"] != with_reason["uuid"]                   # distinct asks (params join the uuid seed)
    assert connection_key(plain) == connection_key(with_reason)   # ...one connection
    assert connection_key(plain) == connection_key(upgraded)      # access is a LEVEL, not an identity
    # a different grantee or a different target IS a different connection
    assert connection_key(_request("read", grantee="5Someone")) != connection_key(plain)
    other = build_request("connect_book", "BOOK-C", "5Requester", created_at=NOW,
                          params={"subscriber_book_uuid": BOOK_A, "grantee": GRANTEE, "access": "read"})
    assert connection_key(other) != connection_key(plain)


def test_upgrading_a_read_connection_to_read_write_adopts_the_listener(tmp_path):
    """The upgrade path the dedup-key choice buys: the listener is `adopted`, only the actant is `granted`,
    and exactly ONE new extrinsic is issued."""
    book, chain = _book(tmp_path), FakeChain()
    read_req = _approved(book, _request("read"))
    fulfil_connect_book(book, read_req, chain=chain, channel_id=CHANNEL_B,
                        configurator_signer="cfg", signer="cust", committed_at=NOW)
    assert len(chain.calls) == 1

    upgrade = _approved(book, _request("read_write"))
    result = fulfil_connect_book(book, upgrade, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    assert result["listener"] == OUTCOME_ADOPTED
    assert result["actant"] == OUTCOME_GRANTED
    assert len(chain.calls) == 2                                  # one NEW add, not two
    assert _current(book, upgrade["uuid"])["status"] == "done"


# =====================================================================================================
# PROPERTY 4 — the funded-scribe-set precondition is SURFACED, not an opaque InvalidNode
# =====================================================================================================

def test_preflight_surfaces_a_non_scribe_grantee():
    problems = preflight_connect_book(FakeChain(scribe=False), _request())
    assert problems and "scribe set" in problems[0]
    assert GRANTEE in problems[0]


def test_preflight_surfaces_an_unfunded_grantee():
    problems = preflight_connect_book(FakeChain(balance=0), _request())
    assert problems and "unfunded" in problems[0]


def test_preflight_is_clear_for_a_funded_scribe():
    assert preflight_connect_book(FakeChain(), _request()) == []


def test_a_doomed_request_fails_with_the_precondition_and_attempts_no_extrinsic(tmp_path):
    """An approval that races a de-funding must fail with the REASON — and must not create a
    half-connection on its way out, so NOTHING is attempted."""
    book, chain = _book(tmp_path), FakeChain(scribe=False)
    req = _approved(book, _request("read_write"))

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    stored = _current(book, req["uuid"])
    assert stored["status"] == "failed"
    assert "scribe set" in stored["result"]["reason"]
    assert "InvalidNode" in stored["result"]["reason"]     # names the pallet error it pre-empts
    assert chain.calls == [], "a doomed request must attempt no extrinsic"


def test_a_chain_that_cannot_answer_the_precondition_does_not_manufacture_a_refusal():
    """A MISSING read is not evidence of a failed precondition. A chain surface without the scribe/balance
    reads must preflight clear — otherwise every reduced/duck-typed client would report a false blocker."""
    class Bare:
        def channel_listeners(self, cid): return []
        def channel_actants(self, cid): return []
        def add_listener(self, cid, a, *, signer): pass
        def add_actant(self, cid, a, *, signer): pass
    assert preflight_connect_book(Bare(), _request()) == []


# =====================================================================================================
# PROPERTY 7 — deletion is not revocation: NO inverse ships
# =====================================================================================================

def test_no_inverse_kind_ships():
    """Deletion is not revocation: un-seating does not un-read, and the content key is already in the
    grantee's hands, so real revocation is a KEY ROTATION. Shipping a tidy-looking inverse would advertise
    a symmetric un-grant that does not exist.

    Mutation that proves this is pinned: add "disconnect_book" to `REQUEST_KINDS` -> RED."""
    for inverse in ("disconnect_book", "unconnect_book", "revoke_connect_book", "disconnect"):
        assert inverse not in REQUEST_KINDS, f"{inverse!r} implies a symmetric un-grant that does not exist"


def test_the_module_exposes_no_revocation_function():
    """The same rule at the module surface — no `revoke`/`disconnect`/`unseat` entry point."""
    import physical.connect_book as cb
    offenders = [n for n in dir(cb)
                 if any(w in n.lower() for w in ("revoke", "disconnect", "unseat", "remove_listener"))]
    assert offenders == [], f"connect_book exposes an un-grant surface: {offenders}"


# =====================================================================================================
# PROPERTY 3 — the $version bump, and that a WRITE path reaches it
# =====================================================================================================

def test_the_request_type_doc_bumped_its_version_for_the_new_vocabulary():
    """*** THE $VERSION PIN (contract property 3). ***

    Hard-coded, and it has to be: the vocabulary additions (`kind` gained `connect_book`, `status` gained
    `failed`) live in `x:enum` HINTS, so they change no property key.

    HISTORY, because the reasoning here inverted and a stale rationale is worse than none. When written, this
    test was the ONLY thing in the repo that would have noticed a skipped bump: the golden snapshot keyed on
    (name, $version, property keys), so a vocabulary-only change was invisible to it. **That is no longer true
    as of 2026-07-29** — the golden guard now freezes closed vocabularies (`x:enum`, `enum`, `x:pattern`), and
    an unbumped vocabulary change is a hard failure there. This case is what exposed the gap.

    So this test is no longer the only net, but it is still the FINER one, which is why it stays: the golden
    guard asserts "the vocabulary is whatever the frozen row says". This asserts the two specific members are
    present. Swapping `connect_book` out for some other member while bumping the version would satisfy the
    golden guard and still fail here.

    Mutation that proves this is pinned: revert `$version` to "1.1.0" -> RED here. The golden guard also goes
    red on that mutation, but in its BENIGN "snapshot changed, update the GOLDEN row(s)" bucket rather than the
    D1-class one — because the frozen row already records 1.2.0 plus the new members, so reverting the version
    makes version and vocabulary disagree with the row together. The guard's HARD vocabulary failure is for the
    other order: a member added while `$version` still matches the row. Measured, not reasoned; the two buckets
    are easy to conflate and the remedies differ.

    RELAXED 2026-08-06 (discovery B1) from `== "1.2.0"` to "moved past the pre-connect_book 1.1.0". The pin
    was hard-coded at the exact version so the SF3 mutation (revert to 1.1.0) went red — and it still does,
    because 1.1.0 is exactly what this now excludes. What the exact form ALSO did was fail on every LATER,
    unrelated bump (`discover` added a kind and bumped to 1.3.0), which is churn, not signal: this test's
    subject is connect_book's vocabulary, and the CURRENT version is pinned once, in test_requests.py's
    `test_the_request_type_doc_bumped_its_version_for_discover`, where a bump belongs to the change making it."""
    assert REQUEST_LOCAL_TYPE["$version"] != "1.1.0", "the connect_book vocabulary needs its bump"
    assert "connect_book" in REQUEST_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]
    assert "failed" in REQUEST_LOCAL_TYPE["schema"]["properties"]["status"]["x:enum"]


def test_the_bump_is_reached_by_the_WRITE_path_ensure_request_type(tmp_path):
    """*** THE "IS THE BUMP INERT?" PIN. ***

    A bump reachable only from `define_request_type` (version-BLIND, founding-time-only) would be INERT and
    worse than none — it LOOKS fixed. The write path is `Inventory.file_request` -> `ensure_request_type`
    -> `_ensure_record_type` -> `local_type_state`.

    Driven the way the hazard actually appears: a book founded at the PREVIOUS version (1.1.0, with the
    pre-SF3 vocabulary in its stored copy) is upgraded to 1.2.0 by FILING a request — no explicit
    `define_*`/`ensure_*` call in the test body. So this goes red if `file_request` stops ensuring."""
    from content.book_local_types import TYPE_CURRENT, TYPE_STALE, local_type_state, read_local_type

    book = _book(tmp_path)
    pre = copy.deepcopy(REQUEST_LOCAL_TYPE)
    pre["$version"] = "1.1.0"
    pre["schema"]["properties"]["kind"]["x:enum"] = [k for k in REQUEST_KINDS if k != "connect_book"]
    pre["schema"]["properties"]["status"]["x:enum"] = [s for s in REQUEST_STATUSES if s != "failed"]
    book.define_type(pre, signer="cust", if_absent=False)
    book.anchor(signer="cust", committed_at=NOW)
    assert read_local_type(book._tree, "request", key=book.key)["$version"] == "1.1.0"
    assert local_type_state(book._tree, REQUEST_LOCAL_TYPE, key=book.key) == TYPE_STALE

    # the WRITE — nothing else. This is the only call, and it must carry the upgrade.
    book.file_request(_request(), signer="cust", committed_at=NOW)

    stored = read_local_type(book._tree, "request", key=book.key)
    # against the LIVE doc, not a literal: the subject here is "the write path carried the upgrade", and the
    # literal only ever tracked whichever bump was newest (see the pin test above).
    assert stored["$version"] == REQUEST_LOCAL_TYPE["$version"] != "1.1.0"
    assert "connect_book" in stored["schema"]["properties"]["kind"]["x:enum"]
    assert "failed" in stored["schema"]["properties"]["status"]["x:enum"]
    assert local_type_state(book._tree, REQUEST_LOCAL_TYPE, key=book.key) == TYPE_CURRENT


def test_a_connect_book_request_round_trips_through_a_real_book(tmp_path):
    """End to end over the real persisted book: file -> approve -> fulfil -> read back the `done` leaf with
    its result window, through `file_request`'s own validation against the book's stored type copy."""
    book, chain = _book(tmp_path), FakeChain()
    req = _filed(book, _request("read_write", reason="carry my posts on the public timeline"))
    book.update_request_status(req["uuid"], "in_progress", created_at=NOW, signer="cust",
                              committed_at=NOW)

    fulfil_connect_book(book, _current(book, req["uuid"]), chain=chain, channel_id=CHANNEL_B,
                        configurator_signer="cfg", signer="cust", committed_at=NOW)

    stored = _current(book, req["uuid"])
    assert stored["status"] == "done"
    assert stored["params"]["reason"] == "carry my posts on the public timeline"   # preserved across advances
    assert stored["result"]["connection_key"] == connection_key(req)
    assert stored["result"]["channel_id"] == CHANNEL_B
    assert stored["result"]["mechanisms_required"] == ["listener", "actant"]


# =====================================================================================================
# the CLOSED params shape (the sanitization wall every kind carries)
# =====================================================================================================

def test_connect_book_params_are_a_closed_shape():
    def build(params):
        return build_request("connect_book", BOOK_B, "5R", created_at=NOW, params=params)

    ok = {"subscriber_book_uuid": BOOK_A, "grantee": GRANTEE, "access": "read"}
    build(ok)                                                          # the minimal valid ask
    with pytest.raises(ValueError, match="unknown field"):
        build({**ok, "sneaky": "x"})
    with pytest.raises(ValueError, match="access"):
        build({**ok, "access": "admin"})                               # closed enum, re-checked in code
    with pytest.raises(ValueError, match="access"):
        build({k: v for k, v in ok.items() if k != "access"})           # access is REQUIRED
    for missing in ("subscriber_book_uuid", "grantee"):
        with pytest.raises(ValueError, match=missing):
            build({**ok, missing: ""})
    with pytest.raises(ValueError, match="channel_id"):
        build({**ok, "channel_id": "77"})                              # a hint, but a typed one
    with pytest.raises(ValueError, match="needs params"):
        build_request("connect_book", BOOK_B, "5R", created_at=NOW)     # params are not optional


def test_a_book_cannot_subscribe_to_its_own_channel():
    with pytest.raises(ValueError, match="own channel"):
        build_request("connect_book", BOOK_B, "5R", created_at=NOW,
                      params={"subscriber_book_uuid": BOOK_B, "grantee": GRANTEE, "access": "read"})


def test_fulfilment_refuses_a_request_of_the_wrong_kind(tmp_path):
    book = _book(tmp_path)
    other = build_request("message", "custodian", "5R", created_at=NOW, params={"body": "hi"})
    with pytest.raises(ConnectBookError, match="not a connect_book request"):
        fulfil_connect_book(book, other, chain=FakeChain(), channel_id=CHANNEL_B,
                            configurator_signer="cfg", signer="cust", committed_at=NOW)


def test_fulfilment_ignores_the_requester_supplied_channel_hint(tmp_path):
    """`params.channel_id` is a HINT. The caller resolves B's channel from the target book_uuid, and the
    grant must land on THAT channel — trusting the hint would let a requester redirect the seat onto a
    channel they named rather than the book they asked for."""
    book, chain = _book(tmp_path), FakeChain()
    req = _approved(book, _request("read", channel_id=999))            # a lie in the request

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    assert result["channel_id"] == CHANNEL_B
    assert chain.channel_listeners(CHANNEL_B) == [GRANTEE]
    assert chain.channel_listeners(999) == []                          # the hint granted nothing


# =====================================================================================================
# THE #444 ADVERSARIAL REVIEW FIXES
#
# Everything below pins a finding from the review of PR #444 (merged WITH these findings outstanding, to be
# fixed before fulfilment is wired into a live loop). Each block names the finding and the mutation that
# proves the pin. See the PR body for the recorded RED output.
# =====================================================================================================

# --- FINDING 1: fulfilment never checked the request's OWN status ------------------------------------

def test_the_approved_status_is_one_the_closed_vocabulary_actually_has():
    """FINDING 1, the vocabulary pin. Hard-coded: `in_progress` is the approved-and-being-fulfilled state,
    and there is deliberately NO `approved` status to point at — `REQUEST_STATUSES` is closed.

    Mutation: set `CONNECT_APPROVED_STATUS = "approved"` -> RED here (and every fulfilment test goes red,
    because `update_request_status` refuses to file a status outside the vocabulary)."""
    assert CONNECT_APPROVED_STATUS == "in_progress"
    assert CONNECT_APPROVED_STATUS in REQUEST_STATUSES
    assert "approved" not in REQUEST_STATUSES


def test_the_terminal_statuses_are_named_and_cover_the_whole_vocabulary_with_the_non_terminal_ones():
    """FINDING 1, the DRIFT guard. Both halves hard-coded, and their union asserted against
    `REQUEST_STATUSES` — so a status added to that closed vocabulary cannot land without someone deciding
    whether fulfilment may run on it. A bare `assert set(TERMINAL) <= set(REQUEST_STATUSES)` would not do
    that: it stays green forever as the vocabulary grows.

    Mutation: drop "rejected" from `TERMINAL_REQUEST_STATUSES` -> RED here, and RED at
    `test_fulfilment_refuses_a_settled_terminal_leaf` (which is the one that matters — a `rejected` leaf is
    an access grant a human explicitly declined)."""
    assert TERMINAL_REQUEST_STATUSES == ("done", "rejected", "closed", "failed")
    non_terminal = ("pending", "in_progress", "routed", "answered")
    assert set(TERMINAL_REQUEST_STATUSES) | set(non_terminal) == set(REQUEST_STATUSES)
    assert not set(TERMINAL_REQUEST_STATUSES) & set(non_terminal)   # no status is both


def test_fulfilment_refuses_an_unapproved_pending_request(tmp_path):
    """*** THE APPROVAL-GATE PIN (finding 1). ***

    A `pending` leaf has NOT been approved by anyone. Fulfilling it would grant channel access with no
    approver on the record — which is the entire guarantee this request kind exists to provide, and before
    this fix it rested on an UNWRITTEN CALLER CONTRACT rather than on any check in the module.

    Also asserted: NOTHING happened. No extrinsic was attempted and the leaf is byte-identical afterwards —
    a guard that recorded its own refusal onto the record it protects would be a different bug.

    Mutation: delete the `_check_approved(request)` call from `fulfil_connect_book` -> RED."""
    book, chain = _book(tmp_path), FakeChain()
    req = _filed(book, _request("read_write"))            # filed, NOT approved
    before = copy.deepcopy(_current(book, req["uuid"]))
    assert before["status"] == "pending"

    with pytest.raises(ConnectBookError, match="NOT APPROVED"):
        fulfil_connect_book(book, _current(book, req["uuid"]), chain=chain, channel_id=CHANNEL_B,
                            configurator_signer="cfg", signer="cust", committed_at=NOW)

    assert chain.calls == [], "an unapproved request must attempt NO extrinsic"
    assert chain.channel_listeners(CHANNEL_B) == []
    assert _current(book, req["uuid"]) == before, "the guard must not write to the leaf it is protecting"


@pytest.mark.parametrize("terminal", ["done", "rejected", "closed", "failed"])
def test_fulfilment_refuses_a_settled_terminal_leaf(tmp_path, terminal):
    """*** THE TERMINAL PIN (finding 1). ***

    A settled governance record is never re-fulfilled; a retry is a NEW request leaf. `rejected` is the case
    that makes this severe: re-fulfilling it would grant exactly the access a human explicitly DECLINED, and
    before this fix neither `fulfil_connect_book` nor `update_request_status` stopped it.

    Parameterized over all four terminals so the guard is not pinned by one lucky status. Mutation: drop the
    `TERMINAL_REQUEST_STATUSES` branch from `_check_approved` -> RED (all four)."""
    book, chain = _book(tmp_path), FakeChain()
    req = _filed(book, _request("read_write"))
    book.update_request_status(req["uuid"], terminal, created_at=NOW, signer="cust", committed_at=NOW)
    before = copy.deepcopy(_current(book, req["uuid"]))
    assert before["status"] == terminal

    with pytest.raises(ConnectBookError, match="already settled"):
        fulfil_connect_book(book, _current(book, req["uuid"]), chain=chain, channel_id=CHANNEL_B,
                            configurator_signer="cfg", signer="cust", committed_at=NOW)

    assert chain.calls == [], f"a {terminal!r} leaf must attempt NO extrinsic"
    assert _current(book, req["uuid"]) == before, "a settled record must not be overwritten"


def test_the_approval_gate_is_checked_before_params_are_even_validated(tmp_path):
    """The gate runs BEFORE validation and before any chain read, so a mis-sequenced caller cannot learn
    anything (or leave anything behind) by fulfilling a malformed unapproved request. The kind check comes
    first — that one is an outright author bug — but nothing else does."""
    book = _book(tmp_path)
    req = _filed(book, _request("read"))
    broken = {**_current(book, req["uuid"]), "params": {"access": "read"}}   # missing the required params
    with pytest.raises(ConnectBookError, match="NOT APPROVED"):              # NOT a params ValueError
        fulfil_connect_book(book, broken, chain=FakeChain(), channel_id=CHANNEL_B,
                            configurator_signer="cfg", signer="cust", committed_at=NOW)


@pytest.mark.parametrize("terminal", ["done", "rejected", "closed", "failed"])
def test_refusal_also_refuses_a_settled_terminal_leaf(tmp_path, terminal):
    """The same terminal wall on the module's OTHER write. NOT one of the #444 findings — found while fixing
    finding 1, and closed here because it is the identical hazard by the other door: re-refusing a `done` leaf
    would replace the record of a grant that really happened with a rejection that never did.

    A refusal deliberately does NOT require the approved status (declining a `pending` ask is the normal
    path), so only the terminal half applies. Mutation: drop the terminal check from `refuse_connect_book` ->
    RED (all four)."""
    book = _book(tmp_path)
    req = _filed(book, _request())
    book.update_request_status(req["uuid"], terminal, created_at=NOW, signer="cust", committed_at=NOW)
    before = copy.deepcopy(_current(book, req["uuid"]))

    with pytest.raises(ConnectBookError, match="already settled"):
        refuse_connect_book(book, _current(book, req["uuid"]), cause="declined", signer="cust",
                            committed_at=NOW, at=AT)

    assert _current(book, req["uuid"]) == before, "a settled record must not be overwritten by a refusal"


def test_refusal_still_works_on_the_two_non_terminal_statuses(tmp_path):
    """The wall must not break the real refusal paths — `pending` (the normal decline) and `in_progress` (an
    ask already taken on, then declined)."""
    for i, status in enumerate(("pending", "in_progress")):
        book = _book(tmp_path / f"s{i}")
        req = _filed(book, _request())
        if status != "pending":
            book.update_request_status(req["uuid"], status, created_at=NOW, signer="cust", committed_at=NOW)
        refusal = refuse_connect_book(book, _current(book, req["uuid"]), cause="declined", signer="cust",
                                      committed_at=NOW, at=AT)
        assert refusal.reply == CONNECT_REFUSAL_REPLY
        assert _current(book, req["uuid"])["status"] == "rejected"


# --- FINDING 2: a transient read failure recorded a REAL grant as terminal `failed` ------------------

@pytest.mark.parametrize("duplicate_error", [
    "ChainError: NodeAlreadyExistsInChannelListenerSet",
    "ChainError: NodeAlreadyExistsInChannelActantSet",
    "ChainError: DuplicateNode",
    "ChainError: AlreadyMember",
    "ChainError: AlreadyInSet",
])
def test_a_duplicate_add_error_is_adopted_never_failed(tmp_path, duplicate_error):
    """*** THE FINDING-2 PIN. ***

    The precise sequence the review confirmed: the grantee is GENUINELY SEATED, the ACL read fails
    transiently, `_already_seated` returns False, the grant is attempted, and the pallet rejects the
    duplicate. Before this fix the bare `except Exception` recorded that as `failed` — and because `failed`
    is TERMINAL, a real live grant would have vanished from the audit trail into a permanent lie, which is
    the exact record-keeping this request kind exists to create.

    Parameterized over the pallet's real spellings because the match is a conservative substring test
    (`ALREADY_SEATED_MARKERS`) — the pallet ships no typed subclass and its text varies by runtime version.

    Mutations that prove this is pinned:
      * remove the `_is_already_seated_error(exc)` branch from `fulfil_connect_book` -> RED (status `failed`);
      * set `ALREADY_SEATED_MARKERS = ()` -> RED (nothing matches, so everything is `failed`)."""
    book = _book(tmp_path)
    chain = FlakyReadChain(duplicate_error=duplicate_error)
    chain.listeners[CHANNEL_B] = [GRANTEE]              # already seated on-chain, for real
    chain.actants[CHANNEL_B] = [GRANTEE]
    req = _approved(book, _request("read_write"))

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    stored = _current(book, req["uuid"])
    assert stored["status"] == "done", "a duplicate-add rejection means the grant HOLDS — never `failed`"
    assert stored["status"] != "failed"
    assert result["listener"] == OUTCOME_ADOPTED        # hard-coded: adopted, not granted, not failed
    assert result["actant"] == OUTCOME_ADOPTED
    assert result["adopted"] is True
    assert "reason" not in stored["result"], "an adopted grant is not a failure and needs no reason"
    assert chain.reads >= 2, "the flaky read must actually have been attempted"


def test_a_real_chain_failure_is_still_failed_and_not_swallowed_as_adopted(tmp_path):
    """The other half of finding 2, and the reason the marker list is CONSERVATIVE rather than a bare
    `except: adopt`. A genuine rejection that is NOT a duplicate must still render `failed` — a fix that
    mapped every chain error to `adopted` would turn the partial-grant guarantee (contract property 1) into
    a green lie, which is strictly worse than the bug it replaced.

    Mutation: make `_is_already_seated_error` return True unconditionally -> RED."""
    book, chain = _book(tmp_path), FakeChain(fail=(MECHANISM_ACTANT,))
    req = _approved(book, _request("read_write"))

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    assert _current(book, req["uuid"])["status"] == "failed"
    assert result["actant"] == OUTCOME_FAILED
    assert result["actant"] != OUTCOME_ADOPTED


def test_an_adopted_duplicate_and_a_real_failure_in_one_run_stay_distinguishable(tmp_path):
    """The MIXED case: the listener is adopted via a duplicate-add rejection while the actant genuinely
    fails. Both classifications must survive in the same run — a fix that lumped every chain error into one
    bucket would satisfy either the finding-2 pin or the partial-grant pin, but not both.

    This test was added because a mutation SURVIVED without it: appending the duplicate's text to `causes` on
    the ADOPT path is invisible on the `done` path (where `causes` is never read), but here it would hand the
    custodian a raw chain string for a mechanism that actually SUCCEEDED. Mutation: `causes.append(str(exc))`
    inside the adopt branch -> RED."""
    book = _book(tmp_path)
    chain = FlakyReadChain(fail=(MECHANISM_ACTANT,))
    chain.listeners[CHANNEL_B] = [GRANTEE]              # seated for real; the read is what is broken
    req = _approved(book, _request("read_write"))

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    assert result["listener"] == OUTCOME_ADOPTED         # the duplicate rejection = the post-condition holds
    assert result["actant"] == OUTCOME_FAILED            # ...the genuine rejection is still a failure
    assert _current(book, req["uuid"])["status"] == "failed"   # partial is failure, unchanged
    # the custodian's cause names ONLY the mechanism that actually failed
    assert result["cause"] == ["actant: ChainError: actant add rejected"]


# --- FINDING 4a: raw chain error text reached the requester-readable `result.reason` -----------------

def test_the_failure_reason_carries_no_raw_chain_text(tmp_path):
    """*** THE FAILURE-ORACLE PIN (finding 4a). ***

    `refuse_connect_book` is careful never to become an existence oracle — and then the FAILURE path handed
    the requester raw pallet text, which can name the configurator address, the channel id and other books'
    uuids. The request book is readable by the requester, so that is the same oracle by another route.

    Asserted against the WHOLE STORED LEAF serialized, not just `result.reason`: a leak into `label`,
    `description` or another `result` field would be just as good an oracle.

    Mutation: put `{exc}` back into the filed reason (i.e. append the raw `causes` to `reason`) -> RED."""
    import json

    book, chain = _book(tmp_path), LeakyChain()
    req = _approved(book, _request("read_write"))

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW)

    stored = _current(book, req["uuid"])
    assert stored["status"] == "failed"
    blob = json.dumps(stored, sort_keys=True)
    for token in LEAKED_TOKENS:
        assert token not in blob, f"raw chain text {token!r} leaked onto the requester-readable leaf"
    assert LEAKY_CHAIN_ERROR not in blob

    # the requester still learns WHAT did not land — the mechanisms, and that detail is withheld on purpose
    assert "listener" in stored["result"]["reason"]
    assert "actant" in stored["result"]["reason"]
    assert CHAIN_DETAIL_WITHHELD in stored["result"]["reason"]

    # ...and the CUSTODIAN still gets the raw detail, on the RETURN value only (the ConnectRefusal split)
    assert result["cause"] == [f"listener: {LEAKY_CHAIN_ERROR}", f"actant: {LEAKY_CHAIN_ERROR}"]
    assert "cause" not in stored["result"], "the custodian-side cause must never be filed"
    assert "cause" not in stored


def test_the_withheld_note_is_a_constant_and_names_nothing_that_varies(tmp_path):
    """The withheld note is the one thing the requester reads about the chain, so like
    `CONNECT_REFUSAL_REPLY` it must be interpolation-free — a note that named the mechanism's error class,
    or the channel, would reintroduce the variance it exists to remove.

    Mutation: interpolate anything request-specific into `CHAIN_DETAIL_WITHHELD` -> RED."""
    assert CHAIN_DETAIL_WITHHELD == ("the chain detail is custodian-side and is deliberately not in this "
                                     "record")
    for token in LEAKED_TOKENS + (GRANTEE, BOOK_A, BOOK_B, "listener", "actant"):
        assert token not in CHAIN_DETAIL_WITHHELD


def test_a_successful_fulfilment_returns_no_cause_key(tmp_path):
    """`cause` exists only where there is something to explain. A `done` result carrying an empty `cause`
    would invite a caller to treat its presence as the failure signal."""
    book, chain = _book(tmp_path), FakeChain()
    result = fulfil_connect_book(book, _approved(book, _request("read")), chain=chain,
                                 channel_id=CHANNEL_B, configurator_signer="cfg", signer="cust",
                                 committed_at=NOW)
    assert "cause" not in result


# --- FINDING 4b: nothing bound `grantee` to `subscriber_book_uuid` -----------------------------------

def test_an_unbound_grantee_is_blocked_when_the_caller_can_verify_the_binding(tmp_path):
    """*** THE BINDING PIN (finding 4b). ***

    Nothing in a `connect_book` request binds `params.grantee` to `params.subscriber_book_uuid`, so a request
    can pair book A with an address that has nothing to do with book A — and an approver's console renders
    that pairing as though it were verified. `physical` cannot resolve the mapping itself (it holds no
    book_uuid -> address index and never imports `mnembook`), so the check is INJECTED; a caller that can
    resolve it must pass it.

    Blocked through the existing precondition path, so the request lands `failed` WITH THE REASON and
    attempts no extrinsic — the approver sees why, and no half-connection is created.

    Mutation: drop the `subscriber_holds_grantee` branch from `preflight_connect_book` -> RED."""
    def holds(book_uuid, grantee):
        return book_uuid == BOOK_A and grantee == "5TheAddressBookAActuallyHolds"

    book, chain = _book(tmp_path), FakeChain()
    req = _approved(book, _request("read_write"))

    # the APPROVER's view first — the whole point is that this is visible BEFORE anyone says yes
    problems = preflight_connect_book(chain, req, subscriber_holds_grantee=holds)
    assert problems and "is NOT held by subscriber book" in problems[0]
    assert BOOK_A in problems[0] and GRANTEE in problems[0]

    result = fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                                 configurator_signer="cfg", signer="cust", committed_at=NOW,
                                 subscriber_holds_grantee=holds)

    stored = _current(book, req["uuid"])
    assert stored["status"] == "failed"
    assert "NOT held by subscriber book" in stored["result"]["reason"]
    assert chain.calls == [], "an unbound grantee must attempt NO extrinsic"
    assert result["listener"] == OUTCOME_NOT_REQUESTED   # nothing was even tried


def test_a_bound_grantee_passes_the_binding_check(tmp_path):
    """The verifier must not block a CORRECT pairing — a check that refused everything would be pinned by
    the test above while breaking every real request."""
    book, chain = _book(tmp_path), FakeChain()
    req = _approved(book, _request("read_write"))
    assert preflight_connect_book(chain, req,
                                  subscriber_holds_grantee=lambda b, g: True) == []
    fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B, configurator_signer="cfg",
                        signer="cust", committed_at=NOW,
                        subscriber_holds_grantee=lambda b, g: (b, g) == (BOOK_A, GRANTEE))
    assert _current(book, req["uuid"])["status"] == "done"


def test_an_omitted_binding_verifier_does_not_manufacture_a_blocker(tmp_path):
    """The documented default, asserted rather than left to the docstring: with no verifier the pairing is
    APPROVER-VERIFIED, not code-enforced. Consistent with the module's standing rule that a read it cannot
    perform must never become a refusal (`test_a_chain_that_cannot_answer_the_precondition_...`)."""
    book, chain = _book(tmp_path), FakeChain()
    assert preflight_connect_book(chain, _request()) == []
    req = _approved(book, _request("read_write"))
    fulfil_connect_book(book, req, chain=chain, channel_id=CHANNEL_B,
                        configurator_signer="cfg", signer="cust", committed_at=NOW)
    assert _current(book, req["uuid"])["status"] == "done"


# --- FINDING 4c: build_request's kind check bypassed canonical_kind ----------------------------------

def test_the_connect_book_params_wall_is_reached_through_canonical_kind(monkeypatch):
    """*** THE ALIAS PIN (finding 4c). ***

    `build_request` gated the `connect_book` params wall on `kind == "connect_book"` while
    `new_project`/`deploy_service`/`expose_service` all gate on `canonical_kind(kind)`. No alias routes to
    `connect_book` today, so nothing live was bypassed — this pins that adding one later cannot silently open
    a hole in the CLOSED params shape (the sanitization wall a remote member's request has to clear).
    `policy.is_non_delegable` already reads this kind through `canonical_kind`, so the raw check left the
    build path inconsistent with the wall path.

    Driven by installing exactly the alias that does not exist yet, which is the only way to exercise a
    future bypass. Mutation: revert to `if kind == "connect_book":` -> RED (the aliased ask builds happily
    with a smuggled field)."""
    # The module `build_request` reads its vocabularies from (B11 wave b: the record is mnem_core.request_record,
    # aliased here); patching `physical.requests`, which re-exports the names, would not reach it.
    from physical import request_record as rq

    assert "subscribe_book" not in rq.KIND_ALIASES          # no live bypass exists today
    assert "subscribe_book" not in rq.REQUEST_KINDS
    monkeypatch.setattr(rq, "REQUEST_KINDS", tuple(rq.REQUEST_KINDS) + ("subscribe_book",))
    monkeypatch.setattr(rq, "KIND_ALIASES", {**rq.KIND_ALIASES, "subscribe_book": "connect_book"})

    ok = {"subscriber_book_uuid": BOOK_A, "grantee": GRANTEE, "access": "read"}
    # the wall must fire under the ALIAS, exactly as it does under the canonical name
    with pytest.raises(ValueError, match="unknown field"):
        rq.build_request("subscribe_book", BOOK_B, "5R", created_at=NOW, params={**ok, "sneaky": "x"})
    with pytest.raises(ValueError, match="access"):
        rq.build_request("subscribe_book", BOOK_B, "5R", created_at=NOW, params={**ok, "access": "admin"})
    with pytest.raises(ValueError, match="own channel"):
        rq.build_request("subscribe_book", BOOK_B, "5R", created_at=NOW,
                         params={**ok, "subscriber_book_uuid": BOOK_B})
    # ...and a VALID aliased ask still builds (the wall is a wall, not a blanket refusal)
    assert rq.build_request("subscribe_book", BOOK_B, "5R", created_at=NOW,
                            params=ok)["kind"] == "subscribe_book"
