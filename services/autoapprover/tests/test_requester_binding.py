"""The requester binding, offline: `check_requester_binding`'s refusals, and the Executor failing closed.

The end-to-end proof over the real kilai lane is the root `tests/test_autoapprover_requester_binding.py`.
Here every seam is a dict, so each refusal is pinned by itself and the Executor's wall is pinned for every
kind it auto-executes."""
import json

import pytest

from autoapprover.execute import SUPPORTED_KINDS, ExecStatus, Executor
from autoapprover.requester_binding import NotRecordedYet, RequesterUnbound, check_requester_binding
from autoapprover.state import InMemoryStateBook
from content.commit import commit_uuid

REQUESTER, ATTACKER, CUSTODIAN = "5Requester", "5Attacker", "5Custodian"
PATH = "/requests/2026-11/26/u1.yobj"
LEAF, LEAF2 = "blake3://leaf", "blake3://leaf2"
FILED, REFILED = "blake3://commit-filed", "blake3://commit-refiled"
BOOK = "REQBK"


def _verify(address, message, sig):
    return sig == f"sig-by-{address}"


def _commit(signer, *, path=PATH, kuri=LEAF, signed=True, change="added", book=BOOK, seq=7):
    c = {"uuid": commit_uuid(book, seq), "seq": seq, "signer": signer,
         "documents": [{"path": path, "kuri": kuri, "change": change}]}
    if signed:
        c["signature"] = f"sig-by-{signer}"
    return c


def _req(**over):
    return {"uuid": "u1", "kind": "grant_read", "target": "BOOK", "requester": REQUESTER,
            "created_at": "2026-11-26T10:00:00Z", "status": "pending", **over}


def _check(req, *, row, objects, leaves, trusted=(CUSTODIAN,), kuri=LEAF):
    return check_requester_binding(
        req, path=PATH, kuri=kuri, book=BOOK, index_row=lambda p: row,
        fetch_object=lambda k: json.dumps(objects[k]).encode(),
        read_leaf=lambda p, k: leaves[k], verify=_verify, trusted_filers=trusted)


def test_a_request_filed_by_its_requester_binds():
    req = _req()
    assert _check(req, row={"kuri": LEAF, "created_commit": FILED},
                  objects={FILED: _commit(REQUESTER)}, leaves={LEAF: req}) == REQUESTER


def test_a_request_filed_by_another_address_is_refused():
    req = _req()
    with pytest.raises(RequesterUnbound, match=f"filed by {ATTACKER}"):
        _check(req, row={"kuri": LEAF, "created_commit": FILED},
               objects={FILED: _commit(ATTACKER)}, leaves={LEAF: req})


@pytest.mark.parametrize("row", [None, {}, {"kuri": LEAF}, {"kuri": LEAF, "created_commit": ""}])
def test_a_request_the_index_does_not_know_yet_is_never_to_be_filed_again(row):
    """Nobody did anything wrong: still a refusal, and one that passes by itself."""
    with pytest.raises(NotRecordedYet, match="not recorded yet, try again") as said:
        _check(_req(), row=row, objects={}, leaves={LEAF: _req()})
    assert isinstance(said.value, RequesterUnbound) and said.value.not_yet and "re-file" not in str(said.value)
    with pytest.raises(RequesterUnbound) as other:
        _check(_req(), row={"kuri": LEAF, "created_commit": FILED}, objects={FILED: _commit(ATTACKER)}, leaves={LEAF: _req()})
    assert not other.value.not_yet


def test_a_trusted_filer_may_file_for_another():
    req = _req()
    assert _check(req, row={"kuri": LEAF, "created_commit": FILED},
                  objects={FILED: _commit(CUSTODIAN)}, leaves={LEAF: req}) == CUSTODIAN


def test_the_filing_commit_is_read_never_the_latest_one():
    """An attacker files; the custodian (trusted) re-files the same ask with a new status. The row's
    `changed_commit` is the custodian's; `created_commit` is the attacker's — and only that one counts."""
    filed, refiled = _req(), _req(status="in_progress")
    row = {"kuri": LEAF2, "created_commit": FILED, "changed_commit": REFILED}
    objects = {FILED: _commit(ATTACKER, kuri=LEAF), REFILED: _commit(CUSTODIAN, kuri=LEAF2)}
    with pytest.raises(RequesterUnbound, match=f"filed by {ATTACKER}"):
        _check(refiled, row=row, objects=objects, leaves={LEAF: filed, LEAF2: refiled}, kuri=LEAF2)


def test_a_stamp_re_pointed_at_a_trusted_RE_FILE_is_refused():
    """The laundering the index allows: any channel actant can rewrite the row's `created_commit`, so it is
    re-pointed at the custodian's own `routed` re-file of the forged leaf — trusted signer, same path, same
    ask. The signed row says `modified`: that commit did not FILE the path, so it binds nothing."""
    refiled = _req(status="routed")
    row = {"kuri": LEAF2, "created_commit": REFILED, "changed_commit": REFILED}
    objects = {REFILED: _commit(CUSTODIAN, kuri=LEAF2, change="modified")}
    with pytest.raises(RequesterUnbound, match="does not attest FILING"):
        _check(refiled, row=row, objects=objects, leaves={LEAF2: refiled}, kuri=LEAF2)


def test_a_commit_written_to_ANOTHER_book_is_refused():
    """A genuine, trusted filing of the same path in another book is not a filing in this one."""
    req = _req()
    with pytest.raises(RequesterUnbound, match="not written to this request book"):
        _check(req, row={"kuri": LEAF, "created_commit": FILED},
               objects={FILED: _commit(CUSTODIAN, book="OTHERBK")}, leaves={LEAF: req})
    with pytest.raises(RequesterUnbound, match="not written to this request book"):
        _check(req, row={"kuri": LEAF, "created_commit": FILED},
               objects={FILED: {**_commit(REQUESTER), "seq": None}}, leaves={LEAF: req})


def test_a_trusted_filer_s_added_leaf_that_was_not_pending_is_refused():
    """The race: an actant removes the path, then the custodian's re-file lands and records `added` — for a
    leaf already `routed`. A trusted key only FILES asks as pending, so that write is not a filing."""
    routed = _req(status="routed")
    with pytest.raises(RequesterUnbound, match="not 'pending'"):
        _check(routed, row={"kuri": LEAF, "created_commit": FILED},
               objects={FILED: _commit(CUSTODIAN)}, leaves={LEAF: routed})


def test_a_requester_s_own_filing_needs_no_pending_status():
    """The pending rule is for TRUSTED filers acting for another; a requester's own signed filing binds."""
    req = _req(status="in_progress")
    assert _check(req, row={"kuri": LEAF, "created_commit": FILED},
                  objects={FILED: _commit(REQUESTER)}, leaves={LEAF: req}) == REQUESTER


def test_an_ask_changed_after_filing_is_refused():
    filed, edited = _req(), _req(target="OTHERBOOK")
    with pytest.raises(RequesterUnbound, match="changed after filing"):
        _check(edited, row={"kuri": LEAF2, "created_commit": FILED},
               objects={FILED: _commit(REQUESTER, kuri=LEAF)}, leaves={LEAF: filed, LEAF2: edited}, kuri=LEAF2)


def test_bookkeeping_changes_after_filing_are_not_an_edited_ask():
    filed, advanced = _req(), _req(status="in_progress", routed_to="intelligence")
    assert _check(advanced, row={"kuri": LEAF2, "created_commit": FILED},
                  objects={FILED: _commit(REQUESTER, kuri=LEAF)},
                  leaves={LEAF: filed, LEAF2: advanced}, kuri=LEAF2) == REQUESTER


@pytest.mark.parametrize("row, objects, match", [
    (None, {}, "no row"),
    ({"kuri": LEAF}, {}, "no filing stamp"),
    ({"kuri": "blake3://other", "created_commit": FILED}, {FILED: _commit(REQUESTER)}, "moved"),
    ({"kuri": LEAF, "created_commit": FILED}, {FILED: _commit(REQUESTER, signed=False)}, "not signed"),
    ({"kuri": LEAF, "created_commit": FILED},
     {FILED: {**_commit(REQUESTER), "signature": "sig-by-someone-else"}}, "not signed"),
    ({"kuri": LEAF, "created_commit": FILED}, {FILED: _commit(REQUESTER, path="/elsewhere")}, "does not attest"),
    ({"kuri": LEAF, "created_commit": FILED}, {FILED: _commit(REQUESTER, change="modified")}, "does not attest"),
    ({"kuri": LEAF, "created_commit": FILED}, {FILED: _commit(REQUESTER, change="removed")}, "does not attest"),
    ({"kuri": LEAF, "created_commit": FILED}, {}, "could not read the commit"),
])
def test_every_gap_fails_closed(row, objects, match):
    req = _req()
    with pytest.raises(RequesterUnbound, match=match):
        _check(req, row=row, objects=objects, leaves={LEAF: req})


def test_a_listing_that_is_not_the_leaf_is_refused():
    with pytest.raises(RequesterUnbound, match="not the leaf"):
        _check(_req(target="SWAPPED"), row={"kuri": LEAF, "created_commit": FILED},
               objects={FILED: _commit(REQUESTER)}, leaves={LEAF: _req()})


# ---- the Executor's wall --------------------------------------------------------------------------

class _Recorder:
    """Every collaborator at once: any call to it is an execution that must not have happened."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def record(*a, **k):
            self.calls.append(name)
            raise AssertionError(f"{name} was called for an unbound request")
        return record


def _refuse(request):
    raise RequesterUnbound(f"{request['requester']} did not file this")


@pytest.mark.parametrize("kind", sorted(SUPPORTED_KINDS))
@pytest.mark.parametrize("bind, reason", [
    (None, "no requester binding is wired"),
    (_refuse, "requester not bound to the filing"),
    (lambda r: 1 / 0, "requester binding failed"),
])
def test_an_unbound_request_of_every_auto_kind_is_routed_and_nothing_runs(kind, bind, reason):
    rec = _Recorder()
    ex = Executor(submitter=rec, granter=rec, state=InMemoryStateBook(), configurator_addr=CUSTODIAN,
                  deliverer=rec, actant_gate=rec, capability_minter=rec, capability_deliverer=rec,
                  toolbox_ctx=rec, bind_requester=bind)
    req = _req(kind=kind, amount=5, params={"project_id": "p"})

    res = ex.execute(req, at="2026-11-26")

    assert res.status is ExecStatus.ROUTE and reason in res.reason
    assert rec.calls == []
