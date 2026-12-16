"""HLS AES-128 segment crypto for byte-private loops streams — encrypt/decrypt roundtrip, the seq-as-IV
convention, the #EXT-X-KEY tag, and that the 16-byte key seals to a granted listener via keywrap."""
import pytest

from content import hls_crypto as hc
from content.keywrap import generate_recipient_keypair, seal_key_to, unwrap_key


def test_encrypt_decrypt_roundtrip():
    key = hc.new_hls_key()
    assert len(key) == 16
    data = b"a fake .ts segment payload" * 20
    ct = hc.encrypt_segment(data, key, seq=1)
    assert ct != data and len(ct) % 16 == 0                 # encrypted + block-aligned
    assert hc.decrypt_segment(ct, key, seq=1) == data       # native hls.js does this from #EXT-X-KEY


def test_wrong_key_or_seq_does_not_recover_the_plaintext():
    key = hc.new_hls_key()
    ct = hc.encrypt_segment(b"secret frames", key, seq=5)
    # wrong key → PKCS7 unpad fails (or garbage) — never the plaintext.
    # Assert the PROPERTY, not one of its two symptoms. `pytest.raises(Exception)` here was a ~1/256
    # flake AND a weaker claim than the test's name: a wrong key sometimes yields bytes whose tail is
    # valid PKCS7, so unpadding succeeds and nothing is raised — yet the plaintext is still not
    # recovered, which is the thing that actually matters. Confidentiality is "not the plaintext",
    # not "unpadding throws". Several keys, because one draw cannot distinguish luck from a property.
    #
    # ⚠ THE ASSERT MUST BE OUTSIDE THE `try`, and the first version of this fix put it inside. An
    # `AssertionError` IS an `Exception`, so `except Exception: pass` swallowed the very assertion the
    # loop existed to make: the test could not fail. Proven by mutating `decrypt_segment` to ignore the
    # caller's key and decrypt with the right one — the flaky assertion this replaced goes RED under
    # that mutant while the "fixed" one stayed green, so the repair inverted the test's value. A padding
    # error is an acceptable "not recovered"; a swallowed assertion is not an outcome at all.
    for _ in range(32):
        try:
            out = hc.decrypt_segment(ct, hc.new_hls_key(), seq=5)
        except Exception:
            continue                     # a padding error is the other acceptable "not recovered"
        assert out != b"secret frames"
    # wrong seq (IV) → the first block is wrong; the plaintext is not recovered
    assert hc.decrypt_segment(ct, key, seq=5) == b"secret frames"
    # SAME SHAPE, AND THIS BLOCK HAD THE SAME DEFECT BEFORE THIS PR. It is the template the broken fix
    # above was copied from, so it is corrected here rather than left as pre-existing — a vacuous test
    # left standing next to a fixed one is the next author's example.
    try:
        out = hc.decrypt_segment(ct, key, seq=6)
    except Exception:
        out = None                       # a padding error on the wrong IV is also "not recovered"
    assert out != b"secret frames"


def test_key_length_is_enforced():
    with pytest.raises(ValueError):
        hc.encrypt_segment(b"x", b"tooshort", seq=0)
    with pytest.raises(ValueError):
        hc.decrypt_segment(b"x" * 16, b"0" * 32, seq=0)


def test_ext_x_key_line():
    assert hc.ext_x_key_line("mnem-key://sid") == '#EXT-X-KEY:METHOD=AES-128,URI="mnem-key://sid"'
    line = hc.ext_x_key_line("k", iv=(5).to_bytes(16, "big"))
    assert line.endswith(",IV=0x" + (5).to_bytes(16, "big").hex())
    with pytest.raises(ValueError):
        hc.ext_x_key_line("")
    with pytest.raises(ValueError):
        hc.ext_x_key_line("k", iv=b"short")


def test_hls_key_from_content_key_is_deterministic_and_per_session():
    ck = b"a" * 32  # a book content key
    k1 = hc.hls_key_from_content_key(ck, "sid-1")
    assert len(k1) == 16 and k1 != ck[:16]
    # same content key + session → SAME key (streamer and granted listener both derive it — no delivery)
    assert hc.hls_key_from_content_key(ck, "sid-1") == k1
    # a different session → a different key (one session's key can't decrypt another's)
    assert hc.hls_key_from_content_key(ck, "sid-2") != k1
    # a different content key (a non-granted viewer would have none) → a different key
    assert hc.hls_key_from_content_key(b"b" * 32, "sid-1") != k1
    for bad in ((b"", "sid"), (ck, "")):
        with pytest.raises(ValueError):
            hc.hls_key_from_content_key(*bad)
    # the derived key round-trips a segment
    ct = hc.encrypt_segment(b"private frames", k1, seq=0)
    assert hc.decrypt_segment(ct, hc.hls_key_from_content_key(ck, "sid-1"), seq=0) == b"private frames"


def test_the_hls_key_seals_to_a_granted_listener():
    """Delivery: the 16-byte AES key is sealed to the listener's X25519 enc_key (the SAME keywrap the
    content key uses) and unwraps back — so a granted listener gets the key through the book, not a URL."""
    key = hc.new_hls_key()
    priv, pub = generate_recipient_keypair()
    sealed = seal_key_to(key, pub, context=b"hls:sid")
    assert sealed != key
    assert unwrap_key(sealed, priv, context=b"hls:sid") == key
    # a different listener's private key can't unwrap it
    other_priv, _ = generate_recipient_keypair()
    with pytest.raises(Exception):
        unwrap_key(sealed, other_priv, context=b"hls:sid")
