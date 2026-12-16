"""L0 (docs/local-custodian-plan.md): the console answers as archivist.local, and intake.local passes an
archive's PUBLIC join routes to that archive's own intake, and nothing else."""
import http.server
import json
import threading
import urllib.error
import urllib.request

import pytest

from physical.console import mdns, server
from physical.console import sources as src


def test_the_console_itself_never_answers_as_archivist_local():
    """mDNS names can be answered by anyone on the network (DNS rebinding): the console is 127.0.0.1 only."""
    assert server.gate("GET", {"Host": "archivist.local:8000"}, port=8000)[0] == 421
    assert server.gate("POST", {"Host": "127.0.0.1:8000", "Origin": "http://archivist.local:8000"}, port=8000)[0] == 403
    assert server.gate("GET", {"Host": "evil.example:8000"}, port=8000)[0] == 421
    assert server.gate("GET", {"Host": "intake.local:8000"}, port=8000)[0] == 421      # never a console page


@pytest.mark.parametrize("method, path, dep", [
    ("GET", "/info/home", "home"), ("GET", "/join/home", "home"), ("POST", "/join/home", "home"),
    ("GET", "/join/home/skill.md", "home"), ("GET", "/join/home/0b7f-11aa", "home"),
    ("POST", "/restore/home", "home"), ("GET", "/restore/home/ab12", "home"), ("HEAD", "/join/home", "home"),
    ("POST", "/invites/home", None), ("GET", "/pending/home", None), ("POST", "/respond/home", None),
    ("GET", "/restores/pending/home", None), ("GET", "/", ""), ("POST", "/", None), ("GET", "/join", None),
    ("GET", "/join/Home", None), ("GET", "/join/home/../pending/home", None), ("POST", "/info/home", None),
])
def test_only_the_intakes_public_routes_pass(method, path, dep):
    assert server.intake_route(method, path) == dep


class FakeIntake(http.server.BaseHTTPRequestHandler):
    seen: list = []
    hosts: list = []

    def log_message(self, *_a):
        pass

    def _answer(self):
        n = int(self.headers.get("Content-Length") or 0)
        FakeIntake.seen.append((self.command, self.path, self.rfile.read(n) if n else b""))
        FakeIntake.hosts.append((self.headers.get("Host"), self.headers.get("X-Mnem-Invite")))
        body = json.dumps({"path": self.path} if self.path != "/" else
                          {"service": "mnem-intake", "deployments": {"home": {"genesis": "0xab"}}}).encode()
        self.send_response(200 if not self.path.startswith("/join/home/missing") else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer


@pytest.fixture
def intake():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeIntake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeIntake.seen, FakeIntake.hosts = [], []
    yield srv.server_address[1]
    srv.shutdown()


class Arann:
    def __init__(self, home, ports):
        self.home, self.ports, self.available = home, ports, True

    def status(self, dep, refresh=False):
        return {"services": [{"name": "intake", "ports": [self.ports[dep]]}] if dep in self.ports else []}


@pytest.fixture
def console(tmp_path, intake):
    home = tmp_path / "arann"
    for dep in ("home", "nointake"):
        (home / dep / "arann").mkdir(parents=True)
        (home / dep / "arann" / "arann.yaml").write_text("x")
    paths = src.Paths(vault=str(tmp_path / "v"), archivist=str(home), shelf=str(tmp_path / "s"))
    app = server.Console(paths, port=0, units=lambda: {}, nodes_ps=lambda: [],
                         arann=Arann(str(home), {"home": intake}))
    srv = server.serve(app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app
    srv.shutdown()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def call(app, method, path, body=None, host="intake.local", extra=None):
    req = urllib.request.Request(f"http://127.0.0.1:{app.port}{path}", method=method, data=body,
                                 headers={"Host": f"{host}:{app.port}", "Content-Type": "application/json",
                                          **(extra or {})})
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read() + (b" -> " + e.headers.get("Location", "").encode() if e.code == 302 else b"")


def test_intake_local_passes_a_join_to_that_archives_intake(console):
    st, body = call(console, "POST", "/join/home?invite=abc", b'{"packet": 1}')
    assert st == 200 and json.loads(body)["path"] == "/join/home?invite=abc"
    assert FakeIntake.seen[-1] == ("POST", "/join/home?invite=abc", b'{"packet": 1}')
    st, _ = call(console, "GET", "/join/home/missing-1")
    assert st == 404                                          # the intake's own answer comes back


def test_intake_local_never_reaches_the_custodians_routes_or_the_console(console):
    for method, path in (("GET", "/pending/home"), ("POST", "/respond/home"), ("POST", "/invites/home"),
                         ("GET", "/chains"), ("GET", "/acts/whoami"), ("GET", "/secrets")):
        st, _ = call(console, method, path, b"{}" if method == "POST" else None)
        assert st == 404, path
    assert FakeIntake.seen == []


def test_an_archive_with_no_intake_says_so(console):
    st, body = call(console, "GET", "/join/nointake")
    assert st == 404 and b"no intake for nointake" in body
    st, body = call(console, "GET", "/join/elsewhere")
    assert st == 404 and b"no intake for elsewhere" in body


def test_archivist_local_only_redirects_to_the_console_on_127_0_0_1(console):
    st, body = call(console, "GET", "/chains?x=1", host="archivist.local")
    assert st == 302 and body.endswith(f" -> http://127.0.0.1:{console.port}/chains?x=1".encode())
    st, _ = call(console, "POST", "/chains/watch", b"x=1", host="archivist.local")
    assert st == 421


def test_the_room_discovers_this_machines_intakes_at_slash(console):
    st, body = call(console, "GET", "/")
    assert st == 200 and json.loads(body)["deployments"] == {"home": {"genesis": "0xab"}}


def test_the_intake_is_told_its_public_name_and_the_invite_header_passes(console):
    call(console, "POST", "/join/home", b"{}", extra={"X-Mnem-Invite": "inv1"})
    assert FakeIntake.hosts[-1] == (f"intake.local:{console.port}", "inv1")


def test_only_origin_form_targets_pass():
    app = server.Console.__new__(server.Console)
    for target in ("a:/join/home", "http://evil/join/home", "//evil/join/home"):
        st, _, _ = server.Console.intake_proxy(app, "GET", target, b"", {})
        assert st == 400, target


def test_the_publisher_names_this_machine_only():
    started = []

    class P:
        def poll(self):
            return None

        def terminate(self):
            started.append("stopped")

        def wait(self, timeout=None):
            return 0
    pub = mdns.Publisher(8000, spawn=lambda argv: started.append(argv) or P(),
                         command_for=lambda n, port: ["dns-sd", "-P", n, "_http._tcp", "local", str(port),
                                                      f"{n}.local", mdns.ADDRESS])
    assert pub.publish() == ["archivist", "intake"]
    assert all(a[-1] == "127.0.0.1" and a[-2] in ("archivist.local", "intake.local") for a in started)
    pub.stop()
    assert started.count("stopped") == 2
