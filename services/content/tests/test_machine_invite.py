"""Actants PR C (docs/actants-and-invites-design.md §7.1, §7.5, Q5): the pure rules of the machine invites —
expiry, the direct-seat check, the caps, the cool-off, the notices — and invite 1.3.0's fields."""
import pytest

from content import invites as iv
from content import machine_invite as mi

GENESIS = "0x" + "ab" * 32
T0 = "2026-12-01T00:00:00Z"


# ---- expiry (Q5) ------------------------------------------------------------------------------------------------

def test_a_self_invite_is_24_hours_by_default_and_at_most_72():
    assert mi.self_invite_expiry(T0, None) == "2026-12-02T00:00:00Z"
    assert mi.self_invite_expiry(T0, "2026-12-04T00:00:00Z") == "2026-12-04T00:00:00Z"        # exactly 72 hours
    with pytest.raises(ValueError, match="at most 72 hours"):
        mi.self_invite_expiry(T0, "2026-12-04T00:00:01Z")
    with pytest.raises(ValueError, match="at least 5 minutes"):
        mi.self_invite_expiry(T0, "2026-12-01T00:04:00Z")


def test_an_add_person_or_recovery_invite_is_72_hours_by_default_and_at_most_7_days():
    assert mi.person_invite_expiry(T0, None) == "2026-12-04T00:00:00Z"
    assert mi.person_invite_expiry(T0, "2026-12-08T00:00:00Z") == "2026-12-08T00:00:00Z"
    with pytest.raises(ValueError, match="at most 7 days"):
        mi.person_invite_expiry(T0, "2026-12-08T00:00:01Z")


def test_the_custodian_may_change_a_cap_but_never_by_a_typo_or_past_the_intakes_ceiling():
    assert mi.caps_of({}).open_invites_per_person == 3
    assert mi.caps_of({"machine_invite_caps": {"open_invites_per_person": 5}}).open_invites_per_person == 5
    for bad in ({"open_invites_per_persn": 5}, {"open_invites_per_person": -1}, {"open_invites_per_person": True},
                {"self_invite_max_hours": 24 * 31}, "x"):
        with pytest.raises(ValueError):
            mi.caps_of({"machine_invite_caps": bad})


# ---- the direct seat --------------------------------------------------------------------------------------------

def test_only_a_direct_actant_seat_on_the_namespaces_own_channel_counts():
    assert mi.direct_seat_refusal("5Asker", "/research", 40, {"5Asker", "5Other"}) is None
    # an inherited seat (actant of /, the parent) is not in /research's own actant set
    why = mi.direct_seat_refusal("5Asker", "/research", 40, {"5Other"})
    assert "not directly an actant" in why and "inherited" in why


# ---- the caps ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kw, match", [
    ({"requests_today": 6}, "invite requests in 24 hours"),
    ({"open_for_person": 3}, "open invites; at most 3"),
    ({"active_machines": 10}, "active machines"),
    ({"open_in_archive": 100}, "this archive has 100 open invites"),
])
def test_every_cap_refuses_at_its_limit(kw, match):
    base = {"open_for_person": 0, "requests_today": 1, "active_machines": 1, "open_in_archive": 0}
    assert mi.cap_refusal(**base) is None
    assert match in mi.cap_refusal(**{**base, **kw})
    under = {k: v - 1 for k, v in kw.items()}
    assert mi.cap_refusal(**{**base, **under}) is None


def test_a_bulk_create_is_capped_at_50():
    assert mi.bulk_refusal(50) is None and "at most 50" in mi.bulk_refusal(51)


# ---- the cool-off -----------------------------------------------------------------------------------------------

def test_the_cool_off_is_24_hours_only_when_the_person_has_another_active_address():
    assert mi.cool_off_until(T0, other_active_address=True) == "2026-12-02T00:00:00Z"
    assert mi.cool_off_until(T0, other_active_address=False) is None


def test_with_a_cool_off_the_window_asked_for_starts_when_it_ends_and_never_past_72_hours():
    cool = "2026-12-02T00:00:00Z"
    assert mi.expiry_after_cool_off(T0, "2026-12-02T00:00:00Z", None) == "2026-12-02T00:00:00Z"
    assert mi.expiry_after_cool_off(T0, "2026-12-02T00:00:00Z", cool) == "2026-12-03T00:00:00Z"   # 24h after it
    assert mi.expiry_after_cool_off(T0, "2026-12-01T06:00:00Z", cool) == "2026-12-02T06:00:00Z"
    assert mi.expiry_after_cool_off(T0, "2026-12-03T12:00:00Z", cool) == "2026-12-03T12:00:00Z"   # already past it
    assert mi.expiry_after_cool_off(T0, "2026-12-02T00:00:00Z", "2026-12-03T23:00:00Z") == "2026-12-04T00:00:00Z"


def test_no_seat_before_the_cool_off_passes_and_an_unreadable_one_holds():
    inv = {"invite_id": "inv_X", "cool_off_until": "2026-12-02T00:00:00Z"}
    assert "cool-off until" in mi.hold_refusal(inv, "2026-12-01T23:59:59Z")
    assert mi.hold_refusal(inv, "2026-12-02T00:00:00Z") is None
    assert mi.hold_refusal({"invite_id": "inv_X"}, T0) is None
    assert "could not be read" in mi.hold_refusal({**inv, "cool_off_until": "soon"}, T0)


# ---- the notices ------------------------------------------------------------------------------------------------

def test_one_notice_per_peer_however_many_namespaces_name_them():
    out = mi.notice_recipients(asker="5A", person_addresses=["5A", "5B"],
                               namespace_actants=[{"5A", "5C", "5D"}, {"5B", "5C", "5E"}])
    assert out == [("5A", "creator"), ("5B", "person"), ("5C", "namespace"), ("5D", "namespace"),
                   ("5E", "namespace")]
    assert len({a for a, _r in out}) == len(out)


def test_a_notice_id_is_one_per_request_phase_and_peer_and_a_notice_carries_no_link():
    ids = {mi.notice_uuid("r1", p, a) for p in ("request", "seat") for a in ("5A", "5B")}
    assert len(ids) == 4 and mi.notice_uuid("r1", "request", "5A") == mi.notice_uuid("r1", "request", "5A")
    text = mi.notice_text(phase="request", role="person", kind="invite_machine", asker="5" + "A" * 47,
                          handle="k3m9q2xt", invite_id="inv_X", namespaces=["/research"], at=T0,
                          expires_at="2026-12-02T00:00:00Z", cool_off="2026-12-02T00:00:00Z")
    assert "http" not in text and "revoke_machine_invite" in text and "no seat is made before" in text


# ---- invite 1.3.0 -----------------------------------------------------------------------------------------------

def _machine(**kw):
    base = dict(genesis=GENESIS, deployment="dep", invited_by="5A", invited_at=T0, expires_at="2026-12-02T00:00:00Z",
                kind="machine", machine_of="k3m9q2xt")
    base.update(kw)
    return iv.build_invite("inv_MACHINE001", **base)


def test_a_requested_machine_invite_carries_its_request_and_cool_off_and_lives_at_most_72_hours():
    doc = _machine(request_uuid="req-1", cool_off_until="2026-12-01T12:00:00Z")
    assert doc["request_uuid"] == "req-1" and doc["cool_off_until"] == "2026-12-01T12:00:00Z"
    assert iv.public_view(doc, T0)["cool_off_until"] == "2026-12-01T12:00:00Z"
    with pytest.raises(ValueError, match="at most 72 hours"):
        _machine(request_uuid="req-1", expires_at="2026-12-04T00:00:01Z")
    with pytest.raises(ValueError, match="only a requested machine invite carries a cool-off"):
        _machine(cool_off_until="2026-12-01T12:00:00Z")
    with pytest.raises(ValueError, match="between invited_at and expires_at"):
        _machine(request_uuid="req-1", cool_off_until="2026-12-03T00:00:00Z")
    with pytest.raises(ValueError, match="only a machine invite, or one for an address, fulfils a request"):
        iv.build_invite("inv_PERSON0001", genesis=GENESIS, deployment="dep", invited_by="5A", invited_at=T0,
                        expires_at="2026-12-02T00:00:00Z", request_uuid="req-1")


def test_an_invite_that_binds_a_person_lives_at_most_7_days_and_is_refused_beyond():
    kw = dict(genesis=GENESIS, deployment="dep", invited_by="5C", invited_at=T0, attach_handle="k3m9q2xt")
    assert iv.build_invite("inv_PERSON0001", expires_at="2026-12-08T00:00:00Z", **kw)["attach_handle"] == "k3m9q2xt"
    with pytest.raises(ValueError, match="at most 7 days"):
        iv.build_invite("inv_PERSON0001", expires_at="2026-12-08T01:00:01Z", **kw)
    # an invite that binds no one keeps the intake's 30 days
    assert iv.build_invite("inv_PERSON0001", genesis=GENESIS, deployment="dep", invited_by="5C", invited_at=T0,
                           expires_at="2026-12-30T00:00:00Z")["state"] == "open"


def test_a_confirmation_is_stored_only_on_an_open_machine_invite_and_only_for_it():
    conf = {"invite_id": "inv_MACHINE001", "address": "5B", "confirmer": "5A", "signature": "ab" * 64}
    assert iv.with_confirmation(_machine(), conf)["confirmation"] == conf
    with pytest.raises(ValueError, match="another invite"):
        iv.with_confirmation(_machine(), {**conf, "invite_id": "inv_OTHER0001"})
    with pytest.raises(ValueError, match="exactly"):
        iv.with_confirmation(_machine(), {**conf, "url": "x"})
    with pytest.raises(ValueError, match="open machine invite"):
        iv.with_confirmation(iv.mark_revoked(_machine(), by="5A", now=T0), conf)


# ---- review round 1 --------------------------------------------------------------------------------------------

def test_a_cool_off_not_shorter_than_the_longest_self_invite_is_refused():
    with pytest.raises(ValueError, match="shorter than"):
        mi.caps_of({"machine_invite_caps": {"cool_off_hours": 72}})
    with pytest.raises(ValueError, match="shorter than"):
        mi.caps_of({"machine_invite_caps": {"cool_off_hours": 24, "self_invite_max_hours": 24}})
    assert mi.caps_of({"machine_invite_caps": {"cool_off_hours": 0, "self_invite_max_hours": 24}}).cool_off_hours == 0
    assert mi.caps_of({"machine_invite_caps": {"cool_off_hours": 23, "self_invite_max_hours": 24}})


@pytest.mark.parametrize("created_at, ok", [
    ("2026-12-01T00:00:00Z", True), ("2026-11-30T00:00:00Z", True), ("2026-12-01T00:05:00Z", True),
    ("2026-11-29T23:59:59Z", False), ("2026-12-01T00:05:01Z", False), ("2026-12-03T00:00:00Z", False),
    ("not a time", False)], ids=["now", "a-day-back", "5-min-ahead", "backdated", "6-min-ahead", "future",
                                 "unreadable"])
def test_an_ask_is_dated_by_the_custodians_clock_within_a_day_back_and_5_minutes_ahead(created_at, ok):
    assert (mi.created_at_refusal(created_at, T0) is None) == ok


def test_the_invites_minted_in_a_day_count_by_the_custodians_invited_at_whatever_their_state():
    def d(at, **kw):
        return {"machine_of": "h1", "request_uuid": "r", "invited_at": at, "state": "revoked", **kw}
    invites = [d("2026-11-30T00:00:00Z"), d("2026-11-30T12:00:00Z", state="open"), d("2026-11-29T23:59:59Z"),
               d("2026-11-30T06:00:00Z", machine_of="h2"), d("2026-11-30T06:00:00Z", request_uuid=None)]
    assert mi.minted_in_a_day(invites, "h1", T0) == 2


def test_a_pending_cancel_by_the_person_holds_and_a_settled_or_strangers_one_does_not():
    mine = ["5A", "5B"]

    def r(status="pending", requester="5B", invite_id="inv_1", kind="revoke_machine_invite"):
        return {"kind": kind, "status": status, "requester": requester, "params": {"invite_id": invite_id},
                "uuid": "u"}
    assert mi.pending_cancel([r()], invite_id="inv_1", person_addresses=mine)
    assert mi.pending_cancel([r("in_progress")], invite_id="inv_1", person_addresses=mine)
    for row in (r("rejected"), r("done"), r("failed"), r(requester="5X"), r(invite_id="inv_2"),
                r(kind="invite_machine")):
        assert mi.pending_cancel([row], invite_id="inv_1", person_addresses=mine) is None


def test_open_invites_count_toward_the_active_machines_cap():
    caps = mi.Caps()
    assert mi.cap_refusal(open_for_person=0, requests_today=1, active_machines=9, open_in_archive=0, caps=caps) is None
    why = mi.cap_refusal(open_for_person=1, requests_today=1, active_machines=9 + 1, open_in_archive=1, caps=caps)
    assert why and "active machines and open invites" in why


# ---- an invite for one address: its expiry and its cap ------------------------------------------------------------

@pytest.mark.parametrize("until, says", [("2026-12-08T00:00:01Z", "at most 7 days"), ("2026-12-01T00:04:59Z", "5 minutes"),
                                         ("not a time", "")])
def test_an_address_invite_lives_between_five_minutes_and_seven_days(until, says):
    now = "2026-12-01T00:00:00Z"
    assert mi.address_invite_expiry(now, "2026-12-08T00:00:00Z") == "2026-12-08T00:00:00Z"
    with pytest.raises(ValueError, match=says):
        mi.address_invite_expiry(now, until)


def test_the_machine_cap_is_not_asked_of_an_invite_that_adds_none():
    full = dict(open_for_person=0, requests_today=1, active_machines=99, open_in_archive=0)
    assert mi.cap_refusal(**full) and mi.cap_refusal(**full, machines=False) is None
