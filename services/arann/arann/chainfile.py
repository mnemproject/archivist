"""A chain build filed in the chain's OWN two books, before the upgrade it is for is signed.

  code book   the Metarium source the node and the runtime were built from, on branch `main`: one commit per build.
              A book keeps bytes only, so /CHAIN_SOURCE.json beside the files says which commit it is, which files are
              programs, which are links (written down, never followed), and the sha256 of each file, so the next build
              is compared with it without opening the files.
  data book   /runtime/manifest.toml, and in /runtime/upgrades/ the runtime itself and a readable record of how it was
              built and tried, in ONE push. After the upgrade a second record says what happened; the first is never
              written again.

`require_filed` is the gate the upgrade passes right before its one signature. It runs ops/chain-runtime-filed.py, the
check every other runtime upgrade passes, so there is one rule and not two.

Every step looks first, so any of them may be run again after a stop anywhere: what is there is left alone. A push goes
on top of the head that was read or not at all; one that finds another head changes nothing and says so.

The book keys come from the archive's own keyring, one book at a time, and are held in memory. No key, no words and
nothing read from the keyring is ever in a message: errors name files and kinds of error only.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import threading
import tomllib
import zlib
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, Optional

from .found import REPO_ROOT
from .nodebuild import WASM, _plain

SOURCE_FORMAT = "arann-chain-source/1"
SOURCE = "CHAIN_SOURCE.json"
TARBALL = "source.tar.gz"
BRANCH = "main"                                 # physical.appengine.DEPLOY_BRANCH: the branch of a code book
REPO = "https://github.com/MetariumProject/Metarium"          # what node-build.sh fetches
RUNTIME, UPGRADES = "/runtime", "/runtime/upgrades"
WASM_SUFFIX = ".compact.compressed.wasm"

#: a source is about 8,200 files and 205 MB; far beyond that is not a source
MAX_FILES, MAX_BYTES, MAX_FILE = 50_000, 2 << 30, 256 << 20
BATCH_BYTES, BATCH_FILES = 32 << 20, 2_000
_COMMIT, _SHA = re.compile(r"[0-9a-f]{40}"), re.compile(r"[0-9a-f]{64}")
_KURI = re.compile(r"blake3://[0-9a-f]{64}")
_REPO = re.compile(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9._/-]+")          # no user name or token in it
_STEM = re.compile(r"[A-Za-z0-9._-]+-spec-([0-9]+)")
_AGAIN = "Run it again: it looks first, and files nothing twice"

Say = Callable[[str], None]


class ChainFileError(RuntimeError):
    """The build is not (or could not be) filed. The chain itself was not touched."""


class NotAsFiled(ChainFileError):
    """The books were read, and hold something else than what is to be put on the chain."""


@contextlib.contextmanager
def _plainly(what: str):
    """A failure underneath, in one sentence. Its own text is left out: it may quote an address with a token in it."""
    try:
        yield
    except ChainFileError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ChainFileError(f"{what} ({type(e).__name__}). {_AGAIN}") from None


def _ops(file: str) -> Any:
    """A script of ops/, by path. Closed when it is not there: without the check, nothing is filed or signed."""
    name = "mnem_ops_" + re.sub(r"\W", "_", file.removesuffix(".py"))
    if name in sys.modules:
        return sys.modules[name]
    path = REPO_ROOT / "ops" / file
    before = list(sys.path)                      # the scripts put their own folders first; this program keeps its own
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod                  # its dataclasses look their module up while it loads
        spec.loader.exec_module(mod)
        return mod
    except (Exception, SystemExit) as e:  # noqa: BLE001
        sys.modules.pop(name, None)
        raise ChainFileError(f"the check in ops/{file} cannot be loaded ({type(e).__name__}); nothing goes on without "
                             f"it") from None
    finally:
        sys.path[:] = before


# ---- the two books ---------------------------------------------------------------------------------------------------

_ENV = threading.Lock()


@contextlib.contextmanager
def _only_env(**values: str):
    """The environment build_stacks reads, holding these MNEM_ names and no other, and put back afterwards: a relay,
    an index, a keyring or words left there by something else must not decide what is opened here."""
    with _ENV:
        old = {k: v for k, v in os.environ.items() if k.startswith("MNEM_")}
        for k in old:
            del os.environ[k]
        os.environ.update(values)
        try:
            yield
        finally:
            for k in [k for k in os.environ if k.startswith("MNEM_")]:
                del os.environ[k]
            os.environ.update(old)


def live_opener(rpc: str, store: str) -> Callable:
    """Opens a book over the chain at `rpc` and the archive's own bucket."""
    def opener(at: str, book: str, channel: int, *, shallow: bool, signer: Any, keyring: Any) -> Any:
        from bootstrap.kilai import build_stacks
        from content.kilai import KilaiLocal
        with _only_env(MNEM_RPC=rpc, MNEM_CLOUD_STORE_REF=store, MNEM_INDEX_DB=os.path.join(at, "origin-index.db")):
            origin, local, key, kp = build_stacks(at, book, channel, shallow=shallow, signer=signer, keyring=keyring)
        return KilaiLocal.clone(origin_book_uuid=book, origin_channel_id=channel, origin_stack=origin,
                                local_stack=local, key=key, project_path=os.path.join(at, "clone-project.json"),
                                signer=kp, shallow=shallow)
    return opener


class Books:
    """The chain's two books, opened with the archive's own signer and only that book's key.

        with Books(record, signer=kp) as books:
            code, data = books.open("code"), books.open("data")

    `record`: the founding record. The code book is copied whole to be written (`shallow=False`: git works on a whole
    tree); to READ what its head is, open it shallow. The copies are sealed, and are removed at the end."""

    def __init__(self, record: dict, *, signer: Any, opener: Optional[Callable] = None, rpc: Optional[str] = None,
                 store: Optional[str] = None):
        try:
            self._books = {k: (str(record["chain_books"][k]["book_uuid"]), int(record["chain_books"][k]["channel_id"]))
                           for k in ("code", "data")}
            self._keyring = Path(record["keyring"])
            self._opener = opener or live_opener(rpc or record["rpc"], store or record["store"])
        except (KeyError, TypeError, ValueError):
            raise ChainFileError("this archive has no code and data book of its own for its chain") from None
        self._signer, self._dirs = signer, []

    def uuid(self, what: str) -> str:
        return self._books[what][0]

    def _key(self, book: str) -> Any:
        from content.keyring import KeyRing
        try:
            hexed = json.loads(self._keyring.read_text())["keys"][book]
            if not _SHA.fullmatch(hexed):
                raise ValueError
            return KeyRing({book: bytes.fromhex(hexed)})
        except Exception as e:  # noqa: BLE001 — never a word of what was being read
            raise ChainFileError(f"the key of the book {book} cannot be read from {self._keyring} "
                                 f"({type(e).__name__})") from None

    def open(self, what: str, *, shallow: Optional[bool] = None) -> Any:
        """A fresh view of the "code" or "data" book. The data book is always opened shallow."""
        book, channel = self._books[what]
        ring = self._key(book)
        at = tempfile.mkdtemp(prefix=f"arann-chain-{what}-")
        self._dirs.append(at)
        with _plainly(f"your chain's {what} book cannot be opened"):
            return self._opener(at, book, channel, shallow=what == "data" if shallow is None else shallow,
                                signer=self._signer, keyring=ring)

    def close(self) -> None:
        while self._dirs:
            shutil.rmtree(self._dirs.pop(), ignore_errors=True)

    def __enter__(self) -> "Books":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def _problems(e: Any) -> str:
    """What a check of ops/ refused, without the text of a failed read, which may quote an address with a token."""
    return _plain("; ".join(re.sub(r"(?s)(could not be read|commit policy) \(.*", r"\1", str(p)) for p in e.problems), 1000)


def _live_root(kl: Any) -> Optional[str]:
    return kl.origin_stack.mnembook.channel_custodian_metadata(kl.origin.channel_id) or None


def _author(signer: Any, now: str) -> dict:
    return {"address": str(getattr(signer, "ss58_address", None) or "unknown"), "name": "custodian", "authored_at": now}


# ---- the source, in the code book --------------------------------------------------------------------------------------

def _described(kl: Any, root: Optional[str]) -> Optional[dict]:
    """/CHAIN_SOURCE.json of branch `main` in the tree at `root`, with that commit's own address and tree; None when
    the branch is not there. Raises for a branch arann did not write."""
    from content import navigate
    from mnem_core.kilai_types import head_path
    if not root:
        return None
    store = kl.local_stack.book_store(kl.origin.book_uuid)
    try:
        ref = navigate.resolve(store, root, head_path(BRANCH))
    except navigate.NotInTree:
        return None
    return _source_at(kl, json.loads(bytes(store.get(ref)))["commit_kuri"])


def _source_at(kl: Any, commit_kuri: str) -> dict:
    """/CHAIN_SOURCE.json of one commit of the code book."""
    from content import navigate
    from mnem_core.merge import read_commit
    tree = read_commit(kl.local_stack.book_store(kl.origin.book_uuid), commit_kuri)["tree_kuri"]
    try:
        doc = json.loads(kl.read_shallow("/" + SOURCE, root=tree))
        files = doc["files"]
        if doc["format"] != SOURCE_FORMAT or not _COMMIT.fullmatch(doc["commit"]) or not all(
                _SHA.fullmatch(f["sha256"]) and _KURI.fullmatch(f["kuri"]) for f in files.values()):
            raise ValueError
    except navigate.NotInTree:
        raise ChainFileError(f"the code book's branch {BRANCH} holds something that is not a filed chain source (it has "
                             f"no {SOURCE}). Nothing was written over it") from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ChainFileError(f"the code book's {SOURCE} is not one arann can read. Nothing was written over "
                             f"it") from None
    return {**doc, "commit_kuri": commit_kuri, "tree": tree}


def source_head(kl: Any) -> Optional[dict]:
    """What the code book's head on the chain is: /CHAIN_SOURCE.json and `commit_kuri`, or None for an empty book.
    Quick on a shallow copy: it reads the way to one file."""
    with _plainly("the code book cannot be read"):
        return _described(kl, _live_root(kl))


def source_of(kl: Any, commit: str) -> Optional[dict]:
    """The filed source of ONE Metarium commit: the code book's head or a commit before it. None: it is not in there."""
    from mnem_core.merge import read_commit
    with _plainly("the code book cannot be read"):
        head = source_head(kl)
        store, seen = kl.local_stack.book_store(kl.origin.book_uuid), set()
        todo = [head["commit_kuri"]] if head else []
        while todo:
            at = todo.pop()
            if at in seen:
                continue
            seen.add(at)
            doc = _source_at(kl, at)
            if doc["commit"] == commit:
                return doc
            todo.extend(read_commit(store, at).get("parents") or [])
    return None


def _entries(f: BinaryIO, commit: str) -> Iterator[tuple]:
    """(path in the source, member, tar) for every file and link, in order. Refuses anything a source archive made by
    `git archive --prefix=metarium-<commit>/` does not hold, before a byte of it is read."""
    top, seen, count, size = f"metarium-{commit}", set(), 0, 0

    def bad(why: str, name: str = "") -> ChainFileError:
        return ChainFileError(f"the source archive is not one arann files: {why}"
                              + (f" ({_plain(name.encode('utf-8', 'replace').decode(), 120)})" if name else ""))
    f.seek(0)
    try:
        with tarfile.open(fileobj=f, mode="r:gz") as tar:
            if tar.pax_headers.get("comment", commit) != commit:            # git archive writes the commit it is of
                raise bad("it is of another commit")
            for m in tar:
                count += 1
                if count > MAX_FILES:
                    raise bad(f"it has more than {MAX_FILES} entries")
                parts = m.name.split("/")
                if (len(m.name) > 1024 or "\\" in m.name or not m.name.isprintable()
                        or any(p in ("", ".", "..") for p in parts)):
                    raise bad("a path in it is not a plain one", m.name)
                if parts[0] != top:
                    raise bad(f"it holds something outside {top}/", m.name)
                rel = "/".join(parts[1:])
                if m.isdir():
                    continue
                if not rel or m.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.SYMTYPE) or m.issparse():
                    raise bad("it holds something that is not a file, a folder or a symbolic link", m.name)
                if rel in seen:
                    raise bad("it holds a path twice", m.name)
                if rel == SOURCE:
                    raise bad("it already has a file of the name arann writes", m.name)
                if m.issym() and not (0 < len(m.linkname) <= 1024 and m.linkname.isprintable()):
                    raise bad("a link in it has no plain target", m.name)
                seen.add(rel)
                size += m.size
                if m.size > MAX_FILE or size > MAX_BYTES:
                    raise bad("it is too large", m.name)
                yield rel, m, tar
    except (tarfile.TarError, zlib.error, EOFError, OSError, ValueError) as e:
        raise bad(f"it cannot be read to its end, {type(e).__name__}") from None
    for rel in seen:
        up = rel
        while "/" in up:
            up = up.rsplit("/", 1)[0]
            if up in seen:
                raise bad("a file or a link in it is also a folder", rel)


def _scan(f: BinaryIO, commit: str) -> "tuple[dict, list, dict]":
    """({path: sha256}, [programs], {link: target}): the whole archive read once, and shown to be sound."""
    files, programs, links = {}, [], {}
    try:
        for rel, m, tar in _entries(f, commit):
            if m.issym():
                links[rel] = m.linkname
                continue
            with tar.extractfile(m) as body:
                files[rel] = hashlib.file_digest(body, "sha256").hexdigest()
            if m.mode & 0o100:
                programs.append(rel)
    except (tarfile.TarError, zlib.error, EOFError, OSError) as e:
        raise ChainFileError(f"the source archive is not one arann files: it is damaged ({type(e).__name__})") from None
    if not files:
        raise ChainFileError("the source archive is not one arann files: it holds no files")
    return files, sorted(programs), dict(sorted(links.items()))


def _facts(record: dict, commit: Optional[str] = None) -> "tuple[str, str, int]":
    """(commit, chain name, version) of a build's record."""
    try:
        got = record["commit"], record["spec_name"], record["spec_version"]
        if not (_COMMIT.fullmatch(got[0]) and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", got[1]) and type(got[2]) is int):
            raise ValueError
        if commit is not None and commit != got[0]:
            raise ChainFileError(f"the build is of Metarium {got[0][:12]}, not {_plain(commit, 12)}")
        return got
    except (KeyError, TypeError, ValueError):
        raise ChainFileError("the build's record does not say which commit, chain and version it is") from None


def _file_sha(record: dict, name: str) -> str:
    try:
        sha = record["files"][name]["sha256"]
        if _SHA.fullmatch(sha):
            return sha
    except (KeyError, TypeError):
        pass
    raise ChainFileError(f"the build's record has no sha256 of {name}")


def file_source(kl: Any, tar_path: Path, *, commit: str, repo: str = REPO, record: dict, signer: Any, now: str,
                say: Say = print) -> dict:
    """The source of `commit` as ONE commit of the code book, writing only the files that differ from its head.
    `kl`: the code book, opened whole. Returns {kind: filed | already, commit, spec_version, commit_kuri, root_kuri,
    files, written, removed, symlinks}; `written` counts files, and every filing writes /CHAIN_SOURCE.json besides."""
    commit, name, version = _facts(record, commit)
    sha = _file_sha(record, TARBALL)
    if not _REPO.fullmatch(repo or ""):
        raise ChainFileError("the source's repository must be a plain https address")
    if kl.shallow:
        raise ChainFileError("the code book must be opened whole to file a source in it")
    with _plainly("the code book cannot be read"):
        live, head = _live_root(kl), _described(kl, kl.root_kuri)
    same = head is not None and (head["commit"], head.get("source_sha256")) == (commit, sha)

    def done(kind: str, h: dict, written: int = 0, removed: int = 0) -> dict:
        return {"kind": kind, "commit": commit, "spec_version": version, "commit_kuri": h["commit_kuri"],
                "root_kuri": _live_root(kl), "files": len(h["files"]), "written": written, "removed": removed,
                "symlinks": len(h["symlinks"])}
    if same and live == kl.root_kuri:
        say(f"the source of Metarium {commit[:12]} is already in your chain's code book")
        return done("already", head)
    if live != (kl.origin.known_root or None):
        raise ChainFileError("the code book has a newer head than the one that was opened. Nothing was written. "
                             + _AGAIN)
    with _plainly("the code book cannot be read"):
        held = _head_leaves(kl, head)
    message = f"Metarium {commit[:12]}: spec {version}"
    written, gone = 0, []
    if same:                                     # committed here, and cut off before the push
        if _worktree(kl) != held:
            raise ChainFileError("this copy of the code book holds half of another filing. Open it again")
    else:
        written, gone = _commit_source(kl, Path(tar_path), head, sha, commit=commit, repo=repo, name=name,
                                       version=version, message=message, author=_author(signer, now), now=now, say=say)
    say("putting the source in your chain's code book")
    # NOT KilaiLocal.push: that MERGES a head that moved, and what would land is then a tree nobody built
    with _plainly("the source may not have reached your chain's code book"):
        res = kl.push_fast_forward(signer=signer, committed_at=now, message=message)
    if res.kind != "fast_forward":
        raise ChainFileError(f"the source was not filed: another writer has the code book ({res.kind}), and its head "
                             f"was left as it is. {_AGAIN}")
    with _plainly("the code book cannot be read back"):
        return done("filed", _described(kl, kl.root_kuri), written, len(gone))


def _worktree(kl: Any) -> dict:
    """{path: address} of every file in the branch's working copy."""
    pre = f"/worktrees/{BRANCH}/"
    return {p[len(pre):]: k for p, k in kl.book.leaf_map().items() if p.startswith(pre)}


def _head_leaves(kl: Any, head: Optional[dict]) -> dict:
    """{path: address} of the head commit, refused unless it is exactly what its /CHAIN_SOURCE.json says."""
    from content import navigate
    store = kl.local_stack.book_store(kl.origin.book_uuid)
    if head is None:
        try:
            if kl.origin.known_root:
                navigate.resolve(store, kl.origin.known_root, f"/worktrees/{BRANCH}")
                raise ChainFileError(f"the code book holds files for {BRANCH} with no commit. Nothing was written over "
                                     f"them")
        except navigate.NotInTree:
            pass
        return {}
    held = {p.lstrip("/"): k for p, k in navigate.walk_leaves(store, head["tree"])}
    if {p: k for p, k in held.items() if p != SOURCE} != {p: f["kuri"] for p, f in head["files"].items()}:
        raise ChainFileError(f"the code book's head was changed by something else: its files are not the ones its "
                             f"{SOURCE} names. Nothing was written over them")
    return held


def _commit_source(kl: Any, tar_path: Path, head: Optional[dict], sha: str, *, commit: str, repo: str, name: str,
                   version: int, message: str, author: dict, now: str, say: Say) -> "tuple[int, list]":
    """Bring the working copy to the archive's files and commit it. Nothing leaves this machine here."""
    try:
        f = open(tar_path, "rb")
    except OSError as e:
        raise ChainFileError(f"the source archive cannot be opened ({type(e).__name__}): {tar_path}") from None
    with f:
        if hashlib.file_digest(f, "sha256").hexdigest() != sha:
            raise ChainFileError(f"{tar_path} is not the source archive the build's record names")
        files, programs, links = _scan(f, commit)
        have, was = _worktree(kl), (head or {}).get("files") or {}
        # the working copy counts too: a run that was cut off may have left files of its own there
        write = {p for p, h in files.items()
                 if p not in was or was[p]["sha256"] != h or have.get(p) != was[p]["kuri"]}
        gone = sorted(set(have) - set(files) - {SOURCE})
        say(f"filing the source of Metarium {commit[:12]}: {len(files)} files, {len(write)} new or changed, "
            f"{len(gone)} removed")
        with _plainly("the source could not be prepared for the code book"):
            kl.unfile_many(BRANCH, gone)         # first: a file may be a folder now
            batch, size = [], 0
            for rel, m, tar in _entries(f, commit):
                if rel not in write:
                    continue
                with tar.extractfile(m) as body:
                    data = body.read()
                if hashlib.sha256(data).hexdigest() != files[rel]:
                    raise ChainFileError(f"{tar_path} changed while it was being filed")
                if batch and (size + len(data) > BATCH_BYTES or len(batch) >= BATCH_FILES):
                    kl.file_many(BRANCH, batch)
                    batch, size = [], 0
                batch.append({"path": rel, "data": data})
                size += len(data)
            kl.file_many(BRANCH, batch)
            now_has = _worktree(kl)
            doc = {"format": SOURCE_FORMAT, "repo": repo, "commit": commit, "spec_name": name, "spec_version": version,
                   "source_sha256": sha, "executables": programs, "symlinks": links,
                   "files": {p: {"sha256": files[p], "kuri": now_has[p]} for p in sorted(files)}}
            kl.file(BRANCH, SOURCE, json.dumps(doc, indent=1).encode() + b"\n")
            kl.commit(BRANCH, message, author=author, committed_at=now)
        return len(write), gone


def genesis_build(data: Path, *, files: tuple = (TARBALL,), run: Optional[Callable] = None) -> Callable[[], Optional[tuple]]:
    """What `file_first` asks: (folder, record) of the build this chain's genesis was made from, `files` of it fetched
    again when they are not here; None when this machine does not know that build."""
    from . import nodebuild as nb

    def get() -> Optional[tuple]:
        said = nb.chain_build(Path(data) / "chain")
        job = next((j for j in nb.jobs(data) if said and j.id == said.get("build") and j.state == "done"), None)
        if job is None:
            return None
        rec = nb.ensure(data, job, files, **({"run": run} if run else {}))
        return nb.folder(data, job.id), rec
    return get


def file_first(kl: Any, *, get: Callable[[], Optional[tuple]], repo: str = REPO, signer: Any, now: str,
               say: Say = print) -> Optional[dict]:
    """Into an EMPTY code book, the source of the build the chain's genesis came from, so its history starts at the
    beginning. What `file_source` returns; None when the book is not empty or that build cannot be had."""
    from .gcpapply import ApplyError
    if source_head(kl) is not None:
        return None
    try:
        got = get()
    except (ApplyError, OSError, ValueError, LookupError) as e:
        got, why = None, f" ({type(e).__name__})"
    else:
        why = ""
    if got is None:
        say(f"the source your chain began with cannot be had{why}, so the code book starts at this upgrade")
        return None
    folder, record = got
    return file_source(kl, Path(folder) / TARBALL, commit=_facts(record)[0], repo=repo, record=record, signer=signer,
                       now=now, say=say)


# ---- the runtime and its records, in the data book ---------------------------------------------------------------------

def _runtime_files(kl: Any) -> "tuple[list, Callable[[str], bytes]]":
    """(paths, read) of /runtime in the data book, all of ONE head; a file the Reading Room filed counts too."""
    crf, root = _ops("chain-runtime-filed.py"), kl.root_kuri
    if not root:
        return [], {}.__getitem__
    return crf.book_reader(crf.book_runtime_paths(kl, root), lambda p: kl.read_shallow(p, root=root), kl.read_kuri,
                           kl.origin.book_uuid)


def _on_chain(kl: Any, genesis: str, what: str = "data") -> None:
    why = _ops("chain-runtime-filed.py").same_chain(kl.origin_stack.mnembook.genesis_hash(), genesis)
    if why:
        raise ChainFileError(f"this is not the {what} book of the chain being upgraded: {why}")


def _start(kl: Any, under: tuple = (RUNTIME,)) -> None:
    """Before anything is staged: every file will be named on the chain, and nothing half-done goes along."""
    from mnem_core.action_log import ActionLog
    if not kl.shallow:
        raise ChainFileError("the data book must be opened shallow to file in it")
    cb = _ops("chain-book.py")
    try:
        cb.require_attested_leaves(kl)
    except cb.Refused as e:
        raise ChainFileError("the data book cannot keep an upgrade's record as it is set now: "
                             + _problems(e)) from None
    if any(not a.path.startswith(tuple(u + "/" for u in under)) for a in kl.pending_log.actions):
        raise ChainFileError("this copy of the data book holds other work that is not pushed. Open it again")
    kl.pending_log = ActionLog()                 # ours, from a run that was cut off


def _push(kl: Any, files: dict, *, signer: Any, now: str, message: str) -> Any:
    with _plainly("the files may not have reached your chain's data book"):
        for path, data in files.items():
            kl.stage(path, data, recorded_at=now)
        res = kl.push_shallow(signer=signer, committed_at=now, message=message)
    if res.kind != "fast_forward":
        raise ChainFileError(f"the files were not filed: the data book is being written by something else "
                             f"({res.kind}). {_AGAIN}")
    return res


# ---- what the chain began as, in the data book ---------------------------------------------------------------------------

GENESIS = "/chain"
#: in the data book. The raw spec is the chain's first block, byte for byte: a node given another one makes another chain
GENESIS_FILES = {"spec.raw.json": f"{GENESIS}/chainspec-raw.json", "spec.json": f"{GENESIS}/chainspec.json"}
GENESIS_NOTE, GENESIS_RUNTIME = f"{GENESIS}/genesis.json", f"{GENESIS}/genesis-runtime.compact.compressed.wasm"
GENESIS_MANIFEST = f"{GENESIS}/genesis-manifest.toml"
GENESIS_FORMAT = "arann-chain-genesis/1"
NO_SOURCE = "which source this chain was built from was not known when this was filed"
_CODE_KEY = "0x3a636f6465"


def spec_state(raw: bytes) -> dict:
    """The raw spec's genesis state, {key: value}."""
    try:
        top = json.loads(raw)["genesis"]["raw"]["top"]
        if not top or _CODE_KEY not in top or not all(isinstance(v, str) for v in top.values()):
            raise ValueError
        return top
    except (ValueError, KeyError, TypeError):
        raise ChainFileError("the chain's raw spec cannot be read. Nothing was filed") from None


def genesis_wasm(raw: bytes) -> bytes:
    return bytes.fromhex(spec_state(raw)[_CODE_KEY][2:])


def built_the(wasm: bytes, folder: Path, record: dict, chain: str) -> bytes:
    """The build's manifest; raises unless that build made exactly this runtime."""
    manifest, built, _ = _build_files(folder, record, chain)
    if built != wasm:
        raise ChainFileError("the runtime in the chain's spec is not the one its build made. Nothing was filed")
    return manifest


def _held(kl: Any, folder: str) -> dict:
    """{path: bytes} of the files directly under `folder` in the data book, all of ONE head."""
    from content import navigate
    root = kl.root_kuri
    if not root:
        return {}
    try:
        kids = navigate.list_folder(kl._proxy_store(), root, folder)
    except navigate.NotInTree:
        return {}
    names = [f"{folder}/{c.label.strip('/').rsplit('/', 1)[-1]}" for c in kids if not c.is_folder and c.kuri]
    return {p: kl.read_shallow(p, root=root) for p in names}


def file_genesis(kl: Any, *, chain_root: Path, genesis: str, chain: str, public: dict, build: Optional[tuple],
                 signer: Any, now: str, say: Say = print) -> dict:
    """The chain's specs, its first runtime and a record of them, in ONE push to the data book (opened shallow), and read
    back. `build`: (folder, record) of the build the genesis was made from, or None when it cannot be had. The caller has
    compared the raw spec with the running chain. Create-only: a chain's genesis never changes, so a file that is there
    and is another one is refused. Returns {kind: filed | already, spec_sha256, root_kuri}."""
    files: dict = {}
    for name, path in GENESIS_FILES.items():
        try:
            files[path] = (Path(chain_root) / name).read_bytes()
        except OSError as e:
            raise ChainFileError(f"the chain's {name} cannot be read ({type(e).__name__}). Nothing was filed") from None
    raw = files[GENESIS_FILES["spec.raw.json"]]
    wasm = genesis_wasm(raw)
    files[GENESIS_RUNTIME] = wasm
    blake2 = "0x" + hashlib.blake2b(wasm, digest_size=32).hexdigest()
    made: dict = {}
    if build is not None:
        folder, record = build
        manifest = built_the(wasm, folder, record, chain)
        commit, _, version = _facts(record)
        files[GENESIS_MANIFEST] = manifest
        made = {"metarium_commit": commit, "spec_version": version, "node_sha256": _file_sha(record, "node")}
    sha = {p: hashlib.sha256(b).hexdigest() for p, b in files.items()}
    note = {"format": GENESIS_FORMAT, "chain": chain, "genesis": genesis, "runtime_blake2_256": blake2, **made,
            "sudo": public.get("sudo"), "validator": public.get("validator"),
            "source": {"repo": REPO, "commit": made["metarium_commit"]} if made else None,
            **({} if made else {"source_note": NO_SOURCE}),
            "files": sha}
    with _plainly("the data book cannot be read"):
        _on_chain(kl, genesis)
        held, runtime = _held(kl, GENESIS), _held(kl, RUNTIME)
    for path, body in files.items():
        if path in held and held[path] != body:
            raise ChainFileError(f"the data book already holds another {path}. A chain's genesis never changes, so nothing "
                                 f"was written over it")
    if GENESIS_NOTE in held:
        try:
            was = json.loads(held[GENESIS_NOTE])
            if (was["format"], was["genesis"]) != (GENESIS_FORMAT, genesis) or not set(was["files"].items()) <= set(sha.items()):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ChainFileError(f"the data book's {GENESIS_NOTE} is the record of something else. Nothing was written "
                                 f"over it") from None
    want = {p: b for p, b in files.items() if p not in held}
    if GENESIS_NOTE not in held:
        want[GENESIS_NOTE] = json.dumps({**note, "filed_at": now}, indent=1).encode() + b"\n"
    manifest_path = f"{RUNTIME}/manifest.toml"
    if GENESIS_MANIFEST in files and not any(p.startswith(manifest_path) for p in runtime):
        want[manifest_path] = files[GENESIS_MANIFEST]          # the one it runs now; an upgrade writes the next
    out = {"spec_sha256": sha[GENESIS_FILES["spec.raw.json"]]}
    if not want:
        say("your chain's genesis and spec files are already in its data book")
        return {"kind": "already", **out, "root_kuri": kl.root_kuri}
    _start(kl, (RUNTIME, GENESIS))
    say("filing your chain's genesis, its spec files and its first runtime in its data book")
    res = _push(kl, want, signer=signer, now=now, message=f"{chain}: genesis and spec files")
    return {"kind": "filed", **out, "root_kuri": res.origin_root}


def genesis_filed(kl: Any, spec_sha256: str, genesis: str) -> None:
    """Raises unless a FRESH view of the data book holds the specs, the runtime and the record, each with the hash the
    record names."""
    with _plainly("the data book cannot be read back"):
        held = _held(kl, GENESIS)
    try:
        note = json.loads(held[GENESIS_NOTE])
        ok = note["genesis"] == genesis and note["files"][GENESIS_FILES["spec.raw.json"]] == spec_sha256 and all(
            hashlib.sha256(held[p]).hexdigest() == h for p, h in note["files"].items())
    except (KeyError, ValueError, TypeError, AttributeError):
        ok = False
    if not ok:
        raise ChainFileError("the genesis and spec files were sent, and do not read back from the data book as they are here. "
                             "Run this again")


def _build_files(build_dir: Path, record: dict, chain: str) -> "tuple[bytes, bytes, str]":
    """(manifest, runtime, its blake2-256) of the build, each shown to be the one its record names."""
    _, name, version = _facts(record)
    got = []
    for file in ("manifest.toml", WASM):
        try:
            got.append((Path(build_dir) / file).read_bytes())
        except OSError as e:
            raise ChainFileError(f"the build's {file} cannot be read ({type(e).__name__})") from None
        if hashlib.sha256(got[-1]).hexdigest() != _file_sha(record, file):
            raise ChainFileError(f"the build's {file} is not the one its record names")
    blake2 = "0x" + hashlib.blake2b(got[1], digest_size=32).hexdigest()
    if blake2 != record.get("wasm_blake2_256"):
        raise ChainFileError("the build's runtime is not the one its record names")
    try:
        m = tomllib.loads(got[0].decode())
    except ValueError:
        raise ChainFileError("the build's manifest.toml cannot be read") from None
    if (m.get("spec_name"), m.get("spec_version")) != (name, version) or name != chain:
        raise ChainFileError(f"the build is not for {_plain(chain, 60)} at version {version}")
    return got[0], got[1], blake2


def file_runtime(kl: Any, *, build_dir: Path, build_record: dict, rehearsal: dict, chain: str, genesis: str, was: int,
                 code_book: str, source_commit_kuri: str, signer: Any, now: str, say: Say = print) -> dict:
    """The manifest, the runtime and the record of how it was tried, in ONE push to the data book (opened shallow).
    `chain`: the chain's spec_name; `rehearsal`: what chainrehearsal.judge returned; `code_book` and
    `source_commit_kuri`: where the source is. Returns {kind: filed | already, stem, spec_version, blake2, root_kuri,
    commit_kuri (None when already there)}."""
    commit, _, spec = _facts(build_record)
    manifest, wasm, blake2 = _build_files(build_dir, build_record, chain)
    if spec <= was:
        raise ChainFileError(f"the chain runs version {was} and this build is version {spec}: there is no new runtime "
                             f"to file")
    if not _KURI.fullmatch(source_commit_kuri or "") or not re.fullmatch(r"[0-9a-f-]{36}", code_book or ""):
        raise ChainFileError("the record must say where the source is: file the source first")
    crf = _ops("chain-runtime-filed.py")
    with _plainly("the data book cannot be read"):
        _on_chain(kl, genesis)
        paths, read = _runtime_files(kl)
        there = {p: crf.blake2_256(read(p)) for p in crf.wasm_paths(paths, spec)}
        held = tomllib.loads(read(crf.MANIFEST).decode()) if crf.MANIFEST in paths else {}
        mine = next((p for p, h in there.items() if h == blake2), None)
        old = next(iter(there), None) if mine is None else None
        if old and (old[:-len(WASM_SUFFIX)] + "-enacted.md" in paths or len(there) > 1):
            raise ChainFileError(f"another runtime with version {spec} was put on the chain ({old}). Two runtimes never "
                                 f"share a version. Nothing was written")
        if type(held.get("spec_version")) is int and held["spec_version"] > spec:
            raise ChainFileError(f"a later version, {held['spec_version']}, is already filed. Nothing was written")
        # one prepared and never put on the chain gives way to this one, under the same name: the book's history keeps it
        stem = (mine or old)[len(UPGRADES) + 1:-len(WASM_SUFFIX)] if mine or old else f"{now[:10]}-spec-{spec}"
        note = f"{UPGRADES}/{stem}.md"
        said = read(note).decode("utf-8", "replace") if note in paths and not old else None
    if said is not None and not crf.names_hash(said, blake2):
        raise ChainFileError(f"{note} is already there and is the record of another runtime. Nothing was written")
    files: dict = {}
    if old or (held.get("spec_name"), held.get("spec_version")) != (chain, spec):
        files[crf.MANIFEST] = manifest
    if mine is None:
        files[f"{UPGRADES}/{stem}{WASM_SUFFIX}"] = wasm
    if said is None:
        files[note] = _before(stem=stem, chain=chain, genesis=genesis, was=was, spec=spec, commit=commit,
                              build=Path(build_dir).name, blake2=blake2, wasm_sha=hashlib.sha256(wasm).hexdigest(),
                              node_sha=_file_sha(build_record, "node"), rehearsal=rehearsal, code_book=code_book,
                              source=source_commit_kuri, now=now)
    out = {"stem": stem, "spec_version": spec, "blake2": blake2}
    if not files:
        say(f"version {spec} of your chain is already filed in its data book ({stem})")
        return {"kind": "already", **out, "root_kuri": kl.root_kuri, "commit_kuri": None}
    _start(kl)
    say(f"filing version {spec} of your chain, its manifest and its record in the data book")
    res = _push(kl, files, signer=signer, now=now, message=f"{chain}: runtime spec {spec}, before its upgrade")
    return {"kind": "filed", **out, "root_kuri": res.origin_root, "commit_kuri": res.commit_kuri}


def _before(*, stem: str, chain: str, genesis: str, was: int, spec: int, commit: str, build: str, blake2: str,
            wasm_sha: str, node_sha: str, rehearsal: dict, code_book: str, source: str, now: str) -> bytes:
    try:
        n = {k: int(rehearsal[k]) for k in ("spec_version", "blocks", "finalized", "kinds_of_records", "records")}
        if (rehearsal["spec_name"], n["spec_version"]) != (chain, spec):
            raise ChainFileError("the trial on a copy of the chain was of another runtime. Nothing was written")
    except (KeyError, TypeError, ValueError):
        raise ChainFileError("the trial on a copy of the chain has no result to file. Nothing was written") from None
    return f"""# {chain}: version {was} to version {spec}

Written before the upgrade was signed. Not enacted yet. When it is, `{stem}-enacted.md` beside this file
says so.

- Chain: `{chain}`
- Genesis: `{_plain(genesis, 80)}`
- From version: {was}
- To version: {spec}
- Metarium commit: `{commit}`
- Build: `{_plain(build, 120)}`
- Runtime, blake2-256: `{blake2}`
- Runtime, sha256: `{wasm_sha}`
- Node program, sha256: `{node_sha}`
- Filed: {_plain(now, 40)}

## Tried on a copy of the chain

The copy took the new runtime and kept every kind of record.

- Version it ran: {spec}
- Blocks made: {n['blocks']}
- Blocks finalised: {n['finalized']}
- Kinds of records checked: {n['kinds_of_records']}
- Records in the chain then: {n['records']}

## The source

- Code book: `{code_book}`
- Commit in that book: `{source}`
""".encode()


def file_done(kl: Any, *, stem: str, act: dict, enacted: dict, signer: Any, now: str, say: Say = print) -> dict:
    """After the upgrade: /runtime/upgrades/<stem>-enacted.md beside the record written before it, which stays as it is.
    `act`: what chainenact.enact returned ({act, tx_hash, block, spec_version, code}); `enacted`: {finalized, node,
    node_sha256}, the height the chain had finalised and the program its node runs. Returns {kind: filed | already,
    path, root_kuri, commit_kuri}."""
    crf, m = _ops("chain-runtime-filed.py"), _STEM.fullmatch(stem or "")
    if not m:
        raise ChainFileError("that is not the name of a filed upgrade")
    spec, path = int(m[1]), f"{UPGRADES}/{stem}-enacted.md"
    code = str(act.get("code") or "")
    if act.get("spec_version") != spec or not re.fullmatch(r"0x[0-9a-f]{64}", code):
        raise ChainFileError(f"what was enacted is not version {spec}. Nothing was written")
    with _plainly("the data book cannot be read"):
        paths, read = _runtime_files(kl)
        if not {f"{UPGRADES}/{stem}.md", f"{UPGRADES}/{stem}{WASM_SUFFIX}"} <= set(paths):
            raise ChainFileError(f"{stem} is not filed in this data book. Nothing was written")
        if crf.blake2_256(read(f"{UPGRADES}/{stem}{WASM_SUFFIX}")) != code:
            raise ChainFileError(f"what was enacted is not the runtime filed as {stem}. Nothing was written")
        said = read(path).decode("utf-8", "replace") if path in paths else None
    if said is not None:
        if not crf.names_hash(said, code):
            raise ChainFileError(f"{path} is already there and is of another runtime. Nothing was written")
        say(f"the end of the record is already filed ({stem})")
        return {"kind": "already", "path": path, "root_kuri": kl.root_kuri, "commit_kuri": None}

    def told(d: dict, k: str) -> str:
        return "not known" if d.get(k) is None else f"`{_plain(d[k], 200)}`"
    text = f"""# Enacted: version {spec}

The upgrade that `{stem}.md` was written for is on the chain.

- Version: {spec}
- Runtime, blake2-256: `{code}`
- Act: {told(act, 'act')}
- Transaction: {told(act, 'tx_hash')}
- Block: {told(act, 'block')}
- Finalised height when this was written: {told(enacted, 'finalized')}
- Node program: {told(enacted, 'node')}
- Node program, sha256: {told(enacted, 'node_sha256')}
- Written: {_plain(now, 40)}
"""
    _start(kl)
    res = _push(kl, {path: text.encode()}, signer=signer, now=now, message=f"runtime spec {spec}: enacted")
    say("the record of the upgrade is complete in your chain's data book")
    return {"kind": "filed", "path": path, "root_kuri": res.origin_root, "commit_kuri": res.commit_kuri}


# ---- the gate ----------------------------------------------------------------------------------------------------------

def require_filed(data_kl: Any, code_kl: Any, *, spec: int, blake2: str, chain: str, genesis: str,
                  commit: str) -> None:
    """Right before the one signature: raises unless this very runtime, its manifest and its record are in the data
    book, both books are on the chain being upgraded, and the code book's head is the source it was built from. Open
    both books again for this (shallow), so that it reads what is on the chain now."""
    crf = _ops("chain-runtime-filed.py")
    with _plainly("your chain's books cannot be read, so the upgrade does not go on"):
        try:
            hosts = crf.gate(data_kl, spec, blake2, chain=chain, out=lambda *_: None)
        except crf.NotFiled as e:
            unread = any("could not be read" in str(p) for p in e.problems)      # nobody knows what it holds: only ask again
            raise (ChainFileError if unread else NotAsFiled)("this runtime is not filed in the chain's data book: "
                                 + _problems(e)) from None
        why = crf.same_chain(hosts, genesis)
        if why:
            raise ChainFileError(f"this is not the data book of the chain being upgraded: {why}")
        _on_chain(code_kl, genesis, "code")
        head = source_head(code_kl)
    if head is None:
        raise NotAsFiled("the chain's code book is empty: the source of this runtime is not filed")
    if head["commit"] != commit:
        raise NotAsFiled(f"the code book's head is the source of Metarium {head['commit'][:12]}, not of "
                             f"{_plain(commit, 12)}")
