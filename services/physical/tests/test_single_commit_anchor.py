"""PrincipalBook.anchor on the single-commit tail — the request/correspondence chain-write path.

Proves the migration end (request filing + status advance + correspondence delivery all funnel
through `PrincipalBook.anchor`): on a v5+ chain the anchor lands ONE lock-free batch extrinsic
(not the old lock → add_arikuri×2 → update ceremony), and the single-committer gate surfaces the
friendly error through `file_request`'s rebase loop instead of being retried to exhaustion."""
import pytest

from _invkit import ChainedMnembook, make_book

from physical.requests import build_request

NOW = "2026-07-13T00:00:00Z"


class V5BatchChain(ChainedMnembook):
    """A ChainedMnembook that advertises the v5 batch-commit surface (call 34): AdHoc policy +
    `supports_batch_commit` + `update_custodian_metadata_with_arikuris`. Routes the shared tail to
    the ONE lock-free batch extrinsic. `committer` sets an authorized single-committer."""

    def __init__(self, committer=None):
        super().__init__()
        self._committer = committer
        self.lock_count = 0
        self.batch_calls: list[tuple] = []
        self.plain_calls: list[tuple] = []

    def channel_commit_policy(self, _cid):
        return {"granularity": "AdHoc", "authorized_committer": self._committer, "max_anchor_lag": None}

    def supports_batch_commit(self):
        return True

    def request_commit_lock(self, channel_id, *, signer):
        self.lock_count += 1
        super().request_commit_lock(channel_id, signer=signer)

    def update_custodian_metadata(self, channel_id, **kw):
        self.plain_calls.append((kw.get("from_kuri"), kw.get("to_kuri"), kw.get("commit_kuri")))
        super().update_custodian_metadata(channel_id, **kw)

    def update_custodian_metadata_with_arikuris(self, _cid, *, from_kuri, to_kuri, commit_kuri,
                                                arikuris, commit_size=0, release_lock=False, signer=None):
        assert from_kuri == (self.root or ""), "stale CAS base"
        self.batch_calls.append((from_kuri, to_kuri, commit_kuri, tuple(arikuris)))
        for k in arikuris:
            if k not in self.arikuris.get(_cid, []):
                self.arikuris.setdefault(_cid, []).append(k)
        self.root, self.head, self.size = to_kuri, commit_kuri, commit_size


def _msg(requester="5Operator"):
    return build_request("message", "REQBK", requester, created_at=NOW,
                         params={"body": "when will my book be sealed?"})


def test_v5_anchor_is_one_lock_free_batch_extrinsic(tmp_path):
    chain = V5BatchChain()
    inv = make_book(tmp_path / "c", mnembook=chain, book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer="custodian", committed_at=NOW)     # first anchor
    n_before = len(chain.batch_calls)
    inv.file_request(_msg(), signer="5Operator", committed_at=NOW)    # a correspondence message

    assert len(chain.batch_calls) > n_before                          # landed via the batch extrinsic
    assert chain.plain_calls == []                                    # NEVER the plain/legacy CAS
    assert chain.lock_count == 0                                      # and NEVER the commit lock
    # the message request is readable back (round-tripped through the new anchor)
    (rec,) = [r for r in inv.list_requests() if r["kind"] == "message"]
    assert rec["status"] == "pending"


def test_status_advance_also_rides_the_batch_extrinsic(tmp_path):
    chain = V5BatchChain()
    inv = make_book(tmp_path / "c", mnembook=chain, book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer="custodian", committed_at=NOW)
    inv.file_request(_msg(), signer="5Operator", committed_at=NOW)
    (rec,) = [r for r in inv.list_requests() if r["kind"] == "message"]
    n_before = len(chain.batch_calls)
    inv.update_request_status(rec["uuid"], "in_progress", created_at=rec["created_at"],
                              signer="custodian", committed_at=NOW)
    assert len(chain.batch_calls) > n_before and chain.lock_count == 0
    (rec2,) = [r for r in inv.list_requests(status="in_progress") if r["kind"] == "message"]
    assert rec2["uuid"] == rec["uuid"]                                # same leaf, advanced status


def test_single_committer_gate_reraises_through_file_request(tmp_path):
    # the channel names ALICE the sole committer; the custodian defines the type as ALICE, then a
    # non-committer filing must fail FAST with the friendly error — NOT loop the rebase 6× to exhaustion.
    chain = V5BatchChain(committer="ALICE")
    inv = make_book(tmp_path / "c", mnembook=chain, book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer="ALICE", committed_at=NOW)
    with pytest.raises(RuntimeError, match="single-committer"):
        inv.file_request(_msg(), signer="BOB", committed_at=NOW)
