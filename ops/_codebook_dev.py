"""Work on a KILAI code book in a local git folder, then send the whole build as ONE kilai commit and ONE push.

    ops/codebook-dev.py start  --deployment D [--identity I] --book <uuid> --channel N --to <dir>
    ops/codebook-dev.py finish --to <dir> --plan <path> --build <path> -m "<message>"
    ops/codebook-dev.py push   --to <dir> --digest <digest>

start   Clones the book into `<dir>.kilai`, checks `main` out to `<dir>` and makes it a git repository with one base
        commit. Work there with plain git: branches, worktrees, merges into the local `main`. No chain write.
finish  Stages exactly what git says changed between the base commit and `main` into the clone, makes the kilai
        commit there, and prints the batch and its digest. Signs nothing. Run it again whenever `main` changes.
push    Sends that batch, only if `--digest` is the batch as it is now and the book has not moved since `start`. It
        never merges and never overwrites. Then it reads the commit, its links and every file back from the book.

THE CONTENT ADDRESSES in the message (`Plan: <path> <address>`, `Build: <path> <address>`) and in the commit's links
are the address of the STAGED LEAF: the object filed in the book at `/worktrees/main/<path>`, which is the file sealed
with the book's key (blake3 of the sealed bytes). They are NOT a hash of the file's text. `b3sum plan.md` gives
another value, and sealing the same text again gives another address. To check one, look the path up in the commit's
tree and compare, then open the leaf with the book's key. `push` does both when it reads back.

`build.json` must say `"plan": "<the --plan path>"` and `"base_commit": "<the base commit start printed>"`.

WHICH BOOKS. Only a kilai code book (`/repo/meta/repo.yobj`). A code book kept through the git remote (`/git/refs`) is
refused: a kilai push to its `main` would leave a tree that matches no git commit. Use `git push` for it.

WHAT KILAI CANNOT CARRY is refused by name, never dropped: symlinks, submodules, the executable bit and a backslash in
a file name. A kilai leaf is a path and its bytes. New files that a `.gitignore` leaves out are not sent; finish lists
them. On an archive kept in Google Cloud Storage a push uploads the clone's whole store, sealed leftovers of earlier
finishes included. So if a secret was ever in a finished batch, start again in a new folder.

KEYS. The seat is bound by `ops/kilai-as-operator.py`: the seed goes from the vault to memory to this program's
environment, never to a command line, a file or a message. As soon as the signer exists it is dropped from what this
program hands on, and git is always run without any `MNEM_*` variable and without hooks. It is NOT gone from the
machine: the environment a process was STARTED with stays readable to the same user (`ps eww`) until it ends, for this
program and for kilai-as-operator, as with every tool bound that way. That script also refuses an uncommitted toolchain.

EXIT CODES
  0  done. For push: it landed, was read back, and matches.
  1  an unexpected error, with its traceback, or killed from outside with nothing sent. After a push, run the same
     push again: it reads the chain first.
  2  REFUSED: this run sent nothing. The reason is printed. (Also a wrong command line, or a seat the vault cannot
     bind.)
  3  REFUSED by ops/kilai-as-operator.py: the archivist checkout this runs from has uncommitted changes.
  4  OUTCOME UNKNOWN, DO NOT RETRY: the push, or an earlier one of this folder, may or may not have landed. Read the
     chain first. The same push command then settles it: it completes and reads back a push that landed, and sends
     nothing without `--after-unknown`. From finish: the same question is still open.
  5  LANDED, READ-BACK FAILED: the commit is on the chain, but it could not be read back or did not match. The same
     push command reads it back again and does not push twice. Also: an EARLIER batch of this folder landed, so the
     newer one was not sent. From finish: a push landed and must be completed first; the command is printed.
  130  STOPPED BY Ctrl-C, and this run sent nothing. Stopped after the push went out it is 4, after it landed 5.
     Pressed in the first moment, while Python itself is still starting, it is Python's to answer: it ends with 1 or
     dies of the signal, and nothing was sent. Rarely it only prints a traceback and carries on: press again.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import inspect
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

#: The file a person starts. It takes over Ctrl-C and then loads this one, so it is also what kilai-as-operator starts.
PROGRAM = os.path.join(_HERE, "codebook-dev.py")

BRANCH = "main"
WORKTREE = f"/worktrees/{BRANCH}/"
STATE = "codebook-dev.json"              # inside the git directory, so git can never track or clean it
UNKNOWN, LANDED_UNCHECKED, INTERRUPTED = 4, 5, 130
#: The chain calls of a push that cannot land it. Any other call might.
HARMLESS_CALLS = {"arikuri_added", "channel_custodian_metadata_commit_thread_lock_requested",
                  "channel_custodian_metadata_commit_thread_lock_release_requested"}
#: A hook (or a file watcher) is another program of the person's, run with this one as its parent.
GIT = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
LINK_PREDICATES = (("intent:achieves", "plan"), ("rel:references", "build"))


class Refused(Exception):
    """A stop with a reason a person can act on. Unless `code` says otherwise, nothing was signed."""

    def __init__(self, why: str, code: int = 2):
        super().__init__(why)
        self.code = code


class Pressed:
    """Whether Ctrl-C was pressed, kept apart from the exception it raises. The exception alone can be lost: Python
    drops one that is raised inside some callbacks (an import's, for example), and this process does not hear a press at
    all until its handler is in place. The command the person started hears it from the first moment and leaves
    `note`."""

    def __init__(self):
        self.seen, self.note = False, None

    def heard(self, *_signal) -> None:
        self.seen = True
        raise KeyboardInterrupt

    def check(self) -> None:
        if self.seen or (self.note and os.path.exists(self.note)):
            raise KeyboardInterrupt

    def quiet(self, otherwise):
        """A `sys.unraisablehook`: says nothing of a press that Python dropped, for `check` still answers it. Python
        would print a traceback above that answer. All else goes to `otherwise`."""
        def hook(dropped):
            if not (self.seen and issubclass(dropped.exc_type, KeyboardInterrupt)):
                otherwise(dropped)
        return hook


PRESSED = Pressed()


# ---- git (always without the operator's environment) -------------------------------------------------------------


def _git_env() -> dict:
    """No `MNEM_*` (a hook or filter in the repository must not see the seed or the relay token) and no `GIT_*` (an
    inherited GIT_DIR would point these commands at another repository)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MNEM_", "GIT_"))}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    return env


def git(d: str, *args: str, data: bytes = None, check: bool = True) -> bytes:
    p = subprocess.run([*GIT, "-C", d, *args], input=data, capture_output=True, env=_git_env())
    if check and p.returncode:
        raise Refused(f"git {args[0]} failed in {d}: {p.stderr.decode('utf-8', 'replace').strip()}")
    return p.stdout


def _line(out: bytes) -> str:
    return out.decode("utf-8", "replace").strip()


def _name(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused(f"the file name {raw!r} is not UTF-8, so a book cannot hold it") from None


def git_tree(d: str, commit: str) -> dict:
    """`{path: (mode, blob id)}` for every entry of a commit."""
    out = {}
    for row in git(d, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if row:
            meta, path = row.split(b"\t", 1)
            mode, _kind, oid = meta.decode().split()
            out[_name(path)] = (mode, oid)
    return out


def git_changes(d: str, base: str, head: str) -> dict:
    """`{path: (change, blob id or None)}` between two commits; a rename is a removal plus an addition. Refuses, by
    name, everything a kilai leaf cannot hold."""
    fields = git(d, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", base, head).split(b"\0")
    out, bad = {}, []
    for meta, raw in zip(fields[0::2], fields[1::2]):
        old, new, _old_oid, oid, status = meta.decode().lstrip(":").split()
        path = _name(raw)
        if status == "D":
            out[path] = ("removed", None)
            continue
        if "\\" in path:
            bad.append(f"  {show(path)}: a backslash in the name")
        if new != "100644":
            what = {"120000": "a symlink", "160000": "a submodule",
                    "100755": "executable (a mode change)"}.get(new, f"mode {new}")
            bad.append(f"  {show(path)}: {what}")
        out[path] = ("added" if old == "000000" else "modified", oid)
    if bad:
        raise Refused("kilai carries a path and its bytes, nothing else, so these cannot be sent:\n" + "\n".join(bad)
                      + "\nTurn them into ordinary files (`git update-index --chmod=-x <path>` clears the executable "
                        "bit), rename them or take them out, commit, and run finish again.")
    return out


def ignored_files(d: str) -> list:
    """What git leaves out of `main` because an ignore rule names it: it would otherwise be missing in silence."""
    out = git(d, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")
    return [r.decode("utf-8", "replace") for r in out.split(b"\0") if r]


def read_blobs(d: str, oids: list) -> list:
    """The bytes of many blobs, through one git process."""
    raw = git(d, "cat-file", "--batch", data="".join(f"{o}\n" for o in oids).encode())
    out, at = [], 0
    for oid in oids:
        end = raw.index(b"\n", at)
        head = raw[at:end].decode().split()
        if len(head) != 3 or head[1] != "blob":
            raise Refused(f"git cannot read blob {oid}: {' '.join(head)}")
        size = int(head[2])
        out.append(raw[end + 1:end + 1 + size])
        at = end + 1 + size + 1
    return out


def _blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def renamed_on_disk(d: str) -> list:
    """`(name in git, name on disk)` where a tracked path is spelled differently in its folder. On a disk that treats
    `util.py` and `Util.py` as one file (macOS, Windows) git does not see such a rename: `git add -A` keeps the old
    name, `git status` is clean, and the new name would be left out in silence."""
    seen, out = {}, []

    def names(folder: str) -> set:
        if folder not in seen:
            try:
                seen[folder] = set(os.listdir(os.path.join(d, folder)))
            except OSError:
                seen[folder] = set()
        return seen[folder]

    for raw in git(d, "ls-files", "-z").split(b"\0"):
        path = _name(raw)
        if not path or not os.path.lexists(os.path.join(d, path)):      # really gone: git's own status says so
            continue
        on_disk = ""
        for part in path.split("/"):
            here = names(on_disk)
            if part not in here:
                part = next((n for n in sorted(here) if _fold(n) == _fold(part)), part)
            on_disk = f"{on_disk}/{part}" if on_disk else part
        if on_disk != path:
            out.append((path, on_disk))
    return out


def _fold(name: str) -> str:
    return unicodedata.normalize("NFD", name).casefold()


def _rename_advice(d: str, off: list) -> str:
    q = shlex.quote
    return ("\n".join(f"  git has {show(old)}, the disk has {show(new)}" for old, new in off[:20])
            + "\nTell git about each (or rename the file back), then commit:\n"
            + "\n".join(f"  git -C {q(d)} rm -q --cached {q(old)} && git -C {q(d)} add -f {q(new)}"
                        for old, new in off[:20]))


def clean_main(d: str) -> str:
    """The commit of a clean, checked-out local `main`, or a refusal."""
    on = _line(git(d, "symbolic-ref", "--short", "-q", "HEAD", check=False))
    if on != BRANCH:
        raise Refused(f"{d} is on {on or 'a detached commit'}, not {BRANCH}. Merge the work into the local {BRANCH} "
                      f"and check it out.")
    dirty = [_name(r) for r in git(d, "status", "--porcelain", "-z", "--untracked-files=all").split(b"\0") if r]
    if dirty:
        raise Refused(f"the local {BRANCH} has {len(dirty)} uncommitted change(s). Commit or remove them:\n"
                      + "\n".join(f"  {show(r)}" for r in dirty[:20]))
    off = renamed_on_disk(d)
    if off:
        raise Refused(f"{len(off)} file(s) have another name on disk than in git, which git does not notice on this "
                      f"disk, so the new name would not be sent:\n{_rename_advice(d, off)}")
    return _line(git(d, "rev-parse", "HEAD"))


def other_worktrees(d: str) -> list:
    """The repository's other checked-out folders: a branch merged from one may have lost a rename there."""
    rows = git(d, "worktree", "list", "--porcelain", "-z").split(b"\0")
    found = [_name(r[len(b"worktree "):]) for r in rows if r.startswith(b"worktree ")]
    return [w for w in found if os.path.isdir(w) and os.path.realpath(w) != os.path.realpath(d)]


# ---- the folder's own record ---------------------------------------------------------------------------------------


def _state_path(d: str) -> str:
    p = subprocess.run([*GIT, "-C", d, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                       capture_output=True, env=_git_env()) if os.path.isdir(d) else None
    path = os.path.join(_line(p.stdout), STATE) if p and p.returncode == 0 else ""
    if not path or not os.path.isfile(path):
        raise Refused(f"{d} was not made by `codebook-dev.py start`.")
    return path


def load_state(d: str) -> dict:
    with open(_state_path(d), encoding="utf-8") as f:
        state = json.load(f)
    if not os.path.isdir(state["clone"]):
        raise Refused(f"the kilai clone {state['clone']} is gone. Start again in a new folder and bring the work over:"
                      f"\n{bring_in(d, state)}")
    return state


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())                            # on disk before anything is signed, power cut included
    os.replace(tmp, path)
    folder = os.open(os.path.dirname(path), os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


@contextlib.contextmanager
def _locked(clone: str):
    with open(os.path.join(clone, "codebook-dev.lock"), "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(f"another finish or push is running on {clone}.") from None
        yield


# ---- words -----------------------------------------------------------------------------------------------------------


def show(text: str) -> str:
    """A path as printed: quoted when it holds a control character, so a file name cannot fake a line of the batch."""
    return text if text.isprintable() else json.dumps(text)


def bring_in(d: str, state: dict) -> str:
    q = shlex.quote
    seat = "".join(f" {flag} {q(state[key])}" for flag, key in (("--identity", "identity"), ("--vault", "vault"))
                   if state[key]) + (" --no-relay" if state["no_relay"] else "")
    # what landed is in the book already, so only the work after it is carried over
    since = state["pushed"]["batch"]["git_head"] if state.get("pushed") else state["git_base"]
    return (f"  1. ops/codebook-dev.py start --deployment {q(state['deployment'])}{seat} --book {q(state['book'])} "
            f"--channel {state['channel']} --to <new dir>\n"
            f"  2. git -C <new dir> fetch {q(d)} {BRANCH}\n"
            f"  3. git -C {q(d)} diff --binary --no-ext-diff --src-prefix=a/ --dst-prefix=b/ {since} {BRANCH} | "
            f"git -C <new dir> apply --3way --index --whitespace=nowarn\n"
            f"  4. resolve what conflicts, set base_commit in the build record to the new base, commit, test again, "
            f"and run finish there")


def _moved(d: str, state: dict, now) -> Refused:
    if state.get("pushed"):
        done = state["pushed"]["batch"]["commit"]
        return Refused(f"this folder's build was already pushed (commit {done}), so its base is no longer the book's "
                       f"latest. For more work, start again in a new folder. To carry over what was committed here "
                       f"since:\n{bring_in(d, state)}")
    open_ones = ", ".join(t["batch"]["commit"] for t in state.get("started") or [])
    none = (f"This folder's push (commit {open_ones}) is not in it, so it did not land, and it no longer can."
            if open_ones else "Nothing was pushed")
    return Refused(f"the book moved since `start`: its root was {state['base_root']} and is now {now}. {none}"
                   f"{' Nothing' if open_ones else ' and nothing'} is merged for you. Bring the changes in and test "
                   f"again:\n{bring_in(d, state)}")


# ---- kilai -----------------------------------------------------------------------------------------------------------


def _kilai():
    import kilai                                        # ops/kilai.py: the CLI's own functions, and its wiring
    return kilai


def _origin_root(stack, channel: int):
    return stack.mnembook.channel_custodian_metadata(channel) or None


def _has(store, root: str, path: str) -> bool:
    from content.navigate import NotInTree, resolve
    try:
        resolve(store, root, path)
        return True
    except NotInTree:
        return False


def _route_missing(e: Exception) -> bool:
    """A relay older than the read that was asked for: it answers 404, or its client has no such read at all."""
    return getattr(e.__cause__, "code", None) in (404, 405, 501) or "holds no node connection" in str(e)


def check_book_kind(stack, book: str, channel: int) -> str:
    """The book's live root, when it is a kilai code book and is on this channel; a refusal that names the right tool
    otherwise. Reads a few folders, before anything is cloned."""
    try:
        bound = stack.mnembook.channel_for_book(book)
    except Exception as e:  # noqa: BLE001 — only a relay without this read is let through; the rest goes on up
        if not _route_missing(e):
            raise
        bound = None
        print(f"WARNING: this archive's relay cannot say which channel a book is on, so it was not checked that book "
              f"{book} is on channel {channel}. Make sure of it before you push.", file=sys.stderr)
    if bound is not None and int(bound) != channel:
        raise Refused(f"book {book} is on channel {bound}, not {channel}.")
    root = _origin_root(stack, channel)
    if not root:
        raise Refused(f"channel {channel} has nothing anchored yet, so there is no code to work on. File the first "
                      f"tree with ops/kilai.py (clone, import-dir, commit, push).")
    store = stack.book_store(book)
    if _has(store, root, "/git/refs"):
        raise Refused(f"book {book} is kept through the git remote (it has /git/refs). A kilai push to its {BRANCH} "
                      f"would break it. Use plain git: ops/codebook-remote.py wires a checkout, `git clone mnem::…` and "
                      f"`git push` do the rest, and ops/codebook-pr.py reviews and lands.")
    if not _has(store, root, "/repo/meta/repo.yobj"):
        raise Refused(f"book {book} is not a code book (no /repo/meta/repo.yobj). For a data book use the "
                      f"mnem-archivist-file skill; to make it a code book, use ops/kilai.py (clone, import-dir, commit, "
                      f"push) first.")
    return root


def _open(state: dict):
    kl, signer = _kilai()._open(state["clone"])
    os.environ.pop("MNEM_OPERATOR_MNEMONIC", None)      # the signer holds it now; nothing below needs it
    genesis = kl.origin_stack.mnembook.genesis_hash()   # asked again: channel N of another chain is another book
    if genesis != state["genesis"]:
        raise Refused(f"this is another chain: the folder was started on genesis {state['genesis']}, and "
                      f"{state['deployment']} now answers with {genesis}. Check the vault's and the environment's "
                      f"addresses.")
    return kl, signer


def _store(kl):
    return kl.local_stack.book_store(kl.origin.book_uuid)


def differences(kl, refish: str, d: str, commit: str) -> list:
    """Every way a book ref's files differ from a git commit's: the ref is checked out (the read a deploy makes) into
    a temporary folder beside the clone's own files, and compared byte for byte by git blob id."""
    want = git_tree(d, commit)
    tmp = tempfile.mkdtemp(prefix="check-", dir=kl.check_dir)
    try:
        root = kl.checkout(refish, os.path.join(tmp, "tree")).dest
        got = {}
        for folder, _dirs, files in os.walk(root):
            for name in files:
                full = os.path.join(folder, name)
                with open(full, "rb") as f:
                    got[os.path.relpath(full, root).replace(os.sep, "/")] = _blob_id(f.read())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return ([f"only in git: {show(p)}" for p in sorted(set(want) - set(got))]
            + [f"only in the book: {show(p)}" for p in sorted(set(got) - set(want))]
            + [f"different bytes: {show(p)}" for p in sorted(set(want) & set(got)) if want[p][1] != got[p]])


# ---- start -----------------------------------------------------------------------------------------------------------


def _safe_leaves(kl) -> list:
    """The branch's paths, refusing any that git would read as its own directory (a book is data: a leaf at
    `.git/config` or `.git/hooks/…` would become this repository's configuration)."""
    from content.navigate import walk_leaves
    paths = sorted(p.lstrip("/") for p, _k in walk_leaves(_store(kl), kl.resolve_tree(BRANCH)))
    bad = [p for p in paths if any(part.lower().rstrip(". ") == ".git" for part in p.split("/"))]
    if bad:
        raise Refused("the book holds files inside a .git folder, which would take over the local repository:\n"
                      + "\n".join(f"  {show(p)}" for p in bad[:20]))
    return paths


def _make_repo(d: str, note: str) -> str:
    """A repository over the checked-out files whose one commit holds exactly their bytes and names."""
    git(d, "init", "-q", "-b", BRANCH, "--template=", "--object-format=sha1")
    for key, value in (("core.autocrlf", "false"), ("core.precomposeunicode", "false"), ("core.symlinks", "true")):
        git(d, "config", key, value)
    info = os.path.join(d, ".git", "info")
    os.makedirs(info, exist_ok=True)
    with open(os.path.join(info, "attributes"), "w", encoding="utf-8") as f:
        f.write("# codebook-dev: the book holds exact bytes, so git converts nothing\n"
                "* -text -eol -ident -filter -working-tree-encoding\n")
    git(d, "add", "-A", "-f", ".")                      # -f: a file the book holds is code, whatever .gitignore says
    git(d, "-c", "user.name=codebook-dev", "-c", "user.email=codebook-dev@localhost", "-c", "commit.gpgsign=false",
        "commit", "-q", "--no-verify", "-m", note)
    return _line(git(d, "rev-parse", "HEAD"))


def cmd_start(a) -> int:
    d = os.path.abspath(a.to)
    clone = d + ".kilai"
    for path in (d, clone):
        if os.path.islink(path) or (os.path.exists(path) and (not os.path.isdir(path) or os.listdir(path))):
            raise Refused(f"{path} exists and is not an empty folder.")
    kilai = _kilai()
    from content.kilai import KilaiLocal
    os.makedirs(clone, exist_ok=True)
    work = os.path.join(clone, "checkout")              # built and checked here, and only then moved to `d`
    try:
        origin, local, key, signer = kilai.build_stacks(clone, a.book, a.channel)
        os.environ.pop("MNEM_OPERATOR_MNEMONIC", None)
        check_book_kind(origin, a.book, a.channel)
        kl = KilaiLocal.clone(origin_book_uuid=a.book, origin_channel_id=a.channel, origin_stack=origin,
                              local_stack=local, key=key, signer=signer,
                              project_path=os.path.join(clone, "clone-project.json"))
        kilai.save_worktree(clone, kl)
        head = kl.head(BRANCH)
        if head is None:
            raise Refused(f"the book has no {BRANCH} commit yet. Make the first one with ops/kilai.py (import-dir, "
                          f"commit, push).")
        drift = kl.status(BRANCH)
        if drift:
            raise Refused(f"the book's files and its {BRANCH} commit disagree on {len(drift)} path(s) (a shallow push "
                          f"moves the files and not the commit), so neither is a safe base. Repair it first: "
                          f"mnem-kilai skill, \"THE REF/TREE DIVERGENCE CHECK\".\n"
                          + "\n".join(f"  {c.change:9} {show(c.path)}" for c in drift[:20]))
        paths = _safe_leaves(kl)
        kl.checkout(BRANCH, work)
        base = _make_repo(work, f"Base: code book {a.book} (channel {a.channel}) at {head['commit_kuri']}")
        bad = []
        blobs = git_tree(work, base)
        for path in paths:                              # opened from the clone a second time, against disk and git
            data = kl.read(BRANCH, path)
            try:
                with open(os.path.join(work, path), "rb") as f:
                    same = f.read() == data
            except OSError:
                same = False
            if not same or blobs.get(path, ("", ""))[1] != _blob_id(data):
                bad.append(path)
        bad += sorted(set(blobs) - set(paths))
        if bad:
            raise Refused(f"the checkout does not match the clone on {len(bad)} path(s) (two names this disk treats "
                          f"as one, for example):\n" + "\n".join(f"  {show(p)}" for p in bad[:20]))
        clean_main(work)
        save_state(os.path.join(work, ".git", STATE), {
            "deployment": a.deployment, "identity": a.identity,
            "vault": a.vault and os.path.abspath(os.path.expanduser(a.vault)), "no_relay": a.no_relay,
            "genesis": origin.mnembook.genesis_hash(), "book": a.book, "channel": a.channel, "clone": clone,
            "git_base": base,
            "base_root": kl.origin.known_root, "base_commit": head["commit_kuri"], "clone_root": kl.root_kuri})
    except BaseException:                               # the clone folder is this command's own; `d` is never deleted
        shutil.rmtree(clone, ignore_errors=True)
        raise
    try:
        os.rename(work, d)                              # onto an absent or empty folder only: the system refuses others
    except OSError as e:
        shutil.rmtree(clone, ignore_errors=True)
        raise Refused(f"the checkout could not be moved to {d} ({e.strerror}). Something was put there while the "
                      f"book was being cloned; it was left alone.") from e
    print(f"started: {d}\n"
          f"  book         {a.book} (channel {a.channel}, {a.deployment})\n"
          f"  files        {len(paths)}, all matching the clone\n"
          f"  base commit  {head['commit_kuri']}\n"
          f"  base root    {kl.origin.known_root}\n"
          f"  git base     {base} on {BRANCH}\n"
          f"  kilai clone  {clone} (leave it alone; finish and push use it)\n"
          f"The build record's \"base_commit\" is the base commit above. Nothing was written to the chain.")
    return 0


# ---- finish ----------------------------------------------------------------------------------------------------------


def _record_path(d: str, given: str, what: str) -> str:
    path = os.path.relpath(os.path.join(d, given), d) if os.path.isabs(given) else os.path.normpath(given)
    path = path.replace(os.sep, "/")
    if path in (".", "") or path.startswith("../") or path == "..":
        raise Refused(f"--{what} {given} is not a file inside {d}.")
    return path


def _no_twins(pairs: list) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a key is there twice")
    return out


def check_records(d: str, state: dict, head: str, plan: str, build: str) -> dict:
    """The build record, once it is known to be about this plan and this base."""
    tree = git_tree(d, head)
    if plan == build:
        raise Refused("--plan and --build name the same file.")
    for what, path in (("plan", plan), ("build record", build)):
        if path not in tree:
            raise Refused(f"the {what} {show(path)} is not in the local {BRANCH}. Commit it, then run finish again.")
    try:
        doc = json.loads(read_blobs(d, [tree[build][1]])[0], object_pairs_hook=_no_twins)
        if not isinstance(doc, dict):
            raise ValueError("not a JSON object")
    except ValueError as e:
        raise Refused(f"the build record {show(build)} is not valid JSON: {e}") from None
    if doc.get("plan") != plan:
        raise Refused(f"the build record names another plan: \"plan\" is {doc.get('plan')!r}, and --plan is {plan!r}.")
    if doc.get("base_commit") != state["base_commit"]:
        raise Refused(f"the build record names another base: \"base_commit\" is {doc.get('base_commit')!r}, and this "
                      f"folder started from {state['base_commit']!r}.")
    return doc


def _stage(kl, signer, d: str, state: dict, head: str, a, plan: str, build: str, with_links: bool) -> dict:
    """Put the clone back to where `start` left it, file only git's changes, and commit once. Starting from the same
    point every time is what makes a second finish safe: it replaces the first, never stacks on it."""
    kilai = _kilai()
    changes = git_changes(d, state["git_base"], head)
    if kl.root_kuri != state["clone_root"]:
        kl.book.load(state["clone_root"])
    gone = [p for p, (change, _o) in changes.items() if change == "removed"]
    kept = [(p, oid) for p, (_c, oid) in changes.items() if oid]
    kl.unfile_many(BRANCH, gone)
    if kept:
        kl.file_many(BRANCH, [{"path": p, "data": data}
                              for (p, _o), data in zip(kept, read_blobs(d, [o for _p, o in kept]))])
    address = {what: kl.book.resolve(WORKTREE + path) for what, path in (("plan", plan), ("build", build))}
    message = f"{a.message.strip()}\n\nPlan: {plan} {address['plan']}\nBuild: {build} {address['build']}"
    links = {}
    if with_links:
        from content.kilai_types import commit_link     # comes with `graph`; an older mnem-core has neither
        names = {"plan": plan, "build": build}
        links["graph"] = [commit_link(predicate, address[what], yobj_label=names[what].rsplit("/", 1)[-1])
                          for predicate, what in LINK_PREDICATES]
    commit = kl.commit(BRANCH, message, author=kilai._author(signer), committed_at=kilai._now_iso(), **links)
    kilai.save_worktree(state["clone"], kl)
    return {"git_head": head, "commit": commit, "root": kl.root_kuri, "text": a.message.strip(), "plan": plan,
            "build": build, "plan_address": address["plan"], "build_address": address["build"],
            "signer": signer.ss58_address, "links": with_links}


def make_batch(kl, signer, d: str, state: dict) -> dict:
    """The batch, worked out NOW from the clone and from git (never read back from a saved copy), and refused when the
    two disagree about a single path or byte."""
    from content.treediff import diff_trees
    rec = state["finish"]
    commit, doc = next(iter(kl.log(BRANCH)))
    if commit != rec["commit"] or kl.root_kuri != rec["root"]:
        raise Refused("the kilai clone changed since finish. Run finish again.")
    changes = git_changes(d, state["git_base"], rec["git_head"])
    staged, records = {}, []
    for c in diff_trees(_store(kl), state["base_root"], kl.root_kuri, detect_renames=False):
        if c.path.startswith(WORKTREE):
            staged[c.path[len(WORKTREE):]] = c
        else:
            records.append({"path": c.path, "change": c.change, "address": c.to_kuri})
    if {p: c.change for p, c in staged.items()} != {p: change for p, (change, _o) in changes.items()}:
        raise Refused("what is staged in the kilai clone is not what git says changed. Run finish again.")
    bad = differences(kl, commit, d, rec["git_head"])
    if bad:
        raise Refused(f"the staged commit does not hold the same files as the local {BRANCH}:\n"
                      + "\n".join(f"  {b}" for b in bad[:20]))
    kept = [p for p in sorted(changes) if changes[p][1]]
    data = dict(zip(kept, read_blobs(d, [changes[p][1] for p in kept]))) if kept else {}
    return {"format": "codebook-dev/1", "signer": signer.ss58_address, "deployment": state["deployment"],
            "genesis": kl.origin_stack.mnembook.genesis_hash(), "book": state["book"], "channel": state["channel"],
            "branch": BRANCH, "base_root": state["base_root"], "base_commit": state["base_commit"], "commit": commit,
            "root": kl.root_kuri, "git_head": rec["git_head"],
            "message": doc["message"], "links": doc.get("graph") or [],
            "files": [{"path": p, "change": changes[p][0], "address": staged[p].to_kuri,
                       "size": len(data[p]) if p in data else None,
                       "sha256": hashlib.sha256(data[p]).hexdigest() if p in data else None}
                      for p in sorted(changes)],
            "records": sorted(records, key=lambda r: r["path"])}


def digest_of(batch: dict) -> str:
    return "sha256:" + hashlib.sha256(
        json.dumps(batch, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _printable(line: str) -> str:
    """A line of JSON with every character that could move the cursor or reorder the text written as its escape."""
    return "".join(c if c.isprintable() else json.dumps(c)[1:-1] for c in line)


def print_batch(batch: dict, build: str, record: dict) -> None:
    count = {c: sum(f["change"] == c for f in batch["files"]) for c in ("added", "modified", "removed")}
    print(f"BATCH: one kilai commit, one push\n"
          f"  signs        {batch['signer']}\n"
          f"  archive      {batch['deployment']}\n"
          f"  chain        genesis {batch['genesis']}\n"
          f"  channel      {batch['channel']}\n"
          f"  book         {batch['book']}\n"
          f"  branch       {batch['branch']}\n"
          f"  base commit  {batch['base_commit']}\n"
          f"  base root    {batch['base_root']}\n"
          f"  new commit   {batch['commit']}\n"
          f"  new root     {batch['root']}\n"
          f"  local git    {batch['git_head']}\n"
          f"FILES: {count['added']} added, {count['modified']} modified, {count['removed']} removed")
    for f in batch["files"]:
        size = "" if f["size"] is None else f"  ({f['size']} bytes)"
        print(f"  {f['change']:<9} {show(f['path'])}{size}")
    print("BOOK RECORDS (written by kilai)")
    for r in batch["records"]:
        print(f"  {r['change']:<9} {show(r['path'])}")
    print("MESSAGE")
    for line in batch["message"].split("\n"):
        print(f"  | {line if line.isprintable() else json.dumps(line)}")
    print(f"BUILD RECORD ({show(build)})")              # what was tested, failed, left out: seen before the yes
    for line in json.dumps(record, indent=2, ensure_ascii=False).split("\n"):
        print(f"  | {_printable(line)}")
    print("LINKS")
    for e in batch["links"]:
        print(f"  {e['predicate']:<16} {e['yobj']}  ({show(e['yobj_label'])})")
    if not batch["links"]:
        print("  in the message only: the installed mnem-core cannot store links in a commit")
    print(f"DIGEST {digest_of(batch)}")


def cmd_finish(a) -> int:
    d = os.path.abspath(a.to)
    state = load_state(d)
    if not a.message.strip():
        raise Refused("the message is empty.")
    head = clean_main(d)
    if subprocess.run([*GIT, "-C", d, "merge-base", "--is-ancestor", state["git_base"], head],
                      env=_git_env()).returncode:
        raise Refused(f"the local {BRANCH} no longer descends from the base commit {state['git_base']}, so its changes "
                      f"cannot be worked out. Rebuild {BRANCH} on top of it.")
    plan, build = _record_path(d, a.plan, "plan"), _record_path(d, a.build, "build")
    record = check_records(d, state, head, plan, build)
    git_changes(d, state["git_base"], head)             # what kilai cannot carry is refused before connecting
    with _locked(state["clone"]):
        state = load_state(d)                           # as the last finish or push left it, not as it was before
        kl, signer = _open(state)
        kl.check_dir = state["clone"]
        now = _origin_root(kl.origin_stack, state["channel"])
        with_links = "graph" in inspect.signature(kl.commit).parameters
        wanted = {"git_head": head, "text": a.message.strip(), "plan": plan, "build": build,
                  "signer": signer.ss58_address, "links": with_links}
        rec, started = state.get("finish") or {}, state.get("started") or []
        landed = _landed(kl, state, now)
        if landed and landed in started:
            raise Refused(f"the push that ended without an answer LANDED (commit {landed['batch']['commit']}), but it "
                          f"is not complete. This completes it, reads it back and sends nothing new:\n"
                          f"{_push_command(d, digest_of(landed['batch']))}", LANDED_UNCHECKED)
        same = all(rec.get(k) == v for k, v in wanted.items()) and kl.root_kuri == rec.get("root")
        there = bool(landed) and same and landed["batch"]["commit"] == rec["commit"]    # THIS batch, not an earlier one
        if (landed or now != state["base_root"]) and not there:
            raise _moved(d, state, now)
        if started and not a.after_unknown:
            raise Refused(_open_question(state, now), UNKNOWN)
        if not same:
            state["finish"] = _stage(kl, signer, d, state, head, a, plan, build, with_links)
            save_state(_state_path(d), state)
        batch = make_batch(kl, signer, d, state)
    print_batch(batch, build, record)
    for other in other_worktrees(d):
        off = renamed_on_disk(other)
        if off:
            print(f"WARNING: {len(off)} file(s) in the worktree {show(other)} have another name on disk than in git. "
                  f"If that branch was merged, the rename is NOT in this batch:\n{_rename_advice(other, off)}")
    ignored = ignored_files(d)
    if ignored:
        print(f"NOT SENT: {len(ignored)} path(s) an ignore rule names. `git add -f` one that belongs in the book:")
        print("\n".join(f"  {show(p)}" for p in ignored[:20]) + ("\n  …" if len(ignored) > 20 else ""))
    if there:
        print("This batch is already on the chain.")
    elif started:
        print(f"An earlier push of this folder has no known outcome. Only when the chain shows that it did not land, "
              f"push exactly this:\n{_push_command(d, digest_of(batch))} --after-unknown")
    else:
        print(f"Nothing is signed yet. To push exactly this:\n{_push_command(d, digest_of(batch))}")
    return 0


# ---- push ------------------------------------------------------------------------------------------------------------


def _push_command(d: str, digest: str) -> str:
    return f"  ops/codebook-dev.py push --to {shlex.quote(d)} --digest {digest}"


def _origin_holds(kl, root, commit: str) -> bool:
    """Whether the book, at this root, holds this commit (kilai files every commit at a path of its own), read from the
    book and not from the clone. True also when someone has written on top of it since."""
    from content.kilai_types import commit_path
    return bool(root) and _has(kl.origin_stack.book_store(kl.origin.book_uuid), root, commit_path(commit))


def _landed(kl, state: dict, root):
    """The push of this folder that the book holds, or None. EVERY push that was started is asked about, not the latest
    only: one without an answer may land after a newer batch replaced it. At most one can, for all start from the same
    base root and the chain takes that step once.

    `root` is the caller's one reading of the chain. Reading it again here could give an older answer than the caller
    decides on (a relay may lag behind the chain, and two readings may come from two nodes)."""
    if state.get("pushed"):                             # known to have landed, whatever a slow relay still answers
        return state["pushed"]
    return next((t for t in state.get("started") or [] if _origin_holds(kl, root, t["batch"]["commit"])), None)


def _open_question(state: dict, now) -> str:
    commits = ", ".join(t["batch"]["commit"] for t in state["started"])
    return (f"an earlier push of this folder ended without an answer (commit {commits}), and the chain still shows the "
            f"base root {now}. It may only be slow. Wait and read channel {state['channel']} again. Only when you are "
            f"sure it did not land, use --after-unknown: on push to send the batch that was shown, or on finish first "
            f"if {BRANCH} changed since.")


def _absent(e: Exception) -> bool:
    """A store's own word for "no such object": its exception, or the gateway's bare HTTP status."""
    from content.store import ContentMissing
    return isinstance(e, ContentMissing) or getattr(e, "code", None) in (404, 410)


def commit_objects(kl, channel: int, root: str, *, ship: bool) -> str:
    """Follow the channel's commit thread in the BOOK's store from the chain's head to the commit that anchored `root`;
    "" when every object is there, else what is wrong. With `ship`, an object the book lacks is put there from the
    clone first: a push whose answer was lost has landed on the chain, but stopped before it sent that object."""
    ours, theirs = _store(kl), kl.origin_stack.book_store(kl.origin.book_uuid)
    at, seen = kl.origin_stack.mnembook.channel_commit_head(channel), set()
    while at and at not in seen:
        seen.add(at)
        try:
            data = bytes(theirs.get(at))
        except Exception as e:  # noqa: BLE001 — whatever stopped the read, putting our own copy settles it
            data = _held(ours, at) if ship else None
            if data is None:
                if not _absent(e):
                    raise
                return f"the chain names commit object {at}, and the book's store does not hold it"
            if theirs.put(data) != at:
                return f"the book's store filed commit object {at} under another address"
        doc = json.loads(data)
        if doc["root_kuri"] == root:
            return ""
        at = doc.get("previous_commit_kuri")
    return f"the channel's commit thread does not lead to root {root}"


def _held(store, kuri: str):
    try:
        return bytes(store.get(kuri))
    except Exception as e:  # noqa: BLE001
        if _absent(e):
            return None
        raise


def _settle(kl, signer, state: dict, path: str, landed: dict) -> str:
    """Everything that must follow a push that landed, whichever run learns of it. Safe to repeat. Returns what could
    not be done, or ""."""
    from content.kilai import PushResult
    kilai = _kilai()
    root = landed["batch"]["root"]
    state["pushed"] = landed
    state.pop("started", None)
    save_state(path, state)
    kilai.save_worktree(state["clone"], kl)
    try:
        for _ in range(10):                             # a relay can still answer with the root from before the push
            if _origin_root(kl.origin_stack, state["channel"]) != landed["batch"]["base_root"]:
                break
            time.sleep(3)
        problem = commit_objects(kl, state["channel"], root, ship=True)
        if _origin_root(kl.origin_stack, state["channel"]) == root:       # else a later writer's index stands
            head = kl.origin_stack.mnembook.channel_commit_head(state["channel"])
            kilai._sync_projection(kl, signer, PushResult("fast_forward", origin_root=root,
                                                          commit_kuri=head))         # only ever warns
    except (Exception, KeyboardInterrupt) as e:  # noqa: BLE001 — it landed: this must not read as a failed push
        return f"its commit object could not be checked ({type(e).__name__}: {e})"
    return problem


def read_back(d: str, state: dict, push: dict, signer) -> list:
    """Clone the book AGAIN, into an empty folder, and compare the commit, its links and every file with the local
    `main`. A fresh clone, because the working clone would only confirm what this machine wrote to itself."""
    from content.kilai import KilaiLocal
    from content.navigate import NotInTree, resolve
    batch, rec = push["batch"], push["finish"]
    fresh = tempfile.mkdtemp(prefix=os.path.basename(state["clone"]) + "-readback-",
                             dir=os.path.dirname(state["clone"]))
    try:
        origin, local, key, _signer = _kilai().build_stacks(fresh, state["book"], state["channel"],
                                                                signer=signer)   # the seed is gone by now
        kl = KilaiLocal.clone(origin_book_uuid=state["book"], origin_channel_id=state["channel"], origin_stack=origin,
                              local_stack=local, key=key, signer=signer,
                              project_path=os.path.join(fresh, "clone-project.json"))
        kl.check_dir = fresh
        doc = next((doc for kuri, doc in kl.log(BRANCH) if kuri == batch["commit"]), None)
        if doc is None:
            return [f"commit {batch['commit']} is not in the book's {BRANCH}"]
        bad = [f"the commit's {field} is not what was shown" for field, want in
               (("message", batch["message"]), ("graph", batch["links"]), ("parents", [batch["base_commit"]]))
               if (doc.get(field) or []) != want]
        bad += filter(None, [commit_objects(kl, state["channel"], batch["root"], ship=False)])
        for what in ("plan", "build"):
            try:
                found = resolve(_store(kl), doc["tree_kuri"], "/" + rec[what])
            except NotInTree:
                found = None
            if found != rec[f"{what}_address"]:
                bad.append(f"the {what} link does not lead to {rec[what]}: the book has {found}")
        return bad + differences(kl, batch["commit"], d, rec["git_head"])
    finally:
        shutil.rmtree(fresh, ignore_errors=True)


def cmd_push(a) -> int:
    d = os.path.abspath(a.to)
    path = _state_path(d)
    with _locked(load_state(d)["clone"]):
        state = load_state(d)                           # as the last finish or push left it, not as it was before
        if not state.get("finish"):
            raise Refused("there is no batch yet. Run finish, show it, and push with its digest.")
        kl, signer = _open(state)
        kl.check_dir = state["clone"]
        # What the chain already holds is settled first, from its own record, whatever the folder and clone hold now.
        push = _landed(kl, state, _origin_root(kl.origin_stack, state["channel"]))
        if push:
            print("this folder's push is already in the book: nothing was pushed again, only read back.")
        else:
            batch = make_batch(kl, signer, d, state)
            if a.digest != digest_of(batch):
                raise Refused(f"the digest is not this batch's: {a.digest} was given, and the batch is now "
                              f"{digest_of(batch)}. Run finish and show the batch again.")
            push = (_may_push(kl, d, state, a)
                    or _push_once(kl, signer, d, state, path, {"batch": batch, "finish": state["finish"]}))
        problem = _settle(kl, signer, state, path, push)
    batch = push["batch"]
    landed = f"THE PUSH LANDED (commit {batch['commit']})"
    again = f"To complete it and read it back again, without a second push:\n{_push_command(d, digest_of(batch))}"
    if problem:
        raise Refused(f"{landed}, but {problem}. {again}", LANDED_UNCHECKED)
    if a.digest != digest_of(batch):
        raise Refused(f"the digest given is not that of the batch that LANDED from this folder (commit "
                      f"{batch['commit']}), and no other batch was sent. {again}\nTo send what changed since:\n"
                      f"{bring_in(d, state)}", LANDED_UNCHECKED)
    try:
        bad = read_back(d, state, push, signer)
    except (Exception, KeyboardInterrupt) as e:  # noqa: BLE001 — it landed, whatever stopped the reading
        raise Refused(f"{landed}, but it could not be read back ({type(e).__name__}: {e}). {again}",
                      LANDED_UNCHECKED) from e
    if bad:
        raise Refused(f"{landed}, but the book does not match git commit {batch['git_head']}:\n"
                      + "\n".join(f"  {b}" for b in bad[:20]), LANDED_UNCHECKED)
    print(f"read back from the book, and it matches git commit {batch['git_head']}:\n"
          f"  commit  {batch['commit']}\n  root    {batch['root']}\n"
          f"  links   {len(batch['links'])} in the commit, 2 in the message\n"
          f"  files   {len(git_tree(d, batch['git_head']))}, every byte")
    if _line(git(d, "rev-parse", f"refs/heads/{BRANCH}", check=False)) != batch["git_head"]:
        print(f"NOT SENT: the local {BRANCH} has changed since that commit. For that work, start again in a new folder:"
              f"\n{bring_in(d, state)}")
    return 0


def _may_push(kl, d: str, state: dict, a):
    """Refuse a batch that must not be sent: the book moved, an earlier push is still an open question, or the local
    `main` is no longer what was shown. Returns None to go ahead, or the push of this folder that landed while the
    batch was being worked out."""
    now, started = _origin_root(kl.origin_stack, state["channel"]), state.get("started")
    if now != state["base_root"]:
        landed = _landed(kl, state, now)
        if landed:
            print("an earlier push of this folder has just reached the book: nothing was pushed again.")
            return landed
        raise _moved(d, state, now)
    if started and not a.after_unknown:
        raise Refused(_open_question(state, now), UNKNOWN)
    head = clean_main(d)
    if head != state["finish"]["git_head"]:
        raise Refused(f"the local {BRANCH} changed since finish ({state['finish']['git_head'][:12]} then, {head[:12]} "
                      f"now), so the batch that was shown is out of date. Run finish again"
                      f"{' with --after-unknown' if started else ''} and show the new batch.")
    return None


@contextlib.contextmanager
def _watched(mnembook, sent: list):
    """Note in `sent` the moment a call that could land the push leaves this machine. Over a relay that is every POST
    not known to be harmless, today only the one with the signed call: whatever fails before it (`/chain/prepare`
    answering 401, say) signed nothing. With a node, the call's own function signs and sends in one, so its start
    counts. A client of neither kind counts at once."""
    def watch(owner, name, lands):
        real, own = getattr(owner, name), name in vars(owner)

        def call(*args, **kw):
            if lands(*args):
                PRESSED.check()                         # the last moment at which a Ctrl-C can still stop the push
                sent.append(1)
            return real(*args, **kw)

        setattr(owner, name, call)
        return lambda: setattr(owner, name, real) if own else delattr(owner, name)

    if hasattr(mnembook, "_http_post"):
        undo = watch(mnembook, "_http_post", lambda url, body, *_: not (
            url.endswith("/chain/prepare") or (isinstance(body, dict) and body.get("call") in HARMLESS_CALLS)))
    elif hasattr(mnembook, "_submit"):
        undo = watch(mnembook, "_submit", lambda call, *_: call not in HARMLESS_CALLS)
    else:
        PRESSED.check()
        sent.append(1)
        yield
        return
    try:
        yield
    finally:
        undo()


def _no_outcome(state: dict, batch: dict, why: str) -> Refused:
    return Refused(f"NO KNOWN OUTCOME ({why}). The push may or may not have landed. DO NOT RETRY. Read channel "
                   f"{state['channel']} first:\n"
                   f"  landed      the root is {batch['root']}\n"
                   f"  not landed  the root is still {batch['base_root']}\n"
                   f"If it landed, the same push command completes it and reads it back.", UNKNOWN)


def _push_once(kl, signer, d: str, state: dict, path: str, push: dict) -> dict:
    """One `KilaiLocal.push_fast_forward`: pinned to the base root, never a merge. Returns the push that landed: this
    one, or an earlier one of this folder that reached the chain first.

    Once the signed call is out, an error proves nothing (a write that timed out may still land). So the push is
    recorded on disk before anything is signed, and the record is taken back only when it is certain that nothing
    that could land went out, or that the chain never took it up."""
    kilai = _kilai()
    batch, before, anchor = push["batch"], list(state.get("started") or []), kl.local_stack.anchor_book
    sent = []

    def recorded(*args, **kw):
        state["started"] = [t for t in before if t["batch"]["commit"] != batch["commit"]] + [
            {**push, "since": kilai._now_iso()}]
        save_state(path, state)
        with _watched(kl.local_stack.mnembook, sent):
            return anchor(*args, **kw)

    def take_back():
        state["started"] = before
        save_state(path, state)

    kl.local_stack.anchor_book = recorded
    try:
        res = kl.push_fast_forward(signer=signer, committed_at=kilai._now_iso(), message=batch["message"])
    except BaseException as e:
        if sent:
            raise _no_outcome(state, batch, "stopped by Ctrl-C" if isinstance(e, KeyboardInterrupt)
                              else f"{type(e).__name__}: {e}") from e
        take_back()
        if isinstance(e, KeyboardInterrupt):
            raise
        raise Refused(f"the push stopped before it was signed ({type(e).__name__}: {e}). This run sent nothing; the "
                      f"same push command tries again.") from e
    finally:
        kl.local_stack.anchor_book = anchor
    if res.kind == "contended":                         # the chain never took this one up; earlier ones stay open
        take_back()
        raise Refused("another writer holds the book's commit lock. This push sent nothing; run it again in a minute.")
    if res.kind in ("fast_forward", "up_to_date"):
        print(f"pushed: {res.kind}, root {res.origin_root}")
        return push
    now = _origin_root(kl.origin_stack, state["channel"])       # one reading, for both questions below
    landed = _landed(kl, state, now)                    # the record stays: if this read fails, the next run asks again
    if landed:
        print("an earlier push of this folder reached the book first: nothing was pushed twice.")
        return landed
    if now == state["base_root"]:
        # The chain says the book moved, and this reading still shows the old root: the reading is behind. What moved
        # the book may be this very push (sent twice by a relay, or answered late), so it is not a refusal.
        if sent or before:
            raise _no_outcome(state, batch, "the chain says the book has moved, and the archive still answers with "
                                            "the root from before")
        take_back()
        raise Refused("the archive gave two different roots for the book within a moment, so one of them was out of "
                      "date. This run sent nothing; run the same push again in a minute.")
    if not sent:
        take_back()
    raise _moved(d, state, now)


# ---- the command line ------------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="codebook-dev", description=__doc__, allow_abbrev=False,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bound", action="store_true", help=argparse.SUPPRESS)   # set by the run under kilai-as-operator
    p.add_argument("--stop-note", help=argparse.SUPPRESS)                    # where that run's parent notes a Ctrl-C
    sub = p.add_subparsers(dest="cmd", required=True)

    def verb(name, fn, text):
        s = sub.add_parser(name, help=text, allow_abbrev=False)
        s.set_defaults(fn=fn)
        s.add_argument("--to", required=True, help="the local git folder")
        s.add_argument("--allow-dirty-toolchain", action="store_true",
                       help="run from an archivist checkout with uncommitted changes (not for a real push)")
        return s

    s = verb("start", cmd_start, "clone a kilai code book into a local git folder (no chain write)")
    s.add_argument("--deployment", required=True, help="the archive, as the operator vault names it")
    s.add_argument("--identity", help="which of your identities signs (default: the active one)")
    s.add_argument("--vault", help="the operator vault's folder (default: $MNEM_OPERATOR_VAULT, else ~/.mnem-vault)")
    s.add_argument("--no-relay", action="store_true", help="reach the chain over MNEM_RPC instead of the relay")
    s.add_argument("--book", required=True, help="the code book's uuid")
    s.add_argument("--channel", required=True, type=int, help="its channel")

    f = verb("finish", cmd_finish, "stage the changes, make the kilai commit locally, print the batch (signs nothing)")
    f.add_argument("--plan", required=True, help="the approved plan's path in the code")
    f.add_argument("--build", required=True, help="the build record's path in the code (JSON)")
    f.add_argument("-m", "--message", required=True, help="the commit message; the Plan and Build lines are added")

    f.add_argument("--after-unknown", action="store_true",
                   help="replace a batch whose push had no known outcome, once the chain shows it did not land")

    u = verb("push", cmd_push, "push the batch once, then read it back")
    u.add_argument("--digest", required=True, help="the digest finish printed, as the person approved it")
    u.add_argument("--after-unknown", action="store_true",
                   help="push again after a push with no known outcome, once the chain shows it did not land")
    return p


def as_operator(a, argv: list, note: str) -> list:
    """The command that runs this same call with the seat bound: `kilai-as-operator.py`, pointed at this script."""
    src = vars(a) if a.cmd == "start" else load_state(os.path.abspath(a.to))
    cmd = [sys.executable, os.path.join(_HERE, "kilai-as-operator.py"), "--toolchain", os.path.dirname(_HERE),
           "--deployment", src["deployment"]]            # the checkout judged clean is the one this file runs from
    for flag, value in (("--identity", src["identity"]), ("--vault", src["vault"])):
        if value:
            cmd += [flag, value]
    if src["no_relay"]:
        cmd.append("--no-relay")
    if a.allow_dirty_toolchain:
        cmd.append("--allow-dirty-toolchain")
    return [*cmd, "--kilai", PROGRAM, "--", "--bound", "--stop-note", note, *argv]


def interrupted(a, what: str = "by Ctrl-C", nothing: int = INTERRUPTED) -> int:
    """What a stop left behind, from the folder's own record and not from where the program happened to be. The record
    is on disk before anything is signed, so a run that left none sent nothing."""
    try:
        state = load_state(os.path.abspath(a.to)) if a.cmd == "push" else {}
    except (Refused, OSError, ValueError):
        state = {}
    if state.get("pushed"):
        print(f"\nSTOPPED {what}. The push LANDED (commit {state['pushed']['batch']['commit']}); run the same push "
              f"command to read it back.", file=sys.stderr)
        return LANDED_UNCHECKED
    if state.get("started"):
        print(f"\nSTOPPED {what}. A push of this folder was started and has no known outcome. Read the chain before "
              f"anything else.", file=sys.stderr)
        return UNKNOWN
    print(f"\nSTOPPED {what}. This run sent nothing.", file=sys.stderr)
    return nothing


def run_bound(a, argv: list) -> int:
    """Run this same call with the seat bound, and answer for it. Ctrl-C reaches every process of the terminal at once.
    Only the bound one knows what was sent, so it answers; this one notes the press for it, and kilai-as-operator in
    between ignores it (or it would kill the one with the answer)."""
    with tempfile.TemporaryDirectory(prefix="codebook-dev-") as folder:
        note = os.path.join(folder, "pressed")

        def noted(*_signal):
            os.close(os.open(note, os.O_CREAT | os.O_WRONLY, 0o600))

        command = as_operator(a, argv, note)            # it runs git, which a press kills: that must still raise here
        signal.signal(signal.SIGINT, noted)
        PRESSED.check()                                 # one that came before `noted`, and that Python dropped
        code = subprocess.call(command, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
        signal.signal(signal.SIGINT, signal.SIG_IGN)    # what is left is to answer; `main` puts the handler back
    # A process that dies of a signal has no answer of its own. kilai-as-operator hands on its child's death as an
    # exit code of 256 minus the signal's number.
    killer = -code if code < 0 else 256 - code if code > 256 - signal.NSIG else 0
    if killer == signal.SIGINT:
        return interrupted(a)
    return interrupted(a, f"by signal {killer}", 1) if killer else code


def main(argv=None, *, ends: bool = False) -> int:
    """`ends`: this process does nothing after it but exit. So once it has answered no press may be heard any more, or
    one that comes while Python shuts down would replace the answer."""
    argv = list(sys.argv[1:] if argv is None else argv)
    a = build_parser().parse_args(argv)
    before, unraisable = signal.getsignal(signal.SIGINT), sys.unraisablehook
    PRESSED.seen, PRESSED.note = False, a.stop_note
    try:
        sys.unraisablehook = PRESSED.quiet(unraisable)
        if a.bound or (ends and before != signal.SIG_IGN):      # codebook-dev.py's own answer was for the loading only
            signal.signal(signal.SIGINT, PRESSED.heard)
        return a.fn(a) if a.bound else run_bound(a, argv)
    except KeyboardInterrupt:
        PRESSED.seen = True
        signal.signal(signal.SIGINT, signal.SIG_IGN)    # heard; a second press must not cut the answer short
        return interrupted(a)
    except Refused as e:
        print(f"{'REFUSED' if e.code == 2 else 'STOPPED'}: {e}", file=sys.stderr)
        return e.code
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN if ends else before)
        if not ends:
            sys.unraisablehook = unraisable


def leave(code: int) -> None:
    """End the process with this answer. After a Ctrl-C that came inside an `exec` (imports run many), Python remembers
    it and kills itself with SIGINT on its way out, whatever the program returned. So then it is not given the way
    out."""
    if PRESSED.seen:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)
    raise SystemExit(code)
