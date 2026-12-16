import pytest

from peer_manager.admission import GrantBasis
from peer_manager.allowlist import ReservedPeerStore


def test_grant_then_listed():
    s = ReservedPeerStore()
    s.grant("12D3A", "5Scribe", GrantBasis.SCRIBE, granted_by="peer-manager")
    assert s.is_granted("12D3A")
    assert "12D3A" in s
    assert s.peer_ids() == ["12D3A"]
    assert len(s) == 1


def test_grant_is_idempotent():
    s = ReservedPeerStore()
    s.grant("12D3A", "5Scribe", GrantBasis.SCRIBE, granted_by="pm")
    s.grant("12D3A", "5Scribe", GrantBasis.SCRIBE, granted_by="pm", reason="re-grant")
    assert len(s) == 1
    assert s.get("12D3A").reason == "re-grant"


def test_revoke_removes_and_is_noop_second_time():
    s = ReservedPeerStore()
    s.grant("12D3A", "5Scribe", GrantBasis.SCRIBE, granted_by="pm")
    assert s.revoke("12D3A") is True
    assert not s.is_granted("12D3A")
    assert s.revoke("12D3A") is False


def test_peer_ids_sorted_for_determinism():
    s = ReservedPeerStore()
    for p in ["12D3C", "12D3A", "12D3B"]:
        s.grant(p, "5Addr", GrantBasis.OOB, granted_by="operator")
    assert s.peer_ids() == ["12D3A", "12D3B", "12D3C"]


def test_grant_requires_peer_id():
    s = ReservedPeerStore()
    with pytest.raises(ValueError):
        s.grant("  ", "5Addr", GrantBasis.SCRIBE, granted_by="pm")


def test_basis_accepts_enum_or_str():
    s = ReservedPeerStore()
    entry = s.grant("12D3A", "5Addr", "scribe", granted_by="pm")
    assert entry.basis is GrantBasis.SCRIBE


def test_entry_carries_grant_metadata():
    s = ReservedPeerStore()
    entry = s.grant("12D3A", "5Addr", GrantBasis.NEWCOMER, granted_by="alice", reason="referral ok", at="2026-06-24T00:00:00Z")
    assert entry.address == "5Addr"
    assert entry.granted_by == "alice"
    assert entry.granted_at == "2026-06-24T00:00:00Z"
