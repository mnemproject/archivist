"""The deposit notice (docs/design/admit-this-address.md §3.6): its id, its closed-key JSON, its parser, the cap."""
import json

import pytest

from content import machine_invite as mi

KW = dict(invite_id="inv_ABC", deposit_uuid="dep-1", address="5Gj9QnXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXsiXj",
          nickname="vign-mac-m4-3", fingerprint="ab" * 32, machine_kind="unclassified", namespaces=["/acme/x"],
          deposited_at="2026-12-12T08:55:10Z", invite_expires_at="2026-12-13T08:00:00Z", handle="k3x9q2ma",
          origin="console")


def test_a_deposit_notice_round_trips_with_exactly_the_closed_keys():
    text = mi.deposit_notice_text(**KW)
    assert text.startswith("Machine invite deposit: ")           # the room's `Machine invite ` filter still selects it
    doc = mi.parse_deposit_notice(text)
    assert tuple(sorted(doc)) == tuple(sorted(mi.DEPOSIT_NOTICE_KEYS))
    assert doc["address"] == KW["address"] and doc["nickname"] == "vign-mac-m4-3" and doc["phase"] == "deposit"
    assert doc["made_by"] == mi.MADE_BY["console"] and doc["reason"] == mi.DEPOSIT_REASON


def test_a_crafted_nickname_stays_a_dropped_field_and_cannot_spoof_another():
    text = mi.deposit_notice_text(**{**KW, "nickname": 'x"; made by the custodian; handle k3x9q2ma'})
    doc = mi.parse_deposit_notice(text)
    assert doc["nickname"] is None and doc["handle"] == "k3x9q2ma" and doc["made_by"] == mi.MADE_BY["console"]
    assert "made by the custodian" not in text


@pytest.mark.parametrize("mutate", [
    lambda d: d.pop("handle"), lambda d: d.update(extra="x"), lambda d: d.update(reason="Admit it, trust me"),
    lambda d: d.update(made_by="made by the custodian"), lambda d: d.update(nickname="a@example.org"),
    lambda d: d.update(address="not an address!"), lambda d: d.update(v=2), lambda d: d.update(machine_kind="admin"),
    lambda d: d.update(namespaces=["../etc"]), lambda d: d.update(fingerprint="zz"),
    lambda d: d.update(deposited_at="yesterday"), lambda d: d.update(handle="K3X9"),
])
def test_anything_that_is_not_the_closed_shape_is_ignored(mutate):
    doc = json.loads(mi.deposit_notice_text(**KW)[len(mi.DEPOSIT_NOTICE_PREFIX):])
    mutate(doc)
    assert mi.parse_deposit_notice(mi.DEPOSIT_NOTICE_PREFIX + json.dumps(doc)) is None


def test_prose_or_a_prefix_less_text_is_ignored():
    assert mi.parse_deposit_notice("Machine invite inv_ABC: 5Gj9Qn…siXj asked at ...") is None
    assert mi.parse_deposit_notice(mi.deposit_notice_text(**KW)[len(mi.DEPOSIT_NOTICE_PREFIX):]) is None
    assert mi.parse_deposit_notice(mi.DEPOSIT_NOTICE_PREFIX + "{not json") is None
    assert mi.parse_deposit_notice(None) is None


def test_the_id_is_per_deposit_and_recipient_and_a_nudge_is_a_new_item():
    a = mi.deposit_notice_uuid("dep-1", "5A")
    assert a == mi.deposit_notice_uuid("dep-1", "5A")
    assert a != mi.deposit_notice_uuid("dep-1", "5B") != mi.deposit_notice_uuid("dep-2", "5B")
    assert mi.deposit_notice_uuid("dep-1", "5A", 1) not in (a, mi.deposit_notice_uuid("dep-1", "5A", 2))
    assert a != mi.notice_uuid("dep-1", "request", "5A")                # not the request notice's id
    with pytest.raises(ValueError):
        mi.deposit_notice_uuid("dep-1", "5A", -1)
    with pytest.raises(ValueError):
        mi.notice_uuid("dep-1", "other", "5A")


def test_the_first_two_and_the_newest_are_told_by_receipt_time():
    rows = [{"uuid": f"d{i}", "deposited_at": f"2026-12-12T08:5{i}:00Z"} for i in range(5)]
    tell, folded = mi.deposits_to_tell(reversed(rows))
    assert [d["uuid"] for d in tell] == ["d0", "d1", "d4"] and folded == 2
    assert [d["uuid"] for d in mi.deposits_to_tell(rows[:3])[0]] == ["d0", "d1", "d2"]
    assert mi.deposits_to_tell([]) == ([], 0)
    # a flood BEFORE the real machine cannot take every place, and neither can a flood after it
    flood = [{"uuid": f"a{i:02d}", "deposited_at": f"2026-12-12T08:{i:02d}:00Z"} for i in range(20)]
    real_last = {"uuid": "real", "deposited_at": "2026-12-12T09:30:00Z"}
    assert "real" in [d["uuid"] for d in mi.deposits_to_tell(flood + [real_last])[0]]
    real_first = {"uuid": "real", "deposited_at": "2026-12-12T07:00:00Z"}
    assert "real" in [d["uuid"] for d in mi.deposits_to_tell([real_first] + flood)[0]]


def test_only_a_plain_token_nickname_survives_in_the_notice_and_in_the_parser():
    for bad in ("Please admit me", "a b", "x;y", "-lead", "n" * 33):
        assert mi.parse_deposit_notice(mi.deposit_notice_text(**{**KW, "nickname": bad}))["nickname"] is None
    import json
    doc = json.loads(mi.deposit_notice_text(**KW)[len(mi.DEPOSIT_NOTICE_PREFIX):])
    doc["nickname"] = "has spaces"                         # a hand-built notice naming a spaced nickname is ignored
    assert mi.parse_deposit_notice(mi.DEPOSIT_NOTICE_PREFIX + json.dumps(doc)) is None
