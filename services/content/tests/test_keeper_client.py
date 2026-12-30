"""Asking the keeper before the chain is used (content/keeper.py)."""
import json

import pytest

from content.keeper import QUIET, KeeperClient

UP = {"awake": True, "phase": "awake", "awake_since": 5}
ASLEEP = {"awake": False, "phase": "asleep", "words": "It is asleep."}
WAKING = {"awake": False, "phase": "waking", "words": "It is waking up."}


class Keeper:
    def __init__(self, *answers):
        self.answers, self.asked, self.now = list(answers), [], 1000.0
        self.client = KeeperClient("https://keeper.example.org/", http=self, clock=lambda: self.now, sleep=self.sleep)

    def sleep(self, s):
        self.now += s

    def __call__(self, method, url, headers, body, timeout):
        if "metadata" in url:
            return b"identity"
        assert headers["Authorization"] == "Bearer identity"
        self.asked.append(f"{method} {url.removeprefix('https://keeper.example.org')}")
        got = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(got, Exception):
            raise got
        return json.dumps(got).encode()


def test_looking_never_wakes():
    k = Keeper(ASLEEP)
    said = k.client.look()
    assert (said.ok, said.words, k.asked) == (False, "It is asleep.", ["GET /state"])


def test_needing_wakes_and_waits_only_as_long_as_it_may():
    k = Keeper(WAKING, WAKING, UP)
    assert k.client.need(60).ok and k.asked == ["POST /wake"] * 3
    assert k.client.need(60).ok and len(k.asked) == 3            # "awake" is kept a short while
    k = Keeper(WAKING)
    assert not k.client.need(12).ok and k.now <= 1012


@pytest.mark.parametrize("answer", [OSError("down"), ["odd"]])
def test_a_keeper_that_does_not_answer_never_stands_in_the_way(answer):
    k = Keeper(answer)
    assert k.client.look().ok and k.client.need(60).ok and len(k.asked) == 1       # and it is left alone for a while
    k.now += QUIET + 1
    assert k.client.look().ok and len(k.asked) == 2


def test_nothing_is_asked_where_there_is_no_keeper(monkeypatch):
    monkeypatch.delenv("MNEM_KEEPER_URL", raising=False)
    assert KeeperClient.from_env() is None
    monkeypatch.setenv("MNEM_KEEPER_URL", "https://keeper.example.org")
    assert KeeperClient.from_env().url == "https://keeper.example.org"


def test_one_lost_answer_while_it_wakes_never_sends_anything_to_a_chain_that_is_not_up():
    k = Keeper(WAKING, OSError("busy"), WAKING, UP)
    assert k.client.need(60).ok and len(k.asked) == 4
    k = Keeper(WAKING, OSError("gone"))
    said = k.client.need(30)
    assert not said.ok and said.words == "It is waking up."
