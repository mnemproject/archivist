"""The `request` ingest filer — a remote member's governance ask over the generic ingress lands as a
REAL request yObj at the exact shard path the owning authority's loop reads. Walls at drain time:
rebuilt server-side (closed kind vocab), status forced pending, requester must be the R3-authenticated
address, book must carry the request yType."""
import json

import pytest

from content import inbox
from content.archiver import Archiver
from content.book_local_types import define_local_type
from content.inspect import read_record
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook
from physical import requests as req

SS58 = "5CSSZjoinerAddr"
NOW = "2026-07-04T09:00:00Z"


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _request_book(tmp_path):
    b = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path / "store")), FakeMnembook()),
                 channel_id=4, book_uuid="REQBK")
    key = b"k" * 32
    define_local_type(b, req.REQUEST_LOCAL_TYPE, key=key, signer="custodian")
    return b, key


def _fields(**over):
    f = {"kind": "create_book", "target": "field-notes", "requester": SS58, "created_at": NOW}
    f.update(over)
    return f


def _item(fields):
    return {"data": json.dumps(fields).encode(), "mime_type": "application/json"}


def test_files_at_the_shard_path_the_loop_reads(tmp_path):
    book, key = _request_book(tmp_path)
    out = req.ingest_filer(book, [_item(_fields(params={"project_id": "loops"}))], {}, key=key,
                           signer="custodian", by=SS58)
    assert out["path"] == req.shard_path(NOW, out["uuid"])
    assert out["path"].startswith("/requests/2026-07/04/") and out["path"].endswith(".yobj")
    filed = read_record(book, out["path"], key=key)
    assert filed["kind"] == "create_book" and filed["target"] == "field-notes"
    assert filed["requester"] == SS58 and filed["status"] == "pending"


def test_params_round_trip_through_the_filer(tmp_path):
    """An orchestration ask (expose_service) carries `params` on the wire — the server-side rebuild
    MUST thread it through to the filed yObj, else the request arrives incomplete + un-actionable (the
    live incident: params={subdomain,service_kind,ingress,book_uuid} arrived, was filed as params=None)."""
    book, key = _request_book(tmp_path)
    params = {"subdomain": "tv", "service_kind": "media-server", "ingress": "public",
              "book_uuid": "9ce7b142-03b2-5329-b77e-9b31f0e0404a"}
    out = req.ingest_filer(book, [_item(_fields(kind="expose_service", target="family-site",
                                                params=params))],
                           {}, key=key, signer="custodian", by=SS58)
    filed = read_record(book, out["path"], key=key)
    assert filed["kind"] == "expose_service"
    assert filed["params"] == params          # faithfully preserved (not coerced, not dropped)


def test_pull_request_lands_in_the_numbered_queue_not_the_date_shards(tmp_path):
    """A pull_request filed over the generic ingress must route to its TARGET book's numbered PR
    queue (`requests/<target>/pull-requests/<N>.yobj`) — where the merger's `list_pull_requests`
    reads — NOT the date shards, where it'd be un-numbered and invisible to the merger. Both filing
    paths share `derive_request_path`, so the ingress can't diverge from `file_request`."""
    book, key = _request_book(tmp_path)
    out = req.ingest_filer(book, [_item(_fields(kind="pull_request", target="loops-book"))],
                           {}, key=key, signer="custodian", by=SS58)
    assert out["path"] == req.pr_shard_path("loops-book", 1)
    assert out["path"] == "/requests/loops-book/pull-requests/1.yobj"
    assert "/pull-requests/" in out["path"] and "/2026-07/" not in out["path"]
    filed = read_record(book, out["path"], key=key)
    assert filed["kind"] == "pull_request" and filed["target"] == "loops-book"
    assert filed["status"] == "pending" and filed["params"]["pr_number"] == 1
    # a second PR to the same book takes the next number in that queue
    out2 = req.ingest_filer(book, [_item(_fields(kind="pull_request", target="loops-book",
                                                 requester=SS58, params={"branch": "fix-2"}))],
                            {}, key=key, signer="custodian", by=SS58)
    assert out2["path"] == req.pr_shard_path("loops-book", 2)
    assert read_record(book, out2["path"], key=key)["params"]["pr_number"] == 2


def test_wire_status_is_ignored_a_filed_ask_is_always_pending(tmp_path):
    book, key = _request_book(tmp_path)
    out = req.ingest_filer(book, [_item(_fields(status="done", params={"project_id": "loops"}))],
                           {}, key=key, signer="custodian", by=SS58)
    assert read_record(book, out["path"], key=key)["status"] == "pending"


def test_requester_must_be_the_authenticated_address(tmp_path):
    book, key = _request_book(tmp_path)
    with pytest.raises(ValueError, match="one's own name"):
        req.ingest_filer(book, [_item(_fields(requester="5SomeoneElse"))], {}, key=key,
                         signer="custodian", by=SS58)


def test_kind_vocabulary_stays_closed(tmp_path):
    book, key = _request_book(tmp_path)
    with pytest.raises(ValueError, match="not in"):
        req.ingest_filer(book, [_item(_fields(kind="make_me_root"))], {}, key=key,
                         signer="custodian", by=SS58)


def test_discover_params_are_walled_on_the_INGEST_lane(tmp_path):
    """The generic ingress is the ONLY way an operator files a `discover` (they hold no custodian seat), so
    the closed params shape is worth nothing if it does not fire on the rebuild path. It does — the filer
    rebuilds server-side through `build_request` — but "does" was untested (B1 review finding 6), and an
    untested wall on the one lane that carries the kind is the wall most likely to be refactored away.

    Both halves: a good ask lands intact at the shard path, and each refusal is refused HERE, not merely in
    a unit test of the validator."""
    book, key = _request_book(tmp_path)
    good = _fields(kind="discover", target="p-loops",
                   params={"scope": "books", "project_uuid": "p-loops"})
    out = req.ingest_filer(book, [_item(good)], {}, key=key, signer="custodian", by=SS58)
    filed = read_record(book, out["path"], key=key)
    assert filed["kind"] == "discover" and filed["target"] == "p-loops"
    assert filed["params"] == {"scope": "books", "project_uuid": "p-loops"}
    assert filed["status"] == "pending"

    # the four refusals, each over the wire rather than through build_request directly
    bad = [
        (_fields(kind="discover", target="projects", params={"scope": "everything"}), "not in"),
        (_fields(kind="discover", target="projects", params={"scope": "books"}), "requires a project_uuid"),
        (_fields(kind="discover", target="projects",
                 params={"scope": "projects", "project_uuid": "p-loops"}), "must not carry"),
        (_fields(kind="discover", target="projects",
                 params={"scope": "projects", "evil": "x"}), "unknown field"),
        # the target pin: the same question under a smuggled target would be a second curate-queue row
        (_fields(kind="discover", target="5SomeOperator", params={"scope": "projects"}), "must be 'projects'"),
    ]
    for fields, message in bad:
        with pytest.raises(ValueError, match=message):
            req.ingest_filer(book, [_item(fields)], {}, key=key, signer="custodian", by=SS58)


def test_shape_walls_one_json_item(tmp_path):
    book, key = _request_book(tmp_path)
    with pytest.raises(ValueError, match="exactly one item"):
        req.ingest_filer(book, [_item(_fields()), _item(_fields())], {}, key=key,
                         signer="custodian", by=SS58)
    with pytest.raises(ValueError, match="application/json"):
        req.ingest_filer(book, [{"data": b"{}", "mime_type": "text/plain"}], {}, key=key,
                         signer="custodian", by=SS58)


def test_end_to_end_through_the_spool_with_the_edge_stamp(tmp_path):
    """The joiner flow: an R3-authenticated envelope (filer=request, `by` stamped by the index edge)
    drains into the custodian's request book as a pending ask."""
    req.register_ingest_filer()
    assert "request" in inbox.FILERS
    book, key = _request_book(tmp_path)
    spool = inbox.Spool(str(tmp_path / "spool"))
    t = spool.submit([_item(_fields(params={"project_id": "loops"}))], filer="request",
                     authenticated=SS58, now=1_780_000_000)
    imposter = spool.submit([_item(_fields(params={"project_id": "loops"}))], filer="request",
                            authenticated="5NotTheRequester", now=1_780_000_100)
    by = {r["ticket"]: r for r in inbox.process_pending(spool, book, key=key, signer="custodian")}
    assert by[t]["status"] == "done" and by[t]["path"].startswith("/requests/")
    assert by[imposter]["status"] == "failed" and "one's own name" in by[imposter]["error"]
    assert read_record(book, by[t]["path"], key=key)["status"] == "pending"
