"""content.correspondence — the `discovery_response` leaf (the custodian's CURATED coords, sealed).

Sibling of test_correspondence.py, for the lane that carries COORDINATES rather than prose. Proves:
  - build → open round-trips the shared list for BOTH scopes, and the leaf is a cleartext envelope whose
    only opaque field is `sealed` (request_uuid / shared_at / scope in the clear);
  - THE SHARED LIST NEVER APPEARS IN THE CLEARTEXT — a curated share filed PUBLIC must not be a directory
    dump readable by anyone who can walk the tree (the design's whole curation principle);
  - a wrong enc-private cannot open it; tampering fails; the seal is bound to the request_uuid (`_discovery
    _ctx` AAD) and domain-separated from the response lane;
  - malformed entries are REFUSED AT BUILD (a share that arrives unusable is worse than a refusal);
  - deliver_discovery gates on the verified principal, exactly like deliver_response.
"""
import json

import pytest

from content.correspondence import (DISCOVERY_FOLDER, DISCOVERY_RESPONSE_YTYPE, CorrespondenceDeliveryError,
                                    _ctx, _discovery_ctx, build_discovery_leaf, build_response_leaf,
                                    deliver_discovery, discovery_path, discovery_share, open_discovery_leaf,
                                    open_response_leaf, validate_shared)
from content.keywrap import KeyUnwrapError, generate_recipient_keypair

UUID = "c1d2e3f4-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
AT = "2026-08-06T12:00:00Z"
CREATED_AT = "2026-08-05T09:30:00Z"
OPERATOR = "5Operator"
PUUID = "9f2b1c30-0000-5000-8000-000000000001"

PROJECTS = [{"project_id": "proj-alpha", "project_uuid": PUUID, "display": "Alpha"},
            {"project_id": "proj-beta", "project_uuid": "9f2b1c30-0000-5000-8000-000000000002"}]
BOOKS = [{"book_uuid": "bk-1", "channel_id": 12, "purpose": "data"},
         {"book_uuid": "bk-2", "channel_id": 13}]


def _principal(enc_pub_hex, *, address=OPERATOR):
    return {"ytype": "/ytypes/principal/", "principal_id": "pid-op", "enc_key": enc_pub_hex,
            "proof": [{"signed_by": address, "signature": f"sig-{address}"}]}


def _verify(addr, msg, sig):
    return sig == f"sig-{addr}"


# ---- round-trip, per scope --------------------------------------------------------------


def test_projects_scope_round_trip():
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = build_discovery_leaf(request_uuid=UUID, scope="projects", shared=PROJECTS, shared_at=AT,
                                recipient_enc_pub=enc_pub)
    leaf = json.loads(json.dumps(leaf))                     # survives a serialize round-trip

    assert leaf["ytype"] == DISCOVERY_RESPONSE_YTYPE
    assert leaf["request_uuid"] == UUID and leaf["shared_at"] == AT and leaf["scope"] == "projects"
    got = open_discovery_leaf(leaf, enc_priv)
    assert got == {"request_uuid": UUID, "scope": "projects", "shared": PROJECTS, "shared_at": AT}


def test_books_scope_round_trip_carries_the_owning_project():
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = build_discovery_leaf(request_uuid=UUID, scope="books", shared=BOOKS, shared_at=AT,
                                project_uuid=PUUID, recipient_enc_pub=enc_pub)
    got = open_discovery_leaf(json.loads(json.dumps(leaf)), enc_priv)
    assert got["scope"] == "books" and got["project_uuid"] == PUUID
    assert got["shared"] == [{"book_uuid": "bk-1", "channel_id": 12, "purpose": "data"},
                             {"book_uuid": "bk-2", "channel_id": 13}]


def test_an_empty_curation_is_a_valid_share():
    # "I am sharing nothing with you" is a curation decision; refusing it would push the answer into prose.
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = build_discovery_leaf(request_uuid=UUID, scope="projects", shared=[], shared_at=AT,
                                recipient_enc_pub=enc_pub)
    assert open_discovery_leaf(leaf, enc_priv)["shared"] == []


# ---- the curated list is SEALED, never cleartext -----------------------------------------


def test_the_shared_coords_never_appear_in_the_leaf_cleartext():
    _, enc_pub = generate_recipient_keypair()
    blob = json.dumps(build_discovery_leaf(request_uuid=UUID, scope="books", shared=BOOKS, shared_at=AT,
                                           project_uuid=PUUID, recipient_enc_pub=enc_pub))
    # the leaf is filed PUBLIC — a cleartext coordinate here is world-readable off the media gateway, i.e.
    # the raw directory dump the curation principle forbids.
    for leaked in ("bk-1", "bk-2", "data", PUUID):
        assert leaked not in blob
    for leaked in ("proj-alpha", "Alpha"):
        assert leaked not in json.dumps(build_discovery_leaf(request_uuid=UUID, scope="projects",
                                                             shared=PROJECTS, shared_at=AT,
                                                             recipient_enc_pub=enc_pub))


def test_an_edited_cleartext_scope_is_REFUSED_not_silently_overridden():
    # `scope` rides clear so a keyless poll routes the leaf to the right parser, and only `request_uuid` is
    # bound by the AAD — so the envelope is editable. A C2-era reader that branches on the hint and then
    # calls a scope-specific consumer would be steered wrong, so a disagreement fails the open.
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = build_discovery_leaf(request_uuid=UUID, scope="projects", shared=PROJECTS, shared_at=AT,
                                recipient_enc_pub=enc_pub)
    leaf["scope"] = "books"                                 # tampered routing hint
    with pytest.raises(ValueError, match="envelope was edited after sealing"):
        open_discovery_leaf(leaf, enc_priv)


def test_an_absent_cleartext_scope_still_opens_from_the_seal():
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = build_discovery_leaf(request_uuid=UUID, scope="projects", shared=PROJECTS, shared_at=AT,
                                recipient_enc_pub=enc_pub)
    leaf.pop("scope")
    assert open_discovery_leaf(leaf, enc_priv)["scope"] == "projects"


# ---- the ciphertext length must not publish the entry COUNT -------------------------------


def test_the_sealed_length_does_not_leak_how_many_coords_were_shared():
    # seal_key_to is length-preserving, so an unpadded share would publish N to anyone who can fetch the
    # world-readable leaf — and N ("shared nothing" vs "shared nine") IS part of the curation outcome.
    _, enc_pub = generate_recipient_keypair()

    def _sealed_len(n):
        rows = [{"project_id": f"proj-{i}", "project_uuid": f"9f2b1c30-0000-5000-8000-{i:012d}",
                 "display": f"Project {i}"} for i in range(n)]
        return len(build_discovery_leaf(request_uuid=UUID, scope="projects", shared=rows, shared_at=AT,
                                        recipient_enc_pub=enc_pub)["sealed"])

    assert len({_sealed_len(n) for n in (0, 1, 2, 5, 9)}) == 1


def test_a_curation_larger_than_one_bucket_still_round_trips():
    enc_priv, enc_pub = generate_recipient_keypair()
    rows = [{"project_id": f"proj-{i}", "project_uuid": f"9f2b1c30-0000-5000-8000-{i:012d}"}
            for i in range(60)]
    leaf = build_discovery_leaf(request_uuid=UUID, scope="projects", shared=rows, shared_at=AT,
                                recipient_enc_pub=enc_pub)
    assert open_discovery_leaf(json.loads(json.dumps(leaf)), enc_priv)["shared"] == rows


# ---- the seal: wrong key, tampering, request binding, lane separation --------------------


def test_wrong_enc_private_cannot_open():
    other_priv, _ = generate_recipient_keypair()
    _, enc_pub = generate_recipient_keypair()
    leaf = build_discovery_leaf(request_uuid=UUID, scope="projects", shared=PROJECTS, shared_at=AT,
                                recipient_enc_pub=enc_pub)
    with pytest.raises(KeyUnwrapError):
        open_discovery_leaf(leaf, other_priv)


def test_tampering_the_sealed_bytes_fails():
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = build_discovery_leaf(request_uuid=UUID, scope="projects", shared=PROJECTS, shared_at=AT,
                                recipient_enc_pub=enc_pub)
    raw = bytearray(bytes.fromhex(leaf["sealed"]))
    raw[-1] ^= 0xFF
    leaf["sealed"] = bytes(raw).hex()
    with pytest.raises(KeyUnwrapError):
        open_discovery_leaf(leaf, enc_priv)


def test_altering_the_request_uuid_breaks_the_aad_binding():
    # the share is domain-separated by the ask it answers — a leaf moved onto another request's uuid must
    # not open, or an operator could be shown coords curated in answer to a different question.
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = build_discovery_leaf(request_uuid=UUID, scope="projects", shared=PROJECTS, shared_at=AT,
                                recipient_enc_pub=enc_pub)
    leaf["request_uuid"] = "ffffffff-1111-4222-8333-444444444444"
    with pytest.raises(KeyUnwrapError):
        open_discovery_leaf(leaf, enc_priv)


def test_the_discovery_lane_is_domain_separated_from_the_response_lane():
    assert _discovery_ctx(UUID) != _ctx(UUID)
    enc_priv, enc_pub = generate_recipient_keypair()
    # a correspondence RESPONSE seal must not open as a discovery share (different prefix), and vice versa
    resp = build_response_leaf(request_uuid=UUID, response="hello", responded_at=AT, status="closed",
                               recipient_enc_pub=enc_pub)
    with pytest.raises(KeyUnwrapError):
        open_discovery_leaf({"request_uuid": UUID, "sealed": resp["sealed"], "shared_at": AT}, enc_priv)
    disc = build_discovery_leaf(request_uuid=UUID, scope="projects", shared=PROJECTS, shared_at=AT,
                                recipient_enc_pub=enc_pub)
    with pytest.raises(KeyUnwrapError):
        open_response_leaf({"request_uuid": UUID, "sealed": disc["sealed"], "responded_at": AT}, enc_priv)


# ---- malformed entries are refused AT BUILD ---------------------------------------------


@pytest.mark.parametrize("scope,shared,project_uuid,needle", [
    ("projects", [{"project_uuid": PUUID}], None, "project_id"),
    ("projects", [{"project_id": "p", "project_uuid": ""}], None, "project_uuid"),
    ("projects", [{"project_id": "p", "project_uuid": PUUID, "secret": "x"}], None, "unknown field"),
    ("projects", [{"project_id": "p", "project_uuid": PUUID, "display": 7}], None, "display"),
    ("projects", "not-a-list", None, "must be a list"),
    ("projects", ["nope"], None, "must be an object"),
    ("books", [{"book_uuid": "b"}], PUUID, "channel_id"),
    ("books", [{"book_uuid": "b", "channel_id": "twelve"}], PUUID, "must be an integer"),
    ("books", [{"book_uuid": "b", "channel_id": None}], PUUID, "must be an integer"),
    ("books", [{"book_uuid": "b", "channel_id": True}], PUUID, "bool"),
    ("books", [{"book_uuid": "b", "channel_id": 0}], PUUID, "not a real channel"),
    ("books", [{"book_uuid": "b", "channel_id": 3}], None, "project_uuid"),
    ("projects", [{"project_id": "p", "project_uuid": PUUID}], PUUID, "must not carry a project_uuid"),
])
def test_malformed_shares_are_refused(scope, shared, project_uuid, needle):
    _, enc_pub = generate_recipient_keypair()
    with pytest.raises(ValueError, match=needle):
        build_discovery_leaf(request_uuid=UUID, scope=scope, shared=shared, shared_at=AT,
                             project_uuid=project_uuid, recipient_enc_pub=enc_pub)


def test_a_string_channel_id_is_normalized_to_an_int_for_the_operator():
    # a registration filed by an older/hand-rolled path can carry channel_id as a string (`list_books`
    # tolerates it too) — the SHARE normalizes it, so the operator always receives the int every chain
    # call needs rather than a value their connect_book would have to coerce.
    assert validate_shared("books", [{"book_uuid": "b", "channel_id": "12"}], PUUID) == [
        {"book_uuid": "b", "channel_id": 12}]


def test_a_duplicate_in_the_curation_is_refused():
    with pytest.raises(ValueError, match="more than once"):
        validate_shared("books", [{"book_uuid": "bk-1", "channel_id": 5},
                                  {"book_uuid": "bk-1", "channel_id": 6}], PUUID)


def test_a_repeated_project_id_under_different_uuids_is_refused():
    # `join_project` accepts EITHER key, so an id repeated under two uuids is an ambiguous instruction
    # even though the entries are distinct — dedupe covers every key the operator can file against.
    with pytest.raises(ValueError, match="project_id='proj-a' more than once"):
        validate_shared("projects", [{"project_id": "proj-a", "project_uuid": "u-1"},
                                     {"project_id": "proj-a", "project_uuid": "u-2"}])


def test_a_non_string_entry_key_is_a_ValueError_not_a_TypeError():
    # the entries arrive off a JSON body; `sorted` over mixed-type keys would raise TypeError straight
    # through a caller catching only ValueError.
    with pytest.raises(ValueError, match="unknown field"):
        validate_shared("projects", [{"project_id": "p", "project_uuid": PUUID, 7: "x", "z": 1}])


def test_an_unknown_scope_is_refused():
    with pytest.raises(ValueError, match="not in"):
        validate_shared("everything", [], None)


# ---- the share record + the path ---------------------------------------------------------


def test_discovery_share_validates_the_identity_fields():
    rec = discovery_share(request_uuid=UUID, requester=OPERATOR, created_at=CREATED_AT, scope="books",
                          shared=BOOKS, shared_at=AT, project_uuid=PUUID)
    assert rec["project_uuid"] == PUUID and rec["requester"] == OPERATOR and len(rec["shared"]) == 2
    with pytest.raises(ValueError, match="created_at"):
        discovery_share(request_uuid=UUID, requester=OPERATOR, created_at="2026-08", scope="projects",
                        shared=PROJECTS, shared_at=AT)
    with pytest.raises(ValueError, match="requester"):
        discovery_share(request_uuid=UUID, requester="", created_at=CREATED_AT, scope="projects",
                        shared=PROJECTS, shared_at=AT)


def test_discovery_path_is_date_sharded_under_its_own_root():
    # its OWN root, NOT /correspondence: the deployed ops/read-correspondence.py opens every leaf under
    # /correspondence with open_response_leaf, so a reader must tell the lanes apart before it fetches.
    assert discovery_path(UUID, CREATED_AT) == f"{DISCOVERY_FOLDER}/2026-08/05/{UUID}.yobj"
    assert not discovery_path(UUID, CREATED_AT).startswith("/correspondence")


# ---- deliver_discovery: the verified-principal gate --------------------------------------


def _share():
    return discovery_share(request_uuid=UUID, requester=OPERATOR, created_at=CREATED_AT, scope="projects",
                           shared=PROJECTS, shared_at=AT)


def test_deliver_seals_to_a_verified_principal():
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = deliver_discovery(_share(), _principal(enc_pub.hex()), OPERATOR, verify=_verify)
    assert open_discovery_leaf(leaf, enc_priv)["shared"] == PROJECTS


@pytest.mark.parametrize("principal", [
    None,                                                                    # nothing to verify against
    {"ytype": "/ytypes/principal/", "principal_id": "p", "proof": [         # no enc_key on file
        {"signed_by": OPERATOR, "signature": f"sig-{OPERATOR}"}]},
    {"ytype": "/ytypes/principal/", "principal_id": "p", "enc_key": "aa" * 32, "proof": []},  # unverified
])
def test_deliver_defers_rather_than_sealing_to_an_unverified_key(principal):
    with pytest.raises(CorrespondenceDeliveryError):
        deliver_discovery(_share(), principal, OPERATOR, verify=_verify)


def test_deliver_defers_when_the_recipient_is_not_the_verified_member():
    _, enc_pub = generate_recipient_keypair()
    with pytest.raises(CorrespondenceDeliveryError):
        deliver_discovery(_share(), _principal(enc_pub.hex()), "5Stranger", verify=_verify)
