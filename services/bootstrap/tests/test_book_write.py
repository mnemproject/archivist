"""content.book_write — the unified write façade (write-audit Build 2, PR 2a).

Proves the ONE write API drives BOTH reconciliation modes over the SAME shared engine
(`Stack.anchor_actions[_delta]` → `commit_root` → `build_commit`):

  · IMMEDIATE — an `ImmediateWriter` over a shallow `KilaiLocal` stages + pushes NOW (fast_forward),
    landing the leaf in origin.
  · BATCHED  — a `BatchedWriter` over the `content.app_session` window rail records the action durably +
    schedules the window's commit task; driving `bootstrap.session_commit.commit_window` anchors the batch
    and the leaf reads back.

Two stacks over one faithful `MetariumFake` (real lock + CAS + arikuri set); a shallow local store is a
`CachingProxyBackend` over origin — a real clone boundary — exactly as `test_kilai_local` wires it.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.session_commit import commit_window  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.app_session import (InMemorySessionStore, InMemoryTaskClient, action_key,  # noqa: E402
                                  collect_actions, commit_task_name, window_id)
from content.book_write import (BatchedWriter, ImmediateWriter, WriteMode, for_mode)  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402

T1, T2 = "2026-07-27T10:00:00Z", "2026-07-27T11:00:00Z"
KEY = generate_key()
CID = 1


def _stack(chain, tmp_path, name):
    cfg = default_config("local", storage_dir=str(tmp_path / name),
                         index_db_path=str(tmp_path / f"{name}-i.db"), inventory_channel_id=CID)
    return build_stack(cfg, chain_client=chain, content_key=KEY)


def _data_origin(tmp_path):
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    s = _stack(chain, tmp_path, "origin")
    s.commit("BK", "/docs/a.txt", b"alpha", CID, key=KEY, signer="op", committed_at=T1)
    return s, chain


def _shallow_local(chain, tmp_path, origin_stack):
    from content.store import CachingProxyBackend, LocalDirBackend
    cache_root = tmp_path / "shallow-cache"
    factory = lambda bu: CachingProxyBackend(  # noqa: E731
        LocalDirBackend(str(cache_root / bu)), origin_stack.book_store(bu).backend)
    cfg = default_config("local", storage_dir=str(tmp_path / "shallow-local"),
                         index_db_path=str(tmp_path / "shallow-i.db"), inventory_channel_id=CID)
    return build_stack(cfg, chain_client=chain, content_key=KEY, content_backend_factory=factory)


def _origin_read(origin_stack, chain, path):
    fresh = build_stack(default_config("local", storage_dir=str(origin_stack.config.storage_dir),
                                       inventory_channel_id=CID), chain_client=chain, content_key=KEY)
    book = fresh._book("BK", CID)
    book.load(chain.custodian_metadata[CID])
    return book.retrieve(path, key=KEY)


# ---- IMMEDIATE mode -------------------------------------------------------------------------------
def test_immediate_writer_stages_and_pushes_now(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    local_s = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    w = for_mode(WriteMode.IMMEDIATE, kilai=kl)
    assert isinstance(w, ImmediateWriter) and w.mode is WriteMode.IMMEDIATE

    w.stage_add("/docs/b.txt", b"beta", recorded_at=T2)
    res = w.commit(signer="op", committed_at=T2)

    assert res.kind == "fast_forward"
    assert _origin_read(origin_s, chain, "/docs/b.txt") == b"beta"
    assert _origin_read(origin_s, chain, "/docs/a.txt") == b"alpha"   # base intact


def test_immediate_writer_stage_delete_retires_a_leaf(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    origin_s.commit("BK", "/docs/c.txt", b"gamma", CID, key=KEY, signer="op", committed_at=T1)
    local_s = _shallow_local(chain, tmp_path, origin_s)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin_s,
                          local_stack=local_s, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer="op", shallow=True)
    w = ImmediateWriter(kl)
    w.stage_delete("/docs/c.txt", recorded_at=T2)
    assert w.commit(signer="op", committed_at=T2).kind == "fast_forward"
    from content.navigate import NotInTree
    import pytest
    with pytest.raises(NotInTree):
        _origin_read(origin_s, chain, "/docs/c.txt")
    assert _origin_read(origin_s, chain, "/docs/a.txt") == b"alpha"


# ---- BATCHED mode ---------------------------------------------------------------------------------
def test_batched_writer_records_durably_and_schedules_the_window(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    book = origin_s._book("BK", CID)
    store, tasks = InMemorySessionStore(), InMemoryTaskClient()
    w = for_mode(WriteMode.BATCHED, store_for=lambda bu: store, tasks=tasks,
                 commit_url="http://committer/commit")
    assert isinstance(w, BatchedWriter) and w.mode is WriteMode.BATCHED

    window = window_id(1_800_000_000.0)
    ack = w.stage_add(book, KEY, path="/likes/2026-07/27/l.yobj", data=b'{"k":1}',
                      ytype="/ytypes/base/", author="api:x", recorded_at=T2, window=window,
                      action_id="like-1")
    # THE ACK RULE: the action object is durable AND the window's named commit task exists.
    assert store.exists(action_key(window, "like-1"))
    assert ack["task"] == commit_task_name("BK", window) and ack["task_created"] is True
    log = collect_actions(store, window)
    assert [a.path for a in log.actions] == ["/likes/2026-07/27/l.yobj"]
    assert w.commit() is None   # batched commit is a no-op (the window committer anchors)


def test_batched_writer_window_committer_anchors_the_batch(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    book = origin_s._book("BK", CID)
    store, tasks = InMemorySessionStore(), InMemoryTaskClient()
    w = BatchedWriter(store_for=lambda bu: store, tasks=tasks, commit_url="http://committer/commit")
    window = window_id(1_800_000_000.0)
    w.stage_add(book, KEY, path="/likes/2026-07/27/one.yobj", data=b'{"n":1}', ytype="/ytypes/base/",
                author="api:x", recorded_at=T2, window=window, action_id="one")
    w.stage_add(book, KEY, path="/likes/2026-07/27/two.yobj", data=b'{"n":2}', ytype="/ytypes/base/",
                author="api:x", recorded_at=T2, window=window, action_id="two")

    res = commit_window(origin_s, "BK", CID, window, store=store, signer="op", committed_at=T2)
    assert res["done"] and res["actions"] == 2
    assert _origin_read(origin_s, chain, "/likes/2026-07/27/one.yobj") == b'{"n":1}'
    assert _origin_read(origin_s, chain, "/likes/2026-07/27/two.yobj") == b'{"n":2}'
    assert _origin_read(origin_s, chain, "/docs/a.txt") == b"alpha"   # base intact


def test_batched_writer_stage_delete_is_a_window_action(tmp_path):
    origin_s, chain = _data_origin(tmp_path)
    origin_s.commit("BK", "/likes/2026-07/27/gone.yobj", b"x", CID, key=KEY, signer="op", committed_at=T1)
    book = origin_s._book("BK", CID)
    store, tasks = InMemorySessionStore(), InMemoryTaskClient()
    w = BatchedWriter(store_for=lambda bu: store, tasks=tasks, commit_url="http://committer/commit")
    window = window_id(1_800_000_000.0)
    w.stage_delete(book, path="/likes/2026-07/27/gone.yobj", author="api:x", recorded_at=T2,
                   window=window, action_id="del-1")
    res = commit_window(origin_s, "BK", CID, window, store=store, signer="op", committed_at=T2)
    assert res["done"]
    from content.navigate import NotInTree
    import pytest
    with pytest.raises(NotInTree):
        _origin_read(origin_s, chain, "/likes/2026-07/27/gone.yobj")


def test_batched_stage_add_stores_the_record_bytes_the_record_bytes_core_would(tmp_path):
    """The load-bearing premise for PR 2b: BatchedWriter.stage_add stores the EXACT action record bytes
    the app-session `_record_bytes` core produces. Sealing is nondeterministic (random-nonce), so stub the
    archiver to a fixed kuri and rebuild the expected record the same way (seal → build add action →
    {author, action}); assert the durable object is byte-identical."""
    import json
    from content.action_log import ActionLog, action_row

    origin_s, _chain = _data_origin(tmp_path)
    book = origin_s._book("BK", CID)
    fixed = "blake3://" + "aa" * 32
    book.archiver.archive = lambda data, channel_id, key=None: fixed   # deterministic seal for the compare
    store, tasks = InMemorySessionStore(), InMemoryTaskClient()
    w = BatchedWriter(store_for=lambda bu: store, tasks=tasks, commit_url="http://committer/commit")
    window = window_id(1_800_000_000.0)

    data, path, ytype, author, aid = b'{"k":1}', "/likes/2026-07/27/l.yobj", "/ytypes/base/", "api:x", "a1"
    w.stage_add(book, KEY, path=path, data=data, ytype=ytype, author=author, recorded_at=T2,
                window=window, action_id=aid)

    # The expected record, computed exactly as MnembyteSessionWriter._record_bytes does — through
    # `action_row`, the one row writer since the entry facts (IX1a): a bare `asdict` would now add
    # `"graph": null, "ytypes": null`, which `action_row` omits for a fact-less add.
    action = ActionLog().record_add(path, leaf_kuri=fixed, ytype=ytype, size=len(data),
                                    content_kuri=fixed, recorded_at=T2, base_kuri="")
    expected = json.dumps({"author": author, "action": action_row(action)}, sort_keys=True).encode("utf-8")
    assert store.get(action_key(window, aid)) == expected
    # …and a fact-less row is the PRE-IX1a row, key for key: an older reader (`Action(**row)`) loads it.
    assert set(json.loads(store.get(action_key(window, aid)))["action"]) == {
        "kind", "path", "leaf_kuri", "ytype", "size", "content_kuri", "recorded_at", "base_kuri",
        "derivative_kuris", "folder_kuri"}


# ---- the factory ----------------------------------------------------------------------------------
def test_for_mode_selects_the_adapter():
    im = for_mode("immediate", kilai=object())
    ba = for_mode("batched", store_for=lambda _bu: None, tasks=None, commit_url="u")
    assert isinstance(im, ImmediateWriter) and im.mode is WriteMode.IMMEDIATE
    assert isinstance(ba, BatchedWriter) and ba.mode is WriteMode.BATCHED
