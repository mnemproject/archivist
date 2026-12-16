"""B1 (docs/organization-build-plan.md): a person's machines and the named agents on them, in the directory.

Pure builders and walls first (names, the closed spec allow-list and identifier-shaped values, the fingerprint
shape, prefix-42 addresses, responsible = person), then the checks over existing records (ownership across the
WHOLE directory, by public key; identities_of; may_register_machine), then the machine bundle (proof of
possession through an injected verifier, the digest as filed), then the writers over a REAL Databook with
strict validation against the book-local types (the harness test_databook.py uses). M1 (O16): a machine has its
own addresses (`addresses[]`), the root is never one of them, and the root alone approves the first machine."""
import hashlib
import json

import pytest

from content.archiver import Archiver
from content.crypto import generate_key
from content.databook import Databook
from content.directory_machine import (AGENT_IDENTITY_YTYPE, AVAILABILITY_YTYPE, BUNDLE_KEYS, MACHINE_YTYPE,
                                      LOCAL_TYPES, SPEC_FIELDS, address_key, agent_path, availability_path,
                                      build_agent_identity, build_availability, build_machine,
                                      build_machine_bundle, bundle_bytes, bundle_path, bundle_sha256,
                                      bundle_signing_message, check_address_unclaimed, check_bundle_digest,
                                      check_new_agent, check_new_machine, machine_path, directory_records,
                                      file_agent_identity, file_availability, file_machine, identifier_shape,
                                      identities_of, machine_of_bundle_path, may_register_machine,
                                      new_bundle_nonce, person_records, read_machine_bundle, retire_machine,
                                      verify_bundle_signatures, active_machine_addresses, address_bundle_path,
                                      address_signing_message, build_address_bundle, file_machine_address,
                                      machine_address_entries, machine_addresses_of, machine_holds_root,
                                      machine_of_address_bundle_path, may_add_machine_address, primary_machine,
                                      primary_of, read_address_bundle, upgrade_machine)
from content.store import ContentStore, LocalDirBackend

from test_databook import ChainedMnembook

# the well-known dev accounts: real prefix-42 ss58s with valid checksums
PERSON = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"     # Alice
OTHER = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"      # Bob
LAPTOP = "5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y"     # Charlie
AGENT1 = "5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy"     # Dave
AGENT2 = "5HGjWAeFDfFCWPsjFQdVV2Msvz2XtMktvgocEZcCj68kUMaw"     # Eve
FERDIE = "5CiPPseXPECbkjWCa6MnjNokrgYjMqmKndv2rSnekmSK2DjL"
T0, T1, T2 = "2026-12-06T10:00:00Z", "2026-12-06T11:00:00Z", "2026-12-06T12:00:00Z"
SPEC = {"os": "macOS", "os_version": "15.2", "chip": "Apple M3", "cores": 8, "memory_gb": 16.0}
FP = "9f" * 32
NONCE = "0123456789abcdef" * 2

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _ss58(prefix: int, address: str) -> str:
    """`address`'s public key spelled under another single-byte ss58 prefix (valid checksum)."""
    n = 0
    for c in address:
        n = n * 58 + _B58.index(c)
    pk = n.to_bytes(35, "big")[1:33]
    body = bytes([prefix]) + pk
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return out


ALICE_41 = _ss58(41, PERSON)                                     # the same key, another prefix, starts with 5


def _key_addr(seed: str) -> str:
    """A prefix-42 ss58 with a valid checksum for a made-up public key (a machine-minted address)."""
    body = bytes([42]) + hashlib.blake2b(seed.encode(), digest_size=32).digest()
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return out


STUDIO = _key_addr("studio")                                     # the studio machine's own minted address
PHONE = _key_addr("phone")


def _sign(address, message):
    return hashlib.sha512(address.encode() + b"|" + message).hexdigest()       # 128 hex, like sr25519


def fake_verify(address, message, signature):
    return signature == _sign(address, message)


def _dev(machine="studio", addr=STUDIO, person=PERSON, **kw):
    kw.setdefault("spec", dict(SPEC))
    kw.setdefault("fingerprint", FP)
    kw.setdefault("joined_at", T0)
    addrs = kw.pop("addresses", None) or [addr]
    st = "retired" if kw.get("status") == "retired" else "active"
    addrs = [{"address": a, "status": st, "added_at": kw["joined_at"]} if isinstance(a, str) else a for a in addrs]
    return build_machine(person, machine, addresses=addrs, **kw)


def _agent(agent="scribe", addr=AGENT1, machine="studio", person=PERSON, **kw):
    kw.setdefault("environment", "claude-code")
    kw.setdefault("responsible", person)
    kw.setdefault("created_at", T0)
    return build_agent_identity(person, machine, agent, address=addr, **kw)


# ---- builders ---------------------------------------------------------------------------------------------

def test_machine_shape_and_stable_uuid():
    d = _dev()
    assert d["ytype"] == MACHINE_YTYPE and d["machine"] == "studio"
    assert d["addresses"] == [{"address": STUDIO, "status": "active", "added_at": T0}]
    assert "machine_address" not in d and "holds_root" not in d
    assert d["spec"] == SPEC and d["status"] == "active" and "retired_at" not in d
    for f in ("ytype_label", "name", "label", "description", "uuid", "graph"):
        assert f in d
    assert _dev(spec={"os": "Linux"})["uuid"] == d["uuid"]           # same person + machine → same record
    assert _dev("laptop", LAPTOP)["uuid"] != d["uuid"]


def test_paths():
    aa = PERSON[1:3]
    assert machine_path(PERSON, "studio") == f"/actants/{aa}/{PERSON}/machines/studio/machine.yobj"
    assert agent_path(PERSON, "studio", "scribe") == \
        f"/actants/{aa}/{PERSON}/machines/studio/identities/scribe.yobj"
    assert availability_path(PERSON) == f"/actants/{aa}/{PERSON}/availability.yobj"


@pytest.mark.parametrize("name", ["", "Studio", "studio_mac", "-studio", "a" * 41, "stu dio", "stu/dio", None, 7])
def test_names_are_slugs(name):
    with pytest.raises(ValueError, match="name"):
        _dev(name)
    with pytest.raises(ValueError, match="name"):
        _agent(name)


def test_name_edges_pass():
    assert _dev("a")["machine"] == "a" and _dev("m" * 40)["machine"] == "m" * 40
    assert _dev("mac-mini-2")["machine"] == "mac-mini-2"


# ---- the spec wall: a closed allow-list, typed, and no identifier-shaped value ----------------------------

def test_every_allowed_field_files():
    full = {"os": "macOS", "os_version": "15.2", "model": "MacBookPro18,3", "chip": "Apple M1 Pro",
            "cores": 10, "memory_gb": 32, "disk_total_gb": 994.66, "disk_free_gb": 120.5,
            "room_version": "0.14.2", "claude_environments": "claude-code, claude-app",
            "capabilities": "camera, microphone"}
    assert set(full) == set(SPEC_FIELDS)
    assert _dev(spec=full)["spec"] == full


@pytest.mark.parametrize("key", ["serial", "serial_number", "hardware_uuid", "platform_uuid", "udid", "imei",
                                 "mac_address", "SERIAL", "UDID", "machine_udid", "udid_hash", "imei2",
                                 "imei_number", "meid", "iccid", "ecid", "en0_mac_address", "primary_mac_address",
                                 "mac", "macaddr", "mac_addr", "hwaddr", "wifi_address", "bluetooth_address",
                                 "machine_id", "machine-id", "guid", "hw_id", "hardware_id", "platform_id",
                                 "board_id", "sn", "ser_ial", "s.e.r.i.a.l", "OS", "Os", "hostname", "uuid"])
def test_keys_outside_the_allow_list_are_refused(key):
    with pytest.raises(ValueError, match="spec may record only"):
        _dev(spec={"os": "macOS", key: "x"})


@pytest.mark.parametrize("value", [
    "6F9619FF-8B86-D011-B42D-00C04FC964FF",          # a UUID
    "6f9619ff8b86d011b42d00c04fc964ff",              # a UUID without dashes
    "a4:83:e7:12:34:56", "A4-83-E7-12-34-56", "a483.e712.3456",   # MAC addresses
    "353456789012345",                               # an IMEI (15 digits)
    "deadbeefcafe",                                  # a long hex run
    "C02ABC123XYZ", "C02XL0GSJGH5",                  # serial-like upper runs
    "JBSWY3DPEHPK3PXP",                              # base32
    "k7q2mx9fk7q2mx9f",                              # a long lower alnum run
    "MacBookPro18,3 serial C02ABC", "SerialNo", "has a SERIAL in it",
])
def test_identifier_shaped_values_are_refused(value):
    assert identifier_shape(value)
    with pytest.raises(ValueError, match="identifiers are never recorded"):
        _dev(spec={"model": value})


@pytest.mark.parametrize("value", ["macOS", "15.2", "MacBookPro18,3", "Mac15,6", "Apple M3 Max", "0.14.2",
                                   "Ubuntu 24.04 LTS", "x86_64", "claude-code, claude-app", "macOS 15.2 (24C101)"])
def test_ordinary_values_pass(value):
    assert identifier_shape(value) is None
    assert _dev(spec={"model": value})["spec"]["model"] == value


@pytest.mark.parametrize("spec", [{"cores": True}, {"cores": 8.5}, {"cores": -1}, {"cores": "8"},
                                  {"memory_gb": float("nan")}, {"memory_gb": float("inf")}, {"memory_gb": -2},
                                  {"memory_gb": "16"}, {"os": 15}, {"os": None}, {"os": ["macOS"]},
                                  {"os": "x" * 201}, {"os": "two\nlines"}, {"os": "sep line"}, ["os"]])
def test_spec_values_are_typed(spec):
    with pytest.raises(ValueError, match="spec"):
        _dev(spec=spec)


def test_empty_spec_is_allowed():
    assert _dev(spec={})["spec"] == {}


@pytest.mark.parametrize("fp", ["", None, 5, "9F" * 32, "9f" * 31, "9f" * 33, "C02ABC123XYZ",
                                "6F9619FF-8B86-D011-B42D-00C04FC964FF", " " + "9f" * 32, "g" * 64])
def test_fingerprint_is_64_lowercase_hex(fp):
    with pytest.raises(ValueError, match="fingerprint"):
        _dev(fingerprint=fp)


def test_machine_addresses_and_status():
    with pytest.raises(ValueError, match="address"):
        _dev(addr="5notanaddress")
    with pytest.raises(ValueError, match="address"):
        _dev(addr="5Grwva1111111111111111111111111111111111111111")     # shape only, bad checksum
    with pytest.raises(ValueError, match="address"):
        _dev(addr=_ss58(41, STUDIO))                                     # another prefix
    with pytest.raises(ValueError, match="person"):
        _dev(person="alice")
    with pytest.raises(ValueError, match="status"):
        _dev(status="lost")
    with pytest.raises(ValueError, match="retired_at"):
        _dev(status="retired")
    with pytest.raises(ValueError, match="no retired_at"):
        _dev(retired_at=T1)
    for bad in ("yesterday", "2026-12-06", "2026-12-06 10:00:00"):
        with pytest.raises(ValueError, match="joined_at"):
            _dev(joined_at=bad)
    assert _dev(status="retired", retired_at=T1)["retired_at"] == T1


def test_agent_shape_and_walls():
    a = _agent()
    assert a["ytype"] == AGENT_IDENTITY_YTYPE and a["responsible"] == PERSON and a["status"] == "active"
    with pytest.raises(ValueError, match="responsible"):
        _agent(responsible=OTHER)
    with pytest.raises(ValueError, match="environment"):
        _agent(environment="cursor")
    with pytest.raises(ValueError, match="never the person's"):
        _agent(addr=PERSON)
    for env in ("claude-code", "claude-app", "cloud-routine", "other"):
        assert _agent(environment=env)["environment"] == env


def test_availability_has_main_and_no_hours():
    a = build_availability(PERSON, main="studio", updated_at=T0)
    assert a["ytype"] == AVAILABILITY_YTYPE and a["main"] == "studio"
    assert not {"hours", "online", "presence"} & set(a)
    with pytest.raises(ValueError):
        build_availability(PERSON, main="Studio", updated_at=T0)


# ---- addresses and ownership across the WHOLE directory -----------------------------------------------------

def test_address_key_sees_one_key_under_two_prefixes():
    assert ALICE_41 != PERSON and ALICE_41.startswith("5")
    assert address_key(ALICE_41) == address_key(PERSON)
    assert address_key(LAPTOP) != address_key(PERSON)


def test_an_alias_of_a_claimed_address_is_still_claimed():
    with pytest.raises(ValueError, match="already claimed"):
        check_address_unclaimed([_dev("studio", LAPTOP)], _ss58(41, LAPTOP), person=PERSON, machine="other")


def test_a_taken_name_is_refused():
    with pytest.raises(ValueError, match="already has a machine named 'studio'"):
        check_new_machine([_dev()], _dev("studio", LAPTOP))


def test_an_address_already_a_machine_is_refused():
    with pytest.raises(ValueError, match="already claimed"):
        check_new_machine([_dev(), _dev("laptop", LAPTOP)], _dev("other", LAPTOP))


def test_retired_machines_still_hold_their_name_and_address():
    retired = _dev("laptop", LAPTOP, status="retired", retired_at=T1)
    with pytest.raises(ValueError, match="already has"):
        check_new_machine([retired], _dev("laptop", FERDIE))
    with pytest.raises(ValueError, match="already claimed"):
        check_new_machine([retired], _dev("other", LAPTOP))


def test_same_machine_refile_passes():
    check_new_machine([_dev()], _dev(spec={"os": "Linux"}))


def test_person_b_cannot_claim_person_as_machine_or_agent_address():
    a_records = [_dev(), _dev("laptop", LAPTOP), _agent()]
    with pytest.raises(ValueError, match="already claimed"):                    # A's machine
        check_new_machine(a_records, _dev("borrowed", LAPTOP, person=OTHER))
    with pytest.raises(ValueError, match="already claimed"):                    # A's agent, as B's machine
        check_new_machine(a_records, _dev("borrowed", AGENT1, person=OTHER))
    with pytest.raises(ValueError, match="already claimed"):                    # A themself, as B's machine
        check_new_machine(a_records, _dev("borrowed", PERSON, person=OTHER))
    b_machine = _dev("box", FERDIE, person=OTHER)
    with pytest.raises(ValueError, match="already claimed"):                    # A's agent, as B's agent
        check_new_agent(a_records + [b_machine], _agent("copy", AGENT1, machine="box", person=OTHER))
    with pytest.raises(ValueError, match="already claimed"):                    # A's machine, as B's agent
        check_new_agent(a_records + [b_machine], _agent("copy", LAPTOP, machine="box", person=OTHER))


def test_agent_uniqueness():
    check_new_agent([_agent()], _agent())
    with pytest.raises(ValueError, match="already has an agent named"):
        check_new_agent([_agent()], _agent(addr=AGENT2))
    with pytest.raises(ValueError, match="already claimed"):
        check_new_agent([_agent()], _agent("helper", AGENT1))
    with pytest.raises(ValueError, match="already claimed"):                    # the machine's own address
        check_new_agent([_dev("laptop", LAPTOP)], _agent("helper", LAPTOP, machine="laptop"))


def test_identities_of():
    recs = [_dev(), _dev("laptop", LAPTOP, status="retired", retired_at=T1), _agent(),
            _agent("helper", AGENT2, status="retired", retired_at=T1),
            _agent("ghost", FERDIE, machine="laptop")]                # active agent on a retired machine
    assert identities_of(recs) == [STUDIO, AGENT1]                    # never the root
    assert identities_of([]) == []


@pytest.mark.parametrize("status", ["activ", "Active", None, "ACTIVE", " active"])
def test_identities_of_counts_only_the_exact_active(status):
    d, a = _dev(), _agent()
    d["status"], a["status"] = status, status
    assert identities_of([d, a]) == []
    assert identities_of([_dev(), a]) == [STUDIO]                     # the typo'd agent is left out too


def test_may_register_machine():
    # the FIRST machine: approved by the ROOT only (the person's own address), never by the new machine itself
    assert may_register_machine([], PERSON, PERSON)
    assert may_register_machine([], ALICE_41, PERSON)                           # compared by key
    assert not may_register_machine([], LAPTOP, PERSON)                         # a machine cannot approve itself
    assert not may_register_machine([], OTHER, PERSON)
    recs = [_dev()]
    assert may_register_machine(recs, PERSON, PERSON)                           # the root, after the first
    assert may_register_machine(recs, STUDIO, PERSON)                           # an active machine address
    assert not may_register_machine(recs, OTHER, PERSON)
    assert not may_register_machine(recs, LAPTOP, PERSON)                       # an address nobody listed
    retired = [_dev(status="retired", retired_at=T1), _dev("laptop", LAPTOP)]
    assert not may_register_machine(retired, STUDIO, PERSON)                    # a retired machine signs nothing
    assert may_register_machine(retired, LAPTOP, PERSON)
    assert not may_register_machine([_dev(person=OTHER, addr=LAPTOP)], LAPTOP, PERSON)   # another person's


def test_an_agent_never_registers_a_machine():
    recs = [_dev(), _agent()]
    assert not may_register_machine(recs, AGENT1, PERSON)
    assert not may_register_machine([_agent()], AGENT1, PERSON)                 # not even as a "first" machine
    assert not may_add_machine_address(recs, AGENT1, PERSON)


def test_a_retired_address_on_an_active_machine_signs_nothing():
    m = _dev(addresses=[{"address": STUDIO, "status": "retired", "added_at": T0}, PHONE])
    assert not may_register_machine([m], STUDIO, PERSON)
    assert may_register_machine([m], PHONE, PERSON)
    assert may_add_machine_address([m], PHONE, PERSON) and not may_add_machine_address([m], STUDIO, PERSON)


def test_a_person_whose_machines_are_all_retired_keeps_their_root():
    all_retired = [_dev(status="retired", retired_at=T1), _dev("laptop", LAPTOP, status="retired", retired_at=T1)]
    assert may_register_machine(all_retired, PERSON, PERSON)                    # the words recreate the root
    assert not may_register_machine(all_retired, LAPTOP, PERSON)


# ---- the machine bundle: pointer-only, proof of possession -------------------------------------------------

def _bundle(person=PERSON, machine="laptop", addr=LAPTOP, agents=(), sign_as=None, addresses=None, **kw):
    kw.setdefault("spec", dict(SPEC))
    kw.setdefault("fingerprint", FP)
    kw.setdefault("nonce", NONCE)
    signed = []
    for a in agents:
        a = dict(a)
        a.setdefault("environment", "claude-code")
        a.setdefault("signature", _sign(a["address"], bundle_signing_message(person, a["address"], machine,
                                                                              kw["nonce"], "agent")))
        signed.append(a)
    sig = kw.pop("machine_signature", None)
    if addresses is None:
        addresses = [{"address": addr, "signature": sig or _sign(sign_as or addr, bundle_signing_message(
            person, addr, machine, kw["nonce"]))}]
    else:
        addresses = [e if isinstance(e, dict) else
                     {"address": e, "signature": _sign(e, bundle_signing_message(person, e, machine, kw["nonce"]))}
                     for e in addresses]
    return build_machine_bundle(person, machine=machine, addresses=addresses, agents=signed, **kw)


def _read(b, person=PERSON, machine="laptop", records=(), verify=fake_verify):
    return read_machine_bundle(bundle_bytes(b), person=person, machine=machine, verify=verify,
                              directory_records=list(records))


def test_bundle_shape_and_paths():
    b = _bundle(main=True, agents=[{"agent": "scribe", "address": AGENT1}])
    assert set(b) == BUNDLE_KEYS and b["person"] == PERSON and b["main"] is True
    assert b["agents"][0]["agent"] == "scribe" and "signature" in b["agents"][0]
    assert [e["address"] for e in b["addresses"]] == [LAPTOP] and b["holds_root"] is False
    assert bundle_path("laptop") == "/machines/pending/laptop.json"
    assert machine_of_bundle_path("/machines/pending/laptop.json") == "laptop"


@pytest.mark.parametrize("bad", ["/machines/pending/Laptop.json", "/machines/pending/a/b.json",
                                 "/machines/laptop.json", None, "/machines/pending/laptop.json\n",
                                 "/x/machines/pending/laptop.json", "machines/pending/laptop.json",
                                 "/machines/pending/laptop.json/extra", "/machines/pending/laptop.jsonx"])
def test_bundle_path_is_exact(bad):
    assert machine_of_bundle_path(bad) is None


@pytest.mark.parametrize("nonce", ["short", "0123456789ABCDEF" * 2, "0123456789abcdef" * 2 + "\n",
                                   "f" * 31, "f" * 65, None, 7])
def test_bundle_nonce_is_lowercase_hex_of_128_bits_or_more(nonce):
    with pytest.raises(ValueError, match="nonce"):
        build_machine_bundle(PERSON, machine="laptop", addresses=[{"address": LAPTOP, "signature": "ab" * 64}],
                            spec={}, fingerprint=FP, nonce=nonce)


def test_new_nonces_differ_and_pass():
    a, b = new_bundle_nonce(), new_bundle_nonce()
    assert a != b and len(a) == 32
    assert bundle_sha256(_bundle(nonce=a)) != bundle_sha256(_bundle(nonce=b))   # no guessing oracle


def test_bundle_digest_is_over_the_bytes_as_filed():
    b = _bundle()
    raw = bundle_bytes(b)
    assert bundle_sha256(raw) == bundle_sha256(b)
    assert bundle_bytes(dict(reversed(list(b.items())))) == raw                # key order does not matter
    assert check_bundle_digest(raw, bundle_sha256(raw))
    pretty = json.dumps(b, indent=2).encode()                                   # the same bundle, other bytes
    assert not check_bundle_digest(pretty, bundle_sha256(raw))                  # never re-canonicalised
    assert check_bundle_digest(pretty, hashlib.sha256(pretty).hexdigest())
    assert not check_bundle_digest(raw, bundle_sha256(raw).upper())
    assert not check_bundle_digest(raw.decode(), bundle_sha256(raw))


@pytest.mark.parametrize("kw, match", [
    ({"spec": {"os": "macOS", "serial_number": "C02"}}, "spec may record only"),
    ({"spec": {"model": "C02ABC123XYZ"}}, "identifiers"),
    ({"machine": "Laptop"}, "name"),
    ({"addr": "5nope"}, "address"),
    ({"addr": PERSON}, "root"),                                                       # the root is never a machine's
    ({"addresses": [LAPTOP, _ss58(42, LAPTOP)]}, "twice"),
    ({"addresses": []}, "non-empty"),
    ({"addresses": [{"address": LAPTOP}]}, "exactly"),
    ({"holds_root": "yes"}, "holds_root"),
    ({"fingerprint": "salted:ab"}, "fingerprint"),
    ({"main": "yes"}, "main"),
    ({"machine_signature": "nothex"}, "signature"),
    ({"agents": [{"agent": "a", "address": AGENT1, "signature": "short"}]}, "signature"),
    ({"agents": [{"agent": "a", "address": AGENT1, "environment": "cursor"}]}, "environment"),
    ({"agents": [{"agent": "a", "address": AGENT1}, {"agent": "a", "address": AGENT2}]}, "twice"),
    ({"agents": [{"agent": "a", "address": AGENT1}, {"agent": "b", "address": AGENT1}]}, "another agent"),
    ({"agents": [{"agent": "a", "address": LAPTOP}]}, "machine's"),                  # the machine's own address
    ({"addresses": [LAPTOP, FERDIE], "agents": [{"agent": "a", "address": FERDIE}]}, "machine's"),
    ({"agents": [{"agent": "a", "address": _ss58(41, LAPTOP)}]}, "address"),
    ({"agents": [{"agent": "a", "address": PERSON}]}, "never the person's"),         # the person's address
])
def test_bundle_runs_the_builders_walls(kw, match):
    with pytest.raises(ValueError, match=match):
        _bundle(**kw)


def test_bundle_agent_needs_exactly_its_keys():
    with pytest.raises(ValueError, match="each agent"):
        build_machine_bundle(PERSON, machine="laptop", addresses=[{"address": LAPTOP, "signature": "ab" * 64}],
                            spec={}, fingerprint=FP, nonce=NONCE,
                            agents=[{"agent": "a", "address": AGENT1, "environment": "other"}])
    with pytest.raises(ValueError, match="agents is a list"):
        build_machine_bundle(PERSON, machine="laptop", addresses=[{"address": LAPTOP, "signature": "ab" * 64}],
                            spec={}, fingerprint=FP, nonce=NONCE, agents={"agent": "a"})


def test_read_machine_bundle_verifies_every_signature():
    b = _bundle(agents=[{"agent": "scribe", "address": AGENT1}, {"agent": "nightly", "address": AGENT2}])
    assert _read(b) == b
    assert verify_bundle_signatures(b, fake_verify)


def test_a_missing_verifier_is_a_refusal():
    with pytest.raises(ValueError, match="verifier"):
        _read(_bundle(), verify=None)


def test_wrong_signer_is_refused():
    assert _read(_bundle(sign_as=FERDIE)) is None                                # someone else signed for LAPTOP
    b = _bundle(agents=[{"agent": "scribe", "address": AGENT1,
                         "signature": _sign(AGENT2, bundle_signing_message(PERSON, AGENT1, "laptop", NONCE, "agent"))}])
    assert _read(b) is None


def test_a_multi_address_machine_needs_every_address_to_sign():
    b = _bundle(addresses=[LAPTOP, FERDIE], agents=[{"agent": "scribe", "address": AGENT1}])
    assert _read(b) == b and [e["address"] for e in b["addresses"]] == [LAPTOP, FERDIE]
    forged = _bundle(addresses=[LAPTOP, {"address": FERDIE, "signature": _sign(
        LAPTOP, bundle_signing_message(PERSON, FERDIE, "laptop", NONCE))}])          # LAPTOP signed for FERDIE
    assert _read(forged) is None


def test_an_agents_signature_never_stands_for_a_machine_address():
    """v2's `role`: the same key signing as an agent is not a machine address's proof (and the reverse)."""
    as_agent = _sign(LAPTOP, bundle_signing_message(PERSON, LAPTOP, "laptop", NONCE, "agent"))
    assert _read(_bundle(machine_signature=as_agent)) is None
    b = _bundle(agents=[{"agent": "scribe", "address": AGENT1,
                         "signature": _sign(AGENT1, bundle_signing_message(PERSON, AGENT1, "laptop", NONCE))}])
    assert _read(b) is None


def test_a_v1_bundle_is_refused():
    """None was filed live (organization plan, M1): a bundle with v1's single `machine_address` reads as None."""
    b = _bundle()
    v1 = {k: v for k, v in b.items() if k not in ("addresses", "holds_root")}
    v1.update({"machine_address": LAPTOP, "machine_signature": b["addresses"][0]["signature"]})
    assert _read(v1) is None


def test_holds_root_rides_the_bundle_and_is_signed_over_by_nothing_else():
    b = _bundle(holds_root=True)
    assert _read(b)["holds_root"] is True


def test_wrong_message_is_refused():
    other_nonce = "f" * 32
    sig = _sign(LAPTOP, bundle_signing_message(PERSON, LAPTOP, "laptop", other_nonce))
    assert _read(_bundle(machine_signature=sig)) is None                        # signed for another bundle


def test_a_signature_replayed_for_another_person_or_machine_is_refused():
    for_studio = _sign(LAPTOP, bundle_signing_message(PERSON, LAPTOP, "studio", NONCE))
    assert _read(_bundle(machine_signature=for_studio)) is None                 # another machine
    for_alice = _sign(LAPTOP, bundle_signing_message(PERSON, LAPTOP, "laptop", NONCE))
    as_bob = _bundle(person=OTHER, machine_signature=for_alice)
    assert _read(as_bob, person=OTHER) is None                                  # another person


def test_a_verifier_that_raises_or_answers_truthy_junk_has_not_verified():
    def boom(*_):
        raise RuntimeError("no substrate")
    assert _read(_bundle(), verify=boom) is None
    assert _read(_bundle(), verify=lambda *_: "yes") is None


def test_read_machine_bundle_binds_person_and_machine():
    b = _bundle()
    assert _read(b, person=OTHER) is None                                        # written for A, read for B
    assert _read(b, machine="studio") is None
    assert read_machine_bundle(b"not json", person=PERSON, machine="laptop", verify=fake_verify,
                              directory_records=[]) is None
    assert _read(dict(b, extra=1)) is None
    assert _read({k: v for k, v in b.items() if k != "person"}) is None
    assert _read(dict(b, spec={"udid": "x"})) is None


def test_person_b_cannot_claim_person_as_machine_or_agent_in_a_bundle():
    """Even with valid signatures (B holds neither key in reality, but the ownership wall must stand alone)."""
    a_records = [_dev(), _dev("laptop", LAPTOP), _agent("scribe", AGENT1, machine="laptop")]
    as_machine = _bundle(person=OTHER, machine="borrowed", addr=LAPTOP)
    assert _read(as_machine, person=OTHER, machine="borrowed", records=a_records) is None
    as_agent = _bundle(person=OTHER, machine="box", addr=FERDIE, agents=[{"agent": "copy", "address": AGENT1}])
    assert _read(as_agent, person=OTHER, machine="box", records=a_records) is None
    clean = _bundle(person=OTHER, machine="box", addr=FERDIE, agents=[{"agent": "mine", "address": AGENT2}])
    assert _read(clean, person=OTHER, machine="box", records=a_records) == clean


def test_the_real_sr25519_verifier_seam():
    """The default seam the fulfilment passes (content.reqauth.sr25519_verifier); runs where substrate is."""
    keypair = pytest.importorskip("substrateinterface").Keypair
    from content.reqauth import sr25519_verifier
    machine = keypair.create_from_uri("//Charlie")
    msg = bundle_signing_message(PERSON, machine.ss58_address, "laptop", NONCE)
    sig = machine.sign(msg).hex()
    b = build_machine_bundle(PERSON, machine="laptop", addresses=[{"address": machine.ss58_address,
                                                                   "signature": sig}],
                            spec={}, fingerprint=FP, nonce=NONCE)
    assert read_machine_bundle(bundle_bytes(b), person=PERSON, machine="laptop", verify=sr25519_verifier(),
                              directory_records=[]) == b


# ---- writers over a real book ------------------------------------------------------------------------------

@pytest.fixture()
def book(tmp_path):
    chain = ChainedMnembook()
    b = Databook(Archiver(ContentStore(LocalDirBackend(str(tmp_path))), chain),
                 channel_id=9, book_uuid="DIR", key=generate_key())
    b.chain = chain
    return b


def test_file_machine_validates_strictly_and_anchors_once(book):
    out = file_machine(book, _dev(), signer="s", committed_at=T0)
    assert out is not None and book.chain.head == out and not book.pending
    stored = book.read_record(machine_path(PERSON, "studio"))
    assert stored["machine"] == "studio" and stored["spec"] == SPEC
    assert stored["ytype_version"] == "1.4.0"
    for t in LOCAL_TYPES:
        assert book.has_path(f"/.ytypes/{t['name']}.ytype")


def test_unchanged_refile_does_not_anchor(book):
    file_machine(book, _dev(), signer="s", committed_at=T0)
    head = book.chain.head
    assert file_machine(book, _dev(), signer="s", committed_at=T1) is None
    assert book.chain.head == head and not book.pending
    assert file_machine(book, _dev(spec={"os": "Linux"}), signer="s", committed_at=T1) is not None


def test_the_first_machine_is_not_the_root(book):
    """O16: the first machine has its own minted address; the root is never one of a machine's addresses."""
    with pytest.raises(ValueError, match="root"):
        file_machine(book, dict(_dev(), addresses=[{"address": PERSON, "status": "active", "added_at": T0}]),
                     signer="s", committed_at=T0)
    file_machine(book, _dev("laptop", LAPTOP, holds_root=True), signer="s", committed_at=T0)
    stored = book.read_record(machine_path(PERSON, "laptop"))
    assert stored["holds_root"] is True and [a["address"] for a in stored["addresses"]] == [LAPTOP]
    assert identities_of(person_records(book, PERSON)) == [LAPTOP]


def test_a_second_machine_with_a_taken_name_is_refused(book):
    file_machine(book, _dev(), signer="s", committed_at=T0)
    with pytest.raises(ValueError, match="already has a machine named"):
        file_machine(book, _dev("studio", LAPTOP), signer="s", committed_at=T1)
    file_machine(book, _dev("laptop", LAPTOP), signer="s", committed_at=T1)
    assert identities_of(person_records(book, PERSON)) == [LAPTOP, STUDIO]      # path-sorted


def test_person_b_cannot_file_person_as_machine_on_a_real_book(book):
    file_machine(book, _dev(), signer="s", committed_at=T0)
    file_machine(book, _dev("laptop", LAPTOP), signer="s", committed_at=T0)
    file_machine(book, _dev("box", FERDIE, person=OTHER), signer="s", committed_at=T0)
    with pytest.raises(ValueError, match="already claimed"):
        file_machine(book, _dev("borrowed", LAPTOP, person=OTHER), signer="s", committed_at=T1)
    file_agent_identity(book, _agent("scribe", AGENT1), signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="already claimed"):
        file_agent_identity(book, _agent("copy", AGENT1, machine="box", person=OTHER), signer="s",
                            committed_at=T1)
    assert identities_of(person_records(book, OTHER)) == [FERDIE]
    assert {r["person"] for r in directory_records(book)} == {PERSON, OTHER}


@pytest.mark.parametrize("field, value", [
    ("addresses", ["not-an-address"]), ("addresses", [PERSON]), ("addresses", []),
    ("machine_address", LAPTOP),                                           # the 1.0.0 field is never written
    ("holds_root", False), ("holds_root", "yes"), ("person", "alice"), ("machine", "Studio"),
    ("retired_at", T1),                                                    # active with a retired_at
    ("status", "retired"),                                                 # retired without one
    ("joined_at", "yesterday"), ("spec", {"Serial_Number": "C02XYZ"}), ("fingerprint", "x"),
    ("uuid", "00000000-0000-4000-8000-000000000000"), ("label", "renamed"), ("extra", 1),
])
def test_file_machine_rebuilds_the_record_and_refuses_any_wall_it_breaks(book, field, value):
    rec = _dev()
    rec[field] = value
    with pytest.raises(ValueError):
        file_machine(book, rec, signer="s", committed_at=T0)
    assert not book.has_path(machine_path(PERSON, "studio"))


@pytest.mark.parametrize("field, value", [
    ("responsible", OTHER), ("address", "5nope"), ("address", PERSON), ("environment", "cursor"),
    ("created_at", "today"), ("status", "retired"), ("retired_at", T1), ("agent", "Scribe"),
])
def test_file_agent_identity_rebuilds_the_record_and_refuses_any_wall_it_breaks(book, field, value):
    file_machine(book, _dev(), signer="s", committed_at=T0)
    rec = _agent()
    rec[field] = value
    with pytest.raises(ValueError):
        file_agent_identity(book, rec, signer="s", committed_at=T0)


def test_file_availability_rebuilds_the_record(book):
    file_machine(book, _dev(), signer="s", committed_at=T0)
    rec = build_availability(PERSON, main="studio", updated_at=T0)
    for field, value in (("updated_at", "now"), ("person", "alice"), ("main", "Studio")):
        with pytest.raises(ValueError):
            file_availability(book, dict(rec, **{field: value}), signer="s", committed_at=T0)


def test_an_agent_never_takes_its_machines_address(book):
    file_machine(book, _dev(), signer="s", committed_at=T0)
    file_machine(book, _dev("laptop", LAPTOP), signer="s", committed_at=T0)
    with pytest.raises(ValueError, match="machine's"):
        file_agent_identity(book, _agent("self", LAPTOP, machine="laptop"), signer="s", committed_at=T1)


def test_agents_need_an_active_machine_and_retire_with_it(book):
    with pytest.raises(ValueError, match="no active machine"):
        file_agent_identity(book, _agent(), signer="s", committed_at=T0)
    file_machine(book, _dev(), signer="s", committed_at=T0)
    assert file_agent_identity(book, _agent(), signer="s", committed_at=T0) is not None
    assert file_agent_identity(book, _agent(), signer="s", committed_at=T1) is None
    file_agent_identity(book, _agent("helper", AGENT2, environment="cloud-routine"), signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="already has an agent named"):
        file_agent_identity(book, _agent("scribe", FERDIE), signer="s", committed_at=T1)
    assert sorted(identities_of(person_records(book, PERSON))) == sorted([STUDIO, AGENT1, AGENT2])

    head = book.chain.head
    assert retire_machine(book, PERSON, "studio", retired_at=T2, signer="s", committed_at=T2) is not None
    assert book.chain.head != head and not book.pending                       # ONE anchor for all three
    recs = person_records(book, PERSON)
    assert {r["status"] for r in recs} == {"retired"} and {r["retired_at"] for r in recs} == {T2}
    assert {a["status"] for r in recs if r["ytype"] == MACHINE_YTYPE for a in r["addresses"]} == {"retired"}
    assert identities_of(recs) == []
    assert retire_machine(book, PERSON, "studio", retired_at=T2, signer="s", committed_at=T2) is None
    with pytest.raises(ValueError, match="no active machine"):
        file_agent_identity(book, _agent("late", FERDIE), signer="s", committed_at=T2)


def test_retire_checks_its_inputs(book):
    with pytest.raises(ValueError, match="no machine named"):
        retire_machine(book, PERSON, "studio", retired_at=T1, signer="s", committed_at=T1)
    file_machine(book, _dev(), signer="s", committed_at=T0)
    with pytest.raises(ValueError, match="retired_at"):
        retire_machine(book, PERSON, "studio", retired_at="later", signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="person"):
        retire_machine(book, "alice", "studio", retired_at=T1, signer="s", committed_at=T1)


def test_availability_names_an_active_machine(book):
    with pytest.raises(ValueError, match="no active machine"):
        file_availability(book, build_availability(PERSON, main="studio", updated_at=T0), signer="s",
                          committed_at=T0)
    file_machine(book, _dev(), signer="s", committed_at=T0)
    assert file_availability(book, build_availability(PERSON, main="studio", updated_at=T0), signer="s",
                             committed_at=T0) is not None
    assert file_availability(book, build_availability(PERSON, main="studio", updated_at=T1), signer="s",
                             committed_at=T1) is None
    assert book.read_record(availability_path(PERSON))["main"] == "studio"


def test_the_root_is_never_a_machine_or_agent_slot():
    """M1: the old exception (the person's own address on a machine slot) is gone."""
    for kw in ({}, {"agent": "me"}):
        with pytest.raises(ValueError, match="root"):
            check_address_unclaimed([_dev("laptop", LAPTOP)], PERSON, person=PERSON, machine="studio", **kw)
        with pytest.raises(ValueError, match="root"):
            check_address_unclaimed([], ALICE_41, person=PERSON, machine="studio", **kw)   # by key


# ---- round 2 of the gate --------------------------------------------------------------------------------------

import time  # noqa: E402

from content.directory_actant import ACTANT_LOCAL_TYPE, actant_path, build_actant  # noqa: E402
from content.directory_machine import MACHINE_LOCAL_TYPE, SS58_MAX_CHARS  # noqa: E402

GENESIS = "0x" + "ab" * 32


def _actant_leaf(address, addresses=()):
    return build_actant("Someone", address, genesis=GENESIS, deployment="dep", registered_at=T0,
                        registered_by=PERSON, addresses=list(addresses))


def _entry(address, actant):
    """A 2.0 address entry, as content.directory_identity files it (the fields the wall reads)."""
    return {"ytype": "/ytypes/address/", "address": address, "actant": actant}


def test_a_person_known_only_by_an_actant_leaf_holds_their_address():
    """Finding 1: OTHER has no machine yet, only their 1.x actant leaf — P cannot take OTHER's address."""
    leaf = _actant_leaf(OTHER, addresses=[FERDIE])
    with pytest.raises(ValueError, match="already claimed"):
        check_new_machine([leaf], _dev("laptop", OTHER))
    with pytest.raises(ValueError, match="already claimed"):                # an address OTHER also signs with
        check_new_machine([leaf], _dev("laptop", FERDIE))
    with pytest.raises(ValueError, match="already claimed"):
        check_new_agent([leaf, _dev()], _agent("scribe", OTHER))
    with pytest.raises(ValueError, match="root"):                           # OTHER's root is never their machine
        check_new_machine([leaf], _dev("box", OTHER, person=OTHER))
    with pytest.raises(ValueError, match="already claimed"):                # nor an address their identity lists
        check_new_machine([leaf], _dev("phone", FERDIE, person=OTHER))
    check_new_machine([leaf], _dev("phone", PHONE, person=OTHER))           # a freshly minted one


def test_a_2_0_address_entry_holds_its_address_for_its_identity():
    entries = [_entry(OTHER, "/actants/k/7/q/2/m/x/k7q2mx9f.yobj"),
               _entry(PERSON, "/actants/a/b/c/d/e/f/abcdefgh.yobj"),
               _entry(FERDIE, "/actants/a/b/c/d/e/f/abcdefgh.yobj")]       # another address of PERSON's identity
    with pytest.raises(ValueError, match="already claimed"):
        check_new_machine(entries, _dev("laptop", OTHER))
    with pytest.raises(ValueError, match="already claimed"):                # no exception for the person's own
        check_new_machine(entries, _dev("laptop", FERDIE))                   # identity any more (M1)
    with pytest.raises(ValueError, match="already claimed"):
        check_new_agent(entries + [_dev()], _agent("scribe", FERDIE))       # never as an agent


def test_directory_records_includes_actant_leaves_and_point_looks_up_entries(book):
    book.define_type(ACTANT_LOCAL_TYPE, signer="s")
    book.file_record(_actant_leaf(OTHER), actant_path(OTHER), signer="s")
    book.anchor(signer="s", committed_at=T0)
    recs = directory_records(book)
    assert [r["address"] for r in recs] == [OTHER]
    assert all(r["ytype"] != "/ytypes/actant/" or "address" in r for r in recs)
    file_machine(book, _dev(), signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="already claimed"):                # on a real book, through the writer
        file_machine(book, _dev("laptop", OTHER), signer="s", committed_at=T1)

    class Fake:                                                             # the point lookup of 2.0 entries
        def list_records(self, folder, where=None):
            return []

        def has_path(self, path):
            return path == f"/5/F/H/n/{OTHER}.yobj"

        def read_record(self, path):
            return _entry(OTHER, "/actants/k/7/q/2/m/x/k7q2mx9f.yobj")
    assert directory_records(Fake(), addresses=[PERSON, OTHER]) == [_entry(OTHER,
                                                                           "/actants/k/7/q/2/m/x/k7q2mx9f.yobj")]
    assert directory_records(Fake()) == []


def test_a_huge_address_is_refused_before_any_decode():
    """Finding 2: the length cap and the shape regex run before the quadratic base58 decode."""
    huge = "5" + "G" * 300_000
    start = time.perf_counter()
    with pytest.raises(ValueError, match="address"):
        _dev(addr=huge)
    assert address_key(huge) == f"raw:{huge}"
    assert time.perf_counter() - start < 0.5
    assert SS58_MAX_CHARS == 60


def test_a_right_shaped_address_with_a_bad_checksum_is_refused():
    """Holds even without scalecodec (the content venv): the module's own decoder checks the checksum."""
    bad = STUDIO[:-1] + ("Z" if STUDIO[-1] != "Z" else "Y")
    with pytest.raises(ValueError, match="address"):
        _dev(addr=bad)
    assert address_key(bad) == f"raw:{bad}"


def test_a_33_byte_prefix_42_address_is_refused():
    n = 0
    for c in PERSON:
        n = n * 58 + _B58.index(c)
    body = bytes([42]) + n.to_bytes(35, "big")[1:33] + b"\x01"           # 33-byte payload
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    n, long_addr = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        long_addr = _B58[r] + long_addr
    with pytest.raises(ValueError, match="address"):
        _dev(addr=long_addr)
    assert address_key(long_addr) == f"raw:{long_addr}"


@pytest.mark.parametrize("when", ["2026-13-45T99:99:99Z", "2026-02-30T10:00:00Z", "2026-12-06T24:00:00Z",
                                  "2026-12-06T10:60:00Z"])
def test_times_must_be_real(when):
    """Finding 4: the shape AND a parse."""
    with pytest.raises(ValueError, match="real date"):
        _dev(joined_at=when)


def test_times_with_offsets_and_fractions_pass():
    for when in ("2026-12-06T10:00:00+05:30", "2026-12-06T10:00:00.123Z", "2028-02-29T00:00:00Z"):
        assert _dev(joined_at=when)["joined_at"] == when


def test_writers_file_the_rebuilt_record_not_the_callers(book):
    """Finding 5: a hand-set ytype_version never reaches the book."""
    rec = _dev()
    rec["ytype_version"] = "9.9.9"
    file_machine(book, rec, signer="s", committed_at=T0)
    assert book.read_record(machine_path(PERSON, "studio"))["ytype_version"] == "1.4.0"
    a = _agent()
    a["ytype_version"] = "9.9.9"
    file_agent_identity(book, a, signer="s", committed_at=T0)
    assert book.read_record(agent_path(PERSON, "studio", "scribe"))["ytype_version"] == "1.2.0"
    v = build_availability(PERSON, main="studio", updated_at=T0)
    v["ytype_version"] = "9.9.9"
    file_availability(book, v, signer="s", committed_at=T0)
    assert book.read_record(availability_path(PERSON))["ytype_version"] == "1.0.0"


def test_a_retired_machine_or_agent_is_never_reinstated(book):
    """Finding 6 (decided): retirement is final, like a rotated operator seat."""
    with pytest.raises(ValueError, match="never be reinstated"):
        check_new_machine([_dev(status="retired", retired_at=T1)], _dev())
    with pytest.raises(ValueError, match="never be reinstated"):
        check_new_agent([_agent(status="retired", retired_at=T1)], _agent())
    check_new_machine([_dev(status="retired", retired_at=T1)], _dev(status="retired", retired_at=T1))
    file_machine(book, _dev(), signer="s", committed_at=T0)
    file_agent_identity(book, _agent(), signer="s", committed_at=T0)
    file_machine(book, _dev("laptop", LAPTOP), signer="s", committed_at=T0)
    retire_machine(book, PERSON, "laptop", retired_at=T1, signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="never be reinstated"):
        file_machine(book, _dev("laptop", LAPTOP), signer="s", committed_at=T2)
    retire_machine(book, PERSON, "studio", retired_at=T1, signer="s", committed_at=T1)
    with pytest.raises(ValueError):                       # the agent's machine is retired, and so is the agent
        file_agent_identity(book, _agent(), signer="s", committed_at=T2)
    assert identities_of(person_records(book, PERSON)) == []


def test_bundle_signing_message_golden_bytes():
    """The exact bytes the room (B2) must produce and sign: domain, newline, canonical JSON."""
    assert bundle_signing_message(PERSON, LAPTOP, "laptop", NONCE) == (
        b'mnem/register_machine/v2\n{"address":"5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y",'
        b'"machine":"laptop","nonce":"0123456789abcdef0123456789abcdef",'
        b'"person":"5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY","role":"machine"}')
    assert bundle_signing_message(PERSON, AGENT1, "laptop", NONCE, "agent").endswith(b'"role":"agent"}')
    with pytest.raises(ValueError, match="role"):
        bundle_signing_message(PERSON, AGENT1, "laptop", NONCE, "root")
    assert address_signing_message(PERSON, LAPTOP, "laptop", NONCE) == (
        b'mnem/add_machine_address/v1\n{"address":"5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y",'
        b'"machine":"laptop","nonce":"0123456789abcdef0123456789abcdef",'
        b'"person":"5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"}')


def test_the_first_machine_branch_checks_the_requester():
    assert not may_register_machine([], OTHER, PERSON)


def test_the_spec_schema_is_closed():
    spec = MACHINE_LOCAL_TYPE["schema"]["properties"]["spec"]
    assert spec["additionalProperties"] is False and set(spec["properties"]) == set(SPEC_FIELDS)


@pytest.mark.parametrize("value, refused", [("C02ABC123X", True), ("C02ABC123", False),
                                            ("ABCDEFGHIJKL", False), ("abcdefghijklmnopqrst", False),
                                            ("0123456789", False), ("k7q2mx9fk7q2mx9", False)])
def test_run_boundaries_and_the_letter_digit_mix(value, refused):
    assert bool(identifier_shape(value)) is refused


# ---- M1 (O16): machines carry their own addresses ---------------------------------------------------------------

def _legacy(machine="studio", addr=LAPTOP, person=PERSON, status="active", **kw):
    """A 1.0.0 machine record, as B1 filed it (a single `machine_address`)."""
    rec = {k: v for k, v in _dev(machine, LAPTOP if addr == PERSON else addr, person=person, status=status,
                                 **kw).items() if k != "addresses"}
    rec["machine_address"] = addr
    return rec


def test_a_multi_address_machine_record():
    m = _dev(addresses=[STUDIO, {"address": PHONE, "status": "active", "added_at": T1}])
    assert [a["address"] for a in m["addresses"]] == [STUDIO, PHONE] and m["addresses"][1]["added_at"] == T1
    assert machine_addresses_of(m) == [STUDIO, PHONE] == identities_of([m])
    with pytest.raises(ValueError, match="twice"):
        _dev(addresses=[STUDIO, _ss58(42, STUDIO)])
    with pytest.raises(ValueError, match="retired machine has no active address"):
        build_machine(PERSON, "studio", addresses=[STUDIO], spec={}, fingerprint=FP, joined_at=T0,
                      status="retired", retired_at=T1)
    with pytest.raises(ValueError, match="exactly"):
        _dev(addresses=[{"address": STUDIO, "status": "active"}])
    with pytest.raises(ValueError, match="added_at"):
        _dev(addresses=[{"address": STUDIO, "status": "active", "added_at": "today"}])
    with pytest.raises(ValueError, match="status"):
        _dev(addresses=[{"address": STUDIO, "status": "lost", "added_at": T0}])
    assert _dev(holds_root=True)["holds_root"] is True
    with pytest.raises(ValueError, match="holds_root"):
        _dev(holds_root=1)


def test_a_1_0_0_record_reads_as_a_one_item_list():
    old = _legacy("laptop", LAPTOP)
    assert machine_address_entries(old) == [{"address": LAPTOP, "status": "active", "added_at": T0}]
    assert machine_addresses_of(old, active_only=True) == [LAPTOP] and not machine_holds_root(old)
    assert identities_of([old]) == [LAPTOP]
    with pytest.raises(ValueError, match="already claimed"):                 # it still claims its address
        check_address_unclaimed([old], LAPTOP, person=OTHER, machine="x")
    assert may_register_machine([old], LAPTOP, PERSON)
    retired = _legacy("laptop", LAPTOP, status="retired", retired_at=T1)
    assert machine_address_entries(retired)[0]["status"] == "retired" and identities_of([retired]) == []
    up = upgrade_machine(old)
    assert up["addresses"] == machine_address_entries(old) and "machine_address" not in up
    assert upgrade_machine(up) is up


def test_a_1_0_0_first_machine_on_the_root_reads_as_holds_root_with_no_address():
    old = _legacy("studio", PERSON)
    assert machine_address_entries(old) == [] and machine_holds_root(old)
    assert identities_of([old]) == [] and active_machine_addresses([old], PERSON) == []
    with pytest.raises(ValueError):                                          # nothing to write it as
        upgrade_machine(old)



def test_a_1_0_0_root_record_retires_on_a_real_book_with_its_agents(book):
    """A retirement is never refused: the record is written back retired, no address, holds_root, in ONE anchor."""
    from content.directory_machine import _define
    _define(book, "s")
    book.file_record(_legacy("studio", PERSON), machine_path(PERSON, "studio"), ytype=MACHINE_YTYPE, signer="s")
    book.file_record(_agent(), agent_path(PERSON, "studio", "scribe"), ytype=AGENT_IDENTITY_YTYPE, signer="s")
    book.anchor(signer="s", committed_at=T0)
    head = book.chain.head
    assert retire_machine(book, PERSON, "studio", retired_at=T2, signer="s", committed_at=T2) is not None
    assert book.chain.head != head and not book.pending
    rec = book.read_record(machine_path(PERSON, "studio"))
    assert (rec["status"], rec["addresses"], rec["holds_root"], rec["retired_at"]) == ("retired", [], True, T2)
    assert book.read_record(agent_path(PERSON, "studio", "scribe"))["status"] == "retired"
    assert identities_of(person_records(book, PERSON)) == []
    assert retire_machine(book, PERSON, "studio", retired_at=T2, signer="s", committed_at=T2) is None
    with pytest.raises(ValueError, match="no active machine"):
        file_machine_address(book, PERSON, "studio", FERDIE, added_at=T2, signer="s", committed_at=T2)


def test_only_a_retired_holds_root_machine_may_list_no_address():
    kw = dict(spec={}, fingerprint=FP, joined_at=T0)
    assert build_machine(PERSON, "s", addresses=[], status="retired", retired_at=T1, holds_root=True, **kw)
    for bad in (dict(status="retired", retired_at=T1), dict(holds_root=True), {}):
        with pytest.raises(ValueError, match="non-empty"):
            build_machine(PERSON, "s", addresses=[], **kw, **bad)


def test_identities_of_dedupes_by_public_key():
    assert identities_of([_dev(), _dev("other", _ss58(42, STUDIO))]) == [STUDIO]


def test_a_1_0_0_record_on_a_real_book_upgrades_when_written(book):
    from content.directory_machine import MACHINE_LOCAL_TYPE as M
    old_type = dict(M, **{"$version": "1.0.0"})
    old_type["schema"] = dict(M["schema"], required=["person", "machine", "machine_address", "spec", "fingerprint",
                                                    "status", "joined_at"])
    book.define_type(old_type, signer="s", if_absent=False)
    book.file_record(_legacy("laptop", LAPTOP), machine_path(PERSON, "laptop"), signer="s")
    book.anchor(signer="s", committed_at=T0)
    assert identities_of(person_records(book, PERSON)) == [LAPTOP]
    assert file_machine_address(book, PERSON, "laptop", PHONE, added_at=T1, signer="s", committed_at=T1)
    rec = book.read_record(machine_path(PERSON, "laptop"))
    assert rec["ytype_version"] == "1.4.0" and "machine_address" not in rec
    assert [a["address"] for a in rec["addresses"]] == [LAPTOP, PHONE]


def test_file_machine_address_round_trip(book):
    file_machine(book, _dev(), signer="s", committed_at=T0)
    head = book.chain.head
    assert file_machine_address(book, PERSON, "studio", PHONE, added_at=T1, signer="s", committed_at=T1)
    assert book.chain.head != head and not book.pending                        # one anchor
    rec = book.read_record(machine_path(PERSON, "studio"))
    assert rec["addresses"] == [{"address": STUDIO, "status": "active", "added_at": T0},
                                {"address": PHONE, "status": "active", "added_at": T1}]
    assert file_machine_address(book, PERSON, "studio", PHONE, added_at=T2, signer="s", committed_at=T2) is None
    with pytest.raises(ValueError, match="root"):
        file_machine_address(book, PERSON, "studio", PERSON, added_at=T1, signer="s", committed_at=T1)
    file_machine(book, _dev("box", FERDIE, person=OTHER), signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="already claimed"):
        file_machine_address(book, PERSON, "studio", FERDIE, added_at=T1, signer="s", committed_at=T1)
    file_agent_identity(book, _agent(), signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="already claimed"):                 # an agent's address
        file_machine_address(book, PERSON, "studio", AGENT1, added_at=T1, signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="no active machine"):
        file_machine_address(book, PERSON, "laptop", LAPTOP, added_at=T1, signer="s", committed_at=T1)
    with pytest.raises(ValueError, match="machine's"):                       # an agent never takes either address
        file_agent_identity(book, _agent("self", PHONE), signer="s", committed_at=T2)


def test_retire_retires_every_address_and_nothing_comes_back(book):
    file_machine(book, _dev(addresses=[STUDIO, PHONE]), signer="s", committed_at=T0)
    retire_machine(book, PERSON, "studio", retired_at=T1, signer="s", committed_at=T1)
    rec = book.read_record(machine_path(PERSON, "studio"))
    assert [a["status"] for a in rec["addresses"]] == ["retired", "retired"] and identities_of([rec]) == []
    with pytest.raises(ValueError, match="no active machine"):
        file_machine_address(book, PERSON, "studio", LAPTOP, added_at=T2, signer="s", committed_at=T2)
    with pytest.raises(ValueError, match="already claimed"):                 # a retired address stays claimed
        file_machine(book, _dev("new", PHONE), signer="s", committed_at=T2)


def test_a_refile_keeps_every_address():
    two = _dev(addresses=[STUDIO, PHONE])
    check_new_machine([_dev()], two)                                         # adding one is a re-file
    with pytest.raises(ValueError, match="already has a machine named"):
        check_new_machine([two], _dev())                                     # dropping one is not
    with pytest.raises(ValueError, match="never be reinstated"):
        check_new_machine([_dev(addresses=[{"address": STUDIO, "status": "retired", "added_at": T0}, PHONE])], two)


def test_active_machine_addresses_is_the_union_over_active_machines():
    recs = [_dev(addresses=[STUDIO, PHONE]), _dev("laptop", LAPTOP, status="retired", retired_at=T1), _agent(),
            _dev("box", FERDIE, person=OTHER)]
    assert active_machine_addresses(recs, PERSON) == [STUDIO, PHONE]
    assert active_machine_addresses(recs, ALICE_41) == [STUDIO, PHONE]       # the person by key
    assert active_machine_addresses([], PERSON) == []


def test_the_primary_defaults_to_the_first_active_machine():
    a = _dev("b-studio", joined_at=T1)
    b = _dev("a-laptop", LAPTOP, joined_at=T1)
    c = _dev("old", PHONE, joined_at=T0, status="retired", retired_at=T1)
    assert primary_machine([a, b, c], PERSON) == "a-laptop"                   # joined_at, then name
    assert primary_of([a, b, c], PERSON) == ("a-laptop", "first_machine", None)
    assert primary_machine([c], PERSON) is None and primary_machine([], PERSON) is None
    avail = build_availability(PERSON, main="b-studio", updated_at=T1)
    assert primary_of([a, b, c, avail], PERSON) == ("b-studio", "availability", None)
    gone = build_availability(PERSON, main="old", updated_at=T1)
    name, source, note = primary_of([a, b, c, gone], PERSON)
    assert name is None and source is None and "retired" in note             # never a guess
    other = build_availability(OTHER, main="b-studio", updated_at=T1)
    assert primary_machine([a, b, other], PERSON) == "a-laptop"              # another person's record is ignored


# ---- add_machine_address: the address bundle ---------------------------------------------------------------------

def _abundle(address=PHONE, machine="studio", person=PERSON, signer=None, nonce=NONCE, **kw):
    sig = kw.pop("signature", None) or _sign(signer or address, address_signing_message(person, address, machine,
                                                                                        nonce))
    return build_address_bundle(person, machine=machine, address=address, signature=sig, nonce=nonce, **kw)


def _aread(b, records, person=PERSON, machine="studio", verify=fake_verify):
    return read_address_bundle(bundle_bytes(b), person=person, machine=machine, verify=verify,
                               directory_records=records)


def test_the_address_bundle_round_trip_and_its_refusals():
    recs = [_dev()]
    b = _abundle()
    assert address_bundle_path("studio") == "/machines/pending/add-address/studio.json"
    assert machine_of_address_bundle_path(address_bundle_path("studio")) == "studio"
    assert machine_of_address_bundle_path(bundle_path("studio")) is None
    assert _aread(b, recs) == b
    assert _aread(_abundle(signer=STUDIO), recs) is None                     # not the new address's own signature
    reg = _sign(PHONE, bundle_signing_message(PERSON, PHONE, "studio", NONCE))
    assert _aread(_abundle(signature=reg), recs) is None                     # a register_machine signature
    assert _aread(b, recs, machine="laptop") is None and _aread(b, recs, person=OTHER) is None
    assert _aread(b, []) is None                                             # no such machine
    assert _aread(b, [_dev(status="retired", retired_at=T1)]) is None        # a retired machine
    assert _aread(b, recs + [_dev("box", PHONE, person=OTHER)]) is None      # claimed elsewhere
    assert _aread(dict(b, extra=1), recs) is None
    with pytest.raises(ValueError, match="root"):
        _abundle(address=PERSON)
    with pytest.raises(ValueError, match="verifier"):
        _aread(b, recs, verify=None)
    assert may_add_machine_address(recs, PERSON, PERSON) and may_add_machine_address(recs, STUDIO, PERSON)
    assert not may_add_machine_address(recs, OTHER, PERSON) and not may_add_machine_address([], STUDIO, PERSON)
