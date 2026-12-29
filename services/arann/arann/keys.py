"""Keys derived from the person's phrase.

One BIP-39 phrase is the root (24 words for an archive begun now; older archives have 12); the phrase alone restores every key. What goes ON DISK is never
the phrase and never the root secret — only one-way-derived 32-byte seeds that reveal nothing above them:

    //sudo      sr25519   chain sudo, Substrate's own path (`key inspect "<words>//sudo"`).
                          In genesis as an address; never written to disk by arann.
    aura seed   sr25519   = Ed25519HDKD(root mini-secret, "aura"), used as an sr25519 mini-secret.
                          Aura block authoring; its address is the validator account.
    //grandpa   ed25519   Substrate's own ed25519 hard path (`key inspect --scheme ed25519 "<words>//grandpa"`).
                          GRANDPA finality.

THE CHAIN'S AUTHORITY is one of two shapes, chosen when the chain is made and recorded in its public record
(`authority`; a record without it is `split`):

    split    sudo is `//sudo` above, the person's own, never in a service. Every local archive, and every archive
             made before 27 December 2026.
    single   sudo IS the custodian (its child phrase, `arann.found.child_phrase`), the shape a hosted tenant has:
             the cloud toolbox signs both. Only for a chain that runs on GCP. The root words still go nowhere.

The node's keystore holds exactly the aura seed and the grandpa seed, each as `"0x<64 hex>"` (sc-keystore
re-derives the key with `Pair::from_string`). A copied keystore therefore exposes the validator and
nothing else: from a hard-derived child, neither the root nor a sibling (//sudo) can be computed.

Why the aura key is not `//validator` in sr25519: Substrate's sr25519 hard derivation (schnorrkel, a
merlin transcript) yields a 64-byte secret the node's keystore will not take as a seed, and writing the
SURI `<words>//validator` would put the phrase on disk. The ed25519 hard step is a one-way KDF that is
easy to state and check, so it makes the aura seed.

substrate-interface derives sr25519 paths but not ed25519 ones, so Ed25519HDKD is implemented here and
pinned to sp-core's own vector (dev phrase //Alice) in the tests. The phrase is never placed in argv, a
log, or an environment variable.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Optional

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


SPLIT, SINGLE = "split", "single"


def _compact_len(n: int) -> bytes:
    if n < 1 << 6:
        return bytes([n << 2])
    if n < 1 << 14:
        return ((n << 2) | 1).to_bytes(2, "little")
    if n < 1 << 30:
        return ((n << 2) | 2).to_bytes(4, "little")
    raise ValueError("junction too long")


def _scale_str(s: bytes) -> bytes:
    return _compact_len(len(s)) + s


def junction_chain_code(junction: str) -> bytes:
    """sp-core DeriveJunction: a junction that parses as a u64 (ASCII digits, optional '+') encodes as u64
    LE, anything else as a SCALE string; zero-padded to 32 bytes, or blake2b-256 hashed when longer."""
    enc = None
    if re.fullmatch(r"\+?[0-9]+", junction):
        n = int(junction)
        if n < 1 << 64:
            enc = n.to_bytes(8, "little")
    if enc is None:
        enc = _scale_str(junction.encode())
    if len(enc) > 32:
        return hashlib.blake2b(enc, digest_size=32).digest()
    return enc.ljust(32, b"\0")


def mini_secret(phrase: str, password: str = "") -> bytes:
    """substrate-bip39: PBKDF2-HMAC-SHA512 over the phrase's ENTROPY (not its text), salt "mnemonic"+password."""
    from bip39 import bip39_to_mini_secret
    return bytes(bip39_to_mini_secret(phrase, password))


def ed25519_hard(seed: bytes, junction: str) -> bytes:
    data = _scale_str(b"Ed25519HDKD") + seed + junction_chain_code(junction)
    return hashlib.blake2b(data, digest_size=32).digest()


def ed25519_public(seed: bytes) -> bytes:
    return Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _normal(phrase: str) -> str:
    from substrateinterface import Keypair
    phrase = " ".join(phrase.split())
    if not Keypair.validate_mnemonic(phrase):
        raise ValueError("that is not a valid recovery phrase")
    return phrase


@dataclass(frozen=True)
class ChainKeys:
    sudo_address: str          # ss58 (prefix 42) of //sudo
    validator_address: str     # ss58 of the aura key (the validator's account)
    aura_public: str           # 0x-hex sr25519
    grandpa_public: str        # 0x-hex ed25519
    grandpa_address: str       # ss58 of the grandpa key
    authority: str = SPLIT     # who sudo is: the person's own //sudo, or the custodian (`single`)
    runtime_address: Optional[str] = None      # `single` only: the key the archive's cloud services and watcher sign with


@dataclass(frozen=True)
class ValidatorSeeds:
    aura: bytes                # 32 bytes, an sr25519 mini-secret
    grandpa: bytes             # 32 bytes, an ed25519 seed


def node_junctions(node: int = 1) -> tuple[str, str]:
    """The hard junctions of validator node `node`'s Aura and GRANDPA seeds. Node 1 (the chain's first
    validator, made by `arann chain init`) keeps `aura` / `grandpa`; a validator added later on another
    machine (A8, docs/arann-move-build-plan.md §2) is node n >= 2, with `aura-n` / `grandpa-n`. So no two
    nodes ever author with one key, and every validator's keys come back from the recovery words alone."""
    if not isinstance(node, int) or isinstance(node, bool) or not 1 <= node <= 999:
        raise ValueError("a validator node number is 1 to 999")
    return ("aura", "grandpa") if node == 1 else (f"aura-{node}", f"grandpa-{node}")


def validator_seeds(phrase: str, node: int = 1) -> ValidatorSeeds:
    aura, grandpa = node_junctions(node)
    mini = mini_secret(_normal(phrase))
    return ValidatorSeeds(aura=ed25519_hard(mini, aura), grandpa=ed25519_hard(mini, grandpa))


def sudo_keypair(phrase: str, address: str):
    """The keypair of the chain's sudo `address`, from the root words: `//sudo`, or the custodian's own child phrase on a
    one-key chain. None when neither is that address. The chain says who sudo is; nothing is guessed from a record."""
    from substrateinterface import Keypair

    from .found import child_phrase
    words = _normal(phrase)
    for make in (lambda: Keypair.create_from_uri(words + "//sudo", ss58_format=42),
                 lambda: Keypair.create_from_mnemonic(child_phrase(words, "custodian"), ss58_format=42)):
        kp = make()
        if address and kp.ss58_address == address:
            return kp
    return None


#: the role of the one key of a one-key archive, in `cli._signers_from_words`
BOTH = "sudo and custodian"


def authority_of(record: Optional[dict]) -> str:
    """The authority a chain's public record or a founding record names; `split` when it names none. A value that is
    neither is refused, never guessed: guessing would check the words against the wrong key."""
    got = (record or {}).get("authority", SPLIT)
    if got not in (SPLIT, SINGLE):
        raise ValueError(f"this archive's record names an authority arann does not know: {got!r}")
    return got


def derive(phrase: str, node: int = 1, *, authority: str = SPLIT) -> ChainKeys:
    """The chain's keys from the phrase: its sudo (`//sudo`, or the custodian for a `single` chain), and validator
    node `node`'s Aura and GRANDPA keys."""
    from substrateinterface import Keypair, KeypairType
    from substrateinterface.utils.ss58 import ss58_encode

    phrase = _normal(phrase)
    seeds, runtime = validator_seeds(phrase, node), None
    if authority == SINGLE:
        from .found import child_phrase         # (found imports this module)
        sudo = Keypair.create_from_mnemonic(child_phrase(phrase, "custodian"), ss58_format=42)
        runtime = Keypair.create_from_mnemonic(child_phrase(phrase, "session-runtime"), ss58_format=42).ss58_address
    elif authority == SPLIT:
        sudo = Keypair.create_from_uri(phrase + "//sudo", ss58_format=42)
    else:
        raise ValueError(f"unknown chain authority {authority!r}")
    aura = Keypair.create_from_seed(seeds.aura.hex(), crypto_type=KeypairType.SR25519, ss58_format=42)
    gran = ed25519_public(seeds.grandpa)
    return ChainKeys(sudo_address=sudo.ss58_address, validator_address=aura.ss58_address,
                     aura_public="0x" + aura.public_key.hex(), grandpa_public="0x" + gran.hex(),
                     grandpa_address=ss58_encode(gran, ss58_format=42), authority=authority, runtime_address=runtime)


def keystore_entries(seeds: ValidatorSeeds, keys: ChainKeys) -> dict[str, str]:
    """{filename: content} for the node's LocalKeystore: the file name is hex(key type) + hex(public key);
    the content is the JSON-quoted SURI the node re-derives the key from — here a bare 32-byte seed."""
    return {
        b"aura".hex() + keys.aura_public[2:]: json.dumps("0x" + seeds.aura.hex()),
        b"gran".hex() + keys.grandpa_public[2:]: json.dumps("0x" + seeds.grandpa.hex()),
    }


def dev_accounts() -> set[str]:
    """The well-known dev keys (from Substrate's PUBLIC dev phrase) that must never survive into a person's
    chain spec: //Alice..//Ferdie and their //stash variants, sr25519 and ed25519."""
    from substrateinterface import Keypair
    from substrateinterface.utils.ss58 import ss58_encode
    dev = "bottom drive obey lake curtain smoke basket hold race lonely fit walk"
    mini = mini_secret(dev)
    out = set()
    for name in ("Alice", "Bob", "Charlie", "Dave", "Eve", "Ferdie"):
        for path in (f"//{name}", f"//{name}//stash"):
            out.add(Keypair.create_from_uri(dev + path, ss58_format=42).ss58_address)
        out.add(ss58_encode(ed25519_public(ed25519_hard(mini, name)), ss58_format=42))
    return out
