"""The `session` checkpoint — the ONE small resumability leaf a session earns in the operator's principal
book (docs/naming-and-taxonomy.md §2). Builder shape + closed status vocab, one-leaf-overwritten, and the
define/file/list round-trip through a real TreeBook."""
import pytest

from content import session
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()),
                    channel_id=1, book_uuid="PRINCIPAL"), generate_key()


def test_build_session_shape_and_transcript_pointer():
    s = session.build_session("sess-1", status="waiting", surface="cloud", binding="proj:filmco",
                              transcript={"ypath": "/conversations/x.yobj", "kuri": "kuri:t", "as_of": "2026-07-18"},
                              waiting_on="user reply", resume={"cursor": 42})
    assert s["ytype"] == session.SESSION_YTYPE and s["uuid"] == "sess-1" and s["status"] == "waiting"
    assert s["transcript"] == {"ypath": "/conversations/x.yobj", "kuri": "kuri:t", "as_of": "2026-07-18"}
    assert s["resume"] == {"cursor": 42} and s["surface"] == "cloud" and s["binding"] == "proj:filmco"


def test_build_session_requires_uuid_and_guards_status_and_resume():
    with pytest.raises(ValueError, match="session_uuid"):
        session.build_session("", status="active")
    with pytest.raises(ValueError, match="status="):
        session.build_session("s", status="paused")
    with pytest.raises(ValueError, match="resume"):
        session.build_session("s", status="active", resume="not-a-dict")
    # a minimal active session (status only) is legal
    assert session.build_session("s", status="active")["status"] == "active"


def test_session_save_overwrites_one_leaf_and_list_filters_closed(tmp_path):
    book, key = _book(tmp_path)
    session.save_session(book, session.build_session("A", status="active"), key=key, signer="s")
    # overwrite the SAME leaf as the session advances — not a new record
    session.save_session(book, session.build_session("A", status="waiting", waiting_on="input"),
                         key=key, signer="s")
    session.save_session(book, session.build_session("B", status="closed"), key=key, signer="s")
    all_sessions = session.list_sessions(book, key=key)
    assert {s["uuid"]: s["status"] for s in all_sessions} == {"A": "waiting", "B": "closed"}
    assert session.get_session(book, "A", key=key)["waiting_on"] == "input"
    # closed is a prunable tombstone — excluded when include_closed=False
    resumable = session.list_sessions(book, key=key, include_closed=False)
    assert [s["uuid"] for s in resumable] == ["A"]


def test_save_session_wall_rejects_tampered_status(tmp_path):
    book, key = _book(tmp_path)
    s = session.build_session("C", status="active")
    s["status"] = "totally-real"           # tampered after build — the save-time wall catches it
    with pytest.raises(ValueError):
        session.save_session(book, s, key=key, signer="s")
