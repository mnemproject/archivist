"""Stage 3 — per-channel request metrics: the `MetricsRecorder` (record/snapshot/drain, the
unresolved-channel bucket, the never-raises contract, the concurrent-increment exactness) and the
`GET /metrics` route driven through a TestClient (counted on 200 AND 403, and NOT counted when the
routing 421 pre-gate rejects the request — that traffic is not this index's)."""
import threading

import pytest
from fastapi.testclient import TestClient

from index.app import create_app
from index.authz import AuthorizingResolver
from index.capability import CapabilityMinter
from index.metrics import MetricsRecorder
from index.repository import InMemoryRepository
from index.resolver import Resolver
from index.routing import MisdirectedBook

BOOK, CHANNEL = "BK", 7
ROOT = "blake3://" + "ab" * 32
KURI = "blake3://" + "11" * 32
KEY = b"0" * 32


# --- MetricsRecorder unit -----------------------------------------------------------------------

def test_record_rolls_up_by_channel_book_and_outcome():
    rec = MetricsRecorder(channel_of={"a": 12, "b": 12}.get)
    rec.record("a", "read", True)
    rec.record("a", "read", True)
    rec.record("a", "read", False)
    rec.record("b", "write", True)
    rec.record("a", "list", True)
    snap = rec.snapshot()
    assert snap["total"] == 5
    ch = snap["channels"]["12"]
    assert ch["read"] == {"ok": 2, "deny": 1}
    assert ch["write"] == {"ok": 1, "deny": 0}
    assert ch["list"] == {"ok": 1, "deny": 0}
    assert ch["total"] == 5
    assert ch["book_uuids"] == ["a", "b"]


def test_list_unsigned_class_snapshots_without_keyerror():
    # Regression (B1 accept-both): GET /list records a `list_unsigned` class. snapshot() built the
    # channel dict with only read/write/list, so the FIRST unsigned /list (the DEFAULT transition
    # state) crashed /metrics with KeyError — taking down the very telemetry the migration watches
    # ("list_unsigned → 0" before flipping require_list_auth). It must render, and an UNKNOWN class
    # must be tolerated (never 500 /metrics).
    rec = MetricsRecorder(channel_of={"a": 12}.get)
    rec.record("a", "list_unsigned", True)
    rec.record("a", "list_unsigned", False)
    rec.record("a", "some_future_class", True)          # tolerated, not a crash
    snap = rec.snapshot()                                # must NOT raise
    ch = snap["channels"]["12"]
    assert ch["list_unsigned"] == {"ok": 1, "deny": 1}
    assert ch["some_future_class"] == {"ok": 1, "deny": 0}
    assert ch["total"] == 3


def test_unresolved_book_counts_under_null_channel():
    # channel_of -> None (ACL fail-closed / unmapped book): the traffic is bucketed under "null",
    # never dropped — exactly what a custodian wants to see during an outage.
    rec = MetricsRecorder(channel_of=lambda b: None)
    rec.record("ghost", "read", False)
    rec.record("ghost", "read", False)
    snap = rec.snapshot()
    assert snap["channels"]["null"]["read"] == {"ok": 0, "deny": 2}
    assert "12" not in snap["channels"]


def test_record_never_raises_even_if_channel_of_explodes():
    def boom(_book):
        raise RuntimeError("chain read blew up")

    rec = MetricsRecorder(channel_of=boom)
    rec.record(BOOK, "read", True)          # must swallow — a metrics bug never 500s an authorize
    assert rec.snapshot()["total"] == 0     # the data point is dropped, not propagated


def test_channel_of_memoized_wrapper_called_once_per_book():
    # the recorder shares the runtime's memoizing channel_of wrapper; prove the wrapper resolves a
    # given book exactly once no matter how many verdicts count against it (zero repeat chain reads).
    calls: dict[str, int] = {}

    def uncached(book):
        calls[book] = calls.get(book, 0) + 1
        return CHANNEL

    memo: dict[str, int] = {}

    def wrapped(book):
        c = memo.get(book)
        if c is not None:
            return c
        r = uncached(book)
        if r is not None:
            memo[book] = r
        return r

    rec = MetricsRecorder(channel_of=wrapped)
    for _ in range(50):
        rec.record(BOOK, "read", True)
    assert calls[BOOK] == 1


def test_drain_returns_delta_rows_and_snapshot_stays_monotonic():
    rec = MetricsRecorder(channel_of={"a": 3}.get)
    rec.record("a", "read", True)
    rec.record("a", "read", True)
    rows = rec.drain()
    assert rows == [{"channel_id": 3, "book_uuid": "a", "endpoint_class": "read",
                     "outcome": "ok", "count": 2}]
    # the detector contract: `requests` counters NEVER go backwards — a drain advances the flushed
    # mark but leaves the live counters intact (a mid-window flush must not hand the hotspot
    # detector a negative diff)
    assert rec.snapshot()["total"] == 2
    assert rec.drain() == []                # nothing new since the mark → a second drain is empty
    rec.record("a", "read", False)
    assert rec.snapshot()["total"] == 3     # still cumulative across the drain
    assert rec.drain() == [{"channel_id": 3, "book_uuid": "a", "endpoint_class": "read",
                            "outcome": "deny", "count": 1}]   # only the post-drain delta


def test_pending_previews_the_delta_without_advancing_the_mark():
    rec = MetricsRecorder(channel_of={"a": 3}.get)
    rec.record("a", "list", True)
    tail = rec.pending()
    assert tail == [{"channel_id": 3, "book_uuid": "a", "endpoint_class": "list",
                     "outcome": "ok", "count": 1}]
    assert rec.pending() == tail            # pending() is a read — repeatable
    assert rec.drain() == tail              # the mark only advances on drain()
    assert rec.pending() == []


def test_concurrent_increments_are_exact():
    rec = MetricsRecorder(channel_of={"a": 1}.get)
    threads, per_thread = 8, 500

    def hammer():
        for _ in range(per_thread):
            rec.record("a", "read", True)

    ts = [threading.Thread(target=hammer) for _ in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert rec.snapshot()["channels"]["1"]["read"]["ok"] == threads * per_thread


# --- GET /metrics through the app ---------------------------------------------------------------

class _FakeMnembook:
    def __init__(self, listeners):
        self._listeners = listeners

    def is_listener(self, channel_id, address):
        return address in self._listeners.get(channel_id, set())


class _Guard:
    """A minimal routing guard: raises MisdirectedBook for a foreign book, else no-op."""

    def __init__(self, foreign):
        self._foreign = foreign

    def check(self, book_uuid):
        if book_uuid == self._foreign:
            raise MisdirectedBook(book_uuid=book_uuid, channel_id=99,
                                  index_endpoint="https://other", media_endpoint="https://other-media")


def _metric_client(*, routing_guard=None):
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT, "/photos/a.jpg": KURI})
    resolver = Resolver(repo)
    recorder = MetricsRecorder(channel_of={BOOK: CHANNEL}.get, clock=lambda: 1000.0)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY, clock=lambda: 1000.0),
                                     _FakeMnembook({CHANNEL: {"5Alice"}}),
                                     channel_of={BOOK: CHANNEL}.get)
    app = create_app(authorizer, resolver, metrics=recorder, trusted_principal_lane=True,
                     metrics_report=lambda: {"ok": True, "requests": recorder.snapshot()},
                     routing_guard=routing_guard)
    return TestClient(app), recorder


def test_metrics_route_counts_200_and_403():
    client, rec = _metric_client()
    assert client.post("/authorize", json={"book_uuid": BOOK, "path": "/photos/a.jpg",
                                            "principal": "5Alice"}).status_code == 200
    assert client.post("/authorize", json={"book_uuid": BOOK, "path": "/photos/a.jpg",
                                            "principal": "5Carol"}).status_code == 403
    body = client.get("/metrics").json()
    ch = body["requests"]["channels"][str(CHANNEL)]
    assert ch["read"] == {"ok": 1, "deny": 1}       # both the grant AND the denial counted


def test_metrics_route_counts_list_and_root_kuri():
    client, rec = _metric_client()
    client.get(f"/books/{BOOK}/root_kuri")           # 200 -> list ok
    client.get("/books/UNKNOWN/root_kuri")           # 404 -> list deny
    client.get(f"/books/{BOOK}/list")                # UNSIGNED accept-both -> list_unsigned ok (B1)
    snap = rec.snapshot()
    ch = snap["channels"][str(CHANNEL)]
    assert ch["list"] == {"ok": 1, "deny": 0}                     # root_kuri only …
    assert ch["list_unsigned"] == {"ok": 1, "deny": 0}            # … the unsigned /list is its own class
    assert snap["channels"]["null"]["list"] == {"ok": 0, "deny": 1}   # unknown book -> null channel


def test_misdirected_request_is_not_counted():
    # the 421 pre-gate raises BEFORE the handler's record() — a foreign channel's traffic belongs to
    # whichever index serves it, never this one.
    client, rec = _metric_client(routing_guard=_Guard(foreign="FOREIGN"))
    r = client.post("/authorize", json={"book_uuid": "FOREIGN", "path": "/x", "principal": "5Alice"})
    assert r.status_code == 421
    assert rec.snapshot()["total"] == 0


def test_metrics_route_absent_when_unwired():
    repo = InMemoryRepository()
    resolver = Resolver(repo)
    authorizer = AuthorizingResolver(resolver, CapabilityMinter(KEY), _FakeMnembook({}),
                                     channel_of=lambda b: None)
    client = TestClient(create_app(authorizer, resolver, trusted_principal_lane=True))  # no metrics
    assert client.get("/metrics").status_code == 404


# --- the WRITE batch + the presence negotiation: what the counters must say ------------------------
#
# A batch route's metrics are the custodian's load evidence, and the element count is ATTACKER-CONTROLLED
# (the routes are reachable before the token is verified). The read batch settled the rule: one record per
# GRANT on success, exactly ONE on denial. These hold that rule on the write side — and pin the class tag,
# because a push counted as `read` makes a book look like it is being served.

class _StubAuthorizer:
    """Answers the batch calls directly, so the route's metrics behaviour is what is under test."""

    def __init__(self, *, write_grants=None, present=None):
        self._write_grants, self._present = write_grants, present

    def authorize_write_batch(self, token, delegation, kuris):
        return self._write_grants

    def presence_batch(self, token, delegation, kuris):
        return self._present


def _batch_client(authorizer):
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths={"/": ROOT})
    rec = MetricsRecorder(channel_of={BOOK: CHANNEL}.get, clock=lambda: 1000.0)
    app = create_app(authorizer, Resolver(repo), metrics=rec)
    return TestClient(app), rec


def _batch_body(kuris):
    return {"token": {"book": BOOK, "kuri": "batch:x", "ts": 1, "nonce": "n", "signature": "00"},
            "delegation": {"address": "a", "device_pub": "d", "expiry": 1, "signature": "00"},
            "kuris": list(kuris)}


def test_write_batch_records_one_WRITE_per_grant():
    from index.authz import Grant
    ks = [f"blake3://{i:02x}" for i in range(5)]
    client, rec = _batch_client(_StubAuthorizer(
        write_grants=[Grant(kuri=k, capability="", expires_at=1300, redirect_url=f"https://put/{k}")
                      for k in ks]))
    r = client.post("/authorize-write-batch", json=_batch_body(ks))
    assert r.status_code == 200
    assert [g["put_url"] for g in r.json()["grants"]] == [f"https://put/{k}" for k in ks]
    ch = rec.snapshot()["channels"][str(CHANNEL)]
    assert ch["write"] == {"ok": 5, "deny": 0}, "a batch must not deflate the write counters"
    assert ch["read"] == {"ok": 0, "deny": 0}, "a push counted as read makes a book look like it is served"


def test_a_DENIED_write_batch_records_exactly_one_metric():
    """Never one per element: the element count is attacker-controlled and these counters are evidence a
    custodian acts on. 100 kuris in a refused body must move the deny counter by 1."""
    client, rec = _batch_client(_StubAuthorizer(write_grants=None))
    r = client.post("/authorize-write-batch", json=_batch_body(f"blake3://{i:02x}" for i in range(100)))
    assert r.status_code == 403
    assert rec.snapshot()["channels"][str(CHANNEL)]["write"] == {"ok": 0, "deny": 1}


def test_presence_batch_records_one_read_per_CALL_and_one_on_denial():
    """The negotiation mints nothing — it answers a question. Counting it per kuri would make one push
    look like a book being served."""
    ks = [f"blake3://{i:02x}" for i in range(20)]
    client, rec = _batch_client(_StubAuthorizer(present=ks[:7]))
    r = client.post("/presence-batch", json=_batch_body(ks))
    assert r.status_code == 200 and r.json()["present"] == ks[:7]

    denied, drec = _batch_client(_StubAuthorizer(present=None))
    assert denied.post("/presence-batch", json=_batch_body(ks)).status_code == 403
    assert rec.snapshot()["channels"][str(CHANNEL)]["read"] == {"ok": 1, "deny": 0}
    assert drec.snapshot()["channels"][str(CHANNEL)]["read"] == {"ok": 0, "deny": 1}


def test_an_OVERSIZED_batch_body_is_refused_before_any_handler_code_runs():
    """The ceiling is enforced at the request MODEL, so an unauthenticated caller cannot make the index
    parse a million kuris — nor move a counter by posting them."""
    from index.authz import MAX_BATCH_KURIS
    client, rec = _batch_client(_StubAuthorizer(write_grants=None))
    body = _batch_body(f"blake3://{i:04x}" for i in range(MAX_BATCH_KURIS + 1))
    assert client.post("/authorize-write-batch", json=body).status_code == 422
    assert client.post("/presence-batch", json=body).status_code == 422
    assert rec.snapshot()["total"] == 0
