"""The watcher packed for a self-hosted node: one reproducible file, and a launcher that keeps the key in memory."""
import base64
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tarfile
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

OPS = Path(__file__).resolve().parents[1] / "ops"
WHEELS = OPS.parents[1] / "_wheels"
WORDS = "bottom drive obey lake curtain smoke basket hold race lonely fit walk"      # the public dev phrase
TOKEN = "ya29" + ".a-token-of-the-machine"


_spec = importlib.util.spec_from_file_location("build_watcher_bundle", OPS / "build-watcher-bundle.py")
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)


@pytest.fixture
def source(tmp_path):
    src = tmp_path / "src"
    for p in build.PACKAGES:
        (src / p).mkdir(parents=True)
        (src / p / "__init__.py").write_text(f"# {p}\n")
    for f in build.FILES:
        (src / f).write_bytes((OPS / f).read_bytes())  # ship-closure: optional (build.FILES: three shipped files)
    return src


def _pip(stamp):
    def install(src, lib):                  # what a real install leaves that must not reach the bundle
        for d in ("dep", "dep/__pycache__", "bin", "dep-1.0.dist-info"):
            (lib / d).mkdir()
        (lib / "dep/__init__.py").write_text("x = 1\n")
        (lib / "dep/__pycache__/a.pyc").write_text(stamp)
        (lib / "bin/dep").write_text(stamp)
        (lib / "dep-1.0.dist-info/METADATA").write_text("Name: dep\n")
        for note in build.PIP_NOTES:
            (lib / "dep-1.0.dist-info" / note).write_text(stamp)
    return install


def test_the_layout_is_reproducible_and_holds_only_what_runs(tmp_path, source):
    shas = []
    for n in ("one", "two"):
        app = tmp_path / n / "app"
        build.assemble(source, app, install=_pip(n), check=lambda lib: None)
        os.utime(app / "push-watcher.py", (len(shas) * 9999, 1))
        (app / "push-watcher.py").chmod(0o600 if shas else 0o755)
        shas.append(build.pack(app, tmp_path / n / "b.tar.gz"))
    assert shas[0] == shas[1] == hashlib.sha256((tmp_path / "one/b.tar.gz").read_bytes()).hexdigest()
    with tarfile.open(tmp_path / "one/b.tar.gz") as tar:
        members = tar.getmembers()
    files = {m.name for m in members if m.isreg()}
    assert files == {"MANIFEST.json", *build.FILES, "lib/dep/__init__.py", "lib/dep-1.0.dist-info/METADATA",
                     *[f"lib/{p}/__init__.py" for p in build.PACKAGES]}
    assert all((m.uid, m.gid, m.mtime, m.uname) == (0, 0, 0, "") and (m.isreg() or m.isdir()) for m in members)


def test_a_link_or_a_library_that_shadows_ours_is_refused(tmp_path, source):
    app = tmp_path / "app"
    app.mkdir()
    (app / "x").symlink_to("/etc/passwd")
    with pytest.raises(SystemExit, match="neither"):
        build.pack(app, tmp_path / "b.tar.gz")
    with pytest.raises(SystemExit, match="`content`"):
        build.assemble(source, tmp_path / "app2", install=lambda s, lib: (lib / "content").mkdir(),
                       check=lambda lib: None)


def test_every_library_is_locked_by_hash_and_agrees_with_mnem_cores_lock():
    pins = lambda p: dict(re.findall(r"^([a-z0-9-]+)==([^\s;\\]+)", p.read_text(), re.M))  # noqa: E731
    ours, core = pins(OPS / "watcher-deps.lock"), pins(WHEELS / "mnem-core-deps.lock")
    assert {k: v for k, v in core.items() if k in ours} == {k: ours[k] for k in core if k in ours}
    assert {"blake3", "cryptography", "certifi", "substrate-interface"} <= set(ours)
    blocks = re.split(r"\n(?=[a-z0-9-]+==)", (OPS / "watcher-deps.lock").read_text())[1:]
    assert len(blocks) == len(ours) and all("--hash=sha256:" in b for b in blocks)


def _bucket(answers):
    calls = []

    def call(req):
        calls.append((req.get_method(), req.full_url))
        if req.full_url == build.METADATA:
            return 200, json.dumps({"access_token": TOKEN}).encode()
        return answers[req.get_method()]
    return call, calls


def test_the_upload_creates_and_never_replaces(tmp_path):
    f = tmp_path / "b"
    f.write_bytes(b"bundle")
    sha = hashlib.sha256(b"bundle").hexdigest()
    call, calls = _bucket({"POST": (200, b"")})
    build.upload(f, sha, "gs://demo-bucket/watcher", call=call)
    assert "ifGenerationMatch=0" in calls[-1][1] and f"watcher%2F{sha}.tar.gz" in calls[-1][1]
    for code in (403, 412):
        build.upload(f, sha, "gs://demo-bucket/watcher", call=_bucket({"POST": (code, b""), "GET": (200, b"bundle")})[0])
        with pytest.raises(SystemExit, match="something else"):
            build.upload(f, sha, "gs://demo-bucket/watcher", call=_bucket({"POST": (code, b""), "GET": (200, b"x")})[0])
    slept = []
    with pytest.raises(SystemExit, match="could not put"):
        build.upload(f, sha, "gs://demo-bucket/watcher", call=_bucket({"POST": (403, b""), "GET": (403, b"")})[0],
                     sleep=slept.append)
    assert len(slept) == 10


# ---- the launcher ----------------------------------------------------------------------------------------------

class _Google(BaseHTTPRequestHandler):
    value, status, seen = WORDS, 200, []

    def do_GET(self):
        self.seen.append((self.path, dict(self.headers)))
        body = {"access_token": TOKEN} if "token" in self.path else \
            {"payload": {"data": base64.b64encode(self.value.encode()).decode()}}
        self.send_response(200 if "token" in self.path else self.status)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *a):
        pass


@pytest.fixture
def google():
    _Google.value, _Google.status, _Google.seen = WORDS, 200, []
    srv = HTTPServer(("127.0.0.1", 0), _Google)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


#: stands where push-watcher.py does: says what it was given, never the key itself
WATCHER = """
import hashlib, json, os, sys
env = dict(os.environ)
key = os.fdopen(int(env["MNEM_PUSH_MNEMONIC_FD"])).read()
print(json.dumps({"env": env, "argv": sys.argv, "key": hashlib.sha256(key.encode()).hexdigest(), "pid": os.getpid()}))
"""


def _launch(tmp_path, srv, watcher=WATCHER, **env):
    app, state = tmp_path / "app", tmp_path / "state"
    app.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    base = f"http://127.0.0.1:{srv.server_port}"
    text = (OPS / "watcher-launch.py").read_text()
    text = re.sub(r'^METADATA = .*$', f'METADATA = "{base}/token"', text, flags=re.M)
    text = re.sub(r'^SECRETS = .*$', f'SECRETS = "{base}/v1"', text, flags=re.M)
    (app / "watcher-launch.py").write_text(text)
    (app / "push-watcher.py").write_text(textwrap.dedent(watcher))
    p = subprocess.Popen([sys.executable, "-I", "-B", str(app / "watcher-launch.py")], text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         env={"STATE_DIRECTORY": str(state), "PROJECT": "demo-proj", "INDEX_URL": "https://index.test",
                              "RUNTIME_KEY_SECRET": "session-runtime-key", "MNEM_WATCHER_RELEASE": "r1",
                              "LD_LIBRARY_PATH": "/x", **env})
    return p, p.communicate(timeout=60)[0]


def test_the_key_goes_from_secret_manager_to_the_watcher_through_a_pipe_only(tmp_path, google):
    p, out = _launch(tmp_path, google)
    first, said = out.splitlines()
    got = json.loads(said)
    assert p.returncode == 0 and first == "mnem-watcher: starting release r1"
    assert got["key"] == hashlib.sha256(WORDS.encode()).hexdigest() and got["pid"] == p.pid      # the same process
    for secret in (WORDS, TOKEN, WORDS.split()[0]):
        assert secret not in json.dumps([got["env"], got["argv"]]) and secret not in out
        assert not any(secret.encode() in f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())
    assert "LD_LIBRARY_PATH" not in got["env"] and "RUNTIME_KEY_SECRET" not in got["env"]
    path, headers = _Google.seen[-1]
    assert path == "/v1/projects/demo-proj/secrets/session-runtime-key/versions/latest:access"
    assert TOKEN not in path and headers["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize("value,status,says", [("0x" + "ab" * 32, 200, "does not hold recovery words"),
                                               (WORDS, 403, "HTTP 403"), ("", 200, "does not hold")])
def test_a_key_that_cannot_be_used_is_named_and_never_shown(tmp_path, google, value, status, says):
    _Google.value, _Google.status = value, status
    p, out = _launch(tmp_path, google)
    assert p.returncode == 1 and says in out and "Traceback" not in out
    assert "abab" not in out and "bottom" not in out


def test_a_second_watcher_refuses_to_start_while_one_runs(tmp_path, google):
    (tmp_path / "state").mkdir()
    with open(tmp_path / "state" / "lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        p, out = _launch(tmp_path, google)
        assert p.returncode == 1 and "another watcher" in out and _Google.seen == []
    # and the running watcher itself holds the lock, after the launcher became it
    p, out = _launch(tmp_path, google, watcher="""
        import fcntl, os
        fd = os.open(os.path.join(os.environ["HOME"], "lock"), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            print("free")
        except BlockingIOError:
            print("held")
        """)
    assert out.splitlines()[-1] == "held"


def _signer(env, **kw):
    code = ("import importlib.util as u; s = u.spec_from_file_location('w', %r); m = u.module_from_spec(s); "
            "s.loader.exec_module(m); import os; print(m._KP.ss58_address, 'MNEM_PUSH_MNEMONIC_FD' in os.environ)"
            % str(OPS / "push-watcher.py"))
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, **kw,
                          env={**os.environ, "INDEX_URL": "https://index.test", **env,
                               "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})


def test_the_watcher_reads_its_key_from_the_pipe_or_as_before_from_its_environment():
    def piped(words):
        r, w = os.pipe()
        os.write(w, words.encode())
        os.close(w)
        try:
            return _signer({"MNEM_PUSH_MNEMONIC_FD": str(r), "MNEM_PUSH_MNEMONIC": "not used"}, pass_fds=(r,))
        finally:
            os.close(r)
    by_env, by_pipe = _signer({"MNEM_PUSH_MNEMONIC": WORDS}), piped(WORDS)
    assert by_pipe.returncode == 0, by_pipe.stderr
    assert by_env.stdout == by_pipe.stdout and by_pipe.stdout.split()[1] == "False"
    bad = piped("wrong " + WORDS)
    assert bad.returncode == 1 and "bottom" not in bad.stderr + bad.stdout and "not valid" in bad.stderr


def test_the_service_runs_unprivileged_and_names_no_key():
    unit = (OPS / "mnem-index-push-node.service").read_text()
    for line in ("User=mnem-watcher", "NoNewPrivileges=yes", "CapabilityBoundingSet=", "ProtectSystem=strict",
                 "LimitCORE=0", "MemorySwapMax=0", "InaccessiblePaths=-/var/lib/mnem -/opt/mnem"):
        assert f"\n{line}\n" in unit
    code = "\n".join(l for l in unit.splitlines() if not l.startswith("#"))
    assert "MNEMONIC" not in code and "docker" not in code.lower() and "\nEnvironment=" not in code
