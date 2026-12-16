"""The granter finds the custodian's books in its own book-registration ledger, confirmed on the chain. An arann
archive sets no registry file, so before this every grant_read/grant_write routed to a person, under a policy or
not."""
from types import SimpleNamespace

from autoapprover.live import StackBookGranter

ME, OTHER = "5Custodian", "5SomeoneElse"


class Ledger:
    def __init__(self, regs, fail=False):
        self.regs, self.fail, self.reads = regs, fail, 0

    def list_book_registrations(self):
        self.reads += 1
        if self.fail:
            raise RuntimeError("cannot open the ledger")
        return list(self.regs)


def granter(regs, configurators, fail=False):
    stack = SimpleNamespace(mnembook=SimpleNamespace(channel_configurator=lambda ch: configurators.get(ch)))
    return StackBookGranter(stack, signer=None, configurator_addr=ME, custody_inventory=Ledger(regs, fail))


REG = {"book_uuid": "b1", "channel_id": 12, "status": "active"}


def test_a_registered_book_the_custodian_configures_is_its_own():
    g = granter([REG], {12: ME})
    assert g.configured_by_service("b1") and g._channel_for("b1") == 12


def test_a_registration_alone_is_not_enough_the_chain_decides():
    g = granter([REG], {12: OTHER})
    assert not g.configured_by_service("b1")


def test_a_retired_registration_or_an_unknown_book_is_not():
    assert not granter([{**REG, "status": "retired"}], {12: ME}).configured_by_service("b1")
    assert not granter([REG], {12: ME}).configured_by_service("b2")


def test_an_unreadable_ledger_grants_nothing():
    assert not granter([REG], {12: ME}, fail=True).configured_by_service("b1")


def test_the_ledger_is_read_once_a_minute_not_per_request():
    g = granter([REG], {12: ME})
    for _ in range(5):
        g.configured_by_service("b1")
    assert g._custody_inventory.reads == 1
