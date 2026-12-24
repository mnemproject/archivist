"""The custodian's list of operators' own request books: `operator_seat` 1.4.0 and `PrincipalBook.operator_request_books`
(docs/design/request-books-post-quantum.md). A book off this list is neither read nor protected, so nothing drops one."""
import copy
import json

import pytest

from _invkit import ChainedMnembook, make_book
from physical.app_role import OPERATOR_SEAT_LOCAL_TYPE, build_operator_seat
from physical.inventory import _uuid_shard

NOW, LATER = "2026-12-22T00:00:00Z", "2026-12-23T00:00:00Z"
ALICE, BOB, NEW = "5Alice", "5Bob", "5New"
OWN = {"request_book": "OWN-A", "request_channel": 40}


@pytest.fixture
def book(tmp_path):
    b = make_book(tmp_path / "c", mnembook=ChainedMnembook(), book_uuid="CH1", channel_id=4)
    b.define_operator_seat_type(signer="custodian", committed_at=NOW)
    return b


def _seat(book, who, channel, at=NOW, **kw):
    return book.file_operator_seat(build_operator_seat(who, "writer", channel, seated_at=at, **kw),
                                   signer="custodian", committed_at=at)


def _listed(book):
    return [(b["uuid"], b["channel"], b["operator_address"]) for b in book.operator_request_books()]


def test_the_list_is_the_operators_who_have_their_own(book):
    _seat(book, BOB, 11)
    assert _listed(book) == []
    _seat(book, ALICE, 10, **OWN)
    assert _listed(book) == [("OWN-A", 40, ALICE)]


def test_a_re_seat_that_does_not_mention_it_keeps_it(book):
    _seat(book, ALICE, 10, **OWN)
    _seat(book, ALICE, 10, at=LATER)
    assert _listed(book) == [("OWN-A", 40, ALICE)]
    _seat(book, ALICE, 10, at=LATER, **OWN)                       # and naming it again is a plain re-run
    assert _listed(book) == [("OWN-A", 40, ALICE)]


def test_it_is_never_replaced_by_another(book):
    _seat(book, ALICE, 10, **OWN)
    for other in ({"request_book": "OTHER", "request_channel": 41}, {"request_book": "OWN-A", "request_channel": 41}):
        with pytest.raises(ValueError, match="never replaces"):
            _seat(book, ALICE, 10, at=LATER, **other)
    assert _listed(book) == [("OWN-A", 40, ALICE)]


def test_an_operator_seated_before_can_be_given_one(book):
    _seat(book, ALICE, 10)
    _seat(book, ALICE, 10, at=LATER, **OWN)
    assert _listed(book) == [("OWN-A", 40, ALICE)]


def test_a_rotated_operators_book_stays_on_the_list(book):
    """Its key and the asks in it still exist: off the list, the key could be handed out."""
    _seat(book, ALICE, 10, **OWN)
    book.rotate_operator_seat(ALICE, rotated_to=NEW, signer="custodian", committed_at=LATER)
    assert _listed(book) == [("OWN-A", 40, ALICE)]
    with pytest.raises(ValueError, match="already"):
        _seat(book, NEW, 12, at=LATER, **OWN)


@pytest.mark.parametrize("theirs", [{"request_book": "OWN-A", "request_channel": 41},
                                    {"request_book": "OTHER", "request_channel": 40}])
def test_two_operators_never_share_one(book, theirs):
    _seat(book, ALICE, 10, **OWN)
    with pytest.raises(ValueError, match="already"):
        _seat(book, BOB, 11, **theirs)


@pytest.mark.parametrize("bad", [{"request_book": "OWN-A"}, {"request_channel": 40},
                                 {"request_book": " ", "request_channel": 40},
                                 {"request_book": "OWN-A", "request_channel": 0},
                                 {"request_book": "OWN-A", "request_channel": True},
                                 {"request_book": "OWN-A", "request_channel": "40"},
                                 {"request_book": "OWN-A", "request_channel": 10}])
def test_half_a_book_is_not_recorded(bad):
    with pytest.raises(ValueError):
        build_operator_seat(ALICE, "writer", 10, seated_at=NOW, **bad)


def _raw_leaf(book, who, channel, **pair):
    """A record no current writer makes: filed past the checks, as a merge or an older hand could leave it."""
    seat = {**build_operator_seat(who, "writer", channel, seated_at=NOW), **pair}
    return book._file_record(seat, _uuid_shard("members/active", seat["uuid"]), seat["ytype"], signer="custodian",
                             committed_at=NOW)


HALVES = [[{"operator_address": ALICE, "request_book": "OWN-A"}], [{"operator_address": ALICE, "request_channel": 40}],
          [{"operator_address": ALICE, "principal_channel": 40, **OWN}]]


@pytest.mark.parametrize("records", HALVES + [
    [{"operator_address": ALICE, **OWN}, {"operator_address": BOB, "request_book": "OWN-B", "request_channel": 40}]])
def test_a_list_that_cannot_be_read_whole_is_not_returned(book, monkeypatch, records):
    monkeypatch.setattr(book, "list_operator_seats", lambda subtree="active": records if subtree == "active" else [])
    with pytest.raises(ValueError):
        book.operator_request_books()


def test_a_seat_built_by_hand_cannot_file_half_a_book(book):
    for half in ({"request_book": "OWN-A"}, {"request_channel": 40}):
        seat = {**build_operator_seat(ALICE, "writer", 10, seated_at=NOW), **half}
        with pytest.raises(ValueError, match="given together"):
            book.file_operator_seat(seat, signer="custodian", committed_at=NOW)


def test_one_operator_in_both_folders_is_one_book(book, monkeypatch):
    rec = {"operator_address": ALICE, **OWN}
    monkeypatch.setattr(book, "list_operator_seats", lambda subtree="active": [rec])
    assert [b["state"] for b in book.operator_request_books()] == ["active"]


def test_a_rotated_operators_book_says_so(book):
    _seat(book, ALICE, 10, **OWN)
    book.rotate_operator_seat(ALICE, rotated_to=NEW, signer="custodian", committed_at=LATER)
    assert [b["state"] for b in book.operator_request_books()] == ["rotated"]


# ---- the way back from a bad record ---------------------------------------------------------------

def test_a_bad_record_stops_neither_a_plain_re_seat_nor_a_rotation(book):
    _seat(book, ALICE, 10, **OWN)
    _raw_leaf(book, BOB, 11, **OWN)
    with pytest.raises(ValueError, match="also recorded"):
        book.operator_request_books()
    _seat(book, BOB, 11, at=LATER)
    _seat(book, BOB, 11, at=LATER, **OWN)                         # the same pair again is a re-run, not a new claim
    book.rotate_operator_seat(BOB, rotated_to=NEW, signer="custodian", committed_at=LATER)
    assert len(book.list_operator_seats(subtree="rotated")) == 1


def test_a_pair_that_names_the_principal_channel_does_not_stop_a_rotation(book):
    _raw_leaf(book, ALICE, 10, request_book="OWN-A", request_channel=10)
    book.rotate_operator_seat(ALICE, rotated_to=NEW, signer="custodian", committed_at=LATER)
    _repair(book, ALICE, "OWN-A", 40)
    assert _listed(book) == [("OWN-A", 40, ALICE)]


def _repair(book, who, uuid, channel):
    return book.repair_operator_request_book(who, request_book=uuid, request_channel=channel, signer="custodian",
                                             committed_at=LATER)


def test_one_book_on_two_records_is_repaired_by_taking_it_off_one(book):
    _seat(book, ALICE, 10, **OWN)
    _raw_leaf(book, BOB, 11, **OWN)
    with pytest.raises(ValueError, match="their own"):
        _repair(book, BOB, "OWN-A", 41)
    _repair(book, BOB, None, None)
    assert _listed(book) == [("OWN-A", 40, ALICE)] and len(book.list_operator_seats()) == 2


def test_a_repair_never_drops_a_book_or_touches_a_good_record(book):
    _seat(book, ALICE, 10, **OWN)
    for pair in ((None, None), ("OTHER", 41)):
        with pytest.raises(ValueError, match="nothing to repair"):
            _repair(book, ALICE, *pair)
    with pytest.raises(ValueError, match="no seat"):
        _repair(book, BOB, "OTHER", 41)
    _raw_leaf(book, BOB, 11, request_book="OWN-B", request_channel=11)
    with pytest.raises(ValueError, match="unlisted"):
        _repair(book, BOB, None, None)


def test_half_a_book_is_completed_by_the_pair_that_agrees_with_it(book):
    _raw_leaf(book, ALICE, 10, request_book="OWN-A")
    with pytest.raises(ValueError, match="never replaces"):
        _seat(book, ALICE, 10, at=LATER, request_book="OTHER", request_channel=41)
    _seat(book, ALICE, 10, at=LATER, **OWN)
    assert _listed(book) == [("OWN-A", 40, ALICE)]


def test_half_a_book_does_not_stop_a_rotation(book):
    _raw_leaf(book, ALICE, 10, request_book="OWN-A")
    book.rotate_operator_seat(ALICE, rotated_to=NEW, signer="custodian", committed_at=LATER)
    with pytest.raises(ValueError, match="cannot be read"):
        book.operator_request_books()
    _repair(book, ALICE, "OWN-A", 40)
    assert _listed(book) == [("OWN-A", 40, ALICE)]


@pytest.mark.parametrize("alice,bob,who,fix", [
    (OWN, {"request_book": "OWN-B", "request_channel": 40}, BOB, (None, None)),                # the channel alone clashes
    (OWN, {"request_book": "OWN-A", "request_channel": 41}, BOB, (None, None)),                # the uuid alone clashes
    ({"request_book": "OWN-A"}, None, ALICE, ("OTHER", 41)),                                   # half, to another uuid
    ({"request_book": "OWN-A", "request_channel": 10}, None, ALICE, ("OTHER", 41)),            # beside its principal
    ({"request_book": "OWN-A"}, OWN, BOB, (None, None))])                                      # the other holds half
def test_a_repair_that_would_lose_a_named_book_is_refused(book, alice, bob, who, fix):
    _raw_leaf(book, ALICE, 10, **alice)
    if bob:
        _raw_leaf(book, BOB, 11, **bob)
    with pytest.raises(ValueError, match="unlisted"):
        _repair(book, who, *fix)
    with pytest.raises(ValueError):
        book.operator_request_books()


def test_a_bad_rotated_record_beside_a_good_active_one_is_the_one_repaired(book):
    _seat(book, ALICE, 10, **OWN)
    seat = {**build_operator_seat(ALICE, "writer", 10, seated_at=NOW), "request_book": "OWN-A"}
    book._file_record(seat, _uuid_shard("members/rotated", seat["uuid"]), seat["ytype"], signer="custodian",
                      committed_at=NOW)
    with pytest.raises(ValueError, match="cannot be read"):
        book.operator_request_books()
    _repair(book, ALICE, "OWN-A", 40)
    assert _listed(book) == [("OWN-A", 40, ALICE)]


def test_a_principal_channel_is_not_moved_onto_the_request_book(book):
    _seat(book, ALICE, 10, **OWN)
    with pytest.raises(ValueError, match="two channels"):
        _seat(book, ALICE, 40, at=LATER)
    assert _listed(book) == [("OWN-A", 40, ALICE)]


def _older_book(tmp_path):
    b = make_book(tmp_path / "c", mnembook=ChainedMnembook(), book_uuid="CH1", channel_id=4)
    old = copy.deepcopy(OPERATOR_SEAT_LOCAL_TYPE)
    old["$version"] = "1.3.0"
    for field in OWN:
        del old["schema"]["properties"][field]
    return b, json.loads(json.dumps(old))


def test_a_book_that_holds_the_older_type_learns_the_new_fields(tmp_path):
    b, old = _older_book(tmp_path)
    b.define_type(old, signer="custodian", if_absent=False)
    b.anchor(signer="custodian", committed_at=NOW)
    _seat(b, BOB, 11)
    _seat(b, ALICE, 10, **OWN)
    assert _listed(b) == [("OWN-A", 40, ALICE)] and len(b.list_operator_seats()) == 2


def test_a_type_put_back_by_an_older_hand_does_not_stop_a_rotation(book, tmp_path):
    _seat(book, ALICE, 10, **OWN)
    book.define_type(_older_book(tmp_path / "x")[1], signer="custodian", if_absent=False)
    book.anchor(signer="custodian", committed_at=NOW)
    book.rotate_operator_seat(ALICE, rotated_to=NEW, signer="custodian", committed_at=LATER)
    assert _listed(book) == [("OWN-A", 40, ALICE)]
