"""SL6b — STAGING WRITES GO ON THE BOOK WRITE GRANT (docs/oar-store-lane-and-timeline-plan.md).

Measured on rev 00018 (2026-09-28): the operator's journal Store made three `POST /authorize-write`
(0.12–0.22 s each, one IAM-signed URL per object) and three PUTs while STAGING — the record leaf, its
timeline entry and its facet — before a commit whose flush already wrote on the book grant (W3). Staging
wrote through `CachingProxyBackend.write` → `HttpGatewayBackend.write` → its per-object `put` seam.

What these pin, over the REAL `HttpGatewayBackend` with only its HTTP seams doubled:

- a staging act writes every object it seals in ONE bulk request, and asks `/authorize-write` for none;
- a media server without the bulk routes still gets every object, per object, as before;
- a write that cannot land raises out of the stage, and nothing is recorded as staged;
- a staging block that raises writes nothing at all.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.kilai_window import KilaiWindow  # noqa: E402
from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.app_session import WINDOW_SECONDS, InMemorySessionStore, InMemoryTaskClient, open_windows  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.gateway_backend import CAPABILITY_HEADER, HttpGatewayBackend  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402
from content.store import blake3_kuri  # noqa: E402

KEY = generate_key()
CID = 1
T1 = "2026-09-28T10:00:00Z"
MEDIA = "https://media.test"


class _HttpFail(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.code = code


class Gateway:
    """The media server + index a gateway lane talks to, over origin's own store: `put` is the per-object
    `/authorize-write` + signed PUT seam (counted), `post` answers the bulk `put` / `put-levels` routes on
    the book WRITE capability (counted per request, frames recorded), `get` serves reads."""

    def __init__(self, origin_backend, *, routes=True, fail_frames=False, fail_put=False):
        self.origin = origin_backend
        self.routes = routes
        self.fail_frames = fail_frames
        self.fail_put = fail_put
        self.authorize_writes: list = []       # kuris written through `/authorize-write` + PUT
        self.bulk_requests: list = []          # per request: the kuris it carried
        self.accepts = 0

    def put(self, book, kuri, data):
        self.authorize_writes.append(kuri)
        if self.fail_put:
            raise _HttpFail(500)
        self.origin.write(kuri, bytes(data))

    def get(self, url, headers):
        kuri = url.rsplit("/objects/", 1)[1]
        if not self.origin.exists(kuri):
            raise _HttpFail(404)
        return self.origin.read(kuri)

    @staticmethod
    def _frames(body):
        frames, i = [], 0
        while i < len(body):
            if body.startswith(b"--\n", i):
                i += 3
                continue
            nl = body.index(b"\n", i)
            kuri, n = body[i:nl].decode().rsplit(" ", 1)
            frames.append((kuri, body[nl + 1: nl + 1 + int(n)]))
            i = nl + 1 + int(n)
        return frames

    def post(self, url, data, headers):
        data = bytes(data)
        if url.endswith("/objects/put-levels") or url.endswith("/objects/put"):
            if not self.routes:
                raise _HttpFail(404 if url.endswith("put-levels") else 405)
            assert headers[CAPABILITY_HEADER] == "WCAP", "the bulk write went without the book write grant"
            frames = self._frames(data)
            self.bulk_requests.append([k for k, _b in frames])
            lines = []
            for k, b in frames:
                if self.fail_frames or blake3_kuri(b) != k:
                    lines.append(f"{k} failed")
                else:
                    self.origin.write(k, b)
                    lines.append(f"{k} ok")
            return ("\n".join(lines) + "\n").encode()
        self.accepts += 1                          # the accept route: never expected here
        raise AssertionError(f"unexpected POST {url}")


def _origin(tmp_path):
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    cfg = default_config("local", storage_dir=str(tmp_path / "origin"),
                         index_db_path=str(tmp_path / "origin-i.db"), inventory_channel_id=CID)
    s = build_stack(cfg, chain_client=chain, content_key=KEY)
    s.commit("BK", "/docs/a.txt", b"alpha", CID, key=KEY, signer="op", committed_at=T1)
    return s, chain


def _gateway_shallow(tmp_path, **gw_kw):
    """A shallow worktree whose origin is reached over the GATEWAY lane — the real `HttpGatewayBackend`
    behind the real `CachingProxyBackend`, exactly as a cloud residency wires it."""
    from content.store import CachingProxyBackend, LocalDirBackend
    origin_s, chain = _origin(tmp_path)
    gw = Gateway(origin_s.book_store("BK").backend, **gw_kw)

    def factory(bu):
        backend = HttpGatewayBackend(MEDIA, bu, lambda book, kuri: ("RCAP", None), get=gw.get, post=gw.post,
                                     put=gw.put, book_write_mint=lambda book: ("WCAP", 10**10))
        return CachingProxyBackend(LocalDirBackend(str(tmp_path / "cache" / bu)), backend)
    cfg = default_config("local", storage_dir=str(tmp_path / "local"),
                         index_db_path=str(tmp_path / "local-i.db"), inventory_channel_id=CID)
    local_s = build_stack(cfg, chain_client=chain, content_key=KEY, content_backend_factory=factory)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    return kl, gw, origin_s, chain


class _Clock:
    def __init__(self, t=1_757_000_000.0):
        self.t = float(t)

    def __call__(self):
        return self.t


def _window(kl):
    clock = _Clock()
    store = InMemorySessionStore()
    return KilaiWindow(kl, store=store, signer="op", now=clock, tasks=InMemoryTaskClient()), store, clock


def _journal_burst():
    # the journal Store's shape: the record, its timeline entry, its facet — three leaves, one burst
    return [{"path": "/journal/2026/09/28/entry.txt", "data": b"the record"},
            {"path": "/timeline/2026/09/28/entry.txt", "data": b"the timeline entry"},
            {"path": "/facets/mood/calm/entry.txt", "data": b"the facet"}]


def test_A_BURST_IS_ONE_BULK_WRITE_AND_NO_AUTHORIZE_WRITE(tmp_path):
    """THE ACCEPTANCE. Three leaves staged as one burst: zero `/authorize-write`, ONE bulk request, and
    that request carries every sealed leaf — each durable at origin when `record_many` returns."""
    kl, gw, origin_s, _chain = _gateway_shallow(tmp_path)
    before_auth, before_bulk = len(gw.authorize_writes), len(gw.bulk_requests)
    w, _store, _clock = _window(kl)
    ack = w.record_many(_journal_burst())
    assert gw.authorize_writes[before_auth:] == [], "staging paid a per-object /authorize-write"
    sent = gw.bulk_requests[before_bulk:]
    assert len(sent) == 1, f"staging made {len(sent)} bulk requests, not one"
    assert len(sent[0]) == 3 and len(set(sent[0])) == 3, "the one request did not carry all three leaves"
    origin = origin_s.book_store("BK").backend
    assert all(origin.exists(k) for k in sent[0]), "a staged leaf was not durable at origin on return"
    assert len(ack["keys"]) == 3


def test_A_SINGLE_STAGE_IS_ONE_BULK_WRITE_TOO(tmp_path):
    """`KilaiLocal.stage` (the immediate lane) and `record_add` (the window lane): one object, one bulk
    request, no `/authorize-write` — and the pushed leaf reads back through the anchored tree."""
    kl, gw, origin_s, _chain = _gateway_shallow(tmp_path)
    n_auth, n_bulk = len(gw.authorize_writes), len(gw.bulk_requests)
    kuri = kl.stage("/docs/b.txt", b"bravo", recorded_at=T1)
    assert gw.authorize_writes[n_auth:] == [] and gw.bulk_requests[n_bulk:] == [[kuri]]
    assert origin_s.book_store("BK").backend.exists(kuri)

    w, _store, _clock = _window(kl)
    n_auth, n_bulk = len(gw.authorize_writes), len(gw.bulk_requests)
    w.record_add("/docs/c.txt", b"charlie")
    assert gw.authorize_writes[n_auth:] == [] and len(gw.bulk_requests[n_bulk:]) == 1


def test_A_BLOB_PUT_BY_ADDRESS_GOES_ON_THE_GRANT(tmp_path):
    kl, gw, origin_s, _chain = _gateway_shallow(tmp_path)
    n_auth, n_bulk = len(gw.authorize_writes), len(gw.bulk_requests)
    kuri = kl.put_blob(b"picture bytes")
    assert gw.authorize_writes[n_auth:] == [] and gw.bulk_requests[n_bulk:] == [[kuri]]
    assert origin_s.book_store("BK").backend.exists(kuri)


def test_A_MEDIA_SERVER_WITHOUT_THE_ROUTE_GETS_EVERY_OBJECT_PER_OBJECT(tmp_path):
    """The fallback the flush has: no `put-levels`, no `put` → each object through `/authorize-write`,
    every one durable at origin before the burst is acked."""
    kl, gw, origin_s, _chain = _gateway_shallow(tmp_path, routes=False)
    n_auth = len(gw.authorize_writes)
    w, store, clock = _window(kl)
    w.record_many(_journal_burst())
    wrote = gw.authorize_writes[n_auth:]
    assert len(wrote) == 3 and len(set(wrote)) == 3, "the per-object fallback did not write every leaf"
    origin = origin_s.book_store("BK").backend
    assert all(origin.exists(k) for k in wrote)


def test_A_WRITE_THAT_CANNOT_LAND_RAISES_AND_NOTHING_IS_STAGED(tmp_path):
    """Every bulk frame refused and the per-object write failing too: the stage RAISES, and no window
    holds the burst — nothing claims a durability it does not have."""
    kl, gw, origin_s, _chain = _gateway_shallow(tmp_path, fail_frames=True, fail_put=True)
    n_bulk = len(gw.bulk_requests)
    w, store, clock = _window(kl)
    with pytest.raises(Exception):
        w.record_many(_journal_burst())
    assert gw.bulk_requests[n_bulk:], "the bulk route was not tried first"
    assert open_windows(store, now=clock() + 10 * WINDOW_SECONDS) == [], "a burst that never landed was recorded"
    origin = origin_s.book_store("BK").backend
    assert not any(origin.exists(k) for req in gw.bulk_requests[n_bulk:] for k in req)

    actions_before = list(kl._log.actions)                         # noqa: SLF001
    with pytest.raises(Exception):
        kl.stage("/docs/never.txt", b"never", recorded_at=T1)
    assert kl._log.actions == actions_before, "a stage whose write failed was logged as staged"  # noqa: SLF001


def test_A_STAGING_BLOCK_THAT_RAISES_WRITES_NOTHING(tmp_path):
    kl, gw, _origin_s, _chain = _gateway_shallow(tmp_path)
    n_auth, n_bulk = len(gw.authorize_writes), len(gw.bulk_requests)
    with pytest.raises(RuntimeError):
        with kl.staged_writes() as book:
            book.archiver.archive(b"half a burst", book.channel_id, key=KEY)
            raise RuntimeError("refused on the second leaf")
    assert gw.authorize_writes[n_auth:] == [] and gw.bulk_requests[n_bulk:] == []


def test_THE_STAGED_BURST_STILL_ANCHORS(tmp_path):
    """The commit that follows is unchanged: the three leaves land under one root and read back."""
    kl, gw, _origin_s, chain = _gateway_shallow(tmp_path)
    w, _store, clock = _window(kl)
    w.record_many(_journal_burst())
    clock.t += 2 * WINDOW_SECONDS
    done = w.commit_due()
    assert [d["done"] for d in done] == [True] and done[0]["actions"] == 3
    for item in _journal_burst():
        assert kl.read_shallow(item["path"]) == item["data"]


def _media_record(kl, blob):
    import json

    from content.leaf import build_document_leaf
    return json.dumps(build_document_leaf(kl.origin.book_uuid, blob, mime_type="image/png",
                                          label="A picture", description="one record, one blob")).encode()


def _fail_writes(gw):
    gw.fail_frames = gw.fail_put = True        # every bulk frame refused AND the per-object PUT failing


@pytest.mark.parametrize("lane", ["record_add", "record_media"])
def test_A_WINDOW_WRITE_THAT_CANNOT_LAND_RECORDS_NOTHING(tmp_path, lane):
    """The two single-leaf window lanes, as `record_many` above: the flush fails → the call RAISES and no
    window holds the action. Recording before the flush (inside the `with`, or between enter and exit)
    would leave a window claiming a leaf origin never received. For the media lane the blob is put first,
    successfully — the upload's real order — and only the record's write fails."""
    kl, gw, _origin_s, _chain = _gateway_shallow(tmp_path)
    w, store, clock = _window(kl)
    if lane == "record_add":
        _fail_writes(gw)
        with pytest.raises(Exception):
            w.record_add("/docs/never.txt", b"never")
    else:
        blob = kl.put_blob(b"\x89PNG\r\n\x1a\n" + b"pixels" * 50)
        body = _media_record(kl, blob)
        _fail_writes(gw)
        with pytest.raises(Exception):
            w.record_media("/pictures/never.yobj", body, derivative_kuris=[blob])
    assert open_windows(store, now=clock() + 10 * WINDOW_SECONDS) == [], f"{lane} recorded a leaf that never landed"


def test_A_STAGE_RECORD_THAT_CANNOT_LAND_LOGS_NOTHING(tmp_path):
    kl, gw, _origin_s, _chain = _gateway_shallow(tmp_path)
    blob = kl.put_blob(b"\x89PNG\r\n\x1a\n" + b"pixels" * 50)
    body = _media_record(kl, blob)
    actions_before = list(kl._log.actions)                         # noqa: SLF001
    _fail_writes(gw)
    with pytest.raises(Exception):
        kl.stage_record("/pictures/never.yobj", body, recorded_at=T1, derivative_kuris=[blob])
    assert kl._log.actions == actions_before, "a stage_record whose write failed was logged as staged"  # noqa: SLF001


@pytest.mark.parametrize("lane", ["stage", "stage_record"])
def test_A_FAILED_RESTAGE_KEEPS_THE_FIRST_PENDING_ADD(tmp_path, lane):
    """Re-staging a path replaces its pending add — but only once the NEW seal is durable. A restage whose
    write fails must leave the first add in the log: dropping it before the seal (the pre-SL6b order)
    loses a write that DID land."""
    kl, gw, _origin_s, _chain = _gateway_shallow(tmp_path)
    if lane == "stage":
        path = "/docs/x.txt"
        first = kl.stage(path, b"first", recorded_at=T1)
        again = lambda: kl.stage(path, b"second", recorded_at=T1)          # noqa: E731
    else:
        path = "/pictures/x.yobj"
        blob = kl.put_blob(b"\x89PNG\r\n\x1a\n" + b"pixels" * 50)
        first = kl.stage_record(path, _media_record(kl, blob), recorded_at=T1, derivative_kuris=[blob])
        body2 = _media_record(kl, kl.put_blob(b"\x89PNG\r\n\x1a\n" + b"other" * 50))
        again = lambda: kl.stage_record(path, body2, recorded_at=T1, derivative_kuris=[blob])  # noqa: E731
    before = list(kl._log.actions)                                 # noqa: SLF001
    assert [a.path for a in before].count(path) == 1
    _fail_writes(gw)
    with pytest.raises(Exception):
        again()
    assert kl._log.actions == before, "a failed restage dropped the pending add that had landed"  # noqa: SLF001
    assert first


def test_A_STAGED_WRITES_BOOK_REFUSES_A_WRITE_AFTER_ITS_BLOCK(tmp_path):
    """The window lanes still hold `book` after the `with` (for `record_action`'s `book_uuid`). A seal
    through it then must RAISE — never buffer into a DeferredWrites nobody will flush again, handing back
    a kuri as if it were stored."""
    from content.store import ContentError
    kl, gw, origin_s, _chain = _gateway_shallow(tmp_path)
    with kl.staged_writes() as book:
        inside = book.archiver.archive(b"inside the block", book.channel_id, key=KEY)
    assert origin_s.book_store("BK").backend.exists(inside), "the block's write was not flushed on exit"
    n_auth, n_bulk = len(gw.authorize_writes), len(gw.bulk_requests)
    with pytest.raises(ContentError, match="already flushed"):
        book.archiver.archive(b"after the block", book.channel_id, key=KEY)
    assert gw.authorize_writes[n_auth:] == [] and gw.bulk_requests[n_bulk:] == []


# ---- SL7b: a burst pays its round trips ONCE, not per leaf -------------------------------------------

import threading  # noqa: E402

from content.app_session import InMemorySessionStore  # noqa: E402


class _CountingSessionStore(InMemorySessionStore):
    """The window's shared store, counting each call — and, for the calls a burst must make CONCURRENTLY,
    holding each caller at a barrier: if they arrive one after another the barrier times out and the
    call raises, so "serial" is a failure, not a slower pass."""

    def __init__(self, *, put_barrier=None, exists_barrier=None):
        super().__init__()
        self.calls: list = []
        self.put_barrier, self.exists_barrier = put_barrier, exists_barrier

    def put_new(self, key, data):
        self.calls.append(("put_new", key))
        if self.put_barrier is not None and key.endswith(".action"):
            self.put_barrier.wait()
        return super().put_new(key, data)

    def get(self, key):
        self.calls.append(("get", key))
        return super().get(key)

    def exists(self, key):
        self.calls.append(("exists", key))
        if self.exists_barrier is not None:
            self.exists_barrier.wait()
        return super().exists(key)

    def list_keys(self, prefix):
        self.calls.append(("list_keys", prefix))
        return super().list_keys(prefix)


class _CountingTasks(InMemoryTaskClient):
    def __init__(self):
        super().__init__()
        self.creates = 0

    def create_named(self, name, **kw):
        self.creates += 1
        return super().create_named(name, **kw)


def _record_burst(kl, n=3):
    """A journal-shaped burst of RECORDS (`.yobj`), so the gate validates each one against its type —
    which is where a per-leaf resolver paid one chain root read per leaf."""
    items = []
    for i in range(n):
        blob = kl.put_blob(b"\x89PNG\r\n\x1a\n" + bytes([i]) * 64)
        items.append({"path": f"/journal/2026/09/28/r{i}.yobj", "data": _media_record(kl, blob),
                      "derivative_kuris": [blob]})
    return items


def _count_roots(origin_s):
    mb = origin_s.mnembook
    real = mb.channel_custodian_metadata
    seen = []

    def counted(channel_id):
        seen.append(channel_id)
        return real(channel_id)
    mb.channel_custodian_metadata = counted
    return seen


def test_A_RECORD_BURST_READS_THE_ROOT_ONCE_AND_A_PINNED_ONE_NOT_AT_ALL(tmp_path):
    """Measured on OAR's journal Store: three chain root reads inside `record_many`, one per leaf's type
    resolver. ONE resolver for the burst reads it once; a caller that already read the root (`root=`)
    makes the gate read none. Exact both ways: zero on the default would be a gate that stopped reading
    the book's own types."""
    kl, _gw, origin_s, _chain = _gateway_shallow(tmp_path)
    items = _record_burst(kl)
    w, _store, _clock = _window(kl)
    roots = _count_roots(origin_s)
    w.record_many(items)
    assert len(roots) == 1, f"a 3-record burst read the chain root {len(roots)} times"

    pinned = kl.root_kuri
    roots.clear()
    w.record_many(_record_burst(kl))
    assert len(roots) == 1
    roots.clear()
    w.record_many([dict(i, path=i["path"].replace("/r", "/p")) for i in _record_burst(kl)], root=pinned)
    assert roots == [], f"a burst pinned to the caller's root still read the chain {len(roots)} times"


def test_A_PINNED_BURST_STILL_VALIDATES(tmp_path):
    """The pin changes where the book's types are read from, never whether the record is checked."""
    from content.schema import YObjValidationError

    kl, _gw, _origin_s, _chain = _gateway_shallow(tmp_path)
    w, store, clock = _window(kl)
    with pytest.raises(YObjValidationError):
        w.record_many([{"path": "/docs/bad.yobj", "data": b'{"ytype": "/ytypes/document/"}'}],
                      root=kl.root_kuri)
    assert open_windows(store, now=clock() + 10 * WINDOW_SECONDS) == []


def test_A_BURST_LISTS_ITS_WINDOW_ONCE_WRITES_ITS_ACTIONS_TOGETHER_AND_ARMS_ITS_TASK_ONCE(tmp_path):
    """The record half of a three-leaf burst on the shared store: ONE window listing (not one per leaf's
    base check), the first two action PUTs issued TOGETHER (a barrier of two: serial PUTs time out) and the
    LAST after them, ONE `create_named` for the window's one task name (not three, two of which could only
    answer "exists"), and the two window markers asked together. Exact counts, both directions."""
    kl, _gw, _origin_s, _chain = _gateway_shallow(tmp_path)
    head = threading.Barrier(2, timeout=5)
    last_key = {}

    class Store(_CountingSessionStore):
        def put_new(self, key, data):
            import json as _json
            if key.endswith(".action") and _json.loads(data)["action"]["path"].endswith("entry.txt") \
                    and "/facets/" in _json.loads(data)["action"]["path"]:
                last_key["k"] = key               # the burst's LAST item: must not wait for the others
                self.calls.append(("put_new", key))
                return InMemorySessionStore.put_new(self, key, data)
            return super().put_new(key, data)

    store = Store(put_barrier=head, exists_barrier=threading.Barrier(2, timeout=5))
    tasks = _CountingTasks()
    w = KilaiWindow(kl, store=store, signer="op", now=_Clock(), tasks=tasks)
    ack = w.record_many(_journal_burst())
    kinds = [c[0] for c in store.calls]
    assert kinds.count("list_keys") == 1, f"the window was listed {kinds.count('list_keys')} times"
    assert kinds.count("get") == 0, "an empty window's listing needs no reads"
    assert [c for c in store.calls if c[0] == "put_new"] and kinds.count("put_new") == 3
    assert tasks.creates == 1, f"{tasks.creates} task creates for one window's one task name"
    assert kinds.count("exists") == 2
    assert kinds.index("list_keys") < kinds.index("put_new") < kinds.index("exists"), kinds
    puts = [c[1] for c in store.calls if c[0] == "put_new"]
    assert puts[-1] == last_key["k"], "the burst's last action was written before the others were durable"
    assert len(ack["keys"]) == 3 and ack["trigger_armed"] is True
    assert len(open_windows(store, now=_Clock()() + 10 * WINDOW_SECONDS)) == 1


def test_ON_PHASE_NAMES_THE_STAGES_AND_EVERY_LEAF_IS_DURABLE_BEFORE_ANY_ACTION_IS_RECORDED(tmp_path):
    """`on_phase` is told `validate`, `flush`, `record`, in that order — and at `flush` every sealed leaf is
    at ORIGIN while the window holds nothing yet (push-before-record, SL6b's invariant, unchanged)."""
    kl, gw, origin_s, _chain = _gateway_shallow(tmp_path)
    w, store, clock = _window(kl)
    n_bulk = len(gw.bulk_requests)
    seen = []

    def on_phase(name):
        seen.append(name)
        if name == "flush":
            sent = [k for req in gw.bulk_requests[n_bulk:] for k in req]
            assert len(sent) == 3 and all(origin_s.book_store("BK").backend.exists(k) for k in sent)
            assert open_windows(store, now=clock() + 10 * WINDOW_SECONDS) == [], "recorded before the flush"
    w.record_many(_journal_burst(), on_phase=on_phase)
    assert seen == ["validate", "flush", "record"], seen
    assert len(open_windows(store, now=clock() + 10 * WINDOW_SECONDS)) == 1


def test_A_BURST_WHOSE_ACTION_PUT_FAILS_ARMS_NO_TASK(tmp_path):
    """The ACK rule for a burst: an action that does not become durable raises before the task is armed,
    and the caller is not acked."""
    kl, _gw, _origin_s, _chain = _gateway_shallow(tmp_path)

    class Failing(_CountingSessionStore):
        def put_new(self, key, data):
            if key.endswith(".action"):
                raise OSError("the store refused the write")
            return super().put_new(key, data)

    tasks = _CountingTasks()
    w = KilaiWindow(kl, store=Failing(), signer="op", now=_Clock(), tasks=tasks)
    with pytest.raises(Exception):
        w.record_many(_journal_burst())
    assert tasks.creates == 0, "a burst whose action write failed still armed its commit task"


def test_A_BURST_WHOSE_EARLIER_PUT_FAILS_NEVER_WRITES_ITS_LAST_ACTION(tmp_path):
    """**THE ORDERING GUARANTEE THE SERIAL LOOP GAVE (#769 gate).** A window's actions are not all-or-
    nothing — the committer anchors whatever it lists — so a burst that fails part-way leaves what it wrote.
    Callers put the leaf that ANNOUNCES the burst last (OAR's timeline entry); with every PUT in flight at
    once, one failure left the announcement durable and a retry filed a second. The last PUT must never be
    issued when an earlier one failed, and no task is armed."""
    kl, _gw, _origin_s, _chain = _gateway_shallow(tmp_path)
    burst = _journal_burst()
    last_path = burst[-1]["path"]
    issued = []

    class Store(_CountingSessionStore):
        def put_new(self, key, data):
            import json as _json
            if key.endswith(".action"):
                path = _json.loads(data)["action"]["path"]
                issued.append(path)
                if path == burst[0]["path"]:
                    raise OSError("transient 503 on the action PUT")
            return super().put_new(key, data)

    tasks = _CountingTasks()
    store = Store()
    w = KilaiWindow(kl, store=store, signer="op", now=_Clock(), tasks=tasks)
    with pytest.raises(OSError):
        w.record_many(burst)
    assert last_path not in issued, f"the last action was written although an earlier one failed: {issued}"
    assert tasks.creates == 0
    held = [k for k in store.list_keys("") if k.endswith(".action")]
    import json as _json
    assert last_path not in [_json.loads(store.get(k))["action"]["path"] for k in held]


_STRICT_NOTE = {"$version": "1.2.0", "$role": "type-definition", "name": "sl7note", "label": "Note",
                "kind": "concrete", "inherits_from": ["/ytypes/base/"],
                "schema": {"type": "object", "properties": {"body": {"type": "string"}}, "required": ["body"]}}


def _note(**extra):
    base = {"ytype": "/ytypes/sl7note/", "ytype_label": "sl7note", "name": "n", "label": "n",
            "description": "d", "uuid": "00000000-0000-4000-8000-000000000001", "graph": []}
    base.update(extra)
    return json.dumps(base).encode()


def test_A_PINNED_ROOT_READS_THE_BOOKS_OWN_TYPES_NOT_THE_CALLERS(tmp_path):
    """**`root=` PINS WHERE THE BOOK'S TYPES ARE READ; IT MUST NOT READ AS "NO TYPES".** The book's copy of
    `sl7note` requires `body`; the caller's `load` offers a lenient one. A record without `body` is refused
    against the book's copy with the root pinned exactly as without the pin — a pin read as unborn would
    fall through to the caller's doc and seal a record the book's type refuses, forever."""
    from content.schema import YObjValidationError

    kl, _gw, origin_s, _chain = _gateway_shallow(tmp_path)
    origin_s.commit("BK", "/.ytypes/sl7note.ytype", json.dumps(_STRICT_NOTE).encode(), CID, key=KEY,
                    signer="op", committed_at=T1)
    lenient = dict(_STRICT_NOTE, schema={"type": "object", "properties": {"body": {"type": "string"}}})
    load = lambda name: lenient if "sl7note" in name else (_ for _ in ()).throw(FileNotFoundError(name))  # noqa: E731
    root = kl.root_kuri
    assert root
    w, store, clock = _window(kl)
    for pin in ({}, {"root": root}):
        with pytest.raises(YObjValidationError):
            w.record_many([{"path": "/notes/n1.yobj", "data": _note()}], load=load, **pin)
    assert open_windows(store, now=clock() + 10 * WINDOW_SECONDS) == []
    w.record_many([{"path": "/notes/n1.yobj", "data": _note(body="ok")}], load=load, root=root)


def test_A_WINDOW_CLOSED_ONLY_BY_COMMITTED_IS_CLOSED(tmp_path):
    """`session_commit._mark` can leave `.committed` with no `.committing` (the marker is what a finished
    committer writes). A burst recorded into such a window must move to the next one, never ack into it."""
    from content.app_session import committed_key, window_id

    kl, _gw, _origin_s, _chain = _gateway_shallow(tmp_path)
    clock = _Clock()
    store = InMemorySessionStore()
    w = KilaiWindow(kl, store=store, signer="op", now=clock, tasks=InMemoryTaskClient())
    here = window_id(clock())
    store.put_new(committed_key(here), b"done")
    ack = w.record_many(_journal_burst())
    assert ack["window"] > here, f"acked into window {ack['window']}, which `.committed` had closed"
