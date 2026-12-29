"""`channel_note`: written over the note its writer read, or not at all; never on top of what another session wrote."""
import pytest

from _invkit import ChainedMnembook, make_book

from physical.channel_note import NoteChanged, build_channel_note
from physical.inventory import NON_INFRA_TOP

W = {"signer": "custodian", "committed_at": "2026-12-25T00:00:00Z"}


def note(attempt="a1", **kw):
    return build_channel_note("create_book:r1", **{"requester": "5R", "since": 4, "attempt": attempt, "at": "2026-12-25T00:00:00Z",
                                                   "busy": True, **kw})


def test_a_note_is_written_over_the_one_that_was_read(tmp_path):
    inv = make_book(tmp_path / "c", mnembook=ChainedMnembook())
    assert "channel_notes" in NON_INFRA_TOP and inv.get_channel_note("create_book:r1") is None
    first, named = note(), note(busy=False, channel_id=5)
    inv.file_channel_note(first, was=None, **W)
    with pytest.raises(NoteChanged):
        inv.file_channel_note(note("a2"), was=None, **W)
    assert inv.get_channel_note("create_book:r1")["attempt"] == "a1" and not inv.pending
    inv.file_channel_note(named, was=first, **W)
    inv.file_channel_note(named, was=first, **W)                 # it landed and its answer was lost: said again, no harm
    assert inv.get_channel_note("create_book:r1")["channel_id"] == 5
    assert inv.get_channel_note("create_book:r2") is None


@pytest.mark.parametrize("bad", [{"since": True}, {"since": -1}, {"busy": 1}, {"channel_id": 0}, {"parent": "7"},
                                 {"requester": ""}, {"at": None}])
def test_a_note_that_says_too_little_is_not_built(bad):
    with pytest.raises(ValueError):
        note(**bad)


def test_of_two_sessions_that_read_no_note_one_writes_it(tmp_path):
    chain = ChainedMnembook()
    one, two = (make_book(tmp_path / "c", mnembook=chain) for _ in range(2))
    assert one.get_channel_note("create_book:r1") is None and two.get_channel_note("create_book:r1") is None
    one.file_channel_note(note("a1"), was=None, **W)
    with pytest.raises(NoteChanged):
        two.file_channel_note(note("a2"), was=None, **W)
    assert make_book(tmp_path / "c", mnembook=chain).get_channel_note("create_book:r1")["attempt"] == "a1"
