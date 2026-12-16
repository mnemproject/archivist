"""Eval-4 (commit chain): two actants make 5 commits on top of each other on one mnembook, then a NEW
actant reads the channel's `root_kuri` + commit head from-chain and follows the commit chain
(`previous_commit_kuri`) all the way back to the FIRST commit — proving the commits stack, chain one
after the other, and are each based off the previous `root_kuri`.

Offline + deterministic (the faithful `MetariumFake`); `ops/live-eval4-commit-chain.py` demonstrates the
same on the real mnemchain.
"""
from _metarium_fake import MetariumFake

from bootstrap.plan import default_config
from bootstrap.stack import build_stack
from content.commit import walk_commit_chain
from content.crypto import generate_key
from content.navigate import walk_leaves

KEY = generate_key()


def test_five_stacked_commits_then_a_reader_follows_the_chain(tmp_path):
    chain = MetariumFake()
    store_dir, db = str(tmp_path / "store"), str(tmp_path / "i.db")

    def site():  # writers + reader all share the SAME chain + store + index
        cfg = default_config("local", storage_dir=store_dir, index_db_path=db, inventory_channel_id=1)
        return build_stack(cfg, chain_client=chain, content_key=KEY)

    a, b = site(), site()
    cid = a.mnembook.create_channel("A", signer="A")
    a.add_actant(cid, "A", signer="A")
    a.add_actant(cid, "B", signer="A")

    # 5 commits, the two actants ALTERNATING, each built on top of the previous root
    writers = [("A", a), ("B", b), ("A", a), ("B", b), ("A", a)]
    roots, commits = [], []
    for i, (who, stack) in enumerate(writers):
        _, root, ck = stack.commit("BK", f"f{i}.txt", f"content {i}".encode(), cid,
                                   key=KEY, signer=who, committed_at=f"t{i}")
        roots.append(root)
        commits.append(ck)
    assert len(set(roots)) == 5 and len(set(commits)) == 5   # five distinct, stacked commits

    # --- a NEW actant (a reader): read root_kuri + commit head from-chain, then follow the chain back ---
    reader = site()
    root_kuri = reader.mnembook.channel_custodian_metadata(cid)
    head = reader.mnembook.channel_commit_head(cid)
    assert root_kuri == roots[-1] and head == commits[-1]    # current state == the 5th commit

    walked = list(walk_commit_chain(reader.book_store("BK"), head))     # [(kuri, commit), ...] newest -> oldest
    assert [k for k, _ in walked] == list(reversed(commits))  # reconstructs EXACTLY the 5, in reverse

    # the chain links back to the FIRST commit; each commit is based off the previous root
    for (_, newer), (older_kuri, older) in zip(walked, walked[1:]):
        assert newer["previous_commit_kuri"] == older_kuri    # links to the older commit
        assert newer["from_root_kuri"] == older["root_kuri"]  # built on the previous root
    assert walked[-1][1].get("previous_commit_kuri") is None   # the first commit — chain terminates
    assert walked[-1][1].get("from_root_kuri") is None         # built from an empty book (key omitted)
    assert walked[0][1]["root_kuri"] == root_kuri              # the head commit's root == the current root

    # GLOBAL seq: one monotonic per-channel sequence across BOTH writers (not per-writer), 0..4
    assert [c["seq"] for _, c in walked] == [4, 3, 2, 1, 0]    # newest -> oldest, regardless of who wrote
    # GLOBAL size: size_bytes is the cumulative book total (monotonic), reconciling with per-commit deltas
    sizes = [c["size_bytes"] for _, c in walked]
    assert sizes == sorted(sizes, reverse=True) and len(set(sizes)) == 5   # strictly grows over time
    for (_, newer), (_, older) in zip(walked, walked[1:]):
        assert newer["size_bytes"] == older["size_bytes"] + newer["size_delta_bytes"]  # total = prev + Δ
    assert walked[-1][1]["size_bytes"] == walked[-1][1]["size_delta_bytes"]  # first: total == its own Δ
    # the cumulative total is also anchored ON-CHAIN (the commit thread's latest_commit_size)
    assert reader.mnembook.channel_commit_size(cid) == walked[0][1]["size_bytes"]

    # no write was lost across the 5 stacked commits by two actants
    assert set(dict(walk_leaves(reader.book_store("BK"), root_kuri))) == {f"/f{i}.txt" for i in range(5)}
