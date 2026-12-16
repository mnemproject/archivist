"""`PrincipalBook.get_request` — the single-leaf read a fulfiller gates on.

WHY THIS FILE EXISTS. `custodian_toolbox`'s `connect_book` gates an ON-CHAIN ACCESS GRANT on the LIVE status
of the request leaf, because the copy it is handed is a snapshot taken at approve time and the leaf may have
been rejected since. That whole guard is only as sound as the read and the write addressing the SAME leaf —
and until this file the two path expressions were duplicated string literals with no test between them:
changing `created_at[8:10]` to `[9:11]` in either one passed all 1,676 archivist tests. A drifted pair makes
every fulfilment refuse "no request at …" while a live leaf sits there, or — with the wrong timestamps —
reads one leaf and advances another.
"""
from _invkit import ChainedMnembook, make_book

from physical.requests import build_request

NOW = "2026-07-13T09:30:00Z"


def _book(tmp_path):
    inv = make_book(tmp_path / "c", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer="custodian", committed_at=NOW)
    return inv


def _req(uuid="r1", *, created_at=NOW, kind="message", **over):
    return build_request(kind, "REQBK", "5Operator", created_at=created_at,
                         params=over.pop("params", {"body": "hi"}), uuid=uuid, **over)


def test_get_request_reads_back_what_file_request_wrote(tmp_path):
    inv = _book(tmp_path)
    req = _req()
    inv.file_request(req, signer="5Operator", committed_at=NOW)

    got = inv.get_request("r1", created_at=NOW)
    assert got is not None, "the leaf just filed could not be read back"
    assert got["uuid"] == "r1" and got["kind"] == "message" and got["status"] == "pending"


def test_get_request_and_update_request_status_address_THE_SAME_leaf(tmp_path):
    """The agreement the connect_book gate stands on: read → advance → read must observe one leaf, so the
    status a fulfiller gates on is the status its own write will replace."""
    inv = _book(tmp_path)
    inv.file_request(_req(), signer="5Operator", committed_at=NOW)
    assert inv.get_request("r1", created_at=NOW)["status"] == "pending"

    inv.update_request_status("r1", "rejected", created_at=NOW, signer="custodian",
                              committed_at="2026-07-13T10:00:00Z")

    # If the two paths disagreed, this would still read `pending` — and a fulfiller would grant against a
    # leaf a human had just declined.
    assert inv.get_request("r1", created_at=NOW)["status"] == "rejected"


def test_get_request_returns_None_rather_than_raising_on_a_leaf_that_is_not_there(tmp_path):
    inv = _book(tmp_path)
    inv.file_request(_req(), signer="5Operator", committed_at=NOW)

    assert inv.get_request("nope", created_at=NOW) is None          # unknown uuid
    assert inv.get_request("r1", created_at="2026-01-01T00:00:00Z") is None   # right uuid, wrong shard
    assert inv.get_request("", created_at=NOW) is None
    assert inv.get_request("r1", created_at="") is None
    assert inv.get_request("r1", created_at="2026-07") is None      # too short to name a day


def test_the_shard_is_addressed_by_MONTH_and_DAY_of_created_at(tmp_path):
    """Pins the two slices themselves. Requests in the same month on different days, and the same day in
    different months, must not collide or cross-read — which is exactly what a one-character slip in either
    `[:7]` or `[8:10]` produces."""
    inv = _book(tmp_path)
    same_month = "2026-07-01T00:00:00Z"
    next_month = "2026-08-13T00:00:00Z"
    for uuid, when in (("r1", NOW), ("r2", same_month), ("r3", next_month)):
        inv.file_request(_req(uuid, created_at=when), signer="5Operator", committed_at=when)

    assert inv.get_request("r1", created_at=NOW)["uuid"] == "r1"
    assert inv.get_request("r2", created_at=same_month)["uuid"] == "r2"
    assert inv.get_request("r3", created_at=next_month)["uuid"] == "r3"
    # each is reachable ONLY from its own (month, day)
    assert inv.get_request("r2", created_at=NOW) is None
    assert inv.get_request("r3", created_at=NOW) is None
    assert inv.get_request("r1", created_at=next_month) is None


def test_get_request_returns_the_CURRENT_version_after_several_advances(tmp_path):
    """The leaf never moves — the shard key is the immutable `created_at`, not the advance time — so the
    version trail accumulates at one path and the read must see the newest."""
    inv = _book(tmp_path)
    inv.file_request(_req(), signer="5Operator", committed_at=NOW)
    for status, at in (("in_progress", "2026-07-13T10:00:00Z"), ("done", "2026-07-14T11:00:00Z")):
        inv.update_request_status("r1", status, created_at=NOW, signer="custodian", committed_at=at)

    got = inv.get_request("r1", created_at=NOW)
    assert got["status"] == "done"
    # …and it is still addressed by the ORIGINAL created_at, not the day of the last advance
    assert inv.get_request("r1", created_at="2026-07-14T11:00:00Z") is None
