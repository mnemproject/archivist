"""What a principal record publishes as its encryption keys (post-quantum design PD1/PD2, build plan N2).

`ops/seed-principal.py` and `ops/register-mailbox.py` build a principal yObj from an identity's join keys. Which
encryption keys that record carries is decided HERE, once, for both:

  * a BORN-NATIVE identity (minted PQ-native: the vault record, or the join keys the mint wrote, carry the marker
    `pq_native: {since}`, or the keys record their enc key as derived from the PQ seed) publishes its PQ-seed
    X25519 `enc_key` AND exactly one `enc_keys[]` entry, labelled `hkdf-sha256(pq-seed)/mnem-pq-enc-hybrid/v1`,
    derived from its PQ words (`mnem_core.pq_seed.pq_seed_enc_key_entry`, which refuses the account's own seed
    by public key and an `enc_key` that is not the PQ seed's X25519 half);
  * ANY OTHER identity publishes exactly what it did before: its `enc_key` and no `enc_keys[]`. That includes an
    operator identity that holds PQ words (`keys/pq-words.json`) for its bound ML-DSA key: holding PQ words is
    NOT the marker, and moving such an identity's `enc_key` is the migration's job (PQ2m), in its order, never a
    side effect of a routine `register-mailbox.py` run.

WHY A SEPARATE SEED (design PD1, corrected in revision 7). Not because a quantum attacker could derive an own-seed
key from the public key: Shor's algorithm recovers the sr25519 secret SCALAR, not the mini secret that is hashed to
produce it, and every encryption key is derived from the mini secret. The reasons are ENTROPY (an account minted
before 2026-12-05 has 12 words, 128 bits, which caps any key derived from it near NIST level 1; the PQ seed is
always 24 words) and KEY SEPARATION (signing and encryption from different secrets, and an encryption identity
that can rotate without moving the account).

FAIL CLOSED. A born-native identity whose PQ words are missing, or do not give its `enc_key`, publishes NOTHING
(`PublishRefused`): a record with its `enc_key` and no entry would have every sealer write v1 to it.

The PQ words are read in process only, never printed, logged or returned; refusals name no word and no key.
"""
from __future__ import annotations

import json
import os
from typing import Optional

#: the `enc_derivation` a born-native mint records in its join keys (= the PQ-seed entry label, frozen)
ENC_DERIVATION_PQ = "hkdf-sha256(pq-seed)/mnem-pq-enc-hybrid/v1"
#: the file the PQ words live in, beside the join keys (vault `keys/`, a legacy workspace, the custody copy)
PQ_WORDS_NAME = "pq-words.json"


class PublishRefused(Exception):
    """The identity is born PQ-native but its PQ-seed entry cannot be built; nothing may be published."""


def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as f:  # ship-closure: optional (a caller's identity file; absent reads as none)
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _vault_record_of_keyfile(keyfile: str) -> Optional[dict]:
    """The vault identity record (`<identity>/identity.json`) of a keyfile at `<identity>/keys/join-keys.json`."""
    keys_dir = os.path.dirname(os.path.abspath(os.path.expanduser(keyfile)))
    if os.path.basename(keys_dir) != "keys":
        return None
    return _read_json(os.path.join(os.path.dirname(keys_dir), "identity.json"))


def _vault_record_of_dep(dep: str) -> Optional[dict]:
    from mnem_core import operator_vault as ov
    from mnem_core.ops import vault_cli as vcli
    seat = vcli.read_workspace_seat(dep)
    if seat is None:
        return None
    try:
        return ov.read_identity(seat["vault"], seat["deployment"], seat["identity"])
    except Exception:  # noqa: BLE001 — an unreadable record carries no marker
        return None


def is_born_native(keys: dict, *, dep: Optional[str] = None, keyfile: Optional[str] = None) -> bool:
    """True iff the identity was MINTED PQ-native: the born-native marker on its vault record (through the
    workspace seat, or the record beside a vault keyfile), the same marker carried in the join keys the mint
    wrote, or the keys' own `enc_derivation` naming the PQ seed (written only by a PQ-native mint). Never inferred
    from whether PQ words exist."""
    from mnem_core import operator_vault as ov
    records = [keys]
    if dep:
        records.append(_vault_record_of_dep(dep))
    if keyfile:
        records.append(_vault_record_of_keyfile(keyfile))
    if any(ov.is_pq_native(r) for r in records if isinstance(r, dict)):
        return True
    return isinstance(keys, dict) and keys.get("enc_derivation") == ENC_DERIVATION_PQ


def pq_words_of(*, dep: Optional[str] = None, keyfile: Optional[str] = None) -> Optional[str]:
    """The identity's PQ words, in process only: from the workspace (`mnem_core.ops.join_request.read_pq_words`:
    the seat's vault `keys/pq-words.json`, else the legacy `<dep>/pq-words.json`), or the `pq-words.json` file
    beside a keyfile (`…join-keys.json` → `…pq-words.json`, the vault's and the custody copy's layout)."""
    if dep:
        from mnem_core.ops.join_request import read_pq_words
        words = read_pq_words(dep)
        if words:
            return words
    if keyfile:
        path = os.path.abspath(os.path.expanduser(keyfile))
        base = os.path.basename(path)
        if base.endswith("join-keys.json"):
            rec = _read_json(os.path.join(os.path.dirname(path), base[:-len("join-keys.json")] + PQ_WORDS_NAME))
            words = (rec or {}).get("pq_mnemonic")
            if words:
                return " ".join(str(words).split())
    return None


def published_enc_keys(keys: dict, *, dep: Optional[str] = None,
                       keyfile: Optional[str] = None) -> "tuple[str, Optional[list]]":
    """`(enc_key, enc_keys)` the principal record publishes: `(enc_key, None)` for an identity that is not born
    PQ-native (unchanged), `(enc_key, [the PQ-seed entry])` for one that is. Raises `PublishRefused` when a
    born-native identity's entry cannot be built from its PQ words."""
    enc_key = str(keys.get("enc_public_hex") or "")
    if not is_born_native(keys, dep=dep, keyfile=keyfile):
        return enc_key, None
    words = pq_words_of(dep=dep, keyfile=keyfile)
    if not words:
        raise PublishRefused("this identity was born PQ-native and its PQ words are not in the vault, the workspace "
                             "or beside the keyfile; its principal must carry its PQ-seed encryption key, so "
                             "nothing is published")
    entry = None
    try:
        from substrateinterface import Keypair

        from mnem_core.pq_seed import pq_seed_enc_key_entry
        account_public = bytes(Keypair.create_from_mnemonic(str(keys["sr25519_mnemonic"]),
                                                            ss58_format=42).public_key)
        entry = pq_seed_enc_key_entry(words, account_public=account_public, enc_key_hex=enc_key.lower())
    except Exception:  # noqa: BLE001 — never echo the reason, which may quote the words
        entry = None
    finally:
        del words
    if entry is None:
        raise PublishRefused("this identity's PQ words do not give its enc_key (or are its account's own seed, or "
                             "cannot be read as a PQ seed); nothing is published")
    return enc_key.lower(), [entry]


class ReaderRefused(Exception):
    """A born-native identity's private key cannot be built; the message names no word and no key."""


def _words_candidates(keyfile: Optional[str], dep: Optional[str], also_keyfiles) -> list:
    """The PQ words to try, current first: the live `pq-words.json`, then a rotation's `pq-words.next.json` and
    `pq-words.retired-*.json` beside the keyfile (a rotation moves the words that give the keyfile's enc key aside while
    `join-keys.json` keeps that key). Each is used only if its public key matches, so an extra candidate cannot widen what opens."""
    import glob
    out, seen = [], set()
    for kf in [keyfile, *(also_keyfiles or [])]:
        try:
            words = pq_words_of(dep=dep if kf is keyfile else None, keyfile=kf)
        except (OSError, ValueError):
            words = None
        if words and words not in seen:
            seen.add(words); out.append(words)
        if kf:
            base = os.path.basename(os.path.abspath(os.path.expanduser(kf)))
            if base.endswith("join-keys.json"):
                folder = os.path.dirname(os.path.abspath(os.path.expanduser(kf)))
                stem = base[:-len("join-keys.json")]
                for name in (sorted(glob.glob(os.path.join(glob.escape(folder), glob.escape(stem) + "pq-words.retired-*.json")), reverse=True)
                             + [os.path.join(folder, stem + "pq-words.next.json")]):
                    try:
                        words = " ".join(str((_read_json(name) or {}).get("pq_mnemonic") or "").split())
                    except (OSError, ValueError):
                        words = ""
                    if words and words not in seen:
                        seen.add(words); out.append(words)
    return out


def reader_private(keys: dict, *, dep: Optional[str] = None, keyfile: Optional[str] = None,
                   also_keyfiles=None) -> bytes:
    """The private key an identity opens mail, grants and capabilities with.

    A BORN-NATIVE identity (`is_born_native`): the 96-byte bundle from its PQ words, and only if the seed gives its enc
    key (public half compared); missing or non-matching words are `ReaderRefused` (FAIL CLOSED, as core's
    `register_join.reader_private`: it also refuses material sealed v1 to the same X25519 half, which opened before this,
    because a PQ-seed identity is never sealed v1 to by PD1 and a silent fallback hides the missing words). Any other
    identity: its account-seed key as before, except that a words file that DOES give its enc key is used. The words are
    read in process only, never printed or returned. `also_keyfiles`: other keyfile paths whose words to try (a bound seat's)."""
    from mnem_core.recipient_keys import recipient_private
    born = is_born_native(keys, dep=dep, keyfile=keyfile)
    enc_pub = str(keys.get("enc_public_hex") or "").lower()
    enc_priv = str(keys.get("enc_private_hex") or "").lower()
    bundle = None
    for words in _words_candidates(keyfile, dep, also_keyfiles):
        try:
            from mnem_core.pq_seed import derive_pq_identity
            ident = derive_pq_identity(words)
        except (OSError, ValueError):       # a malformed words file is no key; a real defect is not swallowed
            continue
        if (enc_pub and ident.x25519_public.hex() == enc_pub) or \
                (not enc_pub and enc_priv and bytes(ident.private_bundle[:32]).hex() == enc_priv):
            bundle = bytes(ident.private_bundle)
            break
    if bundle is not None:
        return bundle
    if born:
        raise ReaderRefused("this identity was born post-quantum native and its PQ words are missing or do not give its "
                            "enc key: what is sealed to its PQ-seed key cannot be opened (put its pq-words.json beside "
                            "the keyfile, or in the vault)")
    return recipient_private(keys)
