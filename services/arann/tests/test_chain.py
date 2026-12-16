"""A2: keys from the phrase, the chain spec made the person's own, the keystore, the genesis invariant."""
import hashlib
import json
import os
import stat
import subprocess

import pytest

from arann import chain, keys
from arann.chain import ChainError, Info, Paths, patch_spec

DEV = "bottom drive obey lake curtain smoke basket hold race lonely fit walk"   # Substrate's public dev phrase


# ---- keys: pinned to what the Metarium node's own `key inspect` prints for the dev phrase ---------------

def test_ed25519_hard_derivation_matches_substrate():
    """sp-core's own vector: the dev phrase //Alice in ed25519 is Alice's well-known GRANDPA key."""
    pub = keys.ed25519_public(keys.ed25519_hard(keys.mini_secret(DEV), "Alice"))
    assert pub.hex() == "88dc3417d5058ec4b4503e0c12ea1a0a89be200fe98922423d4334014fa6b0ee"


def test_derived_keys_match_the_node():
    k = keys.derive(DEV)
    # `key inspect "<dev>//sudo"`
    assert k.sudo_address == "5Fo3CE1RwWNSvB56HECvhbwbB9BsUFaSN24X22P34SAgzGYd"
    # `key inspect --scheme ed25519 "<dev>//grandpa"`
    assert k.grandpa_public == "0x2eb4487369144c11dcdfe157b4379d1bf4d64059f8c9ca73ab20171dbde6ff13"
    # `key inspect --scheme sr25519 0x<Ed25519HDKD(mini, "aura")>`
    assert k.validator_address == "5En73yD4RJSi4jSmVcpMZA1bBMEyLwcwwKz7m54siy91asJz"


@pytest.mark.parametrize("junction,encoded", [
    ("validator", bytes([9 << 2]) + b"validator"),
    ("42", (42).to_bytes(8, "little")),
    ("+5", (5).to_bytes(8, "little")),
    ("١٢", bytes([len("١٢".encode()) << 2]) + "١٢".encode()),          # non-ASCII digits are a string
    (str(2**64), bytes([20 << 2]) + str(2**64).encode()),              # beyond u64 falls back to a string
])
def test_junction_chain_codes(junction, encoded):
    assert keys.junction_chain_code(junction) == encoded.ljust(32, b"\0")


def test_long_junction_is_blake2b_of_its_scale_encoding():
    j = "x" * 40
    assert keys.junction_chain_code(j) == hashlib.blake2b(bytes([40 << 2]) + j.encode(), digest_size=32).digest()


def test_an_invalid_phrase_is_refused():
    with pytest.raises(ValueError, match="not a valid recovery phrase"):
        keys.derive("these are not twelve real recovery words at all ok")


def test_dev_accounts_cover_the_presets():
    dev = keys.dev_accounts()
    for addr in ("5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY",      # Alice
                 "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty",      # Bob
                 "5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y",      # Charlie
                 "5FA9nQDVg267DEd8m1ZypXLBnvN7SFxYwV7ndqSYGiN9TTpu"):     # Alice ed25519
        assert addr in dev
    assert len(dev) == 18


# ---- the spec --------------------------------------------------------------------------------------

ALICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"


def _dev_template():
    """The shape `build-spec --chain dev` prints (genesis preset patch), with the dev accounts in it."""
    return {
        "name": "Development", "id": "dev", "chainType": "Development", "bootNodes": [],
        "telemetryEndpoints": None, "protocolId": None, "properties": {"tokenSymbol": "MAI"},
        "codeSubstitutes": {},
        "genesis": {"runtimeGenesis": {"code": "0x00", "patch": {
            "balances": {"balances": [[ALICE, 100]]},
            "validatorSet": {"initialValidators": [ALICE]},
            "session": {"keys": [[ALICE, ALICE, {"aura": ALICE,
                                                 "grandpa": "5FA9nQDVg267DEd8m1ZypXLBnvN7SFxYwV7ndqSYGiN9TTpu"}]]},
            "sudo": {"key": ALICE},
        }}},
    }


@pytest.fixture(scope="module")
def k():
    return keys.derive(DEV)


@pytest.fixture(scope="module")
def dev():
    return keys.dev_accounts()


def test_patch_spec_replaces_every_dev_account_with_the_persons_keys(k, dev):
    spec = patch_spec(_dev_template(), deployment="home", keys=k, dev=dev)
    patch = spec["genesis"]["runtimeGenesis"]["patch"]
    assert spec["id"] == "arann_home" and spec["chainType"] == "Live" and spec["bootNodes"] == []
    assert patch["sudo"] == {"key": k.sudo_address}
    assert patch["balances"] == {"balances": [[k.sudo_address, 100 * 10**12]]}
    assert patch["validatorSet"] == {"initialValidators": [k.validator_address]}
    assert patch["session"]["keys"] == [[k.validator_address, k.validator_address,
                                         {"aura": k.validator_address, "grandpa": k.grandpa_address}]]
    assert spec["properties"] == {"tokenSymbol": "MAI"}           # everything else kept as the node made it


def test_patch_spec_refuses_a_missing_section(k, dev):
    t = _dev_template()
    del t["genesis"]["runtimeGenesis"]["patch"]["sudo"]
    with pytest.raises(ChainError, match="sudo"):
        patch_spec(t, deployment="home", keys=k, dev=dev)


def test_patch_spec_refuses_a_section_it_does_not_replace(k, dev):
    t = _dev_template()
    t["genesis"]["runtimeGenesis"]["patch"]["aura"] = {"authorities": []}
    with pytest.raises(ChainError, match="does not replace: aura"):
        patch_spec(t, deployment="home", keys=k, dev=dev)


def test_patch_spec_refuses_a_leftover_dev_account(k, dev):
    t = _dev_template()
    t["properties"]["owner"] = "5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y"   # Charlie, outside the patch
    with pytest.raises(ChainError, match="dev account survived"):
        patch_spec(t, deployment="home", keys=k, dev=dev)


# ---- init ------------------------------------------------------------------------------------------

def _fake_node(template, *, fail=None):
    def run(argv, **kw):
        if fail and fail in argv:
            return subprocess.CompletedProcess(argv, 1, "", f"{fail} broke")
        if "generate-node-key" in argv:
            base = argv[argv.index("--base-path") + 1]
            key = os.path.join(base, "chains", "arann_home", "network", "secret_ed25519")
            os.makedirs(os.path.dirname(key), exist_ok=True)
            open(key, "w").write("k")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "--raw" in argv:
            plain = json.loads(open(argv[argv.index("--chain") + 1]).read())
            return subprocess.CompletedProcess(argv, 0, json.dumps({"raw-of": plain["id"]}), "")
        return subprocess.CompletedProcess(argv, 0, json.dumps(template), "")
    return run


def _init(tmp_path, k, dev, **kw):
    return chain.init(node=tmp_path / "node", root=tmp_path / "chain", deployment="home",
                      seeds=keys.validator_seeds(DEV), keys=k, dev=dev,
                      run=kw.get("run") or _fake_node(_dev_template()))


def test_the_keystore_holds_only_the_two_seeds_never_the_phrase(tmp_path, k, dev):
    p = _init(tmp_path, k, dev)
    ks = p.keystore("arann_home")
    files = {f.name: json.loads(f.read_text()) for f in ks.iterdir()}
    seeds = keys.validator_seeds(DEV)
    assert files == {b"aura".hex() + k.aura_public[2:]: "0x" + seeds.aura.hex(),
                     b"gran".hex() + k.grandpa_public[2:]: "0x" + seeds.grandpa.hex()}
    words = set(DEV.split())
    root_secret = keys.mini_secret(DEV).hex()
    for f in (tmp_path / "chain").rglob("*"):
        if f.is_file():
            text = f.read_text(errors="replace")
            assert not any(w in text.split() or f" {w} " in text for w in words), f"phrase word in {f}"
            assert root_secret not in text, f"root secret in {f}"
    for f in ks.iterdir():
        assert stat.S_IMODE(f.stat().st_mode) == 0o600


def test_init_writes_specs_node_key_and_public_record_and_never_overwrites(tmp_path, k, dev):
    p = _init(tmp_path, k, dev)
    assert json.loads(p.raw.read_text()) == {"raw-of": "arann_home"}
    assert stat.S_IMODE((tmp_path / "chain").stat().st_mode) == 0o700
    assert stat.S_IMODE(p.node_key("arann_home").stat().st_mode) == 0o600
    public = json.loads(p.public.read_text())
    assert public == {"name": "home", "sudo": k.sudo_address, "validator": k.validator_address,
                      "aura": k.aura_public, "grandpa": k.grandpa_public}
    with pytest.raises(ChainError, match="never regenerates"):
        _init(tmp_path, k, dev)


@pytest.mark.parametrize("step", ["--raw", "generate-node-key"])
def test_a_failed_init_leaves_nothing_behind_and_can_be_retried(tmp_path, k, dev, step):
    with pytest.raises(ChainError, match="broke"):
        _init(tmp_path, k, dev, run=_fake_node(_dev_template(), fail=step))
    assert not (tmp_path / "chain").exists()
    assert [x.name for x in tmp_path.iterdir()] == []                  # no staging folder left either
    _init(tmp_path, k, dev)                                            # the retry works


def test_a_build_spec_that_cannot_run_is_a_chain_error(tmp_path, k, dev):
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 180)
    with pytest.raises(ChainError, match="could not run"):
        _init(tmp_path, k, dev, run=run)
    assert list(tmp_path.iterdir()) == []


# ---- genesis ---------------------------------------------------------------------------------------

def _info(**kw):
    base = dict(name="home", genesis="0xabc", best=5, finalized=3, sudo=None, peers=0)
    base.update(kw)
    return Info(**base)


def test_genesis_is_recorded_only_for_our_chain_then_checked(tmp_path, k, dev):
    p = _init(tmp_path, k, dev)
    assert chain.record_genesis(p, _info(sudo="5Someone")) == "not-ours"       # a stranger on the port
    assert chain.record_genesis(p, _info(name="other", sudo=k.sudo_address)) == "not-ours"
    assert chain.recorded_genesis(p) is None
    assert chain.record_genesis(p, _info(sudo=k.sudo_address)) == "recorded"
    assert chain.record_genesis(p, _info(sudo=k.sudo_address)) == "same"
    assert chain.record_genesis(p, _info(sudo=k.sudo_address, genesis="0xdef")) == "differs"
    assert chain.recorded_genesis(p) == "0xabc"


def test_sudo_storage_key_is_twox128_of_pallet_and_item():
    assert chain._storage_key("Sudo", "Key") == ("0x5c0d1176a568c1f92944340dbfed9e9c"
                                                 "530ebca703c85910e7164cb7d1c9e47b")
