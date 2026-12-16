"""Phase 2b: find_principal — address → on-chain PrincipalChannelOf → the operator's principal yObj,
verified. Plus MnembookClient.principal_channel_of (read) + set_principal_channel (write) against the
MetariumFake. The inventory-book read is INJECTED (Phase 3's persisted book provides the real reader)."""
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from content.principal import _claim_msg, build_principal, find_principal, make_resolve_principal
from mnembook.client import ChainError, MnembookClient
from _metarium_fake import MetariumFake

PID = "principal-xyz"


def _verify(addr, msg, sig):
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
        return True
    except Exception:
        return False


def _key():
    sk = Ed25519PrivateKey.generate()
    return sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(), sk


def _principal(*keys):
    msg = _claim_msg(PID)
    return build_principal(PID, "person", {a: sk.sign(msg).hex() for a, sk in keys})


# --- find_principal resolution (pure; the inventory-book read is injected) ---

def test_resolves_address_to_verified_principal():
    a, b = _key(), _key()
    p = _principal(a, b)
    channels = {a[0]: 7, b[0]: 7}                       # both controlled addrs → one operator inventory (ch 7)
    books = {7: p}
    assert find_principal(a[0], principal_channel_of=channels.get,
                          read_principal=books.get, verify=_verify) is p
    # any controlled address resolves to the SAME principal
    assert find_principal(b[0], principal_channel_of=channels.get,
                          read_principal=books.get, verify=_verify) is p


def test_none_when_inventory_not_bootstrapped():
    a = _key()
    assert find_principal(a[0], principal_channel_of=lambda _a: None,
                          read_principal=lambda _c: None, verify=_verify) is None


def test_rejects_forged_binding():
    a = _key()
    victim, _ = _key()
    p = _principal(a)
    p["proof"].append({"signed_by": victim, "algo": "ed25519", "signature": "00" * 64})  # forged member
    assert find_principal(a[0], principal_channel_of=lambda _a: 7,
                          read_principal=lambda _c: p, verify=_verify) is None


def test_rejects_address_not_a_member():
    a, outsider = _key(), _key()
    p = _principal(a)                                   # controls a, NOT outsider
    assert find_principal(outsider[0], principal_channel_of=lambda _a: 7,
                          read_principal=lambda _c: p, verify=_verify) is None


# --- the on-chain read/write path (client + fake) ---

def test_principal_channel_of_set_and_resolve():
    chain = MetariumFake()
    client = MnembookClient(chain)
    chain.actants[1] = set()                            # channel 1 exists
    assert client.principal_channel_of("alice") is None        # unset → None
    client.set_principal_channel(channel_id=1, signer="alice")
    assert client.principal_channel_of("alice") == 1           # resolves
    assert client.principal_channel_of("bob") is None          # self-keyed: bob is untouched


def test_set_principal_channel_rejects_nonexistent_channel():
    client = MnembookClient(MetariumFake())
    with pytest.raises(ChainError):                            # the ChannelNotFound guard
        client.set_principal_channel(channel_id=999, signer="alice")


def test_find_principal_end_to_end_via_client():
    a = _key()
    p = _principal(a)
    chain = MetariumFake()
    client = MnembookClient(chain)
    chain.actants[5] = set()
    client.set_principal_channel(channel_id=5, signer=a[0])     # the address points its inventory at ch 5
    inventory = {5: p}                                          # ch 5's inventory book holds the principal
    assert find_principal(a[0], principal_channel_of=client.principal_channel_of,
                          read_principal=inventory.get, verify=_verify) is p


# --- the resolve_principal hook (build_stack wiring) ---

def test_make_resolve_principal_returns_co_controlled_addresses():
    a, b = _key(), _key()
    p = _principal(a, b)
    resolve = make_resolve_principal(principal_channel_of={a[0]: 7, b[0]: 7}.get,
                                     read_principal={7: p}.get, verify=_verify)
    assert set(resolve(a[0])) == {a[0], b[0]}                  # every key of the requester's principal
    assert resolve("5stranger") == []                         # unresolved / not bootstrapped -> empty


def test_build_stack_exposes_a_working_resolve_principal(tmp_path):
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32, verify=_verify)
    chain.actants[1] = {"op"}                                     # the inventory channel exists; op may write
    a, b = _key(), _key()
    p = _principal(a, b)
    stack.inventory.put_asset(p["principal_id"], p, signer="op")   # file the operator's principal
    chain.inventory_channel[a[0]] = 1                             # a's address resolves to the inventory channel
    assert set(stack.resolve_principal(a[0])) == {a[0], b[0]}     # multi-key resolution end-to-end


def test_build_stack_without_verify_has_no_resolve_principal(tmp_path):
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    cfg = default_config("local", storage_dir=str(tmp_path / "c2"), inventory_channel_id=1)
    stack = build_stack(cfg, chain_client=MetariumFake(), content_key=b"k" * 32)   # no verify wired
    assert stack.resolve_principal is None                       # backward-compatible: bare-address ACL
