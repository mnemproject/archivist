"""Phase 5 of docs/flat-commit-fee-plan.md: a DECLARED record attests its manifest, not every chunk.

`put_stream` names what a declared record attests (`attest_kuris`: the manifest) beside what it holds
(`held_kuris`: every chunk and the manifest). `stage_record(attest_manifest_only=True)` refuses a record that
would leave chunks on no list a copier reads: one that does not declare its layout, or whose declared
manifest is not attested. Each test fails on the mutant its name describes."""
import io
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_kilai_window import CID, KEY, _origin, _shallow  # noqa: E402

from content import navigate  # noqa: E402
from content.completeness import check_complete  # noqa: E402
from content.leaf import build_document_leaf  # noqa: E402
from content.replicate import sync_tree  # noqa: E402
from content.store import ContentStore, LocalDirBackend  # noqa: E402

T = "2026-11-19T10:00:00Z"
CHUNK = 4096


@pytest.fixture
def kl(tmp_path):
    origin_s, chain = _origin(tmp_path)
    k = _shallow(tmp_path, origin_s, chain)
    k._t = {"origin": origin_s, "chain": chain, "tmp": tmp_path}
    return k


def _big(kl):
    out = kl.put_stream(io.BytesIO(os.urandom(4 * CHUNK + 3)), chunk_size=CHUNK)
    return out


def test_PUT_STREAM_NAMES_THE_MANIFEST_TO_ATTEST_AND_EVERY_OBJECT_HELD(kl):
    out = _big(kl)
    assert out["attest_kuris"] == [out["kuri"]]
    assert out["held_kuris"] == out["derivative_kuris"]
    assert out["held_kuris"][-1] == out["kuri"] and len(out["held_kuris"]) == out["chunks"] + 1


def test_A_DECLARED_RECORD_PUSHES_ONE_ADDRESS_FOR_ITS_FILE_AND_A_COPY_IS_STILL_COMPLETE(kl):
    out = _big(kl)
    rec = build_document_leaf("BK", out["kuri"], mime_type="video/mp4", label="big.mp4",
                              chunked={"chunks": out["chunks"], "size": out["size"]})
    before = set(kl._t["chain"].arikuris.get(CID, []))
    kl.stage_record("/v/big.yobj", json.dumps(rec).encode(), recorded_at=T,
                    derivative_kuris=out["attest_kuris"], derivative_bytes=out["size"],
                    attest_manifest_only=True)
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    added = set(kl._t["chain"].arikuris.get(CID, [])) - before
    chunks = set(out["held_kuris"][:-1])
    assert out["kuri"] in added and not chunks & added
    # what every copier copies (`with_declared`: the chain's list expanded with the book key) names every
    # chunk the chain never listed, with nothing blocking; the copy then checks complete
    root = kl._t["chain"].custodian_metadata[CID]
    src = kl._t["origin"].book_store("BK")
    from content.completeness import with_declared
    full, blocker = with_declared(src, root, sorted(added), key=KEY, channel_id=CID, book_uuid="BK")
    assert not blocker and set(out["held_kuris"]) <= set(full)
    dest = ContentStore(LocalDirBackend(str(kl._t["tmp"] / "copy")))
    sync_tree(src, dest, root)
    from content.kilai import copy_record_media
    leaves = list(navigate.walk_leaves(dest, root))
    copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    rep = check_complete(dest, dest.has, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert rep.complete, rep.summary()

def test_A_RECORD_THAT_DOES_NOT_DECLARE_ITS_LAYOUT_IS_REFUSED_MANIFEST_ONLY(kl):
    out = _big(kl)
    rec = build_document_leaf("BK", out["kuri"], mime_type="video/mp4", label="big.mp4")   # no chunked=
    with pytest.raises(ValueError, match="does not declare"):
        kl.stage_record("/v/big.yobj", json.dumps(rec).encode(), recorded_at=T,
                        derivative_kuris=out["attest_kuris"], attest_manifest_only=True)
    assert kl.push_shallow(signer="op", committed_at=T).kind != "fast_forward"   # nothing was staged


def test_A_DECLARED_MANIFEST_THAT_IS_NOT_ATTESTED_IS_REFUSED(kl):
    out, other = _big(kl), _big(kl)
    rec = build_document_leaf("BK", out["kuri"], mime_type="video/mp4", label="big.mp4",
                              chunked={"chunks": out["chunks"], "size": out["size"]})
    with pytest.raises(ValueError, match="not among"):
        kl.stage_record("/v/big.yobj", json.dumps(rec).encode(), recorded_at=T,
                        derivative_kuris=other["attest_kuris"], attest_manifest_only=True)


def test_WITHOUT_THE_SWITCH_A_RECORD_STAGES_AS_BEFORE(kl):
    out = _big(kl)
    rec = build_document_leaf("BK", out["kuri"], mime_type="video/mp4", label="big.mp4")
    before = set(kl._t["chain"].arikuris.get(CID, []))
    kl.stage_record("/v/big.yobj", json.dumps(rec).encode(), recorded_at=T,
                    derivative_kuris=out["derivative_kuris"])
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    added = set(kl._t["chain"].arikuris.get(CID, [])) - before
    assert set(out["held_kuris"]) <= added


# ---- the review's findings (each fails on the mutant it names) ---------------------------------------------

def _declared(out, book="BK", **over):
    ch = {"chunks": out["chunks"], "size": out["size"]}
    ch.update(over)
    return build_document_leaf(book, out["kuri"], mime_type="video/mp4", label="big.mp4", chunked=ch)


def _attested_after_push(kl, before):
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    return set(kl._t["chain"].arikuris.get(CID, [])) - before


def test_A_GENERATOR_OF_KURIS_IS_NOT_SPENT_BY_THE_GUARD(kl):
    out = _big(kl)
    before = set(kl._t["chain"].arikuris.get(CID, []))
    kl.stage_record("/v/big.yobj", json.dumps(_declared(out)).encode(), recorded_at=T,
                    derivative_kuris=(k for k in out["attest_kuris"]), attest_manifest_only=True)
    assert out["kuri"] in _attested_after_push(kl, before)


def test_A_DECLARATION_NAMING_ANOTHER_BOOK_IS_REFUSED(kl):
    out = _big(kl)
    with pytest.raises(ValueError, match="names book"):
        kl.stage_record("/v/big.yobj", json.dumps(_declared(out, book="OTHER")).encode(), recorded_at=T,
                        derivative_kuris=out["attest_kuris"], attest_manifest_only=True)


@pytest.mark.parametrize("over", [{"chunks": 4}, {"size": 4 * CHUNK + 4}])
def test_A_DECLARATION_THE_MANIFEST_CONTRADICTS_IS_REFUSED_BEFORE_IT_SEALS(kl, over):
    out = _big(kl)
    with pytest.raises(ValueError, match="declares"):
        kl.stage_record("/v/big.yobj", json.dumps(_declared(out, **over)).encode(), recorded_at=T,
                        derivative_kuris=out["attest_kuris"], attest_manifest_only=True)


def test_A_THUMBNAIL_THAT_IS_NOT_ATTESTED_IS_REFUSED(kl):
    from content.files import ypath_for
    out = _big(kl)
    thumb = kl.put_blob(b"a small picture")
    rec = _declared(out)
    rec["thumbnail"] = {"ypath": ypath_for("BK", thumb)}
    with pytest.raises(ValueError, match="thumbnail"):
        kl.stage_record("/v/big.yobj", json.dumps(rec).encode(), recorded_at=T,
                        derivative_kuris=out["attest_kuris"], attest_manifest_only=True)
    kl.stage_record("/v/big.yobj", json.dumps(rec).encode(), recorded_at=T,
                    derivative_kuris=[*out["attest_kuris"], thumb], attest_manifest_only=True)


def test_AN_EDIT_THAT_DROPS_THE_DECLARATION_IS_REFUSED_AND_ONE_THAT_KEEPS_IT_LANDS(kl):
    out = _big(kl)
    rec = _declared(out)
    kl.stage_record("/v/big.yobj", json.dumps(rec).encode(), recorded_at=T,
                    derivative_kuris=out["attest_kuris"], attest_manifest_only=True)
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    stripped = json.loads(json.dumps(rec))
    for k in ("layout", "chunks", "size"):
        stripped["source"].pop(k, None)
    stripped["label"] = "renamed.mp4"
    with pytest.raises(ValueError, match="keep the record's chunked declaration"):
        kl.restage_record("/v/big.yobj", json.dumps(stripped).encode(), recorded_at=T)
    kept = json.loads(json.dumps(rec))
    kept["label"] = "renamed.mp4"
    kl.restage_record("/v/big.yobj", json.dumps(kept).encode(), recorded_at=T)
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
