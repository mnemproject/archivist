"""The index's tasks come back to the service that queued them, never to App Engine's `default` one."""
from __future__ import annotations

import sys
import types

import pytest

from index.projection_cascade import CloudTasksEnqueuer


class Client:
    def __init__(self):
        self.tasks = []

    def queue_path(self, *a):
        return "/".join(a)

    def create_task(self, *, parent, task):
        self.tasks.append(task["app_engine_http_request"])


@pytest.fixture
def client(monkeypatch):
    mod = types.ModuleType("google.cloud.tasks_v2")
    mod.HttpMethod = types.SimpleNamespace(POST="POST")
    cloud = sys.modules.get("google.cloud") or types.ModuleType("google.cloud")
    monkeypatch.setitem(sys.modules, "google", sys.modules.get("google") or types.ModuleType("google"))
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.tasks_v2", mod)
    monkeypatch.setattr(cloud, "tasks_v2", mod, raising=False)
    return Client()


@pytest.mark.parametrize("service, routed", [("index", {"service": "index"}), ("default", {"service": "default"}), (None, None)])
def test_a_task_names_the_service_that_queued_it(client, monkeypatch, service, routed):
    monkeypatch.delenv("GAE_SERVICE", raising=False)
    if service:
        monkeypatch.setenv("GAE_SERVICE", service)
    CloudTasksEnqueuer(project="p", location="r", queue="q", client=client).enqueue("/_tasks/adopt", {"a": 1})
    [task] = client.tasks
    assert task.get("app_engine_routing") == routed and task["relative_uri"] == "/_tasks/adopt"


def test_a_reported_change_is_waiting_until_it_is_filed_and_late_is_said(monkeypatch):
    """Reports answered 200 while every task was lost, and every status said ok (2026-12-28)."""
    from index import projection_cascade as pc
    from index.repository import integrity_status
    from test_projection_cascade import EVENT_ROUTE, _apply_base, _event_body, _harness
    client, repo, enq, device, deleg = _harness()
    _apply_base(client, device, deleg)
    clock = [1000.0]
    monkeypatch.setattr(pc.time, "time", lambda: clock[0])

    def status():
        r = client.get("/projection/status")
        assert r.status_code == 200
        return r.json()
    assert status()["ok"] and status()["waiting"] == 0
    kept, real = [], enq.enqueue
    enq.enqueue = lambda route, payload: kept.append((route, payload))
    change = {"channel_id": 1, "book_uuid": "bk", "to_root": "r2"}
    assert client.post(EVENT_ROUTE, json=_event_body(device, deleg, [change])).status_code == 200
    assert status() == {"ok": True, "waiting": 1, "oldest_seconds": 0, "reason": "ok"}
    clock[0] += 700
    got = status()
    assert not got["ok"] and "1 book(s)" in got["reason"] and "11 minutes" in got["reason"]
    assert integrity_status(repo)["ok"]                          # late is not lost: no alarm about the bytes
    enq.enqueue = real
    real(*kept[0])
    assert status() == {"ok": True, "waiting": 0, "oldest_seconds": 0, "reason": "ok"} and repo.root_kuri("bk") == "r2"


def test_overlapping_tasks_leave_nothing_waiting_and_a_newer_change_still_waits(monkeypatch):
    from index import projection_cascade as pc
    from test_projection_cascade import EVENT_ROUTE, _apply_base, _event_body, _harness
    client, repo, enq, device, deleg = _harness()
    _apply_base(client, device, deleg)
    clock = [1000.0]
    monkeypatch.setattr(pc.time, "time", lambda: clock[0])
    kept, real = {}, enq.enqueue
    enq.enqueue = lambda route, payload: kept.__setitem__(payload["to_root"], (route, payload))

    def report(root):
        clock[0] += 1
        body = _event_body(device, deleg, [{"channel_id": 1, "book_uuid": "bk", "to_root": root}])
        assert client.post(EVENT_ROUTE, json=body).status_code == 200

    def waiting():
        return sorted(r["root_kuri"] for r in repo.integrity_alarms("bk"))
    report("r1"), report("r2"), report("r3")
    real(*kept["r2"])                                            # r1 is inside r2; r3 came after
    assert waiting() == ["r3"] and client.get("/projection/status").json()["waiting"] == 1
    real(*kept["r1"])                                            # late and out of order: it clears nothing of r3's
    assert waiting() == ["r3"]
    real(*kept["r3"])
    assert waiting() == []
