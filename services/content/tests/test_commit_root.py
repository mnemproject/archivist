"""Unit tests for the shared single-commit tail (`content.commit_root`) — the policy-aware chain
sequence every anchor path now funnels through (Stack's, and `physical.inventory.PrincipalBook.anchor`).

Chain-free: a dict-backed fake stands in for the chain client, so these exercise the tier ROUTING
(Minimal / batch / legacy-locked / single-committer) directly, without `mnembook`."""
import pytest

from content.commit_root import commit_root


class FakeChain:
    """A minimal chain client covering the commit-tail surface, parameterized by policy tier."""

    def __init__(self, *, granularity="AdHoc", supports_batch=True, committer=None, root=""):
        self._granularity = granularity
        self._supports_batch = supports_batch
        self._committer = committer
        self.root = root
        self.head = None
        self.size = 0
        self.arikuris: list[str] = []
        self.lock_count = 0
        self.locked = False
        self.plain_calls: list[tuple] = []      # update_custodian_metadata
        self.batch_calls: list[tuple] = []       # update_custodian_metadata_with_arikuris

    # --- policy probes ---
    def channel_commit_policy(self, _cid):
        return {"granularity": self._granularity, "authorized_committer": self._committer,
                "max_anchor_lag": None}

    def supports_batch_commit(self):
        return self._supports_batch

    # --- arikuri surface ---
    def add_arikuri(self, kuri, channel_id, *, signer, idempotent=False):
        if idempotent and kuri in self.arikuris:
            return f"r:{kuri}"
        self.arikuris.append(kuri)
        return f"r:{kuri}"

    def has_arikuri(self, kuri, _cid):
        return kuri in self.arikuris

    # --- lock surface (legacy path only) ---
    def request_commit_lock(self, _cid, *, signer):
        assert not self.locked, "double lock"
        self.locked = True
        self.lock_count += 1

    def release_commit_lock(self, _cid, *, signer):
        self.locked = False

    # --- CAS surface ---
    def update_custodian_metadata(self, _cid, *, from_kuri, to_kuri, commit_kuri,
                                  commit_receipt=None, commit_size=0, release_lock=False, signer=None):
        assert from_kuri == (self.root or ""), "stale CAS base"
        self.plain_calls.append((from_kuri, to_kuri, commit_kuri))
        self.root, self.head, self.size = to_kuri, commit_kuri, commit_size
        if release_lock:
            self.locked = False

    def update_custodian_metadata_with_arikuris(self, _cid, *, from_kuri, to_kuri, commit_kuri,
                                                arikuris, commit_size=0, release_lock=False, signer=None):
        assert from_kuri == (self.root or ""), "stale CAS base"
        self.batch_calls.append((from_kuri, to_kuri, commit_kuri, tuple(arikuris)))
        for k in arikuris:
            if k not in self.arikuris:
                self.arikuris.append(k)
        self.root, self.head, self.size = to_kuri, commit_kuri, commit_size


def _commit(chain, **kw):
    defaults = dict(from_root=chain.root, to_root="ROOT2", commit_kuri="C1", commit_size=10,
                    signer="me", leaf_kuris=("L1", "L2"))
    defaults.update(kw)
    return commit_root(chain, 4, **defaults)


def test_minimal_is_one_lock_free_plain_extrinsic():
    chain = FakeChain(granularity="Minimal")
    _commit(chain)
    assert len(chain.plain_calls) == 1 and chain.batch_calls == []     # ONE update_custodian_metadata
    assert chain.plain_calls[0] == ("", "ROOT2", "C1")
    assert chain.lock_count == 0 and not chain.locked                  # no lock ever taken
    assert chain.arikuris == []                                        # Minimal attests no leaves


def test_minimal_refuses_riders():
    chain = FakeChain(granularity="Minimal")
    with pytest.raises(RuntimeError, match="commit\\+root-only"):
        _commit(chain, riders=("R1",))


def test_batch_is_one_lock_free_extrinsic_carrying_the_leaves():
    chain = FakeChain(granularity="AdHoc", supports_batch=True)
    _commit(chain, leaf_kuris=("L1", "L2"), folder_kuris=("F1",))
    assert len(chain.batch_calls) == 1 and chain.plain_calls == []      # ONE batch extrinsic
    frm, to, commit, arikuris = chain.batch_calls[0]
    assert (frm, to, commit) == ("", "ROOT2", "C1")
    assert set(("L1", "L2")).issubset(set(arikuris))                    # leaves ride the commit
    assert "F1" not in arikuris                                         # folders ride on Detailed only
    assert chain.lock_count == 0 and not chain.locked                   # no lock


def test_detailed_batch_also_carries_folder_kuris():
    chain = FakeChain(granularity="Detailed", supports_batch=True)
    _commit(chain, leaf_kuris=("L1",), folder_kuris=("F1", "F2"))
    _frm, _to, _commit_kuri, arikuris = chain.batch_calls[0]
    assert {"L1", "F1", "F2"}.issubset(set(arikuris))                   # folders attested on Detailed


def test_single_committer_gate_fails_fast_for_a_non_committer():
    chain = FakeChain(granularity="AdHoc", committer="ALICE")
    with pytest.raises(RuntimeError, match="single-committer"):
        _commit(chain, signer="BOB")
    assert chain.plain_calls == [] and chain.batch_calls == []          # nothing landed
    # the authorized committer sails through
    _commit(chain, signer="ALICE")
    assert len(chain.batch_calls) == 1


def test_legacy_locked_path_files_then_verifies_then_cas():
    chain = FakeChain(granularity="AdHoc", supports_batch=False)
    _commit(chain, leaf_kuris=("L1", "L2"))
    assert chain.lock_count == 1 and not chain.locked                   # lock taken AND released
    assert {"L1", "L2", "C1", "ROOT2"}.issubset(set(chain.arikuris))    # leaves+commit+root attested
    assert len(chain.plain_calls) == 1                                  # closed with a CAS


def test_legacy_path_is_idempotent_on_re_drive():
    chain = FakeChain(granularity="AdHoc", supports_batch=False)
    _commit(chain, leaf_kuris=("L1",))
    n_after_first = len(chain.arikuris)
    # a crash-recovery re-drive re-files the SAME content-addressed kuris — no duplicates accrue
    chain.root = ""                                                     # pretend the CAS didn't land
    _commit(chain, leaf_kuris=("L1",))
    assert len(chain.arikuris) == n_after_first                         # ArikuriAlreadyAdded tolerated
