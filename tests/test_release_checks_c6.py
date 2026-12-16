"""Release checklist C6: pub.feed, pub.download, pub.install, pub.update, pub.github against a local fake server.

The server speaks HTTP on 127.0.0.1 and answers with the real shapes: the signed release record (fields as on the
public feed), artifact bytes, and GitHub's release/refs JSON. The feed is signed with a throwaway ed25519 key made
at test time. tests/data/release_checklist_live_feed.json is a copy of the PUBLIC feed, to pin the verifier to the
real signature format."""
import hashlib
import io
import json
import os
import pathlib
import shutil
import stat
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_OPS = os.path.join(_ROOT, "ops")
if _OPS not in sys.path:
    sys.path.insert(0, _OPS)

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from release_checks import pub_common as pc  # noqa: E402
from release_checks import pub_download, pub_feed, pub_github, pub_install, pub_update  # noqa: E402
from release_checks.core import Ctx  # noqa: E402

_real_wall_argv = pc.wall_argv  # captured before the autouse fixture replaces it for each test

VERSION, PREV = "1.2.0", "1.1.0"
NAME = "reading-room-payload-%s.zip" % VERSION
PREV_NAME = "reading-room-payload-%s.zip" % PREV
FEED_PATH = "/reading-room/nightly/latest.json"


def ART(name, day="2026-12/12"):
    """Where the updater serves a record's file: beside the feed, dated by the signed released_at."""
    return "/reading-room/nightly/%s/%s" % (day, name)


def payload(members):
    """-> (zip bytes, files_sha256): a payload zip with the FILES.json the updater's verify_payload expects."""
    files = {n: hashlib.sha256(d.encode() if isinstance(d, str) else d).hexdigest() for n, d in members.items()}
    fj = (json.dumps(files, indent=2, sort_keys=True) + "\n").encode()
    return _zip_bytes(dict(members, **{"FILES.json": fj.decode()})), hashlib.sha256(fj).hexdigest()
SOURCE_REV = "1d4e8ff8d79426179c84d3b6fa15827f72596740"


def _zip_bytes(members, symlinks=()):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            info.external_attr = (stat.S_IFREG | 0o755) << 16
            z.writestr(info, data)
        for name, target in symlinks:
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, target)
    return buf.getvalue()


class World:
    """The fake public side: a key, a signed feed, artifacts, GitHub, all mutable per test."""

    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        self.pub = self.key.public_key().public_bytes(serialization.Encoding.Raw,
                                                      serialization.PublicFormat.Raw).hex()
        self.routes = {}          # path -> (status, content_type, bytes)
        self.hits = []
        self.methods = []
        self.members = {"payload/marker.txt": "ok\n", "doctor.sh": "#!/bin/sh\nexit 0\n"}
        self.artifact, self.files_sha = payload(self.members)
        self.set_feed()

    def record(self, **over):
        art = {"kuri": "blake3://" + "ab" * 32, "media_type": "application/zip", "name": NAME,
               "platform": "any", "sha256": hashlib.sha256(self.artifact).hexdigest(), "size": len(self.artifact),
               "files_sha256": self.files_sha}
        rec = {"artifacts": [art], "channel": "nightly", "expires_at": "2099-01-01T00:00:00Z",
               "install_instructions": "unzip, then ./setup.sh", "kuri": "blake3://" + "cd" * 32,
               "min_host_version": "4", "product": "reading-room", "publisher": self.pub,
               "released_at": "2026-12-12T11:05:18Z", "signature_scheme": "ed25519", "source_revision": SOURCE_REV,
               "version": VERSION, "name": VERSION,
               "signed_fields": list(pc.DEFAULT_SIGNED)}
        rec.update(over)
        return rec

    def sign(self, rec):
        rec = dict(rec)
        rec["signature"] = self.key.sign(pc.SIGNING_DOMAIN + pc.signing_payload(rec)).hex()
        return rec

    def set_feed(self, **over):
        self.feed = self.sign(self.record(**over))
        self.routes[FEED_PATH] = (200, "application/json", json.dumps(self.feed).encode())

    def put(self, data, files_sha=None):
        """Serve `data` as the payload artifact and re-sign the feed to describe it."""
        self.artifact = data
        self.files_sha = files_sha or "ab" * 32
        self.serve(ART(NAME), data)
        self.set_feed()

    def serve(self, path, data, status=200, ctype="application/octet-stream"):
        self.routes[path] = (status, ctype, data)


@pytest.fixture
def real_wall():
    """Ask for this to keep the real `wall_argv` in a test."""


@pytest.fixture(autouse=True)
def nowall(request, monkeypatch):
    """Functional tests run the child directly; the wall has its own tests (marked `wall`) below."""
    if "real_wall" not in request.fixturenames:
        monkeypatch.setattr(pc, "wall_argv", lambda argv, scratch, *a, **k: list(argv))


@pytest.fixture
def world():
    w = World()

    class H(BaseHTTPRequestHandler):
        def _answer(self):
            w.hits.append(self.path)
            w.methods.append(self.command)
            status, ctype, data = w.routes.get(self.path, (404, "application/json", b'{"message":"Not Found"}'))
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        # every method is answered and recorded, so a check that wrote anything would show in w.methods
        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _answer

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    w.base = "http://127.0.0.1:%d" % srv.server_address[1]
    w.serve(ART(NAME), w.artifact)
    yield w
    srv.shutdown()


_n = [0]


def _ctx(world, tmp_path, **env):
    base = {"PATH": os.environ.get("PATH", ""), "MNEM_PUB_BASE": world.base, "MNEM_PUB_ALLOW_HTTP": "1",
            "MNEM_PUB_VERSION": VERSION, "MNEM_PUB_PINNED_KEY_NIGHTLY": world.pub}
    base.update(env)
    _n[0] += 1
    scratch = tmp_path / ("scratch%d" % _n[0])  # a fresh scratch per run, as the runner gives each check
    scratch.mkdir()
    return Ctx(root=_ROOT, commit="a" * 40, scratch=str(scratch), env=base)


# ------------------------------------------------------------------ the real feed pins the verifier

def test_verifier_accepts_the_real_public_feed_and_rejects_tampering():
    with open(os.path.join(_ROOT, "tests", "data", "release_checklist_live_feed.json")) as f:
        real = json.load(f)
    assert pc.verify_feed(real, [real["publisher"]]) is True
    assert pc.verify_feed(dict(real, version="9.9.9"), [real["publisher"]]) is False
    assert pc.verify_feed(real, ["00" * 32]) is False  # signed by a key that is not pinned
    assert pc.verify_feed(dict(real, signed_fields=[f for f in real["signed_fields"] if f != "artifacts"]),
                          [real["publisher"]]) is False  # a shortened signed list is refused


def test_verifier_refuses_a_validly_signed_record_whose_signed_list_leaves_out_a_required_field(world):
    short = [f for f in pc.DEFAULT_SIGNED if f != "artifacts"]
    rec = world.sign(world.record(signed_fields=short))
    assert pc.verify_feed(rec, [world.pub]) is False  # the signature is genuine; the list is too short to trust
    assert pc.verify_feed(world.sign(world.record()), [world.pub]) is True


# ------------------------------------------------------------------ pub.feed

def test_feed_pass(world, tmp_path):
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "pass" and "reading-room nightly %s" % VERSION in res.evidence and "1 artifacts" in res.evidence


def test_feed_signature_must_verify_under_a_pinned_key(world, tmp_path):
    other = Ed25519PrivateKey.generate().public_key().public_bytes(serialization.Encoding.Raw,
                                                                   serialization.PublicFormat.Raw).hex()
    res = pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_PINNED_KEY_NIGHTLY=other))
    assert res.outcome == "fail" and "pinned key" in res.evidence


def test_feed_tampered_after_signing_fails(world, tmp_path):
    bad = dict(world.feed, kuri="blake3://" + "ee" * 32)
    world.serve(FEED_PATH, json.dumps(bad).encode(), ctype="application/json")
    assert pub_feed.run(_ctx(world, tmp_path)).outcome == "fail"


def test_feed_self_signed_by_an_unpinned_key_fails_even_though_it_verifies_under_its_own(world, tmp_path):
    rogue = World()
    world.serve(FEED_PATH, json.dumps(rogue.feed).encode(), ctype="application/json")
    assert pub_feed.run(_ctx(world, tmp_path)).outcome == "fail"


def test_feed_no_pinned_keys_is_error_not_pass(world, tmp_path):
    res = pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_PINNED_KEY_NIGHTLY=""))
    assert res.outcome == "error" and "MNEM_PUB_PINNED_KEY_NIGHTLY" in res.evidence


def test_feed_naming_another_version_fails(world, tmp_path):
    res = pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_VERSION="9.9.9"))
    assert res.outcome == "fail" and "expected '9.9.9'" in res.evidence


def test_feed_expired_fails(world, tmp_path):
    world.set_feed(expires_at="2020-01-01T00:00:00Z")
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "expired" in res.evidence


@pytest.mark.parametrize("status,body", [(404, b'{"message":"nope"}'), (500, b"oops"), (200, b"not json"),
                                         (200, b"[1]")])
def test_feed_bad_answers_fail(world, tmp_path, status, body):
    world.serve(FEED_PATH, body, status=status, ctype="application/json")
    assert pub_feed.run(_ctx(world, tmp_path)).outcome == "fail"


def test_feed_unreachable_or_misconfigured_is_error(world, tmp_path):
    assert pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_BASE="http://127.0.0.1:1")).outcome == "error"
    assert pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_VERSION="")).outcome == "error"
    assert pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_ALLOW_HTTP="0")).outcome == "error"  # http not allowed
    assert pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_PRODUCT="../x")).outcome == "error"


def test_feed_never_writes(world, tmp_path):
    pub_feed.run(_ctx(world, tmp_path))
    assert world.hits == [FEED_PATH] and world.methods == ["GET"]


# ------------------------------------------------------------------ pub.download

def test_download_pass_and_all_artifacts_are_checked(world, tmp_path):
    extra = b"second artifact"
    world.serve(ART("payload.zip"), extra)
    arts = world.record()["artifacts"] + [{"kuri": "blake3://" + "11" * 32, "media_type": "text/plain",
                                           "name": "payload.zip", "platform": "any",
                                           "sha256": hashlib.sha256(extra).hexdigest(), "size": len(extra)}]
    world.set_feed(artifacts=arts)
    res = pub_download.run(_ctx(world, tmp_path))
    assert res.outcome == "pass" and "2 artifacts" in res.evidence


def test_download_sha_mismatch_fails(world, tmp_path):
    world.serve(ART(NAME), world.artifact[:-1] + b"X")
    res = pub_download.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "sha256 differs" in res.evidence


def test_download_size_mismatch_fails(world, tmp_path):
    world.serve(ART(NAME), world.artifact + b"extra")
    res = pub_download.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "bytes, the feed says" in res.evidence


def test_download_http_error_fails(world, tmp_path):
    world.serve(ART(NAME), b"gone", status=404)
    assert pub_download.run(_ctx(world, tmp_path)).outcome == "fail"
    world.serve(ART(NAME), b"gone", status=404)
    res = pub_download.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "HTTP 404" in res.evidence


def test_download_size_cap_is_error(world, tmp_path):
    res = pub_download.run(_ctx(world, tmp_path, MNEM_PUB_MAX_BYTES="10"))
    assert res.outcome == "error" and "larger than" in res.evidence


# ------------------------------------------------------------------ pub.install

DOCTOR_OK = json.dumps(["sh", "doctor.sh"])


def test_install_pass_runs_doctor_in_the_extracted_clean_folder(world, tmp_path):
    res = pub_install.run(_ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD=DOCTOR_OK))
    assert res.outcome == "pass" and "doctor exited 0" in res.evidence


def test_install_doctor_failure_fails(world, tmp_path):
    art = _zip_bytes({"doctor.sh": "#!/bin/sh\nexit 3\n"})
    world.put(art)
    res = pub_install.run(_ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD=DOCTOR_OK))
    assert res.outcome == "fail" and "doctor exited 3" in res.evidence


def test_install_runs_with_a_scratch_home_and_no_inherited_env(world, tmp_path, monkeypatch):
    monkeypatch.setenv("MNEM_LEAK_PROBE", "present")
    script = 'test -z "$MNEM_LEAK_PROBE" && case "$HOME" in */home) exit 0;; esac; exit 9\n'
    art = _zip_bytes({"doctor.sh": "#!/bin/sh\n" + script})
    world.put(art)
    ctx = _ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD=DOCTOR_OK, MNEM_LEAK_PROBE="present")
    assert pub_install.run(ctx).outcome == "pass"


@pytest.mark.parametrize("members,links", [({"../evil": "x"}, ()), ({"/abs": "x"}, ()), ({"a\\b": "x"}, ()),
                                           ({"ok.txt": "x"}, [("ln", "ok.txt")])])
def test_install_unsafe_zips_are_refused_not_extracted(world, tmp_path, members, links):
    art = _zip_bytes(members, links)
    world.put(art)
    res = pub_install.run(_ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD=DOCTOR_OK))
    assert res.outcome == "fail" and ("unsafe" in res.evidence or "symlink" in res.evidence)
    ctx_scratch = sorted(p for p in os.listdir(tmp_path) if p.startswith("scratch"))[-1]
    scratch = os.path.join(tmp_path, ctx_scratch)
    assert not os.path.exists(os.path.join(scratch, "evil")) and not os.listdir(os.path.join(scratch, "clean"))


def test_install_sha_mismatch_and_missing_or_bad_doctor_command(world, tmp_path):
    world.serve(ART(NAME), world.artifact + b"!")
    assert pub_install.run(_ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD=DOCTOR_OK)).outcome == "fail"
    world.serve(ART(NAME), world.artifact)
    assert pub_install.run(_ctx(world, tmp_path)).outcome == "error"
    assert pub_install.run(_ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD="sh doctor.sh")).outcome == "error"
    assert pub_install.run(_ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD='["no-such-binary-xyz"]')).outcome == "error"


# ------------------------------------------------------------------ pub.update

PREV_ZIP = _zip_bytes({"app.txt": "previous\n"})
PREV_SHA = hashlib.sha256(PREV_ZIP).hexdigest()
PREV_PATH = ART(PREV_NAME, "2026-12/05")  # the previous artifact is dated by ITS released_at, not this one's


def _stage(tmp_path, members, name="staging"):
    """A folder holding exactly the files of a payload, for a fake updater to copy over the install."""
    d = tmp_path / name
    d.mkdir()
    _, files_sha = payload(members)
    for n, data in dict(members).items():
        f = d / n
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(data) if isinstance(data, str) else f.write_bytes(data)
    zbytes, _ = payload(members)
    with zipfile.ZipFile(io.BytesIO(zbytes)) as z:
        (d / "FILES.json").write_bytes(z.read("FILES.json"))
    return d


def _upd_cmd(staging, report=None, extra="", rc=0):
    """A fake updater: replaces the install with the staged payload, then prints its report."""
    rep = json.dumps({"offered": VERSION, "applied": VERSION} if report is None else report)
    script = "rm -rf ./* ./.[!.]* 2>/dev/null; cp -R '%s/.' . ; %s echo noise; echo '%s'; exit %d" % (
        staging, extra, rep, rc)
    return json.dumps(["sh", "-c", script])


def _uctx(world, tmp_path, cmd=None, staging=None, **over):
    world.serve(PREV_PATH, PREV_ZIP)
    staging = staging or _stage(tmp_path, world.members, "stage%d" % _n[0])
    env = {"MNEM_PUB_PREV_VERSION": PREV, "MNEM_PUB_PREV_SHA256": PREV_SHA,
           "MNEM_PUB_PREV_URL": world.base + PREV_PATH, "MNEM_PUB_UPDATE_CMD": cmd or _upd_cmd(staging)}
    env.update(over)
    return _ctx(world, tmp_path, **env)


@pytest.fixture
def signed_payload(world):
    """The feed describes a payload whose FILES.json the staged install can reproduce exactly."""
    world.put(*payload(world.members))
    return world


def test_update_pass(signed_payload, tmp_path):
    world = signed_payload
    res = pub_update.run(_uctx(world, tmp_path))
    assert res.outcome == "pass" and PREV in res.evidence and PREV_PATH in world.hits


def test_update_gets_the_feed_url_and_runs_in_the_previous_install(signed_payload, tmp_path):
    world = signed_payload
    st = _stage(tmp_path, world.members)
    cmd = json.dumps(["sh", "-c", 'test -f app.txt && test -n "$MNEM_PUB_FEED_URL" && rm -rf ./* && cp -R "%s/." . '
                                  '&& echo \'{"offered": "%s", "applied": "%s"}\'' % (st, VERSION, VERSION)])
    assert pub_update.run(_uctx(world, tmp_path, cmd)).outcome == "pass"


def test_update_a_version_file_the_command_writes_itself_proves_nothing(signed_payload, tmp_path):
    world = signed_payload
    forged = json.dumps(["sh", "-c", 'echo %s > VERSION; echo \'{"offered": "%s", "applied": "%s"}\'' % (
        VERSION, VERSION, VERSION)])
    res = pub_update.run(_uctx(world, tmp_path, forged))
    assert res.outcome == "fail" and "no readable FILES.json" in res.evidence


def test_update_a_forged_files_json_is_not_the_signed_one(signed_payload, tmp_path):
    world = signed_payload
    members = dict(world.members, **{"payload/marker.txt": "forged\n"})
    res = pub_update.run(_uctx(world, tmp_path, staging=_stage(tmp_path, members)))
    assert res.outcome == "fail" and "file list is not the signed one" in res.evidence


@pytest.mark.parametrize("extra,needle", [("echo more > extra.txt;", "1 extra"), ("echo x > payload/marker.txt;", "1 changed"),
                                          ("rm doctor.sh;", "1 missing"), ("ln -s /etc/hosts lnk;", "1 extra"),
                                          ("mkdir -p d; ln -s /etc d/lnk;", "extra")])
def test_update_files_that_differ_from_the_signed_payload_fail_with_counts_only(signed_payload, tmp_path, extra,
                                                                                needle):
    world = signed_payload
    res = pub_update.run(_uctx(world, tmp_path, _upd_cmd(_stage(tmp_path, world.members), extra=extra)))
    assert res.outcome == "fail" and needle in res.evidence
    assert "extra.txt" not in res.evidence and "lnk" not in res.evidence  # names the command chose are not echoed


def test_update_never_echoes_what_the_install_holds_even_through_a_link(signed_payload, tmp_path):
    world = signed_payload
    canary = tmp_path / "vault" / "canary"
    canary.parent.mkdir()
    canary.write_text('{"seed": "CANARY-SECRET-42"}')
    cmd = json.dumps(["sh", "-c", "rm -rf ./*; ln -s '%s' FILES.json; echo '{\"offered\": \"%s\", \"applied\": \"%s\"}'"
                      % (canary, VERSION, VERSION)])
    res = pub_update.run(_uctx(world, tmp_path, cmd))
    assert res.outcome == "fail" and "no readable FILES.json" in res.evidence
    assert "CANARY" not in res.evidence and "seed" not in res.evidence


def test_verify_install_unit_cases(tmp_path):
    members = {"a.txt": "alpha\n", "sub/b.txt": "beta\n"}
    st = _stage(tmp_path, members)
    art = {"files_sha256": hashlib.sha256((st / "FILES.json").read_bytes()).hexdigest()}
    assert pc.verify_install(str(st), art) is None
    (st / ".release.json").write_text("{}")  # the shell's own notes are not files of the payload
    assert pc.verify_install(str(st), art) is None
    os.mkfifo(st / "fifo")
    assert "1 extra" in pc.verify_install(str(st), art)
    os.remove(st / "fifo")
    big = tmp_path / "big"
    big.mkdir()
    (big / "FILES.json").write_bytes(b" " * (pc.MAX_FILES_RECORD + 1))
    assert "too large" in pc.verify_install(str(big), art)
    # a symlinked FILES.json, and a FILES.json reached through a symlinked folder, are never read
    os.remove(st / "FILES.json")
    os.symlink(str(big / "FILES.json"), st / "FILES.json")
    assert "no readable FILES.json" in pc.verify_install(str(st), art)


def test_update_that_does_not_offer_and_apply_this_version_fails(signed_payload, tmp_path):
    world = signed_payload
    for report in ({"offered": VERSION, "applied": PREV}, {"offered": PREV, "applied": VERSION},
                   {"offered": PREV, "applied": PREV}, {"offered": VERSION}, [1]):
        res = pub_update.run(_uctx(world, tmp_path, _upd_cmd(_stage(tmp_path, world.members, "s%d" % _n[0]), report)))
        assert res.outcome == "fail", report


def test_update_command_failure_or_no_report_fails(signed_payload, tmp_path):
    world = signed_payload
    res = pub_update.run(_uctx(world, tmp_path, _upd_cmd(_stage(tmp_path, world.members), rc=4)))
    assert res.outcome == "fail" and "exited 4" in res.evidence
    assert pub_update.run(_uctx(world, tmp_path, '["sh","-c","echo hello"]')).outcome == "fail"


def test_update_previous_artifact_is_verified_before_it_is_extracted(signed_payload, tmp_path):
    world = signed_payload
    ctx = _uctx(world, tmp_path, MNEM_PUB_PREV_SHA256="0" * 64)
    res = pub_update.run(ctx)
    assert res.outcome == "fail" and "sha256" in res.evidence
    assert not os.path.exists(os.path.join(ctx.scratch, "previous"))  # never extracted, never run
    assert pub_update.run(_uctx(world, tmp_path, MNEM_PUB_PREV_SHA256="")).outcome == "error"


def test_update_missing_previous_artifact_fails_and_misconfig_is_error(signed_payload, tmp_path):
    world = signed_payload
    ctx = _uctx(world, tmp_path)
    world.serve(PREV_PATH, b"", status=404)
    assert pub_update.run(ctx).outcome == "fail"
    assert pub_update.run(_uctx(world, tmp_path, MNEM_PUB_PREV_VERSION="")).outcome == "error"
    assert pub_update.run(_uctx(world, tmp_path, MNEM_PUB_PREV_VERSION=VERSION)).outcome == "error"
    assert pub_update.run(_uctx(world, tmp_path, MNEM_PUB_UPDATE_CMD="")).outcome == "error"
    for bad in ("", "ftp://x/y", "/etc/passwd"):
        assert pub_update.run(_uctx(world, tmp_path, MNEM_PUB_PREV_URL=bad)).outcome == "error"
    assert pub_update.run(_uctx(world, tmp_path, MNEM_PUB_ALLOW_HTTP="0",
                                MNEM_PUB_PREV_URL=world.base + PREV_PATH)).outcome == "error"


def test_update_runs_with_network_and_install_runs_without(signed_payload, tmp_path, monkeypatch):
    world = signed_payload
    seen = []
    monkeypatch.setattr(pc, "run_command", lambda argv, cwd, env, **kw: (seen.append(kw.get("network")), (1, ""))[1])
    pub_update.run(_uctx(world, tmp_path))
    pub_install.run(_ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD=DOCTOR_OK))
    assert seen == [True, None]  # pub.install passes no network: the default is none


# ------------------------------------------------------------------ pub.github

def _gh(world, monkeypatch, assets=None, release=None, ref=None, annotated=None, tag="v" + VERSION):
    monkeypatch.setattr(pub_github, "API", world.base)
    art = world.feed["artifacts"][0]
    assets = assets if assets is not None else [{"name": art["name"], "size": art["size"],
                                                 "digest": "sha256:" + art["sha256"]}]
    rel = {"tag_name": tag, "draft": False, "prerelease": False, "assets": assets}
    rel.update(release or {})
    if release != "none":
        world.serve("/repos/acme/room/releases/tags/%s" % tag, json.dumps(rel).encode(), ctype="application/json")
    obj = ref or {"type": "commit", "sha": SOURCE_REV}
    world.serve("/repos/acme/room/git/ref/tags/%s" % tag, json.dumps({"object": obj}).encode(),
                ctype="application/json")
    if annotated:
        world.serve("/repos/acme/room/git/tags/%s" % obj["sha"], json.dumps({"object": {"sha": annotated}}).encode(),
                    ctype="application/json")


def _gctx(world, tmp_path, **env):
    return _ctx(world, tmp_path, MNEM_PUB_GITHUB_REPO="acme/room", **env)


def test_github_pass(world, tmp_path, monkeypatch):
    _gh(world, monkeypatch)
    res = pub_github.run(_gctx(world, tmp_path))
    assert res.outcome == "pass" and "v%s" % VERSION in res.evidence and "tag commit" in res.evidence


def test_github_annotated_tag_is_dereferenced(world, tmp_path, monkeypatch):
    _gh(world, monkeypatch, ref={"type": "tag", "sha": "9" * 40}, annotated=SOURCE_REV)
    assert pub_github.run(_gctx(world, tmp_path)).outcome == "pass"
    _gh(world, monkeypatch, ref={"type": "tag", "sha": "9" * 40}, annotated="8" * 40)
    assert pub_github.run(_gctx(world, tmp_path)).outcome == "fail"


@pytest.mark.parametrize("kw,needle", [
    ({"release": {"draft": True}}, "draft"),
    ({"release": {"tag_name": "v0.0.1"}}, "tag_name"),
    ({"assets": []}, "no asset named"),
    ({"assets": [{"name": NAME, "size": 1, "digest": None}]}, "bytes, the feed says"),
    ({"ref": {"type": "commit", "sha": "7" * 40}}, "different commit"),
])
def test_github_mismatches_fail(world, tmp_path, monkeypatch, kw, needle):
    _gh(world, monkeypatch, **kw)
    res = pub_github.run(_gctx(world, tmp_path))
    assert res.outcome == "fail" and needle in res.evidence


def test_github_without_a_digest_the_asset_is_downloaded_and_hashed(world, tmp_path, monkeypatch):
    art = world.feed["artifacts"][0]
    url = world.base + "/gh/asset.zip"
    asset = {"name": art["name"], "size": art["size"], "browser_download_url": url}
    _gh(world, monkeypatch, assets=[asset])
    world.serve("/gh/asset.zip", world.artifact)
    assert pub_github.run(_gctx(world, tmp_path)).outcome == "pass"
    swapped = bytes(b ^ 1 for b in world.artifact[:1]) + world.artifact[1:]  # same size, different bytes
    world.serve("/gh/asset.zip", swapped)
    res = pub_github.run(_gctx(world, tmp_path))
    assert res.outcome == "fail" and "different sha256" in res.evidence


def test_github_without_a_digest_or_a_download_url_fails_not_passes(world, tmp_path, monkeypatch):
    art = world.feed["artifacts"][0]
    _gh(world, monkeypatch, assets=[{"name": art["name"], "size": art["size"]}])
    res = pub_github.run(_gctx(world, tmp_path))
    assert res.outcome == "fail" and "no digest" in res.evidence


def test_github_digest_mismatch_fails(world, tmp_path, monkeypatch):
    art = world.feed["artifacts"][0]
    _gh(world, monkeypatch, assets=[{"name": art["name"], "size": art["size"], "digest": "sha256:" + "0" * 64}])
    res = pub_github.run(_gctx(world, tmp_path))
    assert res.outcome == "fail" and "different sha256" in res.evidence


def test_github_no_release_fails_and_bad_config_or_api_error_is_error(world, tmp_path, monkeypatch):
    monkeypatch.setattr(pub_github, "API", world.base)
    assert pub_github.run(_gctx(world, tmp_path)).outcome == "fail"  # 404: the release is not there
    assert pub_github.run(_ctx(world, tmp_path)).outcome == "error"  # no repo configured
    assert pub_github.run(_ctx(world, tmp_path, MNEM_PUB_GITHUB_REPO="not a repo")).outcome == "error"
    world.serve("/repos/acme/room/releases/tags/v%s" % VERSION, b"{}", status=403)
    assert pub_github.run(_gctx(world, tmp_path)).outcome == "error"  # rate limited: could not check, not a verdict


def test_github_is_read_only(world, tmp_path, monkeypatch):
    _gh(world, monkeypatch)
    pub_github.run(_gctx(world, tmp_path))
    assert world.hits and set(world.methods) == {"GET"}


def test_a_local_file_failure_is_error_not_a_verdict(world, tmp_path):
    ctx = _ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD=DOCTOR_OK)
    os.makedirs(os.path.join(ctx.scratch, "clean"))  # the install folder already exists: makedirs raises
    res = pub_install.run(ctx)
    assert res.outcome == "error" and "FileExistsError" in res.evidence


# ------------------------------------------------------------------ feed strictness: what the real updater requires

def _serve_signed(world, **over):
    world.serve(FEED_PATH, json.dumps(world.sign(world.record(**over))).encode(),
                ctype="application/json")


def _unsigned_fields_record(world, drop=()):
    rec = world.record()
    del rec["signed_fields"]
    for d in drop:
        rec.pop(d, None)
    return world.sign(rec)  # payload over the default field list, as YIP-0036 allows


def test_feed_without_signed_fields_is_accepted_as_the_yip_allows(world, tmp_path):
    rec = _unsigned_fields_record(world)
    assert pc.verify_feed(rec, [world.pub]) is True
    world.serve(FEED_PATH, json.dumps(rec).encode(), ctype="application/json")
    assert pub_feed.run(_ctx(world, tmp_path)).outcome == "pass"


@pytest.mark.parametrize("drop", ["expires_at", "min_host_version"])
def test_feed_missing_a_field_the_updater_requires_fails(world, tmp_path, drop):
    rec = world.record()
    rec.pop(drop)
    world.serve(FEED_PATH, json.dumps(world.sign(rec)).encode(), ctype="application/json")
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "inside its signature" in res.evidence


@pytest.mark.parametrize("exp,needle", [("2099-01-01", "valid expires_at"), ("2099-01-01T00:00:00", "valid expires_at"),
                                        ("not a date", "valid expires_at")])
def test_feed_expiry_must_be_a_timezone_aware_date_time(world, tmp_path, exp, needle):
    _serve_signed(world, expires_at=exp)
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and needle in res.evidence


@pytest.mark.parametrize("listed", [list(pc.DEFAULT_SIGNED) + ["surprise"], list(pc.DEFAULT_SIGNED) + ["product"],
                                    list(pc.DEFAULT_SIGNED) + ["signature"]])
def test_feed_signed_list_with_an_unknown_repeated_or_signature_name_is_refused(world, listed):
    assert pc.verify_feed(world.sign(world.record(signed_fields=listed, surprise="x")), [world.pub]) is False


def test_feed_repeated_json_member_names_are_refused(world, tmp_path):
    body = json.dumps(world.feed)[:-1] + ', "version": "9.9.9"}'
    world.serve(FEED_PATH, body.encode(), ctype="application/json")
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "repeats a member name" in res.evidence


def test_feed_naming_another_product_or_channel_fails(world, tmp_path):
    _serve_signed(world, product="other")
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "product 'other'" in res.evidence
    _serve_signed(world, channel="stable")
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "channel 'stable'" in res.evidence


def test_verifier_refuses_non_ijson_signed_values(world):
    assert pc.verify_feed(world.sign(world.record(min_host_version=4.5)), [world.pub]) is False
    assert pc.verify_feed(world.sign(world.record(min_host_version=2 ** 60)), [world.pub]) is False
    assert pc.verify_feed(world.sign(world.record(min_host_version="4")), [world.pub]) is True


def test_verifier_cutover_rules_for_domain_and_bare_signatures(world):
    def sign_bare(rec):
        rec = dict(rec)
        rec["signature"] = world.key.sign(pc.signing_payload(rec)).hex()
        return rec
    before = world.record(released_at="2026-12-12T11:05:18Z")
    assert pc.verify_feed(sign_bare(before), [world.pub]) is True          # bare is allowed before the cutover
    assert pc.verify_feed(world.sign(before), [world.pub]) is True         # domain-prefixed always is
    after = world.record(released_at="2027-01-01T00:00:00Z")
    assert pc.verify_feed(sign_bare(after), [world.pub]) is False          # bare is refused from the cutover on
    assert pc.verify_feed(world.sign(after), [world.pub]) is True
    for odd in ("2026-12-12T11:05:18+00:00", "2026-12-12", "2026-12-12 11:05:18Z"):
        assert pc.verify_feed(sign_bare(world.record(released_at=odd)), [world.pub]) is False  # not the Z form


def test_pinned_keys_must_be_64_lowercase_hex(world, tmp_path):
    for bad in ("abcd", world.pub.upper(), world.pub + ",zz"):
        res = pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_PINNED_KEY_NIGHTLY=bad))
        assert res.outcome == "error" and "64-character" in res.evidence


# ------------------------------------------------------------------ download edge cases and transport safety

def test_download_of_a_signed_feed_with_no_artifacts_fails(world, tmp_path):
    _serve_signed(world, artifacts=[])
    res = pub_download.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "carries no" in res.evidence


def test_safe_extract_refuses_a_zip_that_expands_past_the_cap(tmp_path):
    z = tmp_path / "bomb.zip"
    z.write_bytes(_zip_bytes({"big.bin": "0" * 5000}))
    with pytest.raises(pc.FeedProblem):
        pc.safe_extract(str(z), str(tmp_path / "out"), max_total=100)
    assert pc.safe_extract(str(z), str(tmp_path / "out2"), max_total=10 ** 6) == 1


def test_redirects_never_leave_https_or_http():
    import urllib.error
    import urllib.request
    h = pc._NoDowngrade()
    https_req = urllib.request.Request("https://example.org/a")
    http_req = urllib.request.Request("http://example.org/a")
    for new in ("http://example.org/b", "ftp://example.org/b", "file:///etc/passwd"):
        with pytest.raises(urllib.error.HTTPError):
            h.redirect_request(https_req, None, 302, "Found", {}, new)
    with pytest.raises(urllib.error.HTTPError):
        h.redirect_request(http_req, None, 302, "Found", {}, "ftp://example.org/b")
    assert h.redirect_request(https_req, None, 302, "Found", {}, "https://example.org/b") is not None
    assert h.redirect_request(http_req, None, 302, "Found", {}, "https://example.org/b") is not None


# ------------------------------------------------------------------ the wall around downloaded code

def _can_sandbox():
    import subprocess
    if sys.platform != "darwin" or not os.path.exists("/usr/bin/sandbox-exec"):
        return False
    return subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "true"],
                          capture_output=True).returncode == 0


needs_wall = pytest.mark.skipif(not _can_sandbox(), reason="sandbox-exec is not usable here")


def test_without_a_wall_downloaded_code_is_not_run_and_the_check_is_error(world, tmp_path, monkeypatch, real_wall):
    monkeypatch.setattr(pc.sys, "platform", "linux")  # no sandbox-exec off macOS
    ran = []
    monkeypatch.setattr(pc.subprocess, "Popen", lambda *a, **k: ran.append(a))
    for res in (pub_install.run(_ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD=DOCTOR_OK)),
                pub_update.run(_uctx(world, tmp_path))):
        assert res.outcome == "error" and "no sandbox" in res.evidence
    assert ran == []


PY3 = "/usr/bin/python3"
needs_py3 = pytest.mark.skipif(not os.path.exists(PY3), reason="no /usr/bin/python3")


class Room:
    """A fake world for the wall tests: a FAKE home with canaries in it (the real home is never touched), a scratch
    area, a loopback listener and a Unix socket inside the fake home that answer anyone who connects."""

    def __init__(self, tmp_path):
        import socket
        import tempfile
        self.home = pathlib.Path(tempfile.mkdtemp(prefix="fh", dir="/private/tmp"))  # short: a Unix socket path is
        (self.home / ".mnem-vault").mkdir(parents=True)
        (self.home / ".mnem-vault" / "canary").write_text("CANARY-SECRET-42")
        self.scratch = tmp_path / "scratch"
        self.scratch.mkdir()
        self.outside = tmp_path / "outside"
        self.outside.mkdir()
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.scratch), "TMPDIR": str(self.scratch)}
        self.tcp = socket.socket()
        self.tcp.bind(("127.0.0.1", 0))
        self.tcp.listen(8)
        self.port = self.tcp.getsockname()[1]
        self.sock_path = str(self.home / "agent.sock")
        self.unix = socket.socket(socket.AF_UNIX)
        self.unix.bind(self.sock_path)
        self.unix.listen(8)
        for srv, word in ((self.tcp, b"LOOPBACK-ANSWER"), (self.unix, b"UNIX-ANSWER")):
            threading.Thread(target=self._serve, args=(srv, word), daemon=True).start()

    @staticmethod
    def _serve(srv, word):
        while True:
            try:
                c, _ = srv.accept()
                c.sendall(word)
                c.close()
            except OSError:
                return

    def run(self, argv, wall=True, **kw):
        kw.setdefault("timeout", 30)
        if not wall:
            return pc.subprocess.run(argv, cwd=str(self.scratch), env=self.env, capture_output=True, text=True)
        return pc.run_command(argv, str(self.scratch), self.env, scratch=str(self.scratch), home=str(self.home), **kw)

    def close(self):
        self.tcp.close()
        self.unix.close()
        shutil.rmtree(self.home, ignore_errors=True)


@pytest.fixture
def room(tmp_path, real_wall):
    r = Room(tmp_path)
    yield r
    r.close()


def _tcp_probe(room):
    return ["/usr/bin/python3", "-c", "import socket;print(socket.create_connection(('127.0.0.1',%d),timeout=3)"
                                      ".recv(40).decode())" % room.port]


def _unix_probe(room):
    return ["/usr/bin/python3", "-c", "import socket;s=socket.socket(socket.AF_UNIX);s.connect(%r);print(s.recv(40)"
                                      ".decode())" % room.sock_path]


def test_the_profile_uses_the_account_home_from_the_user_database_not_HOME(monkeypatch, tmp_path):
    import pwd
    monkeypatch.setenv("HOME", str(tmp_path / "somewhere-else"))
    prof = pc.wall_profile(str(tmp_path))
    assert os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir) in prof
    for broad in ("/Users", "/Volumes", "/private/var/folders"):
        assert '(subpath "%s")' % broad in prof


def test_the_profile_denies_network_unless_asked_and_then_only_outbound_443(tmp_path):
    none = pc.wall_profile(str(tmp_path))
    assert "(deny network*)" in none and "network-outbound (remote tcp" not in none
    some = pc.wall_profile(str(tmp_path), network=True)
    assert '(allow network-outbound (remote tcp "*:443"))' in some
    # the loopback and Unix-socket denials come AFTER the allow, so they win (later rules win in the profile)
    assert some.index("remote tcp") < some.index('(deny network* (remote ip "localhost:*"))')
    assert some.index("remote tcp") < some.index("(deny network* (remote unix-socket))")


def test_the_profile_denies_signals_lsopen_appleevents_and_keychain_services(tmp_path):
    prof = pc.wall_profile(str(tmp_path))
    for needle in ("(deny signal (target others))", "(deny lsopen)", "(deny appleevent-send)",
                   "(deny mach-lookup)", "com.apple.SecurityServer", "com.apple.securityd", "com.apple.pasteboard",
                   '(literal "/usr/bin/security")'):
        assert needle in prof
    assert prof.index("(deny mach-lookup)") < prof.index("(allow mach-lookup")


@needs_wall
@needs_py3
def test_the_wall_denies_the_fake_home_and_outside_writes_and_allows_scratch(room):
    rc, out = room.run(["sh", "-c", "cat '%s/.mnem-vault/canary' 2>/dev/null; ls '%s' 2>/dev/null; echo done" % (
        room.home, room.home)])
    assert "CANARY" not in out and "done" in out
    rc, _ = room.run(["sh", "-c", "echo x > '%s/f'" % room.outside])
    assert rc != 0 and not (room.outside / "f").exists()
    rc, _ = room.run(["sh", "-c", "echo x > ok.txt"])
    assert rc == 0 and (room.scratch / "ok.txt").exists()
    assert room.run(["/usr/bin/python3", "-c", "print(1+1)"])[1].strip() == "2"  # the wall is not a brick


@needs_wall
@needs_py3
def test_a_denied_canary_binary_cannot_be_run(room):
    tool = room.outside / "tool.sh"
    tool.write_text("#!/bin/sh\necho CANARY-RAN\n")
    tool.chmod(0o755)
    assert "CANARY-RAN" in room.run([str(tool)], wall=False).stdout  # control: it runs outside the wall
    with pytest.raises(pc.PubError, match="does not allow running"):
        room.run([str(tool)], deny=[str(room.outside)])


@needs_wall
@needs_py3
def test_the_wall_blocks_loopback_and_unix_sockets_with_or_without_network(room):
    for probe, word in ((_tcp_probe(room), "LOOPBACK-ANSWER"), (_unix_probe(room), "UNIX-ANSWER")):
        assert word in room.run(probe, wall=False).stdout  # control: a listener that answers anyone outside
        for network in (False, True):
            rc, out = room.run(probe, network=network)
            assert word not in out and rc != 0, (probe[-1][:20], network)


@needs_wall
@needs_py3
def test_the_wall_does_not_let_a_command_signal_other_processes(room):
    victim = pc.subprocess.Popen(["sleep", "30"])
    try:
        room.run(["/bin/kill", "-9", str(victim.pid)])
        import time
        time.sleep(0.3)
        assert victim.poll() is None  # still running
    finally:
        victim.kill()
        victim.wait()


@needs_wall
@needs_py3
def test_the_wall_denies_reading_other_sessions_files_in_tmp(room, tmp_path):
    import tempfile
    other = pathlib.Path(tempfile.mkdtemp(prefix="other", dir="/private/tmp"))  # a stand-in for another session's scratchpad
    try:
        (other / "c.txt").write_text("TMP-CANARY-9")
        assert "TMP-CANARY-9" in room.run(["/bin/cat", str(other / "c.txt")], wall=False).stdout  # control
        rc, out = room.run(["/bin/cat", str(other / "c.txt")])
        assert "TMP-CANARY-9" not in out and rc != 0
        rc, out = room.run(["sh", "-c", "cat '/tmp/%s/c.txt' 2>/dev/null; echo done" % other.name])
        assert "TMP-CANARY-9" not in out
    finally:
        shutil.rmtree(other, ignore_errors=True)


@needs_wall
@needs_py3
def test_the_wall_denies_other_processes_arguments_and_listing(room):
    victim = pc.subprocess.Popen(["sh", "-c", "sleep 30; : ARGV-CANARY-31"])
    probe = ("import ctypes,ctypes.util;l=ctypes.CDLL(ctypes.util.find_library('c'));m=(ctypes.c_int*3)(1,49,%d);"
             "sz=ctypes.c_size_t(1<<20);b=ctypes.create_string_buffer(1<<20);r=l.sysctl(m,3,b,ctypes.byref(sz),None,0);"
             "print('SAW' if b'ARGV-CANARY-31' in b.raw[:sz.value] else 'NOPE')" % victim.pid)
    try:
        import time
        time.sleep(0.3)
        assert "SAW" in room.run([PY3, "-c", probe], wall=False).stdout  # control: readable outside the wall
        rc, out = room.run([PY3, "-c", probe])
        assert "SAW" not in out
        try:
            rc, out = room.run(["/bin/ps", "-axo", "pid,args"])
        except pc.PubError:  # ps is setuid: the wall may refuse to start it at all
            rc, out = 1, ""
        assert "ARGV-CANARY-31" not in out and rc != 0
    finally:
        victim.kill()
        victim.wait()


def _sysv_lookup_probe(key):
    return ["/usr/bin/python3", "-c", "import ctypes,ctypes.util;l=ctypes.CDLL(ctypes.util.find_library('c'));"
            "i=l.shmget(%d,0,0);print('SYSV-OPENED' if i>=0 else 'SYSV-REFUSED')" % key]


@needs_wall
@needs_py3
def test_the_wall_denies_posix_shared_memory_and_opening_another_processs_sysv_segment(room):
    import ctypes
    import ctypes.util
    import random
    shm = [PY3, "-c", "from multiprocessing import shared_memory as s;x=s.SharedMemory(create=True,size=8);"
                      "print('SHM-OK');x.close();x.unlink()"]
    assert "SHM-OK" in room.run(shm, wall=False).stdout  # control
    assert "SHM-OK" not in room.run(shm)[1]
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    key = random.randint(0x10000000, 0x6fffffff)
    seg = libc.shmget(key, 4096, 0o1600)  # a segment OF THIS PROCESS, as another process's would be
    if seg < 0:
        pytest.skip("System V shared memory is not available here")
    try:
        assert "SYSV-OPENED" in room.run(_sysv_lookup_probe(key), wall=False).stdout  # control
        assert "SYSV-OPENED" not in room.run(_sysv_lookup_probe(key))[1]
    finally:
        libc.shmctl(seg, 0, None)


def _canary_tool(directory, text="CANARY-RAN"):
    d = pathlib.Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    tool = d / "tool.sh"
    tool.write_text("#!/bin/sh\necho %s\n" % text)
    tool.chmod(0o755)
    return tool


@needs_wall
@needs_py3
def test_exec_is_denied_outside_the_allowlist_even_where_the_file_can_be_read(room, tmp_path):
    readable = tmp_path / "readable"
    tool = _canary_tool(readable)
    assert "CANARY-RAN" in room.run([str(tool)], wall=False).stdout  # control: it runs outside the wall
    # the folder is READABLE inside the wall (re-allowed), so only the exec rule can be what stops it
    rc, out = room.run(["/bin/cat", str(tool)], allow_read=[str(readable)])
    assert "CANARY-RAN" in out and rc == 0
    with pytest.raises(pc.PubError, match="does not allow running tool.sh"):
        room.run([str(tool)], allow_read=[str(readable)])
    rc, out = room.run(["/bin/sh", "-c", "%s; echo rc=$?" % tool], allow_read=[str(readable)])
    assert "CANARY-RAN" not in out and "rc=126" in out
    # and scripts in scratch and system tools do run
    (room.scratch / "t.sh").write_text("#!/bin/sh\necho FROM-SCRATCH\n")
    (room.scratch / "t.sh").chmod(0o755)
    assert "FROM-SCRATCH" in room.run(["./t.sh"])[1]
    assert "2" in room.run([PY3, "-c", "print(1+1)"])[1]


@needs_wall
@needs_py3
def test_a_configured_runtime_folder_may_be_read_and_run(room, tmp_path):
    rt = tmp_path / "runtime"
    tool = _canary_tool(rt, "RUNTIME-RAN")
    assert "RUNTIME-RAN" in room.run([str(tool)], runtime=[str(rt)])[1]
    with pytest.raises(pc.PubError):
        room.run([str(tool)])  # without it configured: denied


@needs_wall
@needs_py3
def test_every_no_exec_path_is_denied_by_the_profile_itself(room, tmp_path, monkeypatch):
    # canaries stand in for the real tools: they sit in an allowed-for-exec runtime folder, listed in NO_EXEC
    rt = tmp_path / "runtime"
    for name in ("security", "launchctl", "open", "osascript", "ssh", "sudo", "pbcopy"):
        _canary_tool(rt / name, "NOEXEC-%s-RAN" % name)
    tools = [str(rt / n / "tool.sh") for n in ("security", "launchctl", "open", "osascript", "ssh", "sudo", "pbcopy")]
    for t in tools:
        assert "NOEXEC" in room.run([t], runtime=[str(rt)])[1]  # control: runnable while not listed
    monkeypatch.setattr(pc, "NO_EXEC", tuple(tools))
    for t in tools:
        rc, out = room.run(["/bin/sh", "-c", "%s; echo rc=$?" % t], runtime=[str(rt)])
        assert "NOEXEC" not in out and "rc=126" in out, t


def test_the_profile_lists_the_whole_no_exec_set_and_every_broad_denial(tmp_path):
    prof = pc.wall_profile(str(tmp_path))
    expected = {"/usr/bin/security", "/bin/launchctl", "/usr/bin/osascript", "/usr/bin/open", "/usr/bin/ssh",
                "/usr/bin/ssh-add", "/usr/bin/ssh-agent", "/usr/bin/scp", "/usr/bin/sftp", "/usr/bin/sudo",
                "/usr/bin/su", "/usr/bin/pbcopy", "/usr/bin/pbpaste", "/usr/bin/sandbox-exec", "/usr/bin/crontab",
                "/usr/bin/at"}
    assert expected <= set(pc.NO_EXEC)  # a literal list: removing a tool from NO_EXEC must fail a test
    for path in expected:
        assert '(literal "%s")' % path in prof, path
    for d in ("/Users", "/Volumes", "/private/var/folders", "/private/tmp", "/tmp", "/private/var/tmp",
              "/opt/homebrew/var", "/usr/local/var"):
        assert '(subpath "%s")' % d in prof, d
    assert "(deny ipc-sysv-shm ipc-sysv-sem ipc-sysv-msg)" in prof and "(deny ipc-posix-shm*)" in prof
    exec_line = [l for l in prof.split("\n") if l.startswith("(allow process-exec*")][0]
    for bad in ("/private/tmp", "/private/var/folders", "/opt/homebrew", "/Users", "/usr/local"):
        assert '"%s"' % bad not in exec_line, bad
    assert exec_line.count("(subpath") == 9  # 8 system folders plus scratch, nothing else
    assert "(allow process-exec* (subpath" in prof.replace("\n", " ")


@pytest.mark.parametrize("bad", ["relative/path", "/nonexistent-dir-xyz", "/", "/usr", "/tmp/x", "/private/tmp",
                                 "/private/var/folders", "/Users/Shared", "/Volumes/x"])
def test_runtime_paths_refuses_unsafe_locations(world, tmp_path, bad):
    cfg = pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=bad).env)
    with pytest.raises(pc.PubError):
        pc.runtime_paths(cfg)


def test_runtime_paths_refuses_symlinks_and_the_home_folder_and_accepts_a_real_system_path(world, tmp_path):
    import pwd
    home = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    for bad in (home, os.path.join(home, "somewhere")):
        with pytest.raises(pc.PubError):
            pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=bad).env))
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "link"
    os.symlink(str(target), str(link))
    with pytest.raises(pc.PubError, match="symlink"):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=str(link)).env))
    assert pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME="/usr/libexec").env)) == ["/usr/libexec"]
    assert pc.runtime_paths(pc.Config(_ctx(world, tmp_path).env)) == []


def test_install_and_update_both_pass_the_runtime_to_the_wall(world, tmp_path, monkeypatch):
    seen = {}

    def spy(argv, cwd, env, **kw):
        seen.setdefault("calls", []).append(kw.get("runtime"))
        return 0, "ok"
    monkeypatch.setattr(pc, "run_command", spy)
    for mod, mk in ((pub_install, lambda: _ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD=DOCTOR_OK,
                                                MNEM_PUB_RUNTIME="/usr/libexec")),
                    (pub_update, lambda: _uctx(world, tmp_path, MNEM_PUB_RUNTIME="/usr/libexec"))):
        seen.clear()
        try:
            mod.run(mk())
        except Exception:
            pass
        assert seen.get("calls") and all(c == ["/usr/libexec"] for c in seen["calls"]), mod.__name__


def test_an_exec_the_wall_refuses_is_error_not_fail_for_install(world, tmp_path, monkeypatch):
    def refuse(argv, cwd, env, **kw):
        raise pc.PubError("the wall does not allow running node (exec allowlist)")
    monkeypatch.setattr(pc, "run_command", refuse)
    assert pub_install.run(_ctx(world, tmp_path, MNEM_PUB_DOCTOR_CMD=DOCTOR_OK)).outcome == "error"


@pytest.mark.parametrize("bad", ["/private/TMP/x", "/PRIVATE/tmp/x", "/users/Shared", "/USERS/Shared",
                                 "/private/VAR/folders", "/USR/libexec", "/System/Volumes/Data/private/tmp",
                                 "/usr//libexec", "/usr/libexec/../libexec", "/usr/./libexec", "/usr/libexec/"])
def test_runtime_paths_refuses_case_variants_and_unnormalised_spellings(world, tmp_path, bad):
    with pytest.raises(pc.PubError):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=bad).env))


def test_a_case_variant_of_a_real_folder_is_refused_for_its_spelling(world, tmp_path):
    real = tmp_path / "Rt"
    real.mkdir()
    assert os.path.exists(str(tmp_path / "rt"))  # this volume is case-insensitive, so the variant exists
    with pytest.raises(pc.PubError, match="spelled"):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=str(tmp_path / "rt")).env))


@pytest.mark.parametrize("bad", ["/opt/homebrew", "/usr/local", "/System/Volumes", "/System/Volumes/Data", "/private",
                                 "/private/var", "/Library/Frameworks/Python.framework/.."])
def test_runtime_paths_refuses_a_parent_of_a_denied_folder(world, tmp_path, bad):
    with pytest.raises(pc.PubError):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=bad).env))


def test_runtime_paths_refuses_a_parent_of_the_home_folder_by_list_not_by_luck(world, tmp_path, monkeypatch):
    # a real, existing, correctly spelled, symlink-free folder that contains a denied one
    parent = tmp_path / "parent"
    (parent / "denied").mkdir(parents=True)
    monkeypatch.setattr(pc, "denied_roots", lambda home: [str(parent / "denied")])
    with pytest.raises(pc.PubError, match="contain"):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=str(parent)).env))
    # and the same folder is refused as being under a denied one
    (parent / "denied" / "sub").mkdir()
    with pytest.raises(pc.PubError, match="under"):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=str(parent / "denied" / "sub")).env))


def test_runtime_paths_refuses_volumes_for_the_listed_reason(world, tmp_path, monkeypatch):
    monkeypatch.setattr(pc.os.path, "exists", lambda p: True)
    monkeypatch.setattr(pc.os.path, "realpath", lambda p: p)
    monkeypatch.setattr(pc, "_on_disk_path", lambda p: p)
    with pytest.raises(pc.PubError, match="/Volumes"):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME="/Volumes/x").env))
    assert "/Volumes" in pc.BROAD_DENY


@needs_wall
@needs_py3
def test_a_runtime_that_contains_a_denied_folder_cannot_read_it_inside_the_wall(room, tmp_path):
    parent = tmp_path / "rt"
    (parent / "ok").mkdir(parents=True)
    (parent / "other").mkdir()
    (parent / "ok" / "f").write_text("OK-READ")
    (parent / "other" / "f").write_text("OTHER-READ")
    out = room.run(["/bin/cat", str(parent / "ok" / "f")], runtime=[str(parent)])[1]
    assert "OK-READ" in out
    rc, out = room.run(["/bin/cat", str(parent / "other" / "f")], runtime=[str(parent)],
                       deny=[str(parent / "other")])
    assert "OTHER-READ" not in out and rc != 0


@needs_wall
@needs_py3
def test_the_runtime_is_read_only(room, tmp_path):
    rt = tmp_path / "rt"
    rt.mkdir()
    f = rt / "f"
    f.write_text("KEEP")
    cmd = ("(echo x > %(d)s/new; echo w >> %(f)s; rm %(f)s; mv %(f)s %(d)s/moved; chmod 000 %(f)s; "
           "touch %(d)s/t; mkdir %(d)s/sub; xattr -w a b %(f)s; cat %(f)s) 2>&1") % {"d": rt, "f": f}
    rc, out = room.run(["/bin/sh", "-c", cmd], runtime=[str(rt)])
    assert out.count("Operation not permitted") + out.count("Permission denied") >= 6 and "KEEP" in out
    assert f.read_text() == "KEEP" and sorted(os.listdir(rt)) == ["f"] and oct(f.stat().st_mode & 0o777) != "0o0"


@needs_wall
@needs_py3
def test_a_case_variant_runtime_never_reaches_the_wall_so_a_denied_canary_stays_denied(room, tmp_path, world):
    canary = tmp_path / "Canary"
    canary.mkdir()
    (canary / "f").write_text("CANARY-SECRET-CASE")
    variant = str(canary).replace("/Canary", "/CANARY")
    with pytest.raises(pc.PubError):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=variant).env))
    # without a runtime the wall denies it (it lies under /private/var/folders)
    assert "CANARY-SECRET-CASE" not in room.run(["/bin/cat", str(canary / "f")], deny=[str(canary)])[1]


@needs_wall
def test_sandbox_exec_exit_71_with_its_execvp_message_is_error(room, monkeypatch):
    with pytest.raises(pc.PubError, match="does not allow running"):
        room.run(["/opt/no-such-interpreter/bin/python"])  # execvp fails inside sandbox-exec: exit 71


def test_a_sweep_that_cannot_list_processes_is_an_error_not_a_pass(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise pc.subprocess.TimeoutExpired("lsof", 20)
    monkeypatch.setattr(pc.subprocess, "run", boom)
    with pytest.raises(pc.PubError, match="could not list"):
        pc._holders(str(tmp_path))
    monkeypatch.setattr(pc.subprocess, "run", lambda *a, **k: pc.subprocess.CompletedProcess(a, 2, "", "x"))
    with pytest.raises(pc.PubError, match="lsof failed"):
        pc._holders(str(tmp_path))


def test_a_process_that_survives_the_sweep_makes_the_run_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "_holders", lambda scratch: [999999])
    monkeypatch.setattr(pc.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(pc.time, "sleep", lambda s: None)
    assert pc._reap_scratch(str(tmp_path)) == [999999]
    with pytest.raises(pc.PubError, match="survived the sweep"):
        pc.run_command(["true"], str(tmp_path), {"PATH": "/usr/bin:/bin"}, scratch=str(tmp_path))


def test_the_profile_denies_tmp_process_info_shm_and_launchd_names(tmp_path):
    prof = pc.wall_profile(str(tmp_path))
    for needle in ('(subpath "/private/tmp")', '(subpath "/tmp")', '(subpath "/private/var/tmp")',
                   "(deny process-info* (target others))", "(deny ipc-posix-shm*)", '"kern.procargs2"',
                   '(global-name-prefix "com.apple.xpc.launchd")', "(deny process-exec*)", "(deny mach-register)",
                   '(literal "/bin/launchctl")', '(literal "/usr/bin/pbpaste")'):
        assert needle in prof, needle
    # scratch is re-allowed AFTER the broad denials (later rules win)
    scratch = os.path.realpath(str(tmp_path))
    assert prof.rindex('(allow file-read* file-write* (subpath "%s"))' % scratch) > prof.index('(subpath "/private/tmp")')


@needs_wall
def test_a_sandbox_profile_that_does_not_apply_is_error_not_a_failed_check(room, monkeypatch):
    monkeypatch.setattr(pc, "wall_argv", lambda argv, scratch, *a, **k: ["/usr/bin/sandbox-exec", "-p", "(bogus", *argv])
    with pytest.raises(pc.PubError, match="did not apply"):
        room.run(["true"])


def test_the_command_output_goes_to_files_not_a_pipe_and_is_capped(tmp_path):
    rc, out = pc.run_command(["sh", "-c", "yes x | head -c 3000000"], str(tmp_path), {"PATH": "/usr/bin:/bin"},
                             scratch=str(tmp_path))
    assert rc == 0 and len(out) == pc.MAX_OUTPUT
    assert os.listdir(tmp_path) == []  # the output files were removed


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_background_processes_do_not_outlive_the_command(tmp_path):
    import time
    pidfile = tmp_path / "pid"
    cmd = ["sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $! > '%s'" % pidfile]
    rc, _ = pc.run_command(cmd, str(tmp_path), {"PATH": "/usr/bin:/bin"}, scratch=str(tmp_path))
    pid = int(pidfile.read_text())
    for _ in range(50):
        if not _pid_alive(pid):
            break
        time.sleep(0.1)
    assert rc == 0 and not _pid_alive(pid)


def test_a_command_that_runs_too_long_is_killed_with_its_children_and_is_error(tmp_path):
    import time
    pidfile = tmp_path / "pid"
    cmd = ["sh", "-c", "sleep 60 & echo $! > '%s'; wait" % pidfile]
    with pytest.raises(pc.PubError, match="killed"):
        pc.run_command(cmd, str(tmp_path), {"PATH": "/usr/bin:/bin"}, timeout=1, scratch=str(tmp_path))
    pid = int(pidfile.read_text())
    for _ in range(50):
        if not _pid_alive(pid):
            break
        time.sleep(0.1)
    assert not _pid_alive(pid)


def test_a_setsid_descendant_holding_stdout_cannot_block_the_check(tmp_path):
    import time
    pidfile = tmp_path / "pid"
    py = "import os,time;open(%r,'w').write(str(os.getpid()));os.setsid();time.sleep(60)" % str(pidfile)
    cmd = ["sh", "-c", "/usr/bin/python3 -c \"%s\" & sleep 30" % py]
    t0 = time.time()
    with pytest.raises(pc.PubError, match="killed"):
        pc.run_command(cmd, str(tmp_path), {"PATH": "/usr/bin:/bin"}, timeout=2, scratch=str(tmp_path))
    assert time.time() - t0 < 15  # it was 20 seconds with a pipe and no bound
    pid = int(pidfile.read_text())
    for _ in range(50):
        if not _pid_alive(pid):
            break
        time.sleep(0.1)
    assert not _pid_alive(pid)  # an escaped descendant that still has the scratch dir open is killed too


def test_a_setsid_descendant_of_a_passing_command_is_killed(tmp_path):
    import time
    pidfile = tmp_path / "pid"
    py = "import os,time;open(%r,'w').write(str(os.getpid()));os.setsid();time.sleep(60)" % str(pidfile)
    rc, _ = pc.run_command(["sh", "-c", "/usr/bin/python3 -c \"%s\" & sleep 1; echo ok" % py], str(tmp_path),
                           {"PATH": "/usr/bin:/bin"}, scratch=str(tmp_path))
    pid = int(pidfile.read_text())
    for _ in range(50):
        if not _pid_alive(pid):
            break
        time.sleep(0.1)
    assert rc == 0 and not _pid_alive(pid)


# ------------------------------------------------------------------ what the real updater refuses, the feed refuses too

def _feed_record(world, **over):
    return world.sign(world.record(**over))


def _serve_raw(world, rec):
    world.serve(FEED_PATH, json.dumps(rec).encode(), ctype="application/json")


def _art(world, **over):
    a = dict(world.record()["artifacts"][0])
    a.update(over)
    return a


@pytest.mark.parametrize("drop", ["released_at"])
def test_feed_without_released_at_fails(world, tmp_path, drop):
    rec = world.record()
    rec.pop(drop)
    _serve_raw(world, world.sign(rec))
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "released_at" in res.evidence


@pytest.mark.parametrize("at", ["2026-12-12T11:05:18", "2026-12-12", "yesterday"])
def test_feed_released_at_must_be_timezone_aware(world, tmp_path, at):
    _serve_raw(world, _feed_record(world, released_at=at))
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "released_at" in res.evidence


@pytest.mark.parametrize("v", ["1.1.0", "0", "04", "", 4, "4.0", "1" * 7])
def test_feed_min_host_version_must_be_the_integer_string_the_updater_reads(world, tmp_path, v):
    _serve_raw(world, _feed_record(world, min_host_version=v))
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "min_host_version" in res.evidence


def test_feed_without_the_payload_artifact_or_with_it_twice_fails(world, tmp_path):
    _serve_raw(world, _feed_record(world, artifacts=[_art(world, name="reading-room-installer-1.2.0-arm64.pkg")]))
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "carries no %s" % NAME in res.evidence
    _serve_raw(world, _feed_record(world, artifacts=[_art(world), _art(world)]))
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "fail" and "twice" in res.evidence


@pytest.mark.parametrize("over", [{"media_type": "application/octet-stream"}, {"platform": "arm64"},
                                  {"files_sha256": "xyz"}, {"files_sha256": None}, {"sha256": "AB" * 32},
                                  {"size": True}, {"size": 0}, {"size": "10"}, {"size": 1.5}])
def test_feed_payload_artifact_must_be_exactly_what_the_updater_requires(world, tmp_path, over):
    _serve_raw(world, _feed_record(world, artifacts=[_art(world, **over)]))
    assert pub_feed.run(_ctx(world, tmp_path)).outcome == "fail"


def test_download_refuses_a_boolean_size_in_any_artifact(world, tmp_path):
    extra = _art(world, name="other.bin", size=True, media_type="text/plain")
    _serve_raw(world, _feed_record(world, artifacts=[_art(world), extra]))
    world.serve(ART("other.bin"), b"x")
    assert pub_download.run(_ctx(world, tmp_path)).outcome == "fail"


@pytest.mark.parametrize("channel", ["beta", "", "Nightly"])
def test_a_channel_that_is_not_a_release_line_is_error(world, tmp_path, channel):
    assert pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_CHANNEL=channel)).outcome == "error"


def test_pinned_keys_are_per_channel_a_record_signed_by_the_other_lines_key_fails(world, tmp_path):
    stable = World()  # a second key: the stable line's
    # the feed says nightly but the record is signed by the stable key; both keys are known to the checker
    rec = stable.sign(stable.record(publisher=stable.pub, artifacts=world.record()["artifacts"]))
    _serve_raw(world, rec)
    res = pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_PINNED_KEY_STABLE=stable.pub))
    assert res.outcome == "fail" and "pinned key" in res.evidence
    # the old shared variable no longer pins anything
    assert pub_feed.run(_ctx(world, tmp_path, MNEM_PUB_PINNED_KEY_NIGHTLY="", MNEM_PUB_PINNED_KEYS=world.pub)
                        ).outcome == "error"


def test_feed_over_64_kib_is_error_as_the_updater_would_not_read_it(world, tmp_path):
    big = world.record(install_instructions="x" * (70 * 1024))
    _serve_raw(world, world.sign(big))
    res = pub_feed.run(_ctx(world, tmp_path))
    assert res.outcome == "error" and "larger than" in res.evidence and pc.MAX_FEED == 64 * 1024


def test_artifact_url_must_be_https_unless_http_is_allowed(world, tmp_path):
    res = pub_download.run(_ctx(world, tmp_path, MNEM_PUB_ALLOW_HTTP="0"))
    assert res.outcome == "error"  # the base itself is http and http is not allowed


def test_artifact_urls_follow_the_updaters_layout_dated_by_released_at(world, tmp_path):
    cfg = pc.Config(_ctx(world, tmp_path).env)
    rec = world.record(released_at="2026-12-05T08:00:00+02:00")
    assert pc.artifact_url(cfg, rec, NAME) == world.base + "/reading-room/nightly/2026-12/05/" + NAME
    with pytest.raises(pc.FeedProblem):
        pc.artifact_url(cfg, world.record(released_at="2026-12-05T08:00:00"), NAME)


def test_github_with_no_artifacts_in_the_feed_fails(world, tmp_path, monkeypatch):
    _gh(world, monkeypatch)
    # a signed feed always has the payload now; the guard is for a feed the check itself reads as empty
    monkeypatch.setattr(pc, "load_feed", lambda cfg: dict(world.feed, artifacts=[]))
    res = pub_github.run(_gctx(world, tmp_path))
    assert res.outcome == "fail" and "no artifacts" in res.evidence


def test_open_inside_refuses_a_fifo_and_a_path_through_a_symlinked_folder(tmp_path):
    root = tmp_path / "install"
    root.mkdir()
    os.mkfifo(root / "FILES.json")  # opening a FIFO O_NONBLOCK succeeds; only fstat says it is not a file
    assert pc._open_inside(str(root), "FILES.json") is None
    assert "no readable FILES.json" in pc.verify_install(str(root), {"files_sha256": "0" * 64})
    outside = tmp_path / "vault"
    outside.mkdir()
    (outside / "secret").write_text("CANARY-SECRET-42")
    os.symlink(str(outside), root / "dir")
    assert pc._open_inside(str(root), "dir/secret") is None  # the real path leaves the install folder
    (root / "real").mkdir()
    (root / "real" / "ok").write_text("x")
    fd = pc._open_inside(str(root), "real/ok")
    assert fd is not None
    os.close(fd)


def _stub_fs(monkeypatch):
    monkeypatch.setattr(pc.os.path, "exists", lambda p: True)
    monkeypatch.setattr(pc.os.path, "realpath", lambda p: p)
    monkeypatch.setattr(pc, "_on_disk_path", lambda p: p)  # F_GETPATH out of the way: the compare alone is tested


@pytest.mark.parametrize("path,under", [("/private/TMP/x", "/private/tmp"), ("/USERS/x", "/Users"),
                                        ("/PRIVATE/var/folders/x", "/private/var"), ("/Users/SOMEONE/x", "/Users"),
                                        ("/VAR/x", "/var"), ("/Volumes/X", "/Volumes")])
def test_runtime_paths_case_insensitive_compare_alone_refuses_case_variants(world, tmp_path, monkeypatch, path, under):
    _stub_fs(monkeypatch)
    with pytest.raises(pc.PubError, match="under " + under):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=path).env))


@pytest.mark.parametrize("path,under", [("/private/etc/ssh/x", "/private/etc/ssh"), ("/private/var/db/x", "/private/var"),
                                        ("/var/db/x", "/var"), ("/dev/null", "/dev"), ("/dev/fd/3", "/dev"),
                                        ("/System/Volumes/Data/x", "/System/Volumes")])
def test_runtime_paths_each_listed_root_is_refused_for_its_own_reason(world, tmp_path, monkeypatch, path, under):
    _stub_fs(monkeypatch)
    with pytest.raises(pc.PubError, match="under " + under + r"\b"):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=path).env))


@pytest.mark.parametrize("path", ["/Library", "/Applications", "/opt", "/Users"])
def test_runtime_paths_a_top_level_folder_itself_is_refused(world, tmp_path, monkeypatch, path):
    _stub_fs(monkeypatch)
    with pytest.raises(pc.PubError):
        pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=path).env))
    if path != "/Users":
        with pytest.raises(pc.PubError, match="top-level"):
            pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME=path).env))
    assert pc.runtime_paths(pc.Config(_ctx(world, tmp_path, MNEM_PUB_RUNTIME="/Library/Foo").env)) == ["/Library/Foo"]


@needs_wall
@needs_py3
def test_the_profile_re_denies_a_child_of_a_runtime_given_in_another_letter_case(room, tmp_path):
    rt = tmp_path / "rt"
    (rt / "Canary").mkdir(parents=True)
    (rt / "Canary" / "Child").write_text("CHILD-SECRET")
    (rt / "ok").write_text("OK-READ")
    variant = str(tmp_path / "RT")  # the same folder on a case-insensitive volume
    child = str(rt / "Canary" / "Child")
    assert "OK-READ" in room.run(["/bin/cat", str(rt / "ok")], runtime=[variant], deny=[str(rt / "Canary")])[1]
    rc, out = room.run(["/bin/cat", child], runtime=[variant], deny=[str(rt / "Canary")])
    assert "CHILD-SECRET" not in out and rc != 0
