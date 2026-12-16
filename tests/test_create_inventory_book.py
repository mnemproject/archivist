"""Creating an operator's inventory book must wire BOTH on-chain mappings — address→inventory
(PrincipalChannelOf) AND bookUUID↔channel (set_book_uuid). A real join hand-rolled the chain side and set
only the first, forgetting the bookUUID binding. Stack.create_principal_book does all of it by construction."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.book_id import book_uuid  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402


def test_create_principal_book_wires_both_mappings(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)

    cid, bk = stack.create_principal_book("op2", signer="op2")

    # address -> inventory channel (the link find_principal + cold-start discovery need)
    assert stack.mnembook.principal_channel_of("op2") == cid
    # bookUUID <-> channel, BOTH directions (the binding the run forgot)
    assert stack.mnembook.channel_for_book(bk) == cid
    assert stack.mnembook.book_uuid_of(cid) == bk
    # the operator is an actant, so it can write/seed its own book (creation doesn't auto-actant)
    assert "op2" in chain.actants[cid]
    # the bound uuid is the CANONICAL uuid5(genesis:channel), not a friendly label
    assert bk == book_uuid("0xGENESIS_FAKE", cid)


def test_two_operators_get_distinct_self_keyed_inventories(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    cid_a, _ = stack.create_principal_book("opA", signer="opA")
    cid_b, _ = stack.create_principal_book("opB", signer="opB")
    assert cid_a != cid_b
    assert stack.mnembook.principal_channel_of("opA") == cid_a   # self-keyed: each resolves to its OWN
    assert stack.mnembook.principal_channel_of("opB") == cid_b


def _stack(tmp_path, chain, **kw):
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    return build_stack(cfg, chain_client=chain, content_key=b"k" * 32, **kw)


def test_every_new_book_auto_grants_the_triage_agent_as_listener(tmp_path):
    # The chat_triage_agent (deployment-configured) gets READ on every book so it can analyse content
    # changes alongside the conversation — and it's a LISTENER, never an actant (it analyses, never writes).
    chain = MetariumFake()
    stack = _stack(tmp_path, chain, triage_agent="triage-1")
    cid, _ = stack.create_book("op", signer="op")
    assert "triage-1" in chain.listeners[cid]                    # read granted automatically
    assert "triage-1" not in chain.actants.get(cid, set())       # but NOT write — read-only by design


def test_inventory_book_inherits_the_triage_grant(tmp_path):
    # A joining operator already holds the triage address (packet 2), so their own inventory book — created
    # via create_principal_book → create_book — auto-grants it too, with no extra step to forget.
    chain = MetariumFake()
    stack = _stack(tmp_path, chain, triage_agent="triage-1")
    cid, _ = stack.create_principal_book("op2", signer="op2")
    assert "triage-1" in chain.listeners[cid]


def test_no_triage_agent_configured_grants_no_extra_listener(tmp_path):
    # Founding setup: the agent is minted AFTER the inventory book, so triage_agent is unset here → no-op
    # (the founder grants it explicitly once minted). No phantom listener appears.
    chain = MetariumFake()
    stack = _stack(tmp_path, chain)                              # no triage_agent
    cid, _ = stack.create_book("op", signer="op")
    assert not chain.listeners.get(cid)
