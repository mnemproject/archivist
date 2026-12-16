"""A custodian key shared by several processes, over the Metarium chain double: a pool refusal (1014) on the
first submit is re-signed with a FRESH, pool-aware nonce and the write lands exactly once
(services/mnembook/tests/test_pool_nonce.py pins the client mechanics; this pins it against the pallet double
the anchor suites use, so the ACL and the arikuri set see one write, not two)."""
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "services", "mnembook"))

import mnembook.client as mc  # noqa: E402
from mnembook.client import MnembookClient  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

KURI = "blake3://" + "cd" * 32


class Custodian:
    ss58_address = "5DFdNcJPfakeCustodianKey000000000000000000000000"


class SharedKeyMetarium(MetariumFake):
    """MetariumFake + an account nonce and a pool. `pending` holds nonces OTHER processes have in the ready
    pool; `steal_next` makes another process land the next nonce we sign before our submit reaches the pool."""

    def __init__(self):
        super().__init__()
        self.nonce, self.pending, self.steal_next, self.signed = 0, set(), 0, []

    def rpc_request(self, method, params):
        assert method == "system_accountNextIndex"
        n = self.nonce
        while n in self.pending:
            n += 1
        return {"result": n}

    def create_signed_extrinsic(self, call, keypair, nonce=None):
        ext = super().create_signed_extrinsic(call, keypair)
        ext["nonce"] = self.nonce if nonce is None else nonce
        self.signed.append(ext["nonce"])
        return ext

    def submit_extrinsic(self, ext, wait_for_inclusion=True):
        if self.steal_next:
            self.steal_next -= 1
            self.pending.add(ext["nonce"])
        if ext["nonce"] in self.pending:
            raise Exception({"code": 1014, "message": "Priority is too low: (2482 vs 1347)"})
        receipt = super().submit_extrinsic(ext, wait_for_inclusion)
        self.nonce = max(self.nonce, ext["nonce"]) + 1
        return receipt


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(mc, "_sleep", lambda _s: None)


def test_a_1014_once_lands_the_arikuri_once_with_a_fresh_nonce():
    chain = SharedKeyMetarium()
    client = MnembookClient(chain)
    cid = client.create_channel(Custodian.ss58_address, signer=Custodian())
    client.add_actant(cid, Custodian.ss58_address, signer=Custodian())
    chain.pending.add(2)               # the toolbox's tx at nonce 2 is still in the pool
    chain.steal_next = 1               # …and the hands take nonce 3 between our read and our submit
    receipt = client.add_arikuri(KURI, cid, signer=Custodian())
    assert receipt.is_success
    assert chain.signed[-2:] == [3, 4]                     # never 2 (pending), re-signed past the stolen 3
    assert chain.arikuris[cid] == {KURI}


def test_a_chain_double_without_rpc_is_unchanged():
    chain = MetariumFake()             # no rpc_request, no nonce kwarg: the client passes none
    client = MnembookClient(chain)
    cid = client.create_channel("cust", signer="cust")
    client.add_actant(cid, "cust", signer="cust")
    client.add_arikuri(KURI, cid, signer="cust")
    assert chain.arikuris[cid] == {KURI}
