"""`freshen_verdict` — the ONE judgement both freshens (`Databook._ensure_current`, `Stack._book`) use to decide
whether a process's own projection is a stale copy the chain root should replace.

Positive evidence only: the local root in the chain's anchored history (judged by a walk), or a rewound thread
under a head this process observed (judged by seq). The "own work" shortcut needs PROVENANCE — a root this
process wrote through a `TreeBook` write (`note_local_write`), never a root it read from its repository.
Everything it cannot judge keeps the projection, logged, and is never remembered.
"""
import json
import logging

import pytest

from content.commit_root import (ProjectionConflict, freshen_lock, freshen_memo, freshen_verdict, note_load,
                                 note_local_write)


class _Store:
    def __init__(self):
        self.blobs, self.gets = {}, 0
        self.fail = False

    def get(self, kuri):
        self.gets += 1
        if self.fail:
            raise OSError("503 from the bucket")
        return self.blobs[kuri]


class _Chain:
    def __init__(self):
        self.head = self.root = None
        self.reads: list = []

    def channel_commit_head(self, channel_id):
        self.reads.append("head")
        return self.head

    def channel_custodian_metadata(self, channel_id):
        self.reads.append("root")
        return self.root


class _Repo:
    """Any object the memo can live on (the freshen keeps it on the lookup-path repository)."""


def _put(store, c):
    kuri = f"commit-{len(store.blobs)}"
    store.blobs[kuri] = json.dumps(c).encode()
    return kuri


def _anchor(chain, store, root, *, prev=None):
    """Land a real commit for `root` chained off `prev` (default: the current head)."""
    prev = chain.head if prev is None else prev
    seq = json.loads(store.blobs[prev])["seq"] + 1 if prev else 0
    c = {"seq": seq, "root_kuri": root}
    if prev:
        c["previous_commit_kuri"] = prev
        c["from_root_kuri"] = json.loads(store.blobs[prev])["root_kuri"]
    chain.head, chain.root = _put(store, c), root
    return chain.head


def _history(roots):
    chain, store = _Chain(), _Store()
    for r in roots:
        _anchor(chain, store, r)
    return chain, store


def _judge(chain, store, local, repo=None, **kw):
    return freshen_verdict(chain, 1, store, local, memo=freshen_memo(repo), memo_key="BK", **kw)


def test_the_head_is_read_before_the_root():
    chain, store = _history(["R0", "R1"])
    _judge(chain, store, "R1")
    assert chain.reads == ["head", "root"]


def test_an_anchored_root_the_chain_moved_on_from_is_behind():
    chain, store = _history(["R0", "R1", "R2"])
    assert _judge(chain, store, "R1") == ("R2", True)
    assert _judge(chain, store, "R0") == ("R2", True)


def test_a_forward_revert_to_an_older_identical_root_still_wins():
    chain, store = _history(["R1", "R2", "R1"])
    assert _judge(chain, store, "R2") == ("R1", True)


def test_a_root_the_chain_never_anchored_is_kept():
    chain, store = _history(["R0", "R1"])
    assert _judge(chain, store, "LOCAL") == ("R1", False)


def test_equal_or_missing_local_root_is_not_behind():
    chain, store = _history(["R0"])
    assert _judge(chain, store, "R0") == ("R0", False)
    assert _judge(chain, store, None) == ("R0", False)


# ---- own work needs PROVENANCE ----------------------------------------------------------------------------

def test_own_write_back_to_an_older_anchored_root_is_kept_while_the_head_is_unmoved():
    """Reverse ABA: a local, unanchored unfile lands byte-identically on R1, which IS in the history. This
    process WROTE it (provenance) and the head has not moved since — kept, with no walk."""
    chain, store = _history(["R1", "R2"])
    repo = _Repo()
    assert _judge(chain, store, "R2", repo) == ("R2", False)        # observe the head
    note_local_write(repo, "BK", "R1")                              # the TreeBook unfile
    store.gets = 0
    assert _judge(chain, store, "R1", repo) == ("R2", False)
    assert store.gets == 0


def test_a_root_read_from_the_repository_is_judged_not_trusted():
    """B1 (#909 review): a thread read the projection (R1) before another thread reloaded R2; with the head
    unchanged, a position-based "own work" rule called the stale R1 our work and loaded it back. Without
    provenance it is walked — and found."""
    chain, store = _history(["R1", "R2"])
    repo = _Repo()
    assert _judge(chain, store, "R2", repo) == ("R2", False)        # the other thread's view
    assert _judge(chain, store, "R1", repo) == ("R2", True)         # the stale reader: judged → behind
    _anchor(chain, store, "R3")
    assert _judge(chain, store, "R1", repo) == ("R3", True)         # and stays judged after a new anchor


def test_a_load_ends_provenance_but_resuming_our_own_write_keeps_it():
    chain, store = _history(["R1", "R2"])
    repo = _Repo()
    _judge(chain, store, "R2", repo)
    note_local_write(repo, "BK", "R1")
    note_load(repo, "BK", "R1")                                     # a later session resumes OUR write
    assert _judge(chain, store, "R1", repo) == ("R2", False)
    note_load(repo, "BK", "R2")                                     # loading anything else ends it
    assert _judge(chain, store, "R1", repo) == ("R2", True)


def test_own_work_after_the_head_moved_walks_only_the_new_commits():
    """R4 (#909 review): the local root moves (own writes) while the head moves (another writer). Only the
    commits since our write are walked — not the whole 40-commit history."""
    chain, store = _history([f"R{i}" for i in range(40)])
    repo = _Repo()
    _judge(chain, store, "R39", repo)
    for i in range(5):
        note_local_write(repo, "BK", f"MINE{i}")
        _anchor(chain, store, f"S{i}")
        store.gets = 0
        assert _judge(chain, store, f"MINE{i}", repo) == (f"S{i}", False)
        assert store.gets <= 3, store.gets


def test_own_work_that_got_anchored_and_passed_is_behind():
    chain, store = _history(["R0"])
    repo = _Repo()
    _judge(chain, store, "R0", repo)
    note_local_write(repo, "BK", "MINE")
    _anchor(chain, store, "MINE")                                   # our root anchored...
    _anchor(chain, store, "NEXT")                                   # ...and moved past by someone else
    assert _judge(chain, store, "MINE", repo) == ("NEXT", True)


# ---- rewinds: positive seq evidence on the STABLE head ----------------------------------------------------

def test_a_rewound_thread_replaces_the_local_root():
    chain, store = _history(["R0", "R1"])
    old_head = chain.head
    _anchor(chain, store, "BAD")
    repo = _Repo()
    assert _judge(chain, store, "BAD", repo) == ("BAD", False)
    chain.head, chain.root = old_head, "R1"                         # the head-rewinding revert
    assert _judge(chain, store, "BAD", repo) == ("R1", True)


def test_a_rewind_followed_by_new_commits_is_still_a_rewind():
    """After a revert the next commits re-use the abandoned seqs (and pass them)."""
    chain, store = _history(["R0", "R1"])
    old_head = chain.head
    _anchor(chain, store, "BAD")
    repo = _Repo()
    _judge(chain, store, "BAD", repo)
    chain.head, chain.root = old_head, "R1"
    _anchor(chain, store, "N1")
    _anchor(chain, store, "N2")                                     # seq now ABOVE the abandoned one
    assert _judge(chain, store, "BAD", repo) == ("N2", True)


def test_a_rewind_on_a_long_history_costs_a_couple_of_reads():
    """M1 (#909 review): the walk-to-genesis rewind check hit the bound on a long book and kept the
    abandoned root. The seq comparison needs no walk at all."""
    chain, store = _history([f"R{i}" for i in range(300)])
    old_head = chain.head
    _anchor(chain, store, "BAD")
    repo = _Repo()
    _judge(chain, store, "BAD", repo)
    chain.head, chain.root = old_head, "R299"
    store.gets = 0
    assert _judge(chain, store, "BAD", repo) == ("R299", True)
    assert store.gets <= 2


def test_a_split_intermediate_head_is_not_mistaken_for_a_rewind():
    """B2 (#909 review): a crashed split leaves a no-op intermediate I1 (root == from_root) as the raw head;
    the next real commit chains off the STABLE head, so I1 leaves the thread. Observed raw, that looked like
    a rewind and dropped filed-not-anchored work. The observation is the stable head."""
    chain, store = _history(["R0", "R1"])
    stable = chain.head
    i1 = _put(store, {"seq": 2, "root_kuri": "R1", "from_root_kuri": "R1", "previous_commit_kuri": stable})
    chain.head = i1
    repo = _Repo()
    _judge(chain, store, "R1", repo)                                # observe (normalised to `stable`)
    note_local_write(repo, "BK", "MINE")
    _anchor(chain, store, "R2", prev=stable)                        # chains off the stable head, skips I1
    assert _judge(chain, store, "MINE", repo) == ("R2", False)


def test_a_forward_commit_with_a_fallback_seq_is_not_a_rewind():
    """F1 (#909 round 3): writers that cannot read the head commit fall back to seq 0. The commit still
    DESCENDS from the observed head; structure, not seq, decides."""
    chain, store = _history(["R0", "R1", "R2"])
    repo = _Repo()
    _judge(chain, store, "R2", repo)
    note_local_write(repo, "BK", "MINE")
    prev = chain.head
    chain.head = _put(store, {"seq": 0, "root_kuri": "R3", "from_root_kuri": "R2", "previous_commit_kuri": prev})
    chain.root = "R3"
    assert _judge(chain, store, "MINE", repo) == ("R3", False)
    _anchor(chain, store, "R4")                                     # buried under a normal commit
    assert _judge(chain, store, "MINE", repo) == ("R4", False)


def test_a_rewind_is_found_by_structure_even_when_seqs_say_nothing():
    chain, store = _history(["R0", "R1"])
    old_head = chain.head
    bad = _put(store, {"seq": 0, "root_kuri": "BAD", "from_root_kuri": "R1", "previous_commit_kuri": old_head})
    chain.head, chain.root = bad, "BAD"
    repo = _Repo()
    _judge(chain, store, "BAD", repo)
    chain.head, chain.root = old_head, "R1"                         # revert to the (proper) ancestor
    assert _judge(chain, store, "BAD", repo) == ("R1", True)


def test_a_rewind_under_our_own_unanchored_work_refuses_and_changes_nothing():
    """F2/F3: one read cannot tell a revert from a lagging node. Our own work is neither dropped nor kept to be
    anchored back over a revert — the freshen raises, and the observation is left as it was."""
    chain, store = _history(["R0", "R1"])
    old_head = chain.head
    _anchor(chain, store, "R2")
    repo = _Repo()
    _judge(chain, store, "R2", repo)
    observed = freshen_memo(repo)[("obs", "BK")]
    note_local_write(repo, "BK", "MINE")
    new_head = chain.head
    chain.head, chain.root = old_head, "R1"
    with pytest.raises(ProjectionConflict) as exc:
        _judge(chain, store, "MINE", repo)
    assert exc.value.local_root == "MINE" and exc.value.chain_root == "R1"
    assert freshen_memo(repo)[("obs", "BK")] == observed
    chain.head, chain.root = new_head, "R2"                         # the node catches up
    assert _judge(chain, store, "MINE", repo) == ("R2", False)


# ---- cannot judge: logged, kept, never remembered; the bound IS remembered ------------------------------

def test_cannot_judge_keeps_the_projection_logs_and_is_not_remembered(caplog):
    chain, store = _history(["R0", "R1"])
    repo = _Repo()
    store.fail = True
    with caplog.at_level(logging.WARNING):
        assert _judge(chain, store, "R0", repo) == ("R1", False)
    assert "unreadable" in caplog.text
    assert ("v", "BK") not in freshen_memo(repo)
    store.fail = False
    assert _judge(chain, store, "R0", repo) == ("R1", True)


def test_a_missing_head_is_logged(caplog):
    chain, store = _history(["R0"])
    chain.head = None
    with caplog.at_level(logging.WARNING):
        assert _judge(chain, store, "LOCAL") == ("R0", False)
    assert "no readable commit head" in caplog.text


def test_the_bound_is_logged_once_and_remembered(caplog):
    """M2 (#909 review): a bound result was never remembered, so a long book walked to the bound and logged
    on EVERY open. Now the bound verdict is kept for that (local root, head)."""
    chain, store = _history([f"R{i}" for i in range(10)])
    repo = _Repo()
    with caplog.at_level(logging.WARNING):
        assert _judge(chain, store, "PENDING", repo, max_commits=3) == ("R9", False)
        store.gets = 0
        caplog.clear()
        assert _judge(chain, store, "PENDING", repo, max_commits=3) == ("R9", False)
    assert store.gets <= 1 and "cannot judge" not in caplog.text


def test_a_walk_resumes_from_the_last_verdict():
    chain, store = _history([f"R{i}" for i in range(40)])
    repo = _Repo()
    assert _judge(chain, store, "PENDING", repo) == ("R39", False)
    _anchor(chain, store, "R40")
    store.gets = 0
    assert _judge(chain, store, "PENDING", repo) == ("R40", False)
    assert store.gets <= 2


def test_the_memo_and_lock_live_on_the_repository():
    repo = _Repo()
    assert freshen_memo(repo) is freshen_memo(repo) is repo._mnem_freshen_memo
    assert freshen_memo(None) is None
    with freshen_lock(repo, "BK"):
        with freshen_lock(repo, "BK"):                              # re-entrant
            pass


# ---- #909 round 4: anchored work is not unanchored work; a failed read never erases rewind evidence -----

class _FlakyStore(_Store):
    def __init__(self):
        super().__init__()
        self.missing: set = set()

    def get(self, kuri):
        if kuri in self.missing:
            self.gets += 1
            raise OSError("404 (transient)")
        return super().get(kuri)


def _flaky_history(n):
    chain, store = _Chain(), _FlakyStore()
    heads = [_anchor(chain, store, f"R{i}") for i in range(n)]
    return chain, store, heads


def _rewind_to(chain, store, head):
    chain.head, chain.root = head, json.loads(store.blobs[head])["root_kuri"]


def test_our_ANCHORED_work_reverted_is_followed_not_refused():
    """L9 (B1, #909 round 4): provenance meant "the last root I wrote", not "unanchored". Once our write is the
    chain root it is anchored — a revert of it is followed like any other, never a ProjectionConflict (which
    raised on every read until restart — a 502 on every inventory tool of that toolbox instance)."""
    chain, store = _history(["R0", "R1", "R2"])
    repo = _Repo()
    base = chain.head
    _judge(chain, store, "R2", repo)
    note_local_write(repo, "BK", "W")
    _anchor(chain, store, "W")                                      # our write, anchored (by anyone)
    assert _judge(chain, store, "W", repo) == ("W", False)          # in sync → provenance ends
    _rewind_to(chain, store, base)                                  # the custodian reverts it
    assert _judge(chain, store, "W", repo) == ("R2", True)


def test_note_anchored_ends_provenance_and_observes_the_landed_commit():
    from content.commit_root import note_anchored
    chain, store = _history(["R0", "R1"])
    repo = _Repo()
    base = chain.head
    _judge(chain, store, "R1", repo)
    note_local_write(repo, "BK", "W")
    landed = _anchor(chain, store, "W")
    note_anchored(repo, "BK", "W", landed)                          # the landed-anchor hook, no read between
    assert ("prov", "BK") not in freshen_memo(repo)
    assert freshen_memo(repo)[("obs", "BK")] == (landed,)
    _rewind_to(chain, store, base)
    assert _judge(chain, store, "W", repo) == ("R1", True)


def test_a_transient_read_failure_during_the_rewind_check_keeps_the_evidence():
    """L6b (M1): one failed commit read while checking for a rewind used to move the observation to the new
    head anyway — and the process then NEVER followed the revert."""
    chain, store, heads = _flaky_history(10)
    repo = _Repo()
    assert _judge(chain, store, "R9", repo) == ("R9", False)
    _rewind_to(chain, store, heads[5])
    store.missing.add(heads[8])
    assert _judge(chain, store, "R9", repo) == ("R5", False)        # cannot judge: kept, evidence kept
    store.missing.clear()
    assert _judge(chain, store, "R9", repo) == ("R5", True)         # the next read follows the revert


def test_a_transient_read_failure_does_not_let_our_work_slip_past_a_revert():
    """L6c: the same with our own unanchored work — after the failed read it must still refuse, not keep the
    work silently (whose next anchor would carry the reverted content back)."""
    chain, store, heads = _flaky_history(10)
    repo = _Repo()
    _judge(chain, store, "R9", repo)
    note_local_write(repo, "BK", "MINE")
    _rewind_to(chain, store, heads[5])
    store.missing.add(heads[8])
    assert _judge(chain, store, "MINE", repo) == ("R5", False)
    store.missing.clear()
    with pytest.raises(ProjectionConflict):
        _judge(chain, store, "MINE", repo)


def test_a_head_thread_read_to_genesis_without_the_observed_head_is_a_rewind():
    """L1: the answer is known — every read succeeded and the head's whole thread lacks the observed head
    (a re-genesis, or a revert deeper than the walk bound) — so it is a rewind, not "cannot judge"."""
    chain, store = _history(["A0", "A1", "A2"])
    repo = _Repo()
    _judge(chain, store, "A2", repo)
    other = _Chain()
    for r in ("B0", "B1", "B2"):
        _anchor(other, store, r)
    chain.head, chain.root = other.head, other.root                 # an unrelated thread
    assert _judge(chain, store, "A2", repo) == ("B2", True)


def test_a_deep_revert_under_our_own_work_refuses():
    """L3b: a revert far below the observed head, with our unanchored work on top — refused, not kept."""
    chain, store = _history([f"R{i}" for i in range(300)])
    repo = _Repo()
    _judge(chain, store, "R299", repo)
    note_local_write(repo, "BK", "MINE")
    target = "commit-10"
    _rewind_to(chain, store, target)
    with pytest.raises(ProjectionConflict):
        _judge(chain, store, "MINE", repo)
