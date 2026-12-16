"""`content.custodian_memory` — the custodian's story and conversations: the builders hold their word limits,
a day's chapter supersedes itself, the index stays bounded and newest first, and `context` gives the newest
records whole and the rest as summaries, trimming whole records (oldest first) before it exceeds its budget."""
from __future__ import annotations

import json

import pytest

from content import custodian_memory as cm
from content.schema import validate_yobj_strict

NOW = "2026-11-01T07:30:00Z"


class Book:
    """A read + a validated file over a dict — the shape `DirectoryBook` hands `CustodianMemory`."""

    def __init__(self):
        self.leaves: dict = {}

    def read(self, path):
        return self.leaves.get(path)

    def file(self, yobj, path):
        validate_yobj_strict(yobj, load=cm.resolver())
        self.leaves[path] = json.dumps(yobj).encode()
        return path


def _mem():
    b = Book()
    return b, cm.CustodianMemory(b.read, b.file)


def _story(day, words=10, **kw):
    return cm.build_story(day=day, story=f"On {day} " + "word " * words, summary=f"the {day} chapter",
                          written_at=NOW, **kw)


def test_A_CHAPTER_LANDS_AT_ITS_DAY_AND_IN_THE_INDEX():
    b, mem = _mem()
    path = mem.write_story(_story("2026-11-01", questions=["merge #805?"], asks=["revoke the old link"]), now=NOW)
    assert path == "/.memory/custodian/stories/2026-11/01.yobj"
    assert mem.index() == [{"kind": "story", "when": "2026-11-01", "path": path, "summary": "the 2026-11-01 chapter"}]


def test_REWRITING_A_DAY_SUPERSEDES_IT():
    b, mem = _mem()
    mem.write_story(_story("2026-11-01"), now=NOW)
    mem.write_story(cm.build_story(day="2026-11-01", story="a better telling", summary="better", written_at=NOW), now=NOW)
    assert len(mem.index()) == 1 and mem.index()[0]["summary"] == "better"
    assert json.loads(b.leaves[cm.story_path("2026-11-01")])["story"] == "a better telling"


@pytest.mark.parametrize("over", [{"summary": "w " * (cm.SUMMARY_WORDS + 1)}, {"summary": ""}, {"story": ""},
                                  {"story": "w " * (cm.STORY_WORDS + 1)}, {"day": "2026-13-01"}, {"day": "yesterday"},
                                  {"questions": "one string, not a list"}, {"asks": ["w " * (cm.LINE_WORDS + 1)]},
                                  {"asks": ["x"] * 31}, {"written_at": "today"}])
def test_A_CHAPTER_KEEPS_ITS_LIMITS(over):
    args = dict(day="2026-11-01", story="a story", summary="short", written_at=NOW)
    args.update(over)
    with pytest.raises(ValueError):
        cm.build_story(**args)


def test_A_CONVERSATION_LANDS_BY_ITS_INSTANT_AND_CHANNEL():
    b, mem = _mem()
    conv = cm.build_conversation(at="2026-11-01T08:15:02Z", channel="chat", summary="we talked about W2a",
                                 decisions=["paused means hold"], follow_ups=["revoke jti 9d8h"])
    path = mem.write_conversation(conv, now=NOW)
    assert path.startswith("/.memory/custodian/conversations/2026-11/01/081502-chat-") and path.endswith(".yobj")
    for bad in ({"channel": "phone"}, {"summary": "w " * (cm.CONVERSATION_WORDS + 1)}, {"at": "now"}):
        with pytest.raises(ValueError):
            cm.build_conversation(**{**dict(at="2026-11-01T08:15:02Z", channel="chat", summary="s"), **bad})


def test_THE_INDEX_IS_NEWEST_FIRST_AND_BOUNDED(monkeypatch):
    monkeypatch.setattr(cm, "INDEX_ROWS", 3)
    b, mem = _mem()
    for d in ("2026-10-28", "2026-10-29", "2026-10-30", "2026-10-31", "2026-11-01"):
        mem.write_story(_story(d), now=NOW)
    assert [r["when"] for r in mem.index()] == ["2026-11-01", "2026-10-31", "2026-10-30"]


def test_CONTEXT_GIVES_THE_NEWEST_WHOLE_AND_THE_REST_AS_SUMMARIES():
    b, mem = _mem()
    for d in ("2026-10-25", "2026-10-26", "2026-10-27", "2026-10-28"):
        mem.write_story(_story(d), now=NOW)
    ctx = mem.context(stories=2)
    assert [s["date"] for s in ctx["stories"]] == ["2026-10-28", "2026-10-27"]
    assert [r["when"] for r in ctx["index"]] == ["2026-10-26", "2026-10-25"]          # the rest, as summaries
    assert ctx["last_story"] == "2026-10-28" and ctx["trimmed_to_summary"] == 0


def test_CONTEXT_TRIMS_WHOLE_RECORDS_OLDEST_FIRST_BEFORE_IT_EXCEEDS_THE_BUDGET():
    b, mem = _mem()
    for d in ("2026-10-26", "2026-10-27", "2026-10-28"):
        mem.write_story(_story(d, words=2000), now=NOW)
    ctx = mem.context(stories=3, budget_chars=25_000)
    assert [s["date"] for s in ctx["stories"]] == ["2026-10-28", "2026-10-27"]     # the oldest went to its summary
    assert ctx["trimmed_to_summary"] == 1 and [r["when"] for r in ctx["index"]] == ["2026-10-26"]
    tiny = mem.context(stories=3, budget_chars=10)
    assert [s["date"] for s in tiny["stories"]] == ["2026-10-28"]                    # yesterday is always whole
    assert tiny["index"] == [] and tiny["index_omitted"] == 2


def test_AN_EMPTY_MEMORY_IS_AN_EMPTY_CONTEXT():
    b, mem = _mem()
    assert mem.context() == {"index": [], "stories": [], "conversations": [], "trimmed_to_summary": 0,
                             "index_omitted": 0, "last_story": None}


def test_WRITERS_TAKE_ONLY_THEIR_OWN_TYPE():
    b, mem = _mem()
    with pytest.raises(ValueError):
        mem.write_story({"ytype": "/ytypes/memory_note/"}, now=NOW)
    with pytest.raises(ValueError):
        mem.write_conversation(_story("2026-11-01"), now=NOW)


def test_DAYS_BETWEEN():
    assert cm.days_between("2026-10-30T23:00:00Z", "2026-11-01") == ["2026-10-30", "2026-10-31", "2026-11-01"]
    assert cm.days_between("2026-11-02", "2026-11-01") == []
    assert len(cm.days_between("2026-01-01", "2026-12-31")) == 31



# ---- the #806 gate ------------------------------------------------------------------------------------------

def test_THREE_MONTHS_OF_CHAPTERS_STILL_GIVE_YESTERDAY_WHOLE_WITHIN_BUDGET():
    import datetime as dt
    b, mem = _mem()
    day0 = dt.date(2026, 8, 1)
    for i in range(92):
        d = (day0 + dt.timedelta(days=i)).isoformat()
        mem.write_story(cm.build_story(day=d, story=f"On {d} " + "w " * 300, summary=("summary " * 120).strip(),
                                       written_at=NOW), now=NOW)                # ~1 KB a line: ~92 KB of index
    ctx = mem.context()
    assert ctx["stories"][0]["date"] == "2026-10-31"
    assert len(json.dumps({k: ctx[k] for k in ("stories", "conversations", "index")})) <= 60_000
    assert ctx["index_omitted"] > 0
    whens = [r["when"] for r in ctx["index"]]
    assert whens == sorted(whens, reverse=True) and whens[0] == "2026-10-30"     # the newest lines are the kept ones


def test_THE_OLDEST_WHOLE_RECORD_GOES_FIRST_WHATEVER_ITS_KIND():
    b, mem = _mem()
    mem.write_conversation(cm.build_conversation(at="2026-10-20T08:00:00Z", channel="chat",
                                                 summary="an old conversation " + "w " * 150), now=NOW)
    mem.write_story(_story("2026-10-31", words=2000), now=NOW)
    mem.write_story(_story("2026-10-30", words=2000), now=NOW)
    everything = mem.context(budget_chars=10 ** 9)
    size = len(json.dumps({k: everything[k] for k in ("stories", "conversations", "index")}))
    ctx = mem.context(budget_chars=size - 10)            # one record must go back to its line: the oldest
    assert ctx["conversations"] == [] and [s["date"] for s in ctx["stories"]] == ["2026-10-31", "2026-10-30"]
    assert ctx["index"][0]["kind"] == "conversation"


@pytest.mark.parametrize("over", [{"summary": "x" * (cm.SUMMARY_WORDS * cm.CHARS_PER_WORD + 1)},
                                  {"summary": {"a": "dict"}}, {"questions": [{"q": "dict"}]},
                                  {"questions": {"a": 1}}, {"day": "2026-11-03"}])
def test_CHARACTERS_TYPES_AND_THE_FUTURE_ARE_LIMITED_TOO(over):
    args = dict(day="2026-11-01", story="a story", summary="short", written_at=NOW)
    args.update(over)
    with pytest.raises(ValueError):
        cm.build_story(**args)


def test_EXACTLY_AT_THE_LIMITS_IS_ACCEPTED():
    cm.build_story(day="2026-11-02", story="s", summary=("w " * cm.SUMMARY_WORDS).strip(), written_at=NOW,
                   asks=["x"] * 30, questions=[("w " * cm.LINE_WORDS).strip()])


def test_TWO_CONVERSATIONS_IN_ONE_SECOND_DO_NOT_OVERWRITE_EACH_OTHER():
    b, mem = _mem()
    for text in ("first", "second"):
        mem.write_conversation(cm.build_conversation(at="2026-11-01T08:00:00Z", channel="email", summary=text), now=NOW)
    assert len(mem.index()) == 2


@pytest.mark.parametrize("bad", ["2026-02-30T00:00:00Z", "2026-11-01T25:00:00Z", "2026-11-01T00:00:00Z\n",
                                 "2026-11-01T00:00:00+05:30", "2026-11-01"])
def test_AN_INSTANT_IS_CHECKED_BY_THE_CALENDAR(bad):
    with pytest.raises(ValueError):
        cm.parse_instant(bad)


def test_INSTANT_OF_READS_OFFSETS_MILLISECONDS_AND_DATES():
    z = cm.parse_instant("2026-11-01T04:30:00Z")
    assert cm.instant_of("2026-11-01T10:00:00+05:30") == z
    assert cm.instant_of("2026-11-01T04:30:00.500Z") > z
    assert cm.instant_of("2026-11-01") == cm.parse_instant("2026-11-01T00:00:00Z")
    assert cm.instant_of("garbage") is None and cm.instant_of(None) is None



def test_AN_OLD_CHAPTER_GOES_BEFORE_A_NEWER_CONVERSATION():
    b, mem = _mem()
    mem.write_story(_story("2026-10-20", words=2000), now=NOW)
    mem.write_story(_story("2026-10-31", words=10), now=NOW)
    mem.write_conversation(cm.build_conversation(at="2026-10-30T08:00:00Z", channel="chat",
                                                 summary="a newer conversation " + "w " * 150), now=NOW)
    everything = mem.context(budget_chars=10 ** 9)
    size = len(json.dumps({k: everything[k] for k in ("stories", "conversations", "index")}))
    ctx = mem.context(budget_chars=size - 10)
    assert [s["date"] for s in ctx["stories"]] == ["2026-10-31"] and len(ctx["conversations"]) == 1


def test_A_SUMMARY_WITH_A_TRAILING_NEWLINE_NAMES_THE_LEAF_IT_IS_FILED_AT():
    b, mem = _mem()
    conv = cm.build_conversation(at="2026-11-01T08:00:00Z", channel="chat", summary="we talked\n")
    path = mem.write_conversation(conv, now=NOW)
    assert path.endswith(conv["name"] + ".yobj")


def test_A_CHAPTER_OVER_THE_STORY_WORD_LIMIT_IS_REFUSED():
    cm.build_story(day="2026-11-01", story=("w " * cm.STORY_WORDS).strip(), summary="s", written_at=NOW)
    with pytest.raises(ValueError):
        cm.build_story(day="2026-11-01", story=("w " * (cm.STORY_WORDS + 1)).strip(), summary="s", written_at=NOW)


class _NotesBook:
    """indexed_addresses / read_actant / _record — the surface notes_since reads."""

    def __init__(self, notes, foreign=()):
        self.notes, self.foreign = notes, set(foreign)

    def indexed_addresses(self):
        return sorted({a for a, _ in self.notes})

    def read_actant(self, address):
        return None if address in self.foreign else {"display_name": address.upper()}

    def _record(self, path):
        return self._by_path[path]


def _notes_book(rows, foreign=()):
    from content import directory_actant as da
    b = _NotesBook([(a, None) for a, _ in rows], foreign)
    b._by_path, listing = {}, {}
    for address, received in rows:
        folder = f"{da.memory_root(address)}/notes/{received[:7]}/{received[8:10]}"
        path = f"{folder}/{len(b._by_path)}.yobj"
        b._by_path[path] = {"received_at": received, "asked": f"{address}:{received}"}
        listing.setdefault(folder, []).append(path)
    return b, (lambda folder: listing.get(folder, []))


def test_NOTES_SINCE_SKIPS_ANOTHER_GENESIS_ACTANT():
    me, other = "5Eo8G2vnBTEhLvfruxZm8qondRJ5tEy2k9Jcu615VbQynR1D", "5FbdCE1etVSjm6CuQ1fiHqFLYaAbjLbmmE19wvHwwaHs3UcH"
    book, leaves = _notes_book([(me, "2026-11-01T05:00:00Z"), (other, "2026-11-01T06:00:00Z")], foreign={other})
    notes, truncated = cm.notes_since(book, leaves, "2026-11-01T00:00:00Z", "2026-11-01")
    assert [n["address"] for n in notes] == [me] and truncated is False


def test_NOTES_SINCE_EXACTLY_AT_THE_LIMIT_IS_NOT_TRUNCATED():
    me = "5Eo8G2vnBTEhLvfruxZm8qondRJ5tEy2k9Jcu615VbQynR1D"
    book, leaves = _notes_book([(me, f"2026-11-01T0{h}:00:00Z") for h in (1, 2, 3)])
    notes, truncated = cm.notes_since(book, leaves, "2026-11-01T00:00:00Z", "2026-11-01", limit=3)
    assert len(notes) == 3 and truncated is False
    notes, truncated = cm.notes_since(book, leaves, "2026-11-01T00:00:00Z", "2026-11-01", limit=2)
    assert [n["received_at"][11:13] for n in notes] == ["02", "03"] and truncated is True
