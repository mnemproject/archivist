"""Release checklist C4: build.repro and build.audit over throwaway git repos and hand-made zips.

Sensitive-looking values are assembled at test time from fake shapes (no real address, id or key)."""
import json
import os
import stat
import subprocess
import sys
import zipfile

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_OPS = os.path.join(_ROOT, "ops")
if _OPS not in sys.path:
    sys.path.insert(0, _OPS)

from release_checks import build_audit, build_repro, buildzip, patterns  # noqa: E402
from release_checks.core import Ctx  # noqa: E402


def _git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    _git(r, "config", "user.email", "t@example.org")
    _git(r, "config", "user.name", "t")
    (r / "a.txt").write_text("alpha\n")
    (r / "sub").mkdir()
    (r / "sub" / "b.sh").write_text("#!/bin/sh\necho b\n")
    os.chmod(r / "sub" / "b.sh", 0o755)
    os.symlink("a.txt", r / "link")
    (r / "ops").mkdir()
    (r / "ops" / "release-checklist-audit-allow.json").write_text(json.dumps({"allow": []}))
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "c")
    return r


def _head(r):
    return _git(r, "rev-parse", "HEAD").strip()


def _ctx(r, tmp_path, env=None):
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    return Ctx(root=str(r), commit=_head(r), scratch=str(scratch), env=dict(os.environ if env is None else env))


# ------------------------------------------------------------------ build.repro

def test_repro_two_clean_builds_agree(repo, tmp_path):
    res = build_repro.run(_ctx(repo, tmp_path))
    assert res.outcome == "pass" and "4 members" in res.evidence and "sha256" in res.evidence


def test_repro_builder_output_is_deterministic_and_keeps_modes_and_links(repo, tmp_path):
    out = str(tmp_path / "z.zip")
    buildzip.build_zip(str(repo), out)
    with zipfile.ZipFile(out) as z:
        infos = {i.filename: i for i in z.infolist()}
        assert list(infos) == sorted(infos)
        assert all(i.date_time == buildzip.FIXED_TIME for i in infos.values())
        assert stat.S_ISLNK(infos["link"].external_attr >> 16) and z.read("link") == b"a.txt"
        assert (infos["sub/b.sh"].external_attr >> 16) & 0o111


def test_repro_ignores_untracked_and_uncommitted_changes(repo, tmp_path):
    (repo / "a.txt").write_text("edited, not committed\n")
    (repo / "stray.txt").write_text("untracked\n")
    ctx = _ctx(repo, tmp_path)
    res = build_repro.run(ctx)
    assert res.outcome == "pass" and "4 members" in res.evidence  # a.txt, sub/b.sh, link, the allow file; no stray


def test_repro_a_nondeterministic_builder_fails_naming_the_first_member(repo, tmp_path, monkeypatch):
    def leaky(tree, out):
        # leaks the build directory into a member, as a build that records its path would
        with zipfile.ZipFile(out, "w") as z:
            # a fixed date: a plain name would take the clock, and two builds in different 2-second windows would
            # differ at a.txt first
            z.writestr(zipfile.ZipInfo("a.txt", date_time=(1980, 1, 1, 0, 0, 0)), "alpha\n")
            z.writestr(zipfile.ZipInfo("zz-buildinfo.txt", date_time=(1980, 1, 1, 0, 0, 0)), tree)
    monkeypatch.setattr(build_repro, "build", leaky)
    res = build_repro.run(_ctx(repo, tmp_path))
    assert res.outcome == "fail" and "first differing member: zz-buildinfo.txt" in res.evidence


def test_repro_a_timestamp_only_difference_is_still_a_failure(repo, tmp_path, monkeypatch):
    n = []

    def clocky(tree, out):
        n.append(1)
        with zipfile.ZipFile(out, "w") as z:
            z.writestr(zipfile.ZipInfo("a.txt", (2020, 1, len(n), 0, 0, 0)), "alpha\n")
    monkeypatch.setattr(build_repro, "build", clocky)
    res = build_repro.run(_ctx(repo, tmp_path))
    assert res.outcome == "fail" and "first differing member: a.txt" in res.evidence


def test_repro_extra_member_is_named(repo, tmp_path, monkeypatch):
    n = []

    def grows(tree, out):
        n.append(1)
        with zipfile.ZipFile(out, "w") as z:
            z.writestr(zipfile.ZipInfo("a.txt", buildzip.FIXED_TIME), "x")
            if len(n) == 2:
                z.writestr(zipfile.ZipInfo("extra.txt", buildzip.FIXED_TIME), "x")
    monkeypatch.setattr(build_repro, "build", grows)
    assert "first differing member: extra.txt" in build_repro.run(_ctx(repo, tmp_path)).evidence


def test_repro_a_failing_build_or_unknown_commit_is_error(repo, tmp_path, monkeypatch):
    ctx = _ctx(repo, tmp_path)
    ctx.commit = "f" * 40
    assert build_repro.run(ctx).outcome == "error"

    def boom(tree, out):
        raise OSError("disk full")
    monkeypatch.setattr(build_repro, "build", boom)
    res = build_repro.run(_ctx(repo, tmp_path))
    assert res.outcome == "error" and "disk full" not in res.evidence


# ------------------------------------------------------------------ build.audit

def _zip(path, members, symlinks=()):
    with zipfile.ZipFile(path, "w") as z:
        for name, data in members.items():
            z.writestr(zipfile.ZipInfo(name, buildzip.FIXED_TIME), data)
        for name, target in symlinks:
            info = zipfile.ZipInfo(name, buildzip.FIXED_TIME)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, target)
    return str(path)


def _audit(repo, tmp_path, zips, extra_env=None, allow=None):
    if allow is not None:
        (repo / "ops" / "release-checklist-audit-allow.json").write_text(json.dumps({"allow": allow}))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "allow")
    env = dict(os.environ, MNEM_BUILD_ZIP=os.pathsep.join(zips), **(extra_env or {}))
    return build_audit.run(_ctx(repo, tmp_path, env=env))


def test_audit_clean_zip_passes(repo, tmp_path):
    z = _zip(tmp_path / "ok.zip", {"a.txt": "alpha\n", "sub/b.sh": "echo b\n", "ops/x": "q"})
    res = _audit(repo, tmp_path, [z])
    assert res.outcome == "fail" and "ops/x not-in-ship-list" in res.evidence  # ops/x is not tracked
    z = _zip(tmp_path / "ok2.zip", {"a.txt": "alpha\n", "sub/b.sh": "echo b\n"}, symlinks=())
    res = _audit(repo, tmp_path, [z])
    assert res.outcome == "pass" and "2 text and 0 binary members scanned" in res.evidence


def test_audit_a_shared_top_folder_is_stripped(repo, tmp_path):
    z = _zip(tmp_path / "p.zip", {"pkg-1.0/a.txt": "alpha\n", "pkg-1.0/sub/b.sh": "echo b\n"})
    assert _audit(repo, tmp_path, [z]).outcome == "pass"
    assert _audit(repo, tmp_path, [z], {"MNEM_BUILD_ZIP_PREFIX": "pkg-1.0"}).outcome == "pass"
    assert _audit(repo, tmp_path, [z], {"MNEM_BUILD_ZIP_PREFIX": "other"}).outcome == "fail"


@pytest.mark.parametrize("text,rule", [
    ("contact: dev@" + "acme-corp.io", "email"),
    ("path = '/Users/" + "jsmith/project'", "home-path"),
    ("C:\\Users\\" + "jsmith\\x", "home-path"),
    ("host 10.20." + "30.40 port 1", "private-ip"),
    ("host 192.168." + "1.20", "private-ip"),
    ("host 172.20." + "1.2", "private-ip"),
    ("arn:aws:iam::" + "123456789012:role/x", "aws-account-id"),
    ("run-as svc@" + "my-fake-proj1.iam.gserviceaccount.com", "gcp-service-account"),
    ("projects/" + "fake-proj-123/secrets/x", "gcp-project-path"),
    ("-----BEGIN " + "PRIVATE KEY-----", "private-key-block"),
    ("ghp_" + "A" * 30, "github-token"),
    ('api_key = "' + "Ab1" * 6 + '"', "assigned-secret"),
])
def test_audit_each_content_rule_fires_without_echoing_the_value(repo, tmp_path, text, rule):
    z = _zip(tmp_path / "bad.zip", {"a.txt": "alpha\n" + text + "\n"})
    res = _audit(repo, tmp_path, [z])
    assert res.outcome == "fail" and "a.txt:2 %s" % rule in res.evidence, res.evidence
    for leaked in ("acme-corp", "jsmith", "30.40", "1.20", "123456789012", "my-fake-proj1", "fake-proj-123",
                   "Ab1Ab1", "AAAAAA"):
        assert leaked not in res.evidence


@pytest.mark.parametrize("text", [
    "mail someone@example.org or a@b.example.com or noreply@anthropic.com",
    "/Users/<you>/x and /home/user/y and /Users/you/z",
    "127.0.0.1 and 8.8.8.8 and version 110.1.2.3 and 1.10.20.30.40",
    "projects/PROJECT/secrets/x and projects/<id>/locations",
    'token = fetch_token(x)\napi_key = "your-api-key-here"\nsecret = "' + "x" * 20 + '"',
])
def test_audit_documented_placeholders_pass(repo, tmp_path, text):
    z = _zip(tmp_path / "ok.zip", {"a.txt": text + "\n"})
    assert _audit(repo, tmp_path, [z]).outcome == "pass"


def test_audit_symlink_member_is_refused(repo, tmp_path):
    z = _zip(tmp_path / "l.zip", {"a.txt": "alpha\n"}, symlinks=[("link", "a.txt")])
    res = _audit(repo, tmp_path, [z])
    assert res.outcome == "fail" and "link symlink" in res.evidence


@pytest.mark.parametrize("name", ["../evil.txt", "/abs.txt", "sub/../../x", "back\\slash.txt", "C:/x.txt"])
def test_audit_unsafe_member_names_are_refused(repo, tmp_path, name):
    z = _zip(tmp_path / "u.zip", {"a.txt": "alpha\n", name: "x"})
    res = _audit(repo, tmp_path, [z])
    assert res.outcome == "fail" and "unsafe-member-name" in res.evidence


def test_audit_member_outside_the_ship_list_fails_even_if_clean(repo, tmp_path):
    z = _zip(tmp_path / "o.zip", {"a.txt": "alpha\n", "extra/notes.txt": "harmless\n"})
    res = _audit(repo, tmp_path, [z])
    assert res.outcome == "fail" and "extra/notes.txt not-in-ship-list" in res.evidence


def test_audit_binary_members_are_scanned_as_bytes_not_skipped(repo, tmp_path):
    clean = _zip(tmp_path / "c.zip", {"a.txt": b"\0\1\2 nothing to see here \0\3"})
    res = _audit(repo, tmp_path, [clean])
    assert res.outcome == "pass" and "1 binary" in res.evidence
    dirty = _zip(tmp_path / "d.zip", {"a.txt": b"\0\1 dev@" + b"acme-corp.io \0\2"})
    res = _audit(repo, tmp_path, [dirty])
    assert res.outcome == "fail" and "a.txt (binary) email" in res.evidence and "acme-corp" not in res.evidence
    key = _zip(tmp_path / "k.zip", {"a.txt": b"\0" + b"-----BEGIN " + b"PRIVATE KEY-----\n\0"})
    assert "a.txt (binary) private-key-block" in _audit(repo, tmp_path, [key]).evidence


def test_audit_allow_list_by_member_and_rule_with_reason(repo, tmp_path):
    z = _zip(tmp_path / "a.zip", {"a.txt": "contact dev@" + "acme-corp.io\n"})
    ok_ = _audit(repo, tmp_path, [z], allow=[{"member": "a.txt", "rule": "email", "reason": "public contact"}])
    assert ok_.outcome == "pass" and "1 findings accepted" in ok_.evidence
    assert _audit(repo, tmp_path, [z], allow=[{"member": "a.txt", "rule": "email", "reason": ""}]).outcome == "fail"
    assert _audit(repo, tmp_path, [z], allow=[{"member": "b.txt", "rule": "email", "reason": "r"}]).outcome == "fail"
    assert _audit(repo, tmp_path, [z], allow=[{"member": "a.txt", "rule": "home-path", "reason": "r"}]).outcome == "fail"


def test_audit_two_zips_release_and_payload(repo, tmp_path):
    good = _zip(tmp_path / "rel.zip", {"a.txt": "alpha\n"})
    bad = _zip(tmp_path / "payload.zip", {"a.txt": "alpha\nhost 10.20." + "30.40\n"})
    res = _audit(repo, tmp_path, [good, bad])
    assert res.outcome == "fail" and "payload.zip: a.txt:2 private-ip" in res.evidence and "2 zips" in res.evidence


def test_audit_no_zip_or_unreadable_zip_or_missing_allowlist_is_error(repo, tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "MNEM_BUILD_ZIP"}
    assert build_audit.run(_ctx(repo, tmp_path, env=env)).outcome == "error"
    notzip = tmp_path / "n.zip"
    notzip.write_text("not a zip")
    assert _audit(repo, tmp_path, [str(notzip)]).outcome == "error"
    assert _audit(repo, tmp_path, [str(tmp_path / "missing.zip")]).outcome == "error"
    ctx = _ctx(repo, tmp_path, env=dict(os.environ, MNEM_BUILD_ZIP=_zip(tmp_path / "z.zip", {"a.txt": "x"})))
    ctx.root = str(tmp_path)  # no allow file there
    assert build_audit.run(ctx).outcome == "error"


def test_audit_oversize_total_is_error(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(build_audit, "MAX_TOTAL", 5)
    z = _zip(tmp_path / "big.zip", {"a.txt": "0123456789"})
    assert _audit(repo, tmp_path, [z]).outcome == "error"


def test_audit_a_member_over_the_size_limit_fails_unless_allow_listed(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(build_audit, "MAX_MEMBER", 5)
    z = _zip(tmp_path / "m.zip", {"a.txt": "0123456789 dev@" + "acme-corp.io"})
    res = _audit(repo, tmp_path, [z])
    assert res.outcome == "fail" and "a.txt oversize" in res.evidence and "acme-corp" not in res.evidence
    clean = _zip(tmp_path / "cz.zip", {"a.txt": "0123456789\n"})
    ok3 = _audit(repo, tmp_path, [clean], allow=[{"member": "a.txt", "rule": "oversize", "reason": "big asset one"}])
    assert ok3.outcome == "pass" and "1 oversize" in ok3.evidence
    # the allow covers the SIZE only: the member is scanned anyway, so the email in it still fails
    ok_ = _audit(repo, tmp_path, [z], allow=[{"member": "a.txt", "rule": "oversize", "reason": "big asset"}])
    assert ok_.outcome == "fail" and "a.txt:1 email" in ok_.evidence and "a.txt oversize" not in ok_.evidence




def test_audit_allow_member_may_be_a_glob_but_the_rule_is_exact(repo, tmp_path):
    z = _zip(tmp_path / "g.zip", {"sub/b.sh": "contact dev@" + "acme-corp.io\n"})
    assert _audit(repo, tmp_path, [z], allow=[{"member": "sub/*", "rule": "email", "reason": "r"}]).outcome == "pass"
    assert _audit(repo, tmp_path, [z], allow=[{"member": "other/*", "rule": "email", "reason": "r"}]).outcome == "fail"
    assert _audit(repo, tmp_path, [z], allow=[{"member": "sub/*", "rule": "*", "reason": "r"}]).outcome == "fail"


def test_audit_allow_list_is_read_from_the_commit_not_the_working_tree(repo, tmp_path):
    z = _zip(tmp_path / "w.zip", {"a.txt": "contact dev@" + "acme-corp.io\n"})
    (repo / "ops" / "release-checklist-audit-allow.json").write_text(json.dumps({"allow": [
        {"member": "a.txt", "rule": "email", "reason": "edited, not committed"}]}))
    assert _audit(repo, tmp_path, [z]).outcome == "fail"


def test_audit_unsafe_directory_entries_are_flagged(repo, tmp_path):
    p = tmp_path / "dir.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr(zipfile.ZipInfo("../x/", buildzip.FIXED_TIME), "")
        z.writestr(zipfile.ZipInfo("a.txt", buildzip.FIXED_TIME), "alpha\n")
    res = _audit(repo, tmp_path, [str(p)])
    assert res.outcome == "fail" and "../x/ unsafe-member-name" in res.evidence


def test_audit_only_the_noreply_trailer_address_is_safe_at_anthropic_com(repo, tmp_path):
    ok_ = _zip(tmp_path / "ok.zip", {"a.txt": "Co-Authored-By: X <noreply@" + "anthropic.com>\n"})
    assert _audit(repo, tmp_path, [ok_]).outcome == "pass"
    bad = _zip(tmp_path / "bad.zip", {"a.txt": "write to jo@" + "anthropic.com\n"})
    assert _audit(repo, tmp_path, [bad]).outcome == "fail"


def test_patterns_scan_line_never_returns_text():
    hits = patterns.scan_line("dev@" + "acme-corp.io on 10.1." + "2.3")
    assert sorted(hits) == ["email", "private-ip"] and all(h.replace("-", "").isalpha() for h in hits)


def test_audit_streams_a_member_in_chunks_and_finds_hits_across_chunk_edges(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(build_audit, "CHUNK", 16)
    line = "x" * 10 + " contact dev@" + "acme-corp.io " + "y" * 30 + "\n"
    z = _zip(tmp_path / "s.zip", {"a.txt": "ok\n" + line + line})
    res = _audit(repo, tmp_path, [z])
    assert "a.txt:2 email" in res.evidence and "a.txt:3 email" in res.evidence and "a.txt:1" not in res.evidence
    b = _zip(tmp_path / "b.zip", {"a.txt": b"\0" + b"z" * 20 + b"-----BEGIN RSA PRIVATE" + b" KEY-----" + b"\0" * 5})
    assert "a.txt (binary) private-key-block" in _audit(repo, tmp_path, [b]).evidence


def test_audit_an_empty_zip_is_error_not_a_pass(repo, tmp_path):
    p = tmp_path / "e.zip"
    zipfile.ZipFile(p, "w").close()
    res = _audit(repo, tmp_path, [str(p)])
    assert res.outcome == "error" and "0 members" in res.evidence
    only_dirs = tmp_path / "d.zip"
    with zipfile.ZipFile(only_dirs, "w") as z:
        z.writestr(zipfile.ZipInfo("sub/", buildzip.FIXED_TIME), "")
    assert _audit(repo, tmp_path, [str(only_dirs)]).outcome == "error"


@pytest.mark.parametrize("member", ["*", "**", "*/*", "?", "*/**", "?*"])
def test_audit_a_bare_glob_allow_entry_is_refused(repo, tmp_path, member):
    z = _zip(tmp_path / "g.zip", {"a.txt": "contact dev@" + "acme-corp.io\n"})
    res = _audit(repo, tmp_path, [z], allow=[{"member": member, "rule": "email", "reason": "r"}])
    assert res.outcome == "error" and "too wide" in res.evidence


@pytest.mark.parametrize("rule", ["private-key-block", "aws-access-key-id", "github-token", "api-key-sk",
                                  "slack-token", "assigned-secret"])
def test_audit_secret_rules_take_exact_member_names_only(repo, tmp_path, rule):
    z = _zip(tmp_path / "k.zip", {"a.txt": "alpha\n"})
    res = _audit(repo, tmp_path, [z], allow=[{"member": "a.*", "rule": rule, "reason": "r"}])
    assert res.outcome == "error" and "exact member names only" in res.evidence
    assert _audit(repo, tmp_path, [z], allow=[{"member": "a.txt", "rule": rule, "reason": "r"}]).outcome == "pass"


def test_audit_an_exact_secret_allow_does_not_cover_other_members(repo, tmp_path):
    key = "-----BEGIN RSA PRIVATE" + " KEY-----\n"
    z = _zip(tmp_path / "x.zip", {"a.txt": key})
    assert _audit(repo, tmp_path, [z], allow=[{"member": "a.txt", "rule": "private-key-block", "reason": "r"}]).outcome == "pass"
    assert _audit(repo, tmp_path, [z], allow=[{"member": "other.txt", "rule": "private-key-block", "reason": "r"}]).outcome == "fail"


def test_audit_a_git_failure_is_reported_as_a_git_failure(repo, tmp_path):
    z = _zip(tmp_path / "z.zip", {"a.txt": "alpha\n"})
    ctx = _ctx(repo, tmp_path, env=dict(os.environ, MNEM_BUILD_ZIP=z))
    ctx.commit = "0" * 40
    res = build_audit.run(ctx)
    assert res.outcome == "error" and "git could not read this commit" in res.evidence


def test_audit_github_noreply_addresses_are_flagged(repo, tmp_path):
    z = _zip(tmp_path / "n.zip", {"a.txt": "by 12345+someuser@users." + "noreply.github.com\n"})
    res = _audit(repo, tmp_path, [z])
    assert res.outcome == "fail" and "a.txt:1 email" in res.evidence


def test_allowed_helper_itself_never_globs_for_a_secret_rule():
    # defence in depth: even if an entry slipped past validation, a secret rule matches the exact name only
    assert build_audit._allowed({("a.*", "private-key-block")}, "a.txt", "private-key-block") is False
    assert build_audit._allowed({("a.txt", "private-key-block")}, "a.txt", "private-key-block") is True
    assert build_audit._allowed({("a.*", "email")}, "a.txt", "email") is True


# ------------------------------------------------------------------ round 4

KEY = "-----BEGIN RSA PRIVATE" + " KEY-----\n"


@pytest.mark.parametrize("member", ["[!x]*", "*.*", "[a-z]*", "/x/*", "../*", "x/../*", "*.c", "?*", "*", "[]abc]*", "[!]zzz]*", "*.py", "*abc", "src/[a]*", "[a]/x",
                                    "*/*", "[ab][cd]*", "/abs/path.txt", "sub/../a.txt"])
def test_audit_allow_globs_without_a_real_literal_part_are_refused(repo, tmp_path, member):
    z = _zip(tmp_path / "g.zip", {"a.txt": "contact dev@" + "acme-corp.io\n"})
    res = _audit(repo, tmp_path, [z], allow=[{"member": member, "rule": "email", "reason": "r"}])
    assert res.outcome == "error" and "audit allow list" in res.evidence, member


@pytest.mark.parametrize("member,rule", [("docs/*", "email"), ("vendor/*/LICENSE", "email"), ("a.txt", "email"),
                                         ("sub/b.sh", "email"), ("*.png", "oversize"), ("a/*", "home-path")])
def test_audit_allow_globs_with_a_literal_folder_part_are_accepted(repo, tmp_path, member, rule):
    z = _zip(tmp_path / "g.zip", {"a.txt": "alpha\n"})
    assert _audit(repo, tmp_path, [z], allow=[{"member": member, "rule": rule, "reason": "r"}]).outcome == "pass"


@pytest.mark.parametrize("member,rule", [("*.png", "email"), ("*.py", "home-path"), ("*.json", "private-ip"),
                                         ("*", "oversize"), ("*.*", "oversize")])
def test_audit_suffix_only_globs_are_for_oversize_only(repo, tmp_path, member, rule):
    z = _zip(tmp_path / "g.zip", {"a.txt": "alpha\n"})
    assert _audit(repo, tmp_path, [z], allow=[{"member": member, "rule": rule, "reason": "r"}]).outcome == "error"


@pytest.mark.parametrize("member,rule,body", [("[]abc]*", "email", "dev@" + "acme-corp.io"),
                                              ("[!]zzz]*", "email", "dev@" + "acme-corp.io")])
def test_audit_bracket_classes_cannot_hide_a_finding_end_to_end(repo, tmp_path, member, rule, body):
    z = _zip(tmp_path / "b.zip", {"a.txt": body + "\n"})
    res = _audit(repo, tmp_path, [z], allow=[{"member": member, "rule": rule, "reason": "r"}])
    assert res.outcome == "error" and "audit allow list" in res.evidence


def _inner_zip(members):
    import io as _io
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in members.items():
            z.writestr(n, d)
    return buf.getvalue()


def _outer_with(tmp_path, name, inner_bytes, deflate=True):
    p = tmp_path / "o.zip"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED) as z:
        z.writestr(zipfile.ZipInfo("a.txt", buildzip.FIXED_TIME), "alpha\n")
        z.writestr(name, inner_bytes)
    return str(p)


def test_audit_looks_inside_a_nested_zip_wheel_and_jar(repo, tmp_path):
    for name in ("vendor/x.whl", "lib.jar", "inner.zip", "noext"):
        inner = _inner_zip({"pkg/key.pem": KEY, "pkg/ok.txt": "fine\n"})
        res = _audit(repo, tmp_path, [_outer_with(tmp_path, name, inner)])
        assert res.outcome == "fail", name
        assert "%s!pkg/key.pem:1 private-key-block" % name in res.evidence, name
        assert "nested archives opened" in res.evidence


def test_audit_nested_depth_is_bounded_and_unreadable_archives_fail(repo, tmp_path):
    blob = _inner_zip({"deep.txt": KEY})
    for _ in range(build_audit.MAX_DEPTH):
        blob = _inner_zip({"n.zip": blob})
    res = _audit(repo, tmp_path, [_outer_with(tmp_path, "n.zip", blob)])
    assert res.outcome == "fail" and "nested-archive-too-deep" in res.evidence
    res = _audit(repo, tmp_path, [_outer_with(tmp_path, "broken.whl", b"not a zip at all")])
    assert res.outcome == "fail" and "broken.whl nested-archive-unreadable" in res.evidence


def test_audit_a_nested_member_is_allowed_by_its_outer_bang_inner_name(repo, tmp_path):
    inner = _inner_zip({"pkg/doc.txt": "see dev@" + "acme-corp.io\n"})
    z = _outer_with(tmp_path, "x.whl", inner)
    assert "x.whl!pkg/doc.txt:1 email" in _audit(repo, tmp_path, [z]).evidence
    ok_ = _audit(repo, tmp_path, [z], allow=[{"member": "x.whl!pkg/doc.txt", "rule": "email", "reason": "r"}])
    assert "doc.txt" not in ok_.evidence and "1 findings accepted" in ok_.evidence  # (x.whl itself is untracked)


def test_audit_nested_archives_count_against_the_total_budget(repo, tmp_path, monkeypatch):
    inner = _inner_zip({"a.txt": "x" * 2000})
    z = _outer_with(tmp_path, "x.zip", inner)
    monkeypatch.setattr(build_audit, "MAX_TOTAL", 1500)
    assert _audit(repo, tmp_path, [z]).outcome == "error"


@pytest.mark.parametrize("alphabet", ["0123456789abcdef", "ab.", "a-", "A1%+."])
def test_scanning_a_long_line_is_linear_not_quadratic(alphabet):
    import time
    from release_checks import patterns
    line = (alphabet * (100_000 // len(alphabet) + 1))[:100_000]
    t = time.time()
    patterns.scan_line(line)
    patterns.scan_line("x@" + line)
    assert time.time() - t < 5, alphabet


def test_audit_a_directory_entry_that_carries_data_is_a_finding(repo, tmp_path):
    p = tmp_path / "d.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr(zipfile.ZipInfo("a.txt", buildzip.FIXED_TIME), "alpha\n")
        z.writestr(zipfile.ZipInfo("d/", buildzip.FIXED_TIME), KEY)
    res = _audit(repo, tmp_path, [str(p)])
    assert res.outcome == "fail" and "d/ directory-entry-with-data" in res.evidence


def test_audit_a_duplicate_member_name_is_a_finding(repo, tmp_path):
    import warnings
    p = tmp_path / "dup.zip"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr(zipfile.ZipInfo("a.txt", buildzip.FIXED_TIME), "alpha\n")
            z.writestr(zipfile.ZipInfo("a.txt", buildzip.FIXED_TIME), "other\n")
    res = _audit(repo, tmp_path, [str(p)])
    assert res.outcome == "fail" and "a.txt duplicate-member-name" in res.evidence


def test_audit_a_missing_allow_file_has_its_own_message(repo, tmp_path):
    _git(repo, "rm", "-q", "ops/release-checklist-audit-allow.json")
    _git(repo, "commit", "-qm", "no allow file")
    z = _zip(tmp_path / "z.zip", {"a.txt": "alpha\n"})
    res = _audit(repo, tmp_path, [z])
    assert res.outcome == "error" and "does not exist at this commit" in res.evidence
    assert "git could not read" not in res.evidence


def test_audit_a_key_header_padded_past_the_old_overlap_cannot_straddle_two_chunks(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(build_audit, "CHUNK", 4096)
    pad = "A " * 10000  # 20 KB of [A-Z ] between BEGIN and PRIVATE KEY: more than the old 4 KB overlap
    blob = b"\0" + b"z" * 4000 + ("-----BEGIN " + pad + "PRIVATE" + " KEY-----").encode() + b"\0"
    res = _audit(repo, tmp_path, [_zip(tmp_path / "p.zip", {"a.txt": blob})])
    assert "a.txt (binary) private-key-block" in res.evidence


# ------------------------------------------------------------------ round 5

def _nest(n, leaf):
    blob = _inner_zip({"leaf.txt": leaf})
    for _ in range(n):
        blob = _inner_zip({"n.zip": blob})
    return blob


def test_audit_depth_limit_is_exactly_three_levels(repo, tmp_path):
    assert build_audit.MAX_DEPTH == 3
    # the outer zip's own member is level 1: n.zip (1) holds n.zip (2) holds n.zip (3) holding leaf.txt
    ok3 = _audit(repo, tmp_path, [_outer_with(tmp_path, "n.zip", _nest(2, KEY))])
    assert "n.zip!n.zip!n.zip!" not in ok3.evidence or "too-deep" not in ok3.evidence
    assert "private-key-block" in ok3.evidence and "too-deep" not in ok3.evidence
    four = _audit(repo, tmp_path, [_outer_with(tmp_path, "n.zip", _nest(3, KEY))])
    assert "nested-archive-too-deep" in four.evidence


def test_audit_the_expanded_budget_adds_up_across_nested_zips(repo, tmp_path, monkeypatch):
    inner = _inner_zip({"a.txt": "x" * 3000})
    outer = _outer_with(tmp_path, "x.zip", inner)
    with zipfile.ZipFile(outer) as z:
        sizes = [i.file_size for i in z.infolist()]
    first, second = sum(sizes), 3000
    monkeypatch.setattr(build_audit, "MAX_TOTAL", first + second - 1)  # each alone fits; together they do not
    assert _audit(repo, tmp_path, [outer]).outcome == "error"
    monkeypatch.setattr(build_audit, "MAX_TOTAL", first + second + 10_000)
    assert _audit(repo, tmp_path, [outer]).outcome != "error"


def test_audit_offset_and_unusual_zips_are_opened_or_fail(repo, tmp_path):
    import io as _io
    inner = _inner_zip({"pkg/key.pem": KEY})
    cases = {"junk.dat": b"JUNKJUNK" + inner,                       # 8 junk bytes in front of a zip
             "tool.pyz": b"#!/usr/bin/env python3\n" + inner,       # shebang + zip
             "plain.dat": inner}                                   # a zip with no zip extension
    for name, blob in cases.items():
        res = _audit(repo, tmp_path, [_outer_with(tmp_path, name, blob)])
        assert "%s!pkg/key.pem:1 private-key-block" % name in res.evidence, name
    cut = _inner_zip({"pkg/key.pem": KEY * 50})
    cut = cut[:len(cut) - 60]  # the end record and part of the central directory gone
    res = _audit(repo, tmp_path, [_outer_with(tmp_path, "cut.dat", cut)])
    assert "cut.dat nested-archive-unreadable" in res.evidence
    # an exact allow entry accepts that one name
    ok_ = _audit(repo, tmp_path, [_outer_with(tmp_path, "cut.dat", cut)],
                 allow=[{"member": "cut.dat", "rule": "nested-archive-unreadable", "reason": "r"}])
    assert "cut.dat nested-archive-unreadable" not in ok_.evidence


@pytest.mark.parametrize("name,magic,label", [("fx.tar.gz", b"\x1f\x8b\x08\x00" + b"x" * 40, "gzip"),
                                              ("k.pem.gz", b"\x1f\x8b\x08\x00" + b"y" * 40, "gzip"),
                                              ("a.xz", b"\xfd7zXZ\x00" + b"x" * 40, "xz"),
                                              ("a.7z", b"7z\xbc\xaf\x27\x1c" + b"x" * 40, "7z"),
                                              ("a.zst", b"\x28\xb5\x2f\xfd" + b"x" * 40, "zstd"),
                                              ("a.bz2", b"BZh9\x31\x41\x59\x26\x53\x59" + b"x" * 40, "bzip2")])
def test_audit_compressed_archives_are_not_opened_so_they_are_a_finding(repo, tmp_path, name, magic, label):
    z = _zip(tmp_path / "c.zip", {"a.txt": "alpha\n", name: magic})
    res = _audit(repo, tmp_path, [z])
    assert "%s compressed-archive (%s: not opened)" % (name, label) in res.evidence
    ok_ = _audit(repo, tmp_path, [z], allow=[{"member": name, "rule": "compressed-archive", "reason": "r"}])
    assert "compressed-archive" not in ok_.evidence
    bad = _audit(repo, tmp_path, [z], allow=[{"member": "*.gz", "rule": "compressed-archive", "reason": "r"}])
    assert bad.outcome == "error"  # exact names only


def test_audit_text_that_merely_starts_like_bzip2_or_mentions_pk_is_not_flagged(repo, tmp_path):
    z = _zip(tmp_path / "t.zip", {"a.txt": "BZh is a prefix, and so is PK\n"})
    assert "compressed-archive" not in _audit(repo, tmp_path, [z]).evidence
    assert "nested-archive" not in _audit(repo, tmp_path, [z]).evidence


def test_audit_nested_allow_keys_do_not_carry_the_version_folder(repo, tmp_path):
    inner = _inner_zip({"pkg/doc.txt": "see dev@" + "acme-corp.io\n"})
    p = tmp_path / "v.zip"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo("mnem-1.2.3/a.txt", buildzip.FIXED_TIME), "alpha\n")
        z.writestr("mnem-1.2.3/x.whl", inner)
    res = _audit(repo, tmp_path, [str(p)])
    assert "mnem-1.2.3/x.whl!pkg/doc.txt:1 email" in res.evidence  # shown with the full name
    ok_ = _audit(repo, tmp_path, [str(p)], allow=[{"member": "x.whl!pkg/doc.txt", "rule": "email", "reason": "r"}])
    assert "doc.txt" not in ok_.evidence  # keyed without the stripped version folder


# ------------------------------------------------------------------ round 6

def _with_comment(blob, comment):
    """The same zip with a trailing archive comment (end record's length field patched), as zip -z writes."""
    import struct
    i = blob.rfind(b"PK\x05\x06")
    return blob[:i + 20] + struct.pack("<H", len(comment)) + blob[i + 22:] + comment


def test_audit_an_offset_zip_with_a_zip_comment_is_opened(repo, tmp_path):
    inner = _with_comment(_inner_zip({"pkg/key.pem": KEY}), b"c" * 3000)
    res = _audit(repo, tmp_path, [_outer_with(tmp_path, "c.dat", b"JUNKJUNK" + inner)])
    assert "c.dat!pkg/key.pem:1 private-key-block" in res.evidence


@pytest.mark.parametrize("member", ["*/x.txt", "*/*.txt", "a*/x.txt"])
def test_audit_a_glob_whose_only_literal_is_the_last_segment_is_refused_for_content_rules(repo, tmp_path, member):
    z = _zip(tmp_path / "g.zip", {"a.txt": "alpha\n"})
    assert _audit(repo, tmp_path, [z], allow=[{"member": member, "rule": "email", "reason": "r"}]).outcome == "error"


@pytest.mark.parametrize("rule", ["compressed-archive", "nested-archive-unreadable"])
def test_audit_the_new_exact_rules_refuse_a_glob_even_with_a_literal_folder(rule):
    assert build_audit.bad_allow_entry("docs/*", rule)
    assert build_audit.bad_allow_entry("docs/a.gz", rule) is None
    assert build_audit.bad_allow_entry("docs/*", "oversize") is None  # control: oversize accepts a folder glob
    assert build_audit.bad_allow_entry("docs/*", "email") is None


@pytest.mark.parametrize("rule", ["compressed-archive", "nested-archive-unreadable", "private-key-block"])
def test_audit_allowed_matches_exact_rules_by_name_only(rule):
    assert build_audit._allowed([("docs/*", rule)], "docs/a.gz", rule) is False
    assert build_audit._allowed([("docs/a.gz", rule)], "docs/a.gz", rule) is True
    assert build_audit._allowed([("docs/*", "email")], "docs/a.gz", "email") is True


def _broken_zip(kind):
    """A one-member zip, genuinely broken in the named way (no monkeypatching): the member is `m.txt`."""
    import struct
    comp = {"bzip2": zipfile.ZIP_BZIP2, "lzma": zipfile.ZIP_LZMA}.get(kind, zipfile.ZIP_DEFLATED)
    buf = __import__("io").BytesIO()
    with zipfile.ZipFile(buf, "w", comp) as z:
        z.writestr(zipfile.ZipInfo("m.txt", buildzip.FIXED_TIME), "alpha beta gamma\n" * 50, compress_type=comp)
    b = bytearray(buf.getvalue())
    cd = b.rfind(b"PK\x01\x02")
    if kind == "encrypted":
        b[6] |= 1; b[cd + 8] |= 1
    elif kind == "method99":
        struct.pack_into("<H", b, 8, 99); struct.pack_into("<H", b, cd + 10, 99)
    elif kind == "badcrc":
        struct.pack_into("<I", b, 14, 0x12345678); struct.pack_into("<I", b, cd + 16, 0x12345678)
    elif kind in ("deflate", "bzip2", "lzma"):
        start = 30 + len("m.txt")
        if kind == "deflate":
            b[start] = 0xFF
        elif kind == "bzip2":
            b[start:start + 2] = b"\x00\x00"
        else:
            b[start + 4:start + 9] = b"\xff" * 5  # the lzma properties: an invalid dictionary/lc-lp-pb header
    return bytes(b)


BROKEN = ["encrypted", "method99", "badcrc", "deflate", "bzip2", "lzma"]


def _read_error(kind):
    with zipfile.ZipFile(__import__("io").BytesIO(_broken_zip(kind))) as z:
        try:
            z.read("m.txt")
        except Exception as e:  # noqa: BLE001 - the point is that it raises SOMETHING
            return e
    return None


@pytest.mark.parametrize("kind", BROKEN)
def test_audit_a_really_broken_member_is_an_error_naming_it_top_level(repo, tmp_path, kind):
    assert _read_error(kind) is not None, kind  # the fixture is broken for real
    p = tmp_path / "b.zip"
    p.write_bytes(_broken_zip(kind))
    res = _audit(repo, tmp_path, [str(p)])
    assert res.outcome == "error" and "member m.txt cannot be read (" in res.evidence, (kind, res.evidence)


@pytest.mark.parametrize("kind", BROKEN)
def test_audit_a_really_broken_member_is_an_error_naming_it_nested(repo, tmp_path, kind):
    res = _audit(repo, tmp_path, [_outer_with(tmp_path, "in.zip", _broken_zip(kind))])
    assert res.outcome == "error" and "member in.zip!m.txt cannot be read (" in res.evidence, (kind, res.evidence)


def test_audit_a_broken_member_error_never_shows_content(repo, tmp_path):
    p = tmp_path / "b.zip"
    p.write_bytes(_broken_zip("badcrc"))
    assert "alpha" not in _audit(repo, tmp_path, [str(p)]).evidence


@pytest.mark.parametrize("exc", [EOFError("short"), ValueError("v")])
def test_audit_the_remaining_reader_errors_are_named_too(repo, tmp_path, monkeypatch, exc):
    # EOFError (a truncated stream) has no stable real fixture across Python versions: raise it at the reader
    z = _zip(tmp_path / "e.zip", {"secret.bin": "alpha\n"})

    def boom(self, *a, **k):
        raise exc
    monkeypatch.setattr(zipfile.ZipExtFile, "read", boom)
    res = _audit(repo, tmp_path, [z])
    assert res.outcome == "error" and "member secret.bin cannot be read (%s)" % type(exc).__name__ in res.evidence
