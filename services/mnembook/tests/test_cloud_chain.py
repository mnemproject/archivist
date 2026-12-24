"""cloud_chain: reliable, idempotent, tx-hash-capturing chain writes for a cloud writer. Tested with a
fake exposing exactly the MnembookClient surface CloudChain uses, so the idempotence + ordering + hash
capture logic is exercised without a real chain."""
import pytest

from mnembook.client import ChainError
from mnembook.cloud_chain import CloudChain, TxResult


class FakeReceipt:
    def __init__(self, tx="0x" + "ab" * 32, block=7):
        self.is_success = True
        self.extrinsic_hash = tx
        self.block_number = block


class FakeBal:
    def __init__(self, free):
        self.value = {"data": {"free": free}}


class FakeClient:
    """Records calls; scriptable actant/listener sets, balances, and a 'scribe already' flag."""

    def __init__(self, *, actants=None, listeners=None, balances=None, scribe_already=False):
        self.calls = []
        self._actants = dict(actants or {})     # {cid: [addr]}
        self._listeners = dict(listeners or {})  # {cid: {addr}}
        self._balances = dict(balances or {})    # {addr: free}
        self._scribe_already = scribe_already
        self.last_receipt = None
        self._client = self  # _free_balance reads self._c._client.query

    # reads
    def channel_actants(self, cid):
        return list(self._actants.get(cid, []))

    def is_listener(self, cid, addr):
        return addr in self._listeners.get(cid, set())

    def query(self, module, fn, params):
        return FakeBal(self._balances.get(params[0], 0))

    # writes
    def force_add_scribe(self, node, *, signer):
        self.calls.append(("force_add_scribe", node, signer))
        if self._scribe_already:
            raise ChainError("NodeAlreadyExists: already a scribe")
        self.last_receipt = FakeReceipt("0xSCRIBE")
        return self.last_receipt

    def transfer(self, dest, value, *, signer):
        self.calls.append(("transfer", dest, value, signer))
        self.last_receipt = FakeReceipt("0xFUND")
        return self.last_receipt

    def create_channel(self, configurator, *, signer):
        self.calls.append(("create_channel", configurator, signer))
        self.last_receipt = FakeReceipt("0xCHAN")
        return 42

    def add_actant(self, cid, addr, *, signer):
        self.calls.append(("add_actant", cid, addr, signer))
        self._actants.setdefault(cid, []).append(addr)
        self.last_receipt = FakeReceipt("0xACT")
        return self.last_receipt

    def add_listener(self, cid, addr, *, signer):
        self.calls.append(("add_listener", cid, addr, signer))
        self._listeners.setdefault(cid, set()).add(addr)
        self.last_receipt = FakeReceipt("0xLIS")
        return self.last_receipt


def _names(x):
    fc = x.client if isinstance(x, CloudChain) else x
    return [c[0] for c in fc.calls]


def test_ensure_scribe_captures_hash():
    cc = CloudChain(FakeClient())
    r = cc.ensure_scribe("5Joiner", signer="sudo")
    assert r.tx_hash == "0xSCRIBE" and r.block == 7 and not r.skipped
    assert r.as_audit() == {"call": "force_add_node_to_scribe_set", "tx_hash": "0xSCRIBE",
                            "block": 7, "skipped": False}


def test_ensure_scribe_idempotent_skip():
    cc = CloudChain(FakeClient(scribe_already=True))
    r = cc.ensure_scribe("5Joiner", signer="sudo")
    assert r.skipped and r.tx_hash == ""   # already-a-scribe → no-op, not a failure


def test_ensure_scribe_real_error_raises():
    fc = FakeClient()
    fc.force_add_scribe = lambda node, *, signer: (_ for _ in ()).throw(ChainError("CallForbidden"))
    with pytest.raises(ChainError):
        CloudChain(fc).ensure_scribe("5X", signer="sudo")


def test_ensure_funded_skips_when_funded():
    cc = CloudChain(FakeClient(balances={"5J": 5_000}))
    r = cc.ensure_funded("5J", 1_000, signer="sudo")
    assert r.skipped and _names(cc) == []   # no transfer


def test_ensure_funded_transfers_shortfall():
    fc = FakeClient(balances={"5J": 200})
    r = CloudChain(fc).ensure_funded("5J", 1_000, signer="sudo")
    assert not r.skipped and r.tx_hash == "0xFUND"
    assert fc.calls == [("transfer", "5J", 800, "sudo")]   # exactly the shortfall


@pytest.mark.parametrize("answer", [ConnectionError("dropped"), None, {}, {"data": None}, {"data": {}}])
def test_ensure_funded_sends_nothing_when_the_balance_cannot_be_read(answer):
    fc = FakeClient()

    def query(module, fn, params):
        if isinstance(answer, Exception):
            raise answer
        return answer
    fc.query = query
    with pytest.raises(ChainError, match="could not read the balance of 5J"):
        CloudChain(fc).ensure_funded("5J", 1_000, signer="sudo")
    assert fc.calls == []


def test_ensure_actant_skips_when_seated():
    cc = CloudChain(FakeClient(actants={5: ["5J"]}))
    assert cc.ensure_actant(5, "5J", signer="cfg").skipped


def test_ensure_listener_adds_and_captures():
    fc = FakeClient()
    r = CloudChain(fc).ensure_listener(5, "5J", signer="cfg")
    assert r.tx_hash == "0xLIS" and fc.is_listener(5, "5J")


def test_seat_orders_whitelist_fund_before_grant():
    fc = FakeClient()
    results = CloudChain(fc).seat("5J", 5, tier="writer", funder="sudo", configurator="cfg",
                                  fund_plancks=1_000)
    # whitelist + fund (funder) BEFORE the configurator grants — the chain-enforced order
    assert _names(fc) == ["force_add_scribe", "transfer", "add_actant", "add_listener"]
    assert [r.call for r in results] == ["force_add_node_to_scribe_set", "transfer_keep_alive",
                                         "node_added_to_channel_actant_set",
                                         "node_added_to_channel_listener_set"]
    assert all(r.tx_hash for r in results)   # every step carries a hash to post with the book update


def test_seat_reader_tier_skips_actant():
    fc = FakeClient()
    CloudChain(fc).seat("5J", 5, tier="reader", funder="sudo", configurator="cfg", fund_plancks=1_000)
    assert "add_actant" not in _names(fc) and "add_listener" in _names(fc)


def test_seat_is_idempotent_on_redrive():
    # a re-drive over already-scribe + already-funded + already-seated state = all skips, no writes
    fc = FakeClient(actants={5: ["5J"]}, listeners={5: {"5J"}}, balances={"5J": 9_999},
                    scribe_already=True)
    results = CloudChain(fc).seat("5J", 5, tier="writer", funder="sudo", configurator="cfg",
                                  fund_plancks=1_000)
    assert all(r.skipped for r in results) and fc.calls == [("force_add_scribe", "5J", "sudo")]
