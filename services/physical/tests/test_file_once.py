"""`file_*_registration_once` and `write_records(remove_children=)`: a record, the type it needs and the copy it replaces
land in ONE anchor, and a failed anchor leaves nothing behind for the next write to carry."""
import pytest

from _invkit import ChainedMnembook, make_book
from physical.app_registry import build_book_registration, build_namespace_child, build_namespace_registration

AT = "2026-12-22T00:00:00Z"


class Counting(ChainedMnembook):
    writes, broken = 0, False

    def update_custodian_metadata(self, *a, **k):
        if self.broken:
            raise TimeoutError("no answer")
        self.writes += 1
        return super().update_custodian_metadata(*a, **k)


def reg(namespace=7, **kw):
    return build_book_registration("bk-21", 21, None, purpose="data", status="active", name="films",
                                   namespace_channel=namespace, role="volume", **kw)


@pytest.fixture
def ledger(tmp_path):
    return make_book(tmp_path / "l", channel_id=1, book_uuid="bk-ledger", mnembook=Counting())


def test_each_is_one_anchor_type_included_and_a_move_leaves_no_twin(ledger):
    chain = ledger._archiver.mnembook if hasattr(ledger, "_archiver") else ledger.archiver.mnembook
    ledger.file_book_registration_once(reg(), signer="c", committed_at=AT)
    assert chain.writes == 1
    ledger.file_book_registration_once(reg(8), replaces=reg(), signer="c", committed_at=AT)
    assert chain.writes == 2
    row, = ledger.list_book_registrations()
    assert row["namespace_channel"] == 8
    ledger.file_namespace_registration_once(build_namespace_registration(
        7, "bk-7", "/team", parent_channel=None, sealed=False, created_at=AT), signer="c", committed_at=AT)
    assert chain.writes == 3 and [n["path"] for n in ledger.list_namespace_registrations()] == ["/team"]


def test_a_failed_anchor_leaves_nothing_for_the_next_write(ledger):
    chain = ledger._archiver.mnembook if hasattr(ledger, "_archiver") else ledger.archiver.mnembook
    ledger.file_book_registration_once(reg(), signer="c", committed_at=AT)
    chain.broken = True
    with pytest.raises(TimeoutError):
        ledger.file_book_registration_once(reg(8), replaces=reg(), signer="c", committed_at=AT)
    chain.broken = False
    row, = ledger.list_book_registrations()
    assert row["namespace_channel"] == 7


def test_a_moved_out_child_leaves_the_list_in_the_same_anchor(tmp_path):
    from physical.namespace_book import list_children, write_records
    chain = Counting()
    book = make_book(tmp_path / "ns", channel_id=7, book_uuid="bk-ns", mnembook=chain)
    kids = [build_namespace_child(ch, f"bk-{ch}", "volume", namespace_channel=7) for ch in (21, 22)]
    write_records(book, children=kids[:1], signer="c", committed_at=AT)
    before = chain.writes
    out = write_records(book, children=kids[1:], remove_children=(21, 99), signer="c", committed_at=AT)
    assert chain.writes == before + 1 and len(out["removed"]) == 1
    assert [c["channel_id"] for c in list_children(book)] == [22]
    assert write_records(book, remove_children=(21,), signer="c", committed_at=AT)["anchor"] is None
