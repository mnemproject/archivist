"""`session_commit.prepare_window` — the committer's head (sentinel, claim, collect) taken AHEAD of the anchor,
so a book-wide committer can collect a person's window while that person's lane is still being built
(docs/commit-path-performance-plan.md, part 10).

What these pin: handing `commit_window` a prepared window anchors exactly what the unprepared path does;
the claim is written before the window is listed (the writer's safety rests on that order); and an action
filed after the claim is re-recorded by its writer into the next window rather than stranded in one the
prepared log never saw."""
import os
import random
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from test_kilai_window import CID, _Clock, _origin, _shallow  # noqa: E402

from bootstrap.kilai_window import KilaiWindow  # noqa: E402
from bootstrap.session_commit import PreparedWindow, prepare_window  # noqa: E402
from content.app_session import (  # noqa: E402
    WINDOW_SECONDS, InMemorySessionStore, InMemoryTaskClient, collect_actions, committed_key,
    committing_key, window_id,
)


def _world(tmp_path, monkeypatch, seed):
    """One origin + one lane, with every random byte drawn from `seed` — so two worlds built from the same
    seed and driven the same way seal the same bytes, and their anchored roots can be compared exactly."""
    rng = random.Random(seed)
    monkeypatch.setattr(os, "urandom", lambda n: rng.randbytes(n))
    tmp_path.mkdir(parents=True, exist_ok=True)
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    clock = _Clock()
    w = KilaiWindow(kl, store=InMemorySessionStore(), signer="op", now=clock, tasks=InMemoryTaskClient())
    for i in range(3):
        w.record_add(f"/docs/p-{i}.txt", f"p{i}".encode())
        clock.advance(0.5)
    window = window_id(clock())
    clock.advance(WINDOW_SECONDS)
    return w, kl, chain, window


def test_A_PREPARED_WINDOW_ANCHORS_EXACTLY_WHAT_THE_UNPREPARED_PATH_DOES(tmp_path, monkeypatch):
    """Same seed, same writes: one world commits the plain way, the other prepares first and hands the
    result in. The anchored root, the commit and the whole result must be identical — `prepared` moves
    WHEN the head runs, never what it produces."""
    w1, kl1, chain1, win1 = _world(tmp_path / "plain", monkeypatch, 7)
    plain = w1.commit(win1)

    w2, kl2, chain2, win2 = _world(tmp_path / "prepared", monkeypatch, 7)
    assert win2 == win1
    prep = prepare_window(w2.store, win2)
    assert isinstance(prep, PreparedWindow) and prep.already is None and len(prep.log.actions) == 3
    via_prepared = w2.commit(win2, prepared=prep)

    assert plain["done"] and plain["actions"] == 3
    assert via_prepared == plain, (via_prepared, plain)
    assert chain2.custodian_metadata[CID] == chain1.custodian_metadata[CID] == plain["root"]
    for i in range(3):
        assert kl2.read_shallow(f"/docs/p-{i}.txt") == f"p{i}".encode()
    assert w2.store.exists(committed_key(win2)), "the prepared path did not mark the window"


def test_A_PREPARED_WINDOW_THAT_WAS_ALREADY_COMMITTED_IS_THE_SAME_NO_OP(tmp_path, monkeypatch):
    w, _kl, chain, window = _world(tmp_path, monkeypatch, 3)
    first = w.commit(window)
    root = chain.custodian_metadata[CID]
    prep = prepare_window(w.store, window)
    assert prep.already is not None and prep.log is None
    again = w.commit(window, prepared=prep)
    assert again == {"done": True, "already": True, "root": first["root"], "actions": 3}
    assert chain.custodian_metadata[CID] == root, "no second anchor"


def test_A_WINDOW_PREPARED_FOR_ANOTHER_WINDOW_IS_REFUSED(tmp_path, monkeypatch):
    w, _kl, chain, window = _world(tmp_path, monkeypatch, 5)
    prep = prepare_window(w.store, window)
    root = chain.custodian_metadata[CID]
    with pytest.raises(ValueError, match="prepared for window"):
        w.commit(window + 1, prepared=prep)
    assert chain.custodian_metadata[CID] == root


class _Recording(InMemorySessionStore):
    def __init__(self):
        super().__init__()
        self.ops = []

    def put_new(self, key, data):
        self.ops.append(("put_new", key))
        return super().put_new(key, data)

    def list_keys(self, prefix):
        self.ops.append(("list_keys", prefix))
        return super().list_keys(prefix)

    def get(self, key):
        self.ops.append(("get", key))
        return super().get(key)


def test_THE_CLAIM_IS_WRITTEN_BEFORE_THE_WINDOW_IS_LISTED(tmp_path):
    """**THE ORDER THE WRITER'S CHECK RESTS ON.** A writer writes its action and THEN looks for
    `.committing`; that is sound only if the listing the committer collects from is made after the
    claim. Pinned on the store's own call order: `.committing` put → the listing → the record reads."""
    from content.app_session import action_key
    store = _Recording()
    window = 99_000_001
    store.put_new(action_key(window, "a1"), b'{"action": {"kind": "add", "path": "/x", "leaf_kuri": "k",'
                                            b' "recorded_at": "t"}}')
    store.ops.clear()

    prepare_window(store, window)
    names = [op for op, _ in store.ops]
    claim = store.ops.index(("put_new", committing_key(window)))
    listing = names.index("list_keys")
    first_read = next(i for i, (op, key) in enumerate(store.ops) if op == "get" and key.endswith(".action"))
    assert claim < listing < first_read, store.ops


def test_AN_ACTION_FILED_AFTER_THE_CLAIM_IS_RE_RECORDED_NOT_STRANDED(tmp_path):
    """The case the early collect must not open: a committer prepares a person's window (claim, then
    collect) while their lane is still building, and another instance files an action into that SAME
    window in the gap before the anchor. Its writer sees the claim and re-records into the next window —
    so the prepared log (which never saw it) is right to leave it out, and it lands with the next one."""
    origin_s, chain = _origin(tmp_path)
    shared = InMemorySessionStore()
    clock = _Clock()
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = KilaiWindow(_shallow(tmp_path / "a", origin_s, chain), store=shared, signer="op", now=clock,
                    tasks=InMemoryTaskClient())
    kl_b = _shallow(tmp_path / "b", origin_s, chain)
    b = KilaiWindow(kl_b, store=shared, signer="op", now=clock, tasks=InMemoryTaskClient())

    first = a.record_add("/docs/early.txt", b"early")
    window = first["window"]
    prep = prepare_window(shared, window)                 # the committer's head, ahead of its build
    assert shared.exists(committing_key(window))
    assert [x.path for x in prep.log.actions] == ["/docs/early.txt"]

    # ANOTHER INSTANCE (its own zero floor, the same frozen clock) files into the claimed window
    late = b.record_add("/docs/late.txt", b"late")
    assert late["window"] > window, (
        f"the late action was acked into window {late['window']}, which the committer had already "
        f"claimed and collected — it would be orphaned once `.committed` is written")
    assert len(collect_actions(shared, window).actions) == 2, \
        "the late filing's first attempt is in the claimed window (written, then checked)"

    done = a.commit(window, prepared=prep)
    assert done["done"] and done["actions"] == 1, done
    with pytest.raises(Exception):
        kl_b.read_shallow("/docs/late.txt")

    clock.advance(WINDOW_SECONDS * 2)
    assert [d["done"] for d in b.commit_due()] == [True]
    assert kl_b.read_shallow("/docs/late.txt") == b"late", "the re-recorded action did not land"
    assert kl_b.read_shallow("/docs/early.txt") == b"early"


def test_A_WINDOW_ANOTHER_COMMITTER_FINISHED_DURING_THE_BUILD_IS_NOT_ANCHORED_AGAIN(tmp_path, monkeypatch):
    """The prepared head is taken seconds before the anchor (beside the lane's build), so a duplicate
    committer may finish the window in between. `commit_window` re-checks the sentinel before anchoring:
    the stale head returns the other committer's result and the chain sees no second anchor attempt.

    Since `.committing` became a lease (SL3), a duplicate can finish only once this head's lease has gone
    stale — so the head is taken a TTL in the past, and the duplicate takes the lease over."""
    import time

    from bootstrap.session_commit import COMMIT_LEASE_SECONDS
    w, _kl, chain, window = _world(tmp_path, monkeypatch, 11)
    stale = prepare_window(w.store, window, now=lambda: time.time() - COMMIT_LEASE_SECONDS - 1)
    assert stale.already is None and len(stale.log.actions) == 3

    other = w.commit(window)                              # the duplicate committer, finishing first
    anchors = len(chain.cas_history.get(CID, []))

    import bootstrap.stack as stack_mod
    monkeypatch.setattr(stack_mod.Stack, "anchor_window",
                        lambda *a, **k: pytest.fail("a finished window was replayed and anchored again"))
    again = w.commit(window, prepared=stale)
    assert again == {"done": True, "already": True, "root": other["root"], "actions": 3}
    assert len(chain.cas_history.get(CID, [])) == anchors, "a second anchor reached the chain"
