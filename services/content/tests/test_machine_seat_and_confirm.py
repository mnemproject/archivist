"""Actants PR B (docs/actants-and-invites-design.md §3, §7.3, §7.7): O18′ read from the `machine` record's kind
(`content.machine_seat`), the confirmation a `machine_of` invite needs (`content.machine_confirm`), and invite 1.2.0
(`kind`, `machine_of`, optional names)."""
import hashlib

import pytest
from content import directory_machine as dm
from content import invites as iv
from content import machine_confirm as mc
from content import machine_seat as ms

from test_department_machine import addr

H = "k7q2mx9f"
FIRST, WS, UNT, VM, OLD, GONE, NEW, OTHER = (addr(s) for s in (
    "first", "ws", "unticked", "vm", "old", "gone", "new", "other"))
AT = "2026-12-01T00:00:00Z"
GENESIS = "0x" + "ab" * 32
INV = "inv_ABCDEFGH12"


def owned(name, address, kind, *, status="active", person=FIRST, handle=H):
    st = "retired" if status == "retired" else "active"
    return dm.build_machine(person, name, addresses=[{"address": address, "status": st, "added_at": AT}], spec={},
                            fingerprint=None, joined_at=AT, owner={"handle": handle}, kind=kind, status=status,
                            retired_at=AT if status == "retired" else None)


RECORDS = [owned("ws", WS, "workstation"), owned("unticked", UNT, "unclassified"), owned("vm", VM, "cloud_vm"),
           dm.build_machine(FIRST, "old", addresses=[OLD], spec={}, fingerprint="9f" * 32, joined_at=AT),
           owned("gone", GONE, "workstation", status="retired")]


# ---- O18′: the kind decides --------------------------------------------------------------------------------------

def test_an_unticked_machine_is_never_read_as_interactive_by_the_seat_code_the_creator_check_or_the_cap():
    # the seat code
    assert ms.seat_refusal(RECORDS, UNT, "writer", namespace=True)
    with ms.headless_actant_by_hand(UNT):
        assert ms.seat_refusal(RECORDS, UNT, "writer", namespace=True)        # not even by hand
    # the creator / confirmer check
    assert ms.is_interactive_address(RECORDS, UNT) is False
    # the cap (what counts as an interactive machine of the person)
    assert UNT not in ms.interactive_addresses(RECORDS, H)
    assert ms.interactive_addresses(RECORDS, H) == [WS]
    assert dm.is_interactive(owned("x", NEW, "unclassified")) is False


def test_a_headless_or_unclassified_machine_is_refused_as_namespace_actant_and_a_workstation_passes():
    assert ms.seat_refusal(RECORDS, WS, "writer", namespace=True) is None
    assert "headless" in ms.seat_refusal(RECORDS, VM, "writer", namespace=True)
    assert ms.seat_refusal(RECORDS, VM, "writer", namespace=True, headless_by_hand=True) is None
    with ms.headless_actant_by_hand(VM):
        assert ms.seat_refusal(RECORDS, VM, "writer", namespace=True) is None
    for a in (VM, UNT):
        assert ms.seat_refusal(RECORDS, a, "reader", namespace=True) is None   # a listener governs nothing
        assert ms.seat_refusal(RECORDS, a, "writer", namespace=False) is None  # a book seat
    assert "retired" in ms.seat_refusal(RECORDS, GONE, "reader", namespace=False)
    assert ms.seat_refusal(RECORDS, OTHER, "writer", namespace=True) is None   # no machine record: not this rule's
    assert ms.seat_refusal(RECORDS, OLD, "writer", namespace=True) is None     # before 1.3.0: absent kind reads ws


def test_the_chain_guard_fails_closed_for_a_namespace_and_open_for_a_book():
    def boom(_a):
        raise RuntimeError("down")
    g = ms.actant_seat_guard(lambda ch: ch == 5, boom)
    assert g(5, WS) and g(6, WS) is None
    g2 = ms.actant_seat_guard(lambda ch: (_ for _ in ()).throw(RuntimeError()), lambda a: RECORDS)
    assert g2(6, UNT)                                                           # cannot tell: a namespace
    assert ms.actant_seat_guard(lambda ch: True, lambda a: RECORDS)(5, WS) is None


def test_an_old_machine_record_naming_a_root_address_still_resolves_to_the_handle():
    """A record filed before 1.3.0 names the person's root address (`person`); the 1.3.0 copy of the same machine
    names the handle. Read together (`merge_record_copies`, via the two paths), the machine is the handle's."""
    old = dm.build_machine(FIRST, "studio", addresses=[WS], spec={}, fingerprint="9f" * 32, joined_at=AT)
    new = owned("studio", WS, "workstation")
    assert old["uuid"] == new["uuid"]                                           # one machine, two copies
    assert dm.handle_of_machine(new) == H and dm.owner_of(new) == ("handle", H)
    assert [p.split("/")[1] for p in dm.machine_paths_of(new)] == ["actants", "people"]
    assert dm.machine_paths_of(new)[0] == dm.machine_path(FIRST, "studio")      # the old path is the root-keyed one
    assert dm.owner_of(old) == ("person", FIRST)       # the toolbox ties the root to the handle (directory_address_kind)
    [merged] = dm.merge_record_copies([new, dict(new)])                         # the dual-write: two equal copies
    assert dm.handle_of_machine(merged) == H and not merged.get("owner_disagrees")


# ---- the confirmation --------------------------------------------------------------------------------------------

def sign(address, message):
    return hashlib.sha512(address.encode() + message).hexdigest()


def verify(address, message, signature):
    return signature == sign(address, message)


def invite(**over):
    kw = dict(genesis=GENESIS, deployment="d", invited_by=WS, invited_at="2026-12-09T00:00:00Z",
              expires_at="2026-12-10T00:00:00Z", namespaces=[{"path": "/team", "seat": "listener"}],
              kind="machine", machine_of=H)
    kw.update(over)
    return iv.build_invite(INV, **kw)


IDENTITY = {"status": "active", "addresses": [{"address": FIRST, "status": "active"},
                                              {"address": WS, "status": "active"},
                                              {"address": UNT, "status": "active"},
                                              {"address": VM, "status": "active"}]}


def confirmation(address=NEW, confirmer=WS, inv=INV, machine_of=H):
    msg = mc.confirm_machine_message(genesis=GENESIS, deployment="d", invite_id=inv, machine_of=machine_of,
                                     address=address)
    return {"invite_id": inv, "address": address, "confirmer": confirmer, "signature": sign(confirmer, msg)}


def refusal(conf, joiner=NEW, identity=IDENTITY, records=RECORDS, v=verify, inv=None):
    return mc.confirmation_refusal(conf, invite=inv or invite(), joiner=joiner, identity=identity, records=records,
                                   verify=v)


def test_a_valid_confirmation_of_the_joining_address_passes():
    assert refusal(confirmation()) is None


def test_no_confirmation_refuses():
    assert "nobody has confirmed" in refusal(None)


def test_a_different_address_than_confirmed_is_refused():
    assert "a different address than the one confirmed is refused" in refusal(confirmation(address=OTHER))


@pytest.mark.parametrize("conf, says", [
    (confirmation(confirmer=UNT), "interactive workstation"),       # an unticked machine never confirms
    (confirmation(confirmer=VM), "interactive workstation"),        # nor a headless one
    (confirmation(confirmer=OTHER), "not an active address"),       # someone else's machine
    (confirmation(confirmer=NEW), "cannot confirm itself"),
    (confirmation(inv="inv_ZZZZZZZZ99"), "is for invite"),
    ({**confirmation(), "signature": "00" * 64}, "does not verify"),
    ({**confirmation(), "extra": 1}, "not well formed"),
])
def test_a_confirmation_that_does_not_prove_the_address_refuses(conf, says):
    assert says in refusal(conf)


def test_a_confirmation_for_another_person_or_archive_does_not_verify():
    other_person = confirmation(machine_of="zzzzzzzz")
    assert "does not verify" in refusal(other_person)
    assert "does not verify" in refusal(confirmation(), inv=dict(invite(), genesis="0x" + "cd" * 32))


def test_the_confirmation_fails_closed():
    assert "no signature verifier" in refusal(confirmation(), v=None)
    assert "not in the directory" in refusal(confirmation(), identity=None)
    assert "suspended" in refusal(confirmation(), identity=dict(IDENTITY, status="suspended"))
    assert "interactive" in refusal(confirmation(), records=[])                 # unreadable machines prove nothing
    assert refusal(None, inv=dict(invite(), machine_of=None)) is None           # not a machine_of invite


# ---- invite 1.2.0 -------------------------------------------------------------------------------------------------

def test_invite_1_2_0_carries_kind_machine_of_and_no_name():
    doc = invite()
    assert doc["ytype_version"] == "1.2.0" if "ytype_version" in doc else True
    assert doc["kind"] == "machine" and doc["machine_of"] == H and doc["machine_kind"] == "unclassified"
    assert "first_name" not in doc and iv.prefill_of(doc) is None
    assert iv.invite_kind(doc) == "machine"
    person = iv.build_invite(INV, genesis=GENESIS, deployment="d", invited_by=WS, invited_at="2026-12-09T00:00:00Z",
                             expires_at="2026-12-10T00:00:00Z", attach_handle=H)
    assert iv.invite_kind(person) == "person" and "first_name" not in person
    import json
    assert iv.read_invite(json.dumps(doc).encode(), invite_id=INV) is not None


@pytest.mark.parametrize("over, says", [
    ({"machine_kind": "workstation"}, "never asks for a workstation"),             # only the custodian's tick writes workstation
    ({"machine_of": None}, "machine_of"),
    ({"attach_handle": H}, "attach_handle"),
    ({"books": [{"book_uuid": "1b6b8c3e-2f5c-5d0e-9d1f-3a4b5c6d7e8f", "channel": 40, "access": "read"}]}, "namespace"),
])
def test_a_machine_invite_is_refused_when_it_asks_for_what_it_may_not(over, says):
    with pytest.raises(ValueError, match=says):
        invite(**over)
