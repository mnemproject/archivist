"""Phase 2 of docs/flat-commit-fee-plan.md: copies and checks follow a record's DECLARED chunked layout.

The book here is written the way phase 5 will write: the record declares its chunked source and ONLY the
manifest is attested — no chunk is on the chain. The media copier must still bring every chunk (it follows
the declaration, never a trial open), and the completeness check must name a chunk the copy lacks."""
import io
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_kilai_window import CID, KEY, _origin, _shallow  # noqa: E402

from content import chunked, navigate  # noqa: E402
from content.completeness import check_complete  # noqa: E402
from content.kilai import copy_record_media  # noqa: E402
from content.leaf import build_document_leaf  # noqa: E402
from content.store import ContentStore, LocalDirBackend  # noqa: E402

T = "2026-11-18T10:00:00Z"
CHUNK = 4096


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
    src = origin_s.book_store("BK")
    return {"tmp": tmp_path, "src": src, "root": root, "out": out, "single": single, "chain": chain,
            "mnembook": origin_s.mnembook,
            "chunks": out["derivative_kuris"][:-1], "manifest": out["kuri"]}


def _dest(book, name):
    return ContentStore(LocalDirBackend(str(book["tmp"] / name)))


def _leaves(book, store):
    from content.replicate import sync_tree
    sync_tree(book["src"], store, book["root"])
    return list(navigate.walk_leaves(store, book["root"]))


def test_ONLY_THE_MANIFEST_IS_ON_CHAIN_IN_THIS_BOOK(book):
    attested = set(book["chain"].arikuris.get(CID, []))
    assert book["manifest"] in attested and not set(book["chunks"]) & attested


def test_THE_COPIER_BRINGS_EVERY_CHUNK_OF_A_DECLARED_FILE(book):
    dest = _dest(book, "copy")
    leaves = _leaves(book, dest)
    rep = copy_record_media(book["src"], dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert not rep.invalid and not rep.unavailable
    assert all(dest.has(k) for k in [*book["chunks"], book["manifest"], book["single"]])
    done = check_complete(dest, dest.has, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert done.complete, done.summary()
    assert (done.records, done.files, done.chunked) == (2, 2, 1)
    assert done.objects == len(book["chunks"]) + 2


def test_THE_CHECK_NAMES_THE_FILE_AND_CHUNK_A_COPY_LACKS(book):
    dest = _dest(book, "copy")
    leaves = _leaves(book, dest)
    copy_record_media(book["src"], dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    gone = book["chunks"][2]
    have = lambda k: k != gone and dest.has(k)                       # noqa: E731 — a copy missing one chunk
    rep = check_complete(dest, have, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert not rep.complete and [(m.record, m.what, m.kuri) for m in rep.missing] == [("/v/big.yobj", "chunk", gone)]


def test_A_DECLARATION_THE_MANIFEST_CONTRADICTS_IS_A_PROBLEM_NOT_A_COPY(book, tmp_path):
    """A record that declares more chunks than its manifest lists: never copied as if it held, and named."""
    (tmp_path / "liar").mkdir()
    origin_s, chain = _origin(tmp_path / "liar")
    kl = _shallow(tmp_path / "liar", origin_s, chain)
    out = kl.put_stream(io.BytesIO(os.urandom(3 * CHUNK)), chunk_size=CHUNK)
    rec = build_document_leaf("BK", out["kuri"], mime_type="video/mp4", label="x",
                              chunked={"chunks": out["chunks"] + 1, "size": out["size"]})
    kl.stage_record("/v/x.yobj", json.dumps(rec).encode(), recorded_at=T, derivative_kuris=out["derivative_kuris"])
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    root = chain.custodian_metadata[CID]
    src = origin_s.book_store("BK")
    dest = ContentStore(LocalDirBackend(str(tmp_path / "liar-copy")))
    from content.replicate import sync_tree
    sync_tree(src, dest, root)
    leaves = list(navigate.walk_leaves(dest, root))
    rep = copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    # the bytes are still copied — a declaration that does not hold never blocks them — and it is reported
    assert dest.has(out["kuri"]) and all(dest.has(c) for c in out["derivative_kuris"])
    assert any("declares it a chunked manifest" in line for line in rep.skipped)
    chk = check_complete(src, src.has, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert not chk.complete and any("declares 4 chunks" in p for p in chk.problems)


def test_AN_UNKNOWN_LAYOUT_IS_SKIPPED_AND_REPORTED_NEVER_GUESSED(book, tmp_path):
    (tmp_path / "odd").mkdir()
    origin_s, chain = _origin(tmp_path / "odd")
    kl = _shallow(tmp_path / "odd", origin_s, chain)
    out = kl.put_stream(io.BytesIO(os.urandom(2 * CHUNK)), chunk_size=CHUNK)
    rec = build_document_leaf("BK", out["kuri"], mime_type="video/mp4", label="x",
                              chunked={"chunks": out["chunks"], "size": out["size"]})
    rec["source"]["layout"] = "chunked-manifest:v9"
    kl.stage_record("/v/x.yobj", json.dumps(rec).encode(), recorded_at=T, derivative_kuris=out["derivative_kuris"])
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    root = chain.custodian_metadata[CID]
    src = origin_s.book_store("BK")
    from content.replicate import sync_tree
    dest = ContentStore(LocalDirBackend(str(tmp_path / "odd-copy")))
    sync_tree(src, dest, root)
    leaves = list(navigate.walk_leaves(dest, root))
    rep = copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert any("chunked-manifest:v9" in s for s in rep.skipped) and not dest.has(out["kuri"])
    chk = check_complete(dest, dest.has, leaves, key=KEY, channel_id=CID, book_uuid="BK",
                         attested=chain.arikuris.get(CID, []))
    assert not chk.complete and any("chunked-manifest:v9" in p for p in chk.problems)   # never "complete"


def test_ATTESTED_ADDRESSES_COVER_FILES_WRITTEN_BEFORE_DECLARATIONS(book):
    """An undeclared record is one object to the check; its chunks are covered by the chain's own list."""
    dest = _dest(book, "copy")
    leaves = _leaves(book, dest)
    copy_record_media(book["src"], dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    stray = "blake3://" + "ee" * 32
    rep = check_complete(dest, dest.has, leaves, key=KEY, channel_id=CID, book_uuid="BK",
                         attested=[*book["chain"].arikuris.get(CID, []), stray, "x://../../etc"])
    missing = {(m.what, m.kuri) for m in rep.missing}
    assert ("attested", stray) in missing                              # an attested address the copy lacks
    assert not any(m.kuri.startswith("x://") for m in rep.missing)     # a malformed one is never asked
    assert not {k for _w, k in missing} & {*book["chunks"], book["manifest"], book["single"]}


def test_A_HOSTILE_DECLARATION_NEVER_STOPS_ANOTHER_RECORDS_FILE_BEING_COPIED(tmp_path):
    """Any writer to a shared book can stage a record declaring someone else's object. The object is still
    copied — content addressing makes that safe — and the conflict is reported."""
    origin_s, chain = _origin(tmp_path)
    kl = _shallow(tmp_path, origin_s, chain)
    x = kl.put_blob(b"an honest plain file" * 30)
    honest = build_document_leaf("BK", x, mime_type="text/plain", label="honest.txt")
    hostile = build_document_leaf("BK", x, mime_type="video/mp4", label="hostile", chunked={"chunks": 1, "size": 1})
    kl.stage_record("/v/a.yobj", json.dumps(honest).encode(), recorded_at=T, derivative_kuris=[x])
    kl.stage_record("/v/b.yobj", json.dumps(hostile).encode(), recorded_at=T, derivative_kuris=[x])
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    root = chain.custodian_metadata[CID]
    src = origin_s.book_store("BK")
    from content.replicate import sync_tree
    dest = ContentStore(LocalDirBackend(str(tmp_path / "copy")))
    sync_tree(src, dest, root)
    leaves = list(navigate.walk_leaves(dest, root))
    rep = copy_record_media(src, dest, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert dest.has(x) and not rep.invalid
    assert any("declares it a chunked manifest" in line for line in rep.skipped)


def test_A_MISSING_MANIFEST_IS_REPORTED_NOT_RAISED(book):
    dest = _dest(book, "copy")
    leaves = _leaves(book, dest)                                       # records only: no media copied
    rep = check_complete(dest, dest.has, leaves, key=KEY, channel_id=CID, book_uuid="BK")
    assert not rep.complete
    assert ("/v/big.yobj", "manifest", book["manifest"]) in [(m.record, m.what, m.kuri) for m in rep.missing]


# ---- phase 3: the copiers bring a declared file's chunks though no chunk is on chain ------------------------

def _inv(tmp, name, root):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                    "physical", "tests"))
    from _invkit import make_book
    from content.storage import build_storage
    inv = make_book(tmp / name)
    rec = build_storage("harddisk", status="online", fixity_anchor=root, stores="mnem://BK/",
                        serial_number="SRC-1", accessioned_at="2026-10-01", media_lifetime="P5Y")
    inv.put_asset(rec["uuid"], rec, signer="op")
    return inv, rec["uuid"]


def test_THE_PRESERVATION_COPY_BRINGS_DECLARED_CHUNKS_WITH_THE_KEY(book):
    from physical.preservation import replicate_book
    inv, acc = _inv(book["tmp"], "inv-p", book["root"])
    dest = _dest(book, "pres")
    res = replicate_book(inv, source_accession=acc, src_store=book["src"], dest_store=dest,
                         dest_storage_kind="harddisk", signer="op", root_kuri=book["root"], home_book_uuid="BK",
                         dest_serial_number="DST-1", chain=book["mnembook"], channel_id=CID, key=KEY)
    assert res.media_verified is True and res.complete, res.media_note
    assert all(dest.has(k) for k in [*book["chunks"], book["manifest"], book["single"]])


def test_MIGRATION_MOVES_DECLARED_CHUNKS_BEFORE_ANY_DELETE(book):
    import shutil

    from physical.preservation import migrate_book
    src_dir = book["tmp"] / "mig-src"
    shutil.copytree(str(book["src"].backend.root), str(src_dir))
    src = ContentStore(LocalDirBackend(str(src_dir)))
    dest = _dest(book, "mig-dest")
    inv, acc = _inv(book["tmp"], "inv-m", book["root"])
    res = migrate_book(inv, source_accession=acc, src_store=src, dest_store=dest, dest_storage_kind="harddisk",
                       signer="op", root_kuri=book["root"], home_book_uuid="BK", dest_serial_number="DST-1",
                       chain=book["mnembook"], channel_id=CID, key=KEY)
    assert res.done and not res.refused, res
    assert all(dest.has(k) for k in [*book["chunks"], book["manifest"]])
    assert set(book["chunks"]) <= set(res.report.deleted)              # released only once verified at dest


def test_STACK_REPLICATION_BRINGS_DECLARED_CHUNKS(book):
    from content.completeness import check_complete
    from content.replicate import list_attested, sync_attested, sync_tree
    from content.completeness import with_declared
    dest = _dest(book, "stack")
    sync_tree(book["src"], dest, book["root"])
    att, _err = list_attested(book["mnembook"], CID, book="BK", covers=book["root"])
    full, note = with_declared(book["src"], book["root"], att, key=KEY, channel_id=CID, book_uuid="BK")
    assert not note and set(book["chunks"]) <= set(full)
    sync_attested(book["src"], dest, full, book="BK")
    chk = check_complete(dest, dest.has, list(navigate.walk_leaves(dest, book["root"])), key=KEY, channel_id=CID,
                         book_uuid="BK", attested=att)
    assert chk.complete, chk.summary()


# ---- phase 3 review: a migration never releases a manifest whose chunks could not be accounted for ---------

def _migrate_declared(book, name, **kw):
    import shutil

    from physical.preservation import migrate_book
    src_dir = book["tmp"] / (name + "-src")
    shutil.copytree(str(book["src"].backend.root), str(src_dir))
    src = ContentStore(LocalDirBackend(str(src_dir)))
    dest = _dest(book, name + "-dest")
    inv, acc = _inv(book["tmp"], name + "-inv", book["root"])
    args = dict(dest_storage_kind="harddisk", signer="op", root_kuri=book["root"], home_book_uuid="BK",
                dest_serial_number="DST-1")
    args.update(kw)
    res = migrate_book(inv, source_accession=acc, src_store=src, dest_store=dest, **args)
    return res, src, dest


def test_A_MIGRATION_WITH_A_LIST_BUT_NO_CHANNEL_REFUSES(book):
    att = book["mnembook"].list_arikuris(CID)
    res, src, _dest_store = _migrate_declared(book, "mig-nochan", arikuris=att, key=KEY)
    assert not res.done and "no channel_id" in (res.refused or "")
    assert src.has(book["manifest"]) and all(src.has(c) for c in book["chunks"])


def test_A_MIGRATION_WITH_THE_WRONG_KEY_REFUSES(book):
    from content.crypto import generate_key
    res, src, _dest_store = _migrate_declared(book, "mig-wrongkey", chain=book["mnembook"], channel_id=CID,
                                              key=generate_key())
    assert not res.done and "does not open with this book's key" in (res.refused or "")
    assert src.has(book["manifest"]) and all(src.has(c) for c in book["chunks"])


def test_A_PRESERVATION_COPY_WITH_THE_WRONG_KEY_IS_NOT_VERIFIED(book):
    from content.crypto import generate_key
    from physical.preservation import replicate_book
    inv, acc = _inv(book["tmp"], "inv-wk", book["root"])
    res = replicate_book(inv, source_accession=acc, src_store=book["src"], dest_store=_dest(book, "pres-wk"),
                         dest_storage_kind="harddisk", signer="op", root_kuri=book["root"], home_book_uuid="BK",
                         dest_serial_number="DST-1", chain=book["mnembook"], channel_id=CID, key=generate_key())
    assert res.media_verified is False and not res.complete


def test_A_DECLARATION_THAT_DOES_NOT_HOLD_BLOCKS_THE_MIGRATION(tmp_path):
    (tmp_path / "b").mkdir()
    origin_s, chain = _origin(tmp_path / "b")
    kl = _shallow(tmp_path / "b", origin_s, chain)
    out = kl.put_stream(io.BytesIO(os.urandom(3 * CHUNK)), chunk_size=CHUNK)
    rec = build_document_leaf("BK", out["kuri"], mime_type="video/mp4", label="x",
                              chunked={"chunks": out["chunks"] + 1, "size": out["size"]})
    kl.stage_record("/v/x.yobj", json.dumps(rec).encode(), recorded_at=T, derivative_kuris=[out["kuri"]])
    assert kl.push_shallow(signer="op", committed_at=T).kind == "fast_forward"
    root = chain.custodian_metadata[CID]
    src = origin_s.book_store("BK")
    book = {"tmp": tmp_path, "src": src, "root": root}
    res, src2, _d = _migrate_declared(book, "mig-liar", chain=origin_s.mnembook, channel_id=CID, key=KEY)
    assert not res.done and "could not be honoured" in (res.refused or "")
    assert src2.has(out["kuri"])
