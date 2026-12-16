"""git-remote-mnem over a REAL kilai codebook on the faithful chain double: `KilaiLocal.push_fast_forward`
(the never-merge push the remote needs), the book-real `/git/` writes, and the helper end to end — a git
repo pushed into the book, the `main` tree mirrored into `/worktrees/main/`, and a second empty repo
fetching the exact history back out of the bundles."""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.gitbook import GitBookError  # noqa: E402
from content.git_remote import KilaiPort, RemoteHelper  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402

T1, T2 = "2026-11-30T10:00:00Z", "2026-11-30T11:00:00Z"
AUTHOR = {"address": "5OperatorAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "authored_at": T1}
KEY = generate_key()
CID = 1
GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.org", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")


def _stack(chain, tmp_path, name):
    cfg = default_config("local", storage_dir=str(tmp_path / name),
                         index_db_path=str(tmp_path / f"{name}-i.db"), inventory_channel_id=CID)
    return build_stack(cfg, chain_client=chain, content_key=KEY)


@pytest.fixture
def origin(tmp_path):
    """A codebook as release pushes make them: a kilai repo whose `main` holds one file."""
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    s = _stack(chain, tmp_path, "origin")
    s.vcs_init("BK", CID, key=KEY, signer="op", committed_at=T1)
    s.commit("BK", "/worktrees/main/STALE.txt", b"from an old release push", CID, key=KEY, signer="op",
             committed_at=T1)
    s.vcs_commit("BK", CID, "main", "c1", key=KEY, signer="op", author=AUTHOR, committed_at=T1)
    return s, chain


def _clone(tmp_path, origin, name):
    s, chain = origin
    return KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=s,
                            local_stack=_stack(chain, tmp_path, name), key=KEY,
                            project_path=str(tmp_path / f"{name}-project.json"), signer="op")


def _port(tmp_path, origin):
    n = {"i": 0}

    def open_worktree():
        n["i"] += 1
        return _clone(tmp_path, origin, f"wt{n['i']}"), "op"

    return KilaiPort(open_worktree, author=lambda s: AUTHOR, now=lambda: T2)


def git(cwd, *args):
    p = subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def _repo(tmp_path, name):
    d = tmp_path / name
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    return d


def _commit(d, files, msg="c", rm=()):
    for path, text in files.items():
        (d / path).parent.mkdir(parents=True, exist_ok=True)
        (d / path).write_text(text)
    for path in rm:
        git(d, "rm", "-q", path)
    git(d, "add", "-A")
    git(d, "commit", "-q", "-m", msg)
    return git(d, "rev-parse", "HEAD")


def _push(tmp_path, origin, repo, *specs):
    helper = RemoteHelper(_port(tmp_path, origin), str(repo / ".git"), sleep=lambda s: None)
    return helper.push([RemoteHelper._parse(s) for s in specs])


# ---- KilaiLocal additions ------------------------------------------------------------------------------

def test_book_real_writes_refuse_the_porcelains_paths(tmp_path, origin):
    kl = _clone(tmp_path, origin, "wt")
    for bad in ("/worktrees/main/x", "/repo/refs/heads/main.yobj", "/repo"):
        with pytest.raises(GitBookError):
            kl.file_at([{"path": bad, "data": b"x"}])
    kl.file_at([{"path": "/git/refs/heads/main", "data": b"abc\n"}])
    assert kl.read_at("/git/refs/heads/main") == b"abc\n"
    assert kl.list_at("/git") == ["/git/refs/heads/main"]
    assert kl.read_at("/git/nothing") is None


def test_push_fast_forward_lands_book_real_writes_without_a_branch_commit(tmp_path, origin):
    s, chain = origin
    kl = _clone(tmp_path, origin, "wt")
    kl.file_at([{"path": "/git/HEAD", "data": b"ref: refs/heads/main\n"}])
    res = kl.push_fast_forward(signer="op", committed_at=T2, message="git push")
    assert res.kind == "fast_forward"
    assert chain.custodian_metadata[CID] == kl.root_kuri
    again = _clone(tmp_path, origin, "wt2")
    assert again.read_at("/git/HEAD") == b"ref: refs/heads/main\n"
    assert kl.push_fast_forward(signer="op", committed_at=T2).kind == "up_to_date"


def test_push_fast_forward_never_merges_onto_a_moved_origin(tmp_path, origin):
    s, chain = origin
    kl = _clone(tmp_path, origin, "wt")
    kl.file_at([{"path": "/git/refs/heads/main", "data": b"one\n"}])
    other = _clone(tmp_path, origin, "other")                       # another writer lands first
    other.file_at([{"path": "/git/refs/heads/main", "data": b"two\n"}])
    assert other.push_fast_forward(signer="op", committed_at=T2).kind == "fast_forward"
    landed = chain.custodian_metadata[CID]

    res = kl.push_fast_forward(signer="op", committed_at=T2)
    assert res.kind == "diverged"
    assert chain.custodian_metadata[CID] == landed                  # nothing written, nothing merged


def test_push_fast_forward_reports_diverged_when_the_cas_refuses_inside_the_window(tmp_path, origin):
    s, chain = origin
    kl = _clone(tmp_path, origin, "wt")
    kl.file_at([{"path": "/git/x", "data": b"mine\n"}])
    real = kl.local_stack.anchor_book

    def racing(*a, **kw):
        other = _clone(tmp_path, origin, "racer")
        other.file_at([{"path": "/git/y", "data": b"theirs\n"}])
        other.push_fast_forward(signer="op", committed_at=T2)
        kl.local_stack.anchor_book = real
        return real(*a, **kw)

    kl.local_stack.anchor_book = racing
    res = kl.push_fast_forward(signer="op", committed_at=T2)
    assert res.kind == "diverged"
    fresh = _clone(tmp_path, origin, "fresh")
    assert fresh.read_at("/git/y") == b"theirs\n" and fresh.read_at("/git/x") is None


# ---- the helper over a codebook ---------------------------------------------------------------------------

def test_git_push_into_a_codebook_mirrors_main_and_a_fresh_repo_fetches_exact_history(tmp_path, origin):
    a = _repo(tmp_path, "a")
    c1 = _commit(a, {"README.md": "hello", "src/x.py": "x = 1\n"}, "one")
    c2 = _commit(a, {"src/x.py": "x = 2\n"}, "two")
    assert _push(tmp_path, origin, a, "refs/heads/main:refs/heads/main") == "ok refs/heads/main\n\n"

    kl = _clone(tmp_path, origin, "check")
    assert kl.read("main", "src/x.py") == b"x = 2\n"                # the source tree, where deploys read it
    assert kl.read("main", "README.md") == b"hello"
    with pytest.raises(Exception):
        kl.read("main", "STALE.txt")                                # the first push replaced the old tree
    assert kl.read_at("/git/refs/heads/main") == f"{c2}\n".encode()

    b = _repo(tmp_path, "b")
    helper = RemoteHelper(_port(tmp_path, origin), str(b / ".git"))
    listing = helper.list()
    assert f"{c2} refs/heads/main" in listing and "@refs/heads/main HEAD" in listing
    helper.fetch([c2])
    assert git(b, "rev-list", c2).split() == [c2, c1]               # same SHAs, whole history


def test_an_incremental_push_moves_only_what_changed_and_a_stale_push_is_refused(tmp_path, origin):
    a = _repo(tmp_path, "a")
    _commit(a, {"a.txt": "1", "b.txt": "2"})
    _push(tmp_path, origin, a, "refs/heads/main:refs/heads/main")
    b = tmp_path / "b"                                               # a second machine, same base
    git(tmp_path, "clone", "-q", str(a), str(b))

    second = _commit(a, {"c.txt": "3"}, rm=["a.txt"])
    assert _push(tmp_path, origin, a, "refs/heads/main:refs/heads/main") == "ok refs/heads/main\n\n"
    kl = _clone(tmp_path, origin, "check")
    assert sorted(kl.list_at("/git/bundles")) == sorted(
        f"/git/bundles/{s}.bundle" for s in (git(a, "rev-parse", "HEAD~1"), second))
    assert kl.read("main", "c.txt") == b"3"
    with pytest.raises(Exception):
        kl.read("main", "a.txt")

    _commit(b, {"d.txt": "4"})
    out = _push(tmp_path, origin, b, "refs/heads/main:refs/heads/main")
    assert out.startswith("error refs/heads/main")                  # git's fetch-first, judged by the book


def test_the_main_mirror_follows_the_book_not_only_the_git_diff(tmp_path, origin):
    """Something outside git changed /worktrees/main (a release push dropped a file in, a file git still
    tracks went missing): the next push puts the tree back to exactly the git tree, and a delete of a path
    already gone is not an error."""
    s, chain = origin
    a = _repo(tmp_path, "a")
    _commit(a, {"keep.txt": "k", "gone.txt": "g"})
    _push(tmp_path, origin, a, "refs/heads/main:refs/heads/main")

    kl = _clone(tmp_path, origin, "outside")
    kl.file("main", "VERSION.json", b"{}")                           # added outside git
    kl.unfile("main", "keep.txt")                                    # removed outside git
    kl.commit("main", "release push", author=AUTHOR, committed_at=T2)
    assert kl.push("main", signer="op", author=AUTHOR, committed_at=T2).kind == "fast_forward"

    _commit(a, {"new.txt": "n"}, rm=["gone.txt"])
    assert _push(tmp_path, origin, a, "refs/heads/main:refs/heads/main") == "ok refs/heads/main\n\n"
    check = _clone(tmp_path, origin, "check")
    files = {p[len("/worktrees/main/"):] for p in check.book.leaf_map() if p.startswith("/worktrees/main/")}
    assert files == {"keep.txt", "new.txt"}


def test_a_first_push_into_an_empty_codebook(tmp_path):
    """A new project's code book: no repo, no root. The first push makes it a kilai repo with main."""
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    empty = (_stack(chain, tmp_path, "origin"), chain)
    a = _repo(tmp_path, "a")
    sha = _commit(a, {"README.md": "new project"})
    assert _push(tmp_path, empty, a, "refs/heads/main:refs/heads/main") == "ok refs/heads/main\n\n"
    kl = _clone(tmp_path, empty, "check")
    assert kl.read("main", "README.md") == b"new project"
    assert kl.read_at("/git/refs/heads/main") == f"{sha}\n".encode()


def test_a_pull_request_lands_on_a_codebook_as_one_anchor(tmp_path, origin):
    from content.codebook_pr import Pulls
    s, chain = origin
    a = _repo(tmp_path, "a")
    _commit(a, {"a.txt": "1"})
    _push(tmp_path, origin, a, "refs/heads/main:refs/heads/main")
    git(a, "checkout", "-q", "-b", "feat")
    head = _commit(a, {"b.txt": "feature"})
    _push(tmp_path, origin, a, "refs/heads/feat:refs/heads/feat")

    pulls = Pulls(RemoteHelper(_port(tmp_path, origin), str(a / ".git"), sleep=lambda s: None),
                  who="op", now=lambda: T2)
    Pulls(RemoteHelper(_port(tmp_path, origin), str(a / ".git"), sleep=lambda s: None),
          who="author", now=lambda: T2).open("feat", title="add b")       # author != approver: another opens
    pulls.review(1, verdict="approve", head=head)
    before = chain.custodian_metadata[CID]
    rec = pulls.land(1)
    assert rec["status"] == "merged"
    kl = _clone(tmp_path, origin, "check")
    assert kl.read_at("/git/refs/heads/main") == f"{head}\n".encode()
    assert kl.read("main", "b.txt") == b"feature"
    assert json.loads(kl.read_at("/git/pulls/1.json"))["status"] == "merged"
    assert kl.origin.known_root != before          # (one flip per land is pinned by the DirPort test)


def test_a_first_push_over_a_book_already_holding_that_tree_lands_the_history(tmp_path, origin):
    """A codebook a release push already filled with exactly git main's tree: the tree commit has nothing to
    do (kilai refuses an empty commit) and the git history must still land (the first live import, ch9)."""
    a = _repo(tmp_path, "a")
    sha = _commit(a, {"STALE.txt": "from an old release push"})            # == what the fixture's main holds
    assert _push(tmp_path, origin, a, "refs/heads/main:refs/heads/main") == "ok refs/heads/main\n\n"
    kl = _clone(tmp_path, origin, "check")
    assert kl.read_at("/git/refs/heads/main") == f"{sha}\n".encode()
    assert kl.read("main", "STALE.txt") == b"from an old release push"


def test_large_bundles_go_in_parts_on_a_codebook_and_a_clone_reads_a_held_object_locally(tmp_path, origin, monkeypatch):
    import content.git_remote as gr
    import shutil
    monkeypatch.setattr(gr, "BUNDLE_PART_BYTES", 4096)
    a = _repo(tmp_path, "a")
    sha = _commit(a, {"blob.bin": os.urandom(6000).hex()})
    assert _push(tmp_path, origin, a, "refs/heads/main:refs/heads/main") == "ok refs/heads/main\n\n"
    kl = _clone(tmp_path, origin, "check")
    names = kl.list_at("/git/bundles")
    assert f"/git/bundles/{sha}.parts.json" in names and f"/git/bundles/{sha}.bundle" not in names
    b = _repo(tmp_path, "b")
    h = RemoteHelper(_port(tmp_path, origin), str(b / ".git"))
    h.list()
    h.fetch([sha])
    assert git(b, "cat-file", "-t", sha) == "commit"

    # LOCAL-FIRST CLONE: origin can no longer serve one part, but a local store that holds it still clones
    s, chain = origin
    part_kuri = kl.book.leaf_map()[f"/git/bundles/{sha}.part-000"]
    held = tmp_path / "held"
    shutil.copytree(tmp_path / "check", held)                            # a worktree store holding every object
    for f in (tmp_path / "origin").rglob(part_kuri.split("://")[1]):
        f.unlink()
    again = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=s,
                             local_stack=_stack(chain, tmp_path, "held"), key=KEY,
                             project_path=str(tmp_path / "held-project.json"), signer="op")
    assert again.read_at(f"/git/bundles/{sha}.part-000") == kl.read_at(f"/git/bundles/{sha}.part-000")


# ---- K3: a name-form remote resolved through a REAL namespace book, then pushed to the channel it names ----

def test_a_name_form_remote_resolves_through_a_namespace_book_and_pushes_there(tmp_path, origin):
    from content.git_remote import parse_address, resolve_name
    from physical.app_registry import build_namespace_child
    from physical.namespace_book import list_children, write_records

    s, chain = origin
    NS = 2                                                       # /kilai/mnemproject's own channel and book
    chain.actants[NS], chain.arikuris[NS], chain.locked_by[NS] = {"op"}, set(), None
    child = dict(build_namespace_child(CID, "BK", "repo", namespace_channel=NS), name="mnem-core")
    write_records(s.open_book("NB", NS, key=KEY), children=[child], signer="op", committed_at=T1)

    parents = {CID: NS, NS: 3}                                   # /kilai is ch3, at the root

    class Chain:                                                 # the chain's parent pointers and namespace marks
        def is_namespace(self, ch): return ch in (NS, 3)
        def channel_parent(self, ch): return parents.get(ch)
        def namespace_ancestors(self, ch, limit=8):
            out = []
            while ch in parents:
                ch = parents[ch]
                out.append(ch)
            return out

    read = {}

    def children_of(ch, book):
        read[ch] = book
        return list_children(s.open_book(book, ch, key=KEY)) if ch == NS else None

    addr = parse_address("mnem::local/kilai/mnemproject/mnem-core")
    got = resolve_name(addr, client=Chain(), namespaces={"/kilai": (3, "NB3"), "/kilai/mnemproject": (NS, "NB")},
                       children_of=children_of)
    assert got == (CID, "BK") and read[NS] == "NB"

    a = _repo(tmp_path, "a")
    c1 = _commit(a, {"README.md": "named"}, "one")
    assert _push(tmp_path, origin, a, "refs/heads/main:refs/heads/main") == "ok refs/heads/main\n\n"
    assert _clone(tmp_path, origin, "check").read_at("/git/refs/heads/main") == f"{c1}\n".encode()
