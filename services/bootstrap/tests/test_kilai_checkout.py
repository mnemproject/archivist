"""`KilaiLocal.checkout` — the working copy a clone never wrote (#501).

Every test here drives a REAL clone of a REAL codebook (the `test_kilai_local.py` harness: two stacks with
separate store dirs over one faithful `MetariumFake`, real sealing, real vtrees) and then asserts against
the FILESYSTEM. Nothing is mocked to "prove" a call happened, because the defect being fixed is precisely a
path where every call happened, every return value looked right — a `main` branch, a root kuri, readable
leaves — and not one byte reached disk.

The shape under test is the first customer's: a Python app with an `app.yaml` at the branch root and source
in a subdirectory, checked out into a directory `gcloud app deploy` can consume.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))                    # the shared faithful chain double

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.kilai import SOURCE_SUBDIR, materialise_worktree, save_worktree  # noqa: E402
from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.kilai import CheckoutError, KilaiLocal, _checkout_relpath  # noqa: E402

T1 = "2026-08-11T10:00:00Z"
AUTHOR = {"address": "5OperatorAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "authored_at": T1}
KEY = generate_key()
CID = 1

#: The mnembyte-shaped codebook: an App-Engine descriptor at the branch root, a package below it.
APP = {
    "/app.yaml": b"runtime: python312\nservice: mnembyte\nentrypoint: gunicorn -b :$PORT app:app\n",
    "/requirements.txt": b"flask==3.0.0\ngunicorn==21.2.0\n",
    "/mnembyte/__init__.py": b"",
    "/mnembyte/standalone.py": b"def appengine_app():\n    return None\n",
}


def _stack(chain, tmp_path, name):
    cfg = default_config("local", storage_dir=str(tmp_path / name),
                         index_db_path=str(tmp_path / f"{name}-i.db"), inventory_channel_id=CID)
    return build_stack(cfg, chain_client=chain, content_key=KEY)


def _codebook_origin(tmp_path, files=None):
    """An origin holding a real kilai repo whose `main` branch carries a deployable app."""
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    s = _stack(chain, tmp_path, "origin")
    s.vcs_init("BK", CID, key=KEY, signer="op", committed_at=T1)
    for path, data in (files if files is not None else APP).items():
        s.commit("BK", f"/worktrees/main{path}", data, CID, key=KEY, signer="op", committed_at=T1)
    s.vcs_commit("BK", CID, "main", "ship it", key=KEY, signer="op", author=AUTHOR, committed_at=T1)
    return s, chain


def _clone(tmp_path, files=None, dep_dir=None):
    origin_stack, chain = _codebook_origin(tmp_path, files)
    dep = dep_dir or str(tmp_path / "wt")
    os.makedirs(dep, exist_ok=True)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_stack,
                          local_stack=_stack(chain, tmp_path, "local"), key=KEY,
                          project_path=os.path.join(dep, "clone-project.json"), signer="op")
    return kl, dep


def _tree(root):
    """Every regular file under `root`, as {relative posix path: bytes} — the filesystem's own account."""
    out = {}
    for base, _dirs, files in os.walk(root):
        for f in files:
            full = os.path.join(base, f)
            out[os.path.relpath(full, root).replace(os.sep, "/")] = open(full, "rb").read()
    return out


# ---- the defect ------------------------------------------------------------------------------------


def test_clone_alone_still_writes_no_source(tmp_path):
    """THE BUG, pinned as a fact rather than a memory. A clone lands kilai's bookkeeping and NOTHING the
    app is made of — while the branch is present, the root is set, and the leaf reads fine through the ref.
    So "the book has no deployable branch" was never the diagnosis; nothing checked the branch out."""
    kl, dep = _clone(tmp_path)
    save_worktree(dep, kl)
    assert kl.branches() == ["main"] and kl.root_kuri
    assert kl.read("main", "/app.yaml") == APP["/app.yaml"]        # the content IS there, through the ref
    on_disk = set(_tree(dep))
    assert not any(p.endswith((".yaml", ".py", ".txt")) for p in on_disk), on_disk


# ---- checkout: files on disk -----------------------------------------------------------------------


def test_checkout_writes_every_leaf_with_its_exact_bytes(tmp_path):
    kl, dep = _clone(tmp_path)
    report = kl.checkout("main", os.path.join(dep, "src"))
    got = _tree(os.path.join(dep, "src"))
    assert got == {p.lstrip("/"): data for p, data in APP.items()}
    assert report.files == len(APP) and report.bytes_written == sum(len(v) for v in APP.values())
    assert report.paths == tuple(sorted(p.lstrip("/").replace("/", os.sep) for p in APP))


def test_checkout_lands_app_yaml_at_the_context_root(tmp_path):
    """The shape `gcloud app deploy` needs: the descriptor AT the root of the directory it is handed."""
    kl, dep = _clone(tmp_path)
    src = kl.checkout("main", os.path.join(dep, "src")).dest
    assert os.path.isfile(os.path.join(src, "app.yaml"))
    assert os.path.isdir(os.path.join(src, "mnembyte"))


def test_checkout_round_trips_import_dir(tmp_path):
    """`ops/kilai.py import-dir` is the inverse, so a directory pushed in must come back out identical —
    same relative paths, same bytes, no `.yobj` suffix invented anywhere along the way."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("kilai_cli", os.path.join(_REPO, "ops", "kilai.py"))
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    source = tmp_path / "app"
    (source / "mnembyte").mkdir(parents=True)
    for path, data in APP.items():
        (source / path.lstrip("/")).write_bytes(data)
    items = cli.collect_dir_items(str(source))

    kl, dep = _clone(tmp_path, files={"/placeholder": b"x"})
    kl.file_many("main", items)
    kl.commit("main", "import", author=AUTHOR, committed_at=T1)
    out = kl.checkout("main", os.path.join(dep, "src")).dest
    assert {k: v for k, v in _tree(out).items() if k != "placeholder"} == \
        {it["path"].replace(os.sep, "/"): it["data"] for it in items}


def test_checkout_is_idempotent_and_drops_what_the_branch_dropped(tmp_path):
    """A re-driven deploy checks out into the same directory: the result is the branch, not the branch
    UNIONED with the last attempt. A file the branch no longer carries must not survive the second run."""
    kl, dep = _clone(tmp_path)
    src = os.path.join(dep, "src")
    kl.checkout("main", src)
    (open(os.path.join(src, "stale.txt"), "wb")).write(b"left over from an older attempt")
    kl.checkout("main", src)
    assert _tree(src) == {p.lstrip("/"): data for p, data in APP.items()}


def test_checkout_of_a_historical_commit_is_a_snapshot(tmp_path):
    """`refish` is anything with a tree, as everywhere else in kilai — a branch, a tag, a commit kuri."""
    kl, dep = _clone(tmp_path)
    first = kl.head("main")["commit_kuri"]
    kl.file("main", "/NEW.txt", b"added later")
    kl.commit("main", "second", author=AUTHOR, committed_at=T1)
    assert "NEW.txt" in _tree(kl.checkout("main", os.path.join(dep, "now")).dest)
    assert "NEW.txt" not in _tree(kl.checkout(first, os.path.join(dep, "then")).dest)


# ---- the refusals ----------------------------------------------------------------------------------


def test_checkout_refuses_a_shallow_worktree(tmp_path):
    """A shallow clone copies nothing and has no branches. Materializing it would force exactly the
    whole-book fetch shallow exists to avoid, so it refuses and names the alternative."""
    origin_stack, chain = _codebook_origin(tmp_path)
    from content.store import CachingProxyBackend, LocalDirBackend
    factory = lambda bu: CachingProxyBackend(                                    # noqa: E731
        LocalDirBackend(str(tmp_path / "cache" / bu)), origin_stack.book_store(bu).backend)
    cfg = default_config("local", storage_dir=str(tmp_path / "sh"),
                         index_db_path=str(tmp_path / "sh-i.db"), inventory_channel_id=CID)
    local = build_stack(cfg, chain_client=chain, content_key=KEY, content_backend_factory=factory)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_stack,
                          local_stack=local, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    dest = str(tmp_path / "src")
    with pytest.raises(CheckoutError, match="SHALLOW"):
        kl.checkout("main", dest)
    assert not os.path.exists(dest)


def test_checkout_refuses_an_unknown_branch(tmp_path):
    kl, dep = _clone(tmp_path)
    dest = os.path.join(dep, "src")
    with pytest.raises(CheckoutError, match="release"):
        kl.checkout("release", dest)
    assert not os.path.exists(dest)


def test_checkout_refuses_a_tree_with_no_leaves(tmp_path, monkeypatch):
    """An empty checkout is the exact silent state #501 is about, so it is a refusal and not an empty
    directory. `GitBook.commit` will not snapshot an empty worktree, so no ordinary write reaches this
    state — the walk is stubbed to produce it. The guard is defensive by design: it is the last thing
    between a tree that resolves to nothing and a builder that ships nothing."""
    kl, dep = _clone(tmp_path)
    from content import kilai as kilai_mod
    monkeypatch.setattr(kilai_mod.navigate, "walk_leaves", lambda *a, **kw: iter(()))
    dest = os.path.join(dep, "src")
    with pytest.raises(CheckoutError, match="would write NOTHING"):
        kl.checkout("main", dest)
    assert not os.path.exists(dest)


def test_a_leaf_that_will_not_open_aborts_the_whole_checkout(tmp_path):
    """SEALED CONTENT, THE NON-NEGOTIABLE CASE. A worktree without the book's key can open no leaf; a
    worktree with a partial key set could open some. Either way the answer is the same: refuse, write
    nothing, name the leaf. A source tree with holes in it DEPLOYS, and the hole is invisible until the
    service is live."""
    kl, dep = _clone(tmp_path)
    kl.key = generate_key()                      # the wrong key — the blobs are there, they will not open
    dest = os.path.join(dep, "src")
    with pytest.raises(CheckoutError, match="ABORTED at"):
        kl.checkout("main", dest)
    assert not os.path.exists(dest)


def test_a_late_failure_leaves_nothing_behind(tmp_path, monkeypatch):
    """All-or-nothing is about the LAST leaf as much as the first: the writes go to a staging directory
    that is only swapped in once every leaf has landed. A failure partway through leaves no destination at
    all — not a directory holding the leaves that happened to sort first."""
    kl, dep = _clone(tmp_path)
    real = kl.book.archiver.retrieve
    seen = []

    def _flaky(kuri, channel_id, *, key):
        seen.append(kuri)
        if len(seen) > 2:
            raise RuntimeError("blob vanished mid-checkout")
        return real(kuri, channel_id, key=key)

    monkeypatch.setattr(kl.book.archiver, "retrieve", _flaky)
    dest = os.path.join(dep, "src")
    with pytest.raises(CheckoutError, match="ABORTED at"):
        kl.checkout("main", dest)
    assert not os.path.exists(dest)
    assert not [p for p in os.listdir(dep) if "staging" in p], "the staging dir must not survive"


def test_a_prior_checkout_survives_a_failed_re_checkout(tmp_path, monkeypatch):
    """The corollary an operator actually feels: a re-drive that fails does not destroy the tree that was
    already there. The destination is replaced only after the new one is complete."""
    kl, dep = _clone(tmp_path)
    dest = os.path.join(dep, "src")
    kl.checkout("main", dest)
    monkeypatch.setattr(kl.book.archiver, "retrieve",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("gone")))
    with pytest.raises(CheckoutError):
        kl.checkout("main", dest)
    assert _tree(dest) == {p.lstrip("/"): data for p, data in APP.items()}


@pytest.mark.parametrize("bad", ["/../escape.txt", "/a/../../etc/passwd", "/..", "/", "", "/a/./b"])
def test_a_leaf_path_may_not_climb_out_of_the_destination(bad):
    """A tree is DATA. A leaf labelled `../…` would write wherever the custodian's hand can reach, which
    is the classic archive-extraction traversal — and this runs inside the hand. Normalizing instead of
    refusing would silently RELOCATE the leaf and leave nothing to catch."""
    with pytest.raises(CheckoutError, match="INSIDE the checkout directory"):
        _checkout_relpath(bad, book_uuid="BK")


@pytest.mark.parametrize("good,expected", [("/app.yaml", "app.yaml"),
                                           ("/mnembyte/standalone.py", ("mnembyte", "standalone.py")),
                                           ("no-leading-slash.txt", "no-leading-slash.txt")])
def test_ordinary_leaf_paths_pass_through(good, expected):
    want = os.path.join(*expected) if isinstance(expected, tuple) else expected
    assert _checkout_relpath(good, book_uuid="BK") == want


# ---- materialise_worktree: where the build context lives -------------------------------------------


def test_materialise_puts_the_source_in_its_own_subdirectory(tmp_path):
    """The worktree dir holds kilai's bookkeeping AND the whole replicated content store. `gcloud app
    deploy` uploads its build context wholesale, so materializing on top of that would ship every sealed
    blob and both sqlite indexes into the image. The source gets `src/`, and THAT is the context."""
    kl, dep = _clone(tmp_path)
    save_worktree(dep, kl)
    src = materialise_worktree(dep, kl, branch="main")
    assert src == os.path.join(dep, SOURCE_SUBDIR)
    assert _tree(src) == {p.lstrip("/"): data for p, data in APP.items()}
    assert "kilai.json" not in _tree(src)
    assert os.path.isfile(os.path.join(dep, "kilai.json")), "the worktree state stays where it was"


def test_materialise_refuses_rather_than_returning_an_empty_context(tmp_path):
    """The composition inherits the refusal — it never hands back a directory that is not a build
    context. That is the whole difference from the path it replaces, which returned one every time."""
    kl, dep = _clone(tmp_path)
    with pytest.raises(CheckoutError):
        materialise_worktree(dep, kl, branch="release")
    assert not os.path.exists(os.path.join(dep, SOURCE_SUBDIR))
