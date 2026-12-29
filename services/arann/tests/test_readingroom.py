"""The Reading Room on this computer (readingroom.py): one that is here is used as it is, and only a release signed by its
makers' key is ever opened."""
import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mnem_core import release_book as rb

from arann import readingroom as r, zipinstall as zi

NOW = datetime(2027, 1, 5, tzinfo=timezone.utc)
COMMIT = "a" * 40


def a_zip(version="0.10.0", product="mnem-reading-room", top=None, extra=()):
    out = io.BytesIO()
    top = top or f"reading-room-{version}"
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(f"{top}/RELEASE.json", json.dumps({"product": product, "version": version, "source_commit": COMMIT}))
        z.writestr(f"{top}/setup.sh", "#!/bin/bash\n")
        for name in extra:
            z.writestr(name, "x")
    return out.getvalue()


class Makers:
    """The room's makers, with a key of the test's own."""
    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        self.pub = self.key.public_key().public_bytes_raw().hex()
        self.keys = {"stable": "0" * 64, "nightly": self.pub}

    def record(self, blob, *, sign=None, after=None, **over):
        rec = {"ytype": rb.RELEASE_YTYPE, "product": "reading-room", "channel": "nightly", "version": "0.10.0",
               "released_at": "2027-01-02T03:00:00Z", "expires_at": "2027-02-01T03:00:00Z", "kuri": "blake3://" + "1" * 64,
               "source_revision": COMMIT, "install_instructions": "unzip", "publisher": self.pub, "signature_scheme": "ed25519",
               "artifacts": [{"name": "reading-room-0.10.0.zip", "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}],
               "signed_fields": list(rb.SIGNED_FIELDS), **over}
        rec = {k: v for k, v in rec.items() if v is not None}
        rec["signature"] = (sign or self.key).sign(rb.signing_message(rec)).hex()
        return json.dumps({**rec, **(after or {})}).encode()


@pytest.fixture
def makers():
    return Makers()


def test_a_signed_release_is_read_and_its_file_found_beside_it(makers):
    blob, asked = a_zip(), []

    def read(url):
        asked.append(url)
        if "/stable/" in url:
            raise FileNotFoundError(url)
        return makers.record(blob)
    rel = r.newest(base="https://x", read=read, keys=makers.keys, now=NOW)
    assert rel["url"] == "https://x/nightly/2027-01/02/reading-room-0.10.0.zip" and rel["commit"] == COMMIT
    assert asked == ["https://x/stable/latest.json", "https://x/nightly/latest.json"]


@pytest.mark.parametrize("over, why", [
    ({"sign": Ed25519PrivateKey.generate()}, "not signed"),
    ({"after": {"version": "0.11.0"}}, "not signed"),                                  # changed after it was signed
    ({"after": {"publisher": "f" * 64}}, "not signed"),
    ({"product": "archivist"}, "not a Reading Room"),
    ({"channel": "stable"}, "not a Reading Room"),                                     # another line's, served here
    ({"version": "../../x"}, "not a Reading Room"),
    ({"expires_at": "2027-01-04T00:00:00Z"}, "out of date"),
    ({"expires_at": None}, "not signed"),
    ({"signed_fields": [f for f in rb.SIGNED_FIELDS if f != "expires_at"]}, "not signed"),   # its expiry is not covered
    ({"artifacts": []}, "does not name one"),
    ({"artifacts": [{"name": "reading-room-0.10.0.zip", "size": 5, "sha256": "zz"}]}, "does not name one"),
])
def test_anything_else_is_refused(makers, over, why):
    with pytest.raises(r.RoomError, match=why):
        r.verified(makers.record(a_zip(), **over), "nightly", keys=makers.keys, now=NOW)


def test_a_line_that_cannot_be_read_is_an_error_and_never_no_release_yet(makers):
    from urllib.error import HTTPError

    def answers(code):
        def read(url):
            raise HTTPError(url, code, "x", {}, None)
        return read
    with pytest.raises(r.RoomError, match="answered 503"):
        r.newest(read=answers(503))
    with pytest.raises(r.RoomError, match="No Reading Room release is published yet"):
        r.newest(read=answers(404))
    with pytest.raises(r.RoomError, match="Check the internet"):
        r.newest(read=lambda u: (_ for _ in ()).throw(ConnectionError()))


def test_the_keys_are_the_rooms_own_and_the_lines_differ():
    assert set(r.PUBLIC_KEYS) == set(r.LINES) and len(set(r.PUBLIC_KEYS.values())) == 2


class Mac:
    """This computer: what runs on it, its login programs, and a download."""
    def __init__(self, tmp_path):
        self.home, self.at, self.up, self.said, self.starts, self.sets = tmp_path / "home", tmp_path / "reading-room", {}, [], [], 0
        self.blob, self.broken, self.busy = a_zip(), None, False

    def health(self, port):
        return self.up.get(port)

    def start(self, label, argv, env, log):
        assert not any(k.startswith("MNEM_") and k != "MNEM_ARANN" for k in env)
        self.starts.append((label, argv))
        self.up[8377] = {"url": "http://127.0.0.1:8377", "version": "0.10.0"}

    def setup(self, folder, log, script, **env):
        self.sets += 1
        assert script == "setup.sh"
        if self.broken:
            raise self.broken
        p = r.Room.program(folder)
        p.parent.mkdir(parents=True)
        p.write_text("")

    def ready(self):
        room = r.Room(self.home, at=self.at, health=self.health, backend=self, sleep=lambda s: None,
                      taken=lambda port: self.busy)
        return room.ready(self.said.append, setup=self.setup, download=lambda url, want: self.blob, fetch=lambda: {
            "url": "u", "version": "0.10.0", "commit": COMMIT, "line": "nightly", "size": 1, "sha256": "0" * 64})


@pytest.fixture
def mac(tmp_path):
    return Mac(tmp_path)


def test_one_that_runs_is_used_as_it_is(mac):
    mac.up[8378] = {"url": "http://127.0.0.1:8378", "version": "0.9.0"}
    assert mac.ready() == {"url": "http://127.0.0.1:8378", "version": "0.9.0", "ours": False}
    assert not mac.starts and not mac.sets and not mac.at.exists()


def test_with_none_it_is_set_up_once_and_started_again_after_a_stop(mac):
    assert mac.ready()["ours"] and mac.sets == 1 and len(mac.starts) == 1
    assert mac.ready()["ours"] and mac.sets == 1 and len(mac.starts) == 1
    mac.up.clear()
    assert mac.ready()["ours"] and mac.sets == 1 and len(mac.starts) == 2


def test_a_folder_that_is_not_ours_is_left_alone(mac):
    mac.at.mkdir()
    (mac.at / "mine").write_text("x")
    with pytest.raises(r.RoomError, match="left alone"):
        mac.ready()
    assert (mac.at / "mine").read_text() == "x" and not mac.sets


@pytest.mark.parametrize("stop", [zi.ZipInstallError("its setup failed"), KeyboardInterrupt()])
def test_a_setup_that_stopped_is_done_again(mac, stop):
    mac.broken = stop
    with pytest.raises((r.RoomError, KeyboardInterrupt)):
        mac.ready()
    assert not mac.starts
    mac.broken = None
    assert mac.ready()["ours"] and mac.sets == 2


@pytest.mark.parametrize("bad", [dict(product="mnem-archivist"), dict(top="archivist-0.10.0"), dict(version="0.9.0"),
                                 dict(extra=("reading-room-0.10.0/../../x",))])
def test_a_download_that_is_another_program_is_not_unpacked(mac, bad):
    mac.blob = a_zip(**bad)
    with pytest.raises(r.RoomError, match="not unpacked"):
        mac.ready()
    assert not mac.at.exists() and not mac.sets


def test_another_programs_health_page_is_not_a_room(monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    says = {"body": {"ok": True, "service": "x"}}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(says["body"]).encode())

        def log_message(self, *a):
            pass
    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        assert r._health(s.server_port) is None
        says["body"] = {"ok": True, "version": "0.10.0", "line": "nightly", "commit": "x"}
        assert r._health(s.server_port)["version"] == "0.10.0"
    finally:
        s.shutdown()


def test_a_finished_folder_without_its_record_is_taken_up_again(mac):
    """A stop between finishing the folder and writing the record, or another ARANN_HOME."""
    mac.ready()
    mac.up.clear()
    (mac.home / "_arann" / "reading-room.json").unlink()
    assert mac.ready()["ours"] and mac.sets == 1 and len(mac.starts) == 2
    mac.up.clear()
    mac.home = mac.home.with_name("another")
    assert mac.ready()["ours"] and mac.sets == 1


def test_a_removal_that_was_cut_off_can_be_finished(mac, monkeypatch):
    mac.broken = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        mac.ready()
    mac.broken, real = None, zi.shutil.rmtree

    def cut(p, *a, **k):
        real(p, *a, **k)
        raise KeyboardInterrupt
    (mac.at / "some").mkdir()
    monkeypatch.setattr(zi.shutil, "rmtree", cut)
    with pytest.raises(KeyboardInterrupt):
        mac.ready()
    monkeypatch.setattr(zi.shutil, "rmtree", real)
    assert mac.ready()["ours"]


def test_a_port_another_program_holds_is_said_and_nothing_is_started(mac):
    mac.busy = True
    with pytest.raises(r.RoomError, match="using port 8377"):
        mac.ready()
    assert not mac.starts


def test_a_setup_that_fails_is_said_in_plain_words_and_its_reason_kept_for_the_details(mac):
    mac.broken = zi.ZipInstallError("its setup failed (ERROR: No matching distribution; its output: /x/y.log)")
    with pytest.raises(r.RoomError, match="could not be set up. Check the internet connection") as e:
        mac.ready()
    assert "/x/y.log" not in str(e.value) and any("/x/y.log" in s for s in mac.said)


def test_a_room_that_stopped_is_said_and_try_again_starts_it(tmp_path, monkeypatch):
    from checklist_world import World
    from arann import checklist as cl, checklistrun as cr
    from arann.cli import main
    w = World(tmp_path, monkeypatch)
    w.sign_in()
    w.keep_keys()
    w.all_seams()
    w.install()
    w.type_words(monkeypatch)
    w.install()
    w.found()
    w.back_up()
    assert w.install() == cr.DONE and w.room.did == 1
    c = w.checklist()
    assert [(x["id"], x["state"], x["optional"]) for x in c["finish"]] == [(i, "to_do", i == cl.SOURCE) for i in cl.FINISH]
    assert main(["finish", "demo", "first-file", "done"]) == 2                 # not without a yes
    assert cr.finish(w.runner(), "first-file", "done") == cr.finish(w.runner(), "invite-person", "skipped") == 0
    assert cr.finish(w.runner(), "chain-source", "skipped") == 0
    assert [x["state"] for x in w.checklist()["finish"]] == ["done", "to_do", "to_do", "skipped", "skipped"]
    w.filing.fail = "the chain did not answer"
    with pytest.raises(cl.ChecklistError, match="did not answer"):
        cr.finish(w.runner(), "chain-source", "done")
    assert w.checklist()["finish"][-1]["state"] == "skipped"
    w.filing.fail = None
    cr.finish(w.runner(), "chain-source", "done")
    assert w.checklist()["finish"][-1]["state"] == "done"
    with pytest.raises(cl.ChecklistError, match="no such step"):
        cr.finish(w.runner(), "media", "done")
    # what the room saw done is ticked, whoever did it; what the person said of a step wins, and a tick is never taken back
    w.room.saw = ["namespace", "invite-person", "chain-source", "media", "first-books"]
    cr.look_all(w.runner())
    assert [x["state"] for x in w.checklist()["finish"]] == ["done", "done", "to_do", "skipped", "done"]
    for nothing in ([], RuntimeError("it stopped")):
        w.room.saw = nothing
        cr.look_all(w.runner())
        assert [x["state"] for x in w.checklist()["finish"]] == ["done", "done", "to_do", "skipped", "done"]
    from contextlib import contextmanager

    @contextmanager
    def busy(rec):
        raise cr.Busy("another action is running")
        yield
    w.room.saw = ["another-computer"]
    with monkeypatch.context() as m:
        m.setattr(cr, "one_action", busy)
        cr._ticks(w.runner())                                                  # the check goes on; the next one ticks it
    cr.finish(w.runner(), "namespace", "to_do")                                 # Show again
    w.room.saw = ["namespace"]
    cr.look_all(w.runner())
    assert w.checklist()["finish"][1]["state"] == "to_do"
    w.room.up = False
    monkeypatch.setattr(cr, "_reaches_google", lambda r: False)                 # offline: it is still only the room
    cr.look_all(w.runner())
    assert cr.answers_again(w.runner(), lambda *a: None, timeout=0) == []       # a resume does not wait for it
    row = w.row("reading-room")
    assert row["status"] == "needs_attention" and row["retry"] == "install" and "did not answer" in row["problem"]["what"]
    w.room.fail = "Another program on this computer is using port 8377"
    assert w.install("reading-room") == cr.FAILED and "port 8377" in w.row("reading-room")["problem"]["what"]
    w.room.fail = None
    assert w.install("reading-room") == cr.DONE and w.row("reading-room")["status"] == "running"


def test_a_second_room_does_not_make_the_recorded_one_silent(monkeypatch):
    from types import SimpleNamespace
    a = SimpleNamespace(records=SimpleNamespace(read=lambda: {"facts": {r.FACT: {"url": "http://127.0.0.1:8378"}}}))
    monkeypatch.setattr(r, "_health", lambda port, timeout=2.0: {"url": f"http://127.0.0.1:{port}", "version": "1"})
    assert r.Step().look(a)[0]
    monkeypatch.setattr(r, "_health", lambda port, timeout=2.0: {"url": "x", "version": "1"} if port == 8377 else None)
    assert not r.Step().look(a)[0]


def test_what_the_room_saw_done_counts_for_this_chain_only(monkeypatch):
    from types import SimpleNamespace
    mine = "0x" + "a" * 64
    a = SimpleNamespace(founding={"genesis": mine}, records=SimpleNamespace(
        read=lambda: {"facts": {r.FACT: {"url": "http://127.0.0.1:8378"}}}))
    asked = []

    def answers(got):
        monkeypatch.setattr(r, "_ask", lambda port, path, timeout: asked.append((port, path)) or got)
        return r.Step().seen(a)
    assert answers({"genesis": mine, "done": ["namespace", 3, None]}) == ["namespace"]
    assert asked == [(8378, f"/api/first-steps?genesis={mine}")]
    for other in ({"genesis": "0x" + "b" * 64, "done": ["namespace"]}, {"done": ["namespace"]}, None, [], {"genesis": mine, "done": "namespace"}):
        assert answers(other) == []
    a.founding = {}
    asked.clear()
    assert answers({"genesis": None, "done": ["namespace"]}) == [] and asked == []


def test_an_empty_folder_left_by_a_stop_is_no_obstacle(mac):
    mac.at.mkdir()
    assert mac.ready()["ours"]
