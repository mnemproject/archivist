"""W1/W2/W5 of the app session-write pattern (docs/app-session-write-pattern.md): derived window
identity, the ACK rule (recorded AND scheduled — never one without the other), create-only session
records, deterministic collect order, the overlay read, and the TTL/grace arithmetic."""
import json

import pytest

from content.action_log import ActionSession
from content.app_session import (InMemorySessionStore, InMemoryTaskClient, ObjectSessionStore,
                                 action_key, build_session_action, collect_actions,
                                 commit_task_name, overlay, record_and_schedule, session_name,
                                 ttl_covers_retry_horizon, window_close_at, window_id)
from content.archiver import Archiver
from content.cloud_store import InMemoryObjectStore, PreoccupiedName
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

KEY = generate_key()


class FakeMnembook:
    def add_arikuri(self, kuri, channel_id, *, signer):
        pass

    def list_arikuris(self, channel_id):
        return []


def _session(tmp_path):
    book = TreeBook(Archiver(ContentStore(LocalDirBackend(str(tmp_path / "store"))), FakeMnembook()),
                    channel_id=7, book_uuid="BK")
    return ActionSession(book, key=KEY), book


def test_window_identity_is_derived_and_boundaries_are_exact():
    assert window_id(0) == 0 and window_id(17.999) == 0        # inside the first window
    assert window_id(18) == 1                                   # the boundary opens the next
    assert window_id(36.5) == 2
    assert session_name(2) == "s2"
    assert window_close_at(0) == 18.0 and window_close_at(2) == 54.0
    assert window_id(1_751_000_000) == window_id(1_751_000_000)   # same instant ⇒ same id, always


def test_ack_rule_records_and_schedules(tmp_path):
    session, _ = _session(tmp_path)
    store, tasks = InMemorySessionStore(), InMemoryTaskClient()
    rec = build_session_action(session, author="alice", path="/checkins/alice/1.json",
                               data=b'{"at":"t1"}', recorded_at="t1")
    out = record_and_schedule(store, tasks, book_uuid="BK", window=42, action_id="a1", record=rec,
                              commit_url="https://app/commit-window")
    assert store.exists(action_key(42, "a1"))                    # durable
    assert commit_task_name("BK", 42) in tasks.tasks             # scheduled
    assert out["task_created"] is True
    assert tasks.tasks["commit-BK-s42"]["fire_at"] == window_close_at(42) + 2.0
    # a second request in the SAME window: record lands, the named task already exists (idempotent)
    rec2 = build_session_action(session, author="bob", path="/checkins/bob/1.json",
                                data=b'{"at":"t2"}', recorded_at="t2")
    out2 = record_and_schedule(store, tasks, book_uuid="BK", window=42, action_id="a2", record=rec2,
                               commit_url="https://app/commit-window")
    assert out2["task_created"] is False and len(tasks.tasks) == 1


def test_task_create_failure_raises_and_nothing_acks(tmp_path):
    """§5 step 6: an ACK GUARANTEES a scheduled commit — a task-create failure must error the
    request (the recorded action becomes un-acked litter the janitor/TTL absorbs)."""
    session, _ = _session(tmp_path)
    store = InMemorySessionStore()

    class DeadTasks:
        def create_named(self, name, *, fire_at, url, payload):
            raise ConnectionError("queue unreachable")

    rec = build_session_action(session, author="alice", path="/x.json", data=b"{}", recorded_at="t1")
    with pytest.raises(ConnectionError):
        record_and_schedule(store, DeadTasks(), book_uuid="BK", window=1, action_id="a1",
                            record=rec, commit_url="u")


def test_validate_before_ack_rejects_on_the_request_path(tmp_path):
    session, _ = _session(tmp_path)
    with pytest.raises(ValueError, match="author"):
        build_session_action(session, author="", path="/x.json", data=b"{}", recorded_at="t1")
    with pytest.raises(ValueError, match="nothing to delete"):
        build_session_action(session, author="alice", path="/absent.json", data=b"",
                             recorded_at="t1", delete=True)


def test_session_records_are_create_only(tmp_path):
    store = InMemorySessionStore()
    store.put_new(action_key(1, "a1"), b"{}")
    store.put_new(action_key(1, "a1"), b"{}")                    # identical re-put: idempotent
    with pytest.raises(PreoccupiedName):
        store.put_new(action_key(1, "a1"), b'{"other": 1}')      # different bytes: detected


def test_collect_orders_by_pinned_record_time(tmp_path):
    session, _ = _session(tmp_path)
    store, tasks = InMemorySessionStore(), InMemoryTaskClient()
    for aid, author, t in (("z9", "carol", "t1"), ("a1", "bob", "t3"), ("m5", "alice", "t2")):
        rec = build_session_action(session, author=author, path=f"/checkins/{author}.json",
                                   data=json.dumps({"t": t}).encode(), recorded_at=t)
        record_and_schedule(store, tasks, book_uuid="BK", window=7, action_id=aid, record=rec,
                            commit_url="u")
    log = collect_actions(store, 7)
    assert [a.recorded_at for a in log.actions] == ["t1", "t2", "t3"]   # pinned time, not key order


def test_object_session_store_over_the_preconditioned_client():
    client = InMemoryObjectStore()
    store = ObjectSessionStore(client, prefix="loops/BK/")
    store.put_new("sessions/s1/a.action", b"{}")
    assert client.object_exists("loops/BK/sessions/s1/a.action")   # book-prefixed, not addressed
    assert store.list_keys("sessions/s1/") == ["sessions/s1/a.action"]
    with pytest.raises(PreoccupiedName):
        store.put_new("sessions/s1/a.action", b"other")


def test_overlay_serves_read_your_write(tmp_path):
    """§8: anchored truth + the open window's pending actions — batching invisible to the user."""
    session, _ = _session(tmp_path)
    a1 = session.add("/checkins/alice/2.json", b'{"n":2}', recorded_at="t5")
    anchored = {"/checkins/alice/1.json": "blake3://" + "11" * 32}
    view = overlay(anchored, session.log.actions)
    assert view["/checkins/alice/1.json"] == anchored["/checkins/alice/1.json"]   # anchored survives
    assert view["/checkins/alice/2.json"] == a1.leaf_kuri                          # pending visible
    session.delete("/checkins/alice/2.json", recorded_at="t6")                     # net intent wins
    assert "/checkins/alice/2.json" not in overlay(anchored, session.log.actions)


def test_ttl_grace_arithmetic():
    assert ttl_covers_retry_horizon(2, 48)          # 2 days ≥ a 48h retry horizon: OK
    assert not ttl_covers_retry_horizon(1, 48.5)    # too tight — ACKed actions could be reaped


def test_A_STORED_ACTION_WITH_DERIVATIVES_COMES_BACK_AS_THE_ACTION_IT_WAS():
    """`Action` is frozen and hashes by value; JSON has no tuple. `from_json` coerced `derivative_kuris`
    back to a tuple and `collect_actions` did not, so the SAME stored action was a tuple on one read
    path and a list on the other — unhashable, and unequal to the action it was serialised from.
    Latent until a source-bearing record went through the session store."""
    import json as _json
    from dataclasses import asdict

    from content.action_log import ActionLog

    log = ActionLog()
    original = log.record_add("/pictures/p.yobj", leaf_kuri="blake3://" + "aa" * 32, ytype="/ytypes/image/",
                              size=10, content_kuri="blake3://" + "aa" * 32, recorded_at="t1",
                              derivative_kuris=["blake3://" + "bb" * 32, "blake3://" + "cc" * 32])
    store = InMemorySessionStore()
    store.put_new(action_key(9, "d1"),
                  _json.dumps({"author": "alice", "action": asdict(original)}, sort_keys=True).encode())

    back = collect_actions(store, 9).actions[0]
    assert isinstance(back.derivative_kuris, tuple), type(back.derivative_kuris)
    assert back == original, "the stored action is not the action it was serialised from"
    assert hash(back) == hash(original), "a frozen dataclass holding a list is unhashable"
    assert log.__class__.from_json(log.to_json()).actions[0] == back, "the two readers disagree"


def test_A_SESSION_CLAIM_THAT_CANNOT_BE_COMPARED_IS_REFUSED_NOT_TREATED_AS_A_RE_PUSH(monkeypatch):
    """**THE CREATE-ONLY GUARANTEE MUST NOT SWITCH ITSELF OFF WHEN A METADATA HEAD FAILS.**

    `put_object`'s occupied-name handler was written for CONTENT-ADDRESSED keys, where the name
    guarantees the bytes — so when it cannot compare it falls through and treats the collision as a
    benign re-push. `stat_object` returns `None` for ANY metadata failure (a 503, a timeout, a 403
    on one HEAD, not just a genuine absence), and `crc32c_b64` returns `None` where `google-crc32c`
    is not installed.

    A session key is not content-addressed. `.claim-…` is precisely a name whose occupancy is the
    whole signal, so falling through there means a rival's claim SUCCEEDS on a transient metadata
    error — archivist #710 back, with nothing raised and nothing logged. The size fallback does not
    save it either: two claim tokens are the same length by construction, so the size compare passes
    for two DIFFERENT claimants.

    Driven against the REAL client — the in-memory double can always compare, so it can never
    exhibit this and a test written over it would prove the opposite of what it claims."""
    import sys
    import types

    class PreconditionFailed(Exception):
        pass

    gexc = types.ModuleType("google.api_core.exceptions")
    gexc.PreconditionFailed = PreconditionFailed
    gexc.NotFound = type("NotFound", (Exception,), {})
    api_core = types.ModuleType("google.api_core")
    api_core.exceptions = gexc
    google = types.ModuleType("google")
    google.api_core = api_core
    for name, mod in (("google", google), ("google.api_core", api_core),
                      ("google.api_core.exceptions", gexc)):
        monkeypatch.setitem(sys.modules, name, mod)

    from content.cloud_store import GcsObjectStoreClient, PreoccupiedName

    class OccupiedBlob:
        def upload_from_string(self, data, **kw):
            raise PreconditionFailed("412 the name is taken")

    class Bucket:
        def blob(self, key):
            return OccupiedBlob()

    client = object.__new__(GcsObjectStoreClient)           # no bucket, no creds, no network
    client._bucket = Bucket()
    client._timeout = 5
    # the metadata read fails — which `stat_object` reports as `None`, indistinguishable from absent
    monkeypatch.setattr(GcsObjectStoreClient, "stat_object", lambda self, key: None)

    # a CONTENT-ADDRESSED put still falls through: the kuri IS the evidence of identity
    client.put_object("public/blake3/ab/cd/ef", b"content-addressed bytes")

    with pytest.raises(PreoccupiedName) as caught:
        client.put_object("sessions/s7/.claim-deadbeef", b"a rival's token", strict=True)
    assert "IDENTITY COULD NOT BE ESTABLISHED" in str(caught.value)

    # and the same-length trap the size compare would have waved through
    monkeypatch.setattr(GcsObjectStoreClient, "stat_object",
                        lambda self, key: {"size": len(b"a rival's token"), "crc32c": None})
    with pytest.raises(PreoccupiedName):
        client.put_object("sessions/s7/.claim-deadbeef", b"a rival's token", strict=True)


def test_THE_SESSION_STORE_ASKS_FOR_A_STRICT_CREATE_AND_THE_DOUBLE_TAKES_THE_ARGUMENT():
    """`ObjectSessionStore.put_new` passes `strict=True`; a double that does not accept it is a
    `TypeError` in production and a green suite everywhere else — the recurring shape where the
    stand-in is simpler than the dependency in exactly the dimension under test."""
    import inspect

    from content.app_session import ObjectSessionStore
    from content.cloud_store import InMemoryObjectStore, ObjectStoreClient

    for impl in (InMemoryObjectStore, ObjectStoreClient):
        sig = inspect.signature(impl.put_object)
        assert "strict" in sig.parameters, f"{impl.__name__}.put_object takes no `strict`"
        assert sig.parameters["strict"].kind is inspect.Parameter.KEYWORD_ONLY

    seen = {}
    client = InMemoryObjectStore()
    real = client.put_object
    client.put_object = lambda key, data, **kw: (seen.update(kw), real(key, data, **kw))[1]
    ObjectSessionStore(client, prefix="lanes/bk/pat/").put_new("sessions/s1/.claim-aa", b"tok")
    assert seen == {"strict": True}, f"the session store did not ask for a strict create: {seen}"


def test_THE_CLAIM_TOKEN_DISCRIMINATES_ALONG_EVERY_INPUT_IT_TAKES():
    """**A TOKEN THAT IS TOO STABLE LOSES A WRITE, and only the other direction had a test.**

    The retry tests push toward *less stable* and catch it. Nothing pushed toward *less
    discriminating* — and dropping `base_kuri` or `author` from the digest left all 597 bootstrap
    tests green. That is the upper-bound-is-not-an-instrument shape: a guard only measures if it
    fails in EITHER direction.

    Each input is load-bearing because two writes that share a token pass each other's claim, and
    the window then coalesces them to one with nothing rejected:

      · `data`       — different content, one author's edit silently discarded.
      · `base_kuri`  — same bytes from different bases (one writer read a stale value); whichever
                       survives decides whether replay rejects, so one author may be told nothing.
      · `author`     — two people, and the claim exists precisely to arbitrate between them.
      · `ytype`      — NOT in the cleartext for a non-`.yobj` leaf. Same bytes, different declared
                       type: coalescing discards one, and the type is what the read surfaces, the
                       index projection and `validate_yobj` key off.
      · the derivative kuris and byte count — a media record's held blobs.

    And the pair that must NOT discriminate: a retry recomputes the token exactly, and the ordering
    of `derivative_kuris` must not change it (the caller's list order is not meaningful)."""
    from content.app_session import claim_token

    base = dict(author="pat", data=b"the bytes", base_kuri="blake3://aa", ytype="/ytypes/document/",
                derivative_kuris=["blake3://c1", "blake3://c2"], derivative_bytes=7)
    tok = claim_token(**base)

    assert claim_token(**base) == tok, "the token is not stable — a retry would refuse itself"
    assert claim_token(**{**base, "derivative_kuris": ["blake3://c2", "blake3://c1"]}) == tok, (
        "the token changed with the caller's list ORDER, which is not meaningful — a retry that "
        "assembled the same blobs in another order would be refused as a rival")

    for field, other in (("author", "sam"), ("data", b"other bytes"),
                         ("base_kuri", "blake3://bb"), ("ytype", "/ytypes/list/"),
                         ("derivative_kuris", ["blake3://c1"]), ("derivative_bytes", 8)):
        assert claim_token(**{**base, field: other}) != tok, (
            f"two writes differing only in {field!r} share a claim token — they would pass each "
            f"other's claim, the window would coalesce them, and one author would be told nothing")


def test_THE_CLOUD_TASKS_CLIENT_KEEPS_THE_NAMED_GET_OR_CREATE_CONTRACT(monkeypatch):
    """**THE CONTRACT IS THE WHOLE POINT OF THE SEAM, so it is asserted against a client that
    answers the way the real API does rather than against a convenient stand-in.**

    `TaskClient.create_named` is idempotent BY NAME: True created, False already existed, and any
    raise means the trigger is NOT guaranteed — at which point the caller must not ack. Cloud Tasks
    spells "already existed" as `google.api_core.exceptions.AlreadyExists`, and nothing else it
    raises may be swallowed into a `False`: a missing queue, a permission failure or a deadline
    answered as "somebody already armed it" would ack a write whose committer was never queued.

    The task's fields are asserted too, because they are the difference between a trigger and a
    mystery: the name carries (book, window) so the queue enforces one committer, the schedule time
    is the window close, and the secret rides a CUSTOM header — Cloud Run consumes and strips an
    OIDC bearer whose audience is the service, so an endpoint on a service with public write routes
    can never see one."""
    import sys
    import types

    import pytest

    class AlreadyExists(Exception):
        pass

    class PermissionDenied(Exception):
        pass

    gexc = types.ModuleType("google.api_core.exceptions")
    gexc.AlreadyExists, gexc.PermissionDenied = AlreadyExists, PermissionDenied
    api_core = types.ModuleType("google.api_core")
    api_core.exceptions = gexc

    class _Ts:
        def __init__(self):
            self.seconds = None

        def FromSeconds(self, s):  # noqa: N802 — the protobuf spelling
            self.seconds = s

    pb = types.ModuleType("google.protobuf.timestamp_pb2")
    pb.Timestamp = _Ts
    protobuf = types.ModuleType("google.protobuf")
    protobuf.timestamp_pb2 = pb
    tasks_v2 = types.ModuleType("google.cloud.tasks_v2")
    tasks_v2.HttpMethod = types.SimpleNamespace(POST="POST")
    cloud = types.ModuleType("google.cloud")
    cloud.tasks_v2 = tasks_v2
    google = types.ModuleType("google")
    google.api_core, google.cloud, google.protobuf = api_core, cloud, protobuf
    # **`monkeypatch.setitem`, NOT a direct assign plus `pop` in a `finally` — the house pattern
    # (`test_shared_public_namespace.py`) RESTORES the prior value instead of deleting the key.**
    # Harmless today, because the content venv installs no `google` at all. The day it does, a
    # popped-and-re-imported `google.api_core.exceptions` is a DIFFERENT module object, so a real
    # client's `AlreadyExists` would no longer be the class `except gexc.AlreadyExists` tests
    # against — and a duplicate create would RAISE instead of returning False, leaving a perfectly
    # good write un-acked. A test that quietly re-imports its dependency is a test that can change
    # what production code catches.
    for name, mod in (("google", google), ("google.api_core", api_core),
                      ("google.api_core.exceptions", gexc), ("google.cloud", cloud),
                      ("google.cloud.tasks_v2", tasks_v2), ("google.protobuf", protobuf),
                      ("google.protobuf.timestamp_pb2", pb)):
        monkeypatch.setitem(sys.modules, name, mod)
    from content.app_session import CloudTasksClient, TaskClient, commit_task_name

    class FakeTasks:
        def __init__(self):
            self.created, self.raise_with = [], None

        def queue_path(self, project, region, queue):
            return f"projects/{project}/locations/{region}/queues/{queue}"

        def create_task(self, *, parent, task):
            if self.raise_with:
                raise self.raise_with
            self.created.append((parent, task))

    api = FakeTasks()
    c = CloudTasksClient(project="p", region="asia-southeast1", queue="oar-commits-ch21",
                         secret="s3cret", client=api)
    assert isinstance(c, TaskClient), "the promoted client does not satisfy the seam's protocol"

    name = commit_task_name("BOOK-UUID", 4242)
    assert c.create_named(name, fire_at=1_700_000_018.0, url="https://x/commit-window",
                          payload=b'{"w": 4242}') is True
    (parent, task), = api.created
    assert parent == "projects/p/locations/asia-southeast1/queues/oar-commits-ch21"
    assert task["name"] == f"{parent}/tasks/{name}", "the task is not named per (book, window)"
    assert task["schedule_time"].seconds == 1_700_000_018
    assert task["http_request"]["url"] == "https://x/commit-window"
    assert task["http_request"]["body"] == b'{"w": 4242}'
    assert task["http_request"]["headers"]["X-Commit-Secret"] == "s3cret", (
        "the secret is not on a custom header — Cloud Run strips an OIDC bearer before the "
        "container sees it, so a bearer would arrive as no credential at all")

    api.raise_with = AlreadyExists("task exists")
    assert c.create_named(name, fire_at=1.0, url="u", payload=b"{}") is False, (
        "a duplicate create must be False, not a raise — every write in a window attempts it")

    api.raise_with = PermissionDenied("no cloudtasks.tasks.create")
    with pytest.raises(PermissionDenied):
        c.create_named(name, fire_at=1.0, url="u", payload=b"{}")

    # **THE METHOD, because a GET carries no body and the committer would not know what to
    # collect.** The task's payload is `{book, w}`; delivered as a GET there is no payload at
    # all, so the endpoint gets an empty body, answers 400, and the window is never anchored.
    assert task["http_request"]["http_method"] == "POST"

    # **AND THE ONE GENERALISATION THIS PROMOTION ADDS, which was the one thing unpinned.**
    # Swapping the header name for a literal survived every other assertion here. The failure
    # it hides is quiet and total: an app that asks for its own header silently gets
    # `X-Commit-Secret`, its committer finds no header it recognises, 403s every task, and the
    # queue wedges with windows durable, acked and never anchored — the exact failure this
    # class exists to prevent, with a green suite.
    api.created.clear()
    api.raise_with = None
    own = CloudTasksClient(project="p", region="r", queue="q", secret="s3cret",
                           secret_header="X-OAR-Commit-Secret", client=api)
    own.create_named("t", fire_at=1.0, url="u", payload=b"{}")
    (_parent, task2), = api.created
    headers = task2["http_request"]["headers"]
    assert headers.get("X-OAR-Commit-Secret") == "s3cret", (
        f"the requested header name was ignored — the secret rode {sorted(headers)} instead, "
        f"so the committer sees no credential and refuses every task")
    assert "X-Commit-Secret" not in headers



class _SlowCountingStore(InMemorySessionStore):
    """Records every read and how many overlap — so "concurrent" and "no reads" are measured."""

    def __init__(self, delay=0.05):
        super().__init__()
        import threading
        self.reads, self.lists, self.now, self.peak = 0, 0, 0, 0
        self._lock, self._delay = threading.Lock(), delay

    def get(self, key):
        import time
        with self._lock:
            self.reads += 1
            self.now += 1
            self.peak = max(self.peak, self.now)
        time.sleep(self._delay)
        with self._lock:
            self.now -= 1
        return super().get(key)

    def list_keys(self, prefix):
        self.lists += 1
        return super().list_keys(prefix)


def _recorded(store, tmp_path, n=6, window=7):
    session, _ = _session(tmp_path)
    tasks = InMemoryTaskClient()
    for i in range(n):
        t = f"t{n - i}"                             # recorded in REVERSE time, to test the ordering
        rec = build_session_action(session, author="alice", path=f"/r/{i}.json",
                                   data=json.dumps({"i": i}).encode(), recorded_at=t)
        record_and_schedule(store, tasks, book_uuid="BK", window=window, action_id=f"a{i}", record=rec,
                            commit_url="u")


def test_collect_reads_the_records_CONCURRENTLY_and_orders_by_pinned_time(tmp_path):
    """Each action record is its own object; read one after another they were ~20 round trips for one
    three-record Store. Concurrent — and the order still comes from the pinned time, not the reads."""
    store = _SlowCountingStore()
    _recorded(store, tmp_path)
    log = collect_actions(store, 7)
    assert [a.recorded_at for a in log.actions] == [f"t{i}" for i in range(1, 7)]
    assert store.peak > 1, f"peak {store.peak}: the records were read one at a time"


def test_window_has_actions_is_ONE_listing_and_reads_nothing(tmp_path):
    from content.app_session import window_has_actions
    store = _SlowCountingStore()
    _recorded(store, tmp_path, n=3)
    store.reads = store.lists = 0
    assert window_has_actions(store, 7) is True and window_has_actions(store, 8) is False
    assert store.reads == 0 and store.lists == 2


def test_open_windows_reads_the_committed_marker_from_its_OWN_listing():
    """`.committed` is under the prefix `open_windows` lists. An `exists()` per window was one GET per
    window the book ever committed — 23 of them, 5 s, on every OAR write that checks its record."""
    from content.app_session import InMemorySessionStore, committed_key, open_windows, session_name

    store = InMemorySessionStore()
    for w in (10, 11, 12, 13):
        store.put_new(f"sessions/{session_name(w)}/a.action", b"x")
    for w in (10, 12):
        store.put_new(committed_key(w), b"done")
    store.put_new(f"sessions/{session_name(14)}/.committed", b"done")    # marker with no actions
    asked = []
    store.exists = lambda key: asked.append(key) or (_ for _ in ()).throw(AssertionError(key))
    assert open_windows(store, now=100 * 10**9) == [11, 13]
    assert asked == [], f"open_windows asked the store about {len(asked)} marker(s) it had just listed"
