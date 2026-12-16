"""MetariumFake's call 23 (`channel_custodian_metadata_updated`) pinned to the v6 pallet, one test per rule.

Source of truth: metarium-v6 `templates/solochain/pallets/metarium/src/lib.rs`, `call_index(23)`:
  - signer = custodian OR actant (CallForbidden)                              lib.rs:2491-2495
  - a set authorized_committer admits only that signer (NotAuthorizedCommitter) lib.rs:2497-2499
  - the from_kuri CAS, before the lock check                                  lib.rs:2502-2507, 2533
  - the commit-thread lock only on AdHoc; every other tier is lock-free       lib.rs:2526-2554
  - to_kuri + commit_kuri recorded as arikuris on EVERY tier                  lib.rs:2560-2561
and call 34, which the fake does not model, fails LOUDLY rather than "succeeding" without effect.
"""
import pytest

from _metarium_fake import MetariumFake

TIERS = ("Minimal", "Content", "Detailed", "AdHoc")


def _x(chain, fn, by, **params):
    return chain.submit_extrinsic({"call": {"fn": fn, "params": params}, "by": by})


@pytest.fixture
def chain():
    c = MetariumFake()
    assert _x(c, "channel_added", "cust").is_success                 # channel 1, custodian "cust"
    assert _x(c, "node_added_to_channel_actant_set", "cust", channel_id=1, actant_node="a1").is_success
    assert _x(c, "node_added_to_channel_actant_set", "cust", channel_id=1, actant_node="a2").is_success
    return c


def _policy(chain, granularity, committer=None):
    r = _x(chain, "channel_commit_policy_set", "cust", channel_id=1, granularity=granularity,
           authorized_committer=committer, max_anchor_lag=None)
    assert r.is_success, r.error_message


def _commit(chain, by, to="root-1", commit="commit-1", frm=""):
    return _x(chain, "channel_custodian_metadata_updated", by, channel_id=1, from_kuri=frm, to_kuri=to,
              commit_kuri=commit, commit_size=0, release_lock=True)


def _lock(chain, by):
    assert _x(chain, "channel_custodian_metadata_commit_thread_lock_requested", by, channel_id=1).is_success


# ── rule: lock-free on every tier except AdHoc ──

@pytest.mark.parametrize("tier", ["Minimal", "Content", "Detailed"])
def test_every_non_AdHoc_tier_commits_WITHOUT_the_lock(chain, tier):
    _policy(chain, tier)
    r = _commit(chain, "a1")
    assert r.is_success, r.error_message
    assert chain.custodian_metadata[1] == "root-1"


def test_AdHoc_still_demands_the_lock(chain):
    r = _commit(chain, "a1")
    assert not r.is_success and r.error_message == "ChannelCustodianMetadataCommitThreadNotLockedByNode"
    _lock(chain, "a1")
    assert _commit(chain, "a1").is_success


# ── rule: signer = custodian OR actant ──

@pytest.mark.parametrize("tier", TIERS)
def test_the_CUSTODIAN_who_is_not_an_actant_may_commit(chain, tier):
    _policy(chain, tier)
    assert "cust" not in chain.actants[1]
    if tier == "AdHoc":
        chain.locked_by[1] = "cust"            # call 20 is out of scope here; the lock is the precondition
    r = _commit(chain, "cust")
    assert r.is_success, r.error_message


@pytest.mark.parametrize("tier", TIERS)
def test_a_STRANGER_is_forbidden(chain, tier):
    _policy(chain, tier)
    r = _commit(chain, "stranger")
    assert not r.is_success and r.error_message == "CallForbidden"


# ── rule: authorized_committer is STRICT, custodian included ──

@pytest.mark.parametrize("tier", ["Minimal", "AdHoc"])
@pytest.mark.parametrize("who", ["a2", "cust"])
def test_a_non_committer_gets_NotAuthorizedCommitter(chain, tier, who):
    _policy(chain, tier, committer="a1")
    if tier == "AdHoc":
        chain.locked_by[1] = who               # even holding the lock does not make them the committer
    r = _commit(chain, who)
    assert not r.is_success and r.error_message == "NotAuthorizedCommitter"
    assert chain.custodian_metadata.get(1) is None


@pytest.mark.parametrize("tier", ["Minimal", "AdHoc"])
def test_the_committer_itself_lands(chain, tier):
    _policy(chain, tier, committer="a1")
    if tier == "AdHoc":
        _lock(chain, "a1")
    r = _commit(chain, "a1")
    assert r.is_success, r.error_message


# ── rule: root + commit become arikuris on EVERY tier, with no pre-filing ──

@pytest.mark.parametrize("tier", TIERS)
def test_root_and_commit_are_recorded_as_arikuris_on_every_tier_without_pre_filing(chain, tier):
    _policy(chain, tier)
    if tier == "AdHoc":
        _lock(chain, "a1")
    assert "root-1" not in chain.arikuris[1]   # the v5 content-first rule would refuse this (ArikuriNotFound)
    r = _commit(chain, "a1")
    assert r.is_success, r.error_message
    assert {"root-1", "commit-1"} <= chain.arikuris[1]


# ── the pallet's order: the CAS is checked before the AdHoc lock ──

def test_a_stale_base_is_a_Mismatch_before_it_is_a_lock_error(chain):
    _policy(chain, "Minimal")
    assert _commit(chain, "a1").is_success
    _policy(chain, "AdHoc")
    r = _commit(chain, "a2", to="root-2", commit="commit-2", frm="not-the-root")
    assert not r.is_success and r.error_message == "ChannelCustodianMetadataMismatch"


# ── call 34 is not modelled: loud, never a silent success ──

def test_call_34_fails_LOUDLY(chain):
    with pytest.raises(NotImplementedError, match="not modelled in MetariumFake"):
        _x(chain, "channel_custodian_metadata_updated_with_arikuris", "a1", channel_id=1, from_kuri="",
           to_kuri="r", commit_kuri="c", arikuris=[], commit_size=0)
