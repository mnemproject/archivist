"""An agent's inbox processor record (agent-inbox-processors design §3 and §4, row P-A): the `inbox_processor`
book-local type at `/agent/inbox-processor.yobj`, its self-chosen name through the machine-nickname validator, and
the wallet lists. Pure, but for one real book (the chain double) proving strict validation against the type doc."""
import pytest

from content import inbox_processor as ip
from content.archiver import Archiver
from content.crypto import generate_key
from content.databook import Databook
from content.nickname import NicknameError
from content.store import ContentStore, LocalDirBackend

from test_databook import ChainedMnembook

A = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
A_HEX = "0xd43593c715fdd31c61141abd04a99fd6822c8558854ccde39a5684e7a56da27d"
B = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
C = "5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y"
T0 = "2026-12-11T09:00:00Z"


def _proc(**over):
    kw = dict(agent=A, set_by="person@room", updated_at=T0, name="kavalan", enabled=True, push=True)
    kw.update(over)
    return ip.build_processor(**kw)


def test_the_record_has_the_fields_the_design_names_and_reads_back():
    doc = _proc(scans=[B], scanned_by=[C], last_run={"at": T0, "counts": {"tasks": 3, "applied": 1}})
    assert ip.INBOX_PROCESSOR_PATH == "/agent/inbox-processor.yobj"
    assert doc["ytype"] == ip.INBOX_PROCESSOR_YTYPE and doc["processor_name"] == "kavalan"
    assert (doc["enabled"], doc["every_hours"], doc["push"], doc["may_act_for"]) == (True, 2, True, [])
    assert doc["scans"] == [B] and doc["scanned_by"] == [C] and doc["last_run"]["counts"] == {"applied": 1,
                                                                                               "tasks": 3}
    assert set(doc) - {"ytype", "ytype_label", "name", "label", "description", "uuid", "graph"} <= set(
        ip.INBOX_PROCESSOR_LOCAL_TYPE["schema"]["properties"])
    assert ip.read_processor(doc, agent=A) == doc
    assert ip.read_processor(doc, agent=A_HEX) == doc                     # one key, two spellings
    assert ip.read_processor(doc, agent=B) is None                         # another agent's record
    assert ip.processor_uuid(A) == ip.processor_uuid(A_HEX) == doc["uuid"]


def test_left_out_push_and_enabled_are_off_never_the_persons_consent():
    """`push` is the person's standing instruction (§5): a caller that does not pass it records no consent, and a
    record built with nothing but the required fields is disabled (P-E's seed)."""
    doc = ip.build_processor(agent=A, set_by="person@room", updated_at=T0)
    assert doc["push"] is False and doc["enabled"] is False
    assert ip.read_processor(doc) == doc


def test_the_wallet_cap_is_checked_before_the_list_is_walked():
    def endless():
        while True:
            yield "not checked"
    with pytest.raises(ValueError, match="at most 64"):
        _proc(scans=endless())


def test_an_old_name_in_history_reads_even_if_todays_rules_would_refuse_it():
    doc = _proc(history=[{"name": "a", "renamed_at": T0}, {"name": "old name‮", "renamed_at": T0}])
    assert [h["name"] for h in ip.read_processor(doc)["history"]] == ["a", "old name‮"]
    for bad in ("", "x" * 129, "two\nlines", 7):
        with pytest.raises(ValueError, match="history name"):
            _proc(history=[{"name": bad, "renamed_at": T0}])


def test_an_unnamed_processor_is_allowed_until_its_agent_names_it():
    doc = _proc(name=None, enabled=False)
    assert "processor_name" not in doc and doc["label"] == "inbox processor (unnamed)"
    assert ip.read_processor(doc) == doc


@pytest.mark.parametrize("bad", [
    "x",                       # too short
    "a" * 33,                  # too long
    " kavalan",                # leading space
    "kava  lan",               # double space
    "kava‮lan",           # bidi override
    "kava​lan",           # zero-width space
    "kava\nlan",               # control
    "́kavalan",           # starts with a combining mark
    "kavalan/inbox",           # a path separator
    "kavalan!",                # punctuation outside - _ .
    "---",                     # no letter or digit
    7,
])
def test_bad_names_are_refused_by_the_nickname_validator(bad):
    with pytest.raises(NicknameError):
        _proc(name=bad)


def test_good_names_include_other_scripts_and_are_normalised():
    assert _proc(name="காவலன்")["processor_name"] == "காவலன்"
    assert _proc(name="ｋａｖａｌａｎ-2")["processor_name"] == "kavalan-2"          # NFKC


def test_a_name_is_unique_among_one_persons_processors_folded():
    with pytest.raises(NicknameError, match="another processor"):
        ip.check_unique_name("Kavalan", ["kavalan"])
    with pytest.raises(NicknameError, match="another processor"):
        ip.check_unique_name("kаvalan", ["kavalan"])                # Cyrillic а
    assert ip.check_unique_name("kavalan", ["inbox-two", None, ""]) == "kavalan"


def test_a_rename_keeps_the_old_name_in_history():
    doc = ip.renamed(_proc(), "kavalan-2", at="2026-12-12T00:00:00Z", others=["other"])
    assert doc["processor_name"] == "kavalan-2" and doc["updated_at"] == "2026-12-12T00:00:00Z"
    assert doc["history"] == [{"name": "kavalan", "renamed_at": "2026-12-12T00:00:00Z"}]
    assert ip.read_processor(doc) == doc
    with pytest.raises(NicknameError):
        ip.renamed(doc, "x", at=T0)


@pytest.mark.parametrize("over, says", [
    ({"scans": [A]}, "own address"),
    ({"scanned_by": [A_HEX]}, "own address"),
    ({"may_act_for": [B, B]}, "twice"),
    ({"scans": ["5NotAnAddress"]}, "chain address"),
    ({"agent": "someone"}, "chain address"),
    ({"every_hours": 0}, "every_hours"),
    ({"every_hours": 25}, "every_hours"),
    ({"every_hours": True}, "every_hours"),
    ({"push": "yes"}, "true or false"),
    ({"set_by": ""}, "set_by"),
    ({"last_run": {"at": T0, "counts": {"Subject Line": 1}}}, "counter"),
    ({"last_run": {"at": T0, "counts": {"tasks": -1}}}, "count"),
    ({"last_run": {"at": T0, "text": "hello"}}, "exactly"),
])
def test_bad_fields_are_refused(over, says):
    with pytest.raises(ValueError, match=says):
        _proc(**over)


def test_the_record_validates_strictly_in_the_agents_principal_book(tmp_path):
    chain = ChainedMnembook()
    book = Databook(Archiver(ContentStore(LocalDirBackend(str(tmp_path))), chain), channel_id=12,
                    book_uuid="PRINCIPAL", key=generate_key())
    book.define_type(ip.INBOX_PROCESSOR_LOCAL_TYPE, signer="s")
    doc = _proc(scans=[B], may_act_for=[C], last_run={"at": T0, "counts": {"tasks": 2}},
                history=[{"name": "old-name", "renamed_at": T0}])
    book.file_record(dict(doc), ip.INBOX_PROCESSOR_PATH, signer="s")
    book.anchor(signer="s", committed_at=T0)
    stored = book.read_record(ip.INBOX_PROCESSOR_PATH)
    assert stored["ytype_version"] == "1.0.0" and ip.read_processor(stored, agent=A) is not None
    with pytest.raises(Exception):
        book.file_record({**doc, "content": "x"}, ip.INBOX_PROCESSOR_PATH, signer="s")
