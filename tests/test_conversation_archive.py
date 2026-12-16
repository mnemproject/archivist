"""Conversation transcripts saved into the operator's OWN inventory book as SEALED CONTENT — a
/ytypes/document/ leaf under conversations/<YYYY-MM>/<DD>/<uuid>.md, exactly how media is stored (content
ingest, not the infra put_asset gate), then anchored. They replicate/fixity like any content, and they do
NOT pollute the infra census (conversations/ is content, not one of the 7 infra folders)."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.device import build_device  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

TRANSCRIPT = "# Conversation conv-abc\n\n- did the thing\n- decided X\n" * 200   # a chunky transcript


def _stack(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}
    return stack


def test_file_conversation_seals_anchors_and_round_trips(tmp_path):
    inv = _stack(tmp_path).inventory
    ck, path = inv.file_conversation("conv-abc", TRANSCRIPT, signer="op", committed_at="t", date="2026-06-30")
    assert path == "/conversations/2026-06/30/conv-abc.md"          # the folder convention
    assert ck.startswith("blake3://")
    assert inv.read_conversation(path) == TRANSCRIPT                # sealed → decrypts byte-identical


def test_optional_feedback_is_stored_as_parseable_frontmatter(tmp_path):
    import pytest
    inv = _stack(tmp_path).inventory
    # the operator rated the session 4/5 + left notes before saving (both optional)
    _, path = inv.file_conversation("conv-fb", "# the chat\nbody\n", signer="op", committed_at="t",
                                    date="2026-06-30", rating=4, notes="useful but slow\nfix the panel")
    saved = inv.read_conversation(path)
    assert saved.startswith("---\nrating: 4\nnotes: |\n  useful but slow\n  fix the panel\n---\n")
    assert saved.endswith("# the chat\nbody\n")                     # the transcript follows verbatim
    # no feedback → transcript stored verbatim (no frontmatter)
    _, p2 = inv.file_conversation("conv-plain", "just the chat\n", signer="op", committed_at="t",
                                  date="2026-06-30")
    assert inv.read_conversation(p2) == "just the chat\n"
    # out-of-range rating is rejected, not silently sealed
    with pytest.raises(ValueError):
        inv.file_conversation("conv-bad", "x", signer="op", committed_at="t", date="2026-06-30", rating=9)


def test_conversation_is_anchored_on_chain(tmp_path):
    stack = _stack(tmp_path)
    stack.inventory.file_conversation("c1", "hello", signer="op", committed_at="t", date="2026-06-30")
    assert stack.mnembook.channel_custodian_metadata(1) == stack.inventory.root_kuri   # root anchored


def test_conversations_do_not_pollute_the_infra_census(tmp_path):
    inv = _stack(tmp_path).inventory
    inv.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")     # an infra record
    inv.file_conversation("c1", "transcript", signer="op", committed_at="t", date="2026-06-30")
    by_folder = inv.assets_by_folder()
    assert by_folder["devices"] == ["dev-1"]                        # infra record present
    assert "conversations" not in by_folder                        # content folder NOT in the infra census


def test_two_conversations_same_day_coexist(tmp_path):
    inv = _stack(tmp_path).inventory
    _, p1 = inv.file_conversation("c1", "first", signer="op", committed_at="t", date="2026-06-30")
    _, p2 = inv.file_conversation("c2", "second", signer="op", committed_at="t", date="2026-06-30")
    assert inv.read_conversation(p1) == "first" and inv.read_conversation(p2) == "second"
    assert p1 != p2 and p1.startswith("/conversations/2026-06/30/")


def test_list_conversations_is_ordered_and_resumes_after_a_cursor(tmp_path):
    # The triage loop's primitive: list oldest→newest, then continue after the last uuid it processed.
    inv = _stack(tmp_path).inventory
    inv.file_conversation("c2", "x", signer="op", committed_at="t", date="2026-06-30")
    inv.file_conversation("c1", "x", signer="op", committed_at="t", date="2026-06-29")   # earlier DAY
    inv.file_conversation("c3", "x", signer="op", committed_at="t", date="2026-06-30")
    uuids = [e["uuid"] for e in inv.list_conversations()]
    assert uuids == ["c1", "c2", "c3"]                              # by day (29<30), then uuid within a day
    assert inv.list_conversations()[0]["date"] == "2026-06-29"      # date parsed back from the path
    # resume: everything filed AFTER the cursor uuid (what a triage agent tracks locally per book)
    assert [e["uuid"] for e in inv.list_conversations(after="c1")] == ["c2", "c3"]
    assert inv.list_conversations(after="c3") == []                 # caught up → nothing new


def test_list_conversations_shard_pruned_cursor_carries_date(tmp_path):
    # Mirror of the request cursor: carrying (after, after_date) prunes earlier date shards via a pure path
    # compare, so a resume is O(new transcripts) — a book with thousands of old conversations stays cheap.
    inv = _stack(tmp_path).inventory
    inv.file_conversation("c1", "x", signer="op", committed_at="t", date="2026-06-29")
    inv.file_conversation("c2", "x", signer="op", committed_at="t", date="2026-06-30")
    inv.file_conversation("c3", "x", signer="op", committed_at="t", date="2026-08-05")
    # after c1 (carrying its date): its shard + everything earlier is pruned; only later transcripts return
    assert [e["uuid"] for e in inv.list_conversations(after="c1", after_date="2026-06-29")] == ["c2", "c3"]
    assert [e["uuid"] for e in inv.list_conversations(after="c2", after_date="2026-06-30")] == ["c3"]
    assert inv.list_conversations(after="c3", after_date="2026-08-05") == []   # exhausted


def test_conversations_stay_out_of_census_even_after_reload(tmp_path):
    # In-session conversations aren't in the asset index; this holds the line ACROSS a reload, when walk()
    # would otherwise re-fold every transcript into _paths and pollute the infra census.
    stack = _stack(tmp_path)
    stack.inventory.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")
    stack.inventory.file_conversation("c1", "transcript", signer="op", committed_at="t", date="2026-06-30")
    stack.inventory.anchor(signer="op", committed_at="t")
    root = stack.inventory.root_kuri

    reloaded = _stack(tmp_path).inventory
    reloaded.load(root)                                             # chain-anchored cold reload → _reseed
    assert reloaded.assets_by_folder()["devices"] == ["dev-1"]      # infra survives the reload
    assert "conversations" not in reloaded.assets_by_folder()       # still NOT in the census
    assert [e["uuid"] for e in reloaded.list_conversations()] == ["c1"]   # but still discoverable
    assert reloaded.read_conversation("/conversations/2026-06/30/c1.md") == "transcript"
