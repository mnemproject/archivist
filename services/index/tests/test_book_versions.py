"""`POST /books/versions`: the version of many books in one question. Each book's answer is exactly what
`/books/{book}/root_kuri` says for it alone — never more — and a book not looked at is said to be so."""
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

import index.app as index_app
import index.routing as routing
from index.app import MAX_VERSION_BOOKS, create_app
from index.repository import InMemoryRepository, SqliteRepository
from index.resolver import Resolver
from index.routing import MisdirectedBook, RoutingGuard

R1, R2 = "blake3://" + "a1" * 32, "blake3://" + "a2" * 32


@pytest.fixture(params=["mem", "sqlite", "datastore"])
def repo(request, tmp_path):
    if request.param == "mem":
        return InMemoryRepository()
    if request.param == "datastore":
        from index.datastore_repository import DatastoreRepository, InMemoryDatastore
        return DatastoreRepository(InMemoryDatastore())
    return SqliteRepository(str(tmp_path / "index.db"))


class Guard:
    def __init__(self, elsewhere=(), stuck=(), release=None):
        self.elsewhere, self.stuck, self.release, self.checked = set(elsewhere), set(stuck), release, []

    def cached(self, book):
        return False, None

    def check(self, book):
        self.checked.append(book)
        if book in self.stuck:
            self.release.wait(10)
        if book in self.elsewhere:
            raise MisdirectedBook(book, 9, "https://other.example", None)


class Counts:
    def __init__(self):
        self.seen = []

    def record(self, *a):
        self.seen.append(a)


def _app(repo, **kw):
    return TestClient(create_app(None, Resolver(repo), **kw))


def _ask(client, *books):
    r = client.post("/books/versions", json={"books": list(books)})
    assert r.status_code == 200, r.text
    return r.json()


def test_many_books_in_one_read_on_every_backend(repo):
    repo.put_book("A", root_kuri=R1, paths={"/": R1})
    repo.put_book("B", root_kuri=R2, paths={"/": R2})
    assert repo.root_kuris(["A", "B", "A", "none"]) == {"A": R1, "B": R2}
    assert repo.root_kuris([]) == {}
    assert _ask(_app(repo), "A", "none", "B", "A") == {
        "versions": {"A": R1, "B": R2}, "unknown": ["none"], "misdirected": {}, "unread": []}


def test_more_books_than_one_sqlite_statement_holds(tmp_path):
    repo = SqliteRepository(str(tmp_path / "i.db"))
    for i in range(1100):
        repo.set_root(f"b{i}", f"r{i}")
    assert repo.root_kuris(f"b{i}" for i in range(1100)) == {f"b{i}": f"r{i}" for i in range(1100)}


def test_each_book_gets_what_the_single_question_says_and_no_more():
    repo = InMemoryRepository()
    repo.put_book("A", root_kuri=R1, paths={"/": R1})
    repo.put_book("gone", root_kuri=R2, paths={"/": R2})
    repo.record_serving_head("A", commit_kuri="c" * 9, root_kuri=R1, at=5.0)
    repo.record_serving_head("no-root", commit_kuri="d" * 9, root_kuri=R2, at=5.0)
    client = _app(repo, routing_guard=Guard(elsewhere=["gone"]))
    many = _ask(client, "A", "gone", "none", "no-root")
    assert set(many) == {"versions", "unknown", "misdirected", "unread"}
    assert client.get("/books/A/root_kuri").json()["root_kuri"] == many["versions"]["A"]
    single = client.get("/books/gone/root_kuri")
    assert single.status_code == 421
    assert many["misdirected"] == {"gone": {k: single.json()[k] for k in
                                            ("channel_id", "index_endpoint", "media_endpoint")}}
    assert "gone" not in many["versions"]                   # known here, and still not served here
    for b in ("none", "no-root"):
        assert client.get(f"/books/{b}/root_kuri").status_code == 404
    assert many["unknown"] == ["none", "no-root"]
    assert "c" * 9 not in str(many) and "d" * 9 not in str(many)


def test_a_routing_check_that_does_not_finish_is_unread_never_empty(monkeypatch):
    monkeypatch.setattr(index_app, "VERSIONS_ROUTING_SECONDS", 0.2)
    repo = InMemoryRepository()
    repo.put_book("A", root_kuri=R1, paths={"/": R1})
    repo.put_book("slow", root_kuri=R2, paths={"/": R2})
    release = threading.Event()
    try:
        got = _ask(_app(repo, routing_guard=Guard(stuck=["slow"], release=release)), "A", "slow")
    finally:
        release.set()
    assert got == {"versions": {"A": R1}, "unknown": [], "misdirected": {}, "unread": ["slow"]}


def test_every_book_is_checked_once_before_it_is_read():
    repo, guard, read = InMemoryRepository(), Guard(elsewhere=["B"]), []
    real = repo.root_kuris

    def reading(books):
        read.append((list(books), sorted(guard.checked)))
        return real(books)
    repo.root_kuris = reading
    repo.put_book("A", root_kuri=R1, paths={"/": R1})
    _ask(_app(repo, routing_guard=guard), "A", "A", "B")
    assert read == [(["A"], ["A", "B"])], "checked, each once, before the read, which never names a book served elsewhere"


class Chain:
    """The live chain map the real guard reads. Notes how many reads run at once; `gate` holds them."""

    def __init__(self, gate=None):
        self.asked, self.now, self.most, self.gate, self.lock = [], 0, 0, gate, threading.Lock()

    def channel_for_book(self, book):
        with self.lock:
            self.asked.append(book)
            self.now += 1
            self.most = max(self.most, self.now)
        if self.gate:
            self.gate.wait(10)
        time.sleep(0.001)
        with self.lock:
            self.now -= 1
        return None


def _real_guard(chain, **kw):
    return RoutingGuard(self_endpoint="https://me.example", mnembook=chain, store_factory=lambda b: None, **kw)


def test_the_chain_is_read_by_one_at_a_time_and_a_known_verdict_reads_nothing():
    repo, chain = InMemoryRepository(), Chain()
    repo.put_book("A", root_kuri=R1, paths={"/": R1})
    client = _app(repo, routing_guard=_real_guard(chain))
    books = ["A", *(f"x{i}" for i in range(20))]
    assert _ask(client, *books)["unread"] == [] and chain.most == 1 and len(chain.asked) == 21
    _ask(client, *books)
    assert len(chain.asked) == 21
    assert _ask(client, "later")["unknown"] == ["later"], "the first request let go of the reading"


def test_a_known_verdict_of_elsewhere_is_said_again():
    repo, guard = InMemoryRepository(), _real_guard(Chain())
    repo.put_book("moved", root_kuri=R1, paths={"/": R1})
    guard._classify = lambda b: ((9, "https://other.example", None), 60.0, True)
    client = _app(repo, routing_guard=guard)
    first = _ask(client, "moved")
    assert first["misdirected"]["moved"]["index_endpoint"] == "https://other.example" and first["versions"] == {}
    assert _ask(client, "moved") == first


def test_a_second_request_does_not_queue_behind_one_that_is_reading():
    repo, gate = InMemoryRepository(), threading.Event()
    repo.put_book("A", root_kuri=R1, paths={"/": R1})
    guard = _real_guard(Chain(gate))
    guard._cache["A"] = (None, float("inf"), True)
    client, first = _app(repo, routing_guard=guard), []
    t = threading.Thread(target=lambda: first.append(_ask(client, "stuck")))
    t.start()
    try:
        while not guard._mnembook.asked:
            time.sleep(0.01)
        got = _ask(client, "A", "new")
        assert got == {"versions": {"A": R1}, "unknown": [], "misdirected": {}, "unread": ["new"]}
        assert len(guard._mnembook.asked) == 1
    finally:
        gate.set()
        t.join()
    assert first[0]["unknown"] == ["stuck"]


def test_made_up_books_do_not_push_out_the_verdicts_of_real_ones(monkeypatch):
    monkeypatch.setattr(routing, "_CACHE_CAP", 10)
    guard = _real_guard(Chain(), ttl_seconds=15, failure_ttl_seconds=15)
    guard._cache["real"] = ((9, "https://other.example", None), float("inf"), True)
    for i in range(50):
        guard.check(f"x{i}")
    assert guard.cached("real") == (True, (9, "https://other.example", None)) and len(guard._cache) <= 10


def test_every_book_that_is_bound_keeps_its_verdict_among_made_up_ones(monkeypatch):
    """Read through the guard itself: one that moved, one served here, one with nothing published about it."""
    from physical.channel_config import build_channel_config
    monkeypatch.setattr(routing, "_CACHE_CAP", 10)
    bound = {"moved": 1, "mine": 2, "nothing said": 3}
    said = {f"k{bound[b]}": json.dumps(build_channel_config(b, bound[b], index_endpoint=url)).encode()
            for b, url in (("moved", "https://other.example"), ("mine", "https://me.example"))}
    chain = Chain()
    chain.channel_for_book = bound.get
    chain.channel_functional_metadata = lambda c: f"k{c}" if f"k{c}" in said else None
    guard = _real_guard(chain)
    guard._store_factory = lambda b: said
    with pytest.raises(MisdirectedBook):
        guard.check("moved")
    guard.check("mine")
    guard.check("nothing said")
    for i in range(50):
        guard.check(f"x{i}")
    assert guard.cached("moved")[1][:2] == (1, "https://other.example")
    assert guard.cached("mine") == guard.cached("nothing said") == (True, None)


def test_a_known_verdict_is_not_used_past_its_time():
    now = [1000.0]
    guard = _real_guard(Chain(), clock=lambda: now[0], ttl_seconds=60)
    guard._classify = lambda b: ((9, "https://other.example", None), 60.0, True)
    with pytest.raises(MisdirectedBook):
        guard.check("moved")
    now[0] += 59
    assert guard.cached("moved")[0] is True
    now[0] += 2
    assert guard.cached("moved") == (False, None)


def test_two_callers_at_once_never_get_each_others_books(tmp_path):
    repo = SqliteRepository(str(tmp_path / "i.db"))
    for i in range(80):
        repo.set_root(f"b{i}", f"r{i}")
    lists, wrong, stop = [[f"b{i}" for i in range(40)], [f"b{i}" for i in range(40, 80)]], [], time.monotonic() + 2

    def many(books):
        want = {b: "r" + b[1:] for b in books}
        while time.monotonic() < stop and not wrong:
            try:
                if repo.root_kuris(books) != want or repo.root_kuri(books[0]) != want[books[0]]:
                    wrong.append(books[0])
            except Exception as e:  # noqa: BLE001 — a raise is the same fault
                wrong.append(repr(e))
    ts = [threading.Thread(target=many, args=(lists[i % 2],)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert wrong == []


def test_a_store_that_cannot_answer_has_no_route():
    assert TestClient(create_app(None, object())).post("/books/versions", json={"books": ["A"]}).status_code in (404, 405)


def test_the_list_is_bounded_before_anything_runs():
    guard = Guard()
    client = _app(InMemoryRepository(), routing_guard=guard)
    for books in ([], ["x"] * (MAX_VERSION_BOOKS + 1), ["x" * 65], [""]):
        assert client.post("/books/versions", json={"books": books}).status_code == 422
    assert guard.checked == []


def test_counts_each_known_book_and_one_unknown():
    repo, counts = InMemoryRepository(), Counts()
    repo.put_book("A", root_kuri=R1, paths={"/": R1})
    _ask(_app(repo, metrics=counts), "A", "x", "y", "z")
    assert counts.seen == [("A", "list", True), ("x", "list", False)]


def test_the_real_datastore_client_asks_in_lookups_of_a_thousand():
    from types import SimpleNamespace

    from index.datastore_repository import DatastoreRepository, GoogleDatastoreClient

    class Entity(dict):
        def __init__(self, key, **props):
            super().__init__(**props)
            self.key = key

    class Google:
        def __init__(self):
            self.lookups = []

        def key(self, *path):
            return SimpleNamespace(name=path[-1], path=path)

        def get_multi(self, keys):
            self.lookups.append(len(keys))
            return [Entity(k, root_kuri=f"r-{k.name}") for k in keys if k.name != "b7"]

    google, client = Google(), GoogleDatastoreClient.__new__(GoogleDatastoreClient)     # skip the lazy google import
    client._ds = google
    got = DatastoreRepository(client).root_kuris(f"b{i}" for i in range(1200))
    assert google.lookups == [1000, 200]
    assert len(got) == 1199 and "b7" not in got and got["b1100"] == "r-b1100"
