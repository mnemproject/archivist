"""The model-oracle STRESS capstone: K actants (writers + readers) execute a SEEDED-random script of
mixed actions — sync commits, async batch+drain lanes, injected mid-CAS crashes, reads — on real
threads over one thread-safe chain + one shared store. Writers recover the way the operating manual
says to (retry on contention, re-drain for the self-heal, divert a stranded tail and re-file sync).

A pure-Python MODEL tracks what each writer successfully landed; after the melee the oracle asserts
the four foundation promises, independent of interleaving order:

  1. VALID CAS CHAIN — walking the on-chain head yields strictly-contiguous unique seqs down to 0,
     every commit's from_root == the previous commit's to_root (one linear history, no fork, no cycle);
  2. NO LOST WRITE — every path the model recorded as landed is reachable from the final chain root;
  3. NO ORPHAN — every kuri the final root references has a durable blob (`verify_present == ∅`);
  4. CHAIN TRACKS STATE — the commit chain's promised manifest ⊆ the on-chain arikuri set
     (`Stack.reconcile == ∅`), and every root a reader ever observed is a state ON the final chain.

Determinism: `random.Random(SEED)` precomputes every actant's script and the crash schedule before a
single thread starts; the only nondeterminism is interleaving ORDER, which the invariants are
independent of. `time.sleep(0)` is a pure GIL yield on a lost race, never a timed wait.
"""
import os
import random
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _fault_injection import FaultyChain, InjectedCrash  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.commit import walk_commit_chain  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.navigate import walk_leaves, walk_tree_entries  # noqa: E402
from mnembook.client import ChainError  # noqa: E402

KEY = generate_key()
CID = 1
WRITERS, READERS, ACTIONS_EACH = 4, 2, 8


def _verify_present(store, root_kuri) -> set:
    return {kuri for _kind, _path, kuri, _yt, _sz in walk_tree_entries(store, root_kuri)
            if not store.has(kuri)}


def _scripts(rng):
    """Every writer's action list, precomputed: ("sync", path) files one leaf synchronously;
    ("async", [paths]) batches leaves through the outbox lane. Paths are globally unique."""
    scripts, n = [], 0
    for w in range(WRITERS):
        script = []
        for _a in range(ACTIONS_EACH):
            if rng.random() < 0.6:
                script.append(("sync", f"/notes/w{w}-{n}.txt")); n += 1
            else:
                paths = [f"/notes/w{w}-{n + j}.txt" for j in range(rng.randint(1, 2))]
                n += len(paths)
                script.append(("async", paths))
        scripts.append(script)
    return scripts


def _crash_schedule(rng, chain):
    """A few mid-CAS crashes spread across the run — `raise` (nothing applied) and
    `applied_then_raise` (applied, receipt lost: the self-heal case). nth values ascend on one
    shared counter; a fault past the run's CAS count simply never fires (harmless)."""
    nth = 0
    for _ in range(4):
        nth += rng.randint(3, 9)
        mode = rng.choice(["raise", "applied_then_raise"])
        chain.add_fault(fn="channel_custodian_metadata_updated", nth=nth, mode=mode)


@pytest.mark.slow
@pytest.mark.parametrize("seed", [0xC0FFEE, 0x1234, 0xBEEF])
def test_random_interleaving_is_always_a_valid_cas_chain_and_no_write_is_lost(tmp_path, seed):
    rng = random.Random(seed)
    fake = MetariumFake()
    chain = FaultyChain(fake)
    fake.actants[CID] = {f"A{i}" for i in range(WRITERS)}
    fake.arikuris[CID], fake.locked_by[CID] = set(), None
    _crash_schedule(rng, chain)
    scripts = _scripts(rng)

    stacks = []
    for i in range(WRITERS):
        cfg = default_config("local", storage_dir=str(tmp_path / "shared-store"),
                             index_db_path=str(tmp_path / f"w{i}.db"), inventory_channel_id=CID)
        stacks.append(build_stack(cfg, chain_client=chain, content_key=KEY))

    barrier = threading.Barrier(WRITERS + READERS)
    stop = threading.Event()
    errors, landed, observed = [], [], set()

    def _sync_commit(i, path):
        """The recovery discipline: retry on contention AND on an injected crash (the fault is spent;
        content-addressing makes the re-file idempotent). Returns True once landed."""
        for _attempt in range(100_000):
            try:
                stacks[i].commit("BK", path, f"{path} by A{i}".encode(), CID,
                                 key=KEY, signer=f"A{i}", committed_at=f"t-{path}")
                return True
            except (ChainError, InjectedCrash):
                time.sleep(0)
                continue
        return False

    def writer(i):
        try:
            barrier.wait()
            for kind, payload in scripts[i]:
                if kind == "sync":
                    if _sync_commit(i, payload):
                        landed.append(payload)
                    else:
                        errors.append(f"writer {i}: {payload} never landed")
                        return
                    continue
                # async lane: batch → drain → re-drain (self-heal) → divert the stranded tail and
                # fall back to sync (the operator's B#3b decision, modelled without vcs machinery)
                items = [{"path": p, "data": f"{p} by A{i}".encode(), "mime_type": "text/plain"}
                         for p in payload]
                _root, _kuris, ck = stacks[i].commit_batch("BK", items, CID, key=KEY,
                                                           committed_at=f"t-{ck_label(payload)}")
                stacks[i].drain_chain_writes(CID, signer=f"A{i}")
                statuses = {w.commit_kuri: w.status for w in stacks[i].outbox.all(CID)}
                if statuses.get(ck) != "posted":
                    stacks[i].drain_chain_writes(CID, signer=f"A{i}")      # the self-heal pass
                    statuses = {w.commit_kuri: w.status for w in stacks[i].outbox.all(CID)}
                if statuses.get(ck) == "posted":
                    landed.extend(payload)
                    continue
                for w in stacks[i].outbox.all(CID):                        # divert the stranded tail…
                    if w.status in ("pending", "failed"):
                        stacks[i].outbox.mark_diverted(w.commit_kuri, "stress: stranded, re-filed sync")
                for p in payload:                                          # …and land it the sync way
                    if _sync_commit(i, p):
                        landed.append(p)
                    else:
                        errors.append(f"writer {i}: diverted {p} never landed")
                        return
        except Exception as e:  # noqa: BLE001
            errors.append(f"writer {i}: {type(e).__name__}: {e}")

    def ck_label(paths):
        return paths[0].strip("/").replace("/", "-")

    def reader(r):
        try:
            barrier.wait()
            client = stacks[0].mnembook
            store = stacks[0].book_store("BK")
            while not stop.is_set():
                root = client.channel_custodian_metadata(CID)
                if not root:
                    continue
                observed.add(root)
                assert root in set(client.list_arikuris(CID))
                dict(walk_leaves(store, root))                             # fully resolvable, always
        except Exception as e:  # noqa: BLE001
            errors.append(f"reader {r}: {type(e).__name__}: {e}")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(WRITERS)] + \
              [threading.Thread(target=reader, args=(r,)) for r in range(READERS)]
    for t in threads:
        t.start()
    for t in threads[:WRITERS]:
        t.join(timeout=300)
    stop.set()
    for t in threads[WRITERS:]:
        t.join(timeout=300)
    assert errors == [], f"seed {hex(seed)}: {errors}"

    # ---- the oracle ------------------------------------------------------------------------------
    store = stacks[0].book_store("BK")
    final = fake.custodian_metadata[CID]

    # 1 · valid CAS chain — asserted against the TRUE on-chain history (`cas_history`, every successful
    # CAS in block order), then against the yObj audit trail (`previous_commit_kuri` links), and finally
    # that the two AGREE: the walked chain IS the CAS thread, commit for commit. A divergence means a
    # posted commit's yObj links fork off the real history — the audit trail lying about the state.
    history = fake.cas_history[CID]
    for (f0, t0, _c0, _s0), (f1, _t1, _c1, _s1) in zip(history, history[1:]):
        assert f1 == t0, f"seed {hex(seed)}: the chain accepted a non-chained CAS (fake broken?)"
    walked = list(walk_commit_chain(store, fake.latest_commit[CID]))

    def _dump():                                                        # rich diagnosis on any break
        yobj = "\n".join(
            f"  seq={doc['seq']:3d} from={str(doc.get('from_root_kuri'))[:18]:18} "
            f"to={doc['root_kuri'][:18]} docs={[d.get('path') for d in doc.get('documents', [])]}"
            for _k, doc in walked)
        cas = "\n".join(f"  {i:3d} {s:4} from={str(f)[:18]:18} to={t[:18]} commit={c[:18]}"
                        for i, (f, t, c, s) in enumerate(history))
        return f"yObj-walked chain (newest first):\n{yobj}\nTRUE CAS history (oldest first):\n{cas}"

    thread = [c for _f, _t, c, _s in history]                           # the true commit thread, in order
    walked_kuris = [k for k, _doc in walked]
    assert walked_kuris == list(reversed(thread)), \
        f"seed {hex(seed)}: the yObj audit trail diverges from the true CAS thread\n{_dump()}"
    seqs = [doc["seq"] for _k, doc in walked]
    assert seqs == list(range(len(walked) - 1, -1, -1)), \
        f"seed {hex(seed)}: broken seq chain {seqs}\n{_dump()}"
    for (_k, newer), (_ok, older) in zip(walked, walked[1:]):
        assert newer["from_root_kuri"] == older["root_kuri"], \
            f"seed {hex(seed)}: forked CAS chain at seq {newer['seq']}\n{_dump()}"
    assert walked[-1][1].get("from_root_kuri") in (None, ""), f"seed {hex(seed)}:\n{_dump()}"

    # 2 · no lost write: everything the model landed is reachable from the final root
    leaves = set(dict(walk_leaves(store, final)))
    missing = set(landed) - leaves
    assert missing == set(), f"seed {hex(seed)}: landed writes NOT reachable: {sorted(missing)}"

    # 3 · no orphan: nothing the final root references is absent from the store
    assert _verify_present(store, final) == set(), f"seed {hex(seed)}: orphaned kuris under the root"

    # 4 · the chain tracks state: promised manifest fully attested; readers only ever saw chain states
    assert stacks[0].reconcile("BK", CID) == set(), f"seed {hex(seed)}: reconcile found gaps"
    chain_states = {doc["root_kuri"] for _k, doc in walked}
    assert observed <= chain_states, f"seed {hex(seed)}: a reader saw an off-chain root"
    assert observed, f"seed {hex(seed)}: the readers never raced the writers"
