"""The shared signing queue (custodian_toolbox.signing): a tool waits on a job; whoever holds the key answers; the
signature is checked against the address and the bytes. arann's toolbox and mnem cloud's hand both use it."""
import threading

import pytest
from substrateinterface import Keypair

from custodian_toolbox import signing

KP = Keypair.create_from_uri("//Alice")


def _answer_once(q, sign):
    def run():
        job = q.take(wait=5)
        q.answer(job["id"], signature=sign(bytes.fromhex(job["data"][2:])))
    t = threading.Thread(target=run)
    t.start()
    return t


def test_a_signed_job_returns_the_checked_signature():
    q = signing.SigningQueue()
    q.take(wait=0)                                        # someone is polling
    t = _answer_once(q, lambda b: "0x" + KP.sign(b).hex())
    sig = signing.WalletSigner(q, address=KP.ss58_address, role="sudo").sign(b"seat them")
    t.join()
    assert signing.verify_raw(KP.ss58_address, b"seat them", sig)


def test_a_wrong_key_is_refused():
    q = signing.SigningQueue()
    q.take(wait=0)
    other = Keypair.create_from_uri("//Bob")
    t = _answer_once(q, lambda b: "0x" + other.sign(b).hex())
    with pytest.raises(signing.SigningError, match="over what was asked"):
        signing.WalletSigner(q, address=KP.ss58_address, role="sudo").sign(b"x")
    t.join()


def test_nobody_polling_says_where_to_go():
    q = signing.SigningQueue(nobody="run `arann sign home`")
    with pytest.raises(signing.SigningError, match="arann sign home"):
        signing.WalletSigner(q, address=KP.ss58_address, role="sudo").sign(b"x")
    with pytest.raises(signing.SigningError, match="arann sign <archive>"):
        signing.WalletSigner(signing.SigningQueue(), address=KP.ss58_address, role="sudo").sign(b"x")


def test_arann_re_exports_the_same_classes():
    arann_toolbox = pytest.importorskip("arann.toolbox")
    assert arann_toolbox.WalletSigner is signing.WalletSigner
    assert issubclass(arann_toolbox.SigningQueue, signing.SigningQueue)
