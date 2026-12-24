"""The custodian's notes of temporary seats, through REAL ledger books: schema, one note per run, and never at the cost
of a record another session wrote."""
import pytest

from _invkit import ChainedMnembook, make_book

from physical.app_registry import build_namespace_registration
from physical.inventory import NON_INFRA_TOP
from physical.temporary_seat import build_temporary_seat, closed

NOW = "2026-12-22T00:00:00Z"
W = {"signer": "custodian", "committed_at": NOW}


def _seat(status="open", ch=32, address="5C", request="r"):
    return build_temporary_seat(ch, address, status, at=NOW, request_uuid=request)


def test_each_run_has_its_own_note_and_closes_only_that_one(tmp_path):
    inv = make_book(tmp_path / "c", mnembook=ChainedMnembook())
    assert "temporary_seats" in NON_INFRA_TOP and inv.list_temporary_seats(32) == []
    inv.file_temporary_seats([_seat(), _seat(request="r2"), _seat(address="5Old"), _seat(ch=33)], **W)
    assert len(inv.list_temporary_seats(32)) == 3
    inv.file_temporary_seats([closed(_seat(), at=NOW)], **W)
    assert sorted((n["address"], n["request_uuid"]) for n in inv.list_temporary_seats(32)) == [("5C", "r2"), ("5Old", "r")]
    assert len(inv.list_temporary_seats(32, open_only=False)) == 3 and len(inv.list_temporary_seats(33)) == 1


def _register(book, ch, path):
    book.ensure_namespace_registration_type(**W)
    book.file_namespace_registration(build_namespace_registration(ch, f"bk-{ch}", path), **W)


def test_a_note_never_drops_what_another_session_wrote(tmp_path):
    """The self-hosted console holds two sessions on its one ledger book in one act."""
    chain = ChainedMnembook()
    old, other = (make_book(tmp_path / "c", mnembook=chain) for _ in range(2))
    _register(old, 5, "/a")                                      # `old` has read the ledger, and will not again
    _register(other, 6, "/b")
    old.file_temporary_seats([_seat()], **W)
    fresh = make_book(tmp_path / "c", mnembook=chain)
    assert [n["path"] for n in fresh.list_namespace_registrations()] == ["/a", "/b"]
    assert len(fresh.list_temporary_seats(32)) == 1


def test_a_writer_that_lands_during_the_note_is_kept(tmp_path, monkeypatch):
    chain = ChainedMnembook()
    inv, other = (make_book(tmp_path / "c", mnembook=chain) for _ in range(2))
    _register(inv, 5, "/a")
    real, raced = inv.anchor, []

    def anchor(**k):
        if not raced:
            raced.append(1)
            _register(other, 6, "/b")
        return real(**k)
    monkeypatch.setattr(inv, "anchor", anchor)
    inv.file_temporary_seats([_seat()], **W)
    fresh = make_book(tmp_path / "c", mnembook=chain)
    assert [n["path"] for n in fresh.list_namespace_registrations()] == ["/a", "/b"]
    assert len(fresh.list_temporary_seats(32)) == 1


def test_a_refused_note_raises_and_leaves_nothing_staged(tmp_path, monkeypatch):
    chain = ChainedMnembook()
    inv = make_book(tmp_path / "c", mnembook=chain)
    _register(inv, 5, "/a")

    def refused(**_):
        raise RuntimeError("declined")
    with monkeypatch.context() as m:
        m.setattr(inv, "anchor", refused)
        with pytest.raises(RuntimeError, match="declined"):
            inv.file_temporary_seats([_seat()], **W)
    assert inv.list_temporary_seats(32) == [] and not inv.pending


@pytest.mark.parametrize("bad", [(0, "5C", "open"), (True, "5C", "open"), (3, "", "open"), (3, "5C", "maybe")])
def test_a_malformed_note_is_refused(bad):
    with pytest.raises(ValueError):
        build_temporary_seat(*bad, at=NOW)
