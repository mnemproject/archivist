"""The generalized `agent` schema — a BOOK-LOCAL yType for the operator's autonomous agents (run_as_loop,
loop_interval, skill — named or in-book). Recorded in the inventory book's agents/ area, validated against
the book-local resolver, read back on invocation so the operator can offer to (re)start the loops. Stays out
of the infra census, like conversations/."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.device import build_device  # noqa: E402
from content.schema import YObjValidationError  # noqa: E402
from content.taxonomy import load_taxonomy  # noqa: E402
from physical.agents import build_agent  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402


def _inv(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    inv = stack.inventory
    inv.define_agent_type(signer="op", committed_at="t")             # define the book-local type once
    return inv, chain


def test_file_and_list_an_agent_with_loop_config(tmp_path):
    inv, _ = _inv(tmp_path)
    agent = build_agent("chat-triage", "mnem-chat-triage", run_as_loop=True, loop_interval="15m",
                        signs_with="5Triage", reads_channels=[1, 7], status="active")
    _, path = inv.file_agent(agent, signer="op", committed_at="t")
    # uuid-SHARDED — asserted against the taxonomy helper the filer itself uses, so this expectation
    # and `physical.inventory._uuid_shard` cannot drift on the shard geometry
    assert path == load_taxonomy("inventoryBook").shard_path("agents", agent["uuid"], addr_keyed=False)
    got = inv.list_agents()
    assert len(got) == 1
    a = got[0]
    assert a["agent_role"] == "chat-triage" and a["skill"] == "mnem-chat-triage"
    assert a["run_as_loop"] is True and a["loop_interval"] == "15m"        # the loop config round-trips
    assert any(e["predicate"] == "identity:signsWith" and e["yobj"] == "5Triage" for e in a["graph"])


def test_agent_skill_can_live_in_the_book(tmp_path):
    # "the skill can also be in the mnembook itself" — skill_source points at an in-book /ytypes/skill/ bundle
    inv, _ = _inv(tmp_path)
    agent = build_agent("custom", "my-in-book-skill", run_as_loop=False,
                        skill_source={"ypath": "/skills/my-in-book-skill", "kuri": "blake3://deadbeef"})
    inv.file_agent(agent, signer="op", committed_at="t")
    a = inv.list_agents()[0]
    assert a["skill_source"]["ypath"] == "/skills/my-in-book-skill"
    assert any(e["predicate"] == "rel:dependsOn" for e in a["graph"])     # depends on the in-book skill bundle


def test_agent_missing_required_field_is_rejected(tmp_path):
    inv, _ = _inv(tmp_path)
    bad = build_agent("chat-triage", "mnem-chat-triage", run_as_loop=True)
    del bad["skill"]                                                       # drop a required field
    with pytest.raises(YObjValidationError):
        inv.file_agent(bad, signer="op", committed_at="t")


def test_agents_stay_out_of_the_infra_census_even_after_reload(tmp_path):
    inv, chain = _inv(tmp_path)
    inv.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")   # an infra record
    inv.file_agent(build_agent("chat-triage", "mnem-chat-triage", run_as_loop=True, loop_interval="15m"),
                   signer="op", committed_at="t")
    inv.anchor(signer="op", committed_at="t")
    root = inv.root_kuri

    # fresh reader (e.g. the operator on next invocation) cold-loads from the anchored root — same content
    # store + chain, a new stack instance (so walk() re-folds the tree through _reseed)
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    reloaded = build_stack(cfg, chain_client=chain, content_key=b"k" * 32).inventory
    reloaded.load(root)
    assert reloaded.assets_by_folder()["devices"] == ["dev-1"]            # infra survives
    assert "agents" not in reloaded.assets_by_folder()                    # agents NOT in the census
    assert ".ytypes" not in reloaded.assets_by_folder()                  # nor the book-local type defs
    assert [a["agent_role"] for a in reloaded.list_agents()] == ["chat-triage"]   # but still discoverable
