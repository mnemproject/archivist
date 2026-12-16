"""REAL multi-thread races over the anchor machinery — N OS threads, one thread-safe chain, one shared
content store. Until now every "concurrency" test was a sequential simulation (hand-injected stale
bases); these drive the actual interleavings and assert the foundation's core promises:

  - N writers racing `Stack.commit` from the same base: exactly one lands per round, losers retry and
    converge — NO write lost, the commit chain is a strict CAS chain (unique contiguous seq, every
    from_root == the previous to_root), no stuck lock;
  - N writers racing `Stack.anchor_with_rebase`: losers HALT (never clobber), rebase, re-apply, land —
    every actant's contribution reachable from the final root;
  - the PINNED-base contract, deterministically: a writer landing inside another's rebase→file→anchor
    window makes the pinned anchor HALT — and the non-vacuous twin proves the UNPINNED
    (`from_root=None`) anchor in the same window silently CLOBBERS, which is exactly why every caller
    pins (the `anchor-stale-base-clobber` incident, closed);
  - readers polling mid-race NEVER observe a root that isn't a fully-attested, fully-resolvable
    CAS-chain state (verify-before-CAS + verify-after-write hold under contention);
  - raw lock contention neither deadlocks nor loses the lock.

Determinism discipline: `threading.Barrier`/`Event` for interleaving, bounded retry loops, no timed
waits (`time.sleep(0)` on a lost race is a pure GIL/scheduler YIELD — without it a spinning loser can
starve the lock-holder of interpreter time — never a wall-clock dependence). Assertions are
order-independent (the winners' ORDER varies run to run; the invariants never do).
"""
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import NonConstructiveTransition, build_stack  # noqa: E402
from content.commit import walk_commit_chain  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.navigate import walk_leaves  # noqa: E402
from content.store import ContentStore, LocalDirBackend  # noqa: E402
from mnembook.client import ChainError  # noqa: E402

KEY = generate_key()
CID = 1  # every stack's create_channel on the SHARED fake yields channel 1 exactly once (made below)


def _actant_stacks(tmp_path, n, *, book_uuid="BK"):
    """N stacks = N actants over ONE chain + ONE shared store dir (each with its OWN index db — its own
    local projection, like real separate processes). Returns (chain, [stacks], [signers])."""
    chain = MetariumFake()
    stacks, signers = [], []
    for i in range(n):
        cfg = default_config("local", storage_dir=str(tmp_path / "shared-store"),
                             index_db_path=str(tmp_path / f"i{i}.db"), inventory_channel_id=CID)
        stacks.append(build_stack(cfg, chain_client=chain, content_key=KEY))
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = set(), set(), None
    for i in range(n):
        signer = f"A{i}"
        chain.actants[CID].add(signer)
        signers.append(signer)
    return chain, stacks, signers


def _assert_strict_cas_chain(store, chain, *, expect_commits):
    """The chain oracle: walking the on-chain head back yields `expect_commits` commits whose seqs are
    unique + contiguous down to 0 and whose from_root == the previous commit's to_root — one linear,
    forkless history in which nothing was clobbered."""
    head = chain.latest_commit[CID]
    walked = list(walk_commit_chain(store, head))
    assert len(walked) == expect_commits
    seqs = [doc["seq"] for _k, doc in walked]
    assert seqs == list(range(expect_commits - 1, -1, -1))         # unique, contiguous, newest-first
    for (_k, newer), (_ok, older) in zip(walked, walked[1:]):
        assert newer["from_root_kuri"] == older["root_kuri"]       # every CAS chained off the last
    assert walked[-1][1].get("from_root_kuri") in (None, "")       # genesis commit starts from nothing
    return walked


def test_n_writers_racing_commit_from_same_base_all_land_and_nothing_is_lost(tmp_path):
    N = 8
    chain, stacks, signers = _actant_stacks(tmp_path, N)
    barrier = threading.Barrier(N)
    errors, landed = [], []

    def writer(i):
        try:
            barrier.wait()
            for _attempt in range(100_000):                        # progress-bounded, not time-bounded
                try:
                    _leaf, root, ck = stacks[i].commit(
                        "BK", f"/notes/a{i}.txt", f"actant {i}'s write".encode(), CID,
                        key=KEY, signer=signers[i], committed_at=f"t{i}")
                    landed.append((i, root, ck))
                    return
                except ChainError:
                    time.sleep(0)                                  # YIELD so the lock-holder can finish
                    continue                                       # AlreadyLocked / CAS lost → retry
            errors.append(f"writer {i}: never landed")
        except Exception as e:  # noqa: BLE001 — surface, don't hang the join
            errors.append(f"writer {i}: {type(e).__name__}: {e}")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert errors == []
    assert len(landed) == N
    assert chain.locked_by[CID] is None                            # no stuck lock after the melee

    final = chain.custodian_metadata[CID]
    store = stacks[0].book_store("BK")
    leaves = dict(walk_leaves(store, final))
    assert set(leaves) == {f"/notes/a{i}.txt" for i in range(N)}   # EVERY actant's write reachable
    _assert_strict_cas_chain(store, chain, expect_commits=N)


def test_n_writers_racing_anchor_with_rebase_halt_not_clobber_then_converge(tmp_path):
    N = 6
    chain, stacks, signers = _actant_stacks(tmp_path, N)
    barrier = threading.Barrier(N)
    errors, results = [], []

    def writer(i):
        try:
            barrier.wait()
            book = stacks[i]._book("BK", CID)

            def refile():
                path = f"/notes/a{i}.txt"
                book.file(path, f"actant {i}'s write".encode(), key=KEY, signer=signers[i],
                          file_arikuri=True)
                return [{"path": path, "change": "added"}]

            res = stacks[i].anchor_with_rebase("BK", CID, signer=signers[i], committed_at=f"t{i}",
                                               refile=refile, max_attempts=100)
            results.append((i, res))
            if not res.landed:
                errors.append(f"writer {i}: exhausted retries (halted={res.halted})")
        except Exception as e:  # noqa: BLE001
            errors.append(f"writer {i}: {type(e).__name__}: {e}")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert errors == []
    assert all(res.landed for _i, res in results)
    assert chain.locked_by[CID] is None

    final = chain.custodian_metadata[CID]
    store = stacks[0].book_store("BK")
    leaves = dict(walk_leaves(store, final))
    assert set(leaves) == {f"/notes/a{i}.txt" for i in range(N)}   # losers HALTed, rebased, and SURVIVED
    _assert_strict_cas_chain(store, chain, expect_commits=N)


def test_pinned_base_halts_when_a_writer_lands_inside_the_rebase_window(tmp_path):
    """The deterministic two-writer interleave of the incident: A rebases (base R0) and files; B lands
    R1 before A anchors. PINNED (`from_root=R0`) the anchor HALTs — B's write survives, A retries on
    the fresh root and both land."""
    chain, stacks, signers = _actant_stacks(tmp_path, 2)
    sa, sb = stacks
    a, b = signers

    # seed a common base R0 through A
    _, r0, _ = sa.commit("BK", "/seed.txt", b"base", CID, key=KEY, signer=a, committed_at="t0")

    # A rebases to R0 and files its leaf (rebase→file done; anchor NOT yet issued)
    book_a = sa._book("BK", CID)
    book_a.load(r0)
    book_a.file("/notes/a.txt", b"A's write", key=KEY, signer=a)

    # B lands INSIDE A's window
    _, r1, _ = sb.commit("BK", "/notes/b.txt", b"B's write", CID, key=KEY, signer=b, committed_at="t1")
    assert chain.custodian_metadata[CID] == r1

    # A anchors PINNED to its rebase-time base → HALT, never clobber
    res = sa.anchor_book("BK", CID, signer=a, committed_at="t2", from_root=r0)
    assert res.halted and not res.landed
    assert res.chain_root == r1 and res.base == r0
    assert chain.custodian_metadata[CID] == r1                     # B's root intact

    # A recovers the standard way: rebase to the fresh root, re-apply, anchor pinned to it → lands
    book_a.load(r1)
    book_a.file("/notes/a.txt", b"A's write", key=KEY, signer=a)
    res = sa.anchor_book("BK", CID, signer=a, committed_at="t3", from_root=r1)
    assert res.landed
    leaves = dict(walk_leaves(sa.book_store("BK"), chain.custodian_metadata[CID]))
    assert {"/notes/a.txt", "/notes/b.txt"} <= set(leaves)         # BOTH writes survive


def test_unpinned_anchor_that_would_clobber_is_now_refused_by_the_constructive_gate(tmp_path):
    """Defense-in-depth over the pinned-base rule. `anchor_book(from_root=None)` reads its CAS base AT
    ANCHOR TIME, so it cannot HALT — but in the exact racing window its `to_root` (built on the OLD
    root) would DROP B's write, and the constructive-transition gate now REFUSES that
    (`NonConstructiveTransition`). The `anchor-stale-base-clobber` incident can no longer happen
    SILENTLY even from an unpinned call: B's write survives and the root does not move. (Callers still
    pin `from_root` so the honest outcome is a clean HALT+retry rather than a refused anchor.)"""
    chain, stacks, signers = _actant_stacks(tmp_path, 2)
    sa, sb = stacks
    a, b = signers

    _, r0, _ = sa.commit("BK", "/seed.txt", b"base", CID, key=KEY, signer=a, committed_at="t0")
    book_a = sa._book("BK", CID)
    book_a.load(r0)
    book_a.file("/notes/a.txt", b"A's write", key=KEY, signer=a)
    _, r1, _ = sb.commit("BK", "/notes/b.txt", b"B's write", CID, key=KEY, signer=b, committed_at="t1")

    with pytest.raises(NonConstructiveTransition, match="SILENTLY dropped"):
        sa.anchor_book("BK", CID, signer=a, committed_at="t2")     # from_root=None — the unpinned call
    leaves = dict(walk_leaves(sa.book_store("BK"), chain.custodian_metadata[CID]))
    assert "/notes/b.txt" in leaves                                # B's write SURVIVES (no silent clobber)
    assert chain.custodian_metadata[CID] == r1                     # the root did not move


def test_mixed_readers_and_writers_reader_only_ever_sees_attested_cas_chain_states(tmp_path):
    W, R, COMMITS_EACH = 4, 2, 3
    chain, stacks, signers = _actant_stacks(tmp_path, W)
    barrier = threading.Barrier(W + R)
    stop = threading.Event()
    errors, observed = [], set()
    reader_store = ContentStore(LocalDirBackend(str(tmp_path / "shared-store" / "BK")))

    def writer(i):
        try:
            barrier.wait()
            for j in range(COMMITS_EACH):
                for _attempt in range(100_000):
                    try:
                        stacks[i].commit("BK", f"/notes/w{i}-{j}.txt", f"{i}/{j}".encode(), CID,
                                         key=KEY, signer=signers[i], committed_at=f"t{i}-{j}")
                        break
                    except ChainError:
                        time.sleep(0)                              # yield to the lock-holder
                        continue
                else:
                    errors.append(f"writer {i}: commit {j} never landed")
                    return
        except Exception as e:  # noqa: BLE001
            errors.append(f"writer {i}: {type(e).__name__}: {e}")

    def reader(r):
        try:
            barrier.wait()
            client = stacks[0].mnembook
            while not stop.is_set():
                root = client.channel_custodian_metadata(CID)
                if not root:
                    continue
                observed.add(root)
                # every observed root is ATTESTED (an arikuri) and fully RESOLVABLE from the store
                assert root in set(client.list_arikuris(CID)), \
                    f"reader {r}: root {root[:18]}… not attested on-chain"
                dict(walk_leaves(reader_store, root))              # raises if any blob is missing
        except Exception as e:  # noqa: BLE001
            errors.append(f"reader {r}: {type(e).__name__}: {e}")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(W)] + \
              [threading.Thread(target=reader, args=(r,)) for r in range(R)]
    for t in threads:
        t.start()
    for t in threads[:W]:
        t.join(timeout=120)
    stop.set()
    for t in threads[W:]:
        t.join(timeout=120)
    assert errors == []

    # every root a reader ever observed is a state ON the final CAS chain — never a fork, never a tear
    store = stacks[0].book_store("BK")
    walked = _assert_strict_cas_chain(store, chain, expect_commits=W * COMMITS_EACH)
    chain_states = {doc["root_kuri"] for _k, doc in walked}
    assert observed <= chain_states
    assert observed                                                # the readers really did race the writers


def test_concurrent_lock_contention_no_deadlock_no_lost_lock(tmp_path):
    N, ROUNDS = 8, 5
    chain, stacks, signers = _actant_stacks(tmp_path, N)
    barrier = threading.Barrier(N)
    errors, acquisitions = [], []

    def contender(i):
        try:
            barrier.wait()
            client = stacks[i].mnembook
            got = 0
            for _round in range(ROUNDS):
                for _attempt in range(100_000):
                    try:
                        client.request_commit_lock(CID, signer=signers[i])
                        break
                    except ChainError:
                        time.sleep(0)                              # yield to the holder
                        continue
                else:
                    errors.append(f"contender {i}: starved of the lock")
                    return
                got += 1
                client.channel_custodian_metadata(CID)             # a read inside the critical section
                client.release_commit_lock(CID, signer=signers[i])
            acquisitions.append((i, got))
        except Exception as e:  # noqa: BLE001
            errors.append(f"contender {i}: {type(e).__name__}: {e}")

    threads = [threading.Thread(target=contender, args=(i,)) for i in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert errors == []
    assert len(acquisitions) == N and all(got == ROUNDS for _i, got in acquisitions)
    assert chain.locked_by[CID] is None                            # the lock always came home
