from physical.reconcile import reconcile, reconcile_principals


def test_clean_when_intent_matches_capability():
    rep = reconcile(granted=["5A", "5B"], reachable=["5A", "5B"])
    assert rep.ok == ["5A", "5B"]
    assert rep.mode_a == [] and rep.over_exposed == []
    assert rep.clean is True


def test_mode_a_granted_but_unreachable():
    rep = reconcile(granted=["5A", "5B"], reachable=["5A"])
    assert rep.mode_a == ["5B"]   # silent denial
    assert rep.ok == ["5A"]
    assert rep.clean is False


def test_over_exposed_reachable_but_not_granted():
    rep = reconcile(granted=["5A"], reachable=["5A", "5X"])
    assert rep.over_exposed == ["5X"]
    assert rep.clean is False


def test_results_are_sorted():
    rep = reconcile(granted=["5C", "5A", "5B"], reachable=["5A"])
    assert rep.mode_a == ["5B", "5C"]


# --- Mode C (per-principal) ---

def test_mode_c_invisible_zero_access():
    # P1's granted key (5g) is NOT reachable; its reachable key (5r) is NOT granted -> zero effective.
    drifts = reconcile_principals(
        principal_addrs={"P1": ["5g", "5r"]},
        granted=["5g"],
        reachable=["5r"],
    )
    assert [d.principal_id for d in drifts] == ["P1"]
    assert "Mode C" in drifts[0].reason


def test_no_mode_c_when_a_key_is_granted_and_reachable():
    drifts = reconcile_principals(
        principal_addrs={"P1": ["5g", "5r"]},
        granted=["5g"],
        reachable=["5g", "5r"],   # 5g is both granted and reachable -> effective access
    )
    assert drifts == []


def test_no_mode_c_when_principal_not_granted_at_all():
    # Not granted at all -> not "invisible" access, just no access (not a Mode C drift).
    drifts = reconcile_principals(
        principal_addrs={"P1": ["5x"]},
        granted=[],
        reachable=["5x"],
    )
    assert drifts == []


def test_mode_c_flags_only_affected_principals():
    drifts = reconcile_principals(
        principal_addrs={"Pok": ["5a"], "Pbad": ["5g", "5r"]},
        granted=["5a", "5g"],
        reachable=["5a", "5r"],
    )
    assert [d.principal_id for d in drifts] == ["Pbad"]  # Pok has 5a granted+reachable
