"""`read_live_leaf` acts only on the ask the caller posted. A requester can withdraw a request and file another under the
same uuid and day; whoever approved the first one has said nothing about the second, so it is routed and nothing is done."""
import pathlib as _pl
import sys as _sys

for _sib in ("physical", "content", "bootstrap"):
    _sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / _sib))

import pytest  # noqa: E402

from custodian_toolbox import ToolContext  # noqa: E402
from custodian_toolbox.registry import dispatch  # noqa: E402
from custodian_toolbox.tools import governance, machine_invites, machines  # noqa: E402

AT = "2026-12-20T09:00:00Z"
ASK = {"ytype": "/ytypes/request/", "uuid": "req-1", "created_at": AT, "kind": "connect_book", "target": "book-a",
       "requester": "5Operator", "status": "pending",
       "params": {"grantee": "5Grantee", "access": "read", "drive": True}}


class _Book:
    """A request book holding one leaf; any write is recorded."""
    book_uuid = "reqbook"

    def __init__(self, leaf):
        self.leaf, self.writes = leaf, []

    def get_request(self, uuid, *, created_at):
        return dict(self.leaf)

    def update_request_status(self, *a, **k):
        self.writes.append((a, k))


def _read(monkeypatch, posted, live, *, kind="connect_book", request_book="reqbook", channel=4):
    monkeypatch.setattr(governance, "_live_request_book", lambda *a: _Book(live))
    _stack, _book, leaf, error = governance.read_live_leaf(
        ToolContext(stack=object(), signer=object()), tool="t", request=posted, request_book=request_book,
        request_channel=channel, kind=kind, needs_book_because="x", wrong_kind_because="y")
    return leaf, error


@pytest.mark.parametrize("field, other", [
    ("uuid", "req-2"), ("kind", "grant_write"), ("created_at", "2026-12-20T09:00:01Z"), ("requester", "5Other"), ("target", "book-b"),
    ("amount", 5), ("amount", 0), ("in_reply_to", "req-0"),
    ("params", {**ASK["params"], "access": "read_write"}),       # the same target, another access
    ("params", {**ASK["params"], "drive": 1}),                   # `True == 1` in Python; not the same ask
    ("params", {k: v for k, v in ASK["params"].items() if k != "drive"}), ("params", None)])
def test_a_refiled_ask_is_routed_and_the_field_is_named(monkeypatch, field, other):
    for posted, live in ((ASK, {**ASK, field: other}), ({**ASK, field: other}, ASK)):
        leaf, error = _read(monkeypatch, posted, live, kind=("connect_book", "grant_write"))
        assert leaf is None and error, (field, other)
        assert "no longer says what was approved" in error and field in error and "nothing was written" in error


def test_what_the_authority_writes_on_the_leaf_is_not_the_ask(monkeypatch):
    """A half-finished act left the leaf `in_progress` with a result; its retry posts the copy from the click."""
    live = {**ASK, "status": "in_progress", "label": "connect_book (in_progress)", "description": "…", "result": {"a": 1},
            "response": "working", "responded_at": AT, "routed_to": "5Role", "routed_at": AT, "graph": [], "name": "n"}
    leaf, error = _read(monkeypatch, ASK, live)
    assert error is None and leaf == live


@pytest.mark.parametrize("posted, live", [
    ({"params": None}, {}), ({"params": {}}, {"params": None}), ({"amount": None}, {}), ({"in_reply_to": ""}, {}),
    ({"params": {"a": 1, "b": [1, 2]}}, {"params": {"b": [1, 2], "a": 1}}), ({"params": {"n": "ஆ"}}, {"params": {"n": "ஆ"}})])
def test_a_field_that_is_absent_empty_or_in_another_order_is_the_same_ask(monkeypatch, posted, live):
    """Re-filing at a new status drops an empty `in_reply_to` and an absent field stays absent."""
    bare = {k: v for k, v in ASK.items() if k != "params"}
    leaf, error = _read(monkeypatch, {**bare, **posted}, {**bare, **live})
    assert error is None and leaf is not None


def test_an_ask_in_an_operators_own_request_book_still_matches(monkeypatch):
    """The console SHOWS it as `<book>_<ask>` and posts the leaf as filed, with its own uuid, naming the own book."""
    leaf, error = _read(monkeypatch, ASK, {**ASK, "status": "in_progress"}, channel=77,
                        request_book="0b5c0f0e-1111-4222-8333-444455556666")
    assert error is None and leaf["uuid"] == ASK["uuid"]


def test_a_partial_copy_is_refused_and_told_what_to_post(monkeypatch):
    """An address alone says nothing about what was approved."""
    leaf, error = _read(monkeypatch, {"uuid": "req-1", "created_at": AT}, ASK)
    assert leaf is None and "must post the whole request" in error
    for field in ("kind", "requester", "target", "params"):
        assert field in error


def test_a_settled_leaf_says_it_is_settled_first(monkeypatch):
    _leaf, error = _read(monkeypatch, ASK, {**ASK, "status": "rejected", "target": "book-b"})
    assert "'rejected' on the LIVE leaf" in error


@pytest.mark.parametrize("tool, kind, extra", [
    ("grant_book", "grant_read", {}), ("grant_book", "grant_write", {}), ("connect_book", "connect_book", {}),
    ("connect_drive", "connect_drive", {"drive_seat": "5Drive"}),
    ("register_machine", "register_machine", {}), ("add_machine_address", "add_machine_address", {}),
    ("invite_machine", "invite_machine", {}), ("invite_actant", "invite_actant", {}),
    ("confirm_machine", "confirm_machine", {}), ("revoke_machine_invite", "revoke_machine_invite", {}),
    ("retire_domain", "retire_domain", {}), ("issue_email_address", "issue_email_address", {}),
    ("update_whoami", "update_whoami", {"directory": {"uuid": "d", "channel": 9}}),
    ("remove_address", "remove_address", {"directory": {"uuid": "d", "channel": 9}}),
    ("file_shelf_records", "file_shelf_records", {"principal_book": "ch1", "principal_channel": 1})])
def test_every_tool_that_reads_the_leaf_refuses_a_refiled_one(monkeypatch, tool, kind, extra):
    """Withdrawn and filed again: the same uuid, day, kind, requester and target, other params. The stack and the signer
    are bare objects: a tool that went on would raise or write instead of answering."""
    import inspect

    from custodian_toolbox.registry import TOOLS
    posted = {**ASK, "kind": kind}
    book = _Book({**posted, "params": {**ASK["params"], "access": "read_write"}})
    for module in (governance, machines, machine_invites):
        if hasattr(module, "_live_request_book"):
            monkeypatch.setattr(module, "_live_request_book", lambda *a: book)
    params = {"request": posted, "request_book": "reqbook", "request_channel": 4, **extra}
    if tool != "file_shelf_records":                    # its adapter takes **params and passes on what it is given
        params["deployment"] = {}
    takes = inspect.signature(TOOLS[tool]).parameters
    if not any(p.kind is p.VAR_KEYWORD for p in takes.values()) and "params" not in takes:
        params = {k: v for k, v in params.items() if k in takes}
    out = dispatch(tool, ToolContext(stack=object(), signer=object()), params)
    assert out["status"] == "routed" and "no longer says what was approved" in out["reason"], out
    assert book.writes == []
