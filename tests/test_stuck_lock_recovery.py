"""C10: stuck-commit-lock recovery. The normal commit path best-effort releases the lock on any failure,
but if an actant DIES between taking the lock and releasing it the channel's commit thread stays wedged.
`force_release_commit_lock` is the Root/sudo recovery — gated like any signed extrinsic (manual mode needs
the operator's approval; it's never auto-fired)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from mnembook.client import ApprovalDenied, ChainError, MnembookClient  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402


def _channel_with_two_actants():
    chain = MetariumFake()
    client = MnembookClient(chain)
    cid = client.create_channel("op", signer="op")
    client.add_actant(cid, "alice", signer="op")
    client.add_actant(cid, "bob", signer="op")
    return chain, client, cid


def test_force_release_frees_a_stuck_lock_so_the_next_writer_proceeds():
    chain, client, cid = _channel_with_two_actants()
    client.request_commit_lock(cid, signer="alice")        # alice takes it...
    # ...alice's process dies here — the lock is never released
    with pytest.raises(ChainError):                        # bob is wedged: AlreadyLocked
        client.request_commit_lock(cid, signer="bob")
    client.force_release_commit_lock(cid, "alice", signer="sudo")   # operator's Root recovery
    client.request_commit_lock(cid, signer="bob")          # the thread is free again
    assert chain.locked_by[cid] == "bob"


def test_force_release_is_recorded_as_a_sudo_call_in_the_audit():
    chain, client, cid = _channel_with_two_actants()
    client.request_commit_lock(cid, signer="alice")
    client.force_release_commit_lock(cid, "alice", signer="sudo")
    assert client.audit[-1]["call"] == "Sudo.sudo:force_release_channel_custodian_metadata_commit_thread_lock"
    assert client.audit[-1]["params"]["channel_id"] == cid


def test_force_release_rejects_an_unknown_channel():
    client = MnembookClient(MetariumFake())
    with pytest.raises(ChainError):
        client.force_release_commit_lock(999, "alice", signer="sudo")


def test_force_release_needs_approval_in_manual_mode():
    """A sudo recovery is never auto-fired: in manual mode with no approval it raises ApprovalDenied."""
    chain = MetariumFake()
    cid = MnembookClient(chain).create_channel("op", signer="op")
    manual = MnembookClient(chain, auto_sign=False, approver=lambda *_: False)
    with pytest.raises(ApprovalDenied):
        manual.force_release_commit_lock(cid, "alice", signer="sudo")
    # and it goes through once the operator approves
    approved = MnembookClient(chain, auto_sign=False, approver=lambda *_: True)
    approved.force_release_commit_lock(cid, "alice", signer="sudo")
