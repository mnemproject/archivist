"""content.correspondence relay — a request ROUTED to a role-holding operator (the outbound mirror of the
correspondence response, mnem-request-loop role-gate + relay routing).

Proves:
  - build_relay_leaf → serialize → open_relay_leaf round-trips the full payload (subject/body/params/kind/
    requester + origin_book, all recovered from inside the seal); the cleartext envelope carries ONLY
    request_uuid/relayed_at; origin_book + requester + the body TEXT never appear in the leaf cleartext;
  - a WRONG enc-private can't open it; TAMPERING the sealed bytes fails; the seal is bound to the
    request_uuid (a leaf for uuid A can't open under uuid B — the `_relay_ctx` AAD);
  - relay_path date-shards on the request's stable created_at (supersede-in-place);
  - relay_payload lifts subject/body from params, keeps full params, tolerates missing params;
  - deliver_relay gates on the verified principal (defers when principal is None / doesn't verify / target
    not a verified member / no enc_key), exactly like deliver_response.
"""
import json

import pytest

from content.correspondence import (CorrespondenceDeliveryError, RELAY_FOLDER, RELAY_YTYPE, _relay_ctx,
                                     build_relay_leaf, deliver_relay, open_relay_leaf, relay_path,
                                     relay_payload)
from content.keywrap import KeyUnwrapError, generate_recipient_keypair

UUID = "b7c8d9e0-1a2b-4c3d-8e4f-5a6b7c8d9e01"
CREATED_AT = "2026-07-14T05:00:00Z"
RELAYED_AT = "2026-07-14T09:00:00Z"
ORIGIN_BOOK = "custodian-request-book-uuid"
REQUESTER = "5Requester"
BODY = "Please review pull request #7 on the loops app before I deploy."

REQUEST_YOBJ = {
    "ytype": "/ytypes/request/", "uuid": UUID, "kind": "pull_request", "created_at": CREATED_AT,
    "requester": REQUESTER,
    "params": {"subject": "review PR #7", "body": BODY, "pr_number": 7, "app_id": "loops"},
}

PAYLOAD = relay_payload(REQUEST_YOBJ)


def _principal(enc_pub_hex, *, address="5Target"):
    """A minimal principal yObj verify_principal accepts (one co-signed proof entry)."""
    return {"ytype": "/ytypes/principal/", "principal_id": "pid-target", "enc_key": enc_pub_hex,
            "proof": [{"signed_by": address, "signature": f"sig-{address}"}]}


def _verify(addr, msg, sig):
    return sig == f"sig-{addr}"


def test_round_trip_recovers_the_payload_and_envelope():
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = build_relay_leaf(request_uuid=UUID, relayed_at=RELAYED_AT, origin_book=ORIGIN_BOOK,
                            requester=REQUESTER, payload=PAYLOAD, recipient_enc_pub=enc_pub)
    leaf = json.loads(json.dumps(leaf))                    # filed as canonical JSON in the target's book

    assert leaf["ytype"] == RELAY_YTYPE
    assert leaf["request_uuid"] == UUID and leaf["relayed_at"] == RELAYED_AT
    # origin_book + requester are SEALED now — neither in the cleartext leaf (nor their values anywhere)
    assert "origin_book" not in leaf and "requester" not in leaf
    assert ORIGIN_BOOK not in json.dumps(leaf) and REQUESTER not in json.dumps(leaf)

    got = open_relay_leaf(leaf, enc_priv)
    assert got["uuid"] == UUID and got["kind"] == "pull_request" and got["created_at"] == CREATED_AT
    assert got["requester"] == REQUESTER
    assert got["subject"] == "review PR #7" and got["body"] == BODY
    assert got["params"] == REQUEST_YOBJ["params"]
    # open_relay_leaf also grafts the cleartext envelope fields onto the returned payload
    assert got["relayed_at"] == RELAYED_AT and got["origin_book"] == ORIGIN_BOOK


def test_body_text_never_appears_in_the_leaf_cleartext():
    _, enc_pub = generate_recipient_keypair()
    leaf = build_relay_leaf(request_uuid=UUID, relayed_at=RELAYED_AT, origin_book=ORIGIN_BOOK,
                            requester=REQUESTER, payload=PAYLOAD, recipient_enc_pub=enc_pub)
    assert BODY not in json.dumps(leaf)                    # the ONLY place the body lives is `sealed`


def test_wrong_enc_private_cannot_open():
    _, enc_pub = generate_recipient_keypair()
    other_priv, _ = generate_recipient_keypair()
    leaf = build_relay_leaf(request_uuid=UUID, relayed_at=RELAYED_AT, origin_book=ORIGIN_BOOK,
                            requester=REQUESTER, payload=PAYLOAD, recipient_enc_pub=enc_pub)
    with pytest.raises(KeyUnwrapError):
        open_relay_leaf(leaf, other_priv)


def test_tampered_sealed_bytes_fail():
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = build_relay_leaf(request_uuid=UUID, relayed_at=RELAYED_AT, origin_book=ORIGIN_BOOK,
                            requester=REQUESTER, payload=PAYLOAD, recipient_enc_pub=enc_pub)
    raw = bytearray(bytes.fromhex(leaf["sealed"]))
    raw[-1] ^= 0x01                                        # flip a ciphertext/tag bit → AEAD check fails
    tampered = dict(leaf, sealed=bytes(raw).hex())
    with pytest.raises(KeyUnwrapError):
        open_relay_leaf(tampered, enc_priv)


def test_context_binds_to_the_request_uuid():
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = build_relay_leaf(request_uuid=UUID, relayed_at=RELAYED_AT, origin_book=ORIGIN_BOOK,
                            requester=REQUESTER, payload=PAYLOAD, recipient_enc_pub=enc_pub)
    # a leaf sealed for uuid A cannot be opened under uuid B — the `_relay_ctx(request_uuid)` AAD changes
    forged = dict(leaf, request_uuid="00000000-0000-0000-0000-000000000000")
    with pytest.raises(KeyUnwrapError):
        open_relay_leaf(forged, enc_priv)


def test_relay_path_shard_and_supersede_in_place():
    assert relay_path("u1", "2026-07-14T05:00:00Z") == f"{RELAY_FOLDER}/2026-07/14/u1.yobj"
    # same uuid + created_at → same leaf (supersede-in-place; the version trail is the audit log)
    assert relay_path(UUID, CREATED_AT) == relay_path(UUID, CREATED_AT)
    assert _relay_ctx(UUID) == f"mnem-relay:{UUID}".encode()


def test_relay_payload_lifts_subject_body_keeps_full_params():
    p = relay_payload(REQUEST_YOBJ)
    assert p["subject"] == "review PR #7" and p["body"] == BODY
    assert p["params"] == REQUEST_YOBJ["params"]           # full params retained (typed machine fields)
    assert p["uuid"] == UUID and p["kind"] == "pull_request" and p["requester"] == REQUESTER


def test_relay_payload_tolerates_missing_params():
    p = relay_payload({"uuid": UUID, "kind": "message", "created_at": CREATED_AT, "requester": REQUESTER})
    assert p["subject"] is None and p["body"] is None and p["params"] == {}


def test_deliver_relay_round_trips_to_a_verified_principal():
    enc_priv, enc_pub = generate_recipient_keypair()
    leaf = deliver_relay(REQUEST_YOBJ, origin_book=ORIGIN_BOOK, relayed_at=RELAYED_AT,
                         principal_yobj=_principal(enc_pub.hex()), target_address="5Target", verify=_verify)
    assert leaf["ytype"] == RELAY_YTYPE
    assert open_relay_leaf(leaf, enc_priv)["body"] == BODY


def test_deliver_relay_defers_when_principal_is_none():
    with pytest.raises(CorrespondenceDeliveryError):
        deliver_relay(REQUEST_YOBJ, origin_book=ORIGIN_BOOK, relayed_at=RELAYED_AT,
                      principal_yobj=None, target_address="5Target", verify=_verify)


def test_deliver_relay_defers_when_principal_does_not_verify():
    _, enc_pub = generate_recipient_keypair()
    principal = _principal(enc_pub.hex())
    principal["proof"] = []                                # no proof entries → verify_principal is False
    with pytest.raises(CorrespondenceDeliveryError):
        deliver_relay(REQUEST_YOBJ, origin_book=ORIGIN_BOOK, relayed_at=RELAYED_AT,
                      principal_yobj=principal, target_address="5Target", verify=_verify)


def test_deliver_relay_defers_when_target_not_a_verified_member():
    _, enc_pub = generate_recipient_keypair()
    with pytest.raises(CorrespondenceDeliveryError):
        deliver_relay(REQUEST_YOBJ, origin_book=ORIGIN_BOOK, relayed_at=RELAYED_AT,
                      principal_yobj=_principal(enc_pub.hex()), target_address="5Stranger", verify=_verify)


def test_deliver_relay_defers_when_no_enc_key():
    principal = _principal("deadbeef")
    principal.pop("enc_key")
    with pytest.raises(CorrespondenceDeliveryError):
        deliver_relay(REQUEST_YOBJ, origin_book=ORIGIN_BOOK, relayed_at=RELAYED_AT,
                      principal_yobj=principal, target_address="5Target", verify=_verify)
