"""git-remote-mnem — a codebook as a real git remote (`git push origin`, `git fetch origin`).

THE LAYOUT. A codebook keeps doing what it does today, and gains its git history beside it:

    /worktrees/main/…            the source tree of git `refs/heads/main` (kilai branch `main`), exactly
                                 what `deploy_service`, the room browser and `release-code.py` already read
    /git/HEAD                    `ref: refs/heads/main`
    /git/refs/heads/<branch>     `<sha>\\n`, one leaf per ref (so pushes to different refs never collide)
    /git/refs/tags/<tag>         `<sha>\\n`
    /git/bundles/<sha>.bundle    an incremental git bundle whose tip is <sha> (at most BUNDLE_PART_BYTES;
                                 a larger one is <sha>.part-NNN + <sha>.parts.json), excluding every ref the book
                                 already held: replaying the bundles yields EXACT history (same SHAs as
                                 GitHub), and a checkout of `main` never carries it

    /git/modes.json              every non-regular file of `main` (`100755` executables, `120000` symlinks
                                 stored as their target text, `160000` submodules, which are NOT mirrored):
                                 the tree under /worktrees/main holds bytes only, so this says what it lost

THE INVARIANT fetch relies on: bundles are never deleted, and every object any ref ever pointed at is in
some bundle. A sha with a bundle named by it is fetched by first fetching its bundle's prerequisites (each
a commit some bundle holds), then unbundling it. A sha with no bundle of its own (a branch created at an
existing commit, or a commit whose tip was later deleted or force-moved) is fetched by replaying the
current tips, and if that is not enough, every bundle in the book.

THE PUSH CONTRACT is git's, enforced against the BOOK (not only the client's view): a non-fast-forward
update needs `+` and is refused outright on the default branch; deleting the default branch is refused; an
existing tag never moves without `+`. Every push is built on a FRESH view of origin and lands as ONE
anchored root flip pinned to that view (`KilaiLocal.push_fast_forward`) — never a merge. If origin moved,
the whole push is rebuilt from a new view (bounded), so the fast-forward checks are always judged against
what origin holds when the root flips.

Ports: `DirPort` (a plain directory — tests and dry runs) and `KilaiPort` (a codebook, through a kilai
worktree rebuilt per operation over a persistent content-addressed store). The helper protocol itself is
`RemoteHelper`, driven by `ops/git-remote-mnem`.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Callable, IO, Iterable, Optional

from .gitbook import GitBookError

GIT_DIR_IN_BOOK = "/git"
DEFAULT_BRANCH = "main"
DEFAULT_REF = f"refs/heads/{DEFAULT_BRANCH}"
REF_PREFIXES = ("refs/heads/", "refs/tags/")
PUSH_ATTEMPTS = 4


class RemoteError(RuntimeError):
    """A rule of the remote was broken, or the book could not be read the way the layout promises."""


# ---- git plumbing ------------------------------------------------------------------------------------

def _git_env() -> dict:
    """The environment for every git child: NOTHING named MNEM_*. A hook in the user's repo (git runs
    `reference-transaction` on `update-ref`) sees its environment, and the operator's seed and relay token
    must never be in reach of a repo-supplied script."""
    return {k: v for k, v in os.environ.items() if not k.startswith("MNEM_")}


def _run(git_dir: str, *args: str, input: Optional[bytes] = None, quiet: bool = False):
    return subprocess.run(["git", f"--git-dir={git_dir}", *args], input=input, env=_git_env(),
                          stdout=subprocess.DEVNULL if quiet else subprocess.PIPE,
                          stderr=subprocess.DEVNULL if quiet else subprocess.PIPE)


def _git(git_dir: str, *args: str, input: Optional[bytes] = None, check: bool = True) -> bytes:
    p = _run(git_dir, *args, input=input)
    if check and p.returncode != 0:
        raise RemoteError(f"git {' '.join(args[:3])}: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout


def _has_object(git_dir: str, sha: str) -> bool:
    return _run(git_dir, "cat-file", "-e", sha, quiet=True).returncode == 0


def _is_ancestor(git_dir: str, old: str, new: str) -> bool:
    return _run(git_dir, "merge-base", "--is-ancestor", old, new, quiet=True).returncode == 0


def bundle_prerequisites(data: bytes) -> list[str]:
    """The prerequisite commits named in a bundle's header (`-<sha> …` lines), v2 or v3."""
    out: list[str] = []
    for raw in data.split(b"\n")[1:]:
        if not raw:
            break
        if raw.startswith(b"-"):
            out.append(raw[1:].split(b" ", 1)[0].decode())
    return out


TMP_REF_PREFIX = "refs/mnem-push/"


def clear_tmp_refs(git_dir: str) -> None:
    """Remove temporary refs a killed helper left behind."""
    for ref in _git(git_dir, "for-each-ref", "--format=%(refname)", TMP_REF_PREFIX, check=False).split():
        _git(git_dir, "update-ref", "-d", ref.decode(), check=False)


def make_bundle(git_dir: str, tip: str, exclude: Iterable[str]) -> Optional[bytes]:
    """An incremental bundle whose single ref is `tip`, excluding every sha in `exclude` that this repo has.
    None when there is nothing new to carry (the tip is already reachable from the exclusions)."""
    tmp_ref = f"{TMP_REF_PREFIX}{tip}"
    _git(git_dir, "update-ref", tmp_ref, tip)
    try:
        nots = [s for s in sorted(set(exclude)) if s != tip and _has_object(git_dir, s)]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "b.bundle")
            args = ["bundle", "create", "-q", path, tmp_ref]
            if nots:
                args += ["--not", *nots]
            p = _run(git_dir, *args)
            if p.returncode != 0:
                if b"empty bundle" in p.stderr:
                    return None
                raise RemoteError(f"git bundle create: {p.stderr.decode(errors='replace').strip()}")
            with open(path, "rb") as f:
                return f.read()
    finally:
        _git(git_dir, "update-ref", "-d", tmp_ref, check=False)


def unbundle(git_dir: str, data: bytes) -> None:
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "b.bundle")
        with open(path, "wb") as f:
            f.write(data)
        _git(git_dir, "bundle", "unbundle", path)


@dataclass
class TreeChange:
    adds: dict = field(default_factory=dict)       # path -> bytes
    deletes: list = field(default_factory=list)    # paths
    modes: dict = field(default_factory=dict)      # path -> mode, for every NON-regular file of the new tree

    def __bool__(self) -> bool:
        return bool(self.adds or self.deletes)


def _blobs(git_dir: str, shas: list[str]) -> dict[str, bytes]:
    """Read many blobs through ONE `git cat-file --batch`."""
    if not shas:
        return {}
    out = _git(git_dir, "cat-file", "--batch", input=("\n".join(shas) + "\n").encode())
    res: dict[str, bytes] = {}
    i = 0
    for sha in shas:
        nl = out.index(b"\n", i)
        header = out[i:nl].split()
        size = int(header[2])
        res[sha] = out[nl + 1: nl + 1 + size]
        i = nl + 1 + size + 1
    return res


def _ls_tree(git_dir: str, commit: str) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """(path -> (mode, blob sha) for every blob of `commit`, path -> mode for every non-regular entry —
    executables, symlinks, and submodules, which are not blobs and so are never mirrored)."""
    out = _git(git_dir, "ls-tree", "-r", "-z", commit)
    files: dict[str, tuple[str, str]] = {}
    odd: dict[str, str] = {}
    for entry in out.split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        mode, kind, sha = meta.decode().split(" ")
        if kind == "blob":
            files[path.decode()] = (mode, sha)
        if mode != "100644":
            odd[path.decode()] = mode
    return files, odd


def tree_change(git_dir: str, old: Optional[str], new: str, *, book_paths: set) -> TreeChange:
    """What the book's `main` worktree must do to become `new`'s tree, judged against what the BOOK holds
    (`book_paths`), not only the git diff: something outside git (a release push, a room upload) may have
    added or removed files there. Deletes = book paths `new` lacks; adds = files git changed old→new plus
    every file of `new` the book lacks (all of `new` on a first push). A symlink is stored as its target
    text, as git stores it; modes are reported in `modes` (see /git/modes.json)."""
    new_files, odd = _ls_tree(git_dir, new)
    if old:
        old_files, _ = _ls_tree(git_dir, old)
        changed = {p for p, v in new_files.items() if old_files.get(p) != v}
    else:
        changed = set(new_files)
    changed |= {p for p in new_files if p not in book_paths}
    gone = sorted(p for p in book_paths if p not in new_files)
    blobs = _blobs(git_dir, sorted({new_files[p][1] for p in changed}))
    return TreeChange(adds={p: blobs[new_files[p][1]] for p in sorted(changed)}, deletes=gone, modes=odd)


# ---- ports: where the book lives ------------------------------------------------------------------------

class View:
    """One consistent read of origin, plus the writes staged against it. `commit` lands them as one flip,
    or returns `diverged` when origin moved since this view was taken."""

    def refs(self) -> dict[str, str]: raise NotImplementedError
    def head(self) -> Optional[str]: raise NotImplementedError
    def bundle(self, sha: str) -> Optional[bytes]:
        return read_bundle(self, sha)

    def bundle_shas(self) -> set[str]:
        return {name_sha for name_sha, _kind in _bundle_names(self.git_files("bundles"))}

    def git_size(self, rel: str) -> Optional[int]:      # bytes of /git/<rel>, None when absent
        data = self.git_read(rel)
        return None if data is None else len(data)
    def tree_paths(self) -> set[str]: raise NotImplementedError
    def git_files(self, folder: str) -> list[str]: raise NotImplementedError   # rel paths under /git/<folder>/
    def git_read(self, rel: str) -> Optional[bytes]: raise NotImplementedError  # /git/<rel>
    def stage(self, *, git_adds: dict, git_deletes: list, tree: Optional[TreeChange]) -> None: raise NotImplementedError
    def commit(self, message: str) -> str: raise NotImplementedError    # fast_forward | up_to_date | diverged | contended


def _ref_rel(ref: str) -> str:
    if not ref.startswith(REF_PREFIXES):
        raise RemoteError(f"{ref}: only branches (refs/heads/) and tags (refs/tags/) live in a codebook")
    if ".." in ref or ref.endswith("/") or "//" in ref:
        raise RemoteError(f"{ref}: not a valid ref name")
    return ref


class DirPort:
    """A codebook stand-in on the filesystem: `<root>/git/…` mirrors `/git/`, `<root>/tree/…` the `main`
    worktree, and `<root>/VERSION` is the root the CAS pins. For tests and local dry runs."""

    def __init__(self, root: str):
        self.root = os.path.abspath(root)

    def snapshot(self) -> "View":
        os.makedirs(self.root, exist_ok=True)
        return _DirView(self.root, self._version())

    def _version(self) -> int:
        try:
            with open(os.path.join(self.root, "VERSION")) as f:
                return int(f.read().strip() or 0)
        except FileNotFoundError:
            return 0


class _DirView(View):
    def __init__(self, root: str, version: int):
        self.root, self.version = root, version
        self._staged: Optional[tuple] = None

    def _read(self, rel: str) -> Optional[bytes]:
        try:
            with open(os.path.join(self.root, rel), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def _walk(self, top: str) -> list[str]:
        base = os.path.join(self.root, top)
        out = []
        for d, _sub, files in os.walk(base):
            out += [os.path.relpath(os.path.join(d, f), base) for f in files]
        return sorted(out)

    def refs(self):
        return {f"refs/{p}": self._read(f"git/refs/{p}").decode().strip() for p in self._walk("git/refs")}

    def head(self):
        h = self._read("git/HEAD")
        return h.decode().strip()[len("ref: "):] if h else None

    def git_size(self, rel):
        try:
            return os.path.getsize(os.path.join(self.root, "git", rel))
        except FileNotFoundError:
            return None

    def tree_paths(self):
        return set(self._walk("tree"))

    def git_files(self, folder):
        return [f"{folder.strip('/')}/{p}" for p in self._walk(f"git/{folder.strip('/')}")]

    def git_read(self, rel):
        return self._read(f"git/{rel}")

    def stage(self, *, git_adds, git_deletes, tree):
        self._staged = (dict(git_adds), list(git_deletes), tree)

    def commit(self, message):
        if not self._staged:
            return "up_to_date"
        with open(os.path.join(self.root, ".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            if DirPort(self.root)._version() != self.version:
                return "diverged"
            adds, deletes, tree = self._staged
            # deletes first (a file may become a folder), the tree before the refs (a reader that sees a
            # ref must find its tree), every write through a temp file + rename
            for rel in [*((f"tree/{k}" for k in tree.deletes) if tree else ()), *(f"git/{k}" for k in deletes)]:
                path = os.path.join(self.root, rel)
                if os.path.exists(path):
                    os.remove(path)
            tree_adds = list(((f"tree/{k}", v) for k, v in tree.adds.items()) if tree else ())
            ref_last = sorted(((f"git/{k}", v) for k, v in adds.items()), key=lambda kv: kv[0].startswith("git/refs/"))
            for rel, data in [*tree_adds, *ref_last]:
                path = os.path.join(self.root, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(path + ".tmp", path)
            with open(os.path.join(self.root, "VERSION"), "w") as f:
                f.write(str(self.version + 1))
            with open(os.path.join(self.root, "LOG"), "a") as f:
                f.write(json.dumps({"version": self.version + 1, "message": message}) + "\n")
        self._staged = None
        return "fast_forward"


class KilaiPort:
    """A codebook through kilai. `open_worktree()` returns `(KilaiLocal, signer)` freshly cloned from
    origin (the live wiring keeps the content-addressed store between operations, so a re-clone moves
    only what changed); every snapshot is therefore exactly origin's root, and nothing a failed push left
    behind can leak into the next one."""

    def __init__(self, open_worktree: Callable[[], tuple], *, author: Callable[[Any], dict],
                 now: Callable[[], str]):
        self.open_worktree, self.author, self.now = open_worktree, author, now

    def snapshot(self) -> "View":
        kl, signer = self.open_worktree()
        return _KilaiView(kl, signer, self.author, self.now)


class _KilaiView(View):
    def __init__(self, kl, signer, author, now):
        self.kl, self.signer, self.author, self.now = kl, signer, author, now
        self._dirty = False
        self._tree: Optional[TreeChange] = None

    def _rel(self, path: str) -> str:
        return path[len(GIT_DIR_IN_BOOK) + 1:]

    def refs(self):
        out = {}
        for p in self.kl.list_at(f"{GIT_DIR_IN_BOOK}/refs"):
            out[self._rel(p)] = self.kl.read_at(p).decode().strip()
        return out

    def head(self):
        h = self.kl.read_at(f"{GIT_DIR_IN_BOOK}/HEAD")
        return h.decode().strip()[len("ref: "):] if h else None

    def git_size(self, rel):
        leaf = self.kl.book._leaves.get(f"{GIT_DIR_IN_BOOK}/{rel}")    # the tree's own size; nothing read
        return None if leaf is None else int(leaf.size)

    def tree_paths(self):
        prefix = f"/worktrees/{DEFAULT_BRANCH}/"
        return {p[len(prefix):] for p in self.kl.book.leaf_map() if p.startswith(prefix)}

    def git_files(self, folder):
        return [self._rel(p) for p in self.kl.list_at(f"{GIT_DIR_IN_BOOK}/{folder.strip('/')}")]

    def git_read(self, rel):
        return self.kl.read_at(f"{GIT_DIR_IN_BOOK}/{rel}")

    def stage(self, *, git_adds, git_deletes, tree):
        kl = self.kl
        if git_deletes:
            kl.unfile_at([f"{GIT_DIR_IN_BOOK}/{k}" for k in git_deletes])
        if git_adds:
            kl.file_at([{"path": f"{GIT_DIR_IN_BOOK}/{k}", "data": v} for k, v in sorted(git_adds.items())])
        if tree:
            present = self.tree_paths()                    # deletes first: a file may become a folder
            gone = [p for p in tree.deletes if p in present]
            if gone:
                kl.unfile_many(DEFAULT_BRANCH, gone)
            if tree.adds:
                kl.file_many(DEFAULT_BRANCH, [{"path": p, "data": d} for p, d in sorted(tree.adds.items())])
        self._dirty = bool(git_adds or git_deletes or tree)
        self._tree = tree

    def commit(self, message):
        if not self._dirty:
            return "up_to_date"
        if self._tree:
            try:
                self.kl.commit(DEFAULT_BRANCH, message, author=self.author(self.signer), committed_at=self.now())
            except GitBookError as e:
                # the book's main ALREADY holds exactly this tree (a first push over a release push of the
                # same commit): nothing to commit on main, and the git history still lands
                if "nothing to commit" not in str(e):
                    raise
        res = self.kl.push_fast_forward(signer=self.signer, committed_at=self.now(), message=message)
        return res.kind


# ---- the helper protocol ---------------------------------------------------------------------------------

@dataclass
class PushSpec:
    force: bool
    src: str
    dst: str


class RemoteHelper:
    """gitremote-helpers(7): capabilities `fetch`, `push`, `option`. `port.snapshot()` gives a fresh
    view; `git_dir` is the client's repository (git sets GIT_DIR for a helper)."""

    def __init__(self, port: Any, git_dir: str, *, log: Optional[IO] = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.port, self.git_dir, self.log, self.sleep = port, git_dir, log, sleep
        self._view: Optional[View] = None

    def _say(self, msg: str) -> None:
        if self.log is not None:
            self.log.write(f"mnem: {msg}\n")
            self.log.flush()

    def run(self, stdin: IO, stdout: IO) -> None:
        def out(s: str) -> None:
            stdout.write(s)
            stdout.flush()

        lines = iter(stdin.readline, "")
        for line in lines:
            line = line.rstrip("\n")
            if line == "":
                return
            if line == "capabilities":
                out("fetch\npush\noption\n\n")
            elif line.startswith("option "):
                out("ok\n" if line.split(" ")[1] in ("verbosity", "progress") else "unsupported\n")
            elif line in ("list", "list for-push"):
                out(self.list())
            elif line.startswith("fetch "):
                wants = [line.split(" ")[1]]
                for more in lines:
                    more = more.rstrip("\n")
                    if more == "":
                        break
                    wants.append(more.split(" ")[1])
                self.fetch(wants)
                out("\n")
            elif line.startswith("push "):
                specs = [line[len("push "):]]
                for more in lines:
                    more = more.rstrip("\n")
                    if more == "":
                        break
                    specs.append(more[len("push "):])
                out(self.push([self._parse(s) for s in specs]))
            else:
                raise RemoteError(f"unknown helper command {line!r}")

    @staticmethod
    def _parse(spec: str) -> PushSpec:
        force = spec.startswith("+")
        src, dst = spec.lstrip("+").split(":", 1)
        return PushSpec(force=force, src=src, dst=dst)

    # -- list / fetch --
    def list(self) -> str:
        self._view = self.port.snapshot()
        refs = self._view.refs()
        lines = [f"{sha} {ref}" for ref, sha in sorted(refs.items())]
        head = self._view.head()
        if head and head in refs:
            lines.append(f"@{head} HEAD")
        return "".join(f"{x}\n" for x in lines) + "\n"

    def fetch(self, wants: list[str]) -> None:
        view = self._view or self.port.snapshot()
        have_bundles = view.bundle_shas()
        refs = view.refs()
        for sha in wants:
            self._ensure(view, sha, have_bundles, refs, set())

    def _ensure(self, view: View, sha: str, have_bundles: set, refs: dict, seen: set) -> None:
        if sha in seen or _has_object(self.git_dir, sha):
            return
        seen.add(sha)
        if sha not in have_bundles:
            # never a tip itself (a branch made at an existing commit, or inside a bundle whose tip was later
            # deleted or force-moved): the current tips first, then, if that is not enough, every bundle
            for tip in sorted(set(refs.values())):
                self._ensure(view, tip, have_bundles, refs, seen)
            for tip in sorted(have_bundles):
                if _has_object(self.git_dir, sha):
                    break
                self._ensure(view, tip, have_bundles, refs, seen)
            if not _has_object(self.git_dir, sha):
                raise RemoteError(f"{sha}: not in any bundle in the codebook")
            return
        data = view.bundle(sha)
        for pre in bundle_prerequisites(data):
            self._ensure(view, pre, have_bundles, refs, seen)
        self._say(f"unbundling {sha[:12]}")
        unbundle(self.git_dir, data)

    # -- push --
    def push(self, specs: list[PushSpec]) -> str:
        status, _ = self.push_status(specs)
        return "".join(f"{status[s.dst]}\n" for s in specs) + "\n"

    def push_status(self, specs: list[PushSpec], *,
                    extra: Optional[Callable[[View, dict], tuple]] = None,
                    landing: bool = False, repair: bool = False) -> tuple[dict, str]:
        """The push, returning `({dst: "ok …" | "error …"}, outcome)`. `extra(view, status)` runs on EVERY
        attempt's fresh view, after the refs are planned, and returns `(adds, note)`: more `/git/` files to
        land IN THE SAME FLIP (a pull request's record next to the ref it moves). It is not called when any
        ref was refused, so a record never lands without its ref; raising `RemoteError` aborts the push."""
        status: dict[str, str] = {}
        outcome = "up_to_date"
        clear_tmp_refs(self.git_dir)
        for attempt in range(1, PUSH_ATTEMPTS + 1):
            view = self.port.snapshot()
            status, git_adds, git_deletes, tree, notes = self._plan(view, specs, landing=landing, repair=repair)
            moving = set(git_deletes) | {k for k in git_adds if k.startswith(REF_PREFIXES)}
            if extra is not None:
                if any(st.startswith("error") for st in status.values()):
                    outcome = "refused"
                    break
                adds, note = extra(view, status)
                git_adds.update(adds)
                notes.append(note)
            if not (git_adds or git_deletes or tree):
                break
            view.stage(git_adds=git_adds, git_deletes=git_deletes, tree=tree)
            outcome = view.commit("git push\n\n" + "\n".join(notes))
            if outcome in ("fast_forward", "up_to_date"):
                break
            self._say(f"origin moved during the push ({outcome}); rebuilding on a fresh view "
                      f"(attempt {attempt}/{PUSH_ATTEMPTS})")
            if attempt == PUSH_ATTEMPTS:
                # nothing landed: every ref this push would have moved reports the failure
                status = {dst: (f"error {dst} fetch first: origin kept moving ({outcome})"
                                if dst in moving else st) for dst, st in status.items()}
                break
            self.sleep(min(2.0 * attempt, 6.0))
        self._view = None
        return status, outcome

    def _plan(self, view: View, specs: list[PushSpec], *, landing: bool = False, repair: bool = False):
        refs = view.refs()
        protected = _book_config(view).get("protect_main", False)
        bundled = view.bundle_shas()
        head = view.head()
        default = head or DEFAULT_REF
        status: dict[str, str] = {}
        git_adds: dict[str, bytes] = {}
        git_deletes: list[str] = []
        tree: Optional[TreeChange] = None
        notes: list[str] = []
        exclude = set(refs.values())
        for s in specs:
            try:
                dst = _ref_rel(s.dst)
            except RemoteError as e:
                status[s.dst] = f"error {s.dst} {e}"
                continue
            old = refs.get(dst)
            if not s.src:                                   # a delete
                if dst == default:
                    status[dst] = f"error {dst} deleting the default branch is refused"
                elif old is None:
                    status[dst] = f"error {dst} no such ref"
                else:
                    git_deletes.append(dst)
                    notes.append(f"delete {dst} (was {old})")
                    status[dst] = f"ok {dst}"
                continue
            new = _git(self.git_dir, "rev-parse", s.src).decode().strip()
            if dst == default and protected and not landing and old != new and old is not None:
                status[dst] = (f"error {dst} protected: main moves only by landing a reviewed pull request "
                               f"(ops/codebook-pr.py land)")
                continue
            if old == new:
                status[dst] = f"ok {dst}"
                continue
            if old is not None:
                if not _has_object(self.git_dir, old):
                    status[dst] = f"error {dst} fetch first"
                    continue
                ff = _is_ancestor(self.git_dir, old, new)
                if dst.startswith("refs/tags/") and not s.force:
                    status[dst] = f"error {dst} already exists"
                    continue
                if not ff and dst == default:
                    status[dst] = f"error {dst} non-fast-forward (a forced push to the default branch is refused)"
                    continue
                if not ff and not s.force:
                    status[dst] = f"error {dst} non-fast-forward"
                    continue
            if new not in bundled and new not in git_adds_tips(git_adds):
                data = make_bundle(self.git_dir, new, exclude)
                if data is not None:
                    git_adds.update(bundle_files(new, data))
            exclude.add(new)
            git_adds[dst] = (new + "\n").encode()
            notes.append(f"{dst} {old or '(new)'} -> {new}")
            if dst == default:
                tree = tree_change(self.git_dir, old and _peel(self.git_dir, old), _peel(self.git_dir, new),
                                   book_paths=view.tree_paths())
                git_adds["modes.json"] = (json.dumps(tree.modes, indent=1, sort_keys=True) + "\n").encode()
                subs = sorted(p for p, m in tree.modes.items() if m == "160000")
                if subs:
                    self._say(f"submodules are not mirrored into the tree: {', '.join(subs[:5])}")
            status[dst] = f"ok {dst}"
        # REPAIR: a bundle filed whole before parts existed, and too big for a gateway to serve, is re-filed
        # as parts IN THE SAME FLIP (only when this push writes anyway, so a read never writes)
        if repair or git_adds or git_deletes or tree:
            for sha, kind in _bundle_names(view.git_files("bundles")):
                size = view.git_size(f"bundles/{sha}.bundle") if kind == "whole" else None
                if size is not None and size > BUNDLE_PART_BYTES:
                    data = view.git_read(f"bundles/{sha}.bundle")
                    git_adds.update(bundle_files(sha, data))
                    git_deletes.append(f"bundles/{sha}.bundle")
                    notes.append(f"bundle {sha} re-filed as parts ({size} bytes)")
        if (git_adds or git_deletes) and head is None:
            git_adds["HEAD"] = f"ref: {DEFAULT_REF}\n".encode()
        return status, git_adds, git_deletes, tree, notes


BOOK_CONFIG = "config.json"     # /git/config.json: {"protect_main": bool}


def _book_config(view: View) -> dict:
    raw = view.git_read(BOOK_CONFIG)
    try:
        cfg = json.loads(raw) if raw else {}
    except ValueError:
        return {"protect_main": True}       # unreadable config: fail closed
    return cfg if isinstance(cfg, dict) else {"protect_main": True}


def git_adds_tips(git_adds: dict) -> set:
    return {sha for sha, _kind in _bundle_names(k for k in git_adds if k.startswith("bundles/"))}


#: The largest single object a bundle is stored as. A media gateway serves an object in one response, and
#: a 66 MB bundle came back as HTTP 500 from one (Metarium on mummai, 2026-12-01); 16 MiB is well inside
#: every gateway's limit and still few objects for a large history.
BUNDLE_PART_BYTES = 16 * 1024 * 1024


def bundle_files(sha: str, data: bytes) -> dict:
    """The /git/ files a bundle is stored as: `bundles/<sha>.bundle` when it fits one object, else numbered
    parts `bundles/<sha>.part-000…` plus `bundles/<sha>.parts.json` ({size, sha256, parts}) to join them."""
    if len(data) <= BUNDLE_PART_BYTES:
        return {f"bundles/{sha}.bundle": data}
    names, out = [], {}
    for i in range(0, len(data), BUNDLE_PART_BYTES):
        name = f"{sha}.part-{i // BUNDLE_PART_BYTES:03d}"
        out[f"bundles/{name}"] = data[i:i + BUNDLE_PART_BYTES]
        names.append(name)
    out[f"bundles/{sha}.parts.json"] = (json.dumps({"size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                                                    "parts": names}, indent=1) + "\n").encode()
    return out


def _bundle_names(rels: Iterable[str]) -> set:
    """{(sha, "whole"|"parts")} from bundle file names (a part file itself names nothing)."""
    out = set()
    for rel in rels:
        name = rel.rsplit("/", 1)[-1]
        if name.endswith(".bundle"):
            out.add((name[:-len(".bundle")], "whole"))
        elif name.endswith(".parts.json"):
            out.add((name[:-len(".parts.json")], "parts"))
    return out


def read_bundle(view: "View", sha: str) -> Optional[bytes]:
    """A bundle's bytes, whole or joined from its parts (checked against the manifest's size and sha256)."""
    whole = view.git_read(f"bundles/{sha}.bundle")
    if whole is not None:
        return whole
    raw = view.git_read(f"bundles/{sha}.parts.json")
    if raw is None:
        return None
    man = json.loads(raw)
    chunks = []
    for name in man["parts"]:
        part = view.git_read(f"bundles/{name}")
        if part is None:
            raise RemoteError(f"bundle {sha}: part {name} is missing")
        chunks.append(part)
    data = b"".join(chunks)
    if len(data) != man["size"] or hashlib.sha256(data).hexdigest() != man["sha256"]:
        raise RemoteError(f"bundle {sha}: its parts do not join to the bytes the manifest names")
    return data


def _peel(git_dir: str, sha: str) -> str:
    return _git(git_dir, "rev-parse", f"{sha}^{{commit}}").decode().strip()


# ---- live wiring (ops/git-remote-mnem) ----------------------------------------------------------------------

def lock_cache(cache: str) -> IO:
    """Hold the cache for this helper's whole session (an IDE's background fetch must not wipe a push's
    worktree mid-flight). The lock is released when the returned file closes, i.e. when the process ends."""
    os.makedirs(cache, exist_ok=True)
    fh = open(os.path.join(cache, ".lock"), "a")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return fh


DEFAULT_CACHE_ROOT = "~/.cache/mnem-git"       # what the helper used before the location was configurable


_SIZE = re.compile(r"(\d+(?:\.\d+)?)([kmgt]?)b?")


def parse_size(text: str) -> int:
    """`500M`, `2G`, `1.5g`, `4096` (bytes), `3MB` -> bytes. K/M/G/T are powers of 1024. Exactly digits with an
    optional decimal point, an optional K/M/G/T and an optional B: no spaces inside, no exponents, no
    underscores, no `inf`/`nan`. Raises RemoteError on anything else, and on zero: a cap that cannot hold a
    book is a typo, not a setting. (A cap smaller than the book empties the store and refetches the whole
    book on every operation.)"""
    m = _SIZE.fullmatch((text or "").strip().lower())
    if not m:
        raise RemoteError(f"cache size {text!r}: use bytes or a number with K, M, G or T (e.g. 500M)")
    try:
        n = int(float(m.group(1)) * {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}[m.group(2)])
    except (ValueError, OverflowError):
        raise RemoteError(f"cache size {text!r} is out of range") from None
    if n <= 0:
        raise RemoteError(f"cache size {text!r} must be more than zero")
    return n


def cache_settings(cfg: Callable[[str], str], env: Optional[dict] = None) -> tuple[str, Optional[int]]:
    """(cache root, size cap in bytes or None) for a remote. `cfg(key)` reads `remote.<r>.<key>` ("" when
    unset). The remote's own setting wins over the environment, which wins over the default:

        remote.<r>.mnemcache      /   MNEM_GIT_CACHE        the root folder (default ~/.cache/mnem-git)
        remote.<r>.mnemcachemax   /   MNEM_GIT_CACHE_MAX    a cap on each codebook's `store/` (default: none)

    The root must be an absolute path (`~` is expanded): a relative one would mean a different folder in every
    directory git happens to run from. Agent environments point it inside their own folder so deleting the
    environment deletes the cache."""
    env = os.environ if env is None else env
    raw = cfg("mnemcache") or env.get("MNEM_GIT_CACHE") or DEFAULT_CACHE_ROOT
    root = os.path.expanduser(raw)
    if not os.path.isabs(root):
        raise RemoteError(f"the cache location {raw!r} must be an absolute path (remote.<r>.mnemcache / "
                          f"MNEM_GIT_CACHE)")
    cap_raw = cfg("mnemcachemax") or env.get("MNEM_GIT_CACHE_MAX") or ""
    return root, (parse_size(cap_raw) if cap_raw else None)


def cache_dir(root: str, deployment: str, channel: int) -> str:
    return os.path.join(root, deployment, f"ch{channel}")


def dir_size(path: str) -> int:
    """Bytes of the regular files under `path` (links are not followed)."""
    total = 0
    for base, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(base, f)).st_size
            except OSError:
                pass
    return total


CACHE_MARKER = ".mnem-git-cache"


def claim_cache(cache: str, root: str, *, adopt_root: Optional[str] = None) -> None:
    """Make `cache` (<root>/<deployment>/ch<N>) safe for the helper to empty, or refuse.

    `fresh_worktree_dir` deletes everything in the cache folder but `store/`, so the folder must be ours:
      * no part of the path below `root` may be a symlink (a link would aim the wipe at a folder elsewhere);
      * a folder that has our marker is ours; an empty or missing one is claimed (marker written);
      * a non-empty folder with no marker is refused, EXCEPT under `adopt_root` (the old default root, where
        every folder was the helper's before the marker existed), which is adopted once.
    Raises RemoteError before anything is deleted."""
    root_abs, cache_abs = os.path.abspath(root), os.path.abspath(cache)
    if os.path.commonpath([root_abs, cache_abs]) != root_abs:
        raise RemoteError(f"cache {cache} is not under its root {root}")
    cur = root_abs
    for part in os.path.relpath(cache_abs, root_abs).split(os.sep):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise RemoteError(f"{cur} is a symbolic link; the cache must be a real folder (refusing to use or "
                              f"empty it)")
    marker = os.path.join(cache_abs, CACHE_MARKER)
    if os.path.isdir(cache_abs) and not os.path.exists(marker) and os.listdir(cache_abs):
        old = adopt_root is not None and os.path.realpath(root_abs) == os.path.realpath(os.path.expanduser(adopt_root))
        if not old:
            raise RemoteError(f"{cache_abs} is not empty and was not made by git-remote-mnem (no {CACHE_MARKER}); "
                              f"refusing to empty it. Point remote.<r>.mnemcache / MNEM_GIT_CACHE at a folder "
                              f"the helper owns")
    os.makedirs(cache_abs, exist_ok=True)
    if not os.path.exists(marker):
        with open(marker, "w") as f:
            f.write("made by git-remote-mnem; everything here but store/ is rebuilt on every operation\n")


def fresh_worktree_dir(cache: str, *, max_store_bytes: Optional[int] = None,
                       log: Optional[Callable[[str], None]] = None) -> str:
    """Empty `cache` of everything but its content-addressed `store/`, so a re-clone is a fresh view of
    origin that re-uses every blob already fetched.

    With `max_store_bytes`, a `store/` already larger than the cap is dropped first (the next clone refills it
    from origin: the store is content-addressed and rebuildable). This is the coarse first cut of the cap;
    evicting only the least-recently-used objects is WK10."""
    if not os.path.isfile(os.path.join(cache, CACHE_MARKER)) or os.path.islink(cache):
        raise RemoteError(f"{cache} was not claimed by git-remote-mnem (no {CACHE_MARKER}); refusing to empty it")
    store = os.path.join(cache, "store")
    if os.path.islink(store):
        raise RemoteError(f"{store} is a symbolic link; refusing to use the cache")
    if max_store_bytes is not None and os.path.isdir(store):
        size = dir_size(store)
        if size > max_store_bytes:
            shutil.rmtree(store)
            if log:
                log(f"cache store was {size} bytes, over the {max_store_bytes} cap: cleared (it refills from origin)")
    for name in os.listdir(cache):
        if name in ("store", ".lock", CACHE_MARKER):
            continue
        p = os.path.join(cache, name)
        shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
    return cache


# ---- remote addresses: the channel form and the name form (kilai build plan K3) ----
#
#   mnem::<deployment>/ch<N>                           the CHANNEL form: permanent, the channel is in the URL
#   mnem::<deployment>/<namespace path>/<repo>         the NAME form, e.g. mnem::mummai/kilai/mnemproject/mnem-core
#
# A name segment is never all digits, and a lone `ch<N>` after the deployment is always the channel form, so a
# reader always knows which form it holds. The name form is resolved ONCE, when a checkout is wired
# (`ops/codebook-remote.py wire`), and the result is kept in the checkout's git config as
# `remote.<r>.mnemchannel` + `remote.<r>.mnembook`; the URL keeps the name people read.

WIRE_HINT = "ops/codebook-remote.py wire <checkout> --name <remote> --remote <url>"


@dataclass(frozen=True)
class RemoteAddress:
    deployment: str
    channel: Optional[int] = None              # the channel form
    names: tuple = ()                          # the name form: namespace segments, then the repo

    @property
    def is_name_form(self) -> bool:
        return self.channel is None

    @property
    def namespace_path(self) -> str:
        return "/" + "/".join(self.names[:-1])

    @property
    def repo(self) -> str:
        return self.names[-1]


def _is_channel_segment(seg: str) -> bool:
    return seg.startswith("ch") and seg[2:].isdigit() and len(seg) > 2


def parse_address(address: str) -> RemoteAddress:
    """`<deployment>/ch<N>` or `<deployment>/<namespace path>/<repo>` (a `mnem::` / `mnem://` prefix is
    dropped). Raises RemoteError on anything else; never guesses."""
    for prefix in ("mnem::", "mnem://"):
        if address.startswith(prefix):
            address = address[len(prefix):]
    deployment, _, rest = address.partition("/")
    if not deployment or not rest:
        raise RemoteError(f"mnem remote {address!r}: expected <deployment>/ch<N> (e.g. mnembyte/ch32) or "
                          f"<deployment>/<namespace path>/<repo> (e.g. mummai/kilai/mnemproject/mnem-core)")
    segs = rest.rstrip("/").split("/")
    if len(segs) == 1 and _is_channel_segment(segs[0]):
        return RemoteAddress(deployment, channel=int(segs[0][2:]))
    if any(not s for s in segs):
        raise RemoteError(f"mnem remote {address!r}: an empty path segment")
    digits = [s for s in segs if s.isdigit()]
    if digits:
        raise RemoteError(f"mnem remote {address!r}: a name is never all digits ({digits[0]!r}); the channel "
                          f"form is <deployment>/ch<N>")
    if len(segs) < 2:
        raise RemoteError(f"mnem remote {address!r}: the name form is <deployment>/<namespace path>/<repo> "
                          f"(a repo sits in a namespace); the channel form is <deployment>/ch<N>")
    return RemoteAddress(deployment, names=tuple(segs))


def channel_for(address: str, mnemchannel: str = "", resolved: str = "") -> tuple[str, int]:
    """(deployment, channel) for the helper. The channel form carries its channel; the name form uses the
    `remote.<r>.mnemchannel` that wiring resolved, and ONLY while the remote's URL is still the one wiring
    resolved it from (`remote.<r>.mnemresolved`). A `git remote set-url` to another name would otherwise push
    one repo's history into another's codebook, an anchored write that cannot be taken back."""
    a = parse_address(address)
    if not a.is_name_form:
        return a.deployment, a.channel
    if not (mnemchannel or "").strip().isdigit():
        raise RemoteError(f"mnem remote {address!r} is the name form and this checkout holds no resolved "
                          f"channel for it (remote.<r>.mnemchannel); resolve it once with {WIRE_HINT}")
    try:
        was = parse_address(resolved) if resolved else None
    except RemoteError:
        was = None
    if was is None or (was.deployment, was.names) != (a.deployment, a.names):
        raise RemoteError(f"mnem remote {address!r}: ch{mnemchannel.strip()} was resolved from "
                          f"{resolved or 'an unrecorded URL'!r} (remote.<r>.mnemresolved), not from this URL; "
                          f"re-resolve it with {WIRE_HINT}")
    return a.deployment, int(mnemchannel.strip())


class NameUnresolved(RemoteError):
    """The name form could not be resolved from what this operator holds; nothing was guessed."""


def _active(rec: dict) -> bool:
    return rec.get("lifecycle") in (None, "", "active") and rec.get("kind") != "moved"


def _named(kids: list, name: str, role: str, what: str) -> dict:
    """The ONE child called `name`, which must be an active `role`. Uniqueness is judged over EVERY child of
    that name, whatever its role or lifecycle (archived and `moved` entries included): two books sharing a name
    in one namespace is ambiguous, and picking the one of the wanted role would be a guess."""
    rec = _one([r for r in kids if r.get("name") == name], what)
    if rec.get("role") != role:
        raise NameUnresolved(f"{what}: ch{rec.get('channel_id')} is a {rec.get('role')!r}, not a {role!r}")
    if not _active(rec):
        raise NameUnresolved(f"{what}: ch{rec.get('channel_id')} is "
                             f"{rec.get('lifecycle') or rec.get('kind')}, not active")
    return rec


def _one(found: list, what: str) -> dict:
    if not found:
        raise NameUnresolved(f"{what}: no such name")
    if len(found) > 1:
        chans = ", ".join(f"ch{r.get('channel_id')}" for r in found)
        raise NameUnresolved(f"{what}: the name is not unique ({chans})")
    return found[0]


def resolve_name(addr: RemoteAddress, *, client: Any, namespaces: dict,
                 children_of: Callable[[int, str], Optional[list]],
                 genesis: Optional[str] = None) -> tuple[int, str]:
    """Resolve a name-form address to (channel, book uuid) through the namespace tree, or raise
    NameUnresolved. Never guesses:

    - each namespace segment is matched by name in its parent namespace book's `/children` (exactly one child
      of that name, of any role, and it must be an active `namespace`); a top-level one, which has no parent book, comes from `namespaces` (path -> (channel,
      book uuid), the trees this operator applied, `ops/namespace-trees/<chain>.applied.jsonl`), which also
      stands in when a parent book cannot be read;
    - the repo is matched by name in the last namespace book's `/children` (exactly one child of that name,
      of any role, and it must be an active `repo`), and nothing stands in for that book;
    - the CHAIN has the last word: every namespace must be marked one, and the repo channel's ancestors
      (`namespace_ancestors`, nearest first, by its parent pointers) must be exactly the path walked;
    - with the genesis readable, the book uuid must be `book_uuid(genesis, channel)`."""
    path, parent, parent_book, walked = "", None, None, []
    for seg in addr.names[:-1]:
        path = f"{path}/{seg}"
        ch = book = None
        kids = children_of(parent, parent_book) if parent is not None else None
        if kids is not None and any(r.get("name") == seg for r in kids):
            rec = _named(kids, seg, "namespace", f"namespace {path}")
            ch, book = int(rec["channel_id"]), rec.get("book_uuid")
        if ch is None and path in namespaces:
            ch, book = namespaces[path]
        if ch is None:
            raise NameUnresolved(f"namespace {path}: not found in "
                                 f"{'its parent namespace book' if parent is not None else 'the applied trees'}")
        if not client.is_namespace(ch):
            raise NameUnresolved(f"namespace {path} (ch{ch}) is not marked a namespace on chain")
        if client.channel_parent(ch) != parent:
            raise NameUnresolved(f"namespace {path} (ch{ch}) sits under "
                                 f"{client.channel_parent(ch)} on chain, not {parent}")
        if not book:
            raise NameUnresolved(f"namespace {path} (ch{ch}): its book uuid is not known here")
        parent, parent_book = ch, book
        walked.append(ch)
    where = f"{path}/{addr.repo}"
    kids = children_of(parent, parent_book)
    if kids is None:
        raise NameUnresolved(f"{where}: the namespace book of {path} (ch{parent}) cannot be read here")
    rec = _named(kids, addr.repo, "repo", f"repo {where}")
    ch, book = int(rec["channel_id"]), str(rec.get("book_uuid") or "")
    if not book:
        raise NameUnresolved(f"repo {where} (ch{ch}): its children record names no book uuid")
    if client.is_namespace(ch):
        raise NameUnresolved(f"repo {where} (ch{ch}) is a namespace on chain, not a book")
    ancestors = list(client.namespace_ancestors(ch))
    if ancestors != list(reversed(walked)):
        raise NameUnresolved(f"repo {where} (ch{ch}): its ancestors on chain are {ancestors}, "
                             f"not the path walked {list(reversed(walked))}")
    check_book(genesis, ch, book, where=where)
    return ch, book


def check_book(genesis: Optional[str], channel: int, book: str, *, where: str) -> bool:
    """True when the genesis is known and `book` is the book on `channel`; False when it cannot be checked.
    Raises NameUnresolved when they disagree."""
    if not genesis:
        return False
    from .book_id import book_uuid  # noqa: PLC0415
    want = book_uuid(genesis, int(channel))
    if want != book:
        raise NameUnresolved(f"{where}: book {book} is not the book on ch{channel} ({want})")
    return True
