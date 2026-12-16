"""The machine-requests ask's shape, signed bytes and closed answer (stdlib only)."""
import pytest

from content import machinerequestpackets as mrp

DEP, GEN = "d", "0x" + "ab" * 32
GOOD = {"asker": "5Asker", "genesis": GEN, "created_at": "2026-12-12T10:00:00Z", "nonce": "n" * 16,
        "signature": "ab" * 64}
SEALED = "AbC123+/=_:.-" * 8


def test_the_signed_bytes_bind_every_field_and_are_not_an_address_kind_ask():
    base = mrp.claim_msg(DEP, GEN, "5Asker", "2026-12-12T10:00:00Z", "n" * 16)
    assert base == b"mnem-machine-requests:d:" + GEN.encode() + b":5Asker:2026-12-12T10:00:00Z:" + b"n" * 16
    for changed in (mrp.claim_msg("e", GEN, "5Asker", "2026-12-12T10:00:00Z", "n" * 16),
                    mrp.claim_msg(DEP, "0x" + "cd" * 32, "5Asker", "2026-12-12T10:00:00Z", "n" * 16),
                    mrp.claim_msg(DEP, GEN, "5Other", "2026-12-12T10:00:00Z", "n" * 16),
                    mrp.claim_msg(DEP, GEN, "5Asker", "2026-12-12T10:00:01Z", "n" * 16),
                    mrp.claim_msg(DEP, GEN, "5Asker", "2026-12-12T10:00:00Z", "m" * 16)):
        assert changed != base


def test_build_request_is_closed_and_derives_its_uuid():
    r = mrp.build_request(DEP, GOOD, received_at="2026-12-12T10:00:05Z")
    assert r["kind"] == mrp.MACHINE_REQUEST_KIND and r["status"] == "pending"
    assert r["uuid"] == mrp.request_uuid(DEP, "5Asker", "n" * 16)
    assert set(r) == {"kind", "uuid", "deployment", "asker", "genesis", "created_at", "nonce", "signature",
                      "received_at", "status"}
    # there is no parameter that names a person or an invite
    for bad in ({**GOOD, "person": "k3x9q2ma"}, {**GOOD, "invite_id": "inv-1"}, {**GOOD, "addresses": ["5A"]},
                {**GOOD, "nonce": "short"}, {**GOOD, "asker": "not an address!"},
                {**GOOD, "genesis": "0x12"}, {**GOOD, "signature": "zz"}, {**GOOD, "created_at": "yesterday"},
                {k: v for k, v in GOOD.items() if k != "nonce"}, "x"):
        with pytest.raises(ValueError):
            mrp.build_request(DEP, bad, received_at="2026-12-12T10:00:05Z")


def test_verify_request_uses_the_signed_bytes_and_survives_a_raising_verifier():
    r = mrp.build_request(DEP, GOOD, received_at="2026-12-12T10:00:05Z")
    seen = []
    assert mrp.verify_request(r, verify=lambda a, m, s: seen.append((a, m, s)) or True)
    assert seen == [("5Asker", mrp.claim_msg(DEP, GEN, "5Asker", "2026-12-12T10:00:00Z", "n" * 16), "ab" * 64)]

    def boom(*_):
        raise RuntimeError("x")
    assert mrp.verify_request(r, verify=boom) is False


def test_the_answer_is_a_closed_shape_and_a_refusal_carries_only_a_fixed_word():
    a = mrp.build_answer("u", DEP, sealed=SEALED, signature="ab" * 64, signer="5Cust", created_at="2026-12-12T10:00:00Z")
    assert a == {"uuid": "u", "deployment": DEP, "status": "answered", "sealed": SEALED, "signature": "ab" * 64,
                 "signer": "5Cust", "created_at": "2026-12-12T10:00:00Z"}
    for code in ("not_interactive", "not_active", "rate_limited", "unavailable", "bad_request", "too_old"):
        r = mrp.build_answer("u", DEP, refusal=code, created_at="t")
        assert r["reason"] == mrp.REFUSALS[code] and r["reason_code"] == code and "sealed" not in r
    # an unknown code is "cannot tell", never echoed
    r = mrp.build_answer("u", DEP, refusal="the directory says: alice@example.org", created_at="t")
    assert r["reason_code"] == "unavailable" and "alice" not in str(r)
    for bad in (dict(sealed=None, signature="ab", signer="5C"), dict(sealed="", signature="ab"),
                dict(sealed='{"requests":[]}', signature="ab"), dict(sealed="<b>x</b>", signature="ab"),
                dict(sealed="x" * (mrp.MAX_SEALED_CHARS + 1), signature="ab"), dict(sealed=SEALED, signature="no"), dict(sealed=SEALED, signature="ab", signer=None)):
        with pytest.raises(ValueError):
            mrp.build_answer("u", DEP, created_at="t", **bad)


def test_window_refusal():
    now = mrp.parse_ts("2026-12-12T10:00:00Z")
    assert mrp.window_refusal("2026-12-12T09:59:30Z", now=now) is None
    assert "too old" in mrp.window_refusal("2026-12-12T09:00:00Z", now=now)
    assert "future" in mrp.window_refusal("2026-12-12T11:00:00Z", now=now)
    assert mrp.window_refusal("nope", now=now)


def _answered(signer_key, signer_name="5Cust"):
    body = {"uuid": "u", "deployment": DEP, "status": "answered", "as_of": "2026-12-12T10:00:00Z",
            "person": {"handle": "k3x9q2ma"}, "requests": [], "truncated": False}
    sig = signer_key + "|" + mrp.answer_msg(DEP, "0xgen", "u", "asker1", "2026-12-12T10:00:00Z", body, signer_name).hex()
    ans = {"uuid": "u", "deployment": DEP, "status": "answered", "sealed": SEALED, "signature": sig,
           "signer": signer_name, "created_at": "2026-12-12T10:00:00Z"}
    return ans, body


def _verify_with(addr, msg, sig):
    """sr25519 stand-in: a signature is `<key>|<hex of the signed bytes>`; it verifies under `addr` only if `<key>` is it."""
    key, _, signed = sig.partition("|")
    return key == addr and signed == msg.hex()


def test_an_answer_verifies_only_under_the_custodian_address_the_asker_already_trusts():
    ans, body = _answered("5Cust")
    assert mrp.verify_answer(ans, body, "5Cust", genesis="0xgen", asker="asker1", verify=_verify_with, expected_uuid="u")
    # a FORGED answer: another key signs and names ITSELF as signer. Valid under its own name, refused under the pin.
    forged, fbody = _answered("5Evil", "5Evil")
    assert _verify_with("5Evil", mrp.answer_msg(DEP, "0xgen", "u", "asker1", forged["created_at"], fbody, "5Evil"),
                        forged["signature"])
    assert not mrp.verify_answer(forged, fbody, "5Cust", genesis="0xgen", asker="asker1", verify=_verify_with, expected_uuid="u")
    # naming the trusted signer but signing with another key does not verify either
    liar, lbody = _answered("5Evil", "5Cust")
    assert not mrp.verify_answer(liar, lbody, "5Cust", genesis="0xgen", asker="asker1", verify=_verify_with, expected_uuid="u")
    # a body changed after signing, or another ask's genesis/asker, fails; garbage fails closed
    assert not mrp.verify_answer(ans, {**body, "requests": [{"x": 1}]}, "5Cust", genesis="0xgen", asker="asker1",
                                 verify=_verify_with, expected_uuid="u")
    assert not mrp.verify_answer(ans, body, "5Cust", genesis="0xother", asker="asker1", verify=_verify_with,
                                 expected_uuid="u")
    assert not mrp.verify_answer({}, body, "5Cust", genesis="0xgen", asker="asker1", verify=_verify_with, expected_uuid="u")


def test_the_told_set_keeps_the_first_two_and_the_newest_so_neither_arrival_order_loses_the_real_machine():
    def dep(i):
        return {"uuid": f"d{i:02d}", "deposited_at": f"2026-12-12T09:{i:02d}:00Z"}
    told, folded = mrp.told_deposits([dep(i) for i in range(23)])
    assert [d["uuid"] for d in told] == ["d00", "d01", "d22"] and folded == 20
    assert mrp.told_deposits([dep(i) for i in range(3)])[1] == 0
    # a depositor's back-dated claim is not what the order is made of: only `deposited_at` is read
    claim = {**dep(5), "created_at": "1999-01-01T00:00:00Z"}
    assert mrp.told_deposits([dep(1), dep(2), dep(3), claim])[0][-1]["uuid"] == "d05"


def test_an_answer_for_another_ask_is_refused_when_the_asker_names_its_own_uuid():
    ans, body = _answered("5Cust")
    ok = dict(genesis="0xgen", asker="asker1", verify=_verify_with)
    assert mrp.verify_answer(ans, body, "5Cust", expected_uuid="u", **ok)
    assert not mrp.verify_answer(ans, body, "5Cust", expected_uuid="some-other-ask", **ok)    # a replayed older answer
    assert not mrp.verify_answer(ans, {**body, "uuid": "x"}, "5Cust", expected_uuid="u", **ok)


def test_expected_uuid_is_required_so_a_caller_cannot_forget_to_bind_the_answer_to_its_ask():
    import pytest
    ans, body = _answered("5Cust")
    with pytest.raises(TypeError):
        mrp.verify_answer(ans, body, "5Cust", genesis="0xgen", asker="asker1", verify=_verify_with)
