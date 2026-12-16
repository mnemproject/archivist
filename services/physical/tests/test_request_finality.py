"""PrincipalBook finality surface — the two-head signal the governance loop gates decisions on:
`finalized_root()` (index anchored head → direct finalized chain read → None) and `request_finalized`
(is this request's leaf present at the finalized root)."""
from _invkit import ChainedMnembook, make_book

from physical.requests import build_request

NOW = "2026-07-13T00:00:00Z"


def _msg(uuid, requester="5Operator"):
    return build_request("message", "REQBK", requester, created_at=NOW,
                         params={"body": "hi"}, uuid=uuid)


def test_request_finalized_is_presence_at_the_given_root(tmp_path):
    inv = make_book(tmp_path / "c", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer="custodian", committed_at=NOW)
    root_before = inv.root_kuri                                   # a root that PREDATES the request
    req = _msg("m1")
    inv.file_request(req, signer="5Operator", committed_at=NOW)
    root_after = inv.root_kuri                                    # the request is anchored here

    assert inv.request_finalized(req, root_after) is True         # present at the finalized root → act
    assert inv.request_finalized(req, root_before) is False       # absent at an older finalized root → defer


def test_pull_request_is_not_gated_by_this_lane(tmp_path):
    inv = make_book(tmp_path / "c", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    inv.define_request_type(signer="custodian", committed_at=NOW)
    pr = build_request("pull_request", "target-book", "5Operator", created_at=NOW,
                       params={"branch": "x", "to_commit_kuri": "blake3://" + "a" * 64}, uuid="pr1")
    # pull_requests ride the numbered queue (list_pull_requests), not the date-shard finality gate
    assert inv.request_finalized(pr, inv.root_kuri) is True


class _HeadsRepo:
    """A stub carrying only the two-head record finalized_root() reads."""

    def __init__(self, anchored):
        self._anchored = anchored

    def book_heads(self, book_uuid):
        return {"anchored_root_kuri": self._anchored, "serving_root_kuri": None}


class _FinalizedChain(ChainedMnembook):
    def __init__(self, state):
        super().__init__()
        self._state = state

    def channel_state_finalized(self, channel_id):
        return self._state


def test_finalized_root_prefers_the_local_two_head_index(tmp_path):
    inv = make_book(tmp_path / "c", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    inv.repository = _HeadsRepo("ROOT_ANCHORED")                  # the watcher-maintained finalized head
    assert inv.finalized_root() == "ROOT_ANCHORED"               # local read, no chain RPC


def test_finalized_root_falls_back_to_the_finalized_chain_read(tmp_path):
    inv = make_book(tmp_path / "c",
                    mnembook=_FinalizedChain({"finalized": True, "root": "ROOT_FIN", "block_number": 9}),
                    book_uuid="REQBK", channel_id=4)
    assert inv.finalized_root() == "ROOT_FIN"                     # no index → direct finalized chain read
    # a client without a settled finalized head (finalized:False) offers no signal
    inv2 = make_book(tmp_path / "c2", mnembook=_FinalizedChain({"finalized": False, "root": "R"}),
                     book_uuid="REQBK", channel_id=4)
    assert inv2.finalized_root() is None


def test_finalized_root_is_none_without_a_finality_surface(tmp_path):
    inv = make_book(tmp_path / "c", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4)
    assert inv.finalized_root() is None                          # no index, no channel_state_finalized
