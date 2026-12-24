"""The day's press list (`content.press_candidates`) and the chore's settings (`content.concierge_chores`)."""
from __future__ import annotations

import json

import pytest

from content import concierge_chores as ch
from content import press_candidates as pc
from content.directory_actant import DirectoryBook

NOW = "2026-12-23T01:00:00Z"


def _link(key="lamp.org/a", **over):
    return {"url": f"https://{key}", "key": key, "title": "Lumenhaus opens", "outlet": "Lamp", "words": "w", "mails": ["m1"],
            "alerts": ["Lumenhaus"], "also_at": [],
            "judgement": {"verdict": "yes", "about": ["Lumenhaus"], "maybe": [], "reason": "r", "by": "rules"}, **over}


def _day(day="2026-12-23", links=None, **over):
    return pc.build_day(day=day, links=[_link()] if links is None else links, updated_at=NOW, **over)


@pytest.fixture
def book():
    leaves: dict = {}

    def children(folder):
        return sorted({p[len(folder) + 1:].split("/")[0] for p in leaves if p.startswith(folder + "/")})
    b = DirectoryBook(leaves.get, lambda p, d, t: leaves.__setitem__(p, d), genesis="0x" + "a" * 64, children=children)
    b.leaves = leaves
    return b


def test_a_day_is_filed_at_its_date_and_read_back(book):
    link = _link(nearby=True, by_hand=True, also_at=[{"url": "https://w.org/1", "key": "w.org/1", "outlet": "W"}])
    rec = _day(links=[link], refused=[{"gmail_id": "m1", "reason": "x", "title": "t"}],
               unreadable=[{"gmail_id": "m2", "reason": "y"}], ignored=1, repeats=2, mails=["m1", "m1", "m2"])
    assert book.press.write(rec) == "/.press/candidates/2026/12/23.yobj"
    assert book.press.day("2026-12-23") == rec and rec["mails"] == ["m1", "m2"]
    assert book.press.day("2026-12-22") is None
    assert "press_candidates" in book.ensure_types()


def test_a_field_the_type_does_not_have_is_refused(book):
    for bad in ({"body": "the whole mail"}, {"judgement": {"verdict": "maybe", "reason": "r", "by": "rules"}}):
        with pytest.raises(Exception):
            book.press.write(_day(links=[_link(**bad)]))
    assert not book.leaves


@pytest.mark.parametrize("links", [
    [_link(), _link()], [_link(), _link("b.org/1", also_at=[{"url": "https://lamp.org/a", "key": "lamp.org/a"}])],
    [_link(url="javascript:alert(1)")], [_link(title="x" * 301)], [_link(f"s.org/{i}") for i in range(201)],
])
def test_a_list_that_is_wrong_is_not_built(links):
    with pytest.raises(ValueError):
        _day(links=links)


@pytest.mark.parametrize("day", ["2026-13-01", "2026-02-30", "../../x", "2026-12-23\n", None, 5])
def test_only_a_real_day_has_a_path(day):
    with pytest.raises(ValueError):
        pc.day_path(day)


def test_a_flood_of_rows_is_cut_and_says_so():
    rows = _day(refused=[{"gmail_id": "m", "reason": "x"}] * 700)["refused"]
    assert len(rows) == pc.MAX_ROWS and rows[-1]["reason"] == "and 201 more"
    again = _day(refused=[*rows, {"gmail_id": "m", "reason": "x"}])["refused"]
    assert (pc.count_rows(rows), pc.count_rows(again), pc.count_rows([])) == (700, 701, 0)
    assert len(again) == pc.MAX_ROWS and again[-1]["reason"] == "and 202 more"
    assert len(_day(refused=rows[:-1] + rows[:1])["refused"]) == pc.MAX_ROWS


def test_a_damaged_list_is_never_taken_for_an_empty_day(book):
    for raw in (b"{", b"[]", json.dumps({"ytype": "/ytypes/other/", "links": []}).encode()):
        book.leaves["/.press/candidates/2026/12/23.yobj"] = raw
        with pytest.raises(ValueError):
            book.press.day("2026-12-23")


def test_what_was_listed_lately_is_known_and_older_is_not(book):
    folded = _link("a.org/1", also_at=[{"url": "https://b.org/1", "key": "b.org/1"}])
    for day, link in (("2026-12-22", folded), ("2026-11-20", _link("c.org/1")), ("2026-11-01", _link("old.org/1")),
                      ("2026-12-23", _link("today.org/1"))):
        book.press.write(_day(day, [link]))
    assert book.press.known("2026-12-23", days=45) == ({"a.org/1", "b.org/1", "c.org/1"}, [])
    book.leaves["/.press/candidates/2026/12/20.yobj"] = b"{"
    assert book.press.known("2026-12-23", days=45) == ({"a.org/1", "b.org/1", "c.org/1"}, ["2026-12-20"])


# ---- the chore's settings --------------------------------------------------------------------------------------
SUBJECTS = [{"name": "Lumenhaus", "spellings": ["லுமென்"]}, {"name": "Asha Verran", "signs": ["Lumenhaus"], "common": True}]


def _chores(*rows):
    return ch.build_chores(template="v1", timezone="UTC", morning_hour=7, chores=list(rows), updated_at=NOW)


def _press(subjects, enabled=True):
    return {"id": "press_alerts", "enabled": enabled, "settings": {"subjects": subjects}}


def test_the_press_chore_is_off_until_a_record_turns_it_on():
    eff = lambda rec: ch.effective(rec, default_timezone="UTC", default_morning_hour=7)["chores"]["press_alerts"]  # noqa: E731
    assert eff(None) == {"enabled": False, "settings": {}}
    assert eff(_chores({"id": "morning", "enabled": True})) == {"enabled": False, "settings": {}}
    assert eff(_chores(_press(SUBJECTS))) == {"enabled": True, "settings": {"subjects": SUBJECTS}}


def test_an_older_record_keeps_its_version_and_digest_and_a_new_one_reads_back():
    """The digest `_chores` made before this chore existed: a stored record must still pass its own read."""
    old = _chores({"id": "morning", "enabled": True})
    assert old["ytype_version"] == "1.0.0" and ch.from_record(old) == old
    new = _chores(_press(SUBJECTS))
    assert new["ytype_version"] == "1.1.0" and ch.from_record(json.loads(json.dumps(new))) == new


@pytest.mark.parametrize("subjects", [
    [], "Lumenhaus", ["Lumenhaus"], [{}], [{"name": ""}], [{"name": "x"}], [{"name": " Lumenhaus"}], [{"name": "a\nb"}],
    [{"name": "Lumenhaus", "other": 1}], [{"name": "Asha", "common": True}], [{"name": "Asha", "common": "yes", "signs": ["x1"]}],
    [{"name": "Asha", "signs": []}], [{"name": "Asha", "signs": ["x1", "x1"]}], [{"name": "Asha", "spellings": "Aasha"}],
    [{"name": "Asha"}, {"name": "asha"}], [{"name": f"n{i:02}"} for i in range(21)], [{"name": "x" * 101}],
])
def test_a_wrong_subject_is_refused(subjects):
    with pytest.raises(ValueError, match="press_alerts"):
        _chores(_press(subjects))


def test_the_chore_cannot_be_on_with_nothing_to_look_for():
    with pytest.raises(ValueError, match="needs its subjects"):
        _chores({"id": "press_alerts", "enabled": True})
    assert _chores({"id": "press_alerts", "enabled": False})["chores"] == [{"id": "press_alerts", "enabled": False}]
    with pytest.raises(ValueError, match="not ones this chore takes"):
        _chores({"id": "press_alerts", "enabled": True, "settings": {"subjects": SUBJECTS, "push": True}})
