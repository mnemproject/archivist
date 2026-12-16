"""The self-serve stream_capability flow — the ACL gate (the hard security wall), mint→seal→deliver, the
defer path, and the decide/leash rule. Offline, duck-typed fakes (no substrate, no real chain).

Coverage (the directive's non-vacuous checks):
  - the ACL gate REJECTS a non-actant (mint is NEVER called) and ALLOWS an actant;
  - the gate holds EVEN when a decision_policy allow-rule matched (defense in depth) — an execute-time wall;
  - an actant with a verified enc_key -> DELIVERED, the sealed token delivered, {book_uuid, exp} on result,
    NO token in the result window (world-readable) and no seal task;
  - no verified enc_key -> defers (IN_PROGRESS + a seal_task);
  - no minter/gate wired -> ROUTE (no crash);
  - TTL is clamped to the bounded max;
  - decide() returns AUTO only with BOTH an allow-rule AND SUPPORTED_KINDS membership.
"""
import base64
import json

from autoapprover.decision import Outcome, decide
from _binding_fakes import BOUND_TO_REQUESTER  # noqa: E402
from autoapprover.execute import (STREAM_CAPABILITY_DEFAULT_TTL, STREAM_CAPABILITY_MAX_TTL,
                                  SUPPORTED_KINDS, ExecStatus, Executor)
from autoapprover.state import InMemoryStateBook
from physical.policy import build_policy
from physical.requests import build_request

CUSTODIAN = "5Custodian"
STREAMER = "5Streamer"
BOOK = "book-uuid-tv"
CA = "2026-07-05T10:00:00Z"
TODAY = "2026-07-05"


class _Submitter:
    def transfer_keep_alive(self, target, amount):
        return type("R", (), {"block_hash": "0xt"})()


class _Granter:
    """A book grants fake — stream_capability never touches it, but the Executor requires one."""
    def configured_by_service(self, book_uuid): return False
    def create_book(self, configurator): return (1, "b")
    def mint_book_key(self, book_uuid): return b"\x00" * 32
    def grant_on_book(self, content_channel_id, addr, *, tier): return None
    def register_key_custody(self, book_uuid, *, at): return None
    def register_book(self, book_uuid, channel_id, app_id, *, purpose="", at): return None


class _Gate:
    """The ACL gate fake — records every is_actant call so we can assert it was consulted."""
    def __init__(self, actant):
        self.actant = actant
        self.calls = []

    def is_actant(self, book_uuid, address):
        self.calls.append((book_uuid, address))
        return self.actant


class _Minter:
    """A capability-minter fake — mints a real-shaped v1.<payload>.<sig> token and records the ttl passed."""
    def __init__(self):
        self.calls = []

    def mint(self, book_uuid, kuri, *, ttl_seconds):
        self.calls.append((book_uuid, kuri, ttl_seconds))
        payload = base64.urlsafe_b64encode(
            json.dumps({"b": book_uuid, "exp": 1999999999, "k": kuri},
                       separators=(",", ":"), sort_keys=True).encode()).rstrip(b"=").decode()
        return f"v1.{payload}.FAKESIG"


class _CapDeliverer:
    def __init__(self, ok):
        self.ok = ok
        self.calls = []

    def try_deliver(self, book_uuid, requester_address, token, exp):
        self.calls.append((book_uuid, requester_address, token, exp))
        return self.ok


def _exec(*, actant, deliver_ok=True, minter=None, gate=None, deliverer=None, state=None):
    minter = minter if minter is not None else _Minter()
    gate = gate if gate is not None else _Gate(actant)
    deliverer = deliverer if deliverer is not None else _CapDeliverer(deliver_ok)
    state = state if state is not None else InMemoryStateBook()
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=_Granter(), state=state, configurator_addr=CUSTODIAN,
                  actant_gate=gate, capability_minter=minter, capability_deliverer=deliverer)
    return ex, minter, gate, deliverer, state


def _req(**kw):
    return build_request("stream_capability", BOOK, STREAMER, created_at=CA, **kw)


# ---- the ACL gate: THE security wall -------------------------------------------------------------

def test_acl_gate_rejects_non_actant_and_never_mints():
    ex, minter, gate, deliverer, state = _exec(actant=False)
    r = ex.execute(_req(), at=CA)
    assert r.status is ExecStatus.ROUTE
    assert "not an actant" in r.reason
    assert gate.calls == [(BOOK, STREAMER)]        # the gate WAS consulted
    assert minter.calls == []                       # …and mint was NEVER called
    assert deliverer.calls == []                    # …nor delivery
    assert state.seal_tasks == []                   # nothing queued — a hard refusal


def test_acl_gate_allows_actant_and_mints_then_delivers():
    ex, minter, gate, deliverer, state = _exec(actant=True)
    r = ex.execute(_req(), at=CA)
    assert r.status is ExecStatus.DELIVERED
    assert minter.calls and minter.calls[0][0] == BOOK          # minted for the TARGET book
    assert deliverer.calls and deliverer.calls[0][1] == STREAMER
    assert r.result == {"book_uuid": BOOK, "exp": 1999999999}   # the non-secret window
    assert state.seal_tasks == []                               # fully fulfilled, no human step


def test_acl_gate_holds_even_when_a_policy_allow_rule_matched():
    # defense in depth: an allow-rule would make `decide` say AUTO, but the executor re-checks the ACL and
    # STILL refuses a non-actant. The policy only decides auto-vs-human; the ACL is the hard wall.
    rule = build_policy("stream_capability", STREAMER, effect="allow", created_at=TODAY)
    d = decide(_req(), [rule], today=TODAY, supported_kinds=SUPPORTED_KINDS)
    assert d.outcome is Outcome.AUTO                             # the policy says go
    ex, minter, gate, deliverer, state = _exec(actant=False)    # but the requester is NOT an actant
    r = ex.execute(_req(), at=CA)
    assert r.status is ExecStatus.ROUTE and minter.calls == []  # the wall holds regardless


def test_token_never_in_result_window():
    ex, minter, gate, deliverer, state = _exec(actant=True)
    r = ex.execute(_req(), at=CA)
    minted = minter.calls and deliverer.calls and deliverer.calls[0][2]
    assert minted                                               # a token WAS minted + handed to delivery
    assert minted not in json.dumps(r.result)                  # …but it is NOT in the world-readable result


# ---- mint / ttl ----------------------------------------------------------------------------------

def test_ttl_defaults_when_unspecified():
    ex, minter, *_ = _exec(actant=True)
    ex.execute(_req(), at=CA)
    assert minter.calls[0][2] == STREAM_CAPABILITY_DEFAULT_TTL


def test_ttl_clamped_to_max():
    ex, minter, *_ = _exec(actant=True)
    ex.execute(_req(params={"ttl_seconds": 10 * STREAM_CAPABILITY_MAX_TTL}), at=CA)
    assert minter.calls[0][2] == STREAM_CAPABILITY_MAX_TTL


def test_ttl_honored_within_bounds():
    ex, minter, *_ = _exec(actant=True)
    ex.execute(_req(params={"ttl_seconds": 120}), at=CA)
    assert minter.calls[0][2] == 120


def test_negative_or_bad_ttl_falls_to_default():
    ex, minter, *_ = _exec(actant=True)
    ex.execute(_req(params={"ttl_seconds": -5}), at=CA)
    assert minter.calls[0][2] == STREAM_CAPABILITY_DEFAULT_TTL


# ---- defer / no-wiring ---------------------------------------------------------------------------

def test_no_verified_enc_key_defers_to_seal_task():
    ex, minter, gate, deliverer, state = _exec(actant=True, deliver_ok=False)
    r = ex.execute(_req(), at=CA)
    assert r.status is ExecStatus.IN_PROGRESS
    assert len(state.seal_tasks) == 1
    assert state.seal_tasks[0]["tier"] == "stream_capability"
    assert minter.calls                                          # the mint happened; only the seal deferred


def test_delivery_error_falls_back_to_seal():
    class _Boom:
        def try_deliver(self, *a):
            raise RuntimeError("chain read failed")
    ex, minter, gate, deliverer, state = _exec(actant=True, deliverer=_Boom())
    r = ex.execute(_req(), at=CA)
    assert r.status is ExecStatus.IN_PROGRESS and len(state.seal_tasks) == 1


def test_no_minter_wired_routes_to_human():
    # a deployment with no capability key configured: the seams stay None -> ROUTE, never a crash.
    state = InMemoryStateBook()
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=_Granter(), state=state, configurator_addr=CUSTODIAN)
    r = ex.execute(_req(), at=CA)
    assert r.status is ExecStatus.ROUTE
    assert "not configured" in r.reason and state.seal_tasks == []


def test_no_gate_wired_routes_even_with_minter():
    # a minter without a gate is unsafe -> ROUTE (never mint without the ACL wall).
    state = InMemoryStateBook()
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=_Granter(), state=state, configurator_addr=CUSTODIAN,
                  capability_minter=_Minter())      # no actant_gate
    r = ex.execute(_req(), at=CA)
    assert r.status is ExecStatus.ROUTE


# ---- decide: AUTO only with an allow-rule AND SUPPORTED_KINDS membership --------------------------

def test_decide_auto_requires_allow_rule():
    d = decide(_req(), [], today=TODAY, supported_kinds=SUPPORTED_KINDS)  # no rule
    assert d.outcome is Outcome.ROUTE and d.rule_uuid is None


def test_decide_auto_with_allow_rule():
    rule = build_policy("stream_capability", STREAMER, effect="allow", created_at=TODAY)
    d = decide(_req(), [rule], today=TODAY, supported_kinds=SUPPORTED_KINDS)
    assert d.outcome is Outcome.AUTO and d.rule_uuid is not None


def test_decide_routes_when_supported_but_not_in_this_services_kinds():
    # allow-rule matches, but if the running service doesn't list stream_capability as supported -> ROUTE
    rule = build_policy("stream_capability", STREAMER, effect="allow", created_at=TODAY)
    d = decide(_req(), [rule], today=TODAY, supported_kinds=frozenset({"grant_balance"}))
    assert d.outcome is Outcome.ROUTE and "not auto-supported" in d.reason


def test_decide_reject_rule_wins():
    rule = build_policy("stream_capability", STREAMER, effect="reject", created_at=TODAY)
    d = decide(_req(), [rule], today=TODAY, supported_kinds=SUPPORTED_KINDS)
    assert d.outcome is Outcome.REJECT


def test_stream_capability_is_supported_and_delegable():
    assert "stream_capability" in SUPPORTED_KINDS
    from physical.policy import NON_DELEGABLE_KINDS
    assert "stream_capability" not in NON_DELEGABLE_KINDS
