"""content.correspondence — the `domains` discovery scope, and the enumeration oracle it must not become.

D3c (docs/domain-management-build-plan.md §4). The custodian shares OFFERED APEXES. It must NOT publish a
list of free hosts: that is an enumeration oracle over other operators' deployments, the same class as the
reject-path oracle already tracked as an open issue. "Is this specific host free?" is answered once, for one
named host, by filing the `link_domain` and reading its refusal.

The requirement was "make that structural, not a comment: if your shape can express a host listing, it will
eventually emit one." So the tests below are about the SHAPE, in two halves, because closing either one alone
leaves the listing expressible:

  * NO FIELD a listing could ride in — the entry shape is `{apex}` and unknown keys are refused, so
    `available`, `taken`, `hosts`, `count` are all rejected rather than carried;
  * NO NESTING — a list is itself a listing. `[{apex: a.net}, {apex: x.a.net}, {apex: y.a.net}]` uses only
    the allowed field and publishes exactly the enumeration, so entries beneath another entry are refused.

Nothing here derives an expected value from the code under test: the refused shapes and the accepted ones are
written out literally.
"""
import pytest

from content.correspondence import (DISCOVERY_SCOPES, build_discovery_leaf, discovery_share,
                                    open_discovery_leaf, validate_shared)
from content.keywrap import generate_recipient_keypair

UUID = "d4e5f6a7-8b9c-4d0e-8f1a-2b3c4d5e6f70"
AT = "2026-08-10T12:00:00Z"
CREATED_AT = "2026-08-10T09:00:00Z"
OPERATOR = "5Operator"

APEXES = [{"apex": "mnembyte.net"}, {"apex": "mnemloops.com"}]


# ---- the scope exists and round-trips -------------------------------------------------------------------

def test_domains_is_a_scope_and_carries_apexes_end_to_end():
    """Without the scope this is a ValueError at `validate_shared`, so this test fails on plain main."""
    assert "domains" in DISCOVERY_SCOPES
    assert validate_shared("domains", APEXES) == [{"apex": "mnembyte.net"}, {"apex": "mnemloops.com"}]

    priv, pub = generate_recipient_keypair()
    leaf = build_discovery_leaf(request_uuid=UUID, scope="domains", shared=APEXES,
                                shared_at=AT, recipient_enc_pub=pub)
    opened = open_discovery_leaf(leaf, priv)
    assert opened["scope"] == "domains"
    assert opened["shared"] == [{"apex": "mnembyte.net"}, {"apex": "mnemloops.com"}]
    # the apexes are SEALED, like every other curated share — a public leaf that spelled out the custodian's
    # domain supply in the clear would be the dump the curation principle exists to prevent.
    assert "mnembyte.net" not in str({k: v for k, v in leaf.items() if k != "sealed"})


def test_a_domains_share_may_be_empty():
    """"I am offering you nothing" is a curation decision, exactly as for projects and books."""
    assert validate_shared("domains", []) == []


def test_a_domains_share_carries_no_project_uuid():
    """It answers a question about the authority's SUPPLY, not about one project."""
    with pytest.raises(ValueError, match="must not carry a project_uuid"):
        validate_shared("domains", APEXES, "9f2b1c30-0000-5000-8000-000000000001")
    # and `discovery_share` does not smuggle one onto the record either
    record = discovery_share(request_uuid=UUID, requester=OPERATOR, created_at=CREATED_AT,
                             scope="domains", shared=APEXES, shared_at=AT)
    assert "project_uuid" not in record


# ---- half one: no field a host listing could ride in ----------------------------------------------------

@pytest.mark.parametrize("entry", [
    {"apex": "mnembyte.net", "hosts": ["app", "beta"]},
    {"apex": "mnembyte.net", "available": ["app.mnembyte.net"]},
    {"apex": "mnembyte.net", "free_count": 42},
    {"apex": "mnembyte.net", "taken": ["app.mnembyte.net"]},
])
def test_no_availability_field_can_ride_on_a_domains_entry(entry):
    """Each of these is a host listing wearing a different name. The entry shape is `{apex}` and nothing
    else, so all four are refused as unknown fields rather than silently carried to the operator."""
    with pytest.raises(ValueError, match="unknown field"):
        validate_shared("domains", [entry])


def test_an_entry_needs_a_non_empty_apex():
    for bad in ([{}], [{"apex": ""}], [{"apex": 7}], ["mnembyte.net"]):
        with pytest.raises(ValueError):
            validate_shared("domains", bad)


def test_a_duplicated_apex_is_a_curation_slip():
    with pytest.raises(ValueError, match="more than once"):
        validate_shared("domains", [{"apex": "mnembyte.net"}, {"apex": "mnembyte.net"}])


# ---- half two: no nesting, because a list is itself a listing -------------------------------------------

def test_a_share_that_lists_names_UNDER_another_entry_is_refused():
    """THE oracle, expressed with only the allowed field. Every entry here is shaped exactly like a
    legitimate apex entry; what makes it an enumeration is the RELATIONSHIP between them — three names under
    one parent is "here is what exists under mnembyte.net", which is the disclosure §4 forbids."""
    listing = [{"apex": "mnembyte.net"}, {"apex": "app.mnembyte.net"}, {"apex": "beta.mnembyte.net"}]
    with pytest.raises(ValueError, match="host listing"):
        validate_shared("domains", listing)


def test_the_nesting_refusal_does_not_need_the_parent_to_come_first():
    """Ordering must not be an escape — a listing filed parent-last is the same listing."""
    with pytest.raises(ValueError, match="host listing"):
        validate_shared("domains", [{"apex": "app.mnembyte.net"}, {"apex": "mnembyte.net"}])


def test_unrelated_apexes_that_merely_SHARE_A_SUFFIX_STRING_are_fine():
    """The rule is about DNS containment, not string containment. `bytemnem.net` ends with the characters
    of `mnem.net` and is a different domain entirely; refusing it would be a bug, and accepting
    `x.mnem.net` alongside `mnem.net` would be the oracle. The dot is what separates the two cases."""
    assert len(validate_shared("domains", [{"apex": "mnem.net"}, {"apex": "bytemnem.net"}])) == 2
    with pytest.raises(ValueError, match="host listing"):
        validate_shared("domains", [{"apex": "mnem.net"}, {"apex": "x.mnem.net"}])


def test_the_leaf_builder_refuses_the_listing_too_and_not_only_the_validator():
    """The gate is on the path that SEALS AND DELIVERS, not merely on a helper a caller may skip. A refusal
    that only `validate_shared` raises would be a refusal the delivery path could route around."""
    _priv, pub = generate_recipient_keypair()
    listing = [{"apex": "mnembyte.net"}, {"apex": "app.mnembyte.net"}]
    with pytest.raises(ValueError, match="host listing"):
        build_discovery_leaf(request_uuid=UUID, scope="domains", shared=listing,
                             shared_at=AT, recipient_enc_pub=pub)
    with pytest.raises(ValueError, match="host listing"):
        discovery_share(request_uuid=UUID, requester=OPERATOR, created_at=CREATED_AT,
                        scope="domains", shared=listing, shared_at=AT)


def test_the_other_scopes_are_untouched_by_the_nesting_rule():
    """A projects share whose display names happen to look like nested hosts is not a domains share."""
    ok = validate_shared("projects", [{"project_id": "a.b", "project_uuid": "u1"},
                                      {"project_id": "x.a.b", "project_uuid": "u2"}])
    assert len(ok) == 2
