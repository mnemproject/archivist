"""Track B #3 — the API-first / lazy-chain path: async commits write locally + ENQUEUE the chain
anchoring (touching NO chain), then `drain_chain_writes` posts them to the chain in order. Proves the
outbox decouples chain-anchoring from the write, preserves the commit chain, and is idempotent — over the
faithful MetariumFake (lock + custodian CAS + arikuris + commit head)."""
from _metarium_fake import MetariumFake

from bootstrap.plan import default_config
from bootstrap.stack import build_stack
from content.commit import walk_commit_chain
from content.crypto import generate_key
from content.navigate import walk_leaves

KEY = generate_key()


def _stack(chain, store_dir, db):
    cfg = default_config("local", storage_dir=store_dir, index_db_path=db, inventory_channel_id=1)
    return build_stack(cfg, chain_client=chain, content_key=KEY)


def test_async_commits_enqueue_then_drain_posts_the_chain_in_order(tmp_path):
    chain = MetariumFake()
    s = _stack(chain, str(tmp_path / "store"), str(tmp_path / "i.db"))
    cid = s.create_channel("A", signer="A")
    s.add_actant(cid, "A", signer="A")

    # 3 async commits: local only — the chain must NOT advance, the outbox must hold 3 chained rows
    roots, commits = [], []
    for i in range(3):
        _, root, ck = s.commit("BK", f"f{i}.txt", f"content {i}".encode(), cid, key=KEY, signer="A",
                               committed_at=f"t{i}", async_chain=True)
        roots.append(root); commits.append(ck)
    assert chain.custodian_metadata.get(cid) is None          # chain untouched
    assert chain.latest_commit.get(cid) is None
    pend = s.outbox.pending(cid)
    assert [w.seq for w in pend] == [0, 1, 2]                  # queued, ordered
    assert [w.commit_kuri for w in pend] == commits
    assert [w.to_root_kuri for w in pend] == roots
    assert pend[0].from_root_kuri is None and pend[1].from_root_kuri == roots[0]  # CAS chain preserved

    # drain → the chain catches up, in seq order
    posted = s.drain_chain_writes(cid, signer="A")
    assert posted == commits
    assert chain.custodian_metadata[cid] == roots[-1]         # custodian advanced to the latest root
    assert chain.latest_commit[cid] == commits[-1]
    assert all(w.status == "posted" for w in s.outbox.all(cid))
    # every commit's arikuris (leaf + commit + root) were filed on the channel
    for r, c in zip(roots, commits):
        assert r in chain.arikuris[cid] and c in chain.arikuris[cid]

    # a reader replays the chain from the on-chain head back to the first — same as the sync Eval-4
    head = s.mnembook.channel_commit_head(cid)
    walked = list(walk_commit_chain(s.book_store("BK"), head))
    assert [k for k, _ in walked] == list(reversed(commits))
    assert walked[-1][1].get("previous_commit_kuri") is None
    assert set(dict(walk_leaves(s.book_store("BK"), roots[-1]))) == {f"/f{i}.txt" for i in range(3)}

    # idempotent: a second drain is a no-op (nothing open)
    assert s.drain_chain_writes(cid, signer="A") == []


def test_async_requires_an_outbox():
    import pytest
    from bootstrap.stack import Stack
    s = Stack(config=None, make_store=None, books={}, repository=None, server=None, mnembook=None,
              inventory=None, outbox=None)
    with pytest.raises(ValueError, match="outbox"):
        s.commit("BK", "/a", b"x", 1, key=KEY, signer="A", committed_at="t", async_chain=True)
