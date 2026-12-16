"""A dedicated conversation book for an agent's OWN transcripts — the two-tier self-improvement loop:
the chat_triage_agent FILES its analysis sessions into its own book, and the chat_triage_administrator
(a granted listener) READS them to improve the triage skill. The book is a plain book (not an inventory),
the agent is its actant, and the conversation primitives (file/list/read) work over it."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402


def _stack(tmp_path, chain, **kw):
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    return build_stack(cfg, chain_client=chain, content_key=b"k" * 32, **kw)


def test_triage_agent_files_to_its_own_book_and_administrator_reads_it(tmp_path):
    chain = MetariumFake()
    stack = _stack(tmp_path, chain)
    stack.create_principal_book("op", signer="op")                  # the operator inventory takes channel 1
    # founder creates the triage agent's OWN conversation book; the triage agent is its actant (can write)
    cid, bk = stack.create_conversation_book("triage-1", signer="founder")
    assert "triage-1" in chain.actants[cid]                         # the agent can FILE its transcripts
    assert "triage-1" not in chain.inventory_channel                # NOT an inventory (no PrincipalChannelOf)
    # grant the administrator READ on it (the only access the user specified)
    stack.add_listener(cid, "admin-1", signer="founder")
    assert "admin-1" in chain.listeners[cid]
    assert "admin-1" not in chain.actants.get(cid, set())           # read-only — never writes

    # the triage agent files an analysis-session transcript into its own book
    book = stack.conversation_book(bk, cid)
    _, path = book.file_conversation("sess-9", "# triage session\nproposed PR #1\n",
                                     signer="triage-1", committed_at="t", date="2026-06-30")
    assert path == "/conversations/2026-06/30/sess-9.md"
    assert stack.mnembook.channel_custodian_metadata(cid) == book.root_kuri   # anchored on its own channel

    # the administrator, holding the deployment content key, reads the triage agent's transcript back
    admin_view = stack.conversation_book(bk, cid)                    # same deployment content key by default
    assert [e["uuid"] for e in admin_view.list_conversations()] == ["sess-9"]   # discoverable + resumable
    assert admin_view.read_conversation(path) == "# triage session\nproposed PR #1\n"


def test_conversation_book_is_isolated_from_the_operator_inventory(tmp_path):
    # the triage book is its OWN book/channel — filing into it never touches the operator inventory book
    chain = MetariumFake()
    stack = _stack(tmp_path, chain)
    stack.create_principal_book("op", signer="op")                  # channel 1 = the operator inventory
    cid, bk = stack.create_conversation_book("triage-1", signer="founder")
    assert cid != stack.inventory.channel_id                        # distinct channel
    assert bk != stack.inventory.book_uuid                          # distinct book
