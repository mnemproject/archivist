"""`book.py` on its own: names, and what it says when this process has no key. Saving over a chain, with a real card made by a
deploy, is in `services/custodian-toolbox/tests/test_service_identity.py`."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import book as b  # noqa: E402


@pytest.mark.parametrize("name", ["", "/", "a//b", "../key", "a/../b", ".ytypes/x", "a/.hidden", " a", "a\nb"])
def test_a_bad_name_is_refused_before_anything_is_opened(name):
    with pytest.raises(ValueError, match="not a name"):
        b.Book("none", "none").save(name, b"x")


def test_what_is_saved():
    assert (b._bytes(b"\x00"), b._bytes("ä"), json.loads(b._bytes({"a": [1]}))) == (b"\x00", "ä".encode(), {"a": [1]})
    assert b._path("reports/2027-01/05/daily.json") == b._path("/reports/2027-01/05/daily.json/")


def test_without_a_key_it_says_so():
    for book in (b.book, b.Book("", "{}"), b.Book("0x" + "ab" * 32)):
        with pytest.raises(b.NoBook, match="from a code book"):
            book.save("a.json", {})


def test_the_key_leaves_the_environment_when_book_is_imported():
    """In a process of its own: neither the app nor a program it starts finds the settings, and nothing prints them."""
    import subprocess
    seed = "ab" * 32
    code = ("import os, subprocess, sys; from book import book, _OWN; "
            "print(dict(os.environ)); print(vars(book)); print(_OWN); "
            "print(subprocess.run([sys.executable, '-c', 'import os; print(dict(os.environ))'], capture_output=True, text=True).stdout); "
            "print('held', len(book._own[0].value), book._own[1].value == 'THE-CARD')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=HERE,
                         env={**os.environ, b.KEY: "mnem-service-key:0x" + seed, b.CARD: "THE-CARD"}).stdout
    assert seed not in out and "THE-CARD" not in out and "MNEM_SERVICE" not in out and f"held {len('mnem-service-key:0x') + 64} True" in out


def test_a_key_and_card_that_do_not_fit_are_named_without_quoting_either():
    pytest.importorskip("mnem_core")
    pytest.importorskip("substrateinterface")
    for key, card in (("not-a-key-zz", "{}"), ("0x" + "ab" * 32, "secret-looking"), ("0x" + "ab" * 32, "{}")):
        with pytest.raises(b.NoBook) as e:
            b.Book(key, card).read("a.json")
        assert "do not fit" in str(e.value) and key not in str(e.value) and "secret-looking" not in str(e.value)
        assert e.value.__context__ is None


def test_opening_the_app_opens_no_book():
    assert b.book._open is None


def test_the_index_is_asked_in_json_and_its_refusal_is_read():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    asked = []

    class Index(BaseHTTPRequestHandler):
        def do_POST(self):
            asked.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            body = b"not json" if self.path == "/odd" else b'{"detail": "not seated"}'
            self.send_response(200 if self.path == "/ok" else 403)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Index)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        at = f"http://127.0.0.1:{server.server_port}"
        assert b._post_json(at + "/ok", {"a": 1}) == (200, {"detail": "not seated"}) and asked == [{"a": 1}]
        assert b._post_json(at + "/no", {}) == (403, {"detail": "not seated"})
        assert b._post_json(at + "/odd", {}) == (403, {"detail": "HTTP 403"})
    finally:
        server.shutdown()
        server.server_close()


def test_what_cannot_be_saved_is_refused_before_anything_is_opened():
    import datetime
    book = b.Book("none", "none")
    for data in ({"at": datetime.date(2027, 1, 5)}, {"n": float("nan")}, {1, 2}):
        with pytest.raises(ValueError, match="as JSON"):
            book.save("a.json", data)
    with pytest.raises(ValueError, match="not a name"):
        book.save(None, "x")
    with pytest.raises(ValueError, match="folder"):
        book.save("a", "x", ytype="/ytypes/list/")
    assert b._path("e\u0301.txt") == b._path("\u00e9.txt")


@pytest.mark.parametrize("text,verdict", [
    ("relay GET https://r/chain/signing-context -> HTTP 503", "asleep"),
    ("relay POST https://r/chain/submit-prepared -> HTTP 502: {'detail': \"{'code': 1014, 'message': 'Priority is too low'}\"}", "raced"),
    ("relay POST https://r/chain/submit-prepared -> HTTP 502: {'detail': \"{'code': 1010, 'data': 'Transaction is outdated'}\"}", "raced"),
    ("RootMismatch", "raced"),
    ("relay POST https://r/chain/submit-prepared -> HTTP 502: {'detail': \"{'code': 1010, 'data': 'Inability to pay some fees'}\"}", "no"),
    ("relay POST https://r/chain/submit-prepared -> HTTP 502: {'detail': 'BrokenPipe'}", "lost"),
    ("relay POST https://r/chain/submit-prepared failed: timed out", "lost"),
    ("authorize-write failed (403): not seated", "no"), ("relay GET https://r/x -> HTTP 401", "no"),
    ("HTTP Error 403: Forbidden", "no"), ("HTTP Error 404: Not Found", "lost"),
    ("relay POST https://r/chain/submit-prepared -> HTTP 400: {'detail': 'bad request: KeyError'}", "lost"),
    ("relay GET https://r/chain/channel-metadata?channel=1010 -> HTTP 502", "lost"),
    ("NodeNotInChannelActantSet", "no")])
def test_what_a_failure_means_for_the_next_try(text, verdict):
    client = pytest.importorskip("mnem_core.mnembook.client")
    assert b._verdict(client.ChainError(text)) == verdict
    assert b._verdict(ValueError("/stale/x.json goes through a file")) == "no" == b._verdict(RuntimeError("only the committer"))


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(b, "_clock", lambda: now[0])
    monkeypatch.setattr(b, "_sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def _book(monkeypatch, commit, connect=None):
    class Archiver:
        made = 0

        def archive(self, plain, channel, key):
            Archiver.made += 1
            return f"kuri-{Archiver.made}"
    book = b.Book("none", "none")
    opened = {"archiver": Archiver(), "channel": 1, "key": b._Hidden(b"THE-BOOK-KEY")}
    monkeypatch.setattr(book, "_connect", lambda: (connect() if connect else None) or opened)
    monkeypatch.setattr(book, "_commit", commit)
    return book, Archiver


def test_a_save_waits_for_a_sleeping_chain_also_when_it_is_the_first(monkeypatch, clock):
    asleep = RuntimeError("relay GET https://r/chain/signing-context -> HTTP 503")
    awake_at = 150

    def wake(*_a):
        if clock[0] < awake_at:
            raise asleep
    book, archiver = _book(monkeypatch, wake, connect=wake)
    assert book.save("a.json", {}) == "kuri-1" and clock[0] >= awake_at
    awake_at = 10 ** 6
    with pytest.raises(b.SaveFailed, match="was not saved") as e:
        book.save("b.json", {})
    assert not e.value.maybe_saved and archiver.made == 2              # nothing was sent, and it says so


def test_a_commit_whose_answer_is_lost_goes_out_again_as_the_same_one(monkeypatch, clock):
    sent = []

    def lost(b_, path, kuri, *_rest):
        sent.append(kuri)
        _rest[-1].append("sent")
        if len(sent) < 4:
            raise OSError("timed out")
    book, archiver = _book(monkeypatch, lost)
    assert book.save("a.json", {}) == "kuri-1" and set(sent) == {"kuri-1"} and archiver.made == 1

    def never(*a):
        a[-1].append("sent")
        raise OSError("timed out")
    book, _ = _book(monkeypatch, never)
    with pytest.raises(b.SaveFailed, match="may or may not") as e:
        book.save("a.json", {})
    assert e.value.maybe_saved


def test_a_failure_before_anything_is_sent_is_not_a_maybe(monkeypatch, clock):
    answers = [OSError("timed out"), RuntimeError("authorize-write failed (403): not seated")]
    book, _ = _book(monkeypatch, lambda *a: (_ for _ in ()).throw(answers.pop(0)))
    with pytest.raises(b.SaveFailed, match="was not saved.*403") as e:
        book.save("a.json", {})
    assert not e.value.maybe_saved


def test_a_race_right_after_a_long_wake_up_is_tried_again(monkeypatch, clock):
    raced = []

    def commit(*_a):
        if clock[0] < 150:
            raise RuntimeError("relay GET https://r/x -> HTTP 503")
        if len(raced) < 3:
            raced.append(1)
            raise RuntimeError("RootMismatch")
    book, _ = _book(monkeypatch, commit)
    assert book.save("a.json", {}) == "kuri-1"


def test_nobody_waits_longer_than_the_whole_time_and_a_waiting_save_blocks_no_other(monkeypatch, clock):
    book, _ = _book(monkeypatch, lambda *a: (_ for _ in ()).throw(RuntimeError("relay GET https://r/x -> HTTP 503")))
    free = []

    def sleep(s):
        free.append(book._lock.acquire(blocking=False) and (book._lock.release() or True))
        clock[0] += s
    monkeypatch.setattr(b, "_sleep", sleep)
    with pytest.raises(b.SaveFailed):
        book.save("a.json", {})
    assert clock[0] <= b.WAKE and free and all(free)
    held = []
    monkeypatch.setattr(book, "_lock", type("Held", (), {"acquire": lambda self, timeout: held.append(timeout) or False})())
    with pytest.raises(b.SaveFailed, match="other saves"):
        book.save("b.json", {})
    assert held == pytest.approx([b.IN_ALL])


def test_saves_of_one_name_land_in_the_order_they_were_called_and_other_names_go_past(monkeypatch):
    import threading
    import time
    awake, landed = threading.Event(), []
    monkeypatch.setattr(b, "_sleep", lambda s: time.sleep(0.01))

    def commit(_b, path, kuri, *_rest):
        if path == "/state.json" and not awake.is_set():
            raise RuntimeError("relay GET https://r/x -> HTTP 503")
        landed.append((path, kuri))
    book, _ = _book(monkeypatch, commit)
    monkeypatch.setattr(book, "_connect", lambda: {"channel": 1, "key": b._Hidden(b"k"), "archiver": type("A", (), {
        "archive": lambda self, plain, channel, key: plain.decode()})()})
    saves = []
    for n in range(4):
        saves.append(threading.Thread(target=book.save, args=("state.json", f"version {n}")))
        saves[-1].start()
        while len(book._waiting.get("/state.json", ())) <= n:
            time.sleep(0.001)
    assert book.save("other.json", "x") == "x" and landed == [("/other.json", "x")]
    awake.set()
    for t in saves:
        t.join(10)
    assert landed[1:] == [("/state.json", f"version {n}") for n in range(4)] and book._waiting == {}
    monkeypatch.setattr(b, "IN_ALL", 0.01)                              # an earlier one that never ends
    with book._turn("/state.json"):
        with pytest.raises(b.SaveFailed, match="earlier saves of it") as e:
            book.save("state.json", "late")
    assert not e.value.maybe_saved and book._waiting == {}


def test_a_refusal_is_told_at_once(monkeypatch, clock):
    book, _ = _book(monkeypatch, lambda *a: (_ for _ in ()).throw(RuntimeError("authorize-write failed (403): not seated")))
    with pytest.raises(b.SaveFailed, match="403") as e:
        book.save("a.json", {})
    assert clock[0] == 0 and not e.value.maybe_saved


def test_an_error_report_that_prints_variables_shows_no_key(monkeypatch, clock):
    pytest.importorskip("mnem_core")
    pytest.importorskip("substrateinterface")
    book, _ = _book(monkeypatch, lambda *a: (_ for _ in ()).throw(OSError("timed out")))
    seed = "ab" * 32
    real = b._unlock

    def no_package(raw, card):                                         # the client is not in the image: found only there
        monkeypatch.setitem(sys.modules, "substrateinterface", None)
        return real(raw, card)
    for call in (lambda: book.save("a.json", {}), lambda: b.Book("mnem-service-key:0x" + seed, "{}").save("a.json", {}),
                 lambda: b.Book("mnem-service-key:0x" + seed, "{}").save("a.json", {})):
        with pytest.raises(RuntimeError) as e:
            call()
        said, tb = "", e.value.__traceback__
        while tb:
            if tb.tb_frame.f_code.co_filename.endswith("/book.py"):
                said += repr(dict(tb.tb_frame.f_locals))
            tb = tb.tb_next
        assert said and e.value.__context__ is None and "THE-BOOK-KEY" not in said and seed not in said
        if b._unlock is no_package:
            assert "substrateinterface is not in the image" in str(e.value)
        monkeypatch.setattr(b, "_unlock", no_package if "do not fit" in str(e.value) else real)
