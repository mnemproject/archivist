"""`ops/codebook-dev.py` — a local git loop over a kilai code book that ends in one kilai commit and one push.

Offline and end to end: a real kilai repo on the shared chain double (`MetariumFake`: the commit lock, the root CAS),
real sealing, real git. Only `build_stacks` is replaced, with one that puts the clone on the same fake chain in its own
folder, so every command re-opens the clone from disk exactly as a new process does.
"""
import hashlib
import http.server
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import weakref

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))                    # the shared faithful chain double

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402

T1 = "2026-12-22T10:00:00Z"
KEY = generate_key()
CID = 1
SEED = "seed words that must never be seen"
PLAN = "docs/plans/2026/12/22/demo/plan-v1.md"
BUILD = "docs/plans/2026/12/22/demo/build.json"
FILES = {"app.py": b"print('one')\n", "old.txt": b"to be deleted\n", "lib/util.py": b"X = 1\r\n",
         "lib/empty.py": b"", "logo.bin": bytes(range(256)), ".gitignore": b"*.log\n", "kept.log": b"in the book\n",
         ".gitattributes": b"* text=auto eol=lf\n"}


class Signer:
    ss58_address = "op"


TOOL = os.path.join(_REPO, "ops", "codebook-dev.py")               # what a person starts
PROGRAM = os.path.join(_REPO, "ops", "_codebook_dev.py")           # what it loads
KILAI = os.path.join(_REPO, "ops", "kilai.py")


def _load(path):
    spec = importlib.util.spec_from_file_location(os.path.basename(path)[:-3].replace("-", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stack(chain, folder, name):
    os.makedirs(folder, exist_ok=True)
    return build_stack(default_config("local", storage_dir=os.path.join(folder, name),
                                      index_db_path=os.path.join(folder, f"{name}-i.db"), inventory_channel_id=CID),
                       chain_client=chain, content_key=KEY)


class Book:
    """One code book on a fake chain, and what the tests ask of it."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.chain = MetariumFake()
        self.chain.actants[CID], self.chain.arikuris[CID], self.chain.locked_by[CID] = {"op"}, set(), None
        self.stack = _stack(self.chain, str(tmp_path / "origin"), "store")

    def init(self, files=FILES):
        self.stack.vcs_init("BK", CID, key=KEY, signer="op", committed_at=T1)
        self.write(files)
        return self

    def write(self, files, commit=True):
        for path, data in files.items():
            self.stack.commit("BK", f"/worktrees/main/{path}", data, CID, key=KEY, signer="op", committed_at=T1)
        if commit:
            self.stack.vcs_commit("BK", CID, "main", "origin", key=KEY, signer="op", committed_at=T1,
                                  author={"address": "op", "authored_at": T1})

    @property
    def root(self):
        return self.chain.custodian_metadata.get(CID)

    def flips(self):
        return len(self.chain.cas_history.get(CID, []))

    def files(self):
        """The book's `main`, read by someone else: a fresh clone in a fresh folder."""
        n = len(list(self.tmp.glob("reader-*")))
        dep = str(self.tmp / f"reader-{n}")
        kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=self.stack,
                              local_stack=_stack(self.chain, dep, "store"), key=KEY, signer=Signer(),
                              project_path=os.path.join(dep, "p.json"))
        out = kl.checkout("main", os.path.join(dep, "tree")).dest
        found = {os.path.relpath(os.path.join(b, f), out): open(os.path.join(b, f), "rb").read()
                 for b, _d, fs in os.walk(out) for f in fs}
        return found, next(iter(kl.log("main")))


@pytest.fixture
def tool():
    return _load(PROGRAM)


@pytest.fixture
def book(tmp_path, monkeypatch):
    for k in [k for k in os.environ if k.startswith(("MNEM_", "GIT_"))]:
        monkeypatch.delenv(k)
    # a person's own git settings, chosen to be hostile to exact bytes
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n name = t\n email = t@example.org\n[core]\n autocrlf = true\n excludesfile = "
                      f"{tmp_path}/ignore\n[init]\n defaultBranch = trunk\n")
    (tmp_path / "ignore").write_text("*.bin\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".gitconfig").write_text(config.read_text())
    b = Book(tmp_path)
    kilai = _load(KILAI)

    def build_stacks(dep, book_uuid, channel, *, shallow=False, signer=None, **_kw):
        assert (book_uuid, channel, shallow) == ("BK", CID, False)
        if signer is None:                                          # as the real one: the seed, or a KeyError
            assert os.environ["MNEM_OPERATOR_MNEMONIC"] == SEED
        return b.stack, _stack(b.chain, dep, "store"), KEY, signer or Signer()

    monkeypatch.setattr(sys.modules["mnem_core.ops.kilai"], "build_stacks", build_stacks)
    assert kilai.build_stacks is build_stacks
    return b


def sh(d, *args):
    p = subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def save(d, files, msg="work"):
    for path, data in files.items():
        full = os.path.join(str(d), path)
        if data is None:
            os.remove(full)
            continue
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data)
    sh(d, "add", "-A")
    sh(d, "commit", "-q", "-m", msg)


def bound(tool, argv):
    """One command as kilai-as-operator runs it: a process whose environment holds the seed ONCE. The stand-in never
    puts it back, so a command that needs it a second time fails here as it would for real."""
    os.environ["MNEM_OPERATOR_MNEMONIC"] = SEED
    try:
        return tool.main(["--bound", *argv])
    finally:
        os.environ.pop("MNEM_OPERATOR_MNEMONIC", None)


def start(tool, d, *more):
    return bound(tool, ["start", "--deployment", "demo", "--book", "BK", "--channel", str(CID), "--to",
                      str(d), *more])


def finish(tool, d, message="Demo build", *more, plan=PLAN, build=BUILD):
    return bound(tool, ["finish", "--to", str(d), "--plan", plan, "--build", build, "-m", message, *more])


def push(tool, d, digest, *more):
    return bound(tool, ["push", "--to", str(d), "--digest", digest, *more])


def digest(out):
    return [line.split()[1] for line in out.splitlines() if line.startswith("DIGEST ")][-1]


def state(d):
    return json.loads((d / ".git" / "codebook-dev.json").read_text())


def records(d, **over):
    doc = {"plan": PLAN, "plan_version": 1, "base_commit": state(d)["base_commit"], **over}
    return {PLAN: b"# the plan\n", BUILD: json.dumps(doc).encode()}


@pytest.fixture
def work(book, tool, tmp_path):
    """A started folder, with nothing changed in it yet."""
    book.init()
    d = tmp_path / "work"
    assert start(tool, d) == 0
    return d


@pytest.fixture
def ready(work):
    """`work` with a plan, one edit, one addition, one deletion, one rename and a build record on `main`."""
    save(work, {PLAN: b"# the plan\n"}, "plan")
    save(work, {"app.py": b"print('two')\n", "new/deep.py": b"N = 1\n", "old.txt": None}, "edits")
    sh(work, "mv", "lib/util.py", "lib/tools.py")
    save(work, records(work), "build record")
    return work


WANT = {**{k: v for k, v in FILES.items() if k not in ("old.txt", "lib/util.py")}, "app.py": b"print('two')\n",
        "new/deep.py": b"N = 1\n", "lib/tools.py": FILES["lib/util.py"]}


# ---- the whole loop --------------------------------------------------------------------------------------------------


def test_start_branches_merge_finish_push_and_read_back(book, tool, tmp_path, capsys):
    book.init()
    d, before = tmp_path / "work", book.root
    assert start(tool, d) == 0
    assert book.root == before and "Nothing was written to the chain" in capsys.readouterr().out
    save(d, {PLAN: b"# the plan\n"}, "plan")
    for branch, files in (("one", {"app.py": b"print('two')\n"}), ("two", {"new/deep.py": b"N = 1\n"})):
        sh(d, "worktree", "add", "-q", "-b", branch, str(tmp_path / branch), "main")
        save(tmp_path / branch, files, branch)
    sh(d, "merge", "-q", "--no-ff", "-m", "m1", "one")
    sh(d, "merge", "-q", "--no-ff", "-m", "m2", "two")
    save(d, records(d), "build record")
    assert finish(tool, d) == 0
    out = capsys.readouterr().out
    assert book.root == before                                          # finish signs nothing
    flips = book.flips()
    assert push(tool, d, digest(out)) == 0
    assert "matches git commit" in capsys.readouterr().out
    assert book.flips() == flips + 1                                    # one push, one root flip
    found, (kuri, doc) = book.files()
    assert found == {**FILES, "app.py": b"print('two')\n", "new/deep.py": b"N = 1\n", **records(d)}
    assert doc["parents"] == [state(d)["base_commit"]] and kuri == state(d)["finish"]["commit"]


def test_only_changed_files_are_sent_and_deletions_and_renames_arrive(book, tool, ready, capsys, monkeypatch):
    sealed = []
    real = KilaiLocal.file_many
    monkeypatch.setattr(KilaiLocal, "file_many",
                        lambda self, b, items, **k: (sealed.extend(i["path"] for i in items)
                                                     or real(self, b, items, **k)))
    leaves = {c.path: c.to_kuri for c in _leaves(book)}
    assert finish(tool, ready) == 0
    out = capsys.readouterr().out
    assert sorted(sealed) == sorted(["app.py", "new/deep.py", "lib/tools.py", PLAN, BUILD])
    assert "FILES: 4 added, 1 modified, 2 removed" in out
    for line in ("removed   old.txt", "removed   lib/util.py", "added     lib/tools.py", "modified  app.py"):
        assert line in out
    assert push(tool, ready, digest(out)) == 0
    assert book.files()[0] == {**WANT, **records(ready)}
    after = {c.path: c.to_kuri for c in _leaves(book)}
    for path in ("lib/empty.py", "logo.bin", ".gitignore", "kept.log"):  # the very same leaves, not re-sealed twins
        assert after[f"/worktrees/main/{path}"] == leaves[f"/worktrees/main/{path}"]


def _leaves(book):
    from types import SimpleNamespace

    from content.navigate import walk_leaves
    return [SimpleNamespace(path=p, to_kuri=k) for p, k in walk_leaves(book.stack.book_store("BK"), book.root)]


def test_the_message_and_the_links_name_the_staged_leaves(book, tool, ready, capsys):
    assert finish(tool, ready, "Subject\n\nBody.") == 0
    out = capsys.readouterr().out
    assert push(tool, ready, digest(out)) == 0
    at = {c.path: c.to_kuri for c in _leaves(book)}
    plan, build = at[f"/worktrees/main/{PLAN}"], at[f"/worktrees/main/{BUILD}"]
    _found, (_kuri, doc) = book.files()
    assert doc["message"] == f"Subject\n\nBody.\n\nPlan: {PLAN} {plan}\nBuild: {BUILD} {build}"
    assert [(e["predicate"], e["yobj"]) for e in doc["graph"]] == [("intent:achieves", plan), ("rel:references", build)]
    assert "in the message only" not in out


# ---- start -----------------------------------------------------------------------------------------------------------


def test_the_checkout_holds_the_books_exact_bytes_under_hostile_git_settings(work):
    """CRLF, a book file .gitignore names, one the person's own ignore names, and an eol attribute: all kept."""
    assert set(sh(work, "ls-files").splitlines()) == set(FILES)
    for path, data in FILES.items():
        assert (work / path).read_bytes() == data
        assert sh(work, "rev-parse", f"HEAD:{path}") == hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    assert sh(work, "status", "--porcelain") == "" and sh(work, "rev-list", "--count", "HEAD") == "1"
    s = state(work)
    assert (s["book"], s["channel"]) == ("BK", CID) and s["base_root"] and s["base_commit"].startswith("blake3://")


def test_start_refuses_a_folder_that_is_not_empty(book, tool, tmp_path, capsys):
    book.init()
    d = tmp_path / "work"
    d.mkdir()
    (d / "mine.txt").write_text("mine")
    assert start(tool, d) == 2
    assert "not an empty folder" in capsys.readouterr().err
    assert os.listdir(d) == ["mine.txt"] and not os.path.exists(f"{d}.kilai")


def test_start_never_touches_what_appears_in_the_folder_meanwhile(book, tool, tmp_path, capsys, monkeypatch):
    book.init()
    d = tmp_path / "work"
    real = tool._make_repo

    def meanwhile(folder, note):
        d.mkdir()
        (d / "mine.txt").write_text("mine")
        return real(folder, note)

    monkeypatch.setattr(tool, "_make_repo", meanwhile)
    assert start(tool, d) == 2
    assert "left alone" in capsys.readouterr().err
    assert (d / "mine.txt").read_text() == "mine" and not os.path.exists(f"{d}.kilai")


def test_start_refuses_a_git_remote_book_a_plain_book_and_an_empty_channel(book, tool, tmp_path, capsys):
    d = tmp_path / "work"
    assert start(tool, d) == 2
    assert "nothing anchored" in capsys.readouterr().err
    book.stack.commit("BK", "/notes/a.txt", b"data", CID, key=KEY, signer="op", committed_at=T1)
    assert start(tool, d) == 2
    err = capsys.readouterr().err
    assert "not a code book" in err and "mnem-archivist-file" in err
    book.init()
    book.stack.commit("BK", "/git/refs/heads/main", b"sha\n", CID, key=KEY, signer="op", committed_at=T1)
    assert start(tool, d) == 2
    err = capsys.readouterr().err
    assert "git remote" in err and "ops/codebook-remote.py" in err
    assert not d.exists() and not os.path.exists(f"{d}.kilai")


def test_start_refuses_a_book_whose_files_moved_past_its_commit(book, tool, tmp_path, capsys):
    book.init()
    book.write({"app.py": b"pushed shallow\n"}, commit=False)
    assert start(tool, tmp_path / "work") == 2
    err = capsys.readouterr().err
    assert "disagree on 1 path" in err and "app.py" in err


def test_start_refuses_a_book_that_carries_a_git_folder(book, tool, tmp_path, capsys):
    book.init({**FILES, "sub/.GIT/hooks/pre-commit": b"#!/bin/sh\n"})
    assert start(tool, tmp_path / "work") == 2
    assert "inside a .git folder" in capsys.readouterr().err and not (tmp_path / "work").exists()


# ---- finish refuses --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("missing", [PLAN, BUILD])
def test_a_missing_plan_or_build_record_is_refused(book, tool, ready, capsys, missing):
    save(ready, {missing: None}, "drop it")
    assert finish(tool, ready) == 2
    err = capsys.readouterr().err
    assert missing in err and "not in the local main" in err


@pytest.mark.parametrize("over, says", [({"plan": "docs/plans/other.md"}, "names another plan"),
                                        ({"base_commit": "blake3://" + "0" * 64}, "names another base"),
                                        ({"base_commit": None}, "names another base")])
def test_a_build_record_for_another_plan_or_base_is_refused(tool, ready, capsys, over, says):
    save(ready, {BUILD: records(ready, **over)[BUILD]}, "wrong")
    assert finish(tool, ready) == 2
    assert says in capsys.readouterr().err


def test_an_unclean_main_or_another_branch_is_refused(tool, ready, capsys):
    (ready / "stray.txt").write_text("x")
    assert finish(tool, ready) == 2
    assert "stray.txt" in capsys.readouterr().err
    os.remove(ready / "stray.txt")
    sh(ready, "checkout", "-q", "-b", "side")
    assert finish(tool, ready) == 2
    assert "is on side, not main" in capsys.readouterr().err


def test_a_symlink_a_mode_change_and_a_submodule_are_refused_by_name(tool, ready, capsys):
    os.symlink("app.py", ready / "link.py")
    os.chmod(ready / "app.py", 0o755)
    sh(ready, "add", "-A")
    sh(ready, "update-index", "--add", "--cacheinfo", f"160000,{sh(ready, 'rev-parse', 'HEAD')},vendored")
    sh(ready, "commit", "-q", "-m", "three things kilai has no place for")
    os.mkdir(ready / "vendored")
    root = state(ready).get("finish")
    assert finish(tool, ready) == 2
    err = capsys.readouterr().err
    assert "link.py: a symlink" in err and "app.py: executable" in err and "vendored: a submodule" in err
    assert state(ready).get("finish") == root


def test_a_backslash_in_a_name_is_refused_by_name(tool, ready, capsys):
    save(ready, {"a\\b.txt": b"x"}, "odd name")
    assert finish(tool, ready) == 2
    assert "a\\b.txt: a backslash in the name" in capsys.readouterr().err


def test_ignored_new_files_are_listed_as_not_sent(tool, ready, capsys):
    save(ready, {"app.py": b"print('two')\n# x\n"}, "x")
    (ready / "debug.log").write_text("x")
    assert finish(tool, ready) == 0
    out = capsys.readouterr().out
    assert "NOT SENT: 1 path(s)" in out and "debug.log" in out


def test_a_finish_that_waited_uses_the_record_as_the_other_command_left_it(book, tool, ready, capsys, monkeypatch):
    """A push completes between this finish reading the record and getting the lock."""
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    real, once = tool.check_records, []

    def meanwhile(*a):
        real(*a)
        if not once:
            once.append(1)
            assert push(tool, ready, d) == 0
            os.environ["MNEM_OPERATOR_MNEMONIC"] = SEED

    monkeypatch.setattr(tool, "check_records", meanwhile)
    assert finish(tool, ready, "Another message") == 2
    assert "already pushed" in capsys.readouterr().err and state(ready)["pushed"]["batch"]["commit"]


def test_a_file_name_cannot_fake_a_line_of_the_batch(tool, ready, capsys):
    save(ready, {"x\nDIGEST sha256:fake": b"x"}, "odd name")
    assert finish(tool, ready) == 0
    assert digest(capsys.readouterr().out) != "sha256:fake"


# ---- finish again ----------------------------------------------------------------------------------------------------


def test_a_second_finish_repeats_the_batch_and_a_changed_one_replaces_it(book, tool, ready, capsys):
    assert finish(tool, ready) == 0
    first = capsys.readouterr().out
    assert finish(tool, ready) == 0
    assert capsys.readouterr().out == first
    save(ready, {"app.py": b"print('three')\n"}, "more")
    assert push(tool, ready, digest(first)) == 2                        # what was shown is no longer what is there
    assert "changed since finish" in capsys.readouterr().err
    assert finish(tool, ready) == 0
    second = capsys.readouterr().out
    assert digest(second) != digest(first)
    assert push(tool, ready, digest(second)) == 0
    found, (_kuri, doc) = book.files()
    assert found == {**WANT, "app.py": b"print('three')\n", **records(ready)}
    assert doc["parents"] == [state(ready)["base_commit"]]              # still ONE commit on the base


def test_a_finish_that_died_half_way_is_repaired_by_the_next(book, tool, ready, capsys, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("killed")
    with monkeypatch.context() as m:
        m.setattr(KilaiLocal, "commit", boom)
        with pytest.raises(RuntimeError):
            finish(tool, ready)
    assert finish(tool, ready) == 0
    assert push(tool, ready, digest(capsys.readouterr().out)) == 0
    assert book.files()[0] == {**WANT, **records(ready)}


# ---- push refuses ----------------------------------------------------------------------------------------------------


def test_a_digest_that_does_not_match_is_refused(book, tool, ready, capsys):
    assert push(tool, ready, "sha256:any") == 2
    assert "no batch yet" in capsys.readouterr().err
    assert finish(tool, ready) == 0
    before = book.root
    assert push(tool, ready, "sha256:" + "0" * 64) == 2
    assert "not this batch's" in capsys.readouterr().err and book.root == before


def test_a_moved_book_is_refused_and_left_as_it_is(book, tool, ready, capsys):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    book.write({"theirs.txt": b"theirs\n"})
    moved = book.root
    for command in (lambda: push(tool, ready, d), lambda: finish(tool, ready)):
        assert command() == 2
        assert "the book moved since `start`" in capsys.readouterr().err
    assert book.root == moved and "theirs.txt" in book.files()[0] and "new/deep.py" not in book.files()[0]


def test_a_book_that_moves_inside_the_push_is_refused_by_the_chain_and_not_merged(book, tool, ready, capsys,
                                                                                  monkeypatch):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    real = KilaiLocal._sync_out

    def race(self, n):
        real(self, n)
        if "theirs.txt" not in str(_leaves(book)):
            book.write({"theirs.txt": b"theirs\n"})

    monkeypatch.setattr(KilaiLocal, "_sync_out", race)
    assert push(tool, ready, d) == 2
    assert "the book moved" in capsys.readouterr().err
    found = book.files()[0]
    assert "theirs.txt" in found and "new/deep.py" not in found


def test_the_printed_way_names_the_same_seat_and_quotes_paths(tool):
    text = tool.bring_in("/x/my work", {"deployment": "demo", "identity": "me", "vault": "/v a", "no_relay": True,
                                        "book": "BK", "channel": 1, "git_base": "abc"})
    assert "--deployment demo --identity me --vault '/v a' --no-relay --book BK" in text
    assert "git -C '/x/my work' diff" in text


def test_the_printed_way_to_bring_changes_in_works(book, tool, ready, tmp_path, capsys):
    sh(ready, "config", "diff.noprefix", "true")                        # a person's settings that break a plain diff
    subprocess.run(["git", "config", "--global", "apply.whitespace", "error"], check=True)      # and a plain apply
    save(ready, {"app.py": b"print('two')\n", "new/deep.py": b"N = 1  \n"}, "trailing spaces")
    book.write({"theirs.txt": b"theirs\n", "lib/empty.py": b"filled\n"})
    assert finish(tool, ready) == 2
    steps = capsys.readouterr().err
    again = tmp_path / "again"
    assert start(tool, again) == 0
    for n in ("2.", "3."):
        line = next(l.strip()[3:] for l in steps.splitlines() if l.strip().startswith(n))
        subprocess.run(line.replace("<new dir>", str(again)), shell=True, check=True, capture_output=True)
    save(again, {BUILD: records(again)[BUILD]}, "carried over")
    capsys.readouterr()
    assert finish(tool, again) == 0
    assert push(tool, again, digest(capsys.readouterr().out)) == 0
    assert book.files()[0] == {**WANT, "theirs.txt": b"theirs\n", "lib/empty.py": b"filled\n",
                               "new/deep.py": b"N = 1  \n", **records(again)}


# ---- no known outcome ------------------------------------------------------------------------------------------------


COMMIT = "channel_custodian_metadata_updated"                # the one chain call of a push that can land it


def _answer_lost(book, monkeypatch, *, lands):
    """The signed call of the next push goes out and no answer comes back, whether it landed or not; later ones work.
    It fails at the chain and not at the anchor, because what was SENT is what the tool has to judge."""
    real, calls = book.chain.submit_extrinsic, []

    def submit(ext, **k):
        if ext["call"]["fn"] != COMMIT:
            return real(ext, **k)
        calls.append(1)
        if len(calls) == 1:
            if lands:
                real(ext, **k)
            raise TimeoutError("read timed out")
        return real(ext, **k)

    monkeypatch.setattr(book.chain, "submit_extrinsic", submit)
    return calls


def test_a_push_that_timed_out_but_landed_is_only_read_back(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    calls = _answer_lost(book, monkeypatch, lands=True)
    assert push(tool, ready, d) == tool.UNKNOWN
    err = capsys.readouterr().err
    assert "DO NOT RETRY" in err and "Read channel 1 first" in err and len(calls) == 1
    assert push(tool, ready, d) == 0
    assert "nothing was pushed again" in capsys.readouterr().out and len(calls) == 1
    assert book.files()[0] == {**WANT, **records(ready)}
    head = book.stack.mnembook.channel_commit_head(CID)                 # the object the lost answer kept from the book
    assert json.loads(book.stack.book_store("BK").get(head))["root_kuri"] == book.root
    book.write({"theirs.txt": b"x"})                                    # and the next writer can build on it


def test_the_index_is_brought_up_to_date_by_whichever_run_learns_that_it_landed(book, tool, ready, capsys,
                                                                                monkeypatch):
    synced = []
    monkeypatch.setattr(sys.modules["mnem_core.ops.kilai"], "_sync_projection",
                        lambda kl, signer, res: synced.append((res.kind, res.origin_root, res.commit_kuri)))
    monkeypatch.setattr(tool._kilai(), "_sync_projection", sys.modules["mnem_core.ops.kilai"]._sync_projection)
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    _answer_lost(book, monkeypatch, lands=True)
    assert push(tool, ready, d) == tool.UNKNOWN and synced == []
    assert push(tool, ready, d) == 0
    assert synced == [("fast_forward", book.root, book.stack.mnembook.channel_commit_head(CID))]
    book.write({"theirs.txt": b"x"})                                    # a later writer's index is not ours to replace
    assert push(tool, ready, d) == 0 and len(synced) == 1


@pytest.mark.parametrize("settle_says", [None, ""])                     # told by the push itself, and by the read-back
def test_a_commit_object_the_book_lacks_is_not_reported_as_success(book, tool, ready, capsys, monkeypatch,
                                                                   settle_says):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    _answer_lost(book, monkeypatch, lands=True)
    assert push(tool, ready, d) == tool.UNKNOWN
    real = tool.commit_objects
    monkeypatch.setattr(tool, "commit_objects", lambda *a, ship: (
        settle_says if ship and settle_says is not None else real(*a, ship=False)))
    assert push(tool, ready, d) == tool.LANDED_UNCHECKED
    err = capsys.readouterr().err
    assert "THE PUSH LANDED" in err and "store does not hold it" in err
    monkeypatch.setattr(tool, "commit_objects", real)
    assert push(tool, ready, d) == 0


def test_new_work_after_a_lost_answer_does_not_hide_that_it_landed(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    _answer_lost(book, monkeypatch, lands=True)
    assert push(tool, ready, d) == tool.UNKNOWN
    save(ready, {"app.py": b"more\n"}, "more")
    capsys.readouterr()
    assert finish(tool, ready) == tool.LANDED_UNCHECKED
    err = capsys.readouterr().err
    assert "LANDED" in err and f"--digest {d}" in err and "Nothing was pushed" not in err
    assert push(tool, ready, d) == 0                                    # settled although `main` has moved on
    out = capsys.readouterr().out
    assert f"matches git commit {state(ready)['pushed']['batch']['git_head']}" in out
    assert "NOT SENT: the local main has changed" in out                # and what it did not send is said
    assert finish(tool, ready) == 2
    assert "already pushed" in capsys.readouterr().err


def test_an_open_question_and_new_work_have_a_way_out(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    _answer_lost(book, monkeypatch, lands=False)
    assert push(tool, ready, d) == tool.UNKNOWN
    save(ready, {"app.py": b"more\n"}, "more")
    capsys.readouterr()
    assert push(tool, ready, d) == tool.UNKNOWN
    assert push(tool, ready, d, "--after-unknown") == 2
    assert "Run finish again with --after-unknown" in capsys.readouterr().err
    assert finish(tool, ready) == tool.UNKNOWN
    assert finish(tool, ready, "Demo build", "--after-unknown") == 0
    out = capsys.readouterr().out
    assert push(tool, ready, digest(out)) == tool.UNKNOWN               # the replacement asks the same question once
    assert push(tool, ready, digest(out), "--after-unknown") == 0
    assert book.files()[0]["app.py"] == b"more\n"


def _lost(book, monkeypatch, how_many):
    """The signed calls of the next `how_many` pushes go out and hang; each is returned as a call that makes it reach
    the chain late."""
    real, late, calls = book.chain.submit_extrinsic, [], []

    def arrive(ext, k):
        book.chain.locked_by[CID] = ext["by"]
        assert real(ext, **k).is_success
        book.chain.locked_by[CID] = None

    def submit(ext, **k):
        if ext["call"]["fn"] == COMMIT:
            calls.append(1)
            if len(calls) <= how_many:
                late.append(lambda: arrive(ext, k))
                raise TimeoutError("read timed out")
        return real(ext, **k)

    monkeypatch.setattr(book.chain, "submit_extrinsic", submit)
    return late


def _replaced(tool, ready, capsys):
    save(ready, {"app.py": b"more\n"}, "more")
    capsys.readouterr()
    assert finish(tool, ready, "Demo build", "--after-unknown") == 0
    return digest(capsys.readouterr().out)


def test_every_unanswered_push_is_remembered(book, tool, ready, capsys, monkeypatch):
    """Two in a row without an answer, and it is the FIRST that lands."""
    assert finish(tool, ready) == 0
    first = digest(capsys.readouterr().out)
    late = _lost(book, monkeypatch, 2)
    assert push(tool, ready, first) == tool.UNKNOWN
    second = _replaced(tool, ready, capsys)
    assert push(tool, ready, second, "--after-unknown") == tool.UNKNOWN and len(late) == 2
    late[0]()
    capsys.readouterr()
    assert finish(tool, ready) == tool.LANDED_UNCHECKED
    assert f"--digest {first}" in capsys.readouterr().err
    assert push(tool, ready, second) == tool.LANDED_UNCHECKED           # completed, and the newer one said to be unsent
    err = capsys.readouterr().err
    assert "no other batch was sent" in err and "Nothing was" not in err
    assert finish(tool, ready) == 2                                     # the newer batch is not the one that landed
    out = capsys.readouterr()
    assert "already on the chain" not in out.out and "already pushed" in out.err
    assert push(tool, ready, first) == 0
    book.write({"theirs.txt": b"x"})                                    # its commit object reached the book


@pytest.mark.parametrize("flag", [[], ["--after-unknown"]])
def test_a_push_that_lands_while_the_next_run_works_is_not_called_a_moved_book(book, tool, ready, capsys, monkeypatch,
                                                                             flag):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    late = _lost(book, monkeypatch, 1)
    assert push(tool, ready, d) == tool.UNKNOWN
    real = tool.make_batch

    def slowly(*a):
        batch = real(*a)
        late.pop()()
        return batch

    monkeypatch.setattr(tool, "make_batch", slowly)
    capsys.readouterr()
    assert push(tool, ready, d, *flag) == 0
    assert "has just reached the book" in capsys.readouterr().out and "started" not in state(ready)


def test_finish_after_a_complete_push_says_it_is_on_the_chain(book, tool, ready, capsys):
    assert finish(tool, ready) == 0
    assert push(tool, ready, digest(capsys.readouterr().out)) == 0
    capsys.readouterr()
    assert finish(tool, ready) == 0
    assert "This batch is already on the chain." in capsys.readouterr().out


def test_a_failed_read_after_the_chain_refused_forgets_nothing(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    first = digest(capsys.readouterr().out)
    late = _lost(book, monkeypatch, 1)
    assert push(tool, ready, first) == tool.UNKNOWN
    second = _replaced(tool, ready, capsys)
    sync, landed, asked = KilaiLocal._sync_out, tool._landed, []
    monkeypatch.setattr(KilaiLocal, "_sync_out", lambda self, n: (sync(self, n), late.pop()() if late else None))

    def read(*a):
        asked.append(1)
        if len(asked) == 2:
            raise ConnectionError("reset")
        return landed(*a)

    monkeypatch.setattr(tool, "_landed", read)
    with pytest.raises(ConnectionError):
        push(tool, ready, second, "--after-unknown")
    assert push(tool, ready, first) == 0


def test_a_replacement_that_died_does_not_block_a_push_that_landed(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    late = _lost(book, monkeypatch, 1)
    assert push(tool, ready, d) == tool.UNKNOWN
    save(ready, {"app.py": b"more\n"}, "more")
    with monkeypatch.context() as m:
        m.setattr(KilaiLocal, "commit", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("killed")))
        with pytest.raises(RuntimeError):
            finish(tool, ready, "Demo build", "--after-unknown")
    late[0]()
    capsys.readouterr()
    assert finish(tool, ready) == tool.LANDED_UNCHECKED
    assert f"--digest {d}" in capsys.readouterr().err
    assert push(tool, ready, d) == 0


@pytest.mark.parametrize("lands", [False, True])
def test_the_same_finish_after_a_lost_answer_does_not_call_it_unsigned(book, tool, ready, capsys, monkeypatch, lands):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    _answer_lost(book, monkeypatch, lands=lands)
    assert push(tool, ready, d) == tool.UNKNOWN
    capsys.readouterr()
    assert finish(tool, ready) == (tool.LANDED_UNCHECKED if lands else tool.UNKNOWN)
    out = capsys.readouterr()
    assert "Nothing is signed" not in out.out and ("This completes it" if lands else "ended without") in out.err
    assert push(tool, ready, d, *([] if lands else ["--after-unknown"])) == 0


@pytest.mark.parametrize("status", [404, 403])
def test_a_store_that_answers_with_a_bare_http_status_is_understood(book, tool, ready, capsys, monkeypatch, status):
    """The gateway says "no such object" with an HTTP error of its own, not with the store's exception."""
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    _answer_lost(book, monkeypatch, lands=True)
    assert push(tool, ready, d) == tool.UNKNOWN
    real = book.stack.book_store

    def gateway(uuid):
        store = real(uuid)
        get = store.get

        def answer(kuri, *a, **k):
            if not store.has(kuri):
                raise urllib.error.HTTPError("http://gateway", status, "no", None, None)
            return get(kuri, *a, **k)

        monkeypatch.setattr(store, "get", answer)
        return store

    monkeypatch.setattr(book.stack, "book_store", gateway)
    assert push(tool, ready, d) == 0
    assert real("BK").has(book.stack.mnembook.channel_commit_head(CID))


@pytest.mark.parametrize("replaced", [False, True])
def test_a_first_push_that_lands_during_the_second_is_told_as_landed(book, tool, ready, capsys, monkeypatch, replaced):
    """The slow write arrives after the person was sure it had not."""
    flips = book.flips()
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    late = _lost(book, monkeypatch, 1)
    assert push(tool, ready, d) == tool.UNKNOWN
    first_commit = state(ready)["finish"]["commit"]
    if replaced:
        save(ready, {"app.py": b"more\n"}, "more")
        capsys.readouterr()
        assert finish(tool, ready, "Demo build", "--after-unknown") == 0
        d = digest(capsys.readouterr().out)
    capsys.readouterr()
    submit = book.chain.submit_extrinsic

    def meanwhile(ext, **k):                                            # it arrives just before the second one
        if ext["call"]["fn"] == COMMIT and late:
            late.pop()()
            book.chain.locked_by[CID] = ext["by"]
        return submit(ext, **k)

    monkeypatch.setattr(book.chain, "submit_extrinsic", meanwhile)
    rc = push(tool, ready, d, "--after-unknown")
    out = capsys.readouterr()
    if replaced:
        assert rc == tool.LANDED_UNCHECKED and "batch that LANDED" in out.err and first_commit in out.err
        assert state(ready)["pushed"]["batch"]["commit"] == first_commit and "started" not in state(ready)
        assert book.files()[0]["app.py"] == b"print('two')\n"
    else:
        assert rc == 0 and "nothing was pushed twice" in out.out and out.err == "" and book.flips() == flips + 1


def test_a_push_that_timed_out_and_did_not_land_waits_for_a_person(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d, before = digest(capsys.readouterr().out), book.root
    calls = _answer_lost(book, monkeypatch, lands=False)
    assert push(tool, ready, d) == tool.UNKNOWN
    assert push(tool, ready, d) == tool.UNKNOWN
    assert "--after-unknown" in capsys.readouterr().err and len(calls) == 1 and book.root == before
    save(ready, {"app.py": b"changed\n"}, "more")                       # no new batch over an open question either
    assert finish(tool, ready) == tool.UNKNOWN
    sh(ready, "reset", "-q", "--hard", "HEAD~1")
    assert push(tool, ready, d, "--after-unknown") == 0
    assert "started" not in state(ready)


def test_an_upload_that_fails_signs_nothing_and_can_be_run_again(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d, before = digest(capsys.readouterr().out), book.root
    with monkeypatch.context() as m:
        m.setattr(KilaiLocal, "_sync_out", lambda *_a: (_ for _ in ()).throw(ConnectionError("reset")))
        assert push(tool, ready, d) == 2
    assert "stopped before it was signed" in capsys.readouterr().err and book.root == before
    assert push(tool, ready, d) == 0


def test_a_landed_push_is_never_sent_twice_even_after_someone_wrote_on_top(book, tool, ready, capsys):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    assert push(tool, ready, d) == 0
    book.write({"theirs.txt": b"later\n"})
    flips = book.flips()
    assert push(tool, ready, d) == 0
    assert "nothing was pushed again" in capsys.readouterr().out and book.flips() == flips
    save(ready, {"app.py": b"next build\n"}, "next")
    assert finish(tool, ready) == 2
    assert "already pushed" in capsys.readouterr().err


def test_a_read_back_that_does_not_match_says_so(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    real = tool.differences
    monkeypatch.setattr(tool, "differences", lambda kl, ref, folder, commit: (
        ["different bytes: app.py"] if "readback" in kl.check_dir else real(kl, ref, folder, commit)))
    assert push(tool, ready, d) == tool.LANDED_UNCHECKED
    err = capsys.readouterr().err
    assert "THE PUSH LANDED" in err and "different bytes: app.py" in err


# ---- what the person matches against the target card -----------------------------------------------------------------


def test_the_header_names_the_whole_target_and_the_digest_covers_it(book, tool, ready, capsys, monkeypatch):
    address = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    book.chain.actants[CID].add(address)
    monkeypatch.setattr(Signer, "ss58_address", address)
    seen = []
    real = tool.print_batch
    monkeypatch.setattr(tool, "print_batch", lambda b, *a: seen.append(b) or real(b, *a))
    assert finish(tool, ready) == 0
    header = capsys.readouterr().out.split("FILES:")[0].splitlines()
    for line in (f"  signs        {address}", "  archive      demo", "  chain        genesis 0xGENESIS_FAKE",
                 f"  channel      {CID}", "  book         BK"):
        assert line in header
    for field in ("signer", "deployment", "genesis", "channel", "book"):
        assert tool.digest_of({**seen[0], field: "other"}) != tool.digest_of(seen[0]), field
    files = {f["path"]: f for f in seen[0]["files"]}                    # and every file: its name, change and bytes
    want = {**{p: ("added", b) for p, b in {**records(ready), "new/deep.py": b"N = 1\n",
                                           "lib/tools.py": FILES["lib/util.py"]}.items()},
            "app.py": ("modified", b"print('two')\n"), "old.txt": ("removed", None), "lib/util.py": ("removed", None)}
    assert {p: (f["change"], f["sha256"]) for p, f in files.items()} == {
        p: (change, data and hashlib.sha256(data).hexdigest()) for p, (change, data) in want.items()}
    for path in files:
        other = [dict(f, sha256="other") if f["path"] == path else f for f in seen[0]["files"]]
        assert tool.digest_of({**seen[0], "files": other}) != tool.digest_of(seen[0]), path


def test_another_chain_behind_the_same_deployment_is_refused(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d, before = digest(capsys.readouterr().out), book.root
    monkeypatch.setattr(book.chain, "get_block_hash", lambda block_id: "0xANOTHER")
    for command in (lambda: finish(tool, ready), lambda: push(tool, ready, d)):
        assert command() == 2
        assert "another chain" in capsys.readouterr().err
    assert book.root == before


# ---- keys ------------------------------------------------------------------------------------------------------------


def test_the_seed_reaches_no_output_no_file_and_no_git_process(book, tool, tmp_path, capsys, monkeypatch):
    """In all three commands: dropped by the tool itself, and kept (with the relay's token) from every git process."""
    book.init()
    seen = []
    real = subprocess.run
    d = tmp_path / "work"
    out = ""

    def command(*argv):
        nonlocal out
        seen.clear()
        with monkeypatch.context() as m:
            m.setattr(subprocess, "run", lambda *a, **k: seen.append(k.get("env")) or real(*a, **k))
            m.setenv("MNEM_OPERATOR_MNEMONIC", SEED)
            m.setenv("MNEM_RELAY_TOKEN", "token-" + SEED)
            assert tool.main(["--bound", *argv]) == 0
            assert "MNEM_OPERATOR_MNEMONIC" not in os.environ
        assert seen and all(env is not None and not any(k.startswith("MNEM_") for k in env) for env in seen)
        said = capsys.readouterr()
        out += said.out + said.err
        return said.out

    command("start", "--deployment", "demo", "--book", "BK", "--channel", "1", "--to", str(d))
    save(d, records(d), "work")
    batch = command("finish", "--to", str(d), "--plan", PLAN, "--build", BUILD, "-m", "Demo")
    command("push", "--to", str(d), "--digest", digest(batch))
    assert SEED not in out
    for folder, _dirs, files in os.walk(tmp_path):
        for f in files:
            with open(os.path.join(folder, f), "rb") as fh:
                assert SEED.encode() not in fh.read()


def test_an_inherited_git_dir_does_not_redirect_the_tool(book, tool, ready, tmp_path, capsys, monkeypatch):
    """As when the tool is run from inside a git hook or alias of another repository."""
    other = tmp_path / "other-repo"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    assert finish(tool, ready) == 0
    assert "FILES: 4 added, 1 modified, 2 removed" in capsys.readouterr().out


def test_no_hook_of_the_person_runs_under_the_tool(book, tool, tmp_path, capsys):
    """A hook can read the environment its parent was started with, and that one held the seed."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in ("pre-commit", "post-commit", "post-index-change", "reference-transaction"):
        (hooks / name).write_text(f"#!/bin/sh\necho {name} >> {tmp_path}/hooks-ran\n")
        (hooks / name).chmod(0o755)
    subprocess.run(["git", "config", "--global", "core.hooksPath", str(hooks)], check=True)
    book.init()
    d = tmp_path / "work"
    assert start(tool, d) == 0
    assert not (tmp_path / "hooks-ran").exists()
    save(d, records(d))
    assert (tmp_path / "hooks-ran").exists()                            # the person's own git still runs them
    (tmp_path / "hooks-ran").unlink()
    assert finish(tool, d) == 0
    assert push(tool, d, digest(capsys.readouterr().out)) == 0
    assert not (tmp_path / "hooks-ran").exists()


def test_the_seat_is_bound_by_kilai_as_operator(tool, work, monkeypatch):
    calls = []
    monkeypatch.setattr(tool.subprocess, "call", lambda cmd, **_k: calls.append(cmd) or 0)
    args = ["start", "--deployment", "demo", "--identity", "me", "--no-relay", "--book", "BK", "--channel", "1",
            "--to", "x"]
    assert tool.main(args) == 0
    monkeypatch.undo()
    cmd = calls[0]
    assert cmd[1].endswith("ops/kilai-as-operator.py") and cmd[-len(args) - 4:-len(args) - 1] == [
        "--", "--bound", "--stop-note"] and cmd[-len(args):] == args
    assert cmd[2:4] == ["--toolchain", _REPO]           # named, so $MNEM_TOOLCHAIN cannot have another one judged clean
    assert cmd[4:9] == ["--deployment", "demo", "--identity", "me", "--no-relay"]
    a = tool.build_parser().parse_args(["push", "--to", str(work), "--digest", "d"])
    assert tool.as_operator(a, ["push"], "note")[4:6] == ["--deployment", "demo"]    # as start recorded it


# ---- names the disk treats as one ------------------------------------------------------------------------------------


@pytest.fixture
def one_case(tmp_path):
    (tmp_path / "Case").write_text("x")
    if not (tmp_path / "case").exists():
        pytest.skip("this disk tells Util.py from util.py, so git sees the rename itself")


def _run_advice(text):
    for line in text.splitlines():
        if line.startswith("  git -C "):
            subprocess.run(line.strip(), shell=True, check=True, capture_output=True)


@pytest.mark.parametrize("old, new", [("lib/tools.py", "lib/Tools.py"), ("new", "New"),
                                      ("caf\u00e9.txt", "cafe\u0301.txt")])
def test_a_rename_git_cannot_see_is_refused_and_the_advice_works(book, tool, ready, capsys, one_case, old, new):
    save(ready, {"caf\u00e9.txt": b"x"}, "a name with an accent")
    os.rename(ready / old, ready / new)
    sh(ready, "add", "-A")
    if old.isascii():
        assert sh(ready, "status", "--porcelain") == ""                 # git is blind to it
    else:
        sh(ready, "commit", "-q", "-m", "git holds both names now, the disk one")
    assert finish(tool, ready) == 2
    err = capsys.readouterr().err
    was, now = (old, new) if old != "new" else ("new/deep.py", "New/deep.py")
    assert tool.show(was) in err and tool.show(now) in err
    _run_advice(err)
    sh(ready, "commit", "-q", "-m", "rename")
    assert finish(tool, ready) == 0
    assert push(tool, ready, digest(capsys.readouterr().out)) == 0
    assert now in state(ready)["pushed"]["batch"]["message"] or any(
        f["path"] == now for f in state(ready)["pushed"]["batch"]["files"])


def test_a_rename_lost_in_another_worktree_is_pointed_out(tool, ready, tmp_path, capsys, one_case):
    sh(ready, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"), "main")
    os.rename(tmp_path / "side" / "app.py", tmp_path / "side" / "App.py")
    assert finish(tool, ready) == 0
    out = capsys.readouterr().out
    assert "WARNING: 1 file(s) in the worktree" in out and "App.py" in out


def test_start_refuses_a_book_with_two_names_this_disk_treats_as_one(book, tool, tmp_path, capsys, one_case):
    book.init({"lib/util.py": b"one\n", "lib/Util.py": b"two\n"})
    try:
        assert start(tool, tmp_path / "work") == 2
        assert "util.py" in capsys.readouterr().err.lower()
    except Exception as e:  # noqa: BLE001 — kilai's own checkout may refuse first, by name
        assert "util.py" in str(e).lower()
    assert not (tmp_path / "work").exists() and not os.path.exists(f"{tmp_path / 'work'}.kilai")


# ---- the guards ------------------------------------------------------------------------------------------------------


def test_what_is_staged_is_compared_with_git(book, tool, ready, capsys, monkeypatch):
    real, before = KilaiLocal.file_many, book.root
    for change, says in ((lambda items: [dict(i, data=b"other") if i["path"] == "app.py" else i for i in items],
                          "different bytes: app.py"),
                         (lambda items: [i for i in items if i["path"] != "app.py"], "not what git says changed")):
        with monkeypatch.context() as m:
            m.setattr(KilaiLocal, "file_many", lambda self, b, items, **k: real(self, b, change(items), **k))
            assert finish(tool, ready, f"Message {says}") == 2
        assert says in capsys.readouterr().err
    assert book.root == before


def test_a_clone_that_changed_since_finish_is_refused(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d, before = digest(capsys.readouterr().out), book.root
    with monkeypatch.context() as m:                                    # another finish that got as far as committing
        m.setattr(tool, "save_state", lambda *a: (_ for _ in ()).throw(RuntimeError("killed")))
        with pytest.raises(RuntimeError):
            finish(tool, ready, "Another message")
    assert push(tool, ready, d) == 2
    assert "clone changed since finish" in capsys.readouterr().err and book.root == before


@pytest.mark.parametrize("where, field, says", [
    ("batch", "message", "commit's message"), ("batch", "base_commit", "commit's parents"),
    ("batch", "links", "commit's graph"), ("finish", "plan_address", "the plan link"),
    ("finish", "build_address", "the build link")])
def test_the_read_back_compares_everything_that_was_shown(book, tool, ready, capsys, monkeypatch, where, field, says):
    """The other side of each comparison is changed, since the book holds what was pushed."""
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    real = tool.read_back
    other = [{"other": "x"}] if field == "links" else "other"
    monkeypatch.setattr(tool, "read_back", lambda folder, st, sent, signer: real(
        folder, st, {**sent, where: {**sent[where], field: other}}, signer))
    assert push(tool, ready, d) == tool.LANDED_UNCHECKED
    lines = [l for l in capsys.readouterr().err.splitlines() if l.startswith("  the ")]
    assert len(lines) == 1 and says in lines[0]


def test_a_second_finish_or_push_at_the_same_time_is_refused(book, tool, ready, capsys):
    assert finish(tool, ready) == 0
    d, before = digest(capsys.readouterr().out), book.root
    with tool._locked(state(ready)["clone"]):
        for command in (lambda: finish(tool, ready), lambda: push(tool, ready, d)):
            assert command() == 2
            assert "another finish or push is running" in capsys.readouterr().err
    assert book.root == before


def test_a_book_on_another_channel_is_refused(book, tool, tmp_path, capsys):
    book.init()
    book.chain.book_uuid_to_channel["BK"] = 7
    assert start(tool, tmp_path / "work") == 2
    assert "is on channel 7, not 1" in capsys.readouterr().err


def test_another_signer_gets_a_batch_of_their_own(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    first = capsys.readouterr().out
    book.chain.actants[CID].add("someone-else")
    monkeypatch.setattr(Signer, "ss58_address", "someone-else")
    assert finish(tool, ready) == 0
    second = capsys.readouterr().out
    assert digest(first) != digest(second) and "signs        someone-else" in second
    assert push(tool, ready, digest(second)) == 0
    assert book.files()[1][1]["author"]["address"] == "someone-else"    # the commit too, not only the header


def test_a_main_that_left_its_base_is_refused(tool, ready, capsys):
    sh(ready, "checkout", "-q", "--orphan", "fresh")
    sh(ready, "commit", "-q", "-m", "no history")
    sh(ready, "branch", "-M", "fresh", "main")
    assert finish(tool, ready) == 2
    assert "no longer descends from the base" in capsys.readouterr().err


@pytest.mark.parametrize("earlier", [False, True])
def test_a_push_the_lock_turned_away_keeps_only_the_earlier_question(book, tool, ready, capsys, monkeypatch, earlier):
    monkeypatch.setattr(KilaiLocal, "_sleep", lambda *_a: None, raising=False)
    monkeypatch.setattr("time.sleep", lambda *_a: None)
    assert finish(tool, ready) == 0
    d, flag = digest(capsys.readouterr().out), []
    if earlier:
        _lost(book, monkeypatch, 1)
        assert push(tool, ready, d) == tool.UNKNOWN
        d, flag = _replaced(tool, ready, capsys), ["--after-unknown"]
    was = state(ready).get("started") or []
    book.chain.locked_by[CID] = "another"
    assert push(tool, ready, d, *flag) == 2
    assert "commit lock" in capsys.readouterr().err
    assert (state(ready).get("started") or []) == was and len(was) == int(earlier)


# ---- what the chain and its relay may answer -------------------------------------------------------------------------


@pytest.mark.parametrize("refused_by_chain", [False, True])
def test_a_relay_that_lags_behind_our_own_push_is_not_a_moved_book(book, tool, ready, capsys, monkeypatch,
                                                                   refused_by_chain):
    """The push lands; every reading still shows the old root. With `refused_by_chain` the call is delivered twice, and
    the answer is the second one's: Mismatch, about our own write."""
    assert finish(tool, ready) == 0
    d, base = digest(capsys.readouterr().out), book.root
    client, real = type(book.stack.mnembook), book.chain.submit_extrinsic
    reads, behind = client.channel_custodian_metadata, []

    def submit(ext, **k):
        out = real(ext, **k)
        if ext["call"]["fn"] == COMMIT and not behind:
            behind.append(1)
            if refused_by_chain:
                book.chain.locked_by[CID] = ext["by"]
                return real(ext, **k)
        return out

    monkeypatch.setattr(book.chain, "submit_extrinsic", submit)
    monkeypatch.setattr(client, "channel_custodian_metadata", lambda self, c: base if behind else reads(self, c))
    monkeypatch.setattr(tool.time, "sleep", lambda _s: behind and not refused_by_chain and behind.pop())
    rc = push(tool, ready, d)
    out = capsys.readouterr()
    if refused_by_chain:
        assert rc == tool.UNKNOWN and "DO NOT RETRY" in out.err and "Nothing was" not in out.err
        assert len(state(ready)["started"]) == 1
        behind.clear()
        book.chain.submit_extrinsic = real
        assert push(tool, ready, d) == 0
    else:
        assert rc == 0                                                  # it waited for the archive to catch up
    assert book.flips() and book.files()[0] == {**WANT, **records(ready)}


def test_a_push_known_to_have_landed_is_not_sent_again_over_an_old_answer(book, tool, ready, capsys, monkeypatch):
    base = book.root
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    assert push(tool, ready, d) == 0
    monkeypatch.setattr(tool.time, "sleep", lambda _s: None)
    client, sent = type(book.stack.mnembook), []
    monkeypatch.setattr(client, "channel_custodian_metadata", lambda *_a: base)
    monkeypatch.setattr(book.chain, "submit_extrinsic", lambda *_a, **_k: sent.append(1))
    capsys.readouterr()
    assert push(tool, ready, d) == tool.LANDED_UNCHECKED and not sent   # it cannot be read back from the old root
    err = capsys.readouterr().err
    assert "THE PUSH LANDED" in err and "DO NOT RETRY" not in err
    save(ready, {"app.py": b"more\n"}, "more")
    assert finish(tool, ready) == 2
    assert "already pushed" in capsys.readouterr().err


def test_a_moved_book_never_says_nothing_was_pushed_over_an_open_question(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d = digest(capsys.readouterr().out)
    _lost(book, monkeypatch, 1)
    assert push(tool, ready, d) == tool.UNKNOWN
    book.write({"theirs.txt": b"x"})
    capsys.readouterr()
    for command in (lambda: finish(tool, ready), lambda: push(tool, ready, d)):
        assert command() == 2
        err = capsys.readouterr().err
        assert "Nothing was pushed" not in err and "did not land, and it no longer can" in err


def _http_error(status):
    from mnembook.client import ChainError
    e = ChainError(f"relay GET /chain/book-channel -> HTTP {status}")
    e.__cause__ = urllib.error.HTTPError("http://relay", status, "no", None, None)
    return e


def test_a_relay_that_cannot_name_a_books_channel_is_a_warning(book, tool, tmp_path, capsys, monkeypatch):
    book.init()
    monkeypatch.setattr(type(book.stack.mnembook), "channel_for_book",
                        lambda *_a: (_ for _ in ()).throw(_http_error(404)))
    assert start(tool, tmp_path / "work") == 0
    assert "WARNING: this archive's relay cannot say which channel" in capsys.readouterr().err
    monkeypatch.setattr(type(book.stack.mnembook), "channel_for_book",
                        lambda *_a: (_ for _ in ()).throw(_http_error(502)))
    with pytest.raises(Exception, match="502"):
        start(tool, tmp_path / "again")


def test_the_push_is_on_disk_before_it_is_sent(book, tool, ready, capsys, monkeypatch):
    assert finish(tool, ready) == 0
    d, order = digest(capsys.readouterr().out), []
    sync, real = os.fsync, book.chain.submit_extrinsic
    monkeypatch.setattr(os, "fsync", lambda fd: order.append("disk") or sync(fd))

    def submit(ext, **k):
        if ext["call"]["fn"] == COMMIT:
            assert state(ready)["started"]
            order.append("sent")
        return real(ext, **k)

    monkeypatch.setattr(book.chain, "submit_extrinsic", submit)
    assert push(tool, ready, d) == 0
    assert order[:order.index("sent")][:2] == ["disk", "disk"]          # the file and its folder


def test_the_build_record_is_shown_and_cannot_fake_a_line(tool, ready, capsys):
    doc = {**json.loads(records(ready)[BUILD]), "tests": [{"suite": "unit", "result": "12 passed, 1 failed"}],
           "failures": ["test_x\nDIGEST sha256:fake\x1b[2K\u202e"], "not_done": "the docs"}
    save(ready, {BUILD: json.dumps(doc).encode()}, "record")
    assert finish(tool, ready) == 0
    out = capsys.readouterr().out
    assert f"BUILD RECORD ({BUILD})" in out and out.index("BUILD RECORD") < out.index("DIGEST sha256")
    for text in ("12 passed, 1 failed", "the docs", "test_x\\nDIGEST", "\\u202e", "\\u001b"):
        assert text in out
    assert "\x1b" not in out and "\u202e" not in out and digest(out) != "sha256:fake"
    save(ready, {BUILD: records(ready)[BUILD].replace(b'{"plan"', b'{"plan": "other", "plan"')}, "a key twice")
    assert finish(tool, ready) == 2
    assert "a key is there twice" in capsys.readouterr().err


# ---- Ctrl-C ----------------------------------------------------------------------------------------------------------


def _stop(*_a, **_k):
    raise KeyboardInterrupt


def test_ctrl_c_says_what_it_left_behind(book, tool, ready, tmp_path, capsys, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(KilaiLocal, "checkout", _stop)
        assert start(tool, tmp_path / "other") == tool.INTERRUPTED
    assert "This run sent nothing" in capsys.readouterr().err
    assert not (tmp_path / "other").exists() and not os.path.exists(f"{tmp_path / 'other'}.kilai")
    assert finish(tool, ready) == 0
    d, before = digest(capsys.readouterr().out), book.root
    with monkeypatch.context() as m:                                    # during the upload
        m.setattr(KilaiLocal, "_sync_out", _stop)
        assert push(tool, ready, d) == tool.INTERRUPTED
    assert book.root == before and not state(ready).get("started")
    with monkeypatch.context() as m:                                    # while waiting for the chain's answer
        m.setattr(book.chain, "submit_extrinsic", lambda ext, **k: (
            _stop() if ext["call"]["fn"] == COMMIT else type(book.chain).submit_extrinsic(book.chain, ext, **k)))
        assert push(tool, ready, d) == tool.UNKNOWN
    assert "stopped by Ctrl-C" in capsys.readouterr().err
    book.chain.locked_by[CID] = None                                    # as it is once the lock expires
    with monkeypatch.context() as m:                                    # while it is read back
        m.setattr(tool, "read_back", _stop)
        assert push(tool, ready, d, "--after-unknown") == tool.LANDED_UNCHECKED
    assert "THE PUSH LANDED" in capsys.readouterr().err
    assert push(tool, ready, d) == 0


# ---- through a relay, as a person runs it: real processes, a real signature, a vault ---------------------------------


class Relay:
    """The chain relay over HTTP, on the fake chain. It checks each signature, and can fail the way relays do."""

    def __init__(self, book):
        from substrateinterface import Keypair
        self.chain, self.posts, self.fail = book.chain, [], {}
        self.stale = None                                               # a root it goes on answering with
        self.reached, self.pressed = threading.Event(), threading.Event()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def answer(self, doc, status=200):
                data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path = self.path.split("?")[0]
                chain = outer.chain
                docs = {"/chain/signing-context": lambda: {"genesis": "0xGENESIS_FAKE"},
                        "/chain/channel-metadata": lambda: {"root_kuri": outer.stale or
                                                            chain.custodian_metadata.get(CID)},
                        "/chain/commit-policy": lambda: {"policy": {"granularity": "AdHoc"}},
                        "/chain/functional-metadata": lambda: {"functional_metadata": None},
                        "/chain/commit-thread": lambda: {"latest_commit_kuri": chain.latest_commit.get(CID),
                                                         "latest_commit_size": chain.latest_commit_size.get(CID, 0)}}
                self.answer(docs[path]() if path in docs else {}, 200 if path in docs else 404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                step = self.path.rsplit("/", 1)[-1]
                outer.posts.append(step)
                payload = json.dumps([body["call"], body["params"], body["address"]], sort_keys=True).encode()
                how = outer.fail.pop(step, None)
                if how == "hang":
                    outer.reached.set()
                    time.sleep(8)
                    return
                if how == "wait for the press":
                    outer.pressed.wait(60)
                if callable(how):
                    how()
                if isinstance(how, int):
                    return self.answer({"detail": "no"}, how)
                if step == "prepare":
                    return self.answer({"payload_hex": "0x" + payload.hex(), "nonce": 0, "era": "00", "tip": 0})
                assert Keypair(ss58_address=body["address"]).verify("0x" + payload.hex(), body["signature"])
                error = outer.commit(body["call"], body["params"], body["address"])
                if how == "lands, then 504":
                    return self.answer({}, 504)
                if how == "lands, then delivers it again":
                    error = outer.commit(body["call"], body["params"], body["address"])
                self.answer({"success": error is None, "error": error, "events": []})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def commit(self, call, params, who):
        """Call 34, which the shared fake chain does not have: the whole commit in one step, on the root's CAS."""
        assert call == "channel_custodian_metadata_updated_with_arikuris", call
        if who not in self.chain.actants[CID]:
            return "CallForbidden"
        if params["from_kuri"] != (self.chain.custodian_metadata.get(CID) or ""):
            return "ChannelCustodianMetadataMismatch"
        self.chain.custodian_metadata[CID] = params["to_kuri"]
        self.chain.latest_commit[CID] = params["commit_kuri"]
        self.chain.latest_commit_size[CID] = int(params.get("commit_size") or 0)
        return None


@pytest.fixture
def relay(book, tmp_path, monkeypatch):
    """A book behind a relay, a vault with a key made for this test, and `run`: the tool as a command."""
    from types import SimpleNamespace

    from content import operator_vault as ov
    from content.keyring import KeyRing
    substrate = pytest.importorskip("substrateinterface")
    book.init()
    words = substrate.Keypair.generate_mnemonic()
    address = substrate.Keypair.create_from_mnemonic(words, ss58_format=42).ss58_address
    book.chain.actants[CID].add(address)
    vault = str(tmp_path / "vault")
    name = ov.init_identity(vault, "demo", label="t", ss58=address, enc_public_hex="ab" * 32)
    keys = os.path.join(vault, "deployments", "demo", "identities", name, "keys")
    os.makedirs(keys, mode=0o700, exist_ok=True)
    with open(os.path.join(keys, "join-keys.json"), "w") as f:
        json.dump({"name": "t", "sr25519_address": address, "sr25519_mnemonic": words, "enc_public_hex": "ab" * 32,
                   "enc_private_hex": "cd" * 32, "profile": {}}, f)
    os.chmod(os.path.join(keys, "join-keys.json"), 0o600)
    KeyRing({"BK": KEY}).save(str(tmp_path / "demo-throwaway-keyring.json"))
    server = Relay(book)
    env = {**os.environ, "MNEM_RELAY_URL": server.url, "MNEM_STORE_DIR": str(tmp_path / "origin" / "store"),
           "MNEM_INDEX_DB": str(tmp_path / "origin-index.db"),
           "MNEM_KEYRING_PATH": str(tmp_path / "demo-throwaway-keyring.json"),
           "PYTHONDONTWRITEBYTECODE": "1"}
    d = tmp_path / "work"
    heard = _tells_when_loading(tmp_path / "tells")

    def run(cmd, *args, stop_at=None, presses=()):
        if cmd == "start":
            args = ("--deployment", "demo", "--vault", vault, "--book", "BK", "--channel", str(CID), *args)
        if cmd == "finish":
            args = ("--plan", PLAN, "--build", BUILD, "-m", "Demo build", *args)
        heard.unlink(missing_ok=True)
        path = os.pathsep.join(filter(None, [str(heard.parent), env.get("PYTHONPATH")]))
        p = subprocess.Popen([sys.executable, TOOL, cmd, "--to", str(d), "--allow-dirty-toolchain", *args],
                             env={**env, "PYTHONPATH": path} if presses else env,
                             cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             start_new_session=True,                    # and Ctrl-C heard, as in a terminal: a test
                             preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))   # run may ignore it
        if stop_at:
            assert server.reached.wait(60)
            os.killpg(p.pid, signal.SIGINT)                             # as a terminal does: to all of them at once
        if presses:                                                     # before this, Python itself answers a press
            _wait_for(heard, p)
        for n, wait in enumerate(presses):
            time.sleep(wait)
            try:
                os.killpg(p.pid, signal.SIGINT)
            except (ProcessLookupError, PermissionError):               # a second press may come after the end
                assert n, "it ended before the first press"
        server.pressed.set()
        out, err = p.communicate(timeout=90)
        assert words not in out + err
        return p.returncode, out, err

    yield SimpleNamespace(run=run, server=server, dir=d, address=address, words=words)
    server.server.shutdown()


def _tells_when_loading(folder):
    """A stand-in for `argparse`, the first module the program imports: it leaves a file, then hands over to the real
    one. The file is there only once the program runs, and so once Ctrl-C is its own to answer."""
    folder.mkdir()
    heard = folder / "loading"
    (folder / "argparse.py").write_text(f"import sys\nopen({str(heard)!r}, 'a').close()\n"
                                        f"sys.path.remove({str(folder)!r})\ndel sys.modules['argparse']\n"
                                        f"import argparse\n")
    return heard


def _wait_for(path, p, seconds=60):
    end = time.monotonic() + seconds
    while not path.exists():
        assert p.poll() is None and time.monotonic() < end, f"it never began to load the program (exit {p.poll()})"
        time.sleep(0.005)


def _ready_over_relay(relay):
    rc, out, err = relay.run("start")
    assert rc == 0, err
    assert "WARNING: this archive's relay cannot say which channel" in err      # it answers 404 to that read
    save(relay.dir, {"app.py": b"print('two')\n", **records(relay.dir)})
    rc, out, err = relay.run("finish")
    assert rc == 0 and f"signs        {relay.address}" in out, err
    return digest(out)


def test_the_whole_loop_over_a_relay_with_a_real_signature(book, relay, tmp_path):
    d = _ready_over_relay(relay)
    relay.server.fail["prepare"] = 401                                  # refused before there was anything to sign
    rc, _out, err = relay.run("push", "--digest", d)
    assert rc == 2 and "stopped before it was signed" in err and not state(relay.dir).get("started"), err
    assert "submit-prepared" not in relay.server.posts
    rc, out, err = relay.run("push", "--digest", d)
    assert rc == 0 and "matches git commit" in out, err
    assert relay.server.posts.count("submit-prepared") == 1
    assert book.files()[0] == {**FILES, "app.py": b"print('two')\n", **records(relay.dir)}
    for folder, _dirs, files in os.walk(tmp_path):
        for f in files:
            if f != "join-keys.json":
                with open(os.path.join(folder, f), "rb") as fh:
                    assert relay.words.encode() not in fh.read(), f


@pytest.mark.parametrize("how", ["lands, then 504", "lands, then delivers it again"])
def test_a_relay_that_loses_the_answer_and_lags(book, relay, how):
    d, base = _ready_over_relay(relay), book.root
    relay.server.fail["submit-prepared"], relay.server.stale = how, base
    for _ in range(2):                                                  # the push, then a look while it still lags
        rc, _out, err = relay.run("push", "--digest", d)
        assert rc == 4 and "Nothing was" not in err, err
    relay.server.stale = None
    rc, out, err = relay.run("push", "--digest", d)
    assert rc == 0 and "nothing was pushed again" in out, err
    assert relay.server.posts.count("submit-prepared") == 1


@pytest.mark.parametrize("step, code, says", [("prepare", 130, "This run sent nothing"),
                                              ("submit-prepared", 4, "stopped by Ctrl-C")])
def test_ctrl_c_in_a_terminal_reaches_the_answer(relay, step, code, says):
    """Three processes get the signal at once; the one that knows must be the one that answers."""
    d = _ready_over_relay(relay)
    relay.server.fail[step] = "hang"
    rc, _out, err = relay.run("push", "--digest", d, stop_at=step)
    assert rc == code and says in err and "Traceback" not in err, err
    assert err.count("STOPPED") == 1, err                                # one answer, not one from each process


@pytest.mark.parametrize("moments", [[(0.0,), (0.1,), (0.25,), (0.45,)], [(0.7,), (1.0,), (1.5,)],
                                     [(0.3, 0.02), (0.6, 0.1), (1.2, 0.3)]])
def test_an_early_press_is_never_lost(book, relay, moments):
    """While the program loads, starts the other processes and opens the clone; the moments count from when it begins to
    load. The relay prepares the call only after the press, so every press here comes before the signed call, however
    fast or slow this machine is. A press while Python itself still starts is not the program's to answer; the one just
    after it, while the program is compiled, has its own test below."""
    d, base = _ready_over_relay(relay), book.root
    for presses in moments:
        relay.server.pressed.clear()
        relay.server.fail["prepare"] = "wait for the press"
        rc, _out, err = relay.run("push", "--digest", d, presses=presses)
        assert rc == 130 and "This run sent nothing" in err and "Traceback" not in err, (presses, rc, err)
        assert err.count("STOPPED") == 1, (presses, err)
    assert "submit-prepared" not in relay.server.posts and book.root == base
    assert not state(relay.dir).get("started")
    relay.server.fail.clear()
    assert relay.run("push", "--digest", d)[0] == 0


@pytest.mark.parametrize("how", ["swallowed", "noted by the parent"])
def test_a_press_python_dropped_still_stops_the_push(book, tool, ready, tmp_path, capsys, monkeypatch, how):
    assert finish(tool, ready) == 0
    d, before = digest(capsys.readouterr().out), book.root
    note, real = tmp_path / "pressed", KilaiLocal._sync_out

    def upload(self, n):
        if how == "swallowed":
            try:
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.1)
            except KeyboardInterrupt:
                pass                                                    # as Python does in an import's callback
        else:
            note.write_text("")
        return real(self, n)

    monkeypatch.setattr(KilaiLocal, "_sync_out", upload)
    rc = bound(tool, ["--stop-note", str(note), "push", "--to", str(ready), "--digest", d])
    assert rc == tool.INTERRUPTED and "This run sent nothing" in capsys.readouterr().err
    assert book.root == before and not state(ready).get("started")


def _press_that_python_drops():
    """The press arrives inside a weakref's callback, as it can during any import. Python cannot raise from there."""
    class Thing:
        pass
    thing = Thing()
    ref = weakref.ref(thing, lambda _ref: os.kill(os.getpid(), signal.SIGINT))
    del thing
    assert ref() is None


@pytest.mark.parametrize("where", ["the bound process", "its parent"])
def test_a_press_python_dropped_is_answered_without_its_traceback(book, tool, ready, capsys, monkeypatch, where):
    assert finish(tool, ready) == 0
    d, before, printed, ran = digest(capsys.readouterr().out), book.root, [], []
    monkeypatch.setattr(sys, "unraisablehook", printed.append)          # Python's own prints a traceback
    monkeypatch.setattr(tool.subprocess, "call", lambda *_a, **_k: ran.append(1) or 0)
    handler, args = signal.getsignal(signal.SIGINT), ["push", "--to", str(ready), "--digest", d]
    target, name = (KilaiLocal, "_sync_out") if where == "the bound process" else (tool, "as_operator")
    real = getattr(target, name)
    monkeypatch.setattr(target, name, lambda *a, **k: (_press_that_python_drops(), real(*a, **k))[1])
    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)        # as in a terminal
        rc = bound(tool, args) if where == "the bound process" else tool.main(args, ends=True)
    finally:
        signal.signal(signal.SIGINT, handler)
    assert rc == tool.INTERRUPTED and "This run sent nothing" in capsys.readouterr().err
    assert not printed and not ran and book.root == before and not state(ready).get("started")


def test_a_press_during_the_parents_own_git_is_a_stop_and_not_a_refusal(tool, ready, capsys, monkeypatch):
    """The press reaches that git too, and kills it: the parent must not judge the folder by its silence."""
    real, handler = tool.load_state, signal.getsignal(signal.SIGINT)
    pressed = []

    def killed(d):
        if not pressed:
            pressed.append(1)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.1)
            raise tool.Refused("was not made by `codebook-dev.py start`")
        return real(d)

    monkeypatch.setattr(tool, "load_state", killed)
    signal.signal(signal.SIGINT, signal.default_int_handler)            # as in a terminal
    try:
        assert tool.main(["push", "--to", str(ready), "--digest", "d"]) == tool.INTERRUPTED
    finally:
        signal.signal(signal.SIGINT, handler)
    assert "This run sent nothing" in capsys.readouterr().err


@pytest.mark.parametrize("ends", [False, True])
def test_no_press_is_heard_once_the_process_only_has_to_end(tool, work, capsys, monkeypatch, ends):
    monkeypatch.setattr(tool.subprocess, "call", lambda *_a, **_k: 0)
    handler = signal.getsignal(signal.SIGINT)
    try:
        assert tool.main(["push", "--to", str(work), "--digest", "d"], ends=ends) == 0
        assert signal.getsignal(signal.SIGINT) == (signal.SIG_IGN if ends else handler)
    finally:
        signal.signal(signal.SIGINT, handler)


def test_a_press_while_the_tool_imports_gets_a_plain_answer(tmp_path):
    (tmp_path / "argparse.py").write_text("import os, signal, time\nos.kill(os.getpid(), signal.SIGINT)\n"
                                          "time.sleep(5)\n")
    p = subprocess.run([sys.executable, TOOL, "--help"], capture_output=True, text=True, cwd=tmp_path,
                       env={**os.environ, "PYTHONPATH": str(tmp_path)},
                       preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    assert p.returncode == 130 and p.stderr.strip() == "STOPPED by Ctrl-C. This run sent nothing."


def test_a_press_while_the_program_is_compiled_gets_a_plain_answer(tmp_path):
    """Python compiles a whole script before it runs a line of it. The press comes at that moment, wherever the program
    is: it must not be in the file that is started, or nothing of ours could answer."""
    code = (f"import os, runpy, signal, sys, time\n"
            f"def compiled(event, args):\n"
            f"    if event == 'compile' and isinstance(args[0], bytes) and b'def cmd_push(' in args[0]:\n"
            f"        print('pressed', flush=True)\n"
            f"        os.kill(os.getpid(), signal.SIGINT)\n"
            f"        time.sleep(5)\n"
            f"sys.addaudithook(compiled)\n"
            f"sys.argv = [{TOOL!r}, '--help']\n"
            f"runpy.run_path({TOOL!r}, run_name='__main__')\n")
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path,
                       env={**os.environ, "PYTHONPYCACHEPREFIX": str(tmp_path / "none")},     # so it is compiled
                       preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    assert p.stdout == "pressed\n", (p.stdout, p.stderr)
    assert p.returncode == 130 and p.stderr.strip() == "STOPPED by Ctrl-C. This run sent nothing."


def test_a_press_inside_an_exec_does_not_replace_the_answer(tmp_path):
    """Python would kill itself with SIGINT at exit, and the answer 130 would arrive as 254."""
    code = (f"import importlib.util, os, signal\n"
            f"spec = importlib.util.spec_from_file_location('t', {PROGRAM!r})\n"
            f"t = importlib.util.module_from_spec(spec); spec.loader.exec_module(t)\n"
            f"signal.signal(signal.SIGINT, t.PRESSED.heard)\n"
            f"try:\n    exec('import time; os.kill(os.getpid(), signal.SIGINT); time.sleep(5)')\n"
            f"except KeyboardInterrupt:\n    print('answered')\n"
            f"t.leave(130)\n")
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path)
    assert (p.returncode, p.stdout) == (130, "answered\n"), p.stderr


@pytest.mark.parametrize("code", [254, -2, 247, -9])
def test_a_child_that_died_of_a_signal_gets_a_documented_answer(tool, ready, capsys, monkeypatch, code):
    path = ready / ".git" / "codebook-dev.json"
    monkeypatch.setattr(tool.subprocess, "call", lambda *_a, **_k: code)
    args = ["push", "--to", str(ready), "--digest", "d"]
    nothing = 130 if code in (254, -2) else 1
    for more, want, says in (({}, nothing, "sent nothing"), ({"started": [{"batch": {"commit": "c"}}]}, 4, "no known"),
                             ({"pushed": {"batch": {"commit": "c"}}}, 5, "LANDED")):
        path.write_text(json.dumps({**state(ready), **more}))
        assert tool.main(args) == want
        assert says in capsys.readouterr().err
    monkeypatch.setattr(tool.subprocess, "call", lambda *_a, **_k: 5)
    assert tool.main(args) == 5 and capsys.readouterr().err == ""       # an answer of its own is handed on as it is


# ---- another writer, at the last moment ------------------------------------------------------------------------------


def test_the_root_is_read_again_just_before_the_push(book, tool, ready, capsys, monkeypatch):
    """Another writer lands while the batch is compared with git: refused before kilai's push even starts."""
    assert finish(tool, ready) == 0
    d, real, pushes = digest(capsys.readouterr().out), tool.make_batch, []
    monkeypatch.setattr(tool, "make_batch", lambda *a: (real(*a), book.write({"theirs.txt": b"x"}))[0])
    push_ff = KilaiLocal.push_fast_forward
    monkeypatch.setattr(KilaiLocal, "push_fast_forward", lambda self, **k: pushes.append(1) or push_ff(self, **k))
    assert push(tool, ready, d) == 2
    assert "the book moved" in capsys.readouterr().err and not pushes
    assert "theirs.txt" in book.files()[0] and "new/deep.py" not in book.files()[0]


def test_another_writer_between_the_check_and_the_signature_wins(book, relay):
    """After every check of ours, and before our signed call: only the chain can catch this one."""
    d = _ready_over_relay(relay)
    relay.server.fail["prepare"] = lambda: book.write({"theirs.txt": b"x"})
    rc, _out, err = relay.run("push", "--digest", d)
    assert rc == 2 and "the book moved" in err and "it did not land" in err and "Nothing was pushed" not in err, err
    assert relay.server.posts.count("submit-prepared") == 1
    found = book.files()[0]
    assert found["theirs.txt"] == b"x" and found["app.py"] == FILES["app.py"]


def test_a_relay_call_this_tool_does_not_know_counts_as_sent(tool):
    from types import SimpleNamespace
    client = SimpleNamespace(_http_post=lambda url, body: {})
    for url, body, counts in (("/chain/prepare", {"call": COMMIT}, False),
                              ("/chain/submit-prepared", {"call": COMMIT}, True),
                              ("/chain/submit-prepared", {"call": "arikuri_added"}, False),
                              ("/chain/submit-many", {"calls": []}, True), ("/chain/submit-raw", b"0x", True)):
        sent = []
        with tool._watched(client, sent):
            client._http_post("http://relay" + url, body)
        assert bool(sent) == counts, url
