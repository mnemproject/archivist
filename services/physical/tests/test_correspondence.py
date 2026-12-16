"""The operator↔custodian correspondence lane over the request book — the `message` kind + `respond_to_request`.

Proves: a message validates against the resolved (base ⊕ request) schema; its closed params shape (body
required, subject optional, nothing else) is enforced; each message is a DISTINCT leaf (threading), while a
same-instant identical re-file still supersedes; the authority answers on the SAME yObj (`respond_to_request`
writes response + closed, preserving uuid/created_at → the same shard path); and `closed`/`message` joined the
closed vocabularies.
"""
import json

import pytest

from content.archiver import Archiver
from content.book_local_types import define_local_type
from content.inspect import read_record
from content.schema import _load, validate_yobj, ytype_name
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook
from physical import requests as req
from physical.requests import (REQUEST_KINDS, REQUEST_STATUSES, RESPONSE_STATUSES, REQUEST_LOCAL_TYPE,
                               build_request, derive_request_path, respond_to_request, shard_path)

REQ = "5Operator0000000000000000000000000000000000000000"
CUST = "custodian-request-book"


class _FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path):
    b = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / "store")), _FakeMnembook()),
                 channel_id=4, book_uuid="REQBK")
    key = b"k" * 32
    define_local_type(b, REQUEST_LOCAL_TYPE, key=key, signer="custodian")
    return b, key


def _wire(fields):
    return {"data": json.dumps(fields).encode(), "mime_type": "application/json"}


def _load_type(name):
    return REQUEST_LOCAL_TYPE if ytype_name(name) == "request" else _load(name)


def _validate(yobj):
    validate_yobj(yobj, strict=True, require_schema=True, load=_load_type)


def _msg(body="hello custodian", created="2026-07-07T10:00:00Z", **kw):
    return build_request("message", CUST, REQ, created_at=created, params={"body": body}, **kw)


# ---- the message kind -----------------------------------------------------------------------------

def test_message_is_a_kind_and_closed_is_a_status():
    assert "message" in REQUEST_KINDS and "closed" in REQUEST_STATUSES
    # `answered` was added for the relay lane (record a relayed target's answer without closing); `closed`
    # + `rejected` remain the terminals.
    assert set(RESPONSE_STATUSES) == {"closed", "rejected", "answered"}


def test_message_validates_against_schema():
    m = _msg(subject="a question") if False else build_request(
        "message", CUST, REQ, created_at="2026-07-07T10:00:00Z", params={"body": "hi", "subject": "q"})
    _validate(m)
    assert m["kind"] == "message" and m["params"] == {"body": "hi", "subject": "q"}
    assert m["status"] == "pending"


def test_message_requires_body_and_closes_params():
    with pytest.raises(ValueError, match="params.body"):
        build_request("message", CUST, REQ, created_at="2026-07-07T10:00:00Z", params={})
    with pytest.raises(ValueError, match="params.body"):
        build_request("message", CUST, REQ, created_at="2026-07-07T10:00:00Z")   # no params at all
    with pytest.raises(ValueError, match="unknown field"):
        build_request("message", CUST, REQ, created_at="2026-07-07T10:00:00Z",
                      params={"body": "hi", "evil": 1})
    with pytest.raises(ValueError):
        build_request("message", CUST, REQ, created_at="2026-07-07T10:00:00Z", params={"body": 123})


# ---- distinctness + threading ---------------------------------------------------------------------

def test_two_messages_are_distinct_but_identical_refile_supersedes():
    a = _msg(created="2026-07-07T10:00:00Z")
    b = _msg(created="2026-07-07T11:30:00Z")   # a later message, same body
    assert a["uuid"] != b["uuid"], "each message is its own turn (created_at folds into the uuid)"
    again = _msg(created="2026-07-07T10:00:00Z")
    assert again["uuid"] == a["uuid"], "identical re-file at the same instant supersedes (idempotent)"


def test_reply_is_a_distinct_leaf_linked_by_in_reply_to():
    a = _msg(created="2026-07-07T10:00:00Z")
    reply = _msg(created="2026-07-07T10:00:00Z", in_reply_to=a["uuid"])
    assert reply["in_reply_to"] == a["uuid"]
    assert reply["uuid"] != a["uuid"], "a threaded reply is a NEW request, not a supersede of the original"
    _validate(reply)


def test_every_kind_gets_its_own_identity_per_filing():
    # `created_at` is in the seed for EVERY kind now, not just the conversational ones: two grants filed a
    # day apart are two asks, and one uuid across two date-sharded leaves is a leaf some reader discards.
    g1 = build_request("grant_balance", REQ, REQ, created_at="2026-07-07", amount=5)
    g2 = build_request("grant_balance", REQ, REQ, created_at="2026-07-08", amount=5)
    assert g1["uuid"] != g2["uuid"]
    # …and the seed is still DETERMINISTIC, which is what keeps an at-least-once retry idempotent: the
    # caller pins `created_at` once per filing, so re-running the same filing lands on the same leaf.
    assert g1["uuid"] == build_request("grant_balance", REQ, REQ,
                                       created_at="2026-07-07", amount=5)["uuid"]


# ---- the authority answers on the SAME yObj -------------------------------------------------------

def test_respond_writes_answer_and_closes_on_the_same_leaf():
    m = _msg(created="2026-07-07T10:00:00Z")
    answered = respond_to_request(m, "here is your answer", at="2026-07-07T12:00:00Z")
    assert answered["response"] == "here is your answer"
    assert answered["responded_at"] == "2026-07-07T12:00:00Z"
    assert answered["status"] == "closed"
    # identity preserved → re-files at the SAME path the requester polls
    assert answered["uuid"] == m["uuid"] and answered["created_at"] == m["created_at"]
    assert derive_request_path(None, answered)[1] == derive_request_path(None, m)[1]
    assert derive_request_path(None, m)[1] == shard_path(m["created_at"], m["uuid"])
    _validate(answered)


def test_respond_can_decline_with_reason():
    m = _msg()
    declined = respond_to_request(m, "cannot do that because…", at="2026-07-07T12:00:00Z", status="rejected")
    assert declined["status"] == "rejected" and declined["response"].startswith("cannot")
    _validate(declined)


def test_respond_rejects_empty_or_non_terminal():
    m = _msg()
    with pytest.raises(ValueError, match="non-empty"):
        respond_to_request(m, "", at="2026-07-07T12:00:00Z")
    with pytest.raises(ValueError, match="status must be"):
        respond_to_request(m, "ok", at="2026-07-07T12:00:00Z", status="in_progress")
    with pytest.raises(ValueError, match="responded_at"):
        respond_to_request(m, "ok", at="")


# ---- ingress integrity: a requester cannot target/overwrite an authority's leaf --------------------

def _fields(**over):
    f = {"kind": "message", "target": CUST, "requester": REQ,
         "created_at": "2026-07-07T10:00:00Z", "params": {"body": "hi custodian"}}
    f.update(over)
    return f


def test_ingress_ignores_a_wire_supplied_uuid(tmp_path):
    # a client-chosen uuid must NOT decide the leaf (else a requester could target another request's leaf).
    book, key = _book(tmp_path)
    forged = "00000000-0000-0000-0000-000000000000"
    out = req.ingest_filer(book, [_wire(_fields(uuid=forged))], {}, key=key, signer="c", by=REQ)
    assert out["uuid"] != forged, "the wire uuid is ignored — the uuid is deterministic from the fields"
    assert out["uuid"] == build_request(**{k: v for k, v in _fields().items()})["uuid"]
    assert out["path"] == shard_path("2026-07-07T10:00:00Z", out["uuid"])


def test_ingress_cannot_overwrite_an_answered_request(tmp_path):
    book, key = _book(tmp_path)
    # 1) operator files a message
    out = req.ingest_filer(book, [_wire(_fields())], {}, key=key, signer="c", by=REQ)
    # 2) the authority answers on the SAME leaf (respond_to_request + re-file, as its loop would)
    current = read_record(book, out["path"], key=key)
    answered = respond_to_request(current, "your answer: done", at="2026-07-07T12:00:00Z")
    book.file(out["path"], json.dumps(answered, sort_keys=True, separators=(",", ":")).encode(),
              key=key, signer="custodian", ytype=req.REQUEST_YTYPE)
    # 3) the requester tries to re-file the SAME message (same deterministic leaf) → REJECTED
    with pytest.raises(ValueError, match="authority has acted on"):
        req.ingest_filer(book, [_wire(_fields())], {}, key=key, signer="c", by=REQ)
    # the answer SURVIVES — the closed leaf is intact, not reverted to pending
    still = read_record(book, out["path"], key=key)
    assert still["status"] == "closed" and still["response"] == "your answer: done"


def test_ingress_still_allows_idempotent_pending_refile(tmp_path):
    # re-filing a STILL-pending identical request is fine (idempotent retry) — same leaf, same content.
    book, key = _book(tmp_path)
    a = req.ingest_filer(book, [_wire(_fields())], {}, key=key, signer="c", by=REQ)
    b = req.ingest_filer(book, [_wire(_fields())], {}, key=key, signer="c", by=REQ)
    assert a["path"] == b["path"] and a["uuid"] == b["uuid"]
    assert read_record(book, b["path"], key=key)["status"] == "pending"
