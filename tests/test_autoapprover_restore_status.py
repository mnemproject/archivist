"""Who wrote a request's STATUS — the proof the restore lane needs before it acts on a recorded decision
(review finding B on the restore lane, `autoapprover.requester_binding.check_status_writer`).

The restore drain answers a record whose status says `done` / `in_progress` (approved) or `rejected`. Any seated
actant can re-stage a request leaf on the kilai lane, so the status alone proves nothing. Over a REAL request
book on the fake chain, with real sr25519 commit signatures:

  - a status the custodian wrote (filing, then `update_request_status`) is attributed to the custodian;
  - the same leaf re-staged as `done` by another actant through kilai is attributed to THAT actant;
  - a leaf whose latest recorded commit does not write it at its current kuri, an unsigned commit, a commit
    written to another book, a record that is not the leaf, and a book with no head all fail closed;
  - and (the review's test gap) a restore record the loop files itself binds under the REAL requester binding.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "services", "autoapprover"))

import pytest  # noqa: E402

from autoapprover.requester_binding import BookStatusWriter, StatusUnproven, check_status_writer  # noqa: E402
from content.commit import build_commit  # noqa: E402
from content.tree import canonical_json  # noqa: E402
from physical.requests import build_request, shard_path  # noqa: E402
from test_autoapprover_requester_binding import (ATTACKER, CUST, REQ_BOOK, T1, T2, T3, VICTIM,  # noqa: E402
                                                 _verify, _World)


@pytest.fixture
def world(tmp_path):
    return _World(tmp_path)


def _current(world, uuid):
    (rec,) = [r for r in world.reqbook.list_requests() if r["uuid"] == uuid]
    return rec


def _writer(world):
    return BookStatusWriter(world.reqbook, verify=_verify)


def test_the_custodians_own_status_is_attributed_to_the_custodian(world):
    req = build_request("grant_read", "SOMEBOOK", VICTIM, created_at=T2)
    world.reqbook.file_request(req, signer=CUST, committed_at=T2)
    assert _writer(world)(_current(world, req["uuid"])) == CUST.ss58_address
    world.reqbook.update_request_status(req["uuid"], "done", created_at=T2, signer=CUST, committed_at=T3)
    rec = _current(world, req["uuid"])
    assert rec["status"] == "done" and _writer(world)(rec) == CUST.ss58_address


def test_a_status_re_staged_by_another_actant_is_attributed_to_them(world):
    # the review's scenario: routed (pending) by the custodian, then re-staged as `done` by any actant
    req = build_request("grant_read", "SOMEBOOK", VICTIM, created_at=T2)
    world.reqbook.file_request(req, signer=CUST, committed_at=T2)
    world.reqbook.update_request_status(req["uuid"], "rejected", created_at=T2, signer=CUST, committed_at=T2)
    forged = {**_current(world, req["uuid"]), "status": "done"}
    world.file_via_kilai(ATTACKER, forged, at=T3)
    rec = _current(world, req["uuid"])
    assert rec["status"] == "done"
    assert _writer(world)(rec) == ATTACKER.ss58_address          # never the custodian


def test_a_record_that_is_not_the_leaf_is_refused(world):
    req = build_request("grant_read", "SOMEBOOK", VICTIM, created_at=T2)
    world.reqbook.file_request(req, signer=CUST, committed_at=T2)
    with pytest.raises(StatusUnproven, match="not the leaf"):
        _writer(world)({**_current(world, req["uuid"]), "status": "done"})


def test_a_request_with_no_leaf_is_refused(world):
    with pytest.raises(StatusUnproven, match="no leaf"):
        _writer(world)({"uuid": "nobody", "created_at": T2})


# ---- the pure check, over hand-built commit chains ---------------------------------------------------------

PATH = "/requests/2026-11/26/u.yobj"


class _Store(dict):
    def get(self, k):
        return self[k]


def _commit(store, name, *, seq, prev, docs, signer=CUST, book=REQ_BOOK):
    c = build_commit(seq=seq, from_root=None, to_root=f"root-{name}", previous_commit_kuri=prev,
                     documents=docs, changed=[], committed_at=T1, book=book, signer=signer)
    store[name] = canonical_json(c).encode()
    return name


def _check(store, head, *, kuri="leaf-new", record=None):
    leaf = {"status": "done"}
    return check_status_writer(record if record is not None else leaf, path=PATH, kuri=kuri, book=REQ_BOOK,
                               head=head, store=store, read_leaf=lambda _p, _k: leaf, verify=_verify)


def test_the_newest_commit_that_wrote_the_leaf_names_the_writer():
    s = _Store()
    c0 = _commit(s, "c0", seq=0, prev=None, docs=[{"path": PATH, "kuri": "leaf-old", "change": "added"}])
    c1 = _commit(s, "c1", seq=1, prev=c0, docs=[{"path": PATH, "kuri": "leaf-new", "change": "modified"}])
    c2 = _commit(s, "c2", seq=2, prev=c1, docs=[{"path": "/elsewhere.yobj", "kuri": "x", "change": "added"}],
                 signer=ATTACKER)
    assert _check(s, c2) == CUST.ss58_address


def test_a_leaf_changed_by_a_commit_that_records_no_row_is_refused():
    # the forger's commit leaves no documents row: the newest RECORDED write is the custodian's, at another kuri
    s = _Store()
    c0 = _commit(s, "c0", seq=0, prev=None, docs=[{"path": PATH, "kuri": "leaf-custodian", "change": "added"}])
    c1 = _commit(s, "c1", seq=1, prev=c0, docs=[], signer=ATTACKER)
    with pytest.raises(StatusUnproven, match="changed outside a recorded commit"):
        _check(s, c1, kuri="leaf-forged")


def test_a_removed_row_does_not_vouch_for_a_leaf():
    s = _Store()
    c0 = _commit(s, "c0", seq=0, prev=None, docs=[{"path": PATH, "kuri": "leaf-new", "change": "removed"}])
    with pytest.raises(StatusUnproven):
        _check(s, c0)


def test_an_unsigned_commit_proves_nothing():
    s = _Store()
    c0 = _commit(s, "c0", seq=0, prev=None, docs=[{"path": PATH, "kuri": "leaf-new", "change": "added"}],
                 signer=None)
    with pytest.raises(StatusUnproven, match="not signed"):
        _check(s, c0)


def test_a_tampered_commit_proves_nothing():
    s = _Store()
    c0 = _commit(s, "c0", seq=0, prev=None, docs=[{"path": PATH, "kuri": "leaf-new", "change": "added"}])
    c = json.loads(s["c0"])
    c["signer"] = ATTACKER.ss58_address                     # claim someone else's commit
    s["c0"] = canonical_json(c).encode()
    with pytest.raises(StatusUnproven, match="not signed"):
        _check(s, c0)


def test_a_commit_written_to_another_book_proves_nothing():
    s = _Store()
    c0 = _commit(s, "c0", seq=0, prev=None, docs=[{"path": PATH, "kuri": "leaf-new", "change": "added"}],
                 book="ANOTHER-BOOK")
    with pytest.raises(StatusUnproven, match="not written to this book"):
        _check(s, c0)


def test_no_head_and_no_recorded_write_both_fail_closed():
    s = _Store()
    with pytest.raises(StatusUnproven, match="no commit head"):
        _check(s, None)
    c0 = _commit(s, "c0", seq=0, prev=None, docs=[{"path": "/other.yobj", "kuri": "x", "change": "added"}])
    with pytest.raises(StatusUnproven, match="no recorded commit"):
        _check(s, c0)


def test_a_record_that_differs_from_the_leaf_is_refused():
    s = _Store()
    c0 = _commit(s, "c0", seq=0, prev=None, docs=[{"path": PATH, "kuri": "leaf-new", "change": "added"}])
    with pytest.raises(StatusUnproven, match="not the leaf"):
        _check(s, c0, record={"status": "rejected"})


def test_a_restore_record_the_drain_files_binds_under_the_real_binding(world):
    # the review's test gap: the real BookRequesterBinding over a restore record the loop filed itself (the
    # custodian is a trusted filer; the record names the restoring address as requester). Fails safe if not.
    rec = build_request("restore", VICTIM, VICTIM, created_at=T2, uuid="r-0001",
                        params={"intake_uuid": "r-0001", "nonce": "nonce-0000000000001", "signed_at": T2,
                                "signature": "00" * 64})
    world.reqbook.file_request(rec, signer=CUST, committed_at=T2)
    assert world.binding()(world.pending("r-0001")) == CUST.ss58_address


@pytest.mark.parametrize("decide", ["approve", "decline"])
def test_a_console_decision_is_attributed_to_the_custodian(world, decide):
    # verification round 2, item 4: the console's request tools sign decisions with the toolbox context's
    # `signer` — the custodian's own key (governance: `book.update_request_status(..., signer=ctx.signer)` to
    # approve, `respond_to_request` → `book.file_request(answered, signer=ctx.signer)` to decline). That is the
    # loop's trusted decision-writer, so neither is StatusUnproven.
    from physical.requests import respond_to_request
    req = build_request("grant_read", "SOMEBOOK", VICTIM, created_at=T2)
    world.reqbook.file_request(req, signer=CUST, committed_at=T2)
    if decide == "approve":
        world.reqbook.update_request_status(req["uuid"], "done", created_at=T2, signer=CUST, committed_at=T3)
    else:
        answered = respond_to_request(_current(world, req["uuid"]), "no", at=T3, status="rejected")
        world.reqbook.file_request(answered, signer=CUST, committed_at=T3)
    rec = _current(world, req["uuid"])
    assert rec["status"] == ("done" if decide == "approve" else "rejected")
    assert _writer(world)(rec) == CUST.ss58_address
