"""D3 (docs/organization-build-plan.md): a held message waits in the custodian's request inbox as a
`deliver_message`. Approving it RELEASES the message through the post office drain (which re-checks it before it
files) and records the request; declining it DROPS the message. Only a request the POST OFFICE filed, and whose
filing is proven, is acted on; a release that is refused leaves the request open."""
from types import SimpleNamespace

import pytest

from arann import toolbox as tb

POSTOFFICE = "5C"
HELD = "3b1f0e2a-7c4d-5e6f-8a9b-0c1d2e3f4a5b"
REQ = {"uuid": "aaaa1111-2222-4333-8444-555566667777", "kind": "deliver_message", "requester": POSTOFFICE,
       "target": "5Person", "created_at": "2026-12-07T10:00:00Z", "status": "pending",
       "params": {"held_id": HELD, "held_sha256": "a" * 64, "recipient": "5Person", "sender": "5Agent",
                  "lane": "agent"}}


class Book:
    book_uuid = "req-book"

    def __init__(self, reqs):
        self.reqs, self.updates = list(reqs), []

    def list_requests(self, status=None):
        return [r for r in self.reqs if status is None or r.get("status") == status]

    def update_request_status(self, uuid, status, *, created_at, signer, committed_at, result=None, expect_status=None):
        self.updates.append((uuid, status, signer, result))


class PostOffice:
    def __init__(self, answer=None, refuse=None):
        self.answer, self.refuse, self.released, self.dropped = answer or {"status": "delivered"}, refuse, [], []

    def release_held(self, held_id, *, request, auto=False):
        self.released.append((held_id, request["uuid"], auto))
        if self.refuse:
            raise ValueError(self.refuse)
        return dict(self.answer)

    def drop_held(self, held_id, *, request, reason=""):
        self.dropped.append((held_id, request["uuid"], reason))
        return {"status": "dropped"}


def _requests(tmp_path, book, post, *, bind=None, releaser="default"):
    def seams(ctx, b):
        return {"bind": bind or (lambda r: r["requester"]), "key": None, "response": None}
    return tb.Requests(request_book="req-book", request_channel=4, custodian=POSTOFFICE, inventory_book="inv",
                       inventory_channel=3, keyring_path="", state_dir=str(tmp_path / "toolbox"),
                       now=lambda: "2026-12-07T11:00:00Z", build=lambda ctx: (book, None),
                       routed=lambda: {r["uuid"]: "not auto-delivered" for r in book.reqs}, seams=seams,
                       releaser=(lambda ctx: post) if releaser == "default" else releaser)


CTX = SimpleNamespace(signer="custodian-wallet")


def test_a_held_message_is_listed_as_approvable(tmp_path):
    rows = _requests(tmp_path, Book([REQ]), PostOffice()).requests(CTX, {})["requests"]
    assert [(r["kind"], r["approvable"], r["waits_for_you"]) for r in rows] == [("deliver_message", True, True)]


def test_approving_releases_it_and_records_done(tmp_path):
    book, post = Book([REQ]), PostOffice()
    out = _requests(tmp_path, book, post).approve_request(CTX, {"uuid": REQ["uuid"], "digest": tb.ask_digest(REQ)})
    assert out["status"] == "done" and post.released == [(HELD, REQ["uuid"], False)]   # a human approval
    assert book.updates == [(REQ["uuid"], "done", "custodian-wallet", {"held_id": HELD, "outcome": "delivered"})]


def test_a_release_the_policy_now_cancels_records_rejected(tmp_path):
    book, post = Book([REQ]), PostOffice({"status": "dropped", "reason": "deny 5Agent"})
    out = _requests(tmp_path, book, post).approve_request(CTX, {"uuid": REQ["uuid"]})
    assert out["status"] == "rejected" and book.updates[0][1] == "rejected"


def test_a_refused_release_leaves_the_request_open(tmp_path):
    book, post = Book([REQ]), PostOffice(refuse="the held message's bytes do not match the request's sha256")
    with pytest.raises(ValueError, match="sha256"):
        _requests(tmp_path, book, post).approve_request(CTX, {"uuid": REQ["uuid"]})
    assert book.updates == []


def test_a_deliver_message_not_filed_by_the_post_office_is_never_released(tmp_path):
    forged = {**REQ, "requester": "5Mallory"}
    book, post = Book([forged]), PostOffice()
    with pytest.raises(ValueError, match="not filed by the post office"):
        _requests(tmp_path, book, post).approve_request(CTX, {"uuid": REQ["uuid"]})
    assert post.released == [] and book.updates == []


def test_an_unproven_filing_is_never_released(tmp_path):
    def unbound(r):
        raise RuntimeError("the filing commit was signed by another actant")
    book, post = Book([REQ]), PostOffice()
    with pytest.raises(ValueError, match="cannot be shown"):
        _requests(tmp_path, book, post, bind=unbound).approve_request(CTX, {"uuid": REQ["uuid"]})
    assert post.released == []


def test_no_post_office_wired_releases_nothing(tmp_path):
    book = Book([REQ])
    with pytest.raises(ValueError, match="not wired"):
        _requests(tmp_path, book, None, releaser=None).approve_request(CTX, {"uuid": REQ["uuid"]})
    assert book.updates == []


def test_declining_drops_the_held_message(tmp_path):
    book, post = Book([REQ]), PostOffice()
    out = _requests(tmp_path, book, post).reject_request(CTX, {"uuid": REQ["uuid"], "response": "spam"})
    assert out["status"] == "rejected" and out["message"] == {"status": "dropped"}
    assert post.dropped == [(HELD, REQ["uuid"], "spam")] and post.released == []


def test_declining_with_no_post_office_wired_is_refused(tmp_path):
    book = Book([REQ])
    with pytest.raises(ValueError, match="not wired"):
        _requests(tmp_path, book, None, releaser=None).reject_request(CTX, {"uuid": REQ["uuid"], "response": "no"})


# ---- gate M3: declining drops ONLY what the post office provably filed ------------------------------------

def test_declining_a_staged_copy_closes_it_and_never_drops_the_genuine_message(tmp_path):
    """An actant stages a copy of a real request, naming the post office: its filing is not proven, so declining
    the copy answers it and touches no held message."""
    copy = {**REQ, "uuid": "bbbb1111-2222-4333-8444-555566667777"}

    def bind(r):
        if r["uuid"] == copy["uuid"]:
            raise RuntimeError("the filing commit was signed by another actant")
        return r["requester"]
    book, post = Book([REQ, copy]), PostOffice()
    out = _requests(tmp_path, book, post, bind=bind).reject_request(CTX, {"uuid": copy["uuid"], "response": "junk"})
    assert out["status"] == "rejected" and out["message"]["status"] == "not_dropped"
    assert post.dropped == []


def test_declining_a_request_not_filed_by_the_post_office_closes_it_without_dropping(tmp_path):
    forged = {**REQ, "requester": "5SomeActant"}
    book, post = Book([forged]), PostOffice()
    out = _requests(tmp_path, book, post).reject_request(CTX, {"uuid": REQ["uuid"], "response": "junk",
                                                                "status": "closed"})
    assert out["status"] == "closed" and out["message"]["status"] == "not_dropped" and post.dropped == []


def test_declining_when_the_drain_refuses_the_drop_still_answers(tmp_path):
    class Refusing(PostOffice):
        def drop_held(self, held_id, *, request, reason=""):
            raise ValueError("the held message's bytes do not match the request's sha256: not dropped")
    book = Book([REQ])
    out = _requests(tmp_path, book, Refusing()).reject_request(CTX, {"uuid": REQ["uuid"], "response": "no"})
    assert out["status"] == "rejected" and "sha256" in out["message"]["why"]
