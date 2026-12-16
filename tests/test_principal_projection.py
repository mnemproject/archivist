"""Phase 2c: principal-registry demoted to a PROJECTION over the inventory book's principal yObjs.
The App-layer key-role / consent model is now DERIVED from the canonical co-signed `principal` yObjs
(each address co-signs the principal_id), not from a separate in-memory registration. Forged proof
items are dropped by the co-signature check."""
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from content.principal import _claim_msg, build_principal
from principal_registry.registry import KeyRole, PrincipalRegistry


def _verify(addr, msg, sig):
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
        return True
    except Exception:
        return False


def _verify_cosig(pid, addr, sig):
    return _verify(addr, _claim_msg(pid), sig)


def _key():
    sk = Ed25519PrivateKey.generate()
    return sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(), sk


def _principal(pid, *keyed, enc_key="aa" * 32):
    """keyed = (addr, sk, key_class) tuples — each co-signs the principal_id."""
    msg = _claim_msg(pid)
    sigs = {addr: (sk.sign(msg).hex(), kc) for addr, sk, kc in keyed}
    return build_principal(pid, "person", sigs, enc_key=enc_key)


def test_projection_derives_roles_and_enc_key_from_principal_yobjs():
    ctl_addr, ctl_sk = _key()
    op_addr, op_sk = _key()
    p = _principal("Palice", (ctl_addr, ctl_sk, "control"), (op_addr, op_sk, "operational"))
    reg = PrincipalRegistry.project_from_principals([p], verify_cosignature=_verify_cosig)
    assert reg.principal_of(ctl_addr) == "Palice" and reg.principal_of(op_addr) == "Palice"
    assert reg.role_of(ctl_addr) is KeyRole.CONTROL and reg.role_of(op_addr) is KeyRole.OPERATIONAL
    assert reg.is_control_key(ctl_addr) and not reg.is_control_key(op_addr)
    assert reg.control_keys("Palice") == [ctl_addr]
    assert reg.encryption_key("Palice") == bytes.fromhex("aa" * 32)
    # §6 consent binding: a CONTROL key authorizes a grant for its own principal's operational key
    assert reg.authorizes_grant(ctl_addr, op_addr)
    assert not reg.authorizes_grant(op_addr, ctl_addr)        # operational keys can't authorize


def test_projection_excludes_forged_proof_items():
    a_addr, a_sk = _key()
    victim_addr, _ = _key()
    p = _principal("Pbob", (a_addr, a_sk, "control"))
    p["proof"].append({"signed_by": victim_addr, "algo": "ed25519", "signature": "00" * 64,
                       "key_class": "operational"})           # forged — no real signature
    reg = PrincipalRegistry.project_from_principals([p], verify_cosignature=_verify_cosig)
    assert reg.principal_of(a_addr) == "Pbob"
    assert reg.principal_of(victim_addr) is None              # the forged key is not projected


def test_projection_over_multiple_principals_keeps_consent_per_principal():
    a_addr, a_sk = _key()
    b_addr, b_sk = _key()
    reg = PrincipalRegistry.project_from_principals(
        [_principal("Pa", (a_addr, a_sk, "control")), _principal("Pb", (b_addr, b_sk, "control"))],
        verify_cosignature=_verify_cosig)
    assert reg.principal_of(a_addr) == "Pa" and reg.principal_of(b_addr) == "Pb"
    assert not reg.authorizes_grant(a_addr, b_addr)           # cross-principal consent is denied
