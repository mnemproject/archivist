"""`non_distributable` read by code for the first time: what a folder withholds, judged conservatively."""
from __future__ import annotations

from content.distributable import REPORT_YTYPE, is_distributable, license_marks, withheld

FOLDER = ["talk.mp4", "talk.en.vtt", "talk.info.json", "talk.license.md", "talk.archive_process_report.md",
          "r1.md.yobj", "other.jpg.yobj"]


def _report(uuid="r1", nd=True, **kw):
    r = {"ytype": REPORT_YTYPE, "uuid": uuid, "non_distributable": nd,
         "companions": {"media": "talk.mp4", "subtitles": ["talk.en.vtt"], "source_metadata": "talk.info.json",
                        "license": "talk.license.md", "human_readable": "talk.archive_process_report.md"},
         "store_path": {"path": "/reference/talks/2026/10/talk.mp4"}}
    r.update(kw)
    return r


def test_THE_SKILLS_WORKED_SHAPE_WITHHOLDS_THE_ITEM_AND_NOTHING_ELSE():
    out = withheld(FOLDER, {"r1.md.yobj": _report(), "other.jpg.yobj": {"ytype": "/ytypes/image/"}})
    assert out == set(FOLDER) - {"other.jpg.yobj"}


def test_A_DISTRIBUTABLE_REPORT_WITHHOLDS_NOTHING():
    assert withheld(FOLDER, {"r1.md.yobj": _report(nd=False)}) == set()


def test_A_SUPERSEDED_MARK_IS_HISTORY_THE_PRESENT_DECIDES():
    recs = {"r1.md.yobj": _report(), "r2.md.yobj": _report(uuid="r2", nd=False, supersedes="r1")}
    assert withheld(FOLDER + ["r2.md.yobj"], recs) == set()
    recs = {"r1.md.yobj": _report(nd=False), "r2.md.yobj": _report(uuid="r2", nd=True, supersedes="r1")}
    assert "talk.mp4" in withheld(FOLDER + ["r2.md.yobj"], recs)


def test_A_MARKED_REPORT_THAT_NAMES_NOTHING_WITHHOLDS_THE_WHOLE_FOLDER():
    rep = _report(companions=None, store_path=None)
    assert withheld(FOLDER, {"r1.md.yobj": rep}) == set(FOLDER)


def test_A_SOURCE_BEARING_RECORD_IS_THE_FILE_ITS_REPORT_NAMES():
    names = ["talk.mp4.yobj", "r1.md.yobj"]
    assert withheld(names, {"r1.md.yobj": _report()}) == set(names)


def test_A_LICENCE_WITH_NO_REPORT_STILL_CLOSES_ITS_ITEM():
    names = ["clip.mov", "clip.license.md", "free.jpg"]
    lic = {"clip.license.md": "Personal reference only. This item is NON-DISTRIBUTABLE: it may not be served."}
    assert withheld(names, {}, lic) == {"clip.mov", "clip.license.md"}
    assert not license_marks("CC BY 4.0 — share and adapt with attribution")


def test_A_RECORD_MARKED_ON_ITSELF_IS_WITHHELD():
    assert withheld(["a.yobj", "b.yobj"], {"a.yobj": {"non_distributable": True}}) == {"a.yobj"}


def test_A_SLUG_PREFIX_DOES_NOT_CATCH_A_LONGER_NAME():
    """`talk.*` is the item; `talkback.mp3` is someone else's file."""
    assert is_distributable("talkback.mp3", FOLDER, {"r1.md.yobj": _report()})
    assert not is_distributable("talk.fr.vtt", FOLDER, {"r1.md.yobj": _report()})
