"""Chain tapping T4: the archive node's block export (skills/metarium-chain-deployment/assets/backup-blocks.sh)
and ranged recovery (recover-chain.sh --ranges), run for real against a local fake of the GCE metadata
server, the node's JSON-RPC and the GCS JSON API, with stub sudo / systemctl / node binary on PATH."""
import getpass
import hashlib
import shutil
import json
import os
import re
import stat
import subprocess
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "skills", "metarium-chain-deployment", "assets")
GENESIS = "0x" + "7e" * 32


class Fake:
    """State of the fake world: the chain (finalized height) and the bucket (name -> bytes)."""
    def __init__(self, finalized=100):
        self.finalized = finalized
        self.bucket: dict = {}
        self.page_size = 1000
        self.uploads: list = []


def _handler(fake):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path.endswith("/service-accounts/default/token"):
                return self._send(200, b'{"access_token":"tok","expires_in":3600}')
            if u.path.startswith("/storage/v1/b/") and "/o/" in u.path and q.get("alt") == ["media"]:
                name = urllib.parse.unquote(u.path.split("/o/", 1)[1])
                return self._send(200, fake.bucket[name]) if name in fake.bucket else self._send(404)
            if u.path.startswith("/storage/v1/b/") and u.path.endswith("/o"):
                prefix = q.get("prefix", [""])[0]
                names = sorted(n for n in fake.bucket if n.startswith(prefix))
                start = int(q.get("pageToken", ["0"])[0])
                page = names[start:start + fake.page_size]
                body = {"items": [{"name": n} for n in page]}
                if start + fake.page_size < len(names):
                    body["nextPageToken"] = str(start + fake.page_size)
                return self._send(200, json.dumps(body).encode())
            self._send(404)

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if u.path.startswith("/upload/storage/v1/b/"):
                name = q["name"][0]
                if q.get("ifGenerationMatch") == ["0"] and name in fake.bucket:
                    return self._send(412, b"{}")
                fake.bucket[name] = data
                fake.uploads.append(name)
                return self._send(200, b"{}")
            # JSON-RPC
            req = json.loads(data)
            m, p = req["method"], req.get("params") or []
            res = None
            if m == "chain_getBlockHash":
                res = GENESIS if p[0] == 0 else "0x%064x" % p[0]
            elif m == "chain_getFinalizedHead":
                res = "0x%064x" % fake.finalized
            elif m == "chain_getHeader":
                res = {"number": hex(int(p[0], 16))}
            self._send(200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": res}).encode())
    return H


@pytest.fixture
def world(tmp_path):
    fake = Fake()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _handler(fake))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"

    def stub(name, body):
        p = bindir / name
        p.write_text("#!/bin/bash\n" + body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    # sudo: drop "-u mnem", run the rest; systemctl: log; node: write deterministic "blocks" for the range
    stub("sudo", f'[ "$1" = -u ] && shift 2\necho "sudo $*" >> {log}\nexec "$@"\n')
    stub("systemctl", f'echo "systemctl $*" >> {log}\n[ "$1" = start ] && [ -n "$FAIL_START" ] && exit 1\nexit 0\n')
    stub("fail-node", 'exit 3\n')
    stub("node", 'cmd=$1; shift; from=""; to=""; out=""\n'
                 '[ "$cmd" = export-blocks ] || [ "$cmd" = import-blocks ] || exit 0\n'
                 'while [ $# -gt 0 ]; do case "$1" in --from) from=$2; shift 2;; --to) to=$2; shift 2;;\n'
                 '  --chain|--base-path) shift 2;; --binary) shift;; *) out=$1; shift;; esac; done\n'
                 f'echo "node $cmd from=$from to=$to file=$out" >> {log}\n'
                 '[ "$cmd" = export-blocks ] && printf "blocks %s..%s\\n" "$from" "${to:-end}" > "$out"; exit 0\n')
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "MNEM_BUCKET": "bkt",
           "METADATA_URL": base, "RPC_URL": base, "GCS_API": base, "NODE_BIN": str(bindir / "node"),
           "WORKDIR": str(tmp_path), "NODE_USER": getpass.getuser(), "SPEC": "/spec.json", "BASE": "/data", "LOCK": str(tmp_path / "backup.lock")}
    yield fake, env, log, bindir
    srv.shutdown()


def run_backup(env, **extra):
    return subprocess.run(["bash", os.path.join(ASSETS, "backup-blocks.sh")], env={**env, **extra},
                          capture_output=True, text=True)


def ranges(fake):
    return sorted(n for n in fake.bucket if n.startswith("blocks/ranges/"))


def test_first_run_exports_everything_finalized_as_one_range(world):
    fake, env, log, _ = world
    r = run_backup(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert ranges(fake) == ["blocks/ranges/000000001-000000100.bin", "blocks/ranges/000000001-000000100.json",
                            "blocks/ranges/000000001-000000100.sha256"]
    meta = json.loads(fake.bucket["blocks/ranges/000000001-000000100.json"])
    blob = fake.bucket["blocks/ranges/000000001-000000100.bin"]
    assert meta["format"] == "mnem-blocks-range/1" and meta["genesis"] == GENESIS
    assert (meta["from"], meta["to"], meta["to_hash"]) == (1, 100, "0x%064x" % 100)
    assert meta["sha256"] == hashlib.sha256(blob).hexdigest() and meta["bytes"] == len(blob)
    assert fake.bucket["blocks/ranges/000000001-000000100.sha256"].decode().split()[0] == meta["sha256"]
    assert fake.uploads[-1].endswith(".json")                       # the commit goes up last
    calls = log.read_text()
    assert "node export-blocks from=1 to=100" in calls
    assert calls.index("systemctl stop") < calls.index("node export-blocks") < calls.index("systemctl start")
    assert "latest.bin" not in " ".join(fake.bucket)                # no full dump unless FULL=1


def test_next_run_exports_only_the_new_finalized_blocks(world):
    fake, env, log, _ = world
    run_backup(env)
    fake.finalized = 250
    assert run_backup(env).returncode == 0
    assert "blocks/ranges/000000101-000000250.json" in fake.bucket
    assert "node export-blocks from=101 to=250" in log.read_text()


def test_nothing_new_touches_nothing(world):
    fake, env, log, _ = world
    run_backup(env)
    before = dict(fake.bucket)
    log.write_text("")
    r = run_backup(env)
    assert r.returncode == 0 and "no new finalized blocks" in r.stdout
    assert fake.bucket == before and "systemctl stop" not in log.read_text()


def test_a_failed_export_still_restarts_the_node_and_uploads_nothing(world):
    fake, env, log, bindir = world
    r = run_backup(env, NODE_BIN=str(bindir / "fail-node"))
    assert r.returncode != 0
    calls = log.read_text()
    assert "systemctl stop mnem-node" in calls and "systemctl start mnem-node" in calls
    assert ranges(fake) == []


def test_an_unfinished_range_is_never_overwritten(world):
    fake, env, _, _ = world
    fake.bucket["blocks/ranges/000000001-000000100.bin"] = b"from a run that died before its .json"
    r = run_backup(env)
    assert r.returncode != 0 and "already exists" in r.stdout
    assert fake.bucket["blocks/ranges/000000001-000000100.bin"] == b"from a run that died before its .json"
    assert "blocks/ranges/000000001-000000100.json" not in fake.bucket


def test_the_listing_is_followed_across_pages(world):
    fake, env, log, _ = world
    fake.page_size = 2
    for f, t in ((1, 10), (11, 20), (21, 30)):
        for ext in ("bin", "sha256"):
            fake.bucket[f"blocks/ranges/{f:09d}-{t:09d}.{ext}"] = b"x"
        fake.bucket[f"blocks/ranges/{f:09d}-{t:09d}.json"] = json.dumps(
            {"format": "mnem-blocks-range/1", "genesis": GENESIS, "from": f, "to": t,
             "to_hash": "0x%064x" % t}).encode()
    assert run_backup(env).returncode == 0
    assert "node export-blocks from=31 to=100" in log.read_text()


def test_full_mode_keeps_the_old_dump(world):
    fake, env, _, _ = world
    assert run_backup(env, FULL="1", RANGES="0").returncode == 0
    assert "blocks/latest.bin" in fake.bucket and ranges(fake) == []
    assert any(re.fullmatch(r"blocks/metarium-blocks-\d{8}T\d{6}Z\.bin", n) for n in fake.bucket)


# ── recover-chain.sh --ranges ──

def _ranges_dir(tmp_path, spans, *, corrupt=None, genesis=GENESIS):
    d = tmp_path / "ranges"
    d.mkdir()
    for f, t in spans:
        name = f"{f:09d}-{t:09d}"
        data = f"blocks {f}..{t}\n".encode()
        (d / f"{name}.bin").write_bytes(b"tampered" if name == corrupt else data)
        (d / f"{name}.json").write_text(json.dumps({"format": "mnem-blocks-range/1", "genesis": genesis,
                                                    "from": f, "to": t, "sha256": hashlib.sha256(data).hexdigest()}))
    return d


def run_recover(tmp_path, world_env, bindir, ranges_dir):
    repo = tmp_path / "repo"
    (repo / "genesis").mkdir(parents=True)
    (repo / "genesis" / "chainspec-raw.json").write_text("{}")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "g"], check=True)
    return subprocess.run(["bash", os.path.join(ASSETS, "recover-chain.sh"), "--repo", str(repo),
                           "--ranges", str(ranges_dir), "--base", str(tmp_path / "data"),
                           "--bin", str(bindir / "node")], env=world_env, capture_output=True, text=True)


def test_recover_replays_ranges_in_order(tmp_path, world):
    _, env, log, bindir = world
    d = _ranges_dir(tmp_path, [(101, 200), (1, 100), (201, 230)])
    r = run_recover(tmp_path, env, bindir, d)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "replaying 3 ranges" in r.stdout
    imports = [line.rsplit("/", 1)[1] for line in log.read_text().splitlines() if "import-blocks" in line]
    assert imports == ["000000001-000000100.bin", "000000101-000000200.bin", "000000201-000000230.bin"]


@pytest.mark.parametrize("spans,corrupt,why", [
    ([(1, 100), (150, 200)], None, "not contiguous"),
    ([(5, 100)], None, "not contiguous"),
    ([(1, 100), (101, 200)], "000000101-000000200", "does not match its sha256"),
])
def test_recover_refuses_gaps_and_corruption(tmp_path, world, spans, corrupt, why):
    _, env, log, bindir = world
    r = run_recover(tmp_path, env, bindir, _ranges_dir(tmp_path, spans, corrupt=corrupt))
    assert r.returncode != 0 and why in r.stderr
    assert not log.exists() or "import-blocks" not in log.read_text()   # nothing imported


def test_a_second_run_while_one_holds_the_lock_does_nothing(world, tmp_path):
    import fcntl
    fake, env, log, _ = world
    lock = tmp_path / "backup.lock"
    (tmp_path / "backup.lock.d").mkdir()                           # the mkdir lock (no flock here)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)           # the flock lock (where flock exists)
        r = run_backup(env)
    assert r.returncode == 0 and "another backup-blocks run holds" in r.stdout
    assert ranges(fake) == [] and not log.exists()


def test_a_failed_restart_is_loud(world):
    fake, env, log, _ = world
    r = run_backup(env, FAIL_START="1")
    assert r.returncode != 0 and "THE NODE IS DOWN" in r.stdout
    assert "blocks/ranges/000000001-000000100.json" not in fake.bucket


@pytest.mark.parametrize("meta,why", [
    ({"genesis": "0x" + "00" * 32, "to_hash": "0x%064x" % 50}, "not this chain"),
    ({"genesis": GENESIS, "to_hash": "0xforked"}, "the chain says"),
])
def test_history_from_another_chain_or_fork_is_refused(world, meta, why):
    fake, env, log, _ = world
    fake.bucket["blocks/ranges/000000001-000000050.json"] = json.dumps(
        {"format": "mnem-blocks-range/1", "from": 1, "to": 50, **meta}).encode()
    r = run_backup(env)
    assert r.returncode != 0 and why in (r.stdout + r.stderr)
    assert not log.exists() or "systemctl stop" not in log.read_text()   # refused before stopping the node


def test_recover_gathers_ranges_from_several_disks(tmp_path, world):
    _, env, log, bindir = world
    d = _ranges_dir(tmp_path, [(1, 100), (101, 200), (201, 230)])
    d2 = tmp_path / "second-disk"
    d2.mkdir()
    for e in ("bin", "json"):
        (d / f"000000101-000000200.{e}").rename(d2 / f"000000101-000000200.{e}")
    repo = tmp_path / "repo"
    (repo / "genesis").mkdir(parents=True)
    (repo / "genesis" / "chainspec-raw.json").write_text("{}")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "g"], check=True)
    r = subprocess.run(["bash", os.path.join(ASSETS, "recover-chain.sh"), "--repo", str(repo), "--ranges", str(d),
                        "--ranges", str(d2), "--base", str(tmp_path / "data"), "--bin", str(bindir / "node")],
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "replaying 3 ranges" in r.stdout


def test_recover_refuses_a_json_without_its_bin(tmp_path, world):
    _, env, log, bindir = world
    d = _ranges_dir(tmp_path, [(1, 100)])
    (d / "000000001-000000100.bin").unlink()
    (d / "x.bin").write_bytes(b"")                                # so the copy glob has a .bin to match
    r = run_recover(tmp_path, env, bindir, d)
    assert r.returncode != 0 and "no .bin" in r.stderr


# ── HOST_BOOK_PUSH: the host data book sink (docs/chain-sleep-mode.md §2) ──

def _gcloud_stub(bindir, log):
    """Nothing in backup-blocks.sh may reach for gcloud — a stub that records any call proves it."""
    p = bindir / "gcloud"
    p.write_text(f'#!/bin/bash\necho "gcloud $*" >> {log}\nexit 0\n')
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def test_the_host_book_hook_is_a_no_op_when_unset(world, tmp_path):
    fake, env, log, bindir = world
    _gcloud_stub(bindir, log)
    env = {k: v for k, v in env.items() if k != "HOST_BOOK_PUSH"}
    r = run_backup(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "host book" not in r.stdout
    assert ranges(fake) == ["blocks/ranges/000000001-000000100.bin", "blocks/ranges/000000001-000000100.json",
                            "blocks/ranges/000000001-000000100.sha256"]
    assert "gcloud" not in log.read_text()
    assert not list(tmp_path.glob("*.range")) and not list(tmp_path.glob("000000001-000000100.*"))


def test_the_host_book_hook_gets_the_committed_range_dir(world, tmp_path):
    fake, env, log, bindir = world
    seen = tmp_path / "seen"
    hook = bindir / "push-hook"
    # records (1) its args, (2) whether the range's .json was ALREADY in the bucket when it ran (it asks the fake
    # GCS), (3) the files in the dir it was handed; and it marks the shared call log, so the order against the
    # node's restart is measured rather than assumed
    hook.write_text('#!/bin/bash\n'
                    f'echo "hook ran" >> {log}\n'
                    f'echo "args: $*" > {seen}\n'
                    'curl -fsS "$GCS_API/storage/v1/b/bkt/o/blocks%2Franges%2F000000001-000000100.json?alt=media" '
                    f'>/dev/null && echo "json committed" >> {seen} || echo "json NOT committed" >> {seen}\n'
                    f'ls "${{@: -1}}" >> {seen}\n')
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    r = run_backup(env, HOST_BOOK_PUSH=f"{hook} push-ranges --book 'B K' --channel 3")
    assert r.returncode == 0, r.stdout + r.stderr
    out = seen.read_text().splitlines()
    assert out[0].startswith("args: push-ranges --book B K --channel 3 ") and out[0].endswith("000000001-000000100.range")
    assert out[1] == "json committed"
    assert sorted(out[2:]) == ["000000001-000000100.bin", "000000001-000000100.json", "000000001-000000100.sha256"]
    assert "pushed range 000000001-000000100 to the host book" in r.stdout
    calls = log.read_text()
    assert calls.index("node export-blocks") < calls.index("systemctl start") < calls.index("hook ran")
    assert not list(tmp_path.glob("*.range"))                                    # cleaned up


def test_a_failed_host_book_push_never_fails_the_run_or_the_restart(world, tmp_path):
    fake, env, log, bindir = world
    r = run_backup(env, HOST_BOOK_PUSH=f"{bindir / 'fail-node'}")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARNING: the host book push of range 000000001-000000100 failed (exit 3)" in r.stdout
    assert "blocks/ranges/000000001-000000100.json" in fake.bucket              # the range is committed
    assert "systemctl start mnem-node" in log.read_text()
    assert not list(tmp_path.glob("*.range"))


def test_the_hook_does_not_run_when_nothing_new_was_exported(world, tmp_path):
    fake, env, log, bindir = world
    run_backup(env)
    seen = tmp_path / "seen"
    r = run_backup(env, HOST_BOOK_PUSH=f"touch {seen}")
    assert r.returncode == 0 and "no new finalized blocks" in r.stdout and not seen.exists()


_TIMEOUT_STUB = """#!/usr/bin/env python3
# GNU `timeout -k K DURATION cmd...` semantics, for a host that lacks coreutils: the command runs in its own
# process group, which gets TERM at DURATION; exit 124. If it ignores TERM, KILL K seconds later and exit
# 137 (128+9), as GNU timeout does when it had to KILL.
import os, signal, subprocess, sys
a = sys.argv[1:]
kill_after = None
if a[0] == "-k":
    kill_after, a = float(a[1]), a[2:]
dur, cmd = float(a[0]), a[1:]
p = subprocess.Popen(cmd, start_new_session=True)
try:
    sys.exit(p.wait(timeout=dur))
except subprocess.TimeoutExpired:
    os.killpg(p.pid, signal.SIGTERM)
    if kill_after is None:
        p.wait()
        sys.exit(124)
    try:
        p.wait(timeout=kill_after)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        sys.exit(137)
    sys.exit(124)
"""


def _ensure_timeout(bindir):
    """The node is Linux (coreutils `timeout`); a macOS dev box has neither `timeout` nor `gtimeout`, so
    supply a faithful stub there. Where a real one exists it is the one under test."""
    import shutil
    if shutil.which("timeout") or shutil.which("gtimeout"):
        return
    p = bindir / "timeout"
    p.write_text(_TIMEOUT_STUB)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def test_a_HUNG_host_book_push_is_timed_out_and_never_holds_the_lock(world, tmp_path):
    fake, env, log, bindir = world
    _ensure_timeout(bindir)
    hook = bindir / "hang-hook"
    hook.write_text("#!/bin/bash\nsleep 30\n")
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    import time
    t0 = time.monotonic()
    r = run_backup(env, HOST_BOOK_PUSH=str(hook), HOST_BOOK_PUSH_TIMEOUT="1")
    assert time.monotonic() - t0 < 20, "the hook was not cut off"
    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARNING: the host book push of range 000000001-000000100 failed (exit 124, timed out after 1s)" in r.stdout
    assert "blocks/ranges/000000001-000000100.json" in fake.bucket              # the range is committed
    assert "systemctl start mnem-node" in log.read_text()
    assert not list(tmp_path.glob("*.range"))
    # the lock is free: the NEXT run proceeds and exports the next range
    fake.finalized = 150
    r2 = run_backup(env)
    assert r2.returncode == 0 and "another backup-blocks run holds" not in r2.stdout, r2.stdout
    assert "blocks/ranges/000000101-000000150.json" in fake.bucket


def test_a_hook_that_IGNORES_TERM_is_killed_and_reported_as_timed_out(world, tmp_path):
    """GNU timeout exits 137 when it had to KILL (the hook trapped TERM): that is a timeout too."""
    fake, env, log, bindir = world
    _ensure_timeout(bindir)
    hook = bindir / "stubborn-hook"
    # the 3 s limit is margin for bash to START and run the trap: at 1 s a loaded machine TERMed it first (124)
    hook.write_text("#!/bin/bash\ntrap '' TERM\nsleep 30\n")
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    import time
    t0 = time.monotonic()
    r = run_backup(env, HOST_BOOK_PUSH=str(hook), HOST_BOOK_PUSH_TIMEOUT="3", HOST_BOOK_PUSH_KILL_AFTER="1")
    assert time.monotonic() - t0 < 20, "the hook was not killed"
    assert r.returncode == 0, r.stdout + r.stderr
    assert ("WARNING: the host book push of range 000000001-000000100 failed "
            "(exit 137, timed out after 3s and killed 1s later when it ignored TERM)") in r.stdout
    assert "blocks/ranges/000000001-000000100.json" in fake.bucket
    assert "systemctl start mnem-node" in log.read_text()


def test_a_137_with_NO_time_limit_is_not_called_a_timeout(world, tmp_path):
    import shutil
    if shutil.which("timeout") or shutil.which("gtimeout"):
        pytest.skip("this host has a timeout binary on the system PATH; the unlimited branch is unreachable here")
    fake, env, log, bindir = world
    r = run_backup(env, HOST_BOOK_PUSH="kill -9 $$; :")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "failed (exit 137);" in r.stdout and "timed out" not in r.stdout


def test_without_any_timeout_binary_the_hook_runs_and_says_it_is_unlimited(world, tmp_path):
    import shutil
    if shutil.which("timeout") or shutil.which("gtimeout"):
        pytest.skip("this host has a timeout binary on the system PATH; the no-timeout branch is unreachable here")
    fake, env, log, bindir = world
    r = run_backup(env, HOST_BOOK_PUSH="true")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARNING: no timeout/gtimeout on this host" in r.stdout
    assert "pushed range 000000001-000000100 to the host book" in r.stdout


def test_a_hook_setup_failure_warns_and_never_fails_the_run(world, tmp_path):
    """L4: under `set -e` an unguarded mkdir/mv would end the run. The range dir now lives in a private
    mktemp dir nobody can pre-create a name in, so a failing `mkdir` is simulated."""
    fake, env, log, bindir = world
    real_mkdir = shutil.which("mkdir")
    (bindir / "mkdir").write_text(f'#!/bin/bash\ncase "${{@: -1}}" in *.range) exit 1;; esac\nexec {real_mkdir} "$@"\n')
    (bindir / "mkdir").chmod(0o755)
    seen = tmp_path / "seen"
    r = run_backup(env, HOST_BOOK_PUSH=f"touch {seen}")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARNING: the host book push of range 000000001-000000100 failed (exit setup)" in r.stdout
    assert not seen.exists()                                         # the hook did not run on a half-moved dir
    assert "blocks/ranges/000000001-000000100.json" in fake.bucket
    assert "systemctl start mnem-node" in log.read_text()


# ── review of #1035: HIGH 1 (token in argv) and HIGH 2 (predictable /tmp names) ──

def _curl_recorder(bindir, tmp_path):
    real = shutil.which("curl")
    rec = tmp_path / "curl-argv.log"
    (bindir / "curl").write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> {rec}\nexec {real} "$@"\n')
    (bindir / "curl").chmod(0o755)
    return rec


def test_the_sa_token_never_reaches_curl_argv(world, tmp_path):
    fake, env, log, bindir = world
    rec = _curl_recorder(bindir, tmp_path)
    run_backup(env)
    fake.finalized = 150
    r = run_backup(env, FULL="1")
    assert r.returncode == 0, r.stdout + r.stderr
    argv = rec.read_text()
    assert "upload/storage" in argv and "alt=media" in argv          # the uploads, listing and reads ran
    assert "Bearer" not in argv and "tok" not in argv.replace("token", "")
    assert " -K - " in argv


def test_the_range_lives_in_a_private_unpredictable_dir_that_is_removed(world, tmp_path):
    fake, env, log, bindir = world
    seen = tmp_path / "seen.json"
    hook = bindir / "stat-hook"
    hook.write_text("#!/usr/bin/env python3\nimport json, os, stat, sys\nd = sys.argv[-1]\n"
                    "m = lambda p: oct(stat.S_IMODE(os.lstat(p).st_mode))\n"
                    "json.dump({'dir': d, 'parent': m(os.path.dirname(d)), 'rdir': m(d), "
                    "'files': {f: [m(os.path.join(d, f)), os.path.islink(os.path.join(d, f))] for f in os.listdir(d)}}, "
                    f"open({str(seen)!r}, 'w'))\n")
    hook.chmod(0o755)
    # a name the node user could have planted under the OLD predictable layout is simply ignored now
    (tmp_path / "000000001-000000100.range").mkdir()
    os.symlink("/etc/passwd", tmp_path / "000000001-000000100.range" / "000000001-000000100.sha256")
    r = run_backup(env, HOST_BOOK_PUSH=str(hook))
    assert r.returncode == 0, r.stdout + r.stderr
    got = json.loads(seen.read_text())
    assert os.path.basename(os.path.dirname(got["dir"])).startswith("mnem-backup.")
    assert got["parent"] == "0o711" and got["rdir"] == "0o700"
    assert got["files"] == {f"000000001-000000100.{e}": ["0o600", False] for e in ("bin", "sha256", "json")}
    assert fake.bucket["blocks/ranges/000000001-000000100.sha256"].split()[0].decode() == \
        hashlib.sha256(fake.bucket["blocks/ranges/000000001-000000100.bin"]).hexdigest()
    assert not list(tmp_path.glob("mnem-backup.*")), "the private dir is removed"


def test_the_export_is_made_by_the_node_user_in_its_own_subdir(world, tmp_path):
    fake, env, log, bindir = world
    r = run_backup(env)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text()
    exp = [c for c in calls.splitlines() if c.startswith("node export-blocks")]
    assert len(exp) == 1 and "/mnem-backup." in exp[0] and "/export/000000001-000000100.bin" in exp[0]
    assert "sudo cat -- " in calls, "root reads the export as the node user"
