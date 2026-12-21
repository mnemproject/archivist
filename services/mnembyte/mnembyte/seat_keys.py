"""The drive seat's private key: what it opens the grants delivered to it with.

A seat born post-quantum native (provisioner N4d) holds its encryption key as a SEPARATE 24-word PQ seed, mounted as a file
whose path is `MNEMBYTE_SEAT_PQ_WORDS_MOUNT`. Its grants are v2 only (a v1 key opens none of them), so the 96-byte hybrid
private bundle comes from those words, and ONLY if they give the enc key the seat is recorded with: a mounted file that
is missing, malformed or somebody else's is REFUSED. The drive must not boot "healthy" and serve nothing, which is what
a silent fall-back to the account-seed key would do.

Any other seat (no mount) keeps its account-seed derivation as before. The words are read in process only and never
printed, logged or put in an error: a refusal names the problem, never a word or a key.
"""
from __future__ import annotations

import logging
from typing import Mapping, Optional

log = logging.getLogger(__name__)

MOUNT_ENV = "MNEMBYTE_SEAT_PQ_WORDS_MOUNT"


class SeatKeyRefused(Exception):
    """The seat's PQ words are mounted but cannot give its enc key. The message carries no word and no key."""


def _read_words(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeError) as exc:     # UnicodeDecodeError carries the file's bytes: the TYPE only
        raise SeatKeyRefused(f"{MOUNT_ENV} names a file that cannot be read ({type(exc).__name__}): the seat is born "
                             "post-quantum native and cannot open its grants without those words") from None
    words = " ".join(text.split())
    if not words:
        raise SeatKeyRefused(f"{MOUNT_ENV} names an empty file: the seat is born post-quantum native and cannot open "
                             "its grants without its PQ words")
    return words


def seat_enc_private(seat_seed: bytes, enc: Mapping[str, str], env: Optional[Mapping[str, str]] = None) -> bytes:
    """The private key the drive seat opens grants with.

    `seat_seed`: the seat's account seed. `enc`: the seat's recorded pair (`enc_private_hex`, `enc_public_hex`).
    `env`: where `MNEMBYTE_SEAT_PQ_WORDS_MOUNT` is read (default: the process environment).
    Raises `SeatKeyRefused` when the words are mounted and do not give the recorded enc key."""
    import os
    env = os.environ if env is None else env
    enc_private = bytes.fromhex(enc["enc_private_hex"])
    path = str(env.get(MOUNT_ENV) or "").strip()
    if not path:
        try:   # the seat's own seed derives the 96-byte hybrid private key (opens v1 and v2 grants), else the v1 key
            from content.recipient_keys import bundle_from_seed
            bundle = bundle_from_seed(bytes(seat_seed), enc_private)
        except (ImportError, AttributeError, TypeError):
            bundle = None
        if bundle is None:
            log.warning("mnembyte: the seat's recorded enc key is not derived from its account words, so only v1 grants "
                        "open; a seat born post-quantum native needs %s (its grants are v2)", MOUNT_ENV)
            return enc_private
        return bundle
    words = _read_words(path)
    try:
        from mnem_core.pq_seed import derive_pq_identity
        ident = derive_pq_identity(words)
    except Exception as exc:   # noqa: BLE001 — the TYPE only (as the provisioner's _load_seat): the message could carry a word
        raise SeatKeyRefused(f"{MOUNT_ENV} does not hold a usable PQ seed ({type(exc).__name__})") from None
    if ident.x25519_public.hex() != str(enc["enc_public_hex"]).strip().lower():
        raise SeatKeyRefused(f"the PQ words at {MOUNT_ENV} do not give this seat's recorded enc key: it would open none "
                             "of its grants")
    return bytes(ident.private_bundle)
