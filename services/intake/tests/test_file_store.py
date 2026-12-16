"""The intake's FileStore (an arann archive's own intake, L1): GcsStore's layout in an owner-only folder."""
import os
import stat

from intake.store import FileStore


def test_requests_responses_and_tokens_round_trip_owner_only(tmp_path):
    st = FileStore(str(tmp_path / "intake"))
    st.put_request("home", {"uuid": "u1", "status": "pending", "created_at": "2026-12-03T00:00:00Z"})
    st.put_token("tok", "home", "u1")
    assert st.get_request("home", "u1")["status"] == "pending"
    assert [r["uuid"] for r in st.list_pending("home")] == ["u1"]
    assert st.resolve_token("tok") == ("home", "u1")
    st.put_response("home", {"request_uuid": "u1", "status": "accepted"})
    assert st.list_pending("home") == [] and st.get_response("home", "u1")["status"] == "accepted"
    for d, dirs, files in os.walk(tmp_path / "intake"):
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
        for f in files:
            assert stat.S_IMODE(os.stat(os.path.join(d, f)).st_mode) == 0o600


def test_create_if_absent_claims_have_one_winner(tmp_path):
    st = FileStore(str(tmp_path / "intake"))
    assert st.claim_nonce("home", "5Addr", "n1") is True
    assert st.claim_nonce("home", "5Addr", "n1") is False
    assert st.claim_invite_use("home", "inv", "u1") == "u1"
    assert st.claim_invite_use("home", "inv", "u2") == "u1"


def test_a_name_cannot_leave_the_folder(tmp_path):
    import pytest
    st = FileStore(str(tmp_path / "intake"))
    with pytest.raises(ValueError):
        st.get_request("home", "../../escape")
