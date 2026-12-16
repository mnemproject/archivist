"""L1 (docs/local-custodian-plan.md): the archive's own intake — `arann invite` mints a link through it, and
`arann init --refresh` brings an older arann.yaml up to the template (the intake) keeping its ports."""
import dataclasses
import http.server
import json
import threading

import pytest
import yaml

from arann import cli


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("ARANN_HOME", str(h))
    return h


class Intake(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *_a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        Intake.seen.append((self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(n))))
        port = self.server.server_address[1]
        body = json.dumps({"invite_url": f"http://127.0.0.1:{port}/join/iyal?invite=TOK123",
                           "invite_id": "j1", "deployment": "iyal", "expires_at": "2026-12-10T00:00:00Z",
                           "ttl_seconds": 3600}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_invite_mints_a_link_on_the_archives_intake_and_names_it_by_intake_local(home, monkeypatch, capsys):
    assert cli.main(["init", "iyal"]) == 0
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Intake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    real = cli.open_manifest

    def with_port(dep):
        m = real(dep)
        svcs = tuple(dataclasses.replace(s, ports=(port,)) if s.name == "intake" else s for s in m.services)
        return dataclasses.replace(m, services=svcs)
    monkeypatch.setattr(cli, "open_manifest", with_port)
    Intake.seen = []
    try:
        assert cli.main(["invite", "iyal", "--hours", "1"]) == 0
    finally:
        srv.shutdown()
    out = capsys.readouterr().out
    assert "http://intake.local:8000/join/iyal?invite=TOK123" in out and "ON THIS COMPUTER" in out
    path, auth, body = Intake.seen[0]
    assert path == "/invites/iyal" and body == {"ttl_seconds": 3600}
    token = (home / "iyal" / "arann" / "secrets" / "intake-token.key").read_text().strip()
    assert auth == f"Bearer {token}"
    assert token not in out                                   # the bearer never printed


def test_invite_when_the_intake_is_down_says_to_start_it(home, capsys):
    assert cli.main(["init", "iyal"]) == 0
    assert cli.main(["invite", "iyal"]) == 1
    assert "arann up iyal" in capsys.readouterr().err


#: what an older arann's manifest had not got yet (the console, S4, depends on intake and the toolbox)
OLDER_LACKS = ("intake", "toolbox", "door", "console", "console-auth", "console-hand", "console-session")


def _as_an_older_arann_wrote_it(raw):
    """Drop what an older arann had not got, and every dependsOn that names it (the processor depends on intake, #1299;
    an older manifest could not have said so, and one that does and lacks the service does not load)."""
    raw["spec"]["services"] = [s for s in raw["spec"]["services"] if s["name"] not in OLDER_LACKS]
    for s in raw["spec"]["services"]:
        if "dependsOn" in s:
            s["dependsOn"] = [d for d in s["dependsOn"] if d not in OLDER_LACKS]


def test_refresh_brings_an_older_manifest_up_to_the_template_keeping_its_ports(home, capsys):
    assert cli.main(["init", "iyal"]) == 0
    assert cli.main(["init", "other"]) == 0                   # a second block, so iyal's offset is not 0 by chance
    dest = cli.manifest_path("other")
    raw = yaml.safe_load(dest.read_text())
    offset = raw["spec"]["portOffset"]
    _as_an_older_arann_wrote_it(raw)
    dest.write_text(yaml.safe_dump(raw))
    assert "intake" not in [s.name for s in cli.open_manifest("other").services]
    capsys.readouterr()
    assert cli.main(["init", "other", "--refresh"]) == 1      # the processor now also depends on intake: listed, needs yes
    assert "processor: depends on" in capsys.readouterr().err
    assert cli.main(["init", "other", "--refresh", "--yes"]) == 0
    out = capsys.readouterr().out
    m = cli.open_manifest("other")
    assert "intake" in [s.name for s in m.services] and "New services: console, console-auth, console-hand, console-session, door, intake, toolbox" in out
    assert yaml.safe_load(dest.read_text())["spec"]["portOffset"] == offset
    assert list(dest.parent.glob("arann.yaml.before-*"))
    assert m.service("intake").ports == (8072 + offset,)


def test_refresh_lists_what_it_would_undo_and_needs_yes(home, capsys):
    assert cli.main(["init", "iyal"]) == 0
    dest = cli.manifest_path("iyal")
    raw = yaml.safe_load(dest.read_text())
    proc = next(s for s in raw["spec"]["services"] if s["name"] == "processor")
    del proc["env"]["MNEM_CAPABILITY_KEY_HEX"]                 # the person turned self-serve capabilities off
    _as_an_older_arann_wrote_it(raw)
    dest.write_text(yaml.safe_dump(raw))
    before = dest.read_text()
    capsys.readouterr()
    assert cli.main(["init", "iyal", "--refresh"]) == 1
    err = capsys.readouterr().err
    assert "processor: MNEM_CAPABILITY_KEY_HEX added" in err and "--yes" in err
    assert dest.read_text() == before and not list(dest.parent.glob("arann.yaml.before-*"))
    assert cli.main(["init", "iyal", "--refresh", "--yes"]) == 0
    assert "intake" in [s.name for s in cli.open_manifest("iyal").services]
    assert len(list(dest.parent.glob("arann.yaml.before-*"))) == 1


def test_two_refreshes_keep_two_backups(home):
    assert cli.main(["init", "iyal"]) == 0
    assert cli.main(["init", "iyal", "--refresh"]) == 0
    assert cli.main(["init", "iyal", "--refresh"]) == 0
    assert len(list(cli.manifest_path("iyal").parent.glob("arann.yaml.before-*"))) == 2
