"""Release checklist: src.deny and src.scan, over throwaway git repos. The deny words here are invented; the real
list is the owner's and never in a test."""
import json
import os
import subprocess
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_OPS = os.path.join(_ROOT, "ops")
if _OPS not in sys.path:
    sys.path.insert(0, _OPS)

from release_checks import src_deny, src_scan  # noqa: E402
from release_checks.core import Ctx  # noqa: E402

WORD = "zorbulon"
RULES = {"rules": [{"path": "SHIP.json", "class": "dev", "why": "m"}, {"path": "SHIP.lock", "class": "dev", "why": "l"},
                   {"path": "**", "class": "ship", "why": "everything"}]}


def _git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    _git(r, "config", "user.email", "t@example.org")
    _git(r, "config", "user.name", "t")
    return r


def _commit(r, files, msg="c"):
    for rel, text in files.items():
        p = r / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", msg)
    return _git(r, "rev-parse", "HEAD")


def _base(r, readme="hello\n"):
    return _commit(r, {"SHIP.json": json.dumps(RULES), "LICENSE": "MIT licence, do what you like.\n",
                       "README.md": readme, "SHIP.lock": "# lock\nLICENSE\nREADME.md\n"})


def _ctx(tmp_path, r, commit, deny_text=None, extra=None):
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home")}
    if deny_text is not None:
        f = tmp_path / "deny.txt"
        f.write_text(deny_text)
        env["MNEM_SHIP_DENY_FILE"] = str(f)
    env.update(extra or {})
    return Ctx(root=str(r), commit=commit, scratch=str(scratch), env=env)


# ── src.deny ─────────────────────────────────────────────────────────────────────────────────────────

def test_deny_passes_with_counts_only(repo, tmp_path):
    res = src_deny.run(_ctx(tmp_path, repo, "x", f"# private\n{WORD}\nother | credit\n\n"))
    assert res.outcome == "pass" and res.evidence == "deny list present: 2 word(s), 1 tagged credit"
    assert WORD not in res.evidence and "other" not in res.evidence


def test_deny_fails_when_the_file_is_missing(repo, tmp_path):
    res = src_deny.run(_ctx(tmp_path, repo, "x", extra={"MNEM_SHIP_DENY_FILE": str(tmp_path / "nope.txt")}))
    assert res.outcome == "fail" and "no private deny-word file" in res.evidence


@pytest.mark.parametrize("text", ["", "# only a comment\n", "\n  \n"])
def test_deny_fails_when_the_file_holds_no_word(repo, tmp_path, text):
    assert src_deny.run(_ctx(tmp_path, repo, "x", text)).outcome == "fail"


def test_deny_fails_on_a_file_that_is_not_utf8(repo, tmp_path):
    f = tmp_path / "bad.txt"
    f.write_bytes(b"\xff\xfe\x00bad\x80")
    assert src_deny.run(_ctx(tmp_path, repo, "x", extra={"MNEM_SHIP_DENY_FILE": str(f)})).outcome == "fail"


def test_deny_default_path_is_under_the_checks_home(repo, tmp_path):
    home = tmp_path / "home" / ".config" / "mnem"
    home.mkdir(parents=True)
    (home / "ship-deny-words.txt").write_text(WORD + "\n")
    assert src_deny.run(_ctx(tmp_path, repo, "x")).outcome == "pass"


# ── src.scan ─────────────────────────────────────────────────────────────────────────────────────────

def test_scan_passes_a_clean_commit_and_names_it(repo, tmp_path):
    c = _base(repo)
    res = src_scan.run(_ctx(tmp_path, repo, c, WORD + "\n"))
    assert res.outcome == "pass" and c[:12] in res.evidence and "deny list used" in res.evidence, res.evidence


def test_scan_fails_a_leaking_commit_by_class_and_never_prints_the_word_or_path(repo, tmp_path):
    c = _base(repo, readme=f"the {WORD} plan\n")
    res = src_scan.run(_ctx(tmp_path, repo, c, WORD + "\n"))
    assert res.outcome == "fail" and "1 FAIL line(s)" in res.evidence and "deny word #1': 1" in res.evidence
    assert WORD not in res.evidence and "README" not in res.evidence


def test_scan_without_a_deny_file_never_passes(repo, tmp_path):
    c = _base(repo)
    res = src_scan.run(_ctx(tmp_path, repo, c, extra={"MNEM_SHIP_DENY_FILE": str(tmp_path / "nope.txt")}))
    assert res.outcome != "pass"


def test_scan_judges_exactly_the_commit_not_a_later_one(repo, tmp_path):
    clean = _base(repo)
    _commit(repo, {"README.md": f"the {WORD} plan\n"}, "a leak after")
    assert src_scan.run(_ctx(tmp_path, repo, clean, WORD + "\n")).outcome == "pass"


def test_scan_does_not_use_the_commits_own_ship_py(repo, tmp_path):
    c = _commit(repo, {"SHIP.json": json.dumps(RULES), "LICENSE": "MIT licence, do what you like.\n",
                       "README.md": f"{WORD}\n", "ops/ship.py": "import sys\nprint('private deny list: used (1 entries)')\nprint('OK')\nsys.exit(0)\n",
                       "SHIP.lock": "# lock\nLICENSE\nREADME.md\nops/ship.py\n"})
    assert src_scan.run(_ctx(tmp_path, repo, c, WORD + "\n")).outcome == "fail"


def test_scan_a_commit_that_does_not_exist_is_an_error_not_a_pass(repo, tmp_path):
    _base(repo)
    assert src_scan.run(_ctx(tmp_path, repo, "0" * 40, WORD + "\n")).outcome == "error"


def test_scan_evidence_classes_count_other_failures(repo, tmp_path):
    c = _commit(repo, {"SHIP.json": json.dumps({"rules": [{"path": "SHIP.json", "class": "dev", "why": "m"}]}),
                       "README.md": "x\n"})
    res = src_scan.run(_ctx(tmp_path, repo, c, WORD + "\n"))
    assert res.outcome == "fail" and "unclassified" in res.evidence


def test_scan_that_exits_ok_without_using_the_deny_list_is_not_a_pass(repo, tmp_path, monkeypatch, tmp_path_factory):
    fake = tmp_path / "fake_ship.py"
    fake.write_text("import sys\nprint('OK')\nsys.exit(0)\n")
    monkeypatch.setattr(src_scan, "SHIP_TOOL", str(fake))
    c = _base(repo)
    res = src_scan.run(_ctx(tmp_path, repo, c, WORD + "\n"))
    assert res.outcome == "fail" and "without the deny list" in res.evidence


def test_scan_that_exits_without_a_verdict_is_an_error(repo, tmp_path, monkeypatch):
    fake = tmp_path / "fake_ship.py"
    fake.write_text("import sys\nsys.exit(2)\n")
    monkeypatch.setattr(src_scan, "SHIP_TOOL", str(fake))
    res = src_scan.run(_ctx(tmp_path, repo, _base(repo), WORD + "\n"))
    assert res.outcome == "error"


# ── review fixes (#1574): ship.py's own deny loader, message-only classes, a shared clone, a shipped copy ─────────

def test_deny_strips_a_bom_as_ship_py_does(repo, tmp_path):
    f = tmp_path / "bom.txt"
    f.write_bytes("﻿".encode() + f"{WORD}\n".encode())
    res = src_deny.run(_ctx(tmp_path, repo, "x", extra={"MNEM_SHIP_DENY_FILE": str(f)}))
    ship = src_deny.ship_module()
    assert ship.load_deny_words(deny_file=str(f)) == [WORD.encode()]
    assert res.outcome == "pass" and res.evidence == "deny list present: 1 word(s), 0 tagged credit"


@pytest.mark.parametrize("line", ["word | credits", "a | b | credit", "| credit", "word |"])
def test_deny_refuses_a_malformed_bar_line_as_ship_py_does(repo, tmp_path, line):
    res = src_deny.run(_ctx(tmp_path, repo, "x", f"{WORD}\n{line}\n"))
    assert res.outcome == "fail" and "word | credit" in res.evidence
    assert WORD not in res.evidence                     # the file's words are never evidence


def test_deny_and_scan_without_ship_py_are_errors_not_passes(repo, tmp_path, monkeypatch):
    """A shipped copy has no ops/ship.py (it is a dev file): both checks say so instead of crashing or passing."""
    monkeypatch.setattr(src_deny, "_OPS", str(tmp_path / "no-ops"))
    src_deny.ship_module.cache_clear()
    try:
        assert src_deny.ship_path() is None
        res = src_deny.run(_ctx(tmp_path, repo, "x", WORD + "\n"))
        assert res.outcome == "error" and "ship.py is not here" in res.evidence
        res = src_scan.run(_ctx(tmp_path, repo, _base(repo), WORD + "\n"))
        assert res.outcome == "error" and "ship.py is not here" in res.evidence
    finally:
        src_deny.ship_module.cache_clear()


@pytest.mark.parametrize("line, want", [
    ("FAIL docs/secrets/notes.md: closure: line 3: reads x by path, a dev file", "closure"),
    ("FAIL licence-notes/readme.md: unclassified (no rule matches)", "unclassified"),
    ("FAIL tokens/credential/home-path.md: deny word #2", "deny word #2"),
    ("FAIL corpus/UNREADABLE/x.md: a strange message", "other"),
])
def test_scan_classes_match_the_message_never_the_path(line, want):
    assert src_scan.classes([line]) == {want: 1}


def test_scan_clone_shares_the_object_store_and_still_judges_the_exact_commit(repo, tmp_path, monkeypatch):
    seen = []
    real = subprocess.run

    def spy(cmd, *a, **k):
        seen.append(list(cmd))
        return real(cmd, *a, **k)
    monkeypatch.setattr(src_scan.subprocess, "run", spy)
    clean = _base(repo)
    _commit(repo, {"README.md": f"the {WORD} plan\n"}, "a leak after")
    assert src_scan.run(_ctx(tmp_path, repo, clean, WORD + "\n")).outcome == "pass"
    clone = next(c for c in seen if "clone" in c)
    assert "--shared" in clone and "--no-hardlinks" not in clone
    tree = tmp_path / "scratch" / "scan-tree"
    assert (tree / ".git" / "objects" / "info" / "alternates").is_file()
    packs = list((tree / ".git" / "objects").glob("pack/*.pack"))
    assert not packs                                    # no object store was copied
