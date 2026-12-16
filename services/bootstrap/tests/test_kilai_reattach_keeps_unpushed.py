"""A full-clone kilai worktree re-attached in a NEW process (the way ops/kilai.py `_open` does it on every CLI
invocation) keeps its UNPUSHED local commits, and opens with the chain unreachable.

The local stack shares the origin's chain, book uuid and channel, and its index.db holds the fork root F
(unpushed work). The fork's projection IS its truth — push/pull sync it with origin — so `KilaiLocal` PINS it
(`Stack.pin_projection`) and `_book` never freshens it from the chain.

Why the reason is asserted, not just the outcome: PR #903's version of this test passed only because the
ORIGIN's head commit happened to be absent from the local store (the freshen's walk hit ContentMissing and
"could not judge"), not because anything proved F unanchored. A local store that did hold origin's commits
would have walked on — so these tests pin the actual mechanism: the freshen is never consulted for the fork.
"""
import content.commit_root as cr
from content.kilai import KilaiLocal
from test_kilai_local import AUTHOR, CID, KEY, T2, _origin, _stack


def _fork_with_unpushed_commit(tmp_path):
    origin_stack, chain = _origin(tmp_path)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_stack,
                          local_stack=_stack(chain, tmp_path, "local"), key=KEY,
                          project_path=str(tmp_path / "p.json"), signer="op")
    kl.file("main", "docs/local.txt", b"local work")
    oid = kl.commit("main", "local", author=AUTHOR, committed_at=T2)
    assert kl.book.root_kuri != chain.custodian_metadata.get(CID)       # F is ahead of origin's chain
    return origin_stack, chain, kl, oid


def test_reattach_keeps_unpushed_local_commit_because_the_fork_is_pinned(tmp_path, monkeypatch):
    origin_stack, chain, kl, oid = _fork_with_unpushed_commit(tmp_path)
    fork_root = kl.book.root_kuri
    judged = []
    real = cr.freshen_verdict
    monkeypatch.setattr(cr, "freshen_verdict",
                        lambda *a, **kw: judged.append(a[1]) or real(*a, **kw))

    local_stack = _stack(chain, tmp_path, "local")                    # NEW process: same store + index.db
    kl2 = KilaiLocal.attach(origin=kl.origin, local_stack=local_stack, origin_stack=origin_stack, key=KEY)
    kl2.book.resume()
    assert "BK" in local_stack.pinned_projections
    assert judged == []                                                # the fork was never judged by the chain
    assert kl2.book.root_kuri == fork_root
    assert kl2.head("main")["commit_kuri"] == oid
    assert kl2.read("main", "docs/local.txt") == b"local work"


def test_reattach_works_with_the_chain_unreachable(tmp_path):
    """A worktree is a local thing: re-opening it must not need the origin's chain."""
    origin_stack, chain, kl, _oid = _fork_with_unpushed_commit(tmp_path)
    local_stack = _stack(chain, tmp_path, "local")

    def offline(_channel_id):
        raise ConnectionError("offline")
    local_stack.mnembook.channel_custodian_metadata = offline
    local_stack.mnembook.channel_commit_head = offline
    kl2 = KilaiLocal.attach(origin=kl.origin, local_stack=local_stack, origin_stack=origin_stack, key=KEY)
    assert kl2.read("main", "docs/local.txt") == b"local work"
