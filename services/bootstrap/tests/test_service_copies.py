"""Service copies go to every actant (docs/namespaces-and-services-design.md §4, PR 2).

Over real `content.Databook`s, one principal book per person: a service's copy lands, sealed to each one's own key,
in the principal book of every actant of its code book and of the namespaces above it — never a listener, never
the custodian — and a later delivery (a stop) supersedes each copy in place. A seat's catch-up delivers the current
state of the services under it to that actant alone.
"""
import json

from bootstrap.correspondence_delivery import (DeploymentDeliverer, actants_over, channel_lineage)
from content.archiver import Archiver
from content.correspondence import deployment_path, open_deployment_leaf
from content.databook import Databook
from content.keywrap import generate_recipient_keypair
from content.store import ContentStore, LocalDirBackend

from test_correspondence_delivery import NOW, _ChainedMnembook, _principal, _verify

KEY = b"k" * 32
CUSTODIAN = "5Custodian"
OWNER, ALICE, BOB, CAROL, DAVE = "5Owner", "5Alice", "5Bob", "5Carol", "5Dave"
PUUID = "9f2b1c30-0000-5000-8000-000000000001"
CODE_BOOK = "edab4a74-8438-5144-bd8a-39893a1fddaf"
ACME, WEBSITE, CODE = 40, 41, 52          # /acme > /acme/website > the code book's channel
PC = {OWNER: 10, ALICE: 11, BOB: 12, CAROL: 13, DAVE: 14, CUSTODIAN: 15}


class _ManyMnembook(_ChainedMnembook):
    """The chain fake with per-channel roots, a parent tree and seats, so each principal book is its own channel."""

    def __init__(self):
        super().__init__(dict(PC))
        self._roots, self._heads, self._sizes = {}, {}, {}
        self.parents = {CODE: WEBSITE, WEBSITE: ACME}
        self.actants = {ACME: [ALICE], WEBSITE: [BOB], CODE: [CUSTODIAN]}
        self.listeners = {WEBSITE: [CAROL]}

    def channel_custodian_metadata(self, ch):
        return self._roots.get(ch)

    def channel_commit_head(self, ch):
        return self._heads.get(ch)

    def channel_commit_size(self, ch):
        return self._sizes.get(ch, 0)

    def update_custodian_metadata(self, ch, *, from_kuri, to_kuri, commit_kuri, commit_receipt=None,
                                  commit_size=0, release_lock=False, signer=None):
        assert from_kuri == (self._roots.get(ch) or ""), "stale CAS base"
        self._roots[ch], self._heads[ch], self._sizes[ch] = to_kuri, commit_kuri, commit_size
        if release_lock:
            self.locked = None

    def channel_parent(self, ch):
        return self.parents.get(ch)

    def channel_actants(self, ch):
        return list(self.actants.get(ch, []))


class _Many:
    def __init__(self, tmp_path, people):
        self.mnembook = _ManyMnembook()
        store = ContentStore(LocalDirBackend(str(tmp_path)))
        self._archiver = Archiver(store, self.mnembook)
        self.keys, self.books = {}, {}
        for who, enc_pub in people.items():
            book = Databook(self._archiver, channel_id=PC[who], book_uuid=f"book-{who}", key=KEY)
            book._tree.file("/principals/self.yobj",
                            json.dumps(_principal(enc_pub.hex(), address=who), sort_keys=True).encode(),
                            key=KEY, signer="s", ytype="/ytypes/principal/")
            book.anchor(signer="s", committed_at=NOW)
            self.books[PC[who]] = book

    def key_for(self, book_uuid):
        return KEY

    def conversation_book(self, book_uuid, channel_id, *, key=None):
        return self.books[channel_id]

    def copy_of(self, who, privs, *, service=None):
        path = deployment_path(PUUID, CODE_BOOK, service)
        book = self.books[PC[who]]
        if not book.has_path(path):
            return None
        return open_deployment_leaf(json.loads(book.read_public(path)), privs[who])


def _service(**over):
    rec = {"ytype": "/ytypes/cloudrun_service/", "uuid": "svc-1", "owner": OWNER, "service_kind": "app",
           "provider_ref": "projects/p/services/site", "endpoint": "https://site.a.run.app", "status": "running",
           "ingress": "public", "project_uuid": PUUID, "code_book": CODE_BOOK, "code_channel": CODE,
           "deployed_at": "2026-12-08T10:00:00Z"}
    rec.update(over)
    return rec


def _world(tmp_path):
    keys = {w: generate_recipient_keypair() for w in PC}
    privs = {w: k[0] for w, k in keys.items()}
    stack = _Many(tmp_path, {w: k[1] for w, k in keys.items()})
    return DeploymentDeliverer(stack, "custodian-signer", verify=_verify, custodian=CUSTODIAN), stack, privs


def test_the_lineage_and_the_actants_over_a_code_book(tmp_path):
    _d, stack, _p = _world(tmp_path)
    assert channel_lineage(stack.mnembook, CODE) == [CODE, WEBSITE, ACME]
    assert actants_over(stack.mnembook, CODE) == [CUSTODIAN, BOB, ALICE]           # a listener is never in it
    assert actants_over(stack.mnembook, CODE, exclude={CUSTODIAN}) == [BOB, ALICE]
    stack.mnembook.parents[ACME] = CODE                                             # a loop ends the walk
    assert channel_lineage(stack.mnembook, CODE) == [CODE, WEBSITE, ACME]


def test_a_stop_redelivers_to_two_actants_and_the_owner_and_never_a_listener(tmp_path):
    d, stack, privs = _world(tmp_path)
    assert d.try_deliver(_service()) is True
    for who in (OWNER, ALICE, BOB):
        assert stack.copy_of(who, privs)["status"] == "running"
    for who in (CAROL, DAVE, CUSTODIAN):                  # a listener, a stranger, the custodian itself
        assert stack.copy_of(who, privs) is None

    assert d.try_deliver(_service(status="idle")) is True                           # the stop
    for who in (OWNER, ALICE, BOB):
        assert stack.copy_of(who, privs)["status"] == "idle"                         # superseded in place
    assert stack.copy_of(CAROL, privs) is None


def test_a_named_service_lands_at_its_own_path_for_every_actant(tmp_path):
    d, stack, privs = _world(tmp_path)
    assert d.try_deliver(_service(service="api")) is True
    assert stack.copy_of(ALICE, privs, service="api")["endpoint"] == "https://site.a.run.app"
    assert stack.copy_of(ALICE, privs) is None


def test_one_actant_who_cannot_be_reached_never_stops_the_others_or_the_owners_answer(tmp_path):
    d, stack, privs = _world(tmp_path)
    del stack.mnembook._pc[BOB]                           # Bob has no principal book on chain
    assert d.try_deliver(_service()) is True
    assert stack.copy_of(ALICE, privs) is not None and stack.copy_of(BOB, privs) is None
    del stack.mnembook._pc[OWNER]
    assert d.try_deliver(_service()) is False             # the owner's copy is the deploy's own `delivered`


def test_a_record_with_no_code_channel_goes_to_its_owner_alone(tmp_path):
    d, stack, privs = _world(tmp_path)
    assert d.try_deliver(_service(code_channel=None)) is True
    assert stack.copy_of(OWNER, privs) is not None and stack.copy_of(ALICE, privs) is None


def test_catch_up_hands_a_new_actant_the_current_state_and_a_listener_nothing(tmp_path):
    d, stack, privs = _world(tmp_path)
    records = [_service(status="idle"), _service(code_book="other", code_channel=99, uuid="x"),
               _service(service="api", status="retired")]
    # Dave is seated as an actant of /acme/website: the services below it are delivered to him alone
    stack.mnembook.actants[WEBSITE].append(DAVE)
    out = d.catch_up(DAVE, records, channel=WEBSITE)
    assert out == {"delivered": 1, "deferred": 0}                       # not the unrelated one, not the retired one
    assert stack.copy_of(DAVE, privs)["status"] == "idle"
    assert stack.copy_of(ALICE, privs) is None                          # nobody else was touched
    # a listener asks for the same book and gets nothing
    assert d.catch_up(CAROL, records, channel=WEBSITE) == {"delivered": 0, "deferred": 0}
    assert stack.copy_of(CAROL, privs) is None


def test_catch_up_by_the_book_a_key_was_just_delivered_for(tmp_path, monkeypatch):
    import content.book_id as bid
    monkeypatch.setattr(bid, "book_uuid", lambda genesis, ch: f"uuid-of-{ch}")
    d, stack, privs = _world(tmp_path)
    stack.mnembook.actants[CODE].append(DAVE)
    assert d.catch_up(DAVE, [_service()], book_uuid=f"uuid-of-{CODE}") == {"delivered": 1, "deferred": 0}
    assert d.catch_up(DAVE, [_service()], book_uuid="uuid-of-77") == {"delivered": 0, "deferred": 0}
    stack.mnembook.actants[CODE].remove(DAVE)                              # the seat is gone: nothing more
    assert d.catch_up(DAVE, [_service(uuid="y")], book_uuid=f"uuid-of-{CODE}") == {"delivered": 0, "deferred": 0}


def _with_memory(tmp_path):
    keys = {w: generate_recipient_keypair() for w in PC}
    privs = {w: k[0] for w, k in keys.items()}
    stack = _Many(tmp_path / "store", {w: k[1] for w, k in keys.items()})
    d = DeploymentDeliverer(stack, "custodian-signer", verify=_verify, custodian=CUSTODIAN,
                            memory_path=str(tmp_path / "memory.json"))
    return d, stack, privs


def _head(stack, who):
    return stack.mnembook.channel_commit_head(PC[who])


def test_an_unchanged_copy_is_not_filed_again_and_a_changed_one_is_filed_once(tmp_path):
    (tmp_path / "store").mkdir()
    d, stack, privs = _with_memory(tmp_path)
    stack.mnembook.actants[WEBSITE].append(DAVE)
    rec = _service(status="idle")
    assert d.catch_up(DAVE, [rec], channel=WEBSITE) == {"delivered": 1, "deferred": 0}
    seated = _head(stack, DAVE)
    # a repeat key delivery for the same book: nothing is written to their principal book
    assert d.catch_up(DAVE, [rec], channel=WEBSITE) == {"delivered": 1, "deferred": 0}
    assert _head(stack, DAVE) == seated
    # a change files exactly once, and then is current again
    changed = _service(status="running")
    assert d.catch_up(DAVE, [changed], channel=WEBSITE)["delivered"] == 1
    after = _head(stack, DAVE)
    assert after != seated and stack.copy_of(DAVE, privs)["status"] == "running"
    assert d.catch_up(DAVE, [changed], channel=WEBSITE)["delivered"] == 1 and _head(stack, DAVE) == after
    # the same state fanned out to everyone files nothing new for those who already hold it
    d.try_deliver(changed)
    heads = {w: _head(stack, w) for w in (OWNER, ALICE, BOB)}
    d.try_deliver(changed)
    assert {w: _head(stack, w) for w in (OWNER, ALICE, BOB)} == heads


def test_a_copy_that_is_gone_from_their_book_is_filed_again(tmp_path):
    (tmp_path / "store").mkdir()
    d, stack, privs = _with_memory(tmp_path)
    rec = _service()
    assert d.try_deliver(rec) is True
    book = stack.books[PC[ALICE]]
    book.unfile_records([deployment_path(PUUID, CODE_BOOK)])
    book.anchor(signer="s", committed_at=NOW)
    assert stack.copy_of(ALICE, privs) is None
    d.try_deliver(rec)
    assert stack.copy_of(ALICE, privs)["status"] == "running"


def test_one_unreachable_actant_of_two_is_reported_logged_and_retried_by_the_next_catch_up(tmp_path, caplog):
    (tmp_path / "store").mkdir()
    d, stack, privs = _with_memory(tmp_path)
    rec = _service()
    saved = stack.mnembook._pc.pop(BOB)                    # Bob's principal book cannot be found
    with caplog.at_level("WARNING"):
        out = d.deliver_all(rec)
    assert out["owner"] is True and set(out["delivered"]) == {OWNER, ALICE}
    assert list(out["failed"]) == [BOB] and "principal book" in out["failed"][BOB]
    assert BOB in caplog.text and "retried" in caplog.text
    assert "running" not in caplog.text and "a.run.app" not in caplog.text      # never a fact of the service
    assert stack.copy_of(ALICE, privs) is not None and stack.copy_of(BOB, privs) is None
    # Bob's book is back: a catch-up for him (his next key request) delivers it; Alice's is untouched
    stack.mnembook._pc[BOB] = saved
    alice = _head(stack, ALICE)
    assert d.catch_up(BOB, [rec], channel=WEBSITE) == {"delivered": 1, "deferred": 0}
    assert stack.copy_of(BOB, privs)["status"] == "running" and _head(stack, ALICE) == alice
    assert d.deliver_all(rec)["failed"] == {}
