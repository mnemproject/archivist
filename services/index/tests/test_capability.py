"""Slice I-API: capability minting + verification. A short-TTL HMAC token scoped to (book, kuri) —
mint/verify round-trip, expiry, and rejection of tampering / wrong key / malformed tokens."""
import pytest

from index.capability import Capability, CapabilityError, CapabilityMinter

KEY = b"0" * 32
KURI = "blake3://" + "ab" * 32


def _minter(t=1000.0, key=KEY):
    return CapabilityMinter(key, clock=lambda: t)


def test_mint_verify_roundtrip():
    m = _minter()
    cap = m.verify(m.mint("BK", KURI, ttl_seconds=60), now=1030.0)
    assert cap == Capability(book_uuid="BK", kuri=KURI, exp=1060)


def test_expired_returns_none():
    m = _minter()
    tok = m.mint("BK", KURI, ttl_seconds=60)   # exp = 1060
    assert m.verify(tok, now=1060.0) is None    # exactly at exp = expired
    assert m.verify(tok, now=5000.0) is None


def test_wrong_key_rejected():
    tok = _minter().mint("BK", KURI, ttl_seconds=60)
    assert CapabilityMinter(b"1" * 32, clock=lambda: 1000.0).verify(tok, now=1030.0) is None


def test_tampered_payload_rejected():
    m = _minter()
    version, payload, sig = m.mint("BK", KURI, ttl_seconds=60).split(".")
    forged = m.mint("BK", "blake3://" + "ff" * 32, ttl_seconds=60).split(".")[1]  # different kuri's payload
    assert m.verify(f"{version}.{forged}.{sig}", now=1030.0) is None              # sig doesn't cover it


def test_tampered_signature_rejected():
    m = _minter()
    version, payload, _ = m.mint("BK", KURI, ttl_seconds=60).split(".")
    assert m.verify(f"{version}.{payload}.AAAA", now=1030.0) is None


def test_malformed_tokens_return_none():
    m = _minter()
    for bad in ["", "garbage", "a.b", "v1.x", "v2.a.b"]:
        assert m.verify(bad, now=1030.0) is None


def test_scoped_to_book_and_kuri():
    m = _minter()
    cap = m.verify(m.mint("OTHER", KURI, ttl_seconds=60), now=1030.0)
    assert cap is not None and cap.book_uuid == "OTHER" and cap.kuri == KURI


def test_mint_rejects_bad_ttl():
    with pytest.raises(CapabilityError):
        _minter().mint("BK", KURI, ttl_seconds=0)


def test_minter_rejects_short_key():
    with pytest.raises(CapabilityError):
        CapabilityMinter(b"short")


def test_default_clock_real_time():
    m = CapabilityMinter(KEY)                  # real clock
    assert m.verify(m.mint("BK", KURI, ttl_seconds=60)) is not None


# ---- BOOK-SCOPED capabilities (the clone's O(1) negotiation) -------------------------------------------

def test_a_book_scoped_capability_covers_any_kuri_in_its_book():
    """The whole point: one token, every object in one book.

    The scope is a BOOK because that is the ACL's own granularity: a principal reads a book or does not,
    and `authorize_batch` already hands out that same authority N objects per call. It is also the only
    meaningful scope available, since objects are stored hash-addressed under the book prefix, so no
    sub-prefix corresponds to a logical folder.

    This test says NOTHING about other books, and is named accordingly. It used to end "…and no other",
    with `assert cap.book_uuid != "BK2"` as the evidence — a tautology after asserting it equals "BK".
    `covers()` structurally cannot check a book: it takes a kuri. The real cross-book gate is the serve
    route comparing `cap.book_uuid` to the URL's book, in the media server, and it is pinned THERE
    (`a_book_scoped_capability_for_another_book_is_still_403`)."""
    m = _minter()
    cap = m.verify(m.mint_book("BK", ttl_seconds=60), now=1030.0)
    assert cap is not None and cap.book_scoped and cap.book_uuid == "BK"
    for k in (KURI, "blake3://" + "cd" * 32, "blake3://0000"):
        assert cap.covers(k), "a book grant must cover every kuri in its book"


def test_a_PER_OBJECT_capability_still_covers_only_that_object():
    """The regression that would make every existing token a book grant."""
    m = _minter()
    cap = m.verify(m.mint("BK", KURI, ttl_seconds=60), now=1030.0)
    assert cap is not None and not cap.book_scoped
    assert cap.covers(KURI)
    assert not cap.covers("blake3://" + "cd" * 32), "a per-object token widened into a book grant"


def test_the_book_scope_sentinel_CANNOT_be_minted_through_the_per_object_route():
    """THE forgery guard, and the reason `covers` is safe to trust.

    `mint` is called wherever one object is authorized. If it accepted the sentinel as a kuri, then every
    one of those call sites would be a way to obtain a WHOLE-BOOK grant by asking for kuri `*` — and the
    book ACL on `mint_book` would guard nothing. The sentinel must be reachable only through `mint_book`."""
    m = _minter()
    with pytest.raises(CapabilityError):
        m.mint("BK", "*", ttl_seconds=60)

    # positive control: a real kuri mints fine, so the refusal is about the sentinel and not about minting
    assert m.mint("BK", KURI, ttl_seconds=60)


def test_a_book_scoped_capability_expires_like_any_other():
    """A long-lived token would be the obvious way to 'fix' renewal. It is not exempt from expiry."""
    m = _minter()
    tok = m.mint_book("BK", ttl_seconds=60)
    assert m.verify(tok, now=1059.0) is not None      # positive control: fresh
    assert m.verify(tok, now=1060.0) is None
    assert m.verify(tok, now=99999.0) is None


def test_a_book_scoped_capability_is_not_forgeable_with_another_key():
    """Same guarantee the per-object token has — asserted for the wildcard, because a forged wildcard is
    worth a whole book rather than one object."""
    tok = _minter().mint_book("BK", ttl_seconds=60)
    assert _minter(key=b"1" * 32).verify(tok, now=1030.0) is None
    tampered = tok[:-1] + ("A" if tok[-1] != "A" else "B")
    assert _minter().verify(tampered, now=1030.0) is None


# ---- the verb: a book WRITE capability ------------------------------------------------------------------

def test_a_book_WRITE_capability_carries_the_verb_and_a_READ_one_is_byte_identical_to_before():
    """A read token must not change by one byte — every verifier already deployed parses it. The write
    token adds `"v": "w"`, and verification reports it."""
    import base64
    import hashlib
    import hmac
    import json

    from index.capability import READ, WRITE, CapabilityMinter

    key = b"k" * 32
    m = CapabilityMinter(key, clock=lambda: 1000.0)
    read = m.mint_book("BK", ttl_seconds=60)
    legacy_payload = base64.urlsafe_b64encode(json.dumps({"b": "BK", "exp": 1060, "k": "*"}, separators=(",", ":"),
                                                         sort_keys=True).encode()).rstrip(b"=").decode()
    legacy_sig = base64.urlsafe_b64encode(hmac.new(key, f"v1.{legacy_payload}".encode(), hashlib.sha256)
                                          .digest()).rstrip(b"=").decode()
    assert read == f"v1.{legacy_payload}.{legacy_sig}", "a READ book grant changed shape"
    cap = m.verify(read, now=1001.0)
    assert cap.verb == READ and not cap.allows_write

    write = m.mint_book("BK", ttl_seconds=60, verb=WRITE)
    body = json.loads(base64.urlsafe_b64decode(write.split(".")[1] + "=="))
    assert body == {"b": "BK", "exp": 1060, "k": "*", "v": "w"}
    wcap = m.verify(write, now=1001.0)
    assert wcap.allows_write and wcap.book_scoped and wcap.covers("blake3://" + "a" * 64)


def test_an_UNKNOWN_verb_fails_verification_rather_than_reading_as_a_weaker_one():
    import base64
    import hashlib
    import hmac
    import json

    import pytest

    from index.capability import CapabilityError, CapabilityMinter

    key = b"k" * 32
    m = CapabilityMinter(key, clock=lambda: 1000.0)
    with pytest.raises(CapabilityError):
        m.mint_book("BK", ttl_seconds=60, verb="admin")
    payload = base64.urlsafe_b64encode(json.dumps({"b": "BK", "exp": 1060, "k": "*", "v": "admin"},
                                                  separators=(",", ":"), sort_keys=True).encode()).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(hmac.new(key, f"v1.{payload}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    assert m.verify(f"v1.{payload}.{sig}", now=1001.0) is None
