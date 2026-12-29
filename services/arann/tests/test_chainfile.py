"""Filing a chain build in the chain's own two books (arann/chainfile.py), over real books: KilaiLocal on MetariumFake,
the wiring tests/test_chain_runtime_filed.py uses, with public test keys only."""
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from arann import chainfile as cf, nodebuild as nb

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tests"))
from _metarium_fake import MetariumFake  # noqa: E402

CODE, DATA = (11, "11111111-1111-5111-8111-111111111111"), (12, "22222222-2222-5222-8222-222222222222")
GENESIS = MetariumFake().get_block_hash(0)
NOW, LATER = "2026-12-27T10:00:00Z", "2026-12-29T09:00:00Z"
C1, C2 = "a1" * 20, "b2" * 20
QUIET = lambda *_: None  # noqa: E731
FILES = {"Cargo.toml": b"[workspace]\n", "README.md": b"# Metarium\n", "node/src/main.rs": b"fn main() {}\n",
         "node/empty": b"", "scripts/build.sh": (b"#!/bin/sh\n", 0o755), "docs/link": "../README.md"}
SECOND = {**FILES, "node/src/main.rs": b"fn main() { run() }\n", "node/src/run.rs": b"fn run() {}\n"}
del SECOND["README.md"]
REHEARSAL = {"spec_name": "acme", "spec_version": 109, "blocks": 40, "finalized": 37, "kinds_of_records": 61,
             "records": 5120}


class Chain:
    """Two books on one chain, and a signer that may write to both."""

    def __init__(self, tmp):
        from content.crypto import generate_key
        from substrateinterface import Keypair
        self.tmp, self.n, self.kp, self.chain = tmp, 0, Keypair.create_from_uri("//Alice"), MetariumFake()
        self.keys = {b: generate_key() for _, b in (CODE, DATA)}
        for cid, _ in (CODE, DATA):
            self.chain.actants[cid], self.chain.arikuris[cid] = {self.kp.ss58_address}, set()
            self.chain.locked_by[cid] = None
        ring = tmp / "ring.json"
        ring.write_text(json.dumps({"default": None, "keys": {b: k.hex() for b, k in self.keys.items()}}))
        self.record = {"chain_books": {"code": dict(zip(("channel_id", "book_uuid"), CODE)),
                                       "data": dict(zip(("channel_id", "book_uuid"), DATA))},
                       "keyring": str(ring), "rpc": "ws://127.0.0.1:1", "store": "gs://<bucket>"}
        self.books = cf.Books(self.record, signer=self.kp, opener=self.opener)

    def stack(self, at, name, book, channel, ring, factory=None):
        from bootstrap.plan import default_config
        from bootstrap.stack import build_stack
        cfg = default_config("local", storage_dir=str(at / name), index_db_path=str(at / f"{name}-i.db"),
                             inventory_channel_id=channel, inventory_book_uuid=book)
        return build_stack(cfg, chain_client=self.chain, keyring=ring, content_backend_factory=factory)

    def opener(self, at, book, channel, *, shallow, signer, keyring):
        from content.kilai import KilaiLocal
        from content.store import CachingProxyBackend, LocalDirBackend
        origin = self.stack(self.tmp, "origin", book, channel, keyring)
        factory = (lambda bu: CachingProxyBackend(LocalDirBackend(os.path.join(at, "cache", bu)),
                                                  origin.book_store(bu).backend)) if shallow else None
        kl = KilaiLocal.clone(origin_book_uuid=book, origin_channel_id=channel, origin_stack=origin,
                              local_stack=self.stack(Path(at), "local", book, channel, keyring, factory),
                              key=keyring.key_for(book), project_path=os.path.join(at, "p.json"), signer=signer,
                              shallow=shallow)
        kl._sleep = QUIET
        return kl

    def head(self, what="code"):
        return self.chain.custodian_metadata.get((CODE if what == "code" else DATA)[0])

    def objects(self, book=CODE[1]):
        return {p for p in (self.tmp / "origin").rglob("*") if p.is_file() and book in str(p)}


def sealed(paths):
    """How many of the objects are a file's bytes (sealed), and not a folder or a commit (plain JSON)."""
    def plain(p):
        try:
            return isinstance(json.loads(p.read_bytes()), dict)
        except ValueError:
            return False
    return sum(not plain(p) for p in paths)


@pytest.fixture
def world(tmp_path):
    w = Chain(tmp_path)
    yield w
    w.books.close()


def tarball(at, commit, files, *, top=None, extra=(), comment=None):
    """What `git archive --prefix=metarium-<commit>/` writes."""
    top = f"metarium-{commit}" if top is None else top
    at.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(at, "w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": comment or commit}) as t:
        d = tarfile.TarInfo(top + "/")
        d.type, d.mode = tarfile.DIRTYPE, 0o775
        t.addfile(d)
        for name, body in files.items():
            m = tarfile.TarInfo(f"{top}/{name}")
            if isinstance(body, str):
                m.type, m.linkname = tarfile.SYMTYPE, body
                t.addfile(m)
                continue
            data, m.mode = body if isinstance(body, tuple) else (body, 0o664)
            m.size = len(data)
            t.addfile(m, io.BytesIO(data))
        for m in extra:
            t.addfile(m)
    return at


def build(at, commit, files=None, *, spec=109, wasm=None, name="acme", **kw):
    """A finished build's folder, as nodebuild leaves it, and its record."""
    d = at / f"{commit[:8]}-{spec}"
    tarball(d / "source.tar.gz", commit, FILES if files is None else files, **kw)
    (d / "manifest.toml").write_text(f'spec_name = "{name}"\nimpl_name = "{name}"\nspec_version = {spec}\n')
    wasm = wasm or b"\x52\xbc\x53\x76" + f"runtime {spec}".encode() * 50
    (d / nb.WASM).write_bytes(wasm)
    (d / "node").write_bytes(b"\x7fELF node")
    rec = {"format": nb.RECORD_FORMAT, "mode": "build", "commit": commit, "spec_name": name, "spec_version": spec,
           "wasm_blake2_256": "0x" + hashlib.blake2b(wasm, digest_size=32).hexdigest(),
           "files": {p.name: {"sha256": hashlib.sha256(p.read_bytes()).hexdigest()} for p in d.iterdir()}}
    (d / "record.json").write_text(json.dumps(rec))
    return d, rec


def source(w, b, kl=None, now=NOW, say=QUIET):
    d, rec = b
    return cf.file_source(kl or w.books.open("code"), d / "source.tar.gz", commit=rec["commit"], record=rec,
                          signer=w.kp, now=now, say=say)


def in_book(w):
    kl = w.books.open("code")
    return kl, {p: kl.read("main", p) for p in cf._worktree(kl)}


# ---- the source ------------------------------------------------------------------------------------------------------

def test_the_module_is_this_checkouts_and_files_on_the_deploy_branch():
    from physical.appengine import DEPLOY_BRANCH
    assert cf.__file__.startswith(str(REPO)) and cf.BRANCH == DEPLOY_BRANCH
    assert cf.REPO in (REPO / "skills/metarium-chain-deployment/assets/node-build.sh").read_text()


def test_the_first_source_is_one_commit_with_a_description_of_what_a_book_cannot_hold(world, tmp_path):
    b = build(tmp_path / "b", C1)
    got = source(world, b)
    assert (got["kind"], got["files"], got["written"], got["removed"], got["symlinks"]) == ("filed", 5, 5, 0, 1)
    assert got["root_kuri"] == world.head() and len(world.chain.cas_history[CODE[0]]) == 1
    kl, files = in_book(world)
    types = [p for p in kl.book.leaf_map() if p.startswith("/.ytypes/")]            # a new book's own, once
    assert sealed(world.objects()) == 6 + len(types)                 # five files and the description
    doc = json.loads(files.pop(cf.SOURCE))
    assert files == {"Cargo.toml": b"[workspace]\n", "README.md": b"# Metarium\n", "node/src/main.rs": b"fn main() {}\n",
                     "node/empty": b"", "scripts/build.sh": b"#!/bin/sh\n"}
    assert (doc["format"], doc["repo"], doc["commit"]) == (cf.SOURCE_FORMAT, cf.REPO, C1)
    assert (doc["spec_name"], doc["spec_version"]) == ("acme", 109)
    assert doc["source_sha256"] == b[1]["files"]["source.tar.gz"]["sha256"]
    assert doc["executables"] == ["scripts/build.sh"] and doc["symlinks"] == {"docs/link": "../README.md"}
    assert doc["files"]["Cargo.toml"]["sha256"] == hashlib.sha256(b"[workspace]\n").hexdigest()
    (one,) = list(kl.log("main"))
    assert f"Metarium {C1[:12]}: spec 109" in str(one)


def test_a_real_git_archive_is_filed(world, tmp_path):
    src = tmp_path / "git"
    src.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c",  # noqa: E731
                                     "user.email=t@example.com", "-c", "commit.gpgsign=false", *a], check=True, capture_output=True).stdout
    git("init", "-q")
    (src / "run.sh").write_text("#!/bin/sh\n")
    (src / "run.sh").chmod(0o755)
    (src / ("d" * 90)).mkdir()
    (src / ("d" * 90) / ("f" * 90)).write_text("long")               # its name goes in a pax header
    (src / "ln").symlink_to("run.sh")
    git("add", "-A")
    git("commit", "-qm", "x")
    commit = git("rev-parse", "HEAD").decode().strip()
    d, rec = build(tmp_path / "b", commit)
    (d / "source.tar.gz").write_bytes(git("archive", "--format=tar.gz", f"--prefix=metarium-{commit}/", commit))
    rec["files"]["source.tar.gz"]["sha256"] = hashlib.sha256((d / "source.tar.gz").read_bytes()).hexdigest()
    assert source(world, (d, rec))["files"] == 2
    head = cf.source_head(world.books.open("code", shallow=True))
    assert head["executables"] == ["run.sh"] and head["symlinks"] == {"ln": "run.sh"}


def test_the_second_source_writes_only_what_changed_and_removes_what_is_gone(world, tmp_path):
    first = source(world, build(tmp_path / "b", C1))
    before = world.objects()
    _, old = in_book(world)
    said = []
    got = source(world, build(tmp_path / "b", C2, SECOND, spec=110), now=LATER, say=said.append)
    assert (got["kind"], got["files"], got["written"], got["removed"]) == ("filed", 5, 2, 1)
    assert "5 files, 2 new or changed, 1 removed" in said[0]
    assert sealed(world.objects() - before) == 3                     # main.rs, run.rs and the description
    kl, files = in_book(world)
    assert "README.md" not in files and files["node/src/run.rs"] == b"fn run() {}\n"
    assert files["node/src/main.rs"] == b"fn main() { run() }\n" and files["Cargo.toml"] == old["Cargo.toml"]
    assert len(list(kl.log("main"))) == 2 and got["commit_kuri"] != first["commit_kuri"]
    assert kl.read(first["commit_kuri"], "README.md") == b"# Metarium\n"           # the first is still there, whole


def test_a_file_that_becomes_a_folder(world, tmp_path):
    source(world, build(tmp_path / "b", C1, {"a": b"1", "b/c": b"2"}))
    source(world, build(tmp_path / "b", C2, {"a/x": b"1", "b": b"2"}))
    _, files = in_book(world)
    assert set(files) == {"a/x", "b", cf.SOURCE}


def test_the_same_source_again_does_nothing_and_says_so(world, tmp_path):
    b = build(tmp_path / "b", C1)
    first, before, head = source(world, b), world.objects(), world.head()
    said = []
    got = source(world, b, now=LATER, say=said.append)
    assert got["kind"] == "already" and got["written"] == 0 and got["commit_kuri"] == first["commit_kuri"]
    assert world.head() == head and world.objects() == before and "already" in said[0]


def member(name, type_=tarfile.REGTYPE, link=""):
    m = tarfile.TarInfo(name)
    m.type, m.linkname = type_, link
    return m


@pytest.mark.parametrize("kw, why", [
    (dict(top="other"), "outside"),
    (dict(comment=C2), "another commit"),
    (dict(extra=[member("/etc/passwd")]), "plain"),
    (dict(extra=[member(f"metarium-{C1}/../x")]), "plain"),
    (dict(extra=[member(f"metarium-{C1}/a\\b")]), "plain"),
    (dict(extra=[member(f"metarium-{C1}/a\x1b[2J")]), "plain"),
    (dict(extra=[member("elsewhere/x")]), "outside"),
    (dict(extra=[member(f"metarium-{C1}/dev", tarfile.CHRTYPE)]), "not a file"),
    (dict(extra=[member(f"metarium-{C1}/pipe", tarfile.FIFOTYPE)]), "not a file"),
    (dict(extra=[member(f"metarium-{C1}/hard", tarfile.LNKTYPE, f"metarium-{C1}/README.md")]), "not a file"),
    (dict(extra=[member(f"metarium-{C1}/README.md")]), "twice"),
    (dict(extra=[member(f"metarium-{C1}/docs/link/x")]), "also a folder"),
    (dict(extra=[member(f"metarium-{C1}/{cf.SOURCE}")]), "already has a file"),
])
def test_a_bad_archive_is_refused_and_nothing_is_written(world, tmp_path, kw, why):
    with pytest.raises(cf.ChainFileError, match=why):
        source(world, build(tmp_path / "b", C1, **kw))
    assert world.head() is None and not world.objects()


def test_an_archive_that_is_empty_too_big_cut_short_or_not_the_builds_is_refused(world, tmp_path, monkeypatch):
    with pytest.raises(cf.ChainFileError, match="no files"):
        source(world, build(tmp_path / "e", C1, {}))
    d, rec = build(tmp_path / "b", C1)
    tar = d / "source.tar.gz"
    good = tar.read_bytes()
    for limit, n in (("MAX_FILES", 3), ("MAX_BYTES", 20), ("MAX_FILE", 5)):
        with monkeypatch.context() as m:
            m.setattr(cf, limit, n)
            with pytest.raises(cf.ChainFileError, match="more than|too large"):
                source(world, (d, rec))
    for body in (good[:-40], b"not an archive", gzip.compress(gzip.decompress(good)[:1600])):
        tar.write_bytes(body)
        with pytest.raises(cf.ChainFileError, match="not the source archive the build's record names"):
            source(world, (d, rec))
        rec["files"]["source.tar.gz"]["sha256"] = hashlib.sha256(body).hexdigest()
        with pytest.raises(cf.ChainFileError, match="cannot be read|damaged|no files"):
            source(world, (d, rec))
        rec["files"]["source.tar.gz"]["sha256"] = hashlib.sha256(good).hexdigest()
    with pytest.raises(cf.ChainFileError, match="not b2b2"):
        cf.file_source(world.books.open("code"), tar, commit=C2, record=rec, signer=world.kp, now=NOW, say=QUIET)
    with pytest.raises(cf.ChainFileError, match="plain https"):
        cf.file_source(world.books.open("code"), tar, commit=C1, repo="https://me:tok@example.com/x", record=rec,
                       signer=world.kp, now=NOW, say=QUIET)
    assert world.head() is None


def test_a_head_that_moved_before_or_during_the_push_is_left_as_it_is(world, tmp_path):
    b1, b2 = build(tmp_path / "b", C1), build(tmp_path / "b", C2, SECOND, spec=110)
    stale = world.books.open("code")
    source(world, b1)
    head = world.head()
    with pytest.raises(cf.ChainFileError, match="newer head"):
        source(world, b2, stale)
    late, push = world.books.open("code"), None
    push = late._sync_out

    def meanwhile(*a):                                               # another writer lands while the files travel
        push(*a)
        late._sync_out = push
        source(world, build(tmp_path / "c", "c3" * 20, {"x": b"y"}, spec=111))
    late._sync_out = meanwhile
    with pytest.raises(cf.ChainFileError, match="another writer"):
        source(world, b2, late)
    assert world.head() != head and cf.source_head(world.books.open("code", shallow=True))["commit"] == "c3" * 20


def test_a_head_arann_did_not_write_is_refused(world, tmp_path):
    kl = world.books.open("code")
    kl.file("main", "hello.txt", b"mine")
    kl.commit("main", "by hand", author=cf._author(world.kp, NOW), committed_at=NOW)
    assert kl.push_fast_forward(signer=world.kp, committed_at=NOW).kind == "fast_forward"
    head = world.head()
    with pytest.raises(cf.ChainFileError, match="not a filed chain source"):
        source(world, build(tmp_path / "b", C1))
    assert world.head() == head


def test_a_file_changed_by_hand_under_a_filed_source_is_refused(world, tmp_path):
    source(world, build(tmp_path / "b", C1))
    kl = world.books.open("code")
    kl.file("main", "Cargo.toml", b"changed")
    kl.commit("main", "by hand", author=cf._author(world.kp, NOW), committed_at=NOW)
    kl.push_fast_forward(signer=world.kp, committed_at=NOW)
    head = world.head()
    with pytest.raises(cf.ChainFileError, match="changed by something else"):
        source(world, build(tmp_path / "b", C2, SECOND))
    assert world.head() == head


class Cut(BaseException):
    """The process is gone: no handler of the module sees it."""


@pytest.mark.parametrize("same_copy", [True, False])
@pytest.mark.parametrize("where", ["between batches", "before commit", "before push", "after push"])
def test_a_source_that_was_cut_off_is_finished_by_running_it_again(world, tmp_path, monkeypatch, where, same_copy):
    source(world, build(tmp_path / "b", C1))
    monkeypatch.setattr(cf, "BATCH_FILES", 1)
    b = build(tmp_path / "b", C2, SECOND, spec=110)
    kl = world.books.open("code")
    name = {"between batches": "file_many", "before commit": "commit"}.get(where, "push_fast_forward")
    real, calls = getattr(kl, name), []

    def cut(*a, **k):
        calls.append(1)
        if where == "after push" or (where == "between batches" and len(calls) == 1):
            real(*a, **k)
            if where == "between batches":
                return
        raise Cut
    with monkeypatch.context() as m:
        m.setattr(kl, name, cut)
        with pytest.raises(Cut):
            source(world, b, kl)
    got = source(world, b, kl if same_copy else None, now=LATER)
    assert got["kind"] == ("already" if where == "after push" else "filed")
    kl, files = in_book(world)
    assert set(files) - {cf.SOURCE} == {"Cargo.toml", "node/src/main.rs", "node/src/run.rs", "node/empty",
                                        "scripts/build.sh"}
    assert files["node/src/main.rs"] == b"fn main() { run() }\n" and len(list(kl.log("main"))) == 2
    assert len(world.chain.cas_history[CODE[0]]) == 2


def test_a_copy_with_half_of_another_filing_never_goes_out(world, tmp_path, monkeypatch):
    """Cut off filing C2, then asked for C1's second build in the SAME copy: C2's leftovers are not in it."""
    source(world, build(tmp_path / "b", C1))
    kl = world.books.open("code")
    with monkeypatch.context() as m:
        m.setattr(kl, "commit", lambda *a, **k: (_ for _ in ()).throw(Cut()))
        with pytest.raises(Cut):
            source(world, build(tmp_path / "b", C2, SECOND, spec=110), kl)
    third = {**FILES, "new": b"3"}
    source(world, build(tmp_path / "b", "c3" * 20, third, spec=111), kl)
    _, files = in_book(world)
    assert "node/src/run.rs" not in files and files["node/src/main.rs"] == b"fn main() {}\n"
    assert files["README.md"] == b"# Metarium\n" and files["new"] == b"3"


# ---- the beginning ---------------------------------------------------------------------------------------------------

def test_an_empty_code_book_starts_with_the_genesis_build(world, tmp_path):
    first = build(tmp_path / "b", C1, spec=108)
    go = lambda get: cf.file_first(world.books.open("code"), get=get, signer=world.kp, now=NOW, say=QUIET)  # noqa: E731
    assert go(lambda: first)["commit"] == C1
    source(world, build(tmp_path / "b", C2, SECOND))
    kl = world.books.open("code")
    assert [("spec 108" in str(c), "spec 109" in str(c)) for c in kl.log("main")] == [(False, True), (True, False)]
    assert go(lambda: pytest.fail("the book is not empty")) is None


def test_no_genesis_build_is_said_and_passed_over(world):
    def lost():
        raise OSError("s3cret")
    for get in (lambda: None, lost):
        said = []
        assert cf.file_first(world.books.open("code"), get=get, signer=world.kp, now=NOW, say=said.append) is None
        assert "cannot be had" in said[0] and "s3cret" not in said[0]
    assert world.head() is None


def test_the_genesis_build_is_found_by_the_chains_own_record(tmp_path):
    assert cf.genesis_build(tmp_path)() is None
    job = nb.Job(kind="build", id="a1a1a1a1-build-1", deployment="acme", project="p", region="r", zone="z",
                 machine_type="m", commit=C1, spec_name="acme", state="done")
    d, rec = build(tmp_path / "b", C1)
    at = nb.folder(tmp_path, job.id)
    at.parent.mkdir(parents=True)
    d.rename(at)
    rec["files"]["dev-spec.json"] = {"sha256": "0" * 64}
    rec["files"].pop("record.json", None)
    (at / "record.json").write_text(json.dumps(rec))
    nb._save(tmp_path, job)
    (tmp_path / "chain").mkdir()
    (tmp_path / "chain" / "build.json").write_text(json.dumps(
        {"build": job.id, "project": "p", "node": "gs://x", "node_sha256": "0" * 64, "spec_name": "acme"}))
    got = cf.genesis_build(tmp_path, run=lambda c: pytest.fail("everything is here"))()
    assert got[0] == at and got[1]["commit"] == C1


# ---- the runtime and its records ---------------------------------------------------------------------------------------

def runtime(w, b, kl=None, now=NOW, **over):
    d, rec = b
    kw = dict(build_dir=d, build_record=rec, rehearsal={**REHEARSAL, "spec_version": rec["spec_version"]}, chain="acme",
              genesis=GENESIS, was=108, code_book=CODE[1], source_commit_kuri="blake3://" + "ab" * 32, signer=w.kp,
              now=now, say=QUIET) | over
    return cf.file_runtime(kl or w.books.open("data"), **kw)


def data(w):
    kl = w.books.open("data")
    paths, read = cf._runtime_files(kl)
    return {p: read(p) for p in paths}


def gate(w, rec, **over):
    kw = dict(spec=rec["spec_version"], blake2=rec["wasm_blake2_256"], chain="acme", genesis=GENESIS,
              commit=rec["commit"]) | over
    return cf.require_filed(w.books.open("data"), w.books.open("code", shallow=True), **kw)


STEM = "2026-12-27-spec-109"


def test_a_filed_runtime_passes_the_gate_every_upgrade_passes(world, tmp_path):
    b = d, rec = build(tmp_path / "b", C1)
    with pytest.raises(cf.ChainFileError, match="not filed"):
        gate(world, rec)
    src = source(world, b)
    got = runtime(world, b, source_commit_kuri=src["commit_kuri"])
    assert (got["kind"], got["stem"], got["blake2"]) == ("filed", STEM, rec["wasm_blake2_256"])
    assert got["root_kuri"] == world.head("data") and len(world.chain.cas_history[DATA[0]]) == 1      # ONE push
    held = data(world)
    assert set(held) == {"/runtime/manifest.toml", f"/runtime/upgrades/{STEM}.compact.compressed.wasm",
                         f"/runtime/upgrades/{STEM}.md"}
    assert held["/runtime/manifest.toml"] == (d / "manifest.toml").read_bytes()
    assert held[f"/runtime/upgrades/{STEM}.compact.compressed.wasm"] == (d / nb.WASM).read_bytes()
    text = held[f"/runtime/upgrades/{STEM}.md"].decode()
    for fact in ("acme", GENESIS, "From version: 108", "To version: 109", C1, d.name, rec["wasm_blake2_256"],
                 rec["files"][nb.WASM]["sha256"], rec["files"]["node"]["sha256"], "Blocks made: 40", "37", "61", "5120",
                 CODE[1], src["commit_kuri"], "2026-12-27", "Not enacted yet"):
        assert fact in text, fact
    assert gate(world, rec) is None
    crf = cf._ops("chain-runtime-filed.py")                          # and as ops/chain-set-code.py runs it
    assert crf.gate(world.books.open("data"), 109, rec["wasm_blake2_256"], chain="acme", out=QUIET) == GENESIS


def test_every_file_of_the_data_book_is_named_on_the_chain(world, tmp_path):
    runtime(world, build(tmp_path / "b", C1))
    from content import navigate
    kl = world.books.open("data")
    assert {k for _, k in navigate.walk_leaves(kl._proxy_store(), kl.root_kuri)} <= world.chain.arikuris[DATA[0]]
    world.chain.commit_policy[DATA[0]] = {"granularity": "Minimal", "authorized_committer": None, "max_anchor_lag": None}
    head = world.head("data")
    with pytest.raises(cf.ChainFileError, match="Minimal"):
        runtime(world, build(tmp_path / "b", C2, spec=110), was=109)
    assert world.head("data") == head


def test_the_same_runtime_on_another_day_changes_nothing(world, tmp_path):
    b = build(tmp_path / "b", C1)
    first = runtime(world, b)
    held, head = data(world), world.head("data")
    got = runtime(world, b, now=LATER)
    assert (got["kind"], got["stem"], got["commit_kuri"]) == ("already", STEM, None)
    assert data(world) == held and world.head("data") == head == first["root_kuri"]


def test_another_runtime_of_the_same_version_and_an_older_one_are_refused(world, tmp_path):
    b = build(tmp_path / "b", C1)
    runtime(world, b)
    cf.file_done(world.books.open("data"), stem=STEM, act=ACT | {"code": b[1]["wasm_blake2_256"]}, enacted=AFTER,
                 signer=world.kp, now=NOW, say=QUIET)
    head = world.head("data")
    with pytest.raises(cf.ChainFileError, match="another runtime with version 109"):
        runtime(world, build(tmp_path / "c", C2, wasm=b"another"), now=LATER)
    old = build(tmp_path / "b", C2, spec=108)
    with pytest.raises(cf.ChainFileError, match="later version, 109"):
        runtime(world, old, was=107)
    with pytest.raises(cf.ChainFileError, match="no new runtime"):
        runtime(world, old)
    assert world.head("data") == head
    assert runtime(world, build(tmp_path / "b", C2, spec=110), was=109, now=LATER)["stem"] == "2026-12-29-spec-110"
    assert b"spec_version = 110" in data(world)["/runtime/manifest.toml"] and len(data(world)) == 6


def test_one_that_was_prepared_and_never_put_on_the_chain_gives_way_to_another_of_its_version(world, tmp_path):
    first, second = build(tmp_path / "b", C1), build(tmp_path / "c", C2, wasm=b"another")
    runtime(world, first)
    before = data(world)
    got = runtime(world, second, now=LATER)
    held = data(world)
    assert (got["kind"], got["stem"], sorted(held)) == ("filed", STEM, sorted(before))       # one version, one record
    assert held[f"/runtime/upgrades/{STEM}.compact.compressed.wasm"] == b"another"
    assert second[1]["wasm_blake2_256"] in held[f"/runtime/upgrades/{STEM}.md"].decode()
    source(world, second)
    gate(world, second[1])
    with pytest.raises(cf.NotAsFiled):
        gate(world, first[1])
    assert runtime(world, first, now=LATER)["kind"] == "filed" and data(world)[f"/runtime/upgrades/{STEM}.md"] != held[
        f"/runtime/upgrades/{STEM}.md"]                                                        # and back again


def test_a_build_that_is_not_what_its_record_says_is_not_filed(world, tmp_path):
    d, rec = b = build(tmp_path / "b", C1)
    for over, why in ((dict(chain="other"), "not for other"), (dict(genesis="0x" + "00" * 32), "another chain"),
                      (dict(rehearsal={}), "no result"),
                      (dict(rehearsal=REHEARSAL | {"spec_version": 110}), "another runtime"),
                      (dict(source_commit_kuri=""), "file the source first")):
        with pytest.raises(cf.ChainFileError, match=why):
            runtime(world, b, **over)
    (d / nb.WASM).write_bytes(b"swapped")
    with pytest.raises(cf.ChainFileError, match="not the one its record names"):
        runtime(world, b)
    assert world.head("data") is None


@pytest.mark.parametrize("same_copy", [True, False])
@pytest.mark.parametrize("where", ["between files", "before push", "after push"])
def test_a_runtime_that_was_cut_off_is_finished_by_running_it_again(world, tmp_path, monkeypatch, where, same_copy):
    b, kl = build(tmp_path / "b", C1), world.books.open("data")
    name = "stage" if where == "between files" else "push_shallow"
    real, calls = getattr(kl, name), []

    def cut(*a, **k):
        calls.append(1)
        if where == "after push" or (where == "between files" and len(calls) < 3):
            out = real(*a, **k)
            if where == "between files":
                return out
        raise Cut
    with monkeypatch.context() as m:
        m.setattr(kl, name, cut)
        with pytest.raises(Cut):
            runtime(world, b, kl)
    got = runtime(world, b, kl if same_copy else None, now=LATER)
    assert got["kind"] == ("already" if where == "after push" else "filed")
    assert len(data(world)) == 3 and all(got["stem"] in p for p in data(world) if "/upgrades/" in p)   # one date, not two


ACT = {"act": "act-7", "tx_hash": "0x" + "cd" * 32, "block": 4242, "spec_version": 109}
AFTER = {"finalized": 4250, "node": "builds/a1a1a1a1-build-1/node", "node_sha256": "ef" * 32}


def test_the_end_of_the_record_is_added_beside_the_first_which_stays_as_it_is(world, tmp_path):
    b = build(tmp_path / "b", C1)
    go = lambda now=NOW, **k: cf.file_done(world.books.open("data"), **dict(stem=STEM, act=ACT | {  # noqa: E731
        "code": b[1]["wasm_blake2_256"]}, enacted=AFTER, signer=world.kp, now=now, say=QUIET) | k)
    with pytest.raises(cf.ChainFileError, match="not filed"):
        go()
    runtime(world, b)
    before = data(world)
    for bad in (dict(act=ACT | {"code": "0x" + "00" * 32}), dict(act=ACT | {"spec_version": 110}), dict(act={}),
                dict(stem="../x")):
        with pytest.raises(cf.ChainFileError):
            go(**bad)
    got = go()
    held = data(world)
    text = held.pop(got["path"]).decode()
    assert got["kind"] == "filed" and got["path"] == f"/runtime/upgrades/{STEM}-enacted.md" and held == before
    for fact in ("act-7", ACT["tx_hash"], "4242", "4250", AFTER["node"], AFTER["node_sha256"], "Version: 109"):
        assert fact in text
    head = world.head("data")
    assert go(LATER)["kind"] == "already" and world.head("data") == head
    assert runtime(world, b, now=LATER)["kind"] == "already"


# ---- the gate ----------------------------------------------------------------------------------------------------------

def test_the_gate_refuses_another_chain_commit_or_hash_and_a_missing_check(world, tmp_path, monkeypatch):
    b = _, rec = build(tmp_path / "b", C1)
    runtime(world, b)
    with pytest.raises(cf.ChainFileError, match="code book is empty"):
        gate(world, rec)
    source(world, b)
    gate(world, rec)
    for over, why in ((dict(genesis="0x" + "00" * 32), "another chain"), (dict(commit=C2), "not of b2b2"),
                      (dict(blake2="0x" + "00" * 32), "not filed"), (dict(chain="other"), "not filed"),
                      (dict(blake2="nonsense"), "do(es)? not go on")):
        with pytest.raises(cf.ChainFileError, match=why):
            gate(world, rec, **over)
    monkeypatch.setattr(cf, "REPO_ROOT", tmp_path)
    monkeypatch.delitem(sys.modules, "mnem_ops_chain_runtime_filed")
    with pytest.raises(cf.ChainFileError, match="cannot be loaded"):
        gate(world, rec)


# ---- the books, and what is never said -----------------------------------------------------------------------------------

def test_the_books_open_with_the_injected_signer_and_only_what_they_need(world, tmp_path, monkeypatch):
    import bootstrap.kilai as bk
    seen = {}

    def stacks(at, book, channel, *, shallow, signer, keyring):
        seen.update(env={k: v for k, v in os.environ.items() if k.startswith("MNEM_")}, signer=signer, shallow=shallow,
                    keyring=keyring)
        raise RuntimeError("https://host/?token=s3cret")
    monkeypatch.setattr(bk, "build_stacks", stacks)
    monkeypatch.setenv("MNEM_OPERATOR_MNEMONIC", "some words")
    monkeypatch.setenv("MNEM_RELAY_URL", "https://elsewhere.example.com")
    before = dict(os.environ)
    with cf.Books(world.record, signer=world.kp) as books:
        with pytest.raises(cf.ChainFileError) as e:
            books.open("data")
        dirs = list(books._dirs)
    assert "s3cret" not in str(e.value) and "RuntimeError" in str(e.value)
    assert set(seen["env"]) == {"MNEM_RPC", "MNEM_CLOUD_STORE_REF", "MNEM_INDEX_DB"} and dict(os.environ) == before
    assert seen["signer"] is world.kp and seen["shallow"] is True
    assert seen["keyring"].key_for(DATA[1]) == world.keys[DATA[1]]
    with pytest.raises(KeyError):
        seen["keyring"].key_for(CODE[1])                             # one book's key, not the ring
    assert dirs and not any(os.path.exists(d) for d in dirs)


def test_no_key_is_ever_in_a_message(world, tmp_path):
    secret = world.keys[CODE[1]].hex()
    ring = Path(world.record["keyring"])
    for body in ('{"keys": {"%s": "%szz"}}' % (CODE[1], secret), secret, '{"keys": ["%s"]}' % secret, None):
        ring.unlink(missing_ok=True) if body is None else ring.write_text(body)
        with pytest.raises(cf.ChainFileError) as e:
            world.books.open("code")
        assert secret not in str(e.value) and secret not in repr(e.value) and str(ring) in str(e.value)
    with pytest.raises(cf.ChainFileError, match="no code and data book"):
        cf.Books({"keyring": str(ring)}, signer=world.kp)


def test_a_failure_underneath_is_named_and_not_quoted(world, tmp_path, monkeypatch):
    b = _, rec = build(tmp_path / "b", C1)

    def broken(*_a, **_k):
        raise OSError("https://storage/x?signature=s3cret")
    for what, fail, call in (("code", "_sync_out", source), ("data", "push_shallow", runtime)):
        kl = world.books.open(what)
        monkeypatch.setattr(kl, fail, broken)
        with pytest.raises(cf.ChainFileError, match="OSError") as e:
            call(world, b, kl)
        assert "s3cret" not in str(e.value) and world.head(what) is None
    source(world, b), runtime(world, b)
    kl = world.books.open("data")
    monkeypatch.setattr(kl, "read_shallow", broken)
    with pytest.raises(cf.ChainFileError, match="could not be read") as e:
        cf.require_filed(kl, world.books.open("code", shallow=True), spec=109, blake2=rec["wasm_blake2_256"],
                         chain="acme", genesis=GENESIS, commit=C1)
    assert "s3cret" not in str(e.value)
