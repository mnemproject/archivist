"""Regression tests from the independent verification's PoC (restore-lane review, round 2, item 3).

A custodian's later `rejected` could be undone by re-anchoring an EARLIER custodian-written status, either by
linking a new commit past the decline or by re-using the custodian's old commit as the head. The writer proof
(`check_status_writer`) cannot tell (each commit names its own predecessor; that residual is stated in the
code), so the PoC kept passing. These tests drive the REAL `RestoreLane` drain with that proof over the PoC's
commit chains, and assert the REFUSAL: once the lane has acted on the decline, its local ledger never lets a
different status act again.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "services", "autoapprover"))

import pytest  # noqa: E402

from autoapprover.requester_binding import check_status_writer  # noqa: E402
from autoapprover.restores import InMemoryRestoreLedger, RestoreLane  # noqa: E402
from content.restorepackets import parse_ts, restore_uuid  # noqa: E402
from test_autoapprover_restore_status import (ATTACKER, CUST, PATH, REQ_BOOK, _commit, _Store,  # noqa: E402
                                              _verify)

DEP = "berlin-archive"
GENESIS = "0xgenesis"
ADDR = "5DriveSeat"
NONCE = "nonce-0000000000001"
UUID = restore_uuid(DEP, ADDR, NONCE)
RECEIVED = "2026-11-20T10:00:05Z"


def _restore():
    return {"uuid": UUID, "deployment": DEP, "address": ADDR, "genesis": GENESIS,
            "created_at": "2026-11-20T10:00:00Z", "nonce": NONCE, "received_at": RECEIVED,
            "signature": "00" * 64, "status": "pending"}


def _record(status):
    return {"uuid": UUID, "kind": "restore", "requester": ADDR, "target": ADDR, "created_at": RECEIVED,
            "status": status, "params": {"intake_uuid": UUID, "nonce": NONCE,
                                         "signed_at": "2026-11-20T10:00:00Z", "signature": "00" * 64}}


class _Chain:
    @staticmethod
    def genesis_hash():
        return GENESIS


class _Intake:
    def __init__(self):
        self.answers = []

    def list_pending_restores(self, _dep):
        return [_restore()]                                # the intake slot is still open (a failed post)

    def respond_restore(self, _dep, join_response):
        self.answers.append(join_response["status"])


class _World:
    """The request book as the lane sees it: the CURRENT leaf, and the chain head the writer proof walks."""

    def __init__(self):
        self.store = _Store()
        self.leaf = None
        self.head = None

    def get_request(self, uuid, *, created_at):
        return dict(self.leaf) if self.leaf and uuid == UUID else None

    def status_writer(self, record):
        kuri = f"k-{self.leaf['status']}"
        return check_status_writer(record, path=PATH, kuri=kuri, book=REQ_BOOK, head=self.head,
                                   store=self.store, read_leaf=lambda _p, _k: dict(self.leaf), verify=_verify)


def _lane(world, intake, fulfilled):
    return RestoreLane(intake=intake, request_book=world, chain=_Chain(), stack=None,
                       deployment={"deployment_name": DEP}, signer=CUST, verify=lambda *a: True,
                       now=lambda: parse_ts(RECEIVED) + 60, fulfil=lambda **kw: fulfilled.append(kw) or {},
                       status_writer=world.status_writer, trusted_status_writers={CUST.ss58_address},
                       ledger=InMemoryRestoreLedger())


def _declined_world():
    w = _World()
    c0 = _commit(w.store, "c0", seq=0, prev=None, docs=[{"path": PATH, "kuri": "k-pending", "change": "added"}])
    c1 = _commit(w.store, "c1", seq=1, prev=c0, docs=[{"path": PATH, "kuri": "k-in_progress",
                                                       "change": "modified"}])
    c2 = _commit(w.store, "c2", seq=2, prev=c1, docs=[{"path": PATH, "kuri": "k-rejected", "change": "modified"}])
    w.leaf, w.head = _record("rejected"), c2
    return w, c1


@pytest.mark.parametrize("how", ["link_past_the_decline", "reuse_the_old_head"])
def test_poc_a_rolled_back_decline_is_never_acted_on(how):
    world, c1 = _declined_world()
    intake, fulfilled = _Intake(), []
    lane = _lane(world, intake, fulfilled)
    assert lane.drain()["errors"] == [] and intake.answers == ["rejected"]     # the decline is answered: final
    # the attacker re-stages the custodian's own earlier `in_progress` bytes…
    world.leaf = _record("in_progress")
    if how == "link_past_the_decline":                     # …and anchors a commit that links past c2
        world.head = _commit(world.store, "c3", seq=3, prev=c1, docs=[], signer=ATTACKER)
    else:                                                  # …or re-anchors the custodian's old commit as head
        world.head = c1
    assert world.status_writer(world.leaf) == CUST.ss58_address    # the writer proof alone still passes
    out = lane.drain()
    assert out["errors"] == [{"uuid": UUID, "error": "restore: StatusUnproven"}]
    assert fulfilled == [] and intake.answers == ["rejected"]        # nothing fulfilled, nothing new answered
