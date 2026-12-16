"""The address-kind ask's shape, signed bytes and answer filter (stdlib only)."""
import pytest

from content import addresskindpackets as akp

DEP, GEN = "d", "0x" + "ab" * 32
GOOD = {"asker": "5Asker", "genesis": GEN, "created_at": "2026-12-08T10:00:00Z", "nonce": "n" * 16,
        "addresses": ["5A", "5B", "5A"], "signature": "ab" * 64}


def test_the_signed_bytes_bind_every_field_and_the_set_of_addresses():
    base = akp.claim_msg(DEP, GEN, "5Asker", "2026-12-08T10:00:00Z", "n" * 16, ["5A", "5B"])
    assert base == akp.claim_msg(DEP, GEN, "5Asker", "2026-12-08T10:00:00Z", "n" * 16, ["5B", "5A", "5A"])  # order, dupes
    for changed in (akp.claim_msg("e", GEN, "5Asker", "2026-12-08T10:00:00Z", "n" * 16, ["5A", "5B"]),
                    akp.claim_msg(DEP, GEN, "5Other", "2026-12-08T10:00:00Z", "n" * 16, ["5A", "5B"]),
                    akp.claim_msg(DEP, GEN, "5Asker", "2026-12-08T10:00:01Z", "n" * 16, ["5A", "5B"]),
                    akp.claim_msg(DEP, GEN, "5Asker", "2026-12-08T10:00:00Z", "m" * 16, ["5A", "5B"]),
                    akp.claim_msg(DEP, GEN, "5Asker", "2026-12-08T10:00:00Z", "n" * 16, ["5A", "5C"])):
        assert changed != base
    assert base.startswith(b"mnem-address-kind:d:0x")


def test_build_request_is_closed_and_dedupes():
    r = akp.build_request(DEP, GOOD, received_at="2026-12-08T10:00:05Z")
    assert r["addresses"] == ["5A", "5B"] and r["status"] == "pending"
    assert r["uuid"] == akp.request_uuid(DEP, "5Asker", "n" * 16)
    for bad in ({**GOOD, "handle": "x"}, {**GOOD, "addresses": []}, {**GOOD, "addresses": ["5A", 3]},
                {**GOOD, "addresses": ["not an address!"]}, {**GOOD, "nonce": "short"},
                {**GOOD, "addresses": [f"{i:064x}" for i in range(201)]}):
        with pytest.raises(ValueError):
            akp.build_request(DEP, bad, received_at="2026-12-08T10:00:05Z")


def test_build_answer_keeps_kind_and_status_only():
    out = akp.build_answer("u", DEP, created_at="t", results={
        "5A": {"kind": "agent", "status": "active", "handle": "h", "machine": "m"},
        "5B": {"kind": "wizard", "status": "active"}, "5C": "junk"})
    assert out["results"] == {"5A": {"kind": "agent", "status": "active"},
                              "5B": {"kind": "unknown", "status": "unknown"},
                              "5C": {"kind": "unknown", "status": "unknown"}}
    assert akp.build_answer("u", DEP, refusal="made-up", created_at="t")["reason"] == akp.REFUSALS["unavailable"]


def test_rate_limiter_window():
    rl = akp.RateLimiter(limit=2, window=60)
    assert rl.allow("a", 0) and rl.allow("a", 1) and not rl.allow("a", 2)
    assert rl.allow("b", 2) and rl.allow("a", 61)


def test_a_trailing_newline_is_not_a_valid_nonce_asker_or_address():
    for bad in ({**GOOD, "nonce": "n" * 16 + "\n"}, {**GOOD, "asker": "5Asker\n"}, {**GOOD, "addresses": ["5A\n"]}):
        with pytest.raises(ValueError):
            akp.build_request(DEP, bad, received_at="2026-12-08T10:00:05Z")
