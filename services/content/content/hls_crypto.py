"""HLS AES-128 segment encryption — the bytes-privacy step for `granted` Live streams.

The discovery layer (`directory_card` visibility) keeps a granted stream off the public listing; this makes
its BYTES private too. It uses STANDARD HLS AES-128 (`#EXT-X-KEY:METHOD=AES-128`) so hls.js decrypts it
natively in the browser — no custom player. The flow:

  - a session mints a 16-byte AES key (`new_hls_key`);
  - `ops/stream.py go-live` encrypts each segment before PUT (`encrypt_segment`) and the playlist carries
    an `#EXT-X-KEY` line (`ext_x_key_line`) — the media server serves the CIPHERTEXT segments capless
    (public GET, unchanged), but they are useless without the key;
  - the key is DERIVED from the book's content key and the session id (`hls_key_from_content_key`), so a
    granted listener, who already holds the content key through its read grant (v2 to a PQ-native reader,
    build plan N2), derives the same key; nothing is sealed or sent per stream, and the key never transits a
    fetchable endpoint. The listener hands it to hls.js via a key-loader. A random key (`new_hls_key`) would
    have to be sealed to each listener's principal RECORD (`content.recipient_seal.seal_to`: v2 to a PQ-native
    listener, never v1), never to a bare X25519 key; no caller does that today.

A PUBLIC stream is unchanged — plaintext segments, no `#EXT-X-KEY` (EP-3). Only `granted` streams encrypt.

IV convention: no explicit `IV=` in `#EXT-X-KEY`, so the player derives the IV from the segment's media
sequence number (the HLS default) — we use the same `seq → 16-byte big-endian` here, so encrypt/decrypt and
the browser agree without shipping an IV per segment.
"""
from __future__ import annotations

import os
from typing import Optional

import blake3
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

HLS_KEY_LEN = 16  # AES-128 — the HLS standard the browser decrypts natively
_HLS_KDF_CONTEXT = "mnem live hls key v1"


def new_hls_key() -> bytes:
    """A fresh RANDOM 16-byte AES-128 key (when you want a key independent of the book content key — then
    it must be sealed to each listener's record with `content.recipient_seal.seal_to`). For the key-delivery-FREE
    path, prefer `hls_key_from_content_key`."""
    return os.urandom(HLS_KEY_LEN)


def hls_key_from_content_key(content_key: bytes, session_id: str) -> bytes:
    """Derive the session's 16-byte AES-128 key DETERMINISTICALLY from the book's content key + the session
    id (blake3 KDF, domain-separated). The key-delivery-FREE design: a GRANTED listener already holds the
    book content key (via the normal read grant), so it derives the SAME key and decrypts — no separate key
    seal or transfer. The streamer (`go-live`) derives it identically. A non-granted viewer lacks the
    content key, so it can't derive the AES key and the capless ciphertext stays private. Per session, so
    one session's key can't decrypt another's."""
    if not content_key:
        raise ValueError("content_key required")
    if not session_id:
        raise ValueError("session_id required")
    material = content_key + b":" + session_id.encode("utf-8")
    return blake3.blake3(material, derive_key_context=_HLS_KDF_CONTEXT).digest(length=HLS_KEY_LEN)


def _iv_for_seq(seq: int) -> bytes:
    """The HLS default IV when `#EXT-X-KEY` carries none: the media sequence number as a 128-bit big-endian
    integer. Using it on both sides means the playlist ships no per-segment IV and the browser still agrees."""
    if seq < 0:
        raise ValueError("segment seq must be >= 0")
    return seq.to_bytes(16, "big")


def encrypt_segment(data: bytes, key: bytes, seq: int) -> bytes:
    """AES-128-CBC + PKCS7, IV = seq (HLS convention). Returns the ciphertext the media server serves."""
    if len(key) != HLS_KEY_LEN:
        raise ValueError(f"HLS key must be {HLS_KEY_LEN} bytes (AES-128)")
    padder = PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(_iv_for_seq(seq))).encryptor()
    return enc.update(padded) + enc.finalize()


def decrypt_segment(data: bytes, key: bytes, seq: int) -> bytes:
    """Inverse of `encrypt_segment` (what hls.js does natively from the `#EXT-X-KEY`). For tests + a
    server-side verify; the real decryption happens in the granted listener's browser."""
    if len(key) != HLS_KEY_LEN:
        raise ValueError(f"HLS key must be {HLS_KEY_LEN} bytes (AES-128)")
    dec = Cipher(algorithms.AES(key), modes.CBC(_iv_for_seq(seq))).decryptor()
    padded = dec.update(data) + dec.finalize()
    unpadder = PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def ext_x_key_line(key_uri: str, *, iv: Optional[bytes] = None) -> str:
    """The `#EXT-X-KEY` playlist tag for an AES-128 stream. `key_uri` is where the player fetches the key —
    for a mnem private stream this is a client-local handle the key-loader intercepts (the key came from the
    book, sealed), NOT a public URL. An explicit `iv` is optional (omitted → the player uses the seq)."""
    if not key_uri:
        raise ValueError("ext_x_key_line needs a key_uri")
    line = f'#EXT-X-KEY:METHOD=AES-128,URI="{key_uri}"'
    if iv is not None:
        if len(iv) != 16:
            raise ValueError("IV must be 16 bytes")
        line += ",IV=0x" + iv.hex()
    return line
