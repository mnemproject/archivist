"""The custodian's keyring-escrow config, chosen by whether the custodian was BORN post-quantum native.

Post-quantum design PD1/PD2, build plan N2. Every minting stack escrows the book keys it mints under the custodian's
home key, and grants that home key once to the custodian's recovery key (`content.escrow`, K2). Which recovery key:

  * a BORN-NATIVE custodian (its born-native marker, `pq_native: {since: <ISO instant>}`, is given) has its home
    grant written v2 to the hybrid key of its separate 24-word PQ seed: `EscrowConfig.from_pq_seed`. Its PQ seed is
    then REQUIRED: a born-native custodian whose PQ seed is missing is refused (`ValueError`), never quietly given
    an account-seed config, which would write a v1 home grant beside the post-quantum one (or be refused by
    `escrow.home_grant_yobj` on a leaf that already holds one);
  * ANY OTHER custodian keeps `EscrowConfig.from_signer` (its account words' X25519 key, a v1 home grant)
    [transition: an existing chain's home key moves only at PQ4, design PD7]. PQ words given without the marker
    (a bound operator identity holds PQ words for its ML-DSA key) are NOT the marker and are ignored here.

`custodian_escrow_from_env` reads the service wiring: the custodian's account words stay where they were
(`MNEM_OPERATOR_MNEMONIC`, read by the caller), and two new variables carry the PQ side:

  MNEM_OPERATOR_PQ_NATIVE_SINCE   the custodian's born-native marker (its `since` instant); absent = not born-native
  MNEM_OPERATOR_PQ_WORDS          the custodian's 24 PQ words (a Secret Manager secret, `<account>-pq-words`)
  MNEM_OPERATOR_PQ_WORDS_FILE     ... or a mounted file holding them (Cloud Run `--update-secrets=/path=…`)

Nothing here logs, prints or keeps the words; the config holds public halves only.
"""
from __future__ import annotations

import os
from typing import Any, Mapping, Optional

PQ_NATIVE_ENV = "MNEM_OPERATOR_PQ_NATIVE_SINCE"
PQ_WORDS_ENV = "MNEM_OPERATOR_PQ_WORDS"
PQ_WORDS_FILE_ENV = "MNEM_OPERATOR_PQ_WORDS_FILE"


def _marker_since(pq_native_since: Any) -> Optional[str]:
    """The marker's `since`, validated as the vault validates it (`operator_vault.pq_native_since`), or None when
    none is given. A value that is given but is not an ISO instant is REFUSED: a malformed marker must not read as
    'not born-native' and send a born-native custodian down the v1 path."""
    if pq_native_since is None or (isinstance(pq_native_since, str) and not pq_native_since.strip()):
        return None
    from mnem_core.operator_vault import pq_native_since as _since
    since = _since({"pq_native": {"since": pq_native_since}}) if isinstance(pq_native_since, str) else None
    if since is None:
        raise ValueError("the custodian's born-native marker is not an ISO-8601 instant; refusing to guess whether "
                         "its home grant is post-quantum")
    return since


def custodian_escrow_config(signer: Any, *, pq_seed: Any = None, pq_native_since: Optional[str] = None,
                            custodian: Optional[str] = None):
    """`EscrowConfig.from_pq_seed(signer, pq_seed)` for a born-native custodian (`pq_native_since` given), else
    `EscrowConfig.from_signer(signer)`. Raises `ValueError` for a born-native custodian without its PQ seed (or with
    one `from_pq_seed` refuses, such as the account's own seed), and whatever `from_signer` raises for a signer
    with no mini secret (the caller decides, as before)."""
    from content.escrow import EscrowConfig
    if _marker_since(pq_native_since) is None:
        return EscrowConfig.from_signer(signer, custodian=custodian)
    if pq_seed is None or (isinstance(pq_seed, str) and not pq_seed.strip()):
        raise ValueError("the custodian was born post-quantum native, so its home grant goes to its PQ seed, and no "
                         "PQ seed was given; refusing to fall back to its account words (a v1 home grant)")
    return EscrowConfig.from_pq_seed(signer, pq_seed, custodian=custodian)


def custodian_pq_from_env(env: Optional[Mapping[str, str]] = None) -> "tuple[Optional[str], Optional[str]]":
    """`(pq_words, pq_native_since)` from the service wiring (module note). The words come from the variable, else
    the file it names; both None when the custodian is not born-native and nothing is set."""
    env = os.environ if env is None else env
    since = (env.get(PQ_NATIVE_ENV) or "").strip() or None
    words = (env.get(PQ_WORDS_ENV) or "").strip() or None
    path = (env.get(PQ_WORDS_FILE_ENV) or "").strip()
    if words is None and path:
        with open(path, encoding="utf-8") as f:  # ship-closure: optional (a mounted secret the caller names)
            words = " ".join(f.read().split()) or None
    return words, since


def custodian_escrow_from_env(signer: Any, env: Optional[Mapping[str, str]] = None, *,
                              custodian: Optional[str] = None):
    """`custodian_escrow_config` with the PQ seed and the marker read from the service wiring (module note)."""
    words, since = custodian_pq_from_env(env)
    try:
        return custodian_escrow_config(signer, pq_seed=words, pq_native_since=since, custodian=custodian)
    finally:
        del words
