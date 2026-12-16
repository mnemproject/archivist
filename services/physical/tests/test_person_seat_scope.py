"""N7: a person's seat covers only the person's own namespace `parann/<archive>/<slug>/`, and `create_namespace`
is matched by NO standing rule (docs/design/archive-setup-and-local-custodian.md §3A.1 to §3A.2, row N7).

The seat is an actant on the person's own namespace channel. A write (a book placed there) is allowed only when the
requester is an actant of THAT namespace's own channel (`physical.policy.placement_refusal`), so the parent
`parann/<archive>/`, a sibling and a child of an ancestor are all refused. Standing rules never create the
namespace: a rule that did would put `create_namespace` on the allow list (refused at build and at match).
Addresses and names are invented."""
from __future__ import annotations

import copy

import pytest

from physical.policy import NON_DELEGABLE_KINDS, is_non_delegable, placement_refusal
from physical.requests import REQUEST_KINDS
from physical.standing_rules import (STANDING_MAY, build_book_delegation, match_book_delegation, standing_rule_problem)

ANA = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"        # real-shaped ss58 addresses, invented use
BOB = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
CUSTODIAN = "5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy"
PARENT, ANA_NS, BOB_NS = "/parann/demo-archive", "/parann/demo-archive/ana", "/parann/demo-archive/bob"
CH = {PARENT: 11, ANA_NS: 12, BOB_NS: 13, "/parann": 10, ANA_NS + "/raw": 14}
#: who is an actant of each namespace's OWN channel: Ana holds only her own seat; the custodian holds the parents.
ACTANTS = {CH["/parann"]: [CUSTODIAN], CH[PARENT]: [CUSTODIAN], CH[ANA_NS]: [ANA, CUSTODIAN],
           CH[BOB_NS]: [BOB, CUSTODIAN], CH[ANA_NS + "/raw"]: [CUSTODIAN]}


def write_refusal(path, who=ANA, *, kind="person", actants=None):
    ch = CH[path]
    return placement_refusal(ch, who, None, holder_kind=kind, actants=ACTANTS[ch] if actants is None else actants)


# ---- the seat covers the own namespace and nothing else --------------------------------------------------------------

def test_the_seat_places_into_the_own_namespace():
    assert write_refusal(ANA_NS) is None


@pytest.mark.parametrize("path", [PARENT, "/parann"])
def test_a_write_to_the_parent_or_above_is_refused(path):
    why = write_refusal(path)
    assert why is not None and "not an actant" in why and "custodian" in why


def test_a_write_to_a_sibling_is_refused():
    why = write_refusal(BOB_NS)
    assert why is not None and "not an actant" in why


def test_the_siblings_own_seat_is_symmetric():
    assert write_refusal(BOB_NS, BOB) is None
    assert write_refusal(ANA_NS, BOB) is not None and write_refusal(PARENT, BOB) is not None


def test_a_child_below_the_own_namespace_is_a_new_namespace_with_its_own_seat():
    """§3A.4: a deeper path is its own namespace (its own channel) and needs its own approval; the own seat does not
    reach it."""
    assert write_refusal(ANA_NS + "/raw") is not None


def test_an_ancestor_seat_does_not_reach_a_child():
    """Only the namespace's OWN channel counts: an actant of the parent (the custodian) is routed on the child, and a
    person listed on the parent's channel only is not placed in the own namespace."""
    assert write_refusal(ANA_NS, ANA, actants=ACTANTS[CH[PARENT]]) is not None
    assert write_refusal(ANA_NS + "/raw", CUSTODIAN, actants=ACTANTS[CH[ANA_NS]][:1]) is not None


def test_a_seat_that_cannot_be_read_covers_nothing():
    why = write_refusal(ANA_NS, actants=RuntimeError("down"))
    assert why is not None and "could not be read from the chain (down)" in why
    why = write_refusal(ANA_NS, actants=ANA)                  # a bare string is not an actant set
    assert why is not None and "could not be read from the chain" in why
    assert placement_refusal(CH[ANA_NS], ANA, None, holder_kind="person", actants=None) is not None


@pytest.mark.parametrize("kind", ["agent", None, "team"])
def test_an_agent_holding_the_address_is_not_placed_even_in_the_own_namespace(kind):
    assert write_refusal(ANA_NS, kind=kind) is not None


def test_a_listener_is_not_a_writer():
    assert write_refusal(ANA_NS, actants=[CUSTODIAN]) is not None


# ---- create_namespace is matched by no standing rule ----------------------------------------------------------------

NOW = "2026-12-20T09:00:00Z"


def _rule(**over):
    kw = dict(parent=PARENT, grantee=ANA, may=["create_book"], limits={"per_day": 5, "total": 20},
              effective_at="2026-12-15T09:00:00Z", valid_until="2027-03-01", created_by=CUSTODIAN,
              created_at="2026-12-14T09:00:00Z", confirmed_with={"method": "authenticator",
                                                                 "verified_at": "2026-12-14T08:59:00Z"},
              max_depth=2, name_pattern="*", purposes=["code", "data"])
    kw.update(over)
    return build_book_delegation(**kw)


def _facts(rule):
    ns = {p: {"status": "active", "channel": CH[p], "actants": ACTANTS[CH[p]] + [ANA]} for p in CH}
    return {"directory_status": "active", "holder_kind": "person", "namespaces": ns,
            "usage": {rule["uuid"]: {"today": 0, "total": 0}}}


def _create_ns(path, **over):
    r = {"kind": "create_namespace", "requester": ANA, "target": path.rsplit("/", 1)[1], "status": "pending",
         "params": {"namespace": path}}
    r.update(over)
    return r


def test_the_door_opens_for_the_covered_book_so_the_refusals_below_mean_something():
    r = _rule()
    book = {"kind": "create_book", "requester": ANA, "target": "notes", "status": "pending",
            "params": {"namespace": ANA_NS, "purpose": "code"}}
    assert match_book_delegation([r], book, now=NOW, facts=_facts(r)).rule is not None


@pytest.mark.parametrize("path", [ANA_NS, BOB_NS, PARENT, PARENT + "/new-person", "/parann", ANA_NS + "/raw"])
@pytest.mark.parametrize("may", [["create_book"], ["join_seat"], ["create_book", "join_seat"]])
def test_no_standing_rule_matches_a_create_namespace_for_a_person_folder(path, may):
    r = _rule(may=may, **({"max_depth": None, "name_pattern": None, "purposes": None} if may == ["join_seat"] else {}))
    m = match_book_delegation([r], _create_ns(path), now=NOW, facts=_facts(r))
    assert m.rule is None and m.reason


def test_a_hand_edited_rule_that_adds_create_namespace_never_matches():
    r = _rule()
    forged = copy.deepcopy(r)
    forged["may"] = ["create_book", "create_namespace"]
    assert "create_namespace" in standing_rule_problem(forged)
    m = match_book_delegation([forged], _create_ns(ANA_NS), now=NOW, facts=_facts(r))
    assert m.rule is None


def test_the_builder_refuses_create_namespace_in_may():
    with pytest.raises(ValueError, match="create_namespace is never delegable"):
        _rule(may=["create_namespace"])


def test_the_allow_list_and_the_wall_hold_for_the_person_folder():
    assert "create_namespace" not in STANDING_MAY and "create_namespace" in NON_DELEGABLE_KINDS
    assert "create_namespace" in REQUEST_KINDS
    assert is_non_delegable(_create_ns(ANA_NS))


def test_the_rule_set_cannot_cover_a_person_folder_even_with_every_rule_present():
    """Several rules at once (a book rule for the parent, a seat rule for the person): still no match."""
    rules = [_rule(), _rule(grantee=BOB, parent=PARENT), _rule(may=["join_seat"], max_depth=None, name_pattern=None,
                                                                purposes=None)]
    facts = _facts(rules[0])
    facts["usage"] = {x["uuid"]: {"today": 0, "total": 0} for x in rules}
    assert match_book_delegation(rules, _create_ns(ANA_NS), now=NOW, facts=facts).rule is None
