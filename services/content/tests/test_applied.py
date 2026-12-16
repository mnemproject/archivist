"""`content.applied` — apply a folder's metadata to get the files it describes, over a REAL tree (TreeBook on
a local store, sealed with a real key). Each rule in the module docstring is a test: a record becomes the
file it names, a plain leaf stays itself, a pure-metadata yObj stays JSON, dot-folders / cross-book /
malformed / shadowed records are skipped and NAMED, and `materialize` ∘ import is the identity on a folder."""
from __future__ import annotations

import json
import os

import pytest

from content import applied
from content.archiver import Archiver
from content.chunked import ChunkedBlobError
from content.distributable import REPORT_YTYPE
from content.crypto import generate_key
from content.files import ypath_for
from content.navigate import resolve
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

BOOK, CID = "RB", 7
JPEG = b"\xff\xd8\xff\xe0 not really a jpeg, but bytes the record names"


class _FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass


@pytest.fixture()
def rig(tmp_path):
    key = generate_key()
    arch = Archiver(ContentStore(LocalDirBackend(str(tmp_path / "store"))), _FakeMnembook())
    book = TreeBook(arch, channel_id=CID, book_uuid=BOOK)
    r = type("R", (), {})()
    r.key, r.arch, r.book, r.tmp = key, arch, book, tmp_path
    r.unseal = lambda kuri, raw: arch.unseal(kuri, raw, CID, key=key)
    return r


def _file(r, path, data, **kw):
    r.book.file(path, data, key=r.key, signer="s", **kw)


def _record(r, path, data, *, mime="image/jpeg", book=BOOK, public=False):
    kuri = r.arch.archive(data, CID, key=r.key)
    rec = {"label": path.rsplit("/", 1)[-1][:-5], "source": {"ypath": ypath_for(book, kuri), "mime_type": mime,
                                                             "size": len(data)}}
    _file(r, path, json.dumps(rec).encode(), public=public)
    return kuri


def _folder(r, path):
    return resolve(r.book.store, r.book.root_kuri, path)


def _plan(r, path="/site"):
    return applied.plan(r.book.store, _folder(r, path), r.unseal, book_uuid=BOOK)


def test_A_RECORD_APPLIES_TO_THE_FILE_IT_NAMES_AND_A_PLAIN_LEAF_STAYS_ITSELF(rig):
    _record(rig, "/site/images/a.jpg.yobj", JPEG)
    _file(rig, "/site/index.html", b"<h1>hi</h1>")
    entries, skipped = _plan(rig)
    assert set(entries) == {"/images/a.jpg", "/index.html"} and skipped == {}
    a = entries["/images/a.jpg"]
    assert a.record and a.leaf == "/images/a.jpg.yobj" and a.mime == "image/jpeg" and a.size == len(JPEG)
    assert applied.read(rig.book.store, a, rig.unseal, book_uuid=BOOK) == JPEG
    idx = entries["/index.html"]
    assert not idx.record and idx.mime == "text/html"
    assert applied.read(rig.book.store, idx, rig.unseal, book_uuid=BOOK) == b"<h1>hi</h1>"


def test_A_CLEARTEXT_RECORD_APPLIES_THE_SAME_AS_A_SEALED_ONE(rig):
    _record(rig, "/site/b.png.yobj", b"png bytes", mime="image/png", public=True)
    entries, _ = _plan(rig)
    assert applied.read(rig.book.store, entries["/b.png"], rig.unseal, book_uuid=BOOK) == b"png bytes"


def test_A_PURE_METADATA_YOBJ_STAYS_A_YOBJ(rig):
    _file(rig, "/site/data/actant.yobj", json.dumps({"display_name": "Li Wei"}).encode())
    _file(rig, "/site/data/card.json.yobj", json.dumps({"no": "source"}).encode())
    entries, skipped = _plan(rig)
    assert set(entries) == {"/data/actant.yobj", "/data/card.json.yobj"} and skipped == {}
    assert json.loads(applied.read(rig.book.store, entries["/data/actant.yobj"], rig.unseal, book_uuid=BOOK)) == {"display_name": "Li Wei"}


def test_DOT_FOLDERS_AND_DOT_FILES_ARE_NEVER_APPLIED(rig):
    _file(rig, "/site/.links/ab/j.yobj", b"{}")
    _file(rig, "/site/.env", b"SECRET=1")
    _file(rig, "/site/ok.txt", b"ok")
    entries, skipped = _plan(rig)
    assert set(entries) == {"/ok.txt"}
    assert skipped == {"/.links": applied.SKIP_DOT, "/.env": applied.SKIP_DOT}       # never descended into


def test_A_RECORD_WHOSE_SOURCE_IS_IN_ANOTHER_BOOK_IS_SKIPPED_AND_NAMED(rig):
    _record(rig, "/site/x.jpg.yobj", JPEG, book="OTHER")
    entries, skipped = _plan(rig)
    assert entries == {} and skipped == {"/x.jpg.yobj": applied.SKIP_CROSS_BOOK}


def test_A_MALFORMED_SOURCE_IS_SKIPPED_NOT_SERVED_AS_JSON(rig):
    _file(rig, "/site/x.jpg.yobj", json.dumps({"source": {"ypath": "files/no-book"}}).encode())
    entries, skipped = _plan(rig)
    assert entries == {} and skipped == {"/x.jpg.yobj": applied.SKIP_BAD_SOURCE}


def test_A_PLAIN_LEAF_WINS_OVER_A_RECORD_FOR_THE_SAME_NAME(rig):
    _file(rig, "/site/a.jpg", b"the plain file")
    _record(rig, "/site/a.jpg.yobj", JPEG)
    entries, skipped = _plan(rig)
    assert applied.read(rig.book.store, entries["/a.jpg"], rig.unseal, book_uuid=BOOK) == b"the plain file"
    assert skipped["/a.jpg.yobj"].startswith(applied.SKIP_SHADOWED)


def test_THE_VIEW_IS_A_FUNCTION_OF_THE_FOLDER_KURI(rig):
    _record(rig, "/site/a.jpg.yobj", JPEG)
    before = _folder(rig, "/site")
    _record(rig, "/site/a.jpg.yobj", b"a newer photo")
    after = _folder(rig, "/site")
    assert before != after
    old = applied.plan(rig.book.store, before, rig.unseal, book_uuid=BOOK)[0]["/a.jpg"]
    new = applied.plan(rig.book.store, after, rig.unseal, book_uuid=BOOK)[0]["/a.jpg"]
    assert applied.read(rig.book.store, old, rig.unseal, book_uuid=BOOK) == JPEG               # a pinned kuri never changes
    assert applied.read(rig.book.store, new, rig.unseal, book_uuid=BOOK) == b"a newer photo"


def test_MATERIALIZE_OF_AN_IMPORTED_FOLDER_IS_THE_FOLDER(rig):
    src = {"index.html": b"<script src=gallery.js></script>", "gallery.js": b"fetch('/_mnem/list')",
           "images/one.jpg": JPEG, "images/two.webp": b"webp", "notes/readme.txt": b"plain"}
    for rel, data in src.items():
        if rel.startswith("images/"):
            _record(rig, f"/site/{rel}.yobj", data)                             # media arrive as records
        else:
            _file(rig, f"/site/{rel}", data)                                     # code arrives as files
    _file(rig, "/elsewhere.txt", b"not under the site folder")
    out = applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(rig.tmp / "out"),
                              book_uuid=BOOK)
    got = {}
    for dirpath, _dirs, files in os.walk(out.dest):
        for f in files:
            full = os.path.join(dirpath, f)
            got[os.path.relpath(full, out.dest)] = open(full, "rb").read()
    assert got == src and out.skipped == {}
    assert out.bytes_written == sum(len(v) for v in src.values())


def test_MATERIALIZE_IS_ALL_OR_NOTHING(rig, monkeypatch):
    _file(rig, "/site/a.txt", b"a")
    dest = rig.tmp / "out"
    dest.mkdir()
    (dest / "keep.txt").write_bytes(b"previous")

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(applied, "read", boom)
    with pytest.raises(RuntimeError):
        applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(dest), book_uuid=BOOK)
    assert (dest / "keep.txt").read_bytes() == b"previous"
    assert not any(p.name.endswith("applied-staging") for p in rig.tmp.iterdir())


def test_A_CHUNKED_BLOB_IS_STREAMED_WHEN_A_READER_IS_GIVEN_AND_NAMED_WHEN_NOT(rig):
    kuri = _record(rig, "/site/big.mp4.yobj", b"x", mime="video/mp4")

    def unseal(k, raw):
        if k == kuri:
            raise ChunkedBlobError.__new__(ChunkedBlobError)
        return rig.unseal(k, raw)
    folder = _folder(rig, "/site")
    out = applied.materialize(rig.book.store, folder, unseal, str(rig.tmp / "a"), book_uuid=BOOK)
    assert out.files == () and "chunked" in out.skipped["/big.mp4.yobj"]
    out = applied.materialize(rig.book.store, folder, unseal, str(rig.tmp / "b"), book_uuid=BOOK,
                              open_blob=lambda k: iter([b"part1", b"part2"]) if k == kuri else iter(()))
    assert out.files == ("/big.mp4",) and (rig.tmp / "b" / "big.mp4").read_bytes() == b"part1part2"


@pytest.mark.parametrize("path,ok", [("/a/b.txt", True), ("/a/../b", False), ("/a//b", False), ("/a\\b", False),
                                     ("/a/\x01", False), ("/", False)])
def test_SAFE_RELPATH(path, ok):
    assert (applied.safe_relpath(path) is not None) == ok


def test_AN_EMPTY_FOLDER_KURI_IS_AN_EMPTY_VIEW(rig):
    assert applied.plan(rig.book.store, None, rig.unseal, book_uuid=BOOK) == ({}, {})


# ---- the W0 gate's findings, each pinned ------------------------------------------------------------------

class _Counting:
    def __init__(self, store):
        self.inner, self.gets = store, []

    def get(self, kuri):
        self.gets.append(kuri)
        return self.inner.get(kuri)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_PLAN_NEVER_READS_A_PLAIN_LEAFS_BYTES(rig):
    plain = rig.book.file("/site/big.bin", b"x" * 1000, key=rig.key, signer="s")
    _record(rig, "/site/a.jpg.yobj", JPEG)
    counting = _Counting(rig.book.store)
    applied.plan(counting, _folder(rig, "/site"), rig.unseal, book_uuid=BOOK)
    assert plain not in counting.gets


def test_A_WRAPPER_AT_A_PLAIN_NAME_NEVER_REACHES_ANOTHER_BOOK(rig):
    other = rig.arch.archive(b"other book bytes", CID, key=rig.key)
    _file(rig, "/site/pic.jpg", json.dumps({"source": {"ypath": ypath_for("OTHER", other)}}).encode(), public=True)
    entries, _ = _plan(rig)
    assert applied.read(rig.book.store, entries["/pic.jpg"], rig.unseal, book_uuid=BOOK) is None
    out = applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(rig.tmp / "o"), book_uuid=BOOK)
    assert out.files == () and out.skipped["/pic.jpg"] == applied.SKIP_UNREADABLE


def test_A_SAME_BOOK_WRAPPER_AT_A_PLAIN_NAME_IS_ITS_CONTENT(rig):
    mine = rig.arch.archive(b"wrapped bytes", CID, key=rig.key)
    _file(rig, "/site/pic.jpg", json.dumps({"source": {"ypath": ypath_for(BOOK, mine)}}).encode(), public=True)
    entries, _ = _plan(rig)
    assert applied.content_kuri(rig.book.store, entries["/pic.jpg"], book_uuid=BOOK) == mine
    assert applied.read(rig.book.store, entries["/pic.jpg"], rig.unseal, book_uuid=BOOK) == b"wrapped bytes"


def test_A_CHUNKED_BLOB_BEHIND_A_WRAPPER_IS_STREAMED_BY_THE_CONTENTS_KURI(rig):
    mine = rig.arch.archive(b"x", CID, key=rig.key)
    _file(rig, "/site/movie.mp4", json.dumps({"source": {"ypath": ypath_for(BOOK, mine)}}).encode(), public=True)

    def unseal(k, raw):
        if k == mine:
            raise ChunkedBlobError.__new__(ChunkedBlobError)
        return rig.unseal(k, raw)
    asked = []
    out = applied.materialize(rig.book.store, _folder(rig, "/site"), unseal, str(rig.tmp / "o"), book_uuid=BOOK,
                              open_blob=lambda k: asked.append(k) or iter([b"streamed"]))
    assert asked == [mine] and out.files == ("/movie.mp4",)


# The destination guard is tested as a PURE check — never by pointing a real materialize at `/`, a home or a
# working directory: if the guard ever regressed, such a test would do the very damage it exists to prevent.
@pytest.mark.parametrize("where", ["root", "home", "cwd", "cwd-parent"])
def test_THE_GUARD_REFUSES_A_DESTINATION_IT_MUST_NEVER_REPLACE(where, tmp_path, monkeypatch):
    home, cwd = tmp_path / "home", tmp_path / "home" / "work" / "proj"
    cwd.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(os, "getcwd", lambda: str(cwd))
    dest = {"root": "/", "home": str(home), "cwd": str(cwd), "cwd-parent": str(cwd.parent)}[where]
    with pytest.raises(ValueError):
        applied._refuse_dest(os.path.abspath(dest))


def test_MATERIALIZE_RUNS_THE_GUARD_BEFORE_TOUCHING_ANYTHING(rig, monkeypatch):
    work = rig.tmp / "work"
    (work / "proj").mkdir(parents=True)
    (work / "keep.txt").write_bytes(b"keep")
    monkeypatch.setattr(os, "getcwd", lambda: str(work / "proj"))          # a fake cwd INSIDE tmp
    _file(rig, "/site/a.txt", b"a")
    with pytest.raises(ValueError):
        applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(work), book_uuid=BOOK)
    assert (work / "keep.txt").read_bytes() == b"keep" and sorted(p.name for p in rig.tmp.iterdir()) == ["store", "work"]


def test_MATERIALIZE_REFUSES_A_FILE_OR_SYMLINK_AS_DESTINATION(rig):
    _file(rig, "/site/a.txt", b"a")
    f = rig.tmp / "afile"
    f.write_bytes(b"keep")
    link = rig.tmp / "alink"
    os.symlink(rig.tmp / "nowhere", link)
    for dest in (f, link):
        with pytest.raises(ValueError):
            applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(dest), book_uuid=BOOK)
    assert f.read_bytes() == b"keep"


def test_A_FAILED_SWAP_PUTS_THE_OLD_TREE_BACK(rig, monkeypatch):
    _file(rig, "/site/a.txt", b"new")
    dest = rig.tmp / "out"
    (dest / "locked").mkdir(parents=True)
    (dest / "top.txt").write_bytes(b"previous")
    real = os.rename

    def flaky(src, dst):
        if ".applied-" in os.path.basename(str(src)):
            raise OSError("the swap failed")
        return real(src, dst)
    monkeypatch.setattr(os, "rename", flaky)
    with pytest.raises(OSError):
        applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(dest), book_uuid=BOOK)
    assert (dest / "top.txt").read_bytes() == b"previous" and (dest / "locked").is_dir()
    assert sorted(p.name for p in rig.tmp.iterdir()) == ["out", "store"]     # no staging, no backup left


def test_A_SUCCESSFUL_SWAP_REPLACES_THE_OLD_TREE_AND_LEAVES_NOTHING_BESIDE_IT(rig):
    _file(rig, "/site/a.txt", b"new")
    dest = rig.tmp / "out"
    dest.mkdir()
    (dest / "stale.txt").write_bytes(b"old")
    applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(dest), book_uuid=BOOK)
    assert sorted(p.name for p in dest.iterdir()) == ["a.txt"]
    assert sorted(p.name for p in rig.tmp.iterdir()) == ["out", "store"]


def test_A_RECORD_NAMED_LIKE_A_FOLDER_IS_SKIPPED_NOT_A_CRASH(rig):
    _record(rig, "/site/x.yobj", JPEG)
    _file(rig, "/site/x/y.txt", b"y")
    entries, skipped = _plan(rig)
    assert set(entries) == {"/x/y.txt"} and skipped == {"/x.yobj": applied.SKIP_FOLDER_NAME}
    out = applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(rig.tmp / "o"), book_uuid=BOOK)
    assert out.files == ("/x/y.txt",)


def test_AN_UNREADABLE_YOBJ_IS_SKIPPED_NOT_SERVED_AS_JSON(rig):
    rig.book.file("/site/broken.json.yobj", b"\x00 not json, not sealed by this key", key=generate_key(), signer="s")
    entries, skipped = _plan(rig)
    assert entries == {} and skipped == {"/broken.json.yobj": applied.SKIP_UNREADABLE}


def test_AN_EMPTY_FILE_HAS_SIZE_ZERO(rig):
    _file(rig, "/site/empty.txt", b"")
    entries, _ = _plan(rig)
    assert entries["/empty.txt"].size == 0


# ---- the W0 gate's second round ------------------------------------------------------------------------

def _fake_home_and_cwd(tmp_path, monkeypatch):
    home, cwd = tmp_path / "h" / "home", tmp_path / "h" / "home" / "work" / "proj"
    cwd.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(os, "getcwd", lambda: str(cwd))
    return home, cwd


def test_THE_GUARD_COMPARES_DIRECTORIES_NOT_SPELLINGS(tmp_path, monkeypatch):
    home, cwd = _fake_home_and_cwd(tmp_path, monkeypatch)
    link = tmp_path / "alias"
    os.symlink(home, link)
    for spelling in ("//" + str(home).lstrip("/"), str(link / "work" / "proj"), str(link / "work"),
                     str(home) + "/./work/../work/proj", str(tmp_path / "h")):       # the last: home's parent
        with pytest.raises(ValueError):
            applied._refuse_dest(spelling)


def test_THE_GUARD_LETS_A_FRESH_OR_UNRELATED_DIRECTORY_THROUGH(tmp_path, monkeypatch):
    _fake_home_and_cwd(tmp_path, monkeypatch)
    (tmp_path / "elsewhere").mkdir()
    applied._refuse_dest(str(tmp_path / "elsewhere"))
    applied._refuse_dest(str(tmp_path / "not-yet"))


def test_THE_MATERIALIZED_ROOT_IS_READABLE_BY_OTHERS(rig):
    _file(rig, "/site/a.txt", b"a")
    out = applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(rig.tmp / "o"), book_uuid=BOOK)
    assert os.stat(out.dest).st_mode & 0o777 == 0o755


def test_A_FILE_AND_A_FOLDER_EQUAL_BUT_FOR_CASE_ARE_NOT_BOTH_WRITTEN(rig):
    _file(rig, "/site/A", b"file")
    _file(rig, "/site/a/b.txt", b"in a folder")
    out = applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(rig.tmp / "o"), book_uuid=BOOK)
    assert out.files == ("/A",) and "case" in out.skipped["/a/b.txt"]


def test_TWO_FOLDERS_EQUAL_BUT_FOR_CASE_DO_NOT_MERGE(rig):
    _file(rig, "/site/Dir/x.txt", b"x")
    _file(rig, "/site/dir/y.txt", b"y")
    out = applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(rig.tmp / "o"), book_uuid=BOOK)
    assert out.files == ("/Dir/x.txt",) and "case" in out.skipped["/dir/y.txt"]


def test_TWO_FILES_EQUAL_BUT_FOR_CASE_ARE_NOT_BOTH_WRITTEN(rig):
    _file(rig, "/site/A.txt", b"upper")
    _file(rig, "/site/a.txt", b"lower")
    out = applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(rig.tmp / "o"), book_uuid=BOOK)
    assert out.files == ("/A.txt",) and "case" in out.skipped["/a.txt"]


def test_A_RECORD_NAMED_LIKE_A_DEEPER_FOLDER_IS_SKIPPED(rig):
    _record(rig, "/site/a.yobj", JPEG)
    _file(rig, "/site/a/b/c.txt", b"c")
    entries, skipped = _plan(rig)
    assert set(entries) == {"/a/b/c.txt"} and skipped == {"/a.yobj": applied.SKIP_FOLDER_NAME}


def test_TWO_LEAVES_OF_ONE_NAME_ARE_BOTH_LEFT_OUT(rig, monkeypatch):
    _file(rig, "/site/x.txt", b"one")
    real = applied._walk

    def doubled(store, kuri):
        for p, v in real(store, kuri):
            yield p, v
            if p == "/x.txt":
                yield p, v
    monkeypatch.setattr(applied, "_walk", doubled)
    entries, skipped = _plan(rig)
    assert "/x.txt" not in entries and skipped == {"/x.txt": applied.SKIP_DUPLICATE}


def test_THE_GUARD_PROTECTS_THE_REAL_ANCESTORS_OF_A_SYMLINKED_CWD(tmp_path, monkeypatch):
    real = tmp_path / "disk" / "real" / "work"
    real.mkdir(parents=True)
    os.symlink(tmp_path / "disk" / "real", tmp_path / "alias")
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    monkeypatch.setattr(os, "getcwd", lambda: str(tmp_path / "alias" / "work"))     # cwd spelled through the link
    with pytest.raises(ValueError):
        applied._refuse_dest(str(tmp_path / "disk"))           # an ancestor of the REAL cwd, not of its spelling



# ---- the W0 gate's third round ---------------------------------------------------------------------------

def test_A_DEST_THROUGH_A_SYMLINK_AND_UP_IS_REFUSED_AND_THE_CWD_SURVIVES(rig, monkeypatch):
    cwd = rig.tmp / "work" / "proj"
    cwd.mkdir(parents=True)
    (cwd / "precious.txt").write_bytes(b"keep")
    far = rig.tmp / "far" / "x" / "y"
    far.mkdir(parents=True)
    os.symlink(far, cwd / "sym")
    monkeypatch.setattr(os, "getcwd", lambda: str(cwd))          # abspath() resolves against this fake cwd
    monkeypatch.setenv("HOME", str(rig.tmp / "elsewhere"))
    _file(rig, "/site/a.txt", b"a")
    for dest in (str(cwd / "sym" / ".."), "sym/.."):
        with pytest.raises(ValueError):
            applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, dest, book_uuid=BOOK)
    assert (cwd / "precious.txt").read_bytes() == b"keep"


def test_THE_GUARD_PROTECTS_HOME_ON_ITS_OWN(tmp_path, monkeypatch):
    home, cwd = tmp_path / "users" / "me", tmp_path / "workspace" / "job"
    home.mkdir(parents=True)
    cwd.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(os, "getcwd", lambda: str(cwd))
    for dest in (home, home.parent):
        with pytest.raises(ValueError):
            applied._refuse_dest(str(dest))


def test_A_FILE_EQUAL_BUT_FOR_CASE_TO_A_FOLDER_WRITTEN_BEFORE_IT_IS_SKIPPED(rig):
    _file(rig, "/site/B/x.txt", b"x")
    _file(rig, "/site/b", b"file")
    out = applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(rig.tmp / "o"), book_uuid=BOOK)
    assert out.files == ("/B/x.txt",) and "case" in out.skipped["/b"]


def test_A_DEST_THAT_CLIMBS_IS_REFUSED_EVEN_WHEN_HARMLESS(rig):
    _file(rig, "/site/a.txt", b"a")
    with pytest.raises(ValueError, match="climbs"):
        applied.materialize(rig.book.store, _folder(rig, "/site"), rig.unseal, str(rig.tmp / "a" / ".." / "b"),
                            book_uuid=BOOK)


# ---- the publishable view: withhold=True (W2a) ---------------------------------------------------------

def _wplan(r, path="/site"):
    return applied.plan(r.book.store, _folder(r, path), r.unseal, book_uuid=BOOK, withhold=True)


def test_WITHHOLD_IS_OFF_BY_DEFAULT(rig):
    _file(rig, "/site/a.jpg.yobj", json.dumps({"non_distributable": True, "source": {
        "ypath": ypath_for(BOOK, rig.arch.archive(b"a", CID, key=rig.key))}}).encode())
    assert "/a.jpg" in _plan(rig)[0] and "/a.jpg" not in _wplan(rig)[0]


def test_WITHHOLD_DROPS_A_RECORD_MARKED_NON_DISTRIBUTABLE(rig):
    k = rig.arch.archive(b"private", CID, key=rig.key)
    _file(rig, "/site/p.jpg.yobj", json.dumps({"non_distributable": True, "source": {"ypath": ypath_for(BOOK, k)}}).encode())
    _record(rig, "/site/ok.jpg.yobj", JPEG)
    entries, skipped = _wplan(rig)
    assert set(entries) == {"/ok.jpg"} and skipped["/p.jpg.yobj"] == applied.SKIP_WITHHELD


def test_WITHHOLD_FOLLOWS_A_REPORT_TO_ITS_MEDIA_AND_DROPS_THE_REPORT(rig):
    _record(rig, "/site/talks/talk.mp4.yobj", b"video", mime="video/mp4")
    _record(rig, "/site/talks/open.mp4.yobj", b"open", mime="video/mp4")
    _file(rig, "/site/talks/talk.report.yobj", json.dumps({"ytype": REPORT_YTYPE, "uuid": "r1",
                                                          "non_distributable": True, "companions": ["talk.mp4"]}).encode())
    entries, skipped = _wplan(rig)
    assert set(entries) == {"/talks/open.mp4"}
    assert skipped["/talks/talk.mp4.yobj"] == applied.SKIP_WITHHELD


def test_WITHHOLD_DROPS_A_DISTRIBUTABLE_REPORT_TOO(rig):
    _file(rig, "/site/r.report.yobj", json.dumps({"ytype": REPORT_YTYPE, "uuid": "r2", "non_distributable": False}).encode())
    _file(rig, "/site/a.txt", b"a")
    entries, skipped = _wplan(rig)
    assert set(entries) == {"/a.txt"} and skipped["/r.report.yobj"] == applied.SKIP_REPORT


def test_WITHHOLD_FAILS_CLOSED_ON_A_FOLDER_WHOSE_RECORDS_WILL_NOT_READ(rig):
    rig.book.file("/site/odd/broken.yobj", b"sealed under another key", key=generate_key(), signer="s")
    _file(rig, "/site/odd/fine.txt", b"fine elsewhere")
    _file(rig, "/site/other/ok.txt", b"ok")
    entries, skipped = _wplan(rig)
    assert set(entries) == {"/other/ok.txt"}
    assert skipped["/odd/fine.txt"] == applied.SKIP_FOLDER_UNJUDGED


def test_WITHHOLD_JUDGES_A_REFS_TARGET_BY_ITS_OWN_RECORD(rig):
    k = rig.arch.archive(b"private", CID, key=rig.key)
    target = rig.book.file("/elsewhere/p.jpg.yobj", json.dumps({"non_distributable": True, "source": {
        "ypath": ypath_for(BOOK, k)}}).encode(), key=rig.key, signer="s")
    ref = {"ytype": "/ytypes/site_ref/", "target_kuri": target, "target_path": "/elsewhere/p.jpg.yobj",
           "created_at": "2026-11-01T10:00:00Z"}
    _file(rig, "/site/p.jpg.yobj", json.dumps(ref).encode())
    assert _plan(rig)[1]["/p.jpg.yobj"] == applied.SKIP_WITHHELD          # refused in every view, not only here
    entries, skipped = _wplan(rig)
    assert entries == {} and skipped["/p.jpg.yobj"] == applied.SKIP_WITHHELD


# ---- the #805 gate: the withhold pass, edge by edge ------------------------------------------------------

def test_A_DUPLICATED_REPORT_WITHHOLDS_ITS_FOLDER_WHOLE(rig, monkeypatch):
    _record(rig, "/site/t/talk.mp4.yobj", b"video", mime="video/mp4")
    _file(rig, "/site/t/report.yobj", json.dumps({"ytype": REPORT_YTYPE, "uuid": "r", "non_distributable": True,
                                                 "companions": ["talk.mp4"]}).encode())
    _file(rig, "/site/ok/a.txt", b"a")
    real = applied._walk

    def doubled(store, kuri):
        for p, v in real(store, kuri):
            yield p, v
            if p == "/t/report.yobj":
                yield p, v
    monkeypatch.setattr(applied, "_walk", doubled)
    entries, skipped = _wplan(rig)
    assert set(entries) == {"/ok/a.txt"}
    assert skipped["/t/talk.mp4.yobj"] == applied.SKIP_FOLDER_UNJUDGED


def test_A_DOT_NAMED_REPORT_IS_JUDGED_LIKE_ANY_OTHER(rig):
    _record(rig, "/site/t/talk.mp4.yobj", b"video", mime="video/mp4")
    _file(rig, "/site/t/.report.yobj", json.dumps({"ytype": REPORT_YTYPE, "uuid": "r", "non_distributable": True,
                                                  "companions": ["talk.mp4"]}).encode())
    entries, skipped = _wplan(rig)
    assert entries == {} and skipped["/t/talk.mp4.yobj"] == applied.SKIP_WITHHELD


def test_A_LICENCE_THAT_MARKS_ITS_ITEM_WITHHOLDS_IT(rig):
    _record(rig, "/site/t/talk.mp4.yobj", b"video", mime="video/mp4")
    _record(rig, "/site/t/open.mp4.yobj", b"open", mime="video/mp4")
    _file(rig, "/site/t/talk.license.md", b"# Licence\nnon_distributable: personal reference only\n")
    entries, skipped = _wplan(rig)
    assert "/t/talk.mp4" not in entries and "/t/open.mp4" in entries
    assert skipped["/t/talk.mp4.yobj"] == applied.SKIP_WITHHELD


def test_A_LICENCE_THAT_WILL_NOT_OPEN_WITHHOLDS_ITS_FOLDER(rig):
    _record(rig, "/site/t/a.jpg.yobj", JPEG)
    rig.book.file("/site/t/a.license.md", b"sealed under another key", key=generate_key(), signer="s")
    entries, skipped = _wplan(rig)
    assert entries == {} and skipped["/t/a.jpg.yobj"] == applied.SKIP_FOLDER_UNJUDGED


def test_A_JUDGED_LEAF_THAT_WILL_NOT_FETCH_WITHHOLDS_ITS_FOLDER(rig, monkeypatch):
    _record(rig, "/site/t/a.jpg.yobj", JPEG)
    _file(rig, "/site/t/a.license.md", b"CC-BY")
    lic = resolve(rig.book.store, rig.book.root_kuri, "/site/t")
    entries, _ = _wplan(rig)
    assert "/t/a.jpg" in entries                                     # readable: served
    leaf = [c.kuri for c in __import__("content.navigate", fromlist=["children"]).children(rig.book.store, lic)
            if (c.label or c.name).endswith("a.license.md")][0]
    real = applied.fetch
    monkeypatch.setattr(applied, "fetch", lambda store, kuris: {k: (OSError("blip") if k == leaf else v)
                                                                for k, v in real(store, kuris).items()})
    entries, skipped = _wplan(rig)
    assert entries == {} and skipped["/t/a.jpg.yobj"] == applied.SKIP_FOLDER_UNJUDGED


def test_A_REF_TO_A_REPORT_IS_NEVER_A_FILE(rig):
    rep_leaf = rig.book.file("/elsewhere/r.report.yobj", json.dumps({"ytype": REPORT_YTYPE, "uuid": "r",
                                                                    "non_distributable": False}).encode(),
                             key=rig.key, signer="s")
    ref = {"ytype": "/ytypes/site_ref/", "target_kuri": rep_leaf, "target_path": "/elsewhere/r.report.yobj",
           "created_at": "2026-11-01T10:00:00Z"}
    _file(rig, "/site/r.json.yobj", json.dumps(ref).encode())
    entries, skipped = _plan(rig)
    assert entries == {} and skipped["/r.json.yobj"] == applied.SKIP_REPORT
