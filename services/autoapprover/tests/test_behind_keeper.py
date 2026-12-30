"""The processor of an archive whose chain node may be asleep: its every-minute tick never wakes it."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from autoapprover import api

ASLEEP, UP = SimpleNamespace(ok=False, words="It is asleep."), SimpleNamespace(ok=True, words="")


class Keeper:
    """Only `look` is there: a wake from here would fail the test."""
    said, looks = ASLEEP, 0

    def look(self):
        self.looks += 1
        return self.said


@pytest.fixture
def world():
    k, w = Keeper(), SimpleNamespace(built=0, ticks=0)

    def build():
        w.built += 1
        inner = FastAPI()

        @inner.post("/tick")
        def tick():
            w.ticks += 1
            return {"did": w.ticks}

        @inner.get("/healthz")
        def healthz():
            return {"status": "ok", "cursor": "x"}
        return inner
    w.keeper, w.client = k, TestClient(api.behind_keeper(k, build))
    return w


def test_a_tick_while_the_node_sleeps_is_skipped_and_dials_nothing(world):
    got = world.client.post("/tick")
    assert (got.status_code, got.json()) == (200, {"skipped": "It is asleep."})
    assert world.client.get("/routed").status_code == 503
    assert world.client.get("/healthz").json()["status"] == "ok"
    assert (world.built, world.ticks, world.keeper.looks) == (0, 0, 3)


def test_what_waited_is_done_in_the_first_cycle_after_it_woke(world):
    world.client.post("/tick")
    world.keeper.said = UP
    assert world.client.post("/tick").json() == {"did": 1} and world.client.post("/tick").json() == {"did": 2}
    assert world.built == 1 and world.client.get("/healthz").json()["cursor"] == "x"
    world.keeper.said = ASLEEP
    assert "skipped" in world.client.post("/tick").json() and world.ticks == 2


def test_an_app_that_cannot_be_made_is_tried_again(world):
    n = []

    def build():
        n.append(1)
        raise OSError("the chain does not answer")
    k = Keeper()
    c = TestClient(api.behind_keeper(k, build), raise_server_exceptions=False)
    k.said = UP
    assert [c.post("/tick").status_code, c.post("/tick").status_code, len(n)] == [500, 500, 2]


def test_a_version_that_cannot_work_does_not_start_while_the_node_is_awake():
    """So that an update never gives it the traffic."""
    k = Keeper()
    k.said = UP

    def build():
        raise ValueError("a setting is missing")
    with pytest.raises(ValueError):
        api.behind_keeper(k, build)


def test_without_a_keeper_it_starts_as_it_did(monkeypatch):
    monkeypatch.delenv("MNEM_KEEPER_URL", raising=False)
    monkeypatch.setattr(api, "live_app", lambda: "the app")
    assert api.cloud_app() == "the app"
