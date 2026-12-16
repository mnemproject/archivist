"""Seat terms (seat-expiry design §1, row X1): the `seat_term` record in the directory book, its path keyed by
`address_key`, and the reader that lists the open terms due before a time. Pure, but for one real directory book
(the chain double) that proves the record validates strictly against its own type doc."""
import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from content import seat_terms as st
from content.archiver import Archiver
from content.crypto import generate_key
from content.databook import Databook
from content.directory_machine import _B58
from content.store import ContentStore, LocalDirBackend

from test_databook import ChainedMnembook

GENESIS = "0x" + "ab" * 32
ALICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
ALICE_KEY = "d43593c715fdd31c61141abd04a99fd6822c8558854ccde39a5684e7a56da27d"
BOB = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
T0 = "2026-12-11T09:00:00Z"
END = "2027-03-01T00:00:00Z"


def _ss58(prefix: int, address: str) -> str:
    """`address`'s public key spelled under another single-byte ss58 prefix (valid checksum)."""
    n = 0
    for c in address:
        n = n * 58 + _B58.index(c)
    body = bytes([prefix]) + n.to_bytes(35, "big")[1:33]
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return out


def _term(address=ALICE, channel=21, ends_at=END, **kw):
    args = dict(genesis=GENESIS, address=address, channel=channel, namespace="/acme", tier="actant",
                ends_at=ends_at, set_by="custodian@console", set_in="ca_0001", set_at=T0)
    args.update(kw)
    return st.build_term(**args)


# ---- the path, keyed by address_key ------------------------------------------------------------------------

def test_the_path_is_keyed_by_address_key_exactly_as_section_1_says():
    assert st.term_path(ALICE, 21) == f"/seat-terms/d4/{ALICE_KEY}/21.json"
    assert st.term_folder(ALICE) == f"/seat-terms/d4/{ALICE_KEY}"
    assert st.term_path(BOB, 21) != st.term_path(ALICE, 21) != st.term_path(ALICE, 22)


def test_two_spellings_of_one_key_give_one_path_and_one_uuid():
    spellings = [ALICE, _ss58(41, ALICE), "0x" + ALICE_KEY, "0x" + ALICE_KEY.upper()]
    assert spellings[1] != ALICE
    assert {st.term_path(a, 21) for a in spellings} == {f"/seat-terms/d4/{ALICE_KEY}/21.json"}
    assert len({st.term_uuid(GENESIS, a, 21) for a in spellings}) == 1


@pytest.mark.parametrize("address", ["", "5NotAnAddress", ALICE + " ", "../x", "0x" + "ab" * 31, None, 7])
def test_an_address_that_is_not_a_key_has_no_path(address):
    with pytest.raises(ValueError, match="chain address"):
        st.term_path(address, 21)


@pytest.mark.parametrize("channel", [0, -1, True, "21", 2.0, None])
def test_the_channel_is_a_real_channel(channel):
    with pytest.raises(ValueError, match="channel"):
        st.term_path(ALICE, channel)


# ---- the record ---------------------------------------------------------------------------------------------

def test_a_new_term_is_open_at_version_1_with_its_set_in_history():
    t = _term(ends_at="2027-03-01T05:30:00+05:30")
    assert t["ytype"] == st.SEAT_TERM_YTYPE and t["status"] == "open" and t["version"] == 1
    assert t["ends_at"] == "2027-03-01T00:00:00Z"                      # stored as a UTC instant
    assert t["history"] == [{"action": "set", "ends_at": t["ends_at"], "by": "custodian@console",
                             "in": "ca_0001", "at": T0, "version": 1}]
    assert set(t) - {"ytype", "ytype_label", "name", "label", "description", "uuid", "graph"} <= set(
        st.SEAT_TERM_LOCAL_TYPE["schema"]["properties"])
    assert st.read_term(st.term_bytes(t), path=st.term_path(ALICE, 21)) == t


@pytest.mark.parametrize("over, says", [
    ({"ends_at": T0}, "after set_at"),
    ({"ends_at": "2026-12-01T00:00:00Z"}, "after set_at"),
    ({"ends_at": "2027-03-01T00:00:00"}, "timezone"),
    ({"tier": "admin"}, "tier"),
    ({"namespace": "acme"}, "namespace"),
    ({"set_by": ""}, "set_by"),
    ({"set_in": "x\ny"}, "set_in"),
])
def test_a_bad_term_is_refused_naming_the_field(over, says):
    with pytest.raises(ValueError, match=says):
        _term(**over)


def test_a_misfiled_or_tampered_term_is_ignored():
    t = _term()
    raw = st.term_bytes(t)
    assert st.read_term(raw, path=st.term_path(BOB, 21)) is None            # filed under someone else's key
    assert st.read_term(raw, path=st.term_path(ALICE, 22)) is None          # under another channel
    assert st.read_term(st.term_bytes({**t, "status": "paused"})) is None
    assert st.read_term(st.term_bytes({**t, "ytype": "/ytypes/invite/"})) is None
    assert st.read_term(b"{not json") is None


@pytest.fixture()
def book(tmp_path):
    chain = ChainedMnembook()
    b = Databook(Archiver(ContentStore(LocalDirBackend(str(tmp_path))), chain),
                 channel_id=9, book_uuid="DIR", key=generate_key())
    b.chain = chain
    return b


def test_the_record_validates_strictly_against_its_own_type_doc_in_a_directory_book(book):
    book.define_type(st.SEAT_TERM_LOCAL_TYPE, signer="s")
    t = _term()
    closed = {**t, "status": "ended", "version": 2, "notified": ["7d", "1d"],
              "ended": {"how": "expired", "at": "2027-03-01T00:05:00Z", "tx": "0xabc", "read_back": True,
                        "cleanup_command": "c0ffee"}}
    book.file_record(dict(t), st.term_path(ALICE, 21), signer="s")
    book.file_record(dict(closed, channel=22), st.term_path(ALICE, 22), signer="s")
    book.anchor(signer="s", committed_at=T0)
    assert book.read_record(st.term_path(ALICE, 21))["ytype_version"] == "1.1.0"
    assert [x["channel"] for x in st.read_terms(book)] == [21, 22]
    with pytest.raises(Exception):                                            # strict: no field the type lacks
        book.file_record({**t, "reason": "x"}, st.term_path(BOB, 21), signer="s")


# ---- the due reader -----------------------------------------------------------------------------------------

def _at(base: str, **delta) -> str:
    dt = datetime.strptime(base, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) + timedelta(**delta)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_due_boundaries_before_exactly_at_and_after():
    cut = "2027-03-01T00:00:00Z"
    before, at, after = (_term(address="0x" + f"{i:064x}", ends_at=e)
                         for i, e in ((1, _at(cut, seconds=-1)), (2, cut), (3, _at(cut, seconds=1))))
    due = st.due_terms([after, at, before], cut)
    assert [t["ends_at"] for t in due] == [_at(cut, seconds=-1), cut]       # at or before; earliest first
    assert st.due_terms([after], cut) == []


def test_closed_terms_are_never_due():
    cut = "2027-04-01T00:00:00Z"
    open_, ended, cleared = _term(), {**_term(channel=22), "status": "ended"}, {**_term(channel=23),
                                                                                "status": "cleared"}
    assert st.due_terms([ended, cleared, open_], cut) == [open_]


def test_the_sweep_asks_with_five_minutes_grace():
    t = _term()
    assert st.sweep_cutoff(_at(END, minutes=5)) == END
    assert st.due_terms([t], st.sweep_cutoff(_at(END, minutes=4, seconds=59))) == []
    assert st.due_terms([t], st.sweep_cutoff(_at(END, minutes=5))) == [t]


def test_the_due_reader_on_a_hundred_terms_in_a_book(book):
    """A hundred terms, one a minute; a third closed. The reader lists exactly the open ones at or before the cut,
    earliest first, and a misfiled leaf among them is skipped."""
    book.define_type(st.SEAT_TERM_LOCAL_TYPE, signer="s")
    first = "2027-01-01T00:00:00Z"
    for i in range(100):
        addr = "0x" + hashlib.sha256(str(i).encode()).hexdigest()
        t = _term(address=addr, channel=30 + i % 3, ends_at=_at(first, minutes=i))
        if i % 3 == 2:
            t = {**t, "status": "cleared", "version": 2} if i % 2 == 0 else {
                **t, "status": "ended", "version": 2, "ended": {"how": "already_off", "at": t["ends_at"]}}
        book.file_record(t, st.term_path(addr, t["channel"]), signer="s")
    stray = _term(address=BOB)
    book.file_record(stray, st.term_path(ALICE, 21), signer="s")             # misfiled: BOB's term at ALICE's path
    book.anchor(signer="s", committed_at=T0)

    terms = st.read_terms(book)
    assert len(terms) == 100
    cut = _at(first, minutes=49)
    due = st.due_terms(terms, cut)
    want = [i for i in range(50) if i % 3 != 2]
    assert [t["ends_at"] for t in due] == [_at(first, minutes=i) for i in want]
    assert all(t["status"] == "open" for t in due)
    assert len(st.due_terms(terms, "2026-12-31T23:59:59Z")) == 0
    assert len(st.due_terms(terms, _at(first, minutes=99))) == len([i for i in range(100) if i % 3 != 2])
    json.dumps(due)                                                           # plain data, for a report


# ---- review of #1416: re-set terms continue the version; end times round up; an ended term says how ------------

def _ended(t, **kw):
    return {**t, "status": "ended", "version": t["version"] + 1,
            "ended": {"how": "expired", "at": "2027-03-01T00:05:00Z", **kw}}


def test_a_term_set_again_continues_the_version_on_disk_never_restarting_at_1():
    first = _term()
    cleared = {**first, "status": "cleared", "version": 2}
    again = _term(ends_at="2027-06-01T00:00:00Z", set_in="ca_0002", set_at="2027-03-02T00:00:00Z",
                  previous=cleared)
    assert again["version"] == 3 and again["status"] == "open" and again["uuid"] == first["uuid"]
    assert [h["version"] for h in again["history"]] == [1, 3] and again["history"][-1]["in"] == "ca_0002"
    later = _term(ends_at="2027-09-01T00:00:00Z", set_at="2027-06-02T00:00:00Z", previous=_ended(again),
                  address="0x" + ALICE_KEY)                                   # the same key, spelled as hex
    assert later["version"] == 5
    # a stale expire_seat carrying v1 matches none of them
    assert 1 not in (again["version"], later["version"])


@pytest.mark.parametrize("previous, says", [
    (lambda: _term(), "already has an open term"),
    (lambda: {**_term(address=BOB), "status": "cleared"}, "another address"),
    (lambda: {**_term(channel=22), "status": "cleared"}, "another address or channel"),
    (lambda: {"status": "cleared"}, "not a readable"),
])
def test_set_again_refuses_an_open_or_foreign_previous_term(previous, says):
    with pytest.raises(ValueError, match=says):
        _term(set_at="2027-03-02T00:00:00Z", ends_at="2027-06-01T00:00:00Z", previous=previous())


@pytest.mark.parametrize("given, stored", [
    ("2027-03-01T00:00:00.000001Z", "2027-03-01T00:00:01Z"),
    ("2027-03-01T00:00:00.999Z", "2027-03-01T00:00:01Z"),
    ("2027-03-01T05:29:59.5+05:30", "2027-03-01T00:00:00Z"),
    ("2027-03-01T00:00:00.000Z", "2027-03-01T00:00:00Z"),
])
def test_a_fractional_end_rounds_up_never_ending_early(given, stored):
    t = _term(ends_at=given)
    assert t["ends_at"] == stored and t["history"][0]["ends_at"] == stored


def test_an_ended_term_must_say_how_it_ended(book):
    book.define_type(st.SEAT_TERM_LOCAL_TYPE, signer="s")
    t = _term()
    bare = {**t, "status": "ended", "version": 2}
    assert st.read_term(st.term_bytes(bare)) is None
    assert st.read_term(st.term_bytes(_ended(t))) is not None
    rule = st.SEAT_TERM_LOCAL_TYPE["schema"]["allOf"][0]                     # declared in the stored type doc
    assert rule["if"]["properties"]["status"] == {"const": "ended"} and rule["then"] == {"required": ["ended"]}
    jsonschema = pytest.importorskip("jsonschema")
    with pytest.raises(jsonschema.ValidationError):                           # a JSON Schema reader applies it
        jsonschema.validate(bare, st.SEAT_TERM_LOCAL_TYPE["schema"])
    jsonschema.validate(_ended(t), st.SEAT_TERM_LOCAL_TYPE["schema"])
    book.file_record(dict({**t, "status": "cleared", "version": 2}), st.term_path(ALICE, 21),
                     signer="s")                                              # cleared needs no `ended`
    book.file_record(dict(_ended(t), channel=22), st.term_path(ALICE, 22), signer="s")


# ---- row X2: the writers' builders, and `read_term` enforcing `ended` (X1 review (a)) ----------------------------

def test_extend_clear_and_end_each_bump_the_version_and_refuse_a_term_that_is_not_open():
    t = _term()
    ext = st.extend_term({**t, "notified": ["7d"]}, ends_at="2027-04-01T00:00:00.5Z", by="console:asha",
                         in_="ca_0002", at="2027-02-01T00:00:00Z")
    assert (ext["version"], ext["status"], ext["ends_at"]) == (2, "open", "2027-04-01T00:00:01Z")
    assert "notified" not in ext and [h["action"] for h in ext["history"]] == ["set", "extend"]
    assert t["version"] == 1 and len(t["history"]) == 1                      # the caller's dict is untouched
    clr = st.clear_term(ext, by="console:asha", in_="ca_0003", at="2027-02-02T00:00:00Z")
    assert (clr["version"], clr["status"], clr["history"][-1]["action"]) == (3, "cleared", "clear")
    end = st.end_term(t, how="expired", at="2027-03-01T00:05:00Z", tx="0xfeed", read_back=True,
                      cleanup_command="c0ffee")
    assert end["version"] == 2 and end["ended"] == {"how": "expired", "at": "2027-03-01T00:05:00Z", "tx": "0xfeed",
                                                    "read_back": True, "cleanup_command": "c0ffee"}
    for closed in (clr, end):
        with pytest.raises(ValueError, match="not open"):
            st.extend_term(closed, ends_at="2028-01-01T00:00:00Z", by="a", in_="b", at="2027-03-02T00:00:00Z")
        with pytest.raises(ValueError, match="not open"):
            st.end_term(closed, how="expired", at="2027-03-02T00:00:00Z")
    with pytest.raises(ValueError, match="after now"):
        st.extend_term(t, ends_at="2027-01-01T00:00:00Z", by="a", in_="b", at="2027-02-01T00:00:00Z")
    with pytest.raises(ValueError, match="how must be"):
        st.end_term(t, how="lapsed", at="2027-03-01T00:05:00Z")


@pytest.mark.parametrize("ended, ok", [
    ({"how": "expired", "at": "2027-03-01T00:05:00Z"}, True),
    ({"how": "already_off", "at": "2027-03-01T00:05:00+05:30", "read_back": True}, True),
    ({"how": "retired", "at": "2027-03-01T00:05:00Z", "tx": "0xfeed"}, True),
    ({"how": "lapsed", "at": "2027-03-01T00:05:00Z"}, False),
    ({"at": "2027-03-01T00:05:00Z"}, False),
    ({"how": "expired", "at": "yesterday"}, False),
    ({"how": "expired"}, False),
    ({"how": "expired", "at": "2027-03-01T00:05:00Z", "read_back": "yes"}, False),
    ({"how": "expired", "at": "2027-03-01T00:05:00Z", "tx": "a\nb"}, False),
    ({"how": "expired", "at": "2027-03-01T00:05:00Z", "why": "x"}, False),
    ("expired", False),
], ids=["expired", "already-off", "retired", "bad-how", "no-how", "bad-at", "no-at", "bad-read-back",
        "two-line-tx", "extra-field", "not-an-object"])
def test_read_term_refuses_an_ended_term_whose_ended_does_not_say_how_and_when(ended, ok):
    t = {**_term(), "status": "ended", "version": 2, "ended": ended}
    assert (st.read_term(st.term_bytes(t)) is not None) is ok
    assert (st.ended_refusal(t) is None) is ok


def test_only_an_ended_term_carries_ended():
    t = {**_term(), "ended": {"how": "expired", "at": "2027-03-01T00:05:00Z"}}
    assert st.read_term(st.term_bytes(t)) is None
