"""`list_requests` over a REAL request book: why a path cursor skips, and the window form that does not.

A request leaf is `requests/<YYYY-MM>/<DD>/<uuid>.yobj`; the listing orders and pages by that path. A
request filed later on the cursor's day with a lower uuid lands behind the cursor, so `after=` never lists
it. `since=` (an inclusive shard floor) and `exclude_uuids=` (already handled — never decrypted) are what
the custodian loop reads with instead."""
from _invkit import ChainedMnembook, make_book

from physical.requests import build_request

NOW = "2026-07-10T12:00:00Z"
SS58 = "5Requester"
LOW = "0000aaaa-0000-4000-8000-000000000001"
HIGH = "ffffeeee-0000-4000-8000-000000000002"
OLD = "77777777-0000-4000-8000-000000000003"


def _book(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer="custodian", committed_at=NOW)
    return inv


def _file(inv, uuid, created_at):
    req = build_request("create_book", f"space-{uuid[:4]}", SS58, created_at=created_at,
                        params={"project_id": "loops"}, uuid=uuid)
    inv.file_request(req, signer="c", committed_at=created_at)
    return req


def test_a_path_cursor_misses_a_later_same_day_request_with_a_lower_uuid(tmp_path):
    """Documents the trap the loop no longer walks into."""
    inv = _book(tmp_path)
    _file(inv, HIGH, "2026-07-10T09:00:00Z")
    _file(inv, LOW, "2026-07-10T15:00:00Z")                  # filed AFTER HIGH, sorts BEFORE it
    after = inv.list_requests(status="pending", after=HIGH, after_date="2026-07-10T09:00:00Z")
    assert [r["uuid"] for r in after] == []                  # LOW is behind the cursor: never listed


def test_since_is_an_inclusive_shard_floor(tmp_path):
    inv = _book(tmp_path)
    _file(inv, OLD, "2026-07-08T09:00:00Z")
    _file(inv, HIGH, "2026-07-09T23:59:00Z")
    _file(inv, LOW, "2026-07-10T15:00:00Z")
    got = inv.list_requests(status="pending", since="2026-07-09")
    assert [r["uuid"] for r in got] == [HIGH, LOW]           # the floor day is IN; the day before is out
    assert [r["uuid"] for r in inv.list_requests(since="2026-07-11")] == []


def test_exclude_uuids_drops_handled_requests_before_decrypting_them(tmp_path):
    inv = _book(tmp_path)
    _file(inv, HIGH, "2026-07-10T09:00:00Z")
    _file(inv, LOW, "2026-07-10T15:00:00Z")
    decrypted = []
    real = inv._tree.retrieve_many

    def spy(paths, *, key):
        decrypted.extend(paths)
        return real(paths, key=key)

    inv._tree.retrieve_many = spy
    got = inv.list_requests(status="pending", since="2026-07-10", exclude_uuids={HIGH})
    assert [r["uuid"] for r in got] == [LOW]
    assert not any(HIGH in p for p in decrypted)             # the handled leaf was never opened
