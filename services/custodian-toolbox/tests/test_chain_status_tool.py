"""chain_status: the three states, the genesis verdict, and the two things a caller may not stamp.

Every test drives an INJECTED `connect` seam — a fake node that records the JSON-RPC methods asked of it.
Nothing here dials anything, and `live_chain_reader` (the only live wiring) is never called. What this
suite therefore CANNOT establish is that a real substrate node answers these six methods in these shapes;
that is checked against the live tenant, and the seam is shaped as `rpc_request(method, params)` precisely
because that is the surface `ops/infra-probe.py` and `ops/operator-status.py` already drive live.
"""
import pytest

from custodian_toolbox import ToolContext, dispatch
from custodian_toolbox.tools import chain_status as cs

GENESIS = "0x5f1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f8"
OTHER_GENESIS = "0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
RPC = "ws://10.0.0.3:9944"


class FakeNode:
    """The one surface the tool needs: `rpc_request(method, params) -> {"result": ...}`."""

    def __init__(self, *, best=1042, finalized=1040, genesis=GENESIS, chain="mnemchain",
                 spec_version=105, health=None, version="0.1.0-abc", fail_on=()):
        self.best, self.finalized, self.genesis = best, finalized, genesis
        self.chain, self.spec_version, self.version = chain, spec_version, version
        self.health = {"peers": 3, "isSyncing": False, "shouldHavePeers": True} if health is None else health
        self.fail_on = set(fail_on)
        self.asked: list[tuple] = []

    def rpc_request(self, method, params):
        self.asked.append((method, tuple(params)))
        if method in self.fail_on:
            raise RuntimeError(f"{method} is not exposed")
        if method == "chain_getHeader":
            n = self.finalized if params and params[0] == "0xfinalhash" else self.best
            return {"result": {"number": hex(n)}}
        if method == "chain_getFinalizedHead":
            return {"result": "0xfinalhash"}
        if method == "system_chain":
            return {"result": self.chain}
        if method == "state_getRuntimeVersion":
            return {"result": {"specName": "metarium", "specVersion": self.spec_version}}
        if method == "chain_getBlockHash":
            return {"result": self.genesis}
        if method == "system_health":
            return {"result": self.health}
        if method == "system_version":
            return {"result": self.version}
        raise AssertionError(f"unexpected rpc method {method!r}")


def connect_to(node):
    def _connect(rpc, timeout):  # noqa: ARG001
        return node

    return _connect


def refusing(exc):
    def _connect(rpc, timeout):  # noqa: ARG001
        raise exc

    return _connect


# ---- the ANSWERED state -----------------------------------------------------------------


def test_a_reachable_node_reports_best_finalized_and_the_gap_between_them():
    """The gap is the point of the reading — a best block that climbs while finality stands still is the
    one cheap signal that the chain is unhealthy, and it is not derivable from either number alone."""
    out = cs.chain_status(rpc=RPC, connect=connect_to(FakeNode(best=1042, finalized=1040)),
                          expect_genesis=GENESIS, now=lambda: "2026-08-13T00:00:00+00:00")
    assert out["state"] == "answered" and out["reachable"] is True
    assert out["best_block"] == 1042 and out["finalized_block"] == 1040
    assert out["finality_lag"] == 2
    assert "2 block(s) behind" in out["statement"]


def test_it_reports_chain_name_runtime_spec_version_and_health():
    out = cs.chain_status(rpc=RPC, connect=connect_to(FakeNode()), expect_genesis=GENESIS)
    assert out["chain"] == "mnemchain"
    assert out["spec_name"] == "metarium" and out["spec_version"] == 105
    assert out["peers"] == 3 and out["is_syncing"] is False and out["should_have_peers"] is True
    assert out["node_version"] == "0.1.0-abc"


def test_a_header_number_that_is_already_an_int_is_read_too():
    """Some nodes hand back an int rather than a hex string. Both must produce a number; neither may
    produce the 0 that reads as a chain at genesis."""
    node = FakeNode()
    node.rpc_request = lambda m, p: (  # noqa: ARG005
        {"result": {"number": 7}} if m == "chain_getHeader" else
        {"result": "0xh"} if m == "chain_getFinalizedHead" else
        {"result": GENESIS} if m == "chain_getBlockHash" else {"result": {}})
    out = cs.chain_status(rpc=RPC, connect=connect_to(node), expect_genesis=GENESIS)
    assert out["best_block"] == 7 and out["finalized_block"] == 7


@pytest.mark.parametrize("number", [None, "", "not a number", "0xzz", {}, [], True])
def test_a_height_that_cannot_be_read_is_None_and_never_the_number_zero(number):
    """`_int_from_hex`'s fallback is the one place a zero could be MANUFACTURED rather than read. Every
    other honesty rule on this reading is about not rendering a height that was not read; a parser that
    answered 0 for a header it could not understand would defeat all of them at once, from inside an
    `answered` result where nothing looks wrong. Caught as a mutation survivor, so it is pinned here.

    `True` is in the list because `bool` is an `int` in Python: without the explicit guard, a header number
    of `true` would parse as block 1."""
    assert cs._int_from_hex(number) is None


def test_a_node_whose_header_is_unreadable_reports_no_height_rather_than_zero():
    """The same property one level up, where an operator would see it: an `answered` reading with an
    unparseable height must say the height is unknown, not that the chain is at genesis."""
    node = FakeNode()
    node.rpc_request = lambda m, p: (  # noqa: ARG005
        {"result": {"number": "garbage"}} if m == "chain_getHeader" else
        {"result": "0xh"} if m == "chain_getFinalizedHead" else
        {"result": GENESIS} if m == "chain_getBlockHash" else {"result": {}})
    out = cs.chain_status(rpc=RPC, connect=connect_to(node), expect_genesis=GENESIS)
    assert out["best_block"] is None and out["finalized_block"] is None
    assert out["finality_lag"] is None


def test_health_is_best_effort_and_its_absence_is_None_never_zero():
    """A node with `system_health` unexposed has still answered everything that matters. Dropping the
    whole reading would be dishonest — and so would reporting `peers: 0`, which reads as an isolated node."""
    out = cs.chain_status(rpc=RPC, connect=connect_to(FakeNode(fail_on=("system_health", "system_version"))),
                          expect_genesis=GENESIS)
    assert out["state"] == "answered" and out["best_block"] == 1042
    assert out["peers"] is None and out["is_syncing"] is None and out["node_version"] is None


def test_a_core_read_that_fails_is_unreachable_not_a_partial_answer():
    """`system_health` is optional; the height/identity reads are not. A node that cannot answer them has
    not told us what block we are on, and half a reading rendered as a reading is the false all-clear."""
    out = cs.chain_status(rpc=RPC, connect=connect_to(FakeNode(fail_on=("chain_getFinalizedHead",))),
                          expect_genesis=GENESIS)
    assert out["state"] == "unreachable" and out["reachable"] is False
    assert "best_block" not in out


# ---- the GENESIS verdict ----------------------------------------------------------------


def test_a_matching_genesis_is_a_verdict_not_a_field():
    out = cs.chain_status(rpc=RPC, connect=connect_to(FakeNode(genesis=GENESIS)), expect_genesis=GENESIS)
    assert out["genesis_matches"] is True and out["genesis_mismatch"] is False
    assert "genesis matches" in out["statement"]


def test_a_mismatched_genesis_says_this_is_not_this_tenants_chain_and_says_both_hashes():
    """The node is UP and answering, so nothing else on the reading looks wrong — which is exactly why
    this must be loud. A different genesis means every channel id and book uuid belongs to another chain."""
    out = cs.chain_status(rpc=RPC, connect=connect_to(FakeNode(genesis=OTHER_GENESIS)),
                          expect_genesis=GENESIS)
    assert out["state"] == "answered" and out["reachable"] is True   # it answered; the answer is wrong
    assert out["genesis_matches"] is False and out["genesis_mismatch"] is True
    assert out["genesis"] == OTHER_GENESIS and out["expected_genesis"] == GENESIS
    assert "NOT THE CHAIN THIS TENANT IS CONFIGURED FOR" in out["statement"]
    assert OTHER_GENESIS in out["statement"] and GENESIS in out["statement"]


def test_genesis_comparison_is_case_insensitive():
    out = cs.chain_status(rpc=RPC, connect=connect_to(FakeNode(genesis=GENESIS.upper())),
                          expect_genesis=GENESIS)
    assert out["genesis_matches"] is True


def test_no_configured_genesis_is_None_never_a_quiet_true():
    """A tenant with no MNEM_CHAIN_GENESIS gets an UNCHECKED reading, and the statement says so. Reporting
    a match nobody asked for would be the console asserting a fact it has no evidence for."""
    out = cs.chain_status(rpc=RPC, connect=connect_to(FakeNode()), expect_genesis="")
    assert out["genesis_matches"] is None and out["genesis_mismatch"] is False
    assert "NOT confirmed" in out["statement"] and "MNEM_CHAIN_GENESIS" in out["statement"]


# ---- the UNREACHABLE state --------------------------------------------------------------


def test_an_unreachable_node_names_the_address_and_shows_no_block_number():
    """Never `0`, never `—`. A rendered zero reads as "the chain is at genesis"; the absence of the key
    makes that unrenderable rather than merely discouraged."""
    out = cs.chain_status(rpc=RPC, connect=refusing(OSError("connection refused")), expect_genesis=GENESIS)
    assert out["state"] == "unreachable" and out["reachable"] is False
    assert out["rpc"] == RPC and RPC in out["statement"]
    assert "not a chain at block zero" in out["statement"]
    for absent in ("best_block", "finalized_block", "finality_lag", "genesis", "peers"):
        assert absent not in out, absent


def test_an_unreachable_node_is_a_200_shaped_answer_not_a_raise():
    """Every other tool treats a dead chain as an error. This one was ASKED whether the chain is up, so
    "it is not" is the result — a raise would put it behind a transport error that reads as a broken console."""
    out = cs.chain_status(rpc=RPC, connect=refusing(ConnectionRefusedError("nope")), expect_genesis=GENESIS)
    assert isinstance(out, dict) and out["reading"] == "chain_status"


def test_a_timeout_says_it_timed_out_and_for_how_long():
    out = cs.chain_status(rpc=RPC, connect=refusing(TimeoutError("read timed out")),
                          expect_genesis=GENESIS, timeout=10.0)
    assert out["timed_out"] is True
    assert "timed out after 10s" in out["statement"]


def test_a_refusal_is_not_reported_as_a_timeout():
    """Different next moves: a timeout says the node may be alive and wedged, a refusal says nothing is
    listening on that address."""
    out = cs.chain_status(rpc=RPC, connect=refusing(ConnectionRefusedError("connection refused")),
                          expect_genesis=GENESIS)
    assert out["timed_out"] is False
    assert "ConnectionRefusedError" in out["error"]


# ---- the NOT_CONFIGURED state -----------------------------------------------------------


def test_no_rpc_is_a_different_sentence_from_a_node_that_is_down():
    """"Never wired" and "down" are different deployments in different states, and the operator's next
    action differs. They must not collapse into one message."""
    unset = cs.chain_status(rpc="", connect=refusing(AssertionError("must not dial")),
                            expect_genesis=GENESIS)
    down = cs.chain_status(rpc=RPC, connect=refusing(OSError("down")), expect_genesis=GENESIS)
    assert unset["state"] == "not_configured" and down["state"] == "unreachable"
    assert "no chain RPC configured" in unset["statement"]
    assert unset["statement"] != down["statement"]


def test_an_unconfigured_deployment_dials_nothing():
    """The `connect` seam raises if touched — proving the refusal happens before any connection attempt,
    not after one that failed for a different reason."""
    out = cs.chain_status(rpc="   ", connect=refusing(AssertionError("must not dial")), expect_genesis="")
    assert out["state"] == "not_configured" and out["rpc"] == ""


# ---- the reading's identity, shared by all three states ---------------------------------


@pytest.mark.parametrize("kwargs,state", [
    ({"rpc": ""}, "not_configured"),
    ({"rpc": RPC}, "unreachable"),
])
def test_every_state_carries_the_reading_token_the_rpc_and_a_statement(kwargs, state):
    out = cs.chain_status(connect=refusing(OSError("x")), expect_genesis=GENESIS, **kwargs)
    assert out["state"] == state
    assert out["reading"] == "chain_status"
    assert out["reachable"] is False
    assert out["statement"] and isinstance(out["statement"], str)
    assert "checked_at" in out and out["rpc"] == kwargs["rpc"]


def test_answered_carries_them_too():
    out = cs.chain_status(rpc=RPC, connect=connect_to(FakeNode()), expect_genesis=GENESIS)
    assert out["reading"] == "chain_status" and out["rpc"] == RPC and out["statement"]


# ---- the dispatched tool ----------------------------------------------------------------


class _Cfg:
    def __init__(self, rpc):
        self.rpc = rpc


def test_the_tool_is_registered_and_reads_the_rpc_from_the_hands_own_config(monkeypatch):
    node = FakeNode()
    monkeypatch.setattr(cs, "live_chain_reader", lambda rpc, timeout: node)  # noqa: ARG005
    ctx = ToolContext(chain=None, signer=None, stack=None, config=_Cfg(RPC))
    out = dispatch("chain_status", ctx, {"expect_genesis": GENESIS})
    assert out["state"] == "answered" and out["rpc"] == RPC and out["genesis_matches"] is True


def test_a_hand_with_no_MNEM_RPC_dispatches_to_not_configured(monkeypatch):
    monkeypatch.setattr(cs, "live_chain_reader",
                        lambda rpc, timeout: (_ for _ in ()).throw(AssertionError("must not dial")))
    ctx = ToolContext(chain=None, signer=None, stack=None, config=_Cfg(""))
    assert dispatch("chain_status", ctx, {})["state"] == "not_configured"


def test_the_tool_needs_no_signer_and_no_stack():
    """A status read is read-only. It must be callable from a context that resolved no secret and opened
    no signing connection — that is what lets the console ask it on a hand that is not armed."""
    ctx = ToolContext(chain=None, signer=None, stack=None, config=_Cfg(""))
    assert dispatch("chain_status", ctx, {})["reachable"] is False


@pytest.mark.parametrize("param", ["rpc", "checked_at", "state", "reachable", "statement"])
def test_the_caller_may_not_stamp_the_address_the_moment_or_the_verdict(param):
    """`rpc` is the sharpest of these: accepting a caller-named address would turn a status read into an
    arbitrary outbound connection from inside the tenant's VPC."""
    ctx = ToolContext(chain=None, signer=None, stack=None, config=_Cfg(RPC))
    with pytest.raises(ValueError) as ei:
        dispatch("chain_status", ctx, {param: "x"})
    assert param in str(ei.value)


def test_the_timeout_is_well_under_the_sessions_foreground_read_budget():
    """The ladder must fire innermost-first: this read, then the session's 30s, then the BFF. A tool
    budget at or above the caller's turns a slow node into a transport fault with nothing to say."""
    assert 0 < cs.CHAIN_READ_TIMEOUT_S <= 15.0
