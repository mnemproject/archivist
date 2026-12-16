"""B1 (docs/organization-build-plan.md, decided 2026-12-07): agents may report to other agents of the SAME person,
across that person's machines. `reports_to` on an agent record; `resolve_chain` follows it to the person.

The refusals, each with the test that fails if it is removed: a cycle, a chain deeper than MAX_REPORT_DEPTH, a
dangling supervisor (and a machine's address as one), a retired supervisor (and one on a retired machine), a
supervisor of ANOTHER person, an ambiguous supervisor. Accepted: a supervisor on another machine of the same
person, the person itself, and a supervisor filed in the same bundle. Accountability stays flat: `responsible`
is the person for every agent, and `identities_of` does not follow the chain."""
import hashlib

import pytest

from content.archiver import Archiver
from content.crypto import generate_key
from content.databook import Databook
from content.directory_machine import (AGENT_IDENTITY_LOCAL_TYPE, AGENT_IDENTITY_YTYPE, MAX_REPORT_DEPTH, Chain,
                                      ChainError, agent_path, broken_chains, build_agent_identity,
                                      build_machine, build_machine_bundle, chain_refusal, check_new_agent,
                                      directory_records, file_agent_identity, file_machine, filing_order,
                                      identities_of, person_records, read_machine_bundle, resolve_chain,
                                      retire_machine)
from content.store import ContentStore, LocalDirBackend

from test_databook import ChainedMnembook

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
T0, T1, T2 = "2026-12-06T10:00:00Z", "2026-12-06T11:00:00Z", "2026-12-06T12:00:00Z"
FP = "9f" * 32
NONCE = "0123456789abcdef" * 2


def addr(n: int) -> str:
    """A valid prefix-42 ss58 for the 32-byte key made from `n`."""
    body = bytes([42]) + hashlib.sha256(f"key-{n}".encode()).digest()
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    v, out = int.from_bytes(raw, "big"), ""
    while v:
        v, r = divmod(v, 58)
        out = _B58[r] + out
    return out


ALICE, BOB = addr(1), addr(2)
STUDIO, LAPTOP, BOB_MAC = addr(10), addr(11), addr(12)
A, B, C, D = addr(21), addr(22), addr(23), addr(24)
BOBS_AGENT = addr(30)


def machine(person=ALICE, name="studio", address=STUDIO, **kw):
    kw.setdefault("joined_at", T0)
    st = "retired" if kw.get("status") == "retired" else "active"
    return build_machine(person, name, addresses=[{"address": address, "status": st, "added_at": kw["joined_at"]}],
                         spec={"os": "macOS"}, fingerprint=FP, **kw)


def agent(name, address, *, on="studio", person=ALICE, reports_to=None, **kw):
    kw.setdefault("environment", "claude-code")
    kw.setdefault("created_at", T0)
    return build_agent_identity(person, on, name, address=address, responsible=person, reports_to=reports_to, **kw)


def base():
    """Alice with a studio and a laptop; Bob with a Mac."""
    return [machine(), machine(name="laptop", address=LAPTOP), machine(BOB, "mac", BOB_MAC)]


# ---- the record ----------------------------------------------------------------------------------------------

def test_reports_to_is_optional_and_absent_by_default():
    assert "reports_to" not in agent("a", A)
    assert agent("a", A, reports_to=B)["reports_to"] == B
    assert agent("a", A, reports_to=ALICE)["reports_to"] == ALICE


def test_reports_to_shape_and_self():
    with pytest.raises(ValueError, match="prefix-42"):
        agent("a", A, reports_to="not-an-address")
    with pytest.raises(ValueError, match="itself"):
        agent("a", A, reports_to=A)


def test_the_type_carries_reports_to_and_its_version_moved():
    assert AGENT_IDENTITY_LOCAL_TYPE["$version"] == "1.2.0"
    props = AGENT_IDENTITY_LOCAL_TYPE["schema"]["properties"]
    assert "reports_to" in props and "reports_to" not in AGENT_IDENTITY_LOCAL_TYPE["schema"]["required"]
    assert props["responsible"]          # accountability stays flat: still there, still required
    assert "responsible" in AGENT_IDENTITY_LOCAL_TYPE["schema"]["required"]


def test_responsible_is_still_the_person_whatever_the_chain():
    with pytest.raises(ValueError, match="responsible"):
        build_agent_identity(ALICE, "studio", "a", address=A, environment="claude-code", responsible=B,
                             created_at=T0, reports_to=B)


# ---- resolve_chain ------------------------------------------------------------------------------------------

def test_an_agent_with_no_reports_to_ends_at_the_person():
    ch = resolve_chain(base() + [agent("a", A)], A)
    assert isinstance(ch, Chain) and ch.person == ALICE and ch.depth == 1 and ch.supervisors == ()


def test_reporting_to_the_person_explicitly_is_the_same():
    ch = resolve_chain(base() + [agent("a", A, reports_to=ALICE)], A)
    assert ch.depth == 1 and ch.person == ALICE


def test_a_supervisor_on_ANOTHER_MACHINE_of_the_same_person_is_accepted():
    recs = base() + [agent("top", A, on="studio"), agent("worker", B, on="laptop", reports_to=A)]
    ch = resolve_chain(recs, B)
    assert ch.person == ALICE and ch.addresses == (B, A) and ch.supervisors[0]["agent"] == "top"


def test_a_three_deep_chain_across_machines_resolves_in_order():
    recs = base() + [agent("a", A, on="studio"), agent("b", B, on="laptop", reports_to=A),
                     agent("c", C, on="studio", reports_to=B)]
    assert resolve_chain(recs, C).addresses == (C, B, A)


def test_depth_at_the_limit_resolves_and_one_more_is_refused():
    addrs = [addr(100 + i) for i in range(MAX_REPORT_DEPTH + 1)]
    recs = base() + [agent(f"n{i}", addrs[i], reports_to=addrs[i - 1] if i else None)
                     for i in range(MAX_REPORT_DEPTH + 1)]
    assert resolve_chain(recs, addrs[MAX_REPORT_DEPTH - 1]).depth == MAX_REPORT_DEPTH
    with pytest.raises(ChainError, match="deeper than"):
        resolve_chain(recs, addrs[MAX_REPORT_DEPTH])


def test_max_depth_cannot_be_raised_by_a_caller():
    for bad in (0, MAX_REPORT_DEPTH + 1, "8", None, True):
        with pytest.raises(ChainError, match="max_depth"):
            resolve_chain(base() + [agent("a", A)], A, max_depth=bad)
    with pytest.raises(ChainError, match="deeper than 1"):
        resolve_chain(base() + [agent("a", A), agent("b", B, reports_to=A)], B, max_depth=1)


def test_a_two_agent_cycle_is_refused():
    recs = base() + [agent("a", A, reports_to=B), agent("b", B, reports_to=A)]
    with pytest.raises(ChainError, match="cycle"):
        resolve_chain(recs, A)


def test_a_cycle_that_does_not_include_the_asking_agent_is_refused():
    recs = base() + [agent("a", A, reports_to=B), agent("b", B, reports_to=C), agent("c", C, reports_to=B)]
    with pytest.raises(ChainError, match="cycle"):
        resolve_chain(recs, A)


def test_a_record_that_reports_to_itself_is_refused_even_hand_made():
    rec = agent("a", A)
    rec["reports_to"] = A                       # not through the builder
    with pytest.raises(ChainError, match="cycle"):
        resolve_chain(base() + [rec], A)


def test_a_dangling_supervisor_is_refused():
    with pytest.raises(ChainError, match="dangling"):
        resolve_chain(base() + [agent("a", A, reports_to=B)], A)


def test_a_machines_address_is_not_a_supervisor():
    with pytest.raises(ChainError, match="dangling"):
        resolve_chain(base() + [agent("a", A, reports_to=LAPTOP)], A)


def test_a_retired_supervisor_is_refused():
    recs = base() + [agent("top", B, status="retired", retired_at=T1), agent("a", A, reports_to=B)]
    with pytest.raises(ChainError, match="retired"):
        resolve_chain(recs, A)


def test_a_supervisor_on_a_retired_machine_is_refused():
    recs = [machine(), machine(name="laptop", address=LAPTOP, status="retired", retired_at=T1),
            agent("top", B, on="laptop"), agent("a", A, on="studio", reports_to=B)]
    with pytest.raises(ChainError, match="machine that is 'retired'"):
        resolve_chain(recs, A)


def test_a_retired_asking_agent_is_refused():
    with pytest.raises(ChainError, match="not active"):
        resolve_chain(base() + [agent("a", A, status="retired", retired_at=T1)], A)


def test_a_supervisor_of_ANOTHER_PERSON_is_refused():
    recs = base() + [agent("bobs", BOBS_AGENT, on="mac", person=BOB), agent("a", A, reports_to=BOBS_AGENT)]
    with pytest.raises(ChainError, match="another person"):
        resolve_chain(recs, A)


def test_a_chain_that_wanders_into_another_persons_agent_midway_is_refused():
    recs = base() + [agent("bobs", BOBS_AGENT, on="mac", person=BOB, reports_to=A),
                     agent("a", A, reports_to=ALICE), agent("c", C, reports_to=BOBS_AGENT)]
    with pytest.raises(ChainError, match="another person"):
        resolve_chain(recs, C)


def test_reporting_to_another_person_directly_is_refused():
    with pytest.raises(ChainError, match="dangling"):
        resolve_chain(base() + [agent("a", A, reports_to=BOB)], A)


def test_an_agent_the_directory_lists_twice_is_ambiguous():
    twin = agent("twin", A, on="laptop")
    with pytest.raises(ChainError, match="more than once"):
        resolve_chain(base() + [agent("a", A), twin], A)
    recs = base() + [agent("a", A, reports_to=B), agent("b", B), agent("b2", B, on="laptop")]
    with pytest.raises(ChainError, match="more than once"):
        resolve_chain(recs, A)


def test_an_agent_on_a_machine_the_directory_does_not_list_is_refused():
    with pytest.raises(ChainError, match="does not list"):
        resolve_chain([machine(), agent("a", A, on="nowhere")], A)


def test_an_unlisted_agent_and_unreadable_records_are_refused():
    with pytest.raises(ChainError, match="not an agent"):
        resolve_chain(base(), A)
    with pytest.raises(ChainError):
        resolve_chain(None, A)
    assert chain_refusal(None, A) and chain_refusal(base(), None) and chain_refusal("junk", A)


def test_chain_refusal_is_none_on_a_good_chain_and_never_raises():
    assert chain_refusal(base() + [agent("a", A)], A) is None
    assert "cycle" in chain_refusal(base() + [agent("a", A, reports_to=B), agent("b", B, reports_to=A)], A)


def test_the_person_field_must_agree_all_the_way_up():
    forged = agent("a", A, reports_to=B)
    top = agent("top", B)
    top["responsible"] = BOB                    # a record the builder would never make
    with pytest.raises(ChainError, match="not .*'s"):
        resolve_chain(base() + [forged, top], A)


# ---- check_new_agent (the filing wall) ---------------------------------------------------------------------

def test_filing_wall_accepts_a_cross_machine_supervisor_and_the_person():
    recs = base() + [agent("top", A, on="studio")]
    check_new_agent(recs, agent("w", B, on="laptop", reports_to=A))
    check_new_agent(recs, agent("w", B, on="laptop", reports_to=ALICE))
    check_new_agent(recs, agent("w", B, on="laptop"))


def test_filing_wall_refuses_dangling_and_cross_person_and_machine_supervisors():
    recs = base() + [agent("bobs", BOBS_AGENT, on="mac", person=BOB)]
    for up, why in ((C, "dangling"), (BOBS_AGENT, "another person"), (LAPTOP, "dangling"), (BOB, "dangling")):
        with pytest.raises(ValueError, match=why):
            check_new_agent(recs, agent("w", B, on="laptop", reports_to=up))


def test_filing_wall_refuses_a_retired_supervisor():
    recs = base() + [agent("top", A, status="retired", retired_at=T1)]
    with pytest.raises(ValueError, match="retired"):
        check_new_agent(recs, agent("w", B, reports_to=A))


def test_re_filing_an_agent_cannot_close_a_cycle():
    a, b = agent("a", A), agent("b", B, reports_to=A)
    check_new_agent(base() + [a, b], a)                                  # unchanged: fine
    with pytest.raises(ValueError, match="cycle"):
        check_new_agent(base() + [a, b], agent("a", A, reports_to=B))    # A → B → A


def test_re_filing_an_agent_cannot_push_those_below_it_past_the_limit():
    chain = [agent(f"n{i}", addr(200 + i), reports_to=addr(200 + i - 1) if i else None)
             for i in range(MAX_REPORT_DEPTH - 1)]                       # a chain of 7
    loose = agent("loose", addr(300))                                     # a lone agent
    below = agent("below", addr(301), reports_to=addr(300))               # one agent under `loose`
    recs = base() + chain + [loose, below]
    check_new_agent(recs, agent("loose", addr(300), reports_to=chain[-2]["address"]))   # 6 + 1 + 1 = 8: ok
    with pytest.raises(ChainError, match="would make a chain of 9"):
        check_new_agent(recs, agent("loose", addr(300), reports_to=chain[-1]["address"]))   # 7 + 1 + 1 = 9


def test_retiring_a_record_is_never_blocked_by_its_chain():
    top = agent("top", A, status="retired", retired_at=T1)
    w = agent("w", B, status="retired", retired_at=T1, reports_to=A)
    check_new_agent(base() + [top], w)                                    # supervisor already retired: still files


def test_an_agent_with_no_supervisor_needs_no_machine_record_in_the_wall():
    check_new_agent([], agent("a", A))                                    # as before supervision existed


# ---- the bundle ----------------------------------------------------------------------------------------------

def _entry(name, address, **kw):
    return {"agent": name, "address": address, "environment": "claude-code", "signature": "ab" * 64, **kw}


def _bundle(agents, records=None):
    return build_machine_bundle(ALICE, machine="laptop", addresses=[{"address": LAPTOP, "signature": "cd" * 64}],
                                spec={"os": "macOS"}, fingerprint=FP, nonce=NONCE, agents=agents,
                                directory_records=records)


def test_a_bundle_agent_may_report_to_another_in_the_same_bundle_or_to_one_on_another_machine():
    recs = [machine(), agent("top", A, on="studio")]
    out = _bundle([_entry("w1", B, reports_to=A), _entry("w2", C, reports_to=B), _entry("w3", D)], recs)
    by = {a["agent"]: a for a in out["agents"]}
    assert [by[n].get("reports_to") for n in ("w1", "w2", "w3")] == [A, B, None]
    assert "reports_to" not in by["w3"]                            # absent stays absent in the bytes


def test_a_bundle_agent_reporting_to_the_person_is_fine():
    _bundle([_entry("w1", B, reports_to=ALICE)], [machine()])


def test_a_bundle_refuses_a_cycle_inside_it():
    with pytest.raises(ValueError, match="cycle"):
        _bundle([_entry("w1", B, reports_to=C), _entry("w2", C, reports_to=B)], [machine()])


def test_a_bundle_refuses_a_dangling_or_cross_person_supervisor():
    with pytest.raises(ValueError, match="dangling"):
        _bundle([_entry("w1", B, reports_to=C)], [machine()])
    recs = [machine(), machine(BOB, "mac", BOB_MAC), agent("bobs", BOBS_AGENT, on="mac", person=BOB)]
    with pytest.raises(ValueError, match="another person"):
        _bundle([_entry("w1", B, reports_to=BOBS_AGENT)], recs)


def test_a_bundle_refuses_a_retired_supervisor_on_another_machine():
    recs = [machine(), agent("top", A, status="retired", retired_at=T1)]
    with pytest.raises(ValueError, match="retired"):
        _bundle([_entry("w1", B, reports_to=A)], recs)


def test_a_bundle_without_a_directory_checks_the_shape_only():
    out = _bundle([_entry("w1", B, reports_to=C)])                         # the room has no directory
    assert out["agents"][0]["reports_to"] == C
    with pytest.raises(ValueError, match="prefix-42"):
        _bundle([_entry("w1", B, reports_to="nope")])
    with pytest.raises(ValueError, match="itself"):
        _bundle([_entry("w1", B, reports_to=B)])
    with pytest.raises(ValueError, match="exactly"):
        _bundle([_entry("w1", B, boss=A)])


def test_a_bundle_read_back_still_walls_the_chain():
    import json
    from content.directory_machine import bundle_bytes, bundle_signing_message
    sig = lambda who, role="machine", name="laptop": hashlib.sha512(who.encode() + b"|" + bundle_signing_message(
        ALICE, who, name, NONCE, role)).hexdigest()
    bundle = build_machine_bundle(
        ALICE, machine="laptop", addresses=[{"address": LAPTOP, "signature": sig(LAPTOP)}], spec={"os": "macOS"},
        fingerprint=FP, nonce=NONCE, agents=[_entry("w1", B, signature=sig(B, "agent"), reports_to=A)])
    raw = bundle_bytes(bundle)
    ok = lambda a, m, s: s == hashlib.sha512(a.encode() + b"|" + m).hexdigest()
    top = [machine(), agent("top", A, on="studio")]
    assert read_machine_bundle(raw, person=ALICE, machine="laptop", verify=ok, directory_records=top)
    assert read_machine_bundle(raw, person=ALICE, machine="laptop", verify=ok, directory_records=[machine()]) is None
    assert json.loads(raw)["agents"][0]["reports_to"] == A


def test_filing_order_puts_a_supervisor_first_and_refuses_a_cycle():
    recs = [agent("c", C, reports_to=B), agent("b", B, reports_to=A), agent("a", A), agent("x", D)]
    order = [r["agent"] for r in filing_order(recs)]
    assert order.index("a") < order.index("b") < order.index("c")
    assert sorted(order) == ["a", "b", "c", "x"]
    with pytest.raises(ValueError, match="cycle"):
        filing_order([agent("a", A, reports_to=B), agent("b", B, reports_to=A)])


# ---- accountability stays flat -------------------------------------------------------------------------------

def test_the_seat_fan_out_does_not_follow_the_chain():
    """identities_of lists every active agent of an active machine, whatever it reports to — the chain neither
    adds an agent nor hides one (revocation of the person and machine retirement are unchanged)."""
    recs = base() + [agent("top", A), agent("w", B, on="laptop", reports_to=A),
                     agent("orphan", C, reports_to=D)]            # a dangling supervisor: still the person's agent
    assert identities_of(recs) == [STUDIO, LAPTOP, BOB_MAC, A, B, C]
    flat = [dict(r) for r in recs]
    for r in flat:
        r.pop("reports_to", None)
    assert identities_of(flat) == identities_of(recs)


def test_every_agent_in_a_chain_names_the_person_directly():
    recs = base() + [agent("top", A), agent("w", B, reports_to=A), agent("v", C, on="laptop", reports_to=B)]
    for r in recs:
        if r["ytype"] == AGENT_IDENTITY_YTYPE:
            assert r["responsible"] == ALICE == r["person"]


# ---- writers over a real Databook ----------------------------------------------------------------------------

@pytest.fixture()
def book(tmp_path):
    chain = ChainedMnembook()
    b = Databook(Archiver(ContentStore(LocalDirBackend(str(tmp_path))), chain),
                 channel_id=9, book_uuid="DIR", key=generate_key())
    b.chain = chain
    return b


def _file(book, rec):
    return file_agent_identity(book, rec, signer="s", committed_at=T0)


def test_the_writer_files_a_cross_machine_chain_and_reads_it_back(book):
    file_machine(book, machine(), signer="s", committed_at=T0)
    file_machine(book, machine(name="laptop", address=LAPTOP), signer="s", committed_at=T0)
    _file(book, agent("top", A, on="studio"))
    _file(book, agent("w", B, on="laptop", reports_to=A))
    stored = book.read_record(agent_path(ALICE, "laptop", "w"))
    assert stored["reports_to"] == A and stored["responsible"] == ALICE
    assert stored["ytype_version"] == "1.2.0"
    ch = resolve_chain(directory_records(book, addresses=[ALICE]), B)
    assert ch.addresses == (B, A)


def test_the_writer_refuses_a_bad_chain_and_files_nothing(book):
    file_machine(book, machine(), signer="s", committed_at=T0)
    head = book.chain.head
    with pytest.raises(ValueError, match="dangling"):
        _file(book, agent("w", B, reports_to=A))
    assert not book.has_path(agent_path(ALICE, "studio", "w")) and book.chain.head == head


def test_retiring_a_supervisors_machine_orphans_its_reports_and_re_filing_repairs_it(book):
    file_machine(book, machine(), signer="s", committed_at=T0)
    file_machine(book, machine(name="laptop", address=LAPTOP), signer="s", committed_at=T0)
    _file(book, agent("top", A, on="laptop"))
    _file(book, agent("w", B, on="studio", reports_to=A))
    assert broken_chains(person_records(book, ALICE), ALICE) == []
    retire_machine(book, ALICE, "laptop", retired_at=T1, signer="s", committed_at=T1)   # the retire is not blocked
    bad = broken_chains(person_records(book, ALICE), ALICE)
    assert [a for a, _ in bad] == [B] and "retired" in bad[0][1]
    assert sorted(identities_of(person_records(book, ALICE))) == sorted([STUDIO, B])  # flat; never the root
    _file(book, agent("w", B, on="studio", reports_to=ALICE))                          # re-point it at the person
    assert broken_chains(person_records(book, ALICE), ALICE) == []


def test_retire_keeps_reports_to_on_the_retired_record(book):
    file_machine(book, machine(), signer="s", committed_at=T0)
    _file(book, agent("top", A))
    _file(book, agent("w", B, reports_to=A))
    retire_machine(book, ALICE, "studio", retired_at=T1, signer="s", committed_at=T1)
    assert book.read_record(agent_path(ALICE, "studio", "w"))["reports_to"] == A


def test_the_bundle_lists_supervisors_first_so_filing_in_order_never_half_registers():
    out = _bundle([_entry("w2", C, reports_to=B), _entry("w1", B, reports_to=A), _entry("w0", A)])
    assert [a["agent"] for a in out["agents"]] == ["w0", "w1", "w2"]


def test_an_explicit_null_reports_to_in_a_bundle_is_the_same_as_absent():
    out = _bundle([_entry("w1", B, reports_to=None)])
    assert "reports_to" not in out["agents"][0]
