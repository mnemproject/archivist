"""3b of docs/flat-commit-fee-plan.md: every tap ends by checking every FILE is on the series.

A real sealed book (the bootstrap kilai fixtures) with a declared chunked file whose chunks are NOT on chain
and one ordinary file is tapped onto a disk series. With the book key the tap checks each record's object,
the declared manifest and every chunk against the series index: complete when all are there, `partial` with
the missing count when one is not. Without a key the record says the files were not checked."""
import io
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                "content", "tests"))
from test_kilai_window import CID, KEY, _origin, _shallow  # noqa: E402
from test_tap_engine import NOSYNC, index, make_volume  # noqa: E402

from content import tap_engine as te  # noqa: E402
from content.leaf import build_document_leaf  # noqa: E402
from content.replicate import tree_closure  # noqa: E402

T = "2026-11-18T10:00:00Z"
CHUNK = 4096
NS = "bkt/BK/"


@pytest.fixture
def book(tmp_path):
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    single = kl.put_blob(b"one small file" * 20)
    out = kl.put_stream(io.BytesIO(os.urandom(5 * CHUNK + 7)), chunk_size=CHUNK)
    big = build_document_leaf("BK", out["kuri"], mime_type="video/mp4", label="big.mp4",
                              chunked={"chunks": out["chunks"], "size": out["size"]})
    small = build_document_leaf("BK", single, mime_type="text/plain", label="small.txt")
    kl.stage_record("/v/big.yobj", json.dumps(big).encode(), recorded_at=T, derivative_kuris=[out["kuri"]])
    kl.stage_record("/v/small.yobj", json.dumps(small).encode(), recorded_at=T, derivative_kuris=[single])
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    root = chain.custodian_metadata[CID]
    store = origin_s.book_store("BK")
    media = [*out["derivative_kuris"], single]
    return {"tmp": tmp_path, "store": store, "root": root, "media": media, "chunks": out["derivative_kuris"][:-1]}


def _tap(book, *, key, drop=()):
    """Tap the book with its whole bucket listed (the mirror), less any objects in `drop`."""
    listed = sorted((tree_closure(book["store"], book["root"]) | set(book["media"])) - set(drop))
    src = te.Source(book["store"].backend, NS, book_uuid="BK", listing=lambda: listed)
    ch = te.ChannelTap(channel=CID, to_root=book["root"], source=src, key=key)
    vol = make_volume(book["tmp"], "IYK-S1-V001")
    return te.run_tap("IYK-S1", 1, [ch], index=index(book["tmp"]), volume=vol, **NOSYNC).record


def test_A_TAP_WITH_EVERY_FILE_ON_THE_SERIES_IS_COMPLETE_AND_SAYS_SO(book):
    rec = _tap(book, key=KEY)
    row = rec["fixity"]["files"][0]
    assert rec["status"] == "complete"
    assert row["checked"] and row["complete"] and (row["files"], row["chunked"], row["missing"]) == (2, 1, 0)
    assert row["objects"] == len(book["chunks"]) + 2


def test_A_TAP_MISSING_ONE_CHUNK_NAMES_IT_AND_CANNOT_BE_CITED_FOR_RELEASE(book):
    """The copy completes (the frontier moves: a gap a re-run cannot fill must not stall the series), but the
    channel's file check failed, so no release may cite this tap for it."""
    from content import tapping as t
    gone = book["chunks"][3]
    rec = _tap(book, key=KEY, drop=[gone])
    row = rec["fixity"]["files"][0]
    assert rec["status"] == "complete"
    assert row["checked"] and not row["complete"] and row["missing"] == 1 and gone in row["first"]
    assert "incomplete" in t.files_verified(rec, CID)
    assert t.files_verified(_tap_ok(book), CID) is None


def _tap_ok(book):
    import shutil
    shutil.rmtree(book["tmp"] / "IYK-S1-V001", ignore_errors=True)
    shutil.rmtree(book["tmp"] / "idx", ignore_errors=True)
    return _tap(book, key=KEY)


def test_A_TAP_WITHOUT_THE_KEY_SAYS_FILES_WERE_NOT_CHECKED(book):
    rec = _tap(book, key=None)
    row = rec["fixity"]["files"][0]
    assert row == {"channel": CID, "checked": False, "reason": row["reason"]} and "no book key" in row["reason"]
    from content import tapping as t
    assert "did not check" in t.files_verified(rec, CID)
