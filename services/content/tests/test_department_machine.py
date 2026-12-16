"""Department machines (organization plan O18): the owner and kind of a machine, the department machine's walls,
who may connect (read from seats), the challenge, the append-only session log, and attribution.

The pure rules run on records; the writers run over a REAL Databook with strict validation against the book-local
types (the harness test_directory_machine.py uses)."""
import hashlib
import json

import pytest

from content import department_machine as dept
from content import directory_machine as dm
from content.archiver import Archiver
from content.crypto import generate_key
from content.databook import Databook
from content.store import ContentStore, LocalDirBackend

from test_databook import ChainedMnembook

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
T0, T1, T2 = "2026-12-08T10:00:00Z", "2026-12-08T11:00:00Z", "2026-12-08T12:00:00Z"
SPEC = {"os": "linux", "cores": 4}
FP = "9f" * 32
NONCE = "0123456789abcdef" * 2
NONCE2 = "fedcba9876543210" * 2
FIN, FINA, HR = "/finance", "/finance/accounts", "/hr"
H_ALICE, H_BOB = "k7q2mx9f", "b3c4d5e6"


def addr(seed: str) -> str:
    body = bytes([42]) + hashlib.blake2b(seed.encode(), digest_size=32).digest()
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return out


ALICE, BOB = addr("alice-root"), addr("bob-root")
A_LAP, A_PHONE, B_LAP = addr("alice-laptop"), addr("alice-phone"), addr("bob-laptop")
VM1, VM2, VM3 = addr("vm-1"), addr("vm-2"), addr("vm-3")
AGENT = addr("alice-agent")


def sign(address: str, message: bytes) -> str:
    return hashlib.sha256(address.encode() + message).hexdigest() * 2


def verify(address, message, signature):
    return signature == sign(address, message)


def person_machine(person, name, address, **kw):
    return dm.build_machine(person, name, addresses=[address], spec=SPEC, fingerprint=FP, joined_at=T0, **kw)


def vm(name="build-box", address=VM1, department=FINA, **kw):
    kw.setdefault("kind", "cloud_vm")
    return dm.build_machine(None, name, addresses=[address], spec=SPEC, fingerprint=FP, joined_at=T0,
                            owner={"department": department}, **kw)


def agent_record(person=ALICE, machine="laptop", name="scribe", address=AGENT):
    return dm.build_agent_identity(person, machine, name, address=address, environment="claude-code",
                                   responsible=person, created_at=T0)


@pytest.fixture()
def book(tmp_path):
    chain = ChainedMnembook()
    b = Databook(Archiver(ContentStore(LocalDirBackend(str(tmp_path))), chain),
                 channel_id=9, book_uuid="DIR", key=generate_key())
    b.chain = chain
    return b


# ---- 1. the record: owner and kind ----------------------------------------------------------------------------

def test_a_department_machine_has_an_owner_and_no_person():
    r = vm()
    assert "person" not in r and r["owner"] == {"department": FINA} and r["kind"] == "cloud_vm"
    assert dm.owner_of(r) == ("department", FINA) and dm.is_department_machine(r)
    assert dm.machine_path_of(r) == "/departments/finance.accounts/machines/build-box/machine.yobj"


def test_a_person_machine_without_owner_or_kind_is_unchanged_and_reads_as_workstation():
    r = person_machine(ALICE, "laptop", A_LAP)
    assert "owner" not in r and "kind" not in r                              # no churn for every existing record
    assert dm.owner_of(r) == ("person", ALICE) and dm.kind_of(r) == "workstation"
    assert not dm.is_department_machine(r)


def test_an_existing_1_1_0_record_reads_as_its_persons_workstation():
    old = {k: v for k, v in person_machine(ALICE, "laptop", A_LAP).items()}
    assert dm.owner_of(old) == ("person", ALICE) and dm.kind_of(old) == "workstation"
    legacy = {k: v for k, v in old.items() if k != "addresses"}
    legacy["machine_address"] = A_LAP
    assert dm.owner_of(legacy) == ("person", ALICE)


def test_a_person_machine_may_say_owner_person_and_a_kind():
    r = person_machine(ALICE, "laptop", A_LAP, owner={"person": ALICE}, kind="workstation")
    assert r["owner"] == {"person": ALICE} and r["kind"] == "workstation"


@pytest.mark.parametrize("person,owner", [
    (ALICE, {"department": FINA}),                           # a person AND a department
    (None, None),                                            # neither
    (None, {"person": ALICE}),                               # an owner person with no person
    (ALICE, {"person": BOB}),                                # another person's name on the record
    (None, {"department": FINA, "person": ALICE}),           # both in the owner
    (None, {"department": ALICE}),                           # an address is not a department
    (None, {"department": "finance"}),                       # not a namespace path
    (None, {}),
])
def test_exactly_one_owner_a_person_or_a_department(person, owner):
    with pytest.raises(ValueError):
        dm.build_machine(person, "box", addresses=[VM1], spec=SPEC, fingerprint=FP, joined_at=T0, owner=owner)


def test_kind_is_closed_and_a_department_machine_holds_no_root():
    with pytest.raises(ValueError, match="kind"):
        vm(kind="mainframe")
    for k in dm.MACHINE_KINDS:
        assert vm(kind=k)["kind"] == k
    with pytest.raises(ValueError, match="no root"):
        vm(holds_root=True)


def test_the_machine_type_is_1_3_0_with_owner_and_kind_and_person_optional():
    t = dm.MACHINE_LOCAL_TYPE
    assert t["$version"] == "1.4.0" and "owner" in t["schema"]["properties"] and "kind" in t["schema"]["properties"]
    assert "person" not in t["schema"]["required"] and set(dm.MACHINE_KINDS) == {"workstation", "cloud_vm",
                                                                                 "cloud_run", "unclassified"}


# ---- the writers over a real book ---------------------------------------------------------------------------------

def test_file_machine_files_a_department_machine_strictly_and_anchors_once(book):
    out = dm.file_machine(book, vm(), signer="s", committed_at=T0)
    assert out is not None and not book.pending
    stored = book.read_record(dm.department_machine_path(FINA, "build-box"))
    assert stored["owner"] == {"department": FINA} and "person" not in stored and stored["ytype_version"] == "1.4.0"
    assert dm.file_machine(book, vm(), signer="s", committed_at=T1) is None          # unchanged: no anchor


def test_the_directory_reads_department_machines_beside_the_peoples(book):
    dm.file_machine(book, person_machine(ALICE, "laptop", A_LAP), signer="s", committed_at=T0)
    dm.file_machine(book, vm(), signer="s", committed_at=T0)
    recs = dm.directory_records(book)
    assert {dm.owner_of(r) for r in recs if r["ytype"] == dm.MACHINE_YTYPE} == {("person", ALICE),
                                                                                ("department", FINA)}
    assert [r["machine"] for r in dm.person_records(book, ALICE)] == ["laptop"]      # a person's folder: theirs only


def test_a_department_machine_never_takes_a_persons_or_an_agents_or_another_machines_address(book):
    dm.file_machine(book, person_machine(ALICE, "laptop", A_LAP), signer="s", committed_at=T0)
    dm.file_machine(book, vm(), signer="s", committed_at=T0)
    with pytest.raises(ValueError, match="already claimed"):                    # a person's machine address
        dm.file_machine(book, vm("box2", A_LAP), signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="already claimed"):                    # another department machine's
        dm.file_machine(book, vm("box3", VM1, department=HR), signer="s", committed_at=T1)
    # a person's machine cannot take a department machine's address either
    with pytest.raises(ValueError, match="already claimed"):
        dm.file_machine(book, person_machine(BOB, "box", VM1), signer="s", committed_at=T1)


def test_an_agent_address_is_never_a_department_machines_and_an_agent_is_never_an_owner():
    records = [person_machine(ALICE, "laptop", A_LAP), agent_record()]
    with pytest.raises(ValueError, match="already claimed"):
        dm.check_new_machine(records, vm("box", AGENT))
    # the person named by a machine record is an agent's address: refused
    with pytest.raises(ValueError, match="never an owner"):
        dm.check_new_machine(records, person_machine(AGENT, "box", VM2))


def test_a_department_machine_name_is_unique_per_department_and_never_reinstated(book):
    dm.file_machine(book, vm(), signer="s", committed_at=T0)
    recs = dm.directory_records(book)
    with pytest.raises(ValueError, match="already has a machine named"):
        dm.check_new_machine(recs, vm("build-box", VM2))                          # same department, same name
    dm.check_new_machine(recs, vm("build-box", VM2, department=HR))              # another department: fine
    dm.retire_department_machine(book, FINA, "build-box", retired_at=T1, signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="retired"):
        dm.check_new_machine(dm.directory_records(book), vm("build-box", VM1))


def test_retiring_a_department_machine_retires_every_address_once(book):
    two = dm.build_machine(None, "box", addresses=[VM1, VM2], spec=SPEC, fingerprint=FP, joined_at=T0,
                           owner={"department": FINA}, kind="cloud_run")
    dm.file_machine(book, two, signer="s", committed_at=T0)
    assert dm.retire_department_machine(book, FINA, "box", retired_at=T1, signer="s", committed_at=T1)
    rec = book.read_record(dm.department_machine_path(FINA, "box"))
    assert rec["status"] == "retired" and [a["status"] for a in rec["addresses"]] == ["retired", "retired"]
    assert dm.retire_department_machine(book, FINA, "box", retired_at=T2, signer="s", committed_at=T2) is None
    with pytest.raises(ValueError, match="no machine named"):
        dm.retire_department_machine(book, HR, "box", retired_at=T2, signer="s", committed_at=T2)


# ---- 4. seats: never a namespace actant ---------------------------------------------------------------------------

def test_seating_a_department_machine_as_a_namespace_actant_is_refused_but_books_and_listening_pass():
    rs = [vm()]
    why = dept.seat_refusal(rs, VM1, "writer", namespace=True)
    assert why and "never an actant of a namespace" in why
    assert dept.seat_refusal(rs, VM1, "reader", namespace=True) is None           # a listener seat on the channel
    assert dept.seat_refusal(rs, VM1, "writer", namespace=False) is None          # a book seat, just in time
    assert dept.seat_refusal(rs, A_LAP, "writer", namespace=True) is None         # not a machine's address: not this rule's


def test_a_retired_department_machine_is_never_seated_again():
    r = dm._rebuilt(dict(vm(), status="retired", retired_at=T1,
                         addresses=[dict(a, status="retired") for a in vm()["addresses"]]))
    assert "retired" in dept.seat_refusal([r], VM1, "reader", namespace=False)


def test_the_reconcile_flags_a_machine_that_is_a_namespace_actant_and_a_retired_one_still_seated():
    retired = dm._rebuilt(dict(vm("old", VM2), status="retired", retired_at=T1,
                               addresses=[dict(a, status="retired") for a in vm("old", VM2)["addresses"]]))
    seats = {FINA: {"actants": [VM1, A_LAP], "listeners": [VM2, A_LAP]}, HR: {"actants": [], "listeners": []}}
    out = dept.findings([vm(), retired], seats)
    assert [(f["problem"], f["machine"], f["on"]) for f in out] == [("namespace_actant", "build-box", FINA),
                                                                     ("retired_still_seated", "old", FINA)]
    assert dept.findings([vm()], {FINA: {"actants": [A_LAP], "listeners": [VM1]}}) == []   # a listener is fine


# ---- registering: who may ask ---------------------------------------------------------------------------------------

def _people():
    return [person_machine(ALICE, "laptop", A_LAP), person_machine(ALICE, "phone", A_PHONE),
            person_machine(BOB, "laptop", B_LAP), agent_record()]


def test_an_actant_of_the_department_or_the_custodian_may_register_its_machine():
    rs = _people()
    assert dept.registration_refusal(rs, A_LAP, FINA, actants=[A_LAP]) is None                 # their own seat
    assert dept.registration_refusal(rs, ALICE, FINA, actants=[A_PHONE]) is None               # the person, via a machine
    assert dept.registration_refusal(rs, A_PHONE, FINA, actants=[A_LAP]) is None               # another of their machines
    assert dept.registration_refusal(rs, "5Custodian", FINA, actants=[], custodians=["5Custodian"]) is None


def test_a_person_with_no_seat_in_the_department_cannot_register_for_it():
    rs = _people()
    why = dept.registration_refusal(rs, B_LAP, FINA, actants=[A_LAP])
    assert why and "no actant seat" in why
    # a seat in ANOTHER department does not count: the actants passed are this department's
    assert dept.registration_refusal(rs, B_LAP, HR, actants=[B_LAP]) is None
    assert dept.registration_refusal(rs, B_LAP, FINA, actants=[]) is not None


def test_a_listener_an_agent_and_a_machine_may_not_register():
    rs = _people() + [vm()]
    assert dept.registration_refusal(rs, B_LAP, FINA, actants=[A_LAP])                         # listeners are not actants
    assert "agent" in dept.registration_refusal(rs, AGENT, FINA, actants=[AGENT, A_LAP])
    assert "machine" in dept.registration_refusal(rs, VM1, FINA, actants=[VM1])
    assert dept.registration_refusal(rs, "", FINA, actants=[A_LAP])


def test_the_department_bundle_proves_possession_and_is_walled(book):
    def bundle(department=FINA, addresses=(VM1,), sig=None, **kw):
        ents = [{"address": a, "signature": (sig or sign(a, dept.department_signing_message(
            department, a, "build-box", NONCE)))} for a in addresses]
        return dept.build_department_bundle(department, machine="build-box", addresses=ents, spec=SPEC,
                                            fingerprint=FP, nonce=NONCE, **kw)

    good = dm.bundle_bytes(bundle())
    assert dept.read_department_bundle(good, department=FINA, machine="build-box", verify=verify,
                                       directory_records=[]) is not None
    # for another department or machine: no
    assert dept.read_department_bundle(good, department=HR, machine="build-box", verify=verify,
                                       directory_records=[]) is None
    assert dept.read_department_bundle(good, department=FINA, machine="other", verify=verify,
                                       directory_records=[]) is None
    # a signature made for the HR bundle is no proof for finance's
    hr_sig = sign(VM1, dept.department_signing_message(HR, VM1, "build-box", NONCE))
    forged = dm.bundle_bytes(bundle(sig=hr_sig))
    assert dept.read_department_bundle(forged, department=FINA, machine="build-box", verify=verify,
                                       directory_records=[]) is None
    # a person's address is not a department machine's
    claimed = dm.bundle_bytes(bundle(addresses=(A_LAP,)))
    assert dept.read_department_bundle(claimed, department=FINA, machine="build-box", verify=verify,
                                       directory_records=_people()) is None
    # a bundle with a person smuggled in is not a department bundle
    doc = json.loads(good)
    doc["person"] = ALICE
    assert dept.read_department_bundle(json.dumps(doc).encode(), department=FINA, machine="build-box",
                                       verify=verify, directory_records=[]) is None
    with pytest.raises(ValueError, match="verifier"):
        dept.read_department_bundle(good, department=FINA, machine="build-box", verify=None, directory_records=[])


# ---- 2. who may connect ---------------------------------------------------------------------------------------------

M = vm()


def test_an_actant_operates_and_a_listener_views_from_an_active_machine_address():
    d = dept.connect_decision(M, [A_LAP], [A_LAP], [A_LAP])
    assert d["allowed"] and d["mode"] == "operate" and d["address"] == A_LAP
    v = dept.connect_decision(M, [A_LAP], [B_LAP], [A_LAP])
    assert v["allowed"] and v["mode"] == "view"


def test_a_person_in_two_departments_connects_to_each_machine_by_that_departments_seat():
    fin, hr = vm("fin-box", VM1, FINA), vm("hr-box", VM2, HR)
    seats = {FINA: ([A_LAP], [A_LAP]), HR: ([], [A_PHONE])}                      # operate in finance, view in hr
    assert dept.connect_decision(fin, [A_LAP, A_PHONE], *seats[FINA])["mode"] == "operate"
    d = dept.connect_decision(hr, [A_LAP, A_PHONE], *seats[HR])
    assert d["mode"] == "view" and d["address"] == A_PHONE                       # a different machine of theirs
    assert not dept.connect_decision(fin, [B_LAP], *seats[FINA])["allowed"]      # not Bob, who sits in neither


def test_two_machines_of_one_person_either_seated_address_is_enough():
    assert dept.connect_decision(M, [A_LAP, A_PHONE], [A_PHONE], [A_PHONE])["address"] == A_PHONE
    assert dept.connect_decision(M, [A_LAP, A_PHONE], [A_LAP], [A_LAP])["address"] == A_LAP


def test_removing_the_seat_ends_the_right_at_once_there_is_no_cache():
    assert dept.connect_decision(M, [A_LAP], [A_LAP], [A_LAP])["allowed"]
    gone = dept.connect_decision(M, [A_LAP], [], [])
    assert not gone["allowed"] and "no active machine address" in gone["reason"]


def test_a_retired_machine_an_inactive_person_and_a_persons_machine_refuse_to_connect():
    retired = dm._rebuilt(dict(M, status="retired", retired_at=T1, addresses=[dict(a, status="retired")
                                                                               for a in M["addresses"]]))
    assert "retired" in dept.connect_decision(retired, [A_LAP], [A_LAP], [])["reason"]
    assert "suspended" in dept.connect_decision(M, [A_LAP], [A_LAP], [], person_status="suspended")["reason"]
    assert "belongs to a person" in dept.connect_decision(person_machine(ALICE, "x", A_PHONE), [A_LAP], [A_LAP],
                                                          [])["reason"]
    assert "no such machine" in dept.connect_decision(None, [A_LAP], [A_LAP], [])["reason"]


def test_the_root_and_agents_and_the_machine_itself_never_count_as_the_connecting_persons_seat():
    rs = _people()
    identity = [{"address": ALICE, "status": "active"}, {"address": A_LAP, "status": "active"}]
    mine = dept.person_addresses_for(identity, rs)
    assert ALICE not in mine and AGENT not in mine and set(mine) == {A_LAP, A_PHONE}
    assert not dept.connect_decision(M, [], [ALICE, AGENT], [ALICE, AGENT])["allowed"]
    # the machine's own address seated as actant gives nobody a way in
    assert not dept.connect_decision(M, [VM1], [VM1], [VM1])["allowed"]
    # a revoked address of the person is not an active machine address
    revoked = [{"address": ALICE, "status": "active"}, {"address": A_PHONE, "status": "revoked"}]
    assert dept.person_addresses_for(revoked, rs) == [A_LAP]
    # a retired machine's address is not active
    retired = dm._rebuilt(dict(person_machine(ALICE, "phone", A_PHONE), status="retired", retired_at=T1,
                               addresses=[dict(a, status="retired") for a in
                                          person_machine(ALICE, "phone", A_PHONE)["addresses"]]))
    assert dept.person_addresses_for(identity, [person_machine(ALICE, "laptop", A_LAP), retired]) == [A_LAP]


# ---- the challenge --------------------------------------------------------------------------------------------------

def test_the_challenge_names_everything_and_the_gate_checks_the_signature():
    msg = dept.connect_challenge(FINA, "build-box", H_ALICE, A_LAP, NONCE, T0)
    assert msg.startswith(dept.CONNECT_SIGNING_DOMAIN)
    sig = sign(A_LAP, msg)
    assert dept.verify_connect(verify, FINA, "build-box", H_ALICE, A_LAP, NONCE, T0, sig)
    for args in [(HR, "build-box", H_ALICE, A_LAP, NONCE, T0), (FINA, "other", H_ALICE, A_LAP, NONCE, T0),
                 (FINA, "build-box", H_BOB, A_LAP, NONCE, T0), (FINA, "build-box", H_ALICE, A_PHONE, NONCE, T0),
                 (FINA, "build-box", H_ALICE, A_LAP, NONCE2, T0), (FINA, "build-box", H_ALICE, A_LAP, NONCE, T1)]:
        assert not dept.verify_connect(verify, *args, sig), args                     # a replay for anything else
    assert not dept.verify_connect(lambda *a: 1 / 0, FINA, "build-box", H_ALICE, A_LAP, NONCE, T0, sig)


def test_a_challenge_is_fresh_for_five_minutes_and_not_from_the_future():
    assert dept.challenge_fresh("2026-12-08T10:00:00Z", "2026-12-08T10:04:00Z") is None
    assert "older" in dept.challenge_fresh("2026-12-08T10:00:00Z", "2026-12-08T10:06:00Z")
    assert "future" in dept.challenge_fresh("2026-12-08T10:05:00Z", "2026-12-08T10:00:00Z")
    assert dept.challenge_fresh("not a time", T0)


# ---- 3. the session log ---------------------------------------------------------------------------------------------

def test_the_session_log_is_append_only_and_a_nonce_is_used_once(book):
    dm.file_machine(book, vm(), signer="s", committed_at=T0)
    s1 = dm.build_machine_session(FINA, "build-box", person=H_ALICE, address=A_LAP, at=T1, mode="operate",
                                  nonce=NONCE)
    assert dm.file_machine_session(book, s1, signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="already used"):                       # a replayed challenge
        dm.file_machine_session(book, s1, signer="s", committed_at=T2)
    s2 = dm.build_machine_session(FINA, "build-box", person=H_BOB, address=B_LAP, at=T2, mode="view", nonce=NONCE2)
    dm.file_machine_session(book, s2, signer="s", committed_at=T2)
    log = dm.list_machine_sessions(book, FINA, "build-box")
    assert [(s["person"], s["address"], s["at"], s["mode"]) for s in log] == [
        (H_ALICE, A_LAP, T1, "operate"), (H_BOB, B_LAP, T2, "view")]
    assert book.read_record(dm.machine_session_path(FINA, "build-box", NONCE)) == s1 | {"ytype_version": "1.0.0"}
    # the log does not leak into the directory's machine reads
    assert [r["machine"] for r in dm.directory_records(book)] == ["build-box"]


def test_a_session_needs_an_active_department_machine_and_a_real_handle(book):
    s = dm.build_machine_session(FINA, "build-box", person=H_ALICE, address=A_LAP, at=T1, mode="view", nonce=NONCE)
    with pytest.raises(ValueError, match="no active machine"):
        dm.file_machine_session(book, s, signer="s", committed_at=T1)
    dm.file_machine(book, vm(), signer="s", committed_at=T0)
    dm.retire_department_machine(book, FINA, "build-box", retired_at=T1, signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="no active machine"):
        dm.file_machine_session(book, s, signer="s", committed_at=T2)
    for bad in (ALICE, "short", "UPPERCASE"):
        with pytest.raises(ValueError, match="handle"):
            dm.build_machine_session(FINA, "build-box", person=bad, address=A_LAP, at=T1, mode="view", nonce=NONCE)
    with pytest.raises(ValueError, match="mode"):
        dm.build_machine_session(FINA, "build-box", person=H_ALICE, address=A_LAP, at=T1, mode="admin", nonce=NONCE)


# ---- attribution ---------------------------------------------------------------------------------------------------

HANDLES = {ALICE: H_ALICE, BOB: H_BOB}


def test_a_record_a_department_machine_signs_carries_the_acting_persons_handle():
    rs = _people() + [vm()]
    log = [{"person": H_ALICE, "machine": "build-box", "department": FINA}]
    who = dept.acting_person(rs, VM1, claimed=H_ALICE, handle_of=HANDLES.get, sessions=log, connect_ok=True)
    assert who == H_ALICE
    stamped = dept.acting({"ytype": "x", "name": "r"}, who)
    assert stamped["acting"] == H_ALICE
    with pytest.raises(ValueError, match="already names"):
        dept.acting(stamped, H_BOB)
    with pytest.raises(ValueError, match="no session"):                          # Bob never connected
        dept.acting_person(rs, VM1, claimed=H_BOB, handle_of=HANDLES.get, sessions=log, connect_ok=True)
    with pytest.raises(ValueError, match="connect check now"):                   # unchecked is not allowed
        dept.acting_person(rs, VM1, claimed=H_ALICE, handle_of=HANDLES.get, sessions=log)
    with pytest.raises(ValueError, match="connect check now"):                   # Alice's seat is gone now
        dept.acting_person(rs, VM1, claimed=H_ALICE, handle_of=HANDLES.get, sessions=log, connect_ok=False)
    with pytest.raises(ValueError, match="names the person"):
        dept.acting_person(rs, VM1, claimed=None, handle_of=HANDLES.get, sessions=log, connect_ok=True)
    with pytest.raises(ValueError, match="handle"):
        dept.acting({}, ALICE)


def test_an_agent_hosted_on_a_department_machine_keeps_its_responsible_person():
    """An agent of Alice's runs on the department machine (or anywhere): its records carry ALICE's handle, nobody
    else's, whoever is connected to that machine and whatever the agent is told."""
    rs = _people() + [vm()]
    log = [{"person": H_BOB, "machine": "build-box", "department": FINA}]          # Bob is the one connected
    assert dept.acting_person(rs, AGENT, claimed=None, handle_of=HANDLES.get, sessions=log) == H_ALICE
    assert dept.acting_person(rs, AGENT, claimed=H_ALICE, handle_of=HANDLES.get) == H_ALICE
    with pytest.raises(ValueError, match="moves nobody's accountability"):
        dept.acting_person(rs, AGENT, claimed=H_BOB, handle_of=HANDLES.get, sessions=log)
    # and the agent is still never an actant of a namespace, hosted or not
    with pytest.raises(ValueError, match="neither"):
        dept.acting_person(rs, B_LAP, claimed=H_BOB, handle_of=HANDLES.get)
    # the agent's chain still ends at its person
    assert dm.resolve_chain(rs, AGENT).person == ALICE


def test_a_revoked_root_row_does_not_lend_its_machines_and_a_retired_requester_cannot_register():
    rows = [{"address": ALICE, "status": "revoked"}]
    assert dept.person_addresses_for(rows, _people()) == []
    retired = dm._rebuilt(dict(person_machine(ALICE, "phone", A_PHONE), status="retired", retired_at=T1,
                               addresses=[dict(a, status="retired") for a in
                                          person_machine(ALICE, "phone", A_PHONE)["addresses"]]))
    rs = [person_machine(BOB, "laptop", B_LAP), retired]
    assert "retired machine" in dept.registration_refusal(rs, A_PHONE, FINA, actants=[A_PHONE])
