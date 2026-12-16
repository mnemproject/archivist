"""`retire_infra_record` — the MIRROR of `file_infra_record` (#535), and the hand that reaches
`physical.commission.decommission`, which had zero non-test callers.

Everything goes through `dispatch` and the REAL `decommission` runs, over a fake book. The point of the
suite is the ORDERING that function owns and that nothing could reach: the vocabulary check fires while the
resource is still UP, the teardown runs BEFORE the write, and a dry run files nothing.
"""
import pathlib as _pl
import sys as _sys

import pytest

for _sib in ("physical", "content", "index"):
    _sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / _sib))

import custodian_toolbox.registry  # noqa: F401,E402 — import registers the @tool side effects
from custodian_toolbox import ToolContext  # noqa: E402
from custodian_toolbox.registry import TOOLS, dispatch  # noqa: E402
from custodian_toolbox.tools import inventory as inv_tools  # noqa: E402
from content.service import build_service  # noqa: E402
from content.storage import build_storage  # noqa: E402

NOW = "2026-08-11T00:00:00Z"
CUSTODIAN = "5Custodian"
SVC = "mnem-index-1"


class FakeSigner:
    ss58_address = CUSTODIAN


class FakeBook:
    """The three things `decommission` asks of a `PrincipalBook`, with a single ORDER LOG. Separate lists
    per operation could not express the property under test — a test on the return value cannot tell a
    teardown-then-file from a file-then-teardown, which is the whole of the #437 finding."""

    def __init__(self, assets=()):
        self.assets = {a["name"]: dict(a) for a in assets}
        self.order = []

    def get_asset(self, asset_id):
        return dict(self.assets[asset_id])

    def put_asset(self, asset_id, yobj, *, signer):
        self.order.append(("file", asset_id, yobj.get("status")))
        self.assets[asset_id] = dict(yobj)
        return "kuri:asset"

    def anchor(self, *, signer, committed_at):
        self.order.append(("anchor", committed_at))
        return "kuri:commit"


def _teardown(log, *, dry_run=False):
    def td(record):
        log.append(("teardown", record.get("name"), record.get("status")))
        return {"argvs": [["gsutil", "rm", "-r", f"gs://{record.get('name')}"]], "dry_run": dry_run}
    td.dry_run = dry_run
    return td


def _service(**kw):
    # A `service` record, because it is the ONE infra ytype registered in `content.record_vocab` — so the
    # up-front vocabulary check has something to say. The registry is opt-in per type (a file-time content
    # rule wedges records that already carry a refused value), and a fixture on an UNREGISTERED type would
    # have this suite assert a guard that is doing nothing.
    return build_service("index", name=SVC, endpoint="https://index.acme.net", **kw)


def _run(monkeypatch, *, book=None, **params):
    book = book if book is not None else FakeBook([_service()])
    monkeypatch.setattr(inv_tools, "live_inventory", lambda cfg, ctx: book)
    ctx = ToolContext(chain=None, signer=FakeSigner(), stack=None)
    body = {"asset_id": SVC, "status": "retired"}
    body.update(params)
    return dispatch("retire_infra_record", ctx, body), book


def test_the_tool_is_registered():
    assert "retire_infra_record" in TOOLS


def test_dispatch_tears_down_and_then_files_the_retirement(monkeypatch):
    book = FakeBook([_service()])
    out, book = _run(monkeypatch, book=book, teardown=_teardown(book.order))
    assert out["status"] == "retired" and out["filed"] is True and out["dry_run"] is False
    # THE ORDERING, read off one log: the delete, then the write, then the anchor.
    assert [step[0] for step in book.order] == ["teardown", "file", "anchor"]
    # …and the record handed to the teardown already carried the NEW status, so a platform plan built from
    # it sees the record as it is about to be filed.
    assert book.order[0] == ("teardown", SVC, "retired")
    assert book.assets[SVC]["status"] == "retired"


def test_an_unfileable_status_is_refused_while_the_resource_is_still_up(monkeypatch):
    # The guard that had no reachable caller. `retired` is in `content.service.STATUSES`; `Retired` is not
    # — and running the delete first and only then discovering that leaves the resource gone, the book
    # saying active, and no trace that a teardown ran. (This is #506's capital letter, one type over.)
    book = FakeBook([_service()])
    with pytest.raises(ValueError):
        _run(monkeypatch, book=book, status="Retired", teardown=_teardown(book.order))
    assert book.order == []                                   # nothing deleted, nothing filed
    assert book.assets[SVC]["status"] != "Retired"


def test_a_dry_teardown_makes_the_whole_call_inert(monkeypatch):
    book = FakeBook([_service()])
    out, book = _run(monkeypatch, book=book, teardown=_teardown(book.order, dry_run=True))
    assert out["dry_run"] is True and out["filed"] is False and out["anchored"] is False
    assert [step[0] for step in book.order] == ["teardown"]    # the plan came back; nothing was written
    assert book.assets[SVC]["status"] == "active"


def test_a_wet_teardown_under_dry_run_is_refused_rather_than_silently_skipped(monkeypatch):
    book = FakeBook([_service()])
    with pytest.raises(ValueError, match="NOT itself a dry run"):
        _run(monkeypatch, book=book, dry_run=True, teardown=_teardown(book.order))
    assert book.order == []


def test_no_teardown_retires_the_record_only(monkeypatch):
    out, book = _run(monkeypatch)
    assert out["torn_down"] is False and out["filed"] is True
    assert [step[0] for step in book.order] == ["file", "anchor"]


@pytest.mark.parametrize("missing", [{"asset_id": ""}, {"status": ""}])
def test_the_two_things_only_the_caller_knows_are_required(monkeypatch, missing):
    book = FakeBook([_service()])
    with pytest.raises(ValueError):
        _run(monkeypatch, book=book, **missing)
    assert book.order == []


def test_the_status_requirement_is_not_the_type_checkers_job(monkeypatch):
    """The `status` guard has to be ITS OWN, and this is the case that proves it rather than the `service`
    fixture above. Only `service` is registered in `content.record_vocab`, so on a service record an empty
    status is refused by the TYPE and the guard here kills nothing — a mutation dropping it left the whole
    suite green. Four of the five infra types register no vocabulary at all, and on those an empty status
    files silently: a record retired to nothing, which no reader can distinguish from a record that was
    never retired."""
    book = FakeBook([build_storage("cloud_object_store", name=SVC)])
    with pytest.raises(ValueError, match="terminal `status`"):
        _run(monkeypatch, book=book, status="", teardown=_teardown(book.order))
    assert book.order == []
    assert book.assets[SVC]["status"] == "online"


def test_the_hand_stamps_the_clock_not_the_ask(monkeypatch):
    # The `_refuse_hand_stamped` discipline of #517, shared with `file_infra_record`: an ask does not get to
    # name the moment a retirement was recorded.
    book = FakeBook([_service()])
    with pytest.raises(ValueError, match="stamped by the hand itself"):
        _run(monkeypatch, book=book, committed_at=NOW)
