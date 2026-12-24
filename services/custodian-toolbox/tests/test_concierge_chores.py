"""The two chores tools against a stand-in door (services/concierge/tests/test_chores_toolbox.py runs them against the
real concierge). Pinned: a preview writes nothing; a confirm sends exactly what was previewed; anything that moved is
refused; an answer that never came is `unknown`, never `done`; the bearer appears nowhere."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from custodian_toolbox import dispatch
from custodian_toolbox.tools.concierge_chores import ConciergeDoor
from content import concierge_chores as cc

BEARER = "c" * 40
SUBJECTS = [{"name": "Example Gallery", "spellings": ["Example Galleries"]}]


class Door:
    """GET and POST /chores as the concierge answers them, holding one record."""

    def __init__(self, record=None, drop=()):
        self.record, self.drop, self.posts, self.fail = record, set(drop), [], None

    def __call__(self, door, method, body):
        assert door.token == BEARER
        if self.fail and self.fail[0] == method:
            if isinstance(self.fail[1], Exception):
                raise self.fail[1]
            return self.fail[1]
        if method == "POST":
            self.posts.append(body)
            assert body["if_digest"] == cc.digest(self.record)
            self.record = cc.build_chores(
                timezone=body["schedule"]["timezone"], morning_hour=body["schedule"]["morning_hour"],
                **{k: v for k, v in body.items() if k not in ("schedule", "if_digest")})
            return 201, json.dumps({"digest": cc.digest(self.record), "record": self.record, "replay": False}).encode()
        eff = cc.effective(self.record, default_timezone="Asia/Kolkata", default_morning_hour=7)
        eff["chores"] = {k: v for k, v in eff["chores"].items() if k not in self.drop}
        return 200, json.dumps({"record": self.record, "digest": eff["digest"], "effective": eff, "errors": []}).encode()


def _ctx(door):
    return SimpleNamespace(concierge=ConciergeDoor("https://concierge.example", BEARER), concierge_request=door,
                           stack=None)


def _chores(**on):
    rows = [{"id": c, "enabled": c not in cc.DEFAULT_OFF} for c in cc.CHORE_IDS]
    for r in rows:
        r.update(on.get(r["id"], {}))
    return rows


PRESS_ON = {"press_alerts": {"enabled": True, "settings": {"subjects": SUBJECTS}}}


def _set(door, **over):
    params = {"chores": _chores(**PRESS_ON), "by": "op@example.org", "if_digest": cc.digest(door.record), **over}
    out = dispatch("set_concierge_chores", _ctx(door), params)
    assert BEARER not in json.dumps(out)
    return out


def _turn_on(door, **over):
    return _set(door, preview_digest=_set(door, **over)["preview_digest"], **over)


def test_read_answers_the_defaults_then_the_record():
    door = Door()
    out = dispatch("concierge_chores", _ctx(door), {})
    assert (out["status"], out["source"], out["digest"], out["last_change"]) == ("done", "defaults", "absent", None)
    assert out["chores"]["press_alerts"] == {"enabled": False, "settings": {}}
    _turn_on(door, reason="press for the site")
    out = dispatch("concierge_chores", _ctx(door), {})
    assert out["source"] == "record" and out["chores"]["press_alerts"]["settings"]["subjects"] == SUBJECTS
    assert out["last_change"]["updated_by"] == "op@example.org" and out["last_change"]["reason"] == "press for the site"


def test_a_preview_writes_nothing_and_the_confirm_sends_exactly_it():
    door = Door()
    seen = _set(door)
    assert seen["status"] == "preview" and not door.posts
    assert seen["before"]["chores"]["press_alerts"]["enabled"] is False
    assert seen["after"]["chores"]["press_alerts"] == {"enabled": True, "settings": {"subjects": SUBJECTS}}
    done = _set(door, preview_digest=seen["preview_digest"])
    assert done["status"] == "done" and done["digest"] == cc.digest(door.record) and len(door.posts) == 1
    assert door.posts[0]["schedule"] == {"timezone": "Asia/Kolkata", "morning_hour": 7}     # the one in force, kept
    assert _set(door)["status"] == "already" and len(door.posts) == 1


@pytest.mark.parametrize("change", [
    {"chores": _chores(**PRESS_ON, morning={"enabled": False})}, {"by": "else@example.org"}, {"reason": "another"}])
def test_a_confirm_of_anything_but_the_preview_is_refused(change):
    door = Door()
    out = _set(door, **{"preview_digest": _set(door)["preview_digest"], **change})
    assert out["status"] == "refused" and "preview it again" in out["reason"] and not door.posts


def test_a_record_that_moved_is_refused():
    door = Door()
    old = _set(door)
    _turn_on(door, chores=_chores(morning={"enabled": False}))
    assert _set(door, if_digest="absent", preview_digest=old["preview_digest"])["status"] == "refused"
    assert len(door.posts) == 1 and door.record["chores"][0]["enabled"] is False


@pytest.mark.parametrize("chores,why", [
    (_chores()[:-1], "missing: press_alerts"), (_chores() + [{"id": "sweep", "enabled": True}], "no chore named 'sweep'"),
    (_chores(press_alerts={"enabled": True}), "needs its subjects"), (_chores() + _chores()[:1], "appears twice"),
    ("all", "missing"), ([["morning"]], "no chore named"), ([{"id": ["x"]}], "no chore named")])
def test_a_proposal_the_record_would_refuse_is_refused_at_the_preview(chores, why):
    door = Door()
    out = _set(door, chores=chores)
    assert out["status"] == "refused" and why in out["reason"] and not door.posts


def test_a_stored_record_the_concierge_does_not_obey_is_replaced():
    door = Door()
    _turn_on(door)
    door.record = {**door.record, "template": "draft"}
    obeyed, bad = Door(), door.record

    def answer(d, method, body):
        if method == "GET":
            got = json.loads(obeyed(d, "GET", None)[1])
            return 200, json.dumps({**got, "record": bad, "digest": cc.digest(bad), "errors": ["not valid"]}).encode()
        return door(d, method, body)
    params = {"chores": _chores(**PRESS_ON), "by": "op@example.org", "if_digest": cc.digest(bad)}
    seen = dispatch("set_concierge_chores", _ctx(answer), params)
    assert dispatch("set_concierge_chores", _ctx(answer), {**params, "preview_digest": seen["preview_digest"]})["status"] == "done"
    assert door.record["template"] == "v1"


def test_a_concierge_older_than_the_chore_is_said_to_be_older():
    door = Door(drop=["press_alerts"])
    assert "may be older" in _set(door)["reason"]


@pytest.mark.parametrize("fail,status,why", [
    ((409, b'{"detail": "the chores record changed since"}'), "refused", "changed"),
    ((422, b'{"detail": "bad zone"}'), "refused", "bad zone"),
    ((500, b"<html>"), "unknown", "may or may not"),
    ((200, b'{"digest": "blake3:else"}'), "unknown", "did not confirm"),
    (TimeoutError(BEARER), "unknown", "TimeoutError")])
def test_a_confirm_that_did_not_land_is_never_done(fail, status, why):
    door = Door()
    seen = _set(door)
    door.fail = ("POST", fail)
    out = _set(door, preview_digest=seen["preview_digest"])
    assert out["status"] == status and why in out["reason"]


@pytest.mark.parametrize("fail,why", [
    ((401, b'{"detail": "unauthorized"}'), "a different one"), (ConnectionError(BEARER), "ConnectionError"),
    ((302, b""), "answered 302"), ((200, b"[]"), "answered 200"),
    ((200, b'{"digest": "absent", "effective": {"chores": []}}'), "not one this hand can read")])
def test_a_concierge_that_cannot_be_read_is_failed(fail, why):
    door = Door()
    door.fail = ("GET", fail)
    out = dispatch("concierge_chores", _ctx(door), {})
    assert out["status"] == "failed" and why in out["reason"] and BEARER not in json.dumps(out)
    out = _set(door)
    assert out["status"] == "failed" and "Nothing was written" in out["reason"]


def test_a_hand_with_no_concierge_says_so():
    for kind, params in (("concierge_chores", {}), ("set_concierge_chores", {"chores": [], "by": "x", "if_digest": "absent"})):
        with pytest.raises(NotImplementedError, match="MNEM_CONCIERGE_URL"):
            dispatch(kind, SimpleNamespace(concierge=None, stack=None), params)


def test_the_door_is_https_and_never_prints_its_bearer():
    assert BEARER not in repr(ConciergeDoor("https://concierge.example", BEARER))
    for url in ("http://concierge.example", "https://u:p@concierge.example", "https://concierge.example/?a=1", "", "file:///x"):
        with pytest.raises(ValueError):
            ConciergeDoor(url, BEARER)
    with pytest.raises(ValueError):
        ConciergeDoor("https://concierge.example", "short")
