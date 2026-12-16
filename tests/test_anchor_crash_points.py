"""Crash-point tests over the anchor sequence — the invariant asserted EVERYWHERE:

    the chain root advances IFF every arikuri it references landed; a crash at any step leaves the
    prior root intact, the write recoverable on a clean retry, and the lock releasable.

Each test injects a deterministic failure (``FaultyChain``) at one step of the kilai §7 ANCHOR dance
(lock → file arikuris → verify-before-CAS → CAS(from→to, release)) and proves the invariant holds:

  1. crash AFTER the arikuris, BEFORE the CAS       → root unmoved, lock released, clean retry lands;
  2. crash mid outbox-drain (CAS applied, receipt lost) → re-drain SELF-HEALS (current == to_root),
     posts the tail, nothing double-written;
  3. crash where even the best-effort lock release dies → stuck lock, recovered by the Root
     `force_release_commit_lock` (the proven recovery primitive), next writer proceeds;
  4. an arikuri that silently fails to persist          → BOTH verify walls stop the CAS (the client's
     failed-receipt raise, and the drain's explicit verify-before-CAS read-back).
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _fault_injection import FaultyChain, InjectedCrash  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.navigate import walk_leaves  # noqa: E402
from mnembook.client import ChainError  # noqa: E402

KEY = generate_key()


def _stack(chain, tmp_path):
    cfg = default_config("local", storage_dir=str(tmp_path / "store"),
                         index_db_path=str(tmp_path / "i.db"), inventory_channel_id=1)
    return build_stack(cfg, chain_client=chain, content_key=KEY)


def _channel(stack, actant="A"):
    cid = stack.create_channel(actant, signer=actant)
    stack.mnembook.add_actant(cid, actant, signer=actant)
    return cid


def test_crash_after_arikuris_before_cas_leaves_root_unadvanced_and_recoverable(tmp_path):
    """Process dies between filing the arikuris and the CAS: content is durable (arikuris are
    idempotent, content-addressed) but the ROOT DID NOT MOVE — no synced reader ever sees a root the
    chain didn't attest. The lock is released by the failure path, and a clean retry of the same
    write lands (the retry rebases to the live chain root under the lock)."""
    fake = MetariumFake()
    chain = FaultyChain(fake)
    s = _stack(chain, tmp_path)
    cid = _channel(s)

    _, r1, _ = s.commit("BK", "/a.txt", b"alpha", cid, key=KEY, signer="A", committed_at="t0")
    assert fake.custodian_metadata[cid] == r1                       # the seeded, anchored base

    chain.add_fault(fn="channel_custodian_metadata_updated", mode="raise")
    with pytest.raises(InjectedCrash):
        s.commit("BK", "/b.txt", b"beta", cid, key=KEY, signer="A", committed_at="t1")

    assert fake.custodian_metadata[cid] == r1                       # root UNMOVED past the crash
    assert fake.locked_by[cid] is None                              # lock released by the except path
    assert chain.fired                                              # we did hit the injection

    # clean retry (fault spent): rebases to the live root under the lock, lands, nothing lost
    _, r2, _ = s.commit("BK", "/b.txt", b"beta", cid, key=KEY, signer="A", committed_at="t2")
    assert fake.custodian_metadata[cid] == r2 and r2 != r1
    leaves = dict(walk_leaves(s.book_store("BK"), r2))
    assert set(leaves) == {"/a.txt", "/b.txt"}                      # both writes reachable from the root


def test_crash_during_outbox_drain_partial_batch_resumes_head_of_line(tmp_path):
    """Crash where the CAS APPLIED on-chain but the drain died before mark_posted (receipt lost):
    the row settles failed/open, the tail stays pending, and a RE-DRAIN self-heals — the
    `current == to_root` branch marks the row posted WITHOUT re-writing, then posts the tail."""
    fake = MetariumFake()
    chain = FaultyChain(fake)
    s = _stack(chain, tmp_path)
    cid = _channel(s)

    roots, commits = [], []
    for i in range(4):
        _, root, ck = s.commit("BK", f"/f{i}.txt", f"content {i}".encode(), cid, key=KEY,
                               signer="A", committed_at=f"t{i}", async_chain=True)
        roots.append(root); commits.append(ck)

    chain.add_fault(fn="channel_custodian_metadata_updated", nth=2, mode="applied_then_raise")
    posted = s.drain_chain_writes(cid, signer="A")
    assert posted == commits[:1]                                    # row 1 posted, then the crash
    assert fake.custodian_metadata[cid] == roots[1]                 # row 2's CAS DID apply on-chain
    statuses = {w.commit_kuri: w.status for w in s.outbox.all(cid)}
    assert statuses[commits[0]] == "posted" and statuses[commits[1]] == "failed"
    assert statuses[commits[2]] == "pending" and statuses[commits[3]] == "pending"

    # re-drain: row 2 self-heals (already on-chain), the tail posts in order — drained == landed
    posted = s.drain_chain_writes(cid, signer="A")
    assert posted == commits[1:]
    assert all(w.status == "posted" for w in s.outbox.all(cid))
    assert fake.custodian_metadata[cid] == roots[-1]
    leaves = dict(walk_leaves(s.book_store("BK"), roots[-1]))
    assert set(leaves) == {f"/f{i}.txt" for i in range(4)}          # every batched write reachable


def test_crash_before_release_lock_leaves_stuck_lock_recoverable_by_force_release(tmp_path):
    """Worst case: the anchor crashes AND the best-effort lock release dies too (SIGKILL-shaped —
    the deployed-artifact-drift gotcha). The lock is stuck on-chain; the NEXT writer is refused
    (AlreadyLocked, honest); the Root `force_release_commit_lock` frees it and the writer proceeds."""
    fake = MetariumFake()
    chain = FaultyChain(fake)
    s = _stack(chain, tmp_path)
    cid = _channel(s)

    chain.add_fault(fn="channel_custodian_metadata_updated", mode="raise")
    chain.add_fault(fn="channel_custodian_metadata_commit_thread_lock_release_requested", mode="raise")
    with pytest.raises(InjectedCrash):
        s.commit("BK", "/a.txt", b"alpha", cid, key=KEY, signer="A", committed_at="t0")
    assert fake.locked_by[cid] == "A"                               # the lock IS stuck

    with pytest.raises(ChainError):                                 # next writer refused, not corrupted
        s.commit("BK", "/b.txt", b"beta", cid, key=KEY, signer="A", committed_at="t1")

    s.mnembook.force_release_commit_lock(cid, "A", signer="sudo")   # the Root recovery
    assert fake.locked_by[cid] is None

    _, root, _ = s.commit("BK", "/b.txt", b"beta", cid, key=KEY, signer="A", committed_at="t2")
    assert fake.custodian_metadata[cid] == root                     # the thread is unwedged


def test_failed_arikuri_receipt_stops_the_commit_before_the_cas(tmp_path):
    """The FIRST verify wall: the pallet rejects an arikuri (failed receipt) → the client raises
    ChainError before the CAS is ever attempted — the root cannot advance over a missing arikuri."""
    fake = MetariumFake()
    chain = FaultyChain(fake)
    s = _stack(chain, tmp_path)
    cid = _channel(s)

    chain.add_fault(fn="arikuri_added", mode="fail_receipt")
    with pytest.raises(ChainError):
        s.commit("BK", "/a.txt", b"alpha", cid, key=KEY, signer="A", committed_at="t0")
    assert fake.custodian_metadata.get(cid) is None                 # root never advanced
    assert fake.locked_by[cid] is None                              # lock released


def test_drain_verify_before_cas_catches_a_silently_dropped_arikuri(tmp_path):
    """The SECOND verify wall: an arikuri that 'succeeded' but never persisted (mode='drop' — the
    lost-quorum write). The drain's explicit read-back (`set(arikuris) - list_arikuris`) catches it,
    refuses the CAS, settles the row failed — and once the store is honest again, the retry lands."""
    fake = MetariumFake()
    chain = FaultyChain(fake)
    s = _stack(chain, tmp_path)
    cid = _channel(s)

    _, root, ck = s.commit("BK", "/a.txt", b"alpha", cid, key=KEY, signer="A",
                           committed_at="t0", async_chain=True)
    chain.add_fault(fn="arikuri_added", nth=2, mode="drop")         # the commit kuri silently vanishes
    posted = s.drain_chain_writes(cid, signer="A")

    assert posted == []                                             # nothing claimed posted
    assert fake.custodian_metadata.get(cid) is None                 # root never advanced past the gap
    assert fake.locked_by[cid] is None                              # lock released by the drain's guard
    row = s.outbox.all(cid)[0]
    assert row.status == "failed" and "verify-before-CAS" in (row.last_error or "")

    # honest chain again (fault spent): the open row re-drains and lands whole
    posted = s.drain_chain_writes(cid, signer="A")
    assert posted == [ck] and fake.custodian_metadata[cid] == root
