"""The `decision_policy` yType — a BOOK-LOCAL yType for the operator's standing consent rules, filed in the
operator's OWN principal book at policy/<aa>/<bb>/<uuid>.yobj (UUID-sharded — a rule is a standing object, not
an event). One rule per (kind, principal) by default; every rule LEASHED (max_uses / max_cumulative_amount /
valid_until); consumption re-files the SAME leaf (the version trail is the audit log). `match_policy` /
`consume_policy` are PURE — boundary semantics here are the contract the request loop's judge step rests on.
Non-delegable kinds never get a rule at all. Permanent consent infrastructure (NOT beta)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.schema import YObjValidationError  # noqa: E402
from physical.policy import (NON_DELEGABLE_KINDS, build_policy, consume_policy,  # noqa: E402
                             match_policy)
from physical.requests import build_request  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

NOW = "2026-07-01"          # a rule's stable created_at (NOT its shard key — policy/ shards by uuid)
TODAY = "2026-07-01"        # the loop's clock, passed into match_policy — never datetime.now()


def _inv(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    inv = stack.inventory
    inv.define_policy_type(signer="op", committed_at="t")             # define the book-local type once
    return inv, chain


def _request(kind="grant_balance", target="5X", requester="5Agent", amount=None):
    # A plain request dict, the shape the loop hands match_policy (build_request keeps it honest to the enum).
    return build_request(kind, target=target, requester=requester, amount=amount, created_at=NOW)


# ---- build_policy: the closed vocabularies + the non-delegable wall ---------------------------------

def test_build_policy_rejects_non_delegable_and_unknown_kinds(tmp_path):
    for kind in NON_DELEGABLE_KINDS:                                  # always prompt — no rule may exist
        with pytest.raises(ValueError, match="non-delegable"):
            build_policy(kind, "5Agent", effect="allow", created_at=NOW)
    with pytest.raises(ValueError):                                   # kind outside the request enum entirely
        build_policy("delete_everything", "5Agent", effect="allow", created_at=NOW)


def test_build_policy_enforces_effect_and_status_vocab(tmp_path):
    with pytest.raises(ValueError):
        build_policy("grant_balance", "5Agent", effect="maybe", created_at=NOW)      # effect out of vocab
    with pytest.raises(ValueError):
        build_policy("grant_balance", "5Agent", effect="allow", status="paused", created_at=NOW)  # status too
    with pytest.raises(ValueError):
        build_policy("grant_balance", "", effect="allow", created_at=NOW)            # principal required
    with pytest.raises(ValueError, match="created_at is required"):
        build_policy("grant_balance", "5Agent", effect="allow", created_at="")


# ---- file + list: the uuid-sharded policy/ leaf, out of the census, status-filterable ----------------

def test_file_and_list_a_policy_at_the_uuid_shard(tmp_path):
    inv, _ = _inv(tmp_path)
    rule = build_policy("grant_read", "5Agent", effect="allow", created_at=NOW,
                        scope={"books": ["BOOK-A"]}, leash={"max_uses": 3})
    _, path = inv.file_policy(rule, signer="op", committed_at="t")
    u = rule["uuid"]
    assert path == f"/policy/{u[:2]}/{u[2:4]}/{u}.yobj"               # sharded by the rule's OWN uuid, not date
    got = inv.list_policies()
    assert len(got) == 1
    r = got[0]
    assert r["kind"] == "grant_read" and r["principal"] == "5Agent" and r["effect"] == "allow"
    assert r["scope"] == {"books": ["BOOK-A"]} and r["leash"] == {"max_uses": 3}
    assert r["uses"] == 0 and r["cumulative_amount"] == 0             # a fresh leash, nothing consumed


def test_list_policies_filters_by_status(tmp_path):
    inv, _ = _inv(tmp_path)
    active = build_policy("grant_read", "5A", effect="allow", created_at=NOW)
    revoked = build_policy("grant_write", "5B", effect="allow", status="revoked", created_at=NOW)
    inv.file_policy(active, signer="op", committed_at="t")
    inv.file_policy(revoked, signer="op", committed_at="t")
    assert {p["uuid"] for p in inv.list_policies(status="active")} == {active["uuid"]}
    assert {p["uuid"] for p in inv.list_policies(status="revoked")} == {revoked["uuid"]}
    assert len(inv.list_policies()) == 2                              # no filter → everything


def test_missing_required_field_is_rejected_by_the_schema(tmp_path):
    inv, _ = _inv(tmp_path)
    bad = build_policy("grant_balance", "5Agent", effect="allow", created_at=NOW)
    del bad["cumulative_amount"]                                      # drop a required counter
    with pytest.raises(YObjValidationError):
        inv.file_policy(bad, signer="op", committed_at="t")


# ---- the deterministic uuid: ONE standing rule per (kind, principal) ---------------------------------

def test_same_kind_principal_supersedes_explicit_uuid_coexists(tmp_path):
    inv, _ = _inv(tmp_path)
    first = build_policy("grant_read", "5Agent", effect="allow", created_at=NOW, leash={"max_uses": 1})
    second = build_policy("grant_read", "5Agent", effect="allow", created_at=NOW, leash={"max_uses": 9})
    assert first["uuid"] == second["uuid"]                            # same (kind, principal) → same rule
    inv.file_policy(first, signer="op", committed_at="t")
    inv.file_policy(second, signer="op", committed_at="t")            # re-authoring SUPERSEDES the leaf
    got = inv.list_policies()
    assert len(got) == 1 and got[0]["leash"] == {"max_uses": 9}

    forced = build_policy("grant_read", "5Agent", effect="allow", created_at=NOW,
                          uuid="11111111-2222-4333-8444-555555555555")   # explicit uuid → coexistence
    inv.file_policy(forced, signer="op", committed_at="t")
    assert len(inv.list_policies()) == 2


# ---- match_policy: PURE boundary semantics (equal passes; over/later fails) --------------------------

def test_match_misses_on_kind_and_hits_via_co_controlled_requester_ids(tmp_path):
    rule = build_policy("grant_read", "principal-p1", effect="allow", created_at=NOW)
    assert match_policy([rule], _request(kind="grant_write", requester="principal-p1"), today=TODAY) is None
    # the rule names the PRINCIPAL; the request carries a key — the loop resolves co-controlled ids so a
    # multi-key principal doesn't re-prompt per key.
    req = _request(kind="grant_read", requester="5KeyOfP1")
    assert match_policy([rule], req, today=TODAY) is None             # bare requester alone: no match
    assert match_policy([rule], req, today=TODAY,
                        requester_ids={"5KeyOfP1", "principal-p1"}) is rule   # alias resolved: match


def test_match_scope_books_in_and_out(tmp_path):
    rule = build_policy("grant_read", "5Agent", effect="allow", created_at=NOW,
                        scope={"books": ["BOOK-A", "BOOK-B"]})
    assert match_policy([rule], _request(kind="grant_read", target="BOOK-A"), today=TODAY) is rule
    assert match_policy([rule], _request(kind="grant_read", target="BOOK-Z"), today=TODAY) is None


def test_match_scope_max_amount_boundary_equal_passes_over_fails(tmp_path):
    rule = build_policy("grant_balance", "5Agent", effect="allow", created_at=NOW,
                        scope={"max_amount": 100})
    assert match_policy([rule], _request(amount=100), today=TODAY) is rule    # equal → within the cap
    assert match_policy([rule], _request(amount=101), today=TODAY) is None    # one over → prompt


def test_match_leash_valid_until_boundary_equal_passes_later_fails(tmp_path):
    rule = build_policy("grant_balance", "5Agent", effect="allow", created_at=NOW,
                        leash={"valid_until": "2026-07-01"})
    assert match_policy([rule], _request(amount=1), today="2026-07-01") is rule   # inclusive expiry day
    assert match_policy([rule], _request(amount=1), today="2026-07-02") is None   # the day after: expired


def test_match_leash_max_uses_exhausted(tmp_path):
    fresh = build_policy("grant_read", "5Agent", effect="allow", created_at=NOW, leash={"max_uses": 2})
    spent = build_policy("grant_read", "5Agent", effect="allow", created_at=NOW, leash={"max_uses": 2},
                         uses=2)                                      # consumed up to the cap
    req = _request(kind="grant_read")
    assert match_policy([fresh], req, today=TODAY) is fresh
    assert match_policy([spent], req, today=TODAY) is None            # uses == max_uses → leash exhausted


def test_match_leash_max_cumulative_amount_boundary_with_request_amount(tmp_path):
    rule = build_policy("grant_balance", "5Agent", effect="allow", created_at=NOW,
                        leash={"max_cumulative_amount": 100}, cumulative_amount=60)
    assert match_policy([rule], _request(amount=40), today=TODAY) is rule    # 60 + 40 == cap → passes
    assert match_policy([rule], _request(amount=41), today=TODAY) is None    # 60 + 41 > cap → prompt


def test_reject_beats_allow_when_both_match(tmp_path):
    allow = build_policy("grant_balance", "5Agent", effect="allow", created_at=NOW)
    reject = build_policy("grant_balance", "5Agent", effect="reject", created_at=NOW,
                          uuid="99999999-8888-4777-a666-555555555555")   # coexists with the allow rule
    hit = match_policy([allow, reject], _request(amount=1), today=TODAY)
    assert hit is reject                                              # a standing "never" outranks "always"
    assert match_policy([reject, allow], _request(amount=1), today=TODAY) is reject   # order-independent


def test_revoked_rule_never_matches(tmp_path):
    rule = build_policy("grant_read", "5Agent", effect="allow", status="revoked", created_at=NOW)
    assert match_policy([rule], _request(kind="grant_read"), today=TODAY) is None


def test_hand_built_non_delegable_rule_files_but_never_matches(tmp_path):
    inv, _ = _inv(tmp_path)
    # build_policy refuses to AUTHOR a non-delegable rule, but the policy area is just yObjs: a hand-built
    # dict passes file_policy's validation (x:enum is a hint jsonschema does not enforce), so a tampered
    # rule CAN reach the book. The wall must hold at match time too — a loop following the judge step
    # mechanically must never be handed a "rule" for a kind no rule can legitimately cover.
    rogue = build_policy("grant_read", "5Agent", effect="allow", created_at=NOW)
    rogue["kind"] = "decommission"                                    # tamper past the author-time wall
    inv.file_policy(rogue, signer="op", committed_at="t")             # filing succeeds — the schema can't refuse
    rules = inv.list_policies(status="active")
    assert rules and rules[0]["kind"] == "decommission"               # the rogue rule really is in the book
    req = _request(kind="decommission", target="custodian-x")
    assert match_policy(rules, req, today=TODAY) is None              # ...but it never decides a request


def test_hand_built_unknown_effect_never_authorizes(tmp_path):
    # Same threat model as the non-delegable wall: build_policy enforces the effect vocab, but a hand-built /
    # corrupted rule with a bogus effect can pass file_policy's validation (x:enum is an unenforced hint).
    # Match time must be fail-safe — only an explicit "allow" authorizes; anything not "allow"/"reject" is
    # treated as no decision and falls through to prompt the human, never auto-fulfilled.
    rogue = build_policy("grant_balance", "5Agent", effect="allow", created_at=NOW)
    rogue["effect"] = "block"                                         # a typo for "reject" — must NOT read as allow
    req = _request(amount=1)
    assert match_policy([rogue], req, today=TODAY) is None            # unknown effect → prompt, never fulfil
    # And it must not out-block a genuine allow, nor be resurrected as the fallback when no reject/allow wins.
    allow = build_policy("grant_balance", "5Agent", effect="allow", created_at=NOW)
    assert match_policy([rogue, allow], req, today=TODAY) is allow    # the real allow decides; the rogue is inert


# ---- consume_policy: the leash draws down, re-filing is the audit log --------------------------------

def test_consume_advances_uses_and_cumulative_with_and_without_amount(tmp_path):
    rule = build_policy("grant_balance", "5Agent", effect="allow", created_at=NOW)
    once = consume_policy(rule, _request(amount=25))
    assert once["uses"] == 1 and once["cumulative_amount"] == 25
    assert once["uuid"] == rule["uuid"] and once["created_at"] == rule["created_at"]   # same leaf, same clock
    assert rule["uses"] == 0                                          # PURE — the input rule is untouched
    twice = consume_policy(once, _request(kind="grant_read"))         # an amount-less request
    assert twice["uses"] == 2 and twice["cumulative_amount"] == 25    # uses tick; cumulative holds


def test_consume_rejects_a_reject_rule(tmp_path):
    reject = build_policy("grant_balance", "5Agent", effect="reject", created_at=NOW)
    with pytest.raises(ValueError, match="only allow rules consume"):
        consume_policy(reject, _request(amount=1))                    # denying is free — no leash to draw


def test_refiling_the_consumed_rule_supersedes_at_the_same_leaf(tmp_path):
    inv, _ = _inv(tmp_path)
    rule = build_policy("grant_balance", "5Agent", effect="allow", created_at=NOW,
                        leash={"max_cumulative_amount": 100})
    inv.file_policy(rule, signer="op", committed_at="t")
    advanced = consume_policy(rule, _request(amount=30))
    _, p1 = inv.file_policy(advanced, signer="op", committed_at="t")  # the loop's post-fulfilment re-file
    got = inv.list_policies()
    assert len(got) == 1                                              # supersedes — no duplicate rules
    assert got[0]["uses"] == 1 and got[0]["cumulative_amount"] == 30  # the advanced counters survive


# ---- revoke_policy: consent withdrawn at the same leaf ------------------------------------------------

def test_revoke_flips_status_at_the_same_leaf_and_match_misses_it(tmp_path):
    inv, _ = _inv(tmp_path)
    rule = build_policy("grant_read", "5Agent", effect="allow", created_at=NOW, uses=1,
                        leash={"max_uses": 5})
    _, filed_path = inv.file_policy(rule, signer="op", committed_at="t")
    _, revoked_path = inv.revoke_policy(rule["uuid"], signer="op", committed_at="t")
    assert revoked_path == filed_path                                 # the SAME leaf — the trail shows the withdrawal
    got = inv.list_policies()
    assert len(got) == 1 and got[0]["status"] == "revoked"
    assert got[0]["uses"] == 1 and got[0]["leash"] == {"max_uses": 5}   # everything else preserved verbatim
    assert match_policy(got, _request(kind="grant_read"), today=TODAY) is None   # consent is gone

    with pytest.raises(KeyError):                                     # no such rule → the computed path in the error
        inv.revoke_policy("00000000-0000-4000-8000-000000000000", signer="op", committed_at="t")
