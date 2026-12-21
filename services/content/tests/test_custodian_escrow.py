"""content.custodian_escrow: the custodian's escrow config is chosen by its BORN-NATIVE marker (build plan N2).

A born-native custodian gets `EscrowConfig.from_pq_seed` (its home grant v2 to its PQ seed) or a refusal, never an
account-seed config; any other custodian keeps `from_signer`, whatever PQ words it holds. Every key here is a random
throwaway; no real key is read.
"""
import pytest

sub = pytest.importorskip("substrateinterface")

from content.custodian_escrow import (PQ_NATIVE_ENV, PQ_WORDS_ENV, PQ_WORDS_FILE_ENV,  # noqa: E402
                                      custodian_escrow_config, custodian_escrow_from_env, custodian_pq_from_env)
from content.escrow import EscrowConfig, home_grant_yobj, recovery_keypair_from_pq_seed  # noqa: E402
from content.keygrants import scheme_for  # noqa: E402
from content.keywrap import WRAP_SCHEME_V2  # noqa: E402

WORDS = sub.Keypair.generate_mnemonic()
KP = sub.Keypair.create_from_mnemonic(WORDS, ss58_format=42)
PQ = sub.Keypair.generate_mnemonic(words=24)
SINCE = "2026-12-17T00:00:00Z"
BOOK = "b0000000-0000-4000-8000-000000000001"


def test_a_born_native_custodian_gets_the_pq_seed_config_and_a_v2_home_grant():
    cfg = custodian_escrow_config(KP, pq_seed=PQ, pq_native_since=SINCE)
    _priv, pq_x = recovery_keypair_from_pq_seed(PQ)
    assert cfg.recovery_public == pq_x and cfg.recovery_hybrid_public is not None
    leaf = cfg.home_grant_yobj(BOOK, bytes(32 * [7]))
    assert scheme_for(leaf, pq_x) == WRAP_SCHEME_V2


def test_any_other_custodian_keeps_the_account_seed_config_even_holding_pq_words():
    cfg = custodian_escrow_config(KP, pq_seed=PQ)                    # PQ words, no marker: not born-native
    assert cfg == EscrowConfig.from_signer(KP)
    assert cfg.recovery_hybrid_public is None


@pytest.mark.parametrize("seed", [None, "", "   "])
def test_a_born_native_custodian_without_its_pq_seed_is_refused_not_downgraded(seed):
    with pytest.raises(ValueError, match="born post-quantum native"):
        custodian_escrow_config(KP, pq_seed=seed, pq_native_since=SINCE)


def test_a_malformed_marker_is_refused_rather_than_read_as_not_born_native():
    with pytest.raises(ValueError, match="ISO-8601"):
        custodian_escrow_config(KP, pq_seed=PQ, pq_native_since="yesterday")


def test_the_account_seed_as_pq_seed_is_refused():
    s = KP.seed_hex
    own = bytes.fromhex(s.removeprefix("0x")) if isinstance(s, str) else bytes(s)
    with pytest.raises(ValueError):
        custodian_escrow_config(KP, pq_seed=own, pq_native_since=SINCE)


def test_the_env_wiring_reads_the_words_from_the_variable_or_the_file(tmp_path):
    f = tmp_path / "pq-words"
    f.write_text(PQ + "\n")
    assert custodian_pq_from_env({PQ_NATIVE_ENV: SINCE, PQ_WORDS_FILE_ENV: str(f)}) == (PQ, SINCE)
    assert custodian_pq_from_env({PQ_WORDS_ENV: PQ}) == (PQ, None)
    assert custodian_pq_from_env({}) == (None, None)
    cfg = custodian_escrow_from_env(KP, {PQ_NATIVE_ENV: SINCE, PQ_WORDS_ENV: PQ})
    assert cfg.recovery_hybrid_public is not None
    assert custodian_escrow_from_env(KP, {PQ_WORDS_ENV: PQ}) == EscrowConfig.from_signer(KP)
    with pytest.raises(ValueError):
        custodian_escrow_from_env(KP, {PQ_NATIVE_ENV: SINCE})


def test_the_account_seed_config_cannot_add_a_v1_grant_beside_the_pq_one():
    pq_leaf = custodian_escrow_config(KP, pq_seed=PQ, pq_native_since=SINCE).home_grant_yobj(BOOK, bytes(32 * [7]))
    old = EscrowConfig.from_signer(KP)
    with pytest.raises(Exception, match="post-quantum"):
        home_grant_yobj(BOOK, bytes(32 * [7]), old.recovery_public, pq_leaf)
