"""`submit_prepared(..., split_errors=True)`: a sudo act's signer must tell "never sent" from "sent, receipt
unread", so a landed extrinsic is never read as refused. Without the flag the behaviour is unchanged."""
import pytest

from mnembook.client import ExtrinsicNotSent, ExtrinsicSentUnread, MnembookClient

pytest.importorskip("substrateinterface")
ALICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"      # a public dev address; nothing is signed here


class Receipt:
    def __init__(self, *, boom=None):
        self.boom = boom
        self.extrinsic_hash = "0xfeed"
        self.block_hash = "0xb10c"
        self.triggered_events = []

    @property
    def is_success(self):
        if self.boom:
            raise self.boom                         # substrate-interface reads the block's events here
        return True


class Sub:
    def __init__(self, *, compose_boom=None, submit_boom=None, receipt=None):
        self.compose_boom, self.submit_boom, self.receipt = compose_boom, submit_boom, receipt or Receipt()

    def compose_call(self, module, fn, params):
        if self.compose_boom:
            raise self.compose_boom
        return (module, fn, params)

    def create_signed_extrinsic(self, **kw):
        return kw

    def submit_extrinsic(self, ext, wait_for_inclusion=True):
        if self.submit_boom:
            raise self.submit_boom
        return self.receipt


def _go(sub, **kw):
    return MnembookClient(sub).submit_prepared("Balances", "transfer_keep_alive", {"dest": ALICE, "value": 1},
                                               ALICE, "0x" + "00" * 64, nonce=3, **kw)


def test_unchanged_without_the_flag():
    assert _go(Sub())["extrinsic_hash"] == "0xfeed"
    with pytest.raises(RuntimeError):
        _go(Sub(receipt=Receipt(boom=RuntimeError("Block not found"))))


def test_a_receipt_that_cannot_be_read_is_sent_unread():
    with pytest.raises(ExtrinsicSentUnread) as e:
        _go(Sub(receipt=Receipt(boom=RuntimeError("Block not found"))), split_errors=True)
    assert e.value.extrinsic_hash == "0xfeed"


def test_a_call_that_cannot_be_assembled_is_not_sent():
    with pytest.raises(ExtrinsicNotSent):
        _go(Sub(compose_boom=ValueError("no such call")), split_errors=True)


def test_the_nodes_own_submit_error_is_raised_as_it_is():
    err = RuntimeError({"code": 1010, "message": "Invalid Transaction"})
    with pytest.raises(RuntimeError) as e:
        _go(Sub(submit_boom=err), split_errors=True)
    assert e.value is err
