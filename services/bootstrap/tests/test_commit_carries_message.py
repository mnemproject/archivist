"""A Store's note rides the lane onto the commit yObj (OT1b).

OT1 dropped the `oar_timeline_entry` that used to be the only durable home for the words a person typed
when they Stored. The operator's decision (2026-09-29) is to keep that note ON THE COMMIT — the commit
yObj already carries a `summary` object (title/body, YIP-0019), and the session committer now threads an
optional `message` through `commit_window` → `anchor_window` onto it. `commit_summary_from_message` maps
the git-style message to the summary; None (every machine-driven pass) leaves the commit summary-less,
exactly as before.

These pin the SESSION-COMMIT path — `KilaiWindow.commit` → `session_commit.commit_window` — which is the
one OAR's Store lands through. The kilai shallow-push path has its own message test
(`content/tests/test_kilai_commit_message.py`)."""
import json
import os
import pathlib
import sys

sys.path.insert(0, os.path.dirname(__file__))

from test_kilai_window import CID, _Clock, _origin, _shallow  # noqa: E402

from bootstrap.kilai_window import KilaiWindow  # noqa: E402
from content.app_session import (  # noqa: E402
    WINDOW_SECONDS, FileSessionStore, InMemoryTaskClient, window_id,
)


def _lane(tmp_path):
    """A shallow lane on a fresh book, plus the ORIGIN stack the commit yObj lands on (read it back
    cleartext with `origin.book_store(BK).get(commit_kuri)` — the commit is content-addressed, not
    sealed)."""
    origin_s, chain = _origin(tmp_path)
    store = FileSessionStore(str(tmp_path / "sessions"))
    clock = _Clock()
    (tmp_path / "a").mkdir()
    lane = KilaiWindow(_shallow(tmp_path / "a", origin_s, chain), store=store, signer="op", now=clock,
                       tasks=InMemoryTaskClient())
    return lane, origin_s, clock


def _stage_one(lane, clock, path="/docs/p.txt", body=b"hi"):
    lane.record_add(path, body)
    window = window_id(clock())
    clock.advance(WINDOW_SECONDS)
    return window


def _commit_yobj(origin_s, commit_kuri):
    return json.loads(bytes(origin_s.book_store("BK").get(commit_kuri)).decode("utf-8"))


def test_a_commit_carries_the_message_it_was_given(tmp_path):
    lane, origin_s, clock = _lane(tmp_path)
    window = _stage_one(lane, clock)
    out = lane.commit(window, message="file the deed\n\nthe survey came back clean")
    assert out["done"] and out["commit_kuri"]
    commit = _commit_yobj(origin_s, out["commit_kuri"])
    assert commit["summary"] == {"title": "file the deed", "body": "the survey came back clean"}
    # the git-style title also becomes the yObj's human description (`build_commit`)
    assert commit["description"] == "file the deed"


def test_a_one_line_message_is_a_title_with_no_body(tmp_path):
    lane, origin_s, clock = _lane(tmp_path)
    window = _stage_one(lane, clock)
    out = lane.commit(window, message="   tidy the register   ")
    commit = _commit_yobj(origin_s, out["commit_kuri"])
    assert commit["summary"] == {"title": "tidy the register"}


def test_no_message_leaves_the_commit_summary_less(tmp_path):
    """The default — every machine-driven pass (sweep, task retry, drain) passes no message, and its
    commit must look exactly as it did before OT1b: no `summary`, the generic boilerplate description."""
    lane, origin_s, clock = _lane(tmp_path)
    window = _stage_one(lane, clock)
    out = lane.commit(window)                     # no message
    commit = _commit_yobj(origin_s, out["commit_kuri"])
    assert "summary" not in commit
    assert commit["description"]                  # boilerplate, non-empty


def test_an_empty_or_whitespace_message_records_nothing(tmp_path):
    """A message that is only whitespace is nothing to say — a commit recording `title: ""` is worse
    than one recording nothing (`commit_summary_from_message`)."""
    for i, empty in enumerate(("", "   ", "\n\n", "\t \n")):
        sub = pathlib.Path(tmp_path) / f"e{i}"
        sub.mkdir()
        lane, origin_s, clock = _lane(sub)
        window = _stage_one(lane, clock)
        out = lane.commit(window, message=empty)
        commit = _commit_yobj(origin_s, out["commit_kuri"])
        assert "summary" not in commit, empty


def test_the_message_survives_an_idempotent_re_drive(tmp_path):
    """A window whose anchor landed is committed once; a re-drive (the task's retry, a second `land`)
    no-ops on the `.committed` sentinel and answers with the SAME commit — whose summary is intact.
    The re-drive here even carries no message (the retry path passes none); the original stands."""
    lane, origin_s, clock = _lane(tmp_path)
    window = _stage_one(lane, clock)
    first = lane.commit(window, message="seal the folio\n\nas agreed")
    assert first["done"]
    again = lane.commit(window)                   # the retry: same window, no message this time
    assert again.get("already"), again           # a no-op on the `.committed` sentinel, no second anchor
    assert again.get("root") == first["root"]    # the same landed root — nothing new was committed
    commit = _commit_yobj(origin_s, first["commit_kuri"])
    assert commit["summary"] == {"title": "seal the folio", "body": "as agreed"}
