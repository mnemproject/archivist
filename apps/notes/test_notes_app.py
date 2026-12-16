"""The notes app end-to-end: a create_note intent through the §4 gate → the runtime's actant write files a
real `note` into the data book → read it back. Proves an app forked onto the runtime actually stores content.
"""
import os
import sys

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient   # noqa: E402

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for svc in ("app-runtime", "content", "physical"):
    sys.path.insert(0, os.path.join(_REPO, "services", svc))

from notes_app import NOTE_YTYPE, build_notes_service, make_notes_write, note_shard_path   # noqa: E402

from app_runtime.gate import Authn   # noqa: E402
from app_runtime.nonce import InMemoryNonceStore   # noqa: E402
from content.archiver import Archiver   # noqa: E402
from content.crypto import generate_key   # noqa: E402
from content.store import ContentStore, LocalDirBackend   # noqa: E402
from content.tree import canonical_json   # noqa: E402
from content.treebook import TreeBook   # noqa: E402
from physical.app_runtime import build_app_runtime   # noqa: E402

RUNTIME = "5Runtime000000000000000000000000000000000000000000"
DATA_UUID = "notes-data-uuid"
CODE = {"book_uuid": "notes-code", "channel_id": 11, "branch": "main"}


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer): pass
    def upload(self, *a, **k): pass
    def list_arikuris(self, channel_id): return []


def _data_book(tmp_path):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(str(tmp_path))), FakeMnembook()),
                    channel_id=12, book_uuid=DATA_UUID)


def _cfg():
    return build_app_runtime("notes", RUNTIME, CODE, owner="5Owner", trusted_publishers=["5Pub"],
                             environments={"testnet": {
                                 "data_books": [{"book_uuid": DATA_UUID, "channel_id": 12}],
                                 "status": "running", "ingress": "public"}})


def _service(tmp_path):
    book, key = _data_book(tmp_path), generate_key()
    # a fake api-lane authenticate: the sentinel credential {"ok": True} proves caller "5Reader"
    authenticate = lambda cred, intent: Authn("5Reader", intent.nonce) if cred == {"ok": True} else None  # noqa: E731
    app = build_notes_service(
        _cfg(), "testnet", data_book=book, key=key, signer=RUNTIME, data_book_uuid=DATA_UUID,
        authenticate=authenticate, is_actant=lambda b, a: b == DATA_UUID and a == RUNTIME,
        nonce_store=InMemoryNonceStore(ttl_seconds=300),
        now_ts_fn=lambda: 1000, now_iso_fn=lambda: "2026-07-08T00:30:00Z",
        build_credential=lambda d: d)
    return app, book, key


def _body(body="hello world", nonce="n1", title=None):
    params = {"body": body}
    if title is not None:
        params["title"] = title
    return {"intent": {"kind": "create_note", "target_book": DATA_UUID, "params": params, "nonce": nonce},
            "credential": {"ok": True}}


def test_create_note_writes_a_real_note_into_the_data_book(tmp_path):
    app, book, key = _service(tmp_path)
    c = TestClient(app)
    r = c.post("/intent", json=_body(body="my first note", title="Hi"))
    assert r.status_code == 202, r.text
    j = r.json()
    assert j["ok"] and j["kind"] == "create_note"
    path = j["result"]["path"]
    assert path == note_shard_path("2026-07-08T00:30:00Z", j["result"]["note_uuid"])

    # the note is REALLY in the data book — read it back through the tree
    import json
    note = json.loads(book.retrieve(path, key=key))
    assert note["ytype"] == NOTE_YTYPE and note["body"] == "my first note"
    assert note["author"] == "5Reader" and note["title"] == "Hi"     # author = the AUTHENTICATED caller
    assert book.root_kuri == j["result"]["root_kuri"]                # the anchor advanced to include it


def test_write_registers_the_book_local_note_type_and_validates(tmp_path):
    """The write path must never hand-roll+seal a `note` without going through the single construction +
    validation gate (yettagam-software-design's single-gate doctrine): the FIRST write registers the
    book-local `note` yType, and a structurally invalid note (here: an authenticated intent whose params
    slipped past the gate with a non-string body) is rejected by `validate_yobj` before it can be filed."""
    from content.book_local_types import local_type_path
    from content.navigate import NotInTree

    book, key = _data_book(tmp_path), generate_key()
    write = make_notes_write(book, key=key, signer=RUNTIME, now_fn=lambda: "2026-07-08T00:30:00Z")

    class _Authorized:
        caller_id = "5Reader"
        params = {"body": "hello", "title": "Hi"}

    with pytest.raises(NotInTree):
        book.resolve(local_type_path("note"))
    write(_Authorized())
    book.resolve(local_type_path("note"))            # now registered — does not raise

    from content.schema import YObjValidationError

    class _BrokenAuthorized:
        caller_id = "5Reader"
        # title present so build_note's own (title or body)[:60] derivation doesn't crash on body's type —
        # isolates the check to validate_yobj's schema (body must be a string), not a Python TypeError.
        params = {"body": 12345, "title": "Hi"}        # wrong type — the params gate normally blocks this;
                                                        # proves write() itself still rejects, not just the gate

    with pytest.raises(YObjValidationError):
        write(_BrokenAuthorized())


def test_gate_still_walls_the_notes_app(tmp_path):
    app, _b, _k = _service(tmp_path)
    c = TestClient(app)
    # bad params (no body) → 403; wrong kind → 403; unauth → 403; replay → 403
    assert c.post("/intent", json={"intent": {"kind": "create_note", "target_book": DATA_UUID,
                  "params": {"title": "x"}, "nonce": "a"}, "credential": {"ok": True}}).status_code == 403
    assert c.post("/intent", json={"intent": {"kind": "delete_all", "target_book": DATA_UUID,
                  "params": {"body": "x"}, "nonce": "b"}, "credential": {"ok": True}}).status_code == 403
    assert c.post("/intent", json=_body(nonce="dup")).status_code == 202
    assert c.post("/intent", json=_body(nonce="dup")).status_code == 403       # replay
