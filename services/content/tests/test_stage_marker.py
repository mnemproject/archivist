"""The window STAGE MARKER (docs/oar-store-lane-and-timeline-plan.md, SL5): `sessions/s<w>/.stage`,
`.stage.1`, … written create-only by the committer as it goes, and `window_status` — one listing and at most
two small reads — for a deck polling a blocked Store from any instance."""
import json

import pytest

from content.app_session import (FileSessionStore, InMemorySessionStore, committed_key, open_windows,
                                 stage_key, window_status, write_stage)


@pytest.fixture(params=["memory", "file"])
def store(request, tmp_path):
    return InMemorySessionStore() if request.param == "memory" else FileSessionStore(str(tmp_path / "s"))


def test_A_WINDOW_NOBODY_REPORTED_ON_HAS_NO_STAGE(store):
    assert window_status(store, 42) == {"window": 42, "recorded": 0, "stage": None, "detail": None, "at": None,
                                        "by": None, "done": False, "root": None, "commit_kuri": None}


def test_THE_HIGHEST_GENERATION_IS_THE_STAGE_AND_THE_SENTINEL_SAYS_DONE(store):
    g = write_stage(store, 42, "claimed", {"generation": 0}, by="me")
    g = write_stage(store, 42, "collected", {"actions": 2}, by="me", gen=g + 1)
    assert g == 1
    st = window_status(store, 42)
    assert (st["stage"], st["detail"], st["by"], st["done"]) == ("collected", {"actions": 2}, "me", False)
    store.put_new(committed_key(42), json.dumps({"root": "R", "commit_kuri": "C", "actions": 2}).encode())
    st = window_status(store, 42)
    assert st["done"] and st["root"] == "R" and st["commit_kuri"] == "C" and st["actions"] == 2


def test_A_GENERATION_SOMEBODY_ELSE_WROTE_IS_STEPPED_OVER_NEVER_REPLACED(store):
    store.put_new(stage_key(7, 0), b'{"stage": "claimed", "by": "first"}')
    g = write_stage(store, 7, "claimed", None, by="second")
    assert g == 1
    assert json.loads(store.get(stage_key(7, 0)))["by"] == "first"
    assert window_status(store, 7)["by"] == "second"


def test_THE_STATUS_COUNTS_THE_WINDOWS_ACTIONS_IN_THE_SAME_LISTING(store):
    store.put_new("sessions/s9/a.action", b"{}")
    store.put_new("sessions/s9/b.action", b"{}")
    store.put_new("sessions/s90/c.action", b"{}")
    assert window_status(store, 9)["recorded"] == 2


def test_MARKERS_DO_NOT_MAKE_A_WINDOW_OWED(store):
    write_stage(store, 5, "claimed", None, by="me")
    assert open_windows(store, now=10**12) == []


def test_THE_FILE_STORE_STILL_LISTS_A_PREFIX_THAT_SPANS_WINDOWS(tmp_path):
    s = FileSessionStore(str(tmp_path / "s"))
    for k in ("sessions/s10/a.action", "sessions/s11/b.action", "sessions/s2/c.action"):
        s.put_new(k, b"x")
    assert s.list_keys("sessions/s1") == ["sessions/s10/a.action", "sessions/s11/b.action"]
    assert s.list_keys("sessions/s10/") == ["sessions/s10/a.action"]
    assert s.list_keys("sessions/") == ["sessions/s10/a.action", "sessions/s11/b.action",
                                        "sessions/s2/c.action"]
    assert s.list_keys("sessions/s99/.") == []
