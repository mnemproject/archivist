"""mnemscan (mnemdrive security S2): the clamd wire protocol, what a scan reads, and what it reports.

clamd itself is a double here: a real TCP server that speaks INSTREAM exactly as clamd does and "matches"
marker strings. MNEMSCAN_REAL_CLAMD=host:port runs the EICAR case against a real clamd as well."""
from __future__ import annotations

import os
import socket
import socketserver
import struct
import sys
import threading
from datetime import datetime, timedelta, timezone

import pytest

from mnemscan import clamd as cd
from mnemscan import scan as sc
from mnemscan.app import create_app, valid_object_name

EICAR = rb"X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
VERSION = "ClamAV 1.4.1/27470/Wed Nov 26 04:00:00 2026"

#: marker → what the double answers
RULES = {EICAR: "Win.Test.EICAR_HDB-1", b"MACRO!": "Heuristics.OLE2.ContainsMacros",
         b"TOOBIG!": "Heuristics.Limits.Exceeded.MaxScanSize"}


class FakeClamd(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self):
        self.version, self.error, self.streams = VERSION, None, []
        super().__init__(("127.0.0.1", 0), _Handler)

    @property
    def port(self):
        return self.server_address[1]


class _Handler(socketserver.BaseRequestHandler):
    def _read(self, n):
        buf = b""
        while len(buf) < n:
            got = self.request.recv(n - len(buf))
            if not got:
                raise ConnectionError
            buf += got
        return buf

    def handle(self):
        try:
            self._handle()
        except ConnectionError:          # the scanner hung up mid-stream (a short read): clamd shrugs too
            pass

    def _handle(self):
        cmd = b""
        while not cmd.endswith(b"\0"):
            cmd += self._read(1)
        srv: FakeClamd = self.server
        if cmd == b"zPING\0":
            self.request.sendall(b"PONG\0")
        elif cmd == b"zVERSION\0":
            self.request.sendall(srv.version.encode() + b"\0")
        elif cmd == b"zINSTREAM\0":
            data = b""
            while True:
                (n,) = struct.unpack(">I", self._read(4))
                if n == 0:
                    break
                data += self._read(n)
            srv.streams.append(data)
            if srv.error:
                self.request.sendall(srv.error.encode() + b"\0")
                return
            hits = [name for marker, name in RULES.items() if marker in data]
            # real clamd's INSTREAM answers with the FIRST match only
            reply = f"stream: {hits[0]} FOUND\0".encode() if hits else b"stream: OK\0"
            self.request.sendall(reply)


@pytest.fixture
def clamd():
    srv = FakeClamd()
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


GEN = 1764150000000001


def _memory(objects: dict, reads: list = None) -> sc.Source:
    def fetch(n, g, a, b):
        assert g == GEN, "every read asks for the generation that was stat'ed"
        if reads is not None:
            reads.append((n, g, a, b))
        return objects[n][a:b]
    return sc.Source(stat=lambda n: (len(objects[n]), GEN) if n in objects else None, fetch=fetch)


def _scan(objects, name, clamd, **kw):
    return sc.scan(name, source=_memory(objects), clamd=cd.Clamd("127.0.0.1", clamd.port, timeout=5),
                   now=kw.pop("now", NOW), **kw)


# ---- the wire ----

def test_A_VERSION_PARSES_INCLUDING_A_SPACE_PADDED_DAY():
    info = cd.parse_version("ClamAV 1.4.1/27470/Wed Nov  5 04:00:00 2026\0")
    assert (info.version, info.db_version, info.db_time) == \
        ("1.4.1", "27470", datetime(2026, 11, 5, 4, 0, tzinfo=timezone.utc))
    for bad in ("ClamAV 1.4.1", "ClamAV 1.4.1/x/Wed Nov 26 04:00:00 2026", "PONG"):
        with pytest.raises(cd.ClamdError):
            cd.parse_version(bad)


def test_B_INSTREAM_REPLIES_PARSE():
    assert cd.parse_instream("stream: OK\0") == []
    assert cd.parse_instream("stream: A FOUND\0stream: Heuristics.B FOUND\0") == ["A", "Heuristics.B"]
    with pytest.raises(cd.ClamdError, match="size limit"):
        cd.parse_instream("INSTREAM size limit exceeded. ERROR\0")
    with pytest.raises(cd.ClamdError):
        cd.parse_instream("")


def test_C_KINDS():
    assert cd.kind_of("Win.Test.EICAR_HDB-1") == "signature"
    assert cd.kind_of("Heuristics.Encrypted.Zip") == "heuristic"
    assert cd.kind_of("Heuristics.Limits.Exceeded.MaxFileSize") == "heuristic"     # held, never "partial"


def test_D_CLIENT_TALKS_TO_A_CLAMD(clamd):
    c = cd.Clamd("127.0.0.1", clamd.port, timeout=5)
    assert c.ping() and c.version().db_version == "27470"
    assert c.instream([b"hello ", b"world"]) == []
    assert clamd.streams[-1] == b"hello world"
    assert c.instream([b"x" * (cd.CHUNK + 10) + EICAR]) == ["Win.Test.EICAR_HDB-1"]


def test_E_UNREACHABLE_CLAMD_DOES_NOT_PING():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert cd.Clamd("127.0.0.1", port, timeout=1).ping() is False


# ---- what a scan reads ----

def test_F_A_CLEAN_SMALL_FILE_IS_READ_WHOLE_WITH_ITS_SHA256(clamd):
    import hashlib
    data = b"a harmless document " * 1000
    r = _scan({"o": data}, "o", clamd, block=4096)
    assert r["error"] is None and r["findings"] == []
    assert r["coverage"] == {"whole": True, "scanned_bytes": len(data)}
    assert r["sha256"] == hashlib.sha256(data).hexdigest()
    assert clamd.streams[-1] == data
    assert r["engine"]["db_version"] == "27470" and "macros" in r["engine"]["heuristics"]


def test_G_EICAR_IS_A_SIGNATURE_FINDING(clamd):
    r = _scan({"o": b"junk" + EICAR + b"junk"}, "o", clamd)
    assert r["findings"] == [{"name": "Win.Test.EICAR_HDB-1", "kind": "signature"}]


def test_H_A_MACRO_IS_A_HEURISTIC(clamd):
    r = _scan({"o": b"MACRO!" + b"x" * 10}, "o", clamd)
    assert r["findings"] == [{"name": "Heuristics.OLE2.ContainsMacros", "kind": "heuristic"}]


def test_I_A_LARGE_FILE_IS_READ_AS_HEAD_AND_TAIL(clamd):
    size = 10_000
    data = bytes(range(256)) * (size // 256) + b"\0" * (size % 256)
    reads = []
    r = sc.scan("o", source=_memory({"o": data}, reads), clamd=cd.Clamd("127.0.0.1", clamd.port, timeout=5),
                now=NOW, whole_limit=4_000, slice_bytes=1_000, block=300)
    assert r["coverage"] == {"whole": False, "scanned_bytes": 2_000, "slices": [[0, 1_000], [9_000, 10_000]]}
    assert r["generation"] == GEN and {g for _, g, _, _ in reads} == {GEN}
    assert r["sha256"] is None
    assert clamd.streams[-2:] == [data[:1_000], data[9_000:]]


def test_J_A_SIGNATURE_IN_THE_MIDDLE_OF_A_LARGE_FILE_IS_NOT_SEEN__THE_HONEST_LIMIT(clamd):
    data = b"\0" * 5_000 + EICAR + b"\0" * 5_000
    r = _scan({"o": data}, "o", clamd, whole_limit=4_000, slice_bytes=1_000)
    assert r["findings"] == [] and r["coverage"]["whole"] is False    # reported partial, never clean


def test_K_A_CLAMD_LIMIT_IS_A_HEURISTIC_FINDING_SO_THE_FILE_IS_HELD(clamd):
    """The sender controls clamd's limits (a zip of 10,001 entries): hitting one must never admit the file."""
    r = _scan({"o": b"TOOBIG!" + b"x" * 100}, "o", clamd)
    assert r["findings"] == [{"name": "Heuristics.Limits.Exceeded.MaxScanSize", "kind": "heuristic"}]
    assert r["coverage"] == {"whole": True, "scanned_bytes": 107} and r["error"] is None


def test_L_STALE_SIGNATURES_ARE_AN_ERROR_AND_NOTHING_IS_READ(clamd):
    r = _scan({"o": b"x"}, "o", clamd, now=NOW + timedelta(days=4))
    assert r["error"].startswith("the signatures are 4 days old") and r["findings"] == []
    assert clamd.streams == []


def test_M_A_CLAMD_ERROR_IS_AN_ERROR_NEVER_CLEAN(clamd):
    clamd.error = "INSTREAM size limit exceeded. ERROR"
    r = _scan({"o": b"x" * 10}, "o", clamd)
    assert r["error"] and "size limit" in r["error"] and r["sha256"] is None and r["findings"] == []


def test_N_A_SHORT_READ_IS_AN_ERROR(clamd):
    src = sc.Source(stat=lambda n: (100, GEN), fetch=lambda n, g, a, b: b"x" * max(0, min(b, 50) - a))
    r = sc.scan("o", source=src, clamd=cd.Clamd("127.0.0.1", clamd.port, timeout=5), now=NOW)
    assert r["error"] and "short" in r["error"]


def test_O_MISSING_OBJECT_RAISES(clamd):
    with pytest.raises(sc.SourceError, match="no such object"):
        _scan({}, "o", clamd)


def test_P_EMPTY_FILE_IS_WHOLE(clamd):
    r = _scan({"o": b""}, "o", clamd)
    assert r["coverage"] == {"whole": True, "scanned_bytes": 0} and r["error"] is None


# ---- the structural check ----

MP4_HEAD = b"\0\0\0\x18ftypmp42" + b"\0" * 100


@pytest.mark.parametrize("head,media", [
    (MP4_HEAD, True), (b"\x1a\x45\xdf\xa3" + b"\0" * 20, True), (b"RIFF\0\0\0\0AVI " + b"\0" * 8, True),
    (b"\x06\x0e\x2b\x34" + b"\0" * 20, True), ((b"\x47" + b"\0" * 187) * 3, True),
    (b"%PDF-1.7", False), (b"PK\x03\x04", False), (b"RIFF\0\0\0\0WEBP", False),
])
def test_Q_MEDIA_SNIFF(head, media):
    assert sc.looks_like_media(head) is media


def test_R_STRUCTURAL_RUNS_ONLY_FOR_MEDIA_AND_A_BROKEN_CONTAINER_IS_A_FINDING(clamd):
    calls = []

    def ok(name, generation):
        calls.append((name, generation))
        return "ffprobe: ok (mov,mp4,m4a,3gp,3g2,mj2)"

    def broken(name, generation):
        raise sc.StructuralFinding("ffprobe: moov atom not found")
    assert _scan({"o": MP4_HEAD}, "o", clamd, structural=ok)["coverage"]["structural"].startswith("ffprobe: ok")
    assert _scan({"p": b"%PDF-1.7 hi"}, "p", clamd, structural=ok)["coverage"].get("structural") is None
    assert calls == [("o", GEN)]
    r = _scan({"o": MP4_HEAD}, "o", clamd, structural=broken)
    assert r["findings"] == [{"name": "ffprobe: moov atom not found", "kind": "structural"}]


def test_S_FFPROBE_HTTP_FAILURE_IS_A_SCAN_ERROR_NOT_A_FINDING():
    from mnemscan.deploy import ffprobe_check

    class P:
        def __init__(self, rc, err, out=""):
            self.returncode, self.stderr, self.stdout = rc, err, out
    url_err = ffprobe_check("b", token=lambda: "t", run=lambda *a, **k: P(1, "Server returned 403 Forbidden"))
    with pytest.raises(sc.SourceError):
        url_err("x.mp4", GEN)
    bad = ffprobe_check("b", token=lambda: "t",
                        run=lambda *a, **k: P(1, "https://storage.googleapis.com/b/x.mp4: moov atom not found"))
    with pytest.raises(sc.StructuralFinding) as e:
        bad("x.mp4", GEN)
    assert "storage.googleapis.com" not in str(e.value) and "<object>" in str(e.value)
    good = ffprobe_check("b", token=lambda: "t",
                         run=lambda *a, **k: P(0, "", '{"format": {"format_name": "mov,mp4"}}'))
    seen = []

    def capture(cmd, **k):
        seen.append(cmd)
        return P(0, "", '{"format": {"format_name": "mov,mp4"}}')
    assert ffprobe_check("b", token=lambda: "t", run=capture)("x.mp4", GEN) == "ffprobe: ok (mov,mp4)"
    cmd = seen[0]
    assert cmd[-1].endswith(f"/b/x.mp4?generation={GEN}")
    assert cmd[cmd.index("-protocol_whitelist") + 1] == "https,tls,tcp"


@pytest.mark.parametrize("exc", [sc.SourceError("the structural check timed out"), RuntimeError("no ffprobe")])
def test_S2_A_STRUCTURAL_CHECK_THAT_FAILS_IS_A_SCAN_ERROR_NOT_A_404(clamd, exc):
    def boom(name, generation):
        raise exc
    r = _scan({"o": MP4_HEAD}, "o", clamd, structural=boom)
    assert r["error"] and r["findings"] == [] and r["coverage"]["whole"] is False


def test_S3_A_STAT_THAT_FAILS_IS_A_SCAN_ERROR(clamd):
    def stat(n):
        raise PermissionError("403")
    r = sc.scan("o", source=sc.Source(stat=stat, fetch=None), clamd=cd.Clamd("127.0.0.1", clamd.port), now=NOW)
    assert r["error"].startswith("the object could not be read")


def test_S4_THE_WHOLE_LIMIT_STAYS_UNDER_LIBCLAMAVS_2GB():
    assert sc.WHOLE_LIMIT < 2 ** 31 and sc.plan(2 ** 31) == [[0, sc.SLICE_BYTES], [2 ** 31 - sc.SLICE_BYTES, 2 ** 31]]


# ---- the API ----

@pytest.fixture
def client(clamd):
    from fastapi.testclient import TestClient
    objects = {"jti/ticket-1": b"clean bytes", "jti/ticket-2": b"x" + EICAR}
    app = create_app(source=_memory(objects), clamd=cd.Clamd("127.0.0.1", clamd.port, timeout=5),
                     now=lambda: NOW)
    return TestClient(app)


def test_T_HEALTH_SAYS_HOW_OLD_THE_SIGNATURES_ARE(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["db_age_hours"] == 8 and r.json()["stale"] is False


def test_U_SCAN_OVER_HTTP(client):
    ok = client.post("/scan", json={"object": "jti/ticket-1"}).json()
    assert ok["findings"] == [] and ok["coverage"]["whole"] is True
    hit = client.post("/scan", json={"object": "jti/ticket-2"}).json()
    assert hit["findings"][0]["kind"] == "signature"
    assert client.post("/scan", json={"object": "jti/nope"}).status_code == 404


@pytest.mark.parametrize("name", ["", "/abs", "a/../b", "a//b", "a/./b", "sp ace", "x" * 1025, 7, None,
                                  "drafts/a\n"])
def test_V_OBJECT_NAMES_ARE_CHECKED(client, name):
    assert not valid_object_name(name)
    assert client.post("/scan", json={"object": name}).status_code == 400


def test_W_HEALTH_503_WHEN_CLAMD_IS_DOWN():
    from fastapi.testclient import TestClient
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    app = create_app(source=_memory({}), clamd=cd.Clamd("127.0.0.1", port, timeout=1), now=lambda: NOW)
    assert TestClient(app).get("/health").status_code == 503


# ---- the report feeds the S1 record ----

def test_X_A_REPORT_BUILDS_A_THREAT_SCAN_RECORD(clamd):
    here = os.path.dirname(__file__)
    sys.path.insert(0, os.path.abspath(os.path.join(here, "..", "..", "content")))
    ts = pytest.importorskip("content.threat_scan")
    for data, verdict in ((b"fine", ts.CLEAN), (EICAR, ts.INFECTED)):
        r = _scan({"o": data}, "o", clamd)
        v = ts.classify(r["findings"], whole=r["coverage"]["whole"])
        assert v == verdict
        rec = ts.build_threat_scan(book_uuid="b", path="/x/o", sha256=r["sha256"], size=r["size"],
                                   engine=r["engine"], coverage=r["coverage"], verdict=v,
                                   findings=r["findings"], now=1_790_000_000,
                                   kuri="blake3:abcd1234" if ts.admits(v) else None)
        assert rec["disposition"] == (ts.ADMITTED if v == ts.CLEAN else ts.HELD)


@pytest.mark.skipif(not os.environ.get("MNEMSCAN_REAL_CLAMD"), reason="set MNEMSCAN_REAL_CLAMD=host:port")
def test_Z_REAL_CLAMD_FINDS_EICAR():
    host, _, port = os.environ["MNEMSCAN_REAL_CLAMD"].rpartition(":")
    c = cd.Clamd(host, int(port))
    assert "Eicar" in " ".join(c.instream([EICAR])) or "EICAR" in " ".join(c.instream([EICAR])).upper()
    assert c.instream([b"harmless"]) == []
    assert c.version().db_version.isdigit()


def test_Y_STRUCTURAL_FALSE_SKIPS_THE_CONTAINER_CHECK_FOR_A_SLICE(clamd):
    from fastapi.testclient import TestClient
    calls = []

    def check(name, generation):
        calls.append(name)
        raise sc.StructuralFinding("ffprobe: moov atom not found")   # a slice of an MP4 is no container
    app = create_app(source=_memory({"slice": MP4_HEAD}), clamd=cd.Clamd("127.0.0.1", clamd.port, timeout=5),
                     structural=check, now=lambda: NOW)
    c = TestClient(app)
    assert c.post("/scan", json={"object": "slice", "structural": False}).json()["findings"] == [] and calls == []
    assert c.post("/scan", json={"object": "slice"}).json()["findings"][0]["kind"] == "structural"
    assert c.post("/scan", json={"object": "slice", "structural": "no"}).status_code == 400
